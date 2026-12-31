"""When an entry of ``HOST_PROFILES`` may be enabled (#3421).

``"enabled": true`` is accepted only with ``HOST_PROFILES_ALLOW_ENABLED``, with
``ENVIRONMENT`` set explicitly to ``development`` or ``staging``, and with a
private ``AUDIT_HMAC_KEY``. Every other combination stops the process. An entry
that is not enabled starts everywhere.
"""

from __future__ import annotations

import json
import secrets
from typing import Any

import pytest
from pydantic import ValidationError

from config.host_profiles import not_enabled_hosts
from config.settings import Settings
from tests.config.test_host_profiles_settings import _ENV_KEYS

HOST = "second.example.org"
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
