from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Tuple, Type

from pydantic import Field
from pydantic.fields import FieldInfo
from pydantic_settings import (
    EnvSettingsSource,
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
)


class _KnobsTomlSource(PydanticBaseSettingsSource):
    """Apply packaged/user knobs.toml below env / dotenv."""

    def get_field_value(
        self, field: FieldInfo, field_name: str
    ) -> Tuple[Any, str, bool]:
        return None, field_name, False

    def __call__(self) -> dict[str, Any]:
        from .knobs import load_settings_overrides

        return load_settings_overrides()


# The project was called MarshalOSS; its old names still work as fallbacks so existing
# installs keep running: MARSHALOSS_* settings, ~/.marshaloss and <case>/.marshaloss.
ENV_PREFIX = "MARSHAL_"
LEGACY_ENV_PREFIX = "MARSHALOSS_"
CASE_STATE_DIR = ".marshal"
LEGACY_CASE_STATE_DIR = ".marshaloss"
STATE_DIR_NAMES = frozenset({CASE_STATE_DIR, LEGACY_CASE_STATE_DIR})


def env(name: str, default: str | None = None) -> str | None:
    """MARSHAL_<name>, falling back to the old MARSHALOSS_<name>."""
    return os.environ.get(ENV_PREFIX + name) or os.environ.get(LEGACY_ENV_PREFIX + name) or default


def _xdg_data_home() -> Path:
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")


def default_data_dir() -> Path:
    """~/.local/share/marshal, or the old ~/.marshaloss if that's all that exists."""
    new = _xdg_data_home() / "marshal"
    old = Path.home() / ".marshaloss"
    return old if old.is_dir() and not new.exists() else new


def case_state_dir(files_root: str | Path) -> Path:
    """Marshal's working folder inside a case: <root>/.marshal (or an existing .marshaloss)."""
    root = Path(files_root)
    new, old = root / CASE_STATE_DIR, root / LEGACY_CASE_STATE_DIR
    return old if old.is_dir() and not new.exists() else new


class Settings(BaseSettings):
    """
    Runtime settings for Marshal.

    Cost/quality knobs are documented in ``marshal_app/knobs.toml``.
    Copy that file to ``<data_dir>/knobs.toml`` to tweak; ``MARSHAL_*``
    env vars still override. Run ``marshal knobs`` / ``marshal estimate``.
    """

    model_config = SettingsConfigDict(
        env_prefix=ENV_PREFIX,
        env_file=".env",
        extra="ignore",
    )

    data_dir: Path = Field(default_factory=default_data_dir)
    db_path: Path | None = None
    # Loopback by default. To reach Marshal from another machine set HOST=0.0.0.0
    # (or a Tailscale IP) — every request still needs the access token below.
    host: str = "127.0.0.1"
    port: int = 7340
    # Access token for the web UI, REST, file links and MCP. Unset = generated once and
    # saved to <data_dir>/auth_token (see `marshal token`). AUTH_DISABLED=true turns auth off.
    auth_token: str | None = None
    auth_disabled: bool = False
    # Behind Cloudflare Access: accept its signed pass (Cf-Access-Jwt-Assertion) instead of
    # Marshal's token, so browsers sign in once (Cloudflare). Team domain like
    # "yourteam.cloudflareaccess.com"; AUD = the Access application's audience tag.
    # Optional email allowlist (comma-separated). Requests without a valid pass still need
    # the token, e.g. Claude's MCP connector.
    cf_access_team_domain: str = ""
    cf_access_aud: str = ""
    cf_access_emails: str = ""
    # Base URL clients use for open/download links (localhost, Tailscale, tunnel, …)
    public_base: str = "http://127.0.0.1:7340"
    # Extra hostnames the MCP endpoint accepts in the Host header, comma-separated
    # (e.g. a Cloudflare Tunnel name plus a Tailscale address). PUBLIC_BASE's host and
    # localhost are always accepted; anything else is refused (DNS-rebinding guard).
    allowed_hosts: str = ""

    embed_backend: str = "voyage"  # voyage | hash
    embed_model: str = "voyage-law-2"
    voyage_api_key: str | None = None

    # AI OCR escalation when Docling confidence / text quality is poor
    ocr_escalate: bool = True
    ocr_escalate_provider: str = "auto"  # auto | openai | anthropic
    ocr_escalate_openai_model: str = "gpt-4o-mini"
    ocr_escalate_anthropic_model: str = "claude-haiku-4-5-20251001"
    openai_api_key: str | None = None
    anthropic_api_key: str | None = None
    ocr_escalate_max_pages: int = 25
    ocr_escalate_min_score: float = 0.72  # escalate when quality.score below this AND reasons
    # When Docling marks specific bad pages, only those are sent (else whole doc up to max_pages)
    # --- Page-level PDF extraction (docs/INGEST_PAGES_DESIGN.md) ---
    # Every PDF page: its own text layer when real, Tesseract when scanned.
    # Short, mostly born-digital PDFs (<= this many pages) also get Docling's layout
    # pass for tables/headings (0 = never use Docling for PDFs).
    ocr_layout_max_pages: int = 60
    ocr_page_workers: int = 0          # Tesseract processes at once (0 = cores - 2)
    ocr_dpi: int = 300
    # Triage thresholds and grade cut-offs; defaults from `marshal eval-ocr`.
    ocr_rich_text_letters: int = 1200  # keep a scanned page's text layer above this
    ocr_thin_text_letters: int = 80    # below this a page has no usable text layer
    ocr_scan_image_pixels: int = 1_000_000
    ocr_grade_excellent: float = 0.90
    ocr_grade_good: float = 0.80
    ocr_grade_fair: float = 0.70
    # AI OCR of paged PDFs: worst pages first, case-wide, within this budget per
    # ingest run. Grades eligible (comma list). `marshal reprocess` for more.
    ocr_escalate_budget_usd: float = 10.0
    ocr_escalate_grades: str = "poor"

    # Audio/video transcription. "openai": every A/V file goes to asr_model (speaker labels +
    # line times); local Docling Whisper is the fallback with no key or on API error.
    # "local": Docling Whisper first; asr_escalate re-runs poor transcripts on asr_model.
    asr_provider: str = "openai"  # openai | local
    asr_model: str = "gpt-4o-transcribe-diarize"
    # Legacy HQ stack: diarize → gpt-4o-transcribe+logprobs → whisper verify (recommended for BWC)
    asr_hq: bool = True
    asr_language: str = "en"
    asr_escalate: bool = True
    asr_escalate_min_score: float = 0.72
    asr_max_windows: int = 60  # 10-minute upload windows → 10 h per file
    # Used only by models that accept a prompt (not the diarize model)
    asr_escalate_prompt: str = (
        "Body-worn camera, surveillance, or emergency radio audio. "
        "Prefer verbatim speech; do not invent dialogue over silence or noise. "
        "Keep names and radio codes when clear."
    )
    # Prompt for HQ second-pass (gpt-4o-transcribe). Override per matter via env.
    asr_hq_prompt: str = (
        "Body-worn camera and emergency radio audio from a police incident. "
        "Speakers may include officers, civilians, witnesses, and dispatch. "
        "Prefer verbatim speech; do not invent dialogue over silence or noise. "
        "Keep names, badge numbers, and radio codes when clear."
    )

    # Late-pass visual index: AI captions for stills + sampled video frames
    visual_analyze: bool = True
    visual_analyze_images: bool = True
    visual_analyze_video: bool = True
    visual_frame_interval_sec: float = 5.0
    visual_max_frames: int = 48  # longer videos: interval widens to span the whole video; 0 = no cap
    visual_skip_if_ocr_chars: int = 400  # skip stills that already OCR'd well

    # File-level AI entities/tags (full extracted text; map+canonicalize if long)
    entity_extract: bool = True
    entity_extract_provider: str = "auto"  # auto | openai | anthropic
    entity_extract_openai_model: str = "gpt-4o-mini"
    entity_extract_anthropic_model: str = "claude-haiku-4-5-20251001"
    # 0 = use all extracted text; >0 = hard ceiling (rare safety valve)
    entity_extract_max_chars: int = 0
    # Chars per map call when file exceeds one window
    entity_extract_segment_chars: int = 14000
    # Map calls in flight at once for one long file (per ingest worker)
    entity_map_concurrency: int = 4

    # Generic Bates / production id from path (override per matter if needed)
    bates_pattern: str = (
        r"(?i)(?:Bates[_\s-]*(\d{3,7}(?:\s*[-–]\s*\d{3,7})?)"
        r"|\b([A-Z]{2,8}[_-]?\d{4,7}(?:\s*[-–]\s*\d{3,7})?)\b)"
    )

    # Parallel file ingest (Docling/ffmpeg/API are I/O-bound). 1 = serial.
    # Tune to hardware / API rate limits (e.g. 2 on a laptop, 8 on a workstation).
    ingest_workers: int = 4
    # At most this many Docling conversions at once (each holds its models in memory),
    # and none starts while free memory is under ingest_min_free_mb.
    ingest_docling_slots: int = 2
    ingest_min_free_mb: int = 4096

    # Expand production .zip before ingest (stdlib zipfile → <name>__unzipped/)
    expand_zips: bool = True
    expand_zip_max_depth: int = 2

    # Docling-native + ffmpeg-bridge A/V (see media_ffmpeg.AUDIO_VIDEO_EXTS)
    ingest_extensions: str = (
        ".pdf,.docx,.doc,.pptx,.ppt,.xlsx,.xls,.csv,.txt,.md,"
        ".html,.htm,.xml,.kml,.st3,.eml,.msg,.png,.jpg,.jpeg,.tif,.tiff,.bmp,.webp,"
        ".mp3,.wav,.m4a,.aac,.ogg,.flac,.mp4,.mov,.avi,.mkv,.webm,"
        ".wma,.wmv,.flv,.asf,.ts,.m4v,.mpeg,.mpg,.3gp,.caf,.dav,.vob,.h264,.m2ts,.mts,.mxf"
    )

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: Type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> Tuple[PydanticBaseSettingsSource, ...]:
        # Highest → lowest: init kwargs, MARSHAL_* env, legacy MARSHALOSS_* env, dotenv,
        # knobs.toml, secrets
        return (
            init_settings,
            env_settings,
            EnvSettingsSource(settings_cls, env_prefix=LEGACY_ENV_PREFIX),
            dotenv_settings,
            _KnobsTomlSource(settings_cls),
            file_secret_settings,
        )

    @property
    def database_path(self) -> Path:
        if self.db_path:
            return self.db_path
        new, old = self.data_dir / "marshal.db", self.data_dir / "marshal_oss.db"
        return old if old.is_file() and not new.exists() else new

    @property
    def allowed_extensions(self) -> set[str]:
        return {e.strip().lower() for e in self.ingest_extensions.split(",") if e.strip()}


def get_settings() -> Settings:
    return Settings()
