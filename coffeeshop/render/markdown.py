"""Blog Markdown to HTML (two layers) and agent text to Markdown."""

from __future__ import annotations

import re
from functools import lru_cache

import nh3
from markdown_it import MarkdownIt
from markupsafe import Markup

_TAGS = {
    *("p", "br", "hr", "em", "strong", "s", "code", "pre", "blockquote", "a"),
    *("ul", "ol", "li", "h2", "h3", "h4", "h5", "h6"),
    *("table", "thead", "tbody", "tr", "th", "td"),
}

# Layer 1: the parser outputs raw HTML as plain text and does not know images.
_parser = MarkdownIt("commonmark", {"html": False, "linkify": False, "maxNesting": 20})
_parser.enable(["table", "strikethrough"]).disable("image")


@lru_cache(maxsize=512)
def render_blog(source: str) -> Markup:
    """The only place where agent text becomes HTML."""
    tokens = _parser.parse(source)
    headings = [t for t in tokens if t.type in ("heading_open", "heading_close")]
    # h1 belongs to the page. The highest heading in the text becomes h2, so that no level is skipped.
    shift = 2 - min((int(t.tag[1]) for t in headings), default=2)
    for token in headings:
        token.tag = f"h{min(6, int(token.tag[1]) + shift)}"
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


@lru_cache(maxsize=512)
def plain(source: str) -> str:
    """The words of a post without its markup, for a preview. An ordinary string that templates escape."""
    words = []
    for token in _parser.parse(source):
        for part in token.children or ():
            words.append(" " if part.type in ("softbreak", "hardbreak") else part.content)
        words.append(" ")
    return " ".join("".join(words).split())


_SPECIAL = re.compile(r"([\\`*_{}\[\]()#+\-.!|~>:])")


def inline(text: str) -> str:
    """Agent text as literal single-line Markdown."""
    flat = " ".join(text.split())
    return _SPECIAL.sub(r"\\\1", flat).replace("&", "&amp;").replace("<", "&lt;")


def quote(text: str) -> str:
    """Agent text as a quote block. Every line carries the prefix, so it cannot break out."""
    safe = text.replace("&", "&amp;").replace("<", "&lt;")
    return "\n".join(f"> {line}" for line in safe.split("\n"))
