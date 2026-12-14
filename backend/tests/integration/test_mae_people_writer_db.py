"""The memory_access_events writer against Postgres (#3165).

- a person row (people level patched on: the setting does not exist yet)
  takes its workspace from the account's current workspace when attributed
  to the caller, stores the session ref and fills ``context_private`` from
  ``contexts.is_private`` in the INSERT itself;
- the live-user guard: no row once the account row is gone, and no row
  (within the deadline) while erasure holds the account row;
- agent rows carry ``credential_id`` and ``context_private``;
- erasure pseudonymizes ``user_id``, sets ``auth_session_ref`` to NULL and
  keeps the other person columns, under the five-column append-only function.
"""

from __future__ import annotations

import time
from collections.abc import AsyncIterator
from contextlib import ExitStack
from dataclasses import dataclass
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from auth.history_principal import set_history_principal
from models.auth import Context, User, Workspace
from models.memory_access_event import MemoryAccessEvent
from services.memory_access_event_writer import emit_memory_access_event

pytestmark = pytest.mark.asyncio(loop_scope="session")

_FIVE_COLUMN_FUNCTION = """
CREATE OR REPLACE FUNCTION memory_access_events_append_only()
RETURNS trigger AS $$
BEGIN
    IF TG_OP = 'UPDATE' THEN
        IF (to_jsonb(OLD) - ARRAY['user_id','session_id','run_id','event_metadata',
                                  'auth_session_ref'])
           IS DISTINCT FROM
           (to_jsonb(NEW) - ARRAY['user_id','session_id','run_id','event_metadata',
                                  'auth_session_ref']) THEN
            RAISE EXCEPTION 'memory_access_events is append-only'
                USING ERRCODE = 'restrict_violation';
        END IF;
        RETURN NEW;
    END IF;
    RAISE EXCEPTION 'memory_access_events is append-only; % is not permitted', TG_OP
        USING ERRCODE = 'restrict_violation';
END;
$$ LANGUAGE plpgsql;
"""


@dataclass
class World:
    factory: async_sessionmaker
    user: str
    ws: UUID
    ctx_private: UUID
    ctx_shared: UUID


@pytest_asyncio.fixture(loop_scope="session")
async def world(async_engine) -> AsyncIterator[World]:
    factory = async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)
    tag = uuid4().hex[:8]
    user = f"mae-person-{tag}"
    async with factory() as s:
        s.add(User(email=f"{user}@example.test", user_id=user, name=user, role="user"))
        await s.flush()
        ws = Workspace(
            id=uuid4(),
            name=f"mae-{tag}",
            plan_name="pro",
            owner_user_id=user,
            daily_api_limit=50000,
            weekly_api_limit=250000,
        )
        s.add(ws)
        await s.flush()
        private = Context(
            id=uuid4(), workspace_id=ws.id, name=f"p-{tag}", created_by=user, is_private=True
        )
        shared = Context(
            id=uuid4(), workspace_id=ws.id, name=f"s-{tag}", created_by=user, is_private=False
        )
        s.add_all([private, shared])
        await s.execute(
            text("UPDATE users SET current_workspace_id = :ws WHERE user_id = :u"),
            {"ws": ws.id, "u": user},
        )
        await s.commit()
    world = World(factory, user, ws.id, private.id, shared.id)

    async def _db() -> AsyncIterator[AsyncSession]:
        async with factory() as session:
            yield session

    try:
        with patch("db.base.get_db", new=_db):
            yield world
    finally:
        set_history_principal()
        async with factory() as s:
            await s.execute(text("ALTER TABLE memory_access_events DISABLE TRIGGER USER"))
            await s.execute(
                delete(MemoryAccessEvent).where(MemoryAccessEvent.workspace_id == world.ws)
            )
            await s.execute(text("ALTER TABLE memory_access_events ENABLE TRIGGER USER"))
            # The function stays: on a schema alembic built, the migration's
            # triggers depend on it (DROP FUNCTION would fail and roll this
            # cleanup back), and its body is the head one anyway.
            await s.execute(
                text("DROP TRIGGER IF EXISTS mae_test_no_mutate ON memory_access_events")
            )
            await s.commit()
            await s.execute(
                text("UPDATE users SET current_workspace_id = NULL WHERE user_id = :u"), {"u": user}
            )
            await s.execute(delete(Context).where(Context.workspace_id == world.ws))
            await s.execute(delete(Workspace).where(Workspace.id == world.ws))
            await s.execute(delete(User).where(User.user_id == user))
            await s.commit()


async def _rows(w: World) -> list[MemoryAccessEvent]:
    async with w.factory() as s:
        return list(
            (
                await s.execute(
                    select(MemoryAccessEvent)
                    .where(MemoryAccessEvent.workspace_id == w.ws)
                    .order_by(MemoryAccessEvent.id)
                )
            ).scalars()
        )


def _people_on(stack: ExitStack) -> None:
    stack.enter_context(
        patch("services.memory_access_event_writer.people_level", return_value="all")
    )


async def test_person_deny_row_in_the_current_workspace(world: World) -> None:
    set_history_principal("session", session_ref="b" * 32)
    with ExitStack() as stack:
        _people_on(stack)
        await emit_memory_access_event(
            operation="reference",
            outcome="denied",
            workspace_id=uuid4(),  # the target's: ignored when attributed to the caller
            user_id=world.user,
            policy_decision="rbac_denied",
            extra_metadata={"requested_memory_id": str(uuid4()), "access": "read"},
            attribute_to_caller=True,
        )
        await emit_memory_access_event(
            operation="recall",
            outcome="success",
            workspace_id=world.ws,
            user_id=world.user,
            context_id=world.ctx_private,
            query="a query nobody should store",
        )
        await emit_memory_access_event(
            operation="reference",
            outcome="success",
            workspace_id=world.ws,
            user_id=world.user,
            context_id=world.ctx_shared,
        )
    deny, recall, shared = await _rows(world)
    assert deny.workspace_id == world.ws and deny.context_id is None
    assert deny.principal_type == "session" and deny.auth_session_ref == "b" * 32
    assert deny.agent_id is None and deny.context_private is None
    assert recall.context_private is True
    assert recall.query_hash and "query" not in (recall.query_hash or "")
    assert shared.context_private is False
    serialized = repr(
        [{c.name: getattr(r, c.name) for c in r.__table__.columns} for r in (deny, recall, shared)]
    )
    assert "a query nobody should store" not in serialized
    assert f"{world.user}@example.test" not in serialized


async def test_inert_without_the_setting(world: World) -> None:
    set_history_principal("session", session_ref="c" * 32)
    await emit_memory_access_event(
        operation="export", outcome="success", workspace_id=world.ws, user_id=world.user
    )
    await emit_memory_access_event(
        operation="reference",
        outcome="denied",
        workspace_id=world.ws,
        user_id=world.user,
        attribute_to_caller=True,
    )
    assert await _rows(world) == []


async def test_no_row_for_an_account_that_is_gone(world: World) -> None:
    set_history_principal("oauth", client_id="client-1")
    with ExitStack() as stack:
        _people_on(stack)
        await emit_memory_access_event(
            operation="reference",
            outcome="success",
            workspace_id=world.ws,
            user_id="mae-nobody-" + uuid4().hex[:8],
        )
    assert await _rows(world) == []


async def test_no_row_while_erasure_holds_the_account(world: World) -> None:
    set_history_principal("api_key", credential_id="akey_held")
    async with world.factory() as eraser:
        await eraser.execute(
            text("SELECT 1 FROM users WHERE user_id = :u FOR UPDATE"), {"u": world.user}
        )
        with ExitStack() as stack:
            _people_on(stack)
            error = stack.enter_context(patch("services.memory_access_event_writer.logger.error"))
            started = time.monotonic()
            await emit_memory_access_event(
                operation="reference",
                outcome="success",
                workspace_id=world.ws,
                user_id=world.user,
            )
            elapsed = time.monotonic() - started
        await eraser.rollback()
    assert elapsed < 1.5
    assert error.call_args.args[0] == "memory_access_event_write_failed"
    assert await _rows(world) == []


async def test_agent_row_carries_credential_and_privacy(world: World) -> None:
    from auth.agent_scope import set_agent_scope

    set_history_principal("api_key", credential_id="akey_agent01", key_prefix="kagura_ag")
    set_agent_scope(
        SimpleNamespace(
            agent_id=uuid4(),
            workspace_id=world.ws,
            key_prefix="kagura_ag",
            enforcement_mode="enforce",
        )
    )
    try:
        await emit_memory_access_event(
            operation="load_pinned",
            outcome="success",
            workspace_id=world.ws,
            user_id=world.user,
            context_id=world.ctx_private,
        )
    finally:
        set_agent_scope(None)
    (row,) = await _rows(world)
    assert row.credential_id == "akey_agent01"
    assert row.context_private is True
    assert row.agent_id is not None


async def test_erasure_scrubs_the_session_ref_and_keeps_the_rest(world: World) -> None:
    from services.account_erasure_service import AccountErasureService

    async with world.factory() as s:
        s.add(
            MemoryAccessEvent(
                workspace_id=world.ws,
                user_id=world.user,
                principal_type="session",
                surface="rest",
                operation="reference",
                outcome="success",
                auth_session_ref="d" * 32,
                credential_id="akey_kept",
                client_id="client-kept",
                context_private=True,
                session_id="sess",
                event_metadata={"access": "read"},
            )
        )
        # The head (five-column) body, whichever schema this is. create_all
        # installs no trigger: add one then; on an alembic-built schema the
        # migration's trigger already calls this function.
        await s.execute(text(_FIVE_COLUMN_FUNCTION))
        migration_trigger = (
            await s.execute(
                text(
                    "SELECT 1 FROM pg_trigger WHERE tgname = 'memory_access_events_no_mutate' "
                    "AND tgrelid = 'memory_access_events'::regclass"
                )
            )
        ).first()
        if migration_trigger is None:
            await s.execute(
                text(
                    "CREATE TRIGGER mae_test_no_mutate BEFORE UPDATE OR DELETE "
                    "ON memory_access_events FOR EACH ROW "
                    "EXECUTE FUNCTION memory_access_events_append_only()"
                )
            )
        await s.commit()
        service = AccountErasureService(s)
        assert await service._erase_memory_access_events(world.user) == 1
        await s.commit()
        pseudonym = service._pseudonym(world.user)
    (row,) = await _rows(world)
    assert row.user_id == pseudonym != world.user
    assert row.auth_session_ref is None and row.session_id is None
    assert row.event_metadata == {"redacted": "erased_subject"}
    assert (row.credential_id, row.client_id, row.context_private) == (
        "akey_kept",
        "client-kept",
        True,
    )
