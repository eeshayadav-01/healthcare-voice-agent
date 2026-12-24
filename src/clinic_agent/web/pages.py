"""The text pages: rendered on the server, readable without JavaScript.

Templates are in `pages/`. Links to the repository go through `repo()`, so the
tests can check that every linked file exists (tests/test_pages.py).
"""

from __future__ import annotations

import hashlib
import json
import posixpath
import re
from datetime import date
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, StrictUndefined
from markdown_it import MarkdownIt
from markupsafe import Markup

from clinic_agent import turns
from clinic_agent.agent import engine
from clinic_agent.config import PROJECT_ROOT, REPORT_PATH
from clinic_agent.tools import executor

WEB = Path(__file__).parent
STATIC = WEB / "static"
GITHUB = "https://github.com/eeshayadav-01/healthcare-voice-agent"

# StrictUndefined: a name missing from the data is an error, never a gap on the page.
_env = Environment(loader=FileSystemLoader(WEB / "pages"), autoescape=True, undefined=StrictUndefined,
                   trim_blocks=True, lstrip_blocks=True)


def repo(path: str) -> str:
    return f"{GITHUB}/blob/main/{path}"


def _seconds(ms: float, digits: int = 1) -> str:
    return f"{ms / 1000:.{digits}f} s"


def _day(iso: str, year: bool = False) -> str:
    d = date.fromisoformat(iso)
    return f"{d:%B} {d.day}" + (f", {d.year}" if year else "")


_env.globals["repo"] = repo
_env.filters.update(s=_seconds, day=_day)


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
        "hold": turns.GRACE_S, "hold_complete": turns.COMPLETE_HOLD_S, "hold_yes": turns.YES_HOLD_S, "hold_detail": turns.DETAIL_HOLD_S,
        "rounds": engine.MAX_TOOL_ROUNDS, "deadline": engine.TURN_DEADLINE_S,
        "attempts": executor.MAX_VERIFY_ATTEMPTS, "retry_delay": executor.RETRY_DELAY_S,
        "backend_timeout": backend_timeout_s,
    })


def evaluations() -> str:
    """Every number comes from data/evaluation_report.json, built by evals/build_report.py."""
    return _render("evaluations.html", r=json.loads(REPORT_PATH.read_text(encoding="utf-8")))


# ------------------------------------------------------------------ case study

CASE_STUDY = "docs/CASE_STUDY.md"
# On GitHub these links open the page's source; here they open the page.
SITE_PAGES = {"src/clinic_agent/web/pages/architecture.html": "/architecture", "src/clinic_agent/web/pages/evaluations.html": "/evaluations"}


def heading_id(text: str) -> str:
    """The anchor GitHub gives a heading, so links to a section work in both places."""
    return re.sub(r"[^\w\- ]", "", text.strip().lower()).replace(" ", "-")


def site_link(href: str) -> str:
    """Links in the file are relative to docs/, for GitHub. Here they lead to a page or to GitHub."""
    if href.startswith(("http", "#")):
        return href
    path = posixpath.normpath(posixpath.join(posixpath.dirname(CASE_STUDY), href))
    return SITE_PAGES.get(path) or repo(path)


def case_study() -> str:
    """docs/CASE_STUDY.md: a title, a subtitle, a byline, the short version, then numbered sections."""
    text = (PROJECT_ROOT / CASE_STUDY).read_text(encoding="utf-8")
    top, short, *rest = re.split(r"^## (?=.+$)", text, flags=re.M)
    title, subtitle, byline = (part.strip() for part in top.removeprefix("# ").strip().split("\n\n"))
    md = MarkdownIt("commonmark", {"html": False}).enable("table")
    tokens = md.parse("".join(f"## {part}" for part in rest))
    contents = []
    for i, token in enumerate(tokens):
        if token.type == "heading_open":
            name = tokens[i + 1].content
            token.attrSet("id", heading_id(name))
            if token.tag == "h2":
                contents.append((heading_id(name), name))
        for child in token.children or []:
            if child.type == "link_open":
                child.attrSet("href", site_link(str(child.attrGet("href"))))
    html = md.renderer.render(tokens, md.options, {})
    # Wide tables scroll inside their own box on a phone, and can be reached by keyboard.
    html = html.replace("<table>", '<div class="scroll" role="region" aria-label="Table" tabindex="0"><table>').replace("</table>", "</table></div>")
    for n in range(html.count('aria-label="Table"')):
        html = html.replace('aria-label="Table"', f'aria-label="Table {n + 1}"', 1)
    heading, _, points = short.partition("\n")
    return _render("case_study.html", title=title, subtitle=subtitle, byline=byline, short_title=heading,
                   short=Markup(md.render(points)), contents=contents, article=Markup(html), source=CASE_STUDY)
