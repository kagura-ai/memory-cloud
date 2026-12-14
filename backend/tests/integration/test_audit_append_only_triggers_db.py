"""The #3166 append-only rules on Postgres, with the DDL the revision ships.

``audit_logs``: the action, the time and the value hashes never change; the IP
address and user agent only to NULL; the actor, resource and metadata columns
stay writable (account erasure, the pseudonym re-key); a row younger than 89
days is never deleted; TRUNCATE never. ``workspace_operation_history``: only
the account-id columns change (``target_id`` on membership rows only);
TRUNCATE never; a row younger than 29 days is deleted only with its
workspace, checked at COMMIT, so a transaction that deletes the history first
and then the workspace (the order v0.203.0's erasure and user deletion use)
commits.

The ``triggers`` fixture installs the statements of
``alembic/versions/f84_3166_audit_append_only.py`` (``tests/audit_triggers``)
and drops them before the rows are cleaned up.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, timedelta
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import delete, insert, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from models.auth import AuditLog, Workspace
from models.operation_history import OperationHistory
from tests import audit_triggers
from utils.datetime import utcnow

pytestmark = pytest.mark.asyncio(loop_scope="session")

RESTRICT_VIOLATION = "23001"


def _sqlstate(error: IntegrityError) -> str | None:
    orig = error.orig
    return getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)


class _World:
    """Rows of one test, deleted afterwards (after the triggers are dropped)."""

    def __init__(self, maker: async_sessionmaker[AsyncSession]) -> None:
        self.maker = maker
        self.tag = uuid.uuid4().hex[:12]
        self.workspaces: list[uuid.UUID] = []

    async def audit(self, *, age_days: float = 0, **values: Any) -> int:
        row = {
            "user_email": f"actor-{self.tag}@example.invalid",
            "user_id": f"actor-{self.tag}",
            "action": f"append-only-{self.tag}",
            "resource": f"user:subject-{self.tag}",
            "old_value_hash": "a" * 64,
            "new_value_hash": "b" * 64,
            "user_metadata": {"target_user_id": f"subject-{self.tag}"},
            "ip_address": "192.0.2.10",
            "user_agent": "agent/1",
            "created_at": utcnow() - timedelta(days=age_days),
            **values,
        }
        async with self.maker() as db:
            row_id = (
                await db.execute(insert(AuditLog).values(row).returning(AuditLog.id))
            ).scalar()
            await db.commit()
        assert row_id is not None
        return row_id

    async def workspace(self, *, soft_deleted: bool = False) -> uuid.UUID:
        workspace_id = uuid.uuid4()
        async with self.maker() as db:
            db.add(
                Workspace(
                    id=workspace_id,
                    name=f"append-only-{self.tag}",
                    owner_user_id=f"owner-{self.tag}",
                    plan_name="free",
                    deleted_at=utcnow() if soft_deleted else None,
                )
            )
            await db.commit()
        self.workspaces.append(workspace_id)
        return workspace_id

    async def history(
        self, workspace_id: uuid.UUID, *, age_days: float = 0, **values: Any
    ) -> uuid.UUID:
        event_id = uuid.uuid4()
        if workspace_id not in self.workspaces:
            self.workspaces.append(workspace_id)
        row = {
            "id": event_id,
            "workspace_id": workspace_id,
            "context_id": uuid.uuid4(),
            "context_private": False,
            "context_owner_id": f"owner-{self.tag}",
            "occurred_at": utcnow().replace(tzinfo=UTC) - timedelta(days=age_days),
            "actor_user_id": f"actor-{self.tag}",
            "subject_user_id": f"subject-{self.tag}",
            "principal_kind": "session",
            "surface": "web",
            "operation": "memory.updated",
            "target_type": "memory",
            "target_id": str(uuid.uuid4()),
            "outcome": "success",
            "count": 1,
            "changed_fields": ["summary"],
            **values,
        }
        async with self.maker() as db:
            await db.execute(insert(OperationHistory.__table__).values(row))
            await db.commit()
        return event_id

    async def cleanup(self) -> None:
        async with self.maker() as db:
            await db.execute(delete(AuditLog).where(AuditLog.action == f"append-only-{self.tag}"))
            await db.execute(
                delete(OperationHistory).where(OperationHistory.workspace_id.in_(self.workspaces))
            )
            await db.execute(delete(Workspace).where(Workspace.id.in_(self.workspaces)))
            await db.commit()


@pytest_asyncio.fixture(loop_scope="session")
async def world(async_engine: AsyncEngine) -> AsyncIterator[_World]:
    world = _World(async_sessionmaker(async_engine, expire_on_commit=False))
    yield world
    await world.cleanup()


@pytest_asyncio.fixture(loop_scope="session")
async def triggers(async_engine: AsyncEngine, world: _World) -> AsyncIterator[None]:
    """The shipped triggers for the test; dropped before ``world`` cleans up."""
    async with async_engine.connect() as conn:
        await audit_triggers.install_with(conn)
    try:
        yield
    finally:
        async with async_engine.connect() as conn:
            await audit_triggers.drop_with(conn)


async def _refused(maker: async_sessionmaker[AsyncSession], sql: str, **params: Any) -> str:
    """Run ``sql`` and commit; it must be refused. Returns the message."""
    async with maker() as db:
        with pytest.raises(IntegrityError) as error:
            await db.execute(text(sql), params)
            await db.commit()
        await db.rollback()
    assert _sqlstate(error.value) == RESTRICT_VIOLATION
    return str(error.value.orig)


async def _audit_row(maker: async_sessionmaker[AsyncSession], row_id: int) -> dict[str, Any] | None:
    async with maker() as db:
        row = (
            (await db.execute(select(AuditLog.__table__).where(AuditLog.id == row_id)))
            .mappings()
            .first()
        )
    return None if row is None else dict(row)


async def _history_row(
    maker: async_sessionmaker[AsyncSession], event_id: uuid.UUID
) -> dict[str, Any] | None:
    async with maker() as db:
        row = (
            (
                await db.execute(
                    select(OperationHistory.__table__).where(OperationHistory.id == event_id)
                )
            )
            .mappings()
            .first()
        )
    return None if row is None else dict(row)


# --- audit_logs ---------------------------------------------------------------


@pytest.mark.parametrize(
    "assignment",
    [
        "action = 'changed'",
        "created_at = created_at - interval '1 day'",
        "old_value_hash = NULL",
        "new_value_hash = 'c'",
        "id = id + 1000000000",
    ],
)
async def test_audit_protected_columns_never_change(
    world: _World, triggers: None, assignment: str
) -> None:
    row_id = await world.audit()
    before = await _audit_row(world.maker, row_id)
    message = await _refused(
        world.maker,
        f"UPDATE audit_logs SET {assignment} WHERE id = :id",  # noqa: S608 - fixed literals
        id=row_id,
    )
    assert "audit_logs is append-only; only the erasure columns may be updated" in message
    assert await _audit_row(world.maker, row_id) == before


async def test_audit_erasure_columns_may_change(world: _World, triggers: None) -> None:
    """What account erasure and the re-key write: actor, address, resource,
    metadata, and the request metadata cleared."""
    row_id = await world.audit()
    async with world.maker() as db:
        await db.execute(
            update(AuditLog)
            .where(AuditLog.id == row_id)
            .values(
                user_id="pseudonym-1",
                user_email="pseudonym-2",
                resource="user:pseudonym-1",
                user_metadata={"target_user_id": "pseudonym-1"},
                ip_address=None,
                user_agent=None,
            )
        )
        await db.commit()
    after = await _audit_row(world.maker, row_id)
    assert after is not None
    assert (after["user_id"], after["ip_address"], after["user_agent"]) == (
        "pseudonym-1",
        None,
        None,
    )
    # clearing again (a re-run) is no change and passes too
    async with world.maker() as db:
        await db.execute(
            update(AuditLog).where(AuditLog.id == row_id).values(ip_address=None, user_agent=None)
        )
        await db.commit()


@pytest.mark.parametrize(
    ("seed", "assignment"),
    [
        ({}, "ip_address = '198.51.100.7'"),
        ({}, "user_agent = 'agent/2'"),
        ({"ip_address": None}, "ip_address = '198.51.100.7'"),
        ({"user_agent": None}, "user_agent = 'agent/2'"),
    ],
)
async def test_audit_request_metadata_may_only_be_cleared(
    world: _World, triggers: None, seed: dict[str, Any], assignment: str
) -> None:
    row_id = await world.audit(**seed)
    await _refused(
        world.maker,
        f"UPDATE audit_logs SET {assignment} WHERE id = :id",  # noqa: S608 - fixed literals
        id=row_id,
    )


async def test_audit_rows_with_an_escaped_nul_in_metadata_can_be_rewritten(
    world: _World, triggers: None
) -> None:
    """``user_metadata`` is ``json``; a legacy row holds an escaped U+0000 that
    ``jsonb`` rejects (#2348). The guard never converts the row."""
    row_id = await world.audit(user_metadata=None)
    async with world.maker() as db:
        await db.execute(
            text(
                "UPDATE audit_logs SET user_metadata = "
                'CAST(\'{"k":"bad\\u0000","target_user_id":"subject"}\' AS json) '
                "WHERE id = :id"
            ),
            {"id": row_id},
        )
        await db.commit()
        await db.execute(
            text(
                "UPDATE audit_logs SET user_id = 'pseudonym', ip_address = NULL, "
                'user_agent = NULL, user_metadata = CAST(\'{"k":"bad\\u0000",'
                '"target_user_id":"pseudonym"}\' AS json) WHERE id = :id'
            ),
            {"id": row_id},
        )
        await db.commit()
        stored = (
            await db.execute(
                text("SELECT user_metadata::text FROM audit_logs WHERE id = :id"), {"id": row_id}
            )
        ).scalar_one()
    assert stored == '{"k":"bad\\u0000","target_user_id":"pseudonym"}'


@pytest.mark.parametrize("age_days", [0, 30, 88])
async def test_audit_rows_younger_than_89_days_are_never_deleted(
    world: _World, triggers: None, age_days: int
) -> None:
    row_id = await world.audit(age_days=age_days)
    message = await _refused(world.maker, "DELETE FROM audit_logs WHERE id = :id", id=row_id)
    assert "a row newer than 89 days may not be deleted" in message
    assert await _audit_row(world.maker, row_id) is not None


async def test_audit_rows_older_than_89_days_may_be_deleted(world: _World, triggers: None) -> None:
    """The retention purge (90 days at least) and the sync prune (90 days)."""
    row_id = await world.audit(age_days=90)
    async with world.maker() as db:
        result = await db.execute(delete(AuditLog).where(AuditLog.id == row_id))
        await db.commit()
    assert result.rowcount == 1  # type: ignore[attr-defined]
    assert await _audit_row(world.maker, row_id) is None


async def test_audit_logs_cannot_be_truncated(world: _World, triggers: None) -> None:
    await world.audit()
    message = await _refused(world.maker, "TRUNCATE audit_logs")
    assert "TRUNCATE is not permitted" in message


async def test_audit_inserts_are_untouched(world: _World, triggers: None) -> None:
    row_id = await world.audit(ip_address=None, user_agent=None, user_metadata=None)
    assert await _audit_row(world.maker, row_id) is not None


# --- workspace_operation_history ----------------------------------------------


@pytest.mark.parametrize(
    "assignment",
    [
        "operation = 'memory.deleted'",
        "occurred_at = occurred_at - interval '1 day'",
        "workspace_id = gen_random_uuid()",
        "context_id = NULL",
        "context_private = true",
        "changed_fields = '[]'::jsonb",
        "outcome = 'failure'",
        "count = 2",
        "target_type = 'member'",
        "principal_kind = 'api_key'",
        "credential_id = 'akey_x'",
    ],
)
async def test_history_columns_outside_the_carve_out_never_change(
    world: _World, triggers: None, assignment: str
) -> None:
    event_id = await world.history(await world.workspace())
    before = await _history_row(world.maker, event_id)
    message = await _refused(
        world.maker,
        f"UPDATE workspace_operation_history SET {assignment} WHERE id = :id",  # noqa: S608
        id=event_id,
    )
    assert "only the erasure columns may be updated" in message
    assert await _history_row(world.maker, event_id) == before


async def test_history_account_columns_may_change(world: _World, triggers: None) -> None:
    """``erase_operation_history`` and the re-key: actor, subject, context owner;
    ``target_id`` of a membership row."""
    workspace_id = await world.workspace()
    event_id = await world.history(workspace_id)
    member_id = await world.history(
        workspace_id, operation="member.added", target_type="member", target_id="subject"
    )
    async with world.maker() as db:
        await db.execute(
            update(OperationHistory)
            .where(OperationHistory.id == event_id)
            .values(actor_user_id="p1", subject_user_id="p2", context_owner_id="p3")
        )
        await db.execute(
            update(OperationHistory)
            .where(OperationHistory.id == member_id)
            .values(target_id="p2", subject_user_id="p2")
        )
        await db.commit()
    event = await _history_row(world.maker, event_id)
    member = await _history_row(world.maker, member_id)
    assert event is not None and member is not None
    assert (event["actor_user_id"], event["subject_user_id"], event["context_owner_id"]) == (
        "p1",
        "p2",
        "p3",
    )
    assert member["target_id"] == "p2"


@pytest.mark.parametrize("target_type", ["memory", "credential", "context"])
async def test_history_target_id_changes_on_membership_rows_only(
    world: _World, triggers: None, target_type: str
) -> None:
    event_id = await world.history(
        await world.workspace(), target_type=target_type, target_id="subject"
    )
    await _refused(
        world.maker,
        "UPDATE workspace_operation_history SET target_id = 'pseudonym' WHERE id = :id",
        id=event_id,
    )


async def test_a_recent_row_of_an_existing_workspace_is_refused_at_commit(
    world: _World, triggers: None
) -> None:
    """The DELETE itself runs; the deferred rule refuses at COMMIT."""
    event_id = await world.history(await world.workspace(), age_days=28)
    async with world.maker() as db:
        result = await db.execute(delete(OperationHistory).where(OperationHistory.id == event_id))
        assert result.rowcount == 1  # type: ignore[attr-defined]
        with pytest.raises(IntegrityError) as error:
            await db.commit()
    assert _sqlstate(error.value) == RESTRICT_VIOLATION
    assert "a row newer than 29 days may only be deleted with its workspace" in str(
        error.value.orig
    )
    assert await _history_row(world.maker, event_id) is not None


async def test_a_soft_deleted_workspace_still_keeps_its_recent_rows(
    world: _World, triggers: None
) -> None:
    event_id = await world.history(await world.workspace(soft_deleted=True))
    async with world.maker() as db:
        await db.execute(delete(OperationHistory).where(OperationHistory.id == event_id))
        with pytest.raises(IntegrityError):
            await db.commit()
    assert await _history_row(world.maker, event_id) is not None


@pytest.mark.parametrize("age_days", [30, 400])
async def test_rows_older_than_29_days_may_be_deleted(
    world: _World, triggers: None, age_days: int
) -> None:
    """The retention purge (30 days at least) of a live workspace."""
    event_id = await world.history(await world.workspace(), age_days=age_days)
    async with world.maker() as db:
        await db.execute(delete(OperationHistory).where(OperationHistory.id == event_id))
        await db.commit()
    assert await _history_row(world.maker, event_id) is None


async def test_recent_rows_of_a_workspace_that_is_gone_may_be_deleted(
    world: _World, triggers: None
) -> None:
    event_id = await world.history(uuid.uuid4())
    async with world.maker() as db:
        await db.execute(delete(OperationHistory).where(OperationHistory.id == event_id))
        await db.commit()
    assert await _history_row(world.maker, event_id) is None


@pytest.mark.parametrize("history_first", [True, False], ids=["history-first", "workspace-first"])
async def test_history_and_its_workspace_deleted_in_one_transaction_commit(
    world: _World, triggers: None, history_first: bool
) -> None:
    """``history-first`` is the order of v0.203.0's erasure and user deletion
    (``account_erasure_service``, ``user_deletion_service``): the rule checks
    at COMMIT, when the workspace row is gone."""
    workspace_id = await world.workspace()
    events = [await world.history(workspace_id, age_days=age) for age in (0, 5, 40)]
    statements = [
        delete(OperationHistory).where(OperationHistory.workspace_id == workspace_id),
        delete(Workspace).where(Workspace.id == workspace_id),
    ]
    async with world.maker() as db:
        for statement in statements if history_first else reversed(statements):
            await db.execute(statement)
        await db.commit()
    for event_id in events:
        assert await _history_row(world.maker, event_id) is None


async def test_a_refused_delete_rolls_back_the_whole_transaction(
    world: _World, triggers: None
) -> None:
    """A recent row of a workspace that survives the transaction fails it all,
    the deletes that were allowed included."""
    live, gone = await world.workspace(), await world.workspace()
    kept = await world.history(live)
    purged = await world.history(gone)
    async with world.maker() as db:
        await db.execute(
            delete(OperationHistory).where(OperationHistory.workspace_id.in_([live, gone]))
        )
        await db.execute(delete(Workspace).where(Workspace.id == gone))
        with pytest.raises(IntegrityError):
            await db.commit()
    assert await _history_row(world.maker, kept) is not None
    assert await _history_row(world.maker, purged) is not None


async def test_history_cannot_be_truncated(world: _World, triggers: None) -> None:
    await world.history(await world.workspace())
    message = await _refused(world.maker, "TRUNCATE workspace_operation_history")
    assert "TRUNCATE is not permitted" in message


async def test_the_shared_helper_drops_what_a_migration_left(
    async_engine: AsyncEngine, world: _World
) -> None:
    """``tests/conftest.py`` drops the five before each test, so a cleanup
    after a migration test still deletes its rows."""
    async with async_engine.connect() as conn:
        await audit_triggers.install_with(conn)
        assert await conn.run_sync(audit_triggers.present) == set(audit_triggers.TRIGGERS)
    audit_triggers.drop_if_present()
    async with async_engine.connect() as conn:
        assert await conn.run_sync(audit_triggers.present) == set()
    row_id = await world.audit()
    async with world.maker() as db:
        await db.execute(delete(AuditLog).where(AuditLog.id == row_id))
        await db.commit()
