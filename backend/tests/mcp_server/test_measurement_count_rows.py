"""``measurement_count`` on recall rows, list items and the reference (#3372).

Absent, never null: a memory without measurements keeps its row exactly as it
was. The lookup is stubbed (``conftest._no_measurement_counts``); it is tested
on Postgres in ``tests/integration/test_3372_measurement_count_db.py``.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest
from mcp.types import TextContent

from mcp_server.tools import memory as mcp_memory
from mcp_server.tools._google_profile import scrub_google_reply
from mcp_server.tools._helpers import _dumps
from mcp_server.tools.listing import _memory_item, handle_list
from mcp_server.tools.memory import handle_reference
from models.schemas import MemoryResponse, RecallResponse, ReferenceResponse
from services.memory_listing import ListPage
from tests.mcp_server.test_event_dates_rows import _reference, _response, _row
from tests.mcp_server.test_recall_envelope import _context, _memory
from utils.recall_projection import RECALL_VERBOSITIES, recall_result_item

KEY = "measurement_count"


class TestRecallRows:
    @pytest.mark.parametrize("verbosity", RECALL_VERBOSITIES)
    def test_the_count_is_the_only_difference(self, verbosity):
        row = _response("2024-03-11")
        bare = recall_result_item(row, verbosity)
        counted = recall_result_item(row.model_copy(update={KEY: 2}), verbosity)
        assert KEY not in bare
        assert counted == {**bare, KEY: 2}

    @pytest.mark.parametrize("verbosity", RECALL_VERBOSITIES)
    @pytest.mark.parametrize("value", [None, 0, True, MagicMock()])
    def test_anything_but_a_positive_number_adds_nothing(self, verbosity, value):
        item = recall_result_item(_response().model_copy(update={KEY: value}), verbosity)
        assert KEY not in item

    def test_the_rest_response_leaves_it_out(self):
        assert KEY not in _response(None, measurement_count=2).model_dump()
        schema = MemoryResponse.model_json_schema(mode="serialization")
        assert KEY not in schema["properties"]

    @pytest.mark.parametrize("max_chars", [2_000, 4_000])
    def test_the_reply_budget_counts_it(self, max_chars):
        rows = [_memory(measurement_count=50) for _ in range(30)]
        reply = mcp_memory._recall_reply(
            RecallResponse(results=rows), _context(), "minimal", max_chars
        )
        assert reply["truncated"] is True
        assert reply["results"][0][KEY] == 50
        assert len(reply["results"]) == 1 or len(_dumps(reply)) <= max_chars

    def test_the_google_view_ships_it_unchanged(self):
        item = recall_result_item(_memory(measurement_count=2), "compact")
        content = [TextContent(type="text", text=_dumps({"status": "success", "results": [item]}))]
        (block,) = scrub_google_reply("recall", list(content))
        assert block.text == content[0].text
        assert json.loads(block.text)["results"][0][KEY] == 2


async def _list(rows: list[SimpleNamespace], counts: dict[UUID, int], **args) -> str:
    async def get_db():
        yield AsyncMock()

    lookup = AsyncMock(return_value=counts)
    with (
        patch("db.base.get_db", new=get_db),
        patch(
            "mcp_server.tools.listing._resolve_context_for_read",
            new=AsyncMock(return_value=_context()),
        ),
        patch(
            "mcp_server.tools.listing.list_memories",
            new=AsyncMock(return_value=ListPage(rows=rows, total=len(rows), has_more=False)),
        ),
        patch("mcp_server.tools.listing._log_tool_usage", new=AsyncMock()),
        patch("mcp_server.tools.listing.emit_read_success", new=AsyncMock()),
        patch("mcp_server.tools.listing.count_measurements_by_memory", new=lookup),
    ):
        (block,) = await handle_list({"context_id": str(uuid4()), **args}, "u", uuid4())
    # One lookup for the page, by the ids it shows.
    ((_db, ids),) = [call.args for call in lookup.await_args_list]
    assert list(ids) == [row.id for row in rows]
    return block.text


class TestListItems:
    def test_none_leaves_the_item_as_it_was(self):
        row = _row({"note": "x"})
        bare = _memory_item(row, include_details=True)
        assert _memory_item(row, include_details=True, measurement_count=0) == bare
        assert KEY not in bare

    def test_it_sits_before_details(self):
        item = _memory_item(_row({"note": "x"}), include_details=True, measurement_count=2)
        assert list(item)[-2:] == [KEY, "details"]
        assert item[KEY] == 2

    @pytest.mark.asyncio
    async def test_each_row_carries_its_own(self):
        rows = [_row(None), _row(None), _row(None)]
        reply = json.loads(await _list(rows, {rows[0].id: 2, rows[2].id: 1}))
        assert [m.get(KEY) for m in reply["memories"]] == [2, None, 1]

    @pytest.mark.asyncio
    async def test_a_cut_page_stays_within_the_budget(self):
        rows = [_row(None) for _ in range(60)]
        max_chars = 10_000
        text = await _list(rows, {row.id: 50 for row in rows}, max_chars=max_chars)
        reply = json.loads(text)
        assert len(text) <= max_chars
        kept = len(reply["memories"])
        assert 0 < kept < len(rows) and reply["truncated"] is True
        assert reply["next_cursor"] == str(kept)
        assert all(m[KEY] == 50 for m in reply["memories"])


async def _reference_reply(response: ReferenceResponse, count: int, **args) -> str:
    async def get_db():
        yield AsyncMock()

    service = MagicMock(reference=AsyncMock(return_value=response))
    with (
        patch("db.base.get_db", new=get_db),
        patch(
            "mcp_server.tools.memory._resolve_context_for_read",
            new=AsyncMock(return_value=MagicMock(last_used_at=None)),
        ),
        patch("mcp_server.tools.memory._log_tool_usage", new=AsyncMock()),
        patch("services.memory_service.MemoryService", return_value=service),
        patch(
            "mcp_server.tools.memory.count_measurements_by_memory",
            new=AsyncMock(return_value={response.memory_id: count} if count else {}),
        ),
    ):
        (block,) = await handle_reference(
            {"memory_id": str(response.memory_id), "context_id": str(uuid4()), **args},
            "u",
            uuid4(),
        )
    return block.text


@pytest.mark.asyncio
class TestReference:
    async def test_the_count_is_the_only_difference(self):
        response = _reference("2024-03-11")
        bare = json.loads(await _reference_reply(response, 0))["memory"]
        counted = json.loads(await _reference_reply(response, 2))["memory"]
        assert KEY not in bare
        assert counted == {**bare, KEY: 2}
        keys = list(counted)
        assert keys.index(KEY) == keys.index("outgoing_links") - 1

    @pytest.mark.parametrize("args", [{"fields": []}, {"content_offset": 0}])
    async def test_a_partial_read_keeps_it(self, args):
        memory = json.loads(await _reference_reply(_reference(None), 2, **args))["memory"]
        assert memory[KEY] == 2

    async def test_the_reply_budget_counts_it(self):
        response = _reference(None).model_copy(update={"content": "word " * 8_000})
        text = await _reference_reply(response, 50, max_chars=10_000)
        assert len(text) <= 10_000
        assert json.loads(text)["memory"][KEY] == 50
