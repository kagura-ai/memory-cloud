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


@pytest.fixture(autouse=True)
def _no_measurement_counts():
    """#3372: the count is one statement on the request session, which these
    tests' mocked sessions do not answer. The real lookup is tested in
    ``tests/integration/test_3372_measurement_count_db.py``."""
    counts = AsyncMock(return_value={})
    with (
        patch("services.measurement_service.count_measurements_by_memory", new=counts),
        patch("mcp_server.tools.memory.count_measurements_by_memory", new=counts),
        patch("mcp_server.tools.listing.count_measurements_by_memory", new=counts),
    ):
        yield
