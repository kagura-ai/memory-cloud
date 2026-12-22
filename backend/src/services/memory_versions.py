"""Memory versions and the revision log (#2043).

``Memory.version`` starts at 1 and moves only when an edit changes one of
``VERSIONED_FIELDS``; each such edit writes one ``memory_revisions`` row whose
``prior`` holds the overwritten values of the changed fields. ``remember`` /
``forget`` write ``created`` / ``forgotten`` rows. These helpers are the one
place the edit paths (``update_memory`` in place, REST PATCH) and the write
paths build those rows, so the rules cannot drift between them.

Pure apart from ``record_revision`` adding a row to the caller's session; the
caller owns the transaction (the row commits with the write it describes).
"""

from __future__ import annotations

import copy
from collections.abc import Container, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import ColumnElement, Select, Text, and_, cast, literal, or_, select, tuple_
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.util import AliasedClass

from auth.credential_delegation import credential_is_connector
from models.memory import (
    REVISION_KIND_UPDATED,
    REVISION_WRITER_API,
    REVISION_WRITER_ROLLBACK,
    REVISION_WRITER_SLEEP,
    VERSIONED_FIELDS,
    MemoryRevision,
)
from services.write_provenance import WriteProvenance, current_provenance
from utils.datetime import utcnow
from utils.exceptions import ValidationError, VersionConflictError

# Account erasure drops the subject's overwritten ``details`` from ``prior``
# and lists the dropped fields under this key, so a reader can tell "erased"
# from "unchanged" (an absent key). It is not a versioned field: whatever
# applies a ``prior`` (version reconstruction, a session rollback) reads it
# through ``prior_values``. A whole-value marker: the memories the subject
# authored, and every erasure before v0.129.0. On memories others authored
# the erasure removes only the subject's keys from ``prior.details`` since
# #2275 and leaves the rest (``PRIOR_ERASED_DETAILS_KEYS_KEY`` lists them).
PRIOR_ERASED_KEY = "erased"
# Account erasure NULLs the live ``details`` of the subject's memories; it
# marks their ``updated`` events with this key, so a rebuild (which starts
# from the live row) reports ``details`` as unavailable below them. Unlike
# ``erased`` it does not mean the event changed the field.
PRIOR_SCRUBBED_KEY = "scrubbed"
# Account erasure's details revert (#2244, ``writer='erasure'``) and a session
# rollback's restore of values (#2266, ``writer='rollback'``) record the lowest
# version of the block of edits they reverted — for the erasure, the lowest
# version at which a value the row reverted was written (per key since
# #2275) — so a later erasure can tell whose value was put back. Not a
# versioned field and not a marker: ``prior_values`` and the marker readers
# ignore it.
PRIOR_RESTORED_FROM_KEY = "restored_from"
# #2393: an erasure can restore each details key from a different version.
# Map the key digest (never its name, value or actor) to its restore version;
# provenance replay and stripped-key walks use the scalar only on legacy rows
# without this map. Version reconstruction and rollback ignore this metadata.
PRIOR_DETAILS_RESTORED_FROM_KEY = "details_restored_from"
# #2275: the sha256 digests (never the names) of the ``details`` keys account
# erasure removed from this prior per key — an erased member's values, not
# keys the edit found absent. Read by a later erasure's replay, so the result
# does not depend on which of two erasures runs first. Not a versioned field
# and not an ``unavailable`` marker: ``prior_values`` and the marker readers
# ignore it; ``reconstruct_version`` reads only how many there are (#2389,
# ``HistoricalVersion.partially_unavailable``).
#
# Two spellings of a digest, here and as the keys of
# ``PRIOR_DETAILS_RESTORED_FROM_KEY``: since #2389 every writer stores
# ``details_provenance.details_key_digest(key, memory_id)``, salted with the
# memory id, so a dictionary of short key names does not reverse them all at
# once; rows written before hold the unsalted
# ``legacy_details_key_digest(key)``. Nothing re-hashes the stored rows (no
# migration): readers match a key against both (``details_key_digests``), and
# one row may hold both kinds, for different keys, after a later erasure
# appended to a legacy list.
PRIOR_ERASED_DETAILS_KEYS_KEY = "erased_details_keys"


def versioned_snapshot(memory: Any) -> dict[str, Any]:
    """The versioned fields as stored, before an edit touches them.

    ``details`` and ``tags`` are copied: an edit path may mutate the stored
    object in place (the time-trigger normalization rewrites ``details``), and
    the snapshot must keep the old value.

    Args:
        memory: The locked row about to be edited.

    Returns:
        Field name → stored value, for every name in ``VERSIONED_FIELDS``.
    """
    snapshot: dict[str, Any] = {}
    for field in VERSIONED_FIELDS:
        value = getattr(memory, field)
        snapshot[field] = copy.deepcopy(value) if isinstance(value, dict | list) else value
    return snapshot


def _comparable(field: str, value: Any) -> Any:
    # A NULL tag array and an empty one say the same thing; replacing one with
    # the other is not a new version.
    if field == "tags":
        return list(value or [])
    return value


def changed_prior(before: dict[str, Any], memory: Any) -> dict[str, Any]:
    """The overwritten values of the versioned fields this edit changed.

    Compares the row after the edit (normalization included) with
    ``before``. Only changed keys are kept; a value that was NULL is kept as
    ``None`` (JSON ``null``), so "was null" stays distinct from "unchanged"
    (an absent key).

    Args:
        before: ``versioned_snapshot`` taken before the edit.
        memory: The row with the edit applied.

    Returns:
        ``{field: old value}`` for each changed field; empty when the edit
        changed none (no version bump, no revision).
    """
    return {
        field: before[field]
        for field in VERSIONED_FIELDS
        if _comparable(field, before[field]) != _comparable(field, getattr(memory, field))
    }


def check_expected_version(memory: Any, expected_version: int | None) -> None:
    """Refuse an edit whose ``expected_version`` is no longer the row's.

    Called on the row read under ``FOR UPDATE`` and before any field is
    applied, so a refused edit writes nothing and two concurrent edits with
    the same ``expected_version`` serialize: the second reads the first's
    bumped version and is refused.

    Raises:
        VersionConflictError: ``expected_version`` is set and differs.
    """
    if expected_version is not None and memory.version != expected_version:
        raise VersionConflictError(
            memory_id=memory.id,
            expected_version=expected_version,
            current_version=memory.version,
        )


def revision_values(
    *,
    memory_id: UUID,
    context_id: UUID,
    version: int,
    kind: str,
    actor_user_id: str,
    at: datetime,
    prior: dict[str, Any] | None = None,
    writer: str = REVISION_WRITER_API,
    provenance: WriteProvenance | None = None,
) -> dict[str, Any]:
    """The column values of one revision row — the single mapping both the
    per-row writer (``record_revision``) and the bulk forget INSERT use, so a
    column added here (#2044's provenance) reaches every write path.

    ``at`` is required: the writer's ``utcnow()`` stamp (#2135, see
    ``record_revision``). ``provenance`` defaults to the current request's
    (#2044).
    """
    prov = provenance if provenance is not None else current_provenance()
    values: dict[str, Any] = {
        "memory_id": memory_id,
        "context_id": context_id,
        "version": version,
        "kind": kind,
        "prior": prior or {},
        "writer": writer,
        "actor_user_id": actor_user_id,
        "agent_id": prov.agent_id,
        "session_id": prov.session_id,
        "at": at,
        "text_fields": [f for f in ORIGIN_TEXT_FIELDS if f in (prior or {})],
    }
    return values


def stamp_writer(memory: Any, provenance: WriteProvenance) -> None:
    """Record ``provenance`` as the memory's last writer (#2044).

    Assigns only what differs, so a row that already carries these values
    (set when it was built) is not made dirty again after its INSERT.

    A legacy row without a context is never stamped, and a stamp it carries
    is cleared: it gets no revision row (``record_revision``), and account
    erasure finds the session tokens to scrub on ``memories`` through the
    subject's revision rows — a token stamped without one would survive the
    erasure, and a stale one would name an earlier writer (v0.113.0 review F4).
    """
    if getattr(memory, "context_id", None) is None:
        provenance = WriteProvenance(None, None)
    if getattr(memory, "agent_id", None) != provenance.agent_id:
        memory.agent_id = provenance.agent_id
    if getattr(memory, "session_id", None) != provenance.session_id:
        memory.session_id = provenance.session_id


def record_revision(
    db: AsyncSession,
    memory: Any,
    *,
    kind: str,
    actor_user_id: str,
    at: datetime,
    prior: dict[str, Any] | None = None,
    writer: str = REVISION_WRITER_API,
    provenance: WriteProvenance | None = None,
) -> None:
    """Add one revision row for ``memory`` at its current version.

    ``at`` is the timestamp the write stamped on the row (``created_at`` /
    ``updated_at`` / ``deleted_at``), always the server's ``utcnow()``
    (#2135), so the log, the row, ``changes_since`` and the rollback window
    (``since <= at < until``, #2121) read one clock. It is required: the
    column's ``now()`` default is a safety net for raw INSERTs, not a clock
    the app uses. Replicas are expected to share NTP time, as they already
    do for ``updated_at``. The row's ``agent_id`` / ``session_id`` are the
    writer's (#2044), which also become the memory's last writer.

    A legacy row without a context gets no revision and no writer stamp:
    the column is NOT NULL and no context-scoped read can reach such a row.

    Args:
        db: The session that writes the event; the caller commits.
        memory: The row the event is about, at its post-event version.
        kind: One of ``REVISION_KINDS``.
        actor_user_id: The caller who wrote the event.
        at: The event time: the row's stamp, from ``utcnow()``.
        prior: ``changed_prior`` of an ``updated`` event; empty otherwise.
        writer: One of ``REVISION_WRITERS``.
        provenance: The writer's agent and session; None reads the current
            request's (``current_provenance``).
    """
    prov = provenance if provenance is not None else current_provenance()
    stamp_writer(memory, prov)
    if memory.context_id is None:
        return
    from services.operation_history_writer import record_operation

    record_operation(
        db,
        operation={
            "created": "memory.created",
            "updated": "memory.updated",
            "forgotten": "memory.deleted",
            "restored": "memory.restored",
        }[kind],
        actor_user_id=actor_user_id,
        context_id=memory.context_id,
        target_id=memory.id,
        at=at,
        agent_id=prov.agent_id,
        changed_fields=list(prior or {}),
        surface="system" if writer == "erasure" else None,
        event_key=f"memory:{memory.id}:{memory.version}:{kind}:{at!s}",
    )
    db.add(
        MemoryRevision(
            **revision_values(
                memory_id=memory.id,
                context_id=memory.context_id,
                version=memory.version,
                kind=kind,
                actor_user_id=actor_user_id,
                at=at,
                prior=prior,
                writer=writer,
                provenance=prov,
            )
        )
    )


# #3245: the actor of a revision Sleep writes (``record_sleep_retype``). A
# system string, never a member's sub: ``changes_since(by_me=true)`` and a
# session rollback match revisions by actor, and Sleep's retype is not the
# person's write.
SLEEP_REVISION_ACTOR = "sleep_maintenance"
# The key of a Sleep revision's ``prior`` that names the run; not a versioned
# field, so ``prior_values`` and every reader of the log ignore it.
PRIOR_SLEEP_REPORT_KEY = "sleep_report_id"
# The marker of the person's revert of Sleep's lane picks
# (``POST /contexts/{id}/lane-decisions/revert``, writer ``api``): the
# revision is the person's, and it is still a lane retype
# (:func:`lane_retype_revision`). Not a versioned field either.
PRIOR_LANE_REVERT_KEY = "lane_revert"
# #3288: the edit came with a connector's shared write key (``memory_origin``).
# Not a versioned field either.
PRIOR_CONNECTOR_KEY = "connector"
# The fields whose writer ``origin`` names; ``MemoryRevision.text_fields``.
ORIGIN_TEXT_FIELDS: tuple[str, ...] = ("summary", "context_summary", "content")


def lane_retype_revision(revision: Any = MemoryRevision) -> ColumnElement[bool]:
    """Whether a revision is a lane retype (#3245): Sleep's pick, eviction or
    withdrawal (writer ``sleep``, ``type`` the only versioned field of its
    ``prior``), or the person's revert of those picks (writer ``api`` with
    :data:`PRIOR_LANE_REVERT_KEY`).

    Only the versioned keys are compared (``prior_values``): the run's
    report id and the markers account erasure adds to every ``updated``
    revision of the subject's memories (:data:`PRIOR_SCRUBBED_KEY`) do not
    make it another kind of revision.

    ``rollback_session`` neither reverses such a revision nor counts it as
    another writer's change: it moves the row's type into or out of the user
    facts lane and nothing else.
    """
    only_type = and_(
        revision.prior.has_key("type"),
        ~revision.prior.has_any(
            cast(literal([f for f in VERSIONED_FIELDS if f != "type"], ARRAY(Text)), ARRAY(Text))
        ),
    )
    return or_(
        and_(revision.writer == REVISION_WRITER_SLEEP, only_type),
        and_(
            revision.writer == REVISION_WRITER_API,
            revision.prior.has_key(PRIOR_LANE_REVERT_KEY),
        ),
    )


def record_sleep_retype(
    db: AsyncSession,
    *,
    memory_id: UUID,
    context_id: UUID,
    version: int,
    prior_type: str,
    report_id: UUID | None = None,
    writer: str = REVISION_WRITER_SLEEP,
    actor_user_id: str = SLEEP_REVISION_ACTOR,
    lane_revert: bool | None = None,
) -> None:
    """One ``updated`` revision for a retype Sleep's lane picker wrote (#3245).

    ``version`` is the row's version after the guarded UPDATE that changed its
    type; ``prior`` is ``{"type": prior_type}`` (plus the run's report id), so
    ``types_at_versions`` reads the type every older version had and the read
    gate of a bound agent answers per historical type. The provenance is
    explicitly empty: an admin-triggered run's background task inherits the
    request's correlation, and the default would stamp the admin's session.
    Unlike ``record_revision`` it does not stamp the memory's last writer and
    writes no operation-history row: the retype is not an edit by anyone.
    Account erasure writes the same event with ``writer='erasure'`` and its
    pseudonym as the actor. ``lane_revert``: mark the revision as the
    person's revert (:data:`PRIOR_LANE_REVERT_KEY`); by default every
    ``api`` revision written here is one. A person's yes to a question given
    in the web UI (``services.lane_questions``) is ``api`` and passes
    ``False``: their own retype, like an edit.
    """
    prior: dict[str, Any] = {"type": prior_type}
    if report_id is not None:
        prior[PRIOR_SLEEP_REPORT_KEY] = str(report_id)
    if lane_revert is None:
        lane_revert = writer == REVISION_WRITER_API
    if lane_revert:
        # The person's revert (the only ``api`` writer here): marked so a
        # session rollback tells it from an edit (``lane_retype_revision``).
        prior[PRIOR_LANE_REVERT_KEY] = True
    db.add(
        MemoryRevision(
            **revision_values(
                memory_id=memory_id,
                context_id=context_id,
                version=version,
                kind=REVISION_KIND_UPDATED,
                actor_user_id=actor_user_id,
                at=utcnow(),
                prior=prior,
                writer=writer,
                provenance=WriteProvenance(None, None),
            )
        )
    )


def record_edit(
    db: AsyncSession,
    memory: Any,
    before: dict[str, Any],
    *,
    actor_user_id: str,
    writer: str = REVISION_WRITER_API,
    provenance: WriteProvenance | None = None,
    extra: Mapping[str, Any] | None = None,
) -> bool:
    """Bump the version and log the edit when it changed a versioned field.

    Args:
        db: The edit's session; the caller commits.
        memory: The locked row with the edit applied (``updated_at`` stamped).
        before: ``versioned_snapshot`` taken before the edit.
        actor_user_id: The caller who made the edit.
        writer: ``rollback`` when ``rollback_session`` restores (#2044).
        provenance: The writer's agent and session (default: the request's).
        extra: Non-versioned keys merged into ``prior`` when the version
            moves (a rollback's ``restored_from``, #2266). ``prior_values``,
            ``changed_fields`` and the version rebuild ignore them.

    A legacy row without a context still moves its version (so a PATCH's
    ``expected_version`` keeps refusing a stale edit) but logs nothing:
    ``reference(version=N)`` below its current version answers
    ``UnknownVersionError``, as for any version the log cannot rebuild.

    Returns:
        True when the version moved.
    """
    prior = changed_prior(before, memory)
    if not prior:
        return False
    # a None value names nothing: never a ``null`` key in ``prior``
    extra = {key: value for key, value in (extra or {}).items() if value is not None}
    if writer == REVISION_WRITER_API and credential_is_connector():
        extra[PRIOR_CONNECTOR_KEY] = True
    if extra:
        prior = {**prior, **extra}
    memory.version = memory.version + 1
    record_revision(
        db,
        memory,
        kind=REVISION_KIND_UPDATED,
        actor_user_id=actor_user_id,
        at=memory.updated_at,
        prior=prior,
        writer=writer,
        provenance=provenance,
    )
    return True


# ---------------------------------------------------------------------------
# Reading the log (#2043 PR2): list_revisions and reference(version=N)
# ---------------------------------------------------------------------------


def prior_values(prior: Mapping[str, Any] | None) -> dict[str, Any]:
    """The versioned values a ``prior`` holds — never the erasure marker."""
    return {k: v for k, v in (prior or {}).items() if k in VERSIONED_FIELDS}


def _marked(prior: Mapping[str, Any] | None, key: str) -> tuple[str, ...]:
    names = (prior or {}).get(key)
    if not isinstance(names, list):
        return ()
    return tuple(f for f in VERSIONED_FIELDS if f in names)


def prior_erased(prior: Mapping[str, Any] | None) -> tuple[str, ...]:
    """The versioned fields whose overwritten value erasure removed."""
    return _marked(prior, PRIOR_ERASED_KEY)


def prior_scrubbed(prior: Mapping[str, Any] | None) -> tuple[str, ...]:
    """The versioned fields erasure scrubbed on the live row (unreadable below)."""
    return _marked(prior, PRIOR_SCRUBBED_KEY)


def erased_details_key_count(prior: Mapping[str, Any] | None) -> int:
    """How many top-level keys account erasure removed from ``prior.details``
    (#2389): the distinct digests ``PRIOR_ERASED_DETAILS_KEYS_KEY`` lists, on
    a prior that holds ``details``; 0 otherwise. Only the count: the digests
    name no key."""
    prior = prior or {}
    listed = prior.get(PRIOR_ERASED_DETAILS_KEYS_KEY)
    if "details" not in prior or not isinstance(listed, list):
        return 0
    return len({digest for digest in listed if isinstance(digest, str)})


def changed_fields(prior: Mapping[str, Any] | None) -> list[str]:
    """The fields an ``updated`` event changed, in ``VERSIONED_FIELDS`` order
    (an erased value still names its field: the change happened)."""
    kept, erased = prior_values(prior), prior_erased(prior)
    return [f for f in VERSIONED_FIELDS if f in kept or f in erased]


class UnknownVersionError(ValidationError):
    """``version`` names no version of the memory that can be rebuilt.

    A ``ValidationError`` (422, ``details.current_version``), so the REST
    route answers it like any bad argument; its own type lets the MCP handler
    tell it from every other validation failure.
    """

    def __init__(self, version: int, current_version: int) -> None:
        super().__init__(
            f"Version {version} is not a version of this memory: it is at version "
            f"{current_version}, and earlier versions run from 1.",
            field="version",
            current_version=current_version,
        )
        self.version = version
        self.current_version = current_version


@dataclass(frozen=True)
class HistoricalVersion:
    """One earlier version of a memory, rebuilt from the revision log.

    Attributes:
        version: The version rebuilt.
        values: ``VERSIONED_FIELDS`` as they stood at ``version``; a field in
            ``unavailable`` is None.
        unavailable: Fields whose value at ``version`` account erasure
            removed from the log.
        at: When ``version`` was written (the ``updated`` event that made
            it); None for version 1 (the memory's ``created_at``).
        partially_unavailable: ``(field, n)`` per field whose value at
            ``version`` lacks ``n`` top-level keys account erasure removed
            from the log (#2389, per key since #2275): the value shows the
            other keys — ``{}`` when it took them all — and is not
            ``unavailable``. The names are unknown (digests only). In
            ``VERSIONED_FIELDS`` order; only ``details`` today.
    """

    version: int
    values: dict[str, Any]
    unavailable: tuple[str, ...]
    at: datetime | None
    partially_unavailable: tuple[tuple[str, int], ...] = ()


def reconstruct_version(
    live: Mapping[str, Any],
    current_version: int,
    updates: Iterable[Any],
    target: int,
) -> HistoricalVersion:
    """Rebuild version ``target`` from the live row and its ``updated`` events.

    Each ``updated`` event above ``target`` is undone newest first by laying
    its ``prior`` (the values it overwrote) over the live row. A field one of
    those edits changed reads the value it had just before the edit; a field
    none of them changed reads its live value — including a change that
    maintenance, which never moves the version and writes no event (Sleep,
    the resource indexer, a connector re-index), made after ``target``. A
    value erasure removed makes its field unavailable until an older event
    names it again; a field erasure scrubbed on the live row is unavailable
    below the event carrying the ``scrubbed`` marker. A ``details`` erasure
    removed some keys from (``erased_details_keys``, #2275) is partially
    unavailable (#2389) at every version below that event, until an older
    event sets ``details`` again without such keys (complete) or the field
    becomes unavailable (then it is that instead).

    Pure: ``updates`` is any iterable of rows with ``version``, ``kind``,
    ``prior`` and ``at``; rows of another kind, at or below ``target`` (bar
    the one that made it, read for ``at``) or above ``current_version`` are
    ignored.

    Args:
        live: ``versioned_snapshot`` of the live row.
        current_version: The live row's version.
        updates: The memory's revision rows (at least the ``updated`` ones
            from ``target`` up).
        target: The version to rebuild.

    Returns:
        The rebuilt version (``target == current_version`` returns ``live``).

    Raises:
        UnknownVersionError: ``target`` is not in ``[1, current_version]``, or
            the log lacks an event between it and the live row.
    """
    if target < 1 or target > current_version:
        raise UnknownVersionError(target, current_version)
    rows = [r for r in updates if r.kind == REVISION_KIND_UPDATED]
    made_target = next((r for r in rows if r.version == target), None)
    undo = sorted(
        (r for r in rows if target < r.version <= current_version),
        key=lambda r: r.version,
        reverse=True,
    )
    # Every version above the target was made by exactly one edit; a gap means
    # the log cannot say what the memory held (never by construction).
    if [r.version for r in undo] != list(range(current_version, target, -1)):
        raise UnknownVersionError(target, current_version)
    state = {f: copy.deepcopy(live.get(f)) for f in VERSIONED_FIELDS}
    unavailable: set[str] = set()
    partial: dict[str, int] = {}
    for row in undo:
        for field in (*prior_scrubbed(row.prior), *prior_erased(row.prior)):
            state[field] = None
            unavailable.add(field)
            partial.pop(field, None)
        for field, value in prior_values(row.prior).items():
            state[field] = copy.deepcopy(value)
            unavailable.discard(field)
            partial.pop(field, None)
        if lost := erased_details_key_count(row.prior):
            partial["details"] = lost
    return HistoricalVersion(
        version=target,
        values=state,
        unavailable=tuple(f for f in VERSIONED_FIELDS if f in unavailable),
        at=made_target.at if made_target is not None else None,
        partially_unavailable=tuple((f, partial[f]) for f in VERSIONED_FIELDS if f in partial),
    )


async def load_version(db: AsyncSession, memory: Any, target: int) -> HistoricalVersion:
    """Rebuild version ``target`` of ``memory`` (an authorized live row).

    Raises:
        UnknownVersionError: as ``reconstruct_version``.
    """
    if target < 1 or target > memory.version:
        raise UnknownVersionError(target, memory.version)
    result = await db.execute(
        select(
            MemoryRevision.version,
            MemoryRevision.kind,
            MemoryRevision.prior,
            MemoryRevision.at,
        )
        .where(
            MemoryRevision.memory_id == memory.id,
            MemoryRevision.kind == REVISION_KIND_UPDATED,
            MemoryRevision.version >= target,
        )
        .order_by(MemoryRevision.version.desc(), MemoryRevision.id.desc())
    )
    return reconstruct_version(versioned_snapshot(memory), memory.version, result.all(), target)


async def list_revision_rows(
    db: AsyncSession, memory_id: UUID, *, before_id: int | None, limit: int
) -> tuple[list[MemoryRevision], bool]:
    """One page of a memory's revision rows, newest first.

    Ordered by ``(version, id)`` descending — the order of
    ``idx_memory_revisions_memory (memory_id, version, id)``, so a page is an
    index range read, not a sort of the whole log. The cursor stays the last
    row's ``id``; its ``(version, id)`` is looked up (a primary-key read) and
    the page continues strictly below it. A cursor that is not a row of this
    memory reads as the end of the log.

    Returns:
        The rows (at most ``limit``) and whether older rows remain.
    """
    order = (MemoryRevision.version.desc(), MemoryRevision.id.desc())
    stmt = select(MemoryRevision).where(MemoryRevision.memory_id == memory_id)
    if before_id is not None:
        anchor = (
            await db.execute(
                select(MemoryRevision.version).where(
                    MemoryRevision.id == before_id, MemoryRevision.memory_id == memory_id
                )
            )
        ).scalar_one_or_none()
        if anchor is None:
            return [], False
        stmt = stmt.where(
            tuple_(MemoryRevision.version, MemoryRevision.id) < tuple_(anchor, before_id)
        )
    result = await db.execute(stmt.order_by(*order).limit(limit + 1))
    rows = list(result.scalars().all())
    return rows[:limit], len(rows) > limit


def revision_changed_field(
    row: AliasedClass[MemoryRevision] | type[MemoryRevision],
    field: str,
    *,
    scrubbed: bool = False,
) -> ColumnElement[bool]:
    """A revision that changed ``field`` (#2263: the one definition).

    Its prior still holds the overwritten ``field``, or an erasure stripped it
    and listed it under ``PRIOR_ERASED_KEY``: it changed the field all the same
    (#2235). ``scrubbed=True`` also matches a row carrying the scrubbed marker
    for ``field`` — the live value is gone, the row did not necessarily change
    the field — which is what a version rebuild needs, since it reads such a
    field as unavailable.
    """
    prior = row.prior
    arms = [prior.has_key(field), prior[PRIOR_ERASED_KEY].has_key(field)]
    if scrubbed:
        arms.append(prior[PRIOR_SCRUBBED_KEY].has_key(field))
    return or_(*arms)


# #3019: the fields whose edit makes a memory's text newer, for Sleep dedup's
# newer-wins. An edit of ``context_summary``, ``details``, tags, importance or
# type alone leaves the text as current as it was.
TEXT_EDIT_FIELDS: tuple[str, ...] = ("summary", "content")


@dataclass(frozen=True)
class TextEditEvent:
    """One ``updated`` event as ``last_text_edit_at`` reads it (#3019).

    Attributes:
        version: ``Memory.version`` right after the event.
        writer: The event's writer (one of ``REVISION_WRITERS``).
        at: The event's time.
        text: The event changed one of ``TEXT_EDIT_FIELDS``.
        restored_from: On a session rollback's restore of values, the lowest
            version of the block of edits it reverted; None when the row names
            none.
    """

    version: int
    writer: str
    at: datetime
    text: bool
    restored_from: int | None = None


def last_text_edit_at(
    events: Iterable[TextEditEvent], *, carried: datetime | None = None
) -> datetime | None:
    """When an edit wrote the text a memory holds now, if one did (#3019).

    Walks one memory's ``updated`` events in version order. An API edit that
    changed the text is a candidate. A session rollback's restore of values
    removes the candidates it reverted (those at or above its
    ``restored_from``; all of them when it names none and changed the text)
    and is no edit time of its own: it puts older text back. A rollback that
    names no block and changed no text left the text as it was, so the
    candidates stay. An erasure's details revert and an edit of other fields
    are skipped.

    ``carried`` (#3051): the time a context merge carried to the memory
    (``carried_text_edit_at``), the time its version-1 text was written. It is
    the first candidate, at version 1, so a rollback that names its block
    keeps it and one that names none drops it like the others.

    Returns:
        The time of the last candidate left, or None when, as far as the log
        tells, the text is the one the memory was created with.
    """
    return text_edit_times(events, carried=carried).last


@dataclass(frozen=True)
class TextEditTimes:
    """What the revision log tells about when a memory's text was written (#3019).

    Attributes:
        last: The time of the logged edit that wrote the text the memory holds
            now (``last_text_edit_at``); None when no logged edit did.
        unsure_until: Set when a session rollback that names no reverted block
            changed the text after the last edit left in ``last``: it put back
            the text of some earlier version, which may be any of the edits it
            dropped. The time of the latest of them; None when the log leaves no
            such doubt.
    """

    last: datetime | None = None
    unsure_until: datetime | None = None


def text_edit_times(
    events: Iterable[TextEditEvent], *, carried: datetime | None = None
) -> TextEditTimes:
    """The walk of ``last_text_edit_at``, with the doubt a rollback that names
    no block leaves (#3019), from the time a context merge carried (#3051)."""
    # An ``updated`` event moves the version to 2 or more: the carried text
    # is version 1's.
    live: list[tuple[int, datetime]] = [(1, carried)] if carried is not None else []
    unsure: datetime | None = None
    for event in sorted(events, key=lambda e: e.version):
        if event.writer == REVISION_WRITER_API:
            if event.text:
                live.append((event.version, event.at))
        elif event.writer == REVISION_WRITER_ROLLBACK:
            restored_from = event.restored_from
            if restored_from is not None:
                live = [entry for entry in live if entry[0] < restored_from]
            elif event.text:
                if live:
                    dropped = live[-1][1]
                    unsure = dropped if unsure is None else max(unsure, dropped)
                live = []
    last = live[-1][1] if live else None
    if unsure is not None and last is not None and last >= unsure:
        unsure = None
    return TextEditTimes(last=last, unsure_until=unsure)


def text_edit_events_query(
    memory_ids: Iterable[UUID],
) -> Select[UUID, int, str, datetime, bool, str | None]:
    """The ``updated`` events of ``memory_ids``, as ``text_edit_event`` reads them (#3019).

    An index range read on ``idx_memory_revisions_memory`` per memory, in
    version order. Of ``prior`` only key names are tested, plus a rollback's
    ``restored_from``; no overwritten value is read.
    """
    return (
        select(
            MemoryRevision.memory_id,
            MemoryRevision.version,
            MemoryRevision.writer,
            MemoryRevision.at,
            or_(
                *(revision_changed_field(MemoryRevision, field) for field in TEXT_EDIT_FIELDS)
            ).label("text"),
            MemoryRevision.prior[PRIOR_RESTORED_FROM_KEY].astext.label("restored_from"),
        )
        .where(
            MemoryRevision.memory_id.in_(list(memory_ids)),
            MemoryRevision.kind == REVISION_KIND_UPDATED,
        )
        .order_by(MemoryRevision.memory_id, MemoryRevision.version, MemoryRevision.id)
    )


def revision_log_began_query() -> Select[datetime]:
    """When this deployment's revision log began, as far as its rows tell (#3019).

    The ``at`` of the lowest-id ``memory_revisions`` row: one primary-key
    read, no scan. Invariant: every row was written, at its own write time, by
    a deployment that logs every text edit, so this time is never earlier
    than the moment logging began, and every edit of a memory's ``summary`` or
    ``content`` made after it wrote an ``updated`` revision of that memory
    (``record_edit``; the session rollback writes one too). Rows only leave
    with their memory, which can make the value later, never earlier. A
    context-merge copy is a new row: its source's edits stay logged under the
    source's id, and the last of them travels on the copy
    (``carried_text_edit_at``, #3051). No row: nothing tells when logging
    began.
    """
    return select(MemoryRevision.at).order_by(MemoryRevision.id).limit(1)


# #3051: how many memory ids one revision read names. A context merge reads
# its whole source context; a statement stays far below the driver's bind
# parameter limit.
TEXT_EDIT_READ_CHUNK = 1000


def carried_text_edit_at(row: Any) -> datetime | None:
    """The text-edit time a context merge carried to ``row`` (#3051).

    ``Memory.carried_text_edited_at``; None on a row that carries none, and on
    a row read without the column (a partial select, a test double).
    """
    value = getattr(row, "carried_text_edited_at", None)
    return value if isinstance(value, datetime) else None


def _edited_version(version: object) -> bool:
    """A ``Memory.version`` above 1: an edit moved it at least once (#3019).

    Anything that is not an int (a test double, a missing attribute) reads as
    unedited, so no revision read is made for it.
    """
    return isinstance(version, int) and not isinstance(version, bool) and version > 1


@dataclass(frozen=True)
class TextEditReads:
    """What ``read_text_edit_times`` found (#3019, #3051).

    Attributes:
        times: Per row id, what tells when its text was last written. A row
            at version 1 is here only when a context merge carried an edit
            time to it.
        unread: The rows whose revision read failed: their logged edits are
            unknown, and their entry in ``times`` is empty (the carried time
            is not used either: an edit of the row itself may be later).
        error: The read's exception, for the caller's log; None when the read
            succeeded or none was needed.
    """

    times: dict[UUID, TextEditTimes]
    unread: frozenset[UUID] = frozenset()
    error: Exception | None = None


def _pending_rows(rows: Iterable[Any], skip: Container[UUID]) -> list[Any]:
    """``rows`` without those in ``skip`` and without repeats, in order."""
    pending: dict[UUID, Any] = {}
    for row in rows:
        if row.id not in skip and row.id not in pending:
            pending[row.id] = row
    return list(pending.values())


def _rows_to_read(rows: list[Any]) -> list[UUID]:
    return [row.id for row in rows if _edited_version(getattr(row, "version", None))]


async def _text_edit_events(db: AsyncSession, ids: list[UUID]) -> dict[UUID, list[TextEditEvent]]:
    """The ``updated`` events of ``ids``, ``TEXT_EDIT_READ_CHUNK`` ids a statement."""
    events: dict[UUID, list[TextEditEvent]] = {}
    for start in range(0, len(ids), TEXT_EDIT_READ_CHUNK):
        chunk = ids[start : start + TEXT_EDIT_READ_CHUNK]
        for row in (await db.execute(text_edit_events_query(chunk))).all():
            events.setdefault(row.memory_id, []).append(text_edit_event(row))
    return events


def _walk_rows(
    rows: list[Any], events: Mapping[UUID, list[TextEditEvent]], read: set[UUID]
) -> dict[UUID, TextEditTimes]:
    """``text_edit_times`` per read row; the carried time alone for the others."""
    times: dict[UUID, TextEditTimes] = {}
    for row in rows:
        carried = carried_text_edit_at(row)
        if row.id in read:
            times[row.id] = text_edit_times(events.get(row.id, ()), carried=carried)
        elif carried is not None:
            times[row.id] = TextEditTimes(last=carried)
    return times


async def text_edit_times_of(db: AsyncSession, rows: Iterable[Any]) -> dict[UUID, TextEditTimes]:
    """``read_text_edit_times`` without the savepoint, for a caller whose
    transaction ends on a failed read (a context merge): what the read raises
    propagates."""
    pending = _pending_rows(rows, frozenset())
    ids = _rows_to_read(pending)
    events = await _text_edit_events(db, ids) if ids else {}
    return _walk_rows(pending, events, set(ids))


async def read_text_edit_times(
    db: AsyncSession, rows: Iterable[Any], *, skip: Container[UUID] = frozenset()
) -> TextEditReads:
    """When each of ``rows``' text was last written, as far as the revision
    log and a context merge tell (#3019, #3051): the recency Sleep dedup's
    winner rules compare, for every phase that orders two memories by it.

    ``rows`` carry ``id``, ``version`` and, on a merge copy,
    ``carried_text_edited_at`` (``carried_text_edit_at``). A row at version 1
    was never edited through a versioned path: nothing is read for it, and
    its text is the one it was created with (a copy's was written at its
    carried time). The other rows' ``updated`` revisions are read in a
    savepoint, one statement per ``TEXT_EDIT_READ_CHUNK`` ids (an index range
    read on ``idx_memory_revisions_memory`` each), and walked by
    ``text_edit_times`` from the carried time. A read that fails is rolled
    back to its savepoint and reported (``TextEditReads.unread`` / ``error``);
    the caller's transaction goes on. Ids in ``skip`` (read before) and
    repeated rows are left out.
    """
    pending = _pending_rows(rows, skip)
    ids = _rows_to_read(pending)
    if not ids:
        return TextEditReads(times=_walk_rows(pending, {}, set()))
    try:
        async with db.begin_nested():
            events = await _text_edit_events(db, ids)
    except Exception as exc:
        read = set(ids)
        times = _walk_rows([row for row in pending if row.id not in read], {}, set())
        times.update((memory_id, TextEditTimes()) for memory_id in ids)
        return TextEditReads(times=times, unread=frozenset(ids), error=exc)
    return TextEditReads(times=_walk_rows(pending, events, set(ids)))


def text_edit_event(row: Any) -> TextEditEvent:
    """A ``text_edit_events_query`` row as a ``TextEditEvent``.

    ``restored_from`` arrives as the text of a JSON number; one that does not
    read as an int reads as None, so the walk drops every earlier edit (the
    memory is then compared by its creation time).
    """
    try:
        restored_from = int(row.restored_from) if row.restored_from is not None else None
    except (TypeError, ValueError):
        restored_from = None
    return TextEditEvent(
        version=row.version,
        writer=row.writer,
        at=row.at,
        text=bool(row.text),
        restored_from=restored_from,
    )


async def type_changes_above(
    db: AsyncSession, memory_id: UUID, lowest_version: int
) -> list[tuple[int, str | None]]:
    """The ``updated`` events from ``lowest_version`` up that name ``type`` (#2169).

    Only the type is projected, never another overwritten value. An index
    range read on ``idx_memory_revisions_memory``; type changes are rare, so
    it is normally empty.

    Args:
        db: The read's session.
        memory_id: The memory whose log is read.
        lowest_version: The lowest event version to read.

    Returns:
        ``(version, type)`` per event: the type the memory had just below the
        event — ``prior.type``, or None where erasure marked the type
        unavailable (never today: erasure marks only ``details``).
    """
    result = await db.execute(
        select(MemoryRevision.version, MemoryRevision.prior["type"].astext.label("type")).where(
            MemoryRevision.memory_id == memory_id,
            MemoryRevision.kind == REVISION_KIND_UPDATED,
            MemoryRevision.version >= lowest_version,
            # the scrubbed arm too: a scrubbed field reads as unavailable in
            # ``reconstruct_version``, and ``types_at_versions`` must agree
            revision_changed_field(MemoryRevision, "type", scrubbed=True),
        )
    )
    return [(row.version, row.type) for row in result.all()]


def types_at_versions(
    live_type: str | None,
    type_changes: Iterable[tuple[int, str | None]],
    versions: Iterable[int],
) -> dict[int, str | None]:
    """The type each of ``versions`` had (#2169), by ``reconstruct_version``'s
    rule: the type below the lowest type-naming edit above the version, or
    the live type when no edit above it named one.

    Args:
        live_type: The live row's type.
        type_changes: ``type_changes_above`` pairs (at least every one above
            the lowest of ``versions``).
        versions: The versions to type.

    Returns:
        Version → type; None where the type is unavailable.
    """
    lowest_first = sorted(type_changes, key=lambda change: change[0])
    return {
        version: next((t for v, t in lowest_first if v > version), live_type)
        for version in versions
    }


def revision_item(row: Any, *, caller_ids: frozenset[str], readable: bool = True) -> dict[str, Any]:
    """One ``list_revisions`` item. Never a member's sub: ``by_you`` says
    whether the caller (or an account linked to them) wrote the event, and
    the agent and session of an event show only on the caller's own.

    ``readable=False`` (#2169): the caller may not read a version an
    ``updated`` event connects (``reference`` answers not-found for it), so
    the event names no changed field; the event itself stays, so versions
    stay dense and paging is the same for every caller.
    """
    by_you = row.actor_user_id in caller_ids
    names = changed_fields(row.prior) if row.kind == REVISION_KIND_UPDATED and readable else []
    item: dict[str, Any] = {
        "version": row.version,
        "kind": row.kind,
        "at": row.at,
        "changed_fields": names,
        "writer": row.writer,
        "by_you": by_you,
    }
    if by_you:
        if row.agent_id is not None:
            item["agent_id"] = str(row.agent_id)
        if row.session_id is not None:
            item["session_id"] = row.session_id
    return item
