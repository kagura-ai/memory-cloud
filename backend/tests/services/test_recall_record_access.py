"""``MemoryService.recall(record_access=...)`` (#3417).

False writes no access statistics, delivery stamp or promotion. The default and
``learning=False`` record the access with the arguments they always had.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from models.schemas import RecallRequest
from services.memory_service import MemoryService


async def _recorded(**options: Any) -> list[dict[str, Any]]:
    """The keyword arguments of each access record one recall made."""
    # A bare MagicMock session skips the capacity reads (tests/conftest.py).
    service = MemoryService(MagicMock())
    memory_id = str(uuid4())
    service.search_service.hybrid_search = AsyncMock(
        return_value=[{"id": memory_id, "score": 0.9, "hybrid_score": 0.9}]
    )
    row = MagicMock(
        id=memory_id,
        summary="s",
        content="c",
        context_summary=None,
        type="note",
        importance=0.5,
        scope="working",
        created_at=datetime(2026, 1, 1),
        client="test",
        tags=[],
        context=None,
        details=None,
        source_uri=None,
        source_type=None,
    )
    result = MagicMock()
    result.scalars.return_value.all.return_value = [row]
    service.db.execute = AsyncMock(return_value=result)
    service.db.commit = AsyncMock()
    record = AsyncMock()
    with (
        patch.object(MemoryService, "_recall_record_access", record),
        patch.object(MemoryService, "_recall_ensure_graph_row", AsyncMock()),
    ):
        response = await service.recall(
            request=RecallRequest(query="q", k=5),
            user_id="u",
            current_context_id=uuid4(),
            current_workspace_id=uuid4(),
            **options,
        )
    assert len(response.results) == 1
    service.db.commit.assert_awaited()
    return [call.kwargs for call in record.await_args_list]


@pytest.mark.asyncio
async def test_the_default_records_the_access() -> None:
    expected = [{"client": "api", "stamp_delivery": True}]
    assert await _recorded() == expected
    assert await _recorded(record_access=True) == expected


@pytest.mark.asyncio
async def test_without_learning_the_access_is_still_recorded() -> None:
    assert await _recorded(learning=False, stamp_delivery=False) == [
        {"client": "api", "promote": False, "stamp_delivery": False}
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("learning", [True, False])
async def test_false_records_nothing(learning: bool) -> None:
    assert await _recorded(record_access=False, learning=learning) == []
