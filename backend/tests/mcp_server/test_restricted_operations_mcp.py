"""``register_agent`` in a workspace of a host profile (#3396).

The handler catches the errors it names itself; the kind error is none of them
and leaves it unchanged. The dispatcher's catch-all answers it as ``conflict``.
No database.
"""

from __future__ import annotations

import json
from contextlib import ExitStack
from unittest.mock import AsyncMock, MagicMock

import pytest

from mcp_server.tools._errors import _tool_exception_response
from mcp_server.tools.agent_registry import handle_register_agent
from tests.mcp_server.test_agent_registry_tools import WORKSPACE_ID, _enter
from utils.exceptions import ConflictError, WorkspaceKindRestrictedError


@pytest.mark.asyncio
async def test_the_kind_error_leaves_the_handler_unrenamed() -> None:
    error = WorkspaceKindRestrictedError("agent_register")
    service = MagicMock(create_agent=AsyncMock(side_effect=error))
    with ExitStack() as stack:
        _, audit = _enter(stack, service=service)
        with pytest.raises(WorkspaceKindRestrictedError) as raised:
            await handle_register_agent({"name": "ci-bot"}, "user-1", WORKSPACE_ID)
    assert raised.value is error
    # Not a ConflictError, whose arm would answer ``agent_name_conflict``.
    assert not isinstance(error, ConflictError)
    service.create_agent.assert_awaited_once()
    audit.assert_not_called()


def test_the_answer_is_a_conflict_that_names_the_operation() -> None:
    result = _tool_exception_response(
        "register_agent", WorkspaceKindRestrictedError("agent_register")
    )
    payload = json.loads(result[0].text)
    assert payload["error"] == "conflict"
    assert payload["message"] == WorkspaceKindRestrictedError.MESSAGE
    assert (payload["reason"], payload["action"]) == ("workspace_kind", "agent_register")
    assert payload["help"] == (
        "A workspace of a host profile does not allow this. "
        "Repeating the call gives the same answer."
    )
