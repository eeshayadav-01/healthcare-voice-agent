"""Runtime configuration from environment variables (see .env.example)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parents[2]
FAQ_PATH = PROJECT_ROOT / "data" / "clinic_faq.yaml"


@dataclass(frozen=True)
class Settings:
    db_path: Path
    # Seed availability relative to this clinic-local date. None means "today",
    # which keeps live demos meaningful; tests and evals pin a fixed date.
    reference_date: date | None
    enable_admin: bool
    backend_url: str


def load_settings() -> Settings:
    load_dotenv()
    ref = os.getenv("CLINIC_REFERENCE_DATE")
    return Settings(
        db_path=Path(os.getenv("CLINIC_DB_PATH", PROJECT_ROOT / "var" / "clinic.db")),
        reference_date=date.fromisoformat(ref) if ref else None,
        enable_admin=os.getenv("CLINIC_ENABLE_ADMIN", "true").lower() == "true",
        backend_url=os.getenv("CLINIC_BACKEND_URL", "http://127.0.0.1:8000"),
    )
