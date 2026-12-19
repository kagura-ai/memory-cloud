"""Coverage positions of the Sleep phases that work through a partition (#3019).

A partition is the rows of one user in one context, what a Sleep run works
on. Dedup takes its window from two lanes, the consolidation judge reads its
borderline rows from one position and the supersede-apply phase (#3020) its
verified suggestions from one sweep position, so every row is reached in a
bounded number of runs whatever the per-run allowance:

* **changed lane** — rows written or edited since the lane's position, newest
  first when more changed than fit (what does not fit is left to the sweep);
  its rows are then judged oldest first. Keyed on
  ``coalesce(updated_at, created_at), id``.
* **sweep lane** — every row in stable ``(created_at, id)`` order, newest
  first; after the oldest row it wraps and a new pass starts.

The two lane statements order and bound the rows; they gate nothing: the
changed lane reads what changed since its position, the sweep reads every row
on each pass, so together they read every row.

A position moves only over rows whose outcome in the run is ``settled`` or
``passed`` (the prefix rule), never past a row left for budget, held by a
failure or held by an oversize merge, except through the stall rule. The
state lives on the run's report (``sleep_reports.coverage_state``): the
orchestrator reads the latest one after taking the graph learning lock and
writes the new one before completing the report; a phase never writes it. An
older state can only make rows be read again, never skip one.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import DateTime, func, literal, select, tuple_
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from models.memory import Memory
from models.sleep import SleepReport
from utils.logger import get_logger

logger = get_logger(__name__)

STATE_VERSION = 1
# The changed lane's position never comes closer than this to the run's start,
# so a row whose transaction was still open at the read is read again.
CHANGED_LANE_OVERLAP = timedelta(minutes=10)
# Runs in a row a lane may wait on a failure at its head before it moves on.
STALL_LIMIT = 3
NIL_UUID = UUID(int=0)

# Row outcomes: what happened to a window row in one run.
SETTLED = "settled"  # done for this pass (judged, nothing to judge, ...)
PASSED = "passed"  # a failure of its own while the same kind of work succeeded
BUDGET = "budget"  # not reached for lack of calls
# A merge ran in the row's oversize cluster: the pairs the split left out are
# compared next run, after the merge shrank the cluster.
OVERSIZE_MERGE = "oversize_merge"
FAILURE = "failure"  # nothing of its kind succeeded (or the phase raised)
_MOVES_PAST = frozenset({SETTLED, PASSED})

# The head outcomes that count as a stall, per lane kind. A row left for lack
# of calls never does. A sweep head held by an oversize merge does: while
# near-duplicates keep arriving, a merge runs in that cluster every night, and
# the head would hold the sweep for good. Counting it bounds the wait at
# STALL_LIMIT runs per head. What is given up: the pairs the split left out of
# a head passed this way are compared when the changed lane or the sweep's
# next pass reaches it again. The changed lane needs no such rule: a held row
# there keeps no other row out (when more rows changed than fit, the newest
# are taken and the position moves to the backlog's floor).
_CHANGED_STALLS = frozenset({FAILURE})
_SWEEP_STALLS = frozenset({FAILURE, OVERSIZE_MERGE})

LANE_CHANGED = "changed"
LANE_SWEEP = "sweep"
_TURNS = (LANE_CHANGED, LANE_SWEEP)

Key = tuple[datetime, UUID]


@dataclass(frozen=True)
class LaneEntry:
    """One lane's position, how many runs it stalled, and (sweep) its passes."""

    at: datetime | None = None
    id: UUID | None = None
    stalls: int = 0
    passes: int = 0

    @property
    def position(self) -> Key | None:
        if self.at is None or self.id is None:
            return None
        return (self.at, self.id)


@dataclass(frozen=True)
class DedupLanes:
    """Dedup's two lanes, and which one gets a bound of 1 next run."""

    changed: LaneEntry = field(default_factory=LaneEntry)
    sweep: LaneEntry = field(default_factory=LaneEntry)
    turn: str = LANE_CHANGED


@dataclass(frozen=True)
class CoverageState:
    """The coverage state of one partition, version 1.

    ``apply`` (#3020) is the supersede-apply phase's sweep; it is stored only
    once that phase moved it, so a deployment that never ran the phase stores
    the state it stored before. ``bundle`` (#3245) is the topic bundle
    phase's sweep, stored the same way.
    """

    dedup: DedupLanes = field(default_factory=DedupLanes)
    judge: LaneEntry = field(default_factory=LaneEntry)
    apply: LaneEntry = field(default_factory=LaneEntry)
    bundle: LaneEntry = field(default_factory=LaneEntry)


# ---------------------------------------------------------------- state I/O


def _parse_at(value: Any) -> datetime | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("position time")
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(UTC).replace(tzinfo=None)
    return parsed


def _parse_count(value: Any) -> int:
    if value is None:
        return 0
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError("count")
    return value


def _parse_entry(raw: Any) -> LaneEntry:
    if not isinstance(raw, dict):
        raise ValueError("entry")
    at = _parse_at(raw.get("at"))
    raw_id = raw.get("id")
    if raw_id is not None and not isinstance(raw_id, str):
        raise ValueError("position id")
    row_id = UUID(raw_id) if raw_id is not None else None
    if (at is None) != (row_id is None):
        raise ValueError("half a position")
    return LaneEntry(
        at=at,
        id=row_id,
        stalls=_parse_count(raw.get("stalls")),
        passes=_parse_count(raw.get("passes")),
    )


def parse_state(value: Any) -> CoverageState | None:
    """Read a stored ``coverage_state``.

    Anything that is not a dict with ``v == 1`` is no state (None). An entry
    that is missing or does not parse starts from the beginning; the others
    are kept. Logged once, with no content.
    """
    if not isinstance(value, dict) or value.get("v") != STATE_VERSION:
        if value is not None:
            logger.warning("sleep_coverage_state_ignored", reason="not_version_1")
        return None
    unreadable: list[str] = []

    def entry(container: Any, name: str, label: str) -> LaneEntry:
        raw = container.get(name) if isinstance(container, dict) else None
        if raw is None:
            return LaneEntry()
        try:
            return _parse_entry(raw)
        except (ValueError, TypeError):
            unreadable.append(label)
            return LaneEntry()

    dedup_raw = value.get("dedup_merge")
    turn = dedup_raw.get("turn") if isinstance(dedup_raw, dict) else None
    state = CoverageState(
        dedup=DedupLanes(
            changed=entry(dedup_raw, LANE_CHANGED, "dedup_merge.changed"),
            sweep=entry(dedup_raw, LANE_SWEEP, "dedup_merge.sweep"),
            turn=turn if turn in _TURNS else LANE_CHANGED,
        ),
        judge=entry(value.get("consolidation"), "judge", "consolidation.judge"),
        apply=entry(value.get("supersede_apply"), LANE_SWEEP, "supersede_apply.sweep"),
        bundle=entry(value.get("topic_bundle"), LANE_SWEEP, "topic_bundle.sweep"),
    )
    if unreadable:
        logger.warning("sleep_coverage_state_entries_reset", entries=unreadable)
    return state


def _dump_entry(entry: LaneEntry, *, passes: bool) -> dict[str, Any]:
    out: dict[str, Any] = {
        "at": entry.at.isoformat() if entry.at is not None else None,
        "id": str(entry.id) if entry.id is not None else None,
        "stalls": entry.stalls,
    }
    if passes:
        out["passes"] = entry.passes
    return out


def dump_state(state: CoverageState) -> dict[str, Any]:
    """The JSON form of ``state`` (version 1).

    The supersede-apply entry is left out while it is the empty entry: a
    release before #3020 ignores the key, and its next run of the phase starts
    from the beginning.
    """
    dumped: dict[str, Any] = {
        "v": STATE_VERSION,
        "dedup_merge": {
            LANE_CHANGED: _dump_entry(state.dedup.changed, passes=False),
            LANE_SWEEP: _dump_entry(state.dedup.sweep, passes=True),
            "turn": state.dedup.turn,
        },
        "consolidation": {"judge": _dump_entry(state.judge, passes=False)},
    }
    if state.apply != LaneEntry():
        dumped["supersede_apply"] = {LANE_SWEEP: _dump_entry(state.apply, passes=True)}
    # #3245: likewise the topic bundle phase's sweep.
    if state.bundle != LaneEntry():
        dumped["topic_bundle"] = {LANE_SWEEP: _dump_entry(state.bundle, passes=True)}
    return dumped


async def current_state(
    db: AsyncSession, user_id: str, context_id: str | None
) -> CoverageState | None:
    """The state of the partition's latest report that has one.

    "Latest" is the greatest ``(started_at, id)``: ``rollback_sleep_run``
    rewrites ``completed_at``, not ``started_at``. Called after the graph
    learning lock, which serialises the runs of one user, so the previous
    run's commit is visible.
    """
    stmt = (
        select(SleepReport.coverage_state)
        .where(
            SleepReport.user_id == user_id,
            SleepReport.coverage_state.is_not(None),
            (
                SleepReport.context_id == UUID(context_id)
                if context_id
                else SleepReport.context_id.is_(None)
            ),
        )
        .order_by(SleepReport.started_at.desc(), SleepReport.id.desc())
        .limit(1)
    )
    return parse_state((await db.execute(stmt)).scalar_one_or_none())


# ------------------------------------------------------------ shares of a bound


def _turn_share(bound: int, turn: str) -> int:
    """The part of a per-run bound the sweep cannot lose.

    A quarter (at least 1) for a bound of 2 or more; for a bound of 1 the two
    lanes take turns.
    """
    if bound >= 2:
        return max(1, bound // 4)
    if bound == 1:
        return 1 if turn == LANE_SWEEP else 0
    return 0


def reserve_rows(n: int, turn: str) -> int:
    """Window rows reserved for the sweep lane."""
    return _turn_share(n, turn)


def sweep_call_share(calls: int, turn: str) -> int:
    """Judge calls reserved for the sweep lane's clusters."""
    return _turn_share(calls, turn)


# ------------------------------------------------------------------- window


def changed_key(memory: Memory) -> Key:
    """The changed lane's key of a row: ``coalesce(updated_at, created_at), id``."""
    stamp = memory.updated_at if memory.updated_at is not None else memory.created_at
    return (stamp, memory.id)


def sweep_key(memory: Memory) -> Key:
    """The sweep lane's key of a row: ``(created_at, id)``."""
    return (memory.created_at, memory.id)


def _key_literal(key: Key) -> Any:
    return tuple_(literal(key[0], type_=DateTime()), literal(key[1], type_=PG_UUID(as_uuid=True)))


def after_sweep_position(position: Key) -> ColumnElement[bool]:
    """Rows after ``position`` in ``(created_at, id)`` order (#3020).

    A row-value comparison with bound literals typed like the columns, so rows
    with equal timestamps neither repeat nor skip.
    """
    return tuple_(Memory.created_at, Memory.id) > _key_literal(position)


@dataclass
class DedupCoverage:
    """The dedup window of one run and each window row's outcome.

    ``changed`` holds the changed lane's keys in lane order (ascending),
    ``sweep`` the sweep lane's (descending). ``floor`` is the key of the newest
    changed row that did not fit (a backlog), ``exhausted`` that the sweep
    returned fewer rows than its limit. Every outcome starts as ``failure``:
    a phase that raises after the fetch moves no position.
    """

    changed: list[Key]
    sweep: list[Key]
    floor: Key | None
    exhausted: bool
    outcomes: dict[UUID, str] = field(default_factory=dict)

    def lane_rows(self, lane: str, *, returned: bool = True) -> list[tuple[Key, str]]:
        """The lane's rows in lane order with their outcomes; every row is a
        failure when the phase did not return (its savepoint rolled back)."""
        keys = self.changed if lane == LANE_CHANGED else self.sweep
        if not returned:
            return [(key, FAILURE) for key in keys]
        return [(key, self.outcomes.get(key[1], FAILURE)) for key in keys]


@dataclass
class JudgeCoverage:
    """The consolidation judge's rows of one run, in the order it saw them,
    and each row's outcome (``failure`` until the pass finished)."""

    keys: list[Key]
    outcomes: dict[UUID, str] = field(default_factory=dict)

    def rows(self, *, returned: bool = True) -> list[tuple[Key, str]]:
        if not returned:
            return [(key, FAILURE) for key in self.keys]
        return [(key, self.outcomes.get(key[1], FAILURE)) for key in self.keys]


@dataclass
class ApplyCoverage:
    """The supersede-apply phase's rows of one run (#3020).

    ``keys`` are the carriers it read, in ``(created_at, id)`` order;
    ``exhausted`` that no carrier was left after them. Every outcome starts as
    ``failure``: a phase that raises after the read moves nothing.
    """

    keys: list[Key]
    exhausted: bool
    outcomes: dict[UUID, str] = field(default_factory=dict)

    def rows(self, *, returned: bool = True) -> list[tuple[Key, str]]:
        if not returned:
            return [(key, FAILURE) for key in self.keys]
        return [(key, self.outcomes.get(key[1], FAILURE)) for key in self.keys]


@dataclass
class BundleCoverage(ApplyCoverage):
    """The topic bundle phase's unassigned rows of one run (#3245).

    The supersede-apply shape: ``keys`` in ``(created_at, id)`` order,
    ``exhausted`` that no unassigned row was left after them, every outcome
    ``failure`` until the phase decided the row.
    """


def rotate(memories: list[Memory], position: Key | None) -> list[Memory]:
    """``memories`` in ``(created_at, id)`` order, starting after ``position``
    and wrapping (from the oldest when ``position`` is None)."""
    ordered = sorted(memories, key=sweep_key)
    if position is None:
        return ordered
    return [m for m in ordered if sweep_key(m) > position] + [
        m for m in ordered if sweep_key(m) <= position
    ]


async def fetch_window(
    db: AsyncSession,
    eligible: ColumnElement[bool],
    lanes: DedupLanes,
    n: int,
) -> tuple[list[Memory], DedupCoverage]:
    """Read dedup's window: the changed lane, then the sweep lane.

    ``eligible`` is the WHERE every dedup read uses; the two statements here
    only order and bound the rows. The changed lane takes the newest ``k``
    rows changed since its position (one more row tells whether there is a
    backlog); the sweep takes the rest of the ``n`` rows below its position,
    newest first, and is exhausted when it returns fewer than it asked for.
    Row-value comparisons, so rows with equal timestamps neither repeat nor
    skip.
    """
    reserve = reserve_rows(n, lanes.turn)
    k = n - reserve
    changed_rows: list[Memory] = []
    floor: Key | None = None
    if k > 0:
        stamp = func.coalesce(Memory.updated_at, Memory.created_at)
        stmt = select(Memory).where(eligible)
        if lanes.changed.position is not None:
            stmt = stmt.where(tuple_(stamp, Memory.id) > _key_literal(lanes.changed.position))
        stmt = stmt.order_by(stamp.desc(), Memory.id.desc()).limit(k + 1)
        rows = list((await db.execute(stmt)).scalars().all())
        if len(rows) > k:
            floor = changed_key(rows[k])
            rows = rows[:k]
        changed_rows = list(reversed(rows))

    sweep_rows: list[Memory] = []
    exhausted = False
    limit = n - len(changed_rows)
    if limit > 0:
        stmt = select(Memory).where(eligible)
        if changed_rows:
            stmt = stmt.where(Memory.id.not_in([m.id for m in changed_rows]))
        if lanes.sweep.position is not None:
            stmt = stmt.where(
                tuple_(Memory.created_at, Memory.id) < _key_literal(lanes.sweep.position)
            )
        stmt = stmt.order_by(Memory.created_at.desc(), Memory.id.desc()).limit(limit)
        sweep_rows = list((await db.execute(stmt)).scalars().all())
        exhausted = len(sweep_rows) < limit

    window = changed_rows + sweep_rows
    coverage = DedupCoverage(
        changed=[changed_key(m) for m in changed_rows],
        sweep=[sweep_key(m) for m in sweep_rows],
        floor=floor,
        exhausted=exhausted,
        outcomes=dict.fromkeys((m.id for m in window), FAILURE),
    )
    return window, coverage


# --------------------------------------------------------------- positions


@dataclass(frozen=True)
class LanePlan:
    """A lane's new entry and what the run did to it.

    ``skipped_reasons`` counts the rows the stall rule passed by the outcome
    that held them (``failure``, ``oversize_merge``); ``skipped_after_stalls``
    is their sum. ``held_by_oversize_merge`` counts the lane's rows held by an
    oversize merge in this run.
    """

    entry: LaneEntry
    taken: int = 0
    advanced: int = 0
    passed_with_failure: int = 0
    skipped_after_stalls: int = 0
    skipped_reasons: dict[str, int] = field(default_factory=dict)
    held_by_oversize_merge: int = 0
    pass_completed: bool = False


def _prefix_len(rows: list[tuple[Key, str]]) -> int:
    count = 0
    for _key, outcome in rows:
        if outcome not in _MOVES_PAST:
            break
        count += 1
    return count


def _apply_stall_rule(
    entry: LaneEntry, rows: list[tuple[Key, str]], stall_on: frozenset[str]
) -> tuple[list[tuple[Key, str]], int, dict[str, int]]:
    """The rows to plan with, the new stall count, and the rows passed by it.

    A lane whose prefix is empty and whose head row's outcome is one of
    ``stall_on`` stalls; on the run that brings the count to ``STALL_LIMIT``
    its rows with those outcomes count as passed for this run. A non-empty
    prefix resets the count; a head row left for budget keeps it. The passed
    rows are counted per outcome.
    """
    if not rows:
        return rows, entry.stalls, {}
    if _prefix_len(rows) > 0:
        return rows, 0, {}
    if rows[0][1] not in stall_on:
        return rows, entry.stalls, {}
    stalls = entry.stalls + 1
    if stalls < STALL_LIMIT:
        return rows, stalls, {}
    passed = [(key, PASSED if outcome in stall_on else outcome) for key, outcome in rows]
    reasons: dict[str, int] = {}
    for _key, before in rows[: _prefix_len(passed)]:
        if before in stall_on:
            reasons[before] = reasons.get(before, 0) + 1
    return passed, 0, reasons


def _max_key(a: Key | None, b: Key | None) -> Key | None:
    if a is None:
        return b
    if b is None:
        return a
    return max(a, b)


def _min_key(a: Key | None, b: Key | None) -> Key | None:
    if a is None or b is None:
        return None
    return min(a, b)


def plan_changed(
    entry: LaneEntry,
    rows: list[tuple[Key, str]],
    *,
    floor: Key | None,
    now: datetime,
) -> LanePlan:
    """The changed lane's next entry.

    ``rows`` are the lane's rows in lane order (ascending) with their outcomes.
    The position moves to the last row of the settled-or-passed prefix — or,
    when the lane had a backlog, at least to its floor (what is at or below it
    is the sweep's) — but never closer than ``CHANGED_LANE_OVERLAP`` to the
    run's start, and never back. Only a failure at its head is a stall.
    """
    if not rows:
        return LanePlan(entry=entry)
    passed_with_failure = sum(1 for _key, outcome in rows if outcome == PASSED)
    planned, stalls, reasons = _apply_stall_rule(entry, rows, _CHANGED_STALLS)
    prefix = _prefix_len(planned)
    old = entry.position
    base = _max_key(old, floor) if floor is not None else old
    end = planned[prefix - 1][0] if prefix else base
    clamp: Key = (now - CHANGED_LANE_OVERLAP, NIL_UUID)
    new = _max_key(old, _min_key(end, clamp))
    advanced = sum(1 for key, _outcome in rows if new is not None and key <= new)
    return LanePlan(
        entry=replace(
            entry,
            at=new[0] if new is not None else None,
            id=new[1] if new is not None else None,
            stalls=stalls,
        ),
        taken=len(rows),
        advanced=advanced,
        passed_with_failure=passed_with_failure,
        skipped_after_stalls=sum(reasons.values()),
        skipped_reasons=reasons,
        held_by_oversize_merge=sum(1 for _key, outcome in rows if outcome == OVERSIZE_MERGE),
    )


def plan_sweep(
    entry: LaneEntry,
    rows: list[tuple[Key, str]],
    *,
    exhausted: bool,
    count_passes: bool = True,
) -> LanePlan:
    """A sweeping lane's next entry.

    ``rows`` are the lane's rows in lane order with their outcomes. The
    position moves to the last row of the settled-or-passed prefix. When the
    lane was exhausted and every row it took is in the prefix (or it took none
    while its position was set) the pass is complete: the position goes back to
    the start and, with ``count_passes``, ``passes`` grows by one. A head held
    by a failure or by an oversize merge is a stall (only dedup's rows can be
    held by a merge).
    """
    passed_with_failure = sum(1 for _key, outcome in rows if outcome == PASSED)
    planned, stalls, reasons = _apply_stall_rule(entry, rows, _SWEEP_STALLS)
    prefix = _prefix_len(planned)
    position = planned[prefix - 1][0] if prefix else entry.position
    completed = (
        exhausted and prefix == len(planned) and (bool(planned) or entry.position is not None)
    )
    passes = entry.passes
    if completed:
        position = None
        if count_passes:
            passes += 1
    return LanePlan(
        entry=replace(
            entry,
            at=position[0] if position is not None else None,
            id=position[1] if position is not None else None,
            stalls=stalls,
            passes=passes,
        ),
        taken=len(rows),
        advanced=prefix,
        passed_with_failure=passed_with_failure,
        skipped_after_stalls=sum(reasons.values()),
        skipped_reasons=reasons,
        held_by_oversize_merge=sum(1 for _key, outcome in rows if outcome == OVERSIZE_MERGE),
        pass_completed=completed,
    )


def advance_dedup(
    lanes: DedupLanes,
    coverage: DedupCoverage | None,
    *,
    returned: bool,
    now: datetime,
) -> tuple[DedupLanes, dict[str, Any] | None]:
    """Dedup's next lanes and the ``details["coverage"]`` report of the run.

    No window (the phase was skipped, or raised before its fetch): the lanes
    are carried as they are. A phase that did not return moves no position:
    every row of its window counts as a failure (the stall rule applies), and
    a changed-lane backlog is not handed to the sweep (the position does not
    jump to its floor; the next run finds the same backlog). ``turn`` flips
    after every run in which the phase returned.
    """
    if coverage is None:
        return lanes, None
    floor = coverage.floor if returned else None
    changed = plan_changed(
        lanes.changed,
        coverage.lane_rows(LANE_CHANGED, returned=returned),
        floor=floor,
        now=now,
    )
    sweep = plan_sweep(
        lanes.sweep,
        coverage.lane_rows(LANE_SWEEP, returned=returned),
        exhausted=coverage.exhausted,
    )
    turn = lanes.turn
    if returned:
        turn = LANE_SWEEP if turn == LANE_CHANGED else LANE_CHANGED
    reasons = dict(changed.skipped_reasons)
    for outcome, count in sweep.skipped_reasons.items():
        reasons[outcome] = reasons.get(outcome, 0) + count
    report = {
        LANE_CHANGED: {
            "taken": changed.taken,
            "advanced": changed.advanced,
            "backlog_left_to_sweep": floor is not None,
            "passed_with_failure": changed.passed_with_failure,
        },
        LANE_SWEEP: {
            "taken": sweep.taken,
            "advanced": sweep.advanced,
            "pass_completed": sweep.pass_completed,
            "passes": sweep.entry.passes,
            "passed_with_failure": sweep.passed_with_failure,
            "held_by_oversize_merge": sweep.held_by_oversize_merge,
        },
        "skipped_after_stalls": changed.skipped_after_stalls + sweep.skipped_after_stalls,
        # What held the rows the stall rule passed: ``failure`` or (sweep
        # only) ``oversize_merge``. Zero counts are left out.
        "skipped_after_stalls_reasons": reasons,
    }
    if report["skipped_after_stalls"]:
        logger.info(
            "sleep_coverage_passed_after_stalls",
            phase="dedup_merge",
            rows=report["skipped_after_stalls"],
            reasons=reasons,
        )
    return DedupLanes(changed=changed.entry, sweep=sweep.entry, turn=turn), report


def advance_judge(
    entry: LaneEntry,
    coverage: JudgeCoverage | None,
    *,
    returned: bool,
) -> tuple[LaneEntry, dict[str, Any] | None]:
    """The consolidation judge's next position and its ``details["coverage"]``.

    The rows it saw this run, in that order, are planned like a sweep that is
    always exhausted: the position moves to the last settled-or-passed row,
    or back to the start when every borderline row was judged. No pass count.
    The report counts the rows the stall rule passed, as dedup's does.
    """
    if coverage is None:
        return entry, None
    plan = plan_sweep(entry, coverage.rows(returned=returned), exhausted=True, count_passes=False)
    if plan.skipped_after_stalls:
        logger.info(
            "sleep_coverage_passed_after_stalls",
            phase="consolidation",
            rows=plan.skipped_after_stalls,
        )
    return plan.entry, {
        "judge": {"taken": plan.taken, "advanced": plan.advanced},
        "skipped_after_stalls": plan.skipped_after_stalls,
    }


def advance_apply(
    entry: LaneEntry,
    coverage: ApplyCoverage | None,
    *,
    returned: bool,
) -> tuple[LaneEntry, dict[str, Any] | None]:
    """The supersede-apply phase's next position and its ``details["coverage"]`` (#3020).

    A sweep in ``(created_at, id)`` order that counts its passes: the position
    moves to the last settled-or-passed row, and back to the start (one more
    pass) when the read was exhausted and every row it took moved. No rows
    read (the phase was skipped, or raised before its read): the entry is
    carried. A phase that did not return moves nothing; the stall rule passes
    a failing head after ``STALL_LIMIT`` runs.
    """
    if coverage is None:
        return entry, None
    plan = plan_sweep(entry, coverage.rows(returned=returned), exhausted=coverage.exhausted)
    if plan.skipped_after_stalls:
        logger.info(
            "sleep_coverage_passed_after_stalls",
            phase="supersede_apply",
            rows=plan.skipped_after_stalls,
        )
    return plan.entry, {
        LANE_SWEEP: {
            "taken": plan.taken,
            "advanced": plan.advanced,
            "pass_completed": plan.pass_completed,
            "passes": plan.entry.passes,
        },
        "skipped_after_stalls": plan.skipped_after_stalls,
    }


def advance_bundle(
    entry: LaneEntry,
    coverage: BundleCoverage | None,
    *,
    returned: bool,
) -> tuple[LaneEntry, dict[str, Any] | None]:
    """The topic bundle phase's next position and its ``details["coverage"]`` (#3245).

    The supersede-apply sweep (:func:`advance_apply`) over the phase's own
    rows: the position moves to the last settled-or-passed row, back to the
    start with one more pass when the read was exhausted, and nothing moves
    when the phase did not return.
    """
    if coverage is None:
        return entry, None
    plan = plan_sweep(entry, coverage.rows(returned=returned), exhausted=coverage.exhausted)
    if plan.skipped_after_stalls:
        logger.info(
            "sleep_coverage_passed_after_stalls",
            phase="topic_bundle",
            rows=plan.skipped_after_stalls,
        )
    return plan.entry, {
        LANE_SWEEP: {
            "taken": plan.taken,
            "advanced": plan.advanced,
            "pass_completed": plan.pass_completed,
            "passes": plan.entry.passes,
        },
        "skipped_after_stalls": plan.skipped_after_stalls,
    }
