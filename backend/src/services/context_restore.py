"""Restore a soft-deleted context from its rows (#1804).

Deleting a context soft-deletes it and the memories it holds (#84), and since
v0.88.0 removes its points from the vector store (#1798). The rows stay in
Postgres until the tombstone purge (``CLEANUP_DELETED_MEMORIES_RETENTION_DAYS``,
default 30 days), so a deleted context can be brought back from them:

* the context row gets its ``deleted_at`` / ``deleted_by`` cleared;
* the memories the deletion tombstoned get theirs cleared too, and go back to
  ``embedding_status='pending'`` so the embedding sweep
  (``tasks/embedding_tasks.py``) builds their points again. A memory the
  resource indexer wrote gets the indexer's point back — the document
  re-projected from the row, under the id the row names — not a vector of its
  summary (``ResourceIndexer.rebuild_point``, #1870). An erased author's
  survivor stays ``failed`` with the erased-author marker (#2393).

"The memories the deletion tombstoned" are the context's rows with the same
``deleted_by`` as the context, soft-deleted at the context's ``deleted_at``.
``delete_context`` stamps both with one timestamp from v0.90.0 on; before that
each memory got its own, a little earlier than the context's, so when no
memory carries the context's timestamp the restore takes those up to
``DELETION_WINDOW`` before it. A memory forgotten earlier, or tombstoned by
Sleep, stays deleted.

Files the deletion purged (#1960) come back for 6 days (``FILE_RESTORE_WINDOW``,
one day short of the GC's 7-day retention); after that they are left deleted
and the restore reports it.

Not restored: what the deletion hard-deleted or rewrote — the context's
neural edges, its entries in members' ``allowed_context_ids``, revoked
resource tokens — and memories the purge already removed.

Used by ``POST /api/v1/admin/contexts/{context_id}/restore`` and
``python -m src.cli.restore_context``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, cast
from uuid import UUID

from sqlalchemy import and_, case, func, or_, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from config.constants import ERASED_AUTHOR_EMBEDDING_ERROR, MAX_EMBEDDING_RETRIES
from models.auth import AuditLog, Context, Workspace
from models.config import ContextSearchConfig
from models.file_objects import WorkspaceStorageUsage
from models.memory import Memory
from models.resource import Resource, ResourceSchema
from services import storage_quota_service
from services.capacity_lock import is_lock_candidate
from services.context_service import CONTEXT_NAME_PATTERN, DEFAULT_CONTEXT_NAME
from services.file_storage_service import (
    FILE_RESTORE_WINDOW,
    ContextFilesRestore,
    FileStorageService,
)
from services.resource_indexer import resource_point_id
from utils.datetime import to_utc_iso
from utils.exceptions import ConflictError, NotFoundException, ValidationError
from utils.logger import get_logger

logger = get_logger(__name__)

# How long before the context's ``deleted_at`` a memory's ``deleted_at`` may
# fall and still count as the deletion's. Before v0.90.0 each memory was
# stamped as the deletion reached it, ahead of the context; the deletion is one
# transaction, so the spread is its duration.
DELETION_WINDOW = timedelta(minutes=10)

AUDIT_ACTION = "context_restore"


@dataclass
class ContextRestoreResult:
    """What a restore did, or would do on a dry run."""

    context_id: str
    workspace_id: str
    name: str
    deleted_at: datetime
    deleted_by: str | None
    dry_run: bool
    # Memories the deletion tombstoned that are (or would be) live again.
    memories_restored: int = 0
    # Files the deletion purged (#1960) that the soft-delete GC has not yet
    # removed: brought back with their bytes.
    files_restored: int = 0
    file_bytes_restored: int = 0
    # Tombstoned memories of the context the deletion did not tombstone:
    # forgotten earlier, or archived/merged by Sleep. They stay deleted.
    memories_left_deleted: int = 0
    # Set when the context comes back under another name.
    renamed_from: str | None = None
    warnings: list[str] = field(default_factory=list)


def _deleted_by_the_deletion(context: Context, *, shared_timestamp: bool) -> Any:
    """The predicate for the memories ``context``'s deletion tombstoned.

    With ``shared_timestamp`` (a deletion from v0.90.0 on) only the memories
    stamped with the context's own ``deleted_at``; otherwise those up to
    ``DELETION_WINDOW`` before it.
    """
    assert context.deleted_at is not None
    if shared_timestamp:
        when = Memory.deleted_at == context.deleted_at
    else:
        when = and_(
            Memory.deleted_at <= context.deleted_at,
            Memory.deleted_at >= context.deleted_at - DELETION_WINDOW,
        )
    return and_(
        Memory.workspace_id == context.workspace_id,
        Memory.context_id == context.id,
        Memory.deleted_at.is_not(None),
        when,
        Memory.deleted_by.is_not_distinct_from(context.deleted_by),
    )


async def _resource_rows_without_schema(
    db: AsyncSession, context: Context, by_the_deletion: Any
) -> dict[str, int]:
    """Rows the restore brings back that the embedding sweep cannot rebuild (#1897).

    A resource-ingested row gets its vector back from
    ``ResourceIndexer.rebuild_point``, which projects the stored document
    through the resource's latest schema. Without a schema it raises, and the
    row ends ``failed``. This counts those rows before they are queued, by the
    lookup ``rebuild_point`` does: the resource of the context's workspace
    named by the row, and any schema of it.

    Args:
        db: Async session.
        context: The deleted context.
        by_the_deletion: The predicate for the rows the restore takes.

    Returns:
        The number of such rows per ``resource_id``; empty when every
        resource-ingested row has a schema to be rebuilt with.
    """
    has_schema = (
        select(ResourceSchema.id)
        .join(Resource, Resource.id == ResourceSchema.resource_pk)
        .where(
            Resource.workspace_id == context.workspace_id,
            Resource.resource_id == Memory.resource_id,
        )
        .exists()
    )
    rows = await db.execute(
        select(
            Memory.summary_embedding_id,
            Memory.resource_id,
            Memory.resource_doc_id,
            Memory.resource_version,
        ).where(
            by_the_deletion,
            Memory.resource_id.is_not(None),
            Memory.resource_doc_id.is_not(None),
            Memory.resource_version.is_not(None),
            Memory.summary_embedding_id.is_not(None),
            ~has_schema,
        )
    )
    counts: dict[str, int] = {}
    for point_id, resource_id, doc_id, version in rows.tuples():
        # NOT NULL by the filter above.
        resource_id, doc_id = cast(str, resource_id), cast(str, doc_id)
        # ``owns_resource_point``: ``remember(external_id=...)`` also puts a
        # resource_id in a row's details, and that row is embedded from its
        # summary. Only a row naming the indexer's point needs the schema.
        if point_id == resource_point_id(resource_id, doc_id, version):
            counts[resource_id] = counts.get(resource_id, 0) + 1
    return counts


async def restore_deleted_context(
    db: AsyncSession,
    context_id: UUID,
    *,
    dry_run: bool = True,
    new_name: str | None = None,
    actor_id: str = "cli",
    actor_email: str | None = None,
) -> ContextRestoreResult:
    """Bring a soft-deleted context and the memories its deletion tombstoned back.

    Args:
        db: Async session. A dry run only reads; a restore commits.
        context_id: The deleted context.
        dry_run: Count only.
        new_name: Restore under this name, for when a live context of the
            same workspace has taken the old one.
        actor_id: Who restores, for the audit row and the log.
        actor_email: Shown in the audit row (defaults to ``actor_id``).

    Returns:
        ContextRestoreResult with the counts.

    Raises:
        NotFoundException: No context row with this id (a hard-deleted
            context; ``POST /admin/contexts/recover`` rebuilds one from
            surviving points, if any).
        ConflictError: The context is not deleted, its workspace is, or its
            name or ``resource_id`` is now used by a live context.
        ValidationError: ``new_name`` is not a valid context name.
    """
    if new_name is not None:
        if (
            len(new_name) > 100
            or not CONTEXT_NAME_PATTERN.fullmatch(new_name)
            or new_name == DEFAULT_CONTEXT_NAME
        ):
            raise ValidationError(
                "new_name must be 1-100 characters of a-z, 0-9, '-' or '_', and not 'default'",
                field="new_name",
            )

    query = select(Context).where(Context.id == context_id)
    if not dry_run:
        from services.sync_managed_guard import assert_context_mutable

        await assert_context_mutable(db, context_id)
    if not dry_run:
        # Two restores of the same context must not both pass the checks.
        query = query.with_for_update()
    context = (await db.execute(query)).scalar_one_or_none()
    if context is None:
        raise NotFoundException("Context", str(context_id))
    if context.deleted_at is None:
        raise ConflictError(f"Context {context_id} is not deleted")
    workspace = (
        await db.execute(select(Workspace).where(Workspace.id == context.workspace_id))
    ).scalar_one()
    if workspace.deleted_at is not None:
        # Deleting a workspace is final: its points are gone and its members
        # were let go. A context cannot come back into it.
        raise ConflictError(f"The workspace of context {context_id} is deleted")

    name = new_name or context.name
    result = ContextRestoreResult(
        context_id=str(context.id),
        workspace_id=str(context.workspace_id),
        name=name,
        deleted_at=context.deleted_at,
        deleted_by=context.deleted_by,
        dry_run=dry_run,
        renamed_from=context.name if name != context.name else None,
    )

    taken = await db.execute(
        select(Context.id).where(
            Context.workspace_id == context.workspace_id,
            Context.name == name,
            Context.deleted_at.is_(None),
        )
    )
    if taken.first() is not None:
        raise ConflictError(
            f"A live context in this workspace is already named '{name}'; "
            "restore it under another name (new_name / --name)"
        )
    if context.resource_id:
        resource_taken = await db.execute(
            select(Context.id).where(
                Context.resource_id == context.resource_id,
                Context.deleted_at.is_(None),
            )
        )
        if resource_taken.first() is not None:
            raise ConflictError(
                f"A live context already serves resource '{context.resource_id}'; "
                "delete or unpublish it before restoring this one"
            )
        from services.resource_lookup import connector_owns_resource_id

        if await connector_owns_resource_id(db, context.workspace_id, context.resource_id):
            raise ConflictError(
                f"A connector of this workspace uses resource '{context.resource_id}'; "
                "delete the connector before restoring this context"
            )

    # A deletion from v0.90.0 on stamped its memories with the context's own
    # timestamp; when any memory carries it, the window (for older deletions)
    # is not used, so a memory forgotten just before the deletion stays deleted.
    shared_timestamp = (
        await db.execute(
            select(Memory.id)
            .where(
                Memory.workspace_id == context.workspace_id,
                Memory.context_id == context.id,
                Memory.deleted_at == context.deleted_at,
                Memory.deleted_by.is_not_distinct_from(context.deleted_by),
            )
            .limit(1)
        )
    ).first() is not None
    by_the_deletion = _deleted_by_the_deletion(context, shared_timestamp=shared_timestamp)
    counts = (
        await db.execute(
            select(
                func.count().filter(by_the_deletion),
                func.count(),
            ).where(
                # The scope of the UPDATE below (``by_the_deletion``), so
                # "left deleted" counts rows of the same set (#1870).
                Memory.workspace_id == context.workspace_id,
                Memory.context_id == context.id,
                Memory.deleted_at.is_not(None),
            )
        )
    ).one()
    result.memories_restored = int(counts[0])
    result.memories_left_deleted = int(counts[1]) - result.memories_restored
    if not shared_timestamp and result.memories_restored:
        # Either a deletion from before v0.90.0, or one of a context that had
        # no live memories left (nothing carries its timestamp then). The
        # rows cannot tell the two apart, so the admin is told what the
        # window takes.
        result.warnings.append(
            "No memory carries the context's deletion time (a deletion from before "
            f"v0.90.0, or of a context with no live memories): the "
            f"{result.memories_restored} memories its deleter deleted up to "
            f"{int(DELETION_WINDOW.total_seconds() // 60)} minutes before it are "
            "restored, including any forgotten on purpose in that time."
        )

    # The context cap is the plan's, for its users' own creates; an admin
    # restore is not refused by it (nor does it go through the quota gates,
    # which only create paths call — #1552), but says so.
    live_contexts = (
        await db.execute(
            select(func.count())
            .select_from(Context)
            .where(Context.workspace_id == context.workspace_id, Context.deleted_at.is_(None))
        )
    ).scalar_one()
    max_contexts = workspace.effective_max_contexts
    if live_contexts >= max_contexts:
        result.warnings.append(
            f"The workspace has {live_contexts} live context(s) and its plan allows "
            f"{max_contexts}; the restore puts it over the cap."
        )

    unrebuildable = await _resource_rows_without_schema(db, context, by_the_deletion)
    if unrebuildable:
        count = sum(unrebuildable.values())
        resources = ", ".join(f"'{resource_id}'" for resource_id in sorted(unrebuildable))
        result.warnings.append(
            f"{count} resource-ingested {'memory' if count == 1 else 'memories'} cannot "
            f"get a vector back: no schema is left for resource {resources}. "
            "They are restored but end `failed` and recall does not find them. Either "
            "publish the resource's schema again and retry the failed embeddings "
            "(POST /api/v1/admin/embedding/retry-failed), or ingest the documents "
            "again as a newer version."
        )

    if dry_run:
        # #1960: files the deletion purged, inside the restore window and not
        # re-uploaded — counted without touching a row.
        await _report_files(
            db,
            result,
            workspace,
            context,
            await FileStorageService(db).count_restorable_context_files(context),
        )
        # Ends the read transaction; the CLI holds the session open while the
        # operator answers its prompt.
        await db.rollback()
        return result

    if context.resource_id:
        # #3118: the token and schema routes resolve the slug through its
        # ``resources`` row; a context deleted without one (or whose row was
        # removed) comes back with it, in this transaction. First of the
        # writes: the helper's savepoint flush must carry none of them.
        from services.resource_lookup import connector_owns_resource_id, upsert_resource

        await upsert_resource(
            db,
            context.workspace_id,
            context.resource_id,
            name=context.display_name or name,
            created_by=context.created_by,
        )
        # The connector check above again, after the upsert, which waits for
        # a connector provisioned concurrently on the same row.
        if await connector_owns_resource_id(db, context.workspace_id, context.resource_id):
            raise ConflictError(
                f"A connector of this workspace uses resource '{context.resource_id}'; "
                "delete the connector before restoring this context"
            )
        # The ID's tokens were revoked when the context was deleted; any left
        # active (a deletion that did not revoke them, or an earlier holder's)
        # are revoked now, so the restored context starts with none.
        from auth.resource_tokens import ResourceTokenManager

        # The CLI's actor ("cli", "cli:<OS user>") is no workspace member;
        # the history row names none, as for a system deletion.
        await ResourceTokenManager(db).revoke_tokens_of_unheld_resource(
            context.workspace_id,
            context.resource_id,
            context_id=context.id,
            actor_user_id=None if actor_id == "cli" or actor_id.startswith("cli:") else actor_id,
        )

    # #2391: restore never clears durable suppression, even if a later error
    # overwrote the marker. Only explicit admin include_erased may release it.
    erased_author = or_(
        Memory.embedding_suppressed_at.is_not(None),
        Memory.embedding_error == ERASED_AUTHOR_EMBEDDING_ERROR,
    )
    restored = await db.execute(
        update(Memory)
        .where(by_the_deletion)
        .values(
            deleted_at=None,
            deleted_by=None,
            embedding_status=case((erased_author, "failed"), else_="pending"),
            embedding_retry_count=case((erased_author, MAX_EMBEDDING_RETRIES), else_=0),
            embedding_error=case((erased_author, ERASED_AUTHOR_EMBEDDING_ERROR), else_=None),
        )
        .execution_options(synchronize_session=False)
    )
    # Recounted from the UPDATE: a purge that ran since the count above
    # removed rows, and those cannot come back.
    result.memories_restored = int(cast(CursorResult[Any], restored).rowcount or 0)

    await _report_files(
        db, result, workspace, context, await FileStorageService(db).restore_context_files(context)
    )

    context.deleted_at = None
    context.deleted_by = None
    context.name = name
    # #2103: a restored context with content chunks on ranks as enabled now,
    # last under the plan's cap. Its old stamp would put it ahead of contexts
    # enabled while it was deleted and turn them inactive behind their
    # owners' backs; past the cap it is inactive itself (no refusal here).
    await db.execute(
        update(ContextSearchConfig)
        .where(
            ContextSearchConfig.context_id == context.id,
            ContextSearchConfig.content_chunks_enabled.is_(True),
        )
        .values(content_chunks_enabled_at=func.clock_timestamp())
        .execution_options(synchronize_session=False)
    )
    db.add(
        AuditLog(
            user_email=actor_email or actor_id,
            user_id=actor_id,
            action=AUDIT_ACTION,
            resource=f"context:{context.id}",
            user_metadata={
                "workspace_id": result.workspace_id,
                "name": name,
                "renamed_from": result.renamed_from,
                "deleted_at": to_utc_iso(result.deleted_at),
                "deleted_by": result.deleted_by,
                "memories_restored": result.memories_restored,
                "memories_left_deleted": result.memories_left_deleted,
                "files_restored": result.files_restored,
                "file_bytes_restored": result.file_bytes_restored,
            },
        )
    )
    from services.operation_history_writer import record_operation

    record_operation(
        db,
        operation="context.restored",
        actor_user_id=actor_id,
        context=context,
        target_id=context.id,
    )
    try:
        await db.commit()
    except IntegrityError as e:
        # A context took the name (or the resource) after the check above — or,
        # since the file check (#1960), the same content was uploaded again.
        await db.rollback()
        raise ConflictError(
            f"Context {context_id} could not be restored: its name or resource is now "
            "taken, or one of its files was uploaded again in the meantime; retry"
        ) from e

    if result.file_bytes_restored:
        # Redis follows the durable DB state (R5), as the purge did in reverse.
        await storage_quota_service.bump_committed_storage_bytes(
            workspace_id=context.workspace_id, size_bytes=result.file_bytes_restored
        )

    logger.info(
        "context_restored",
        context_id=result.context_id,
        workspace_id=result.workspace_id,
        name=name,
        renamed_from=result.renamed_from,
        memories_restored=result.memories_restored,
        memories_left_deleted=result.memories_left_deleted,
        actor_id=actor_id,
    )
    return result


async def _report_files(
    db: AsyncSession,
    result: ContextRestoreResult,
    workspace: Workspace,
    context: Context,
    files: ContextFilesRestore,
) -> None:
    """Put the file outcome (#1960) on the result: the counts, and a warning for
    every way files stay deleted or the restore crowds the storage limit."""
    result.files_restored = files.restored
    result.file_bytes_restored = files.bytes_restored
    if files.left_past_window:
        result.warnings.append(
            f"{files.left_past_window} file(s) are not restored: the context was deleted "
            f"more than {FILE_RESTORE_WINDOW.days} days ago, past the file restore window "
            "(the GC removes them after 7 days)."
        )
    if files.skipped_duplicates:
        result.warnings.append(
            f"{files.skipped_duplicates} file(s) are not restored: the same content was "
            "uploaded again to this workspace since the deletion, and a workspace holds "
            "one live copy per content hash."
        )
    if files.bytes_restored:
        used = int(
            await db.scalar(
                select(WorkspaceStorageUsage.used_bytes).where(
                    WorkspaceStorageUsage.workspace_id == context.workspace_id
                )
            )
            or 0
        )
        # The dry run reads the counter before the restore, the real run after it.
        after = used if not result.dry_run else used + files.bytes_restored
        storage_limit = workspace.effective_storage_limit_bytes
        if 0 <= storage_limit < after:
            lock = (
                " The workspace is a capacity-lock candidate (#1941): the lock applies if the "
                "bytes it counts are over the limit too."
                if is_lock_candidate(workspace)
                else ""
            )
            result.warnings.append(
                f"The restore puts stored files at {after} bytes against the plan's "
                f"{storage_limit}: uploads are refused until files are deleted.{lock}"
            )


async def lock_recovery_authors(
    db: AsyncSession, authors: set[str], *, lock: bool = True
) -> dict[str, datetime]:
    """Lock live actors before the point-writer lock and any context/memory lock.

    A raw-author recovery that precedes erasure commits first, so the erasure
    captures its rows. One that follows sees the durable UUID/actor evidence.
    """
    from models.auth import User

    query = (
        select(User.user_id, User.created_at)
        .where(User.user_id.in_(sorted(authors)))
        .order_by(User.id)
    )
    if lock:
        query = query.with_for_update(read=True, key_share=True)
    rows = await db.execute(query)
    return dict(rows.all())


async def recovered_erasure_overrides(
    db: AsyncSession,
    points: list[tuple[UUID, dict[str, Any]]],
    live_authors: dict[str, datetime],
) -> dict[UUID, dict[str, Any] | None]:
    """Preserve erasure when a stale vector snapshot recreates an old UUID.

    None means ambiguous raw-author recovery is refused; its point is kept.
    Established captured UUIDs always stay pseudonymized/suppressed, even if
    the subject signed up again. A genuinely new point of a new account may
    recover normally when its creation time proves the new account cohort.
    """
    from models.vector_erasure import VectorErasureJob
    from services.erasure_details import (
        erasure_pseudonym,
        erasure_request_pseudonyms,
        historical_erasure_boundaries,
    )
    from utils.datetime import to_naive_utc, utcnow

    ids = [memory_id for memory_id, _ in points]
    jobs = (
        await db.execute(
            select(VectorErasureJob.memory_id, VectorErasureJob.subject_pseudonym)
            .where(
                VectorErasureJob.memory_id.in_(ids),
                VectorErasureJob.captured_before_erasure.is_(True),
            )
            .order_by(VectorErasureJob.id)
        )
    ).all()
    captured: dict[UUID, set[str]] = {}
    for memory_id, pseudonym in jobs:
        captured.setdefault(memory_id, set()).add(pseudonym)
    erased = frozenset((await erasure_request_pseudonyms(db)).values())
    boundaries = await historical_erasure_boundaries(db)
    result: dict[UUID, dict[str, Any] | None] = {}
    for memory_id, payload in points:
        author = payload.get("user_id")
        if not isinstance(author, str):
            continue
        derived = erasure_pseudonym(author)
        established = captured.get(memory_id, set())
        pseudonym = author if author in established else derived if derived in established else None
        if pseudonym is None and derived in erased:
            # An old raw-author point without a live account is still erased.
            # For re-registration, an authenticated actor string alone is not
            # enough to attribute a pre-erasure snapshot to the new account.
            registered_at = live_authors.get(author)
            if registered_at is not None:
                raw_created = payload.get("created_at")
                try:
                    created = to_naive_utc(datetime.fromisoformat(str(raw_created)))
                except (ValueError, TypeError):
                    result[memory_id] = None
                    continue
                if created >= to_naive_utc(registered_at):
                    continue
            pseudonym = derived
        if pseudonym is None and author in erased and author not in live_authors:
            # Old pseudonym-authored snapshots need the same first-erasure
            # boundary as historical cleanup. A later indexer write is normal
            # workspace data; unknown timestamps stay out of automatic recovery.
            boundary = boundaries.get(author)
            try:
                created = to_naive_utc(datetime.fromisoformat(str(payload.get("created_at"))))
            except (ValueError, TypeError):
                created = None
            if boundary is None or created is None:
                result[memory_id] = None
                continue
            if created <= boundary[1]:
                pseudonym = author
        if pseudonym is not None:
            result[memory_id] = {
                "user_id": pseudonym,
                "details": None,
                "embedding_status": "failed",
                "embedding_suppressed_at": utcnow(),
                "embedding_erasure_restored_at": None,
                "embedding_error": ERASED_AUTHOR_EMBEDDING_ERROR,
                "embedding_retry_count": MAX_EMBEDDING_RETRIES,
            }
    return result
