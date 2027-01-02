"""Application settings using Pydantic Settings.

Environment variables are loaded from .env file.
Use ENV_FILE environment variable to specify which file to load.
Database URLs are managed directly via os.getenv() in config/database.py.
"""

import ipaddress
import logging
import os
import re
from datetime import datetime
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import urlparse

from pydantic import AliasChoices, Field, ValidationInfo, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from config.constants import BYOK_KEY_KINDS, RerankPromptFormat
from config.google_connected_apps import (
    parse_redirect_uris as parse_google_connected_apps_redirect_uris,
)
from config.google_connected_apps import (
    parse_verification_tokens as parse_google_connected_apps_verification_tokens,
)
from config.host_profile_google import (
    ProfileGoogleClient,
    google_client_error,
    parse_profile_google_clients,
)
from config.host_profiles import (
    DEFAULT_PROFILE_ID,
    HostProfile,
    entry_error,
    parse_host_profiles,
)
from config.muse_challenge import parse_challenge_tokens as parse_muse_challenge_tokens
from config.oauth_deployment_clients import (
    DeploymentClient,
    client_entry_error,
    parse_deployment_clients,
)
from config.oauth_surface_clients import parse_surface_audience_clients
from config.retention import (
    AUDIT_LOG_MIN_RETENTION_DAYS,
    AUDIT_TRAIL_MAX_RETENTION_DAYS,
    DEFAULT_OPERATION_HISTORY_RETENTION_DAYS,
    OPERATION_HISTORY_MIN_RETENTION_DAYS,
)
from utils.media_types import MEDIA_TYPE_RE, normalize_media_type
from utils.public_hostname import (
    CNAME_PROOF_ZONE_MAX_LENGTH,
    is_reserved_special_use,
    normalize_hostname,
)
from utils.recall_projection import RECALL_DEFAULT_FULL, RECALL_MAX_FULL

if TYPE_CHECKING:
    from config.llm_pricing_overrides import PricingOverride

logger = logging.getLogger(__name__)

# Issue #1665: the shape of a terms-of-service version string. It rides the
# OAuth login URL (``accepted_terms=``) and the API unescaped, so it is kept to
# a plain token. Shared with the login endpoints, which validate the value a
# browser sends against the same pattern before binding it to the OAuth state.
TERMS_VERSION_RE = re.compile(r"[A-Za-z0-9._-]{1,64}")

# Issue #1470: the total memory quota one inviter's referral chain may mint.
#
# Derived from the FREE -> BASIC memory gap: ``PLAN_BASIC.memory_limit -
# PLAN_FREE.memory_limit``. If a fully-used referral chain could close that
# gap, the referral program would BE the paid tier, for free.
#
# The two tier defaults are duplicated here rather than imported from
# ``config.plan_tiers`` because that module's registry is filled from
# ``get_settings()`` (``_apply_settings_overrides``), so the settings would
# depend on the module they configure.
# The coupling is instead pinned by
# ``tests/api/test_referrals.py::test_payout_budget_matches_the_free_to_basic_gap``,
# which fails if the tier values move and these constants do not.
#
# Issue #1552: the constant is the DEFAULT-tier budget. Hosted deployments
# retune the tiers via ``PLAN_FREE_MEMORY_LIMIT`` / ``PLAN_BASIC_MEMORY_LIMIT``
# and the gap moves with them (narrower when BASIC comes down further than
# FREE), so the validator enforces ``Settings.referral_payout_budget_memories``
# (the effective gap) instead.
_DEFAULT_FREE_MEMORY_LIMIT = 1000
_DEFAULT_BASIC_MEMORY_LIMIT = 10000
# #2918: the tier defaults of ``owned_workspace_grant`` (``config/plan_tiers.py``),
# lowest tier first, for the start-up check of the ``PLAN_*_OWNED_WORKSPACE_GRANT``
# overrides. Pinned against the tiers by
# ``tests/config/test_workspace_slot_settings.py``.
_DEFAULT_OWNED_WORKSPACE_GRANTS: dict[str, int] = {"free": 0, "basic": 0, "pro": 2, "promax": 19}
REFERRAL_TOTAL_PAYOUT_BUDGET_MEMORIES = _DEFAULT_BASIC_MEMORY_LIMIT - _DEFAULT_FREE_MEMORY_LIMIT

# #3112: every numeric ``PLAN_<KEY>_*`` override must be 0 or more. 0 keeps its
# zero-floor meaning (the tier does not have it, never "unlimited"); a negative
# value refuses startup, naming the variable. Pinned against the model fields
# by ``tests/config/test_plan_override_validation.py``.
_PLAN_OVERRIDE_TIERS = ("free", "basic", "pro", "promax")
_PLAN_OVERRIDE_LIMITS = (
    "max_contexts",
    "memory_limit",
    "mcp_calls_per_day",
    "storage_limit_bytes",
    "sleep_enabled_contexts_limit",
    "embedding_daily_cap_usd",
    "embedding_monthly_cap_usd",
    "memories_per_day",
    "turn_memory_limit",
    "turns_per_day",
    "owned_workspace_grant",
)
PLAN_LIMIT_OVERRIDE_FIELDS: tuple[str, ...] = tuple(
    f"plan_{tier}_{limit}" for tier in _PLAN_OVERRIDE_TIERS for limit in _PLAN_OVERRIDE_LIMITS
)

# Issue #1569: the platform credential each API-key provider of the managed
# LLM lane bills. Mirrors the env map ``LLMService._get_user_api_key`` reads
# from, so the boot check and the runtime resolution look at the same variable.
MANAGED_LLM_PLATFORM_KEY_ENV: dict[str, str] = {
    "openai": "OPENAI_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
    "gemini": "GOOGLE_API_KEY",
}

# Issue #2768: the shortest interval the opt-in operations probe accepts.
OPERATIONS_PROBE_MIN_INTERVAL_SECONDS = 300


# Issue #2225: the server secrets whose shipped values are public. Under
# ENVIRONMENT=production ``Settings`` refuses any of them while it is still a
# placeholder: the defaults below, the ``change-me-...`` strings in
# ``.env.example`` / ``terraform/single-server/.env.prod.example`` and the
# ``cli/setup_env.py`` placeholders. Values are never echoed, only env names.
_PRODUCTION_SECRET_FIELDS: dict[str, str] = {
    "api_key_secret": "API_KEY_SECRET",
    "audit_hmac_key": "AUDIT_HMAC_KEY",
    "audit_pseudo_salt": "AUDIT_PSEUDO_SALT",
}
# Compared case-insensitively. The prefixes cover the ``dev-…`` defaults and
# every ``change-me-…`` placeholder; the exact set holds the rest.
_DEV_SECRET_PLACEHOLDERS: frozenset[str] = frozenset({"", "kagura-erasure-v1"})
_DEV_SECRET_PREFIXES: tuple[str, ...] = ("change-me", "dev-secret", "dev-audit")
# The three keys only. No length rule on AUDIT_PSEUDO_SALT: forcing a rotation
# of a short private salt would break correlation between rows pseudonymized
# before and after it (#2225 gate1).
_PRODUCTION_SECRET_MIN_LEN = 32
_PRODUCTION_SECRET_LENGTH_EXEMPT: frozenset[str] = frozenset({"audit_pseudo_salt"})
# #3166: the trails AUDIT_STDOUT_MIRROR may name (``services.audit_envelope.TRAILS``;
# a test pins them equal, this module does not import the services).
AUDIT_STDOUT_MIRROR_TRAILS: tuple[str, ...] = ("audit_logs", "operation_history", "access_events")


# #3421: the values of ENVIRONMENT an enabled host profile is accepted under. An
# allow-list: any other word, a typo included, refuses.
_HOST_PROFILE_ENVIRONMENTS: frozenset[str] = frozenset({"development", "staging"})


def is_placeholder_secret(value: str) -> bool:
    """Whether ``value`` is a shipped, public placeholder secret (#2225).

    Case-insensitive, ignoring surrounding blanks; empty counts.
    """
    folded = value.strip().lower()
    return folded in _DEV_SECRET_PLACEHOLDERS or folded.startswith(_DEV_SECRET_PREFIXES)


def split_previous_secrets(raw: str, current: str) -> tuple[str, ...]:
    """The keys of ``API_KEY_SECRET_PREVIOUS`` (#2394), in their order.

    Comma-separated; entries are stripped, blank entries and repeats dropped,
    and so is an entry equal to ``current`` (the current key is in the ring
    already). A key that contains a comma or surrounding blanks therefore
    cannot be listed as is: list its derived Fernet key
    (``utils.encryption.derive_fernet_key``), which opens the same values.
    """
    keys: list[str] = []
    for part in raw.split(","):
        key = part.strip()
        if key and key != current and key not in keys:
            keys.append(key)
    return tuple(keys)


# Issue #3243: one TURNSTILE_HOSTNAMES entry. A bare hostname of dot-separated
# labels; no scheme, port, path, wildcard or whitespace.
_TURNSTILE_HOSTNAME_RE = re.compile(
    r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*"
)


def _validate_handoff_base_url(value: str) -> str:
    """Validate/normalize the optional billing handoff base URL (#1118).

    Empty (default) → ``""`` (the convenience is inert). When set, the value must
    be an ``https`` origin (``http`` allowed only for localhost) with NO path
    component: the redirect is materialized as ``{base}/enter?t={token}``, so a
    non-https scheme would leak the short-lived token over plaintext (server /
    proxy logs, Referer) and a path component would break the frozen ``/enter``
    cross-repo contract. Raises ``ValueError`` (loud boot-time failure) on a
    malformed base rather than silently emitting a broken redirect URL.
    """
    v = (value or "").strip()
    if not v:
        return ""
    parsed = urlparse(v)
    host_is_local = parsed.hostname in {"localhost", "127.0.0.1"}
    if not (parsed.scheme == "https" or (parsed.scheme == "http" and host_is_local)):
        raise ValueError(
            "payment_public_base_url must use https:// (http:// allowed only for localhost)"
        )
    if parsed.path not in ("", "/"):
        raise ValueError("payment_public_base_url must be an origin with no path component")
    return v


def _parse_cidrs(value: str) -> tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]:
    """Parse a comma-separated CIDR list; blank entries are skipped.

    Raises:
        ValueError: An entry is not a network, or has host bits set (a likely
            typo such as ``203.0.113.5/24``).
    """
    return tuple(
        ipaddress.ip_network(part.strip(), strict=True) for part in value.split(",") if part.strip()
    )


class Settings(BaseSettings):
    """Application settings."""

    model_config = SettingsConfigDict(
        env_file=os.getenv("ENV_FILE", ".env.dev"),  # Default: .env.dev
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
        env_prefix="",  # No prefix
        # Issue #2225: a ValidationError from a model validator would otherwise
        # print a truncated repr of every merged setting (secrets included) as
        # ``input_value``; the messages already name the offending variable.
        hide_input_in_errors=True,
    )

    # Separate identity provider; existing MCP OAuth remains unchanged (#2781).
    oidc_enabled: bool = False
    # Workspace-owned synchronization controls; credentials/data APIs remain separate.
    sync_integrations_enabled: bool = False
    sync_credentials_enabled: bool = False
    sync_runs_enabled: bool = False
    sync_managed_enabled: bool = False
    sync_observability_enabled: bool = False
    # #2921: the owner's custom-domain commands for an installation (experimental).
    sync_publication_domain_operations_enabled: bool = False
    # #2995: a managing application sets the public text of its installation's
    # endpoint through the installation's browser client (experimental).
    sync_publication_text_operations_enabled: bool = False
    # #3035: the canonical owner reads the public usage statistics of the
    # installation's endpoint through its browser client (experimental).
    sync_publication_usage_stats_enabled: bool = False
    # #3055: record schema version 2 (page and review kinds, more product
    # fields). On: new installations store version 2, discovery advertises it
    # (``sync.schema.v2``) and the upgrade operation is served. Off: none of
    # that; installations already on version 2 keep working.
    sync_schema_v2_enabled: bool = False
    # #3357: a resume preview may name feeds to leave out (``retained_feed_ids``),
    # advertised as ``sync.resume.retained.v1``. Off: the field is refused.
    sync_resume_retained_feeds_enabled: bool = False
    sync_authorization_ttl_seconds: int = Field(default=604800, ge=60, le=2592000)
    oidc_issuer: str = ""
    oidc_signing_keys_file: str = ""
    oidc_active_signing_kid: str = ""
    oidc_rate_limit_per_minute: int = Field(default=120, ge=1)

    # OAuth2 - PKCE enforcement (Issue #513)
    # When True, register the Authlib CodeChallenge extension with
    # ``required=True`` so token_endpoint_auth_method="none" (public) clients
    # cannot complete authorization without RFC 7636 PKCE — closes the gap
    # introduced when Issue #157 added `none` auth without registering the
    # CodeChallenge extension. Set to False only as an emergency rollback if a
    # known-good client breaks; the default (True) matches the metadata this
    # server already advertises (``code_challenge_methods_supported: ["S256"]``).
    oauth_pkce_required: bool = Field(
        default=True,
        description="Enforce PKCE (RFC 7636) at /token for public clients",
    )

    # OAuth2 - access decision at a refresh on an additional host profile (#3407)
    # When True, a refresh of a token issued on an additional host profile asks
    # whether the token's account may still use that profile; any answer but
    # "allow" refuses the refresh and changes nothing. Never asked on the
    # default host profile.
    oauth_refresh_profile_access_check: bool = Field(
        default=True,
        description=(
            "Ask the host profile access decision when a token of an additional "
            "host profile is refreshed"
        ),
    )

    # OAuth2 - Device Authorization Grant (RFC 8628, Issue #536)
    oauth_device_code_expires_in: int = Field(
        default=600,
        description="Device code lifetime in seconds (default: 10 min per RFC 8628)",
    )
    oauth_device_polling_interval: int = Field(
        default=5,
        description="Minimum polling interval in seconds for device code grant",
    )
    # #1656: per-client-address request limits on the two unauthenticated
    # device-flow endpoints. Counted in Redis per one-minute window; a Redis
    # outage lets the request through. The address is ``request.client.host``:
    # behind a reverse proxy it is the caller's address only when uvicorn
    # trusts the proxy's forwarded headers (``--forwarded-allow-ips`` /
    # ``FORWARDED_ALLOW_IPS``); otherwise every caller shares the proxy's budget.
    oauth_device_authorize_rate_limit_per_minute: int = Field(
        default=10,
        ge=1,
        description=(
            "Requests per minute per client address to POST "
            "/api/v1/oauth/device/authorize (#1656). Over the limit: 429 "
            "invalid_request with Retry-After. Fail-open on a Redis outage. The "
            "address is request.client.host — behind a reverse proxy, set "
            "FORWARDED_ALLOW_IPS so it is the caller's, not the proxy's."
        ),
    )
    oauth_device_verify_rate_limit_per_minute: int = Field(
        default=30,
        ge=1,
        description=(
            "Requests per minute per client address to POST "
            "/api/v1/oauth/device/verify, found or not (#1656). Over the limit: "
            "429 with Retry-After. Fail-open on a Redis outage. The address is "
            "request.client.host — behind a reverse proxy, set "
            "FORWARDED_ALLOW_IPS so it is the caller's, not the proxy's."
        ),
    )
    # #1741: DCR (POST /api/v1/oauth/register) is limited to 5 registrations
    # per minute per client address. A connector platform registers a client
    # on each fresh connection from a shared egress range, so the operator can
    # exempt that range. Empty (the default) exempts nobody. Same address
    # caveat as above: behind a reverse proxy, set FORWARDED_ALLOW_IPS.
    oauth_dcr_rate_limit_exempt_cidrs: str = Field(
        default="",
        description=(
            "Comma-separated CIDR ranges whose client addresses skip the "
            "per-address limit on POST /api/v1/oauth/register (#1741), for "
            "example a connector platform's published egress range. Empty "
            "exempts nobody. The address is request.client.host — behind a "
            "reverse proxy, set FORWARDED_ALLOW_IPS so it is the caller's."
        ),
    )

    @field_validator("oauth_dcr_rate_limit_exempt_cidrs")
    @classmethod
    def _validate_dcr_exempt_cidrs(cls, value: str) -> str:
        """Refuse a malformed range at startup rather than exempting nothing."""
        _parse_cidrs(value)
        return value

    @property
    def oauth_dcr_rate_limit_exempt_networks(
        self,
    ) -> tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]:
        """Parsed ``oauth_dcr_rate_limit_exempt_cidrs``."""
        return _parse_cidrs(self.oauth_dcr_rate_limit_exempt_cidrs)

    # #2773: Google connected apps. The redirect URIs the Connected Console
    # shows for this server's app, matched exactly; a DCR client registered
    # with only these is Google's and keeps its refresh token on refresh.
    # Empty (the default) recognises no client. A malformed entry refuses
    # startup, like the CIDR list above.
    google_connected_apps_redirect_uris: str = Field(
        default="",
        description=(
            "Comma-separated redirect URIs of this server's Google connected app, "
            "exactly as the Connected Console shows them (#2773). Each must be "
            "https on a Google OAuth redirector host, with no query, fragment, "
            "wildcard or trailing slash, and not under /r/user_bound_custom-mcp-. "
            "A DCR client whose every redirect URI is listed keeps its refresh "
            "token on refresh (Google's persistent linking); every other client "
            "rotates. Empty recognises no client."
        ),
    )

    @field_validator("google_connected_apps_redirect_uris")
    @classmethod
    def _validate_google_connected_apps_redirect_uris(cls, value: str) -> str:
        """Refuse a malformed or pattern-like redirect URI at startup."""
        parse_google_connected_apps_redirect_uris(value)
        return value

    @property
    def google_connected_apps_redirect_uri_list(self) -> tuple[str, ...]:
        """Parsed ``google_connected_apps_redirect_uris``."""
        return parse_google_connected_apps_redirect_uris(self.google_connected_apps_redirect_uris)

    google_connected_apps_verification_tokens: str = Field(
        default="",
        description=(
            "Comma-separated verification tokens from Google's Connected Console "
            '(#2773), served as {"verification_tokens": [...]} at '
            "/.well-known/google-connected-apps. Not secret. Empty answers 404."
        ),
    )

    @field_validator("google_connected_apps_verification_tokens")
    @classmethod
    def _validate_google_connected_apps_verification_tokens(cls, value: str) -> str:
        """Refuse a token with whitespace or control characters at startup."""
        parse_google_connected_apps_verification_tokens(value)
        return value

    @property
    def google_connected_apps_verification_token_list(self) -> tuple[str, ...]:
        """Parsed ``google_connected_apps_verification_tokens``."""
        return parse_google_connected_apps_verification_tokens(
            self.google_connected_apps_verification_tokens
        )

    muse_challenge_tokens: str = Field(
        default="",
        description=(
            "Comma-separated challenge tokens from Muse's developer platform (#3335). "
            "Each is served as the plain text muse-challenge=<token> at "
            "/.well-known/muse-challenge/<token>. Not secret. Any other token, and "
            "every token when this is empty, answers 404."
        ),
    )

    @field_validator("muse_challenge_tokens")
    @classmethod
    def _validate_muse_challenge_tokens(cls, value: str) -> str:
        """Refuse a token that is not one plain URL path segment at startup."""
        parse_muse_challenge_tokens(value)
        return value

    @property
    def muse_challenge_token_list(self) -> tuple[str, ...]:
        """Parsed ``muse_challenge_tokens``."""
        return parse_muse_challenge_tokens(self.muse_challenge_tokens)

    # #3262: OAuth clients defined by the deployment, owned by no user and no
    # workspace (config/oauth_deployment_clients.py). JSON array; empty (the
    # default) defines none and adds no work anywhere. A malformed value
    # refuses startup; the error names entry and key, never a value.
    oauth_deployment_clients: str = Field(
        default="",
        description=(
            "JSON array of deployment-defined OAuth clients (#3262), each "
            '{"client_id", "client_name", "redirect_uris", "client_secret_sha256"'
            '[, "token_endpoint_auth_method"][, "scope"][, "host_profile"]}. Static confidential '
            "clients owned by no user or workspace: exact https redirect URIs, "
            "client_secret_post (default) or client_secret_basic, and the SHA-256 "
            "hex digest of the secret (never the secret). host_profile names the "
            "HOST_PROFILES entry the client belongs to (default: the default "
            "profile). Empty defines none."
        ),
    )

    @field_validator("oauth_deployment_clients")
    @classmethod
    def _validate_oauth_deployment_clients(cls, value: str) -> str:
        """Refuse a malformed or half-defined client at startup."""
        parse_deployment_clients(value)
        return value

    @property
    def oauth_deployment_client_list(self) -> tuple[DeploymentClient, ...]:
        """Parsed ``oauth_deployment_clients`` (cached per raw value)."""
        return parse_deployment_clients(self.oauth_deployment_clients)

    # #3355: additional public host names of the deployment
    # (config/host_profiles.py). JSON array; empty (the default) lists none
    # and adds no middleware. A request for a host of an entry that is not
    # enabled gets one constant answer at the entry of the application. An entry
    # can be enabled only outside production (host_profiles_allow_enabled). A
    # malformed value refuses startup; the error names entry and key, never a
    # value.
    host_profiles: str = Field(
        default="",
        description=(
            "JSON array of additional public host names (#3355), each "
            '{"id", "hosts", "base_url", "enabled"}. The host of FRONTEND_URL is '
            'not listed. With "enabled": false a request for a listed host is '
            'answered 404 before any other step. "enabled": true is accepted only '
            "with HOST_PROFILES_ALLOW_ENABLED. Empty lists none."
        ),
    )
    host_profiles_allow_enabled: bool = Field(
        default=False,
        description=(
            'Accept "enabled": true in HOST_PROFILES (#3421). Only with ENVIRONMENT set '
            "explicitly to development or staging and a private AUDIT_HMAC_KEY; otherwise an "
            "enabled entry stops startup. Without an enabled entry it has no effect."
        ),
    )

    @field_validator("host_profiles")
    @classmethod
    def _validate_host_profiles(cls, value: str) -> str:
        """Refuse a malformed entry or a duplicate at startup."""
        # The form only: other fields are not known here. Whether an entry may be
        # enabled is decided by _enabled_host_profiles_only_outside_production.
        parse_host_profiles(value, allow_enabled=True)
        return value

    @property
    def _host_profiles_may_be_enabled(self) -> bool:
        """Whether an entry of ``host_profiles`` may be enabled (#3421).

        The one place of the condition. ``environment`` has to be set, in the
        process environment or in the settings env file: its default says
        nothing about the deployment.
        """
        return (
            self.host_profiles_allow_enabled is True
            and "environment" in self.model_fields_set
            and self.environment.strip().lower() in _HOST_PROFILE_ENVIRONMENTS
            and not is_placeholder_secret(self.audit_hmac_key)
        )

    @property
    def host_profile_list(self) -> tuple[HostProfile, ...]:
        """Parsed ``host_profiles`` (the parse is cached per raw value).

        Whether an entry may be enabled is asked on every read, so the answer
        does not depend on a validator that ran earlier.

        Raises:
            ValueError: An entry is enabled and the condition is not met.
        """
        return parse_host_profiles(
            self.host_profiles, allow_enabled=self._host_profiles_may_be_enabled
        )

    # The Google client of an additional host profile (config/host_profile_google.py).
    # JSON array; empty (the default): no additional profile offers the Google
    # sign-in. Holds secrets. A malformed value refuses startup; the error names
    # entry and key, never a value.
    host_profile_google_clients: str = Field(
        default="",
        repr=False,
        description=(
            'JSON array of Google OAuth clients, each {"host_profile", "client_id", '
            '"client_secret"}: the client the Google sign-in of that HOST_PROFILES entry '
            "uses. Its callback address is the base_url of the entry followed by "
            "/api/v1/auth/google/callback. A profile without one offers no Google sign-in."
        ),
    )

    @field_validator("host_profile_google_clients")
    @classmethod
    def _validate_host_profile_google_clients(cls, value: str) -> str:
        """Refuse a malformed or half-defined client at startup."""
        parse_profile_google_clients(value)
        return value

    @property
    def host_profile_google_client_list(self) -> tuple[ProfileGoogleClient, ...]:
        """Parsed ``host_profile_google_clients`` (cached per raw value)."""
        return parse_profile_google_clients(self.host_profile_google_clients)

    # #3360: OAuth clients whose tokens are bound to the audience that names
    # the REST API and the MCP endpoint together
    # (config/oauth_surface_clients.py). Empty (the default) lists none and
    # changes nothing. Do not empty it to go back to a version that does not
    # accept that audience: a bound token stays bound.
    oauth_surface_audience_clients: str = Field(
        default="",
        description=(
            "Comma-separated OAuth client ids (#3360). A token request of a listed "
            "client that names no resource gets the audience that names the REST API "
            "and the MCP endpoint together: on the device grant, and at refresh when "
            "the refreshed token has no audience. Empty lists none."
        ),
    )

    @field_validator("oauth_surface_audience_clients")
    @classmethod
    def _validate_oauth_surface_audience_clients(cls, value: str) -> str:
        """Refuse an entry that is not a client id at startup."""
        parse_surface_audience_clients(value)
        return value

    @property
    def oauth_surface_audience_client_ids(self) -> frozenset[str]:
        """Parsed ``oauth_surface_audience_clients`` (cached per raw value)."""
        return parse_surface_audience_clients(self.oauth_surface_audience_clients)

    oauth_device_code_retention_seconds: int = Field(
        default=3600,
        ge=0,
        description=(
            "How long an expired device code row is kept before the hourly "
            "cleanup job deletes it (#1656). 0 deletes rows as soon as they expire."
        ),
    )

    email_action_token_retention_seconds: int = Field(
        default=86400,
        ge=0,
        description=(
            "How long a used or expired email action token row (password reset / "
            "set-up / email verification link) is kept before the hourly cleanup "
            "job deletes it (#1738). 0 deletes rows as soon as they are spent."
        ),
    )

    known_device_retention_days: int = Field(
        default=180,
        ge=1,
        le=365,
        description=(
            "How long a browser stays a known device after its last sign-in "
            "(#1769). The daily job deletes rows not seen for this long; the "
            "next sign-in from that browser is treated as a new device. At most "
            "365: the device cookie itself lives one year."
        ),
    )
    known_device_max_per_user: int = Field(
        default=20,
        ge=1,
        description=(
            "Known devices kept per account (#1769). Registering one more deletes "
            "the least recently seen."
        ),
    )

    scheduler_leader_enabled: bool = Field(
        default=True,
        description=(
            "Start the APScheduler leader loop in this process (#1988). Test "
            "processes set it to false so no cron job runs inside pytest and no "
            "lifespan holds the leader's dedicated pooled connection across "
            "event loops. Production keeps the default: with it off, no process "
            "runs the background jobs."
        ),
    )
    scheduler_leader_retry_seconds: int = Field(
        default=60,
        ge=5,
        description=(
            "How often a standby API worker retries the APScheduler leader lock "
            "(#1980). Only the lock holder runs the background cron jobs, so "
            "after the leader process dies another worker takes over within "
            "this interval."
        ),
    )
    scheduler_leader_ping_seconds: int = Field(
        default=10,
        ge=1,
        description=(
            "How often the APScheduler leader checks that its lock connection is "
            "alive (#1980). After a Postgres restart the old leader keeps "
            "dispatching jobs for at most this long plus 15 s while a standby "
            "may already hold the lock."
        ),
    )
    # Operations status (#2768): the admin status route and its opt-in probe.
    operations_probe_interval_seconds: int = Field(
        default=0,
        ge=0,
        description=(
            "How often the scheduler leader makes one minimal call per platform "
            "LLM lane (a one-token completion, a short text to embed, a one-"
            "document rerank) and records the outcome for "
            "GET /api/v1/admin/operations/status (#2768). The calls are paid and "
            "use the platform credentials only, never a workspace's own key. "
            "0 (the default) turns the probe off; otherwise at least 300."
        ),
    )
    operations_status_overdue_grace_seconds: int = Field(
        default=900,
        ge=0,
        description=(
            "Slack added to a scheduled job's expected interval before the "
            "operations status route reports it overdue (#2768)."
        ),
    )

    @field_validator("operations_probe_interval_seconds")
    @classmethod
    def _validate_operations_probe_interval(cls, v: int) -> int:
        """0 disables the probe; an enabled probe runs at most every 300 s (#2768).

        One run probes up to four targets with a 20 s timeout each, so a
        shorter interval would overlap its own previous run.
        """
        if 0 < v < OPERATIONS_PROBE_MIN_INTERVAL_SECONDS:
            raise ValueError(
                "OPERATIONS_PROBE_INTERVAL_SECONDS must be 0 (off) or at least "
                f"{OPERATIONS_PROBE_MIN_INTERVAL_SECONDS}"
            )
        return v

    # OAuth2 - Google
    google_client_id: str = Field(default="", description="Google OAuth2 Client ID")
    google_client_secret: str = Field(default="", description="Google OAuth2 Client Secret")
    google_redirect_uri: str = Field(
        default="http://localhost:8080/auth/google/callback",
        description="OAuth2 Redirect URI",
    )

    # OAuth2 - GitHub (optional)
    github_client_id: str | None = Field(default=None, description="GitHub OAuth2 Client ID")
    github_client_secret: str | None = Field(
        default=None, description="GitHub OAuth2 Client Secret"
    )

    # OAuth2 - Azure (optional)
    azure_client_id: str | None = Field(default=None, description="Azure OAuth2 Client ID")
    azure_client_secret: str | None = Field(default=None, description="Azure OAuth2 Client Secret")
    azure_tenant_id: str | None = Field(default=None, description="Azure Tenant ID")

    # Security
    api_key_secret: str = Field(
        default="dev-secret-change-in-production",
        description="API Key encryption secret (32+ bytes)",
    )
    # Issue #2394: the older keys of an API_KEY_SECRET rotation. Accepted for
    # decryption only; every new value is encrypted with API_KEY_SECRET.
    # Removed once ``python -m src.cli.rekey_encrypted_secrets`` reports every
    # stored value under the current key (docs/deployment.md).
    api_key_secret_previous: str = Field(
        default="",
        description=(
            "Older API_KEY_SECRET values, comma-separated, still accepted for "
            "decryption during a key rotation (#2394). Encryption always uses "
            "API_KEY_SECRET."
        ),
    )

    @property
    def api_key_secret_previous_keys(self) -> tuple[str, ...]:
        """Parsed ``api_key_secret_previous`` (see ``split_previous_secrets``)."""
        return split_previous_secrets(self.api_key_secret_previous, self.api_key_secret)

    # Issue #947: throttle window (seconds) for api_keys.last_used_at writes.
    # last_used_at is updated at most once per window per key, so a hot MCP
    # client (one auth per tool call) does not trigger a row UPDATE+commit on
    # every request. Minute-level precision is plenty for the "Last used" UI.
    api_key_last_used_throttle_seconds: int = Field(
        default=60,
        description="Min seconds between api_keys.last_used_at writes per key (Issue #947)",
    )
    # Issue #1537: keys expire by default. An omitted expires_days on any mint
    # path resolves to these; 0 is the explicit "never expires" opt-in at the
    # request layer. Operators may tighten (min 1 day) but a never-expiring
    # DEFAULT is not configurable — that was the posture this issue removed.
    api_key_default_expires_days: int = Field(
        default=365,
        ge=1,
        le=3650,
        description="Default lifetime in days for API keys minted without expires_days (Issue #1537)",
    )
    api_key_agent_default_expires_days: int = Field(
        default=90,
        ge=1,
        le=3650,
        description="Default lifetime in days for agent-bound API keys minted without expires_days (Issue #1537)",
    )
    # Issue #1257: same pattern for contexts.last_used_at — memory operations
    # (remember/recall/reference) mark the context as used so the list_contexts
    # recency sort means something, but a context row is hotter than an API key
    # row (every memory op in the workspace hits it), so the write is throttled
    # to at most one per context per window.
    context_last_used_throttle_seconds: int = Field(
        default=60,
        description="Min seconds between contexts.last_used_at writes per context (Issue #1257)",
    )
    # Issue #1274 (RFC-0002 P0-1): same pattern for agents.last_seen_at — the
    # correlation/verify paths (P0-2/P0-4) mark the agent as seen, but a hot
    # agent authenticates on every tool call, so the write is throttled to at
    # most one per agent per window.
    agent_last_seen_throttle_seconds: int = Field(
        default=60,
        description="Min seconds between agents.last_seen_at writes per agent (Issue #1274)",
    )
    # Issue #1274: registry rows are cheap control-plane metadata, so the cap
    # is an anti-abuse guard (unbounded enumeration surface), not a plan knob.
    # Applies to all plans; raise per deployment if a tenant legitimately runs
    # a larger agent fleet.
    max_agents_per_workspace: int = Field(
        default=100,
        description="Max registered agents per workspace (Issue #1274)",
    )
    # connector-worker service auth. The worker presents this
    # as a Bearer token to GET /api/v1/workers/config (Spec 2026-06-02). Empty
    # disables the worker config endpoint (fail-closed). Use: openssl rand -hex 32.
    #
    # SECURITY NOTE: Settings are read once at process startup and cached as a
    # module-level singleton (see get_settings()). Rotating WORKER_SERVICE_TOKEN
    # in the environment requires a process restart to take effect — the in-memory
    # cached value is not reloaded automatically. This applies to all secrets in
    # this class. Ensure your secret-rotation runbook includes a rolling restart.
    worker_service_token: str = Field(
        default="",
        description="Shared bearer token authenticating the ai-worker to /api/v1/workers/* (RFC 6750)",
    )
    # #1482: blue-green identity of THIS API instance, set per service by the
    # compose file (api-blue → "blue", api-green → "green"). Reported as
    # ``responding_color`` by GET /api/v1/workers/active-color so a caller can
    # tell it reached a color that is no longer live. Empty (local dev, single
    # instance) is reported as null — never guessed.
    deploy_color: Literal["", "blue", "green"] = Field(
        default="",
        description='Color of this API instance in a blue-green deploy ("blue" | "green"); empty = not a colored deploy',
    )
    # #1482: where the deploy marker (the color serving traffic right now) is
    # mounted inside the container. Read on EVERY request — the marker is the
    # single source of truth and must never be cached across a color switch.
    active_color_marker_path: str = Field(
        default="/run/kagura/active-color",
        description="Path of the active-color deploy marker as mounted in the API container (#1482)",
    )

    @field_validator("deploy_color", mode="before")
    @classmethod
    def _strip_deploy_color(cls, v: Any) -> Any:
        """Trim whitespace only; the ``Literal`` does the refusing.

        The valid values live in ``config.constants.DeployColor`` — the same
        Literal the marker reader and the response model type against — so a
        typo (which would make ``responding_color`` lie, the one thing that
        field exists to expose) fails at startup with pydantic's own error.
        Case is NOT folded: the marker writer refuses ``Blue`` too.
        """
        if v is None:
            return ""
        return v.strip() if isinstance(v, str) else v

    # Issue #954: service-to-service auth for the external billing service
    # pushing entitlement changes to PUT /internal/...
    # Empty disables the internal billing endpoints (fail-closed, 503). Distinct
    # from worker_service_token so the two services can be rotated independently.
    # Use: openssl rand -hex 32. See the rotation note on worker_service_token.
    billing_service_token: str = Field(
        default="",
        description="Shared bearer token authenticating the billing service to /internal/* (RFC 6750)",
    )
    # Issue #2767: where the system-admin surface (every route behind
    # require_admin) is served. "session" = signed-in role=admin users, as
    # before; "off" = nowhere (404); "service" = an operator console with the
    # service credential only. See docs/deployment.md, "System-admin surface".
    system_admin_mode: Literal["session", "off", "service"] = Field(
        default="session",
        description=(
            "Where the system-admin surface is served: session (signed-in admins, "
            "default), off (nowhere) or service (operator console credential only)"
        ),
    )

    @field_validator("system_admin_mode", mode="before")
    @classmethod
    def _strip_system_admin_mode(cls, v: Any) -> Any:
        """Trim whitespace only; the ``Literal`` does the refusing (#2767).

        An empty value refuses startup instead of meaning ``session``: a
        deployment that writes ``SYSTEM_ADMIN_MODE=`` meant to set something,
        and serving the session surface by accident is the failure this
        setting exists to prevent. Case is not folded (``Off`` refuses).
        """
        return v.strip() if isinstance(v, str) else v

    # Issue #2767: the bearer credential an operator console presents to a
    # process in SYSTEM_ADMIN_MODE=service. Empty there = 503 on every admin
    # route (fail-closed). Set it on the service process only; the others have
    # no use for it. Use: openssl rand -hex 32.
    system_admin_service_token: str = Field(
        default="",
        description=(
            "Bearer credential of the operator console in SYSTEM_ADMIN_MODE=service "
            "(RFC 6750); empty answers 503 on the admin routes"
        ),
    )
    system_admin_service_token_previous: str = Field(
        default="",
        description=(
            "Comma-separated earlier service credentials still accepted during a "
            "rotation; remove them once the console uses the new one"
        ),
    )
    system_admin_service_allowed_cidrs: str = Field(
        default="",
        description=(
            "Comma-separated CIDR ranges whose client addresses may call the admin "
            "routes in SYSTEM_ADMIN_MODE=service; any other address gets 404. Empty "
            "allows every address (the credential is still required). The address is "
            "request.client.host: behind a proxy, set FORWARDED_ALLOW_IPS."
        ),
    )

    @field_validator("system_admin_service_allowed_cidrs")
    @classmethod
    def _validate_system_admin_service_cidrs(cls, value: str) -> str:
        """Refuse a malformed range at startup rather than allowing nobody (#2767)."""
        _parse_cidrs(value)
        return value

    @property
    def system_admin_service_allowed_networks(
        self,
    ) -> tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]:
        """Parsed ``system_admin_service_allowed_cidrs``."""
        return _parse_cidrs(self.system_admin_service_allowed_cidrs)

    @property
    def system_admin_service_previous_tokens(self) -> tuple[str, ...]:
        """The accepted earlier service credentials, current one and blanks dropped."""
        return split_previous_secrets(
            self.system_admin_service_token_previous, self.system_admin_service_token
        )

    @model_validator(mode="after")
    def _check_system_admin_service_settings(self) -> "Settings":
        """Guard the service credential like a production secret (#2767).

        A credential with a blank or a comma could never be presented or would
        split, so it refuses startup everywhere. Under ENVIRONMENT=production
        the current credential AND every previous one must be a private value
        of at least the secret guard's minimum length, and none may equal the
        billing or worker service token (one leaked value must not open two
        surfaces): a previous credential is a live credential. Values are
        never echoed, only env names and counts.
        """
        current = self.system_admin_service_token
        previous = [part.strip() for part in self.system_admin_service_token_previous.split(",")]
        previous = [entry for entry in previous if entry]
        if any(ch.isspace() or ch == "," for ch in current) or any(
            any(ch.isspace() for ch in entry) for entry in previous
        ):
            raise ValueError(
                "SYSTEM_ADMIN_SERVICE_TOKEN / SYSTEM_ADMIN_SERVICE_TOKEN_PREVIOUS must not "
                "contain blanks (and the current credential no comma): use "
                "openssl rand -hex 32."
            )
        if current and current in previous:
            logger.warning(
                "SYSTEM_ADMIN_SERVICE_TOKEN_PREVIOUS repeats SYSTEM_ADMIN_SERVICE_TOKEN; "
                "that entry is ignored."
            )
        if self.system_admin_service_previous_tokens:
            logger.warning(
                "SYSTEM_ADMIN_SERVICE_TOKEN_PREVIOUS holds %d earlier service credential(s) "
                "that still open the admin routes: remove it once the operator console "
                "uses SYSTEM_ADMIN_SERVICE_TOKEN (docs/deployment.md, 'System-admin surface').",
                len(self.system_admin_service_previous_tokens),
            )
        if (current or previous) and self.system_admin_mode != "service":
            logger.warning(
                "SYSTEM_ADMIN_SERVICE_TOKEN is set but SYSTEM_ADMIN_MODE is %s: the "
                "credential is ignored on this process; set it on the service process only.",
                self.system_admin_mode,
            )
        if not self.is_production:
            return self
        refused: list[str] = []
        if current and (
            is_placeholder_secret(current) or len(current) < _PRODUCTION_SECRET_MIN_LEN
        ):
            refused.append("SYSTEM_ADMIN_SERVICE_TOKEN")
        if any(
            is_placeholder_secret(entry) or len(entry) < _PRODUCTION_SECRET_MIN_LEN
            for entry in previous
        ):
            refused.append("SYSTEM_ADMIN_SERVICE_TOKEN_PREVIOUS")
        if refused:
            raise ValueError(
                "ENVIRONMENT=production refuses development-default or short service "
                f"credentials: {', '.join(refused)}. Set each to a private value of at "
                f"least {_PRODUCTION_SECRET_MIN_LEN} characters (openssl rand -hex 32) "
                "and restart."
            )
        other_tokens = {
            token for token in (self.billing_service_token, self.worker_service_token) if token
        }
        if other_tokens.intersection([current, *previous]):
            raise ValueError(
                "ENVIRONMENT=production refuses a system-admin service credential equal to "
                "BILLING_SERVICE_TOKEN or WORKER_SERVICE_TOKEN: each service credential "
                "must be its own value (openssl rand -hex 32)."
            )
        return self

    # Issue #1093: Ed25519 signing material for owner billing handoff tokens
    # (POST /api/v1/billing/handoff). memory-cloud holds the PRIVATE key; the
    # billing service verifies with the matching public key (kid-based rotation).
    # Empty key OR empty kid disables the endpoint (fail-closed, 503 BILLING-002).
    # Generate: openssl genpkey -algorithm ed25519 -out handoff.pem
    billing_handoff_signing_key: str = Field(
        default="",
        description=(
            "Ed25519 private key (PEM / PKCS8) signing billing handoff tokens. "
            "Empty disables POST /api/v1/billing/handoff (fail-closed, 503)."
        ),
    )
    billing_handoff_key_id: str = Field(
        default="",
        description=(
            "kid for the active billing handoff signing key (verifier-side key "
            "rotation). Empty disables the endpoint (fail-closed, 503)."
        ),
    )
    # Setup-only tokens must use independently managed material and a distinct kid.
    # Empty configuration disables setup issuance; legacy billing is never a fallback.
    billing_sync_setup_signing_key: str = Field(
        default="",
        repr=False,
        exclude=True,
        description="Separate Ed25519 PKCS8 PEM for sync setup handoffs; empty fails closed.",
    )
    billing_sync_setup_key_id: str = Field(
        default="",
        description="Separate sync setup signing kid; must differ from the legacy billing kid.",
    )
    billing_handoff_issuer: str = Field(
        default="kagura-memory-cloud",
        description=(
            "iss claim stamped on billing handoff tokens. A FROZEN cross-repo "
            "JWT contract value verified by the external billing service — NOT a "
            "repo or service name. Changing it is a coordinated breaking change "
            "(the verifier must change in lockstep), never a local rename."
        ),
    )
    billing_handoff_audience: str = Field(
        default="kagura-billing",
        description=(
            "aud claim — the billing audience served by the external billing "
            "service that verifies handoff tokens ('billing' is the function; the "
            "external service provides it). A FROZEN cross-repo JWT contract value, "
            "NOT a repo name; changing it is a coordinated breaking change (the "
            "verifier must change in lockstep), never a local rename."
        ),
    )
    billing_handoff_ttl_seconds: int = Field(
        default=120,
        ge=1,
        le=900,
        description="Billing handoff token lifetime in seconds (short-lived; <=15min).",
    )
    billing_handoff_rate_limit_per_minute: int = Field(
        default=10,
        description=(
            "Per-(owner, workspace) mint rate limit for POST /api/v1/billing/handoff "
            "(#1104). Abuse bound, not a per-plan quota. <=0 disables minting "
            "(fail-safe). Fail-open on a Redis outage."
        ),
    )
    # #1118: optional public base URL (origin) of the external billing service's
    # handoff entry. When set, POST /api/v1/billing/handoff ALSO returns a
    # ready-to-use redirect url = ``{base}/enter?t={token}`` so a caller need not
    # re-implement the frozen /enter?t= contract. EMPTY (default) => the response
    # carries only the raw token (the decoupled #1098 contract); self-hosted
    # deployments without an external billing service are unaffected (inert).
    # Set to the billing host origin, no path (e.g. https://billing.example.com).
    payment_public_base_url: str = Field(
        default="",
        description=(
            "Public base URL (origin, no path) of the external billing service's "
            "handoff entry. When set, /billing/handoff also returns a ready-to-use "
            "{base}/enter?t={token} redirect URL; empty (default) returns only the "
            "raw token. Opt-in convenience, inert when unset. Must be https (http "
            "only for localhost) with no path — validated at startup."
        ),
    )

    @field_validator("payment_public_base_url")
    @classmethod
    def _check_payment_public_base_url(cls, v: str) -> str:
        return _validate_handoff_base_url(v)

    # Public MCP base URL handed back to the worker in its config so it can write
    # memories. Defaults to local dev; override in prod (e.g. https://memory.kagura-ai.com/mcp).
    kmc_mcp_url: str = Field(
        default="http://localhost:8080/mcp",
        description="Public MCP base URL returned to ai-worker connectors for memory writes",
    )
    # Slack connector OAuth (shared Kagura Slack app). Empty client_id disables
    # the Slack connect flow (Spec 2026-06-02, Plan 4).
    slack_client_id: str = Field(default="", description="Slack app OAuth client id")
    slack_client_secret: str = Field(default="", description="Slack app OAuth client secret")
    slack_redirect_uri: str = Field(
        default="http://localhost:8080/api/v1/connectors/slack/callback",
        description="Slack OAuth redirect URI (must match the Slack app config)",
    )
    # Bot scopes requested at install, and the feature that needs each (#1758):
    #   channels:history  — read public-channel messages for ingestion
    #   channels:read     — list public channels (channel picker)
    #   groups:history    — read private-channel messages the bot is invited to
    #   groups:read       — list private channels the bot is in (channel picker, #1778)
    #   chat:write        — post the worker's replies in Slack
    #   team:read         — read the Slack workspace (team) info
    #   users:read        — resolve Slack user info for message authors
    #   commands          — /kagura slash command (remember / recall)
    #   app_mentions:read — app_mention events (@mention recall)
    # Slack does not widen an existing grant: installs made before a scope was
    # added keep the old grant until a workspace admin reconnects.
    slack_oauth_scopes: str = Field(
        default=(
            "channels:history,channels:read,groups:history,groups:read,chat:write,team:read,"
            "users:read,commands,app_mentions:read"
        ),
        description="Comma-separated Slack bot scopes requested at install",
    )
    audit_pseudo_salt: str = Field(
        default="kagura-erasure-v1",
        description="Per-deployment salt for audit_logs pseudonymization on account erasure (override in production)",
    )
    audit_hmac_key: str = Field(
        default="dev-audit-hmac-change-in-production",
        description=(
            "HMAC-SHA256 key for keyed hashing of mutable identifiers in "
            "audit_logs.old_value_hash / new_value_hash columns (Issue #481, "
            "OAuth email-sync events). Independent from API_KEY_SECRET so a "
            "rotation of either does not invalidate the other's audit trail. "
            "Override in production via AUDIT_HMAC_KEY (use: openssl rand -hex 32)."
        ),
    )
    # Issue #3165: access events (memory_access_events) for people, i.e.
    # requests without an agent-bound key (session, OAuth and plain API keys).
    # ``off``: none (default). ``denies``: refused operations and completed
    # context exports. ``all``: every operation in the access-event
    # vocabulary, reads and writes. Read through
    # ``services.memory_access_event_writer.people_level()``.
    memory_access_events_people: Literal["off", "denies", "all"] = Field(
        default="off",
        description=(
            "Access events for people (Issue #3165): off (default), denies "
            "(refused operations and completed context exports) or all (every "
            "memory operation). Any level other than off requires a non-default "
            "AUDIT_HMAC_KEY"
        ),
    )
    # Issue #3165 (D10): success rows of the read lanes added in v0.204.0
    # (list, changes_since, recall_upcoming, recall_nearby, explore, the REST
    # list and graph, the session bootstrap) for agent-bound keys. Off by
    # default: a polling agent would otherwise add a row per poll. The agent
    # rows written before (recall, reference, load_pinned, ...) are not
    # affected. Read through
    # ``services.memory_access_event_writer.agent_read_lanes_on()``.
    memory_access_events_agent_read_lanes: bool = Field(
        default=False,
        description=(
            "Access events of the read lanes (list, changes_since, "
            "recall_upcoming, recall_nearby, explore, REST list and graph, "
            "session bootstrap) for agent-bound keys (Issue #3165). Default false"
        ),
    )

    @field_validator("memory_access_events_people", mode="before")
    @classmethod
    def _strip_memory_access_events_people(cls, v: Any) -> Any:
        """Trim whitespace only; the ``Literal`` refuses anything else (#3165).

        An empty value refuses startup rather than meaning ``off``, and case
        is not folded (``DENIES`` and ``ALL`` refuse), as
        ``WORKSPACE_SLOT_SUSPENSION``.
        """
        return v.strip() if isinstance(v, str) else v

    @model_validator(mode="after")
    def _refuse_people_access_events_with_placeholder_key(self) -> "Settings":
        """People access events need a private ``AUDIT_HMAC_KEY`` (#3165, D11).

        In every environment, not only production: the shipped default key is
        public, and person rows store keyed query hashes and session refs that
        anyone with row access could test offline against it. The message
        names the variables, never the value.
        """
        if self.memory_access_events_people != "off" and is_placeholder_secret(
            str(self.audit_hmac_key)
        ):
            raise ValueError(
                f"MEMORY_ACCESS_EVENTS_PEOPLE={self.memory_access_events_people} requires "
                "a private AUDIT_HMAC_KEY (openssl rand -hex 32): the default key is "
                "public. Set AUDIT_HMAC_KEY or MEMORY_ACCESS_EVENTS_PEOPLE=off and restart."
            )
        return self

    @model_validator(mode="after")
    def _refuse_development_secrets_in_production(self) -> "Settings":
        """Refuse public placeholder secrets under ENVIRONMENT=production (#2225).

        Runs wherever ``Settings()`` is built. The API builds it on import
        (``config.plan_tiers``), so a production container with a shipped
        placeholder does not serve; ``alembic/env.py`` and every CLI entry
        point (``cli/_env_guard.py``, #2239, #2264) build it before any
        database work.
        ``is_production`` is the one normalization of ``environment``; the
        OAuth override guard and the cookie ``Secure`` flag read it too. Every refused
        variable is named in one error so a single restart fixes all of them;
        the values themselves are never included.
        """
        if not self.is_production:
            return self
        refused: list[str] = []
        for field, env in _PRODUCTION_SECRET_FIELDS.items():
            value = str(getattr(self, field)).strip()
            is_placeholder = is_placeholder_secret(value)
            too_short = (
                field not in _PRODUCTION_SECRET_LENGTH_EXEMPT
                and len(value) < _PRODUCTION_SECRET_MIN_LEN
            )
            if is_placeholder or too_short:
                refused.append(env)
        if refused:
            raise ValueError(
                "ENVIRONMENT=production refuses development-default or short secrets: "
                f"{', '.join(refused)}. Set each to a private value "
                f"(openssl rand -hex 32; the keys need at least {_PRODUCTION_SECRET_MIN_LEN} "
                "characters) and restart. Replacing a key that is already private "
                "has side effects (stored provider keys, known devices, the "
                "secret-store audit chain): read 'Production secrets' in "
                "docs/deployment.md first."
            )
        return self

    @model_validator(mode="after")
    def _check_previous_api_key_secrets(self) -> "Settings":
        """Warn about ``API_KEY_SECRET_PREVIOUS`` entries; never refuse them (#2394).

        An entry equal to ``API_KEY_SECRET`` is ignored with a warning. A
        current key with a comma or surrounding blanks warns too: the list
        splits and strips its entries, so at the next rotation that key has to
        be listed as its derived Fernet key. Under ENVIRONMENT=production a
        previous key that is a shipped placeholder or shorter than the guard's
        minimum only warns: moving the stored values off a weak key is what the
        list is for. Counts only, never a value.
        """
        current = self.api_key_secret
        if "," in current or current != current.strip():
            logger.warning(
                "API_KEY_SECRET contains a comma or surrounding blanks, so it cannot be "
                "listed verbatim in API_KEY_SECRET_PREVIOUS when it is rotated: list its "
                "derived Fernet key instead (python -m src.cli.rekey_encrypted_secrets "
                "--derive-fernet-key; docs/deployment.md, 'Rotating API_KEY_SECRET')."
            )
        entries = {part.strip() for part in self.api_key_secret_previous.split(",")} - {""}
        if current in entries:
            logger.warning("API_KEY_SECRET_PREVIOUS repeats API_KEY_SECRET; that entry is ignored.")
        if not self.is_production:
            return self
        weak = sum(
            1
            for key in self.api_key_secret_previous_keys
            if is_placeholder_secret(key) or len(key) < _PRODUCTION_SECRET_MIN_LEN
        )
        if weak:
            logger.warning(
                "API_KEY_SECRET_PREVIOUS holds %d development-default or short key(s): "
                "values still under them are readable by anyone who has them. Re-encrypt "
                "them with python -m src.cli.rekey_encrypted_secrets --apply and remove "
                "API_KEY_SECRET_PREVIOUS (docs/deployment.md, 'Rotating API_KEY_SECRET').",
                weak,
            )
        return self

    # Session
    session_ttl_seconds: int = Field(
        default=7 * 24 * 60 * 60, description="Session TTL (default: 7 days)"
    )

    # Redis connection pool (Issue #1556). The singleton ``db.redis`` client uses
    # a BlockingConnectionPool: when every connection is checked out a caller
    # waits up to ``redis_pool_timeout_seconds`` instead of getting "Too many
    # connections" at once. Every quota / rate-limit path treats a RedisError
    # as "Redis down" and fails open, so with the old non-blocking pool a burst
    # of >max_connections concurrent requests silently skipped the counters.
    # The timeout is deliberately short: the request is holding an event-loop
    # slot while it waits, and the fail-open branch is the backstop past it.
    redis_max_connections: int = Field(
        default=50,
        ge=1,
        description="Max pooled connections for the singleton Redis client, per worker (Issue #1556)",
    )
    redis_pool_timeout_seconds: float = Field(
        default=2.0,
        gt=0,
        description="Seconds a caller waits for a free pooled Redis connection (Issue #1556)",
    )

    # Per-account request limits of the REST API (``services.request_limits``) and of
    # the MCP endpoint of an additional host profile (``mcp_server.profile_limits``).
    request_limits_mode: Literal["enforce", "report"] = Field(
        default="enforce",
        description=(
            "Per-account per-minute limits and daily quotas of the REST API, and the "
            "request limits of the MCP endpoint of an additional host profile: enforce "
            "(default) answers 429 over a limit; report counts the same way, logs "
            "request_limit_would_refuse and refuses nothing"
        ),
    )

    # PostgreSQL connection pool (Issue #1980). Both ``db.base`` engines — the
    # async application engine and the sync OAuth2 engine — use these values,
    # so one process can hold up to ``2 * (db_pool_size + db_max_overflow)``
    # connections. A request waits up to ``db_pool_timeout`` seconds for a
    # free connection; past it SQLAlchemy raises ``TimeoutError`` and the API
    # answers 503 DB-002 with ``details.reason="pool_exhausted"``. The bounds
    # forbid a pool_size of 0 and a max_overflow of -1, which SQLAlchemy reads
    # as "unlimited", and a zero timeout: the async pool's timed checkout is
    # ``asyncio.wait_for(queue.get(), timeout)``, which at 0 cancels before it
    # can take an idle connection, so every checkout would read as exhausted.
    # Fail-fast deployments use a small positive value (e.g. 1). In-process
    # fan-out (``services/analysis/labeler.py`` holds up to 8 connections at
    # once) assumes at least the former fixed 15; ``db.base`` warns below it.
    db_pool_size: int = Field(
        default=5,
        ge=1,
        description="Persistent pooled PostgreSQL connections per engine (Issue #1980)",
    )
    db_max_overflow: int = Field(
        default=10,
        ge=0,
        description="Extra PostgreSQL connections per engine beyond db_pool_size (Issue #1980)",
    )
    db_pool_timeout: float = Field(
        default=30.0,
        gt=0,
        description="Seconds a request waits for a free pooled PostgreSQL connection (Issue #1980)",
    )
    db_null_pool: bool = Field(
        default=False,
        description=(
            "Open a fresh PostgreSQL connection per checkout instead of pooling "
            "(SQLAlchemy NullPool) on both engines (#1988). For test processes "
            "that run several event loops against one engine; asyncpg "
            "connections are bound to the loop that opened them. Never set it "
            "in a deployment. DB_POOL_* are still validated but no engine reads them."
        ),
    )

    @model_validator(mode="after")
    def _db_pool_leaves_a_request_connection(self) -> "Settings":
        """Refuse a pool the scheduler leader would fill on its own (#1980).

        The leader holds one pooled connection for the process lifetime, so a
        pool of exactly one connection (``DB_POOL_SIZE=1``, ``DB_MAX_OVERFLOW=0``)
        would leave requests and ``/readiness`` waiting on it forever once this
        process becomes leader.
        """
        if self.db_pool_size + self.db_max_overflow < 2:
            raise ValueError(
                "DB_POOL_SIZE + DB_MAX_OVERFLOW must be at least 2: the scheduler "
                "leader keeps one pooled connection, requests need another"
            )
        return self

    # API Settings
    api_host: str = Field(default="127.0.0.1", description="API host")
    api_port: int = Field(default=8080, description="API port")
    cors_origins: str = Field(
        default="http://localhost:3000,http://localhost:8080",
        description="CORS allowed origins (comma-separated)",
    )

    @property
    def cors_origins_list(self) -> list[str]:
        """Parse CORS origins from comma-separated string to list."""
        return [origin.strip() for origin in self.cors_origins.split(",")]

    frontend_url: str = Field(
        default="http://localhost:3000",
        description=(
            "Frontend application base URL. Used to compose user-facing "
            "links in transactional email content (e.g. the erasure "
            "confirmation link delivered to OAuth users in Issue #469). "
            "Set FRONTEND_URL to the deployed origin in production. The "
            "field is plain ``str`` rather than ``HttpUrl`` to match the "
            "readers of the process environment "
            "(``utils.public_base_url.frontend_base_url``, e.g. in "
            "``api/routes/auth.py``) and avoid f-string serialization "
            "differences — those call sites do not read this field."
        ),
    )

    webauthn_rp_id: str | None = Field(
        default=None, description="Passkey RP ID (UI host by default)"
    )
    webauthn_rp_name: str = Field(default="Kagura Memory Cloud", min_length=1)
    webauthn_origins: str | None = Field(
        default=None, description="Comma-separated trusted UI origins; defaults to FRONTEND_URL"
    )

    # Logging
    log_level: str = Field(default="INFO", description="Log level")
    log_colorize: bool = Field(default=True, description="Enable colored logs")

    # Qdrant Security (Issue #273 Security Review)
    qdrant_api_key: str = Field(
        default="", description="Qdrant API key (REQUIRED in production, empty for local dev)"
    )

    # #2112: compressed Qdrant responses are streamed chunked, and at some
    # sizes the chunk terminator waits ~40 ms on Nagle + delayed ACK. Off by
    # default (the client asks for identity); turn it on only for a Qdrant
    # reached across a slow link, where the bytes cost more than the stall.
    qdrant_http_compression: bool = Field(
        default=False,
        description=(
            "Let Qdrant compress REST responses. Off (default): the client asks for "
            "uncompressed responses, which avoids a ~40 ms stall on a local network."
        ),
    )

    # Dense vector storage layout (#1990). Both default to the historical
    # behaviour (fp32, RAM-resident). "int8" turns on Qdrant scalar
    # quantization for the ``dense`` named vector (about a quarter of the fp32
    # footprint; searches rescore the candidates with the originals), and
    # ``qdrant_dense_on_disk`` moves the fp32 originals to mmap so only the
    # int8 copy and the HNSW graph stay in RAM. Applied to every
    # ``kagura_memories*`` collection at startup and on creation, idempotently.
    qdrant_dense_quantization: Literal["none", "int8"] = Field(
        default="none",
        description=(
            "Scalar quantization of the dense vector: 'none' (fp32, default) or 'int8' "
            "(quantized copy in RAM, rescored against the originals)."
        ),
    )
    qdrant_dense_on_disk: bool = Field(
        default=False,
        description=(
            "Store the fp32 dense vectors on disk (mmap) instead of RAM. Combine with "
            "qdrant_dense_quantization=int8 so searches read the int8 copy from RAM."
        ),
    )

    @field_validator("qdrant_dense_quantization", mode="before")
    @classmethod
    def _normalize_dense_quantization(cls, v: object) -> object:
        """Trim and lower-case the value; the ``Literal`` does the refusing.

        ``INT8``, ``int8 `` or an empty passthrough (``${QDRANT_DENSE_QUANTIZATION}``
        with the variable unset) from a compose file must not keep the API from
        booting over a storage-layout knob.
        """
        if isinstance(v, str):
            return v.strip().lower() or "none"
        return v

    # Vector backend selection ("Kagura Lite" — embedded LanceDB backend).
    # Default "qdrant" preserves the server behavior exactly. "lance" routes
    # all vector ops through the in-process LanceDB store (db/lance_store.py),
    # intended for single-process self-hosted / CLI / desktop deployments.
    vector_backend: str = Field(
        default="qdrant",
        validation_alias=AliasChoices("KAGURA_VECTOR_BACKEND", "VECTOR_BACKEND"),
        description="Vector store backend: 'qdrant' (default, server) or 'lance' (embedded).",
    )
    lance_db_path: str = Field(
        default="./data/kagura.lance",
        validation_alias=AliasChoices("KAGURA_LANCE_DB_PATH", "LANCE_DB_PATH"),
        description="Filesystem path for the embedded LanceDB store (vector_backend=lance).",
    )

    # Embedding Configuration
    embedding_provider: str = Field(
        default="openai",
        description="Embedding model provider (openai/cohere/huggingface/self_hosted)",
    )

    @field_validator("embedding_provider", mode="before")
    @classmethod
    def _coerce_legacy_ollama_embedding_provider(cls, v: object) -> object:
        """Coerce the retired EMBEDDING_PROVIDER=ollama value to 'self_hosted' (#1160).

        The provider key was renamed ollama → self_hosted in a clean cutover,
        but .env.example documented 'ollama' as valid for many releases. Left
        verbatim, ``provider == "self_hosted"`` gates all miss and embedding
        traffic silently routes into the OpenAI client path (500 without a key,
        or wrong-model calls to api.openai.com with a platform key). Coerce with
        a boot warning instead of accepting the broken value (mirrors
        ``_warn_legacy_ollama_env`` for OLLAMA_BASE_URL).
        """
        if isinstance(v, str) and v.strip().lower() == "ollama":
            import warnings

            warnings.warn(
                "EMBEDDING_PROVIDER=ollama is retired (renamed to 'self_hosted' "
                "in #1160); coercing to 'self_hosted'. Update your env.",
                stacklevel=2,
            )
            return "self_hosted"
        return v

    embedding_model: str = Field(
        default="text-embedding-3-small", description="Embedding model name"
    )
    embedding_dimensions: int = Field(default=512, description="Embedding vector dimensions")
    # #1517: which registry models THIS deployment offers. Comma-separated;
    # empty (the default) means the whole registry, i.e. unchanged behaviour.
    # Set it when the deployment cannot actually serve every registry entry —
    # e.g. a self-hosted embedding endpoint, where the OpenAI models only
    # resolve for a workspace with its own BYOK key.
    embedding_model_allowlist: str = Field(
        default="",
        description=(
            "Issue #1517: comma-separated embedding models this deployment "
            "offers. Empty = the whole EMBEDDING_MODEL_REGISTRY."
        ),
    )
    # Issue #1030: when True, a workspace whose plan lacks the
    # ``managed_embeddings`` capability (Free / S) is DENIED the platform
    # ``OPENAI_API_KEY`` embedding fallback — it must supply a BYOK key or use a
    # self-hosted (self_hosted) model. Paid tiers (basic/pro) are unaffected: they keep
    # embedding on the platform key, bounded by the #709/#1033 spend cap.
    # Default False preserves the pre-#1030 behavior (env fallback for all tiers,
    # Free bounded only by the #708 drain-attack cap) so OSS / dev / self-host
    # deployments are unchanged; managed-SaaS flips this on once a dedicated
    # platform embedding credential is provisioned.
    # #3034: background embedding tasks (one per written memory) that run at
    # once per API process; the rest wait for a slot with their rows pending,
    # and the sweep takes a row that waits past its 10 s threshold. Each run
    # holds a pooled connection for its whole duration. Besides them a process
    # holds: on the scheduler leader, the leader's own connection and, while
    # the sweep runs, its session plus the run it does; anywhere, one run per
    # session rollback in flight. At the defaults (pool 5 + overflow 10) that
    # is at most 4 + 4 = 8 of 15 on the leader with one rollback in flight:
    # request handlers may run on overflow connections there, and the
    # overflow is their headroom. Scheduled jobs on the leader (the resource
    # indexer's drain, Sleep) hold a session of their own in addition while
    # they run. Raise DB_POOL_SIZE / DB_MAX_OVERFLOW together with this value;
    # a pool smaller than the default needs it below their sum.
    embedding_task_concurrency: int = Field(
        default=4,
        ge=1,
        description=(
            "Background embedding tasks one API process runs at once (#3034); "
            "more wait for a slot. Each run holds a pooled database connection."
        ),
    )
    embedding_platform_fallback_requires_managed_plan: bool = Field(
        default=False,
        description=(
            "Issue #1030: deny the platform OPENAI_API_KEY embedding fallback to "
            "plans without managed_embeddings (Free). Paid tiers keep platform "
            "embeddings (capped). Default False = pre-#1030 behavior."
        ),
    )

    # Issue #886: hard cap on the deterministic always-load (load_pinned) set.
    # always-load memories are injected into the agent's context every turn, so
    # the cap is a safety valve against runaway pinning. When the pinned set
    # exceeds it, the read is bounded and the response flags truncated=true with
    # the true total_available (never silently dropped).
    pinned_load_cap: int = Field(
        default=100,
        description="Max memories returned by the deterministic always-load path (#886)",
    )

    # Tool guardrails: cap on the tool-triggered lane of load_guardrails. Kept
    # separate from pinned_load_cap so a large pinned set can never crowd the
    # guardrail list out of a capped response; the client hook keeps every
    # served pattern in its cache and evaluates all of them per tool call.
    guardrail_load_cap: int = Field(
        default=50,
        description="Max tool-triggered memories returned by load_guardrails",
    )

    # #2334: load_guardrails' index lane. A context with at most this many
    # live trusted memories gets every one of them as an 80-character pointer
    # row, so a session-start hook shows what is stored before the agent
    # searches; above it the lane is null. 0 turns the lane off.
    session_index_max_memories: int = Field(
        default=60,
        ge=0,
        le=1000,
        description="Max live memories for which load_guardrails returns the whole index (0 = off)",
    )

    # #1621: hookless clients (ChatGPT web, Claude Desktop / Chat, Codex cloud)
    # receive a digest of the tool-triggered lane in the MCP server
    # ``instructions`` when the endpoint URL (``?guardrails=<context_id>``) or
    # an agent-bound key's default binding selects a context. The flag covers
    # the ``instructions`` lane only; ``get_context_info.guardrails`` and the
    # export route stay served. The budget bounds the one DB read on
    # ``initialize`` / ``server/discover``; on expiry the base text is served.
    mcp_guardrail_digest_enabled: bool = Field(
        default=True,
        description=(
            "Serve a guardrail digest in MCP server instructions "
            "(?guardrails=<context_id> or an agent default binding)"
        ),
    )
    mcp_guardrail_digest_timeout_ms: int = Field(
        default=500,
        description=(
            "Budget for the digest read on initialize / server/discover; "
            "on expiry the base instructions are served"
        ),
    )
    # Opt-in: with neither ``?guardrails=`` nor an agent binding, a user
    # credential's handshake carries the digest of the context its own last
    # tool call touched (one narrow usage_stats read; a fresh account's sole
    # context; bounded, fail-open). A connector's shared key never gets it. Off (the default)
    # keeps the static, DB-free, publicly cacheable base text for every
    # unselected user credential — the Directory position in
    # docs/remote-mcp-directory-scope.md; a deployment that wants its users'
    # guardrails pushed at connect turns it on.
    mcp_guardrail_digest_last_used_fallback: bool = Field(
        default=False,
        description=(
            "With no ?guardrails= and no agent binding, serve a user credential "
            "the digest of the context it used last (off: the static base text)"
        ),
    )

    # #2002: the shape a recall without ``verbosity`` returns. "compact" is the
    # product default; "full" is a flag-day escape for a deployment whose
    # third-party clients still read tags / context_summary from every recall.
    # An explicit ``verbosity`` argument always wins.
    mcp_recall_default_verbosity: Literal["compact", "full"] = Field(
        default="compact",
        description="recall result shape when the caller omits verbosity",
    )

    # #2140: how many of the top results carry content when an MCP recall
    # omits ``full`` (#2124's tool default, 3). Still a *default*: only trusted
    # rows get content, as with the built-in one. An explicit ``full`` wins.
    # An out-of-range value refuses to boot, like a bad verbosity. REST is
    # unaffected (its default stays 0). A high value costs content building on
    # every argument-less recall, much of it dropped again by max_chars.
    mcp_recall_default_full: int = Field(
        default=RECALL_DEFAULT_FULL,
        ge=0,
        le=RECALL_MAX_FULL,
        description="recall top results carrying content when the caller omits full",
    )

    # #2754: an optional ``hint`` on a single-context, non-degraded recall that
    # names ``list(filters={"tags": [...]})`` when the candidate pool recall
    # already holds has more memories with a page row's tag than the page shows.
    # Counted over that pool only (no extra query). Off: the reply is unchanged.
    recall_list_hint_enabled: bool = Field(
        default=False,
        description="recall may add a hint naming list() for a tag the page under-shows",
    )

    # #3023: the association learning pass a recall runs after its search
    # (co-recalled memories get their ``origin='hebbian'`` edge created or
    # strengthened). Off by default: nothing in the default recall path reads
    # those edges. Promotion and access counters at recall, seeding at write
    # time, decay/prune, explore and Sleep do not depend on it.
    recall_association_learning_enabled: bool = Field(
        default=False,
        description="recall strengthens associations between memories it returns together",
    )

    # #1740: MCP Streamable HTTP spec alignment. ``/mcp`` answers a request
    # whose ``Origin`` header is present and not allow-listed with 403 (the
    # spec's DNS-rebinding defence). The allow-list is ``CORS_ORIGINS``, the
    # ``FRONTEND_URL`` origin and this setting; a request without ``Origin``
    # (server-side clients) is served.
    mcp_allowed_origins: str = Field(
        default="",
        description=(
            "Extra browser origins allowed to call /mcp (comma-separated), on top "
            "of CORS_ORIGINS and the FRONTEND_URL origin"
        ),
    )
    # A 2026-07-28 (stateless) request must mirror its protocol version, method
    # and tool name into the MCP-Protocol-Version / Mcp-Method / Mcp-Name
    # headers. ``false`` serves a request that omits one (and logs it); a
    # header that contradicts the body is rejected either way.
    mcp_require_mirrored_headers: bool = Field(
        default=True,
        description=(
            "Reject a 2026-07-28 MCP request that omits a mirrored "
            "MCP-Protocol-Version / Mcp-Method / Mcp-Name header (400, -32020)"
        ),
    )

    # #2675: anonymous read-only public MCP endpoints at /mcp/public/{id}.
    # Off by default: every /mcp/public/* request answers 404 and the owner
    # routes report ``serving: false``. The two limits are Redis minute
    # buckets for tools/call (per endpoint, all callers together; per
    # session id on the session era); tools/call is refused while Redis
    # cannot be read.
    mcp_public_endpoints_enabled: bool = Field(
        default=False,
        description="Serve published anonymous read-only MCP endpoints at /mcp/public/{id}",
    )
    mcp_public_rate_limit_per_minute: int = Field(
        default=120,
        ge=1,
        description="tools/call per public MCP endpoint per minute (all anonymous callers)",
    )
    mcp_public_session_rate_limit_per_minute: int = Field(
        default=30,
        ge=1,
        description="tools/call per public MCP session per minute",
    )
    # #2805: the workspace-wide seven-day budget of anonymous public calls
    # (docs/public-usage-budget.md). Off by default; on, every admitted public
    # tools/call (and an anonymous REST search of a context with a live
    # publication) is charged to the workspace's stored budget period
    # before it runs, and refused once the period's calls are used. The count
    # is never 0 ("unlimited" is the switch being off).
    mcp_public_usage_budget_enabled: bool = Field(
        default=False,
        description="Enforce the workspace-wide seven-day budget of anonymous public calls",
    )
    mcp_public_usage_budget_calls: int = Field(
        default=25000,
        ge=1,
        le=1_000_000_000,
        description=(
            "Public tools/call per workspace per seven-day period, all its public endpoints together"
        ),
    )
    # #2678: durable usage events of the public endpoint (one row per completed
    # tools/call). A per-process bounded queue feeds a background writer, so a
    # public call never waits on the database; lost events are recorded as gap
    # rows. Session details (a daily session HMAC and the client's
    # self-declared family) are off by default.
    mcp_public_telemetry_enabled: bool = Field(
        default=True,
        description="Persist public MCP usage events (the log line is written either way)",
    )
    mcp_public_telemetry_queue_size: int = Field(
        default=2000,
        ge=100,
        le=100_000,
        description="Usage events held in memory per process before new ones are dropped",
    )
    mcp_public_telemetry_flush_interval_seconds: float = Field(
        default=1.0,
        ge=0.1,
        le=30.0,
        description="Longest wait before a batch of usage events is written",
    )
    mcp_public_telemetry_write_timeout_seconds: float = Field(
        default=5.0,
        ge=0.5,
        le=60.0,
        description="Time budget of one usage event batch write",
    )
    mcp_public_telemetry_retention_days: int = Field(
        default=90,
        ge=1,
        le=3650,
        description="Days public MCP usage events are kept",
    )
    mcp_public_telemetry_session_details_enabled: bool = Field(
        default=False,
        description="Record a daily session HMAC and the unverified client family",
    )
    # #3035: REST public searches made with an API key bound to a published
    # context, recorded in the same usage events (route `rest`, caller
    # `bound_key`), plus the daily visitors such a key reports in the
    # Kagura-Visitor header. Off by default; needs MCP_PUBLIC_TELEMETRY_ENABLED
    # and a running usage writer. Anonymous REST searches are never recorded.
    # Turn it on only behind a proxy that drops Kagura-Visitor from its logs.
    public_search_telemetry_enabled: bool = Field(
        default=False,
        description=(
            "Record REST public searches made with a key bound to a published context in "
            "the public usage events and count the daily visitors such a key reports "
            "(Kagura-Visitor); needs MCP_PUBLIC_TELEMETRY_ENABLED"
        ),
    )

    # #2809: verified custom domains of public MCP endpoints
    # (docs/public-mcp-domains.md). Off by default: no statement runs on
    # ``public_mcp_domains``, the owner routes and the permission endpoint
    # answer 404, and the application applies no Host rule. On: a request
    # whose Host is neither an application host nor an internal shape is
    # served only as an alias on ``/mcp`` (everything else 404). The routing
    # target is the name customers point their host at. APP_HOSTS adds names
    # the API is reached under (``name`` = that host, ``.name`` = that host and
    # every name under it); RESERVED_SUFFIXES are never claimable and refused
    # on the request path from the first request after a restart.
    mcp_public_domains_enabled: bool = Field(
        default=False,
        description="Serve verified custom domains as aliases of public MCP endpoints",
    )
    mcp_public_domains_authority: Literal["entitlement", "operator"] = Field(
        default="entitlement",
        description=(
            "Who grants the custom-domain right: the published paid integration license "
            "(entitlement) or every canonical workspace owner (operator)"
        ),
    )
    mcp_public_domains_routing_target: str = Field(
        default="",
        description="Host name customers point their custom domain at (CNAME target)",
    )
    mcp_public_domains_app_hosts: str = Field(
        default="",
        description=(
            "Extra host names the application is reached under (comma-separated; "
            "a leading dot covers the name and every name under it)"
        ),
    )
    mcp_public_domains_reserved_suffixes: str = Field(
        default="",
        description="Host names never claimable as custom domains, nor any name under them",
    )
    mcp_public_domains_reassign_cooldown_hours: int = Field(
        default=168,
        ge=0,
        le=2160,
        description="Hours a released custom domain stays closed to other workspaces",
    )
    mcp_public_domains_max_per_workspace: int = Field(
        default=3,
        ge=1,
        le=50,
        description="Custom domains (pending, active or suspended) per workspace",
    )
    # #2979: a zone of the operator's own (``*.<zone>`` routes to the TLS
    # proxy). Set: every claim also gets a row-specific CNAME target
    # ``<label>.<zone>``, and a CNAME of the name to it proves control as the
    # TXT record does; names in the zone are reserved. Empty: off.
    mcp_public_domains_cname_proof_zone: str = Field(
        default="",
        description=(
            "Zone of the row-specific CNAME targets that prove control of a custom "
            "domain (empty: TXT proof only)"
        ),
    )
    # #2941: the bearer credential of the certificate operator's reporter
    # (PUT /internal/public-mcp-domains/tls-observation) and of the edge agent's
    # claims list (GET /internal/public-mcp-domains/claims, #2993). Empty: reports are
    # refused (404) and none is shown. Use: openssl rand -hex 32.
    mcp_public_domains_tls_reporter_token: str = Field(
        default="",
        repr=False,
        description=(
            "Bearer credential of the edge certificate reporter; empty refuses every "
            "report and shows none"
        ),
    )

    @model_validator(mode="after")
    def _check_tls_reporter_token(self) -> "Settings":
        """Guard the reporter's credential like a service credential (#2941).

        A value with a blank could never be presented as the bearer, so it
        refuses start-up everywhere. Under ENVIRONMENT=production a set value
        must be a private value of at least the secret guard's minimum length
        and its own: not the system-admin service credential (current or a
        previous one), nor the billing or worker service token. Only the
        variable is named, never the value.
        """
        token = self.mcp_public_domains_tls_reporter_token
        if not token:
            return self
        if any(ch.isspace() for ch in token):
            raise ValueError(
                "MCP_PUBLIC_DOMAINS_TLS_REPORTER_TOKEN must not contain blanks: use "
                "openssl rand -hex 32."
            )
        if not self.is_production:
            return self
        others = {
            self.system_admin_service_token,
            *(part.strip() for part in self.system_admin_service_token_previous.split(",")),
            self.billing_service_token,
            self.worker_service_token,
        } - {""}
        if (
            is_placeholder_secret(token)
            or len(token) < _PRODUCTION_SECRET_MIN_LEN
            or token in others
        ):
            raise ValueError(
                "ENVIRONMENT=production refuses MCP_PUBLIC_DOMAINS_TLS_REPORTER_TOKEN unless "
                f"it is a private value of at least {_PRODUCTION_SECRET_MIN_LEN} characters "
                "that no other service credential uses (openssl rand -hex 32)."
            )
        return self

    @field_validator("mcp_public_domains_authority", mode="before")
    @classmethod
    def _trim_public_domains_authority(cls, value: Any) -> Any:
        """Trim and lower-case the value; the ``Literal`` does the refusing."""
        return value.strip().lower() if isinstance(value, str) else value

    @field_validator("mcp_public_domains_routing_target")
    @classmethod
    def _check_public_domains_routing_target(cls, value: str) -> str:
        """Empty, or a host name outside the special-use suffixes (normalised)."""
        if not value.strip():
            return ""
        name = normalize_hostname(value)
        if name is None or is_reserved_special_use(name):
            raise ValueError(
                "MCP_PUBLIC_DOMAINS_ROUTING_TARGET must be a DNS host name (no scheme, "
                "port or wildcard) outside the special-use suffixes"
            )
        return name

    @field_validator("mcp_public_domains_app_hosts")
    @classmethod
    def _check_public_domains_app_hosts(cls, value: str) -> str:
        """Every entry a host name, optionally with a leading dot (normalised)."""
        entries: list[str] = []
        for raw in value.split(","):
            entry = raw.strip()
            if not entry:
                continue
            zone = entry.startswith(".")
            name = normalize_hostname(entry[1:] if zone else entry)
            if name is None:
                raise ValueError(
                    "MCP_PUBLIC_DOMAINS_APP_HOSTS entries must be host names, "
                    "optionally with a leading dot"
                )
            entries.append(f".{name}" if zone else name)
        return ",".join(entries)

    @field_validator("mcp_public_domains_reserved_suffixes")
    @classmethod
    def _check_public_domains_reserved_suffixes(cls, value: str) -> str:
        """Every entry a host name (normalised)."""
        entries: list[str] = []
        for raw in value.split(","):
            entry = raw.strip()
            if not entry:
                continue
            name = normalize_hostname(entry)
            if name is None:
                raise ValueError("MCP_PUBLIC_DOMAINS_RESERVED_SUFFIXES entries must be host names")
            entries.append(name)
        return ",".join(entries)

    @field_validator("mcp_public_domains_cname_proof_zone")
    @classmethod
    def _check_public_domains_cname_proof_zone(cls, value: str) -> str:
        """Empty, or a host name outside the special-use suffixes (normalised)
        of at most ``CNAME_PROOF_ZONE_MAX_LENGTH`` characters, so that the
        row's ``<label>.<zone>`` stays a valid host name."""
        if not value.strip():
            return ""
        name = normalize_hostname(value)
        if name is None or is_reserved_special_use(name) or len(name) > CNAME_PROOF_ZONE_MAX_LENGTH:
            raise ValueError(
                "MCP_PUBLIC_DOMAINS_CNAME_PROOF_ZONE must be a DNS host name (no scheme, "
                f"port or wildcard) of at most {CNAME_PROOF_ZONE_MAX_LENGTH} characters "
                "outside the special-use suffixes"
            )
        return name

    def _application_host_names(self) -> list[str]:
        """The hosts of the application URLs and ``MCP_PUBLIC_DOMAINS_APP_HOSTS``.

        Normal form; a zone entry (``.name``) is returned without its dot.
        """
        hosts: list[str] = []
        for url in (
            self.frontend_url,
            os.environ.get("API_URL", ""),
            self.oidc_issuer,
            self.kmc_mcp_url,
        ):
            url = (url or "").strip()
            if not url:
                continue
            try:
                host = urlparse(url if "://" in url else f"//{url}").hostname
            except ValueError:
                continue
            name = normalize_hostname(host) if host else None
            if name is not None:
                hosts.append(name)
        hosts.extend(
            entry.lstrip(".") for entry in self.mcp_public_domains_app_hosts.split(",") if entry
        )
        return hosts

    @model_validator(mode="after")
    def _cname_proof_zone_outside_the_application(self) -> "Settings":
        """The CNAME proof zone is not an application host nor under one.

        Names in the zone are reserved; one that were also an application
        host would reach the application. Only the variable is named.
        """
        zone = self.mcp_public_domains_cname_proof_zone
        if not zone:
            return self
        hosts = self._application_host_names()
        if any(zone == host or zone.endswith("." + host) for host in hosts):
            raise ValueError(
                "MCP_PUBLIC_DOMAINS_CNAME_PROOF_ZONE must not be an application host "
                "(FRONTEND_URL, API_URL, OIDC_ISSUER, KMC_MCP_URL, "
                "MCP_PUBLIC_DOMAINS_APP_HOSTS) or a name under one"
            )
        return self

    @model_validator(mode="after")
    def _enabled_host_profiles_only_outside_production(self) -> "Settings":
        """#3421: refuse an enabled ``HOST_PROFILES`` entry, or warn about it.

        Reading the list refuses. The warning carries the number of enabled
        entries and the environment, which is one of two words here; no name.
        """
        enabled = sum(profile.enabled for profile in self.host_profile_list)
        if enabled:
            logger.warning(
                "HOST_PROFILES: %d additional host profile(s) enabled, ENVIRONMENT=%s. For test "
                "deployments only (docs/deployment.md, 'Trying a host profile outside "
                "production').",
                enabled,
                self.environment.strip().lower(),
            )
        return self

    @model_validator(mode="after")
    def _host_profiles_beside_the_names_in_use(self) -> "Settings":
        """#3355: no ``HOST_PROFILES`` host is a name the deployment already uses.

        Refused: a host equal to or under an application host, the routing
        target of custom domains, their CNAME proof zone, or a reserved
        suffix. The message names the entry and the variables, never a value.
        """
        profiles = self.host_profile_list
        if not profiles:
            return self
        taken = self._application_host_names()
        for value in (
            self.mcp_public_domains_routing_target,
            self.mcp_public_domains_cname_proof_zone,
            self.mcp_public_domains_reserved_suffixes,
        ):
            taken.extend(entry for entry in value.split(",") if entry)
        for position, profile in enumerate(profiles, start=1):
            for host in profile.hosts:
                if any(host == name or host.endswith("." + name) for name in taken):
                    raise entry_error(
                        position,
                        "has a 'hosts' item that is, or is under, an application host "
                        "(FRONTEND_URL, API_URL, OIDC_ISSUER, KMC_MCP_URL, "
                        "MCP_PUBLIC_DOMAINS_APP_HOSTS), MCP_PUBLIC_DOMAINS_ROUTING_TARGET, "
                        "MCP_PUBLIC_DOMAINS_CNAME_PROOF_ZONE or an entry of "
                        "MCP_PUBLIC_DOMAINS_RESERVED_SUFFIXES",
                    )
        return self

    @model_validator(mode="after")
    def _deployment_clients_name_configured_profiles(self) -> "Settings":
        """#3406: the ``host_profile`` of an ``OAUTH_DEPLOYMENT_CLIENTS`` entry is configured.

        ``default``, or the id of a ``HOST_PROFILES`` entry (listed or enabled).
        The message names the entry and the key, never a value.
        """
        clients = self.oauth_deployment_client_list
        if not clients:
            return self
        known = {DEFAULT_PROFILE_ID, *(profile.id for profile in self.host_profile_list)}
        for position, client in enumerate(clients, start=1):
            if client.host_profile not in known:
                raise client_entry_error(
                    position,
                    "has a 'host_profile' that no HOST_PROFILES entry has (the id of an "
                    "entry or 'default' is required)",
                )
        return self

    @model_validator(mode="after")
    def _profile_google_clients_are_their_own(self) -> "Settings":
        """A ``HOST_PROFILE_GOOGLE_CLIENTS`` entry names a configured profile and a client of its own.

        The message names the entry and the key, never a value.
        """
        clients = self.host_profile_google_client_list
        if not clients:
            return self
        known = {profile.id for profile in self.host_profile_list}
        for position, client in enumerate(clients, start=1):
            if client.host_profile not in known:
                raise google_client_error(
                    position, "has a 'host_profile' that no HOST_PROFILES entry has"
                )
            if client.client_id == self.google_client_id.strip():
                raise google_client_error(
                    position,
                    "has the 'client_id' of GOOGLE_CLIENT_ID (a client of its own is required)",
                )
        return self

    @model_validator(mode="after")
    def _surface_audience_clients_need_the_audience(self) -> "Settings":
        """#3360: a listed client needs an API+MCP audience to be bound to.

        Asks the function the grants ask, so both read the process environment.
        An empty list checks nothing. The message holds no value.
        """
        if not self.oauth_surface_audience_client_ids:
            return self
        from auth.mcp_resource import (
            assignable_surface_audience,
            assignable_surface_audience_is_built_from,
        )

        if assignable_surface_audience() is None:
            raise ValueError(
                "OAUTH_SURFACE_AUDIENCE_CLIENTS needs an audience for the REST API and the "
                "MCP endpoint together, and none can be derived: MCP_BASE_PATH covers it, or "
                "FRONTEND_URL in the process environment is not an absolute URL"
            )
        if not assignable_surface_audience_is_built_from(self.frontend_url):
            # The grants read the process environment. A base URL that is only
            # in the settings env file would leave tokens bound to another
            # origin for good, so the two readers have to agree.
            raise ValueError(
                "OAUTH_SURFACE_AUDIENCE_CLIENTS needs FRONTEND_URL set in the process "
                "environment: the audience is built from it, and a value that is only "
                "in the settings env file is not read"
            )
        return self

    @model_validator(mode="after")
    def _public_domains_need_a_routing_target(self) -> "Settings":
        """Switching custom domains on needs the name customers point at."""
        if self.mcp_public_domains_enabled and not self.mcp_public_domains_routing_target:
            raise ValueError(
                "MCP_PUBLIC_DOMAINS_ENABLED=true needs MCP_PUBLIC_DOMAINS_ROUTING_TARGET"
            )
        return self

    deployment_id: str = Field(
        default="default",
        pattern=r"^[a-z0-9][a-z0-9._-]{0,63}$",
        description="This deployment's identity in observability exports",
    )

    # #2679: the internal observability API (/api/v1/observability/*) a
    # self-hosted dashboard reads with a scoped observation credential. Off by
    # default: every observability route answers 404 before any header is
    # read. Credentials can be issued while it is off.
    observability_api_enabled: bool = Field(
        default=False,
        description="Serve the read-only observability API under /api/v1/observability",
    )
    observability_api_allowed_cidrs: str = Field(
        default="",
        description=(
            "Comma-separated CIDR ranges whose client addresses may call the "
            "observability API; any other address gets 404. Empty allows every "
            "address (the credential is still required). The address is "
            "request.client.host — behind a reverse proxy, set "
            "FORWARDED_ALLOW_IPS so it is the caller's, and restrict at the proxy too."
        ),
    )
    observability_api_rate_limit_per_minute: int = Field(
        default=600,
        ge=1,
        description="Observability API requests per credential per minute",
    )
    observability_ingestion_seal_seconds: int = Field(
        default=120,
        ge=10,
        le=3600,
        description=(
            "Ingestion events younger than this are not yet published by "
            "GET /api/v1/observability/ingestion-events (the time seal)"
        ),
    )

    @field_validator("observability_api_allowed_cidrs")
    @classmethod
    def _validate_observability_cidrs(cls, value: str) -> str:
        """Refuse a malformed range at startup rather than allowing nobody."""
        _parse_cidrs(value)
        return value

    @property
    def observability_api_allowed_networks(
        self,
    ) -> tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]:
        """Parsed ``observability_api_allowed_cidrs``."""
        return _parse_cidrs(self.observability_api_allowed_cidrs)

    @property
    def mcp_allowed_origins_list(self) -> list[str]:
        """Parse ``MCP_ALLOWED_ORIGINS`` into a list, dropping empty entries."""
        return [o.strip() for o in self.mcp_allowed_origins.split(",") if o.strip()]

    # Self-hosted inference configuration (Issue #44, renamed #1160)
    # Any OpenAI-compatible backend (Ollama default port 11434, vLLM default 8000).
    self_hosted_base_url: str = Field(
        default="http://localhost:11434",
        description="Self-hosted OpenAI-compatible backend base URL (Ollama, vLLM, ...)",
    )
    self_hosted_api_key: str = Field(
        default="",
        description=(
            "Optional bearer token for a self-hosted backend that requires one "
            "(e.g. vLLM launched with --api-key). Ollama ignores it."
        ),
    )
    self_hosted_model_aliases: str = Field(
        default="",
        description=(
            "Issue #1525: comma-separated `registry-name=upstream-id` pairs that "
            "rewrite the wire `model` for self_hosted embedding requests, e.g. "
            "`qwen3-embedding:4b=Qwen/Qwen3-Embedding-4B`. The registry name "
            "stays the canonical identity (collection name, allowlist, cache key); "
            "only the request to the backend changes. Empty = send the registry "
            "name unchanged."
        ),
    )

    @field_validator("self_hosted_base_url")
    @classmethod
    def _strip_self_hosted_base_url(cls, v: str) -> str:
        """Normalize a trailing slash so consumers can join ``/v1/...`` safely.

        Operators commonly set ``SELF_HOSTED_BASE_URL`` with a trailing slash;
        without this, ``f"{base}/v1/models"`` becomes ``http://host//v1/models``
        which 404s on some servers and misreports the backend as down. Strip
        once at the source so every consumer (embedding probe, telemetry probe,
        SelfHostedProvider/Reranker) gets a clean base.
        """
        return v.rstrip("/") if v else v

    # Issue #1570: operator-set prices for models Alembic does not seed (a paid
    # OpenAI-compatible endpoint behind ``self_hosted``, above all). JSON array;
    # see ``config/llm_pricing_overrides.py`` for the entry shape. Validated at
    # boot (a bad value refuses to start, like ``PLAN_<KEY>_FEATURES``) and
    # materialized into ``llm_pricing`` by the API lifespan / the
    # ``sync_llm_pricing`` CLI. USD only.
    llm_pricing_overrides: str = Field(
        default="",
        description=(
            "Issue #1570: JSON array of {provider, model, unit_type, price_per_unit"
            "[, unit_denominator][, context_min_tokens]} appended to `llm_pricing` "
            "at startup when the effective price differs. Prices are USD per "
            "`unit_denominator` units (default 1,000,000). Empty = no overrides."
        ),
    )

    @field_validator("llm_pricing_overrides")
    @classmethod
    def _validate_llm_pricing_overrides(cls, v: str) -> str:
        """Refuse to boot on a malformed ``LLM_PRICING_OVERRIDES`` (#1570).

        A silently dropped entry would leave a paid endpoint unpriced and
        therefore uncapped — the very bug the override exists to fix — so the
        parser is strict and its ``ValueError`` (naming the variable and the
        entry index) surfaces here as a settings validation error.
        """
        from config.llm_pricing_overrides import parse_llm_pricing_overrides

        parse_llm_pricing_overrides(v)
        return v

    @property
    def parsed_llm_pricing_overrides(self) -> tuple["PricingOverride", ...]:
        """``LLM_PRICING_OVERRIDES`` as validated entries (empty tuple when unset)."""
        from config.llm_pricing_overrides import parse_llm_pricing_overrides

        return parse_llm_pricing_overrides(self.llm_pricing_overrides)

    # Issue #3010: display names of integration services on the profile's
    # workspaces page. JSON object; see ``config/integration_service_names.py``.
    # Validated at start-up (a bad value refuses to start).
    integration_service_display_names: str = Field(
        default="",
        description=(
            "Issue #3010: JSON object of integration service id -> display name "
            "shown on the profile's workspaces page next to the plan. Each name is "
            "1-60 characters after strip, without control characters; ids that map "
            "to the same name are shown as one line. Empty = every service is "
            "shown by its id."
        ),
    )

    @field_validator("integration_service_display_names")
    @classmethod
    def _validate_integration_service_display_names(cls, v: str) -> str:
        """Refuse to start on a malformed ``INTEGRATION_SERVICE_DISPLAY_NAMES`` (#3010)."""
        from config.integration_service_names import parse_integration_service_display_names

        parse_integration_service_display_names(v)
        return v

    @property
    def integration_service_display_name_map(self) -> dict[str, str]:
        """``INTEGRATION_SERVICE_DISPLAY_NAMES`` parsed (``{}`` when unset)."""
        from config.integration_service_names import parse_integration_service_display_names

        return parse_integration_service_display_names(self.integration_service_display_names)

    # Local reranker serving override
    rerank_base_url: str = Field(
        default="",
        description=(
            "OpenAI/Jina-style /v1/rerank endpoint (vLLM --runner pooling, TEI, "
            "or Infinity) for the local reranker path. When set, the context-"
            "config 'self_hosted' reranker posts ONE batched /v1/rerank request "
            "here instead of per-document prompt scoring. Empty = keep the "
            "prompt-scoring SelfHostedReranker on self_hosted_base_url."
        ),
    )
    rerank_model: str = Field(
        default="qwen3-reranker-0.6b",
        description=(
            "Served model name for the local /v1/rerank endpoint (RERANK_BASE_URL). "
            "Must match the endpoint's model id exactly — e.g. vLLM's "
            "--served-model-name, or the TEI/Infinity model id. This is the "
            "ops-level default; a per-context reranker_model (when set and not a "
            "stale remote-provider default) still overrides it. Only consulted "
            "when rerank_base_url is set. Keep in sync with "
            "reranker_service.DEFAULT_VLLM_RERANK_MODEL."
        ),
    )
    rerank_api_key: str = Field(
        default="",
        description=(
            "Optional bearer token for the /v1/rerank endpoint (RERANK_BASE_URL) "
            "when it is served behind auth (e.g. vLLM launched with --api-key). "
            "Sent as 'Authorization: Bearer ...' by VLLMReranker; empty = no header."
        ),
    )
    rerank_prompt_format: RerankPromptFormat = Field(
        default="auto",
        description=(
            "How VLLMReranker formats the query and documents for the /v1/rerank "
            "endpoint (RERANK_BASE_URL). 'qwen3' wraps them in the Qwen3-Reranker "
            "prompt template (system judge prompt, <Instruct>/<Query>/<Document>, "
            "empty think block) — without it the model scores raw text close to "
            "meaninglessly (#2020). 'raw' sends text verbatim: non-Qwen3 cross-"
            "encoders, or a server that applies the template itself (vLLM "
            "--chat-template). 'auto' = 'qwen3' when the model name contains "
            "'qwen3-reranker' (case-insensitive), else 'raw'. Without "
            "RERANK_BASE_URL it picks SelfHostedReranker's format on "
            "SELF_HOSTED_BASE_URL (#2033): 'qwen3' = the same template on "
            "Ollama's /api/generate scored from the yes/no logprobs (Ollama "
            ">= 0.12.11), 'raw' = the generic score prompt on /v1/completions."
        ),
    )
    rerank_instruction: str = Field(
        default="",
        description=(
            "The <Instruct> line of the Qwen3-Reranker template (used only when "
            "the prompt format resolves to 'qwen3', on either local rerank "
            "path). Empty = the model card "
            "default (reranker_service.DEFAULT_QWEN3_RERANK_INSTRUCTION, "
            "'Given a web search query, retrieve relevant passages that answer "
            "the query')."
        ),
    )
    self_hosted_rerank_model: str = Field(
        default="dengcao/Qwen3-Reranker-8B:Q5_K_M",
        description=(
            "Default model for the per-document SelfHostedReranker on "
            "SELF_HOSTED_BASE_URL (used when RERANK_BASE_URL is unset; a Qwen3 "
            "reranker is scored via Ollama /api/generate logprobs, #2033). "
            "Defaults to the Ollama-registry id; a "
            "pure-vLLM self-hosted stack must override it (env "
            "SELF_HOSTED_RERANK_MODEL) with a model the backend actually serves "
            "so scoring does not 404 to all-zero relevance. Setting it also says "
            "that SELF_HOSTED_BASE_URL serves a reranker, which the URL alone does "
            "not (self_hosted_reranker_configured). Keep in sync with "
            "reranker_service.DEFAULT_SELF_HOSTED_RERANK_MODEL."
        ),
    )

    @field_validator(
        "rerank_base_url",
        "rerank_model",
        "rerank_api_key",
        "rerank_instruction",
        "self_hosted_rerank_model",
        mode="before",
    )
    @classmethod
    def _strip_rerank_fields(cls, v: object) -> object:
        # rerank_base_url is used as a truthy feature toggle
        # (`if settings.rerank_base_url:`) and rerank_model is sent verbatim to
        # the endpoint. Strip surrounding whitespace and collapse a
        # whitespace-only value to "" so a stray-space env var neither enables
        # the vLLM path with an invalid URL nor ships a blank model name.
        return v.strip() if isinstance(v, str) else v

    @property
    def self_hosted_reranker_configured(self) -> bool:
        """Whether this deployment runs a reranker of its own.

        The one rule for every surface that offers, stores or calls the
        ``self_hosted`` reranker. One of:

        - ``RERANK_BASE_URL`` is set;
        - ``SELF_HOSTED_RERANK_MODEL`` is set to a non-empty value (setting it
          to the built-in default counts);
        - ``DEFAULT_RERANKER_PROVIDER=self_hosted`` and ``SELF_HOSTED_BASE_URL``
          is set.

        The last two score on ``SELF_HOSTED_BASE_URL``, so they need it to be
        non-empty (unset is the localhost default).

        ``SELF_HOSTED_BASE_URL`` alone is not enough: it also serves embeddings
        and language models. "Set" reads ``model_fields_set``, so a value equal
        to the field's default counts. ``ENABLE_RERANKING`` is separate.
        """
        if self.rerank_base_url:
            return True
        if not self.self_hosted_base_url:
            return False
        if "self_hosted_rerank_model" in self.model_fields_set and self.self_hosted_rerank_model:
            return True
        return (
            self.default_reranker_provider == "self_hosted"
            and "self_hosted_base_url" in self.model_fields_set
        )

    @field_validator("rerank_prompt_format", mode="before")
    @classmethod
    def _normalize_rerank_prompt_format(cls, v: object) -> object:
        # Case/whitespace-insensitive (" QWEN3 " → "qwen3"); blank = auto.
        if isinstance(v, str):
            return v.strip().lower() or "auto"
        return v

    # Search Configuration (Issue #105)
    enable_reranking: bool = Field(
        default=True,
        description=(
            "Enable reranking globally. When false SearchService never calls a "
            "reranker, whatever the per-context config says (#1572)."
        ),
    )
    # Issue #2958: how a hybrid search fuses its semantic and keyword legs.
    # The deployment default: a context whose ``fusion`` setting is ``auto``
    # (#2980) and whose weights are the defaults follows it. ``weighted`` is
    # the fusion every earlier release ran and stays the default.
    hybrid_fusion: Literal["weighted", "rrf", "keyword_floor"] = Field(
        default="weighted",
        description=(
            "Issue #2958: fusion of a hybrid search's two legs. 'weighted' (default): "
            "each leg divided by its top score, blended with the context's "
            "semantic/bm25 weights. 'rrf': reciprocal rank fusion (k=60), scaled "
            "into (0, 1], the context weights unused. 'keyword_floor': the weighted "
            "scores with the keyword leg interleaved 1:1 into the order, so keyword "
            "hit j sits at position <= 2j on the returned page unless a reranker "
            "scored the list (the last ordering step before the page is cut; only a "
            "selection plan orders after it); no score changes. With 'rrf' / 'keyword_floor' the "
            "rerank pool holds the fused head and the keyword leg's top hits. "
            "Issue #2980: the deployment default. A context's fusion setting 'rrf' "
            "or 'weighted' wins over it; 'auto' (default) follows it while the "
            "context's weights are 0.6 / 0.4 and uses 'weighted' otherwise."
        ),
    )

    @field_validator("hybrid_fusion", mode="before")
    @classmethod
    def _normalize_hybrid_fusion(cls, v: object) -> object:
        # Case/whitespace-insensitive (" RRF " → "rrf"); blank = weighted. The
        # ``Literal`` refuses anything else, so an unknown value fails start-up.
        if isinstance(v, str):
            return v.strip().lower() or "weighted"
        return v

    # Deployment defaults stamped on new context search configs (#1572). They
    # apply to contexts created from now on; existing rows are never rewritten
    # by a migration (#1207 decision) — use `python -m src.cli.apply_rerank_defaults`
    # to convert default-valued rows. Unset = today's values (off / voyage / rerank-3-lite).
    default_reranker_provider: Literal["voyage", "cohere", "self_hosted"] = Field(
        default="voyage",
        description=(
            "Reranker provider written to new context search configs. "
            "'self_hosted' is keyless (RERANK_BASE_URL or SELF_HOSTED_BASE_URL); "
            "voyage/cohere still need a BYOK key per workspace at recall time."
        ),
    )
    default_use_rerank: bool = Field(
        default=False,
        description=(
            "use_rerank written to new context search configs. True makes a "
            "recall that omits use_rerank rerank on plans with the 'reranking' feature."
        ),
    )
    default_reranker_model: str = Field(
        default="",
        description=(
            "reranker_model written to new context search configs. Empty = the "
            "provider's default (voyage rerank-3-lite, cohere rerank-v5.0-fast, "
            "self_hosted RERANK_MODEL when RERANK_BASE_URL is set else "
            "SELF_HOSTED_RERANK_MODEL)."
        ),
    )

    # #2015 D8: content chunk vectors for new contexts. Not part of a reset and
    # never applied to an existing context (turning the flag on there takes
    # the context owner).
    default_content_chunks_enabled: bool = Field(
        default=False,
        description=(
            "content_chunks_enabled written to NEW context search configs only. "
            "True sends the content of long memories (not only summaries) to the "
            "embedding provider, and the matched passage to the reranker, for "
            "every context created from now on. Needs the Qdrant vector store."
        ),
    )
    # #2103: content chunks as a plan feature with a per-plan context cap. Off
    # (the default) keeps self-hosted deployments as they were: every
    # workspace may turn chunks on in any number of contexts. On, the plan
    # must have the ``content_chunks`` feature and only the earliest-enabled
    # ``max_content_chunk_contexts`` contexts of a workspace are active.
    content_chunks_require_plan: bool = Field(
        default=False,
        description=(
            "Gate content chunk vectors by plan (#2103): turning content_chunks_enabled "
            "on needs a plan with the 'content_chunks' feature and a free slot under "
            "its max_content_chunk_contexts cap; contexts past the cap (or on a plan "
            "without the feature) keep their flag and their chunk points but are "
            "searched and written without chunks. Default False = every plan, no cap."
        ),
    )
    # #3068: the server-side user-fact mark. Here, not in NeuralMemoryConfig:
    # the user facts lane reads the switch on the recall path, where
    # NeuralMemoryConfig.from_env() must never run (#2016). The judge model is
    # the Sleep judge pair (NeuralMemoryConfig.sleep_llm_provider / _model).
    user_fact_mark_mode: str = Field(
        default="off",
        description=(
            "Server-side user-fact mark (#3068): 'off' (default) or 'llm'. With 'llm' "
            "(and the Qdrant vector store) every embedded memory of a context whose "
            "user_facts_lane is on and whose user_fact_mark is not 'off', other than "
            "'fact' / 'time' rows, tool guardrails "
            "and connector rows, is sent once per text to the Sleep judge model, which "
            "decides whether it states something about the user; such rows join the "
            "user facts lane of their author"
        ),
    )
    # #3076: the user-fact mark as a plan feature, in the shape of
    # content_chunks_require_plan (#2103). Off (the default) keeps self-hosted
    # deployments free of any plan check: every workspace is judged.
    user_fact_mark_require_plan: bool = Field(
        default=False,
        description=(
            "Gate the user-fact mark by plan (#3076): with USER_FACT_MARK_MODE=llm, only "
            "memories of workspaces whose plan has the 'user_fact_mark' feature are judged, "
            "and the user facts lane of the others reads 'fact' memories only (marks stored "
            "earlier are kept and not read). Nothing is refused. Default False = every plan"
        ),
    )
    user_fact_mark_max_calls_per_day: int = Field(
        default=200,
        ge=1,
        description=(
            "User-fact mark judge calls per workspace per UTC day on write (#3068); "
            "past it rows stay unjudged until their next embed or a backfill run"
        ),
    )
    user_fact_mark_max_bulk_calls_per_day: int = Field(
        default=500,
        ge=1,
        description=(
            "User-fact mark judge calls per workspace per UTC day for the backfill "
            "command (python -m src.cli.user_fact_backfill, #3068) and the daily "
            "catch-up of stored turns (#3098), counted apart from the write-time caps"
        ),
    )
    # #3098: the turn lane. Its cap is the workspace plan's turns_per_day, at
    # most this ceiling; None = no ceiling of its own.
    user_fact_mark_max_turn_calls_per_day: int | None = Field(
        default=None,
        ge=0,
        description=(
            "Ceiling of the user-fact mark judge calls per workspace per UTC day for "
            "stored conversation turns on write (#3098). The turn lane's cap is the "
            "plan's turns_per_day, at most this value; 0 judges no stored turn on "
            "write (the daily catch-up judges them). Default unset = the plan's "
            "turns_per_day"
        ),
    )
    turn_mark_catch_up_enabled: bool = Field(
        default=True,
        description=(
            "Run the daily catch-up (02:30 UTC, #3098) that judges stored turns the "
            "user-fact mark has not judged yet, on the bulk cap. Does nothing while "
            "USER_FACT_MARK_MODE is off; while False, retention holds no unjudged "
            "turn. Default True"
        ),
    )

    # #3091: stored conversation turns (services.turn_store). The switch takes
    # effect only together with the retention job (turn_retention_sweep_enabled);
    # with the job off turn storage is paused, with a startup warning
    # (``store_turns_paused_no_retention``).
    store_turns_enabled: bool = Field(
        default=False,
        description=(
            "Let context owners turn on store_turns (#3091): a connected client then "
            "stores whole conversation turns (type 'conversation') in that context, in a "
            "pool of their own, removed after their retention period. Needs "
            "USER_FACT_MARK_MODE=llm. Default False"
        ),
    )
    turn_retention_days: int = Field(
        default=30,
        ge=1,
        le=365,
        description=(
            "Days a stored conversation turn is kept unless it is marked, pinned or "
            "linked (#3091); a context can set its own period (1..365). Default 30"
        ),
    )
    turn_tombstone_grace_days: int = Field(
        default=7,
        ge=0,
        le=30,
        description=(
            "Days a stored turn removed by its retention period stays restorable "
            "before it is erased (#3091); a shorter "
            "CLEANUP_DELETED_MEMORIES_RETENTION_DAYS above 0 erases it earlier. "
            "Default 7"
        ),
    )
    turn_unjudged_hold_days: int = Field(
        default=7,
        ge=0,
        le=30,
        description=(
            "Days past its retention period a stored turn the user-fact mark has not "
            "judged yet is kept, where the mark runs for its context and the daily "
            "catch-up is on (#3098), so the catch-up judges it first. 0 removes it "
            "at the period. Default 7"
        ),
    )
    turn_retention_sweep_enabled: bool = Field(
        default=True,
        description=(
            "Run the daily retention job for stored conversation turns (03:30 UTC, "
            "#3091). Turned off, turn storage is paused as well: the store_turns "
            "setting cannot be turned on and contexts that have it on refuse new "
            "turns. Default True"
        ),
    )
    # #3245: the experimental Sleep jobs (services.sleep_jobs_policy). Above the
    # per-context switches: while off, no job phase is listed in a Sleep run,
    # whatever a context stores. The user facts lane caps are not behind it.
    sleep_experimental_jobs_enabled: bool = Field(
        default=False,
        description=(
            "Let the experimental Sleep jobs run where a context owner switched them on "
            "(#3245): selecting rows for the user facts lane, asking when unsure, "
            "topic bundles. Off, no job runs and a stored switch has no effect. "
            "Surfaced via GET /api/v1/system/info features.sleep_experimental_jobs. "
            "Default False"
        ),
    )

    @field_validator("user_fact_mark_max_turn_calls_per_day", mode="before")
    @classmethod
    def _blank_turn_ceiling_is_unset(cls, v: object) -> object:
        """#3098: ``USER_FACT_MARK_MAX_TURN_CALLS_PER_DAY=`` (an empty line in an
        env file) is the default, no ceiling."""
        if isinstance(v, str) and not v.strip():
            return None
        return v

    @field_validator("user_fact_mark_mode", mode="before")
    @classmethod
    def _validate_user_fact_mark_mode(cls, v: object) -> object:
        """'off' or 'llm', case and surrounding spaces ignored; an empty value
        (``USER_FACT_MARK_MODE=`` in an env file) is the default 'off'; anything
        else refuses to boot."""
        value = (v if isinstance(v, str) else str(v)).strip().lower()
        if not value:
            return "off"
        if value not in ("off", "llm"):
            raise ValueError("USER_FACT_MARK_MODE must be 'off' or 'llm'")
        return value

    @field_validator("default_reranker_model", mode="before")
    @classmethod
    def _strip_default_reranker_model(cls, v: object) -> object:
        # Same contract as the RERANK_* fields: a whitespace-only value must
        # collapse to "" so the per-provider default applies instead of a
        # blank model name being written to every new context.
        return v.strip() if isinstance(v, str) else v

    @model_validator(mode="after")
    def _validate_rerank_defaults(self) -> "Settings":
        """A keyless self_hosted default needs a backend to talk to (#1572).

        ``DEFAULT_USE_RERANK=true`` with ``DEFAULT_RERANKER_PROVIDER=self_hosted``
        would otherwise stamp every new context with a reranker that has no
        endpoint and never rerank. The rule is
        :attr:`self_hosted_reranker_configured`: an operator who sets
        ``SELF_HOSTED_BASE_URL`` *to* the default is still configured.
        Voyage/Cohere defaults are allowed without a key — BYOK per workspace
        decides at runtime.
        """
        if (
            self.default_use_rerank
            and self.default_reranker_provider == "self_hosted"
            and not self.self_hosted_reranker_configured
        ):
            raise ValueError(
                "DEFAULT_USE_RERANK=true with DEFAULT_RERANKER_PROVIDER=self_hosted "
                "requires a reranker backend: set RERANK_BASE_URL (batched /v1/rerank) "
                "or SELF_HOSTED_BASE_URL (prompt scoring)."
            )
        return self

    @model_validator(mode="after")
    def _validate_content_chunks_default(self) -> "Settings":
        """Content chunk vectors by default need a store that keeps them (#2015).

        The LanceDB store has no chunk points, and turning the flag on there is
        refused per context (422); a deployment default that every new
        context would carry without effect is refused at startup instead.
        """
        backend = (self.vector_backend or "qdrant").strip().lower()
        if self.default_content_chunks_enabled and backend == "lance":
            raise ValueError(
                "DEFAULT_CONTENT_CHUNKS_ENABLED=true needs the Qdrant vector store: "
                "KAGURA_VECTOR_BACKEND=lance keeps no content chunk vectors."
            )
        return self

    # Feature Flags
    enable_neural_memory: bool = Field(default=False, description="Enable Neural Memory (Phase 3)")
    enable_research_tools: bool = Field(
        default=True, description="Enable research tools (Brave Search etc.)"
    )
    enable_plan_page: bool = Field(
        default=False,
        description=(
            "Enable the workspace Plan page + its sidebar nav entry (#1145). OFF "
            "by default for OSS / self-hosted: pricing lives on the payment side "
            "and billing is unconfigured by default, so the Plan surface only "
            "makes sense where billing is wired up. Managed SaaS sets this true. "
            "Surfaced to the frontend via GET /api/v1/system/info features.plan_page."
        ),
    )
    enable_byok: bool = Field(
        default=True,
        description=(
            "Enable BYOK (bring-your-own-key) PROVISIONING (#1167). ON by default "
            "so OSS / self-hosted keeps external API key management. When false, "
            "the /external-keys WRITE paths (create/update), the workspace cost "
            "dashboard (GET /workspaces/{id}/cost-aggregation), and the OpenAI "
            "key-status probe return 404; the web UI hides the cost dashboard's nav "
            "entry, and the External Keys entry stays only for a workspace that "
            "already stores a key (#1616). "
            "v0.42 review #32: key MANAGEMENT (list / toggle / delete) stays "
            "reachable so an owner can still disable/delete an already-stored key. "
            "Key RESOLUTION is also untouched: keys stored before the flag flip "
            "are still used by the LLM/embedding services (so live embeddings do "
            "not break) — the customer removes them via the still-open management "
            "paths. Surfaced to the frontend via GET /api/v1/system/info features.byok."
        ),
    )
    enable_cost_display: bool = Field(
        default=True,
        description=(
            "Show money to workspace users (#1571). ON by default so OSS / "
            "self-hosted keeps the cost surfaces. A flat-price hosted deployment "
            "sets this false: the platform-billed USD is the operator's own cost, "
            "not something to show a customer. When false the workspace cost "
            "dashboard route (GET /workspaces/{id}/cost-aggregation) answers 404, "
            "analysis cost fields are null (REST) / omitted (MCP), and the web UI "
            "hides the cost page, nav entry and the analysis KPI / column / "
            "estimate. GET /admin/cost-aggregation is unaffected (operators need "
            "it). Surfaced via GET /api/v1/system/info features.cost_display."
        ),
    )
    # Issue #1569: stop RESOLVING stored BYOK keys, not just provisioning
    # them. Default True keeps #1167's deliberate posture (keys stored before
    # ENABLE_BYOK=false are still used). False makes LLMService,
    # EmbeddingService and RerankerService skip the external_api_keys lookup
    # and resolve the platform env/settings credential only; it requires
    # ENABLE_BYOK=false (see ``_validate_resolve_stored_byok_keys``).
    resolve_stored_byok_keys: bool = Field(
        default=True,
        description=(
            "Issue #1569: when false, the LLM / embedding / reranker services "
            "ignore external_api_keys rows and use the platform credential only. "
            "Requires ENABLE_BYOK=false. Default true = #1167 behaviour."
        ),
    )
    # Issue #3393: which kinds of stored keys the deployment accepts and uses.
    # The default names every kind and changes nothing. A narrower list needs
    # ENABLE_BYOK=true (see ``_validate_byok_key_kinds``).
    byok_key_kinds: str = Field(
        default="llm,embedding,reranker",
        description=(
            "Issue #3393: comma-separated kinds of stored API keys this deployment "
            "accepts and resolves: llm, embedding, reranker. The default names all "
            "three. With 'reranker' only, the external-key routes take Voyage and "
            "Cohere keys and refuse the others (403 BYOK-001), and the LLM and "
            "embedding services use the platform credential. A narrower list "
            "requires ENABLE_BYOK=true. Blank = the default."
        ),
    )

    @field_validator("byok_key_kinds", mode="before")
    @classmethod
    def _normalize_byok_key_kinds(cls, v: object) -> object:
        # Case/whitespace-insensitive, stored in the canonical order without
        # repeats; an unknown kind fails start-up.
        if not isinstance(v, str):
            return v
        if not v.strip():
            return ",".join(BYOK_KEY_KINDS)
        named = [part.strip().lower() for part in v.split(",") if part.strip()]
        unknown = sorted(set(named) - set(BYOK_KEY_KINDS))
        if unknown or not named:
            raise ValueError(
                "BYOK_KEY_KINDS must be a comma-separated list of "
                f"{', '.join(BYOK_KEY_KINDS)}" + (f"; got {', '.join(unknown)}" if unknown else "")
            )
        return ",".join(kind for kind in BYOK_KEY_KINDS if kind in named)

    @property
    def byok_key_kind_set(self) -> frozenset[str]:
        """The kinds ``BYOK_KEY_KINDS`` names (#3393)."""
        return frozenset(self.byok_key_kinds.split(","))

    # Issue #1569: the platform-managed LLM lane. When set, Memory Analysis
    # runs on this provider/model for a workspace whose plan carries the
    # ``managed_llm`` feature and that has no BYOK key (``paid_by='platform'``),
    # and Sleep's judge defaults to it unless SLEEP_LLM_* is set explicitly.
    # Empty (the default) = no managed lane: Analysis stays strict-BYOK and
    # Sleep keeps its code default — today's behaviour.
    managed_llm_provider: Literal["", "openai", "anthropic", "gemini", "self_hosted"] = Field(
        default="",
        description=(
            "Issue #1569: provider of the platform-managed LLM used by paid "
            "features without a BYOK key (openai / anthropic / gemini / "
            "self_hosted). Empty = no managed lane."
        ),
    )
    managed_llm_model: str = Field(
        default="",
        description=(
            "Issue #1569: model id sent to MANAGED_LLM_PROVIDER (for self_hosted "
            "the registry name; SELF_HOSTED_MODEL_ALIASES applies). Required when "
            "the provider is set."
        ),
    )
    self_hosted_llm_timeout_seconds: float = Field(
        default=60.0,
        gt=0,
        description=(
            "Issue #1569: per-request timeout for self_hosted chat completions "
            "(SelfHostedProvider). A slow local model may need more than the 60 s "
            "default; the embedding path has its own timeout."
        ),
    )

    @model_validator(mode="after")
    def _validate_managed_llm_lane(self) -> "Settings":
        """Refuse a half-configured managed LLM lane at boot (#1569).

        The lane is what makes Memory Analysis / Sleep work with no BYOK key,
        so a missing model or platform credential would only surface at the
        first paid run. The platform key is checked where ``LLMService``
        reads it (``os.getenv`` — a value that only lives in the .env file
        would not reach ``_get_user_api_key`` either). ``self_hosted`` needs
        ``SELF_HOSTED_BASE_URL`` set explicitly (``model_fields_set``, same
        idiom as the telemetry probe): the localhost default is not a
        deliberate lane target.
        """
        provider = self.managed_llm_provider
        if not provider:
            return self
        if not self.managed_llm_model.strip():
            raise ValueError(
                f"MANAGED_LLM_PROVIDER={provider} requires MANAGED_LLM_MODEL to name the model."
            )
        if provider == "self_hosted":
            if "self_hosted_base_url" not in self.model_fields_set:
                raise ValueError(
                    "MANAGED_LLM_PROVIDER=self_hosted requires SELF_HOSTED_BASE_URL to be set "
                    "explicitly (the localhost default is not a managed lane target)."
                )
            return self
        env_var = MANAGED_LLM_PLATFORM_KEY_ENV[provider]
        if not os.getenv(env_var):
            raise ValueError(
                f"MANAGED_LLM_PROVIDER={provider} requires the platform credential "
                f"{env_var} in the environment (the managed lane bills the platform key)."
            )
        return self

    @model_validator(mode="after")
    def _validate_resolve_stored_byok_keys(self) -> "Settings":
        """``RESOLVE_STORED_BYOK_KEYS=false`` only makes sense with BYOK off (#1569).

        Letting users store keys the services then ignore would be a silent
        no-op for every key they add; refuse the combination.
        """
        if not self.resolve_stored_byok_keys and self.enable_byok:
            raise ValueError(
                "RESOLVE_STORED_BYOK_KEYS=false requires ENABLE_BYOK=false — stored keys "
                "cannot be provisioned and ignored at the same time."
            )
        return self

    @model_validator(mode="after")
    def _validate_byok_key_kinds(self) -> "Settings":
        """A narrowed ``BYOK_KEY_KINDS`` only makes sense with BYOK on (#3393).

        With ``ENABLE_BYOK=false`` no key of any kind can be stored, so a list
        that offers one kind would be a silent no-op; refuse the combination.
        """
        if not self.enable_byok and self.byok_key_kind_set != frozenset(BYOK_KEY_KINDS):
            raise ValueError(
                f"BYOK_KEY_KINDS={self.byok_key_kinds} requires ENABLE_BYOK=true: with "
                "ENABLE_BYOK=false no key can be stored. Set ENABLE_BYOK=true to accept the "
                "named kinds only, or leave BYOK_KEY_KINDS unset."
            )
        return self

    enable_referrals: bool = Field(
        default=False,
        description=(
            "Enable the referral program (#1470) — a user invites another user "
            "and both sides earn a memory-quota bonus. OFF by default: it mints "
            "entitlement, so it must be an explicit opt-in for OSS / self-hosted. "
            "This is also the KILL SWITCH: flipping it false stops all new "
            "redemptions (already-granted bonuses are unaffected and are reversed "
            "individually via the admin revoke endpoint). Surfaced to the frontend "
            "via GET /api/v1/system/info features.referrals."
        ),
    )
    # Issue #1470: referral reward tuning. The ``le=`` bounds are the first
    # safety rail — an operator typo becomes a fail-closed startup error rather
    # than a payout incident. They are NOT sufficient on their own: per-field
    # bounds cannot express a *product* constraint, and the product of these
    # ceilings (10 x 2000 = 20000) would blow past the FREE -> BASIC memory gap.
    # ``_validate_referral_payout_budget`` below is the guard that actually
    # holds the tier ladder; see REFERRAL_TOTAL_PAYOUT_BUDGET_MEMORIES.
    #
    # The referrer and referee amounts are SEPARATE fields on purpose — setting
    # the referrer side to 0 during an abuse burst removes the farming incentive
    # while the onboarding gift keeps working, which a single on/off flag cannot
    # express.
    referral_referee_reward_memories: int = Field(
        default=500,
        ge=0,
        le=2000,
        description="Memory-quota bonus granted to the invited user on redemption (#1470).",
    )
    referral_referrer_reward_memories: int = Field(
        default=500,
        ge=0,
        le=2000,
        description="Memory-quota bonus granted to the inviter per successful referral (#1470).",
    )
    referral_max_grants_per_referrer: int = Field(
        default=3,
        ge=0,
        le=10,
        description=(
            "Lifetime cap on successful referrals per inviter (#1470). Launched at "
            "3 rather than 5 because raising the cap is non-breaking while lowering "
            "it strands users who already earned the higher slots."
        ),
    )
    referral_redeem_window_hours: int = Field(
        default=72,
        ge=1,
        le=720,
        description=(
            "How long after signup a user may redeem a referral code (#1470). This "
            "is the 'is this genuinely a new user' check: it is cheap, observable "
            "from users.created_at, and it stops an established account from "
            "redeeming a code long after the fact."
        ),
    )
    enable_managed_connectors: bool = Field(
        default=False,
        description=(
            "Managed-connectors (hosted SaaS) mode for the chat-connector UI (#1426). "
            "OFF by default for OSS / self-hosted, where the operator runs their own "
            "worker: the connectors page shows the 'link existing Slack app' (BYO) "
            "form and treats a per-connector LLM as required. When true (managed "
            "SaaS), the shared worker/bridge provides the pre-compile LLM and only "
            "the OAuth path is offered, so the web UI hides the BYO manual-bind form "
            "and stops flagging a missing per-connector LLM. Surfaced to the frontend "
            "via GET /api/v1/system/info features.managed_connectors."
        ),
    )
    connector_channel_routing_enabled: bool = Field(
        default=False,
        description=(
            "Per-channel destination contexts for chat connectors (#1759). OFF by "
            "default: a settings PATCH that creates or changes a channel route, or sets "
            "unrouted_private_channels to 'skip', is refused; clearing them is always "
            "allowed. Turn it on only after the connector worker declares the "
            "'channel_routes' capability on GET /api/v1/workers/config (upgrade the "
            "worker first, then set this). Routes already stored are honoured, and "
            "kept from a worker without the capability, whatever this flag says. "
            "Surfaced via GET /api/v1/system/info features.connector_channel_routing."
        ),
    )
    # #2929: a connector key authenticates the MCP tools a connector worker
    # uses and no REST route (``auth.connector_key_scope``). ``enforce``
    # (default) refuses everything else; ``log`` serves the request and logs
    # ``connector_key_scope_would_refuse`` for each request outside the lists,
    # for an operator moving another client of a connector key to an ordinary
    # key.
    # No database statement depends on it.
    connector_key_scope: Literal["enforce", "log"] = Field(
        default="enforce",
        description=(
            "Where a connector key is accepted (#2929): enforce (default) refuses a "
            "connector key outside the connector worker's MCP tools; log serves the "
            "request and logs connector_key_scope_would_refuse instead"
        ),
    )

    @field_validator("connector_key_scope", mode="before")
    @classmethod
    def _strip_connector_key_scope(cls, v: Any) -> Any:
        """Trim whitespace only; the ``Literal`` refuses anything else (#2929).

        An empty value refuses startup rather than meaning ``enforce``, and
        case is not folded (``Log`` refuses), as ``SYSTEM_ADMIN_MODE`` does.
        """
        return v.strip() if isinstance(v, str) else v

    enable_owner_key_member_management: bool = Field(
        default=True,
        description=(
            "v0.42 review #33: gate for owner-API-key member/credential management "
            "(#1164/#1165 — POST /workspaces/{id}/members, invitations, "
            "member context-access lists (#2326), and "
            "owner-provisioned member API keys). ON by default preserves the "
            "shipped behavior. Set false on deployments that do not want an "
            "owner's ordinary read/write API key to ALSO carry member-management "
            "power (a stolen owner key would otherwise mint member keys / add "
            "members); session owners are unaffected. This is a deployment-level "
            "kill-switch pending per-key scopes."
        ),
    )

    # Environment
    environment: str = Field(
        default="development", description="Environment (development/staging/production)"
    )

    @property
    def is_production(self) -> bool:
        """``ENVIRONMENT`` is production, ignoring case and surrounding blanks."""
        return self.environment.strip().lower() == "production"

    # OAuth Provider Control (Issue #360)
    auth_providers: str = Field(
        default="auto",
        description="Comma-separated OAuth providers to enable: 'google', 'github', 'google,github', or 'auto' (enable all configured)",
    )

    # Registration Control (Issue #349)
    allow_registration: bool = Field(
        default=False,
        description="Allow new user registration via OAuth. "
        "When False, only invited users and the first admin can register.",
    )

    # Closed-beta invite links (Issue #1581)
    enable_beta_invites: bool = Field(
        default=False,
        description=(
            "Enable closed-beta invite links (#1581) — a signed-in user mints a "
            "one-time /join/{token} URL that lets one new person through the "
            "admin-configured signup gate. OFF by default: it grants account "
            "creation, so it must be an explicit opt-in. This is also the KILL "
            "SWITCH: flipping it false 404s every /beta-invites route AND stops "
            "redemption at the OAuth callback (signup_allowlist rows already "
            "written are unaffected — prune them on /admin/signup-gate). Surfaced "
            "to the frontend via GET /api/v1/system/info features.beta_invites."
        ),
    )
    beta_invite_quota_per_user: int = Field(
        default=4,
        ge=0,
        description=(
            "How many invite links a non-admin user may hold at once (#1581). "
            "Counts active (unused, unexpired) + redeemed links; expired and "
            "revoked ones free their slot. System admins are uncapped. 0 means "
            "only system admins can mint."
        ),
    )

    # Email + password sign-up (Issue #1734)
    enable_email_signup: bool = Field(
        default=False,
        description=(
            "Let a person create an account with an email address and a password "
            "(#1734), under the same sign-up controls as Google / GitHub: the "
            "signup gate when it is on (a beta invite, or a pending workspace "
            "invitation addressed to the verified address, #2785); "
            "ALLOW_REGISTRATION or a workspace invitation addressed to the "
            "verified address when it is off. OFF by default; also the KILL "
            "SWITCH: false 404s every "
            "/auth/signup/email route. Needs a real email backend "
            "(EMAIL_PROVIDER=resend): the logging backend never logs the link. "
            "Surfaced to the frontend via GET /api/v1/system/info "
            "features.email_signup."
        ),
    )
    # Issue #3162: which password accounts must have a second step (TOTP or a
    # passkey). "off" = nobody, as before; "admins" = system admins and the
    # owners and admins of a live workspace; "all" = every account with a
    # password. An account in scope without a second step can only set one
    # up. Not in the Environment console: a sign-in policy is not edited from
    # a session it governs. See docs/deployment.md, "Requiring a second step
    # for password sign-in".
    require_mfa_for_password: Literal["off", "admins", "all"] = Field(
        default="off",
        description=(
            "Which accounts with a password must use a second step (TOTP or a "
            "passkey): off (nobody, default), admins (system admins and the owners "
            "and admins of a live workspace) or all"
        ),
    )

    # Issue #3164: an ``audit_logs`` row (``credential_rejected``) per rejected
    # API key or Bearer token, coalesced per keyed hash of the credential and
    # window. Off by default: callers without an account drive the volume.
    # Sign-in rows (``sign_in_*``) are always written.
    audit_rejected_credentials: bool = Field(
        default=False,
        description=(
            "Record rejected API keys and Bearer tokens in audit_logs "
            "(credential_rejected, coalesced per credential hash and 15-minute window)"
        ),
    )

    # Issue #3356: aggregate counters of the requests accepted with an OAuth
    # Bearer access token, written as ``oauth_bearer_usage`` log events once a
    # minute per process (route family, client class, audience class, scope
    # class, count). No identifier is logged and no acceptance rule changes.
    # Off by default. See ``auth/oauth_usage_observation.py``.
    oauth_usage_observation_enabled: bool = Field(
        default=False,
        description=(
            "Log aggregate counts of the requests accepted with an OAuth Bearer "
            "access token (oauth_bearer_usage, one event per class combination and "
            "minute, per process; no identifiers)"
        ),
    )

    # Issue #3162: the switch for password sign-in. False refuses the password
    # step, both second steps of a password sign-in and the emailed password
    # links (403 AUTH-312), ends every session opened with a password, and
    # turns email sign-up off with it. Passkeys, Google and GitHub keep
    # working. The recovery CLIs still write passwords. See
    # docs/deployment.md, "Turning password sign-in off".
    password_login_enabled: bool = Field(
        default=True,
        description=(
            "Allow sign-in with a password (default true). False refuses the password "
            "step, its second steps and the emailed password links (403 AUTH-312), "
            "ends the sessions opened with a password, and turns email sign-up off"
        ),
    )

    # Issue #3243: optional Cloudflare Turnstile on the three public forms
    # that take an address or a password (password sign-in, password reset
    # request, email sign-up request). On when both keys are set; a
    # half-configured setup refuses startup (``_validate_turnstile``). See
    # docs/deployment.md, "Turnstile on the sign-in forms".
    turnstile_enabled: bool = Field(
        default=True,
        description=(
            "Switch for Cloudflare Turnstile. true (default): Turnstile is on once "
            "TURNSTILE_SITE_KEY and TURNSTILE_SECRET_KEY are set. false: off even with "
            "the keys set, so a long siteverify outage can be bridged without removing them."
        ),
    )
    turnstile_site_key: str = Field(
        default="",
        description=(
            "Cloudflare Turnstile site key (public; GET /api/v1/auth/config returns it "
            "to the web UI). Set together with TURNSTILE_SECRET_KEY to require a "
            "Turnstile token on password sign-in, the password reset request and the "
            "email sign-up request. Empty (default): no verification"
        ),
    )
    turnstile_secret_key: str = Field(
        default="",
        description=(
            "Cloudflare Turnstile secret key (secret; sent only to siteverify). Set "
            "together with TURNSTILE_SITE_KEY"
        ),
    )
    turnstile_hostnames: str = Field(
        default="",
        description=(
            "Comma-separated hostnames of the web UI a Turnstile token may come from "
            "(no scheme or port). Required while Turnstile is on: a token solved on "
            "any other hostname is refused"
        ),
    )

    @field_validator("turnstile_site_key", "turnstile_secret_key", mode="before")
    @classmethod
    def _strip_turnstile_key(cls, v: Any) -> Any:
        """Trim whitespace, so a blank value means unset (#3243)."""
        return v.strip() if isinstance(v, str) else v

    @field_validator("turnstile_hostnames")
    @classmethod
    def _check_turnstile_hostnames(cls, value: str) -> str:
        """Every entry a bare hostname, lower-cased (#3243).

        Single-label names (``localhost``) are allowed: siteverify reports the
        hostname the widget ran on, whatever it is.
        """
        entries: list[str] = []
        for raw in value.split(","):
            entry = raw.strip().lower()
            if not entry:
                continue
            if not _TURNSTILE_HOSTNAME_RE.fullmatch(entry):
                raise ValueError(
                    "TURNSTILE_HOSTNAMES entries must be hostnames (no scheme, port, "
                    "path or wildcard)"
                )
            if entry not in entries:
                entries.append(entry)
        return ",".join(entries)

    @property
    def turnstile_active(self) -> bool:
        """Whether Turnstile verification is on (#3243).

        Both keys are set and ``TURNSTILE_ENABLED`` is not false.
        """
        return bool(
            self.turnstile_enabled and self.turnstile_site_key and self.turnstile_secret_key
        )

    @property
    def turnstile_hostname_set(self) -> frozenset[str]:
        """The hostnames a Turnstile token may come from (#3243)."""
        return frozenset(h for h in self.turnstile_hostnames.split(",") if h)

    @model_validator(mode="after")
    def _validate_turnstile(self) -> "Settings":
        """Refuse a half-configured Turnstile setup at startup (#3243).

        One key without the other would either show a widget whose token
        nothing verifies or refuse every request; no hostname would refuse
        every token. Neither message carries a key.
        """
        if bool(self.turnstile_site_key) != bool(self.turnstile_secret_key):
            raise ValueError(
                "TURNSTILE_SITE_KEY and TURNSTILE_SECRET_KEY must be set together "
                "(set both to turn Turnstile on, neither to leave it off)"
            )
        if self.turnstile_site_key and not self.turnstile_hostname_set:
            raise ValueError(
                "TURNSTILE_SITE_KEY and TURNSTILE_SECRET_KEY are set but "
                "TURNSTILE_HOSTNAMES is empty: list the hostnames of the web UI"
            )
        return self

    @field_validator("require_mfa_for_password", mode="before")
    @classmethod
    def _strip_require_mfa_for_password(cls, v: Any) -> Any:
        """Trim whitespace only; the ``Literal`` does the refusing (#3162).

        A blank value refuses startup instead of meaning ``off``, and case is
        not folded (``All`` refuses): a typo must not switch enforcement off.
        """
        return v.strip() if isinstance(v, str) else v

    # Issue #2786: a GitHub sign-in (or a Google one without authority over
    # the mailbox) with the address of an email sign-up account.
    enable_provider_link_confirmation: bool = Field(
        default=True,
        description=(
            "When a GitHub sign-in, or a Google sign-in Google is not authoritative "
            "for, uses the address of an account created by email sign-up, email "
            "that account a confirmation link: opened in the browser that started "
            "the sign-in, it connects the provider to the account (#2786). Only "
            "accounts created by email sign-up are concerned, so nothing changes "
            "while none exists. false: those sign-ins end at email_in_use as "
            "before, nothing is mailed, and every /auth/link-confirm route 404s. "
            "Surfaced to the frontend via GET /api/v1/system/info "
            "features.provider_link_confirmation (also false with EMAIL_PROVIDER=logging)."
        ),
    )

    # Identity-link proof (Issue #1818)
    identity_link_allow_oauth_signin_proof: bool = Field(
        default=False,
        description=(
            "Whether an OAuth sign-in with no provider authentication time counts "
            "as proof for an identity link (#1818). FALSE (the default) is strict: "
            "only a password sign-in or a Google sign-in whose verified ID token "
            "carries an auth_time inside the link window proves an account, so a "
            "GitHub account, or a Google app without Session age claims, cannot be "
            "linked. TRUE restores the #1803 behaviour, where any sign-in in the "
            "window counts even when a live provider session completed it without "
            "asking for a password."
        ),
    )

    # Terms-of-service acceptance (Issue #1665)
    terms_version: str = Field(
        default="",
        description=(
            "The current terms-of-service version (#1665), e.g. '2026-09'. EMPTY "
            "(the default) DISABLES server-side terms acceptance: nothing is "
            "enforced or recorded and nobody is asked to re-accept — sign-in "
            "behaves exactly as before. When set, a new OAuth account is created "
            "only if the sign-up carries this version, each acceptance is recorded "
            "in terms_acceptances, and a signed-in user whose latest accepted "
            "version differs is asked to accept it. Changing the value asks every "
            "existing user again. 1-64 characters from [A-Za-z0-9._-]. Surfaced "
            "to the frontend via GET /api/v1/system/info terms_version."
        ),
    )

    @field_validator("terms_version", mode="before")
    @classmethod
    def _check_terms_version(cls, v: Any) -> Any:
        """Trim whitespace; refuse a value that cannot travel in a URL as-is.

        The version rides the OAuth login URL (``accepted_terms=``) and is
        echoed in the API, so it is limited to a plain token rather than
        escaped everywhere. Empty stays empty (= disabled).
        """
        if v is None:
            return ""
        if not isinstance(v, str):
            return v
        v = v.strip()
        if v and not TERMS_VERSION_RE.fullmatch(v):
            raise ValueError("TERMS_VERSION must be 1-64 characters from [A-Za-z0-9._-]")
        return v

    # Announcement-email consent (Issue #2761)
    announcement_emails_enabled: bool = Field(
        default=False,
        description=(
            "Offer announcement emails (#2761). FALSE (the default): no opt-in "
            "checkbox on the sign-up screens, no toggle offered in account "
            "settings, /system/info announcement_consent_version is null and the "
            "announcement recipient helper selects nobody. TRUE: new accounts can "
            "opt in at sign-up, every user can switch it on or off in account "
            "settings, and a web session of an account that never answered is "
            "asked once (#3264); each answer is kept in "
            "announcement_email_consents. "
            "Turning the setting OFF in account settings and the unsubscribe link "
            "in an announcement email work whatever this value is. Service notices "
            "(invitations, password, security, capacity, erasure) never depend on "
            "it."
        ),
    )

    # Service notices over MCP (Issue #2762)
    mcp_notices_enabled: bool = Field(
        default=False,
        description=(
            "Deliver service notices in the MCP bootstrap reply (#2762). FALSE "
            "(the default): no toggle offered in account settings, no notice "
            "query runs and every tool reply is unchanged. TRUE: each user can "
            "turn notices on in account settings (session only) and is asked "
            "once per wording version in the web UI (#3324); a notice an "
            "administrator wrote through /api/v1/admin/mcp-notices is then "
            "placed once per user in bootstrap, never on agent-bound or "
            "connector keys or the google/microsoft view. Turning the setting "
            "OFF in account settings and the admin routes work whatever this "
            "value is."
        ),
    )

    # ChatGPT app listing (Issue #2760)
    chatgpt_app_url: str = Field(
        default="",
        description=(
            "Public URL of this deployment's app listing in ChatGPT's app "
            "directory (#2760). When set, the web UI shows a link to it on the "
            "onboarding chat connection screen and the MCP connection card; empty "
            "(the default) shows no link. A listing connects to one MCP server, so "
            "only the deployment the listing points at sets it. Must be an "
            "absolute https:// URL with a host — anything else fails startup. "
            "Surfaced via GET /api/v1/system/info chatgpt_app_url."
        ),
    )

    # Client directory listing and connection help page (Issue #3256)
    claude_directory_url: str = Field(
        default="",
        description=(
            "Public URL of this deployment's connector listing in Claude's "
            "connector directory (#3256). When set, the Claude tab of the "
            "connection steps (onboarding chat screen and the MCP connection "
            "card) shows a button to the listing and the steps after it instead "
            "of the custom-connector steps; empty (the default) keeps the "
            "custom-connector steps. A listing connects to one MCP server, so "
            "only the deployment the listing points at sets it. Must be an "
            "absolute https:// URL with a host (the CHATGPT_APP_URL rules) — "
            "anything else fails startup. Surfaced via GET /api/v1/system/info "
            "claude_directory_url."
        ),
    )
    connect_help_url: str = Field(
        default="",
        description=(
            "Public URL of this deployment's own page on connecting AI clients "
            "(#3256). When set, the connection steps' guide links go there (with "
            "#claude, #chatgpt or #muse for a client's tab) instead of "
            "docs/mcp-clients.md; empty (the default) keeps the docs link. Must "
            "be an absolute https:// URL with a host (the CHATGPT_APP_URL rules) "
            "— anything else fails startup. Surfaced via GET /api/v1/system/info "
            "connect_help_url."
        ),
    )

    # Referral help page (Issue #3310)
    referral_help_url: str = Field(
        default="",
        description=(
            "Public URL of this deployment's own page about its referral program "
            '(#3310). When set, the referral dialog shows a "Learn more" link to '
            "it; empty (the default) shows no link. Needs the referral program "
            "(ENABLE_REFERRALS) to do anything. Must be an absolute https:// URL "
            "with a host (the CHATGPT_APP_URL rules) — anything else fails "
            "startup. Surfaced via GET /api/v1/system/info referral_help_url."
        ),
    )

    # Link back to the application on the plan page (Issue #2950)
    kagura_public_return_url: str = Field(
        default="",
        description=(
            "Public https address of the application the plan page links back to "
            "(#2950). When set, the plan page opened as "
            "/workspace/settings/plan?return=kagura-public shows the workspace's "
            "canonical owner a notice with the signed-in account, the workspace's "
            "plan and a plain link to this address, for 24 hours in that browser "
            "tab. Empty (the default) shows nothing. Needs the plan page "
            "(ENABLE_PLAN_PAGE) to do anything. Must be an absolute https:// URL "
            "with a host (the CHATGPT_APP_URL rules) — anything else fails startup. "
            "Surfaced via GET /api/v1/system/info kagura_public_return_url."
        ),
    )

    @field_validator(
        "chatgpt_app_url",
        "claude_directory_url",
        "connect_help_url",
        "referral_help_url",
        "kagura_public_return_url",
        mode="before",
    )
    @classmethod
    def _check_chatgpt_app_url(cls, v: Any, info: ValidationInfo) -> Any:
        """Trim whitespace; refuse anything the web UI could not link to safely.

        The value is rendered as a link on public-facing pages, so only an
        absolute ``https://`` URL with a host passes (no ``http:``, no
        ``javascript:``, no relative or host-less value). Empty stays empty
        (= no link). Shared by CHATGPT_APP_URL, CLAUDE_DIRECTORY_URL,
        CONNECT_HELP_URL, REFERRAL_HELP_URL and KAGURA_PUBLIC_RETURN_URL; the
        message names the setting that failed.
        """
        if v is None:
            return ""
        if not isinstance(v, str):
            return v
        v = v.strip()
        if not v:
            return ""
        error = f"{str(info.field_name).upper()} must be an absolute https:// URL with a host"
        # No whitespace or control characters anywhere: the value is rendered
        # as is, so what passes here must be what the browser parses.
        if any(c.isspace() or not c.isprintable() for c in v):
            raise ValueError(error)
        try:
            parsed = urlparse(v)
            _ = parsed.port  # raises on a non-numeric or out-of-range port
        except ValueError as exc:
            raise ValueError(error) from exc
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            # A plain DNS name or IPv4 address: the browser refuses other host
            # characters, so the UI would silently show no link.
            or not re.fullmatch(r"[a-z0-9.-]+", parsed.hostname)
            # No userinfo: ``https://a.example@b.example`` reads as one host
            # and opens another.
            or parsed.username is not None
            or parsed.password is not None
        ):
            raise ValueError(error)
        return v

    # Workspace Governance (Issue #1113)
    require_dual_control_force_transfer: bool = Field(
        default=False,
        description="Require a second, distinct system admin to approve a break-glass "
        "ownership force-transfer before it commits (four-eyes). When False (default), "
        "force-transfer commits immediately as today. Enabling this needs >=2 system "
        "admins — with only one, no force-transfer can be approved.",
    )

    # In-process Stripe billing settings removed (#1096): the OSS backend is
    # Stripe-agnostic. Entitlement arrives via the internal billing endpoint
    # (BILLING_SERVICE_TOKEN-authed); no Stripe SDK, keys, or webhook secret here.

    # Transactional email (Issue #478 — unblocks #469's OAuth confirm-email path)
    email_provider: Literal["logging", "resend"] = Field(
        default="logging",
        description=(
            "Active EmailService backend. 'logging' writes structured log "
            "lines for ops to forward manually (closed-beta default). "
            "'resend' delivers via Resend (requires resend_api_key). "
            "Pydantic rejects other values at boot, so EMAIL_PROVIDER typos "
            "fail loudly instead of silently falling back to logging."
        ),
    )
    resend_api_key: str | None = Field(
        default=None,
        description="Resend API key (required when email_provider='resend')",
    )
    resend_from_email: str = Field(
        default="noreply@kagura-ai.com",
        description=(
            "From address for transactional email. Must match a verified "
            "sending domain on Resend; otherwise sends 403."
        ),
    )
    resend_dpa_accepted_at: datetime | None = Field(
        default=None,
        description=(
            "ISO 8601 timestamp when ops accepted the Resend Data Processing "
            "Addendum (https://resend.com/legal/dpa). Required when "
            "email_provider='resend' as a defense-in-depth GDPR Art.28 control: "
            "without an accepted DPA on record, Resend cannot legally process "
            "personal data on our behalf, so the boot-time validator refuses "
            "to start the app."
        ),
    )

    # Email + password sign-in (Issue #1678): lifetimes of the single-use
    # links sent by email. Short for anything that sets a password.
    password_reset_token_ttl_minutes: int = Field(
        default=30,
        ge=1,
        le=24 * 60,
        description="Lifetime of a password-reset link (minutes).",
    )
    set_password_token_ttl_minutes: int = Field(
        default=30,
        ge=1,
        le=24 * 60,
        description="Lifetime of a set-a-password link for a signed-in user (minutes).",
    )
    verify_email_token_ttl_hours: int = Field(
        default=24,
        ge=1,
        le=7 * 24,
        description="Lifetime of an email-verification link (hours).",
    )
    # Issue #1734: the email sign-up link creates an account, so it is short.
    email_signup_link_ttl_minutes: int = Field(
        default=60,
        ge=1,
        le=24 * 60,
        description="Lifetime of an email sign-up link (minutes, at most 24 hours).",
    )
    # Security-change notification emails (Issue #1752): the first occurrences
    # of an event for a user are emailed at once; later ones in the window go
    # out as one digest when it closes (checked every minute). At most an
    # hour, so a buffered occurrence is never held back for long.
    security_notification_window_seconds: int = Field(
        default=600,
        ge=60,
        le=60 * 60,
        description=(
            "Coalescing window for security-change notification emails (seconds). "
            "The first 3 occurrences of an event for a user in a window are emailed "
            "at once; later ones are sent as one digest when the window closes."
        ),
    )

    # Memory Analysis allowlist (Issue #496) — kill switch.
    # Empty (default) → feature 403 globally. Comma-separated UUIDs → only listed
    # workspaces can run analyses. Env: ANALYSIS_ENABLED_WORKSPACE_IDS.
    # Production deploy starts empty; ops adds the kagura-dev workspace UUID first
    # then expands gradually. Survives the new tier+quota+BYOK gates so a single
    # env edit can stop all runs in production. v1.5 で撤去予定.
    analysis_enabled_workspace_ids: str = Field(
        default="",
        description=(
            "Comma-separated workspace UUIDs allowed to run memory analyses. "
            "Empty = feature OFF globally (Issue #496 kill switch). "
            "Populated = only listed workspaces. v1.5 で撤去予定."
        ),
    )

    @property
    def analysis_enabled_workspace_ids_list(self) -> list[str]:
        """Parse comma-separated UUIDs into a list of lowercase strings.

        Returns empty list when the setting is empty/whitespace, which the
        gate translates into "feature 403 globally" (kill switch active).
        UUIDs are kept as strings here; the gate compares them against
        ``str(workspace_id).lower()`` so neither side has to construct UUID
        objects on the hot path. Lower-casing both sides defends against
        ops setting upper-case UUIDs in the env var (Python's ``str(UUID)``
        always emits lower-case hex), which would otherwise silent-fail
        with a permanent 403.
        """
        return [
            s.strip().lower() for s in self.analysis_enabled_workspace_ids.split(",") if s.strip()
        ]

    # Memory Analysis run-size cap (Issue #1244).
    # The pipeline materializes every matching vector into one in-RAM numpy
    # matrix and runs UMAP/KMeans inside the API process (the Option B
    # analysis-worker externalization is not yet implemented), so run size
    # directly bounds API-container memory/CPU. Default 10_000 = the
    # basic-tier memory_limit (plan_tiers.py); ~10k × 3072 dims × 4 B
    # ≈ 123 MB float32 plus UMAP's kNN working set — tolerable for one run,
    # and the #1240 one-running-run index plus the 3/day quota bound
    # concurrency. Env: ANALYSIS_MAX_MEMORY_COUNT.
    analysis_max_memory_count: int = Field(
        default=10_000,
        ge=1,
        description=(
            "Hard cap on memories per Memory Analysis run. Contexts above "
            "this are rejected at preview and start (422 naming the limit). "
            "Self-host operators with larger containers may raise it. "
            "Must be >= 1 — a zero/negative value would brick the feature "
            "at runtime with a misleading message, so it fails at boot."
        ),
    )

    # BM25 IDF Drift (Issue #343, #378)
    bm25_drift_cron_enabled: bool = Field(
        default=False,
        description="Enable BM25 IDF drift cron in production (Issue #378)",
    )
    # #1969: the capacity-over purge rolls out in three stages — stamping
    # (always on, it only writes ``workspaces.capacity_locked_since``), the
    # "N days left" mails, then the deletion itself. Turn the second on only
    # once stamping has run in production, and the third only once the mails
    # have gone out for a full cycle, so no workspace is deleted unwarned.
    capacity_purge_notice_enabled: bool = Field(
        default=False,
        description="Send the capacity-over countdown and completion e-mails (#1969)",
    )
    capacity_purge_enabled: bool = Field(
        default=False,
        description="Delete the data of workspaces over the Free capacity for 30 days (#1969)",
    )

    # #3166: retention and suspension of the audit trails, and operation
    # history for every workspace. Defaults keep the earlier behaviour.
    operation_history_retention_days: int = Field(
        default=DEFAULT_OPERATION_HISTORY_RETENTION_DAYS,
        ge=OPERATION_HISTORY_MIN_RETENTION_DAYS,
        le=AUDIT_TRAIL_MAX_RETENTION_DAYS,
        description=(
            "Days every workspace keeps its operation history before the add-on "
            "bonus (#3166). The read API hides older rows and the daily 05:10 UTC "
            "purge deletes them. At least 30 (the append-only trigger refuses "
            "deleting rows newer than 29 days of a live workspace)."
        ),
    )
    audit_log_retention_days: int = Field(
        default=0,
        ge=0,
        le=AUDIT_TRAIL_MAX_RETENTION_DAYS,
        description=(
            "Days audit_logs rows are kept (#3166). 0 keeps every row. Otherwise "
            "at least 90: the daily 05:25 UTC purge deletes older rows, except "
            "the actions code reads back as state (erasure records, e-mail "
            "sync records, context creator transfers, member key provisioning)."
        ),
    )
    audit_retention_purges_suspended: bool = Field(
        default=False,
        description=(
            "Hold every retention purge of the audit trails (#3166): the "
            "operation history purge, the audit_logs purge and the sync "
            "activity prune skip their runs. Account erasure is not stopped."
        ),
    )
    operation_history_all_workspaces: bool = Field(
        default=False,
        description=(
            "Record and show operation history for every workspace whatever "
            "its plan (#3166): every tier gets the operation_history feature."
        ),
    )

    # #3166: the stdout mirror of the audit trails (``services.audit_mirror``).
    audit_stdout_mirror: str = Field(
        default="",
        description=(
            "Audit trails mirrored to stdout as one JSON line per stored row "
            "(#3166): a comma-separated subset of audit_logs, operation_history "
            "and access_events. Empty (default): off. The lines carry the export "
            "envelope (identifiers only) under logger kagura.audit. Any trail "
            "requires a non-default AUDIT_HMAC_KEY"
        ),
    )

    @field_validator("audit_stdout_mirror")
    @classmethod
    def _parse_audit_stdout_mirror(cls, value: str) -> str:
        """Comma-separated trail names; blanks stripped, an unknown name refuses
        startup (#3166). Normalised to the sorted names joined by commas."""
        names = {part.strip() for part in value.split(",") if part.strip()}
        unknown = names.difference(AUDIT_STDOUT_MIRROR_TRAILS)
        if unknown:
            raise ValueError(
                f"AUDIT_STDOUT_MIRROR names unknown trail(s) {', '.join(sorted(unknown))}; "
                f"allowed: {', '.join(AUDIT_STDOUT_MIRROR_TRAILS)}"
            )
        return ",".join(sorted(names))

    @property
    def audit_stdout_mirror_trails(self) -> frozenset[str]:
        """The trails ``AUDIT_STDOUT_MIRROR`` names (empty: the mirror is off)."""
        return frozenset(name for name in self.audit_stdout_mirror.split(",") if name)

    @model_validator(mode="after")
    def _refuse_audit_mirror_with_placeholder_key(self) -> "Settings":
        """The mirror needs a private ``AUDIT_HMAC_KEY`` (#3166).

        A mirrored line carries an address only as its keyed hash; under the
        shipped public key anyone reading the log platform could test guessed
        addresses offline. In every environment, as MEMORY_ACCESS_EVENTS_PEOPLE
        (#3165). The message names the variables, never the value.
        """
        if self.audit_stdout_mirror and is_placeholder_secret(str(self.audit_hmac_key)):
            raise ValueError(
                "AUDIT_STDOUT_MIRROR requires a private AUDIT_HMAC_KEY "
                "(openssl rand -hex 32): the default key is public"
            )
        return self

    @field_validator("audit_log_retention_days")
    @classmethod
    def _audit_log_retention_minimum(cls, value: int) -> int:
        """0 (keep) or at least ``AUDIT_LOG_MIN_RETENTION_DAYS`` (#3166)."""
        if 0 < value < AUDIT_LOG_MIN_RETENTION_DAYS:
            raise ValueError(
                "AUDIT_LOG_RETENTION_DAYS must be 0 (keep every row) or at least "
                f"{AUDIT_LOG_MIN_RETENTION_DAYS} days"
            )
        return value

    # #3166: the audit reader token, a read-only service credential accepted by
    # GET /api/v1/audit/export only (every SYSTEM_ADMIN_MODE, off included).
    # Empty: the export admits system admins only. Use: openssl rand -hex 32.
    audit_reader_token: str = Field(
        default="",
        repr=False,
        description=(
            "Bearer credential of an audit shipper: reads GET /api/v1/audit/export "
            "and nothing else, in every SYSTEM_ADMIN_MODE; empty means no reader "
            "credential (#3166)"
        ),
    )
    audit_reader_token_previous: str = Field(
        default="",
        repr=False,
        description=(
            "Comma-separated earlier audit reader tokens still accepted during a "
            "rotation; remove them once the shipper uses the new one"
        ),
    )
    audit_reader_allowed_cidrs: str = Field(
        default="",
        description=(
            "Comma-separated CIDR ranges whose client addresses may use the audit "
            "reader token; a matching token from any other address gets 404. Empty "
            "allows every address (the token is still required). The address is "
            "request.client.host: behind a proxy, set FORWARDED_ALLOW_IPS."
        ),
    )

    @field_validator("audit_reader_allowed_cidrs")
    @classmethod
    def _validate_audit_reader_cidrs(cls, value: str) -> str:
        """Refuse a malformed range at startup rather than allowing nobody (#3166)."""
        _parse_cidrs(value)
        return value

    @property
    def audit_reader_allowed_networks(
        self,
    ) -> tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]:
        """Parsed ``audit_reader_allowed_cidrs``."""
        return _parse_cidrs(self.audit_reader_allowed_cidrs)

    @property
    def audit_reader_previous_tokens(self) -> tuple[str, ...]:
        """The accepted earlier reader tokens, current one and blanks dropped."""
        return split_previous_secrets(self.audit_reader_token_previous, self.audit_reader_token)

    @model_validator(mode="after")
    def _check_audit_reader_token(self) -> "Settings":
        """Guard the audit reader token like a service credential (#3166).

        A token with a blank (or, for the current one, a comma) could never be
        presented or would split, so it refuses startup everywhere. Under
        ENVIRONMENT=production the current token and every previous one must
        be a private value of at least the secret guard's minimum length and
        their own: not the system-admin service credential (current or
        previous), the billing, worker or edge-reporter token. Optional, so not
        in ``_PRODUCTION_SECRET_FIELDS`` (an empty value is fine). Values are
        never echoed, only env names and counts.
        """
        current = self.audit_reader_token
        previous = [part.strip() for part in self.audit_reader_token_previous.split(",")]
        previous = [entry for entry in previous if entry]
        if any(ch.isspace() or ch == "," for ch in current):
            raise ValueError(
                "AUDIT_READER_TOKEN must not contain blanks or a comma: use openssl rand -hex 32."
            )
        if any(any(ch.isspace() for ch in entry) for entry in previous):
            raise ValueError(
                "AUDIT_READER_TOKEN_PREVIOUS entries must not contain blanks: use "
                "openssl rand -hex 32."
            )
        if previous and not current:
            logger.warning(
                "AUDIT_READER_TOKEN_PREVIOUS is set but AUDIT_READER_TOKEN is empty: no "
                "reader token is accepted until AUDIT_READER_TOKEN is set."
            )
        if current and current in previous:
            logger.warning(
                "AUDIT_READER_TOKEN_PREVIOUS repeats AUDIT_READER_TOKEN; that entry is ignored."
            )
        if current and self.audit_reader_previous_tokens:
            logger.warning(
                "AUDIT_READER_TOKEN_PREVIOUS holds %d earlier audit reader token(s) that "
                "still read the audit export: remove it once the shipper uses "
                "AUDIT_READER_TOKEN (docs/ops/audit-trails.md, 'Audit reader token').",
                len(self.audit_reader_previous_tokens),
            )
        if not self.is_production:
            return self
        refused: list[str] = []
        if current and (
            is_placeholder_secret(current) or len(current) < _PRODUCTION_SECRET_MIN_LEN
        ):
            refused.append("AUDIT_READER_TOKEN")
        if any(
            is_placeholder_secret(entry) or len(entry) < _PRODUCTION_SECRET_MIN_LEN
            for entry in previous
        ):
            refused.append("AUDIT_READER_TOKEN_PREVIOUS")
        if refused:
            raise ValueError(
                "ENVIRONMENT=production refuses development-default or short audit reader "
                f"tokens: {', '.join(refused)}. Set each to a private value of at least "
                f"{_PRODUCTION_SECRET_MIN_LEN} characters (openssl rand -hex 32) and restart."
            )
        others = {
            self.system_admin_service_token,
            *(part.strip() for part in self.system_admin_service_token_previous.split(",")),
            self.billing_service_token,
            self.worker_service_token,
            self.mcp_public_domains_tls_reporter_token,
        } - {""}
        if others.intersection([current, *previous]):
            raise ValueError(
                "ENVIRONMENT=production refuses an AUDIT_READER_TOKEN (or a previous one) "
                "equal to another service credential (SYSTEM_ADMIN_SERVICE_TOKEN, "
                "BILLING_SERVICE_TOKEN, WORKER_SERVICE_TOKEN, "
                "MCP_PUBLIC_DOMAINS_TLS_REPORTER_TOKEN): each must be its own value "
                "(openssl rand -hex 32)."
            )
        return self

    bm25_reveal_rate_limit_per_hour: int = Field(
        default=10,
        description="Max BM25 reveal-terms calls per user per hour (Issue #377)",
    )

    # Plan Tier Overrides (environment variable customization for OSS deployments)
    plan_free_max_contexts: int | None = Field(
        default=None, description="Override FREE plan max contexts per workspace"
    )
    plan_free_memory_limit: int | None = Field(
        default=None, description="Override FREE plan memory limit"
    )
    plan_free_mcp_calls_per_day: int | None = Field(
        default=None, description="Override FREE plan MCP calls/day"
    )
    plan_basic_max_contexts: int | None = Field(
        default=None, description="Override BASIC plan max contexts per workspace"
    )
    plan_basic_memory_limit: int | None = Field(
        default=None, description="Override BASIC plan memory limit"
    )
    plan_basic_mcp_calls_per_day: int | None = Field(
        default=None, description="Override BASIC plan MCP calls/day"
    )
    plan_pro_max_contexts: int | None = Field(
        default=None, description="Override PRO plan max contexts per workspace"
    )
    plan_pro_memory_limit: int | None = Field(
        default=None, description="Override PRO plan memory limit"
    )
    plan_pro_mcp_calls_per_day: int | None = Field(
        default=None, description="Override PRO plan MCP calls/day"
    )
    plan_free_storage_limit_bytes: int | None = Field(
        default=None, description="Override FREE plan file-storage hard cap (bytes, Issue #485)"
    )
    plan_basic_storage_limit_bytes: int | None = Field(
        default=None, description="Override BASIC plan file-storage hard cap (bytes, Issue #485)"
    )
    plan_pro_storage_limit_bytes: int | None = Field(
        default=None, description="Override PRO plan file-storage hard cap (bytes, Issue #485)"
    )
    plan_free_sleep_enabled_contexts_limit: int | None = Field(
        default=None,
        description="Override FREE plan sleep-enabled contexts cap (Issue #560; default 0)",
    )
    plan_basic_sleep_enabled_contexts_limit: int | None = Field(
        default=None,
        description="Override BASIC plan sleep-enabled contexts cap (Issue #560; default 0)",
    )
    plan_pro_sleep_enabled_contexts_limit: int | None = Field(
        default=None,
        description="Override PRO plan sleep-enabled contexts cap (Issue #560; default 3)",
    )
    # Issue #709: Per-workspace BYOK embedding spend caps (USD). ``None`` =
    # use the dataclass default in ``plan_tiers.py``. Float because the cap
    # is a USD value (allows sub-dollar caps for Free tier).
    plan_free_embedding_daily_cap_usd: float | None = Field(
        default=None,
        description="Override FREE plan daily embedding spend cap in USD (Issue #709; default 0.50)",
    )
    plan_free_embedding_monthly_cap_usd: float | None = Field(
        default=None,
        description="Override FREE plan monthly embedding spend cap in USD (Issue #709; default 15.0)",
    )
    plan_basic_embedding_daily_cap_usd: float | None = Field(
        default=None,
        description="Override BASIC plan daily embedding spend cap in USD (Issue #709; default 2.0)",
    )
    plan_basic_embedding_monthly_cap_usd: float | None = Field(
        default=None,
        description="Override BASIC plan monthly embedding spend cap in USD (Issue #709; default 60.0)",
    )
    plan_pro_embedding_daily_cap_usd: float | None = Field(
        default=None,
        description="Override PRO plan daily embedding spend cap in USD (Issue #709; default 10.0)",
    )
    plan_pro_embedding_monthly_cap_usd: float | None = Field(
        default=None,
        description="Override PRO plan monthly embedding spend cap in USD (Issue #709; default 300.0)",
    )
    # Issue #1548: XL ("Pro Max", key ``promax``) overrides — same knobs as the
    # other tiers, under the ``PLAN_PROMAX_*`` prefix.
    plan_promax_max_contexts: int | None = Field(
        default=None, description="Override PROMAX plan max contexts per workspace"
    )
    plan_promax_memory_limit: int | None = Field(
        default=None, description="Override PROMAX plan memory limit"
    )
    plan_promax_mcp_calls_per_day: int | None = Field(
        default=None, description="Override PROMAX plan MCP calls/day"
    )
    plan_promax_storage_limit_bytes: int | None = Field(
        default=None, description="Override PROMAX plan file-storage hard cap (bytes, Issue #485)"
    )
    plan_promax_sleep_enabled_contexts_limit: int | None = Field(
        default=None,
        description="Override PROMAX plan sleep-enabled contexts cap (Issue #560; default 15)",
    )
    plan_promax_embedding_daily_cap_usd: float | None = Field(
        default=None,
        description="Override PROMAX plan daily embedding spend cap in USD (Issue #709; default 50.0)",
    )
    plan_promax_embedding_monthly_cap_usd: float | None = Field(
        default=None,
        description=(
            "Override PROMAX plan monthly embedding spend cap in USD (Issue #709; default 1500.0)"
        ),
    )
    # Issue #1549: memories created per workspace per UTC day. ``None`` = the
    # dataclass default in ``plan_tiers.py``; ``0`` = the tier cannot create
    # memories (zero-floor, #569), NOT unlimited — set a huge value for no cap.
    plan_free_memories_per_day: int | None = Field(
        default=None,
        description="Override FREE plan memories created/day (Issue #1549; default 50)",
    )
    plan_basic_memories_per_day: int | None = Field(
        default=None,
        description="Override BASIC plan memories created/day (Issue #1549; default 300)",
    )
    plan_pro_memories_per_day: int | None = Field(
        default=None,
        description="Override PRO plan memories created/day (Issue #1549; default 2000)",
    )
    plan_promax_memories_per_day: int | None = Field(
        default=None,
        description="Override PROMAX plan memories created/day (Issue #1549; default 10000)",
    )
    # #3260: daily creation limit resets (``services.daily_limit_reset``). A
    # workspace owner or admin may raise the current UTC day's
    # ``memories_per_day`` allowance by AMOUNT in a workspace on the PLANS
    # listed; the workspace OWNER's account may be counted at most COUNT uses
    # in total, across every workspace it owns or has owned, during the first
    # DAYS days after that account was created, to the end of the UTC day on
    # which they end.
    # COUNT 0 (default): the feature is off. Ceilings: the day's extra
    # allowance is a 32-bit column that holds up to COUNT x AMOUNT (at most
    # 10**9 here), and the window end must stay a valid date (100 years).
    daily_limit_reset_count: int = Field(
        default=0,
        ge=0,
        le=1_000,
        description=(
            "Daily creation limit resets an account gets in total, across every "
            "workspace it owns (#3260); 0 (default) turns the feature off"
        ),
    )
    daily_limit_reset_amount: int | None = Field(
        default=None,
        ge=1,
        le=1_000_000,
        description=(
            "Creations one daily limit reset adds to the current UTC day's "
            "allowance (#3260); required when DAILY_LIMIT_RESET_COUNT is above 0"
        ),
    )
    daily_limit_reset_days: int | None = Field(
        default=None,
        ge=1,
        le=36_500,
        description=(
            "Days after the workspace owner's registration (account creation) "
            "during which the owner's daily limit resets can be used, to the end "
            "of the UTC day on which they end (#3260); "
            "required when DAILY_LIMIT_RESET_COUNT is above 0"
        ),
    )
    daily_limit_reset_plans: str = Field(
        default="free",
        description=(
            "Comma-separated plan keys whose workspaces get daily limit resets "
            "(#3260); default the lowest tier"
        ),
    )

    @field_validator("daily_limit_reset_plans")
    @classmethod
    def _parse_daily_limit_reset_plans(cls, value: str) -> str:
        """Comma-separated plan keys; blanks stripped, an unknown key refuses
        startup (#3260). Normalised to the keys in tier order."""
        names = {part.strip().lower() for part in value.split(",") if part.strip()}
        unknown = names.difference(_PLAN_OVERRIDE_TIERS)
        if unknown:
            raise ValueError(
                f"DAILY_LIMIT_RESET_PLANS names unknown plan(s) {', '.join(sorted(unknown))}; "
                f"allowed: {', '.join(_PLAN_OVERRIDE_TIERS)}"
            )
        return ",".join(tier for tier in _PLAN_OVERRIDE_TIERS if tier in names)

    @model_validator(mode="after")
    def _require_daily_limit_reset_shape(self) -> "Settings":
        """A positive DAILY_LIMIT_RESET_COUNT needs an amount, a window and at
        least one plan (#3260); the message names the variables."""
        if self.daily_limit_reset_count > 0:
            missing = [
                name
                for name, value in (
                    ("DAILY_LIMIT_RESET_AMOUNT", self.daily_limit_reset_amount),
                    ("DAILY_LIMIT_RESET_DAYS", self.daily_limit_reset_days),
                    ("DAILY_LIMIT_RESET_PLANS", self.daily_limit_reset_plans or None),
                )
                if value is None
            ]
            if missing:
                raise ValueError("DAILY_LIMIT_RESET_COUNT above 0 requires " + ", ".join(missing))
        return self

    @property
    def daily_limit_reset_plan_keys(self) -> frozenset[str]:
        """The plan keys ``DAILY_LIMIT_RESET_PLANS`` names (#3260)."""
        return frozenset(name for name in self.daily_limit_reset_plans.split(",") if name)

    # Issue #3091: the stored-turn pool per tier. ``None`` = follow the tier's
    # memory value (its override when set, else the code default).
    plan_free_turn_memory_limit: int | None = Field(
        default=None,
        description="Override FREE plan live stored turns (Issue #3091; default: the memory limit)",
    )
    plan_basic_turn_memory_limit: int | None = Field(
        default=None,
        description="Override BASIC plan live stored turns (Issue #3091; default: the memory limit)",
    )
    plan_pro_turn_memory_limit: int | None = Field(
        default=None,
        description="Override PRO plan live stored turns (Issue #3091; default: the memory limit)",
    )
    plan_promax_turn_memory_limit: int | None = Field(
        default=None,
        description=(
            "Override PROMAX plan live stored turns (Issue #3091; default: the memory limit)"
        ),
    )
    plan_free_turns_per_day: int | None = Field(
        default=None,
        description="Override FREE plan stored turns/day (Issue #3091; default: memories/day)",
    )
    plan_basic_turns_per_day: int | None = Field(
        default=None,
        description="Override BASIC plan stored turns/day (Issue #3091; default: memories/day)",
    )
    plan_pro_turns_per_day: int | None = Field(
        default=None,
        description="Override PRO plan stored turns/day (Issue #3091; default: memories/day)",
    )
    plan_promax_turns_per_day: int | None = Field(
        default=None,
        description="Override PROMAX plan stored turns/day (Issue #3091; default: memories/day)",
    )
    # Issue #661's ``plan_*_max_owned_workspaces`` env overrides were removed
    # in #675 — the cap is per-user (``users.workspace_slot_bonus``). #1550
    # lets the tier GRANT extra slots instead (``PLAN_<KEY>_OWNED_WORKSPACE_GRANT``);
    # the highest tier among the user's owned workspaces applies. ``None`` =
    # dataclass default (free 0 / basic 0 / pro 2 / promax 19 → caps 1/1/3/20).
    plan_free_owned_workspace_grant: int | None = Field(
        default=None,
        description="Override FREE plan owned-workspace slot grant (Issue #1550; default 0)",
    )
    plan_basic_owned_workspace_grant: int | None = Field(
        default=None,
        description="Override BASIC plan owned-workspace slot grant (Issue #1550; default 0)",
    )
    plan_pro_owned_workspace_grant: int | None = Field(
        default=None,
        description="Override PRO plan owned-workspace slot grant (Issue #1550; default 2)",
    )
    plan_promax_owned_workspace_grant: int | None = Field(
        default=None,
        description="Override PROMAX plan owned-workspace slot grant (Issue #1550; default 19)",
    )

    @field_validator(*PLAN_LIMIT_OVERRIDE_FIELDS)
    @classmethod
    def _plan_limit_override_not_negative(
        cls, v: float | None, info: ValidationInfo
    ) -> float | None:
        """Refuse a negative plan limit override at startup (#3112).

        ``0`` keeps its zero-floor meaning (the tier does not have it); there
        is no "unlimited" value, an operator sets a large one instead.
        """
        if v is not None and v < 0:
            name = (info.field_name or "").upper()
            raise ValueError(
                f"{name} must be 0 or more (got {v}). 0 means the tier does not have it; "
                "for no practical cap set a large value."
            )
        return v

    enforce_workspace_cap: bool = Field(
        default=False,
        description=(
            "Issue #661 / #675 rollout gate. When False (default), workspace "
            "creation is allowed unconditionally but a structured warn log "
            "is emitted whenever a user is over their effective cap "
            "(1 + workspace_slot_bonus + highest owned tier's "
            "owned_workspace_grant, #1550). Flip to True once the cleanup "
            "window closes — tracked in #677 (sub-C: TOCTOU + enforce flip)."
        ),
    )
    # Issue #2918: what happens to an owner's excess owned workspaces when a
    # paid contract ends or a grant or the slot bonus goes down. ``off``
    # (default): the triggers, gates, sweep and account routes run no
    # statement on the slot tables, so the code may run before their
    # migration (account erasure and user deletion still delete the subject's
    # rows when the tables exist, the operator CLI reads and writes them, and
    # the admin plan route locks its workspace row in every mode). ``shadow``:
    # the triggers log what they would suspend, resume rows that should
    # resume, and the gates ignore the rows. ``enforce``: excess owned
    # workspaces are suspended (data kept) and resumed when slots return.
    # Read through ``services.workspace_slots.workspace_slot_mode()``.
    workspace_slot_suspension: Literal["off", "shadow", "enforce"] = Field(
        default="off",
        description=(
            "Workspace slot suspension (Issue #2918): off (default), shadow (log only) "
            "or enforce (suspend owned workspaces beyond the allowance). enforce "
            "requires ENFORCE_WORKSPACE_CAP=true"
        ),
    )

    @field_validator("workspace_slot_suspension", mode="before")
    @classmethod
    def _strip_workspace_slot_suspension(cls, v: Any) -> Any:
        """Trim whitespace only; the ``Literal`` refuses anything else (#2918).

        An empty value refuses startup rather than meaning ``off``, and case
        is not folded (``Enforce`` refuses), as ``SYSTEM_ADMIN_MODE`` does.
        """
        return v.strip() if isinstance(v, str) else v

    @model_validator(mode="after")
    def _validate_workspace_slot_suspension(self) -> "Settings":
        """``enforce`` needs the owned-workspace cap enforced as well (#2918),
        and ``shadow`` / ``enforce`` need grants that never decrease along the
        plan order.

        Rule: while suspension is enforced, creating a workspace beyond the
        allowance is refused as well (``ENFORCE_WORKSPACE_CAP``), so the
        allowance bounds the active workspaces both ways.
        """
        if self.workspace_slot_suspension == "enforce" and not self.enforce_workspace_cap:
            raise ValueError(
                "WORKSPACE_SLOT_SUSPENSION=enforce requires ENFORCE_WORKSPACE_CAP=true "
                "(docs/ops/workspace-slots.md)."
            )
        if self.workspace_slot_suspension != "off":
            # A plan change is "non-decreasing" (deferrable without the owner
            # lock) when the new tier's grant is not below the old one; that
            # holds for the allowance only while grants never decrease along
            # the tier order, because the allowance takes the grant of the
            # highest tier owned.
            grants = [
                (name, override if override is not None else default)
                for (name, default), override in zip(
                    _DEFAULT_OWNED_WORKSPACE_GRANTS.items(),
                    (
                        self.plan_free_owned_workspace_grant,
                        self.plan_basic_owned_workspace_grant,
                        self.plan_pro_owned_workspace_grant,
                        self.plan_promax_owned_workspace_grant,
                    ),
                    strict=True,
                )
            ]
            for (lower, lower_grant), (higher, higher_grant) in zip(
                grants, grants[1:], strict=False
            ):
                if higher_grant < lower_grant:
                    raise ValueError(
                        f"WORKSPACE_SLOT_SUSPENSION={self.workspace_slot_suspension} needs "
                        "owned-workspace grants that never decrease along the plan order: "
                        f"PLAN_{higher.upper()}_OWNED_WORKSPACE_GRANT ({higher_grant}) is below "
                        f"PLAN_{lower.upper()}_OWNED_WORKSPACE_GRANT ({lower_grant})."
                    )
        return self

    # Plan Display Names (customizable for SaaS forks)
    plan_free_display_name: str | None = Field(
        default=None, description="Display name for FREE tier (default: S)"
    )
    plan_basic_display_name: str | None = Field(
        default=None, description="Display name for BASIC tier (default: M)"
    )
    plan_pro_display_name: str | None = Field(
        default=None, description="Display name for PRO tier (default: L)"
    )
    plan_promax_display_name: str | None = Field(
        default=None, description="Display name for PROMAX tier (default: XL)"
    )

    # Issue #1559: replace a tier's ``features`` set wholesale (comma-separated,
    # whitespace-tolerant). Validated against ``config.plan_tiers.KNOWN_FEATURES``
    # when ``get_settings()`` first builds the settings — an unknown name
    # refuses to boot. ``None`` or
    # blank = the dataclass default. Lets a self-host re-enable the XL-only
    # ``resources`` / ``connectors`` / ``public_contexts`` (#1551) on a lower
    # tier. Every set must keep ``secret_store``; ``resources`` requires
    # ``public_contexts``.
    plan_free_features: str | None = Field(
        default=None,
        description="Override FREE plan feature set, comma-separated (Issue #1559)",
    )
    plan_basic_features: str | None = Field(
        default=None,
        description="Override BASIC plan feature set, comma-separated (Issue #1559)",
    )
    plan_pro_features: str | None = Field(
        default=None,
        description="Override PRO plan feature set, comma-separated (Issue #1559)",
    )
    plan_promax_features: str | None = Field(
        default=None,
        description="Override PROMAX plan feature set, comma-separated (Issue #1559)",
    )

    # Usage warning thresholds (Issue #48)
    usage_warning_threshold: float = Field(
        default=0.80, description="Usage warning threshold (0.0-1.0)"
    )
    usage_critical_threshold: float = Field(
        default=0.95, description="Usage critical threshold (0.0-1.0)"
    )

    # Object Storage — S3-compatible backend (Issue #485 R2; generalized #994).
    # All five credential settings accept STORAGE_* (canonical), S3_*, and R2_*
    # (legacy) env vars via AliasChoices. The canonical name is listed FIRST so
    # it wins when more than one is set; R2_* is kept so existing prod deploys
    # (which set only R2_*) work unchanged. `Settings` uses extra="ignore", so
    # dropping the r2_* alias would SILENTLY ignore prod's R2_* env -> empty
    # endpoint -> the upload path 502s with no load-time error (#994 gate1 risk).
    storage_backend_type: Literal["r2", "s3", "minio", "s3-compatible", "aws"] = Field(
        default="r2",
        description=(
            "Object-storage backend discriminator. All use the same "
            "S3-compatible client; only the endpoint (and, for 'aws', the "
            "region) differs. Default 'r2' preserves the managed-cloud deploy "
            "(Cloudflare R2). Self-hosters set 'minio' / 's3' / 'aws'. Pydantic "
            "rejects other values at boot, so STORAGE_BACKEND_TYPE typos fail "
            "loudly instead of 502-ing on the first upload."
        ),
    )
    storage_region: str = Field(
        default="auto",
        validation_alias=AliasChoices("storage_region", "s3_region", "r2_region"),
        description=(
            "S3 region. 'auto' (default) is correct for R2 and MinIO (both "
            "ignore it). Set the bucket's real region (e.g. 'us-east-1') for an "
            "'aws' backend, where SigV4 needs it."
        ),
    )
    storage_account_id: str = Field(
        default="",
        validation_alias=AliasChoices("storage_account_id", "s3_account_id", "r2_account_id"),
        description="S3-compatible account ID (R2 account ID; unused by AWS S3 / MinIO)",
    )
    storage_access_key_id: str = Field(
        default="",
        validation_alias=AliasChoices(
            "storage_access_key_id", "s3_access_key_id", "r2_access_key_id"
        ),
        description="S3-compatible access key ID",
    )
    storage_secret_access_key: str = Field(
        default="",
        validation_alias=AliasChoices(
            "storage_secret_access_key",
            "s3_secret_access_key",
            "r2_secret_access_key",
        ),
        description="S3-compatible secret access key",
    )
    storage_bucket: str = Field(
        default="",
        validation_alias=AliasChoices("storage_bucket", "s3_bucket", "r2_bucket"),
        description="Bucket name (e.g. kagura-memory-files-dev)",
    )
    storage_endpoint_url: str = Field(
        default="",
        validation_alias=AliasChoices("storage_endpoint_url", "s3_endpoint_url", "r2_endpoint_url"),
        description=(
            "S3-compatible endpoint URL. R2: https://<account>.r2.cloudflarestorage.com; "
            "MinIO: http://minio:9000; AWS S3: leave empty for the default region endpoint."
        ),
    )
    file_object_max_size_mb: int = Field(
        default=100, description="Per-file size cap in MB (Issue #485 Phase 1 = 100)"
    )
    presign_put_ttl_seconds: int = Field(
        default=300, description="Presigned PUT URL lifetime in seconds (Issue #485 R4)"
    )
    presign_get_ttl_seconds: int = Field(
        default=300, description="Presigned GET URL lifetime in seconds"
    )
    storage_checksum_binding_enabled: bool = Field(
        default=False,
        validation_alias=AliasChoices(
            "storage_checksum_binding_enabled",
            "s3_checksum_binding_enabled",
            "r2_checksum_binding_enabled",
        ),
        description=(
            "Bind body sha256 to presigned PUT via S3 ChecksumSHA256 (Issue #556). "
            "When True, R2 verifies the body sha256 server-side and rejects "
            "mismatched bytes with HTTP 400 BadDigest — closes the per-workspace "
            "dedup-poisoning gap from #485 Phase 1. REQUIRES the SDK to send the "
            "x-amz-checksum-sha256 header (kagura-memory-python-sdk >= 0.14.0, "
            "FilesClient shipped 2026-05-11); older SDKs (v0.13.x and below) "
            "will fail with 403 SignatureDoesNotMatch. "
            "Default False keeps the Phase 1 behavior so backend can deploy "
            "ahead of SDK rollout — operators flip to True after their tenants "
            "have updated. Plan to default True once SDK adoption stabilizes; "
            "criteria for the upstream default flip and eventual flag removal "
            "are codified in docs/ops/r2-checksum-binding-rollout.md §10 (#577)."
        ),
    )
    allowed_file_content_types: str = Field(
        default=(
            "image/png,image/jpeg,image/gif,application/pdf,"
            "text/plain,text/markdown,text/csv,application/json"
        ),
        description=(
            "Comma-separated MIME allow-list for /api/v1/files/* and the MCP "
            "file tools (Issue #553). Comparison is case-insensitive (RFC 6838). "
            "Empty/whitespace = deny all (fail-closed); rely on the default for "
            "the closed-beta MIME set or override via ALLOWED_FILE_CONTENT_TYPES "
            "to widen / narrow per deployment."
        ),
    )

    @property
    def allowed_file_content_types_set(self) -> set[str]:
        """Parsed allow-list (bare type/subtype, lower-cased). Empty = fail-closed.

        Mirrors ``FileStorageService.reserve_upload``'s parameter-stripping so
        an operator value like ``text/plain; charset=utf-8`` in the env var
        normalizes to ``text/plain`` and matches an upload that strips the
        same parameters at compare time. Boot-time validation
        (``_validate_allowed_file_content_types``) rejects malformed entries
        so this set never contains shapes that would silently never match.
        """
        return {
            normalized
            for s in self.allowed_file_content_types.split(",")
            if (normalized := normalize_media_type(s))
        }

    @model_validator(mode="after")
    def _validate_allowed_file_content_types(self) -> "Settings":
        """Boot-time fail-fast on malformed ``ALLOWED_FILE_CONTENT_TYPES`` entries.

        Empty / whitespace-only entries pass through (filtered out), so
        ``ALLOWED_FILE_CONTENT_TYPES=""`` still resolves to fail-closed
        (empty set, every upload rejected) without crashing the app.
        Malformed shapes (no slash, empty type/subtype, garbage chars) crash
        boot — they would otherwise leak into ``details["allowed"]`` of every
        ``UnsupportedMediaTypeError`` response, exposing the misconfiguration
        to clients without the operator noticing.
        """
        invalid: list[str] = []
        for entry in (self.allowed_file_content_types or "").split(","):
            if not entry.strip():
                continue
            normalized = normalize_media_type(entry)
            if not normalized or not MEDIA_TYPE_RE.match(normalized):
                invalid.append(entry.strip())
        if invalid:
            raise ValueError(
                "ALLOWED_FILE_CONTENT_TYPES has malformed entries "
                f"(must be 'type/subtype'): {invalid!r}"
            )
        return self

    # --- Upload malware scan (Issue #565) -----------------------------------
    # Default off: with FILE_SCAN_ENABLED=false nothing about uploads or
    # downloads changes. On: every confirmed upload is streamed to clamd and
    # its download URL is refused until the scan says clean.
    file_scan_enabled: bool = Field(
        default=False,
        description=(
            "Scan uploaded files with clamd and hold their downloads until the "
            "scan is done (Issue #565). Per process: enable it on every API "
            "process (both colors) at once; the backfill scans what a process "
            "with the switch still off confirmed meanwhile."
        ),
    )
    clamd_host: str = Field(
        default="clamav",
        description=(
            "clamd host. clamd's TCP protocol has no encryption or "
            "authentication: same host or a private network only. clamd must "
            "run with 'AlertExceedsMax yes', otherwise content past its limits "
            "is reported clean without being scanned."
        ),
    )
    clamd_port: int = Field(default=3310, ge=1, le=65535, description="clamd TCP port")
    clamd_connect_timeout_seconds: float = Field(
        default=5.0, gt=0, description="Seconds to wait for a connection to clamd"
    )
    clamd_scan_timeout_seconds: float = Field(
        default=300.0, gt=0, description="Seconds one scan (stream + verdict) may take"
    )
    clamd_stream_max_bytes: int = Field(
        default=100 * 1024 * 1024,
        gt=0,
        description=(
            "Largest file streamed to clamd; keep it at or below clamd's "
            "StreamMaxLength. With scanning on, uploads are capped at the "
            "smaller of this and FILE_OBJECT_MAX_SIZE_MB."
        ),
    )
    file_scan_concurrency: int = Field(
        default=2,
        ge=1,
        description=(
            "Scans one API process runs at once. Total = processes x colors x "
            "this; keep it below clamd's MaxThreads."
        ),
    )
    file_scan_max_attempts: int = Field(
        default=3,
        ge=1,
        description=(
            "Scans of one file that may fail after streaming started before the "
            "file is marked 'error' (blocked, never deleted automatically). "
            "Failures to reach clamd at all do not count."
        ),
    )
    file_scan_backfill_batch: int = Field(
        default=20,
        ge=0,
        description=(
            "Files uploaded before scanning was on that one sweep tick may scan "
            "after the queue of new uploads is empty; 0 turns the backfill off."
        ),
    )
    file_quarantine_retention_days: int = Field(
        default=7,
        ge=1,
        description=(
            "Days an infected file stays listed as blocked before it takes the "
            "normal deletion path. Files the scanner could not check are never "
            "deleted automatically."
        ),
    )
    file_scan_put_expiry_margin_seconds: int = Field(
        default=30,
        ge=0,
        description=(
            "Without checksum binding a file is scanned only after its presigned "
            "PUT URL has expired plus this margin. A host clock ahead of the "
            "storage clock by more than this reopens the window: keep NTP."
        ),
    )

    @model_validator(mode="after")
    def _validate_file_scan(self) -> "Settings":
        """With scanning on, clamd must be named (Issue #565)."""
        if self.file_scan_enabled and not self.clamd_host.strip():
            raise ValueError("FILE_SCAN_ENABLED=true needs CLAMD_HOST")
        return self

    @field_validator("resend_dpa_accepted_at", mode="before")
    @classmethod
    def _coerce_blank_dpa_to_none(cls, v: Any) -> Any:
        """Treat blank/whitespace RESEND_DPA_ACCEPTED_AT as unset.

        Without this, pydantic's strict datetime parser rejects an empty or
        whitespace-only value with "Input should be a valid datetime" before
        the model_validator runs, bypassing the friendly DPA-URL-bearing
        error message in _validate_resend_config. Stripping here mirrors the
        .strip() parity treatment on resend_api_key / resend_from_email.
        """
        if isinstance(v, str) and not v.strip():
            return None
        return v

    @model_validator(mode="after")
    def _validate_resend_config(self) -> "Settings":
        """Fail-fast at Settings load when EMAIL_PROVIDER=resend is misconfigured.

        Without this, EMAIL_PROVIDER=resend with no RESEND_API_KEY would boot
        successfully and only fail at first email send — a delayed failure
        mode that masks deployment-time config errors. Same intent for
        RESEND_FROM_EMAIL: an empty/whitespace value would let the service
        construct, then Resend would reject the first send with an opaque
        4xx. Surfacing both here means misconfig surfaces in the lifespan
        traceback, not in a request handler.
        """
        if self.email_provider == "resend":
            if not (self.resend_api_key or "").strip():
                raise ValueError("EMAIL_PROVIDER=resend requires RESEND_API_KEY to be set")
            if not (self.resend_from_email or "").strip():
                raise ValueError(
                    "EMAIL_PROVIDER=resend requires RESEND_FROM_EMAIL to be a non-empty address"
                )
            if self.resend_dpa_accepted_at is None:
                raise ValueError(
                    "EMAIL_PROVIDER=resend requires RESEND_DPA_ACCEPTED_AT to be set "
                    "(ISO 8601 timestamp when ops accepted the Resend DPA — "
                    "see https://resend.com/legal/dpa)"
                )
        return self

    @property
    def referral_payout_budget_memories(self) -> int:
        """The FREE -> BASIC memory gap under the EFFECTIVE tiers (#1552).

        ``REFERRAL_TOTAL_PAYOUT_BUDGET_MEMORIES`` is the default-tier gap. When
        an operator lowers either tier via ``PLAN_*_MEMORY_LIMIT`` the gap moves
        with it, and so must the budget — a chain sized for the default gap
        would otherwise hand out the whole (smaller) BASIC tier.
        """
        if self.plan_free_memory_limit is None and self.plan_basic_memory_limit is None:
            return REFERRAL_TOTAL_PAYOUT_BUDGET_MEMORIES
        free = (
            self.plan_free_memory_limit
            if self.plan_free_memory_limit is not None
            else _DEFAULT_FREE_MEMORY_LIMIT
        )
        basic = (
            self.plan_basic_memory_limit
            if self.plan_basic_memory_limit is not None
            else _DEFAULT_BASIC_MEMORY_LIMIT
        )
        return basic - free

    @model_validator(mode="after")
    def _validate_referral_payout_budget(self) -> "Settings":
        """Fail-fast when the referral config could close the FREE -> BASIC gap (#1470).

        The per-field ``le=`` bounds cannot express this: they bound each knob
        independently, but the thing that matters is the PRODUCT
        ``max_grants x reward``. At the individual ceilings that product reaches
        10 x 2000 = 20000, more than double the default 9000-memory gap — i.e.
        an operator could hand out the paid tier for free without ever exceeding
        a single field's bound. The gap checked is the EFFECTIVE one
        (``referral_payout_budget_memories``, #1552): env-lowered tiers shrink
        it, so a config that is fine under the defaults can be over budget.

        The formula counts what actually accrues to ONE workspace, which is what
        ``ReferralService._recompute_workspace_bonus`` sums: a user is the
        referee at most once (``UNIQUE(referred_user_id)``) and the referrer up
        to ``max_grants`` times. Using ``max(referrer, referee)`` instead would
        undercount by a whole referee reward and let an in-bounds config close
        the gap anyway.

        Only enforced when the program is enabled, so an OSS deployment that
        never turns referrals on is not forced to keep the numbers coherent.
        """
        if not self.enable_referrals:
            return self
        worst_case = (
            self.referral_max_grants_per_referrer * self.referral_referrer_reward_memories
            + self.referral_referee_reward_memories
        )
        # EXCLUSIVE bound: the budget IS the gap, so equality means a
        # fully-used chain lands exactly ON the BASIC limit — the paid tier,
        # for free. ">=" is what makes "cannot reach BASIC" true rather than
        # "cannot exceed BASIC".
        budget = self.referral_payout_budget_memories
        if budget <= 0:
            # An inverted or flat ladder (BASIC <= FREE) has no gap to protect;
            # name the real cause instead of blaming REFERRAL_* for a
            # nonsensical "-2500-memory budget".
            raise ValueError(
                "PLAN_BASIC_MEMORY_LIMIT must exceed PLAN_FREE_MEMORY_LIMIT while "
                f"ENABLE_REFERRALS is on (effective FREE->BASIC gap is {budget}); "
                "the referral payout budget is that gap."
            )
        if worst_case >= budget:
            raise ValueError(
                "Referral config would mint up to "
                f"{worst_case} memories per inviter, reaching the "
                f"{budget}-memory budget (the effective FREE->BASIC gap). "
                "Lower REFERRAL_MAX_GRANTS_PER_REFERRER or the reward amounts — "
                "otherwise a fully-used referral chain hands out the paid tier "
                "for free."
            )
        return self

    @model_validator(mode="after")
    def _warn_email_signup_without_mail(self) -> "Settings":
        """Warn when email sign-up is on but mail goes to the log (#1734).

        The logging backend never writes the sign-up link, so nobody can
        follow it. A warning, not a refusal: development and CI run this way.
        """
        if self.enable_email_signup and self.email_provider == "logging":
            logger.warning(
                "ENABLE_EMAIL_SIGNUP is on but EMAIL_PROVIDER=logging: sign-up links are "
                "never delivered, so nobody can finish an email sign-up. Set "
                "EMAIL_PROVIDER=resend (docs/deployment.md, 'Email sign-up')."
            )
        return self

    @model_validator(mode="after")
    def _warn_mfa_admins_without_session_admin(self) -> "Settings":
        """Warn when ``admins`` cannot cover system admins (#3162).

        Outside ``SYSTEM_ADMIN_MODE=session`` no session is a system admin, so
        ``admins`` covers workspace owners and admins only. A warning, never a
        refusal: the recovery CLIs must always start.
        """
        if self.require_mfa_for_password == "admins" and self.system_admin_mode != "session":  # noqa: S105
            logger.warning(
                "REQUIRE_MFA_FOR_PASSWORD=admins while SYSTEM_ADMIN_MODE="
                f"{self.system_admin_mode}: no session is a system admin on this "
                "process, so only the owners and admins of a workspace are covered "
                "(docs/deployment.md, 'Requiring a second step for password sign-in')."
            )
        return self

    @model_validator(mode="after")
    def _warn_password_login_disabled(self) -> "Settings":
        """Warn about the settings ``PASSWORD_LOGIN_ENABLED=false`` overrides (#3162).

        Email sign-up creates a password account, so it is treated as off;
        ``REQUIRE_MFA_FOR_PASSWORD`` governs password sign-in, so it has no
        effect. Warnings, never a refusal: the recovery CLIs must always start.
        """
        if self.password_login_enabled:
            return self
        if self.enable_email_signup:
            logger.warning(
                "PASSWORD_LOGIN_ENABLED=false with ENABLE_EMAIL_SIGNUP=true: email sign-up "
                "creates a password account, so it is treated as off "
                "(docs/deployment.md, 'Turning password sign-in off')."
            )
        if self.require_mfa_for_password != "off":  # noqa: S105 - a mode, not a secret
            # The message names the mode by a fixed literal, not the setting's
            # value, so code scanning does not read it as a logged password.
            mode = "admins" if self.require_mfa_for_password == "admins" else "all"  # noqa: S105
            logger.warning(
                f"PASSWORD_LOGIN_ENABLED=false with REQUIRE_MFA_FOR_PASSWORD={mode}: nobody "
                "signs in with a password, so the requirement has no effect "
                "(docs/deployment.md, 'Turning password sign-in off')."
            )
        return self

    @model_validator(mode="after")
    def _warn_legacy_ollama_env(self) -> "Settings":
        """Warn (do not honor) when the retired OLLAMA_BASE_URL env is set (#1160).

        The self-hosted base URL env was renamed OLLAMA_BASE_URL →
        SELF_HOSTED_BASE_URL in a clean cutover (no read alias). A deployment
        that still sets the old var *and* has not configured the new one would
        silently fall back to the default, so surface it loudly at boot rather
        than failing mysteriously later.

        The guard checks ``model_fields_set`` (not ``os.getenv``) for the new
        field: pydantic-settings loads .env-file values into the model without
        injecting them into ``os.environ``, so an ``os.getenv`` check would
        false-warn when SELF_HOSTED_BASE_URL is supplied via a .env file.
        """
        if os.getenv("OLLAMA_BASE_URL") and "self_hosted_base_url" not in self.model_fields_set:
            import warnings

            warnings.warn(
                "OLLAMA_BASE_URL is set but no longer read (renamed to "
                "SELF_HOSTED_BASE_URL in #1160). Rename it in your env; the old "
                "value is ignored and the self-hosted base URL falls back to the "
                "default.",
                stacklevel=2,
            )
        return self


# Global settings instance
_settings: Settings | None = None


def get_settings() -> Settings:
    """Get global settings instance.

    Returns:
        Settings instance

    Raises:
        ValueError: If required environment variables are missing
    """
    global _settings

    if _settings is None:
        settings = Settings()
        # Issue #2276: the plan-tier env overrides are applied here, when the
        # settings are first built, instead of when config.plan_tiers is
        # imported. Cached only after they succeed, so a rejected
        # PLAN_<KEY>_FEATURES refuses every call, as a refused field does.
        from config.plan_tiers import ensure_settings_overrides

        ensure_settings_overrides(settings)
        _settings = settings
        # #3091: the switch takes effect only with the retention job on.
        # turn_store is imported only when the switch is set.
        if settings.store_turns_enabled:
            from services.turn_store import warn_if_paused_without_retention

            warn_if_paused_without_retention(settings)

    return _settings
