"""Page-level PDF extraction.

Every PDF page is triaged with cheap signals (its own text layer, whether it
carries a page-sized raster image) and routed to the cheapest extractor that does
the job: the text layer, Tesseract for scans, nothing for blank pages. AI OCR is
not done here; it is a budgeted, worst-first pass over stored pages
(reprocess.py).

All work runs in short-lived external processes (pdftotext, pdfimages,
pdftoppm, tesseract) on one shared pool, so memory stays flat whatever the page
count, and the pages of one file spread over every core. Results come back as
page dicts that map one-to-one onto the `pages` table, which is also the
checkpoint: pages already stored for the same file content are not redone.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable

from .quality import page_text_score

LogFn = Callable[[str], None]

_TOOLS = ("pdftotext", "pdfimages", "pdftoppm", "tesseract")
WINDOW_PAGES = 50  # pages per pdftotext/pdfimages call, and per checkpoint
MAX_CHUNK_CHARS = 1800
MIN_CHUNK_CHARS = 400
BLANK_LETTERS = 10  # fewer letters than this after OCR: a blank / picture-only page
INK_LEVEL = 235     # 8x8 block mean darker than this counts as a mark
BLANK_INK = 0.01    # pages with less marked area than this are blank when OCR finds nothing
PAGE_TIMEOUT_SEC = 180
GRADES = ("poor", "fair", "good", "excellent")


@dataclass(frozen=True)
class PageConfig:
    """Triage and grading thresholds. Defaults are set from `marshal eval-ocr`."""

    rich_text_letters: int = 1200   # text layer this rich is kept even on a scanned page
    thin_text_letters: int = 80     # below this the page has no usable text layer
    scan_image_pixels: int = 1_000_000  # a raster this large makes the page a scan
    ocr_dpi: int = 300
    grade_excellent: float = 0.90
    grade_good: float = 0.80
    grade_fair: float = 0.70
    workers: int = 0                # Tesseract processes at once (0 = cores - 2)

    @classmethod
    def from_settings(cls, settings: Any | None) -> "PageConfig":
        if settings is None:
            return cls()
        d = cls()
        return cls(
            rich_text_letters=int(getattr(settings, "ocr_rich_text_letters", d.rich_text_letters)),
            thin_text_letters=int(getattr(settings, "ocr_thin_text_letters", d.thin_text_letters)),
            scan_image_pixels=int(getattr(settings, "ocr_scan_image_pixels", d.scan_image_pixels)),
            ocr_dpi=int(getattr(settings, "ocr_dpi", d.ocr_dpi)),
            grade_excellent=float(getattr(settings, "ocr_grade_excellent", d.grade_excellent)),
            grade_good=float(getattr(settings, "ocr_grade_good", d.grade_good)),
            grade_fair=float(getattr(settings, "ocr_grade_fair", d.grade_fair)),
            workers=int(getattr(settings, "ocr_page_workers", d.workers) or 0),
        )

    def grade(self, score: float | None) -> str | None:
        if score is None:
            return None
        if score >= self.grade_excellent:
            return "excellent"
        if score >= self.grade_good:
            return "good"
        if score >= self.grade_fair:
            return "fair"
        return "poor"


@dataclass
class Triage:
    page_no: int
    text: str        # the page's own text layer
    has_scan: bool   # carries a page-sized raster
    kind: str        # text | scan | mixed | blank


# --------------------------------------------------------------------------- tools


def available() -> bool:
    """True when every external tool this path needs is installed."""
    return all(shutil.which(t) for t in _TOOLS)


def default_workers() -> int:
    return max(2, (os.cpu_count() or 4) - 2)


_POOL: ThreadPoolExecutor | None = None
_POOL_SIZE = 0
_POOL_LOCK = threading.Lock()


def page_pool(workers: int = 0) -> ThreadPoolExecutor:
    """One pool for page OCR shared by every file in the process."""
    global _POOL, _POOL_SIZE
    workers = workers or default_workers()
    with _POOL_LOCK:
        if _POOL is None or _POOL_SIZE != workers:
            old = _POOL
            _POOL, _POOL_SIZE = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="pdfpage"), workers
            if old is not None:
                old.shutdown(wait=False)
        return _POOL


def _run(cmd: list[str], *, timeout: int = PAGE_TIMEOUT_SEC) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env["OMP_THREAD_LIMIT"] = "1"  # parallelism comes from many pages, not threads per page
    return subprocess.run(cmd, capture_output=True, timeout=timeout, env=env, check=False)


def letters(text: str) -> int:
    return sum(ch.isalpha() for ch in text or "")


# --------------------------------------------------------------------------- triage


def _window_text(path: Path, start: int, end: int) -> list[str]:
    res = _run(["pdftotext", "-layout", "-f", str(start), "-l", str(end), str(path), "-"], timeout=600)
    pages = res.stdout.decode("utf-8", errors="replace").split("\f")
    n = end - start + 1
    return [p.replace("\r", "") for p in (pages + [""] * n)[:n]]


def _window_scans(path: Path, start: int, end: int, min_pixels: int) -> set[int]:
    res = _run(["pdfimages", "-list", "-f", str(start), "-l", str(end), str(path)], timeout=600)
    scans: set[int] = set()
    for line in res.stdout.decode("utf-8", errors="replace").splitlines()[2:]:
        parts = line.split()
        if len(parts) < 5:
            continue
        try:
            page, width, height = int(parts[0]), int(parts[3]), int(parts[4])
        except ValueError:
            continue
        if width * height >= min_pixels:
            scans.add(page)
    return scans


def _norm_line(line: str) -> str:
    return " ".join(line.split()).lower()


def boilerplate_lines(texts: list[str], min_share: float = 0.25, min_pages: int = 4) -> frozenset[str]:
    """Lines repeated on many pages of one document: stamps, headers, footers.

    They say nothing about whether a page has content of its own; a page whose
    only text is a confidentiality stamp may carry its content as vector
    drawings or an image, and needs OCR.
    """
    if len(texts) < min_pages:
        return frozenset()
    seen: dict[str, int] = {}
    for t in texts:
        for line in {_norm_line(x) for x in (t or "").splitlines()}:
            if letters(line) >= 3:
                seen[line] = seen.get(line, 0) + 1
    need = max(min_pages, int(len(texts) * min_share))
    return frozenset(line for line, n in seen.items() if n >= need)


def content_letters(text: str, boilerplate: frozenset[str] = frozenset()) -> int:
    """Letters on the page outside document-wide boilerplate lines."""
    if not boilerplate:
        return letters(text)
    return sum(letters(x) for x in (text or "").splitlines() if _norm_line(x) not in boilerplate)


def classify(text: str, has_scan: bool, cfg: PageConfig, boilerplate: frozenset[str] = frozenset()) -> str:
    n = content_letters(text, boilerplate)
    if not has_scan:
        # No raster and no usable text layer: may be blank, or text drawn as vector
        # outlines. OCR decides (cheap on a blank page); "blank" is set after OCR.
        return "text" if n >= cfg.thin_text_letters else "scan"
    if n >= cfg.rich_text_letters:
        return "text"  # searchable scan: its OCR layer is already there
    return "mixed" if n >= cfg.thin_text_letters else "scan"


def needs_ocr(kind: str) -> bool:
    return kind in ("scan", "mixed")


def triage(path: Path, page_count: int, cfg: PageConfig | None = None) -> list[Triage]:
    """Text layer + scan detection for every page (fast: two poppler calls per 50 pages)."""
    cfg = cfg or PageConfig()
    texts: list[str] = []
    scans: set[int] = set()
    for start in range(1, page_count + 1, WINDOW_PAGES):
        end = min(page_count, start + WINDOW_PAGES - 1)
        texts += _window_text(path, start, end)
        scans |= _window_scans(path, start, end, cfg.scan_image_pixels)
    boiler = boilerplate_lines(texts)
    return [
        Triage(p, text, p in scans, classify(text, p in scans, cfg, boiler))
        for p, text in enumerate(texts, start=1)
    ]


# --------------------------------------------------------------------------- OCR


def _parse_tsv(tsv: str) -> float | None:
    """Mean word confidence (0-1) from Tesseract TSV output."""
    confs: list[float] = []
    for line in tsv.splitlines()[1:]:
        cols = line.split("\t")
        if len(cols) < 12 or not cols[11].strip():
            continue
        try:
            c = float(cols[10])
        except ValueError:
            continue
        if c >= 0:
            confs.append(c)
    return sum(confs) / len(confs) / 100.0 if confs else None


def ink_ratio(png: Path) -> float | None:
    """Share of the page that carries marks (8x8-block means darker than near-white).

    Block averaging ignores isolated speckle, so a blank scan stays near 0 while a
    faded or blurred page of text does not. None if PIL is unavailable.
    """
    try:
        from PIL import Image
    except ImportError:
        return None
    with Image.open(png) as im:
        g = im.convert("L")
        small = g.resize((max(1, g.width // 8), max(1, g.height // 8)), Image.BOX)
        hist = small.histogram()
    total = sum(hist) or 1
    return sum(hist[:INK_LEVEL]) / total


def ocr_page(path: Path, page: int, dpi: int = 300) -> tuple[str, float | None, float | None]:
    """Render one page and OCR it with Tesseract: (text, mean word confidence, ink ratio)."""
    with tempfile.TemporaryDirectory(prefix="marshal-page-") as td:
        base = Path(td) / "p"
        r = _run(["pdftoppm", "-r", str(dpi), "-gray", "-png", "-singlefile",
                  "-f", str(page), "-l", str(page), str(path), str(base)])
        img = base.with_suffix(".png")
        if r.returncode != 0 or not img.exists():
            raise RuntimeError(f"pdftoppm page {page}: {r.stderr.decode(errors='replace')[:300]}")
        out = Path(td) / "o"
        r = _run(["tesseract", str(img), str(out), "--psm", "3", "-l", "eng", "txt", "tsv"])
        if r.returncode != 0:
            raise RuntimeError(f"tesseract page {page}: {r.stderr.decode(errors='replace')[:300]}")
        text = out.with_suffix(".txt").read_text(encoding="utf-8", errors="replace")
        tsv = out.with_suffix(".tsv")
        conf = _parse_tsv(tsv.read_text(encoding="utf-8", errors="replace")) if tsv.exists() else None
        return text, conf, ink_ratio(img)


# --------------------------------------------------------------------------- scoring


def score_text_layer(text: str) -> float | None:
    s = page_text_score(text)
    return 1.0 if s is None and letters(text) else s


def score_ocr(text: str, conf: float | None) -> float | None:
    """Tesseract confidence combined with text plausibility (the lower wins)."""
    s = page_text_score(text)
    vals = [v for v in (conf, s) if v is not None]
    return min(vals) if vals else None


def tidy(text: str) -> str:
    """Collapse layout padding: runs of spaces to two, 3+ blank lines to one."""
    text = re.sub(r"[ \t]{3,}", "  ", (text or "").replace("\r", ""))
    text = re.sub(r"[ \t]+\n", "\n", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def _attempt(extractor: str, score: float | None, text: str, error: str | None = None) -> dict[str, Any]:
    a: dict[str, Any] = {"extractor": extractor, "score": score, "chars": len(text or ""),
                         "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    if error:
        a["error"] = error[:200]
    return a


def page_from_text_layer(t: Triage, cfg: PageConfig) -> dict[str, Any]:
    text = tidy(t.text)
    if t.kind == "blank":
        return {"page_no": t.page_no, "kind": "blank", "extractor": "text_layer", "text": text,
                "score": None, "grade": None, "attempts": []}
    score = score_text_layer(text)
    return {"page_no": t.page_no, "kind": t.kind, "extractor": "text_layer", "text": text,
            "score": score, "grade": cfg.grade(score), "attempts": [_attempt("text_layer", score, text)]}


def page_from_ocr(
    t: Triage, ocr_text: str, conf: float | None, cfg: PageConfig, ink: float | None = None
) -> dict[str, Any]:
    layer, ocr = tidy(t.text), tidy(ocr_text)
    o_score = score_ocr(ocr, conf)
    attempts = [_attempt("tesseract", o_score, ocr)]
    # Keep the text layer only when it carries more real text than the OCR found.
    if letters(layer) > letters(ocr):
        text, extractor, score = layer, "text_layer", score_text_layer(layer)
        attempts.insert(0, _attempt("text_layer", score, layer))
    else:
        text, extractor, score = ocr, "tesseract", o_score
    if letters(text) < BLANK_LETTERS and letters(ocr) < BLANK_LETTERS:
        if ink is not None and ink >= BLANK_INK:
            # Marks on the page but OCR read nothing: unreadable, not blank. Worst
            # score so budgeted AI OCR reaches it first.
            grade, score, kind = "poor", 0.0, t.kind
            attempts[-1]["unreadable"] = True
        else:
            # Nothing on the page (blank or separator): no grade, no escalation.
            grade, score, kind = None, None, "blank" if not letters(text) else t.kind
    else:
        grade, kind = cfg.grade(score), t.kind
    return {"page_no": t.page_no, "kind": kind, "extractor": extractor, "text": text,
            "score": score, "grade": grade, "attempts": attempts}


def page_failed(t: Triage, error: str) -> dict[str, Any]:
    text = tidy(t.text)
    return {"page_no": t.page_no, "kind": t.kind, "extractor": "text_layer", "text": text,
            "score": 0.0, "grade": "poor", "attempts": [_attempt("tesseract", None, "", error)]}


# --------------------------------------------------------------------------- extraction


def extract_pages(
    path: Path,
    page_count: int,
    *,
    cfg: PageConfig | None = None,
    triaged: list[Triage] | None = None,
    done: Iterable[int] = (),
    on_window: Callable[[list[dict[str, Any]]], None] | None = None,
    log: LogFn | None = None,
) -> list[dict[str, Any]]:
    """Extract every page not in `done`; returns page dicts in page order.

    on_window receives each finished window's pages (in order) so the caller can
    store them as a checkpoint.
    """
    if not available():
        raise RuntimeError("page extraction needs pdftotext, pdfimages, pdftoppm and tesseract")
    cfg = cfg or PageConfig()
    started = time.monotonic()
    done = set(done)
    tri = triaged if triaged is not None else triage(path, page_count, cfg)
    todo = [t for t in tri if t.page_no not in done]
    ocr = [t for t in todo if needs_ocr(t.kind)]
    if log:
        resumed = f", {len(done)} already done" if done else ""
        log(
            f"[cyan]pdf pages[/cyan] {path.name}: {page_count} pages{resumed}, "
            f"{sum(1 for t in todo if t.kind == 'text')} text, {len(ocr)} to OCR, "
            f"{sum(1 for t in todo if t.kind == 'blank')} blank"
        )
    pool = page_pool(cfg.workers)
    futs: dict[int, Future] = {t.page_no: pool.submit(ocr_page, path, t.page_no, cfg.ocr_dpi) for t in ocr}
    out: list[dict[str, Any]] = []
    n_ocr = 0
    try:
        for w in range(0, len(todo), WINDOW_PAGES):
            window: list[dict[str, Any]] = []
            for t in todo[w : w + WINDOW_PAGES]:
                if t.page_no in futs:
                    try:
                        res = futs[t.page_no].result()
                        text, conf = res[0], res[1]
                        ink = res[2] if len(res) > 2 else None
                        window.append(page_from_ocr(t, text, conf, cfg, ink))
                    except Exception as e:
                        window.append(page_failed(t, str(e)))
                    n_ocr += 1
                else:
                    window.append(page_from_text_layer(t, cfg))
            out.extend(window)
            if on_window:
                on_window(window)
            if log and ocr:
                elapsed = time.monotonic() - started
                eta = elapsed / max(n_ocr, 1) * (len(ocr) - n_ocr)
                log(f"[dim]pages {len(out)}/{len(todo)}[/dim] {path.name} (~{eta / 60:.0f} min left)")
    except BaseException:
        for f in futs.values():
            f.cancel()
        raise
    failed = [p["page_no"] for p in out if any(a.get("error") for a in p["attempts"])]
    if failed and log:
        log(f"[yellow]pdf pages[/yellow] {path.name}: OCR failed on {len(failed)} page(s): {failed[:10]}")
    return out


# --------------------------------------------------------------------------- Bates + chunks

_STAMP_RE = re.compile(r"\b([A-Za-z]{2,12})[ _-]?(\d{5,9})\b")


def _bates_rx(prefix: str) -> re.Pattern[str]:
    return re.compile(rf"(?i)\b{re.escape(prefix)}[ _-]?\d{{4,9}}\b")


def detect_bates_prefix(texts: list[str], min_share: float = 0.5) -> str | None:
    """The Bates prefix stamped at the foot of most pages (e.g. ABC in ABC001234)."""
    counts: dict[str, int] = {}
    seen: dict[str, str] = {}
    with_text = 0
    for text in texts:
        lines = [ln for ln in (text or "").splitlines() if ln.strip()]
        if not lines:
            continue
        with_text += 1
        for pre in {m.group(1) for ln in lines[-4:] for m in _STAMP_RE.finditer(ln)}:
            counts[pre.lower()] = counts.get(pre.lower(), 0) + 1
            seen.setdefault(pre.lower(), pre)
    if not counts or not with_text:
        return None
    key, n = max(counts.items(), key=lambda kv: kv[1])
    return seen[key] if n >= max(2, min_share * with_text) else None


def page_bates_regex(file_bates: str | None, texts: list[str] | None = None) -> re.Pattern[str] | None:
    if file_bates:
        m = re.match(r"\s*([A-Za-z]{2,12})", file_bates)
        if m:
            return _bates_rx(m.group(1))
    prefix = detect_bates_prefix(texts or [])
    return _bates_rx(prefix) if prefix else None


def page_bates(text: str, rx: re.Pattern[str] | None) -> str | None:
    if rx is None:
        return None
    hits = rx.findall(text or "")
    return re.sub(r"\s+", "", hits[-1]) if hits else None  # stamps sit at the page foot


def assign_bates(pages: list[dict[str, Any]], file_bates: str | None) -> None:
    """Set each page's own Bates stamp (in place)."""
    rx = page_bates_regex(file_bates, [p.get("text") or "" for p in pages])
    for p in pages:
        p["bates"] = page_bates(p.get("text") or "", rx)


def _split_page(text: str) -> list[str]:
    text = (text or "").strip()
    out: list[str] = []
    while text:
        piece = text[:MAX_CHUNK_CHARS]
        if len(text) > MAX_CHUNK_CHARS:
            cut = piece.rfind("\n\n")
            if cut < MAX_CHUNK_CHARS // 3:
                cut = piece.rfind("\n")
            if cut > MAX_CHUNK_CHARS // 3:
                piece = piece[:cut]
        out.append(piece.strip())
        text = text[len(piece):].strip()
    return [p for p in out if p]


def build_chunks(pages: list[tuple[int, str, str | None]], file_bates: str | None) -> list[dict[str, Any]]:
    """(page_no, text, bates) → chunks; short neighbouring pages merge."""
    chunks: list[dict[str, Any]] = []
    for page_no, text, bates in pages:
        for piece in _split_page(text):
            last = chunks[-1] if chunks else None
            if (
                last is not None
                and last["page_end"] == page_no - 1
                and (len(last["text"]) < MIN_CHUNK_CHARS or len(piece) < MIN_CHUNK_CHARS)
                and len(last["text"]) + len(piece) + 2 <= MAX_CHUNK_CHARS
            ):
                last["text"] += "\n\n" + piece
                last["page_end"] = page_no
                continue
            chunks.append({"text": piece, "page_start": page_no, "page_end": page_no,
                           "heading": None, "bates": bates or file_bates})
    return chunks


def chunks_from_pages(pages: list[dict[str, Any]], file_bates: str | None) -> list[dict[str, Any]]:
    ordered = sorted(pages, key=lambda p: p["page_no"])
    return build_chunks([(p["page_no"], p.get("text") or "", p.get("bates")) for p in ordered], file_bates)


# --------------------------------------------------------------------------- file-level quality


def file_quality(pages: list[dict[str, Any]]) -> dict[str, Any]:
    """files.meta quality fields derived from pages (page-weighted)."""
    graded = [p for p in pages if p.get("grade") in GRADES]
    scores = [float(p["score"]) for p in graded if isinstance(p.get("score"), (int, float))]
    by_grade = {g: sum(1 for p in graded if p["grade"] == g) for g in GRADES}
    by_ext: dict[str, int] = {}
    for p in pages:
        by_ext[p.get("extractor") or "none"] = by_ext.get(p.get("extractor") or "none", 0) + 1
    mean = sum(scores) / len(scores) if scores else None
    poor_share = by_grade["poor"] / len(graded) if graded else 0.0
    reasons = []
    if by_grade["poor"]:
        reasons.append(f"poor_pages={by_grade['poor']}")
    if by_grade["fair"]:
        reasons.append(f"fair_pages={by_grade['fair']}")
    return {
        "quality_score": round(mean, 3) if mean is not None else None,
        "quality_reasons": reasons,
        "quality_metrics": {
            "page_count": len(pages),
            "pages_by_grade": by_grade,
            "pages_by_extractor": by_ext,
            "poor_share": round(poor_share, 3),
            "chars": sum(len(p.get("text") or "") for p in pages),
        },
    }


# --------------------------------------------------------------------------- compatibility


def extract(
    path: Path,
    page_count: int,
    *,
    file_bates: str | None = None,
    workers: int = 0,
    log: LogFn | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Whole-file convenience: (chunks, confidence) without storing pages."""
    cfg = PageConfig(workers=workers)
    pages = extract_pages(path, page_count, cfg=cfg, log=log)
    assign_bates(pages, file_bates)
    conf = {
        "page_count": page_count,
        "pages": {p["page_no"]: {"mean_grade": p["grade"], "low_grade": p["grade"],
                                 "ocr_score": p["score"], "source": p["extractor"]} for p in pages},
        **file_quality(pages),
    }
    return chunks_from_pages(pages, file_bates), conf
