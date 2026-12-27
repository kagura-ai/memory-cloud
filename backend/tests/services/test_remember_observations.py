"""``remember`` with observations (#3345): what is decided before the database.

The rules of the two fields, the request digest that tells a retry from another
request, and the shape rules of one observation. The write itself is in
tests/integration/test_remember_observations_db.py.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from pydantic import ValidationError

from config.constants import MAX_OBSERVATIONS_PER_MEMORY
from models.schemas import ObservationItem, RememberRequest
from services.memory_service import (
    MemoryService,
    _combined_write_hash,
    _validate_combined_write,
)

CTX = uuid4()
OBS = [{"metric": "weight", "value": 70.5, "unit": "kg", "measured_at": "2026-03-10T08:00:00Z"}]


def _request(**over: Any) -> RememberRequest:
    values: dict[str, Any] = {
        "summary": "Morning weigh-in after the long run.",
        "content": "c",
        "type": "note",
        "observations": OBS,
        "idempotency_key": "k-1",
    }
    values.update(over)
    return RememberRequest(**values)


def _hash(request: RememberRequest, **over: Any) -> str:
    _key, observations = _validate_combined_write(request)
    options: dict[str, Any] = {"context_id": CTX, "tags_normalize": False, "dedupe": "suggest"}
    return _combined_write_hash(request, observations, **{**options, **over})


# ---------------------------------------------------------------- validation


@pytest.mark.parametrize(
    ("over", "message"),
    [
        ({"observations": None}, "only accepted together with observations"),
        ({"idempotency_key": None}, "idempotency_key is required with observations"),
        ({"type": "conversation"}, "not accepted with type 'conversation'"),
        ({"observations": [{**OBS[0]}, {**OBS[0], "metric": ""}]}, r"^observations\[1\]: 'metric'"),
        ({"observations": [{**OBS[0], "metric": "m" * 65}]}, r"\[0\]: 'metric' must be at most 64"),
        ({"observations": [{**OBS[0], "metric": "a\x00"}]}, r"\[0\]: 'metric' contains"),
        ({"observations": [{**OBS[0], "unit": ""}]}, r"\[0\]: 'unit' must be a non-empty"),
        ({"observations": [{**OBS[0], "unit": "u" * 33}]}, r"\[0\]: 'unit' must be at most 32"),
        ({"observations": [{**OBS[0], "value": "nan"}]}, r"\[0\]: 'value' must be finite"),
        ({"observations": [{**OBS[0], "value": float("inf")}]}, r"\[0\]: 'value' must be finite"),
        (
            {"observations": [{**OBS[0], "measured_at": "0001-01-01T00:00:00+09:00"}]},
            r"\[0\]: 'measured_at' is out of range",
        ),
    ],
)
async def test_the_service_refuses_before_any_query(over: dict[str, Any], message: str) -> None:
    db = MagicMock(execute=AsyncMock(), scalar=AsyncMock(), commit=AsyncMock())
    with pytest.raises(ValueError, match=message) as exc:
        await MemoryService(db).remember(_request(**over), "u", current_context_id=CTX)
    assert type(exc.value) is ValueError  # the surfaces answer 422 / validation_error
    db.execute.assert_not_called()
    db.scalar.assert_not_called()


@pytest.mark.parametrize("key", ["", "k" * 129, "a b", "ключ", "a/b", "a\n"])
def test_a_bad_key_is_refused_by_the_schema_and_the_service(key: str) -> None:
    with pytest.raises(ValidationError, match="idempotency_key"):
        _request(idempotency_key=key)
    request = _request()
    request.idempotency_key = key
    with pytest.raises(ValueError, match="idempotency_key must be 1-128"):
        _validate_combined_write(request)


@pytest.mark.parametrize("count", [0, MAX_OBSERVATIONS_PER_MEMORY + 1])
def test_the_number_of_observations_is_bounded_by_both(count: int) -> None:
    with pytest.raises(ValidationError, match="observations"):
        _request(observations=OBS * count)
    request = _request()
    request.observations = [ObservationItem(**OBS[0])] * count  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="must hold 1 to 50"):
        _validate_combined_write(request)
    assert len(_validate_combined_write(_request(observations=OBS * 50))[1]) == 50


@pytest.mark.parametrize(
    "item",
    [
        {"value": 1},
        {"metric": "m"},
        {"metric": 5, "value": 1},
        {"metric": "m", "value": True},
        {"metric": "m", "value": "heavy"},
        {"metric": "m", "value": 1, "details": {"device": "scale"}},
        {"metric": "m", "value": 1, "memory_id": str(uuid4())},
        {"metric": "m", "value": 1, "measured_at": 1_700_000_000},
        {"metric": "m", "value": 1, "measured_at": "1700000000"},
        {"metric": "m", "value": 1, "measured_at": "yesterday"},
        "weight 70",
    ],
)
def test_an_item_of_the_wrong_shape_is_refused(item: Any) -> None:
    """An unknown field too: a dropped ``details`` or a caller's own parent id
    would look accepted."""
    with pytest.raises(ValidationError, match="observations.0"):
        _request(observations=[item])


def test_values_are_normalized() -> None:
    request = _request(
        observations=[
            {"metric": "m", "value": "72"},
            {"metric": "m", "value": 72, "measured_at": "2026-03-10T17:00:00+09:00"},
        ]
    )
    first, second = _validate_combined_write(request)[1]
    assert (first.value, first.unit, first.measured_at) == (72.0, None, None)
    assert (second.value, second.measured_at) == (72.0, datetime(2026, 3, 10, 8))


async def test_a_batch_takes_neither_field() -> None:
    db = MagicMock(execute=AsyncMock(), scalar=AsyncMock())
    with pytest.raises(ValueError, match="not accepted in a batch"):
        await MemoryService(db).remember_many([_request()], user_id="u", current_context_id=CTX)
    db.scalar.assert_not_called()


# -------------------------------------------------------------- the digest


def test_equivalent_spellings_are_the_same_request() -> None:
    base = _hash(_request())
    assert base == _hash(
        _request(idempotency_key="another")
    )  # the key is the row's, not the hash's
    assert base == _hash(_request(importance=0.5, tags=[], details=None))  # defaults spelled out
    assert base == _hash(_request(observations=[{**OBS[0], "value": "70.5"}]))
    assert base == _hash(
        _request(observations=[{**OBS[0], "measured_at": "2026-03-10T17:00:00+09:00"}])
    )
    # REST names the context inside ``context``, MCP in an argument of its own.
    assert base == _hash(_request(context={"context_id": str(CTX).upper()}))


@pytest.mark.parametrize(
    "over",
    [
        {"summary": "Evening weigh-in after the long run."},
        {"content": "d"},
        {"tags": ["a"]},
        {"importance": 0.6},
        {"details": {"a": 1}},
        {"context": {"note": "x"}},
        {"context": {"context_id": "another"}},
        {"supersedes": str(uuid4())},
        {"observations": [{**OBS[0], "value": 70.6}]},
        {"observations": [{**OBS[0], "unit": "lb"}]},
        {"observations": [{**OBS[0], "measured_at": None}]},
        {"observations": OBS * 2},
    ],
)
def test_any_other_payload_is_another_request(over: dict[str, Any]) -> None:
    assert _hash(_request()) != _hash(_request(**over))


def test_the_order_of_observations_and_the_write_options_count() -> None:
    a, b = OBS[0], {"metric": "pulse", "value": 55}
    assert _hash(_request(observations=[a, b])) != _hash(_request(observations=[b, a]))
    assert _hash(_request()) != _hash(_request(), tags_normalize=True)
    assert _hash(_request()) != _hash(_request(), dedupe="off")


def test_the_digest_is_pinned() -> None:
    """A receipt lives as long as its memory, so a release that changes the
    digest turns every later retry into ``idempotency_key_reused``."""
    assert _hash(_request(tags=["b", "a"])) == (
        "2685153df3a95acd382bb6e65526afe9cf527b33498e97c97882a8dcc9462edd"
    )


def test_the_tool_schema_mirrors_the_item() -> None:
    from mcp_server.tools._definitions import get_tool_definitions

    props = next(t for t in get_tool_definitions() if t["name"] == "remember")["inputSchema"][
        "properties"
    ]
    schema = props["observations"]
    assert schema["maxItems"] == MAX_OBSERVATIONS_PER_MEMORY
    assert set(schema["items"]["properties"]) == set(ObservationItem.model_fields)
