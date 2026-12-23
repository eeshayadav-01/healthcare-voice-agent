"""Runtime configuration from environment variables (see .env.example)."""

from __future__ import annotations

import math
import os
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

from anthropic import AnthropicError
from anthropic.lib.credentials import default_credentials
from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parents[2]
FAQ_PATH = PROJECT_ROOT / "data" / "clinic_faq.yaml"
SCENARIOS_PATH = PROJECT_ROOT / "data" / "scenarios.yaml"
REPORT_PATH = PROJECT_ROOT / "data" / "evaluation_report.json"


@dataclass(frozen=True)
class Settings:
    db_path: Path
    # Seed availability relative to this clinic-local date. None means "today",
    # which keeps live demos meaningful; tests and evals pin a fixed date.
    reference_date: date | None
    enable_admin: bool
    backend_url: str
    # LLM (see .env.example). llm_mode: auto = live if a key is set, else mock.
    llm_mode: str = "auto"
    model: str = "claude-opus-5-5"
    effort: str = "low"
    llm_timeout_s: float = 20.0
    llm_fallbacks: bool = True
    enable_fault_injection: bool = True
    # Mount the mock clinic backend at /clinic in the demo web app. It has no
    # authentication and trusts any patient_id, so it is off unless asked for.
    expose_backend: bool = False
    # Voice (server-side only). None: the demo is text only. Never part of the repr.
    deepgram_api_key: str | None = field(default=None, repr=False)
    # For a public host: data per visitor, call limits and the spending cap (web/visitors.py, web/budget.py).
    public: bool = False
    daily_cap_usd: float = 2.0
    spend_path: Path = PROJECT_ROOT / "var" / "spend.db"  # on a disk that survives restarts
    client_ip_header: str | None = None  # the header the host's proxy puts the caller's address in


def _daily_cap() -> float:
    cap = float(os.getenv("CLINIC_DAILY_CAP_USD", "2"))
    if not math.isfinite(cap) or cap < 0:
        raise ValueError("CLINIC_DAILY_CAP_USD must be 0 or more")
    return cap


def load_settings() -> Settings:
    load_dotenv()
    public = os.getenv("CLINIC_PUBLIC", "false").lower() == "true"
    ref = os.getenv("CLINIC_REFERENCE_DATE")
    return Settings(
        db_path=Path(os.getenv("CLINIC_DB_PATH", PROJECT_ROOT / "var" / "clinic.db")),
        reference_date=date.fromisoformat(ref) if ref else None,
        enable_admin=not public and os.getenv("CLINIC_ENABLE_ADMIN", "false").lower() == "true",
        backend_url=os.getenv("CLINIC_BACKEND_URL", "http://127.0.0.1:8000"),
        llm_mode=os.getenv("AGENT_LLM_MODE", "auto").lower(),
        model=os.getenv("AGENT_MODEL", "claude-opus-5-5"),
        effort=os.getenv("AGENT_EFFORT", "low"),
        llm_timeout_s=float(os.getenv("AGENT_LLM_TIMEOUT_S", "20")),
        llm_fallbacks=os.getenv("AGENT_LLM_FALLBACKS", "true").lower() == "true",
        enable_fault_injection=os.getenv("CLINIC_ENABLE_FAULTS", "true").lower() == "true",
        expose_backend=not public and os.getenv("CLINIC_EXPOSE_BACKEND", "false").lower() == "true",
        deepgram_api_key=os.getenv("DEEPGRAM_API_KEY", "").strip() or None,
        public=public,
        daily_cap_usd=_daily_cap(),
        spend_path=Path(os.getenv("CLINIC_SPEND_PATH", PROJECT_ROOT / "var" / "spend.db")),
        client_ip_header=os.getenv("CLINIC_CLIENT_IP_HEADER", "").strip().lower() or None,
    )


def has_anthropic_credentials() -> bool:
    """True if the SDK can find credentials (key, token or `ant auth login` profile). Never reads values out."""
    load_dotenv()
    if os.getenv("ANTHROPIC_API_KEY") or os.getenv("ANTHROPIC_AUTH_TOKEN"):
        return True
    try:  # the SDK's own lookup: a leftover folder without a usable profile doesn't count
        return default_credentials() is not None
    except AnthropicError:
        return False
