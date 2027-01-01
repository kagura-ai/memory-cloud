"""Authentication helpers for MCP Transport.

Provides unified authentication for MCP over HTTP/SSE:
- OAuth2 Bearer tokens (from ChatGPT, etc.)
- API Key Bearer tokens (from Claude Code, etc.)
- Session cookies (from Web UI)

A Bearer token is looked up in the one credential store its shape names
(#1994, as REST does): a ``kagura_`` token in ``api_keys``, any other in
``oauth_tokens`` (``auth.oauth2_bearer.is_oauth_bearer_token``).

Authentication is always required. No anonymous access is allowed.

OAuth2 access tokens (#1686): a token bound to an RFC 8707 resource must be
bound to this server's MCP resource or to the surface value that names the REST
API and the MCP endpoint together. ``auth.audience_policy`` holds the table and
``auth.mcp_resource.request_audience_class`` classifies the stored value. The
token's granted scopes are recorded per request for the ``tools/call`` scope
check (``mcp_server.tools._scopes``).

Adapted from v4.4.0 mcp_auth.py for memory-cloud architecture.
"""

import contextlib
import logging
import re
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING
from uuid import UUID

# In this form for the type checker: here ``from auth import ...`` names this file.
import auth.audience_policy as audience_policy
from auth.mcp_resource import profile_mcp_resource_identifier, request_audience_class
from auth.oauth_usage_observation import (
    observe_oauth_accept,
    observe_oauth_refusal,
    observe_wrong_namespace_bearer,
)
from auth.session import SESSION_COOKIE_NAME
from config.host_profiles import DEFAULT_PROFILE_ID
from utils.exceptions import AuthenticationError, InvalidTokenError

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from auth.session_grant import RequestAccess

logger = logging.getLogger(__name__)


class MissingCredentialsError(AuthenticationError):
    """The request carries no credentials at all (no Bearer token, no valid session).

    RFC 6750 §3.1: the challenge for such a request carries no error code.
    """


@dataclass(frozen=True)
class OAuthGrant:
    """What an active OAuth2 access token grants on ``/mcp``."""

    user_id: str
    scope: str | None
    resource: str | None
    # The issuing client's registered scope; read only when ``scope`` names no
    # ``memory:*`` scope (see ``granted_scopes``).
    client_scope: str | None = None
    # True when that read failed: the token then grants no ``memory:*`` scope.
    client_scope_unavailable: bool = False
    # #2129: the grant's MCP default context (``oauth_grant_settings``).
    default_context_id: "UUID | None" = None
    client_id: str | None = None
    # #3408: the host profile the token was found within, and the approval
    # the token descends from (None for one made before the column existed).
    host_profile: str = DEFAULT_PROFILE_ID
    grant_id: "UUID | None" = None


# The OAuth scopes of the current request's access token; ``None`` when the
# request is not authenticated with an OAuth2 access token (API key, agent-bound
# key, session cookie), which the ``tools/call`` scope check does not gate.
# Set once per request by ``authenticate_mcp_request``.
_mcp_oauth_scopes: ContextVar[frozenset[str] | None] = ContextVar("mcp_oauth_scopes", default=None)


def get_mcp_oauth_scopes() -> frozenset[str] | None:
    """The current request's OAuth scopes, or ``None`` for a non-OAuth credential."""
    return _mcp_oauth_scopes.get()


# Whether the current request's credential is a connector's shared API key
# (``VerifiedKey.is_connector_key``). Set once per request by
# ``authenticate_mcp_request``; the ``instructions`` digest's user-credential
# fallback (the context used last) never runs for one, because the key's owner
# is not the person on the other end of the connector.
_mcp_connector_credential: ContextVar[bool] = ContextVar("mcp_connector_credential", default=False)


def get_mcp_connector_credential() -> bool:
    """``True`` when the current request authenticated with a connector's shared key."""
    return _mcp_connector_credential.get()


def set_mcp_connector_credential(value: bool) -> None:
    """Record whether the request's credential is a connector key (tests and the auth seam)."""
    _mcp_connector_credential.set(value)


@dataclass(frozen=True)
class ConnectorScopedCredential:
    """The request's credential is under the connector key scope (#2929).

    ``VerifiedKey.connector_scoped``: linked to a connector, or carrying the
    reserved ``connector:`` name. What the scope decision logs about the key;
    never the key itself.
    """

    key_prefix: str | None
    connector_id: "UUID | None"
    workspace_id: "UUID | None"


# #2929: set once per request by ``authenticate_mcp_request`` for a key under
# the connector key scope, ``None`` for every other credential. The tool
# dispatcher, ``tools/list`` and the handshake instructions read it; it does
# not depend on a connector row (a key with only the reserved name counts).
_mcp_connector_scope: ContextVar[ConnectorScopedCredential | None] = ContextVar(
    "mcp_connector_scope", default=None
)


def get_mcp_connector_scope() -> ConnectorScopedCredential | None:
    """The request's connector-scoped key, or ``None`` for any other credential."""
    return _mcp_connector_scope.get()


def set_mcp_connector_scope(value: ConnectorScopedCredential | None) -> None:
    """Record the request's connector-scoped key (tests and the auth seam only)."""
    _mcp_connector_scope.set(value)


@dataclass(frozen=True)
class ProfileCredential:
    """The credential of this request was issued on an additional host profile (#3417)."""

    host_profile: str
    client_id: str


# #3417: set once per request by ``authenticate_mcp_request`` from the verified
# grant, ``None`` for every other credential. Such a credential has the fixed
# tool set of ``mcp_server.tools.restricted`` and no other tool, whatever the
# URL or the session says.
_mcp_profile_credential: ContextVar[ProfileCredential | None] = ContextVar(
    "mcp_profile_credential", default=None
)


def get_mcp_profile_credential() -> ProfileCredential | None:
    """The request's credential of an additional host profile, or ``None`` for any other."""
    return _mcp_profile_credential.get()


def set_mcp_profile_credential(value: ProfileCredential | None) -> None:
    """Record the request's profile credential (tests and the auth seam only)."""
    _mcp_profile_credential.set(value)


# #2762: whether the current request's credential speaks for the person who
# reads the session, so a service notice they opted into may be delivered to
# it. A positive allow: ``False`` by default (a direct handler call, any
# caller outside the MCP auth seam) and reset on every request; only
# ``authenticate_mcp_request`` sets it, for a session cookie, an OAuth access
# token of the default host profile, or an API key that is neither agent-bound
# nor a connector's shared key.
_mcp_notice_eligible: ContextVar[bool] = ContextVar("mcp_notice_eligible", default=False)


def get_mcp_notice_eligible() -> bool:
    """``True`` when the request's credential may receive the person's service notices."""
    return _mcp_notice_eligible.get()


def set_mcp_notice_eligible(value: bool) -> None:
    """Record notice eligibility (tests and the auth seam only)."""
    _mcp_notice_eligible.set(value)


_SCOPE_SEPARATORS = re.compile(r"[\s,]+")


def _scope_set(scope: str | None) -> frozenset[str]:
    """Scope names in a stored scope string (space- or comma-separated; empty = none)."""
    return frozenset(name for name in _SCOPE_SEPARATORS.split(scope or "") if name)


def _memory_scopes(scopes: frozenset[str]) -> frozenset[str]:
    return frozenset(name for name in scopes if name.startswith("memory:"))


def names_memory_scope(scope: str | None) -> bool:
    """Whether a stored scope string names any ``memory:*`` scope."""
    return bool(_memory_scopes(_scope_set(scope)))


def granted_scopes(
    scope: str | None,
    client_scope: str | None = None,
    *,
    client_scope_unavailable: bool = False,
) -> frozenset[str]:
    """The scopes an OAuth access token grants on ``/mcp``.

    The ``memory:*`` scopes the token's stored scope names. A token whose
    scope names none (an empty scope, or one such as ``openid
    offline_access`` or a client-specific value) gets the ``memory:*`` scopes
    its client registered, or the DCR default scope when the client is
    unknown or registered none. When the client's registration could not be
    read, or the client is not one of the token's host profile, such a token
    grants no ``memory:*`` scope (fail closed: every ``tools/call`` is refused
    with ``insufficient_scope``). The token's other scopes are kept, so they
    reappear in an ``insufficient_scope`` challenge.
    """
    stored = _scope_set(scope)
    if _memory_scopes(stored):
        return stored
    if client_scope_unavailable:
        logger.warning("MCP OAuth token names no memory scope and its client could not be read")
        return stored
    registered = _memory_scopes(_scope_set(client_scope))
    if registered:
        source, memory = "the client's registered scope", registered
    else:
        from auth.mcp_scopes import DCR_DEFAULT_SCOPE

        source, memory = "the DCR default scope", _memory_scopes(_scope_set(DCR_DEFAULT_SCOPE))
    logger.debug(f"MCP OAuth token names no memory scope: using {source}")
    return stored | memory


def bearer_token(authorization_header: str | bytes) -> str:
    """The token of a Bearer ``Authorization`` header.

    Raises:
        AuthenticationError: The header is malformed or of another scheme.
    """
    if isinstance(authorization_header, bytes):
        try:
            auth_str = authorization_header.decode("utf-8")
        except UnicodeDecodeError:
            # A malformed request (invalid_request, 401), not a failure of the
            # credential store (503).
            raise AuthenticationError("Malformed Authorization header: not valid UTF-8") from None
    else:
        auth_str = authorization_header

    # RFC 7235 §2.1: the scheme is case-insensitive. Whitespace around the
    # token is tolerated; an empty token or one containing whitespace is a
    # malformed request (invalid_request), not an invalid token.
    parts = auth_str.strip().split(None, 1)
    if not parts or parts[0].lower() != "bearer":
        raise AuthenticationError("Invalid authorization header format. Expected: Bearer {token}")
    token = parts[1].strip() if len(parts) == 2 else ""
    if not token:
        raise AuthenticationError("Malformed Authorization header: the Bearer token is empty")
    if any(ch.isspace() for ch in token):
        raise AuthenticationError(
            "Malformed Authorization header: the Bearer token contains whitespace"
        )
    return token


async def authenticate_mcp_request(
    authorization_header: str | bytes | None,
    cookie_header: bytes | None = None,
    *,
    host_profile: str = DEFAULT_PROFILE_ID,
    profile_access: "RequestAccess | None" = None,
) -> tuple[str, "UUID | None", "UUID | None"]:
    """Authenticate MCP request using Bearer token or session cookie.

    Issue #116: Now returns both user_id and context_id for proper context scoping.
    Issue #155: Added session cookie authentication for Claude Web UI support.
    Issue #169: Now returns workspace_id for workspace-scoped API keys.

    Authentication is always required. No anonymous access is allowed.

    Supports:
    1. API Key Bearer tokens
    2. OAuth2 Bearer tokens
    3. Session cookies (OAuth2 Web login)

    Credential selection:
        - Session cookie (from Redis): only when there is no Authorization header
        - Bearer token, by shape (#1994, the same rule as REST): a ``kagura_``
          token is looked up in the api_keys table only (returns workspace_id
          if scoped), any other token in the oauth_tokens table only (returns
          None for context_id/workspace_id). No fallthrough either way: a miss
          in either store is the same ``InvalidTokenError``, and a failed
          lookup in one store never affects a token of the other shape.

    Args:
        authorization_header: Authorization header value (e.g., "Bearer xyz...")
        cookie_header: Cookie header value (e.g., "kagura_session=...")
        host_profile: The host profile of the request. A session cookie of
            another profile is no credential and is not renewed (#3374). An
            OAuth access token is judged by the audience table for the profile
            (#3379). On an additional profile a session cookie is not read and
            an API key is refused without a lookup (#3403), so only an OAuth
            access token is looked up there.
        profile_access: The host profile access outcome the session middleware
            kept on this request, if any (#3390).

    Returns:
        (user_id, context_id, workspace_id) tuple
        - For workspace-scoped keys: context_id=None, workspace_id=<UUID>
        - For other keys, session and OAuth2: context_id=None, workspace_id=None
          (Issue #245: the context comes from the tool arguments)

    Raises:
        MissingCredentialsError: If the request carries no credentials
        InvalidTokenError: If the Bearer token is invalid, expired, revoked, or
            an OAuth2 access token bound to another resource
        AuthenticationError: If the Authorization header is malformed
        Exception: Anything else — the token lookup could not run (database
            down, #1742). Not an ``AuthenticationError``: the transport
            answers 503, not 401.

    Example:
        >>> user_id, context_id, workspace_id = await authenticate_mcp_request("Bearer kagura_...")
        >>> # Returns: ("user_12345", None, UUID("...")) for workspace-scoped API key
    """
    # Issue #1275: reset the per-request agent scope BEFORE any auth branch —
    # session/OAuth paths never carry an agent binding, and the API-key branch
    # (auth.dependencies.verify_api_key) re-sets it when the key is
    # agent-bound. Defense in depth against a stale scope in reused contexts.
    # #1686: the OAuth scopes likewise; only the OAuth2 branch sets them.
    from auth.agent_scope import set_agent_scope
    from auth.history_principal import set_history_principal
    from auth.oauth2_bearer import is_oauth_bearer_token
    from mcp_server.tools._helpers import set_mcp_credential_default_context
    from services.memory_access_event_writer import reset_request_deny_claim

    set_agent_scope(None)
    set_history_principal()
    # #3165: the request's one access-event deny row is unclaimed.
    reset_request_deny_claim()
    _mcp_oauth_scopes.set(None)
    _mcp_connector_credential.set(False)
    _mcp_connector_scope.set(None)
    _mcp_profile_credential.set(None)
    _mcp_notice_eligible.set(False)
    # #2129: only a user API key or an OAuth grant carries one (set below).
    set_mcp_credential_default_context(None)

    # Try session cookie first (Issue #155: Claude Web UI support)
    # Issue #245: context_id is no longer returned from auth (now required in tool args)
    # #3403: a session cookie is a credential of the default profile only.
    if not authorization_header and cookie_header and host_profile == DEFAULT_PROFILE_ID:
        user_id = await _verify_session_cookie(
            cookie_header, host_profile=host_profile, profile_access=profile_access
        )
        if user_id:
            # #2025: auth success fires once per MCP request — DEBUG, not INFO,
            # so it does not dominate the log volume. Failures stay at WARNING.
            logger.debug("MCP auth success: method=session_cookie, user=%s", user_id)
            set_history_principal("session", session_ref=_mcp_session_ref(cookie_header))
            _mcp_notice_eligible.set(True)
            return (user_id, None, None)  # Session auth doesn't have context/workspace scope

    # No auth header and no session → authentication required
    if not authorization_header:
        raise MissingCredentialsError("Authorization header or session cookie required")

    token = bearer_token(authorization_header)
    # #1994: look the token up in the one store its shape names — never both.
    oauth_bearer = is_oauth_bearer_token(token)
    if oauth_bearer:
        # #2399: OAuth tokens and their stored digests have no public prefix.
        # Retain diagnostic events without writing any credential characters.
        logger.debug("MCP auth attempt: method=oauth2")
        # OAuth2 access token (Issue #33)
        grant = await _verify_oauth2_token(token, host_profile=host_profile)
        if grant:
            # #1686: RFC 8707 audience — any form of this server's MCP resource
            # (``/mcp``, ``/mcp/w/<id>``, default port, host case; query ignored).
            # A token issued without ``resource`` carries no audience and is accepted.
            # So is the surface value (REST API and MCP endpoint together), by
            # exact match and whatever the settings are.
            # #3379: the verdict is the table of ``auth.audience_policy`` for the
            # request's host profile. #3420: an additional profile accepts its own
            # resource only, in the one form the server stores.
            if audience_policy.verdict(
                "mcp",
                audience_policy.profile_kind(host_profile),
                request_audience_class(grant.resource, host_profile),
            ) != audience_policy.ACCEPT or (
                host_profile != DEFAULT_PROFILE_ID
                and grant.resource != profile_mcp_resource_identifier(host_profile)
            ):
                logger.warning("MCP auth failed: method=oauth2, reason=audience_mismatch")
                observe_oauth_refusal("mcp", "audience_mismatch", grant.client_id)
                raise InvalidTokenError(
                    "The access token was issued for a different resource. "
                    "Re-authorize this server to get a token for it."
                )
            if grant.host_profile != DEFAULT_PROFILE_ID:
                # #3417: such a credential has the fixed tool set, whose writes
                # are kept apart per client. The grant was read within the
                # request's profile, so the two are the same.
                if not grant.client_id:
                    logger.warning("MCP auth failed: method=oauth2, reason=no_client")
                    raise InvalidTokenError("Invalid or expired Bearer token")
                _mcp_profile_credential.set(
                    ProfileCredential(host_profile=host_profile, client_id=grant.client_id)
                )
            _mcp_oauth_scopes.set(
                granted_scopes(
                    grant.scope,
                    grant.client_scope,
                    client_scope_unavailable=grant.client_scope_unavailable,
                )
            )
            set_mcp_credential_default_context(grant.default_context_id)
            set_history_principal("oauth", client_id=grant.client_id)
            # #3419: the notices speak of settings and links of the default profile.
            _mcp_notice_eligible.set(host_profile == DEFAULT_PROFILE_ID)
            # #3356: one accepted HTTP request (no I/O, never raises).
            observe_oauth_accept("mcp", grant.client_id, grant.resource, grant.scope)
            logger.debug("MCP auth success: method=oauth2, user=%s", grant.user_id)
            # Issue #245: context_id is now required in tool args, not from auth
            return (grant.user_id, None, None)
    else:
        # API key (``kagura_`` prefix); retain its existing #965 log convention.
        logger.debug(f"MCP auth attempt: token={token[:8]}...")
        # #3403: an API key is a credential of the default profile only. On
        # an additional profile it is refused below without being looked up.
        result = await _verify_api_key(token) if host_profile == DEFAULT_PROFILE_ID else None
        if result:
            user_id, context_id, workspace_id = result
            logger.debug(
                "MCP auth success: method=api_key, user=%s, context=%s, workspace=%s",
                user_id,
                context_id,
                workspace_id,
            )
            return result

    # Authentication failed: OAuth credentials never contribute log fragments.
    if oauth_bearer:
        logger.warning("MCP auth failed: method=oauth2, reason=invalid_or_expired_token")
        observe_wrong_namespace_bearer("mcp", token)
    else:
        logger.warning(f"MCP auth failed: token={token[:8]}...")
    # #3164: off by default (``AUDIT_REJECTED_CREDENTIALS``); no request here,
    # so the row has no IP address or user agent.
    from services.sign_in_records import record_rejected_credential

    await record_rejected_credential(
        None, kind="oauth_bearer" if oauth_bearer else "api_key", credential=token, surface="mcp"
    )
    raise InvalidTokenError("Invalid or expired Bearer token")


async def _verify_api_key(api_key: str) -> tuple[str, "UUID | None", "UUID | None"] | None:
    """Verify API key.

    Migration 034: verify_api_key() returned a 2-tuple of (user_id, workspace_id).
    Issue #626: verify_api_key() now returns ``VerifiedKey``; we read attributes
    by name. The MCP auth surface remains a 3-tuple ``(user_id, context_id,
    workspace_id)`` for backward compatibility with MCP tool args (Issue #245).

    **Public-bound key rejection (#626)**: ``auth.dependencies.verify_api_key``
    (the standalone wrapper called below) returns ``None`` for any key with
    ``bound_context_id != None``. That treats a public-bound key as
    "invalid" on the MCP surface — preventing the privilege escalation
    where a key intended for one public context would otherwise inherit
    the owner's workspace_id and grant full account access on MCP tools.
    Bound keys are only honored on the REST public endpoint
    (``/api/v1/public/{ctx}/*`` via
    ``api.routes.public_search._resolve_public_attribution``, which
    reaches ``APIKeyManager.verify_key`` directly and bypasses this
    wrapper). MCP introspection of bindings is a separate follow-up.

    Args:
        api_key: API key value

    Returns:
        (user_id, context_id, workspace_id) tuple if key is valid AND not
        public-bound; None otherwise (invalid / revoked / expired / bound).
        - context_id is always None (now required in tool arguments)
        - workspace_id is from the API key scope (workspace-scoped keys)

    Raises:
        Exception: A failed lookup (#1742) — the transport answers 503, not a
            401 that would tell the client its credential is bad.
    """
    from auth.dependencies import verify_api_key

    result = await verify_api_key(api_key)

    if result:
        user_id = result.user_id
        workspace_id = result.workspace_id
        context_id = None  # Issue #245: context_id is now in tool args
        _mcp_connector_credential.set(result.is_connector_key)
        # #2929: a connector key calls only the connector worker's tools.
        _mcp_connector_scope.set(
            ConnectorScopedCredential(
                key_prefix=result.key_prefix,
                connector_id=result.connector_id,
                workspace_id=result.workspace_id,
            )
            if result.connector_scoped
            else None
        )
        # #2762: an agent-bound key has no person reading at session start,
        # and a connector key's owner is not the person on the other end.
        # A key issued by someone other than its holder is not read by its
        # holder either (``verify_api_key`` set the flag from this key).
        from auth.credential_delegation import credential_is_delegated

        _mcp_notice_eligible.set(
            not result.is_connector_key
            and result.agent_id is None
            and not credential_is_delegated()
        )
        # #2129: the key's default context, read from the row verify already
        # loaded. A connector's shared key never carries one: its owner is not
        # the person on the other end.
        if not result.is_connector_key:
            from mcp_server.tools._helpers import set_mcp_credential_default_context

            set_mcp_credential_default_context(result.default_context_id)
        logger.debug(f"API key valid: user={user_id}, workspace={workspace_id}")
        return (user_id, context_id, workspace_id)
    logger.debug("API key invalid")
    return None


async def _verify_oauth2_token(access_token: str, *, host_profile: str) -> OAuthGrant | None:
    """Verify an OAuth2 access token and return what it grants.

    Uses the verifier REST shares (``auth.oauth2_bearer``), reading the
    token's scope and RFC 8707 ``resource`` as well: the caller checks the
    audience and records the scopes for the ``tools/call`` scope check. Only
    called for a token without the ``kagura_`` prefix (#1994). MCP's
    transport entry point has no FastAPI-injected session, so this shim opens
    its own short-lived async session — symmetric with ``_verify_api_key``
    above, which also calls a session-managing wrapper. The token is looked up
    within ``host_profile``, the host profile of the request (#3408).
    """
    from auth.oauth2_bearer import find_active_oauth_token
    from db.base import get_db

    # ``aclosing`` closes the ``get_db`` generator — and with it the session,
    # including one whose client-scope query failed mid-transaction — when
    # this returns, not whenever the generator is garbage-collected.
    async with contextlib.aclosing(get_db()) as sessions:
        async for db in sessions:
            # #1742: a failed lookup raises (→ 503), never "no such token".
            token = await find_active_oauth_token(access_token, db, host_profile=host_profile)
            if token is None:
                return None
            client_scope = None
            client_scope_unavailable = False
            if not names_memory_scope(token.scope):
                try:
                    client_scope = await _registered_client_scope(
                        token.client_id, db, host_profile=host_profile
                    )
                except Exception as e:  # noqa: BLE001 - fail closed, see granted_scopes
                    logger.warning(f"MCP OAuth client scope lookup failed: {type(e).__name__}")
                    client_scope_unavailable = True
            return OAuthGrant(
                user_id=token.user_id,
                scope=token.scope,
                resource=token.resource,
                client_scope=client_scope,
                client_scope_unavailable=client_scope_unavailable,
                # #3419: the setting is of the default profile. A connection
                # on another one works in a context of its own workspace.
                default_context_id=(
                    await _grant_default_context(token.user_id, token.client_id, db)
                    if host_profile == DEFAULT_PROFILE_ID
                    else None
                ),
                client_id=token.client_id,
                host_profile=host_profile,
                grant_id=token.grant_id,
            )
    return None


async def _grant_default_context(user_id: str, client_id: str, db: "AsyncSession") -> "UUID | None":
    """The MCP default context of the user's grant to ``client_id`` (#2129).

    One primary-key lookup of ``oauth_grant_settings``, per request (not
    cached: a change in Settings applies to the next call). A failed read is
    "no default" — the token itself verified, and a missing default only
    means the call needs an explicit ``context_id``.
    """
    from sqlalchemy import select

    from models.auth import OAuthGrantSetting

    try:
        result = await db.execute(
            select(OAuthGrantSetting.default_context_id).where(
                OAuthGrantSetting.user_id == user_id,
                OAuthGrantSetting.client_id == client_id,
            )
        )
    except Exception as e:  # noqa: BLE001 - fail closed to "no default"
        logger.warning(f"MCP OAuth grant default lookup failed: {type(e).__name__}")
        return None
    return result.scalar_one_or_none()


async def _registered_client_scope(
    client_id: str, db: "AsyncSession", *, host_profile: str
) -> str | None:
    """The scope the OAuth client registered, or ``None`` for an unknown client.

    ``None`` also for a client that registered no scope. The client is read
    within ``host_profile`` (#3406).

    Raises:
        LookupError: The client belongs to another host profile.
        Exception: Whatever the lookup raises; the caller fails closed.
    """
    from auth.oauth_client_profile import load_registered_scope

    return await load_registered_scope(db, client_id, host_profile=host_profile)


def _session_cookie_id(cookie_header: bytes | str) -> str | None:
    """The ``kagura_session`` cookie's value, or ``None`` (#3165).

    Raises:
        UnicodeDecodeError, CookieError: on a malformed header.
    """
    from http.cookies import SimpleCookie

    cookie_str = (
        cookie_header.decode("utf-8") if isinstance(cookie_header, bytes) else cookie_header
    )
    cookies: SimpleCookie = SimpleCookie()
    cookies.load(cookie_str)
    session_cookie = cookies.get(SESSION_COOKIE_NAME)
    return session_cookie.value if session_cookie else None


def _mcp_session_ref(cookie_header: bytes | str) -> str | None:
    """The keyed ref of the request's browser session (#3165), never the cookie.

    ``None`` while access events for people are off (the cookie is not even
    parsed again) or when the header cannot be read.
    """
    from auth.session_ref import session_ref_for
    from services.memory_access_event_writer import people_level

    if people_level() == "off":
        return None
    try:
        return session_ref_for(_session_cookie_id(cookie_header))
    except Exception:  # attribution only; the cookie was already verified
        return None


async def _verify_session_cookie(
    cookie_header: bytes,
    *,
    host_profile: str = DEFAULT_PROFILE_ID,
    profile_access: "RequestAccess | None" = None,
) -> str | None:
    """Verify session cookie and extract user_id.

    Issue #155: Support OAuth2 Web login via session cookie for Claude Web UI.
    Issue #245: Simplified - no longer returns context_id (now required in tool args).

    Args:
        cookie_header: Cookie header value (e.g., b"kagura_session=...; other=...")
        host_profile: The host profile of the request (#3374). A session of
            another profile is no credential and is not renewed, and neither
            is one whose account may not use this profile (#3390).
        profile_access: The outcome the session middleware kept on this
            request. It is taken instead of a second decision when it is for
            this session and profile.

    Returns:
        user_id if the session is valid and nothing holds it (the host profile
        access decision, then the sign-in policy), None otherwise

    Raises:
        None - returns None on any error for graceful fallback
    """
    from http.cookies import CookieError

    from auth.session import SessionManager
    from config.database import get_redis_url

    try:
        # Parse cookie header safely using http.cookies.SimpleCookie
        session_id = _session_cookie_id(cookie_header)
        if not session_id:
            logger.debug("No kagura_session cookie found")
            return None

        from auth.session_grant import profile_access_in_force, request_profile_access
        from auth.sign_in_policy import session_verdict, verdict_needed

        # Get session data from Redis (SessionManager uses singleton, no cleanup needed).
        # While the sign-in policy is on or the host profile access is still
        # to be decided here, the lifetime is renewed only after both (#3366,
        # #3390).
        profile_gated = profile_access_in_force()
        decided = (
            profile_access
            if profile_access is not None
            and (profile_access.session_id, profile_access.host_profile)
            == (session_id, host_profile)
            else None
        )
        if profile_gated and decided is not None and decided.outcome != "allow":
            # The middleware held this session, and logged it.
            return None
        session_manager = SessionManager(redis_url=get_redis_url())
        gated = verdict_needed() or (profile_gated and decided is None)
        if gated:
            session_data = session_manager.get_session(
                session_id, update_access=False, expected_profile=host_profile
            )
        else:
            session_data = session_manager.get_session(session_id, expected_profile=host_profile)

        # Validate session data structure
        if not session_data or not isinstance(session_data, dict):
            logger.debug(f"Invalid session data: {session_id[:8]}...")
            return None

        # Extract user_id from session (use "sub" or "user_id")
        user_id = session_data.get("user_id") or session_data.get("sub")
        if not user_id or not isinstance(user_id, str):
            logger.warning(f"Session missing valid user_id: {session_id[:8]}...")
            return None

        # #3390: a session whose account may not use this host profile (or
        # whose decision could not be read) is no MCP credential either. Not
        # asked while no profile is listed, nor when the middleware's outcome
        # is for this account. Another account became the active one in
        # between: asked. The read above renewed the session then, also when
        # this account is refused: the one exception to "renewed only after
        # the decision". It gives nothing: the middleware renewed the session
        # for this request, and that change wrote it with its full lifetime.
        if profile_gated and (decided is None or decided.account_id != user_id):
            outcome = await request_profile_access(session_data, host_profile=host_profile)
            if outcome != "allow":
                logger.info("host_profile_session_held: outcome=%s surface=mcp", outcome)
                return None

        # #3162: a session the sign-in policy holds (set up a second step,
        # sign in again, or the check failed) is no MCP credential. With
        # REQUIRE_MFA_FOR_PASSWORD off this reads settings only.
        verdict = await session_verdict(session_data)
        if not verdict.full:
            logger.info(f"Session held by the sign-in policy ({verdict.verdict})")
            return None

        if gated:
            session_manager.renew_session(session_id, expected_profile=host_profile)

        logger.debug(f"Session cookie auth: user={user_id}")
        return user_id

    except (UnicodeDecodeError, CookieError) as e:
        logger.warning(f"Cookie parsing error: {e}")
        return None
    except Exception as e:
        logger.error(f"Session cookie verification error: {e}")
        return None
