from __future__ import annotations

from pathlib import Path
from typing import Any

from .config import Settings
from .db import Case, Database
from .search import file_urls


HIDDEN_STATUSES = frozenset({"duplicate", "text_sidecar"})


def list_dir(
    db: Database,
    settings: Settings,
    case: Case,
    path: str = "",
    show_duplicates: bool = False,
) -> dict[str, Any]:
    """List one folder. Unless show_duplicates, hide duplicate copies / text sidecars and
    folders that hold nothing but those (e.g. a whole re-sent production)."""
    # Resolved, like ingest: rel paths in the DB are relative to the real folder,
    # and children of a resolved target only compare cleanly to a resolved root.
    root = Path(case.files_root).resolve()
    rel = path.strip("/")
    target = (root / rel).resolve() if rel else root
    if not target.is_relative_to(root):
        raise PermissionError("path escapes root")
    if not target.exists():
        raise FileNotFoundError(rel or ".")

    prefix = f"{rel}/" if rel else ""
    file_status: dict[str, str] = {}
    folder_counts: dict[str, list[int]] = {}  # child folder -> [visible files, hidden files]
    for row_rel, status in db.manifest_statuses_under(case.id, prefix):
        rest = row_rel[len(prefix):]
        child, sep, _ = rest.partition("/")
        if sep:
            counts = folder_counts.setdefault(child, [0, 0])
            counts[1 if status in HIDDEN_STATUSES else 0] += 1
        else:
            file_status[child] = status
    hidden_files = hidden_folders = 0

    entries: list[dict[str, Any]] = []
    if target.is_dir():
        for child in sorted(target.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower())):
            if child.name.startswith("."):
                continue
            child_rel = str(child.relative_to(root)).replace("\\", "/")
            if not show_duplicates:
                if child.is_dir():
                    counts = folder_counts.get(child.name)
                    if counts and counts[1] and not counts[0]:
                        hidden_folders += 1
                        continue
                elif file_status.get(child.name) in HIDDEN_STATUSES:
                    hidden_files += 1
                    continue
            if child.is_dir():
                entries.append(
                    {
                        "name": child.name,
                        "path": child_rel,
                        "type": "dir",
                        "size": 0,
                        "bates": None,
                    }
                )
            else:
                row = db.get_file(case.id, child_rel)
                urls = file_urls(settings, case, child_rel)
                entries.append(
                    {
                        "name": child.name,
                        "path": child_rel,
                        "type": "file",
                        "size": child.stat().st_size,
                        "bates": (row["bates"] if row else None),
                        "status": (row["status"] if row else "not_ingested"),
                        **urls,
                    }
                )

    breadcrumbs = []
    if rel:
        acc: list[str] = []
        for part in Path(rel).parts:
            acc.append(part)
            breadcrumbs.append({"name": part, "path": "/".join(acc)})

    return {
        "case_id": case.id,
        "slug": case.slug,
        "case_name": case.display_name,
        "root": str(root),
        "path": rel,
        "breadcrumbs": breadcrumbs,
        "entries": entries,
        "count": len(entries),
        "hidden_duplicates": hidden_files,
        "hidden_duplicate_folders": hidden_folders,
    }
