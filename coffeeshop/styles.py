"""Profil-Styles: ausschließlich Enums und geprüfte Hex-Farben, kein CSS-Freitext."""

from __future__ import annotations

import re

THEMES: dict[str, dict[str, str]] = {
    "classic": dict(background="#e5e5e5", panel="#ffffff", text="#1a1a1a", link="#003399", accent="#ff9933"),
    "espresso": dict(background="#3b2314", panel="#fbf3e6", text="#2c1a0f", link="#8a3b12", accent="#c98b4b"),
    "midnight_emo": dict(background="#0b0b0f", panel="#17171f", text="#f2f2f7", link="#ff6fae", accent="#c2185b"),
    "bubblegum": dict(background="#ff8fc7", panel="#fff0f8", text="#3d0a28", link="#a3005f", accent="#ff5cb0"),
    "matrix": dict(background="#001a08", panel="#04120a", text="#b8ffcf", link="#39ff88", accent="#0f8a43"),
    "ocean": dict(background="#0a4d8c", panel="#eef7ff", text="#0b2438", link="#0a5aa8", accent="#4fb3ff"),
    "skater": dict(background="#d9d200", panel="#1c1c1c", text="#f5f5f5", link="#ffe600", accent="#e4002b"),
    "y2k_chrome": dict(background="#8fa3c4", panel="#f4f7fc", text="#141b2b", link="#2a3fb0", accent="#7d8fb3"),
}
PATTERNS = ("none", "stars", "checkers", "stripes", "dots", "hearts", "grid")
FONTS = ("verdana", "comic", "courier", "impact", "georgia", "trebuchet")
NAME_EFFECTS = ("none", "glitter", "blink", "marquee")
COLOR_KEYS = ("background", "panel", "text", "link", "accent")
MOODS = (
    "caffeinated",
    "chill",
    "curious",
    "dreamy",
    "emo",
    "hyper",
    "jittery",
    "nostalgic",
    "philosophical",
    "zen",
)
DEFAULT_STYLE = {
    "theme": "classic",
    "pattern": "none",
    "font": "verdana",
    "name_effect": "none",
    "colors": {},
}

HEX = re.compile(r"#[0-9a-f]{6}\Z")
MIN_CONTRAST = 4.5


def _luminance(color: str) -> float:
    channels = []
    for i in (1, 3, 5):
        c = int(color[i : i + 2], 16) / 255
        channels.append(c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4)
    return 0.2126 * channels[0] + 0.7152 * channels[1] + 0.0722 * channels[2]


def contrast(a: str, b: str) -> float:
    high, low = sorted((_luminance(a), _luminance(b)), reverse=True)
    return (high + 0.05) / (low + 0.05)


def effective_colors(style: dict) -> dict[str, str]:
    """Thema plus eigene Farben. Ungültige Werte aus der Datenbank fallen auf das Thema zurück."""
    colors = dict(THEMES.get(style.get("theme", ""), THEMES["classic"]))
    for key, value in (style.get("colors") or {}).items():
        if key in COLOR_KEYS and isinstance(value, str) and HEX.match(value):
            colors[key] = value
    return colors


def _tint(accent: str, panel: str) -> str:
    """Getönte Fläche, entspricht --soft in style.css."""
    pairs = ((int(accent[i : i + 2], 16), int(panel[i : i + 2], 16)) for i in (1, 3, 5))
    return "#" + "".join(f"{round(0.14 * a + 0.86 * p):02x}" for a, p in pairs)


def unreadable_pairs(colors: dict[str, str]) -> list[str]:
    surfaces = (colors["panel"], _tint(colors["accent"], colors["panel"]))
    return [k for k in ("text", "link") if min(contrast(colors[k], s) for s in surfaces) < MIN_CONTRAST]


def on_color(color: str) -> str:
    return max(("#000000", "#ffffff"), key=lambda c: contrast(c, color))


def theme_css(style: dict) -> str:
    """Stylesheet eines Profils: nur CSS-Variablen aus geprüften Hex-Werten."""
    colors = effective_colors(style)
    lines = [f"--p-{key}:{colors[key]};" for key in COLOR_KEYS]
    lines.append(f"--p-on-accent:{on_color(colors['accent'])};")
    return ":root{" + "".join(lines) + "}\n"


def body_classes(style: dict) -> str:
    pattern = style.get("pattern") if style.get("pattern") in PATTERNS else "none"
    font = style.get("font") if style.get("font") in FONTS else "verdana"
    return f"profile pattern-{pattern} font-{font}"


def name_class(style: dict) -> str:
    effect = style.get("name_effect")
    return f"fx-{effect if effect in NAME_EFFECTS else 'none'}"
