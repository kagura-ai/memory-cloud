"""``audit_logs`` retention (#3166): the daily purge, its keep-list, its dry run.

``AUDIT_LOG_RETENTION_DAYS=0`` (the default) keeps every row. A value of 90 or
more deletes older rows once a day, except the actions code reads back as state
(``AUDIT_PURGE_KEPT_ACTIONS``). ``AUDIT_RETENTION_PURGES_SUSPENDED`` holds the
job and the command. ``python -m src.cli.audit_log_purge --dry-run`` counts what
a purge would delete, per action, and deletes nothing.

The DB tests use a random private schema in ``TEST_DATABASE_URL`` holding only
the tables involved, so a purge never sees another test's rows.
``REQUIRE_TEST_DATABASE=1`` makes missing infrastructure fail rather than skip.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
import pytest_asyncio
import structlog
from sqlalchemy import event, func, insert, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine
from sqlalchemy.schema import CreateSchema, DropSchema

from cli import audit_log_purge as cli
from config.settings import get_settings
from db.base import Base
from models.auth import AuditLog, Workspace
from models.erasure import ErasureRequest
from models.operation_history import OperationHistory
from services.erasure_details import (
    EMAIL_SYNC_ACTION,
    ERASURE_WRITER_ACTIONS,
    erasure_pseudonym,
)
from tasks import audit_log_tasks
from tasks.audit_log_tasks import (
    AUDIT_PURGE_KEPT_ACTIONS,
    audit_log_purge_plan,
    purge_audit_logs,
    schedule_audit_log_tasks,
)
from tasks.job_runs import job_failed
from tests.tasks.conftest import mock_get_db_factory

NOW = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)


def _naive(days: float) -> datetime:
    """``days`` before ``NOW``, naive UTC as ``audit_logs.created_at``."""
    return (NOW - timedelta(days=days)).replace(tzinfo=None)


# ---------------------------------------------------------------------------
# Keep-list and schedule
# ---------------------------------------------------------------------------


def test_keep_list_holds_every_action_code_reads_back_as_state():
    assert set(ERASURE_WRITER_ACTIONS) <= set(AUDIT_PURGE_KEPT_ACTIONS)
    assert EMAIL_SYNC_ACTION in AUDIT_PURGE_KEPT_ACTIONS
    assert "context_creator_transferred" in AUDIT_PURGE_KEPT_ACTIONS
    assert "member_api_key_provisioned" in AUDIT_PURGE_KEPT_ACTIONS
    # Display-only readers are not protected: the sync prune and the admin read.
    assert not any(action.startswith("sync.") for action in AUDIT_PURGE_KEPT_ACTIONS)
    assert len(set(AUDIT_PURGE_KEPT_ACTIONS)) == len(AUDIT_PURGE_KEPT_ACTIONS)


def test_kept_actions_are_catalog_actions():
    from services.audit_log_catalog import AUDIT_ACTIONS

    assert set(AUDIT_PURGE_KEPT_ACTIONS) <= set(AUDIT_ACTIONS)


def test_scheduled_daily_at_0525_utc():
    scheduler = MagicMock()
    schedule_audit_log_tasks(scheduler)
    kwargs = scheduler.add_job.call_args.kwargs
    assert kwargs["id"] == "purge_audit_logs"
    assert kwargs["replace_existing"] is True
    trigger = kwargs["trigger"]
    fields = {f.name: str(f) for f in trigger.fields}
    assert (fields["hour"], fields["minute"]) == ("5", "25")
    assert str(trigger.timezone) == "UTC"


def test_registered_with_the_leader_jobs():
    import tasks

    scheduler = MagicMock()
    tasks.register_scheduled_jobs(scheduler)
    ids = {c.kwargs.get("id") for c in scheduler.add_job.call_args_list}
    assert "purge_audit_logs" in ids
    assert "schedule_audit_log_tasks" in tasks.__all__


# ---------------------------------------------------------------------------
# The job entry point
# ---------------------------------------------------------------------------


def _single_flight(acquired: bool):
    @asynccontextmanager
    async def guard(_key: str):
        yield acquired

    return guard


@pytest.fixture
def job(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    """The entry point with a mock session, retention 90, not suspended."""
    db = MagicMock()
    db.execute = AsyncMock()
    db.rollback = AsyncMock()
    monkeypatch.setattr(audit_log_tasks, "get_db", mock_get_db_factory(db))
    monkeypatch.setattr(audit_log_tasks, "single_flight", _single_flight(True))
    monkeypatch.setattr(get_settings(), "audit_log_retention_days", 90)
    monkeypatch.setattr(get_settings(), "audit_retention_purges_suspended", False)
    return db


async def test_retention_zero_keeps_everything(job, monkeypatch):
    monkeypatch.setattr(get_settings(), "audit_log_retention_days", 0)
    purge = AsyncMock()
    monkeypatch.setattr(audit_log_tasks, "purge_audit_logs", purge)
    assert await audit_log_tasks.purge_audit_logs_task() == {"skipped": 1}
    purge.assert_not_awaited()
    job.execute.assert_not_awaited()


async def test_suspended_purge_skips_with_a_log_line(job, monkeypatch):
    monkeypatch.setattr(get_settings(), "audit_retention_purges_suspended", True)
    purge = AsyncMock()
    monkeypatch.setattr(audit_log_tasks, "purge_audit_logs", purge)
    with structlog.testing.capture_logs() as logs:
        assert await audit_log_tasks.purge_audit_logs_task() == {"skipped": 1}
    purge.assert_not_awaited()
    assert [(e["event"], e.get("reason")) for e in logs] == [
        ("audit_log_purge_skipped", "suspended")
    ]


async def test_counts_contended_tick_and_failure(job, monkeypatch):
    counts = {"deleted": 7, "batches": 2, "budget_exhausted": 0}
    purge = AsyncMock(return_value=counts)
    monkeypatch.setattr(audit_log_tasks, "purge_audit_logs", purge)
    assert await audit_log_tasks.purge_audit_logs_task() == counts
    assert purge.await_args.kwargs["days"] == 90

    monkeypatch.setattr(audit_log_tasks, "purge_audit_logs", AsyncMock(side_effect=OSError()))
    with structlog.testing.capture_logs() as logs:
        assert await audit_log_tasks.purge_audit_logs_task() == job_failed(OSError())
    job.rollback.assert_awaited()
    assert "audit_log_purge_failed" in [e["event"] for e in logs]

    monkeypatch.setattr(audit_log_tasks, "single_flight", _single_flight(False))
    assert await audit_log_tasks.purge_audit_logs_task() == {"skipped": 1}


def test_cutoff_is_naive_utc():
    cutoff = audit_log_tasks.audit_log_cutoff(NOW, 90)
    assert cutoff.tzinfo is None
    assert cutoff == datetime(2026, 9, 2, 12, 0, 0)


# ---------------------------------------------------------------------------
# Real PostgreSQL: a private schema
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def purge_engine() -> AsyncIterator[AsyncEngine]:
    schema = "audit_purge_test_" + uuid4().hex
    url = os.environ.get(
        "TEST_DATABASE_URL",
        "postgresql+asyncpg://kagura:kagura_dev_password@localhost:5432/kagura_test",
    )
    engine = create_async_engine(
        url,
        connect_args={
            "server_settings": {"search_path": schema, "timezone": "UTC"},
            "timeout": 5,
        },
    )
    tables = {
        AuditLog.__table__,
        Workspace.__table__,
        OperationHistory.__table__,
        ErasureRequest.__table__,
    }
    while True:
        dependencies = {fk.column.table for table in tables for fk in table.foreign_keys}
        if dependencies <= tables:
            break
        tables.update(dependencies)
    try:
        async with engine.begin() as conn:
            await conn.execute(CreateSchema(schema))
            await conn.run_sync(lambda c: Base.metadata.create_all(c, tables=tables))
    except (OSError, ConnectionError, TimeoutError) as exc:
        await engine.dispose()
        if os.environ.get("REQUIRE_TEST_DATABASE") == "1":
            pytest.fail(f"PostgreSQL required: {type(exc).__name__}")
        pytest.skip("PostgreSQL test server unavailable")
    try:
        yield engine
    finally:
        async with engine.begin() as conn:
            await conn.execute(DropSchema(schema, cascade=True))
        await engine.dispose()


@pytest_asyncio.fixture
async def purge_db(purge_engine: AsyncEngine) -> AsyncIterator[AsyncSession]:
    async with AsyncSession(purge_engine, expire_on_commit=False) as db:
        yield db


async def _seed(db: AsyncSession, rows: list[tuple[str, float]]) -> None:
    await db.execute(
        insert(AuditLog),
        [
            {
                "user_id": "actor-1",
                "user_email": "actor@example.test",
                "action": action,
                "resource": f"thing:{index}",
                "created_at": _naive(days),
            }
            for index, (action, days) in enumerate(rows)
        ],
    )
    await db.commit()


async def _remaining(db: AsyncSession) -> list[tuple[str, int]]:
    rows = await db.execute(
        select(AuditLog.action, func.count()).group_by(AuditLog.action).order_by(AuditLog.action)
    )
    return [(action, int(count)) for action, count in rows.all()]


_OLD_PURGEABLE = [
    ("role_assign", 91),
    ("role_assign", 200),
    ("api_key_created", 95),
    ("sync.push", 120),
    ("audit_log_read", 400),
]
_OLD_KEPT = [(action, 365) for action in AUDIT_PURGE_KEPT_ACTIONS]
_YOUNG = [("role_assign", 89), ("api_key_created", 1), ("audit_log_read", 10)]


async def test_purge_deletes_older_rows_in_batches_and_keeps_the_keep_list(purge_db):
    db = purge_db
    await _seed(db, _OLD_PURGEABLE + _OLD_KEPT + _YOUNG)

    counts = await purge_audit_logs(db, NOW, days=90, batch_size=2)

    assert counts == {"deleted": 5, "batches": 3, "budget_exhausted": 0}
    expected = sorted(
        [(action, 1) for action in AUDIT_PURGE_KEPT_ACTIONS]
        + [("api_key_created", 1), ("audit_log_read", 1), ("role_assign", 1)]
    )
    assert await _remaining(db) == expected
    # A rerun finds nothing left to delete.
    again = await purge_audit_logs(db, NOW, days=90, batch_size=2)
    assert again == {"deleted": 0, "batches": 0, "budget_exhausted": 0}


async def test_a_longer_retention_deletes_less(purge_db):
    db = purge_db
    await _seed(db, _OLD_PURGEABLE)
    counts = await purge_audit_logs(db, NOW, days=180)
    assert counts["deleted"] == 2  # the 200- and 400-day-old rows
    assert await _remaining(db) == [("api_key_created", 1), ("role_assign", 1), ("sync.push", 1)]


async def test_purge_stops_at_its_time_budget(purge_db):
    db = purge_db
    await _seed(db, [("role_assign", 100 + index) for index in range(3)])
    counts = await purge_audit_logs(db, NOW, days=90, batch_size=1, time_budget_seconds=0)
    assert counts == {"deleted": 1, "batches": 1, "budget_exhausted": 1}
    assert await _remaining(db) == [("role_assign", 2)]


async def test_purge_refuses_a_retention_below_the_minimum(purge_db):
    with pytest.raises(ValueError, match="at least 90"):
        await purge_audit_logs(purge_db, NOW, days=89)


async def test_purge_plan_counts_per_action_and_deletes_nothing(purge_db):
    db = purge_db
    await _seed(db, _OLD_PURGEABLE + _OLD_KEPT + _YOUNG)
    before = await _remaining(db)

    plan = await audit_log_purge_plan(db, NOW, days=90)

    assert plan.cutoff == datetime(2026, 9, 2, 12, 0, 0)
    assert plan.purgeable == {
        "api_key_created": 1,
        "audit_log_read": 1,
        "role_assign": 2,
        "sync.push": 1,
    }
    assert plan.kept == dict.fromkeys(AUDIT_PURGE_KEPT_ACTIONS, 1)
    assert await _remaining(db) == before


async def test_rows_of_an_erased_account_are_never_purged(purge_db):
    """The erasure re-run starts an erased account's tenure at its first
    audit row (tests/integration/test_audit_log_purge_erasure_db.py): its own
    rows (pseudonym ``user_id``) and rows about it (``user:<pseudonym>``)
    stay, whatever their action and age."""
    db = purge_db
    pseudonym = "ab" * 32
    rows = [
        (pseudonym, "x@example.test", "workspace:w"),  # its own row
        ("admin-1", "admin@example.test", f"user:{pseudonym}"),  # about it
        ("admin-1", "admin@example.test", f"user:{pseudonym}x"),  # not a pseudonym
        ("ab" * 31, "admin@example.test", "workspace:w"),  # 62 hex: not one either
    ]
    await db.execute(
        insert(AuditLog),
        [
            {
                "user_id": user_id,
                "user_email": email,
                "action": "member_add",
                "resource": resource,
                "created_at": _naive(400),
            }
            for user_id, email, resource in rows
        ],
    )
    await db.commit()

    plan = await audit_log_purge_plan(db, NOW, days=90)
    assert (plan.purgeable, plan.kept) == ({"member_add": 2}, {"member_add": 2})
    assert (await purge_audit_logs(db, NOW, days=90))["deleted"] == 2

    left = (await db.execute(select(AuditLog.user_id, AuditLog.resource))).all()
    assert sorted(left) == sorted([(pseudonym, "workspace:w"), ("admin-1", f"user:{pseudonym}")])


async def _add_rows(db: AsyncSession, rows: list[tuple[str, str, float]]) -> None:
    """``(user_id, resource, days old)`` rows, action ``member_add``."""
    await db.execute(
        insert(AuditLog),
        [
            {
                "user_id": user_id,
                "user_email": "someone@example.test",
                "action": "member_add",
                "resource": resource,
                "created_at": _naive(days),
            }
            for user_id, resource, days in rows
        ],
    )
    await db.commit()


def _legacy_request(account_id: str, *, unrepaired: bool) -> ErasureRequest:
    """An erasure whose Postgres step committed and whose audit-log step did
    not run (v0.124.x or before, #2287): the account's audit rows still carry
    the account id. Finalized (the request stores the pseudonym), or failed
    before v0.124.0 and not repaired yet (it stores the account id)."""
    return ErasureRequest(
        id=uuid4(),
        user_id=account_id if unrepaired else erasure_pseudonym(account_id),
        user_email_hash="cd" * 32,
        initiated_by="admin-x",
        is_self_service=False,
        reason_code="other",
        status="failed" if unrepaired else "complete",
        failure_reason="redis: ConnectionError" if unrepaired else None,
        completed_at=None if unrepaired else NOW - timedelta(days=300),
        deleted_data_summary={"postgres": {"memories_scrubbed": 0}},
    )


@pytest.mark.parametrize("unrepaired", [False, True], ids=["finalized", "unrepaired"])
async def test_rows_that_still_carry_an_erased_account_id_are_kept(purge_db, unrepaired):
    """Review of #3180: an erasure interrupted before its audit-log step left
    the account id on the account's rows; ``reprocess_erasures`` pseudonymizes
    them and starts the account's tenure at the first of them
    (``_first_activity``). The purge keeps every row with such an id in
    ``user_id`` or as ``user:<id>``, found from the erasure requests: an id
    of no erasure, and a live account's, are purged as before."""
    db = purge_db
    erased, live = "google-oauth2|erased-3180", "google-oauth2|live-3180"
    db.add(_legacy_request(erased, unrepaired=unrepaired))
    await db.commit()
    await _add_rows(
        db,
        [
            (erased, "workspace:w", 400),  # its own row
            ("admin-1", f"user:{erased}", 400),  # about it
            (live, "workspace:w", 400),
            ("admin-1", f"user:{live}", 400),
            ("admin-1", f"user:{erased}x", 400),  # another id
        ],
    )

    plan = await audit_log_purge_plan(db, NOW, days=90)
    assert (plan.purgeable, plan.kept) == ({"member_add": 3}, {"member_add": 2})
    assert (await purge_audit_logs(db, NOW, days=90))["deleted"] == 3

    left = (await db.execute(select(AuditLog.user_id, AuditLog.resource))).all()
    assert sorted(left) == sorted([(erased, "workspace:w"), ("admin-1", f"user:{erased}")])


async def test_each_batch_resumes_after_the_last_selected_id(purge_engine, purge_db):
    """Review of #3180: a run walks the table once. Each batch's select starts
    after the id the batch before it selected, so a long prefix of kept rows
    (keep-list actions, erased accounts) is read once per run, not once per
    batch, and cannot use up the budget while purgeable rows remain."""
    db = purge_db
    await _seed(db, [(AUDIT_PURGE_KEPT_ACTIONS[0], 400)] * 200 + [("role_assign", 200)] * 7)
    lower_bounds: list[object] = []

    def capture(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().upper().startswith("SELECT AUDIT_LOGS.ID"):
            lower_bounds.append(context.compiled_parameters[0].get("last_id"))

    event.listen(purge_engine.sync_engine, "before_cursor_execute", capture)
    try:
        counts = await purge_audit_logs(db, NOW, days=90, batch_size=3)
    finally:
        event.remove(purge_engine.sync_engine, "before_cursor_execute", capture)

    assert counts == {"deleted": 7, "batches": 3, "budget_exhausted": 0}
    purged = [
        row_id
        for (row_id,) in (
            await db.execute(select(AuditLog.id).where(AuditLog.action == "role_assign"))
        ).all()
    ]
    assert purged == []
    first_purgeable = 201  # the 200 kept rows hold ids 1-200
    assert lower_bounds == [0, first_purgeable + 2, first_purgeable + 5]


async def test_a_locked_row_waits_for_the_next_run(purge_engine, purge_db):
    """A row another transaction holds (an erasure rewriting it) is skipped;
    the run deletes the rows after it and leaves it to the next run."""
    db = purge_db
    await _seed(db, [("role_assign", 200)] * 5)
    held_id = (await db.execute(select(func.min(AuditLog.id)).select_from(AuditLog))).scalar_one()
    held_id += 1
    await db.rollback()
    async with AsyncSession(purge_engine) as holder:
        await holder.execute(
            text("SELECT id FROM audit_logs WHERE id = :id FOR UPDATE"), {"id": held_id}
        )
        counts = await purge_audit_logs(db, NOW, days=90, batch_size=2)
        assert counts["deleted"] == 4
        await holder.rollback()
    left = (await db.execute(select(AuditLog.id))).scalars().all()
    assert left == [held_id]
    assert (await purge_audit_logs(db, NOW, days=90, batch_size=2))["deleted"] == 1


# ---------------------------------------------------------------------------
# The command: python -m src.cli.audit_log_purge
# ---------------------------------------------------------------------------


async def _cli(engine: AsyncEngine, argv: list[str]) -> int:
    async def get_db() -> AsyncIterator[AsyncSession]:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            yield session

    with (
        patch.object(cli, "get_db", get_db),
        patch.object(cli, "configure_logging", lambda level: None),
        patch.object(cli, "_now", lambda: NOW),
    ):
        return await cli.run(cli.parse(argv))


@pytest.fixture
def setting(monkeypatch: pytest.MonkeyPatch):
    def apply(**values: object) -> None:
        for name, value in values.items():
            monkeypatch.setattr(get_settings(), name, value)

    apply(
        audit_log_retention_days=0,
        audit_retention_purges_suspended=False,
        operation_history_retention_days=90,
    )
    return apply


async def test_cli_dry_run_counts_per_action_and_deletes_nothing(
    purge_engine, purge_db, setting, capsys
):
    await _seed(purge_db, _OLD_PURGEABLE + _OLD_KEPT + _YOUNG)
    before = await _remaining(purge_db)
    setting(audit_log_retention_days=90)

    assert await _cli(purge_engine, ["--dry-run"]) == 0

    out = capsys.readouterr().out
    assert "older than 90 days" in out
    assert "role_assign  2" in out
    assert "sync.push  1" in out
    assert f"{EMAIL_SYNC_ACTION}  1  (kept)" in out
    assert "would delete 5 row(s)" in out
    assert "dry run" in out
    assert await _remaining(purge_db) == before


async def test_cli_dry_run_days_overrides_the_setting_and_retention_zero(
    purge_engine, purge_db, setting, capsys
):
    await _seed(purge_db, _OLD_PURGEABLE)
    # The default (0) keeps every row: the dry run says so and counts nothing.
    assert await _cli(purge_engine, ["--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "AUDIT_LOG_RETENTION_DAYS is 0" in out
    # --days shows what a setting of N would delete.
    assert await _cli(purge_engine, ["--dry-run", "--days", "180"]) == 0
    out = capsys.readouterr().out
    assert "older than 180 days" in out and "would delete 2 row(s)" in out
    assert len(await _remaining(purge_db)) == 4


@pytest.mark.parametrize(
    "argv",
    [
        ["--dry-run", "--days", "89"],
        ["--dry-run", "--days", "36501"],
        ["--days", "120"],  # --days only describes a dry run
        ["--trail", "operation_history", "--dry-run", "--days", "29"],
    ],
)
async def test_cli_usage_errors_exit_2(purge_engine, setting, capsys, argv):
    assert await _cli(purge_engine, argv) == 2
    assert "error:" in capsys.readouterr().err


async def test_cli_purge_runs_the_job_code_now(purge_engine, purge_db, setting, capsys):
    await _seed(purge_db, _OLD_PURGEABLE + _OLD_KEPT + _YOUNG)
    setting(audit_log_retention_days=90)

    assert await _cli(purge_engine, []) == 0

    assert "deleted=5 batches=1 budget_exhausted=0" in capsys.readouterr().out
    assert sum(count for _action, count in await _remaining(purge_db)) == len(
        AUDIT_PURGE_KEPT_ACTIONS
    ) + len(_YOUNG)


async def test_cli_purge_with_retention_zero_deletes_nothing(
    purge_engine, purge_db, setting, capsys
):
    await _seed(purge_db, _OLD_PURGEABLE)
    assert await _cli(purge_engine, []) == 0
    assert "AUDIT_LOG_RETENTION_DAYS is 0" in capsys.readouterr().out
    assert len(await _remaining(purge_db)) == 4


@pytest.mark.parametrize("trail", ["audit_logs", "operation_history"])
async def test_cli_purge_is_held_while_suspended(purge_engine, purge_db, setting, capsys, trail):
    await _seed(purge_db, _OLD_PURGEABLE)
    await _seed_history(purge_db)
    setting(audit_log_retention_days=90, audit_retention_purges_suspended=True)

    assert await _cli(purge_engine, ["--trail", trail]) == 0

    assert "AUDIT_RETENTION_PURGES_SUSPENDED" in capsys.readouterr().out
    assert len(await _remaining(purge_db)) == 4
    assert await purge_db.scalar(select(func.count()).select_from(OperationHistory)) == 4
    # The dry run still counts while purges are held.
    assert await _cli(purge_engine, ["--trail", trail, "--dry-run"]) == 0
    assert "would delete" in capsys.readouterr().out


async def _seed_history(db: AsyncSession) -> None:
    workspace = uuid4()
    db.add(Workspace(id=workspace, name="w", owner_user_id="owner-1", plan_name="pro"))
    await db.flush()
    await db.execute(
        insert(OperationHistory.__table__),
        [
            {
                "id": uuid4(),
                "workspace_id": workspace,
                "context_private": False,
                "occurred_at": NOW - timedelta(days=days),
                "principal_kind": "system",
                "surface": "system",
                "operation": operation,
                "target_type": operation.split(".")[0],
                "outcome": "success",
                "count": 1,
                "changed_fields": [],
            }
            for operation, days in (
                ("member.added", 40),
                ("member.added", 100),
                ("memory.updated", 95),
                ("memory.updated", 10),
            )
        ],
    )
    await db.commit()


async def test_cli_operation_history_dry_run_and_purge(purge_engine, purge_db, setting, capsys):
    await _seed_history(purge_db)

    assert await _cli(purge_engine, ["--trail", "operation_history", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "older than 90 days" in out
    assert "member.added  1" in out and "memory.updated  1" in out
    assert "would delete 2 row(s)" in out
    # What lowering the base to 30 days would delete, before doing it.
    assert (
        await _cli(purge_engine, ["--trail", "operation_history", "--dry-run", "--days", "30"]) == 0
    )
    assert "would delete 3 row(s)" in capsys.readouterr().out
    assert await purge_db.scalar(select(func.count()).select_from(OperationHistory)) == 4

    setting(operation_history_retention_days=30)
    assert await _cli(purge_engine, ["--trail", "operation_history"]) == 0
    assert "deleted=3" in capsys.readouterr().out
    assert await purge_db.scalar(select(func.count()).select_from(OperationHistory)) == 1
