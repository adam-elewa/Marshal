from marshal_app.ingest import merge_ai_ocr_chunks


def _doc(n):
    return [{"text": f"docling {i}", "page_start": i, "page_end": i} for i in range(1, n + 1)]


def _ocr(pages):
    return [{"text": f"ocr {i}", "page_start": i, "page_end": i} for i in pages]


def test_whole_doc_capped_keeps_docling_for_unread_pages():
    merged, replaced = merge_ai_ocr_chunks(
        _doc(100), _ocr(range(1, 26)), whole_doc=True, bad_pages=[], page_count=100, max_pages=25
    )
    assert not replaced
    texts = {c["text"] for c in merged}
    assert "ocr 1" in texts and "docling 1" not in texts
    assert "docling 26" in texts and "docling 100" in texts
    assert len(merged) == 100


def test_whole_doc_short_document_is_replaced():
    merged, replaced = merge_ai_ocr_chunks(
        _doc(10), _ocr(range(1, 11)), whole_doc=True, bad_pages=[], page_count=10, max_pages=25
    )
    assert replaced and [c["text"] for c in merged] == [f"ocr {i}" for i in range(1, 11)]


def test_whole_doc_without_page_numbers_is_replaced():
    merged, replaced = merge_ai_ocr_chunks(
        [{"text": "junk"}], [{"text": "ocr"}], whole_doc=True, bad_pages=[], page_count=None, max_pages=25
    )
    assert replaced and merged == [{"text": "ocr"}]


def test_targeted_replaces_only_bad_pages():
    merged, replaced = merge_ai_ocr_chunks(
        _doc(50), _ocr([7, 30]), whole_doc=False, bad_pages=[7, 30], page_count=50, max_pages=25
    )
    texts = {c["text"] for c in merged}
    assert not replaced
    assert {"ocr 7", "ocr 30", "docling 8"} <= texts
    assert "docling 7" not in texts and "docling 30" not in texts


def test_chunk_spanning_unread_page_is_kept():
    chunks = [{"text": "span", "page_start": 25, "page_end": 26}]
    merged, _ = merge_ai_ocr_chunks(
        chunks, _ocr(range(1, 26)), whole_doc=True, bad_pages=[], page_count=40, max_pages=25
    )
    assert any(c["text"] == "span" for c in merged)
