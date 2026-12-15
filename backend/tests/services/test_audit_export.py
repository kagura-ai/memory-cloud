"""The audit trail export service (#3166), against Postgres.

Each test writes its rows in a window of its own (a day in 2001 for the
fixed-time rows, its own workspace for operation history and access events),
so rows of other tests never fall into it, and deletes them afterwards.
``SETTLE_SECONDS`` is 0 here; the settled end is pinned by the late-commit
test.
"""

from __future__ import annotations

import base64
import json
import random
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import delete, insert, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from models.auth import AuditLog
from models.memory_access_event import MemoryAccessEvent
from models.operation_history import OperationHistory
from services import audit_export
from services.audit_log_catalog import AUDIT_EXPORT_READ_ACTION
from utils.exceptions import ValidationError


@pytest.fixture
def maker(async_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch) -> async_sessionmaker:
    """Sessions on the test database for the service's per-batch ``get_db``."""
    factory = async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)

    async def _get_db() -> AsyncIterator[AsyncSession]:
        async with factory() as session:
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise

    monkeypatch.setattr(audit_export, "get_db", _get_db)
    monkeypatch.setattr(audit_export, "SETTLE_SECONDS", 0)
    return factory


@pytest_asyncio.fixture
async def day(maker: async_sessionmaker) -> AsyncIterator[datetime]:
    """A day in 2001 for this test's ``audit_logs`` rows; deleted afterwards."""
    start = datetime(2001, 1, 1, tzinfo=UTC) + timedelta(days=random.randrange(3000))
    yield start
    async with maker() as session:
        await session.execute(
            delete(AuditLog).where(
                AuditLog.created_at >= start.replace(tzinfo=None),
                AuditLog.created_at < (start + timedelta(days=1)).replace(tzinfo=None),
            )
        )
        await session.commit()


@pytest_asyncio.fixture
async def workspace(maker: async_sessionmaker) -> AsyncIterator[UUID]:
    """A workspace id for this test's history and access rows; deleted afterwards."""
    ws = uuid4()
    yield ws
    async with maker() as session:
        await session.execute(delete(OperationHistory).where(OperationHistory.workspace_id == ws))
        # The append-only trigger (when the schema came from the migrations)
        # refuses DELETE; this test's own rows are removed with it off.
        await session.execute(text("ALTER TABLE memory_access_events DISABLE TRIGGER USER"))
        await session.execute(delete(MemoryAccessEvent).where(MemoryAccessEvent.workspace_id == ws))
        await session.execute(text("ALTER TABLE memory_access_events ENABLE TRIGGER USER"))
        await session.commit()


async def _audit_rows(
    maker: async_sessionmaker, times: list[datetime], action: str = "context_exported"
) -> list[int]:
    async with maker() as session:
        rows = [
            AuditLog(
                user_id="user-1",
                user_email="user-1@b.example",
                action=action,
                resource=f"context:{uuid4()}",
                user_metadata={"workspace_id": str(uuid4()), "memory_count": 1},
                created_at=at.replace(tzinfo=None),
            )
            for at in times
        ]
        session.add_all(rows)
        await session.commit()
        return [row.id for row in rows]


async def _collect(
    window: audit_export.ExportWindow,
    *,
    after: audit_export.Cursor | None = None,
    max_rows: int = 1000,
    batch_size: int = 1000,
) -> list[dict[str, Any]]:
    lines: list[dict[str, Any]] = []
    async for batch in audit_export.export_batches(
        window, after=after, max_rows=max_rows, batch_size=batch_size
    ):
        lines.extend(batch)
    return lines


async def _window(
    trail: str, start: datetime, end: datetime, **kw: Any
) -> audit_export.ExportWindow:
    return await audit_export.open_window(trail, start, end, **kw)  # type: ignore[arg-type]


class TestOrderAndResume:
    async def test_ascending_with_ties_by_id_and_resume_from_every_line(
        self, maker: async_sessionmaker, day: datetime
    ) -> None:
        tie = day + timedelta(hours=2)
        times = [day + timedelta(hours=5), tie, day + timedelta(hours=1), tie, tie]
        ids = await _audit_rows(maker, times)
        window = await _window("audit_logs", day, day + timedelta(days=1))
        assert window.end == day + timedelta(days=1)

        lines = await _collect(window, batch_size=2)
        got = [int(line["id"]) for line in lines]
        expected = [i for _, i in sorted(zip(times, ids, strict=True))]
        assert got == expected
        assert all(line["type"] == "event" for line in lines)
        assert all(line["trail"] == "audit_logs" for line in lines)

        for position, line in enumerate(lines):
            cursor = audit_export.decode_cursor(line["cursor"], "audit_logs", start=day)
            rest = await _collect(window, after=cursor)
            assert [int(item["id"]) for item in rest] == got[position + 1 :]

    async def test_bounds_from_inclusive_end_exclusive(
        self, maker: async_sessionmaker, day: datetime
    ) -> None:
        start = day + timedelta(hours=1)
        end = day + timedelta(hours=2)
        ids = await _audit_rows(
            maker, [start - timedelta(microseconds=1), start, end - timedelta(microseconds=1), end]
        )
        window = await _window("audit_logs", start, end)
        assert [int(line["id"]) for line in await _collect(window)] == ids[1:3]

    async def test_uncatalogued_actions_are_left_out_and_categories_narrow(
        self, maker: async_sessionmaker, day: datetime
    ) -> None:
        listed = await _audit_rows(maker, [day + timedelta(hours=1)])
        await _audit_rows(maker, [day + timedelta(hours=2)], action="not_a_catalog_action")
        read = await _audit_rows(maker, [day + timedelta(hours=3)], action="audit_log_read")
        window = await _window("audit_logs", day, day + timedelta(days=1))
        assert [int(line["id"]) for line in await _collect(window)] == [*listed, *read]
        narrowed = await _window("audit_logs", day, day + timedelta(days=1), categories=["export"])
        assert [int(line["id"]) for line in await _collect(narrowed)] == listed

    async def test_max_rows_then_the_next_call_completes(
        self, maker: async_sessionmaker, day: datetime
    ) -> None:
        ids = await _audit_rows(maker, [day + timedelta(minutes=m) for m in range(5)])
        window = await _window("audit_logs", day, day + timedelta(days=1))
        first = await _collect(window, max_rows=3)
        assert [int(line["id"]) for line in first] == ids[:3]
        end = await audit_export.end_line(
            window, rows=3, last_cursor=first[-1]["cursor"], max_rows=3
        )
        assert end["complete"] is False
        assert end["next_cursor"] == first[-1]["cursor"]
        assert end["window_end"] == audit_export.iso_utc(window.end)

        after = audit_export.decode_cursor(end["next_cursor"], "audit_logs")
        second = await _collect(window, after=after, max_rows=3)
        assert [int(line["id"]) for line in second] == ids[3:]
        end = await audit_export.end_line(
            window, rows=2, last_cursor=second[-1]["cursor"], max_rows=3
        )
        assert end == {
            "type": "end",
            "window_end": audit_export.iso_utc(window.end),
            "next_cursor": None,
            "complete": True,
            "rows": 2,
        }

    async def test_exactly_max_rows_is_complete(
        self, maker: async_sessionmaker, day: datetime
    ) -> None:
        await _audit_rows(maker, [day + timedelta(minutes=m) for m in range(3)])
        window = await _window("audit_logs", day, day + timedelta(days=1))
        lines = await _collect(window, max_rows=3)
        end = await audit_export.end_line(
            window, rows=3, last_cursor=lines[-1]["cursor"], max_rows=3
        )
        assert end["complete"] is True and end["next_cursor"] is None


class TestOtherTrails:
    async def test_operation_history_all_workspaces_and_one(
        self, maker: async_sessionmaker, workspace: UUID
    ) -> None:
        other = uuid4()
        base = datetime(2001, 6, 1, tzinfo=UTC) + timedelta(days=random.randrange(300))
        async with maker() as session:
            mine = [
                OperationHistory(
                    id=uuid4(),
                    workspace_id=workspace,
                    context_private=False,
                    occurred_at=base + timedelta(minutes=m),
                    principal_kind="session",
                    surface="web",
                    operation="memory.updated",
                    target_type="memory",
                    target_id=str(uuid4()),
                    outcome="success",
                    count=1,
                    changed_fields=["summary"],
                )
                for m in (2, 1)
            ]
            theirs = OperationHistory(
                id=uuid4(),
                workspace_id=other,
                context_private=False,
                occurred_at=base + timedelta(minutes=1, seconds=30),
                principal_kind="system",
                surface="system",
                operation="context.deleted",
                target_type="context",
                outcome="success",
                count=1,
                changed_fields=[],
            )
            # A core INSERT: the history writer's ``before_flush`` hook takes
            # ORM-added rows and stores them only for an entitled workspace.
            table = OperationHistory.__table__
            await session.execute(
                insert(table),
                [
                    {column.name: getattr(row, column.name) for column in table.columns}
                    for row in [*mine, theirs]
                ],
            )
            await session.commit()
        try:
            one = await _window(
                "operation_history", base, base + timedelta(hours=1), workspace_id=workspace
            )
            lines = await _collect(one)
            assert [line["id"] for line in lines] == [str(mine[1].id), str(mine[0].id)]
            assert {line["workspace_id"] for line in lines} == {str(workspace)}

            every = await _window("operation_history", base, base + timedelta(hours=1))
            lines = await _collect(every, batch_size=1)
            ours = [
                line["id"] for line in lines if line["workspace_id"] in (str(workspace), str(other))
            ]
            assert ours == [str(mine[1].id), str(theirs.id), str(mine[0].id)]
            resumed = await _collect(
                every, after=audit_export.decode_cursor(lines[0]["cursor"], "operation_history")
            )
            assert [line["id"] for line in resumed] == [line["id"] for line in lines[1:]]
        finally:
            async with maker() as session:
                await session.execute(
                    delete(OperationHistory).where(OperationHistory.workspace_id == other)
                )
                await session.commit()

    async def test_access_events_carry_the_query_hash(
        self, maker: async_sessionmaker, workspace: UUID
    ) -> None:
        base = datetime(2002, 3, 1, tzinfo=UTC) + timedelta(days=random.randrange(300))
        async with maker() as session:
            row = MemoryAccessEvent(
                occurred_at=base.replace(tzinfo=None),
                workspace_id=workspace,
                context_id=uuid4(),
                user_id="user-1",
                principal_type="api_key",
                api_key_prefix="kmc_abcd",
                agent_id=uuid4(),
                surface="mcp",
                operation="recall",
                outcome="success",
                query_hash="e" * 64,
                session_id="client session",
            )
            session.add(row)
            await session.commit()
        window = await _window(
            "access_events", base, base + timedelta(hours=1), workspace_id=workspace
        )
        lines = await _collect(window)
        assert [line["id"] for line in lines] == [str(row.id)]
        assert lines[0]["details"]["query_hash"] == "e" * 64
        assert "client session" not in str(lines[0])
        assert await audit_export.has_rows(window)
        after = audit_export.decode_cursor(lines[0]["cursor"], "access_events")
        assert not await audit_export.has_rows(window, after=after)


class TestValidation:
    async def test_workspace_refused_for_audit_logs(self, maker: async_sessionmaker) -> None:
        start = datetime(2001, 1, 1, tzinfo=UTC)
        with pytest.raises(ValidationError) as caught:
            await _window("audit_logs", start, start + timedelta(days=1), workspace_id=uuid4())
        assert caught.value.details["field"] == "workspace_id"

    async def test_category_only_for_audit_logs(self, maker: async_sessionmaker) -> None:
        start = datetime(2001, 1, 1, tzinfo=UTC)
        with pytest.raises(ValidationError):
            await _window("access_events", start, start + timedelta(days=1), categories=["admin"])
        with pytest.raises(ValidationError):
            await _window("audit_logs", start, start + timedelta(days=1), categories=["nope"])

    async def test_from_before_to(self, maker: async_sessionmaker) -> None:
        start = datetime(2001, 1, 1, tzinfo=UTC)
        with pytest.raises(ValidationError):
            await _window("audit_logs", start, start)

    def test_cursor_of_another_trail_malformed_or_before_start(self) -> None:
        at = datetime(2001, 1, 1, 12, tzinfo=UTC)
        cursor = audit_export.encode_cursor("audit_logs", at, 5)
        assert audit_export.decode_cursor(cursor, "audit_logs") == audit_export.Cursor(
            "audit_logs", at, 5
        )
        for bad in ("", "x" * 600, "not base64!", "W10", cursor + "AA"):
            with pytest.raises(ValidationError):
                audit_export.decode_cursor(bad, "audit_logs")
        with pytest.raises(ValidationError):
            audit_export.decode_cursor(cursor, "access_events")
        with pytest.raises(ValidationError):
            audit_export.decode_cursor(cursor, "audit_logs", start=at + timedelta(seconds=1))
        uid = uuid4()
        history = audit_export.encode_cursor("operation_history", at, uid)
        assert audit_export.decode_cursor(history, "operation_history").id == uid
        assert len(history) <= audit_export.MAX_CURSOR_CHARS

    @pytest.mark.parametrize(
        ("trail", "at", "row_id"),
        [
            # astimezone overflows past year 1 / 9999
            ("audit_logs", "0001-01-01T00:00:00+05:00", "1"),
            ("audit_logs", "9999-12-31T23:00:00-05:00", "1"),
            # outside INTEGER (audit_logs.id) / BIGINT (memory_access_events.id)
            ("audit_logs", "2001-01-01T00:00:00+00:00", str(2**31)),
            ("audit_logs", "2001-01-01T00:00:00+00:00", str(-(2**31) - 1)),
            ("access_events", "2001-01-01T00:00:00+00:00", str(2**63)),
            ("access_events", "2001-01-01T00:00:00+00:00", "9" * 40),
        ],
    )
    def test_out_of_range_cursor_is_a_validation_error(
        self, trail: str, at: str, row_id: str
    ) -> None:
        raw = json.dumps([audit_export.CURSOR_VERSION, trail, at, row_id]).encode()
        cursor = base64.urlsafe_b64encode(raw).decode().rstrip("=")
        with pytest.raises(ValidationError):
            audit_export.decode_cursor(cursor, trail)  # type: ignore[arg-type]

    def test_cursor_at_the_id_limits_decodes(self) -> None:
        at = datetime(2001, 1, 1, tzinfo=UTC)
        top = audit_export.encode_cursor("audit_logs", at, 2**31 - 1)
        assert audit_export.decode_cursor(top, "audit_logs").id == 2**31 - 1
        big = audit_export.encode_cursor("access_events", at, 2**63 - 1)
        assert audit_export.decode_cursor(big, "access_events").id == 2**63 - 1

    async def test_cursor_at_or_past_the_end_yields_nothing(
        self, maker: async_sessionmaker, day: datetime
    ) -> None:
        await _audit_rows(maker, [day + timedelta(hours=1)])
        window = await _window("audit_logs", day, day + timedelta(hours=2))
        past = audit_export.decode_cursor(
            audit_export.encode_cursor("audit_logs", day + timedelta(hours=3), 1), "audit_logs"
        )
        assert await _collect(window, after=past) == []
        assert not await audit_export.has_rows(window, after=past)

    def test_max_rows_bounds(self) -> None:
        for bad in (0, audit_export.MAX_ROWS_LIMIT + 1):
            with pytest.raises(ValidationError):
                audit_export.validate_max_rows(bad)


class TestSettledEnd:
    async def test_late_commit_is_exported_once(
        self, maker: async_sessionmaker, async_engine: AsyncEngine
    ) -> None:
        """A row of a transaction open across the window end lands in the next window."""
        start = datetime.now(UTC) - timedelta(minutes=5)
        async with async_engine.connect() as late:
            await late.begin()
            xact_start = (await late.execute(text("SELECT now()"))).scalar_one()
            await late.execute(
                text(
                    "INSERT INTO audit_logs (user_id, user_email, action, resource, created_at)"
                    " VALUES ('late-user', 'late-user', 'context_exported', 'context:late', "
                    "timezone('UTC', now()))"
                )
            )
            first = await _window("audit_logs", start, datetime.now(UTC) + timedelta(hours=1))
            assert first.end <= xact_start - audit_export.XACT_MARGIN
            first_ids = [line["id"] for line in await _collect(first, max_rows=100_000)]
            await late.commit()
        try:
            async with maker() as session:
                late_id = (
                    await session.execute(
                        select(AuditLog.id).where(AuditLog.resource == "context:late")
                    )
                ).scalar_one()
            second = await _window("audit_logs", first.end, datetime.now(UTC) + timedelta(hours=1))
            second_ids = [line["id"] for line in await _collect(second, max_rows=100_000)]
            assert str(late_id) not in first_ids
            assert second_ids.count(str(late_id)) == 1
        finally:
            async with maker() as session:
                await session.execute(delete(AuditLog).where(AuditLog.resource == "context:late"))
                await session.commit()

    async def test_clock_margin_applies_below_the_oldest_transaction(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """PR #3181 review: an operation history time is set by the application
        clock, which may run behind the database's; the oldest open transaction
        is held back by the same ``SETTLE_SECONDS`` as the database clock."""
        now = datetime(2026, 12, 15, 12, tzinfo=UTC)
        oldest = now - timedelta(minutes=10)

        async def probe(_stmt: Any) -> Any:
            return SimpleNamespace(now=now, oldest=oldest)

        monkeypatch.setattr(audit_export, "_first", probe)
        monkeypatch.setattr(audit_export, "SETTLE_SECONDS", 60)
        end = await audit_export.settled_end(now + timedelta(hours=1))
        assert end == oldest - timedelta(seconds=60)

    async def test_transaction_margin_without_a_clock_margin(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        now = datetime(2026, 12, 15, 12, tzinfo=UTC)
        oldest = now - timedelta(minutes=10)

        async def probe(_stmt: Any) -> Any:
            return SimpleNamespace(now=now, oldest=oldest)

        monkeypatch.setattr(audit_export, "_first", probe)
        monkeypatch.setattr(audit_export, "SETTLE_SECONDS", 0)
        end = await audit_export.settled_end(now + timedelta(hours=1))
        assert end == oldest - audit_export.XACT_MARGIN

    async def test_end_is_never_before_start(self, maker: async_sessionmaker) -> None:
        start = datetime.now(UTC) + timedelta(days=1)
        window = await _window("audit_logs", start, start + timedelta(days=1))
        assert window.end == start
        assert not await audit_export.has_rows(window)


class TestReadRow:
    async def test_record_export_read(self, maker: async_sessionmaker, day: datetime) -> None:
        window = await _window("audit_logs", day, day + timedelta(hours=1), categories=["export"])
        async with maker() as session:
            await audit_export.record_export_read(
                session,
                window,
                actor_id="cli:audit-export",
                actor_email="cli:audit-export",
                via="cli",
                cursor_given=False,
                max_rows=10,
            )
        async with maker() as session:
            row = (
                await session.execute(
                    select(AuditLog)
                    .where(AuditLog.action == AUDIT_EXPORT_READ_ACTION)
                    .order_by(AuditLog.id.desc())
                    .limit(1)
                )
            ).scalar_one()
            try:
                assert row.user_id == "cli:audit-export"
                assert row.resource == "audit_export:audit_logs"
                assert row.user_metadata == {
                    "trail": "audit_logs",
                    "workspace_id": None,
                    "categories": ["export"],
                    "from": audit_export.iso_utc(day),
                    "to": audit_export.iso_utc(window.end),
                    "cursor_given": False,
                    "max_rows": 10,
                    "via": "cli",
                }
            finally:
                await session.delete(row)
                await session.commit()
