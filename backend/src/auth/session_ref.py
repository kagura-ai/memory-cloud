"""A keyed, non-reversible id of a browser session for audit joins (#3165).

Memory access events for people store this value, never the session cookie,
so the rows of one browser session can be joined ("what did this session
read") without keeping anything that could sign a request. It is an HMAC of
the session id under ``AUDIT_HMAC_KEY``, cut to 128 bits. Rotating the key
breaks joins between refs from before and after the rotation.

Nothing is computed while access events for people are off.
"""

from __future__ import annotations

SESSION_REF_LEN = 32  # hex characters, 128 bits
_DOMAIN = "kagura-session-ref:v1:"


def session_ref_for(session_id: str | None) -> str | None:
    """The keyed ref of ``session_id``, or ``None`` when there is none to record.

    Args:
        session_id: The session cookie's value (the Redis session id).

    Returns:
        32 hex characters, or ``None`` when ``session_id`` is empty or access
        events for people are off (no HMAC is computed then).
    """
    if not session_id:
        return None
    from services.memory_access_event_writer import people_level

    if people_level() == "off":
        return None
    from config.settings import get_settings
    from utils.hashing import hmac_sha256_hex

    digest = hmac_sha256_hex(_DOMAIN + session_id, get_settings().audit_hmac_key)
    return digest[:SESSION_REF_LEN]
