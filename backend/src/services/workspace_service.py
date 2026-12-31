"""Workspace Service for multi-tenancy management.

Issue #115 Phase B-2: Workspace-level Multi-tenancy

Manages workspaces, memberships, and workspace-level operations.
"""

from typing import Any, cast
from uuid import UUID

from sqlalchemy import and_, exists, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from auth.workspace_roles import WorkspaceRole
from config.plan_tiers import has_feature
from models.auth import Context, ExternalAPIKey, UsageStats, Workspace, WorkspaceMember
from models.memory import Memory
from services.billing_contract import ensure_no_billing_contract
from services.memory_counts import count_live_memories
from services.plan_seats import seat_order
from services.quota_service import QuotaService
from services.workspace_kind import is_standard, refuse_on_profile_workspace
from services.workspace_locks import lock_workspace_for_update
from utils.datetime import utcnow
from utils.exceptions import FeatureNotAvailableError, NotFoundException, ValidationError
from utils.logger import get_logger

logger = get_logger(__name__)
ANONYMOUS_USER_ID = "anonymous"  # P2: Magic string constant for anonymous users
#: ``audit_logs.action`` of the row ``remove_member`` writes with the counts of
#: what the removal deleted and moved.
MEMBER_REMOVAL_SETTLED_ACTION = "workspace_member_removed_data"
#: Its ``user_id`` / ``user_email`` when no acting user is known.
MEMBER_REMOVAL_SYSTEM_ACTOR = "system:member-removal"


def _warn_list_on_privileged_role(
    workspace_id: UUID,
    user_id: str,
    role: WorkspaceRole | str,
    allowed_context_ids: list[UUID] | None,
) -> None:
    """Log that a context access list given to an owner or admin has no effect.

    The list is still stored (it is kept across role changes); owners and
    admins reach every context whatever it says. Shared by ``add_member`` and
    ``update_member_context_access`` (#2326).
    """
    if role in (WorkspaceRole.OWNER, WorkspaceRole.ADMIN) and allowed_context_ids is not None:
        logger.warning(
            f"allowed_context_ids set on privileged role (ignored): "
            f"workspace={workspace_id}, user={user_id}, role={role}"
        )


class WorkspaceService:
    """Service for managing workspaces and memberships.

    Handles workspace CRUD, member management, and access control.

    Attributes:
        db: AsyncSession for database access
    """

    def __init__(self, db: AsyncSession):
        """Initialize workspace service.

        Args:
            db: SQLAlchemy async session
        """
        self.db = db

    # ========================================================================
    # Workspace CRUD Operations
    # ========================================================================

    async def create_workspace(
        self,
        name: str,
        owner_user_id: str,
        openai_api_key: str | None = None,
        description: str | None = None,
        plan_name: str = "free",
        create_default_context: bool = True,
        default_context_name: str | None = None,
        default_context_summary: str | None = None,
        default_context_usage_guide: str | None = None,
        default_context_embedding_model: str | None = None,
    ) -> Workspace:
        """Create a new workspace.

        Issue #146: Supports OpenAI API key for workspace-level configuration.
        Issue #165: API key now optional - can be added later for personal workspaces.
        Issue #169: Supports default context settings.
        Issue #276: Slug removed - not used for routing, simplified UX.

        Args:
            name: Workspace display name
            owner_user_id: User ID of the owner
            openai_api_key: OpenAI API key (optional, workspace-scoped)
            description: Optional description
            plan_name: Billing plan tier (a ``config.plan_tiers.PlanName`` value)
            create_default_context: Whether to create default context (default: True)
            default_context_name: Optional name for default context (defaults to "default")
            default_context_summary: Optional summary for default context
            default_context_usage_guide: Optional usage guide for default context
            default_context_embedding_model: Optional embedding model for default context

        Returns:
            Created workspace

        Raises:
            ValidationError: If workspace creation fails

        Note:
            - If openai_api_key is None, no default context will be created
            - Contexts require API key for embedding generation
            - User can add API key later in External Keys settings
        """
        # Create workspace
        from models.auth import User

        live_owner = await self.db.scalar(
            select(User.user_id).where(User.user_id == owner_user_id).with_for_update()
        )
        if live_owner is None:
            raise ValidationError("Workspace owner no longer exists")
        workspace = Workspace(
            name=name,
            owner_user_id=owner_user_id,
            description=description,
            plan_name=plan_name,
        )

        self.db.add(workspace)
        await self.db.flush()

        # Add owner as member
        member = WorkspaceMember(
            workspace_id=workspace.id,
            user_id=owner_user_id,
            role=WorkspaceRole.OWNER,
            joined_at=func.now(),
        )
        self.db.add(member)

        # Create workspace-level OpenAI API key (Issue #146)
        # Issue #165: Now optional - personal workspaces can be created without API key
        if openai_api_key:
            from models.auth import ExternalAPIKey
            from utils.encryption import get_encryptor

            # Create workspace-scoped OpenAI key for this workspace
            # Issue #146+: Each workspace has independent API keys
            # Migration 026 ensures UNIQUE constraint includes workspace_id
            encryptor = get_encryptor()
            encrypted_key = encryptor.encrypt(openai_api_key)

            external_key = ExternalAPIKey(
                user_id=owner_user_id,  # For audit trail
                workspace_id=workspace.id,  # Workspace-scoped
                key_name="OPENAI_API_KEY",
                provider="openai",  # Required field
                encrypted_value=encrypted_key,
                enabled=True,
            )
            self.db.add(external_key)
            logger.info(f"Created workspace-scoped OpenAI key for workspace={workspace.id}")
        else:
            logger.info(
                f"Workspace {workspace.id} created without OpenAI key (will be added later)"
            )

        # Create default context for the workspace (if API key provided)
        # Issue #165: Skip context creation if no API key or explicitly disabled
        # Issue #169: Use provided settings or defaults
        default_context = None
        if openai_api_key and create_default_context:
            from models.auth import User
            from services.context_service import ContextService

            context_service = ContextService(self.db)
            context_name = default_context_name or "default"
            default_context = await context_service.create_context(
                workspace_id=workspace.id,
                name=context_name,
                description=f"Context '{context_name}' (auto-created)",
                summary=default_context_summary,
                usage_guide=default_context_usage_guide,
                # #1517: pass through unchanged. Manufacturing a model name here
                # sent a caller-supplied value into the deployment allowlist gate,
                # so on a deployment that does not offer text-embedding-3-small
                # EVERY workspace creation 422'd. None falls through to
                # settings.embedding_model, which the gate deliberately does not police.
                embedding_model=default_context_embedding_model,
                created_by=owner_user_id,
                create_collection=True,
            )
            logger.info(
                f"Created default context for workspace={workspace.id}: {default_context.id}"
            )
        else:
            logger.info(
                f"Skipped default context creation for workspace={workspace.id} (no API key or disabled)"
            )

        # Set user's current workspace and context (only if not already set)
        # Issue #165: Don't overwrite current_workspace_id if user already has one
        from models.auth import User

        user_result = await self.db.execute(select(User).where(User.user_id == owner_user_id))
        user = user_result.scalar_one_or_none()
        # Read before the commit below expires the instance (#3202).
        owner_account_id = user.id if user else None
        if user:
            if not user.current_workspace_id:
                user.current_workspace_id = workspace.id
            # Issue #246: current_context_id initialization removed

        await self.db.commit()
        await self.db.refresh(workspace)

        logger.info(
            # #3202: ``owner_user_id`` is the IdP ``sub`` of an OAuth account;
            # the log carries the internal ``users.id`` instead.
            f"Created workspace: {workspace.id} (owner account: {owner_account_id}), "
            f"default context: {default_context.id if default_context else 'none'}"
        )

        # Issue #1470: a referral grant can be earned before the beneficiary owns
        # any workspace — ``api/routes/auth.py`` skips personal-workspace bootstrap
        # entirely when the user has pending team invitations. Those grants are
        # recorded with a NULL workspace_id and applied here, once a workspace
        # exists. This is the single funnel: ``ensure_personal_workspace`` and
        # ``POST /workspaces`` both route through this method.
        #
        # Non-blocking on purpose: workspace creation must never fail because a
        # bonus could not be applied. The grant row survives either way and
        # stays pending: the scheduler sweep (``tasks.referral_tasks``) and the
        # next ``GET /referrals/me`` apply it (#2563) — e.g. when the oldest
        # owned workspace was busy past the ``NOWAIT`` tries (#2443). The
        # commit above already released the owner's users row, so this call
        # holds no row lock when it takes that workspace row.
        #
        # The rollback in the handler is NOT optional. A failure here (e.g. a
        # constraint violation) leaves the session in an aborted transaction, and
        # swallowing the exception without rolling back would hand the caller a
        # session where every subsequent statement fails with
        # InFailedSQLTransactionError — turning a cosmetic bonus problem into a
        # broken request. The workspace itself is already committed above. The
        # rollback expires every loaded object, ``workspace`` included: its id
        # is read before, and it is reloaded after, because an expired
        # attribute read on an async session raises MissingGreenlet (#2563).
        # Deliberately NOT gated on ``settings.enable_referrals``. This call
        # mints nothing — it only re-homes ledger rows that were already earned
        # and recomputes a cache from them. Gating it would strand grants earned
        # while the program was on if the kill switch is flipped off before the
        # beneficiary creates a workspace, contradicting the documented
        # "already-granted bonuses are unaffected by the kill switch".
        workspace_id = workspace.id
        try:
            from services.referral_service import ReferralService

            await ReferralService(self.db).apply_pending_grants(owner_user_id)
        except Exception as exc:
            await self.db.rollback()
            logger.warning(
                "referral_pending_grants_apply_failed",
                workspace_id=str(workspace_id),
                owner_user_id=owner_user_id,
                error=str(exc),
            )
            await self.db.refresh(workspace)

        return workspace

    async def _has_standard_membership(self, user_id: str) -> bool:
        """Whether ``user_id`` has a membership row on a workspace of the standard
        kind, live or soft-deleted (#3378). One plain read, no lock."""
        return bool(
            await self.db.scalar(
                select(
                    exists().where(
                        WorkspaceMember.user_id == user_id,
                        WorkspaceMember.workspace_id == Workspace.id,
                        is_standard(Workspace),
                    )
                )
            )
        )

    async def ensure_personal_workspace(
        self,
        user_id: str,
        email: str,
    ) -> Workspace | None:
        """Ensure user has a personal workspace (auto-create only when appropriate).

        Issue #212: Auto-create personal workspace on first login.
        Issue #660: Avoid silently recreating a workspace after a user intentionally
        deletes one. The original logic decided based solely on `current_workspace_id`,
        which `delete_workspace` clears as a side-effect — making "first-ever login"
        and "existing user deleted everything on purpose" indistinguishable.

        Branch table (after the SKIP fast-path):
          SKIP : current_workspace_id resolves to a live workspace → return None
          (1)  : user still has WorkspaceMember rows on non-deleted workspaces →
                 select with deterministic role-preferring order (owner > admin > member
                 > viewer, tie by joined_at desc), set current_workspace_id, return it
          (2)  : zero WorkspaceMember rows ever recorded (true first-ever login) →
                 create personal workspace
          (3)  : has historical WorkspaceMember rows but none on a live workspace
                 (returning user deleted everything) → return None; frontend renders
                 the empty-state UI

        First-login discriminator: `count(WorkspaceMember WHERE user_id = ?) == 0`.
        `last_login_at` is NOT usable here — `auth.roles.RoleManager.ensure_user`
        writes it whenever a User row is touched (creation OR sync), which runs
        BEFORE this method in every OAuth callback. WorkspaceMember rows persist
        through workspace soft-delete (`delete_workspace` does not hard-delete
        members), so a non-zero count = "user has been part of the system before".

        #3354: past SKIP, the call takes the per-owner advisory lock and reads
        the rows again before it decides, so of two first sign-ins at once the
        second finds the workspace the first one created. The lock comes before
        any row lock, the order of its other waiting acquirers (``POST
        /workspaces``, the slot selection, the administrator's slot-bonus
        change, the slot CLI); ``create_workspace`` locks the ``users`` row
        after it. Do not call this in a transaction that holds a row lock or
        has unwritten changes.

        #3378: only workspaces of the standard kind count
        (``services.workspace_kind``). SKIP also needs the current workspace
        to be standard, or the account to have a membership row on a standard
        workspace: an account that made a host profile's workspace its current
        one keeps it. Branches (1) to (3) read memberships on standard
        workspaces only, so such a workspace is never picked here and is no
        historical membership. On branch (2) a current workspace of a host
        profile is cleared right before ``create_workspace``, which makes the
        new workspace current in the same commit. Without a workspace of a
        host profile the outcome is what it was.

        Args:
            user_id: User ID (OAuth sub claim)
            email: User email (unused; kept for the callers' signature)

        Returns:
            Workspace on branches (1) and (2), and when a concurrent call
            supplied it while this one waited; None on SKIP and (3), when a
            standard membership appeared while this call waited beside a
            current workspace of a host profile, and when the owner lock
            stayed busy (the next sign-in tries again).

        Note:
            - Does NOT create default context (user creates manually)
            - Sets `user.current_workspace_id` on branches (1) and (2)
            - Non-blocking: returns None on error
        """
        from sqlalchemy.orm import aliased

        from models.auth import User

        # Lazy import: permission_service imports WorkspaceService at module level.
        from services.permission_service import ORG_ROLE_WEIGHTS

        # Set once the row is read: the error line below names the account (#3202).
        account_id: int | None = None
        try:
            # Single query: fetch user with optional active workspace via LEFT JOIN
            ws_alias = aliased(Workspace)
            user_and_current = (
                select(User, ws_alias)
                .outerjoin(
                    ws_alias,
                    and_(
                        ws_alias.id == User.current_workspace_id,
                        ws_alias.deleted_at.is_(None),
                    ),
                )
                .where(User.user_id == user_id)
            )
            row = (await self.db.execute(user_and_current)).one_or_none()

            if not row:
                logger.warning("ensure_workspace_user_not_found", user_id=user_id)
                return None

            user, existing_workspace = row
            # The internal row id the log lines carry (#3202), read before a
            # commit below expires ``user``.
            account_id = user.id

            if user.current_workspace_id and existing_workspace:
                # #3378: a current workspace of a host profile settles nothing
                # by itself; the account may never have had a standard one.
                if existing_workspace.host_profile_id is None or (
                    await self._has_standard_membership(user_id)
                ):
                    logger.debug(
                        f"account={account_id} already has active workspace: {user.current_workspace_id}"
                    )
                    return None

            # #3354: two first sign-ins at once both read "no workspace" above.
            # Serialize per owner and decide on rows read under the lock.
            # Nothing is written before this point, so the transaction holds
            # no row lock while it waits.
            from services.workspace_slots import owner_slot_lock

            if not await owner_slot_lock(self.db, user_id, wait=True):
                logger.warning("ensure_workspace_owner_lock_busy", account_id=account_id)
                return None

            # populate_existing: the session still holds the rows read above.
            row = (
                await self.db.execute(user_and_current.execution_options(populate_existing=True))
            ).one_or_none()
            if not row:
                logger.warning("ensure_workspace_user_gone_after_lock", account_id=account_id)
                return None

            user, existing_workspace = row
            if (
                user.current_workspace_id
                and existing_workspace
                and existing_workspace.host_profile_id is None
            ):
                # A concurrent call created or selected it while this one waited.
                found_id = existing_workspace.id
                await self.db.commit()  # releases the owner lock
                logger.info(
                    "ensure_workspace_found_after_lock",
                    account_id=account_id,
                    workspace_id=str(found_id),
                )
                return existing_workspace

            # `delete_workspace` already clears `current_workspace_id` for every
            # user that had the deleted workspace as current (Issue #218); this
            # fires only in edge cases (e.g., concurrent state).
            if user.current_workspace_id and not existing_workspace:
                logger.info(
                    "ensure_workspace_cleared_dangling_current",
                    account_id=account_id,
                    dangling_workspace_id=str(user.current_workspace_id),
                )
                user.current_workspace_id = None

            # #3378: still set here = live, and then of a host profile (a live
            # standard one returned above).
            profile_current = bool(user.current_workspace_id and existing_workspace)

            # Fetch every WorkspaceMember row for this user — including those
            # pointing at soft-deleted workspaces. One query answers both
            # "any live membership for branch (1)?" and "any historical
            # membership for the branch (2)/(3) discriminator?". Only standard
            # workspaces count, for both questions (#3378).
            all_memberships = (
                await self.db.execute(
                    select(WorkspaceMember, Workspace)
                    .join(Workspace, Workspace.id == WorkspaceMember.workspace_id)
                    .where(WorkspaceMember.user_id == user_id, is_standard(Workspace))
                )
            ).all()
            live_memberships = [(m, w) for m, w in all_memberships if w.deleted_at is None]

            if profile_current and all_memberships:
                # A standard membership appeared while this call waited (the
                # read before the lock found none). The account's own current
                # workspace is kept, as on the fast path.
                await self.db.commit()  # releases the owner lock
                return None

            if live_memberships:
                # Highest privilege first (owner > admin > member > viewer),
                # tie by most recent joined_at, final tiebreaker on the
                # WorkspaceMember UUID so the pick is fully deterministic even
                # when `joined_at` is None (nullable on the model; legacy or
                # backfilled rows can leave it unset).
                live_memberships.sort(
                    key=lambda r: (
                        -ORG_ROLE_WEIGHTS.get(r[0].role, 0),
                        -(r[0].joined_at.timestamp() if r[0].joined_at else 0.0),
                        str(r[0].id),
                    )
                )
                selected_member, selected_workspace = live_memberships[0]
                user.current_workspace_id = selected_workspace.id
                await self.db.commit()
                logger.info(
                    "auto_selected_remaining_workspace",
                    account_id=account_id,
                    workspace_id=str(selected_workspace.id),
                    role=selected_member.role,
                    memberships_count=len(live_memberships),
                )
                return selected_workspace

            if not all_memberships:
                # True first-ever login.
                from config.plan_tiers import PlanName

                plan = PlanName.PRO if user.is_initial_admin else PlanName.FREE
                if profile_current:
                    # create_workspace sets the current workspace only while it
                    # is empty, in its one commit: the new workspace and the
                    # changed current workspace land together.
                    user.current_workspace_id = None
                workspace = await self.create_workspace(
                    name="Personal Workspace",
                    owner_user_id=user_id,
                    description="Personal workspace (auto-created)",
                    plan_name=plan,
                    create_default_context=False,  # User creates context manually
                )
                logger.info(
                    "auto_created_personal_workspace",
                    account_id=account_id,
                    workspace_id=str(workspace.id),
                )
                return workspace

            # Returning user with only soft-deleted memberships — respect intent.
            # Commit any defensive-fallback clearing from above.
            await self.db.commit()
            logger.info(
                "returning_user_no_memberships_skipped",
                account_id=account_id,
                historical_memberships=len(all_memberships),
            )
            return None

        except Exception as e:
            logger.error(f"Failed to ensure personal workspace for account={account_id}: {e}")
            await self.db.rollback()
            return None

    async def get_workspace(self, workspace_id: UUID) -> Workspace:
        """Get workspace by ID.

        Args:
            workspace_id: Workspace ID

        Returns:
            Workspace

        Raises:
            NotFoundException: If workspace not found
        """
        stmt = select(Workspace).where(
            Workspace.id == workspace_id,
            Workspace.deleted_at.is_(None),
        )
        result = await self.db.execute(stmt)
        workspace = result.scalar_one_or_none()

        if not workspace:
            raise NotFoundException("Workspace", str(workspace_id))

        return workspace

    async def list_user_workspaces(self, user_id: str) -> list[Workspace]:
        """List all workspaces user belongs to.

        Args:
            user_id: User ID

        Returns:
            List of workspaces
        """
        stmt = (
            select(Workspace)
            .join(
                WorkspaceMember,
                WorkspaceMember.workspace_id == Workspace.id,
            )
            .where(
                WorkspaceMember.user_id == user_id,
                Workspace.deleted_at.is_(None),
            )
            .order_by(Workspace.created_at.desc())
        )

        result = await self.db.execute(stmt)
        workspaces = result.scalars().all()

        return list(workspaces)

    async def update_workspace(
        self,
        workspace_id: UUID,
        name: str | None = None,
        description: str | None = None,
    ) -> Workspace:
        """Update workspace details.

        Issue #276: Slug removed (no longer editable).

        Args:
            workspace_id: Workspace ID
            name: New name (optional)
            description: New description (optional)

        Returns:
            Updated workspace

        Raises:
            ValidationError: If workspace update fails
        """
        workspace = await self.get_workspace(workspace_id)

        if name is not None:
            workspace.name = name

        if description is not None:
            from config.constants import WORKSPACE_DESCRIPTION_MAX_LENGTH

            # #1743: new text is capped; an unchanged pre-cap description is
            # accepted so the settings form, which resends it, keeps working.
            if (
                len(description) > WORKSPACE_DESCRIPTION_MAX_LENGTH
                and description != workspace.description
            ):
                raise ValidationError(
                    f"description must be at most {WORKSPACE_DESCRIPTION_MAX_LENGTH} characters"
                )
            workspace.description = description

        workspace.updated_at = func.now()

        await self.db.commit()
        await self.db.refresh(workspace)

        logger.info(f"Updated workspace: {workspace.id}")
        return workspace

    async def delete_workspace(self, workspace_id: UUID, deleted_by: str) -> None:
        """Soft delete workspace.

        Issue #218: Clear current_workspace_id for all users in deleted workspace.
        Issue #223: Delete external API keys to allow re-creation in new workspace.

        Args:
            workspace_id: Workspace ID
            deleted_by: User ID who deleted the workspace

        Raises:
            NotFoundException: The workspace is missing or already deleted.
            WorkspaceKindRestrictedError: The workspace is a workspace of a host
                profile (409 ``WS-KIND-001``, Issue #3396).
            BillingContractActiveError: A paid subscription is still running
                (409 ``BILLING-005``, Issue #1940).
        """
        from sqlalchemy import delete

        from models.auth import User
        from models.reranker_key_notice import RerankerKeyNotice

        # Issue #1940: lock the row and refuse while a paid subscription runs
        # (including a scheduled cancellation). Checked under the lock so a
        # billing push that upgrades the plan cannot slip in between the check
        # and the soft delete. The row changes commit first (releasing the
        # lock); the slow Qdrant cleanup runs afterwards so billing pushes and
        # owner mutations do not wait on network I/O.
        workspace = await lock_workspace_for_update(self.db, workspace_id)
        # #3396: a workspace of a host profile is not deleted on its own; it goes
        # with its owner's account.
        refuse_on_profile_workspace(workspace, action="workspace_delete")
        ensure_no_billing_contract([workspace])

        # Issue #218: the users whose current workspace this is, locked in
        # user_id order right after the workspace row and before any row of
        # it (#2418). Their preference is cleared below. An account erasure
        # holds its subject's users row and then deletes the subject's rows
        # in workspaces it does not own (external keys, files): taking them
        # here first means this transaction never holds a workspace-scoped
        # row while it waits on a users row. FOR NO KEY UPDATE (the update
        # below changes no key): a remember by one of them holds FOR KEY SHARE
        # on its users row until it commits and locks W for its quota check
        # meanwhile, so FOR UPDATE here would hold W and wait on it, a
        # deadlock. It still waits on an erasure's FOR UPDATE.
        users = (
            (
                await self.db.execute(
                    select(User)
                    .where(User.current_workspace_id == workspace_id)
                    .order_by(User.user_id)
                    .with_for_update(key_share=True)
                )
            )
            .scalars()
            .all()
        )

        # Issue #223: Delete external API keys (hard delete to allow re-creation)
        # The unique constraint is (user_id, key_name), so we need to delete them
        # to allow the same user to create the same key in a new workspace.
        external_keys_result = await self.db.execute(
            select(ExternalAPIKey).where(ExternalAPIKey.workspace_id == workspace_id)
        )
        external_keys = external_keys_result.scalars().all()
        external_keys_count = len(external_keys)

        if external_keys_count > 0:
            await self.db.execute(
                delete(ExternalAPIKey).where(ExternalAPIKey.workspace_id == workspace_id)
            )
            logger.info(
                f"Deleted {external_keys_count} external API keys for workspace {workspace_id}"
            )
        # #3393: the acknowledged reranker notices go with the workspace. Its row
        # stays (a soft delete), so the foreign key does not remove them.
        await self.db.execute(
            delete(RerankerKeyNotice).where(RerankerKeyNotice.workspace_id == workspace_id)
        )

        from services.file_storage_service import FileStorageService

        files_purged = await FileStorageService(self.db).purge_workspace_files(workspace_id)

        # Soft delete
        workspace.deleted_at = func.now()
        workspace.updated_at = func.now()

        # Issue #218: Clear current_workspace_id for all users who had this workspace as current
        # This ensures they get a new workspace auto-created on next login
        for user in users:
            user.current_workspace_id = None
            # Issue #246: current_context_id removed
            logger.info(
                "cleared_user_workspace_and_context",
                user_id=user.user_id,
                workspace_id=str(workspace_id),
            )

        owner_user_id = workspace.owner_user_id
        await self.db.commit()

        from services import storage_quota_service

        for file_workspace_id, size in files_purged.released.items():
            await storage_quota_service.release_storage_bytes(
                workspace_id=file_workspace_id, size_bytes=size
            )

        # Delete Qdrant points for ALL contexts (including soft-deleted)
        # Workspace deletion is permanent — clean up everything
        from services.context_service import ContextService

        contexts_result = await self.db.execute(
            select(Context).where(Context.workspace_id == workspace_id)
        )
        contexts = contexts_result.scalars().all()

        context_service = ContextService(self.db)
        # Listed once for the whole workspace, not once per context (#1798).
        # None (listing failed) lets each context try again on its own.
        collections: list[str] | None = None
        if contexts:
            from db.qdrant import list_memory_collections

            try:
                collections = await list_memory_collections()
            except Exception as e:
                logger.warning(
                    "org_delete_qdrant_list_collections_failed",
                    workspace_id=str(workspace_id),
                    error=str(e),
                )
        for context in contexts:
            try:
                await context_service._delete_context_collection(
                    str(workspace_id),
                    context.name,
                    context_id=str(context.id),
                    collections=collections,
                )
                logger.info(
                    "org_delete_qdrant_collection",
                    workspace_id=str(workspace_id),
                    context_name=context.name,
                )
            except Exception as e:
                # Qdrant deletion failure is non-fatal
                logger.warning(
                    "org_delete_qdrant_collection_failed",
                    workspace_id=str(workspace_id),
                    context_name=context.name,
                    error=str(e),
                )

        # #2918: a freed slot resumes a suspended workspace of the owner, last
        # and in a transaction of its own; a busy lock or a failure is logged
        # and left to the sweep.
        from services.workspace_slots import reconcile_after_commit

        await reconcile_after_commit(self.db, [owner_user_id], cause="workspace_delete")

        logger.info(f"Deleted workspace: {workspace_id} (by: {deleted_by})")

    # ========================================================================
    # Member Management
    # ========================================================================

    async def add_member(
        self,
        workspace_id: UUID,
        user_id: str,
        role: WorkspaceRole | str = WorkspaceRole.MEMBER,
        invited_by: str | None = None,
        allowed_context_ids: list[UUID] | None = None,
    ) -> WorkspaceMember:
        """Add a member to workspace.

        Args:
            workspace_id: Workspace ID
            user_id: User ID to add
            role: Member role (owner/admin/member/viewer)
            invited_by: User ID who invited this member
            allowed_context_ids: The context access list of the new row
                (#2326), already validated by the caller: ``None`` = not set
                (a member reaches no context, a viewer every shared one),
                ``[]`` = no context, a list = exactly these contexts.

        Returns:
            Created membership

        Raises:
            ValidationError: If member already exists
            NotFoundException: If the workspace does not exist
            WorkspaceKindRestrictedError: The workspace is a workspace of a host
                profile (409 ``WS-KIND-001``, Issue #3396)
            FeatureNotAvailableError: If the plan has no ``team_invitations``
            QuotaExceededError: If every seat is taken (members + pending
                invitations), the same rule as creating an invitation
        """
        # Validate role
        self.validate_role(role)

        # #1939: lock the workspace row first and hold it until the insert
        # commits, so concurrent direct adds serialize — otherwise two of them
        # can both read "one seat left" and both take it. Raises
        # NotFoundException for a missing / soft-deleted workspace.
        workspace = await lock_workspace_for_update(self.db, workspace_id)
        # #3396: a workspace of a host profile takes no member. Refused under the
        # row lock, before the duplicate read, the plan gate and the seat check.
        refuse_on_profile_workspace(workspace, action="member_add")

        # Check if member already exists
        existing = await self.get_member(workspace_id, user_id, raise_if_not_found=False)
        if existing:
            raise ValidationError(f"User {user_id} is already a member")

        # #1939: the same plan gates as creating an invitation
        # (api/routes/invitations.py), so a direct add cannot grow a workspace
        # past what its plan allows. Lives here rather than in the route so
        # every caller gets it.
        if not has_feature(workspace.plan_name, "team_invitations"):
            raise FeatureNotAvailableError.for_feature(workspace.plan_name, "team_invitations")

        await QuotaService(self.db).check_member_quota(workspace_id, raise_on_exceeded=True)

        _warn_list_on_privileged_role(workspace_id, user_id, role, allowed_context_ids)

        # Create membership
        member = WorkspaceMember(
            workspace_id=workspace_id,
            user_id=user_id,
            role=role,
            allowed_context_ids=allowed_context_ids,
            invited_by=invited_by,
            invited_at=func.now(),
            joined_at=func.now(),
        )

        self.db.add(member)
        from services.operation_history_writer import record_operation

        record_operation(
            self.db,
            operation="member.added",
            actor_user_id=invited_by,
            workspace_id=workspace_id,
            subject_user_id=user_id,
            changed_fields=["role"],
        )
        await self.db.commit()
        await self.db.refresh(member)

        logger.info(f"Added member to workspace {workspace_id}: {user_id} (role: {role})")
        return member

    async def get_member(
        self,
        workspace_id: UUID,
        user_id: str,
        raise_if_not_found: bool = True,
        with_lock: bool = False,
        populate_existing: bool = False,
    ) -> WorkspaceMember | None:
        """Get workspace member.

        Args:
            workspace_id: Workspace ID
            user_id: User ID
            raise_if_not_found: Raise exception if not found
            with_lock: Use SELECT FOR UPDATE to prevent race conditions
            populate_existing: Overwrite a row this session already loaded
                with what is committed now (a read under a lock taken after
                that earlier load).

        Returns:
            Membership or None

        Raises:
            NotFoundException: If not found and raise_if_not_found=True
        """
        stmt = select(WorkspaceMember).where(
            WorkspaceMember.workspace_id == workspace_id,
            WorkspaceMember.user_id == user_id,
        )

        # Issue #275 High: Row-level locking for concurrent member operations
        if with_lock:
            stmt = stmt.with_for_update()
        if populate_existing:
            stmt = stmt.execution_options(populate_existing=True)

        result = await self.db.execute(stmt)
        member = result.scalar_one_or_none()

        if not member and raise_if_not_found:
            raise NotFoundException("Member", f"{user_id} in workspace {workspace_id}")

        return member

    async def list_members(self, workspace_id: UUID) -> list[WorkspaceMember]:
        """List all members of workspace.

        Args:
            workspace_id: Workspace ID

        Returns:
            List of members
        """
        stmt = (
            select(WorkspaceMember)
            .where(WorkspaceMember.workspace_id == workspace_id)
            # #1943: the seat ranking — owner first, then earliest join, then
            # id — so the list order matches ``seat_paused`` (the first N rows
            # hold the seats). The old ``role.desc()`` was string order.
            .order_by(*seat_order())
        )

        result = await self.db.execute(stmt)
        members = result.scalars().all()

        return list(members)

    async def update_member_role(
        self,
        workspace_id: UUID,
        user_id: str,
        new_role: str,
        *,
        actor_user_id: str | None = None,
    ) -> WorkspaceMember:
        """Update member's role.

        Args:
            workspace_id: Workspace ID
            user_id: User ID
            new_role: New role

        Returns:
            Updated membership

        Raises:
            ValidationError: If trying to create multiple owners
            NotFoundException: The workspace is missing or soft-deleted, or
                the user is not a member of it.
            WorkspaceKindRestrictedError: The workspace is a workspace of a host
                profile (409 ``WS-KIND-001``, Issue #3396).
        """
        self.validate_role(new_role)

        # #1102: a role change that ADDS or REMOVES an OWNER serializes on the
        # workspace row with the other owner-mutating paths (transfer_ownership,
        # account_erasure), so the single-owner invariant is structural rather
        # than emergent. #2571: every role change takes it, before the member is
        # read, because an admin <-> member change moves who can succeed the
        # owner. Erasure step 2 holds the row from before it reads the members
        # until its commit and hands the workspace to the lowest-id admin it
        # read; a demotion that committed in between was lost when step 2 made
        # the ex-admin the owner. This transaction holds no ``users`` row, so
        # it may wait on the workspace row (the global lock order,
        # tests/integration/test_erasure_lock_order_db.py).
        locked_workspace = await lock_workspace_for_update(self.db, workspace_id)
        # #3396: no role changes in a workspace of a host profile.
        refuse_on_profile_workspace(locked_workspace, action="member_role_change")

        # populate_existing: the route loaded this row before the lock (its
        # owner check); a plain re-read returns that instance with the role it
        # had before the wait, and a change committed meanwhile is lost.
        member = await self.get_member(workspace_id, user_id, populate_existing=True)
        if member is None:
            # get_member raises by default; narrow for pyright + any future
            # call site that passes raise_if_not_found=False.
            raise NotFoundException("Member", f"{user_id} in workspace {workspace_id}")

        # #1108: refuse to demote the workspace owner via this path. The source of
        # truth for ownership is ``workspace.owner_user_id`` (what transfer_ownership
        # and downstream consumers read); in a consistent workspace its holder is the
        # single OWNER-role member. Lowering that holder's role here would drop the
        # OWNER-row count to zero while ``owner_user_id`` still names them, desyncing
        # the two representations (the gap #1102's lock serialized but did not itself
        # close). Key the guard on the SoT holder — NOT merely on
        # ``member.role == OWNER`` — so it (a) fires precisely for the real owner and
        # (b) still permits demoting a *stray* OWNER-role row that is not the
        # ``owner_user_id`` holder, which is the repair path out of a multi-owner
        # corruption. Owner changes must go through transfer_ownership, which moves
        # both representations atomically under this same lock (mirrors the
        # promote-to-owner guard below). ``locked_workspace`` is read under the lock
        # taken above for every role change (#2571), so the owner-demotion check
        # always runs serialized.
        if new_role != WorkspaceRole.OWNER and locked_workspace.owner_user_id == user_id:
            raise ValidationError(
                "Cannot demote the workspace owner via a role change. "
                "Only one owner is allowed per workspace. "
                "Please transfer ownership first if you want to change the owner."
            )

        # Validate single owner constraint (Issue #165)
        if new_role == WorkspaceRole.OWNER and member.role != WorkspaceRole.OWNER:
            # Promoting to owner - check if owner already exists
            stmt = select(WorkspaceMember).where(
                WorkspaceMember.workspace_id == workspace_id,
                WorkspaceMember.role == WorkspaceRole.OWNER,
            )
            result = await self.db.execute(stmt)
            existing_owners = result.scalars().all()

            if existing_owners:
                raise ValidationError(
                    "Workspace already has an owner. "
                    "Only one owner is allowed per workspace. "
                    "Please transfer ownership first if you want to change the owner."
                )

        old_role = member.role
        if old_role == new_role:
            return member
        # new_role is validated by the caller's request schema; column is
        # Mapped[WorkspaceRole] (StrEnum). See the note in api/routes/contexts.py
        # — cast only, no behaviour change (#1442).
        member.role = cast(WorkspaceRole, new_role)
        member.updated_at = func.now()

        # The context access list survives a role change: owner/admin ignore
        # it, and a later change back to member/viewer finds the last list
        # set. One translation keeps a change from widening reach: a member
        # with no list reaches nothing, while a viewer with no list reaches
        # every shared context, so member → viewer stores [] instead.
        if (
            old_role == WorkspaceRole.MEMBER
            and new_role == WorkspaceRole.VIEWER
            and member.allowed_context_ids is None
        ):
            member.allowed_context_ids = []
            logger.info(
                "context_access_kept_closed_on_role_change",
                workspace_id=str(workspace_id),
                user_id=user_id,
                old_role=old_role,
                new_role=new_role,
            )

        from services.operation_history_writer import record_operation

        record_operation(
            self.db,
            operation="member.role_changed",
            actor_user_id=actor_user_id,
            workspace_id=workspace_id,
            subject_user_id=user_id,
            changed_fields=["role"],
        )
        await self.db.commit()
        await self.db.refresh(member)

        logger.info(f"Updated member role in workspace {workspace_id}: {user_id} -> {new_role}")
        return member

    async def update_member_context_access(
        self,
        workspace_id: UUID,
        user_id: str,
        allowed_context_ids: list[UUID] | None,
        *,
        actor_user_id: str | None = None,
    ) -> WorkspaceMember:
        """Update member's allowed context access.

        Issue #234: Context access restriction for member/viewer.

        Args:
            workspace_id: Workspace ID
            user_id: User ID
            allowed_context_ids: The context access list: ``None`` = not set
                (a member reaches no context, a viewer every shared one),
                ``[]`` = no context, a list = exactly these contexts.

        Returns:
            Updated membership

        Note:
            This setting only applies to member/viewer roles.
            owner/admin roles always have full access (this setting is ignored).
        """
        member = await self.get_member(workspace_id, user_id)
        if member is None:
            # get_member raises by default; narrow for pyright + any future
            # call site that passes raise_if_not_found=False.
            raise NotFoundException("Member", f"{user_id} in workspace {workspace_id}")

        _warn_list_on_privileged_role(workspace_id, user_id, member.role, allowed_context_ids)

        if member.allowed_context_ids == allowed_context_ids:
            return member

        member.allowed_context_ids = allowed_context_ids
        member.updated_at = func.now()

        from services.operation_history_writer import record_operation

        record_operation(
            self.db,
            operation="member.access_changed",
            actor_user_id=actor_user_id,
            workspace_id=workspace_id,
            subject_user_id=user_id,
            changed_fields=["allowed_context_ids"],
        )
        await self.db.commit()
        await self.db.refresh(member)

        logger.info(
            "member_context_access_updated",
            workspace_id=str(workspace_id),
            user_id=user_id,
            context_count=(
                len(allowed_context_ids) if allowed_context_ids is not None else "not_set"
            ),
        )
        return member

    async def remove_member(
        self, workspace_id: UUID, user_id: str, *, actor_user_id: str | None = None
    ) -> None:
        """Remove member from workspace.

        Issue #275 Critical: Comprehensive cleanup including ownership transfers.
        Issue #275 High: Race condition prevention with row-level locking.

        Deletes the member's private contexts, with every memory in them
        (stored conversation turns included), as an ordinary context deletion
        does, and the member's memories in other people's private contexts.
        Nothing in a private context passes to the owner; a private context a
        linked account of the same person wrote in passes to that account
        (#1784).

        Transfers to workspace owner:
        - Memories in shared contexts (organizational knowledge)
        - Shared contexts and connector write targets (workspace resources)
        - Resource tokens (API access)

        Records the counts (private contexts deleted, shared contexts and
        memories moved) in one ``audit_logs`` row
        (:data:`MEMBER_REMOVAL_SETTLED_ACTION`), next to the ``member.removed``
        history event.

        Re-owns:
        - The member's live connector write keys in this workspace (#2352)
        - The agents the member registered here (#2373)

        Suspends:
        - The active agents whose only live key is the member's (#2373)

        Deletes:
        - Context memberships
        - API credentials (keys, agent-bound ones included, OAuth
          clients/tokens, external keys)
        - Pending invitations sent by this member

        Args:
            workspace_id: Workspace ID
            user_id: User ID to remove

        Raises:
            ValidationError: If trying to remove owner or role changed during operation
        """
        # #2370: serialize with erasure/admin deletion and rotation before
        # locking memberships or keys. Avoid member -> keys -> user versus
        # erasure's user -> keys -> member crossing.
        from models.auth import User
        from services.identity_link_service import lock_identity_links

        await self.db.execute(select(User.user_id).where(User.user_id == user_id).with_for_update())
        await lock_identity_links(self.db)
        # Issue #275 High: SELECT FOR UPDATE to prevent concurrent deletion
        member = await self.get_member(workspace_id, user_id, with_lock=True)

        # Cannot remove owner
        if member.role == WorkspaceRole.OWNER:
            raise ValidationError("Cannot remove workspace owner")

        # Issue #275: Comprehensive cleanup with transaction safety
        from services.context_service import ContextService
        from services.member_credentials_service import MemberCredentialsService

        cred_service = MemberCredentialsService(self.db)
        context_service = ContextService(self.db)

        try:
            # Issue #275 High: Get owner once for all transfer operations (N+1 optimization)
            owner_id = await self.db.scalar(
                select(WorkspaceMember.user_id).where(
                    and_(
                        WorkspaceMember.workspace_id == workspace_id,
                        WorkspaceMember.role == WorkspaceRole.OWNER,
                    )
                )
            )

            # Issue #275 P0: Data integrity check - workspace must have owner
            if not owner_id:
                await self.db.rollback()
                logger.error(
                    "workspace_has_no_owner",
                    workspace_id=str(workspace_id),
                    user_id=user_id,
                )
                raise ValidationError(
                    f"Cannot remove member: Workspace {workspace_id} has no owner (data corruption)"
                )

            # Cleanup/Transfer in logical order
            context_cleanup = await cred_service.cleanup_context_members(workspace_id, user_id)
            cred_cleanup = await cred_service.cleanup_member_credentials(
                workspace_id, user_id, actor_user_id=actor_user_id
            )
            # Before the transfers: a private context and what is in it never
            # pass to the owner.
            private_cleanup = await cred_service.delete_member_private_contexts(
                workspace_id, user_id, context_service
            )
            memory_transfer = await cred_service.cleanup_member_memories(
                workspace_id, user_id, owner_id
            )
            context_transfer = await cred_service.cleanup_member_contexts(
                workspace_id, user_id, owner_id
            )
            resource_token_transfer = await cred_service.cleanup_member_resource_tokens(
                workspace_id, user_id, owner_id
            )
            invitation_cleanup = await cred_service.cleanup_member_invitations(
                workspace_id, user_id
            )

            # Issue #275 High: Re-check role before deletion (permission escalation prevention)
            # Member object might be stale if role was changed during cleanup
            await self.db.refresh(member)
            if member.role == WorkspaceRole.OWNER:
                await self.db.rollback()
                logger.warning(
                    "member_role_changed_to_owner_during_removal",
                    workspace_id=str(workspace_id),
                    user_id=user_id,
                )
                raise ValidationError(
                    "Cannot remove member: Role was changed to owner during operation"
                )

            from models.auth import User

            # A removed member must not keep this workspace as its current one:
            # the auth dependency hands ``users.current_workspace_id`` to every
            # request as the caller's workspace (#146), and a stale value would
            # still name a workspace the account has left. Same as
            # ``delete_workspace`` does for every member (#218); a different
            # current workspace is left alone.
            await self.db.execute(
                update(User)
                .where(User.user_id == user_id, User.current_workspace_id == workspace_id)
                .values(current_workspace_id=None)
            )

            # Delete member record
            await self.db.delete(member)
            await self._audit_member_removal(
                workspace_id,
                actor_user_id=actor_user_id,
                counts={
                    "private_contexts_deleted": private_cleanup["private_contexts_deleted"],
                    "private_contexts_to_linked_account": private_cleanup[
                        "private_contexts_to_linked_account"
                    ],
                    "private_memories_deleted": private_cleanup["private_memories_deleted"],
                    "shared_contexts_moved": context_transfer["contexts_transferred"],
                    "memories_moved": memory_transfer["memories_transferred"],
                },
            )
            from services.operation_history_writer import record_operation

            record_operation(
                self.db,
                operation="member.removed",
                actor_user_id=actor_user_id,
                workspace_id=workspace_id,
                subject_user_id=user_id,
            )
            await self.db.commit()
            # The deleted private contexts' points and storage bytes, after
            # the commit (never raises for the vector store).
            await context_service.finish_system_deletes()

            # Log after successful commit
            logger.info(
                "removed_member_from_workspace",
                workspace_id=str(workspace_id),
                user_id=user_id,
                context_members_deleted=context_cleanup["context_members_deleted"],
                connector_api_keys_reowned=cred_cleanup["connector_api_keys_reowned"],
                agent_api_keys_deleted=cred_cleanup["agent_api_keys_deleted"],
                agents_suspended=cred_cleanup["agents_suspended"],
                agents_reowned=cred_cleanup["agents_reowned"],
                api_keys_deleted=cred_cleanup["api_keys_deleted"],
                oauth_clients_deleted=cred_cleanup["oauth_clients_deleted"],
                oauth_tokens_revoked=cred_cleanup["oauth_tokens_revoked"],
                external_keys_deleted=cred_cleanup["external_keys_deleted"],
                share_keys_revoked=cred_cleanup["share_keys_revoked"],
                private_contexts_deleted=private_cleanup["private_contexts_deleted"],
                private_contexts_to_linked_account=private_cleanup[
                    "private_contexts_to_linked_account"
                ],
                private_memories_deleted=private_cleanup["private_memories_deleted"],
                memories_transferred=memory_transfer["memories_transferred"],
                contexts_transferred=context_transfer["contexts_transferred"],
                resource_tokens_transferred=resource_token_transfer["resource_tokens_transferred"],
                invitations_deleted=invitation_cleanup["invitations_deleted"],
            )

        except ValidationError:
            # Re-raise validation errors (owner removal, role escalation)
            await self.db.rollback()
            raise
        except Exception as e:
            # Catch all other errors (DB errors, network issues, etc.)
            await self.db.rollback()
            logger.error(
                "failed_to_remove_member",
                workspace_id=str(workspace_id),
                user_id=user_id,
                error=str(e),
                error_type=type(e).__name__,
            )
            raise

    async def _audit_member_removal(
        self, workspace_id: UUID, *, actor_user_id: str | None, counts: dict[str, int]
    ) -> None:
        """One durable ``audit_logs`` row per member removal, with counts only.

        The operation history is kept on some plans only, so the counts of
        what the removal deleted and moved go here. The row names the acting
        owner (pseudonymized with them on erasure) and the workspace; it holds
        no id or name of the removed member or of a context.
        """
        from models.auth import AuditLog, User

        actor = actor_user_id or MEMBER_REMOVAL_SYSTEM_ACTOR
        email = None
        if actor_user_id is not None:
            email = await self.db.scalar(select(User.email).where(User.user_id == actor_user_id))
        self.db.add(
            AuditLog(
                user_email=email or actor,
                user_id=actor,
                action=MEMBER_REMOVAL_SETTLED_ACTION,
                resource=f"workspace:{workspace_id}",
                user_metadata=dict(counts),
            )
        )

    # ========================================================================
    # Workspace Statistics
    # ========================================================================

    async def get_workspace_stats(
        self, workspace_id: UUID, *, context_ids: set[UUID] | None = None
    ) -> dict[str, Any]:
        """Get workspace statistics.

        Args:
            workspace_id: Workspace ID
            context_ids: Only these contexts (the ones the caller can open,
                #2325); ``None`` = every context of the workspace.

        Returns:
            Dict with stats:
                - total_memories: Total memories across all contexts
                - context_count: Number of contexts
                - member_count: Number of members
        """
        # Get context count
        context_count_stmt = select(func.count(Context.id)).where(
            Context.workspace_id == workspace_id,
            Context.deleted_at.is_(None),
            *(() if context_ids is None else (Context.id.in_(context_ids),)),
        )
        context_result = await self.db.execute(context_count_stmt)
        context_count = context_result.scalar() or 0

        # Get member count
        member_count_stmt = select(func.count(WorkspaceMember.id)).where(
            WorkspaceMember.workspace_id == workspace_id
        )
        member_result = await self.db.execute(member_count_stmt)
        member_count = member_result.scalar() or 0

        if context_ids is None:
            # Memories: the workspace-scoped live count shared with the quota
            # gate and the plan page (#1946).
            total_memories = await count_live_memories(self.db, workspace_id)
        else:
            # The caller's view (#2325): live memories of the contexts it can
            # open. The quota figure stays the workspace's.
            scoped = await self.db.execute(
                select(func.count(Memory.id)).where(
                    Memory.workspace_id == workspace_id,
                    Memory.context_id.in_(context_ids),
                    Memory.deleted_at.is_(None),
                )
            )
            total_memories = int(scoped.scalar() or 0)

        return {
            "context_count": context_count,
            "member_count": member_count,
            "total_memories": total_memories,
        }

    async def get_context_stats(
        self, workspace_id: UUID, *, context_ids: set[UUID] | None = None
    ) -> dict[str, Any]:
        """Get per-context statistics for workspace.

        Issue #249: Context usage overview for workspace page.

        Args:
            workspace_id: Workspace ID
            context_ids: Only these contexts (the ones the caller can open);
                ``None`` = every context of the workspace.

        Returns:
            Dict with context-level statistics:
                - contexts: List of context stats items
                - total_contexts: Total number of contexts
                - workspace_totals: Aggregate totals (``memory_count``, and
                  ``active_users_week``: distinct users over the same usage
                  rows as the per-context counts, not their sum)

            The usage numbers cover 7 calendar days, today included.
        """
        # Query contexts with aggregated memory stats
        # Single Collection Migration: Use workspace_id/context_id instead of collection_name
        # Use LEFT JOIN to include contexts with no memories
        stmt = (
            select(
                Context.id,
                Context.name,
                Context.display_name,
                func.count(Memory.id).label("memory_count"),
                func.max(Memory.created_at).label("last_activity"),
            )
            .outerjoin(
                Memory,
                and_(
                    Memory.workspace_id == Context.workspace_id,
                    Memory.context_id == Context.id,
                    Memory.deleted_at.is_(None),
                ),
            )
            .where(
                Context.workspace_id == workspace_id,
                Context.deleted_at.is_(None),
                *(() if context_ids is None else (Context.id.in_(context_ids),)),
            )
            .group_by(Context.id, Context.name, Context.display_name)
            .order_by(func.count(Memory.id).desc())
        )

        result = await self.db.execute(stmt)
        context_rows = result.all()

        # The workspace's member count (every row reports it; per-context
        # reach is not computed here).
        member_count_stmt = select(func.count(WorkspaceMember.id)).where(
            WorkspaceMember.workspace_id == workspace_id
        )
        member_result = await self.db.execute(member_count_stmt)
        org_member_count = member_result.scalar() or 0

        # Get usage statistics for each context (Issue #249)
        # Aggregate API calls, active users, and response times
        from datetime import timedelta

        # 7 calendar days: today and the 6 days before it (#2744).
        window_start = utcnow().date() - timedelta(days=6)
        usage_where = (
            UsageStats.workspace_id == workspace_id,
            UsageStats.date >= window_start,
            UsageStats.context_id.isnot(None),
            *(() if context_ids is None else (UsageStats.context_id.in_(context_ids),)),
        )

        usage_stats_stmt = (
            select(
                UsageStats.context_id,
                func.count(UsageStats.id).label("total_calls"),
                func.count(func.distinct(UsageStats.user_id)).label("active_users"),
                func.avg(UsageStats.response_time_ms).label("avg_response_time"),
            )
            .where(*usage_where)
            .group_by(UsageStats.context_id)
        )
        usage_result = await self.db.execute(usage_stats_stmt)
        usage_by_context = {
            str(row.context_id): {
                "api_calls_week": row.total_calls,
                "active_users_week": row.active_users,
                "avg_response_time_ms": round(row.avg_response_time or 0, 1),
            }
            for row in usage_result.all()
        }

        # A distinct count does not add up across contexts: a user active in
        # several contexts is one active user of the workspace (#2744). It
        # covers exactly the listed contexts, so a soft-deleted one's rows
        # (which the per-context lookup below never reaches) stay out too.
        live_context_ids = select(Context.id).where(
            Context.workspace_id == workspace_id,
            Context.deleted_at.is_(None),
        )
        active_users_total = await self.db.execute(
            select(func.count(func.distinct(UsageStats.user_id))).where(
                *usage_where, UsageStats.context_id.in_(live_context_ids)
            )
        )
        active_users_week = int(active_users_total.scalar() or 0)

        # Build context stats list
        contexts = []
        total_memories = 0

        for row in context_rows:
            memory_count = row.memory_count or 0

            context_id_str = str(row.id)
            usage_stats = usage_by_context.get(
                context_id_str,
                {
                    "api_calls_week": 0,
                    "active_users_week": 0,
                    "avg_response_time_ms": 0,
                },
            )

            contexts.append(
                {
                    "context_id": context_id_str,
                    "context_name": row.display_name or row.name,
                    "memory_count": memory_count,
                    "last_activity": row.last_activity,
                    "member_count": org_member_count,  # workspace-wide
                    "api_calls_week": usage_stats["api_calls_week"],
                    "active_users_week": usage_stats["active_users_week"],
                    "avg_response_time_ms": usage_stats["avg_response_time_ms"],
                }
            )

            total_memories += memory_count

        return {
            "contexts": contexts,
            "total_contexts": len(contexts),
            "workspace_totals": {
                "memory_count": total_memories,
                "active_users_week": active_users_week,
            },
        }

    async def get_context_usage_timeline(
        self, workspace_id: UUID, context_id: UUID, days: int = 7
    ) -> dict[str, Any]:
        """Get time-series usage statistics for a context.

        Issue #249: Context activity timeline with daily API call counts.

        Args:
            workspace_id: Workspace ID
            context_id: Context ID
            days: Number of days to include (default: 7)

        Returns:
            Dict with daily usage data
        """
        from datetime import timedelta

        end_date = utcnow().date()
        start_date = end_date - timedelta(days=days - 1)

        # Get context info
        context_result = await self.db.execute(
            select(Context).where(Context.id == context_id, Context.workspace_id == workspace_id)
        )
        context = context_result.scalar_one_or_none()
        if not context:
            raise NotFoundException("Context", str(context_id))

        # Aggregate daily usage
        daily_stats_stmt = (
            select(
                UsageStats.date,
                func.count(UsageStats.id).label("api_calls"),
                func.count(func.distinct(UsageStats.user_id)).label("unique_users"),
            )
            .where(
                UsageStats.context_id == context_id,
                UsageStats.workspace_id == workspace_id,
                UsageStats.date >= start_date,
                UsageStats.date <= end_date,
            )
            .group_by(UsageStats.date)
            .order_by(UsageStats.date)
        )

        result = await self.db.execute(daily_stats_stmt)
        daily_rows = result.all()

        # Build complete timeline (fill missing dates with zeros)
        daily_usage = []
        current_date = start_date
        stats_by_date = {row.date: row for row in daily_rows}

        while current_date <= end_date:
            row = stats_by_date.get(current_date)
            daily_usage.append(
                {
                    "date": current_date.isoformat(),
                    "api_calls": row.api_calls if row else 0,
                    "unique_users": row.unique_users if row else 0,
                }
            )
            current_date += timedelta(days=1)

        total_calls = sum(item["api_calls"] for item in daily_usage)

        return {
            "context_id": str(context_id),
            "context_name": context.display_name or context.name,
            "daily_usage": daily_usage,
            "total_calls": total_calls,
        }

    async def get_context_user_activity(
        self, workspace_id: UUID, context_id: UUID, days: int = 7
    ) -> dict[str, Any]:
        """Get per-user activity statistics for a context.

        Issue #249: User activity breakdown showing who is using the context.

        Args:
            workspace_id: Workspace ID
            context_id: Context ID
            days: Number of days to include (default: 7)

        Returns:
            Dict with per-user activity data
        """
        from datetime import timedelta

        end_date = utcnow().date()
        start_date = end_date - timedelta(days=days - 1)

        # Get context info
        context_result = await self.db.execute(
            select(Context).where(Context.id == context_id, Context.workspace_id == workspace_id)
        )
        context = context_result.scalar_one_or_none()
        if not context:
            raise NotFoundException("Context", str(context_id))

        # Aggregate per-user activity
        user_stats_stmt = (
            select(
                UsageStats.user_id,
                func.count(UsageStats.id).label("api_calls"),
                func.max(UsageStats.created_at).label("last_activity"),
            )
            .where(
                UsageStats.context_id == context_id,
                UsageStats.workspace_id == workspace_id,
                UsageStats.date >= start_date,
                UsageStats.date <= end_date,
            )
            .group_by(UsageStats.user_id)
            .order_by(func.count(UsageStats.id).desc())
        )

        result = await self.db.execute(user_stats_stmt)
        user_rows = result.all()

        # Fetch user details
        from models.auth import User

        # Critical Fix: Avoid N+1 query - fetch all users in single query
        user_ids = [row.user_id for row in user_rows]
        if user_ids:
            user_result = await self.db.execute(select(User).where(User.user_id.in_(user_ids)))
            users_dict = {u.user_id: u for u in user_result.scalars().all()}
        else:
            users_dict = {}

        users = []
        for row in user_rows:
            user = users_dict.get(row.user_id)
            users.append(
                {
                    "user_id": row.user_id,
                    "user_name": user.name if user else None,
                    "user_email": user.email if user else None,
                    "api_calls": row.api_calls,
                    "last_activity": row.last_activity,
                }
            )

        return {
            "context_id": str(context_id),
            "context_name": context.display_name or context.name,
            "users": users,
            "total_users": len(users),
        }

    async def get_workspace_memory_timeline(
        self,
        workspace_id: UUID,
        days: int = 30,
        context_id: UUID | None = None,
        *,
        context_ids: set[UUID] | None = None,
    ) -> dict[str, Any]:
        """Get time-series memory creation statistics for workspace.

        Issue #275 Task 6: Memory count timeline for visualization.
        Issue #134: Optional context_id filter.

        Args:
            workspace_id: Workspace ID
            days: Number of days to include (default: 30, max: 90)
            context_id: Optional context ID to filter by
            context_ids: With no ``context_id``, only these contexts (the ones
                the caller can open, #2325); ``None`` = every context

        Returns:
            Dict with daily memory counts and period info
        """
        from datetime import datetime, time, timedelta

        # Calculate date range
        end_date = utcnow().date()
        start_date = end_date - timedelta(days=days - 1)

        # Convert to datetime for efficient index usage
        start_datetime = datetime.combine(start_date, time.min)
        end_datetime = datetime.combine(end_date, time.max)

        # Get workspace
        workspace_result = await self.db.execute(
            select(Workspace).where(Workspace.id == workspace_id)
        )
        workspace = workspace_result.scalar_one_or_none()
        if not workspace:
            raise NotFoundException("Workspace", str(workspace_id))

        # Workspace boundary via the workspace's own contexts (Issue #822).
        # Scoping by membership (``Memory.user_id.in_(member_ids)``) leaked
        # other workspaces' memories for users who belong to multiple
        # workspaces. Scope by ``Context.workspace_id`` instead — matching the
        # context-scoped stats path in ``api/routes/workspace.py`` (the
        # /workspace/stats endpoint filters ``Context.workspace_id``). We scope
        # on ``Context`` rather than ``Memory.workspace_id`` because the latter
        # is nullable and would under-count legacy rows. As a subquery (not a
        # materialized id list) this stays a single round-trip and lets the DB
        # use the ``Context`` index regardless of how many contexts exist.
        workspace_contexts = select(Context.id).where(
            Context.workspace_id == workspace_id,
            Context.deleted_at.is_(None),
            *(() if context_ids is None else (Context.id.in_(context_ids),)),
        )

        # An optional ``context_id`` filter must belong to this workspace —
        # otherwise a foreign context_id could surface another workspace's
        # memories. Reuse the canonical boundary check rather than re-deriving
        # it here (single source of truth, see analysis.query_service).
        if context_id is not None:
            from services.analysis.query_service import verify_context_in_workspace

            in_workspace = await verify_context_in_workspace(
                self.db, workspace_id=workspace_id, context_id=context_id
            )
            memory_scope = Memory.context_id == context_id if in_workspace else None
        else:
            memory_scope = Memory.context_id.in_(workspace_contexts)

        # Aggregate daily memory creation counts. ``memory_scope`` is None only
        # when a foreign context_id was supplied — return an empty (zero-filled)
        # timeline in that case.
        if memory_scope is not None:
            # Issue #275 Performance: Use datetime range filter (idx_created_at)
            # instead of func.date() which prevents index usage
            conditions = [
                memory_scope,
                Memory.deleted_at.is_(None),  # CRITICAL: Exclude soft-deleted
                Memory.created_at >= start_datetime,  # ✅ Uses idx_created_at
                Memory.created_at <= end_datetime,
            ]

            daily_counts_stmt = (
                select(
                    func.date(Memory.created_at).label("date"),
                    func.count(Memory.id).label("memory_count"),
                )
                .where(*conditions)
                .group_by(func.date(Memory.created_at))
                .order_by(func.date(Memory.created_at))
            )
            result = await self.db.execute(daily_counts_stmt)
            daily_rows = result.all()
        else:
            daily_rows = []

        # Zero-fill missing dates for continuous timeline
        daily_counts = []
        current_date = start_date
        counts_by_date = {row.date: row.memory_count for row in daily_rows}

        while current_date <= end_date:
            daily_counts.append(
                {
                    "date": current_date.isoformat(),
                    "count": counts_by_date.get(current_date, 0),
                }
            )
            current_date += timedelta(days=1)

        return {
            "workspace_id": str(workspace_id),
            "workspace_name": workspace.name,
            "daily_counts": daily_counts,
            "memories_created_in_period": sum(item["count"] for item in daily_counts),
            "period_start": start_date.isoformat(),
            "period_end": end_date.isoformat(),
        }

    async def get_context_public_api_stats(
        self, workspace_id: UUID, context_id: UUID, days: int = 7
    ) -> dict[str, Any]:
        """Get Public API usage statistics for a public context.

        Issue #265: Resource Ingest API and Public Search API stats.

        Args:
            workspace_id: Workspace ID
            context_id: Context ID
            days: Number of days to include (default: 7, max: 30)

        Returns:
            Dict with resource_ingest and public_search stats

        Raises:
            NotFoundException: If context not found
            ValidationError: If context is not public
        """
        from datetime import timedelta

        from sqlalchemy import and_, case, func, select

        from auth.resource_tokens import workspace_tokens
        from models.auth import Context
        from models.resource import ResourceToken
        from utils.exceptions import NotFoundException, ValidationError

        # Validate context exists and is public. Previously this called
        # self.get_context(...) which did not exist on WorkspaceService —
        # the route was raising AttributeError at runtime. Query directly
        # against the workspace-scoped Context row to keep the boundary check
        # in one statement without pulling in ContextService here.
        ctx_result = await self.db.execute(
            select(Context).where(
                Context.id == context_id,
                Context.workspace_id == workspace_id,
                Context.deleted_at.is_(None),
            )
        )
        context = ctx_result.scalar_one_or_none()
        if context is None:
            # NotFoundException builds "<resource> not found[: <id>]" — workspace_id
            # is also in the URL path so we keep the resource label short.
            raise NotFoundException("Context", str(context_id))
        if not context.is_public:
            raise ValidationError("Context is not public")

        # Calculate date range
        days = max(1, min(days, 30))  # P2: Ensure days >= 1, max 30

        end_date = utcnow().date()
        start_date = end_date - timedelta(days=days - 1)

        # ============================================================================
        # Resource Ingest API Statistics (Optimized with CTE)
        # ============================================================================

        # P2: SQL Optimization - Single query with subqueries instead of 4 separate SELECTs
        ingest_base_filter = and_(
            UsageStats.context_id == context_id,
            UsageStats.workspace_id == workspace_id,
            UsageStats.endpoint.like("/api/v1/resources/%/events%"),
        )

        # Get aggregate stats in one query
        ingest_stats_result = await self.db.execute(
            select(
                func.count(UsageStats.id).label("total_events"),
                func.sum(
                    case(
                        (
                            and_(
                                UsageStats.date >= start_date,
                                UsageStats.date <= end_date,
                            ),
                            1,
                        ),
                        else_=0,
                    )
                ).label("last_n_days_events"),
            ).where(ingest_base_filter)
        )
        ingest_stats = ingest_stats_result.one()
        total_events = ingest_stats.total_events or 0
        last_n_days_events = ingest_stats.last_n_days_events or 0
        avg_per_day = last_n_days_events / days if days > 0 else 0.0

        # Active tokens count (separate query - different table)
        if context.resource_id:
            # This workspace's tokens only: the slug alone also matches a
            # same-slug resource of another workspace.
            token_result = await self.db.execute(
                workspace_tokens(workspace_id, func.count(ResourceToken.id)).where(
                    ResourceToken.resource_id == context.resource_id,
                    ResourceToken.is_active == True,  # noqa: E712
                )
            )
            active_tokens = token_result.scalar() or 0
        else:
            active_tokens = 0

        # Timeline (daily aggregation)
        timeline_result = await self.db.execute(
            select(UsageStats.date, func.count(UsageStats.id).label("event_count"))
            .where(
                ingest_base_filter,
                UsageStats.date >= start_date,
                UsageStats.date <= end_date,
            )
            .group_by(UsageStats.date)
            .order_by(UsageStats.date)
        )

        # Fill missing dates with zeros (helper: fill_timeline)
        events_by_date = {row.date: row.event_count for row in timeline_result.all()}
        events_timeline = [
            {"date": day.isoformat(), "count": events_by_date.get(day, 0)}
            for day in (
                start_date + timedelta(days=i) for i in range((end_date - start_date).days + 1)
            )
        ]

        # ============================================================================
        # Public Search API Statistics (Optimized with CTE)
        # ============================================================================

        # P2: SQL Optimization - Combine total and breakdown queries
        search_base_filter = and_(
            UsageStats.context_id == context_id,
            UsageStats.workspace_id == workspace_id,
            UsageStats.endpoint.like("/api/v1/public/%/search"),
        )

        # Get aggregate stats in one query
        search_stats_result = await self.db.execute(
            select(
                func.count(UsageStats.id).label("total_all_time"),
                func.sum(
                    case(
                        (
                            and_(
                                UsageStats.date >= start_date,
                                UsageStats.date <= end_date,
                            ),
                            1,
                        ),
                        else_=0,
                    )
                ).label("total_last_n"),
                func.sum(
                    case(
                        (
                            and_(
                                UsageStats.date >= start_date,
                                UsageStats.date <= end_date,
                                UsageStats.user_id == ANONYMOUS_USER_ID,
                            ),
                            1,
                        ),
                        else_=0,
                    )
                ).label("anonymous"),
                func.sum(
                    case(
                        (
                            and_(
                                UsageStats.date >= start_date,
                                UsageStats.date <= end_date,
                                UsageStats.user_id != ANONYMOUS_USER_ID,
                            ),
                            1,
                        ),
                        else_=0,
                    )
                ).label("authenticated"),
            ).where(search_base_filter)
        )
        search_stats = search_stats_result.one()
        total_searches = search_stats.total_all_time or 0
        last_n_days_searches = search_stats.total_last_n or 0
        anonymous_searches = search_stats.anonymous or 0
        authenticated_searches = search_stats.authenticated or 0

        # Timeline with anonymous/authenticated split
        search_timeline_result = await self.db.execute(
            select(
                UsageStats.date,
                func.count(UsageStats.id).label("total"),
                func.count(case((UsageStats.user_id == ANONYMOUS_USER_ID, 1), else_=None)).label(
                    "anonymous"
                ),
                func.count(case((UsageStats.user_id != ANONYMOUS_USER_ID, 1), else_=None)).label(
                    "authenticated"
                ),
            )
            .where(
                search_base_filter,
                UsageStats.date >= start_date,
                UsageStats.date <= end_date,
            )
            .group_by(UsageStats.date)
            .order_by(UsageStats.date)
        )

        # Fill missing dates with zeros (helper: fill_timeline)
        searches_by_date = {
            row.date: {
                "total": row.total,
                "anonymous": row.anonymous,
                "authenticated": row.authenticated,
            }
            for row in search_timeline_result.all()
        }
        default_stats = {"total": 0, "anonymous": 0, "authenticated": 0}
        searches_timeline = [
            {"date": day.isoformat(), **searches_by_date.get(day, default_stats)}
            for day in (
                start_date + timedelta(days=i) for i in range((end_date - start_date).days + 1)
            )
        ]

        return {
            "resource_ingest": {
                "total_events": total_events,
                "last_n_days": last_n_days_events,
                "avg_per_day": round(avg_per_day, 1),
                "active_tokens": active_tokens,
                "timeline": events_timeline,
            },
            "public_search": {
                "total_searches": total_searches,
                "last_n_days": last_n_days_searches,
                "anonymous": anonymous_searches,
                "authenticated": authenticated_searches,
                "timeline": searches_timeline,
            },
        }

    # ========================================================================
    # Utility Methods
    # ========================================================================

    @staticmethod
    def validate_role(role: str) -> None:
        """Validate workspace role.

        Args:
            role: Role to validate

        Raises:
            ValidationError: If role is invalid
        """
        valid_roles: frozenset[WorkspaceRole] = frozenset(WorkspaceRole)
        if role not in valid_roles:
            valid_values = ", ".join(r.value for r in WorkspaceRole)
            raise ValidationError(f"Invalid role: {role}. Must be one of: {valid_values}")

    # ========================================================================
    # Statistics Methods (Issue #204)
    # ========================================================================

    async def get_collection_memory_stats(
        self,
        user_id: str,
        contexts: list[Context],
        is_workspace_owner: bool = False,
    ) -> dict[str, tuple[int, int]]:
        """Get memory statistics for multiple contexts with privacy-aware queries.

        Single Collection Migration: Returns stats by context_id instead of collection_name.

        This method executes different queries based on context privacy:
        1. Private contexts (owner): Count ALL members' memories
        2. Private contexts (member): Count only user's own memories
        3. Shared contexts: Count all members' memories

        Args:
            user_id: User ID (for private context filtering)
            contexts: List of Context objects to get stats for
            is_workspace_owner: If True, count all memories in all contexts (owner view)

        Returns:
            Dict mapping context_id (str) to (memory_count, storage_bytes)

        Example:
            >>> # Owner view: all memories
            >>> stats = await service.get_collection_memory_stats(user_id, contexts, is_workspace_owner=True)
            >>> # Member view: only accessible memories
            >>> stats = await service.get_collection_memory_stats(user_id, contexts, is_workspace_owner=False)
        """
        # Separate private and shared contexts
        if is_workspace_owner:
            # Owner: All private contexts (count all members' memories)
            private_context_ids = [c.id for c in contexts if c.is_private]
        else:
            # Member: Only own private contexts
            private_context_ids = [
                c.id for c in contexts if c.is_private and c.created_by == user_id
            ]

        shared_context_ids = [
            c.id
            for c in contexts
            if not c.is_private  # Shared contexts (all members)
        ]

        stats_by_context: dict[str, tuple[int, int]] = {}

        # Issue #65: Single query for all contexts (was 2 sequential queries)
        all_context_ids = private_context_ids + shared_context_ids
        if all_context_ids:
            conditions = [
                Memory.context_id.in_(all_context_ids),
                Memory.deleted_at.is_(None),
            ]
            # Non-owner members can only count their own memories in private contexts
            if not is_workspace_owner and private_context_ids:
                conditions.append(
                    or_(
                        Memory.context_id.in_(shared_context_ids),
                        and_(
                            Memory.context_id.in_(private_context_ids),
                            Memory.user_id == user_id,
                        ),
                    )
                )

            result = await self.db.execute(
                select(
                    Memory.context_id,
                    func.count(Memory.id).label("memory_count"),
                )
                .where(*conditions)
                .group_by(Memory.context_id)
            )
            for row in result.all():
                stats_by_context[str(row.context_id)] = (row.memory_count, 0)

        logger.debug(
            "context_memory_stats_retrieved",
            user_id=user_id,
            private_count=len(private_context_ids),
            shared_count=len(shared_context_ids),
            total_stats=len(stats_by_context),
        )

        return stats_by_context

    async def get_unsearchable_memory_stats(
        self,
        user_id: str,
        contexts: list[Context],
        is_workspace_owner: bool = False,
    ) -> dict[str, tuple[int, int]]:
        """Memories that were saved but cannot be found (#1496).

        A failed embedding never reaches Qdrant, and the BM25 sparse vectors
        live there too — so these rows are missing from recall in BOTH semantic
        and keyword mode. They are still counted by `get_collection_memory_stats`
        and still charged against quota, which is exactly why the gap was
        invisible from inside the product: every number the user could see
        agreed with every other number, and all of them were counting rows
        rather than searchability.

        Deliberately counts ``failed`` only. Including ``pending`` would fire a
        warning seconds after every normal write, while the embedding is simply
        in flight — which would train the user to ignore it.

        Args:
            user_id: User ID (for private context filtering)
            contexts: List of Context objects to get stats for
            is_workspace_owner: If True, count across all contexts (owner view)

        Returns:
            Dict mapping context_id (str) to (unsearchable, stalled), where
            ``stalled`` is the subset that has exhausted its retry budget and
            so will not recover on its own.

        Note:
            Shares `_visibility_conditions` with `get_collection_memory_stats`
            so the two numbers obey the same privacy rules by construction. A
            count that leaked across the private-context boundary would be a
            side channel: "this context you cannot see has 418 broken memories"
            is still information about it.
        """
        from config.constants import MAX_EMBEDDING_RETRIES

        conditions = self._visibility_conditions(user_id, contexts, is_workspace_owner)
        if conditions is None:
            return {}

        result = await self.db.execute(
            select(
                Memory.context_id,
                func.count(Memory.id).label("unsearchable"),
                func.count(Memory.id)
                .filter(Memory.embedding_retry_count >= MAX_EMBEDDING_RETRIES)
                .label("stalled"),
            )
            .where(
                *conditions,
                Memory.embedding_status == "failed",
                Memory.embedding_suppressed_at.is_(None),
            )
            .group_by(Memory.context_id)
        )
        return {str(row.context_id): (row.unsearchable, row.stalled) for row in result.all()}

    async def get_erased_memory_stats(
        self, user_id: str, contexts: list[Context], is_workspace_owner: bool = False
    ) -> dict[str, int]:
        """Intentionally unindexed erasure survivors, under the same visibility rules."""
        conditions = self._visibility_conditions(user_id, contexts, is_workspace_owner)
        if conditions is None:
            return {}
        rows = await self.db.execute(
            select(Memory.context_id, func.count(Memory.id))
            .where(*conditions, Memory.embedding_suppressed_at.is_not(None))
            .group_by(Memory.context_id)
        )
        return {str(context_id): count for context_id, count in rows.all()}

    def _visibility_conditions(
        self,
        user_id: str,
        contexts: list[Context],
        is_workspace_owner: bool,
    ) -> list | None:
        """The privacy filter both per-context stat queries must agree on.

        Returns None when the caller can see no contexts at all, so callers can
        skip the query rather than emitting `IN ()`.
        """
        if is_workspace_owner:
            private_context_ids = [c.id for c in contexts if c.is_private]
        else:
            private_context_ids = [
                c.id for c in contexts if c.is_private and c.created_by == user_id
            ]
        shared_context_ids = [c.id for c in contexts if not c.is_private]

        all_context_ids = private_context_ids + shared_context_ids
        if not all_context_ids:
            return None

        conditions = [
            Memory.context_id.in_(all_context_ids),
            Memory.deleted_at.is_(None),
        ]
        if not is_workspace_owner and private_context_ids:
            conditions.append(
                or_(
                    Memory.context_id.in_(shared_context_ids),
                    and_(
                        Memory.context_id.in_(private_context_ids),
                        Memory.user_id == user_id,
                    ),
                )
            )
        return conditions


async def ensure_first_workspace(db: AsyncSession, user_id: str, email: str) -> None:
    """Give a brand-new account its personal workspace, unless invitations wait (#1734).

    The rule of the OAuth callbacks (#212, #276, #2785): with a pending
    workspace invitation addressed to ``email`` and a verified address (only
    a verified address accepts an addressed invitation) no personal workspace
    is created; the person joins through the invitation. Used by the email
    sign-up completion. Never raises: the account exists already, and a
    person without a workspace can create one (the callbacks do the same).
    """
    from services.invitation_service import InvitationService

    try:
        invitations = InvitationService(db)
        pending = await invitations.get_pending_invitations_for_email(email=email)
        if pending and await invitations.account_address_verified(user_id):
            logger.info(
                "first_workspace_skipped_pending_invitations",
                user_id=user_id,
                pending_invitations=len(pending),
            )
            return
        await WorkspaceService(db).ensure_personal_workspace(user_id=user_id, email=email)
    except Exception as exc:
        logger.error("first_workspace_failed", user_id=user_id, error_type=type(exc).__name__)
