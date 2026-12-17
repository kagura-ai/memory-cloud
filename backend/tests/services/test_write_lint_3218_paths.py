"""#3218 on the write paths: ``observed_at_no_offset`` on remember, update and upsert.

The rule itself is pinned in tests/services/test_write_lint.py; these drive the
real service methods (the fixtures of test_observed_at_write_response.py) to
show which value is judged: the one the caller sent in this call, top-level or
in details, never the stored one.
"""

from __future__ import annotations

from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from models.schemas import RememberResponse, UpdateMemoryRequest, WriteLintHint
from services.persistence import persistence_info
from tests.services.test_observed_at_write_response import (
    _remember,
    _stored_memory,
    _update_in_place,
    service,  # noqa: F401 — the fixture
)

CODE = "observed_at_no_offset"


def _codes(result) -> list[str]:
    return [hint.code for hint in result.lint or []]


class TestRemember:
    @pytest.mark.asyncio
    async def test_a_top_level_time_without_an_offset(self, service):  # noqa: F811
        result = await _remember(service, observed_at="2026-12-16T21:00:00")
        assert result.observed_at == "2026-12-16T21:00:00Z"
        hint = next(h for h in result.lint if h.code == CODE)
        assert hint.subject == "2026-12-16T21:00:00Z"

    @pytest.mark.asyncio
    async def test_a_details_time_without_an_offset(self, service):  # noqa: F811
        result = await _remember(service, details={"observed_at": "2026-12-16T08:00:00"})
        assert CODE in _codes(result)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "value", ["2026-12-16", "2026-12-16T21:00:00Z", "2026-12-16T21:00:00+09:00"]
    )
    async def test_silent_for_a_date_z_or_an_offset(self, service, value):  # noqa: F811
        result = await _remember(service, observed_at=value)
        assert CODE not in _codes(result)

    @pytest.mark.asyncio
    async def test_with_an_event_phrase_the_hint_advises_the_date_alone(self, service):  # noqa: F811
        result = await _remember(
            service,
            details={"observed_at": "2026-12-16T08:00:00", "event_phrase": "昨日"},
        )
        hint = next(h for h in result.lint if h.code == CODE)
        assert "observed_at: 2026-12-16" in hint.hint
        assert "+09:00" not in hint.hint

    @pytest.mark.asyncio
    async def test_silent_without_one(self, service):  # noqa: F811
        assert CODE not in _codes(await _remember(service))


class TestUpdate:
    @pytest.mark.asyncio
    async def test_a_top_level_value(self, service):  # noqa: F811
        memory = _stored_memory({"observed_at": "2026-12-01"})
        result = await _update_in_place(service, memory, observed_at="2026-12-16T21:00:00")
        assert CODE in _codes(result)

    @pytest.mark.asyncio
    async def test_a_details_value(self, service):  # noqa: F811
        memory = _stored_memory(None)
        result = await _update_in_place(
            service, memory, details={"observed_at": "2026-12-16T21:00:00"}
        )
        assert CODE in _codes(result)

    @pytest.mark.asyncio
    async def test_a_details_patch_value(self, service):  # noqa: F811
        memory = _stored_memory({"observed_at": "2026-12-01", "k": 1})
        result = await _update_in_place(
            service, memory, details_patch={"observed_at": "2026-12-16T21:00:00"}
        )
        assert CODE in _codes(result)

    @pytest.mark.asyncio
    async def test_a_stored_event_phrase_steers_the_hint_to_the_date_alone(self, service):  # noqa: F811
        # The update resolves the stored phrase again from the new observed_at.
        memory = _stored_memory({"observed_at": "2026-12-16", "event_phrase": "yesterday"})
        result = await _update_in_place(service, memory, observed_at="2026-12-16T08:00:00")
        hint = next(h for h in result.lint if h.code == CODE)
        assert "observed_at: 2026-12-16" in hint.hint
        assert "+09:00" not in hint.hint

    @pytest.mark.asyncio
    async def test_a_details_patch_event_phrase_steers_the_hint(self, service):  # noqa: F811
        memory = _stored_memory({"k": 1})
        result = await _update_in_place(
            service,
            memory,
            details_patch={"observed_at": "2026-12-16T08:00:00", "event_phrase": "昨日"},
        )
        hint = next(h for h in result.lint if h.code == CODE)
        assert "+09:00" not in hint.hint

    @pytest.mark.asyncio
    async def test_a_tag_edit_on_a_stored_time_is_silent(self, service):  # noqa: F811
        memory = _stored_memory({"observed_at": "2026-12-16T21:00:00Z"})
        result = await _update_in_place(service, memory, add_tags=["extra"])
        assert CODE not in _codes(result)

    @pytest.mark.asyncio
    async def test_a_details_write_re_sending_the_stored_value_is_silent(self, service):  # noqa: F811
        memory = _stored_memory({"observed_at": "2026-12-16T21:00:00Z"})
        result = await _update_in_place(
            service, memory, details={"observed_at": "2026-12-16T21:00:00Z", "k": 2}
        )
        assert CODE not in _codes(result)

    @pytest.mark.asyncio
    async def test_a_stored_turn_is_silent(self, service):  # noqa: F811
        from models.memory import TURN_SOURCE

        memory = _stored_memory(None)
        memory.source = TURN_SOURCE
        result = await _update_in_place(service, memory, observed_at="2026-12-16T21:00:00")
        assert CODE not in _codes(result)


class TestUpsert:
    @pytest.mark.asyncio
    async def test_the_new_rows_lint_is_carried(self, service):  # noqa: F811
        service.memory_repo.list_by_resource_id = AsyncMock(return_value=[])
        hint = WriteLintHint(code=CODE, hint="h", subject="2026-12-16T21:00:00Z")
        service.remember = AsyncMock(
            return_value=RememberResponse(
                memory_id=uuid4(),
                scope="working",
                persistence=persistence_info("working"),
                lint=[hint],
            )
        )
        result = await service._upsert_by_external_id(
            UpdateMemoryRequest(
                external_id="doc-1",
                summary="Brand new memory for the upsert path",
                content="content",
                type="note",
                observed_at="2026-12-16T21:00:00",
            ),
            user_id="test_user",
        )
        assert _codes(result) == [CODE]


class TestStoredTurnUpdate:
    """``update_memory`` on a stored turn gives no write lint (#3229, #3091).

    A turn is not written for recall, so neither ``event_unresolved`` nor the
    summary and tag hints apply, as the docs say; an ordinary memory with the
    same fields gets them.
    """

    @staticmethod
    def _unresolved(source: str | None) -> object:
        memory = _stored_memory({"event_phrase": "yesterday"})
        memory.summary = "hi"
        memory.tags = []
        if source is not None:
            memory.source = source
        return memory

    @pytest.mark.asyncio
    async def test_an_ordinary_memory_gets_the_hints(self, service):  # noqa: F811
        result = await _update_in_place(service, self._unresolved(None), importance=0.9)
        assert "event_unresolved" in _codes(result)
        assert "no_tags" in _codes(result)

    @pytest.mark.asyncio
    async def test_a_stored_turn_gets_none(self, service):  # noqa: F811
        from models.memory import TURN_SOURCE

        result = await _update_in_place(service, self._unresolved(TURN_SOURCE), importance=0.9)
        assert _codes(result) == []
        assert result.event_phrase == "yesterday" and result.event_start is None
