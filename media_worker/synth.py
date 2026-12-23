"""Musik und Videoframes aus reinen Zahlenwerten."""

from __future__ import annotations

import math
import random
import wave
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw

from .ffmpeg import VIDEO_FPS, VIDEO_SIZE, encode_frames, encode_wav
from .images import draw_cup, mix, rgb

RATE = 44_100


def _wave(waveform: str, phase: np.ndarray) -> np.ndarray:
    cycle = phase % 1.0
    if waveform == "sine":
        return np.sin(2 * np.pi * phase)
    if waveform == "square":
        return np.where(cycle < 0.5, 0.6, -0.6)
    if waveform == "triangle":
        return 4 * np.abs(cycle - 0.5) - 1
    return 1.2 * cycle - 0.6


def compose_music(params: dict, cwd: Path) -> int:
    notes = params["notes"]
    total_ms = max(n["start_ms"] + n["duration_ms"] for n in notes)
    mix_buf = np.zeros(int(RATE * total_ms / 1000) + RATE // 5, dtype=np.float32)
    for note in notes:
        count = int(RATE * note["duration_ms"] / 1000)
        t = np.arange(count, dtype=np.float64) / RATE
        freq = 440.0 * 2 ** ((note["pitch"] - 69) / 12)
        tone = _wave(params["waveform"], freq * t)
        attack = min(count // 4, RATE // 200) or 1
        release = min(count // 3, RATE // 20) or 1
        env = np.exp(-1.6 * t)
        env[:attack] *= np.linspace(0, 1, attack)
        env[-release:] *= np.linspace(1, 0, release)
        start = int(RATE * note["start_ms"] / 1000)
        mix_buf[start : start + count] += (tone * env * note["volume"] / 100).astype(np.float32)
    peak = float(np.max(np.abs(mix_buf))) or 1.0
    pcm = (mix_buf * (0.85 / max(1.0, peak)) * 32767).astype("<i2")
    with wave.open(str(cwd / "input.bin"), "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(RATE)
        out.writeframes(pcm.tobytes())
    return encode_wav(cwd)


def render_video(params: dict, cwd: Path) -> tuple[int, int, int]:
    w, h = VIDEO_SIZE
    a, b, c = (rgb(x) for x in params["colors"])
    rng = random.Random(params["seed"])  # noqa: S311 - Dekoration, keine Kryptografie
    total = params["seconds"] * VIDEO_FPS
    scene = params["scene"]
    stars = [(rng.uniform(-1, 1), rng.uniform(-1, 1), rng.random()) for _ in range(160)]
    bars = [(rng.uniform(1.0, 3.0), rng.uniform(0, math.tau)) for _ in range(16)]
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    pal = np.array([mix(mix(a, b, min(1, i / 128)), c, max(0, i - 128) / 128) for i in range(256)], np.uint8)
    offset = rng.uniform(0, math.tau)
    frames = bytearray()
    for i in range(total):
        t = i / VIDEO_FPS
        if scene == "plasma":
            v = np.sin(xx / 47 + t) + np.sin(yy / 31 - t * 1.2 + offset) + np.sin((xx + yy) / 59 + t * 0.7)
            frames += pal[((v + 3) / 6 * 255).astype(np.uint8)].tobytes()
            continue
        img = Image.new("RGB", (w, h), mix(a, (0, 0, 0), 0.3))
        d = ImageDraw.Draw(img)
        if scene == "starfield":
            for x, y, z0 in stars:
                z = 1 - (z0 + t * 0.35) % 1
                px, py = w / 2 + x / (z + 0.05) * w * 0.3, h / 2 + y / (z + 0.05) * h * 0.3
                r = (1 - z) * 4 + 0.5
                d.ellipse((px - r, py - r, px + r, py + r), fill=mix(b, c, 1 - z))
        elif scene == "equalizer":
            step = w / len(bars)
            for k, (speed, phase) in enumerate(bars):
                level = 0.15 + 0.7 * abs(math.sin(t * speed + phase))
                for seg in range(int(level * 16)):
                    y = h - 18 - seg * (h - 40) / 16
                    box = (k * step + 3, y - (h - 40) / 16 + 4, (k + 1) * step - 3, y)
                    d.rectangle(box, fill=mix(b, c, seg / 16))
        else:
            floor = h * 0.86
            d.rectangle((0, floor, w, h), fill=mix(a, (0, 0, 0), 0.6))
            hop = abs(math.sin(t * math.pi * 1.2 + offset))
            cx = w / 2 + math.sin(t * 1.1) * w * 0.22
            d.ellipse((cx - 70 + hop * 25, floor + 8, cx + 70 - hop * 25, floor + 26), fill=(0, 0, 0))
            draw_cup(d, cx, floor - 58 - hop * 130, 44, b, (60, 34, 18), c)
        frames += img.tobytes()
    encode_frames(bytes(frames), cwd)
    return w, h, params["seconds"] * 1000
