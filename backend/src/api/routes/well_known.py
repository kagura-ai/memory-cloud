"""Well-known endpoints for OAuth2 and MCP.

Implements RFC 8414 OAuth 2.0 Authorization Server Metadata
and OpenAI Apps SDK requirements.
"""

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.responses import JSONResponse, PlainTextResponse

from auth.host_profile import request_profile_id
from auth.mcp_resource import mcp_resource_identifier
from auth.mcp_scopes import ALL_ADVERTISED_SCOPES
from auth.oauth_profile import OAuthProfile, oauth_profile
from auth.profile_surfaces import require_oauth_surface
from config.host_profiles import DEFAULT_PROFILE_ID
from config.oauth_deployment_clients import DEPLOYMENT_AUTH_METHODS
from config.settings import get_settings
from models.sync_contract import SyncConfigurationV1
from services.sync_contract import sync_configuration
from utils.exceptions import SurfaceSwitchedOffError
from utils.public_base_url import frontend_base_url

router = APIRouter(tags=["well-known"])


@router.get("/kmc-sync-configuration", response_model=SyncConfigurationV1)
async def sync_configuration_document(response: Response) -> SyncConfigurationV1:
    """Publish non-authorizing compiled/configured support, independent of release version."""
    response.headers.update({"Cache-Control": "no-store", "Pragma": "no-cache"})
    return sync_configuration(get_settings())


def _additional_profile(request: Request) -> OAuthProfile | None:
    """The OAuth settings of the request's additional host profile; None on the default one."""
    host_profile = request_profile_id(request)
    if host_profile == DEFAULT_PROFILE_ID:
        return None
    profile = oauth_profile(host_profile)
    if profile is None:
        raise SurfaceSwitchedOffError()
    return profile


def _profile_document(document: dict[str, Any]) -> JSONResponse:
    """The answer depends on the host, so a shared cache must tell the hosts apart."""
    return JSONResponse(document, headers={"Vary": "Host"})


def _profile_protected_resource(profile: OAuthProfile) -> dict[str, Any]:
    """The protected resource metadata of an additional host profile (RFC 9728).

    ``scopes_supported``: what the operations of its MCP endpoint need (#3420).
    """
    from mcp_server.tools.restricted import RESTRICTED_TOOLS

    return {
        "resource": profile.mcp_resource,
        "authorization_servers": [profile.issuer],
        "scopes_supported": sorted({tool.scope for tool in RESTRICTED_TOOLS.values()}),
        "bearer_methods_supported": ["header"],
        "mcp_endpoint": profile.mcp_resource,
    }


def _profile_authorization_server(profile: OAuthProfile) -> dict[str, Any]:
    """The authorization server metadata of an additional host profile (RFC 8414).

    Names what the profile offers and nothing else: no registration and no device
    flow. Its clients are defined in the settings, and each has a secret.
    """
    issuer = profile.issuer
    auth_methods = list(DEPLOYMENT_AUTH_METHODS)
    return {
        "issuer": issuer,
        "authorization_endpoint": f"{profile.authorization_origin}/api/v1/oauth/authorize",
        "token_endpoint": f"{issuer}/api/v1/oauth/token",
        "revocation_endpoint": f"{issuer}/api/v1/oauth/revoke",
        "introspection_endpoint": f"{issuer}/api/v1/oauth/introspect",
        "scopes_supported": list(ALL_ADVERTISED_SCOPES),
        "response_types_supported": ["code"],
        "grant_types_supported": list(profile.grant_types),
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": auth_methods,
        "revocation_endpoint_auth_methods_supported": auth_methods,
        "introspection_endpoint_auth_methods_supported": auth_methods,
    }


# #3405, #3411: the default host profile and the issuer host of an additional one serve
# the four OAuth discovery routes; on another host of the profile each answers like a path
# that does not exist. An additional profile has documents of its own.
@router.get("/oauth-protected-resource/mcp", dependencies=[Depends(require_oauth_surface)])
async def oauth_protected_resource_mcp():
    """OAuth 2.0 Protected Resource Metadata for /mcp endpoint.

    Claude Desktop may request resource-specific metadata.
    Redirects to main oauth-protected-resource endpoint.
    """
    from fastapi.responses import RedirectResponse

    return RedirectResponse(url="/.well-known/oauth-protected-resource", status_code=301)


@router.get("/oauth-protected-resource", dependencies=[Depends(require_oauth_surface)])
async def oauth_protected_resource(request: Request):
    """OAuth 2.0 Protected Resource Metadata.

    Required by OpenAI Apps SDK for ChatGPT integration.

    Spec: RFC 8707 - Resource Indicators for OAuth 2.0
    https://datatracker.ietf.workspace/doc/html/rfc8707

    Returns:
        Protected resource metadata
    """
    profile = _additional_profile(request)
    if profile is not None:
        return _profile_document(_profile_protected_resource(profile))

    # Get configuration from environment
    base_url = frontend_base_url(strip_trailing_slash=True)
    # MCP server canonical URL: FRONTEND_URL + MCP_BASE_PATH. The authorization
    # server binds token audiences to this same value (#1686).
    mcp_base = mcp_resource_identifier()

    return {
        "resource": mcp_base,  # Must match MCP server URL exactly (RFC 9728)
        "authorization_servers": [base_url],
        "scopes_supported": list(ALL_ADVERTISED_SCOPES),
        "bearer_methods_supported": ["header"],
        # NOTE: resource_signing_alg_values_supported intentionally omitted (#993).
        # Access tokens are OPAQUE — validated by introspection, never signed —
        # so advertising RS256/HS256 would invite a strict client to attempt a
        # signature verification that can never succeed. OPTIONAL per RFC 9728.
        "resource_documentation": f"{base_url}/redoc",
        # NOTE: resource_policy_uri intentionally omitted (#993). There is no
        # published resource-policy document; the previous value pointed at the
        # Swagger UI (/docs), which is not a policy. OPTIONAL per RFC 9728.
        # mcp_endpoint: documented Kagura extension (non-RFC) naming the MCP
        # Streamable HTTP endpoint. #1740: it replaces ``mcp_sse_endpoint``,
        # which advertised ``/mcp/sse`` — answered 410 since the SSE transport
        # was removed (#248).
        "mcp_endpoint": mcp_base,
    }


@router.get("/openid-configuration", dependencies=[Depends(require_oauth_surface)])
async def openid_configuration(request: Request):
    """OpenID Connect Discovery 1.0 Metadata.

    Required by MCP clients (Claude Desktop, Claude Code) per MCP Authorization
    specification (June 2025 revision).

    Spec: OpenID Connect Discovery 1.0
    https://openid.net/specs/openid-connect-discovery-1_0.html

    MCP Authorization Spec:
    https://modelcontextprotocol.io/specification/draft/basic/authorization

    Returns:
        OpenID Connect Discovery metadata with PKCE support (required by MCP)

    Note:
        This endpoint is functionally equivalent to /oauth-authorization-server
        but uses OpenID Connect Discovery format, which many authorization servers
        (Azure AD, Auth0, etc.) prefer. MCP clients check this endpoint first,
        then fall back to /oauth-authorization-server if not found.

        CRITICAL: code_challenge_methods_supported MUST be present, or MCP clients
        will refuse to proceed (MCP spec requirement).
    """
    profile = _additional_profile(request)
    if profile is not None:
        return _profile_document(
            {
                **_profile_authorization_server(profile),
                "response_modes_supported": ["query"],
                "subject_types_supported": ["public"],
            }
        )

    # Get base URL from environment (required for reverse proxy setups)
    # Using request.base_url would give http:// behind Caddy reverse proxy
    base_url = frontend_base_url(strip_trailing_slash=True)

    return {
        "issuer": base_url,
        "authorization_endpoint": f"{base_url}/api/v1/oauth/authorize",
        "token_endpoint": f"{base_url}/api/v1/oauth/token",
        "revocation_endpoint": f"{base_url}/api/v1/oauth/revoke",
        "introspection_endpoint": f"{base_url}/api/v1/oauth/introspect",  # RFC 7662 (Issue #157)
        "registration_endpoint": f"{base_url}/api/v1/oauth/register",  # DCR endpoint (RFC 7591)
        # RFC 8628 §4: advertise the device authorization endpoint alongside the
        # device_code grant so a client can actually start the device flow (#993).
        "device_authorization_endpoint": f"{base_url}/api/v1/oauth/device/authorize",
        # PKCE required by MCP (CRITICAL - clients will refuse if absent)
        "code_challenge_methods_supported": ["S256"],
        "scopes_supported": list(ALL_ADVERTISED_SCOPES),
        # Response types
        "response_types_supported": ["code"],
        # Grant types
        "grant_types_supported": [
            "authorization_code",
            "refresh_token",
            # Live and wired (oauth2_server.register_grant(DeviceAuthorizationGrant));
            # seeded for kagura-cli. Advertised so a frozen-at-1.0 metadata doc does
            # not under-report a working grant (#993, RFC 8628).
            "urn:ietf:params:oauth:grant-type:device_code",
        ],
        # Token endpoint auth methods (Issue #157: Public Client support)
        "token_endpoint_auth_methods_supported": [
            "none",  # Public clients (ChatGPT/Claude) with PKCE
            "client_secret_post",
            "client_secret_basic",
        ],
        # RFC 7009 §2.1: public clients identify themselves by client_id (#1741)
        "revocation_endpoint_auth_methods_supported": [
            "none",
            "client_secret_post",
            "client_secret_basic",
        ],
        # RFC 7662 §2.1: introspection needs a confidential client (#1741)
        "introspection_endpoint_auth_methods_supported": [
            "client_secret_post",
            "client_secret_basic",
        ],
        # Additional OpenID Connect fields (optional but recommended)
        "response_modes_supported": ["query"],
        "subject_types_supported": ["public"],
    }


@router.get("/oauth-authorization-server", dependencies=[Depends(require_oauth_surface)])
async def oauth_authorization_server(request: Request):
    """OAuth 2.0 Authorization Server Metadata.

    Provides discovery information about the authorization server.

    Spec: RFC 8414 - OAuth 2.0 Authorization Server Metadata
    https://datatracker.ietf.workspace/doc/html/rfc8414

    This server implements its own OAuth2 Authorization Server (Issue #33).
    For MCP clients like Claude Desktop, use API Key authentication instead.

    Returns:
        Authorization server metadata
    """
    profile = _additional_profile(request)
    if profile is not None:
        return _profile_document(_profile_authorization_server(profile))

    # Get base URL from environment (required for reverse proxy setups)
    # Using request.base_url would give http:// behind Caddy reverse proxy
    base_url = frontend_base_url(strip_trailing_slash=True)

    return {
        "issuer": base_url,
        "authorization_endpoint": f"{base_url}/api/v1/oauth/authorize",
        "token_endpoint": f"{base_url}/api/v1/oauth/token",
        "revocation_endpoint": f"{base_url}/api/v1/oauth/revoke",
        "introspection_endpoint": f"{base_url}/api/v1/oauth/introspect",  # RFC 7662 (Issue #157)
        "registration_endpoint": f"{base_url}/api/v1/oauth/register",  # DCR endpoint (RFC 7591)
        # RFC 8628 §4: advertise the device authorization endpoint alongside the
        # device_code grant so a client can actually start the device flow (#993).
        "device_authorization_endpoint": f"{base_url}/api/v1/oauth/device/authorize",
        "scopes_supported": list(ALL_ADVERTISED_SCOPES),
        "response_types_supported": ["code"],
        "grant_types_supported": [
            "authorization_code",
            "refresh_token",
            # Live and wired (oauth2_server.register_grant(DeviceAuthorizationGrant));
            # seeded for kagura-cli. Advertised so a frozen-at-1.0 metadata doc does
            # not under-report a working grant (#993, RFC 8628).
            "urn:ietf:params:oauth:grant-type:device_code",
        ],
        "code_challenge_methods_supported": ["S256"],  # PKCE required
        "token_endpoint_auth_methods_supported": [
            "none",  # Public clients (ChatGPT/Claude) with PKCE (Issue #157)
            "client_secret_post",
            "client_secret_basic",
        ],
        # RFC 7009 §2.1: public clients identify themselves by client_id (#1741)
        "revocation_endpoint_auth_methods_supported": [
            "none",
            "client_secret_post",
            "client_secret_basic",
        ],
        # RFC 7662 §2.1: introspection needs a confidential client (#1741)
        "introspection_endpoint_auth_methods_supported": [
            "client_secret_post",
            "client_secret_basic",
        ],
    }


@router.get(
    "/google-connected-apps",
    responses={404: {"description": "GOOGLE_CONNECTED_APPS_VERIFICATION_TOKENS is not set"}},
)
async def google_connected_apps_verification() -> dict[str, list[str]]:
    """Domain verification file for Google connected apps (#2773).

    Google's Connected Console checks that this path answers ``200`` with
    the JSON it issued, with no redirect: ``{"verification_tokens": [...]}``.
    The tokens come from ``GOOGLE_CONNECTED_APPS_VERIFICATION_TOKENS``; they
    are not secret, but they are not logged either. Unset answers ``404``.

    Returns:
        The verification tokens, in the order configured.

    Raises:
        HTTPException: 404 when no token is configured.
    """
    tokens = get_settings().google_connected_apps_verification_token_list
    if not tokens:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not Found")
    return {"verification_tokens": list(tokens)}


@router.get(
    "/muse-challenge/{token}",
    response_class=PlainTextResponse,
    responses={404: {"description": "The token is not in MUSE_CHALLENGE_TOKENS"}},
)
async def muse_challenge(token: str) -> PlainTextResponse:
    """Domain verification file for a Muse connector (#3335).

    Muse's developer platform checks that this path answers ``200`` with the
    plain text ``muse-challenge=<token>``, with no sign-in and no redirect.
    The tokens come from ``MUSE_CHALLENGE_TOKENS``; they are not secret. A
    token that is not configured answers ``404``, as every token does when
    the setting is empty.

    Args:
        token: The challenge token named by the path.

    Returns:
        ``muse-challenge=<token>`` as ``text/plain``, with no trailing newline;
        ``404`` with the plain text ``Not Found`` when the token is not configured.
    """
    if token not in get_settings().muse_challenge_token_list:
        return PlainTextResponse("Not Found", status_code=status.HTTP_404_NOT_FOUND)
    return PlainTextResponse(f"muse-challenge={token}")
