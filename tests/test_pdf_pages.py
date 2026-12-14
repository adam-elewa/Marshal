from pathlib import Path

import pytest

from marshal_app import pdf_pages
from marshal_app.pdf_pages import PageConfig, Triage

CFG = PageConfig()


def test_triage_classes():
    stamp = "CONFIDENTIAL Pursuant to the Discovery Confidentiality Agreement ABC001140"
    full = "The committee reviewed the annual budget. " * 40
    assert pdf_pages.classify("", False, CFG) == "scan"          # maybe vector text: OCR decides
    assert pdf_pages.classify(full, False, CFG) == "text"        # born-digital
    assert pdf_pages.classify("ABC001140", True, CFG) == "scan"  # scan, stamp only
    assert pdf_pages.classify(stamp * 3, True, CFG) == "mixed"   # scan + some real text
    assert pdf_pages.classify(full, True, CFG) == "text"         # searchable scan: keep its OCR


def test_ocr_page_keeps_richer_text_and_grades_it():
    t = Triage(3, "ABC001140", True, "scan")
    ocr = "Warehouse inventory note. All items counted and stored.\nABC001140"
    page = pdf_pages.page_from_ocr(t, ocr, 0.93, CFG)
    assert page["extractor"] == "tesseract" and page["grade"] == "excellent"
    assert [a["extractor"] for a in page["attempts"]] == ["tesseract"]
    # OCR that found less than the text layer keeps the text layer, and records both.
    rich = Triage(4, "A full paragraph of real text on this page. " * 5, True, "mixed")
    page = pdf_pages.page_from_ocr(rich, "garbled", 0.4, CFG)
    assert page["extractor"] == "text_layer"
    assert [a["extractor"] for a in page["attempts"]] == ["text_layer", "tesseract"]


def test_blank_page_after_ocr_has_no_grade():
    page = pdf_pages.page_from_ocr(Triage(9, "", False, "scan"), "  \n", None, CFG)
    assert page["kind"] == "blank" and page["grade"] is None and page["score"] is None


def test_low_confidence_or_junk_text_grades_poor():
    junk = "t 4 i 1 t t J { ~ | ; ' ` " * 20
    assert pdf_pages.score_ocr(junk, 0.9) < CFG.grade_fair
    assert pdf_pages.score_ocr("Clear sentence about the quarterly report. " * 10, 0.40) == 0.40


def test_failed_ocr_is_poor_not_dropped():
    page = pdf_pages.page_failed(Triage(5, "ABC001145", True, "scan"), "tesseract timeout")
    assert page["grade"] == "poor" and page["attempts"][0]["error"] == "tesseract timeout"


def test_bates_prefix_is_detected_from_page_footers():
    pages = [f"Chart note {i}\nmore text\nXYZ{1000 + i:06d}" for i in range(10)]
    pages.insert(0, "PRIVILEGE LOG\nno stamp here")
    pages.append("")
    assert pdf_pages.detect_bates_prefix(pages) == "XYZ"
    rx = pdf_pages.page_bates_regex(None, pages)
    assert pdf_pages.page_bates(pages[3], rx) == "XYZ001002"
    assert pdf_pages.detect_bates_prefix(["MRN 0000112233"] + ["text"] * 9) is None
    # The file's own Bates prefix wins over detection.
    rx = pdf_pages.page_bates_regex("JCX 0575", ["XYZ001000"] * 5)
    assert rx.search("see JCX000575 here") and not rx.search("XYZ001000")


def test_chunks_keep_pages_and_merge_short_neighbours():
    long_page = ("Line of chart text.\n" * 200).strip()
    pages = [(1, "short cover", "B1"), (2, "another short page", "B2"), (3, long_page, "B3"),
             (4, "", None), (5, "tail page", "B5")]
    chunks = pdf_pages.build_chunks(pages, "FILE")
    assert (chunks[0]["page_start"], chunks[0]["page_end"], chunks[0]["bates"]) == (1, 2, "B1")
    long_chunks = [c for c in chunks if c["page_start"] == 3 and c["page_end"] == 3]
    assert len(long_chunks) >= 2 and all(len(c["text"]) <= pdf_pages.MAX_CHUNK_CHARS for c in long_chunks)
    assert chunks[-1]["page_start"] == 5 and chunks[-1]["bates"] == "B5"
    assert "".join(c["text"] for c in long_chunks).count("Line of chart text.") == 200


def test_file_quality_from_pages():
    pages = [
        {"page_no": 1, "grade": "excellent", "score": 1.0, "extractor": "text_layer", "text": "a"},
        {"page_no": 2, "grade": "poor", "score": 0.3, "extractor": "tesseract", "text": "b"},
        {"page_no": 3, "grade": None, "score": None, "extractor": "tesseract", "text": ""},
    ]
    q = pdf_pages.file_quality(pages)
    assert q["quality_score"] == 0.65 and q["quality_reasons"] == ["poor_pages=1"]
    assert q["quality_metrics"]["pages_by_grade"]["poor"] == 1
    assert q["quality_metrics"]["pages_by_extractor"] == {"text_layer": 1, "tesseract": 2}


def test_tidy_collapses_layout_padding():
    assert pdf_pages.tidy("A        B\r\n\n\n\n\nC   \n") == "A  B\n\nC"


def test_config_reads_settings(tmp_path):
    from marshal_app.config import Settings

    s = Settings(data_dir=tmp_path, embed_backend="hash", public_base="http://x",
                 ocr_grade_fair=0.6, ocr_rich_text_letters=900, ocr_page_workers=3)
    cfg = PageConfig.from_settings(s)
    assert (cfg.grade_fair, cfg.rich_text_letters, cfg.workers) == (0.6, 900, 3)
    assert cfg.grade(0.58) == "poor"


def test_extract_pages_resumes_and_checkpoints(tmp_path, monkeypatch):
    monkeypatch.setattr(pdf_pages, "available", lambda: True)
    tri = [Triage(p, "Real born-digital text. " * 10 if p % 2 else "", p % 2 == 0,
                  "text" if p % 2 else "scan") for p in range(1, 121)]
    ocr_calls = []
    monkeypatch.setattr(pdf_pages, "ocr_page",
                        lambda path, p, dpi=300: (ocr_calls.append(p), ("Scanned words on the page. " * 8, 0.95))[1])
    saved = []
    out = pdf_pages.extract_pages(Path("x.pdf"), 120, triaged=tri, done=range(1, 51),
                                  on_window=lambda w: saved.append([p["page_no"] for p in w]))
    assert [p["page_no"] for p in out] == list(range(51, 121))
    assert sorted(ocr_calls) == [p for p in range(51, 121) if p % 2 == 0]
    assert [len(w) for w in saved] == [50, 20]


@pytest.mark.skipif(not pdf_pages.available(), reason="poppler/tesseract not installed")
def test_routing_on_generated_corpus(tmp_path):
    """Regression: routing of every generated page class. Changing thresholds that
    break this must be deliberate (re-run `marshal eval-ocr` and update defaults)."""
    pytest.importorskip("PIL")
    from marshal_app.ocr_eval import evaluate, make_corpus

    report = evaluate(make_corpus(tmp_path, pages_per_class=2, seed=3))
    by = report["by_class"]
    for cls, stats in by.items():
        assert stats["kind_ok"] == 1.0, (cls, stats)
    assert by["born_digital"]["wer_mean"] < 0.02
    assert by["searchable_scan"]["wer_mean"] < 0.02
    assert by["clean_scan"]["wer_mean"] < 0.10
    assert by["blank"]["grades"] == {"none": 2}


def test_stamp_only_page_is_sent_to_ocr():
    """A page whose only text layer is a document-wide stamp (content drawn as vector
    outlines or an image) must be OCR'd, not trusted as a text page."""
    stamp = ("CONFIDENTIAL\nPursuant to the Discovery Confidentiality Agreement in\n"
             "Smith v. The Example Corporation of Springfield, et al., 1:20-cv-00001\n")
    assert pdf_pages.letters(stamp) >= pdf_pages.PageConfig().thin_text_letters
    texts = [stamp + f"Item {i}: the committee reviewed budget line {i} and approved plan {i}. " * 5 for i in range(9)]
    texts.append(stamp)
    boiler = pdf_pages.boilerplate_lines(texts)
    cfg = pdf_pages.PageConfig()
    assert pdf_pages.classify(texts[-1], False, cfg) == "text"           # stamp alone looked like text
    assert pdf_pages.classify(texts[-1], False, cfg, boiler) == "scan"   # stamp ignored: OCR it
    assert pdf_pages.classify(texts[0], False, cfg, boiler) == "text"    # real pages unaffected
    assert pdf_pages.boilerplate_lines(texts[:3]) == frozenset()         # too few pages to tell
