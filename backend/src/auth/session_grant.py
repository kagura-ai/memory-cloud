"""The grant a web session is written under (#3379).

Every write of a web session names what allowed it:
``SessionManager.create_session`` and ``add_account`` take a ``SessionGrant``,
the account and the host profile of the request (``auth/host_profile.py``),
and refuse to write a session for another one.

``decide_session_grant`` is the one function that issues a grant, and this
module the only one that constructs one; ``tests/auth/test_session_store_ratchet.py``
pins both. The decision has one outcome in this release: no rule exists, and
no host profile other than the default one can be enabled. It reads nothing
(no setting, no database, no Redis, no clock) and logs nothing.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class SessionGrant:
    """A web session may be written for ``user_id`` under ``host_profile``."""

    user_id: str
    host_profile: str


def decide_session_grant(user_id: str, *, host_profile: str) -> SessionGrant:
    """Decide whether a web session may be written for an account.

    Args:
        user_id: The account id, as the session identity will carry it.
        host_profile: The host profile id of the request
            (``auth.host_profile.request_profile_id``).

    Returns:
        The grant, always.
    """
    return SessionGrant(user_id, host_profile)
