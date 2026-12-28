"""#3091: the usage row of a ``remember`` refused by a conflict or a feature gate.

A stored-turn refusal is answered with its own status; any other
``ConflictError`` / ``FeatureNotAvailableError`` re-raises. A conflict leaves its
own status in the usage row (#3345: the combined write's ``LockBusyError`` is a
refusal to retry, not a server failure), a feature gate still a 500.
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from services import turn_store
from utils.exceptions import ConflictError, FeatureNotAvailableError, LockBusyError


async def _remember(exc: Exception) -> tuple[AsyncMock, object]:
    from mcp_server.tools.memory import handle_remember

    db = MagicMock(rollback=AsyncMock(), commit=AsyncMock())

    async def get_db():
        yield db

    context = MagicMock()
    context.id = uuid4()
    service = MagicMock(remember=AsyncMock(side_effect=exc))
    usage = AsyncMock()
    with (
        patch("db.base.get_db", new=get_db),
        patch("mcp_server.tools.memory._resolve_context", new=AsyncMock(return_value=context)),
        patch("mcp_server.tools.memory._log_tool_usage", new=usage),
        patch("services.memory_service.MemoryService", new=MagicMock(return_value=service)),
    ):
        args = {
            "context_id": str(uuid4()),
            "summary": "The user asked about the coast train.",
            "content": "c",
            "type": "conversation",
        }
        try:
            reply: object = await handle_remember(args, "u", uuid4())
        except Exception as raised:  # noqa: BLE001 - the re-raise is the subject
            reply = raised
    return usage, reply


def _status(usage: AsyncMock) -> int:
    usage.assert_awaited_once()
    return usage.await_args.args[4]


@pytest.mark.asyncio
async def test_a_stored_turn_conflict_is_answered_and_logged_with_its_status():
    usage, reply = await _remember(
        ConflictError(turn_store.CHANGED_MESSAGE, reason=turn_store.REASON_CHANGED)
    )
    assert _status(usage) == 409
    payload = json.loads(reply[0].text)  # type: ignore[index]
    assert (payload["error"], payload["reason"]) == ("conflict", "store_turns_changed")


@pytest.mark.asyncio
async def test_an_off_context_refusal_is_answered_and_logged_with_its_status():
    """#3104: a conversation write to a context that does not store turns."""
    usage, reply = await _remember(
        ConflictError(turn_store.OFF_MESSAGE, reason=turn_store.REASON_OFF)
    )
    assert _status(usage) == 409
    payload = json.loads(reply[0].text)  # type: ignore[index]
    assert (payload["error"], payload["reason"]) == ("conflict", "store_turns_off")
    assert "Nothing was stored" in payload["message"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "exc",
    [
        ConflictError("workspace changed", reason="workspace_changed"),
        LockBusyError("the memory of this key is being deleted"),
    ],
    ids=["conflict", "lock-busy"],
)
async def test_another_conflict_re_raises_and_is_logged_with_its_status(exc):
    usage, reply = await _remember(exc)
    assert reply is exc
    assert _status(usage) == 409


@pytest.mark.asyncio
async def test_a_feature_gate_re_raises_and_keeps_its_500_usage_row():
    exc = FeatureNotAvailableError("Stored conversation turns")
    usage, reply = await _remember(exc)
    assert reply is exc
    assert _status(usage) == 500
