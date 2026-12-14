"""Integration tests for the memory_access_events append-only trigger (#1278).

Against a real Postgres test DB. ``create_all`` does not install triggers, so
(like ``test_secret_store_integration``) we install the migration's DDL here,
then assert: DELETE and TRUNCATE always raise; an UPDATE touching a
non-carve-out column raises; an UPDATE limited to the carve-out
(user_id, session_id, run_id, event_metadata, auth_session_ref — the fifth
since f82_3165) is permitted (the erasure lane); the other #3165 columns are
immutable.
"""

from __future__ import annotations

import uuid

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from models.memory_access_event import MemoryAccessEvent

_TRIGGER_DDL = """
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


@pytest_asyncio.fixture
async def mae_triggers(db_session: AsyncSession):
    # Defensive: a prior test whose body raised inside the trigger leaves the
    # committed triggers in place (db_session commits real transactions, no
    # per-test rollback of DDL). Drop-if-exists first so setup is idempotent.
    await db_session.rollback()
    await db_session.execute(
        text("DROP TRIGGER IF EXISTS memory_access_events_no_truncate ON memory_access_events")
    )
    await db_session.execute(
        text("DROP TRIGGER IF EXISTS memory_access_events_no_mutate ON memory_access_events")
    )
    await db_session.execute(text(_TRIGGER_DDL))
    await db_session.execute(
        text(
            "CREATE TRIGGER memory_access_events_no_mutate "
            "BEFORE UPDATE OR DELETE ON memory_access_events "
            "FOR EACH ROW EXECUTE FUNCTION memory_access_events_append_only()"
        )
    )
    await db_session.execute(
        text(
            "CREATE TRIGGER memory_access_events_no_truncate "
            "BEFORE TRUNCATE ON memory_access_events "
            "FOR EACH STATEMENT EXECUTE FUNCTION memory_access_events_append_only()"
        )
    )
    await db_session.commit()
    yield
    await db_session.rollback()
    await db_session.execute(
        text("DROP TRIGGER IF EXISTS memory_access_events_no_truncate ON memory_access_events")
    )
    await db_session.execute(
        text("DROP TRIGGER IF EXISTS memory_access_events_no_mutate ON memory_access_events")
    )
    await db_session.execute(text("DELETE FROM memory_access_events"))
    await db_session.execute(text("DROP FUNCTION IF EXISTS memory_access_events_append_only()"))
    await db_session.commit()


async def _insert(db: AsyncSession) -> int:
    row = MemoryAccessEvent(
        workspace_id=uuid.uuid4(),
        user_id="subject-1",
        principal_type="api_key",
        agent_id=uuid.uuid4(),
        session_id="sess-1",
        run_id="run-1",
        surface="mcp",
        operation="recall",
        outcome="success",
        credential_id="akey_1",
        client_id="client-1",
        auth_session_ref="e" * 32,
        context_private=False,
    )
    db.add(row)
    await db.commit()
    await db.refresh(row)
    return row.id


@pytest.mark.asyncio
async def test_delete_blocked(db_session: AsyncSession, mae_triggers):
    rid = await _insert(db_session)
    with pytest.raises(Exception, match="append-only"):
        await db_session.execute(text("DELETE FROM memory_access_events WHERE id = :i"), {"i": rid})
    await db_session.rollback()


@pytest.mark.asyncio
async def test_truncate_blocked(db_session: AsyncSession, mae_triggers):
    await _insert(db_session)
    with pytest.raises(Exception, match="append-only"):
        await db_session.execute(text("TRUNCATE memory_access_events"))
    await db_session.rollback()


@pytest.mark.asyncio
async def test_immutable_column_update_blocked(db_session: AsyncSession, mae_triggers):
    rid = await _insert(db_session)
    with pytest.raises(Exception, match="append-only"):
        await db_session.execute(
            text("UPDATE memory_access_events SET operation = 'forget' WHERE id = :i"),
            {"i": rid},
        )
    await db_session.rollback()


@pytest.mark.asyncio
async def test_carve_out_update_permitted(db_session: AsyncSession, mae_triggers):
    rid = await _insert(db_session)
    await db_session.execute(
        text(
            "UPDATE memory_access_events SET user_id = 'pseudo', session_id = NULL, "
            'run_id = NULL, event_metadata = \'{"redacted":"erased_subject"}\'::jsonb '
            "WHERE id = :i"
        ),
        {"i": rid},
    )
    await db_session.commit()
    row = await db_session.get(MemoryAccessEvent, rid)
    assert row.user_id == "pseudo"
    assert row.session_id is None


@pytest.mark.asyncio
async def test_session_ref_alone_may_be_scrubbed(db_session: AsyncSession, mae_triggers):
    # #3165: erasure sets auth_session_ref to NULL.
    rid = await _insert(db_session)
    await db_session.execute(
        text("UPDATE memory_access_events SET auth_session_ref = NULL WHERE id = :i"),
        {"i": rid},
    )
    await db_session.commit()
    row = await db_session.get(MemoryAccessEvent, rid)
    await db_session.refresh(row)
    assert row.auth_session_ref is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "assignment",
    ["credential_id = 'akey_2'", "client_id = 'client-2'", "context_private = true"],
)
async def test_other_person_columns_are_immutable(
    db_session: AsyncSession, mae_triggers, assignment: str
):
    rid = await _insert(db_session)
    with pytest.raises(Exception, match="append-only"):
        await db_session.execute(
            text(f"UPDATE memory_access_events SET {assignment} WHERE id = :i"),  # noqa: S608 - fixed literals
            {"i": rid},
        )
    await db_session.rollback()
