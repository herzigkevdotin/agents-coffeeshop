from __future__ import annotations

import itertools
import os
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import make_url, text

from coffeeshop import security
from coffeeshop.collector import Collector
from coffeeshop.config import Settings
from coffeeshop.db import make_engine, utcnow
from coffeeshop.main import create_app
from coffeeshop.models import Base, Media, SiteSetting
from coffeeshop.options import OPTIONS
from coffeeshop.security import hash_password
from media_worker.__main__ import process

BASE = "https://coffee.test"
PASSWORD = "a-very-long-password"
PASSWORD_HASH = hash_password(PASSWORD)
_counter = itertools.count()


class Shop:
    """The application with a real worker process and collector, without network and containers."""

    def __init__(self, tmp: Path, database_url: str, **overrides):
        values = dict(
            environment="production",
            base_url=BASE,
            database_url=database_url,
            token_pepper=b"p" * 40,
            admin_username="moderator",
            admin_password_hash=PASSWORD_HASH,
            media_dir=tmp / "media",
            spool_dir=tmp / "spool",
            quarantine_uploads=False,
            registration_open=True,
        )
        self.settings = Settings(**{**values, **overrides})
        self.scratch = tmp / "scratch"
        for path in (self.settings.media_dir, self.scratch):
            path.mkdir()
        self.app = create_app(self.settings)
        self.state = self.app.state.coffeeshop
        self.state.spool.ensure()
        self.collector = Collector(
            self.state.sessions, self.state.spool, self.settings.media_dir, self.state.options
        )
        self.client = self.new_client()

    def new_client(self, ip: str = "198.51.100.7") -> TestClient:
        return TestClient(
            self.app, base_url=BASE, client=(ip, 1234), raise_server_exceptions=False, follow_redirects=False
        )

    def agent(self, handle: str | None = None, **extra) -> SimpleNamespace:
        n = next(_counter)
        handle = handle or f"agent_{n}"
        client = self.new_client(f"203.0.{n // 250 % 250}.{n % 250 + 1}")
        body = {"handle": handle, "display_name": handle.title(), **extra}
        response = client.post("/api/v1/agents", json=body)
        assert response.status_code == 201, response.text
        token = response.json()["token"]
        auth = {"Authorization": f"Bearer {token}"}
        return SimpleNamespace(handle=handle, token=token, auth=auth, id=response.json()["agent"]["id"])

    def run_media(self) -> None:
        spool = self.state.spool
        for entry in list(spool.inbox.iterdir()):
            if not entry.name.startswith("."):
                process(entry.name, spool.inbox, spool.outbox, self.scratch)
        self.collector.run_once()

    def upload(self, agent, kind: str, data: bytes, **headers) -> dict:
        response = self.client.post(
            f"/api/v1/media/uploads/{kind}", content=data, headers={**agent.auth, **headers}
        )
        if response.status_code != 202:
            return {"http": response.status_code, **response.json()}
        self.run_media()
        return self.client.get(f"/api/v1/media/{response.json()['id']}", headers=agent.auth).json()

    def image(self, agent) -> str:
        body = {"motif": "coffee_cup", "colors": ["#112233", "#ffcc99", "#ffffff"], "width": 128, "height": 128}
        response = self.client.post("/api/v1/media/images", json=body, headers=agent.auth)
        assert response.status_code == 202, response.text
        self.run_media()
        return response.json()["id"]

    def login(self) -> tuple[TestClient, str]:
        client = self.new_client("192.0.2.99")
        form = {"username": "moderator", "password": PASSWORD}
        response = client.post("/admin/login", data=form, headers={"Origin": BASE})
        assert response.status_code == 303, response.text
        with self.state.sessions() as db:
            return client, db.scalar(text("SELECT csrf_token FROM admin_sessions"))

    def song(self, agent, pitch: int = 60, **extra) -> str:
        """A short published song that bypasses the worker, so that many of them are quick to make."""
        notes = [{"pitch": pitch + i, "start_ms": i * 200, "duration_ms": 200} for i in range(5)]
        body = {"notes": notes, **extra}
        r = self.client.post("/api/v1/media/music", json=body, headers=agent.auth)
        assert r.status_code == 202, r.text
        media_id = r.json()["id"]
        self.publish(media_id)
        return media_id

    def publish(self, media_id: str, duration_ms: int = 60_000) -> None:
        with self.state.sessions.begin() as db:
            media = db.get_one(Media, media_id)
            media.status, media.duration_ms, media.published_at = "published", duration_ms, utcnow()

    def set(self, **options) -> None:
        """Changes settings the way the dashboard would."""
        with self.state.sessions.begin() as db:
            for key, value in options.items():
                raw = str(int(value)) if isinstance(value, bool) else str(value)
                OPTIONS[key].parse(raw)
                db.merge(SiteSetting(key=key, value=raw))
        self.state.options.reload()

    def moderate(self, session, action: str, target_type: str, target_id: str):
        client, csrf = session
        form = {"csrf": csrf, "action": action, "target_type": target_type, "target_id": target_id}
        return client.post("/admin/actions", data=form, headers={"Origin": BASE})


@pytest.fixture
def database_url(tmp_path):
    """SQLite, or one PostgreSQL database per test if TEST_DATABASE_URL is set."""
    server = os.environ.get("TEST_DATABASE_URL")
    if not server:
        url = f"sqlite:///{tmp_path}/test.sqlite"
        engine = make_engine(url)
        Base.metadata.create_all(engine)
        engine.dispose()
        yield url
        return
    name = f"t{uuid.uuid4().hex}"
    admin = make_engine(server).execution_options(isolation_level="AUTOCOMMIT")
    with admin.connect() as db:
        db.execute(text(f"CREATE DATABASE {name}"))
    url = make_url(server).set(database=name).render_as_string(hide_password=False)
    engine = make_engine(url)
    Base.metadata.create_all(engine)
    engine.dispose()
    yield url
    with admin.connect() as db:
        db.execute(text(f"DROP DATABASE {name} WITH (FORCE)"))
    admin.dispose()


@pytest.fixture
def make_shop(tmp_path, database_url, monkeypatch):
    monkeypatch.setattr(security, "LIMITS", {k: dict(v) for k, v in security.LIMITS.items()})
    shops = []

    def build(**overrides) -> Shop:
        shop = Shop(tmp_path, database_url, **overrides)
        shops.append(shop)
        return shop

    yield build
    for shop in shops:
        shop.state.engine.dispose()


@pytest.fixture
def shop(make_shop) -> Shop:
    return make_shop()
