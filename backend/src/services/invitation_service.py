"""Workspace Invitation Service.

Issue #165: Team Collaboration Features - Workspace Invitation System

This service handles the core business logic for workspace invitations:
- Token generation (cryptographically secure)
- Invitation creation and validation
- Acceptance with permission checks
- Duplicate prevention
- Expiration management
"""

import secrets
from datetime import timedelta
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from auth.session_grant import require_profile_access
from auth.workspace_roles import WorkspaceRole
from config.host_profiles import DEFAULT_PROFILE_ID
from config.plan_tiers import has_feature
from models.auth import User, Workspace, WorkspaceInvitation, WorkspaceMember
from services.email_service import EmailService, get_email_service
from services.workspace_kind import refuse_on_profile_workspace
from services.workspace_locks import lock_workspace_for_update
from services.workspace_slot_gate import ensure_slot_active
from utils.datetime import to_utc_iso, utcnow
from utils.exceptions import (
    FeatureNotAvailableError,
    NotFoundException,
    QuotaExceededError,
    ValidationError,
)
from utils.logger import get_logger
from utils.public_base_url import frontend_base_url

logger = get_logger(__name__)

# Issue #1166: single message for the owner-invitation rejection, shared by the
# create and accept guards so the two layers cannot drift.
OWNER_INVITE_REJECTED_MSG = (
    "Invitations cannot grant the owner role. "
    "Use the ownership transfer flow to change the workspace owner."
)

# #2785: addressed invitations need a verified address, at the signup gate
# and here: an invitation addressed to an email address is listed to, and
# accepted by, an account whose address is verified (users.email_verified_at).
UNVERIFIED_ADDRESS_ACCEPT_MSG = (
    "This invitation is addressed to an email address. It can be accepted by an "
    "account whose email address is verified: sign in with a method that verifies "
    "this address."
)

# Invitation expiry presets (days)
EXPIRY_PRESETS = {
    7: timedelta(days=7),
    30: timedelta(days=30),
    90: timedelta(days=90),
    365: timedelta(days=365),
}


def build_invitation_url(token: str) -> str:
    """Build the absolute invitation accept URL from ``FRONTEND_URL``.

    Single source of truth shared by the API response (``api/routes/
    invitations.py``) and the invitation email (Issue #654), so the link the
    admin sees and the link the invitee receives can never drift. Falls back
    to the local dev origin when ``FRONTEND_URL`` is unset.

    Args:
        token: Invitation token (single-use; treat the returned URL as a
            credential — do not log it).

    Returns:
        ``f"{FRONTEND_URL}/invite/{token}"``.
    """
    base_url = frontend_base_url()
    return f"{base_url}/invite/{token}"


class InvitationService:
    """Service for managing workspace invitations.

    Provides methods for creating, retrieving, and accepting workspace
    invitations with full validation and security checks.

    Security features:
    - Cryptographically secure token generation (32 bytes)
    - Email case-insensitive matching
    - Expiration enforcement
    - Duplicate invitation prevention
    - Single-use tokens (cannot be reused after acceptance)
    """

    def __init__(self, db: AsyncSession, email_service: EmailService | None = None):
        """Initialize invitation service.

        Args:
            db: Async database session
            email_service: Optional EmailService override (Issue #654). When
                None, the module singleton is resolved lazily at dispatch time
                (NOT here) — ``InvitationService`` is also constructed on
                read-only paths (e.g. the registration gate), which must not
                pull in provider initialization. Tests inject a stub to assert
                the courtesy-email dispatch without hitting a provider.
        """
        self.db = db
        self._email_service_override = email_service

    async def create_invitation(
        self,
        workspace_id: UUID,
        invited_by: str,
        role: str = "member",
        email: str = None,
        expires_in_days: int | None = None,
        allowed_context_ids: list[UUID] | None = None,
    ) -> WorkspaceInvitation:
        """Create workspace invitation.

        Generates a unique invitation token and creates an invitation record.
        Email is required and must match the user's Google OAuth account.

        Args:
            workspace_id: Workspace ID
            invited_by: User ID creating invitation
            role: Role to assign (owner/admin/member/viewer)
            email: Email address (REQUIRED, must match Google OAuth account)
            expires_in_days: Days until expiration (7/30/90/365 or None=never)
            allowed_context_ids: Context IDs to allow (REQUIRED for member/viewer, minimum 1)

        Returns:
            Created invitation

        Raises:
            NotFoundException: If workspace not found
            WorkspaceKindRestrictedError: The workspace is a workspace of a host
                profile (409 ``WS-KIND-001``, Issue #3396)
            ValidationError: If validation fails (invalid expiry, duplicate invitation, no contexts)
        """
        # Validate email is provided
        if not email or not email.strip():
            raise ValidationError(
                "Email is required for invitations. "
                "Must match the Google account used for OAuth login."
            )

        # Validate workspace exists
        stmt = select(Workspace).where(Workspace.id == workspace_id)
        result = await self.db.execute(stmt)
        workspace = result.scalar_one_or_none()
        if not workspace:
            raise NotFoundException("Workspace", str(workspace_id))
        # #3396: a workspace of a host profile takes no invitation.
        refuse_on_profile_workspace(workspace, action="invitation_create")

        # Migration 042: Validate context selection for member/viewer
        if role in ("member", "viewer"):
            # Check that at least one shared context exists
            from models.auth import Context

            shared_contexts_stmt = select(func.count(Context.id)).where(
                Context.workspace_id == workspace_id,
                Context.is_private.is_(False),
                Context.deleted_at.is_(None),
            )
            shared_count_result = await self.db.execute(shared_contexts_stmt)
            shared_count = shared_count_result.scalar() or 0

            if shared_count == 0:
                raise ValidationError(
                    "Cannot invite members: No shared contexts available. "
                    "Please create at least one shared context first."
                )

            # Validate allowed_context_ids is provided and not empty
            if not allowed_context_ids or len(allowed_context_ids) == 0:
                raise ValidationError(
                    "At least one context must be selected for member/viewer invitations."
                )

            # Validate all context IDs exist and are shared
            contexts_stmt = select(Context.id).where(
                Context.workspace_id == workspace_id,
                Context.id.in_(allowed_context_ids),
                Context.is_private.is_(False),
                Context.deleted_at.is_(None),
            )
            valid_result = await self.db.execute(contexts_stmt)
            valid_ids = {row[0] for row in valid_result.all()}

            invalid_ids = set(allowed_context_ids) - valid_ids
            if invalid_ids:
                raise ValidationError(f"Invalid or private context IDs: {list(invalid_ids)}")

        # Issue #1166: owner invitations are rejected outright. The previous
        # single-owner check (#165) only fired when an OWNER row existed, so an
        # invitation minted in a zero-owner state — or racing
        # transfer_ownership — could still grant the owner role at accept.
        # Owner changes go through the ownership transfer flow; an owner
        # invitation is never meaningful under the single-owner invariant.
        if role == WorkspaceRole.OWNER:
            raise ValidationError(OWNER_INVITE_REJECTED_MSG)

        # Generate unique token (32 bytes = 43 chars base64)
        token = secrets.token_urlsafe(32)

        # Calculate expiration
        expires_at = None
        if expires_in_days:
            if expires_in_days not in EXPIRY_PRESETS:
                raise ValidationError(
                    f"Invalid expires_in_days: {expires_in_days}. "
                    f"Must be one of: {list(EXPIRY_PRESETS.keys())} or null"
                )
            expires_at = utcnow() + EXPIRY_PRESETS[expires_in_days]

        # Check for duplicate active invitation (same workspace + email)
        if email:
            # Normalize email to lowercase for duplicate check
            email_lower = email.lower()

            # Issue #217: Check if user with this email is already a member
            stmt = (
                select(WorkspaceMember)
                .join(User, WorkspaceMember.user_id == User.user_id)
                .where(
                    WorkspaceMember.workspace_id == workspace_id,
                    func.lower(User.email) == email_lower,
                )
            )
            result = await self.db.execute(stmt)
            existing_member = result.scalar_one_or_none()
            if existing_member:
                raise ValidationError(
                    f"User with email {email} is already a member of this workspace."
                )

            # Check for duplicate pending invitation
            stmt = select(WorkspaceInvitation).where(
                WorkspaceInvitation.workspace_id == workspace_id,
                WorkspaceInvitation.addressed_to(email),
                WorkspaceInvitation.accepted_at.is_(None),
            )
            result = await self.db.execute(stmt)
            existing = result.scalar_one_or_none()
            if existing and not existing.is_expired():
                raise ValidationError(
                    f"Active invitation already exists for {email}. "
                    f"Please revoke the existing invitation first."
                )

        # Create invitation
        invitation = WorkspaceInvitation(
            workspace_id=workspace_id,
            token=token,
            email=email,
            role=role,
            invited_by=invited_by,
            expires_at=expires_at,
            allowed_context_ids=allowed_context_ids,  # Migration 042
        )

        self.db.add(invitation)
        await self.db.flush()
        from services.operation_history_writer import record_operation

        record_operation(
            self.db,
            operation="member.invited",
            actor_user_id=invited_by,
            workspace_id=workspace_id,
            target_id=str(invitation.id),
            event_key=f"invitation:{invitation.id}",
        )

        logger.info(
            f"Created invitation for workspace={workspace_id} role={role} "
            f"address_bound={'yes' if email else 'no'} expires={expires_at or 'never'}"
        )

        # Issue #654: dispatch the invitation email as a COURTESY notification.
        # The invitation row above is the source of truth — an email (or
        # inviter-resolution) failure must NEVER roll it back, so the whole
        # dispatch is guarded and best-effort. ``email`` is validated non-empty
        # at the top of this method, so it is always a real recipient here.
        await self._dispatch_invitation_email(
            workspace=workspace, invitation=invitation, invited_by=invited_by
        )

        return invitation

    async def _resolve_inviter_name(self, invited_by: str) -> str:
        """Resolve a human-friendly inviter name for the email body.

        Falls back to the email, then a generic label, so a missing/renamed
        inviter never blocks the courtesy email.
        """
        result = await self.db.execute(select(User).where(User.user_id == invited_by))
        user = result.scalar_one_or_none()
        if user:
            return (user.name or "").strip() or user.email
        return "A Kagura workspace admin"

    async def _dispatch_invitation_email(
        self,
        *,
        workspace: Workspace,
        invitation: WorkspaceInvitation,
        invited_by: str,
    ) -> None:
        """Best-effort courtesy email send (Issue #654).

        Wrapped so that NOTHING here — a slow/failing provider, a missing
        inviter row, a config error — can break invitation creation. The
        ``EmailService`` Protocol already guarantees no-raise, but the
        surrounding resolution work could throw, hence the broad guard.
        """
        try:
            # Resolve the provider lazily — only this send path needs it, so
            # read-only InvitationService constructions never trigger provider
            # init. get_email_service() is a cached singleton (cheap after the
            # first send).
            email_service = self._email_service_override or get_email_service()
            inviter_name = await self._resolve_inviter_name(invited_by)
            accept_url = build_invitation_url(invitation.token)
            expires_at_iso = to_utc_iso(invitation.expires_at) if invitation.expires_at else None
            await email_service.send_workspace_invitation(
                to_email=invitation.email,
                inviter_name=inviter_name,
                workspace_name=workspace.name,
                accept_url=accept_url,
                expires_at_iso=expires_at_iso,
            )
        except Exception as exc:  # noqa: BLE001 — courtesy email must not break creation
            # No token / accept URL in the log (it embeds the credential).
            logger.warning(
                "invitation_email_dispatch_error",
                error_type=type(exc).__name__,
                workspace_id=str(workspace.id),
            )

    async def get_invitation(self, token: str) -> WorkspaceInvitation:
        """Get invitation by token.

        Args:
            token: Invitation token

        Returns:
            Invitation

        Raises:
            NotFoundException: If invitation not found
        """
        stmt = select(WorkspaceInvitation).where(WorkspaceInvitation.token == token)
        result = await self.db.execute(stmt)
        invitation = result.scalar_one_or_none()

        if not invitation:
            raise NotFoundException("Invitation")

        return invitation

    async def list_invitations(
        self,
        workspace_id: UUID,
        include_accepted: bool = False,
    ) -> list[WorkspaceInvitation]:
        """List all invitations for workspace.

        Args:
            workspace_id: Workspace ID
            include_accepted: Include accepted invitations (default: False)

        Returns:
            List of invitations, ordered by creation date (newest first)
        """
        stmt = (
            select(WorkspaceInvitation)
            .where(WorkspaceInvitation.workspace_id == workspace_id)
            .order_by(WorkspaceInvitation.created_at.desc())
        )

        if not include_accepted:
            stmt = stmt.where(WorkspaceInvitation.accepted_at.is_(None))

        result = await self.db.execute(stmt)
        return list(result.scalars().all())

    async def accept_invitation(
        self,
        token: str,
        user_id: str,
        user_email: str,
        *,
        actor: dict | None = None,
        host_profile: str = DEFAULT_PROFILE_ID,
    ) -> tuple[Workspace, WorkspaceMember]:
        """Accept workspace invitation.

        Validates invitation (existence, expiration, email match) and creates
        workspace membership. Marks invitation as accepted.

        Lock order, each lock held to the caller's commit: the workspace row
        (``lock_workspace_for_update``), then the accepter's ``users`` row,
        then the rows in the workspace (the membership, the invitation) — the
        order ``delete_workspace`` takes, so the accept never holds a row of
        the workspace while it waits on a ``users`` row (#2601). An accept
        that waited out an account erasure between its steps 2 and 3 finds
        the workspace gone (the owner's erasure, #2564) or the accepter gone
        (the accepter's) and raises ``NotFoundException``.

        Args:
            token: Invitation token
            user_id: Accepting user's ID
            user_email: Accepting user's email
            actor: The accepting principal dict; when given, a
                ``workspace_invitation_accepted`` audit row is added with the
                membership (#3163): the invitation's public id, the workspace
                and the role, never the address.
            host_profile: The host profile whose access the acceptance needs
                (#3390); the default one, where every workspace an invitation
                leads to lives.

        Returns:
            Tuple of (Workspace, WorkspaceMember)

        Raises:
            ValidationError: If validation fails (expired, email mismatch, already member, etc.)
            NotFoundException: If the invitation, the workspace or the accepter's
                ``users`` row is not found
            WorkspaceKindRestrictedError: The workspace is a workspace of a host
                profile (409 ``WS-KIND-001``, Issue #3396)
            FeatureNotAvailableError: If the workspace's plan no longer has
                ``team_invitations`` (403, #2621); nothing is written and the
                invitation stays pending
            HostProfileAccessRefusedError: If the account may not use the host
                profile (403 ``AUTH-315``); nothing about the invitation was
                read or written and it stays pending
            HostProfileAccessUnavailableError: If that could not be read (503
                ``AUTH-304``); likewise
        """
        # #3390: only an account that may use the host profile joins a
        # workspace through it. Before the token is looked up, so the answer
        # does not depend on the token; settled by the settings alone, without
        # a statement, while no profile is listed. An accepter without an
        # account id is asked as the empty id, never as "no account yet".
        await require_profile_access(user_id or "", host_profile=host_profile, db=self.db)

        # Get invitation
        invitation = await self.get_invitation(token)

        # Validate invitation
        if invitation.is_accepted():
            raise ValidationError("This invitation has already been accepted and cannot be reused")

        if invitation.is_expired():
            raise ValidationError("This invitation has expired. Please request a new invitation.")

        # Issue #1166 defense in depth: refuse pending owner-role invitations.
        # create_invitation now rejects them, but rows minted before the fix
        # (or via direct DB access) may still exist — accept must not grant
        # the owner role. This policy rejection runs BEFORE the email-restriction
        # check: the invitation is invalid by policy regardless of who presents
        # it, and checking email first would leak the restricted address to a
        # wrong-email caller via the mismatch error (Copilot review, PR #1169).
        if invitation.role == WorkspaceRole.OWNER:
            raise ValidationError(OWNER_INVITE_REJECTED_MSG)

        # Check email restriction (case-insensitive)
        if invitation.email:
            if invitation.email.lower() != user_email.lower():
                raise ValidationError(
                    f"This invitation is restricted to {invitation.email}. "
                    f"You are logged in as {user_email}."
                )

        # #2564: the workspace row first, as in add_member, held to the commit.
        # Raises NotFoundException for a missing / soft-deleted workspace.
        workspace = await lock_workspace_for_update(self.db, invitation.workspace_id)
        # #3396: an invitation into a workspace of a host profile admits no one.
        # Before the slot gate and the plan gate.
        refuse_on_profile_workspace(workspace, action="invitation_accept")

        # #2918: a slot-suspended workspace takes no new member (no seat, no
        # current workspace moved there). The accepter is not a member yet:
        # the redacted refusal. Reads only, under the workspace row lock.
        await ensure_slot_active(self.db, workspace, user_id=None, outsider=True)

        # #2621: the plan gate of creating an invitation and of add_member. An
        # invitation issued before a downgrade admits no one once the plan has
        # no team invitations; refused before anything else is locked or written.
        if not has_feature(workspace.plan_name, "team_invitations"):
            raise FeatureNotAvailableError.for_feature(workspace.plan_name, "team_invitations")

        # #2601: the accepter's users row (its current workspace is set below)
        # right after the workspace row and before any row in it, as in
        # delete_workspace. An erasure of the accepter holds that users row
        # and then deletes the accepter's invitations: taking the users row
        # first, this transaction never holds the invitation while it waits.
        # Gone (the erasure committed meanwhile): a 404, nothing written.
        # FOR NO KEY UPDATE, the lock the users UPDATE below takes: it waits
        # on the erasure's FOR UPDATE, not on the FOR KEY SHARE an open
        # remember by the accepter holds before it locks this workspace.
        accepter = (
            await self.db.execute(
                select(User)
                .where(User.user_id == user_id)
                .with_for_update(key_share=True)
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if accepter is None:
            raise NotFoundException("User", user_id)
        # #2785: an invitation addressed to an email address needs an account
        # whose address is verified, the rule of the signup gate. A link-only
        # invitation is accepted by whoever holds the link, as before.
        if invitation.email and accepter.email_verified_at is None:
            raise ValidationError(UNVERIFIED_ADDRESS_ACCEPT_MSG)

        # #2564: re-read the invitation under the workspace lock. Every accept
        # of this token waits on the same workspace row, so one that got it
        # first has committed by now: a single-use invitation admits one user.
        invitation = (
            await self.db.execute(
                select(WorkspaceInvitation)
                .where(WorkspaceInvitation.id == invitation.id)
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if invitation is None:
            raise NotFoundException("Invitation")
        if invitation.is_accepted():
            raise ValidationError("This invitation has already been accepted and cannot be reused")

        # Check if user is already a member
        stmt = select(WorkspaceMember).where(
            WorkspaceMember.workspace_id == invitation.workspace_id,
            WorkspaceMember.user_id == user_id,
        )
        result = await self.db.execute(stmt)
        existing_member = result.scalar_one_or_none()

        if existing_member:
            raise ValidationError("You are already a member of this workspace")

        # Check member quota (Issue #229 - race condition protection)
        from services.quota_service import QuotaService

        quota_service = QuotaService(self.db)

        try:
            # #2564: this invitation's own reserved seat is the one it takes.
            await quota_service.check_member_quota(
                invitation.workspace_id,
                raise_on_exceeded=True,
                exclude_invitation_id=invitation.id,
            )
        except QuotaExceededError as e:
            raise ValidationError(f"Cannot accept invitation: {str(e)}") from e

        # Create membership
        joined_at_time = utcnow()  # Store value to avoid detached instance issues
        member = WorkspaceMember(
            workspace_id=invitation.workspace_id,
            user_id=user_id,
            role=invitation.role,
            invited_by=invitation.invited_by,
            invited_at=invitation.created_at,
            joined_at=joined_at_time,  # Use explicit datetime instead of func.now()
            allowed_context_ids=invitation.allowed_context_ids,  # Migration 042: Copy from invitation
        )

        self.db.add(member)
        from services.operation_history_writer import record_operation

        record_operation(
            self.db,
            operation="member.added",
            actor_user_id=user_id,
            workspace_id=invitation.workspace_id,
            subject_user_id=user_id,
            event_key=f"invitation-accepted:{invitation.id}",
        )
        if actor is not None:
            from auth.programmatic_workspace_auth import audit_workspace_action, principal_via
            from services.audit_log_catalog import INVITATION_ACCEPTED_ACTION

            audit_workspace_action(
                self.db,
                actor,
                invitation.workspace_id,
                via=principal_via(actor),
                action=INVITATION_ACCEPTED_ACTION,
                target=invitation.public_id,
                metadata={"role": str(invitation.role)},
            )

        # Mark invitation as accepted
        invitation.accepted_at = utcnow()
        invitation.accepted_by = user_id

        # Set user's current workspace to invited workspace (Issue #165)
        # CRITICAL: Always set to invited workspace, even if user already has one
        # This ensures invited users land in the correct workspace
        # (#2601: on the users row locked above)
        accepter.current_workspace_id = invitation.workspace_id
        logger.info(
            f"Set user {user_id} current_workspace_id to {invitation.workspace_id} "
            f"(invited workspace)"
        )

        # Issue #276: Do NOT auto-create personal workspace for invited users.
        # Invited users land directly in the invited workspace.
        # They can create their own workspace later via Settings/Sidebar if needed.
        logger.info(
            f"User {user_id} joined workspace {invitation.workspace_id} via invitation. "
            f"No personal workspace created (Issue #276)."
        )

        await self.db.flush()

        logger.info(
            f"User {user_id} accepted invitation to workspace={workspace.id} "
            f"as {member.role} (token={token[:8]}...)"
        )

        return workspace, member

    async def delete_invitation(
        self,
        public_id: str,
        workspace_id: UUID,
    ) -> None:
        """Delete (revoke) invitation.

        Args:
            public_id: Public id of the invitation (``winv_...``, #1008)
            workspace_id: Workspace ID (for validation)

        Raises:
            NotFoundException: If invitation not found
        """
        stmt = select(WorkspaceInvitation).where(
            WorkspaceInvitation.public_id == public_id,
            WorkspaceInvitation.workspace_id == workspace_id,
        )
        result = await self.db.execute(stmt)
        invitation = result.scalar_one_or_none()

        if not invitation:
            raise NotFoundException("Invitation")

        await self.db.delete(invitation)
        await self.db.flush()

        logger.info(
            f"Deleted invitation id={invitation.id} public_id={public_id} workspace={workspace_id}"
        )

    async def cleanup_expired_invitations(
        self,
        workspace_id: UUID | None = None,
    ) -> int:
        """Cleanup expired invitations.

        Removes all expired, unaccepted invitations. This is a maintenance
        operation that should be run periodically.

        Args:
            workspace_id: Optional workspace ID to limit cleanup scope

        Returns:
            Number of invitations deleted
        """
        stmt = select(WorkspaceInvitation).where(
            WorkspaceInvitation.accepted_at.is_(None),
            WorkspaceInvitation.expires_at < utcnow(),
        )

        if workspace_id:
            stmt = stmt.where(WorkspaceInvitation.workspace_id == workspace_id)

        result = await self.db.execute(stmt)
        expired_invitations = list(result.scalars().all())

        count = len(expired_invitations)
        for invitation in expired_invitations:
            await self.db.delete(invitation)

        if count > 0:
            await self.db.flush()
            logger.info(f"Cleaned up {count} expired invitations")

        return count

    async def account_address_verified(self, user_id: str | None) -> bool:
        """Is the account's email address verified (``users.email_verified_at``)? (#2785)

        Addressed invitations are listed to, and accepted by, a verified
        address only. False for an unknown or empty ``user_id``.
        """
        if not user_id:
            return False
        verified_at = await self.db.scalar(
            select(User.email_verified_at).where(User.user_id == user_id)
        )
        return verified_at is not None

    async def get_pending_invitations_for_email(
        self, email: str | None, *, include_plan_blocked: bool = False
    ) -> list[WorkspaceInvitation]:
        """Get pending invitations addressed to an email address.

        Issue #179: In-app invitation notifications.

        Returns the pending, non-expired invitations addressed to this email
        (case-insensitive). An invitation without an email is not addressed to
        anyone: it is reachable through its link only and never listed here.

        Args:
            email: User email address (case-insensitive). Empty or None
                returns an empty list without a query.
            include_plan_blocked: Include invitations the recipient cannot accept
                on the workspace's current plan, for display only. Registration
                and personal-workspace creation use the default eligible set.

        Returns:
            List of pending, non-expired invitations sorted by creation date (newest first)
        """
        if not email:
            return []

        from sqlalchemy import and_, or_

        from config import plan_tiers

        stmt = (
            select(WorkspaceInvitation)
            .join(Workspace, Workspace.id == WorkspaceInvitation.workspace_id)
            .where(
                Workspace.deleted_at.is_(None),
                and_(
                    # Addressed to this email (case-insensitive)
                    WorkspaceInvitation.addressed_to(email),
                    # Not accepted
                    WorkspaceInvitation.accepted_at.is_(None),
                    # Not expired (or no expiration)
                    or_(
                        WorkspaceInvitation.expires_at.is_(None),
                        WorkspaceInvitation.expires_at > utcnow(),
                    ),
                ),
            )
            .order_by(WorkspaceInvitation.created_at.desc())
        )

        if not include_plan_blocked:
            eligible_plans = [
                name for name in plan_tiers.PLAN_TIERS if has_feature(name, "team_invitations")
            ]
            stmt = stmt.where(Workspace.plan_name.in_(eligible_plans))

        result = await self.db.execute(stmt)
        invitations = result.scalars().all()

        logger.info("pending_invitations_found", count=len(invitations))

        return list(invitations)
