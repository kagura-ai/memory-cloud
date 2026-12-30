"""How a tool answers a rule of the workspace's kind (#3394). No database."""

from __future__ import annotations

import json
from typing import Any

import pytest
import structlog

from mcp_server.tools._errors import _tool_exception_response
from utils.exceptions import (
    ConflictError,
    FixedSettingError,
    MemoryCloudException,
    WorkspaceKindRestrictedError,
)

HELP = (
    "A workspace of a host profile does not allow this. Repeating the call gives the same answer."
)
RESTRICTED = {
    "status": "error",
    "error": "conflict",
    "message": "This operation is not available in a workspace of a host profile.",
    "help": HELP,
    "reason": "workspace_kind",
    "action": "member_add",
}
FIXED = {
    "status": "error",
    "error": "conflict",
    "message": "This setting has a fixed value in a workspace of a host profile and cannot be changed.",
    "help": HELP,
    "reason": "fixed_setting",
    "setting": "is_public",
    "settings": ["is_public", "resource_id"],
}
CASES = [
    pytest.param(WorkspaceKindRestrictedError("member_add"), RESTRICTED, id="restricted"),
    pytest.param(FixedSettingError(["is_public", "resource_id"]), FIXED, id="fixed"),
]


def _envelope(exc: MemoryCloudException, error: str | None = None) -> dict[str, Any]:
    return json.loads(_tool_exception_response("create_context", exc, error=error)[0].text)


@pytest.mark.parametrize("legacy", [None, "create_context_error"])
@pytest.mark.parametrize(("exc", "envelope"), CASES)
def test_one_code_on_every_tool(
    exc: MemoryCloudException, envelope: dict[str, Any], legacy: str | None
) -> None:
    """A handler's own code does not rename the refusal."""
    with structlog.testing.capture_logs() as logs:
        assert _envelope(exc, legacy) == envelope
    assert logs == [
        {
            "event": "mcp_tool_refused",
            "log_level": "warning",
            "tool": "create_context",
            "error": "conflict",
            "exc_type": type(exc).__name__,
        }
    ]


def test_a_plain_conflict_keeps_the_code_of_its_handler() -> None:
    conflict = ConflictError("m", reason="r")
    plain = _envelope(conflict)
    assert (plain["error"], plain["reason"]) == ("conflict", "r")
    assert plain["help"] != HELP
    assert plain.keys() == RESTRICTED.keys() - {"action"}
    assert _envelope(conflict, "create_context_error")["error"] == "create_context_error"
