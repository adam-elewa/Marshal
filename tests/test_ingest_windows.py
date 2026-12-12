from pathlib import Path

from marshal_app import ingest


def test_long_pdfs_convert_in_page_windows(monkeypatch):
    calls = []

    def fake_once(path, page_range=None):
        calls.append(page_range)
        start, end = page_range
        grade = "poor" if start == 41 else "good"
        conf = {"pages": {p: {} for p in range(start, end + 1)}, "ocr_score": 0.5 if start == 41 else 0.9,
                "low_grade": grade, "mean_grade": grade}
        return [{"text": f"pages {start}-{end}", "page_start": start, "page_end": end}], conf

    monkeypatch.setattr(ingest, "_pdf_page_count", lambda p: 90)
    monkeypatch.setattr(ingest, "_docling_extract_once", fake_once)
    chunks, conf = ingest.docling_extract(Path("long.pdf"))
    assert calls == [(1, 40), (41, 80), (81, 90)]
    assert [c["page_start"] for c in chunks] == [1, 41, 81]
    assert conf["page_count"] == 90 and len(conf["pages"]) == 90
    assert conf["low_grade"] == "poor" and conf["mean_grade"] == "fair"
    assert abs(conf["ocr_score"] - (50 * 0.9 + 40 * 0.5) / 90) < 1e-9


def test_short_pdfs_and_other_files_convert_whole(monkeypatch):
    calls = []
    monkeypatch.setattr(ingest, "_pdf_page_count", lambda p: 12)
    monkeypatch.setattr(ingest, "_docling_extract_once", lambda p, page_range=None: (calls.append(page_range), ([], {}))[1])
    ingest.docling_extract(Path("short.pdf"))
    ingest.docling_extract(Path("notes.docx"))
    assert calls == [None, None]


def test_thread_cap_splits_cores_and_respects_user_setting(monkeypatch):
    monkeypatch.delenv("OMP_NUM_THREADS", raising=False)
    monkeypatch.setattr(ingest.os, "cpu_count", lambda: 28)
    assert ingest.cap_native_threads(6) == 4 and ingest.os.environ["OMP_NUM_THREADS"] == "4"
    assert ingest.cap_native_threads(6) is None          # already set: leave it
    monkeypatch.delenv("OMP_NUM_THREADS")
    assert ingest.cap_native_threads(1) is None and "OMP_NUM_THREADS" not in ingest.os.environ


def test_extensionless_media_is_found_and_read_by_its_contents(tmp_path, monkeypatch):
    from marshal_app.config import Settings
    from marshal_app.db import Database
    from marshal_app.embed import Embedder

    root = tmp_path / "case"
    (root / "Prod").mkdir(parents=True)
    (root / "Prod" / "PROD 00004321").write_bytes(b"ID3\x04\x00" + b"\x00" * 200)  # an MP3 with no extension
    (root / "Prod" / "notes 00002").write_bytes(b"\x00\x01binary junk")              # unknown: still skipped
    settings = Settings(data_dir=tmp_path / "data", embed_backend="hash", public_base="http://x",
                        ocr_escalate=False, asr_escalate=False, visual_analyze=False, entity_extract=False,
                        expand_zips=False, ingest_workers=1)
    assert [p.name for p in ingest.iter_case_files(root, settings.allowed_extensions)] == ["PROD 00004321"]

    seen = {}

    def fake_media(path, rel, meta, delta, log):
        seen["suffix"], seen["target"] = path.suffix, path.resolve().name
        return [{"text": "Officer said wait for backup.", "page_start": None, "page_end": None}], {}

    monkeypatch.setattr(ingest, "use_ai_asr", lambda s: False)
    monkeypatch.setattr(ingest, "_docling_media", fake_media)
    db = Database(tmp_path / "t.db")
    ingest.ingest_case(db, settings, Embedder(settings), slug="demo", display_name="Demo", files_root=root)
    assert seen == {"suffix": ".mp3", "target": "PROD 00004321"}
    case = db.get_case_by_slug("demo")
    row = db.get_file(case.id, "Prod/PROD 00004321")
    assert row["status"] == "ready" and row["name"] == "PROD 00004321"
