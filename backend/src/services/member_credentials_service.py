"""Member Credentials Service for Zero-knowledge Credential Management.

Migration 034: Member-scoped API Keys and OAuth Apps.

Implements:
- Lazy initialization (get or create on first access)
- Zero-knowledge visibility (only owner can view secrets)
- Permission-based management (Owner/Admin/Member hierarchy)
"""

from typing import TYPE_CHECKING, Any, cast
from uuid import UUID

from sqlalchemy import ColumnElement, and_, delete, or_, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from auth.api_keys import member_keys_in_workspace
from models.auth import (
    APIKey,
    Context,
    ContextMember,
    ExternalAPIKey,
    OAuth2Client,
    OAuth2Token,
    WorkspaceMember,
)
from services.connector_contexts import connector_write_target_ids
from services.connector_key_ownership import settle_departing_credentials
from services.credential_default_context import default_context_names
from utils.datetime import to_utc_iso, utcnow
from utils.exceptions import AuthorizationError, ValidationError
from utils.logger import get_logger

if TYPE_CHECKING:
    from services.context_service import ContextService

logger = get_logger(__name__)


def _moves_to_owner(context_id: Any, workspace_id: UUID) -> ColumnElement[bool]:
    """``context_id`` names a context of the workspace that passes to its owner
    when a member leaves: a shared one, or a connector's write target (that one
    is the workspace's whatever its privacy flag, ``services.connector_contexts``).
    A private context is never handed over: the removal deletes it
    (``delete_member_private_contexts``)."""
    return context_id.in_(
        select(Context.id).where(
            Context.workspace_id == workspace_id,
            or_(Context.is_private.is_(False), Context.id.in_(connector_write_target_ids())),
        )
    )


class MemberCredentialsService:
    """Service for managing member-scoped credentials.

    Zero-knowledge model:
    - Only credential owner can view plaintext secrets
    - Owner/Admin can revoke/delete others' credentials
    - Admin can only manage member/viewer credentials (not owner/admin)

    Attributes:
        db: AsyncSession for database access
    """

    def __init__(self, db: AsyncSession):
        """Initialize Member Credentials Service.

        Args:
            db: Async database session
        """
        self.db = db

    async def _get_workspace_owner(self, workspace_id: UUID) -> str:
        """Get workspace owner ID.

        Issue #275 DRY: Common helper to avoid code duplication.

        Args:
            workspace_id: Workspace ID

        Returns:
            Owner user ID

        Raises:
            ValidationError: If no owner found (should never happen)
        """
        owner_id = await self.db.scalar(
            select(WorkspaceMember.user_id).where(
                and_(
                    WorkspaceMember.workspace_id == workspace_id,
                    WorkspaceMember.role == "owner",
                )
            )
        )

        if not owner_id:
            logger.error(
                "no_workspace_owner_found",
                workspace_id=str(workspace_id),
            )
            raise ValidationError(f"No workspace owner found for workspace {workspace_id}")

        return owner_id

    async def _transfer_ownership(
        self,
        model_class,
        workspace_id: UUID,
        user_id: str,
        owner_id: str,
        filter_field: str,
        entity_name: str,
        only: ColumnElement[bool] | None = None,
    ) -> int:
        """Transfer ownership of records to workspace owner.

        Issue #275 DRY: Generic ownership transfer to avoid code duplication.

        Args:
            model_class: SQLAlchemy model class
            workspace_id: Workspace ID (used for filtering and logging only)
            user_id: Current owner (being removed)
            owner_id: New owner (workspace owner)
            filter_field: Field name to filter by user_id ('user_id' or 'created_by')
            entity_name: Entity name for logging
            only: Optional further condition on the rows that move

        Returns:
            Number of records transferred
        """
        # Build filter conditions
        filters = [getattr(model_class, filter_field) == user_id]
        if only is not None:
            filters.append(only)

        # Add workspace_id filter if model has it
        if hasattr(model_class, "workspace_id"):
            filters.append(model_class.workspace_id == workspace_id)

        result = cast(
            CursorResult[Any],
            await self.db.execute(
                update(model_class).where(and_(*filters)).values({filter_field: owner_id})
            ),
        )

        count = result.rowcount

        logger.info(
            f"{entity_name}_transferred_to_owner",
            workspace_id=str(workspace_id),
            from_user=user_id,
            to_owner=owner_id,
            count=count,
        )

        return count

    async def get_or_create_credentials(
        self,
        workspace_id: UUID,
        user_id: str,
        requester_id: str,
        requester_role: str | None = None,
    ) -> dict[str, Any]:
        """Get or create default API keys for a member (Lazy initialization).

        Note: OAuth Apps are managed separately via /oauth/clients API.

        Args:
            workspace_id: Workspace ID
            user_id: Target user ID
            requester_id: Requesting user ID (for permission check)
            requester_role: The requester's already-known workspace role, when a
                caller has resolved it (e.g. the programmatic owner-key GET path,
                where ``authorize_workspace_management`` already fetched the
                caller's membership). Threaded into ``_check_can_view`` to skip a
                duplicate ``WorkspaceMember`` SELECT. ``None`` → look it up.

        Returns:
            {
                "api_keys": [
                    {
                        "id": str,  # public id, akey_... (#1008)
                        "name": str,
                        "key_prefix": str,
                        "plaintext_key": str | None,  # Only if visible + owner
                        "is_visible": bool,
                        "visibility_expires_at": str | None,
                        "created_at": str,
                        "revoked_at": str | None,
                    },
                    ...
                ]
            }

        Raises:
            AuthorizationError: If requester doesn't have permission (403)
        """
        # Permission check: Can view credentials?
        await self._check_can_view(
            requester_id, workspace_id, user_id, requester_role=requester_role
        )

        # Get ALL api keys for user + workspace.
        # Issue #626: public-bound keys have ``workspace_id=NULL`` (mutually
        # exclusive with the #169 workspace scoping). To surface them in the
        # credentials UI for the workspace where their bound context lives,
        # ``member_keys_in_workspace`` ORs in the ``bound_context_id``'s
        # workspace. Without this OR, public-bound keys are invisible to
        # ``get_or_create_credentials`` and the entire #626 frontend flow
        # (binding badge, per-id revoke, one-time-reveal of plaintext) renders
        # nothing. The member's removal deletes by the same predicate.
        result = await self.db.execute(
            select(APIKey)
            .where(
                and_(
                    member_keys_in_workspace(user_id, workspace_id),
                    APIKey.revoked_at.is_(None),
                )
            )
            .order_by(APIKey.created_at.desc())
        )
        api_keys = result.scalars().all()

        # No lazy initialization - user creates keys manually

        # Determine visibility (Zero-knowledge!)
        is_owner = requester_id == user_id

        # #2188: the default context's name, read as the REQUESTER — an
        # owner/admin viewing another member's keys sees a name only for a
        # context they can read themselves; self view matches GET
        # /config/api-keys. One read per distinct (context, key workspace).
        # A failed lookup costs the names only, never the key list itself
        # (the user must still be able to see, hide and revoke their keys).
        try:
            names = await default_context_names(self.db, user_id=requester_id, keys=api_keys)
        except Exception as e:
            logger.error("member_key_default_names_failed", error=str(e), user_id=user_id)
            names = {}

        return {
            "api_keys": [
                self._serialize_api_key(
                    k, show_secret=is_owner, default_context_name=names.get(k.id)
                )
                for k in api_keys
            ],
        }

    async def check_can_manage(
        self, requester_id: str, workspace_id: UUID, target_user_id: str, action: str
    ) -> bool:
        """Check if requester can perform action on target user's credentials.

        New permission matrix (Issue #xxx):
        - Self: create, regenerate, hide, revoke, delete
        - Owner: regenerate, revoke, delete (admin/member/viewer only, NOT owner)
        - Admin: regenerate, revoke, delete (member/viewer only)
        - Member/Viewer: self only

        Args:
            requester_id: Requesting user ID
            workspace_id: Workspace ID
            target_user_id: Target user ID
            action: Action to perform (create, regenerate, hide, revoke, delete)

        Returns:
            True if allowed, False otherwise
        """
        # Self-management: always allowed
        if requester_id == target_user_id:
            return action in ["create", "regenerate", "hide", "revoke", "delete"]

        # Get requester's workspace role
        requester_role = await self.get_workspace_role(requester_id, workspace_id)

        # Owner: Regenerate/Revoke/Delete admin/member/viewer (no create)
        if requester_role == "owner":
            target_role = await self.get_workspace_role(target_user_id, workspace_id)
            return action in ["regenerate", "revoke", "delete"] and target_role in [
                "admin",
                "member",
                "viewer",
            ]

        # Admin: Regenerate/Revoke/Delete member/viewer only (no create)
        if requester_role == "admin":
            target_role = await self.get_workspace_role(target_user_id, workspace_id)
            return action in ["regenerate", "revoke", "delete"] and target_role in [
                "member",
                "viewer",
            ]

        # Member/Viewer: No management of others
        return False

    async def check_can_view(
        self, requester_id: str, workspace_id: UUID, target_user_id: str
    ) -> str | None:
        """``_check_can_view`` for a caller that authorizes before it reads.

        Returns:
            The requester's workspace role when it was read (a view of another
            member), for ``get_or_create_credentials(requester_role=...)``;
            ``None`` for a view of one's own page.

        Raises:
            AuthorizationError: If not allowed (403)
        """
        if requester_id == target_user_id:
            return None
        role = await self.get_workspace_role(requester_id, workspace_id)
        await self._check_can_view(requester_id, workspace_id, target_user_id, requester_role=role)
        return role

    async def _check_can_view(
        self,
        requester_id: str,
        workspace_id: UUID,
        target_user_id: str,
        requester_role: str | None = None,
    ) -> None:
        """Check if requester can view target user's credentials page.

        View permission:
        - Self: Always allowed
        - Owner/Admin: Can view others' pages (but not secrets)

        Args:
            requester_id: Requesting user ID
            workspace_id: Workspace ID
            target_user_id: Target user ID
            requester_role: The requester's already-known workspace role. When
                supplied (non-self path), it is trusted instead of re-querying
                ``WorkspaceMember`` — the programmatic owner-key GET path already
                resolved it via ``authorize_workspace_management``. ``None`` →
                look it up.

        Raises:
            AuthorizationError: If not allowed (403)
        """
        # Self: always allowed
        if requester_id == target_user_id:
            return

        # Check if requester is workspace owner/admin. Reuse a caller-provided
        # role to avoid a duplicate SELECT; otherwise look it up.
        if requester_role is None:
            requester_role = await self.get_workspace_role(requester_id, workspace_id)

        if requester_role not in ["owner", "admin"]:
            raise AuthorizationError("Insufficient permissions")

    async def get_workspace_role(self, user_id: str, workspace_id: UUID) -> str | None:
        """Get user's role in workspace.

        Args:
            user_id: User ID
            workspace_id: Workspace ID

        Returns:
            Role string (owner/admin/member/viewer) or None if not a member
        """
        result = await self.db.execute(
            select(WorkspaceMember).where(
                and_(
                    WorkspaceMember.user_id == user_id,
                    WorkspaceMember.workspace_id == workspace_id,
                )
            )
        )
        member = result.scalar_one_or_none()

        return member.role if member else None

    async def cleanup_member_credentials(
        self, workspace_id: UUID, user_id: str, *, actor_user_id: str | None = None
    ) -> dict[str, Any]:
        """Clean up all credentials for a removed member.

        Issue #196: Called when member is removed from workspace
        (the member-removal route).
        Issue #275: Added ExternalAPIKey cleanup.

        Settles first (#2352, #2373, ``services.connector_key_ownership``):
        - The member's live connector write keys in this workspace, handed to
          the workspace's owner so the connector keeps writing
        - The agents the member registered here, which name the owner instead
        - The active agents whose only live key is the member's, suspended:
          that key is deleted below, never handed over (deletion never widens)

        Deletes:
        - All other API keys for this user + workspace (agent-bound ones
          included), and the user's public-bound keys of this workspace's
          contexts
        - All OAuth clients for this user + workspace
        - All OAuth tokens for this user + workspace
        - All workspace-scoped external API keys

        Revokes (#2930):
        - The member's live share keys bound to this workspace's contexts
          (``ShareKeyManager.revoke_creator_keys``: one ``credential.revoked``
          record per key, ``actor_user_id`` as actor); the member's share keys
          in other workspaces are not touched

        Args:
            workspace_id: Workspace ID
            user_id: User ID being removed
            actor_user_id: Who removes the member (the revocation records' actor)

        Returns:
            Dict with cleanup stats:
                - connector_api_keys_reowned: int
                - agent_api_keys_deleted: int (the live ones, of api_keys_deleted)
                - agents_suspended: int
                - agents_reowned: int
                - api_keys_deleted: int
                - oauth_clients_deleted: int
                - oauth_tokens_revoked: int
                - external_keys_deleted: int
                - share_keys_revoked: int
        """
        # #2352: the member's live connector keys serve the workspace — hand
        # them to the owner before the delete below takes the rest. #2373: the
        # agent keys are not handed over; their agents are settled instead.
        settled = await settle_departing_credentials(
            self.db, user_id, path="member_removal", workspace_id=workspace_id
        )

        # 1. Delete API keys (bulk operation)
        # Issue #200: Use rowcount for efficient counting without loading data
        # The member's public-bound keys of this workspace's contexts go too:
        # the listing's predicate (``member_keys_in_workspace``), revoked rows
        # included.
        api_keys_result = cast(
            CursorResult[Any],
            await self.db.execute(
                delete(APIKey).where(member_keys_in_workspace(user_id, workspace_id))
            ),
        )
        api_keys_count = api_keys_result.rowcount

        # 2. Delete OAuth clients and get client_ids for token revocation
        # Issue #200: Use delete().returning() + scalars() for efficient data retrieval
        oauth_clients_result = await self.db.execute(
            delete(OAuth2Client)
            .where(
                and_(OAuth2Client.owner_id == user_id, OAuth2Client.workspace_id == workspace_id)
            )
            .returning(OAuth2Client.client_id)
        )
        client_ids = list(oauth_clients_result.scalars().all())
        oauth_clients_count = len(client_ids)

        # 3. Revoke OAuth tokens for this user's OAuth clients (bulk update)

        if client_ids:
            # Issue #200: Use rowcount for efficient counting without loading data
            now = utcnow()
            tokens_result = cast(
                CursorResult[Any],
                await self.db.execute(
                    update(OAuth2Token)
                    .where(
                        and_(
                            OAuth2Token.client_id.in_(client_ids),
                            OAuth2Token.revoked == False,  # noqa: E712
                        )
                    )
                    .values(
                        revoked=True,
                        access_token_revoked_at=now,
                        refresh_token_revoked_at=now,
                    )
                ),
            )
            tokens_count = tokens_result.rowcount
        else:
            tokens_count = 0

        # 4. Delete workspace-scoped ExternalAPIKeys (Issue #275)
        ext_keys_result = cast(
            CursorResult[Any],
            await self.db.execute(
                delete(ExternalAPIKey).where(
                    and_(
                        ExternalAPIKey.user_id == user_id,
                        ExternalAPIKey.workspace_id == workspace_id,
                    )
                )
            ),
        )
        ext_keys_count = ext_keys_result.rowcount

        # 5. #2930: a share key never outlives its creator's right to share
        # the context: the member's keys for this workspace's contexts end.
        from auth.share_keys import ShareKeyManager

        share_keys_count = await ShareKeyManager(self.db).revoke_creator_keys(
            user_id, workspace_id=workspace_id, actor_user_id=actor_user_id
        )

        logger.info(
            "member_credentials_cleaned_up",
            workspace_id=str(workspace_id),
            user_id=user_id,
            **settled.counts(),
            api_keys=api_keys_count,
            oauth_clients=oauth_clients_count,
            tokens_revoked=tokens_count,
            external_keys=ext_keys_count,
            share_keys_revoked=share_keys_count,
        )

        return {
            **settled.counts(),
            "api_keys_deleted": api_keys_count,
            "oauth_clients_deleted": oauth_clients_count,
            "oauth_tokens_revoked": tokens_count,
            "external_keys_deleted": ext_keys_count,
            "share_keys_revoked": share_keys_count,
        }

    async def cleanup_context_members(self, workspace_id: UUID, user_id: str) -> dict[str, Any]:
        """Clean up all context memberships for a removed member.

        Issue #275 Task 10: Called when member is removed from workspace.
        Deletes all ContextMember records for this user across all workspace contexts.

        Args:
            workspace_id: Workspace ID
            user_id: User ID being removed

        Returns:
            Dict with cleanup stats:
                - context_members_deleted: int
        """
        # Get all context IDs for this workspace
        contexts_result = await self.db.execute(
            select(Context.id).where(
                and_(
                    Context.workspace_id == workspace_id,
                    Context.deleted_at.is_(None),
                )
            )
        )
        context_ids = [row[0] for row in contexts_result.all()]

        # Delete context members (bulk operation)
        if context_ids:
            context_members_result = cast(
                CursorResult[Any],
                await self.db.execute(
                    delete(ContextMember).where(
                        and_(
                            ContextMember.context_id.in_(context_ids),
                            ContextMember.user_id == user_id,
                        )
                    )
                ),
            )
            context_members_count = context_members_result.rowcount
        else:
            context_members_count = 0

        logger.info(
            "context_members_cleaned_up",
            workspace_id=str(workspace_id),
            user_id=user_id,
            context_members_deleted=context_members_count,
        )

        return {
            "context_members_deleted": context_members_count,
        }

    async def delete_member_private_contexts(
        self, workspace_id: UUID, user_id: str, context_service: "ContextService"
    ) -> dict[str, int]:
        """Delete the removed member's private contexts in the workspace.

        A private context is readable by its creator (and accounts linked to
        it) only, so it is never handed to the workspace owner. Each live
        private context the member created, other than a connector's write
        target (the workspace's, it moves to the owner), is deleted the way an
        ordinary context deletion does it (``ContextService.
        delete_context_as_system``): every memory in it is tombstoned, stored
        conversation turns included, the points are removed after the commit
        and the tombstone sweep erases the rows. One exception: a context a
        linked account of the same person wrote in and could own passes to
        that account (``predict_private_context_takeovers``, #1784).

        The member's live rows in a private context someone else created are
        tombstoned too (their points queued for deletion): that creator never
        saw them (a private context lists its creator's own rows), and the
        owner, who may be that creator, must not get them. Rows in a private
        context of a linked account of the same person stay.

        Lock order: the member's contexts in id order, then the memories, as
        account erasure takes them. Does not commit; the caller calls
        ``context_service.finish_system_deletes()`` after its commit.

        Returns:
            ``private_contexts_deleted``, ``private_contexts_to_linked_account``
            and ``private_memories_deleted`` (rows tombstoned, any author).
        """
        from models.memory import Memory
        from services.connector_contexts import connector_write_targets_among
        from services.context_routing import resolve_collection_name
        from services.context_service import MEMBER_REMOVAL_ACTOR
        from services.deferred_point_deletes import queue_point_deletes
        from services.erasure_details import locked_ids
        from services.identity_link_service import (
            linked_user_ids,
            predict_private_context_takeovers,
        )
        from services.operation_history_writer import record_operation
        from utils.datetime import utcnow

        created = list(
            (
                await self.db.execute(
                    select(Context)
                    .where(Context.workspace_id == workspace_id, Context.created_by == user_id)
                    .order_by(Context.id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            ).scalars()
        )
        private_live = [c for c in created if c.is_private and c.deleted_at is None]
        targets = await connector_write_targets_among(self.db, [c.id for c in private_live])
        private_live = [c for c in private_live if c.id not in targets]
        takeovers = await predict_private_context_takeovers(self.db, user_id, private_live)
        doomed = [c for c in private_live if c.id not in takeovers]
        doomed_ids = [c.id for c in doomed]
        same_person = await linked_user_ids(self.db, user_id)

        # One id-ordered memory phase: the doomed contexts' rows and every
        # row of the member here (the later transfer rewrites those).
        await self.db.execute(
            locked_ids(
                Memory,
                lambda m: (
                    m.workspace_id == workspace_id,
                    or_(m.user_id == user_id, m.context_id.in_(doomed_ids)),
                ),
            )
        )

        def in_others_private(m: Any) -> tuple[ColumnElement[bool], ...]:
            return (
                m.workspace_id == workspace_id,
                m.user_id == user_id,
                m.deleted_at.is_(None),
                m.context_id.in_(
                    select(Context.id).where(
                        Context.workspace_id == workspace_id,
                        Context.is_private.is_(True),
                        Context.created_by.not_in(same_person),
                        Context.id.not_in(connector_write_target_ids()),
                    )
                ),
            )

        deleted_at = utcnow()
        elsewhere = (
            await self.db.execute(
                update(Memory)
                .where(Memory.id.in_(locked_ids(Memory, in_others_private)))
                .values(deleted_at=deleted_at, deleted_by=MEMBER_REMOVAL_ACTOR)
                .returning(Memory.id, Memory.summary_embedding_id, Memory.context_id)
                .execution_options(synchronize_session=False)
            )
        ).all()
        if elsewhere:
            collections = {
                ctx: await resolve_collection_name(self.db, ctx)
                for ctx in {row.context_id for row in elsewhere}
            }
            await queue_point_deletes(
                self.db,
                [
                    (row.id, row.summary_embedding_id or row.id, collections[row.context_id])
                    for row in elsewhere
                ],
            )
            per_context: dict[UUID, int] = {}
            for row in elsewhere:
                per_context[row.context_id] = per_context.get(row.context_id, 0) + 1
            for context_id, count in per_context.items():
                record_operation(
                    self.db,
                    operation="memory.deleted",
                    actor_user_id=None,
                    surface="system",
                    workspace_id=workspace_id,
                    context_id=context_id,
                    count=count,
                    at=deleted_at,
                )

        for context in private_live:
            if context.id in takeovers:
                context.created_by = takeovers[context.id]
        memories_deleted = len(elsewhere)
        for context in doomed:
            memories_deleted += await context_service.delete_context_as_system(
                context, actor=MEMBER_REMOVAL_ACTOR
            )
        await self.db.flush()

        logger.info(
            "member_private_contexts_deleted",
            workspace_id=str(workspace_id),
            user_id=user_id,
            private_contexts_deleted=len(doomed),
            private_contexts_to_linked_account=len(takeovers),
            private_memories_deleted=memories_deleted,
        )
        return {
            "private_contexts_deleted": len(doomed),
            "private_contexts_to_linked_account": len(takeovers),
            "private_memories_deleted": memories_deleted,
        }

    async def cleanup_member_memories(
        self, workspace_id: UUID, user_id: str, owner_id: str | None = None
    ) -> dict[str, Any]:
        """Transfer member's memories in shared contexts to workspace owner.

        Issue #275 Critical: Organizational knowledge should not be lost when member leaves.
        Issue #275 DRY: Uses common _transfer_ownership() pattern.

        Only the rows in a shared context (or a connector's write target), and
        the ones with no context, move. A row in a private context never
        passes to the owner: ``delete_member_private_contexts`` (run first)
        deleted the member's private contexts and the member's rows in other
        people's private contexts. A stored conversation turn never moves
        (a deleted one can sit in a context made shared, or a connector's
        write target, later): it stays the member's until it is erased.

        Pattern: Simple model with workspace_id field.

        Args:
            workspace_id: Workspace ID
            user_id: User ID being removed
            owner_id: Optional workspace owner ID (N+1 optimization)

        Returns:
            Dict with transfer stats
        """
        from models.memory import Memory, not_turn_row_predicate

        # Get owner if not provided (fallback for single member removal)
        if owner_id is None:
            owner_id = await self._get_workspace_owner(workspace_id)

        moves = and_(
            or_(Memory.context_id.is_(None), _moves_to_owner(Memory.context_id, workspace_id)),
            not_turn_row_predicate(),
        )
        # #3288: the texts only ``user_id`` attributes to the member stay theirs.
        from services.memory_origin import keep_writer_on_transfer

        await keep_writer_on_transfer(self.db, user_id, Memory.workspace_id == workspace_id, moves)

        # Transfer memories using common pattern
        memories_transferred = await self._transfer_ownership(
            model_class=Memory,
            workspace_id=workspace_id,
            user_id=user_id,
            owner_id=owner_id,
            filter_field="user_id",
            entity_name="memories",
            only=moves,
        )

        # Clear deleted_by references (orphaned audit trail)
        await self.db.execute(
            update(Memory)
            .where(
                and_(
                    Memory.workspace_id == workspace_id,
                    Memory.deleted_by == user_id,
                )
            )
            .values(deleted_by=None)
        )

        return {
            "memories_transferred": memories_transferred,
            "new_owner": owner_id,
        }

    async def cleanup_member_contexts(
        self, workspace_id: UUID, user_id: str, owner_id: str | None = None
    ) -> dict[str, Any]:
        """Transfer the member's shared contexts to workspace owner.

        Issue #275 Critical: Context ownership should be transferred when member leaves.
        Issue #275 DRY: Uses common _transfer_ownership() pattern.

        Shared contexts (live or deleted) and connector write targets move. A
        private context the member created never does: the live ones were
        deleted by ``delete_member_private_contexts`` (or passed to a linked
        account of the same person), the deleted ones keep their creator.

        Pattern: Simple model with workspace_id field.

        Args:
            workspace_id: Workspace ID
            user_id: User ID being removed
            owner_id: Optional workspace owner ID (N+1 optimization)

        Returns:
            Dict with transfer stats
        """
        # Get owner if not provided (fallback for single member removal)
        if owner_id is None:
            owner_id = await self._get_workspace_owner(workspace_id)

        # Transfer contexts using common pattern
        contexts_transferred = await self._transfer_ownership(
            model_class=Context,
            workspace_id=workspace_id,
            user_id=user_id,
            owner_id=owner_id,
            filter_field="created_by",
            entity_name="contexts",
            only=_moves_to_owner(Context.id, workspace_id),
        )

        return {
            "contexts_transferred": contexts_transferred,
            "new_owner": owner_id,
        }

    async def cleanup_member_resource_tokens(
        self, workspace_id: UUID, user_id: str, owner_id: str | None = None
    ) -> dict[str, Any]:
        """Transfer resource token ownership to workspace owner.

        Issue #275 Critical: Resource tokens should remain active when member leaves.
        Issue #275 Security: Filter by workspace via Context.resource_id relationship.

        Pattern: Special case - NO direct workspace_id field.
        Cannot use _transfer_ownership() due to indirect workspace relationship.

        ResourceToken relationship chain:
        ResourceToken.resource_id → Context.resource_id → Context.workspace_id

        Args:
            workspace_id: Workspace ID
            user_id: User ID being removed
            owner_id: Optional workspace owner ID (N+1 optimization)

        Returns:
            Dict with transfer stats
        """
        from models.resource import ResourceToken

        # Get owner if not provided (fallback for single member removal)
        if owner_id is None:
            owner_id = await self._get_workspace_owner(workspace_id)

        # SECURITY: Get resource_ids via Context to enforce workspace boundary
        # Cannot filter ResourceToken.workspace_id (field doesn't exist)
        # Live contexts only: a deleted context's tokens (revoked when it was
        # deleted, ``delete_member_private_contexts`` included) never pass to
        # the owner.
        resource_ids_result = await self.db.execute(
            select(Context.resource_id)
            .where(
                and_(
                    Context.workspace_id == workspace_id,
                    Context.resource_id.is_not(None),
                    Context.deleted_at.is_(None),
                )
            )
            .distinct()
        )
        resource_ids = [row[0] for row in resource_ids_result.all()]

        # Transfer resource tokens only for this workspace's resource_ids
        if resource_ids:
            result = cast(
                CursorResult[Any],
                await self.db.execute(
                    update(ResourceToken)
                    .where(
                        and_(
                            ResourceToken.created_by == user_id,
                            ResourceToken.resource_id.in_(resource_ids),  # ✅ Workspace boundary
                        )
                    )
                    .values(created_by=owner_id)
                ),
            )
            count = result.rowcount
        else:
            count = 0

        logger.info(
            "resource_tokens_transferred_to_owner",
            workspace_id=str(workspace_id),
            from_user=user_id,
            to_owner=owner_id,
            count=count,
            resource_ids_count=len(resource_ids),
        )

        return {"resource_tokens_transferred": count}

    async def cleanup_member_invitations(self, workspace_id: UUID, user_id: str) -> dict[str, Any]:
        """Delete workspace invitations sent by the removed member.

        Issue #275 Critical: Orphaned invitations should be cleaned up.

        Args:
            workspace_id: Workspace ID
            user_id: User ID being removed

        Returns:
            Dict with cleanup stats:
                - invitations_deleted: int
        """
        from models.auth import WorkspaceInvitation

        # Delete invitations created by this member (pending only)
        result = cast(
            CursorResult[Any],
            await self.db.execute(
                delete(WorkspaceInvitation).where(
                    and_(
                        WorkspaceInvitation.workspace_id == workspace_id,
                        WorkspaceInvitation.invited_by == user_id,
                        WorkspaceInvitation.accepted_at.is_(None),  # Pending invitations only
                    )
                )
            ),
        )

        logger.info(
            "member_invitations_deleted",
            workspace_id=str(workspace_id),
            user_id=user_id,
            invitations_deleted=result.rowcount,
        )

        return {"invitations_deleted": result.rowcount}

    def _serialize_api_key(
        self,
        api_key: APIKey,
        show_secret: bool,
        default_context_name: str | None = None,
    ) -> dict[str, Any]:
        """Serialize API key with zero-knowledge enforcement.

        Migration 035: Decrypt plaintext_encrypted if visible + owner.

        Args:
            api_key: APIKey instance
            show_secret: Whether to include plaintext key (owner only)
            default_context_name: The readable name of the key's default
                context (#2188), ``None`` when unset or unreadable.

        Returns:
            Serialized API key dict
        """

        # Check visibility: not hidden AND (no expiration OR not expired yet)
        is_visible = api_key.hidden_at is None and (
            api_key.visibility_expires_at is None or api_key.visibility_expires_at > utcnow()
        )

        # Plaintext key: Decrypt if visible + owner
        plaintext_key = None
        if show_secret and is_visible and api_key.plaintext_encrypted:
            try:
                from utils.encryption import get_encryptor

                plaintext_key = get_encryptor().decrypt(api_key.plaintext_encrypted)
            except Exception as e:
                logger.error(
                    "api_key_decryption_failed",
                    key_id=api_key.id,
                    public_id=api_key.public_id,
                    error=str(e),
                )

        return {
            "id": api_key.public_id,
            "name": api_key.name,
            "key_prefix": api_key.key_prefix,
            "plaintext_key": plaintext_key,
            "is_visible": is_visible,
            "visibility_expires_at": to_utc_iso(api_key.visibility_expires_at),
            "created_at": to_utc_iso(api_key.created_at),
            "last_used_at": to_utc_iso(api_key.last_used_at),
            "revoked_at": to_utc_iso(api_key.revoked_at),
            "expires_at": to_utc_iso(api_key.expires_at),  # #1165: surface owner-set expiry
            "bound_context_id": (
                str(api_key.bound_context_id) if api_key.bound_context_id else None
            ),
            # #2188: the MCP default context and the agent-bound marker.
            "default_context_id": (
                str(api_key.default_context_id) if api_key.default_context_id else None
            ),
            "default_context_name": default_context_name,
            "agent_id": str(api_key.agent_id) if api_key.agent_id else None,
            # #2299: the connector link classifies connector keys, not the name.
            "connector_id": str(api_key.connector_id) if api_key.connector_id else None,
            # Issued by someone other than its holder: never reaches the
            # holder's private contexts.
            "issued_by_other": getattr(api_key, "issued_by_user_id", None) is not None,
        }
