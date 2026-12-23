"""Collector: übernimmt Ergebnisse des Medien-Workers und räumt auf.

Eigener Prozess, damit der Web-Dienst den Medienspeicher nur lesen muss. Alles
aus dem Worker gilt als untrusted und wird vor der Übernahme erneut geprüft.
"""

from __future__ import annotations

import hashlib
import json
import os
import signal
import time
from datetime import timedelta
from pathlib import Path

from sqlalchemy import delete, select
from sqlalchemy.orm import Session, sessionmaker

import media_contract as mc

from .config import Settings
from .db import make_engine, make_sessionmaker, utcnow
from .game.engine import close_stale
from .logs import configure_logging, log
from .models import AdminSession, Media, RateCounter
from .options import Options
from .payments import refund, tidy
from .research import expire
from .services import audit
from .spool import Spool, media_path, read_untrusted, remove_entry

# Länger als die volle Warteschlange im schlechtesten Fall braucht (20 Aufträge zu je 75 s).
JOB_TIMEOUT = timedelta(minutes=30)


class Collector:
    def __init__(self, sessions: sessionmaker[Session], spool: Spool, media_dir: Path, options: Options):
        self._sessions = sessions
        self._spool = spool
        self._media_dir = media_dir.resolve()
        self._options = options
        sessions.configure(info={"options": options})

    def run_once(self) -> int:
        """Übernimmt alle fertigen Ergebnisse und liefert deren Anzahl."""
        done = 0
        with self._sessions() as db:
            pending = list(db.scalars(select(Media).where(Media.status == "pending")))
        for media in pending:
            try:
                done += self._visit(media)
            except Exception as exc:  # ein kaputter Eintrag hält die anderen nicht auf
                log("collector_error", media=media.id, error=type(exc).__name__)
        return done

    def _visit(self, media: Media) -> int:
        result_dir = self._spool.outbox / media.id
        if result_dir.is_dir() and not result_dir.is_symlink():
            self._collect(media.id, media.kind, result_dir)
            return 1
        if media.created_at < utcnow() - JOB_TIMEOUT:
            self._finish(media.id, reject="timeout")
            self._spool.discard(media.id)
        return 0

    def _collect(self, media_id: str, kind: str, result_dir: Path) -> None:
        magic, _, _ = mc.OUTPUT[kind]
        try:
            result = mc.parse_result(json.loads(read_untrusted(result_dir / "result.json", 4096)))
            if result["status"] == "rejected":
                self._finish(media_id, reject=result["code"])
            else:
                data = read_untrusted(result_dir / "output.bin", mc.OUTPUT_MAX_BYTES[kind])
                if mc.sniff(data[:64]) != magic:
                    raise mc.ContractError("output format")
                target = media_path(self._media_dir, media_id, kind)
                partial = target.with_suffix(".part")
                try:
                    partial.write_bytes(data)
                    os.chmod(partial, 0o640)
                    os.replace(partial, target)
                finally:
                    partial.unlink(missing_ok=True)
                if not self._finish(media_id, result=result, data=data):
                    # Inzwischen entfernt: Ohne Datenbankeintrag fände die Datei niemand mehr.
                    target.unlink(missing_ok=True)
        except (ValueError, OSError, RecursionError) as exc:
            log("collect_failed", media=media_id, error=type(exc).__name__)
            self._finish(media_id, reject="internal")
        self._spool.discard(media_id)

    def _finish(
        self, media_id: str, reject: str = "", result: dict | None = None, data: bytes | None = None
    ) -> bool:
        with self._sessions.begin() as db:
            media = db.get(Media, media_id, with_for_update={"of": Media})
            if media is None or media.status != "pending":
                return False
            if result is None or data is None:
                media.status, media.reject_code = "rejected", reject
                refund(db, media.id)
            else:
                held = media.source == "upload" and self._options["quarantine_uploads"]
                media.status = "quarantined" if held else "published"
                media.width, media.height = result["width"], result["height"]
                media.duration_ms = result["duration_ms"]
                media.size_bytes, media.sha256 = len(data), hashlib.sha256(data).hexdigest()
            audit(db, "system", "collector", f"media.{media.status}", "media", media.id, media.reject_code)
        return True

    def housekeeping(self) -> None:
        now = utcnow()
        with self._sessions.begin() as db:
            db.execute(delete(RateCounter).where(RateCounter.expires_at < now))
            db.execute(delete(AdminSession).where(AdminSession.expires_at < now))
            expire(db, self._options["research_days"])
            tidy(db)
            close_stale(db)
            gone = db.execute(
                select(Media.id, Media.kind).where(Media.status == "removed", Media.size_bytes > 0)
            ).all()
            for media_id, kind in gone:
                media_path(self._media_dir, media_id, kind).unlink(missing_ok=True)
                db.get_one(Media, media_id).size_bytes = 0
        self._sweep_spool()

    def _sweep_spool(self) -> None:
        """Entfernt verwaiste Aufträge, etwa nach einem abgebrochenen Upload."""
        now = time.time()
        max_age = 2 * JOB_TIMEOUT.total_seconds()
        for root in (self._spool.inbox, self._spool.outbox):
            for entry in root.iterdir():
                try:
                    # Der Worker kann Zeitstempel fälschen, auch in die Zukunft.
                    stale = not now - max_age < entry.lstat().st_mtime < now + 60
                except FileNotFoundError:
                    continue
                if stale:
                    remove_entry(entry)


def main() -> None:
    configure_logging("collector")
    settings = Settings.from_env()
    os.umask(0o007)
    sessions = make_sessionmaker(make_engine(settings.database_url))
    options = Options(sessions, settings)
    collector = Collector(sessions, Spool(settings.spool_dir), settings.media_dir, options)
    running = True

    def stop(*_: object) -> None:
        nonlocal running
        running = False

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    log("started")
    last_cleanup = 0.0
    while running:
        try:
            done = collector.run_once()
            if done:
                log("collected", count=done)
            if time.monotonic() - last_cleanup > 60 or last_cleanup == 0.0:
                collector.housekeeping()
                last_cleanup = time.monotonic()
        except Exception as exc:  # Dienst läuft weiter, nächster Versuch folgt
            log("collector_error", error=type(exc).__name__)
            time.sleep(2)
        time.sleep(0.5)
    log("stopped")


if __name__ == "__main__":
    main()
