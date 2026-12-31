"""The grant a web session is written under, and the decision behind it (#3379, #3388).

Every write of a web session names what allowed it:
``SessionManager.create_session`` and ``add_account`` take a ``SessionGrant``,
the account and the host profile of the request (``auth/host_profile.py``),
and refuse to write a session for another one.

This module is the one place that asks whether an account may use a host
profile (``auth.host_profile_access``) and the one place that builds a grant;
``tests/auth/test_session_store_ratchet.py`` pins both.

- ``require_profile_access``: the early decision of a path, before its first
  irreversible step.
- ``decide_session_grant``: the late decision, right before the session record
  is written. The grant is the decision: there is no grant without ``allow``.
- ``request_profile_access``: the decision on the active identity of a session,
  per request. The session middleware asks it and hands the outcome on
  (``hand_on_request_access``); the MCP endpoint's cookie sign-in, which runs
  behind the middleware, takes it from there (``handed_on_access``).
- ``profile_access``: the outcome itself, for a caller that answers in its own
  way.
- ``profile_access_sync``: the outcome for code that runs on a synchronous
  session (the refresh of an OAuth token, #3407, and the exchange of an
  authorization code, #3418).

``start`` is answered like ``refuse`` by every function that raises; the
password sign-in asks ``profile_access`` and answers it with a start ticket
(#3401). ``None`` as the account means "no account yet" (a sign-up) and is
passed by a sign-up path only.

While ``HOST_PROFILES`` lists no profile every function answers from the
settings alone: no database statement, no Redis command, no log line. A listed
profile, enabled or not, puts the decision in force: the account's access rows
are then read once per decision.
"""

from __future__ import annotations

from collections.abc import Mapping, MutableMapping
from dataclasses import dataclass, field
from typing import Any, Final

from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from auth.host_profile import configured_profiles
from auth.host_profile_access import AccessOutcome, host_profile_access, host_profile_access_sync
from utils.exceptions import HostProfileAccessRefusedError, HostProfileAccessUnavailableError

#: The routes a session whose active account may not use the profile still
#: reaches: the account list and the account switch (the way out).
PROFILE_GATE_EXEMPT: Final[frozenset[tuple[str, str]]] = frozenset(
    {("GET", "/api/v1/auth/accounts"), ("POST", "/api/v1/auth/accounts/switch")}
)


@dataclass(frozen=True)
class SessionGrant:
    """A web session may be written for ``user_id`` under ``host_profile``."""

    user_id: str
    host_profile: str


@dataclass(frozen=True)
class RequestAccess:
    """What the per-request decision said, and what it was asked for."""

    session_id: str = field(repr=False)
    account_id: str | None
    host_profile: str
    outcome: str


#: The key in the request state (the ASGI scope's ``state``) it is kept under.
_REQUEST_ACCESS: Final = "profile_access"


def profile_access_in_force() -> bool:
    """Whether ``HOST_PROFILES`` lists a profile, enabled or not. Settings only."""
    return bool(configured_profiles())


async def _outcome(user_id: str | None, profile_id: str, db: AsyncSession | None) -> AccessOutcome:
    """The reader's answer. The reader is looked up by its name in this module
    at each call: a test replaces ``auth.session_grant.host_profile_access``."""
    return await host_profile_access(user_id, profile_id, db=db)


def _raise_unless_allowed(outcome: AccessOutcome) -> None:
    if outcome == "allow":
        return
    if outcome == "unavailable":
        raise HostProfileAccessUnavailableError()
    # ``refuse`` and ``start``: a caller that acts on ``start`` asks ``profile_access``.
    raise HostProfileAccessRefusedError()


async def profile_access(
    user_id: str | None, *, host_profile: str, db: AsyncSession | None = None
) -> AccessOutcome:
    """Whether the account may use the host profile; never raises for an outcome.

    Args:
        user_id: The account; None for a new one (a sign-up, no account yet).
        host_profile: The host profile id of the request.
        db: The caller's session, when the read must see its pending rows or
            reuse its connection; the read then runs in a SAVEPOINT on it.

    Returns:
        ``allow``, ``start``, ``refuse`` or ``unavailable``.
    """
    return await _outcome(user_id, host_profile, db)


def profile_access_sync(user_id: str, *, host_profile: str, db: Session) -> AccessOutcome:
    """The sync form of :func:`profile_access` for an existing account (#3407).

    For code that runs in a worker thread on a synchronous session: the read
    runs in a SAVEPOINT on ``db``. The reader is looked up by its name in this
    module at each call.

    Returns:
        ``allow``, ``start``, ``refuse`` or ``unavailable``.
    """
    return host_profile_access_sync(user_id, host_profile, db=db)


async def require_profile_access(
    user_id: str | None, *, host_profile: str, db: AsyncSession | None = None
) -> None:
    """The early decision: return on ``allow``, raise otherwise.

    Raises:
        HostProfileAccessRefusedError: ``refuse`` or ``start`` (403 ``AUTH-315``).
        HostProfileAccessUnavailableError: the read failed (503 ``AUTH-304``).
    """
    _raise_unless_allowed(await _outcome(user_id, host_profile, db))


async def decide_session_grant(
    user_id: str, *, host_profile: str, db: AsyncSession | None = None
) -> SessionGrant:
    """The late decision: the grant a session of ``user_id`` is written under.

    An account id that is not a string is never a new account here: it is
    decided as an account without an id.

    Args:
        user_id: The account id, as the session identity will carry it.
        host_profile: The host profile id of the request
            (``auth.host_profile.request_profile_id``).
        db: As for ``profile_access``.

    Returns:
        The grant, when the outcome is ``allow``.

    Raises:
        HostProfileAccessRefusedError: ``refuse`` or ``start``.
        HostProfileAccessUnavailableError: the read failed.
    """
    account = user_id if isinstance(user_id, str) else ""
    _raise_unless_allowed(await _outcome(account, host_profile, db))
    return SessionGrant(user_id, host_profile)


def session_account_id(identity: Mapping[str, Any] | None) -> str | None:
    """The account id of a stored identity or a projected session, or None.

    ``user_id``, else ``sub``, when it is a non-empty string: the rule of
    ``auth.sign_in_policy.session_verdict``.
    """
    if identity is None:
        return None
    account_id = identity.get("user_id") or identity.get("sub")
    return account_id if isinstance(account_id, str) and account_id else None


async def request_profile_access(
    identity: Mapping[str, Any] | None, *, host_profile: str
) -> AccessOutcome:
    """The per-request decision on the active identity of a session.

    An identity without an account id is ``refuse`` while a profile is
    configured; it is never passed on as None, which would mean a new account.
    """
    account_id = session_account_id(identity)
    return await _outcome("" if account_id is None else account_id, host_profile, None)


def hand_on_request_access(scope: MutableMapping[str, Any], access: RequestAccess) -> None:
    """Keep the outcome of the per-request decision for the rest of the request."""
    scope.setdefault("state", {})[_REQUEST_ACCESS] = access


def handed_on_access(scope: Mapping[str, Any]) -> RequestAccess | None:
    """The outcome the session middleware kept on this request, or None.

    None when nothing was decided: no profile is listed, the request carried
    no live session, or no session middleware ran in front.
    """
    access = (scope.get("state") or {}).get(_REQUEST_ACCESS)
    return access if isinstance(access, RequestAccess) else None
