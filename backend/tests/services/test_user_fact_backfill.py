"""The user-fact mark backfill (#3068), without a database.

The two reads, the walk, the pre-checks, the hand-over to ``mark_memory``,
the outcomes, the breakers and the cursor. ``mark_memory`` is scripted; the
pass against Postgres is pinned in
tests/integration/test_3068_user_fact_backfill_db.py.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any, get_args
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import pytest
from sqlalchemy.dialects import postgresql

from services import user_fact_mark
from services.supersede_verify import embedded_text_digest
from tasks import user_fact_backfill as backfill
from tasks.user_fact_backfill import (
    ROW_OUTCOMES,
    RUN_STOPS,
    backfill_page_query,
    backfill_text_query,
    run_user_fact_backfill,
)

CONTEXT = uuid4()
SUMMARY = "The user has a knee injury"
CONTENT = "Stairs hurt since the fall."
DIGEST = embedded_text_digest(SUMMARY, CONTENT)


def _row(age: int, **kw: Any) -> SimpleNamespace:
    """A row created ``age`` minutes before a fixed instant (older = larger)."""
    memory_id = kw.pop("id", None) or uuid4()
    base: dict[str, Any] = {
        "id": memory_id,
        "created_at": datetime(2026, 11, 1, 12, 0) - timedelta(minutes=age),
        "type": "note",
        "details": None,
        "source_type": "manual",
        "deleted_at": None,
        "embedding_suppressed_at": None,
        "summary_embedding_id": memory_id,
        "resource_id": None,
        "resource_doc_id": None,
        "resource_version": None,
        "summary": SUMMARY,
        "content": CONTENT,
        "user_fact": None,
        "user_fact_digest": None,
    }
    base.update(kw)
    return SimpleNamespace(**base)


def _marked(age: int) -> SimpleNamespace:
    return _row(age, user_fact=True, user_fact_digest=DIGEST)


def _judged(age: int) -> SimpleNamespace:
    return _row(age, user_fact=False, user_fact_digest=DIGEST)


class _Result:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def all(self) -> list[Any]:
        return list(self._rows)


class _Db:
    """The walk's session over a list of rows.

    The two queries are replaced by tuples (``("page", resume, page)``,
    ``("text", ids)``) so the session can answer them; ``in_tx`` says whether
    a read happened since the last commit.
    """

    def __init__(self, rows: list[Any], *, missing: set[UUID] | None = None, exists=True):
        self.rows = sorted(rows, key=lambda r: (r.created_at, r.id), reverse=True)
        self.missing = missing or set()
        self.exists = exists
        self.page_reads: list[tuple[Any, int]] = []
        self.text_reads: list[list[UUID]] = []
        self.commits = 0
        self.in_tx = False
        self.fail_page_read = False

    async def scalar(self, _stmt: Any) -> Any:
        self.in_tx = True
        return CONTEXT if self.exists else None

    async def execute(self, query: Any) -> _Result:
        self.in_tx = True
        kind = query[0]
        if kind == "page":
            _, resume, page = query
            if self.fail_page_read:
                raise RuntimeError("page read failed")
            self.page_reads.append((resume, page))
            rows = [r for r in self.rows if resume is None or (r.created_at, r.id) < tuple(resume)]
            return _Result(rows[:page])
        _, ids = query
        self.text_reads.append(list(ids))
        return _Result([r for r in self.rows if r.id in ids and r.id not in self.missing])

    async def commit(self) -> None:
        self.commits += 1
        self.in_tx = False


class _Mark:
    """``mark_memory``, scripted: an outcome per id, else ``default``."""

    def __init__(self, db: _Db, outcomes: dict[UUID, Any] | None = None, default="marked"):
        self.db = db
        self.outcomes = outcomes or {}
        self.default = default
        self.calls: list[UUID] = []
        self.lanes: list[str] = []
        self.open_tx: list[bool] = []

    async def __call__(self, memory_id, *, lane, session_factory=None, slots=None):
        assert slots is None
        self.calls.append(memory_id)
        self.lanes.append(lane)
        self.open_tx.append(self.db.in_tx)
        outcome = self.outcomes.get(memory_id, self.default)
        if isinstance(outcome, list):
            return outcome.pop(0)
        return outcome


def _patches(
    mark: _Mark | None = None,
    *,
    enabled: bool = True,
    lane_on: bool = True,
    context_on: bool = True,
    plan_ok: bool | None = True,
):
    from contextlib import ExitStack

    stack = ExitStack()
    stack.enter_context(
        patch.object(
            backfill,
            "backfill_page_query",
            lambda context_id, *, resume, page=500: ("page", resume, page),
        )
    )
    stack.enter_context(
        patch.object(backfill, "backfill_text_query", lambda context_id, ids: ("text", ids))
    )
    stack.enter_context(patch.object(user_fact_mark, "mark_enabled", return_value=enabled))
    stack.enter_context(
        patch.object(user_fact_mark, "workspace_deleted", AsyncMock(return_value=False))
    )
    # #3095: context_block answers the lane switch and the context's setting.
    block = "lane_off" if not lane_on else (None if context_on else "context_off")
    stack.enter_context(
        patch.object(user_fact_mark, "context_block", AsyncMock(return_value=block))
    )
    if plan_ok is not None:
        stack.enter_context(
            patch(
                "services.user_fact_mark_policy.mark_runs_for_context",
                AsyncMock(return_value=plan_ok),
            )
        )
    stack.enter_context(patch.object(user_fact_mark, "mark_memory", mark or _Mark(_Db([]))))
    return stack


async def _run(db: _Db, mark: _Mark | None = None, **kw: Any) -> backfill.UserFactBackfill:
    dry_run = kw.pop("dry_run", False)
    patch_kw = {k: kw.pop(k) for k in ("enabled", "lane_on", "context_on", "plan_ok") if k in kw}
    with _patches(mark or _Mark(db), **patch_kw):
        return await run_user_fact_backfill(db, CONTEXT, dry_run=dry_run, **kw)


# ----------------------------------------------------------------- queries


def _sql(query: Any) -> str:
    return str(query.compile(dialect=postgresql.dialect()))


def test_the_page_query_reads_no_text_newest_first():
    resume = (datetime(2026, 11, 1, 12, 0), uuid4())
    query = backfill_page_query(CONTEXT, resume=resume, page=500)
    names = [c.name for c in query.selected_columns]
    assert names == [
        "id",
        "created_at",
        "type",
        "details",
        "source_type",
        "deleted_at",
        "embedding_suppressed_at",
        "summary_embedding_id",
        "resource_id",
        "resource_doc_id",
        "resource_version",
    ]
    for text_column in ("summary", "content", "user_fact", "user_fact_digest"):
        assert text_column not in names
    sql = _sql(query)
    assert "memories.context_id = " in sql
    assert "memories.deleted_at IS NULL" in sql
    assert "memories.embedding_status = " in sql
    assert "memories.embedding_suppressed_at IS NULL" in sql
    assert "memories.type NOT IN" in sql
    assert "memories.source_type != " in sql
    assert "(memories.created_at, memories.id) < (" in sql
    assert "ORDER BY memories.created_at DESC, memories.id DESC" in sql
    assert "md5" not in sql.lower()
    params = query.compile(dialect=postgresql.dialect()).params
    lists = [v for v in params.values() if isinstance(v, list)]
    assert lists == [sorted(user_fact_mark.SKIPPED_TYPES)]
    assert sorted(v for v in params.values() if isinstance(v, str)) == ["connector", "success"]
    assert 500 in params.values()


def test_the_page_query_without_a_cursor_has_no_keyset():
    assert "(memories.created_at, memories.id) <" not in _sql(
        backfill_page_query(CONTEXT, resume=None)
    )


def test_the_text_query_reads_the_text_of_the_ids_under_the_same_filter():
    query = backfill_text_query(CONTEXT, [uuid4(), uuid4()])
    names = [c.name for c in query.selected_columns]
    for column in ("summary", "content", "user_fact", "user_fact_digest", "id", "created_at"):
        assert column in names
    sql = _sql(query)
    assert "memories.id IN" in sql
    assert "memories.embedding_suppressed_at IS NULL" in sql
    assert "memories.type NOT IN" in sql
    assert "memories.embedding_status = " in sql
    assert "md5" not in sql.lower()


# -------------------------------------------------------------------- reads


@pytest.mark.asyncio
async def test_the_text_read_asks_only_for_eligible_ids_and_at_most_text_rows():
    from services.resource_indexer import resource_point_id

    due = [_row(i) for i in range(5)]
    guardrail = _row(10, details={"tool_trigger": {"tools": ["Bash"]}})
    indexer = _row(
        11,
        resource_id="r",
        resource_doc_id="d",
        resource_version=1,
        summary_embedding_id=resource_point_id("r", "d", 1),
    )
    db = _Db([*due, guardrail, indexer])
    with patch.object(backfill, "TEXT_ROWS", 2):
        result = await _run(db, dry_run=True)
    asked = [i for read in db.text_reads for i in read]
    assert guardrail.id not in asked and indexer.id not in asked
    assert all(len(read) <= 2 for read in db.text_reads)
    assert sorted(asked) == sorted(r.id for r in due)
    assert result.due == 5 and result.examined == 7


@pytest.mark.asyncio
async def test_a_row_missing_from_the_text_read_is_passed_over():
    newest, gone, oldest = _row(0), _row(1), _row(2)
    db = _Db([newest, gone, oldest], missing={gone.id})
    mark = _Mark(db)
    result = await _run(db, mark)
    assert mark.calls == [newest.id, oldest.id]
    assert result.complete is True
    assert (result.last_created_at, result.last_id) == (oldest.created_at, oldest.id)


@pytest.mark.asyncio
async def test_paging_reads_each_page_after_the_last_row_of_the_one_before():
    rows = [_row(i) for i in range(5)]
    db = _Db(rows)
    mark = _Mark(db)
    with patch.object(backfill, "PAGE_ROWS", 2):
        result = await _run(db, mark)
    assert db.page_reads == [
        (None, 2),
        ((rows[1].created_at, rows[1].id), 2),
        ((rows[3].created_at, rows[3].id), 2),
    ]
    assert mark.calls == [r.id for r in rows]
    # The walk's session holds no transaction while a memory is judged.
    assert mark.open_tx == [False] * 5
    assert result.complete is True and result.marked == 5


# --------------------------------------------------------------------- plan


@pytest.mark.asyncio
async def test_a_plain_plan_counts_the_whole_range_and_hands_nothing_over():
    rows = [_row(0), _judged(1), _marked(2), _row(3), _row(4, type="fact"), _row(5)]
    db = _Db(rows)
    mark = _Mark(db)
    with patch.object(backfill, "PAGE_ROWS", 2):
        result = await _run(db, mark, dry_run=True, limit=2)
    assert mark.calls == []
    assert result.due == 3 and result.marked_before == 1
    assert result.planned == 2 == min(2, result.due)
    assert result.examined == 6 and result.complete is True
    assert result.processed == 0 and result.last_id is None


@pytest.mark.asyncio
async def test_the_planning_pass_of_an_apply_stops_at_the_limit():
    rows = [_row(i) for i in range(6)]
    db = _Db(rows)
    with patch.object(backfill, "PAGE_ROWS", 2):
        result = await _run(db, dry_run=True, limit=2, whole_range=False)
    assert result.planned == 2 and result.complete is False
    # The first page held both: no further page or text read.
    assert db.page_reads == [(None, 2)]
    assert len(db.text_reads) == 1


@pytest.mark.asyncio
async def test_the_planning_pass_with_fewer_work_rows_than_the_limit_reads_to_the_end():
    db = _Db([_row(0), _judged(1), _row(2)])
    result = await _run(db, dry_run=True, limit=5, whole_range=False)
    assert result.planned == 2 and result.complete is True


@pytest.mark.asyncio
async def test_a_reassert_plan_counts_the_marks():
    db = _Db([_row(0), _marked(1), _marked(2), _judged(3)])
    result = await _run(db, dry_run=True, reassert=True)
    assert result.planned == 2 and result.marked_before == 2 and result.due == 1


# ----------------------------------------------------------------- blocked


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kw", "blocked"),
    [
        ({"enabled": False, "lane_on": False, "context_on": False, "plan_ok": False}, "mark_off"),
        ({"lane_on": False, "context_on": False, "plan_ok": False}, "lane_off"),
        ({"context_on": False, "plan_ok": False}, "context_off"),
        ({"plan_ok": False}, "plan"),
    ],
    ids=["mark-off", "lane-off", "context-off", "plan"],
)
async def test_blocked_in_the_order_the_judgement_checks(kw, blocked):
    # A plain plan still counts the rows.
    db = _Db([_row(0), _row(1)])
    plan = await _run(db, dry_run=True, **kw)
    assert plan.blocked == blocked and plan.due == 2 and plan.planned == 2
    # The planning pass of an apply reads no row.
    db = _Db([_row(0), _row(1)])
    planning = await _run(db, dry_run=True, whole_range=False, **kw)
    assert planning.blocked == blocked and db.page_reads == [] and planning.planned == 0
    # The apply hands nothing over.
    db = _Db([_row(0), _row(1)])
    mark = _Mark(db)
    applied = await _run(db, mark, **kw)
    assert applied.blocked == blocked
    assert mark.calls == [] and db.page_reads == []
    assert applied.processed == 0 and applied.complete is False


@pytest.mark.asyncio
async def test_with_the_gate_off_no_plan_is_read():
    from services import user_fact_mark_policy

    db = _Db([_row(0)])
    plan_read = AsyncMock(return_value="free")
    with (
        _patches(_Mark(db), plan_ok=None),
        patch.object(user_fact_mark_policy, "mark_gated", return_value=False),
        patch.object(user_fact_mark_policy, "context_plan_name", plan_read),
    ):
        result = await run_user_fact_backfill(db, CONTEXT, dry_run=True)
    assert result.blocked is None and result.due == 1
    plan_read.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_unknown_or_deleted_context_is_refused():
    db = _Db([_row(0)], exists=False)
    with pytest.raises(ValueError, match=f"context {CONTEXT} not found"):
        await _run(db)


# -------------------------------------------------------------------- apply


@pytest.mark.asyncio
async def test_only_due_rows_are_handed_over_newest_first_on_the_bulk_lane():
    due_new, judged, marked, ineligible, due_old = (
        _row(0),
        _judged(1),
        _marked(2),
        _row(3, type="Time"),
        _row(4, user_fact=True, user_fact_digest=embedded_text_digest("old", "")),
    )
    db = _Db([due_old, ineligible, marked, judged, due_new])
    mark = _Mark(db)
    result = await _run(db, mark)
    assert mark.calls == [due_new.id, due_old.id]
    assert mark.lanes == ["bulk", "bulk"]
    assert result.marked == 2 and result.processed == 2 and result.complete is True
    assert result.examined == 5


@pytest.mark.asyncio
async def test_reassert_hands_over_only_valid_marks():
    due, marked_a, judged, marked_b = _row(0), _marked(1), _judged(2), _marked(3)
    db = _Db([due, marked_a, judged, marked_b])
    mark = _Mark(db, default="reasserted")
    result = await _run(db, mark, reassert=True)
    assert mark.calls == [marked_a.id, marked_b.id]
    assert result.reasserted == 2 and result.reassert is True


@pytest.mark.asyncio
async def test_the_limit_hands_over_exactly_that_many():
    rows = [_row(i) for i in range(4)]
    db = _Db([*rows, _judged(10)])
    mark = _Mark(db)
    result = await _run(db, mark, limit=2)
    assert mark.calls == [rows[0].id, rows[1].id]
    assert (result.last_created_at, result.last_id) == (rows[1].created_at, rows[1].id)
    assert result.complete is False and result.stopped is None


@pytest.mark.asyncio
async def test_the_rows_end():
    db = _Db([_row(0), _judged(1)])
    result = await _run(db, limit=5)
    assert result.complete is True and result.stopped is None
    assert result.last_id is not None


@pytest.mark.asyncio
async def test_a_failed_row_does_not_stop_the_rows_after_it():
    first, second = _row(0), _row(1)
    db = _Db([first, second])
    mark = _Mark(db, {first.id: "failed"})
    result = await _run(db, mark)
    assert mark.calls == [first.id, second.id]
    assert result.failed == 1 and result.marked == 1 and result.processed == 2
    assert result.last_id == second.id and result.complete is True


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["gone", "ineligible", "judged_before", "text_changed"])
async def test_a_row_that_changed_after_the_read_is_skipped(outcome):
    first, second = _row(0), _row(1)
    db = _Db([first, second])
    mark = _Mark(db, {first.id: outcome})
    result = await _run(db, mark)
    assert result.skipped == 1 and result.marked == 1 and mark.calls == [first.id, second.id]


@pytest.mark.asyncio
async def test_five_failed_calls_in_a_row_stop_the_run():
    rows = [_row(i) for i in range(8)]
    db = _Db(rows)
    mark = _Mark(db, default="failed")
    result = await _run(db, mark)
    assert result.stopped == "judge_failing"
    assert len(mark.calls) == 5 and result.failed == 5
    # Past the rows that failed (row-level outcomes).
    assert result.last_id == rows[4].id


@pytest.mark.asyncio
async def test_an_answer_in_between_resets_the_failure_count():
    rows = [_row(i) for i in range(9)]
    db = _Db(rows)
    outcomes = {r.id: "failed" for r in rows}
    outcomes[rows[3].id] = "marked"
    mark = _Mark(db, outcomes)
    result = await _run(db, mark)
    assert result.stopped == "judge_failing"
    assert len(mark.calls) == 9 and result.failed == 8 and result.marked == 1


@pytest.mark.asyncio
async def test_the_cursor_gets_past_rows_that_fail_every_time():
    rows = [_row(i) for i in range(7)]
    db = _Db(rows)
    outcomes = {r.id: "failed" for r in rows[:5]}
    first = await _run(db, _Mark(db, outcomes))
    assert first.stopped == "judge_failing"
    mark = _Mark(db, outcomes)
    second = await _run(db, mark, resume=(first.last_created_at, first.last_id))
    assert mark.calls[0] == rows[5].id
    assert second.marked == 2 and second.complete is True


@pytest.mark.asyncio
async def test_three_payload_writes_that_failed_stop_the_run():
    rows = [_row(i) for i in range(5)]
    db = _Db(rows)
    mark = _Mark(db, {r.id: "payload_failed" for r in rows[:3]})
    result = await _run(db, mark)
    assert result.stopped == "vector_store"
    assert result.payload_failed == 3 and len(mark.calls) == 3


@pytest.mark.asyncio
async def test_a_reassert_run_stops_on_three_payload_writes_that_failed():
    rows = [_marked(i) for i in range(5)]
    db = _Db(rows)
    mark = _Mark(db, default="payload_failed")
    result = await _run(db, mark, reassert=True)
    assert result.stopped == "vector_store"
    assert result.reasserted == 0 and result.payload_failed == 3


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("outcome", "stopped"),
    [
        ("capped", "cap"),
        ("no_provider", "no_provider"),
        ("lane_off", "lane_off"),
        ("context_off", "context_off"),
        ("plan", "plan"),
        ("off", "mark_off"),
    ],
)
async def test_a_run_stopping_outcome_ends_the_run_before_that_row(outcome, stopped):
    first, second, third = _row(0), _row(1), _row(2)
    db = _Db([first, second, third])
    mark = _Mark(db, {second.id: outcome})
    result = await _run(db, mark)
    assert result.stopped == stopped
    assert mark.calls == [first.id, second.id]
    # The cursor is not past the row the run stopped on.
    assert result.last_id == first.id
    assert result.processed == 1 and result.complete is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "outcome", ["capped", "no_provider", "lane_off", "context_off", "plan", "off"]
)
async def test_a_resumed_run_that_stops_on_its_first_row_keeps_the_cursor_it_was_given(
    outcome, capsys
):
    # The cursor a run reports is never before the one it started from: a
    # resumed run that finishes no row hands its own --resume back, so its
    # resume line still lies past the rows earlier runs went through.
    from cli.user_fact_backfill import _print_applied
    from utils.datetime import to_utc_iso

    done, first, second = _row(0), _row(1), _row(2)
    db = _Db([done, first, second])
    mark = _Mark(db, {first.id: outcome})
    resume = (done.created_at, done.id)
    result = await _run(db, mark, resume=resume)
    assert mark.calls == [first.id]
    assert result.processed == 0 and result.complete is False
    assert (result.last_created_at, result.last_id) == resume
    _print_applied(result)
    assert (
        f"{'resume':<16}--resume {to_utc_iso(done.created_at)},{done.id}"
        in capsys.readouterr().out.splitlines()
    )


@pytest.mark.asyncio
async def test_a_resumed_run_blocked_before_the_walk_keeps_the_cursor_it_was_given():
    done = _row(0)
    db = _Db([done, _row(1)])
    resume = (done.created_at, done.id)
    result = await _run(db, resume=resume, lane_on=False)
    assert result.blocked == "lane_off"
    assert (result.last_created_at, result.last_id) == resume


def test_the_context_block_values_are_the_blocked_reasons():
    # _blocked returns context_block's answer as it is.
    assert backfill.BLOCKED_LANE_OFF == "lane_off"
    assert backfill.BLOCKED_CONTEXT_OFF == "context_off"
    assert backfill.BLOCKED_TEXT["context_off"] == "this context's user_fact_mark setting is off"
    assert backfill.STOPPED_TEXT["context_off"] == (
        "this context's user_fact_mark setting was turned off"
    )
    assert RUN_STOPS["context_off"] == backfill.STOPPED_CONTEXT_OFF == "context_off"


def test_every_blocker_has_its_text():
    """#3098: each value ``mark_blocker_for_context`` returns is a BLOCKED_* string
    the CLI can print, the deleted workspace's included."""
    assert set(get_args(user_fact_mark.ContextBlocker)) == set(backfill.BLOCKED_TEXT)
    assert backfill.BLOCKED_WORKSPACE_DELETED == "workspace_deleted"
    assert backfill.BLOCKED_TEXT["workspace_deleted"] == "this context's workspace was deleted"


@pytest.mark.asyncio
async def test_a_context_set_to_off_reads_no_plan():
    plan_read = AsyncMock(return_value=True)
    db = _Db([_row(0)])
    with (
        _patches(_Mark(db), context_on=False, plan_ok=None),
        patch("services.user_fact_mark_policy.mark_runs_for_context", plan_read),
    ):
        result = await run_user_fact_backfill(db, CONTEXT, dry_run=True)
    assert result.blocked == "context_off"
    plan_read.assert_not_awaited()


def test_every_outcome_is_classified():
    assert set(ROW_OUTCOMES) | set(RUN_STOPS) == set(get_args(user_fact_mark.Outcome))
    assert not set(ROW_OUTCOMES) & set(RUN_STOPS)


def test_the_stop_texts_name_the_breaker_constants():
    assert backfill.STOPPED_TEXT["judge_failing"].startswith(
        f"{backfill.MAX_CONSECUTIVE_FAILURES} judge calls in a row"
    )
    assert backfill.STOPPED_TEXT["vector_store"].startswith(
        f"{backfill.MAX_PAYLOAD_FAILURES} vector payload writes failed"
    )
    assert "cap" not in backfill.STOPPED_TEXT


# --------------------------------------------------------- completed event


@pytest.mark.asyncio
async def test_the_completed_event_carries_the_tallies_and_no_text():
    rows = [_row(0), _row(1)]
    db = _Db(rows)
    with patch.object(backfill, "logger") as log:
        await _run(db, _Mark(db, {rows[1].id: "unmarked"}))
    (call,) = [c for c in log.info.call_args_list if c.args == ("user_fact_backfill_completed",)]
    assert call.kwargs["marked"] == 1 and call.kwargs["unmarked"] == 1
    assert call.kwargs["complete"] is True and call.kwargs["stopped"] is None
    assert call.kwargs["context_id"] == str(CONTEXT)
    assert call.kwargs["last_id"] == str(rows[1].id)
    assert "summary" not in call.kwargs and "content" not in call.kwargs
    assert SUMMARY not in str(call.kwargs)


@pytest.mark.asyncio
async def test_the_completed_event_is_emitted_when_a_read_raises():
    db = _Db([_row(0)])
    db.fail_page_read = True
    with patch.object(backfill, "logger") as log, pytest.raises(RuntimeError):
        await _run(db)
    (call,) = [c for c in log.info.call_args_list if c.args == ("user_fact_backfill_completed",)]
    assert call.kwargs["stopped"] == "error"


@pytest.mark.asyncio
async def test_a_plan_emits_no_completed_event():
    db = _Db([_row(0)])
    with patch.object(backfill, "logger") as log:
        await _run(db, dry_run=True)
    assert log.info.call_args_list == []


# ------------------------------------------------ the turns walk (#3098)


def _turn_walk() -> backfill.TurnWalk:
    return backfill.TurnWalk(workspace_id=uuid4(), created_before=datetime(2026, 11, 1, 11, 0))


def test_the_turns_walk_reads_waiting_turns_oldest_first():
    walk = _turn_walk()
    resume = (datetime(2026, 11, 1, 10, 0), uuid4())
    query = backfill_page_query(CONTEXT, resume=resume, page=500, turns=walk)
    sql = str(query.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))
    assert f"memories.workspace_id = '{walk.workspace_id}'" in sql
    assert "memories.source = 'conversation_turn'" in sql
    assert "memories.user_fact IS NULL" in sql
    assert "memories.created_at < '2026-11-01 11:00:00'" in sql
    assert "(memories.created_at, memories.id) > (" in sql
    assert "ORDER BY memories.created_at ASC, memories.id ASC" in sql
    # The default filter is still there.
    assert "memories.embedding_status = 'success'" in sql
    assert "memories.embedding_suppressed_at IS NULL" in sql


def test_the_turns_text_read_repeats_the_turns_filter():
    walk = _turn_walk()
    sql = _sql(backfill_text_query(CONTEXT, [uuid4()], turns=walk))
    assert "memories.user_fact IS NULL" in sql
    assert "memories.workspace_id = " in sql


def test_the_default_walk_is_unchanged():
    sql = _sql(backfill_page_query(CONTEXT, resume=(datetime(2026, 11, 1), uuid4())))
    assert "memories.user_fact IS NULL" not in sql
    assert "memories.source = " not in sql
    assert "ORDER BY memories.created_at DESC, memories.id DESC" in sql


class _TurnDb(_Db):
    """The walk's session, oldest first, as the turns walk reads."""

    def __init__(self, rows: list[Any]) -> None:
        super().__init__(rows)
        self.rows = sorted(rows, key=lambda r: (r.created_at, r.id))
        self.turns_seen: list[Any] = []

    async def execute(self, query: Any) -> _Result:
        self.in_tx = True
        kind = query[0]
        if kind == "page":
            _, resume, page, turns = query
            self.turns_seen.append(turns)
            self.page_reads.append((resume, page))
            rows = [r for r in self.rows if resume is None or (r.created_at, r.id) > tuple(resume)]
            return _Result(rows[:page])
        _, ids, turns = query
        self.turns_seen.append(turns)
        return _Result([r for r in self.rows if r.id in ids])


@pytest.mark.asyncio
async def test_a_turns_run_hands_over_oldest_first_and_resumes_after_the_last():
    walk = _turn_walk()
    rows = [_row(age) for age in (1, 5, 3, 4, 2)]
    db = _TurnDb(rows)
    mark = _Mark(db)
    with _patches(mark):
        with (
            patch.object(
                backfill,
                "backfill_page_query",
                lambda context_id, *, resume, page=500, turns=None: ("page", resume, page, turns),
            ),
            patch.object(
                backfill,
                "backfill_text_query",
                lambda context_id, ids, turns=None: ("text", ids, turns),
            ),
        ):
            first = await run_user_fact_backfill(db, CONTEXT, dry_run=False, limit=2, turns=walk)
            assert first.complete is False
            second = await run_user_fact_backfill(
                db,
                CONTEXT,
                dry_run=False,
                limit=10,
                turns=walk,
                resume=(first.last_created_at, first.last_id),
            )
    oldest_first = [r.id for r in sorted(rows, key=lambda r: r.created_at)]
    assert mark.calls == oldest_first
    assert set(mark.lanes) == {"bulk"}
    assert second.complete is True and second.processed == 3
    assert set(db.turns_seen) == {walk}
