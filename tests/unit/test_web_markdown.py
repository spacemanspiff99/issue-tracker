"""Untrusted markdown from agents and other hosts (issue 0188 AC3)."""

from __future__ import annotations

import re
from html.parser import HTMLParser

import pytest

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
    html = str(render_markdown("# T\n\n- [ ] a **b**\n\n[s](https://ok.example/x) ![i](/assets/u/a.png)\n\n~~n~~"))
    tags = dict(_audit(html))
    assert {"h1", "ul", "li", "strong", "a", "img", "s"} <= set(tags)
    assert tags["a"]["href"] == "https://ok.example/x"
    assert tags["a"]["rel"] == "nofollow noopener noreferrer"
    assert tags["img"]["src"] == "/assets/u/a.png"


def test_empty_and_nul_are_harmless():
    assert str(render_markdown(None)) == ""
    assert "<script" not in str(render_markdown("a\x00<script>"))


def test_oversized_text_is_shown_escaped_without_being_parsed():
    source = "**x** <script>\n" + "[" * MAX_MARKDOWN_CHARS
    html = str(render_markdown(source))
    assert html.startswith("<pre>") and "<strong>" not in html and "<script" not in html
    assert "&lt;script&gt;" in html
