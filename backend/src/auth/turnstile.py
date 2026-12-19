"""Cloudflare Turnstile verification for the public sign-in forms (Issue #3243).

Optional: on when ``TURNSTILE_SITE_KEY`` and ``TURNSTILE_SECRET_KEY`` are both
set. Three requests then need a token the widget issued on one of
``TURNSTILE_HOSTNAMES``, for the action of that form:

- ``POST /auth/login`` — ``login``
- ``POST /auth/password/reset-request`` — ``password_reset``
- ``POST /auth/signup/email/request`` — ``email_signup``

The token is checked with siteverify. A token is accepted only when the call
answers 2xx with a JSON object whose ``success`` is true, whose ``action`` is
the expected one and whose ``hostname`` is listed. Everything else refuses the
request (403 ``AUTH-314``), including a siteverify that cannot be reached:
the check fails closed.

Neither the token nor the secret is ever logged.
"""

from __future__ import annotations

import ipaddress
from typing import Literal

import httpx

import config.settings as _config_settings
from utils.exceptions import TurnstileVerificationError
from utils.logger import get_logger

logger = get_logger(__name__)

SITEVERIFY_URL = "https://challenges.cloudflare.com/turnstile/v0/siteverify"

# The longest token siteverify documents; a longer value is refused unsent.
MAX_TOKEN_LENGTH = 2048

_TIMEOUT_SECONDS = 10.0

# siteverify error codes that mean this deployment's secret is wrong, not the
# visitor's token: logged at error level so an operator sees them.
_SECRET_ERROR_CODES = frozenset({"missing-input-secret", "invalid-input-secret"})

TurnstileAction = Literal["login", "password_reset", "email_signup"]


def _settings() -> _config_settings.Settings:
    # Looked up at call time, as ``sign_in_policy._settings`` does, so a test
    # that swaps ``config.settings.get_settings`` is seen here too.
    return _config_settings.get_settings()


def turnstile_enabled() -> bool:
    """Whether Turnstile verification is on (settings only, no I/O)."""
    return _settings().turnstile_enabled


def turnstile_site_key() -> str | None:
    """The public site key for the web UI; ``None`` while Turnstile is off."""
    settings = _settings()
    return settings.turnstile_site_key if settings.turnstile_enabled else None


def _remote_ip(client_ip: str | None) -> str | None:
    """``client_ip`` when it is an address literal (``unknown`` is not sent)."""
    if not client_ip:
        return None
    try:
        ipaddress.ip_address(client_ip)
    except ValueError:
        return None
    return client_ip


def _refused(reason: str, action: str, **fields: object) -> bool:
    logger.info("turnstile_refused", reason=reason, action=action, **fields)
    return False


def _error_codes(body: dict[str, object]) -> list[str]:
    """The ``error-codes`` of a siteverify answer, bounded for the log."""
    codes = body.get("error-codes")
    if not isinstance(codes, list):
        return []
    return [code[:64] for code in codes[:8] if isinstance(code, str)]


async def verify(token: object, expected_action: TurnstileAction, client_ip: str | None) -> bool:
    """Whether ``token`` is a Turnstile token for ``expected_action``.

    ``True`` without any call while Turnstile is off. Otherwise one POST to
    siteverify; ``False`` for a missing, non-string or over-long token (no
    call is made), a network error or timeout, a non-2xx or non-JSON answer,
    ``success`` not true, another action, or a hostname outside
    ``TURNSTILE_HOSTNAMES``.
    """
    settings = _settings()
    if not settings.turnstile_enabled:
        return True
    if not isinstance(token, str) or not token:
        return _refused("missing_token", expected_action)
    if len(token) > MAX_TOKEN_LENGTH:
        return _refused("token_too_long", expected_action)

    form = {"secret": settings.turnstile_secret_key, "response": token}
    remote_ip = _remote_ip(client_ip)
    if remote_ip:
        form["remoteip"] = remote_ip
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT_SECONDS) as client:
            response = await client.post(SITEVERIFY_URL, data=form)
    except httpx.HTTPError as exc:
        # The exception text can carry the request; only its type is logged.
        logger.warning(
            "turnstile_siteverify_unreachable",
            action=expected_action,
            error_type=type(exc).__name__,
        )
        return False
    if not response.is_success:
        logger.warning(
            "turnstile_siteverify_bad_status",
            action=expected_action,
            status_code=response.status_code,
        )
        return False
    try:
        body = response.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        logger.warning("turnstile_siteverify_bad_body", action=expected_action)
        return False

    if body.get("success") is not True:
        codes = _error_codes(body)
        if _SECRET_ERROR_CODES.intersection(codes):
            logger.error("turnstile_secret_rejected", action=expected_action, error_codes=codes)
            return False
        return _refused("not_successful", expected_action, error_codes=codes)
    if body.get("action") != expected_action:
        return _refused("action_mismatch", expected_action)
    hostname = body.get("hostname")
    if not isinstance(hostname, str) or hostname.lower() not in settings.turnstile_hostname_set:
        return _refused("hostname_mismatch", expected_action)
    return True


async def require_turnstile(
    token: object, expected_action: TurnstileAction, client_ip: str | None
) -> None:
    """Refuse the request unless ``verify`` accepts ``token`` (403 ``AUTH-314``).

    A no-op while Turnstile is off. Call it after the route's own cheap rate
    limit: every call with a well-formed token is one outbound request.
    """
    if await verify(token, expected_action, client_ip):
        return
    error = TurnstileVerificationError()
    # ``verify`` wrote the request's one line.
    error.logged = True
    raise error
