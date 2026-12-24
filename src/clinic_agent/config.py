"""Runtime configuration from environment variables (see .env.example)."""

from __future__ import annotations

import logging
import math
import os
import re
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from urllib.parse import urlsplit

from anthropic import AnthropicError
from anthropic.lib.credentials import default_credentials
from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parents[2]
FAQ_PATH = PROJECT_ROOT / "data" / "clinic_faq.yaml"
SCENARIOS_PATH = PROJECT_ROOT / "data" / "scenarios.yaml"
REPORT_PATH = PROJECT_ROOT / "data" / "evaluation_report.json"


@dataclass(frozen=True)
class PhoneSettings:
    """Calls through Twilio (phone/routes.py). Nothing here may be printed or logged."""

    auth_token: str = field(repr=False)  # checks that a request comes from Twilio
    url: str  # this server's public address, exactly as Twilio uses it: https://example.com
    callers: frozenset[str] = field(repr=False)  # who may always call, as +15551234567
    public_number: str | None = None  # our own number, shown on the demo page: anyone may call it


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
    phone: PhoneSettings | None = None  # None: no phone support


def _daily_cap() -> float:
    cap = float(os.getenv("CLINIC_DAILY_CAP_USD", "2"))
    if not math.isfinite(cap) or cap < 0:
        raise ValueError("CLINIC_DAILY_CAP_USD must be 0 or more")
    return cap


_NUMBER = r"\+[1-9]\d{7,14}"


def _phone(public: bool, voice: bool) -> PhoneSettings | None:
    """Phone support needs everything. A mistake turns it off and leaves the website running."""
    names = ("TWILIO_AUTH_TOKEN", "CLINIC_PHONE_URL", "CLINIC_PHONE_CALLERS")
    token, url, callers = (os.getenv(name, "").strip() for name in names)
    if not (token or url or callers):
        return None
    numbers = frozenset(n for n in re.split(r"[,\s]+", callers) if n)
    try:
        parts = urlsplit(url)
        good_url = parts.scheme == "https" and bool(parts.hostname) and url.rstrip("/") == f"https://{parts.netloc}"
    except ValueError:
        good_url = False
    problems = {
        "TWILIO_AUTH_TOKEN": not token, "CLINIC_PHONE_URL": not good_url,
        "CLINIC_PHONE_CALLERS": not numbers or not all(re.fullmatch(_NUMBER, n) for n in numbers),
        "CLINIC_PUBLIC": not public, "DEEPGRAM_API_KEY": not voice,
    }
    if wrong := [name for name, bad in problems.items() if bad]:
        logging.getLogger(__name__).warning("Phone support is off. Missing or not valid: %s", ", ".join(wrong))
        return None
    ours: str | None = os.getenv("CLINIC_PHONE_PUBLIC_NUMBER", "").strip() or None
    if ours and not re.fullmatch(_NUMBER, ours):
        logging.getLogger(__name__).warning("Only approved numbers can call. Not valid: CLINIC_PHONE_PUBLIC_NUMBER")
        ours = None
    return PhoneSettings(token, url.rstrip("/"), numbers, ours)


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
        phone=_phone(public, bool(os.getenv("DEEPGRAM_API_KEY", "").strip())),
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
