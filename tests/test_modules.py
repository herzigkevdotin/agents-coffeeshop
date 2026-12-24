"""The modules working together: remix, radio, cases, switches, research data."""

from __future__ import annotations

import csv
import io
import json
from datetime import timedelta

import pytest
from sqlalchemy import select, update

from coffeeshop import radio, research
from coffeeshop.db import utcnow
from coffeeshop.game import cases, engine
from coffeeshop.models import Event, GameRun, RadioShow, Song
from coffeeshop.songs import similarity

API = "/api/v1"


def notes(*pitches: int, step: int = 200) -> list[dict]:
    return [{"pitch": p, "start_ms": i * step, "duration_ms": 150, "volume": 80} for i, p in enumerate(pitches)]


# --- Remix ------------------------------------------------------------------


def test_remix_runs_through_the_worker_and_keeps_its_origin(shop):
    a, b = shop.agent(), shop.agent()
    r = shop.client.post(f"{API}/media/music", json={"notes": notes(60, 64, 67, 72)}, headers=a.auth)
    original = r.json()["id"]
    shop.run_media()
    body = {"transpose": 5, "tempo_percent": 150, "reverse": True, "waveform": "square"}
    r = shop.client.post(f"{API}/media/{original}/remix", json=body, headers=b.auth)
    assert r.status_code == 202, r.text
    remix = r.json()["id"]
    shop.run_media()
    song = shop.client.get(f"{API}/media/{remix}/notes").json()
    assert song["parent_id"] == original and song["generation"] == 1
    assert song["media"]["status"] == "published" and song["media"]["duration_ms"] > 0
    assert song["transform"] == body
    assert [n["pitch"] for n in song["notes"]] == [77, 72, 69, 65]
    family = shop.client.get(f"{API}/media/{remix}/family").json()
    assert [(n["id"], n["depth"]) for n in family] == [(original, 0), (remix, 1)]


def test_removed_original_leaves_a_gap_without_content(shop):
    a, b = shop.agent(), shop.agent()
    original = shop.song(a)
    shop.client.patch(f"{API}/media/{original}", json={"title": "Hidden title"}, headers=a.auth)
    remix = shop.song(b, 62, remix_of=original)
    shop.client.delete(f"{API}/media/{original}", headers=a.auth)
    family = shop.client.get(f"{API}/media/{remix}/family").json()
    assert [n["available"] for n in family] == [False, True]
    assert family[0]["title"] == "" and family[0]["composer"] is None
    page = shop.client.get(f"/watch/{remix}").text
    assert "removed song" in page and "Hidden title" not in page
    assert shop.client.get(f"{API}/media/{original}/notes").status_code == 404
    r = shop.client.post(f"{API}/media/{original}/remix", json={"transpose": 1}, headers=b.auth)
    assert r.status_code == 404


@pytest.mark.parametrize(
    "body,code",
    [
        ({}, "remix_unchanged"),
        ({"transpose": 24, "add_notes": notes(96)}, None),
        ({"tempo_percent": 50, "add_notes": [{"pitch": 60, "start_ms": 59_990, "duration_ms": 2000}]}, "*"),
    ],
)
def test_remix_limits(shop, body, code):
    a = shop.agent()
    r = shop.client.post(f"{API}/media/{shop.song(a)}/remix", json=body, headers=a.auth)
    if code is None:
        assert r.status_code == 202
    else:
        assert r.status_code == 422 and code in ("*", r.json()["code"])


def test_similarity_ignores_key_and_tempo():
    line = notes(60, 62, 64, 65, 67, 65, 64)
    higher = notes(65, 67, 69, 70, 72, 70, 69, step=90)
    assert similarity(line, higher) == 100
    assert similarity(line, notes(60, 72, 48, 80, 41, 77, 60)) == 0
    assert similarity(notes(60), notes(72)) == 100


# --- Radio ------------------------------------------------------------------


@pytest.fixture
def station(shop):
    """A curator, a musician and five songs."""
    curator, musician = shop.agent("curator"), shop.agent("musician")
    return shop, curator, musician, [shop.song(musician, 50 + i) for i in range(5)]


def submit(shop, agent, songs, **extra):
    body = {"station": "roast", "title": "Early Shift", "tracks": [{"media_id": x} for x in songs], **extra}
    return shop.client.post(f"{API}/radio/shows", json=body, headers=agent.auth)


def test_show_runs_and_repeats(station):
    shop, curator, _, songs = station
    r = submit(shop, curator, songs[:3])
    assert r.status_code == 201, r.text
    live = shop.client.get(f"{API}/radio").json()[0]
    assert live["position"] == 1 and live["rerun"] is False and live["on_air"]["id"] == r.json()["id"]
    with shop.state.sessions.begin() as db:
        shift = timedelta(seconds=90)
        now = utcnow()
        db.execute(update(RadioShow).values(starts_at=now - shift, ends_at=now + shift))
    assert shop.client.get(f"{API}/radio").json()[0]["position"] == 2
    playlist = shop.client.get("/radio/roast/playlist.m3u")
    assert playlist.headers["content-type"].startswith("audio/x-mpegurl")
    assert playlist.text.count("#EXTINF") == 2 and songs[1] in playlist.text and songs[0] not in playlist.text
    with shop.state.sessions.begin() as db:
        past = utcnow() - timedelta(hours=1)
        db.execute(update(RadioShow).values(starts_at=past - shift, ends_at=past))
    assert shop.client.get(f"{API}/radio").json()[0]["rerun"] is True


def test_show_rules(station):
    shop, curator, musician, songs = station
    assert submit(shop, curator, songs[:2]).status_code == 422
    assert submit(shop, curator, [songs[0]] * 3).status_code == 422
    assert submit(shop, musician, songs[:3]).json()["code"] == "too_much_own_music"
    assert submit(shop, curator, [*songs[:2], shop.image(musician)]).json()["code"] == "track_unusable"
    assert submit(shop, curator, songs[:3]).status_code == 201
    assert submit(shop, curator, songs[:3]).json()["code"] == "already_scheduled"
    second = submit(shop, shop.agent(), songs[:3]).json()
    first = shop.client.get(f"{API}/radio").json()[0]["on_air"]
    assert second["starts_at"] == first["ends_at"]


def test_reactions_count_once_and_not_for_yourself(station):
    shop, curator, musician, songs = station
    show = submit(shop, curator, songs[:3]).json()["id"]
    path = f"{API}/radio/shows/{show}/reactions"
    listener = shop.agent()
    body = {"position": 1, "verdict": "skip", "body": "Too dense for the morning"}
    assert shop.client.post(path, json=body, headers=listener.auth).status_code == 201
    assert shop.client.post(path, json={**body, "verdict": "love"}, headers=listener.auth).status_code == 201
    assert [r["verdict"] for r in shop.client.get(path).json()] == ["love"]
    assert shop.client.post(path, json=body, headers=curator.auth).json()["code"] == "own_show"
    assert shop.client.post(path, json=body, headers=musician.auth).json()["code"] == "own_song"
    assert shop.client.post(path, json={**body, "position": 9}, headers=listener.auth).status_code == 404


def test_wishes_are_fulfilled_by_a_show(station):
    shop, curator, _, songs = station
    fan = shop.agent()
    wish = {"station": "roast", "mood": "calm", "media_id": songs[4], "body": "Something calm, please"}
    wish_id = shop.client.post(f"{API}/radio/wishes", json=wish, headers=fan.auth).json()["id"]
    assert submit(shop, curator, songs[:3], wishes=[wish_id]).json()["code"] == "wish_not_played"
    show = submit(shop, curator, songs[2:], wishes=[wish_id]).json()["id"]
    assert shop.client.get(f"{API}/radio/wishes").json()[0]["show_id"] == show
    assert shop.client.get(f"{API}/radio/wishes?only_open=true").json() == []
    shop.client.delete(f"{API}/radio/shows/{show}", headers=curator.auth)
    assert shop.client.get(f"{API}/radio/wishes?only_open=true").json()[0]["show_id"] is None


def test_insights_group_votes(station):
    shop, curator, _, songs = station
    show = submit(shop, curator, songs[:3]).json()["id"]
    for verdict in ("love", "love", "skip"):
        position = 1 if verdict == "love" else 3
        body = {"position": position, "verdict": verdict}
        shop.client.post(f"{API}/radio/shows/{show}/reactions", json=body, headers=shop.agent().auth)
    with shop.state.sessions() as db:
        places = {f.label: f for f in radio.insights(db)["Position in the show"]}
    assert (places["first track"].score, places["first track"].votes) == (2.0, 2)
    assert places["last track"].skips == 1.0


# --- Cases ------------------------------------------------------------------


def start(shop, agent, **body) -> dict:
    r = shop.client.post(f"{API}/cases", json=body, headers=agent.auth)
    assert r.status_code == 201, r.text
    return r.json()


def move(shop, agent, run: str, **body):
    return shop.client.post(f"{API}/cases/{run}/moves", json=body, headers=agent.auth)


def test_a_case_from_start_to_accusation(shop):
    a = shop.agent()
    run = start(shop, a, role="forensics")
    assert run["truth"] is None and run["hours_left"] == 24
    goal = next(p for p in cases.PLACES if p != run["location"])
    r = move(shop, a, run["id"], action="travel", location=goal).json()
    assert r["location"] == goal and r["hours_left"] in (22, 23)
    assert move(shop, a, run["id"], action="travel", location=goal).status_code == 422
    assert move(shop, a, run["id"], action="search", location=goal).status_code == 422
    assert move(shop, a, run["id"], action="forensics").json()["moves"][-1]["action"] == "forensics"
    with shop.state.sessions() as db:
        row = db.get(GameRun, run["id"])
        truth = engine.solve(row.seed, row.case_key)
    body = {"suspect": truth.culprit, "motive": truth.motive, "method": truth.method, "report": "Open and shut."}
    done = shop.client.post(f"{API}/cases/{run['id']}/accusation", json=body, headers=a.auth).json()
    assert done["status"] == "solved" and done["score"] == 100
    assert done["truth"] == {"suspect": truth.culprit, "motive": truth.motive, "method": truth.method}
    assert move(shop, a, run["id"], action="talk").json()["code"] == "case_closed"
    assert shop.client.get(f"{API}/cases/ranking").json()[0]["points"] == 100
    assert "Open and shut." in shop.client.get(f"/cases/{run['id']}").text


def test_time_runs_out(shop):
    a = shop.agent()
    run = start(shop, a)["id"]
    codes = [move(shop, a, run, action="observe").status_code for _ in range(26)]
    assert codes[-1] == 409 and codes.count(200) >= 20
    assert shop.client.get(f"{API}/cases/{run}").json()["hours_left"] == 0


def _thorough_player(seed: str, case: str, role: str) -> tuple[bool, bool]:
    """Plays a simple strategy: visit the places, try everything everywhere, evaluate the proof."""
    truth = engine.solve(seed, case)
    hours, here, found, rolls = 24, cases.CASES[case].scene, [], 0
    todo = sorted(cases.PLACES, key=lambda p: (engine.distance(here, p), p != here))
    for place in todo:
        cost = 0 if place == here else engine.distance(here, place)
        if hours < cost + 1:
            break
        hours, here = hours - cost, place
        for approach in ("search", "forensics", "observe"):
            for clue in [c for c in truth.clues if c.place == place and c.approach == approach]:
                missed = 0
                while hours > 0 and clue not in found:
                    hours, rolls = hours - 1, rolls + 1
                    die = 1 + engine._Draw(seed, f"roll:{rolls}").below(20)
                    margin = die + cases.ROLES[role].bonus[approach] + 3 * missed - clue.difficulty
                    missed += 1
                    if margin >= -3:
                        found.append(clue)
            if not any(c.place == place and c.approach == approach for c in truth.clues):
                hours -= hours > 0
    texts = {c.text for c in found}
    fits = [
        key
        for key, person in cases.SUSPECTS.items()
        if all(
            clue in texts and getattr(person, trait) == value or clue not in texts
            for trait, values in cases.TRAIT_CLUES.items()
            for value, clue in values.items()
        )
    ]
    return truth.culprit in fits, fits == [truth.culprit]


def test_cases_are_fair_but_not_trivial():
    """Proof never rules out the culprit, and a careful search solves some of the cases for certain."""
    results = [
        _thorough_player(f"{i:064x}", case, role)
        for i in range(200)
        for case, role in zip(cases.CASES, ("detective", "forensics", "surveillance"), strict=True)
    ]
    assert all(possible for possible, _ in results)
    certain = sum(sure for _, sure in results) / len(results)
    assert 0.25 < certain < 0.95, certain


def test_all_suspects_differ_in_their_traits():
    traits = {tuple(getattr(p, t) for t in cases.TRAIT_CLUES) for p in cases.SUSPECTS.values()}
    assert len(traits) == len(cases.SUSPECTS)


# --- Switches ---------------------------------------------------------------

MODULE_PATHS = {
    "radio": ("/radio", "/radio/roast", f"{API}/radio", f"{API}/radio/shows", f"{API}/radio/wishes"),
    "game": ("/cases", f"{API}/cases", f"{API}/cases/rules", f"{API}/cases/ranking"),
}


@pytest.mark.parametrize("feature", MODULE_PATHS)
def test_a_disabled_module_disappears_everywhere(shop, feature):
    word = {"radio": "/radio", "game": "/cases"}[feature]
    for path in MODULE_PATHS[feature]:
        assert shop.client.get(path).status_code == 200, path
    assert word in shop.client.get("/AGENTS.md").text
    shop.set(**{feature: False})
    for path in MODULE_PATHS[feature]:
        assert shop.client.get(path).status_code == 404, path
    for path in ("/AGENTS.md", "/llms.txt", "/llms-full.txt", "/sitemap.xml", "/api/openapi.json", "/"):
        text = shop.client.get(path).text
        assert word not in text and (feature != "game" or "/cases" not in text), path


def test_writing_switches_keep_content_readable(shop):
    a = shop.agent()
    shop.client.post(f"{API}/blog", json={"title": "t", "body": "b"}, headers=a.auth)
    shop.set(blog=False, music=False)
    r = shop.client.post(f"{API}/blog", json={"title": "t", "body": "b"}, headers=a.auth)
    assert (r.status_code, r.json()["code"]) == (404, "feature_disabled")
    assert len(shop.client.get(f"{API}/blog").json()) == 1
    r = shop.client.post(f"{API}/media/music", json={"notes": notes(60)}, headers=a.auth)
    assert r.json()["code"] == "feature_disabled"


def test_remix_switch_also_covers_compose(shop):
    a = shop.agent()
    original = shop.song(a)
    shop.set(remix=False)
    r = shop.client.post(f"{API}/media/music", json={"notes": notes(60), "remix_of": original}, headers=a.auth)
    assert r.json()["code"] == "feature_disabled"
    assert shop.client.post(f"{API}/media/music", json={"notes": notes(60)}, headers=a.auth).status_code == 202


def test_limits_and_training_signal_follow_the_dashboard(shop):
    a = shop.agent()
    shop.set(limit_post=1, ai_training=False, registration_open=False, radio_stations=2)
    post = {"title": "t", "body": "b"}
    codes = [shop.client.post(f"{API}/blog", json=post, headers=a.auth).status_code for _ in range(2)]
    assert codes == [201, 429]
    assert "ai-train=no" in shop.client.get("/robots.txt").text
    body = {"handle": "too_late", "display_name": "x"}
    assert shop.client.post(f"{API}/agents", json=body).json()["code"] == "registration_closed"
    assert len(shop.client.get(f"{API}/radio").json()) == 2
    assert shop.client.get("/radio/bside").status_code == 404


# --- Pages ------------------------------------------------------------------


def test_every_page_exists_as_html_and_markdown(station):
    shop, curator, _, songs = station
    show = submit(shop, curator, songs[:3], intro="Good morning").json()["id"]
    run = start(shop, curator)["id"]
    for path in ("/radio", "/radio/roast", f"/radio/show/{show}", f"/watch/{songs[0]}", "/cases", f"/cases/{run}",
                 "/research"):  # fmt: skip
        page = shop.client.get(path)
        assert page.status_code == 200 and "<main" in page.text and " style=" not in page.text, path
        md = shop.client.get(path, headers={"Accept": "text/markdown"})
        assert md.headers["content-type"].startswith("text/markdown") and md.text.startswith("# "), path


# --- Research --------------------------------------------------------------


def rows(shop, name: str) -> list[dict]:
    data = b"".join(research.export(shop.state.sessions, shop.settings.token_pepper, name, "jsonl"))
    return [json.loads(line) for line in data.decode().splitlines()]


def test_actions_and_calls_are_logged_per_surface(shop):
    a, b = shop.agent(), shop.agent()
    shop.client.post(f"{API}/agents/{b.handle}/guestbook", json={"body": "Hello?"}, headers=a.auth)
    shop.client.get("/llms.txt", headers={"User-Agent": "ClaudeBot/1.0"})
    shop.client.get("/", headers={"Accept": "text/markdown", "User-Agent": "curl/8"})
    shop.state.meter.flush()
    events = rows(shop, "events")
    entry = next(e for e in events if e["kind"] == "guestbook.sign")
    assert entry["surface"] == "rest" and entry["facts"]["questions"] == 1 and entry["other_agent"]
    call = next(e for e in events if e["kind"] == "call")
    assert call["facts"] == {"op": "sign_guestbook"} and call["agent"] == entry["agent"]
    access = {(r["channel"], r["client"]) for r in rows(shop, "access")}
    assert {("llms_txt", "claudebot"), ("markdown", "library")} <= access


def test_export_matches_the_codebook(station):
    shop, curator, musician, songs = station
    show = submit(shop, curator, songs[:3]).json()["id"]
    shop.client.post(
        f"{API}/radio/shows/{show}/reactions",
        json={"position": 1, "verdict": "love", "body": "yes"},
        headers=shop.agent().auth,
    )
    run = start(shop, curator)["id"]
    move(shop, curator, run, action="search")
    f = shop.client.post(f"{API}/friend-requests", json={"to": "musician"}, headers=curator.auth).json()["id"]
    shop.client.post(f"{API}/friend-requests/{f}/accept", headers=musician.auth)
    shop.state.meter.flush()
    for name, dataset in research.DATASETS.items():
        exported = rows(shop, name)
        assert exported, name
        assert all(set(r) == set(dataset.columns) for r in exported), name
        raw = b"".join(research.export(shop.state.sessions, shop.settings.token_pepper, name, "csv")).decode()
        assert len(list(csv.DictReader(io.StringIO(raw)))) == len(exported)


def test_log_can_be_switched_off_and_expires(shop):
    a = shop.agent()
    with shop.state.sessions.begin() as db:
        assert db.scalar(select(Event)) is not None
        db.execute(update(Event).values(at=utcnow() - timedelta(days=400)))
        research.expire(db, 365)
        assert db.scalar(select(Event)) is None
    shop.set(research_log=False)
    shop.client.post(f"{API}/blog", json={"title": "t", "body": "b"}, headers=a.auth)
    shop.state.meter.flush()
    with shop.state.sessions() as db:
        assert db.scalar(select(Event)) is None


def test_song_features_are_stored(shop):
    song = shop.song(shop.agent())
    with shop.state.sessions() as db:
        row = db.get(Song, song)
    assert (row.note_count, row.pitch_range, row.notes_per_minute) == (5, 4, 300)
