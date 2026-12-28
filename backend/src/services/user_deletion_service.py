"""Shared administrative/CLI deletion, preserving explicitly transferred data.

The caller owns the transaction. Validate every successor before changing any
ownership; lock users, identity links, workspaces, contexts, then memories.

A private context is readable by its creator (and the accounts linked to it)
only. One nobody else wrote in is the creator's own: it is never handed to a
successor the admin picks, and is deleted with the user, files included (the
admin delete has always removed what it does not hand over; account erasure
deletes every private context of the person that no linked account takes,
others' rows included). Before that, a
linked account that wrote in a private context takes it over
(``hand_over_private_contexts``, #1784). A private context someone else wrote
in that the hand-over did not take (no eligible linked author, or the context
is soft-deleted) keeps another account's data, so it takes a successor like
a shared context: the API requires one, the CLI hands it to the surviving
workspace owner (#2417). A connector's write target (connectors create theirs
private; it is the workspace's, and the hand-over never takes one, #2422)
goes to the workspace's owner on both paths, who also takes the connector's
key: on the API path the successor picked for a workspace the user owns, the
current owner elsewhere; it takes no selection (#2420, the rule account
erasure applies).

A soft-deleted workspace the user owns goes with the user on both paths
(#2406): its owner already deleted it, so it is never handed to a successor.
It is hard-deleted like a live workspace only the user is in (the CLI's
#2372 cascade): its contexts and their files first (their memories cascade
from the contexts), its memories with no context, then the workspace row,
whose foreign keys cascade to its keys, members, invitations and file rows
(the #2395 trigger queues the stored objects). One
``workspace_purged`` audit row per hard-deleted workspace commits with it.
Its vector points went when it was soft-deleted; ``sweep_orphan_vectors``
removes any that call left (``finish_user_deletion`` deletes the points of
the other contexts deleted here after the commit).
"""

from dataclasses import dataclass, field
from typing import Any, cast
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import ColumnElement, Select, and_, delete, func, or_, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from auth.workspace_roles import WORKSPACE_ROLE_WEIGHTS, WorkspaceRole, reaches_context
from models.auth import (
    APIKey,
    AuditLog,
    Context,
    ContextMember,
    OAuth2Client,
    User,
    Workspace,
    WorkspaceMember,
)
from models.memory import Memory
from models.memory_write_receipt import MemoryWriteReceipt
from models.signup_gate import SignupAllowlistEntry
from services.billing_contract import ensure_no_billing_contract, workspaces_under_contract
from services.connector_contexts import (
    connector_write_target_ids,
    connector_write_targets_among,
)
from services.connector_key_ownership import settle_departing_credentials
from services.erasure_details import locked_ids
from services.file_storage_service import FileStorageService
from services.identity_link_service import (
    hand_over_private_contexts,
    lock_identity_links,
    predict_private_context_takeovers,
)
from services.memory_source import delete_orphaned_sources
from services.workspace_ownership_service import WorkspaceOwnershipService
from utils.logger import get_logger

logger = get_logger(__name__)

WORKSPACE_PURGED_ACTION = "workspace_purged"

PRIVATE_CONTEXT_NOT_TRANSFERABLE = (
    "A private context nobody else wrote in cannot be transferred: it is deleted with the user"
)
PRIVATE_CONTEXT_HANDED_OVER = (
    "A private context a linked account wrote in cannot be transferred: that account takes it over"
)
CONNECTOR_CONTEXT_FOLLOWS_OWNER = (
    "A connector's write target goes to the workspace owner; it takes no successor selection"
)
OWNERSHIP_TRANSFER_REQUIRED = "Ownership transfer required"
SELECTIONS_NO_LONGER_MATCH = "Transfer selections no longer match the user's resources"
WORKSPACE_DELETE_AND_TRANSFER = (
    "A workspace is either handed over or deleted with the user, not both"
)
WORKSPACE_HAS_OTHER_MEMBERS = "Workspace has other members; pick a successor instead"


def _contextless_in(m: Any, workspaces: list[UUID] | Select[Any] | Any) -> ColumnElement[bool]:
    """``m`` is a memory row with no context in one of ``workspaces`` (a list
    of ids, a select of them, or a workspace id column to correlate with): no
    foreign key takes it with its workspace. Account erasure deletes the same
    rows of the workspaces it removes (#2445)."""
    in_workspace = (
        m.workspace_id.in_(workspaces)
        if isinstance(workspaces, list | Select)
        else m.workspace_id == workspaces
    )
    return and_(in_workspace, m.context_id.is_(None))


def _personal(c: Any, user_id: str) -> ColumnElement[bool]:
    """``c`` is a private context of ``user_id``'s own: created by it, written
    in by nobody else, and no connector's write target (that one is the
    workspace's whatever its privacy flag, ``services.connector_contexts``).
    Such a context goes with the user; every other one it created takes a
    successor.

    "Written in by nobody else" counts another account's rows live or
    soft-deleted: deleting the context would cascade over a row its author
    can still restore. (The hand-over takes a context for a linked account
    with live rows; one with only soft-deleted ones takes a successor.)
    """
    # A fresh alias: the enclosing query may already select from memories,
    # and auto-correlation would otherwise empty this FROM.
    memory = aliased(Memory)
    others_wrote = (
        select(memory.id).where(memory.context_id == c.id, memory.user_id != user_id).exists()
    )
    return and_(
        c.created_by == user_id,
        c.is_private.is_(True),
        c.id.not_in(connector_write_target_ids()),
        ~others_wrote,
    )


@dataclass(frozen=True)
class PurgedWorkspace:
    """A workspace hard-deleted with its owner, and how much went with it
    (every context and memory row in it, soft-deleted ones included)."""

    id: UUID
    name: str
    soft_deleted: bool
    contexts: int
    memories: int

    def summary(self) -> dict[str, Any]:
        """The API response entry (#2406)."""
        return {
            "id": str(self.id),
            "name": self.name,
            "contexts": self.contexts,
            "memories": self.memories,
        }


@dataclass
class UserDeletionResult:
    """Committed by the caller; storage release, vector cleanup and email
    follow that commit."""

    memories: int = 0
    api_keys: int = 0
    # #2352 / #2373 (``settle_departing_credentials``), in the workspaces
    # someone else owns: connector keys re-owned, live agent keys deleted (of
    # ``api_keys``), agents suspended, agents re-owned.
    connector_api_keys: int = 0
    agent_api_keys: int = 0
    agents_suspended: int = 0
    agents_reowned: int = 0
    # #2930: the share keys the user created, deleted with its API keys.
    share_keys: int = 0
    # Other members' keys bound to the contexts deleted here (not of
    # ``api_keys``, the user's own).
    bound_api_keys: int = 0
    contexts: int = 0
    released_bytes: dict[UUID, int] = field(default_factory=dict)
    purged_workspaces: list[PurgedWorkspace] = field(default_factory=list)
    # (workspace_id, context_id) of every context deleted, for the points.
    deleted_contexts: list[tuple[UUID, UUID]] = field(default_factory=list)


async def workspace_purge_counts(
    db: AsyncSession, *where: ColumnElement[bool]
) -> list[PurgedWorkspace]:
    """The workspaces matching ``where``, with their context and memory counts."""
    contexts = (
        select(func.count(Context.id))
        .where(Context.workspace_id == Workspace.id)
        .correlate(Workspace)
        .scalar_subquery()
    )
    memory = aliased(Memory)
    context = aliased(Context)
    # What the purge deletes: the memories of the workspace's contexts
    # (whatever their own workspace_id says) and its context-less ones. Two
    # counts, each correlated to the outer ``workspaces`` row and each able
    # to use an index. (A select nested inside one of them would need its own
    # ``.correlate(Workspace)``; without it ``workspaces`` joins its FROM and
    # every workspace's contexts match.)
    in_contexts = (
        select(func.count(memory.id))
        .join(context, context.id == memory.context_id)
        .where(context.workspace_id == Workspace.id)
        .correlate(Workspace)
        .scalar_subquery()
    )
    contextless = (
        select(func.count(memory.id))
        .where(_contextless_in(memory, Workspace.id))
        .correlate(Workspace)
        .scalar_subquery()
    )
    memories = in_contexts + contextless
    rows = await db.execute(
        select(Workspace.id, Workspace.name, Workspace.deleted_at, contexts, memories)
        .where(*where)
        .order_by(Workspace.id)
    )
    return [
        PurgedWorkspace(ws_id, name, deleted_at is not None, n_contexts, n_memories)
        for ws_id, name, deleted_at, n_contexts, n_memories in rows.all()
    ]


async def soft_deleted_owned_workspaces(db: AsyncSession, user_id: str) -> list[PurgedWorkspace]:
    """The soft-deleted workspaces ``user_id`` owns: deleting the user
    hard-deletes them (#2406)."""
    return await workspace_purge_counts(
        db, Workspace.owner_user_id == user_id, Workspace.deleted_at.is_not(None)
    )


async def lock_deletion_users(db: AsyncSession, user_id: str) -> set[str]:
    """Lock the subject and existing context successors before any child rows."""
    owners = (
        select(Workspace.owner_user_id)
        .join(Context, Context.workspace_id == Workspace.id)
        .where(Context.created_by == user_id)
    )
    locked = set(
        (
            await db.execute(
                select(User.user_id)
                .where(or_(User.user_id == user_id, User.user_id.in_(owners)))
                .order_by(User.user_id)
                .with_for_update()
            )
        ).scalars()
    )
    await lock_identity_links(db)
    current_owners = set((await db.execute(owners)).scalars())
    if user_id not in locked or not current_owners <= locked:
        raise HTTPException(409, "Context ownership changed; retry deletion")
    return locked


def deletion_users(
    user_id: str,
    *,
    workspace_transfers: dict[UUID, str],
    context_transfers: dict[UUID, str],
) -> ColumnElement[bool]:
    """The ``users`` rows an admin deletion of ``user_id`` locks.

    The subject, the successors the request names and the owners the
    subject's connector write targets go to (#2420). ``transfer_user_ownership``
    locks them ``FOR UPDATE``; ``DELETE /admin/users/{id}`` passes the same
    rows to ``SystemAdminService.can_delete_admin`` first (#2855), so the
    transaction's first lock statement takes all of them, in ``user_id``
    order, with the admin rows.

    That first statement takes them ``FOR NO KEY UPDATE``, and the transfer
    then strengthens them to ``FOR UPDATE``. A ``FOR KEY SHARE`` (a row
    inserted that references the user) does not conflict with the first and
    is granted in between; the strengthening waits for it. If the holder's
    transaction then updates the same ``users`` row, it waits on the
    deletion in turn: PostgreSQL ends one of the two with a deadlock error
    (40P01), and the route answers it with its 409 "retry deletion".
    """
    successors = set(workspace_transfers.values()) | set(context_transfers.values())
    # The owners the user's connector write targets go to (#2420) are locked
    # with the successors: none can then be deleted or hand its workspace on
    # (an ownership transfer takes FOR KEY SHARE on the owner's row) before
    # this commits. Checked against the owners read in the transfer.
    target_owners = (
        select(Workspace.owner_user_id)
        .join(Context, Context.workspace_id == Workspace.id)
        .where(Context.created_by == user_id, Context.id.in_(connector_write_target_ids()))
    )
    return or_(User.user_id.in_(successors | {user_id}), User.user_id.in_(target_owners))


async def transfer_user_ownership(
    db: AsyncSession,
    user_id: str,
    *,
    workspace_transfers: dict[UUID, str],
    context_transfers: dict[UUID, str],
    actor_email: str,
    actor_user_id: str,
    delete_workspaces: frozenset[UUID] | set[UUID] = frozenset(),
) -> dict[UUID, str]:
    """Require an explicit successor for each owned workspace and shared context.

    Workspace selections also supply the default successor for contexts in that
    workspace. A context-specific selection overrides that default. A
    soft-deleted owned workspace is hard-deleted with the user (#2406): it and
    the contexts in it take no successor, and a selection naming one is
    refused as no longer matching. A private
    context of the user's own is not transferable (see the module docstring); a
    selection naming one is refused. A connector's write target goes to its
    workspace's owner once the workspace transfers are applied (the successor
    picked for a workspace the user owns), with the connector's key; a
    selection naming one is refused (#2420). An owned workspace under a running
    subscription refuses the whole deletion (``BILLING-005``): the subscription
    is the user's, so it ends first, as account erasure and ``cli.delete_admin``
    require (#1940).

    ``delete_workspaces`` names live owned workspaces nobody else is in (the
    409 lists them with empty ``members``) that go with the user instead of
    to a successor (#2640): the caller passes them to ``delete_user_rows`` as
    ``delete_workspace_ids``, which purges them like a soft-deleted owned
    workspace, everything in them included. The billing refusal comes first;
    then an id also in ``workspace_transfers`` is refused, one that is not a
    live owned workspace no longer matches, and one with another member is
    refused. The contexts in them take no successor (a selection naming one
    no longer matches). The member check runs under the workspace row locks
    taken here, which a member add (``WorkspaceService.add_member``, an
    accepted invitation) takes first, so nobody joins before the commit.

    A missing selection raises 409 with :func:`_transfer_required`'s body,
    which also carries what the admin's successor picker shows.
    """
    successors = set(workspace_transfers.values()) | set(context_transfers.values())
    # ``deletion_users``: the subject, the successors and the connector
    # write targets' owners (#2420). On the admin route this strengthens
    # rows already held ``FOR NO KEY UPDATE`` (see ``deletion_users``).
    users = set(
        (
            await db.execute(
                select(User.user_id)
                .where(
                    deletion_users(
                        user_id,
                        workspace_transfers=workspace_transfers,
                        context_transfers=context_transfers,
                    )
                )
                .order_by(User.user_id)
                .with_for_update()
            )
        ).scalars()
    )
    if user_id not in users:
        raise HTTPException(404, "User not found")
    if user_id in successors or not successors <= users:
        raise HTTPException(409, "Transfer targets must be surviving users")
    await lock_identity_links(db)
    workspaces = list(
        (
            await db.execute(
                select(Workspace)
                .where(Workspace.owner_user_id == user_id, Workspace.deleted_at.is_(None))
                .order_by(Workspace.id)
                .with_for_update(nowait=True)
                .execution_options(populate_existing=True)
            )
        ).scalars()
    )
    ensure_no_billing_contract(workspaces)
    if delete_workspaces & workspace_transfers.keys():
        raise HTTPException(409, WORKSPACE_DELETE_AND_TRANSFER)
    if delete_workspaces - {w.id for w in workspaces}:
        raise HTTPException(409, SELECTIONS_NO_LONGER_MATCH)
    if delete_workspaces:
        other_member = await db.scalar(
            select(WorkspaceMember.id)
            .where(
                WorkspaceMember.workspace_id.in_(delete_workspaces),
                WorkspaceMember.user_id != user_id,
            )
            .limit(1)
        )
        if other_member is not None:
            raise HTTPException(409, WORKSPACE_HAS_OTHER_MEMBERS)
    # The soft-deleted ones go with the user, everything in them included
    # (``delete_user_rows`` locks them). With the live ones locked, none can
    # join this set before that.
    purged = set(
        (
            await db.execute(
                select(Workspace.id).where(
                    Workspace.owner_user_id == user_id, Workspace.deleted_at.is_not(None)
                )
            )
        ).scalars()
    )
    created = list(
        (
            await db.execute(
                select(Context)
                .where(Context.created_by == user_id)
                .order_by(Context.id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalars()
    )
    # #1784 decides first which private contexts a linked account takes over
    # (``delete_user_rows`` applies it after this validation, under the memory
    # locks); of the rest, one of the user's own goes with it and everything
    # else needs a successor. Read-only here: the common 409 must not lock or
    # write more than the rows above.
    # Contexts in a workspace deleted with the user take no successor either.
    created = [
        c
        for c in created
        if c.workspace_id not in purged and c.workspace_id not in delete_workspaces
    ]
    taken = await predict_private_context_takeovers(db, user_id, created)
    personal = set(
        (await db.execute(select(Context.id).where(_personal(Context, user_id)))).scalars()
    ) - set(taken)
    if context_transfers.keys() & taken.keys():
        raise HTTPException(409, PRIVATE_CONTEXT_HANDED_OVER)
    if context_transfers.keys() & personal:
        raise HTTPException(409, PRIVATE_CONTEXT_NOT_TRANSFERABLE)
    contexts = [c for c in created if c.id not in taken and c.id not in personal]
    # A connector's write target goes to its workspace's owner (#2420), no
    # selection taken: the successor picked for a workspace the user owns
    # (``None`` here), the current owner elsewhere. The apply step hands over
    # exactly these, whatever happens to the connector meanwhile.
    fixed = await connector_write_targets_among(db, [c.id for c in contexts])
    if context_transfers.keys() & fixed:
        raise HTTPException(409, CONNECTOR_CONTEXT_FOLLOWS_OWNER)
    owned = {w.id for w in workspaces}
    fixed_contexts = [c for c in contexts if c.id in fixed]
    owners = dict(
        (
            await db.execute(
                select(Workspace.id, Workspace.owner_user_id).where(
                    Workspace.id.in_({c.workspace_id for c in fixed_contexts} - owned)
                )
            )
        ).all()
    )
    fixed_successors = {
        c.id: None if c.workspace_id in owned else owners.get(c.workspace_id)
        for c in fixed_contexts
    }
    if not set(owners.values()) <= users:
        # An owner changed (or was deleted) before the lock above.
        raise HTTPException(409, "Context ownership changed; retry deletion")
    context_ids = {c.id for c in contexts}
    # A workspace selection is the default for the contexts created there, so
    # one naming any workspace the user created in is well-formed, even when
    # nothing there needs a successor any more.
    workspace_ids = {w.id for w in workspaces} | {c.workspace_id for c in created}
    if set(context_transfers) - context_ids or set(workspace_transfers) - workspace_ids:
        raise HTTPException(409, SELECTIONS_NO_LONGER_MATCH)
    selectable = [c for c in contexts if c.id not in fixed]
    missing_ws = [
        w.id
        for w in workspaces
        if w.id not in workspace_transfers and w.id not in delete_workspaces
    ]
    missing_ctx = [
        c
        for c in selectable
        if c.id not in context_transfers and c.workspace_id not in workspace_transfers
    ]
    if missing_ws or missing_ctx:
        raise HTTPException(
            409,
            await _transfer_required(
                db,
                user_id,
                missing_ws=missing_ws,
                missing_ctx=missing_ctx,
                fixed=fixed_contexts,
                fixed_successors=fixed_successors,
            ),
        )
    members = {
        (m.workspace_id, m.user_id): m
        for m in (
            await db.execute(
                select(WorkspaceMember)
                .where(
                    WorkspaceMember.user_id.in_(successors),
                    WorkspaceMember.workspace_id.in_(workspace_ids),
                )
                .order_by(WorkspaceMember.id)
                .with_for_update()
            )
        ).scalars()
    }
    kept = [w for w in workspaces if w.id not in delete_workspaces]
    for workspace in kept:
        if (workspace.id, workspace_transfers[workspace.id]) not in members:
            raise HTTPException(409, "Workspace successor must be an existing member")
    for context in selectable:
        successor = context_transfers.get(context.id) or workspace_transfers[context.workspace_id]
        member = members.get((context.workspace_id, successor))
        becoming_owner = workspace_transfers.get(context.workspace_id) == successor and any(
            w.id == context.workspace_id for w in workspaces
        )
        if member is None or (
            not becoming_owner
            and (
                member.role == WorkspaceRole.VIEWER
                or not reaches_context(member.role, member.allowed_context_ids, context.id)
            )
        ):
            raise HTTPException(409, "Context successor must have workspace/context access")

    # Validation finished. Keep all transfers in the deletion transaction.
    changed: dict[UUID, str] = {}
    for workspace in kept:
        successor = workspace_transfers[workspace.id]
        await WorkspaceOwnershipService(db).transfer_ownership(
            workspace_id=workspace.id,
            current_owner_id=user_id,
            target_user_id=successor,
            performed_by_email=actor_email,
            performed_by_user_id=actor_user_id,
            commit=False,
            # #2918: admin deletion transfers are exempt from the slot check.
            check_recipient_slots=False,
        )
        changed[workspace.id] = successor
    # #3091: a hand-over to another person turns store_turns off where it is on.
    from services.turn_store import turn_off_for_handover

    for context in selectable:
        context.created_by = (
            context_transfers.get(context.id) or workspace_transfers[context.workspace_id]
        )
        await turn_off_for_handover(db, context)
    # The owner the connector's key goes to in ``delete_user_rows``: locked
    # above, so the same one.
    for context in fixed_contexts:
        context.created_by = (
            fixed_successors[context.id] or workspace_transfers[context.workspace_id]
        )
        # A connector target cannot store turns; kept so no hand-over is unguarded.
        await turn_off_for_handover(db, context)
    await db.flush()
    return changed


def _member_order(row: Any) -> tuple[int, str, str]:
    """Owner first, then admins, members, viewers; by name within a role."""
    return (-WORKSPACE_ROLE_WEIGHTS.get(row.role, 0), (row.name or "").lower(), row.email or "")


async def _transfer_required(
    db: AsyncSession,
    user_id: str,
    *,
    missing_ws: list[UUID],
    missing_ctx: list[Context],
    fixed: list[Context],
    fixed_successors: dict[UUID, str | None],
) -> dict[str, Any]:
    """The 409 "Ownership transfer required" body (#2372, #2420).

    ``workspace_ids`` / ``context_ids`` are the resources still lacking a
    successor (the CLI and older clients read only these). The rest is what
    the admin's successor picker shows:

    * ``workspaces``: each workspace in ``workspace_ids`` or holding a listed
      context, with its ``owner_user_id`` and its ``members`` (``user_id``,
      ``name``, ``email``, ``role``; the user being deleted left out);
    * ``contexts``: each context in ``context_ids`` with its
      ``candidate_user_ids``: the members the validation accepts as an
      explicit pick (not a viewer, and the context is open to them). The
      successor picked for its workspace, where the user owns it, is accepted
      too: it becomes the owner;
    * ``owner_fixed_contexts``: the connector write targets, which take no
      selection, with the ``successor_user_id`` they go to: the workspace's
      owner, or ``None`` where that is the successor picked for a workspace the
      user owns.

    Read-only, under the locks the caller already holds.
    """
    ws_ids = sorted({*missing_ws, *(c.workspace_id for c in (*missing_ctx, *fixed))})
    rows = (
        await db.execute(
            select(Workspace.id, Workspace.name, Workspace.owner_user_id)
            .where(Workspace.id.in_(ws_ids))
            .order_by(Workspace.id)
        )
    ).all()
    members: dict[UUID, list[Any]] = {ws_id: [] for ws_id in ws_ids}
    for row in (
        await db.execute(
            select(
                WorkspaceMember.workspace_id,
                WorkspaceMember.user_id,
                WorkspaceMember.role,
                WorkspaceMember.allowed_context_ids,
                User.name,
                User.email,
            )
            .join(User, User.user_id == WorkspaceMember.user_id)
            .where(WorkspaceMember.workspace_id.in_(ws_ids), WorkspaceMember.user_id != user_id)
        )
    ).all():
        members[row.workspace_id].append(row)
    for listed in members.values():
        listed.sort(key=_member_order)

    def context_entry(c: Context) -> dict[str, Any]:
        return {
            "id": str(c.id),
            "name": c.name,
            "display_name": c.display_name,
            "workspace_id": str(c.workspace_id),
        }

    return {
        "message": OWNERSHIP_TRANSFER_REQUIRED,
        "workspace_ids": [str(ws_id) for ws_id in missing_ws],
        "context_ids": [str(c.id) for c in missing_ctx],
        "workspaces": [
            {
                "id": str(ws_id),
                "name": name,
                "owner_user_id": owner,
                "members": [
                    {"user_id": m.user_id, "name": m.name, "email": m.email, "role": m.role}
                    for m in members[ws_id]
                ],
            }
            for ws_id, name, owner in rows
        ],
        "contexts": [
            {
                **context_entry(c),
                "is_private": c.is_private,
                "candidate_user_ids": [
                    m.user_id
                    for m in members[c.workspace_id]
                    if m.role != WorkspaceRole.VIEWER
                    and reaches_context(m.role, m.allowed_context_ids, c.id)
                ],
            }
            for c in missing_ctx
        ],
        "owner_fixed_contexts": [
            {**context_entry(c), "successor_user_id": fixed_successors[c.id]} for c in fixed
        ],
    }


async def clear_allowlist_inviter(db: AsyncSession, user_id: str) -> int:
    """Clear ``user_id`` from ``signup_allowlist.added_by_user_id`` (#2814).

    The column names who added a row: the admin who allowlisted someone, or
    the user whose closed-beta invite link was redeemed. It has no foreign key,
    so every path that removes a ``users`` row calls this in the same
    transaction, after the row is locked: account erasure, the admin user
    delete and the ``delete_admin`` CLI (both through ``delete_user_rows``),
    the paths that clear ``users.admitted_by_user_id`` (#2803,
    ``clear_invitees_nowait``).
    The rows stay (each still admits the person it names); rows added by
    someone else keep their value. Returns the number of rows cleared.
    """
    result = cast(
        CursorResult[Any],
        await db.execute(
            update(SignupAllowlistEntry)
            .where(SignupAllowlistEntry.added_by_user_id == user_id)
            .values(added_by_user_id=None)
            .execution_options(synchronize_session=False)
        ),
    )
    return result.rowcount or 0


async def clear_registration_client_actor(db: AsyncSession, user_id: str) -> int:
    """Clear ``user_id`` from the registration allowlist's actor columns (#3298).

    ``oauth_registration_clients.created_by`` / ``updated_by`` name the admin
    who wrote an entry. They have no foreign key, so the paths that remove a
    ``users`` row call this in the same transaction, as
    ``clear_allowlist_inviter``. The entries stay and keep admitting their
    clients. The rows are locked in id order first, so two admins' removals
    never wait on each other in a cycle. Returns the number of rows cleared.
    """
    from models.oauth_registration_client import OAuthRegistrationClient as Entry

    rows = (
        select(Entry.id)
        .where(or_(Entry.created_by == user_id, Entry.updated_by == user_id))
        .order_by(Entry.id)
        .with_for_update()
    )
    result = cast(
        CursorResult[Any],
        await db.execute(
            update(Entry)
            .where(Entry.id.in_(rows))
            .values(
                created_by=func.nullif(Entry.created_by, user_id),
                updated_by=func.nullif(Entry.updated_by, user_id),
            )
            .execution_options(synchronize_session=False)
        ),
    )
    return result.rowcount or 0


async def clear_invitees_nowait(db: AsyncSession, user_id: str) -> int:
    """Clear ``user_id`` from ``users.admitted_by_user_id`` without waiting
    (#2803). Returns the number of invitee rows cleared.

    Every path that deletes a ``users`` row calls this after it has locked
    that row ``FOR UPDATE``: account erasure (before step 2's identity-link
    lock) and ``delete_user_rows`` (the admin user delete and the
    ``delete_admin`` CLI). On the admin delete that is after
    ``transfer_user_ownership``'s locks, which is safe because this never
    waits. The foreign key's ``ON DELETE SET NULL`` would
    otherwise update the invitee rows at the final ``DELETE``, waiting on
    each one while the transaction holds the subject's row and everything
    after it. A transaction that locks two ``users`` rows in ``user_id``
    order (a referral redeem, a workspace delete) can hold an invitee's row
    and wait on the subject's: that wait closed a cycle (40P01). The rows
    are taken in ``user_id`` order ``FOR NO KEY UPDATE NOWAIT`` (a remember's
    ``FOR KEY SHARE`` does not conflict), so a held one raises 55P03 at once:
    the erasure reschedules, the admin delete answers 409, the CLI reports a
    lock conflict. No invitee can be added afterwards: a sign-up's foreign
    key takes ``FOR KEY SHARE`` on the inviter's row, which waits on the
    caller's ``FOR UPDATE``. The foreign key stays as the backstop.

    Raises:
        DBAPIError: 55P03 (lock_not_available) when an invitee row is held.
    """
    invitees = list(
        (
            await db.execute(
                select(User.user_id)
                .where(User.admitted_by_user_id == user_id)
                .order_by(User.user_id)
                .with_for_update(key_share=True, nowait=True)
            )
        ).scalars()
    )
    if not invitees:
        return 0
    await db.execute(
        update(User)
        .where(User.user_id.in_(invitees))
        .values(admitted_by_user_id=None)
        .execution_options(synchronize_session=False)
    )
    return len(invitees)


async def delete_user_rows(
    db: AsyncSession,
    user_id: str,
    *,
    delete_workspace_ids: list[UUID] | None = None,
    preserve_created_contexts: bool = False,
    actor_email: str = "cli@local",
    actor_user_id: str | None = None,
) -> UserDeletionResult:
    """Delete personal rows; preserve linked contexts and purge doomed files.

    Both entry points lock the subject before invoking this. No commit or external
    I/O is performed here. API callers have already transferred the shared contexts
    the user created; the CLI hands those in surviving workspaces to the workspace
    owner and deletes sole-owned workspaces. Both hard-delete the soft-deleted
    workspaces the user owns (#2406), and a private context of the user's own (see
    the module docstring) is deleted on both paths, with its files, wherever it is.

    Args:
        actor_email: The audit actor of each ``workspace_purged`` row.
        actor_user_id: Its user_id (default: the deleted user, as the CLI's
            ownership-transfer audit does).
    """
    workspace_ids: list[UUID] = sorted(set(delete_workspace_ids or []))

    def doomed(c: Any) -> tuple[ColumnElement[bool]]:
        """The contexts that go with the user: the private ones of its own
        (wherever they are: nobody could read one once its creator is gone),
        plus everything in the workspaces being deleted."""
        return (or_(_personal(c, user_id), c.workspace_id.in_(workspace_ids)),)

    await db.execute(select(User.user_id).where(User.user_id == user_id).with_for_update())
    # #2803: the accounts the user invited, NOWAIT, right after its own row
    # and before anything else: the final DELETE then has none to update.
    await clear_invitees_nowait(db, user_id)
    await lock_identity_links(db)
    # Block FK inserts of new contexts before collecting the cascade union.
    # NOWAIT also avoids workspace-delete -> user-preference lock crossings.
    # The live workspaces the user still owns are locked too, so none can be
    # soft-deleted (which takes the same row lock) after the read below: the
    # soft-deleted set read next is final.
    await db.execute(
        select(Workspace.id)
        .where(
            or_(
                Workspace.id.in_(workspace_ids),
                and_(Workspace.owner_user_id == user_id, Workspace.deleted_at.is_(None)),
            )
        )
        .order_by(Workspace.id)
        .with_for_update(nowait=True)
    )
    # The soft-deleted ones (#2406) wait instead: no owner mutation reaches
    # them (``lock_workspace_for_update`` takes live rows only), and the
    # deleted-workspace file repair (``purge_deleted_workspace_files``) locks
    # one at a time with SKIP LOCKED and no user lock, so waiting cannot
    # deadlock, where a NOWAIT would fail a CLI run after its transfers had
    # committed.
    soft_deleted = set(
        (
            await db.execute(
                select(Workspace.id)
                .where(Workspace.owner_user_id == user_id, Workspace.deleted_at.is_not(None))
                .order_by(Workspace.id)
                .with_for_update()
            )
        ).scalars()
    )
    workspace_ids = sorted(set(workspace_ids) | soft_deleted)
    deleted_workspaces = set(workspace_ids)
    await db.execute(
        locked_ids(
            Context, lambda c: (or_(c.created_by == user_id, c.workspace_id.in_(workspace_ids)),)
        )
    )
    # Lock the complete memory set before hand-over can delete a subset.
    await db.execute(
        locked_ids(
            Memory,
            lambda m: (
                or_(
                    m.user_id == user_id,
                    _contextless_in(m, workspace_ids),
                    m.context_id.in_(
                        select(Context.id).where(
                            or_(
                                Context.created_by == user_id,
                                Context.workspace_id.in_(workspace_ids),
                            )
                        )
                    ),
                ),
            ),
        )
    )
    result = UserDeletionResult()
    if workspace_ids:
        # Counted before anything in them is deleted, for the audit rows.
        result.purged_workspaces = await workspace_purge_counts(db, Workspace.id.in_(workspace_ids))
    # Include the rows hand_over_private_contexts deletes in the reported count.
    result.memories = (
        await db.execute(select(func.count(Memory.id)).where(Memory.user_id == user_id))
    ).scalar_one()
    await hand_over_private_contexts(db, user_id)
    if not preserve_created_contexts:
        # The API path validated with the same rule the hand-over just applied;
        # anything else still created by the user slipped in since.
        remaining = await db.scalar(
            select(Context.id)
            .where(
                Context.created_by == user_id,
                ~_personal(Context, user_id),
                Context.workspace_id.not_in(workspace_ids),
            )
            .limit(1)
        )
        owned = await db.scalar(
            select(Workspace.id)
            .where(Workspace.owner_user_id == user_id, Workspace.id.not_in(workspace_ids))
            .limit(1)
        )
        if remaining is not None or owned is not None:
            raise HTTPException(409, "Ownership changed; select successors and retry deletion")
    if preserve_created_contexts:
        # The CLI's surviving shared (and connector) contexts follow their
        # workspace's surviving owner; the API path has selected successors.
        rows = (
            await db.execute(
                select(Context, Workspace.owner_user_id)
                .join(Workspace, Workspace.id == Context.workspace_id)
                .where(
                    Context.created_by == user_id,
                    ~_personal(Context, user_id),
                    Workspace.owner_user_id != user_id,
                    Workspace.id.not_in(workspace_ids),
                )
            )
        ).all()
        from services.turn_store import turn_off_for_handover

        for context, owner in rows:
            context.created_by = owner
            # #3091: a hand-over turns store_turns off where it is on.
            await turn_off_for_handover(db, context)
        await db.flush()
    settled = await settle_departing_credentials(db, user_id, path="user_deletion")
    result.connector_api_keys = settled.connector_api_keys_reowned
    result.agent_api_keys = settled.agent_api_keys_deleted
    result.agents_suspended = settled.agents_suspended
    result.agents_reowned = settled.agents_reowned
    # #3245: the topic bundles whose seed the user wrote (the memory delete
    # below would cascade them) and the topic bundle actions under its Sleep
    # reports, which name its memories.
    from services.topic_bundles import erase_subject_bundles

    await erase_subject_bundles(db, user_id)
    await db.execute(
        delete(Memory).where(Memory.id.in_(locked_ids(Memory, lambda m: (m.user_id == user_id,))))
    )
    # #3245: the lane picker's answers by the user and the lane_select
    # actions under the user's reports. After the memories: their ledger
    # rows went with them (the foreign key's cascade), memory row first and
    # ledger row second, ``lane_picks``' lock order.
    from services.lane_picks import erase_subject

    await erase_subject(db, user_id, actor_user_id=None)
    # #3345: receipts of combined writes go with their memory; this takes any
    # whose memory another account owns by now.
    await db.execute(delete(MemoryWriteReceipt).where(MemoryWriteReceipt.user_id == user_id))
    keys = await db.execute(
        delete(APIKey).where(APIKey.id.in_(locked_ids(APIKey, lambda k: (k.user_id == user_id,))))
    )
    result.api_keys = cast(CursorResult[Any], keys).rowcount or 0
    # #2930: the user's share keys go with its API keys (no foreign key on
    # ``share_keys.user_id`` would take them).
    from auth.share_keys import ShareKeyManager

    result.share_keys = await ShareKeyManager(db).delete_creator_keys(user_id)
    await db.execute(delete(OAuth2Client).where(OAuth2Client.owner_id == user_id))
    ctx_ids = list((await db.execute(locked_ids(Context, doomed))).scalars())
    result.contexts = len(ctx_ids)
    if ctx_ids:
        # A soft-deleted workspace's points went when it was deleted
        # (``WorkspaceService.delete_workspace``); ``sweep_orphan_vectors``
        # takes any that call left, so only the other contexts are asked.
        result.deleted_contexts = [
            (ws_id, ctx_id)
            for ws_id, ctx_id in (
                await db.execute(
                    select(Context.workspace_id, Context.id)
                    .where(Context.id.in_(ctx_ids), Context.workspace_id.not_in(list(soft_deleted)))
                    .order_by(Context.id)
                )
            ).all()
        ]
    if ctx_ids:
        # The account erasure and every context delete revoke a context's
        # resource tokens: a later context taking the freed ID must not accept
        # them. Only where the workspace stays (a deleted workspace takes its
        # ``resources`` rows and their tokens with it); before the rows go
        # (the revoke reads the context for its history row).
        from auth.resource_tokens import ResourceTokenManager

        tokens = ResourceTokenManager(db)
        for ctx_id, ws_id, resource_id in (
            await db.execute(
                select(Context.id, Context.workspace_id, Context.resource_id)
                .where(
                    Context.id.in_(ctx_ids),
                    Context.resource_id.is_not(None),
                    Context.workspace_id.not_in(workspace_ids),
                )
                .order_by(Context.id)
            )
        ).all():
            await tokens.revoke_tokens_of_unheld_resource(
                ws_id, resource_id, context_id=ctx_id, actor_user_id=actor_user_id
            )
        # Every key public-bound to a doomed context, whoever minted it: its
        # foreign key would only SET NULL and leave the key without its
        # binding. Before the files, the order the other key deletes take.
        bound = await db.execute(
            delete(APIKey).where(
                APIKey.id.in_(locked_ids(APIKey, lambda k: (k.bound_context_id.in_(ctx_ids),)))
            )
        )
        result.bound_api_keys = cast(CursorResult[Any], bound).rowcount or 0
    released = await FileStorageService(db).purge_files_for_contexts(ctx_ids)
    # Redis follows the committed state: only a workspace that survives this
    # deletion keeps a quota counter to release.
    result.released_bytes = {
        ws_id: size for ws_id, size in released.items() if ws_id not in deleted_workspaces
    }
    if ctx_ids:
        await db.execute(delete(Context).where(Context.id.in_(ctx_ids)))
    await db.execute(delete(ContextMember).where(ContextMember.user_id == user_id))
    await db.execute(delete(WorkspaceMember).where(WorkspaceMember.user_id == user_id))
    if workspace_ids:
        # ``memories.workspace_id`` has no foreign key: a row with no context
        # would outlive its workspace.
        await db.execute(
            delete(Memory).where(
                Memory.id.in_(locked_ids(Memory, lambda m: (_contextless_in(m, workspace_ids),)))
            )
        )
        # The callers refuse a live workspace under a running subscription;
        # a soft-deleted one never blocks (#1940), but one deleted before that
        # rule may still be charged, so its purge says so, as the erasure
        # override log does.
        under_contract = {
            ws.id
            for ws in workspaces_under_contract(
                list(
                    (
                        await db.execute(select(Workspace).where(Workspace.id.in_(workspace_ids)))
                    ).scalars()
                ),
                include_deleted=True,
            )
        }
        if under_contract:
            logger.warning(
                "user_deletion_purged_workspaces_under_contract",
                workspace_ids=sorted(str(ws_id) for ws_id in under_contract),
            )
        # The audit trail commits (or rolls back) with the purge itself.
        db.add_all(
            [
                AuditLog(
                    user_email=actor_email,
                    user_id=actor_user_id or user_id,
                    action=WORKSPACE_PURGED_ACTION,
                    resource=f"workspace:{ws.id}",
                    user_metadata={
                        "previous_owner_id": user_id,
                        "soft_deleted": ws.soft_deleted,
                        "contexts": ws.contexts,
                        "memories": ws.memories,
                        "billing_contract_active": ws.id in under_contract,
                    },
                )
                for ws in result.purged_workspaces
            ]
        )
        await db.flush()
        from models.operation_history import OperationHistory

        await db.execute(
            delete(OperationHistory).where(OperationHistory.workspace_id.in_(workspace_ids))
        )
        await db.execute(delete(Workspace).where(Workspace.id.in_(workspace_ids)))
    # #3346: after the last credential and workspace delete above.
    await delete_orphaned_sources(db)
    from services.erasure_details import erasure_pseudonym
    from services.operation_history_erasure import erase_operation_history

    # Administrative and CLI deletion share this transaction. Retained history
    # in surviving workspaces must not keep the departed account's identifiers.
    await erase_operation_history(db, user_id, erasure_pseudonym(user_id))
    await clear_allowlist_inviter(db, user_id)
    await clear_registration_client_actor(db, user_id)
    # #2918: the account's workspace-slot rows (no foreign key); in every
    # mode, and a no-op before the migration.
    from services.workspace_slots import delete_owner_slot_rows

    await delete_owner_slot_rows(db, user_id)
    await db.execute(delete(User).where(User.user_id == user_id))
    return result


async def finish_user_deletion(result: UserDeletionResult) -> None:
    """After the deletion transaction commits: release cached file quota,
    then delete the deleted contexts' vector points.

    The points are best-effort, as for ``WorkspaceService.delete_workspace``:
    Postgres no longer has the rows, so no reader can reach them, and the
    daily ``sweep_orphan_vectors`` removes any a failed call leaves.
    """
    from db.qdrant import delete_context_points_everywhere, list_memory_collections
    from services import storage_quota_service

    for workspace_id, size_bytes in result.released_bytes.items():
        await storage_quota_service.release_storage_bytes(
            workspace_id=workspace_id, size_bytes=size_bytes
        )
    if not result.deleted_contexts:
        return
    collections: list[str] | None = None
    try:
        collections = await list_memory_collections()
    except Exception as exc:  # noqa: BLE001 - best effort: each context retries the listing
        logger.warning("user_deletion_list_collections_failed", error_class=type(exc).__name__)
    for workspace_id, context_id in result.deleted_contexts:
        try:
            await delete_context_points_everywhere(
                str(workspace_id), str(context_id), collections=collections
            )
        except Exception as exc:  # noqa: BLE001 - the orphan sweep removes what is left
            logger.warning(
                "user_deletion_context_points_failed",
                workspace_id=str(workspace_id),
                context_id=str(context_id),
                error_class=type(exc).__name__,
            )
