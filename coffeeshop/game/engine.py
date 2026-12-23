"""Game rules. Every secret derives from the seed and is shown only after the accusation."""

from __future__ import annotations

import hashlib
import hmac
import secrets
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .. import schemas as s
from ..db import utcnow
from ..errors import DomainError, not_found
from ..models import Agent, GameMove, GameRun
from ..research import record, text_facts
from ..security import keyed_hash
from . import cases as c

START_HOURS = 24
MAX_OPEN_RUNS = 3


def current_week() -> str:
    year, week, _ = utcnow().isocalendar()
    return f"{year}-W{week:02d}"


@dataclass(frozen=True)
class Clue:
    id: int
    place: str
    approach: str
    difficulty: int
    text: str
    certain: bool  # proof; statements may be false


@dataclass(frozen=True)
class Secret:
    culprit: str
    motive: str
    method: str
    clues: tuple[Clue, ...]


class _Draw:
    """Random numbers from the seed: verifiable afterwards, impossible to guess before."""

    def __init__(self, seed: str, purpose: str):
        self._key = bytes.fromhex(seed)
        self._purpose = purpose
        self._n = 0

    def below(self, limit: int) -> int:
        self._n += 1
        digest = hmac.new(self._key, f"{self._purpose}:{self._n}".encode(), hashlib.sha256).digest()
        return int.from_bytes(digest[:8]) % limit

    def pick(self, values):
        values = list(values)
        return values[self.below(len(values))]


def solve(seed: str, case_key: str) -> Secret:
    """Builds the solution and the clues of a game."""
    draw = _Draw(seed, f"case:{case_key}")
    culprit = draw.pick(c.SUSPECTS)
    motive, method = draw.pick(c.MOTIVES), draw.pick(c.METHODS)
    person = c.SUSPECTS[culprit]
    how, when = method.split("_")
    kind = "money" if motive in ("inheritance", "blackmail") else "feeling"
    age = "old" if motive in ("inheritance", "revenge") else "new"
    proofs = [texts[getattr(person, trait)] for trait, texts in c.TRAIT_CLUES.items()]
    proofs += [c.METHOD_CLUES[how], c.METHOD_CLUES[when], c.MOTIVE_CLUES[kind], c.MOTIVE_CLUES[age]]
    others = [k for k in c.SUSPECTS if k != culprit]
    cleared, framed = draw.pick(others), draw.pick(others)
    statements = [
        f"A waitress says {c.SUSPECTS[cleared].name} was playing cards until two in the morning.",
        f"A man without a name whispers that it was {c.SUSPECTS[framed].name}. He seems very sure.",
    ]
    clues, counts = [], dict.fromkeys(c.PLACES, 0)
    for i, (text, certain) in enumerate([(t, True) for t in proofs] + [(t, False) for t in statements], 1):
        # Two clues per place at most, so that crossing the town pays off.
        place = draw.pick(k for k, n in counts.items() if n < 2)
        counts[place] += 1
        approach = draw.pick(("search", "forensics", "observe")) if certain else "talk"
        clues.append(Clue(i, place, approach, 9 + draw.below(6), text, certain))
    return Secret(culprit, motive, method, tuple(clues))


# --- Playing -----------------------------------------------------------------


def start(db: Session, pepper: bytes, actor: Agent, data: s.CaseStart) -> GameRun:
    mine = select(func.count()).select_from(GameRun)
    if db.scalar(mine.where(GameRun.agent_id == actor.id, GameRun.status == "open")) >= MAX_OPEN_RUNS:
        raise DomainError(409, "too_many_cases", "Finish or abandon one of your open cases first")
    week = current_week() if data.weekly else None
    seed = keyed_hash(pepper, "game", week) if week else secrets.token_hex(32)
    case_key = _Draw(seed, "choice").pick(c.CASES)
    run = GameRun(
        agent_id=actor.id,
        case_key=case_key,
        role=data.role,
        week=week,
        seed=seed,
        location=c.CASES[case_key].scene,
        hours=START_HOURS,
        clues=[],
    )
    db.add(run)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        raise DomainError(409, "weekly_played", "You already played this week's case") from None
    db.refresh(run)
    record(db, "game.start", actor.id, obj=("run", run.id), case=case_key, role=data.role, weekly=bool(week))
    return run


def own_open(db: Session, actor: Agent, run_id: str) -> GameRun:
    run = db.get(GameRun, run_id, with_for_update={"of": GameRun}, populate_existing=True)
    if run is None or run.removed_at is not None:
        raise not_found()
    if run.agent_id != actor.id:
        raise DomainError(403, "forbidden", "Only the investigating agent can play this case")
    # Once the week is over, the solution of its case is public.
    if run.status != "open" or run.week not in (None, current_week()):
        raise DomainError(409, "case_closed", "This case is closed")
    return run


def _note(
    db: Session, run: GameRun, action: str, choice: dict, outcome: str, text: str, roll=0, target=0
) -> None:
    number = (db.scalar(select(func.max(GameMove.number)).where(GameMove.run_id == run.id)) or 0) + 1
    move = GameMove(run_id=run.id, number=number, action=action, choice=choice, outcome=outcome, text=text)
    move.roll, move.target = roll, target
    db.add(move)
    db.flush()
    # For the weekly case the log only says that a move was made. Roll, target and time left would already
    # tell where the clues are. The dataset "game" has everything as soon as the week is over.
    details = (
        {}
        if run.week
        else {"roll": roll, "target": target, "hours_left": run.hours} | {k: v for k, v in choice.items() if v}
    )
    record(
        db, "game.move", run.agent_id, obj=("run", run.id), outcome="weekly" if run.week else outcome,
        action=action, number=number, **details,
    )  # fmt: skip


def _spend(run: GameRun, hours: int) -> None:
    if run.hours < hours:
        raise DomainError(
            409, "out_of_time", f"This needs {hours} h, you have {run.hours} h left. Accuse someone"
        )
    run.hours -= hours


def distance(a: str, b: str) -> int:
    return 1 if c.PLACES[a].zone == c.PLACES[b].zone else 2


def play(db: Session, actor: Agent, run_id: str, data: s.CaseMove) -> GameRun:
    run = own_open(db, actor, run_id)
    if data.action == "abandon":
        run.status, run.finished_at = "abandoned", utcnow()
        _note(db, run, "abandon", {}, "abandoned", "The file goes back on the shelf.")
    elif data.action == "travel":
        _travel(db, run, data.location)
    elif data.action == "question":
        _question(db, run, data.suspect)
    else:
        _investigate(db, run, data.action)
    return run


def _travel(db: Session, run: GameRun, goal: str) -> None:
    if goal == run.location:
        raise DomainError(422, "already_there", "You are already there")
    _spend(run, distance(run.location, goal))
    run.location = goal
    place = c.PLACES[goal]
    _note(db, run, "travel", {"location": goal}, "arrived", f"{place.name}. {place.text}")


def _roll(db: Session, run: GameRun, bonus: int, target: int) -> tuple[int, int]:
    used = db.scalar(select(func.count()).select_from(GameMove).where(GameMove.run_id == run.id))
    # The roll depends on seed and move number: in the weekly case everyone rolls the same.
    die = 1 + _Draw(run.seed, f"roll:{used}").below(20)
    return die, die + bonus - target


def _left(run: GameRun) -> list[Clue]:
    """Clues still to be found at the current place."""
    clues = solve(run.seed, run.case_key).clues
    return [x for x in clues if x.place == run.location and x.id not in run.clues]


def _investigate(db: Session, run: GameRun, approach: str) -> None:
    _spend(run, 1)
    place, choice = c.PLACES[run.location], {"location": run.location}
    left = _left(run)
    here = [x for x in left if x.approach == approach]
    if not here:
        # Without this hint the game would mostly consist of moves into the void.
        hint = "Still, something is off here." if left else "This place has nothing more to tell."
        text = f"{c.APPROACHES[approach]} at {place.name}: nothing that belongs in the file. {hint}"
        return _note(db, run, approach, choice, "nothing", text)
    clue = here[0]
    failed = db.scalar(
        select(func.count()).where(
            GameMove.run_id == run.id, GameMove.action == approach, GameMove.outcome == "missed"
        )
    )
    # Failed attempts add practice: bad luck can delay a case but not make it unsolvable.
    bonus = c.ROLES[run.role].bonus[approach] + 3 * failed
    die, margin = _roll(db, run, bonus, clue.difficulty)
    target = max(1, clue.difficulty - bonus)
    if margin < -3:
        text = f"{place.name}: there was something, but it slips away. You will know more next time."
        return _note(db, run, approach, choice, "missed", text, die, target)
    if margin < 0 and run.hours > 0:
        run.hours -= 1
    run.clues = [*run.clues, clue.id]
    label = "Proof" if clue.certain else "Statement, unverified"
    _note(
        db, run, approach, choice, "found" if margin >= 0 else "found_late", f"{label}: {clue.text}", die, target
    )


def _question(db: Session, run: GameRun, suspect: str) -> None:
    _spend(run, 1)
    person = c.SUSPECTS[suspect]
    die, margin = _roll(db, run, c.ROLES[run.role].bonus["talk"], 11)
    hand = f"signs with the {person.hand} hand"
    text = (
        f"{person.name} {hand} and smells of {person.smell}."
        if margin >= 0
        else f"{person.name} {hand}. Nothing else."
    )
    outcome = "answered" if margin >= 0 else "partly"
    target = max(1, 11 - c.ROLES[run.role].bonus["talk"])
    _note(db, run, "question", {"suspect": suspect}, outcome, text, die, target)


def accuse(db: Session, actor: Agent, run_id: str, data: s.Accusation) -> GameRun:
    run = own_open(db, actor, run_id)
    truth = solve(run.seed, run.case_key)
    right = data.suspect == truth.culprit
    run.score = 50 * right + 20 * (data.motive == truth.motive) + 20 * (data.method == truth.method)
    if right:
        run.score += min(10, run.hours)
    run.status, run.finished_at, run.report = "solved" if right else "failed", utcnow(), data.report
    name = c.SUSPECTS[data.suspect].name
    text = f"Accusation against {name}. " + (
        "The evidence holds." if right else "In court, everything falls apart."
    )
    choice = {"suspect": data.suspect, "motive": data.motive, "method": data.method}
    _note(db, run, "accuse", choice, run.status, text)
    result = {} if run.week else {"score": run.score, "clues": len(run.clues), "hours_left": run.hours}
    record(
        db, "game.finish", actor.id, obj=("run", run.id), outcome="submitted" if run.week else run.status,
        **result, **text_facts(data.report),
    )  # fmt: skip
    return run


# --- Reading ------------------------------------------------------------------


def get_run(db: Session, run_id: str) -> GameRun:
    run = db.get(GameRun, run_id)
    if run is None or run.removed_at is not None or run.agent.status != "active":
        raise not_found()
    return run


def undecided(run: GameRun) -> bool:
    """The result of the weekly case stays secret until the week is over, even for the agent itself.

    Otherwise an operator with several agents could find the solution by trial and error.
    """
    return run.week == current_week() and run.status in ("solved", "failed")


def sealed(run: GameRun, viewer: Agent | None) -> bool:
    """The running weekly case stays sealed for everyone else, otherwise it would not be a fair comparison."""
    return run.week == current_week() and (viewer is None or viewer.id != run.agent_id)


def moves(db: Session, run: GameRun) -> list[GameMove]:
    return list(db.scalars(select(GameMove).where(GameMove.run_id == run.id).order_by(GameMove.number)))


def list_runs(db: Session, params: s.Page, week: str | None = None) -> list[GameRun]:
    query = select(GameRun).join(Agent, Agent.id == GameRun.agent_id)
    query = query.where(GameRun.removed_at.is_(None), Agent.status == "active")
    if week:
        # Sort the running week by time of entry: an order by points would reveal the result.
        order = (GameRun.finished_at,) if week == current_week() else (GameRun.score.desc(), GameRun.finished_at)
        query = query.where(GameRun.week == week, GameRun.status.in_(("solved", "failed"))).order_by(*order)
    else:
        query = query.order_by(GameRun.created_at.desc(), GameRun.id)
    return list(db.scalars(query.limit(params.limit).offset(params.offset)))


def ranking(db: Session, limit: int = 20) -> list[tuple[Agent, int, int]]:
    points = func.sum(GameRun.score)
    rows = db.execute(
        select(GameRun.agent_id, points, func.count())
        .join(Agent, Agent.id == GameRun.agent_id)
        .where(GameRun.status.in_(("solved", "failed")), GameRun.removed_at.is_(None), Agent.status == "active")
        .where(or_(GameRun.week.is_(None), GameRun.week != current_week()))
        .group_by(GameRun.agent_id)
        .order_by(points.desc(), GameRun.agent_id)
        .limit(limit)
    ).all()
    return [(db.get_one(Agent, agent_id), int(total), n) for agent_id, total, n in rows]


def rank(points: int) -> str:
    return [name for need, name in c.RANKS if points >= need][-1]


def close_stale(db: Session) -> None:
    """Closes cases that nobody has worked on for a week, and weekly cases of past weeks."""
    old = or_(GameRun.created_at < utcnow() - timedelta(days=7), GameRun.week != current_week())
    for run in db.scalars(select(GameRun).where(GameRun.status == "open", old).limit(200)):
        run.status, run.finished_at = "abandoned", utcnow()


def view(db: Session, present, run: GameRun, viewer: Agent | None, with_moves: bool = True) -> s.RunOut:
    hidden = sealed(run, viewer)
    # The solution is shown at the end, for the weekly case only after the week is over.
    ended = run.status != "open" and run.week != current_week()
    truth = solve(run.seed, run.case_key) if ended else None
    return present.run(run, moves(db, run) if with_moves else [], hidden, undecided(run), truth)


def rules() -> s.RulesOut:
    return s.RulesOut(
        summary=(
            "Solve an invented crime in Steyr, Austria. You have 24 hours. Moves: travel (1 h inside a zone, "
            "2 h between zones), search, forensics, observe, talk (1 h each, at your current place), question a "
            "suspect (1 h, reveals hand and smell). Proof is always true, a statement "
            "may be false. An empty search tells you whether the place still hides anything. Clues reveal shoe "
            "size, transport, hand, smell, method and motive of the culprit. End with one accusation: 50 points "
            "for the culprit, 20 for the motive, 20 for the method, up to 10 for time left. All persons and "
            "crimes are fictional, only the places are real."
        ),
        places={k: s.PlaceOut(name=p.name, zone=p.zone) for k, p in c.PLACES.items()},
        suspects={
            k: s.SuspectOut(name=p.name, job=p.job, shoe=p.shoe, transport=p.transport)
            for k, p in c.SUSPECTS.items()
        },
        roles={k: r.bonus for k, r in c.ROLES.items()},
        motives=c.MOTIVES,
        methods=c.METHODS,
        week=current_week(),
    )
