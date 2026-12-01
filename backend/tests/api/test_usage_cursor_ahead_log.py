"""Usage page refusals a client retries log one rate-limited warning (#3060); no database.

A cursor ahead of the server is client input a client may retry: the API's
exception handler logs it at info, so the only warning is
``public_mcp_usage_cursor_ahead``, at most once per
``_AHEAD_LOG_EVERY_SECONDS``. The 503 of an unconfirmed export order is
retried after ``Retry-After``: the handler logs it at info too, and the only
warning is the check's own rate-limited ``public_mcp_usage_epoch_check_failed``.
"""

from __future__ import annotations

from types import SimpleNamespace

import structlog
from fastapi import FastAPI
from fastapi.testclient import TestClient

import services.public_mcp_usage_events as events_module
from api.main import memory_cloud_exception_handler
from utils.exceptions import (
    CursorAheadError,
    CursorExpiredError,
    MemoryCloudException,
    UsageOrderUnconfirmedError,
)


def _client(exc: Exception) -> TestClient:
    app = FastAPI()
    app.add_exception_handler(MemoryCloudException, memory_cloud_exception_handler)  # type: ignore[arg-type]

    @app.get("/probe")
    async def probe() -> dict:
        raise exc

    return TestClient(app, raise_server_exceptions=False)


def test_the_handler_logs_a_cursor_ahead_refusal_at_info():
    client = _client(CursorAheadError(oldest_cursor="x"))
    with structlog.testing.capture_logs() as logs:
        for _ in range(3):
            r = client.get("/probe")
            assert r.status_code == 410
            assert r.json()["error"] == "cursor_expired"
    handled = [e for e in logs if e["event"] == "exception_occurred"]
    assert [e["log_level"] for e in handled] == ["info"] * 3


def test_the_handler_logs_an_unconfirmed_order_refusal_at_info():
    assert UsageOrderUnconfirmedError.log_level == "info"
    client = _client(UsageOrderUnconfirmedError())
    with structlog.testing.capture_logs() as logs:
        for _ in range(3):
            r = client.get("/probe")
            assert r.status_code == 503
            assert r.headers["Retry-After"] == "5"
            assert r.json()["error"] == "temporarily_unavailable"
    handled = [e for e in logs if e["event"] == "exception_occurred"]
    assert [e["log_level"] for e in handled] == ["info"] * 3
    assert [e for e in logs if e["log_level"] in ("warning", "error", "critical")] == []


def test_an_expired_cursor_keeps_its_level():
    assert CursorAheadError.log_level == "info"
    assert CursorExpiredError.log_level == "error"
    client = _client(CursorExpiredError(oldest_cursor="x"))
    with structlog.testing.capture_logs() as logs:
        assert client.get("/probe").status_code == 410
    assert [e["log_level"] for e in logs if e["event"] == "exception_occurred"] == ["error"]


def test_the_cursor_ahead_warning_is_rate_limited(monkeypatch):
    monkeypatch.setattr(events_module, "_last_ahead_log", None)
    clock = [1000.0]
    monkeypatch.setattr(events_module, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    with structlog.testing.capture_logs() as logs:
        for _ in range(3):
            events_module._log_cursor_ahead(same_epoch=True)
        clock[0] += events_module._AHEAD_LOG_EVERY_SECONDS
        events_module._log_cursor_ahead(same_epoch=False)
    warned = [e for e in logs if e["event"] == "public_mcp_usage_cursor_ahead"]
    assert [(e["log_level"], e["same_epoch"]) for e in warned] == [
        ("warning", True),
        ("warning", False),
    ]
