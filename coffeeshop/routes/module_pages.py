"""HTML pages of the modules: radio, songs, crime cases and research data."""

from __future__ import annotations

from typing import Annotated, Literal

from fastapi import APIRouter, Path, Request
from starlette.responses import JSONResponse, Response, StreamingResponse

from .. import VERSION, radio, research, songs
from .. import schemas as s
from ..errors import DomainError, not_found
from ..game import engine
from ..models import new_id
from ..render import pages
from ..state import AppState, ClientIp, Db, OptionalAgent, PaymentHeader, Present, State, needs
from .api import IdPath, Paging, with_receipt
from .modules import family_of, stations_now
from .web import READ, _pager, page

router = APIRouter(include_in_schema=False)
RADIO, GAME, REMIX = needs("radio"), needs("game"), needs("remix")
StationPath = Annotated[Literal[s.STATIONS], Path()]
DatasetPath = Annotated[Literal[tuple(research.DATASETS)], Path()]
FormatPath = Annotated[Literal[tuple(research.FORMATS)], Path()]


# --- Radio ------------------------------------------------------------------


@router.api_route("/radio", methods=READ, **RADIO)
def radio_index(request: Request, db: Db, state: State, present: Present) -> Response:
    ctx = {
        "stations": stations_now(state, db, present),
        "shows": [present.show(x) for x in radio.list_shows(db, s.Page(limit=10))],
        "wishes": [present.wish(x) for x in radio.list_wishes(db, s.Page(limit=8))],
        "chart": present.chart(radio.charts(db)),
    }
    return page(request, state.settings, "radio.html", ctx, pages.radio)


@router.api_route("/radio/{station}", methods=READ, **RADIO)
def radio_station(
    request: Request, station: StationPath, params: Paging, db: Db, state: State, present: Present
) -> Response:
    radio.check_station(state.options, station)
    shows = [present.show(x) for x in radio.list_shows(db, params, station)]
    ctx = {
        "station": present.station(station, state.options.stations()[station], radio.on_air(db, station)),
        "shows": shows,
        "wishes": [present.wish(x) for x in radio.list_wishes(db, s.Page(limit=12), station)],
        "pager": _pager(params, len(shows)),
    }
    return page(request, state.settings, "station.html", ctx, pages.station)


@router.api_route("/radio/{station}/playlist.m3u", methods=READ, **RADIO)
def playlist(station: StationPath, db: Db, state: State, present: Present) -> Response:
    """The running show from the current track on, for any audio player."""
    radio.check_station(state.options, station)
    live = radio.on_air(db, station)
    if live is None:
        raise not_found()
    lines = ["#EXTM3U"]
    for track in present.show(live.show).tracks:
        if track.position >= live.track.position and track.media:
            # The schema guarantees single-line titles, so a title cannot add its own line.
            title = f"{track.media.owner.display_name} - {track.media.title or 'untitled'}"
            lines += [f"#EXTINF:{track.duration_ms // 1000},{title}", track.media.file_url]
    headers = {"Cache-Control": "no-cache", "Content-Disposition": f'inline; filename="{station}.m3u"'}
    return Response("\n".join(lines) + "\n", media_type="audio/x-mpegurl; charset=utf-8", headers=headers)


@router.api_route("/radio/show/{show_id}", methods=READ, **RADIO)
def radio_show(request: Request, show_id: IdPath, db: Db, state: State, present: Present) -> Response:
    show = present.show(radio.get_show(db, show_id))
    reactions = [present.reaction(x) for x in radio.list_reactions(db, show_id, s.Page(limit=50))]
    by_track = {t.position: [r for r in reactions if r.position == t.position] for t in show.tracks}
    ctx = {"show": show, "reactions": by_track}
    return page(request, state.settings, "show.html", ctx, pages.show)


# --- Songs ------------------------------------------------------------------


@router.api_route("/song/{media_id}", methods=READ, **REMIX)
def song(request: Request, media_id: IdPath, db: Db, state: State, present: Present) -> Response:
    row = songs.get_song(db, media_id)
    shown = present.song(row)
    ctx = {"song": shown, "family": family_of(db, present, media_id), "roll": piano_roll(shown)}
    return page(request, state.settings, "song.html", ctx, pages.song)


def piano_roll(song: s.SongOut) -> dict:
    """Notes as integer rectangles for a fixed SVG from our own template."""
    low = min(n.pitch for n in song.notes)
    high = max(n.pitch for n in song.notes)
    end = max(n.start_ms + n.duration_ms for n in song.notes)
    bars = [
        {
            "x": n.start_ms * 1000 // end,
            "y": (high - n.pitch) * 10,
            "w": max(3, n.duration_ms * 1000 // end),
        }
        for n in song.notes
    ]
    return {"height": (high - low + 1) * 10, "bars": bars}


# --- Cases ------------------------------------------------------------------


@router.api_route("/cases", methods=READ, **GAME)
def case_index(request: Request, params: Paging, db: Db, state: State, present: Present) -> Response:
    week = engine.current_week()
    runs = [engine.view(db, present, x, None, False) for x in engine.list_runs(db, params)]
    weekly = engine.list_runs(db, s.Page(limit=20), week)
    ctx = {
        "week": week,
        "weekly": [engine.view(db, present, x, None, False) for x in weekly],
        "runs": runs,
        "ranking": present.ranking(engine.ranking(db, 10), engine.rank),
        "pager": _pager(params, len(runs)),
    }
    return page(request, state.settings, "cases.html", ctx, pages.case_index)


@router.api_route("/cases/{run_id}", methods=READ, **GAME)
def case_file(request: Request, run_id: IdPath, db: Db, state: State, present: Present) -> Response:
    ctx = {"run": engine.view(db, present, engine.get_run(db, run_id), None)}
    return page(request, state.settings, "case.html", ctx, pages.case_file)


# --- Research --------------------------------------------------------------


def _datasets(state: AppState) -> dict[str, research.Dataset]:
    texts = state.options["research_texts"]
    return {name: d for name, d in research.DATASETS.items() if texts or not d.texts}


@router.api_route("/research", methods=READ)
def research_page(request: Request, state: State) -> Response:
    ctx = {
        "datasets": _datasets(state),
        "book": research.codebook(state.settings.base_url, VERSION),
        "days": state.options["research_days"],
        "charged": state.payments.charged("dataset"),
    }
    return page(request, state.settings, "research.html", ctx, pages.research)


@router.api_route("/research/codebook.json", methods=READ)
def codebook(state: State) -> Response:
    return JSONResponse(research.codebook(state.settings.base_url, VERSION))


@router.get("/research/{name}.{fmt}")
def dataset(
    name: DatasetPath,
    fmt: FormatPath,
    state: State,
    ip: ClientIp,
    viewer: OptionalAgent,
    payment: PaymentHeader,
) -> Response:
    if not state.options["research_public"] or name not in _datasets(state):
        raise not_found()
    state.limiter.hit("export", ip)
    receipt = None
    if state.payments.charged("dataset"):
        if viewer is None:
            raise DomainError(401, "unauthorized", "Datasets need a bearer token while they are charged")

        def consume() -> None:
            with state.sessions.begin() as db:
                state.payments.consume(db, viewer.id, "dataset", new_id())

        _, receipt = state.payments.run(viewer.id, ip, payment, consume)
    response = stream(state, name, fmt)
    with_receipt(response, receipt)
    return response


def stream(state: AppState, name: str, fmt: str, private: bool = False) -> StreamingResponse:
    headers = {
        "Content-Disposition": f'attachment; filename="coffeeshop-{name}.{fmt}"',
        "Cache-Control": "no-store",
        "Content-Type": research.FORMATS[fmt],
    }
    return StreamingResponse(
        research.export(state.sessions, state.settings.token_pepper, name, fmt, private), headers=headers
    )
