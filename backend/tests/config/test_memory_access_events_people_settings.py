"""MEMORY_ACCESS_EVENTS_PEOPLE, MEMORY_ACCESS_EVENTS_AGENT_READ_LANES and their
accessors (#3165)."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest
from pydantic import ValidationError

from config.settings import Settings
from services.memory_access_event_writer import agent_read_lanes_on, people_level

PRIVATE_KEY = "a" * 64


@pytest.fixture
def _env(monkeypatch):
    monkeypatch.delenv("MEMORY_ACCESS_EVENTS_PEOPLE", raising=False)
    monkeypatch.delenv("MEMORY_ACCESS_EVENTS_AGENT_READ_LANES", raising=False)
    monkeypatch.delenv("AUDIT_HMAC_KEY", raising=False)
    monkeypatch.setenv("ENVIRONMENT", "development")
    return monkeypatch


def test_defaults_to_off(_env):
    assert Settings(_env_file=None).memory_access_events_people == "off"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("off", "off"),
        ("denies", "denies"),
        (" denies\n", "denies"),
        ("all", "all"),
        ("  all ", "all"),
    ],
)
def test_every_level_with_a_private_key_is_accepted(_env, raw, expected):
    _env.setenv("MEMORY_ACCESS_EVENTS_PEOPLE", raw)
    _env.setenv("AUDIT_HMAC_KEY", PRIVATE_KEY)
    assert Settings(_env_file=None).memory_access_events_people == expected


@pytest.mark.parametrize(
    "raw", ["ALL", "All", "Denies", "DENIES", "true", "1", "on", "full", "", "  "]
)
def test_unknown_empty_or_miscased_level_refuses_to_start(_env, raw):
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
@pytest.mark.parametrize("level", ["denies", "all"])
def test_a_level_with_a_placeholder_key_refuses_to_start(_env, environment, key, level):
    _env.setenv("ENVIRONMENT", environment)
    _env.setenv("MEMORY_ACCESS_EVENTS_PEOPLE", level)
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


@pytest.mark.parametrize("level", ["off", "denies", "all"])
def test_accessor_reads_the_setting(level):
    fake = SimpleNamespace(memory_access_events_people=level)
    with patch("config.settings.get_settings", return_value=fake):
        assert people_level() == level


# --- MEMORY_ACCESS_EVENTS_AGENT_READ_LANES (D10) -------------------------------


def test_agent_read_lanes_default_to_off(_env):
    assert Settings(_env_file=None).memory_access_events_agent_read_lanes is False


@pytest.mark.parametrize(("raw", "expected"), [("true", True), ("false", False), ("1", True)])
def test_agent_read_lanes_parse_as_a_boolean(_env, raw, expected):
    _env.setenv("MEMORY_ACCESS_EVENTS_AGENT_READ_LANES", raw)
    assert Settings(_env_file=None).memory_access_events_agent_read_lanes is expected


def test_agent_read_lanes_need_no_private_key(_env):
    # Agent rows hash queries with the deployment key as before; the people
    # level alone carries the placeholder refusal.
    _env.setenv("MEMORY_ACCESS_EVENTS_AGENT_READ_LANES", "true")
    assert Settings(_env_file=None).memory_access_events_agent_read_lanes is True


@pytest.mark.parametrize("on", [True, False])
def test_agent_read_lanes_accessor_reads_the_setting(on):
    fake = SimpleNamespace(memory_access_events_agent_read_lanes=on)
    with patch("config.settings.get_settings", return_value=fake):
        assert agent_read_lanes_on() is on
