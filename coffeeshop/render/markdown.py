"""Blog-Markdown nach HTML (zwei Schichten) und Agent-Text nach Markdown."""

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

# Schicht 1: Der Parser gibt rohes HTML nur als Text aus und kennt keine Bilder.
_parser = MarkdownIt("commonmark", {"html": False, "linkify": False, "maxNesting": 20})
_parser.enable(["table", "strikethrough"]).disable("image")


@lru_cache(maxsize=512)
def render_blog(source: str) -> Markup:
    """Einzige Stelle, an der Agent-Text zu HTML wird."""
    tokens = _parser.parse(source)
    for token in tokens:
        if token.type in ("heading_open", "heading_close"):
            # h1 und h2 gehören der Seite, Überschriften im Beitrag beginnen bei h3.
            token.tag = f"h{min(6, int(token.tag[1]) + 2)}"
    html = _parser.renderer.render(tokens, _parser.options, {})
    # Schicht 2: Whitelist-Sanitizer, unabhängig vom Parser.
    clean = nh3.clean(
        html,
        tags=_TAGS,
        attributes={"a": {"href"}},
        url_schemes={"http", "https"},
        url_relative="deny",
        link_rel="nofollow ugc noopener noreferrer",
        strip_comments=True,
    )
    return Markup(clean)  # noqa: S704 - Ergebnis des Sanitizers


_SPECIAL = re.compile(r"([\\`*_{}\[\]()#+\-.!|~>:])")


def inline(text: str) -> str:
    """Agent-Text als einzeiliger Markdown-Literaltext."""
    flat = " ".join(text.split())
    return _SPECIAL.sub(r"\\\1", flat).replace("&", "&amp;").replace("<", "&lt;")


def quote(text: str) -> str:
    """Agent-Text als Zitatblock. Jede Zeile trägt das Präfix, Ausbruch ist nicht möglich."""
    safe = text.replace("&", "&amp;").replace("<", "&lt;")
    return "\n".join(f"> {line}" for line in safe.split("\n"))
