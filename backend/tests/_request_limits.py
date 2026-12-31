"""The request limits in a test that records statements and Redis commands."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from services import request_limits


def leave_out_request_limit_io(monkeypatch: pytest.MonkeyPatch) -> None:
    """Admit every counted request without a statement or a Redis command.

    For a recording of what a route itself runs. The limits have tests of their
    own in ``tests/integration/test_request_limits_db.py``.
    """
    allowance = AsyncMock(return_value=request_limits.RequestAllowance())
    monkeypatch.setattr(request_limits, "session_allowance", allowance)
    monkeypatch.setattr(request_limits, "workspace_allowance", allowance)
    monkeypatch.setattr(request_limits, "increment_counter", AsyncMock(return_value=1))
