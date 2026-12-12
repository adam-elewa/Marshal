import threading
import time
from pathlib import Path

from marshal_app import entities, estimate, ingest


def test_long_pdf_windows_run_in_parallel_and_stay_in_order(monkeypatch):
    running, peak, lock = [0], [0], threading.Lock()

    def fake_once(path, page_range=None):
        with lock:
            running[0] += 1
            peak[0] = max(peak[0], running[0])
        time.sleep(0.05 if page_range[0] == 1 else 0.01)  # first window finishes last
        with lock:
            running[0] -= 1
        start, end = page_range
        return [{"text": f"{start}-{end}", "page_start": start}], {"pages": {p: {} for p in range(start, end + 1)}}

    monkeypatch.setattr(ingest, "_pdf_page_count", lambda p: 200)
    monkeypatch.setattr(ingest, "_docling_extract_once", fake_once)
    logs = []
    ingest.set_docling_parallelism(4)
    try:
        chunks, conf = ingest.docling_extract(Path("long.pdf"), logs.append)
    finally:
        ingest.set_docling_parallelism(1)
    assert [c["page_start"] for c in chunks] == [1, 41, 81, 121, 161]
    assert conf["page_count"] == 200 and len(conf["pages"]) == 200
    assert peak[0] > 1
    assert "200 pages in 5 windows" in logs[0] and "pages 161-200 of 200" in logs[-1]


def test_failed_window_fails_the_file(monkeypatch):
    def fake_once(path, page_range=None):
        if page_range[0] == 41:
            raise RuntimeError("bad page")
        return [], {}

    monkeypatch.setattr(ingest, "_pdf_page_count", lambda p: 120)
    monkeypatch.setattr(ingest, "_docling_extract_once", fake_once)
    try:
        ingest.docling_extract(Path("long.pdf"))
    except RuntimeError as e:
        assert "bad page" in str(e)
    else:
        raise AssertionError("expected the window's error")


def test_rerun_reuses_manifest_hashes_instead_of_reading_files_again(tmp_path, monkeypatch):
    from marshal_app.config import Settings
    from marshal_app.db import Database
    from marshal_app.embed import Embedder

    root = tmp_path / "case"
    root.mkdir()
    (root / "a.txt").write_text("The officer arrived at 3:15 and waited for backup.")
    settings = Settings(data_dir=tmp_path / "data", embed_backend="hash", public_base="http://x",
                        ocr_escalate=False, asr_escalate=False, visual_analyze=False, entity_extract=False,
                        expand_zips=False, ingest_workers=1)
    db = Database(tmp_path / "t.db")
    ingest.ingest_case(db, settings, Embedder(settings), slug="demo", display_name="Demo", files_root=root)

    calls = []
    real = ingest.file_sha256
    monkeypatch.setattr(ingest, "file_sha256", lambda p, max_bytes=None: (calls.append(p), real(p))[1])
    stats = ingest.ingest_case(db, settings, Embedder(settings), slug="demo", display_name="Demo", files_root=root)
    assert stats["skipped"] == 1 and calls == []

    (root / "a.txt").write_text("Changed: the officer arrived at 3:20.")
    stats = ingest.ingest_case(db, settings, Embedder(settings), slug="demo", display_name="Demo", files_root=root)
    assert stats["skipped"] == 0 and stats["files"] == 1


NAMES = ["Alice Brown", "Brian Cole", "Carla Diaz", "Derek Evans", "Elena Ford", "Frank Garcia",
         "Grace Hill", "Henry Irwin", "Irene Lopez", "Jacob King"]


def test_entity_map_calls_run_together_and_merge_in_segment_order(monkeypatch):
    from marshal_app.config import Settings

    settings = Settings(data_dir=Path("/tmp/x"), embed_backend="hash", public_base="http://x",
                        entity_extract_segment_chars=2000, entity_map_concurrency=4)
    monkeypatch.setattr(entities, "resolve_entity_client", lambda s: ("openai", "m", "k"))
    running, peak, lock = [0], [0], threading.Lock()

    def fake_llm(provider, model, key, prompt, max_tokens=0):
        if "\nSEGMENT " not in prompt:
            return '{"entities": [], "tags": []}'
        n = int(prompt.split("\nSEGMENT ")[1].split("/")[0])
        with lock:
            running[0] += 1
            peak[0] = max(peak[0], running[0])
        time.sleep(0.05 if n == 1 else 0.01)
        with lock:
            running[0] -= 1
        return '{"entities": [{"type": "person", "canonical": "%s"}], "tags": []}' % NAMES[n - 1]

    seen = {}
    monkeypatch.setattr(entities, "_llm_json", fake_llm)
    text = ("word " * 450 + "\n\n") * 5   # ~11k chars -> several segments
    orig = entities.json.dumps

    def spy(obj, **kw):
        if isinstance(obj, dict) and "candidates" in obj:
            seen["values"] = [c["value"] for c in obj["candidates"]]
        return orig(obj, **kw)

    monkeypatch.setattr(entities.json, "dumps", spy)
    out = entities.extract_entities_for_text(text, settings)
    assert "error" not in out
    vals = seen["values"]
    assert len(vals) > 1 and vals == NAMES[: len(vals)]
    assert peak[0] > 1


def test_estimate_counts_real_pdf_pages(tmp_path):
    import pypdfium2 as pdfium

    pdf = pdfium.PdfDocument.new()
    for _ in range(3):
        pdf.new_page(612, 792)
    path = tmp_path / "three.pdf"
    pdf.save(str(path))
    pdf.close()
    assert estimate._pdf_pages(path, path.stat().st_size, 25.0) == 3
    assert estimate._pdf_pages(tmp_path / "missing.pdf", 4 * 1024 * 1024, 25.0) == 100
