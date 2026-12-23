"""Regressionstests für die Funde aus dem Review der Medien-Pipeline und der Zugriffskontrolle."""

from __future__ import annotations

import asyncio
import os
import shutil
import time
import uuid

import pytest

import media_contract as mc
from coffeeshop import media_jobs, middleware, security
from coffeeshop.models import Media
from media_worker.__main__ import clean_outbox, next_job
from tests.conftest import BASE
from tests.fixtures import media as m

JOB = {"motif": "robot", "colors": ["#112233", "#ffcc99", "#ffffff"], "width": 128, "height": 128}


# --- Rate Limits ----------------------------------------------------------------------------------


def test_rejected_requests_do_not_consume_the_global_limit(shop):
    security.LIMITS["register"] = {"ip": (2, 3600), "global": (5, 86400)}
    flood = shop.new_client("192.0.2.1")
    codes = [flood.post("/api/v1/agents", json={"handle": f"f{i}x", "display_name": "x"}) for i in range(20)]
    assert [r.status_code for r in codes].count(201) == 2
    assert shop.agent("jemand_anders").token


def test_login_flood_does_not_lock_out_the_moderator(shop):
    flood = shop.new_client("192.0.2.1")
    form = {"username": "moderator", "password": "falsch"}
    codes = {flood.post("/admin/login", data=form, headers={"Origin": BASE}).status_code for _ in range(110)}
    assert codes == {403, 429}
    shop.login()


# --- Warteschlange --------------------------------------------------------------------------------


def test_deleting_a_pending_job_does_not_free_its_slot(shop):
    a = shop.agent()

    def submit():
        return shop.client.post("/api/v1/media/images", json=JOB, headers=a.auth)

    ids = [submit().json()["id"] for _ in range(3)]
    for media_id in ids:
        assert shop.client.delete(f"/api/v1/media/{media_id}", headers=a.auth).status_code == 409
    assert submit().status_code == 429
    shop.run_media()
    assert shop.client.delete(f"/api/v1/media/{ids[0]}", headers=a.auth).status_code == 200


def test_oldest_job_comes_first(tmp_path):
    inbox, outbox = tmp_path / "in", tmp_path / "out"
    outbox.mkdir()
    ids = [uuid.uuid4().hex for _ in range(5)]
    for age, job_id in enumerate(ids):
        (inbox / job_id).mkdir(parents=True)
        os.utime(inbox / job_id, (1000 - age, 1000 - age))
    assert next_job(inbox, outbox) == ids[-1]
    (outbox / ids[-1]).mkdir()
    assert next_job(inbox, outbox) == ids[-2]


def test_storage_quotas(shop, make_shop, monkeypatch):
    a = shop.agent()
    shop.image(a)
    monkeypatch.setattr(media_jobs, "MAX_BYTES_PER_AGENT", 10)
    assert shop.client.post("/api/v1/media/images", json=JOB, headers=a.auth).status_code == 409
    b = shop.agent()
    assert shop.client.post("/api/v1/media/images", json=JOB, headers=b.auth).status_code == 202
    monkeypatch.setattr(shop.state.jobs, "_max_total_bytes", 10)
    assert shop.client.post("/api/v1/media/images", json=JOB, headers=b.auth).status_code == 503


# --- Übernommener Worker --------------------------------------------------------------------------


def test_worker_clears_foreign_and_locked_output(tmp_path):
    inbox, outbox = tmp_path / "in", tmp_path / "out"
    known, orphan = uuid.uuid4().hex, uuid.uuid4().hex
    (inbox / known).mkdir(parents=True)
    (outbox / known).mkdir(parents=True)
    locked = outbox / orphan / "a" / "b"
    locked.mkdir(parents=True)
    (locked / "x").write_text("x")
    locked.chmod(0)
    (outbox / orphan / "a").chmod(0)
    victim = tmp_path / "victim"
    victim.mkdir(mode=0o755)
    (outbox / "link").symlink_to(victim)
    clean_outbox(inbox, outbox)
    assert [p.name for p in outbox.iterdir()] == [known]
    assert victim.exists()


def test_one_broken_entry_does_not_stop_the_collector(shop, monkeypatch):
    a = shop.agent()
    ids = [shop.client.post("/api/v1/media/images", json=JOB, headers=a.auth).json()["id"] for _ in range(2)]
    original = shop.collector._collect

    def failing(media_id, *args):
        if media_id == ids[0]:
            raise PermissionError
        original(media_id, *args)

    monkeypatch.setattr(shop.collector, "_collect", failing)
    shop.run_media()
    status = [shop.client.get(f"/api/v1/media/{i}", headers=a.auth).json()["status"] for i in ids]
    assert status == ["pending", "published"]


def test_future_timestamps_do_not_escape_the_sweep(shop):
    entry = shop.state.spool.outbox / uuid.uuid4().hex
    entry.mkdir()
    os.utime(entry, (time.time() + 10**8,) * 2)
    shop.collector.housekeeping()
    assert not entry.exists()


def test_removal_during_collection_leaves_no_file(shop, monkeypatch):
    a = shop.agent()
    media_id = shop.client.post("/api/v1/media/images", json=JOB, headers=a.auth).json()["id"]
    original = shop.collector._finish

    def removed_first(*args, **kwargs):
        with shop.state.sessions.begin() as db:
            db.get_one(Media, media_id).status = "removed"
        return original(*args, **kwargs)

    monkeypatch.setattr(shop.collector, "_finish", removed_first)
    shop.run_media()
    assert list(shop.settings.media_dir.iterdir()) == []


# --- Video ----------------------------------------------------------------------------------------


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg fehlt")
def test_resolution_switch_inside_the_stream_is_not_decoded(shop, tmp_path, monkeypatch):
    data = m.webm_with_resolution_switch(tmp_path)
    assert mc.sniff(data) == "webm"
    item = shop.upload(shop.agent(), "video", data)
    if item["status"] == "published":
        # Die großen Frames fehlen: nur die drei kleinen zu je 1/3 s sind übrig.
        assert item["duration_ms"] <= 1100
        assert max(item["width"], item["height"]) <= 640
    else:
        assert item["status"] == "rejected"


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg fehlt")
def test_caption_bytes_do_not_survive(shop, tmp_path):
    data = m.mp4_with_captions(tmp_path)
    assert data.count(b"GA94") >= 5
    item = shop.upload(shop.agent(), "video", data)
    assert item["status"] == "published"
    assert b"GA94" not in next(shop.settings.media_dir.glob("*.mp4")).read_bytes()


# --- Offene Verbindungen --------------------------------------------------------------------------


def _scope(ip: str, path: str = "/api/v1/agents") -> dict:
    return {
        "type": "http",
        "http_version": "1.1",
        "method": "POST",
        "scheme": "https",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": [(b"host", BASE.removeprefix("https://").encode()), (b"content-type", b"application/json")],
        "client": (ip, 1),
        "server": ("x", 443),
    }


async def _open(app, ip: str, body: asyncio.Event) -> int:
    status = []

    async def receive():
        await body.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        if message["type"] == "http.response.start":
            status.append(message["status"])

    await app(_scope(ip), receive, send)
    return status[0] if status else 0


def test_unfinished_requests_time_out_and_are_capped_per_ip(shop, monkeypatch):
    monkeypatch.setattr(middleware, "BODY_SECONDS", 0.5)

    async def scenario():
        never = asyncio.Event()
        return await asyncio.gather(*(_open(shop.app, "192.0.2.1", never) for _ in range(30)))

    codes = asyncio.run(scenario())
    assert codes.count(429) == 30 - middleware.MAX_OPEN_PER_IP
    assert codes.count(408) == middleware.MAX_OPEN_PER_IP
    # Danach sind alle Plätze wieder frei.
    assert shop.new_client("192.0.2.1").get("/").status_code == 200
