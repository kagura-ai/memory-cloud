"""The host profile a sign-in flow started on (#3388).

A flow that spans requests (a provider sign-in between its start and its
callback, a password sign-in waiting for its second step) keeps a record in
Redis. The profile of the request that started it is kept beside that record,
in a sub-key of its own, so the request that completes the flow can be
compared with it. The value of the existing record does not change.

- Only an additional profile is written; a missing sub-key is the default
  profile, and a value that is not a profile id matches nothing.
- The sub-key is written before the record it belongs to and lives
  ``FLOW_PROFILE_TTL_MARGIN`` seconds longer, so a live record never loses it.
- With no host profile configured no function here sends a Redis command.

The client is the session store's synchronous one. A Redis error is not
caught: it is the caller's, as for the record itself.
"""

from __future__ import annotations

from typing import Any, Final

from auth.host_profile import record_profile_id, stored_profile
from auth.session_grant import profile_access_in_force
from config.host_profiles import DEFAULT_PROFILE_ID

#: Beside ``oauth2_state:{state}``.
OAUTH_STATE_PROFILE_KEY: Final = "oauth2_state_profile:{state}"
#: Beside ``mfa_pending:{token}``.
MFA_PENDING_PROFILE_KEY: Final = "mfa_pending_profile:{token}"
#: How much longer than its record a profile sub-key lives, in seconds.
FLOW_PROFILE_TTL_MARGIN: Final = 60


def remember_flow_profile(redis: Any, key: str, ttl: int, *, host_profile: str) -> None:
    """Keep the profile a flow starts on. Call it before writing the flow's record.

    Args:
        redis: The session store's client.
        key: The formatted sub-key.
        ttl: The lifetime of the flow's record, in seconds.
        host_profile: The profile of the request. Nothing is sent for the
            default profile.

    Raises:
        ValueError: ``host_profile`` is not a non-empty string.
    """
    stored = stored_profile(host_profile)
    if stored is not None:
        redis.setex(key, ttl + FLOW_PROFILE_TTL_MARGIN, stored)


def flow_profile(redis: Any, key: str) -> str:
    """The profile the flow started on.

    ``default`` without a command while no profile is configured. Otherwise
    one ``GET``: a missing value is ``default``; a value that is not a string
    gives the empty string, which equals no profile.
    """
    if not profile_access_in_force():
        return DEFAULT_PROFILE_ID
    return record_profile_id(redis.get(key))


def flow_profile_matches(redis: Any, key: str, *, host_profile: str) -> bool:
    """Whether the flow started on ``host_profile``."""
    return flow_profile(redis, key) == host_profile


def forget_flow_profile(redis: Any, key: str) -> None:
    """Delete the sub-key. No command while no profile is configured."""
    if profile_access_in_force():
        redis.delete(key)
