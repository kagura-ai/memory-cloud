"""The request limits in a test that records statements and Redis commands."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any
from unittest.mock import AsyncMock

import pytest

from services import request_limits

#: What ``leave_out_request_limit_io`` replaces on the MCP endpoint of a profile.
_REAL = {
    name: getattr(request_limits, name)
    for name in ("workspace_allowance", "increment_counter", "incrby_counter", "read_counter")
}


def leave_out_request_limit_io(monkeypatch: pytest.MonkeyPatch) -> None:
    """Admit every counted request without a statement or a Redis command.

    For a recording of what a route itself runs. The limits have tests of their
    own in ``tests/integration/test_request_limits_db.py``.
    """
    allowance = AsyncMock(return_value=request_limits.RequestAllowance())
    monkeypatch.setattr(request_limits, "session_allowance", allowance)
    monkeypatch.setattr(request_limits, "workspace_allowance", allowance)
    monkeypatch.setattr(request_limits, "increment_counter", AsyncMock(return_value=1))
    monkeypatch.setattr(request_limits, "incrby_counter", AsyncMock(return_value=1))
    monkeypatch.setattr(request_limits, "read_counter", AsyncMock(return_value=0))


def keep_request_limit_io(monkeypatch: pytest.MonkeyPatch) -> None:
    """Put the plan read and the counters back, for a test of the limits themselves."""
    for name, real in _REAL.items():
        monkeypatch.setattr(request_limits, name, real)


def limit_commands(recorded: Iterable[tuple[str, Any]]) -> list[tuple[str, str]]:
    """Recorded Redis commands with each key of the MCP limits as its kind (#3428)."""

    def kind(key: str) -> str:
        return key.split(":")[3] if key.startswith("rate_limit:mcp:") else key

    return [(name, kind(str(key))) for name, key in recorded]
