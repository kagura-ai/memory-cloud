"""What a call of the fixed tool set answers (#3417).

A success is built by its handler from an explicit list of fields. A failure is
built here from its code alone: a fixed text per code and an allow-list of
fields, so no answer names another tool, a parameter of the endpoint's URL or
anything a code added later brings with it.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any

from mcp.types import TextContent

from mcp_server.tools._errors import (
    CAUSE_INTERNAL_ERROR,
    CAUSE_SERVICE_UNAVAILABLE,
    CAUSE_TIMEOUT,
    RETRY_AFTER_SECONDS,
)
from mcp_server.tools._helpers import ToolErrorContent, _error_response
from mcp_server.tools.restricted._models import INVALID_ID, ArgumentError

FAILED = "The call failed."
BUSY = "The service is busy. Send the same call again."
_CLOSED = "The workspace does not accept this call at the moment."
_NOT_VALID = "An argument is not valid."
_NOT_FOUND = "Not found."

MESSAGES: dict[str, str] = {
    "invalid_argument": _NOT_VALID,
    "validation_error": _NOT_VALID,
    "context_not_prepared": (
        "The storage of this account is not prepared yet. Signing in again on the website "
        "completes it; then repeat the call."
    ),
    "context_unavailable": (
        "The storage of this account is not available. Only an administrator can restore it."
    ),
    "invalid_context_id_format": INVALID_ID,
    "invalid_memory_id_format": INVALID_ID,
    "context_not_found": _NOT_FOUND,
    "not_found": _NOT_FOUND,
    "permission_denied": "This is not allowed with this credential.",
    "rate_limit_exceeded": "The daily call limit is reached. It resets at midnight UTC.",
    "quota_exceeded": "The storage or daily limit of the workspace is reached.",
    "payload_too_large": "The content is too large.",
    "idempotency_key_reused": (
        "The key was already used with other content. Nothing was written; send a new key."
    ),
    "capacity_locked": _CLOSED,
    "workspace_suspended": _CLOSED,
    "feature_not_available": _CLOSED,
    CAUSE_TIMEOUT: BUSY,
    CAUSE_SERVICE_UNAVAILABLE: BUSY,
}
_KEPT_FIELDS = ("error_code", "correlation_id", "used_today", "daily_limit")


def failure(
    code: str, source: Mapping[str, Any] | None = None, *, busy: bool = False
) -> ToolErrorContent:
    """The failure answer for ``code``.

    Every tool of the set is safe to repeat (four read, an append has its key, a
    pin is set to a value), so the retry fields are set here from the code.

    Args:
        code: The error code.
        source: The envelope the failure comes from; only ``_KEPT_FIELDS`` are read.
        busy: The call met a lock another request held; the code does not say it.
    """
    busy = busy or code in (CAUSE_TIMEOUT, CAUSE_SERVICE_UNAVAILABLE)
    fields = {name: source[name] for name in _KEPT_FIELDS if source and name in source}
    if busy or code == CAUSE_INTERNAL_ERROR:
        fields["retryable"] = True
    if busy:
        fields["retry_after_seconds"] = RETRY_AFTER_SECONDS
    return _error_response(code, BUSY if busy else MESSAGES.get(code, FAILED), **fields)


def argument_failure(error: ArgumentError) -> ToolErrorContent:
    """The answer to arguments the tool's own model refused: its own text."""
    accepted = {} if error.accepted is None else {"accepted_arguments": error.accepted}
    return _error_response(error.code, error.message, **accepted)


def project(result: Sequence[TextContent]) -> ToolErrorContent:
    """The failure answer for an error envelope that code outside this package built."""
    try:
        payload = json.loads(result[0].text)
        code = payload["error"]
    except (ValueError, LookupError, TypeError, AttributeError):
        return failure(CAUSE_INTERNAL_ERROR)
    if not isinstance(code, str):
        return failure(CAUSE_INTERNAL_ERROR)
    return failure(code, payload)
