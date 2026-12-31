"""OAuth2 Server endpoints for ChatGPT/Claude integrations.

Issue #33 - OAuth2 authentication support for ChatGPT MCP integration
Issue #252: OAuth2 client management endpoints now Session-only (no API keys)

Provides OAuth2 client management endpoints:
1. GET /api/v1/oauth/clients - List OAuth2 clients
2. POST /api/v1/oauth/clients - Create OAuth2 client (returns secret once)
3. GET /api/v1/oauth/clients/{id} - Get client details
4. PUT /api/v1/oauth/clients/{id} - Update client
5. DELETE /api/v1/oauth/clients/{id} - Delete client
6. GET /api/v1/oauth/providers - List OAuth2 providers

OAuth2 Authorization Flow endpoints will be added in Phase 1.4 Part B.

Security:
- Client secret validation (SHA256)
- Owner-based access control
- Automatic secret generation
"""

import asyncio
import contextlib
import contextvars
import hashlib
import ipaddress
import itertools
import json
import re
import secrets
import unicodedata
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any, TypeVar
from urllib.parse import (
    parse_qsl,
    quote,
    unquote,
    urlencode,
    urlparse,
    urlsplit,
    urlunsplit,
)
from uuid import UUID, uuid4

from authlib.oauth2.rfc6749.errors import InvalidRequestError, OAuth2Error
from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    HTTPException,
    Query,
    Request,
    Response,
    status,
)
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field, ValidationError, field_validator
from python_multipart.exceptions import MultipartParseError
from sqlalchemy import func, literal
from sqlalchemy.orm import Session
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.formparsers import MultiPartException
from starlette.requests import ClientDisconnect

from auth.consent_csrf import (
    ConsentState,
    consent_csrf_token,
    consent_csrf_valid,
    consent_page_time,
    consent_state_opened_at,
    consent_state_token,
    request_parameters_digest,
)
from auth.dependencies import SessionUser, require_admin
from auth.deployment_clients import DEPLOYMENT_PROVIDER, deployment_check
from auth.google_connected_apps import (
    GOOGLE_CONNECTED_APPS_PROVIDER,
    is_google_connected_apps_redirect_uri,
    keeps_refresh_token,
)
from auth.host_profile import request_profile_id, stored_profile
from auth.mcp_scopes import DCR_DEFAULT_SCOPE
from auth.oauth2_server import (
    AUTHORIZATION_REQUEST_SINGLE_VALUED,
    TOKEN_REQUEST_SINGLE_VALUED,
    GrantNotEnded,
    OwnerLockTimeout,
    _OAuthUser,
    browser_session_is_live,
    create_authorization_server,
    decode_basic_client_credentials,
    end_grant,
    repeated_parameter,
    share_lock_owner,
    validate_authorization_parameters,
)
from auth.oauth_client_profile import load_client_sync
from auth.oauth_profile import oauth_profile
from auth.oauth_registration_clients import (
    OPERATOR_REGISTERED_PROVIDER,
    enabled_registration_redirect_uris,
    registration_client_name_key,
)
from auth.oauth_scope import client_registered_scope, granted_scope, registration_scope
from auth.oauth_token_storage import token_lookup_values, token_matches
from auth.profile_display import profile_display_name
from auth.profile_surfaces import require_oauth_surface
from auth.session import SESSION_COOKIE_NAME
from auth.sign_in_policy import profile_gate_outcome, refuse_gated_request
from auth.starlette_oauth2_request import StarletteOAuth2Payload, StarletteOAuth2Request
from config.google_connected_apps import (
    GEMINI_CUSTOM_MCP_PATH_PREFIX,
    GOOGLE_OAUTH_REDIRECTOR_HOSTS,
)
from config.host_profiles import DEFAULT_PROFILE_ID
from config.settings import get_settings
from db.base import get_sync_session
from db.redis import increment_counter
from models.api_base import TZAwareBaseModel
from models.auth import OAuth2Client, OAuth2DeviceCode, OAuth2Token, User, generate_user_code
from models.schemas import TokenIntrospectionResponse
from services import sign_in_records
from services.oauth_client_state import client_state_digest
from services.security_notification_service import (
    SecurityEvent,
    is_new_client_authorization,
    schedule_security_notification,
)
from utils.datetime import to_utc_iso, utcnow
from utils.exceptions import (
    AuthenticationError,
    AuthorizationError,
    RedisError,
    SurfaceSwitchedOffError,
)
from utils.logger import get_logger
from utils.oauth_errors import rfc6749_error_response
from utils.oauth_messages import get_oauth_messages, get_profile_oauth_messages
from utils.public_base_url import frontend_base_url
from utils.redirect_uri import (
    is_loopback_redirect_uri,
    is_single_path_segment,
    is_valid_redirect_uri_pattern,
    redirect_uri_display_host,
)


def _check_redirect_uri_patterns(value: list[str]) -> list[str]:
    """Validate that each redirect_uri is a well-formed pattern.

    Patterns may be exact URIs or trailing-wildcard URIs (e.g.
    ``https://example.com/cb/*``). The wildcard ``*`` is only allowed as a
    trailing path segment to prevent open-redirect attacks (Issue #207).
    """
    for uri in value:
        if not is_valid_redirect_uri_pattern(uri):
            raise ValueError(
                f"Invalid redirect_uri pattern: {uri!r}. "
                "Must be an http/https URL. Wildcard '*' is only allowed as "
                "a trailing path segment (e.g. https://example.com/cb/*)."
            )
    return value


# Initialize Jinja2 templates
TEMPLATES_DIR = Path(__file__).parent.parent.parent.parent / "templates"
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

# ============================================================================
# Dependencies
# ============================================================================


async def preload_form(request: Request) -> Request:
    """Preload form data for OAuth2 endpoints.

    Authlib's create_oauth2_request is sync, but FastAPI's request.form() is async.
    This dependency reads form data in advance and stores it in request.state:
    ``form_data`` holds one value per name, ``form_items`` every value in
    order, so a repeated parameter is seen in full (#1686).

    Only textual parts are kept (#2190). At ``/token`` Authlib reads these
    values (the form overrides the query string), so a multipart *file* part
    would reach it as an ``UploadFile`` and fail on its first string
    operation. Our own forms never send one; a dropped part counts as absent,
    which gives Authlib's own error at ``/token``. The consent POST
    ``/authorize`` reads only its own fields from the form; Authlib gets the
    query string there (#2199). ``/revoke`` and ``/introspect`` read their
    fields from ``form_data`` (#2207).

    The body is read bounded before it is parsed (#2200): a body over
    ``_OAUTH_FORM_MAX_BODY_BYTES`` raises ``_DeviceAuthorizationRequestError``
    (413; 400 when the client disconnects), which the routes answer as an
    RFC 6749 ``invalid_request``. The bytes read are set as ``request._body``,
    as ``Request.body()`` does, so ``request.form()`` parses them from memory:
    nothing is buffered or spooled to disk past the limit.
    """
    if request.method.upper() == "POST":
        request._body = await _read_bounded_body(request, _OAUTH_FORM_MAX_BODY_BYTES)
        form = await request.form()
        form_items: list[tuple[str, str]] = []
        dropped: list[tuple[str, Any]] = []
        for name, value in form.multi_items():
            if isinstance(value, str):
                form_items.append((name, value))
            else:
                dropped.append((name, value))
        if dropped:
            # Names only: a value may be a credential.
            logger.debug(
                "oauth_form_parts_ignored",
                names=sorted({name for name, _ in dropped}),
                count=len(dropped),
            )
            for _, upload in dropped:
                await upload.close()
        request.state.form_data = dict(form_items)
        request.state.form_items = form_items
    else:
        request.state.form_data = {}
        request.state.form_items = []
    return request


logger = get_logger(__name__)

# #3405, #3411: the default host profile serves every route of the prefix. Another one
# serves the routes auth.profile_surfaces.OAUTH_SURFACE lists, each on one host; any other
# route answers there like a path that does not exist.
router = APIRouter(
    prefix="/oauth",
    tags=["oauth2-server"],
    dependencies=[Depends(require_oauth_surface)],
)

# RFC 8628 §3.4 grant type of the device code at the token endpoint.
_DEVICE_CODE_GRANT_TYPE = "urn:ietf:params:oauth:grant-type:device_code"

# Per-IP rate limit for /device/audit-unauth (#779). Generous because legitimate
# users routinely land on /device unauthenticated; the cap is to bound log spam
# from device-code spraying attempts, not to throttle real users.
_DEVICE_UNAUTH_AUDIT_RATE_LIMIT = 30

# Counter window for the per-IP limits on /device/authorize and /device/verify
# (#1656). The limits themselves are settings; a 429 tells the caller to retry
# after one window.
_DEVICE_FLOW_RATE_WINDOW_SECONDS = 60

# A device authorization request carries ``client_id`` and an optional ``scope``
# (RFC 8628 §3.1); /device/authorize refuses a larger body without parsing it
# (#1671).
_DEVICE_AUTHORIZE_MAX_BODY_BYTES = 4096

# The form bodies /token, the consent POST /authorize (#2200), /revoke and
# /introspect (#2207) read through ``preload_form``. The largest legitimate one
# is a /token request carrying a long percent-encoded redirect_uri, a PKCE
# verifier and a few ``resource`` URLs, about 8 KiB; the consent form, a
# revocation and an introspection request are under 1 KiB plus the token.
_OAUTH_FORM_MAX_BODY_BYTES = 16384


# ============================================================================
# Models
# ============================================================================


class OAuth2ClientResponse(BaseModel):
    """OAuth2 Client response (without secret).

    Issue #1813: no integer ``id`` — clients are addressed by ``client_id``.
    """

    client_id: str
    client_name: str
    redirect_uris: list[str]
    grant_types: list[str]
    response_types: list[str]
    scope: str
    token_endpoint_auth_method: str
    # DCR-registered clients have no owner (owner_id=None); admin-managed
    # clients store the creating user's id. Issue #513.
    owner_id: str | None
    provider: str  # Migration 036
    created_at: str  # ISO 8601 with 'Z' (UTC)
    # Migration 034-035: Zero-knowledge visibility
    # ``plaintext_secret`` defaults to None so it is non-required in the OpenAPI
    # schema — the DCR ``/register`` endpoint omits it via response_model_exclude
    # for public clients (Issue #689), and generated SDK clients must not treat
    # the field as required.
    plaintext_secret: str | None = None  # Only if visible + owner
    is_visible: bool
    visibility_expires_at: str | None = None  # ISO 8601 with 'Z' (UTC)

    class Config:
        from_attributes = True


class OAuth2ClientWithSecretResponse(OAuth2ClientResponse):
    """OAuth2 Client response with client secret (only on creation).

    ``client_secret`` is ``None`` for public clients
    (``token_endpoint_auth_method="none"``) per RFC 7591 §3.2.1, which
    forbids issuing a secret to clients that won't authenticate at the
    token endpoint. Confidential clients always receive a value.
    """

    client_secret: str | None = None


class OAuth2ClientCreateRequest(BaseModel):
    """OAuth2 Client creation request."""

    client_name: str = Field(
        ..., min_length=1, max_length=100, description="Human-readable client name"
    )
    redirect_uris: list[str] = Field(..., min_length=1, description="Allowed redirect URIs")
    provider: str = Field(
        default="custom",
        pattern="^(claude|chatgpt|cursor|gemini|custom)$",
        description="OAuth provider type (Migration 036)",
    )
    grant_types: list[str] = Field(
        default=["authorization_code", "refresh_token"], description="Allowed grant types"
    )
    response_types: list[str] = Field(default=["code"], description="Allowed response types")
    scope: str = Field(
        default=DCR_DEFAULT_SCOPE,
        description="Space-separated scopes",
    )
    token_endpoint_auth_method: str = Field(
        default="client_secret_post", description="Client authentication method"
    )

    @field_validator("redirect_uris")
    @classmethod
    def _validate_redirect_uris(cls, value: list[str]) -> list[str]:
        return _check_redirect_uri_patterns(value)


class DynamicClientRegistrationRequest(BaseModel):
    """Dynamic Client Registration (DCR) request for MCP clients.

    Simplified schema for MCP client OAuth registration (ChatGPT, Claude,
    Cursor, Gemini, and loopback-only native clients such as Codex CLI).
    MCP clients use this for automatic registration.
    """

    client_name: str = Field(
        default="MCP Client", min_length=1, max_length=100, description="Client name"
    )
    redirect_uris: list[str] = Field(..., min_length=1, max_length=100, description="Redirect URIs")
    grant_types: list[str] = Field(
        default=["authorization_code", "refresh_token"], description="Grant types"
    )
    response_types: list[str] = Field(default=["code"], description="Response types")
    scope: str | None = Field(default=None, description="Requested scopes (space-separated)")
    token_endpoint_auth_method: str = Field(
        default="none", description="Token endpoint auth method"
    )


class OAuth2ClientUpdateRequest(BaseModel):
    """OAuth2 Client update request."""

    client_name: str | None = Field(None, min_length=1, max_length=100)
    redirect_uris: list[str] | None = Field(None, min_length=1)
    scope: str | None = None
    token_endpoint_auth_method: str | None = Field(
        None,
        description="Client authentication method (none, client_secret_post, client_secret_basic)",
    )

    @field_validator("redirect_uris")
    @classmethod
    def _validate_redirect_uris(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        return _check_redirect_uri_patterns(value)


class OAuth2ProviderResponse(BaseModel):
    """OAuth2 Provider response."""

    name: str
    display_name: str
    client_id: str | None
    authorization_url: str
    token_url: str
    scopes: list[str]
    enabled: bool
    configured: bool  # Alias for enabled (frontend compatibility)


# ============================================================================
# Device Authorization Grant Schemas (RFC 8628, Issue #536)
# ============================================================================


class DeviceAuthorizationRequest(BaseModel):
    """Device Authorization Request (RFC 8628 Section 3.1).

    Sent as application/x-www-form-urlencoded (RFC 8628 §3.1) or application/json.
    """

    client_id: str = Field(..., description="OAuth2 client identifier")
    scope: str | None = Field(None, description="Requested scope (space-separated)")


class DeviceAuthorizationResponse(TZAwareBaseModel):
    """Device Authorization Response (RFC 8628 Section 3.2)."""

    device_code: str
    user_code: str
    verification_uri: str
    verification_uri_complete: str
    expires_in: int
    interval: int


class DeviceVerifyRequest(BaseModel):
    """Request to look up pending device authorization by user_code."""

    user_code: str = Field(..., min_length=8, max_length=8)


class DeviceVerifyResponse(TZAwareBaseModel):
    """Pending device authorization info returned for the consent screen."""

    user_code: str
    client_name: str
    scope: str | None
    expires_at: str  # ISO 8601 with Z suffix (manually formatted via to_utc_iso)
    is_authorized: bool
    is_expired: bool


class DeviceConfirmRequest(BaseModel):
    """User consent decision for a pending device authorization."""

    user_code: str = Field(..., min_length=8, max_length=8)
    approve: bool = Field(True)


class DeviceConfirmResponse(TZAwareBaseModel):
    """Result of user consent decision."""

    status: str  # "approved" or "denied"
    user_code: str


class DeviceUnauthAuditRequest(BaseModel):
    """Fire-and-forget audit payload for unauthenticated /device hits (Issue #779).

    The frontend auth guard pings this endpoint BEFORE redirecting an
    unauthenticated user to /login. The backend otherwise has no visibility
    into device-code spraying or bot traffic on the /device route.

    Security: user_code_prefix is capped at 4 chars (the full 8-char user_code
    is OAuth bearer material within the 5-10 min TTL per RFC 8628 §5.2 and must
    never be logged) AND constrained to [A-Z0-9] only — `user_code` is defined
    as uppercase alphanumeric, so anything outside that set is either malformed
    input or a log-injection attempt and is rejected at the schema boundary.
    """

    user_code_prefix: str = Field("", max_length=4, pattern=r"^[A-Z0-9]*$")


# ============================================================================
# Helper Functions
# ============================================================================


def get_current_user_id(request: Request) -> str:
    """Get current authenticated user ID from request.

    Args:
        request: FastAPI request (with SessionMiddleware)

    Returns:
        User ID string

    Raises:
        HTTPException: If user not authenticated
    """
    # SessionMiddleware sets request.state.user
    if not hasattr(request.state, "user") or not request.state.user:
        # #3162: a session the sign-in policy holds gets the typed refusal.
        refuse_gated_request(request)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authenticated. Please login first.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    user = request.state.user
    # user can be dict or object, handle both
    if isinstance(user, dict):
        user_id = user.get("user_id") or user.get("sub") or user.get("email")
    else:
        user_id = getattr(user, "user_id", None) or getattr(user, "email", None)

    if not user_id:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User ID not found in session",
            headers={"WWW-Authenticate": "Bearer"},
        )

    return user_id


def _record_client_history(
    db_session: Any,
    client: OAuth2Client,
    actor_user_id: str,
    operation: str,
    changed_fields: list[str],
) -> None:
    """Queue operation history for a workspace-scoped OAuth client (#2739).

    A client without a workspace (a global or DCR client) has no workspace
    history. Only field NAMES are recorded, never the client's name or URIs.
    """
    if client.workspace_id is None:
        return
    from services.operation_history_writer import record_operation

    record_operation(
        db_session,
        operation=operation,
        actor_user_id=actor_user_id,
        workspace_id=UUID(str(client.workspace_id)),
        subject_user_id=client.owner_id,
        target_id=client.client_id,
        changed_fields=changed_fields,
    )


# ============================================================================
# OAuth2 Client Management Endpoints
# ============================================================================


@router.get("/clients", response_model=list[OAuth2ClientResponse])
async def list_oauth2_clients(
    request: Request,
    user: SessionUser,
) -> list[OAuth2ClientResponse]:
    """List OAuth2 clients owned by authenticated user's current context.

    Issue #82: Now context-scoped - returns clients for current context only.

    SECURITY FIX (Issue #93-3): Filter by owner_id

    Returns:
        List of user's OAuth2 clients (without secrets)

    Example:
        GET /api/v1/oauth/clients
    """

    # #1831: sync session work runs off the event loop (see _run_sync).
    def _sync():
        db_session = get_sync_session()

        try:
            # Get current user ID (Issue #93-3: SECURITY)
            current_user_id = get_current_user_id(request)
            current_workspace_id = user.get("current_workspace_id")  # Issue #169, Migration 034

            # Filter by owner_id AND workspace_id (Migration 034)
            query = db_session.query(OAuth2Client).filter_by(owner_id=current_user_id)

            if current_workspace_id:
                query = query.filter_by(workspace_id=str(current_workspace_id))

            clients = query.order_by(OAuth2Client.created_at.desc()).all()

            # Migration 034-035: Decrypt secrets for visible + owner
            from utils.encryption import get_encryptor

            encryptor = get_encryptor()
            response_list = []

            for client in clients:
                plaintext_secret = None
                # Check visibility: not hidden AND (no expiration OR not expired yet)
                is_visible = client.hidden_at is None and (
                    client.visibility_expires_at is None or client.visibility_expires_at > utcnow()
                )

                # Owner + visible の場合のみ復号化
                if (
                    current_user_id == client.owner_id
                    and is_visible
                    and client.plaintext_secret_encrypted
                ):
                    try:
                        plaintext_secret = encryptor.decrypt(client.plaintext_secret_encrypted)
                    except Exception as e:
                        logger.error(f"Failed to decrypt secret for client {client.client_id}: {e}")

                response_list.append(
                    OAuth2ClientResponse(
                        client_id=client.client_id,
                        client_name=client.client_name,
                        redirect_uris=client.redirect_uris,
                        grant_types=client.grant_types,
                        response_types=client.response_types,
                        scope=client.scope,
                        token_endpoint_auth_method=client.token_endpoint_auth_method,
                        owner_id=client.owner_id,
                        provider=client.provider,  # Migration 036
                        created_at=to_utc_iso(client.created_at) or "",
                        plaintext_secret=plaintext_secret,
                        is_visible=is_visible,
                        visibility_expires_at=to_utc_iso(client.visibility_expires_at),
                    )
                )

            return response_list

        finally:
            db_session.close()

    return await _run_sync(_sync)


@router.post(
    "/clients", response_model=OAuth2ClientWithSecretResponse, status_code=status.HTTP_201_CREATED
)
async def create_oauth2_client(
    request: Request,
    background_tasks: BackgroundTasks,
    data: OAuth2ClientCreateRequest,
    user: SessionUser,
) -> OAuth2ClientWithSecretResponse:
    """Register a new OAuth2 client.

    Issue #1752: the owner is emailed a security notice after the commit
    (a new client secret was minted on the account).

    Args:
        data: Client registration data

    Returns:
        Created client with client_secret (only shown once)

    Example:
        POST /api/v1/oauth/clients
        {
          "client_name": "My ChatGPT App",
          "redirect_uris": ["https://chatgpt.com/connector_platform_oauth_redirect"]
        }

    Security:
        - client_secret is returned ONLY ONCE on creation
        - client_secret is SHA256 hashed in database
        - User must save the secret immediately
    """
    # Get current user ID
    user_id = get_current_user_id(request)
    current_workspace_id = user.get("current_workspace_id")  # Issue #169, Migration 034

    # #1831: sync session work runs off the event loop (see _run_sync).
    def _sync():
        db_session = get_sync_session()

        try:
            # Generate client_id and client_secret
            client_id = f"oauth_{secrets.token_urlsafe(16)}"
            client_secret = secrets.token_urlsafe(32)
            client_secret_hash = hashlib.sha256(client_secret.encode()).hexdigest()

            # Migration 035: Encrypt plaintext for storage
            from datetime import timedelta

            from utils.encryption import get_encryptor

            plaintext_secret_encrypted = get_encryptor().encrypt(client_secret)
            visibility_expires_at = utcnow() + timedelta(minutes=10)  # 10 minutes

            # Migration 036: Provider from request (claude, chatgpt, cursor, gemini, custom)
            provider = data.provider

            # Create OAuth2Client (Migration 034: workspace-scoped)
            client = OAuth2Client(
                client_id=client_id,
                client_secret_hash=client_secret_hash,
                client_name=data.client_name,
                redirect_uris=data.redirect_uris,
                grant_types=data.grant_types,
                response_types=data.response_types,
                scope=data.scope,
                token_endpoint_auth_method=data.token_endpoint_auth_method,
                owner_id=user_id,
                workspace_id=str(current_workspace_id)
                if current_workspace_id
                else None,  # Migration 034
                provider=provider,  # Migration 036
                plaintext_secret_encrypted=plaintext_secret_encrypted,  # Migration 035
                visibility_expires_at=visibility_expires_at,  # Migration 034
            )

            db_session.add(client)
            _record_client_history(db_session, client, user_id, "credential.issued", ["credential"])
            db_session.commit()
            db_session.refresh(client)
            schedule_security_notification(
                background_tasks,
                user_id=user_id,
                event=SecurityEvent.OAUTH_CLIENT_CREATED,
                request=request,
                client_name=client.client_name,
            )

            logger.info(
                "oauth2_client_created",
                client_id=client_id,
                client_name=data.client_name,
                owner_id=user_id,
            )

            # Return response with client_secret (only shown once)
            return OAuth2ClientWithSecretResponse(
                client_id=client.client_id,
                client_name=client.client_name,
                redirect_uris=client.redirect_uris,
                grant_types=client.grant_types,
                response_types=client.response_types,
                scope=client.scope,
                token_endpoint_auth_method=client.token_endpoint_auth_method,
                owner_id=client.owner_id,
                provider=client.provider,  # Migration 036
                created_at=to_utc_iso(client.created_at) or "",
                client_secret=client_secret,  # ⚠️ Only shown once!
                # Migration 034-035: Visibility fields
                plaintext_secret=client_secret,  # Same as client_secret
                is_visible=True,  # Newly created = visible
                visibility_expires_at=to_utc_iso(visibility_expires_at),
            )

        except Exception as e:
            db_session.rollback()
            logger.error("oauth2_client_create_failed", error=str(e), user_id=user_id)
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Failed to create OAuth2 client: {str(e)}",
            ) from e

        finally:
            db_session.close()

    return await _run_sync(_sync)


# --- Dynamic Client Registration (DCR) provider detection ----------------
#
# Issue #513: provider detection used to be a substring search on
# ``redirect_uris[0]`` (e.g. ``"chatgpt.com" in redirect_uri``). That blocks
# all RFC 8252 native-app clients (Claude Code CLI, Cursor CLI, etc.) which
# use ``http://localhost``/``http://127.0.0.1``/``http://[::1]`` loopback
# redirects, AND it accepts substring spoofs like
# ``https://attacker.com/?fake=chatgpt.com``. The new detection parses the
# URL and matches by hostname, with a ``client_name`` keyword fallback for
# loopback URIs (where the host alone cannot identify the provider).

# RFC 8252 §7.3 native-app loopback hosts.
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})

# Hostname suffixes that identify each pre-existing provider. A redirect_uri
# whose hostname equals one of these (or is a subdomain — ``host.endswith("." + s)``)
# maps to the provider.
_PROVIDER_HOSTNAMES: dict[str, tuple[str, ...]] = {
    "chatgpt": ("chatgpt.com", "chat.openai.com", "platform.openai.com"),
    "claude": ("claude.ai", "claude.com", "anthropic.com"),
    "cursor": ("cursor.sh", "cursor.com"),
}

# Providers recognized by an exact https redirect host plus a pinned path
# prefix followed by exactly one path segment (issue #2222). Kept apart from
# ``_PROVIDER_HOSTNAMES`` on purpose: ``googleusercontent.com`` serves user
# content on many subdomains, so a suffix match would let anyone register a
# DCR client whose callback is content they control. Only Google's OAuth
# redirector hosts qualify (production, sandbox and, since #2232, test),
# compared as written (no userinfo, port, trailing dot or case variant), and
# only inside the custom-MCP binding namespace of the redirector
# (``/r/user_bound_custom-mcp-<one segment>``). No params, query or fragment.
# The URI is stored exactly as sent and compared exactly at /authorize and
# /token — never as a ``/r/*`` wildcard, which would match every other
# binding on the redirector.
# Hosts are an ordered tuple (not a frozenset) so the match order is fixed.
_PROVIDER_EXACT_REDIRECTS: dict[str, tuple[tuple[str, ...], str]] = {
    "gemini": (GOOGLE_OAUTH_REDIRECTOR_HOSTS, GEMINI_CUSTOM_MCP_PATH_PREFIX),
}

# ``(base, provider)`` pairs, ``base`` = ``https://<host><prefix>``, built once.
_EXACT_REDIRECT_BASES: tuple[tuple[str, str], ...] = tuple(
    (f"https://{host}{prefix}", provider)
    for provider, (hosts, prefix) in _PROVIDER_EXACT_REDIRECTS.items()
    for host in hosts
)

# Providers whose client sends fixed callbacks (issues #2410, #2487): the whole
# redirect URI is compared as written — scheme, host, path, nothing after it —
# so there is no prefix, segment or wildcard to widen. Meta's Muse registers
# through RFC 7591 as a public PKCE client. agent.meta.ai is the callback first
# reported for it; the submission portal's sign-in test registers the other two
# together and needs both. muse.ai is Meta's (whois, name servers, certificate).
# Grok and Grok Bot (#2779) register with Cursor's published client metadata
# (``client_name`` "Cursor") plus one grok.com callback, trailing slash
# included; that one URI, not grok.com, is allowed. grok.com is xAI's: its
# page signs in through accounts.x.ai and loads media from data.x.ai and
# media.x.ai; whois shows a privacy-redacted US (CA) registrant, Cloudflare as
# registrar and name servers (x.ai's name servers are Cloudflare's too), and
# the certificate is issued to grok.com and *.grok.com.
_PROVIDER_EXACT_URIS: dict[str, tuple[str, ...]] = {
    "muse": (
        "https://agent.meta.ai/api/hatch/oauth/callback",
        "https://muse.ai/api/hatch/oauth/callback",
        "https://platform.muse.ai/oauth/credential-test/callback",
    ),
    "grok": ("https://grok.com/connectors-oauth-exchange-code/",),
}

# RFC 8252 §7.1 private-use URI scheme callbacks, compared whole and as written
# (#3207). Matched in the DCR loop by dict membership on the raw string, before
# ``is_valid_redirect_uri_pattern``, which keeps refusing every non-http(s)
# scheme (and so every admin-managed client). Cursor desktop sends this one on
# its older extension-host flow and when its loopback listener cannot start.
# Kept apart from ``_PROVIDER_EXACT_URIS`` so "cursor", already a loopback
# keyword, is not listed twice among the allowed providers.
_NATIVE_SCHEME_EXACT_URIS: dict[str, str] = {
    "cursor://anysphere.cursor-mcp/oauth/callback": "cursor",
}

# The Cursor native callback as the registration rejection message names it.
_CURSOR_NATIVE_URI = next(
    uri for uri, provider in _NATIVE_SCHEME_EXACT_URIS.items() if provider == "cursor"
)

# The Muse callbacks as the registration rejection message names them.
_MUSE_CALLBACKS_TEXT = (
    f"{', '.join(_PROVIDER_EXACT_URIS['muse'][:-1])} or {_PROVIDER_EXACT_URIS['muse'][-1]}"
)

# The Gemini redirector hosts as the registration rejection message names them
# ("https://a, https://b or https://c").
_GEMINI_REDIRECT_ORIGINS = tuple(f"https://{h}" for h in _PROVIDER_EXACT_REDIRECTS["gemini"][0])
_GEMINI_REDIRECT_HOSTS_TEXT = (
    f"{', '.join(_GEMINI_REDIRECT_ORIGINS[:-1])} or {_GEMINI_REDIRECT_ORIGINS[-1]}"
)

# Characters allowed in the trailing segment of an exact-redirect provider:
# RFC 3986 ``unreserved``, written as is or percent-encoded (``%2D`` = ``-``),
# and still unreserved once decoded. Anything else (``/ \ * ; ? #``, a bare
# ``%``, or an encoding of a reserved character such as ``%2F``) refuses the
# URI. ``.`` alone and any ``..`` are refused too (``is_single_path_segment``).
_EXACT_REDIRECT_SEGMENT_RE = re.compile(r"[A-Za-z0-9._~-]+")
_EXACT_REDIRECT_RAW_SEGMENT_RE = re.compile(r"(?:[A-Za-z0-9._~-]|%[0-9A-Fa-f]{2})+")

# For loopback URIs only — the hostname is uninformative, so substring-match
# the (NFKC-normalized, lowercased) ``client_name`` against these keywords.
# Kept separate from ``_PROVIDER_HOSTNAMES`` (issue #1657): some native MCP
# clients (Codex CLI, Hermes Agent, OpenClaw) only ever register with a
# loopback redirect and have no hostname of their own, so they belong here
# and nowhere else — a non-loopback redirect can never resolve to them.
# Stored as an ordered ``tuple`` (not ``frozenset``) so iteration order is
# deterministic — when a ``client_name`` contains more than one keyword
# (e.g. "Claude Cursor", "Claude Codex"), the first match wins, which is
# reproducible across processes (frozenset iteration depends on hash
# randomization). The pre-#1657 keywords stay first so a name that matched
# before keeps its provider.
#
# ``client_name`` is a user-supplied trust signal: this is intentionally a
# soft check, paired with the existing rate limit (5/min/IP) and the
# ``token_endpoint_auth_method="none"`` + PKCE defaults — see issue #513
# Security note for the threat model. Adding a keyword adds no trust.
_LOOPBACK_PROVIDER_KEYWORDS: tuple[str, ...] = (
    "chatgpt",
    "claude",
    "cursor",
    "codex",
    "hermes",
    "openclaw",
)

# Human-readable names of the loopback clients, in keyword order, for the
# registration rejection message.
_LOOPBACK_CLIENT_LABELS: tuple[str, ...] = (
    "ChatGPT",
    "Claude",
    "Cursor",
    "Codex",
    "Hermes Agent",
    "OpenClaw",
)

# Every built-in provider value DCR may store in ``oauth_clients.provider`` (a
# client an operator added is stored as ``OPERATOR_REGISTERED_PROVIDER``, which
# is not a built-in and never comes from ``detect_dcr_provider``, #3298): the
# hostname providers plus the loopback-only ones (``_LOOPBACK_PROVIDER_KEYWORDS``
# is a superset of ``_PROVIDER_HOSTNAMES``), then the exact-redirect ones. The
# exact-redirect providers are NOT loopback keywords: a loopback registration
# whose ``client_name`` says "Gemini" stays refused (#2222). The exact-URI
# providers (#2410) follow the same rule, and so does Google connected apps
# (#2773), whose exact URIs come from ``GOOGLE_CONNECTED_APPS_REDIRECT_URIS``
# and are read at registration time.
_DCR_ALLOWED_PROVIDERS: tuple[str, ...] = (
    *_LOOPBACK_PROVIDER_KEYWORDS,
    *_PROVIDER_EXACT_REDIRECTS,
    *_PROVIDER_EXACT_URIS,
    GOOGLE_CONNECTED_APPS_PROVIDER,
)


def _normalize_client_name(client_name: str) -> str:
    """NFKC-normalize, strip Cf/Cc invisibles, and lowercase ``client_name``.

    NFKC alone collapses fullwidth homoglyphs (e.g. ``Ｃｌａｕｄｅ`` → ``Claude``)
    but leaves zero-width / format characters (Unicode category ``Cf``) and
    other invisibles (``Cc``) intact, which would let an attacker bypass the
    keyword substring check by inserting ``\\u200B`` (ZWSP) inside a provider
    name. Strip those before lowercasing to neutralize both attack shapes.
    """
    nfkc = unicodedata.normalize("NFKC", client_name)
    visible = "".join(c for c in nfkc if unicodedata.category(c) not in {"Cf", "Cc"})
    return visible.lower()


def _match_exact_redirect_provider(redirect_uri: str) -> str | None:
    """Return the exact-URI or exact-redirect provider ``redirect_uri`` names, or None.

    An ``_PROVIDER_EXACT_URIS`` provider (#2410) matches only its listed URIs,
    whole and as written; so does ``google_connected_apps`` (#2773), whose
    URIs are ``GOOGLE_CONNECTED_APPS_REDIRECT_URIS`` as configured now (the
    setting refuses any entry under the gemini prefix, so the two never meet).

    The raw string must be ``https://<host><prefix><segment>`` for one of the
    provider's hosts, character for character: the scheme and host are
    compared as written, so userinfo, a port, a trailing dot, an IDNA or case
    variant all miss. The segment must be RFC 3986 unreserved characters (or
    percent-encodings of them) and one non-traversing path segment once
    decoded, which also rules out params, a query and a fragment.

    Args:
        redirect_uri: The redirect URI exactly as the client sent it.

    Returns:
        The provider name, or None when no exact-redirect provider matches.
    """
    for provider, uris in _PROVIDER_EXACT_URIS.items():
        if redirect_uri in uris:
            return provider
    if is_google_connected_apps_redirect_uri(redirect_uri):
        return GOOGLE_CONNECTED_APPS_PROVIDER
    for base, provider in _EXACT_REDIRECT_BASES:
        if not redirect_uri.startswith(base):
            continue
        raw_segment = redirect_uri[len(base) :]
        if not _EXACT_REDIRECT_RAW_SEGMENT_RE.fullmatch(raw_segment):
            continue
        segment = unquote(raw_segment)
        if _EXACT_REDIRECT_SEGMENT_RE.fullmatch(segment) and is_single_path_segment(segment):
            return provider
    return None


def detect_dcr_provider(redirect_uri: str, client_name: str) -> str:
    """Detect the DCR provider from ``redirect_uri`` (+ ``client_name`` for loopback).

    Returns one of ``"chatgpt"``, ``"claude"``, ``"cursor"``, ``"codex"``,
    ``"hermes"``, ``"openclaw"``, ``"gemini"``, ``"muse"``, ``"grok"``,
    ``"google_connected_apps"``, or ``"custom"``. The caller rejects
    ``"custom"`` with an RFC 6749 §5.2 error response.

    Strategy:
        1. RFC 8252 loopback redirects (``http://localhost`` / ``127.0.0.1`` /
           ``[::1]``) → fall back to ``client_name`` keyword match (NFKC
           normalized, case-insensitive substring) against
           ``_LOOPBACK_PROVIDER_KEYWORDS``, first match wins. This is the
           only path that yields ``codex`` / ``hermes`` / ``openclaw``
           (Codex CLI, Hermes Agent, OpenClaw — issue #1657).
        2. Otherwise → an exact-redirect provider (``_PROVIDER_EXACT_REDIRECTS``,
           ``gemini``): exact https host + pinned path prefix + one segment,
           compared as written (issue #2222); an exact-URI provider
           (``_PROVIDER_EXACT_URIS``, ``muse``, ``grok``): the whole URI as
           written (issues #2410, #2779); ``google_connected_apps``: the whole
           URI as written, listed in ``GOOGLE_CONNECTED_APPS_REDIRECT_URIS`` (issue #2773).
        3. Otherwise → match the parsed hostname (case-insensitive) against
           ``_PROVIDER_HOSTNAMES`` (``chatgpt`` / ``claude`` / ``cursor``)
           as exact host or single-suffix subdomain.

    Spec:
        RFC 8252 §7.3 — Loopback Interface Redirection.
        RFC 7591 §2 — DCR client metadata (``client_name``, ``redirect_uris``).
    """
    try:
        parsed = urlparse(redirect_uri)
    except (ValueError, AttributeError):
        return "custom"

    # Reject malformed authorities — ``urlparse`` is lenient and will happily
    # extract a clean ``hostname`` from inputs that have a junk port
    # (``http://chatgpt.com:443.evil.com/cb`` returns hostname ``"chatgpt.com"``)
    # or userinfo prefix (``http://attacker@chatgpt.com/cb``). A simple
    # hostname-suffix match would let those slip through and re-introduce
    # provider spoofing. Force a parse of the port to surface bad authorities,
    # and reject any redirect_uri that carries username/password — neither is
    # legitimate for the providers this DCR endpoint serves.
    if parsed.username is not None or parsed.password is not None:
        return "custom"
    try:
        _port = parsed.port  # raises ValueError on non-integer or out-of-range
    except ValueError:
        return "custom"
    del _port

    hostname = (parsed.hostname or "").lower()

    # 1) Loopback path (RFC 8252 native apps): http scheme + loopback host.
    if parsed.scheme == "http" and hostname in _LOOPBACK_HOSTS:
        normalized = _normalize_client_name(client_name)
        for keyword in _LOOPBACK_PROVIDER_KEYWORDS:
            if keyword in normalized:
                return keyword
        return "custom"

    # 2) Exact-redirect providers (#2222), before any suffix matching.
    exact_provider = _match_exact_redirect_provider(redirect_uri)
    if exact_provider is not None:
        return exact_provider

    # 3) Hostname suffix match for pre-existing providers. ``urlparse`` returns
    # ``None`` for inputs without a netloc (e.g. ``"not a url"``); the
    # ``or ""`` above turned that into an empty string — bail out early.
    if not hostname:
        return "custom"
    for provider, suffixes in _PROVIDER_HOSTNAMES.items():
        for suffix in suffixes:
            if hostname == suffix or hostname.endswith("." + suffix):
                return provider
    return "custom"


@dataclass(frozen=True)
class BuiltinRegistrationClient:
    """A client registration accepts without an operator's entry (#3298).

    Attributes:
        name: The provider value.
        redirect_uris: Its exact callbacks, compared whole and as written.
        rule: How else it is matched, one or more short sentences, or None.
    """

    name: str
    redirect_uris: tuple[str, ...]
    rule: str | None


def builtin_registration_clients() -> list[BuiltinRegistrationClient]:
    """The built-in clients, derived from the constants registration matches against.

    Read at call time, so the Google connected apps URIs are those configured now.
    """
    clients: list[BuiltinRegistrationClient] = []
    for provider in _DCR_ALLOWED_PROVIDERS:
        uris = [
            *_PROVIDER_EXACT_URIS.get(provider, ()),
            *(uri for uri, owner in _NATIVE_SCHEME_EXACT_URIS.items() if owner == provider),
        ]
        rules: list[str] = []
        if hostnames := _PROVIDER_HOSTNAMES.get(provider):
            rules.append(f"Any redirect URI on {', '.join(hostnames)} or a subdomain of one.")
        if provider in _LOOPBACK_PROVIDER_KEYWORDS:
            rules.append(
                "An http redirect URI on localhost, 127.0.0.1 or [::1] when client_name "
                f"contains '{provider}'."
            )
        if exact := _PROVIDER_EXACT_REDIRECTS.get(provider):
            hosts, prefix = exact
            rules.append(
                f"An https redirect URI on {', '.join(hosts)} whose path is {prefix} "
                "followed by one segment."
            )
        if provider == GOOGLE_CONNECTED_APPS_PROVIDER:
            uris.extend(get_settings().google_connected_apps_redirect_uri_list)
            rules.append("The redirect URIs set in GOOGLE_CONNECTED_APPS_REDIRECT_URIS.")
        clients.append(BuiltinRegistrationClient(provider, tuple(uris), " ".join(rules) or None))
    return clients


def is_builtin_redirect_uri(redirect_uri: str) -> bool:
    """Whether registration accepts ``redirect_uri`` for a built-in client.

    For the https URIs an operator's entry may hold ``client_name`` plays no
    part in the match, so none is given.
    """
    return (
        redirect_uri in _NATIVE_SCHEME_EXACT_URIS
        or detect_dcr_provider(redirect_uri, "") in _DCR_ALLOWED_PROVIDERS
    )


def _compact_name(name: str) -> str:
    """``name``'s key without punctuation and spaces (``google_connected_apps``
    and "Google Connected Apps" are one name)."""
    return re.sub(r"[\W_]+", "", registration_client_name_key(name))


# The provider values and display names an operator's entry cannot take.
_RESERVED_CLIENT_NAMES: frozenset[str] = frozenset(
    _compact_name(name)
    for name in (
        *_DCR_ALLOWED_PROVIDERS,
        *_LOOPBACK_CLIENT_LABELS,
        "custom",
        DEPLOYMENT_PROVIDER,
        OPERATOR_REGISTERED_PROVIDER,
    )
)


def is_reserved_client_name(name: str) -> bool:
    """Whether ``name`` is a built-in client's name or a reserved provider value."""
    return _compact_name(name) in _RESERVED_CLIENT_NAMES


async def _operator_listed_uris(candidates: list[str]) -> set[str]:
    """The ``candidates`` an enabled operator entry lists (#3298).

    Read from the database at each registration: a change applies to the next
    one in every process, with no restart.
    """
    if not candidates:
        return set()

    def _sync() -> set[str]:
        db_session = get_sync_session()
        try:
            return enabled_registration_redirect_uris(db_session, candidates)
        except Exception as e:
            db_session.rollback()
            logger.error("dcr_registration_clients_read_failed", error_type=type(e).__name__)
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Failed to register client",
            ) from e
        finally:
            db_session.close()

    return await _run_sync(_sync)


def _dcr_rate_limit_exempt(client_ip: str) -> bool:
    """Whether ``client_ip`` is in ``OAUTH_DCR_RATE_LIMIT_EXEMPT_CIDRS`` (#1741).

    An IPv4-mapped IPv6 address is compared as its IPv4 address. Anything that
    is not an IP address (for example ``"unknown"``) is never exempt.
    """
    networks = get_settings().oauth_dcr_rate_limit_exempt_networks
    if not networks:
        return False
    try:
        address = ipaddress.ip_address(client_ip)
    except ValueError:
        return False
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    return any(address in network for network in networks)


@router.post(
    "/register",
    response_model=OAuth2ClientWithSecretResponse,
    # RFC 7591 §3.2.1: DCR clients are always public
    # (``token_endpoint_auth_method="none"``); the spec forbids issuing a
    # ``client_secret`` to them. Returning even ``null`` lets some OAuth
    # client libraries Basic-Auth the token endpoint with an empty secret,
    # which authlib then rejects (Issue #689). Omit the field outright.
    response_model_exclude={"client_secret", "plaintext_secret"},
    status_code=status.HTTP_201_CREATED,
)
async def dynamic_client_registration(
    request: Request,
    data: DynamicClientRegistrationRequest,
) -> OAuth2ClientWithSecretResponse | JSONResponse:
    """Dynamic Client Registration (DCR) for MCP clients.

    Public endpoint for MCP clients to register themselves automatically.
    No authentication required - this follows MCP specification for DCR.

    Security controls:
    - Provider whitelist: chatgpt, claude, cursor by redirect hostname; for
      RFC 8252 loopback redirects, a ``client_name`` naming ChatGPT, Claude,
      Cursor, Codex, Hermes Agent or OpenClaw (issue #1657); gemini by an
      exact https redirect on Google's OAuth redirector hosts under
      ``/r/user_bound_custom-mcp-`` (issue #2222); muse by its exact callback
      URIs ``https://agent.meta.ai/api/hatch/oauth/callback``,
      ``https://muse.ai/api/hatch/oauth/callback`` and
      ``https://platform.muse.ai/oauth/credential-test/callback``
      (issues #2410, #2487); grok by its exact callback URI
      ``https://grok.com/connectors-oauth-exchange-code/`` (issue #2779);
      cursor also by its exact native callback
      ``cursor://anysphere.cursor-mcp/oauth/callback``, compared as written,
      the only non-http(s) URI DCR accepts (issue #3207).
      A redirect URI none of these matches is accepted when an enabled entry
      an operator added lists it, compared whole and as written; the entries
      are read at each request (issue #3298).
      Every entry of ``redirect_uris`` is checked on its own (#1686); entries that fail are
      left out of the registration and only the rest are stored and echoed
      (RFC 7591 §3.2.1). Refused with ``invalid_client_metadata`` only when
      no entry passes (#2232)
    - IP-based rate limiting (5 registrations per minute per IP); addresses in
      ``OAUTH_DCR_RATE_LIMIT_EXEMPT_CIDRS`` are not limited (#1741)
    - Redirect URI pattern validation
    - Automatic token_endpoint_auth_method="none" (public clients)

    Args:
        request: FastAPI request (for IP-based rate limiting)
        data: DCR request data

    Returns:
        Created client metadata. Per RFC 7591 §3.2.1, public clients
        (``token_endpoint_auth_method="none"``) do NOT receive a
        ``client_secret`` — the field is omitted from the JSON response
        via ``response_model_exclude`` (Issue #689). Clients authenticate
        the token endpoint using PKCE alone.

    Example:
        POST /api/v1/oauth/register
        {
          "client_name": "ChatGPT MCP",
          "redirect_uris": ["https://chatgpt.com/connector_platform_oauth_redirect"],
          "token_endpoint_auth_method": "none"
        }

    Spec:
        RFC 7591 - OAuth 2.0 Dynamic Client Registration Protocol
        RFC 7636 - PKCE (required for public clients)
        MCP Authorization Spec (2025-03-26)
    """
    # Get client IP for rate limiting
    client_ip = request.client.host if request.client else "unknown"

    # Check rate limit (5 registrations per minute per IP), unless the address
    # is in an operator-exempted range (#1741)
    count = 0
    if not _dcr_rate_limit_exempt(client_ip):
        rate_limit_key = f"dcr_rate_limit:{client_ip}"
        count = await increment_counter(rate_limit_key, ttl=60)

    if count > 5:
        logger.warning(
            "dcr_rate_limit_exceeded",
            ip=client_ip,
            count=count,
        )
        return rfc6749_error_response(
            error="invalid_request",
            description="Too many registration requests. Please try again later.",
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        )

    # Detect the provider of every redirect_uri (hostname suffix match) with a
    # client_name keyword fallback for RFC 8252 loopback redirects. See
    # ``detect_dcr_provider`` above for the rationale. Each redirect_uri is
    # judged on its own (#1686); the ones that fail are left out of the
    # registration rather than refusing it (#2232, RFC 7591 §3.2.1 lets the
    # server replace requested metadata). What #1686 protects is the stored
    # list: a refused entry is never stored, so /authorize and /token never
    # accept it, and the client is the one the caller could get by sending the
    # passing entries alone. The registration is refused only when none
    # passes. The client's provider is the first *passing* entry's, except
    # that google_connected_apps (#2773) is only ever the provider of a list
    # made of its configured URIs alone (see below).
    #
    # A URI no built-in client uses is then looked up among the enabled entries
    # an operator added (#3298): the whole string as sent, one query for all of
    # them. An entry never costs a built-in client a callback: a list accepted
    # as google_connected_apps alone is registered as it would be without any
    # entry, since one more accepted URI would drop the configured ones (below).
    judged: list[tuple[str, str | None]] = []
    not_builtin: list[str] = []
    for uri in data.redirect_uris:
        # #3207: an exact native-scheme callback, the raw string as sent (no
        # parsing, normalisation or case folding).
        native_provider = _NATIVE_SCHEME_EXACT_URIS.get(uri)
        if native_provider is not None:
            judged.append((uri, native_provider))
            continue
        # DCR replaces refused metadata entries (#2238); manual management
        # keeps its strict Pydantic validator. A malformed URL can raise.
        try:
            valid_pattern = is_valid_redirect_uri_pattern(uri)
        except ValueError:
            valid_pattern = False
        if not valid_pattern:
            judged.append((uri, None))
            continue
        provider = detect_dcr_provider(uri, data.client_name)
        if provider in _DCR_ALLOWED_PROVIDERS:
            judged.append((uri, provider))
        else:
            judged.append((uri, None))
            not_builtin.append(uri)

    builtin_providers = {provider for _, provider in judged if provider is not None}
    operator_listed = (
        set()
        if builtin_providers == {GOOGLE_CONNECTED_APPS_PROVIDER}
        else await _operator_listed_uris(not_builtin)
    )
    accepted: list[tuple[str, str]] = []
    refused: list[str] = []
    for uri, provider in judged:
        if provider is None and uri in operator_listed:
            provider = OPERATOR_REGISTERED_PROVIDER
        if provider is None:
            refused.append(uri)
        else:
            accepted.append((uri, provider))

    # A google_connected_apps client keeps its refresh token on refresh
    # (#2773), so it must have no callback but the configured ones: next to
    # any other accepted entry (a loopback, a gemini binding, another
    # provider's callback) the configured entries are dropped, and the rest
    # are registered as they would be without them.
    connected_app_uris = [
        uri for uri, provider in accepted if provider == GOOGLE_CONNECTED_APPS_PROVIDER
    ]
    if connected_app_uris and len(connected_app_uris) != len(accepted):
        refused.extend(connected_app_uris)
        accepted = [
            (uri, provider)
            for uri, provider in accepted
            if provider != GOOGLE_CONNECTED_APPS_PROVIDER
        ]

    if not accepted:
        logger.warning(
            "dcr_provider_rejected",
            ip=client_ip,
            redirect_uri=_redact_dcr_redirect_uri_for_log(refused[0]),
            refused_redirect_uris=len(refused),
            redirect_uris=len(data.redirect_uris),
            refused=_redact_dcr_redirect_uris_for_log(refused),
        )
        return rfc6749_error_response(
            error="invalid_client_metadata",
            description=(
                "Dynamic client registration is only allowed for: "
                f"{', '.join(_DCR_ALLOWED_PROVIDERS)}. "
                "Native CLIs (RFC 8252) must use http://localhost, "
                "http://127.0.0.1, or http://[::1] with a recognized "
                f"client_name ({' / '.join(_LOOPBACK_CLIENT_LABELS)}). "
                f"Gemini must use {_GEMINI_REDIRECT_HOSTS_TEXT} with the path "
                f"{_PROVIDER_EXACT_REDIRECTS['gemini'][1]}<one segment> and no "
                "query or fragment. "
                f"Muse must use exactly {_MUSE_CALLBACKS_TEXT}. "
                f"Grok must use exactly {_PROVIDER_EXACT_URIS['grok'][0]}. "
                f"Cursor's native callback must be exactly {_CURSOR_NATIVE_URI}. "
                "Google connected apps must use only the redirect URIs this "
                "server is configured with. "
                "An operator of this server can allow other clients."
            ),
        )

    # Request order is kept; nothing is deduplicated or reordered.
    redirect_uris = [uri for uri, _ in accepted]
    detected_provider = accepted[0][1]
    if refused:
        logger.warning(
            "dcr_redirect_uris_dropped",
            ip=client_ip,
            provider=detected_provider,
            dropped_redirect_uris=len(refused),
            registered_redirect_uris=len(redirect_uris),
            redirect_uris=len(data.redirect_uris),
            dropped=_redact_dcr_redirect_uris_for_log(refused),
        )

    # #1831: sync session work runs off the event loop (see _run_sync).
    def _sync():
        db_session = get_sync_session()

        try:
            # See route-decorator comment above for the RFC 7591 §3.2.1 rationale.
            # The sentinel ``client_secret_hash=""`` satisfies the NOT NULL column
            # without storing a forgeable hash — authlib short-circuits the secret
            # check on the "none" branch (kagura-memory 19adf25b).
            client_id = f"oauth_{secrets.token_urlsafe(16)}"

            # The requested scopes this server defines; DCR_DEFAULT_SCOPE when that
            # holds no memory scope (#1686).
            scope = registration_scope(data.scope)

            client = OAuth2Client(
                client_id=client_id,
                client_secret_hash="",  # Public client sentinel (Issue #689)
                client_name=data.client_name,
                redirect_uris=redirect_uris,
                grant_types=data.grant_types,
                response_types=data.response_types,
                scope=scope,
                token_endpoint_auth_method="none",  # Force public client for DCR  # noqa: S106 — not a credential
                owner_id=None,  # DCR clients have no owner
                workspace_id=None,  # Global clients
                provider=detected_provider,
                plaintext_secret_encrypted=None,  # Issue #689: no secret to store
                visibility_expires_at=None,
            )

            db_session.add(client)
            db_session.commit()
            db_session.refresh(client)

            logger.info(
                "dcr_client_registered",
                client_id=client_id,
                provider=detected_provider,
                ip=client_ip,
            )

            # RFC 7591 §3.2.1: public client → omit client_secret / plaintext_secret
            return OAuth2ClientWithSecretResponse(
                client_id=client.client_id,
                client_name=client.client_name,
                redirect_uris=client.redirect_uris,
                grant_types=client.grant_types,
                response_types=client.response_types,
                scope=client.scope,
                token_endpoint_auth_method=client.token_endpoint_auth_method,
                owner_id=client.owner_id,
                provider=client.provider,
                created_at=to_utc_iso(client.created_at) or "",
                client_secret=None,
                plaintext_secret=None,
                is_visible=False,
                visibility_expires_at=None,
            )

        except Exception as e:
            db_session.rollback()
            logger.error("dcr_registration_failed", error=str(e), ip=client_ip)
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Failed to register client: {str(e)}",
            ) from e

        finally:
            db_session.close()

    return await _run_sync(_sync)


@router.get("/clients/{client_id}", response_model=OAuth2ClientResponse)
async def get_oauth2_client(
    request: Request,
    client_id: str,
    user: SessionUser,
) -> OAuth2ClientResponse:
    """Get OAuth2 client details.

    A client of another host profile is answered like an id that does not exist (#3406).

    Args:
        client_id: OAuth2 client ID

    Returns:
        Client details (without secret)

    Example:
        GET /api/v1/oauth/clients/oauth_abc123
    """

    # #1831: sync session work runs off the event loop (see _run_sync).
    def _sync():
        db_session = get_sync_session()

        try:
            client = load_client_sync(
                db_session, client_id, host_profile=request_profile_id(request)
            )

            if not client:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"OAuth2 client not found: {client_id}",
                )

            # SECURITY: Check owner (Issue #93-3)
            # An ownerless client (DCR, the built-in CLI client, a
            # deployment-defined client, #3262) has no owner to match.
            current_user_id = get_current_user_id(request)
            if client.owner_id is None or client.owner_id != current_user_id:
                raise AuthorizationError(message="You are not allowed to access this client")

            # Decrypt secret if visible + owner
            from utils.encryption import get_encryptor

            plaintext_secret = None
            # Same rule as the list endpoint: not hidden AND the one-time
            # visibility window (Migration 034) has not closed.
            is_visible = client.hidden_at is None and (
                client.visibility_expires_at is None or client.visibility_expires_at > utcnow()
            )

            if (
                current_user_id == client.owner_id
                and is_visible
                and client.plaintext_secret_encrypted
            ):
                try:
                    plaintext_secret = get_encryptor().decrypt(client.plaintext_secret_encrypted)
                except Exception as e:
                    logger.error(f"Failed to decrypt secret for client {client.client_id}: {e}")

            return OAuth2ClientResponse(
                client_id=client.client_id,
                client_name=client.client_name,
                redirect_uris=client.redirect_uris,
                grant_types=client.grant_types,
                response_types=client.response_types,
                scope=client.scope,
                token_endpoint_auth_method=client.token_endpoint_auth_method,
                owner_id=client.owner_id,
                provider=client.provider,
                created_at=to_utc_iso(client.created_at) or "",
                # Migration 034-035: Visibility fields
                plaintext_secret=plaintext_secret,
                is_visible=is_visible,
                visibility_expires_at=to_utc_iso(client.visibility_expires_at),
            )

        finally:
            db_session.close()

    return await _run_sync(_sync)


@router.put("/clients/{client_id}", response_model=OAuth2ClientResponse)
async def update_oauth2_client(
    request: Request,
    client_id: str,
    data: OAuth2ClientUpdateRequest,
    user: SessionUser,
) -> OAuth2ClientResponse:
    """Update OAuth2 client.

    A client of another host profile is answered like an id that does not exist (#3406).

    Args:
        client_id: OAuth2 client ID
        data: Update data

    Returns:
        Updated client

    Example:
        PUT /api/v1/oauth/clients/oauth_abc123
        {
          "client_name": "My App (Updated)",
          "redirect_uris": ["https://example.com/callback"]
        }

    Note:
        - client_secret cannot be updated (create new client if needed)
        - Can update: name, redirect_uris, scope, token_endpoint_auth_method
    """

    # #1831: sync session work runs off the event loop (see _run_sync).
    def _sync():
        db_session = get_sync_session()

        try:
            client = load_client_sync(
                db_session, client_id, host_profile=request_profile_id(request)
            )

            if not client:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"OAuth2 client not found: {client_id}",
                )

            # SECURITY (issue #1021): only the owner may update the client. The
            # sibling get/hide/regenerate handlers all enforce this; without it any
            # authenticated user could overwrite another tenant's redirect_uris
            # (authorization-code interception). DCR clients (owner_id is None, e.g.
            # ChatGPT/Claude/Cursor connectors) have no owner and must never be
            # mutable via this session-user endpoint — reject them explicitly rather
            # than relying on the `None != user_id` coincidence.
            current_user_id = get_current_user_id(request)
            if client.owner_id is None or client.owner_id != current_user_id:
                raise AuthorizationError(message="You are not allowed to modify this client")

            # Update fields; history names the fields that actually changed.
            changed: list[str] = []
            for attribute, field, value in (
                ("client_name", "name", data.client_name),
                ("redirect_uris", "redirect_uris", data.redirect_uris),
                ("scope", "scope", data.scope),
                (
                    "token_endpoint_auth_method",
                    "token_endpoint_auth_method",
                    data.token_endpoint_auth_method,
                ),
            ):
                if value is not None and getattr(client, attribute) != value:
                    setattr(client, attribute, value)
                    changed.append(field)
            if changed:
                _record_client_history(
                    db_session, client, current_user_id, "credential.updated", changed
                )

            db_session.commit()
            db_session.refresh(client)

            logger.info("oauth2_client_updated", client_id=client_id)

            return OAuth2ClientResponse(
                client_id=client.client_id,
                client_name=client.client_name,
                redirect_uris=client.redirect_uris,
                grant_types=client.grant_types,
                response_types=client.response_types,
                scope=client.scope,
                token_endpoint_auth_method=client.token_endpoint_auth_method,
                owner_id=client.owner_id,
                provider=client.provider,
                created_at=to_utc_iso(client.created_at) or "",
                # Migration 034-035: Visibility fields (no secret on update)
                plaintext_secret=None,
                is_visible=client.hidden_at is None,
                visibility_expires_at=to_utc_iso(client.visibility_expires_at),
            )

        except HTTPException:
            db_session.rollback()
            raise

        except AuthorizationError:
            # Surface as a 403 via the global MemoryCloudException handler — must
            # not be swallowed by the generic 500 catch below (issue #1021).
            db_session.rollback()
            raise

        except Exception as e:
            db_session.rollback()
            logger.error("oauth2_client_update_failed", client_id=client_id, error=str(e))
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Failed to update OAuth2 client: {str(e)}",
            ) from e

        finally:
            db_session.close()

    return await _run_sync(_sync)


@router.post("/clients/{client_id}/hide")
async def hide_oauth2_client_secret(
    request: Request,
    client_id: str,
    user: SessionUser,
) -> dict:
    """Hide OAuth2 client secret (Owner only).

    Sets hidden_at timestamp and deletes plaintext_secret_encrypted.

    A client of another host profile is answered like an id that does not exist (#3406).

    Args:
        client_id: OAuth2 client ID

    Returns:
        Status message
    """

    # #1831: sync session work runs off the event loop (see _run_sync).
    def _sync():
        db_session = get_sync_session()

        try:
            client = load_client_sync(
                db_session, client_id, host_profile=request_profile_id(request)
            )

            if not client:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"OAuth2 client not found: {client_id}",
                )

            # SECURITY: Check owner
            current_user_id = get_current_user_id(request)
            if client.owner_id is None or client.owner_id != current_user_id:
                raise AuthorizationError(message="Only owner can hide OAuth2 client secret")

            # Hide secret

            client.hidden_at = utcnow()
            client.visibility_expires_at = None  # Cancel auto-hide
            client.plaintext_secret_encrypted = None  # Delete encrypted secret

            db_session.commit()

            logger.info(
                "oauth2_client_secret_hidden", client_id=client_id, owner_id=current_user_id
            )

            return {"status": "hidden", "client_id": client_id}

        except HTTPException:
            db_session.rollback()
            raise

        except AuthorizationError:
            # Owner guard: the global handler answers 403 (#1021).
            db_session.rollback()
            raise

        except Exception as e:
            db_session.rollback()
            logger.error("oauth2_client_hide_failed", client_id=client_id, error=str(e))
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Failed to hide OAuth2 client secret: {str(e)}",
            ) from e

        finally:
            db_session.close()

    return await _run_sync(_sync)


@router.post(
    "/clients/{client_id}/regenerate-secret", response_model=OAuth2ClientWithSecretResponse
)
async def regenerate_oauth2_client_secret(
    request: Request,
    background_tasks: BackgroundTasks,
    client_id: str,
    user: SessionUser,
) -> OAuth2ClientWithSecretResponse:
    """Regenerate OAuth2 client secret.

    Issue #169: Secret regeneration feature. Issue #1752: the owner is emailed
    a security notice after the commit.

    WARNING: This immediately invalidates the old secret. Update all applications.

    A client of another host profile is answered like an id that does not exist (#3406).

    Args:
        client_id: OAuth2 client ID

    Returns:
        Updated client with new client_secret (only shown once)

    Example:
        POST /api/v1/oauth/clients/oauth_abc123/regenerate-secret
    """

    # #1831: sync session work runs off the event loop (see _run_sync).
    def _sync():
        db_session = get_sync_session()

        try:
            client = load_client_sync(
                db_session, client_id, host_profile=request_profile_id(request)
            )

            if not client:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"OAuth2 client not found: {client_id}",
                )

            # SECURITY: Check owner (Issue #93-3)
            current_user_id = get_current_user_id(request)
            if client.owner_id is None or client.owner_id != current_user_id:
                raise AuthorizationError(
                    message="You are not allowed to regenerate this client's secret"
                )

            # Generate new secret
            new_client_secret = secrets.token_urlsafe(32)
            new_client_secret_hash = hashlib.sha256(new_client_secret.encode()).hexdigest()

            # Migration 035: Encrypt plaintext for storage
            from datetime import timedelta

            from utils.encryption import get_encryptor

            plaintext_secret_encrypted = get_encryptor().encrypt(new_client_secret)

            # Update client
            client.client_secret_hash = new_client_secret_hash
            client.plaintext_secret_encrypted = plaintext_secret_encrypted  # Migration 035
            client.hidden_at = None  # Make visible
            client.visibility_expires_at = utcnow() + timedelta(minutes=10)  # 10 minutes
            # The old secret stops working now: revoked, then a new one issued
            # (as the admin rotation of a member's credential records it).
            for operation in ("credential.revoked", "credential.issued"):
                _record_client_history(
                    db_session, client, current_user_id, operation, ["credential"]
                )

            db_session.commit()
            db_session.refresh(client)
            schedule_security_notification(
                background_tasks,
                user_id=current_user_id,
                event=SecurityEvent.OAUTH_SECRET_REGENERATED,
                request=request,
                client_name=client.client_name,
            )

            logger.info(
                "oauth2_client_secret_regenerated",
                client_id=client_id,
                owner_id=current_user_id,
            )

            # Return response with new client_secret (only shown once)
            return OAuth2ClientWithSecretResponse(
                client_id=client.client_id,
                client_name=client.client_name,
                redirect_uris=client.redirect_uris,
                grant_types=client.grant_types,
                response_types=client.response_types,
                scope=client.scope,
                token_endpoint_auth_method=client.token_endpoint_auth_method,
                owner_id=client.owner_id,
                provider=client.provider,  # Migration 036
                created_at=to_utc_iso(client.created_at) or "",
                client_secret=new_client_secret,  # New secret - only shown once!
                # Migration 034-035: Visibility fields
                plaintext_secret=new_client_secret,  # Same as client_secret
                is_visible=True,  # Newly regenerated = visible
                visibility_expires_at=to_utc_iso(client.visibility_expires_at),
            )

        except HTTPException:
            db_session.rollback()
            raise

        except AuthorizationError:
            # Owner guard: the global handler answers 403 (#1021).
            db_session.rollback()
            raise

        except Exception as e:
            db_session.rollback()
            logger.error(
                "oauth2_client_secret_regenerate_failed", client_id=client_id, error=str(e)
            )
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Failed to regenerate client secret: {str(e)}",
            ) from e

        finally:
            db_session.close()

    return await _run_sync(_sync)


@router.delete("/clients/{client_id}", status_code=status.HTTP_204_NO_CONTENT, response_model=None)
async def delete_oauth2_client(
    request: Request,
    client_id: str,
    user: SessionUser,
):
    """Delete OAuth2 client.

    A client of another host profile is answered like an id that does not exist (#3406).

    Args:
        client_id: OAuth2 client ID

    Returns:
        No content

    Example:
        DELETE /api/v1/oauth/clients/oauth_abc123

    Note:
        - Deleting a client will CASCADE delete all associated tokens
        - This action cannot be undone
    """

    # #1831: sync session work runs off the event loop (see _run_sync).
    def _sync():
        db_session = get_sync_session()

        try:
            client = load_client_sync(
                db_session, client_id, host_profile=request_profile_id(request)
            )

            if not client:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"OAuth2 client not found: {client_id}",
                )

            # SECURITY (issue #1021): only the owner may delete the client. Deleting
            # CASCADE-removes all associated tokens, so without this guard any
            # authenticated user could force-logout / DoS another tenant's
            # integration by client_id alone. DCR clients (owner_id is None) have no
            # owner and must never be deletable via this session-user endpoint.
            current_user_id = get_current_user_id(request)
            if client.owner_id is None or client.owner_id != current_user_id:
                raise AuthorizationError(message="You are not allowed to delete this client")

            _record_client_history(
                db_session, client, current_user_id, "credential.revoked", ["credential"]
            )
            db_session.delete(client)
            db_session.commit()

            logger.info("oauth2_client_deleted", client_id=client_id)

        except HTTPException:
            db_session.rollback()
            raise

        except AuthorizationError:
            # Surface as a 403 via the global MemoryCloudException handler — must
            # not be swallowed by the generic 500 catch below (issue #1021).
            db_session.rollback()
            raise

        except Exception as e:
            db_session.rollback()
            logger.error("oauth2_client_delete_failed", client_id=client_id, error=str(e))
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Failed to delete OAuth2 client: {str(e)}",
            ) from e

        finally:
            db_session.close()

    return await _run_sync(_sync)


# ============================================================================
# OAuth2 Provider Management Endpoints
# ============================================================================


@router.get("/providers", response_model=list[OAuth2ProviderResponse])
async def list_oauth2_providers(
    request: Request,
    admin: dict = Depends(require_admin),
) -> list[OAuth2ProviderResponse]:
    """List configured OAuth2 providers.

    Returns:
        List of OAuth2 providers (Google, GitHub, etc.)

    Example:
        GET /api/v1/oauth/providers

    Note:
        This endpoint returns OAuth2 providers configured in .env file
        for user login (not OAuth2 clients registered by users).
    """
    import os

    providers = []

    # Google OAuth2 Provider
    google_client_id = os.getenv("GOOGLE_CLIENT_ID")
    if google_client_id:
        providers.append(
            OAuth2ProviderResponse(
                name="google",
                display_name="Google",
                client_id=google_client_id,
                authorization_url="https://accounts.google.com/o/oauth2/v2/auth",
                token_url="https://oauth2.googleapis.com/token",  # noqa: S106 — not a credential
                scopes=["openid", "email", "profile"],
                enabled=True,
                configured=True,
            )
        )

    # GitHub OAuth2 Provider
    github_client_id = os.getenv("GITHUB_CLIENT_ID")
    if github_client_id:
        providers.append(
            OAuth2ProviderResponse(
                name="github",
                display_name="GitHub",
                client_id=github_client_id,
                authorization_url="https://github.com/login/oauth/authorize",
                token_url="https://github.com/login/oauth/access_token",  # noqa: S106 — not a credential
                scopes=["read:user", "user:email"],
                enabled=True,
                configured=True,
            )
        )

    # Azure AD OAuth2 Provider (optional)
    azure_client_id = os.getenv("AZURE_CLIENT_ID")
    if azure_client_id:
        azure_tenant_id = os.getenv("AZURE_TENANT_ID", "common")
        providers.append(
            OAuth2ProviderResponse(
                name="azure",
                display_name="Microsoft Azure AD",
                client_id=azure_client_id,
                authorization_url=f"https://login.microsoftonline.com/{azure_tenant_id}/oauth2/v2.0/authorize",
                token_url=f"https://login.microsoftonline.com/{azure_tenant_id}/oauth2/v2.0/token",
                scopes=["openid", "email", "profile"],
                enabled=True,
                configured=True,
            )
        )

    return providers


# ============================================================================
# OAuth2 Authorization Flow Endpoints (Phase 1.4 Part B)
# ============================================================================


# Helper function: Get current user from session
def get_current_user_from_session(request: Request) -> _OAuthUser | None:
    """Get authenticated user from SessionMiddleware.

    Carries the browser session id too, so a grant written on this user's
    behalf can re-check the session under the owner lock (#1770).

    Args:
        request: FastAPI request with request.state.user

    Returns:
        _OAuthUser or None if not authenticated
    """
    if not hasattr(request.state, "user") or not request.state.user:
        return None

    user_data = request.state.user
    session_id = request.cookies.get(SESSION_COOKIE_NAME)

    if isinstance(user_data, dict):
        return _OAuthUser(
            user_id=user_data.get("user_id") or user_data.get("sub") or user_data.get("email"),
            email=user_data.get("email"),
            session_id=session_id,
        )
    else:
        return _OAuthUser(
            user_id=getattr(user_data, "user_id", None) or getattr(user_data, "email", None),
            email=getattr(user_data, "email", None),
            session_id=session_id,
        )


def _append_query_params(url: str, extra: dict[str, str]) -> str:
    """Merge query params into ``url``, with ``extra`` winning on collisions.

    Issue #218 (PR review, round 1): the OAuth deny / error redirect
    paths used to do ``f"{redirect_uri}?{urlencode(params)}"`` which
    produces a malformed URL with a double ``?`` whenever the registered
    ``redirect_uri`` already carries a query string. RFC 6749 §3.1.2
    explicitly allows query strings on exact-match redirect URIs, and
    ``is_valid_redirect_uri_pattern`` accepts them, so this is reachable
    in production. The bug silently breaks the OAuth client's view of
    ``error=access_denied`` (it ends up nested inside the existing
    query value).

    Issue #218 (PR review, round 2): on top of the double-``?`` fix,
    collisions between pre-existing keys and ``extra`` must be resolved
    in favour of ``extra``. OAuth response params (``error``, ``state``,
    ``error_description``) are the *authoritative* value for that
    response; if a registered redirect_uri happened to carry a baked-in
    ``state=old`` or similar, duplicating the key would let many clients
    pick the first occurrence and silently ignore the one we just set.

    Args:
        url: Base URL — may already contain a query string and/or fragment.
        extra: Mapping of additional query parameters. Keys in ``extra``
            override any existing parameters with the same name.

    Returns:
        URL with ``extra`` merged into the existing query string using
        ``&`` as the separator. Fragment is preserved.
    """
    parts = urlsplit(url)
    override_keys = set(extra)
    merged = [
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if key not in override_keys
    ]
    merged.extend(extra.items())
    return urlunsplit(parts._replace(query=urlencode(merged)))


def _redact_redirect_uri_for_log(redirect_uri: str | None) -> str:
    """Log a bounded URI without credentials, query, fragment or user binding.

    Both authorization and DCR use this same masking path (#2238). Invalid
    URLs have a fixed marker: falling back to raw input could expose secrets.
    """
    if not redirect_uri:
        return "<missing>"
    try:
        parts = urlsplit(redirect_uri)
        if not parts.scheme or not parts.netloc or not parts.hostname:
            return "<invalid redirect URI>"
        _ = parts.port
    except ValueError:
        return "<invalid redirect URI>"
    path = parts.path
    lowered = path.lower()
    decoded = unquote(path).lower()
    for _hosts, prefix in _PROVIDER_EXACT_REDIRECTS.values():
        index = lowered.find(prefix.lower())
        if index != -1:
            path = path[: index + len(prefix)] + _DCR_LOG_SEGMENT_MASK
            break
        if prefix.lower() in decoded:
            path = _DCR_LOG_ENCODED_PATH_MASK
            break
    netloc = parts.netloc.rpartition("@")[2]
    redacted = urlunsplit((parts.scheme, netloc, path, "", ""))
    # Strip control characters even from refused, attacker-provided paths.
    redacted = re.sub(r"[\x00-\x1f\x7f]", "", redacted)
    return redacted[:253] + "..." if len(redacted) > 256 else redacted


# At most this many redirect URIs are listed in one DCR warning; the count
# fields carry the total. The request accepts at most 100 URIs (#2238);
# this smaller cap keeps warning logs compact (#2232).
_DCR_LOG_MAX_REDIRECT_URIS = 10

# Replaces the per-user binding segment after an exact-redirect path prefix.
_DCR_LOG_SEGMENT_MASK = "<segment>"

# Replaces a whole path that holds an exact-redirect prefix only once
# percent-decoded (``/r/user_bound_custom%2Dmcp-...``): the raw text has no
# prefix to cut after, so nothing of it is logged.
_DCR_LOG_ENCODED_PATH_MASK = "/<encoded binding path>"


def _redact_dcr_redirect_uri_for_log(redirect_uri: str) -> str:
    """Use the common authorization/DCR masking, including exact user bindings."""
    return _redact_redirect_uri_for_log(redirect_uri)


def _redact_dcr_redirect_uris_for_log(redirect_uris: list[str]) -> list[str]:
    """The first ``_DCR_LOG_MAX_REDIRECT_URIS`` entries, each redacted for the log."""
    return [
        _redact_dcr_redirect_uri_for_log(uri) for uri in redirect_uris[:_DCR_LOG_MAX_REDIRECT_URIS]
    ]


def _resolve_oauth_locale(request: Request, db_session, user_email: str | None) -> str:
    """Resolve the locale for OAuth authorize/error pages.

    Priority: ``?locale=`` query param > ``User.locale`` > ``Accept-Language``
    header > ``"en"``. ``db_session`` is the sync OAuth session and may be
    queried for the user's stored preference.

    Args:
        request: FastAPI request whose query params and headers are inspected.
        db_session: Synchronous SQLAlchemy session used for the optional
            ``User.locale`` lookup. May be ``None`` to skip the DB lookup.
        user_email: Email of the authenticated user, or ``None`` if not
            available. Used as the lookup key for ``User.locale``.

    Returns:
        Locale code such as ``"en"`` or ``"ja"``. Always returns a non-empty
        string.
    """
    locale = request.query_params.get("locale")
    if not locale and db_session is not None and user_email:
        db_user = db_session.query(User).filter_by(email=user_email).first()
        if db_user and db_user.locale:
            locale = db_user.locale
    if not locale:
        accept_lang = request.headers.get("Accept-Language", "")
        if accept_lang.startswith("ja"):
            locale = "ja"
    if not locale:
        locale = "en"
    return locale


def _validate_authorize_redirect_uri(
    db_session,
    client_id: str | None,
    redirect_uri: str | None,
    *,
    host_profile: str,
) -> bool:
    """Return ``True`` iff the client exists and accepts ``redirect_uri``.

    Issue #218: Used by both GET and POST ``/authorize`` to enforce
    redirect_uri registration *before* the consent UI is rendered or any
    303 redirect is issued. The lookup is intentionally tolerant of missing
    inputs (returning ``False``) so that callers can route every failure
    through the same error path.

    Args:
        db_session: Synchronous SQLAlchemy session.
        client_id: ``client_id`` from the request, or ``None``.
        redirect_uri: Incoming ``redirect_uri`` from the request, or ``None``.
        host_profile: The profile of the request; a client of another profile
            is no client (#3406).

    Returns:
        ``True`` if the client is registered and the redirect_uri matches at
        least one of its registered patterns, ``False`` otherwise.
    """
    if not client_id or not redirect_uri:
        return False
    client = load_client_sync(db_session, client_id, host_profile=host_profile)
    if not client:
        return False
    return client.check_redirect_uri(redirect_uri)


# #3412: the page of an additional host profile for each page of the default one.
_PROFILE_TEMPLATES = {
    "oauth_authorize.html": "oauth_profile_authorize.html",
    "oauth_authorize_error.html": "oauth_profile_error.html",
    "oauth_authorize_loopback.html": "oauth_profile_loopback.html",
}


def _page_and_texts(request: Request, template: str, locale: str) -> tuple[str, dict[str, Any]]:
    """The template of a page and its texts, for the host profile of the request (#3412).

    Settings only, so it may run on the event loop.

    Args:
        request: The ``/authorize`` request.
        template: The page of the default host profile.
        locale: Resolved locale code (``"en"``/``"ja"``).

    Returns:
        The template name and the context keys ``messages`` and, on an additional
        profile, ``service_name``.
    """
    service = profile_display_name(request_profile_id(request))
    if service is None:
        return template, {"messages": get_oauth_messages(locale)}
    return _PROFILE_TEMPLATES[template], {
        "messages": get_profile_oauth_messages(locale, service),
        "service_name": service,
    }


def _render_profile_access_error(request: Request) -> HTMLResponse | None:
    """The page for a session held for the host profile of the request (#3412).

    On an additional profile only: the account is signed in there but may not use the
    profile, or that could not be read. A redirect to the sign-in page would loop.
    The page names neither the client nor the account.

    Returns:
        The page (403, or 503 when the decision could not be read), or ``None`` on
        the default profile and when the session is not held for its profile.
    """
    if request_profile_id(request) == DEFAULT_PROFILE_ID:
        return None
    outcome = profile_gate_outcome(request)
    if outcome not in ("refused", "unavailable"):
        return None
    logger.info(
        "oauth_authorize_profile_access_refused",
        client_id=request.query_params.get("client_id"),
        method=request.method,
        outcome=outcome,
    )
    locale = _resolve_oauth_locale(request, None, None)
    template, texts = _page_and_texts(request, "oauth_authorize_error.html", locale)
    return templates.TemplateResponse(
        request,
        template,
        {**texts, "locale": locale, "access": outcome},
        status_code=403 if outcome == "refused" else 503,
        headers=_CONSENT_PAGE_HEADERS,
    )


def _profile_login_url(request: Request) -> str:
    """The sign-in page of an additional host profile, and the way back (#3412).

    Both addresses are on the origin of the settings, never on that of
    ``request.url``: it is built from the ``Host`` header and the proxy scheme.
    """
    settings = oauth_profile(request_profile_id(request))
    if settings is None:  # pragma: no cover - the route dependency refused such a request
        raise SurfaceSwitchedOffError()
    origin = settings.authorization_origin
    # The query as it was sent; only a character that no address holds is escaped.
    query = quote(request.scope["query_string"], safe="%/:?@!$&'()*+,;=[]")
    return_to = f"{origin}/api/v1/oauth/authorize?{query}"
    return f"{origin}/login?return_to={quote(return_to, safe='')}"


def _render_invalid_redirect_uri_error(
    request: Request,
    locale: str,
    incoming_redirect_uri: str | None,
) -> HTMLResponse:
    """Render an HTML error page for an unregistered ``redirect_uri``.

    Issue #218: When the incoming ``redirect_uri`` does not match any pattern
    registered with the OAuth client, both GET and POST ``/authorize`` must
    refuse to render the consent screen *and* refuse to 303-redirect to the
    untrusted URI. RFC 6749 §4.1.2.1 explicitly forbids redirecting in this
    case — the authorization server must inform the resource owner directly.

    The page also closes a phishing rendering gadget: without this guard,
    an attacker could craft a link to ``/authorize`` with a legitimate
    ``client_id`` and a hostile ``redirect_uri``; Kagura would render the
    real consent screen (with the legitimate client name) and only fail at
    POST time, normalising "Authorize on kagura-ai.com for unknown sites".

    Args:
        request: FastAPI request, used by Starlette's ``TemplateResponse``.
        locale: Resolved locale code (``"en"``/``"ja"``).
        incoming_redirect_uri: The offending URI from the request, shown to
            the user verbatim (Jinja2 auto-escapes it). May be ``None``.

    Returns:
        ``HTMLResponse`` with ``status_code=400`` and the rendered error
        template.
    """
    template, texts = _page_and_texts(request, "oauth_authorize_error.html", locale)
    return templates.TemplateResponse(
        request,
        template,
        {
            **texts,
            "locale": locale,
            "redirect_uri": incoming_redirect_uri or "",
        },
        status_code=400,
        headers=_CONSENT_PAGE_HEADERS,
    )


def _repeated_authorization_parameter(request: Request) -> str | None:
    """The first single-valued authorization parameter repeated in the query.

    Both ``/authorize`` routes read the OAuth parameters from the query string
    only (the consent POST ignores them in its form, #2199), so the payload is
    query-only. ``resource`` may repeat (RFC 8707 §2) (#2208).

    Args:
        request: The ``GET`` or consent ``POST /authorize`` request.

    Returns:
        The parameter name, or ``None`` when each is sent at most once.
    """
    return repeated_parameter(
        StarletteOAuth2Payload(request, include_form=False),
        AUTHORIZATION_REQUEST_SINGLE_VALUED,
    )


def _repeated_parameter_error(name: str) -> InvalidRequestError:
    """The ``invalid_request`` error for a parameter sent more than once.

    Shared with the token endpoint's refusal. Names only, never values.
    """
    return InvalidRequestError(description=f"Parameter {name} is included more than once")


def _render_authorization_request_error(
    request: Request,
    locale: str,
    error: OAuth2Error,
    *,
    body_key: str | None = None,
) -> HTMLResponse:
    """Render the error page for an authorization request refused before consent.

    ``GET /authorize`` shows this page rather than redirecting, so nothing is
    sent back to the client before the user has acted (#1686). The error code
    and description are shown for the user to pass on to the app's developer.

    Args:
        request: FastAPI request, used by Starlette's ``TemplateResponse``.
        locale: Resolved locale code (``"en"``/``"ja"``).
        error: The OAuth error the request failed with.
        body_key: The message shown instead of ``error_request_body`` (#3413).

    Returns:
        ``HTMLResponse`` with ``status_code=400``.
    """
    template, texts = _page_and_texts(request, "oauth_authorize_error.html", locale)
    if body_key is not None:
        messages = texts["messages"]
        texts = {**texts, "messages": {**messages, "error_request_body": messages[body_key]}}
    return templates.TemplateResponse(
        request,
        template,
        {
            **texts,
            "locale": locale,
            "oauth_error": str(error.error),
            "oauth_error_description": str(error.description or ""),
        },
        status_code=400,
        headers=_CONSENT_PAGE_HEADERS,
    )


def _authorization_error_redirect(
    redirect_uri: str,
    error: OAuth2Error,
    state: str | None,
    status_code: int = 303,
) -> RedirectResponse:
    """Report an authorization request error to the client (RFC 6749 §4.1.2.1).

    Used after the consent submission. Only for a ``redirect_uri`` already
    checked against the client's registration; an unregistered one gets the
    error page instead.

    Args:
        redirect_uri: The client's registered redirect URI.
        error: The OAuth error to report.
        state: The request's ``state``, echoed back when present.
        status_code: HTTP status of the redirect (303 from the consent POST).

    Returns:
        A redirect carrying ``error``, ``error_description`` and ``state``.
    """
    params = {"error": str(error.error)}
    if error.description:
        params["error_description"] = str(error.description)
    if state:
        params["state"] = state
    return RedirectResponse(_append_query_params(redirect_uri, params), status_code=status_code)


# Consent-page line for each granted scope that reaches memories; the other
# granted scopes (``openid``, ``offline_access``) add no line.
_CONSENT_PERMISSION_KEYS: dict[str, str] = {
    "memory:read": "read",
    "memory:write": "write",
    "memory:delete": "delete",
    "memory:admin": "manage",
}


def _consent_permission_keys(scope: str) -> list[str]:
    """Message keys of the permissions the consent page lists for ``scope``."""
    granted = set(scope.split())
    return [key for name, key in _CONSENT_PERMISSION_KEYS.items() if name in granted]


# The picker value that leaves the stored default as it is (#2129).
CONSENT_KEEP_DEFAULT = "keep"


async def _consent_default_context_choices(
    user_id: str | None, client_id: str
) -> tuple[list[dict[str, Any]], str]:
    """The consent page's default-context picker (#2129): groups and selection.

    ``([{"workspace": name, "contexts": [{"id", "name"}, ...]}, ...],
    selected_id)`` — the contexts the user can read across their workspaces
    (capped), grouped by workspace, and the grant's stored default when it
    is still among them (``""`` = "No default"). Runs on its own async
    session; any failure renders the page without the picker.
    """
    if not isinstance(user_id, str) or not user_id:
        return [], ""
    from db.base import get_db
    from services.credential_default_context import (
        grant_default_context_id,
        readable_context_options,
    )

    try:
        async with contextlib.aclosing(get_db()) as sessions:
            async for db in sessions:
                options = await readable_context_options(db, user_id=user_id)
                stored = await grant_default_context_id(db, user_id=user_id, client_id=client_id)
                break
            else:  # pragma: no cover - get_db always yields
                return [], ""
    except Exception as e:  # noqa: BLE001 - the picker is optional; consent is not
        logger.warning("oauth_consent_default_context_unavailable", error_type=type(e).__name__)
        return [], ""
    # Grouped by workspace id, labelled by name: two workspaces sharing a
    # display name stay two groups.
    groups: list[dict[str, Any]] = []
    for _, members in itertools.groupby(options, key=lambda option: option.workspace_id):
        group = list(members)
        groups.append(
            {
                "workspace": group[0].workspace_name,
                "contexts": [{"id": str(o.context_id), "name": o.name} for o in group],
            }
        )
    listed = {str(option.context_id) for option in options}
    if stored is None:
        return groups, ""
    if str(stored) in listed:
        return groups, str(stored)
    # A stored default the picker does not list (past the cap, or no longer
    # listable) is kept unless the user picks something else: the template
    # shows a "keep" entry, which the POST ignores.
    return groups, CONSENT_KEEP_DEFAULT


async def _consent_preselected_default_context(
    user_id: str | None,
    client_id: str,
    groups: list[dict[str, Any]],
    selected: str | None,
) -> dict[str, str] | None:
    """The context the consent page preselects (#3369): ``{"id", "context",
    "workspace"}`` (the names shown on the page), or None.

    Only the user's sole readable context, only when no default is stored
    (``selected`` is empty) and only on the first authorization of the client:
    on a later one, "no stored default" may be the user's own "No default",
    which leaves no record.
    """
    if selected or not isinstance(user_id, str) or not user_id:
        return None
    if len(groups) != 1 or len(groups[0]["contexts"]) != 1:
        return None
    if not await _run_sync(partial(_consent_is_first_authorization, client_id, user_id)):
        return None
    context = groups[0]["contexts"][0]
    return {
        "id": context["id"],
        "context": context["name"],
        "workspace": groups[0]["workspace"],
    }


async def _save_consent_default_context(
    user_id: str | None, client_id: str | None, raw: object
) -> None:
    """Store the default context chosen on the consent page (#2129).

    ``raw`` is the ``default_context`` form field. Empty clears an existing
    setting (and writes nothing when there is none); a UUID the user can read
    (viewer, no key scope) is stored; anything else — absent field, not a
    UUID, unreadable — is ignored at debug level. A non-string value (a
    multipart file part named ``default_context``) counts as an absent field.
    Never interrupts the authorization: a failure here is logged and the flow
    continues.
    """
    if (
        not isinstance(user_id, str)
        or not user_id
        or not client_id
        or not isinstance(raw, str)
        or raw.strip() == CONSENT_KEEP_DEFAULT
    ):
        return
    from db.base import get_db
    from services.credential_default_context import (
        readable_context,
        set_grant_default_context,
    )

    value = raw.strip()
    context_id: UUID | None = None
    if value:
        try:
            context_id = UUID(value)
        except ValueError:
            logger.debug("oauth_consent_default_context_ignored", reason="not_a_uuid")
            return
    try:
        async with contextlib.aclosing(get_db()) as sessions:
            async for db in sessions:
                if context_id is not None and (
                    await readable_context(db, user_id=user_id, context_id=context_id) is None
                ):
                    logger.debug("oauth_consent_default_context_ignored", reason="unreadable")
                    return
                await set_grant_default_context(
                    db, user_id=user_id, client_id=client_id, context_id=context_id
                )
                await db.commit()
                return
    except Exception as e:  # noqa: BLE001 - never block the authorization
        logger.warning("oauth_consent_default_context_failed", error_type=type(e).__name__)


# #2199: the consent page carries the session's CSRF token, so it is neither
# stored by a cache nor framed by another page (framing would let a page click
# Approve with a valid token).
# #3207: there is no ``form-action`` here on purpose. Browsers apply it to the
# redirect after a form POST (see #2909), so adding one must allow every
# registered callback, the ``cursor://`` native callback included, or the
# approve 303 is blocked without an error the user can see.
_CONSENT_PAGE_HEADERS = {
    "Cache-Control": "no-store",
    "Pragma": "no-cache",
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": "frame-ancestors 'none'",
}


def _consent_state(
    request: Request,
    user: _OAuthUser,
    client: OAuth2Client,
    pairs: Iterable[tuple[str, str]],
) -> ConsentState:
    """What a consent page of an additional host profile rests on (#3413).

    Args:
        request: The ``GET`` or consent ``POST /authorize`` request.
        user: The signed-in account and its browser session.
        client: The client as it is now.
        pairs: The parameters the form sends back, or the ones it sent.
    """
    return ConsentState(
        session_id=user.session_id or "",
        user_id=user.user_id,
        host_profile=request_profile_id(request),
        client_id=client.client_id,
        client_state=client_state_digest(client),
        parameters=request_parameters_digest(pairs),
    )


@router.get("/authorize", response_class=HTMLResponse)
async def oauth_authorize_get(
    request: Request,
    client_id: str = Query(...),
    redirect_uri: str = Query(...),
    response_type: str = Query("code"),
    scope: str | None = Query(None),
    state: str | None = Query(None),
    resource: str | None = Query(None),  # RFC 8707 (Issue #157)
    code_challenge: str | None = Query(None),  # PKCE (RFC 7636)
    code_challenge_method: str | None = Query(None),  # PKCE (RFC 7636)
):
    """OAuth2 authorization endpoint (consent screen).

    Before the consent screen is shown, the request must pass the rules the
    consent submission applies (#1686): a grantable ``scope``,
    ``code_challenge_method=S256`` (and a ``code_challenge`` from public
    clients), and a ``resource`` naming this server's MCP resource. A failing
    request gets an error page (400) showing the OAuth error; nothing is sent
    to the client before the user acts. The screen lists the permissions of
    the granted scope. A parameter read as one value and sent twice gets the
    same page, before the client is looked up (#2208).

    Every parameter travels to the consent POST in its query string, and the
    POST validates them again through the grant. Both forms carry the
    session's CSRF token (#2199); a session without an id goes back to the
    sign-in page like no session.
    """
    # On an additional host profile the token is also bound to the account, the
    # client's state, the parameters and the time the page was opened (#3413). A
    # comment, since the docstring is the operation's published description.
    #
    # Before the first read: what is revoked while the page is built is revoked
    # after it was opened.
    opened_at = consent_page_time()
    logger.info(
        "oauth_authorize_get",
        client_id=client_id,
        state_present=bool(state),
        resource=resource,
        pkce_present=bool(code_challenge),
        code_challenge_method=code_challenge_method,
    )

    user = get_current_user_from_session(request)

    # #2199: the consent form's CSRF token is derived from the session id, so
    # a session without one is treated like no session.
    if not user or not isinstance(user.session_id, str) or not user.session_id:
        # #3412: an additional host profile has a sign-in page of its own, and a page
        # for an account that may not use it.
        if request_profile_id(request) != DEFAULT_PROFILE_ID:
            held = _render_profile_access_error(request)
            return held if held is not None else RedirectResponse(_profile_login_url(request))

        # Redirect to login
        return_to = quote(str(request.url), safe="")
        frontend_url = frontend_base_url(strip_trailing_slash=True)
        return RedirectResponse(f"{frontend_url}/login?return_to={return_to}")

    csrf_token = consent_csrf_token(user.session_id)

    # #1831: sync session work runs off the event loop (see _run_sync). Returns
    # an error response, or the consent page's template values.
    def _sync() -> Response | dict[str, Any]:
        db_session = get_sync_session()
        try:
            # #2208: a parameter read as one value may be sent once (RFC 6749
            # §3.1). Checked first: with two client_id or redirect_uri values
            # there is no single one to look up. The typed Query values above
            # hold only the last one; the payload sees every value.
            repeated = _repeated_authorization_parameter(request)
            if repeated:
                logger.info(
                    "oauth_authorize_get_rejected",
                    client_id=client_id,
                    error="invalid_request",
                    reason="repeated_parameter",
                    param=repeated,
                )
                locale = _resolve_oauth_locale(request, db_session, user.email)
                return _render_authorization_request_error(
                    request, locale, _repeated_parameter_error(repeated)
                )

            client = load_client_sync(
                db_session, client_id, host_profile=request_profile_id(request)
            )
            if not client:
                raise HTTPException(status_code=404, detail="Client not found")

            # Issue #221: Detect locale for i18n
            locale = _resolve_oauth_locale(request, db_session, user.email)

            # Issue #218: Reject unregistered redirect_uri *before* rendering the
            # consent screen. Without this guard, an attacker can craft a link
            # with a legitimate client_id and a hostile redirect_uri; Kagura
            # would render the real consent UI (with the real client name) and
            # only fail at POST time. That turns the consent page itself into a
            # phishing rendering gadget. RFC 6749 §4.1.2.1 also forbids
            # redirecting on invalid redirect_uri — the AS must inform the
            # resource owner directly, which is what the error template does.
            if not client.check_redirect_uri(redirect_uri):
                logger.warning(
                    "oauth_authorize_get_rejected_redirect_uri: "
                    f"client_id={client_id!r}, "
                    f"redirect_uri={_redact_redirect_uri_for_log(redirect_uri)!r}"
                )
                return _render_invalid_redirect_uri_error(request, locale, redirect_uri)

            try:
                granted_scope = validate_authorization_parameters(
                    client,
                    StarletteOAuth2Payload(request),
                    host_profile=request_profile_id(request),
                )
            except OAuth2Error as error:
                logger.info(
                    "oauth_authorize_get_rejected",
                    client_id=client_id,
                    error=error.error,
                )
                return _render_authorization_request_error(request, locale, error)

            # Get i18n messages
            _, texts = _page_and_texts(request, "oauth_authorize.html", locale)

            # Build query string for POST action (maintain OAuth2 params in query)
            query_params = {
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "response_type": response_type,
            }
            if scope:
                query_params["scope"] = scope
            if state:
                query_params["state"] = state
            if resource:
                query_params["resource"] = resource  # RFC 8707 (Issue #157)
            if code_challenge:
                query_params["code_challenge"] = code_challenge  # PKCE (RFC 7636)
            if code_challenge_method:
                query_params["code_challenge_method"] = code_challenge_method  # PKCE (RFC 7636)

            query_string = urlencode(query_params)
            page_token = csrf_token
            if request_profile_id(request) != DEFAULT_PROFILE_ID:
                # #3413: over the parameters the form sends back, not those of the
                # request: a blank value and an unknown name are left out above.
                page_token = consent_state_token(
                    _consent_state(request, user, client, query_params.items()),
                    opened_at=opened_at,
                )

            return {
                "client_name": client.client_name,
                "user_email": user.email,
                "query_string": query_string,
                "csrf_token": page_token,
                "locale": locale,
                **texts,
                "permission_keys": _consent_permission_keys(granted_scope),
                # #1741: name where the user is sent next, and warn when the
                # sign-in lands on this computer (the client's name is then
                # self-asserted and unverifiable). #3207: decided by the
                # requested redirect_uri (loopback or a native app scheme);
                # a client whose every URI is loopback still warns.
                "redirect_host": redirect_uri_display_host(redirect_uri),
                "local_app_warning": is_loopback_redirect_uri(redirect_uri)
                or redirect_uri in _NATIVE_SCHEME_EXACT_URIS
                or (
                    bool(client.redirect_uris)
                    and all(is_loopback_redirect_uri(uri) for uri in client.redirect_uris)
                ),
            }
        finally:
            db_session.close()

    page = await _run_sync(_sync)
    if isinstance(page, Response):
        return page

    # #3412: an additional host profile offers no default context.
    if request_profile_id(request) == DEFAULT_PROFILE_ID:
        # #2129: the optional default-context picker, read only for a request that
        # passed validation (async session, fails open to no picker).
        (
            page["context_groups"],
            page["selected_default_context"],
        ) = await _consent_default_context_choices(user.user_id, client_id)
        # #3369: a sole context is preselected on the first authorization. The page
        # names it, and the POST stores only what the form sends.
        preselected = await _consent_preselected_default_context(
            user.user_id, client_id, page["context_groups"], page["selected_default_context"]
        )
        page["default_context_preselected"] = preselected
        if preselected is not None:
            page["selected_default_context"] = preselected["id"]
            # One pass: a name that contains a placeholder is shown as it is.
            preselected["note"] = page["messages"]["default_context_preselected"].format(
                context=preselected["context"], workspace=preselected["workspace"]
            )
            logger.info("oauth_consent_default_context_preselected", client_id=client_id)
    # Use Jinja2 template (Issue #52, #221 i18n).
    # Modern Starlette TemplateResponse takes ``request`` as the first
    # positional argument; the legacy form
    # ``TemplateResponse(name, context_with_request)`` causes
    # ``TypeError: unhashable type: 'dict'`` deep inside Jinja2's cache
    # because Starlette interprets the dict as the template name.
    template, _ = _page_and_texts(request, "oauth_authorize.html", page["locale"])
    response = templates.TemplateResponse(request, template, page)
    response.headers.update(_CONSENT_PAGE_HEADERS)
    return response


# #1831: the sync bodies of the OAuth routes run here, not on asyncio's default
# pool. That pool grows to min(32, cpus + 4) threads; the sync engine has 15
# connections (db/base.py). A body that waits on a row lock pins a thread AND a
# pooled connection, so an unbounded pool could park 15 requests on one lock and
# starve every other OAuth route (QueuePool timeout → 500). Ten workers keep
# head-room on the pool for the Authlib paths and the rest of the app.
#
# Every sync DB step of a route goes through _run_sync, including the two
# module-level helpers that are not Authlib calls: _consent_is_new (authorize
# POST) and _confirm_device_sync (device confirm, which waits on the owner's
# row lock — the very case the bound is for).
#
# The one thing left on the default pool is _run_oauth_sync, called through
# asyncio.to_thread by the authorize POST (create_authorization_response) and
# the token endpoint (create_token_response). Those are the Authlib paths: a
# token request has to keep being served while the ten workers above are busy
# or parked on a lock, so it does not queue behind them and draws on the
# head-room instead. tests/api/test_oauth_sync_off_loop.py allows no other
# asyncio.to_thread target in this module (#1885).
T = TypeVar("T")

_OAUTH_SYNC_EXECUTOR = ThreadPoolExecutor(max_workers=10, thread_name_prefix="oauth-sync")


async def _run_sync(fn: Callable[[], T]) -> T:
    """Run ``fn`` (a sync DB body) in the OAuth worker pool, with the request's
    contextvars (structlog correlation fields) copied like ``asyncio.to_thread``."""
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(_OAUTH_SYNC_EXECUTOR, contextvars.copy_context().run, fn)


def _run_oauth_sync(action: str, request, *, host_profile: str, **kwargs):
    """Run an OAuth2 server operation in a synchronous session.

    Shared helper for ``_handle_authorize_sync`` and ``_handle_token_sync``.
    Creates/closes the session internally so callers don't manage lifecycle.
    ``host_profile`` is the profile of the HTTP request, resolved by the route:
    ``request`` may be the wrapped request here (#3407).

    Any exception propagates to FastAPI's default handler which returns a
    plain-text 500 (``Internal Server Error``) — but without a logged
    traceback we can't see WHERE the failure originated. Log with
    ``logger.exception(...)`` here so the next intermittent failure leaves
    a stack trace in api-blue stdout for post-mortem (Issue #635).
    """
    db_session = get_sync_session()
    try:
        server = create_authorization_server(db_session, host_profile=host_profile)
        result = getattr(server, action)(request, **kwargs)
        db_session.commit()
        return result
    except Exception:
        db_session.rollback()
        logger.exception("oauth_sync_failed", action=action)
        raise
    finally:
        db_session.close()


def _consent_is_new(client_id: str | None, user_id: str | None, scope: str | None) -> bool:
    """Whether this consent grants ``client_id`` something new (Issue #1752).

    New means a first authorization, a scope the user has not granted this
    client before, or a client changed since the user's last grant
    (:func:`is_new_client_authorization`). Runs on its own sync session (call
    it via ``_run_sync``). A failed check answers True: an extra
    notice is better than a missed one.
    """
    if not client_id or not user_id:
        return False
    session = None
    try:
        session = get_sync_session()
        return is_new_client_authorization(
            session, client_id=client_id, user_id=user_id, scope=scope
        )
    except Exception as exc:
        logger.warning("oauth_first_authorization_check_failed", error_type=type(exc).__name__)
        return True
    finally:
        if session is not None:
            session.close()


def _consent_is_first_authorization(client_id: str | None, user_id: str | None) -> bool:
    """Whether ``user_id`` never authorized ``client_id`` before (#3369).

    :func:`is_first_authorization` on its own sync session (call it via
    ``_run_sync``). A failed check answers False: the consent page then
    preselects nothing.
    """
    if not client_id or not user_id:
        return False
    from services.security_notification_service import is_first_authorization

    session = None
    try:
        session = get_sync_session()
        return is_first_authorization(session, client_id=client_id, user_id=user_id)
    except Exception as exc:  # noqa: BLE001 - the preselection is optional; consent is not
        logger.warning(
            "oauth_consent_first_authorization_check_failed", error_type=type(exc).__name__
        )
        return False
    finally:
        if session is not None:
            session.close()


# #2155: the interstitial carries a live authorization code. It must not be
# cached, framed, indexed or leak through a Referer, and it runs no script.
_LOOPBACK_INTERSTITIAL_HEADERS = {
    "Cache-Control": "no-store",
    "Pragma": "no-cache",
    "Referrer-Policy": "no-referrer",
    "X-Robots-Tag": "noindex",
    "Content-Security-Policy": (
        "default-src 'none'; style-src 'unsafe-inline'; img-src data:; "
        "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    ),
}


def _render_loopback_interstitial(
    request: Request,
    client_id: str | None,
    user_email: str | None,
    location: str,
) -> HTMLResponse | None:
    """Render the page that shows a loopback client's callback URL (#2155).

    A native client (Claude Code, Cursor, …) listens on ``localhost``. When
    the browser runs in another network namespace (WSL2 NAT, SSH, a second
    device) the 303 to that listener ends in a connection error and the code
    is lost. This page shows the full callback URL with a link that performs
    the redirect, so the user can paste the URL into the client instead.

    Runs in the OAuth worker pool (one sync session). The code is in
    ``location`` and goes nowhere but the response body: nothing here logs it.

    Args:
        request: FastAPI request, used by Starlette's ``TemplateResponse``.
        client_id: The approved client's ``client_id``.
        user_email: Email of the approving user, for the locale lookup.
        location: The callback URL Authlib built (code and state included).

    Returns:
        The interstitial (200), or ``None`` when the client row cannot be
        read; the caller then falls back to the plain 303.
    """
    db_session = get_sync_session()
    try:
        client = load_client_sync(
            db_session, client_id or "", host_profile=request_profile_id(request)
        )
        if client is None:
            return None
        locale = _resolve_oauth_locale(request, db_session, user_email)
        client_name = client.client_name or client_id or ""
        # Rendered here so a template error also falls back to the 303
        # (the code is stored).
        template, texts = _page_and_texts(request, "oauth_authorize_loopback.html", locale)
        response = templates.TemplateResponse(
            request,
            template,
            {
                **texts,
                "locale": locale,
                "client_name": client_name,
                "location": location,
            },
            headers=_LOOPBACK_INTERSTITIAL_HEADERS,
        )
    except Exception as e:
        # Only the exception type: its message could quote the location.
        logger.warning(
            "oauth_authorize_loopback_interstitial_failed: "
            f"client_id={client_id!r}, error={type(e).__name__}"
        )
        return None
    finally:
        db_session.close()

    logger.debug(f"oauth_authorize_loopback_interstitial: client_id={client_id!r}")
    return response


_AUTHORIZATION_FAILED_DESCRIPTION = "Authorization failed"

# #2199: the consent form's own fields. The consent POST reads every OAuth
# parameter from its query string; any other form field is ignored.
_CONSENT_FORM_FIELDS = frozenset({"confirm", "default_context", "csrf_token"})

# The error page's description for a consent POST without the session's CSRF
# token (#2199). English, like Authlib's descriptions shown on that page.
_CONSENT_CSRF_DESCRIPTION = (
    "The consent form has expired or was not sent from this site. "
    "Start the authorization again from the app."
)


def _authorization_server_error_redirect(
    redirect_uri: str | None, description: str, state: str | None
) -> RedirectResponse:
    """303 to the client with ``error=server_error`` (no code was stored)."""
    params = {"error": "server_error", "error_description": description}
    if state:
        params["state"] = state
    return RedirectResponse(_append_query_params(redirect_uri, params), status_code=303)


@contextlib.asynccontextmanager
async def _post_issuance_step(step: str, client_id: str | None):
    """Run one step after the code is stored without letting it fail the answer.

    The code exists once Authlib returns (#2190): an error in a later step
    must still send the client its code, so it is logged by step name and
    exception type only — the message could quote the callback URL.
    """
    try:
        yield
    except Exception as e:  # noqa: BLE001 - the code is already issued
        logger.warning(
            "oauth_authorize_post_issuance_step_failed",
            step=step,
            client_id=client_id,
            error_type=type(e).__name__,
        )


def _grant_issued(location: str) -> bool:
    """Whether an authorization redirect carries a code (not an error)."""
    params = dict(parse_qsl(urlsplit(location).query))
    return "code" in params and "error" not in params


@router.post("/authorize")
async def oauth_authorize_post(
    request: Request,
    background_tasks: BackgroundTasks,
):
    """Process authorization consent.

    OAuth2 params (client_id, redirect_uri, scope, etc.) are read from the
    query string only (#2199): Authlib gets a request without the form. The
    form supplies ``confirm``, ``default_context`` and ``csrf_token``; any
    other form field is ignored.

    The consent page's CSRF token, derived from the browser session
    (``auth.consent_csrf``), is required for both answers. A missing or
    wrong token gets the error page (400): no redirect, nothing stored. The
    #218 redirect_uri pre-check runs first.

    Issue #1752: the user is emailed a security notice once the
    authorization code is stored, when the consent grants the client
    something new — a first authorization, a scope the user has not granted
    it before, or a client changed (name, redirect URIs, scope) since the
    user's last grant. An unchanged repeat consent adds little: the code can
    only reach the client's registered redirect URI.
    """

    # Preload form data manually. The body is bounded before the session is
    # read (#2200); the device route's body-bound error is shared.
    form_error = await _preload_oauth_form(request)
    if form_error is not None:
        return form_error

    user = get_current_user_from_session(request)
    if not user:
        # #3412: a browser gets a page there, as at GET.
        held = _render_profile_access_error(request)
        if held is not None:
            return held
        # #3162: a session the sign-in policy holds gets the typed refusal.
        refuse_gated_request(request)
        raise AuthenticationError("Not authenticated")

    # The form's own fields (#2199); the OAuth2 params come from the query.
    form_data = request.state.form_data
    confirm = form_data.get("confirm")
    ignored = sorted(set(form_data) - _CONSENT_FORM_FIELDS)
    if ignored:
        # Names only (a value may be a credential), at most 20 of them.
        logger.debug("oauth_consent_form_params_ignored", names=ignored[:20], count=len(ignored))

    client_id = request.query_params.get("client_id")
    redirect_uri = request.query_params.get("redirect_uri")
    state = request.query_params.get("state")

    # #2199: the consent page's session-bound CSRF token, required for both
    # answers (a forged deny would still send the browser to the client).
    # Checked after the #218 pre-check, inside it, so an unregistered
    # redirect_uri keeps its own page.
    presented_csrf = form_data.get("csrf_token")
    host_profile = request_profile_id(request)
    csrf_rejection: str | None = None
    # #3413: the token of an additional host profile stands for the whole page and is
    # checked with the client's row, in the pre-check: an answer to a page that is too
    # old, or whose account, client or parameters are no longer those it showed, gets
    # the same error page.
    if host_profile == DEFAULT_PROFILE_ID and not consent_csrf_valid(
        user.session_id, presented_csrf
    ):
        if not isinstance(user.session_id, str) or not user.session_id:
            csrf_rejection = "no_session_id"
        elif not presented_csrf:
            csrf_rejection = "missing"
        else:
            csrf_rejection = "mismatch"

    # Issue #218: Pre-validate redirect_uri before *any* downstream branch
    # can act on it. Without this, the deny path and the exception handlers
    # below would 303-redirect to an attacker-controlled URI even when the
    # GET pre-check has already refused to render the consent screen — a
    # CWE-601 Open Redirect that turns /authorize into a phishing pivot.
    # RFC 6749 §4.1.2.1 forbids redirecting on invalid redirect_uri; we
    # render the error page directly instead.
    # #1831: the pre-check reads the client row in a worker thread, like every
    # other sync DB step of this route.
    def _pre_check():
        pre_check_session = get_sync_session()
        try:
            # #2208: first, so a repeated redirect_uri or state can never
            # drive the deny redirect or reach the grant. Query only: OAuth
            # names in the form are ignored (#2199), not repeats.
            repeated = _repeated_authorization_parameter(request)
            if repeated:
                logger.warning(
                    "oauth_authorize_post_rejected",
                    client_id=client_id,
                    reason="repeated_parameter",
                    param=repeated,
                )
                locale = _resolve_oauth_locale(request, pre_check_session, user.email)
                return _render_authorization_request_error(
                    request, locale, _repeated_parameter_error(repeated)
                )
            accepted = _validate_authorize_redirect_uri(
                pre_check_session, client_id, redirect_uri, host_profile=request_profile_id(request)
            )
            client = None
            if accepted and client_id and host_profile != DEFAULT_PROFILE_ID:
                client = load_client_sync(pre_check_session, client_id, host_profile=host_profile)
                # Removed between the two reads.
                accepted = client is not None
            if not accepted:
                logger.warning(
                    "oauth_authorize_post_rejected_redirect_uri: "
                    f"client_id={client_id!r}, "
                    f"redirect_uri={_redact_redirect_uri_for_log(redirect_uri)!r}"
                )
                locale = _resolve_oauth_locale(request, pre_check_session, user.email)
                return _render_invalid_redirect_uri_error(request, locale, redirect_uri)
            rejection, body_key = csrf_rejection, None
            if client is not None:
                present = _consent_state(request, user, client, request.query_params.multi_items())
                opened_at = consent_state_opened_at(present, presented_csrf)
                if isinstance(opened_at, str):
                    rejection, body_key = opened_at, "error_consent_stale_body"
                else:
                    # ``save_authorization_code`` asks again, under the owner's lock.
                    user.consent_opened_at = datetime.fromtimestamp(opened_at, UTC).replace(
                        tzinfo=None
                    )
                    user.consent_client_state = present.client_state
            if rejection is not None:
                # Never the token itself.
                logger.warning(
                    "oauth_authorize_post_rejected_csrf",
                    client_id=client_id,
                    reason=rejection,
                )
                locale = _resolve_oauth_locale(request, pre_check_session, user.email)
                return _render_authorization_request_error(
                    request,
                    locale,
                    InvalidRequestError(description=_CONSENT_CSRF_DESCRIPTION),
                    body_key=body_key,
                )
            return None
        finally:
            pre_check_session.close()

    rejected = await _run_sync(_pre_check)
    if rejected is not None:
        return rejected

    if confirm != "yes":
        params = {"error": "access_denied"}
        if state:
            params["state"] = state
        return RedirectResponse(
            _append_query_params(redirect_uri, params),
            status_code=303,  # See Other: POST→GET redirect
        )

    # Decided before the grant writes its authorization code (Issue #1752). On an
    # additional host profile every approval is a connection of its own (#3412).
    on_default_profile = request_profile_id(request) == DEFAULT_PROFILE_ID
    new_authorization = not on_default_profile or await _run_sync(
        partial(_consent_is_new, client_id, user.user_id, request.query_params.get("scope"))
    )

    # Run Authlib operations in thread pool to avoid blocking event loop.
    # Only this call's failure becomes an error redirect (#2190): the code is
    # committed inside it (``save_authorization_code``), followed only by the
    # Location string being built, so every step after it fails open.
    # Authlib gets the query only (#2199): a form field cannot change the
    # client, redirect_uri, scope or PKCE values it validates and stores.
    try:
        oauth_request = StarletteOAuth2Request(request, include_form=False)
        response = await asyncio.to_thread(
            _run_oauth_sync,
            "create_authorization_response",
            oauth_request,
            host_profile=request_profile_id(request),
            grant_user=user,
        )
    except Exception as e:
        import traceback

        # Log full traceback for debugging
        tb = traceback.format_exc()
        logger.error(f"oauth_authorize_failed: {type(e).__name__}: {e}\n{tb}")

        # Issue #218 (PR review, round 2): by the time we get here, the
        # upfront pre-check has already guaranteed ``redirect_uri`` is
        # a non-empty, registered URI — every earlier failure mode was
        # routed through ``_render_invalid_redirect_uri_error`` and
        # returned before entering this try block. The legacy
        # ``if redirect_uri: ... else: inline-HTML / raise`` fallbacks
        # here are therefore dead code; dropping them removes an
        # unreachable inline HTML response path and keeps the error
        # flow uniform (always redirect to the registered URI with
        # OAuth error params, per RFC 6749 §4.1.2.1).

        # OAuth2Error → redirect with structured error params.
        if isinstance(e, OAuth2Error):
            return _authorization_error_redirect(redirect_uri, e, state)

        # Generic exception → redirect with server_error. The exception text
        # stays in the log above; the client gets a fixed description.
        return _authorization_server_error_redirect(
            redirect_uri, _AUTHORIZATION_FAILED_DESCRIPTION, state
        )

    location = getattr(response, "location", None)
    if not location:
        # Should not happen: Authlib answers every request with a Location.
        logger.error("oauth_authorize_failed: no redirect location in the OAuth response")
        return _authorization_server_error_redirect(
            redirect_uri, "500: No redirect location in OAuth response", state
        )

    # Use 303 See Other to convert POST to GET redirect
    # Claude.ai callback expects GET, not POST
    issued = _grant_issued(location)
    redirect = RedirectResponse(location, status_code=303)
    if issued and on_default_profile:
        # #2129: the default context picked on the consent page, stored
        # once the code is issued (a refused request changes nothing)
        # and before the client is sent back, so its first MCP call
        # already sees it.
        async with _post_issuance_step("default_context", client_id):
            await _save_consent_default_context(
                user.user_id, client_id, form_data.get("default_context")
            )
    if new_authorization and user.user_id and issued:
        async with _post_issuance_step("security_notification", client_id):
            schedule_security_notification(
                background_tasks,
                user_id=user.user_id,
                event=SecurityEvent.OAUTH_CLIENT_AUTHORIZED,
                request=request,
                client_id=client_id,
                host_profile=request_profile_id(request),
            )
    # #2155: a loopback client may sit behind NAT or SSH where the
    # browser cannot reach it, so the callback URL is shown on a page
    # instead of being lost in a failed redirect.
    if redirect_uri and is_loopback_redirect_uri(redirect_uri) and issued:
        interstitial = None
        async with _post_issuance_step("loopback_interstitial", client_id):
            interstitial = await _run_sync(
                partial(
                    _render_loopback_interstitial,
                    request,
                    client_id,
                    user.email,
                    location,
                )
            )
        if interstitial is not None:
            return interstitial
    return redirect


# Grant types the token endpoint knows. Anything else is client-supplied free
# text and is logged as "other" (#3208).
_LOGGED_GRANT_TYPES = frozenset(
    {
        "authorization_code",
        "refresh_token",
        "client_credentials",
        _DEVICE_CODE_GRANT_TYPE,
    }
)


# Form fields the token endpoint reads. Other field names are client free text
# (a token posted as a bare body parses as a field name), so they are only
# counted (#3208).
_LOGGED_TOKEN_PARAMS = frozenset(TOKEN_REQUEST_SINGLE_VALUED) | {"resource"}


def _loggable_grant_type(value: Any) -> str | None:
    """The request's ``grant_type`` as a log field: known values only.

    Args:
        value: The form's ``grant_type`` (client input).

    Returns:
        The grant type when the server knows it, ``"other"`` for any other
        value, ``None`` when it is missing.
    """
    if value is None:
        return None
    return value if value in _LOGGED_GRANT_TYPES else "other"


def _token_failure_fields(status_code: Any, body: Any, form_data: Any) -> dict[str, Any]:
    """Log fields that say why ``/token`` refused a request (#3208).

    Only the ``error`` code of the server's own response is taken: the
    ``error_description`` can echo client input, and the body of a success
    holds the tokens.

    Args:
        status_code: The response status.
        body: The response body built by Authlib.
        form_data: The request form (only ``grant_type`` is read).

    Returns:
        ``error`` and ``grant_type`` for a 4xx/5xx with a dict body, else
        nothing.
    """
    if not isinstance(status_code, int) or status_code < 400 or not isinstance(body, dict):
        return {}
    error = body.get("error")
    return {
        "error": error if isinstance(error, str) else None,
        "grant_type": _loggable_grant_type(form_data.get("grant_type")),
    }


# Canonical token endpoint is the no-trailing-slash form — it is what the
# well-known metadata advertises (token_endpoint=.../oauth/token). Expose THAT
# one in OpenAPI and keep the trailing-slash alias as a hidden compatibility
# route, so the documented 1.0 surface shows a single canonical URL (#993).
@router.post("/token")
@router.post("/token/", include_in_schema=False)
async def oauth_token(request: Request):
    """OAuth2 token endpoint.

    Accepts authorization_code or refresh_token grants.
    Issue #157: Support public clients (no client_secret) with PKCE.
    Returns Authlib response with proper status code and headers.
    """

    from fastapi.responses import JSONResponse, Response

    # Preload form data manually; the device route's body-bound error is
    # shared (#2200).
    form_error = await _preload_oauth_form(request)
    if form_error is not None:
        return form_error

    # The form carries credentials (code, code_verifier, refresh_token,
    # client_secret), so only the grant type and the known parameter names
    # are logged (#1686, #3208).
    form_data = request.state.form_data
    sent = set(form_data)
    logger.info(
        "token_request",
        path=request.url.path,
        client_ip=request.client.host if request.client else "unknown",
        grant_type=_loggable_grant_type(form_data.get("grant_type")),
        params=sorted(sent & _LOGGED_TOKEN_PARAMS),
        unknown_params=len(sent - _LOGGED_TOKEN_PARAMS),
    )

    # Every value of a repeated parameter is kept (``form_items``). A parameter
    # read as one value must not repeat (RFC 6749 §3.1); every ``resource``
    # value is checked by the grant (#1686).
    repeated = repeated_parameter(StarletteOAuth2Payload(request), TOKEN_REQUEST_SINGLE_VALUED)
    if repeated:
        logger.info("token_request_rejected", reason="repeated_parameter", param=repeated)
        return rfc6749_error_response(
            error="invalid_request",
            description=str(_repeated_parameter_error(repeated).description),
        )

    # Run Authlib operations in thread pool to avoid blocking event loop.
    # Traceback is captured inside _run_oauth_sync; this wrapper only shapes
    # the response so an unhandled exception in the Authlib stack returns an
    # RFC 6749 server_error JSON instead of Starlette's plain-text 500.
    try:
        authlib_resp = await asyncio.to_thread(
            _run_oauth_sync,
            "create_token_response",
            request,
            host_profile=request_profile_id(request),
        )
    except Exception:
        return rfc6749_error_response(
            error="server_error",
            description="internal authorization server error",
            status_code=500,
        )

    # Extract status, body, headers from Authlib response
    if isinstance(authlib_resp, tuple) and len(authlib_resp) == 3:
        status_code, body, headers = authlib_resp
        headers_dict = dict(headers) if headers else {}

        logger.info(
            "token_response",
            status=status_code,
            body_type=type(body).__name__,
            **_token_failure_fields(status_code, body, form_data),
        )

        if isinstance(body, dict):
            return JSONResponse(content=body, status_code=status_code, headers=headers_dict)

        # body is str/bytes
        content = body if isinstance(body, (str, bytes)) else str(body)
        return Response(
            content=content,
            status_code=status_code,
            headers=headers_dict,
            media_type=headers_dict.get("content-type", "application/json"),
        )

    # Response-like object
    status_code = getattr(authlib_resp, "status_code", 200)
    headers_dict = dict(getattr(authlib_resp, "headers", []))
    body = getattr(authlib_resp, "body", {})

    logger.info(
        "token_response_obj",
        status=status_code,
        has_body=bool(body),
        **_token_failure_fields(status_code, body, form_data),
    )

    if isinstance(body, dict):
        return JSONResponse(content=body, status_code=status_code, headers=headers_dict)

    if isinstance(body, (str, bytes)):
        content = body
    else:
        content = json.dumps(body) if body else "{}"

    return Response(
        content=content,
        status_code=status_code,
        headers=headers_dict,
        media_type=headers_dict.get("content-type", "application/json"),
    )


# ============================================================================
# Device Authorization Grant Endpoints (RFC 8628, Issue #536)
# ============================================================================


async def _device_flow_rate_limited(request: Request, endpoint: str, limit: int) -> bool:
    """Count one request against the caller's per-IP budget for ``endpoint``.

    Keys on ``request.client.host`` like the DCR and ``/device/audit-unauth``
    limits, with a ``_DEVICE_FLOW_RATE_WINDOW_SECONDS`` window (#1656). A Redis
    failure lets the request through with one warning: an outage must not
    block device sign-in.

    Args:
        request: The incoming request (source of the client address).
        endpoint: Counter namespace, e.g. ``"device_authorize"``.
        limit: Requests allowed per window.

    Returns:
        True when this request is over the limit and must be refused.
    """
    client_ip = request.client.host if request.client else "unknown"
    try:
        count = await increment_counter(
            f"{endpoint}:{client_ip}", ttl=_DEVICE_FLOW_RATE_WINDOW_SECONDS
        )
    except RedisError as e:
        logger.warning(
            "device_flow_rate_limit_unavailable",
            endpoint=endpoint,
            ip=client_ip,
            error=str(e),
        )
        return False

    if count <= limit:
        return False
    logger.warning(
        "device_flow_rate_limited",
        endpoint=endpoint,
        ip=client_ip,
        count=count,
    )
    return True


_FORM_MEDIA_TYPE = "application/x-www-form-urlencoded"
# A "%" that does not start a two-hex-digit escape, which ``parse_qsl`` keeps as text.
_MALFORMED_PERCENT_ESCAPE = re.compile(rb"%(?![0-9A-Fa-f]{2})")


class _DeviceAuthorizationRequestError(Exception):
    """A /device/authorize body the endpoint refuses (#1671).

    Attributes:
        description: The RFC 6749 §5.2 ``error_description``.
        status_code: HTTP status for the ``invalid_request`` response.
    """

    def __init__(self, description: str, status_code: int = status.HTTP_400_BAD_REQUEST) -> None:
        super().__init__(description)
        self.description = description
        self.status_code = status_code


async def _preload_oauth_form(request: Request) -> JSONResponse | None:
    """Load a bounded OAuth form, mapping parser failures without exposing body data."""
    try:
        await preload_form(request)
    except _DeviceAuthorizationRequestError as error:
        return _oauth_form_refused(request, error)
    except StarletteHTTPException as error:
        if error.status_code != 400:
            raise
        return _oauth_form_refused(request, _DeviceAuthorizationRequestError("Malformed form body"))
    except (MultiPartException, MultipartParseError):
        return _oauth_form_refused(request, _DeviceAuthorizationRequestError("Malformed form body"))
    return None


def _oauth_form_refused(request: Request, e: _DeviceAuthorizationRequestError) -> JSONResponse:
    """Answer a form body ``preload_form`` refused (#2200) as RFC 6749 ``invalid_request``."""
    logger.info(
        "oauth_form_body_refused",
        path=request.url.path,
        status_code=e.status_code,
        reason=e.description,
    )
    return rfc6749_error_response(
        error="invalid_request", description=e.description, status_code=e.status_code
    )


async def _read_bounded_body(request: Request, limit: int) -> bytes:
    """Read the request body, refusing it once it is larger than ``limit`` bytes.

    A declared ``Content-Length`` over the limit is refused before anything is
    read; a chunked body is refused as soon as the bytes read pass the limit.

    Raises:
        _DeviceAuthorizationRequestError: 413 when the body is too large, 400
            when the client disconnects before the body is complete.
    """

    def too_large() -> _DeviceAuthorizationRequestError:
        # A literal 413: Starlette before 0.48, which fastapi>=0.115.0 allows, has
        # no HTTP_413_CONTENT_TOO_LARGE, and later ones deprecate the old name.
        return _DeviceAuthorizationRequestError(f"Request body is larger than {limit} bytes", 413)

    declared = request.headers.get("content-length", "")
    if declared.isascii() and declared.isdigit() and int(declared) > limit:
        raise too_large()
    body = bytearray()
    try:
        async for chunk in request.stream():
            body.extend(chunk)
            if len(body) > limit:
                raise too_large()
    except ClientDisconnect as e:
        raise _DeviceAuthorizationRequestError("Request body could not be read") from e
    return bytes(body)


def _parse_device_authorization_form(body: bytes) -> dict[str, str]:
    """Parse the recognised parameters of a form-encoded device request.

    Per RFC 6749 §3.1, a parameter sent without a value is treated as omitted
    (``parse_qsl`` drops it), unrecognised parameters are ignored and a
    recognised one sent twice is refused. A body with a malformed
    percent-escape is refused rather than read with a literal ``%``.
    """
    if _MALFORMED_PERCENT_ESCAPE.search(body):
        raise _DeviceAuthorizationRequestError("Request body has a malformed percent-escape")
    try:
        pairs = parse_qsl(body.decode("utf-8"), errors="strict")
    except ValueError as e:  # UnicodeDecodeError is a ValueError
        raise _DeviceAuthorizationRequestError("Request body is not UTF-8 form data") from e
    fields: dict[str, str] = {}
    for name, value in pairs:
        if name not in DeviceAuthorizationRequest.model_fields:
            continue
        if name in fields:
            raise _DeviceAuthorizationRequestError(str(_repeated_parameter_error(name).description))
        fields[name] = value
    return fields


def _parse_device_authorization_json(body: bytes) -> dict[str, object]:
    """Parse a JSON device request body, which must be one object."""
    try:
        fields = json.loads(body)
    # JSONDecodeError and UnicodeDecodeError are ValueErrors; RecursionError is
    # raised for JSON nested deeper than the decoder allows.
    except (ValueError, RecursionError) as e:
        raise _DeviceAuthorizationRequestError("Request body is not valid JSON") from e
    if not isinstance(fields, dict):
        raise _DeviceAuthorizationRequestError("Request body must be a JSON object")
    return fields


async def _read_device_authorization_request(request: Request) -> DeviceAuthorizationRequest:
    """Read a device authorization request from a form or JSON body (#1671).

    RFC 8628 §3.1 sends ``client_id`` and ``scope`` as
    ``application/x-www-form-urlencoded``; the JSON body this endpoint read
    before keeps working, including ``application/*+json``, as FastAPI's body
    parsing read it. A request without a Content-Type is refused, as FastAPI's
    strict content-type check refused it. The media type is matched
    case-insensitively and its parameters, such as ``charset``, are ignored.
    Error descriptions never echo request values.

    Raises:
        _DeviceAuthorizationRequestError: the Content-Type is unsupported, the
            body is too large or malformed, or ``client_id`` is missing.
    """
    content_type = request.headers.get("content-type", "")
    media_type = content_type.partition(";")[0].strip().lower()
    is_form = media_type == _FORM_MEDIA_TYPE
    is_json = media_type == "application/json" or (
        media_type.startswith("application/") and media_type.endswith("+json")
    )
    if not (is_form or is_json):
        raise _DeviceAuthorizationRequestError(
            f"Unsupported Content-Type; send {_FORM_MEDIA_TYPE} or application/json"
        )

    body = await _read_bounded_body(request, _DEVICE_AUTHORIZE_MAX_BODY_BYTES)
    fields = (
        _parse_device_authorization_form(body)
        if is_form
        else _parse_device_authorization_json(body)
    )
    try:
        return DeviceAuthorizationRequest.model_validate(fields)
    except ValidationError as e:
        errors = e.errors(include_input=False)
        missing = [err for err in errors if err["type"] == "missing"]
        names = ", ".join(sorted({str(err["loc"][0]) for err in missing or errors}))
        prefix = "Missing required parameter" if missing else "Invalid parameter"
        raise _DeviceAuthorizationRequestError(f"{prefix}: {names}") from e


# /device/authorize reads its own body (form or JSON, #1671), so FastAPI derives
# no request body for it; the OpenAPI operation lists both encodings here.
_DEVICE_AUTHORIZATION_REQUEST_SCHEMA = DeviceAuthorizationRequest.model_json_schema()
_RFC6749_ERROR_CONTENT = {
    "application/json": {
        "schema": {
            "type": "object",
            "properties": {
                "error": {"type": "string"},
                "error_description": {"type": "string"},
            },
            "required": ["error", "error_description"],
        }
    }
}


@router.post(
    "/device/authorize",
    response_model=DeviceAuthorizationResponse,
    responses={
        400: {
            "description": (
                "RFC 6749 §5.2 error: `invalid_request` for a missing or unsupported "
                "Content-Type, a malformed body or a missing `client_id`; "
                "`invalid_client` for an unknown `client_id`; `invalid_scope` for an "
                "admin-managed client registered without a memory scope"
            ),
            "content": _RFC6749_ERROR_CONTENT,
        },
        413: {
            "description": (
                f"Request body larger than {_DEVICE_AUTHORIZE_MAX_BODY_BYTES} bytes "
                "(`invalid_request`)"
            ),
            "content": _RFC6749_ERROR_CONTENT,
        },
        429: {
            "description": "Too many device authorization requests from this address",
            "content": _RFC6749_ERROR_CONTENT,
        },
        500: {
            "description": "The device authorization could not be stored (`server_error`)",
            "content": _RFC6749_ERROR_CONTENT,
        },
    },
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                _FORM_MEDIA_TYPE: {"schema": _DEVICE_AUTHORIZATION_REQUEST_SCHEMA},
                "application/json": {"schema": _DEVICE_AUTHORIZATION_REQUEST_SCHEMA},
            },
        }
    },
)
async def device_authorize(request: Request) -> DeviceAuthorizationResponse | JSONResponse:
    """Device Authorization endpoint (RFC 8628 Section 3.1).

    Called by CLI clients to obtain a device_code + user_code pair.
    No authentication required — this is a public endpoint.

    Limited per client address to ``oauth_device_authorize_rate_limit_per_minute``
    requests per minute (#1656). Over the limit it returns 429 in the RFC 6749
    §5.2 error shape (RFC 8628 §3.2) with ``Retry-After``, before any row is
    written.

    The body is ``application/x-www-form-urlencoded`` (RFC 8628 §3.1) or
    ``application/json`` (#1671). It is read after the limit is counted, so a
    refused body still counts. A missing or unsupported Content-Type, a
    malformed body or a missing ``client_id`` returns 400 ``invalid_request``,
    an oversized body returns 413 ``invalid_request``, an unknown ``client_id``
    returns 400 ``invalid_client``, a deployment-defined client (#3262, whose
    grant types exclude the device grant) returns 400 ``unauthorized_client``,
    an admin-managed client registered without a memory scope returns 400
    ``invalid_scope`` and a failure to store the grant
    returns 500 ``server_error``, all in the RFC 6749 §5.2 error shape.

    The granted scope follows ``granted_scope`` (#1686), as at ``/authorize``.
    """
    settings = get_settings()
    if await _device_flow_rate_limited(
        request, "device_authorize", settings.oauth_device_authorize_rate_limit_per_minute
    ):
        response = rfc6749_error_response(
            error="invalid_request",
            description="Too many device authorization requests. Please try again later.",
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        )
        response.headers["Retry-After"] = str(_DEVICE_FLOW_RATE_WINDOW_SECONDS)
        return response

    try:
        body = await _read_device_authorization_request(request)
    except _DeviceAuthorizationRequestError as e:
        logger.info(
            "device_authorization_request_rejected",
            status_code=e.status_code,
            reason=e.description,
        )
        return rfc6749_error_response(
            error="invalid_request", description=e.description, status_code=e.status_code
        )

    # #1831: sync session work runs off the event loop (see _run_sync).
    def _sync():
        db_session = get_sync_session()

        try:
            client = load_client_sync(
                db_session, body.client_id, host_profile=request_profile_id(request)
            )
            if not client:
                # RFC 8628 §3.2 answers with RFC 6749 §5.2 errors, which name an
                # unknown client ``invalid_client``.
                return rfc6749_error_response(
                    error="invalid_client", description="Unknown client_id"
                )
            # #3262: a deployment-defined client's grant types are the code
            # and refresh grants only (a removed one has none), so it gets no
            # user code. Other clients are not checked here, as before.
            if deployment_check(client).governed and not client.check_grant_type(
                _DEVICE_CODE_GRANT_TYPE
            ):
                return rfc6749_error_response(
                    error="unauthorized_client",
                    description="This client may not use the device authorization grant.",
                )

            # The /authorize rule (#1686): requested ∩ registered ∩ defined, or the
            # registered scope when no memory scope is left.
            scope = granted_scope(body.scope, client_registered_scope(client))
            if not scope:
                return rfc6749_error_response(
                    error="invalid_scope",
                    description="This client is registered without a memory scope.",
                )

            device_code = secrets.token_urlsafe(32)
            user_code = generate_user_code()

            expires_at_val = utcnow() + timedelta(seconds=settings.oauth_device_code_expires_in)

            device = OAuth2DeviceCode(
                device_code=device_code,
                user_code=user_code,
                client_id=client.client_id,
                scope=scope,
                expires_at=expires_at_val,
            )
            # #3407: the profile the device code was started on; None is the
            # default profile.
            device.host_profile = stored_profile(request_profile_id(request))
            db_session.add(device)
            db_session.commit()

            verification_uri = f"{settings.frontend_url}/device"
            verification_uri_complete = f"{verification_uri}?user_code={user_code}"

            logger.info("device_authorization_created", client_id=body.client_id)

            return DeviceAuthorizationResponse(
                device_code=device_code,
                user_code=user_code,
                verification_uri=verification_uri,
                verification_uri_complete=verification_uri_complete,
                expires_in=settings.oauth_device_code_expires_in,
                interval=settings.oauth_device_polling_interval,
            )

        except Exception as e:
            db_session.rollback()
            logger.error("device_authorize_failed", error=str(e))
            # RFC 6749 §5.2 shape like every other error here and like /token.
            return rfc6749_error_response(
                error="server_error",
                description="Failed to create device authorization",
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )
        finally:
            db_session.close()

    return await _run_sync(_sync)


@router.post(
    "/device/verify",
    response_model=DeviceVerifyResponse,
    responses={429: {"description": "Too many user code lookups from this address"}},
)
async def device_verify(request: Request, body: DeviceVerifyRequest) -> DeviceVerifyResponse:
    """Look up a pending device authorization by user_code.

    Returns enough information for the browser consent screen to render
    (client_name, scope). No authentication required — possession of the
    user_code is the bearer token for this lookup.

    Limited per client address to ``oauth_device_verify_rate_limit_per_minute``
    requests per minute, found or not (RFC 8628 §5.1, #1656). Over the limit it
    returns 429 with ``Retry-After`` before the lookup runs.
    """
    if await _device_flow_rate_limited(
        request, "device_verify", get_settings().oauth_device_verify_rate_limit_per_minute
    ):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many attempts. Please try again later.",
            headers={"Retry-After": str(_DEVICE_FLOW_RATE_WINDOW_SECONDS)},
        )

    # #1831: sync session work runs off the event loop (see _run_sync).
    def _sync():
        db_session = get_sync_session()

        try:
            # #3407: a row of another host profile is not found.
            device = (
                db_session.query(OAuth2DeviceCode)
                .filter_by(user_code=body.user_code.upper())
                .filter(
                    OAuth2DeviceCode.host_profile.is_not_distinct_from(
                        stored_profile(request_profile_id(request))
                    )
                )
                .first()
            )

            if not device:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Invalid user code",
                )

            client = load_client_sync(
                db_session, device.client_id, host_profile=request_profile_id(request)
            )
            client_name = client.client_name if client else "Unknown"

            is_expired = device.is_expired()
            is_authorized = (
                not is_expired and device.authorized_at is not None and device.user_id is not None
            )

            return DeviceVerifyResponse(
                user_code=device.user_code,
                client_name=client_name,
                scope=device.scope,
                expires_at=to_utc_iso(device.expires_at) or "",
                is_authorized=is_authorized,
                is_expired=is_expired,
            )

        finally:
            db_session.close()

    return await _run_sync(_sync)


@router.post(
    "/device/audit-unauth",
    status_code=status.HTTP_204_NO_CONTENT,
    include_in_schema=False,
)
async def device_audit_unauth(request: Request, body: DeviceUnauthAuditRequest) -> Response:
    """Audit-log unauthenticated /device page hits for monitoring (Issue #779).

    Called fire-and-forget by the frontend auth guard BEFORE redirecting an
    unauthenticated user away from /device. Logs prefix-only user_code, IP,
    User-Agent, and UTC timestamp via structlog.

    Rate-limited per-IP (30/min) to prevent log spam. On overflow, the request
    silently drops the audit entry but still returns 204 — the client never
    learns the rate-limit state.

    No authentication required: the act of being on the unauth /device page
    is itself the signal we want to record.
    """
    client_ip = request.client.host if request.client else "unknown"

    rate_limit_key = f"device_unauth_audit:{client_ip}"
    try:
        count = await increment_counter(rate_limit_key, ttl=60)
    except Exception as e:  # noqa: BLE001 - fire-and-forget: must never 500
        # Redis outage degrades audit observability but must not break the
        # /device redirect flow that pings this endpoint.
        logger.warning(
            "device_unauth_audit_redis_failure",
            ip=client_ip,
            error=str(e),
        )
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    if count > _DEVICE_UNAUTH_AUDIT_RATE_LIMIT:
        logger.warning(
            "device_unauth_audit_rate_limited",
            ip=client_ip,
            count=count,
        )
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    user_agent = request.headers.get("user-agent", "unknown")
    logger.info(
        "device_unauth_hit",
        user_code_prefix=body.user_code_prefix,
        ip=client_ip,
        user_agent=user_agent,
        timestamp_utc=to_utc_iso(utcnow()),
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


def _get_user_from_session(request: Request) -> dict | None:
    """Extract user info from session (delegates to get_current_user_from_session).

    Carries the session id the user was authenticated with, so the approval
    re-checks the same session (#1770) rather than reading the cookie again.
    """
    user_stub = get_current_user_from_session(request)
    if user_stub is None:
        return None
    return {
        "user_id": user_stub.user_id,
        "email": user_stub.email,
        "session_id": user_stub.session_id,
    }


def _confirm_device_sync(
    *,
    user_id: str | None,
    session_id: str | None,
    user_code: str,
    approve: bool,
    host_profile: str,
) -> tuple[str, str | None, str]:
    """Approve or deny a device code; the sync body of ``device_confirm``.

    Runs in a worker thread: the owner lock below may wait on a password
    reset that is itself an ``await``-ing coroutine on the event loop, so
    blocking the loop here would hold the lock the reset needs to finish.

    ``host_profile`` is the profile of the request (#3407): a device code of
    another profile is an unknown user code.

    Returns ``(status, approving user id, client id)``; raises HTTPException.
    """
    db_session = get_sync_session()
    try:
        if approve:
            # #1770: before the device-code row (users → codes, the order every
            # grant path keeps), share-lock the owner so this approval
            # serializes with a password reset or an erasure, then make sure
            # the session is still there and the user still exists. A reset
            # holds the user row FOR UPDATE until it has dropped the account's
            # device codes AND its browser sessions; an erasure deletes the row.
            # Either way, once this lock is granted a gone session or a gone
            # user means a revocation ran: approve nothing. An approval that
            # locked first commits before the reset's DELETE, which then
            # removes the approved code.
            try:
                owner_exists = bool(user_id) and share_lock_owner(db_session, user_id or "")
            except OwnerLockTimeout:
                logger.warning(
                    "device_authorization_refused",
                    user_code_prefix=user_code[:4],
                    reason="owner_lock_timeout",
                )
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="The account is being updated; please try again.",
                    headers={"Retry-After": "5"},
                ) from None
            if not owner_exists or not browser_session_is_live(session_id, user_id or ""):
                logger.warning(
                    "device_authorization_refused",
                    user_code_prefix=user_code[:4],
                    reason="session_gone" if owner_exists else "user_gone",
                )
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Authentication required",
                )

        # #3407: a row of another host profile is not found.
        device = (
            db_session.query(OAuth2DeviceCode)
            .filter_by(user_code=user_code.upper())
            .filter(
                OAuth2DeviceCode.host_profile.is_not_distinct_from(stored_profile(host_profile))
            )
            .with_for_update()
            .first()
        )

        if not device:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Invalid user code",
            )

        if device.is_expired():
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="This code has expired",
            )

        if device.authorized_at is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="This code has already been authorized",
            )

        if device.denied_at is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="This code has already been denied",
            )

        if approve:
            # user_id is set here: an approval without one was refused above.
            device.user_id = user_id
            device.authorized_at = utcnow()
            # #3407: the id of this approval; the token of the code carries it.
            device.grant_id = uuid4()
            status_str = "approved"
        else:
            device.denied_at = utcnow()
            status_str = "denied"

        db_session.commit()
        return status_str, device.user_id, device.client_id

    except HTTPException:
        db_session.rollback()
        raise
    except Exception as e:
        db_session.rollback()
        logger.error("device_confirm_failed", error=str(e))
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to process device authorization",
        ) from e
    finally:
        db_session.close()


@router.post("/device/confirm", response_model=DeviceConfirmResponse)
async def device_confirm(
    request: Request,
    body: DeviceConfirmRequest,
    background_tasks: BackgroundTasks,
) -> DeviceConfirmResponse:
    """User consent endpoint for device authorization.

    Requires session authentication. Sets authorized_at or denied_at on the
    device code record so the polling CLI receives the decision. Every
    approval emails the user a security notice after the commit (Issue #1752):
    a device code can be phished (the attacker starts the flow and gets the
    victim to approve the code), so unlike authorization-code consent this is
    not limited to the first grant; coalescing bounds the volume. Scheduling
    the notice touches no DB, so nothing here runs sync DB work for it.

    The database work runs in a worker thread (#1770): the approval
    share-locks the owner's ``users`` row and may wait on a reset holding it.
    """

    user = _get_user_from_session(request)
    if not user:
        # #3162: a session the sign-in policy holds gets the typed refusal.
        refuse_gated_request(request)
        raise AuthenticationError("Authentication required")

    session_user_id = user.get("user_id") or user.get("sub")
    try:
        status_str, device_user_id, client_id = await _run_sync(
            partial(
                _confirm_device_sync,
                user_id=session_user_id,
                session_id=user.get("session_id"),
                user_code=body.user_code,
                approve=body.approve,
                host_profile=request_profile_id(request),
            )
        )
    except HTTPException as exc:
        # #3164: an unknown, expired or already decided code (404 / 409).
        if exc.status_code in (status.HTTP_404_NOT_FOUND, status.HTTP_409_CONFLICT):
            await sign_in_records.record_failure(
                request, method="device_flow", reason="invalid_user_code", user_id=session_user_id
            )
        raise

    # #3164: the approval signs the device in; a denial is a refused one.
    if status_str == "approved" and device_user_id:
        await sign_in_records.record_success(
            request, user_id=device_user_id, method="device_flow", client_id=client_id
        )
    elif status_str == "denied":
        await sign_in_records.record_failure(
            request, method="device_flow", reason="denied", user_id=session_user_id
        )

    if status_str == "approved" and device_user_id:
        schedule_security_notification(
            background_tasks,
            user_id=device_user_id,
            event=SecurityEvent.OAUTH_CLIENT_AUTHORIZED,
            request=request,
            client_id=client_id,
        )

    # A user_code is logged by its prefix, as /device/audit-unauth does (#779).
    logger.info(
        "device_authorization_" + status_str,
        user_code_prefix=body.user_code[:4],
        user_id=device_user_id,
    )

    return DeviceConfirmResponse(status=status_str, user_code=body.user_code)


_CLIENT_AUTH_CHALLENGE = 'Basic realm="Kagura Memory Cloud OAuth"'


def _invalid_client_response(description: str) -> JSONResponse:
    """401 ``invalid_client`` with a Basic challenge (RFC 6749 §5.2)."""
    response = rfc6749_error_response(
        error="invalid_client",
        description=description,
        status_code=status.HTTP_401_UNAUTHORIZED,
    )
    response.headers["WWW-Authenticate"] = _CLIENT_AUTH_CHALLENGE
    return response


def _grant_not_ended_response() -> JSONResponse:
    """503 ``temporarily_unavailable``: the token was not revoked, try again (RFC 7009 §2.2.1)."""
    response = rfc6749_error_response(
        error="temporarily_unavailable",
        description="The token could not be revoked; please try again.",
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
    )
    response.headers["Retry-After"] = "5"
    return response


def _authenticate_endpoint_client(
    request: Request,
    db_session: Session,
    form_client_id: str | None,
    form_client_secret: str | None,
    *,
    allow_public: bool,
) -> OAuth2Client | JSONResponse:
    """Authenticate the caller of the revocation or introspection endpoint.

    Credentials come from ``Authorization: Basic`` (``client_secret_basic``)
    or the form (``client_secret_post``); a public client
    (``token_endpoint_auth_method="none"``) is identified by ``client_id``
    alone and any secret it sends is ignored (#1741, RFC 7009 §2.1,
    RFC 7662 §2.1). A confidential client must present its secret by either
    method.

    Args:
        request: The incoming request (source of the Authorization header).
        db_session: Synchronous OAuth session.
        form_client_id: ``client_id`` form field, if any.
        form_client_secret: ``client_secret`` form field, if any.
        allow_public: Whether a public client may call the endpoint.

    Returns:
        The authenticated client, or the error response to return.
    """
    header = request.headers.get("Authorization")
    client_id = form_client_id
    secret = form_client_secret
    if header:
        try:
            basic = decode_basic_client_credentials(header)
        except ValueError:
            return _invalid_client_response("Malformed client credentials.")
        if basic is not None:
            if form_client_secret is not None or (
                form_client_id is not None and form_client_id != basic[0]
            ):
                return rfc6749_error_response(
                    error="invalid_request",
                    description="Use one client authentication method.",
                )
            client_id, secret = basic

    if not client_id:
        return _invalid_client_response("Client authentication is required.")

    client = load_client_sync(db_session, client_id, host_profile=request_profile_id(request))
    if client is None:
        return _invalid_client_response("Client authentication failed.")
    if client.is_public_client():
        if not allow_public:
            return _invalid_client_response(
                "This endpoint requires a confidential client's credentials."
            )
        return client
    if not secret or not client.check_client_secret(secret):
        return _invalid_client_response("Client authentication failed.")
    return client


# Revocation and introspection read their form through ``preload_form``, so
# the body is bounded before it is parsed (#2207). FastAPI's ``Form()`` would
# read it unbounded before any dependency runs; the documented request body
# is restated here instead.
_FORM_TOO_LARGE_DESCRIPTION = f"Form body over {_OAUTH_FORM_MAX_BODY_BYTES} bytes (invalid_request)"
_FORM_CLIENT_ID_SCHEMA = {
    "type": "string",
    "description": "Client identifier (client_secret_post; or use HTTP Basic)",
}
_FORM_CLIENT_SECRET_SCHEMA = {
    "type": "string",
    "description": "Client secret (client_secret_post; or use HTTP Basic)",
}


def _form_request_body(properties: dict[str, dict[str, str]]) -> dict[str, Any]:
    """OpenAPI ``requestBody`` for a urlencoded form whose ``token`` is required."""
    return {
        "requestBody": {
            "required": True,
            "content": {
                "application/x-www-form-urlencoded": {
                    "schema": {
                        "type": "object",
                        "properties": properties,
                        "required": ["token"],
                    }
                }
            },
        }
    }


@dataclass(frozen=True)
class _TokenEndpointForm:
    token: str
    client_id: str | None
    client_secret: str | None
    token_type_hint: str | None


async def _read_token_endpoint_form(request: Request) -> _TokenEndpointForm | JSONResponse:
    """Read the /revoke or /introspect form bounded (#2207).

    A body over the limit is ``413`` and a client disconnect ``400``, both
    ``invalid_request``; a missing or empty ``token`` is ``400
    invalid_request`` (``Form(...)`` answered both with a 422). Repeated
    single-valued fields are refused before authentication, counting empty
    occurrences too (#2238). One empty optional field counts as absent:
    ``client_secret=`` next to HTTP Basic is not a second authentication method.
    """
    form_error = await _preload_oauth_form(request)
    if form_error is not None:
        return form_error
    for name in ("token", "client_id", "client_secret", "token_type_hint"):
        if sum(field == name for field, _ in request.state.form_items) > 1:
            logger.info(
                "oauth_token_endpoint_rejected",
                path=request.url.path,
                reason="repeated_parameter",
                param=name,
            )
            return rfc6749_error_response(
                error="invalid_request",
                description=str(_repeated_parameter_error(name).description),
            )
    form_data: dict[str, str] = request.state.form_data
    token = form_data.get("token")
    if not token:
        return rfc6749_error_response(error="invalid_request", description="Missing 'token'.")
    return _TokenEndpointForm(
        token=token,
        client_id=form_data.get("client_id") or None,
        client_secret=form_data.get("client_secret") or None,
        token_type_hint=form_data.get("token_type_hint") or None,
    )


@router.post(
    "/introspect",
    response_model=TokenIntrospectionResponse,
    response_model_exclude_none=True,
    responses={
        400: {
            "description": (
                "Missing ``token``, two client authentication methods in one request, "
                "or a client disconnect mid-body (``invalid_request``)"
            ),
            "content": _RFC6749_ERROR_CONTENT,
        },
        401: {
            "description": (
                "Missing or invalid client credentials, or a public client (``invalid_client``)"
            )
        },
        413: {"description": _FORM_TOO_LARGE_DESCRIPTION, "content": _RFC6749_ERROR_CONTENT},
    },
    openapi_extra=_form_request_body(
        {
            "token": {"type": "string", "description": "Access token to introspect"},
            "client_id": _FORM_CLIENT_ID_SCHEMA,
            "client_secret": _FORM_CLIENT_SECRET_SCHEMA,
        }
    ),
)
async def introspect_token(request: Request) -> TokenIntrospectionResponse | JSONResponse:
    """Token Introspection endpoint (RFC 7662).

    Issue #157: MCP SDK compliance - Token Introspection.

    The caller must authenticate as a confidential OAuth client, with HTTP
    Basic (``client_secret_basic``) or ``client_id`` + ``client_secret`` in
    the form (``client_secret_post``) (RFC 7662 §2.1, #1741). Anyone else,
    including a public client, gets ``401 invalid_client``. A client learns
    about its own tokens only: a token issued to another client, like an
    unknown, expired or revoked one, is ``{"active": false}``.

    The form body (``token``, and ``client_id`` + ``client_secret`` for
    ``client_secret_post``) is read bounded before it is parsed and before
    the client is authenticated (#2207): over ``_OAUTH_FORM_MAX_BODY_BYTES``
    is ``413 invalid_request``; a missing or empty ``token`` is
    ``400 invalid_request``.

    Args:
        request: FastAPI request (form body, Authorization header, caller IP)

    Returns:
        Token metadata if active and issued to the caller, else
        ``{"active": false}``; a 401 error response when the caller is not
        an authenticated confidential client.

    Example:
        POST /api/v1/oauth/introspect
        Authorization: Basic <base64(client_id:client_secret)>
        Content-Type: application/x-www-form-urlencoded

        token=mcp_abc123...

    Spec: RFC 7662 - OAuth 2.0 Token Introspection
    """
    from sqlalchemy.exc import SQLAlchemyError

    form = await _read_token_endpoint_form(request)
    if isinstance(form, JSONResponse):
        return form
    token, client_id, client_secret = form.token, form.client_id, form.client_secret

    caller_ip = request.client.host if request.client else "unknown"

    # #1831: sync session work runs off the event loop (see _run_sync).
    def _sync():
        db_session = get_sync_session()
        try:
            caller = _authenticate_endpoint_client(
                request, db_session, client_id, client_secret, allow_public=False
            )
            if isinstance(caller, JSONResponse):
                logger.info("oauth_introspect_unauthenticated", caller_ip=caller_ip)
                return caller

            # #3407: a row of another host profile is not found.
            oauth_token = (
                db_session.query(OAuth2Token)
                .filter(
                    OAuth2Token.access_token.in_(token_lookup_values(token)),
                    OAuth2Token.host_profile.is_not_distinct_from(
                        stored_profile(request_profile_id(request))
                    ),
                )
                .first()
            )

            reason: str | None
            if oauth_token is None:
                reason = "not_found"
            elif oauth_token.client_id != caller.client_id:
                reason = "other_client"
            elif oauth_token.is_expired():
                reason = "expired"
            elif oauth_token.is_revoked():
                reason = "revoked"
            else:
                reason = None

            logger.info(
                "oauth_introspect",
                caller_ip=caller_ip,
                caller_client_id=caller.client_id,
                active=reason is None,
                reason=reason,
            )

            if oauth_token is None or reason is not None:
                return TokenIntrospectionResponse(active=False)

            return TokenIntrospectionResponse(
                active=True,
                client_id=oauth_token.client_id,
                scope=oauth_token.scope,
                exp=int(oauth_token.get_expires_at()),
                iat=int(oauth_token.issued_at.timestamp()),
                token_type="Bearer",  # noqa: S106 — not a credential
                aud=oauth_token.resource,  # RFC 8707 (None if not set)
            )

        except SQLAlchemyError as e:
            logger.error(
                "oauth_introspect_db_error", error_type=type(e).__name__, caller_ip=caller_ip
            )
            db_session.rollback()
            raise HTTPException(
                status_code=500, detail="Internal server error during token introspection"
            ) from e
        finally:
            db_session.close()

    return await _run_sync(_sync)


def _revoked_columns(*, by_access: bool, by_refresh: bool, keeps_refresh: bool) -> list[Any]:
    """The ``oauth_tokens`` revocation columns a ``/revoke`` stamps.

    A refresh token revokes the access token issued with it too. For a client
    that keeps its refresh token (Google connected apps, #2773) any token of
    the row ends the link, since its refresh would otherwise mint a new
    access token; for every other client an access token revokes only itself.

    Args:
        by_access: The presented token is the row's access token.
        by_refresh: The presented token is the row's refresh token.
        keeps_refresh: ``keeps_refresh_token`` holds for the caller.

    Returns:
        The columns to stamp (empty when the token matched neither).
    """
    if by_refresh or (keeps_refresh and by_access):
        return [OAuth2Token.access_token_revoked_at, OAuth2Token.refresh_token_revoked_at]
    if by_access:
        return [OAuth2Token.access_token_revoked_at]
    return []


@router.post(
    "/revoke",
    response_model=None,
    responses={
        400: {
            "description": (
                "Missing ``token``, two client authentication methods in one request, "
                "or a client disconnect mid-body (``invalid_request``)"
            ),
            "content": _RFC6749_ERROR_CONTENT,
        },
        401: {"description": "Missing client_id, unknown client, or bad secret"},
        413: {"description": _FORM_TOO_LARGE_DESCRIPTION, "content": _RFC6749_ERROR_CONTENT},
    },
    openapi_extra=_form_request_body(
        {
            "token": {"type": "string"},
            "token_type_hint": {"type": "string"},
            "client_id": {
                "type": "string",
                "description": "Client identifier (public clients, client_secret_post)",
            },
            "client_secret": _FORM_CLIENT_SECRET_SCHEMA,
        }
    ),
)
async def oauth_revoke(request: Request) -> dict[str, str] | JSONResponse:
    """Revoke an access or refresh token (RFC 7009).

    The caller identifies itself (#1741, RFC 7009 §2.1): a public client by
    ``client_id``, a confidential client with its secret by HTTP Basic or
    the form. A token issued to another client is left alone and answered
    like an unknown token, ``200`` (§2.2). Revoking a refresh token also
    revokes the access token issued with it. For a Google connected-apps
    client that keeps its refresh token (#2773), revoking the current access
    token revokes the refresh token too, so the link ends either way; an
    access token already replaced by a refresh matches no row and is
    answered ``200`` with nothing changed, like an unknown token.

    The form body is read bounded before it is parsed and before the client
    is authenticated (#2207): over ``_OAUTH_FORM_MAX_BODY_BYTES`` is
    ``413 invalid_request``; a missing or empty ``token`` is
    ``400 invalid_request``.
    """
    form = await _read_token_endpoint_form(request)
    if isinstance(form, JSONResponse):
        return form
    token, client_id, client_secret = form.token, form.client_id, form.client_secret
    # RFC 7009 §2.2 requires an invalid hint to be ignored. It is not an
    # unsupported_token_type error: both actual token types are searchable.
    token_type_hint = form.token_type_hint

    # #1831: sync session work runs off the event loop (see _run_sync).
    def _sync():
        db_session = get_sync_session()
        try:
            caller = _authenticate_endpoint_client(
                request, db_session, client_id, client_secret, allow_public=True
            )
            if isinstance(caller, JSONResponse):
                return caller

            # Read without a row lock, then revoke with one UPDATE by id
            # (#2773). A refresh of a Google connected-apps client rewrites
            # this row's access token in place and holds the row while it
            # does: a locked read by the presented token would wait for it,
            # then match nothing and leave the link alive. The UPDATE waits
            # for that refresh instead and stamps each column with
            # COALESCE(existing, now) on whatever the refresh committed, so
            # the revocation wins either way. No lock is taken beyond the
            # UPDATE's own row lock on oauth_tokens.
            # A row of another host profile is not found (#3407).
            candidates = token_lookup_values(token)
            oauth_token = (
                db_session.query(OAuth2Token)
                .filter(
                    OAuth2Token.access_token.in_(candidates)
                    | OAuth2Token.refresh_token.in_(candidates),
                    OAuth2Token.host_profile.is_not_distinct_from(
                        stored_profile(request_profile_id(request))
                    ),
                )
                .first()
            )

            if oauth_token is not None and oauth_token.client_id != caller.client_id:
                logger.info(
                    "oauth_token_revoke_ignored_other_client",
                    caller_client_id=caller.client_id,
                )
            elif oauth_token is not None:
                if (
                    request_profile_id(request) != DEFAULT_PROFILE_ID
                    and oauth_token.grant_id is not None
                    and token_matches(token, oauth_token.refresh_token)
                ):
                    # #3410: on an additional host profile a refresh token stands
                    # for its grant (RFC 7009 §2.1). The read above took no row lock,
                    # so the grant is ended in the same transaction.
                    try:
                        end_grant(
                            db_session,
                            oauth_token.user_id,
                            host_profile=request_profile_id(request),
                            grant_id=oauth_token.grant_id,
                        )
                    except GrantNotEnded:
                        return _grant_not_ended_response()
                else:
                    columns = _revoked_columns(
                        by_access=token_matches(token, oauth_token.access_token),
                        by_refresh=token_matches(token, oauth_token.refresh_token),
                        keeps_refresh=keeps_refresh_token(caller),
                    )
                    if columns:
                        now = utcnow()
                        db_session.query(OAuth2Token).filter(
                            OAuth2Token.id == oauth_token.id
                        ).update(
                            {
                                column: func.coalesce(column, literal(now, type_=column.type))
                                for column in columns
                            },
                            synchronize_session=False,
                        )
                    db_session.commit()
                logger.info(
                    "oauth_token_revoked",
                    caller_client_id=caller.client_id,
                    token_type_hint=token_type_hint,
                )

            return {"status": "ok"}
        finally:
            db_session.close()

    return await _run_sync(_sync)
