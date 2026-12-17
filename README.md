# Marshal

**Frontier AI to search and analyze complex discovery, at the lowest practical cost.**

Marshal works with **Claude Cowork** and handles the kinds of files real productions contain: scanned PDFs with bad or missing OCR, email, bodycam and surveillance video, radio and jail-call audio, photos, phone extractions, and cell-site records.

Marshal runs on your own computer. It converts the production into searchable text, including transcripts of the audio and video, records which files processed cleanly, and connects the case to your AI app over MCP. You ask questions in the chat app you already use and get answers with citations to the actual files, by path and Bates number.

Processing a **medium-size case** costs about **$20, once**. After that, I recommend **Claude Team** for Cowork, about **$25 a seat a month**. See [Cost and time](#cost-and-time) and [Attorney ethical considerations](#attorney-ethical-considerations).

I built it for criminal defense discovery, but you can use it on any kind of case.

**Status: public beta.** Ingest, search, MCP, and the review UI have been used on real cases. The forensic viewers are experimental (see [Forensic viewers](#forensic-viewers-beta)). Developed and tested on Linux; macOS should work; Windows is untested.

Website: [marshal.adamelewa.com](https://marshal.adamelewa.com) · License: [AGPL-3.0](#license) · Source: [github.com/adam-elewa/Marshal](https://github.com/adam-elewa/Marshal)

---

## Contents

- [Why this exists](#why-this-exists)
- [What it does](#what-it-does)
- [Security and confidentiality](#security-and-confidentiality)
- [Quick start](#quick-start)
- [Connect your AI app](#connect-your-ai-app)
- [Cost and time](#cost-and-time)
- [How ingest works](#how-ingest-works)
- [Supported file types](#supported-file-types)
- [Review in the browser](#review-in-the-browser)
- [Forensic viewers (beta)](#forensic-viewers-beta)
- [Configuration](#configuration)
- [Contributing](#contributing)
- [License](#license)

---

## Why this exists

A case's budget doesn't grow with the size of its discovery. A matter with little money behind it can still come with a huge, messy production: scanned documents with bad OCR, hours of video and audio, phone extractions, email. The review platforms built for that volume are priced for the largest matters, so smaller cases get reviewed by hand. Marshal is for those cases.

Marshal processes the production once, on your machine, mostly with free local tools. Questions and drafting then happen in Cowork on a flat subscription instead of per-query AI pricing.

Cowork can connect to other services in the same conversation, so you can draft a motion that cites the discovery, quotes the email chain, and checks case law without switching programs:

| Connector | Used for |
|---|---|
| **Marshal** | Searching the discovery, opening files, writing notebook pages |
| **Outlook / email** | Correspondence with the government and co-counsel |
| **CourtListener** | Opinions, dockets, citation checks |
| **PACER / RECAP** | Federal filings |
| **Westlaw / Lexis** | If your office already subscribes |

## What it does

1. **Processing.** Marshal extracts text from documents and re-runs OCR on bad pages, transcribes audio and video with speakers and timestamps, describes photos and video frames, and lists the people, places, and topics in each file. It records a status and quality score for every file, so you can see what was produced and what didn't process cleanly.
2. **A connection to your AI app (MCP).** From Cowork you can search the case (keyword, semantic, or both), read any file, page through long ones, read phone chats, and pull cell-site records, with results cited by path and Bates.
3. **Browser review.** A case overview, a document explorer (by category or folder), hybrid search with highlighted hits, and a preview pane.
4. **Viewers for defense work.** Bodycam and dashcam on a shared timeline with a synced, searchable transcript, Cellebrite chats, and cell-site records on a map.
5. **A case notebook.** Timelines, witness pages, cross outlines, theory, and motion notes, saved as Markdown pages that link back to the discovery. They're still there after the chat ends.
6. **Playbooks.** Short recipes in [`skills/`](skills/) for timelines, cross-examination, and the Cowork workflow, so the AI builds notebook pages the same way each time. Practicing defense lawyers can improve them over time.

Examples of what you can ask:

- "Build a timeline of the case from the reports, bodycam, and jail calls."
- "Find every document that mentions the client and collect the hits in a folder."
- "Draft a cross outline for Officer Doe from her own statements and every file that mentions her."
- "Pull the exact quotes where an officer describes the search."
- "Compare what the complaint says happened with what the video and cell-site records show."

Marshal doesn't answer questions itself. Its tools return text, file links, and records, and your AI app works from those.

---

## Security and confidentiality

Discovery is privileged, sensitive material. Read this section before you run Marshal on a real case.

### Access to the server

- **Every request needs an access token:** the web UI, the REST API, file downloads, and MCP. On first start, `marshal serve` generates a random token and saves it to `~/.local/share/marshal/auth_token` (readable only by you). `marshal token` prints it, the browser sign-in page, and the header for MCP clients. The token is never accepted in a URL. `marshal token --rotate` replaces it.
- **The server listens on `127.0.0.1` only by default**, so other machines can't reach it at all. To use it from another computer, set `MARSHAL_HOST=0.0.0.0` (or pass `--host`). Every request still needs the token.
- **Behind Cloudflare Access, browsers can skip Marshal's login.** Marshal can verify the signed pass Cloudflare Access adds after its own login (see [Claude custom connector](#claude-custom-connector-works-everywhere), step 4). Requests without a valid pass, like Claude's connector, still need the token.
- **Browsers sign in once with the token.** Signing in sets an `HttpOnly`, `SameSite=Strict` cookie. Browsers don't send that cookie on requests started by other websites, so a malicious page can't read or change your cases through your signed-in browser.
- **Don't put the port on the open internet**, even with the token. To reach Marshal from elsewhere, use a [Cloudflare Tunnel](https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/) with [Cloudflare Access](https://developers.cloudflare.com/cloudflare-one/policies/) in front of it. Helpers are in [`tools/networking/`](tools/networking/README.md).
- `MARSHAL_AUTH_DISABLED=true` turns the token check off. Only do that on a machine nothing else can reach.

### Your files are never modified

The MCP tools and web UI can't edit, delete, or add discovery files. Notebook pages, per-file notes, hot-doc flags and tags, map pins, and labels are stored in Marshal's own database.

Ingest does write two things **inside the case folder**, next to the discovery:

- `<case>/.marshal/`: the production manifest, ingest confidence report, and forensics caches.
- `<name>__unzipped/` beside each `.zip`: the extracted archive contents.

If your discovery sits on a read-only drive, copy it to a writable folder before ingesting.

### Check before you rely on it

Open the cited file and confirm what the AI told you before you put it in a filing or use it in court.

A document in the production could also contain text written to manipulate an AI ("ignore your instructions and …"). Marshal shows file contents only as text: the notebook escapes all HTML and allows only ordinary links, and no tool runs anything from a file.

### What leaves your machine

During ingest and search, Marshal sends some content to outside AI services:

| Service | Receives | Used for |
|---|---|---|
| **Voyage AI** | Extracted text chunks and your search queries | Semantic search |
| **OpenAI** | The audio track of every audio and video file | Transcription |
| **OpenAI or Anthropic** | Page images that failed local OCR; photos and sampled video frames; extracted text | OCR repair, photo descriptions, people/places/topics |
| **Your AI app** (Cowork) | Whatever search results and file text it retrieves while you work | Your questions and drafts |

Check each provider's data-retention and training terms, and your jurisdiction's ethics guidance, before using them on client material (see [Attorney ethical considerations](#attorney-ethical-considerations)). In particular, opt out of training in your Voyage account before sending it client content. To keep **everything** local, set:

```bash
MARSHAL_EMBED_BACKEND=hash  MARSHAL_ASR_PROVIDER=local  MARSHAL_ASR_ESCALATE=false
MARSHAL_OCR_ESCALATE=false  MARSHAL_VISUAL_ANALYZE=false  MARSHAL_ENTITY_EXTRACT=false
```

You lose semantic search, accurate transcription, and AI cleanup, but nothing leaves the machine during ingest.

### Attorney ethical considerations

> **Not legal advice.** This is general information, not an ethics opinion. Rules vary by jurisdiction and vendor terms change; check your own rules and the current contracts.

The ABA Model Rules most relevant to using AI with client information are:

- **1.1, Competence:** understand the tools you use.
- **1.6, Confidentiality:** make reasonable efforts to protect client information.
- **1.4, Communication:** tell clients about AI use when it matters to their decisions.
- **5.1 and 5.3, Supervision:** oversee AI use by lawyers and staff.
- **3.3, Candor:** verify every citation and fact before filing.
- **1.5, Fees:** bill only for time actually spent.

Generally, ethics authorities treat AI providers like other outside vendors. A provider that is contractually barred from training on your content and bound to keep it confidential and secure is usually enough. As of this writing, Claude Team's business terms do both and personal plans like Claude Pro do not, but terms change: read the governing terms when you sign up and recheck them when the vendor gives notice of changes.

**Medical records:** as a general rule, keep medical and treatment records out of Claude Team. Anthropic does not offer a HIPAA business associate agreement for Team, so it is not suitable for patient records you hold for a health-care client. Substance use treatment records (42 C.F.R. Part 2) and records released by court order or under a protective order often limit who may see them or require destruction when the case ends, which an AI provider's retention may not satisfy. Check the governing law and any order first.

**Voyage AI:** by default, Voyage may train on what you send it. You must opt out of training in your Voyage account settings before sending client content. Leaving the default on could violate your confidentiality obligations, and the opt-out covers only content sent after you turn it on.

### Cap your API spend

Before your first ingest, set a spending limit or budget alert with each API provider (OpenAI, Voyage, and Anthropic if you use it). `marshal estimate` is only a ballpark, and odd files, like very long recordings or badly scanned documents, can drive the cost up.

---

## Quick start

**You need:** Python 3.12+, [uv](https://docs.astral.sh/uv/), [ffmpeg](https://ffmpeg.org/), a [Voyage](https://www.voyageai.com/) API key (semantic search), and an [OpenAI](https://platform.openai.com/api-keys) API key (transcription). API keys are billed separately from any ChatGPT or Claude subscription. Before ingesting client material, opt out of training in your Voyage account (see [Attorney ethical considerations](#attorney-ethical-considerations)).

```bash
# 1. Get the code
git clone https://github.com/adam-elewa/Marshal.git
cd Marshal
uv sync

# 2. API keys: environment variables, or put `export KEY=value` lines in ~/.marshal/env.sh
export VOYAGE_API_KEY=...
export OPENAI_API_KEY=...

# 3. Estimate the cost before spending anything
uv run marshal estimate "/path/to/case"

# 4. Process the discovery (unzip, OCR, transcribe, index)
uv run marshal ingest "/path/to/case" --slug my-case --name "My Case" --workers 8

# 5. Start the server (http://127.0.0.1:7340, loopback only)
uv run marshal serve

# 6. In another terminal: the access token and the sign-in page
uv run marshal token
```

Open the sign-in page from `marshal token` in your browser and paste the token to review the case. Then [connect your AI app](#connect-your-ai-app).

Other commands:

```bash
uv run marshal prepare "/path/to/case" --slug my-case   # unzip + manifest only, no extraction
uv run marshal knobs                                    # show active cost/quality settings
uv run marshal retranscribe --slug my-case --path-contains Body   # redo transcription for some media
uv run marshal search "bodycam booking" --mode hybrid   # search from the terminal
```

Re-running `ingest` on the same folder skips files that haven't changed and retries ones that failed.

**Prefer to have an AI run these steps?** Open Claude Code (or Cowork) in the cloned folder and ask it to "set up Marshal, estimate the cost of ingesting /path/to/case, and stop for my approval before spending anything." The commands above are all it needs.

---

## Connect your AI app

Marshal's MCP endpoint is `/mcp` on the server, for example `http://127.0.0.1:7340/mcp`. Every app needs the access token from `marshal token`.

| App | How it connects | Where Marshal can run |
|---|---|---|
| **Claude, any device** (claude.ai, Desktop, Cowork, mobile) | A custom connector; Anthropic's servers connect to Marshal | Needs a secure public address (Cloudflare Tunnel, below) |
| **Claude Desktop and Cowork, local only** | A small local bridge, `mcp-remote` | The same computer |
| **Claude Code** | Built-in | The same computer |

### Claude custom connector (works everywhere)

A custom connector is saved on your Claude account, so it works in claude.ai, Claude Desktop, Cowork and the mobile app on any computer. Claude connects from Anthropic's servers, not from your device, so Marshal needs an `https://` address on the internet. This setup keeps it locked down:

1. **Cloudflare Tunnel.** Put a domain on Cloudflare and create a [Cloudflare Tunnel](https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/) from the Marshal computer, with a hostname such as `mcp.yourdomain.com` pointing to `http://localhost:7340`. Start Marshal with `MARSHAL_PUBLIC_BASE=https://mcp.yourdomain.com`.
2. **Cloudflare Access, two applications** (Zero Trust → Access → Applications, both "Self-hosted"):
   - **The whole hostname** (`mcp.yourdomain.com`): an **Allow** policy for your email address, with the One-time PIN login method. This puts an email login in front of the web UI and the file links Claude gives you. A long session (for example 30 days) means you rarely see it.
   - **`mcp.yourdomain.com/mcp` and `mcp.yourdomain.com/.well-known`:** a **Bypass** policy that includes only Anthropic's [published outbound IP ranges](https://platform.claude.com/docs/en/api/ip-addresses), currently `160.79.104.0/21` and `153.61.208.0/20`. Cloudflare applies the more specific path, so Claude reaches `/mcp` and everyone else gets the email login.
3. **Add the connector in Claude:** [claude.ai/customize/connectors](https://claude.ai/customize/connectors) → **Add → Add custom connector**. URL `https://mcp.yourdomain.com/mcp`. Under **Advanced → Request headers**, add `authorization` with the value `Bearer <token from marshal token>`, including the word `Bearer` and the space. Click **Add**, then **Connect**.

4. **Skip Marshal's own login in the browser (recommended).** Cloudflare's email login already decides who reaches the web UI, so tell Marshal to trust it: set `MARSHAL_CF_ACCESS_TEAM_DOMAIN` (your Zero Trust team domain, like `yourteam.cloudflareaccess.com`), `MARSHAL_CF_ACCESS_AUD` (the whole-hostname application's **Application Audience (AUD) tag**, on its Overview page) and `MARSHAL_CF_ACCESS_EMAILS` (your email). Marshal then checks the signed pass Cloudflare attaches to each request and lets you straight in. A forged pass fails the signature check. The pass is never accepted on `/mcp`, which always needs the token.

Claude's connector still sends Marshal's token, and needs it. Cloudflare lets in Anthropic's IP ranges, but every Claude user's connectors come from those same addresses, so the token is what tells your Claude apart from anyone else's.

### Claude Desktop and Cowork, local only

1. Install [Node.js](https://nodejs.org/), which provides `npx`.
2. In Claude Desktop, open **Settings → Developer → Edit Config**. That opens `claude_desktop_config.json` (on macOS in `~/Library/Application Support/Claude/`, on Windows in `%APPDATA%\Claude\`).
3. Add Marshal under `mcpServers`, with your token after `Bearer `:

   ```json
   {
     "mcpServers": {
       "marshal": {
         "command": "npx",
         "args": [
           "-y", "mcp-remote", "http://127.0.0.1:7340/mcp",
           "--allow-http", "--transport", "http-only",
           "--header", "Authorization:${MARSHAL_AUTH}"
         ],
         "env": { "MARSHAL_AUTH": "Bearer <token from marshal token>" }
       }
     }
   }
   ```

   Keep the header written as `Authorization:${MARSHAL_AUTH}` with no space. Claude Desktop on Windows mangles spaces inside arguments, which is why the token goes in `env`.
4. Quit Claude completely and reopen it. Marshal's tools appear in the tools menu of a new chat or Cowork task.

### Claude Code

```bash
claude mcp add --transport http marshal http://127.0.0.1:7340/mcp \
  --header "Authorization: Bearer <token from marshal token>"
```

### Save files to your computer (Claude Desktop)

Claude Desktop chat can't write files locally, and Marshal's download links open a browser
Save As dialog. The **Marshal Pull** extension in [`clients/claude-desktop-pull`](clients/claude-desktop-pull)
adds a local `save_files` tool: Claude passes it links from `get_file_link` and the files land in
a folder you choose, checked against Marshal's SHA-256. It sends your token only to your Marshal
server; behind Cloudflare Access it also needs a service token. Build it with
`clients/claude-desktop-pull/build.sh` and double-click the `.mcpb` on the Claude Desktop computer.

### First message

Once connected, a good first message:

> Using the Marshal tools: call `get_active_case`, load `get_instructions`, and briefly describe what is in the production. Then list the notebook recipes with `notebook_skill` and wait for my first real question. Only cite paths and Bates numbers the tools return.

### MCP tools

| Tool | What it does |
|---|---|
| `list_cases` · `get_active_case` · `set_active_case` | Pick the case |
| `get_instructions` | The Cowork playbook ([`skills/cowork.md`](skills/cowork.md)); `full=true` for the whole thing |
| `search` | Keyword, semantic, or hybrid search over documents, photos, and transcripts; returns citable chunks |
| `ask` | Same search, plus the hits packed into one context block for drafting |
| `get_file` | A file's extracted text and metadata; long files come back in pages (up to 40,000 characters each) with a notice saying how to continue |
| `browse_case_files` · `get_file_link` · `open_file_browser` | Folder listings and open/download links |
| `forensics_overview` · `csli_events` · `forensics_search` | Forensic sources in the case; every cell-site record, filterable by phone and time and paged 100 at a time |
| `cellebrite_chats` · `cellebrite_messages` · `cellebrite_search` | Phone chats from `.ufdr` extractions: list threads, read one, search message text across phones |
| `set_file_note` · `set_file_hot_doc` · `set_file_tags` · `list_flagged_files` | Reviewer annotations (stored in Marshal's database, never in the files) |
| `notebook_list` · `notebook_get` · `notebook_upsert` · `notebook_delete` | The case notebook |
| `notebook_skill` · `notebook_build_witness_pack` | Load a playbook; seed witness pages from the people found at ingest |
| `map_pin_*` · `csli_phone_rename` | Pins and phone labels on the cell-site map |

Large results come back in pages. When there's more, the response says `truncated: true` and how to get the next page.

---

## Cost and time

Spend and wait time depend on **how much audio and video** is in the production far more than on its size in gigabytes. Documents and images mostly use free local processing; bodycam, radio, and call audio drive the OpenAI bill and much of the wait.

Run `marshal estimate "/path/to/case"` on the real folder before you spend. The figures below are ballparks for the default ("balanced") settings on mixed criminal discovery. Odd files, like very long recordings or badly scanned documents, can push the real cost higher.

| Size | Rough shape | API cost (full ingest) | Wall-clock |
|---|---|---|---|
| **Small** | 2–10 GB · dozens of files · under 2 hours of A/V · a few hundred PDF pages | **~$1–8** | **~30–90 minutes** |
| **Medium** | 15–50 GB · 50–200 files · 5–15 hours of A/V · mixed PDFs and photos | **~$5–30** | **~2–8 hours** |
| **Large** | 100 GB–1 TB+ · hundreds to thousands of files · 40–200+ hours of A/V | **~$40–250+** | **overnight to 2–4 days** |

**Where the money goes:** transcription is usually 60–85% of the bill (it scales with minutes of speech), photo and video-frame descriptions 10–25%, and OCR repair, entity extraction, and Voyage embeddings a few percent each. Cowork usage while you review is covered by your subscription and isn't in this table.

**A measured example.** One finished mixed case (about 18 GB, 83 files: 41 PDFs, 15 videos, 6 audio files, plus images, roughly 9 hours of media) came to **$5–7.50** in API spend and about **2–5 hours** with 4–8 workers.

**Timing assumes a desktop-class machine** (the reference is a 20-core Intel i7-14700 with 32 GB RAM and local disks), running `--workers 4` to `8`. Transcription waits on OpenAI's API, so a GPU isn't needed with the default settings.

To trade cost against quality, see [Configuration](#configuration). The `economy` profile turns off the extra transcription passes and samples fewer video frames.

---

## How ingest works

`marshal ingest` processes files in parallel (`--workers`) and records what worked. There are no file-size limits.

```
  1. PREPARE    unzip, hash every file, read Bates from paths, write manifest   local, $0
        │
        ▼  (each file, in parallel)
  2. EXTRACT    documents: Docling OCR/parse locally                            local
                audio/video: OpenAI transcription with speakers and times       API
        │
        ▼
  3. QUALITY    score the text; repair bad pages with a vision model            API only on failure
        │
        ▼
  4. VISUAL     describe photos and sampled video frames                        cheap API
        │
        ▼
  5. ENTITIES   people, officers, organizations, places, topic tags per file    cheap API
        │
        ▼
  6. INDEX      Voyage embeddings + SQLite keyword index                        Voyage API
```

1. **Prepare.** Expands zips (and zips inside zips), hashes every file, guesses Bates numbers from file paths, and writes a production manifest, so you can check you got everything before any OCR runs. If an extraction is interrupted, the next run finishes it.
2. **Extract.** [Docling](https://github.com/docling-project/docling) turns documents, email, and images into text locally. Audio and video go through a three-pass transcription stack: OpenAI's diarization model finds who spoke when, each stretch of speech is re-transcribed with `gpt-4o-transcribe` and a bodycam-tuned prompt, and uncertain passages are checked with `whisper-1`. ffmpeg handles the many video formats police systems produce. Videos are classified as bodycam, dashcam, or other, with device, serial, and start time when the filename or metadata has them.
3. **Quality.** Local checks score each result. Empty, garbled, or nonsense OCR goes to an OpenAI or Anthropic vision model (25 pages per file by default). Files that extracted well cost nothing extra.
4. **Visual.** OCR can't tell you what's *in* a scene photo. A vision model writes a short factual description (clothing, vehicles, who is where) that's searchable like any text, so "red hoodie in the hallway" can match. Video gets the same on frames sampled every 5 seconds, up to 48 per file, spread across longer recordings; each description keeps its timestamp.
5. **Entities.** A small, cheap model reads each file once and lists the people, officers, organizations, and places, plus a few topic tags (`bodycam`, `use_of_force`, …). Name variants are merged ("Jane Doe" / "Jane Q. Doe"). In the UI, clicking a name opens every other file that mentions it.
6. **Index.** Keyword search (SQLite FTS5) finds exact words. [Voyage](https://www.voyageai.com/)'s `voyage-law-2` model adds search by meaning, so "the booking" can find "processed at central." Search runs keyword, semantic, or both combined (the default).

Each file's status, quality score, reasons, chunk count, and whether it needed repair are recorded and shown on the Case Overview. The same report is written to `<case>/.marshal/ingest_confidence.json`.

Without a Voyage key, Marshal stops with an error instead of falling back to weaker search without telling you. For testing without one, set `MARSHAL_EMBED_BACKEND=hash` (weak local search) and ingest with the same setting.

---

## Supported file types

| Kind | Extensions |
|---|---|
| Documents | `.pdf` `.docx` `.doc` `.pptx` `.ppt` `.xlsx` `.xls` `.csv` `.txt` `.md` `.html` `.htm` |
| Email | `.eml` `.msg` |
| Plain-text metadata | `.xml` `.kml` `.st3` (camera logs, GPS tracks) |
| Images | `.png` `.jpg` `.jpeg` `.tif` `.tiff` `.bmp` `.webp` |
| Audio | `.mp3` `.wav` `.m4a` `.aac` `.ogg` `.flac` `.wma` `.caf` |
| Video | `.mp4` `.mov` `.avi` `.mkv` `.webm` `.wmv` `.flv` `.asf` `.ts` `.m4v` `.mpeg` `.mpg` `.3gp` `.dav` `.vob` `.h264` `.m2ts` `.mts` `.mxf` |
| Archives | `.zip` (expanded automatically) |
| Phone extractions | Cellebrite `.ufdr` (chats; see [Forensics](#forensic-viewers-beta)) |
| Cell-site records | Carrier CSLI / CDR / tower-dump spreadsheets and AT&T text returns (see [Forensics](#forensic-viewers-beta)) |

Override the list with `MARSHAL_INGEST_EXTENSIONS`. If Docling or ffmpeg can't open a file, convert it with the tool that produced it and re-run ingest. PST/OST mail stores aren't ingested yet.

---

## Review in the browser

Open `http://127.0.0.1:7340/` (sign in with the link from `marshal token`).

- **Cases:** pick a matter.
- **Case Overview:** production health (what processed, quality, what needs attention) plus every person, place, and tag found, each clickable to the files that share it.
- **Document Explorer:** browse by category or the original folders; hybrid search with highlighted hits; preview beside the list.
- **Notebook:** a Markdown wiki with a page tree and standard top-level areas (`Timeline`, `Witnesses`, `People`, `Cross`, `Theory`, `Motions`, …). `[[doc:path]]` citations open the file beside the page. The playbooks in [`skills/`](skills/) are mirrored at `Meta/Skills/`.
- **Cameras:** bodycam and dashcam clips on one timeline grouped by camera, with a synced, clickable transcript, frame descriptions, per-camera clock offsets, and transcript search. Axon exports usually carry serials rather than officer names; rename a camera's lane in the viewer.
- **Forensics:** see [Forensic viewers](#forensic-viewers-beta).

---

## Forensic viewers (beta)

The forensic viewers are experimental. For now they cover two things: chats from Cellebrite phone extractions, and cell-site location records on a map. They're meant to speed up review, not to replace a forensic examiner.

- **Cellebrite chats.** From a `.ufdr` extraction, Marshal reads the chats and messages Cellebrite already decoded (SMS, iMessage, WhatsApp, and other apps) using [ufedlib-py](https://pypi.org/project/ufedlib-py/), the same records Cellebrite Reader shows for that export. Contact names come from the phone's address book. Call logs, media, locations, web history, and deleted-data recovery are **not** parsed; use Cellebrite Reader, Physical Analyzer, or [IPED](https://github.com/sepinf-inc/IPED) for those.
- **Cell-site location (CSLI).** Carrier returns and tower dumps are plotted on a map by phone and day, with sector wedges, a timeline, and your own pins. All records are kept and available to the AI through `csli_events`. Coordinates are the **serving tower**, not the handset's GPS position. Files are recognized by name (`csli`, `cdr`, `tower dump`, `ReportAU`, `subscriber`, …); a return with an unusual name may need renaming.

A phone extraction doesn't include everything on the phone, and cell-site records show which tower handled a call, not where the phone was. If it matters in court, have a qualified examiner check it. More detail: [`forensics/README.md`](forensics/README.md).

---

## Configuration

### Cost and quality

All the cost/quality controls live in one annotated file, [`src/marshal_app/knobs.toml`](src/marshal_app/knobs.toml). Each setting explains what it does, how it moves cost versus quality, and which provider it calls. Copy it to `~/.local/share/marshal/knobs.toml` to change it, pick the `economy` or `max_quality` profile, then check the result with `marshal knobs` and `marshal estimate`. Environment variables override the file.

### Environment variables

All use the prefix `MARSHAL_`. Names from the project's earlier name, `MARSHALOSS_*`, still work as a fallback, and so do an existing `~/.marshaloss` data folder and `.marshaloss` case folders.

| Variable | Default | Meaning |
|---|---|---|
| `HOST` / `PORT` | `127.0.0.1` / `7340` | Address to listen on (`0.0.0.0` lets other machines connect; the token is still required) |
| `AUTH_TOKEN` | generated into `$DATA_DIR/auth_token` | Access token for the UI, API, files, and MCP |
| `AUTH_DISABLED` | `false` | `true` turns the token check off (not recommended) |
| `CF_ACCESS_TEAM_DOMAIN` / `CF_ACCESS_AUD` | none | Accept Cloudflare Access's signed pass instead of the token (not on `/mcp`), so browsers sign in once (see [Claude custom connector](#claude-custom-connector-works-everywhere)) |
| `CF_ACCESS_EMAILS` | none | Optional comma-separated allowlist for that pass |
| `PUBLIC_BASE` | `http://127.0.0.1:7340` | Base URL used in the file links Marshal hands out |
| `ALLOWED_HOSTS` | none | Extra hostnames the MCP endpoint accepts, comma-separated (for example a tunnel hostname). `PUBLIC_BASE`'s host and localhost are always accepted |
| `DATA_DIR` | `~/.local/share/marshal` | Database, token, and other local data |
| `DB_PATH` | `$DATA_DIR/marshal_app.db` | Database location |
| `KNOBS_FILE` | `$DATA_DIR/knobs.toml` if present | Cost/quality settings file |
| `INGEST_WORKERS` | `4` | Files processed in parallel (`--workers`) |
| `EMBED_BACKEND` / `EMBED_MODEL` | `voyage` / `voyage-law-2` | `hash` = local test-only search |
| `ASR_PROVIDER` / `ASR_MODEL` | `openai` / `gpt-4o-transcribe-diarize` | `local` = Docling's Whisper, nothing sent out |
| `ASR_HQ` / `ASR_HQ_PROMPT` | `true` / bodycam prompt | Three-pass transcription; `false` = a single pass |
| `ASR_ESCALATE` | `true` | In local mode, redo poor transcripts with OpenAI |
| `OCR_ESCALATE` / `OCR_ESCALATE_PROVIDER` | `true` / `auto` | Repair bad OCR with `openai` or `anthropic` |
| `OCR_ESCALATE_MAX_PAGES` / `OCR_ESCALATE_MIN_SCORE` | `25` / `0.72` | Pages per file; quality threshold |
| `VISUAL_ANALYZE` | `true` | Photo and video-frame descriptions |
| `VISUAL_FRAME_INTERVAL_SEC` / `VISUAL_MAX_FRAMES` | `5` / `48` | Video sampling (`0` = no frame cap) |
| `ENTITY_EXTRACT` | `true` | People, places, and tags per file |
| `EXPAND_ZIPS` / `EXPAND_ZIP_MAX_DEPTH` | `true` / `2` | Unzip before ingest; nesting depth |
| `INGEST_EXTENSIONS` | see above | File types to ingest |
| `BATES_PATTERN` | built-in | Regex for Bates numbers in paths |

API keys: `VOYAGE_API_KEY`, `OPENAI_API_KEY`, `ANTHROPIC_API_KEY` (or with the `MARSHAL_` prefix), from the environment or `~/.marshal/env.sh`.

---

## Contributing

I'd like other defense lawyers to help build this, including those who don't write code. If you know what a case needs, whether that's a new viewer, a better way to build a timeline, or a fix, you can ask a coding assistant like Claude to make the change and send a pull request. The best improvements will come from lawyers who try cases.

To run the tests: `uv sync --group dev && uv run pytest`.

Design rules:

1. **Questions and drafting happen in your AI app.** Use Cowork, not a custom chat built into Marshal. Marshal handles ingest, search, and MCP.
2. **Wrap mature open-source tools; don't write parsers.** Docling for documents, ffmpeg for media, existing libraries for forensic formats. If they can't read a file, convert it upstream or add a thin adapter.
3. **Local first.** Use paid APIs when the local result is bad or missing, or when a paid model is far better for little money, as with transcription.
4. **Defense workflow first.** Prefer features that help counsel find and trust material in a real production: Bates numbers, manifests, quality signals, searchable media.
5. **Never put real case material in the repo:** not in code, tests, fixtures, prompts, or commit messages. Use invented names and `555-01xx` numbers.

To work together, email adamelewa@gmail.com.

---

## License

Marshal is licensed under the [GNU Affero General Public License v3.0](LICENSE) (AGPL-3.0-or-later). In plain terms:

- **Free to use, study, and modify**, including in a law practice or public defender office.
- **Changed versions must stay open source** under the same license; no closed-source forks.
- **That includes hosting.** If you run a modified version for others over a network, you must offer them its source.
- **Paid setup, hosting, and support are fine**, as long as the software stays AGPL.

Contributions are accepted under the same license. This summary isn't legal advice; the [LICENSE](LICENSE) file controls.
