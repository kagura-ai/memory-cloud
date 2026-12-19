"""#3245: on MCP a topic bundle is measured against the lane as shipped.

``_recall_reply`` holds a long lane's tail to a quarter of ``max_chars``
whatever the bundle does, so the bundle is left out only when the reply with
that lane does not fit, and before any results row gives up its content.
The tool asks for a bundle only for the person's own credential. No database.
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest

from mcp_server.tools.memory import _recall_reply
from models.schemas import MemoryResponse, RecallResponse, TopicBundle
from utils.response_budget import json_chars


def _row(summary: str, content: str, type_: str = "note") -> MemoryResponse:
    return MemoryResponse(
        memory_id=uuid4(),
        summary=summary,
        type=type_,
        importance=0.5,
        scope="working",
        created_at=datetime(2026, 11, 1, tzinfo=UTC),
        tags=[],
        content=content,
        context_summary=None,
        client="test",
        context=None,
    )


def _bundle(items: int) -> TopicBundle:
    return TopicBundle(
        bundle_id=str(uuid4()),
        type="topic_bundle",
        derived=True,
        form="timeline",
        built_at="2026-11-01T00:00:00Z",
        items=[
            {"memory_id": str(uuid4()), "date": "2026-11-01", "type": "note", "summary": "s" * 150}
            for _ in range(items)
        ],
        total_items=items,
    )


def _context() -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid4(), name="me", display_name="Me", is_private=True, is_locked=False
    )


def test_a_capped_lane_is_cut_before_the_bundle_is_measured():
    """The uncut lane alone passes max_chars; cut to its share, the bundle
    fits beside it and stays."""
    results = [_row(f"Trip step {i} " + "y" * 100, "z" * 800) for i in range(5)]
    lane = [_row(f"The user fact {i} " + "f" * 100, "c" * 1_400, "fact") for i in range(12)]
    response = RecallResponse(results=results, user_facts=lane, topic_bundles=[_bundle(6)])

    reply = _recall_reply(response, _context(), "compact", 20_000)

    assert json_chars([r.model_dump(mode="json") for r in lane]) > 20_000
    assert "topic_bundles" in reply
    assert reply["user_facts_truncated"] is True
    assert json_chars(reply["user_facts"]) <= 20_000 // 4
    assert "full_applied" not in reply and "truncated" not in reply
    assert all("content" in item for item in reply["results"])
    assert json_chars(reply) <= 20_000


def test_the_bundle_still_goes_before_a_result_gives_up_content():
    results = [_row(f"Trip step {i} " + "y" * 100, "z" * 1_400) for i in range(5)]
    lane = [_row(f"The user fact {i} " + "f" * 100, "c" * 1_400, "fact") for i in range(12)]
    bundle = _bundle(6)
    with_bundle = RecallResponse(results=results, user_facts=lane, topic_bundles=[bundle])
    without = RecallResponse(results=results, user_facts=lane)
    bundle_chars = json_chars(bundle.model_dump(mode="json"))
    context = _context()
    # The largest budget where the page and the lane as cut there fit with
    # every result's content, and the bundle does not fit beside them.
    budget = next(
        b
        for b in range(30_000, 5_000, -50)
        if json_chars(_recall_reply(without, context, "compact", b)) + bundle_chars > b
    )
    plain = _recall_reply(without, context, "compact", budget)
    assert "full_applied" not in plain and all("content" in i for i in plain["results"])

    tight = _recall_reply(with_bundle, context, "compact", budget)

    assert "topic_bundles" not in tight
    assert tight == plain


@pytest.mark.asyncio
@pytest.mark.parametrize("eligible", [True, False])
async def test_the_tool_opts_in_only_for_the_persons_own_credential(eligible):
    """#3245: ``get_mcp_notice_eligible()`` is false for an agent-bound,
    delegated or connector key, so the tool does not ask for a bundle then."""
    from mcp_server.auth import get_mcp_notice_eligible, set_mcp_notice_eligible
    from tests.mcp_server.test_recall_delivery_stamp import _run

    before = get_mcp_notice_eligible()
    set_mcp_notice_eligible(eligible)
    try:
        _, service = await _run({}, RecallResponse(results=[_row("s", "c")]))
    finally:
        set_mcp_notice_eligible(before)

    assert service.recall.await_args.kwargs["topic_bundles"] is eligible
