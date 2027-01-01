"""OAuth2 Authorization Server implementation using Authlib.

Issue #33 - OAuth2 authentication support for ChatGPT MCP integration

Provides OAuth2 authorization server functionality with:
- Authorization Code Grant (RFC 6749 Section 4.1) with PKCE (RFC 7636, ``S256``
  only) for public clients (``token_endpoint_auth_method="none"``)
- Refresh Token Grant (RFC 6749 Section 6)
- Both confidential and public clients are supported (Issue #157, #513)
- Resource Indicators (RFC 8707): the ``resource`` of the authorization request
  travels with the code and becomes the token's audience (#1686)

Architecture:
    Built on Authlib's SQLAlchemy integration pattern, adapted for FastAPI with
    synchronous SQLAlchemy sessions (Authlib requires sync).

    Note: Even though memory-cloud uses async sessions everywhere else, Authlib
    requires synchronous database access. We create temporary sync sessions for
    OAuth2 operations only.

Usage:
    >>> from auth.oauth2_server import create_authorization_server
    >>> from db.base import sync_session_maker
    >>>
    >>> session = sync_session_maker()
    >>> server = create_authorization_server(session, host_profile=request_profile_id(request))
    >>> session.close()

References:
    - https://docs.authlib.workspace/en/latest/flask/2/authorization-server.html
    - RFC 6749: The OAuth 2.0 Authorization Framework
"""

import base64
import binascii
import logging
import secrets
import uuid
from datetime import datetime, timedelta
from typing import Any, Final, cast
from urllib.parse import unquote_plus

from authlib.oauth2 import OAuth2Request
from authlib.oauth2.rfc6749 import grants
from authlib.oauth2.rfc6749.errors import (
    AccessDeniedError,
    InvalidClientError,
    InvalidGrantError,
    InvalidRequestError,
    InvalidScopeError,
    OAuth2Error,
    UnsupportedResponseTypeError,
)
from authlib.oauth2.rfc7636 import CodeChallenge
from authlib.oauth2.rfc7636.challenge import (
    CODE_CHALLENGE_PATTERN,
    CODE_VERIFIER_PATTERN,
    compare_s256_code_challenge,
)
from authlib.oauth2.rfc8628 import DeviceCodeGrant as _DeviceCodeGrant
from sqlalchemy import func, text
from sqlalchemy.exc import InvalidRequestError as RowNotLoadedError
from sqlalchemy.exc import OperationalError, SQLAlchemyError
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import set_committed_value

from auth.deployment_clients import deployment_check
from auth.google_connected_apps import keeps_refresh_token
from auth.host_profile import stored_profile
from auth.mcp_resource import (
    assignable_surface_audience,
    is_profile_mcp_resource,
    is_same_mcp_resource,
    is_surface_resource,
    mcp_resource_identifier,
    profile_mcp_resource_identifier,
)
from auth.oauth_client_profile import load_client_sync
from auth.oauth_profile import AUTHORIZATION_CODE, DEVICE_CODE, REFRESH_TOKEN, oauth_profile
from auth.oauth_scope import client_registered_scope, granted_scope
from auth.oauth_token_storage import hash_oauth_token, issuance_storage_mode, token_lookup_values
from auth.session import get_session_manager
from auth.session_grant import profile_access_sync
from config.host_profiles import DEFAULT_PROFILE_ID
from config.settings import get_settings
from models.auth import (
    OAuth2AuthorizationCode,
    OAuth2Client,
    OAuth2DeviceCode,
    OAuth2Token,
    User,
    Workspace,
)
from services import sign_in_records
from services.oauth_client_state import client_state_digest
from services.oauth_grant_revocation import grant_revoked_since_sync, revoke_grant_sync
from services.workspace_side import row_in_scope
from utils.datetime import utcnow
from utils.logger import get_logger

logger = get_logger(__name__)

# Authlib's grants log each issued token dict at DEBUG ("Issue token %r to
# %r") and log nothing above DEBUG. Holding the library's loggers at INFO keeps
# token values out of the log stream even when LOG_LEVEL=DEBUG (#1686).
logging.getLogger("authlib").setLevel(logging.INFO)

_TOKEN_ENDPOINT_AUTH_METHODS = ["none", "client_secret_post", "client_secret_basic"]

# The one PKCE transformation this server accepts — the value of
# ``code_challenge_methods_supported`` in the authorization-server metadata.
PKCE_METHOD = "S256"


# ============================================================================
# Authorization request rules: scope, PKCE, resource (#1686)
# ============================================================================


class InvalidTargetError(OAuth2Error):
    """RFC 8707 §2 ``invalid_target``: the requested resource is not served here."""

    error = "invalid_target"


# Token request parameters this server reads; each may be sent once (RFC 6749
# §3.1). ``resource`` may repeat (RFC 8707 §2) and every value is checked.
TOKEN_REQUEST_SINGLE_VALUED = (
    "grant_type",
    "code",
    "redirect_uri",
    "client_id",
    "client_secret",
    "code_verifier",
    "refresh_token",
    "scope",
    "device_code",
)


# Authorization request parameters this server reads; each may be sent once
# (RFC 6749 §3.1). ``resource`` may repeat (RFC 8707 §2) and every value is
# checked by ``requested_resource`` (#2208).
AUTHORIZATION_REQUEST_SINGLE_VALUED = (
    "response_type",
    "client_id",
    "redirect_uri",
    "scope",
    "state",
    "code_challenge",
    "code_challenge_method",
)


def repeated_parameter(payload: Any, names: tuple[str, ...]) -> str | None:
    """The first of ``names`` sent more than once in the request, if any.

    Args:
        payload: The request payload (``datalist`` holds every value).
        names: Parameters that may be sent once.

    Returns:
        The parameter name, or ``None`` when each is sent at most once.
    """
    for name in names:
        if len(payload.datalist.get(name, [])) > 1:
            return name
    return None


_UNKNOWN_RESOURCE = (
    "Unknown resource. Use the resource published at /.well-known/oauth-protected-resource."
)


def requested_resource(payload: Any, host_profile: str = DEFAULT_PROFILE_ID) -> str | None:
    """Read the RFC 8707 ``resource`` of an authorization or token request.

    Every ``resource`` value must name this server's MCP resource
    (:func:`auth.mcp_resource.is_same_mcp_resource`: the published identifier,
    a path beneath it, any query). The published identifier is returned, so
    codes and tokens always store the discoverable value. A parameter sent
    without a value counts as omitted (RFC 6749 §3.1).

    The surface value (:func:`auth.mcp_resource.is_surface_resource`) is not
    a form of the MCP resource: a client cannot request it.

    Args:
        payload: The request payload (``data`` and ``datalist``).
        host_profile: The id of the host profile the request belongs to (#3407).
            An additional profile: every ``resource`` value must name that
            profile's own MCP resource.

    Returns:
        The MCP resource identifier, or ``None`` when no ``resource`` was sent.
        On an additional profile that profile's identifier, also when no
        ``resource`` was sent.

    Raises:
        InvalidTargetError: A ``resource`` names anything else, or the profile
            has no MCP resource.
    """
    values = [value for value in payload.datalist.get("resource", []) if value]
    if host_profile != DEFAULT_PROFILE_ID:
        # #3407: a code and a token of an additional profile always carry
        # that profile's own MCP resource, also when the request names none.
        identifier = profile_mcp_resource_identifier(host_profile)
        if identifier is None or not all(
            is_profile_mcp_resource(value, host_profile) for value in values
        ):
            raise InvalidTargetError(description=_UNKNOWN_RESOURCE)
        return identifier
    if not values:
        return None
    if not all(is_same_mcp_resource(value) for value in values):
        raise InvalidTargetError(description=_UNKNOWN_RESOURCE)
    return mcp_resource_identifier()


def settle_audience(
    requested: str | None, bound: str | None, host_profile: str = DEFAULT_PROFILE_ID
) -> str | None:
    """Audience of a token issued for an authorization code or a refresh token.

    Args:
        requested: The token request's ``resource`` as returned by
            :func:`requested_resource` (the published identifier or ``None``).
        bound: The ``resource`` the code or the refreshed token carries. It
            may have been stored before these rules, in any form.
        host_profile: The id of the host profile the request belongs to (#3407).
            An additional profile: ``bound`` must name that profile's own MCP
            resource, and so must ``requested`` when it is set; the answer is
            that profile's identifier.

    Returns:
        The published identifier when ``bound`` names the MCP resource in any
        form :func:`auth.mcp_resource.is_same_mcp_resource` accepts;
        ``requested`` when nothing is bound; otherwise ``bound`` unchanged.
        The last case includes the surface value
        (:func:`auth.mcp_resource.is_surface_resource`): a grant bound to it
        stays bound to it. This function never turns another audience into
        the surface value.

    Raises:
        InvalidTargetError: ``bound`` is the surface value or names another
            resource, and the request names a resource. On an additional
            profile, ``bound`` is empty or either value names another resource.
    """
    if host_profile != DEFAULT_PROFILE_ID:
        # #3407: only the profile's own MCP resource can be bound there.
        identifier = profile_mcp_resource_identifier(host_profile)
        if (
            identifier is None
            or not bound
            or not is_profile_mcp_resource(bound, host_profile)
            or (requested is not None and not is_profile_mcp_resource(requested, host_profile))
        ):
            raise InvalidTargetError(
                description="The resource differs from the one this grant is bound to."
            )
        return identifier
    if not bound:
        return requested
    if is_same_mcp_resource(bound):
        return mcp_resource_identifier()
    if is_surface_resource(bound):
        # Assigned by the server: kept as stored, and no ``resource`` of a
        # request can narrow or replace it.
        if requested is not None:
            raise InvalidTargetError(
                description=(
                    "This grant is bound to a resource that cannot be requested. "
                    "Send the request without a resource."
                )
            )
        return bound
    if requested is not None:
        raise InvalidTargetError(
            description="The resource differs from the one this grant is bound to."
        )
    return bound


def default_surface_audience(client: Any, host_profile: str = DEFAULT_PROFILE_ID) -> str | None:
    """The audience of a client's token when neither the request nor the grant names one.

    Args:
        client: The authenticated client.
        host_profile: The id of the host profile the request belongs to (#3407).
            An additional profile: ``None`` for every client.

    Returns:
        The value that names the REST API and the MCP endpoint together
        (:func:`auth.mcp_resource.assignable_surface_audience`) when the client
        id is in ``OAUTH_SURFACE_AUDIENCE_CLIENTS`` (#3360); ``None`` for every
        other client. Nothing but the client id is considered.
    """
    if host_profile != DEFAULT_PROFILE_ID:
        # #3407: never assigned on an additional profile.
        return None
    if getattr(client, "client_id", None) not in get_settings().oauth_surface_audience_client_ids:
        return None
    return assignable_surface_audience()


def _raise_if_no_scope(scope: str) -> None:
    if not scope:
        raise InvalidScopeError(description="This client is registered without a memory scope.")


def deployment_scope_cap(client: OAuth2Client, scope: str | None, *, requested: bool) -> str | None:
    """The scope a deployment-defined client's new token may carry (#3262).

    A deployment client's scope is its settings entry's, so a token issued
    from a code or a refresh token keeps only the scopes of that grant the
    entry still lists: narrowing the entry and restarting narrows every token
    issued afterwards, not only new consents.

    Args:
        client: The authenticated client.
        scope: The scope the token would carry: the grant's, or the one the
            refresh request asked for (already within the grant's).
        requested: The request named ``scope`` itself.

    Returns:
        ``None`` for any other client (its token's scope is not changed);
        otherwise the kept scopes, space-separated, in the grant's order.

    Raises:
        InvalidScopeError: ``requested`` and no memory scope is left.
        InvalidGrantError: No memory scope of the grant is left; the user
            authorizes the client again.
    """
    if not deployment_check(client).governed:
        return None
    allowed = set(client_registered_scope(client).split())
    kept = [item for item in dict.fromkeys((scope or "").split()) if item in allowed]
    if any(item.startswith("memory:") for item in kept):
        return " ".join(kept)
    if requested:
        raise InvalidScopeError(description="The requested scope is not allowed for this client.")
    raise InvalidGrantError(
        description="The scope of this grant is not allowed for this client; authorize again."
    )


def check_code_challenge(payload: Any, client: OAuth2Client, required: bool) -> None:
    """Validate the PKCE parameters of an authorization request (RFC 7636).

    ``code_challenge_method`` must be ``S256``, the one method the metadata
    advertises; an omitted method means ``plain`` (RFC 7636 §4.3). When
    ``required`` is set, a public client (``token_endpoint_auth_method="none"``)
    must send a ``code_challenge``: the token endpoint requires its verifier.

    Args:
        payload: The authorization request payload.
        client: The requesting client.
        required: Whether PKCE is enforced (``settings.oauth_pkce_required``).

    Raises:
        InvalidRequestError: The parameters break a rule above
            (RFC 7636 §4.4.1).
    """
    challenge = payload.data.get("code_challenge")
    method = payload.data.get("code_challenge_method")
    if not challenge and not method:
        if required and client.token_endpoint_auth_method == "none":  # noqa: S105 — not a credential
            raise InvalidRequestError(
                "Missing 'code_challenge'. Public clients must use PKCE with S256."
            )
        return
    if not challenge:
        raise InvalidRequestError("Missing 'code_challenge'")
    for name in ("code_challenge", "code_challenge_method"):
        if len(payload.datalist.get(name, [])) > 1:
            raise InvalidRequestError(f"Multiple '{name}' in request.")
    if not CODE_CHALLENGE_PATTERN.match(challenge):
        raise InvalidRequestError("Invalid 'code_challenge'")
    if method != PKCE_METHOD:
        raise InvalidRequestError("Unsupported 'code_challenge_method'. Only S256 is supported.")


def validate_authorization_parameters(
    client: OAuth2Client, payload: Any, host_profile: str = DEFAULT_PROFILE_ID
) -> str:
    """Apply the authorization request rules before the consent page is shown.

    The consent submission runs the same rules through the grant (scope, then
    PKCE when enforced, then ``resource``), so a request the page would accept
    is one the grant accepts.

    Args:
        client: The requesting client (its ``redirect_uri`` already checked).
        payload: The authorization request payload.
        host_profile: The id of the host profile the request belongs to (#3407).
            An additional profile: ``resource`` must name that profile's own
            MCP resource when it is sent (:func:`requested_resource`).

    Returns:
        The granted scope.

    Raises:
        OAuth2Error: ``invalid_scope``, ``invalid_request`` or
            ``invalid_target``.
    """
    scope = granted_scope(payload.data.get("scope"), client_registered_scope(client))
    _raise_if_no_scope(scope)
    if get_settings().oauth_pkce_required:
        check_code_challenge(payload, client, required=True)
    requested_resource(payload, host_profile)
    return scope


class S256CodeChallenge(CodeChallenge):
    """PKCE (RFC 7636) with ``S256`` as the only transformation.

    At the authorization endpoint the request must follow
    :func:`check_code_challenge`. At the token endpoint the verifier is
    checked against the stored challenge with ``S256``; a code stored with any
    other method yields ``invalid_grant``.
    """

    SUPPORTED_CODE_CHALLENGE_METHOD = [PKCE_METHOD]
    CODE_CHALLENGE_METHODS = {PKCE_METHOD: compare_s256_code_challenge}

    def validate_code_challenge(self, grant: Any, redirect_uri: Any = None) -> None:
        """Authorization-endpoint hook (``after_validate_authorization_request_payload``)."""
        check_code_challenge(grant.request.payload, grant.request.client, self.required)

    def validate_code_verifier(self, grant: Any, result: Any = None) -> None:
        """Token-endpoint hook (``after_validate_token_request``).

        Raises:
            InvalidRequestError: The verifier is missing or malformed, or sent
                for a code issued without a challenge.
            InvalidGrantError: The verifier does not match the challenge.
        """
        request = grant.request
        verifier = request.form.get("code_verifier")
        # A public client must always prove possession (RFC 7636 §4.5).
        if self.required and request.auth_method == "none" and not verifier:
            raise InvalidRequestError("Missing 'code_verifier'")

        authorization_code = request.authorization_code
        challenge = self.get_authorization_code_challenge(authorization_code)
        if not challenge and not verifier:
            return
        # RFC 9700 §4.8: a code issued without a challenge is not exchanged
        # with a verifier (as Authlib's CodeChallenge does from 1.8).
        if not challenge:
            raise InvalidRequestError(
                "The authorization request had no 'code_challenge', "
                "but a 'code_verifier' was provided."
            )
        if not verifier:
            raise InvalidRequestError("Missing 'code_verifier'")
        if not CODE_VERIFIER_PATTERN.match(verifier):
            raise InvalidRequestError("Invalid 'code_verifier'")

        method = self.get_authorization_code_challenge_method(authorization_code)
        if method != PKCE_METHOD or not compare_s256_code_challenge(verifier, challenge):
            raise InvalidGrantError(description="Code challenge failed.")


def browser_session_is_live(session_id: str | None, user_id: str) -> bool:
    """Is ``user_id`` still signed in on browser session ``session_id``?

    The check a grant writer runs AFTER it has taken the owner's ``users``
    row ``FOR KEY SHARE`` (#1770): a password reset deletes the account's
    sessions before it commits and releases its ``FOR UPDATE``, so a writer
    that waited on the lock asks this and is told no. Membership is judged
    the way the reset judges it (any account on the session, not only the
    active one — a tab that switched accounts mid-consent does not refuse a
    user who is still signed in), without refreshing the session's TTL.
    Fails closed: no cookie, no session store, no session, not a member → False.
    """
    if not session_id:
        return False
    manager = get_session_manager()
    if manager is None:
        logger.error("grant_session_check_unavailable", user_id=user_id)
        return False
    return bool(manager.session_holds_user(session_id, user_id))


class TemporarilyUnavailableError(OAuth2Error):
    """RFC 6749 §4.1.2.1 ``temporarily_unavailable``.

    Raised when the owner row was held too long, when the access rows of an
    additional host profile could not be read at a refresh (#3407) or a code
    exchange (#3418), and when a grant that had to be ended could not be (#3410).
    """

    error = "temporarily_unavailable"


class OwnerLockTimeout(Exception):
    """The owner's ``users`` row stayed locked for longer than a grant may wait."""


# How long a grant writer waits on the owner's row. A reset or an erasure
# holds it for the length of its transaction; a writer that waits longer
# than this is parked on a worker thread for nothing the client can use, so
# it gives up and the client retries. Postgres syntax; the sync engine is
# Postgres everywhere but the SQLite unit fixtures, which skip the SET.
#
# The bound covers the owner row only (#1878): ``share_lock_owner`` resets
# ``lock_timeout`` once the row is locked, as ``connector_provisioning`` and
# ``quota_service`` do after their own bounded lock. The alternative — keep
# the bound for the rest of the transaction and map lock-not-available on
# every later lock (the device-code row in ``_confirm_device_sync``, the
# grant rows) to the same 503 — was not taken: each caller would need its own
# mapping, and a later lock that timed out without one surfaces as a 500.
_GRANT_LOCK_TIMEOUT_SQL = text("SET LOCAL lock_timeout = '5000ms'")
_GRANT_LOCK_TIMEOUT_RESET_SQL = text("SET LOCAL lock_timeout = '0'")
_PG_LOCK_NOT_AVAILABLE = "55P03"


def share_lock_owner(session: Session, user_id: str) -> bool:
    """``users FOR KEY SHARE`` for ``user_id``, waiting at most the grant timeout.

    Returns whether the row exists (an erasure deletes it inside the
    transaction that held it). Raises ``OwnerLockTimeout`` when the wait ran
    out; any other database error propagates.

    The timeout applies to this lock only: on return ``lock_timeout`` is back
    to ``0`` for the rest of the caller's transaction (#1878). It is not reset
    when the lock fails — the failed statement aborted the transaction, and
    the caller's rollback discards the ``SET LOCAL``.
    """
    bounded = session.get_bind().dialect.name == "postgresql"
    if bounded:
        session.execute(_GRANT_LOCK_TIMEOUT_SQL)
    try:
        owner = (
            session.query(User.user_id)
            .filter_by(user_id=user_id)
            .with_for_update(read=True, key_share=True)
            .first()
        )
    except OperationalError as exc:
        if getattr(exc.orig, "pgcode", None) == _PG_LOCK_NOT_AVAILABLE:
            raise OwnerLockTimeout() from exc
        raise
    if bounded:
        session.execute(_GRANT_LOCK_TIMEOUT_RESET_SQL)
    return owner is not None


class GrantNotEnded(Exception):
    """A grant could not be ended; the transaction was rolled back and nothing changed."""


def end_grant(session: Session, user_id: str, *, host_profile: str, grant_id: uuid.UUID) -> int:
    """End one grant of an additional host profile and commit (#3410).

    The caller must hold no row lock: the owner's row is taken ``FOR UPDATE``
    here, before any grant row, and a lock taken earlier in the transaction can
    close a cycle with a refresh in flight.

    Unlike ``share_lock_owner`` the lock timeout stays set for the whole
    transaction: every statement of it runs under the one handler below, so a
    later lock that times out is reported in the same way. The commit or the
    rollback discards it.

    Returns:
        The token rows revoked; zero when the grant was already ended.

    Raises:
        GrantNotEnded: A lock was not granted in time or the database failed.
    """
    try:
        if session.get_bind().dialect.name == "postgresql":
            session.execute(_GRANT_LOCK_TIMEOUT_SQL)
        tokens = revoke_grant_sync(session, user_id, host_profile=host_profile, grant_id=grant_id)
        session.commit()
    except SQLAlchemyError as exc:
        session.rollback()
        timed_out = getattr(getattr(exc, "orig", None), "pgcode", None) == _PG_LOCK_NOT_AVAILABLE
        logger.error(
            "oauth_grant_revocation_failed",
            profile=host_profile,
            reason="lock_timeout" if timed_out else "database_error",
            error_type=type(exc).__name__,
        )
        raise GrantNotEnded() from exc
    return tokens


class _OAuthUser:
    """Minimal user object for Authlib grant interfaces.

    Provides both ``user_id`` attribute (used by ``save_token``) and
    ``get_user_id()`` method (used by ``DeviceCodeGrant.query_user_grant``).
    ``session_id`` is the browser session the consent was given in;
    ``save_authorization_code`` re-checks it under the owner lock (#1770).

    ``consent_opened_at`` (naive UTC, whole seconds) and ``consent_client_state``
    say when the consent page was opened and which client state it showed
    (#3413). The authorize route of an additional host profile sets them once it
    has accepted the page's token; on the default profile they stay ``None``.
    """

    consent_opened_at: datetime | None
    consent_client_state: str | None

    def __init__(self, user_id: str = "", email: str | None = None, session_id: str | None = None):
        self.user_id = user_id
        self.email = email
        self.session_id = session_id
        self.consent_opened_at = None
        self.consent_client_state = None

    def get_user_id(self) -> str:
        return self.user_id

    def session_is_live(self) -> bool:
        return browser_session_is_live(self.session_id, self.user_id)


# ============================================================================
# Query Functions (Required by Authlib)
# ============================================================================


def decode_basic_client_credentials(header: str) -> tuple[str, str] | None:
    """Decode an ``Authorization: Basic`` header into (client_id, secret).

    RFC 6749 §2.3.1: both parts are form-urlencoded before base64 encoding.
    A NUL in either part is refused here: the database driver rejects it in
    a query parameter, so it would otherwise surface as a server error.

    Args:
        header: The ``Authorization`` header value.

    Returns:
        The decoded credentials, or None when the scheme is not Basic.

    Raises:
        ValueError: The header is not valid Basic credentials.
    """
    scheme, _, value = header.partition(" ")
    if scheme.lower() != "basic":
        return None
    try:
        decoded = base64.b64decode(value.strip(), validate=True).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError) as e:
        raise ValueError("malformed Basic credentials") from e
    client_id, sep, secret = decoded.partition(":")
    if not sep or not client_id:
        raise ValueError("malformed Basic credentials")
    client_id, secret = unquote_plus(client_id), unquote_plus(secret)
    if "\x00" in client_id or "\x00" in secret:
        raise ValueError("malformed Basic credentials")
    return client_id, secret


def authenticate_client_secret_basic(query_client: Any, request: Any) -> Any:
    """Authlib's ``client_secret_basic`` method with a strict header decoder (#2778).

    Authlib's own decoder lets a non-UTF-8 or non-ASCII header escape as an
    exception, which the token endpoint answered with a 500. Here a malformed
    header is ``invalid_client`` (401, RFC 6749 §5.2), decoded the same way as
    at the revocation and introspection endpoints.

    Args:
        query_client: Authlib's client lookup.
        request: The OAuth2 request (its ``headers`` are read).

    Returns:
        The client whose secret matches, or None when the request carries no
        usable Basic credentials (another method may still authenticate it).

    Raises:
        InvalidClientError: The header is malformed or names an unknown client.
    """
    header = request.headers.get("Authorization")
    if not header:
        return None
    try:
        credentials = decode_basic_client_credentials(header)
    except ValueError:
        raise InvalidClientError(
            status_code=401, description="Malformed client credentials."
        ) from None
    if credentials is None:
        return None
    client_id, secret = credentials
    if not secret:
        return None
    client = query_client(client_id)
    if not client:
        raise InvalidClientError(
            status_code=401, description="The client does not exist on this server."
        )
    if client.check_client_secret(secret):
        return client
    return None


def query_client(session: Session, client_id: str, *, host_profile: str) -> OAuth2Client | None:
    """Query OAuth2 client by client_id.

    Required by Authlib.

    Args:
        session: SQLAlchemy session
        client_id: Client identifier
        host_profile: The profile the server was created for; a client of another
            profile is None and is logged as an unknown id (#3406).

    Returns:
        OAuth2Client or None (also for a ``client_id`` holding a NUL, which no
        client has and which the Postgres driver would refuse with an error)
    """
    if "\x00" in client_id:
        return None
    client = load_client_sync(session, client_id, host_profile=host_profile)
    # An unmatched ``client_id`` is client free text, so it is not logged (#3208).
    known_id = client.client_id if client is not None else "<unknown>"
    logger.info(f"query_client: client_id={known_id}, found={client is not None}")

    return client


def _read_again(session: Session, client: OAuth2Client) -> bool:
    """Load the present columns of ``client``; False when its row is gone."""
    try:
        session.refresh(client)
    except RowNotLoadedError:
        return False
    return True


def _refuse_stale_consent(
    session: Session, user: Any, client: OAuth2Client, host_profile: str, redirect_uri: Any
) -> None:
    """Refuse an approval whose consent page is no longer valid (#3413).

    Nothing is asked on the default profile. The caller holds the owner's row
    (``share_lock_owner``) and has written nothing: a revocation it waited for is
    committed, and the statement below sees it.

    The route compared the client state when it accepted the page. It is
    compared once more here with the client read again: the row ``client`` holds
    was loaded before the caller waited for the owner's row.

    Raises:
        AccessDeniedError: The approval has no consent state, the client changed,
            or a connection of the account to the client was revoked since the
            page was opened.
    """
    if host_profile == DEFAULT_PROFILE_ID:
        return
    client_id = client.client_id
    opened_at = getattr(user, "consent_opened_at", None)
    shown = getattr(user, "consent_client_state", None)
    if not opened_at or not shown:
        reason = "no_consent_state"
    elif not _read_again(session, client) or client_state_digest(client) != shown:
        reason = "client_changed"
    elif grant_revoked_since_sync(
        session,
        user_id=user.user_id,
        client_id=client_id,
        row_profile=stored_profile(host_profile),
        since=opened_at,
    ):
        reason = "revoked_since_consent"
    else:
        return
    logger.warning(
        "authorization_code_refused",
        client_id=client_id,
        user_id=user.user_id,
        reason=reason,
    )
    raise AccessDeniedError(
        description="The consent page is no longer valid.", redirect_uri=redirect_uri
    )


def _add_issuance_row(
    session: Session, request: Any, *, user_id: str, client_id: str, grant_type: str | None
) -> None:
    """Add the ``oauth_token_issued`` row beside the token (#3164).

    In the token's own transaction, so a row is committed only with an issued
    token. The token's writes are flushed first and the row is inserted in a
    savepoint of its own: a row that cannot be written is logged and rolled
    back alone, and the token is still issued (a failed audit write never
    fails a sign-in).
    """
    # The token's own writes: a failure here is the token's, and raises.
    session.flush()
    try:
        row = sign_in_records.token_issued_row(
            user_id=user_id,
            client_id=client_id,
            grant_type=grant_type,
            request=getattr(request, "_request", None),
        )
        with session.begin_nested():
            session.add(row)
    except Exception as exc:
        logger.error("oauth_token_issued_row_failed", error_type=type(exc).__name__)


def save_token(
    token: dict[str, Any],
    request: OAuth2Request,
    session: Session,
    resource: str | None = None,
    grant_type: str | None = None,
    grant_id: uuid.UUID | None = None,
    row_profile: str | None = None,
) -> None:
    """Save access token to database.

    Required by Authlib.

    Args:
        token: Token data from Authlib
        request: OAuth2 request object
        session: SQLAlchemy session
        resource: The token's audience (RFC 8707), as settled by the grant
            while it validated the token request; ``None`` for no audience.
        grant_type: The grant that issues the token, for its audit row (#3164).
        grant_id: The id of the approval the token descends from (#3407);
            ``None`` for a token whose code, device code or refreshed token has
            none.
        row_profile: What the row stores for the host profile of the server
            (#3407): ``None`` for the default profile.
    """
    # Extract client and user from request. Authlib types request.client as
    # ClientMixin; the runtime object is our OAuth2Client.
    client_id = cast(OAuth2Client, request.client).client_id
    user_id = getattr(getattr(request, "user", None), "user_id", None)

    # Fall back to the user of the credential being exchanged.
    if not user_id:
        user_id = getattr(getattr(request, "credential", None), "user_id", None)

    if not user_id:
        logger.error("Cannot save token: user_id not found in request")
        raise ValueError("User ID required for token issuance")

    storage_mode = issuance_storage_mode(session)
    # Keep the response dict raw: credentials are disclosed once to the client.
    # Only persistence changes after the compatible fleet has been drained.
    oauth_token = OAuth2Token(
        client_id=client_id,
        user_id=user_id,
        token_type=token.get("token_type", "Bearer"),
        access_token=(
            hash_oauth_token(token["access_token"])
            if storage_mode == "hashed"
            else token["access_token"]
        ),
        refresh_token=(
            hash_oauth_token(token.get("refresh_token"))
            if storage_mode == "hashed"
            else token.get("refresh_token")
        ),
        scope=token.get("scope", ""),
        expires_in=token.get("expires_in", 3600),
        resource=resource,  # RFC 8707 audience (Issue #157, #1686)
        revoked=False,
    )
    # #3407: the host profile the token was issued on (None is the default
    # profile) and the approval it descends from.
    oauth_token.host_profile = row_profile
    oauth_token.grant_id = grant_id

    session.add(oauth_token)
    _add_issuance_row(
        session,
        request,
        user_id=user_id,
        client_id=client_id,
        grant_type=grant_type or getattr(request, "grant_type", None),
    )
    session.commit()

    logger.info(
        f"Token saved: client={client_id}, user={user_id}, "
        f"expires_in={token.get('expires_in', 3600)}s, resource={resource}"
    )


# ============================================================================
# Token Generation Helper (Issue #141)
# ============================================================================


def _generate_token_with_expiry(
    grant_type: str, client: OAuth2Client, expires_in: int, scope: str
) -> dict[str, Any]:
    """Generate OAuth2 token with explicit expiration.

    Issue #141: Common token generation logic to avoid DRY violation.

    Args:
        grant_type: Grant type (authorization_code, refresh_token)
        client: OAuth2Client instance
        expires_in: Token expiration in seconds
        scope: Scope string

    Returns:
        Token dict with access_token, refresh_token, expires_in, etc.
    """
    token = {
        "token_type": "Bearer",
        "access_token": secrets.token_urlsafe(32),
        "expires_in": expires_in,
        "scope": scope,
        "refresh_token": secrets.token_urlsafe(32),
    }

    logger.info(
        f"Token generated: grant={grant_type}, client={client.client_id}, expires_in={expires_in}s"
    )

    return token


class _ResourceBoundGrant:
    """Hands the audience a grant settled for its token to ``save_token``.

    Each grant sets ``token_resource`` while it validates the token request
    (RFC 8707), and the issued token is stored with that audience.
    """

    #: Audience of the token being issued; ``None`` issues it without one.
    token_resource: str | None = None

    #: Scope of the token being issued when it differs from the grant's
    #: (:func:`deployment_scope_cap`); ``None`` keeps the grant's.
    token_scope: str | None = None

    #: #3407: the grant id of the code, device code or token being exchanged;
    #: the issued token carries it. ``None`` when that row has none.
    token_grant_id: uuid.UUID | None = None

    def save_token(self, token: dict[str, Any]) -> None:
        grant = cast(Any, self)
        save_token(
            token,
            grant.request,
            grant.server.db_session,
            resource=self.token_resource,
            grant_type=getattr(grant, "GRANT_TYPE", None),
            grant_id=self.token_grant_id,
            row_profile=stored_profile(grant.server.host_profile),
        )


# ============================================================================
# Authorization Code Grant
# ============================================================================


def _refuse_without_profile_access(
    session: Session,
    credential: OAuth2AuthorizationCode | OAuth2Token,
    host_profile: str,
    event: str,
    **fields: Any,
) -> None:
    """Refuse a token request whose account may not use the additional host profile.

    Nothing is asked on the default profile. The caller has proven the credential,
    holds its row lock and has written nothing: a refusal changes no row.
    ``event`` and ``fields`` name the log line of a refusal.

    Raises:
        InvalidGrantError: The decision is ``refuse`` or ``start``.
        TemporarilyUnavailableError: The access rows could not be read.
    """
    if host_profile == DEFAULT_PROFILE_ID:
        return
    outcome = profile_access_sync(credential.user_id, host_profile=host_profile, db=session)
    if outcome == "allow":
        return
    logger.warning(event, outcome=outcome, client_id=credential.client_id, **fields)
    if outcome == "unavailable":
        raise TemporarilyUnavailableError()
    raise InvalidGrantError()


class AuthorizationCodeGrant(_ResourceBoundGrant, grants.AuthorizationCodeGrant):
    """Authorization Code Grant implementation.

    Implements RFC 6749 Section 4.1 (Authorization Code Grant) with
    support for both confidential and public clients.

    Issue #157: Public Client support for ChatGPT/Claude Web UI.

    Flow:
        1. Client requests authorization: GET /api/v1/oauth/authorize
        2. User consents
        3. Server issues authorization code
        4. Client exchanges code for token: POST /api/v1/oauth/token
        5. Server validates code and issues access token

    Security:
        - Confidential clients: client_secret required
        - Public clients: PKCE (code_verifier) required, client_secret optional
        - PKCE accepts ``S256`` only (``S256CodeChallenge``)
        - Granted scope: requested ∩ registered ∩ advertised (``granted_scope``)
        - ``resource`` (RFC 8707) must be this server's MCP resource; the
          code carries it and the token takes it as its audience
        - On an additional host profile the code's account must still be allowed
          to use the profile (#3418)
        - Authorization codes expire after 10 minutes
        - Codes are single-use (deleted after exchange)
        - Client secret required (confidential clients only)
    """

    # Token endpoint auth methods (Issue #157: Public Client + PKCE support)
    TOKEN_ENDPOINT_AUTH_METHODS = _TOKEN_ENDPOINT_AUTH_METHODS
    TOKEN_EXPIRES_IN = 3600

    def validate_requested_scope(self) -> None:
        """Refuse a request that would be granted no scope (RFC 6749 §3.3).

        Authlib calls this while it validates the authorization request, so an
        error here is reported by redirect to the client.

        Raises:
            InvalidScopeError: No requested scope can be granted.
        """
        client = cast(OAuth2Client, self.request.client)
        _raise_if_no_scope(
            granted_scope(self.request.payload.scope, client_registered_scope(client))
        )

    def validate_authorization_request(self) -> str:
        """Validate the authorization request, then its ``resource`` (RFC 8707).

        Returns:
            The validated redirect URI.

        Raises:
            OAuth2Error: The request is invalid; ``invalid_target`` when the
                ``resource`` is not this server's MCP resource.
        """
        redirect_uri = super().validate_authorization_request()
        try:
            requested_resource(self.request.payload, self.server.host_profile)
        except OAuth2Error as error:
            error.redirect_uri = redirect_uri
            raise
        return redirect_uri

    def validate_token_request(self) -> None:
        """Validate the code exchange and settle the token's audience.

        The audience is the ``resource`` the authorization request carried
        with the code, or else the token request's (RFC 8707 §2.2); see
        :func:`settle_audience`.

        Raises:
            OAuth2Error: The request is invalid; ``invalid_target`` when the
                token request's ``resource`` is not this server's MCP resource
                or differs from the code's; ``invalid_grant`` or
                ``temporarily_unavailable`` when the code's account may not
                use the additional host profile, or its access rows cannot be
                read (#3418).
        """
        super().validate_token_request()
        code = cast(OAuth2AuthorizationCode, self.request.authorization_code)
        # #3418: before the audience, as at a refresh. The code row stays on a refusal.
        _refuse_without_profile_access(
            self.server.db_session,
            code,
            self.server.host_profile,
            "oauth_exchange_profile_access_refused",
            profile=self.server.host_profile,
        )
        self.token_resource = settle_audience(
            requested_resource(self.request.payload, self.server.host_profile),
            code.resource,
            self.server.host_profile,
        )
        self.token_grant_id = code.grant_id
        self.token_scope = deployment_scope_cap(
            cast(OAuth2Client, self.request.client), code.get_scope(), requested=False
        )

    def generate_token(
        self,
        user=None,
        scope=None,
        grant_type=None,
        expires_in=None,
        include_refresh_token=True,
    ) -> dict[str, Any]:
        client = self.request.client
        if expires_in is None:
            expires_in = self.TOKEN_EXPIRES_IN
        if grant_type is None:
            grant_type = self.GRANT_TYPE
        if self.token_scope is not None:
            scope = self.token_scope
        return _generate_token_with_expiry(grant_type, client, expires_in, scope)

    def save_authorization_code(self, code: str, request: OAuth2Request) -> OAuth2AuthorizationCode:
        """Save authorization code to database.

        Called by Authlib after user authorization, once the request has
        passed ``validate_authorization_request``. The code stores what that
        validated request carried: the granted scope, the PKCE challenge and
        the ``resource`` (RFC 8707) the token will be bound to.

        Args:
            code: Generated authorization code
            request: OAuth2 request object

        Returns:
            Saved OAuth2AuthorizationCode instance
        """
        # Extract data from request (Authlib ClientMixin → OAuth2Client narrow).
        client = cast(OAuth2Client, request.client)
        client_id = client.client_id
        user_id = getattr(getattr(request, "user", None), "user_id", None)
        payload = request.payload
        request_data = payload.data

        scope = granted_scope(request_data.get("scope"), client_registered_scope(client))
        code_challenge = request_data.get("code_challenge")
        code_challenge_method = request_data.get("code_challenge_method")
        resource = requested_resource(payload, self.server.host_profile)

        logger.info(
            "authorization_code_data",
            resource=resource,
            code_challenge_present=code_challenge is not None,
        )

        if not user_id:
            logger.error("Cannot save authorization code: user_id not found")
            raise ValueError("User ID required for authorization")

        # #1770: serialize with a password reset or an account erasure, then
        # make sure the consent is still backed by a live session of a user
        # who still exists. The owner's ``users`` row is share-locked first
        # (users → codes, the order every grant path keeps; see
        # services/oauth_grant_revocation.py). A reset that got there first
        # holds it FOR UPDATE until it has deleted the codes AND the browser
        # sessions, so once this lock is granted a vanished session means the
        # reset ran; an erasure deletes the row itself. Either way: write
        # nothing and send the client access_denied — with the redirect URI
        # the request validated, so Authlib answers with the redirect and not
        # a bare error body — instead of a code the revocation could not see.
        # A consent that locked first commits before the reset's DELETE,
        # which then covers it.
        # Authlib copies the request's state onto the error before it builds
        # the redirect, so only the redirect URI is passed here.
        redirect_uri = request_data.get("redirect_uri")
        try:
            owner_exists = share_lock_owner(self.server.db_session, user_id)
        except OwnerLockTimeout:
            logger.warning(
                "authorization_code_refused",
                client_id=client_id,
                user_id=user_id,
                reason="owner_lock_timeout",
            )
            raise TemporarilyUnavailableError(
                description="The account is being updated; please try again.",
                redirect_uri=redirect_uri,
            ) from None
        check = getattr(request.user, "session_is_live", None)
        if not owner_exists or check is None or not check():
            logger.warning(
                "authorization_code_refused",
                client_id=client_id,
                user_id=user_id,
                reason="session_gone" if owner_exists else "user_gone",
            )
            raise AccessDeniedError(
                description="The session is no longer valid.", redirect_uri=redirect_uri
            )
        _refuse_stale_consent(
            self.server.db_session, request.user, client, self.server.host_profile, redirect_uri
        )

        # Create authorization code record (expires in 10 minutes)
        auth_code = OAuth2AuthorizationCode(
            code=code,
            client_id=client_id,
            user_id=user_id,
            redirect_uri=request_data.get("redirect_uri"),
            scope=scope,
            code_challenge=code_challenge,
            code_challenge_method=code_challenge_method,
            resource=resource,  # RFC 8707 (Issue #157, #1686)
            auth_time=utcnow(),
            expires_at=utcnow() + timedelta(seconds=600),  # 10 min
        )
        # #3407: the profile the code was issued on, and the id of this approval.
        auth_code.host_profile = stored_profile(self.server.host_profile)
        auth_code.grant_id = uuid.uuid4()

        self.server.db_session.add(auth_code)
        self.server.db_session.commit()

        logger.info(f"Authorization code saved: client={client_id}, user={user_id}, scope={scope}")

        return auth_code

    def query_authorization_code(
        self, code: str, client: OAuth2Client
    ) -> OAuth2AuthorizationCode | None:
        """Query authorization code from database.

        Called by Authlib during token exchange. The row is locked
        (``SELECT ... FOR UPDATE``) until the exchange commits, so a concurrent
        exchange of the same code waits for it and then finds no code.

        On an additional host profile a code approved before the client row
        changed is refused like an unknown one, and its row stays until it
        expires (#3413). The comparison is by whole seconds, since the two times
        come from two clocks:

        - ``updated_at`` is the start time of the transaction that wrote the row;
        - a changed secret alone writes no row, so the code stays valid. The client
          is authenticated before the code is read, so the exchange needs the new
          secret;
        - any other write of the row refuses the pending codes, which live for at
          most ten minutes.

        Args:
            code: Authorization code
            client: OAuth2Client instance

        Returns:
            OAuth2AuthorizationCode or None
        """
        # #3407: a row of another host profile is not found.
        auth_code = (
            self.server.db_session.query(OAuth2AuthorizationCode)
            .filter_by(code=code, client_id=client.client_id)
            .filter(
                OAuth2AuthorizationCode.host_profile.is_not_distinct_from(
                    stored_profile(self.server.host_profile)
                )
            )
            .with_for_update()
            .first()
        )

        # Check expiration
        if auth_code and auth_code.is_expired():
            logger.warning("oauth_authorization_code_expired", client_id=client.client_id)
            return None

        if (
            auth_code
            and self.server.host_profile != DEFAULT_PROFILE_ID
            and client.updated_at is not None
            and client.updated_at >= auth_code.auth_time.replace(microsecond=0)
        ):
            logger.warning("oauth_authorization_code_client_changed", client_id=client.client_id)
            return None

        return auth_code

    def save_token(self, token: dict[str, Any]) -> None:
        """Consume the authorization code and store the token in one transaction.

        The code row is deleted first and the delete must remove exactly that
        row, so of two exchanges of one code only one issues a token.

        Raises:
            InvalidGrantError: The code was consumed by another exchange.
        """
        code = cast(OAuth2AuthorizationCode, self.request.authorization_code)
        client_id = code.client_id
        session = self.server.db_session
        consumed = (
            session.query(OAuth2AuthorizationCode)
            .filter_by(id=code.id)
            .delete(synchronize_session=False)
        )
        if consumed != 1:
            session.rollback()
            logger.warning("authorization_code_already_consumed", client_id=client_id)
            raise InvalidGrantError("Invalid 'code' in request.")
        super().save_token(token)
        logger.info("authorization_code_consumed", client_id=client_id)

    def delete_authorization_code(self, authorization_code: OAuth2AuthorizationCode) -> None:
        """Called by Authlib after a successful exchange.

        Nothing is left to do: :meth:`save_token` deleted the code in the
        transaction that stored the token.

        Args:
            authorization_code: The exchanged code (no longer in the database).
        """

    def authenticate_user(self, authorization_code: OAuth2AuthorizationCode) -> Any:
        """Get user from authorization code.

        Called by Authlib to attach user to token request.

        Args:
            authorization_code: OAuth2AuthorizationCode instance

        Returns:
            User object (must have user_id attribute)
        """

        return _OAuthUser(user_id=authorization_code.user_id)


# ============================================================================
# Refresh Token Grant
# ============================================================================


def _refuse_refresh_without_profile_access(
    session: Session, credential: OAuth2Token, host_profile: str
) -> None:
    """Refuse a refresh whose account may not use the additional host profile (#3407).

    Nothing is asked on the default profile or with
    ``OAUTH_REFRESH_PROFILE_ACCESS_CHECK`` off. The caller holds the row locks
    of the refresh and has written nothing: a refusal changes no row.

    Raises:
        InvalidGrantError: The decision is ``refuse`` or ``start``.
        TemporarilyUnavailableError: The access rows could not be read.
    """
    if host_profile == DEFAULT_PROFILE_ID:
        return
    if not get_settings().oauth_refresh_profile_access_check:
        return
    _refuse_without_profile_access(
        session, credential, host_profile, "oauth_refresh_profile_access_refused"
    )


def _end_reused_grant(
    session: Session, credential: OAuth2Token, host_profile: str, seconds_since_rotation: int
) -> None:
    """End the grant of a rotated refresh token its client presented again (#3410).

    ``host_profile`` is an additional one. The read that found the token holds
    the owner's row ``FOR KEY SHARE``; it is rolled back first and the grant is
    ended in a transaction that starts with that row ``FOR UPDATE``. The new
    token of a refresh that was in flight is then seen too. A token without a
    grant id is only refused.

    Raises:
        TemporarilyUnavailableError: The grant could not be ended.
    """
    # Read first: the rollback expires the row.
    user_id, client_id, grant_id = credential.user_id, credential.client_id, credential.grant_id
    if grant_id is None:
        return
    session.rollback()
    try:
        tokens = end_grant(session, user_id, host_profile=host_profile, grant_id=grant_id)
    except GrantNotEnded:
        raise TemporarilyUnavailableError() from None
    logger.warning(
        "oauth_grant_reuse_revoked",
        client_id=client_id,
        profile=host_profile,
        seconds_since_rotation=seconds_since_rotation,
        tokens=tokens,
    )


class RefreshTokenGrant(_ResourceBoundGrant, grants.RefreshTokenGrant):
    """Refresh Token Grant implementation.

    Implements RFC 6749 Section 6 (Refreshing an Access Token).

    Flow:
        1. Client sends refresh token: POST /api/v1/oauth/token
        2. Server validates refresh token
        3. Server issues new access token (and optionally new refresh token)

    Security:
        - Refresh tokens can be revoked independently
        - Refresh tokens are long-lived (no automatic expiration)
        - Client secret required for confidential clients
        - Rotation is atomic: one refresh per refresh token issues a token
        - On an additional host profile a rotated refresh token that is
          presented again ends its grant (#3410)
        - The requested scope cannot exceed the original grant
        - The new token keeps the audience of the refreshed one (RFC 8707);
          one without an audience may get one (``default_surface_audience``)
        - A Google connected-apps client (``keeps_refresh_token``, #2773)
          is not rotated: its refresh answers with the same refresh token
          and rewrites the access token of the same row
    """

    # Token endpoint auth methods (Issue #157: Public Client + PKCE support)
    TOKEN_ENDPOINT_AUTH_METHODS = _TOKEN_ENDPOINT_AUTH_METHODS
    TOKEN_EXPIRES_IN = 3600

    #: Whether this refresh keeps the refresh token (#2773), decided once per
    #: request from the authenticated client in ``validate_token_request``.
    keep_refresh_token: bool = False

    def validate_token_request(self) -> None:
        """Validate the refresh request and settle the new token's audience.

        The new token keeps the refreshed token's audience, stored as the
        published identifier when it names the MCP resource in any accepted
        form (a token may carry ``.../mcp/w/<id>`` or ``.../mcp?profile=...``
        from before). A token issued without one takes the request's
        ``resource``, which can only name this server's MCP resource and so
        narrows it. See :func:`settle_audience`.

        When neither names one, the token of a listed client gets the
        audience of :func:`default_surface_audience` (#3360). A stored
        audience is never changed by that rule, and the scope rules do not
        depend on it.

        Raises:
            OAuth2Error: The request is invalid; ``invalid_target`` when the
                ``resource`` is not this server's MCP resource or differs from
                the refreshed token's audience; ``invalid_grant`` or
                ``temporarily_unavailable`` when the token's account may not
                use the additional host profile, or its access rows cannot be
                read (#3407).
        """
        super().validate_token_request()
        credential = cast(OAuth2Token, self.request.refresh_token)
        _refuse_refresh_without_profile_access(
            self.server.db_session, credential, self.server.host_profile
        )
        client = cast(OAuth2Client, self.request.client)
        requested_audience = requested_resource(self.request.payload, self.server.host_profile)
        audience = settle_audience(
            requested_audience, credential.resource, self.server.host_profile
        )
        if (
            audience is None
            and not credential.resource
            and requested_audience is None
            and credential.client_id == client.client_id
        ):
            audience = default_surface_audience(client, self.server.host_profile)
        self.token_resource = audience
        self.token_grant_id = credential.grant_id
        self.keep_refresh_token = keeps_refresh_token(self.request.client)
        requested = self.request.payload.scope
        self.token_scope = deployment_scope_cap(
            cast(OAuth2Client, self.request.client),
            requested or credential.get_scope(),
            requested=bool(requested),
        )

    def issue_token(self, user: Any, refresh_token: OAuth2Token) -> dict[str, Any]:
        """Issue the new token; a kept refresh token is echoed back (#2773).

        Google's persistent linking asks for "the exact same Refresh Token in
        the JSON response". Only digests are stored, so the value is the one
        the client sent in this request, which found the row through
        ``token_lookup_values`` in :meth:`authenticate_refresh_token`.
        """
        token = cast(dict[str, Any], super().issue_token(user, refresh_token))
        if self.keep_refresh_token:
            token["refresh_token"] = self.request.form["refresh_token"]
        return token

    def generate_token(
        self,
        user=None,
        scope=None,
        grant_type=None,
        expires_in=None,
        include_refresh_token=True,
    ) -> dict[str, Any]:
        client = self.request.client
        if expires_in is None:
            expires_in = self.TOKEN_EXPIRES_IN
        if grant_type is None:
            grant_type = self.GRANT_TYPE
        if self.token_scope is not None:
            scope = self.token_scope
        return _generate_token_with_expiry(grant_type, client, expires_in, scope)

    def authenticate_refresh_token(self, refresh_token: str) -> OAuth2Token | None:
        """Query and validate refresh token.

        Called by Authlib during refresh token grant. The row is locked
        (``SELECT ... FOR UPDATE``) until the refresh commits, so a concurrent
        refresh with the same token waits for it and then finds it revoked.

        The owner's ``users`` row is locked first, ``FOR KEY SHARE`` (#1738): a
        password reset holds it exclusively while it revokes every token of
        the account, so a refresh either commits before the reset (whose
        revocation then covers the new token) or waits and finds this refresh
        token revoked. KEY SHARE conflicts only with ``FOR UPDATE`` and
        deletes, so ordinary updates of the user row are not held up. Every
        path that locks both takes the user first (the
        reset, and account erasure before it sweeps the tokens), so none of
        them can deadlock with this one.

        Only a token of the server's host profile is found (#3407); one of
        another profile is answered as an unknown token, with no lock and no
        log line.

        On an additional host profile a rotated token that its own client
        presents again ends the whole grant (#3410), in a transaction of its
        own that starts after the locks above are released.

        Args:
            refresh_token: Refresh token value

        Returns:
            OAuth2Token or None

        Raises:
            TemporarilyUnavailableError: The grant had to be ended and could
                not be; nothing changed.
        """
        session = self.server.db_session
        candidates = token_lookup_values(refresh_token)
        if not candidates:
            return None
        # #3407: a row of another host profile is not found.
        within = OAuth2Token.host_profile.is_not_distinct_from(
            stored_profile(self.server.host_profile)
        )
        owner = (
            session.query(OAuth2Token.user_id)
            .filter(OAuth2Token.refresh_token.in_(candidates), within)
            .scalar()
        )
        if owner is not None:
            session.query(User.user_id).filter_by(user_id=owner).with_for_update(
                read=True, key_share=True
            ).first()
        token = (
            session.query(OAuth2Token)
            .filter(OAuth2Token.refresh_token.in_(candidates), within)
            .with_for_update()
            .first()
        )

        # Validate token
        if token and token.is_refresh_token_active():
            return token

        if token:
            # ``revoked`` is set only by a grant revocation (password reset,
            # client deletion, removal of a member's credentials; erasure
            # deletes the rows); rotation stamps the timestamp alone
            # (save_token). A client's own RFC 7009 /revoke of the refresh
            # token stamps the timestamp alone too, so it also reads as
            # rotated: no column tells the two apart (#3208). On an additional
            # host profile both end the grant, so the two readings lead to the
            # same result (#3410).
            rotated_at = token.refresh_token_revoked_at
            rotated = rotated_at is not None and not token.revoked
            fields: dict[str, Any] = {}
            seconds_since_rotation = 0
            if rotated and rotated_at is not None:
                seconds_since_rotation = max(0, int((utcnow() - rotated_at).total_seconds()))
                fields["seconds_since_rotation"] = seconds_since_rotation
            logger.warning(
                "oauth_refresh_token_invalid",
                token_id=token.id,
                client_id=token.client_id,
                revoked=bool(token.revoked),
                rotated=rotated,
                **fields,
            )
            # The client is compared here: Authlib checks it only for a token
            # this method returns.
            if (
                self.server.host_profile != DEFAULT_PROFILE_ID
                and rotated
                and token.client_id == cast(OAuth2Client, self.request.client).client_id
            ):
                _end_reused_grant(session, token, self.server.host_profile, seconds_since_rotation)

        return None

    def authenticate_user(self, credential: OAuth2Token) -> Any:
        """Get user from refresh token.

        Called by Authlib to attach user to token request.

        Args:
            credential: OAuth2Token instance

        Returns:
            User object (must have user_id attribute)
        """

        return _OAuthUser(user_id=credential.user_id)

    def save_token(self, token: dict[str, Any]) -> None:
        """Revoke the refreshed pair and store the new one in one transaction.

        Refresh token rotation (RFC 6819 §5.2.2.3): the old access and refresh
        tokens are revoked by an update that must match exactly the unrevoked
        row, so of two refreshes with one refresh token only one issues a
        token.

        A kept refresh token (#2773) is handled by :meth:`_rewrite_access_token`
        instead: no rotation, the same row gets the new access token.

        Raises:
            InvalidGrantError: The refresh token was rotated by another request.
        """
        if self.keep_refresh_token:
            self._rewrite_access_token(token)
            return
        credential = cast(OAuth2Token, self.request.refresh_token)
        client_id, user_id = credential.client_id, credential.user_id
        session = self.server.db_session
        now = utcnow()
        revoked = (
            session.query(OAuth2Token)
            .filter(
                OAuth2Token.id == credential.id,
                OAuth2Token.refresh_token_revoked_at.is_(None),
            )
            .update(
                {
                    OAuth2Token.access_token_revoked_at: now,
                    OAuth2Token.refresh_token_revoked_at: now,
                },
                synchronize_session=False,
            )
        )
        if revoked != 1:
            session.rollback()
            logger.warning("refresh_token_already_rotated", client_id=client_id)
            raise InvalidGrantError()
        super().save_token(token)
        logger.info("oauth_refresh_token_rotated", client_id=client_id, user_id=user_id)

    def _rewrite_access_token(self, token: dict[str, Any]) -> None:
        """Store the new access token in the refreshed row, keeping its refresh token.

        Google connected apps (#2773): the row keeps its refresh token digest
        and stays unrevoked; the access token digest, ``issued_at`` (the same
        database clock as the INSERT default), lifetime, scope and audience
        are rewritten. The previous access token of the row stops working at
        once, as its digest is replaced; that is accepted (the client was
        asking for a new one). The row keeps its host profile and its grant id
        (#3407): neither is rewritten.

        The row is still locked ``FOR UPDATE`` by
        :meth:`authenticate_refresh_token` (after the owner's ``users`` row),
        so a second refresh with the same token waits for this commit, then
        succeeds too and replaces this access token in turn: a client that
        retries a refresh only loses the access token of the earlier answer.
        ``/revoke`` reads the row unlocked and revokes it with one UPDATE by
        id that waits for this commit and stamps both columns with
        ``COALESCE(existing, now)``, so a revocation racing this refresh
        also revokes the access token written here. The update matches only the
        unrevoked row (``refresh_token_revoked_at`` and ``revoked``); a
        refresh token revoked meanwhile is ``invalid_grant``.

        Raises:
            InvalidGrantError: The refresh token was revoked by another request.
        """
        credential = cast(OAuth2Token, self.request.refresh_token)
        client_id, user_id = credential.client_id, credential.user_id
        session = self.server.db_session
        storage_mode = issuance_storage_mode(session)
        access_token = (
            hash_oauth_token(token["access_token"])
            if storage_mode == "hashed"
            else token["access_token"]
        )
        rewritten = (
            session.query(OAuth2Token)
            .filter(
                OAuth2Token.id == credential.id,
                OAuth2Token.refresh_token_revoked_at.is_(None),
                OAuth2Token.revoked.is_(False),
            )
            .update(
                {
                    OAuth2Token.access_token: access_token,
                    OAuth2Token.access_token_revoked_at: None,
                    OAuth2Token.issued_at: func.now(),
                    OAuth2Token.expires_in: token.get("expires_in", self.TOKEN_EXPIRES_IN),
                    OAuth2Token.token_type: token.get("token_type", "Bearer"),
                    OAuth2Token.scope: token.get("scope", ""),
                    OAuth2Token.resource: self.token_resource,
                },
                synchronize_session=False,
            )
        )
        if rewritten != 1:
            session.rollback()
            logger.warning("refresh_token_kept_revoked", client_id=client_id)
            raise InvalidGrantError()
        _add_issuance_row(
            session, self.request, user_id=user_id, client_id=client_id, grant_type="refresh_token"
        )
        session.commit()
        logger.info("oauth_refresh_token_kept", client_id=client_id, user_id=user_id)

    def revoke_old_credential(self, credential: OAuth2Token) -> None:
        """Called by Authlib after issuing the new token pair.

        Nothing is left to do: :meth:`save_token` revoked the old pair in the
        transaction that stored the new one.

        Args:
            credential: The refreshed OAuth2Token.
        """


# ============================================================================
# Device Authorization Grant (RFC 8628, Issue #536)
# ============================================================================


class DeviceAuthorizationGrant(_ResourceBoundGrant, _DeviceCodeGrant):
    """Device Authorization Grant for CLI tools (Claude Code, etc.).

    Implements steps (E) and (F) of RFC 8628 — the polling loop where
    a CLI client repeatedly asks the token endpoint whether the user
    has completed browser-based authorization.
    """

    TOKEN_ENDPOINT_AUTH_METHODS = _TOKEN_ENDPOINT_AUTH_METHODS
    TOKEN_EXPIRES_IN = 3600

    def validate_token_request(self) -> None:
        """Validate the polling request; its ``resource`` sets the audience.

        Without a ``resource`` the token of a listed client gets the audience
        of :func:`default_surface_audience` (#3360), any other token none.

        Raises:
            OAuth2Error: The request is invalid or not yet approved;
                ``invalid_target`` when ``resource`` is not this server's MCP
                resource.
        """
        # Checked first so a polling client learns of it before approval.
        resource = requested_resource(self.request.payload, self.server.host_profile)
        super().validate_token_request()
        self.token_grant_id = cast(OAuth2DeviceCode, self.request.credential).grant_id
        self.token_resource = resource or default_surface_audience(
            self.request.client, self.server.host_profile
        )

    def generate_token(
        self,
        user=None,
        scope=None,
        grant_type=None,
        expires_in=None,
        include_refresh_token=True,
    ) -> dict[str, Any]:
        # Override required: Authlib's BaseGrant.generate_token delegates to
        # server.generate_token, which is intentionally unset on the wrapper
        # (see _register_grants — "Grant methods take precedence").
        client = self.request.client
        if expires_in is None:
            expires_in = self.TOKEN_EXPIRES_IN
        if grant_type is None:
            grant_type = self.GRANT_TYPE
        token = _generate_token_with_expiry(grant_type, client, expires_in, scope)

        # Attach identity (email + workspace) to the response body for SDK
        # display. Lawful basis: /device consent (RFC 8628 §3.3, APPI 第27条,
        # GDPR Art.6(1)(a)); recipient disclosure: Privacy Policy thirdParty
        # section. NOT security-bearing — do not use for authorization.
        # Workspace is User.current_workspace_id at grant time (point-in-time,
        # not consent-bound — OAuth2DeviceCode lacks a workspace column).
        # ``getattr`` default guards the contract verified by
        # tests/auth/test_device_code_grant.py: callers may pass ``user=None``
        # to assert the base token-shape; identity injection is skipped then.
        user_id = getattr(user, "user_id", None)
        if user_id:
            user_row = self.server.db_session.query(User).filter_by(user_id=user_id).first()
            if user_row:
                token["user_email"] = user_row.email
                if user_row.current_workspace_id:
                    # Filter out soft-deleted workspaces. Matches the project
                    # convention (services/workspace_service.py and others).
                    # The FK ondelete=SET NULL only covers hard deletes; soft
                    # deletes via Workspace.deleted_at would otherwise leak a
                    # stale workspace_id/name into the token response.
                    workspace = (
                        self.server.db_session.query(Workspace)
                        .filter_by(id=user_row.current_workspace_id)
                        .filter(Workspace.deleted_at.is_(None))
                        .first()
                    )
                    # #3423: only a workspace the request reaches is named.
                    if workspace and row_in_scope(workspace):
                        token["workspace_id"] = str(workspace.id)
                        token["workspace_name"] = workspace.name

        return token

    def save_token(self, token: dict[str, Any]) -> None:
        """Consume the device code and store the token in one transaction.

        A device code yields one token (RFC 8628 §3.5): the row is deleted by
        a delete that must remove exactly that row, so of two polls that both
        find the code approved only one issues a token.

        Raises:
            InvalidGrantError: The device code was used by another request.
        """
        credential = cast(OAuth2DeviceCode, self.request.credential)
        client_id = credential.client_id
        session = self.server.db_session
        consumed = (
            session.query(OAuth2DeviceCode)
            .filter_by(id=credential.id)
            .delete(synchronize_session=False)
        )
        if consumed != 1:
            session.rollback()
            logger.warning("device_code_already_used", client_id=client_id)
            raise InvalidGrantError("The device code has already been used.")
        super().save_token(token)
        logger.info("device_code_consumed", client_id=client_id)

    def query_device_credential(self, device_code: str) -> OAuth2DeviceCode | None:
        """Find a device code for a polling request.

        The row is locked (``SELECT ... FOR UPDATE``) until the poll's
        transaction ends, so a concurrent poll of the same code waits for it
        and, once a token was issued, finds no code.
        """
        # #3407: a row of another host profile is not found.
        return (
            self.server.db_session.query(OAuth2DeviceCode)
            .filter_by(device_code=device_code)
            .filter(
                OAuth2DeviceCode.host_profile.is_not_distinct_from(
                    stored_profile(self.server.host_profile)
                )
            )
            .with_for_update()
            .first()
        )

    def query_user_grant(self, user_code: str) -> tuple[Any, bool] | None:
        # #3407: a row of another host profile is not found.
        device = (
            self.server.db_session.query(OAuth2DeviceCode)
            .filter_by(user_code=user_code)
            .filter(
                OAuth2DeviceCode.host_profile.is_not_distinct_from(
                    stored_profile(self.server.host_profile)
                )
            )
            .first()
        )
        if device is None or device.is_expired():
            return None
        if device.denied_at is not None:
            return _OAuthUser(), False
        if device.authorized_at is not None and device.user_id:
            return _OAuthUser(user_id=device.user_id), True
        return None

    def should_slow_down(self, credential: OAuth2DeviceCode) -> bool:
        """Record this poll and tell whether it came before the interval (RFC 8628 §3.5).

        The poll time is written by an update that must match the code's row
        and is committed with the poll's response, which keeps the row locked
        until then.

        Raises:
            InvalidGrantError: The device code no longer exists.
        """
        now = utcnow()
        previous = credential.last_polled_at
        updated = (
            self.server.db_session.query(OAuth2DeviceCode)
            .filter_by(id=credential.id)
            .update({OAuth2DeviceCode.last_polled_at: now}, synchronize_session=False)
        )
        if updated != 1:
            raise InvalidGrantError("The device code is no longer valid.")
        # Keep the loaded row in step without scheduling another UPDATE.
        set_committed_value(credential, "last_polled_at", now)
        if previous is None:
            return False
        interval = get_settings().oauth_device_polling_interval
        return (now - previous).total_seconds() < interval


# ============================================================================
# Authorization Server Factory
# ============================================================================


#: #3407: the grant types registered when none are named: the default host profile's.
_DEFAULT_GRANT_TYPES: Final = (AUTHORIZATION_CODE, REFRESH_TOKEN, DEVICE_CODE)


class OAuth2AuthorizationServer:
    """OAuth2 Authorization Server wrapper.

    Encapsulates Authlib's AuthorizationServer with SQLAlchemy session management.
    """

    def __init__(self, session: Session, *, host_profile: str) -> None:
        """Initialize OAuth2 server.

        Args:
            session: SQLAlchemy session for database operations (sync)
            host_profile: The id of the host profile the server answers for
                (#3407): the profile of the request. What it issues carries
                that profile, and it finds rows of that profile only.

        Raises:
            ValueError: ``host_profile`` has no OAuth settings (no request
                can belong to it).
        """
        profile = oauth_profile(host_profile)
        if profile is None:
            raise ValueError("No OAuth settings for this host profile")
        self.db_session = session
        self.host_profile = host_profile

        # Import here to avoid circular dependency
        from authlib.oauth2 import AuthorizationServer

        # Create custom AuthorizationServer that implements create_oauth2_request
        class CustomAuthorizationServer(AuthorizationServer):
            # Authlib uses runtime-attached attributes for db_session and the
            # query_client / save_token hooks. Declared here so static analyzers
            # see them; Authlib's behavior is unchanged.
            db_session: Any = None
            #: #3407: the host profile the server was created for; the grants
            #: read it as they read the session.
            host_profile: str

            def create_oauth2_request(self, request):
                """Convert FastAPI/Starlette Request to OAuth2Request.

                This is the correct Authlib integration pattern for FastAPI.
                Authlib 1.6.5 calls this synchronously, so it must be a sync function.

                Uses StarletteOAuth2Request which properly implements payload property.
                """
                # If already OAuth2Request, return as-is
                if isinstance(request, OAuth2Request):
                    return request

                # Use Starlette/FastAPI integration wrapper
                from starlette.requests import Request as StarletteRequest

                from auth.starlette_oauth2_request import StarletteOAuth2Request

                if isinstance(request, StarletteRequest):
                    return StarletteOAuth2Request(request)

                raise TypeError(f"Unsupported request type: {type(request)!r}")

            def handle_response(self, status_code, payload, headers):
                """Handle OAuth2 response.

                Authlib framework integration must implement this to convert
                Authlib's response format to framework's response format.

                Args:
                    status_code: HTTP status code
                    payload: Response body (str or dict)
                    headers: Response headers

                Returns:
                    Simple object with status_code, body, headers, and location
                """
                # Do NOT log ``payload`` or ``headers`` — token responses
                # (RFC 6749 §5.1) carry ``access_token`` / ``refresh_token``
                # in the payload and ``Authorization`` headers may be echoed
                # back, both of which are credentials. Logging them at INFO
                # leaks secrets into the application log stream. Status code
                # alone is enough for operational visibility; deeper detail
                # belongs at DEBUG with explicit redaction in a follow-up.
                logger.info("oauth2_handle_response", status_code=status_code)

                class SimpleResponse:
                    def __init__(self, status, body, headers):
                        self.status_code = status
                        self.body = body
                        self.headers = headers
                        # Extract location from headers for redirects
                        self.location = None
                        for key, value in headers:
                            if key.lower() == "location":
                                self.location = value
                                break

                return SimpleResponse(status_code, payload, headers)

            def send_signal(self, name, **kwargs):
                """Authlib hook system for framework integrations.

                Authlib calls send_signal() for extensibility points like:
                - after_authenticate_client
                - before_validate_authorization_request
                - after_create_token_response

                For FastAPI integration, we use no-op implementation.
                Framework integrations can override this for logging/monitoring.

                Args:
                    name: Signal name
                    **kwargs: Signal-specific arguments (client, grant, etc.)
                """
                # No-op implementation for FastAPI
                # Signals are optional; OAuth2 flow works without them
                logger.debug(f"OAuth2 signal: {name}, kwargs={list(kwargs.keys())}")
                return

        # Create query_client function. Authlib's ClientMixin contract is
        # duck-typed here — OAuth2Client implements the methods Authlib needs
        # but does not formally inherit from ClientMixin (avoiding SQLAlchemy
        # Base × Authlib mixin metaclass conflict). Returning `Any` keeps the
        # assignment to AuthorizationServer.query_client well-typed.
        def query_client_func(client_id: str) -> Any:
            return query_client(session, client_id, host_profile=host_profile)

        # Create save_token function
        def save_token_func(token: dict, request: OAuth2Request) -> None:
            save_token(token, request, session, row_profile=stored_profile(host_profile))

        # Create Authlib server using custom subclass
        self.server = CustomAuthorizationServer()

        # Set db_session for grant access
        self.server.db_session = session
        self.server.host_profile = host_profile

        # Set query_client and save_token as attributes (Authlib v1.3+ style)
        self.server.query_client = query_client_func
        self.server.save_token = save_token_func
        self.server.register_client_auth_method(
            "client_secret_basic", authenticate_client_secret_basic
        )

        # Issue #141: Token generation is now handled by Grant classes
        # (AuthorizationCodeGrant.generate_token() and RefreshTokenGrant.generate_token())
        # No need to set server.generate_token - Grant methods take precedence

        # Register grants
        self._register_grants(profile.grant_types)

    def _register_grants(self, grant_types: tuple[str, ...] = _DEFAULT_GRANT_TYPES) -> None:
        """Register grant types with the server.

        ``grant_types`` names the grants to register (#3407): those the host
        profile of the server offers.

        Issue #513: register the RFC 7636 ``CodeChallenge`` extension on the
        Authorization Code Grant so that public clients (``token_endpoint_auth_method="none"``,
        ChatGPT/Claude/Cursor/Claude Code CLI) cannot exchange an authorization
        code without a valid ``code_verifier``. Issue #157 added public-client
        support and PKCE plumbing but never registered this extension, leaving
        the gate unenforced — Authlib's ``CodeChallenge`` only triggers when
        explicitly registered.

        The kill-switch ``settings.oauth_pkce_required`` controls whether the
        extension is registered at all. Registering ``CodeChallenge(required=False)``
        still enforces ``code_verifier`` whenever a ``code_challenge`` is stored
        on the authorization code (Authlib's "challenge stored → verifier
        required" branch fires regardless of the flag), so a true rollback to
        pre-#513 behavior requires SKIPPING registration. We therefore:
        - register ``S256CodeChallenge(required=True)`` when the kill-switch is
          on (default): ``S256`` only, and a public client must send a
          ``code_challenge`` at the authorization endpoint (#1686)
        - skip registration entirely when the kill-switch is off (emergency
          rollback path; matches pre-#513 behavior exactly).
        """
        pkce_required = bool(get_settings().oauth_pkce_required)

        registered: list[str] = []

        if AUTHORIZATION_CODE in grant_types:
            if pkce_required:
                self.server.register_grant(
                    AuthorizationCodeGrant,
                    [S256CodeChallenge(required=True)],
                )
            else:
                # Emergency rollback: pre-#513 behavior with no PKCE enforcement.
                self.server.register_grant(AuthorizationCodeGrant)
            registered.append(AUTHORIZATION_CODE)

        # Refresh Token Grant
        if REFRESH_TOKEN in grant_types:
            self.server.register_grant(RefreshTokenGrant)
            registered.append(REFRESH_TOKEN)

        # Device Authorization Grant (RFC 8628, Issue #536) — no PKCE
        if DEVICE_CODE in grant_types:
            self.server.register_grant(DeviceAuthorizationGrant)
            registered.append(DEVICE_CODE)

        logger.info(
            "oauth2_server_initialized",
            grants=registered,
            pkce_required=pkce_required,
        )

    def get_consent_grant(self, request: Any, end_user: Any = None) -> Any:
        """Get consent grant for authorization page.

        Args:
            request: OAuth2 request
            end_user: End user object (optional)

        Returns:
            Grant object for consent page
        """
        return self.server.get_consent_grant(request=request, end_user=end_user)

    def create_authorization_response(self, request: Any, grant_user: Any) -> Any:
        """Create authorization response.

        Args:
            request: OAuth2 request (FastAPI Request or OAuth2Request)
            grant_user: User object granting authorization

        Returns:
            Authorization response (redirect or error)
        """
        # Resolve the grant here and pass it: Authlib's fallback for a missing
        # ``grant`` argument is deprecated ("will become mandatory").
        oauth_request = self.server.create_oauth2_request(request)
        try:
            grant = self.server.get_authorization_grant(oauth_request)
        except UnsupportedResponseTypeError as error:
            error.state = oauth_request.payload.state
            return self.server.handle_error_response(oauth_request, error)
        return self.server.create_authorization_response(
            oauth_request, grant_user=grant_user, grant=grant
        )

    def create_token_response(self, request: Any) -> Any:
        """Create token response.

        Args:
            request: OAuth2 request (FastAPI Request or OAuth2Request)

        Returns:
            Token response (JSON with access_token)
        """
        return self.server.create_token_response(request)

    def validate_consent_request(self, request: Any) -> Any:
        """Validate authorization request for consent screen.

        Args:
            request: OAuth2 request

        Returns:
            Grant object for rendering consent screen
        """
        # AuthorizationServer.validate_consent_request is provided by Authlib
        # at runtime but missing from the type stub. Use cast to silence
        # static check while preserving behavior.
        return cast(Any, self.server).validate_consent_request(request)


def create_authorization_server(
    session: Session, *, host_profile: str
) -> OAuth2AuthorizationServer:
    """Factory function to create OAuth2 authorization server.

    Args:
        session: SQLAlchemy session (sync)
        host_profile: The id of the host profile the server answers for (#3407)

    Returns:
        Configured OAuth2AuthorizationServer instance

    Example:
        >>> from db.base import sync_session_maker
        >>> session = sync_session_maker()
        >>> try:
        >>>     server = create_authorization_server(session, host_profile=request_profile_id(request))
        >>>     # Use server...
        >>> finally:
        >>>     session.close()
    """
    return OAuth2AuthorizationServer(session, host_profile=host_profile)
