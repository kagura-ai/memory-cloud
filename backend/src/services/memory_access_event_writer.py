"""Writer for memory_access_events (RFC-0002 P0-5, Issue #1278).

Hot-path-safe and **fail-open** (design F3 D24): runs on an INDEPENDENT db
session (so the audit write neither joins nor poisons the caller's
transaction, and a caller rollback never loses the audit row), swallows DB
failures with a structured warning that logs ``error_type`` — never
``str(exc)`` (the credential-leak guard, ``llm_call_log_writer`` precedent).
Validation errors (bad enum) RAISE from :func:`record_memory_access_event`;
:func:`emit_memory_access_event` turns an operation outside the vocabulary into
an ERROR log (``mae_vocabulary_gap``) and no row, so a vocabulary gap never
changes the caller's response (#2007). A dropped event degrades observability,
not security — P0 policy decisions are advisory.

**Audited population**: requests carrying **verified agent identity** are
written (D34). People (session, OAuth and plain-key principals, #3165) are
written at the level :func:`people_level` returns (``MEMORY_ACCESS_EVENTS_PEOPLE``,
default ``off``): at ``off``, :func:`emit_memory_access_event` returns after
one cached settings read and one contextvar read, so legacy (unbound) traffic
gains no hot-path write — the RFC-0002 backward-compatibility contract. At
``denies`` a person's refused operations and completed context exports are
written; at ``all`` every operation of the vocabulary, writes included.

**Read lanes** (#3165, D10): the success rows of the lanes that wrote only
denies before v0.204.0 (``list``, ``changes_since``, ``recall_upcoming``,
``recall_nearby``, ``explore``, the REST list and graph, the session
``bootstrap``) go through :func:`emit_read_success`. People get them at
``all``; agent-bound traffic only with ``MEMORY_ACCESS_EVENTS_AGENT_READ_LANES``
(:func:`agent_read_lanes_on`, default off), because a polling agent would
otherwise add a row per poll. Their emit points are the handlers, not a
service chokepoint: the low-level query functions take no caller identity.

**One deny row per refused request** (#3165, D6): every refused request
writes at most one ``denied`` row, for agents and people alike — the first
deny emitted in the request claims it (:func:`_claim_request_deny`), so a gate
and the operation's own raise site never both write. Deny rows are capped per
account (agents: per agent) and process (:data:`DENY_CAP_PER_WINDOW` a
minute), because the append-only trigger never lets them be deleted.

**Bounded and loud** (#3165): a write runs under a 0.5 s deadline
(:data:`MAE_WRITE_DEADLINE_S`) around checkout, guard, insert and commit, so a
starved pool costs a request at most that long. The write is a task of its
own: past the deadline it is cancelled and unwinds (rollback, connection
close) without the request waiting for it. A lost row is an ERROR line
``memory_access_event_write_failed`` (``error_type="deadline"`` for the
deadline) and increments :func:`dropped_row_count`; that line is the alert
signal for lost rows. A failure or the deadline after the commit (the session
teardown) loses no row: it logs ``memory_access_event_write_late_after_commit``
at WARNING and counts nothing.
"""

from __future__ import annotations

import asyncio
import time
from collections import deque
from collections.abc import Sequence
from contextlib import aclosing
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID

from services import audit_mirror
from utils.logger import get_logger

logger = get_logger(__name__)

# Max recall result memory_ids stored in event_metadata (identifiers only,
# content never; under the 4 KB cap).
MAX_METADATA_MEMORY_IDS = 32

# #1286 (P0-5): request-scoped dedup for shadow ``would_deny`` rows. One
# request can legitimately traverse several binding gates that evaluate the
# SAME denied context (MCP pre-gate → declared-context isolation gate →
# memory-id gate); without dedup the shadow→enforce ramp metric double-counts.
# Keyed on (operation, requested_context_id, access, filter_kind) so DISTINCT
# contexts evaluated in one request (e.g. update's declared context vs the
# memory's own) still land their own rows, and (#1299) the per-memory
# row-filter aggregate (filter_kind='type_source') never collides with the
# context-level gate's would_deny for the same (operation, context, access) —
# they are different ramp signals. Task-context isolation gives each ASGI
# request a fresh empty set — the same per-request guarantee AgentScope
# relies on. Hard denies are not deduped here: they go through the request's
# one deny claim instead (#3165, :func:`_gate_deny`), which drops every deny
# after the first of the operation and every one past the per-agent cap.
_would_deny_emitted: ContextVar[frozenset[tuple[str, str | None, str | None, str | None]]] = (
    ContextVar("mae_would_deny_emitted", default=frozenset())
)


class _DenyClaim:
    """Whether the current operation already wrote (or the cap dropped) its
    one deny row. Mutated in place: the contextvar holds the same object in
    the child tasks of the request (``asyncio.wait_for`` under
    ``execute_with_timeout`` copies the context on Python 3.11), so a claim
    taken in one is seen by the request and by the next."""

    __slots__ = ("taken",)

    def __init__(self) -> None:
        self.taken = False


# #3165 (D6): the current operation's deny claim. A fresh one is installed per
# operation (:func:`reset_request_deny_claim`): by the REST correlation
# middleware and the MCP authentication per HTTP request, and by
# ``execute_tool_call`` per MCP tool call (a 2025-03-26 JSON-RPC batch runs
# several in one request).
_request_deny_claim: ContextVar[_DenyClaim | None] = ContextVar(
    "mae_request_deny_claim", default=None
)

# #3165: deny rows per account (agents: per agent) and process in a sliding
# window. Past the cap, one more row marks ``deny_rows_capped`` and the rest of
# the window is dropped. Per process: the effective cap is this times the
# worker count.
DENY_CAP_PER_WINDOW = 60
DENY_CAP_WINDOW_S = 60.0
# The window map is swept of idle keys once it holds this many.
_DENY_CAP_SWEEP_AT = 4096
_deny_windows: dict[str, deque[float]] = {}
_deny_capped_until: dict[str, float] = {}


class MemoryAccessVocabularyError(ValueError):
    """A value outside the memory_access_events CHECK vocabularies."""


PeopleLevel = Literal["off", "denies", "all"]

# #3165: the principal kinds recorded as people. Every other kind (resource
# tokens, management grants, operators, system jobs, unknown) writes nothing.
PERSON_PRINCIPAL_KINDS: frozenset[str] = frozenset({"session", "api_key", "oauth"})

# #3165: one write (checkout, live-user guard, insert, commit) takes at most
# this long; past it the row is dropped with an ERROR line.
MAE_WRITE_DEADLINE_S = 0.5

# #3165 (G9 item 3): rows lost to a failed or late write, in this process.
_dropped_rows = 0

# #3165: writes still running, held so a write cancelled at the deadline is not
# garbage-collected while it unwinds (rollback, session close) on its own.
_write_tasks: set[asyncio.Task[None]] = set()


def _write_task_done(task: asyncio.Task[None]) -> None:
    """Release a finished write; retrieve the error a detached unwind raised."""
    _write_tasks.discard(task)
    if not task.cancelled():
        task.exception()  # marks it retrieved; the caller already logged the drop


@dataclass(frozen=True)
class ContextRow:
    """One more row of the same event, for another context (#3165).

    A cross-context recall writes one row per searched context, and the REST
    list across contexts one per context of its page, each workspace in one
    write: the other fields (principal, operation, trace, query hash) are the
    first row's. ``context_id`` is None only for memories with no context.
    """

    context_id: UUID | None
    result_count: int | None
    event_metadata: dict[str, Any] | None


def people_level() -> PeopleLevel:
    """Which access events are written for people (#3165).

    ``off``: none. ``denies``: refused operations and completed context
    exports. ``all``: every operation in the MAE vocabulary. Reads
    ``MEMORY_ACCESS_EVENTS_PEOPLE`` through the cached settings.
    """
    from config.settings import get_settings

    return get_settings().memory_access_events_people


def agent_read_lanes_on() -> bool:
    """Whether agent-bound traffic writes the read-lane success rows (#3165, D10).

    Reads ``MEMORY_ACCESS_EVENTS_AGENT_READ_LANES`` through the cached
    settings. The agent rows written before v0.204.0 do not depend on it.
    """
    from config.settings import get_settings

    return bool(get_settings().memory_access_events_agent_read_lanes)


def reset_request_deny_claim() -> None:
    """Start a request (an MCP tool call) with its deny row unclaimed (#3165).

    Call it in the task the operation's handler runs in or in a parent of it,
    before any child task: the children share the claim installed here.
    """
    _request_deny_claim.set(_DenyClaim())


def clear_deny_state() -> None:
    """Forget every deny window and the current request's claim (tests)."""
    _deny_windows.clear()
    _deny_capped_until.clear()
    reset_request_deny_claim()


def _claim_request_deny() -> bool:
    """True once per request: the one deny row it may write (#3165, D6)."""
    claim = _request_deny_claim.get()
    if claim is None:
        # Outside any request (a background task, a test): a claim for this
        # task's context from here on.
        claim = _DenyClaim()
        _request_deny_claim.set(claim)
    if claim.taken:
        return False
    claim.taken = True
    return True


DenyCapVerdict = Literal["write", "write_capped", "drop"]


def _deny_cap(key: str) -> DenyCapVerdict:
    """The per-account deny cap (#3165): ``write`` under it; ``write_capped``
    for the one marker row when it is first hit in a window; ``drop`` after.

    The marker counts in the window and no second marker is written within a
    window of the first, so any 60 s hold at most :data:`DENY_CAP_PER_WINDOW`
    rows plus one marker.
    """
    now = time.monotonic()
    if len(_deny_windows) >= _DENY_CAP_SWEEP_AT:
        idle = [k for k, w in _deny_windows.items() if not w or now - w[-1] >= DENY_CAP_WINDOW_S]
        for stale in idle:
            _deny_windows.pop(stale, None)
            _deny_capped_until.pop(stale, None)
    window = _deny_windows.setdefault(key, deque())
    while window and now - window[0] >= DENY_CAP_WINDOW_S:
        window.popleft()
    if len(window) < DENY_CAP_PER_WINDOW:
        window.append(now)
        return "write"
    if _deny_capped_until.get(key, 0.0) <= now:
        # One marker a window: it takes a place in the window, and no other
        # marker is written until it has left it. Rows still go in as places
        # free up; the rest is dropped.
        window.append(now)
        _deny_capped_until[key] = now + DENY_CAP_WINDOW_S
        return "write_capped"
    logger.debug("mae_deny_capped")
    return "drop"


def _gate_deny(
    key: str, outcome: str, metadata: dict[str, Any] | None
) -> tuple[bool, dict[str, Any] | None]:
    """The claim and the cap of a deny row: ``(write?, the row's metadata)``.

    The marker row gets ``deny_rows_capped``. Rows other than ``denied`` pass
    unchanged.
    """
    if outcome != "denied":
        return True, metadata
    if not _claim_request_deny():
        return False, metadata
    verdict = _deny_cap(key)
    if verdict == "drop":
        return False, metadata
    if verdict == "write_capped":
        return True, {**(metadata or {}), "deny_rows_capped": True}
    return True, metadata


def dropped_row_count() -> int:
    """Rows this process failed to write (failure or deadline) since start."""
    return _dropped_rows


def person_query_hash(user_id: str, query: str) -> str:
    """The query hash of a person's row, keyed per account (#3165, D11).

    HMAC over the account id and the query, so the same query gives a
    different hash for each account and hashes do not correlate across
    accounts. Computed from the raw account id before any erasure; it is not
    re-keyed and stays unrecoverable without ``AUDIT_HMAC_KEY``.
    """
    from config.settings import get_settings
    from utils.hashing import hmac_sha256_hex

    return hmac_sha256_hex(
        "kagura-mae-q:v2:" + user_id + "\x00" + query, get_settings().audit_hmac_key
    )


def _validate_enums(
    *, operation: str, outcome: str, surface: str, principal_type: str, policy_decision: str | None
) -> None:
    from models.memory_access_event import (
        MAE_OPERATIONS,
        MAE_OUTCOMES,
        MAE_POLICY_DECISIONS,
        MAE_PRINCIPAL_TYPES,
        MAE_SURFACES,
    )

    if operation not in MAE_OPERATIONS:
        raise MemoryAccessVocabularyError(f"invalid memory-access operation: {operation!r}")
    if outcome not in MAE_OUTCOMES:
        raise MemoryAccessVocabularyError(f"invalid memory-access outcome: {outcome!r}")
    if surface not in MAE_SURFACES:
        raise MemoryAccessVocabularyError(f"invalid memory-access surface: {surface!r}")
    if principal_type not in MAE_PRINCIPAL_TYPES:
        raise MemoryAccessVocabularyError(
            f"invalid memory-access principal_type: {principal_type!r}"
        )
    if policy_decision is not None and policy_decision not in MAE_POLICY_DECISIONS:
        raise MemoryAccessVocabularyError(
            f"invalid memory-access policy_decision: {policy_decision!r}"
        )


async def record_memory_access_event(
    *,
    workspace_id: UUID | None = None,
    user_id: str,
    principal_type: str,
    operation: str,
    outcome: str,
    surface: str,
    agent_id: UUID | None = None,
    context_id: UUID | None = None,
    api_key_prefix: str | None = None,
    session_id: str | None = None,
    run_id: str | None = None,
    trace_id: str | None = None,
    span_id: str | None = None,
    policy_decision: str | None = None,
    memory_id: UUID | None = None,
    result_count: int | None = None,
    latency_ms: int | None = None,
    query_hash: str | None = None,
    event_metadata: dict[str, Any] | None = None,
    credential_id: str | None = None,
    client_id: str | None = None,
    auth_session_ref: str | None = None,
    context_private: bool | None = None,
    caller_scope_workspace_id: UUID | None = None,
    require_live_user: bool = False,
    more_contexts: Sequence[ContextRow] = (),
) -> None:
    """Write one audit row on an independent session; fail-open.

    Validation (enum) raises; a DB failure or the write deadline logs
    ``memory_access_event_write_failed`` at ERROR with ``error_type`` and
    returns.

    The row's workspace is ``workspace_id`` when given, else
    ``caller_scope_workspace_id``, else (with ``require_live_user``) the
    account's current workspace; with none of them no row is written.
    ``context_private``, when not given and ``context_id`` is set, is read
    from ``contexts.is_private`` by the INSERT itself.

    ``require_live_user`` (person rows, #3165): the account row is first
    locked ``FOR KEY SHARE`` (``lock_timeout`` 500 ms). No row means the
    account is gone or being erased, and nothing is written, so no row with a
    raw account id lands after the erasure's UPDATE.

    ``more_contexts``: further rows of the same event, one per other context
    (cross-context recall), in the same transaction and under the same
    deadline; each takes the first row's fields but its context, result count
    and metadata.
    """
    _validate_enums(
        operation=operation,
        outcome=outcome,
        surface=surface,
        principal_type=principal_type,
        policy_decision=policy_decision,
    )

    from db.base import get_db
    from models.memory_access_event import MemoryAccessEvent

    # Set once the rows are committed: a failure or the deadline after that
    # (session teardown) loses nothing.
    committed = False

    async def _write() -> None:
        nonlocal committed
        # aclosing() forces get_db()'s post-yield teardown (session.close) to run
        # synchronously HERE, inside the caller's try/except. A bare early
        # `return`/`break` out of `async for` defers async-generator finalization
        # to GC, so a teardown error would escape the fail-open guard and surface
        # as an unretrieved finalizer exception instead (Copilot review, #1278).
        async with aclosing(get_db()) as gen:
            async for db in gen:
                current_workspace_id: UUID | None = None
                if require_live_user:
                    from sqlalchemy import select, text

                    from models.auth import User

                    await db.execute(text("SET LOCAL lock_timeout = '500ms'"))
                    live = (
                        await db.execute(
                            select(User.current_workspace_id)
                            .where(User.user_id == user_id)
                            .with_for_update(read=True, key_share=True)
                        )
                    ).first()
                    if live is None:
                        logger.debug("mae_person_row_skipped", operation=operation)
                        return
                    current_workspace_id = live[0]
                row_workspace_id = workspace_id or caller_scope_workspace_id
                if row_workspace_id is None and current_workspace_id is not None:
                    # #3423: the current workspace counts only where the
                    # request reaches it.
                    from services.workspace_side import id_in_scope

                    if await id_in_scope(db, current_workspace_id):
                        row_workspace_id = current_workspace_id
                if row_workspace_id is None:
                    logger.debug("mae_person_deny_unscoped", operation=operation)
                    return

                def _private(row_context_id: UUID | None, given: bool | None) -> Any:
                    if given is not None or row_context_id is None:
                        return given
                    from sqlalchemy import select

                    from models.auth import Context

                    # Evaluated by the INSERT: no extra round trip.
                    return (
                        select(Context.is_private)
                        .where(Context.id == row_context_id)
                        .scalar_subquery()
                    )

                # The fields every row of this event shares.
                common: dict[str, Any] = {
                    "workspace_id": row_workspace_id,
                    "user_id": user_id,
                    "principal_type": principal_type,
                    "api_key_prefix": api_key_prefix,
                    "agent_id": agent_id,
                    "session_id": session_id,
                    "run_id": run_id,
                    "trace_id": trace_id,
                    "span_id": span_id,
                    "surface": surface,
                    "operation": operation,
                    "outcome": outcome,
                    "policy_decision": policy_decision,
                    "memory_id": memory_id,
                    "latency_ms": latency_ms,
                    "query_hash": query_hash,
                    "credential_id": credential_id,
                    "client_id": client_id,
                    "auth_session_ref": auth_session_ref,
                }
                rows = [
                    MemoryAccessEvent(
                        **common,
                        context_id=context_id,
                        context_private=_private(context_id, context_private),
                        result_count=result_count,
                        event_metadata=event_metadata,
                    )
                ]
                rows.extend(
                    MemoryAccessEvent(
                        **common,
                        context_id=more.context_id,
                        context_private=_private(more.context_id, None),
                        result_count=more.result_count,
                        event_metadata=more.event_metadata,
                    )
                    for more in more_contexts
                )
                for row in rows:
                    db.add(row)
                await db.commit()
                committed = True
                # #3166: the stdout mirror's lines, written by a task of their
                # own, off this deadline; never raises.
                audit_mirror.schedule_access_events(rows)
                break

    # The write runs as its own task so the caller waits for the deadline only:
    # asyncio.timeout() around an awaited _write() would also wait for the
    # cancelled write to unwind (rollback, session.close()), however long that
    # takes. Past the deadline the task is cancelled and left to unwind on its own.
    task = asyncio.create_task(_write())
    _write_tasks.add(task)
    task.add_done_callback(_write_task_done)
    try:
        try:
            done, _ = await asyncio.wait({task}, timeout=MAE_WRITE_DEADLINE_S)
        except BaseException:
            task.cancel()  # the caller was cancelled: so is its write
            raise
        if not done:
            task.cancel()
            raise TimeoutError
        task.result()
    except Exception as exc:  # fail-open — never break the caller's path
        if committed:
            # #3166: the rows are stored; only the teardown was late or failed.
            logger.warning(
                "memory_access_event_write_late_after_commit",
                operation=operation,
                error_type="deadline" if isinstance(exc, TimeoutError) else type(exc).__name__,
            )
            return
        global _dropped_rows
        _dropped_rows += 1
        logger.error(
            "memory_access_event_write_failed",
            operation=operation,
            outcome=outcome,
            surface=surface,
            principal_type=principal_type,
            # error_type only, never str(exc) (the credential-leak guard).
            error_type="deadline" if isinstance(exc, TimeoutError) else type(exc).__name__,
        )


async def emit_memory_access_event(
    *,
    operation: str,
    outcome: str,
    workspace_id: UUID | None,
    user_id: str | None,
    context_id: UUID | None = None,
    memory_id: UUID | None = None,
    result_count: int | None = None,
    latency_ms: int | None = None,
    query: str | None = None,
    query_hash: str | None = None,
    policy_decision: str | None = None,
    extra_metadata: dict[str, Any] | None = None,
    attribute_to_caller: bool = False,
    context_private: bool | None = None,
    more_contexts: Sequence[ContextRow] = (),
) -> None:
    """Chokepoint entry point for the agent population and, by level, people.

    Gathers agent identity from the per-request AgentScope (#1275), the
    verified principal from the per-request HistoryPrincipal (#3165) and
    correlation identifiers from the per-request CorrelationContext (#1277).
    A request with no verified agent identity returns before any I/O while
    :func:`people_level` is ``off`` — the backward-compat no-hot-path-write
    guarantee for legacy traffic. Fail-open end to end.

    ``query``: raw query text — hashed here (HMAC-SHA256, dedicated audit key)
    into ``query_hash``; the raw text is NEVER stored. Passing a pre-hashed
    ``query_hash`` instead is also honored on agent rows (``query`` wins if
    both are given). A person's row hashes per account
    (:func:`person_query_hash`) and ignores a pre-hashed value.

    ``attribute_to_caller`` (deny rows, D5, and the one success row with
    nothing to place it by, the REST list without ``context_id`` whose page is
    empty, lane ``memory_list_all``): the row's workspace is the caller's
    scope, never the target's — the agent key's workspace; for a person the bound workspace
    (key or MCP binding), else the account's current workspace; with none of
    them no row is written.

    ``context_private``: the context's privacy flag; when omitted and
    ``context_id`` is set, the INSERT reads it from ``contexts``.

    ``more_contexts``: one more row per other context of the same event
    (cross-context recall), written with this one.
    """
    from auth.agent_scope import get_agent_scope

    scope = get_agent_scope()
    if scope is None:
        await _emit_for_person(
            operation=operation,
            outcome=outcome,
            workspace_id=workspace_id,
            user_id=user_id,
            context_id=context_id,
            memory_id=memory_id,
            result_count=result_count,
            latency_ms=latency_ms,
            query=query,
            policy_decision=policy_decision,
            extra_metadata=extra_metadata,
            attribute_to_caller=attribute_to_caller,
            context_private=context_private,
            more_contexts=more_contexts,
        )
        return
    # P0 audited population: credential-bound agent identity. (The P0-4 verified
    # baggage-claim population is stamped by the caller passing agent_id +
    # policy_decision='unbound'; when only the scope is set we use it.)
    if attribute_to_caller:
        workspace_id = scope.workspace_id
    if workspace_id is None or not user_id:
        return

    from api.correlation import get_correlation
    from auth.history_principal import get_history_principal

    corr = get_correlation()
    surface = corr.surface if corr else "rest"
    principal = get_history_principal()

    # Hash the raw query with the dedicated audit key; never store it verbatim.
    if query:
        from config.settings import get_settings
        from utils.hashing import hmac_sha256_hex

        query_hash = hmac_sha256_hex(query, get_settings().audit_hmac_key)

    metadata = dict(extra_metadata) if extra_metadata else None

    # #1286 (P0-5): collapse per-request duplicate shadow rows (see the
    # ``_would_deny_emitted`` contract above). Vocabulary literal matches
    # MAE_POLICY_DECISIONS / AgentBindingService.DECISION_WOULD_DENY.
    if policy_decision == "would_deny":
        key = (
            operation,
            (metadata or {}).get("requested_context_id"),
            (metadata or {}).get("access"),
            (metadata or {}).get("filter_kind"),
        )
        seen = _would_deny_emitted.get()
        if key in seen:
            return
        _would_deny_emitted.set(seen | {key})

    # #3165 (D6): one deny row per refused request, capped per agent.
    write, metadata = _gate_deny(f"agent:{scope.agent_id}", outcome, metadata)
    if not write:
        return

    await _record_or_log_gap(
        workspace_id=workspace_id,
        user_id=user_id,
        # Agent workloads authenticate with member API keys (P0-2); the audited
        # population is API-key-authenticated by construction.
        principal_type="api_key",
        # #3163: the verified key's prefix (``AgentScope.key_prefix``).
        api_key_prefix=scope.key_prefix,
        # #3165: the verified key's public id.
        credential_id=principal.credential_id if principal.kind == "api_key" else None,
        operation=operation,
        outcome=outcome,
        surface=surface,
        agent_id=scope.agent_id,
        context_id=context_id,
        context_private=context_private,
        session_id=corr.session_id if corr else None,
        run_id=corr.run_id if corr else None,
        trace_id=corr.trace_id if corr else None,
        span_id=corr.span_id if corr else None,
        policy_decision=policy_decision,
        memory_id=memory_id,
        result_count=result_count,
        latency_ms=latency_ms,
        query_hash=query_hash,
        event_metadata=metadata,
        more_contexts=more_contexts,
    )


async def _emit_for_person(
    *,
    operation: str,
    outcome: str,
    workspace_id: UUID | None,
    user_id: str | None,
    context_id: UUID | None,
    memory_id: UUID | None,
    result_count: int | None,
    latency_ms: int | None,
    query: str | None,
    policy_decision: str | None,
    extra_metadata: dict[str, Any] | None,
    attribute_to_caller: bool,
    context_private: bool | None,
    more_contexts: Sequence[ContextRow] = (),
) -> None:
    """The person branch (#3165): session, OAuth and plain-key principals."""
    level = people_level()
    if level == "off":  # no I/O, no HMAC
        return
    if level == "denies" and outcome != "denied" and operation != "export":
        return

    from auth.history_principal import get_history_principal

    principal = get_history_principal()
    if principal.kind not in PERSON_PRINCIPAL_KINDS or not user_id:
        return
    # As on the agent branch: a row with no target workspace is dropped
    # rather than guessed. The account's current workspace is the fallback
    # for rows attributed to the caller only: deny rows (D5) and the REST
    # list without context_id whose page is empty (lane memory_list_all).
    if workspace_id is None and not attribute_to_caller:
        return
    # D6: one deny row per refused request, capped per account.
    write, metadata = _gate_deny(
        f"user:{user_id}", outcome, dict(extra_metadata) if extra_metadata else None
    )
    if not write:
        return

    from api.correlation import get_correlation

    corr = get_correlation()
    client_id: str | None = None
    if principal.client_id:
        from services.public_mcp_text import history_client_id

        client_id = history_client_id(principal.client_id)
    is_key = principal.kind == "api_key"

    await _record_or_log_gap(
        workspace_id=None if attribute_to_caller else workspace_id,
        caller_scope_workspace_id=principal.scope_workspace_id if attribute_to_caller else None,
        user_id=user_id,
        principal_type=principal.kind,
        credential_id=principal.credential_id if is_key else None,
        client_id=client_id,
        api_key_prefix=principal.key_prefix if is_key else None,
        auth_session_ref=principal.session_ref if principal.kind == "session" else None,
        agent_id=None,
        operation=operation,
        outcome=outcome,
        surface=corr.surface if corr else "rest",
        context_id=context_id,
        context_private=context_private,
        session_id=corr.session_id if corr else None,
        run_id=corr.run_id if corr else None,
        trace_id=corr.trace_id if corr else None,
        span_id=corr.span_id if corr else None,
        policy_decision=policy_decision,
        memory_id=memory_id,
        result_count=result_count,
        latency_ms=latency_ms,
        query_hash=person_query_hash(user_id, query) if query else None,
        event_metadata=metadata,
        require_live_user=True,
        more_contexts=more_contexts,
    )


async def emit_read_success(
    operation: str,
    *,
    workspace_id: UUID | None,
    user_id: str | None,
    context_id: UUID | None,
    result_count: int | None,
    latency_ms: int | None = None,
    lane: str | None = None,
    extra: dict[str, Any] | None = None,
    memory_id: UUID | None = None,
    context_private: bool | None = None,
    outcome: str = "success",
    attribute_to_caller: bool = False,
    more_contexts: Sequence[ContextRow] = (),
) -> None:
    """The success row of a read lane (#3165, §4.3); never raises.

    Written for people at ``all`` and, for agent-bound traffic, only when
    :func:`agent_read_lanes_on` (D10). List-shaped reads return summaries, so
    the row carries counts and ``lane`` (which handler wrote it), never id
    lists. ``attribute_to_caller``: a read with nothing to place it by (the
    REST list across every context with an empty page) lands in the caller's
    scope, as a deny row does (D5). ``more_contexts``: further rows of the same
    read in the same workspace, one per other context, written with this one
    (the REST list across contexts).
    """
    from auth.agent_scope import get_agent_scope

    if get_agent_scope() is not None and not agent_read_lanes_on():
        return
    metadata: dict[str, Any] = {"lane": lane} if lane else {}
    if extra:
        metadata.update(extra)
    try:
        await emit_memory_access_event(
            operation=operation,
            outcome=outcome,
            workspace_id=workspace_id,
            user_id=user_id,
            context_id=context_id,
            memory_id=memory_id,
            result_count=result_count,
            latency_ms=latency_ms,
            extra_metadata=metadata or None,
            attribute_to_caller=attribute_to_caller,
            context_private=context_private,
            more_contexts=more_contexts,
        )
    except Exception as exc:  # fail-open: a lane row never changes the answer
        logger.error(
            "memory_access_event_write_failed",
            operation=operation,
            outcome=outcome,
            error_type=type(exc).__name__,
        )


async def emit_request_deny(
    operation: str,
    user_id: str | None,
    *,
    access: str,
    memory_id: UUID | str | None = None,
    context_id: UUID | str | None = None,
) -> None:
    """The deny row of a refused request, for agents and people (#3165, D6).

    Written at the operation's raise or silent-return site. It holds only
    what the caller named: ``requested_memory_id`` when a memory was named
    (never the memory's context, which would come from the database),
    otherwise ``requested_context_id``; plus ``access``. No reason is stored,
    so a missing target and a refused one give the same row, attributed to
    the caller's scope (D5). The first deny of a request claims it, so a
    second call in the same request writes nothing. Never raises.
    """
    metadata: dict[str, Any] = {"access": access}
    if memory_id is not None:
        metadata["requested_memory_id"] = str(memory_id)
    elif context_id is not None:
        metadata["requested_context_id"] = str(context_id)
    try:
        await emit_memory_access_event(
            operation=operation,
            outcome="denied",
            workspace_id=None,
            user_id=user_id,
            policy_decision="rbac_denied",
            extra_metadata=metadata,
            attribute_to_caller=True,
        )
    except Exception as exc:  # fail-open: a deny row never changes the answer
        logger.error(
            "memory_access_event_write_failed",
            operation=operation,
            outcome="denied",
            error_type=type(exc).__name__,
        )


async def _record_or_log_gap(**kwargs: Any) -> None:
    """:func:`record_memory_access_event`, a vocabulary gap logged, not raised."""
    try:
        await record_memory_access_event(**kwargs)
    except MemoryAccessVocabularyError as exc:
        # #2007: a value missing from the vocabulary must not change the
        # caller's response (an enforce deny stays the uniform 404, a shadow
        # request proceeds). The row is lost, so this is loud; the static
        # scan in test_read_tool_binding_deny is the CI signal.
        logger.error(
            "mae_vocabulary_gap",
            operation=kwargs.get("operation"),
            outcome=kwargs.get("outcome"),
            policy_decision=kwargs.get("policy_decision"),
            error=str(exc),
        )
