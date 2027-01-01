"""Rate Limiting Configuration.

Issue #251: Rate limiting for REST API endpoints.

Provides tier-based rate limits and per-endpoint overrides for burst protection.
"""

from dataclasses import dataclass

from config.plan_tiers import PlanName


@dataclass(frozen=True)
class RateLimitConfig:
    """Rate limit configuration for a plan tier.

    Attributes:
        requests_per_minute: Maximum requests per minute (burst protection)
    """

    requests_per_minute: int


# ============================================================================
# Tier-based Rate Limits
# ============================================================================

TIER_RATE_LIMITS = {
    PlanName.FREE: RateLimitConfig(requests_per_minute=100),
    PlanName.BASIC: RateLimitConfig(requests_per_minute=300),
    PlanName.PRO: RateLimitConfig(requests_per_minute=1000),
    PlanName.PROMAX: RateLimitConfig(requests_per_minute=5000),  # Issue #1548
}


# ============================================================================
# Per-Endpoint Overrides (Stricter Limits)
# ============================================================================

# Endpoints with stricter rate limits (regardless of plan tier). Each group has
# a counter of its own: its requests do not spend the plan's per-minute limit,
# and the account's other requests do not spend the group's.
# Note: Matching is prefix-based (path.startswith). Order matters when paths
# share a prefix — more specific paths must come first.
ENDPOINT_RATE_LIMITS = {
    # Issue #176: Sensitive credential endpoints
    "/api/v1/config/api-keys": 10,  # API key CRUD & regeneration
    "/api/v1/oauth/token": 10,  # Token exchange - brute force protection
    "/api/v1/oauth/authorize": 10,  # Authorization - brute force protection
    "/api/v1/oauth/introspect": 10,  # Token introspection
    "/api/v1/oauth/clients": 10,  # OAuth client registration
    "/api/v1/auth/": 10,  # Auth endpoints (login, callback, logout); see below
    "/api/v1/contexts": 50,  # Changes to contexts and their settings; see below
}

# Groups whose reads count against the plan's per-minute limit instead. The web
# UI reads the signed-in account on every page load, and several parts of a
# context per page (every few seconds while an analysis runs).
WRITE_ONLY_ENDPOINT_LIMITS = frozenset({"/api/v1/auth/", "/api/v1/contexts"})


# ============================================================================
# MCP endpoint of an additional host profile (``mcp_server.profile_limits``, #3428)
# ============================================================================

#: Refusals of one token from one address in a minute, after which it is not looked up.
PROFILE_MCP_REFUSED_TOKEN_LIMIT = 30
#: Refused requests of one address in a minute at which one warning is logged.
PROFILE_MCP_REFUSED_CLIENT_WARNING = 300


# ============================================================================
# Excluded Paths (No Rate Limiting)
# ============================================================================

RATE_LIMIT_EXCLUDED_PATHS = {
    "/health",
    "/",
    "/docs",
    "/openapi.json",
    "/redoc",
}

# Surfaces with limits of their own, not counted here: the MCP endpoints count
# tool calls against the plan (``QuotaService.check_mcp_rate_limit``) or per
# public endpoint; the public API counts per context and per bound key and
# never reads the caller's session. On an additional host profile the MCP
# endpoint also counts its requests itself (``mcp_server.profile_limits``).
RATE_LIMIT_EXCLUDED_PREFIXES = ("/static", "/mcp", "/api/v1/public/")


# ============================================================================
# Helper Functions
# ============================================================================


def get_endpoint_limit(path: str, plan: PlanName, method: str) -> tuple[str | None, int]:
    """The per-minute limit of a request and the counter it belongs to.

    Checks endpoint-specific overrides first, then falls back to tier-based limits.

    Args:
        path: Request path (e.g., "/api/v1/auth/logout")
        plan: Plan tier of the caller's workspace
        method: HTTP method

    Returns:
        The name of the endpoint group (None for the plan's own limit) and the
        requests per minute.

    Example:
        >>> get_endpoint_limit("/api/v1/auth/logout", PlanName.PRO, "POST")
        ("auth", 10)  # Auth override (stricter than Pro's 1000/min)

        >>> get_endpoint_limit("/api/v1/auth/me", PlanName.PRO, "GET")
        (None, 1000)

        >>> get_endpoint_limit("/api/v1/memory/remember", PlanName.FREE, "POST")
        (None, 100)  # Tier-based limit
    """
    # Check endpoint overrides first (stricter limits)
    for endpoint_prefix, limit in ENDPOINT_RATE_LIMITS.items():
        if path.startswith(endpoint_prefix):
            if endpoint_prefix in WRITE_ONLY_ENDPOINT_LIMITS and method in ("GET", "HEAD"):
                break
            group = endpoint_prefix.removeprefix("/api/v1/").strip("/").replace("/", "-")
            return group, limit

    # Fall back to tier-based limit
    return None, TIER_RATE_LIMITS[plan].requests_per_minute


def should_rate_limit_path(path: str) -> bool:
    """Check if path should be rate limited.

    Args:
        path: Request path

    Returns:
        True if rate limiting should be applied

    Example:
        >>> should_rate_limit_path("/health")
        False

        >>> should_rate_limit_path("/api/v1/memory/remember")
        True

        >>> should_rate_limit_path("/mcp/w/some-workspace")
        False
    """
    # Check if path is excluded
    if path in RATE_LIMIT_EXCLUDED_PATHS:
        return False

    return not path.startswith(RATE_LIMIT_EXCLUDED_PREFIXES)
