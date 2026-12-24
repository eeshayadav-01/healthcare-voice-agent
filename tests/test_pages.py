"""The text pages: they load, their links lead somewhere, and their claims match the code."""

import re
from html.parser import HTMLParser
from pathlib import Path

import httpx
import pytest

from clinic_agent import turns
from clinic_agent.agent.llm import ScriptedProvider
from clinic_agent.config import Settings
from clinic_agent.web import pages
from clinic_agent.web.server import create_web_app

ROOT = Path(__file__).resolve().parent.parent
PATHS = ["/", "/architecture", "/evaluations", "/case-study"]
BLOB = f"{pages.GITHUB}/blob/main/"


class Page(HTMLParser):
    """The parts of a page the tests ask about."""

    def __init__(self, html: str) -> None:
        super().__init__()
        self.ids, self.links, self.headings, self.nav, self._stack = [], [], [], [], []
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if "id" in attrs:
            self.ids.append(attrs["id"])
        if tag == "a":
            self.links.append(attrs["href"])
            if "nav" in self._stack:
                self.nav.append(attrs["href"])
        if re.fullmatch("h[1-6]", tag):
            self.headings.append(int(tag[1]))
        if tag == "nav":
            self._stack.append(tag)

    def handle_endtag(self, tag):
        if tag == "nav":
            self._stack.pop()


@pytest.fixture
async def site(tmp_path):
    app = create_web_app(Settings(db_path=tmp_path / "web.db", reference_date=None, enable_admin=False, backend_url="", llm_mode="mock"),
                         provider_factory=lambda: ScriptedProvider([]))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        yield c


def anchors(markdown: str) -> set[str]:
    """The heading anchors GitHub gives a Markdown file."""
    found: dict[str, int] = {}
    out = set()
    for heading in re.findall(r"^#{1,6} (.+)$", re.sub(r"^```.*?^```", "", markdown, flags=re.S | re.M), re.M):
        text = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", heading.strip()).lower()
        slug = re.sub(r"[^\w\- ]", "", text).replace(" ", "-")
        n = found.get(slug, 0)
        found[slug] = n + 1
        out.add(f"{slug}-{n}" if n else slug)
    return out


def assert_in_repository(path: str, where: str) -> None:
    file, _, anchor = path.partition("#")
    assert (ROOT / file).exists(), f"{where} links to {file}, which doesn't exist"
    if anchor:
        assert anchor in anchors((ROOT / file).read_text(encoding="utf-8")), f"{where}: no heading #{anchor} in {file}"


@pytest.mark.anyio
@pytest.mark.parametrize("path", PATHS)
async def test_every_link_leads_somewhere(site, path):
    res = await site.get(path)
    assert res.status_code == 200 and res.headers["cache-control"] == "no-cache"
    page = Page(res.text)
    for link in page.links:
        if link.startswith(BLOB):
            assert_in_repository(link.removeprefix(BLOB), path)
        elif link.startswith("#"):
            assert link[1:] in page.ids, f"{path}: {link}"
        elif link.startswith("/"):
            target, _, anchor = link.partition("#")
            other = await site.get(target)
            assert other.status_code == 200, link
            assert not anchor or anchor in Page(other.text).ids, link


@pytest.mark.anyio
@pytest.mark.parametrize("path", PATHS)
async def test_the_page_is_well_formed(site, path):
    html = (await site.get(path)).text
    page = Page(html)
    assert len(page.ids) == len(set(page.ids))
    if path != "/":  # the demo page has one h1 for each of its views
        assert page.headings.count(1) == 1 and page.headings[0] == 1
        assert all(b - a <= 1 for a, b in zip(page.headings, page.headings[1:]))
    assert not re.search(r'<(?:script|link|img)[^>]+(?:src|href)="http', html)  # loads nothing from other sites
    for name in re.findall(r'"/static/([\w.-]+)\?v=', html):
        assert (pages.STATIC / name).is_file()
    assert "{{" not in html and "None" not in re.sub(r"<dd[^>]*>None</dd>", "", html)


@pytest.mark.anyio
async def test_every_page_has_the_same_menu(site):
    menus = []
    for path in PATHS:
        html = (await site.get(path)).text
        menu = re.search(r'<nav aria-label="Main">(.*?)</nav>', html, re.S).group(1)
        assert re.findall(r'<a href="([^"]+)" aria-current="page">', menu) == [path]
        menus.append(" ".join(menu.replace(' aria-current="page"', "").split()))
    assert len(set(menus)) == 1
    assert set(PATHS) <= set(re.findall(r'href="([^"]+)"', menus[0]))


@pytest.mark.anyio
async def test_the_architecture_page_states_the_limits_in_the_code(site):
    html = " ".join((await site.get("/architecture")).text.split())
    assert "The model proposes. The application decides." in html
    assert (turns.GRACE_S, turns.COMPLETE_HOLD_S, turns.YES_HOLD_S, turns.DETAIL_HOLD_S) == (0.9, 0.4, 1.2, 3.0)
    assert "holds it for 0.9 s in case the caller continues, 0.4 s after a complete answer such as a question or a full birth date, 1.2 s after a yes to a read-back, and 3 s during an incomplete number" in html
    assert "after 8 rounds of tool calls or 30 seconds" in html
    assert "2 failed checks lock verification for the call" in html and "after 0.5 s" in html and "5 s limit" in html


# ------------------------------------------------------------ decision records

ADRS = sorted((ROOT / "docs/adr").glob("0*.md"))


def test_the_decision_records_say_where_their_reasons_come_from():
    index = (ROOT / "docs/adr/README.md").read_text(encoding="utf-8")
    assert len(ADRS) == 14
    marks = []
    for file in ADRS:
        text = file.read_text(encoding="utf-8")
        title = re.match(r"# \d+\. (.+)", text).group(1)
        [mark] = re.findall(r"^- \*\*Reasoning:\*\* (documented during development|retrospective)\.", text, re.M)
        assert f"[{title}]({file.name})" in index and re.search(rf"\({file.name}\).*{mark}", index, re.I)
        for commit in re.findall(r"`([0-9a-f]{7})`", text):
            assert commit in KNOWN_COMMITS, commit
        marks.append(mark)
    page = (pages.WEB / "pages/architecture.html").read_text(encoding="utf-8")
    assert "For twelve, the reasoning was documented during development" in page and marks.count("documented during development") == 12


# Checked against git by hand; the tests must also run from a copy without history.
KNOWN_COMMITS = {"67ae63e", "db39a32", "16ab036", "c6a776d", "5c2cd33", "76ef8ba", "22ae3ad", "1c71847", "f71d893", "6cce9b2", "5be12bf"}


@pytest.mark.parametrize("file", [ROOT / "docs/adr/README.md", ROOT / "docs/CASE_STUDY.md", *ADRS], ids=lambda f: f.name)
def test_links_in_the_documents_lead_somewhere(file):
    check_markdown_links(file)


def check_markdown_links(file: Path) -> None:
    text = file.read_text(encoding="utf-8")
    for link in re.findall(r"\]\(([^)]+)\)", text):
        if link.startswith("http"):
            continue
        if link.startswith("#"):
            assert link[1:] in anchors(text), f"{file.name}: {link}"
            continue
        target, _, anchor = link.partition("#")
        path = (file.parent / target).resolve().relative_to(ROOT)
        assert_in_repository(f"{path}#{anchor}" if anchor else str(path), file.name)


@pytest.mark.parametrize("file", ADRS, ids=lambda f: f.name)
def test_the_tests_a_record_names_exist(file):
    tests = "\n".join(p.read_text(encoding="utf-8") for p in (ROOT / "tests").glob("test_*.py"))
    for name in re.findall(r"`(test_\w+)`", file.read_text(encoding="utf-8")):
        assert re.search(rf"def {name}\(", tests), name
