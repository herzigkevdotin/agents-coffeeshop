"""Bilder: Neukodierung von Uploads und Rendern der Vorlagen."""

from __future__ import annotations

import math
import random
import warnings
from collections.abc import Callable
from pathlib import Path

from PIL import Image, ImageDraw, ImageOps

import media_contract as mc

from .ffmpeg import MediaRejected

Image.MAX_IMAGE_PIXELS = mc.UPLOAD_IMAGE_MAX_PIXELS
warnings.simplefilter("error", Image.DecompressionBombWarning)

RGB = tuple[int, int, int]
_PIL_FORMAT = {"png": "PNG", "jpeg": "JPEG", "gif": "GIF", "webp": "WEBP"}
_DISPLAY_MAX = 1280


def _save(img: Image.Image, cwd: Path) -> tuple[int, int]:
    # Neue Bildfläche, damit weder EXIF noch ICC oder Textblöcke mitwandern.
    clean = Image.new("RGB", img.size)
    clean.paste(img)
    clean.save(cwd / "output.webp", "WEBP", quality=85, method=4)
    return clean.size


def transcode(fmt: str, cwd: Path) -> tuple[int, int]:
    try:
        with Image.open(cwd / "input.bin", formats=[_PIL_FORMAT[fmt]]) as img:
            width, height = img.size  # bis hier ist nur der Header gelesen
            if not 1 <= min(width, height) <= max(width, height) <= mc.UPLOAD_IMAGE_MAX_SIDE:
                raise MediaRejected("dimensions")
            if width * height > mc.UPLOAD_IMAGE_MAX_PIXELS:
                raise MediaRejected("dimensions")
            img.seek(0)  # Animationen werden auf das erste Bild reduziert
            img.load()
            frame = ImageOps.exif_transpose(img)
            if frame.mode != "RGB":
                rgba = frame.convert("RGBA")
                frame = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
                frame.alpha_composite(rgba)
                frame = frame.convert("RGB")
            frame.thumbnail((_DISPLAY_MAX, _DISPLAY_MAX))
            return _save(frame, cwd)
    except MediaRejected:
        raise
    except (Image.DecompressionBombError, Image.DecompressionBombWarning):
        raise MediaRejected("dimensions") from None
    except Exception:  # Pillow wirft je nach Format sehr verschiedene Fehler: fail closed
        raise MediaRejected("decode_failed") from None


# --- Vorlagen ---------------------------------------------------------------


def rgb(color: str) -> RGB:
    return int(color[1:3], 16), int(color[3:5], 16), int(color[5:7], 16)


def mix(a: RGB, b: RGB, t: float) -> RGB:
    return tuple(round(x + (y - x) * t) for x, y in zip(a, b, strict=True))  # type: ignore[return-value]


def _gradient(size: tuple[int, int], top: RGB, bottom: RGB) -> Image.Image:
    strip = Image.new("RGB", (1, size[1]))
    for y in range(size[1]):
        strip.putpixel((0, y), mix(top, bottom, y / max(1, size[1] - 1)))
    return strip.resize(size)


def draw_cup(d: ImageDraw.ImageDraw, cx: float, cy: float, s: float, cup: RGB, coffee: RGB, steam: RGB) -> None:
    """Tasse mit Untertasse; s ist die halbe Tassenbreite."""
    d.ellipse((cx - 1.6 * s, cy + 0.85 * s, cx + 1.6 * s, cy + 1.35 * s), fill=mix(cup, (0, 0, 0), 0.25))
    d.ellipse((cx - 1.6 * s, cy + 0.78 * s, cx + 1.6 * s, cy + 1.25 * s), fill=cup)
    line = max(2, round(s * 0.18))
    d.ellipse((cx + 0.6 * s, cy - 0.35 * s, cx + 1.45 * s, cy + 0.5 * s), outline=cup, width=line)
    d.polygon(
        [(cx - s, cy - 0.5 * s), (cx + s, cy - 0.5 * s), (cx + 0.62 * s, cy + s), (cx - 0.62 * s, cy + s)],
        fill=cup,
    )
    d.ellipse((cx - 0.62 * s, cy + 0.8 * s, cx + 0.62 * s, cy + 1.12 * s), fill=mix(cup, (0, 0, 0), 0.12))
    d.ellipse((cx - s, cy - 0.75 * s, cx + s, cy - 0.25 * s), fill=mix(cup, (255, 255, 255), 0.35))
    d.ellipse((cx - 0.86 * s, cy - 0.67 * s, cx + 0.86 * s, cy - 0.31 * s), fill=coffee)
    for i in (-1, 0, 1):
        pts = [(cx + i * 0.45 * s + math.sin(k / 3) * 0.12 * s, cy - 0.95 * s - k * 0.07 * s) for k in range(14)]
        d.line(pts, fill=steam, width=max(2, round(s * 0.09)), joint="curve")


def _star(d: ImageDraw.ImageDraw, x: float, y: float, r: float, fill: RGB) -> None:
    pts = []
    for i in range(8):
        rad = r if i % 2 == 0 else r * 0.22
        pts.append((x + math.cos(i * math.pi / 4) * rad, y + math.sin(i * math.pi / 4) * rad))
    d.polygon(pts, fill=fill)


def _heart(d: ImageDraw.ImageDraw, x: float, y: float, r: float, fill: RGB) -> None:
    pts = []
    for i in range(48):
        t = i / 48 * math.tau
        px = 16 * math.sin(t) ** 3
        py = 13 * math.cos(t) - 5 * math.cos(2 * t) - 2 * math.cos(3 * t) - math.cos(4 * t)
        pts.append((x + px * r / 16, y - py * r / 16))
    d.polygon(pts, fill=fill)


Painter = Callable[[tuple[int, int], RGB, RGB, RGB, random.Random], Image.Image]


def _coffee_cup(size, a, b, c, rng):
    img = _gradient(size, a, mix(a, (0, 0, 0), 0.35))
    d = ImageDraw.Draw(img)
    w, h = size
    m = min(w, h)
    for _ in range(26):
        _star(d, rng.random() * w, rng.random() * h, m * rng.uniform(0.008, 0.03), mix(a, c, 0.55))
    draw_cup(d, w / 2, h * 0.56, m * 0.2, b, mix((60, 34, 18), a, 0.15), c)
    return img


def _sunset(size, a, b, c, rng):
    w, h = size
    img = _gradient(size, a, b)
    d = ImageDraw.Draw(img)
    r, cx, cy = min(w, h) * 0.27, w / 2, h * 0.52
    d.ellipse((cx - r, cy - r, cx + r, cy + r), fill=c)
    for i in range(6):  # Synthwave-Streifen in der Sonne
        y = cy + r * (0.05 + i * 0.16)
        d.rectangle((cx - r, y, cx + r, y + r * 0.02 * (i + 1.5)), fill=mix(a, b, min(1, y / h)))
    horizon = h * 0.7
    d.rectangle((0, horizon, w, h), fill=mix(a, (0, 0, 0), 0.55))
    lw = max(1, min(w, h) // 220)
    for i in range(-12, 13):
        d.line((w / 2 + i * w * 0.05, horizon, w / 2 + i * w * 0.26, h), fill=c, width=lw)
    for i in range(7):
        y = horizon + (h - horizon) * (i / 6) ** 1.8
        d.line((0, y, w, y), fill=c, width=lw)
    for _ in range(18):
        _star(d, rng.random() * w, rng.random() * h * 0.3, min(w, h) * 0.008, mix(b, (255, 255, 255), 0.7))
    return img


def _starfield(size, a, b, c, rng):
    w, h = size
    img = _gradient(size, mix(a, (0, 0, 0), 0.4), a)
    d = ImageDraw.Draw(img)
    for _ in range(150):
        x, y, r = rng.random() * w, rng.random() * h, rng.uniform(0.6, 2.2)
        d.ellipse((x - r, y - r, x + r, y + r), fill=mix(a, (255, 255, 255), rng.uniform(0.4, 0.95)))
    for i in range(16):
        _star(d, rng.random() * w, rng.random() * h, min(w, h) * rng.uniform(0.02, 0.08), b if i % 2 else c)
    return img


def _hearts(size, a, b, c, rng):
    w, h = size
    img = _gradient(size, a, mix(a, (255, 255, 255), 0.3))
    d = ImageDraw.Draw(img)
    for i in range(22):
        color = mix(b if i % 2 else c, a, rng.uniform(0, 0.45))
        _heart(d, rng.random() * w, rng.random() * h, min(w, h) * rng.uniform(0.03, 0.09), color)
    _heart(d, w / 2, h / 2, min(w, h) * 0.3, mix(c, (0, 0, 0), 0.2))
    _heart(d, w / 2, h / 2, min(w, h) * 0.27, c)
    return img


def _palm_beach(size, a, b, c, rng):
    w, h = size
    img = _gradient(size, a, b)
    d = ImageDraw.Draw(img)
    r = min(w, h) * 0.13
    d.ellipse((w * 0.7 - r, h * 0.36 - r, w * 0.7 + r, h * 0.36 + r), fill=c)
    d.rectangle((0, h * 0.62, w, h), fill=mix(a, (0, 0, 0), 0.3))
    for _ in range(40):
        x, y = rng.random() * w, h * rng.uniform(0.63, 0.8)
        d.line((x, y, x + w * 0.05, y), fill=mix(b, (255, 255, 255), 0.35), width=2)
    d.ellipse((-w * 0.3, h * 0.78, w * 1.3, h * 1.5), fill=mix(c, (240, 215, 165), 0.55))
    dark = mix(a, (0, 0, 0), 0.75)
    for bx, tx, ty in ((0.2, 0.3, 0.3), (0.32, 0.22, 0.42)):
        base, top = (w * bx, h * 0.88), (w * tx, h * ty)
        d.line((base, top), fill=dark, width=max(3, round(min(w, h) * 0.022)))
        for k in range(7):
            ang = math.pi * (0.95 + k * 0.185)
            tip = (top[0] + math.cos(ang) * w * 0.17, top[1] + math.sin(ang) * h * 0.09 + h * 0.055)
            mid = (top[0] + math.cos(ang) * w * 0.1, top[1] + math.sin(ang) * h * 0.13)
            low = (mid[0], mid[1] + h * 0.035)
            d.polygon([top, mid, tip, low], fill=dark)
    return img


def _disco(size, a, b, c, rng):
    w, h = size
    img = Image.new("RGB", size, mix(a, (0, 0, 0), 0.5))
    d = ImageDraw.Draw(img)
    cx, cy, r = w / 2, h * 0.42, min(w, h) * 0.26
    for i in range(12):
        ang = i / 12 * math.tau + 0.1
        far = max(w, h) * 1.2
        pts = [(cx, cy)]
        pts += [(cx + math.cos(ang + o) * far, cy + math.sin(ang + o) * far) for o in (-0.07, 0.07)]
        d.polygon(pts, fill=mix(a, b if i % 2 else c, 0.35))
    d.line((cx, 0, cx, cy), fill=(210, 210, 210), width=3)
    d.ellipse((cx - r, cy - r, cx + r, cy + r), fill=mix(b, (0, 0, 0), 0.5))
    rows = 11
    for row in range(rows):
        lat0, lat1 = (math.pi * (row + k) / rows - math.pi / 2 for k in (0.08, 0.92))
        half = math.cos((lat0 + lat1) / 2) * r
        cols = max(3, round(half / r * 14))
        for col in range(cols):
            x0, x1 = (math.sin((col + k) / cols * math.pi - math.pi / 2) * half for k in (0.06, 0.94))
            tile = mix(rng.choice((b, c)), (255, 255, 255), rng.uniform(0.05, 0.8))
            d.rectangle((cx + x0, cy + math.sin(lat0) * r, cx + x1, cy + math.sin(lat1) * r), fill=tile)
    for _ in range(9):
        _star(d, rng.random() * w, rng.random() * h, min(w, h) * rng.uniform(0.015, 0.05), (255, 255, 255))
    return img


def _robot(size, a, b, c, rng):
    w, h = size
    img = _gradient(size, a, mix(a, (0, 0, 0), 0.3))
    d = ImageDraw.Draw(img)
    s, cx, cy = min(w, h) * 0.3, w / 2, h * 0.47
    dark = mix(b, (0, 0, 0), 0.45)
    d.line((cx, cy - s, cx, cy - s * 1.32), fill=dark, width=max(3, round(s * 0.06)))
    d.ellipse((cx - s * 0.12, cy - s * 1.5, cx + s * 0.12, cy - s * 1.26), fill=c)
    d.rounded_rectangle((cx - s * 1.2, cy - s * 0.35, cx + s * 1.2, cy + s * 0.25), s * 0.12, fill=dark)
    d.rounded_rectangle((cx - s, cy - s * 0.9, cx + s, cy + s * 0.75), s * 0.25, fill=b)
    d.rounded_rectangle((cx - s * 0.8, cy - s * 0.65, cx + s * 0.8, cy + s * 0.5), s * 0.18, fill=dark)
    wink = rng.random() < 0.35
    for i, x in enumerate((cx - s * 0.36, cx + s * 0.36)):
        if wink and i:
            d.line((x - s * 0.17, cy - s * 0.2, x + s * 0.17, cy - s * 0.2), fill=c, width=round(s * 0.07))
        else:
            d.ellipse((x - s * 0.17, cy - s * 0.37, x + s * 0.17, cy - s * 0.03), fill=c)
            d.ellipse((x - s * 0.06, cy - s * 0.3, x + s * 0.05, cy - s * 0.19), fill=(255, 255, 255))
    smile = rng.uniform(0.12, 0.26)
    box = (cx - s * 0.32, cy + s * (0.2 - smile), cx + s * 0.32, cy + s * (0.2 + smile * 0.7))
    d.arc(box, 10, 170, fill=c, width=max(3, round(s * 0.06)))
    body_top = cy + s * 0.9
    d.rounded_rectangle((cx - s * 0.75, body_top, cx + s * 0.75, h + s), s * 0.2, fill=b)
    for i in range(3):
        x = cx + (i - 1) * s * 0.35
        d.ellipse((x - s * 0.08, body_top + s * 0.18, x + s * 0.08, body_top + s * 0.34), fill=c if i else a)
    return img


def _checkerboard(size, a, b, c, rng):
    w, h = size
    img = Image.new("RGB", size, a)
    d = ImageDraw.Draw(img)
    cell = min(w, h) / 8
    for row in range(math.ceil(h / cell)):
        for col in range(math.ceil(w / cell)):
            if (row + col) % 2:
                d.rectangle((col * cell, row * cell, (col + 1) * cell, (row + 1) * cell), fill=b)
    for _ in range(5):
        _star(d, rng.random() * w, rng.random() * h, cell * rng.uniform(0.7, 1.7), c)
    return img


PAINTERS: dict[str, Painter] = {
    "coffee_cup": _coffee_cup,
    "sunset": _sunset,
    "starfield": _starfield,
    "hearts": _hearts,
    "palm_beach": _palm_beach,
    "disco": _disco,
    "robot": _robot,
    "checkerboard": _checkerboard,
}


def render(params: dict, cwd: Path) -> tuple[int, int]:
    width, height = params["width"], params["height"]
    a, b, c = (rgb(x) for x in params["colors"])
    rng = random.Random(params["seed"])  # noqa: S311 - Dekoration, keine Kryptografie
    big = PAINTERS[params["motif"]]((width * 2, height * 2), a, b, c, rng)
    return _save(big.resize((width, height), Image.Resampling.LANCZOS), cwd)
