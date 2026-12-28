"""Aggregate counters for accepted OAuth Bearer requests (#3356).

The counter, the three classifiers and the flusher of
``auth.oauth_usage_observation``, without a database: the flusher gets a
session double that answers the one client lookup. The REST and MCP hooks
are in ``test_oauth_usage_rest_hook.py`` and
``tests/mcp_server/test_oauth_usage_mcp_hook.py``.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import structlog

_BACKEND_SRC = Path(__file__).resolve().parents[2] / "src"
if str(_BACKEND_SRC) not in sys.path:
    sys.path.insert(0, str(_BACKEND_SRC))

from auth import mcp_resource  # noqa: E402
from auth import oauth_usage_observation as obs  # noqa: E402
from auth.oauth_usage_observation import (  # noqa: E402
    AUDIENCE_CLASSES,
    CLIENT_CLASSES,
    ROUTE_FAMILIES,
    SCOPE_CLASSES,
    ClientFacts,
    OAuthUsageObserver,
    classify_audience,
    classify_client,
    classify_scope,
    observe_oauth_accept,
)
from config.settings import get_settings  # noqa: E402

_MCP = "https://memory.example.com/mcp"
# The audience that names the REST API and the MCP endpoint together.
_SURFACE = f"https://memory.example.com{mcp_resource.SURFACE_RESOURCE_PATH}"


@pytest.fixture(autouse=True)
def _published_resource(monkeypatch):
    monkeypatch.setenv("FRONTEND_URL", "https://memory.example.com")
    monkeypatch.delenv("MCP_BASE_PATH", raising=False)


@pytest.fixture(autouse=True)
def _no_process_observer(monkeypatch):
    """Every test starts and ends with the observation off."""
    monkeypatch.setattr(obs, "_observer", None)


class _Sessions:
    """A session factory double: answers the client lookup from ``rows``."""

    def __init__(self, rows: list[ClientFacts] | None = None) -> None:
        self.rows = rows or []
        self.fail: BaseException | None = None
        self.hang = False
        self.statements = 0
        self.opened = 0

    def __call__(self) -> _Sessions:
        self.opened += 1
        return self

    async def __aenter__(self) -> _Sessions:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def execute(self, statement: Any) -> list[SimpleNamespace]:
        self.statements += 1
        if self.hang:
            await asyncio.sleep(3600)
        if self.fail is not None:
            raise self.fail
        return [
            SimpleNamespace(
                client_id=row.client_id,
                provider=row.provider,
                owner_id=row.owner_id,
                token_endpoint_auth_method=row.token_endpoint_auth_method,
            )
            for row in self.rows
        ]


def _observer(sessions: _Sessions | None = None, **kwargs: Any) -> OAuthUsageObserver:
    return OAuthUsageObserver(session_factory=sessions or _Sessions(), **kwargs)


def _usage(logs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [entry for entry in logs if entry["event"] == "oauth_bearer_usage"]


# ---------------------------------------------------------------------------
# Classifier tables
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("resource", "expected"),
    [
        (None, "none"),
        ("", "none"),
        (_MCP, "mcp"),
        ("https://memory.example.com/mcp/w/3f1c", "mcp"),
        ("https://memory.example.com/mcp?profile=core", "mcp"),
        ("https://memory.example.com:443/mcp", "mcp"),
        ("https://MEMORY.example.com/mcp", "mcp"),
        ("https://other.example/mcp", "other"),
        ("https://user@memory.example.com/mcp", "other"),
        ("https://memory.example.com/mcp/../api", "other"),
        ("https://memory.example.com/api/v1", "other"),
        ("not a url", "other"),
        (12345, "other"),
        (_SURFACE, "surface"),
        (f"https://MEMORY.example.com:443{mcp_resource.SURFACE_RESOURCE_PATH}", "surface"),
        (f"{_SURFACE}/", "other"),
        (f"{_SURFACE}?profile=core", "other"),
        (f"{_SURFACE}/w/3f1c", "other"),
        (f"https://other.example{mcp_resource.SURFACE_RESOURCE_PATH}", "other"),
        (f"https://user@memory.example.com{mcp_resource.SURFACE_RESOURCE_PATH}", "other"),
    ],
)
def test_audience_classes(resource, expected):
    assert classify_audience(resource) == expected


def test_audience_class_names():
    """``none``, ``mcp`` and ``other`` as before; ``surface`` added."""
    assert AUDIENCE_CLASSES == ("none", "mcp", "surface", "other")
    assert AUDIENCE_CLASSES is mcp_resource.AUDIENCE_CLASSES


def test_the_counters_use_the_one_audience_classifier(monkeypatch):
    """What the validators call an audience class is what is counted."""
    seen: list[object] = []

    def audience_class(value: object) -> str:
        seen.append(value)
        return "surface"

    monkeypatch.setattr(mcp_resource, "audience_class", audience_class)
    assert classify_audience("anything") == "surface"

    observer = _observer()
    observer.record("mcp", "c-1", "a stored value", "memory:read")
    assert observer._counts == {("mcp", "c-1", "surface", "memory"): 1}
    assert seen == ["anything", "a stored value"]


def test_no_surface_class_when_the_mcp_endpoint_is_at_the_root(monkeypatch):
    monkeypatch.setenv("MCP_BASE_PATH", "/")
    assert classify_audience(_SURFACE) == "mcp"


async def test_surface_audience_is_counted_as_its_own_class():
    observer = _observer(_Sessions([_facts(client_id="c-1", provider="claude")]))
    observer.record("mcp", "c-1", _SURFACE, "memory:read")
    observer.record("rest", "c-1", _SURFACE, "memory:read")
    observer.record("rest", "c-1", _SURFACE, "memory:read")
    observer.record("rest", "c-1", f"{_SURFACE}/", "memory:read")

    with structlog.testing.capture_logs() as logs:
        await observer.flush()

    events = {(e["route_family"], e["audience_class"], e["count"]) for e in _usage(logs)}
    assert events == {("mcp", "surface", 1), ("rest", "surface", 2), ("rest", "other", 1)}
    assert _SURFACE not in json.dumps(logs, default=str)
    assert mcp_resource.SURFACE_RESOURCE_PATH not in json.dumps(logs, default=str)


@pytest.mark.parametrize(
    ("scope", "expected"),
    [
        ("memory:read", "memory"),
        ("memory:read memory:write", "memory"),
        ("openid memory:admin", "memory"),
        ("openid,memory:read", "memory"),
        (None, "no_memory"),
        ("", "no_memory"),
        ("openid offline_access", "no_memory"),
        ("memoryx:read", "no_memory"),
        (7, "no_memory"),
    ],
)
def test_scope_classes(scope, expected):
    assert classify_scope(scope) == expected


def _facts(
    client_id: str = "c-1",
    provider: str | None = "custom",
    owner_id: str | None = None,
    method: str | None = "none",
) -> ClientFacts:
    return ClientFacts(
        client_id=client_id,
        provider=provider,
        owner_id=owner_id,
        token_endpoint_auth_method=method,
    )


@pytest.mark.parametrize(
    ("facts", "expected"),
    [
        (None, "unknown"),
        (_facts(provider="deployment", method="client_secret_post"), "deployment"),
        # The deployment marker wins even on the fixed public client id.
        (_facts(client_id="kagura-cli", provider="deployment"), "deployment"),
        (_facts(client_id="kagura-cli"), "cli_seeded"),
        # The fixed id alone is not enough: the seed keeps an earlier row.
        (
            _facts(client_id="kagura-cli", owner_id="u-1", method="client_secret_post"),
            "user_created",
        ),
        (_facts(client_id="kagura-cli", method="client_secret_post"), "legacy_unowned"),
        (_facts(provider="operator_registered"), "dcr_operator"),
        (_facts(provider="claude"), "dcr_builtin"),
        (_facts(provider="google_connected_apps"), "dcr_builtin"),
        (_facts(provider="claude", owner_id="u-1", method="client_secret_post"), "user_created"),
        (_facts(provider="custom", owner_id="u-1", method="client_secret_post"), "user_created"),
        (_facts(provider="custom"), "legacy_unowned"),
        (_facts(provider=None), "legacy_unowned"),
        (_facts(provider=""), "legacy_unowned"),
    ],
)
def test_client_classes(facts, expected):
    assert classify_client(facts) == expected
    assert expected in CLIENT_CLASSES


def test_cli_client_id_matches_the_seed_migration():
    """The fixed public client id is the one the seed migration inserts."""
    seed = (
        Path(__file__).resolve().parents[2]
        / "alembic"
        / "versions"
        / "e10_624_seed_kagura_cli_client.py"
    ).read_text()
    assert f'_CLIENT_ID = "{obs.CLI_SEEDED_CLIENT_ID}"' in seed


# ---------------------------------------------------------------------------
# Counter
# ---------------------------------------------------------------------------


def test_record_counts_per_key():
    observer = _observer()
    observer.record("rest", "c-1", None, "memory:read")
    observer.record("rest", "c-1", None, "memory:read")
    observer.record("mcp", "c-1", _MCP, "openid")
    observer.record("rest", "c-2", "https://other.example/x", "memory:read")

    assert observer.pending() == 4
    assert observer._counts == {
        ("rest", "c-1", "none", "memory"): 2,
        ("mcp", "c-1", "mcp", "no_memory"): 1,
        ("rest", "c-2", "other", "memory"): 1,
    }


def test_record_ignores_an_unknown_route_family():
    observer = _observer()
    observer.record("/api/v1/memories", "c-1", None, "memory:read")
    assert observer.pending() == 0


def test_full_counter_counts_into_the_overflow_bucket():
    observer = _observer(max_keys=3)
    for index in range(3):
        observer.record("rest", f"c-{index}", None, "memory:read")
    # A known key still counts under its own key.
    observer.record("rest", "c-0", None, "memory:read")
    # New keys do not grow the table.
    for index in range(100):
        observer.record("rest", f"new-{index}", None, "memory:read")
        observer.record("mcp", f"new-{index}", _MCP, None)

    assert len(observer._counts) == 3
    assert observer._counts[("rest", "c-0", "none", "memory")] == 2
    assert observer._overflow == {
        ("rest", "none", "memory"): 100,
        ("mcp", "mcp", "no_memory"): 100,
    }
    # The overflow bucket holds no client id, so it is bounded by the classes.
    bound = len(ROUTE_FAMILIES) * len(AUDIENCE_CLASSES) * len(SCOPE_CLASSES)
    assert len(observer._overflow) <= bound
    assert observer.pending() == 204


async def test_overflow_is_emitted_as_its_own_client_class():
    observer = _observer(_Sessions([_facts(client_id="c-0", provider="claude")]), max_keys=1)
    observer.record("rest", "c-0", None, "memory:read")
    observer.record("rest", "c-1", None, "memory:read")
    observer.record("rest", "c-2", None, "memory:read")

    with structlog.testing.capture_logs() as logs:
        await observer.flush()

    events = {(e["client_class"], e["count"]) for e in _usage(logs)}
    assert events == {("dcr_builtin", 1), ("overflow", 2)}
    assert observer.pending() == 0


def test_hook_is_a_no_op_while_the_observation_is_off():
    assert obs.get_oauth_usage_observer() is None
    assert observe_oauth_accept("rest", "c-1", None, "memory:read") is None


@pytest.mark.parametrize("error", [Exception("x"), RuntimeError("x"), ValueError("x")])
@pytest.mark.parametrize("target", ["record", "classify_audience", "classify_scope"])
def test_hook_never_raises(monkeypatch, target, error):
    observer = _observer()
    monkeypatch.setattr(obs, "_observer", observer)

    def boom(*args: Any, **kwargs: Any) -> None:
        raise error

    if target == "record":
        monkeypatch.setattr(OAuthUsageObserver, "record", boom)
    else:
        monkeypatch.setattr(obs, target, boom)

    assert observe_oauth_accept("rest", "c-1", _MCP, "memory:read") is None
    assert observer.pending() == 0


def test_hook_counts_when_the_resource_check_raises(monkeypatch):
    """A failing audience rule loses that one count and nothing else."""
    observer = _observer()
    monkeypatch.setattr(obs, "_observer", observer)

    def boom(value: str) -> bool:
        raise RuntimeError("x")

    monkeypatch.setattr(obs.mcp_resource, "is_same_mcp_resource", boom)
    assert observe_oauth_accept("mcp", "c-1", _MCP, "memory:read") is None
    assert observer.pending() == 0
    # A token without a resource never reaches the rule.
    observe_oauth_accept("mcp", "c-1", None, "memory:read")
    assert observer.pending() == 1


# ---------------------------------------------------------------------------
# Flusher
# ---------------------------------------------------------------------------


async def test_flush_emits_one_event_per_class_key():
    sessions = _Sessions(
        [
            _facts(client_id="kagura-cli"),
            _facts(client_id="dcr-1", provider="claude"),
            _facts(client_id="dcr-2", provider="chatgpt"),
        ]
    )
    observer = _observer(sessions)
    for _ in range(3):
        observer.record("rest", "kagura-cli", None, "memory:read memory:write")
    observer.record("mcp", "dcr-1", _MCP, "memory:read")
    observer.record("mcp", "dcr-2", _MCP, "memory:read")
    observer.record("mcp", "gone", None, "openid")

    with structlog.testing.capture_logs() as logs:
        await observer.flush()

    events = _usage(logs)
    assert sorted(
        (e["route_family"], e["client_class"], e["audience_class"], e["scope_class"], e["count"])
        for e in events
    ) == [
        # Two clients of one class fold into one event.
        ("mcp", "dcr_builtin", "mcp", "memory", 2),
        ("mcp", "unknown", "none", "no_memory", 1),
        ("rest", "cli_seeded", "none", "memory", 3),
    ]
    for event in events:
        assert set(event) == {
            "event",
            "log_level",
            "route_family",
            "client_class",
            "audience_class",
            "scope_class",
            "count",
            "window_seconds",
        }
        assert event["log_level"] == "info"
        assert isinstance(event["window_seconds"], int)
        assert event["window_seconds"] >= 0
    # One statement resolved every client id; the ids are gone afterwards.
    assert sessions.statements == 1
    assert observer.pending() == 0
    assert observer._counts == {}


async def test_flush_of_an_empty_window_is_silent_and_opens_no_session():
    sessions = _Sessions()
    observer = _observer(sessions)
    with structlog.testing.capture_logs() as logs:
        await observer.flush()
    assert logs == []
    assert sessions.opened == 0


async def test_flush_without_a_client_id_opens_no_session():
    sessions = _Sessions()
    observer = _observer(sessions)
    observer.record("mcp", None, None, "memory:read")
    with structlog.testing.capture_logs() as logs:
        await observer.flush()
    assert [(e["client_class"], e["count"]) for e in _usage(logs)] == [("unknown", 1)]
    assert sessions.opened == 0


@pytest.mark.parametrize("error", [RuntimeError("database is down"), TimeoutError()])
async def test_flush_failure_drops_the_window_only(error):
    sessions = _Sessions([_facts(client_id="c-1", provider="claude")])
    sessions.fail = error
    observer = _observer(sessions)
    observer.record("rest", "c-1", None, "memory:read")
    observer.record("rest", "c-1", None, "memory:read")

    with structlog.testing.capture_logs() as logs:
        await observer.flush()  # does not raise

    assert _usage(logs) == []
    assert logs == [
        {
            "event": "oauth_bearer_usage_flush_failed",
            "log_level": "warning",
            "error_type": type(error).__name__,
            "dropped": 2,
        }
    ]
    assert observer.pending() == 0

    # A later window still flushes.
    sessions.fail = None
    observer.record("rest", "c-1", None, "memory:read")
    with structlog.testing.capture_logs() as logs:
        await observer.flush()
    assert [(e["client_class"], e["count"]) for e in _usage(logs)] == [("dcr_builtin", 1)]


async def test_flush_is_bounded_by_the_resolve_timeout():
    sessions = _Sessions()
    sessions.hang = True
    observer = _observer(sessions, resolve_timeout=0.05)
    observer.record("rest", "c-1", None, "memory:read")

    with structlog.testing.capture_logs() as logs:
        await asyncio.wait_for(observer.flush(), timeout=5)

    assert [e["event"] for e in logs] == ["oauth_bearer_usage_flush_failed"]
    assert logs[0]["error_type"] == "TimeoutError"


async def test_flush_failure_while_emitting_does_not_raise(monkeypatch):
    observer = _observer(_Sessions())
    observer.record("mcp", None, None, "memory:read")

    def boom(facts: ClientFacts | None) -> str:
        raise ValueError("x")

    monkeypatch.setattr(obs, "classify_client", boom)
    with structlog.testing.capture_logs() as logs:
        await observer.flush()
    assert [e["event"] for e in logs] == ["oauth_bearer_usage_flush_failed"]


async def test_resolution_asks_in_chunks():
    sessions = _Sessions()
    observer = _observer(sessions, max_keys=5000)
    for index in range(obs._RESOLVE_CHUNK + 1):
        observer.record("rest", f"c-{index}", None, "memory:read")
    with structlog.testing.capture_logs() as logs:
        await observer.flush()
    assert sessions.statements == 2
    assert sessions.opened == 1
    assert [e["count"] for e in _usage(logs)] == [obs._RESOLVE_CHUNK + 1]


async def test_background_task_flushes_each_window_and_at_stop():
    sessions = _Sessions([_facts(client_id="c-1", provider="claude")])
    observer = _observer(sessions, flush_interval=0.02)
    with structlog.testing.capture_logs() as logs:
        observer.start()
        observer.record("rest", "c-1", None, "memory:read")
        for _ in range(200):
            if _usage(logs):
                break
            await asyncio.sleep(0.01)
        assert [e["count"] for e in _usage(logs)] == [1]

        observer.record("rest", "c-1", None, "memory:read")
        observer.record("rest", "c-1", None, "memory:read")
        await observer.stop(timeout=5)

    assert sum(e["count"] for e in _usage(logs)) == 3
    assert observer._task is None


async def test_background_task_survives_a_failing_window():
    sessions = _Sessions([_facts(client_id="c-1", provider="claude")])
    sessions.fail = RuntimeError("down")
    observer = _observer(sessions, flush_interval=0.02)
    with structlog.testing.capture_logs() as logs:
        observer.start()
        observer.record("rest", "c-1", None, "memory:read")
        for _ in range(200):
            if logs:
                break
            await asyncio.sleep(0.01)
        sessions.fail = None
        observer.record("rest", "c-1", None, "memory:read")
        await observer.stop(timeout=5)

    assert [e["event"] for e in logs] == ["oauth_bearer_usage_flush_failed", "oauth_bearer_usage"]


async def test_stop_gives_up_on_a_hanging_flush():
    sessions = _Sessions()
    sessions.hang = True
    observer = _observer(sessions, flush_interval=3600, resolve_timeout=3600)
    observer.start()
    observer.record("rest", "c-1", None, "memory:read")
    await asyncio.wait_for(observer.stop(timeout=0.05), timeout=5)
    assert observer._task is None


# ---------------------------------------------------------------------------
# The process's observer and the setting
# ---------------------------------------------------------------------------


def test_setting_is_off_by_default():
    assert type(get_settings()).model_fields["oauth_usage_observation_enabled"].default is False


async def test_start_does_nothing_while_the_setting_is_off(monkeypatch):
    monkeypatch.setattr(get_settings(), "oauth_usage_observation_enabled", False)
    assert obs.start_oauth_usage_observation(session_factory=_Sessions()) is None
    assert obs.get_oauth_usage_observer() is None
    await obs.stop_oauth_usage_observation()


async def test_start_and_stop_with_the_setting_on(monkeypatch):
    monkeypatch.setattr(get_settings(), "oauth_usage_observation_enabled", True)
    sessions = _Sessions([_facts(client_id="c-1", provider="operator_registered")])
    observer = obs.start_oauth_usage_observation(session_factory=sessions)
    try:
        assert observer is not None
        assert obs.get_oauth_usage_observer() is observer
        assert obs.start_oauth_usage_observation(session_factory=sessions) is observer
        observe_oauth_accept("mcp", "c-1", _MCP, "memory:read")
        assert observer.pending() == 1
    finally:
        with structlog.testing.capture_logs() as logs:
            await obs.stop_oauth_usage_observation(timeout=5)
    assert obs.get_oauth_usage_observer() is None
    assert [(e["client_class"], e["count"]) for e in _usage(logs)] == [("dcr_operator", 1)]
    # Off again: the hook counts nothing.
    observe_oauth_accept("mcp", "c-1", _MCP, "memory:read")
    assert observer.pending() == 0


def test_start_failure_leaves_the_observation_off(monkeypatch):
    """No running loop to hold the task: the API starts without the counters."""
    monkeypatch.setattr(get_settings(), "oauth_usage_observation_enabled", True)
    with structlog.testing.capture_logs() as logs:
        assert obs.start_oauth_usage_observation(session_factory=_Sessions()) is None
    assert obs.get_oauth_usage_observer() is None
    assert logs == [
        {
            "event": "oauth_bearer_usage_observer_failed",
            "log_level": "warning",
            "error_type": "RuntimeError",
        }
    ]
    # The hook stays a no-op.
    assert observe_oauth_accept("rest", "c-1", None, "memory:read") is None


async def test_start_failure_of_the_session_factory_leaves_the_observation_off(monkeypatch):
    """A session factory that cannot be built does not stop the API from starting."""
    import db.base

    def boom() -> Any:
        raise ValueError("postgresql://user:SENTINEL-password@db.example/app")

    monkeypatch.setattr(get_settings(), "oauth_usage_observation_enabled", True)
    monkeypatch.setattr(db.base, "_get_session_factory", boom)
    with structlog.testing.capture_logs() as logs:
        assert obs.start_oauth_usage_observation() is None
    assert obs.get_oauth_usage_observer() is None
    assert [e["event"] for e in logs] == ["oauth_bearer_usage_observer_failed"]
    assert logs[0]["error_type"] == "ValueError"
    assert "SENTINEL" not in json.dumps(logs, default=str)


def test_lifespan_starts_and_stops_the_observation():
    """The API lifespan owns the flusher (it starts only with the setting on)."""
    source = (_BACKEND_SRC / "api" / "main.py").read_text()
    assert "start_oauth_usage_observation()" in source
    assert "await stop_oauth_usage_observation(" in source


# ---------------------------------------------------------------------------
# Redaction
# ---------------------------------------------------------------------------

_SENTINELS = {
    "token": "SENTINEL-token-9f2c",
    "token_digest": "sha256$SENTINELdigest7a1b",
    "resource": "https://sentinel-resource.example/SENTINEL-aud",
    "client_id": "SENTINEL-client-id-44",
    "client_name": "SENTINEL Client Name",
    "user_id": "SENTINEL-user-81",
    "email": "sentinel-person@example.com",
    "workspace_id": "5e471e11-0000-4000-8000-5e471e115e47",
    "ip": "203.0.113.77",
    "user_agent": "SENTINEL-agent/9.9",
    "path": "/api/v1/SENTINEL-path",
    "scope": "memory:read SENTINEL-scope",
    "owner_id": "SENTINEL-owner-12",
}


async def test_no_input_value_reaches_an_event():
    """Every value the hook or the flusher sees is absent from what is emitted."""
    s = _SENTINELS
    sessions = _Sessions(
        [
            ClientFacts(
                client_id=s["client_id"],
                provider="claude",
                owner_id=s["owner_id"],
                token_endpoint_auth_method="client_secret_post",
            )
        ]
    )
    observer = _observer(sessions, max_keys=4)
    inputs = [
        # (route_family, client_id, resource, scope): each position gets every
        # sentinel in turn, whatever a caller might pass there by mistake.
        ("rest", s["client_id"], s["resource"], s["scope"]),
        ("mcp", s["client_id"], None, s["scope"]),
        ("mcp", s["client_name"], s["token"], s["token_digest"]),
        ("rest", s["user_id"], s["email"], s["workspace_id"]),
        ("rest", s["ip"], s["user_agent"], s["path"]),
        ("rest", s["token"], s["path"], s["email"]),
        ("mcp", s["email"], s["ip"], s["user_id"]),
        (s["path"], s["client_id"], s["resource"], s["scope"]),
        (s["token"], s["token"], s["token"], s["token"]),
    ]
    with structlog.testing.capture_logs() as logs:
        for args in inputs:
            observer.record(*args)
        await observer.flush()
        # A failing window is logged too.
        sessions.fail = RuntimeError(f"{s['client_id']} {s['resource']} {s['token']}")
        for args in inputs:
            observer.record(*args)
        await observer.flush()

    assert _usage(logs)
    assert any(e["event"] == "oauth_bearer_usage_flush_failed" for e in logs)
    emitted = json.dumps(logs, default=str)
    for name, value in s.items():
        assert value not in emitted, name
    assert "SENTINEL" not in emitted
    assert "sentinel" not in emitted.lower()

    allowed = {
        "route_family": set(ROUTE_FAMILIES),
        "client_class": set(CLIENT_CLASSES) | {"overflow"},
        "audience_class": set(AUDIENCE_CLASSES),
        "scope_class": set(SCOPE_CLASSES),
    }
    for event in _usage(logs):
        for field, values in allowed.items():
            assert event[field] in values
        assert isinstance(event["count"], int)
        assert isinstance(event["window_seconds"], int)
