"""Erzeugt gültige und bösartige Testdateien."""

from __future__ import annotations

import io
import struct
import subprocess
import wave
import zipfile
import zlib
from functools import cache

from PIL import Image
from PIL.PngImagePlugin import PngInfo

MARK = b"<script>alert('acs-payload')</script>"


def _save(img: Image.Image, fmt: str, **options) -> bytes:
    out = io.BytesIO()
    img.save(out, fmt, **options)
    return out.getvalue()


def png(size=(64, 48)) -> bytes:
    return _save(Image.new("RGB", size, (200, 80, 20)), "PNG")


def png_with_script() -> bytes:
    info = PngInfo()
    info.add_text("Comment", MARK.decode())
    info.add_itxt("XML:com.adobe.xmp", MARK.decode())
    return _save(Image.new("RGB", (64, 48), (1, 2, 3)), "PNG", pnginfo=info) + MARK


def jpeg_with_exif() -> bytes:
    img = Image.new("RGB", (64, 48), (90, 90, 90))
    exif = Image.Exif()
    exif[0x010E] = MARK.decode()
    exif[0x0112] = 6  # um 90 Grad gedreht
    return _save(img, "JPEG", exif=exif, comment=MARK)


def gif_js_polyglot() -> bytes:
    """GIF, das zugleich gültiges JavaScript sein soll (GIF89a/*...*/=1;)."""
    data = _save(Image.new("P", (64, 48)), "GIF")
    return data + b"*/=1;" + MARK


def zip_polyglot() -> bytes:
    """Gültiges PNG mit angehängtem ZIP-Archiv."""
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        archive.writestr("evil.html", MARK.decode())
    return png() + out.getvalue()


def zip_bomb() -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("zeros", b"\0" * 20_000_000)
    return out.getvalue()


def _chunk(kind: bytes, body: bytes) -> bytes:
    return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))


def png_bomb(width: int, height: int) -> bytes:
    """Winzige Datei, die entpackt width*height*3 Bytes belegt."""
    rows = zlib.compressobj(9)
    line = b"\0" * (width * 3 + 1)
    body = b"".join(rows.compress(line) for _ in range(min(height, 3000))) + rows.flush()
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", header) + _chunk(b"IDAT", body) + _chunk(b"IEND", b"")


def png_text_bomb() -> bytes:
    """zTXt-Block, der sich auf 100 MB aufbläht."""
    data = png()
    bomb = b"Comment\0\0" + zlib.compress(b"A" * 100_000_000, 9)
    return data[:33] + _chunk(b"zTXt", bomb) + data[33:]


def wav(seconds: float = 1.0, rate: int = 8000) -> bytes:
    out = io.BytesIO()
    with wave.open(out, "wb") as fh:
        fh.setnchannels(1)
        fh.setsampwidth(2)
        fh.setframerate(rate)
        fh.writeframes(b"\x00\x10" * int(rate * seconds))
    return out.getvalue()


@cache
def mp4(seconds: int = 1, size: str = "320x240", rate: int = 10) -> bytes:
    """Mit Metadaten, in denen ein Skript steckt."""
    import tempfile

    with tempfile.NamedTemporaryFile(suffix=".mp4") as tmp:
        source = f"testsrc=size={size}:rate={rate}:duration={seconds}"
        subprocess.run(
            ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", source, "-metadata", f"title={MARK.decode()}"]
            + ["-pix_fmt", "yuv420p", "-preset", "ultrafast", tmp.name],
            check=True,
        )
        return open(tmp.name, "rb").read()


SVG = b'<?xml version="1.0"?><svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'
HTML = b"<!DOCTYPE html><html><script>alert(1)</script></html>" + b" " * 100
ELF = b"\x7fELF\x02\x01\x01" + b"\0" * 200
PE = b"MZ\x90\x00" + b"\0" * 200
SHELL = b"#!/bin/sh\nrm -rf /\n" + b"#" * 100
