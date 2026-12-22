"""Shared stubs for the MCP handler unit tests."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest


@pytest.fixture(autouse=True)
def _no_origins():
    """#3288: ``origin`` is read from the revision log, which these tests' mocked
    sessions do not have (a failed lookup marks the rows ``unknown``). The real
    lookup is tested in ``tests/integration/test_3288_memory_origin_db.py``."""
    origins = AsyncMock(return_value={})
    with (
        patch("services.memory_origin.load_origins", new=origins),
        patch("mcp_server.tools.memory.load_origins", new=origins),
    ):
        yield
