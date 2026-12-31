"""The MCP resource this server publishes and how resource indicators match it.

``/.well-known/oauth-protected-resource`` publishes one ``resource`` (RFC 9728)
for the MCP endpoint: ``FRONTEND_URL`` plus ``MCP_BASE_PATH``. MCP clients send
that value, or the URL they were configured with, as the RFC 8707 ``resource``
parameter; a configured URL may be a path beneath the endpoint
(``/mcp/w/<workspace-id>``, ``/mcp/sse``) or carry a query (``?profile=core``).
Every such value names the same resource. Codes and tokens store the
published identifier, so one comparison decides an audience everywhere (#1686).

A second audience, the surface value, names the REST API and the MCP endpoint
of the deployment together: the same base URL plus ``SURFACE_RESOURCE_PATH``.
It is assigned by the server (to the clients the deployment lists, #3360),
never requested by a client, and matches by exact path only. This module
defines and recognises it; a grant takes the value from
``assignable_surface_audience``. ``audience_class`` is the one classifier of a
stored audience. ``request_audience_class`` is its form for a request of a host
profile (#3408). ``audience_host`` gives the host a stored audience names, for
that form and for the audience report.

A host profile (``config.host_profiles``) has an MCP resource of its own: its
issuer origin followed by ``MCP_BASE_PATH``. ``profile_mcp_resource_identifier``
and ``is_profile_mcp_resource`` are the two functions above with the profile as
an argument; the surface value exists for the default profile only (#3405).
"""

from __future__ import annotations

import os
from urllib.parse import SplitResult, unquote, urlsplit

from auth.host_profile import configured_profiles, profile_entry
from config.host_profiles import DEFAULT_PROFILE_ID
from utils.public_base_url import frontend_base_url

# Ports that a URL may leave out for its scheme.
_DEFAULT_PORTS = {"https": 443, "http": 80}

# Path of the surface audience under the public base URL. No route is served
# there and no client was ever told to send it. The value is compared with
# the audiences of issued tokens, so it stays as it is.
SURFACE_RESOURCE_PATH = "/resource/api-mcp"

# What ``audience_class`` returns.
AUDIENCE_CLASSES = ("none", "mcp", "surface", "other")


def mcp_base_path() -> str:
    """The path the MCP endpoint is mounted at (``MCP_BASE_PATH``, default ``/mcp``)."""
    return os.getenv("MCP_BASE_PATH", "/mcp")


def mcp_resource_identifier() -> str:
    """The resource identifier of the MCP endpoint.

    This is the ``resource`` of ``/.well-known/oauth-protected-resource`` and
    the audience stored on authorization codes and tokens.

    Returns:
        ``FRONTEND_URL`` (without a trailing slash) followed by
        ``MCP_BASE_PATH``, e.g. ``https://memory.example.com/mcp``.
    """
    base_url = frontend_base_url(strip_trailing_slash=True)
    return f"{base_url}{mcp_base_path()}"


def _normalise_host(host: str) -> str:
    """A host in comparable form: one trailing dot dropped, IDNA-encoded, lower case.

    Raises:
        UnicodeError: The host is not a valid IDNA name (e.g. an empty label).
    """
    return host.removesuffix(".").encode("idna").decode("ascii").lower()


def _origin(parts: SplitResult) -> tuple[str, str, int | None]:
    """Scheme, normalised host and port of a URL, the scheme's default port dropped.

    Raises:
        ValueError: The port is not a valid number.
        UnicodeError: The host is not a valid IDNA name.
    """
    scheme = parts.scheme.lower()
    port = parts.port
    if port == _DEFAULT_PORTS.get(scheme):
        port = None
    return scheme, _normalise_host(parts.hostname or ""), port


def _names_resource(value: str, identifier: str) -> bool:
    """Whether ``value`` names the resource ``identifier``: the rule of :func:`is_same_mcp_resource`."""
    try:
        candidate = urlsplit(value)
        published = urlsplit(identifier)
        if candidate.username is not None or candidate.password is not None:
            return False
        if not candidate.hostname or _origin(candidate) != _origin(published):
            return False
    except ValueError:  # an invalid port, a malformed IPv6 host or an invalid IDNA name
        return False

    path = candidate.path
    if any(segment in (".", "..") for segment in unquote(path).split("/")):
        return False
    base = published.path.rstrip("/")
    return path == base or path.startswith(f"{base}/")


def is_same_mcp_resource(value: str) -> bool:
    """Whether a resource indicator names this server's MCP resource.

    It does when its origin is the published identifier's (same scheme; host
    compared case-insensitively after dropping one trailing dot and IDNA
    encoding, on both sides; the scheme's default port optional; no user
    information) and its path is ``MCP_BASE_PATH`` or a path beneath it. Query
    and fragment are ignored. A path with a ``.`` or ``..`` segment, or a host
    that is not a valid IDNA name, does not match.

    Args:
        value: A resource indicator, e.g. the RFC 8707 ``resource`` parameter
            or the audience stored on a token.

    Returns:
        True when ``value`` names the MCP resource.
    """
    return _names_resource(value, mcp_resource_identifier())


def surface_resource_identifier() -> str | None:
    """The audience that names the REST API and the MCP endpoint together.

    Built from the base URL :func:`mcp_resource_identifier` uses, so the two
    identifiers always share an origin.

    Returns:
        ``FRONTEND_URL`` (without a trailing slash) followed by
        ``SURFACE_RESOURCE_PATH``, e.g.
        ``https://memory.example.com/resource/api-mcp``; ``None`` when that
        value would itself name the MCP resource (``MCP_BASE_PATH`` is ``/``
        or a path above it), in which case no surface audience exists.
    """
    base_url = frontend_base_url(strip_trailing_slash=True)
    identifier = f"{base_url}{SURFACE_RESOURCE_PATH}"
    if is_same_mcp_resource(identifier):
        return None
    return identifier


def is_surface_resource(value: str) -> bool:
    """Whether a stored audience is this deployment's surface value.

    The origin is compared as :func:`is_same_mcp_resource` compares it (scheme
    and host case, the scheme's default port, one trailing dot, IDNA). The
    path must equal the identifier's exactly: no trailing slash, no path
    beneath it, no percent-encoded spelling. A value with a query, a fragment,
    user information or whitespace does not match.

    Args:
        value: The audience stored on a token or an authorization code.

    Returns:
        True when ``value`` is the surface value; always False when
        :func:`surface_resource_identifier` is ``None``.
    """
    identifier = surface_resource_identifier()
    if identifier is None or not isinstance(value, str):
        return False
    # ``urlsplit`` drops some whitespace and control characters; none is valid here.
    if "?" in value or "#" in value or any(ch.isspace() or not ch.isprintable() for ch in value):
        return False
    try:
        candidate = urlsplit(value)
        published = urlsplit(identifier)
        if candidate.username is not None or candidate.password is not None:
            return False
        if not candidate.hostname or _origin(candidate) != _origin(published):
            return False
    except ValueError:  # an invalid port, a malformed IPv6 host or an invalid IDNA name
        return False
    return candidate.path == published.path


def assignable_surface_audience() -> str | None:
    """The surface audience a grant may store on a token, if there is one.

    The start-up check of ``OAUTH_SURFACE_AUDIENCE_CLIENTS`` and the grants
    both ask this function (#3360).

    Returns:
        :func:`surface_resource_identifier` when :func:`is_surface_resource`
        recognises it. ``None`` when no identifier exists, or when the base URL
        has no usable origin: a token bound to such a value would be refused on
        the MCP endpoint, and a refresh would keep the value.
    """
    identifier = surface_resource_identifier()
    if identifier is None or not is_surface_resource(identifier):
        return None
    return identifier


def assignable_surface_audience_is_built_from(base_url: str) -> bool:
    """Whether the assignable surface audience is built from ``base_url``.

    The start-up check of ``OAUTH_SURFACE_AUDIENCE_CLIENTS`` passes the base URL
    the settings loaded (#3360). The audience itself is built from the process
    environment, so ``False`` means the two readers disagree, for example when
    ``FRONTEND_URL`` is only in the settings' env file: a token bound then would
    name another origin, and a refresh would keep it.

    Args:
        base_url: A public base URL, with or without trailing slashes.

    Returns:
        ``True`` when :func:`assignable_surface_audience` returns the value this
        base URL gives; ``False`` otherwise, also when there is no audience.
    """
    return assignable_surface_audience() == f"{base_url.rstrip('/')}{SURFACE_RESOURCE_PATH}"


def profile_mcp_resource_identifier(host_profile: str) -> str | None:
    """The MCP resource identifier of a host profile; None for an id no request can have.

    ``default``: :func:`mcp_resource_identifier`. An enabled entry: its issuer origin
    (``oauth_issuer``, else ``base_url``) followed by :func:`mcp_base_path`.
    """
    if host_profile == DEFAULT_PROFILE_ID:
        return mcp_resource_identifier()
    entry = profile_entry(host_profile)
    if entry is None:
        return None
    return f"{entry.oauth_issuer or entry.base_url}{mcp_base_path()}"


def is_profile_mcp_resource(value: str, host_profile: str) -> bool:
    """Whether ``value`` names the MCP resource of ``host_profile``.

    ``default``: exactly :func:`is_same_mcp_resource`. An enabled entry: the same comparison
    against that profile's identifier. Any other id: False.
    """
    if host_profile == DEFAULT_PROFILE_ID:
        return is_same_mcp_resource(value)
    identifier = profile_mcp_resource_identifier(host_profile)
    return identifier is not None and _names_resource(value, identifier)


def audience_class(value: object) -> str:
    """The class of the audience stored on a token.

    Args:
        value: The stored ``resource``, or ``None``.

    Returns:
        One of ``AUDIENCE_CLASSES``: ``none`` for a missing or empty value,
        ``mcp`` for any form of the MCP resource, ``surface`` for the surface
        value, ``other`` for everything else.
    """
    if not value:
        return "none"
    if not isinstance(value, str):
        return "other"
    if is_same_mcp_resource(value):
        return "mcp"
    if is_surface_resource(value):
        return "surface"
    return "other"


def audience_host(value: object) -> str | None:
    """The host a stored audience names, in the form origins are compared in.

    Scheme, port, user information, path and query are not looked at.

    Returns:
        The host (lower case, one trailing dot dropped, IDNA-encoded), or
        ``None`` for a value that is not a string, has no host, or whose host
        is not a valid name.
    """
    if not isinstance(value, str):
        return None
    try:
        host = urlsplit(value).hostname
        return _normalise_host(host) if host else None
    except ValueError:  # a malformed URL or an invalid IDNA name
        return None


#: Classes that exist only beside a configured host profile (#3408).
PROFILE_AUDIENCE_CLASSES = ("profile_mcp", "other_profile")


def request_audience_class(value: str | None, host_profile: str) -> str:
    """The audience class of ``value`` for a request of ``host_profile``.

    With no host profile configured this is exactly :func:`audience_class`.
    Beside a configured one, two more classes exist: ``profile_mcp`` for the
    MCP resource of the request's own additional profile, and
    ``other_profile`` for a value that names a host of a configured entry,
    enabled or not, that is not the request's profile. ``none``, ``mcp`` and
    ``surface`` mean the default profile's values on every profile.

    Returns:
        One of ``AUDIENCE_CLASSES`` or ``PROFILE_AUDIENCE_CLASSES``. Never raises.
    """
    known = audience_class(value)
    profiles = configured_profiles()
    if not profiles or not value or not isinstance(value, str):
        return known
    if host_profile == DEFAULT_PROFILE_ID:
        if known != "other":
            return known
    elif is_profile_mcp_resource(value, host_profile):
        return "profile_mcp"
    host = audience_host(value)
    if any(host in entry.hosts for entry in profiles if entry.id != host_profile):
        return "other_profile"
    return known
