# Page-level ingest: design

Status: approved 2026-12-12; built on branch `ingest-perf` (see checklist).
Build checklist at the end; tick items as they land so a later session can resume.

## Why

Ingest treats a *file* as the unit of work and Docling as the default extractor.
That breaks on real productions:

- Docling runs layout, table and OCR models on every page: ~15 s/page on a
  CPU-only box. A scanned production of a few thousand pages was heading for many hours,
  and the loaded converters held ~28 GB (swap full, OOM risk).
- Work is lost on interruption: a killed run restarts a file from page 1.
- AI OCR escalation is capped at 25 pages per file. Too few for a 3,000-page
  file, too loose for a 3-page one, and it does not prioritise the worst pages.
- Per-page results are not stored, so "re-OCR the bad pages" needs a full
  re-extraction or a one-off script (`tools/reocr_poor_pages.py`).
- Thresholds (what counts as a scan, what counts as poor OCR) were tuned by eye
  on one case. Nothing measures whether they generalise.

A first fix (`pdf_pages.py`, commit 991952e) routes PDFs of 150+ pages through
the page text layer + Tesseract. It made that production take minutes instead
of hours, but it is still file-level (an arbitrary page cutoff) and its
thresholds are uncalibrated. This design generalises it.

## Goals

1. The page is the unit of extraction, storage, quality and reprocessing.
2. Each page gets the cheapest extractor that does the job well, whatever the
   file's length.
3. AI spend is a per-case budget spent on the worst pages first, always with a
   cost preview.
4. Stopping a run never wastes finished work; reruns do only what is missing.
5. Thresholds come from a measured evaluation set, not from one case.
6. Memory stays bounded regardless of file size or worker count.

Non-goals: GPU support, handwriting recognition, changing search/MCP APIs
(they keep reading `chunks`).

## Design

### 1. `pages` table

```sql
CREATE TABLE IF NOT EXISTS pages (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
  case_id INTEGER NOT NULL REFERENCES cases(id) ON DELETE CASCADE,
  page_no INTEGER NOT NULL,          -- 1-based
  kind TEXT,                         -- text | scan | mixed | blank
  extractor TEXT,                    -- text_layer | tesseract | docling | ai:<model>
  text TEXT NOT NULL DEFAULT '',
  bates TEXT,
  score REAL,                        -- 0..1 extraction confidence (see §4)
  grade TEXT,                        -- excellent | good | fair | poor | NULL (blank)
  attempts TEXT,                     -- JSON list of {extractor, score, chars, at, error}
  file_sha256 TEXT NOT NULL,         -- page rows are valid only for this file content
  updated_at TEXT,
  UNIQUE(file_id, page_no)
);
CREATE INDEX IF NOT EXISTS idx_pages_case_grade ON pages(case_id, grade);
```

- Written as pages finish (per window), so it doubles as the checkpoint (§6).
- Chunks for paged files are rebuilt from `pages` (§5); `chunks` stays the
  search/MCP surface, unchanged.
- Non-paged inputs (docx, spreadsheets, media, email) do not use `pages`.
  Images are a one-page document.

### 2. Per-page triage and routing (all PDFs)

For every PDF, regardless of length, in windows of 50 pages:

1. `pdftotext -layout` → text layer per page; `pdfimages -list` → raster images
   per page.
2. Classify each page:
   - `blank`: no text layer letters, no large image (or OCR finds nothing).
   - `text`: text layer is rich (letters ≥ `ocr.rich_text_letters`) → keep it.
   - `scan`: a page-sized raster and a thin text layer (only a stamp) → OCR.
   - `mixed`: some real text and a page-sized raster → OCR, keep whichever has
     more letters (scored, §4).
3. Route: `text` → text layer; `scan`/`mixed` → Tesseract (one process per page,
   shared pool); `blank` → nothing.
4. Layout pass (optional): Docling only adds value on born-digital pages with
   tables or complex layout. Files whose pages are mostly `text` and that are
   at most `ocr.layout_max_pages` (default 60) long go through Docling as a whole
   for structure (tables, headings), with the page path as fallback on error.
   Longer born-digital files use the text layer (`-layout` keeps column
   alignment). Scans never go through Docling.

Non-PDF documents (docx, pptx, html, xlsx…) keep the Docling path.

### 3. Extractors

| Extractor | Used for | Cost |
|---|---|---|
| `text_layer` | pages with a real text layer | free, ms/page |
| `tesseract` | scans, mixed pages | free, ~2-4 core-s/page |
| `docling` | short born-digital PDFs (layout), non-PDF docs | free, ~15 s/page CPU |
| `ai:<model>` | escalation only (§7) | ~$0.006/page (gpt-4o-mini) |

All share one interface: `extract(page) -> (text, score, details)`.

### 4. Scores and grades

One 0..1 `score` per page, comparable across extractors:

- `text_layer`: text-quality heuristics only (letter ratio, garbage tokens,
  mojibake) from `quality.py`, applied per page.
- `tesseract`: mean word confidence from TSV, combined with the same text
  heuristics (min of the two).
- `ai:*`: text heuristics only (the model gives no confidence).

`grade` = thresholds on `score` (`ocr.grade_thresholds`, default
excellent ≥ 0.90, good ≥ 0.75, fair ≥ 0.55, else poor). The thresholds and the
triage cut-offs are knobs, set from the evaluation (§8), not guessed.

File-level `quality_score` in `files.meta` is derived from pages (page-weighted
mean, share of poor pages) so existing UI keeps working.

### 5. Chunks from pages

`build_chunks(pages)`: page text is tidied (layout padding collapsed), split at
`MAX_CHUNK_CHARS` (1800) on blank lines, and short neighbouring pages merge
(< 400 chars) within the limit. Each chunk keeps `page_start/page_end` and the
first page's Bates. Per-page Bates comes from the file-name prefix, else a
prefix detected from page footers (on ≥ 50 % of text pages).

Rebuilding chunks re-embeds only chunks whose text changed (hash match on
existing chunk text → reuse vector).

### 6. Resumable, bounded work

- A file whose `sha256` is unchanged and whose `pages` rows cover every page
  skips extraction; only chunking/embedding run if chunks are missing.
- A partially extracted file resumes at the first missing page window.
- One shared page pool for local OCR (size `ocr.page_workers`, default
  cores − 2) for the whole run; file workers enqueue pages instead of each
  owning a converter. Docling conversions stay on their own small pool.
- Memory guard: before starting a Docling job, if available memory is below
  `ingest.min_free_mb` (default 4096), wait; never more Docling converters than
  `ingest.docling_slots` (default 2).

### 7. Budgeted AI escalation

Replaces the per-file 25-page cap.

- `ocr.escalate_budget_usd` per case run (default 10) and
  `ocr.escalate_grades` (default `["poor"]`).
- After extraction, ingest collects candidate pages across the case, orders
  them worst score first, and spends until the budget runs out. Pages not
  reached are reported (`escalate_wanted`), never silently dropped.
- AI text replaces a page's text only if it scores higher; every attempt is
  kept in `pages.attempts`.
- New command:

  ```
  marshal reprocess --slug CASE [--file SUBSTR] [--grades poor,fair]
                    [--engine ai|tesseract] [--budget 10] [--dry-run]
  ```

  Always prints pages and estimated cost first; `--dry-run` stops there.
  Rebuilds chunks and embeddings for touched files only. Replaces
  `tools/reocr_poor_pages.py`.
- `marshal estimate` uses the same per-page price table (`knobs.toml [pricing]`,
  vision price corrected to ~$0.006/page for gpt-4o-mini).

### 8. Evaluation set (anti-overfitting)

`marshal eval-ocr [--corpus DIR]` measures word error rate (WER) and
routing accuracy per page class.

- Default corpus is generated, never real case material: `tools/make_ocr_corpus.py`
  renders known text into PDFs as born-digital pages, clean scans, noisy scans
  (blur, skew, JPEG, salt noise, low DPI), fax-like 1-bit pages, stamp-only
  scans with a text-layer footer, mixed pages, blank pages, tables. Ground truth
  is the source text.
- Users can add real labelled pages locally (`<data_dir>/ocr_eval/`), never
  committed.
- Output: WER and grade distribution per class, confusion of triage class vs
  truth, and how well `score` predicts WER (WER per grade and per score bucket). The
  grade thresholds are chosen from the score/WER curve (results below).
- A test pins the routing decisions on the generated corpus so threshold
  changes are deliberate.

### 9. Media containers

DVD `VIDEO_TS` folders: `VTS_xx_1..n.VOB` are one title split in 1 GB parts and
`VIDEO_TS.VOB` is usually a menu. Treat the folder as one media item: concat the
title VOBs (`ffmpeg -i "concat:a.VOB|b.VOB"`) for transcription; skip menu-only
VOBs with no audio stream, rather than failing. Generic rule: when ffmpeg fails
to decode audio, probe streams and record `no_audio_stream` instead of an error.

### 10. Provenance in the product

`get_file` / viewer show per-page extractor and grade, so a lawyer can see
which pages were machine-read by Tesseract vs AI and which are still poor.

## Compatibility

- Additive schema (new table, new knobs). Old databases migrate on open.
- Files ingested before this have no `pages` rows; they keep their chunks.
  `marshal reprocess` on such a file runs page extraction first.
- `ocr.page_path_min_pages` (from 991952e, never released) is removed; per-page
  routing replaces it.

## Evaluation results (2026-12-12, `marshal eval-ocr --pages 40 --seed 11`)

Generated corpus, 360 pages, 9 classes. Triage was correct on every page of every
class. Word error rate (WER) per class: born-digital, searchable scan, clean scan,
table scan, blank 0-1 %; fax 0.7 %; stamp-only scan 1.3 %; noisy scan 3.7 %;
degraded scan (severity varies from readable to unreadable) 88 %.

Score vs accuracy set the grade cut-offs (previous guesses in brackets):

| score | WER | grade |
|---|---|---|
| ≥ 0.90 | 0.2-1.7 % | excellent |
| 0.80-0.90 | ~4 % | good [0.75] |
| 0.70-0.80 | 10-13 % | fair [0.55] |
| < 0.70 | > 50 % | poor |

Two defects the evaluation found and fixed:

- Numbers, dates and ids counted as "garbage tokens", so clean tables graded poor
  (WER 0 %). Number-like tokens are now excluded from the junk measure.
- Pages that OCR could not read at all were classed blank: no grade, never
  escalated. Pages are now checked for ink (8x8 block means); marks + no text =
  unreadable, graded poor with score 0, first in line for AI OCR.

Known gap: few corpus pages land between 0.55 and 0.75, so the fair/poor line
rests on thin data there. Add real labelled pages under `<data_dir>/ocr_eval/`
(never committed) and re-run to refine.

A large real scanned production went from a projected many hours on the Docling
path to minutes on the page path, with flat memory. AI OCR at 8 concurrent
requests hit provider rate limits; AI calls now retry with backoff.

## Build checklist

- [x] 1. `pages` table + DB helpers (upsert pages, load pages, candidates, summary)
- [x] 2. Page triage/routing for all PDFs; Docling only for short born-digital
       PDFs (layout) and non-PDF docs; page rows written per window (checkpoint/resume)
- [x] 3. Unified page score (Tesseract conf + text heuristics) and grade knobs
- [x] 4. Chunks built from pages; embedding reuse for unchanged chunk text
- [x] 5. Budgeted, case-wide, worst-first AI escalation in ingest (with retries)
- [x] 6. `marshal reprocess` command (dry-run cost preview); `tools/reocr_poor_pages.py` removed
- [x] 7. `marshal eval-ocr` with generated corpus (`ocr_eval.py`); thresholds set
       from results; routing regression test
- [x] 8. No-audio-stream media (e.g. DVD menu VOB) recorded instead of failing
- [x] 9. Pricing table fix in `estimate` (vision ~$0.006/page; budget-capped line)
- [x] 10. Per-page provenance in `get_file` (MCP) output (`page_extraction`)
- [x] 11. Backfill: `marshal reprocess --engine tesseract` grades pages for
       already-ingested PDFs; earlier AI OCR text ("AI OCR pN" chunks) is carried over
- [ ] 12. DVD title sets: join `VTS_xx_n.VOB` parts into one item (only the menu
       VOB has been seen so far; not built)
- [ ] 13. Viewer UI: show per-page grade/extractor (MCP has it; web viewer not yet)
- [ ] 14. Docling layout pass on only the table pages of long born-digital PDFs
       (today: whole file when ≤ layout_max_pages, else text layer only)
