"""The fixed tool set of a credential issued on an additional host profile (#3417).

Import it where a request is served, not while ``mcp_server.tools`` loads: its
modules use that package.
"""

from mcp_server.tools.restricted._dispatch import (
    CREDENTIAL_TOOL_ERROR_CODE,
    restricted_refusal,
    run_restricted_tool,
)
from mcp_server.tools.restricted._table import (
    RESTRICTED_INSTRUCTIONS,
    RESTRICTED_TOOLS,
    restricted_definitions,
    restricted_mode_active,
    restricted_scope,
    restricted_tool,
)

__all__ = [
    "CREDENTIAL_TOOL_ERROR_CODE",
    "RESTRICTED_INSTRUCTIONS",
    "RESTRICTED_TOOLS",
    "restricted_definitions",
    "restricted_mode_active",
    "restricted_refusal",
    "restricted_scope",
    "restricted_tool",
    "run_restricted_tool",
]
