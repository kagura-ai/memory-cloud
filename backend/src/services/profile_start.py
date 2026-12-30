"""An account starts using an additional host profile by itself (#3401).

An account without an access row for an additional profile whose
``HOST_PROFILES`` entry sets ``self_start`` proves its identity with the
password sign-in (and its second step), gets a start ticket instead of a
session, and confirms. The confirmation writes the access rows and, when the
profile has a terms version, the acceptance of it.

The start ticket stands for the proven identity between the two. It is a
random value in a cookie of the browser that signed in; its record is kept in
Redis under a hash of the value for ten minutes and is taken once. The record
holds the account id, a digest of the account's security state
(``auth.roles.account_stamp``), the host profile, how and when the identity
was proven and when the ticket expires: no address and no password material.

No profile can be enabled in this release, so no deployment issues a ticket.
"""

from __future__ import annotations

import json
import re
import secrets
from collections.abc import Mapping
from dataclasses import asdict, dataclass, fields
from datetime import datetime, timedelta
from typing import Any, Final, Literal, get_args

from fastapi import Response

from auth.host_profile import profile_entry
from auth.roles import account_stamp
from auth.session import browser_cookie_attrs
from config.host_profiles import DEFAULT_PROFILE_ID
from db.redis import get_redis_client
from models.auth import User
from utils.datetime import utcnow
from utils.hashing import sha256_hex

PROFILE_START_COOKIE: Final = "kagura_profile_start"
#: The cookie's ``Path``: the browser sends it to the two routes only.
PROFILE_START_PATH: Final = "/api/v1/auth/profile-start"
#: Seconds a ticket is good for.
PROFILE_START_TTL: Final = 600
_RECORD_KEY = "profile_start:{digest}"
#: The form of ``secrets.token_urlsafe(32)``.
_VALUE_RE = re.compile(r"[A-Za-z0-9_-]{43}")

#: The proofs a ticket can stand for, as the sign-in records name them.
ProofMethod = Literal["password", "password_totp", "password_recovery_code"]
_ProofAmr = Literal["pwd", "pwd+mfa"]


@dataclass(frozen=True)
class StartTicket:
    """What a start ticket stands for.

    Attributes:
        user_id: The account that proved its identity.
        account_stamp: Its security state at that moment.
        host_profile: The additional profile the ticket was issued on.
        amr: How the identity was proven, as the session will say it.
        method: The same, as the sign-in record will say it.
        identity_proven_at: When (naive UTC).
        expires_at: When the ticket stops being good (naive UTC).
    """

    user_id: str
    account_stamp: str
    host_profile: str
    amr: _ProofAmr
    method: ProofMethod
    identity_proven_at: datetime
    expires_at: datetime

    def to_json(self) -> str:
        """The stored record: the field names, times as ISO strings."""
        return json.dumps(asdict(self), default=datetime.isoformat)

    @classmethod
    def from_json(cls, raw: object) -> StartTicket | None:
        """The ticket of a stored record; None for anything ``to_json`` did not write."""
        if not isinstance(raw, str | bytes):
            return None
        try:
            values = json.loads(raw)
        except ValueError:
            return None
        if not isinstance(values, dict) or set(values) != {field.name for field in fields(cls)}:
            return None
        if not all(isinstance(value, str) and value for value in values.values()):
            return None
        stored_on = values["host_profile"]
        if stored_on == DEFAULT_PROFILE_ID:
            return None
        if values["amr"] not in get_args(_ProofAmr) or values["method"] not in get_args(
            ProofMethod
        ):
            return None
        return cls._build(values, stored_on)

    @classmethod
    def _build(cls, values: Mapping[str, Any], host_profile: str) -> StartTicket | None:
        try:
            proven = datetime.fromisoformat(values["identity_proven_at"])
            expires = datetime.fromisoformat(values["expires_at"])
        except ValueError:
            return None
        if proven.tzinfo is not None or expires.tzinfo is not None:
            return None
        return cls(
            user_id=values["user_id"],
            account_stamp=values["account_stamp"],
            host_profile=host_profile,
            amr=values["amr"],
            method=values["method"],
            identity_proven_at=proven,
            expires_at=expires,
        )


def _record_key(value: str) -> str:
    return _RECORD_KEY.format(digest=sha256_hex(value))


def _live(raw: object) -> StartTicket | None:
    ticket = StartTicket.from_json(raw)
    return ticket if ticket is not None and ticket.expires_at > utcnow() else None


async def issue_start_ticket(
    user: User, *, amr: Literal["pwd", "pwd+mfa"], method: ProofMethod, host_profile: str
) -> str:
    """Store the ticket of a proven identity and return its cookie value.

    One ``SET`` with an expiry; a failure of the client propagates.

    Args:
        user: The account, as it was read for the proof.
        amr: How the identity was proven, for the session.
        method: The same, for the sign-in record.
        host_profile: The host profile of the request.

    Raises:
        ValueError: ``host_profile`` is not an enabled additional profile.
            Raised before anything is stored.
    """
    if profile_entry(host_profile) is None:
        raise ValueError("A start ticket needs an enabled additional host profile")
    now = utcnow()
    ticket = StartTicket(
        user_id=user.user_id,
        account_stamp=account_stamp(user),
        host_profile=host_profile,
        amr=amr,
        method=method,
        identity_proven_at=now,
        expires_at=now + timedelta(seconds=PROFILE_START_TTL),
    )
    value = secrets.token_urlsafe(32)
    await get_redis_client().set(_record_key(value), ticket.to_json(), ex=PROFILE_START_TTL)
    return value


async def read_start_ticket(value: str | None) -> StartTicket | None:
    """The ticket of a cookie value, or None. One ``GET``; nothing is consumed.

    A value without the form of a ticket is None without a command.
    """
    if value is None or _VALUE_RE.fullmatch(value) is None:
        return None
    return _live(await get_redis_client().get(_record_key(value)))


async def take_start_ticket(value: str | None) -> StartTicket | None:
    """The ticket of a cookie value, once. One ``GETDEL``: of two requests, one gets it."""
    if value is None or _VALUE_RE.fullmatch(value) is None:
        return None
    return _live(await get_redis_client().getdel(_record_key(value)))


def set_start_cookie(response: Response, value: str) -> None:
    """Hand the ticket to this browser: host-only, sent to the start routes only."""
    response.set_cookie(
        key=PROFILE_START_COOKIE,
        value=value,
        max_age=PROFILE_START_TTL,
        **{**browser_cookie_attrs(), "path": PROFILE_START_PATH},
    )


def clear_start_cookie(response: Response) -> None:
    """Remove the ticket's cookie: the name and path it was set with."""
    response.delete_cookie(
        PROFILE_START_COOKIE,
        path=PROFILE_START_PATH,
        secure=bool(browser_cookie_attrs()["secure"]),
        httponly=True,
        samesite="lax",
    )
