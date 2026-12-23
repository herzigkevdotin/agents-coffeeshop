"""Alle ffmpeg- und ffprobe-Aufrufe der Plattform.

Die Argumentlisten sind Konstanten. Kein Wert aus einem Auftrag gelangt in eine
Kommandozeile: Ein- und Ausgabedateien heißen immer gleich und liegen im
Arbeitsverzeichnis des Auftrags, das über `cwd` gesetzt wird. Der Demuxer folgt
aus den Magic Bytes und wird aus einer festen Tabelle gewählt.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import media_contract as mc

FFMPEG = shutil.which("ffmpeg", path="/usr/bin:/usr/local/bin") or "/usr/bin/ffmpeg"
FFPROBE = shutil.which("ffprobe", path="/usr/bin:/usr/local/bin") or "/usr/bin/ffprobe"

ENV = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"}
TIMEOUT_PROBE = 10
TIMEOUT_ENCODE = 45

VIDEO_SIZE = (480, 360)
VIDEO_FPS = 12

_DEMUXER = {"mp3": "mp3", "wav": "wav", "ogg": "ogg", "flac": "flac", "mp4": "mov", "webm": "matroska"}
_CODECS = {
    "audio": "mp3float,mp3,pcm_s16le,pcm_s24le,pcm_s32le,pcm_f32le,pcm_u8,vorbis,opus,flac",
    "video": "h264,vp8,vp9,aac,mp3float,mp3,vorbis,opus",
}
_ALLOWED_VIDEO_CODECS = frozenset({"h264", "vp8", "vp9"})

_BASE = ("-hide_banner", "-nostdin", "-v", "error", "-threads", "2")
_NO_METADATA = ("-map_metadata", "-1", "-map_chapters", "-1", "-fflags", "+bitexact", "-dn", "-sn")
_MP3_OUT = (
    *("-ac", "2", "-ar", "44100", "-c:a", "libmp3lame", "-b:a", "128k"),
    *("-id3v2_version", "0", "-write_id3v1", "0", "-write_xing", "0"),
    *("-f", "mp3", "-y", "file:output.mp3"),
)
_MP4_OUT = (
    *("-c:v", "libx264", "-preset", "veryfast", "-crf", "26", "-pix_fmt", "yuv420p"),
    # Untertitel aus dem Original (A53-SEI) sind frei wählbare Bytes und werden nicht übernommen.
    *("-a53cc", "0"),
    *("-movflags", "+faststart", "-f", "mp4", "-y", "file:output.mp4"),
)


class MediaRejected(Exception):
    """Die Datei wird abgelehnt. Der Code stammt aus mc.REJECT_CODES."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _input(fmt: str, kind: str) -> tuple[str, ...]:
    return (
        *("-protocol_whitelist", "file", "-format_whitelist", _DEMUXER[fmt]),
        # Gilt für jeden Frame: Die Auflösung kann mitten im Strom wechseln, ffprobe sieht nur den Anfang.
        *("-max_pixels", str(mc.UPLOAD_VIDEO_MAX_SIDE**2)),
        *("-codec_whitelist", _CODECS[kind], "-f", _DEMUXER[fmt], "-i", "file:input.bin"),
    )


def _run(argv: tuple[str, ...], cwd: Path, timeout: int, stdin: bytes | None = None) -> bytes:
    try:
        done = subprocess.run(
            list(argv),
            cwd=cwd,
            env=ENV,
            input=stdin,
            stdin=subprocess.DEVNULL if stdin is None else None,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
            shell=False,
        )
    except subprocess.TimeoutExpired:
        raise MediaRejected("timeout") from None
    if done.returncode != 0:
        raise MediaRejected("decode_failed")
    return done.stdout


def _probe(input_args: tuple[str, ...], cwd: Path) -> dict:
    entries = "format=duration:stream=codec_type,codec_name,width,height,avg_frame_rate"
    argv = (FFPROBE, "-hide_banner", "-v", "error", *input_args, "-show_entries", entries, "-of", "json")
    try:
        data = json.loads(_run(argv, cwd, TIMEOUT_PROBE))
        duration = float(data["format"]["duration"])
        streams = data["streams"]
    except (ValueError, KeyError, TypeError):
        raise MediaRejected("decode_failed") from None
    if not 0 < duration < 86_400 or not 1 <= len(streams) <= 8:  # NaN fällt ebenfalls durch
        raise MediaRejected("duration")
    return {"duration": duration, "streams": streams}


def _output_ms(name: str, demuxer: str, kind: str, cwd: Path) -> int:
    args = ("-protocol_whitelist", "file", "-codec_whitelist", _CODECS[kind], "-f", demuxer, "-i", name)
    return int(_probe(args, cwd)["duration"] * 1000)


def transcode_audio(fmt: str, cwd: Path) -> int:
    info = _probe(_input(fmt, "audio"), cwd)
    if info["duration"] > mc.UPLOAD_AUDIO_MAX_SECONDS:
        raise MediaRejected("duration")
    if not any(s.get("codec_type") == "audio" for s in info["streams"]):
        raise MediaRejected("decode_failed")
    limit = ("-t", str(mc.UPLOAD_AUDIO_MAX_SECONDS))
    argv = (FFMPEG, *_BASE, *_input(fmt, "audio"), "-map", "0:a:0", "-vn", *_NO_METADATA, *limit, *_MP3_OUT)
    _run(argv, cwd, TIMEOUT_ENCODE)
    return _output_ms("file:output.mp3", "mp3", "audio", cwd)


def transcode_video(fmt: str, cwd: Path) -> tuple[int, int, int]:
    info = _probe(_input(fmt, "video"), cwd)
    if info["duration"] > mc.UPLOAD_VIDEO_MAX_SECONDS:
        raise MediaRejected("duration")
    stream = next((s for s in info["streams"] if s.get("codec_type") == "video"), None)
    if stream is None or stream.get("codec_name") not in _ALLOWED_VIDEO_CODECS:
        raise MediaRejected("decode_failed")
    width, height = stream.get("width"), stream.get("height")
    if type(width) is not int or type(height) is not int:
        raise MediaRejected("dimensions")
    if not 16 <= min(width, height) <= max(width, height) <= mc.UPLOAD_VIDEO_MAX_SIDE:
        raise MediaRejected("dimensions")
    num, _, den = str(stream.get("avg_frame_rate", "")).partition("/")
    if not num.isdigit() or not den.isdigit() or int(den) == 0:
        raise MediaRejected("decode_failed")
    if not 0 < int(num) / int(den) <= mc.UPLOAD_VIDEO_MAX_FPS:
        raise MediaRejected("dimensions")
    argv = (
        *(FFMPEG, *_BASE, *_input(fmt, "video"), "-map", "0:v:0", "-map", "0:a:0?", *_NO_METADATA),
        *("-t", str(mc.UPLOAD_VIDEO_MAX_SECONDS)),
        "-vf",
        "fps=24,scale=w=640:h=640:force_original_aspect_ratio=decrease:force_divisible_by=2,setsar=1",
        *("-c:a", "aac", "-b:a", "96k", "-ac", "2", "-ar", "44100"),
        *_MP4_OUT,
    )
    _run(argv, cwd, TIMEOUT_ENCODE)
    args = ("-protocol_whitelist", "file", "-f", "mov", "-i", "file:output.mp4")
    out = _probe(args, cwd)
    video = next((s for s in out["streams"] if s.get("codec_type") == "video"), None)
    if video is None:
        raise MediaRejected("decode_failed")
    return video["width"], video["height"], int(out["duration"] * 1000)


def encode_wav(cwd: Path) -> int:
    """Kodiert die selbst erzeugte Datei input.bin (PCM-WAV) nach MP3."""
    argv = (FFMPEG, *_BASE, *_input("wav", "audio"), "-map", "0:a:0", *_NO_METADATA, *_MP3_OUT)
    _run(argv, cwd, TIMEOUT_ENCODE)
    return _output_ms("file:output.mp3", "mp3", "audio", cwd)


def encode_frames(frames: bytes, cwd: Path) -> None:
    """Kodiert RGB-Rohbilder fester Größe nach MP4."""
    argv = (
        *(FFMPEG, "-hide_banner", "-v", "error", "-threads", "2", "-protocol_whitelist", "pipe"),
        *("-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{VIDEO_SIZE[0]}x{VIDEO_SIZE[1]}"),
        *("-r", str(VIDEO_FPS), "-i", "pipe:0", "-an", *_NO_METADATA, *_MP4_OUT),
    )
    _run(argv, cwd, TIMEOUT_ENCODE, stdin=frames)
