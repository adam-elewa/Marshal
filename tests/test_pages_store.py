"""pages table, budgeted AI escalation, rebuild from pages, media probe, eval scoring."""

from pathlib import Path

from marshal_app import reprocess
from marshal_app.config import Settings
from marshal_app.db import Database
from marshal_app.embed import Embedder
from marshal_app.ocr_eval import wer
from marshal_app.pdf_pages import PageConfig
from marshal_app.pdf_pages import Triage as PDFTriage


def _setup(tmp_path):
    settings = Settings(data_dir=tmp_path / "data", embed_backend="hash", public_base="http://x")
    db = Database(tmp_path / "t.db")
    case = db.upsert_case("demo", "Demo", str(tmp_path))
    fid = db.upsert_file(case.id, "prod/a.pdf", "a.pdf", "ABC000001", "application/pdf", 10, 1.0, "sha1",
                         status="ready", meta={})
    return settings, db, case, fid


def _page(n, grade, score, text=None, extractor="tesseract"):
    return {"page_no": n, "kind": "scan", "extractor": extractor, "text": text or f"Page {n} text here.",
            "score": score, "grade": grade, "attempts": [{"extractor": extractor, "score": score}]}


def test_pages_round_trip_and_content_versioning(tmp_path):
    _, db, case, fid = _setup(tmp_path)
    db.upsert_pages(fid, case.id, "sha1", [_page(1, "good", 0.8), _page(2, "poor", 0.2)])
    rows = db.get_pages(fid, "sha1")
    assert [r["page_no"] for r in rows] == [1, 2] and rows[1]["attempts"][0]["score"] == 0.2
    assert db.get_pages(fid, "other-sha") == []
    db.delete_pages(fid, keep_sha256="sha1")
    assert len(db.get_pages(fid)) == 2
    db.delete_pages(fid, keep_sha256="new")
    assert db.get_pages(fid) == []


def test_candidates_are_worst_first_and_skip_ai_pages(tmp_path):
    _, db, case, fid = _setup(tmp_path)
    db.upsert_pages(fid, case.id, "sha1", [
        _page(1, "poor", 0.5), _page(2, "poor", 0.1), _page(3, "fair", 0.6),
        _page(4, "poor", 0.05, extractor="ai:gpt-4o-mini"),
    ])
    c = db.page_candidates(case.id, ["poor"], exclude_extractor_prefix="ai:")
    assert [p["page_no"] for p in c] == [2, 1]
    assert [p["page_no"] for p in db.page_candidates(case.id, ["poor", "fair"], path_like="a.pdf",
                                                     exclude_extractor_prefix="ai:")] == [2, 1, 3]
    assert db.page_summary(fid)["poor_pages"] == [1, 2, 4]


def test_budget_plan():
    cands = [{"page_no": i} for i in range(10)]
    plan = reprocess.plan_escalation(cands, budget_usd=0.03, usd_per_page=0.006)
    assert len(plan.pages) == 5 and len(plan.skipped) == 5 and plan.usd == 0.03
    assert len(reprocess.plan_escalation(cands, budget_usd=0, usd_per_page=0.006).pages) == 0


def test_ai_result_wins_only_when_it_scores_higher():
    cfg = PageConfig()
    old = _page(7, "poor", 0.3, text="t 4 i 1 J")
    good = "Shipping notice: the order will arrive within seven business days. " * 3
    new = reprocess.apply_ai_result(old, good, "m", cfg)
    assert new["extractor"] == "ai:m" and new["grade"] in ("good", "excellent")
    assert [a["extractor"] for a in new["attempts"]] == ["tesseract", "ai:m"]
    failed = reprocess.apply_ai_result(old, "", "m", cfg, error="429")
    assert failed["text"] == old["text"] and failed["attempts"][-1]["error"] == "429"


def test_rebuild_from_pages_reuses_vectors(tmp_path, monkeypatch):
    settings, db, case, fid = _setup(tmp_path)
    emb = Embedder(settings)
    db.upsert_pages(fid, case.id, "sha1", [
        _page(1, "good", 0.8, text="First page body text.\nABC000001"),
        _page(2, "poor", 0.2, text="Second page body.\nABC000002"),
    ])
    row = db.conn.execute("SELECT * FROM files WHERE id=?", (fid,)).fetchone()
    reprocess.rebuild_file(db, emb, row)
    chunks = db.conn.execute("SELECT text, bates, page_start, page_end FROM chunks WHERE file_id=?", (fid,)).fetchall()
    assert len(chunks) == 1 and (chunks[0]["page_start"], chunks[0]["page_end"]) == (1, 2)
    assert chunks[0]["bates"] == "ABC000001"
    meta = db.conn.execute("SELECT meta FROM files WHERE id=?", (fid,)).fetchone()[0]
    assert '"poor_pages=1"' in meta and '"source": "pages"' in meta

    calls = []
    real = emb.embed_documents
    monkeypatch.setattr(emb, "embed_documents", lambda texts: (calls.append(list(texts)), real(texts))[1])
    row = db.conn.execute("SELECT * FROM files WHERE id=?", (fid,)).fetchone()
    reprocess.rebuild_file(db, emb, row)
    assert calls == []  # unchanged chunk text: no new embedding calls


def test_no_ffprobe_means_try_audio(monkeypatch):
    from marshal_app import media_ffmpeg

    monkeypatch.setattr(media_ffmpeg.shutil, "which", lambda name: None)
    assert media_ffmpeg.has_audio_stream(Path("menu.vob")) is True


def test_wer():
    assert wer("the quick brown fox", "the quick brown fox") == 0
    assert wer("the quick brown fox", "the quick brwn fox") == 0.25
    assert wer("", "") == 0 and wer("", "x") == 1.0


def test_ai_ocr_retries_rate_limits(monkeypatch, tmp_path):
    from marshal_app import escalate

    calls = []

    class RateLimit(Exception):
        status_code = 429

    def flaky(key, model, png):
        calls.append(1)
        if len(calls) < 3:
            raise RateLimit("rate limited")
        return "Page text"

    monkeypatch.setattr(escalate, "render_pdf_pages", lambda path, pages, max_pages: [(pages[0], b"png")])
    monkeypatch.setattr(escalate, "_openai_ocr_page", flaky)
    slept = []
    assert reprocess._ai_ocr_one(Path("a.pdf"), 1, ("openai", "m", "k"), sleep=slept.append) == "Page text"
    assert len(calls) == 3 and len(slept) == 2

    def bad_request(key, model, png):
        raise ValueError("invalid image")

    monkeypatch.setattr(escalate, "_openai_ocr_page", bad_request)
    import pytest

    with pytest.raises(ValueError):
        reprocess._ai_ocr_one(Path("a.pdf"), 1, ("openai", "m", "k"), sleep=slept.append)


def test_legacy_ai_chunks_carry_into_pages(tmp_path):
    settings, db, case, fid = _setup(tmp_path)
    db.upsert_pages(fid, case.id, "sha1", [_page(1, "poor", 0.2, text="t 4 i J"), _page(2, "good", 0.85)])
    good = "Meeting notes: budget approved, schedule unchanged, next review in March. " * 3
    db.replace_chunks(fid, case.id, "prod/a.pdf", [
        {"text": good, "page_start": 1, "page_end": 1, "heading": "AI OCR p1"},
        {"text": "other", "page_start": 2, "page_end": 2, "heading": None},
    ])
    row = db.conn.execute("SELECT * FROM files WHERE id=?", (fid,)).fetchone()
    assert reprocess.import_legacy_ai_pages(db, row, PageConfig()) == 1
    p1 = db.get_pages(fid, "sha1")[0]
    assert p1["extractor"] == "ai:legacy" and p1["text"].startswith("Meeting notes")


def test_backfill_never_loses_earlier_text(tmp_path):
    """A page Tesseract cannot read keeps the earlier ingest's text (e.g. an AI photo
    description), and visual-description chunks survive the rebuild."""
    settings, db, case, fid = _setup(tmp_path)
    earlier = "The image shows a shipping box and a printed label reading DOCK 4."
    db.replace_chunks(fid, case.id, "prod/a.pdf", [
        {"text": earlier, "page_start": None, "page_end": None, "heading": None},
        {"text": "Visual description: a box on a pallet.", "page_start": 1, "page_end": 1,
         "heading": "Visual description"},
    ])
    unreadable = {"page_no": 1, "kind": "scan", "extractor": "tesseract", "text": "", "score": 0.0,
                  "grade": "poor", "attempts": [{"extractor": "tesseract", "unreadable": True}]}
    db.upsert_pages(fid, case.id, "sha1", [unreadable])
    row = db.conn.execute("SELECT * FROM files WHERE id=?", (fid,)).fetchone()
    prior = reprocess.prior_chunks(db, fid)
    assert reprocess.import_prior_chunks(db, row, PageConfig(), prior) == 1
    page = db.get_pages(fid, "sha1")[0]
    assert page["text"] == earlier and page["extractor"] == "prior:legacy"
    reprocess.rebuild_file(db, Embedder(settings), row)
    texts = [r[0] for r in db.conn.execute("SELECT text FROM chunks WHERE file_id=? ORDER BY chunk_index", (fid,))]
    assert texts == [earlier, "Visual description: a box on a pallet."]


def test_better_new_text_beats_earlier_text():
    cfg = PageConfig()
    good = {"page_no": 2, "extractor": "tesseract", "text": "Clear typed memo about the project. " * 4,
            "score": 0.95, "grade": "excellent", "attempts": []}
    out = reprocess.apply_prior_text(good, "g4rbl3d t3xt ~~ || ;;", "prior:legacy", cfg)
    assert out["extractor"] == "tesseract" and out["attempts"][-1]["extractor"] == "prior:legacy"


def test_retriage_redoes_only_changed_pages(tmp_path, monkeypatch):
    settings, db, case, fid = _setup(tmp_path)
    keep = {"page_no": 1, "kind": "text", "extractor": "text_layer", "text": "Real page text. " * 20,
            "score": 0.95, "grade": "excellent", "attempts": []}
    stamp = {"page_no": 2, "kind": "text", "extractor": "text_layer", "text": "CONFIDENTIAL stamp only",
             "score": 0.95, "grade": "excellent", "attempts": []}
    paid = {"page_no": 3, "kind": "text", "extractor": "ai:gpt-4o-mini", "text": "Paid AI text. " * 20,
            "score": 0.9, "grade": "excellent", "attempts": []}
    db.upsert_pages(fid, case.id, "sha1", [keep, stamp, paid])
    tri = [PDFTriage(1, keep["text"], False, "text"), PDFTriage(2, stamp["text"], False, "scan"),
           PDFTriage(3, "", False, "scan")]
    monkeypatch.setattr(reprocess, "pdf_page_count", lambda p: 3)
    monkeypatch.setattr(reprocess.pdf_pages, "triage", lambda *a, **k: tri)
    seen = {}

    def fake_extract(path, count, *, cfg, triaged, done, on_window, log=None):
        seen["done"] = set(done)
        on_window([{"page_no": 2, "kind": "scan", "extractor": "tesseract", "text": "Dispatch log entries. " * 10,
                    "score": 0.9, "grade": "excellent", "attempts": []}])

    monkeypatch.setattr(reprocess.pdf_pages, "extract_pages", fake_extract)
    row = db.conn.execute("SELECT * FROM files WHERE id=?", (fid,)).fetchone()
    assert reprocess.retriage_file_pages(db, settings, row, tmp_path / "a.pdf") == [2]
    assert seen["done"] == {1, 3}
    pages = {p["page_no"]: p for p in db.get_pages(fid, "sha1")}
    assert pages[2]["extractor"] == "tesseract" and pages[3]["extractor"] == "ai:gpt-4o-mini"
