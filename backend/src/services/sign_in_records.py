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
``last_at``. The first failure inserts the row; the next ones raise its
count, up to ``EXACT_COUNT_UP_TO`` on every failure and then at each power of
two, so a flood costs a few updates of one row, not a row per attempt. The
number of anonymous rows per action and window is capped (``ANONYMOUS_ROWS_PER_WINDOW``):
past the cap, new identifiers share one row without a hash.

Writes never fail or slow a sign-in beyond one round trip: every helper here
logs and swallows its own errors, as the account-security rows of the sign-in
routes do (``_record_enrolment_required``). The Redis counters that drive the
coalescing hold an account id or a keyed hash and live two windows.

OAuth token issuance (``token_issued_row``) is written by the grant in the
transaction that stores the token, so a row exists exactly for an issued
token. Rejected API keys and Bearer tokens (``record_rejected_credential``)
are written only with ``AUDIT_REJECTED_CREDENTIALS=true``: callers without an
account drive their volume.
"""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any, Literal, Protocol, get_args

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from config.settings import get_settings
from db import redis as redis_ops
from db.base import get_db
from models.auth import AuditLog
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
    # Email sign-up: the link is not live, the controls refuse it, the address
    # has an account, or the password or terms were refused.
    "invalid_link",
    "signup_refused",
    "invalid_request",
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
    """Insert one row in its own session; its id."""
    async with asynccontextmanager(get_db)() as db:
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


async def _get(key: str) -> str | None:
    return await redis_ops.get_cache(key)


async def _set(key: str, value: str) -> None:
    await redis_ops.set_cache(key, value, ttl=2 * WINDOW_SECONDS)


# --- values ------------------------------------------------------------------------------


def _now() -> float:
    return time.time()


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(int(epoch), UTC).isoformat().replace("+00:00", "Z")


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
    request: _Request | None,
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
        ip_address=_client_ip(request),
        user_agent=_user_agent(request),
    )


async def _guarded(event: str, write: Callable[[], Awaitable[None]], **log: Any) -> None:
    """Run a write; log and swallow any failure (the sign-in stands)."""
    try:
        await write()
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
    """
    metadata: dict[str, Any] = {}
    if held:
        metadata["held"] = True
    if added_to_session:
        metadata["added_to_session"] = True
    if client_id:
        metadata["client_id"] = client_id
    row = _row(
        request, action=SIGN_IN_SUCCEEDED_ACTION, user_id=user_id, method=method, metadata=metadata
    )

    async def write() -> None:
        await _insert(row)

    await _guarded("sign_in_record_failed", write, method=method, outcome="succeeded")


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

    async def write() -> None:
        await _coalesce(
            request,
            action=SIGN_IN_FAILED_ACTION,
            method=method,
            reason=reason,
            user_id=user_id,
            value_hash=identifier_hash(identifier) if identifier and not user_id else None,
        )

    await _guarded("sign_in_record_failed", write, method=method, outcome="failed")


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

    async def write() -> None:
        value_hash = identifier_hash(identifier) if identifier and not user_id else None
        if not user_id and not await _anonymous_row_allowed(SIGN_IN_LOCKED_ACTION):
            return
        await _insert(
            _row(
                request,
                action=SIGN_IN_LOCKED_ACTION,
                user_id=user_id,
                method=method,
                metadata={},
                value_hash=value_hash,
            )
        )

    await _guarded("sign_in_record_failed", write, method=method, outcome="locked")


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

    async def write() -> None:
        await _coalesce(
            request,
            action=CREDENTIAL_REJECTED_ACTION,
            method=kind,
            reason=surface,
            user_id=None,
            value_hash=credential_hash(credential),
            resource=f"credential:{kind}",
            reason_key="surface",
        )

    await _guarded("credential_rejection_record_failed", write, kind=kind, surface=surface)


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


async def _anonymous_row_allowed(action: str) -> bool:
    """Take one of this window's anonymous rows of ``action``; False past the cap.

    One cap per action: rejected credentials (when recorded) cannot use up
    the rows of failed sign-ins.
    """
    window = int(_now()) // WINDOW_SECONDS
    key = f"{_KEY_PREFIX}:anonymous_rows:{action}:{window}"
    return await _incr(key) <= ANONYMOUS_ROWS_PER_WINDOW


def _counted(count: int) -> bool:
    """Whether this count is written to the row (see the module docstring)."""
    return count <= EXACT_COUNT_UP_TO or count & (count - 1) == 0


async def _coalesce(
    request: _Request | None,
    *,
    action: str,
    method: str,
    reason: str,
    user_id: str | None,
    value_hash: str | None,
    resource: str | None = None,
    reason_key: str = "reason",
) -> None:
    now = _now()
    window = int(now) // WINDOW_SECONDS
    if user_id:
        subject = f"user:{user_id}"
    elif value_hash:
        subject = f"h:{value_hash}"
    else:
        subject = ANONYMOUS_ACTOR
    key = f"{_KEY_PREFIX}:{action}:{subject}:{method}:{reason}:{window}"
    count = await _incr(key)
    metadata: dict[str, Any] = {
        reason_key: reason,
        "count": count,
        "window_start": _iso(window * WINDOW_SECONDS),
        "last_at": _iso(now),
    }
    row_key = f"{key}:row"
    if count == 1:
        if value_hash and not await _anonymous_row_allowed(action):
            # Past the cap: this identifier counts in the window's shared row.
            await _set(row_key, _OVERFLOW)
            await _overflow(request, action, method, reason, resource, reason_key)
            return
        row = _row(
            request,
            action=action,
            user_id=user_id,
            method=method,
            metadata=metadata,
            value_hash=value_hash,
        )
        if resource:
            row.resource = resource
        row_id = await _insert(row)
        if row_id is not None:
            await _set(row_key, str(row_id))
        return
    stored = await _get(row_key)
    if stored == _OVERFLOW:
        await _overflow(request, action, method, reason, resource, reason_key)
        return
    if stored and stored.isdigit() and _counted(count):
        # The row's method is in its metadata too: the update keeps it.
        await _raise_count(int(stored), {"method": method, **metadata}, count)


async def _overflow(
    request: _Request | None,
    action: str,
    method: str,
    reason: str,
    resource: str | None,
    reason_key: str,
) -> None:
    """Count an anonymous attempt in the window's shared row (no hash)."""
    now = _now()
    window = int(now) // WINDOW_SECONDS
    key = f"{_KEY_PREFIX}:{action}:{_OVERFLOW}:{method}:{reason}:{window}"
    count = await _incr(key)
    metadata: dict[str, Any] = {
        reason_key: reason,
        "count": count,
        "window_start": _iso(window * WINDOW_SECONDS),
        "last_at": _iso(now),
        "overflow": True,
    }
    row_key = f"{key}:row"
    if count == 1:
        row = _row(request, action=action, user_id=None, method=method, metadata=metadata)
        if resource:
            row.resource = resource
        row_id = await _insert(row)
        if row_id is not None:
            await _set(row_key, str(row_id))
        return
    stored = await _get(row_key)
    if stored and stored.isdigit() and _counted(count):
        await _raise_count(int(stored), {"method": method, **metadata}, count)
