"""Heuristic document categories for Document Explorer browse.

General-purpose buckets for criminal and civil discovery. Each file gets one
primary category from (in order) its media type, the bodycam/dashcam detection
done at ingest, its topic tags, and its file name and folder.

Scanned production pages (TIF/JPG page images in a load-file IMAGES folder, or
named like a Bates number) are documents, not photos, so they are categorized by
name and tags like any other document.
"""

from __future__ import annotations

import re
from pathlib import PurePosixPath
from typing import Any

# Stable ids used in URLs / API. Order = display order.
CATEGORY_DEFS: list[tuple[str, str]] = [
    ("police_reports", "Police Reports"),
    ("internal_affairs", "Internal Affairs"),
    ("policies", "Policies & Training"),
    ("court", "Court Filings"),
    ("statements", "Statements & Transcripts"),
    ("medical", "Medical Records"),
    ("correspondence", "Email & Letters"),
    ("criminal_history", "Criminal History"),
    ("forensic", "Forensic & Lab"),
    ("dui_traffic", "Traffic & DUI"),
    ("data", "Logs & Data"),
    ("bodycam", "Bodycam"),
    ("dashcam", "Dashcam"),
    ("video", "Other Video"),
    ("audio", "Audio, 911 & Radio"),
    ("photos", "Photos & Maps"),
    ("other", "Other"),
]

CATEGORY_LABELS = {cid: label for cid, label in CATEGORY_DEFS}

_VIDEO_EXTS = {".mp4", ".mov", ".avi", ".mkv", ".m4v", ".wmv", ".flv", ".asf", ".ts", ".mpeg", ".mpg",
               ".3gp", ".dav", ".vob", ".h264", ".m2ts", ".mts", ".mxf", ".webm"}
_AUDIO_EXTS = {".wav", ".mp3", ".m4a", ".aac", ".ogg", ".flac", ".wma", ".caf"}
_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".tif", ".tiff", ".bmp", ".heic", ".kml"}
_DATA_EXTS = {".csv", ".xlsx", ".xls", ".tsv", ".xml", ".st3", ".json"}
_EMAIL_EXTS = {".msg", ".eml"}

# "ABC 00001234", "ABC_0001234", "JC000123": typical Bates-numbered page images.
_BATES_NAME = re.compile(r"^[a-z][a-z0-9_\-]{1,24}[ _\-]?\d{4,9}$")
_PAGE_IMAGE_DIRS = {"images", "image", "imgs", "pages"}
# Headings that AI image/page descriptions start with; they say nothing about the document.
_DESCRIPTION_BOILERPLATE = (
    "forensic image analysis report", "forensic image description", "forensic image analysis",
    "document description for legal discovery", "document analysis report", "document type",
    "image type", "image analysis", "document description", "image description for case record",
    "forensic media analysis report", "forensic media analysis", "image description",
)

# Camera / phone file names (DSC00103, IMG_1234, PXL_2024…, GOPR0012): photos, not pages.
_CAMERA_NAME = re.compile(r"^(dsc[nf]?|img|pxl|dji|gopr|gp|mvimg|photo|p)[_\-]?\d")


def _norm_tags(tags: Any) -> set[str]:
    out: set[str] = set()
    for t in tags or []:
        if isinstance(t, str):
            label = t
        elif isinstance(t, dict):
            label = str(t.get("name") or t.get("label") or t.get("tag") or "")
        else:
            label = str(t)
        label = label.strip().lower().replace(" ", "_").replace("-", "_")
        if label:
            out.add(label)
    return out


def _is_page_image(rel_path: str, name: str) -> bool:
    p = PurePosixPath(rel_path or name)
    stem = PurePosixPath(name).stem.lower().strip()
    if _CAMERA_NAME.match(stem) or any("photo" in part.lower() for part in p.parts[:-1]):
        return False
    if p.suffix.lower() in {".tif", ".tiff"}:
        return True  # TIFs in productions are virtually always scanned pages
    if any(part.lower() in _PAGE_IMAGE_DIRS for part in p.parts[:-1]):
        return True
    return bool(_BATES_NAME.match(PurePosixPath(name).stem.lower().strip()))


def categorize_document(
    *,
    name: str,
    rel_path: str = "",
    mime: str | None = None,
    tags: Any = None,
    ext: str | None = None,
    media_kind: str | None = None,
    text: str | None = None,
) -> str:
    """Return a category id for a document (single primary category)."""
    name_l = (name or "").lower()
    path_l = (rel_path or "").lower()
    blob = f"{name_l} {path_l}"
    mime_l = (mime or "").lower()
    ext_l = (ext or PurePosixPath(name_l).suffix or "").lower()
    tagset = _norm_tags(tags)

    def has(*needles: str) -> bool:
        return any(n in tagset for n in needles)

    def says(*needles: str) -> bool:
        return any(n in blob for n in needles)

    def word(pattern: str) -> bool:
        return re.search(rf"(^|[^a-z0-9]){pattern}([^a-z0-9]|$)", blob) is not None

    # --- media first, by file type ---------------------------------------------------
    is_video = mime_l.startswith("video/") or ext_l in _VIDEO_EXTS
    is_audio = mime_l.startswith("audio/") or ext_l in _AUDIO_EXTS
    if is_video:
        if media_kind == "bodycam" or "bodycam" in tagset or says("axon_body", "body_3", "bodycam", "body worn", "body-worn") \
                or word("bwc") or re.search(r"\bbody[_\s-]?cam", blob):
            return "bodycam"
        if media_kind == "dashcam" or "dashcam" in tagset or says("axon_fleet", "dashcam", "dash cam", "in-car", "mvr"):
            return "dashcam"
        return "video"
    if is_audio or has("911_call", "emergency_call", "radio_transmission"):
        return "audio"
    is_image = mime_l.startswith("image/") or ext_l in _IMAGE_EXTS
    if is_image and not _is_page_image(rel_path, name):
        return "photos"
    if ext_l in _EMAIL_EXTS or has("email", "correspondence"):
        return "correspondence"

    found = _document_category(blob, tagset, name_l, ext_l)
    if found:
        return found
    # Nothing in the name, folder or tags: look at what the document says.
    if text:
        # Only the top of the first page (title, letterhead): body text mentions "order",
        # "statement", "complaint" and the like in every kind of document.
        head = text[:800].lower()
        for phrase in _DESCRIPTION_BOILERPLATE:
            head = head.replace(phrase, " ")
        found = _document_category(" " + head + " ", set(), "", "")
        if found and found not in ("data", "dui_traffic", "forensic"):
            return found
    return "other"


def _document_category(blob: str, tagset: set[str], name_l: str, ext_l: str) -> str | None:
    if ext_l in _DATA_EXTS:
        return "data"
    def has(*needles: str) -> bool:
        return any(n in tagset for n in needles)

    def says(*needles: str) -> bool:
        return any(n in blob for n in needles)

    def word(pattern: str) -> bool:
        return re.search(rf"(^|[^a-z0-9]){pattern}([^a-z0-9]|$)", blob) is not None

    if has("internal_affairs", "ia_investigation", "professional_standards") or says(
        "internal affairs", "opia", "iau ", "iau-", "iau_", "professional standards", "early warning",
        " ia file", " ia -", " ia_", "ia report", "citizen complaint",
    ) or word("ia") and says("investigation", "files"):
        return "internal_affairs"
    if has("criminal_history", "prior_convictions") or says("criminal history", "rap sheet") or word("cch"):
        return "criminal_history"
    if has("ballistics", "forensic", "toxicology", "lab_report") or says(
        "ballistic", "forensic", "lab report", "toxicology", "autopsy", "dna "
    ):
        return "forensic"
    if has("policy", "general_order", "training") or says(
        "general order", "directive", "standard operating", "sop ", "policy", "procedure", "training",
        "guidelines", "appendix", "appendice", "rules and regulations",
    ) or re.search(r"(^|[^a-z])go[-_ ]?\d", blob):
        return "policies"
    if has("court_filing", "court_order", "court_records", "complaint", "summons", "court_case") or says(
        "complaint", "motion", "order ", "opinion", "brief", "docket", "judgment", "indictment", "subpoena",
        "detention order", "bail", "judgment of conviction", "summons", "certification of service",
        "rfa", "rogs", "requests for admission", "response to", "resp to", "proposed order", "pleading",
        "notice of", "stipulation", "answer to", "interrogator", "request for production", "mtd", "letter order",
    ) or word("ecf") or word("jocs?") or word("orders?") or "case 2:" in blob or "document filed" in blob:
        return "court"
    if has("medical_records", "medical", "hospital_records", "ems") or says(
        "medical", "hospital", "ems ", "ambulance", "discharge summary", "patient", "psychiatric"
    ):
        return "medical"
    if has("deposition", "transcript", "statement", "interview") or says(
        "deposition", "transcript", "statement", "interview", " tr.", "tr. ", "affidavit",
    ):
        return "statements"
    if has("dui", "dwi", "driving_under_influence", "motor_vehicle_accident", "accident_report") or word("dui") \
            or word("dwi") or says("mv report", "motor vehicle", "accident report", "crash report", "impound", "alco"):
        return "dui_traffic"
    if has("arrest_report", "police_report", "incident_report", "investigation_report", "use_of_force") or says(
        "arrest report", "police report", "incident report", "investigation report", "supplementary",
        "use of force", "uof", "cad report", "operations report", "arrest card", "complaint-warrant",
    ) or word("cad") or re.search(r"\b(arrest|investigation)\b", name_l):
        return "police_reports"
    if ext_l in _DATA_EXTS or says("radio log", "call log", "cdr", "audit trail", "log report"):
        return "data"
    if has("correspondence") or says("letter", "correspondence", "memo"):
        return "correspondence"
    return None


def categorize_file_row(row: dict[str, Any]) -> str:
    meta = row.get("meta") if isinstance(row.get("meta"), dict) else {}
    tags = row.get("tags")
    if tags is None:
        tags = meta.get("tags")
    media = meta.get("media") if isinstance(meta.get("media"), dict) else {}
    return categorize_document(
        name=str(row.get("name") or ""),
        rel_path=str(row.get("rel_path") or row.get("path") or ""),
        mime=row.get("mime"),
        tags=tags,
        ext=row.get("ext"),
        media_kind=media.get("kind"),
        text=row.get("text_head"),
    )
