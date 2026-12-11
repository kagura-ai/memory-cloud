"""MCP ``recall(semantic_weight=, bm25_weight=)``: this call's own hybrid weights (#3149).

The pair is checked before the request is built (a bad pair is
``invalid_argument`` and nothing is searched), handed to the service on the
request, and the reply carries ``hybrid_weights`` (the weights and the
weighted fusion they ran) only when the call sent them.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from mcp_server.tools.memory import handle_recall
from models.schemas import RecallHybridWeights, RecallRequest, RecallResponse


async def _recall(args: dict[str, Any]):
    db = AsyncMock()

    async def fake_get_db():
        yield db

    seen: dict[str, Any] = {}

    async def fake_recall(request: RecallRequest, **kwargs):
        seen["request"] = request
        # As MemoryService.recall stamps it.
        weights = request.hybrid_weights
        return RecallResponse(
            results=[],
            hybrid_weights=(
                RecallHybridWeights(semantic_weight=weights[0], bm25_weight=weights[1])
                if weights
                else None
            ),
        )

    service = MagicMock()
    service.recall = fake_recall
    config_repo = MagicMock()
    config_repo.create_or_get = AsyncMock(
        return_value=MagicMock(embedding_model="text-embedding-3-small")
    )
    context = MagicMock(trust_tier="trusted", workspace_id=uuid4(), is_private=False)
    with (
        patch("db.base.get_db", new=fake_get_db),
        patch(
            "mcp_server.tools.memory._resolve_context_for_read",
            new=AsyncMock(return_value=context),
        ),
        patch("mcp_server.tools.memory._context_response_fields", return_value={}),
        patch("mcp_server.tools.memory._touch_context_last_used", new=AsyncMock()),
        patch("mcp_server.tools.memory._log_tool_usage", new=AsyncMock()),
        patch("services.memory_service.MemoryService", new=MagicMock(return_value=service)),
        patch(
            "repositories.config_repository.ContextSearchConfigRepository",
            new=MagicMock(return_value=config_repo),
        ),
    ):
        result = await handle_recall(
            {"query": "q", "context_id": str(uuid4()), **args}, user_id="u1", workspace_id=None
        )
    return json.loads(result[0].text), seen


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", [{}, {"search_mode": "hybrid"}])
async def test_weights_reach_the_request_and_the_reply(mode):
    reply, seen = await _recall({"semantic_weight": 0.8, "bm25_weight": 0.2, **mode})
    assert reply["status"] == "success"
    assert seen["request"].hybrid_weights == (0.8, 0.2)
    assert reply["hybrid_weights"] == {
        "semantic_weight": 0.8,
        "bm25_weight": 0.2,
        "fusion": "weighted",
    }


@pytest.mark.asyncio
async def test_without_weights_the_reply_has_no_key():
    reply, seen = await _recall({})
    assert seen["request"].hybrid_weights is None
    assert "hybrid_weights" not in reply


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "args",
    [
        {"semantic_weight": 0.8},
        {"bm25_weight": 0.2},
        {"semantic_weight": 0.8, "bm25_weight": 0.3},
        {"semantic_weight": 1.5, "bm25_weight": -0.5},
        {"semantic_weight": True, "bm25_weight": 0},
        {"semantic_weight": "0.8", "bm25_weight": "0.2"},
        {"semantic_weight": 0.8, "bm25_weight": 0.2, "search_mode": "keyword"},
        {"semantic_weight": 0.8, "bm25_weight": 0.2, "search_mode": "semantic"},
    ],
)
async def test_a_bad_pair_is_invalid_argument(args):
    reply, seen = await _recall(args)
    assert reply["status"] == "error"
    assert reply["error"] == "invalid_argument"
    assert "request" not in seen


def test_the_schema_lists_both_weights():
    from mcp_server.tools._definitions import get_tool_definitions

    recall = next(t for t in get_tool_definitions() if t["name"] == "recall")
    props = recall["inputSchema"]["properties"]
    for name in ("semantic_weight", "bm25_weight"):
        assert props[name]["type"] == "number"
        assert (props[name]["minimum"], props[name]["maximum"]) == (0, 1)
    assert "semantic_weight" not in recall["inputSchema"]["required"]
