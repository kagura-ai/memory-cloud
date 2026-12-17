"""restore_memory, the MCP tool (#3216), and the way forget points to it.

The service is mocked (``tests/integration/test_restore_memory_db.py`` covers
the rules). The handler answers the service's refusals with the tool error
vocabulary, and forget's reply names restore_memory, with how to enable it
where the connection does not list it.
"""

from __future__ import annotations

import contextlib
import json
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from mcp_server.tools._google_profile import scrub_google_reply
from mcp_server.tools._helpers import set_mcp_tool_view_query
from mcp_server.tools.memory import (
    FORGET_RESTORE_HELP,
    RESTORE_RELINK_HELP,
    handle_forget,
    handle_restore_memory,
)
from models.schemas import RestoreMemoryResponse
from services.memory_restore import (
    LIVE_NOTE,
    REASON_MERGED_BY_SLEEP,
    REASON_NOT_FORGOTTEN,
    RESTORED_NOTE,
)
from services.permission_service import VIEWER_READ_ONLY_REASON
from utils.exceptions import (
    AuthorizationError,
    ConflictError,
    LockBusyError,
    NotFoundException,
    QuotaExceededError,
)

CONTEXT = SimpleNamespace(id=uuid4(), name="ctx", last_used_at=None, workspace_id=uuid4())


@pytest.fixture(autouse=True)
def _no_view() -> Iterator[None]:
    set_mcp_tool_view_query(None)
    yield
    set_mcp_tool_view_query(None)


# The context a memory lives in when the call names none (forget deletes by
# id wherever the memory is, #3216).
OTHER = SimpleNamespace(id=uuid4(), name="other", last_used_at=None, workspace_id=uuid4())


@contextlib.contextmanager
def _patched(service: Any, *, row_context: Any = CONTEXT) -> Iterator[SimpleNamespace]:
    db = AsyncMock()
    db.get = AsyncMock(return_value=row_context)

    async def mock_get_db():
        yield db

    log = AsyncMock()
    resolve = AsyncMock(return_value=CONTEXT)
    touch = AsyncMock()
    with (
        patch("db.base.get_db", new=mock_get_db),
        patch("mcp_server.tools.memory._resolve_context", new=resolve),
        patch("mcp_server.tools.memory._log_tool_usage", new=log),
        patch("mcp_server.tools.memory._touch_context_last_used", new=touch),
        patch("services.memory_service.MemoryService", new=MagicMock(return_value=service)),
    ):
        yield SimpleNamespace(db=db, log=log, resolve=resolve, touch=touch)


def _reply(memory_id: Any, *, restored: bool) -> RestoreMemoryResponse:
    return RestoreMemoryResponse(
        restored=restored,
        memory_id=memory_id,
        context_id=CONTEXT.id,
        version=2,
        embedding_status="pending" if restored else "success",
        note=RESTORED_NOTE if restored else LIVE_NOTE,
    )


async def _restore(outcome: Any, memory_id: Any = None) -> tuple[Any, dict, SimpleNamespace]:
    memory_id = memory_id or uuid4()
    service = MagicMock()
    if isinstance(outcome, BaseException):
        service.restore_forgotten = AsyncMock(side_effect=outcome)
    else:
        service.restore_forgotten = AsyncMock(return_value=outcome)
    with _patched(service) as mocks:
        result = await handle_restore_memory(
            {"memory_id": str(memory_id), "context_id": str(CONTEXT.id)},
            user_id="u1",
            workspace_id=None,
        )
    return result, json.loads(result[0].text), SimpleNamespace(service=service, **vars(mocks))


# ---------------------------------------------------------------- replies


@pytest.mark.asyncio
async def test_a_restore_reply_says_the_edges_stay_gone() -> None:
    memory_id = uuid4()
    _, body, mocks = await _restore(_reply(memory_id, restored=True), memory_id)
    assert body["status"] == "success" and body["restored"] is True
    assert body["memory_id"] == str(memory_id)
    assert body["edges_restored"] is False and body["note"] == RESTORED_NOTE
    assert body["help"] == RESTORE_RELINK_HELP
    assert body["context_id"] == str(CONTEXT.id) and body["context_name"] == "ctx"
    call = mocks.service.restore_forgotten.await_args
    assert call.args == (memory_id, "u1") and call.kwargs["context_id"] == CONTEXT.id
    assert mocks.log.await_args.args[4] == 200
    mocks.db.commit.assert_awaited()


@pytest.mark.asyncio
async def test_a_live_memory_answers_restored_false_without_help() -> None:
    memory_id = uuid4()
    _, body, _ = await _restore(_reply(memory_id, restored=False), memory_id)
    assert body["restored"] is False and body["note"] == LIVE_NOTE
    assert "help" not in body


@pytest.mark.asyncio
async def test_a_malformed_id_is_refused_before_the_service() -> None:
    service = MagicMock(restore_forgotten=AsyncMock())
    with _patched(service):
        result = await handle_restore_memory(
            {"memory_id": "nope", "context_id": str(CONTEXT.id)}, user_id="u1", workspace_id=None
        )
    assert json.loads(result[0].text)["error"] == "invalid_memory_id_format"
    service.restore_forgotten.assert_not_awaited()


# ------------------------------------------------- the context (#3216)


@pytest.mark.asyncio
async def test_without_context_id_the_memory_answers_from_its_own_context() -> None:
    """forget deletes by id in whichever context the memory is: a restore that
    names no context looks there, and the reply names that context."""
    memory_id = uuid4()
    reply = _reply(memory_id, restored=True).model_copy(update={"context_id": OTHER.id})
    service = MagicMock(restore_forgotten=AsyncMock(return_value=reply))
    with _patched(service, row_context=OTHER) as mocks:
        result = await handle_restore_memory(
            {"memory_id": str(memory_id)}, user_id="u1", workspace_id=None
        )
    body = json.loads(result[0].text)
    assert body["restored"] is True
    assert body["context_id"] == str(OTHER.id) and body["context_name"] == "other"
    assert service.restore_forgotten.await_args.kwargs["context_id"] is None
    mocks.resolve.assert_not_awaited()
    assert mocks.touch.await_args.args[1] is OTHER
    assert mocks.log.await_args.args[4] == 200 and mocks.log.await_args.args[5] == OTHER.id


@pytest.mark.asyncio
async def test_a_named_context_filters_and_not_found_says_to_omit_it() -> None:
    result, body, mocks = await _restore(NotFoundException("Memory", "x"))
    assert mocks.service.restore_forgotten.await_args.kwargs["context_id"] == CONTEXT.id
    assert body["error"] == "memory_not_found"
    assert "without context_id" in body["help"]


@pytest.mark.asyncio
async def test_not_found_without_a_context_does_not_mention_it() -> None:
    service = MagicMock(restore_forgotten=AsyncMock(side_effect=NotFoundException("Memory", "x")))
    with _patched(service):
        result = await handle_restore_memory(
            {"memory_id": str(uuid4())}, user_id="u1", workspace_id=None
        )
    body = json.loads(result[0].text)
    assert body["error"] == "memory_not_found"
    assert "context_id" not in body["help"]


@pytest.mark.asyncio
async def test_a_malformed_context_id_is_refused_before_the_service() -> None:
    service = MagicMock(restore_forgotten=AsyncMock())
    with _patched(service):
        result = await handle_restore_memory(
            {"memory_id": str(uuid4()), "context_id": "nope"}, user_id="u1", workspace_id=None
        )
    assert json.loads(result[0].text)["error"] == "invalid_context_id_format"
    service.restore_forgotten.assert_not_awaited()


# ---------------------------------------------------------------- errors


@pytest.mark.asyncio
async def test_not_found() -> None:
    result, body, mocks = await _restore(NotFoundException("Memory", "x"))
    assert getattr(result, "is_error", False) is True
    assert body["error"] == "memory_not_found"
    assert mocks.log.await_args.args[4] == 404


@pytest.mark.asyncio
async def test_not_restorable_carries_the_reason() -> None:
    _, body, mocks = await _restore(ConflictError("not by forget", reason=REASON_NOT_FORGOTTEN))
    assert body["error"] == "not_restorable" and body["reason"] == REASON_NOT_FORGOTTEN
    assert body["message"] == "not by forget"
    assert "help" not in body
    assert mocks.log.await_args.args[4] == 409


@pytest.mark.asyncio
async def test_a_sleep_merge_points_at_the_sleep_rollback() -> None:
    _, body, _ = await _restore(ConflictError("merged", reason=REASON_MERGED_BY_SLEEP))
    assert body["reason"] == REASON_MERGED_BY_SLEEP
    assert "rollback_sleep_run" in body["help"]


@pytest.mark.asyncio
async def test_another_conflict_goes_to_the_dispatcher() -> None:
    with pytest.raises(LockBusyError):
        await _restore(LockBusyError("busy"))


@pytest.mark.asyncio
async def test_a_guardrail_below_editor_is_permission_denied() -> None:
    _, body, _ = await _restore(AuthorizationError("editor needed"))
    assert body["error"] == "permission_denied"
    assert "tool guardrail" in body["message"]


@pytest.mark.asyncio
async def test_a_viewer_is_read_only() -> None:
    _, body, _ = await _restore(AuthorizationError("viewer", reason=VIEWER_READ_ONLY_REASON))
    assert body["error"] == "permission_denied"


@pytest.mark.asyncio
async def test_a_full_plan_is_quota_exceeded() -> None:
    _, body, mocks = await _restore(QuotaExceededError("full"))
    assert body["error"] == "quota_exceeded"
    assert mocks.log.await_args.args[4] == 429


# ---------------------------------------------------------------- forget's help


async def _forget(deleted: int) -> dict:
    ids = [uuid4() for _ in range(deleted)]
    service = MagicMock()
    service.forget = AsyncMock(return_value=SimpleNamespace(deleted_count=deleted, memory_ids=ids))
    service.delete_forgotten_points = AsyncMock()
    with _patched(service):
        result = await handle_forget(
            {"memory_id": str(uuid4()), "context_id": str(CONTEXT.id)},
            user_id="u1",
            workspace_id=None,
        )
    return json.loads(result[0].text)


@pytest.mark.asyncio
async def test_forget_names_restore_memory_when_it_deleted_something() -> None:
    assert (await _forget(1))["help"] == FORGET_RESTORE_HELP
    assert "help" not in await _forget(0)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("query", "listed"),
    [
        (b"", True),
        (b"profile=core", True),
        (b"profile=full", True),
        (b"profile=write", False),
        (b"tools=remember,forget", False),
        (b"profile=write&add_tools=restore_memory", True),
    ],
)
async def test_forget_help_says_how_to_enable_the_tool(query: bytes, listed: bool) -> None:
    set_mcp_tool_view_query(query)
    help_text = (await _forget(1))["help"]
    assert help_text.startswith(FORGET_RESTORE_HELP)
    if listed:
        assert help_text == FORGET_RESTORE_HELP
    else:
        assert "add_tools=restore_memory" in help_text


@pytest.mark.asyncio
async def test_the_google_view_drops_forget_help() -> None:
    set_mcp_tool_view_query(b"profile=google")
    from mcp.types import TextContent

    body = await _forget(1)
    scrubbed = scrub_google_reply("forget", [TextContent(type="text", text=json.dumps(body))])
    assert "help" not in json.loads(scrubbed[0].text)


@pytest.mark.asyncio
async def test_the_google_view_keeps_the_restore_note_and_drops_the_relink_help() -> None:

    memory_id = uuid4()
    result, _, _ = await _restore(_reply(memory_id, restored=True), memory_id)
    scrubbed = json.loads(scrub_google_reply("restore_memory", result)[0].text)
    assert scrubbed["note"] == RESTORED_NOTE
    assert "help" not in scrubbed
