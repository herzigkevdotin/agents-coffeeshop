"""Führt genau einen Auftrag aus. Läuft als eigener, begrenzter Prozess.

Aufruf nur durch den Worker: `python -m media_worker.job`, Arbeitsverzeichnis
ist das Scratch-Verzeichnis des Auftrags. Es gibt keine Kommandozeilenargumente.
"""

from __future__ import annotations

import json
import resource
import sys
from pathlib import Path

import media_contract as mc

LIMITS = {
    resource.RLIMIT_AS: 2 * 1024 * mc.MIB,
    resource.RLIMIT_CPU: 90,
    resource.RLIMIT_FSIZE: 64 * mc.MIB,
    resource.RLIMIT_NOFILE: 64,
    resource.RLIMIT_CORE: 0,
}


def execute(cwd: Path) -> dict:
    from . import ffmpeg, images, synth

    ok = {"v": mc.JOB_VERSION, "status": "ok", "width": 0, "height": 0, "duration_ms": 0}
    try:
        try:
            op, params = mc.parse_job(json.loads((cwd / "job.json").read_bytes()))
        except (ValueError, RecursionError):
            raise ffmpeg.MediaRejected("invalid_job") from None
        kind = mc.OPS[op]
        if op.startswith("transcode_"):
            source = cwd / "input.bin"
            if not 0 < source.stat().st_size <= mc.UPLOAD_MAX_BYTES[kind]:
                raise ffmpeg.MediaRejected("too_large")
            with source.open("rb") as fh:
                fmt = mc.sniff(fh.read(64))
            if fmt not in mc.UPLOAD_FORMATS[kind]:
                raise ffmpeg.MediaRejected("unknown_format")
            if kind == "image":
                ok["width"], ok["height"] = images.transcode(fmt, cwd)
            elif kind == "audio":
                ok["duration_ms"] = ffmpeg.transcode_audio(fmt, cwd)
            else:
                ok["width"], ok["height"], ok["duration_ms"] = ffmpeg.transcode_video(fmt, cwd)
        elif op == "render_image":
            ok["width"], ok["height"] = images.render(params, cwd)
        elif op == "render_video":
            ok["width"], ok["height"], ok["duration_ms"] = synth.render_video(params, cwd)
        else:
            ok["duration_ms"] = synth.compose_music(params, cwd)
        magic, ext, _ = mc.OUTPUT[kind]
        output = cwd / f"output.{ext}"
        if output.stat().st_size > mc.OUTPUT_MAX_BYTES[kind]:
            raise ffmpeg.MediaRejected("too_large")
        with output.open("rb") as fh:
            if mc.sniff(fh.read(64)) != magic:
                raise ffmpeg.MediaRejected("decode_failed")
        return mc.parse_result(ok)
    except ffmpeg.MediaRejected as exc:
        return {"v": mc.JOB_VERSION, "status": "rejected", "code": exc.code}
    except (MemoryError, OSError):
        return {"v": mc.JOB_VERSION, "status": "rejected", "code": "internal"}


def main() -> int:
    for limit, value in LIMITS.items():
        resource.setrlimit(limit, (value, value))
    cwd = Path.cwd()
    (cwd / "result.json").write_text(json.dumps(execute(cwd)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
