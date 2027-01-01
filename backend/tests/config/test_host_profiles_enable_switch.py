"""When an entry of ``HOST_PROFILES`` may be enabled (#3421).

``"enabled": true`` is accepted only with ``HOST_PROFILES_ALLOW_ENABLED``, with
``ENVIRONMENT`` set explicitly to ``development`` or ``staging``, and with a
private ``AUDIT_HMAC_KEY``. Every other combination stops the process. An entry
that is not enabled starts everywhere.
"""

from __future__ import annotations

import itertools
import json
import logging
import re
import secrets
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from config.host_profiles import not_enabled_hosts
from config.settings import Settings
from tests.config.test_host_profiles_settings import _ENV_KEYS

REPOSITORY = Path(__file__).resolve().parents[3]
HOST = "second.example.org"
RULE = (
    "has an invalid 'enabled' (true is accepted only with HOST_PROFILES_ALLOW_ENABLED=true, "
    "ENVIRONMENT set explicitly to development or staging, and a private AUDIT_HMAC_KEY)"
)
PRODUCTION = ("production", "PRODUCTION")
ENVIRONMENTS = (
    *(None, "", "  ", "development", " Staging ", *PRODUCTION),
    *("prod", "stage", "test"),
)
SECRETS = ("API_KEY_SECRET", "AUDIT_HMAC_KEY", "AUDIT_PSEUDO_SALT")


@pytest.fixture
def env(monkeypatch):
    """The process environment without the variables the condition reads."""
    for key in (*_ENV_KEYS, *SECRETS, "HOST_PROFILES_ALLOW_ENABLED", "ENVIRONMENT"):
        monkeypatch.delenv(key, raising=False)
    return monkeypatch


def _entry(**overrides: Any) -> dict[str, Any]:
    entry = {"id": "second", "hosts": [HOST], "base_url": f"https://{HOST}", "enabled": True}
    return entry | overrides


def _list(env, *entries: dict[str, Any]) -> None:
    env.setenv("HOST_PROFILES", json.dumps(list(entries)))


def _private_secrets(env) -> None:
    for name in SECRETS:
        env.setenv(name, secrets.token_hex(32))


def _refusal() -> str:
    with pytest.raises(ValidationError) as excinfo:
        Settings(_env_file=None)
    return str(excinfo.value)


# --------------------------------------------------------- without the switch


@pytest.mark.parametrize("environment", ["production", None])
def test_an_enabled_entry_stops_startup(env, environment: str | None) -> None:
    _private_secrets(env)
    if environment is not None:
        env.setenv("ENVIRONMENT", environment)
    _list(env, _entry())
    message = _refusal()
    assert "HOST_PROFILES: entry 1 has an invalid 'enabled'" in message
    assert HOST not in message


@pytest.mark.parametrize("environment", ["production", None])
def test_an_entry_that_is_not_enabled_starts(env, environment: str | None) -> None:
    _private_secrets(env)
    if environment is not None:
        env.setenv("ENVIRONMENT", environment)
    _list(env, _entry(enabled=False))
    (profile,) = Settings(_env_file=None).host_profile_list
    assert profile.enabled is False
    assert not_enabled_hosts((profile,)) == {HOST}


# ---------------------------------------------------------------- the condition

CELLS = list(itertools.product((None, "false", "true"), ENVIRONMENTS, (False, True)))
#: Switch, ENVIRONMENT, private key: the only cells that start.
ACCEPTED = {("true", "development", True), ("true", " Staging ", True)}


def test_the_table_is_whole() -> None:
    assert len(CELLS) == 60
    assert ACCEPTED < set(CELLS)


@pytest.mark.parametrize(("switch", "environment", "private"), CELLS)
def test_the_condition(env, switch: str | None, environment: str | None, private: bool) -> None:
    if switch is not None:
        env.setenv("HOST_PROFILES_ALLOW_ENABLED", switch)
    if environment is not None:
        env.setenv("ENVIRONMENT", environment)
    env.setenv("API_KEY_SECRET", secrets.token_hex(32))
    env.setenv("AUDIT_PSEUDO_SALT", secrets.token_hex(32))
    if private:
        env.setenv("AUDIT_HMAC_KEY", secrets.token_hex(32))
    _list(env, _entry())
    if (switch, environment, private) in ACCEPTED:
        (profile,) = Settings(_env_file=None).host_profile_list
        assert (profile.id, profile.enabled) == ("second", True)
        return
    message = _refusal()
    assert HOST not in message
    # The check of the shipped secrets in production comes first.
    if private or environment not in PRODUCTION:
        assert f"HOST_PROFILES: entry 1 {RULE}" in message


def _accepted(env, *entries: dict[str, Any]) -> None:
    env.setenv("HOST_PROFILES_ALLOW_ENABLED", "true")
    env.setenv("ENVIRONMENT", "staging")
    env.setenv("AUDIT_HMAC_KEY", secrets.token_hex(32))
    _list(env, *(entries or (_entry(),)))


@pytest.mark.parametrize(
    "key", ["", "change-me-audit-hmac-key", "dev-audit-hmac-change-in-production"]
)
def test_a_shipped_key_is_not_private(env, key: str) -> None:
    _accepted(env)
    env.setenv("AUDIT_HMAC_KEY", key)
    assert RULE in _refusal()


def test_the_env_file_counts_as_explicit(env, tmp_path) -> None:
    file = tmp_path / "test.env"
    lines = [
        f"HOST_PROFILES='{json.dumps([_entry()])}'",
        "HOST_PROFILES_ALLOW_ENABLED=true",
        f"AUDIT_HMAC_KEY={secrets.token_hex(32)}",
        f"API_KEY_SECRET={secrets.token_hex(32)}",
        f"AUDIT_PSEUDO_SALT={secrets.token_hex(32)}",
    ]
    file.write_text("\n".join(lines), encoding="utf-8")
    with pytest.raises(ValidationError, match="ENVIRONMENT set explicitly"):
        Settings(_env_file=file)

    file.write_text("\n".join([*lines, "ENVIRONMENT=staging"]), encoding="utf-8")
    assert Settings(_env_file=file).host_profile_list[0].enabled is True

    # The process environment goes before the file.
    env.setenv("ENVIRONMENT", "production")
    with pytest.raises(ValidationError, match="ENVIRONMENT set explicitly"):
        Settings(_env_file=file)


@pytest.mark.parametrize("environment", ENVIRONMENTS)
@pytest.mark.parametrize("entries", [(), (_entry(enabled=False),)], ids=["empty", "listed"])
def test_the_switch_alone_changes_nothing(
    env, caplog, entries: tuple[dict[str, Any], ...], environment: str | None
) -> None:
    _private_secrets(env)
    env.setenv("HOST_PROFILES_ALLOW_ENABLED", "true")
    if environment is not None:
        env.setenv("ENVIRONMENT", environment)
    if entries:
        _list(env, *entries)
    with caplog.at_level(logging.INFO, logger="config.settings"):
        started = Settings(_env_file=None)
    assert [profile.enabled for profile in started.host_profile_list] == [False] * len(entries)
    assert not [r for r in caplog.records if "HOST_PROFILES" in r.getMessage()]


def test_the_message_names_the_entry(env) -> None:
    other = "other.example.net"
    _list(
        env,
        _entry(id="other", hosts=[other], base_url=f"https://{other}", enabled=False),
        _entry(),
    )
    assert f"HOST_PROFILES: entry 2 {RULE}" in _refusal()


@pytest.mark.parametrize("switch", ["", "maybe"])
def test_a_malformed_switch_stops_startup(env, switch: str) -> None:
    env.setenv("HOST_PROFILES_ALLOW_ENABLED", switch)
    assert "host_profiles_allow_enabled" in _refusal()


def test_an_enabled_entry_is_checked_like_any_other(env) -> None:
    _accepted(env, _entry(base_url=f"http://{HOST}"))
    assert "has an invalid 'base_url'" in _refusal()
    _accepted(env)
    env.setenv("FRONTEND_URL", "https://example.org")
    assert "is, or is under, an application host" in _refusal()


PORTS = (
    "entry 1 'base_url' and 'oauth_issuer' have the same host name and different ports: "
    "use one origin, or two host names"
)


@pytest.mark.parametrize(
    ("base_url", "oauth_issuer"),
    [
        (f"https://{HOST}", f"https://{HOST}:8443"),
        (f"https://{HOST}:8443", f"https://{HOST}"),
        (f"https://{HOST}:8443", f"https://{HOST.upper()}:9443"),
    ],
)
def test_one_host_name_has_one_origin(env, base_url: str, oauth_issuer: str) -> None:
    """Hosts are compared without a port, so two ports could not be told apart (#3425)."""
    entry = _entry(base_url=base_url, oauth_issuer=oauth_issuer)
    _accepted(env, entry)
    assert f"HOST_PROFILES: {PORTS}" in _refusal()
    with pytest.raises(ValueError, match=re.escape(PORTS)):
        _ = _constructed(host_profiles=json.dumps([entry])).host_profile_list

    _accepted(env, entry | {"enabled": False})
    assert Settings(_env_file=None).host_profile_list[0].enabled is False


@pytest.mark.parametrize(
    ("base_url", "oauth_issuer"),
    [
        (f"https://{HOST}", ""),
        (f"https://{HOST}:8443", ""),
        (f"https://{HOST}", f"https://{HOST}:443"),
        (f"https://{HOST}:443", f"https://{HOST}"),
        (f"https://{HOST}:8443", f"https://{HOST}:8443"),
        (f"https://{HOST}:8443", f"https://www.{HOST}:9443"),
    ],
)
def test_one_origin_or_two_host_names(env, base_url: str, oauth_issuer: str) -> None:
    hosts = [HOST, f"www.{HOST}"]
    _accepted(env, _entry(hosts=hosts, base_url=base_url, oauth_issuer=oauth_issuer))
    assert Settings(_env_file=None).host_profile_list[0].enabled is True


def test_no_refusal_repeats_a_configured_value(env) -> None:
    host = "marker-host.example.org"
    _accepted(env, _entry(id="marker-id", hosts=[host], base_url=f"https://{host}"))
    env.setenv("ENVIRONMENT", "marker-environment")
    env.setenv("AUDIT_HMAC_KEY", "marker-key")
    assert RULE in (message := _refusal())
    assert "marker" not in message

    origin = f"https://{host}"
    _accepted(env, _entry(hosts=[host], base_url=origin, oauth_issuer=f"{origin}:8443"))
    assert PORTS in (message := _refusal())
    assert "marker" not in message
    assert "8443" not in message


# ----------------------------------------------------------- read, not remembered


def _constructed(**changed: Any) -> Settings:
    """Settings no validator has seen; a value of ``None`` leaves the field out."""
    fields = {
        "host_profiles": json.dumps([_entry()]),
        "host_profiles_allow_enabled": True,
        "environment": "staging",
        "audit_hmac_key": secrets.token_hex(32),
    } | changed
    return Settings.model_construct(**{k: v for k, v in fields.items() if v is not None})


@pytest.mark.parametrize(
    "changed",
    [
        {"host_profiles_allow_enabled": None, "environment": None, "audit_hmac_key": None},
        {"host_profiles_allow_enabled": None},
        {"host_profiles_allow_enabled": "false"},
        {"environment": None},
        {"environment": "production"},
        {"audit_hmac_key": None},
    ],
)
def test_the_list_refuses_without_validation(env, changed: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="entry 1 has an invalid 'enabled'"):
        _ = _constructed(**changed).host_profile_list


def test_the_list_evaluates_the_condition(env) -> None:
    (profile,) = _constructed().host_profile_list
    assert profile.enabled is True


def test_every_read_asks_again(env) -> None:
    _accepted(env)
    started = Settings(_env_file=None)
    accepted = started.host_profile_list
    assert accepted[0].enabled is True
    started.environment = "production"
    with pytest.raises(ValueError, match="entry 1 has an invalid 'enabled'"):
        _ = started.host_profile_list
    started.environment = "staging"
    assert started.host_profile_list == accepted


def test_one_warning_per_start(env, caplog) -> None:
    other = "other.example.net"
    _accepted(
        env,
        _entry(),
        _entry(id="other", hosts=[other], base_url=f"https://{other}", enabled=False),
    )
    env.setenv("ENVIRONMENT", " Staging ")
    with caplog.at_level(logging.INFO, logger="config.settings"):
        Settings(_env_file=None)
    (record,) = [r for r in caplog.records if "HOST_PROFILES" in r.getMessage()]
    assert (record.name, record.levelno) == ("config.settings", logging.WARNING)
    message = record.getMessage()
    assert "1 additional host profile(s) enabled, ENVIRONMENT=staging." in message
    assert not re.search(r"second|other|example\.|https?:", message)


# ------------------------------------------------------- the files of the repository


def test_no_shipped_file_opens_the_switch() -> None:
    single_server = REPOSITORY / "terraform" / "single-server"
    composed = sorted(single_server.glob("docker-compose*.yml"))
    applications = {"docker-compose.app.yml", "docker-compose.prod.yml"}
    assert applications <= {file.name for file in composed}
    for file in (REPOSITORY / "docker-compose.yml", *composed):
        text = file.read_text(encoding="utf-8")
        assert "HOST_PROFILES_ALLOW_ENABLED" not in text, file.name
        assert not re.search(r"\$\{?ENVIRONMENT\b", text), file.name
        if file.name in applications:
            assert re.search(r"^\s+ENVIRONMENT: production$", text, re.MULTILINE), file.name

    image = (REPOSITORY / "backend" / "Dockerfile").read_text(encoding="utf-8")
    assert not re.search(r"\bENVIRONMENT\b|HOST_PROFILES_ALLOW_ENABLED", image)

    example = (REPOSITORY / ".env.example").read_text(encoding="utf-8").splitlines()
    named = [line for line in example if "HOST_PROFILES_ALLOW_ENABLED" in line]
    assert "# HOST_PROFILES_ALLOW_ENABLED=false" in named
    assert all(line.startswith("#") for line in named)


def test_the_guide_does_not_say_that_no_additional_profile_is_served() -> None:
    guide = " ".join((REPOSITORY / "docs" / "deployment.md").read_text(encoding="utf-8").split())
    assert not re.search(
        r"no additional profile (?:is|can be) (?:served|enabled) in this release", guide
    )
