"""Vertrag zwischen Web-Dienst und Medien-Worker.

Nur Standardbibliothek: Beide Images laden dieses Modul, und keines soll dafür
Abhängigkeiten des anderen brauchen. Ein Auftrag besteht ausschließlich aus
Enums, Ganzzahlen und Hex-Farben. Freitext, Pfade, URLs und Dateinamen kommen
im Format nicht vor. Beide Seiten prüfen unabhängig voneinander.
"""

from __future__ import annotations

import re
from typing import Any

JOB_VERSION = 1
MIB = 1024 * 1024

# --- Vorlagen ---------------------------------------------------------------
MOTIFS = ("coffee_cup", "sunset", "starfield", "hearts", "palm_beach", "disco", "robot", "checkerboard")
SCENES = ("starfield", "plasma", "equalizer", "bouncing_cup")
WAVEFORMS = ("sine", "square", "triangle", "sawtooth")

# --- Grenzen ----------------------------------------------------------------
IMAGE_MIN_SIDE, IMAGE_MAX_SIDE = 128, 1024
VIDEO_MIN_SECONDS, VIDEO_MAX_SECONDS = 1, 8
MUSIC_MAX_NOTES = 256
MUSIC_MAX_MS = 60_000
NOTE_MIN_PITCH, NOTE_MAX_PITCH = 21, 108
NOTE_MIN_MS, NOTE_MAX_MS = 30, 8_000
SEED_MAX = 9_999

UPLOAD_KINDS = ("image", "audio", "video")
UPLOAD_MAX_BYTES = {"image": 5 * MIB, "audio": 10 * MIB, "video": 20 * MIB}
UPLOAD_FORMATS = {
    "image": frozenset({"png", "jpeg", "gif", "webp"}),
    "audio": frozenset({"mp3", "wav", "ogg", "flac"}),
    "video": frozenset({"mp4", "webm"}),
}
UPLOAD_IMAGE_MAX_SIDE = 6_000
UPLOAD_IMAGE_MAX_PIXELS = 16_000_000
UPLOAD_AUDIO_MAX_SECONDS = 180
UPLOAD_VIDEO_MAX_SECONDS = 30
UPLOAD_VIDEO_MAX_SIDE = 1_920
UPLOAD_VIDEO_MAX_FPS = 60

# Feste Zielformate: Art -> (Magic-Name, Dateiendung, MIME-Typ)
OUTPUT = {
    "image": ("webp", "webp", "image/webp"),
    "audio": ("mp3", "mp3", "audio/mpeg"),
    "video": ("mp4", "mp4", "video/mp4"),
}
OUTPUT_MAX_BYTES = {"image": 4 * MIB, "audio": 6 * MIB, "video": 24 * MIB}

OPS = {
    "transcode_image": "image",
    "transcode_audio": "audio",
    "transcode_video": "video",
    "render_image": "image",
    "compose_music": "audio",
    "render_video": "video",
}

REJECT_CODES = (
    "invalid_job",
    "too_large",
    "unknown_format",
    "dimensions",
    "duration",
    "decode_failed",
    "timeout",
    "internal",
)

JOB_ID_RE = re.compile(r"[0-9a-f]{32}\Z")
COLOR_RE = re.compile(r"#[0-9a-f]{6}\Z")


class ContractError(ValueError):
    """Auftrag oder Ergebnis entspricht nicht dem Vertrag."""


def sniff(head: bytes) -> str | None:
    """Erkennt erlaubte Formate an den Magic Bytes. Alles andere ergibt None.

    SVG, HTML, Skripte, ZIP und ausführbare Dateien stehen bewusst nicht in der
    Liste. Dateiendung und Content-Type spielen keine Rolle.
    """
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if head.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    if head[:4] == b"RIFF" and head[8:12] == b"WAVE":
        return "wav"
    if head.startswith(b"OggS"):
        return "ogg"
    if head.startswith(b"fLaC"):
        return "flac"
    if head.startswith(b"ID3"):
        return "mp3"
    # MPEG-Audio-Frame, Layer III, gültige Bitrate und Abtastrate
    if len(head) >= 3 and head[0] == 0xFF and head[1] in (0xFB, 0xFA, 0xF3, 0xF2):
        if head[2] >> 4 not in (0x0, 0xF) and (head[2] >> 2) & 0x3 != 0x3:
            return "mp3"
    if head[4:8] == b"ftyp" and head[8:12] in _MP4_BRANDS:
        return "mp4"
    if head.startswith(b"\x1a\x45\xdf\xa3") and b"webm" in head[:64]:
        return "webm"
    return None


_MP4_BRANDS = frozenset({b"isom", b"iso2", b"iso4", b"iso5", b"iso6", b"mp41", b"mp42", b"avc1", b"M4V "})


def _exact_keys(value: Any, keys: set[str]) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != keys:
        raise ContractError("unexpected fields")
    return value


def _int(value: Any, low: int, high: int) -> int:
    if type(value) is not int or not low <= value <= high:
        raise ContractError("integer out of range")
    return value


def _enum(value: Any, allowed: tuple[str, ...] | frozenset[str]) -> str:
    if type(value) is not str or value not in allowed:
        raise ContractError("unknown enum value")
    return value


def _colors(value: Any) -> list[str]:
    if not isinstance(value, list) or len(value) != 3:
        raise ContractError("three colors required")
    for color in value:
        if type(color) is not str or not COLOR_RE.match(color):
            raise ContractError("invalid color")
    return value


def parse_job(raw: Any) -> tuple[str, dict[str, Any]]:
    """Validiert einen Auftrag vollständig und liefert (op, params)."""
    job = _exact_keys(raw, {"v", "op", "params"})
    if type(job["v"]) is not int or job["v"] != JOB_VERSION:
        raise ContractError("unsupported version")
    op = _enum(job["op"], tuple(OPS))
    p = job["params"]
    if op.startswith("transcode_"):
        _exact_keys(p, set())
    elif op == "render_image":
        _exact_keys(p, {"motif", "colors", "width", "height", "seed"})
        _enum(p["motif"], MOTIFS)
        _colors(p["colors"])
        _int(p["width"], IMAGE_MIN_SIDE, IMAGE_MAX_SIDE)
        _int(p["height"], IMAGE_MIN_SIDE, IMAGE_MAX_SIDE)
        _int(p["seed"], 0, SEED_MAX)
    elif op == "render_video":
        _exact_keys(p, {"scene", "colors", "seconds", "seed"})
        _enum(p["scene"], SCENES)
        _colors(p["colors"])
        _int(p["seconds"], VIDEO_MIN_SECONDS, VIDEO_MAX_SECONDS)
        _int(p["seed"], 0, SEED_MAX)
    else:
        _exact_keys(p, {"waveform", "notes"})
        _enum(p["waveform"], WAVEFORMS)
        notes = p["notes"]
        if not isinstance(notes, list) or not 1 <= len(notes) <= MUSIC_MAX_NOTES:
            raise ContractError("note count")
        for note in notes:
            _exact_keys(note, {"pitch", "start_ms", "duration_ms", "volume"})
            _int(note["pitch"], NOTE_MIN_PITCH, NOTE_MAX_PITCH)
            _int(note["duration_ms"], NOTE_MIN_MS, NOTE_MAX_MS)
            _int(note["volume"], 1, 100)
            start = _int(note["start_ms"], 0, MUSIC_MAX_MS)
            if start + note["duration_ms"] > MUSIC_MAX_MS:
                raise ContractError("music too long")
    return op, p


def parse_result(raw: Any) -> dict[str, Any]:
    """Validiert ein Worker-Ergebnis. Der Worker gilt als kompromittierbar."""
    if isinstance(raw, dict) and raw.get("status") == "rejected":
        _exact_keys(raw, {"v", "status", "code"})
        _int(raw["v"], JOB_VERSION, JOB_VERSION)
        _enum(raw["code"], REJECT_CODES)
        return raw
    _exact_keys(raw, {"v", "status", "width", "height", "duration_ms"})
    _int(raw["v"], JOB_VERSION, JOB_VERSION)
    _enum(raw["status"], ("ok",))
    _int(raw["width"], 0, 4096)
    _int(raw["height"], 0, 4096)
    _int(raw["duration_ms"], 0, 200_000)
    return raw
