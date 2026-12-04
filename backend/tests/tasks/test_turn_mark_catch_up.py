"""#3098: the scheduled catch-up of the user-fact mark for stored turns, no database.

The order (round-robin over the contexts, oldest waiting turn first), the
age floor, the bounds (a step per visit, the wall clock), the workspace cap,
the blocked contexts, a failing context, and the result. Each step is
``run_user_fact_backfill`` in its turns mode, scripted here; the run against
Postgres is pinned in tests/integration/test_turn_mark_catch_up_db.py.
"""

from __future__ import annotations

import time
from dataclasses import asdict, fields
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch
from uuid import UUID, uuid4

import pytest
from sqlalchemy.dialects import postgresql

from tasks import user_fact_backfill as backfill
from tasks.user_fact_backfill import TurnMarkCatchUp, UserFactBackfill, run_turn_mark_catch_up

NOW = datetime(2026, 11, 2, 2, 30)


class _Rows:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def all(self) -> list[Any]:
        return list(self._rows)


class _Db:
    def __init__(self, contexts: list[Any]) -> None:
        self.contexts = contexts
        self.statements: list[Any] = []
        self.commits = 0
        self.rollbacks = 0

    async def execute(self, stmt: Any) -> _Rows:
        self.statements.append(stmt)
        return _Rows(self.contexts)

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        self.rollbacks += 1


def _ctx(ws: UUID, waiting: int, age_hours: int) -> SimpleNamespace:
    return SimpleNamespace(
        workspace_id=ws,
        context_id=uuid4(),
        waiting=waiting,
        oldest=NOW - timedelta(hours=age_hours),
    )


class _Steps:
    """``run_user_fact_backfill`` scripted per context.

    ``rows[context_id]`` is how many rows wait; each step judges up to its
    limit (all ``marked``) unless ``script[context_id]`` names what the next
    step returns instead (``"cap"``, ``"blocked:<reason>"``, ``"raise"``,
    another ``STOPPED_*``).
    """

    def __init__(self, rows: dict[UUID, int], script: dict[UUID, list[str]] | None = None):
        self.rows = dict(rows)
        self.script = script or {}
        self.order: list[UUID] = []
        self.calls: list[dict[str, Any]] = []

    async def __call__(self, db, context_id, *, dry_run, limit, resume, turns, session_factory):
        assert dry_run is False
        self.order.append(context_id)
        self.calls.append({"limit": limit, "resume": resume, "turns": turns})
        result = UserFactBackfill(dry_run=False)
        script = self.script.get(context_id) or []
        if script:
            action = script.pop(0)
            if action == "raise":
                raise RuntimeError("step failed")
            if action.startswith("blocked:"):
                result.blocked = action.split(":", 1)[1]
                return result
            result.stopped = action
            return result
        left = self.rows.get(context_id, 0)
        taken = min(left, limit)
        self.rows[context_id] = left - taken
        result.processed = result.marked = taken
        result.last_created_at = NOW - timedelta(hours=10) + timedelta(minutes=len(self.order))
        result.last_id = uuid4()
        result.complete = self.rows[context_id] == 0
        return result


async def _run(
    contexts, steps: _Steps, *, at_start: dict[UUID, str] | None = None, **kw
) -> tuple[TurnMarkCatchUp, _Db]:
    """``at_start[context_id]``: what the check at the run's start answers
    (a blocker, or ``"raise"``); ``None`` for every other context."""
    db = _Db(contexts)
    checked: list[UUID] = []

    async def blocked(_db, context_id):
        checked.append(context_id)
        answer = (at_start or {}).get(context_id)
        if answer == "raise":
            raise RuntimeError("check failed")
        return answer

    with (
        patch.object(backfill, "run_user_fact_backfill", steps),
        patch.object(backfill, "_blocked", blocked),
    ):
        result = await run_turn_mark_catch_up(db, now=NOW, **kw)  # type: ignore[arg-type]
    db.checked = checked  # type: ignore[attr-defined]
    return result, db


# ----------------------------------------------------------------- order


@pytest.mark.asyncio
async def test_a_small_backlog_is_served_in_the_first_pass():
    """Round-robin: one step per context per pass, so the 3 rows of B are
    judged before the second step of A's 120 (D4)."""
    a = _ctx(uuid4(), 120, 30)
    b = _ctx(uuid4(), 3, 20)
    steps = _Steps({a.context_id: 120, b.context_id: 3})
    result, _db = await _run([a, b], steps)
    assert steps.order == [a.context_id, b.context_id, a.context_id, a.context_id]
    assert [c["limit"] for c in steps.calls] == [backfill.CATCH_UP_STEP] * 4
    assert (result.judged, result.marked, result.waiting) == (123, 123, 123)
    assert (result.contexts, result.truncated) == (2, 0)


@pytest.mark.asyncio
async def test_each_step_resumes_after_the_last_row_of_the_one_before():
    a = _ctx(uuid4(), 120, 30)
    steps = _Steps({a.context_id: 120})
    await _run([a], steps)
    assert steps.calls[0]["resume"] is None
    assert steps.calls[1]["resume"] is not None and steps.calls[2]["resume"] is not None
    assert steps.calls[1]["resume"] != steps.calls[2]["resume"]


@pytest.mark.asyncio
async def test_the_walk_takes_only_turns_older_than_an_hour():
    a = _ctx(uuid4(), 1, 30)
    steps = _Steps({a.context_id: 1})
    await _run([a], steps)
    walk = steps.calls[0]["turns"]
    assert walk.workspace_id == a.workspace_id
    assert walk.created_before == NOW - timedelta(seconds=backfill.CATCH_UP_MIN_AGE_SECONDS)
    assert backfill.CATCH_UP_MIN_AGE_SECONDS == 3600


def test_the_contexts_statement():
    sql = str(
        backfill.waiting_turn_contexts_stmt(NOW - timedelta(hours=1)).compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )
    assert "memories.source = 'conversation_turn'" in sql
    assert "memories.deleted_at IS NULL" in sql
    assert "memories.user_fact IS NULL" in sql
    assert "memories.embedding_status = 'success'" in sql
    assert "memories.created_at < '2026-11-02 01:30:00'" in sql
    assert "contexts.deleted_at IS NULL" in sql
    # #3098: a soft-deleted workspace keeps its contexts and rows.
    assert "JOIN workspaces ON workspaces.id = memories.workspace_id" in sql
    assert "workspaces.deleted_at IS NULL" in sql
    assert "GROUP BY memories.workspace_id, memories.context_id" in sql
    assert sql.rstrip().endswith("ORDER BY oldest, memories.context_id")


# ---------------------------------------------------------------- bounds


@pytest.mark.asyncio
async def test_a_capped_workspace_is_done_for_the_run_and_another_goes_on():
    ws = uuid4()
    a1 = _ctx(ws, 10, 30)
    other = _ctx(uuid4(), 10, 25)
    a2 = _ctx(ws, 10, 20)
    steps = _Steps(
        {a1.context_id: 10, other.context_id: 10, a2.context_id: 10},
        {a1.context_id: [backfill.STOPPED_CAP]},
    )
    result, _db = await _run([a1, other, a2], steps)
    assert steps.order == [a1.context_id, other.context_id]
    assert result.capped_workspaces == 1
    assert result.judged == 10


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["workspace_deleted", "lane_off", "context_off", "plan"])
async def test_a_context_blocked_at_the_start_gets_no_step_and_is_counted(reason):
    blocked = _ctx(uuid4(), 7, 30)
    ok = _ctx(uuid4(), 2, 20)
    steps = _Steps({ok.context_id: 2})
    result, db = await _run([blocked, ok], steps, at_start={blocked.context_id: reason})
    assert db.checked == [blocked.context_id, ok.context_id]
    assert steps.order == [ok.context_id]
    assert (result.contexts, result.blocked, result.waiting, result.judged) == (2, 1, 2, 2)


@pytest.mark.asyncio
async def test_a_context_blocked_after_the_start_is_counted_once():
    """Its turns were waiting when the run started; its step sends nothing."""
    later = _ctx(uuid4(), 7, 30)
    ok = _ctx(uuid4(), 2, 20)
    steps = _Steps({ok.context_id: 2}, {later.context_id: ["blocked:lane_off"]})
    result, _db = await _run([later, ok], steps)
    assert steps.order == [later.context_id, ok.context_id]
    assert (result.contexts, result.blocked, result.waiting, result.judged) == (2, 1, 9, 2)


@pytest.mark.asyncio
async def test_a_failing_check_at_the_start_leaves_that_context_out():
    bad = _ctx(uuid4(), 7, 30)
    ok = _ctx(uuid4(), 2, 20)
    steps = _Steps({ok.context_id: 2})
    with patch.object(backfill, "logger") as log:
        result, db = await _run([bad, ok], steps, at_start={bad.context_id: "raise"})
    assert steps.order == [ok.context_id]
    assert db.rollbacks == 1
    assert (result.contexts, result.blocked, result.waiting) == (2, 0, 2)
    failed = [
        c for c in log.warning.call_args_list if c.args == ("turn_mark_catch_up_context_failed",)
    ]
    assert len(failed) == 1


# ---------------------------------------------------------------- waiting


@pytest.mark.asyncio
async def test_waiting_counts_the_contexts_of_a_capped_workspace_the_run_skipped():
    """#3098: the backlog, not only what the run stepped into."""
    ws = uuid4()
    a1 = _ctx(ws, 10, 30)
    a2 = _ctx(ws, 1000, 25)
    other = _ctx(uuid4(), 10, 20)
    steps = _Steps(
        {a1.context_id: 10, a2.context_id: 1000, other.context_id: 10},
        {a1.context_id: [backfill.STOPPED_CAP]},
    )
    result, _db = await _run([a1, a2, other], steps)
    assert a2.context_id not in steps.order
    assert result.waiting == 1020
    assert (result.contexts, result.capped_workspaces) == (3, 1)


@pytest.mark.asyncio
async def test_waiting_counts_the_contexts_the_budget_cut():
    a = _ctx(uuid4(), 120, 30)
    b = _ctx(uuid4(), 5000, 20)
    steps = _Steps({a.context_id: 120, b.context_id: 5000})
    result, _db = await _run([a, b], steps, deadline=time.monotonic() - 1)
    assert steps.order == [a.context_id]
    assert (result.waiting, result.truncated, result.contexts) == (5120, 1, 2)


# ---------------------------------------------------------------- run stops


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stopped", "field"),
    [
        (backfill.STOPPED_NO_PROVIDER, "stopped_no_provider"),
        (backfill.STOPPED_MARK_OFF, "stopped_mark_off"),
    ],
)
async def test_a_deployment_wide_stop_ends_the_run(stopped, field):
    a = _ctx(uuid4(), 100, 30)
    b = _ctx(uuid4(), 100, 20)
    steps = _Steps({a.context_id: 100, b.context_id: 100}, {a.context_id: [stopped]})
    with patch.object(backfill, "logger") as log:
        result, _db = await _run([a, b], steps)
    assert steps.order == [a.context_id]
    assert getattr(result, field) == 1
    others = {f for f in backfill.CATCH_UP_RUN_STOPS.values() if f != field}
    assert all(getattr(result, f) == 0 for f in others)
    assert result.waiting == 200
    stops = [c for c in log.warning.call_args_list if c.args == ("turn_mark_catch_up_stopped",)]
    assert [c.kwargs for c in stops] == [{"reason": stopped}]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stopped", "field"),
    [
        (backfill.STOPPED_JUDGE_FAILING, "judge_failing_contexts"),
        (backfill.STOPPED_VECTOR_STORE, "vector_store_contexts"),
    ],
)
async def test_a_failing_judge_or_payload_write_ends_only_its_context(stopped, field):
    """#3098: the judge call resolves the context's or workspace's stored key
    first, and the payload goes to the context's collection, so neither reason
    is deployment-wide. A context whose key was revoked keeps its turns without
    a verdict and drifts to the front of every run: it must not keep the other
    contexts, its workspace's included, from being judged."""
    ws = uuid4()
    broken = _ctx(ws, 100, 30)
    sibling = _ctx(ws, 100, 25)
    other = _ctx(uuid4(), 100, 20)
    steps = _Steps(
        {broken.context_id: 100, sibling.context_id: 100, other.context_id: 100},
        {broken.context_id: [stopped]},
    )
    with patch.object(backfill, "logger") as log:
        result, _db = await _run([broken, sibling, other], steps)
    assert steps.order.count(broken.context_id) == 1
    assert steps.order.count(sibling.context_id) == 2
    assert steps.order.count(other.context_id) == 2
    assert getattr(result, field) == 1
    assert result.judged == 200
    assert (result.stopped_no_provider, result.stopped_mark_off) == (0, 0)
    assert not [c for c in log.warning.call_args_list if c.args == ("turn_mark_catch_up_stopped",)]
    ended = [
        c for c in log.warning.call_args_list if c.args == ("turn_mark_catch_up_context_stopped",)
    ]
    assert [c.kwargs for c in ended] == [
        {
            "context_id": str(broken.context_id),
            "workspace_id": str(ws),
            "reason": stopped,
        }
    ]


@pytest.mark.asyncio
async def test_failing_contexts_are_counted_each():
    a = _ctx(uuid4(), 10, 30)
    b = _ctx(uuid4(), 10, 25)
    c = _ctx(uuid4(), 10, 20)
    steps = _Steps(
        {c.context_id: 10},
        {
            a.context_id: [backfill.STOPPED_JUDGE_FAILING],
            b.context_id: [backfill.STOPPED_JUDGE_FAILING],
        },
    )
    result, _db = await _run([a, b, c], steps)
    assert steps.order == [a.context_id, b.context_id, c.context_id]
    assert (result.judge_failing_contexts, result.vector_store_contexts) == (2, 0)
    assert result.judged == 10


@pytest.mark.asyncio
async def test_mark_off_at_the_start_ends_the_run_before_any_step():
    a = _ctx(uuid4(), 3, 30)
    b = _ctx(uuid4(), 4, 20)
    steps = _Steps({a.context_id: 3, b.context_id: 4})
    result, _db = await _run([a, b], steps, at_start={a.context_id: "mark_off"})
    assert steps.order == []
    assert (result.stopped_mark_off, result.blocked, result.judged) == (1, 0, 0)


@pytest.mark.asyncio
async def test_mark_off_found_by_a_step_ends_the_run():
    a = _ctx(uuid4(), 3, 30)
    b = _ctx(uuid4(), 4, 20)
    steps = _Steps({b.context_id: 4}, {a.context_id: ["blocked:mark_off"]})
    result, _db = await _run([a, b], steps)
    assert steps.order == [a.context_id]
    assert (result.stopped_mark_off, result.blocked) == (1, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stopped",
    [
        backfill.STOPPED_LANE_OFF,
        backfill.STOPPED_CONTEXT_OFF,
        backfill.STOPPED_PLAN,
    ],
)
async def test_a_stopped_step_ends_that_context(stopped):
    a = _ctx(uuid4(), 100, 30)
    b = _ctx(uuid4(), 100, 20)
    steps = _Steps({a.context_id: 100, b.context_id: 100}, {a.context_id: [stopped]})
    result, _db = await _run([a, b], steps)
    assert steps.order.count(a.context_id) == 1
    assert steps.order.count(b.context_id) == 2
    assert result.judged == 100


@pytest.mark.asyncio
async def test_a_past_deadline_ends_the_run_after_one_step():
    a = _ctx(uuid4(), 120, 30)
    b = _ctx(uuid4(), 3, 20)
    steps = _Steps({a.context_id: 120, b.context_id: 3})
    result, _db = await _run([a, b], steps, deadline=time.monotonic() - 1)
    assert steps.order == [a.context_id]
    assert result.truncated == 1
    assert result.judged == backfill.CATCH_UP_STEP


@pytest.mark.asyncio
async def test_a_failing_context_is_rolled_back_and_the_next_runs():
    bad = _ctx(uuid4(), 5, 30)
    good = _ctx(uuid4(), 5, 20)
    steps = _Steps({good.context_id: 5}, {bad.context_id: ["raise"]})
    with patch.object(backfill, "logger") as log:
        result, db = await _run([bad, good], steps)
    assert db.rollbacks == 1
    assert result.judged == 5
    assert steps.order == [bad.context_id, good.context_id]
    failed = [
        c for c in log.warning.call_args_list if c.args == ("turn_mark_catch_up_context_failed",)
    ]
    assert len(failed) == 1
    assert failed[0].kwargs["error_class"] == "RuntimeError"


@pytest.mark.asyncio
async def test_nothing_waiting_does_nothing():
    steps = _Steps({})
    result, db = await _run([], steps)
    assert steps.order == []
    assert asdict(result) == {f.name: 0 for f in fields(TurnMarkCatchUp)}
    assert db.commits >= 1


@pytest.mark.asyncio
async def test_the_done_event_carries_the_counts():
    a = _ctx(uuid4(), 2, 30)
    steps = _Steps({a.context_id: 2})
    with patch.object(backfill, "logger") as log:
        result, _db = await _run([a], steps)
    done = [c for c in log.info.call_args_list if c.args == ("turn_mark_catch_up_done",)]
    assert len(done) == 1
    assert done[0].kwargs == asdict(result)


def test_the_result_is_integer_counts_in_order():
    names = [f.name for f in fields(TurnMarkCatchUp)]
    assert names == [
        "contexts",
        "blocked",
        "waiting",
        "judged",
        "marked",
        "failed",
        "capped_workspaces",
        "judge_failing_contexts",
        "vector_store_contexts",
        "truncated",
        "stopped_no_provider",
        "stopped_mark_off",
    ]
    assert all(isinstance(v, int) for v in asdict(TurnMarkCatchUp()).values())


def test_the_bounds():
    assert (backfill.CATCH_UP_STEP, backfill.CATCH_UP_RUN_BUDGET_SECONDS) == (50, 2400)
