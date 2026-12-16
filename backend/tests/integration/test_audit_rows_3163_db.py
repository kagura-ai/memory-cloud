"""The audit rows #3163 adds, against Postgres.

- An admin's user deletion writes ``user_deleted`` in its transaction, with
  the account's id in the two shapes the erasure re-run rewrites for an
  account that no longer exists (``resource=user:<id>``, ``target_user_id``).
- The sign-up gate's config change, allowlist add and allowlist removal each
  commit one row with the change: ids and the provider, never the subject,
  its label or an address.
- An accepted invitation writes ``workspace_invitation_accepted`` with the
  membership: the invitation's public id, never the address.
- A context export's row waits for a running erasure of its caller and is
  not written once the erasure commits (no row, no export).

Run on a private database only (``REQUIRE_TEST_DATABASE=1 TEST_DATABASE_URL=...``).
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from api.routes.admin import delete_user
from models.auth import AuditLog, User, Workspace, WorkspaceInvitation, WorkspaceMember
from models.erasure import ErasureRequest
from models.signup_gate import SignupAllowlistEntry, SignupGateConfig
from services.audit_log_catalog import (
    CONTEXT_EXPORTED_ACTION,
    INVITATION_ACCEPTED_ACTION,
    SIGNUP_ALLOWLIST_ADDED_ACTION,
    SIGNUP_ALLOWLIST_REMOVED_ACTION,
    SIGNUP_GATE_CONFIG_UPDATED_ACTION,
    USER_DELETED_ACTION,
)
from services.erasure_details import erasure_pseudonym, pseudonymize_audit_trail
from services.invitation_service import InvitationService
from services.signup_gate_service import SignupGateService
from utils.datetime import utcnow
from utils.exceptions import NotFoundException


@pytest_asyncio.fixture(autouse=True)
async def _acting_admin_account(acting_accounts) -> None:
    """The acting admin is a real account (#3198): an admin write locks its
    actor's ``users`` row and refuses an id with none."""
    await acting_accounts("admin-3163")


pytestmark = pytest.mark.asyncio(loop_scope="session")

ADMIN = {"user_id": "admin-3163", "email": "admin-3163@example.test", "role": "admin"}


def _uid(prefix: str) -> str:
    return f"{prefix}-{uuid4().hex[:10]}"


@pytest_asyncio.fixture(loop_scope="session")
async def maker(async_engine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)


@pytest_asyncio.fixture(loop_scope="session")
async def world(db_session: AsyncSession) -> AsyncIterator[SimpleNamespace]:
    people: list[str] = []
    workspaces: list[UUID] = []
    start = await db_session.scalar(select(AuditLog.id).order_by(AuditLog.id.desc()).limit(1))
    config = await SignupGateService(db_session).get_config()
    previous = (config.enabled, config.mode)

    async def person(email: str | None = None, **cols) -> str:
        user_id = cols.pop("user_id", _uid("p"))
        db_session.add(
            User(
                email=email or f"{user_id}@example.test",
                user_id=user_id,
                role=cols.pop("role", "user"),
                email_verified_at=utcnow(),
                **cols,
            )
        )
        await db_session.commit()
        people.append(user_id)
        return user_id

    async def workspace(owner: str) -> UUID:
        ws = Workspace(id=uuid4(), name=_uid("ws"), owner_user_id=owner, plan_name="pro")
        db_session.add(ws)
        await db_session.flush()
        db_session.add(WorkspaceMember(workspace_id=ws.id, user_id=owner, role="owner"))
        await db_session.commit()
        workspaces.append(ws.id)
        return ws.id

    async def rows(action: str) -> list[AuditLog]:
        return list(
            await db_session.scalars(
                select(AuditLog)
                .where(AuditLog.action == action, AuditLog.id > (start or 0))
                .order_by(AuditLog.id)
                .execution_options(populate_existing=True)
            )
        )

    yield SimpleNamespace(person=person, workspace=workspace, rows=rows, db=db_session)
    await db_session.rollback()
    await db_session.execute(
        update(SignupGateConfig)
        .where(SignupGateConfig.id == 1)
        .values(enabled=previous[0], mode=previous[1])
    )
    await db_session.execute(delete(AuditLog).where(AuditLog.id > (start or 0)))
    await db_session.execute(delete(Workspace).where(Workspace.id.in_(workspaces)))
    await db_session.execute(delete(User).where(User.user_id.in_(people)))
    await db_session.commit()


async def test_an_admin_deletion_writes_one_row_the_erasure_rerun_rewrites(
    world, maker, vectors
) -> None:
    gone = await world.person(name="Gone Person")
    async with maker() as s:
        await delete_user(gone, dict(ADMIN), s)

    [row] = await world.rows(USER_DELETED_ACTION)
    assert (row.user_id, row.user_email) == (ADMIN["user_id"], ADMIN["email"])
    assert row.resource == f"user:{gone}"
    assert row.user_metadata["target_user_id"] == gone
    assert row.user_metadata["api_keys"] == 0
    assert row.user_metadata["workspaces_purged"] == 0
    assert f"{gone}@example.test" not in repr(row.user_metadata)
    assert "Gone Person" not in repr(row.user_metadata)
    assert row.ip_address is None and row.user_agent is None

    # the account no longer exists: the re-run's orphaned sweep rewrites both shapes
    async with maker() as s:
        await pseudonymize_audit_trail(s, None, [], orphaned_only=True, mention_subs=[gone])
        await s.commit()
    [row] = await world.rows(USER_DELETED_ACTION)
    pseudonym = erasure_pseudonym(gone)
    assert row.resource == f"user:{pseudonym}"
    assert row.user_metadata["target_user_id"] == pseudonym
    assert gone not in repr(row.user_metadata) + row.resource


async def test_the_gate_config_change_commits_its_row(world, maker) -> None:
    async with maker() as s:
        before = await SignupGateService(s).get_config()
        was = (before.enabled, before.mode)
        await SignupGateService(s).update_config(enabled=not was[0], mode="manual", actor=ADMIN)

    [row] = await world.rows(SIGNUP_GATE_CONFIG_UPDATED_ACTION)
    assert (row.user_id, row.resource) == (ADMIN["user_id"], "signup_gate:config")
    assert row.user_metadata == {
        "enabled": not was[0],
        "mode": "manual",
        "previous_enabled": was[0],
        "previous_mode": was[1],
    }


async def test_an_allowlist_add_and_removal_commit_their_rows(world, maker) -> None:
    address = f"{_uid('pending')}@example.test"
    async with maker() as s:
        entry = await SignupGateService(s).add_to_allowlist_entry(
            provider="google",
            subject_id=f"pending:{address}",
            subject_label=address,
            added_by_user_id=ADMIN["user_id"],
            actor=ADMIN,
        )
    entry_id = entry.id
    [added] = await world.rows(SIGNUP_ALLOWLIST_ADDED_ACTION)
    assert added.resource == f"signup_allowlist:{entry_id}"
    assert added.user_metadata == {
        "allowlist_entry_id": str(entry_id),
        "provider": "google",
        "pending": True,
    }

    async with maker() as s:
        await SignupGateService(s).remove_from_allowlist(entry_id, actor=ADMIN)
    [removed] = await world.rows(SIGNUP_ALLOWLIST_REMOVED_ACTION)
    assert removed.user_metadata == {"allowlist_entry_id": str(entry_id), "provider": "google"}
    for row in (added, removed):
        assert address not in repr(row.user_metadata) + row.resource
    assert await world.db.get(SignupAllowlistEntry, entry_id) is None


async def test_a_refused_add_writes_no_row(world, maker) -> None:
    address = f"{_uid('dup')}@example.test"
    for _ in range(2):
        async with maker() as s:
            try:
                await SignupGateService(s).add_to_allowlist_entry(
                    provider="google",
                    subject_id=f"pending:{address}",
                    subject_label=address,
                    added_by_user_id=ADMIN["user_id"],
                    actor=ADMIN,
                )
            except ValueError:
                # The second add of the same subject is refused: that refusal
                # is the case under test, and it must leave no row.
                pass
    rows = await world.rows(SIGNUP_ALLOWLIST_ADDED_ACTION)
    assert len(rows) == 1
    await world.db.execute(
        delete(SignupAllowlistEntry).where(SignupAllowlistEntry.subject_label == address)
    )
    await world.db.commit()


async def test_an_accepted_invitation_writes_its_row_with_the_membership(world, maker) -> None:
    owner = await world.person()
    workspace_id = await world.workspace(owner)
    address = f"{_uid('invitee')}@example.test"
    invitee = await world.person(address)
    invitation = WorkspaceInvitation(
        workspace_id=workspace_id,
        token=uuid4().hex + uuid4().hex,
        email=address,
        role="member",
        invited_by=owner,
        expires_at=utcnow() + timedelta(days=7),
    )
    world.db.add(invitation)
    await world.db.commit()
    await world.db.refresh(invitation)

    actor = {"user_id": invitee, "sub": invitee, "email": address}
    async with maker() as s:
        await InvitationService(s).accept_invitation(
            token=invitation.token, user_id=invitee, user_email=address, actor=actor
        )
        await s.commit()

    [row] = await world.rows(INVITATION_ACCEPTED_ACTION)
    assert row.user_id == invitee
    assert row.resource == f"workspace:{workspace_id}"
    assert row.user_metadata == {
        "workspace_id": str(workspace_id),
        "target": invitation.public_id,
        "via": "session",
        "role": "member",
    }
    assert address not in repr(row.user_metadata)


async def test_an_invitation_from_a_session_names_its_id_never_the_address(world, maker) -> None:
    from api.routes.invitations import create_invitation, delete_invitation
    from models.schemas import WorkspaceInvitationCreate

    owner = await world.person()
    workspace_id = await world.workspace(owner)
    address = f"{_uid('invited')}@example.test"
    session = {"user_id": owner, "sub": owner, "email": f"{owner}@example.test"}
    async with maker() as s:
        created = await create_invitation(
            workspace_id=workspace_id,
            request=WorkspaceInvitationCreate(email=address, role="admin"),
            current_user=dict(session),
            db=s,
        )
    async with maker() as s:
        await delete_invitation(
            workspace_id=workspace_id,
            invitation_id=created.id,
            current_user=dict(session),
            db=s,
        )

    [made] = await world.rows("workspace_invitation_created")
    [revoked] = await world.rows("workspace_invitation_revoked")
    assert made.user_metadata == {
        "workspace_id": str(workspace_id),
        "target": created.id,
        "via": "session",
        "role": "admin",
    }
    assert revoked.user_metadata["target"] == created.id
    assert revoked.user_metadata["via"] == "session"
    for row in (made, revoked):
        assert address not in repr(row.user_metadata) + row.resource


async def test_an_export_waits_for_a_running_erasure_and_writes_no_row(world, maker) -> None:
    """Copilot on PR #3170: an erasure that commits between the export and its
    row must not leave the raw id and address in ``audit_logs``. The row's
    writer holds the caller's ``users`` row (``hold_remember_author``): it
    waits for the erasure's lock, then finds the account erased."""
    from api.routes.contexts import export_context

    subject = await world.person()
    request_id = uuid4()
    async with maker() as erasure, maker() as writer:
        # the erasure holds the user row, as ``_guard_erasure_run`` does
        await erasure.execute(select(User.id).where(User.user_id == subject).with_for_update())
        service = SimpleNamespace(
            db=writer, export_context=AsyncMock(return_value=SimpleNamespace(memory_count=1))
        )
        user = {"user_id": subject, "sub": subject, "email": f"{subject}@example.test"}
        exporting = asyncio.create_task(
            export_context(context_id=uuid4(), user=user, service=service)
        )
        await asyncio.sleep(0.5)
        assert not exporting.done(), "the row was written under a running erasure"

        erasure.add(
            ErasureRequest(
                id=request_id,
                user_id=erasure_pseudonym(subject),
                user_email_hash="b" * 64,
                initiated_by="admin",
                reason_code="user_request_via_support",
                status="complete",
                completed_at=utcnow(),
                deleted_data_summary={"postgres": {"audit_logs_pseudonymized": 0}},
            )
        )
        await erasure.execute(delete(User).where(User.user_id == subject))
        await erasure.commit()
        try:
            with pytest.raises(NotFoundException):
                await asyncio.wait_for(exporting, 10)
            await writer.rollback()
            assert [
                r for r in await world.rows(CONTEXT_EXPORTED_ACTION) if r.user_id == subject
            ] == []
        finally:
            await world.db.execute(delete(ErasureRequest).where(ErasureRequest.id == request_id))
            await world.db.commit()


async def test_an_export_by_a_live_account_writes_its_row(world, maker) -> None:
    from api.routes.contexts import export_context

    subject = await world.person()
    context_id = uuid4()
    async with maker() as writer:
        service = SimpleNamespace(
            db=writer, export_context=AsyncMock(return_value=SimpleNamespace(memory_count=3))
        )
        user = {"user_id": subject, "sub": subject, "email": f"{subject}@example.test"}
        await export_context(context_id=context_id, user=user, service=service)

    [row] = [r for r in await world.rows(CONTEXT_EXPORTED_ACTION) if r.user_id == subject]
    assert row.resource == f"context:{context_id}"
    assert row.user_metadata == {"workspace_id": None, "memory_count": 3, "via": "session"}
