from __future__ import annotations

import html
import mimetypes
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, Response
from fastapi.staticfiles import StaticFiles

from .bwc import apply_camera_label, build_bwc_index, label_suggestions, summarize_bwc_for_overview
from .categories import CATEGORY_DEFS, CATEGORY_LABELS, categorize_file_row
from .config import Settings, case_state_dir, get_settings
from .db import Database
from .embed import EmbedConfigError, Embedder
from .forensics_ufdr import (
    case_forensics_summary,
    chat_summaries,
    clear_scan_cache,
    get_chat,
    parse_csli_map_for_case,
    parse_ufdr_chats_for_case,
    query_csli_events,
    search_forensics,
    ufedlib_available,
)
from .fsbrowse import list_dir
from .notebook import build_witness_pack, load_notebook_skill_text
from .search import encode_rel_path, file_urls, search_case

WEB_DIR = Path(__file__).resolve().parents[2] / "web"
# The CSLI map sends every event to the browser; past this many the page would
# struggle, so the map shows the first N (flagged) and MCP csli_events has the rest.
CSLI_MAP_EVENT_CAP = 250_000


def create_app(
    settings: Settings | None = None,
    db: Database | None = None,
    embedder: Embedder | None = None,
    lifespan: Callable[[FastAPI], AsyncIterator[None]] | None = None,
) -> FastAPI:
    settings = settings or get_settings()
    db = db or Database(settings.database_path)
    embedder = embedder or Embedder(settings)

    app = FastAPI(title="Marshal", version="0.1.0", lifespan=lifespan)
    app.state.settings = settings
    app.state.db = db
    app.state.embedder = embedder

    if WEB_DIR.is_dir():
        app.mount("/static", StaticFiles(directory=str(WEB_DIR)), name="static")
        bwc_dir = WEB_DIR / "bwc"
        if bwc_dir.is_dir():
            app.mount("/bwc", StaticFiles(directory=str(bwc_dir)), name="bwc")

    def resolve_case(case_id: int | None = None, slug: str | None = None):
        if case_id is not None:
            c = db.get_case_by_id(case_id)
        elif slug:
            c = db.get_case_by_slug(slug)
        else:
            c = db.get_active_case()
        if not c:
            raise HTTPException(404, "case not found")
        return c

    @app.get("/health")
    def health() -> dict[str, Any]:
        active = db.get_active_case()
        return {
            "ok": True,
            "db": str(settings.database_path),
            "public_base": settings.public_base,
            "embed_backend": embedder.backend,
            "embed_model": embedder.model_id,
            "active": active.__dict__ if active else None,
            "cases": len(db.list_cases()),
        }

    @app.get("/api/cases")
    def api_cases() -> dict[str, Any]:
        active = db.get_active_case()
        return {
            "cases": [c.__dict__ for c in db.list_cases()],
            "active": active.__dict__ if active else None,
        }

    @app.post("/api/cases/{case_id}/activate")
    def api_activate(case_id: int) -> dict[str, Any]:
        c = db.set_active_case(case_id)
        return {"ok": True, "active": c.__dict__}

    @app.put("/api/cases/{case_id}")
    async def api_update_case(case_id: int, request: Request) -> dict[str, Any]:
        """Rename a case (display_name only; slug and files_root stay put)."""
        payload = await request.json()
        name = payload.get("display_name")
        if name is None:
            raise HTTPException(400, "display_name required")
        try:
            c = db.update_case_display_name(case_id, str(name))
        except ValueError as e:
            raise HTTPException(404 if "not found" in str(e) else 400, str(e)) from e
        return {"ok": True, "case": c.__dict__}

    @app.get("/api/cases/{case_id}/overview")
    def api_case_overview(case_id: int) -> dict[str, Any]:
        """Case-level stats + full production manifest for the review UI overview pane."""
        c = resolve_case(case_id=case_id)
        summary = db.production_manifest_summary(c.id)
        entities = db.case_entity_tag_stats(c.id, top_n=500)
        records = db.list_production_manifest(c.id, limit=10000, offset=0)
        # Archive members, so a .zip row can report on what came out of it.
        zip_members: dict[str, list[str]] = {}
        for r in records:
            if r.get("parent_zip"):
                zip_members.setdefault(r["parent_zip"], []).append(r.get("ingest_status") or "")
        # Compact rows for the overview table
        manifest = []
        for r in records:
            reasons = r.get("quality_reasons")
            if isinstance(reasons, list):
                reasons_s = "; ".join(str(x) for x in reasons[:6])
            elif reasons:
                reasons_s = str(reasons)
            else:
                reasons_s = ""
            status = r.get("ingest_status") or "unknown"
            if status == "skipped_not_covered" and str(r.get("ext") or "").lower() == ".ufdr":
                # Not document-indexed, but Forensics → Cellebrite reads its
                # chats/messages. Say "partial", not "not supported".
                status = "partial_ufdr"
            zip_note = None
            if status == "skipped_not_covered" and str(r.get("ext") or "").lower() == ".zip":
                # Ingest expands archives and indexes the members; the zip itself
                # is a container, not an unsupported file.
                members = zip_members.get(r.get("rel_path") or "", [])
                ready = sum(1 for m in members if m == "ready")
                if not members:
                    status, zip_note = "zip_empty", "No files extracted from this archive"
                elif ready == len(members):
                    status = "unzipped"
                    zip_note = f"Unzipped: {len(members)} file{'s' if len(members) != 1 else ''} inside, all processed"
                else:
                    status = "unzipped_partial"
                    zip_note = f"Unzipped: {ready} of {len(members)} files inside processed"
            if status == "duplicate" and r.get("duplicate_of"):
                zip_note = f"Same file as {r['duplicate_of']} (processed once)"
            elif status == "text_sidecar" and r.get("duplicate_of"):
                zip_note = f"Production text for {r['duplicate_of']} (not indexed separately)"
            processed = status in ("ready", "unzipped", "duplicate", "text_sidecar")
            manifest.append(
                {
                    "rel_path": r.get("rel_path"),
                    "name": r.get("name"),
                    "ext": r.get("ext"),
                    "kind": r.get("kind"),
                    "size": r.get("size"),
                    "bates": r.get("bates"),
                    "ingest_status": status,
                    "processed": processed,
                    "quality_score": r.get("quality_score"),
                    "quality_reasons": reasons_s,
                    "chunk_count": r.get("chunk_count") or 0,
                    "escalated": bool(r.get("escalated")),
                    "ingestible": bool(r.get("ingestible")),
                    "error": r.get("error") or zip_note,
                    "entity_count": len(r.get("entities") or [])
                    if isinstance(r.get("entities"), list)
                    else 0,
                    "tag_count": len(r.get("tags") or [])
                    if isinstance(r.get("tags"), list)
                    else 0,
                }
            )
        try:
            bwc = summarize_bwc_for_overview(db, c)
        except Exception:
            bwc = {
                "available": False,
                "video_count": 0,
                "bodycam_count": 0,
                "dashcam_count": 0,
                "camera_count": 0,
            }
        return {
            "case": c.__dict__,
            "summary": summary,
            "entities": entities,
            "manifest": manifest,
            "bwc": bwc,
        }

    @app.get("/api/files/by-facet")
    def api_files_by_facet(
        case_id: int | None = None,
        tag: str | None = None,
        entity: str | None = None,
        entity_type: str | None = None,
        limit: int = Query(500, ge=1, le=5000),
    ) -> dict[str, Any]:
        """Document Explorer subset filtered by tag and/or entity."""
        if not tag and not entity and not entity_type:
            raise HTTPException(400, "provide tag and/or entity / entity_type")
        c = resolve_case(case_id=case_id)
        rows = db.find_files_by_facet(
            c.id,
            tag=tag,
            entity=entity,
            entity_type=entity_type,
            limit=limit,
        )
        for row in rows:
            urls = file_urls(settings, c, row["rel_path"])
            row.update(urls)
            row["path"] = row["rel_path"]
        return {
            "case": c.__dict__,
            "filter": {
                "tag": tag,
                "entity": entity,
                "entity_type": entity_type,
            },
            "count": len(rows),
            "entries": rows,
        }

    @app.get("/api/files/list")
    def api_files_list(
        case_id: int | None = None,
        path: str = "",
        show_duplicates: bool = False,
    ) -> dict[str, Any]:
        c = resolve_case(case_id=case_id)
        try:
            return list_dir(db, settings, c, path, show_duplicates=show_duplicates)
        except FileNotFoundError as e:
            raise HTTPException(404, str(e)) from e
        except PermissionError as e:
            raise HTTPException(403, str(e)) from e

    @app.get("/api/files/categories")
    def api_files_categories(
        case_id: int | None = None,
        category: str | None = None,
    ) -> dict[str, Any]:
        """Auto document categories for Document Explorer (tag + name heuristics)."""
        c = resolve_case(case_id=case_id)
        files = db.list_files_with_meta(c.id)
        buckets: dict[str, list[dict[str, Any]]] = {cid: [] for cid, _ in CATEGORY_DEFS}
        for f in files:
            cid = categorize_file_row(f)
            if cid not in buckets:
                cid = "other"
            urls = file_urls(settings, c, f["rel_path"])
            buckets[cid].append(
                {
                    "type": "file",
                    "id": f["id"],
                    "path": f["rel_path"],
                    "rel_path": f["rel_path"],
                    "name": f["name"],
                    "bates": f.get("bates"),
                    "mime": f.get("mime"),
                    "size": f.get("size"),
                    "status": f.get("status"),
                    "category": cid,
                    "category_label": CATEGORY_LABELS.get(cid, cid),
                    "hot_doc": bool(f.get("hot_doc")),
                    "has_note": bool(f.get("has_note")),
                    **urls,
                }
            )

        if category:
            if category not in CATEGORY_LABELS:
                raise HTTPException(404, f"unknown category: {category}")
            entries = buckets.get(category) or []
            return {
                "case": c.__dict__,
                "mode": "category",
                "category": category,
                "category_label": CATEGORY_LABELS[category],
                "count": len(entries),
                "entries": entries,
                "categories": [
                    {
                        "id": cid,
                        "label": label,
                        "count": len(buckets[cid]),
                    }
                    for cid, label in CATEGORY_DEFS
                    if buckets[cid] or cid == category
                ],
            }

        # Root: category "folders"
        cat_entries = []
        for cid, label in CATEGORY_DEFS:
            n = len(buckets[cid])
            if n == 0:
                continue
            cat_entries.append(
                {
                    "type": "category",
                    "id": cid,
                    "path": cid,
                    "name": label,
                    "count": n,
                    "size": None,
                }
            )
        return {
            "case": c.__dict__,
            "mode": "categories",
            "category": None,
            "count": len(files),
            "entries": cat_entries,
            "categories": [
                {"id": cid, "label": label, "count": len(buckets[cid])}
                for cid, label in CATEGORY_DEFS
                if buckets[cid]
            ],
        }

    @app.get("/api/manifest")
    def api_manifest(
        case_id: int | None = None,
        kind: str | None = None,
        ingestible: bool | None = None,
        ingest_status: str | None = None,
        path: str = "",
        limit: int = Query(500, ge=1, le=10000),
        offset: int = Query(0, ge=0),
    ) -> dict[str, Any]:
        """Production inventory + ingest confidence for UX 'what was produced / ingested well'."""
        c = resolve_case(case_id=case_id)
        rows = db.list_production_manifest(
            c.id,
            kind=kind,
            ingestible=ingestible,
            ingest_status=ingest_status,
            prefix=path,
            limit=limit,
            offset=offset,
        )
        summary = db.production_manifest_summary(c.id)
        artifact = db.get_setting(f"manifest_path:{c.id}")
        return {
            "case": c.__dict__,
            "summary": summary,
            "summary_path": artifact,
            "limit": limit,
            "offset": offset,
            "records": rows,
        }

    @app.get("/api/manifest/summary")
    def api_manifest_summary(case_id: int | None = None) -> dict[str, Any]:
        c = resolve_case(case_id=case_id)
        summary = db.production_manifest_summary(c.id)
        artifact = db.get_setting(f"manifest_path:{c.id}")
        disk = None
        confidence = None
        import json

        if artifact and Path(artifact).is_file():
            try:
                disk = json.loads(Path(artifact).read_text(encoding="utf-8"))
            except Exception:
                disk = None
        conf_path = case_state_dir(c.files_root) / "ingest_confidence.json"
        if conf_path.is_file():
            try:
                confidence = json.loads(conf_path.read_text(encoding="utf-8"))
            except Exception:
                confidence = None
        return {
            "case": c.__dict__,
            "summary": summary,
            "artifact": disk,
            "confidence": confidence,
        }

    @app.get("/api/search")
    def api_search(
        q: str = Query(...),
        case_id: int | None = None,
        mode: str = "hybrid",
        top_k: int = 12,
    ) -> dict[str, Any]:
        c = resolve_case(case_id=case_id)
        if mode not in ("hybrid", "keyword", "semantic"):
            raise HTTPException(400, "mode must be hybrid|keyword|semantic")
        try:
            hits = search_case(db, settings, embedder, c, q, mode=mode, top_k=top_k)  # type: ignore
        except EmbedConfigError as e:
            raise HTTPException(503, str(e)) from e
        except Exception as e:
            raise HTTPException(502, f"search failed: {e}") from e
        return {"case": c.__dict__, "query": q, "mode": mode, "hits": hits}

    @app.get("/api/forensics/summary")
    def api_forensics_summary(case_id: int | None = None) -> dict[str, Any]:
        """Which Forensics subsections exist for this case (UFDR / CSLI hints)."""
        c = resolve_case(case_id=case_id)
        summary = case_forensics_summary(c.files_root)
        return {"case": c.__dict__, **summary}

    @app.get("/api/forensics/cellebrite/chats")
    def api_forensics_cellebrite_chats(
        path: str = Query(..., min_length=1, description="UFDR path relative to case root"),
        case_id: int | None = None,
        refresh: bool = False,
    ) -> dict[str, Any]:
        """List chats from a Cellebrite UFDR (same decoded chats as Reader for this export)."""
        c = resolve_case(case_id=case_id)
        if not ufedlib_available():
            raise HTTPException(
                503,
                "ufedlib-py not installed on server (uv add ufedlib-py && uv sync)",
            )
        if refresh:
            clear_scan_cache()
        try:
            payload = parse_ufdr_chats_for_case(c.files_root, path, use_cache=not refresh)
        except FileNotFoundError:
            raise HTTPException(404, "UFDR not found") from None
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        except Exception as e:
            raise HTTPException(500, f"UFDR parse failed: {e}") from e
        return {
            "case": c.__dict__,
            "rel_path": payload.get("rel_path"),
            "name": payload.get("name"),
            "chat_count": payload.get("chat_count"),
            "message_count": payload.get("message_count"),
            "sources": payload.get("sources") or [],
            "owners": payload.get("owners") or [],
            "directory_size": payload.get("directory_size") or 0,
            "note": payload.get("note"),
            "parser": payload.get("parser"),
            "chats": chat_summaries(payload),
        }

    @app.get("/api/forensics/cellebrite/chat")
    def api_forensics_cellebrite_chat(
        path: str = Query(..., min_length=1),
        chat_id: str = Query(..., min_length=1),
        case_id: int | None = None,
    ) -> dict[str, Any]:
        """One chat thread with messages from a UFDR."""
        c = resolve_case(case_id=case_id)
        if not ufedlib_available():
            raise HTTPException(503, "ufedlib-py not installed on server")
        try:
            payload = parse_ufdr_chats_for_case(c.files_root, path, use_cache=True)
        except FileNotFoundError:
            raise HTTPException(404, "UFDR not found") from None
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        except Exception as e:
            raise HTTPException(500, f"UFDR parse failed: {e}") from e
        chat = get_chat(payload, chat_id)
        if not chat:
            raise HTTPException(404, "chat not found")
        return {"case": c.__dict__, "rel_path": path, "chat": chat}

    @app.get("/api/forensics/csli/map")
    def api_forensics_csli_map(
        case_id: int | None = None,
        refresh: bool = False,
    ) -> dict[str, Any]:
        """Map payload: cell towers + call/location pings from CSLI / tower-dump files."""
        c = resolve_case(case_id=case_id)
        if refresh:
            clear_scan_cache()
        try:
            payload = parse_csli_map_for_case(c.files_root, use_cache=not refresh)
        except Exception as e:
            raise HTTPException(500, f"CSLI map parse failed: {e}") from e
        pins = db.list_map_pins(c.id)
        phone_labels = db.get_csli_phone_labels(c.id)
        events = payload.get("events") or []
        truncated = len(events) > CSLI_MAP_EVENT_CAP
        return {
            "case": c.__dict__,
            **payload,
            # Browser safety valve only; MCP csli_events always sees every event.
            "events": events[:CSLI_MAP_EVENT_CAP] if truncated else events,
            "events_truncated": truncated,
            "pins": pins,
            "phone_labels": phone_labels,
            "case_timezone": db.get_case_timezone(c.id),
        }

    @app.put("/api/cases/{case_id}/timezone")
    async def api_case_timezone(case_id: int, request: Request) -> dict[str, Any]:
        """Set the case's local timezone (IANA name, e.g. America/Chicago)."""
        payload = await request.json()
        c = resolve_case(case_id=case_id)
        try:
            tz = db.set_case_timezone(c.id, str(payload.get("timezone") or ""))
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        return {"ok": True, "case_timezone": tz}

    @app.get("/api/forensics/search")
    def api_forensics_search(
        q: str = "",
        case_id: int | None = None,
        top_k: int = 25,
    ) -> dict[str, Any]:
        """Search forensic files + CSLI events + map pins."""
        c = resolve_case(case_id=case_id)
        pins = db.list_map_pins(c.id)
        try:
            result = search_forensics(c.files_root, q, top_k=top_k, map_pins=pins)
        except Exception as e:
            raise HTTPException(500, f"forensics search failed: {e}") from e
        return {"case": c.__dict__, **result}

    @app.get("/api/forensics/map/pins")
    def api_map_pins_list(
        case_id: int | None = None,
        phone: str | None = None,
    ) -> dict[str, Any]:
        c = resolve_case(case_id=case_id)
        return {"case": c.__dict__, "pins": db.list_map_pins(c.id, phone=phone)}

    @app.post("/api/forensics/map/pins")
    async def api_map_pins_add(request: Request) -> dict[str, Any]:
        payload = await request.json()
        case_id = payload.get("case_id")
        c = resolve_case(case_id=int(case_id) if case_id is not None else None)
        try:
            pin = db.add_map_pin(
                c.id,
                label=str(payload.get("label") or "Point of interest"),
                lat=payload.get("lat"),
                lon=payload.get("lon"),
                note=str(payload.get("note") or ""),
                phone=payload.get("phone"),
                source_path=payload.get("source_path") or payload.get("rel_path"),
                kind=str(payload.get("kind") or "user"),
                event_when=payload.get("event_when") or payload.get("when"),
            )
        except (TypeError, ValueError) as e:
            raise HTTPException(400, str(e)) from e
        return {"ok": True, "case": c.__dict__, "pin": pin}

    @app.patch("/api/forensics/map/pins")
    async def api_map_pins_update(request: Request) -> dict[str, Any]:
        payload = await request.json()
        case_id = payload.get("case_id")
        pin_id = payload.get("pin_id") or payload.get("id")
        if pin_id is None:
            raise HTTPException(400, "pin_id required")
        c = resolve_case(case_id=int(case_id) if case_id is not None else None)
        try:
            pin = db.update_map_pin(
                c.id,
                int(pin_id),
                label=payload.get("label"),
                note=payload.get("note"),
                event_when=payload.get("event_when") or payload.get("when"),
                lat=payload.get("lat"),
                lon=payload.get("lon"),
                phone=payload.get("phone"),
            )
        except (TypeError, ValueError) as e:
            raise HTTPException(400, str(e)) from e
        if not pin:
            raise HTTPException(404, "pin not found")
        return {"ok": True, "case": c.__dict__, "pin": pin}

    @app.delete("/api/forensics/map/pins")
    def api_map_pins_delete(
        pin_id: int,
        case_id: int | None = None,
    ) -> dict[str, Any]:
        c = resolve_case(case_id=case_id)
        ok = db.delete_map_pin(c.id, pin_id)
        if not ok:
            raise HTTPException(404, "pin not found")
        return {"ok": True, "id": pin_id}

    @app.put("/api/forensics/csli/phone-label")
    async def api_csli_phone_label(request: Request) -> dict[str, Any]:
        """Rename a CSLI phone for display (does not change source data)."""
        payload = await request.json()
        case_id = payload.get("case_id")
        phone = payload.get("phone")
        label = payload.get("label") or payload.get("name") or ""
        c = resolve_case(case_id=int(case_id) if case_id is not None else None)
        try:
            labels = db.set_csli_phone_label(c.id, str(phone or ""), str(label))
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        return {"ok": True, "case": c.__dict__, "phone_labels": labels}

    @app.get("/api/bwc/index")
    def api_bwc_index(case_id: int | None = None) -> dict[str, Any]:
        """Multi-cam bodycam/dashcam index (timed speech + visual segments)."""
        c = resolve_case(case_id=case_id)
        idx = build_bwc_index(db, c)
        idx["timeline_offsets"] = db.get_bwc_timeline_offsets(c.id)
        return idx

    @app.post("/api/bwc/offsets")
    async def api_bwc_offsets(request: Request) -> dict[str, Any]:
        """Replace the case's per-clip timeline sync offsets (seconds)."""
        payload = await request.json()
        case_id = payload.get("case_id")
        offsets = payload.get("offsets")
        if not isinstance(offsets, dict):
            raise HTTPException(400, "offsets must be an object")
        c = resolve_case(case_id=int(case_id) if case_id is not None else None)
        return {"ok": True, "timeline_offsets": db.set_bwc_timeline_offsets(c.id, offsets)}

    @app.get("/api/bwc/label-suggestions")
    def api_bwc_label_suggestions(case_id: int | None = None) -> dict[str, Any]:
        """Person/officer entities for camera labeling."""
        c = resolve_case(case_id=case_id)
        return label_suggestions(db, c)

    @app.post("/api/bwc/label")
    async def api_bwc_label(request: Request) -> dict[str, Any]:
        """Rename a camera lane (meta.media.officer) for one clip or all from that camera."""
        payload = await request.json()
        case_id = payload.get("case_id")
        file_id = payload.get("file_id")
        label = payload.get("label")
        scope = payload.get("scope") or "camera"
        if file_id is None:
            raise HTTPException(400, "file_id required")
        c = resolve_case(case_id=int(case_id) if case_id is not None else None)
        try:
            result = apply_camera_label(
                db,
                c,
                file_id=int(file_id),
                label=None if label is None else str(label),
                scope=str(scope),
            )
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        # Return fresh index so the client can refresh lanes without a second round-trip.
        result["index"] = build_bwc_index(db, c)
        result["index"]["timeline_offsets"] = db.get_bwc_timeline_offsets(c.id)
        return result

    @app.get("/api/files/detail")
    def api_file_detail(
        path: str = Query(..., min_length=1),
        case_id: int | None = None,
    ) -> dict[str, Any]:
        """Document payload for the review UI: text, meta, entities, tags, URLs."""
        c = resolve_case(case_id=case_id)
        read_path, via = db.resolve_processed_path(c.id, path)
        detail = db.get_file_detail(c.id, read_path)
        if not detail:
            raise HTTPException(404, "file not ingested (no DB row); browse disk via /api/files/list")
        urls = file_urls(settings, c, path)
        mime = detail.get("mime") or mimetypes.guess_type(detail.get("name") or path)[0]
        lower = (detail.get("name") or path).lower()
        kind = "other"
        if mime == "application/pdf" or lower.endswith(".pdf"):
            kind = "pdf"
        elif mime and mime.startswith("image/"):
            kind = "image"
        elif mime and mime.startswith("video/"):
            kind = "video"
        elif mime and mime.startswith("audio/"):
            kind = "audio"
        elif mime and (
            mime.startswith("text/")
            or lower.endswith((".txt", ".md", ".csv", ".log", ".json", ".xml", ".kml", ".st3"))
        ):
            kind = "text"
        entities = detail.get("entities") or []
        tags = detail.get("tags") or []
        ent_keys: list[tuple[str, str]] = []
        for e in entities:
            if isinstance(e, dict):
                et = str(e.get("type") or e.get("label") or "other").strip().lower() or "other"
                lab = str(
                    e.get("canonical")
                    or e.get("text")
                    or e.get("value")
                    or e.get("name")
                    or e.get("mention")
                    or ""
                ).strip()
            else:
                et, lab = "other", str(e).strip()
            if lab:
                ent_keys.append((et, lab))
        tag_labels: list[str] = []
        for t in tags:
            if isinstance(t, str):
                lab = t.strip()
            elif isinstance(t, dict):
                lab = str(t.get("name") or t.get("label") or t.get("tag") or "").strip()
            else:
                lab = str(t).strip()
            if lab:
                tag_labels.append(lab)
        facet_counts = db.facet_doc_counts_for_labels(
            c.id, entities=ent_keys, tags=tag_labels
        )
        return {
            "case": c.__dict__,
            "file": {
                "id": detail["id"],
                "rel_path": detail["rel_path"],
                "name": detail["name"],
                "bates": detail.get("bates"),
                "mime": mime,
                "size": detail.get("size"),
                "status": detail.get("status"),
                "error": detail.get("error"),
                "kind": kind,
                "meta": detail.get("meta") or {},
                "manifest": detail.get("manifest"),
                "entities": entities,
                "tags": tags,
                "facet_counts": facet_counts,
                "text": detail.get("text") or "",
                "chunk_count": len(detail.get("chunks") or []),
                "chunks": detail.get("chunks") or [],
                "hot_doc": bool(detail.get("hot_doc")),
                "user_note": detail.get("user_note") or "",
                "user_tags": detail.get("user_tags") or [],
                "same_file_as": read_path if via == "duplicate" else None,
                "text_copy_of": read_path if via == "text_sidecar" else None,
                "duplicates": db.duplicates_of(c.id, read_path),
                **urls,
            },
        }

    @app.get("/api/notebook/skills")
    def api_notebook_skills() -> dict[str, Any]:
        from .notebook import list_notebook_skills, notebook_skills_dir

        return {
            "ok": True,
            "dir": str(notebook_skills_dir()),
            "skills": list_notebook_skills(),
        }

    @app.get("/api/notebook/skill")
    def api_notebook_skill(name: str | None = None) -> dict[str, Any]:
        from .notebook import list_notebook_skills, load_notebook_skill_recipe

        if not name:
            return {
                "ok": True,
                "dir": "skills/",
                "overview": load_notebook_skill_text(strip_frontmatter=False),
                "skills": list_notebook_skills(),
                "instructions": (
                    "This is the skill list. Pass ?name=cowork | cross-examination | timeline "
                    "(or another skills/*.md stem) for full Markdown. Mirrored at Meta/Skills/*."
                ),
            }
        try:
            body = load_notebook_skill_recipe(name, strip_frontmatter=False)
        except FileNotFoundError as e:
            raise HTTPException(404, str(e)) from e
        return {
            "ok": True,
            "name": name,
            "wiki_path": f"Meta/Skills/{name}",
            "skill": body,
        }

    @app.get("/api/notebook/pages")
    def api_notebook_pages(case_id: int | None = None) -> dict[str, Any]:
        c = resolve_case(case_id=case_id)
        db.ensure_notebook_home(c.id, c.display_name)
        return {"case": c.__dict__, "pages": db.list_notebook_pages(c.id)}

    @app.get("/api/notebook/page")
    def api_notebook_get(
        path: str = Query(..., min_length=1),
        case_id: int | None = None,
    ) -> dict[str, Any]:
        c = resolve_case(case_id=case_id)
        page = db.get_notebook_page(c.id, path)
        if not page:
            raise HTTPException(404, "notebook page not found")
        return {"case": c.__dict__, "page": page}

    @app.put("/api/notebook/page")
    async def api_notebook_put(request: Request) -> dict[str, Any]:
        payload = await request.json()
        case_id = payload.get("case_id")
        path = payload.get("path") or ""
        title = payload.get("title") or ""
        body = payload.get("body")
        if body is None:
            body = ""
        c = resolve_case(case_id=int(case_id) if case_id is not None else None)
        try:
            page = db.upsert_notebook_page(c.id, str(path), str(title), str(body))
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        return {"ok": True, "case": c.__dict__, "page": page}

    @app.delete("/api/notebook/page")
    def api_notebook_delete(
        path: str = Query(..., min_length=1),
        case_id: int | None = None,
    ) -> dict[str, Any]:
        c = resolve_case(case_id=case_id)
        ok = db.delete_notebook_page(c.id, path)
        if not ok:
            raise HTTPException(404, "notebook page not found")
        return {"ok": True, "path": db.normalize_notebook_path(path)}

    @app.post("/api/notebook/witness-pack")
    async def api_notebook_witness_pack(request: Request) -> dict[str, Any]:
        payload = await request.json() if request.headers.get("content-type", "").startswith("application/json") else {}
        case_id = payload.get("case_id")
        min_count = int(payload.get("min_count") or 2)
        max_witnesses = int(payload.get("max_witnesses") or 40)
        c = resolve_case(case_id=int(case_id) if case_id is not None else None)
        result = build_witness_pack(
            db,
            settings,
            c,
            min_count=max(1, min_count),
            max_witnesses=max(1, min(max_witnesses, 100)),
        )
        return {"ok": True, **result}

    @app.get("/browser", response_class=HTMLResponse)
    def browser() -> HTMLResponse:
        html_path = WEB_DIR / "browser.html"
        if not html_path.exists():
            return HTMLResponse("<h1>browser.html missing</h1>", status_code=500)
        return HTMLResponse(html_path.read_text(encoding="utf-8"))

    @app.get("/app", response_class=HTMLResponse)
    @app.get("/", response_class=HTMLResponse)
    def root() -> HTMLResponse:
        html_path = WEB_DIR / "app.html"
        if not html_path.exists():
            return HTMLResponse(
                "<h1>Marshal</h1><p><a href=/browser>Legacy browser</a></p>",
                status_code=500,
            )
        return HTMLResponse(html_path.read_text(encoding="utf-8"))

    def _safe_file(slug: str, rel: str) -> tuple[Any, Path]:
        c = resolve_case(slug=slug)
        root = Path(c.files_root).resolve()
        parts = [unquote(p) for p in rel.split("/") if p]
        target = (root.joinpath(*parts)).resolve()
        if not target.is_relative_to(root):
            raise HTTPException(403, "path escapes root")
        if not target.is_file():
            raise HTTPException(404, "file not found")
        return c, target

    def _known_sha256(c: Any, target: Path) -> str | None:
        """The ingest-time SHA-256, if the file on disk still matches that record."""
        rel = target.relative_to(Path(c.files_root).resolve()).as_posix()
        row = db.get_file(c.id, rel)
        if not row or not row["sha256"]:
            return None
        st = target.stat()
        if row["size"] != st.st_size or row["mtime"] is None or abs(row["mtime"] - st.st_mtime) > 1e-3:
            return None
        return str(row["sha256"])

    @app.get("/files/{slug}/{rel_path:path}")
    def serve_file(slug: str, rel_path: str, dl: int = 0) -> FileResponse:
        c, target = _safe_file(slug, rel_path)
        mime = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        # Lets a download client verify what it saved (Claude Desktop pull extension).
        sha = _known_sha256(c, target)
        return FileResponse(
            path=str(target),
            media_type=mime,
            filename=target.name,
            content_disposition_type="attachment" if dl == 1 else "inline",
            headers={"X-Marshal-SHA256": sha} if sha else None,
        )

    @app.get("/view/{slug}/{rel_path:path}")
    def view_file(slug: str, rel_path: str) -> Response:
        _c, target = _safe_file(slug, rel_path)
        mime = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        # Relative URLs so preview works over Tailscale / any host (not public_base localhost).
        enc = encode_rel_path("/".join(unquote(p) for p in rel_path.split("/") if p))
        raw_url = f"/files/{slug}/{enc}"
        download_url = html.escape(f"{raw_url}?dl=1", quote=True)
        name = target.name
        # Discovery filenames are untrusted: escape for both text and quoted attributes.
        safe = html.escape(name, quote=True)
        lower = name.lower()
        is_pdf = mime == "application/pdf" or lower.endswith(".pdf")
        is_image = mime.startswith("image/")
        is_text = mime.startswith("text/") or lower.endswith((".txt", ".md", ".csv", ".log", ".json", ".xml", ".kml", ".st3"))
        if is_pdf or is_image:
            raw_attr = html.escape(raw_url, quote=True)
            pdf_src = f"{raw_attr}#toolbar=0&amp;navpanes=0&amp;scrollbar=0&amp;view=FitH"
            media = (
                f"<iframe src='{pdf_src}' title='{safe}'></iframe>"
                if is_pdf
                else f"<img src='{raw_attr}' alt='{safe}'/>"
            )
            body = f"""<!doctype html><html><head><meta charset=utf-8><title>{safe}</title>
            <style>html,body{{margin:0;height:100%;background:#111;overflow:hidden}}
            iframe,img{{width:100%;height:100%;border:0;display:block}}
            img{{object-fit:contain}}</style></head>
            <body>{media}</body></html>"""
            return HTMLResponse(body)
        if is_text and target.stat().st_size < 2_000_000:
            text = target.read_text(encoding="utf-8", errors="replace")
            esc = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            return HTMLResponse(
                f"""<!doctype html><meta charset=utf-8><title>{safe}</title>
                <style>body{{margin:0;background:#111;color:#eee;font:13px/1.45 ui-monospace,Menlo,monospace}}
                header{{padding:8px 12px;background:#1b1b1b;font:14px system-ui}}
                a{{color:#9fdfc2}}pre{{padding:16px;white-space:pre-wrap}}</style>
                <header>{safe} · <a href="{download_url}">Download</a></header><pre>{esc}</pre>"""
            )
        return FileResponse(str(target), filename=name, content_disposition_type="attachment")

    # --- MCP JSON tools via simple HTTP helpers used by mcp_app ---
    @app.get("/api/mcp/instructions")
    def api_mcp_instructions(full: bool = False) -> dict[str, Any]:
        """Short pointer by default; ?full=1 returns the Cowork playbook Markdown."""
        from .notebook import load_cowork_playbook, playbook_pointer

        ptr = playbook_pointer(settings.public_base)
        if not full:
            return {
                "ok": True,
                "summary": (
                    "search/ask → get_file (page if needed) → notebook_upsert with [[doc:]]. "
                    "Forensics: forensics_overview / csli_events / forensics_search; phone chats: "
                    "cellebrite_chats / cellebrite_messages / cellebrite_search (search does not cover chats). "
                    "Big results are paged: follow notice / next_offset when truncated=true. "
                    "(pull data; you analyze). Optional map_pin_*. "
                    "Discovery read-only; writable: notebook, user_note, hot_doc, user_tags, map pins."
                ),
                "playbook": ptr,
            }
        return {
            "ok": True,
            "playbook": ptr,
            "skill": load_cowork_playbook(strip_frontmatter=False),
        }

    @app.get("/api/mcp/tools")
    def mcp_tools_catalog() -> dict[str, Any]:
        from .notebook import playbook_pointer

        return {
            "discovery_writable": False,
            "notes": (
                "Discovery files on disk are read-only via MCP/API. "
                "Writable surfaces: notebook pages, file user_note, file hot_doc, file user_tags, "
                "forensics map pins (map_pin_add / map_pin_update / map_pin_delete / csli_phone_rename). "
                "list_flagged_files returns hot docs and docs with notes."
            ),
            "playbook": playbook_pointer(settings.public_base),
            "tools": [
                "list_cases",
                "set_active_case",
                "get_active_case",
                "get_instructions",
                "browse_case_files",
                "search",
                "ask",
                "get_file",
                "get_file_link",
                "open_file_browser",
                "set_file_note",
                "set_file_hot_doc",
                "list_flagged_files",
                "set_file_tags",
                "forensics_overview",
                "csli_events",
                "forensics_search",
                "cellebrite_chats",
                "cellebrite_messages",
                "cellebrite_search",
                "map_pin_list",
                "map_pin_add",
                "map_pin_update",
                "map_pin_delete",
                "csli_phone_rename",
                "notebook_list",
                "notebook_get",
                "notebook_upsert",
                "notebook_delete",
                "notebook_skill",
                "notebook_build_witness_pack",
            ],
        }

    @app.get("/api/files/flagged")
    def api_files_flagged(case_id: int | None = None) -> dict[str, Any]:
        """Hot docs and documents with reviewer notes."""
        c = resolve_case(case_id=case_id)
        entries = []
        for f in db.list_flagged_files(c.id):
            urls = file_urls(settings, c, f["rel_path"])
            entries.append({**f, **urls})
        return {
            "case": c.__dict__,
            "mode": "notes",
            "count": len(entries),
            "entries": entries,
        }

    @app.put("/api/files/note")
    async def api_file_note(request: Request) -> dict[str, Any]:
        payload = await request.json()
        case_id = payload.get("case_id")
        path = str(payload.get("path") or "")
        note = payload.get("note")
        if note is None:
            note = ""
        c = resolve_case(case_id=int(case_id) if case_id is not None else None)
        try:
            out = db.set_file_user_note(c.id, path, str(note))
        except ValueError as e:
            raise HTTPException(404, str(e)) from e
        return {"ok": True, "case": c.__dict__, **out}

    @app.put("/api/files/tags")
    async def api_file_tags(request: Request) -> dict[str, Any]:
        payload = await request.json()
        case_id = payload.get("case_id")
        path = str(payload.get("path") or "")
        tags = payload.get("tags") or []
        if not isinstance(tags, list):
            raise HTTPException(400, "tags must be a list of strings")
        c = resolve_case(case_id=int(case_id) if case_id is not None else None)
        # Prefer meta.tags when `kind` is document; keep user_tags for MCP compatibility.
        kind = str(payload.get("kind") or "document").lower()
        try:
            if kind in ("user", "user_tags"):
                out = db.set_file_user_tags(c.id, path, [str(t) for t in tags])
            else:
                out = db.set_file_tags(c.id, path, [str(t) for t in tags])
        except ValueError as e:
            raise HTTPException(404, str(e)) from e
        return {"ok": True, "case": c.__dict__, **out}

    @app.put("/api/files/entities")
    async def api_file_entities(request: Request) -> dict[str, Any]:
        payload = await request.json()
        case_id = payload.get("case_id")
        path = str(payload.get("path") or "")
        entities = payload.get("entities") or []
        if not isinstance(entities, list):
            raise HTTPException(400, "entities must be a list")
        c = resolve_case(case_id=int(case_id) if case_id is not None else None)
        try:
            out = db.set_file_entities(c.id, path, entities)
        except ValueError as e:
            raise HTTPException(404, str(e)) from e
        return {"ok": True, "case": c.__dict__, **out}

    @app.put("/api/files/hot")
    async def api_file_hot(request: Request) -> dict[str, Any]:
        payload = await request.json()
        case_id = payload.get("case_id")
        path = str(payload.get("path") or "")
        hot = bool(payload.get("hot"))
        c = resolve_case(case_id=int(case_id) if case_id is not None else None)
        try:
            out = db.set_file_hot_doc(c.id, path, hot)
        except ValueError as e:
            raise HTTPException(404, str(e)) from e
        return {"ok": True, "case": c.__dict__, **out}

    return app


def build_mcp_server(settings: Settings, db: Database, embedder: Embedder):
    """
    FastMCP server sharing the same DB/search stack.

    Discovery dump on disk is **read-only** here (no create/delete/modify of
    production files). Writable via MCP: notebook pages, per-file user_note,
    per-file hot_doc, per-file user_tags, forensics map pins. Ingest remains a
    separate CLI/ops path.
    """
    import functools
    import inspect

    from mcp.server.mcpserver import MCPServer
    from mcp.server.mcpserver.exceptions import ToolError

    mcp = MCPServer("marshal")

    # The MCP SDK hides the text of any exception other than ToolError
    # ("Error executing tool get_file"). Our tools signal expected failures
    # (file not found, path escapes root, bad mode, ...) with ValueError & co, so
    # re-raise those as ToolError for the client to read. Real crashes stay masked.
    _expected_errors = (
        ValueError, FileNotFoundError, KeyError, PermissionError, LookupError, EmbedConfigError,
    )
    _register_tool = mcp.tool

    def _tool_with_readable_errors(*dargs: Any, **dkwargs: Any):
        def deco(fn):
            @functools.wraps(fn)
            def wrapper(*args: Any, **kwargs: Any):
                try:
                    return fn(*args, **kwargs)
                except ToolError:
                    raise
                except _expected_errors as e:
                    msg = e.args[0] if isinstance(e, KeyError) and e.args else str(e)
                    raise ToolError(str(msg) or type(e).__name__) from e

            wrapper.__signature__ = inspect.signature(fn)  # type: ignore[attr-defined]
            return _register_tool(*dargs, **dkwargs)(wrapper)

        return deco

    mcp.tool = _tool_with_readable_errors  # type: ignore[method-assign]

    def active_or(case_id: int | None = None):
        if case_id is not None:
            c = db.get_case_by_id(case_id)
            if not c:
                raise ValueError(f"case not found: {case_id} (see list_cases)")
            return c
        c = db.get_active_case()
        if not c:
            raise ValueError("No active case. Ingest a case first.")
        return c

    def resolve_under_root(case: Any, path: str) -> Path:
        root = Path(case.files_root).resolve()
        target = (root / path).resolve()
        if not target.is_relative_to(root):
            raise ValueError("path escapes case root")
        return target

    GET_FILE_MAX_CHARS = 40_000
    GET_FILE_MAX_CHUNKS = 50

    def explain_unindexed(case: Any, path: str) -> str:
        """Why get_file has no text for `path`, and what to call instead."""
        target = resolve_under_root(case, path)
        on_disk = target.is_file()
        rows = db.list_production_manifest(case.id, limit=20000)
        row = next((r for r in rows if r.get("rel_path") == path), None)
        ext = target.suffix.lower()
        if not on_disk and not row:
            if target.is_dir():
                return f"{path} is a folder, not a file. List it with browse_case_files(path={path!r})."
            return f"file not found: {path} (use browse_case_files or search to find the right path)"
        if ext == ".ufdr":
            return (
                f"{path} is a Cellebrite phone extraction (UFDR). Its chats and messages are not in the "
                "document index, so get_file has no text for it. Use cellebrite_chats(path=...) to list its "
                "conversations, cellebrite_messages(path, chat_id) to read one, and cellebrite_search(query) "
                "to search message text across phones."
            )
        if ext == ".zip":
            members = [r["rel_path"] for r in rows if r.get("parent_zip") == path]
            if not members:
                return (
                    f"{path} is a zip archive and no files were extracted from it (empty, encrypted or not "
                    "readable). get_file_link gives the original archive."
                )
            shown = members[:25]
            more = f" … and {len(members) - len(shown)} more" if len(members) > len(shown) else ""
            folder = str(Path(members[0]).parent)
            return (
                f"{path} is a zip archive, so it has no text of its own. Marshal unzipped it into "
                f"{folder!r} ({len(members)} file{'s' if len(members) != 1 else ''}). Read those with get_file: "
                + "; ".join(shown) + more
            )
        status = (row or {}).get("ingest_status") or "not ingested"
        why = {
            "skipped_not_covered": "Marshal does not extract text from this file type",
            "skipped": "it was skipped at ingest",
            "error": f"ingest failed: {(row or {}).get('error') or 'unknown error'}",
            "pending": "it has not been ingested yet",
        }.get(status, f"ingest status is {status}")
        return f"{path} exists but has no indexed text ({why}). get_file_link gives a download URL for the original."

    @mcp.tool()
    def list_cases() -> dict[str, Any]:
        """List Marshal cases."""
        return {"cases": [c.__dict__ for c in db.list_cases()], "active": getattr(db.get_active_case(), "__dict__", None)}

    @mcp.tool()
    def set_active_case(case_id: int) -> dict[str, Any]:
        """Set the active case for subsequent search/browse calls."""
        c = db.set_active_case(case_id)
        return {"ok": True, "active": c.__dict__}

    @mcp.tool()
    def get_active_case() -> dict[str, Any]:
        """Return the active case."""
        from .notebook import playbook_pointer

        c = db.get_active_case()
        return {
            "active": c.__dict__ if c else None,
            "playbook": playbook_pointer(settings.public_base),
        }

    @mcp.tool()
    def get_instructions(full: bool = False) -> dict[str, Any]:
        """Return a short Cowork playbook pointer, or full=True for the complete Markdown skill (skills/cowork.md). Prefer the pointer unless you need the full rules."""
        from .notebook import load_cowork_playbook, playbook_pointer

        ptr = playbook_pointer(settings.public_base)
        if not full:
            return {
                "ok": True,
                "summary": (
                    "search/ask → get_file (page if needed) → notebook_upsert with [[doc:]]. "
                    "Forensics: forensics_overview / csli_events / forensics_search; phone chats: "
                    "cellebrite_chats / cellebrite_messages / cellebrite_search (search does not cover chats). "
                    "Big results are paged: follow notice / next_offset when truncated=true. "
                    "(pull data; you analyze). Optional map_pin_*. "
                    "Discovery read-only; writable: notebook, user_note, hot_doc, user_tags, map pins."
                ),
                "playbook": ptr,
            }
        return {
            "ok": True,
            "playbook": ptr,
            "skill": load_cowork_playbook(strip_frontmatter=False),
        }

    @mcp.tool()
    def browse_case_files(case_id: int | None = None, path: str = "", show_duplicates: bool = False) -> dict[str, Any]:
        """Read-only: list files/folders with Bates labels and open_url/download_url. Exact duplicate copies and production text sidecars are hidden (counts in hidden_duplicates / hidden_duplicate_folders); pass show_duplicates=true to list them."""
        c = active_or(case_id)
        data = list_dir(db, settings, c, path, show_duplicates=show_duplicates)
        data["browser_url"] = f"{settings.public_base.rstrip('/')}/browser?case_id={c.id}"
        if path:
            data["browser_url"] += f"&path={encode_rel_path(path)}"
        return data

    @mcp.tool()
    def search(
        query: str,
        case_id: int | None = None,
        mode: str = "hybrid",
        top_k: int = 12,
    ) -> dict[str, Any]:
        """Read-only: hybrid/keyword/semantic search over indexed documents, photos and audio/video transcripts (not Cellebrite phone chats; use cellebrite_search). Returns structured hits (Bates, snippet, rel_path, open_url). Prefer this when you need individual chunks to cite or push into the notebook."""
        from .notebook import playbook_pointer

        c = active_or(case_id)
        if mode not in ("hybrid", "keyword", "semantic"):
            raise ValueError("mode must be hybrid|keyword|semantic")
        hits = search_case(db, settings, embedder, c, query, mode=mode, top_k=top_k)  # type: ignore
        return {
            "case": c.__dict__,
            "query": query,
            "mode": mode,
            "hits": hits,
            "playbook": playbook_pointer(settings.public_base),
        }

    @mcp.tool()
    def ask(question: str, case_id: int | None = None, top_k: int = 8) -> dict[str, Any]:
        """Read-only convenience over search: same hybrid hits plus a single packed `context` string for the host LLM to answer. Use search when you need structured cites; use ask when drafting an answer from chunks."""
        from .notebook import playbook_pointer

        c = active_or(case_id)
        hits = search_case(db, settings, embedder, c, question, mode="hybrid", top_k=top_k)
        context = "\n\n".join(
            f"[{h.get('bates') or h.get('name')} | {h.get('rel_path')}]\n{h.get('snippet')}"
            for h in hits
        )
        return {
            "case": c.__dict__,
            "question": question,
            "hits": hits,
            "context": context,
            "instructions": (
                "Answer from context/hits. Cite rel_path with [[doc:rel_path|label]] "
                "when writing notebook pages. Discovery files are read-only."
            ),
            "playbook": playbook_pointer(settings.public_base),
        }

    @mcp.tool()
    def get_file(
        path: str,
        case_id: int | None = None,
        max_chars: int = 8000,
        offset_chars: int = 0,
        chunk_offset: int = 0,
        chunk_limit: int = 0,
    ) -> dict[str, Any]:
        """
        Read-only: metadata + extracted text for a discovery file (never dumps the binary).

        Returns at most 40,000 characters per call (max_chars above that, or 0, is capped).
        When the text is cut short, truncated=true and `notice` says exactly how to continue:
        call again with offset_chars=next_offset_chars while has_more is true. For big files
        prefer search to find the relevant part first. Optional chunk_offset/chunk_limit
        (max 50) pages ingest chunks with page / time metadata instead of a flat string.
        Cellebrite .ufdr files and .zip archives have no text here; the error says what to use.
        """
        c = active_or(case_id)
        resolve_under_root(c, path)  # path-traversal guard; file may be DB-only if missing on disk
        read_path, via = db.resolve_processed_path(c.id, path)
        detail = db.get_file_detail(c.id, read_path)
        if not detail:
            raise ValueError(explain_unindexed(c, path))
        full = detail.get("text") or ""
        total = len(full)
        start = max(0, int(offset_chars or 0))
        if max_chars is None or int(max_chars) < 0:
            raise ValueError("max_chars must be >= 0")
        asked = int(max_chars)
        limit = GET_FILE_MAX_CHARS if asked == 0 or asked > GET_FILE_MAX_CHARS else asked
        capped = limit < (asked or total)
        text = full[start : start + limit]
        nxt = start + len(text)
        has_more = nxt < total
        next_off = nxt if has_more else None
        notice = None
        if has_more:
            remaining_calls = -(-(total - nxt) // limit)
            notice = (
                f"TRUNCATED: showing characters {start:,}–{nxt:,} of {total:,} ({100 * nxt / max(total, 1):.0f}% read)"
                + (f"; max_chars is capped at {GET_FILE_MAX_CHARS:,}" if capped else "")
                + f". To continue call get_file(path={path!r}, offset_chars={nxt})"
                + f" — about {remaining_calls} more call{'s' if remaining_calls != 1 else ''} for the rest."
                + (" Consider search(query) to jump to the part you need." if remaining_calls > 3 else "")
            )
        elif start >= total and total:
            notice = f"offset_chars={start:,} is past the end of the text ({total:,} chars)."
        elif not total:
            notice = "This file has no extracted text (blank page, silent audio, or text extraction failed)."

        chunks_out: list[dict[str, Any]] | None = None
        chunks_has_more = False
        chunks_next: int | None = None
        all_chunks = detail.get("chunks") or []
        n_chunks = len(all_chunks)
        chunk_notice = None
        if int(chunk_limit or 0) > 0:
            c0 = max(0, int(chunk_offset or 0))
            c1 = c0 + min(int(chunk_limit), GET_FILE_MAX_CHUNKS)
            page = []
            budget_hit = False
            used = 0
            for ch in all_chunks[c0:c1]:
                n = len(ch.get("text") or "")
                if page and used + n > GET_FILE_MAX_CHARS:
                    budget_hit = True
                    break
                page.append(ch)
                used += n
            c1 = c0 + len(page)
            chunks_out = [
                {
                    "chunk_index": ch.get("chunk_index"),
                    "page_start": ch.get("page_start"),
                    "page_end": ch.get("page_end"),
                    "heading": ch.get("heading"),
                    "start_sec": ch.get("start_sec"),
                    "end_sec": ch.get("end_sec"),
                    "text": ch.get("text") or "",
                }
                for ch in page
            ]
            chunks_has_more = c1 < n_chunks
            chunks_next = c1 if chunks_has_more else None
            if chunks_has_more:
                chunk_notice = (
                    f"TRUNCATED: chunks {c0}–{min(c1, n_chunks)} of {n_chunks}"
                    + (f" (chunk_limit is capped at {GET_FILE_MAX_CHUNKS})" if int(chunk_limit) > GET_FILE_MAX_CHUNKS and not budget_hit else "")
                    + (f" (stopped at {GET_FILE_MAX_CHARS:,} chars of chunk text)" if budget_hit else "")
                    + f". Continue with chunk_offset={c1}."
                )

        return {
            "ok": True,
            "case": c.__dict__,
            "path": path,
            "name": detail.get("name"),
            "bates": detail.get("bates"),
            "mime": detail.get("mime"),
            "status": detail.get("status"),
            "entities": (detail.get("entities") or [])[:100],
            "entity_count": len(detail.get("entities") or []),
            "tags": detail.get("tags") or [],
            "user_note": detail.get("user_note") or "",
            "user_tags": detail.get("user_tags") or [],
            "hot_doc": bool(detail.get("hot_doc")),
            "text": text,
            "text_total_chars": total,
            "offset_chars": start,
            "max_chars": limit,
            "next_offset_chars": next_off,
            "has_more": has_more,
            "truncated": has_more,
            "notice": notice,
            "chunk_count": n_chunks,
            "chunks": chunks_out,
            "chunk_offset": int(chunk_offset or 0) if chunks_out is not None else None,
            "chunk_limit": int(chunk_limit or 0) if chunks_out is not None else None,
            "chunks_next_offset": chunks_next,
            "chunks_has_more": chunks_has_more if chunks_out is not None else None,
            "chunks_notice": chunk_notice,
            "same_file_as": read_path if via == "duplicate" else None,
            "text_copy_of": read_path if via == "text_sidecar" else None,
            "duplicates": db.duplicates_of(c.id, read_path),
            "wiki_doc_link": f"[[doc:{path}|{detail.get('bates') or detail.get('name') or path}]]",
            "page_extraction": _page_provenance(detail),
            **file_urls(settings, c, path),
        }

    def _page_provenance(detail: dict[str, Any]) -> dict[str, Any] | None:
        """How each page's text was read (text layer / Tesseract / AI) and which are still poor."""
        if not detail.get("id"):
            return None
        s = db.page_summary(int(detail["id"]))
        if not s["pages"]:
            return None
        poor = s["poor_pages"]
        s["poor_pages"] = poor[:200]
        s["note"] = (
            f"{len(poor)} page(s) are graded poor: their text may be wrong or incomplete; "
            "check the page image before relying on it." if poor else None
        )
        return s

    @mcp.tool()
    def get_file_link(path: str, case_id: int | None = None) -> dict[str, Any]:
        """Read-only: open/download URLs for a case-relative discovery path."""
        c = active_or(case_id)
        target = resolve_under_root(c, path)
        if not target.is_file():
            raise ValueError("file not found under case root")
        row = db.get_file(c.id, path)
        return {
            "ok": True,
            "path": path,
            "name": target.name,
            "bates": row["bates"] if row else None,
            "size": target.stat().st_size,
            "sha256": row["sha256"] if row else None,
            **file_urls(settings, c, path),
            "save_locally": (
                "To save this file on the user's computer without a browser download, pass raw_url "
                "to the Marshal Pull desktop extension's save_files tool, if it is installed."
            ),
        }

    @mcp.tool()
    def open_file_browser(case_id: int | None = None, path: str = "") -> dict[str, Any]:
        """Read-only: URL to the Marshal Document Explorer for this path."""
        c = active_or(case_id)
        base = settings.public_base.rstrip("/")
        if path:
            url = f"{base}/#/cases/{c.id}?view=explorer&browse=folders&path={encode_rel_path(path)}"
        else:
            url = f"{base}/#/cases/{c.id}?view=explorer"
        return {"ok": True, "browser_url": url, "case": c.__dict__}

    @mcp.tool()
    def set_file_note(path: str, note: str, case_id: int | None = None) -> dict[str, Any]:
        """Writable annotation: set/clear reviewer note on a discovery file (SQLite meta only — never writes discovery bytes). Shows in Document Explorer Notes tab; non-empty notes appear in list_flagged_files. Pass empty string to clear."""
        c = active_or(case_id)
        out = db.set_file_user_note(c.id, path, note)
        return {"ok": True, "case": c.__dict__, **out}

    @mcp.tool()
    def set_file_hot_doc(path: str, hot: bool = True, case_id: int | None = None) -> dict[str, Any]:
        """Writable annotation: mark or unmark a discovery file as a hot doc (SQLite meta only). Hot docs show a diamond in Explorer and appear in list_flagged_files / the Notes browse list. Set hot=false to clear."""
        c = active_or(case_id)
        out = db.set_file_hot_doc(c.id, path, bool(hot))
        return {"ok": True, "case": c.__dict__, **out}

    @mcp.tool()
    def list_flagged_files(case_id: int | None = None) -> dict[str, Any]:
        """List discovery files flagged as hot_doc and/or that have a non-empty reviewer note. Same set as Document Explorer → Notes."""
        c = active_or(case_id)
        entries = []
        for f in db.list_flagged_files(c.id):
            entries.append({**f, **file_urls(settings, c, f["rel_path"])})
        return {
            "ok": True,
            "case": c.__dict__,
            "count": len(entries),
            "entries": entries,
        }

    @mcp.tool()
    def set_file_tags(path: str, tags: list[str], case_id: int | None = None) -> dict[str, Any]:
        """Writable annotation: set reviewer tags on a file (SQLite meta only — never writes discovery bytes). Ingest/AI tags remain separate."""
        c = active_or(case_id)
        out = db.set_file_user_tags(c.id, path, list(tags or []))
        return {"ok": True, "case": c.__dict__, **out}

    @mcp.tool()
    def notebook_list(case_id: int | None = None) -> dict[str, Any]:
        """List all notebook wiki pages for the case (dynamic tree — no fixed schema)."""
        c = active_or(case_id)
        db.ensure_notebook_home(c.id, c.display_name)
        return {"case": c.__dict__, "pages": db.list_notebook_pages(c.id)}

    @mcp.tool()
    def notebook_get(path: str, case_id: int | None = None) -> dict[str, Any]:
        """Read a notebook page by path (e.g. 'Theory' or 'Witnesses/Jane Doe/Cross outline')."""
        c = active_or(case_id)
        page = db.get_notebook_page(c.id, path)
        if not page:
            raise ValueError(f"notebook page not found: {path}")
        return {"case": c.__dict__, "page": page}

    @mcp.tool()
    def notebook_upsert(
        path: str,
        body: str,
        title: str = "",
        case_id: int | None = None,
    ) -> dict[str, Any]:
        """Writable: create/update a notebook Markdown page (not discovery files). Use [[doc:rel/path|label]] and [[page:Path|label]]. Load recipes via notebook_skill."""
        c = active_or(case_id)
        page = db.upsert_notebook_page(c.id, path, title or path.split("/")[-1], body)
        return {"ok": True, "page": page}

    @mcp.tool()
    def notebook_delete(path: str, case_id: int | None = None) -> dict[str, Any]:
        """Writable: delete a notebook page (never deletes discovery files)."""
        c = active_or(case_id)
        ok = db.delete_notebook_page(c.id, path)
        if not ok:
            raise ValueError(f"notebook page not found: {path}")
        return {"ok": True, "path": db.normalize_notebook_path(path)}

    @mcp.tool()
    def notebook_skill(name: str | None = None) -> dict[str, Any]:
        """List git-backed notebook recipes, or return one by name (e.g. cross-examination, timeline). Prefer this over reinventing prompts."""
        from .notebook import list_notebook_skills, load_notebook_skill_recipe

        if not name:
            return {
                "ok": True,
                "dir": "skills/",
                "overview": load_notebook_skill_text(strip_frontmatter=False),
                "skills": list_notebook_skills(),
                "instructions": (
                    "Skill list from repo skills/. Call again with name='cowork', "
                    "'cross-examination', 'timeline', or another skills/*.md stem. "
                    "Mirrored in the wiki at Meta/Skills/*."
                ),
            }
        try:
            body = load_notebook_skill_recipe(name, strip_frontmatter=False)
        except FileNotFoundError as e:
            raise ValueError(str(e)) from e
        return {
            "ok": True,
            "name": name,
            "wiki_path": f"Meta/Skills/{name}",
            "skill": body,
        }

    @mcp.tool()
    def notebook_build_witness_pack(
        case_id: int | None = None,
        min_count: int = 2,
        max_witnesses: int = 40,
    ) -> dict[str, Any]:
        """Optional helper: seed Witnesses/* from person entities. Prefer following the cross-examination skill via notebook_skill for full exam prep."""
        c = active_or(case_id)
        return build_witness_pack(
            db,
            settings,
            c,
            min_count=max(1, int(min_count)),
            max_witnesses=max(1, min(int(max_witnesses), 100)),
        )

    @mcp.tool()
    def forensics_overview(case_id: int | None = None) -> dict[str, Any]:
        """List forensic sources in the case (CSLI spreadsheets / AT&T returns, Cellebrite UFDRs). Use before csli_events or forensics_search."""
        c = active_or(case_id)
        summary = case_forensics_summary(c.files_root)
        return {
            "case": c.__dict__,
            **summary,
            "instructions": (
                "Pull CSLI rows with csli_events (filter by phone/day/start/end as needed). "
                "Search loosely with forensics_search. Phone chats from UFDRs: cellebrite_chats, "
                "cellebrite_messages, cellebrite_search. You analyze — Marshal only supplies data."
            ),
        }

    @mcp.tool()
    def csli_events(
        case_id: int | None = None,
        phone: str | None = None,
        day: str | None = None,
        start: str | None = None,
        end: str | None = None,
        source_path: str | None = None,
        limit: int = 100,
        offset: int = 0,
        refresh: bool = False,
    ) -> dict[str, Any]:
        """Pull CSLI / cell-site events for analysis (max 100 per call). Filter optionally by phone, day (YYYY-MM-DD), start/end (as-recorded timestamps), source_path substring. Page with offset=next_offset while has_more; truncated/notice say when rows were cut. Times include source_tz (AT&T is UTC). Tower lat/lon — not handset GPS. Analyze arbitrarily in Cowork."""
        c = active_or(case_id)
        cap = 100
        asked = int(limit or 100)
        result = query_csli_events(
            c.files_root,
            phone=phone,
            day=day,
            start=start,
            end=end,
            source_path=source_path,
            limit=min(max(1, asked), cap),
            offset=offset,
            use_cache=not refresh,
        )
        result["truncated"] = bool(result.get("has_more"))
        if result.get("has_more"):
            result["notice"] = (
                f"TRUNCATED: showing events {result['offset'] + 1}–{result['offset'] + result['returned']} "
                f"of {result['event_count']}" + (f" (limit is capped at {cap})" if asked > cap else "")
                + f". Call csli_events again with offset={result['next_offset']} (same filters) to continue, "
                "or narrow with phone/day/start/end."
            )
        return {"case": c.__dict__, **result}

    @mcp.tool()
    def forensics_search(
        query: str,
        case_id: int | None = None,
        top_k: int = 25,
    ) -> dict[str, Any]:
        """Keyword search over forensic file names and CSLI events (not chat messages; use cellebrite_search). For bulk pull + your own analysis prefer csli_events. pin_ready hits can be passed to map_pin_add."""
        c = active_or(case_id)
        pins = db.list_map_pins(c.id)
        result = search_forensics(c.files_root, query, top_k=top_k, map_pins=pins)
        return {"case": c.__dict__, **result}

    def _ufdr_payloads(c: Any, path: str | None) -> list[dict[str, Any]]:
        from .forensics_ufdr import find_ufdr_files

        if not ufedlib_available():
            raise ValueError("ufedlib-py is not installed on the Marshal server, so UFDR chats cannot be read.")
        if path:
            target = resolve_under_root(c, path)
            if target.suffix.lower() != ".ufdr":
                raise ValueError(f"{path} is not a .ufdr file. List phone extractions with forensics_overview.")
            if not target.is_file():
                raise ValueError(f"UFDR not found: {path} (see forensics_overview for the case's UFDRs)")
            paths = [path]
        else:
            paths = [u["rel_path"] for u in find_ufdr_files(c.files_root)]
            if not paths:
                raise ValueError("This case has no Cellebrite .ufdr extractions.")
        return [parse_ufdr_chats_for_case(c.files_root, p, use_cache=True) for p in paths]

    @mcp.tool()
    def cellebrite_chats(
        path: str | None = None,
        case_id: int | None = None,
        app: str | None = None,
        query: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        tz: str | None = None,
        sort: str = "recent",
        include_empty: bool = False,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        """Read-only: list conversations decoded from Cellebrite phone extractions (.ufdr). path = one UFDR (from forensics_overview); omit for every phone in the case. Filter by app (e.g. 'WhatsApp', 'Native Messages', 'Instagram'), query (name / number / preview), and date_from/date_to (YYYY-MM-DD, whole days in the case timezone or tz). sort = recent|messages|oldest. Max 200 per call; page with offset=next_offset while has_more. Then read a thread with cellebrite_messages."""
        c = active_or(case_id)
        from .mcp_chats import list_chats

        out = list_chats(
            _ufdr_payloads(c, path), app=app, query=query, date_from=date_from, date_to=date_to,
            tz=tz, case_tz=db.get_case_timezone(c.id), include_empty=include_empty, sort=sort,
            limit=limit, offset=offset,
        )
        return {"case": c.__dict__, **out}

    @mcp.tool()
    def cellebrite_messages(
        path: str,
        chat_id: str,
        case_id: int | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        tz: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> dict[str, Any]:
        """Read-only: messages in one Cellebrite chat thread, oldest first, with sender, UTC and local time. Optional date_from/date_to (YYYY-MM-DD, inclusive, case timezone or tz). Max 300 per call; page with offset=next_offset while has_more (truncated/notice say when cut). Each message has a stable index; to read around a cellebrite_search hit use offset=max(0, index-10) with no date filter."""
        from .forensics_ufdr import get_chat
        from .mcp_chats import read_messages

        c = active_or(case_id)
        payload = _ufdr_payloads(c, path)[0]
        chat = get_chat(payload, chat_id)
        if not chat:
            raise ValueError(f"chat not found: {chat_id} in {path} (list ids with cellebrite_chats(path={path!r}))")
        out = read_messages(
            payload, chat, date_from=date_from, date_to=date_to, tz=tz,
            case_tz=db.get_case_timezone(c.id), limit=limit, offset=offset,
        )
        return {"case": c.__dict__, **out}

    @mcp.tool()
    def cellebrite_search(
        query: str,
        case_id: int | None = None,
        path: str | None = None,
        app: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        tz: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        """Read-only: search message text (and sender) across Cellebrite phone extractions. Plain words = all must appear (case-insensitive); "quoted" = exact phrase; a phone number matches by digits. Optional path (one UFDR), app, date_from/date_to. Hits are oldest first with chat_id + index; max 100 per call, page with offset. Open context with cellebrite_messages(path, chat_id, offset=max(0, index-10), limit=25). The document search tool does NOT cover phone messages; use this."""
        from .mcp_chats import search_messages

        c = active_or(case_id)
        out = search_messages(
            _ufdr_payloads(c, path), query, app=app, date_from=date_from, date_to=date_to, tz=tz,
            case_tz=db.get_case_timezone(c.id), limit=limit, offset=offset,
        )
        return {"case": c.__dict__, **out}

    @mcp.tool()
    def map_pin_list(case_id: int | None = None, phone: str | None = None) -> dict[str, Any]:
        """List CSLI map pins (points of interest) for the case. Optional phone filter shows global pins + that phone's pins."""
        c = active_or(case_id)
        return {"case": c.__dict__, "pins": db.list_map_pins(c.id, phone=phone)}

    @mcp.tool()
    def map_pin_add(
        label: str,
        lat: float,
        lon: float,
        note: str = "",
        phone: str | None = None,
        source_path: str | None = None,
        event_when: str | None = None,
        case_id: int | None = None,
    ) -> dict[str, Any]:
        """Writable: pin a lat/lon on the Forensics CSLI map. Pins only appear for the event_when date (and near that time when a timeline stop is selected). Prefer event_when from forensics_search hits."""
        c = active_or(case_id)
        pin = db.add_map_pin(
            c.id,
            label=label,
            lat=lat,
            lon=lon,
            note=note or "",
            phone=phone,
            source_path=source_path,
            kind="user",
            event_when=event_when,
        )
        return {
            "ok": True,
            "pin": pin,
            "map_url": f"{settings.public_base.rstrip('/')}/#/cases/{c.id}?module=forensics&csli=1",
        }

    @mcp.tool()
    def map_pin_delete(pin_id: int, case_id: int | None = None) -> dict[str, Any]:
        """Writable: remove a map pin by id from map_pin_list."""
        c = active_or(case_id)
        ok = db.delete_map_pin(c.id, int(pin_id))
        if not ok:
            raise ValueError(f"pin not found: {pin_id}")
        return {"ok": True, "id": int(pin_id)}

    @mcp.tool()
    def map_pin_update(
        pin_id: int,
        label: str | None = None,
        note: str | None = None,
        event_when: str | None = None,
        lat: float | None = None,
        lon: float | None = None,
        phone: str | None = None,
        case_id: int | None = None,
    ) -> dict[str, Any]:
        """Writable: edit an existing map pin (label, note, event_when, coords, phone)."""
        c = active_or(case_id)
        pin = db.update_map_pin(
            c.id,
            int(pin_id),
            label=label,
            note=note,
            event_when=event_when,
            lat=lat,
            lon=lon,
            phone=phone,
        )
        if not pin:
            raise ValueError(f"pin not found: {pin_id}")
        return {"ok": True, "pin": pin}

    @mcp.tool()
    def csli_phone_rename(
        phone: str,
        label: str,
        case_id: int | None = None,
    ) -> dict[str, Any]:
        """Writable: set a display name for a CSLI phone number (UI + tools). Empty label clears it."""
        c = active_or(case_id)
        labels = db.set_csli_phone_label(c.id, phone, label)
        return {"ok": True, "phone_labels": labels}

    return mcp
