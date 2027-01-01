"""CSRF token for the OAuth consent form (#2199).

The token is a keyed hash of the browser session id: the consent page renders
it in both forms and the consent POST recomputes it from the session cookie.
Nothing is stored, every tab of one session shares the token, and a new
sign-in (a new session id) invalidates an open consent page. A cross-site page
cannot compute it, since the session id lives in an HttpOnly cookie and the
key is a server secret (``Settings.audit_hmac_key``, domain-separated by the
prefix below, as for the known-device cookie hash).

That is the form of the default host profile. The page of an additional one
carries a second form (#3413): ``p1.<time the page was opened>.<keyed hash>``.
The hash covers that time and all the page rests on (:class:`ConsentState`): the
session, the account, the profile, the client and its state, and the request
parameters. It is stateless as well. A page can be answered while all of these
are as it showed them and for at most :data:`CONSENT_PAGE_MAX_AGE_SECONDS`.
The two forms have key prefixes of their own and never pass as each other.
"""

from __future__ import annotations

import hmac
import json
import re
from collections.abc import Iterable
from dataclasses import astuple, dataclass
from datetime import UTC
from typing import Final

from config.settings import get_settings
from utils.datetime import utcnow
from utils.hashing import hmac_sha256_hex, sha256_hex

_PREFIX = "oauth-consent-csrf:v1:"

_STATE_PREFIX = "oauth-consent-state:v1:"
_STATE_FORM = re.compile(r"p1\.([1-9][0-9]{0,11})\.([0-9a-f]{64})")

#: How long a consent page of an additional host profile can be answered.
CONSENT_PAGE_MAX_AGE_SECONDS: Final = 1800


def consent_csrf_token(session_id: str) -> str:
    """Return the consent form's CSRF token for ``session_id``.

    Args:
        session_id: The browser session id (the session cookie's value).

    Returns:
        64-character lowercase hex digest.
    """
    return hmac_sha256_hex(_PREFIX + session_id, get_settings().audit_hmac_key)


def consent_csrf_valid(session_id: object, presented: object) -> bool:
    """Whether ``presented`` is the consent CSRF token of ``session_id``.

    Type-strict and fail-closed: anything but two non-empty strings is
    invalid, so a missing value (or a test double) never reaches the HMAC.

    Args:
        session_id: The browser session id of the consenting request.
        presented: The ``csrf_token`` field of the consent form.

    Returns:
        True only when the token matches, compared in constant time.
    """
    if not isinstance(session_id, str) or not session_id:
        return False
    if not isinstance(presented, str) or not presented:
        return False
    expected = consent_csrf_token(session_id)
    return hmac.compare_digest(expected.encode(), presented.encode())


@dataclass(frozen=True)
class ConsentState:
    """What a consent page of an additional host profile was shown for (#3413).

    Attributes:
        session_id: The browser session id.
        user_id: The account the page names; a session can hold several.
        host_profile: The profile of the request.
        client_id: The client the page names.
        client_state: ``services.oauth_client_state.client_state_digest``.
        parameters: :func:`request_parameters_digest` of what the form sends back.
    """

    session_id: str
    user_id: str
    host_profile: str
    client_id: str
    client_state: str
    parameters: str


def _compact_json(value: object) -> str:
    """``value`` as ASCII JSON, which keeps neighbouring values apart."""
    return json.dumps(value, ensure_ascii=True, separators=(",", ":"))


def request_parameters_digest(pairs: Iterable[tuple[str, str]]) -> str:
    """SHA-256 over the parameters of an authorization request, in any order.

    Every pair counts, also a repeated one and one the server does not know.
    """
    return sha256_hex(_compact_json(sorted(pairs)))


def consent_page_time() -> int:
    """The present time as a consent token carries it: whole seconds since the epoch."""
    return int(utcnow().replace(tzinfo=UTC).timestamp())


def _state_hmac(state: ConsentState, opened_at: int) -> str:
    return hmac_sha256_hex(
        _STATE_PREFIX + _compact_json([opened_at, *astuple(state)]),
        get_settings().audit_hmac_key,
    )


def consent_state_token(state: ConsentState, *, opened_at: int) -> str:
    """The token of a consent page of an additional host profile.

    Args:
        state: What the page is shown for.
        opened_at: :func:`consent_page_time`, taken before the page is built.

    Returns:
        ``p1.<opened_at>.<64 lowercase hex characters>``.
    """
    return f"p1.{opened_at}.{_state_hmac(state, opened_at)}"


def consent_state_opened_at(state: ConsentState, presented: object) -> int | str:
    """When the page that sent ``presented`` was opened, or why it is refused.

    Type-strict and fail-closed as :func:`consent_csrf_valid`. The hash is
    compared before the time is judged, so ``expired`` is said only of a token
    this server made for ``state``.

    Args:
        state: What the answer is sent for, read anew.
        presented: The ``csrf_token`` field of the form.

    Returns:
        The time as seconds since the epoch, or a reason: ``no_session_id``,
        ``missing``, ``mismatch`` or ``expired``.
    """
    if not isinstance(state.session_id, str) or not state.session_id:
        return "no_session_id"
    if presented is None or presented == "":
        return "missing"
    parts = (
        state.user_id,
        state.host_profile,
        state.client_id,
        state.client_state,
        state.parameters,
    )
    if not all(isinstance(part, str) and part for part in parts):
        return "mismatch"
    form = _STATE_FORM.fullmatch(presented) if isinstance(presented, str) else None
    if form is None:
        return "mismatch"
    opened_at = int(form[1])
    if not hmac.compare_digest(_state_hmac(state, opened_at), form[2]):
        return "mismatch"
    if not 0 <= consent_page_time() - opened_at <= CONSENT_PAGE_MAX_AGE_SECONDS:
        return "expired"
    return opened_at
