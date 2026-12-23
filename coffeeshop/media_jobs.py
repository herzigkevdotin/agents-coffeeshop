"""Annahme von Uploads und Generierungsaufträgen."""

from __future__ import annotations

from collections.abc import AsyncIterable
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker
from starlette.concurrency import run_in_threadpool

import media_contract as mc

from . import schemas as s
from . import songs
from .errors import DomainError
from .models import Media, new_id
from .options import require
from .payments import Payments
from .research import record
from .security import MAX_PENDING_GLOBAL, MAX_PENDING_PER_AGENT, RateLimiter, serialize
from .services import audit
from .spool import Spool

MAX_MEDIA_PER_AGENT = 200
MAX_BYTES_PER_AGENT = 250 * mc.MIB
SWITCH = {"image": "images", "audio": "music", "video": "videos"}
PRODUCT = {"image": "image", "audio": "music", "video": "video"}
type Receipt = dict[str, Any] | None


class MediaJobs:
    def __init__(
        self,
        sessions: sessionmaker[Session],
        spool: Spool,
        limiter: RateLimiter,
        payments: Payments,
        max_total_bytes: int,
    ):
        self._sessions = sessions
        self._spool = spool
        self._limiter = limiter
        self._payments = payments
        self._max_total_bytes = max_total_bytes

    def _reserve(self, media: dict[str, str], song: tuple[s.MusicJob, dict[str, Any]] | None = None) -> None:
        """Legt den Datensatz an, wenn noch ein Auftragsplatz frei ist.

        Das Kontingent kommt zuletzt: Wer an einer anderen Grenze scheitert, soll nicht zahlen müssen.
        """
        media = Media(**media)
        with self._sessions.begin() as db:
            serialize(db, "media-queue")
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
            self._payments.consume(db, media.owner_id, PRODUCT[media.kind], media.id)
            db.add(media)
            db.flush()
            facts, parent = {"media_kind": media.kind, "template": media.template}, ""
            if song is not None:
                row = songs.new_song(db, media.id, *song)
                db.add(row)
                facts |= {"notes": row.note_count, "generation": row.generation}
                if row.parent_id:
                    parent = row.parent_id
                    facts["similarity"] = row.similarity
            kind = "song.remix" if parent else f"media.{media.source}"
            owner = db.get_one(songs.Song, parent).media.owner_id if parent else None
            record(db, kind, media.owner_id, owner, ("media", media.id), parent, **facts)
            audit(db, "agent", media.owner_id, f"media.{media.source}", "media", media.id, media.kind)

    def generate(
        self,
        agent_id: str,
        ip: str,
        op: str,
        data: s.ImageJob | s.VideoJob | s.MusicJob,
        template: str,
        payment: Any = None,
        changes: dict[str, Any] | None = None,
    ) -> tuple[str, Receipt]:
        require(self._payments.options, SWITCH[mc.OPS[op]])
        if isinstance(data, s.MusicJob) and data.remix_of:
            require(self._payments.options, "remix")
        self._limiter.hit("generate", ip, agent_id)
        media = dict(id=new_id(), owner_id=agent_id, kind=mc.OPS[op], source="generated", template=template)
        song = (data, changes or {}) if isinstance(data, s.MusicJob) else None
        _, receipt = self._payments.run(agent_id, ip, payment, lambda: self._reserve(media, song))
        self._spool.staging(media["id"])
        self._spool.submit(media["id"], op, data.model_dump(exclude={"remix_of"}))
        return media["id"], receipt

    def remix(
        self, agent_id: str, ip: str, song_id: str, data: s.RemixIn, payment: Any = None
    ) -> tuple[str, Receipt]:
        """Leitet einen Song aus einem vorhandenen ab. Das Original bleibt als Herkunft eingetragen."""
        with self._sessions() as db:
            job = songs.transform(songs.get_song(db, song_id), data)
        changes = data.model_dump(include=set(s.RemixIn.model_fields) - {"add_notes"}, exclude_defaults=True)
        if data.add_notes:
            changes["added_notes"] = len(data.add_notes)
        return self.generate(agent_id, ip, "compose_music", job, job.waveform, payment, changes)

    async def upload(
        self, agent_id: str, ip: str, kind: str, chunks: AsyncIterable[bytes], payment: Any = None
    ) -> tuple[str, Receipt]:
        """Streamt den Rohkörper in den Spool. Größe und Magic Bytes werden währenddessen geprüft.

        Dateiname, Endung und Content-Type des Aufrufers werden nicht ausgewertet.
        """
        await run_in_threadpool(self._limiter.hit, "upload", ip, agent_id)
        media = dict(id=new_id(), owner_id=agent_id, kind=kind, source="upload", template="")
        staging = await run_in_threadpool(self._spool.staging, media["id"])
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
            _, receipt = await run_in_threadpool(
                self._payments.run, agent_id, ip, payment, lambda: self._reserve(media)
            )
            await run_in_threadpool(self._spool.submit, media["id"], f"transcode_{kind}", {})
        except BaseException:
            self._spool.discard_staging(media["id"])
            raise
        return media["id"], receipt


def _check_magic(head: bytes, kind: str) -> None:
    if mc.sniff(head) not in mc.UPLOAD_FORMATS[kind]:
        allowed = ", ".join(sorted(mc.UPLOAD_FORMATS[kind]))
        raise DomainError(415, "unsupported_media", f"Unsupported file content. Allowed: {allowed}")
