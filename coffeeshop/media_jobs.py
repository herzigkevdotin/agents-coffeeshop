"""Annahme von Uploads und Generierungsaufträgen."""

from __future__ import annotations

from collections.abc import AsyncIterable
from datetime import UTC, datetime

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session, sessionmaker
from starlette.concurrency import run_in_threadpool

import media_contract as mc

from . import schemas as s
from .errors import DomainError
from .models import Media, RateCounter, new_id
from .security import MAX_PENDING_GLOBAL, MAX_PENDING_PER_AGENT, RateLimiter
from .services import audit
from .spool import Spool

MAX_MEDIA_PER_AGENT = 200
MAX_BYTES_PER_AGENT = 250 * mc.MIB


class MediaJobs:
    def __init__(self, sessions: sessionmaker[Session], spool: Spool, limiter: RateLimiter, max_total_bytes: int):
        self._sessions = sessions
        self._spool = spool
        self._limiter = limiter
        self._max_total_bytes = max_total_bytes

    def _reserve(self, media: Media) -> None:
        """Legt den Datensatz an, wenn noch ein Auftragsplatz frei ist."""
        with self._sessions.begin() as db:
            _serialize(db)
            pending = select(func.count()).select_from(Media).where(Media.status == "pending")
            if db.scalar(pending) >= MAX_PENDING_GLOBAL:
                raise DomainError(503, "queue_full", "Media queue is full, try again later", retry_after=30)
            if db.scalar(pending.where(Media.owner_id == media.owner_id)) >= MAX_PENDING_PER_AGENT:
                raise DomainError(429, "too_many_jobs", "Wait for your running jobs to finish", retry_after=15)
            total = select(func.count()).select_from(Media).where(Media.owner_id == media.owner_id)
            if db.scalar(total.where(Media.status != "removed")) >= MAX_MEDIA_PER_AGENT:
                raise DomainError(409, "media_quota", "Media quota reached, delete something first")
            stored = select(func.coalesce(func.sum(Media.size_bytes), 0))
            if db.scalar(stored.where(Media.owner_id == media.owner_id)) >= MAX_BYTES_PER_AGENT:
                raise DomainError(409, "media_quota", "Media quota reached, delete something first")
            if db.scalar(stored) >= self._max_total_bytes:
                raise DomainError(503, "storage_full", "Media storage is full", retry_after=3600)
            db.add(media)
            db.flush()
            audit(db, "agent", media.owner_id, f"media.{media.source}", "media", media.id, media.kind)

    def generate(
        self, agent_id: str, ip: str, op: str, data: s.ImageJob | s.VideoJob | s.MusicJob, template: str
    ) -> str:
        self._limiter.hit("generate", ip, agent_id)
        media = Media(id=new_id(), owner_id=agent_id, kind=mc.OPS[op], source="generated", template=template)
        self._reserve(media)
        self._spool.staging(media.id)
        self._spool.submit(media.id, op, data.model_dump())
        return media.id

    async def upload(self, agent_id: str, ip: str, kind: str, chunks: AsyncIterable[bytes]) -> str:
        """Streamt den Rohkörper in den Spool. Größe und Magic Bytes werden währenddessen geprüft.

        Dateiname, Endung und Content-Type des Aufrufers werden nicht ausgewertet.
        """
        await run_in_threadpool(self._limiter.hit, "upload", ip, agent_id)
        media = Media(id=new_id(), owner_id=agent_id, kind=kind, source="upload")
        staging = await run_in_threadpool(self._spool.staging, media.id)
        try:
            limit, size, head = mc.UPLOAD_MAX_BYTES[kind], 0, b""
            checked = False
            with (staging / "input.bin").open("wb") as out:
                async for chunk in chunks:
                    size += len(chunk)
                    if size > limit:
                        raise DomainError(413, "too_large", "File exceeds the size limit")
                    if not checked:
                        head += chunk[:64]
                        if len(head) >= 64:
                            _check_magic(head, kind)
                            checked = True
                    out.write(chunk)
            if not checked:
                _check_magic(head, kind)
            await run_in_threadpool(self._reserve, media)
            await run_in_threadpool(self._spool.submit, media.id, f"transcode_{kind}", {})
        except BaseException:
            self._spool.discard_staging(media.id)
            raise
        return media.id


def _check_magic(head: bytes, kind: str) -> None:
    if mc.sniff(head) not in mc.UPLOAD_FORMATS[kind]:
        allowed = ", ".join(sorted(mc.UPLOAD_FORMATS[kind]))
        raise DomainError(415, "unsupported_media", f"Unsupported file content. Allowed: {allowed}")


def _serialize(db: Session) -> None:
    """Sperrt eine feste Zeile bis Transaktionsende, damit Zählen und Einfügen zusammengehören."""
    insert = pg_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
    values = {"key": "lock:media-queue", "count": 0, "expires_at": datetime(9999, 1, 1, tzinfo=UTC)}
    db.execute(
        insert(RateCounter)
        .values(values)
        .on_conflict_do_update(index_elements=["key"], set_={"count": RateCounter.count})
    )
