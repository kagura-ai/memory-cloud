"""Security-change notification emails (Issue #1752).

The account owner is emailed whenever a security-sensitive change happens on
their account: a password set, changed, reset or removed; a sign-in provider
linked or unlinked; an OAuth / MCP client authorized (by consent: the first
time; by device-flow approval: every time); an API key created or regenerated;
an OAuth client created or its secret regenerated. The notices are mandatory
(no opt-out).

Routes call :func:`schedule_security_notification` after the change has
committed. It adds :func:`notify_security_event` to the request's
``BackgroundTasks``, which runs after the response on its own DB session. A
failure anywhere (DB, Redis, email provider) is logged and swallowed: a notice
never changes the API response and never rolls the change back.

Coalescing: a (user, event) gets at most ``_IMMEDIATE_PER_WINDOW`` emails at
once per window (``security_notification_window_seconds``, default 10 minutes,
at most an hour) plus one digest. The first occurrence is sent at once and
opens a window: it gets a random window id, stored with the window's deadline
in the (user, event)'s open-window pointer, which expires by itself soon after
the deadline. The next occurrences are sent at once too, until the pointer's
count reaches the budget — a change someone else makes shortly after the
owner's own is not held back. Later ones are buffered in a Redis list (the
first ``_DIGEST_MAX_OCCURRENCES`` are kept, a counter keeps the total), and
the first of them adds the window to a Redis sorted set scored by the
deadline: a window nobody repeats in leaves nothing for the flush job. Every
other Redis key of the window (buffer, counter, claim, attempts, meta) carries
its id, so a window's flush only ever touches its own occurrences, never those
of a newer window of the same (user, event). Recording an occurrence is one
optimistic Redis transaction watching only that (user, event)'s pointer.

When the window closes, the every-minute job
:func:`flush_due_security_notifications` claims it in one transaction too,
under a short per-window lock (due entry removed, pointer released if still
its own, buffer moved to a claim key), and sends one digest. The claim key is
deleted once the send is done; a definite failure (the provider refused or
raised, the recipient lookup failed, Redis failed mid-flush) re-queues the
window a bounded number of times. An uncertain send (the provider's answer
never came, or the send timed out) counts as sent: never a duplicate.

A notice sent at once whose send definitely fails is retried by the same job
as often as a digest: its occurrence is parked under a window id of its own,
marked so the retry is worded as a notice and not as a follow-up. When it was
the notice that opened the window, the window is closed first — the next
occurrence is sent at once rather than as a follow-up to a notice that never
arrived — and what was buffered meanwhile is retried with it. A flush run is
bounded by ``_FLUSH_BATCH`` windows and ``_FLUSH_TIME_BUDGET_SECONDS``; the
rest wait for the next run. When Redis is unavailable the occurrence is sent
at once and cannot be retried: the failure mode is an extra email or a logged
loss, never a blocked request.

Pending state (buffers, counters, claims) is kept for
``_STATE_RETENTION_SECONDS`` (7 days) past its window's deadline, so a stalled
scheduler does not lose committed repeats; a due entry older than that is
dropped with a
``security_notification_window_expired`` warning, and a claimed window whose
details expired still gets a digest that reports how many occurrences could
not be listed.

A notice of an additional host profile (#3412) has a window, a link and a text of
its own: the profile is part of the event in every key (:func:`_event_key`), so two
profiles never share a window and the profile is known when a digest is sent.

Known limitation: delivery is at most once. When a process crashes after a
window was claimed and before its email was sent, that email is lost.

Recipient: the address on the account at send time, when it is verified
(``email_verified_at``): by the password flow (following an emailed link) or
by an OAuth sign-in whose IdP attested the address as verified
(``auth.roles.RoleManager.ensure_user``; migration ``e88_1752`` back-filled the
OAuth accounts created before sign-in set it). A linked provider alone is not
proof. Local CLI accounts (``@local``) are never emailed. A sign-in also syncs
a verified provider-side email change onto the account; the previous address
is then told (:func:`notify_email_changed`) and the windows still pending are
pinned to it, so a changed address cannot silently take over the notices.

Content safety: client names are set by whoever registers a client (Dynamic
Client Registration is public), user agents are client-supplied and key names
are user-chosen, so each is stripped of control characters, collapsed, capped
and defanged (no clickable URL survives) before it reaches the email. The body
never carries a secret, token, key value or prefix, or an action link.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import re
import time
import unicodedata
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass, fields
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, cast

from fastapi import BackgroundTasks, Request
from redis.exceptions import WatchError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from auth.host_profile import profile_entry, stored_profile
from auth.profile_display import profile_display_name
from config.host_profiles import DEFAULT_PROFILE_ID
from config.settings import get_settings
from db.base import _get_session_factory
from db.redis import get_redis_client
from models.auth import (
    OAuth2AuthorizationCode,
    OAuth2Client,
    OAuth2DeviceCode,
    OAuth2Token,
    OAuthGrantSetting,
    User,
)
from services.email_service import (
    EMAIL_SEND_TIMEOUT_SECONDS,
    EmailService,
    get_email_service,
)
from services.password_account_service import is_local_address
from utils.datetime import utcnow
from utils.logger import get_logger
from utils.redis_lock import acquire_lock, release_lock

logger = get_logger(__name__)

# A stuck provider must not hold the background task (or the flush job) open
# indefinitely. The provider's own transport timeouts are shorter, so this is
# a backstop: normally the provider reports the failure first.
_EMAIL_TIMEOUT_SECONDS = EMAIL_SEND_TIMEOUT_SECONDS

# Redis layout. ``_OPEN_KEY`` names the (user, event)'s open window as
# ``"<window id>:<deadline>:<notices sent at once>"``. The sorted set holds one
# member, ``"<user_id>|<event>|<id>"``, per window that has something to send
# later (buffered repeats, or a notice waiting for its retry), scored by the
# window's end (or retry time; epoch seconds). Every other key is per window id.
_OPEN_KEY = "security_notify:open:{user_id}:{event}"
_DUE_KEY = "security_notify:due"
_BUFFER_KEY = "security_notify:buffer:{user_id}:{event}:{window_id}"
# Total occurrences buffered in the window (the list itself is capped).
_COUNT_KEY = "security_notify:count:{user_id}:{event}:{window_id}"
# Where a flush holds a claimed window's buffer and count until its send is done.
_CLAIM_BUFFER_KEY = "security_notify:claim:buffer:{user_id}:{event}:{window_id}"
_CLAIM_COUNT_KEY = "security_notify:claim:count:{user_id}:{event}:{window_id}"
# Definite failures of the window's email so far.
_ATTEMPTS_KEY = "security_notify:attempts:{user_id}:{event}:{window_id}"
# JSON about how the window's email is sent, when not as a plain digest:
# ``{"initial": true}`` for a first notice waiting for its retry (worded as a
# notice, not a follow-up) and ``{"recipient": "<address>"}`` when the address
# is pinned (the account email changed while the window was pending).
_META_KEY = "security_notify:meta:{user_id}:{event}:{window_id}"
# Every per-window key except the lock.
_WINDOW_KEY_TEMPLATES = (
    _BUFFER_KEY,
    _COUNT_KEY,
    _CLAIM_BUFFER_KEY,
    _CLAIM_COUNT_KEY,
    _ATTEMPTS_KEY,
    _META_KEY,
)
# Held (SET NX, short TTL) by the flush claiming the window or the sweep
# expiring it, so neither has to watch the shared due set: every change to an
# existing due entry is made by the lock holder.
_LOCK_KEY = "security_notify:lock:{user_id}:{event}:{window_id}"
_LOCK_SECONDS = 30
# An email whose send definitely failed is tried this many times in all (a
# first notice's immediate send counts), then dropped.
_DIGEST_MAX_ATTEMPTS = 3
# Occurrences of a window emailed at once before the rest are buffered for the
# digest. More than one, so a change someone else makes shortly after the
# owner's own (a second device approval, a second key) is not held back until
# the window closes; bounded, so a burst cannot flood the mailbox.
_IMMEDIATE_PER_WINDOW = 3
_DIGEST_RETRY_DELAY_SECONDS = 60
_MEMBER_SEPARATOR = "|"
# Between the event and an additional host profile in a key (:func:`_event_key`).
# Neither an event value nor a profile id can hold it.
_PROFILE_MARK = "@"
# Windows claimed per job run, and the time after which a run stops claiming
# (sends are sequential with a 10 s timeout each); the rest wait for the next
# minute.
_FLUSH_BATCH = 50
_FLUSH_TIME_BUDGET_SECONDS = 45.0
# How long pending notice state is kept: the TTL of pointers, buffers,
# counters and claims, and the age after which a due entry the job never got
# to is dropped (with a ``security_notification_window_expired`` warning).
# Long, so a stalled scheduler does not silently lose committed repeats.
_STATE_RETENTION_SECONDS = 7 * 24 * 60 * 60
# Occurrences listed in one digest; the count of the rest is still reported.
_DIGEST_MAX_OCCURRENCES = 20

# Length caps for untrusted display strings.
_NAME_MAX_CHARS = 80
_USER_AGENT_MAX_CHARS = 200
_IP_MAX_CHARS = 64


class SecurityEvent(StrEnum):
    """The security-sensitive changes that email the account owner."""

    PASSWORD_SET = "password_set"  # noqa: S105 — not a credential
    PASSWORD_CHANGED = "password_changed"  # noqa: S105 — not a credential
    PASSWORD_RESET = "password_reset"  # noqa: S105 — not a credential
    OAUTH_CLIENT_AUTHORIZED = "oauth_client_authorized"
    API_KEY_CREATED = "api_key_created"
    API_KEY_REGENERATED = "api_key_regenerated"
    OAUTH_SECRET_REGENERATED = "oauth_secret_regenerated"  # noqa: S105 — not a credential
    # An administrator revoked the member's key or secret; nothing was issued
    # in its place (the member issues the replacement themselves).
    API_KEY_REVOKED = "api_key_revoked"
    OAUTH_SECRET_REVOKED = "oauth_secret_revoked"  # noqa: S105 — not a credential
    SIGN_IN_METHOD_REMOVED = "sign_in_method_removed"
    SIGN_IN_METHOD_ADDED = "sign_in_method_added"
    # #1734: a Google sign-in with the account's address was connected to an
    # account created by email sign-up, without a step in Profile.
    SIGN_IN_METHOD_AUTO_LINKED = "sign_in_method_auto_linked"
    # #2786: a provider was connected after the owner followed the emailed
    # confirmation link in the browser that started the sign-in.
    SIGN_IN_METHOD_LINK_CONFIRMED = "sign_in_method_link_confirmed"
    OAUTH_CLIENT_CREATED = "oauth_client_created"
    EMAIL_CHANGED = "email_changed"
    NEW_DEVICE_SIGN_IN = "new_device_sign_in"
    ACCOUNT_LINKED = "account_linked"
    ACCOUNT_UNLINKED = "account_unlinked"
    PASSKEY_ADDED = "passkey_added"
    PASSKEY_REMOVED = "passkey_removed"
    SECOND_FACTOR_LOCKED = "second_factor_locked"
    RECOVERY_CODE_USED = "recovery_code_used"
    RECOVERY_CODES_REPLACED = "recovery_codes_replaced"
    MFA_ENABLED = "mfa_enabled"
    MFA_DISABLED = "mfa_disabled"
    # #565: the malware scan blocked a file the account uploaded. Not an
    # account change: it has its own text (render_security_notification).
    FILE_BLOCKED = "file_blocked"


# The label of the sign-in method line, per event.
_SIGN_IN_METHOD_LABELS: dict[SecurityEvent, str] = {
    SecurityEvent.SIGN_IN_METHOD_ADDED: "Added:  ",
    SecurityEvent.SIGN_IN_METHOD_AUTO_LINKED: "Added:  ",
    SecurityEvent.SIGN_IN_METHOD_LINK_CONFIRMED: "Added:  ",
    SecurityEvent.EMAIL_CHANGED: "Via:    ",
    SecurityEvent.NEW_DEVICE_SIGN_IN: "Via:    ",
}

# Events that are a sign-in, not a change to the account (#1769): the email's
# opening line and the digest wording say so.
_SIGN_IN_EVENTS = frozenset({SecurityEvent.NEW_DEVICE_SIGN_IN, SecurityEvent.RECOVERY_CODE_USED})

# Events that are a refused sign-in attempt: nothing on the account changed,
# but sign-in failures — at least one of them a wrong second-factor code after
# a correct password — spent the sign-in budget. The opening line and the
# advice say so.
_LOCKOUT_EVENTS = frozenset({SecurityEvent.SECOND_FACTOR_LOCKED})

# How a linked / unlinked sign-in provider is named in a notice.
PROVIDER_SIGN_IN_LABELS = {"google": "Google sign-in", "github": "GitHub sign-in"}

# (subject, one-line description of one occurrence)
_EVENT_TEXT: dict[SecurityEvent, tuple[str, str]] = {
    SecurityEvent.PASSKEY_ADDED: (
        "A passkey was added to your Kagura account",
        "A passkey was registered.",
    ),
    SecurityEvent.PASSKEY_REMOVED: (
        "A passkey was removed from your Kagura account",
        "A passkey was removed.",
    ),
    SecurityEvent.RECOVERY_CODE_USED: (
        "A recovery code was used to sign in to your Kagura account",
        "A password sign-in used one of your one-time recovery codes.",
    ),
    SecurityEvent.RECOVERY_CODES_REPLACED: (
        "New recovery codes for your Kagura account",
        "A new set of recovery codes was generated. The previous codes expired.",
    ),
    SecurityEvent.MFA_ENABLED: (
        "Two-factor authentication enabled",
        "Two-factor authentication was enabled on your account.",
    ),
    SecurityEvent.MFA_DISABLED: (
        "Two-factor authentication disabled",
        "Two-factor authentication was disabled on your account.",
    ),
    SecurityEvent.PASSWORD_SET: (
        "A password was added to your Kagura account",
        "A password was added to your account.",
    ),
    SecurityEvent.PASSWORD_CHANGED: (
        "Your Kagura password was changed",
        "Your password was changed.",
    ),
    SecurityEvent.PASSWORD_RESET: (
        "Your Kagura password was reset",
        "Your password was reset with a link sent to this address."
        " Your passkeys and your Google / GitHub sign-ins were removed;"
        " add them again from your profile.",
    ),
    # Neutral wording: device-flow approvals notify every time, not only for
    # an app the account never authorized before.
    SecurityEvent.OAUTH_CLIENT_AUTHORIZED: (
        "An app was authorized to access your Kagura account",
        "An app was authorized to access your account.",
    ),
    SecurityEvent.API_KEY_CREATED: (
        "A new API key was created for your Kagura account",
        "A new API key was created.",
    ),
    SecurityEvent.API_KEY_REGENERATED: (
        "An API key of your Kagura account was regenerated",
        "An API key was regenerated (the old key stopped working).",
    ),
    SecurityEvent.OAUTH_SECRET_REGENERATED: (
        "An OAuth client secret of your Kagura account was regenerated",
        "An OAuth client secret was regenerated (the old secret stopped working).",
    ),
    SecurityEvent.API_KEY_REVOKED: (
        "An API key of your Kagura account was revoked",
        "An API key was revoked (it stopped working). No new key was issued:"
        " create one yourself if you still need it.",
    ),
    SecurityEvent.OAUTH_SECRET_REVOKED: (
        "An OAuth client secret of your Kagura account was revoked",
        "An OAuth client secret was revoked (it stopped working), and every sign-in"
        " the app had been granted ended with it: clients connected through the app"
        " must connect again. No new secret was issued: generate one yourself if you"
        " still need the app.",
    ),
    SecurityEvent.SIGN_IN_METHOD_REMOVED: (
        "A sign-in method was removed from your Kagura account",
        "A sign-in method was removed from your account.",
    ),
    SecurityEvent.SIGN_IN_METHOD_ADDED: (
        "A sign-in method was added to your Kagura account",
        "A new sign-in method was linked to your account.",
    ),
    SecurityEvent.SIGN_IN_METHOD_AUTO_LINKED: (
        "A sign-in method was connected to your Kagura account",
        "A sign-in provider was connected to your account because someone signed in"
        " with it using your account's email address, which the provider reports as"
        " verified. If this was not you, remove it in your profile and change your"
        " password.",
    ),
    SecurityEvent.SIGN_IN_METHOD_LINK_CONFIRMED: (
        "A sign-in method was connected to your Kagura account",
        "A sign-in provider account was connected to your account after the"
        " confirmation link emailed to this address was opened in the browser that"
        " signed in with it. If this was not you, remove it in your profile and"
        " change your password.",
    ),
    SecurityEvent.OAUTH_CLIENT_CREATED: (
        "A new OAuth app was registered on your Kagura account",
        "A new OAuth app (with a client secret) was registered.",
    ),
    # Sent to the previous address (see notify_email_changed).
    SecurityEvent.EMAIL_CHANGED: (
        "The email address of your Kagura account was changed",
        "The account's email address was changed to the one a sign-in provider "
        "reported. Security notices now go to the new address, not to this one.",
    ),
    # #1784: both accounts of the pair are told.
    SecurityEvent.ACCOUNT_LINKED: (
        "Another account was linked to your Kagura account",
        "Another account was linked to this one. The two now own the same private "
        "contexts and the memories in them.",
    ),
    SecurityEvent.ACCOUNT_UNLINKED: (
        "An account was unlinked from your Kagura account",
        "An account was unlinked from this one. They no longer share private contexts.",
    ),
    # #1769: a browser sign-in from a device the account had not used before.
    SecurityEvent.NEW_DEVICE_SIGN_IN: (
        "New sign-in to your Kagura account from an unrecognized device",
        "Your account was signed in to from a browser it had not been used on before.",
    ),
    # Sign-in to the account is paused after repeated failures, the last of
    # them a refused second step: a wrong code or a passkey that was not
    # accepted (#3162). The budget is shared with wrong passwords, so the
    # earlier failures may have been either.
    SecurityEvent.SECOND_FACTOR_LOCKED: (
        "Sign-in to your Kagura account was paused after repeated failures",
        "Repeated sign-in failures, at least one of them a two-step verification "
        "that failed after a correct password (a wrong code or a passkey that was "
        "not accepted), paused sign-in to your account for a few minutes.",
    ),
    # #565: generic on purpose — no filename, finding name or link.
    SecurityEvent.FILE_BLOCKED: (
        "A file you uploaded was blocked by the malware scan",
        "A file you uploaded was blocked by the malware scan.",
    ),
}


# ---------------------------------------------------------------------------
# Sanitizing untrusted display strings
# ---------------------------------------------------------------------------

# Unicode categories removed outright: format characters (zero-width, bidi
# controls, soft hyphen, tag characters, U+061C, U+180E), private use,
# surrogates and unassigned code points. Removing (not spacing) them means a
# hidden character cannot split a host name to dodge the defang below.
_REMOVED_CATEGORIES = frozenset({"Cf", "Co", "Cs", "Cn"})
# Categories turned into a space: control characters (newlines included) and
# line / paragraph separators.
_SPACED_CATEGORIES = frozenset({"Cc", "Zl", "Zp"})
# Removed although they are combining marks: the combining grapheme joiner.
_REMOVED_CHARS = frozenset({"\u034f"})
# Dots NFKC does not fold but IDNA treats as a label separator.
_DOT_LIKE = str.maketrans({"\u3002": "."})
_SCHEME_RE = re.compile(r"://")
_WWW_RE = re.compile(r"(?i)\bwww\.")
# A host-looking token: labels of word characters (any script) joined by dots,
# ending in a letters-only or punycode TLD (``evil.example``, ``pаypal.com``,
# ``例え.jp``, ``evil.рф``, ``a.xn--p1ai``). Version numbers such as ``1.2.3``
# do not match.
_HOST_RE = re.compile(r"(?:[\w-]+\.)+(?:[^\W\d_]{2,}|xn--[\w-]+)\b")
# A dotted-quad IPv4 address (``1.2.3.4/login``). A four-part version after a
# product token (``Chrome/126.0.0.0``, in every Chromium user agent) is left
# alone unless a path or port follows it (``Go/1.2.3.4/login``).
_IPV4_QUAD = r"\d{1,3}(?:\.\d{1,3}){3}"
_IPV4_RE = re.compile(rf"(?:(?<![A-Za-z]/)|(?={_IPV4_QUAD}[/:]))\b{_IPV4_QUAD}\b")


def _strip_unsafe_chars(text: str) -> str:
    out: list[str] = []
    for ch in text:
        category = unicodedata.category(ch)
        if category in _REMOVED_CATEGORIES or ch in _REMOVED_CHARS:
            continue
        out.append(" " if category in _SPACED_CATEGORIES else ch)
    return "".join(out)


def sanitize_display_text(value: object, max_chars: int) -> str | None:
    """Make an untrusted string safe to show in a plain-text email.

    Folds compatibility characters (NFKC: fullwidth letters, dots, colons and
    slashes become ASCII), removes format / private-use / unassigned characters
    and turns controls and line separators into spaces (so no header-like lines
    or reordered text can be injected), collapses whitespace, defangs URL-like
    text so mail clients do not turn it into a link (``://`` becomes
    ``[:]//``, a dot in a host name or an IPv4 address becomes ``[.]``, in any
    script), and caps the length. Applying it twice gives the same result.

    Args:
        value: The untrusted value (``None`` passes through).
        max_chars: Maximum length of the result, ellipsis included.

    Returns:
        The safe string, or ``None`` when nothing printable is left.
    """
    if value is None:
        return None
    text = unicodedata.normalize("NFKC", str(value)).translate(_DOT_LIKE)
    text = _strip_unsafe_chars(text)
    text = " ".join(text.split())
    # Cut before the patterns run: _HOST_RE rescans suffixes of long dotted
    # runs, so an unbounded user agent would cost quadratic time. Defanging
    # only lengthens the text, so nothing past the cut could be shown anyway.
    truncated = len(text) > max_chars
    text = text[:max_chars]
    text = _SCHEME_RE.sub("[:]//", text)
    text = _WWW_RE.sub(lambda m: m.group(0)[:-1] + "[.]", text)
    text = _HOST_RE.sub(lambda m: m.group(0).replace(".", "[.]"), text)
    text = _IPV4_RE.sub(lambda m: m.group(0).replace(".", "[.]"), text)
    if not text:
        return None
    if truncated or len(text) > max_chars:
        text = text[: max_chars - 1].rstrip() + "…"
    return text


def sanitize_ip(value: object) -> str | None:
    """Return ``value`` when it is an IP address, else a sanitized short form."""
    if not value:
        return None
    try:
        return str(ipaddress.ip_address(str(value).strip()))
    except ValueError:
        return sanitize_display_text(value, _IP_MAX_CHARS)


# ---------------------------------------------------------------------------
# Occurrences and the email body
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SecurityOccurrence:
    """One occurrence of a security event, as listed in the email.

    Every field is display text that has already been sanitized. None of them
    may ever carry a secret, token, key value or link.

    Attributes:
        occurred_at: UTC time, ``YYYY-MM-DDTHH:MM:SS UTC``.
        ip: Client IP address of the request that made the change. None
            when someone else made it (``actor``): the connection is theirs.
        user_agent: Client user agent (sanitized, capped). None with ``actor``.
        client_name: Name the OAuth client registered itself with.
        key_name: Name of the API key.
        sign_in_method: The removed sign-in method (``Password``, ``Google``...).
        actor: Who made the change when it was not the owner:
            ``"Display Name (email)"`` of the acting administrator.
        linked_accounts: For a password reset, how many other accounts are
            linked to this one (#1803); None when there are none. A number,
            never an account name or address.
    """

    occurred_at: str
    ip: str | None = None
    user_agent: str | None = None
    client_name: str | None = None
    key_name: str | None = None
    sign_in_method: str | None = None
    actor: str | None = None
    linked_accounts: int | None = None

    def to_json(self) -> str:
        """Serialize for the Redis buffer."""
        return json.dumps(asdict(self), ensure_ascii=False)

    @classmethod
    def from_json(cls, raw: str) -> SecurityOccurrence:
        """Deserialize from the Redis buffer, re-sanitizing every field.

        Raises:
            ValueError: The payload is not an occurrence.
        """
        data = json.loads(raw)
        if not isinstance(data, dict) or not isinstance(data.get("occurred_at"), str):
            raise ValueError("not a security occurrence")
        known = {f.name for f in fields(cls)}
        values = {k: v for k, v in data.items() if k in known}
        return cls(
            occurred_at=sanitize_display_text(values["occurred_at"], 40) or "",
            ip=sanitize_ip(values.get("ip")),
            user_agent=sanitize_display_text(values.get("user_agent"), _USER_AGENT_MAX_CHARS),
            client_name=sanitize_display_text(values.get("client_name"), _NAME_MAX_CHARS),
            key_name=sanitize_display_text(values.get("key_name"), _NAME_MAX_CHARS),
            sign_in_method=sanitize_display_text(values.get("sign_in_method"), _NAME_MAX_CHARS),
            actor=sanitize_display_text(values.get("actor"), 2 * _NAME_MAX_CHARS),
            linked_accounts=_linked_accounts_value(values.get("linked_accounts")),
        )


def _linked_accounts_value(value: object) -> int | None:
    """A buffered link count, or None for anything that is not one."""
    from services.identity_link_service import MAX_LINKED_IDENTITIES

    if type(value) is not int or not 0 < value < MAX_LINKED_IDENTITIES:
        return None
    return value


def format_occurred_at(when: datetime) -> str:
    """Format a naive-UTC (or aware) instant as ``YYYY-MM-DDTHH:MM:SS UTC``."""
    if when.tzinfo is not None:
        when = when.astimezone(UTC).replace(tzinfo=None)
    return when.strftime("%Y-%m-%dT%H:%M:%S") + " UTC"


def profile_url() -> str:
    """The profile page the "Wasn't you?" paragraph points at (no token)."""
    base_url = get_settings().frontend_url.strip().rstrip("/")
    return f"{base_url}/profile"


def render_security_notification(
    event: SecurityEvent | str,
    occurrences: list[SecurityOccurrence],
    *,
    digest: bool,
    window_minutes: int,
    profile_page_url: str,
    total: int | None = None,
    service_name: str | None = None,
) -> tuple[str, str]:
    """Build the subject and plain-text body of a security notice.

    Args:
        event: The event type.
        occurrences: What to list (at least one).
        digest: True for the trailing email that lists the occurrences
            buffered after the first one of a window.
        window_minutes: The coalescing window, for the digest wording.
        profile_page_url: ``<FRONTEND_URL>/profile``.
        total: How many occurrences the digest covers when more happened
            than were kept in ``occurrences``; defaults to their number.
        service_name: The name an additional host profile shows (#3412). An
            authorized app then has the text of that profile.

    Returns:
        ``(subject, text)``.
    """
    event = SecurityEvent(event)
    subject, description = _EVENT_TEXT[event]
    count = max(total or 0, len(occurrences))
    listed = occurrences[:_DIGEST_MAX_OCCURRENCES]
    if service_name is not None and event == SecurityEvent.OAUTH_CLIENT_AUTHORIZED:
        return _render_profile_authorization(
            service_name, listed, count, digest, window_minutes, profile_page_url
        )
    if event == SecurityEvent.FILE_BLOCKED:
        return _render_file_blocked(subject, listed, count, digest, window_minutes)

    if event in _SIGN_IN_EVENTS:
        what = "sign-in"
    elif event in _LOCKOUT_EVENTS:
        what = "lockout"
    else:
        what = "change"
    lines: list[str] = []
    if digest:
        subject = f"{subject} ({count} more {'time' if count == 1 else 'times'})"
        lines += [
            "This is a follow-up to the security notices we sent you a few minutes ago.",
            f"Since then the same {what} happened {count} more "
            f"{'time' if count == 1 else 'times'}, within {window_minutes} minutes of the first:",
        ]
    elif event == SecurityEvent.RECOVERY_CODE_USED:
        lines.append("One of your recovery codes was used to finish signing in.")
    elif event == SecurityEvent.NEW_DEVICE_SIGN_IN:
        lines += [
            "Your Kagura Memory Cloud account was signed in to from a device we had not",
            "seen before. If this was you — a new browser, computer or phone, or a browser",
            "whose cookies were cleared — no action is needed.",
        ]
    elif event in _LOCKOUT_EVENTS:
        lines += [
            "Sign-in to your Kagura Memory Cloud account failed repeatedly — wrong",
            "passwords, or a second step that failed (a wrong verification code or a",
            "passkey that was not accepted) — and is paused for a few minutes.",
            "At least one of the failures was at the second step, which means the",
            "password had been entered correctly. If this was you — a mistyped password,",
            "a wrong authenticator app, a clock that is off, or the wrong passkey —",
            "simply try again later.",
        ]
    else:
        lines += [
            "A security-sensitive change was made to your Kagura Memory Cloud account.",
        ]
    lines.append("")

    for occurrence in listed:
        lines.append(f"  - {description}")
        lines.append(f"    When:        {occurrence.occurred_at}")
        if not occurrence.actor:
            # #1879: with an actor the connection is the administrator's, not
            # a device on the recipient's account — never shown, not even as
            # "unknown" (an occurrence buffered by an older release may still
            # carry it).
            lines.append(f"    IP address:  {occurrence.ip or 'unknown'}")
            lines.append(f"    Device:      {occurrence.user_agent or 'unknown'}")
        if occurrence.client_name:
            lines.append(f'    App:         "{occurrence.client_name}"')
            lines.append("                 (the name the app registered itself with)")
        if occurrence.key_name:
            lines.append(f'    Key name:    "{occurrence.key_name}"')
        if occurrence.sign_in_method:
            label = _SIGN_IN_METHOD_LABELS.get(event, "Removed:")
            lines.append(f"    {label}     {occurrence.sign_in_method}")
        if occurrence.actor:
            lines.append(f"    Done by:     {occurrence.actor}, an administrator of your")
            lines.append("                 workspace, on your account")
        lines.append("")
    if not listed:
        lines += [
            f"  {count} {'occurrence' if count == 1 else 'occurrences'} of this {what} "
            "could not be listed: their details",
            "  expired before this email was sent.",
            "",
        ]
    elif count > len(listed):
        lines += [f"  ... and {count - len(listed)} more.", ""]

    # #1803: a reset signs the account out everywhere, but its identity links
    # stay. Whoever linked an account of theirs keeps owning this account's
    # private contexts, so the owner is told the links exist.
    linked = max((o.linked_accounts or 0 for o in listed), default=0)
    if linked:
        accounts = "account" if linked == 1 else "accounts"
        lines += [
            f"This account is linked to {linked} other {accounts}. A password reset",
            "does not remove links: a linked account still owns this account's",
            "private contexts and the memories in them. Review them under",
            '"Linked accounts" on your profile page and unlink any you do not',
            "recognize.",
            "",
        ]

    lines.append("Wasn't you?")
    # #3162: with password sign-in switched off there is no "Forgot
    # password?" to point at; the owner secures the provider account, reviews
    # the sign-in methods and asks the operator.
    password_login = get_settings().password_login_enabled
    if not password_login:
        lines += [
            "If you sign in with Google or GitHub, secure that account first — its",
            "password and its sessions. Then review your sign-in methods (passkeys",
            "and connected Google / GitHub accounts) on your profile page, and your",
            "keys and apps under Integrations > API Keys and OAuth Apps in your",
            "workspace. Remove anything you do not recognize:",
        ]
    elif event in _LOCKOUT_EVENTS:
        lines += [
            "Then someone else may know your password. Change it from your profile page",
            'once you can sign in, or use "Forgot password?" on the sign-in page (a',
            "reset also signs every browser out and revokes the account's connected",
            "apps). Then review your sign-in methods on your profile page, and your keys",
            "and apps under Integrations > API Keys and OAuth Apps in your workspace.",
            "Remove anything you do not recognize:",
        ]
    elif event in _SIGN_IN_EVENTS:
        lines += [
            'If the account has a password, reset it with "Forgot password?" on the',
            "sign-in page: a reset signs every browser out and revokes the account's",
            "connected apps (changing the password from your profile keeps this",
            "browser signed in). If you sign in with Google or GitHub, secure that",
            "account first — its password and its sessions. Then review your sign-in",
            "methods on your profile page, and your keys and apps under",
            "Integrations > API Keys and OAuth Apps in your workspace. Remove",
            "anything you do not recognize:",
        ]
    else:
        lines += [
            "Sign in and review your sign-in methods on your profile page, and your",
            "keys and apps under Integrations > API Keys and OAuth Apps in your",
            "workspace. Remove anything you do not recognize:",
        ]
    lines += [
        "",
        f"  {profile_page_url}",
        "",
        *(
            [
                "Type the address yourself or use a bookmark if you prefer. If you cannot",
                'sign in, use "Forgot password?" on the sign-in page to reset your',
                "password. We never ask for your password or keys by email.",
            ]
            if password_login
            else [
                "Type the address yourself or use a bookmark if you prefer. If you cannot",
                "sign in, ask the administrator of this service. We never ask for your",
                "password or keys by email.",
            ]
        ),
        "",
        "You receive this notice for every security-sensitive change to your",
        "account and every sign-in from an unrecognized device; it cannot be",
        "turned off.",
    ]
    return subject, "\n".join(lines) + "\n"


def _render_profile_authorization(
    service_name: str,
    listed: list[SecurityOccurrence],
    count: int,
    digest: bool,
    window_minutes: int,
    page_url: str,
) -> tuple[str, str]:
    """The notice for an app authorized on an additional host profile (#3412).

    Its own text: the default one names the default service and pages an
    additional profile does not have. ``service_name`` is a setting that was
    checked when it was read, so it is shown as it is.
    """
    subject = f"An app was connected to your {service_name} account"
    lines = [f"An app was authorized to access your {service_name} account."]
    if digest:
        times = "time" if count == 1 else "times"
        subject = f"{subject} ({count} more {times})"
        lines += [
            "This is a follow-up to the security notices we sent you a few minutes ago.",
            f"Since then the same authorization happened {count} more {times}, "
            f"within {window_minutes} minutes of the first:",
        ]
    lines.append("")
    _, description = _EVENT_TEXT[SecurityEvent.OAUTH_CLIENT_AUTHORIZED]
    for occurrence in listed:
        lines += [
            f"  - {description}",
            f"    When:        {occurrence.occurred_at}",
            f"    IP address:  {occurrence.ip or 'unknown'}",
            f"    Device:      {occurrence.user_agent or 'unknown'}",
        ]
        if occurrence.client_name:
            lines += [
                f'    App:         "{occurrence.client_name}"',
                "                 (the name the app registered itself with)",
            ]
        lines.append("")
    if not listed:
        lines += [
            f"  {count} {'occurrence' if count == 1 else 'occurrences'} of this authorization "
            "could not be listed: their details",
            "  expired before this email was sent.",
            "",
        ]
    elif count > len(listed):
        lines += [f"  ... and {count - len(listed)} more.", ""]
    lines.append("Wasn't you?")
    if get_settings().password_login_enabled:
        lines += [
            'Reset your password with "Forgot password?" on the sign-in page: a reset signs every',
            "browser out and ends the connection of every app.",
        ]
    else:
        lines.append("Ask the administrator of this service.")
    lines += [
        "",
        f"  {page_url}",
        "",
        "Type the address yourself or use a bookmark if you prefer. "
        "We never ask for your password by email.",
        "You receive this notice for every app you connect; it cannot be turned off.",
    ]
    return subject, "\n".join(lines) + "\n"


def _render_file_blocked(
    subject: str,
    listed: list[SecurityOccurrence],
    count: int,
    digest: bool,
    window_minutes: int,
) -> tuple[str, str]:
    """The notice for a file the malware scan blocked (#565).

    Its own text, not the account-security one: the scan ran on the server,
    so there is no IP address or device to show and nothing to "secure"; no
    filename, finding name or link is included.
    """
    times = "time" if count == 1 else "times"
    lines: list[str]
    if digest:
        subject = f"{subject} ({count} more {times})"
        files = "file" if count == 1 else "files"
        lines = [
            "This is a follow-up to the notice we sent you a few minutes ago.",
            f"Since then the malware scan blocked {count} more {files} you uploaded,",
            f"within {window_minutes} minutes of the first:",
        ]
    else:
        lines = [
            "A file you uploaded to a workspace was blocked by the malware scan and",
            "cannot be downloaded.",
        ]
    lines.append("")
    for occurrence in listed:
        lines.append(f"    When:        {occurrence.occurred_at}")
    if count > len(listed):
        lines.append(f"    ... and {count - len(listed)} more.")
    days = get_settings().file_quarantine_retention_days
    lines += [
        "",
        "Open Storage in the workspace to see it; it is removed automatically",
        f"after {days} {'day' if days == 1 else 'days'}. You can delete it now.",
        "",
        "We never ask for your password or keys by email.",
    ]
    return subject, "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# Recipient
# ---------------------------------------------------------------------------


async def resolve_deliverable_address(db: AsyncSession, user_id: str) -> str | None:
    """Return the owner's address when a notice can be delivered to it.

    Deliverable means verified: ``email_verified_at`` is set by the password
    flow (following an emailed link) or by an OAuth sign-in whose IdP attested
    the address as verified (``RoleManager.ensure_user``). A linked provider
    alone is not proof — Google can return an unverified address. OAuth
    accounts created before sign-in set the column were back-filled by
    migration ``e88_1752``. ``@local`` addresses never are.

    Args:
        db: Async session.
        user_id: The account's ``users.user_id``.

    Returns:
        The address, or ``None`` when nothing should be sent.
    """
    user = (await db.execute(select(User).where(User.user_id == user_id))).scalar_one_or_none()
    if user is None or not user.email or "@" not in user.email:
        return None
    if is_local_address(user.email) or user.email_verified_at is None:
        return None
    return user.email


async def _actor_label(db: AsyncSession, actor_user_id: str) -> str | None:
    """``"Display Name (email)"`` of the acting administrator."""
    actor = (
        await db.execute(select(User).where(User.user_id == actor_user_id))
    ).scalar_one_or_none()
    if actor is None:
        return "another account"
    name = sanitize_display_text(actor.name, _NAME_MAX_CHARS)
    email = sanitize_display_text(actor.email, _NAME_MAX_CHARS)
    if name and email:
        return f"{name} ({email})"
    return name or email or "another account"


async def _linked_account_count(db: AsyncSession, user_id: str) -> int:
    """How many other accounts are linked to ``user_id`` (#1784, #1803)."""
    from services.identity_link_service import linked_user_ids

    return len(await linked_user_ids(db, user_id)) - 1


async def _client_name(db: AsyncSession, client_id: str) -> str | None:
    name = await db.scalar(
        select(OAuth2Client.client_name).where(OAuth2Client.client_id == client_id)
    )
    return sanitize_display_text(name, _NAME_MAX_CHARS)


# ---------------------------------------------------------------------------
# A consent that grants an OAuth client something new
# ---------------------------------------------------------------------------


def earlier_grants(
    session: Session, *, client_id: str, user_id: str
) -> list[tuple[str | None, datetime | None]]:
    """The grants ``user_id`` already gave ``client_id`` on the default host
    profile: ``(scope, latest time)``.

    Tokens (revoked or not), authorization codes and approved device codes,
    one entry per kind and scope. Empty when there is none. Rows of an
    additional host profile do not count (#3424): both callers ask for a
    consent on the default profile, and on an additional one every approval is
    notified.
    """
    grants: list[tuple[str | None, datetime | None]] = []
    for scope_column, time_column, *conditions in (
        (OAuth2Token.scope, OAuth2Token.issued_at),
        (OAuth2AuthorizationCode.scope, OAuth2AuthorizationCode.auth_time),
        (
            OAuth2DeviceCode.scope,
            OAuth2DeviceCode.authorized_at,
            OAuth2DeviceCode.authorized_at.is_not(None),
        ),
    ):
        model = scope_column.class_
        rows = (
            session.query(scope_column, func.max(time_column))
            .filter(
                model.client_id == client_id,
                model.user_id == user_id,
                model.host_profile.is_not_distinct_from(stored_profile(DEFAULT_PROFILE_ID)),
                *conditions,
            )
            .group_by(scope_column)
            .all()
        )
        grants += [(row[0], row[1]) for row in rows]
    return grants


def is_first_authorization(session: Session, *, client_id: str, user_id: str) -> bool:
    """Whether nothing of the (user, client) pair exists yet (#3369).

    No earlier grant (:func:`earlier_grants`) and no ``oauth_grant_settings``
    row: the set the user's Disconnect of the app deletes. Unlike
    :func:`is_new_client_authorization`, a broader scope or a changed client
    does not make a later authorization a first one.
    """
    if earlier_grants(session, client_id=client_id, user_id=user_id):
        return False
    settings = (
        session.query(OAuthGrantSetting.client_id)
        .filter(OAuthGrantSetting.client_id == client_id, OAuthGrantSetting.user_id == user_id)
        .first()
    )
    return settings is None


def is_new_client_authorization(
    session: Session,
    *,
    client_id: str,
    user_id: str,
    scope: str | None,
) -> bool:
    """Whether this consent gives ``client_id`` something ``user_id`` has not granted before.

    Used for authorization-code consent (device-flow approvals notify every
    time). Called before the new grant is written. Earlier grants of the pair
    are its rows of the default host profile: its ``oauth_tokens`` rows, revoked
    or not (rows are only deleted with the client, the account or the user's
    Disconnect of the app, so they remember every past grant until then; expiry,
    rotation, ``/revoke``, a password reset or an administrator's revocation
    keep them), its ``oauth_authorization_codes`` rows (consented, not yet
    exchanged) and its ``oauth_device_codes`` rows with ``authorized_at`` set.
    The consent is new when:

    - no earlier grant exists (none ever, or the user disconnected the app
      since, #3262);
    - the scope it grants (the client's rule applied to the requested scope)
      includes a scope no earlier grant carried; or
    - the client row changed after the latest earlier grant
      (``oauth_clients.updated_at``: its name, redirect URIs, scope or secret
      — any update counts, which costs at most one extra notice).

    The check is not serialized with the grant write: two consents racing for
    the same new client can both count as new. That costs at most one extra
    notice, never a missed one.

    Args:
        session: Sync session (the OAuth routes run Authlib on one).
        client_id: The client's ``client_id``.
        user_id: The consenting user.
        scope: The scope the authorization request asks for.

    Returns:
        True when the owner should be told about this consent.
    """
    grants = earlier_grants(session, client_id=client_id, user_id=user_id)
    if not grants:
        return True

    client = session.query(OAuth2Client).filter(OAuth2Client.client_id == client_id).first()
    if client is None:
        return True  # no grant can be issued; nothing is sent then
    granted = set((client.get_allowed_scope(scope) or "").split())
    earlier = {part for grant_scope, _ in grants for part in (grant_scope or "").split()}
    if not granted <= earlier:
        return True
    latest = max((granted_at for _, granted_at in grants if granted_at is not None), default=None)
    return client.updated_at is not None and (latest is None or client.updated_at > latest)


# ---------------------------------------------------------------------------
# Scheduling and delivery
# ---------------------------------------------------------------------------


def schedule_security_notification(
    background_tasks: BackgroundTasks,
    *,
    user_id: str,
    event: SecurityEvent,
    request: Request | Any = None,
    ip: str | None = None,
    user_agent: str | None = None,
    key_name: str | None = None,
    client_id: str | None = None,
    client_name: str | None = None,
    sign_in_method: str | None = None,
    actor_user_id: str | None = None,
    host_profile: str = DEFAULT_PROFILE_ID,
) -> None:
    """Queue the notice for a change that has just committed.

    Call this only after the change's commit. The notice runs after the
    response; nothing here touches the DB, Redis or the email provider, and
    nothing here raises — a failure to queue is logged and the change stands.

    Args:
        background_tasks: The request's ``BackgroundTasks``.
        user_id: The account owner (the recipient).
        event: What happened.
        request: The request that made the change (IP and user agent).
        ip: Client IP, when there is no request to read it from.
        user_agent: Client user agent, when there is no request.
        key_name: API key name, for key events.
        client_id: OAuth client id; its registered name is looked up later.
        client_name: OAuth client name, when the caller already has it.
        sign_in_method: The added or removed sign-in method.
        actor_user_id: The acting user when it is not the owner (an admin
            acting on the owner's credentials). The notice then names them
            and leaves out the IP address and user agent, which are theirs.
        host_profile: The host profile the change was made on (#3412); an
            additional one has a window, a link and a text of its own.
    """
    try:
        background_tasks.add_task(
            notify_security_event,
            user_id,
            event,
            **_notice_kwargs(
                user_id,
                request=request,
                ip=ip,
                user_agent=user_agent,
                key_name=key_name,
                client_id=client_id,
                client_name=client_name,
                sign_in_method=sign_in_method,
                actor_user_id=actor_user_id,
                host_profile=host_profile,
            ),
        )
    except Exception as exc:
        logger.error(
            "security_notification_schedule_failed",
            user_id=user_id,
            security_event=str(event),
            error_type=type(exc).__name__,
        )


# Strong references to spawned notices: the event loop keeps tasks only weakly.
_spawned: set[asyncio.Task[None]] = set()


def spawn_security_notification(
    *,
    user_id: str,
    event: SecurityEvent,
    request: Request | Any = None,
    ip: str | None = None,
    user_agent: str | None = None,
    key_name: str | None = None,
    client_id: str | None = None,
    client_name: str | None = None,
    sign_in_method: str | None = None,
    actor_user_id: str | None = None,
) -> None:
    """Start the notice for a committed change made outside an HTTP route.

    For callers without ``BackgroundTasks`` (MCP tools, or a route that has
    already built its response). Same arguments and the same never-raise
    contract as :func:`schedule_security_notification`.
    """
    try:
        task = asyncio.get_running_loop().create_task(
            notify_security_event(
                user_id,
                event,
                **_notice_kwargs(
                    user_id,
                    request=request,
                    ip=ip,
                    user_agent=user_agent,
                    key_name=key_name,
                    client_id=client_id,
                    client_name=client_name,
                    sign_in_method=sign_in_method,
                    actor_user_id=actor_user_id,
                ),
            )
        )
        _spawned.add(task)
        task.add_done_callback(_spawned.discard)
    except Exception as exc:
        logger.error(
            "security_notification_schedule_failed",
            user_id=user_id,
            security_event=str(event),
            error_type=type(exc).__name__,
        )


def spawn_email_change_notification(
    *,
    user_id: str,
    old_email: str,
    ip: str | None = None,
    user_agent: str | None = None,
    auth_provider: str | None = None,
) -> None:
    """Start :func:`notify_email_changed` for a committed email change.

    Same never-raise contract as :func:`schedule_security_notification`.
    """
    try:
        task = asyncio.get_running_loop().create_task(
            notify_email_changed(
                user_id,
                old_email,
                ip=ip,
                user_agent=user_agent,
                auth_provider=auth_provider,
                occurred_at=utcnow(),
            )
        )
        _spawned.add(task)
        task.add_done_callback(_spawned.discard)
    except Exception as exc:
        logger.error(
            "security_notification_schedule_failed",
            user_id=user_id,
            security_event=SecurityEvent.EMAIL_CHANGED.value,
            error_type=type(exc).__name__,
        )


async def notify_email_changed(
    user_id: str,
    old_email: str,
    *,
    ip: str | None,
    user_agent: str | None,
    auth_provider: str | None = None,
    occurred_at: datetime | None = None,
    email_service: EmailService | None = None,
) -> None:
    """Tell the previous address that the account's email was changed.

    Notices go to the address on the account at send time, so a changed
    address would silently take over the notice stream — including the
    digests still pending for changes made before it. The caller passes the
    previous address (only when it was verified). This pins every pending
    window of the user to it and makes them due now, then emails it the
    change itself: at once, never coalesced, and retried by the flush job
    (pinned too) when the send definitely fails. A flush that claimed a
    window just before the pin may still resolve the new address.

    Runs after the change's commit; never raises.

    Args:
        user_id: The account.
        old_email: The address the account had before the change.
        ip: Client IP of the sign-in that changed it.
        user_agent: Client user agent (untrusted).
        auth_provider: The sign-in provider that reported the new address.
        occurred_at: When it happened (naive UTC); defaults to now.
        email_service: Override for tests; defaults to the configured one.
    """
    event = SecurityEvent.EMAIL_CHANGED
    try:
        if "@" not in old_email or is_local_address(old_email):
            return
        await _pin_pending_windows(user_id, old_email)
        provider = PROVIDER_SIGN_IN_LABELS.get(auth_provider or "", auth_provider)
        occurrence = SecurityOccurrence(
            occurred_at=format_occurred_at(occurred_at or utcnow()),
            ip=sanitize_ip(ip),
            user_agent=sanitize_display_text(user_agent, _USER_AGENT_MAX_CHARS),
            sign_in_method=sanitize_display_text(provider, _NAME_MAX_CHARS),
        )
        result = await _deliver(
            old_email, user_id, event, [occurrence], digest=False, email=email_service
        )
        if result == _FAILED:
            await _park_for_retry(user_id, event, [occurrence], 1, recipient=old_email)
    except Exception as exc:
        logger.error(
            "security_notification_failed",
            user_id=user_id,
            security_event=event.value,
            error_type=type(exc).__name__,
        )


async def _pin_pending_windows(user_id: str, recipient: str) -> int:
    """Pin the user's pending windows to ``recipient`` and make them due now.

    Each is changed under its window lock; one a flush is claiming is skipped,
    and one already pinned keeps its address. Never raises.

    Returns:
        Number of windows pinned.
    """
    pinned = 0
    try:
        client = get_redis_client()
        now = _now_score()
        ttl = _buffer_ttl()
        for member in await _user_due_members(client, user_id):
            _user, event_value, window_id = _parse_member(member)
            lock_key = _key(_LOCK_KEY, user_id, event_value, window_id)
            token = await acquire_lock(client, lock_key, _LOCK_SECONDS)
            if token is None:
                continue
            try:
                meta_key = _key(_META_KEY, user_id, event_value, window_id)
                meta = _parse_meta(await client.get(meta_key))
                score = await client.zscore(_DUE_KEY, member)
                if score is None or meta.get("recipient"):
                    continue
                meta["recipient"] = recipient
                async with client.pipeline(transaction=True) as pipe:
                    pipe.set(meta_key, json.dumps(meta), ex=ttl)
                    pipe.zadd(_DUE_KEY, {member: min(float(score), now)}, xx=True)
                    await pipe.execute()
                pinned += 1
            finally:
                await _release_lock(client, lock_key, token)
    except Exception as exc:
        logger.warning(
            "security_notification_pin_failed", user_id=user_id, error_type=type(exc).__name__
        )
    return pinned


def _notice_kwargs(
    user_id: str,
    *,
    request: Request | Any,
    ip: str | None,
    user_agent: str | None,
    key_name: str | None,
    client_id: str | None,
    client_name: str | None,
    sign_in_method: str | None,
    actor_user_id: str | None,
    host_profile: str = DEFAULT_PROFILE_ID,
) -> dict[str, Any]:
    """Keyword arguments of :func:`notify_security_event` for one occurrence.

    The IP address and user agent describe the caller's connection. When the
    caller is not the recipient (``actor_user_id`` names someone else: an
    administrator acting on a member's credentials) they are dropped, taken
    from the request or passed explicitly alike (#1879): the member must not
    be shown another person's IP address and browser. The host profile is
    handed on only when it is an additional one.
    """
    if actor_user_id is not None and actor_user_id != user_id:
        ip = user_agent = None
    elif request is not None:
        client = getattr(request, "client", None)
        headers = getattr(request, "headers", None) or {}
        ip = ip or (getattr(client, "host", None) if client else None)
        user_agent = user_agent or headers.get("user-agent")
    return {
        "ip": ip,
        "user_agent": user_agent,
        "occurred_at": utcnow(),
        "key_name": key_name,
        "client_id": client_id,
        "client_name": client_name,
        "sign_in_method": sign_in_method,
        "actor_user_id": actor_user_id if actor_user_id != user_id else None,
        **({} if host_profile == DEFAULT_PROFILE_ID else {"host_profile": host_profile}),
    }


async def notify_security_event(
    user_id: str,
    event: SecurityEvent | str,
    *,
    ip: str | None,
    user_agent: str | None,
    occurred_at: datetime | None = None,
    key_name: str | None = None,
    client_id: str | None = None,
    client_name: str | None = None,
    sign_in_method: str | None = None,
    actor_user_id: str | None = None,
    host_profile: str = DEFAULT_PROFILE_ID,
    session_factory: Callable[[], AsyncSession] | None = None,
    email_service: EmailService | None = None,
) -> None:
    """Email the owner about one occurrence, or buffer it in an open window.

    Runs after the response; never raises. A send that definitely fails is
    handed to the flush job for its retries.

    Args:
        user_id: The account owner.
        event: What happened.
        ip: Client IP of the request that made the change.
        user_agent: Client user agent (untrusted).
        occurred_at: When it happened (naive UTC); defaults to now.
        key_name: API key name (untrusted).
        client_id: OAuth client whose registered name is shown.
        client_name: OAuth client name (untrusted), when already known.
        sign_in_method: The removed sign-in method.
        actor_user_id: The acting administrator, when not the owner.
        host_profile: The host profile the change was made on.
        session_factory: Override for tests; defaults to the app's factory.
        email_service: Override for tests; defaults to the configured one.
    """
    try:
        event = SecurityEvent(event)
        event_key = _event_key(event, host_profile)
        factory = session_factory or _get_session_factory()
        async with factory() as db:
            recipient = await resolve_deliverable_address(db, user_id)
            if recipient is None:
                logger.info(
                    "security_notification_skipped", user_id=user_id, security_event=event.value
                )
                return
            if client_id and not client_name:
                client_name = await _client_name(db, client_id)
            actor = await _actor_label(db, actor_user_id) if actor_user_id else None
            linked_accounts = (
                await _linked_account_count(db, user_id)
                if event == SecurityEvent.PASSWORD_RESET
                else 0
            )
        occurrence = SecurityOccurrence(
            occurred_at=format_occurred_at(occurred_at or utcnow()),
            ip=sanitize_ip(ip),
            user_agent=sanitize_display_text(user_agent, _USER_AGENT_MAX_CHARS),
            client_name=sanitize_display_text(client_name, _NAME_MAX_CHARS),
            key_name=sanitize_display_text(key_name, _NAME_MAX_CHARS),
            sign_in_method=sanitize_display_text(sign_in_method, _NAME_MAX_CHARS),
            actor=actor,
            linked_accounts=linked_accounts or None,
        )
        outcome, window_id = await _buffer_if_window_open(user_id, event_key, occurrence)
        if outcome == _BUFFERED:
            logger.info(
                "security_notification_buffered", user_id=user_id, security_event=event.value
            )
            return
        result = await _deliver(
            recipient, user_id, event_key, [occurrence], digest=False, email=email_service
        )
        if result == _FAILED:
            # A definite failure is retried by the flush job, like a digest.
            # When this notice opened the window, the window is closed first:
            # the next occurrence is then sent at once and not held for a
            # "follow-up" to an email that never arrived, and what was
            # buffered meanwhile is retried together with this occurrence. A
            # timed-out send may still arrive, so it keeps the window.
            occurrences, total = [occurrence], 1
            if outcome == _OPENED and window_id is not None:
                buffered, buffered_total = await _close_window(user_id, event_key, window_id)
                occurrences += buffered
                total += buffered_total
            await _park_for_retry(user_id, event_key, occurrences, total)
    except Exception as exc:
        # Type only: a driver error's text could echo the address.
        logger.error(
            "security_notification_failed",
            user_id=user_id,
            security_event=str(event),
            error_type=type(exc).__name__,
        )


def _event_key(event: SecurityEvent, host_profile: str) -> str:
    """The text that names ``event`` on ``host_profile`` in every key (#3412).

    The event alone on the default profile, ``<event>@<profile id>`` on another.
    """
    stored = stored_profile(host_profile)
    return event.value if stored is None else f"{event.value}{_PROFILE_MARK}{stored}"


def _split_event_key(event_key: str) -> tuple[SecurityEvent, str]:
    """The event and the host profile id of a text of :func:`_event_key`.

    Raises:
        ValueError: The text names no event. A profile that is not configured
            (any more) is no error.
    """
    name, _, profile = event_key.partition(_PROFILE_MARK)
    return SecurityEvent(name), profile or DEFAULT_PROFILE_ID


def _member(user_id: str, event: SecurityEvent | str, window_id: str) -> str:
    return _MEMBER_SEPARATOR.join((user_id, str(event), window_id))


def _parse_member(member: str) -> tuple[str, str, str]:
    """``(user_id, event, window_id)``; the user id may itself contain ``|``."""
    user_id, event_value, window_id = member.rsplit(_MEMBER_SEPARATOR, 2)
    return user_id, event_value, window_id


def _open_key(user_id: str, event: SecurityEvent | str) -> str:
    return _OPEN_KEY.format(user_id=user_id, event=str(event))


def _key(template: str, user_id: str, event: SecurityEvent | str, window_id: str) -> str:
    return template.format(user_id=user_id, event=str(event), window_id=window_id)


def _window_seconds() -> int:
    return get_settings().security_notification_window_seconds


# Outcomes of _buffer_if_window_open.
_OPENED = "opened"  # send now; this occurrence opened the window
_IMMEDIATE = "immediate"  # send now; an early occurrence of an open window
_BUFFERED = "buffered"  # the window's digest will list it
_SEND_NOW = "send_now"  # send now; no window is ours (Redis down, lost race)

# Outcomes of _deliver.
_SENT = "sent"
_FAILED = "failed"  # definite: the provider refused or raised
_UNCERTAIN = "uncertain"  # timed out; the call may still complete in its thread


# Optimistic transactions (WATCH / MULTI / EXEC) retried this many times on a
# conflict before giving up (a record then sends at once; a claim waits for
# the next run).
_TX_RETRIES = 5


async def _buffer_if_window_open(
    user_id: str, event: SecurityEvent | str, occurrence: SecurityOccurrence
) -> tuple[str, str | None]:
    """Decide how ``occurrence`` is sent and record it — atomically.

    One optimistic transaction watches only the (user, event)'s open-window
    pointer, whose value is ``"<window id>:<deadline>:<sent at once>"``.
    Without a pointer naming a window whose deadline has not passed (none, an
    unreadable one, an expired window) a new window is opened. In an open
    window the first ``_IMMEDIATE_PER_WINDOW`` occurrences are sent at once
    (the pointer counts them); later ones are buffered, and the first of
    those adds the window's due entry — a window nobody repeats in leaves
    nothing for the flush job and its pointer simply expires. Every
    transition that ends a window (claim, close, expiry) deletes the pointer
    in its own MULTI when it names that window, so this WATCH fires on it. An
    expired window keeps its own due entry and buffer, so its digest still
    goes out on its own.

    Returns:
        ``(outcome, window_id)``: ``_OPENED`` when this occurrence opened the
        window and ``_IMMEDIATE`` when it is an early occurrence of an open
        one (send it now either way); ``_BUFFERED`` when the digest will list
        it; ``_SEND_NOW`` (no window id) when it must be sent now without a
        window — Redis is unavailable or the transaction kept conflicting
        (fail open to notifying).
    """
    open_key = _open_key(user_id, event)
    try:
        client = get_redis_client()
        ttl = _buffer_ttl()
        payload = occurrence.to_json()
        for _ in range(_TX_RETRIES):
            try:
                async with client.pipeline(transaction=True) as pipe:
                    # Only this (user, event)'s pointer is watched: other
                    # users' windows never force a retry. Claim / close /
                    # expiry rewrite the pointer inside their own MULTI when it
                    # names their window, which fires this WATCH.
                    await pipe.watch(open_key)
                    parsed = _parse_pointer(await pipe.get(open_key))
                    now = _now_score()
                    pipe.multi()
                    if parsed is not None and parsed[1] > now:
                        window_id, deadline, sent = parsed
                        if sent < _IMMEDIATE_PER_WINDOW:
                            pipe.set(
                                open_key,
                                _pointer_value(window_id, deadline, sent + 1),
                                keepttl=True,
                            )
                            await pipe.execute()
                            return _IMMEDIATE, window_id
                        buffer_key = _key(_BUFFER_KEY, user_id, event, window_id)
                        count_key = _key(_COUNT_KEY, user_id, event, window_id)
                        pipe.rpush(buffer_key, payload)
                        # Keep the first occurrences only; the counter keeps the
                        # total, so a burst cannot grow the list without bound.
                        pipe.ltrim(buffer_key, 0, _DIGEST_MAX_OCCURRENCES - 1)
                        pipe.incr(count_key)
                        pipe.expire(buffer_key, ttl)
                        pipe.expire(count_key, ttl)
                        pipe.zadd(_DUE_KEY, {_member(user_id, event, window_id): deadline}, nx=True)
                        await pipe.execute()
                        return _BUFFERED, window_id
                    new_id = uuid.uuid4().hex
                    deadline = now + _window_seconds()
                    pipe.set(open_key, _pointer_value(new_id, deadline), ex=_pointer_ttl())
                    await pipe.execute()
                    return _OPENED, new_id
            except WatchError:
                continue
        logger.warning(
            "security_notification_record_contended", user_id=user_id, security_event=str(event)
        )
        return _SEND_NOW, None
    except Exception as exc:
        logger.warning(
            "security_notification_redis_unavailable",
            user_id=user_id,
            security_event=str(event),
            error_type=type(exc).__name__,
        )
        return _SEND_NOW, None


async def _park_for_retry(
    user_id: str,
    event: SecurityEvent | str,
    occurrences: list[SecurityOccurrence],
    total: int,
    *,
    recipient: str | None = None,
) -> None:
    """Hand a notice whose immediate send definitely failed to the flush job.

    The occurrences go under a window id of their own (claim keys, no
    pointer), marked ``initial`` so the retry is worded as a notice and not as
    a follow-up, with the failed send counted as the first attempt and a due
    entry one retry delay from now. Never raises: when Redis is unavailable
    too, the notice is lost and that is logged.

    Args:
        user_id: The account owner.
        event: What happened.
        occurrences: What the notice lists.
        total: How many occurrences it covers.
        recipient: The address to pin (the account's previous address for an
            email change); by default the retry resolves it again.
    """
    window_id = uuid.uuid4().hex
    try:
        client = get_redis_client()
        ttl = _buffer_ttl()
        claim_buffer = _key(_CLAIM_BUFFER_KEY, user_id, event, window_id)
        meta: dict[str, Any] = {"initial": True}
        if recipient:
            meta["recipient"] = recipient
        async with client.pipeline(transaction=True) as pipe:
            pipe.rpush(claim_buffer, *(o.to_json() for o in occurrences[:_DIGEST_MAX_OCCURRENCES]))
            pipe.expire(claim_buffer, ttl)
            pipe.set(_key(_CLAIM_COUNT_KEY, user_id, event, window_id), total, ex=ttl)
            pipe.set(_key(_ATTEMPTS_KEY, user_id, event, window_id), 1, ex=ttl)
            pipe.set(_key(_META_KEY, user_id, event, window_id), json.dumps(meta), ex=ttl)
            pipe.zadd(
                _DUE_KEY,
                {_member(user_id, event, window_id): _now_score() + _DIGEST_RETRY_DELAY_SECONDS},
            )
            await pipe.execute()
        logger.warning(
            "security_notification_retry_scheduled",
            user_id=user_id,
            security_event=str(event),
            occurrences=total,
        )
    except Exception as exc:
        logger.error(
            "security_notification_retry_unavailable",
            user_id=user_id,
            security_event=str(event),
            error_type=type(exc).__name__,
        )


async def _claim_window(
    client: Any, user_id: str, event_value: str, window_id: str, *, now: float
) -> bool:
    """Claim a due window for its flush — one optimistic transaction.

    Removes the due entry, releases the open-window pointer if it still names
    this window, and moves the buffer and counter under the claim keys
    (renamed, or appended to a claim left by a failed earlier attempt). The
    buffer is watched, so no occurrence can slip in between the read and the
    move.

    Only a window whose due score is still ``<= now`` is claimed: a window
    re-queued with a later retry time since this run listed it is left alone.
    The window's lock is held throughout instead of watching the shared due
    set, so notices of other accounts never force a retry.

    Returns:
        True when this caller claimed it; False when the lock is held
        elsewhere or the due entry is gone (another process claimed it), not
        due yet (re-queued meanwhile), or the transaction kept conflicting
        (the entry stays for the next run).
    """
    member = _member(user_id, event_value, window_id)
    open_key = _open_key(user_id, event_value)
    buffer_key = _key(_BUFFER_KEY, user_id, event_value, window_id)
    count_key = _key(_COUNT_KEY, user_id, event_value, window_id)
    claim_buffer = _key(_CLAIM_BUFFER_KEY, user_id, event_value, window_id)
    claim_count = _key(_CLAIM_COUNT_KEY, user_id, event_value, window_id)
    ttl = _buffer_ttl()
    lock_key = _key(_LOCK_KEY, user_id, event_value, window_id)
    token = await acquire_lock(client, lock_key, _LOCK_SECONDS)
    if token is None:
        return False
    try:
        return await _claim_locked(
            client,
            member,
            open_key=open_key,
            buffer_key=buffer_key,
            count_key=count_key,
            claim_buffer=claim_buffer,
            claim_count=claim_count,
            window_id=window_id,
            ttl=ttl,
            now=now,
            user_id=user_id,
            event_value=event_value,
        )
    finally:
        await _release_lock(client, lock_key, token)


async def _claim_locked(
    client: Any,
    member: str,
    *,
    open_key: str,
    buffer_key: str,
    count_key: str,
    claim_buffer: str,
    claim_count: str,
    window_id: str,
    ttl: int,
    now: float,
    user_id: str,
    event_value: str,
) -> bool:
    """The claim transaction of :func:`_claim_window`, run under the window lock."""
    for _ in range(_TX_RETRIES):
        try:
            async with client.pipeline(transaction=True) as pipe:
                await pipe.watch(open_key, buffer_key, count_key, claim_buffer)
                score = await pipe.zscore(_DUE_KEY, member)
                if score is None or score > now:
                    return False
                pointer = _parse_pointer(await pipe.get(open_key))
                items = await pipe.lrange(buffer_key, 0, -1)
                total = max(int(await pipe.get(count_key) or 0), len(items))
                pipe.multi()
                pipe.zrem(_DUE_KEY, member)
                if pointer is not None and pointer[0] == window_id:
                    pipe.delete(open_key)
                if items:
                    pipe.rpush(claim_buffer, *items)
                    pipe.ltrim(claim_buffer, 0, _DIGEST_MAX_OCCURRENCES - 1)
                    pipe.expire(claim_buffer, ttl)
                if total:
                    # Carried even without items (they may have expired), so
                    # the digest can still say how many there were.
                    pipe.incrby(claim_count, total)
                    pipe.expire(claim_count, ttl)
                pipe.delete(buffer_key, count_key)
                await pipe.execute()
                return True
        except WatchError:
            continue
    logger.warning(
        "security_notification_claim_contended", user_id=user_id, security_event=event_value
    )
    return False


async def _release_lock(client: Any, lock_key: str, token: str) -> None:
    """Release a window lock if this caller still holds it; best effort.

    On failure the lock expires after ``_LOCK_SECONDS`` and the window waits
    for a later run.
    """
    try:
        await release_lock(client, lock_key, token)
    except Exception as exc:
        logger.warning("security_notification_unlock_failed", error_type=type(exc).__name__)


async def _close_window(
    user_id: str, event: SecurityEvent | str, window_id: str
) -> tuple[list[SecurityOccurrence], int]:
    """Close a window whose opening notice failed — one transaction; never raises.

    Removes the due entry, releases the pointer if it still names this
    window, and reads and deletes the buffer and its counter together, so a
    transient failure cannot strand the pointer. The occurrences buffered
    meanwhile are returned so the caller retries them with the failed notice
    rather than as a follow-up to an email the owner never got.

    Returns:
        The buffered occurrences and their total (``[], 0`` when none or on
        a Redis failure).
    """
    member = _member(user_id, event, window_id)
    open_key = _open_key(user_id, event)
    buffer_key = _key(_BUFFER_KEY, user_id, event, window_id)
    count_key = _key(_COUNT_KEY, user_id, event, window_id)
    try:
        client = get_redis_client()
        for _ in range(_TX_RETRIES):
            try:
                async with client.pipeline(transaction=True) as pipe:
                    await pipe.watch(open_key, buffer_key, count_key)
                    pointer = _parse_pointer(await pipe.get(open_key))
                    raw_items = await pipe.lrange(buffer_key, 0, -1)
                    raw_total = await pipe.get(count_key)
                    pipe.multi()
                    pipe.zrem(_DUE_KEY, member)
                    if pointer is not None and pointer[0] == window_id:
                        pipe.delete(open_key)
                    pipe.delete(buffer_key, count_key)
                    await pipe.execute()
                break
            except WatchError:
                continue
        else:
            raise RuntimeError("close_window_contended")
        logger.info(
            "security_notification_window_closed", user_id=user_id, security_event=str(event)
        )
        occurrences: list[SecurityOccurrence] = []
        for raw in raw_items or []:
            try:
                occurrences.append(SecurityOccurrence.from_json(raw))
            except (ValueError, TypeError):
                logger.warning("security_notification_bad_buffer_item", security_event=str(event))
        return occurrences, max(int(raw_total or 0), len(occurrences))
    except Exception as exc:
        logger.warning(
            "security_notification_window_close_failed",
            user_id=user_id,
            security_event=str(event),
            error_type=type(exc).__name__,
        )
        return [], 0


async def purge_user_notification_state(user_id: str) -> int:
    """Delete every security-notice key of ``user_id`` (account erasure).

    Removes the user's due entries, open-window pointers and every per-window
    buffer, counter, claim, attempts, meta and lock key, with one ``ZSCAN`` of the
    due set and one ``SCAN`` of the keyspace. Keys are matched exactly (the
    window id is the last segment), so another user whose id shares a prefix
    is never touched. The keys of an additional host profile are recognized by
    their form, not by the settings: its entry may be gone. Never raises.

    Args:
        user_id: The erased account's ``users.user_id``.

    Returns:
        Number of Redis entries removed (due members plus keys).
    """
    removed = 0
    try:
        client = get_redis_client()
        members = await _user_due_members(client, user_id)
        if members:
            removed += int(await client.zrem(_DUE_KEY, *members))

        # One keyspace pass: every key of the user has ":<user_id>:" after its
        # type; the exact per-window prefixes are then checked locally.
        keys: set[str] = {_open_key(user_id, event) for event in SecurityEvent}
        window_prefixes = tuple(
            _key(template, user_id, event, "")
            for event in SecurityEvent
            for template in (*_WINDOW_KEY_TEMPLATES, _LOCK_KEY)
        )
        match = f"security_notify:*:{_glob_escape(user_id)}:*"
        async for raw_key in client.scan_iter(match=match, count=1000):
            key = cast(str, raw_key)
            for prefix in window_prefixes:
                if key.startswith(prefix) and _WINDOW_ID_RE.fullmatch(key[len(prefix) :]):
                    keys.add(key)
                    break
            else:
                if _is_profile_key(key, user_id):
                    keys.add(key)
        if keys:
            removed += int(await client.delete(*keys))
    except Exception as exc:
        logger.warning(
            "security_notification_purge_failed", user_id=user_id, error_type=type(exc).__name__
        )
    return removed


# The end of a key of an additional host profile (:func:`_event_key`), and of one that
# is per window. The profile id has the form ``HOST_PROFILES`` accepts.
_PROFILE_EVENT_RE = re.compile(
    rf"(?:{'|'.join(event.value for event in SecurityEvent)})"
    rf"{_PROFILE_MARK}[a-z0-9][a-z0-9._-]{{0,63}}"
)
_PROFILE_WINDOW_RE = re.compile(rf"{_PROFILE_EVENT_RE.pattern}:[0-9a-f]{{32}}")


def _is_profile_key(key: str, user_id: str) -> bool:
    """Whether ``key`` is a notice key of ``user_id`` on an additional host profile."""
    for template, form in (
        (_OPEN_KEY, _PROFILE_EVENT_RE),
        *((template, _PROFILE_WINDOW_RE) for template in (*_WINDOW_KEY_TEMPLATES, _LOCK_KEY)),
    ):
        prefix = template.partition("{event}")[0].format(user_id=user_id)
        if key.startswith(prefix) and form.fullmatch(key, len(prefix)):
            return True
    return False


async def _user_due_members(client: Any, user_id: str) -> list[str]:
    """The due-set members of ``user_id`` (one ``ZSCAN``; exact user match)."""
    prefix = f"{user_id}{_MEMBER_SEPARATOR}"
    members: list[str] = []
    async for raw_member, _score in client.zscan_iter(_DUE_KEY):
        member = cast(str, raw_member)
        if not member.startswith(prefix):
            continue
        try:
            if _parse_member(member)[0] == user_id:
                members.append(member)
        except ValueError:
            continue
    return members


def _parse_meta(raw: object) -> dict[str, Any]:
    """A window's meta (``_META_KEY``); empty when absent or unreadable."""
    if not isinstance(raw, str):
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


_WINDOW_ID_RE = re.compile(r"[0-9a-f]{32}")


def _glob_escape(text: str) -> str:
    """Escape Redis glob metacharacters so ``text`` matches literally."""
    return re.sub(r"([*?\[\]\\])", r"\\\1", text)


def _buffer_ttl() -> int:
    """TTL of pointers, buffers, counters and claims.

    A window's keys are written up to one window before its deadline, and a
    window counts as stale only ``_STATE_RETENTION_SECONDS`` after that
    deadline. The TTL covers both plus an hour of retry backoff, so a
    pending repeat never expires before the stale sweep reports it.
    """
    return _STATE_RETENTION_SECONDS + _window_seconds() + 60 * 60


def _pointer_ttl() -> int:
    """TTL of an open-window pointer: the window plus a minute of slack.

    A pointer past its deadline is ignored anyway; the TTL only removes the
    pointers of windows that never got a due entry.
    """
    return _window_seconds() + 60


def _pointer_value(window_id: str, deadline: float, sent: int = 1) -> str:
    """The open-window pointer: ``"<window id>:<deadline epoch seconds>:<sent at once>"``."""
    return f"{window_id}:{deadline!r}:{sent}"


def _parse_pointer(raw: object) -> tuple[str, float, int] | None:
    """``(window id, deadline, notices sent at once)``, or None when absent or unreadable."""
    if not isinstance(raw, str):
        return None
    window_id, _, rest = raw.partition(":")
    if not _WINDOW_ID_RE.fullmatch(window_id):
        return None
    deadline, _, sent = rest.partition(":")
    try:
        return window_id, float(deadline), int(sent)
    except ValueError:
        return None


def _now_score() -> float:
    """Current time as epoch seconds (the sorted set's score unit).

    ``utcnow()`` is naive UTC and ``timestamp()`` on a naive value assumes
    local time, so the zone is attached first.
    """
    return utcnow().replace(tzinfo=UTC).timestamp()


def _monotonic() -> float:
    """Clock for the flush time budget (patched in tests)."""
    return time.monotonic()


async def _deliver(
    recipient: str,
    user_id: str,
    event: SecurityEvent | str,
    occurrences: list[SecurityOccurrence],
    *,
    digest: bool,
    email: EmailService | None,
    total: int | None = None,
) -> str:
    """Send one notice; log (never raise) on failure.

    The provider bounds its own connect and read (well under
    ``_EMAIL_TIMEOUT_SECONDS``) and tells them apart, so an unreachable
    provider is a definite failure and only a lost answer is uncertain. The
    ``wait_for`` here is the backstop for a provider that does neither.

    ``event`` may be an event key (:func:`_event_key`): the notice of an additional
    host profile links to its ``base_url`` and carries its name (#3412). When its
    entry was removed meanwhile, the notice goes out as the default one.

    Returns:
        ``_SENT``; ``_FAILED`` when the provider returned False or raised;
        ``_UNCERTAIN`` when the provider raised ``TimeoutError`` (its answer
        never came) or the backstop fired — ``wait_for`` cancels the
        coroutine but not a provider call running in a thread, so the email
        may still go out and must not be retried.
    """
    service = email or get_email_service()
    name, host_profile = _split_event_key(str(event))
    page_url = profile_url()
    named: dict[str, Any] = {}
    entry = profile_entry(host_profile)
    service_name = profile_display_name(host_profile)
    if entry is not None and service_name is not None:
        page_url = entry.base_url
        named["service_name"] = service_name
    try:
        sent = await asyncio.wait_for(
            service.send_security_notification(
                to_email=recipient,
                event=name.value,
                occurrences=occurrences,
                digest=digest,
                window_minutes=max(1, _window_seconds() // 60),
                profile_page_url=page_url,
                total=total if total is not None else len(occurrences),
                **named,
            ),
            timeout=_EMAIL_TIMEOUT_SECONDS,
        )
    except TimeoutError:
        logger.warning(
            "security_notification_send_uncertain",
            user_id=user_id,
            security_event=str(event),
            digest=digest,
        )
        return _UNCERTAIN
    except Exception as exc:
        logger.error(
            "security_notification_send_failed",
            user_id=user_id,
            security_event=str(event),
            error_type=type(exc).__name__,
        )
        return _FAILED
    if not sent:
        logger.error(
            "security_notification_send_failed",
            user_id=user_id,
            security_event=str(event),
            error_type="send_returned_false",
        )
        return _FAILED
    logger.info(
        "security_notification_sent",
        user_id=user_id,
        security_event=str(event),
        occurrences=len(occurrences),
        digest=digest,
    )
    return _SENT


async def flush_due_security_notifications(
    *,
    now_score: float | None = None,
    session_factory: Callable[[], AsyncSession] | None = None,
    email_service: EmailService | None = None,
) -> int:
    """Close every due window and send its digest (the every-minute job).

    Each window is claimed under its lock in one optimistic transaction
    (:func:`_claim_window`: the due entry removed, the pointer released, the
    buffer moved to the claim keys); only the caller that holds the lock and
    removed the entry goes on, so concurrent runs in several processes send
    each digest once. Entries older than ``_STATE_RETENTION_SECONDS`` are left
    to the stale sweep. The claim keys
    are deleted once the digest is done (best effort: a Redis error then only
    leaves them to expire). A definite
    failure — the send, the recipient lookup, or Redis after the claim —
    re-queues the window ``_DIGEST_RETRY_DELAY_SECONDS`` × attempts later;
    after ``_DIGEST_MAX_ATTEMPTS`` of them the digest is logged and dropped.
    A timed-out send counts as sent. A window with nothing buffered sends
    nothing. A run claims at most ``_FLUSH_BATCH`` windows and stops claiming
    after ``_FLUSH_TIME_BUDGET_SECONDS``. Never raises.

    Args:
        now_score: Current epoch seconds (tests pin it).
        session_factory: Override for tests; defaults to the app's factory.
        email_service: Override for tests; defaults to the configured one.

    Returns:
        Number of digests sent.
    """
    now = now_score if now_score is not None else _now_score()
    try:
        client = get_redis_client()
        await _expire_stale_windows(client, now=now)
        # Entries past the retention are the sweep's (a backlog larger than
        # its batch waits for the next run, and is still reported as expired).
        due = await client.zrangebyscore(
            _DUE_KEY, now - _STATE_RETENTION_SECONDS, now, start=0, num=_FLUSH_BATCH
        )
    except Exception as exc:
        logger.warning("security_notification_flush_unavailable", error_type=type(exc).__name__)
        return 0

    started = _monotonic()
    sent = 0
    for index, raw_member in enumerate(due):
        if _monotonic() - started > _FLUSH_TIME_BUDGET_SECONDS:
            logger.warning(
                "security_notification_flush_budget_exhausted", deferred=len(due) - index
            )
            break
        member = cast(str, raw_member)
        try:
            user_id, event_value, window_id = _parse_member(member)
        except ValueError:
            # Best effort: an entry that stays is read (and dropped) again by
            # the next run, and by the stale sweep after the retention.
            try:
                await client.zrem(_DUE_KEY, member)
            except Exception as exc:
                logger.warning(
                    "security_notification_due_entry_discard_failed",
                    error_type=type(exc).__name__,
                )
            continue
        try:
            if not await _claim_window(client, user_id, event_value, window_id, now=now):
                continue  # claimed by another process (or contended: next run)
        except Exception as exc:
            logger.error(
                "security_notification_flush_failed",
                user_id=user_id,
                security_event=event_value,
                error_type=type(exc).__name__,
            )
            continue
        try:
            if await _flush_window(
                client,
                user_id,
                event_value,
                window_id,
                now=now,
                session_factory=session_factory,
                email_service=email_service,
            ):
                sent += 1
        except Exception as exc:
            # Claimed but not finished (Redis failed mid-flush): without a due
            # entry nothing would ever retry it, so re-queue it.
            logger.error(
                "security_notification_flush_failed",
                user_id=user_id,
                security_event=event_value,
                error_type=type(exc).__name__,
            )
            try:
                await _retry_window(client, user_id, event_value, window_id, now=now)
            except Exception as retry_exc:
                logger.error(
                    "security_notification_requeue_failed",
                    user_id=user_id,
                    security_event=event_value,
                    error_type=type(retry_exc).__name__,
                )
    return sent


async def _expire_stale_windows(client: Any, *, now: float) -> None:
    """Drop due entries older than ``_STATE_RETENTION_SECONDS``, loudly.

    Their buffers have expired by then; the entry would otherwise sit in the
    due set forever. Each goes with its pointer (when it still names it) and
    its keys; a warning records the loss.

    The window's lock is taken (as a claim does) and the entry's score
    re-read under it: a replica that claimed the window after the range read
    (its claim removes the entry and holds the buffer in the claim keys) or
    re-queued it must keep those keys. A held lock or a conflict leaves the
    entry to the next run.
    """
    cutoff = now - _STATE_RETENTION_SECONDS
    stale = await client.zrangebyscore(_DUE_KEY, "-inf", f"({cutoff}", start=0, num=_FLUSH_BATCH)
    for raw_member in stale:
        member = cast(str, raw_member)
        try:
            user_id, event_value, window_id = _parse_member(member)
        except ValueError:
            await client.zrem(_DUE_KEY, member)
            continue
        open_key = _open_key(user_id, event_value)
        lock_key = _key(_LOCK_KEY, user_id, event_value, window_id)
        token = await acquire_lock(client, lock_key, _LOCK_SECONDS)
        if token is None:
            continue  # a claim is in progress
        try:
            async with client.pipeline(transaction=True) as pipe:
                await pipe.watch(open_key)
                pointer = _parse_pointer(await pipe.get(open_key))
                score = await pipe.zscore(_DUE_KEY, member)
                if score is None or float(score) >= cutoff:
                    await pipe.unwatch()
                    continue  # claimed or re-queued since the range read
                pipe.multi()
                pipe.zrem(_DUE_KEY, member)
                if pointer is not None and pointer[0] == window_id:
                    pipe.delete(open_key)
                pipe.delete(
                    *(
                        _key(template, user_id, event_value, window_id)
                        for template in _WINDOW_KEY_TEMPLATES
                    )
                )
                await pipe.execute()
        except WatchError:
            continue  # the next run tries again
        finally:
            await _release_lock(client, lock_key, token)
        logger.warning(
            "security_notification_window_expired",
            user_id=user_id,
            security_event=event_value,
        )


async def _flush_window(
    client: Any,
    user_id: str,
    event_value: str,
    window_id: str,
    *,
    now: float,
    session_factory: Callable[[], AsyncSession] | None,
    email_service: EmailService | None,
) -> bool:
    """Send the email of one claimed window; True when it was sent.

    Normally a digest to the address resolved now. The window's meta changes
    that: ``initial`` words it as a first notice (a retry of one whose
    immediate send failed) and ``recipient`` pins the address.
    """
    claim_buffer = _key(_CLAIM_BUFFER_KEY, user_id, event_value, window_id)
    claim_count = _key(_CLAIM_COUNT_KEY, user_id, event_value, window_id)
    attempts_key = _key(_ATTEMPTS_KEY, user_id, event_value, window_id)
    meta_key = _key(_META_KEY, user_id, event_value, window_id)

    raw_items = await client.lrange(claim_buffer, 0, -1)
    raw_total = await client.get(claim_count)
    if not raw_items and not int(raw_total or 0):
        await client.delete(claim_buffer, claim_count, attempts_key, meta_key)
        return False
    meta = _parse_meta(await client.get(meta_key))

    occurrences: list[SecurityOccurrence] = []
    for raw in raw_items:
        try:
            occurrences.append(SecurityOccurrence.from_json(raw))
        except (ValueError, TypeError):
            logger.warning("security_notification_bad_buffer_item", security_event=event_value)
    # Occurrences whose details are gone (expired buffer, unreadable items)
    # are still reported by number in the digest, never dropped silently.
    total = max(int(raw_total or 0), len(raw_items))

    _split_event_key(event_value)  # raises for an unknown event, before anything is sent
    pinned = meta.get("recipient")
    recipient: str | None
    if isinstance(pinned, str) and pinned:
        recipient = pinned
    else:
        try:
            factory = session_factory or _get_session_factory()
            async with factory() as db:
                recipient = await resolve_deliverable_address(db, user_id)
        except Exception as exc:
            logger.error(
                "security_notification_flush_failed",
                user_id=user_id,
                security_event=event_value,
                error_type=type(exc).__name__,
            )
            await _retry_window(client, user_id, event_value, window_id, now=now, total=total)
            return False
    if recipient is None:
        logger.info("security_notification_skipped", user_id=user_id, security_event=event_value)
        await client.delete(claim_buffer, claim_count, attempts_key, meta_key)
        return False

    result = await _deliver(
        recipient,
        user_id,
        event_value,
        occurrences,
        digest=not meta.get("initial"),
        email=email_service,
        total=total,
    )
    if result == _FAILED:
        await _retry_window(client, user_id, event_value, window_id, now=now, total=total)
        return False
    # Sent, or uncertain (a timed-out send may still arrive): never resend.
    # The cleanup is best effort — a Redis error here must not re-queue a
    # digest that went out; the claim keys then expire with their TTL.
    try:
        await client.delete(claim_buffer, claim_count, attempts_key, meta_key)
    except Exception as exc:
        logger.warning(
            "security_notification_cleanup_failed",
            user_id=user_id,
            security_event=event_value,
            error_type=type(exc).__name__,
        )
    return result == _SENT


async def _retry_window(
    client: Any,
    user_id: str,
    event_value: str,
    window_id: str,
    *,
    now: float,
    total: int | None = None,
) -> None:
    """Re-queue a claimed window after a definite failure, or drop it at the bound.

    The claim (and any buffer) stays under the window's keys; the next flush
    of the re-added due entry picks them up.
    """
    claim_buffer = _key(_CLAIM_BUFFER_KEY, user_id, event_value, window_id)
    claim_count = _key(_CLAIM_COUNT_KEY, user_id, event_value, window_id)
    attempts_key = _key(_ATTEMPTS_KEY, user_id, event_value, window_id)
    ttl = _buffer_ttl()
    attempts = int(await client.incr(attempts_key))
    await client.expire(attempts_key, ttl)
    if attempts >= _DIGEST_MAX_ATTEMPTS:
        logger.error(
            "security_notification_digest_dropped",
            user_id=user_id,
            security_event=event_value,
            attempts=attempts,
            occurrences=total,
        )
        await client.delete(
            *(_key(template, user_id, event_value, window_id) for template in _WINDOW_KEY_TEMPLATES)
        )
        return
    await client.expire(claim_buffer, ttl)
    await client.expire(claim_count, ttl)
    await client.expire(_key(_META_KEY, user_id, event_value, window_id), ttl)
    await client.zadd(
        _DUE_KEY,
        {_member(user_id, event_value, window_id): now + _DIGEST_RETRY_DELAY_SECONDS * attempts},
        nx=True,
    )
    logger.warning(
        "security_notification_digest_requeued",
        user_id=user_id,
        security_event=event_value,
        attempts=attempts,
    )
