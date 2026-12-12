"""Decide which files ingest actually processes.

Productions routinely contain the same file several times (a production re-sent
inside a later one, a folder copied with a "__" prefix, attachments repeated
across emails), and load-file productions ship a TEXT/*.txt beside every page
image. Processing every copy multiplies OCR / transcription cost and returns
the same hit several times in search.

``plan_ingest`` groups files by content hash (from the production manifest) and
picks one path per group to process; the others become ``duplicate`` of it. A
``.txt`` in a TEXT/OCR folder whose name matches an image or document elsewhere
in the case becomes a ``text_sidecar`` of that file instead of a separate document.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import PurePosixPath

# Folder names load-file productions use for their per-page text.
SIDECAR_TEXT_DIRS = frozenset({"text", "texts", "ocr", "txt", "fulltext", "extracted text"})
TEXT_SUFFIXES = frozenset({".txt"})


@dataclass
class IngestPlan:
    process: list[str] = field(default_factory=list)          # rel paths to ingest
    duplicates: dict[str, str] = field(default_factory=dict)  # rel -> processed copy
    text_sidecars: dict[str, str] = field(default_factory=dict)  # rel -> document it describes


def _canonical_key(rel: str) -> tuple:
    """Prefer paths that look like originals: no "_"-prefixed copy folders, then shallow, then short."""
    parts = PurePosixPath(rel).parts
    copyish = sum(1 for p in parts[:-1] if p.startswith("_"))
    return (copyish, len(parts), len(rel), rel.lower())


def _is_sidecar_folder(rel: str) -> bool:
    return any(p.strip().lower() in SIDECAR_TEXT_DIRS for p in PurePosixPath(rel).parts[:-1])


def plan_ingest(
    rel_paths: list[str],
    sha_by_rel: dict[str, str],
    links: dict[str, str] | None = None,
) -> IngestPlan:
    """rel_paths: candidate files (already filtered by extension). sha_by_rel: manifest hashes.
    links: user-recorded "rel_path is the same as target" for copies that aren't byte-identical."""
    plan = IngestPlan()

    # 1. Exact duplicates: one canonical path per content hash.
    groups: dict[str, list[str]] = {}
    unhashed: list[str] = []
    for rel in rel_paths:
        sha = sha_by_rel.get(rel)
        if sha:
            groups.setdefault(sha, []).append(rel)
        else:
            unhashed.append(rel)
    canonical: list[str] = list(unhashed)
    for members in groups.values():
        keep = min(members, key=_canonical_key)
        canonical.append(keep)
        for rel in members:
            if rel != keep:
                plan.duplicates[rel] = keep

    # 1b. User links (re-encoded / re-named copies): follow to the target's processed copy.
    if links:
        keep_of = {rel: plan.duplicates.get(rel, rel) for rel in rel_paths}
        present = set(canonical)
        for rel, target in links.items():
            target = keep_of.get(target)
            if rel in present and target and target != rel and target in present:
                present.discard(rel)
                plan.duplicates[rel] = target
                for other, kept in list(plan.duplicates.items()):
                    if kept == rel:
                        plan.duplicates[other] = target
        canonical = [r for r in canonical if r in present]

    # 2. Production text sidecars: TEXT/<stem>.txt next to an image/document <stem>.*
    by_stem: dict[str, str] = {}
    for rel in sorted(canonical, key=_canonical_key):
        p = PurePosixPath(rel)
        if p.suffix.lower() not in TEXT_SUFFIXES:
            by_stem.setdefault(p.stem.lower(), rel)
    for rel in canonical:
        p = PurePosixPath(rel)
        if p.suffix.lower() in TEXT_SUFFIXES and _is_sidecar_folder(rel):
            target = by_stem.get(p.stem.lower())
            if target:
                plan.text_sidecars[rel] = target
                continue
        plan.process.append(rel)

    plan.process.sort(key=str.lower)
    return plan
