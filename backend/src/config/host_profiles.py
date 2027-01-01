"""Settings parsing for additional public host names (#3355).

A deployment has one public base URL, ``FRONTEND_URL``. ``HOST_PROFILES``
lists further host names the deployment is reachable under, each as a
profile. A request for a host of a profile that is not enabled gets one
constant answer at the entry of the application
(``api/middleware/host_profile_gate.py``) and is never handled as the default
host. A profile can be enabled only outside production
(``HOST_PROFILES_ALLOW_ENABLED``, ``config.settings``).

``HOST_PROFILES`` is a JSON **array** of objects::

    [{"id": "second",
      "hosts": ["second.example.org", "www.second.example.org"],
      "base_url": "https://second.example.org",
      "enabled": false}]

Required keys (a key that is neither one of these nor one of the optional ones
below is refused):

- ``id``: 1 to 64 characters of ``[a-z0-9._-]``, starting with a letter or
  digit, unique among the entries. ``default`` is reserved: it names the host
  of ``FRONTEND_URL``, which is never listed here.
- ``hosts``: 1 to ``MAX_HOSTS_PER_PROFILE`` DNS host names (two or more
  labels, no scheme, port or wildcard), outside the special-use suffixes.
  Stored in their normal form (``utils.public_hostname.normalize_hostname``);
  no name may be listed twice, in one entry or across entries.
- ``base_url``: an ``https`` origin (``https://host`` or ``https://host:port``)
  without user info, path, query or fragment, whose host is one of ``hosts``.
  Stored with the host in its normal form and without the port 443.
- ``enabled``: a JSON boolean. ``true`` is accepted only outside production, see
  ``config.settings``.

Two further keys are optional (#3384) and say what the workspace of the
profile is created with (``services.profile_workspace``, which runs once a web
session was written for an account on the profile, #3400):

- ``workspace_plan``: ``free`` (the default), ``basic``, ``pro`` or ``promax``.
  Written on the workspace when it is created; a later change of the entry
  does not rewrite existing workspaces.
- ``initial_context_name``: 1 to 100 characters of ``[a-z0-9_-]`` (the
  context-name rule); ``default`` when absent. Used once, in a workspace that
  never held a context; a later change of the entry adds or renames nothing.

The setting holds no secret. A malformed value refuses startup; the error
names the entry by position and the key by name and never contains a value.
The checks that need other settings (no listed host may be a name the
deployment already uses) are in ``config.settings``.

Three further keys are optional (#3385). The first two belong to the
decision which host profiles an account may use
(``auth.host_profile_access``):

- ``self_signup``: a JSON boolean, ``false`` when absent: whether a new
  account may be created on the profile.
- ``self_start``: a JSON boolean, ``false`` when absent: whether an account
  that cannot use the profile yet may start using it by itself, with a
  password sign-in and one confirmation (``services.profile_start``, #3401).
- ``terms_version``: the version of the terms document of the profile, in the
  form of ``TERMS_VERSION``; empty (the default) means the profile has no
  terms document of its own.

One further key is optional (#3405) and belongs to the OAuth settings of the
profile (``auth.oauth_profile``):

- ``oauth_issuer``: the origin that issues OAuth tokens for the profile, under
  the rules of ``base_url`` (an ``https`` origin of one of ``hosts``, stored
  without the port 443); empty (the default) means the issuer is ``base_url``.
  An enabled entry cannot name the host of ``base_url`` with another port here
  (#3425): hosts are compared without a port, so the two could not be told apart.

One further key is optional (#3412) and is shown to people and to clients
(``auth.profile_display``):

- ``display_name``: the name on the authorize pages and in the notices, the
  password reset mail and the sign-up mails of the profile, in the realm of its
  challenges and in the server info of its MCP endpoint (#3427): 1 to 60
  printable characters without a space at either end; empty (the default) means
  the host of ``base_url``.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from functools import lru_cache
from typing import Any
from urllib.parse import urlsplit

from utils.public_hostname import is_reserved_special_use, normalize_hostname

ENV_NAME = "HOST_PROFILES"

#: The id of the host of ``FRONTEND_URL``; never an entry of the setting.
DEFAULT_PROFILE_ID = "default"

MAX_HOSTS_PER_PROFILE = 20

# The pattern of ``DEPLOYMENT_ID``.
_ID_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
# Unknown key names are echoed only when they look like a key name.
_KEY_NAME_RE = re.compile(r"[A-Za-z0-9_]{1,40}")

_KEYS = frozenset({"id", "hosts", "base_url", "enabled"})
_DEFAULT_HTTPS_PORT = 443


# --- Workspace allocation keys (#3384) ---------------------------------------
# Optional keys of an entry. They say what the workspace of the profile is
# created with (``services.profile_workspace``) and are read by nothing else.

#: The optional keys of this block.
WORKSPACE_KEYS = frozenset({"workspace_plan", "initial_context_name"})

#: The plan names (``config.plan_tiers.PlanName``, the ``valid_plan_name``
#: CHECK). Literals: this module imports no application code. Pinned by
#: ``tests/config/test_host_profiles_settings.py``.
WORKSPACE_PLANS = ("free", "basic", "pro", "promax")
DEFAULT_WORKSPACE_PLAN = "free"
DEFAULT_INITIAL_CONTEXT_NAME = "default"
# The context-name rule (``ContextService.validate_context_name``), pinned by
# the same test file.
_CONTEXT_NAME_RE = re.compile(r"[a-z0-9_-]{1,100}")


@dataclass(frozen=True)
class WorkspaceAllocation:
    """What the workspace of a host profile is created with.

    Attributes:
        plan: The plan written on the workspace when it is created. Existing
            workspaces are not rewritten when the entry changes.
        initial_context_name: The name of the one context prepared with it.
    """

    plan: str = DEFAULT_WORKSPACE_PLAN
    initial_context_name: str = DEFAULT_INITIAL_CONTEXT_NAME


def _workspace_allocation(entry: dict[str, Any], position: int) -> WorkspaceAllocation:
    plan = entry.get("workspace_plan", DEFAULT_WORKSPACE_PLAN)
    if "workspace_plan" in entry and (not isinstance(plan, str) or plan not in WORKSPACE_PLANS):
        raise entry_error(
            position,
            f"has an invalid 'workspace_plan' (one of {', '.join(WORKSPACE_PLANS)} required)",
        )
    name = entry.get("initial_context_name", DEFAULT_INITIAL_CONTEXT_NAME)
    if "initial_context_name" in entry and (
        not isinstance(name, str) or not _CONTEXT_NAME_RE.fullmatch(name)
    ):
        raise entry_error(
            position,
            "has an invalid 'initial_context_name' (1 to 100 characters of a-z, 0-9, '_' or '-')",
        )
    return WorkspaceAllocation(plan=plan, initial_context_name=name)


# --- end of the workspace allocation keys --------------------------------------


@dataclass(frozen=True)
class HostProfile:
    """One validated ``HOST_PROFILES`` entry."""

    id: str
    hosts: tuple[str, ...]
    base_url: str
    enabled: bool
    # #3384: optional keys, see WorkspaceAllocation.
    workspace: WorkspaceAllocation = WorkspaceAllocation()
    # #3385: optional keys, see the account access block.
    self_signup: bool = False
    self_start: bool = False
    terms_version: str = ""
    # #3405: optional key, see the OAuth block.
    oauth_issuer: str = ""
    # #3412: optional key, see the display block.
    display_name: str = ""


def entry_error(position: int, message: str) -> ValueError:
    """The refusal of entry ``position`` (one-based); ``message`` holds no value."""
    return ValueError(f"{ENV_NAME}: entry {position} {message}")


def _id(value: Any, position: int) -> str:
    if not isinstance(value, str) or not _ID_RE.fullmatch(value):
        raise entry_error(
            position,
            "has an invalid 'id' (1 to 64 characters of a-z, 0-9, '.', '_' or '-', "
            "starting with a letter or digit)",
        )
    if value == DEFAULT_PROFILE_ID:
        raise entry_error(
            position,
            f"has an invalid 'id' (the id {DEFAULT_PROFILE_ID!r} is reserved for the host "
            "of FRONTEND_URL, which is not listed)",
        )
    return value


def _hosts(value: Any, position: int) -> tuple[str, ...]:
    if not isinstance(value, list) or not 1 <= len(value) <= MAX_HOSTS_PER_PROFILE:
        raise entry_error(
            position,
            f"has an invalid 'hosts' (a list of 1 to {MAX_HOSTS_PER_PROFILE} host names required)",
        )
    names: list[str] = []
    for item, raw in enumerate(value, start=1):
        name = normalize_hostname(raw) if isinstance(raw, str) else None
        if name is None:
            raise entry_error(
                position,
                f"has an invalid 'hosts' item {item} (a DNS host name of two or more labels, "
                "without scheme, port or wildcard, is required)",
            )
        if is_reserved_special_use(name):
            raise entry_error(position, f"has an invalid 'hosts' item {item} (a special-use name)")
        names.append(name)
    if len(set(names)) != len(names):
        raise entry_error(position, "has an invalid 'hosts' (a host is listed twice)")
    return tuple(names)


def _origin_problem(url: Any) -> str | None:
    """Why ``url`` is not an https origin without path, or None when it is."""
    if not isinstance(url, str):
        return "not a string"
    if not url.isascii() or "\\" in url or any(not c.isprintable() or c.isspace() for c in url):
        return "whitespace, a backslash, a control or a non-ASCII character"
    if not url.startswith("https://"):
        return "not https://"
    if "?" in url or "#" in url:
        return "a path, query or fragment"
    try:
        parts = urlsplit(url)
    except ValueError:
        return "no host name"
    if "@" in parts.netloc:
        return "user info"
    if parts.path:
        return "a path, query or fragment"
    try:
        port = parts.port
    except ValueError:
        return "a bad port"
    if port == 0:
        return "a bad port"
    if not parts.hostname or normalize_hostname(parts.hostname) is None:
        return "no host name"
    return None


def _https_origin(key: str, value: Any, hosts: tuple[str, ...], position: int) -> str:
    """``value`` as an https origin of one of ``hosts``, in its normal form.

    ``key`` is the name of the entry key in the refusal; always a literal of this module.
    """
    problem = _origin_problem(value)
    if problem is not None:
        raise entry_error(
            position,
            f"has an invalid '{key}' ({problem}; an https origin without path is required)",
        )
    parts = urlsplit(value)
    host = normalize_hostname(parts.hostname or "")
    if host is None or host not in hosts:
        raise entry_error(
            position, f"has an invalid '{key}' (its host is not one of the entry's 'hosts')"
        )
    port = parts.port
    if port is None or port == _DEFAULT_HTTPS_PORT:
        return f"https://{host}"
    return f"https://{host}:{port}"


def _base_url(value: Any, hosts: tuple[str, ...], position: int) -> str:
    return _https_origin("base_url", value, hosts, position)


def _enabled(value: Any, position: int, *, allow_enabled: bool) -> bool:
    if not isinstance(value, bool):
        raise entry_error(position, "has an invalid 'enabled' (true or false required)")
    if value and not allow_enabled:
        # One text for every condition that is not met.
        raise entry_error(
            position,
            "has an invalid 'enabled' (true is accepted only with "
            "HOST_PROFILES_ALLOW_ENABLED=true, ENVIRONMENT set explicitly to development or "
            "staging, and a private AUDIT_HMAC_KEY)",
        )
    return value


# --- Account access keys (#3385) ----------------------------------------------
# Optional keys of an entry. The first two are read by the access decision
# (``auth.host_profile_access``); the third names the terms document of the
# profile.

#: The optional keys of this block.
ACCESS_KEYS = frozenset({"self_signup", "self_start", "terms_version"})

# The pattern of ``TERMS_VERSION`` (``config.settings.TERMS_VERSION_RE``). A
# literal: this module imports no application code. Pinned by
# ``tests/config/test_host_profiles_settings.py``.
_TERMS_VERSION_RE = re.compile(r"[A-Za-z0-9._-]{1,64}")


def _switch(entry: dict[str, Any], key: str, position: int) -> bool:
    value = entry.get(key, False)
    if not isinstance(value, bool):
        raise entry_error(position, f"has an invalid '{key}' (true or false required)")
    return value


def _terms_version(entry: dict[str, Any], position: int) -> str:
    value = entry.get("terms_version", "")
    if value == "":
        return ""
    if not isinstance(value, str) or not _TERMS_VERSION_RE.fullmatch(value):
        raise entry_error(
            position,
            "has an invalid 'terms_version' (empty, or 1 to 64 characters of "
            "A-Z, a-z, 0-9, '.', '_' or '-')",
        )
    return value


def _access_values(entry: dict[str, Any], position: int) -> dict[str, Any]:
    return {
        "self_signup": _switch(entry, "self_signup", position),
        "self_start": _switch(entry, "self_start", position),
        "terms_version": _terms_version(entry, position),
    }


# --- end of the account access keys ---------------------------------------------


# --- OAuth keys (#3405) ------------------------------------------------------
# Optional keys of an entry. Read by ``auth.oauth_profile`` and
# ``auth.mcp_resource``, and by nothing else.

#: The optional keys of this block.
OAUTH_KEYS = frozenset({"oauth_issuer"})


def _oauth_issuer(entry: dict[str, Any], hosts: tuple[str, ...], position: int) -> str:
    """The issuer origin of the entry in its normal form; "" when the key is absent."""
    value = entry.get("oauth_issuer", "")
    if value == "":
        return ""
    return _https_origin("oauth_issuer", value, hosts, position)


def _oauth_values(entry: dict[str, Any], hosts: tuple[str, ...], position: int) -> dict[str, Any]:
    return {"oauth_issuer": _oauth_issuer(entry, hosts, position)}


def _require_distinct_origins(profile: HostProfile, position: int) -> None:
    """Refuse an enabled entry whose two origins differ in the port only (#3425)."""
    if not profile.enabled or profile.oauth_issuer in ("", profile.base_url):
        return
    if urlsplit(profile.oauth_issuer).hostname == urlsplit(profile.base_url).hostname:
        raise entry_error(
            position,
            "'base_url' and 'oauth_issuer' have the same host name and different ports: "
            "use one origin, or two host names",
        )


# --- end of the OAuth keys ------------------------------------------------------


# --- Display key (#3412) -----------------------------------------------------
# An optional key of an entry. Read by ``auth.profile_display`` and by nothing else.

#: The optional keys of this block.
DISPLAY_KEYS = frozenset({"display_name"})
_DISPLAY_NAME_MAX = 60


def _display_name(entry: dict[str, Any], position: int) -> str:
    """The name the entry gives itself; "" when the key is absent."""
    value = entry.get("display_name", "")
    if value == "":
        return ""
    # ``isprintable`` refuses control, format and separator characters and every
    # space but U+0020.
    if (
        not isinstance(value, str)
        or len(value) > _DISPLAY_NAME_MAX
        or not value.isprintable()
        or value != value.strip()
    ):
        raise entry_error(
            position,
            "has an invalid 'display_name' (empty, or 1 to 60 printable characters without a "
            "space at either end)",
        )
    return value


# --- end of the display key -----------------------------------------------------


def _parse_entry(entry: Any, position: int, *, allow_enabled: bool) -> HostProfile:
    if not isinstance(entry, dict):
        raise entry_error(position, "is not a JSON object")
    keys = set(entry)
    keys -= WORKSPACE_KEYS  # optional (#3384), validated below
    missing = sorted(_KEYS - keys)
    if missing:
        raise entry_error(position, f"is missing required key(s): {', '.join(missing)}")
    keys -= ACCESS_KEYS  # optional (#3385), validated below
    keys -= OAUTH_KEYS  # optional (#3405), validated below
    keys -= DISPLAY_KEYS  # optional (#3412), validated below
    unknown = keys - _KEYS
    if unknown:
        named = sorted(k for k in unknown if _KEY_NAME_RE.fullmatch(k))
        listed = ", ".join(named) if len(named) == len(unknown) else "an unnamed key"
        raise entry_error(position, f"has unknown key(s): {listed}")
    hosts = _hosts(entry["hosts"], position)
    profile = HostProfile(
        id=_id(entry["id"], position),
        hosts=hosts,
        base_url=_base_url(entry["base_url"], hosts, position),
        enabled=_enabled(entry["enabled"], position, allow_enabled=allow_enabled),
        workspace=_workspace_allocation(entry, position),
        **_access_values(entry, position),
        **_oauth_values(entry, hosts, position),
        display_name=_display_name(entry, position),
    )
    _require_distinct_origins(profile, position)
    return profile


@lru_cache(maxsize=16)
def parse_host_profiles(raw: str | None, *, allow_enabled: bool = False) -> tuple[HostProfile, ...]:
    """Parse and validate ``HOST_PROFILES``.

    Cached per raw value and ``allow_enabled`` (the result is immutable), so a
    value parsed with ``True`` is never the answer to a caller without it.

    Args:
        raw: The env value as read by Settings. Blank means no profile.
        allow_enabled: Whether ``enabled: true`` is accepted. ``config.settings``
            decides it (``Settings.host_profile_list``); its field validator, which
            checks the form only, and ``mcp_server.public.domains``, which needs the
            host names of an accepted value, pass ``True``. Nobody else may.

    Returns:
        The validated entries in input order.

    Raises:
        ValueError: Not JSON, not an array, an entry that is not an object,
            a missing or unknown key, an invalid value (see the module
            docstring), an id or a host given twice, or ``enabled: true``
            without ``allow_enabled``.
            The message names ``HOST_PROFILES``, the one-based entry position
            and the key, never a value.
    """
    if raw is None or not raw.strip():
        return ()
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        # ValueError: a JSON syntax error, or a number too long to convert
        # (the interpreter's own message for that does not name the setting).
        raise ValueError(f"{ENV_NAME} is not valid JSON") from None
    if not isinstance(data, list):
        raise ValueError(f"{ENV_NAME} must be a JSON array of objects")
    profiles: list[HostProfile] = []
    ids: dict[str, int] = {}
    hosts: dict[str, int] = {}
    for position, entry in enumerate(data, start=1):
        profile = _parse_entry(entry, position, allow_enabled=allow_enabled)
        first = ids.setdefault(profile.id, position)
        if first != position:
            raise entry_error(position, f"has the same 'id' as entry {first}")
        for host in profile.hosts:
            first = hosts.setdefault(host, position)
            if first != position:
                raise entry_error(position, f"has a 'hosts' item that entry {first} also lists")
        profiles.append(profile)
    return tuple(profiles)


def not_enabled_hosts(profiles: tuple[HostProfile, ...]) -> frozenset[str]:
    """The host names of the profiles that are not enabled (normal form)."""
    return frozenset(host for profile in profiles if not profile.enabled for host in profile.hosts)
