"""OCR evaluation: generated corpus + accuracy report (docs/INGEST_PAGES_DESIGN.md §8).

The corpus is synthetic (made-up text rendered into PDFs) so it can be shared and
committed; no case material. Each page class stresses one routing decision:

  born_digital     real text layer, no image            → expect kind "text"
  searchable_scan  scan image + a full OCR text layer   → expect kind "text"
  clean_scan       scan image, no text layer            → expect kind "scan"
  noisy_scan       skew, blur, speckle, heavy JPEG      → expect kind "scan"
  fax              low-res 1-bit                        → expect kind "scan"
  degraded_scan    very low res, heavy blur, faded      → expect kind "scan" (poor OCR)
  table_scan       ruled grid of short cells            → expect kind "scan"
  stamp_scan       scan + text layer holding only the
                   Bates/confidential footer            → expect kind "scan"
  blank            empty page                           → expect kind "blank"

Accuracy is word error rate (WER) on normalised words against the source text.
"""

from __future__ import annotations

import io
import json
import random
import statistics
import zlib
from pathlib import Path
from typing import Any

from . import pdf_pages

EXPECTED_KIND = {
    "born_digital": "text",
    "searchable_scan": "text",
    "clean_scan": "scan",
    "noisy_scan": "scan",
    "fax": "scan",
    "degraded_scan": "scan",
    "table_scan": "scan",
    "stamp_scan": "scan",
    "blank": "blank",
}

_WORDS = (
    "the quarterly report was reviewed by the committee before the annual meeting "
    "shipping schedule inventory count warehouse delivery invoice payment terms "
    "the contract requires written notice within thirty days of any change in "
    "account balance statement period customer service reference number attached "
    "please find enclosed the updated schedule and the revised project budget "
    "maintenance request building access parking permit visitor log office hours "
    "the vendor agreed to provide training materials and support for the system "
    "minutes of the board meeting approved the proposal and the next steps listed "
    "the team will follow up with the client regarding the outstanding items"
).split()

PAGE_W, PAGE_H = 612, 792       # points (US letter)
DPI = 200
PX_W, PX_H = PAGE_W * DPI // 72, PAGE_H * DPI // 72


# --------------------------------------------------------------------------- text


def _lines(rng: random.Random, n: int = 24, width: int = 68) -> list[str]:
    out = []
    for _ in range(n):
        words: list[str] = []
        while len(" ".join(words)) < width - 8:
            w = rng.choice(_WORDS)
            if rng.random() < 0.06:
                w = str(rng.randint(10, 9999))
            words.append(w.capitalize() if not words else w)
        out.append(" ".join(words))
    return out


def _stamp(rng: random.Random, n: int) -> str:
    return f"EVAL{100000 + n:06d}"


# --------------------------------------------------------------------------- images


def _font(size: int):
    from PIL import ImageFont

    for name in ("DejaVuSans.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
                 "/System/Library/Fonts/Supplemental/Arial.ttf", "Arial.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    return ImageFont.load_default()


def _render(lines: list[str], footer: str | None = None, table: list[list[str]] | None = None):
    from PIL import Image, ImageDraw

    img = Image.new("L", (PX_W, PX_H), 255)
    d = ImageDraw.Draw(img)
    f = _font(30)
    y = 160
    if table:
        cw, ch = 300, 70
        x0 = 140
        for r, row in enumerate(table):
            for c, cell in enumerate(row):
                x, yy = x0 + c * cw, y + r * ch
                d.rectangle([x, yy, x + cw, yy + ch], outline=0, width=2)
                d.text((x + 14, yy + 18), cell, fill=0, font=f)
    else:
        for ln in lines:
            d.text((140, y), ln, fill=0, font=f)
            y += 50
    if footer:
        d.text((PX_W - 520, PX_H - 120), footer, fill=0, font=f)
    return img


def _degrade(img, rng: random.Random, kind: str):
    from PIL import Image, ImageFilter

    if kind == "noisy":
        img = img.rotate(rng.uniform(-1.5, 1.5), expand=False, fillcolor=255)
        img = img.filter(ImageFilter.GaussianBlur(1.1))
        px = img.load()
        for _ in range(PX_W * PX_H // 250):
            px[rng.randrange(PX_W), rng.randrange(PX_H)] = rng.choice((0, 90, 255))
    elif kind == "degraded":
        from PIL import ImageEnhance

        # Severity varies page to page, from readable-with-errors to unreadable, so
        # the score/accuracy curve has points across its whole range.
        sev = rng.random()
        f = 2.0 + 1.8 * sev
        small = img.resize((int(PX_W / f), int(PX_H / f)), Image.BILINEAR)
        small = small.filter(ImageFilter.GaussianBlur(0.3 + 1.2 * sev))
        img = ImageEnhance.Contrast(small.resize((PX_W, PX_H), Image.BILINEAR)).enhance(0.85 - 0.6 * sev)
        px = img.load()
        for _ in range(PX_W * PX_H // 120):
            px[rng.randrange(PX_W), rng.randrange(PX_H)] = rng.choice((60, 200))
    elif kind == "fax":
        small = img.resize((PX_W // 2, PX_H // 2), Image.BILINEAR)
        small = small.point(lambda v: 255 if v > 150 else 0)
        img = small.resize((PX_W, PX_H), Image.NEAREST)
    return img


def _jpeg(img, quality: int) -> bytes:
    buf = io.BytesIO()
    img.convert("L").save(buf, "JPEG", quality=quality)
    return buf.getvalue()


# --------------------------------------------------------------------------- minimal PDF writer


def _esc(s: str) -> str:
    return s.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def write_pdf(path: Path, pages: list[dict[str, Any]]) -> None:
    """pages: [{"jpeg": bytes|None, "text": [(x, y, size, str)], "invisible": bool}]"""
    objs: list[bytes] = []

    def add(b: bytes) -> int:
        objs.append(b)
        return len(objs)

    font = add(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>")
    kids: list[int] = []
    pages_ref = len(objs) + 1 + 0  # placeholder; fixed below
    page_entries = []
    for pg in pages:
        res_x = b""
        ops = []
        if pg.get("jpeg"):
            data = pg["jpeg"]
            img = add(
                b"<< /Type /XObject /Subtype /Image /Width %d /Height %d /ColorSpace /DeviceGray "
                b"/BitsPerComponent 8 /Filter /DCTDecode /Length %d >>\nstream\n" % (PX_W, PX_H, len(data))
                + data + b"\nendstream"
            )
            res_x = b"/XObject << /Im0 %d 0 R >>" % img
            ops.append(f"q {PAGE_W} 0 0 {PAGE_H} 0 0 cm /Im0 Do Q")
        if pg.get("text"):
            ops.append("BT")
            if pg.get("invisible"):
                ops.append("3 Tr")
            for x, y, size, s in pg["text"]:
                ops.append(f"/F0 {size} Tf 1 0 0 1 {x} {y} Tm ({_esc(s)}) Tj")
            ops.append("ET")
        content = zlib.compress("\n".join(ops).encode("latin-1", errors="replace"))
        cref = add(b"<< /Length %d /Filter /FlateDecode >>\nstream\n" % len(content) + content + b"\nendstream")
        page_entries.append((cref, res_x))
    pages_obj_no = len(objs) + len(page_entries) + 1
    for cref, res_x in page_entries:
        kids.append(add(
            b"<< /Type /Page /Parent %d 0 R /MediaBox [0 0 %d %d] /Contents %d 0 R "
            b"/Resources << /Font << /F0 %d 0 R >> %s >> >>" % (pages_obj_no, PAGE_W, PAGE_H, cref, font, res_x)
        ))
    assert add(b"<< /Type /Pages /Kids [%s] /Count %d >>" % (
        b" ".join(b"%d 0 R" % k for k in kids), len(kids))) == pages_obj_no
    catalog = add(b"<< /Type /Catalog /Pages %d 0 R >>" % pages_obj_no)
    del pages_ref

    out = io.BytesIO()
    out.write(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = []
    for i, b in enumerate(objs, 1):
        offsets.append(out.tell())
        out.write(b"%d 0 obj\n" % i + b + b"\nendobj\n")
    xref = out.tell()
    out.write(b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1))
    for off in offsets:
        out.write(b"%010d 00000 n \n" % off)
    out.write(b"trailer\n<< /Size %d /Root %d 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, catalog, xref))
    path.write_bytes(out.getvalue())


def _text_ops(lines: list[str], footer: str | None = None) -> list[tuple[int, int, int, str]]:
    ops = [(50, 740 - i * 18, 11, ln) for i, ln in enumerate(lines)]
    if footer:
        ops.append((420, 40, 11, footer))
    return ops


# --------------------------------------------------------------------------- corpus


def make_corpus(folder: Path, *, pages_per_class: int = 12, seed: int = 7) -> Path:
    """Write one PDF per page class plus truth.json; returns folder."""
    rng = random.Random(seed)
    folder.mkdir(parents=True, exist_ok=True)
    truth: dict[str, Any] = {"seed": seed, "files": []}
    n = 0
    for cls in EXPECTED_KIND:
        pdf_pages_spec: list[dict[str, Any]] = []
        truths: list[dict[str, Any]] = []
        for _ in range(pages_per_class):
            n += 1
            lines = _lines(rng)
            stamp = _stamp(rng, n)
            footer = f"CONFIDENTIAL {stamp}"
            if cls == "blank":
                spec, text = {"text": []}, ""
            elif cls == "born_digital":
                spec, text = {"text": _text_ops(lines, footer)}, "\n".join(lines + [footer])
            elif cls == "table_scan":
                rows = [[rng.choice(_WORDS), str(rng.randint(1, 999)), rng.choice(_WORDS)] for _ in range(14)]
                spec = {"jpeg": _jpeg(_render([], footer, table=rows), 75)}
                text = "\n".join(" ".join(r) for r in rows) + "\n" + footer
            else:
                img = _render(lines, footer)
                quality = 75
                if cls == "noisy_scan":
                    img, quality = _degrade(img, rng, "noisy"), 30
                elif cls == "fax":
                    img = _degrade(img, rng, "fax")
                elif cls == "degraded_scan":
                    img, quality = _degrade(img, rng, "degraded"), 25
                spec = {"jpeg": _jpeg(img, quality)}
                text = "\n".join(lines + [footer])
                if cls == "searchable_scan":
                    spec.update(text=_text_ops(lines, footer), invisible=True)
                elif cls == "stamp_scan":
                    spec.update(text=_text_ops([], footer))
            pdf_pages_spec.append(spec)
            truths.append({"page_no": len(truths) + 1, "class": cls, "text": text})
        name = f"{cls}.pdf"
        write_pdf(folder / name, pdf_pages_spec)
        truth["files"].append({"file": name, "pages": truths})
    (folder / "truth.json").write_text(json.dumps(truth, indent=1), encoding="utf-8")
    return folder


# --------------------------------------------------------------------------- scoring


def _words(text: str) -> list[str]:
    import re

    return re.findall(r"[a-z0-9]+", (text or "").lower())


def wer(ref: str, hyp: str) -> float:
    """Word error rate (Levenshtein on words / reference length); 0 for empty both."""
    r, h = _words(ref), _words(hyp)
    if not r:
        return 0.0 if not h else 1.0
    prev = list(range(len(h) + 1))
    for i, rw in enumerate(r, 1):
        cur = [i] + [0] * len(h)
        for j, hw in enumerate(h, 1):
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (rw != hw))
        prev = cur
    return min(1.0, prev[-1] / len(r))


def evaluate(folder: Path, settings: Any | None = None) -> dict[str, Any]:
    """Run triage + extraction on a corpus and compare with truth.json."""
    truth = json.loads((folder / "truth.json").read_text(encoding="utf-8"))
    cfg = pdf_pages.PageConfig.from_settings(settings)
    rows: list[dict[str, Any]] = []
    for f in truth["files"]:
        path = folder / f["file"]
        got = {p["page_no"]: p for p in pdf_pages.extract_pages(path, len(f["pages"]), cfg=cfg)}
        for t in f["pages"]:
            p = got[t["page_no"]]
            rows.append({
                "file": f["file"], "page_no": t["page_no"], "class": t["class"],
                "expected_kind": EXPECTED_KIND.get(t["class"]), "kind": p["kind"],
                "extractor": p["extractor"], "score": p["score"], "grade": p["grade"],
                "wer": round(wer(t["text"], p["text"]), 4),
            })
    return {"config": cfg.__dict__, "pages": rows, "by_class": _by_class(rows), "by_grade": _by_grade(rows),
            "score_buckets": _buckets(rows)}


def _by_class(rows: list[dict[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for cls in dict.fromkeys(r["class"] for r in rows):
        rs = [r for r in rows if r["class"] == cls]
        grades: dict[str, int] = {}
        for r in rs:
            grades[r["grade"] or "none"] = grades.get(r["grade"] or "none", 0) + 1
        out[cls] = {
            "pages": len(rs),
            "kind_ok": sum(r["kind"] == r["expected_kind"] for r in rs) / len(rs),
            "wer_mean": round(statistics.mean(r["wer"] for r in rs), 4),
            "wer_max": max(r["wer"] for r in rs),
            "grades": grades,
        }
    return out


def _by_grade(rows: list[dict[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for g in (*pdf_pages.GRADES, None):
        rs = [r for r in rows if r["grade"] == g and r["class"] != "blank"]
        if rs:
            out[g or "none"] = {"pages": len(rs), "wer_mean": round(statistics.mean(r["wer"] for r in rs), 4)}
    return out


def _buckets(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    scored = [r for r in rows if isinstance(r["score"], (int, float)) and r["class"] != "blank"]
    for lo in [i / 20 for i in range(20)]:
        rs = [r for r in scored if lo <= r["score"] < lo + 0.05 or (lo == 0.95 and r["score"] >= 1.0)]
        if rs:
            out.append({"score_from": lo, "pages": len(rs), "wer_mean": round(statistics.mean(r["wer"] for r in rs), 4)})
    return out


def format_report(report: dict[str, Any]) -> str:
    lines = ["class             pages  kind_ok  wer_mean  wer_max  grades"]
    for cls, s in report["by_class"].items():
        lines.append(
            f"{cls:<17} {s['pages']:>5}  {s['kind_ok']:>7.0%}  {s['wer_mean']:>8.3f}  {s['wer_max']:>7.3f}  "
            + ", ".join(f"{g}={n}" for g, n in s["grades"].items())
        )
    lines.append("")
    lines.append("grade       pages  wer_mean   (does the grade predict accuracy?)")
    for g, s in report["by_grade"].items():
        lines.append(f"{g:<10} {s['pages']:>6}  {s['wer_mean']:>8.3f}")
    lines.append("")
    lines.append("score from  pages  wer_mean")
    for b in report["score_buckets"]:
        lines.append(f"{b['score_from']:>10.2f} {b['pages']:>6}  {b['wer_mean']:>8.3f}")
    return "\n".join(lines)
