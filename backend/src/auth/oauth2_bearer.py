"""OAuth 2.0 Bearer access token verification (RFC 6749 §1.4, RFC 6750).

Shared verifier used by both REST ``/api/v1/*`` (via
``auth.dependencies.get_user_from_api_key_or_session``) and MCP ``/mcp``
(via ``mcp_server.auth.authenticate_mcp_request``). A single
implementation gates both transports so their validation contracts
cannot drift.

Distinct from ``auth.oauth2`` (``OAuth2Manager``), which is the Google
OAuth client manager for the Web login flow.
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from auth import audience_policy
from auth.api_keys import API_KEY_PREFIX
from auth.host_profile import stored_profile
from auth.mcp_resource import request_audience_class
from auth.oauth_token_storage import token_lookup_values
from auth.oauth_usage_observation import note_accepted_oauth_token
from config.host_profiles import DEFAULT_PROFILE_ID
from models.auth import OAuth2Token
from utils.logger import get_logger

logger = get_logger(__name__)


async def find_active_oauth_token(
    access_token: str,
    db: AsyncSession,
    *,
    host_profile: str,
) -> OAuth2Token | None:
    """Look up an OAuth 2.0 Bearer access token that is neither revoked nor expired.

    Returns the ``oauth_tokens`` row, or ``None`` if the token is unknown,
    expired or revoked. A failed lookup (pool exhausted, database down)
    propagates instead of reading as an unknown token (#1742 for MCP,
    #1981 for REST): the app-wide handlers in ``api.main`` answer 503
    ``DB-002`` with ``details.reason`` and ``Retry-After``, and the MCP
    transport answers 503, so an outage never tells a client that its
    credential is bad (which would make it re-authorize). REST reads
    ``(user_id, scope)`` through ``verify_oauth_bearer_token``; MCP also
    reads the RFC 8707 ``resource`` (audience) from the row.

    A token that belongs to another host profile is not found and reads as an
    unknown token (#3408).

    The async query uses the caller's request-scoped session so this
    function does not contend with the smaller sync pool that Authlib's
    grant endpoints depend on, and avoids the per-request thread hop
    that an ``asyncio.to_thread`` wrapper would incur on every
    authenticated REST request.

    Args:
        access_token: The Bearer token.
        db: The caller's session.
        host_profile: The host profile of the request
            (``auth.host_profile.request_profile_id``).

    Raises:
        ValueError: ``host_profile`` is no profile id.
    """
    # #3408: ``stored_profile`` reads None as the default profile; a lookup
    # that was given no profile must fail, not read the default profile's tokens.
    if not isinstance(host_profile, str):
        raise ValueError("Invalid host profile id")
    candidates = token_lookup_values(access_token)
    if not candidates:
        return None
    stmt = select(OAuth2Token).where(
        OAuth2Token.access_token.in_(candidates),
        # #3408: within the host profile of the request; NULL is the default profile.
        OAuth2Token.host_profile.is_not_distinct_from(stored_profile(host_profile)),
    )
    token = (await db.execute(stmt)).scalar_one_or_none()

    if token is None:
        logger.debug("oauth_bearer_token_not_found")
        return None
    if token.is_revoked():
        logger.debug("oauth_bearer_token_revoked", token_id=token.id)
        return None
    if token.is_expired():
        logger.debug("oauth_bearer_token_expired", token_id=token.id)
        return None
    return token


async def verify_oauth_bearer_token(
    access_token: str,
    db: AsyncSession,
    *,
    host_profile: str = DEFAULT_PROFILE_ID,
) -> tuple[str, str | None] | None:
    """Verify an OAuth 2.0 Bearer access token issued by the device flow.

    Returns ``(user_id, scope)`` for an active token (see
    ``find_active_oauth_token``) — ``scope`` is a space-separated RFC 6749
    §3.3 string and may be ``None`` for tokens issued without scope
    (legacy / non-CLI clients) — or ``None`` otherwise. ``None`` is also the
    answer for an active token whose audience the REST API does not accept on
    the request's host profile (``auth.audience_policy``, #3379); on the
    default profile that is an audience that names a host of a configured
    host profile entry (#3408).

    Args:
        access_token: The Bearer token.
        db: The caller's session.
        host_profile: The host profile of the request
            (``auth.host_profile.request_profile_id``).
    """
    token = await find_active_oauth_token(access_token, db, host_profile=host_profile)
    if token is None:
        return None
    # #3379: the audience table of the REST API for the request's host
    # profile. The default profile accepts every class but one that names
    # another configured host profile (#3408). ``resource`` is read with
    # getattr, like the counters below.
    if (
        audience_policy.verdict(
            "rest",
            audience_policy.profile_kind(host_profile),
            request_audience_class(getattr(token, "resource", None), host_profile),
        )
        != audience_policy.ACCEPT
    ):
        logger.warning("oauth_bearer_audience_refused")
        return None
    from auth.history_principal import set_history_principal

    set_history_principal("oauth", client_id=token.client_id)
    # #3356: kept for the usage counter; the caller counts the request once it
    # is accepted. The return value stays ``(user_id, scope)``.
    # Read with getattr: the counters must not fail a request over a missing attribute.
    note_accepted_oauth_token(getattr(token, "client_id", None), getattr(token, "resource", None))
    return (token.user_id, token.scope)


def is_oauth_bearer_token(token: str) -> bool:
    """Distinguish OAuth Bearer tokens from kagura API keys by prefix.

    Cheap prefix check that routes a Bearer token to one credential store
    on both REST (``get_user_from_api_key_or_session``) and MCP
    (``mcp_server.auth.authenticate_mcp_request``, #1994): an OAuth token
    never pays the API-key DB lookup, and vice versa. Kagura API keys
    start with ``"kagura_"``; OAuth tokens issued by ``oauth2_server`` are
    43-char ``secrets.token_urlsafe(32)`` strings, which collide with that
    prefix only with probability 64**-7 (about 2e-13) per token.
    """
    return bool(token) and not token.startswith(API_KEY_PREFIX)
