"""``MemoryService.append_memory`` (#3416): what is decided before the database.

The rules of the caller scope, the key and the request fields, and the digest that
tells a retry from another request. The write itself is in
tests/integration/test_append_memory_db.py.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID

import pytest

from config.constants import MAX_OBSERVATIONS_PER_MEMORY
from models.schemas import ObservationItem, RememberRequest
from services.memory_service import (
    _APPEND_FIELDS,
    MemoryService,
    _append_hash,
    _validate_append,
)

CTX = UUID("00000000-0000-4000-8000-000000000001")
OTHER = "00000000-0000-4000-8000-000000000002"
SCOPE = "oc:" + "a" * 32
OBS: list[dict[str, Any]] = [
    {"metric": "weight", "value": 70.5, "unit": "kg", "measured_at": "2026-03-10T08:00:00Z"}
]


def _request(**over: Any) -> RememberRequest:
    values: dict[str, Any] = {
        "summary": "Morning weigh-in after the long run.",
        "content": "c",
        "type": "note",
        "idempotency_key": "k-1",
    }
    values.update(over)
    return RememberRequest(**values)


def _hash(request: RememberRequest) -> str:
    return _append_hash(request, _validate_append(request)[1])


async def _refused(request: RememberRequest, message: str, *, scope: str = SCOPE) -> str:
    """The text of the ValueError, raised before any query."""
    db = MagicMock(execute=AsyncMock(), scalar=AsyncMock(), commit=AsyncMock())
    with pytest.raises(ValueError, match=message) as exc:
        await MemoryService(db).append_memory(
            request, "u", caller_scope=scope, current_context_id=CTX
        )
    assert type(exc.value) is ValueError
    db.execute.assert_not_called()
    db.scalar.assert_not_called()
    return str(exc.value)


# ---------------------------------------------------------------- validation


@pytest.mark.parametrize("scope", ["", "x" * 97])
async def test_a_caller_scope_of_the_wrong_length_is_refused(scope: str) -> None:
    text = await _refused(_request(), "^caller_scope must be 1-96 characters$", scope=scope)
    assert "xx" not in text


@pytest.mark.parametrize(
    ("over", "message"),
    [
        ({"idempotency_key": None}, "^idempotency_key is required$"),
        (
            {"idempotency_key": None, "observations": OBS, "type": "conversation"},
            "^idempotency_key is required$",
        ),
        (
            {"importance": 0.8, "details": {"a": 1}, "type": "conversation"},
            "^not accepted when a memory is appended: details, importance$",
        ),
        (
            {"type": "conversation"},
            "^type 'conversation' is not accepted when a memory is appended$",
        ),
        ({"observations": [*OBS, {"metric": "", "value": 1}]}, r"^observations\[1\]: 'metric'"),
        ({"observations": [{"metric": "m", "value": "nan"}]}, r"\[0\]: 'value' must be finite"),
    ],
)
async def test_an_invalid_append_is_refused_before_any_query(
    over: dict[str, Any], message: str
) -> None:
    await _refused(_request(**over), message)


@pytest.mark.parametrize("key", ["", "k" * 129, "a b", "a/b", "a\n"])
async def test_a_malformed_key_is_refused_by_the_service_too(key: str) -> None:
    request = _request()
    request.idempotency_key = key
    await _refused(request, "^idempotency_key must be 1-128 characters: ")


async def test_the_number_of_observations_is_bounded() -> None:
    request = _request()
    request.observations = [ObservationItem(**OBS[0])] * (MAX_OBSERVATIONS_PER_MEMORY + 1)
    await _refused(request, "^observations must hold at most 50 items$")
    assert len(_validate_append(_request(observations=OBS * 50))[1]) == 50


def test_no_observations_is_none_or_an_empty_list() -> None:
    empty = _request()
    empty.observations = []
    for request in (_request(), empty):
        assert _validate_append(request) == ("k-1", [])
    assert _hash(empty) == _hash(_request())


#: One value that is not the default for every field an append does not take.
NOT_TAKEN: dict[str, Any] = {
    "context_summary": "After the run.",
    "details": {"device": "scale"},
    "importance": 0.8,
    "context": {"context_id": str(CTX)},
    "private_workspace_id": OTHER,
    "delivery_mode": "always",
    "source_uri": "https://example.org/a",
    "source_type": "url",
    "linked_memory_ids": [OTHER],
    "linked_source_uris": ["https://example.org/b"],
    "supersedes": OTHER,
}


def test_every_request_field_is_decided() -> None:
    """A field added to the request goes into the append and its digest, or in here."""
    assert set(NOT_TAKEN) == set(RememberRequest.model_fields) - _APPEND_FIELDS
    assert set(RememberRequest.model_fields) >= _APPEND_FIELDS


@pytest.mark.parametrize("field", sorted(NOT_TAKEN))
async def test_a_field_outside_the_list_is_refused(field: str) -> None:
    await _refused(
        _request(**{field: NOT_TAKEN[field]}),
        f"^not accepted when a memory is appended: {field}$",
    )


def test_a_default_spelled_out_is_the_same_request() -> None:
    spelled = _request(importance=0.5, details=None, delivery_mode="on_recall", tags=[])
    assert _hash(spelled) == _hash(_request())


@pytest.mark.parametrize(
    "over",
    [{"idempotency_key": None}, {"observations": None}],
    ids=["observations without a key", "a key without observations"],
)
async def test_remember_still_needs_both_fields(over: dict[str, Any]) -> None:
    db = MagicMock(execute=AsyncMock(), scalar=AsyncMock())
    message = (
        "^idempotency_key is required with observations$"
        if "idempotency_key" in over
        else "^idempotency_key is only accepted together with observations$"
    )
    with pytest.raises(ValueError, match=message):
        await MemoryService(db).remember(
            _request(**{"observations": OBS, **over}), "u", current_context_id=CTX
        )
    db.scalar.assert_not_called()


# -------------------------------------------------------------- the digest

CHANGED: dict[str, Any] = {
    "summary": "Evening weigh-in after the long run.",
    "content": "d",
    "type": "event",
    "tags": ["a"],
    "observed_at": "2026-03-10",
    "observations": OBS,
}


def test_every_field_but_the_key_is_in_the_digest() -> None:
    assert set(CHANGED) == _APPEND_FIELDS - {"idempotency_key"}
    digests = {_hash(_request(**{field: value})) for field, value in CHANGED.items()}
    assert len(digests | {_hash(_request())}) == len(CHANGED) + 1
    # The key is a column of the receipt.
    assert _hash(_request(idempotency_key="another")) == _hash(_request())


@pytest.mark.parametrize(
    ("over", "pinned"),
    [
        ({}, "7b9066bb129964fd5756a451dc389e8e641776ce3c7f8b8b7f21a41836f04d73"),
        (
            {"tags": ["b", "a"], "observed_at": "2026-03-10", "observations": OBS},
            "e0f280650efac854a0426da15a08814650bc999bbba14f16084f3966be70035c",
        ),
    ],
)
def test_the_digest_is_pinned(over: dict[str, Any], pinned: str) -> None:
    """A receipt lives as long as its memory, so a changed digest would turn every
    later retry into ``idempotency_key_reused``."""
    assert _hash(_request(**over)) == pinned
