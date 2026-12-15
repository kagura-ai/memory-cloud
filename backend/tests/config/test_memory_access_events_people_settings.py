"""MEMORY_ACCESS_EVENTS_PEOPLE and its accessor (#3165)."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest
from pydantic import ValidationError

from config.settings import Settings
from services.memory_access_event_writer import people_level

PRIVATE_KEY = "a" * 64


@pytest.fixture
def _env(monkeypatch):
    monkeypatch.delenv("MEMORY_ACCESS_EVENTS_PEOPLE", raising=False)
    monkeypatch.delenv("AUDIT_HMAC_KEY", raising=False)
    monkeypatch.setenv("ENVIRONMENT", "development")
    return monkeypatch


def test_defaults_to_off(_env):
    assert Settings(_env_file=None).memory_access_events_people == "off"


@pytest.mark.parametrize(
    ("raw", "expected"), [("off", "off"), ("denies", "denies"), (" denies\n", "denies")]
)
def test_off_and_denies_with_a_private_key_are_accepted(_env, raw, expected):
    _env.setenv("MEMORY_ACCESS_EVENTS_PEOPLE", raw)
    _env.setenv("AUDIT_HMAC_KEY", PRIVATE_KEY)
    assert Settings(_env_file=None).memory_access_events_people == expected


@pytest.mark.parametrize("raw", ["all", "ALL", "Denies", "DENIES", "true", "1", "on", "", "  "])
def test_unknown_empty_or_miscased_level_refuses_to_start(_env, raw):
    # ``all`` comes with the read-lane rows; a build without them refuses it.
    _env.setenv("MEMORY_ACCESS_EVENTS_PEOPLE", raw)
    _env.setenv("AUDIT_HMAC_KEY", PRIVATE_KEY)
    with pytest.raises(ValidationError, match="memory_access_events_people"):
        Settings(_env_file=None)


@pytest.mark.parametrize("environment", ["development", "production"])
@pytest.mark.parametrize(
    "key",
    [
        None,  # the shipped default
        "dev-audit-hmac-change-in-production",
        "change-me-audit-hmac-key-0123456789abcdef0123",
        "dev-secret-0123456789abcdef0123456789abcdef",
        "DEV-AUDIT-whatever-0123456789abcdef0123456789",
        "",
    ],
)
def test_denies_with_a_placeholder_key_refuses_to_start(_env, environment, key):
    _env.setenv("ENVIRONMENT", environment)
    _env.setenv("MEMORY_ACCESS_EVENTS_PEOPLE", "denies")
    if key is not None:
        _env.setenv("AUDIT_HMAC_KEY", key)
    with pytest.raises(ValidationError) as excinfo:
        Settings(_env_file=None)
    message = str(excinfo.value)
    assert "AUDIT_HMAC_KEY" in message
    if key:
        assert key not in message  # the value is never echoed


def test_off_with_the_placeholder_key_starts(_env):
    _env.setenv("MEMORY_ACCESS_EVENTS_PEOPLE", "off")
    settings = Settings(_env_file=None)
    assert settings.memory_access_events_people == "off"


@pytest.mark.parametrize("level", ["off", "denies"])
def test_accessor_reads_the_setting(level):
    fake = SimpleNamespace(memory_access_events_people=level)
    with patch("config.settings.get_settings", return_value=fake):
        assert people_level() == level
