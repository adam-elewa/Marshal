"""Work on stored pages: rebuild chunks, extract missing pages, budgeted AI OCR.

Shared by ingest (case-wide escalation after files are extracted) and the
`marshal reprocess` command.
"""

from __future__ import annotations

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from . import pdf_pages
from .config import Settings
from .db import Database
from .embed import Embedder

LogFn = Callable[[str], None]

DEFAULT_VISION_USD_PER_PAGE = 0.006  # gpt-4o-mini: ~37k image tokens + output
AI_CONCURRENCY = 8


def vision_usd_per_page(settings: Settings) -> float:
    """Per-page AI OCR price from knobs [pricing] (provider-aware)."""
    try:
        from .knobs import load_raw_knobs

        pricing = (load_raw_knobs()[0] or {}).get("pricing") or {}
    except Exception:
        pricing = {}
    from .escalate import resolve_ai_ocr_client

    client = resolve_ai_ocr_client(settings)
    key = "anthropic_haiku_vision_usd_per_image" if client and client[0] == "anthropic" else "openai_vision_usd_per_image"
    try:
        return float(pricing.get(key, DEFAULT_VISION_USD_PER_PAGE))
    except (TypeError, ValueError):
        return DEFAULT_VISION_USD_PER_PAGE


def escalate_grades(settings: Settings) -> list[str]:
    raw = getattr(settings, "ocr_escalate_grades", "poor") or ""
    if isinstance(raw, (list, tuple)):
        return [str(g).strip() for g in raw if str(g).strip()]
    return [g.strip() for g in str(raw).split(",") if g.strip()]


# --------------------------------------------------------------------------- chunks


def embed_reusing(
    db: Database, embedder: Embedder, file_id: int, texts: list[str], lock: threading.Lock | None = None
) -> list[tuple[list[float], str]]:
    """Vectors for texts, reusing the file's stored vectors for unchanged chunk text."""
    known = db.chunk_vectors_by_text(file_id, embedder.model_id)
    missing = [t for t in dict.fromkeys(texts) if t not in known]
    if missing:
        if lock:
            with lock:
                vecs = embedder.embed_documents(missing)
        else:
            vecs = embedder.embed_documents(missing)
        known.update(zip(missing, vecs))
    return [(known[t], embedder.model_id) for t in texts]


def rebuild_file(
    db: Database,
    embedder: Embedder,
    file_row: Any,
    *,
    extra_meta: dict[str, Any] | None = None,
    log: LogFn | None = None,
) -> int:
    """Rebuild a paged file's chunks from its stored pages; re-embed changed chunks only."""
    file_id, case_id = int(file_row["id"]), int(file_row["case_id"])
    pages = db.get_pages(file_id, file_row["sha256"])
    pdf_pages.assign_bates(pages, file_row["bates"])
    db.upsert_pages(file_id, case_id, file_row["sha256"], pages)
    chunks = pdf_pages.chunks_from_pages(pages, file_row["bates"])
    # Image descriptions from the visual pass are not page text: keep them as they are.
    chunks += [
        dict(r) for r in db.conn.execute(
            "SELECT text, page_start, page_end, heading, bates, start_sec, end_sec FROM chunks "
            "WHERE file_id=? AND heading LIKE 'Visual%' ORDER BY chunk_index", (file_id,)
        )
    ]
    vectors = embed_reusing(db, embedder, file_id, [c["text"] for c in chunks])
    meta = json.loads(file_row["meta"] or "{}") if file_row["meta"] else {}
    meta.update(pdf_pages.file_quality(pages))
    ai_pages = [p["page_no"] for p in pages if str(p.get("extractor") or "").startswith("ai:")]
    meta["ai_ocr_pages"] = ai_pages
    meta["escalated"] = bool(ai_pages)
    meta["source"] = "pages+ai_ocr" if ai_pages else "pages"
    meta.update(extra_meta or {})
    n = db.replace_chunks(file_id, case_id, file_row["rel_path"], chunks, vectors)
    db.conn.execute("UPDATE files SET meta=? WHERE id=?", (json.dumps(meta, ensure_ascii=False), file_id))
    db.conn.commit()
    db.update_manifest_ingest(
        case_id, file_row["rel_path"], ingest_status="ready", chunk_count=n, file_id=file_id,
        quality_score=meta.get("quality_score"), quality_reasons=meta.get("quality_reasons"),
        escalated=bool(ai_pages), source=meta["source"],
    )
    db.conn.commit()
    if log:
        log(f"[green]rebuilt[/green] {file_row['name']}: {len(pages)} pages → {n} chunks")
    return n


def extract_file_pages(
    db: Database,
    settings: Settings,
    file_row: Any,
    path: Path,
    *,
    redo: bool = False,
    log: LogFn | None = None,
) -> list[dict[str, Any]]:
    """Fill a PDF's pages table with local extraction (text layer / Tesseract); free.

    Resumes from stored pages for the same content unless redo.
    """
    file_id, case_id, sha = int(file_row["id"]), int(file_row["case_id"]), file_row["sha256"]
    # Paid AI text survives a redo: re-applied after the local pass.
    kept_ai = [p for p in db.get_pages(file_id, sha) if str(p.get("extractor") or "").startswith("ai:")] if redo else []
    # Text the file already has (an earlier ingest's chunks) is never thrown away: each
    # page's earlier text competes with the new extraction and wins if it scores higher
    # or the new page is empty/unreadable.
    prior = prior_chunks(db, file_id)
    db.delete_pages(file_id, keep_sha256=None if redo else sha)
    count = pdf_page_count(path)
    if not count:
        raise RuntimeError(f"cannot read page count: {path}")
    stored = {p["page_no"]: p for p in db.get_pages(file_id, sha)}
    cfg = pdf_pages.PageConfig.from_settings(settings)
    pdf_pages.extract_pages(
        path, count, cfg=cfg, done=stored.keys(),
        on_window=lambda w: db.upsert_pages(file_id, case_id, sha, w), log=log,
    )
    if kept_ai:
        fresh = {p["page_no"]: p for p in db.get_pages(file_id, sha)}
        db.upsert_pages(file_id, case_id, sha, [
            apply_ai_result(fresh[p["page_no"]], p["text"], p["extractor"][3:], cfg)
            for p in kept_ai if p["page_no"] in fresh
        ])
    elif not stored:
        kept = import_prior_chunks(db, file_row, cfg, prior)
        if kept and log:
            log(f"[cyan]kept[/cyan] earlier text on {kept} page(s) of {file_row['name']}")
    return db.get_pages(file_id, sha)


def retriage_file_pages(
    db: Database, settings: Settings, file_row: Any, path: Path, *, log: LogFn | None = None
) -> list[int]:
    """Re-run page triage and re-extract only stored text-layer pages that should now
    be OCR'd (e.g. after a triage rule change). Returns the page numbers redone.

    Other pages, including paid AI text, are untouched. A redone page keeps its old
    text if OCR finds less (page_from_ocr keeps the richer of the two).
    """
    file_id, case_id, sha = int(file_row["id"]), int(file_row["case_id"]), file_row["sha256"]
    stored = {p["page_no"]: p for p in db.get_pages(file_id, sha)}
    count = pdf_page_count(path)
    if not stored or not count:
        return []
    cfg = pdf_pages.PageConfig.from_settings(settings)
    tri = pdf_pages.triage(path, count, cfg)
    redo = [
        t.page_no for t in tri
        if pdf_pages.needs_ocr(t.kind) and t.page_no in stored
        and stored[t.page_no].get("kind") == "text" and stored[t.page_no].get("extractor") == "text_layer"
    ]
    if not redo:
        return []
    db.conn.executemany("DELETE FROM pages WHERE file_id=? AND page_no=?", [(file_id, n) for n in redo])
    db.conn.commit()
    pdf_pages.extract_pages(
        path, count, cfg=cfg, triaged=tri, done=set(stored) - set(redo),
        on_window=lambda w: db.upsert_pages(file_id, case_id, sha, w), log=log,
    )
    return redo


def prior_chunks(db: Database, file_id: int) -> list[dict[str, Any]]:
    return [
        dict(r) for r in db.conn.execute(
            "SELECT text, page_start, page_end, heading FROM chunks WHERE file_id=? ORDER BY chunk_index",
            (file_id,),
        )
    ]


def import_prior_chunks(
    db: Database, file_row: Any, cfg: pdf_pages.PageConfig, chunks: list[dict[str, Any]]
) -> int:
    """Offer an earlier ingest's chunk text to the file's pages; returns pages it won.

    "AI OCR pN" chunks count as AI attempts (ai:legacy); other text as prior:legacy
    (Docling or whole-document AI OCR). Visual descriptions are skipped (rebuild_file
    keeps them as chunks). A chunk's text is attributed to its first page; a chunk
    with no page on a one-page file belongs to page 1. Each attempt is recorded.
    """
    file_id, case_id, sha = int(file_row["id"]), int(file_row["case_id"]), file_row["sha256"]
    pages = {p["page_no"]: p for p in db.get_pages(file_id, sha)}
    if not pages:
        return 0
    by_page: dict[int, dict[str, list[str]]] = {}
    for c in chunks:
        heading = c.get("heading") or ""
        if heading.startswith("Visual") or not (c.get("text") or "").strip():
            continue
        pn = c.get("page_start") or (1 if len(pages) == 1 else None)
        if pn not in pages:
            continue
        kind = "ai:legacy" if heading.startswith("AI OCR p") else "prior:legacy"
        by_page.setdefault(int(pn), {}).setdefault(kind, []).append(c["text"])
    won = 0
    updated = []
    for pn, kinds in by_page.items():
        page = pages[pn]
        for kind, texts in kinds.items():
            page = apply_prior_text(page, "\n\n".join(texts), kind, cfg)
        if page["extractor"] != pages[pn]["extractor"] or page["text"] != pages[pn]["text"]:
            won += 1
        updated.append(page)
    if updated:
        db.upsert_pages(file_id, case_id, sha, updated)
    return won


def apply_prior_text(page: dict[str, Any], text: str, extractor: str, cfg: pdf_pages.PageConfig) -> dict[str, Any]:
    """Like apply_ai_result, for text from an earlier ingest; also always wins over a
    page that is empty or unreadable now."""
    from .quality import page_text_score

    text = pdf_pages.tidy(text)
    score = page_text_score(text)
    if score is None and pdf_pages.letters(text):
        score = 0.75  # short but non-empty
    out = dict(page)
    out["attempts"] = list(page.get("attempts") or []) + [pdf_pages._attempt(extractor, score, text)]
    if not text:
        return out
    now_empty = pdf_pages.letters(page.get("text") or "") < pdf_pages.BLANK_LETTERS
    old = page.get("score")
    if now_empty or old is None or (score or 0) >= float(old):
        out.update(text=text, extractor=extractor, score=score, grade=cfg.grade(score))
    return out


def import_legacy_ai_pages(db: Database, file_row: Any, cfg: pdf_pages.PageConfig) -> int:
    """Back-compat: import_prior_chunks over the file's current chunks."""
    return import_prior_chunks(db, file_row, cfg, prior_chunks(db, int(file_row["id"])))


def pdf_page_count(path: Path) -> int | None:
    try:
        import pypdfium2 as pdfium

        pdf = pdfium.PdfDocument(str(path))
        try:
            return len(pdf)
        finally:
            pdf.close()
    except Exception:
        return None


# --------------------------------------------------------------------------- AI OCR


@dataclass
class EscalationPlan:
    pages: list[dict[str, Any]]
    skipped: list[dict[str, Any]] = field(default_factory=list)
    usd_per_page: float = DEFAULT_VISION_USD_PER_PAGE

    @property
    def usd(self) -> float:
        return round(len(self.pages) * self.usd_per_page, 2)

    def summary(self) -> str:
        s = f"{len(self.pages)} page(s), ~${self.usd:.2f}"
        if self.skipped:
            s += f"; {len(self.skipped)} more wanted but over budget"
        return s


def plan_escalation(
    candidates: list[dict[str, Any]], *, budget_usd: float, usd_per_page: float
) -> EscalationPlan:
    """Take candidates (already worst-first) until the budget is spent."""
    n = len(candidates) if usd_per_page <= 0 else max(0, int(budget_usd / usd_per_page + 1e-6))
    return EscalationPlan(pages=candidates[:n], skipped=candidates[n:], usd_per_page=usd_per_page)


_RENDER_LOCK = threading.Lock()  # pypdfium2 is not thread-safe


AI_RETRIES = 5


def _retryable(e: Exception) -> bool:
    status = getattr(e, "status_code", None) or getattr(getattr(e, "response", None), "status_code", None)
    if isinstance(status, int):
        return status == 429 or status >= 500
    msg = f"{type(e).__name__} {e}".lower()
    return any(k in msg for k in ("rate", "429", "timeout", "timed out", "overloaded", "connection", "503", "502"))


def _ai_ocr_one(path: Path, page_no: int, client: tuple[str, str, str], *, sleep=None) -> str:
    """AI-OCR one page, retrying rate limits and transient errors with backoff."""
    import random
    import time as _time

    from .escalate import _anthropic_ocr_page, _clean_ocr_text, _openai_ocr_page, render_pdf_pages

    sleep = sleep or _time.sleep
    with _RENDER_LOCK:
        images = render_pdf_pages(path, [page_no], max_pages=1)
    if not images:
        raise RuntimeError(f"cannot render page {page_no}")
    provider, model, key = client
    fn = _openai_ocr_page if provider == "openai" else _anthropic_ocr_page
    for attempt in range(AI_RETRIES + 1):
        try:
            return _clean_ocr_text(fn(key, model, images[0][1]))
        except Exception as e:
            if attempt == AI_RETRIES or not _retryable(e):
                raise
            sleep(min(60.0, 2.0 * 2 ** attempt) * (0.75 + 0.5 * random.random()))
    raise RuntimeError("unreachable")


def apply_ai_result(page: dict[str, Any], text: str, model: str, cfg: pdf_pages.PageConfig,
                    error: str | None = None) -> dict[str, Any]:
    """New page dict after an AI attempt: AI text wins unless it scores lower."""
    from .quality import page_text_score

    text = pdf_pages.tidy(text)
    score = page_text_score(text)
    if score is None and pdf_pages.letters(text):
        score = 0.9  # short but non-empty: the model read something
    out = dict(page)
    attempts = list(page.get("attempts") or [])
    attempts.append(pdf_pages._attempt(f"ai:{model}", score, text, error))
    out["attempts"] = attempts
    old = page.get("score")
    if not error and text and (old is None or (score or 0) >= float(old)):
        out.update(text=text, extractor=f"ai:{model}", score=score, grade=cfg.grade(score))
    return out


def run_escalation(
    db: Database,
    settings: Settings,
    embedder: Embedder,
    plan: EscalationPlan,
    *,
    root: Path,
    log: LogFn | None = None,
) -> dict[str, Any]:
    """AI-OCR the planned pages, store them, rebuild touched files."""
    from .escalate import resolve_ai_ocr_client

    _log = log or (lambda m: None)
    if not plan.pages:
        return {"pages": 0, "failed": 0, "files": 0, "usd": 0.0}
    client = resolve_ai_ocr_client(settings)
    if client is None:
        _log("[yellow]ai-ocr skipped[/yellow]: no OPENAI/ANTHROPIC key")
        return {"pages": 0, "failed": 0, "files": 0, "usd": 0.0, "skipped": "no_api_key"}
    model = client[1]
    cfg = pdf_pages.PageConfig.from_settings(settings)
    _log(f"[magenta]ai-ocr[/magenta] {plan.summary()} via {client[0]}/{model}")

    def one(page: dict[str, Any]) -> tuple[dict[str, Any], str, str | None]:
        try:
            return page, _ai_ocr_one(root / page["rel_path"], page["page_no"], client), None
        except Exception as e:
            return page, "", str(e)[:200]

    by_file: dict[int, list[dict[str, Any]]] = {}
    failed = 0
    with ThreadPoolExecutor(max_workers=AI_CONCURRENCY) as pool:
        for i, (page, text, err) in enumerate(pool.map(one, plan.pages), 1):
            failed += bool(err)
            new = apply_ai_result(page, text, model, cfg, err)
            by_file.setdefault(int(page["file_id"]), []).append(new)
            if i % 50 == 0 or i == len(plan.pages):
                _log(f"[dim]ai-ocr {i}/{len(plan.pages)}[/dim]")
    for file_id, pages in by_file.items():
        row = db.conn.execute("SELECT * FROM files WHERE id=?", (file_id,)).fetchone()
        db.upsert_pages(file_id, int(row["case_id"]), row["sha256"], pages)
        rebuild_file(db, embedder, row, log=_log)
    if failed:
        _log(f"[yellow]ai-ocr[/yellow] {failed} page(s) failed; they keep their previous text")
    return {"pages": len(plan.pages), "failed": failed, "files": len(by_file), "usd": plan.usd}
