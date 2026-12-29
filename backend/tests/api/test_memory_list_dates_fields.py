"""Order (#3376, #3380), date filters and added item fields of ``GET /memory/list``.

Mocked session and compiled SQL, as in ``test_memory_list.py``; the same rules
run over HTTP against PostgreSQL in
``tests/integration/test_3376_rest_memory_list_db.py``.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from api.routes.memory import MemoryListItem, _list_memory_item, list_memories
from tests.api.test_memory_list import (
    MOCK_USER,
    _db_with_rows,
    _mock_memory_row,
    _pg_where,
    _where_sql,
    _where_sql_and_params,
)
from utils.exceptions import NotFoundException, ValidationError

pytestmark = pytest.mark.usefixtures("reach_everything", "no_measurement_counts")


async def _list(db: AsyncMock, **kwargs: Any):
    """The route called directly; what is not passed keeps its ``Query`` default object."""
    values: dict[str, Any] = {
        "scope": None,
        "type": None,
        "context_id": None,
        "q": None,
        "tags": None,
        "limit": 50,
        "offset": 0,
        **kwargs,
    }
    return await list_memories(user=MOCK_USER, db=db, **values)


def _statement(db: AsyncMock, call_index: int) -> str:
    return str(db.execute.call_args_list[call_index].args[0].compile())


# ------------------------------------------------------------------- the order


@pytest.mark.asyncio
async def test_the_default_order_breaks_ties_by_id():
    db = _db_with_rows(total=0, rows=[])
    await _list(db)
    assert "ORDER BY memories.created_at DESC, memories.id DESC" in _statement(db, 1)
    assert "ORDER BY" not in _statement(db, 0)


@pytest.mark.asyncio
async def test_the_trigger_order_breaks_ties_by_id():
    db = _db_with_rows(total=0, rows=[])
    await _list(db, type="time", order_by="trigger_from")
    assert "ORDER BY memories.trigger_from ASC, memories.id ASC" in _statement(db, 1)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("direction", "order"),
    [
        (None, "memories.event_start DESC NULLS LAST, memories.id DESC"),
        ("desc", "memories.event_start DESC NULLS LAST, memories.id DESC"),
        ("asc", "memories.event_start ASC NULLS LAST, memories.id ASC"),
    ],
)
async def test_the_event_order_puts_missing_dates_last(direction: str | None, order: str):
    db = _db_with_rows(total=0, rows=[])
    await _list(db, order_by="event_start", direction=direction)
    assert f"ORDER BY {order}" in _statement(db, 1)
    assert "ORDER BY" not in _statement(db, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("params", "order"),
    [
        ({"direction": "asc"}, "memories.created_at ASC, memories.id ASC"),
        ({"direction": "desc"}, "memories.created_at DESC, memories.id DESC"),
        (
            {"order_by": "trigger_from", "direction": "desc"},
            "memories.trigger_from DESC NULLS LAST, memories.id DESC",
        ),
        (
            {"order_by": "trigger_from", "direction": "asc"},
            "memories.trigger_from ASC, memories.id ASC",
        ),
    ],
)
async def test_direction_reverses_the_other_keys(params: dict[str, str], order: str):
    db = _db_with_rows(total=0, rows=[])
    await _list(db, **params)
    assert f"ORDER BY {order}" in _statement(db, 1)


# ------------------------------------------------------------------- the dates


@pytest.mark.asyncio
async def test_date_bounds_reach_the_count_and_the_page():
    db = _db_with_rows(total=0, rows=[])
    await _list(
        db,
        created_after="2026-03-10T17:00:00+09:00",
        created_before="2026-03-11",
        observed_after="2024-03-07",
        observed_before="2024-03-08",
    )
    assert _where_sql_and_params(db, 0) == _where_sql_and_params(db, 1)
    where = _pg_where(db, 1)
    for fragment in (
        "memories.created_at >= '2026-03-10 08:00:00'",
        "memories.created_at < '2026-03-11 00:00:00'",
        "memories.observed_at >= '2024-03-07T00:00:00Z'",
        "memories.observed_at < '2024-03-08T00:00:00Z'",
    ):
        assert fragment in where, fragment


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("after", "before", "first_day", "end_day"),
    [
        ("2024-03-07", "2024-03-09", "2024-03-07", "2024-03-09"),
        # A datetime is its UTC day; past midnight, the upper bound keeps that day.
        ("2024-03-07T10:00:00", "2024-03-09T00:00:00Z", "2024-03-07", "2024-03-09"),
        ("2024-03-07T08:00:00+09:00", "2024-03-09T10:00:00Z", "2024-03-06", "2024-03-10"),
    ],
)
async def test_event_bounds_reach_the_count_and_the_page(
    after: str, before: str, first_day: str, end_day: str
):
    db = _db_with_rows(total=0, rows=[])
    await _list(db, event_after=after, event_before=before)
    assert _where_sql_and_params(db, 0) == _where_sql_and_params(db, 1)
    where = _pg_where(db, 1)
    for fragment in (
        f"coalesce(memories.event_end, memories.event_start) >= '{first_day}'",
        f"memories.event_start < '{end_day}'",
    ):
        assert fragment in where, fragment


@pytest.mark.asyncio
async def test_every_bound_given_reaches_the_filter_compiler():
    bounds = {
        f"{axis}_{side}": f"2024-03-0{day}"
        for day, (axis, side) in enumerate(
            [(a, s) for a in ("created", "observed", "event") for s in ("after", "before")], 1
        )
    }
    db = _db_with_rows(total=0, rows=[])
    with patch("api.routes.memory.compile_memory_filters", return_value=[]) as compiler:
        await _list(db, **bounds)
    compiler.assert_called_once_with(bounds)


@pytest.mark.asyncio
async def test_omitted_bounds_add_nothing():
    db = _db_with_rows(total=0, rows=[])
    await _list(db)
    for call_index in (0, 1):
        where = _where_sql(db, call_index)
        assert "created_at" not in where
        assert "observed_at" not in where
        assert "event_" not in where


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("created_after", "garbage"),
        ("created_before", ""),
        ("observed_after", "March 7"),
        ("observed_before", "2024-13-40"),
        ("event_after", "last weekend"),
        ("event_after", ""),
        ("event_before", "2024-13-40"),
    ],
)
async def test_a_bad_bound_is_a_422_naming_the_parameter(name: str, value: str):
    db = AsyncMock()
    with pytest.raises(ValidationError) as refused:
        await _list(db, **{name: value})
    assert refused.value.status_code == 422
    assert refused.value.error_code == "VAL-001"
    assert refused.value.details["field"] == name
    db.execute.assert_not_called()


@pytest.mark.asyncio
async def test_an_unreadable_context_is_404_before_a_bad_bound():
    db = AsyncMock()
    context_id = uuid4()
    permissions = MagicMock()
    permissions.resolve_context_for_workspace_read = AsyncMock(
        side_effect=NotFoundException("Context", str(context_id))
    )
    with (
        patch("api.routes.memory.PermissionService", return_value=permissions),
        pytest.raises(NotFoundException),
    ):
        await _list(db, context_id=context_id, created_after="garbage", event_after="garbage")
    db.execute.assert_not_called()


# ------------------------------------------------------------------ the fields


def test_the_item_carries_tags_context_and_delivery_mode():
    row = _mock_memory_row()
    row.tags, row.context_id, row.delivery_mode = ["a", "b"], uuid4(), "always"
    item = _list_memory_item(row)
    assert item.tags == ["a", "b"]
    assert item.context_id == str(row.context_id)
    assert item.delivery_mode == "always"

    row.tags, row.context_id = None, None
    item = _list_memory_item(row)
    assert item.tags == []
    assert item.context_id is None


@pytest.mark.parametrize(
    ("details", "expected"),
    [
        (
            {"event_start": "2024-03-07", "event_end": "2024-03-09"},
            ("2024-03-07", "2024-03-09"),
        ),
        ({"event_start": "2024-03-07"}, ("2024-03-07", "2024-03-07")),
        ({"event_end": "2024-03-09"}, (None, None)),
        ({"event_start": "March 7"}, (None, None)),
        ({"observed_at": "2024-03-07"}, (None, None)),
        (None, (None, None)),
    ],
)
def test_the_item_carries_the_event_days(details: Any, expected: tuple[str | None, str | None]):
    row = _mock_memory_row()
    row.details = details
    item = _list_memory_item(row).model_dump(mode="json")
    assert (item["event_start"], item["event_end"]) == expected


@pytest.mark.parametrize("mode", ["python", "json"])
def test_measurement_count_is_absent_unless_positive(mode: str):
    row = _mock_memory_row()
    omitted = _list_memory_item(row).model_dump(mode=mode)
    zero = _list_memory_item(row, 0).model_dump(mode=mode)
    two = _list_memory_item(row, 2).model_dump(mode=mode)
    assert "measurement_count" not in omitted
    assert "measurement_count" not in zero
    assert two["measurement_count"] == 2
    for item in (omitted, zero, two):
        assert item["location"] is None
        assert item["observed_at"] is None


def test_the_schema_lists_the_fields_without_requiring_them():
    schema = MemoryListItem.model_json_schema(mode="serialization")
    assert {
        "event_start",
        "event_end",
        "tags",
        "context_id",
        "delivery_mode",
        "measurement_count",
    } <= set(schema["properties"])
    assert set(schema["required"]) == {
        "id",
        "summary",
        "type",
        "scope",
        "importance",
        "created_at",
        "updated_at",
    }


@pytest.mark.asyncio
async def test_the_page_is_counted_once_and_the_counts_land_on_their_rows():
    rows = [_mock_memory_row(), _mock_memory_row()]
    db = _db_with_rows(total=2, rows=rows)
    count = AsyncMock(return_value={rows[0].id: 3})
    with patch("api.routes.memory.count_measurements_by_memory", count):
        response = await _list(db)
    count.assert_awaited_once_with(db, [rows[0].id, rows[1].id])
    assert response.memories[0].measurement_count == 3
    assert response.memories[1].measurement_count is None
    assert db.execute.await_count == 2
