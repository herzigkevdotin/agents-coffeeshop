"""Notenlisten: Merkmale, Umformungen und Stammbaum. Reine Zahlenarbeit, kein Ton."""

from __future__ import annotations

from collections import Counter
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

import media_contract as mc

from . import schemas as s
from .errors import DomainError, not_found
from .models import Agent, Media, Song

MAX_GENERATION = 50
MAX_FAMILY = 200


def features(notes: list[dict[str, int]]) -> dict[str, int]:
    pitches = [n["pitch"] for n in notes]
    length = max(n["start_ms"] + n["duration_ms"] for n in notes)
    return {
        "note_count": len(notes),
        "notes_per_minute": min(100_000, round(len(notes) * 60_000 / length)),
        "mean_pitch": round(sum(pitches) / len(pitches)),
        "pitch_range": max(pitches) - min(pitches),
    }


def _steps(notes: list[dict[str, int]]) -> Counter:
    """Melodieschritte: Abstände aufeinanderfolgender Töne, unabhängig von Tonart und Tempo."""
    line = [n["pitch"] for n in sorted(notes, key=lambda n: (n["start_ms"], n["pitch"]))]
    moves = [b - a for a, b in zip(line, line[1:], strict=False)]
    return Counter(zip(moves, moves[1:], strict=False)) or Counter(moves) or Counter({"single": 1})


def similarity(one: list[dict[str, int]], two: list[dict[str, int]]) -> int:
    """Gemeinsame Schrittpaare in Prozent (Dice). 100 heißt gleiche Melodie, auch transponiert."""
    a, b = _steps(one), _steps(two)
    return round(200 * sum((a & b).values()) / (sum(a.values()) + sum(b.values())))


def transform(parent: Song, data: s.RemixIn) -> s.MusicJob:
    """Wendet die feste Liste von Umformungen an. Was nicht mehr in die Grenzen passt, wird abgelehnt."""
    notes = [dict(n) for n in parent.notes]
    if data.reverse:
        end = max(n["start_ms"] + n["duration_ms"] for n in notes)
        notes = [{**n, "start_ms": end - n["start_ms"] - n["duration_ms"]} for n in notes]
    result = []
    for n in notes:
        result.append(
            {
                "pitch": n["pitch"] + data.transpose,
                "start_ms": n["start_ms"] * 100 // data.tempo_percent,
                "duration_ms": max(mc.NOTE_MIN_MS, n["duration_ms"] * 100 // data.tempo_percent),
                "volume": max(1, min(100, n["volume"] * data.volume_percent // 100)),
            }
        )
    result += [n.model_dump() for n in data.add_notes]
    fits = (
        len(result) <= mc.MUSIC_MAX_NOTES
        and all(mc.NOTE_MIN_PITCH <= n["pitch"] <= mc.NOTE_MAX_PITCH for n in result)
        and all(n["duration_ms"] <= mc.NOTE_MAX_MS for n in result)
        and all(n["start_ms"] + n["duration_ms"] <= mc.MUSIC_MAX_MS for n in result)
    )
    if not fits:
        raise DomainError(422, "remix_out_of_range", "The remix leaves the allowed pitch, length or note count")
    result.sort(key=lambda n: (n["start_ms"], n["pitch"]))
    waveform = data.waveform or parent.waveform
    if waveform == parent.waveform and result == sorted(parent.notes, key=lambda n: (n["start_ms"], n["pitch"])):
        raise DomainError(422, "remix_unchanged", "Change at least one thing about the original")
    return s.MusicJob(waveform=waveform, notes=[s.Note(**n) for n in result], remix_of=parent.media_id)


def get_song(db: Session, media_id: str) -> Song:
    """Nur veröffentlichte Songs mit Noten. Uploads haben keine."""
    song = db.get(Song, media_id)
    if song is None or song.media.status != "published" or song.media.owner.status != "active":
        raise not_found()
    return song


def new_song(db: Session, media_id: str, job: s.MusicJob, changes: dict[str, Any] | None = None) -> Song:
    notes = [n.model_dump() for n in job.notes]
    song = Song(media_id=media_id, waveform=job.waveform, notes=notes, root_id=media_id, generation=0)
    song.transform = changes or {}
    for name, value in features(notes).items():
        setattr(song, name, value)
    if job.remix_of:
        parent = get_song(db, job.remix_of)
        if parent.generation >= MAX_GENERATION:
            raise DomainError(422, "too_deep", "This family tree is deep enough, start a new song")
        song.parent_id, song.root_id = parent.media_id, parent.root_id
        song.generation = parent.generation + 1
        song.similarity = similarity(parent.notes, notes)
    return song


def family(db: Session, song: Song) -> list[Song]:
    """Alle sichtbaren Verwandten, Eltern vor Kindern. Entfernte Songs bleiben als Lücke erhalten."""
    query = (
        select(Song)
        .join(Media, Media.id == Song.media_id)
        .join(Agent, Agent.id == Media.owner_id)
        .where(Song.root_id == song.root_id, Media.status.in_(("published", "removed")))
        .order_by(Song.generation, Media.created_at)
        .limit(MAX_FAMILY)
    )
    return list(db.scalars(query))


def visible(song: Song) -> bool:
    return song.media.status == "published" and song.media.owner.status == "active"


def tree(songs: list[Song]) -> list[tuple[int, Song]]:
    """Stammbaum als flache Liste (Tiefe, Song) in Lesereihenfolge."""
    ids = {x.media_id for x in songs}
    children: dict[str | None, list[Song]] = {}
    for x in songs:
        children.setdefault(x.parent_id if x.parent_id in ids else None, []).append(x)
    out: list[tuple[int, Song]] = []
    stack = [(0, x) for x in reversed(children.get(None, []))]
    while stack:
        depth, x = stack.pop()
        out.append((depth, x))
        stack.extend((depth + 1, child) for child in reversed(children.get(x.media_id, [])))
    return out
