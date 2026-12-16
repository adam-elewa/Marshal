from __future__ import annotations

import os
from pathlib import Path
from typing import Optional

import typer
import uvicorn
from rich.console import Console

from .config import env, get_settings
from .db import Database
from .embed import EmbedConfigError, Embedder
from .ingest import ingest_case
from .manifest import prepare_production
from .server import build_mcp_server, create_app

app = typer.Typer(add_completion=False, no_args_is_help=True)
console = Console()


def _embedder(settings) -> Embedder:
    """Embedder, or a clean one-paragraph error instead of a traceback."""
    try:
        return Embedder(settings)
    except EmbedConfigError as e:
        console.print(f"[red]{e}[/red]")
        raise typer.Exit(1) from None


def _load_api_keys() -> None:
    """Pull API keys from ~/.marshal/env.sh when unset."""
    keys = ("VOYAGE_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY")
    missing = [k for k in keys if not os.environ.get(k)]
    if not missing:
        return
    env_sh = Path.home() / ".marshal" / "env.sh"
    if not env_sh.exists():
        return
    import shutil
    import subprocess

    if shutil.which("bash") is None:
        # No bash (e.g. Windows): read plain `export KEY=value` / `KEY=value` lines.
        for raw in env_sh.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw.strip()
            if line.startswith("export "):
                line = line[len("export "):].strip()
            k, sep, v = line.partition("=")
            k = k.strip()
            if not sep or k not in missing:
                continue
            v = v.strip().strip('"').strip("'")
            if v:
                os.environ[k] = v
        return

    try:
        export = " ".join(f'printf "%s\\n" "{k}=${k}"' for k in missing)
        out = subprocess.check_output(
            ["bash", "-lc", f'source "{env_sh}" >/dev/null 2>&1; {export}'],
            text=True,
        )
        for line in out.splitlines():
            if "=" not in line:
                continue
            k, _, v = line.partition("=")
            if k in missing and v.strip():
                os.environ[k] = v.strip()
    except Exception:
        pass


@app.command("prepare")
def prepare_cmd(
    files_root: Path = typer.Argument(..., exists=True, file_okay=False, dir_okay=True),
    slug: str = typer.Option(..., help="Case slug, e.g. my-case"),
    name: Optional[str] = typer.Option(None, help="Display name"),
    no_expand: bool = typer.Option(False, help="Skip zip expand (hash only)"),
) -> None:
    """Unzip production archives, then write a hashed file-by-file manifest for UX."""
    settings = get_settings()
    db = Database(settings.database_path)
    display = name or slug.replace("-", " ").title()
    console.print(f"DB: {settings.database_path}")
    console.print(
        f"ZIP expand: {settings.expand_zips and not no_expand} "
        f"(depth={settings.expand_zip_max_depth})"
    )
    result = prepare_production(
        files_root,
        settings,
        db=db,
        slug=slug,
        display_name=display,
        expand=not no_expand,
        log=lambda m: console.print(m),
    )
    console.print(
        {
            "slug": result.slug,
            "zip": result.zip_stats,
            "summary": {
                k: result.summary[k]
                for k in (
                    "file_count",
                    "total_bytes",
                    "ingestible_count",
                    "unique_sha256",
                    "by_kind",
                )
                if k in result.summary
            },
            "jsonl": result.jsonl_path,
            "summary_json": result.summary_path,
        }
    )


@app.command("dedupe")
def dedupe_cmd(
    slug: str = typer.Option(..., help="Case slug (run `marshal prepare` first)"),
) -> None:
    """Mark duplicate copies and production text sidecars without processing anything."""
    from .ingest import apply_dedupe

    settings = get_settings()
    db = Database(settings.database_path)
    case = db.get_case_by_slug(slug)
    if not case:
        raise typer.Exit(f"Case not found: {slug}")
    plan, _ = apply_dedupe(db, settings, case.id, Path(case.files_root).resolve(), log=console.print)
    console.print(
        f"{len(plan.process)} unique file(s); {len(plan.duplicates)} duplicate(s) and "
        f"{len(plan.text_sidecars)} text sidecar(s) marked"
    )


@app.command("link-duplicates")
def link_duplicates_cmd(
    pairs_file: Path = typer.Argument(..., exists=True, dir_okay=False, help="TSV: <path>\\t<same-as path>, case-relative"),
    slug: str = typer.Option(..., help="Case slug"),
    note: str = typer.Option("", help="Why these are duplicates (kept with the links)"),
) -> None:
    """Record files that are the same recording/document as another file but not byte-identical
    (re-encoded, re-named). Ingest then processes only the target; links survive re-runs."""
    settings = get_settings()
    db = Database(settings.database_path)
    case = db.get_case_by_slug(slug)
    if not case:
        raise typer.Exit(f"Case not found: {slug}")
    pairs = []
    for line in pairs_file.read_text(encoding="utf-8").splitlines():
        if line.strip() and not line.startswith("#"):
            a, _, b = line.partition("\t")
            pairs.append((a.strip(), b.strip()))
    db.set_duplicate_links(case.id, pairs, note)
    console.print(f"recorded {len(pairs)} duplicate link(s); run `marshal dedupe --slug {slug}` or ingest to apply")


@app.command("ingest")
def ingest_cmd(
    files_root: Path = typer.Argument(..., exists=True, file_okay=False, dir_okay=True),
    slug: str = typer.Option(..., help="Case slug, e.g. my-case"),
    name: Optional[str] = typer.Option(None, help="Display name"),
    limit: Optional[int] = typer.Option(None, help="Max files to ingest (smoke test)"),
    workers: Optional[int] = typer.Option(
        None,
        "--workers",
        "-j",
        help="Parallel file workers (default: MARSHAL_INGEST_WORKERS or 4; 1=serial)",
    ),
) -> None:
    """Prepare (unzip+manifest) then Docling → chunks → embeddings → SQLite."""
    _load_api_keys()
    settings = get_settings()
    db = Database(settings.database_path)
    embedder = _embedder(settings)
    display = name or slug.replace("-", " ").title()
    n_workers = workers if workers is not None else settings.ingest_workers
    console.print(f"DB: {settings.database_path}")
    console.print(f"Embed: {embedder.backend} / {embedder.model_id}")
    console.print(f"Ingest workers: {n_workers}")
    console.print(
        f"AI OCR escalate: {settings.ocr_escalate} "
        f"(provider={settings.ocr_escalate_provider})"
    )
    console.print(
        f"Transcription: provider={settings.asr_provider} model={settings.asr_model} "
        f"hq={settings.asr_hq} (local escalate={settings.asr_escalate})"
    )
    console.print(
        f"ZIP expand: {settings.expand_zips} "
        f"(depth={settings.expand_zip_max_depth})"
    )
    console.print(
        f"Visual analyze: {settings.visual_analyze} "
        f"(images={settings.visual_analyze_images}, "
        f"video every {settings.visual_frame_interval_sec:g}s, "
        f"max_frames={settings.visual_max_frames})"
    )
    console.print(
        f"Entity/tag extract: {settings.entity_extract} "
        f"(provider={settings.entity_extract_provider}, "
        f"segment={settings.entity_extract_segment_chars}, "
        f"max_chars={settings.entity_extract_max_chars or 'all'})"
    )
    stats = ingest_case(
        db,
        settings,
        embedder,
        slug=slug,
        display_name=display,
        files_root=files_root,
        limit=limit,
        workers=n_workers,
    )
    console.print(stats)


@app.command("reprocess")
def reprocess_cmd(
    slug: str = typer.Option(..., help="Case slug"),
    file: Optional[str] = typer.Option(None, "--file", help="Only files whose path contains this"),
    engine: str = typer.Option(
        "ai", help="ai: AI-OCR stored pages by grade, worst first. "
        "tesseract: (re)extract and grade pages locally, free."
    ),
    grades: str = typer.Option("poor", help="ai: page grades to redo, comma list (poor,fair)"),
    budget: float = typer.Option(10.0, help="ai: spend cap in USD"),
    redo: bool = typer.Option(False, help="tesseract: re-extract pages already stored"),
    retriage: bool = typer.Option(
        False, help="tesseract: re-run page triage; re-extract only text-layer pages that now need OCR"
    ),
    dry_run: bool = typer.Option(False, "--dry-run", help="Show pages and cost; change nothing"),
) -> None:
    """Redo extraction for stored PDF pages."""
    from . import pdf_pages
    from .reprocess import (
        extract_file_pages,
        pdf_page_count,
        retriage_file_pages,
        plan_escalation,
        rebuild_file,
        run_escalation,
        vision_usd_per_page,
    )

    _load_api_keys()
    settings = get_settings()
    db = Database(settings.database_path)
    case = db.get_case_by_slug(slug)
    if not case:
        raise typer.Exit(f"no case {slug!r}")
    root = Path(case.files_root)
    sql = "SELECT * FROM files WHERE case_id=? AND status='ready' AND lower(rel_path) LIKE '%.pdf'"
    args: list = [case.id]
    if file:
        sql += " AND rel_path LIKE ?"
        args.append(f"%{file}%")
    rows = db.conn.execute(sql, args).fetchall()

    if engine == "tesseract":
        if not pdf_pages.available():
            raise typer.Exit("needs pdftotext, pdfimages, pdftoppm and tesseract")
        if retriage:
            if dry_run:
                raise typer.Exit("--retriage has no dry run; it only redoes pages whose triage changed")
            embedder = _embedder(settings)
            total = 0
            for r in rows:
                pages = retriage_file_pages(db, settings, r, root / r["rel_path"], log=console.print)
                if pages:
                    total += len(pages)
                    rebuild_file(db, embedder, db.conn.execute("SELECT * FROM files WHERE id=?", (r["id"],)).fetchone(),
                                 log=console.print)
            console.print(f"re-triaged {len(rows)} PDF(s): {total} page(s) re-extracted")
            return
        todo = []
        for r in rows:
            n = pdf_page_count(root / r["rel_path"]) or 0
            have = len(db.get_pages(int(r["id"]), r["sha256"]))
            if redo or have < n:
                todo.append((r, n, have))
        console.print(
            f"{len(todo)} of {len(rows)} PDF(s) to extract locally "
            f"({sum(n - (0 if redo else h) for _, n, h in todo)} pages; no API cost)"
        )
        if dry_run:
            return
        embedder = _embedder(settings)
        for r, _, _ in todo:
            extract_file_pages(db, settings, r, root / r["rel_path"], redo=redo, log=console.print)
            rebuild_file(db, embedder, db.conn.execute("SELECT * FROM files WHERE id=?", (r["id"],)).fetchone(),
                         log=console.print)
        return

    if engine != "ai":
        raise typer.Exit("engine must be ai or tesseract")
    wanted = [g.strip() for g in grades.split(",") if g.strip()]
    no_pages = [r for r in rows if not db.get_pages(int(r["id"]), r["sha256"])]
    if no_pages:
        console.print(
            f"[yellow]{len(no_pages)} PDF(s) have no page grades yet[/yellow] (ingested before page "
            f"extraction); grade them first, free: marshal reprocess --slug {slug} --engine tesseract"
            + (f" --file {file!r}" if file else "")
        )
    cands = db.page_candidates(case.id, wanted, path_like=file, exclude_extractor_prefix="ai:")
    plan = plan_escalation(cands, budget_usd=budget, usd_per_page=vision_usd_per_page(settings))
    by_file: dict[str, int] = {}
    for p in plan.pages:
        by_file[p["rel_path"]] = by_file.get(p["rel_path"], 0) + 1
    console.print(f"AI OCR {plan.summary()} at ~${plan.usd_per_page:.3f}/page (grades {','.join(wanted)})")
    for rel, n in sorted(by_file.items(), key=lambda kv: -kv[1])[:20]:
        console.print(f"  {n:5d}  {rel}")
    if dry_run or not plan.pages:
        return
    res = run_escalation(db, settings, _embedder(settings), plan, root=root, log=console.print)
    console.print(res)


@app.command("eval-ocr")
def eval_ocr_cmd(
    corpus: Optional[Path] = typer.Option(
        None, help="Corpus folder (PDFs + truth.json); default: generate a synthetic one"
    ),
    pages: int = typer.Option(12, help="Pages per class when generating"),
    seed: int = typer.Option(7, help="Random seed when generating"),
    out: Optional[Path] = typer.Option(None, help="Write the full report as JSON here"),
) -> None:
    """Measure triage and OCR accuracy per page class."""
    import json
    import tempfile

    from .ocr_eval import evaluate, format_report, make_corpus

    settings = get_settings()
    with tempfile.TemporaryDirectory(prefix="marshal-ocr-eval-") as td:
        folder = corpus or make_corpus(Path(td), pages_per_class=pages, seed=seed)
        report = evaluate(folder, settings)
    console.print(format_report(report))
    if out:
        out.write_text(json.dumps(report, indent=2), encoding="utf-8")
        console.print(f"wrote {out}")


@app.command("serve")
def serve_cmd(
    host: Optional[str] = None,
    port: Optional[int] = None,
) -> None:
    """Run HTTP API + file browser + MCP (streamable HTTP at /mcp)."""
    from contextlib import asynccontextmanager

    from fastapi import FastAPI

    _load_api_keys()
    settings = get_settings()
    if host:
        settings.host = host
    if port:
        settings.port = port
    db = Database(settings.database_path)
    embedder = _embedder(settings)

    mcp = build_mcp_server(settings, db, embedder)
    mcp_http = None
    try:
        from urllib.parse import urlparse

        from mcp.server.transport_security import TransportSecuritySettings

        # Allow Host from PUBLIC_BASE (VPN/tunnel/LAN); DNS-rebinding guard blocks unknown hosts
        parsed = urlparse(settings.public_base)
        pub_host = parsed.hostname or "127.0.0.1"
        pub_port = parsed.port or settings.port
        hosts = [
            "127.0.0.1",
            "localhost",
            f"127.0.0.1:{settings.port}",
            f"localhost:{settings.port}",
            pub_host,
            f"{pub_host}:{pub_port}",
        ]
        origins = [
            "*",
            settings.public_base.rstrip("/"),
            f"http://127.0.0.1:{settings.port}",
            f"http://localhost:{settings.port}",
        ]
        for extra in (h.strip() for h in settings.allowed_hosts.split(",")):
            if not extra:
                continue
            name = urlparse(extra).hostname if "://" in extra else extra.split("/")[0]
            if not name:
                continue
            hosts += [name, f"{name}:{settings.port}", f"{name}:443"]
            origins += [f"https://{name}", f"http://{name}:{settings.port}"]
        if settings.allowed_hosts.strip():
            console.print(f"MCP also accepts host(s): {settings.allowed_hosts}")
        transport_security = TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=hosts,
            allowed_origins=origins,
        )
        # Creates session_manager; route path is /mcp on this sub-app
        mcp_http = mcp.streamable_http_app(transport_security=transport_security)
    except Exception as e:
        console.print(f"[yellow]MCP app build failed:[/yellow] {e}")

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if mcp_http is not None:
            async with mcp.session_manager.run():
                yield
        else:
            yield

    api = create_app(settings, db, embedder, lifespan=lifespan)
    if mcp_http is not None:
        # Mount at "/" so MCP's own "/mcp" route is served at /mcp (not /mcp/mcp)
        api.mount("/", mcp_http)
        console.print("MCP mounted at /mcp (session lifespan active)")
    else:
        console.print("REST search still available at /api/search")

    from .auth import CloudflareAccessVerifier, TokenAuthMiddleware, ensure_auth_token, token_path

    token = ensure_auth_token(settings)
    app_to_serve: object = api
    if token:
        cf_access = None
        if settings.cf_access_team_domain.strip() and settings.cf_access_aud.strip():
            cf_access = CloudflareAccessVerifier(
                settings.cf_access_team_domain,
                settings.cf_access_aud,
                allowed_emails={e for e in settings.cf_access_emails.split(",") if e.strip()},
            )
            console.print(
                f"Cloudflare Access sign-in accepted ({settings.cf_access_team_domain}); "
                "other requests need the token"
            )
        app_to_serve = TokenAuthMiddleware(api, token, cf_access=cf_access)
        src = "MARSHAL_AUTH_TOKEN" if env("AUTH_TOKEN") else token_path(settings)
        console.print(f"Access token required (from {src}); run `marshal token` to see it")
    else:
        console.print(
            "[bold red]Auth is OFF (MARSHAL_AUTH_DISABLED=true): anyone who can reach "
            "this port can read every case file.[/bold red]"
        )

    console.print(f"Listening on http://{settings.host}:{settings.port}")
    console.print(f"Public base: {settings.public_base}")
    uvicorn.run(app_to_serve, host=settings.host, port=settings.port, log_level="info")


@app.command("token")
def token_cmd(
    rotate: bool = typer.Option(False, "--rotate", help="Make a new token (signs out every browser and MCP client)"),
) -> None:
    """Show the access token, the browser sign-in page and the MCP client header."""
    from .auth import ensure_auth_token, token_path

    settings = get_settings()
    if settings.auth_disabled:
        raise typer.Exit("Auth is disabled (MARSHAL_AUTH_DISABLED=true)")
    if rotate:
        if env("AUTH_TOKEN"):
            raise typer.Exit("Token comes from MARSHAL_AUTH_TOKEN; change that env var instead")
        token_path(settings).unlink(missing_ok=True)
        settings.auth_token = None
    tok = ensure_auth_token(settings)
    base = settings.public_base.rstrip("/")
    console.print(f"Token:        {tok}")
    console.print(f"Sign in:      {base}/login (paste the token)")
    console.print(f"MCP header:   Authorization: Bearer {tok}")
    if rotate:
        console.print("[yellow]Restart `marshal serve` to use the new token.[/yellow]")


@app.command("retranscribe")
def retranscribe_cmd(
    slug: Optional[str] = typer.Option(None, help="Case slug (default: active case)"),
    path_contains: Optional[str] = typer.Option(
        None, "--path-contains", help="Only files whose path/name contain this string"
    ),
    bodycam: bool = typer.Option(True, help="Include bodycam/dashcam (default)"),
    limit: Optional[int] = typer.Option(None, help="Max files (smoke test)"),
    no_hq: bool = typer.Option(False, "--no-hq", help="Use single-pass asr_model instead of HQ stack"),
    artifacts: Optional[Path] = typer.Option(
        None, help="Write HQ accepted/rejected JSON under this directory"
    ),
) -> None:
    """Re-run OpenAI ASR on ready media (preserves visual frame captions)."""
    _load_api_keys()
    from .retranscribe import retranscribe_case_media

    settings = get_settings()
    if no_hq:
        settings.asr_hq = False
    else:
        settings.asr_hq = True
    db = Database(settings.database_path)
    embedder = _embedder(settings)
    case = db.get_case_by_slug(slug) if slug else db.get_active_case()
    if not case:
        raise typer.Exit("No case found")
    kinds = {"bodycam", "dashcam"} if bodycam else {"bodycam", "dashcam", "video", "audio"}
    console.print(
        f"Retranscribe {case.slug}: hq={settings.asr_hq} "
        f"path_contains={path_contains!r} limit={limit}"
    )
    stats = retranscribe_case_media(
        db,
        settings,
        embedder,
        case,
        path_contains=path_contains,
        kinds=kinds,
        limit=limit,
        artifact_root=artifacts,
        log=lambda m: console.print(m),
    )
    console.print(stats)


@app.command("search")
def search_cmd(
    query: str,
    mode: str = typer.Option("hybrid"),
    top_k: int = typer.Option(8),
) -> None:
    """CLI search against the active case."""
    _load_api_keys()
    from .search import search_case

    settings = get_settings()
    db = Database(settings.database_path)
    embedder = _embedder(settings)
    case = db.get_active_case()
    if not case:
        raise typer.Exit("No active case")
    hits = search_case(db, settings, embedder, case, query, mode=mode, top_k=top_k)  # type: ignore
    for h in hits:
        console.print(
            f"[bold]{h.get('bates') or h.get('name')}[/bold]  {h.get('rel_path')}\n"
            f"  {h.get('snippet', '')[:200]}\n  {h.get('open_url')}\n"
        )


@app.command("knobs")
def knobs_cmd(
    json_out: bool = typer.Option(False, "--json", help="Machine-readable dump"),
) -> None:
    """Show cost/quality knobs (sources, profile, effective Settings values)."""
    from .knobs import knobs_summary, packaged_knobs_path, user_knobs_path

    settings = get_settings()
    summary = knobs_summary()
    effective = {
        "asr_provider": settings.asr_provider,
        "asr_model": settings.asr_model,
        "asr_hq": settings.asr_hq,
        "ocr_escalate": settings.ocr_escalate,
        "ocr_escalate_provider": settings.ocr_escalate_provider,
        "ocr_escalate_max_pages": settings.ocr_escalate_max_pages,
        "ocr_escalate_min_score": settings.ocr_escalate_min_score,
        "visual_analyze": settings.visual_analyze,
        "visual_frame_interval_sec": settings.visual_frame_interval_sec,
        "visual_max_frames": settings.visual_max_frames,
        "entity_extract": settings.entity_extract,
        "entity_extract_provider": settings.entity_extract_provider,
        "embed_backend": settings.embed_backend,
        "embed_model": settings.embed_model,
        "ingest_workers": settings.ingest_workers,
    }
    payload = {
        **summary,
        "effective": effective,
        "hint": (
            f"Edit {user_knobs_path() or (settings.data_dir / 'knobs.toml')} "
            f"(copy from {packaged_knobs_path()}) or set MARSHAL_* env vars. "
            "Then run: marshal estimate /path/to/case"
        ),
    }
    if json_out:
        import json

        console.print_json(json.dumps(payload, default=str))
        return
    console.print(f"Profile: {summary.get('active_profile')}")
    console.print(f"Sources: {summary.get('sources')}")
    console.print("Effective cost/quality settings:")
    for k, v in effective.items():
        console.print(f"  {k} = {v!r}")
    console.print(f"\n{payload['hint']}")


@app.command("estimate")
def estimate_cmd(
    files_root: Optional[Path] = typer.Argument(
        None, exists=True, file_okay=False, dir_okay=True, help="Case folder to scan"
    ),
    slug: Optional[str] = typer.Option(None, help="Use ingested case from DB instead of walking disk"),
    mode: str = typer.Option(
        "ingest",
        help="ingest = full case (docs/images/A/V: ASR+OCR+visual+entities+embed); retranscribe = ASR-only",
    ),
    path_contains: Optional[str] = typer.Option(
        None, "--path-contains", help="Only paths/names containing this string"
    ),
    media_only: bool = typer.Option(False, help="Only audio/video files"),
    limit: Optional[int] = typer.Option(None, help="Max files (smoke)"),
    no_probe: bool = typer.Option(
        False, "--no-probe", help="Skip ffprobe (durations=0 unless from DB)"
    ),
    json_out: bool = typer.Option(False, "--json", help="JSON instead of table"),
) -> None:
    """Estimate OpenAI / Voyage / vision API spend before ingest or retranscribe."""
    _load_api_keys()
    from .estimate import (
        collect_tallies,
        collect_tallies_from_db,
        estimate_costs,
        format_estimate,
    )

    settings = get_settings()
    mode_norm = mode.strip().lower()
    if mode_norm not in ("ingest", "retranscribe"):
        raise typer.Exit("mode must be ingest or retranscribe")

    if slug:
        db = Database(settings.database_path)
        case = db.get_case_by_slug(slug) or (
            db.get_active_case() if slug == "active" else None
        )
        if not case:
            raise typer.Exit(f"Case not found: {slug}")
        tallies = collect_tallies_from_db(
            db,
            case,
            path_contains=path_contains,
            media_only=media_only or mode_norm == "retranscribe",
            limit=limit,
        )
        root_label = f"db:{case.slug}"
    else:
        if files_root is None:
            raise typer.Exit("Pass a case folder or --slug")
        tallies = collect_tallies(
            files_root,
            settings,
            path_contains=path_contains,
            media_only=media_only or mode_norm == "retranscribe",
            limit=limit,
            probe_duration=not no_probe,
            log=lambda m: console.print(m),
        )
        root_label = str(files_root)

    est = estimate_costs(tallies, settings, mode=mode_norm, root_label=root_label)
    if json_out:
        import json

        console.print_json(json.dumps(est.to_dict(), default=str))
    else:
        console.print(format_estimate(est))


def main() -> None:
    app()


if __name__ == "__main__":
    main()
