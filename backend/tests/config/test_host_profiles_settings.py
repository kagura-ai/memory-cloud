"""HOST_PROFILES (#3355): strict parsing, refused at startup.

The setting lists additional public host names of the deployment. Empty (the
default) lists none. A malformed value, a duplicate, a collision with a name
the deployment already uses, or ``enabled: true`` stops the process (the last
one unless it is allowed, ``test_host_profiles_enable_switch.py``); the
message names the entry by position and the key by name and never repeats a
configured value. Every case uses placeholder names.
"""

from __future__ import annotations

import ast
import json
from dataclasses import FrozenInstanceError
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from config import host_profiles, settings
from config.host_profiles import (
    DEFAULT_PROFILE_ID,
    MAX_HOSTS_PER_PROFILE,
    WORKSPACE_PLANS,
    HostProfile,
    WorkspaceAllocation,
    not_enabled_hosts,
    parse_host_profiles,
)
from config.plan_tiers import PlanName
from config.settings import Settings
from models.auth import Workspace
from services.context_service import ContextService
from utils.exceptions import ValidationError as AppValidationError

ENV = "HOST_PROFILES"
HOST = "second.example.org"
BASE_URL = f"https://{HOST}"

_SOURCE = Path(__file__).resolve().parents[2] / "src" / "config" / "host_profiles.py"

_ENV_KEYS = [
    ENV,
    "MCP_PUBLIC_DOMAINS_ENABLED",
    "MCP_PUBLIC_DOMAINS_ROUTING_TARGET",
    "MCP_PUBLIC_DOMAINS_APP_HOSTS",
    "MCP_PUBLIC_DOMAINS_RESERVED_SUFFIXES",
    "MCP_PUBLIC_DOMAINS_CNAME_PROOF_ZONE",
    "FRONTEND_URL",
    "OIDC_ISSUER",
    "KMC_MCP_URL",
    "API_URL",
]

_DROP = object()


@pytest.fixture
def clean_env(monkeypatch):
    for key in _ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    return monkeypatch


def _entry(**overrides: Any) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "id": "second",
        "hosts": [HOST],
        "base_url": BASE_URL,
        "enabled": False,
    }
    for key, value in overrides.items():
        if value is _DROP:
            entry.pop(key, None)
        else:
            entry[key] = value
    return entry


def _parse(*entries: Any) -> tuple[HostProfile, ...]:
    return parse_host_profiles(json.dumps(list(entries)))


def _refused(*entries: Any) -> str:
    with pytest.raises(ValueError) as excinfo:
        _parse(*entries)
    return str(excinfo.value)


def _settings_refused(clean_env, *entries: Any) -> str:
    clean_env.setenv(ENV, json.dumps(list(entries)))
    with pytest.raises(ValidationError) as excinfo:
        Settings(_env_file=None)
    return str(excinfo.value)


# ---------------------------------------------------------------- accepted


@pytest.mark.parametrize("raw", ["", "   ", None])
def test_blank_lists_no_profile(raw) -> None:
    assert parse_host_profiles(raw) == ()
    assert not_enabled_hosts(parse_host_profiles(raw)) == frozenset()


def test_default_setting_lists_no_profile(clean_env) -> None:
    s = Settings(_env_file=None)
    assert s.host_profiles == ""
    assert s.host_profile_list == ()


def test_empty_array_lists_no_profile(clean_env) -> None:
    clean_env.setenv(ENV, "[]")
    assert Settings(_env_file=None).host_profile_list == ()


def test_one_entry() -> None:
    (profile,) = _parse(_entry())
    assert profile == HostProfile(id="second", hosts=(HOST,), base_url=BASE_URL, enabled=False)


def test_the_profile_is_immutable() -> None:
    (profile,) = _parse(_entry())
    with pytest.raises(AttributeError):
        profile.enabled = True  # type: ignore[misc]


def test_hosts_and_base_url_are_normalised() -> None:
    (profile,) = _parse(
        _entry(
            hosts=[" Second.Example.ORG. ", "www.second.example.org"],
            base_url="https://WWW.Second.Example.org",
        )
    )
    assert profile.hosts == ("second.example.org", "www.second.example.org")
    assert profile.base_url == "https://www.second.example.org"


@pytest.mark.parametrize(
    ("given", "stored"),
    [
        ("https://second.example.org:443", "https://second.example.org"),
        ("https://second.example.org:8443", "https://second.example.org:8443"),
    ],
)
def test_base_url_port(given: str, stored: str) -> None:
    (profile,) = _parse(_entry(base_url=given))
    assert profile.base_url == stored


def test_several_entries_keep_their_order(clean_env) -> None:
    raw = json.dumps(
        [
            _entry(),
            _entry(
                id="third.site_3", hosts=["third.example.net"], base_url="https://third.example.net"
            ),
        ]
    )
    clean_env.setenv(ENV, raw)
    s = Settings(_env_file=None)
    assert [p.id for p in s.host_profile_list] == ["second", "third.site_3"]
    assert not_enabled_hosts(s.host_profile_list) == frozenset({HOST, "third.example.net"})


def test_the_parse_is_cached_per_raw_value() -> None:
    raw = json.dumps([_entry()])
    assert parse_host_profiles(raw) is parse_host_profiles(raw)


@pytest.mark.parametrize("profile_id", ["a", "0", "a" * 64, "a.b_c-d", "9lives"])
def test_id_accepted(profile_id: str) -> None:
    (profile,) = _parse(_entry(id=profile_id))
    assert profile.id == profile_id


# ---------------------------------------------------------------- refused: shape


@pytest.mark.parametrize(
    "raw",
    [
        "{",
        "not json",
        "[" * 100_000,
        # A number too long for the interpreter's integer conversion, at the
        # top level and as a value inside an entry.
        "[" + "9" * 5000 + "]",
        '[{"id": ' + "9" * 5000 + "}]",
    ],
    ids=["brace", "text", "deep", "long-number", "long-number-in-entry"],
)
def test_not_json(raw: str) -> None:
    with pytest.raises(ValueError) as excinfo:
        parse_host_profiles(raw)
    assert str(excinfo.value) == "HOST_PROFILES is not valid JSON"


@pytest.mark.parametrize("raw", ["{}", '"text"', "1", "null", "true"])
def test_not_an_array(raw: str) -> None:
    with pytest.raises(ValueError) as excinfo:
        parse_host_profiles(raw)
    assert str(excinfo.value) == "HOST_PROFILES must be a JSON array of objects"


@pytest.mark.parametrize("entry", ["text", 1, None, [], True])
def test_entry_is_not_an_object(entry: Any) -> None:
    assert _refused(_entry(), entry) == "HOST_PROFILES: entry 2 is not a JSON object"


@pytest.mark.parametrize("key", ["id", "hosts", "base_url", "enabled"])
def test_missing_key(key: str) -> None:
    message = _refused(_entry(**{key: _DROP}))
    assert message == f"HOST_PROFILES: entry 1 is missing required key(s): {key}"


def test_unknown_key_is_named() -> None:
    message = _refused(_entry(issuer="https://second.example.org", secret="s3cr3t-value"))
    assert message == "HOST_PROFILES: entry 1 has unknown key(s): issuer, secret"
    assert "s3cr3t-value" not in message


def test_unknown_key_that_is_not_a_key_name_is_not_echoed() -> None:
    message = _refused(_entry(**{"https://second.example.org/x": 1}))
    assert message == "HOST_PROFILES: entry 1 has unknown key(s): an unnamed key"


# ---------------------------------------------------------------- refused: id


@pytest.mark.parametrize(
    "profile_id",
    ["", "A", "Second", "-a", ".a", "_a", "a" * 65, "a b", "a/b", "é", 1, None, ["a"]],
)
def test_id_refused(profile_id: Any) -> None:
    message = _refused(_entry(id=profile_id))
    assert message.startswith("HOST_PROFILES: entry 1 has an invalid 'id' (")
    if isinstance(profile_id, str) and len(profile_id) > 3:
        assert profile_id not in message


def test_the_default_id_is_reserved() -> None:
    assert DEFAULT_PROFILE_ID == "default"
    message = _refused(_entry(id="default"))
    assert message == (
        "HOST_PROFILES: entry 1 has an invalid 'id' (the id 'default' is reserved for the "
        "host of FRONTEND_URL, which is not listed)"
    )


def test_duplicate_id() -> None:
    message = _refused(
        _entry(),
        _entry(hosts=["third.example.net"], base_url="https://third.example.net"),
    )
    assert message == "HOST_PROFILES: entry 2 has the same 'id' as entry 1"


# ---------------------------------------------------------------- refused: hosts


@pytest.mark.parametrize("hosts", [[], "second.example.org", None, {"a": 1}, 1])
def test_hosts_must_be_a_non_empty_list(hosts: Any) -> None:
    message = _refused(_entry(hosts=hosts))
    assert message == (
        f"HOST_PROFILES: entry 1 has an invalid 'hosts' (a list of 1 to {MAX_HOSTS_PER_PROFILE} "
        "host names required)"
    )


def test_too_many_hosts() -> None:
    hosts = [f"h{i}.example.org" for i in range(MAX_HOSTS_PER_PROFILE + 1)]
    message = _refused(_entry(hosts=hosts, base_url="https://h0.example.org"))
    assert message.startswith("HOST_PROFILES: entry 1 has an invalid 'hosts' (a list of 1 to")
    assert len(_parse(_entry(hosts=hosts[:-1], base_url="https://h0.example.org"))[0].hosts) == (
        MAX_HOSTS_PER_PROFILE
    )


@pytest.mark.parametrize(
    "host",
    [
        "",
        "second",
        "second.example.org:443",
        "https://second.example.org",
        "*.example.org",
        "under_score.example.org",
        "1.2.3.4",
        "[::1]",
        "second..example.org",
        "sécond.example.org",
        "second.example.org/path",
        1,
        None,
        ["second.example.org"],
    ],
)
def test_host_that_is_not_a_host_name(host: Any) -> None:
    message = _refused(_entry(hosts=[HOST, host]))
    assert message == (
        "HOST_PROFILES: entry 1 has an invalid 'hosts' item 2 (a DNS host name of two or more "
        "labels, without scheme, port or wildcard, is required)"
    )


@pytest.mark.parametrize(
    "host",
    [
        "app.localhost",
        "second.internal",
        "second.test",
        "second.example",
        "second.invalid",
        "nas.home.arpa",
        "x.ip6.arpa",
        "second.onion",
        "second.lan",
    ],
)
def test_special_use_host(host: str) -> None:
    message = _refused(_entry(hosts=[host], base_url=f"https://{host}"))
    assert message == "HOST_PROFILES: entry 1 has an invalid 'hosts' item 1 (a special-use name)"
    assert host not in message


@pytest.mark.parametrize("second", [HOST, "SECOND.example.org", "second.example.org."])
def test_host_listed_twice_in_one_entry(second: str) -> None:
    message = _refused(_entry(hosts=[HOST, second]))
    assert message == "HOST_PROFILES: entry 1 has an invalid 'hosts' (a host is listed twice)"


def test_host_listed_in_two_entries() -> None:
    message = _refused(
        _entry(),
        _entry(
            id="third",
            hosts=["third.example.net", "Second.Example.org"],
            base_url="https://third.example.net",
        ),
    )
    assert message == "HOST_PROFILES: entry 2 has a 'hosts' item that entry 1 also lists"
    assert "example" not in message


# ---------------------------------------------------------------- refused: base_url


@pytest.mark.parametrize(
    ("base_url", "problem"),
    [
        (1, "not a string"),
        (None, "not a string"),
        ("http://second.example.org", "not https://"),
        ("second.example.org", "not https://"),
        ("//second.example.org", "not https://"),
        ("HTTPS://second.example.org", "not https://"),
        ("https://second.example.org/", "a path, query or fragment"),
        ("https://second.example.org/app", "a path, query or fragment"),
        ("https://second.example.org?x=1", "a path, query or fragment"),
        ("https://second.example.org?", "a path, query or fragment"),
        ("https://second.example.org#top", "a path, query or fragment"),
        ("https://user@second.example.org", "user info"),
        ("https://user:pw@second.example.org", "user info"),
        ("https://", "no host name"),
        ("https://:8443", "no host name"),
        ("https://1.2.3.4", "no host name"),
        ("https://[::1]", "no host name"),
        ("https://second.example.org:0", "a bad port"),
        ("https://second.example.org:99999", "a bad port"),
        ("https://second.example.org:port", "a bad port"),
        (
            "https://second.example.org ",
            "whitespace, a backslash, a control or a non-ASCII character",
        ),
        (
            "https://second.example.org\\",
            "whitespace, a backslash, a control or a non-ASCII character",
        ),
        (
            "https://sécond.example.org",
            "whitespace, a backslash, a control or a non-ASCII character",
        ),
        (
            "https://second.example.org\n",
            "whitespace, a backslash, a control or a non-ASCII character",
        ),
    ],
)
def test_base_url_refused(base_url: Any, problem: str) -> None:
    message = _refused(_entry(base_url=base_url))
    assert message == (
        f"HOST_PROFILES: entry 1 has an invalid 'base_url' ({problem}; an https origin "
        "without path is required)"
    )


def test_base_url_host_must_be_one_of_the_hosts() -> None:
    message = _refused(_entry(base_url="https://elsewhere.example.net"))
    assert message == (
        "HOST_PROFILES: entry 1 has an invalid 'base_url' (its host is not one of the "
        "entry's 'hosts')"
    )
    assert "elsewhere" not in message


# ---------------------------------------------------------------- refused: enabled


@pytest.mark.parametrize("enabled", ["false", "true", 0, 1, None, [], "no"])
def test_enabled_must_be_a_boolean(enabled: Any) -> None:
    message = _refused(_entry(enabled=enabled))
    assert message == "HOST_PROFILES: entry 1 has an invalid 'enabled' (true or false required)"


def test_enabled_true_is_refused() -> None:
    message = _refused(_entry(enabled=True))
    assert message == (
        "HOST_PROFILES: entry 1 has an invalid 'enabled' (true is accepted only with "
        "HOST_PROFILES_ALLOW_ENABLED=true, ENVIRONMENT set explicitly to development or "
        "staging, and a private AUDIT_HMAC_KEY)"
    )


def test_enabled_true_stops_startup(clean_env) -> None:
    clean_env.delenv("HOST_PROFILES_ALLOW_ENABLED", raising=False)
    clean_env.delenv("ENVIRONMENT", raising=False)
    message = _settings_refused(clean_env, _entry(enabled=True))
    assert "HOST_PROFILES: entry 1 has an invalid 'enabled'" in message
    assert "true is accepted only with HOST_PROFILES_ALLOW_ENABLED=true" in message
    assert HOST not in message


# ---------------------------------------------------------------- workspace allocation keys (#3384)

_CONTEXT_NAMES = ["default", "notes", "a", "a-b_c9", "x" * 100]
_BAD_CONTEXT_NAMES = ["", "Notes", "my notes", "a.b", "x" * 101, "notes\n", "café"]


def test_an_entry_without_the_allocation_keys_gets_the_defaults() -> None:
    (profile,) = _parse(_entry())
    assert profile.workspace == WorkspaceAllocation(plan="free", initial_context_name="default")
    assert profile == HostProfile(id="second", hosts=(HOST,), base_url=BASE_URL, enabled=False)


@pytest.mark.parametrize("plan", ["free", "basic", "pro", "promax"])
def test_workspace_plan_accepted(plan: str) -> None:
    (profile,) = _parse(_entry(workspace_plan=plan))
    assert profile.workspace == WorkspaceAllocation(plan=plan, initial_context_name="default")


@pytest.mark.parametrize(
    "plan", ["Free", "enterprise", "", " free", None, 1, True, ["free"], {"free": 1}]
)
def test_workspace_plan_refused(plan: Any) -> None:
    assert _refused(_entry(workspace_plan=plan)) == (
        "HOST_PROFILES: entry 1 has an invalid 'workspace_plan' (one of free, basic, pro, "
        "promax required)"
    )


@pytest.mark.parametrize("name", _CONTEXT_NAMES)
def test_initial_context_name_accepted(name: str) -> None:
    (profile,) = _parse(_entry(initial_context_name=name))
    assert profile.workspace == WorkspaceAllocation(plan="free", initial_context_name=name)


@pytest.mark.parametrize("name", [*_BAD_CONTEXT_NAMES, None, 1, True, []])
def test_initial_context_name_refused(name: Any) -> None:
    assert _refused(_entry(initial_context_name=name)) == (
        "HOST_PROFILES: entry 1 has an invalid 'initial_context_name' (1 to 100 characters "
        "of a-z, 0-9, '_' or '-')"
    )


def test_the_allocation_keys_of_a_later_entry_name_that_entry() -> None:
    third = _entry(
        id="third",
        hosts=["third.example.net"],
        base_url="https://third.example.net",
        workspace_plan="unlisted",
    )
    assert _refused(_entry(), third).startswith("HOST_PROFILES: entry 2 ")


def test_a_wrong_allocation_key_stops_startup(clean_env) -> None:
    message = _settings_refused(clean_env, _entry(workspace_plan="unlisted"))
    assert "HOST_PROFILES: entry 1 has an invalid 'workspace_plan'" in message


def test_the_allocation_is_immutable() -> None:
    (profile,) = _parse(_entry())
    with pytest.raises(FrozenInstanceError):
        profile.workspace.plan = "pro"  # type: ignore[misc]
    # The host profile resolver caches on a tuple of profiles.
    assert hash(profile) == hash(_parse(_entry())[0])


def test_the_plan_names_are_the_plan_tiers() -> None:
    """The parser imports no application code, so its names are literals."""
    assert WORKSPACE_PLANS == tuple(p.value for p in PlanName)
    (check,) = [
        str(c.sqltext)  # type: ignore[attr-defined]
        for c in Workspace.__table__.constraints  # type: ignore[attr-defined]
        if c.name == "valid_plan_name"
    ]
    for plan in WORKSPACE_PLANS:
        assert f"'{plan}'" in check


def test_accepted_context_names_pass_the_context_name_rule() -> None:
    for name in _CONTEXT_NAMES:
        ContextService.validate_context_name(name)
    for name in _BAD_CONTEXT_NAMES:
        with pytest.raises(AppValidationError):
            ContextService.validate_context_name(name)


# ---------------------------------------------------------------- account access keys (#3385)


def test_an_entry_without_the_access_keys_gets_the_defaults() -> None:
    (profile,) = _parse(_entry())
    assert profile.self_signup is False
    assert profile.self_start is False
    assert profile.terms_version == ""


def test_the_access_keys_are_read() -> None:
    profiles = _parse(_entry(self_signup=True, self_start=True, terms_version="2026-01"))
    (profile,) = profiles
    assert profile.self_signup is True
    assert profile.self_start is True
    assert profile.terms_version == "2026-01"
    assert profile.enabled is False
    assert HOST in not_enabled_hosts(profiles)


@pytest.mark.parametrize("key", ["self_signup", "self_start"])
@pytest.mark.parametrize("value", ["true", 1, 0, None, []])
def test_a_switch_must_be_a_boolean(key: str, value: Any) -> None:
    message = _refused(_entry(**{key: value}))
    assert message == f"HOST_PROFILES: entry 1 has an invalid '{key}' (true or false required)"


def test_an_empty_terms_version_is_none() -> None:
    (profile,) = _parse(_entry(terms_version=""))
    assert profile.terms_version == ""


@pytest.mark.parametrize("value", [" ", "a b", "x/y", "x" * 65, 1, None, True, []])
def test_a_terms_version_of_another_form_is_refused(value: Any) -> None:
    assert _refused(_entry(terms_version=value)) == (
        "HOST_PROFILES: entry 1 has an invalid 'terms_version' (empty, or 1 to 64 characters "
        "of A-Z, a-z, 0-9, '.', '_' or '-')"
    )


def test_the_entry_terms_version_pattern_is_the_settings_pattern() -> None:
    """The parser keeps its own copy: it imports no application code."""
    assert host_profiles._TERMS_VERSION_RE.pattern == settings.TERMS_VERSION_RE.pattern


def test_the_access_keys_do_not_enable_a_profile() -> None:
    assert _refused(_entry(self_signup=True, enabled=True)) == _refused(_entry(enabled=True))


# ---------------------------------------------------------------- OAuth keys (#3405)


def test_the_oauth_keys_are_optional_keys() -> None:
    assert host_profiles.OAUTH_KEYS == frozenset({"oauth_issuer"})
    profiles = _parse(_entry(oauth_issuer=BASE_URL))
    (profile,) = profiles
    assert profile.oauth_issuer == BASE_URL
    assert profile.enabled is False
    assert HOST in not_enabled_hosts(profiles)


@pytest.mark.parametrize("overrides", [{}, {"oauth_issuer": ""}])
def test_oauth_issuer_absent_or_empty(overrides: dict[str, Any]) -> None:
    (profile,) = _parse(_entry(**overrides))
    assert profile.oauth_issuer == ""
    assert profile == HostProfile(id="second", hosts=(HOST,), base_url=BASE_URL, enabled=False)


@pytest.mark.parametrize(
    ("given", "stored"),
    [
        ("https://second.example.org", "https://second.example.org"),
        ("https://SECOND.example.org:443", "https://second.example.org"),
        # Another host of the entry than ``base_url`` names.
        ("https://www.second.example.org:8443", "https://www.second.example.org:8443"),
        ("https://www.second.example.org", "https://www.second.example.org"),
    ],
)
def test_oauth_issuer_normal_form(given: str, stored: str) -> None:
    (profile,) = _parse(_entry(hosts=[HOST, f"www.{HOST}"], oauth_issuer=given))
    assert profile.oauth_issuer == stored
    assert profile.base_url == BASE_URL


@pytest.mark.parametrize(
    ("oauth_issuer", "problem"),
    [
        (7, "not a string"),
        (None, "not a string"),
        ([], "not a string"),
        (True, "not a string"),
        (False, "not a string"),
        (0, "not a string"),
        ("http://second.example.org", "not https://"),
        ("https://second.example.org/", "a path, query or fragment"),
        ("https://second.example.org/app", "a path, query or fragment"),
        ("https://second.example.org?x=1", "a path, query or fragment"),
        ("https://user@second.example.org", "user info"),
        ("https://second.example.org:port", "a bad port"),
        (" ", "whitespace, a backslash, a control or a non-ASCII character"),
    ],
)
def test_oauth_issuer_refused(oauth_issuer: Any, problem: str) -> None:
    message = _refused(_entry(oauth_issuer=oauth_issuer))
    assert message == (
        f"HOST_PROFILES: entry 1 has an invalid 'oauth_issuer' ({problem}; an https origin "
        "without path is required)"
    )


def test_oauth_issuer_host_must_be_one_of_the_hosts() -> None:
    message = _refused(_entry(oauth_issuer="https://elsewhere.example.net"))
    assert message == (
        "HOST_PROFILES: entry 1 has an invalid 'oauth_issuer' (its host is not one of the "
        "entry's 'hosts')"
    )


@pytest.mark.parametrize(
    ("base_url", "oauth_issuer"),
    [(BASE_URL, f"{BASE_URL}:8443"), (f"{BASE_URL}:8443", BASE_URL)],
)
def test_two_ports_of_one_host_name(base_url: str, oauth_issuer: str) -> None:
    """Refused once the entry is enabled (#3425); a listed one starts."""
    entry = _entry(base_url=base_url, oauth_issuer=oauth_issuer)
    (profile,) = _parse(entry)
    assert (profile.base_url, profile.oauth_issuer) == (base_url, oauth_issuer)
    with pytest.raises(ValueError) as refused:
        parse_host_profiles(json.dumps([entry | {"enabled": True}]), allow_enabled=True)
    assert str(refused.value) == (
        "HOST_PROFILES: entry 1 'base_url' and 'oauth_issuer' have the same host name and "
        "different ports: use one origin, or two host names"
    )


# ------------------------------------------------------------- display name (#3412)


def test_the_display_key_is_an_optional_key() -> None:
    assert host_profiles.DISPLAY_KEYS == frozenset({"display_name"})
    profiles = _parse(_entry(display_name="Second Notes"))
    (profile,) = profiles
    assert profile.display_name == "Second Notes"
    assert profile.enabled is False
    assert HOST in not_enabled_hosts(profiles)
    assert _refused(_entry(display_name="Second", enabled=True)) == _refused(_entry(enabled=True))


@pytest.mark.parametrize("overrides", [{}, {"display_name": ""}])
def test_display_name_absent_or_empty(overrides: dict[str, Any]) -> None:
    (profile,) = _parse(_entry(**overrides))
    assert profile == HostProfile(id="second", hosts=(HOST,), base_url=BASE_URL, enabled=False)
    assert profile.display_name == ""


@pytest.mark.parametrize("value", ["x", "x" * 60, "メモ 帳", "A  b", "<b>", "{x}"])
def test_a_display_name_is_kept_as_it_is(value: str) -> None:
    (profile,) = _parse(_entry(display_name=value))
    assert profile.display_name == value


@pytest.mark.parametrize(
    "value",
    [
        "x" * 61,
        " x",
        "x ",
        " ",
        "a\tb",
        "a\nb",
        "a\u200bb",
        "a\u202eb",
        "a\u3000b",
        "a\u00a0b",
        "a\u2028b",
        1,
        None,
        True,
        [],
    ],
)
def test_a_display_name_of_another_form_is_refused(value: Any) -> None:
    assert _refused(_entry(display_name=value)) == (
        "HOST_PROFILES: entry 1 has an invalid 'display_name' (empty, or 1 to 60 printable "
        "characters without a space at either end)"
    )


# ---------------------------------------------------------------- startup


def test_malformed_value_stops_startup_without_repeating_it(clean_env) -> None:
    clean_env.setenv(ENV, '[{"id": "second", "hosts": ["marker-host.example.org"]')
    with pytest.raises(ValidationError) as excinfo:
        Settings(_env_file=None)
    message = str(excinfo.value)
    assert "HOST_PROFILES is not valid JSON" in message
    assert "marker-host" not in message


@pytest.mark.parametrize(
    "entries",
    [
        [_entry(id="Marker-Id")],
        [_entry(hosts=["marker_host.example.org"])],
        [_entry(base_url="https://marker-host.example.net")],
        [_entry(base_url="https://second.example.org/marker-path")],
        [_entry(enabled="marker-enabled")],
        [_entry(self_start="marker-switch")],
        [_entry(terms_version="marker version")],
        [_entry(oauth_issuer="https://marker-host.example.net")],
        [_entry(oauth_issuer="https://second.example.org/marker-path")],
        [_entry(display_name=" marker name")],
        [_entry(), _entry(id="marker-id", hosts=[HOST])],
        [_entry(**{"marker-key": 1})],
        [_entry(workspace_plan="marker-plan")],
        [_entry(initial_context_name="Marker Name")],
    ],
)
def test_no_refusal_repeats_a_configured_value(clean_env, entries: list[dict]) -> None:
    message = _settings_refused(clean_env, *entries)
    assert "HOST_PROFILES" in message
    assert "marker" not in message.lower()
    assert HOST not in message


@pytest.mark.parametrize(
    ("env", "value", "host"),
    [
        ("FRONTEND_URL", "https://app.example.com", "app.example.com"),
        ("FRONTEND_URL", "https://app.example.com", "second.app.example.com"),
        ("FRONTEND_URL", "https://APP.example.com:8443/", "app.example.com"),
        ("API_URL", "https://api.example.com", "api.example.com"),
        ("API_URL", "https://api.example.com", "x.api.example.com"),
        ("OIDC_ISSUER", "https://id.example.com/oidc", "id.example.com"),
        ("KMC_MCP_URL", "https://mcp.example.com/mcp", "mcp.example.com"),
        ("MCP_PUBLIC_DOMAINS_APP_HOSTS", "edge.example.com", "edge.example.com"),
        ("MCP_PUBLIC_DOMAINS_APP_HOSTS", ".apps.example.com", "second.apps.example.com"),
        ("MCP_PUBLIC_DOMAINS_ROUTING_TARGET", "routing.example.net", "routing.example.net"),
        ("MCP_PUBLIC_DOMAINS_ROUTING_TARGET", "routing.example.net", "x.routing.example.net"),
        ("MCP_PUBLIC_DOMAINS_CNAME_PROOF_ZONE", "proof.example.net", "proof.example.net"),
        ("MCP_PUBLIC_DOMAINS_CNAME_PROOF_ZONE", "proof.example.net", "a1.proof.example.net"),
        ("MCP_PUBLIC_DOMAINS_RESERVED_SUFFIXES", "held.example.org", "held.example.org"),
        ("MCP_PUBLIC_DOMAINS_RESERVED_SUFFIXES", "held.example.org", "x.held.example.org"),
    ],
)
def test_collision_with_a_name_the_deployment_uses_stops_startup(
    clean_env, env: str, value: str, host: str
) -> None:
    clean_env.setenv(env, value)
    other = "other.example.org"
    message = _settings_refused(
        clean_env,
        _entry(id="other", hosts=[other], base_url=f"https://{other}"),
        _entry(hosts=["www.second.example.org", host], base_url="https://www.second.example.org"),
    )
    assert "HOST_PROFILES: entry 2 has a 'hosts' item that is, or is under, " in message
    assert host not in message
    assert value not in message
    assert other not in message


def test_a_host_beside_the_names_the_deployment_uses_is_accepted(clean_env) -> None:
    clean_env.setenv("FRONTEND_URL", "https://app.example.com")
    clean_env.setenv("API_URL", "https://api.example.com")
    clean_env.setenv("OIDC_ISSUER", "https://id.example.com/oidc")
    clean_env.setenv("KMC_MCP_URL", "https://app.example.com/mcp")
    clean_env.setenv("MCP_PUBLIC_DOMAINS_APP_HOSTS", ".apps.example.com")
    clean_env.setenv("MCP_PUBLIC_DOMAINS_ROUTING_TARGET", "routing.example.net")
    clean_env.setenv("MCP_PUBLIC_DOMAINS_CNAME_PROOF_ZONE", "proof.example.net")
    clean_env.setenv("MCP_PUBLIC_DOMAINS_RESERVED_SUFFIXES", "held.example.org")
    # A sibling of an application host and the parent of one are not collisions.
    clean_env.setenv(
        ENV,
        json.dumps(
            [
                _entry(hosts=["app2.example.com", "example.com"], base_url="https://example.com"),
                _entry(
                    id="third", hosts=["xheld.example.org"], base_url="https://xheld.example.org"
                ),
            ]
        ),
    )
    s = Settings(_env_file=None)
    assert [p.id for p in s.host_profile_list] == ["second", "third"]


def test_local_defaults_do_not_collide(clean_env) -> None:
    """The development defaults (single-label hosts) never match a listed name."""
    clean_env.setenv(ENV, json.dumps([_entry()]))
    assert len(Settings(_env_file=None).host_profile_list) == 1


# ---------------------------------------------------------------- structure


def test_the_parser_is_pure() -> None:
    """No settings, application or logging import: the settings import it."""
    tree = ast.parse(_SOURCE.read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add(node.module or "")
    assert imported == {
        "__future__",
        "dataclasses",
        "functools",
        "json",
        "re",
        "typing",
        "urllib.parse",
        "utils.public_hostname",
    }


def test_the_settings_are_three_fields() -> None:
    names = {n for n in Settings.model_fields if "host_profile" in n}
    assert names == {
        "host_profiles",
        "host_profiles_allow_enabled",
        "host_profile_google_clients",
    }
