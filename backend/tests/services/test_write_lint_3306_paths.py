"""#3306 on the write paths: ``content_long`` on remember, a batch and update_memory.

The rule itself is pinned in tests/services/test_write_lint.py; these drive the
real service methods (the fixtures of test_observed_at_write_response.py).
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from config.constants import CONTENT_KEYWORD_INDEX_CHARS
from models.memory import TURN_SOURCE
from models.schemas import RememberRequest
from services.memory_service import MemoryService
from services.resource_indexer import resource_point_id
from tests.services.test_observed_at_write_response import (
    _stored_memory,
    _update_in_place,
    service,  # noqa: F401 — the fixture
)

CODE = "content_long"
AT_LIMIT = "検" * CONTENT_KEYWORD_INDEX_CHARS
OVER = AT_LIMIT + "索"


@pytest.fixture(autouse=True)
def _no_background_work():
    """No embedding task (it would open a database connection of its own), and an
    empty tag vocabulary (the stub session has none to read)."""
    with (
        patch("services.memory_service.spawn_embedding_task"),
        patch("services.tag_resolution.vocabulary_before_write", new=AsyncMock(return_value={})),
    ):
        yield


def _count(result) -> int:
    return [hint.code for hint in result.lint or []].count(CODE)


def _row(content: str = "Original content"):
    memory = _stored_memory(None)
    memory.content = content
    memory.tags = []  # no tags, no vocabulary read on the stub session
    return memory


async def _remember(svc: MemoryService, content: str):
    request = RememberRequest(summary="went hiking with the team", content=content, type="event")
    quota = {
        "return_value.check_memory_quota": AsyncMock(return_value=(True, None)),
        "return_value.check_memories_per_day": AsyncMock(return_value=(True, None)),
    }
    with (
        patch("services.memory_service.process_pending_embedding", new=AsyncMock()),
        patch("services.quota_service.QuotaService", **quota),
    ):
        return await svc.remember(
            request,
            user_id="test_user",
            client="test",
            current_context_id=svc._mock_context.id,
            current_workspace_id=None,
        )


class TestRemember:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(("content", "hints"), [(AT_LIMIT, 0), (OVER, 1)], ids=["at", "over"])
    async def test_the_hint_and_the_content_stored_whole(self, service, content, hints):  # noqa: F811
        result = await _remember(service, content)
        assert _count(result) == hints
        stored = [
            call.args[0].content
            for call in service.db.add.call_args_list + service.memory_repo.create.call_args_list
            if call.args and hasattr(call.args[0], "content")
        ]
        assert stored == [content]


class TestRememberMany:
    @pytest.mark.asyncio
    async def test_each_item_of_an_atomic_batch_gets_its_own_hint(self, service):  # noqa: F811
        """One transaction for all rows, one lint per row."""
        requests = [
            RememberRequest(summary="went hiking with the team", content=text, type="event")
            for text in (AT_LIMIT, OVER)
        ]
        quota = {
            "return_value.check_memory_quota": AsyncMock(return_value=(True, None)),
            "return_value.reserve_memories_per_day": AsyncMock(return_value=None),
        }
        with (
            patch("services.memory_service.process_pending_embedding", new=AsyncMock()),
            patch("services.quota_service.QuotaService", **quota),
        ):
            results = await service.remember_many(
                requests,
                user_id="test_user",
                client="test",
                current_context_id=service._mock_context.id,
                current_workspace_id=None,
            )
        assert [_count(result) for result in results] == [0, 1]
        service.db.commit.assert_awaited_once()


class TestUpdate:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(("content", "hints"), [(AT_LIMIT, 0), (OVER, 1)], ids=["at", "over"])
    async def test_a_content_edit(self, service, content, hints):  # noqa: F811
        result = await _update_in_place(service, _row(), content=content)
        assert _count(result) == hints

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "fields",
        [
            {"importance": 0.9},
            {"add_tags": ["auth"]},
            {"delivery_mode": "always"},
            {"summary": "A new summary for a memory with long content"},
        ],
        ids=["importance", "tags", "pin", "summary"],
    )
    async def test_an_edit_that_leaves_the_content_alone_is_silent(self, service, fields):  # noqa: F811
        """The caller of a tag edit has not seen the content, nor changed it."""
        memory = _row(OVER)
        assert _count(await _update_in_place(service, memory, **fields)) == 0

    @pytest.mark.asyncio
    async def test_shortening_the_content_clears_it(self, service):  # noqa: F811
        memory = _row(OVER)
        assert _count(await _update_in_place(service, memory, content=AT_LIMIT)) == 0

    @pytest.mark.asyncio
    async def test_a_stored_turn_is_silent(self, service):  # noqa: F811
        memory = _row()
        memory.source = TURN_SOURCE
        assert _count(await _update_in_place(service, memory, content=OVER)) == 0

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("owns_point", "hints"), [(True, 0), (False, 1)])
    async def test_a_resource_document_is_indexed_whole(self, service, owns_point, hints):  # noqa: F811
        """A row that owns its resource point keeps that point, whose keyword
        tokens come from the whole content; the natural key alone (an API
        memory with an external id) does not say so."""
        memory = _row()
        memory.details = {
            **(memory.details or {}),
            "resource_id": "faq",
            "doc_id": "d1",
            "version": 3,
        }
        memory.summary_embedding_id = resource_point_id("faq", "d1", 3) if owns_point else memory.id
        assert _count(await _update_in_place(service, memory, content=OVER)) == hints

    @pytest.mark.asyncio
    async def test_the_generated_columns_are_not_read_after_the_write(self, service):  # noqa: F811
        """The UPDATE expires ``resource_id`` / ``resource_doc_id`` /
        ``resource_version``; reading one would start a lazy load in the
        response path. Ownership is read from ``details``."""

        class _Expired:
            def __get__(self, obj, owner):
                raise AssertionError("generated column read after the write")

        memory = _row()
        memory.details = {
            **(memory.details or {}),
            "resource_id": "faq",
            "doc_id": "d1",
            "version": "3",
        }
        memory.summary_embedding_id = resource_point_id("faq", "d1", 3)
        cls = type(memory)
        patched = type(
            "_Row",
            (cls,),
            {name: _Expired() for name in ("resource_id", "resource_doc_id", "resource_version")},
        )
        memory.__class__ = patched
        assert _count(await _update_in_place(service, memory, content=OVER)) == 0


@pytest.mark.asyncio
async def test_the_service_passes_the_flag_through():
    with patch("services.write_lint.lint_write", new=AsyncMock(return_value=[])) as spy:
        memory = _row()
        await MemoryService(MagicMock())._lint_write(
            workspace_id=memory.workspace_id,
            context_id=memory.context_id,
            user_id="test_user",
            summary=memory.summary,
            tags=memory.tags,
            content=OVER,
            check_content_length=False,
        )
    assert spy.await_args.kwargs["check_content_length"] is False
