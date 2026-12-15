"""The audit reader token (#3166), validated like a service credential.

``AUDIT_READER_TOKEN`` is empty by default (no reader credential: the export
API admits system admins only). ``AUDIT_READER_TOKEN_PREVIOUS`` lists earlier
tokens still accepted during a rotation; ``AUDIT_READER_ALLOWED_CIDRS`` limits
the client addresses. A value with blanks (or a comma in the current token)
refuses start-up everywhere. Under ENVIRONMENT=production a set value must be
private, at least 32 characters, and its own: not the system-admin (current or
previous), billing, worker or edge-reporter service credential. A refusal names
the variable, never its value.
"""

from __future__ import annotations

import ipaddress
import logging
import secrets

import pytest
from pydantic import ValidationError

from config.settings import Settings

_ENVS = (
    "AUDIT_READER_TOKEN",
    "AUDIT_READER_TOKEN_PREVIOUS",
    "AUDIT_READER_ALLOWED_CIDRS",
    "MCP_PUBLIC_DOMAINS_TLS_REPORTER_TOKEN",
    "SYSTEM_ADMIN_MODE",
    "SYSTEM_ADMIN_SERVICE_TOKEN",
    "SYSTEM_ADMIN_SERVICE_TOKEN_PREVIOUS",
    "BILLING_SERVICE_TOKEN",
    "WORKER_SERVICE_TOKEN",
    "ENVIRONMENT",
)
VARIABLE = "AUDIT_READER_TOKEN"


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for env in _ENVS:
        monkeypatch.delenv(env, raising=False)


def _production(**overrides: str) -> Settings:
    values = {
        "environment": "production",
        "api_key_secret": secrets.token_hex(32),
        "audit_hmac_key": secrets.token_hex(32),
        "audit_pseudo_salt": secrets.token_hex(16),
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)


def test_defaults_are_empty_and_tokens_never_in_the_repr():
    settings = Settings(_env_file=None)
    assert settings.audit_reader_token == ""
    assert settings.audit_reader_token_previous == ""
    assert settings.audit_reader_allowed_cidrs == ""
    assert settings.audit_reader_previous_tokens == ()
    assert settings.audit_reader_allowed_networks == ()
    current, previous = secrets.token_hex(32), secrets.token_hex(32)
    settings = Settings(
        _env_file=None, audit_reader_token=current, audit_reader_token_previous=previous
    )
    assert current not in repr(settings)
    assert previous not in repr(settings)


def test_previous_tokens_are_split_stripped_and_deduplicated():
    current, one, two = (secrets.token_hex(32) for _ in range(3))
    settings = Settings(
        _env_file=None,
        audit_reader_token=current,
        audit_reader_token_previous=f" {one} ,,{two},{one}",
    )
    assert settings.audit_reader_previous_tokens == (one, two)


def test_a_previous_token_repeating_the_current_one_is_ignored_with_a_warning(caplog):
    current = secrets.token_hex(32)
    with caplog.at_level(logging.WARNING):
        settings = Settings(
            _env_file=None, audit_reader_token=current, audit_reader_token_previous=current
        )
    assert settings.audit_reader_previous_tokens == ()
    assert "AUDIT_READER_TOKEN_PREVIOUS repeats AUDIT_READER_TOKEN" in caplog.text
    assert current not in caplog.text


def test_previous_tokens_without_a_current_one_are_ignored_with_a_warning(caplog):
    previous = secrets.token_hex(32)
    with caplog.at_level(logging.WARNING):
        Settings(_env_file=None, audit_reader_token_previous=previous)
    assert "AUDIT_READER_TOKEN is empty" in caplog.text
    assert previous not in caplog.text


@pytest.mark.parametrize(
    "blank", [" ", f" {'a' * 40}", f"{'a' * 40}\n", "a" * 20 + " " + "a" * 20, "a" * 20 + ","]
)
def test_a_token_with_blanks_or_a_comma_refuses_to_start_everywhere(blank):
    with pytest.raises(ValidationError, match=VARIABLE) as info:
        Settings(_env_file=None, audit_reader_token=blank)
    assert "a" * 20 not in str(info.value)


def test_a_previous_token_with_a_blank_refuses_to_start_everywhere():
    with pytest.raises(ValidationError, match="AUDIT_READER_TOKEN_PREVIOUS") as info:
        Settings(
            _env_file=None,
            audit_reader_token=secrets.token_hex(32),
            audit_reader_token_previous="a" * 20 + " " + "a" * 20,
        )
    assert "a" * 20 not in str(info.value)


def test_allowed_cidrs_are_parsed_and_a_malformed_range_refuses_to_start():
    settings = Settings(_env_file=None, audit_reader_allowed_cidrs="10.0.0.0/8, ,fd00::/8")
    assert settings.audit_reader_allowed_networks == (
        ipaddress.ip_network("10.0.0.0/8"),
        ipaddress.ip_network("fd00::/8"),
    )
    with pytest.raises(ValidationError):
        Settings(_env_file=None, audit_reader_allowed_cidrs="10.0.0.5/8")
    with pytest.raises(ValidationError):
        Settings(_env_file=None, audit_reader_allowed_cidrs="not-a-range")


def test_a_short_token_is_allowed_outside_production():
    assert Settings(_env_file=None, audit_reader_token="short").audit_reader_token == "short"


def test_production_accepts_a_strong_dedicated_token_and_an_unset_one():
    assert _production().audit_reader_token == ""
    token, previous = secrets.token_hex(32), secrets.token_hex(32)
    settings = _production(audit_reader_token=token, audit_reader_token_previous=previous)
    assert settings.audit_reader_token == token
    assert settings.audit_reader_previous_tokens == (previous,)


@pytest.mark.parametrize(
    "weak", ["changeme", "change-me-audit-reader", "dev-secret-x" * 4, "a" * 31]
)
def test_production_refuses_a_weak_token(weak):
    with pytest.raises(ValidationError, match=VARIABLE) as info:
        _production(audit_reader_token=weak)
    assert weak not in str(info.value)


@pytest.mark.parametrize("weak", ["changeme", "a" * 31])
def test_production_refuses_a_weak_previous_token(weak):
    with pytest.raises(ValidationError, match="AUDIT_READER_TOKEN_PREVIOUS") as info:
        _production(
            audit_reader_token=secrets.token_hex(32),
            audit_reader_token_previous=f"{secrets.token_hex(32)},{weak}",
        )
    assert weak not in str(info.value)


@pytest.mark.parametrize(
    "other",
    [
        "system_admin_service_token",
        "system_admin_service_token_previous",
        "billing_service_token",
        "worker_service_token",
        "mcp_public_domains_tls_reporter_token",
    ],
)
@pytest.mark.parametrize("slot", ["current", "previous"])
def test_production_refuses_a_token_shared_with_another_service(other, slot):
    shared = secrets.token_hex(32)
    fields = {other: shared}
    if slot == "current":
        fields["audit_reader_token"] = shared
    else:
        fields["audit_reader_token"] = secrets.token_hex(32)
        fields["audit_reader_token_previous"] = shared
    if other == "system_admin_service_token_previous":
        fields["system_admin_service_token"] = secrets.token_hex(32)
    with pytest.raises(ValidationError, match=VARIABLE) as info:
        _production(**fields)
    assert shared not in str(info.value)
