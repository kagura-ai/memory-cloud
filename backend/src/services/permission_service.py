"""Permission Service for RBAC (Role-Based Access Control).

Issue #115 Phase B-2: Workspace-level Multi-tenancy

Manages access control at workspace and context levels.
"""

from typing import Any, NewType, cast
from uuid import UUID

from sqlalchemy import and_, false, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import ColumnElement

from auth.credential_delegation import credential_is_delegated
from auth.workspace_roles import (
    ACCESS_READ,
    ACCESS_WRITE,
    CONTEXT_ROLE_WEIGHTS,
    Access,
    ContextRole,
    WorkspaceRole,
    access_for_context_role,
    access_for_workspace_role,
    reachable_context_ids,
    reaches_context,
)
from auth.workspace_roles import (
    WORKSPACE_ROLE_WEIGHTS as ORG_ROLE_WEIGHTS,
)
from db.qdrant import chunk_points_supported
from models.auth import Context, ContextMember, Workspace, WorkspaceMember
from models.memory import Memory
from models.schemas import ContextSearchConfigUpdate
from services.capacity_lock import CapacityPolicy, ensure_not_capacity_locked
from services.identity_link_service import (
    is_same_owner,
    opens_private_context,
    private_context_visible,
)
from services.plan_seats import (
    ensure_context_writable,
    ensure_member_seated,
    member_seat_suspended,
)
from services.workspace_service import WorkspaceService
from services.workspace_side import id_in_scope, row_in_scope
from services.workspace_slot_gate import (
    SlotPolicy,
    active_workspace_predicate,
    ensure_slot_active,
    slot_suspended,
)
from services.workspace_slots import workspace_slots_enforced
from utils.exceptions import AuthorizationError, NotFoundException, ValidationError
from utils.logger import get_logger

logger = get_logger(__name__)

# Brand types for authz identities (Issue #383).
# NewType is zero-cost at runtime but prevents str/str argument swaps at pyright.
# Mint at authz function boundaries; do not leak these into repository layers.
CallerId = NewType("CallerId", str)
MemoryAuthorId = NewType("MemoryAuthorId", str)


# ``AuthorizationError.reason`` of a write refused for the viewer role, so a
# caller can tell it from the other 403s (a guardrail needs context EDITOR).
VIEWER_READ_ONLY_REASON = "viewer_read_only"


def is_below_member_role(role: object) -> bool:
    """A workspace role under ``member`` (a viewer, or a value outside the
    known set): read-only. Compared by weight, never by the role's name."""
    weight = ORG_ROLE_WEIGHTS.get(cast(WorkspaceRole, role), 0)
    return weight < ORG_ROLE_WEIGHTS.get(WorkspaceRole.MEMBER, 0)


def _below_member(member: WorkspaceMember | None) -> bool:
    """A membership row whose role is under ``member`` (a viewer): read-only.

    Compared by weight, so a role string outside the known set counts as
    read-only too. ``None`` (no row) is not decided here.
    """
    return member is not None and is_below_member_role(member.role)


def reach_filter(member: WorkspaceMember) -> Any | None:
    """The SQL twin of ``reaches_context`` for a listing of ``Context`` rows.

    ``None`` means no filter (every context of the workspace), otherwise a
    clause on ``Context.id`` — ``false()`` when the member reaches nothing.
    Privacy is not part of it; callers add their own privacy filter.
    """
    reachable = reachable_context_ids(member.role, member.allowed_context_ids)
    if reachable is None:
        return None
    if not reachable:
        return false()
    return Context.id.in_(reachable)


async def reachable_memory_filter(
    db: AsyncSession, user_id: str, *, key_workspace_id: UUID | str | None = None
) -> ColumnElement[bool]:
    """The caller's reach over ``Memory`` rows when no context is named (#2325).

    One predicate from every membership of a live workspace, by the reach rule
    (``reachable_context_ids``, Migration 042): an owner, an admin and a viewer
    with no list reach every context of that workspace; a member or viewer
    with a list exactly the listed contexts of that workspace; a member with
    no list, or an empty list, nothing. A workspace the caller is not a member
    of is out, whatever it still holds of theirs, and so is one where the
    member has no seat on the plan (#1943) — the context resolvers refuse it
    there too. ``false()`` when nothing is reached. A row with no context is
    reached with the whole workspace only (owner, admin, viewer with no list):
    a list names contexts, so it never covers one. Privacy is not part of it:
    the callers restrict the rows to the caller's own, which stay readable in
    any context the caller reaches, private or not.

    ``key_workspace_id`` confines a workspace-scoped API key to its own
    workspace (#963), as the context resolvers do.

    A slot-suspended workspace (#2918) is out as well, in the same statement
    (``active_workspace_predicate``; nothing is added unless the mode is
    ``enforce``).
    """
    stmt = (
        select(WorkspaceMember, Workspace)
        .join(Workspace, Workspace.id == WorkspaceMember.workspace_id)
        .where(WorkspaceMember.user_id == user_id, Workspace.deleted_at.is_(None))
    )
    slot_active = active_workspace_predicate()
    if slot_active is not None:
        stmt = stmt.where(slot_active)
    if key_workspace_id is not None:
        stmt = stmt.where(WorkspaceMember.workspace_id == UUID(str(key_workspace_id)))
    open_workspaces: list[UUID] = []
    clauses: list[ColumnElement[bool]] = []
    for member, workspace in (await db.execute(stmt)).all():
        if not row_in_scope(workspace):  # #3423: of another host profile
            continue
        reachable = reachable_context_ids(member.role, member.allowed_context_ids)
        if reachable == frozenset() or await member_seat_suspended(db, workspace, member):
            continue
        if reachable is None:
            open_workspaces.append(workspace.id)
        else:
            clauses.append(
                and_(Memory.workspace_id == workspace.id, Memory.context_id.in_(reachable))
            )
    if open_workspaces:
        clauses.append(Memory.workspace_id.in_(open_workspaces))
    if not clauses:
        return false()
    reach = or_(*clauses)
    if credential_is_delegated():
        # A key issued by someone other than its holder reaches no private
        # context, the holder's own memories there included.
        private_ids = select(Context.id).where(Context.is_private.is_(True))
        return and_(reach, or_(Memory.context_id.is_(None), Memory.context_id.not_in(private_ids)))
    return reach


def _reach_denied_reason(member: WorkspaceMember) -> str:
    """The log reason for a context outside the member's reach."""
    if member.allowed_context_ids is None:
        return "member_suspended"
    return "not_in_whitelist"


# Re-exported from auth.workspace_roles for backward compatibility.
# New code should import directly from auth.workspace_roles.
# ORG_ROLE_WEIGHTS keeps the old name (used by external callers).
__all__ = [
    "ContextRole",
    "WorkspaceRole",
    "ORG_ROLE_WEIGHTS",
    "CONTEXT_ROLE_WEIGHTS",
    "CallerId",
    "MemoryAuthorId",
    "PermissionService",
]


class PermissionService:
    """Service for permission checking and access control.

    Implements 2-layer RBAC:
    - Workspace-level: owner/admin/member/viewer
    - Context-level: owner/editor/viewer

    Access hierarchy:
    - Workspace owner/admin: Bypass context checks (full access to all contexts)
    - Workspace viewer: Read-only access to the contexts it reaches
    - Workspace member: In the contexts it reaches, requires explicit context
      membership for context settings

    What a member or viewer reaches is its context access list
    (``auth.workspace_roles.reaches_context``).

    Attributes:
        db: AsyncSession for database access
        workspace_service: WorkspaceService instance
    """

    def __init__(self, db: AsyncSession):
        """Initialize permission service.

        Args:
            db: SQLAlchemy async session
        """
        self.db = db
        self.workspace_service = WorkspaceService(db)
        # Set by ``can_access_memory`` (#3165): its last ``False`` came from
        # the slot gate alone.
        self.last_refusal_was_slot = False

    # ========================================================================
    # Workspace-level Permissions
    # ========================================================================

    async def check_workspace_access(
        self,
        user_id: str,
        workspace_id: UUID,
        required_role: WorkspaceRole | str = WorkspaceRole.MEMBER,
        *,
        require_seat: bool = True,
        slot: SlotPolicy | None = SlotPolicy.BLOCKED,
    ) -> WorkspaceMember:
        """Check if user has required workspace access.

        Issue #276: Also verifies workspace is not deleted (soft-delete check).

        Args:
            user_id: User ID
            workspace_id: Workspace ID
            required_role: Minimum required role (owner/admin/member/viewer)
            require_seat: Also refuse a member without a seat on the plan
                (#1943). Only the usage readouts pass ``False``: a
                seat-suspended member still reads the non-monetary usage
                meters (#2632, #2714).
            slot: The workspace slot gate (#2918), after membership and role
                and before the seat: ``BLOCKED`` refuses a suspended workspace
                (403 ``SLOT-001``), ``OWNER_MANAGEMENT`` lets its owner through.
                ``None`` skips it, for callers that run the gate themselves
                after their own checks or must not refuse (the context
                resolvers, a membership-only check, the internal billing
                service). Every non-default value is pinned by
                ``tests/api/test_slot_suspension_route_table.py``.

        Returns:
            Workspace membership

        Raises:
            WorkspaceSlotSuspendedError: 403 ``SLOT-001`` for a suspended
                workspace (``slot``), once membership and role are established.
            AuthorizationError: 403 if user doesn't have required access or
                workspace is deleted. The fixed ``"Insufficient permissions"``
                message uniformly hides which sub-reason fired (CWE-639
                workspace enumeration defense). ``exc.reason`` (private
                attribute, never serialized to clients) carries one of
                ``"workspace_deleted"`` / ``"not_a_member"`` / ``"role_too_low"``
                for structured-log classification.
        """
        # Normalise at the boundary: accept str for backward compat
        required = (
            required_role
            if isinstance(required_role, WorkspaceRole)
            else WorkspaceRole(required_role)
        )

        # Issue #276: Verify workspace exists and is not deleted
        from sqlalchemy import select

        workspace_result = await self.db.execute(
            select(Workspace).where(
                Workspace.id == workspace_id,
                Workspace.deleted_at.is_(None),
            )
        )
        workspace = workspace_result.scalar_one_or_none()

        if not workspace:
            raise AuthorizationError(
                "Insufficient permissions",
                reason="workspace_deleted",
            )

        # Get membership. #3423: a workspace the request does not reach answers
        # like one the caller does not belong to.
        member = (
            await self.workspace_service.get_member(
                workspace_id,
                user_id,
                raise_if_not_found=False,
            )
            if row_in_scope(workspace)
            else None
        )

        if not member:
            raise AuthorizationError(
                "Insufficient permissions",
                reason="not_a_member",
            )

        # Check role hierarchy
        user_weight = ORG_ROLE_WEIGHTS.get(member.role, 0)
        required_weight = ORG_ROLE_WEIGHTS.get(required, 0)

        if user_weight < required_weight:
            raise AuthorizationError(
                "Insufficient permissions",
                reason="role_too_low",
            )

        # A key issued by someone other than its holder (owner provisioning)
        # never administers the workspace, whatever role its holder has been
        # given since: it cannot mint keys, manage members or settings.
        if required_weight > ORG_ROLE_WEIGHTS.get(WorkspaceRole.MEMBER, 0) and (
            credential_is_delegated()
        ):
            raise AuthorizationError(
                "Insufficient permissions",
                reason="delegated_credential",
            )

        # #2918: a slot-suspended workspace serves nobody — after membership
        # and role (a non-member keeps the uniform refusal), before the seat.
        if slot is not None:
            await ensure_slot_active(self.db, workspace, user_id=user_id, policy=slot)

        # #1943: a member without a seat on the workspace's plan is refused —
        # after membership and role, so a non-member keeps the uniform refusal.
        if require_seat:
            await ensure_member_seated(self.db, workspace, member)

        return member

    async def resolve_resource_by_slug(
        self,
        user_id: str,
        resource_id: str,
        *,
        required_role: WorkspaceRole | str = WorkspaceRole.MEMBER,
    ) -> Context:
        """Resolve a ``resource_id`` slug to the Context the caller can access.

        Issue #326: shared helper for per-resource API endpoints that receive
        a slug in the URL (e.g. ``GET /resources/{resource_id}/indexer-status``)
        and need to check cross-tenant access before reading any resource state.

        Rationale for preserving slugs (Issue #327):
            External consumers (CI pipelines, MCP clients, Resource Tokens)
            address resources by human-readable slugs. Forcing UUID migration
            on every external caller would break existing integrations with no
            user-facing benefit. This shim resolves the incoming slug to an
            authorized ``Context``, keeping external API contracts stable
            while callers that need internal identifiers can obtain them from
            the returned context or related joins as appropriate.

        Contract:
            - Never trusts ``User.current_workspace_id`` — a mutable UI
              preference, unsuitable for authorization (same rationale as
              ``resource_ingest._enforce_workspace_membership``).
            - Enumerates every active Context with this slug. Under the #322
              global partial UNIQUE index on ``contexts.resource_id``, the
              candidate count is at most one for live rows, so the loop is
              O(1) in practice.
            - Delegates final authorization to ``check_workspace_access`` so
              the workspace-deleted / non-member / role-too-low paths surface
              uniformly.
            - Returns **404** on "not found OR not accessible" — never 403,
              except a member without a seat on the plan (``FEAT-001``, #1943).
              A 403 would leak existence across workspace boundaries
              (CWE-639 / OWASP A01). The detail string is intentionally
              indistinguishable from a completely unknown slug.

        Args:
            user_id: Authenticated principal's user ID.
            resource_id: Resource slug (URL path segment).
            required_role: Minimum workspace role to accept. Defaults to
                ``member`` — callers needing stricter access (e.g. writes)
                can pass ``admin``/``owner``.

        Returns:
            The ``Context`` row owning this resource slug that the caller
            has access to.

        Raises:
            NotFoundException: slug does not exist, or exists only in
                workspaces the caller cannot access. The message is the
                uniform ``"Resource not found"`` to keep the surface
                indistinguishable from a completely unknown slug.
        """
        candidates = (
            (
                await self.db.execute(
                    select(Context).where(
                        Context.resource_id == resource_id,
                        Context.deleted_at.is_(None),
                    )
                )
            )
            .scalars()
            .all()
        )

        for ctx in candidates:
            try:
                await self.check_workspace_access(
                    user_id=user_id,
                    workspace_id=ctx.workspace_id,
                    required_role=required_role,
                )
                return ctx
            except (AuthorizationError, NotFoundException):
                # Not this one — keep looking. Under a96's global UNIQUE there
                # will be at most one live candidate, but we loop defensively
                # in case the index is ever dropped for an operational reason.
                continue

        raise NotFoundException("Resource")

    async def resolve_context_for_workspace_read(
        self,
        user_id: str,
        context_id: UUID,
        *,
        capacity: CapacityPolicy,
        required_role: WorkspaceRole | str = WorkspaceRole.VIEWER,
        key_workspace_id: UUID | None = None,
        operation: str | None = None,
        binding_decision_out: list[str] | None = None,
        slot: SlotPolicy = SlotPolicy.BLOCKED,
    ) -> Context:
        """Resolve a ``context_id`` to a Context the caller can read, with uniform 404.

        #1948: ``capacity`` is required. With ``CapacityPolicy.BLOCKED`` the
        resolved context's workspace is checked against the capacity-over lock
        (#1941) *after* every authorization step, so the lock never answers for
        a context the caller could not reach anyway; ``ALLOWED`` skips it (the
        cleanup surface, and MCP handlers whose dispatcher already decided).

        Issue #383: centralizes the "look up a Context + verify workspace
        membership" chokepoint for UUID-addressed context reads. Returns a
        unified 404 on either "context does not exist" or "caller is not a
        workspace member" so cross-workspace existence does not leak
        (CWE-639 / OWASP A01 uniform disclosure — same principle as
        ``resolve_resource_by_slug`` for slug-addressed paths).

        Issue #398: default lowered from ``member`` to ``viewer`` — this is
        a *read* helper and viewers must be able to read shared-context
        graphs/stats. Previously a viewer hitting ``/graph/stats`` for a
        shared context they could otherwise see surfaced as
        ``404 Context not found`` because the membership gate rejected
        viewer before any per-role logic ran.

        Args:
            user_id: Authenticated principal.
            context_id: UUID of the context to resolve.
            required_role: Minimum workspace role to accept. Defaults to
                ``viewer`` — suitable for read endpoints like ``/graph/*``
                and ``/memory/stats``. Writers should pass ``admin`` or
                ``owner``.
            key_workspace_id: Issue #963. The caller's *pure* API-key workspace
                scope — the workspace the API key is itself scoped to, or
                ``None`` when the request is not authenticated with a
                workspace-scoped key. This is NOT the conflated/effective
                workspace: MCP must pass ``api_key_workspace_id`` (the transport
                exposes it via a per-request contextvar), NOT
                ``session.workspace_id`` (which becomes the user's *current*
                workspace for OAuth2/session/global-key auth and would
                over-confine those callers); REST passes
                ``user["api_key_workspace_id"]``. When supplied, confine the
                read to it: a key minted for workspace A must not reach a context
                owned by B even when the user is also a member of B (membership
                is necessary but not sufficient). Pass ``None`` for non-key-scoped
                callers — they carry no key scope (#889) and are governed by
                membership alone. A mismatch raises the same uniform 404 as every
                other deny.
            slot: #2918, the workspace slot gate, run on the context's
                workspace after the reach check and the agent-binding filter
                (so a caller outside the reach list keeps the uniform 404)
                and before the capacity lock, whatever ``capacity`` says.
                ``OWNER_MANAGEMENT`` lets the workspace's owner through (the
                export).

        Returns:
            The ``Context`` row for ``context_id`` if the caller has the
            required workspace role.

        Raises:
            NotFoundException: context does not exist, or the caller is not
                a member of its owning workspace with the required role.
                The uniform 404 hides whether the context exists in another
                workspace (CWE-639 / OWASP A01).
            FeatureNotAvailableError: the caller IS a member of the owning
                workspace but holds no seat on its plan (#1943, FEAT-001
                ``members``) — raised after membership is established, so it
                never answers for a context in someone else's workspace.
        """

        async def _record_deny() -> None:
            # #3165 (D6): the refused request's one access-event row, the same
            # in every branch (the reason stays on the log line), holding the
            # context id the caller named.
            if operation is not None:
                from services.memory_access_event_writer import emit_request_deny

                await emit_request_deny(
                    operation,
                    user_id,
                    access=access_for_workspace_role(required_role),
                    context_id=context_id,
                )

        context_result = await self.db.execute(
            select(Context).where(
                Context.id == context_id,
                Context.deleted_at.is_(None),
            )
        )
        context = context_result.scalar_one_or_none()
        if context is None:
            logger.info(
                "context_read_denied",
                reason="not_found",
                context_id=str(context_id),
                user_id=user_id,
            )
            await _record_deny()
            raise NotFoundException("Context", str(context_id))

        # Issue #963: confine a workspace-scoped caller (API key carrying
        # key_workspace_id) to its own workspace. Checked here — right after the
        # Context is loaded and BEFORE the membership / whitelist lookups —
        # because the outcome is a uniform 404 regardless, so short-circuiting a
        # cross-workspace key avoids an unnecessary workspace-membership query
        # (and the DB-load amplification it invites under cross-workspace
        # probing). Skip when key_workspace_id is None (non-key-scoped auth
        # carries no key scope, #889; governed by membership alone).
        if key_workspace_id is not None and context.workspace_id != key_workspace_id:
            logger.warning(
                "context_read_denied",
                reason="key_workspace_mismatch",
                context_id=str(context_id),
                context_workspace_id=str(context.workspace_id),
                key_workspace_id=str(key_workspace_id),
                user_id=user_id,
            )
            await _record_deny()
            raise NotFoundException("Context", str(context_id))

        # Private context: creator-only. Enforce here so graph / other
        # UUID-addressed read endpoints match ``can_access_memory`` semantics
        # (private → only the creator sees anything) instead of returning an
        # empty 200 that leaks "a private context with this ID exists in
        # this workspace, and you're not its owner".
        # A delegated API key (issued by someone other than its holder) opens
        # no private context (``opens_private_context``).
        if context.is_private and not await opens_private_context(
            self.db, user_id, context.created_by
        ):
            logger.warning(
                "context_read_denied",
                reason="private_non_creator",
                context_id=str(context_id),
                context_workspace_id=str(context.workspace_id),
                user_id=user_id,
            )
            await _record_deny()
            raise NotFoundException("Context", str(context_id))

        try:
            workspace_member = await self.check_workspace_access(
                user_id=user_id,
                workspace_id=context.workspace_id,
                required_role=required_role,
                # #2918: the slot gate runs below, after the reach check.
                slot=None,
            )
        except AuthorizationError as exc:
            reason = exc.reason or "workspace_access_denied"
            logger.warning(
                "context_read_denied",
                reason=reason,
                context_id=str(context_id),
                context_workspace_id=str(context.workspace_id),
                user_id=user_id,
            )
            await _record_deny()
            raise NotFoundException("Context", str(context_id)) from None

        # The member's context access list (``reaches_context``, Migration
        # 042): owner/admin reach every context; a member or viewer reaches
        # what the list names, and with no list a viewer reaches every shared
        # context and a member none.
        if not reaches_context(
            workspace_member.role, workspace_member.allowed_context_ids, context.id
        ):
            logger.warning(
                "context_read_denied",
                reason=_reach_denied_reason(workspace_member),
                context_id=str(context_id),
                context_workspace_id=str(context.workspace_id),
                user_id=user_id,
            )
            await _record_deny()
            raise NotFoundException("Context", str(context_id))

        # Issue #1275 (RFC-0002 P0-2): purely subtractive agent-binding
        # intersection — applied strictly AFTER every existing gate passed, so
        # it can only remove access. No-op for non-agent credentials (scope is
        # None). ``required_role`` semantics: viewer = read helper default;
        # writers pass admin/owner. WorkspaceRole is a StrEnum, so the
        # comparison holds for both str and enum callers.
        access = access_for_workspace_role(required_role)
        decision = await self._apply_agent_binding_filter(
            context_id, access=access, user_id=user_id, operation=operation
        )
        # #1402: surface the evaluated binding decision (``allowed`` /
        # ``would_deny``) to callers that stamp it on their OWN success audit
        # row (agent bootstrap), without changing the return shape for the
        # other read callers. ``None`` when no agent scope applies.
        if binding_decision_out is not None and decision is not None:
            binding_decision_out.append(decision)

        # #2918: the slot gate, after every authorization step and before the
        # capacity lock, whatever the capacity policy.
        await ensure_slot_active(self.db, context.workspace_id, user_id=user_id, policy=slot)

        # #1948: the capacity-over lock, after authorization (never an
        # existence oracle). Only the enum member ALLOWED skips the lock — a
        # stray value, even the string "allowed", fails closed. Membership was established above, so
        # the caller gets the full refusal (counts and cleanup URL).
        if capacity is not CapacityPolicy.ALLOWED:
            await ensure_not_capacity_locked(self.db, context.workspace_id)
            # #1943: a content write into a context without a writable slot.
            if access == ACCESS_WRITE:
                await ensure_context_writable(self.db, context)

        return context

    async def _apply_agent_binding_filter(
        self, context_id: UUID, *, access: Access, user_id: str, operation: str | None = None
    ) -> str | None:
        """Deny with the uniform 404 when the agent binding subtracts access.

        Reads the per-request agent scope (#1275, set at API-key verify for
        agent-bound keys only) and evaluates the binding intersection. Both
        read and write denies surface as ``context_not_found`` — confirming
        the context exists but is write-forbidden would leak the CWE-639
        signal the uniform-404 posture removes. Shadow-mode violations are
        logged and allowed (``would_deny``, the enforcement ramp).

        #1286 (P0-5): ``operation`` threads MAE audit identity into the
        evaluation so denies at THIS chokepoint persist — for the MCP read
        tools this is the pre-gate that raises before any service-layer gate
        runs, so without it enforce-mode read denies leave no audit row on
        the MCP face (the #1291/#1292 parity class). ``None`` (callers
        outside the MAE vocabulary — context CRUD/metadata reads) keeps the
        log-only behavior.

        Returns the evaluated binding decision (``allowed`` or ``would_deny``)
        when an agent scope applies and the request is permitted (or shadow-
        proceeds), or ``None`` when no agent scope applies. A hard deny raises
        ``NotFoundException`` instead of returning. Callers that stamp the
        decision on their own audit row (#1402, agent bootstrap) read it; the
        others ignore it (byte-compat).
        """
        from auth.agent_scope import get_agent_scope

        scope = get_agent_scope()
        if scope is None:
            return None

        from services.agent_binding_service import AgentBindingService

        allowed, decision = await AgentBindingService(self.db).evaluate_context_access(
            scope, context_id, access, operation=operation, user_id=user_id
        )
        if not allowed:
            logger.warning(
                "context_access_denied",
                reason="agent_binding",
                decision=decision,
                access=access,
                context_id=str(context_id),
                agent_id=str(scope.agent_id),
                user_id=user_id,
            )
            raise NotFoundException("Context", str(context_id))
        return decision

    async def check_workspace_owner(
        self,
        user_id: str,
        workspace_id: UUID,
        *,
        slot: SlotPolicy | None = SlotPolicy.BLOCKED,
    ) -> WorkspaceMember:
        """Check if user is workspace owner.

        Args:
            user_id: User ID
            workspace_id: Workspace ID
            slot: The slot gate (#2918), see ``check_workspace_access``.

        Returns:
            Workspace membership

        Raises:
            AuthorizationError: 403 if not owner
        """
        return await self.check_workspace_access(
            user_id, workspace_id, required_role=WorkspaceRole.OWNER, slot=slot
        )

    async def check_workspace_admin(
        self,
        user_id: str,
        workspace_id: UUID,
        *,
        slot: SlotPolicy | None = SlotPolicy.BLOCKED,
    ) -> WorkspaceMember:
        """Check if user is workspace admin or owner.

        Args:
            user_id: User ID
            workspace_id: Workspace ID
            slot: The slot gate (#2918), see ``check_workspace_access``.

        Returns:
            Workspace membership

        Raises:
            AuthorizationError: 403 if not admin/owner
        """
        return await self.check_workspace_access(
            user_id, workspace_id, required_role=WorkspaceRole.ADMIN, slot=slot
        )

    async def is_workspace_member(self, user_id: str, workspace_id: UUID) -> bool:
        """Check if user is a member of workspace (any role).

        Args:
            user_id: User ID
            workspace_id: Workspace ID

        Returns:
            True if member, False otherwise. False also for a workspace the
            request does not reach (``services.workspace_side``).
        """
        member = await self.workspace_service.get_member(
            workspace_id,
            user_id,
            raise_if_not_found=False,
        )
        return member is not None and await id_in_scope(self.db, workspace_id)

    async def is_read_only_member(self, user_id: str, workspace_id: UUID) -> bool:
        """True when the caller's role in ``workspace_id`` is ``viewer``.

        Memory writes need the member role or higher on the workspace that owns
        the target context (``docs/concepts.md``: a viewer has read-only
        access). The check is on the role alone: a caller without a membership
        row is ``False`` here, and the reach checks around it decide that case.
        """
        member = await self.workspace_service.get_member(
            workspace_id,
            user_id,
            raise_if_not_found=False,
        )
        return _below_member(member)

    async def ensure_memory_write_role(self, user_id: str, workspace_id: UUID) -> None:
        """Refuse a memory write by a workspace viewer.

        Call it after the caller's reach to the context is established, so a
        refusal never answers for a context the caller cannot see. It applies
        to a private context the viewer created as well: the workspace role
        makes the account read-only in the whole workspace, the same rule
        ``rollback_session`` applies.

        Raises:
            AuthorizationError: 403 (``AUTH-101``) for a workspace viewer.
        """
        if await self.is_read_only_member(user_id, workspace_id):
            logger.info(
                "memory_write_denied",
                reason=VIEWER_READ_ONLY_REASON,
                workspace_id=str(workspace_id),
                user_id=user_id,
            )
            raise AuthorizationError(reason=VIEWER_READ_ONLY_REASON)

    # ========================================================================
    # Context-level Permissions
    # ========================================================================

    async def check_context_access(
        self,
        user_id: str,
        context_id: UUID,
        required_role: ContextRole | str = ContextRole.VIEWER,
        *,
        capacity: CapacityPolicy,
        operation: str | None = None,
        key_workspace_id: UUID | None = None,
    ) -> tuple[Context, ContextRole]:
        """Check if user has required context access.

        #2918: a context of a slot-suspended workspace is refused (403
        ``SLOT-001``) after the RBAC decision and the agent-binding filter, so
        a caller who cannot reach it keeps the uniform 404, and before the
        capacity lock, whatever ``capacity`` says.

        #1948: ``capacity`` is required — ``BLOCKED`` applies the capacity-over
        lock (#1941) after the RBAC decision and the agent-binding filter;
        ``ALLOWED`` is the cleanup / inspection surface (see ``CapacityPolicy``).

        Access hierarchy:
        1. Workspace owner/admin → Full access (bypass context membership)
        2. Workspace viewer → Read-only access in the contexts it reaches
        3. Workspace member → In the contexts it reaches, an explicit context
           membership decides the role

        What a member or viewer reaches is its context access list
        (``auth.workspace_roles.reaches_context``, Migration 042). A context
        the caller cannot reach — no membership, another account's private
        context, outside the list — is the uniform ``NotFoundException``, as
        in ``resolve_context_for_workspace_read`` (#383). A 403 answers only
        for a context the caller reaches, with too low a role.

        Issue #1275 (RFC-0002 P0-2): after the RBAC decision allows, the
        purely subtractive agent-binding intersection is applied for
        agent-bound credentials (no-op otherwise). A binding deny — read OR
        write — surfaces as the uniform ``context_not_found`` 404 per the
        design contract, not a 403 that would confirm existence.

        Args:
            user_id: User ID
            context_id: Context ID
            required_role: Minimum required role (owner/editor/viewer)
            key_workspace_id: Issue #963 — the caller's pure API-key workspace
                scope, or ``None`` when the request did not use a
                workspace-scoped key. A context of another workspace is the
                uniform ``NotFoundException``, as in
                ``resolve_context_for_workspace_read``.

        Returns:
            Tuple of (Context, effective_role). The effective_role is always a
            ``ContextRole``: workspace owner/admin map to ``ContextRole.OWNER``,
            workspace viewer maps to ``ContextRole.VIEWER``, and an explicit
            ContextMember row keeps its own role. Under a key issued by
            someone other than its holder the role is capped at
            ``ContextRole.EDITOR``.

        Raises:
            NotFoundException: 404 if the context does not exist, the caller
                cannot reach it, or the agent binding subtracts access (#1275).
            AuthorizationError: 403 if the caller reaches the context but its
                role is too low.
                Message is the uniform ``"Insufficient permissions"`` —
                per-deny-path messages were intentionally stripped to remove
                a CWE-639 enumeration vector. Use structured logs / sentry
                breadcrumbs for the deny reason.
        """
        try:
            context, effective_role = await self._check_context_access_rbac(
                user_id, context_id, required_role, key_workspace_id=key_workspace_id
            )
        except (NotFoundException, AuthorizationError):
            # #3165 (D6): every RBAC deny branch (not found, other workspace,
            # private, not a member, outside the access list, role too low,
            # delegated cap) writes the same row: the named context and the
            # access, the reason on the log line only.
            if operation is not None:
                from services.memory_access_event_writer import emit_request_deny

                await emit_request_deny(
                    operation,
                    user_id,
                    access=access_for_context_role(
                        required_role
                        if isinstance(required_role, ContextRole)
                        else ContextRole(required_role)
                    ),
                    context_id=context_id,
                )
            raise

        # ContextRole is a str-comparable enum here only via its value set;
        # normalize the same way the RBAC core does.
        required = (
            required_role if isinstance(required_role, ContextRole) else ContextRole(required_role)
        )
        access = access_for_context_role(required)
        await self._apply_agent_binding_filter(
            context_id, access=access, user_id=user_id, operation=operation
        )

        # #2918: the slot gate, after authorization, before the capacity lock.
        await ensure_slot_active(self.db, context.workspace_id, user_id=user_id)

        # #1948: the capacity-over lock, after authorization (never an oracle);
        # only the enum member ALLOWED skips it (a stray value fails closed). ``user_id`` keeps the outsider
        # redaction for the private-context creator shortcut, which since #1957
        # reads membership too and reaches here without a row only in the
        # logged, unexpected case.
        if capacity is not CapacityPolicy.ALLOWED:
            await ensure_not_capacity_locked(self.db, context.workspace_id, user_id=user_id)
            # #1943: a content write into a context without a writable slot.
            if access == ACCESS_WRITE:
                await ensure_context_writable(self.db, context)

        return context, effective_role

    async def check_context_rbac(
        self,
        user_id: str,
        context_id: UUID,
        required_role: ContextRole | str = ContextRole.VIEWER,
    ) -> tuple[Context, ContextRole]:
        """The role decision of ``check_context_access`` alone (#2930).

        The membership, seat, context access list, privacy and context-role
        rules exactly as ``check_context_access`` decides them, without the
        agent-binding filter, the slot gate or the capacity lock: for a caller
        that decides about another credential (a share key's creator) or only
        revokes one, not for a content read or write.

        Raises:
            NotFoundException: 404 when the context does not exist or the
                caller cannot reach it.
            AuthorizationError: 403 when the caller reaches it with too low a role.
            FeatureNotAvailableError: 403 ``FEAT-001`` for a member without a
                plan seat (``ensure_member_seated``).
        """
        return await self._check_context_access_rbac(user_id, context_id, required_role)

    async def _seated_member(self, workspace_id: UUID, user_id: str) -> WorkspaceMember | None:
        """The caller's membership row once their plan seat is confirmed.

        One place for the "membership → ``ensure_member_seated``" pair the
        seat gates share (#1943, #1957): ``None`` when there is no membership
        row (the caller decides what that means), otherwise the row after the
        seat check, which raises ``FeatureNotAvailableError`` for a member
        without a seat.
        """
        member = await self.workspace_service.get_member(
            workspace_id, user_id, raise_if_not_found=False
        )
        if member is not None:
            await ensure_member_seated(self.db, workspace_id, member)
        return member

    async def _check_context_access_rbac(
        self,
        user_id: str,
        context_id: UUID,
        required_role: ContextRole | str = ContextRole.VIEWER,
        *,
        key_workspace_id: UUID | None = None,
    ) -> tuple[Context, ContextRole]:
        """The RBAC decision core of ``check_context_access``, with the cap of
        a key issued by someone other than its holder.

        Such a key acts as a member at most in every context it reaches: the
        role its holder has there (workspace owner/admin, an owner context
        membership) is capped at ``EDITOR`` on every path, and a lower role
        (viewer) stays as it is. A requirement above the capped role is a 403
        with ``reason="delegated_credential"``. Reach is the holder's
        (private contexts are closed to such a key in the core below).
        """
        context, role = await self._context_role_uncapped(
            user_id, context_id, required_role, key_workspace_id=key_workspace_id
        )
        if not credential_is_delegated():
            return context, role
        if CONTEXT_ROLE_WEIGHTS.get(role, 0) > CONTEXT_ROLE_WEIGHTS[ContextRole.EDITOR]:
            role = ContextRole.EDITOR
        required = (
            required_role if isinstance(required_role, ContextRole) else ContextRole(required_role)
        )
        if CONTEXT_ROLE_WEIGHTS.get(role, 0) < CONTEXT_ROLE_WEIGHTS.get(required, 0):
            logger.warning(
                "context_access_denied",
                reason="delegated_credential",
                context_id=str(context_id),
                user_id=user_id,
            )
            raise AuthorizationError("Insufficient permissions", reason="delegated_credential")
        return context, role

    async def _context_role_uncapped(
        self,
        user_id: str,
        context_id: UUID,
        required_role: ContextRole | str = ContextRole.VIEWER,
        *,
        key_workspace_id: UUID | None = None,
    ) -> tuple[Context, ContextRole]:
        """The role decision of ``_check_context_access_rbac`` before the cap
        of a delegated key (call that, not this).

        ``check_context_access`` wraps it with the agent-binding intersection
        (#1275) and adds nothing else, so a caller without ``agent_id`` gets
        exactly this decision.

        #1784: a private context is also open to an account linked to its
        creator — as that account: its own workspace membership, context
        access list and role decide what it may do there.
        """
        from sqlalchemy import select

        # Get context
        stmt = select(Context).where(
            Context.id == context_id,
            Context.deleted_at.is_(None),
        )
        result = await self.db.execute(stmt)
        context = result.scalar_one_or_none()

        if not context:
            raise NotFoundException("Context")

        # Issue #963: a workspace-scoped key reaches its own workspace only.
        # Before every membership read, with the not-found answer above.
        if key_workspace_id is not None and context.workspace_id != key_workspace_id:
            logger.warning(
                "context_access_denied",
                reason="key_workspace_mismatch",
                context_id=str(context_id),
                context_workspace_id=str(context.workspace_id),
                key_workspace_id=str(key_workspace_id),
                user_id=user_id,
            )
            raise NotFoundException("Context")

        # Issue #165: Private context check (creator-only access)
        # Normalise at the boundary: accept str for backward compat
        required = (
            required_role if isinstance(required_role, ContextRole) else ContextRole(required_role)
        )

        def _not_found(reason: str) -> NotFoundException:
            # #383: a context the caller cannot reach is the same not-found as
            # one that does not exist; the reason goes to the log only.
            logger.warning(
                "context_access_denied",
                reason=reason,
                context_id=str(context_id),
                context_workspace_id=str(context.workspace_id),
                user_id=user_id,
            )
            return NotFoundException("Context")

        # #3423: before the creator branch, which falls back to the owner of
        # the workspace when there is no membership row.
        if not await id_in_scope(self.db, context.workspace_id):
            raise _not_found("not_a_member")

        linked_owner = False
        if context.is_private:
            # A key issued by someone other than its holder opens no private
            # context, its holder's included (``opens_private_context``).
            if credential_is_delegated():
                raise _not_found("private_delegated_credential")
            if context.created_by == user_id:
                # The creator of a private context owns it — once they are a
                # seated member (#1957) whose context access list reaches it
                # (``reaches_context``: creating a context does not widen the
                # list). Membership and the seat are read only after the
                # caller is known to be the creator, so a non-creator still
                # learns nothing here (#394 ordering). A creator with no
                # membership row is not expected for a live context (removing
                # a member deletes their private contexts and hands the shared
                # ones to the owner, #275; a deleted one keeps its creator); it
                # is logged and refused like any non-member, as
                # ``ContextService.get_context`` and the MCP resolver do.
                creator_member = await self._seated_member(context.workspace_id, user_id)
                if creator_member is None:
                    # The workspace's owner_user_id holder always has a seat
                    # (plan_seats.member_seat_suspended makes the same
                    # exception), even through a missing OWNER row (#1108).
                    workspace = await self.db.get(Workspace, context.workspace_id)
                    if workspace is None or workspace.owner_user_id != user_id:
                        logger.warning(
                            "private_context_creator_without_membership",
                            context_id=str(context_id),
                            workspace_id=str(context.workspace_id),
                            user_id=user_id,
                        )
                        raise _not_found("private_creator_without_membership")
                else:
                    if not reaches_context(
                        creator_member.role, creator_member.allowed_context_ids, context.id
                    ):
                        raise _not_found(_reach_denied_reason(creator_member))
                    if _below_member(creator_member):
                        # A workspace viewer is read-only in the whole
                        # workspace, a private context it created included: it
                        # reads there and writes nowhere (the rule
                        # rollback_session applies).
                        if required != ContextRole.VIEWER:
                            raise AuthorizationError("Insufficient permissions")
                        return context, ContextRole.VIEWER
                return context, ContextRole.OWNER
            # #1784: an account linked to the creator is the same person. The
            # link widens ownership only: the caller still passes the
            # membership, context access and role rules below as itself.
            if not await opens_private_context(self.db, user_id, context.created_by):
                raise _not_found("private_non_creator")
            linked_owner = True

        # Shared context, or a linked account's private one: workspace membership,
        # then the seat (#1943) — right after the membership row, before the
        # owner/admin bypass (the owner always has a seat; no query for them).
        workspace_member = await self._seated_member(context.workspace_id, user_id)
        if not workspace_member:
            raise _not_found("not_a_member")

        # Workspace owner/admin → every context (the list is ignored).
        if workspace_member.role in (WorkspaceRole.OWNER, WorkspaceRole.ADMIN):
            # Treat as context owner (a delegated key: editor, by the caller's cap)
            return context, ContextRole.OWNER

        # Member / viewer: the context access list decides whether the context
        # is reachable at all (Migration 042); the roles below decide what the
        # caller may do in a context it reaches.
        if not reaches_context(
            workspace_member.role, workspace_member.allowed_context_ids, context.id
        ):
            raise _not_found(_reach_denied_reason(workspace_member))

        # Workspace viewer → read-only access (no context membership needed)
        if workspace_member.role == WorkspaceRole.VIEWER:
            # Check if viewer role meets requirement
            if required != ContextRole.VIEWER:
                raise AuthorizationError("Insufficient permissions")
            return context, ContextRole.VIEWER

        if linked_owner:
            # A member whose list names the linked creator's private context
            # owns it like the creator.
            return context, ContextRole.OWNER

        # Workspace member → requires explicit context membership
        stmt = select(ContextMember).where(
            ContextMember.context_id == context_id,
            ContextMember.user_id == user_id,
        )
        result = await self.db.execute(stmt)
        context_member = result.scalar_one_or_none()

        if not context_member:
            raise AuthorizationError("Insufficient permissions")

        # Check context role hierarchy
        user_weight = CONTEXT_ROLE_WEIGHTS.get(context_member.role, 0)
        required_weight = CONTEXT_ROLE_WEIGHTS.get(required, 0)

        if user_weight < required_weight:
            raise AuthorizationError("Insufficient permissions")

        return context, ContextRole(context_member.role)

    async def check_context_write(
        self,
        user_id: str,
        context_id: UUID,
        *,
        capacity: CapacityPolicy,
        key_workspace_id: UUID | None = None,
    ) -> Context:
        """Check if user can write to context (editor or owner).

        Args:
            user_id: User ID
            context_id: Context ID
            capacity: #1948 — see ``CapacityPolicy``.
            key_workspace_id: #963 pure key scope — see ``check_context_access``.

        Returns:
            Context

        Raises:
            NotFoundException: 404 if the context does not exist.
            AuthorizationError: 403 if no write access.
        """
        context, _ = await self.check_context_access(
            user_id,
            context_id,
            required_role=ContextRole.EDITOR,
            capacity=capacity,
            key_workspace_id=key_workspace_id,
        )
        return context

    async def check_context_owner(
        self,
        user_id: str,
        context_id: UUID,
        *,
        capacity: CapacityPolicy,
        key_workspace_id: UUID | None = None,
    ) -> Context:
        """Check if user is context owner.

        Args:
            user_id: User ID
            context_id: Context ID
            capacity: #1948 — see ``CapacityPolicy``.
            key_workspace_id: #963 pure key scope — see ``check_context_access``.

        Returns:
            Context

        Raises:
            NotFoundException: 404 if the context does not exist.
            AuthorizationError: 403 if not context owner.
        """
        context, _ = await self.check_context_access(
            user_id,
            context_id,
            required_role=ContextRole.OWNER,
            capacity=capacity,
            key_workspace_id=key_workspace_id,
        )
        return context

    # ========================================================================
    # Utility Methods
    # ========================================================================

    async def count_context_owners(self, context_id: UUID) -> int:
        """Count explicit ContextMember rows with role='owner' for a context.

        Used by update_context_member_role to prevent demoting the last
        remaining explicit owner. remove_context_member rejects owner removal
        unconditionally via a separate role-check, so this helper is
        demotion-only today — re-wire into the remove flow if we ever relax
        that to "remove allowed when >1 owners exist".

        Workspace-level owner/admin bypass (handled inside
        ``check_context_access``) is not counted here — this reflects the
        real governance anchor stored in the ContextMember table.

        Args:
            context_id: Context ID

        Returns:
            Number of ContextMember rows with role='owner'
        """
        from sqlalchemy import func

        stmt = (
            select(func.count())
            .select_from(ContextMember)
            .where(
                ContextMember.context_id == context_id,
                ContextMember.role == ContextRole.OWNER,
            )
        )
        result = await self.db.execute(stmt)
        return int(result.scalar_one() or 0)

    async def get_accessible_contexts(
        self,
        user_id: str,
        workspace_id: UUID,
    ) -> list[Context]:
        """Get all contexts user can access in workspace.

        Issue #234: Respects allowed_context_ids whitelist for member/viewer.
        Issue #398: viewer must reach the viewer branch below — gating at
        ``required_role="member"`` made that branch unreachable and silently
        hid every shared context from viewers (UX-visible: contexts list
        was empty for viewer even when shared contexts existed).

        Issue #1275 (RFC-0002 P0-2): for ``enforce``-mode agent credentials
        the enumeration surface is intersected with the agent's binding read
        set — a membership-driven listing must not disclose contexts the
        binding subtracts. ``shadow``-mode agents keep the full membership
        view (the enforcement ramp changes nothing observable).

        Args:
            user_id: User ID
            workspace_id: Workspace ID

        Returns:
            List of accessible contexts
        """
        contexts = await self._get_accessible_contexts_rbac(user_id, workspace_id)

        from auth.agent_scope import get_agent_scope
        from models.agent import AGENT_ENFORCEMENT_SHADOW

        scope = get_agent_scope()
        if scope is None or not contexts:
            return contexts
        # shadow is the only mode that keeps the full membership view (the
        # enforcement ramp — would_deny is logged, not applied). enforce AND
        # any unexpected mode fall through to the intersection so an
        # unrecognized enforcement_mode fails CLOSED, matching
        # evaluate_context_access which denies on a non-shadow mode
        # (code-review: the two paths must not disagree).
        if scope.enforcement_mode == AGENT_ENFORCEMENT_SHADOW:
            return contexts

        from services.agent_binding_service import AgentBindingService

        readable = await AgentBindingService(self.db).readable_context_ids(scope.agent_id)
        return [c for c in contexts if c.id in readable]

    async def _get_accessible_contexts_rbac(
        self,
        user_id: str,
        workspace_id: UUID,
    ) -> list[Context]:
        """The pre-#1275 membership-driven listing (see get_accessible_contexts)."""
        from sqlalchemy import select

        # Check workspace membership (viewer is the floor — the reach filter
        # below decides what each role can actually see).
        workspace_member = await self.check_workspace_access(
            user_id, workspace_id, required_role=WorkspaceRole.VIEWER
        )

        # Private contexts are creator-only across every workspace role
        # (matches check_context_access — even an owner/admin gets not-found
        # when trying to open another user's private context). Filter the
        # listing to non-private contexts plus the caller's own private ones
        # so the list shape matches the per-context access check.
        # #1784: the caller's own includes those of an account linked to it.
        # A delegated API key lists no private context
        # (``private_context_visible``).
        privacy_filter = private_context_visible(user_id)

        # The context access list (``reach_filter``, Migration 042):
        # owner/admin see every context, a viewer with no list every shared
        # one, otherwise exactly the listed ones ([] or a member with no list:
        # none). Privacy still applies on top.
        reach = reach_filter(workspace_member)
        conditions = [
            Context.workspace_id == workspace_id,
            Context.deleted_at.is_(None),
            privacy_filter,
        ]
        if reach is not None:
            conditions.append(reach)
        stmt = select(Context).where(*conditions).order_by(Context.created_at.desc())
        result = await self.db.execute(stmt)
        return list(result.scalars().all())

    async def can_manage_context(self, user_id: str, context_id: UUID) -> bool:
        """Check if user can manage context (owner-level access).

        Args:
            user_id: User ID
            context_id: Context ID

        Returns:
            True if can manage, False otherwise
        """
        try:
            # A capability probe, not a content access: never gated (#1948).
            await self.check_context_owner(user_id, context_id, capacity=CapacityPolicy.ALLOWED)
            return True
        except (AuthorizationError, NotFoundException):
            return False

    async def can_write_context(self, user_id: str, context_id: UUID) -> bool:
        """Check if user can write to context.

        Args:
            user_id: User ID
            context_id: Context ID

        Returns:
            True if can write, False otherwise
        """
        try:
            # A capability probe, not a content access: never gated (#1948).
            await self.check_context_write(user_id, context_id, capacity=CapacityPolicy.ALLOWED)
            return True
        except (AuthorizationError, NotFoundException):
            return False

    # ========================================================================
    # Memory Access Control (Issue #XXX: Team Collaboration)
    # ========================================================================

    async def can_access_memory(
        self,
        *,
        user_id: CallerId,
        memory_user_id: MemoryAuthorId,
        workspace_id: UUID,
        context_id: UUID,
        access: Access = ACCESS_READ,
        operation: str | None = None,
        memory_id: UUID | None = None,
        memory_type: str | None = None,
        memory_source_type: str | None = None,
        key_workspace_id: UUID | None = None,
    ) -> bool:
        """Whether the caller may access a memory (``_can_access_memory_rbac``),
        and its workspace is not slot-suspended (#2918).

        The slot gate answers ``False`` instead of raising: batch callers
        (session rollback, cross-context reads, related-memory candidates)
        loop over these answers, and one suspended workspace must not abort
        the others. It runs only once every other check said yes, so it never
        answers for a memory the caller could not reach. The answer is
        remembered per workspace for this ``PermissionService`` (one request
        or one pass of a batch), so a loop over memories of one workspace
        costs one lookup.

        ``last_refusal_was_slot`` is ``True`` after a call that answered
        ``False`` only because of the slot gate, ``False`` after any other
        call: the operation sites read it so a slot refusal writes no deny
        access event (#3165: seat and slot refusals are not recorded).
        """
        self.last_refusal_was_slot = False
        allowed = await self._can_access_memory_rbac(
            user_id=user_id,
            memory_user_id=memory_user_id,
            workspace_id=workspace_id,
            context_id=context_id,
            access=access,
            operation=operation,
            memory_id=memory_id,
            memory_type=memory_type,
            memory_source_type=memory_source_type,
            key_workspace_id=key_workspace_id,
        )
        if allowed and await self._slot_suspended_once(workspace_id):
            logger.info(
                "memory_access_denied",
                reason="workspace_slot_suspended",
                memory_id=str(memory_id) if memory_id is not None else None,
                memory_workspace_id=str(workspace_id),
                user_id=str(user_id),
            )
            self.last_refusal_was_slot = True
            return False
        return allowed

    async def _slot_suspended_once(self, workspace_id: UUID) -> bool:
        """``slot_suspended`` for ``workspace_id``, read once per instance
        while the mode is ``enforce`` (otherwise ``False``, nothing kept)."""
        if not workspace_slots_enforced():
            return False
        memo: dict[UUID, bool] = self.__dict__.setdefault("_slot_suspended_memo", {})
        if workspace_id not in memo:
            memo[workspace_id] = await slot_suspended(self.db, workspace_id)
        return memo[workspace_id]

    async def _can_access_memory_rbac(
        self,
        *,
        user_id: CallerId,
        memory_user_id: MemoryAuthorId,
        workspace_id: UUID,
        context_id: UUID,
        access: Access = ACCESS_READ,
        operation: str | None = None,
        memory_id: UUID | None = None,
        memory_type: str | None = None,
        memory_source_type: str | None = None,
        key_workspace_id: UUID | None = None,
    ) -> bool:
        """Check if user can access a memory based on workspace membership and context privacy.

        Access rules:
        1. Private context (is_private=true): Only creator can access
        2. Shared context (is_private=false): Workspace members can access
        Either way the memory's context must be one the caller reaches: its
        context access list (``reaches_context``) applies to the memory's
        author as well.
        3. ``access="write"``: the caller's role on the memory's workspace must
           be member or higher — a workspace viewer is refused, on its own
           memories and in a private context it created too.

        Issue #1275 (RFC-0002 P0-2): this is the memory-id-addressed access
        chokepoint (reference / update / forget-by-id / explore authorize the
        memory's *own* stored ``context_id`` here). After the base RBAC
        decision allows, the purely subtractive agent-binding intersection is
        applied for agent-bound credentials, so a binding-denied context is
        unreachable even by memory_id. Callers on a WRITE path (update /
        forget) MUST pass ``access="write"`` so a ``can_read``-only binding
        cannot be used to mutate. No-op for non-agent credentials.

        Issue #1299: the **read-lane** callers (reference, forget-by-id,
        explore seed) additionally thread the fetched row's own ``memory_type``
        / ``memory_source_type`` so the binding's per-memory type/source
        filter applies. #1301 extended the same threading to the id-addressed
        **update** paths (PATCH / in-place update): a no-op update on a
        read-denied row would otherwise read back the L3 content the read
        lanes hide, so those ops are uniformly 404 on denied rows too. The
        one deliberate exception is the upsert's internal replacement
        forget (``_skip_binding_row_filter``), which passes ``None`` — see
        MemoryService.forget. Whether a mutation may run at all stays
        governed by ``write_policy``.

        #1286 item 2 (P0-5): ``operation`` / ``memory_id`` are the
        audit-identity passthrough. The binding-shaped deny is persisted
        inside the binding evaluation; the rbac-shaped branches below stamp
        ``policy_decision='rbac_denied'`` themselves — this is the one
        chokepoint where the two deny causes collapse into a single bool, so
        the emission is what keeps them distinguishable in audit. No-op for
        non-agent traffic and for un-threaded callers.

        Args:
            user_id: Requesting user ID
            memory_user_id: Memory creator's user ID
            workspace_id: Workspace ID
            context_id: Context ID
            access: ``"read"`` (default) or ``"write"`` — the binding gate.
            operation: MAE operation vocabulary value for deny capture, or
                ``None`` (no emission) for callers outside that vocabulary.
            memory_id: The requested memory id — rides ``event_metadata`` as
                an unverified claim on deny rows.
            memory_type: The fetched row's own ``type`` (#1299) — read-lane
                AND id-addressed update callers (#1301) thread it so the
                binding's per-memory type filter applies; only internal
                maintenance callers leave it ``None``.
            memory_source_type: The fetched row's own ``source_type`` (#1299),
                same threading rule.
            key_workspace_id: #963 pure API-key workspace scope (REST
                ``user["api_key_workspace_id"]``, MCP
                ``get_mcp_key_workspace_scope()``), or ``None`` for a caller
                that is not using a workspace-scoped key. A memory of another
                workspace is refused (``False``) before any other check, the
                same answer ``check_context_access`` gives for its context
                (an agent credential's deny is audited as ``rbac_denied``).

        Returns:
            True if user can access, False otherwise
        """

        async def _binding_ok() -> bool:
            # The subtractive agent-binding gate applies to EVERY caller,
            # including the memory owner (an agent bound-denied to a context
            # must not reach its own memories there via memory_id).
            from services.agent_binding_service import agent_binding_permits

            return await agent_binding_permits(
                self.db,
                context_id,
                access,
                operation=operation,
                user_id=str(user_id),
                requested_memory_id=memory_id,
                memory_type=memory_type,
                memory_source_type=memory_source_type,
            )

        async def _emit_rbac_denied() -> None:
            # #1286 item 2 (P0-5): persist the rbac-shaped deny for agent
            # traffic, attributed to the CREDENTIAL scope (never the memory's
            # workspace).
            # #3165 (D6): a memory deny holds the requested memory id and the
            # access only — never the memory's context, which comes from the
            # database and would tell a caller where a memory it cannot read
            # lives. A group-level gate (no memory id) keeps the context the
            # caller named. People are not written here: this gate also
            # filters candidates of successful reads (related memories), so a
            # person's deny row is written at the operation's own raise site.
            if operation is None:
                return
            from auth.agent_scope import get_agent_scope

            if get_agent_scope() is None:
                return
            from services.memory_access_event_writer import emit_request_deny

            await emit_request_deny(
                operation,
                str(user_id),
                access=access,
                memory_id=memory_id,
                context_id=context_id if memory_id is None else None,
            )

        def _read_only(member: WorkspaceMember | None) -> bool:
            # A write needs the member role or higher on the memory's
            # workspace: a viewer reads and cannot create, change or delete,
            # its own memories and private contexts included (see
            # ``ensure_memory_write_role``).
            return access == ACCESS_WRITE and _below_member(member)

        # #963: a workspace-scoped key reaches its own workspace only — first,
        # before any membership or binding lookup, and audited like an RBAC
        # deny for agent traffic.
        if key_workspace_id is not None and workspace_id != key_workspace_id:
            logger.warning(
                "memory_access_denied",
                reason="key_workspace_mismatch",
                memory_id=str(memory_id) if memory_id is not None else None,
                memory_workspace_id=str(workspace_id),
                key_workspace_id=str(key_workspace_id),
                user_id=str(user_id),
            )
            await _emit_rbac_denied()
            return False

        # #3423: a workspace the request does not reach, before the author
        # branch, which falls back to the owner of the workspace.
        if not await id_in_scope(self.db, workspace_id):
            logger.info(
                "memory_access_denied",
                reason="not_a_member",
                memory_id=str(memory_id) if memory_id is not None else None,
                context_id=str(context_id),
                user_id=str(user_id),
            )
            await _emit_rbac_denied()
            return False

        def _reaches(member: WorkspaceMember | None) -> bool:
            # The memory's own context must be one the caller reaches as a
            # seated member: its context access list (``reaches_context``)
            # decides, for the author of the memory too — writing a memory
            # does not widen what the account reaches.
            if member is not None and reaches_context(
                member.role, member.allowed_context_ids, context_id
            ):
                return True
            logger.info(
                "memory_access_denied",
                reason=("not_a_member" if member is None else _reach_denied_reason(member)),
                memory_id=str(memory_id) if memory_id is not None else None,
                context_id=str(context_id),
                user_id=str(user_id),
            )
            return False

        from services.context_service import ContextService

        # A key issued by someone other than its holder reaches no memory of
        # a private context, the holder's own included (one extra read, only
        # for such a key).
        if credential_is_delegated() and not await ContextService(self.db).is_context_shared(
            context_id
        ):
            logger.info(
                "memory_access_denied",
                reason="private_delegated_credential",
                memory_id=str(memory_id) if memory_id is not None else None,
                context_id=str(context_id),
                user_id=str(user_id),
            )
            await _emit_rbac_denied()
            return False

        # The author of a memory reaches it wherever its context is reachable
        # (no context membership needed); the binding still subtracts.
        if user_id == memory_user_id:
            # #1943: a member without a seat on the plan is refused here too —
            # the REST memory-id routes (reference / patch / explore) authorize
            # through this method alone.
            member = await self._seated_member(workspace_id, user_id)
            if member is None:
                # The workspace's owner_user_id holder reaches its workspace
                # even through a missing OWNER row (#1108), as in the RBAC
                # core's private-context creator branch.
                workspace = await self.db.get(Workspace, workspace_id)
                if workspace is not None and workspace.owner_user_id == user_id:
                    return await _binding_ok()
            if not _reaches(member) or _read_only(member):
                await _emit_rbac_denied()
                return False
            return await _binding_ok()

        # Check if context is shared
        is_shared = await ContextService(self.db).is_context_shared(context_id)

        if not is_shared:
            # Private context: only its creator, and — #1784 — a memory written
            # there by an account linked to the caller is the caller's own.
            # Both must hold: the context is the caller's (directly or by a
            # link, with the caller's own workspace membership) and so is the
            # memory's author.
            if await is_same_owner(self.db, user_id, memory_user_id):
                # A write needs what a write into the context needs: a
                # workspace viewer reads a linked account's memories and
                # cannot change or delete them.
                needed = ContextRole.EDITOR if access == ACCESS_WRITE else ContextRole.VIEWER
                try:
                    # EDITOR refuses a workspace viewer, the private context's
                    # creator included.
                    await self._check_context_access_rbac(user_id, context_id, needed)
                except (AuthorizationError, NotFoundException):
                    await _emit_rbac_denied()
                    return False
                return await _binding_ok()
            await _emit_rbac_denied()
            return False

        # Shared context: workspace membership and the seat (#1943), the
        # context access list, the member role for a write, then the binding.
        member = await self._seated_member(workspace_id, user_id)
        if not _reaches(member) or _read_only(member):
            await _emit_rbac_denied()
            return False
        return await _binding_ok()


CONTENT_CHUNKS_OWNER_ONLY_MESSAGE = (
    "Only the context owner or a workspace owner/admin can change content_chunks_enabled"
)

CONTENT_CHUNKS_UNSUPPORTED_MESSAGE = (
    "content_chunks_enabled cannot be turned on with the LanceDB vector store "
    "(KAGURA_VECTOR_BACKEND=lance): it keeps one vector per memory and has no "
    "content chunk vectors. Content chunks need the Qdrant backend."
)


async def check_content_chunks_change(
    perm_service: PermissionService, user_id: str, context_id: UUID
) -> None:
    """Require the context owner to change ``content_chunks_enabled`` (#2015).

    Turning the flag on is the first time memory content, not only summaries,
    goes to the embedding and rerank providers, so a change of the stored value
    (either way) takes ``check_context_owner``: a context owner, the creator of
    a private context, or a workspace owner/admin. The caller has already
    passed the context write check, so the refusal names the setting.

    Raises:
        AuthorizationError: 403 (``AUTH-101``) for anyone below context owner.
    """
    try:
        # The write check before this one carries the capacity decision.
        await perm_service.check_context_owner(user_id, context_id, capacity=CapacityPolicy.ALLOWED)
    except AuthorizationError as exc:
        raise AuthorizationError(
            CONTENT_CHUNKS_OWNER_ONLY_MESSAGE, reason="content_chunks_owner_only"
        ) from exc


async def gate_content_chunks_change(
    perm_service: PermissionService,
    user_id: str,
    context_id: UUID,
    update: ContextSearchConfigUpdate,
    *,
    current_enabled: bool,
) -> ContextSearchConfigUpdate:
    """Apply the #2015 owner rule to a search-config update.

    The rule: a request whose ``content_chunks_enabled`` differs from the
    stored value needs the context owner (``check_content_chunks_change``).
    One that omits it, or sends the stored value, is not a change: any editor
    may send it, and the field is dropped from the update so the write never
    touches the flag (a concurrent owner change is not overwritten by it).

    It also holds a backend limit (#2072): the LanceDB store keeps no content
    chunk points, so turning the flag on there is refused instead of being
    reported on and doing nothing. And, where the deployment gates content
    chunks by plan (#2103, ``CONTENT_CHUNKS_REQUIRE_PLAN``), the plan's
    feature and its cap on contexts with chunks on. Turning it off stays
    allowed. Order when turning on: store (422), plan (403 ``FEAT-001``),
    owner (403 ``AUTH-101``), cap (429 ``QUOTA-001``). The cap check takes
    the workspace's advisory lock, held until the caller's transaction ends:
    the update must commit on the same session with nothing committing in
    between (``ContextSearchConfigRepository.update`` is that commit).

    Returns:
        The update to apply (``update`` itself, or a copy without the flag).

    Raises:
        AuthorizationError: 403 when the flag changes and the caller is not
            the context owner or a workspace owner/admin.
        ValidationError: 422 (``VAL-001``) when the change turns the flag on
            and the vector store has no content chunk points.
        FeatureNotAvailableError: 403 (``FEAT-001``) when the change turns the
            flag on and the plan lacks ``content_chunks`` (gated only).
        QuotaExceededError: 429 (``QUOTA-001``) when the change turns the flag
            on and the workspace is at ``max_content_chunk_contexts`` (gated
            only).
    """
    if "content_chunks_enabled" not in update.model_fields_set:
        return update
    if update.content_chunks_enabled == current_enabled:
        return ContextSearchConfigUpdate(
            **update.model_dump(exclude_unset=True, exclude={"content_chunks_enabled"})
        )
    from services.content_chunk_policy import (
        ensure_content_chunk_capacity,
        ensure_content_chunks_plan,
    )

    turning_on = update.content_chunks_enabled is True
    # Before the owner check: the answers do not depend on the caller, so an
    # editor is not sent to an owner whose request would be refused too.
    if turning_on:
        if not chunk_points_supported():
            raise ValidationError(
                CONTENT_CHUNKS_UNSUPPORTED_MESSAGE, field="content_chunks_enabled"
            )
        await ensure_content_chunks_plan(perm_service.db, context_id)
    await check_content_chunks_change(perm_service, user_id, context_id)
    # After it: an editor's 403 never takes the cap's lock.
    if turning_on:
        await ensure_content_chunk_capacity(perm_service.db, context_id)
    return update


USER_FACTS_LANE_OWNER_ONLY_MESSAGE = (
    "Only the context owner or a workspace owner/admin can change user_facts_lane "
    "while the deployment's user-fact mark is on"
)


def user_facts_lane_owner_only() -> bool:
    """Whether changing ``user_facts_lane`` takes the context owner (#3068).

    True while the deployment's user-fact mark runs (``USER_FACT_MARK_MODE=llm``
    on the Qdrant store, ``user_fact_mark.mark_enabled``): the lane switch is
    then what sends the context's memory text to the judge model. With the mark
    off the switch keeps the role of the other search settings (#3014).
    """
    from services.user_fact_mark import mark_enabled

    return mark_enabled()


async def check_user_facts_lane_change(
    perm_service: PermissionService, user_id: str, context_id: UUID
) -> None:
    """Require the context owner to change ``user_facts_lane`` while the mark is on.

    The twin of :func:`check_content_chunks_change` (#2015): with the user-fact
    mark on, turning the lane on sends the text of the context's memories
    (every member's) to the deployment's judge model, so a change of the
    stored value (either way) takes ``check_context_owner``. With the mark off
    it asks nothing.

    Raises:
        AuthorizationError: 403 (``AUTH-101``) for anyone below context owner
            while the mark is on.
    """
    if not user_facts_lane_owner_only():
        return
    try:
        # The write check before this one carries the capacity decision.
        await perm_service.check_context_owner(user_id, context_id, capacity=CapacityPolicy.ALLOWED)
    except AuthorizationError as exc:
        raise AuthorizationError(
            USER_FACTS_LANE_OWNER_ONLY_MESSAGE, reason="user_facts_lane_owner_only"
        ) from exc


async def gate_user_facts_lane_change(
    perm_service: PermissionService,
    user_id: str,
    context_id: UUID,
    update: ContextSearchConfigUpdate,
    *,
    current_enabled: bool,
) -> ContextSearchConfigUpdate:
    """Apply the #3068 owner rule for ``user_facts_lane`` to a search-config update.

    With the mark off the update is returned as it is (the #3014 behaviour:
    any owner or editor may send the switch). With the mark on, a request whose
    ``user_facts_lane`` differs from the stored value needs the context owner
    (:func:`check_user_facts_lane_change`); one that omits it, or sends the
    stored value, is not a change and the field is dropped from the update, so
    the write never touches the switch (a concurrent owner change is not
    overwritten by it). No plan gate and no cap.

    Returns:
        The update to apply (``update`` itself, or a copy without the switch).

    Raises:
        AuthorizationError: 403 (``AUTH-101``) when the mark is on, the switch
            changes and the caller is not the context owner or a workspace
            owner/admin.
    """
    if "user_facts_lane" not in update.model_fields_set or not user_facts_lane_owner_only():
        return update
    if update.user_facts_lane == current_enabled:
        return ContextSearchConfigUpdate(
            **update.model_dump(exclude_unset=True, exclude={"user_facts_lane"})
        )
    await check_user_facts_lane_change(perm_service, user_id, context_id)
    return update


USER_FACT_MARK_OWNER_ONLY_MESSAGE = (
    "Only the context owner or a workspace owner/admin can change user_fact_mark"
)


async def check_user_fact_mark_change(
    perm_service: PermissionService, user_id: str, context_id: UUID
) -> None:
    """Require the context owner to change ``user_fact_mark`` (#3095).

    The field decides whether the text of the context's memories (every
    member's) goes to the judge model for the user-fact mark, so a change of
    the stored value (either way) takes ``check_context_owner``, whatever the
    deployment's mark switch says: the stored value outlives it.

    Raises:
        AuthorizationError: 403 (``AUTH-101``) for anyone below context owner.
    """
    try:
        # The write check before this one carries the capacity decision.
        await perm_service.check_context_owner(user_id, context_id, capacity=CapacityPolicy.ALLOWED)
    except AuthorizationError as exc:
        raise AuthorizationError(
            USER_FACT_MARK_OWNER_ONLY_MESSAGE, reason="user_fact_mark_owner_only"
        ) from exc


async def gate_user_fact_mark_change(
    perm_service: PermissionService,
    user_id: str,
    context_id: UUID,
    update: ContextSearchConfigUpdate,
    *,
    current: str,
) -> ContextSearchConfigUpdate:
    """Apply the #3095 owner rule to a search-config update.

    An update that omits ``user_fact_mark`` is returned as it is. One that sends
    the stored value (``current``) is not a change: the field is dropped, so
    the write never touches it (a concurrent owner change is not overwritten
    by it). A change needs the context owner
    (:func:`check_user_fact_mark_change`). No plan gate, no cap, no lock.

    The one place where a change of the field is refused, on both surfaces: a
    later rule about the field (#3091) goes here, after the owner check.
    Nothing is logged here: the request can still fail after this gate
    (:func:`log_user_fact_mark_change`).

    Returns:
        The update to apply (``update`` itself, or a copy without the field).

    Raises:
        AuthorizationError: 403 (``AUTH-101``) when the field changes and the
            caller is not the context owner or a workspace owner/admin.
    """
    if "user_fact_mark" not in update.model_fields_set:
        return update
    if update.user_fact_mark == current:
        return ContextSearchConfigUpdate(
            **update.model_dump(exclude_unset=True, exclude={"user_fact_mark"})
        )
    await check_user_fact_mark_change(perm_service, user_id, context_id)
    return update


def log_user_fact_mark_change(
    update: ContextSearchConfigUpdate, *, user_id: str, context_id: UUID
) -> None:
    """One INFO line for a stored change of ``user_fact_mark`` (#3095).

    Called after ``repo.update`` returned, with the update the gate returned:
    the gate drops the field unless an allowed caller changes it, so a set
    field here means the new value was written and committed.
    """
    if "user_fact_mark" in update.model_fields_set:
        logger.info(
            "user_fact_mark_setting_change",
            context_id=str(context_id),
            user_id=user_id,
            value=update.user_fact_mark,
        )


# #3245: the per-context settings of the user facts lane that take the context
# owner to change: the two caps decide how much of the context's memory text
# every recall returns, and the three experimental Sleep job switches let
# Sleep send it to a model and retype or bundle its rows. A switch has no REST
# field until its job's own change adds one; the gate covers it from now on.
LANE_CAP_FIELDS: tuple[str, ...] = ("user_facts_lane_rows", "user_facts_lane_chars")
SLEEP_JOB_SWITCH_FIELDS: tuple[str, ...] = (
    "sleep_lane_picker",
    "sleep_lane_questions",
    "sleep_topic_bundles",
)
LANE_SETTINGS_FIELDS: tuple[str, ...] = LANE_CAP_FIELDS + SLEEP_JOB_SWITCH_FIELDS

LANE_SETTINGS_OWNER_ONLY_MESSAGE = (
    "Only the context owner or a workspace owner/admin can change the user facts lane settings"
)
SLEEP_JOBS_OWN_CREDENTIAL_MESSAGE = (
    "Sign in with your own account or your own API key to change the experimental Sleep job "
    "settings"
)


async def check_lane_settings_change(
    perm_service: PermissionService,
    user_id: str,
    context_id: UUID,
    *,
    job_switch: bool = False,
) -> None:
    """Require what a change of a lane setting takes (#3245).

    The context owner or a workspace owner/admin; for a Sleep job switch
    (``job_switch``) also the person's own credential
    (``sleep_jobs_policy.own_credential``), checked first: an agent-bound
    key, a delegated key and a connector's shared key are refused, since the
    switch lets Sleep send the context's memory text to a model. The two
    caps keep the owner rule alone. The PUT's gate and the search config's
    ``lane_settings_can_change`` both ask this.

    Raises:
        AuthorizationError: 403 (``AUTH-101``): reason
            ``own_credential_required`` for a job switch without the person's
            own credential, ``lane_settings_owner_only`` for anyone below
            context owner.
    """
    if job_switch:
        from services.sleep_jobs_policy import own_credential

        if not own_credential():
            raise AuthorizationError(
                SLEEP_JOBS_OWN_CREDENTIAL_MESSAGE, reason="own_credential_required"
            )
    try:
        # The write check before this one carries the capacity decision.
        await perm_service.check_context_owner(user_id, context_id, capacity=CapacityPolicy.ALLOWED)
    except AuthorizationError as exc:
        raise AuthorizationError(
            LANE_SETTINGS_OWNER_ONLY_MESSAGE, reason="lane_settings_owner_only"
        ) from exc


async def gate_lane_settings_change(
    perm_service: PermissionService,
    user_id: str,
    context_id: UUID,
    update: ContextSearchConfigUpdate,
    *,
    current: object,
) -> ContextSearchConfigUpdate:
    """Apply the #3245 owner rule to the lane settings of a search-config update.

    For each of :data:`LANE_SETTINGS_FIELDS` the update carries: an omitted
    field is untouched; one that sends the stored value (read from
    ``current``, the stored row, or ``None`` for a context without one, whose
    values are the defaults) is dropped, so the write never touches it. When a
    real change is left, :func:`check_lane_settings_change` decides: the
    caller must be the context owner or a workspace owner/admin, and a change
    of a Sleep job switch also needs the person's own credential
    (``sleep_jobs_policy.own_credential``, the rule of the reads of what the
    jobs write): an agent-bound key, a delegated key and a connector's shared
    key are refused, since the switch lets Sleep send the context's memory
    text to a model. The two caps keep the owner rule alone. An explicit
    ``null`` on a set cap is a change (it clears the cap). No plan gate, no
    lock. :func:`lane_settings_changed` names what is left, for the trail.

    Returns:
        The update to apply (``update`` itself, or a copy of the same class
        without the fields that were not changes).

    Raises:
        AuthorizationError: 403 (``AUTH-101``) when a field changes and the
            caller is not the context owner or a workspace owner/admin
            (reason ``lane_settings_owner_only``), or when a job switch changes
            without the person's own credential (reason
            ``own_credential_required``, checked first).
    """
    sent = lane_settings_changed(update)
    if not sent:
        return update
    unchanged = {
        name for name in sent if getattr(update, name) == _stored_lane_setting(current, name)
    }
    if unchanged:
        update = type(update)(**update.model_dump(exclude_unset=True, exclude=unchanged))
    changed = [name for name in sent if name not in unchanged]
    if not changed:
        return update
    await check_lane_settings_change(
        perm_service,
        user_id,
        context_id,
        job_switch=bool(set(changed) & set(SLEEP_JOB_SWITCH_FIELDS)),
    )
    return update


def lane_settings_changed(update: ContextSearchConfigUpdate) -> list[str]:
    """The :data:`LANE_SETTINGS_FIELDS` an update sets, in that order.

    After :func:`gate_lane_settings_change` these are the real changes: the
    names the route records in the operation history (#3245).
    """
    return [name for name in LANE_SETTINGS_FIELDS if name in update.model_fields_set]


def _stored_lane_setting(current: object, name: str) -> int | bool | str | None:
    """The stored value of a lane setting, read strictly.

    A cap: an int, or ``None`` (no row, NULL, or anything that is not an int,
    such as a test double's attribute). A job switch: its stored value, or
    off (``False`` / ``'off'``) for anything else
    (``sleep_jobs_policy.stored_switch``).
    """
    if name in SLEEP_JOB_SWITCH_FIELDS:
        from services.sleep_jobs_policy import stored_switch

        return stored_switch(current, name)
    value = getattr(current, name, None)
    return value if type(value) is int else None
