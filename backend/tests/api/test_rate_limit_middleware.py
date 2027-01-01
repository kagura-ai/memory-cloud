"""The middleware of the REST request limits (#251).

The limits themselves run through the whole application, on PostgreSQL and
Redis, in ``tests/integration/test_request_limits_db.py``. Here: where the
middleware sits, that a route runs once, the tables of ``config.rate_limits``
and the setting.
"""

from __future__ import annotations

import inspect
from unittest.mock import AsyncMock, patch

import pytest
import structlog
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from pydantic import ValidationError

import auth.dependencies as dependencies
from api.main import SessionMiddlewareWrapper, app
from api.middleware.profile_cors import ProfileCORSMiddleware
from api.middleware.rate_limit import RateLimitMiddleware
from config.plan_tiers import PLAN_TIERS, PlanName
from config.rate_limits import get_endpoint_limit, should_rate_limit_path
from config.settings import Settings
from services import request_limits


def test_the_limits_run_inside_the_session_and_the_cors_middleware() -> None:
    # ``user_middleware`` is outermost first.
    order = [middleware.cls for middleware in app.user_middleware]
    assert order[-3:] == [SessionMiddlewareWrapper, ProfileCORSMiddleware, RateLimitMiddleware]


@pytest.mark.parametrize("name", ["verify_api_key_user", "get_user_from_api_key_or_session"])
def test_every_dependency_that_accepts_a_bearer_account_counts_it(name: str) -> None:
    """One count behind each principal built from a key or an access token."""
    source = inspect.getsource(getattr(dependencies, name))
    built = source.count("_build_api_key_user_dict(") + source.count("_build_oauth_user_dict(")
    assert built >= 1
    assert source.count("await limit_bearer_request(") == built


def _app(user_id: str | None = "u") -> tuple[FastAPI, list[str]]:
    """The middleware around one failing and one plain route, with a session user."""
    calls: list[str] = []
    small = FastAPI()

    @small.get("/api/v1/fails")
    async def fails() -> None:
        calls.append("fails")
        raise RuntimeError("route failed")

    @small.get("/api/v1/works")
    async def works() -> dict:
        calls.append("works")
        return {}

    small.add_middleware(RateLimitMiddleware)

    @small.middleware("http")
    async def session(request: Request, call_next):
        request.state.user_id = user_id
        return await call_next(request)

    return small, calls


@pytest.fixture
def counter():
    """No plan read and a counter that answers 1."""
    with (
        patch.object(
            request_limits,
            "session_allowance",
            AsyncMock(return_value=request_limits.RequestAllowance()),
        ),
        patch.object(request_limits, "increment_counter", AsyncMock(return_value=1)) as increment,
    ):
        yield increment


def test_a_route_that_fails_runs_once(counter) -> None:
    small, calls = _app()
    with TestClient(small, raise_server_exceptions=False) as client:
        assert client.get("/api/v1/fails").status_code == 500
    assert calls == ["fails"]
    assert counter.await_count == 1


def test_an_unreadable_plan_refuses_nothing(counter) -> None:
    small, calls = _app()
    with (
        patch.object(request_limits, "session_allowance", AsyncMock(side_effect=OSError("down"))),
        structlog.testing.capture_logs() as logs,
        TestClient(small) as client,
    ):
        answer = client.get("/api/v1/works")
    assert answer.status_code == 200
    assert "x-ratelimit-limit" not in answer.headers
    assert calls == ["works"]
    counter.assert_not_awaited()
    assert [line["error"] for line in logs if line["log_level"] == "error"] == ["OSError"]


@pytest.mark.parametrize(
    ("method", "path", "group", "limit"),
    [
        ("POST", "/api/v1/memory/remember", None, 100),
        ("GET", "/api/v1/auth/me", None, 100),
        ("POST", "/api/v1/auth/logout", "auth", 10),
        ("GET", "/api/v1/contexts/c1/analyses/r1", None, 100),
        ("PUT", "/api/v1/contexts/c1", "contexts", 50),
        ("GET", "/api/v1/config/api-keys", "config-api-keys", 10),
        ("GET", "/api/v1/oauth/authorize", "oauth-authorize", 10),
    ],
)
def test_the_limit_and_counter_of_a_request(method, path, group, limit) -> None:
    assert get_endpoint_limit(path, PlanName.FREE, method) == (group, limit)


def test_the_per_minute_limit_of_each_plan() -> None:
    limits = {p.value: get_endpoint_limit("/api/v1/users/me", p, "GET")[1] for p in PlanName}
    assert limits == {"free": 100, "basic": 300, "pro": 1000, "promax": 5000}


def test_the_daily_quotas_of_each_plan() -> None:
    quotas = {
        plan: (tier.mcp_calls_per_day, tier.rest_calls_per_day) for plan, tier in PLAN_TIERS.items()
    }
    assert {
        plan.value: (
            request_limits.RequestAllowance(plan=plan).per_day("mcp"),
            request_limits.RequestAllowance(plan=plan).per_day("rest"),
        )
        for plan in PlanName
    } == quotas
    assert {plan.value: rest for plan, (_mcp, rest) in quotas.items()} == {
        "free": 100,
        "basic": 1000,
        "pro": 5000,
        "promax": 25000,
    }


@pytest.mark.parametrize(
    ("path", "counted"),
    [
        ("/", False),
        ("/health", False),
        ("/docs", False),
        ("/static/api/openapi.json", False),
        ("/mcp", False),
        ("/mcp/w/w1", False),
        ("/api/v1/public/c1/search", False),
        ("/api/v1/mcp/tools", True),
        ("/api/v1/resources/r1", True),
    ],
)
def test_the_paths_that_are_counted(path: str, counted: bool) -> None:
    assert should_rate_limit_path(path) is counted


def test_the_mode_setting(monkeypatch) -> None:
    monkeypatch.delenv("REQUEST_LIMITS_MODE", raising=False)
    assert Settings().request_limits_mode == "enforce"
    monkeypatch.setenv("REQUEST_LIMITS_MODE", "report")
    assert Settings().request_limits_mode == "report"
    monkeypatch.setenv("REQUEST_LIMITS_MODE", "off")
    with pytest.raises(ValidationError):
        Settings()
