"""Safe, actionable error envelopes for MCP tool failures (#1684).

One vocabulary for every path that used to return raw exception text or a bare
"An internal error occurred.": the dispatch catch-alls in
``execute_tool_call``, the per-tool catch-alls in the handler modules (which
keep their ``<tool>_error`` codes) and the JSON-RPC fallbacks of both
transports. An exception is one of two kinds:

* A **refusal** — a ``MemoryCloudException`` below 500, a plain
  ``ValueError`` (the service layer's bad-request signal) or one of the
  ``ValueError`` subclasses the services raise by design
  (``is_caller_value_error``), or a ``PermissionError``. Its message was
  written for the caller (REST returns the same text), so it is kept, with a
  ``help`` line for the next step.
* A **server failure** — everything else. The caller gets a stable ``cause``
  (``timeout`` / ``service_unavailable`` / ``internal_error``), a fixed
  message, ``help``, a ``correlation_id`` and retry advice. The exception's
  text, type and traceback go to the server log under the same
  ``correlation_id`` — never into the response.

Retry advice follows the tool's read-only hint: repeating a read is safe; a
write whose outcome is unknown is never marked retryable, and ``help`` names
the read that shows whether it took effect. A few writes are safe to repeat
(``_REPEAT_SAFE_WRITES``) and are advised like reads.
"""

from __future__ import annotations

import functools
import json
import re
import secrets
import socket
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

import httpx
import redis.exceptions
from qdrant_client.http.exceptions import ResponseHandlingException
from sqlalchemy import exc as sa_exc

from mcp_server.tools._helpers import ToolErrorContent, _ContextNotFoundError, _error_response
from utils.datetime import DateArgumentError
from utils.db_helpers import is_deadlock
from utils.event_dates import EventDateValidationError
from utils.exceptions import (
    AdminProtectionError,
    AuthorizationError,
    CapacityLockedError,
    ContentSizeExceededError,
    DatabaseConnectionError,
    ExternalServiceError,
    FeatureNotAvailableError,
    MemoryCloudException,
    QuotaExceededError,
    RateLimitError,
    WorkspaceKindError,
    WorkspaceSlotSuspendedError,
)
from utils.geo_location import LocationValidationError
from utils.logger import get_logger
from utils.observed_at import ObservedAtValidationError
from utils.time_trigger import TriggerValidationError
from utils.tool_trigger import ToolTriggerValidationError

logger = get_logger(__name__)

CAUSE_TIMEOUT = "timeout"
CAUSE_SERVICE_UNAVAILABLE = "service_unavailable"
CAUSE_INTERNAL_ERROR = "internal_error"

# Same wait the REST database-unavailable 503 advertises in ``Retry-After``.
RETRY_AFTER_SECONDS = 5

# ``asyncio.TimeoutError`` is the builtin on 3.11+, so this covers
# ``execute_with_timeout`` as well as socket-level timeouts.
_TIMEOUT_TYPES: tuple[type[BaseException], ...] = (
    TimeoutError,
    httpx.TimeoutException,
    redis.exceptions.TimeoutError,
)

# A backing service could not be reached or used.
_DEPENDENCY_TYPES: tuple[type[BaseException], ...] = (
    ConnectionError,
    socket.gaierror,
    DatabaseConnectionError,
    ExternalServiceError,
    sa_exc.OperationalError,
    sa_exc.InterfaceError,
    sa_exc.DisconnectionError,
    sa_exc.TimeoutError,  # connection-pool checkout timeout
    httpx.TransportError,
    ResponseHandlingException,
    redis.exceptions.ConnectionError,
)

# ``ValueError`` subclasses the services raise by design, with a message written
# for the caller (#1742). Any other subclass — pydantic's ``ValidationError``,
# ``JSONDecodeError``, ``UnicodeDecodeError`` … — is library detail from server
# code, never a message for the caller.
_CALLER_VALUE_ERRORS: tuple[type[ValueError], ...] = (
    TriggerValidationError,
    LocationValidationError,
    ToolTriggerValidationError,
    ObservedAtValidationError,
    EventDateValidationError,
    DateArgumentError,  # #3246
)

# Envelope keys a forwarded ``details`` block must not overwrite.
_RESERVED_KEYS = frozenset({"status", "error", "message"})

# The read that shows whether a write took effect, named in ``help`` when a
# write fails with an unknown outcome. ``test_tool_errors.py`` keeps every name
# registered and requires every write to appear here, in
# ``_REPEAT_SAFE_WRITES`` or in ``_UNVERIFIABLE_WRITES``.
_VERIFY_WITH: dict[str, str] = {
    "remember": "recall",
    "remember_batch": "recall",  # #1853: the items are remembers
    "update_memory": "reference",
    "forget": "reference",
    "restore_memory": "reference",  # #3216
    "create_edge": "reference",  # #2353: core lists reference, not list_edges
    "update_edge": "list_edges",
    "delete_edge": "list_edges",
    "create_context": "list_contexts",
    "delete_context": "list_contexts",
    "merge_contexts": "list_contexts",
    "update_context": "get_context_info",
    "update_search_config": "get_context_info",
    "rollback_sleep_run": "get_sleep_report",
    "lane_questions": "reference",  # #3245: the memory's type after a yes
    "rollback_session": "changes_since",  # #2044: lists the session's writes
    "setup_resource": "list_resource_tokens",
    "setup_connector": "list_resource_tokens",
    "ingest_events": "get_resource_impact",
    "analyze_context": "list_analyses",
    "init_file_upload": "list_files",
    "complete_file_upload": "list_files",
    "delete_file": "list_files",
    "set_state": "get_state",
    "record_measurement": "recall_series",
    "register_agent": "list_agents",
    "update_agent": "get_agent",
    "delete_agent": "list_agents",
    "bind_agent_context": "list_agent_bindings",
    "update_agent_binding": "list_agent_bindings",
    "unbind_agent_context": "list_agent_bindings",
    "secret_put": "secret_list",
    "secret_revoke_grant": "secret_list",
}

# Writes a repeat cannot turn into a duplicate: they get read-style advice
# (``retryable: true``) and say why. ``recall`` / ``get_agent_bootstrap`` only
# write ranking-learning state (#1683 marks them not read-only), which any
# repeated query updates the same way; a pubkey already registered is refused.
_REPEAT_SAFE_WRITES: dict[str, str] = {
    "recall": "This tool searches; its only writes are ranking updates, which a repeat applies "
    "like any other query.",
    "get_agent_bootstrap": "This tool reads the agent's starting context; its only writes are "
    "the ranking updates of its recall.",
    "secret_register_pubkey": "Registering the same key again is refused as a duplicate, never "
    "stored twice.",
}

# Writes with no read that shows their outcome: ``help`` says what a repeat does.
_UNVERIFIABLE_WRITES: dict[str, str] = {
    "feedback": (
        "Feedback is append-only and no tool reads it back, so calling it again may record the "
        "rating twice. Skip the retry unless the rating matters."
    ),
}

_REFUSAL_HELP: dict[str, str] = {
    "validation_error": "Correct the arguments the message describes, then call the tool again.",
    "permission_denied": (
        "Your role does not allow this operation. Check your workspace and context role; "
        "a workspace owner can grant access."
    ),
    "not_found": (
        "Check the id. list_contexts, recall or the matching list_* tool returns valid ids."
    ),
    "conflict": "Read the target's current state before deciding whether to call again.",
    "quota_exceeded": (
        "Call get_usage to see your limits. Wait for the quota to reset or free up capacity."
    ),
    "rate_limit_exceeded": "Wait before calling again. get_usage shows your remaining quota.",
    "feature_not_available": (
        "This feature is not enabled for the workspace. Ask the workspace owner, or go on "
        "without it."
    ),
    # #1941: the real help is built per refusal (``CapacityLockedError.help_text``
    # names how much to remove); this is the fallback.
    "capacity_locked": (
        "The workspace is over its Free plan capacity. list, forget, delete_context, "
        "delete_file and get_usage still work; remove data to resume search and saving."
    ),
    # #2918: the owner's and a member's help is built per refusal
    # (``_slot_help``); a caller outside the workspace learns nothing more.
    "workspace_suspended": "The workspace that holds this content is suspended.",
}


# #1943: a cap the workspace is over, not a feature it lacks. Deleting a newer
# context frees no place, so the text names the order.
_PAUSED_HELP: dict[str, str] = {
    "contexts": (
        "Reading this context still works, and the workspace's oldest contexts stay writable. "
        "A place opens only when contexts older than this one are deleted; that is the "
        "workspace owner's decision."
    ),
    "members": "Ask the workspace owner, who can remove members to free seats.",
}


def paused_help(exc: FeatureNotAvailableError) -> dict[str, str]:
    """``{"help": ...}`` for a context or member over the cap (#1943), else empty."""
    text = _PAUSED_HELP.get(str(exc.details.get("feature")))
    return {"help": text} if text else {}


# #3394: the kind of a workspace never changes, so neither does the answer.
_WORKSPACE_KIND_HELP = (
    "A workspace of a host profile does not allow this. Repeating the call gives the same answer."
)


def _slot_help(exc: WorkspaceSlotSuspendedError) -> str:
    """The next step for an MCP caller refused by the slot gate (#2918)."""
    manage_url = exc.details.get("manage_url")
    if manage_url:
        return (
            f"Choose which workspaces stay active at {manage_url}. Until then "
            "you can export a context or delete the workspace from the web UI; contexts in "
            "your other workspaces keep working."
        )
    if exc.details.get("workspace_id"):
        return (
            "Ask the workspace owner to resume it. Contexts in your other workspaces keep "
            "working: pass their context_id."
        )
    return _REFUSAL_HELP["workspace_suspended"]


_READ_ONLY = "This tool only reads, so"
_RETRY_TRANSIENT = (
    "calling it again is safe. Wait a few seconds and retry; "
    "if it keeps failing, report the correlation_id."
)
_RETRY_INTERNAL = (
    "one more attempt is safe. If it fails again, stop retrying and report the correlation_id."
)


@dataclass(frozen=True)
class ToolFailure:
    """A classified tool failure, rendered as a tool result or a JSON-RPC error."""

    error: str
    message: str
    fields: dict[str, Any]

    def response(self) -> ToolErrorContent:
        """The ``isError`` tool result every handler returns."""
        return _error_response(self.error, self.message, **self.fields)

    def jsonrpc_data(self) -> dict[str, Any]:
        """``error.data`` for a transport-level JSON-RPC error."""
        return {"error": self.error, **self.fields}


# ============================================================================
# Read-only classification
# ============================================================================


def read_only_hint(definition: dict[str, Any]) -> bool:
    """Whether a tool definition declares the tool read-only.

    ``annotations.readOnlyHint`` (the MCP standard hint) wins; the legacy
    top-level ``readOnly`` flag is the fallback. Anything else — no hint at
    all — counts as a write, the conservative reading for retry advice.
    """
    annotations = definition.get("annotations")
    hint = annotations.get("readOnlyHint") if isinstance(annotations, dict) else None
    if hint is None:
        hint = definition.get("readOnly")
    return hint is True


@functools.cache
def _tool_hints() -> dict[str, bool]:
    # Lazy: ``_definitions`` is loaded by the tools package that imports us.
    from mcp_server.tools._definitions import get_tool_definitions

    return {d["name"]: read_only_hint(d) for d in get_tool_definitions()}


def is_known_tool(tool_name: object) -> bool:
    """Whether the server may name this tool in a log line or a message.

    A registry tool, or, while the request's credential has the fixed tool set
    (#3417), a tool of that set.
    """
    from mcp_server.tools.restricted import restricted_tool

    return isinstance(tool_name, str) and (
        tool_name in _tool_hints() or restricted_tool(tool_name) is not None
    )


def is_read_only_tool(tool_name: object) -> bool:
    """True only for a registered tool whose definition says it is read-only."""
    return isinstance(tool_name, str) and _tool_hints().get(tool_name, False)


def _is_repeat_safe(tool_name: object) -> bool:
    return is_read_only_tool(tool_name) or (
        isinstance(tool_name, str) and tool_name in _REPEAT_SAFE_WRITES
    )


# ============================================================================
# Classification
# ============================================================================


def classify_cause(exc: BaseException) -> str:
    """Map a server-side exception to ``timeout`` / ``service_unavailable`` /
    ``internal_error``."""
    if isinstance(exc, _TIMEOUT_TYPES):
        return CAUSE_TIMEOUT
    if isinstance(exc, _DEPENDENCY_TYPES):
        return CAUSE_SERVICE_UNAVAILABLE
    # #1985: a deadlock victim is a bare DBAPIError; matched by SQLSTATE so
    # DBAPIError's other subclasses (IntegrityError …) stay internal errors.
    if is_deadlock(exc):
        return CAUSE_SERVICE_UNAVAILABLE
    return CAUSE_INTERNAL_ERROR


def is_caller_value_error(exc: BaseException) -> bool:
    """Whether a ``ValueError`` carries a message written for the caller (#1742).

    True for the exact ``ValueError`` (the service layer's bad-request signal)
    and the validation subclasses in ``_CALLER_VALUE_ERRORS``. A handler's
    ``except ValueError`` arm echoes ``str(e)`` as ``validation_error`` only
    when this holds; anything else goes through ``_tool_exception_response``.
    """
    return type(exc) is ValueError or isinstance(exc, _CALLER_VALUE_ERRORS)


def _is_refusal(exc: BaseException, *, echo_value_error: bool) -> bool:
    if isinstance(exc, MemoryCloudException):
        return exc.status_code < 500
    if isinstance(exc, PermissionError):
        return True
    # Any other ValueError *subclass* (UnicodeDecodeError, JSONDecodeError,
    # pydantic's ValidationError …) is library detail, not a message for the caller.
    return echo_value_error and is_caller_value_error(exc)


def _refusal(exc: BaseException) -> tuple[str, str, dict[str, Any]]:
    """``(vocabulary code, message, extra fields)`` for a refusal."""
    if not isinstance(exc, MemoryCloudException):
        if isinstance(exc, PermissionError):
            # An OSError: its text can name a server path, so it is never echoed.
            return "permission_denied", "Permission denied for this operation.", {}
        return "validation_error", str(exc), {}

    if isinstance(exc, CapacityLockedError):
        # #1941: before the 401/403 arm — the lock is not a role denial, and
        # its details (the counts) are the whole point. Not ``cleanup_url``: it
        # is the plan page, which no tool reply points at (#3328).
        details = {k: v for k, v in exc.details.items() if v is not None and k != "cleanup_url"}
        details["help"] = exc.help_text
        return "capacity_locked", exc.message, details
    if isinstance(exc, WorkspaceSlotSuspendedError):
        # #2918: before the 401/403 arm as well — a suspension is not a role
        # denial; its details were already cut to what the caller may learn.
        details = {
            k: v for k, v in exc.details.items() if v is not None and k not in _RESERVED_KEYS
        }
        details["help"] = _slot_help(exc)
        return "workspace_suspended", exc.message, details
    if isinstance(exc, WorkspaceKindError):
        details = {
            k: v for k, v in exc.details.items() if v is not None and k not in _RESERVED_KEYS
        }
        details["help"] = _WORKSPACE_KIND_HELP
        return "conflict", exc.message, details
    if isinstance(exc, ContentSizeExceededError):
        from mcp_server.tools.memory import PAYLOAD_HELP

        return (
            "payload_too_large",
            exc.message,
            {"limit": exc.limit, "actual": exc.actual, "help": PAYLOAD_HELP},
        )
    if isinstance(exc, QuotaExceededError):
        code = "quota_exceeded"
    elif isinstance(exc, RateLimitError):
        code = "rate_limit_exceeded"
    elif isinstance(exc, FeatureNotAvailableError):
        code = "feature_not_available"
    elif exc.status_code in (401, 403):
        code = "permission_denied"
    elif exc.status_code in (404, 410):
        code = "not_found"
    elif exc.status_code == 409:
        code = "conflict"
    else:
        code = "validation_error"
    # CWE-639: deny-class exceptions never forward ``details`` (same strip as
    # the REST handler), so a deny sub-reason cannot leak.
    if isinstance(exc, (AuthorizationError, AdminProtectionError)):
        details: dict[str, Any] = {}
    else:
        details = {
            k: v for k, v in exc.details.items() if v is not None and k not in _RESERVED_KEYS
        }
    if isinstance(exc, FeatureNotAvailableError):
        details.update(paused_help(exc))
    return code, exc.message, details


def _shown(tool_name: object) -> str:
    """Log-safe rendering of a (possibly client-supplied) tool name."""
    name = str(tool_name)[:100]
    return name if name.isprintable() else repr(name)


def _server_failure_message(tool_name: object, cause: str) -> str:
    subject = tool_name if is_known_tool(tool_name) else "The tool call"
    if cause == CAUSE_TIMEOUT:
        return f"{subject} did not finish within the server's time limit."
    if cause == CAUSE_SERVICE_UNAVAILABLE:
        return (
            f"{subject} could not reach a service it depends on "
            "(database, search index, file storage or model provider)."
        )
    return f"{subject} failed because of an unexpected server error."


def _retry_help(tool_name: object, cause: str) -> str:
    """``help`` for a tool whose repeat is safe (a read, or a repeat-safe write)."""
    retry = _RETRY_INTERNAL if cause == CAUSE_INTERNAL_ERROR else _RETRY_TRANSIENT
    why = _REPEAT_SAFE_WRITES.get(tool_name) if isinstance(tool_name, str) else None
    if why is None:
        return f"{_READ_ONLY} {retry}"
    return f"{why} So {retry}"


def _write_help(tool_name: object) -> str:
    name = tool_name if isinstance(tool_name, str) else ""
    if name in _UNVERIFIABLE_WRITES:
        return f"{_UNVERIFIABLE_WRITES[name]} If it keeps failing, report the correlation_id."
    verify = _VERIFY_WITH.get(name)
    check = f"Check with {verify}" if verify else "Check the current state"
    return (
        "This tool changes data, and the change may or may not have been applied. "
        f"{check} before calling it again, so it is not applied twice. "
        "If it keeps failing, report the correlation_id."
    )


def new_correlation_id() -> str:
    """The request's trace id when the transport set one, else a random id.

    Reusing the W3C trace id (#1277) joins the error with the request's audit
    rows and traces; the fallback covers direct handler calls.
    """
    try:
        from api.correlation import get_correlation

        correlation = get_correlation()
    except Exception:  # pragma: no cover - correlation is advisory
        correlation = None
    if correlation is not None and correlation.trace_id:
        return correlation.trace_id
    return secrets.token_hex(8)


# ============================================================================
# Public entry points
# ============================================================================


def describe_tool_exception(
    tool_name: object,
    exc: BaseException,
    *,
    error: str | None = None,
    echo_value_error: bool = True,
) -> ToolFailure:
    """Classify ``exc`` raised while running ``tool_name`` and log it.

    Args:
        tool_name: The tool being called. Client-supplied on the transport
            path, so it may be missing, unknown or not a string.
        exc: The exception.
        error: The handler's legacy per-tool code (``secret_put_error``,
            ``merge_contexts_error`` …), kept as the envelope's ``error`` so
            existing client branches still match. ``None`` (dispatch and
            transports) uses the vocabulary code.
        echo_value_error: ``False`` treats a plain ``ValueError`` as a server
            failure instead of a refusal, so its text is logged, not returned.
            For the handlers whose catch-all always returned a fixed message
            (#1247): a ``ValueError`` reaching them is not a designed refusal.

    Returns:
        The failure, for ``.response()`` (tool result) or ``.jsonrpc_data()``.
    """
    if isinstance(exc, (CapacityLockedError, WorkspaceSlotSuspendedError, WorkspaceKindError)):
        # #1941 / #2918 / #3394: one code on every door — a handler's legacy
        # ``<tool>_error`` must not hide the lock, the suspension or the rule of
        # the workspace's kind when the service-level check raised it.
        error = None
    if _is_refusal(exc, echo_value_error=echo_value_error):
        code, message, details = _refusal(exc)
        if isinstance(exc, MemoryCloudException):
            # A designed refusal: its message is the whole story.
            logger.warning(
                "mcp_tool_refused",
                tool=_shown(tool_name),
                error=error or code,
                exc_type=type(exc).__name__,
            )
        else:
            # A builtin ValueError / PermissionError can also be a server bug
            # (bad stored data, a path the process cannot read): keep its text
            # and traceback in the log, since the caller gets a fixed message
            # (PermissionError) or only the text.
            logger.warning(
                "mcp_tool_refused",
                tool=_shown(tool_name),
                error=error or code,
                exc_type=type(exc).__name__,
                exc=str(exc),
                exc_info=exc,
            )
        # A code whose help is built per refusal (``payload_too_large``) has
        # no entry of its own: its ``details`` carry the help.
        fallback = {"help": _REFUSAL_HELP[code]} if code in _REFUSAL_HELP else {}
        return ToolFailure(error or code, message, {**fallback, **details})

    cause = classify_cause(exc)
    correlation_id = new_correlation_id()
    repeat_safe = _is_repeat_safe(tool_name)
    # The only place the exception itself is recorded: text + traceback in the
    # server log, keyed by the correlation_id the caller receives.
    logger.error(
        "mcp_tool_failed",
        tool=_shown(tool_name),
        error=error or cause,
        cause=cause,
        correlation_id=correlation_id,
        exc_type=type(exc).__name__,
        exc=str(exc),
        exc_info=exc,
    )
    fields: dict[str, Any] = {
        "cause": cause,
        "help": _retry_help(tool_name, cause) if repeat_safe else _write_help(tool_name),
        "correlation_id": correlation_id,
        "retryable": repeat_safe,
    }
    if repeat_safe and cause != CAUSE_INTERNAL_ERROR:
        fields["retry_after_seconds"] = RETRY_AFTER_SECONDS
    if not repeat_safe:
        fields["outcome"] = "unknown"
    return ToolFailure(error or cause, _server_failure_message(tool_name, cause), fields)


_TRANSPORT_FAILURE_MESSAGES: dict[str, str] = {
    CAUSE_TIMEOUT: "The server did not finish the request within its time limit.",
    CAUSE_SERVICE_UNAVAILABLE: (
        "The server could not reach a service it depends on "
        "(database, search index, file storage or model provider)."
    ),
    CAUSE_INTERNAL_ERROR: "The server could not complete the request because of an unexpected error.",
}


def describe_transport_exception(
    exc: BaseException, *, method: object, tool_name: object = None
) -> ToolFailure:
    """Classify an exception raised by the transport, outside tool dispatch (#1742).

    Opening a session, ``initialize``, ``tools/list`` and the other plumbing
    used to answer a bare HTTP 500. The caller now gets the server-failure
    fields (``cause``, ``correlation_id``, ``help``, retry advice) as JSON-RPC
    ``error.data``; the exception goes to the log only.

    Args:
        exc: The exception.
        method: The JSON-RPC method being served (client-supplied, may be
            missing), or ``None`` when no request was parsed.
        tool_name: ``params.name`` of a ``tools/call``. A ``tools/call`` gets
            the tool's own advice: the tool may have run, so a write's outcome
            is unknown.

    Returns:
        The failure, for ``.jsonrpc_data()``.
    """
    if method == "tools/call":
        return describe_tool_exception(tool_name, exc, echo_value_error=False)
    if _is_refusal(exc, echo_value_error=False):
        return describe_tool_exception(None, exc, echo_value_error=False)

    cause = classify_cause(exc)
    correlation_id = new_correlation_id()
    logger.error(
        "mcp_transport_failed",
        method=_shown(method),
        cause=cause,
        correlation_id=correlation_id,
        exc_type=type(exc).__name__,
        exc=str(exc),
        exc_info=exc,
    )
    retry = _RETRY_INTERNAL if cause == CAUSE_INTERNAL_ERROR else _RETRY_TRANSIENT
    fields: dict[str, Any] = {
        "cause": cause,
        "help": f"No tool ran and nothing was changed, so {retry}",
        "correlation_id": correlation_id,
        "retryable": True,
    }
    if cause != CAUSE_INTERNAL_ERROR:
        fields["retry_after_seconds"] = RETRY_AFTER_SECONDS
    return ToolFailure(cause, _TRANSPORT_FAILURE_MESSAGES[cause], fields)


def insufficient_scope_failure(tool_name: object, required_scope: str) -> ToolFailure:
    """A ``tools/call`` refused before dispatch: the OAuth token lacks ``required_scope``.

    The transports send it as HTTP 403 with an ``insufficient_scope``
    challenge (#1686); nothing ran, so there is no outcome to verify.
    """
    subject = tool_name if is_known_tool(tool_name) else "This tool call"
    return ToolFailure(
        "insufficient_scope",
        f"{subject} needs the OAuth scope {required_scope}, which this connection's "
        "authorization does not grant.",
        {
            "required_scope": required_scope,
            "help": (
                f"Reconnect this server in your MCP client and approve access that includes "
                f"{required_scope}, then call the tool again. Tools the current authorization "
                "covers keep working."
            ),
        },
    )


def _tool_exception_response(
    tool_name: str,
    exc: BaseException,
    *,
    error: str | None = None,
    echo_value_error: bool = True,
) -> ToolErrorContent:
    """The ``isError`` envelope for an exception a tool handler raised.

    See :func:`describe_tool_exception` for ``error`` and ``echo_value_error``.
    """
    if isinstance(exc, _ContextNotFoundError):
        return exc.to_response()
    return describe_tool_exception(
        tool_name, exc, error=error, echo_value_error=echo_value_error
    ).response()


# ============================================================================
# #3172: one log line per error result
# ============================================================================

# Level rule for ``mcp_tool_error``: info when the caller caused the error
# (invalid or missing argument, not found, refused, over a limit), warning when
# the server failed. A server failure is an envelope that carries a ``cause``
# (``describe_tool_exception`` adds one to every server failure, also under a
# handler's legacy ``<tool>_error`` code) or a ``correlation_id`` (only server
# failures get one, e.g. ``partial_rollback`` after an undo raised), one of the
# codes below that handlers and the public endpoint return for their own
# failures, any ``*_unavailable`` code (a dependency could not be used), a code
# that cannot be read (an envelope the server built wrong), or an aggregate
# (``batch_failed``, ``partial_rollback``) one of whose items failed that way.
# Everything else is a caller error.
_SERVER_FAILURE_CODES = frozenset(
    {
        CAUSE_INTERNAL_ERROR,
        CAUSE_TIMEOUT,
        CAUSE_SERVICE_UNAVAILABLE,
        "server_error",
        "db_error",
        "unknown",
        # The REST family (``MemoryCloudException.error_code``), which
        # ``setup_connector`` sends as its envelope code: the codes raised with
        # a 5xx status. ``CONNECTOR-001`` (the seat cap, 403) is a refusal.
        "CONNECTOR-002",
        "CONNECTOR-003",
        "SYSADMIN-001",
        "WORKER-APP-004",
        "HTTP-503",
        "ERASURE-007",
        "DEPLOY-001",
        # A ``MemoryCloudException`` raised without a code (status 500).
        "MemoryCloudException",
    }
)
# REST-family prefixes whose every code is a server failure: database,
# external service, internal and configuration errors.
_SERVER_FAILURE_CODE_PREFIXES = ("DB-", "EXT-", "INT-", "CFG-")
_SERVER_FAILURE_CAUSES = frozenset({CAUSE_INTERNAL_ERROR, CAUSE_TIMEOUT, CAUSE_SERVICE_UNAVAILABLE})
# An item code of an aggregate envelope that reports a server failure: a
# ``forget`` id left untried because the session failed or the time budget ran
# out.
_SERVER_FAILURE_ITEM_CODES = frozenset({"not_attempted"})
# Where aggregate envelopes list their items (``remember_batch`` / ``forget``
# ``results``, ``rollback_session`` ``items``).
_ITEM_LISTS = ("results", "items")

# An error code as the envelopes write them: snake_case (``invalid_argument``),
# the REST family (``CONNECTOR-001``, ``WS-OWNER-DUAL-001``,
# ``SYNC_SETUP_UNAVAILABLE``) or an exception class name (the
# ``MemoryCloudException`` fallback). Anything else is logged as ``unknown``, so
# the line never carries text that is not a code.
_LOGGABLE_CODE = re.compile(
    r"[a-z][a-z0-9_]*"
    r"|[A-Z][A-Z0-9]*(?:[-_][A-Z0-9]+)+"
    r"|[A-Z][a-zA-Z0-9]*"
)
_LOGGABLE_CODE_MAX = 64
# #3246: the envelope's ``argument`` (the name of the one argument that failed
# validation: ``since``, ``filters.created_after``) as the line carries it. The
# handlers set it from fixed names only; a value of another shape is left out,
# so the line never carries text that is not an argument name.
_LOGGABLE_ARGUMENT = re.compile(r"[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)?")


def is_server_failure_code(code: str, *, cause: object) -> bool:
    """Whether an error result reports a server failure (warning) or a caller error (info).

    Args:
        code: The envelope's ``error`` code (``"unknown"`` when unreadable).
        cause: The envelope's ``cause``, or ``None`` when it has none.
    """
    return (
        (isinstance(cause, str) and cause in _SERVER_FAILURE_CAUSES)
        or code in _SERVER_FAILURE_CODES
        or code.startswith(_SERVER_FAILURE_CODE_PREFIXES)
        or code.lower().endswith("_unavailable")
    )


def _is_server_failure_item(item: object) -> bool:
    """Whether one item of an aggregate envelope reports a server failure."""
    if not isinstance(item, dict):
        return False
    if item.get("correlation_id") is not None:
        return True
    code = item.get("error")
    if not isinstance(code, str):
        return False
    return code in _SERVER_FAILURE_ITEM_CODES or is_server_failure_code(
        code, cause=item.get("cause")
    )


def _is_server_failure_envelope(code: str, payload: dict[str, Any]) -> bool:
    """Whether a readable error envelope reports a server failure.

    Its own code and ``cause``, a ``correlation_id``, or any listed item.
    """
    if is_server_failure_code(code, cause=payload.get("cause")):
        return True
    if payload.get("correlation_id") is not None:
        return True
    for key in _ITEM_LISTS:
        items = payload.get(key)
        if isinstance(items, list) and any(_is_server_failure_item(item) for item in items):
            return True
    return False


def _envelope_level(result: Sequence[Any]) -> tuple[str, bool, str | None]:
    """The error code of a one-item error envelope (``"unknown"`` if unreadable),
    whether it reports a server failure, and the failing argument's name (#3246;
    ``None`` when the envelope names none)."""
    try:
        payload = json.loads(result[0].text)
    except Exception:  # noqa: BLE001 - logging must never change the reply
        return "unknown", True, None
    if not isinstance(payload, dict):
        return "unknown", True, None
    code = payload.get("error")
    if (
        not isinstance(code, str)
        or len(code) > _LOGGABLE_CODE_MAX
        or not _LOGGABLE_CODE.fullmatch(code)
    ):
        code = "unknown"
    argument = payload.get("argument")
    if (
        not isinstance(argument, str)
        or len(argument) > _LOGGABLE_CODE_MAX
        or not _LOGGABLE_ARGUMENT.fullmatch(argument)
    ):
        argument = None
    return code, _is_server_failure_envelope(code, payload), argument


def log_tool_error(tool_name: object, result: Sequence[Any], *, profile: str | None) -> None:
    """Write the ``mcp_tool_error`` line for a ``tools/call`` result flagged ``isError``.

    Called once per result, where the transports send it (``_tool_call_result``),
    so no error path can skip it; a success result writes nothing. The line
    carries the tool name (``"unknown"`` for a name the registry does not hold:
    the client chose it), the envelope's error code, the URL's tool profile
    when the caller has one, and the name of the argument that failed
    validation when the envelope names one (``argument``, #3246). Never argument
    values, messages, ids or other user data (an aggregate's items only decide
    the level). The lines the error paths
    write themselves (``mcp_tool_refused``, ``mcp_tool_failed`` …) stay. It
    never raises: the reply goes out whatever the envelope holds.

    Args:
        tool_name: ``params.name`` as sent (client-supplied).
        result: The tool result content.
        profile: The tool profile label, or ``None`` to leave the field out.
    """
    try:
        if getattr(result, "is_error", False) is not True:
            return
        code, server_failure, argument = _envelope_level(result)
        fields: dict[str, Any] = {
            "tool": tool_name if is_known_tool(tool_name) else "unknown",
            "error": code,
        }
        if argument is not None:
            fields["argument"] = argument
        if profile is not None:
            fields["profile"] = profile
        if server_failure:
            logger.warning("mcp_tool_error", **fields)
        else:
            logger.info("mcp_tool_error", **fields)
    except Exception:  # noqa: BLE001 - logging must never change the reply
        return
