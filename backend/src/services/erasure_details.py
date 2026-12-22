"""Revision-log erasure: strip an erased subject's ``details`` (#2043, #2242).

An ``updated`` row of ``memory_revisions`` holds in ``prior`` the values its
edit OVERWROTE, so the ``details`` a subject wrote sit in the prior of the
next edit that changed ``details`` after theirs — not in the subject's own
row, whose prior is the previous writer's — and, since every write replaces
the whole dict, in the priors of every later edit that carried their keys
unchanged. On memories others authored the restore and the strip work per
top-level key (#2275): ``details_provenance`` replays each memory's log and
attributes every key's value to whoever introduced it. That replay replaces
the whole-value walk of #2244 / #2266 (and its ``undone_by`` block heuristic
for session rollbacks from before #2266: a value match instead, exact unless
the rolled-back session itself re-wrote a key to an earlier value).

Module functions, no service instance, so that account erasure
(``AccountErasureService._erase_memory_revisions``), restoring an erased
editor's live details on another author's memory (#2244) and re-processing
past erasures by pseudonym (#2243) share one definition:

- ``strip_subject_details(db, subject, *, existed_at, dry_run)`` — a
  function of ONE subject string: the raw sub during erasure, the stored
  salted pseudonym afterwards (``memories.user_id`` and
  ``memory_revisions.actor_user_id`` both carry it once erasure ran), with
  ``existed_at`` = the erasure's ``memory_scrub_at`` (or completion) on such
  a re-run. Idempotent: a re-run matches no row.
- ``pseudonymize_revision_actor(db, user_id, pseudonym)`` — takes the raw sub
  only; a re-run by pseudonym never calls it (it would hash the hash).
- ``restore_editor_details(db, subject, *, actor, dry_run)`` (#2244) — where
  the subject wrote live ``details`` keys of a memory someone else authored,
  put each back to the value from before their write (per key since #2275:
  a later member's whole-dict edit that carried the key unchanged does not
  make it theirs). Like the strip, a function of one subject string;
  ``actor`` is always the pseudonym. Each restore writes a ``writer='erasure'``
  row whose prior is ``{"details": <the overwritten value minus the
  subject's keys>, "erased_details_keys": <their digests>, "restored_from":
  <version>, "details_restored_from": <key digest to version>}``
  (#2393; the per-key map takes precedence over the scalar; before v0.129.0:
  ``{"erased": ["details"], "restored_from": <version>}``).
- ``erase_subject_details(db, subject, ...)`` (#2268) — the restore, then
  the strip, from one read of the logs under the memory locks and one
  ``details_provenance.plan_details_erasure`` (#2275): what the live
  erasure and the re-run call.
- ``sync_restored_payloads(db, syncs, report)`` (#2266) — the restored
  memories' vector payloads, patched after the caller's commit: no
  vector-store call happens while the subject's memories are locked.
  ``restored_payload_syncs`` and ``record_resynced_payloads`` (#2302) — the
  same for a run interrupted after its Postgres commit: the restored set read
  back from the log, and the outcome recorded on its request row (the
  sweep's re-drive and the re-run's backstop).
- ``erased_pseudonyms(db)`` (#2243, #2268) — every member whose erasure ran
  in Postgres, the restore's ``erased_actors``.
- ``pseudonymize_audit_logs(db, user_id, addresses)`` (#2287) — the subject's
  own ``audit_logs`` rows: called inside the erasure's Postgres transaction,
  and by the re-run for rows an erasure on v0.124.x or before left behind.
- ``pseudonymize_audit_mentions(db, addresses, subs=...)`` (#2298) — other
  actors' rows that name the subject by an exact ``user_email`` or
  ``resource = 'user:'||email`` value; ``pseudonymize_audit_trail`` runs
  both under one id-ordered lock (the live erasure and the re-run).
- ``email_holdings(db, subject_ids, now=..., tenures=...)`` (#2359) — which
  addresses the subject held, and when, rebuilt from existing data: the
  subject's email-sync audit rows (their HMACs survive erasure), the
  account's creation or first audit row, the erasure requests' times.
  An address is matched on another actor's row only inside the subject's
  holding window and outside every interval another account is known to
  have held it (``HeldAddress``, ``held_at``). Limits (fail closed): a
  holding whose start, end or plaintext cannot be told is left raw and
  counted (``not_recovered``; a rotated ``AUDIT_HMAC_KEY`` matches no old
  HMAC); a row inside another holder's interval is left raw and counted
  (``count_audit_mentions_kept``); rows an earlier run rewrote without a
  time bound (before v0.134.0) cannot be told apart any more and stay as
  they are.
- #3168: the e-mail addresses at ``user_metadata`` keys
  (``AUDIT_ADDRESS_METADATA_KEYS``: the address an admin acted under, by
  ``held_at`` like ``user_email``; ``AUDIT_INVITEE_METADATA_KEYS``: an old
  invitation's ``target``, ignoring case, also before the holding back to
  the previous known holder, ``invitee_spans``; only as typed while another
  account is known to hold a case variant) become the address's
  pseudonym in the same lock phase (``pseudonymize_audit_trail``), counted
  and kept by the same rules — an admin key also outside the time rule
  where the row itself identifies the subject (``_address_identified``);
  ``recover_addresses`` reads their values when the scalar columns no
  longer name an address.
- ``clear_audit_request_metadata`` / ``pseudonymize_erasure_audit_initiator``
  (#2345) — the re-run's sweep of the rows that already carry the
  pseudonym: no IP / user agent, and the ``account_erasure`` row's
  ``initiated_by`` the pseudonym where it was the subject's sub.
- ``erasure_pseudonym(value)`` and ``pseudonymized_request_values(account_id,
  initiated_by)`` (#2288) — the one salted pseudonym, and the values every
  writer of an erasure request row sets once its subject is erased (the
  live erasure's handler, sweep and finalize, and the re-run's repair).
  An admin's id in ``initiated_by`` stays until that admin's own erasure:
  ``pseudonymize_request_initiator`` (#3214) then writes the admin's
  pseudonym on the requests they started for other subjects, and
  ``orphaned_request_initiators`` finds the ids an erasure before the fix
  left there. #3222: the same statement pseudonymizes the subject's own
  earlier requests that ended without an erasure (cancelled, or failed
  before the Postgres step), and the re-run's lookup finds their raw ids
  too. ``pseudonym_salt_note()`` (#2598) — the salt's fingerprint each of
  those writers stamps on the row, which ``cli.rekey_erasure_pseudonyms``
  reads after a salt rotation.

Scope and locks (#2242): every statement reaches the log only through the
subject's own rows (``subject_memory_ids``), never by scanning every
tenant's ``prior``. The subject's memories are locked first, in id order
(``lock_subject_memories``); then each revision statement locks its rows in
ascending ``id`` through an ordered ``FOR UPDATE`` subquery
(``.claude/rules/backend.md``), waiting on a held row rather than skipping
it.
"""

from __future__ import annotations

import copy
import re
from collections import defaultdict
from collections.abc import AsyncIterator, Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any, NamedTuple, cast
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    ColumnElement,
    CompoundSelect,
    Select,
    Text,
    and_,
    any_,
    bindparam,
    case,
    exists,
    false,
    func,
    literal,
    null,
    or_,
    select,
    true,
    type_coerce,
    union,
    update,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from sqlalchemy.orm.util import AliasedClass

from config.constants import ERASED_AUTHOR_EMBEDDING_ERROR
from config.settings import get_settings
from db.qdrant import update_memory_payload_in_qdrant
from models.auth import APIKey, AuditLog, Context, User
from models.erasure import (
    FAILURE_AFTER_POSTGRES_COMMIT,
    FAILURE_PREFIX_BILLING_CONTRACT,
    FAILURE_PREFIX_LOCK_CONFLICT,
    FAILURE_PREFIX_VECTOR_STORE,
    FAILURE_PREFIX_WORKSPACE_TRANSFER,
    FAILURE_REASON_REMOVED,
    NOTE_PSEUDONYM_SALT_KEY,
    NOTE_PSEUDONYMIZED_KEY,
    STATUS_CANCELLED,
    STATUS_COMPLETE,
    STATUS_FAILED,
    STATUS_IN_PROGRESS,
    ErasureRequest,
)
from models.memory import (
    MEMORY_TYPE_TIME,
    REVISION_KIND_UPDATED,
    REVISION_WRITER_ERASURE,
    Memory,
    MemoryRevision,
)
from services.details_provenance import (
    DetailsEdit,
    DetailsErasurePlan,
    PriorStrip,
    plan_details_erasure,
)
from services.memory_origin import marked_as
from services.memory_versions import (
    PRIOR_DETAILS_RESTORED_FROM_KEY,
    PRIOR_ERASED_DETAILS_KEYS_KEY,
    PRIOR_ERASED_KEY,
    PRIOR_RESTORED_FROM_KEY,
    PRIOR_SCRUBBED_KEY,
    record_revision,
    revision_changed_field,
)
from services.payload_sync import (
    PlannedPatch,
    RequeueEmbeddingOnFailure,
    sync_payloads_after_commit,
)
from services.write_provenance import WriteProvenance
from utils.datetime import to_naive_utc, to_utc_iso, utcnow
from utils.hashing import SHA256_HEX_PATTERN, hmac_sha256_hex, sha256_hex
from utils.logger import get_logger
from utils.time_trigger import TriggerValidationError, normalize_trigger, trigger_window

logger = get_logger(__name__)

_PSEUDONYM = re.compile(SHA256_HEX_PATTERN)


def is_pseudonym(value: str) -> bool:
    """``value`` has the shape of the salted sha256 pseudonym (64 hex)."""
    return _PSEUDONYM.fullmatch(value) is not None


def current_pseudonym_salt() -> str:
    """The salt pseudonyms are derived with now: ``AUDIT_PSEUDO_SALT``, looked
    up through ``services.account_erasure_service._audit_salt`` at call time (a
    lazy import: that module imports this one; tests patch it there)."""
    from services import account_erasure_service

    return account_erasure_service._audit_salt()


def erasure_pseudonym(value: str) -> str:
    """The salted sha256 pseudonym an erasure stores for ``value`` (a raw sub).

    The one derivation: ``AccountErasureService._pseudonym`` delegates here,
    as do the request row's values (``pseudonymized_request_values``) and the
    audit-log hashes of the subject's sub and email (``pseudonymize_audit_logs``,
    the ``account_erasure`` audit row; #2288); ``reprocess_erasures`` derives
    the pseudonym of a request row that failed after its Postgres step on a
    version before v0.124.0 and still stores the raw sub (#2268). The re-key
    after a salt rotation (#2598, ``cli.rekey_erasure_pseudonyms``) stores the
    pseudonym of the stored pseudonym. The salt is ``current_pseudonym_salt``'s.
    """
    return sha256_hex(value, salt=current_pseudonym_salt())


# #2598: the domain of ``pseudonym_salt_fingerprint`` and its length (hex digits)
PSEUDONYM_SALT_FINGERPRINT_DOMAIN = "erasure-pseudonym-salt"
PSEUDONYM_SALT_FINGERPRINT_LENGTH = 16


def pseudonym_salt_fingerprint(salt: str | None = None) -> str:
    """Which salt a request row's pseudonyms were derived with (#2598).

    ``sha256(salt + "erasure-pseudonym-salt")``, its first 16 hex digits:
    tells two salts apart without naming either. Domain-separated from every
    pseudonym (the input is a constant, never an identifier), so it says
    nothing a stored pseudonym and a known sub do not already say.

    Args:
        salt: The salt; None for the current one (``current_pseudonym_salt``).
    """
    if salt is None:
        salt = current_pseudonym_salt()
    return sha256_hex(PSEUDONYM_SALT_FINGERPRINT_DOMAIN, salt=salt)[
        :PSEUDONYM_SALT_FINGERPRINT_LENGTH
    ]


def pseudonym_salt_note() -> dict[str, str]:
    """``{NOTE_PSEUDONYM_SALT_KEY: <the current salt's fingerprint>}`` (#2598):
    what every writer of ``pseudonymized_request_values`` merges into the
    row's ``deleted_data_summary`` in the same UPDATE, so the re-key after a
    salt rotation knows which rows are under another salt."""
    return {NOTE_PSEUDONYM_SALT_KEY: pseudonym_salt_fingerprint()}


def pseudonymized_request_values(account_id: str, initiated_by: str | None) -> dict[str, Any]:
    """The UPDATE values that pseudonymize an erasure request row (#2288).

    One definition for every writer that pseudonymizes a request row once
    its subject is erased: ``_finalize``, ``_execute``'s failure handler
    after the Postgres commit (#2268), the sweep's interrupted / user-row-gone
    branch (#2286), ``reprocess_erasures``'s ``_repair`` /
    ``_repair_note_row``, and (#3222) ``pseudonymize_request_initiator`` on
    the subject's earlier requests that ended without an erasure. Each of
    them also merges ``pseudonym_salt_note()`` into the row's
    ``deleted_data_summary`` (#2598).

    ``user_id`` (always the subject, ``account_id``) becomes
    ``erasure_pseudonym(account_id)`` and the request metadata
    (``ip_address``/``user_agent``) is cleared. ``initiated_by`` becomes the
    pseudonym only when the subject started the request (self-service); an
    admin's id is accountability evidence and stays until that admin's own
    erasure (``pseudonymize_request_initiator``, #3214), so a writer that
    read the row before that erasure never puts the raw id back: the key is
    left out of the values.

    Args:
        account_id: The subject's raw sub, as the row stores it.
        initiated_by: The row's ``initiated_by`` when the caller has read it:
            the decision is made here, and an admin's id is left out of the
            values. ``None`` when the caller has not read the row (the
            re-run's repair): the column decides in SQL by the same rule
            (``initiated_by`` is NOT NULL, so the ``coalesce`` never sees a
            NULL of its own).

    Returns:
        The values for ``update(ErasureRequest)``.
    """
    pseudonym = erasure_pseudonym(account_id)
    values: dict[str, Any] = {"user_id": pseudonym, "ip_address": None, "user_agent": None}
    if initiated_by is None:
        values["initiated_by"] = func.coalesce(
            func.nullif(ErasureRequest.initiated_by, account_id), pseudonym
        )
    elif initiated_by == account_id:
        values["initiated_by"] = pseudonym
    return values


def _initiated_for_others(sub: str, *, orphaned_only: bool) -> ColumnElement[bool]:
    """The request rows ``sub`` started for another subject (#3214): an exact
    match, so an ``operator:<address>`` principal never matches, and the
    subject's own rows (self-service included) are left out. ``orphaned_only``
    (the re-run): only while no user row has ``sub``, checked in the
    statement that reads the rows."""
    predicate = (ErasureRequest.initiated_by == sub) & (ErasureRequest.user_id != sub)
    if orphaned_only:
        predicate = predicate & ~exists().where(User.user_id == sub)
    return predicate


def _closed_without_erasure() -> ColumnElement[bool]:
    """A request that ended without erasing anything (#3222): ``cancelled``,
    or ``failed`` before its Postgres step committed (no ``postgres`` in its
    summary). A ``failed`` row with ``postgres`` ran: its own writers (the
    failure handler, the sweep, the re-run's ``_repair``) pseudonymize it."""
    return (ErasureRequest.status == STATUS_CANCELLED) | (
        (ErasureRequest.status == STATUS_FAILED) & ~ran_in_postgres()
    )


# The ``failure_reason`` prefixes whose whole text the failure handler builds
# from fixed words, workspace ids, a step name and an exception class.
_STRUCTURED_FAILURE_PREFIXES = (
    FAILURE_AFTER_POSTGRES_COMMIT,
    FAILURE_PREFIX_BILLING_CONTRACT,
    FAILURE_PREFIX_WORKSPACE_TRANSFER,
    FAILURE_PREFIX_LOCK_CONFLICT,
)


def _closed_failure_reason() -> ColumnElement[Any]:
    """``failure_reason`` of a closed request being pseudonymized (#3222
    review): the generic failure handler stores the exception text, and that
    can name the account (a database error before ``hide_parameters``, a
    Redis key), as the handler after the commit and the re-run's ``_repair``
    already note. A structured reason stays; a vector-store reason keeps its
    prefix and attempt count (the exception text follows them); any other
    text becomes ``FAILURE_REASON_REMOVED`` (``failure_kind`` stays
    ``other``); NULL stays NULL."""
    reason = ErasureRequest.failure_reason
    vector_store = "^" + re.escape(FAILURE_PREFIX_VECTOR_STORE) + "[0-9]+ attempts"
    return case(
        (reason.is_(None), null()),
        (
            or_(*(reason.startswith(p, autoescape=True) for p in _STRUCTURED_FAILURE_PREFIXES)),
            reason,
        ),
        (
            reason.startswith(FAILURE_PREFIX_VECTOR_STORE, autoescape=True),
            func.coalesce(
                func.substring(reason, literal(vector_store)),
                literal(FAILURE_PREFIX_VECTOR_STORE),
            ),
        ),
        else_=literal(FAILURE_REASON_REMOVED),
    )


def _own_closed(sub: str, *, request_id: UUID | None, orphaned_only: bool) -> ColumnElement[bool]:
    """The subject's own earlier requests that ended without an erasure
    (#3222, ``_closed_without_erasure``) and still store ``sub``. Never the
    caller's own request row (``request_id``: ``_finalize``, the failure
    handler or the sweep writes it), never an open request (cancel, confirm
    and the sweep look it up by the raw id). ``orphaned_only`` as in
    ``_initiated_for_others``."""
    predicate = (ErasureRequest.user_id == sub) & _closed_without_erasure()
    if request_id is not None:
        predicate = predicate & (ErasureRequest.id != request_id)
    if orphaned_only:
        predicate = predicate & ~exists().where(User.user_id == sub)
    return predicate


class RequestRowCounts(NamedTuple):
    """``pseudonymize_request_initiator``'s result: the rows rewritten (or
    that would be)."""

    # other subjects' requests the subject started (#3214)
    initiators: int
    # the subject's own cancelled / failed-before-commit requests (#3222)
    closed: int


async def pseudonymize_request_initiator(
    db: AsyncSession,
    sub: str,
    pseudonym: str,
    *,
    request_id: UUID | None = None,
    orphaned_only: bool = False,
    dry_run: bool = False,
) -> RequestRowCounts:
    """The request rows that still name an erased subject, in the caller's
    transaction: ``pseudonym`` in ``initiated_by`` of every request row ``sub``
    started for another subject, in any status (#3214), and the subject's
    own earlier requests that ended without an erasure (#3222,
    ``_own_closed``) pseudonymized by ``pseudonymized_request_values``, with
    the salt's fingerprint merged into their summary (``pseudonym_salt``: on
    such a row, the mark that it was pseudonymized; status and times stay,
    ``failure_reason`` keeps only its structured part,
    ``_closed_failure_reason``). The two sets are disjoint (``user_id`` is
    ``sub`` on one, not on the other).

    Lock order: the request rows come last, after ``audit_logs``. The rows
    are locked in ONE statement in id order, ``request_id`` (the caller's own
    request row) among them: a run that took its own row first and the
    others after could deadlock with a second admin's erasure of this one
    (each holding its own row, waiting on the other's) — today the identity
    link lock serializes the Postgres steps of two erasures anyway — and the
    re-run (``cli.reprocess_erasures``) takes them in the same place. A row
    being rewritten by another transaction is waited on; Postgres re-checks
    the predicate on the row version that transaction committed.

    Args:
        db: The session.
        sub: The erased account's raw id.
        pseudonym: Its erasure pseudonym (``erasure_pseudonym(sub)``, also
            what ``pseudonymized_request_values`` writes on the closed rows).
        request_id: The caller's own request row, locked in the same
            statement (never rewritten here unless it matches; never one of
            the closed rows).
        orphaned_only: The re-run (``cli.reprocess_erasures``): only while no
            user row has ``sub`` (an account signed up again is the new
            account's; ``_initiated_for_others``, ``_own_closed``).
        dry_run: Count only; lock and write nothing.

    Returns:
        The rows rewritten (would be rewritten), per set.
    """
    started = _initiated_for_others(sub, orphaned_only=orphaned_only)
    closed = _own_closed(sub, request_id=request_id, orphaned_only=orphaned_only)
    if dry_run:
        counts = [
            (await db.scalar(select(func.count()).select_from(ErasureRequest).where(arm))) or 0
            for arm in (started, closed)
        ]
        return RequestRowCounts(*counts)
    scope = started | closed
    if request_id is not None:
        scope = (ErasureRequest.id == request_id) | scope
    rows = (
        await db.execute(
            select(ErasureRequest.id, started.label("started"), closed.label("closed"))
            .where(scope)
            .order_by(ErasureRequest.id)
            .with_for_update(of=ErasureRequest)
        )
    ).all()
    named = [row.id for row in rows if row.started]
    ended = [row.id for row in rows if row.closed]
    # no UPDATE when none matches: the run's request writes are counted
    if named:
        await db.execute(
            update(ErasureRequest)
            .where(ErasureRequest.id.in_(named))
            .values(initiated_by=pseudonym)
            .execution_options(synchronize_session=False)
        )
    if ended:
        await db.execute(
            update(ErasureRequest)
            .where(ErasureRequest.id.in_(ended))
            .values(
                # ``initiated_by`` decided in SQL: an admin's id stays
                **pseudonymized_request_values(sub, None),
                failure_reason=_closed_failure_reason(),
                deleted_data_summary=merged_request_summary(pseudonym_salt_note()),
            )
            .execution_options(synchronize_session=False)
        )
    return RequestRowCounts(len(named), len(ended))


async def pseudonymize_reclaimed_requests(
    db: AsyncSession, reclaimed: Sequence[tuple[UUID, str]]
) -> int:
    """Pseudonymize the stale ``pending`` rows the sweep just cancelled
    (``reclaimed``: id and stored ``user_id``) whose subject is erased
    (#3222 review), in the caller's transaction, by
    ``pseudonymized_request_values`` with the salt's fingerprint merged in.

    Such a row is a self-service filing that raced the subject's erasure: it
    loaded the user before the Postgres commit and inserted after the run
    finalized, so it was open when the erasure rewrote the subject's closed
    requests (``pseudonymize_request_initiator``), and no later step of that
    erasure sees it. Erased: no user row has the id, and a request of it ran
    in Postgres — a finalized one storing the pseudonym, or one that failed
    after its commit before v0.124.0 and still stores the raw id
    (``unrepaired_erasure``; an interrupted ``in_progress`` row never sits
    next to a ``pending`` one, the one-active-request index forbids it). An
    id in use again is the new account's and stays.

    The rows were locked by the caller's UPDATE: no new request row is
    locked here.

    Returns:
        The rows rewritten.
    """
    by_sub: dict[str, list[UUID]] = defaultdict(list)
    for request_id, sub in reclaimed:
        by_sub[sub].append(request_id)
    if not by_sub:
        return 0
    pseudonyms = {erasure_pseudonym(sub): sub for sub in by_sub}
    ran = set(
        (
            await db.scalars(
                select(ErasureRequest.user_id)
                .where(
                    (ErasureRequest.user_id.in_(list(pseudonyms)) & finalized_erasure())
                    | (ErasureRequest.user_id.in_(list(by_sub)) & ran_in_postgres())
                )
                .distinct()
            )
        ).all()
    )
    erased = {pseudonyms.get(value, value) for value in ran}
    if erased:
        erased -= set(
            (await db.scalars(select(User.user_id).where(User.user_id.in_(list(erased))))).all()
        )
    rewritten = 0
    for sub in sorted(erased):
        result = await db.execute(
            update(ErasureRequest)
            .where(
                ErasureRequest.id.in_(by_sub[sub]),
                ErasureRequest.user_id == sub,
                ErasureRequest.status == STATUS_CANCELLED,
            )
            .values(
                **pseudonymized_request_values(sub, None),
                deleted_data_summary=merged_request_summary(pseudonym_salt_note()),
            )
            .execution_options(synchronize_session=False)
        )
        rewritten += cast(CursorResult[Any], result).rowcount or 0
    return rewritten


async def orphaned_request_initiators(
    db: AsyncSession, pseudonyms: Collection[str]
) -> dict[str, str]:
    """The raw account ids in ``erasure_requests.initiated_by`` of other
    subjects' requests (#3214) or in ``user_id`` of a subject's own request
    that ended without an erasure (#3222, ``_closed_without_erasure``), whose
    pseudonym is one of ``pseudonyms`` and that no user row has, by pseudonym
    (the re-run's lookup, like
    ``force_transfer_erasure.orphaned_force_transfer_subs``). A value that is
    itself one of ``pseudonyms`` is not hashed again, and an id in use again
    is the new account's and never returned."""
    if not pseudonyms:
        return {}
    rows = await db.execute(
        union(
            select(ErasureRequest.initiated_by.label("sub")).where(
                ErasureRequest.initiated_by != ErasureRequest.user_id,
                ~exists().where(User.user_id == ErasureRequest.initiated_by),
            ),
            select(ErasureRequest.user_id.label("sub")).where(
                _closed_without_erasure(),
                ~exists().where(User.user_id == ErasureRequest.user_id),
            ),
        )
    )
    found: dict[str, str] = {}
    for (sub,) in rows:
        if not sub or sub in pseudonyms:
            continue
        candidate = erasure_pseudonym(sub)
        if candidate in pseudonyms:
            found[candidate] = sub
    return found


# ---------------------------------------------------------------------------
# #2359: which addresses the subject held, and when
# ---------------------------------------------------------------------------

# ``RoleManager._sync_existing_user``'s row: the one writer of ``users.email``
# after sign-up (``auth/roles.py``), with the HMACs of the old and new address
EMAIL_SYNC_ACTION = "oauth_user_email_synced"
# The erasure's own audit row (``AccountErasureService._write_audit_log``) and
# the re-run's (``cli.reprocess_erasures``): written under the pseudonym, never
# the subject's own activity, so never the start of a holding (#2359)
ERASURE_AUDIT_ACTION = "account_erasure"
REPROCESS_AUDIT_ACTION = "account_erasure_reprocess"
ERASURE_WRITER_ACTIONS = (ERASURE_AUDIT_ACTION, REPROCESS_AUDIT_ACTION)
# the ``resource`` prefix of a row about a member (``user:{email}``)
USER_RESOURCE_PREFIX = "user:"
# the ``resource`` of the erasure's and the re-run's own audit rows: this
# prefix and the first 16 hex digits of the subject's pseudonym
ERASURE_RESOURCE_PREFIX = "user_pseudonym:"
# the sweep's crash cutoff (``sweep_pending_erasures``): a run is over by then
ERASURE_RUN_CUTOFF = timedelta(hours=1)

# closed ``[start, end]`` on ``audit_logs.created_at`` (naive UTC); None is unbounded
Interval = tuple[datetime | None, datetime | None]


@dataclass(frozen=True)
class HeldAddress:
    """An address the subject held: when, and when other accounts held it.

    ``windows``: the subject's holdings. ``excluded``: intervals another
    account is known (or, with an unknown bound, assumed) to have held the
    same address; a row inside one is left alone even inside a window — an
    instant both share goes to the other holder (fail closed) — unless it is
    one of ``owners``' (the subject's ids): within the subject's holding the
    address was theirs (``users.email`` is unique), so an over-wide estimate
    of another holder never keeps the subject's own row. ``uncertain``: a
    span before a re-run tenure's first audit row, where the subject may or
    may not have held its first address already — rows there are left raw
    and counted (``count_audit_mentions_kept``), not rewritten.
    """

    email: str
    windows: tuple[Interval, ...]
    excluded: tuple[Interval, ...] = ()
    owners: tuple[str, ...] = ()
    uncertain: tuple[Interval, ...] = ()


@dataclass(frozen=True)
class EmailHoldings:
    """``email_holdings``'s result: the addresses, and what it could not tell."""

    addresses: tuple[HeldAddress, ...] = ()
    # holdings left raw: an earlier address whose HMAC matches no value in
    # the table (no row names it in plaintext, or the key changed), a holding
    # with an unknown start or end, a break in the sync chain — counts only,
    # never a value
    not_recovered: int = 0

    @property
    def emails(self) -> list[str]:
        return [address.email for address in self.addresses]


@dataclass(frozen=True)
class Tenure:
    """One life of the subject's account under its ids (#2359).

    The live erasure passes one live tenure: ``email`` (``users.email``) and
    ``start`` (``users.created_at``), held until ``now``. The re-run passes
    one per erasure request of the pseudonym: ``end`` (``erasure_end``) and
    ``email_hash`` (its ``user_email_hash``); the start is the subject's
    first audit row after the previous tenure's end. An account erased,
    re-created under the same sub and erased again has two.
    """

    end: datetime | None = None
    start: datetime | None = None
    email: str | None = None
    email_hash: str | None = None

    @property
    def live(self) -> bool:
        return self.email is not None


@dataclass(frozen=True)
class AddressRecovery:
    """Plaintext addresses found in ``audit_logs``, by HMAC and by sha256."""

    by_hmac: Mapping[str, str] = field(default_factory=dict)
    by_sha256: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class _Sync:
    at: datetime
    id: int
    user_id: str
    old: str | None
    new: str | None


def erasure_end(
    summary: Mapping[str, Any] | None,
    completed_at: datetime | None,
    started_at: datetime | None = None,
) -> datetime | None:
    """When an erasure ran, naive UTC: the re-run's bound of the authored
    strip arm (``_authored_by``) and the end of the subject's last address
    holding in a re-run (#2359).

    ``memory_scrub_at`` (#2268): when the erasure locked the subject's
    memories — every row it saw is older, every later edit waited for its
    commit. A request from before v0.124.0 has only ``completed_at``, a few
    statements later (a row written in between holds at most the scrubbed
    value; erring that way only marks it). A request that failed after its
    Postgres step before v0.124.0 has neither: its ``started_at`` plus an
    hour (#2268 review) — the sweep's own crash cutoff, so the scrub ran
    before it and every row the erasure saw is older. Rows surviving members
    wrote on the subject's memories within that hour are stripped and marked
    too; later ones are left alone. Without ``started_at``, no bound."""
    scrubbed = memory_scrub_at(summary)
    if scrubbed is not None:
        return scrubbed
    if completed_at is not None:
        return to_naive_utc(completed_at)
    if started_at is not None:
        return to_naive_utc(started_at) + ERASURE_RUN_CUTOFF
    return None


def _holder_end(
    summary: Mapping[str, Any] | None,
    completed_at: datetime | None,
    started_at: datetime | None,
) -> datetime | None:
    """The latest moment ANOTHER erased account may have held its address:
    the widest of ``erasure_end``'s bounds (fail closed)."""
    bounds = [
        to_naive_utc(value)
        for value in (
            completed_at,
            started_at + ERASURE_RUN_CUTOFF if started_at is not None else None,
            memory_scrub_at(summary, strict=False),
        )
        if value is not None
    ]
    return max(bounds) if bounds else None


async def recover_addresses(
    db: AsyncSession,
    *,
    hmacs: Collection[str] = (),
    sha256s: Collection[str] = (),
    near: Collection[str] = (),
) -> AddressRecovery:
    """The plaintext addresses among the ``user_email`` values and ``user:``
    resources of ``audit_logs`` whose ``AUDIT_HMAC_KEY`` HMAC is in ``hmacs``
    (an email sync's ``old_value_hash`` / ``new_value_hash``) or whose
    unsalted sha256 is in ``sha256s`` (a request's ``user_email_hash``).
    When a digest is still missing after those, the values at the address
    keys of ``user_metadata`` (#3168: ``AUDIT_ADDRESS_METADATA_KEYS``,
    ``AUDIT_INVITEE_METADATA_KEYS``), each as stored and lower-cased, the
    form whose digest matched kept; a value with U+0000 or that does not
    encode as UTF-8 is skipped. Only then: the common live erasure finds
    every address among the scalar values and reads no JSON.

    The values are streamed distinct (the HMAC needs the key, so it is
    computed here, not in SQL); only matches are kept, nothing is logged. A
    value no row carries any more (already pseudonymized) or an HMAC under a
    rotated key matches nothing. ``near`` (the live erasure: the subject's
    ids): the rows of those ids first, by the ``user_id`` index — the
    addresses the subject acted under — and the whole table only for what
    they did not name, so an erasure inside its Postgres transaction scans
    ``audit_logs`` only when it must.
    """
    hmacs, sha256s = set(hmacs), set(sha256s)
    if not hmacs and not sha256s:
        return AddressRecovery()
    key = get_settings().audit_hmac_key
    by_hmac: dict[str, str] = {}
    by_sha256: dict[str, str] = {}
    scopes: list[ColumnElement[bool] | None] = []
    if near:
        scopes.append(AuditLog.user_id.in_(sorted(set(near))))
    scopes.append(None)
    checked: set[str] = set()
    for scope in scopes:
        if set(by_hmac) >= hmacs and set(by_sha256) >= sha256s:
            break
        async for value in _audit_values(db, scope):
            if value in checked:
                continue
            if scope is not None:
                checked.add(value)
            if hmacs and (digest := hmac_sha256_hex(value, key)) in hmacs:
                by_hmac[digest] = value
            if sha256s and (digest := sha256_hex(value)) in sha256s:
                by_sha256[digest] = value
    if not (set(by_hmac) >= hmacs and set(by_sha256) >= sha256s):
        # #3168: an address that survives only at a metadata key (the
        # scalar values of an account erased since v0.134.0 are pseudonyms)
        async for value in _audit_metadata_address_values(db):
            # as stored, then lower-cased (an invitation's target is typed)
            for form in dict.fromkeys((value, value.lower())):
                if hmacs and (digest := hmac_sha256_hex(form, key)) in hmacs:
                    by_hmac.setdefault(digest, form)
                if sha256s and (digest := sha256_hex(form)) in sha256s:
                    by_sha256.setdefault(digest, form)
    return AddressRecovery(by_hmac, by_sha256)


def _text_value(value: str) -> bool:
    """``value`` can be an account's address or sub: legacy JSON accepts
    U+0000 and lone surrogates, a UTF-8 ``VARCHAR`` holds neither."""
    if "\x00" in value:
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


async def _audit_metadata_address_values(db: AsyncSession) -> AsyncIterator[str]:
    """The distinct values at the address keys (``AUDIT_ADDRESS_METADATA_KEYS``,
    ``AUDIT_INVITEE_METADATA_KEYS``) of their actions' rows: action-scoped on
    the indexed column, whole JSON read in Python (#2348)."""
    rows = await db.stream(
        select(AuditLog.action, AuditLog.user_metadata).where(
            AuditLog.action.in_(AUDIT_ADDRESS_ACTIONS), AuditLog.user_metadata.is_not(None)
        ),
        execution_options={"yield_per": 500},
    )
    seen: set[str] = set()
    async for action, metadata in rows:
        for value, _invitee in audit_metadata_addresses(action, metadata):
            if value and value not in seen and _text_value(value):
                seen.add(value)
                yield value


async def _audit_values(db: AsyncSession, scope: ColumnElement[bool] | None) -> AsyncIterator[str]:
    """The distinct ``user_email`` values and ``user:`` resource names of the
    ``audit_logs`` rows ``scope`` matches (every row without one)."""
    named = func.substr(AuditLog.resource, len(USER_RESOURCE_PREFIX) + 1)
    emails = select(AuditLog.user_email.label("value"))
    resources = select(named.label("value")).where(
        AuditLog.resource.startswith(USER_RESOURCE_PREFIX, autoescape=True)
    )
    if scope is not None:
        emails, resources = emails.where(scope), resources.where(scope)
    values = union(emails, resources).subquery()
    rows = await db.stream(select(values.c.value), execution_options={"yield_per": 500})
    async for (value,) in rows:
        if value:
            yield value


async def email_sync_hashes(db: AsyncSession, subject_ids: Collection[str]) -> set[str]:
    """Every HMAC on the email-sync rows of ``subject_ids`` (what
    ``recover_addresses`` must look for to rebuild their history)."""
    if not subject_ids:
        return set()
    rows = await db.execute(
        select(AuditLog.old_value_hash, AuditLog.new_value_hash).where(
            AuditLog.action == EMAIL_SYNC_ACTION, AuditLog.user_id.in_(sorted(set(subject_ids)))
        )
    )
    return {digest for pair in rows.all() for digest in pair if digest}


async def _sync_rows(db: AsyncSession, predicate: ColumnElement[bool]) -> list[_Sync]:
    rows = await db.execute(
        select(
            AuditLog.created_at,
            AuditLog.id,
            AuditLog.user_id,
            AuditLog.old_value_hash,
            AuditLog.new_value_hash,
        )
        .where(AuditLog.action == EMAIL_SYNC_ACTION, predicate)
        .order_by(AuditLog.created_at, AuditLog.id)
    )
    return [_Sync(*row) for row in rows.all()]


async def _first_activity(
    db: AsyncSession, subject_ids: Sequence[str], after: datetime | None, until: datetime
) -> datetime | None:
    """The subject's first audit row in ``(after, until]``: one it acted in
    or one about it by id (``user:{id}``), not an erasure's own row."""
    stmt = select(func.min(AuditLog.created_at)).where(
        AuditLog.user_id.in_(subject_ids)
        | AuditLog.resource.in_([f"{USER_RESOURCE_PREFIX}{i}" for i in subject_ids]),
        AuditLog.action.not_in(ERASURE_WRITER_ACTIONS),
        AuditLog.created_at <= until,
    )
    if after is not None:
        stmt = stmt.where(AuditLog.created_at > after)
    return (await db.execute(stmt)).scalar_one_or_none()


def _held_intervals(
    events: Sequence[_Sync], digest: str, *, floor: datetime | None, cap: Sequence[datetime]
) -> list[Interval]:
    """One account's holdings of the address with HMAC ``digest`` from its
    sync rows: from a row that set it to the next that changed it away. An
    unknown start is ``floor`` (its ``users.created_at``, else unbounded),
    an open end the first of ``cap`` (its erasures' ends) after the start,
    else unbounded."""
    out: list[Interval] = []
    opened: datetime | None = None
    is_open = False
    for event in events:
        if event.new == digest:
            opened, is_open = event.at, True
        elif event.old == digest:
            out.append((opened if is_open else floor, event.at))
            is_open = False
    if is_open and opened is not None:
        out.append((opened, next((end for end in sorted(cap) if end >= opened), None)))
    return out


async def email_holdings(
    db: AsyncSession,
    subject_ids: Collection[str],
    *,
    now: datetime,
    tenures: Sequence[Tenure],
    recovery: AddressRecovery | None = None,
) -> EmailHoldings:
    """The addresses the subject held, each with its holding windows (#2359).

    From the subject's own email-sync audit rows (``EMAIL_SYNC_ACTION``, by
    any of ``subject_ids`` — the sub, or the pseudonym once an erasure ran;
    the HMACs survive erasure): within each tenure, the first address is
    held from the tenure's start to the first sync, each next one from a
    sync to the next, the last until the tenure's end. Old addresses are
    recovered by HMAC (``recover_addresses``; ``recovery`` when the caller
    read it once for many subjects, else read here, only when there is an
    HMAC to look for); a re-run tenure's last one by its request's sha256.

    Other accounts' known holdings of the same address become each
    address's ``excluded`` intervals: their sync rows (and the subject's
    own outside every tenure), a live holder from its ``users.created_at``,
    and other erasures whose ``user_email_hash`` is the address's (to their
    end, from an unknown start). Unknown bounds are unbounded there.

    Fail closed: a holding with an unknown start or end, a break in the
    chain (one sync's new HMAC is not the next one's old), or an earlier
    address no plaintext matches by HMAC is left out and counted in
    ``not_recovered``. An HMAC that matches nothing cannot be told from an
    address no row names in plaintext any more, so the count includes those
    too — a second run after an apply counts more of them, because the first
    one pseudonymized the rows they were recovered from — and every earlier
    address under a rotated ``AUDIT_HMAC_KEY``. A tenure's last address
    whose unsalted sha256 matches no plaintext is not counted: no row names
    it in plaintext (the hash has no key to rotate). Reads only.
    """
    ids = sorted(set(subject_ids))
    now = to_naive_utc(now)
    key = get_settings().audit_hmac_key
    syncs = await _sync_rows(db, AuditLog.user_id.in_(ids)) if ids else []
    # a live tenure's address is known in plaintext: also where the subject
    # held it before (A → B → A), whatever the table still names
    live = {hmac_sha256_hex(t.email, key): t.email for t in tenures if t.email is not None}
    if recovery is None:
        wanted = {d for s in syncs for d in (s.old, s.new) if d} - set(live)
        sha256s = {t.email_hash for t in tenures if t.email_hash and not t.live}
        recovery = await recover_addresses(db, hmacs=wanted, sha256s=sha256s, near=ids)
    if live:
        recovery = AddressRecovery({**recovery.by_hmac, **live}, recovery.by_sha256)
    known = [tenure for tenure in tenures if tenure.live or tenure.end is not None]
    # a tenure with no end: its last address, where a row still names it
    not_recovered = sum(
        1
        for tenure in tenures
        if tenure not in known and (tenure.email_hash or "") in recovery.by_sha256
    )
    known.sort(key=lambda t: (t.live, to_naive_utc(t.end) if t.end is not None else now))

    windows: dict[str, list[Interval]] = defaultdict(list)
    uncertain: dict[str, list[Interval]] = defaultdict(list)
    used: set[int] = set()
    after: datetime | None = None
    for tenure in known:
        until = now if tenure.end is None else to_naive_utc(tenure.end)
        start = to_naive_utc(tenure.start) if tenure.start is not None else None
        # the live tenure takes every later sync: the database's clock, not
        # this process's ``now``, stamped them
        rows = [
            s
            for s in syncs
            if (after is None or s.at > after)
            and (tenure.live or s.at <= until)
            and (start is None or s.at >= start)
        ]
        used.update(s.id for s in rows)
        derived = start is None
        if start is None:
            start = await _first_activity(db, ids, after, until)
        if tenure.email is not None:
            final: str | None = tenure.email
        else:
            final = recovery.by_sha256.get(tenure.email_hash or "")
        # the live tenure's last holding has no end: the address is the
        # subject's until the erasure commits (``users.email`` is unique), and
        # the database's clock, not this process's, stamps the rows
        last_end = None if tenure.live else until
        # (start, end, address, last) per holding; None: not known. The last
        # one starts at the last sync whatever that sync's new HMAC is (an
        # HMAC under a rotated key would otherwise leave the current address
        # raw): only the links between earlier syncs are checked
        segments: list[tuple[datetime | None, datetime | None, str | None, bool]] = []
        if not rows:
            segments.append((start, last_end, final, True))
        else:
            segments.append((start, rows[0].at, recovery.by_hmac.get(rows[0].old or ""), False))
            for current, following in zip(rows, rows[1:], strict=False):
                linked = current.new is not None and current.new == following.old
                address = recovery.by_hmac.get(current.new or "") if linked else None
                segments.append((current.at, following.at, address, False))
            segments.append((rows[-1].at, last_end, final, True))
        for index, (seg_start, seg_end, address, last) in enumerate(segments):
            if address is None and last:
                continue  # no row names it in plaintext: nothing left raw
            if seg_start is None or address is None:
                not_recovered += 1
                continue
            windows[address].append((seg_start, seg_end))
            if index == 0 and derived:
                # before the tenure's first audit row: maybe already theirs
                uncertain[address].append((after, seg_start))
        after = until

    if not windows:
        return EmailHoldings((), not_recovered)
    excluded = await _other_holdings(
        db,
        ids,
        list(windows),
        key=key,
        used=used,
        subject_live=any(t.live for t in known),
    )
    addresses = tuple(
        HeldAddress(
            email,
            tuple(sorted(set(windows[email]), key=_interval_key)),
            tuple(sorted(set(excluded.get(email, ())), key=_interval_key)),
            owners=tuple(ids),
            uncertain=tuple(sorted(set(uncertain.get(email, ())), key=_interval_key)),
        )
        for email in _by_length(windows)
    )
    return EmailHoldings(addresses, not_recovered)


def _interval_key(interval: Interval) -> tuple[bool, str, bool, str]:
    """Unbounded start first, unbounded end last (fixed-width ISO sorts as time)."""
    start, end = interval
    return (
        start is not None,
        start.isoformat(timespec="microseconds") if start is not None else "",
        end is None,
        end.isoformat(timespec="microseconds") if end is not None else "",
    )


async def _other_holdings(
    db: AsyncSession,
    ids: Sequence[str],
    emails: Sequence[str],
    *,
    key: str,
    used: set[int],
    subject_live: bool,
) -> dict[str, list[Interval]]:
    """When accounts other than the subject held each of ``emails``."""
    digests = {hmac_sha256_hex(email, key): email for email in emails}
    hashes = {sha256_hex(email): email for email in emails}
    events = [
        s
        for s in await _sync_rows(
            db,
            AuditLog.old_value_hash.in_(sorted(digests))
            | AuditLog.new_value_hash.in_(sorted(digests)),
        )
        if s.id not in used
    ]
    accounts = sorted({s.user_id for s in events})
    created: dict[str, datetime] = {}
    if accounts:
        created = dict(
            (
                await db.execute(
                    select(User.user_id, User.created_at).where(User.user_id.in_(accounts))
                )
            ).all()
        )
    # every erasure that ran (one row per erasure: a small table): a request
    # row from before v0.124.0 may still store the raw sub while the
    # account's audit rows carry its pseudonym, so it is keyed by both
    requests = (
        await db.execute(
            select(
                ErasureRequest.user_id,
                ErasureRequest.user_email_hash,
                ErasureRequest.deleted_data_summary,
                ErasureRequest.completed_at,
                ErasureRequest.started_at,
            ).where((ErasureRequest.status == STATUS_COMPLETE) | ran_in_postgres())
        )
    ).all()
    ends: dict[str, list[datetime]] = defaultdict(list)
    for user_id, _hash, summary, completed_at, started_at in requests:
        end = _holder_end(summary, completed_at, started_at)
        if end is not None:
            ends[user_id].append(end)
            if not is_pseudonym(user_id):
                ends[erasure_pseudonym(user_id)].append(end)

    out: dict[str, list[Interval]] = defaultdict(list)
    by_account: dict[tuple[str, str], list[_Sync]] = defaultdict(list)
    for event in events:
        for digest in {event.old, event.new} & set(digests):
            by_account[(event.user_id, digest)].append(event)
    synced: set[tuple[str, str]] = set()
    for (user_id, digest), account_events in by_account.items():
        email = digests[digest]
        synced.add((user_id, email))
        out[email].extend(
            _held_intervals(
                account_events,
                digest,
                floor=to_naive_utc(created[user_id]) if user_id in created else None,
                cap=ends.get(user_id, ()),
            )
        )
    live = (
        await db.execute(
            select(User.user_id, User.email, User.created_at).where(User.email.in_(sorted(emails)))
        )
    ).all()
    for user_id, email, at in live:
        if subject_live and user_id in ids:
            continue  # the subject itself, in its live tenure
        own = by_account.get((user_id, hmac_sha256_hex(email, key)), [])
        if own and own[-1].new == hmac_sha256_hex(email, key):
            continue  # its last sync set the address: held from then, in ``out``
        # signed up with it (or no sync row explains it): from its sign-up
        out[email].append((to_naive_utc(at) if at is not None else None, None))
    for user_id, email_hash, summary, completed_at, started_at in requests:
        email = hashes.get(email_hash)
        if email is None or user_id in ids or erasure_pseudonym(user_id) in ids:
            continue
        if (user_id, email) in synced or (erasure_pseudonym(user_id), email) in synced:
            continue  # its sync rows bound it, closed at its end
        out[email].append((None, _holder_end(summary, completed_at, started_at)))
    return out


def held_at(row: Any, address: HeldAddress) -> ColumnElement[bool]:
    """``row`` was written while the subject held ``address`` and no other
    account is known to have held it then — or it is one of the subject's
    own rows (``owners``) inside its holding, where the address was theirs."""
    predicate = _within(row.created_at, address.windows)
    if address.excluded:
        other = _within(row.created_at, address.excluded)
        if address.owners:
            other = other & row.user_id.not_in(address.owners)
        predicate = predicate & ~other
    return predicate


def _within(column: Any, intervals: Sequence[Interval]) -> ColumnElement[bool]:
    arms: list[ColumnElement[bool]] = []
    for start, end in intervals:
        bounds = [
            *([column >= start] if start is not None else []),
            *([column <= end] if end is not None else []),
        ]
        arms.append(and_(*bounds) if bounds else true())
    return or_(*arms) if arms else false()


def merged_addresses(addresses: Iterable[HeldAddress]) -> list[HeldAddress]:
    """One ``HeldAddress`` per email, the longest email first (a stable
    order: ``resource`` replacements of a longer address go first)."""
    windows: dict[str, set[Interval]] = defaultdict(set)
    excluded: dict[str, set[Interval]] = defaultdict(set)
    uncertain: dict[str, set[Interval]] = defaultdict(set)
    owners: dict[str, set[str]] = defaultdict(set)
    for address in addresses:
        windows[address.email].update(address.windows)
        excluded[address.email].update(address.excluded)
        uncertain[address.email].update(address.uncertain)
        owners[address.email].update(address.owners)
    return [
        HeldAddress(
            email,
            tuple(sorted(windows[email], key=_interval_key)),
            tuple(sorted(excluded[email], key=_interval_key)),
            owners=tuple(sorted(owners[email])),
            uncertain=tuple(sorted(uncertain[email], key=_interval_key)),
        )
        for email in _by_length(windows)
    ]


async def pseudonymize_audit_logs(
    db: AsyncSession,
    user_id: str,
    addresses: Collection[HeldAddress] = (),
    *,
    orphaned_only: bool = False,
    _changed_ids: set[int] | None = None,
) -> int:
    """Pseudonymize the ``audit_logs`` rows ``user_id`` acted in (#2287).

    One UPDATE over ``audit_logs.user_id = user_id`` (the raw sub; never the
    pseudonym, which would hash the hash). The rows are kept (legal
    retention); the link to the account is broken:

    - ``user_id`` → ``erasure_pseudonym(user_id)``, so the rows of one erased
      member still correlate with each other and with their request row.
    - ``user_email`` → its salted pseudonym only where it equals one of
      ``addresses`` (the subject's) on a row written while the subject held
      it (#2359: the holding windows; another holder's estimated interval
      does not apply to the subject's own row — ``users.email`` is unique —
      but outside the holding the address may be an admin's who got it
      later and acted on the subject, ``user_id`` being the target's), the
      raw sub, ``<sub>@api`` or ``<sub>@oauth`` (the API-key and OAuth
      bearer fallbacks, ``AUDIT_SUB_EMAIL_SUFFIXES``; all become the
      subject pseudonym). In this
      codebase ``user_email`` is often the *actor's* email on a row about
      someone else
      (``RoleManager.assign_role``, ``SystemAdminService.promote``/``demote``);
      a blind overwrite would misattribute it.
    - ``resource`` (conventionally ``user:{email}``): each address (first:
      longer, more specific) on a row written while the subject held it
      (``held_at``, #2359: the subject acting on whoever held one of their
      former addresses later names that member, not them), then the raw sub,
      is replaced by its pseudonym (``_rewrite_own_resource``). Under ``user:``
      only the whole value is, the rule of ``audit_mention_predicate``:
      ``user:joann@x.io`` names another member than ``ann@x.io``, and the
      exact match of ``pseudonymize_audit_mentions`` has to find it unchanged
      whichever erasure runs first. Any other resource has no exact match to
      keep: every occurrence goes there. The result is cut to the column's length:
      a pseudonym is longer than most subs and emails, and a value that no
      longer fits would fail the statement — and with it the erasure's
      whole Postgres step, on every retry.
    - ``ip_address`` and ``user_agent`` are cleared (#2345): request metadata
      of the subject, like the request row's own, which is cleared too.

    The live erasure and the re-run pass ``email_holdings``'s addresses
    (#2359), or none: then ``user_email`` and email occurrences in
    ``resource`` stay and only the sub is replaced. ``orphaned_only`` (the re-run): rows whose
    ``user_id`` belongs to a user row are never touched by this statement,
    even when that user row appeared after the run read the audit subs (a
    re-registration); the mention sweep (``pseudonymize_audit_mentions``)
    still rewrites an erased address that no user row holds on them.

    Rows of every other ``user_id`` are never touched here: where another
    actor's row names the subject (an admin acting on them, or they acting
    on someone else) ``pseudonymize_audit_mentions`` rewrites the exact
    values (#2298); ``pseudonymize_audit_trail`` runs both under one lock.
    The rows are locked in id order first (``locked_ids``).

    Returns:
        The rowcount.
    """
    user_pseudonym = erasure_pseudonym(user_id)
    values: dict[str, Any] = {"user_id": user_pseudonym, "ip_address": None, "user_agent": None}
    resource: ColumnElement[str] = AuditLog.resource.expression
    held = merged_addresses(addresses)
    pseudonyms = {address.email: erasure_pseudonym(address.email) for address in held}
    for address in held:
        # ``\&`` is the match itself: outside the holding nothing changes,
        # and the expression grows by one call per address, not doubles
        replacement = case(
            (held_at(AuditLog, address), pseudonyms[address.email]), else_=literal(r"\&")
        )
        resource = _rewrite_own_resource(resource, address.email, replacement)
    values["user_email"] = case(
        *(
            (
                (AuditLog.user_email == a.email) & _within(AuditLog.created_at, a.windows),
                pseudonyms[a.email],
            )
            for a in held
        ),
        (_audit_sub_email(AuditLog, user_id), user_pseudonym),
        else_=AuditLog.user_email,
    )
    values["resource"] = func.left(
        _rewrite_own_resource(resource, user_id, user_pseudonym),
        AuditLog.resource.type.length,
    )

    def own_rows(row: Any) -> tuple[ColumnElement[bool], ...]:
        return (_own_audit_rows(row, user_id, orphaned_only=orphaned_only),)

    stmt = (
        update(AuditLog)
        .where(AuditLog.id.in_(locked_ids(AuditLog, own_rows)), *own_rows(AuditLog))
        .values(values)
    )
    return await _audit_update_count(db, stmt, _changed_ids)


def _own_audit_rows(row: Any, user_id: str, *, orphaned_only: bool) -> ColumnElement[bool]:
    """The rows ``user_id`` acted in (``pseudonymize_audit_logs``'s scope)."""
    predicate: ColumnElement[bool] = row.user_id == user_id
    if orphaned_only:
        predicate = predicate & ~exists().where(User.user_id == row.user_id)
    return predicate


def _rewrite_own_resource(
    resource: ColumnElement[str], value: str, replacement: Any
) -> ColumnElement[str]:
    """``resource`` with ``value``, literally, replaced by ``replacement``:
    after ``user:`` only as the whole value, elsewhere any occurrence
    (``pseudonymize_audit_logs``). The pattern reads the stored column, which
    an earlier call for another value leaves ``user:`` or not. An empty
    ``value`` is ``resource``: its pattern would match everywhere."""
    if not value:
        return resource
    escaped = re.escape(value)
    pattern = case(
        (
            AuditLog.resource.startswith(USER_RESOURCE_PREFIX),
            rf"(?<=^{USER_RESOURCE_PREFIX}){escaped}$",
        ),
        else_=escaped,
    )
    return func.regexp_replace(resource, pattern, replacement, "g")


def _by_length(values: Iterable[str]) -> list[str]:
    """Distinct ``values``, the longest first (then alphabetical): a stable order."""
    return sorted(set(values), key=lambda v: (-len(v), v))


AUDIT_SUBJECT_METADATA_KEYS = (
    "target_user_id",
    "new_owner_id",
    "previous_owner_id",
    "assigned_by",
    "promoted_by",
    "demoted_by",
    # ``beta_invite.redeemed`` on the invitee's row (#1581).
    "inviter_user_id",
    # The member, invitation and member-key rows of
    # ``audit_workspace_action`` (#1164, #3163): the member's id. Invitation
    # rows hold an invitation id there, which never equals an account id.
    "target",
    # The acting admin of ``system_role_update``,
    # ``workspace_slot_bonus_update`` and ``referral_grant_revoke``.
    "actor_user_id",
    # The two members of a referral grant (``referral_grant_revoke``).
    "referrer_user_id",
    "referred_user_id",
    # ``context_creator_transferred`` (the creator-transfer CLI).
    "from_user_id",
    "to_user_id",
    # The two admins of a dual-control force transfer.
    "initiated_by_user_id",
    "approved_by_user_id",
    # The initiator's address, or their account id when the session had
    # none (``api/routes/admin.py``: ``admin.get("email") or admin_id``);
    # the address is matched by ``AUDIT_ADDRESS_METADATA_KEYS`` (#3168).
    "initiated_by_email",
    # ``context_restore``: who deleted the context (a sub, or a
    # ``system:`` actor that never equals one).
    "deleted_by",
    # ``agent_bootstrap_on_behalf``: the member an agent acts for.
    "on_behalf_of",
    # The ``account_erasure`` row's admin who filed the erasure (#3206). The
    # subject's own sub there is the pseudonym already (#2345), so only
    # another admin's id matches: their erasure rewrites it.
    "initiated_by",
)
# Subjects inside a list of objects: ``(list key, item key)``. The
# ``signup_admitted`` row names each invitation's inviter (#2785).
AUDIT_SUBJECT_METADATA_LISTS = (("invitations", "invited_by"),)

# #3168: the ``user_metadata`` keys that hold an e-mail address, per action.
# The address an admin acted under: on promote, demote and role_assign rows
# the same string as the row's ``user_email`` (both are rewritten or left
# together: the same ``held_at`` rule); on a dual-control force transfer the
# initiator's, while the row's columns are the approver's. Matched exactly:
# service mode stores ``operator:<address>``, which never equals one.
AUDIT_ADDRESS_METADATA_KEYS: Mapping[str, tuple[str, ...]] = {
    "role_assign": ("assigned_by",),
    "system_admin_promote": ("promoted_by",),
    "system_admin_demote": ("demoted_by",),
    "workspace_ownership_force_transfer": ("initiated_by_email",),
}
# The invitee's address as typed, in any casing, on the invitation rows
# written before v0.203.0 (since #3163 they store the invitation's id).
# Matched ignoring case (``WorkspaceInvitation.addressed_to``) and, since an
# invitation is normally written before the invitee's account exists, also
# before a holding (``invitee_spans``); only as typed while another account
# is known to hold a case variant (``_case_variant_holdings``).
AUDIT_INVITEE_METADATA_KEYS: Mapping[str, tuple[str, ...]] = {
    "workspace_invitation_created": ("target",),
}
AUDIT_ADDRESS_ACTIONS: tuple[str, ...] = tuple(
    sorted({*AUDIT_ADDRESS_METADATA_KEYS, *AUDIT_INVITEE_METADATA_KEYS})
)
# The actions whose admin address key holds the string the row's
# ``user_email`` held when written: a ``user_email`` that is already the
# address's pseudonym says an erasure took the address there as the
# subject's (``_address_identified``).
AUDIT_ADDRESS_IS_USER_EMAIL = frozenset(
    {"role_assign", "system_admin_promote", "system_admin_demote"}
)
# The key beside an admin address key that holds the same admin's account
# id: the row's address is that account's, whenever it was written.
AUDIT_ADDRESS_ACTOR_ID_KEYS: Mapping[str, str] = {
    "workspace_ownership_force_transfer": "initiated_by_user_id",
}


def audit_metadata_addresses(action: str | None, metadata: object) -> list[tuple[str, bool]]:
    """The values ``metadata`` holds at the address keys of ``action``, each
    with whether it is the invitee key (matched ignoring case)."""
    if not isinstance(metadata, dict) or action is None:
        return []
    found = [
        (value, False)
        for key in AUDIT_ADDRESS_METADATA_KEYS.get(action, ())
        if isinstance(value := metadata.get(key), str)
    ]
    found.extend(
        (value, True)
        for key in AUDIT_INVITEE_METADATA_KEYS.get(action, ())
        if isinstance(value := metadata.get(key), str)
    )
    return found


def replace_audit_metadata_addresses(
    metadata: dict[str, Any], action: str | None, emails: Collection[str]
) -> dict[str, Any] | None:
    """``metadata`` with each address key of ``action`` that holds one of
    ``emails`` (the invitee key in any casing) set to the address's
    pseudonym; the other keys as read. ``None`` when nothing changes.

    The pseudonym is the canonical address's (``users.email``), not the typed
    casing, so it equals the one ``user_email`` gets.
    """
    if action is None:
        return None
    exact = set(emails)
    folded = {email.lower(): email for email in sorted(exact, reverse=True)}
    changes: dict[str, Any] = {}
    for key in AUDIT_ADDRESS_METADATA_KEYS.get(action, ()):
        value = metadata.get(key)
        if isinstance(value, str) and value in exact:
            changes[key] = erasure_pseudonym(value)
    for key in AUDIT_INVITEE_METADATA_KEYS.get(action, ()):
        value = metadata.get(key)
        if isinstance(value, str) and (email := folded.get(value.lower())) is not None:
            changes[key] = erasure_pseudonym(email)
    if not changes:
        return None
    return {**metadata, **changes}


def invitee_spans(address: HeldAddress) -> tuple[Interval, ...]:
    """Where an invitation to ``address`` names the subject outside a
    holding window (#3168): the span before each window back to the latest
    end of any other known holding (another account's ``excluded``
    interval, or another window of the subject) that ends before it,
    unbounded without one. An invitation is normally written before the
    invitee's account exists, and the live tenure starts at
    ``users.created_at``: an old invitation names whoever next held the
    address. No span when a holding of unknown or earlier start is still
    open when the window starts (fail closed), and none before a window
    with no start (the window covers it).
    """
    spans: list[Interval] = []
    for index, (start, _end) in enumerate(address.windows):
        if start is None:
            continue
        if any(
            (other_start is None or other_start < start)
            and (other_end is None or other_end >= start)
            for other_start, other_end in address.excluded
        ):
            continue
        others = [*address.excluded, *address.windows[:index], *address.windows[index + 1 :]]
        floor = max(
            (end for _start, end in others if end is not None and end < start), default=None
        )
        spans.append((floor, start))
    return tuple(spans)


def _invitee_at(row: Any, address: HeldAddress) -> ColumnElement[bool]:
    """``row`` (an invitation to ``address``) names the subject: inside a
    holding window or ``invitee_spans``, and outside every interval another
    account held the address (no ``owners`` exception: the row is the
    inviter's)."""
    predicate = _within(row.created_at, (*address.windows, *invitee_spans(address)))
    if address.excluded:
        predicate = predicate & ~_within(row.created_at, address.excluded)
    return predicate


def _address_kept(row: Any, address: HeldAddress) -> ColumnElement[bool]:
    """A row naming ``address`` left raw because it may be another
    account's (``count_audit_mentions_kept``: ``user_email``, ``user:`` and,
    #3168, the admin-address keys): inside a holding window and inside an
    interval another account held it (not the subject's own rows,
    ``owners``), or in an ``uncertain`` span outside both."""
    overlap = _within(row.created_at, address.windows) & _within(row.created_at, address.excluded)
    if address.owners:
        overlap = overlap & row.user_id.not_in(address.owners)
    # a row a known other holder wrote while it held the address is that
    # holder's, not an unknown one: only the rest is uncertain
    before = _within(row.created_at, address.uncertain) & ~_within(row.created_at, address.windows)
    if address.excluded:
        before = before & ~_within(row.created_at, address.excluded)
    return overlap | before


def _invitee_kept(row: Any, address: HeldAddress) -> ColumnElement[bool]:
    """An invitation left raw: inside a window and another account's holding."""
    return _within(row.created_at, address.windows) & _within(row.created_at, address.excluded)


def _ids_in(row: Any, ids: Collection[int]) -> ColumnElement[bool]:
    return cast(ColumnElement[bool], row.id == any_(type_coerce(sorted(ids), ARRAY(BigInteger))))


@dataclass
class _AddressCandidates:
    """``_address_metadata_candidates``' rows, by the subject's address."""

    # admin keys: matched by the time rule (``held_at``)
    admin: dict[str, set[int]] = field(default_factory=lambda: defaultdict(set))
    # admin keys on a row that identifies the subject (``_address_identified``)
    identified: dict[str, set[int]] = field(default_factory=lambda: defaultdict(set))
    # ... by the subject's raw sub: only up to the end of its last tenure
    by_sub: dict[str, set[int]] = field(default_factory=lambda: defaultdict(set))
    # the invitee key: row id to the value as typed
    invitee: dict[str, dict[int, str]] = field(default_factory=lambda: defaultdict(dict))


# ``_address_identified``: the row names the subject whenever it was
# written, or (by the raw sub) only up to the end of the subject's last tenure
IDENTIFIED_ALWAYS = "always"
IDENTIFIED_BY_SUB = "sub"


def _address_identified(
    action: str, metadata: Mapping[str, Any], user_email: str | None, value: str, subjects: set[str]
) -> str | None:
    """Whether a row whose admin address key holds ``value`` (one of the
    subject's addresses) names the subject outside the time rule (#3168).

    ``IDENTIFIED_ALWAYS``: where the key holds the row's ``user_email``
    (``AUDIT_ADDRESS_IS_USER_EMAIL``, the same string when written), that
    column is already a pseudonym: an erasure took the address there. Any
    pseudonym, not only the current salt's of ``value``: after a salt
    rotation and ``cli.rekey_erasure_pseudonyms`` it is the re-keyed one.
    Also where the same admin's id beside it is a pseudonym among
    ``subjects`` (the subject's ids and their pseudonyms).

    ``IDENTIFIED_BY_SUB``: that id is the subject's raw sub, which names the
    subject only up to the end of its last tenure: an account re-created
    under the same sub afterwards is another holder (``_address_metadata_ids``
    bounds these rows). ``None``: neither."""
    if (
        action in AUDIT_ADDRESS_IS_USER_EMAIL
        and user_email is not None
        and is_pseudonym(user_email)
    ):
        return IDENTIFIED_ALWAYS
    key = AUDIT_ADDRESS_ACTOR_ID_KEYS.get(action)
    actor = metadata.get(key) if key is not None else None
    if not isinstance(actor, str) or actor not in subjects:
        return None
    return IDENTIFIED_ALWAYS if is_pseudonym(actor) else IDENTIFIED_BY_SUB


def _subject_ids(held: Sequence[HeldAddress]) -> set[str]:
    """``held``'s owners, each raw sub also as its pseudonym."""
    owners = {owner for address in held for owner in address.owners}
    return owners | {erasure_pseudonym(o) for o in owners if not is_pseudonym(o)}


async def _address_metadata_candidates(
    db: AsyncSession, held: Sequence[HeldAddress], *, exclude_user_id: str | None = None
) -> _AddressCandidates:
    """The rows whose address keys hold one of ``held``'s addresses, by
    address. Action-scoped on the indexed ``action`` column; whole JSON
    compared in Python (#2348: SQL JSON extraction rejects an escaped U+0000
    of legacy JSON)."""
    exact = {address.email for address in held}
    folded: dict[str, list[str]] = defaultdict(list)
    for address in held:
        folded[address.email.lower()].append(address.email)
    subjects = _subject_ids(held)
    stmt = select(AuditLog.id, AuditLog.action, AuditLog.user_email, AuditLog.user_metadata).where(
        AuditLog.action.in_(AUDIT_ADDRESS_ACTIONS), AuditLog.user_metadata.is_not(None)
    )
    if exclude_user_id is not None:
        stmt = stmt.where(AuditLog.user_id != exclude_user_id)
    found = _AddressCandidates()
    rows = await db.stream(stmt, execution_options={"yield_per": 500})
    async for row_id, action, user_email, metadata in rows:
        for value, is_invitee in audit_metadata_addresses(action, metadata):
            if is_invitee:
                for email in folded.get(value.lower(), ()):
                    found.invitee[email][row_id] = value
            elif value in exact:
                identified = _address_identified(action, metadata, user_email, value, subjects)
                if identified == IDENTIFIED_ALWAYS:
                    found.identified[value].add(row_id)
                elif identified == IDENTIFIED_BY_SUB:
                    found.by_sub[value].add(row_id)
                else:
                    found.admin[value].add(row_id)
    return found


async def _case_variant_holdings(
    db: AsyncSession, held: Sequence[HeldAddress], invitee: Mapping[str, Mapping[int, str]]
) -> dict[str, list[Interval]]:
    """When accounts other than the subject held an address that differs
    from one of ``held``'s only in case (#3168), by the subject's address:
    an invitation matches its invitee ignoring case, while ``users.email`` is
    unique only as typed (#1678), so such an invitation may be theirs.

    The variants are the live ``users.email`` values equal to the address
    ignoring case and the values the invitations hold as typed; their
    holdings are ``_other_holdings``' (a live holder from its
    ``users.created_at``, sync rows, erasures; never the subject's own). A
    spelling the subject also held stays a variant of its other spellings:
    another account may hold it after the subject did. Each address gets
    the holdings of the other spellings only: its own are its ``excluded``
    already. Only for the addresses an invitation names."""
    named = [address for address in held if invitee.get(address.email)]
    if not named:
        return {}
    owners = sorted({owner for address in held for owner in address.owners})
    lowered = sorted({address.email.lower() for address in named})
    variants = {value for address in named for value in invitee[address.email].values()}
    live = select(User.email).where(func.lower(User.email).in_(lowered))
    if owners:
        live = live.where(User.user_id.not_in(owners))
    variants.update(email for email in (await db.execute(live)).scalars() if email)
    # the spellings that are another spelling of a named address
    variants = {
        variant
        for variant in variants
        for address in named
        if variant != address.email and variant.lower() == address.email.lower()
    }
    if not variants:
        return {}
    own_syncs: set[int] = set()
    if owners:
        own_syncs = set(
            (
                await db.execute(
                    select(AuditLog.id).where(
                        AuditLog.action == EMAIL_SYNC_ACTION, AuditLog.user_id.in_(owners)
                    )
                )
            ).scalars()
        )
    holdings = await _other_holdings(
        db,
        owners,
        sorted(variants),
        key=get_settings().audit_hmac_key,
        used=own_syncs,
        subject_live=True,
    )
    out: dict[str, list[Interval]] = defaultdict(list)
    for variant, intervals in holdings.items():
        for address in named:
            if intervals and variant != address.email and address.email.lower() == variant.lower():
                out[address.email].extend(intervals)
    return dict(out)


async def _address_metadata_ids(
    db: AsyncSession,
    addresses: Collection[HeldAddress],
    *,
    exclude_user_id: str | None = None,
    kept: bool = False,
) -> dict[int, set[str]]:
    """The rows whose address keys name one of the subject's ``addresses``
    while it was theirs (#3168), each with the addresses it names: the
    candidates of ``_address_metadata_candidates``, then the time rule in SQL
    (``held_at`` for the admin keys, ``_invitee_at`` for the invitee key).
    An admin key on a row that identifies the subject
    (``_address_identified``) matches whenever it was written, by the raw
    sub up to the end of the subject's last holding.

    The invitee key while another account is known to hold a case variant of
    the address (``_case_variant_holdings``): only as typed, and outside
    that account's holdings too (fail closed); one typed another way is left
    raw, and counted where the time rule would have taken it, unless it is
    typed as another of the subject's addresses whose own rule takes it.

    A row identified by the subject's raw sub (``IDENTIFIED_BY_SUB``) only up
    to the end of the subject's last tenure (``_subject_until``): an account
    re-created under the same sub later is another holder, outside every
    holding window, so its rows are neither taken nor counted.

    ``kept``: instead, the candidates left raw because another account held,
    or may have held, the address then (``count_audit_mentions_kept``)."""
    held = merged_addresses(addresses)
    if not held:
        return {}
    until = _subject_until(held)
    found = await _address_metadata_candidates(db, held, exclude_user_id=exclude_user_id)
    variants = await _case_variant_holdings(db, held, found.invitee)
    # each address with the other accounts' holdings of its case variants
    invitee_addresses = {
        address.email: (
            replace(address, excluded=(*address.excluded, *variants[address.email]))
            if address.email in variants
            else address
        )
        for address in held
    }
    matched: dict[int, set[str]] = defaultdict(set)
    for address in held:
        arms: list[ColumnElement[bool]] = []
        by_sub = found.by_sub.get(address.email, set())
        if not kept:
            identified = found.identified.get(address.email, set())
            if until is None:
                identified = identified | by_sub
            elif by_sub:
                arms.append(_ids_in(AuditLog, by_sub) & (AuditLog.created_at <= until))
            for row_id in identified:
                matched[row_id].add(address.email)
        if (ids := found.admin.get(address.email)) and (
            not kept or address.excluded or address.uncertain
        ):
            admin_rule = _address_kept if kept else held_at
            arms.append(_ids_in(AuditLog, ids) & admin_rule(AuditLog, address))
        typed = found.invitee.get(address.email, {})
        invitee_address = invitee_addresses[address.email]
        other_typed: dict[int, str] = {}
        if address.email in variants:
            other_typed = {
                row_id: value for row_id, value in typed.items() if value != address.email
            }
        if (ids := set(typed) - set(other_typed)) and (not kept or invitee_address.excluded):
            invitee_rule = _invitee_kept if kept else _invitee_at
            arms.append(_ids_in(AuditLog, ids) & invitee_rule(AuditLog, invitee_address))
        if kept and other_typed:
            spans = (*address.windows, *invitee_spans(address))
            by_value: dict[str, set[int]] = defaultdict(set)
            for row_id, value in other_typed.items():
                by_value[value].add(row_id)
            for value, value_ids in by_value.items():
                arm = _ids_in(AuditLog, value_ids) & _within(AuditLog.created_at, spans)
                if (own := invitee_addresses.get(value)) is not None:
                    # typed as another address of the subject: taken there
                    arm = arm & ~_invitee_at(AuditLog, own)
                arms.append(arm)
        if not arms:
            continue
        stmt = select(AuditLog.id).where(or_(*arms))
        if exclude_user_id is not None:
            stmt = stmt.where(AuditLog.user_id != exclude_user_id)
        for row_id in (await db.execute(stmt)).scalars():
            matched[row_id].add(address.email)
    return dict(matched)


def _subject_until(held: Sequence[HeldAddress]) -> datetime | None:
    """The end of the subject's last holding: ``None`` while one is open
    (the live erasure's current address), else the latest window end (a
    re-run: its last tenure's end, or earlier where that tenure's last
    address is not known — the bound is then tighter, fail closed)."""
    ends = [end for address in held for _start, end in address.windows]
    if not ends or any(end is None for end in ends):
        return None
    return max(end for end in ends if end is not None)


def audit_metadata_subjects(
    metadata: object,
    keys: Sequence[str] = AUDIT_SUBJECT_METADATA_KEYS,
    lists: Sequence[tuple[str, str]] = AUDIT_SUBJECT_METADATA_LISTS,
) -> list[str]:
    """The subs ``metadata`` holds at a subject key, top level and nested
    (``lists``)."""
    if not isinstance(metadata, dict):
        return []
    found = [value for key in keys if isinstance(value := metadata.get(key), str)]
    for list_key, item_key in lists:
        items = metadata.get(list_key)
        if isinstance(items, list):
            found.extend(
                value
                for item in items
                if isinstance(item, dict) and isinstance(value := item.get(item_key), str)
            )
    return found


def replace_audit_metadata_subjects(
    metadata: dict[str, Any],
    replacement: Callable[[str], str | None],
    keys: Sequence[str] = AUDIT_SUBJECT_METADATA_KEYS,
    lists: Sequence[tuple[str, str]] = AUDIT_SUBJECT_METADATA_LISTS,
) -> tuple[dict[str, Any], set[str]] | None:
    """``metadata`` with every subject value ``replacement`` maps rewritten.

    ``replacement`` returns the new value, or ``None`` to keep the value.
    Returns the new metadata (other keys and list items as read) with the
    original values replaced, or ``None`` when nothing changes. ``lists``:
    the nested ``(list key, item key)`` places, none for ``()``.
    """
    replaced: set[str] = set()
    changes: dict[str, Any] = {}
    for key in keys:
        value = metadata.get(key)
        if isinstance(value, str) and (new := replacement(value)) is not None:
            changes[key] = new
            replaced.add(value)
    for list_key, item_key in lists:
        items = metadata.get(list_key)
        if not isinstance(items, list):
            continue
        rewritten: list[Any] = []
        touched = False
        for item in items:
            value = item.get(item_key) if isinstance(item, dict) else None
            if isinstance(value, str) and (new := replacement(value)) is not None:
                rewritten.append({**item, item_key: new})
                replaced.add(value)
                touched = True
            else:
                rewritten.append(item)
        if touched:
            changes[list_key] = rewritten
    if not changes:
        return None
    return {**metadata, **changes}, replaced


def _audit_sub_guard(sub: str, *, orphaned_only: bool) -> ColumnElement[bool]:
    """Recheck historical subjects at the write, including late re-registration."""
    return ~exists().where(User.user_id == sub) if orphaned_only else literal(True)


# The suffixes of the actor email a writer stores for a principal without an
# address (``auth.dependencies``): an API key's ``<sub>@api`` and an OAuth
# bearer token's ``<sub>@oauth`` (#3163). The bare sub is the third fallback.
AUDIT_SUB_EMAIL_SUFFIXES = ("@api", "@oauth")


def _audit_sub_email(row: Any, sub: str) -> ColumnElement[bool]:
    """A legacy sub fallback cannot claim an email another current user owns."""
    return row.user_email.in_(
        [sub, *(sub + suffix for suffix in AUDIT_SUB_EMAIL_SUFFIXES)]
    ) & ~exists().where(User.email == row.user_email, User.user_id != sub)


async def _active_audit_subs(
    db: AsyncSession, subs: Collection[str], *, orphaned_only: bool
) -> set[str]:
    """Current accounts are never historical subject candidates."""
    active = set(subs)
    if orphaned_only and active:
        active -= set(
            (await db.execute(select(User.user_id).where(User.user_id.in_(active)))).scalars()
        )
    return active


async def _audit_metadata_ids(
    db: AsyncSession,
    subs: Collection[str],
    *,
    orphaned_only: bool = False,
    exclude_user_id: str | None = None,
) -> set[int]:
    """Stream whole legacy JSON; SQL extraction rejects valid escaped U+0000.

    Only matching ids are retained. The caller locks their union with the
    scalar-column targets, then re-reads the metadata before updating it.
    """
    active = await _active_audit_subs(db, subs, orphaned_only=orphaned_only)
    if not active:
        return set()
    stmt = select(AuditLog.id, AuditLog.user_metadata).where(AuditLog.user_metadata.is_not(None))
    if exclude_user_id is not None:
        stmt = stmt.where(AuditLog.user_id != exclude_user_id)
    rows = await db.stream(stmt, execution_options={"yield_per": 500})
    matched: set[int] = set()
    async for row_id, metadata in rows:
        if any(value in active for value in audit_metadata_subjects(metadata)):
            matched.add(row_id)
    return matched


async def _pseudonymize_audit_metadata(
    db: AsyncSession,
    ids: Collection[int],
    subs: Collection[str],
    *,
    orphaned_only: bool,
    addresses: Mapping[int, Collection[str]] | None = None,
) -> set[int]:
    """Patch fresh metadata under the caller's union lock, preserving unknown JSON.

    The sub keys by ``subs``; the address keys (#3168) of the rows in
    ``addresses`` (row id to the addresses ``_address_metadata_ids`` found
    there while the subject held them), re-checked on the value read under
    the lock. Runs whenever either has something to match: the re-run
    passes no sub for every erasure since v0.125.0.
    """
    if not ids:
        return set()
    by_row = addresses or {}
    active = await _active_audit_subs(db, subs, orphaned_only=orphaned_only)
    if not active and not by_row:
        return set()
    changed: set[int] = set()
    ordered = sorted(ids)
    for offset in range(0, len(ordered), 500):
        rows = await db.execute(
            select(AuditLog.id, AuditLog.action, AuditLog.user_metadata)
            .where(AuditLog.id.in_(ordered[offset : offset + 500]))
            .order_by(AuditLog.id)
        )
        for row_id, action, metadata in rows:
            if not isinstance(metadata, dict):
                continue
            new_metadata: dict[str, Any] = metadata
            used_subs: set[str] = set()
            if active:
                patched = replace_audit_metadata_subjects(
                    metadata, lambda value: erasure_pseudonym(value) if value in active else None
                )
                if patched is not None:
                    new_metadata, used_subs = patched
            if emails := by_row.get(row_id):
                new_metadata = (
                    replace_audit_metadata_addresses(new_metadata, action, emails) or new_metadata
                )
            if new_metadata is metadata:
                continue
            result = await db.execute(
                update(AuditLog)
                .where(
                    AuditLog.id == row_id,
                    *(_audit_sub_guard(sub, orphaned_only=orphaned_only) for sub in used_subs),
                )
                .values(user_metadata=new_metadata)
                .returning(AuditLog.id)
                .execution_options(synchronize_session=False)
            )
            changed.update(result.scalars())
    return changed


async def _audit_update_count(db: AsyncSession, stmt: Any, changed_ids: set[int] | None) -> int:
    """Keep public rowcounts while the union sweep collects ids to avoid double counts."""
    if changed_ids is not None:
        ids = set((await db.execute(stmt.returning(AuditLog.id))).scalars())
        changed_ids.update(ids)
        return len(ids)
    result = await db.execute(stmt)
    return cast(CursorResult[Any], result).rowcount or 0


def audit_actor_predicate(
    row: Any,
    addresses: Collection[HeldAddress],
    subs: Collection[str] = (),
    *,
    orphaned_only: bool = False,
) -> ColumnElement[bool] | None:
    """Rows whose actor email is the erased subject while they held it
    (#2359), including legacy fallbacks."""
    arms = [
        (row.user_email == address.email) & held_at(row, address)
        for address in merged_addresses(addresses)
    ]
    for sub in _by_length(subs):
        arms.append(_audit_sub_email(row, sub) & _audit_sub_guard(sub, orphaned_only=orphaned_only))
    return or_(*arms) if arms else None


def audit_mention_predicate(
    row: Any,
    addresses: Collection[HeldAddress],
    subs: Collection[str] = (),
    *,
    orphaned_only: bool = False,
) -> ColumnElement[bool] | None:
    """Exact scalar identifiers; metadata ids are matched separately in Python.

    An address (``user_email``, or ``resource = 'user:'||email``, the shape
    every writer of a row about a member produces) only on a row written
    while the subject held it and no other account is known to have
    (``held_at``, #2359); a sub (``user:{sub}``, the raw-sub email fallbacks)
    at any time — a sub is the account's own.
    """
    arms: list[ColumnElement[bool]] = []
    for address in merged_addresses(addresses):
        named = (row.user_email == address.email) | (
            row.resource == f"{USER_RESOURCE_PREFIX}{address.email}"
        )
        arms.append(named & held_at(row, address))
    for sub in _by_length(subs):
        identifiers = [
            _audit_sub_email(row, sub),
            row.resource == f"user:{sub}",
        ]
        arms.append(or_(*identifiers) & _audit_sub_guard(sub, orphaned_only=orphaned_only))
    return or_(*arms) if arms else None


async def pseudonymize_audit_mentions(
    db: AsyncSession,
    addresses: Collection[HeldAddress],
    *,
    subs: Collection[str] = (),
    orphaned_only: bool = False,
    _changed_ids: set[int] | None = None,
) -> int:
    """Pseudonymize the subject's identifiers on other actors' audit rows (#2298).

    The rows are kept (legal retention) and so is everything else on them —
    ``user_id``, ``action``, the hashes. Exact values only, never a
    substring of another actor's text:

    - ``user_email`` equal to one of ``addresses`` (the subject acting as an
      admin on someone else's row: ``user_id`` is the target's there) →
      ``erasure_pseudonym(email)``; the subject was the actor, so the row's
      ``ip_address`` / ``user_agent`` are theirs and are cleared (#2345);
    - ``resource`` equal to ``user:{email}`` or ``user:{sub}`` (an admin
      acting on the subject) → ``user:`` + the pseudonym — 69 characters,
      within the column. The acting admin's ``user_id`` / ``user_email``
      and request metadata stay (accountability evidence).
    - An address only on rows written while the subject held it and no
      other account is known to have (``held_at``, #2359); rows outside are
      another holder's and stay.
    - Raw-sub / ``<sub>@api`` / ``<sub>@oauth`` actor email fallbacks are scrubbed too, unless
      another current user owns that exact email (their email/IP/UA stay).
      ``orphaned_only`` rechecks current users for sub-derived rewrites.
      Metadata is patched by ``pseudonymize_audit_trail`` under the union lock.

    The pseudonyms are the ones ``pseudonymize_audit_logs`` writes on the
    subject's own rows, so the two still correlate. No ``user_id``
    predicate: the live erasure rewrote the own rows just before (none is
    counted twice), and the re-run may not know the sub. Idempotent: once
    rewritten, no row matches. The rows are locked in id order first.

    Returns:
        The rowcount; 0 without a statement when there is nothing to match.
    """
    if audit_mention_predicate(AuditLog, addresses, subs, orphaned_only=orphaned_only) is None:
        return 0
    held = merged_addresses(addresses)
    email_cases = [
        ((AuditLog.user_email == a.email) & held_at(AuditLog, a), erasure_pseudonym(a.email))
        for a in held
    ]
    resource_cases = [
        (
            (AuditLog.resource == f"{USER_RESOURCE_PREFIX}{a.email}") & held_at(AuditLog, a),
            f"{USER_RESOURCE_PREFIX}{erasure_pseudonym(a.email)}",
        )
        for a in held
    ]
    for sub in _by_length(subs):
        guard = _audit_sub_guard(sub, orphaned_only=orphaned_only)
        email_cases.append((_audit_sub_email(AuditLog, sub) & guard, erasure_pseudonym(sub)))
        resource_cases.append(
            ((AuditLog.resource == f"user:{sub}") & guard, f"user:{erasure_pseudonym(sub)}")
        )
    values: dict[str, Any] = {}
    if email_cases:
        values["user_email"] = case(*email_cases, else_=AuditLog.user_email)
        # Every SET reads old values. Only a subject acting on this row loses request metadata.
        acted = audit_actor_predicate(AuditLog, held, subs, orphaned_only=orphaned_only)
        for column in (AuditLog.ip_address, AuditLog.user_agent):
            values[column.key] = case((acted, null()), else_=column)
    if resource_cases:
        values["resource"] = case(*resource_cases, else_=AuditLog.resource)

    def mentions(row: Any) -> tuple[ColumnElement[bool], ...]:
        return (
            cast(
                ColumnElement[bool],
                audit_mention_predicate(row, held, subs, orphaned_only=orphaned_only),
            ),
        )

    stmt = (
        update(AuditLog)
        .where(AuditLog.id.in_(locked_ids(AuditLog, mentions)), *mentions(AuditLog))
        .values(values)
    )
    return await _audit_update_count(db, stmt, _changed_ids)


async def count_audit_mentions(
    db: AsyncSession,
    addresses: Collection[HeldAddress],
    *,
    subs: Collection[str] = (),
    exclude_user_id: str | None = None,
    orphaned_only: bool = False,
) -> int:
    """The trail's scalar and metadata mention rows (a dry run, no lock):
    the sub keys, and the address keys while the subject held the address
    (#3168, ``_address_metadata_ids``). ``exclude_user_id``: the rows the
    own-row UPDATE rewrites before the mentions (``pseudonymize_audit_trail``),
    so a dry run does not count them twice."""
    matched = await _audit_metadata_ids(
        db, subs, orphaned_only=orphaned_only, exclude_user_id=exclude_user_id
    )
    matched.update(await _address_metadata_ids(db, addresses, exclude_user_id=exclude_user_id))
    predicate = audit_mention_predicate(AuditLog, addresses, subs, orphaned_only=orphaned_only)
    if predicate is not None:
        if exclude_user_id is not None:
            predicate &= AuditLog.user_id != exclude_user_id
        matched.update((await db.execute(select(AuditLog.id).where(predicate))).scalars())
    return len(matched)


async def count_audit_mentions_kept(
    db: AsyncSession,
    addresses: Collection[HeldAddress],
    *,
    exclude_user_id: str | None = None,
) -> int:
    """Rows naming one of the subject's ``addresses`` (``user_email`` or
    ``user:{email}``) that are left raw because they may be another
    account's (#2359; a read, no lock): inside a holding window and inside
    an interval another account held it (not the subject's own rows,
    ``owners``), or in a span before the tenure's first audit row
    (``uncertain``) outside every window. ``exclude_user_id``: the rows of
    the own-row UPDATE (the plan counts what the apply leaves).

    #3168: also the rows whose address keys name one of ``addresses`` and
    are left raw for the same reasons (the invitee key: inside a window and
    another account's holding). Counted by id: a promote row named by both
    ``user_email`` and ``promoted_by`` is one row."""
    kept = set(
        await _address_metadata_ids(db, addresses, exclude_user_id=exclude_user_id, kept=True)
    )
    arms: list[ColumnElement[bool]] = []
    for address in merged_addresses(addresses):
        if not address.excluded and not address.uncertain:
            continue
        named = (AuditLog.user_email == address.email) | (
            AuditLog.resource == f"{USER_RESOURCE_PREFIX}{address.email}"
        )
        arms.append(named & _address_kept(AuditLog, address))
    if arms:
        predicate = or_(*arms)
        if exclude_user_id is not None:
            predicate &= AuditLog.user_id != exclude_user_id
        kept.update((await db.execute(select(AuditLog.id).where(predicate))).scalars())
    return len(kept)


async def pseudonymize_audit_trail(
    db: AsyncSession,
    user_id: str | None,
    addresses: Collection[HeldAddress],
    *,
    orphaned_only: bool = False,
    pseudonym: str | None = None,
    mention_addresses: Collection[HeldAddress] | None = None,
    mention_subs: Collection[str] | None = None,
) -> tuple[int, int]:
    """The subject's own audit rows and the rows that mention them (#2287, #2298).

    The one entry point of the live erasure and the re-run. One lock phase
    first, in id order, over the union of every row the statements below
    rewrite (``user_id = :sub`` when given, the mention predicate, and the
    rows of ``pseudonym`` when given — the re-run's #2345 sweep that follows
    in its transaction): two erasures of members who acted on each other
    (one's own row is the other's mention) then queue instead of
    deadlocking. Then ``pseudonymize_audit_logs`` (when ``user_id`` is
    given) and ``pseudonymize_audit_mentions`` with ``addresses`` (each with
    its holding windows, ``email_holdings``, #2359) and ``subs=[user_id]`` —
    or ``mention_addresses`` / ``mention_subs`` when given (the re-run: the
    mention sweep runs once per pseudonym per run).

    Known metadata keys (top level, and ``AUDIT_SUBJECT_METADATA_LISTS``) are
    matched by exact Python string comparison from streamed whole JSON (#2348): legacy JSON can contain
    escaped U+0000 that PostgreSQL JSON extraction / JSONB casts reject.
    Matching ids join the same ordered lock union; fresh locked metadata
    is then patched without overwriting a concurrent writer's other keys.
    #3168: so are the address keys (``_address_metadata_ids``, by
    ``mention_addresses`` / ``addresses``), whenever addresses are given —
    the re-run passes no sub for every erasure since v0.125.0. A metadata
    match never clears a row's IP or user agent (on a force transfer they
    are the approver's).
    Actual changed ids keep own/scalar/metadata overlaps counted once.

    Returns:
        ``(own rows, mentions)`` rowcounts.
    """
    if mention_subs is not None:
        subs: Collection[str] = tuple(mention_subs)
    else:
        subs = (user_id,) if user_id is not None else ()
    mentioned = tuple(addresses) if mention_addresses is None else tuple(mention_addresses)

    metadata_ids = await _audit_metadata_ids(db, subs, orphaned_only=orphaned_only)
    # #3168: whenever addresses are given, whatever ``subs`` is
    address_ids = await _address_metadata_ids(db, mentioned)
    metadata_ids |= set(address_ids)

    def union(row: Any) -> tuple[ColumnElement[bool], ...]:
        arms: list[ColumnElement[bool]] = []
        if user_id is not None:
            arms.append(_own_audit_rows(row, user_id, orphaned_only=orphaned_only))
        mention = audit_mention_predicate(row, mentioned, subs, orphaned_only=orphaned_only)
        if mention is not None:
            arms.append(mention)
        if metadata_ids:
            arms.append(row.id == any_(type_coerce(sorted(metadata_ids), ARRAY(BigInteger))))
        if pseudonym is not None:
            arms.append(row.user_id == pseudonym)
        return (or_(*arms),)

    if user_id is None and pseudonym is None and not mentioned and not subs:
        return 0, 0
    await db.execute(locked_ids(AuditLog, union))
    own_ids: set[int] = set()
    mention_ids: set[int] = set()
    own = (
        await pseudonymize_audit_logs(
            db, user_id, addresses, orphaned_only=orphaned_only, _changed_ids=own_ids
        )
        if user_id is not None
        else 0
    )
    mentions = await pseudonymize_audit_mentions(
        db, mentioned, subs=subs, orphaned_only=orphaned_only, _changed_ids=mention_ids
    )
    patched = await _pseudonymize_audit_metadata(
        db, metadata_ids, subs, orphaned_only=orphaned_only, addresses=address_ids
    )
    return own, mentions + len(patched - own_ids - mention_ids)


def _request_metadata_rows(row: Any, pseudonym: str) -> tuple[ColumnElement[bool], ...]:
    return (
        row.user_id == pseudonym,
        or_(row.ip_address.is_not(None), row.user_agent.is_not(None)),
    )


async def clear_audit_request_metadata(
    db: AsyncSession, pseudonym: str, *, dry_run: bool = False
) -> set[int]:
    """Clear ``ip_address`` / ``user_agent`` on the audit rows that carry the
    erased subject's ``pseudonym`` (#2345): rows an erasure pseudonymized
    before the live path cleared them, and the ``account_erasure`` row that
    copied the request's. By the pseudonym, never the raw sub; the rows are
    locked in id order. Idempotent.

    Returns:
        The ids of the rows changed (``dry_run``: that would change; no lock).
    """
    if dry_run:
        row = aliased(AuditLog)
        return set(
            (
                await db.execute(select(row.id).where(*_request_metadata_rows(row, pseudonym)))
            ).scalars()
        )
    result = await db.execute(
        update(AuditLog)
        .where(
            AuditLog.id.in_(
                locked_ids(AuditLog, lambda row: _request_metadata_rows(row, pseudonym))
            ),
            *_request_metadata_rows(AuditLog, pseudonym),
        )
        .values(ip_address=None, user_agent=None)
        .returning(AuditLog.id)
    )
    return set(result.scalars())


def _anonymous_sign_in_rows(row: Any, hashes: Sequence[str]) -> tuple[ColumnElement[bool], ...]:
    from services.sign_in_records import ANONYMOUS_ACTOR, OWNER_ACTIONS

    return (
        row.user_id == ANONYMOUS_ACTOR,
        row.action.in_(OWNER_ACTIONS),
        row.new_value_hash.in_(hashes),
        or_(row.ip_address.is_not(None), row.user_agent.is_not(None)),
    )


async def clear_anonymous_sign_in_metadata(db: AsyncSession, identifiers: Iterable[str]) -> int:
    """Clear ``ip_address`` / ``user_agent`` of the anonymous sign-in rows of
    ``identifiers`` (#3164).

    A failed sign-in whose identifier named no account (an address not yet
    verified, a mistyped login id) is stored under ``anonymous`` with a keyed
    hash of what was typed. The erasure passes the subject's addresses and
    login id: the rows whose hash is one of theirs keep their action, time
    and hash, and lose the request metadata, as the subject's own rows do.
    Rows locked in id order. Idempotent.

    Returns:
        The rowcount.
    """
    from services.sign_in_records import identifier_hash

    hashes = sorted({identifier_hash(value) for value in identifiers if value})
    if not hashes:
        return 0
    result = cast(
        CursorResult[Any],
        await db.execute(
            update(AuditLog)
            .where(
                AuditLog.id.in_(
                    locked_ids(AuditLog, lambda row: _anonymous_sign_in_rows(row, hashes))
                ),
                *_anonymous_sign_in_rows(AuditLog, hashes),
            )
            .values(ip_address=None, user_agent=None)
            .execution_options(synchronize_session=False)
        ),
    )
    return result.rowcount or 0


async def pseudonymize_erasure_audit_initiator(
    db: AsyncSession, pseudonym: str, *, dry_run: bool = False
) -> set[int]:
    """The ``account_erasure`` rows of ``pseudonym`` whose
    ``user_metadata.initiated_by`` is the subject's raw sub get the
    pseudonym there (#2345: the rule of ``pseudonymized_request_values``,
    decided by comparison — the value's pseudonym is the subject's — not by
    ``is_self_service``). An admin's id, a value already pseudonymized and
    a missing key are left. One or two rows per erasure, locked in id
    order; the column is ``json``, so the whole value is written.

    Returns:
        The ids of the rows changed (``dry_run``: that would change; no lock).
    """
    stmt = (
        select(AuditLog.id, AuditLog.user_metadata)
        .where(AuditLog.action == ERASURE_AUDIT_ACTION, AuditLog.user_id == pseudonym)
        .order_by(AuditLog.id)
    )
    if not dry_run:
        stmt = stmt.with_for_update()
    changed: set[int] = set()
    for row_id, metadata in (await db.execute(stmt)).all():
        initiated_by = metadata.get("initiated_by") if isinstance(metadata, dict) else None
        if (
            not isinstance(initiated_by, str)
            or initiated_by == pseudonym
            or erasure_pseudonym(initiated_by) != pseudonym
        ):
            continue
        changed.add(row_id)
        if not dry_run:
            await db.execute(
                update(AuditLog)
                .where(AuditLog.id == row_id)
                .values(user_metadata={**metadata, "initiated_by": pseudonym})
            )
    return changed


def ran_in_postgres() -> ColumnElement[bool]:
    """The request's Postgres step committed: only a run writes
    ``deleted_data_summary.postgres`` (since #360) — after that commit
    before v0.125.0, inside its transaction since (#2286)."""
    return func.coalesce(ErasureRequest.deleted_data_summary.has_key("postgres"), False)


def _never_ran() -> ColumnElement[bool]:
    """A ``complete`` request without ``postgres`` in its summary: the
    sweep's ``user_row_already_absent`` rows, its only writer (#2286; the
    table and the ``postgres`` summary both came with #360)."""
    return (ErasureRequest.status == STATUS_COMPLETE) & ~ran_in_postgres()


def legacy_note_row() -> ColumnElement[bool]:
    """A note row (``_never_ran``) the sweep wrote before v0.125.0: it stores
    the raw sub, not the pseudonym (#2302: ``reprocess_erasures`` repairs it)."""
    return _never_ran() & ~note_row_pseudonymized()


def merged_request_summary(keys: dict[str, Any]) -> ColumnElement[Any]:
    """``deleted_data_summary || keys`` in SQL, keeping what the row holds.

    A summary still stored as the JSON value ``null`` (written before #2026
    made the column store SQL NULL) is treated like SQL NULL: ``'null' ||
    {...}`` is a JSON *array*, which would hide ``postgres`` from
    ``has_key`` (``ran_in_postgres``).
    """
    stored = func.nullif(ErasureRequest.deleted_data_summary, literal("null").cast(JSONB))
    return func.coalesce(stored, literal({}, JSONB)).op("||")(literal(keys, JSONB))


async def record_resynced_payloads(
    db: AsyncSession, request_id: UUID, postgres: Mapping[str, Any], report: RestoreReport
) -> bool:
    """Record the payload re-drive of a run interrupted after its Postgres
    commit (#2302) on its request row, as the live run's step 3b would:
    ``payload_counts(report)`` merged into the ``postgres`` section
    (``postgres`` = what the row held), zeros included — the presence of
    ``details_payload_synced`` is what tells ``reprocess_erasures`` the
    re-drive ran. Guarded by ``status = failed`` and the
    ``after_postgres_commit:`` marker (the sweep's ``interrupted`` close, or a
    failure inside the run's own payload step — review of #2302): a row the
    run's own ``_finalize`` completed meanwhile is left alone.
    Does not commit.

    Returns:
        Whether the row was written.
    """
    result = await db.execute(
        update(ErasureRequest)
        .where(
            ErasureRequest.id == request_id,
            ErasureRequest.status == STATUS_FAILED,
            _failed_after_commit_marked(),
        )
        .values(
            deleted_data_summary=merged_request_summary(
                {"postgres": {**postgres, **payload_counts(report)}}
            )
        )
        .execution_options(synchronize_session=False)
    )
    return bool(cast(CursorResult[Any], result).rowcount)


def postgres_section(summary: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """``summary.postgres`` when it is an object (the Postgres step's
    counts), else None."""
    postgres = (summary or {}).get("postgres")
    return postgres if isinstance(postgres, dict) else None


def payloads_resynced(summary: Mapping[str, Any] | None) -> bool:
    """The payload re-drive of an interrupted run recorded its outcome
    (``record_resynced_payloads``; the live run's step 3b writes the same
    key)."""
    return "details_payload_synced" in (postgres_section(summary) or {})


def note_row_pseudonymized() -> ColumnElement[bool]:
    """The sweep pseudonymized this note row (since v0.125.0, #2286): its
    ``user_id`` is the pseudonym, not the raw sub."""
    return func.coalesce(ErasureRequest.deleted_data_summary.has_key(NOTE_PSEUDONYMIZED_KEY), False)


def _failed_after_commit_marked() -> ColumnElement[bool]:
    return func.coalesce(
        ErasureRequest.failure_reason.startswith(FAILURE_AFTER_POSTGRES_COMMIT, autoescape=True),
        False,
    )


def stores_pseudonym() -> ColumnElement[bool]:
    """A request row whose ``user_id`` is its subject's pseudonym (#2598): a
    finalized erasure (``finalized_erasure``), a note row the sweep
    pseudonymized (``note_row_pseudonymized``, since v0.125.0), or (#3222) a
    request that ended without an erasure (``_closed_without_erasure``) and
    carries the salt's fingerprint — only ``pseudonymize_request_initiator``
    stamps one there, when the subject's erasure rewrites it. A row
    finalized before v0.58.1 matches too and stores the raw sub: the caller
    tests the shape (``is_pseudonym``), as ``erased_pseudonyms`` does. Only
    the re-key reads it (``cli.rekey_erasure_pseudonyms``)."""
    return (
        finalized_erasure()
        | (_never_ran() & note_row_pseudonymized())
        | (
            _closed_without_erasure()
            & func.coalesce(
                ErasureRequest.deleted_data_summary.has_key(NOTE_PSEUDONYM_SALT_KEY), False
            )
        )
    )


def finalized_erasure() -> ColumnElement[bool]:
    """An ``erasure_requests`` row whose erasure ran and that stores the pseudonym.

    ``status='complete'`` alone is not enough: the sweep marks a request
    whose user row is already gone ``complete`` without running it, and
    before v0.125.0 that row kept the raw account id (which an IdP may issue
    as 64 hex). Only a run writes ``deleted_data_summary.postgres`` (since
    #360), and only ``_finalize`` stores the pseudonym in ``user_id`` (since
    v0.58.1) — or, since #2268, the failure handler of a request that failed
    after its Postgres step committed (``FAILURE_AFTER_POSTGRES_COMMIT``),
    and since #2286 the sweep for a run interrupted after that commit
    (``INTERRUPTED_AFTER_POSTGRES_COMMIT``, the same prefix).
    """
    return ran_in_postgres() & (
        (ErasureRequest.status == STATUS_COMPLETE)
        | ((ErasureRequest.status == STATUS_FAILED) & _failed_after_commit_marked())
    )


def unrepaired_erasure() -> ColumnElement[bool]:
    """A request that failed after its Postgres step on a version before
    v0.124.0 (#2268): the subject is erased in Postgres, but the row still
    stores the raw sub (no failure handler pseudonymized it then).

    ``reprocess_erasures`` repairs it (``erasure_pseudonym``); until then
    ``erased_pseudonyms`` derives its pseudonym the same way.
    """
    return (
        (ErasureRequest.status == STATUS_FAILED)
        & ran_in_postgres()
        & ~_failed_after_commit_marked()
    )


async def erased_pseudonyms(db: AsyncSession) -> frozenset[str]:
    """The pseudonyms of every member whose erasure ran in Postgres (#2243, #2268).

    What ``restore_editor_details`` takes as ``erased_actors``, so a restore
    walks past every edit one of them made — in a live erasure as in a
    re-run. A finalized row (``finalized_erasure``) gives its stored
    pseudonym when it has the pseudonym's shape (a row finalized before
    v0.58.1 stores the raw sub, and that member's edits predate the revision
    log); a row ``unrepaired_erasure`` matches gives the pseudonym derived
    from its raw sub, which is what the subject's rows carry.

    A row the sweep marked ``complete`` with the ``user_row_already_absent``
    note (``_never_ran``, #2286) may stand for an erasure that did run:
    interrupted after its Postgres commit on a version that wrote the
    summary only after it. Such a row written before v0.125.0 keeps the raw
    sub and gives the pseudonym derived from it, with no shape test (the
    stored value can be a raw sub with the pseudonym's shape); one written
    since stores the pseudonym (``pseudonymized`` in its summary) and gives
    it as is. For a request that really never ran either value is one no row
    carries: a no-op.
    """
    rows = await db.execute(
        select(
            ErasureRequest.user_id,
            (unrepaired_erasure() | legacy_note_row()).label("derive"),
        ).where(finalized_erasure() | unrepaired_erasure() | _never_ran())
    )
    pseudonyms: set[str] = set()
    for user_id, derive in rows.all():
        if derive:
            pseudonyms.add(erasure_pseudonym(user_id))
        elif is_pseudonym(user_id):
            pseudonyms.add(user_id)
    return frozenset(pseudonyms)


async def erasure_request_pseudonyms(db: AsyncSession) -> dict[UUID, str]:
    """Request UUID -> erased actor using the same legacy rules as recall.

    Includes a sweep's already-absent note: an old interrupted erasure can
    lack the Postgres marker. Mapping never trusts identifier shape alone
    for legacy raw subjects; those are explicitly derived by metadata.
    """
    committed_running = (ErasureRequest.status == STATUS_IN_PROGRESS) & ran_in_postgres()
    derive = unrepaired_erasure() | legacy_note_row() | committed_running
    rows = await db.execute(
        select(ErasureRequest.id, ErasureRequest.user_id, derive.label("derive")).where(
            finalized_erasure() | unrepaired_erasure() | _never_ran() | committed_running
        )
    )
    return {
        request_id: erasure_pseudonym(subject) if needs_derive else subject
        for request_id, subject, needs_derive in rows.all()
        if needs_derive or is_pseudonym(subject)
    }


async def historical_erasure_boundaries(db: AsyncSession) -> dict[str, tuple[UUID, datetime]]:
    """First erasure cutoff per pseudonym for historical UUID-less repair.

    A later erasure of the same IdP sub never widens this boundary. Prefer
    the Postgres scrub stamp. Legacy completion can lag the actual erase, so
    fall back conservatively to started_at/requested_at. Ambiguous later rows
    need captured UUID evidence; new pseudonym indexer data stays untouched.
    """
    from models.auth import User

    mapping = await erasure_request_pseudonyms(db)
    in_use = set(
        (await db.execute(select(User.user_id).where(User.user_id.in_(mapping.values())))).scalars()
    )
    boundaries: dict[str, tuple[UUID, datetime]] = {}
    rows = await db.execute(
        select(ErasureRequest).where(ErasureRequest.id.in_(mapping)).order_by(ErasureRequest.id)
    )
    for request in rows.scalars():
        subject = mapping[request.id]
        cutoff = memory_scrub_at(request.deleted_data_summary)
        if cutoff is None:
            cutoff = to_naive_utc(request.started_at or request.requested_at)
        if subject not in in_use and (subject not in boundaries or cutoff < boundaries[subject][1]):
            boundaries[subject] = (request.id, cutoff)
    return boundaries


@dataclass(frozen=True)
class StripCounts:
    """Rowcounts of ``strip_subject_details``.

    Attributes:
        details_stripped: Revision rows whose ``prior.details`` lost the
            subject's keys (memories others authored, #2275) or was replaced
            by the erased marker (memories the subject authored).
        scrub_marked: ``updated`` rows of the subject's memories that got the
            scrubbed marker.
    """

    details_stripped: int
    scrub_marked: int


def revision_edited_details(
    row: AliasedClass[MemoryRevision] | type[MemoryRevision],
) -> ColumnElement[bool]:
    """A revision that changed ``details`` (``revision_changed_field``).

    Its prior still holds the overwritten ``details``, or an earlier erasure
    stripped it (the prior lists ``details`` under ``PRIOR_ERASED_KEY``): it
    changed details all the same (#2235).
    """
    return revision_changed_field(row, "details")


def subject_memory_ids(subject: str) -> CompoundSelect[UUID]:
    """Memories ``subject`` authored or has a revision on.

    The union, not either arm alone: memories created before the revision
    log existed have no rows in it, and an author may never have edited
    their memory. Each arm is index-driven (``memories.user_id`` and
    ``idx_memory_revisions_actor``), so no other tenant's rows are scanned.
    The raw sub before erasure and the pseudonym after it address the same
    memories.
    """
    authored_by = aliased(Memory)
    edited_by = aliased(MemoryRevision)
    return union(
        select(authored_by.id).where(authored_by.user_id == subject),
        select(edited_by.memory_id).where(edited_by.actor_user_id == subject),
    )


def _authored_by(
    row: AliasedClass[MemoryRevision], subject: str, existed_at: datetime | None
) -> ColumnElement[bool]:
    """``row`` is on a memory ``subject`` authored (and, with ``existed_at``,
    was written by then).

    ``existed_at`` bounds a re-run by pseudonym (#2243 review S1) to
    the rows the erasure saw. The memory scrub NULLed the live ``details``
    of every memory the subject authored, so no row written after it can
    hold a value of theirs; without the bound, a re-run would strip and mark
    the rows surviving members wrote on those memories since. Since #2268
    the erasure stores ``memory_scrub_at`` (when it locked the subject's
    memories: every row it saw is older, every later edit waited for its
    commit). A request from before that has only ``completed_at``, stamped
    a few statements after the scrub commits, so a row written in between
    still counts as existing: it holds at most the scrubbed NULL, and erring
    that way only marks it, never keeps a value of the subject's. A request
    with neither (failed after its Postgres step before v0.124.0) is not
    bounded: no value of the subject's is kept, but the history surviving
    members wrote on those memories since is stripped and marked too.
    """
    authored = row.memory_id.in_(select(Memory.id).where(Memory.user_id == subject))
    if existed_at is None:
        return authored
    return authored & (row.at <= existed_at)


def strip_predicate(
    row: AliasedClass[MemoryRevision],
    subject: str,
    *,
    existed_at: datetime | None = None,
) -> tuple[ColumnElement[bool], ...]:
    """Revision rows of a memory ``subject`` authored that still hold a
    ``prior.details`` (the authored arm: stripped whole).

    The keys the subject wrote on memories others authored leave their
    priors per key (``plan_details_erasure``, #2275), not through this
    predicate. ``subject_memory_ids`` is a pre-filter that drives the plan
    from the subject's own rows. ``prior ? 'details'`` makes a re-run match
    nothing. ``existed_at`` bounds it (``_authored_by``).
    """
    return (
        row.memory_id.in_(subject_memory_ids(subject)),
        row.prior.has_key("details"),
        _authored_by(row, subject, existed_at),
    )


def scrub_mark_predicate(
    row: AliasedClass[MemoryRevision], subject: str, *, existed_at: datetime | None = None
) -> tuple[ColumnElement[bool], ...]:
    """Every ``updated`` row of a memory ``subject`` authored that does not
    carry the scrubbed marker yet (and, with ``existed_at``, was written by
    then — ``_authored_by``).

    The marker test leaves an erasure's result set as it was (no row of a
    memory still authored under the raw sub carries it) and makes a re-run
    by pseudonym (#2243) touch, lock and count no row twice. It is a
    containment test, not ``NOT (prior->'scrubbed' ? 'details')``: that one
    is NULL on a prior without the key and would exclude every unmarked row.
    """
    return (
        _authored_by(row, subject, existed_at),
        row.kind == REVISION_KIND_UPDATED,
        ~row.prior.contains({PRIOR_SCRUBBED_KEY: ["details"]}),
    )


def locked_ids(
    model: type[Memory] | type[Context] | type[MemoryRevision] | type[AuditLog] | type[APIKey],
    predicate_on: Callable[[Any], Sequence[ColumnElement[bool]]],
) -> Select[Any]:
    """Ids of the ``model`` rows ``predicate_on`` matches, locked in id order.

    ``predicate_on`` receives an alias of ``model``. Postgres does not pull
    up a sub-select that carries a locking clause, so the rows are locked on
    the sorted output, ascending ``id``, before the UPDATE / DELETE that
    reaches its rows through it rewrites them — two statements over
    overlapping rows queue instead of deadlocking. ``FOR UPDATE`` waits: a
    skipped row would silently keep personal data, so never ``SKIP LOCKED`` /
    ``NOWAIT`` here. Row locks last until the transaction commits, so a later
    statement re-locking a row is free. Used for ``memory_revisions``
    (``locked_revision_ids``, #2242), for ``memories`` / ``contexts``
    (#2263), for ``audit_logs`` (#2287) and for connector ``api_keys`` (#2305).
    """
    row = aliased(model)
    return select(row.id).where(*predicate_on(row)).order_by(row.id).with_for_update()


def locked_revision_ids(
    predicate_on: Callable[[AliasedClass[MemoryRevision]], Sequence[ColumnElement[bool]]],
) -> Select[int]:
    """Ids of the revision rows ``predicate_on`` matches, locked in id order
    (``locked_ids`` over ``memory_revisions``)."""
    return locked_ids(MemoryRevision, predicate_on)


async def _count(
    db: AsyncSession,
    predicate_on: Callable[[AliasedClass[MemoryRevision]], Sequence[ColumnElement[bool]]],
) -> int:
    """How many revision rows ``predicate_on`` matches (a dry run's count)."""
    row = aliased(MemoryRevision)
    return (await db.execute(select(func.count(row.id)).where(*predicate_on(row)))).scalar_one()


async def lock_subject_memories(db: AsyncSession, subject: str, *, deleted_by: bool = False) -> int:
    """Lock ``subject``'s memories (``subject_memory_ids``) in id order.

    Taken before any revision row, so the erasure holds every ``memories``
    row whose log it rewrites before it touches that log — the order edits
    (``MemoryService._lock_for_edit``, then an INSERT) and session rollback
    (memories in id order, then ``undone_by``) use. That closes three gaps a
    per-statement order leaves (#2242 review):

    - an edit cannot slip between the strip's snapshot and the memory scrub
      and copy the subject's live ``details`` into a fresh ``prior``: it
      waits for the erasure to commit and copies the scrubbed value;
    - a rollback holding a memory and waiting on its events, and an erasure
      holding those events and waiting on the memory, cannot form a cycle;
    - two erasures whose subjects edited each other's memories queue on the
      memory rows instead of deadlocking across the revision statements
      (every revision row an erasure locks belongs to a memory it holds).

    Re-locking a row this transaction already holds is free, so calling it
    again (``strip_subject_details`` does) costs one index-driven read.

    With ``deleted_by`` (the live erasure, #2263) the same ordered statement
    also locks the memories whose ``deleted_by`` is ``subject``, or whose
    ``carried_text_origin`` marks the subject (#3288) — other
    members' tombstones the erasure clears later. Locking them in a second
    phase would let two erasures, each holding its own memories, wait on each
    other's. ``memories.deleted_by`` has no index: that arm is a sequential
    scan, as the clear itself is.

    Args:
        db: The session; the caller owns the transaction.
        subject: The raw sub, or the stored salted pseudonym (#2243).
        deleted_by: Also lock the memories ``subject`` deleted.

    Returns:
        How many memories were locked (logged by the restore, #2266).
    """
    scope: CompoundSelect[UUID] = subject_memory_ids(subject)
    if deleted_by:
        forgotten_by = aliased(Memory)
        scope = union(
            *scope.selects,
            select(forgotten_by.id).where(
                or_(forgotten_by.deleted_by == subject, marked_as(forgotten_by, subject))
            ),
        )
    memory = aliased(Memory)
    rows = await db.execute(
        select(memory.id).where(memory.id.in_(scope)).order_by(memory.id).with_for_update()
    )
    return len(rows.all())


async def strip_subject_details(
    db: AsyncSession,
    subject: str,
    *,
    existed_at: datetime | None = None,
    dry_run: bool = False,
    plan: DetailsErasurePlan | None = None,
) -> StripCounts:
    """Strip ``subject``'s ``details`` out of the revision log.

    Three UPDATEs, in this order:

    1. On memories others authored (#2275): the subject's keys leave every
       prior that holds them (``plan.strips``: the states in which the
       replay attributes a key's value to the subject — written by them, or
       carried unchanged by a later whole-dict edit, or put back over theirs
       by a session rollback). The rest of each dict stays — a rebuilt
       version shows the other members' keys — and the removed keys'
       digests join ``PRIOR_ERASED_DETAILS_KEYS_KEY`` (no key name; read
       by a later erasure's replay, and counted by a version rebuild's
       ``partially_unavailable``, #2389). One lock phase over all those
       rows, in id order, then one ``jsonb - text[]`` UPDATE per distinct
       key set and memory (``_strip_editor_keys``).
    2. On memories the subject authored: ``prior.details`` is removed from
       every revision and replaced by ``{"erased": ["details"]}``
       (``PRIOR_ERASED_KEY``) so a rebuilt earlier version reports its
       details as unavailable instead of passing another value off as it.
       The overwritten text stays, as the memory text itself does.
    3. every ``updated`` row of a memory the subject authored gets
       ``{"scrubbed": ["details"]}`` (``PRIOR_SCRUBBED_KEY``): the live
       ``details`` that a rebuild starts from is NULLed by the memory scrub,
       so no version below those events can read it either.

    Without ``plan`` it first locks the subject's memories
    (``lock_subject_memories``), so no edit adds a revision to their logs
    until the caller commits, and reads their logs under those locks. During
    erasure this runs BEFORE the subject's events are pseudonymized (1 finds
    their edits by ``actor_user_id``) and before the memory scrub (2 and 3
    find the authored memories by ``memories.user_id``).

    Args:
        db: The session; the caller owns the transaction.
        subject: The raw sub during erasure, or the stored salted pseudonym
            when re-run over a past erasure (#2243).
        existed_at: On a re-run by pseudonym, the erasure's
            ``memory_scrub_at`` (or, before #2268, its completion): 2 and 3
            then reach only rows written by then (``_authored_by``), so what
            surviving members wrote on the scrubbed memories since stays as
            it is. None during erasure (every row predates it). 1 needs no
            bound: a key attributed to the subject is theirs whenever it was
            written.
        dry_run: Count the rows the UPDATEs would change; write and lock
            nothing.
        plan: The subject's ``plan_details_erasure``, built by the caller
            from the logs read under the memory locks
            (``erase_subject_details``); nothing is locked or read for 1
            then. None builds it here.

    Returns:
        The rowcounts (or the counts they would have); both 0 on a re-run.
    """
    if plan is None:
        if not dry_run:
            await lock_subject_memories(db, subject)
        plan = await plan_subject_details(db, subject)
    if dry_run:
        return StripCounts(
            details_stripped=len(plan.strips)
            + await _count(db, lambda row: strip_predicate(row, subject, existed_at=existed_at)),
            scrub_marked=await _count(
                db, lambda row: scrub_mark_predicate(row, subject, existed_at=existed_at)
            ),
        )
    editor_stripped = await _strip_editor_keys(db, plan.strips)
    stripped = cast(
        CursorResult[Any],
        await db.execute(
            update(MemoryRevision)
            .where(
                MemoryRevision.id.in_(
                    locked_revision_ids(
                        lambda row: strip_predicate(row, subject, existed_at=existed_at)
                    )
                )
            )
            .values(
                prior=MemoryRevision.prior.delete_path(["details"]).op("||", return_type=JSONB)(
                    type_coerce({PRIOR_ERASED_KEY: ["details"]}, JSONB)
                )
            )
        ),
    )
    marked = cast(
        CursorResult[Any],
        await db.execute(
            update(MemoryRevision)
            .where(
                MemoryRevision.id.in_(
                    locked_revision_ids(
                        lambda row: scrub_mark_predicate(row, subject, existed_at=existed_at)
                    )
                )
            )
            .values(
                prior=MemoryRevision.prior.op("||", return_type=JSONB)(
                    type_coerce({PRIOR_SCRUBBED_KEY: ["details"]}, JSONB)
                )
            )
        ),
    )
    return StripCounts(
        details_stripped=editor_stripped + (stripped.rowcount or 0),
        scrub_marked=marked.rowcount or 0,
    )


async def _strip_editor_keys(db: AsyncSession, strips: Sequence[PriorStrip]) -> int:
    """Remove each ``PriorStrip``'s keys from its row's ``prior.details`` (#2275).

    The rows are locked first, all of them in one id-ordered ``FOR UPDATE``
    (the order every revision statement takes, #2242); every one belongs
    to a memory the caller holds. Then one UPDATE per distinct key set and
    memory (the digests are salted with the memory id, #2389):
    ``jsonb_set(prior, '{details}', prior->'details' - keys)``, and the keys'
    digests (``PriorStrip.digests``) appended to
    ``PRIOR_ERASED_DETAILS_KEYS_KEY`` (a later erasure's walk reads them as an
    erased member's values, not as removals). The guards
    keep a row whose ``details`` is gone or not an object (NULL: ``-`` on a
    scalar raises) as it is.

    Returns:
        How many rows were rewritten.
    """
    if not strips:
        return 0
    await db.execute(
        select(MemoryRevision.id)
        .where(
            MemoryRevision.id
            == any_(
                bindparam(
                    "strip_ids", [s.row_id for s in strips], type_=ARRAY(BigInteger), unique=True
                )
            )
        )
        .order_by(MemoryRevision.id)
        .with_for_update()
    )
    groups: dict[tuple[tuple[str, ...], tuple[str, ...]], list[int]] = defaultdict(list)
    for strip in strips:
        groups[(strip.keys, strip.digests)].append(strip.row_id)
    total = 0
    details = MemoryRevision.prior["details"]
    for keys, digests in sorted(groups):
        result = cast(
            CursorResult[Any],
            await db.execute(
                update(MemoryRevision)
                .where(
                    MemoryRevision.id
                    == any_(
                        bindparam(
                            "ids", groups[(keys, digests)], type_=ARRAY(BigInteger), unique=True
                        )
                    ),
                    MemoryRevision.prior.has_key("details"),
                    func.jsonb_typeof(details) == "object",
                )
                .values(
                    prior=func.jsonb_set(
                        func.jsonb_set(
                            MemoryRevision.prior,
                            bindparam("path", ["details"], type_=ARRAY(Text), unique=True),
                            details.op("-", return_type=JSONB)(
                                bindparam("keys", list(keys), type_=ARRAY(Text), unique=True)
                            ),
                            type_=JSONB,
                        ),
                        bindparam(
                            "marker_path",
                            [PRIOR_ERASED_DETAILS_KEYS_KEY],
                            type_=ARRAY(Text),
                            unique=True,
                        ),
                        func.coalesce(
                            MemoryRevision.prior[PRIOR_ERASED_DETAILS_KEYS_KEY],
                            type_coerce([], JSONB),
                        ).op("||", return_type=JSONB)(type_coerce(list(digests), JSONB)),
                        type_=JSONB,
                    )
                )
                .execution_options(synchronize_session=False)
            ),
        )
        total += result.rowcount or 0
    return total


async def pseudonymize_revision_actor(db: AsyncSession, user_id: str, pseudonym: str) -> int:
    """Give the subject's own events ``pseudonym`` as their actor.

    ``actor_user_id`` becomes the salted pseudonym (the same one as the
    memories, so the log still lines up) and ``session_id`` NULL (the
    ``memory_access_events`` rule: an opaque session token has no
    post-erasure value).

    Args:
        db: The session; the caller owns the transaction.
        user_id: The raw sub. Never the pseudonym: a re-run over a past
            erasure (#2243) does not call this.
        pseudonym: The salted pseudonym of ``user_id``.

    Returns:
        How many revision rows were pseudonymized.
    """
    result = cast(
        CursorResult[Any],
        await db.execute(
            update(MemoryRevision)
            .where(
                MemoryRevision.id.in_(
                    locked_revision_ids(lambda row: (row.actor_user_id == user_id,))
                )
            )
            .values(actor_user_id=pseudonym, session_id=None)
        ),
    )
    return result.rowcount or 0


# ---------------------------------------------------------------------------
# #2244, #2275: the live details keys an erased member wrote on another
# author's memory — per key, replayed from the log (``details_provenance``)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PayloadSync:
    """A restored memory whose vector payload ``sync_restored_payloads`` patches.

    Attributes:
        memory_id: The memory.
        version: Its version right after the restore; a row at another
            version by the time of the patch was edited since, and that
            edit synced its own payload.
    """

    memory_id: UUID
    version: int


@dataclass
class RestoreReport:
    """What ``restore_editor_details`` changed (or would change, on a dry run),
    and what ``sync_restored_payloads`` did after the commit (#2266).

    Attributes:
        restored: Memories whose ``details`` lost the subject's keys: each
            went back to the value from before their write, or was removed
            when there was none (#2275; NULL when nothing is left over a
            NULL value). Includes a restore whose value equals the live one
            (#2393): it still writes its version and row.
        unavailable: Memories where the value to go back to for at least one
            key was removed by an earlier erasure: the key was removed. Not
            counted in ``restored``.
        keys_reverted: The subject's live keys put back or removed, over all
            those memories.
        keys_ambiguous: Live keys kept because a state an erasure before
            v0.129.0 stripped whole may hold the subject's value
            (``plan_details_erasure``); never reverted.
        keys_ambiguous_reverted: Such keys removed instead, because the plan
            was made with ``revert_ambiguous`` (#2389,
            ``reprocess_erasures --revert-ambiguous``): a memory where one was
            counts in ``unavailable``. Not in ``keys_reverted``.
        embedding_requeued: Restored live memories whose embedding had not
            succeeded, re-queued in the restore's transaction so the next
            embed writes the payload from the restored row. Always 0 on a
            dry run.
        payload_synced: Points whose payload was patched after the commit.
        payload_skipped_tombstone: Restored memories that are tombstones (or
            gone, or without a context) at patch time: their point is gone
            or going, as ``forget`` leaves it.
        payload_skipped_shared: Restored memories whose point another live
            row shares, or whose patch had nothing left to write: left as it
            is (``metadata_patch_target`` returned None).
        payload_skipped_moved: Restored memories edited between the commit
            and the patch: that edit synced its own payload.
        payload_skipped_requeued: Patches that failed on a row already
            queued for embedding (not ``success``): the next embed rewrites
            the payload.
        payload_requeued_after_error: Patches that failed on an embedded row:
            the row was re-queued for embedding instead.
        payload_requeue_failed: Rows whose patch failed and whose re-queue
            failed too (or whose group could not be read): logged with their
            ids; the point may keep the erased member's ``location`` until
            the row is re-embedded.
        memory_ids: The restored memories, in id order.
        to_sync: The restored memories, for ``sync_restored_payloads``.
    """

    restored: int = 0
    unavailable: int = 0
    keys_reverted: int = 0
    keys_ambiguous: int = 0
    keys_ambiguous_reverted: int = 0
    embedding_requeued: int = 0
    payload_synced: int = 0
    payload_skipped_tombstone: int = 0
    payload_skipped_shared: int = 0
    payload_skipped_moved: int = 0
    payload_skipped_requeued: int = 0
    payload_requeued_after_error: int = 0
    payload_requeue_failed: int = 0
    memory_ids: list[UUID] = field(default_factory=list)
    to_sync: list[PayloadSync] = field(default_factory=list)


def memory_scrub_at(summary: Mapping[str, Any] | None, *, strict: bool = True) -> datetime | None:
    """``summary.postgres.memory_scrub_at`` (#2268) as naive UTC, or None.

    When the erasure locked the subject's memories, as ``_execute`` stores it
    in the request's summary (since v0.124.0). None when the summary has no
    ``postgres`` section or no such key.

    Raises:
        ValueError: The value is not an ISO time and ``strict`` (the re-run's
            strip bound: a wrong bound would strip rows it must not). With
            ``strict=False`` it gives None (the payload re-drive, which then
            reads without a bound).
    """
    scrubbed = (postgres_section(summary) or {}).get("memory_scrub_at")
    if not isinstance(scrubbed, str):
        return None
    try:
        return to_naive_utc(datetime.fromisoformat(scrubbed))
    except ValueError:
        if strict:
            raise
        return None


async def restored_payload_syncs(
    db: AsyncSession, pseudonym: str, *, since: datetime | None
) -> list[PayloadSync]:
    """The memories an erasure run restored under ``pseudonym`` (#2302).

    Read back from the restore's own revision rows (``restore_editor_details``
    writes one per restored memory: ``kind='updated'``, ``writer='erasure'``,
    ``actor_user_id`` = the pseudonym, ``at`` = after ``memory_scrub_at``),
    for a run whose in-memory ``RestoreReport`` was lost with its process
    (interrupted after the Postgres commit, #2286): what
    ``sync_restored_payloads`` needs to patch their vector payloads. One
    entry per memory, at its newest such revision's version — a row edited
    since has moved past it and is skipped by the patch, as in the live run.
    A later restore under the same pseudonym (the re-run, or an erasure of
    the same sub registered again) is included too: the patch is idempotent.

    ``since`` is the run's ``memory_scrub_at``. None (a summary without a
    usable one, or a note row of a run interrupted on v0.124.x) reads every
    such row of the pseudonym: an earlier restore under it is patched too,
    which the idempotent, version-checked patch makes harmless — leaving a
    restored point with the erased member's ``location`` is not. Reads
    ``idx_memory_revisions_actor``: the pseudonym's rows only.
    """
    bound = [] if since is None else [MemoryRevision.at >= since]
    rows = await db.execute(
        select(MemoryRevision.memory_id, func.max(MemoryRevision.version))
        .where(
            MemoryRevision.actor_user_id == pseudonym,
            MemoryRevision.writer == REVISION_WRITER_ERASURE,
            MemoryRevision.kind == REVISION_KIND_UPDATED,
            *bound,
        )
        .group_by(MemoryRevision.memory_id)
        .order_by(MemoryRevision.memory_id)
    )
    return [PayloadSync(memory_id, version) for memory_id, version in rows.all()]


def payload_counts(report: RestoreReport) -> dict[str, int]:
    """The summary keys of ``sync_restored_payloads``'s outcome, as the erasure summary and
    the re-run report name them (#2266)."""
    return {
        "details_payload_synced": report.payload_synced,
        "details_payload_skipped_tombstone": report.payload_skipped_tombstone,
        "details_payload_skipped_shared": report.payload_skipped_shared,
        "details_payload_skipped_moved": report.payload_skipped_moved,
        "details_payload_skipped_requeued": report.payload_skipped_requeued,
        "details_payload_requeued_after_error": report.payload_requeued_after_error,
        "details_payload_requeue_failed": report.payload_requeue_failed,
    }


async def _updated_rows(db: AsyncSession, subject: str) -> list[DetailsEdit]:
    """The ``updated`` rows of the memories ``subject`` edited and did not author.

    The input of ``plan_details_erasure`` (#2275). Every ``updated`` row,
    ``details_changed`` set on those that changed ``details``; the replay
    reads those only.

    Index-driven: the subject's rows by ``idx_memory_revisions_actor``, then
    each memory's log by ``idx_memory_revisions_memory``. A legacy row
    without a context has no log. Tombstones are included: ``forget`` keeps
    the log, and an un-forget would bring the subject's value back.
    """
    edited = select(MemoryRevision.memory_id).where(MemoryRevision.actor_user_id == subject)
    rows = (
        await db.execute(
            select(
                MemoryRevision.memory_id,
                MemoryRevision.version,
                MemoryRevision.id,
                MemoryRevision.actor_user_id,
                MemoryRevision.writer,
                MemoryRevision.prior["details"].label("details"),
                MemoryRevision.prior[PRIOR_ERASED_KEY].has_key("details").label("erased"),
                MemoryRevision.prior[PRIOR_ERASED_DETAILS_KEYS_KEY].label("erased_keys"),
                MemoryRevision.prior[PRIOR_RESTORED_FROM_KEY].as_integer().label("restored_from"),
                MemoryRevision.prior[PRIOR_DETAILS_RESTORED_FROM_KEY].label("restored_from_by_key"),
                MemoryRevision.prior.has_key(PRIOR_DETAILS_RESTORED_FROM_KEY).label(
                    "has_restore_map"
                ),
                revision_edited_details(MemoryRevision).label("details_changed"),
            )
            .join(Memory, Memory.id == MemoryRevision.memory_id)
            .where(
                MemoryRevision.memory_id.in_(edited),
                Memory.user_id != subject,
                Memory.context_id.is_not(None),
                MemoryRevision.kind == REVISION_KIND_UPDATED,
            )
            .order_by(MemoryRevision.memory_id, MemoryRevision.version, MemoryRevision.id)
        )
    ).all()
    return [
        DetailsEdit(
            memory_id=row.memory_id,
            version=row.version,
            id=row.id,
            actor_user_id=row.actor_user_id,
            writer=row.writer,
            details=row.details,
            erased=bool(row.erased),
            erased_keys=frozenset(row.erased_keys if isinstance(row.erased_keys, list) else ()),
            restored_from=row.restored_from,
            restored_from_by_key=(
                (row.restored_from_by_key if isinstance(row.restored_from_by_key, dict) else {})
                if row.has_restore_map
                else None
            ),
            details_changed=bool(row.details_changed),
        )
        for row in rows
    ]


def _requeue_unembedded(memory: Memory, report: RestoreReport) -> None:
    """Re-queue a restored live row whose embedding has not succeeded.

    ``pending`` / ``processing`` / ``failed`` may have no point yet, and a run
    in flight may already have read the subject's ``details``: the row goes
    back to ``pending`` with a fresh retry budget (the embedding switch's
    re-queue; ``requeue_embedding`` is fenced to ``success``). A run in flight
    then loses its claim when it tries to stamp ``success``, and the sweep
    re-embeds from the restored row, whose payload replaces whatever the
    earlier run wrote. Inside the restore's transaction: no vector store.
    """
    if memory.deleted_at is not None or memory.context_id is None:
        return
    if memory.embedding_status == "success":
        return
    if memory.embedding_error == ERASED_AUTHOR_EMBEDDING_ERROR:
        # #2393: the author was erased; the row stays out of the queue until
        # the admin retry or a model switch (no point to rebuild for it).
        return
    memory.embedding_status = "pending"
    memory.embedding_error = None
    memory.embedding_retry_count = 0
    report.embedding_requeued += 1


async def sync_restored_payloads(
    db: AsyncSession, syncs: Sequence[PayloadSync], report: RestoreReport
) -> None:
    """Bring the restored memories' points in line with the restored ``details``.

    Called AFTER the restore's transaction committed, in the same session (a
    fresh transaction), by the live erasure and by the re-run (#2266): no
    vector-store round trip happens while the subject's memories are locked.
    Runs the shared post-commit payload step (``payload_sync``, #2283, as
    ``session_rollback`` does) in groups of ``PAYLOAD_SYNC_GROUP`` rows, one
    transaction each: the group's rows are read
    ``FOR SHARE`` in id order and held until the group commits, so an edit
    that lands meanwhile waits and then syncs its own payload over this one,
    and no row waits on more than one group's round trips. Per row:

    - a tombstone (or a row gone, or without a context) is skipped: its point
      is gone or going, as ``forget`` leaves it;
    - a row whose version moved since the restore was edited, and that edit
      synced its own payload: skipped;
    - else the ``location`` payload is patched — whatever the row's
      ``embedding_status``: a row the restore re-queued may still have a
      point carrying the subject's location. The point, the keys and the
      chunk cascade follow ``MemoryService._sync_metadata_payload``
      (``metadata_patch_target``; a point another live row shares, or a
      patch with nothing left to write, is left as it is).

    Nothing here fails the caller: the request's Postgres work is committed
    already, and no later run would find the restore again. A row whose
    patch fails — for any reason, the vector store or a read in between —
    degrades to an embedding re-queue (``requeue_embedding``: the sweep's
    upsert rewrites the whole payload from the row); a row not ``success`` is
    queued already (``RequeueEmbeddingOnFailure``). A re-queue that fails too
    is counted (``payload_requeue_failed``) and logged, and the next row goes
    on. Each row runs in a SAVEPOINT, so a failed statement leaves the group
    usable.
    Logs carry ids only, never values.

    Semantics: between the restore's commit and the patch — or, when the
    patch fails, until the embedding sweep re-embeds the row — the point may
    still carry the ``location`` the erased member wrote.

    Args:
        db: The session; its restore transaction has committed.
        syncs: ``RestoreReport.to_sync``.
        report: Gets the ``payload_*`` counts.
    """
    if not syncs:
        return
    versions = {sync.memory_id: sync.version for sync in syncs}
    routes: dict[UUID, tuple[str, bool]] = {}
    policy = RequeueEmbeddingOnFailure("erasure_details_payload", reason="erasure_details_payload")

    def plan(memory_id: UUID, rows: Mapping[UUID, Any] | None) -> PlannedPatch[Memory] | None:
        memory = rows.get(memory_id) if rows is not None else None
        if memory is None or memory.deleted_at is not None or memory.context_id is None:
            report.payload_skipped_tombstone += 1
            return None
        if memory.version != versions[memory_id]:
            report.payload_skipped_moved += 1
            logger.info(
                "erasure_details_payload_moved",
                memory_id=str(memory_id),
                restored_version=versions[memory_id],
                version=memory.version,
            )
            return None
        return PlannedPatch(memory.id, memory, embedded=memory.embedding_status == "success")

    async def apply(patch: PlannedPatch[Memory]) -> None:
        await _sync_one_payload(db, patch.data, routes, report)

    try:
        await sync_payloads_after_commit(
            db, sorted(versions), memory_id=lambda i: i, plan=plan, apply=apply, on_failure=policy
        )
    finally:
        report.payload_requeued_after_error += policy.requeued_after_error
        report.payload_skipped_requeued += policy.skipped_requeued
        report.payload_requeue_failed += policy.requeue_failed


async def _sync_one_payload(
    db: AsyncSession,
    memory: Memory,
    routes: dict[UUID, tuple[str, bool]],
    report: RestoreReport,
) -> None:
    """Patch one restored row's point (``sync_restored_payloads``).

    Raises on any failure: ``RequeueEmbeddingOnFailure`` re-queues the row.
    """
    from services.content_chunk_writer import chunk_cascade_needed
    from services.context_routing import resolve_collection_name
    from services.memory_service import (
        metadata_patch_target,
        metadata_payload_patch,
        restore_payload_request,
    )

    async with db.begin_nested():
        updates, delete_keys = metadata_payload_patch(
            restore_payload_request(memory, {"details"}), None, memory.details
        )
        # Issue #78: date-range filters read the payload's updated_at.
        updates["updated_at"] = to_utc_iso(memory.updated_at)
        target = await metadata_patch_target(db, memory.id, memory.point_id, updates, delete_keys)
        if target is None:
            report.payload_skipped_shared += 1
            return
        if memory.context_id not in routes:
            context_id = cast(UUID, memory.context_id)
            routes[context_id] = (
                await resolve_collection_name(db, context_id),
                await chunk_cascade_needed(db, context_id),
            )
        collection, cascade = routes[cast(UUID, memory.context_id)]
        await update_memory_payload_in_qdrant(
            memory_id=target.point_id,
            payload_updates=target.updates,
            collection_name=collection,
            delete_keys=target.delete_keys or None,
            cascade_chunks=cascade and target.own_point,
        )
    report.payload_synced += 1


def _with_live_trigger(memory: Memory, value: Any) -> tuple[Any, bool]:
    """``value`` as a time memory can hold it (#2266).

    A ``type='time'`` row must keep its trigger window
    (``valid_trigger_window_format``). A value's trigger goes back normalized
    (``normalize_trigger``; one already normalized is unchanged): a trigger
    written while the row was not a time memory was never normalized, and a
    ``from`` / ``until`` of any other shape would fail the CHECK. Where the
    value has no usable
    trigger — it is unavailable (None), or the author wrote it before the row
    became a time memory — the live trigger's window is merged in: only its
    window keys (``trigger_window``), since the erased member may have
    written it and its ``text`` is theirs. The live one is normalized: every
    write path runs ``_apply_time_trigger``.

    Returns:
        The value to write, and whether the live trigger was merged in.
    """
    if memory.type != MEMORY_TYPE_TIME:
        return value, False
    trigger = value.get("trigger") if isinstance(value, dict) else None
    if trigger is not None:
        # normalized or not: a normalized trigger normalizes to itself, and
        # one written on a non-time row (date-only from/until, missing parts)
        # gets the window the CHECK needs, or falls through to the live one
        try:
            return {**value, "trigger": normalize_trigger(trigger)}, False
        except TriggerValidationError:
            pass
    live = memory.details.get("trigger") if isinstance(memory.details, dict) else None
    return {**(value if isinstance(value, dict) else {}), "trigger": trigger_window(live)}, True


async def plan_subject_details(
    db: AsyncSession,
    subject: str,
    *,
    erased_actors: Collection[str] = frozenset(),
    rows: Sequence[DetailsEdit] | None = None,
    revert_ambiguous: bool = False,
) -> DetailsErasurePlan:
    """``plan_details_erasure`` over the logs of the memories ``subject``
    edited and did not author (#2275).

    Reads ``_updated_rows`` (unless given) and the live ``details`` and
    author of each of those memories — under the caller's memory locks
    during erasure, as of the statement on a dry run. ``revert_ambiguous``
    is ``plan_details_erasure``'s (#2389: the re-run's opt-in only).
    """
    if rows is None:
        rows = await _updated_rows(db, subject)
    ids = sorted({row.memory_id for row in rows})
    if not ids:
        return DetailsErasurePlan()
    live = {
        memory_id: (details, author)
        for memory_id, details, author in (
            await db.execute(
                select(Memory.id, Memory.details, Memory.user_id)
                .where(Memory.id.in_(ids))
                .order_by(Memory.id)
            )
        ).all()
    }
    return plan_details_erasure(
        rows, live, subject, erased_actors=erased_actors, revert_ambiguous=revert_ambiguous
    )


async def restore_editor_details(
    db: AsyncSession,
    subject: str,
    *,
    actor: str,
    dry_run: bool = False,
    erased_actors: Collection[str] = frozenset(),
    plan: DetailsErasurePlan | None = None,
) -> RestoreReport:
    """Put back the ``details`` keys ``subject`` wrote on memories others authored.

    Per key (#2275, ``plan_details_erasure``): every live key whose value
    the subject introduced — wrote, or left live under a later member's
    whole-dict edit that carried it unchanged — goes back to the value it
    had before their write (past every value an erased member wrote), or is
    removed when it had none. Keys a later member rewrote stay theirs; keys
    the subject removed stay removed. A key whose value to go back to an
    earlier erasure stripped is removed (``unavailable``). Memories the
    subject authored are not touched here: ``_scrub_surviving_memories``
    NULLs their ``details``.

    Each restore is an edit of its own: ``version`` + 1, ``updated_at`` now,
    and one ``updated`` revision row with ``writer='erasure'``, ``actor`` as
    its actor and ``{"details": <the overwritten value minus the subject's
    keys>, "erased_details_keys": <their digests>, "restored_from":
    <from_version>, "details_restored_from": <key digest to version>}`` as
    its prior (#2393) — stripped like
    every other prior, so the subject's value is in none, a later erasure
    can tell whose keys are live, ``expected_version`` protects the restored
    value from a stale edit, and a rebuilt version shows the other members'
    keys. The memory's last writer (``agent_id`` / ``session_id``) becomes
    none. A restore to a value equal to the live one still writes its
    version and row (#2393): the row records where each key's value came
    from, which a later erasure reads.

    Order and locks: without ``plan``, the subject's memories are locked
    first, in id order (``lock_subject_memories``, the order every edit and
    session rollback takes), so the log read after it is exact and no edit
    lands in between. During erasure this runs BEFORE
    ``strip_subject_details`` and ``pseudonymize_revision_actor``: it finds
    the subject's edits by ``actor_user_id == subject``, and the new row's
    actor is the pseudonym. The locks are held until the caller commits. No
    vector-store call happens here (#2266): a restored live row whose
    embedding has not succeeded is re-queued in this transaction, and every
    restored row is listed in ``report.to_sync`` for
    ``sync_restored_payloads``, which the caller runs after its commit.

    The resource indexer (and a Sleep merge) rewrites ``details`` without a
    revision; the replay sees that change in the next edit's prior and
    attributes it to the edit before it — when that edit is the subject's,
    the restore puts the indexer's keys back to their older values and the
    strip removes the indexer's values from the priors, until the indexer's
    next run writes them again. No special case (a known residual).

    Args:
        db: The session; the caller owns the transaction.
        subject: The id as ``memory_revisions.actor_user_id`` and
            ``memories.user_id`` hold it now: the raw sub during erasure, the
            stored salted pseudonym when re-run over a past erasure (#2243).
        actor: The pseudonym written as the new rows' actor — never the raw
            sub, which must not outlive the erasure.
        dry_run: Compute what would change and write nothing (no row, no
            row lock: the log is read as of the statement, which a preview
            can afford); ``to_sync`` stays empty.
        erased_actors: Pseudonyms of other erased members
            (``erased_pseudonyms``): their values are walked past.
        plan: The subject's plan, built by the caller under the memory locks
            (``erase_subject_details``); nothing is locked or read for it
            then. None builds it here.

    Returns:
        The counts, the restored memories and the payloads to sync.
    """
    if plan is None:
        locked = 0 if dry_run else await lock_subject_memories(db, subject)
        plan = await plan_subject_details(db, subject, erased_actors=erased_actors)
        logger.info("erasure_restore_locked", locked=locked)
    report = RestoreReport(keys_ambiguous=plan.keys_ambiguous)
    logger.info("erasure_restore_candidates", targets=len(plan.reverts))
    if not plan.reverts:
        return report
    memories = {
        memory.id: memory
        for memory in (
            await db.execute(
                select(Memory)
                .where(Memory.id.in_([r.memory_id for r in plan.reverts]))
                .order_by(Memory.id)
                .execution_options(populate_existing=True)
            )
        ).scalars()
    }
    for revert in plan.reverts:
        memory = memories.get(revert.memory_id)
        if memory is None:
            continue  # gone since the plan read (never under the locks)
        # #2389: ambiguous keys a ``revert_ambiguous`` plan removes
        ambiguous = sum(1 for r in revert.reverts if r.ambiguous)
        value, trigger_kept = _with_live_trigger(memory, copy.deepcopy(revert.result))
        # A value equal to the live one is still written (#2393): the plan
        # lists only memories holding a live key of the subject's, so that
        # value is still attributed to the subject's edit. Without this row a
        # later erasure of the member who wrote it first finds none of its own
        # keys live, and the result depends on the erasure order. The one
        # exception is a revert of the trigger alone whose live window went
        # back in: nothing of anyone else's is put back, and the row would
        # attribute that window to the subject again, so every re-run would
        # write another.
        if (
            memory.details == value
            and trigger_kept
            and all(r.key == "trigger" for r in revert.reverts)
        ):
            report.keys_ambiguous += ambiguous  # the live trigger stays: kept
            continue
        if revert.unavailable:
            report.unavailable += 1
        else:
            report.restored += 1
        report.keys_reverted += len(revert.reverts) - ambiguous
        report.keys_ambiguous_reverted += ambiguous
        report.memory_ids.append(memory.id)
        if dry_run:
            continue
        memory.details = value
        memory.updated_at = utcnow()
        memory.version = memory.version + 1
        record_revision(
            db,
            memory,
            kind=REVISION_KIND_UPDATED,
            actor_user_id=actor,
            at=memory.updated_at,
            prior={
                "details": copy.deepcopy(revert.prior),
                PRIOR_ERASED_DETAILS_KEYS_KEY: list(revert.erased_keys),
                PRIOR_RESTORED_FROM_KEY: revert.from_version,
                PRIOR_DETAILS_RESTORED_FROM_KEY: revert.restored_from_by_key,
            },
            writer=REVISION_WRITER_ERASURE,
            provenance=WriteProvenance(None, None),
        )
        _requeue_unembedded(memory, report)
        report.to_sync.append(PayloadSync(memory.id, memory.version))
        logger.info(
            "erasure_details_restored",
            memory_id=str(memory.id),
            keys=len(revert.reverts),
            ambiguous=ambiguous,
            from_version=revert.from_version,
            unavailable=revert.unavailable,
            trigger_kept=trigger_kept,
        )
    if report.to_sync:
        await db.flush()
    return report


@dataclass(frozen=True)
class SubjectDetailsErasure:
    """What ``erase_subject_details`` did (or would do, on a dry run)."""

    restore: RestoreReport
    strip: StripCounts


async def erase_subject_details(
    db: AsyncSession,
    subject: str,
    *,
    actor: str,
    erased_actors: Collection[str],
    existed_at: datetime | None = None,
    dry_run: bool = False,
    revert_ambiguous: bool = False,
) -> SubjectDetailsErasure:
    """Restore, then strip, ``subject``'s ``details`` — one log read (#2268).

    The two steps of the live erasure (``_delete_postgres``) and of the
    re-run (``reprocess_erasures``), in that order: ``restore_editor_details``
    then ``strip_subject_details``. The subject's memories are locked first
    (``lock_subject_memories``; free when the caller holds them already),
    their logs and live ``details`` are read once under those locks, and one
    ``plan_details_erasure`` (#2275) drives both steps: the ``erasure`` rows
    the restore adds sit on top of each log and hold no key of the
    subject's, so the strip works from the same plan.

    Args:
        db: The session; the caller owns the transaction.
        subject: The raw sub during erasure, or the stored pseudonym on a
            re-run.
        actor: The pseudonym written as the restore rows' actor.
        erased_actors: Other erased members' pseudonyms
            (``erased_pseudonyms``, without the subject's).
        existed_at: The re-run's bound for the authored arm of the strip
            (``_authored_by``); None during erasure.
        dry_run: Count; write and lock nothing.
        revert_ambiguous: Also remove the live keys the plan finds ambiguous
            (#2389): only ``reprocess_erasures --revert-ambiguous`` passes it;
            the live erasure keeps them.

    Returns:
        The restore report (its ``to_sync`` for ``sync_restored_payloads``
        after the caller's commit) and the strip counts.
    """
    locked = 0 if dry_run else await lock_subject_memories(db, subject)
    rows = await _updated_rows(db, subject)
    plan = await plan_subject_details(
        db, subject, erased_actors=erased_actors, rows=rows, revert_ambiguous=revert_ambiguous
    )
    logger.info(
        "erasure_details_rows",
        locked=locked,
        rows=len(rows),
        memories=len(plan.memory_ids),
        reverts=len(plan.reverts),
        strips=len(plan.strips),
        ambiguous=plan.keys_ambiguous,
        ambiguous_reverted=sum(1 for m in plan.reverts for r in m.reverts if r.ambiguous),
    )
    restore = await restore_editor_details(
        db, subject, actor=actor, dry_run=dry_run, erased_actors=erased_actors, plan=plan
    )
    strip = await strip_subject_details(
        db, subject, existed_at=existed_at, dry_run=dry_run, plan=plan
    )
    return SubjectDetailsErasure(restore=restore, strip=strip)
