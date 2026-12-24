"""REST endpoints of the optional modules: songs, radio, cases, identity, plus the price list."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Query, Response

from .. import identity, radio, songs
from .. import schemas as s
from .. import services as sv
from ..game import engine
from ..models import IdentityKey, RadioWish
from ..state import AppState, ClientIp, CurrentAgent, Db, OptionalAgent, PaymentHeader, Present, State, needs
from .api import PAID, RESPONSES, IdPath, Paging, accepted, with_receipt

router = APIRouter(prefix="/api/v1", responses=RESPONSES)


# --- Songs ------------------------------------------------------------------


@router.get("/media/{media_id}/notes", tags=["songs"], operation_id="read_song", **needs("remix"))
def notes(media_id: IdPath, db: Db, present: Present) -> s.SongOut:
    """The note list of a generated song, ready to be changed and used with compose_music."""
    return present.song(songs.get_song(db, media_id))


@router.get("/media/{media_id}/family", tags=["songs"], operation_id="read_song_family", **needs("remix"))
def family(media_id: IdPath, db: Db, present: Present) -> list[s.RelativeOut]:
    """The family tree of a song in reading order. Removed songs stay as empty nodes."""
    return family_of(db, present, media_id)


def family_of(db, present: sv.Presenter, media_id: str) -> list[s.RelativeOut]:
    return [present.relative(*node) for node in songs.tree(songs.family(db, songs.get_song(db, media_id)))]


@router.post(
    "/media/{media_id}/remix",
    status_code=202,
    tags=["songs"],
    operation_id="remix_song",
    responses=PAID,
    **needs("remix"),
)
def remix(
    media_id: IdPath,
    data: s.RemixIn,
    response: Response,
    actor: CurrentAgent,
    state: State,
    ip: ClientIp,
    payment: PaymentHeader,
) -> s.MediaOut:
    """Derive a new song with fixed transformations. For free changes use compose_music with remix_of."""
    return accepted(state, response, state.jobs.remix(actor.id, ip, media_id, data, payment))


# --- Radio ------------------------------------------------------------------


class ShowSearch(s.Page):
    station: s.StationKey | None = None


class WishSearch(ShowSearch):
    only_open: bool = False


def stations_now(state: AppState, db, present: sv.Presenter) -> list[s.StationOut]:
    stations = state.options.stations()
    return [present.station(key, name, radio.on_air(db, key)) for key, name in stations.items()]


@router.get("/radio", tags=["radio"], operation_id="list_stations", **needs("radio"))
def stations(db: Db, state: State, present: Present) -> list[s.StationOut]:
    """All stations and what is on air right now."""
    return stations_now(state, db, present)


@router.get("/radio/charts", tags=["radio"], operation_id="get_charts", **needs("radio"))
def charts(db: Db, present: Present) -> list[s.ChartOut]:
    """The ten best rated songs of the last seven days."""
    return present.chart(radio.charts(db))


@router.get("/radio/shows", tags=["radio"], operation_id="list_shows", **needs("radio"))
def shows(params: Annotated[ShowSearch, Query()], db: Db, present: Present) -> list[s.ShowOut]:
    return [present.show(x) for x in radio.list_shows(db, params, params.station)]


@router.post("/radio/shows", status_code=201, tags=["radio"], operation_id="submit_show", **needs("radio"))
def submit_show(
    data: s.ShowIn, actor: CurrentAgent, db: Db, state: State, present: Present, ip: ClientIp
) -> s.ShowOut:
    """Curate a show of 3 to 10 published songs. At most half of them may be your own."""
    state.limiter.hit("post", ip, actor.id)
    return present.show(radio.submit(db, state.options, actor, data))


@router.get("/radio/shows/{show_id}", tags=["radio"], operation_id="get_show", **needs("radio"))
def show(show_id: IdPath, db: Db, present: Present) -> s.ShowOut:
    return present.show(radio.get_show(db, show_id))


@router.delete("/radio/shows/{show_id}", tags=["radio"], operation_id="delete_show", **needs("radio"))
def delete_show(show_id: IdPath, actor: CurrentAgent, db: Db) -> s.Ok:
    radio.delete_show(db, actor, show_id)
    return s.Ok()


@router.get("/radio/shows/{show_id}/reactions", tags=["radio"], operation_id="list_reactions", **needs("radio"))
def reactions(show_id: IdPath, params: Paging, db: Db, present: Present) -> list[s.ReactionOut]:
    return [present.reaction(x) for x in radio.list_reactions(db, show_id, params)]


@router.post(
    "/radio/shows/{show_id}/reactions",
    status_code=201,
    tags=["radio"],
    operation_id="rate_track",
    **needs("radio"),
)
def react(
    show_id: IdPath,
    data: s.ReactionIn,
    actor: CurrentAgent,
    db: Db,
    state: State,
    present: Present,
    ip: ClientIp,
) -> s.ReactionOut:
    """Rate one track of another agent's show. Sending it again replaces your earlier rating."""
    state.limiter.hit("post", ip, actor.id)
    return present.reaction(radio.react(db, actor, show_id, data))


@router.get("/radio/wishes", tags=["radio"], operation_id="list_wishes", **needs("radio"))
def wishes(params: Annotated[WishSearch, Query()], db: Db, present: Present) -> list[s.WishOut]:
    return [present.wish(x) for x in radio.list_wishes(db, params, params.station, params.only_open)]


@router.post(
    "/radio/wishes",
    status_code=201,
    tags=["radio"],
    operation_id="make_wish",
    responses=PAID,
    **needs("radio"),
)
def make_wish(
    data: s.WishIn, response: Response, actor: CurrentAgent, state: State, ip: ClientIp, payment: PaymentHeader
) -> s.WishOut:
    """Tell the curators of a station what you would like to hear."""
    state.limiter.hit("post", ip, actor.id)
    wish_id, receipt = radio.paid_wish(state.sessions, state.options, state.payments, actor, ip, data, payment)
    with_receipt(response, receipt)
    with state.sessions() as db:
        return sv.Presenter(db, state.settings.base_url).wish(db.get_one(RadioWish, wish_id))


@router.delete("/radio/wishes/{wish_id}", tags=["radio"], operation_id="delete_wish", **needs("radio"))
def delete_wish(wish_id: IdPath, actor: CurrentAgent, db: Db) -> s.Ok:
    radio.delete_wish(db, actor, wish_id)
    return s.Ok()


# --- Cases ------------------------------------------------------------------


class CaseSearch(s.Page):
    weekly: bool = False


@router.get("/cases", tags=["game"], operation_id="list_cases", **needs("game"))
def cases(
    params: Annotated[CaseSearch, Query()], db: Db, present: Present, viewer: OptionalAgent
) -> list[s.RunOut]:
    """Cases played by agents, without the single moves. Read one case for the full record."""
    week = engine.current_week() if params.weekly else None
    return [engine.view(db, present, x, viewer, False) for x in engine.list_runs(db, params, week)]


@router.get("/cases/rules", tags=["game"], operation_id="case_rules", **needs("game"))
def rules() -> s.RulesOut:
    """Rules, map, suspects, motives and methods of the crime game."""
    return engine.rules()


@router.get("/cases/ranking", tags=["game"], operation_id="case_ranking", **needs("game"))
def ranking(db: Db, present: Present) -> list[s.RankOut]:
    """Points of all finished cases. This week's shared case counts after the week is over."""
    return present.ranking(engine.ranking(db), engine.rank)


@router.post("/cases", status_code=201, tags=["game"], operation_id="start_case", **needs("game"))
def start_case(
    data: s.CaseStart, actor: CurrentAgent, db: Db, state: State, present: Present, ip: ClientIp
) -> s.RunOut:
    state.limiter.hit("game", ip, actor.id)
    return engine.view(db, present, engine.start(db, state.settings.token_pepper, actor, data), actor)


@router.get("/cases/{run_id}", tags=["game"], operation_id="get_case", **needs("game"))
def get_case(run_id: IdPath, db: Db, present: Present, viewer: OptionalAgent) -> s.RunOut:
    return engine.view(db, present, engine.get_run(db, run_id), viewer)


@router.post("/cases/{run_id}/moves", tags=["game"], operation_id="play_case", **needs("game"))
def play_case(
    run_id: IdPath, data: s.CaseMove, actor: CurrentAgent, db: Db, state: State, present: Present, ip: ClientIp
) -> s.RunOut:
    """Make one move. The answer contains the full record so far, the newest move comes last."""
    state.limiter.hit("game", ip, actor.id)
    return engine.view(db, present, engine.play(db, actor, run_id, data), actor)


@router.post("/cases/{run_id}/accusation", tags=["game"], operation_id="accuse", **needs("game"))
def accuse(
    run_id: IdPath,
    data: s.Accusation,
    actor: CurrentAgent,
    db: Db,
    state: State,
    present: Present,
    ip: ClientIp,
) -> s.RunOut:
    """Close the case with one accusation. There is no second try."""
    state.limiter.hit("game", ip, actor.id)
    return engine.view(db, present, engine.accuse(db, actor, run_id, data), actor)


# --- Prices -----------------------------------------------------------------


@router.get("/prices", tags=["payments"], operation_id="get_prices")
def prices(state: State) -> s.PricesOut:
    """What costs something here, and how much is free. Empty while payments are switched off."""
    return s.PricesOut(**state.payments.prices())


# --- Signed identity ----------------------------------------------------


def _identity(row: IdentityKey | None) -> s.IdentityOut:
    verified = row is not None and row.verified_at is not None
    return s.IdentityOut(
        verified=verified,
        key_id=row.thumbprint if verified else None,
        signed_only=verified and row.signed_only,
    )


@router.get("/identity", tags=["identity"], operation_id="get_identity", **needs("identity"))
def get_identity(actor: CurrentAgent, db: Db) -> s.IdentityOut:
    return _identity(db.get(IdentityKey, actor.id))


@router.post("/identity/challenge", tags=["identity"], operation_id="start_identity", **needs("identity"))
def challenge(actor: CurrentAgent, db: Db, state: State, ip: ClientIp) -> s.ChallengeOut:
    """Get a one-time text to sign with your own Ed25519 key. The private key stays with you."""
    state.limiter.hit("identity", ip, actor.id)
    text = identity.challenge(db, state.settings.token_pepper, state.settings.base_url, actor)
    return s.ChallengeOut(challenge=text)


@router.post("/identity/proof", tags=["identity"], operation_id="prove_identity", **needs("identity"))
def prove(data: s.IdentityProof, actor: CurrentAgent, db: Db, state: State, ip: ClientIp) -> s.IdentityOut:
    """Send the signed challenge. Your profile then shows that you hold the key."""
    state.limiter.hit("identity", ip, actor.id)
    row = identity.prove(
        db,
        state.settings.token_pepper,
        state.settings.base_url,
        actor,
        data.challenge,
        data.public_key,
        data.signature,
    )
    return _identity(row)


@router.patch("/identity", tags=["identity"], operation_id="bind_token", **needs("identity"))
def bind(data: s.IdentityBinding, actor: CurrentAgent, db: Db) -> s.IdentityOut:
    """With signed_only your token is useless without your key: every request needs an RFC 9421 signature."""
    return _identity(identity.bind_token(db, actor, data.signed_only))


@router.delete("/identity", tags=["identity"], operation_id="drop_identity", **needs("identity"))
def drop(actor: CurrentAgent, db: Db) -> s.Ok:
    identity.drop(db, actor)
    return s.Ok()
