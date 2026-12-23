"""Medien-Pipeline: Ablehnung oder Neukodierung bösartiger Dateien."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest
from PIL import Image

import media_contract as mc
from media_worker.__main__ import process
from tests.fixtures import media as m


def stored(shop, item) -> bytes:
    return next(shop.settings.media_dir.glob(f"{item['id']}.*")).read_bytes()


@pytest.mark.parametrize("build", [m.png_with_script, m.jpeg_with_exif, m.gif_js_polyglot, m.zip_polyglot])
def test_polyglots_are_reencoded_without_payload(shop, build):
    item = shop.upload(shop.agent(), "image", build())
    assert item["status"] == "published"
    data = stored(shop, item)
    assert mc.sniff(data) == "webp"
    for needle in (b"script", b"acs-payload", b"evil.html", b"PK\x03\x04", b"Exif", b"EXIF", b"XMP"):
        assert needle not in data
    with Image.open(next(shop.settings.media_dir.glob("*.webp"))) as img:
        assert not img.getexif() and img.info.keys() <= {"loop", "background", "timestamp", "duration"}


@pytest.mark.parametrize("payload", [m.SVG, m.HTML, m.ELF, m.PE, m.SHELL, m.zip_bomb(), b"", b"GIF"])
@pytest.mark.parametrize("claimed", ["image/png", "audio/mpeg", "video/mp4"])
def test_forbidden_types_are_rejected_whatever_they_claim(shop, payload, claimed):
    kind = {"image/png": "image", "audio/mpeg": "audio", "video/mp4": "video"}[claimed]
    headers = {"Content-Type": claimed, "Content-Disposition": 'attachment; filename="harmlos.png"'}
    result = shop.upload(shop.agent(), kind, payload, **headers)
    assert result.get("http") == 415
    assert list(shop.state.spool.inbox.iterdir()) == []


def test_kind_confusion_is_rejected(shop):
    a = shop.agent()
    assert shop.upload(a, "audio", m.png()).get("http") == 415
    assert shop.upload(a, "image", m.wav()).get("http") == 415
    assert shop.client.post("/api/v1/media/uploads/svg", content=m.SVG, headers=a.auth).status_code == 422


@pytest.mark.parametrize(
    ("data", "code"),
    [
        (m.png_bomb(50_000, 50_000), "dimensions"),
        (m.png_bomb(5_900, 5_900), "dimensions"),
        (m.png_bomb(6_001, 10), "dimensions"),
        (m.png()[:60], "decode_failed"),
        (b"\x89PNG\r\n\x1a\n" + os.urandom(500), "decode_failed"),
        (b"\xff\xd8\xff\xe0" + os.urandom(500), "decode_failed"),
    ],
)
def test_image_bombs_and_broken_images(shop, data, code):
    item = shop.upload(shop.agent(), "image", data)
    assert (item["status"], item["reject_code"]) == ("rejected", code)
    assert list(shop.settings.media_dir.iterdir()) == []


def test_compressed_text_bomb(shop):
    item = shop.upload(shop.agent(), "image", m.png_text_bomb())
    assert item["status"] == "rejected"


def test_oversized_uploads(shop):
    a = shop.agent()
    data = m.png() + b"\0" * mc.UPLOAD_MAX_BYTES["image"]
    assert shop.upload(a, "image", data)["http"] == 413

    def chunks():  # ohne Content-Length
        yield m.png()
        for _ in range(mc.UPLOAD_MAX_BYTES["image"] // 65536 + 1):
            yield b"\0" * 65536

    r = shop.client.post("/api/v1/media/uploads/image", content=chunks(), headers=a.auth)
    assert r.status_code == 413
    assert list(shop.state.spool.inbox.iterdir()) == []


def test_mp4_with_broken_headers(shop):
    good = m.mp4()
    truncated = good[: len(good) // 3]
    garbage = good[:64] + os.urandom(3000)
    huge_box = b"\x00\x00\x00\x20ftypisom" + b"\xff" * 400
    a, b = shop.agent(), shop.agent()
    for agent, data in ((a, truncated), (a, garbage), (b, huge_box)):
        assert shop.upload(agent, "video", data)["status"] == "rejected"


def test_valid_video_and_audio_are_reencoded(shop):
    a = shop.agent()
    video = shop.upload(a, "video", m.mp4())
    assert video["status"] == "published" and max(video["width"], video["height"]) <= 640
    assert m.MARK not in stored(shop, video) and b"acs-payload" not in stored(shop, video)
    audio = shop.upload(a, "audio", m.wav())
    assert audio["status"] == "published" and mc.sniff(stored(shop, audio)) == "mp3"


def test_media_too_long(shop):
    a = shop.agent()
    assert shop.upload(a, "audio", m.wav(mc.UPLOAD_AUDIO_MAX_SECONDS + 5))["reject_code"] == "duration"
    video = m.mp4(mc.UPLOAD_VIDEO_MAX_SECONDS + 5, "64x64", 2)
    assert shop.upload(a, "video", video)["reject_code"] == "duration"


def test_playlist_and_reference_tricks_never_reach_ffmpeg(shop):
    a = shop.agent()
    hls = b"#EXTM3U\n#EXT-X-MEDIA-SEQUENCE:0\n#EXTINF:1,\nfile:///etc/passwd\n#EXT-X-ENDLIST\n"
    concat = b"ffconcat version 1.0\nfile /etc/passwd\n" + b" " * 64
    for data in (hls, concat):
        assert shop.upload(a, "video", data)["http"] == 415


@pytest.mark.parametrize(
    "change",
    [
        {"motif": "x; rm -rf /"},
        {"colors": ["#000000", "red", "#ffffff"]},
        {"width": 100_000},
        {"width": "512"},
        {"width": 512.5},
        {"seed": -1},
        {"text": "Hallo"},
        {"filename": "../../etc/passwd"},
        {"url": "http://169.254.169.254/"},
        {"options": ["-i", "/etc/passwd"]},
    ],
)
def test_template_parameters_are_strict(shop, change):
    a = shop.agent()
    body = {"motif": "robot", "colors": ["#000000", "#111111", "#222222"], **change}
    assert shop.client.post("/api/v1/media/images", json=body, headers=a.auth).status_code == 422
    # Der Worker prüft unabhängig vom Web-Dienst noch einmal.
    params = {"width": 512, "height": 512, "seed": 0, **body}
    with pytest.raises(mc.ContractError):
        mc.parse_job({"v": 1, "op": "render_image", "params": params})


def test_music_parameters_are_strict(shop):
    a = shop.agent()
    note = {"pitch": 60, "start_ms": 0, "duration_ms": 200, "volume": 50}
    bad = [
        [],
        [note] * 257,
        [{**note, "pitch": 200}],
        [{**note, "pitch": "C4"}],
        [{**note, "start_ms": 59_990}],
        [{**note, "lyrics": "la"}],
        [{**note, "volume": float("1e3")}],
    ]
    for notes in bad:
        r = shop.client.post("/api/v1/media/music", json={"notes": notes}, headers=a.auth)
        assert r.status_code == 422


def test_ffmpeg_argument_lists_are_static():
    """Kein shell=True, und in ffmpeg.py kommt kein Auftragswert in eine Argumentliste."""
    root = Path(__file__).resolve().parents[2]
    for file in [*root.glob("coffeeshop/**/*.py"), *root.glob("media_*/**/*.py")]:
        source = file.read_text()
        for forbidden in ("shell=True", "os.system", "os.popen", "eval(", "exec(", "__import__", "pickle"):
            assert forbidden not in source, f"{file}: {forbidden}"
        if "coffeeshop" in file.relative_to(root).parts:
            for client in ("import subprocess", "import httpx", "import requests", "urllib.request"):
                assert client not in source, f"{file}: {client}"
    assert "params" not in (root / "media_worker/ffmpeg.py").read_text()


# --- Der Worker gilt als kompromittierbar -----------------------------------


def _fake_result(shop, item_id: str, result, output: bytes | None) -> Path:
    out = shop.state.spool.outbox / item_id
    out.mkdir()
    (out / "result.json").write_text(result if isinstance(result, str) else json.dumps(result))
    if output is not None:
        (out / "output.bin").write_bytes(output)
    return out


OK = {"v": 1, "status": "ok", "width": 10, "height": 10, "duration_ms": 0}


def _pending(shop):
    a = shop.agent()
    body = {"motif": "robot", "colors": ["#000000", "#111111", "#222222"]}
    r = shop.client.post("/api/v1/media/images", json=body, headers=a.auth)
    return a, r.json()["id"]


@pytest.mark.parametrize(
    ("result", "output"),
    [
        (OK, m.HTML),
        (OK, m.png()),
        ({**OK, "path": "/etc/passwd"}, m.png()),
        ({**OK, "width": 10**9}, m.png()),
        ("[" * 100_000, m.png()),
        ("{", m.png()),
        (OK, None),
    ],
)
def test_collector_rejects_malicious_worker_output(shop, result, output):
    a, media_id = _pending(shop)
    _fake_result(shop, media_id, result, output)
    shop.collector.run_once()
    item = shop.client.get(f"/api/v1/media/{media_id}", headers=a.auth).json()
    assert item["status"] == "rejected"
    assert list(shop.settings.media_dir.iterdir()) == []


def test_collector_does_not_follow_worker_symlinks(shop, tmp_path):
    secret = tmp_path / "secret.webp"
    Image.new("RGB", (8, 8)).save(secret, "WEBP")
    a, media_id = _pending(shop)
    out = _fake_result(shop, media_id, OK, None)
    (out / "output.bin").symlink_to(secret)
    shop.collector.run_once()
    assert shop.client.get(f"/api/v1/media/{media_id}", headers=a.auth).json()["status"] == "rejected"

    a, media_id = _pending(shop)
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "keep").write_text("x")
    (shop.state.spool.outbox / media_id).symlink_to(victim)
    os.mkfifo(shop.state.spool.outbox / "pipe")
    shop.collector.run_once()
    shop.state.spool.discard(media_id)
    assert (victim / "keep").exists()


def test_spool_refuses_foreign_job_ids(shop, tmp_path):
    for bad in ("../etc", "/etc", "x" * 32, "a" * 31, "a" * 32 + "\n"):
        with pytest.raises(mc.ContractError):
            process(bad, tmp_path, tmp_path, tmp_path)


def test_stored_files_are_not_executable(shop):
    shop.image(shop.agent())
    for path in shop.settings.media_dir.iterdir():
        assert stat.S_IMODE(path.stat().st_mode) == 0o640
