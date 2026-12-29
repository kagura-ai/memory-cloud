"""OAUTH_SURFACE_AUDIENCE_CLIENTS (#3360): strict parsing, refused at startup.

The setting lists the OAuth client ids whose tokens the server binds to the
API+MCP audience. Empty (the default) lists none and checks nothing. A
malformed value, or a list while that audience does not exist in this
deployment, stops the process; the message never repeats a configured value.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from auth.mcp_resource import SURFACE_RESOURCE_PATH, assignable_surface_audience
from config.oauth_surface_clients import parse_surface_audience_clients
from config.settings import Settings

ENV = "OAUTH_SURFACE_AUDIENCE_CLIENTS"


@pytest.fixture(autouse=True)
def env(monkeypatch):
    for key in (ENV, "MCP_BASE_PATH", "FRONTEND_URL"):
        monkeypatch.delenv(key, raising=False)
    return monkeypatch


def _refused(env, raw: str) -> str:
    env.setenv(ENV, raw)
    with pytest.raises(ValidationError) as excinfo:
        Settings(_env_file=None)
    return str(excinfo.value)


@pytest.mark.parametrize("raw", ["", "   ", "\t\n", None])
def test_blank_lists_no_client(raw) -> None:
    assert parse_surface_audience_clients(raw) == frozenset()


def test_the_default_lists_no_client() -> None:
    settings = Settings(_env_file=None)
    assert settings.oauth_surface_audience_clients == ""
    assert settings.oauth_surface_audience_client_ids == frozenset()


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("example-cli", {"example-cli"}),
        ("example-cli,oauth_AbC-_9.x", {"example-cli", "oauth_AbC-_9.x"}),
        ("  example-cli , second-cli\n", {"example-cli", "second-cli"}),
        ("example-cli,example-cli", {"example-cli"}),
        # Ids are compared exactly: case matters.
        ("Example-CLI,example-cli", {"Example-CLI", "example-cli"}),
        ("a" * 48, {"a" * 48}),
    ],
)
def test_client_ids(env, raw: str, expected: set[str]) -> None:
    env.setenv(ENV, raw)
    assert Settings(_env_file=None).oauth_surface_audience_client_ids == frozenset(expected)


def test_the_parsed_value_is_cached() -> None:
    assert parse_surface_audience_clients("a-1,b-2") is parse_surface_audience_clients("a-1,b-2")


@pytest.mark.parametrize(
    ("entry", "position"),
    [
        ("good-cli,", 2),
        (",good-cli", 1),
        ("good-cli, ,other-cli", 2),
        ("good-cli,SENTINEL cli", 2),
        ("SENTINEL;cli", 1),
        ("https://SENTINEL.example/client", 1),
        ('["SENTINEL"]', 1),
        ("good-cli,-SENTINEL", 2),
        ("SENTINEL\u00e9", 1),
        ("SENTINEL\u00a0", 1),
        ("SENTINEL".ljust(49, "a"), 1),
    ],
)
def test_a_malformed_entry_is_refused_by_position(env, entry: str, position: int) -> None:
    message = _refused(env, entry)
    assert ENV in message
    assert f"entry {position} " in message
    assert "SENTINEL" not in message
    assert "good-cli" not in message


# ------------------------------------------------ the audience must exist


@pytest.mark.parametrize("base_path", ["/", "/resource", "/resource/", SURFACE_RESOURCE_PATH])
def test_a_list_is_refused_when_the_mcp_base_path_swallows_the_audience(env, base_path) -> None:
    env.setenv("FRONTEND_URL", "https://sentinel-host.example.org")
    env.setenv("MCP_BASE_PATH", base_path)
    message = _refused(env, "SENTINEL-cli")
    for name in (ENV, "MCP_BASE_PATH", "FRONTEND_URL"):
        assert name in message
    assert "sentinel" not in message.lower()
    assert SURFACE_RESOURCE_PATH not in message


@pytest.mark.parametrize("frontend", ["", "/", "sentinel-host", "https://a..example.org"])
def test_a_list_is_refused_without_a_usable_base_url(env, frontend: str) -> None:
    env.setenv("FRONTEND_URL", frontend)
    message = _refused(env, "example-cli")
    assert ENV in message
    assert "sentinel" not in message


@pytest.mark.parametrize("raw", [None, "", "  "])
@pytest.mark.parametrize("base_path", ["/", SURFACE_RESOURCE_PATH])
def test_an_empty_list_checks_nothing(env, raw: str | None, base_path: str) -> None:
    env.setenv("MCP_BASE_PATH", base_path)
    if raw is not None:
        env.setenv(ENV, raw)
    assert assignable_surface_audience() is None
    assert Settings(_env_file=None).oauth_surface_audience_client_ids == frozenset()


def test_the_check_reads_what_the_grants_read(env) -> None:
    """The base URL of the process environment decides, at start as at runtime."""
    env.setenv(ENV, "example-cli")
    env.setenv("FRONTEND_URL", "https://memory.example.org")
    assert assignable_surface_audience() is not None
    assert Settings(_env_file=None)

    env.setenv("FRONTEND_URL", "not a url")
    assert assignable_surface_audience() is None
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


@pytest.mark.parametrize("in_environment", [None, "https://other.example.org"])
def test_a_list_is_refused_when_the_settings_hold_another_base_url(env, in_environment) -> None:
    """A base URL that is only in the settings env file is never bound to a token."""
    env.setenv(ENV, "example-cli")
    if in_environment is not None:
        env.setenv("FRONTEND_URL", in_environment)
    with pytest.raises(ValidationError) as excinfo:
        Settings(_env_file=None, frontend_url="https://sentinel-host.example.org")
    message = str(excinfo.value)
    assert ENV in message
    assert "FRONTEND_URL" in message
    assert "sentinel" not in message
    assert "other.example" not in message
