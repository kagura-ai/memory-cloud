"""Every writer that changes ``audit_logs`` or the operation history, with the
#3166 append-only triggers on.

The shipped DDL (``f84_3166_audit_append_only``) is installed for the test body
and dropped before the cleanups:

- account erasure (``AccountErasureService``) of a subject who owns a workspace
  with recent history, is a member of another with history naming them, and
  has audit rows of their own (with IP address and user agent), rows about
  them and legacy rows with an escaped U+0000 in ``user_metadata``; then its
  re-run (``cli.reprocess_erasures``);
- the pseudonym re-key (``cli.rekey_erasure_pseudonyms`` apply) over the same;
- admin user deletion purging a workspace with recent history (history first,
  then the workspace, as v0.203.0 does);
- the operation history purge, the ``audit_logs`` purge and the sync activity
  prune.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from api.routes.admin import UserDeleteRequest, delete_user
from auth.workspace_roles import WorkspaceRole
from cli import rekey_erasure_pseudonyms as rekey
from cli.reprocess_erasures import reprocess_erasures
from models.auth import Workspace
from models.erasure import ErasureRequest
from services import sync_audit
from services.account_erasure_service import _audit_salt
from services.erasure_details import erasure_pseudonym
from tasks.audit_log_tasks import purge_audit_logs
from tasks.operation_history_tasks import purge_operation_history
from tests import audit_triggers
from tests.integration._append_only_world import AppendOnlyWorld, audit_row, history_row
from utils.hashing import sha256_hex


@pytest_asyncio.fixture(autouse=True)
async def _acting_admin_account(acting_accounts) -> None:
    """The acting admin is a real account (#3198): an admin write locks its
    actor's ``users`` row and refuses an id with none."""
    await acting_accounts("operator", "admin-runner")


pytestmark = [pytest.mark.asyncio(loop_scope="session"), pytest.mark.timeout(120)]

SALT_B = "rotated-salt-for-3166-append-only"
NUL = "\\u0000"  # an escaped U+0000 in json text


@pytest_asyncio.fixture(loop_scope="session")
async def world(async_engine: AsyncEngine) -> AsyncIterator[AppendOnlyWorld]:
    world = AppendOnlyWorld(async_sessionmaker(async_engine, expire_on_commit=False))
    yield world
    await world.cleanup()


@pytest_asyncio.fixture(loop_scope="session")
async def triggers(
    async_engine: AsyncEngine, world: AppendOnlyWorld, connector_world: Any, purge_audits: list
) -> AsyncIterator[None]:
    """The shipped triggers for the test body; dropped before the fixtures it
    depends on delete what the test wrote."""
    async with async_engine.connect() as conn:
        await audit_triggers.install_with(conn)
    try:
        yield
    finally:
        async with async_engine.connect() as conn:
            await audit_triggers.drop_with(conn)


@pytest.fixture
def stores():
    """The erasure's and the re-run's vector store, Redis and session calls."""
    with (
        patch(
            "services.account_erasure_service.delete_user_points",
            new=AsyncMock(return_value={"kagura_memories": 0}),
        ),
        patch("services.vector_erasure.list_memory_collections", AsyncMock(return_value=[])),
        patch("services.account_erasure_service.clear_co_activations", AsyncMock(return_value=0)),
        patch("services.account_erasure_service.clear_user_rate_limits", AsyncMock(return_value=0)),
        patch(
            "services.account_erasure_service.get_redis_client",
            new=MagicMock(return_value=MagicMock(setex=AsyncMock(), delete=AsyncMock())),
        ),
        patch("services.account_erasure_service.get_session_manager", new=lambda: None),
        patch(
            "services.security_notification_service.purge_user_notification_state",
            AsyncMock(return_value=0),
        ),
        patch("services.erasure_details.update_memory_payload_in_qdrant", AsyncMock()),
        patch("db.qdrant.delete_context_points_everywhere", AsyncMock(return_value={})),
    ):
        yield


async def _subject(db: AsyncSession, people: Any, world: AppendOnlyWorld) -> dict[str, Any]:
    """An account with a sole-owned workspace (recent history), membership of
    another (history naming them) and audit rows, legacy ones included."""
    subject = await people.user("erased")
    admin = await people.user("admin")
    email, admin_email = f"{subject}@example.com", f"{admin}@example.com"
    solo = (await people.workspace(subject)).id
    shared = (await people.workspace(admin, **{subject: WorkspaceRole.MEMBER})).id
    await db.commit()
    solo_history = [
        await world.history(solo, actor_user_id=subject, age_days=d) for d in (0, 9, 40)
    ]
    shared_history = {
        "member": await world.history(
            shared,
            actor_user_id=admin,
            subject_user_id=subject,
            operation="member.added",
            target_type="member",
            target_id=subject,
        ),
        "owned": await world.history(
            shared, actor_user_id=subject, context_owner_id=subject, context_private=True
        ),
        "credential": await world.history(
            shared, actor_user_id=subject, target_type="credential", target_id=subject
        ),
    }
    audit = {
        "own": await world.audit(user_id=subject, user_email=email, resource=f"user:{subject}"),
        "about": await world.audit(
            user_id=admin,
            user_email=admin_email,
            resource=f"user:{subject}",
            user_metadata={"target_user_id": subject},
        ),
        "own_nul": await world.audit(
            user_id=subject,
            user_email=email,
            metadata_json=f'{{"keep":"bad{NUL}","promoted_by":"{subject}"}}',
        ),
        "about_nul": await world.audit(
            user_id=admin,
            user_email=admin_email,
            resource="workspace:unrelated",
            metadata_json=f'{{"k":"bad{NUL}","target_user_id":"{subject}"}}',
        ),
    }
    return {
        "sub": subject,
        "admin": admin,
        "solo": solo,
        "solo_history": solo_history,
        "shared_history": shared_history,
        "audit": audit,
    }


async def _metadata_text(world: AppendOnlyWorld, row_id: int) -> str:
    async with world.maker() as db:
        return (
            await db.execute(
                text("SELECT user_metadata::text FROM audit_logs WHERE id = :id"), {"id": row_id}
            )
        ).scalar_one()


async def _erase(db: AsyncSession, people: Any, world: AppendOnlyWorld, sub: str) -> UUID:
    pseudonym = erasure_pseudonym(sub)
    world.audit_actors.append(pseudonym)
    world.erasure_users.append(pseudonym)
    await people.erase(sub)  # asserts the request completed
    request_id = await db.scalar(
        select(ErasureRequest.id).where(ErasureRequest.user_id == pseudonym)
    )
    assert request_id is not None
    return request_id


async def test_account_erasure_and_its_rerun_with_the_triggers_on(
    db_session: AsyncSession,
    connector_world: Any,
    world: AppendOnlyWorld,
    stores: None,
    triggers: None,
) -> None:
    seeded = await _subject(db_session, connector_world, world)
    sub = seeded["sub"]
    p = erasure_pseudonym(sub)

    request_id = await _erase(db_session, connector_world, world, sub)

    # the sole-owned workspace went, with its history: history first, then the
    # workspace, in one transaction; the deferred rule checked at COMMIT
    await db_session.rollback()
    assert await db_session.get(Workspace, seeded["solo"]) is None
    for event_id in seeded["solo_history"]:
        assert await history_row(world.maker, event_id) is None
    # the shared workspace's history keeps its rows, account ids rewritten
    member = await history_row(world.maker, seeded["shared_history"]["member"])
    owned = await history_row(world.maker, seeded["shared_history"]["owned"])
    credential = await history_row(world.maker, seeded["shared_history"]["credential"])
    assert member and owned and credential
    assert (member["subject_user_id"], member["target_id"]) == (p, p)
    assert (owned["actor_user_id"], owned["context_owner_id"]) == (p, p)
    assert (credential["actor_user_id"], credential["target_id"]) == (p, sub)
    # audit rows: the subject's own lose their request metadata
    own = await audit_row(world.maker, seeded["audit"]["own"])
    about = await audit_row(world.maker, seeded["audit"]["about"])
    assert own and about
    assert (own["user_id"], own["resource"]) == (p, f"user:{p}")
    assert (own["ip_address"], own["user_agent"]) == (None, None)
    assert own["created_at"] is not None and own["action"] == world.action
    assert (about["resource"], about["user_metadata"]) == (f"user:{p}", {"target_user_id": p})
    assert about["ip_address"] == "192.0.2.10"  # the admin's own request
    for key in ("own_nul", "about_nul"):
        stored = await _metadata_text(world, seeded["audit"][key])
        assert f"bad{NUL}" in stored and p in stored and sub not in stored, stored

    applied = await reprocess_erasures(db_session, request_id=request_id, dry_run=False)
    assert applied.scanned == 1
    assert applied.skipped == []


async def test_the_pseudonym_rekey_with_the_triggers_on(
    db_session: AsyncSession,
    connector_world: Any,
    world: AppendOnlyWorld,
    stores: None,
    triggers: None,
) -> None:
    # The re-key rewrites every request row: start from none (#2686).
    await db_session.execute(delete(ErasureRequest))
    await db_session.commit()
    seeded = await _subject(db_session, connector_world, world)
    sub = seeded["sub"]
    p_a = sha256_hex(sub, salt=_audit_salt())
    p_b = sha256_hex(p_a, salt=SALT_B)
    world.audit_actors.append(p_b)
    world.erasure_users.append(p_b)
    await _erase(db_session, connector_world, world, sub)

    with (
        patch("services.account_erasure_service._audit_salt", return_value=SALT_B),
        patch.object(rekey, "list_memory_collections", AsyncMock(return_value=[])),
    ):
        applied = await rekey.rekey_erasure_pseudonyms(db_session, dry_run=False)

    assert applied.columns.get("audit_logs.user_id", 0) >= 2
    assert applied.columns.get("workspace_operation_history.subject_user_id", 0) >= 1
    own = await audit_row(world.maker, seeded["audit"]["own"])
    member = await history_row(world.maker, seeded["shared_history"]["member"])
    assert own and member
    assert own["user_id"] == p_b
    assert (member["subject_user_id"], member["target_id"]) == (p_b, p_b)
    for key in ("own_nul", "about_nul"):
        stored = await _metadata_text(world, seeded["audit"][key])
        assert f"bad{NUL}" in stored and p_b in stored and p_a not in stored, stored


async def test_admin_user_deletion_purging_a_workspace_with_the_triggers_on(
    db_session: AsyncSession,
    connector_world: Any,
    world: AppendOnlyWorld,
    purge_audits: list,
    vectors: Any,
    triggers: None,
) -> None:
    target = await connector_world.user("departing")
    owner = await connector_world.user("owner")
    solo = (await connector_world.workspace(target)).id
    shared = (await connector_world.workspace(owner, **{target: WorkspaceRole.MEMBER})).id
    purge_audits.append(solo)
    await db_session.commit()
    purged = [await world.history(solo, actor_user_id=target, age_days=d) for d in (0, 3, 50)]
    member = await world.history(
        shared, operation="member.added", target_type="member", target_id=target
    )

    response = await delete_user(
        target,
        {"user_id": "operator"},
        db_session,
        UserDeleteRequest(delete_workspaces=[solo]),
    )

    assert [w["id"] for w in response["purged_workspaces"]] == [str(solo)]
    for event_id in purged:
        assert await history_row(world.maker, event_id) is None
    kept = await history_row(world.maker, member)
    assert kept is not None and kept["target_id"] == erasure_pseudonym(target)


async def test_retention_purges_with_the_triggers_on(
    world: AppendOnlyWorld, triggers: None
) -> None:
    workspace_id = await world.workspace()
    history = {age: await world.history(workspace_id, age_days=age) for age in (1, 29.5, 31, 400)}
    audit = {age: await world.audit(age_days=age) for age in (1, 89.5, 91, 400)}
    sync = {
        age: await world.audit(
            age_days=age,
            user_email=sync_audit.ACTIVITY_EMAIL,
            action="sync.run.prepared",
            resource=f"sync:{uuid4()}",
            user_metadata={"schema": sync_audit.SCHEMA},
        )
        for age in (1, 120)
    }

    async with world.maker() as db:
        # bounded batches, oldest first: as many as rows older than 90 days
        for _ in range(100):
            await sync_audit.prune_activity(db)
            await db.commit()
            if await audit_row(world.maker, sync[120]) is None:
                break
        history_counts = await purge_operation_history(db, base_days=30)
        audit_counts = await purge_audit_logs(db, days=90)

    assert history_counts["deleted"] >= 2 and audit_counts["deleted"] >= 2
    assert await audit_row(world.maker, sync[120]) is None
    assert await audit_row(world.maker, sync[1]) is not None
    for age, event_id in history.items():
        assert (await history_row(world.maker, event_id) is None) == (age > 30), age
    for age, row_id in audit.items():
        assert (await audit_row(world.maker, row_id) is None) == (age > 90), age
