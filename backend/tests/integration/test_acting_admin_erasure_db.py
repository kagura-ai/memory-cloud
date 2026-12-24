"""#3198: an admin write and the account erasure of the admin who makes it.

An admin request passes ``require_admin`` before that admin's own account
erasure commits. Every admin write that records its actor (an
``audit_logs`` row, ``plan_changes.changed_by``,
``workspace_addons.created_by``, ``worker_app_identities.created_by`` /
``updated_by``, a recovered context's ``created_by`` or memory's
``user_id``) locks the actor's ``users`` row in the
transaction that writes it (``services.erasure_write_guard``). Against
Postgres:

- a write whose actor's account is gone is refused (401 ``SYSADMIN-005``)
  and leaves nothing that names the actor, for each class of path: the
  system-role decisions (the actor in the admin-rows lock statement), the
  writes that hold the actor before their other row locks, and those that
  hold it right after the live workspace row they wait on;
- a write that meets a running erasure of its actor waits for that
  erasure's commit and is then refused;
- a write that holds the actor's row first makes the erasure wait; the
  erasure then rewrites the audit row the write committed.

The single-control force transfer is in ``test_force_transfer_erasure_db``.
Run on a private database only (``REQUIRE_TEST_DATABASE=1 TEST_DATABASE_URL=...``).
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import Text, cast, delete, func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.background import BackgroundTasks
from starlette.requests import Request

from api.routes.admin import (
    ContextRecoveryRequest,
    ContextRestoreRequest,
    RoleUpdateRequest,
    delete_user,
    recover_context,
    restore_context,
    update_user_role,
    update_workspace_slot_bonus,
)
from api.routes.admin_mcp_notices import withdraw_mcp_notice
from api.routes.admin_oauth_registration_clients import (
    OAuthRegistrationClientCreateRequest,
    OAuthRegistrationClientUpdateRequest,
    create_oauth_registration_client,
    delete_oauth_registration_client,
    update_oauth_registration_client,
)
from api.routes.admin_plans import (
    AdminUpdateEligibleOnGrantRequest,
    AdminUpdatePlanRequest,
    UpdateAddonRequest,
    update_workspace_eligible_on_grant,
    update_workspace_plan,
    update_workspace_quotas,
)
from api.routes.admin_referrals import RevokeRequest, revoke_referral_grant
from api.routes.admin_sleep import (
    SleepRunForUserRequest,
    trigger_sleep_run_for_user,
    undo_merge_for_report,
)
from api.routes.system_admins import demote_system_admin, promote_to_system_admin
from api.routes.worker_apps import (
    WorkerAppCreateRequest,
    WorkerAppRotateSecretRequest,
    WorkerAppUpdateRequest,
    create_worker_app,
    rotate_worker_app_secret,
    update_worker_app,
)
from auth.workspace_roles import WorkspaceRole
from models.auth import AuditLog, Context, PlanChange, User, Workspace, WorkspaceMember
from models.memory import Memory
from models.resource import WorkspaceAddon
from models.schemas import PromoteToSystemAdminRequest, UpdateWorkspaceSlotBonusRequest
from models.worker_app import WorkerAppIdentity
from services.account_erasure_service import AccountErasureService
from services.erasure_details import erasure_pseudonym
from services.signup_gate_service import SignupGateService
from utils.exceptions import ActingAdminGoneError

pytestmark = [pytest.mark.asyncio(loop_scope="session"), pytest.mark.timeout(120)]


@dataclass
class World:
    maker: async_sessionmaker[AsyncSession]
    actor: str
    email: str
    other_admin: str
    target: str
    workspace_id: UUID
    # A worker app identity the other admin created, and the key a create uses.
    app_key: str
    new_app_key: str
    # A context with no row left whose Qdrant points a recovery finds.
    lost_context_id: UUID

    @property
    def admin(self) -> dict[str, Any]:
        """The principal ``require_admin`` answered before the erasure."""
        return {"user_id": self.actor, "email": self.email, "role": "admin"}

    async def remove_actor(self) -> None:
        """The actor's account is gone (an erasure committed)."""
        async with self.maker() as s:
            await s.execute(delete(User).where(User.user_id == self.actor))
            await s.commit()

    async def carriers(self) -> list[str]:
        """Where the actor's raw id or address is still written."""
        found: list[str] = []
        values = (self.actor, self.email)
        async with self.maker() as s:
            audit_text = func.concat_ws(
                "|", AuditLog.user_id, AuditLog.user_email, cast(AuditLog.user_metadata, Text)
            )
            audits = await s.scalar(
                select(func.count())
                .select_from(AuditLog)
                .where(or_(*(func.strpos(audit_text, v) > 0 for v in values)))
            )
            if audits:
                found.append(f"audit_logs: {audits}")
            plans = await s.scalar(
                select(func.count())
                .select_from(PlanChange)
                .where(PlanChange.changed_by == self.actor)
            )
            if plans:
                found.append(f"plan_changes: {plans}")
            addons = await s.scalar(
                select(func.count())
                .select_from(WorkspaceAddon)
                .where(WorkspaceAddon.created_by == self.actor)
            )
            if addons:
                found.append(f"workspace_addons: {addons}")
            apps = await s.scalar(
                select(func.count())
                .select_from(WorkerAppIdentity)
                .where(
                    or_(
                        WorkerAppIdentity.created_by == self.actor,
                        WorkerAppIdentity.updated_by == self.actor,
                    )
                )
            )
            if apps:
                found.append(f"worker_app_identities: {apps}")
            contexts = await s.scalar(
                select(func.count()).select_from(Context).where(Context.created_by == self.actor)
            )
            if contexts:
                found.append(f"contexts: {contexts}")
            memories = await s.scalar(
                select(func.count()).select_from(Memory).where(Memory.user_id == self.actor)
            )
            if memories:
                found.append(f"memories: {memories}")
        return found


@pytest_asyncio.fixture(loop_scope="session")
async def world(async_engine, fernet_api_key_secret) -> AsyncIterator[World]:
    """An acting admin, a second admin, a target account, a workspace and a
    worker app identity (its secrets need ``fernet_api_key_secret``)."""
    maker = async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)
    tag = uuid4().hex[:8]
    actor, other, target, owner = (
        f"google-oauth2|{name}-{tag}" for name in ("acting", "other", "target", "owner")
    )
    email = f"acting-{tag}@example.com"
    workspace_id = uuid4()
    app_key, new_app_key = f"acting-{tag}", f"acting-new-{tag}"
    async with maker() as s:
        s.add(User(user_id=actor, email=email, role="admin"))
        s.add(User(user_id=other, email=f"other-{tag}@example.com", role="admin"))
        s.add(User(user_id=target, email=f"target-{tag}@example.com", role="user"))
        s.add(User(user_id=owner, email=f"owner-{tag}@example.com", role="user"))
        await s.flush()
        s.add(
            Workspace(
                id=workspace_id,
                name=f"acting-3198-{tag}",
                plan_name="free",
                owner_user_id=owner,
                daily_api_limit=500,
                weekly_api_limit=2500,
            )
        )
        await s.flush()
        s.add(WorkspaceMember(workspace_id=workspace_id, user_id=owner, role=WorkspaceRole.OWNER))
        s.add(
            WorkerAppIdentity(
                platform="discord",
                app_key=app_key,
                display_name="Acting 3198",
                status="unconfigured",
                config_version=1,
                created_by=other,
                updated_by=other,
            )
        )
        await s.commit()

    yield World(maker, actor, email, other, target, workspace_id, app_key, new_app_key, uuid4())

    ids = [actor, other, target, owner]
    pseudonym = erasure_pseudonym(actor)
    async with maker() as s:
        await s.execute(
            delete(AuditLog).where(
                or_(
                    AuditLog.user_id.in_([*ids, pseudonym]),
                    AuditLog.user_email == email,
                    AuditLog.resource.in_([f"user:{u}" for u in ids]),
                    AuditLog.resource == f"workspace:{workspace_id}",
                )
            )
        )
        await s.execute(delete(PlanChange).where(PlanChange.workspace_id == workspace_id))
        await s.execute(delete(WorkspaceAddon).where(WorkspaceAddon.workspace_id == workspace_id))
        await s.execute(
            delete(WorkerAppIdentity).where(WorkerAppIdentity.app_key.in_([app_key, new_app_key]))
        )
        await s.execute(delete(Memory).where(Memory.workspace_id == workspace_id))
        await s.execute(delete(Context).where(Context.workspace_id == workspace_id))
        await s.execute(delete(WorkspaceMember).where(WorkspaceMember.workspace_id == workspace_id))
        await s.execute(delete(Workspace).where(Workspace.id == workspace_id))
        await s.execute(delete(User).where(User.user_id.in_(ids)))
        await s.commit()


def _request() -> Request:
    return Request({"type": "http", "headers": [], "client": ("127.0.0.1", 1)})


async def _signup_gate_config(db: AsyncSession, w: World) -> Any:
    config = await SignupGateService(db)._load_config()
    return await SignupGateService(db).update_config(
        enabled=config.enabled, mode=config.mode, actor=w.admin
    )


async def _recover(db: AsyncSession, w: World) -> Any:
    """Recover a context whose row is gone from one Qdrant point with no
    author: the context gets ``created_by`` and the memory ``user_id`` of
    the acting admin."""
    point = SimpleNamespace(
        id=str(uuid4()), payload={"workspace_id": str(w.workspace_id), "summary": "kept"}
    )
    client = AsyncMock()
    client.scroll.return_value = ([point], None)
    with patch("db.qdrant.get_qdrant_client", return_value=client):
        return await recover_context(
            ContextRecoveryRequest(
                context_id=str(w.lost_context_id),
                workspace_id=str(w.workspace_id),
                dry_run=False,
            ),
            w.admin,
            db,
        )


# Each admin write that records its actor, as its route (or service) runs it.
Write = Callable[[AsyncSession, World], Awaitable[Any]]
# The system-role decisions: the actor is in the admin-rows lock statement.
ROLE_WRITES: dict[str, Write] = {
    "role_put": lambda db, w: update_user_role(
        w.target, RoleUpdateRequest(role="admin"), w.admin, db
    ),
    "promote": lambda db, w: promote_to_system_admin(
        PromoteToSystemAdminRequest(user_id=w.target), w.admin, db
    ),
    "demote": lambda db, w: demote_system_admin(w.other_admin, w.admin, db),
    "delete_user": lambda db, w: delete_user(w.target, w.admin, db),
}
# The writes that hold the actor before their other row locks.
HELD_WRITES: dict[str, Write] = {
    "slot_bonus": lambda db, w: update_workspace_slot_bonus(
        user_id=w.target,
        request=UpdateWorkspaceSlotBonusRequest(delta=1, reason=None),
        admin=w.admin,
        db=db,
    ),
    "quotas": lambda db, w: update_workspace_quotas(
        w.workspace_id, UpdateAddonRequest(addon_member_bonus=1), w.admin, db
    ),
    "sleep_run": lambda db, w: trigger_sleep_run_for_user(
        SleepRunForUserRequest(context_id=uuid4()), w.admin, w.target, db
    ),
    "undo_merge": lambda db, w: undo_merge_for_report(uuid4(), w.admin, 1, db),
    "context_restore": lambda db, w: restore_context(
        uuid4(), ContextRestoreRequest(dry_run=False), w.admin, db
    ),
    "mcp_notice_withdraw": lambda db, w: withdraw_mcp_notice(uuid4(), _request(), w.admin, db),
    "registration_client_create": lambda db, w: create_oauth_registration_client(
        OAuthRegistrationClientCreateRequest(
            name="Acting 3298", redirect_uris=["https://acting.example.com/cb"]
        ),
        _request(),
        w.admin,
        db,
    ),
    "registration_client_update": lambda db, w: update_oauth_registration_client(
        uuid4(), OAuthRegistrationClientUpdateRequest(enabled=False), _request(), w.admin, db
    ),
    "registration_client_delete": lambda db, w: delete_oauth_registration_client(
        uuid4(), _request(), w.admin, db
    ),
    "referral_revoke": lambda db, w: revoke_referral_grant(
        uuid4(), RevokeRequest(reason="test"), w.admin, BackgroundTasks(), db
    ),
    "signup_gate_config": _signup_gate_config,
    "worker_app_create": lambda db, w: create_worker_app(
        WorkerAppCreateRequest(
            platform="discord",
            app_key=w.new_app_key,
            display_name="Acting 3198 new",
            signing_secret="acting-secret",  # noqa: S106 - test value
        ),
        w.admin,
        db,
    ),
    "worker_app_update": lambda db, w: update_worker_app(
        WorkerAppUpdateRequest(display_name="Renamed"), "discord", w.app_key, w.admin, db
    ),
    "worker_app_rotate": lambda db, w: rotate_worker_app_secret(
        WorkerAppRotateSecretRequest(
            signing_secret="acting-rotated",  # noqa: S106 - test value
            retiring_for_seconds=0,
        ),
        "discord",
        w.app_key,
        w.admin,
        db,
    ),
    "context_recover": _recover,
}
# The writes that hold the actor right after the live workspace row they
# wait on (a transaction holding a users row never waits on one).
WORKSPACE_WRITES: dict[str, Write] = {
    "plan": lambda db, w: update_workspace_plan(
        w.workspace_id, AdminUpdatePlanRequest(plan_name="pro", reason="comp"), w.admin, db
    ),
    "eligible_on_grant": lambda db, w: update_workspace_eligible_on_grant(
        w.workspace_id, AdminUpdateEligibleOnGrantRequest(eligible_on_grant=True), w.admin, db
    ),
}
WRITES = {**ROLE_WRITES, **HELD_WRITES, **WORKSPACE_WRITES}


async def _run(world: World, name: str) -> Any:
    async with world.maker() as db:
        return await WRITES[name](db, world)


async def _pid(db: AsyncSession) -> int:
    return await db.scalar(text("SELECT pg_backend_pid()"))


async def _blocked_by(world: World, holder: int, timeout: float = 15) -> int:
    """The backend waiting on a lock ``holder`` holds."""

    async def poll() -> int:
        while True:
            async with world.maker() as observer:
                waiter = await observer.scalar(
                    text(
                        "SELECT pid FROM pg_stat_activity "
                        "WHERE :pid = ANY(pg_blocking_pids(pid)) LIMIT 1"
                    ),
                    {"pid": holder},
                )
            if waiter is not None:
                return waiter
            await asyncio.sleep(0.02)

    return await asyncio.wait_for(poll(), timeout)


@pytest.mark.parametrize("name", list(WRITES))
async def test_a_write_by_an_admin_whose_account_is_gone_is_refused(
    world: World, name: str
) -> None:
    """The erasure committed between ``require_admin`` and the write: the
    write finds no account behind its actor, writes nothing and answers 401
    ``SYSADMIN-005``."""
    await world.remove_actor()

    with pytest.raises(ActingAdminGoneError) as refused:
        await _run(world, name)

    assert refused.value.status_code == 401
    assert refused.value.error_code == "SYSADMIN-005"
    assert await world.carriers() == []
    async with world.maker() as s:
        target_role = await s.scalar(select(User.role).where(User.user_id == world.target))
        other_role = await s.scalar(select(User.role).where(User.user_id == world.other_admin))
        plan = await s.scalar(select(Workspace.plan_name).where(Workspace.id == world.workspace_id))
    assert (target_role, other_role, plan) == ("user", "admin", "free")


@pytest.mark.parametrize(
    "name",
    [
        "role_put",
        "delete_user",
        "slot_bonus",
        "quotas",
        "plan",
        "worker_app_update",
        "context_recover",
    ],
)
async def test_a_write_waits_for_a_running_erasure_of_its_actor_and_is_refused(
    world: World, name: str
) -> None:
    """The erasure holds its subject's ``users`` row ``FOR UPDATE`` from its
    first step to its commit, and rewrites ``audit_logs`` before it. The
    write waits on that row, then finds no account and writes nothing."""
    async with world.maker() as erasure:
        await erasure.execute(select(User.id).where(User.user_id == world.actor).with_for_update())
        holder = await _pid(erasure)
        writing = asyncio.create_task(_run(world, name))
        await _blocked_by(world, holder)
        assert not writing.done(), "the write went past the erasure's row lock"
        await erasure.execute(delete(User).where(User.user_id == world.actor))
        await erasure.commit()

    with pytest.raises(ActingAdminGoneError) as refused:
        await writing
    assert refused.value.error_code == "SYSADMIN-005"
    assert await world.carriers() == []


@pytest.mark.parametrize("name", ["role_put", "slot_bonus"])
async def test_an_erasure_waits_for_a_write_that_holds_its_actor_and_rewrites_its_row(
    world: World, name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The write holds the actor's row first and is paused before its
    commit; the erasure (``_delete_postgres``) waits for that commit, then
    rewrites the audit row the write committed: no raw id or address of the
    erased admin is left."""
    release = asyncio.Event()

    async with world.maker() as db:
        commit = db.commit
        holder: dict[str, int] = {}

        async def paused_commit() -> None:
            holder.setdefault("pid", await _pid(db))
            await release.wait()
            await commit()

        monkeypatch.setattr(db, "commit", paused_commit)
        writing = asyncio.create_task(WRITES[name](db, world))

        async def at_commit() -> None:
            while "pid" not in holder:
                await asyncio.sleep(0.02)

        await asyncio.wait_for(at_commit(), 15)

        async def erase() -> None:
            async with world.maker() as s:
                subject = await s.scalar(select(User).where(User.user_id == world.actor))
                await AccountErasureService(s)._delete_postgres(subject)

        erasing = asyncio.create_task(erase())
        await _blocked_by(world, holder["pid"])
        assert not erasing.done(), "the erasure went past the write's row lock"
        release.set()
        await writing
        await erasing

    assert await world.carriers() == []
    async with world.maker() as s:
        rewritten = await s.scalar(
            select(func.count())
            .select_from(AuditLog)
            .where(AuditLog.user_id == erasure_pseudonym(world.actor))
        )
    assert rewritten


async def test_an_operator_principal_needs_no_account(world: World) -> None:
    """Service mode (#2767): ``operator:<address>`` has no ``users`` row and
    is never refused for it."""
    operator = {"user_id": "operator:ops@example.com", "email": "operator:ops@example.com"}
    async with world.maker() as db:
        response = await update_user_role(
            world.target, RoleUpdateRequest(role="admin"), operator, db
        )
    assert response["new_role"] == "admin"
    async with world.maker() as s:
        await s.execute(
            delete(AuditLog).where(
                AuditLog.user_id == operator["user_id"],
                AuditLog.resource == f"user:{world.target}",
            )
        )
        await s.commit()


@pytest.mark.parametrize("bonus_of", ["actor", "other_admin"])
async def test_a_slot_bonus_and_the_deletion_of_its_admin_never_deadlock(
    world: World, bonus_of: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The slot bonus takes the actor's and the target's ``users`` rows in
    one statement in ``user_id`` order, as the admin deletion's first
    statement takes every counted admin row: with the bonus of an admin
    paused after its locks, the other admin's deletion of the actor waits
    for the bonus's commit and then runs, neither one a deadlock victim
    (#3198). Holding the actor ``FOR KEY SHARE`` first and the target later
    let the deletion take the target between them and wait on the actor."""
    import api.routes.admin as admin_routes

    target = getattr(world, bonus_of)
    real_summary = admin_routes.get_user_workspace_cap_summary
    paused = asyncio.Event()
    release = asyncio.Event()
    holder: dict[str, int] = {}

    async def paused_summary(db: AsyncSession, user_id: str) -> Any:
        holder["pid"] = await _pid(db)
        paused.set()
        await release.wait()
        return await real_summary(db, user_id)

    monkeypatch.setattr(admin_routes, "get_user_workspace_cap_summary", paused_summary)
    async with world.maker() as s:
        other_email = await s.scalar(select(User.email).where(User.user_id == world.other_admin))
    deleter = {"user_id": world.other_admin, "email": other_email, "role": "admin"}

    async def bonus() -> Any:
        async with world.maker() as db:
            return await update_workspace_slot_bonus(
                user_id=target,
                request=UpdateWorkspaceSlotBonusRequest(delta=1, reason=None),
                admin=world.admin,
                db=db,
            )

    async def deletion() -> Any:
        async with world.maker() as db:
            return await delete_user(world.actor, deleter, db)

    granting = asyncio.create_task(bonus())
    await asyncio.wait_for(paused.wait(), 15)
    deleting = asyncio.create_task(deletion())
    try:
        await _blocked_by(world, holder["pid"])
    finally:
        release.set()
    granted, deleted = await asyncio.gather(granting, deleting, return_exceptions=True)

    assert not isinstance(granted, BaseException), granted
    assert not isinstance(deleted, BaseException), deleted
    async with world.maker() as s:
        actor_left = await s.scalar(select(User.id).where(User.user_id == world.actor))
    assert actor_left is None
