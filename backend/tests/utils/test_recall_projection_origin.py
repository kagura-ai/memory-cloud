"""``origin`` in the recall projection and out of REST (#3288)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest

from models.schemas import MemoryResponse
from utils.recall_projection import RECALL_VERBOSITIES, recall_result_item


def _row(**overrides) -> MemoryResponse:
    return MemoryResponse(
        memory_id=uuid.uuid4(),
        summary="A stored line",
        context_summary=None,
        type="note",
        importance=0.5,
        scope="working",
        created_at=datetime(2026, 12, 1, tzinfo=UTC),
        client="pytest",
        tags=[],
        context=None,
        **overrides,
    )


@pytest.mark.parametrize("verbosity", RECALL_VERBOSITIES)
def test_the_field_is_added_and_nothing_else_changes(verbosity):
    own = _row()
    marked = own.model_copy(update={"origin": "connector"})

    before, after = recall_result_item(own, verbosity), recall_result_item(marked, verbosity)

    assert "origin" not in before
    assert after.pop("origin") == "connector"
    assert after == before


def test_rest_rows_never_carry_it():
    assert "origin" not in _row(origin="member").model_dump()
    assert "origin" not in MemoryResponse.model_json_schema(mode="serialization")["properties"]
