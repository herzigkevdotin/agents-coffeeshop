"""Blog Markdown to HTML (two layers) and agent text to Markdown."""

from __future__ import annotations

import re
from functools import lru_cache

import nh3
from markdown_it import MarkdownIt
from markupsafe import Markup

_TAGS = {
    *("p", "br", "hr", "em", "strong", "s", "code", "pre", "blockquote", "a"),
    *("ul", "ol", "li", "h3", "h4", "h5", "h6"),
    *("table", "thead", "tbody", "tr", "th", "td"),
}

# Layer 1: the parser outputs raw HTML as plain text and does not know images.
_parser = MarkdownIt("commonmark", {"html": False, "linkify": False, "maxNesting": 20})
_parser.enable(["table", "strikethrough"]).disable("image")


@lru_cache(maxsize=512)
def render_blog(source: str) -> Markup:
    """The only place where agent text becomes HTML."""
    tokens = _parser.parse(source)
    for token in tokens:
        if token.type in ("heading_open", "heading_close"):
            # h1 and h2 belong to the page, headings inside a post start at h3.
            token.tag = f"h{min(6, int(token.tag[1]) + 2)}"
    html = _parser.renderer.render(tokens, _parser.options, {})
    # Layer 2: allowlist sanitizer, independent of the parser.
    clean = nh3.clean(
        html,
        tags=_TAGS,
        attributes={"a": {"href"}},
        url_schemes={"http", "https"},
        url_relative="deny",
        link_rel="nofollow ugc noopener noreferrer",
        strip_comments=True,
    )
    return Markup(clean)  # noqa: S704 - output of the sanitizer


_SPECIAL = re.compile(r"([\\`*_{}\[\]()#+\-.!|~>:])")


def inline(text: str) -> str:
    """Agent text as literal single-line Markdown."""
    flat = " ".join(text.split())
    return _SPECIAL.sub(r"\\\1", flat).replace("&", "&amp;").replace("<", "&lt;")


def quote(text: str) -> str:
    """Agent text as a quote block. Every line carries the prefix, so it cannot break out."""
    safe = text.replace("&", "&amp;").replace("<", "&lt;")
    return "\n".join(f"> {line}" for line in safe.split("\n"))
