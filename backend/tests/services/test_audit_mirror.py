"""The stdout mirror of the audit trails (#3166), against Postgres.

Lines are read from captured stdout and kept when their ``logger`` is
``kagura.audit``. Every test writes rows of its own (an actor id, a workspace)
and deletes them afterwards.
"""

from __future__ import annotations

import io
import json
from collections.abc import AsyncIterator, Iterator
from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import delete, event, func, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from sqlalchemy.orm import Session

from config.plan_tiers import plans_with_feature
from models.auth import AuditLog, Context, User, Workspace
from models.memory_access_event import MemoryAccessEvent
from models.operation_history import OperationHistory
from services import audit_envelope, audit_mirror
from services.memory_access_event_writer import record_memory_access_event
from services.operation_history_writer import record_operation


def _lines(capsys: pytest.CaptureFixture[str]) -> list[dict[str, Any]]:
    out = capsys.readouterr().out
    lines = []
    for raw in out.splitlines():
        if '"logger":"kagura.audit"' not in raw:
            continue
        lines.append(json.loads(raw))
    return lines


@pytest.fixture
def mirror() -> Iterator[Any]:
    """Install the mirror for the trails a test names; removed afterwards."""

    def install(*trails: str) -> frozenset[str]:
        return audit_mirror.install_audit_mirror(trails)

    audit_mirror.uninstall_audit_mirror()
    yield install
    audit_mirror.uninstall_audit_mirror()


@pytest.fixture
def maker(async_engine: AsyncEngine) -> async_sessionmaker:
    return async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)


@pytest_asyncio.fixture
async def actor(maker: async_sessionmaker) -> AsyncIterator[str]:
    """An actor id for this test's ``audit_logs`` rows; its rows deleted afterwards."""
    user_id = "mirror-" + uuid4().hex
    yield user_id
    async with maker() as session:
        await session.execute(delete(AuditLog).where(AuditLog.user_id == user_id))
        await session.commit()


def _audit_row(actor: str, **overrides: Any) -> AuditLog:
    values: dict[str, Any] = {
        "user_id": actor,
        "user_email": "someone@b.example",
        "action": "context_exported",
        "resource": f"context:{uuid4()}",
        "user_metadata": {"format": "json"},
        "ip_address": "203.0.113.9",
        "user_agent": "Mozilla/5.0 Example",
    }
    values.update(overrides)
    return AuditLog(**values)


async def _stored_ids(maker: async_sessionmaker, actor: str) -> list[int]:
    async with maker() as session:
        rows = await session.execute(
            select(AuditLog.id).where(AuditLog.user_id == actor).order_by(AuditLog.id)
        )
        return list(rows.scalars())


# --- installation -------------------------------------------------------------------------


def test_nothing_is_registered_without_trails(mirror):
    assert mirror() == frozenset()
    assert audit_mirror.mirrored_trails() == frozenset()
    for name, listener in audit_mirror._LISTENERS:
        assert not event.contains(Session, name, listener)


def test_install_registers_once_and_uninstall_removes(mirror):
    assert mirror("audit_logs") == frozenset({"audit_logs"})
    assert mirror("audit_logs", "access_events") == frozenset({"audit_logs", "access_events"})
    for name, listener in audit_mirror._LISTENERS:
        assert event.contains(Session, name, listener)
    audit_mirror.uninstall_audit_mirror()
    for name, listener in audit_mirror._LISTENERS:
        assert not event.contains(Session, name, listener)
    assert not audit_mirror.mirrored("audit_logs")


def test_an_unknown_trail_is_refused(mirror):
    with pytest.raises(ValueError, match="unknown audit trail"):
        mirror("audit_log")


def test_the_lifespan_installs_only_the_configured_trails():
    """``api.main.lifespan`` installs the mirror only when the setting names a
    trail (the default registers nothing)."""
    import inspect

    from api import main

    source = inspect.getsource(main.lifespan)
    assert "audit_stdout_mirror_trails" in source
    assert "if mirrored_trails:" in source


# --- audit_logs ---------------------------------------------------------------------------


async def test_without_the_mirror_a_commit_writes_no_line(mirror, maker, actor, capsys):
    async with maker() as session:
        session.add(_audit_row(actor))
        await session.commit()
    assert _lines(capsys) == []


async def test_a_commit_writes_one_line_per_row(mirror, maker, actor, capsys):
    mirror("audit_logs")
    async with maker() as session:
        session.add_all([_audit_row(actor), _audit_row(actor)])
        await session.commit()
    lines = _lines(capsys)
    ids = await _stored_ids(maker, actor)
    assert [line["id"] for line in lines] == [str(i) for i in ids]
    for line in lines:
        assert line["logger"] == "kagura.audit"
        assert line["level"] == "info"
        assert line["event"] == "audit_event"
        assert line["schema"] == audit_envelope.SCHEMA
        assert line["trail"] == "audit_logs"
        assert line["operation"] == "context_exported"
        assert line["occurred_at"].endswith("Z")
        assert line["actor"] == {"kind": "user", "id": actor}


async def test_a_line_is_the_export_envelope_without_request_metadata(mirror, maker, actor, capsys):
    mirror("audit_logs")
    async with maker() as session:
        row = _audit_row(actor, user_metadata={"format": "json", "name": "Alice Example"})
        session.add(row)
        await session.commit()
        expected = audit_envelope.audit_log_event(row)
    raw = capsys.readouterr().out
    line = next(json.loads(r) for r in raw.splitlines() if '"logger":"kagura.audit"' in r)
    assert {k: v for k, v in line.items() if k not in ("logger", "level", "event")} == expected
    for leaked in ("someone@b.example", "203.0.113.9", "Mozilla", "Alice Example"):
        assert leaked not in raw


async def test_a_rollback_writes_no_line(mirror, maker, actor, capsys):
    mirror("audit_logs")
    async with maker() as session:
        session.add(_audit_row(actor))
        await session.flush()
        await session.rollback()
        await session.commit()  # nothing left to commit
    assert _lines(capsys) == []
    assert await _stored_ids(maker, actor) == []


async def test_a_rolled_back_savepoint_drops_only_its_rows(mirror, maker, actor, capsys):
    mirror("audit_logs")
    async with maker() as session:
        session.add(_audit_row(actor, resource="context:kept-before"))
        await session.flush()
        savepoint = await session.begin_nested()
        session.add(_audit_row(actor))
        await session.flush()
        await savepoint.rollback()
        async with session.begin_nested():
            session.add(_audit_row(actor))
        await session.commit()
    lines = _lines(capsys)
    ids = await _stored_ids(maker, actor)
    assert len(ids) == 2
    assert sorted(line["id"] for line in lines) == sorted(str(i) for i in ids)


async def test_a_released_savepoint_waits_for_the_root_commit(mirror, maker, actor, capsys):
    mirror("audit_logs")
    async with maker() as session:
        async with session.begin_nested():
            session.add(_audit_row(actor))
        assert _lines(capsys) == []  # released, not committed
        await session.rollback()
    assert _lines(capsys) == []
    assert await _stored_ids(maker, actor) == []


async def test_a_session_closed_without_commit_and_used_again_writes_no_earlier_row(
    mirror, maker, actor, capsys
):
    mirror("audit_logs")
    async with maker() as session:
        session.add(_audit_row(actor))
        await session.flush()
        await session.close()
        session.add(_audit_row(actor))
        await session.commit()
    lines = _lines(capsys)
    ids = await _stored_ids(maker, actor)
    assert len(ids) == 1
    assert [line["id"] for line in lines] == [str(ids[0])]


async def test_a_commit_refused_by_the_database_writes_no_line(mirror, maker, actor, capsys):
    """A refusal at COMMIT (a deferred constraint, as the append-only rule of
    operation history) leaves no line, and none after the session is reused."""
    from sqlalchemy.exc import IntegrityError

    mirror("audit_logs")
    async with maker() as session:
        await session.execute(
            text("CREATE TEMP TABLE mirror_deferred (x int UNIQUE DEFERRABLE INITIALLY DEFERRED)")
        )
        await session.execute(text("INSERT INTO mirror_deferred VALUES (1), (1)"))
        session.add(_audit_row(actor))
        await session.flush()
        with pytest.raises(IntegrityError):
            await session.commit()
        assert _lines(capsys) == []
        await session.rollback()
        session.add(_audit_row(actor))
        await session.commit()
    lines = _lines(capsys)
    ids = await _stored_ids(maker, actor)
    assert len(ids) == 1
    assert [line["id"] for line in lines] == [str(ids[0])]


def test_a_synchronous_session_mirrors_too(mirror, async_engine, actor, capsys):
    """The OAuth2 server's synchronous ``Session`` (``oauth_token_issued`` rows)
    goes through the same listeners."""
    from sqlalchemy import create_engine
    from sqlalchemy.pool import NullPool

    url = async_engine.url.set(drivername="postgresql+psycopg2")
    engine = create_engine(url, poolclass=NullPool)
    mirror("audit_logs")
    try:
        with Session(engine, expire_on_commit=False) as session:
            session.add(_audit_row(actor))
            session.commit()
            stored = session.scalar(select(AuditLog.id).where(AuditLog.user_id == actor))
            assert [line["id"] for line in _lines(capsys)] == [str(stored)]
            session.add(_audit_row(actor))
            session.flush()
            session.rollback()
        assert _lines(capsys) == []
    finally:
        with engine.begin() as conn:
            conn.execute(delete(AuditLog).where(AuditLog.user_id == actor))
        engine.dispose()


async def test_a_sign_in_row_written_by_a_background_task_is_mirrored(
    mirror, maker, actor, capsys, monkeypatch, sign_in_sink
):
    """The sign-in rows (#3164) are inserted by a task of the process, in a
    session of their own, after the request answered: the same choke point."""
    from types import SimpleNamespace

    from services import sign_in_records

    async def _get_db() -> AsyncIterator[AsyncSession]:
        async with maker() as session:
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise

    monkeypatch.setattr(sign_in_records, "get_db", _get_db)
    monkeypatch.setattr(sign_in_records, "_insert", sign_in_sink.real["_insert"])
    monkeypatch.setattr(sign_in_records, "_schedule", sign_in_sink.real["_schedule"])
    async with maker() as session:
        session.add(User(user_id=actor, email=actor + "@example.test", name="Signer"))
        await session.commit()
    mirror("audit_logs")
    try:
        request = SimpleNamespace(
            client=SimpleNamespace(host="203.0.113.7"), headers={"user-agent": "Browser Example"}
        )
        await sign_in_records.record_success(request, user_id=actor, method="password")
        await sign_in_records.stop_writes(timeout=5.0)
        raw = capsys.readouterr().out
        lines = [json.loads(r) for r in raw.splitlines() if '"logger":"kagura.audit"' in r]
        ids = await _stored_ids(maker, actor)
        assert len(ids) == 1
        assert [(line["id"], line["operation"]) for line in lines] == [
            (str(ids[0]), "sign_in_succeeded")
        ]
        assert lines[0]["details"]["method"] == "password"
        for leaked in ("203.0.113.7", "Browser Example", actor + "@example.test"):
            assert leaked not in raw
    finally:
        async with maker() as session:
            await session.execute(delete(User).where(User.user_id == actor))
            await session.commit()


async def test_a_flush_of_named_objects_queues_only_those(mirror, maker, actor, capsys):
    mirror("audit_logs")
    async with maker() as session:
        # ``second`` has its time set, so an envelope built before its INSERT
        # would not fail: only the flush filter keeps it out of the first flush.
        first = _audit_row(actor)
        second = _audit_row(actor, created_at=datetime(2026, 1, 2, 3, 4, 5))
        session.add_all([first, second])
        await session.run_sync(lambda sync: sync.flush([first]))
        await session.flush()
        await session.commit()
    lines = _lines(capsys)
    ids = await _stored_ids(maker, actor)
    assert len(ids) == 2
    assert sorted(line["id"] for line in lines) == sorted(str(i) for i in ids)


async def test_log_colorize_does_not_change_the_line(mirror, maker, actor, capsys, monkeypatch):
    monkeypatch.setenv("LOG_COLORIZE", "true")
    mirror("audit_logs")
    async with maker() as session:
        session.add(_audit_row(actor))
        await session.commit()
    raw = [r for r in capsys.readouterr().out.splitlines() if "kagura.audit" in r]
    assert len(raw) == 1
    assert raw[0].startswith('{"logger":"kagura.audit","level":"info","event":"audit_event"')
    assert "\x1b[" not in raw[0]
    json.loads(raw[0])


async def test_a_trail_not_listed_writes_nothing(mirror, maker, actor, capsys):
    mirror("operation_history", "access_events")
    async with maker() as session:
        session.add(_audit_row(actor))
        await session.commit()
    assert _lines(capsys) == []


async def test_id_and_time_are_loaded_after_flush(maker, actor):
    async with maker() as session:
        audit = _audit_row(actor)
        access = MemoryAccessEvent(
            workspace_id=uuid4(),
            user_id=actor,
            principal_type="api_key",
            surface="mcp",
            operation="recall",
            outcome="success",
        )
        session.add_all([audit, access])
        await session.flush()
        # No lazy load: both came back from the INSERT.
        assert "id" in audit.__dict__ and "created_at" in audit.__dict__
        assert "id" in access.__dict__ and "occurred_at" in access.__dict__
        assert audit.id is not None and audit.created_at is not None
        assert access.id is not None and access.occurred_at is not None
        await session.rollback()


# --- operation_history --------------------------------------------------------------------


@pytest_asyncio.fixture
async def workspaces(maker: async_sessionmaker) -> AsyncIterator[dict[str, UUID]]:
    """An entitled and a not entitled workspace, each with a private context."""
    owner = "mirror-owner-" + uuid4().hex
    entitled_plan = str(plans_with_feature("operation_history")[0])
    ids = {
        "entitled": uuid4(),
        "free": uuid4(),
        "private_context": uuid4(),
        "free_context": uuid4(),
    }
    async with maker() as session:
        session.add(User(user_id=owner, email=owner + "@example.test", name="Owner"))
        await session.flush()
        session.add_all(
            [
                Workspace(
                    id=ids["entitled"], name="Mirror", owner_user_id=owner, plan_name=entitled_plan
                ),
                Workspace(id=ids["free"], name="Free", owner_user_id=owner, plan_name="free"),
            ]
        )
        await session.flush()
        session.add_all(
            [
                Context(
                    id=ids["private_context"],
                    workspace_id=ids["entitled"],
                    name="private",
                    created_by=owner,
                    is_private=True,
                ),
                Context(
                    id=ids["free_context"],
                    workspace_id=ids["free"],
                    name="free",
                    created_by=owner,
                    is_private=False,
                ),
            ]
        )
        await session.commit()
    yield ids
    async with maker() as session:
        workspace_ids = [ids["entitled"], ids["free"]]
        await session.execute(
            delete(OperationHistory).where(OperationHistory.workspace_id.in_(workspace_ids))
        )
        await session.execute(delete(Context).where(Context.workspace_id.in_(workspace_ids)))
        await session.execute(delete(Workspace).where(Workspace.id.in_(workspace_ids)))
        await session.execute(delete(User).where(User.user_id == owner))
        await session.commit()


async def _history_count(maker: async_sessionmaker, workspace_id: UUID) -> int:
    async with maker() as session:
        return await session.scalar(
            select(func.count())
            .select_from(OperationHistory)
            .where(OperationHistory.workspace_id == workspace_id)
        )


async def test_a_stored_history_row_writes_its_line(mirror, maker, workspaces, capsys):
    mirror("operation_history")
    async with maker() as session:
        record_operation(
            session,
            operation="memory.updated",
            actor_user_id="member-1",
            workspace_id=workspaces["entitled"],
            target_id=uuid4(),
            changed_fields=["content", "tags"],
        )
        await session.commit()
    lines = _lines(capsys)
    assert len(lines) == 1
    line = lines[0]
    assert line["trail"] == "operation_history"
    assert line["workspace_id"] == str(workspaces["entitled"])
    assert line["operation"] == "memory.updated"
    assert line["details"]["changed_fields"] == ["content", "tags"]
    async with maker() as session:
        stored = await session.scalar(
            select(OperationHistory.id).where(
                OperationHistory.workspace_id == workspaces["entitled"]
            )
        )
    assert line["id"] == str(stored)


async def test_the_context_id_only_path_writes_the_stored_values(mirror, maker, workspaces, capsys):
    mirror("operation_history")
    async with maker() as session:
        record_operation(
            session,
            operation="memory.created",
            actor_user_id="member-1",
            context_id=workspaces["private_context"],
            target_id=uuid4(),
        )
        await session.commit()
    (line,) = _lines(capsys)
    # Both came from SQL subqueries in the INSERT, read back from the row.
    assert line["workspace_id"] == str(workspaces["entitled"])
    assert line["details"]["context_private"] is True
    assert line["target"]["context_id"] == str(workspaces["private_context"])


async def test_a_history_row_not_stored_writes_no_line(mirror, maker, workspaces, capsys):
    mirror("operation_history")
    async with maker() as session:
        record_operation(
            session,
            operation="memory.created",
            actor_user_id="member-1",
            context_id=workspaces["free_context"],
            target_id=uuid4(),
        )
        await session.commit()
    assert _lines(capsys) == []
    assert await _history_count(maker, workspaces["free"]) == 0


async def test_a_duplicate_history_event_writes_one_line(mirror, maker, workspaces, capsys):
    mirror("operation_history")
    for _ in range(2):
        async with maker() as session:
            record_operation(
                session,
                operation="sleep.completed",
                actor_user_id=None,
                surface="system",
                workspace_id=workspaces["entitled"],
                event_key="mirror-dup-" + str(workspaces["entitled"]),
            )
            await session.commit()
    assert len(_lines(capsys)) == 1
    assert await _history_count(maker, workspaces["entitled"]) == 1


async def test_a_rolled_back_history_row_writes_no_line(mirror, maker, workspaces, capsys):
    mirror("operation_history")
    async with maker() as session:
        record_operation(
            session,
            operation="memory.updated",
            actor_user_id="member-1",
            workspace_id=workspaces["entitled"],
        )
        await session.flush()
        await session.rollback()
    assert _lines(capsys) == []


async def test_history_without_the_mirror_writes_no_line(mirror, maker, workspaces, capsys):
    mirror("audit_logs")
    async with maker() as session:
        record_operation(
            session,
            operation="memory.updated",
            actor_user_id="member-1",
            workspace_id=workspaces["entitled"],
        )
        await session.commit()
    assert _lines(capsys) == []
    assert await _history_count(maker, workspaces["entitled"]) == 1


# --- access_events ------------------------------------------------------------------------


@pytest_asyncio.fixture
async def access_db(maker: async_sessionmaker, monkeypatch) -> AsyncIterator[UUID]:
    """The access-event writer on the test database; a workspace id for its rows."""

    async def _get_db() -> AsyncIterator[AsyncSession]:
        async with maker() as session:
            yield session

    monkeypatch.setattr("db.base.get_db", _get_db)
    workspace_id = uuid4()
    yield workspace_id
    async with maker() as session:
        # The append-only trigger (a schema from the migrations) refuses DELETE.
        await session.execute(text("ALTER TABLE memory_access_events DISABLE TRIGGER USER"))
        await session.execute(
            delete(MemoryAccessEvent).where(MemoryAccessEvent.workspace_id == workspace_id)
        )
        await session.execute(text("ALTER TABLE memory_access_events ENABLE TRIGGER USER"))
        await session.commit()


async def _record_access(workspace_id: UUID, **overrides: Any) -> None:
    values: dict[str, Any] = {
        "workspace_id": workspace_id,
        "user_id": "agent-user-1",
        "principal_type": "api_key",
        "operation": "recall",
        "outcome": "success",
        "surface": "mcp",
        "agent_id": uuid4(),
        "api_key_prefix": "kmc_abcd",
        "session_id": "client session Alice Example",
        "run_id": "run of alice@b.example",
        "query_hash": "f" * 64,
        "result_count": 3,
        "event_metadata": {"memory_ids": [str(uuid4())], "note": "Alice Example"},
    }
    values.update(overrides)
    await record_memory_access_event(**values)
    # The lines are written by a task of their own, after the write (#3166).
    await audit_mirror.wait_for_pending_lines()


async def test_an_access_event_writes_its_line_after_the_commit(mirror, access_db, maker, capsys):
    mirror("access_events")
    await _record_access(access_db)
    raw = capsys.readouterr().out
    lines = [json.loads(r) for r in raw.splitlines() if '"logger":"kagura.audit"' in r]
    assert len(lines) == 1
    line = lines[0]
    async with maker() as session:
        stored = await session.scalar(
            select(MemoryAccessEvent.id).where(MemoryAccessEvent.workspace_id == access_db)
        )
    assert line["id"] == str(stored)
    assert line["trail"] == "access_events"
    assert line["details"]["result_count"] == 3
    assert "query_hash" not in line["details"]
    for leaked in ("f" * 64, "Alice Example", "alice@b.example", "client session"):
        assert leaked not in raw


async def test_an_access_event_with_a_context_reads_its_privacy_back(
    mirror, access_db, maker, workspaces, capsys
):
    mirror("access_events")
    await _record_access(access_db, context_id=workspaces["private_context"])
    (line,) = _lines(capsys)
    assert line["target"]["context_id"] == str(workspaces["private_context"])
    assert line["details"]["context_private"] is True


async def test_an_access_event_of_several_contexts_writes_one_line_per_row(
    mirror, access_db, maker, workspaces, capsys
):
    from services.memory_access_event_writer import ContextRow

    mirror("access_events")
    other = uuid4()
    await _record_access(
        access_db,
        context_id=workspaces["private_context"],
        more_contexts=[ContextRow(context_id=other, result_count=1, event_metadata=None)],
    )
    lines = _lines(capsys)
    async with maker() as session:
        stored = (
            await session.scalars(
                select(MemoryAccessEvent.id)
                .where(MemoryAccessEvent.workspace_id == access_db)
                .order_by(MemoryAccessEvent.id)
            )
        ).all()
    assert len(stored) == 2
    assert [line["id"] for line in lines] == [str(i) for i in stored]
    by_context = {line["target"]["context_id"]: line for line in lines}
    assert by_context[str(workspaces["private_context"])]["details"]["context_private"] is True
    # A context that does not exist: the stored NULL, read back.
    assert "context_private" not in by_context[str(other)]["details"]


async def test_access_events_without_the_mirror_write_no_line(mirror, access_db, capsys):
    mirror("audit_logs")
    await _record_access(access_db)
    assert _lines(capsys) == []


# --- fail-open ----------------------------------------------------------------------------


class _ClosedStdout(io.StringIO):
    """A stdout whose mirror writes fail as on a closed or broken pipe; other
    log lines (written by unrelated code on the same path) still go through."""

    def write(self, text: str) -> int:
        if "kagura.audit" in text:
            raise ValueError("I/O operation on closed file.")
        return super().write(text)


async def test_a_closed_stdout_does_not_fail_the_audit_commit(mirror, maker, actor, monkeypatch):
    mirror("audit_logs")
    monkeypatch.setattr("sys.stdout", _ClosedStdout())
    async with maker() as session:
        session.add(_audit_row(actor))
        await session.commit()
    assert len(await _stored_ids(maker, actor)) == 1


async def test_an_unserializable_audit_line_does_not_fail_the_commit(
    mirror, maker, actor, monkeypatch, capsys
):
    mirror("audit_logs")
    monkeypatch.setattr(audit_envelope, "audit_log_event", lambda row: {"bad": object()})
    async with maker() as session:
        session.add(_audit_row(actor))
        await session.commit()
    assert len(await _stored_ids(maker, actor)) == 1
    assert _lines(capsys) == []


async def test_a_failing_audit_envelope_does_not_fail_the_flush(mirror, maker, actor, monkeypatch):
    mirror("audit_logs")

    def _boom(row: Any) -> dict[str, Any]:
        raise RuntimeError("envelope")

    monkeypatch.setattr(audit_envelope, "audit_log_event", _boom)
    async with maker() as session:
        session.add(_audit_row(actor))
        await session.commit()
    assert len(await _stored_ids(maker, actor)) == 1


async def test_a_failing_history_line_does_not_fail_the_commit(
    mirror, maker, workspaces, monkeypatch
):
    mirror("operation_history")
    monkeypatch.setattr(audit_envelope, "operation_history_event", lambda row: {"bad": object()})
    async with maker() as session:
        record_operation(
            session,
            operation="memory.updated",
            actor_user_id="member-1",
            workspace_id=workspaces["entitled"],
        )
        await session.commit()
    assert await _history_count(maker, workspaces["entitled"]) == 1


async def test_a_closed_stdout_does_not_fail_the_history_commit(
    mirror, maker, workspaces, monkeypatch
):
    mirror("operation_history")
    monkeypatch.setattr("sys.stdout", _ClosedStdout())
    async with maker() as session:
        record_operation(
            session,
            operation="memory.updated",
            actor_user_id="member-2",
            workspace_id=workspaces["entitled"],
        )
        await session.commit()
    assert await _history_count(maker, workspaces["entitled"]) == 1


async def _access_count(maker: async_sessionmaker, workspace_id: UUID) -> int:
    async with maker() as session:
        return await session.scalar(
            select(func.count())
            .select_from(MemoryAccessEvent)
            .where(MemoryAccessEvent.workspace_id == workspace_id)
        )


async def test_an_unserializable_access_line_does_not_fail_the_write(
    mirror, access_db, maker, monkeypatch, capsys
):
    from structlog.testing import capture_logs

    mirror("access_events")
    monkeypatch.setattr(
        audit_envelope,
        "access_event_event",
        lambda row, *, include_query_hash: {"bad": object()},
    )
    with capture_logs() as logs:
        await _record_access(access_db)
    assert await _access_count(maker, access_db) == 1
    assert _lines(capsys) == []
    failures = [entry for entry in logs if entry["event"] == "audit_mirror_emit_failed"]
    assert [(f["trail"], f["error_type"]) for f in failures] == [("access_events", "TypeError")]
    assert not [entry for entry in logs if entry["event"] == "memory_access_event_write_failed"]


async def test_a_closed_stdout_does_not_fail_the_access_write(
    mirror, access_db, maker, monkeypatch
):
    from structlog.testing import capture_logs

    mirror("access_events")
    monkeypatch.setattr("sys.stdout", _ClosedStdout())
    with capture_logs() as logs:
        await _record_access(access_db)
    assert await _access_count(maker, access_db) == 1
    # The write itself failed (not the envelope): the line reached the stream.
    failures = [entry for entry in logs if entry["event"] == "audit_mirror_emit_failed"]
    assert [(f["trail"], f["error_type"]) for f in failures] == [("access_events", "ValueError")]
    assert not [entry for entry in logs if entry["event"] == "memory_access_event_write_failed"]


# --- access_events: off the write deadline -----------------------------------------------


async def test_a_slow_mirror_line_is_not_a_dropped_access_row(
    mirror, access_db, maker, workspaces, monkeypatch, capsys
):
    """The read back and the stdout write run after the deadline-bound write:
    a slow one neither holds the caller nor counts the stored row as dropped."""
    import asyncio
    import time

    from structlog.testing import capture_logs

    from services import memory_access_event_writer as writer

    mirror("access_events")
    read_back = audit_mirror._read_context_privacy

    async def _slow(ids: list[int]) -> dict[int, bool | None]:
        await asyncio.sleep(writer.MAE_WRITE_DEADLINE_S + 0.3)
        return await read_back(ids)

    monkeypatch.setattr(audit_mirror, "_read_context_privacy", _slow)
    dropped = writer.dropped_row_count()
    with capture_logs() as logs:
        started = time.monotonic()
        await record_memory_access_event(
            workspace_id=access_db,
            user_id="agent-user-1",
            principal_type="api_key",
            operation="recall",
            outcome="success",
            surface="mcp",
            agent_id=uuid4(),
            context_id=workspaces["private_context"],
        )
        waited = time.monotonic() - started
        assert _lines(capsys) == []  # not written yet: the read back is still running
        await audit_mirror.wait_for_pending_lines()
    assert waited < writer.MAE_WRITE_DEADLINE_S
    assert writer.dropped_row_count() == dropped
    assert not [entry for entry in logs if entry["event"] == "memory_access_event_write_failed"]
    (line,) = _lines(capsys)
    assert line["details"]["context_private"] is True
    assert await _access_count(maker, access_db) == 1


async def test_a_write_past_the_deadline_after_its_commit_is_not_a_drop(
    mirror, access_db, maker, monkeypatch, capsys
):
    """The commit happened; only the session teardown ran past the deadline."""
    import asyncio

    from structlog.testing import capture_logs

    from services import memory_access_event_writer as writer

    mirror("access_events")

    async def _slow_teardown_db() -> AsyncIterator[AsyncSession]:
        async with maker() as session:
            try:
                yield session
            finally:
                await asyncio.sleep(writer.MAE_WRITE_DEADLINE_S + 0.3)

    monkeypatch.setattr("db.base.get_db", _slow_teardown_db)
    dropped = writer.dropped_row_count()
    with capture_logs() as logs:
        await _record_access(access_db)
        # Let the cancelled write finish unwinding.
        await asyncio.gather(*writer._write_tasks, return_exceptions=True)
    assert await _access_count(maker, access_db) == 1
    assert writer.dropped_row_count() == dropped
    assert not [entry for entry in logs if entry["event"] == "memory_access_event_write_failed"]
    assert len(_lines(capsys)) == 1


async def test_the_privacy_of_several_access_rows_is_read_back_in_one_query(
    mirror, access_db, maker, workspaces, async_engine, capsys
):
    from services.memory_access_event_writer import ContextRow

    mirror("access_events")
    selects: list[str] = []

    def _count(conn, cursor, statement, parameters, context, executemany):  # noqa: ANN001
        lowered = statement.lower()
        if lowered.lstrip().startswith("select") and "from memory_access_events" in lowered:
            selects.append(statement)

    event.listen(async_engine.sync_engine, "before_cursor_execute", _count)
    try:
        await _record_access(
            access_db,
            context_id=workspaces["private_context"],
            more_contexts=[
                ContextRow(context_id=uuid4(), result_count=1, event_metadata=None)
                for _ in range(3)
            ],
        )
    finally:
        event.remove(async_engine.sync_engine, "before_cursor_execute", _count)
    assert len(_lines(capsys)) == 4
    assert len(selects) == 1


async def test_write_line_never_raises_and_logs_the_error_class(monkeypatch):
    from structlog.testing import capture_logs

    monkeypatch.setattr("sys.stdout", _ClosedStdout())
    with capture_logs() as logs:
        audit_mirror.write_line("audit_logs", {"id": "1"})
        audit_mirror.write_line("operation_history", {"bad": object()})
    failures = [entry for entry in logs if entry["event"] == "audit_mirror_emit_failed"]
    assert [(f["trail"], f["error_type"]) for f in failures] == [
        ("audit_logs", "ValueError"),
        ("operation_history", "TypeError"),
    ]
    assert all(f["log_level"] == "error" for f in failures)


# --- one stdout lock with the application logs ---------------------------------------------


def test_a_line_waits_for_the_lock_structlog_holds_on_the_same_stream(monkeypatch):
    """structlog's PrintLogger writes a message and its newline as two writes
    under a lock per stream: a mirror line taken under any other lock could
    land between them and join two JSON objects on one line."""
    import threading

    import structlog

    stream = io.StringIO()
    monkeypatch.setattr("sys.stdout", stream)
    logger_lock = structlog.PrintLogger(stream)._lock
    done = threading.Event()

    with logger_lock:
        writer = threading.Thread(
            target=lambda: (audit_mirror.write_line("audit_logs", {"id": "1"}), done.set())
        )
        writer.start()
        assert not done.wait(0.2), "the mirror wrote while the logger held the stream lock"
        assert stream.getvalue() == ""
    writer.join(5)
    assert done.is_set()
    assert json.loads(stream.getvalue())["id"] == "1"


def test_mirror_and_logger_lines_never_share_a_line(monkeypatch):
    import threading

    import structlog

    stream = io.StringIO()
    monkeypatch.setattr("sys.stdout", stream)
    printer = structlog.PrintLogger(stream)

    def log_lines():
        for i in range(300):
            printer.msg(json.dumps({"event": "app", "i": i}))

    def mirror_lines():
        for i in range(300):
            audit_mirror.write_line("audit_logs", {"id": str(i)})

    threads = [threading.Thread(target=log_lines), threading.Thread(target=mirror_lines)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    lines = stream.getvalue().splitlines()
    assert len(lines) == 600
    for line in lines:
        json.loads(line)
