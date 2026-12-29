"""Rows of sign-in attempts in ``audit_logs`` (#3164).

Every interactive sign-in writes one row: a success, a failure, or the
attempt that spends a sign-in budget (a lockout). The actions are in
``services.audit_log_catalog`` under the category ``sign_in``, so the admin
read (``GET /admin/audit-logs?category=sign_in``) answers them, and an
account owner reads their own through ``GET /me/sign-ins``.

What a row holds: the account (``user_id``), the method, the outcome and its
reason, the time, the client's IP address and user agent. Never a password, a
code, a token, an e-mail address or a name. A failed attempt for an
identifier that names no account is stored under ``ANONYMOUS_ACTOR`` with a
keyed hash of the identifier in ``new_value_hash`` (as ``signup_blocked``
rows hash the address), never the identifier itself.

Failures are coalesced: one row per account (or keyed identifier) per method
and reason per ``WINDOW_SECONDS`` window, carrying a ``count`` and
``last_at``. The attempt that claims the window's row (``SET NX`` in Redis)
inserts it; the next ones raise its count, up to ``EXACT_COUNT_UP_TO`` on
every failure and then at each power of two, so a flood costs a few updates
of one row, not a row per attempt. Attempts that arrive while the row is
being inserted are counted by its writer, which re-reads the counter once the
row id is stored; an insert that fails gives the claim back, so the next
attempt inserts the row with the window's whole count. The window is that of
the attempt's request, not of its queued write. The number of anonymous rows
per action and window is capped (``ANONYMOUS_ROWS_PER_WINDOW``): past the cap,
new identifiers share one row without a hash. The cap is read before any key
of the identifier is made, so distinct identifiers past it add no Redis keys;
the attempts of an identifier that met the cap while they raced its first one
are moved to the shared row with it (``_forward``), none lost.

Writes are off the request path: a writer builds the row's values (the client
address, the user agent, the keyed hash) and schedules the write as a task of
this process, at most ``WRITE_CONCURRENCY`` at a time and ``MAX_PENDING_WRITES``
waiting (past that a write is dropped and counted in a log line). So the
request never waits on Redis or the database for its row, never holds its own
database connection while the row takes a second one, and a refused sign-in
does no database or Redis work for its row whether or not its account
exists. A row of an account is inserted only while the account's user row
exists, held to the commit (``_insert_in``): a write queued before an erasure
and run after it is not written. Every write logs and swallows its own
errors, as the account-security rows of the sign-in routes do
(``_record_enrolment_required``); ``stop_writes``
waits for the pending ones at shutdown. The Redis counters that drive the
coalescing hold an account id or a keyed hash and live two windows.

OAuth token issuance (``token_issued_row``) is written by the grant in the
transaction that stores the token, so a row exists exactly for an issued
token. Rejected API keys and Bearer tokens (``record_rejected_credential``)
are written only with ``AUDIT_REJECTED_CREDENTIALS=true``: callers without an
account drive their volume.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal, Protocol, get_args

from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from config.settings import get_settings
from db import redis as redis_ops
from db.base import get_db
from models.auth import AuditLog, User
from services.audit_log_catalog import (
    CREDENTIAL_REJECTED_ACTION,
    OAUTH_TOKEN_ISSUED_ACTION,
    SIGN_IN_FAILED_ACTION,
    SIGN_IN_LOCKED_ACTION,
    SIGN_IN_SUCCEEDED_ACTION,
)
from utils.hashing import hmac_sha256_hex
from utils.logger import get_logger

logger = get_logger(__name__)

# The actor of a row whose attempt named no account.
ANONYMOUS_ACTOR = "anonymous"
# ``user_email`` of every sign-in row: never an address (the account-security
# rows of the sign-in routes use the same value).
SELF_SERVICE_EMAIL = "self-service"

WINDOW_SECONDS = 900
EXACT_COUNT_UP_TO = 16
ANONYMOUS_ROWS_PER_WINDOW = 1000
# A user agent is the client's raw header: kept to this many characters.
USER_AGENT_MAX_CHARS = 512
_IP_MAX_CHARS = 45  # the column's length
_KEY_PREFIX = "sign_in_audit"
# The keyed hash's domain, so it never equals another row's hash of the same text.
_IDENTIFIER_DOMAIN = "sign-in-identifier:"
_CREDENTIAL_DOMAIN = "rejected-credential:"
_OVERFLOW = "overflow"
# The value of a row key while its claimant inserts the row, and how long the
# claim holds if that writer dies before it stores the row id or gives it back.
_PENDING = "pending"
_CLAIM_SECONDS = 60
# Writes run as tasks of this process: this many at a time, this many waiting.
WRITE_CONCURRENCY = 4
MAX_PENDING_WRITES = 1000
_DROP_LOG_SECONDS = 60.0

SignInMethod = Literal[
    "password",
    "password_totp",
    "password_recovery_code",
    "password_passkey",
    "passkey",
    "google",
    "github",
    "device_flow",
    "email_signup",
    # The emailed confirmation of a Google / GitHub link opens a session (#2786).
    "provider_link_confirm",
]
SIGN_IN_METHODS: tuple[str, ...] = get_args(SignInMethod)

FailureReason = Literal[
    # A wrong password, or an identifier that names no account with a password.
    "invalid_credentials",
    # A wrong, used or expired TOTP or recovery code.
    "invalid_code",
    # A passkey assertion that was not accepted.
    "invalid_passkey",
    # The password changed between the check and the session (#1809).
    "password_changed",
    # Google / GitHub: the person cancelled at the provider, or the provider refused.
    "cancelled",
    # Google / GitHub: the ``error`` token the login page shows.
    "oauth_failed",
    "oauth_expired",
    "oauth_other_browser",
    "provider_unlinked",
    "email_in_use",
    "registration_disabled",
    "terms_required",
    # Device flow: the person denied the device, or the code was unknown or used.
    "denied",
    "invalid_user_code",
    # Email sign-up: the link is not live, the controls refuse it, or the
    # password or terms were refused. An address that has an account is
    # ``email_in_use`` (above).
    "invalid_link",
    "signup_refused",
    "invalid_request",
    # ``PASSWORD_LOGIN_ENABLED=false`` refused the password step (#3162); an
    # anonymous row keyed by the typed identifier, as nothing is looked up.
    "password_login_disabled",
    # The account may not use the host the request came in on (#3388): the
    # credential of the path was accepted, the access decision refused.
    "profile_not_allowed",
    "other",
]
FAILURE_REASONS: tuple[str, ...] = get_args(FailureReason)

GrantType = Literal["authorization_code", "refresh_token", "device_code"]
_GRANT_TYPES: dict[str, GrantType] = {
    "authorization_code": "authorization_code",
    "refresh_token": "refresh_token",
    "urn:ietf:params:oauth:grant-type:device_code": "device_code",
}

CredentialKind = Literal["api_key", "oauth_bearer"]
CredentialSurface = Literal["rest", "mcp"]

# The actions an account owner reads through ``GET /me/sign-ins``. Token
# issuance is left out (a client refreshes its token every hour), and so are
# rejected credentials (stored without an account).
OWNER_ACTIONS: tuple[str, ...] = (
    SIGN_IN_SUCCEEDED_ACTION,
    SIGN_IN_FAILED_ACTION,
    SIGN_IN_LOCKED_ACTION,
)


class _Request(Protocol):
    """What a row reads from the request: the client and its headers."""

    client: Any
    headers: Any


# --- seams (tests replace them: tests/conftest.py ``_sign_in_records_sink``) -------------


async def _insert(row: AuditLog) -> int | None:
    """Insert one row in its own session; its id, None when its account is gone."""
    async with asynccontextmanager(get_db)() as db:
        return await _insert_in(db, row)


async def _insert_in(db: AsyncSession, row: AuditLog) -> int | None:
    """Insert ``row`` in ``db``, an account's row only while the account exists.

    ``audit_logs.user_id`` has no foreign key: a write queued before the
    account's erasure, run after it, would bring the raw account id, IP
    address and user agent back. The account's user row is held ``FOR KEY
    SHARE`` to the commit, as ``memory_access_event_writer`` does: an erasure
    (which holds that row ``FOR UPDATE`` through its audit sweep and deletes
    it in the same transaction) is waited for and then finds the row, or has
    committed and the row is not written.
    """
    if row.user_id != ANONYMOUS_ACTOR:
        await db.execute(text("SET LOCAL lock_timeout = '5s'"))
        live = await db.scalar(
            select(User.id)
            .where(User.user_id == row.user_id)
            .with_for_update(read=True, key_share=True)
        )
        if live is None:
            # No account id in the line: it is what the erasure removed.
            logger.info("sign_in_record_skipped_account_gone", action=row.action)
            return None
    db.add(row)
    await db.flush()
    return row.id


async def _raise_count(row_id: int, metadata: dict[str, Any], count: int) -> None:
    """Set a coalesced row's metadata, only while its stored count is lower."""
    async with asynccontextmanager(get_db)() as db:
        await _update_count(db, row_id, metadata, count)


async def _update_count(
    db: AsyncSession, row_id: int, metadata: dict[str, Any], count: int
) -> None:
    stored = AuditLog.user_metadata["count"].as_integer()
    await db.execute(
        update(AuditLog)
        .where(AuditLog.id == row_id, (stored < count) | stored.is_(None))
        .values(user_metadata=metadata)
    )


async def _incr(key: str) -> int:
    return await redis_ops.increment_counter(key, ttl=2 * WINDOW_SECONDS)


async def _incr_by(key: str, amount: int) -> int:
    return await redis_ops.incrby_counter(key, amount, ttl=2 * WINDOW_SECONDS)


async def _take(key: str) -> int:
    """Take a counter's value and remove it (``GETDEL``): each unit is taken once."""
    value = await redis_ops.get_redis_client().getdel(key)
    return int(value) if value else 0


async def _get(key: str) -> str | None:
    return await redis_ops.get_cache(key)


async def _set(key: str, value: str) -> None:
    await redis_ops.set_cache(key, value, ttl=2 * WINDOW_SECONDS)


async def _claim(key: str) -> bool:
    """Claim a window's row key for its insert; False when another holds it."""
    return await redis_ops.set_if_absent(key, _PENDING, ttl=_CLAIM_SECONDS)


async def _release(key: str) -> None:
    await redis_ops.delete_cache(key)


# --- scheduling --------------------------------------------------------------------------

_pending: set[asyncio.Task[None]] = set()
_gate: tuple[asyncio.AbstractEventLoop, asyncio.Semaphore] | None = None


@dataclass
class _Drops:
    """Writes dropped past ``MAX_PENDING_WRITES``, and when a line last said so."""

    count: int = 0
    logged_at: float = 0.0


_drops = _Drops()


def _semaphore() -> asyncio.Semaphore:
    """The write gate of the running event loop (a test may run several loops)."""
    global _gate
    loop = asyncio.get_running_loop()
    if _gate is None or _gate[0] is not loop:
        _gate = (loop, asyncio.Semaphore(WRITE_CONCURRENCY))
    return _gate[1]


async def _run_later(job: Callable[[], Awaitable[None]]) -> None:
    """Start ``job`` as a task of this process and return at once.

    ``job`` logs and swallows its own errors (``_guarded``). Past
    ``MAX_PENDING_WRITES`` waiting jobs it is dropped and counted.
    """
    if len(_pending) >= MAX_PENDING_WRITES:
        _drops.count += 1
        now = time.monotonic()
        if now - _drops.logged_at >= _DROP_LOG_SECONDS:
            logger.warning("sign_in_records_dropped", dropped=_drops.count, pending=len(_pending))
            _drops.logged_at = now
        return
    gate = _semaphore()

    async def run() -> None:
        async with gate:
            await job()

    task = asyncio.get_running_loop().create_task(run())
    _pending.add(task)
    task.add_done_callback(_pending.discard)


# The seam the writers call (tests/conftest.py runs the job inline).
_schedule: Callable[[Callable[[], Awaitable[None]]], Awaitable[None]] = _run_later


async def stop_writes(timeout: float = 5.0) -> None:
    """Wait up to ``timeout`` seconds for this process's pending writes; cancel the rest."""
    tasks = [task for task in _pending if not task.done()]
    if not tasks:
        return
    _, late = await asyncio.wait(tasks, timeout=timeout)
    if not late:
        return
    for task in late:
        task.cancel()
    # Let the cancellations land (a claim being given back), briefly.
    await asyncio.wait(late, timeout=1.0)
    logger.warning("sign_in_records_cancelled_on_shutdown", cancelled=len(late))


# --- values ------------------------------------------------------------------------------


def _now() -> float:
    return time.time()


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(int(epoch), UTC).isoformat().replace("+00:00", "Z")


@dataclass(frozen=True)
class _Origin:
    """What a row keeps of the request, read before the write is scheduled."""

    ip_address: str | None
    user_agent: str | None


def _origin(request: _Request | None) -> _Origin:
    return _Origin(_client_ip(request), _user_agent(request))


def _client_ip(request: _Request | None) -> str | None:
    client = getattr(request, "client", None)
    host = getattr(client, "host", None)
    return host[:_IP_MAX_CHARS] if isinstance(host, str) and host else None


def _user_agent(request: _Request | None) -> str | None:
    headers = getattr(request, "headers", None)
    value = headers.get("user-agent") if headers is not None else None
    return value[:USER_AGENT_MAX_CHARS] if isinstance(value, str) and value else None


def normalize_identifier(identifier: str) -> str:
    """The form of a typed identifier that is hashed: trimmed, lower case.

    The same rule as the password sign-in's failure counter, so ``Admin`` and
    ``admin `` are one identifier.
    """
    return identifier.strip().lower()


def identifier_hash(identifier: str) -> str:
    """The keyed hash of a typed identifier stored on an anonymous row."""
    return hmac_sha256_hex(
        _IDENTIFIER_DOMAIN + normalize_identifier(identifier), get_settings().audit_hmac_key
    )


def credential_hash(credential: str) -> str:
    """The keyed hash of a rejected credential (never the credential or its prefix)."""
    return hmac_sha256_hex(_CREDENTIAL_DOMAIN + credential, get_settings().audit_hmac_key)


def grant_type_of(raw: str | None) -> GrantType | None:
    """The grant type of a token request, in the row's vocabulary."""
    return _GRANT_TYPES.get(raw or "")


def _row(
    origin: _Origin,
    *,
    action: str,
    user_id: str | None,
    method: str,
    metadata: dict[str, Any],
    value_hash: str | None = None,
) -> AuditLog:
    return AuditLog(
        user_id=user_id or ANONYMOUS_ACTOR,
        user_email=SELF_SERVICE_EMAIL,
        action=action,
        resource=f"sign_in:{method}",
        new_value_hash=value_hash,
        user_metadata={"method": method, **metadata},
        ip_address=origin.ip_address,
        user_agent=origin.user_agent,
    )


async def _guarded(event: str, write: Callable[[], Awaitable[None]], **log: Any) -> None:
    """Run a write; log and swallow any failure (the sign-in stands)."""
    try:
        await write()
    except Exception as exc:
        logger.error(event, error_type=type(exc).__name__, **log)


async def _submit(event: str, write: Callable[[], Awaitable[None]], **log: Any) -> None:
    """Schedule a guarded write off the request path. Never raises."""

    async def job() -> None:
        await _guarded(event, write, **log)

    try:
        await _schedule(job)
    except Exception as exc:
        logger.error(event, error_type=type(exc).__name__, **log)


# --- writers -----------------------------------------------------------------------------


async def record_success(
    request: _Request | None,
    *,
    user_id: str,
    method: SignInMethod,
    held: bool = False,
    added_to_session: bool = False,
    client_id: str | None = None,
    provider: str | None = None,
) -> None:
    """One ``sign_in_succeeded`` row.

    Args:
        request: The sign-in request (IP address and user agent).
        user_id: The account signed in.
        method: How.
        held: The session opened held at the MFA set-up page (#3162).
        added_to_session: Google / GitHub "add another account": the account
            joined the browser's existing session.
        client_id: Device flow: the OAuth client the device runs.
        provider: Provider-link confirmation: ``google`` or ``github``.
    """
    metadata: dict[str, Any] = {}
    if held:
        metadata["held"] = True
    if added_to_session:
        metadata["added_to_session"] = True
    if client_id:
        metadata["client_id"] = client_id
    if provider:
        metadata["provider"] = provider
    row = _row(
        _origin(request),
        action=SIGN_IN_SUCCEEDED_ACTION,
        user_id=user_id,
        method=method,
        metadata=metadata,
    )

    async def write() -> None:
        await _insert(row)

    await _submit("sign_in_record_failed", write, method=method, outcome="succeeded")


async def record_failure(
    request: _Request | None,
    *,
    method: SignInMethod,
    reason: FailureReason,
    user_id: str | None = None,
    identifier: str | None = None,
) -> None:
    """Count one failed attempt in its window's ``sign_in_failed`` row.

    Args:
        request: The attempt's request.
        method: How the attempt signed in.
        reason: Why it failed.
        user_id: The account it named, when one was found.
        identifier: What was typed when no account was found; stored only as
            a keyed hash. Neither: one anonymous row per method and reason.
    """
    attempt = _Attempt(
        _origin(request), _now(), action=SIGN_IN_FAILED_ACTION, method=method, reason=reason
    )
    value_hash = identifier_hash(identifier) if identifier and not user_id else None

    async def write() -> None:
        await _coalesce(attempt, user_id=user_id, value_hash=value_hash)

    await _submit("sign_in_record_failed", write, method=method, outcome="failed")


async def record_lockout(
    request: _Request | None,
    *,
    method: SignInMethod,
    user_id: str | None = None,
    identifier: str | None = None,
) -> None:
    """One ``sign_in_locked`` row: this failed attempt spent the sign-in budget.

    The callers write it once per lockout (the attempt whose count reaches the
    limit). An anonymous lockout past the window's anonymous cap is not written.
    """

    origin = _origin(request)
    window = _window(_now())
    value_hash = identifier_hash(identifier) if identifier and not user_id else None

    async def write() -> None:
        if not user_id and not await _anonymous_row_allowed(SIGN_IN_LOCKED_ACTION, window):
            return
        await _insert(
            _row(
                origin,
                action=SIGN_IN_LOCKED_ACTION,
                user_id=user_id,
                method=method,
                metadata={},
                value_hash=value_hash,
            )
        )

    await _submit("sign_in_record_failed", write, method=method, outcome="locked")


async def record_rejected_credential(
    request: _Request | None,
    *,
    kind: CredentialKind,
    credential: str,
    surface: CredentialSurface,
) -> None:
    """Count one rejected API key or Bearer token, when the operator turned it on.

    Off by default (``AUDIT_REJECTED_CREDENTIALS``). Coalesced like a failed
    sign-in, per keyed hash of the credential: the row holds that hash, never
    the credential or any part of it.
    """
    if not get_settings().audit_rejected_credentials:
        return
    attempt = _Attempt(
        _origin(request),
        _now(),
        action=CREDENTIAL_REJECTED_ACTION,
        method=kind,
        reason=surface,
        resource=f"credential:{kind}",
        reason_key="surface",
    )
    value_hash = credential_hash(credential)

    async def write() -> None:
        await _coalesce(attempt, user_id=None, value_hash=value_hash)

    await _submit("credential_rejection_record_failed", write, kind=kind, surface=surface)


def token_issued_row(
    *,
    user_id: str,
    client_id: str,
    grant_type: str | None,
    request: _Request | None,
) -> AuditLog:
    """The ``oauth_token_issued`` row a grant adds beside the token it stores."""
    return AuditLog(
        user_id=user_id,
        user_email=SELF_SERVICE_EMAIL,
        action=OAUTH_TOKEN_ISSUED_ACTION,
        resource=f"oauth_client:{client_id}"[:255],
        user_metadata={"client_id": client_id, "grant_type": grant_type_of(grant_type)},
        ip_address=_client_ip(request),
        user_agent=_user_agent(request),
    )


# --- coalescing --------------------------------------------------------------------------


@dataclass(frozen=True)
class _Attempt:
    """One failed attempt as its writer saw it, at the time of the request.

    ``at`` picks the attempt's window and is its ``last_at``: taken when the
    request failed, not when the queued write runs, so an attempt just before
    a window's end counts in that window however long the write waited.
    """

    origin: _Origin
    at: float
    action: str
    method: str
    reason: str
    resource: str | None = None
    reason_key: str = "reason"


def _window(epoch: float) -> int:
    return int(epoch) // WINDOW_SECONDS


def _cap_key(action: str, window: int) -> str:
    return f"{_KEY_PREFIX}:anonymous_rows:{action}:{window}"


async def _anonymous_row_allowed(action: str, window: int) -> bool:
    """Take one of ``window``'s anonymous rows of ``action``; False past the cap.

    One cap per action: rejected credentials (when recorded) cannot use up
    the rows of failed sign-ins.
    """
    return await _incr(_cap_key(action, window)) <= ANONYMOUS_ROWS_PER_WINDOW


async def _anonymous_cap_reached(action: str, window: int) -> bool:
    """Whether ``window``'s anonymous rows of ``action`` are all taken (a read)."""
    taken = await _get(_cap_key(action, window))
    return taken is not None and taken.isdigit() and int(taken) >= ANONYMOUS_ROWS_PER_WINDOW


def _counted(count: int, added: int = 1) -> bool:
    """Whether a count raised from ``count - added`` to ``count`` is written.

    Every count up to ``EXACT_COUNT_UP_TO``, then each power of two: written
    when one of them is in ``(count - added, count]``.
    """
    before = count - added
    return before < EXACT_COUNT_UP_TO or 1 << (count.bit_length() - 1) > before


async def _coalesce(attempt: _Attempt, *, user_id: str | None, value_hash: str | None) -> None:
    window = _window(attempt.at)
    if user_id:
        subject = f"user:{user_id}"
    elif value_hash:
        subject = f"h:{value_hash}"
    else:
        subject = ANONYMOUS_ACTOR
    key = f"{_KEY_PREFIX}:{attempt.action}:{subject}:{attempt.method}:{attempt.reason}:{window}"
    row_key = f"{key}:row"
    if value_hash:
        # Admission before any per-identifier key: past the cap, an identifier
        # without a row in this window counts in the shared row and leaves no
        # key of its own in Redis.
        admitted = await _get(row_key)
        if admitted == _OVERFLOW or (
            admitted is None and await _anonymous_cap_reached(attempt.action, window)
        ):
            await _overflow(attempt, 1)
            return
    count = await _incr(key)
    # The first attempt has nothing to read: no one claimed the row before it.
    stored = None if count == 1 else await _get(row_key)
    if stored is None:
        if await _claim(row_key):
            await _start_row(attempt, key, row_key, count, user_id, value_hash, window)
            return
        # Claimed since (or, after an overflow took the counter, before).
        stored = await _get(row_key)
    if stored == _OVERFLOW:
        await _forward(attempt, key)
        return
    if stored is not None:
        await _raise_stored(stored, attempt, window, count)
    # Still being inserted: its claimant counts this attempt when it re-reads
    # the counter.


async def _start_row(
    attempt: _Attempt,
    key: str,
    row_key: str,
    count: int,
    user_id: str | None,
    value_hash: str | None,
    window: int,
) -> None:
    """The claimant's part: insert the window's row, or send it to the shared one."""
    if value_hash and not await _anonymous_row_allowed(attempt.action, window):
        # Past the cap: this identifier counts in the window's shared row.
        await _set(row_key, _OVERFLOW)
        await _forward(attempt, key)
        return
    row = _row(
        attempt.origin,
        action=attempt.action,
        user_id=user_id,
        method=attempt.method,
        metadata=_count_metadata(attempt, window, count),
        value_hash=value_hash,
    )
    if attempt.resource:
        row.resource = attempt.resource
    await _insert_claimed(row, key, row_key, count, window)


async def _forward(attempt: _Attempt, key: str) -> None:
    """Move an overflowed identifier's counted attempts to the shared row.

    Every attempt raises the identifier's counter before it reads the row key.
    The claimant takes the counter (``GETDEL``) after it marked the key
    overflow, so it moves every attempt that read the claim; an attempt that
    read the mark takes what is left itself. Each unit is taken once: none is
    lost, none counted twice.
    """
    taken = await _take(key)
    if taken:
        await _overflow(attempt, taken)


def _count_metadata(
    attempt: _Attempt,
    window: int,
    count: int,
    *,
    last_at: float | None = None,
    **extra: Any,
) -> dict[str, Any]:
    return {
        attempt.reason_key: attempt.reason,
        "count": count,
        "window_start": _iso(window * WINDOW_SECONDS),
        "last_at": _iso(attempt.at if last_at is None else last_at),
        **extra,
    }


async def _raise_stored(
    stored: str,
    attempt: _Attempt,
    window: int,
    count: int,
    added: int = 1,
    **extra: Any,
) -> None:
    """Raise the stored row to ``count``; nothing while its claimant still inserts it."""
    if stored.isdigit() and _counted(count, added):
        # The row's method is in its metadata too: the update keeps it.
        metadata = _count_metadata(attempt, window, count, **extra)
        await _raise_count(int(stored), {"method": attempt.method, **metadata}, count)


async def _insert_claimed(row: AuditLog, key: str, row_key: str, count: int, window: int) -> None:
    """Insert the claimed row, store its id, then take in the attempts that raced it.

    An attempt counted while the row was inserted found the claim (or no row
    key) and wrote nothing: re-reading the counter after the id is stored
    covers every attempt whose increment came before that. A failed insert
    gives the claim back, so the window's next attempt inserts the row with
    the whole count. A row whose account is gone (``_insert_in``) gives it
    back too.
    """
    try:
        row_id = await _insert(row)
    except BaseException:
        await _release(row_key)
        raise
    if row_id is None:
        await _release(row_key)
        return
    await _set(row_key, str(row_id))
    latest = await _get(key)
    if latest is not None and latest.isdigit() and int(latest) > count:
        # The raced attempts' own times are not kept: they came after this
        # row's attempt and before now, inside the window.
        last_at = min(_now(), (window + 1) * WINDOW_SECONDS - 1)
        metadata = {
            **(row.user_metadata or {}),
            "count": int(latest),
            "last_at": _iso(last_at),
        }
        await _raise_count(row_id, metadata, int(latest))


async def _overflow(attempt: _Attempt, added: int) -> None:
    """Count ``added`` anonymous attempts in the window's shared row (no hash)."""
    window = _window(attempt.at)
    key = f"{_KEY_PREFIX}:{attempt.action}:{_OVERFLOW}:{attempt.method}:{attempt.reason}:{window}"
    count = await _incr_by(key, added)
    row_key = f"{key}:row"
    stored = None if count == added else await _get(row_key)
    if stored is not None:
        await _raise_stored(stored, attempt, window, count, added, overflow=True)
        return
    if not await _claim(row_key):
        return
    row = _row(
        attempt.origin,
        action=attempt.action,
        user_id=None,
        method=attempt.method,
        metadata=_count_metadata(attempt, window, count, overflow=True),
    )
    if attempt.resource:
        row.resource = attempt.resource
    await _insert_claimed(row, key, row_key, count, window)
