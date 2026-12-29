"""Shared fixtures for the REST route unit tests."""

from collections.abc import Iterator
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import true


@pytest.fixture
def reach_everything() -> Iterator[AsyncMock]:
    """Stub the #2325 reach read of the context-less memory views.

    Without ``context_id``, ``GET /memory/list`` also keeps to the contexts
    the caller reaches (one membership read). Mocked-DB tests of the other
    filters stub that read to reach everything; the real rule runs against
    PostgreSQL in ``tests/integration/test_2325_context_less_views_reach_db.py``.
    """
    stub = AsyncMock(return_value=true())
    with patch("api.routes.memory.reachable_memory_filter", stub):
        yield stub


@pytest.fixture
def no_measurement_counts() -> Iterator[AsyncMock]:
    """Stub the measurement count of ``GET /memory/list`` (#3376).

    The count is one statement on the request session, which the mocked
    sessions of these tests script for exactly two (count, page). The real
    lookup runs against PostgreSQL in
    ``tests/integration/test_3376_rest_memory_list_db.py``.
    """
    stub = AsyncMock(return_value={})
    with patch("api.routes.memory.count_measurements_by_memory", stub):
        yield stub
