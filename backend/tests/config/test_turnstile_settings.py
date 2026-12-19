"""TURNSTILE_SITE_KEY / TURNSTILE_SECRET_KEY / TURNSTILE_HOSTNAMES (#3243).

Off unless both keys are set; a half-configured setup refuses startup.
The values are Cloudflare's documented dummy test keys.
"""

import pytest
from pydantic import ValidationError

from config.settings import Settings

_ENVS = (
    "TURNSTILE_SITE_KEY",
    "TURNSTILE_SECRET_KEY",
    "TURNSTILE_HOSTNAMES",
    "TURNSTILE_ENABLED",
)
SITE_KEY = "1x00000000000000000000AA"
SECRET_KEY = "1x0000000000000000000000000000000AA"


@pytest.fixture
def clean_env(monkeypatch):
    for env in _ENVS:
        monkeypatch.delenv(env, raising=False)
    return monkeypatch


def _set(monkeypatch, site_key=None, secret_key=None, hostnames=None) -> None:
    for env, value in zip(_ENVS[:3], (site_key, secret_key, hostnames), strict=True):
        if value is not None:
            monkeypatch.setenv(env, value)


def test_off_by_default(clean_env):
    settings = Settings(_env_file=None)
    assert settings.turnstile_site_key == ""
    assert settings.turnstile_secret_key == ""
    assert settings.turnstile_hostnames == ""
    assert settings.turnstile_active is False
    assert settings.turnstile_hostname_set == frozenset()


def test_on_with_both_keys_and_a_hostname(clean_env):
    _set(clean_env, SITE_KEY, SECRET_KEY, "app.example.test")
    settings = Settings(_env_file=None)
    assert settings.turnstile_active is True
    assert settings.turnstile_site_key == SITE_KEY
    assert settings.turnstile_secret_key == SECRET_KEY
    assert settings.turnstile_hostname_set == frozenset({"app.example.test"})


def test_values_are_trimmed_and_hostnames_normalised(clean_env):
    _set(
        clean_env,
        f" {SITE_KEY}\n",
        f"\t{SECRET_KEY} ",
        " App.Example.TEST , localhost,,app.example.test ,",
    )
    settings = Settings(_env_file=None)
    assert settings.turnstile_site_key == SITE_KEY
    assert settings.turnstile_secret_key == SECRET_KEY
    assert settings.turnstile_hostnames == "app.example.test,localhost"
    assert settings.turnstile_hostname_set == frozenset({"app.example.test", "localhost"})


@pytest.mark.parametrize(
    ("site_key", "secret_key"),
    [(SITE_KEY, None), (None, SECRET_KEY), (SITE_KEY, ""), ("   ", SECRET_KEY)],
)
@pytest.mark.parametrize("hostnames", [None, "app.example.test"])
def test_one_key_without_the_other_refuses_to_start(clean_env, site_key, secret_key, hostnames):
    _set(clean_env, site_key, secret_key, hostnames)
    with pytest.raises(ValidationError, match="must be set together") as raised:
        Settings(_env_file=None)
    assert SECRET_KEY not in str(raised.value)


@pytest.mark.parametrize("hostnames", [None, "", "  ", " , ,"])
def test_both_keys_without_a_hostname_refuse_to_start(clean_env, hostnames):
    _set(clean_env, SITE_KEY, SECRET_KEY, hostnames)
    with pytest.raises(ValidationError, match="TURNSTILE_HOSTNAMES is empty") as raised:
        Settings(_env_file=None)
    assert SECRET_KEY not in str(raised.value)


@pytest.mark.parametrize(
    "hostnames",
    [
        "https://app.example.test",
        "app.example.test:3000",
        "app.example.test/login",
        "*.example.test",
        "app example.test",
        "app.example.test,-bad.example.test",
        ".example.test",
    ],
)
def test_an_entry_that_is_not_a_bare_hostname_refuses_to_start(clean_env, hostnames):
    _set(clean_env, SITE_KEY, SECRET_KEY, hostnames)
    with pytest.raises(ValidationError, match="TURNSTILE_HOSTNAMES entries must be hostnames"):
        Settings(_env_file=None)


def test_hostnames_alone_leave_it_off(clean_env):
    _set(clean_env, hostnames="app.example.test")
    assert Settings(_env_file=None).turnstile_active is False


def test_the_switch_turns_it_off_with_the_keys_set(clean_env):
    _set(clean_env, SITE_KEY, SECRET_KEY, "app.example.test")
    clean_env.setenv("TURNSTILE_ENABLED", "false")
    settings = Settings(_env_file=None)
    assert settings.turnstile_active is False
    assert settings.turnstile_site_key == SITE_KEY


def test_the_switch_defaults_to_on(clean_env):
    assert Settings(_env_file=None).turnstile_enabled is True


def test_the_switch_alone_does_not_turn_it_on(clean_env):
    clean_env.setenv("TURNSTILE_ENABLED", "true")
    assert Settings(_env_file=None).turnstile_active is False


@pytest.mark.parametrize(
    ("site_key", "secret_key", "hostnames"),
    [
        (SITE_KEY, None, "app.example.test"),
        (None, SECRET_KEY, "app.example.test"),
        (SITE_KEY, SECRET_KEY, None),
    ],
)
def test_a_half_configured_setup_is_refused_with_the_switch_off(
    clean_env, site_key, secret_key, hostnames
):
    _set(clean_env, site_key, secret_key, hostnames)
    clean_env.setenv("TURNSTILE_ENABLED", "false")
    with pytest.raises(ValidationError):
        Settings(_env_file=None)
