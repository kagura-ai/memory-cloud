"""Replies of by-id writes name the memory's own context (#3237)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from mcp_server.tools._helpers import _context_response_fields
from mcp_server.tools.memory import _edited_memory_context


def _context(**extra: object) -> SimpleNamespace:
    fields = {
        "id": uuid4(),
        "name": "call",
        "display_name": "Call",
        "is_private": False,
        "is_locked": False,
    }
    fields.update(extra)
    return SimpleNamespace(**fields)


@pytest.mark.asyncio
@pytest.mark.parametrize("same", [True, False])
async def test_the_calls_context_needs_no_lookup(same: bool) -> None:
    current, db = _context(), AsyncMock()
    # An upsert reports no context of its own; an in-place edit of the call's
    # context reports the call's.
    assert await _edited_memory_context(db, current, current.id if same else None) is current
    db.get.assert_not_awaited()


@pytest.mark.asyncio
async def test_another_context_is_looked_up() -> None:
    current, other = _context(), _context(name="other", is_private=True)
    db = AsyncMock()
    db.get.return_value = other
    assert await _edited_memory_context(db, current, other.id) is other


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [TimeoutError(), None])
async def test_a_failed_lookup_keeps_the_context_id(failure: Exception | None) -> None:
    current, target = _context(), uuid4()
    db = AsyncMock()
    if failure is None:
        db.get.return_value = None
    else:
        db.get.side_effect = failure
    edited = await _edited_memory_context(db, current, target)
    assert _context_response_fields(edited) == {
        "context_id": str(target),
        "context_name": None,
        "context_display_name": None,
        "context_is_private": None,
        "context_is_locked": None,
    }


def test_the_guide_says_whose_context_the_reply_names() -> None:
    from mcp_server.tools.guide import GUIDE_TOPICS

    returns = " ".join(GUIDE_TOPICS["update_memory.returns"].split())
    assert "the context_* keys name the edited memory's context" in returns
    assert "if that context's lookup fails, context_id stays and its name and flags are null" in (
        returns
    )
