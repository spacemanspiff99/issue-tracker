"""Untrusted markdown from agents and other hosts (issue 0188 AC3)."""

from __future__ import annotations

import re
from html.parser import HTMLParser

import pytest

from issue_tracker.config import get_settings
from issue_tracker.web.markdown import MAX_MARKDOWN_CHARS, render_markdown

ALLOWED_TAGS = {
    "a", "blockquote", "br", "code", "em", "h1", "h2", "h3", "h4", "h5", "h6", "hr", "img", "li", "ol", "p",
    "pre", "s", "strong", "table", "tbody", "td", "th", "thead", "tr", "ul",
}  # fmt: skip
ALLOWED_ATTRS = {"href", "src", "alt", "title", "class", "rel", "start", "style", "referrerpolicy", "loading"}

HOSTILE = [
    "<script>alert(1)</script>",
    "<img src=x onerror=alert(1)>",
    "text <iframe src='https://evil.example'></iframe>",
    "<a href=\"javascript:alert(1)\">x</a>",
    "[x](javascript:alert(1))",
    "[x](JaVaScRiPt:alert(1))",
    "[x](&#106;avascript:alert(1))",
    "[x](javascript&colon;alert(1))",
    "[x](<java\tscript:alert(1)>)",
    "[x]( \x01javascript:alert(1))",
    "[x](vbscript:msgbox(1))",
    "[x](data:text/html;base64,PHNjcmlwdD4=)",
    "[x](file:///etc/passwd)",
    "<javascript:alert(1)>",
    "![x](javascript:alert(1))",
    "![x](data:image/svg+xml;base64,PHN2Zz4=)",
    "[x][r]\n\n[r]: javascript:alert(1)",
    "[x](https://ok.example \"a\\\" onmouseover=\\\"alert(1)\")",
    "![\" onerror=\"alert(1)](https://ok.example/a.png)",
    "```\"><script>alert(1)</script>\ncode\n```",
    "| a |\n|:-:|\n| <script>alert(1)</script> |",
]


class _Audit(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tags: list[tuple[str, dict]] = []

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, dict(attrs)))


def _audit(html: str) -> list[tuple[str, dict]]:
    parser = _Audit()
    parser.feed(html)
    return parser.tags


@pytest.mark.parametrize("source", HOSTILE)
def test_hostile_markdown_yields_no_script_and_only_safe_links(source):
    for tag, attrs in _audit(str(render_markdown(source))):
        assert tag in ALLOWED_TAGS, (tag, attrs)
        assert set(attrs) <= ALLOWED_ATTRS, (tag, attrs)
        if "style" in attrs:  # table alignment only
            assert attrs["style"] in {"text-align:left", "text-align:center", "text-align:right"}
        for name in ("href", "src"):
            url = (attrs.get(name) or "").strip().lower()
            # A browser sees a scheme only when these characters run up to the first colon.
            found = re.match(r"([a-z][a-z0-9+.\-]*):", url)
            scheme = found.group(1) if found else ""
            assert scheme in {"", "http", "https", "mailto"}, (tag, url)


def test_ordinary_markdown_renders_with_safe_link_attributes():
    source = f"# T\n\n- [ ] a **b**\n\n[s](https://ok.example/x) ![i]({ASSET})\n\n~~n~~"
    html = str(render_markdown(source))
    tags = dict(_audit(html))
    assert {"h1", "ul", "li", "strong", "a", "img", "s"} <= set(tags)
    assert tags["a"]["href"] == "https://ok.example/x"
    assert tags["a"]["rel"] == "nofollow noopener noreferrer"
    assert tags["img"]["src"] == ASSET


def test_empty_and_nul_are_harmless():
    assert str(render_markdown(None)) == ""
    assert "<script" not in str(render_markdown("a\x00<script>"))


def test_oversized_text_is_shown_escaped_without_being_parsed():
    source = "**x** <script>\n" + "[" * MAX_MARKDOWN_CHARS
    html = str(render_markdown(source))
    assert html.startswith("<pre>") and "<strong>" not in html and "<script" not in html
    assert "&lt;script&gt;" in html


ASSET = "/assets/0f8fad5b-d9cb-469f-a165-70867728950e/shot-1.png"
APP = "http://tracker.test:8000"


@pytest.fixture
def app_base(monkeypatch):
    monkeypatch.setattr(get_settings(), "app_base_url", APP)


@pytest.mark.parametrize("url", [ASSET, APP + ASSET, APP.upper().replace("TEST", "test") + ASSET])
def test_only_this_apps_assets_render_inline(app_base, url):
    tags = _audit(str(render_markdown(f"![shot]({url})")))
    assert [attrs["src"] for tag, attrs in tags if tag == "img"] == [ASSET]


@pytest.mark.parametrize(
    "url",
    [
        "https://evil.example/pixel.png",
        "http://evil.example" + ASSET,
        "//evil.example" + ASSET,
        "\\\\evil.example" + ASSET,
        "/\\evil.example" + ASSET,
        "https://tracker.test:8000" + ASSET,  # another scheme is another origin
        "http://tracker.test:9000" + ASSET,
        "http://tracker.test:8000@evil.example" + ASSET,
        "http://tracker.test:8000.evil.example" + ASSET,
        # This app, but not an asset: the browser must not be made to call other GET routes.
        "/health",
        "/logout",
        APP + "/linear",
        "assets/0f8fad5b-d9cb-469f-a165-70867728950e/shot-1.png",
        "/assets/../health",
        "/assets/%2e%2e/health",
        "/assets/0f8fad5b-d9cb-469f-a165-70867728950e/../../health",
        "/assets/0f8fad5b-d9cb-469f-a165-70867728950e/%2E%2E",
        "/assets/0f8fad5b-d9cb-469f-a165-70867728950e/..",
        "/assets/0f8fad5b-d9cb-469f-a165-70867728950e/a%2f..%2f..%2fhealth",
        "/assets/0f8fad5b-d9cb-469f-a165-70867728950e\\..\\..\\health",
        APP + "/assets/../health",
        ASSET + "?next=/health",
        ASSET + "/extra",
        "/assets/not-a-uuid/shot.png",
    ],
)
def test_any_other_image_is_a_link_that_loads_nothing(app_base, url):
    for source in (f"![the alt]({url})", f"![the alt](<{url}>)", f"![the alt][r]\n\n[r]: {url}"):
        tags = _audit(str(render_markdown(source)))
        assert not [t for t, _ in tags if t == "img"], (source, tags)
        links = [attrs for tag, attrs in tags if tag == "a"]
        if links:  # a URL markdown cannot parse stays plain text
            assert links[0]["rel"] == "nofollow noopener noreferrer"
    html = str(render_markdown("![the alt](https://evil.example/pixel.png)"))
    assert ">the alt</a>" in html and 'href="https://evil.example/pixel.png"' in html


def test_external_image_without_alt_or_inside_a_link(app_base):
    html = str(render_markdown("![](https://evil.example/p.png)"))
    assert ">https://evil.example/p.png</a>" in html
    nested = str(render_markdown("[![badge](https://evil.example/b.png)](https://ok.example/ci)"))
    assert [tag for tag, _ in _audit(nested)].count("a") == 1 and "<img" not in nested and "badge</a>" in nested
