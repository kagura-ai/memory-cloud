"""Capacity-over lock for Free workspaces (#1941).

A workspace that comes back to Free from a subscription keeps every memory
and file it stored on the paid plan. Without a lock it could keep searching
all of them on Free, so a workspace that is over the Free capacity is locked
until it is cleaned up or re-subscribed:

* **Locked** when the plan is Free, the entitlement came from the billing
  service (``entitlement_source == external_billing`` — a self-hosted or
  admin-managed Free workspace is never locked), and the live memory count is
  over ``effective_memory_limit`` OR the stored file bytes are over
  ``effective_storage_limit_bytes``.
* **Blocked while locked**: reads (recall, reference, explore, pinned and
  guardrail loads …), writes (remember, update, uploads, context creation).
* **Still allowed**: listing, deleting (memories, contexts, files), export,
  usage and plan pages — everything the owner needs to get back under the cap.

The state is computed at gate time from two indexed aggregates (the live
memory COUNT and the reducible-storage SUM of ``services/storage_counts.py``,
#1961) and never stored, so deleting down to the cap or a plan push unlocks on
the very next call with nothing to invalidate.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import asdict, dataclass
from enum import StrEnum
from typing import Any
from uuid import UUID

from sqlalchemy import ColumnElement, and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from config.plan_tiers import PlanName
from config.settings import get_settings
from models.auth import ENTITLEMENT_SOURCE_EXTERNAL_BILLING, Context, Workspace, WorkspaceMember
from services.memory_counts import live_memory_count_stmt
from services.storage_counts import reducible_storage_bytes
from utils.exceptions import CapacityLockedError

# The web page where the owner sees the plan, the usage and the way back.
CLEANUP_PATH = "/workspace/settings/plan"


class CapacityPolicy(StrEnum):
    """How a context-resolving call treats a capacity-locked workspace (#1948).

    Every caller of ``PermissionService.resolve_context_for_workspace_read`` /
    ``check_context_access`` (and the ``check_context_write`` / ``_owner``
    wrappers) names its policy explicitly — there is no default, so a new route
    cannot forget the decision either way. The words are the MCP table's
    (``CAPACITY_LOCK_BLOCKED_TOOLS`` / ``CAPACITY_LOCK_ALLOWED_TOOLS``):

    * ``BLOCKED`` — the call reads or writes memory content; refused with
      ``CAPACITY-001`` once the caller is authorized.
    * ``ALLOWED`` — the cleanup / inspection surface (list, delete, export,
      metadata) that must keep working so the owner can get back under the cap;
      also a service-gated MCP tool's resolver, whose service checks itself.

    MCP handlers do not name a policy: they pass the running tool's
    (``mcp_server.tools._helpers.mcp_capacity_policy``, #1954). This is the
    content-capacity axis; who may read or write is ``auth.workspace_roles.Access``.
    """

    BLOCKED = "blocked"
    ALLOWED = "allowed"


def cleanup_url() -> str:
    """Absolute URL of the plan/usage page a locked workspace is sent to."""
    base_url = get_settings().frontend_url.strip().rstrip("/")
    return f"{base_url}{CLEANUP_PATH}"


@dataclass(frozen=True)
class CapacityLock:
    """How far a locked workspace is over its Free capacity.

    ``over_memories`` / ``over_bytes`` are 0 on an axis that is within its
    limit, so a client can render "remove N memories / X MB" from them alone.
    """

    memory_count: int
    memory_limit: int
    over_memories: int
    used_bytes: int
    storage_limit_bytes: int
    over_bytes: int
    cleanup_url: str

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)

    def to_error(self) -> CapacityLockedError:
        return CapacityLockedError(**self.as_dict())


def is_lock_candidate(workspace: Workspace) -> bool:
    """Whether the plan and provenance alone could put ``workspace`` in the lock.

    No query: callers use it to skip the two counts for every paid,
    self-hosted or admin-managed workspace.
    """
    return (
        workspace.plan_name == PlanName.FREE
        and workspace.entitlement_source == ENTITLEMENT_SOURCE_EXTERNAL_BILLING
    )


async def capacity_lock_state(db: AsyncSession, workspace: Workspace) -> CapacityLock | None:
    """The lock on ``workspace``, or ``None`` when it is not locked.

    Args:
        db: Session to count with.
        workspace: The workspace whose data is being read or written — the
            TARGET context's workspace, which may differ from the caller's
            session workspace.

    Returns:
        A :class:`CapacityLock` when over capacity, else ``None``.
    """
    if not is_lock_candidate(workspace):
        return None
    return await _measure(
        db,
        workspace.id,
        memory_limit=int(workspace.effective_memory_limit),
        storage_limit=int(workspace.effective_storage_limit_bytes),
    )


async def projected_free_capacity(db: AsyncSession, workspace: Workspace) -> CapacityLock | None:
    """The lock ``workspace`` WOULD be in once it is back on Free, or ``None``.

    For the pre-expiry notice: the workspace is still on its paid plan, so its
    own effective limits do not apply. The Free tier's limits are taken with
    the bonuses a downgrade keeps — the rule ``DowngradeEligibilityService``
    applies (addons and the referral bonus are retained, a zero-base tier
    never stacks them). The counting is the lock's own — the shared
    reducible-storage figure (#1961) — so the notice, the lock and the
    downgrade eligibility read all agree.
    """
    from config.plan_tiers import PLAN_TIERS
    from models.auth import stacked_limit

    free = PLAN_TIERS[PlanName.FREE]
    memory_limit = stacked_limit(
        free.memory_limit,
        (workspace.addon_memory_bonus or 0) + (workspace.referral_memory_bonus or 0),
    )
    storage_limit = stacked_limit(
        free.storage_limit_bytes, (workspace.addon_storage_bonus_mb or 0) * 1024 * 1024
    )
    return await _measure(db, workspace.id, memory_limit=memory_limit, storage_limit=storage_limit)


async def _measure(
    db: AsyncSession, workspace_id: UUID, *, memory_limit: int, storage_limit: int
) -> CapacityLock | None:
    """Count the workspace against the given limits; ``None`` when within both."""
    memory_count = int(await db.scalar(live_memory_count_stmt(workspace_id)) or 0)
    # #1961: the one storage figure, shared with the downgrade-eligibility read,
    # on every call. The upload counter (``workspace_storage_usage``) is not a
    # sound short-cut: it is delta-maintained, floored at 0, never reseeded
    # from the rows and read as 0 when its row is missing, so "counter within
    # the limit → unlocked" can skip a lock that eligibility reports — and the
    # lock payload must carry the same ``used_bytes`` eligibility does. The
    # SUM is indexed by workspace and bounded by the Free storage limit.
    used_bytes = await reducible_storage_bytes(db, workspace_id)
    # 0 is a real limit (no storage / no memories, #3112). Negative plan limits
    # are refused at startup; the guard only keeps a stray negative from
    # locking a workspace.
    over_memories = max(0, memory_count - memory_limit) if memory_limit >= 0 else 0
    over_bytes = max(0, used_bytes - storage_limit) if storage_limit >= 0 else 0
    if over_memories == 0 and over_bytes == 0:
        return None
    return CapacityLock(
        memory_count=memory_count,
        memory_limit=memory_limit,
        over_memories=over_memories,
        used_bytes=used_bytes,
        storage_limit_bytes=storage_limit,
        over_bytes=over_bytes,
        cleanup_url=cleanup_url(),
    )


async def is_workspace_member(db: AsyncSession, workspace_id: UUID, user_id: str) -> bool:
    """Whether ``user_id`` holds a membership row in ``workspace_id``."""
    found = await db.scalar(
        select(WorkspaceMember.id).where(
            WorkspaceMember.workspace_id == workspace_id,
            WorkspaceMember.user_id == user_id,
        )
    )
    return found is not None


async def ensure_not_capacity_locked(
    db: AsyncSession,
    workspace_or_id: Workspace | UUID | str | None,
    *,
    user_id: str | None = None,
    outsider: bool = False,
) -> None:
    """Raise :class:`CapacityLockedError` when the workspace is locked.

    ``None`` or an unknown id passes: the caller's own not-found / permission
    handling owns that case, and the lock must never turn into an existence
    oracle.

    Args:
        db: Session.
        workspace_or_id: The target workspace (model or id).
        user_id: The caller, when the workspace came from a client-supplied
            id (a context, a memory, a file). A caller who is not a member of
            the locked workspace — a public-context reader — is refused
            without the counts or the cleanup URL, which describe someone
            else's workspace. ``None`` when the workspace is the caller's own
            authenticated session workspace.
        outsider: The caller is never a member — a share-key reader, whose
            principal carries the key creator's user id. Always refused with
            the redacted form.
    """
    if workspace_or_id is None:
        return
    if isinstance(workspace_or_id, Workspace):
        workspace: Workspace | None = workspace_or_id
    else:
        try:
            workspace_id = (
                workspace_or_id if isinstance(workspace_or_id, UUID) else UUID(workspace_or_id)
            )
        except (ValueError, TypeError, AttributeError):
            return
        workspace = await db.get(Workspace, workspace_id)
    if workspace is None:
        return
    await _raise_if_locked(db, workspace, user_id, outsider=outsider)


async def _raise_if_locked(
    db: AsyncSession, workspace: Workspace, user_id: str | None, *, outsider: bool = False
) -> None:
    lock = await capacity_lock_state(db, workspace)
    if lock is None:
        return
    if outsider:
        raise CapacityLockedError.for_outsider()
    # The membership read runs only for a locked workspace — never on the hot path.
    if user_id is not None and not await is_workspace_member(db, workspace.id, user_id):
        raise CapacityLockedError.for_outsider()
    raise lock.to_error()


def lock_candidate_predicate() -> ColumnElement[bool]:
    """SQL twin of :func:`is_lock_candidate`.

    Lets a caller that resolves workspaces from ids fetch only the ones that
    could be locked, so a paid / self-hosted / admin-managed workspace costs
    no more than the one lookup it needed anyway.
    """
    return and_(
        Workspace.plan_name == PlanName.FREE,
        Workspace.entitlement_source == ENTITLEMENT_SOURCE_EXTERNAL_BILLING,
    )


def _as_uuid(value: object) -> UUID | None:
    if isinstance(value, UUID):
        return value
    try:
        return UUID(str(value))
    except (ValueError, TypeError, AttributeError):
        return None


async def ensure_contexts_not_capacity_locked(
    db: AsyncSession,
    context_ids: Iterable[UUID | str | None],
    *,
    user_id: str | None = None,
    outsider: bool = False,
) -> None:
    """:func:`ensure_not_capacity_locked` for every workspace owning ``context_ids``.

    One query for the whole set, deduplicated per workspace and filtered to
    lock candidates in SQL: contexts of paid workspaces add no further read.
    """
    ids = {cid for raw in context_ids if raw is not None and (cid := _as_uuid(raw)) is not None}
    if not ids:
        return
    workspaces = (
        await db.scalars(
            select(Workspace)
            .where(
                Workspace.id.in_(select(Context.workspace_id).where(Context.id.in_(ids))),
                lock_candidate_predicate(),
            )
            .order_by(Workspace.id)
        )
    ).all()
    for workspace in workspaces:
        await _raise_if_locked(db, workspace, user_id, outsider=outsider)


async def ensure_context_not_capacity_locked(
    db: AsyncSession,
    context_id: UUID | str | None,
    *,
    user_id: str | None = None,
    outsider: bool = False,
) -> None:
    """:func:`ensure_contexts_not_capacity_locked` for one context."""
    await ensure_contexts_not_capacity_locked(db, [context_id], user_id=user_id, outsider=outsider)
