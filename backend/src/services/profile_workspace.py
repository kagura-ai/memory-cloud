"""The workspace of a host profile, prepared once per account (#3384).

:func:`ensure_profile_workspace` prepares, for one account and one enabled
host profile (``config/host_profiles.py``), one workspace of that profile, its
owner membership and one private initial context with its search settings row
and vector collection. It is called once a web session was written for the
account on that profile: after a completed password sign-in and after a
completed e-mail sign-up (``api/routes/auth.py``, #3400). A profile is enabled
only outside production (``HOST_PROFILES_ALLOW_ENABLED``, ``config/settings.py``).

The kind of the workspace is its column ``workspaces.host_profile_id``. This
module is the only place that writes the column: once, when the row is created.

The rows are the state. A call reads what exists, creates what is missing and
reports ``ready`` only when everything is there, so a call after any failure
continues on the same workspace and the same context.

The initial context is created only in a workspace that never held a context,
live or soft-deleted. From its first context on the workspace is its owner's:
a context the owner deleted is not created again, and none is added beside the
contexts the owner made (nor past the count the plan allows).

Locks: the per-owner advisory lock of workspace creation and of the first
sign-in, then the workspace row (the context step only), then the ``users``
row. It is released at each commit and therefore taken twice: around the
workspace with its membership, and around the reads and the insert of the
initial context. The workspace row is read again there, ``FOR KEY SHARE``: a
workspace deletion takes the row ``FOR UPDATE`` before the ``users`` rows and
the owner lock only after its commit, so the call waits for it without a cycle,
and a deletion that comes later waits for the context. The unique index on
owner and profile is a second guard for the workspace. Context names have no
unique index: only the lock keeps the initial context single. What follows the
context row needs no lock, because each step can be repeated.

The function commits and rolls back the caller's session. That session must
hold no row lock (the owner lock is waited on) and no unwritten change (taking
the lock flushes).

It never touches the rest of the account: not the current workspace, not
pending referral rewards, not the owned-workspace allowance.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Literal, NamedTuple
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from auth.host_profile import configured_profiles
from auth.workspace_roles import WorkspaceRole
from config.constants import EMBEDDING_MODEL_REGISTRY
from config.host_profiles import HostProfile
from config.settings import get_settings
from db.qdrant import ensure_kagura_memories_collection, get_collection_name
from models.auth import Context, User, Workspace, WorkspaceMember
from models.config import ContextSearchConfig
from repositories.config_repository import new_search_config_row
from services.content_chunk_policy import new_context_content_chunks
from services.context_service import ContextService
from services.workspace_slots import owner_slot_lock
from utils.exceptions import NotFoundException
from utils.logger import get_logger

logger = get_logger(__name__)

#: The display name of the workspace. The API returns it, so it does not name
#: the profile.
WORKSPACE_NAME = "Workspace"


class ProfileWorkspaceStatus(StrEnum):
    """What a call of :func:`ensure_profile_workspace` found or left behind."""

    #: The workspace is prepared. Its context is the initial one with its search
    #: settings and collection, else one the owner has instead, else none.
    READY = "ready"
    #: The owner lock stayed busy; nothing was created. Call again.
    BUSY = "busy"
    #: The workspace exists, the rest is not complete. Call again.
    INCOMPLETE = "incomplete"
    #: Only a soft-deleted workspace of the profile exists, or it was deleted
    #: before its context was created; nothing is created.
    ENDED = "ended"


@dataclass(frozen=True)
class ProfileWorkspaceResult:
    """The outcome of one call.

    Attributes:
        status: See :class:`ProfileWorkspaceStatus`.
        workspace_id: Set on ``ready`` and ``incomplete``.
        context_id: Only on ``ready``: the live context of the configured name,
            else the oldest live context of the workspace. None on ``ready``
            means that the owner removed every context; nothing is re-created,
            so a caller must handle it.
    """

    status: ProfileWorkspaceStatus
    workspace_id: UUID | None = None
    context_id: UUID | None = None


class HostProfileNotEnabledError(LookupError):
    """The id names no enabled host profile of this deployment."""


def _enabled_profile(profile_id: object) -> HostProfile:
    for profile in configured_profiles():
        if profile.enabled and profile.id == profile_id:
            return profile
    raise HostProfileNotEnabledError("Host profile is not configured or not enabled")


async def _profile_workspaces(
    db: AsyncSession, user_id: str, profile_id: str
) -> tuple[UUID | None, bool]:
    """(the live workspace of this owner and profile, whether any row exists at all)."""
    rows = (
        await db.execute(
            select(Workspace.id, Workspace.deleted_at).where(
                Workspace.owner_user_id == user_id, Workspace.host_profile_id == profile_id
            )
        )
    ).all()
    live = [workspace_id for workspace_id, deleted_at in rows if deleted_at is None]
    return (live[0] if live else None), bool(rows)


async def owned_profile_workspace_id(
    db: AsyncSession, user_id: str, *, host_profile: str
) -> UUID | None:
    """The live workspace of this account and host profile, while the account is its owner member.

    One read, no lock. None when there is none: not prepared yet, deleted, or
    the owner membership is gone. Reads the rows only, never the setting.
    """
    return await db.scalar(
        select(Workspace.id)
        .join(WorkspaceMember, WorkspaceMember.workspace_id == Workspace.id)
        .where(
            Workspace.owner_user_id == user_id,
            Workspace.host_profile_id == host_profile,
            Workspace.deleted_at.is_(None),
            WorkspaceMember.user_id == user_id,
            WorkspaceMember.role == WorkspaceRole.OWNER,
        )
    )


async def _create_workspace_row(db: AsyncSession, user_id: str, profile: HostProfile) -> UUID:
    """Insert the workspace and its owner membership; the caller holds the owner lock.

    Commits, which releases the lock.
    """
    account_id = await db.scalar(select(User.id).where(User.user_id == user_id).with_for_update())
    if account_id is None:
        await db.rollback()
        raise NotFoundException("User")
    workspace = Workspace(
        name=WORKSPACE_NAME,
        owner_user_id=user_id,
        plan_name=profile.workspace.plan,
        host_profile_id=profile.id,
    )
    db.add(workspace)
    try:
        await db.flush()
        workspace_id = workspace.id
        db.add(
            WorkspaceMember(
                workspace_id=workspace_id,
                user_id=user_id,
                role=WorkspaceRole.OWNER,
                joined_at=func.now(),
            )
        )
        await db.commit()
    except IntegrityError:
        # The index is the guard when the lock did not serialize two calls.
        await db.rollback()
        existing, _ = await _profile_workspaces(db, user_id, profile.id)
        if existing is None:
            raise
        return existing
    logger.info("profile_workspace_created", account_id=account_id, workspace_id=str(workspace_id))
    return workspace_id


class _Pick(NamedTuple):
    """The context a workspace answers with."""

    #: None: the workspace held contexts, all of them are soft-deleted.
    context_id: UUID | None
    #: It has the configured name: its preparation is completed when needed.
    initial: bool


async def _pick_context(db: AsyncSession, workspace_id: UUID, name: str) -> _Pick | None:
    """The live context of that name, else the oldest live one; None when the
    workspace never held a context.

    Soft-deleted rows count as held: a deletion by the owner keeps the row.
    """
    live, named = Context.deleted_at.is_(None), Context.name == name
    row = (
        await db.execute(
            select(Context.id, live.label("live"), named.label("named"))
            .where(Context.workspace_id == workspace_id)
            .order_by(live.desc(), named.desc(), Context.created_at, Context.id)
            .limit(1)
        )
    ).one_or_none()
    if row is None:
        return None
    return _Pick(row.id, row.named) if row.live else _Pick(None, False)


async def profile_default_context_id(
    db: AsyncSession, workspace_id: UUID, *, host_profile: str
) -> UUID | None:
    """The context a connection of the profile works in when it names none (#3419).

    The live context with the configured name, else the oldest live one. None:
    the workspace holds no live context. One read; creates nothing.

    Raises:
        HostProfileNotEnabledError: The id names no enabled profile.
    """
    name = _enabled_profile(host_profile).workspace.initial_context_name
    pick = await _pick_context(db, workspace_id, name)
    return pick.context_id if pick is not None else None


async def _initial_context(
    db: AsyncSession, user_id: str, workspace_id: UUID, name: str
) -> _Pick | Literal[ProfileWorkspaceStatus.BUSY, ProfileWorkspaceStatus.ENDED]:
    """The context to answer with; the initial one is created in a workspace that
    never held a context. ``BUSY``: the owner lock stayed busy. ``ENDED``: the
    workspace was deleted since it was read.

    The owner lock is not held when this returns.
    """
    pick = await _pick_context(db, workspace_id, name)
    if pick is not None:
        return pick
    if not await owner_slot_lock(db, user_id, wait=True):
        return ProfileWorkspaceStatus.BUSY
    live_workspace = await db.scalar(
        select(Workspace.id)
        .where(Workspace.id == workspace_id, Workspace.deleted_at.is_(None))
        .with_for_update(read=True, key_share=True)
    )
    if live_workspace is None:
        await db.commit()  # releases the owner lock
        return ProfileWorkspaceStatus.ENDED
    pick = await _pick_context(db, workspace_id, name)
    if pick is not None:
        # Release the lock: the search settings may take another advisory lock.
        await db.commit()
        return pick
    try:
        # No context-count check: the workspace never held a context.
        context = await ContextService(db).create_context(
            workspace_id=workspace_id,
            name=name,
            created_by=user_id,
            is_private=True,
            create_collection=False,
        )
        return _Pick(context.id, True)
    except Exception:
        # The context row is committed before the search settings row, so it may
        # exist; the steps that follow then complete it.
        await db.rollback()
        pick = await _pick_context(db, workspace_id, name)
        if pick is None:
            raise
        return pick


async def _search_settings(
    db: AsyncSession, workspace_id: UUID, context_id: UUID
) -> tuple[str, int]:
    """The stored embedding model and dimensions; a missing row is written first.

    The row is the one ``ContextService.create_context`` writes, not the column
    defaults: the embedding model of a context never changes afterwards.
    """
    stored = select(
        ContextSearchConfig.embedding_model, ContextSearchConfig.embedding_dimensions
    ).where(ContextSearchConfig.context_id == context_id)
    row = (await db.execute(stored)).one_or_none()
    if row is None:
        settings = get_settings()
        model = settings.embedding_model
        dimensions = (
            EMBEDDING_MODEL_REGISTRY[model][0]
            if model in EMBEDDING_MODEL_REGISTRY
            else settings.embedding_dimensions
        )
        chunks_on = await new_context_content_chunks(
            db, workspace_id, default_on=settings.default_content_chunks_enabled
        )
        await db.execute(
            pg_insert(ContextSearchConfig)
            .values(
                context_id=context_id,
                semantic_weight=0.6,
                fetch_factor=3,
                **new_search_config_row(settings, content_chunks_enabled=chunks_on),
                embedding_model=model,
                embedding_dimensions=dimensions,
            )
            .on_conflict_do_nothing(index_elements=[ContextSearchConfig.context_id])
        )
        await db.commit()
        # A concurrent call may have written it: use what is stored.
        row = (await db.execute(stored)).one_or_none()
        if row is None:
            raise LookupError("Search settings row not found")
    return row.embedding_model, row.embedding_dimensions


async def ensure_profile_workspace(
    db: AsyncSession, user_id: str, profile_id: str
) -> ProfileWorkspaceResult:
    """Prepare the workspace of an enabled host profile for an account, once.

    Creates what is missing of: one live workspace of the profile owned by the
    account, its ``OWNER`` membership, one private context with the name of the
    profile entry, its search settings row, the vector collection. Parallel and
    repeated calls end on the same rows.

    The context is created only when the workspace never held one, live or
    soft-deleted. Otherwise no context is created or counted: the call answers
    with the live context of the configured name (missing search settings and
    collection are added to it), else with the oldest live context as it is,
    else, when the owner removed every context, with none.

    Do not call this in a transaction that holds a row lock or has unwritten
    changes; the function commits the session.

    The plan of the profile entry is written when the workspace is created; a
    changed ``workspace_plan`` does not touch existing rows. Neither does a
    changed ``initial_context_name``: a workspace that already holds a context
    gets none of the new name, and the call answers with one it has.

    Args:
        db: The session; committed and rolled back by the function.
        user_id: The account (``users.user_id``) that owns the workspace.
        profile_id: The id of an enabled ``HOST_PROFILES`` entry.

    Returns:
        ``ready`` with the workspace and the context: everything is in place;
        the collection of a context of the configured name was ensured in this
        call. ``context_id`` is None when the owner removed every context of
        the workspace. ``busy``: the owner lock
        stayed busy before a workspace existed, nothing was created.
        ``incomplete`` with the workspace: it exists, a later step failed or
        the owner lock stayed busy; the next call continues on the same rows.
        ``ended``: the account has only a soft-deleted workspace of the
        profile, or the workspace was deleted before its context was created;
        nothing is created. The session is usable after each of them. A
        deletion during a call that finds a context can still be answered
        ``ready``, like one right after it: the next call answers ``ended``.

    Raises:
        HostProfileNotEnabledError: ``profile_id`` names no enabled profile;
            raised before any statement.
        NotFoundException: The account does not exist (any more).
    """
    profile = _enabled_profile(profile_id)

    # Reads only before the lock: a write would be flushed by its savepoint
    # and held while waiting.
    workspace_id, _ = await _profile_workspaces(db, user_id, profile.id)
    if workspace_id is None:
        if not await owner_slot_lock(db, user_id, wait=True):
            logger.warning("profile_workspace_owner_lock_busy", step="workspace")
            return ProfileWorkspaceResult(ProfileWorkspaceStatus.BUSY)
        # Another call may have created it while this one waited.
        workspace_id, any_row = await _profile_workspaces(db, user_id, profile.id)
        if workspace_id is None and not any_row:
            workspace_id = await _create_workspace_row(db, user_id, profile)
        else:
            await db.commit()  # releases the owner lock
            if workspace_id is None:
                return ProfileWorkspaceResult(ProfileWorkspaceStatus.ENDED)

    incomplete = ProfileWorkspaceResult(ProfileWorkspaceStatus.INCOMPLETE, workspace_id)
    try:
        pick = await _initial_context(
            db, user_id, workspace_id, profile.workspace.initial_context_name
        )
        if pick is ProfileWorkspaceStatus.ENDED:
            return ProfileWorkspaceResult(ProfileWorkspaceStatus.ENDED)
        if pick is ProfileWorkspaceStatus.BUSY:
            logger.warning(
                "profile_workspace_owner_lock_busy",
                step="context",
                workspace_id=str(workspace_id),
            )
            return incomplete
        ready = ProfileWorkspaceResult(ProfileWorkspaceStatus.READY, workspace_id, pick.context_id)
        if pick.context_id is None or not pick.initial:
            await db.commit()  # ends the read
            return ready
        model, dimensions = await _search_settings(db, workspace_id, pick.context_id)
        await db.commit()  # no transaction stays open across the network call
        await ensure_kagura_memories_collection(dimensions, get_collection_name(model, dimensions))
    except Exception as exc:
        # The next call continues from the rows. The class only: a message may
        # hold a value.
        await db.rollback()
        logger.warning(
            "profile_workspace_incomplete",
            workspace_id=str(workspace_id),
            error_class=type(exc).__name__,
        )
        return incomplete
    return ready
