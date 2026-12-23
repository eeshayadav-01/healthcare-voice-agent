"""The text pages: rendered on the server, readable without JavaScript.

Templates are in `pages/`. Links to the repository go through `repo()`, so the
tests can check that every linked file exists (tests/test_pages.py).
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, StrictUndefined

from clinic_agent import turns
from clinic_agent.agent import engine
from clinic_agent.tools import executor

WEB = Path(__file__).parent
STATIC = WEB / "static"
GITHUB = "https://github.com/eeshayadav-01/healthcare-voice-agent"

# StrictUndefined: a name missing from the data is an error, never a gap on the page.
_env = Environment(loader=FileSystemLoader(WEB / "pages"), autoescape=True, undefined=StrictUndefined,
                   trim_blocks=True, lstrip_blocks=True)


def repo(path: str) -> str:
    return f"{GITHUB}/blob/main/{path}"


_env.globals["repo"] = repo


def versioned(html: str) -> str:
    """Puts a content hash in each static URL, so a changed file is never served from cache."""
    def url(m: re.Match[str]) -> str:
        digest = hashlib.sha256((STATIC / m.group(1)).read_bytes()).hexdigest()[:12]
        return f'"/static/{m.group(1)}?v={digest}"'

    return re.sub(r'"/static/([\w.-]+)"', url, html)


def home() -> str:
    return versioned((STATIC / "index.html").read_text(encoding="utf-8"))


def _render(name: str, **data: object) -> str:
    return versioned(_env.get_template(name).render(**data))


def architecture(backend_timeout_s: float) -> str:
    # Limits come from the code that applies them, so the page can't fall behind it.
    return _render("architecture.html", limits={
        "hold": turns.GRACE_S, "hold_yes": turns.YES_HOLD_S, "hold_detail": turns.DETAIL_HOLD_S,
        "rounds": engine.MAX_TOOL_ROUNDS, "deadline": engine.TURN_DEADLINE_S,
        "attempts": executor.MAX_VERIFY_ATTEMPTS, "retry_delay": executor.RETRY_DELAY_S,
        "backend_timeout": backend_timeout_s,
    })
