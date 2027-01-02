"""Whether a call may run under the fixed tool set, and running it (#3417).

``run_restricted_tool`` takes the steps of the dispatcher in its order
(arguments, charged workspace, rate limit, default context, slot, capacity,
handler) with the same functions. Two things differ: every call works in the
one context the server found for the request (#3435), never in one of the URL
or another one the call names, and every failure is rebuilt by ``_answers``.
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

from mcp.types import TextContent

from mcp_server.auth import get_mcp_profile_credential
from mcp_server.tools._errors import _tool_exception_response, is_known_tool
from mcp_server.tools._helpers import (
    ToolErrorContent,
    _error_response,
    get_mcp_credential_default_context,
    get_mcp_key_workspace_scope,
    get_mcp_profile_context_unavailable,
    reset_mcp_capacity_policy,
    reset_mcp_charge_workspace,
    set_mcp_capacity_policy,
    set_mcp_charge_workspace,
)
from mcp_server.tools.restricted._answers import argument_failure, failure, project
from mcp_server.tools.restricted._models import ArgumentError, parse_arguments
from mcp_server.tools.restricted._table import RESTRICTED_TOOLS, RestrictedTool
from services.plan_headroom import (
    QuotaReading,
    close_plan_headroom_counts,
    mcp_calls_reading,
    open_plan_headroom_counts,
)
from utils.exceptions import IdempotencyKeyReusedError, LockBusyError
from utils.logger import get_logger

logger = get_logger(__name__)

CREDENTIAL_TOOL_ERROR_CODE = "MCP-CRED-001"


def _refused() -> ToolErrorContent:
    """One answer for every refused name, so it says nothing about the name."""
    return _error_response(
        "permission_denied",
        "This tool is not available with this credential.",
        error_code=CREDENTIAL_TOOL_ERROR_CODE,
    )


def restricted_refusal(tool_name: object) -> ToolErrorContent | None:
    """The refusal of a ``tools/call`` under the fixed tool set, else ``None``.

    ``None`` for a request whose credential does not have the set. With it, a
    name outside the set is refused, and so is every name while the request is
    not confined to a workspace.
    """
    credential = get_mcp_profile_credential()
    if credential is None:
        return None
    if not isinstance(tool_name, str) or tool_name not in RESTRICTED_TOOLS:
        extra = {}
    elif get_mcp_key_workspace_scope() is None:
        extra = {"reason": "no_workspace"}
    else:
        return None
    # The name is client-supplied: only a known one is logged.
    logger.warning(
        "mcp_restricted_tool_refused",
        tool=tool_name if is_known_tool(tool_name) else "unknown",
        profile=credential.host_profile,
        **extra,
    )
    return _refused()


async def run_restricted_tool(tool_name: str, arguments: Any, user_id: str) -> list[TextContent]:
    """Run one call that ``restricted_refusal`` let through. Raises nothing.

    The workspace is the one the request is confined to.
    """
    tool = RESTRICTED_TOOLS[tool_name]
    try:
        return await _run(tool, arguments, user_id)
    except ArgumentError as error:
        return argument_failure(error)
    except LockBusyError:
        # Its code is that of a real conflict, so it is told apart by its class.
        return failure("conflict", busy=True)
    except IdempotencyKeyReusedError as error:
        return failure(error.REASON)
    except Exception as error:  # noqa: BLE001 - logged and classified by the shared builder
        return project(_tool_exception_response(tool_name, error))


async def _run(tool: RestrictedTool, arguments: Any, user_id: str) -> list[TextContent]:
    import mcp_server.tools as tools_mod
    from mcp_server.tools import _capacity_gate, _slot_gate

    workspace_id = get_mcp_key_workspace_scope()
    if workspace_id is None:
        return _refused()
    args = parse_arguments(tool.model, arguments)
    # What the shared steps read of a call: the context or the memory it names.
    named: UUID | None = getattr(args, "context_id", None)
    target = {
        key: str(value)
        for key in ("context_id", "memory_id")
        if (value := getattr(args, key, None)) is not None
    }

    charged = await tools_mod._charge_workspace(tool.gate_name, target, user_id, workspace_id)
    mcp_calls: QuotaReading | None = None
    if charged and tool.gate_name not in tools_mod._RATE_LIMIT_EXEMPT_TOOLS:
        try:
            allowed, used, limit = await tools_mod._check_rate_limit(charged)
        except Exception as error:  # noqa: BLE001 - as in the dispatcher: metering never blocks
            logger.warning("rate_limit_check_failed", error_type=type(error).__name__)
        else:
            if not allowed:
                return failure("rate_limit_exceeded", {"used_today": used, "daily_limit": limit})
            mcp_calls = mcp_calls_reading(charged, used, limit)

    fixed = get_mcp_credential_default_context()
    if fixed is None:
        # For all six, whatever id the call names: no other context is used instead.
        return failure(
            "context_unavailable"
            if get_mcp_profile_context_unavailable()
            else "context_not_prepared"
        )
    if tool.takes_context and named is None:
        # A context the call names is compared in the handler, where a refusal is recorded.
        args = args.model_copy(update={"context_id": fixed})
        target = {"context_id": str(fixed)}

    refusal = await _slot_gate.slot_suspension_refusal(
        tool.gate_name, target, user_id, workspace_id
    ) or await _capacity_gate.capacity_lock_refusal(tool.gate_name, target, workspace_id)
    if refusal is not None:
        return project(refusal)

    capacity_token = set_mcp_capacity_policy(_capacity_gate.capacity_policy_for(tool.gate_name))
    headroom_token = open_plan_headroom_counts(mcp_calls)
    charge_token = set_mcp_charge_workspace(charged)
    try:
        return await tool.handler(args, user_id)
    finally:
        reset_mcp_charge_workspace(charge_token)
        close_plan_headroom_counts(headroom_token)
        reset_mcp_capacity_policy(capacity_token)
