"""AUDIT_STDOUT_MIRROR: the trails the stdout mirror writes (#3166)."""

import pytest
from pydantic import ValidationError

from config.settings import AUDIT_STDOUT_MIRROR_TRAILS, Settings
from services.audit_envelope import TRAILS

PRIVATE_KEY = "b" * 64


@pytest.fixture
def _env(monkeypatch):
    monkeypatch.delenv("AUDIT_STDOUT_MIRROR", raising=False)
    monkeypatch.delenv("AUDIT_HMAC_KEY", raising=False)
    monkeypatch.setenv("ENVIRONMENT", "development")
    return monkeypatch


def test_the_mirror_names_the_envelope_trails():
    assert AUDIT_STDOUT_MIRROR_TRAILS == TRAILS


def test_defaults_to_off(_env):
    settings = Settings(_env_file=None)
    assert settings.audit_stdout_mirror == ""
    assert settings.audit_stdout_mirror_trails == frozenset()


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("audit_logs", {"audit_logs"}),
        (" audit_logs , access_events ,", {"audit_logs", "access_events"}),
        ("operation_history,audit_logs,audit_logs", {"audit_logs", "operation_history"}),
        ("audit_logs,operation_history,access_events", set(AUDIT_STDOUT_MIRROR_TRAILS)),
        (" , ", set()),
        ("", set()),
    ],
)
def test_trail_names_are_parsed(_env, raw, expected):
    _env.setenv("AUDIT_STDOUT_MIRROR", raw)
    _env.setenv("AUDIT_HMAC_KEY", PRIVATE_KEY)
    assert Settings(_env_file=None).audit_stdout_mirror_trails == frozenset(expected)


@pytest.mark.parametrize("raw", ["audit_log", "AUDIT_LOGS", "all", "audit_logs,history", "true"])
def test_an_unknown_trail_refuses_to_start(_env, raw):
    _env.setenv("AUDIT_STDOUT_MIRROR", raw)
    _env.setenv("AUDIT_HMAC_KEY", PRIVATE_KEY)
    with pytest.raises(ValidationError, match="AUDIT_STDOUT_MIRROR names unknown trail"):
        Settings(_env_file=None)


@pytest.mark.parametrize("key", [None, "change-me-audit-hmac-key", "dev-audit-hmac-0123456789"])
def test_a_mirror_with_a_placeholder_key_refuses_to_start(_env, key):
    # Outside production too (production refuses a placeholder key anyway).
    _env.setenv("AUDIT_STDOUT_MIRROR", "audit_logs")
    if key is not None:
        _env.setenv("AUDIT_HMAC_KEY", key)
    with pytest.raises(ValidationError) as excinfo:
        Settings(_env_file=None)
    message = str(excinfo.value)
    assert "AUDIT_STDOUT_MIRROR requires a private AUDIT_HMAC_KEY" in message
    if key:
        assert key not in message


def test_off_with_the_placeholder_key_starts(_env):
    assert Settings(_env_file=None).audit_stdout_mirror_trails == frozenset()
