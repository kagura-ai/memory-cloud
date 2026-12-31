"""Settings parsing for deployment-defined OAuth clients (#3262).

A deployment-defined client is a static confidential OAuth client that the
server's configuration defines and that belongs to no user and no workspace.
Every user of the deployment signs in through it with their own account.

``OAUTH_DEPLOYMENT_CLIENTS`` is a JSON **array** of objects::

    [{"client_id": "example-connector",
      "client_name": "Example Connector",
      "redirect_uris": ["https://client.example/callback"],
      "token_endpoint_auth_method": "client_secret_post",
      "client_secret_sha256": "<64 lowercase hex characters>"}]

Keys:

- ``client_id`` (required): 3 to 48 characters of ``[A-Za-z0-9._-]``,
  starting with a letter or digit, not starting with ``oauth_`` (the prefix of
  every id the server generates, so a registered client can never take a
  configured id). Unique among the entries, compared case-insensitively.
- ``client_name`` (required): 1 to 100 characters after stripping, no control
  or format characters. Shown on the consent page and in Connected apps.
- ``redirect_uris`` (required): 1 to 10 exact ``https://`` URIs with a host,
  at most 512 characters each, no user info, fragment, ``*``, whitespace,
  backslash, control or non-ASCII character, none listed twice. A redirect
  URI of a request must equal one of them character for character.
- ``token_endpoint_auth_method`` (optional, default ``client_secret_post``):
  ``client_secret_post`` or ``client_secret_basic``.
- ``client_secret_sha256`` (required): the SHA-256 hex digest (64 lowercase
  hex characters) of the client secret, the format the server compares every
  confidential client's secret in. The clear secret is never configured, so
  the server process never holds it.
- ``scope`` (optional, default the static client default
  :data:`auth.mcp_scopes.DCR_DEFAULT_SCOPE`): space-separated scopes this
  server advertises, at least one ``memory:*`` scope, none repeated, at most
  255 characters.
- ``host_profile`` (optional): the id of a ``HOST_PROFILES`` entry, or
  ``default``; absent: the default profile (#3406). Whether an entry with that
  id is configured is checked in ``config/settings.py``, which sees both
  settings.

Grant types (``authorization_code``, ``refresh_token``) and the response type
(``code``) are fixed. A malformed value refuses startup; the error names the
entry by position and the key by name and never contains a value.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any
from urllib.parse import urlsplit

from auth.mcp_scopes import ALL_ADVERTISED_SCOPES, DCR_DEFAULT_SCOPE
from config.host_profiles import DEFAULT_PROFILE_ID

ENV_NAME = "OAUTH_DEPLOYMENT_CLIENTS"

#: Grant and response types of every deployment-defined client (not configurable).
DEPLOYMENT_GRANT_TYPES: tuple[str, ...] = ("authorization_code", "refresh_token")
DEPLOYMENT_RESPONSE_TYPES: tuple[str, ...] = ("code",)

#: The client authentication methods a deployment-defined client may use.
DEPLOYMENT_AUTH_METHODS: tuple[str, ...] = ("client_secret_post", "client_secret_basic")
DEFAULT_AUTH_METHOD = "client_secret_post"

#: The prefix of every client id the server generates (manual creation and DCR).
GENERATED_CLIENT_ID_PREFIX = "oauth_"

MAX_REDIRECT_URIS = 10
# ``oauth_authorization_codes.redirect_uri`` is String(512).
MAX_REDIRECT_URI_LENGTH = 512
# ``oauth_clients.client_name`` is String(100), ``scope`` String(255).
MAX_CLIENT_NAME_LENGTH = 100
MAX_SCOPE_LENGTH = 255

_CLIENT_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{2,47}")
_DIGEST_RE = re.compile(r"[0-9a-f]{64}")
# The id pattern of a HOST_PROFILES entry. A literal: pinned equal to that
# module's by tests/config/test_oauth_deployment_client_profile.py.
_PROFILE_ID_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
_EMPTY_SECRET_DIGEST = hashlib.sha256(b"").hexdigest()
# Unknown key names are echoed only when they look like a key name.
_KEY_NAME_RE = re.compile(r"[A-Za-z0-9_]{1,40}")

_REQUIRED_KEYS = frozenset({"client_id", "client_name", "redirect_uris", "client_secret_sha256"})
_OPTIONAL_KEYS = frozenset({"token_endpoint_auth_method", "scope", "host_profile"})


@dataclass(frozen=True)
class DeploymentClient:
    """One validated ``OAUTH_DEPLOYMENT_CLIENTS`` entry.

    ``client_secret_sha256`` is left out of the ``repr`` so that logging an
    entry never writes the digest. ``host_profile``: the id of the host profile
    the client belongs to (#3406); the default profile unless the entry names
    one.
    """

    client_id: str
    client_name: str
    redirect_uris: tuple[str, ...]
    token_endpoint_auth_method: str
    client_secret_sha256: str = field(repr=False)
    scope: str
    host_profile: str = DEFAULT_PROFILE_ID


def _error(position: int, message: str) -> ValueError:
    return ValueError(f"{ENV_NAME}: entry {position} {message}")


def _client_id(value: Any, position: int) -> str:
    if not isinstance(value, str) or not _CLIENT_ID_RE.fullmatch(value):
        raise _error(
            position,
            "has an invalid 'client_id' (3 to 48 characters of A-Z, a-z, 0-9, '.', '_' "
            "or '-', starting with a letter or digit)",
        )
    if value.lower().startswith(GENERATED_CLIENT_ID_PREFIX):
        raise _error(
            position,
            f"has an invalid 'client_id' (the prefix {GENERATED_CLIENT_ID_PREFIX!r} "
            "belongs to ids the server generates)",
        )
    return value


def _client_name(value: Any, position: int) -> str:
    if not isinstance(value, str):
        raise _error(position, "has an invalid 'client_name' (a string is required)")
    name = value.strip()
    if not 1 <= len(name) <= MAX_CLIENT_NAME_LENGTH:
        raise _error(
            position,
            f"has an invalid 'client_name' (1 to {MAX_CLIENT_NAME_LENGTH} characters required)",
        )
    if any(unicodedata.category(c).startswith("C") for c in name):
        raise _error(position, "has an invalid 'client_name' (it contains a control character)")
    return name


def exact_redirect_uri_problem(uri: Any) -> str | None:
    """Why ``uri`` is not an exact https redirect URI, or None when it is."""
    if not isinstance(uri, str):
        return "not a string"
    if len(uri) > MAX_REDIRECT_URI_LENGTH:
        return f"longer than {MAX_REDIRECT_URI_LENGTH} characters"
    if not uri.isascii() or any(not c.isprintable() or c.isspace() for c in uri):
        return "whitespace, a control or a non-ASCII character"
    if "\\" in uri or "*" in uri:
        return "a backslash or '*'"
    if "#" in uri:
        return "a fragment"
    if not uri.startswith("https://"):
        return "not https://"
    try:
        parts = urlsplit(uri)
        port = parts.port
    except ValueError:
        return "not a valid URI (bad host or port)"
    if "@" in parts.netloc:
        return "user info"
    if not parts.hostname:
        return "no host"
    if port is not None and port == 0:
        return "not a valid URI (bad host or port)"
    return None


def _redirect_uris(value: Any, position: int) -> tuple[str, ...]:
    if not isinstance(value, list) or not 1 <= len(value) <= MAX_REDIRECT_URIS:
        raise _error(
            position,
            f"has an invalid 'redirect_uris' (a list of 1 to {MAX_REDIRECT_URIS} URIs required)",
        )
    for item, uri in enumerate(value, start=1):
        problem = exact_redirect_uri_problem(uri)
        if problem is not None:
            raise _error(
                position,
                f"has an invalid 'redirect_uris' item {item} ({problem}; an exact https URI "
                "with a host is required)",
            )
    if len(set(value)) != len(value):
        raise _error(position, "has an invalid 'redirect_uris' (a URI is listed twice)")
    return tuple(value)


def _auth_method(value: Any, position: int) -> str:
    if not isinstance(value, str) or value not in DEPLOYMENT_AUTH_METHODS:
        raise _error(
            position,
            "has an invalid 'token_endpoint_auth_method' (one of "
            f"{', '.join(DEPLOYMENT_AUTH_METHODS)} required)",
        )
    return value


def _digest(value: Any, position: int) -> str:
    if not isinstance(value, str) or not _DIGEST_RE.fullmatch(value):
        raise _error(
            position,
            "has an invalid 'client_secret_sha256' (the SHA-256 hex digest of the secret, "
            "64 lowercase hex characters, is required)",
        )
    if value == _EMPTY_SECRET_DIGEST:
        raise _error(
            position, "has an invalid 'client_secret_sha256' (it is the digest of an empty secret)"
        )
    return value


def _scope(value: Any, position: int) -> str:
    if not isinstance(value, str):
        raise _error(position, "has an invalid 'scope' (a string is required)")
    scopes = value.split()
    advertised = set(ALL_ADVERTISED_SCOPES)
    if not scopes or any(scope not in advertised for scope in scopes):
        raise _error(
            position,
            f"has an invalid 'scope' (space-separated scopes of {', '.join(ALL_ADVERTISED_SCOPES)})",
        )
    if len(set(scopes)) != len(scopes):
        raise _error(position, "has an invalid 'scope' (a scope is listed twice)")
    if not any(scope.startswith("memory:") for scope in scopes):
        raise _error(position, "has an invalid 'scope' (at least one memory: scope is required)")
    normalized = " ".join(scopes)
    if len(normalized) > MAX_SCOPE_LENGTH:
        raise _error(position, f"has an invalid 'scope' (at most {MAX_SCOPE_LENGTH} characters)")
    return normalized


def _profile_values(entry: dict[str, Any], position: int) -> dict[str, str]:
    """The ``host_profile`` field of an entry, as a mapping for the constructor."""
    if "host_profile" not in entry:
        return {"host_profile": DEFAULT_PROFILE_ID}
    value = entry["host_profile"]
    if not isinstance(value, str) or not _PROFILE_ID_RE.fullmatch(value):
        raise _error(
            position,
            "has an invalid 'host_profile' (the id of a HOST_PROFILES entry or 'default' "
            "is required)",
        )
    return {"host_profile": value}


def client_entry_error(position: int, message: str) -> ValueError:
    """The refusal of entry ``position`` (counted from 1), for a check outside this module."""
    return _error(position, message)


def _parse_entry(entry: Any, position: int) -> DeploymentClient:
    if not isinstance(entry, dict):
        raise _error(position, "is not a JSON object")
    keys = set(entry)
    missing = sorted(_REQUIRED_KEYS - keys)
    if missing:
        raise _error(position, f"is missing required key(s): {', '.join(missing)}")
    unknown = keys - _REQUIRED_KEYS - _OPTIONAL_KEYS
    if unknown:
        named = sorted(k for k in unknown if _KEY_NAME_RE.fullmatch(k))
        listed = ", ".join(named) if len(named) == len(unknown) else "an unnamed key"
        raise _error(position, f"has unknown key(s): {listed}")
    return DeploymentClient(
        client_id=_client_id(entry["client_id"], position),
        client_name=_client_name(entry["client_name"], position),
        redirect_uris=_redirect_uris(entry["redirect_uris"], position),
        token_endpoint_auth_method=(
            _auth_method(entry["token_endpoint_auth_method"], position)
            if "token_endpoint_auth_method" in entry
            else DEFAULT_AUTH_METHOD
        ),
        client_secret_sha256=_digest(entry["client_secret_sha256"], position),
        scope=_scope(entry["scope"], position) if "scope" in entry else DCR_DEFAULT_SCOPE,
        **_profile_values(entry, position),
    )


@lru_cache(maxsize=8)
def parse_deployment_clients(raw: str | None) -> tuple[DeploymentClient, ...]:
    """Parse and validate ``OAUTH_DEPLOYMENT_CLIENTS``.

    Cached per raw value (the result is immutable), so the request-time
    checks do not parse the JSON again.

    Args:
        raw: The env value as read by Settings. Blank means no client.

    Returns:
        The validated entries in input order.

    Raises:
        ValueError: Not JSON, not an array, an entry that is not an object,
            a missing or unknown key, an invalid value (see the module
            docstring) or a client id given twice. The message names
            ``OAUTH_DEPLOYMENT_CLIENTS``, the one-based entry position and the
            key, never a value.
    """
    if raw is None or not raw.strip():
        return ()
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, RecursionError):
        raise ValueError(f"{ENV_NAME} is not valid JSON") from None
    if not isinstance(data, list):
        raise ValueError(f"{ENV_NAME} must be a JSON array of objects")
    clients: list[DeploymentClient] = []
    seen: dict[str, int] = {}
    for position, entry in enumerate(data, start=1):
        client = _parse_entry(entry, position)
        first = seen.setdefault(client.client_id.lower(), position)
        if first != position:
            raise _error(position, f"has the same 'client_id' as entry {first}")
        clients.append(client)
    return tuple(clients)
