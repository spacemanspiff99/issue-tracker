"""Render untrusted markdown (issue and comment text written by agents and other hosts).

Raw HTML is off, so tags in the source are shown as text. Links may only use http, https, mailto
or a relative URL; anything else is left as plain text. Only this app's stored assets are shown as
images: opening an issue must not make the owner's browser call another server, or another route
of this one. Every other image becomes an ordinary link.
"""

from __future__ import annotations

import re
from urllib.parse import urlsplit

from markdown_it import MarkdownIt
from markdown_it.token import Token
from markupsafe import Markup, escape

from issue_tracker.config import get_settings

# Real descriptions are a few KB. Parsing pathological input costs seconds per 100 KB, so longer
# text is shown as it is.
MAX_MARKDOWN_CHARS = 100_000
_SCHEME = re.compile(r"^([a-z][a-z0-9+.\-]*):", re.IGNORECASE)
_SAFE_SCHEMES = frozenset({"http", "https", "mailto"})
# /assets/{uuid}/{filename} exactly. The filename is what services.uploads.safe_filename allows, so
# there is no "..", "%", backslash, query or extra segment for a browser to turn into another path.
_ASSET_PATH = re.compile(r"/assets/[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}/(?!\.)[A-Za-z0-9._-]+", re.IGNORECASE)


def safe_url(url: str) -> bool:
    match = _SCHEME.match(url.strip())
    return match is None or match.group(1).lower() in _SAFE_SCHEMES


def asset_source(url: str) -> str | None:
    """The relative path of one of this app's assets, or None for any other image URL.

    Accepts a relative /assets/... path or the same path on APP_BASE_URL's origin, and returns it
    relative, so the session cookie goes with it whatever host the owner browses to.
    """
    base = urlsplit(get_settings().app_base_url.rstrip("/"))
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.query or parts.fragment:
        return None
    path = parts.path
    if parts.scheme or parts.netloc or url.startswith("//"):
        if (parts.scheme.lower(), parts.netloc.lower()) != (base.scheme.lower(), base.netloc.lower()):
            return None
    prefix = base.path  # non-empty when the app is served under a path
    if prefix and path.startswith(prefix + "/"):
        path = path[len(prefix) :]
    return prefix + path if _ASSET_PATH.fullmatch(path) else None


def _images_from_assets_only(state) -> None:
    """Replace every image that is not one of this app's assets with a link to it."""
    for block in state.tokens:
        if block.type != "inline" or not block.children:
            continue
        children: list[Token] = []
        in_link = 0
        for token in block.children:
            in_link += {"link_open": 1, "link_close": -1}.get(token.type, 0)
            if token.type != "image":
                children.append(token)
                continue
            url = str(token.attrGet("src") or "")
            source = asset_source(url)
            if source is not None:
                token.attrSet("src", source)
                children.append(token)
                continue
            label = Token("text", "", 0)
            label.content = "".join(child.content for child in token.children or []).strip() or url
            if in_link:  # links do not nest: the surrounding link stays, with the alt text
                children.append(label)
                continue
            opening = Token("link_open", "a", 1)
            opening.attrSet("href", url)
            children += [opening, label, Token("link_close", "a", -1)]
        block.children = children


def _link_open(self, tokens, idx, options, env):
    tokens[idx].attrSet("rel", "nofollow noopener noreferrer")
    return self.renderToken(tokens, idx, options, env)


def _image(self, tokens, idx, options, env):
    tokens[idx].attrSet("loading", "lazy")
    return self.image(tokens, idx, options, env)


_MD = MarkdownIt("commonmark", {"html": False}).enable(["table", "strikethrough"])
_MD.validateLink = safe_url  # applied to links, images, autolinks and reference definitions
_MD.core.ruler.push("images_from_assets_only", _images_from_assets_only)
_MD.add_render_rule("link_open", _link_open)
_MD.add_render_rule("image", _image)


def render_markdown(text: str | None) -> Markup:
    if not text:
        return Markup("")
    if len(text) > MAX_MARKDOWN_CHARS:
        return Markup("<pre>{}</pre>").format(escape(text))
    return Markup(_MD.render(text))
