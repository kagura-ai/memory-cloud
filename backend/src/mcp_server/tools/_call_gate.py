"""Whether this request may call this tool name: the one place that decides it.

``tool_call_refusal`` runs first in the tool dispatcher, before argument
validation, the rate limit, the default context, the slot and capacity gates
and the handler, for every ``tools/call`` of both transports and for each
element of a batch. Three rules, in this order:

- the connector key rule (#2929, ``_connector_scope``), which depends on the
  credential;
- the fixed tool set (#3417, ``restricted``), which depends on the credential
  as well: one issued on an additional host profile calls the tools of that set
  and no other. The strict view is then not asked, because the URL has no say;
- the strict view (#3363): with ``?strict=1`` on the MCP endpoint URL, a call
  naming a tool outside the view the same URL selects is refused. An unknown
  name is outside every view. A URL that ``tools/list`` cannot serve (an
  invalid ``strict`` value, or ``strict=1`` next to a broken selection) has no
  view, so every call is refused: a mistyped value does not leave the
  connection open.

A refusal is a tool result (``isError``) with the ``permission_denied``
envelope and an ``error_code`` of its own (``AUTH-204`` / ``MCP-CRED-001`` /
``MCP-STRICT-001``), so the session stays usable. The caller chooses the URL: the strict view
reduces what an agent can be talked into calling on that connection, while
workspace and context roles restrict what a credential can do.
"""

from __future__ import annotations

from typing import Any

from mcp_server.tools._connector_scope import connector_key_tool_refusal
from mcp_server.tools._errors import is_known_tool
from mcp_server.tools._helpers import (
    ToolErrorContent,
    _error_response,
    get_mcp_tool_view_query,
)
from mcp_server.tools._profiles import ToolProfileError, strict_view_names
from mcp_server.tools.restricted import restricted_mode_active, restricted_refusal
from utils.logger import get_logger

logger = get_logger(__name__)

STRICT_VIEW_ERROR_CODE = "MCP-STRICT-001"

# Fixed texts: they do not echo the name the client sent and name no other tool to call.
_STRICT_MESSAGE = (
    "This tool is not in this connection's tool list, and the connection's URL sets "
    "strict=1: only listed tools can be called."
)
_STRICT_HELP = (
    "Call a tool that tools/list returns. To use another one, the person who configured "
    "this connection adds it to the MCP URL (profile=, tools= or add_tools=) or removes "
    "strict=1."
)
_GOOGLE_STRICT_MESSAGE = "This tool is not available on this connection."


def _strict_view_check(tool_name: object) -> tuple[bool, str | None]:
    """``(refused, url_error)`` under the strict view of this request's URL."""
    try:
        view = strict_view_names(get_mcp_tool_view_query())
    except ToolProfileError as e:
        return True, e.message
    if view is None:
        return False, None
    return not (isinstance(tool_name, str) and tool_name in view), None


def strict_view_excludes(tool_name: object) -> bool:
    """Whether the strict view refuses this name. No log, no I/O.

    The transports' OAuth scope check asks it before the dispatcher does: a
    call that would be refused anyway gets no ``insufficient_scope`` challenge.
    """
    return _strict_view_check(tool_name)[0]


def tool_call_refusal(tool_name: object) -> ToolErrorContent | None:
    """The refusal for a ``tools/call`` this request may not make, else ``None``."""
    refusal = connector_key_tool_refusal(tool_name)
    if refusal is not None:
        return refusal
    if restricted_mode_active():
        return restricted_refusal(tool_name)
    refused, url_error = _strict_view_check(tool_name)
    if not refused:
        return None

    from mcp_server.tools._google_profile import UNKNOWN_TOOL_HELP, google_mode_active

    # The name is client-supplied: only a registry name is logged.
    logger.info(
        "mcp_strict_view_refused", tool=tool_name if is_known_tool(tool_name) else "unknown"
    )
    google = google_mode_active()
    extra: dict[str, Any] = {"url_error": url_error} if url_error else {}
    return _error_response(
        "permission_denied",
        _GOOGLE_STRICT_MESSAGE if google else _STRICT_MESSAGE,
        error_code=STRICT_VIEW_ERROR_CODE,
        help=UNKNOWN_TOOL_HELP if google else _STRICT_HELP,
        **extra,
    )
