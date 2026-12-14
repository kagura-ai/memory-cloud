"""REQUIRE_MFA_FOR_PASSWORD (#3162)."""

import logging

import pytest
from pydantic import ValidationError

from config.settings import Settings

_ENVS = ("REQUIRE_MFA_FOR_PASSWORD", "SYSTEM_ADMIN_MODE")


@pytest.fixture
def clean_env(monkeypatch):
    for env in _ENVS:
        monkeypatch.delenv(env, raising=False)
    return monkeypatch


def test_defaults_to_off(clean_env):
    assert Settings(_env_file=None).require_mfa_for_password == "off"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("off", "off"),
        ("admins", "admins"),
        ("all", "all"),
        (" all\n", "all"),
        ("\tadmins ", "admins"),
    ],
)
def test_known_modes_are_accepted_after_trimming(clean_env, raw, expected):
    clean_env.setenv("REQUIRE_MFA_FOR_PASSWORD", raw)
    assert Settings(_env_file=None).require_mfa_for_password == expected


@pytest.mark.parametrize("raw", ["", "   ", "All", "ADMINS", "Off", "true", "on", "none"])
def test_blank_unknown_or_miscased_mode_refuses_to_start(clean_env, raw):
    # A blank value must not quietly mean "off": the deployment meant to set
    # something, and a typo that switches enforcement off is the failure.
    clean_env.setenv("REQUIRE_MFA_FOR_PASSWORD", raw)
    with pytest.raises(ValidationError, match="require_mfa_for_password"):
        Settings(_env_file=None)


@pytest.mark.parametrize("admin_mode", ["off", "service"])
def test_admins_outside_session_admin_mode_warns_and_starts(clean_env, caplog, admin_mode):
    clean_env.setenv("REQUIRE_MFA_FOR_PASSWORD", "admins")
    clean_env.setenv("SYSTEM_ADMIN_MODE", admin_mode)
    with caplog.at_level(logging.WARNING):
        settings = Settings(_env_file=None)
    assert settings.require_mfa_for_password == "admins"
    assert any("REQUIRE_MFA_FOR_PASSWORD=admins" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize(
    ("mode", "admin_mode"),
    [("admins", "session"), ("all", "off"), ("all", "service"), ("off", "service")],
)
def test_no_warning_otherwise(clean_env, caplog, mode, admin_mode):
    clean_env.setenv("REQUIRE_MFA_FOR_PASSWORD", mode)
    clean_env.setenv("SYSTEM_ADMIN_MODE", admin_mode)
    with caplog.at_level(logging.WARNING):
        Settings(_env_file=None)
    assert not any("REQUIRE_MFA_FOR_PASSWORD" in r.getMessage() for r in caplog.records)


# --- PASSWORD_LOGIN_ENABLED (#3162 PR 3) -------------------------------------------

_SWITCH_ENVS = ("PASSWORD_LOGIN_ENABLED", "ENABLE_EMAIL_SIGNUP")


@pytest.fixture
def switch_env(clean_env):
    for env in _SWITCH_ENVS:
        clean_env.delenv(env, raising=False)
    return clean_env


def test_password_login_is_on_by_default(switch_env):
    assert Settings(_env_file=None).password_login_enabled is True


@pytest.mark.parametrize(("raw", "expected"), [("false", False), ("true", True), ("0", False)])
def test_password_login_switch_reads_a_boolean(switch_env, raw, expected):
    switch_env.setenv("PASSWORD_LOGIN_ENABLED", raw)
    assert Settings(_env_file=None).password_login_enabled is expected


def _messages(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records]


def test_switch_off_with_email_signup_on_warns_and_starts(switch_env, caplog):
    switch_env.setenv("PASSWORD_LOGIN_ENABLED", "false")
    switch_env.setenv("ENABLE_EMAIL_SIGNUP", "true")
    with caplog.at_level(logging.WARNING):
        settings = Settings(_env_file=None)
    assert settings.enable_email_signup is True
    assert any(
        "PASSWORD_LOGIN_ENABLED=false" in m and "ENABLE_EMAIL_SIGNUP" in m
        for m in _messages(caplog)
    )


@pytest.mark.parametrize("mode", ["admins", "all"])
def test_switch_off_with_a_mode_warns_and_starts(switch_env, caplog, mode):
    switch_env.setenv("PASSWORD_LOGIN_ENABLED", "false")
    switch_env.setenv("REQUIRE_MFA_FOR_PASSWORD", mode)
    with caplog.at_level(logging.WARNING):
        settings = Settings(_env_file=None)
    assert settings.require_mfa_for_password == mode
    assert any(
        "PASSWORD_LOGIN_ENABLED=false" in m and f"REQUIRE_MFA_FOR_PASSWORD={mode}" in m
        for m in _messages(caplog)
    )


@pytest.mark.parametrize(
    ("switch", "signup", "mode"),
    [("true", "true", "all"), ("false", "false", "off"), ("true", "false", "admins")],
)
def test_no_switch_warning_otherwise(switch_env, caplog, switch, signup, mode):
    switch_env.setenv("PASSWORD_LOGIN_ENABLED", switch)
    switch_env.setenv("ENABLE_EMAIL_SIGNUP", signup)
    switch_env.setenv("REQUIRE_MFA_FOR_PASSWORD", mode)
    with caplog.at_level(logging.WARNING):
        Settings(_env_file=None)
    assert not any("PASSWORD_LOGIN_ENABLED" in m for m in _messages(caplog))
