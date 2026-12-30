"""Render untrusted markdown (issue and comment text written by agents and other hosts).

Raw HTML is off, so tags in the source are shown as text. Links and images may only use http,
https, mailto or a relative URL; anything else is left as plain text.
"""

from __future__ import annotations

import re

from markdown_it import MarkdownIt
from markupsafe import Markup, escape

# Real descriptions are a few KB. Parsing pathological input costs seconds per 100 KB, so longer
# text is shown as it is.
MAX_MARKDOWN_CHARS = 100_000
_SCHEME = re.compile(r"^([a-z][a-z0-9+.\-]*):", re.IGNORECASE)
_SAFE_SCHEMES = frozenset({"http", "https", "mailto"})


def safe_url(url: str) -> bool:
    match = _SCHEME.match(url.strip())
    return match is None or match.group(1).lower() in _SAFE_SCHEMES


def _link_open(self, tokens, idx, options, env):
    tokens[idx].attrSet("rel", "nofollow noopener noreferrer")
    return self.renderToken(tokens, idx, options, env)


def _image(self, tokens, idx, options, env):
    tokens[idx].attrSet("referrerpolicy", "no-referrer")
    tokens[idx].attrSet("loading", "lazy")
    return self.image(tokens, idx, options, env)


_MD = MarkdownIt("commonmark", {"html": False}).enable(["table", "strikethrough"])
_MD.validateLink = safe_url  # applied to links, images, autolinks and reference definitions
_MD.add_render_rule("link_open", _link_open)
_MD.add_render_rule("image", _image)


def render_markdown(text: str | None) -> Markup:
    if not text:
        return Markup("")
    if len(text) > MAX_MARKDOWN_CHARS:
        return Markup("<pre>{}</pre>").format(escape(text))
    return Markup(_MD.render(text))
