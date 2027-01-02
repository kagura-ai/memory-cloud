"""Shared helper functions for MCP tool handlers.

Extracted from tools.py for modularity (Issue #7).
"""

import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator, Coroutine
from contextlib import aclosing, asynccontextmanager
from contextvars import ContextVar, Token
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from uuid import UUID

from mcp.types import TextContent

from config.settings import get_settings
from mcp_server.tools._constants import T, get_tool_timeout
from services import plan_seats
from services.capacity_lock import CapacityPolicy, ensure_not_capacity_locked
from services.workspace_slot_gate import ensure_slot_active

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from mcp_server.tools._default_context import DefaultContextSelection
    from services.guardrail_digest import GuardrailSelection

logger = logging.getLogger(__name__)


# ============================================================================
# Issue #963: per-request credential workspace scope (MCP confinement)
# ============================================================================
# The MCP transport conflates ``workspace_id`` (api_key_workspace_id for a
# workspace-scoped key, else the user's *current* workspace for OAuth2/session/
# global-key auth — see transport.py). For workspace confinement we need the
# PURE credential scope: the one workspace the credential reaches, or None. Two
# credentials have one: a workspace-scoped API key (the key's own workspace) and
# a credential of an additional host profile (the account's workspace of that
# profile, #3419). The transport sets this contextvar once per request right
# after auth (the single authenticate_mcp_request call), and the
# context-resolution chokepoints below read it — so confinement applies to every
# MCP read AND write tool without threading a param through ~25 handler
# signatures, and never over-confines any other session/OAuth/global-key caller.
_mcp_key_workspace_scope: ContextVar["UUID | None"] = ContextVar(
    "mcp_key_workspace_scope", default=None
)


def set_mcp_key_workspace_scope(workspace_id: "UUID | None") -> None:
    """Set the per-request credential workspace scope: the workspace of a
    workspace-scoped API key, or the account's workspace of the additional host
    profile the credential belongs to; None for every other credential. Called by
    the MCP transport after authentication; read by ``_resolve_context_for_read``
    / ``_resolve_context``."""
    _mcp_key_workspace_scope.set(workspace_id)


def get_mcp_key_workspace_scope() -> "UUID | None":
    """Read the per-request PURE credential workspace scope (``None`` unless the
    request used a workspace-scoped API key or a credential of an additional
    host profile). The public twin of the setter, for the transports'
    ``instructions`` digest (#1621) and the read resolver."""
    return _mcp_key_workspace_scope.get()


# ============================================================================
# #1621: per-request guardrail-lane selection (``?guardrails=`` on the URL)
# ============================================================================
# One URL switch controls both server-side guardrail lanes — the
# ``instructions`` digest and the ``get_context_info.guardrails`` block — so a
# client whose hooks already deliver guardrails (Claude Code / Codex with the
# plugin hooks) can put ``?guardrails=off`` on its MCP URL and receive neither.
# The transport parses the query once per request after auth (same seam as
# the key-workspace scope above) and stores the pure selection here; the
# ``get_context_info`` handler reads it. ``None`` (never set — e.g. a direct
# handler call in tests) behaves like the parameter being absent.
_mcp_guardrails_selection: ContextVar["GuardrailSelection | None"] = ContextVar(
    "mcp_guardrails_selection", default=None
)


def set_mcp_guardrails_selection(selection: "GuardrailSelection | None") -> None:
    """Store the request's ``?guardrails=`` selection (see ``services.guardrail_digest``)."""
    _mcp_guardrails_selection.set(selection)


def get_mcp_guardrails_selection() -> "GuardrailSelection | None":
    """Read the request's ``?guardrails=`` selection; ``None`` = not evaluated."""
    return _mcp_guardrails_selection.get()


# ============================================================================
# #1849: per-request tool view (what this URL's ``tools/list`` shows)
# ============================================================================
# ``tools/list`` defaults to the core profile, so most sessions never see the
# other tools. ``describe_tools`` lists what the URL left out; to know that it
# needs the URL's selection, which the transport parses once per request at
# the same seam as the two contextvars above. ``None`` (never set — a direct
# handler call in tests) makes the handler fall back to the core set. ``recall``
# reads it too (#2470), and there ``None`` means no URL to hold against the hints.
_mcp_tool_view_query: ContextVar["bytes | None"] = ContextVar("mcp_tool_view_query", default=None)


def set_mcp_tool_view_query(query_string: "bytes | None") -> None:
    """Store the request URL's raw query so ``describe_tools`` and ``recall`` can
    derive the view. Storing the bytes keeps the auth seam free of registry work:
    the view is computed only by a call that needs it."""
    _mcp_tool_view_query.set(query_string)


def get_mcp_tool_view_query() -> "bytes | None":
    """Read the request URL's raw query; ``None`` = no request (direct handler call)."""
    return _mcp_tool_view_query.get()


# ============================================================================
# #2125: per-request default context (``?context=<uuid>`` on the URL)
# ============================================================================
# Parsed once per request at the same seam as the contextvars above; the tool
# dispatcher reads it to fill a missing ``context_id``. ``None`` (never set —
# a direct ``execute_tool_call`` in tests) behaves like the parameter absent.
_mcp_default_context_selection: ContextVar["DefaultContextSelection | None"] = ContextVar(
    "mcp_default_context_selection", default=None
)


def set_mcp_default_context_selection(selection: "DefaultContextSelection | None") -> None:
    """Store the request's ``?context=`` selection (see ``tools._default_context``)."""
    _mcp_default_context_selection.set(selection)


def get_mcp_default_context_selection() -> "DefaultContextSelection | None":
    """Read the request's ``?context=`` selection; ``None`` = not evaluated."""
    return _mcp_default_context_selection.get()


# #2129: the default context bound to the request's credential — a user API
# key's ``default_context_id`` or the OAuth grant's (``oauth_grant_settings``).
# Set by the auth step (``mcp_server.auth.authenticate_mcp_request``) from the
# row it already read for the key, or from one indexed lookup for a bearer;
# reset to ``None`` first on every request, so a session cookie, a connector
# key or an agent-bound key never carries one. Below ``?context=`` in the
# dispatcher's precedence (``tools._default_context``).
_mcp_credential_default_context: ContextVar["UUID | None"] = ContextVar(
    "mcp_credential_default_context", default=None
)


def set_mcp_credential_default_context(context_id: "UUID | None") -> None:
    """Store the default context bound to the request's credential (#2129)."""
    _mcp_credential_default_context.set(context_id)


def get_mcp_credential_default_context() -> "UUID | None":
    """Read the credential's default context; ``None`` = the credential has none."""
    return _mcp_credential_default_context.get()


# #3435: on an additional host profile the value above is the one context the
# request works in. Without one this says why: it is deleted or not the account's, or
# (False) none was prepared yet. Set beside it on every such request and read by the fixed
# tool set only.
_mcp_profile_context_unavailable: ContextVar[bool] = ContextVar(
    "mcp_profile_context_unavailable", default=False
)


def set_mcp_profile_context_unavailable(unavailable: bool) -> None:
    """Store whether the one context of the request exists but is unavailable (#3435)."""
    _mcp_profile_context_unavailable.set(unavailable)


def get_mcp_profile_context_unavailable() -> bool:
    """Read it; meaningful only while there is no context."""
    return _mcp_profile_context_unavailable.get()


# ============================================================================
# #3001: the workspace a tool call is charged to
# ============================================================================
# The dispatcher decides once per call which workspace the call counts
# against (``_workspace_binding.charge_workspace``): the daily MCP call limit,
# the plan headroom's MCP-call figure and the usage row all use this one
# value, so a check never reads a workspace the row is not written to.
# Unset (a handler called outside the dispatcher, which only tests do): the
# handler's own ``workspace_id``.
_UNSET: Any = object()
_mcp_charge_workspace: ContextVar[Any] = ContextVar("mcp_charge_workspace", default=_UNSET)


def set_mcp_charge_workspace(workspace_id: "UUID | None") -> "Token[Any]":
    """Set the running call's charged workspace; pass the token to ``reset_mcp_charge_workspace``."""
    return _mcp_charge_workspace.set(workspace_id)


def reset_mcp_charge_workspace(token: "Token[Any]") -> None:
    """Restore the value in effect before ``set_mcp_charge_workspace``."""
    _mcp_charge_workspace.reset(token)


def charged_workspace(fallback: "UUID | None") -> "UUID | None":
    """The running call's charged workspace, else ``fallback`` (no dispatcher)."""
    value = _mcp_charge_workspace.get()
    return fallback if value is _UNSET else value


# ============================================================================
# #1954: per-call capacity policy for the context resolvers
# ============================================================================
# The capacity-over lock (#1941) is checked where a tool resolves its target
# context — after every authorization step, as the REST resolvers do (#1948) —
# instead of in the dispatcher before any of them. ``execute_tool_call`` sets
# the tool's policy (``_capacity_gate.capacity_policy_for``) right before the
# handler runs and resets it afterwards; ``_resolve_context`` /
# ``_resolve_context_for_read`` and the handlers' own permission calls read it.
# Unset — a handler called outside the dispatcher, which only tests do — reads
# as BLOCKED: a missing decision fails closed.
_mcp_capacity_policy: ContextVar["CapacityPolicy | None"] = ContextVar(
    "mcp_capacity_policy", default=None
)


def set_mcp_capacity_policy(policy: CapacityPolicy) -> "Token[CapacityPolicy | None]":
    """Set the running tool's capacity policy; pass the token to ``reset_mcp_capacity_policy``."""
    return _mcp_capacity_policy.set(policy)


def reset_mcp_capacity_policy(token: "Token[CapacityPolicy | None]") -> None:
    """Restore the policy that was in effect before ``set_mcp_capacity_policy``."""
    _mcp_capacity_policy.reset(token)


def mcp_capacity_policy() -> CapacityPolicy:
    """The running tool's capacity policy; anything but ALLOWED reads as BLOCKED."""
    if _mcp_capacity_policy.get() is CapacityPolicy.ALLOWED:
        return CapacityPolicy.ALLOWED
    return CapacityPolicy.BLOCKED


# ============================================================================
# Timeout
# ============================================================================


async def execute_with_timeout(
    coro: Coroutine[Any, Any, T],
    timeout: float | None = None,
    operation_name: str = "tool",
) -> T:
    """Execute a coroutine with timeout protection.

    Issue #163: Prevents tool execution from hanging indefinitely due to
    downstream service issues (Qdrant, embedding API, reranker).

    Args:
        coro: Coroutine to execute
        timeout: Timeout in seconds (default: uses per-tool timeout or 60s)
        operation_name: Name for logging purposes (also used to look up timeout)

    Returns:
        Result of the coroutine

    Raises:
        TimeoutError: If execution exceeds timeout
    """
    if timeout is None:
        timeout = get_tool_timeout(operation_name)

    try:
        return await asyncio.wait_for(coro, timeout=timeout)
    except TimeoutError:
        logger.error(f"Tool execution timeout: operation={operation_name}, timeout={timeout}s")
        raise


# ============================================================================
# Error / Response helpers
# ============================================================================


def _dumps(obj: Any) -> str:
    """Serialize a tool result for ``TextContent.text`` (Issue #1599).

    The text is read by the calling MODEL and paid for in its context window,
    so it carries no avoidable characters: non-ASCII is emitted as-is (the
    stdlib default turns every Japanese character into a 6-character
    ``\\uXXXX`` escape) and separators are compact. Every handler in this
    package serializes through here; ``test_response_serialization.py`` fails
    on a raw ``json.dumps`` call.

    The transport layer (``transport.py`` / ``transport_stateless.py``)
    deliberately keeps the ASCII default. Its JSON-RPC body is decoded by the
    client's JSON parser before the model sees anything, so escaping there
    costs the model nothing — and it means a lone surrogate inside a tool text
    (which this function passes through, and which is not encodable on its
    own) is re-escaped on the wire and can never make ``.encode("utf-8")``
    raise.

    Args:
        obj: JSON-serializable tool result.

    Returns:
        Compact UTF-8 JSON text.
    """
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def _success_response(**data: Any) -> list[TextContent]:
    """Create a standardized success response.

    Args:
        **data: Fields to include in the response

    Returns:
        List with single TextContent success response
    """
    return [
        TextContent(
            type="text",
            text=_dumps({"status": "success", **data}),
        )
    ]


def _format_validation_error(exc: Any) -> str:
    """Render a pydantic ValidationError as a plain field/constraint summary.

    #1323: the raw ``str(ValidationError)`` leaks pydantic internals (model
    class names, ``https://errors.pydantic.dev/...`` URLs) into MCP error
    envelopes. Produce ``"field: constraint; field2: constraint"`` instead.
    Falls back to ``str(exc)`` for anything without pydantic's ``errors()``.
    """
    errors_fn = getattr(exc, "errors", None)
    if not callable(errors_fn):
        return str(exc)
    try:
        entries = errors_fn(include_url=False)
    except TypeError:  # pydantic v1 signature
        entries = errors_fn()
    parts = []
    for err in entries:
        loc = ".".join(str(p) for p in err.get("loc", ())) or "input"
        parts.append(f"{loc}: {err.get('msg', 'invalid value')}")
    return "; ".join(parts) if parts else str(exc)


class ToolErrorContent(list[TextContent]):
    """A tool result that reports a tool *execution* error (#1622).

    Behaves exactly like the ``list[TextContent]`` every handler returns —
    same items, same equality, same iteration — but carries ``is_error`` so the
    transports can set ``CallToolResult.isError`` without parsing the envelope.
    Handlers return the helper's list unchanged (directly, in a tuple, or via a
    thin wrapper), so the marker survives to the transport; the envelope-guard
    test in ``test_error_envelopes.py`` keeps hand-built envelopes out.
    """

    is_error: bool = True


def _error_response(error: str, message: str, **extra: Any) -> ToolErrorContent:
    """Create a standardized error response.

    Args:
        error: Stable error code.
        message: Human-readable error message. Required: the dispatch
            catch-alls that used to send ``{"status": "error", "error": str(e)}``
            without one now go through ``_errors`` (#1684), which never puts
            exception text in the envelope.
        **extra: Additional fields to include in response (``help``, and for
            server failures ``cause`` / ``correlation_id`` / ``retryable`` —
            see ``_errors``).

    Returns:
        List with single TextContent error response, marked ``is_error``
        so the transport flags the ``tools/call`` result with ``isError``.
    """
    payload: dict[str, Any] = {"status": "error", "error": error, "message": message}
    payload.update(extra)
    return ToolErrorContent([TextContent(type="text", text=_dumps(payload))])


def argument_example(tool_name: str, argument: str, value: str) -> str:
    """A call that passes ``value`` for ``argument``, in the form ``context_id_required`` uses.

    ``filters.<key>`` is written inside ``filters={...}`` (#3246).
    """
    if argument.startswith("filters."):
        key = argument.removeprefix("filters.")
        return f'{tool_name}(..., filters={{"{key}": "{value}"}})'
    return f'{tool_name}(..., {argument}="{value}")'


def _validation_error_response(
    tool_name: str, exc: ValueError, error: str = "validation_error"
) -> ToolErrorContent:
    """The envelope for a caller's ``ValueError``: its message as ``message``.

    A :class:`~utils.datetime.DateArgumentError` adds the failing ``argument``
    (logged on the ``mcp_tool_error`` line) and an ``example`` call with a valid
    value (#3246); neither holds the refused value.
    """
    from utils.datetime import DateArgumentError

    if isinstance(exc, DateArgumentError):
        return _error_response(
            error,
            str(exc),
            argument=exc.argument,
            example=argument_example(tool_name, exc.argument, exc.example),
        )
    return _error_response(error, str(exc))


def _budget_error_response(exc: Any) -> ToolErrorContent:
    """The envelope for a :class:`~utils.response_budget.BudgetArgumentError`.

    ``received`` as before; ``argument`` (#3246) when the error names the one
    argument that failed (``limit``, ``max_chars``, ``cursor``).
    """
    argument = getattr(exc, "argument", None)
    return _error_response(
        "validation_error",
        exc.message,
        received=exc.received,
        **({"argument": argument} if argument else {}),
    )


# What helps at the context cap (``create_context``, ``setup_resource``).
CONTEXT_CAP_HELP = "Delete contexts that are no longer needed to make room."


def _context_cap_error_response(exc: Any) -> ToolErrorContent:
    """The ``quota_exceeded`` envelope for the context cap (#1644).

    ``create_context`` and ``setup_resource`` both refuse on
    ``QuotaService.check_context_creation_allowed``. They keep the envelope
    they always sent (``quota_exceeded`` + the message + ``help``) and add the
    structured details the REST 429 carries (``gate``, ``quota_type``,
    ``current`` / ``limit``, ``required_plan``), ``None`` values dropped — the
    convention of every other MCP quota envelope. An untyped refusal (the
    "workspace not found" anomaly) carries no ``gate``, so nothing is added.

    Args:
        exc: The ``QuotaExceededError`` the raising form produced.
    """
    return _error_response(
        "quota_exceeded",
        exc.message,
        help=CONTEXT_CAP_HELP,
        **{k: v for k, v in exc.details.items() if v is not None},
    )


async def _plan_headroom_field(
    db: "AsyncSession",
    context: Any,
    session_workspace_id: UUID | None,
    *,
    throttle: bool = True,
) -> dict[str, Any]:
    """The #2615 ``plan_headroom`` field of a write / bootstrap envelope.

    The numbers are the ones the call's quota checks and the dispatcher's
    rate limit recorded (``services.plan_headroom``, the collector
    ``execute_tool_call`` opens); a dimension nothing recorded is read once.

    Args:
        db: The handler's session.
        context: The resolved context; its workspace owns the memory caps.
        session_workspace_id: The call's workspace (the MCP-call cap).
        throttle: False for ``bootstrap``, which always carries the notice.

    Returns:
        ``{"plan_headroom": [...]}``, or ``{}`` when no dimension is at 80 %
        — absent, never ``[]`` or ``null``. The notice is advisory: a failed
        read, or one slower than ``READ_TIMEOUT_SECONDS``, is logged and
        leaves the field out; it never fails the call.
    """
    from services.plan_headroom import (
        READ_TIMEOUT_SECONDS,
        current_plan_headroom_counts,
        plan_headroom,
    )

    try:
        notices = await asyncio.wait_for(
            plan_headroom(
                db,
                workspace_id=context.workspace_id,
                session_workspace_id=charged_workspace(session_workspace_id),
                counts=current_plan_headroom_counts(),
                throttle=throttle,
            ),
            timeout=READ_TIMEOUT_SECONDS,
        )
    except Exception:
        logger.warning("plan_headroom_failed", exc_info=True)
        return {}
    return {"plan_headroom": notices} if notices else {}


def _context_response_fields(context: Any) -> dict[str, Any]:
    """Extract common context fields for tool responses.

    Args:
        context: Context object (or None)

    Returns:
        Dict with context_id, context_name, context_display_name, context_is_private
    """
    if not context:
        return {
            "context_id": None,
            "context_name": None,
            "context_display_name": None,
            "context_is_private": None,
            "context_is_locked": None,
        }
    return {
        "context_id": str(context.id),
        "context_name": context.name,
        "context_display_name": context.display_name,
        "context_is_private": context.is_private,
        "context_is_locked": context.is_locked,
    }


def _persistence_response_field(persistence: Any, *, verbose: bool = False) -> dict[str, Any]:
    """Render the Issue #1505 durability block for a write-tool response.

    Args:
        persistence: ``PersistenceInfo`` from the service response, or None.
        verbose: ``True`` keeps the ``detail`` prose (#1851). By default the
            block carries only the machine-readable fields — scope, committed,
            promotes_via, consolidation_archive_min_age_days — because the
            prose is the same on every write and lives in ``guide(["persistence"])``.

    Returns:
        ``{"persistence": {...}}``, or an empty dict when the service could not
        classify the scope — the block is advisory, so it is omitted rather than
        emitted as a null the caller would have to special-case.
    """
    if persistence is None:
        return {}
    block = persistence.model_dump()
    if not verbose:
        block.pop("detail", None)
    return {"persistence": block}


def _session_response_field() -> dict[str, Any]:
    """The session this request's writes are recorded under (#2044), or nothing.

    A client without OTel baggage never sees the MCP session id its writes
    carry (it lives in a transport header the model does not read); the write
    tools echo it so the model can pass it to ``changes_since(session_id=)`` /
    ``rollback_session``. The same holds for a client-supplied id (``_meta``
    ``ai.kagura/sessionId`` or ``Kagura-Session-Id``, #2122). Omitted when the
    request has no session.
    """
    from services.write_provenance import current_provenance

    session_id = current_provenance().session_id
    return {"session_id": session_id} if session_id else {}


def _lint_response_field(lint: Any) -> dict[str, Any]:
    """Render the Issue #1502 write-lint hints for a write-tool response.

    Args:
        lint: List of ``WriteLintHint`` from the service response (may be empty).

    Returns:
        ``{"lint": [...]}`` when there is something to say, otherwise an empty
        dict — a clean write returns no key at all, so the field's presence is
        itself the signal and an agent need not inspect an empty list.
    """
    if not lint:
        return {}
    return {"lint": [hint.model_dump(exclude_none=True) for hint in lint]}


def _degraded_response_fields(result: Any) -> dict[str, Any]:
    """Render the #1515 degraded-search flag for the recall MCP envelope.

    The MCP envelope is hand-built, so a new ``RecallResponse`` field does not
    reach agent clients on its own. Rendering it here (rather than inline in the
    handler) keeps the projection in one testable place — the same reason
    ``_persistence_response_field`` and ``_lint_response_field`` exist.

    Args:
        result: The ``RecallResponse`` from ``MemoryService.recall``.

    Returns:
        ``{"degraded": True, "degraded_reason": ...}`` when the semantic arm was
        unavailable, otherwise an empty dict — a healthy search adds no keys, so
        presence is itself the signal.
    """
    if not getattr(result, "degraded", None):
        return {}
    return {"degraded": True, "degraded_reason": getattr(result, "degraded_reason", None)}


# ============================================================================
# Context resolution
# ============================================================================


class _ContextNotFoundError(Exception):
    """Internal error for context resolution failures."""

    def __init__(self, context_id: UUID, message: str):
        self.context_id = context_id
        self.message = message
        super().__init__(message)

    def to_response(self) -> ToolErrorContent:
        return _error_response(
            "context_not_found",
            self.message,
            context_id=str(self.context_id),
            help="Use list_contexts() to see contexts you have access to.",
        )


class _WriteRoleRefusedError(_ContextNotFoundError):
    """The caller reaches the context but may not write in it (a viewer).

    A ``_ContextNotFoundError`` so every handler's existing resolver ``except``
    answers it; its response is the ``permission_denied`` refusal of
    ``_check_viewer_permission``, not a not-found.
    """

    def __init__(self, context_id: UUID, refusal: list[TextContent]):
        super().__init__(context_id, "Write refused for this context.")
        self.refusal = refusal

    def to_response(self) -> ToolErrorContent:
        if isinstance(self.refusal, ToolErrorContent):
            return self.refusal
        return ToolErrorContent(self.refusal)


async def _resolve_context(
    db: "AsyncSession",
    user_id: str,
    context_id: UUID,
    *,
    operation: str | None = None,
    write_role: str | None = None,
) -> Any:
    """Resolve and validate context access.

    Args:
        db: Database session
        user_id: User ID
        context_id: Context UUID
        operation: MAE operation vocabulary value for #1286 deny capture
            (threaded by the memory write tools: remember / update / forget).
            ``None`` for callers outside that vocabulary — their binding
            denies stay log-only here.
        write_role: The operation phrase of a write ("create memories") to
            check the member role for, on the context's own workspace, after
            every reach check and before the capacity lock, so a viewer is
            told it is read-only rather than that the workspace is locked.
            ``None`` skips it (the caller checks the role itself).

    Returns:
        Context object

    Raises:
        _ContextNotFoundError: If context not found or access denied
        _WriteRoleRefusedError: ``write_role`` is set and the caller is a
            viewer of the context's workspace (``permission_denied``)
        CapacityLockedError: #1954 — the running tool's policy is BLOCKED
            (``mcp_capacity_policy``) and the context's workspace is over its
            Free capacity; checked after every authorization step.
    """
    from services.context_service import ContextService
    from utils.exceptions import AuthorizationError, NotFoundException

    async def _record_deny() -> None:
        # #3165 (D6): the refused write's one access-event row, the same for
        # every refusal below (the reason stays on the log line): the context
        # the caller named and the access. REST writes it in
        # MemoryService._get_context_isolation_params, which an MCP write
        # refused here never reaches. An agent's binding deny wrote its own
        # row first; the request's claim makes this a no-op then.
        if operation is not None:
            from services.memory_access_event_writer import emit_request_deny

            await emit_request_deny(operation, user_id, access="write", context_id=context_id)

    context_service = ContextService(db)
    try:
        # The slot gate runs below, after the key's workspace and the agent
        # binding confine the caller.
        context = await context_service.get_context(user_id, context_id, slot=None)
    except (NotFoundException, AuthorizationError) as e:
        await _record_deny()
        raise _ContextNotFoundError(
            context_id, "Context not found or you don't have access to it."
        ) from e
    # Anything else (a database outage, a bug) propagates to the handler's
    # 500 path. It used to be re-raised as context_not_found carrying
    # ``str(e)`` — driver text in the envelope, and the wrong code (#1684).

    # Issue #963: confine a workspace-scoped API key to its own workspace on the
    # WRITE path too (handle_remember / update_memory / forget resolve via this
    # helper). ContextService.get_context authorizes on membership in the
    # context's owning workspace — necessary but not sufficient for a
    # workspace-scoped key. Enforce the pure key scope (None unless the request
    # used such a key) with the same uniform _ContextNotFoundError as the read path.
    key_workspace_id = _mcp_key_workspace_scope.get()
    if key_workspace_id is not None and context.workspace_id != key_workspace_id:
        # %-args (not extra=) so the fields actually render under this module's
        # stdlib logger / "%(message)s" formatter — matches the _log_tool_usage
        # style below; extra={...} would be silently dropped.
        logger.warning(
            "context_write_denied: reason=key_workspace_mismatch context_id=%s "
            "context_workspace_id=%s key_workspace_id=%s user_id=%s",
            str(context_id),
            str(context.workspace_id),
            str(key_workspace_id),
            user_id,
        )
        await _record_deny()
        raise _ContextNotFoundError(context_id, "Context not found or you don't have access to it.")

    # Issue #1275 (RFC-0002 P0-2): subtractive agent-binding WRITE gate for the
    # MCP write tools (remember / update_memory / forget resolve via this
    # helper). The read path inherits the same filter from
    # resolve_context_for_workspace_read. Applied strictly last, so it can
    # only remove access; no-op unless the request authenticated with an
    # agent-bound key. Deny is the same uniform context_not_found shape.
    from auth.agent_scope import get_agent_scope

    scope = get_agent_scope()
    if scope is not None:
        from auth.workspace_roles import ACCESS_WRITE
        from services.agent_binding_service import AgentBindingService

        # #1286 (P0-5): deny capture. In shadow mode the request proceeds
        # into the service-layer gates, which may re-evaluate the same
        # context — the writer's request-scoped dedup collapses those shadow
        # rows to one, so this pre-gate emits unconditionally. A hard deny
        # stops the request HERE (the service gate is never reached), so its
        # emission is load-bearing.
        allowed, decision = await AgentBindingService(db).evaluate_context_access(
            scope,
            context_id,
            ACCESS_WRITE,
            operation=operation,
            user_id=user_id,
        )
        if not allowed:
            logger.warning(
                "context_write_denied: reason=agent_binding decision=%s context_id=%s "
                "agent_id=%s user_id=%s",
                decision,
                str(context_id),
                str(scope.agent_id),
                user_id,
            )
            await _record_deny()
            raise _ContextNotFoundError(
                context_id, "Context not found or you don't have access to it."
            )

    # The member role for a write, on the context's own workspace (never the
    # session's), once the caller is known to reach the context.
    if write_role is not None:
        refusal = await _check_viewer_permission(db, user_id, context.workspace_id, write_role)
        if refusal:
            await _record_deny()
            raise _WriteRoleRefusedError(context_id, refusal)

    # #2918: the slot gate, after every confinement and authorization step.
    await ensure_slot_active(db, context.workspace_id, user_id=user_id)

    # #1954: the capacity-over lock, after every authorization step above, so
    # it never answers for a context the caller could not reach. Membership
    # was established by ``get_context``: the caller gets the full refusal.
    if mcp_capacity_policy() is CapacityPolicy.BLOCKED:
        await ensure_not_capacity_locked(db, context.workspace_id)

    return context


async def _resolve_context_for_read(
    db: "AsyncSession",
    user_id: str,
    context_id: UUID,
    *,
    required_role: str = "viewer",
    operation: str | None = None,
) -> Any:
    """Resolve a context_id to a Context the caller can read, MCP-flavored.

    Thin wrapper around ``PermissionService.resolve_context_for_workspace_read``
    that translates the domain-flavored ``NotFoundException`` into the
    MCP-native ``_ContextNotFoundError`` so every MCP read tool surfaces the
    same uniform context_not_found shape (CWE-639 / OWASP A01 uniform
    disclosure) regardless of the underlying deny reason (not found, private
    non-creator, not a workspace member, member-suspended, whitelist miss).
    One exception by design (#1943): a member of the owning workspace whose
    plan gives them no seat is refused with ``FeatureNotAvailableError``
    (FEAT-001 ``members``) — raised after membership is established, so an
    outsider still sees the uniform not-found.

    The ``required_role="viewer"`` default matches the HTTP ``/graph/*`` and
    ``/memory/stats`` reference implementations — writers should pass ``admin``
    or ``owner``.

    Issue #963: forwards the per-request API-key workspace scope
    (``set_mcp_key_workspace_scope``, the PURE key scope — None unless the
    request used a workspace-scoped API key) to the service-layer chokepoint as
    ``key_workspace_id``. Reading it from the contextvar (rather than the handler
    ``workspace_id`` param) avoids confining OAuth2/session/global-key callers,
    whose handler ``workspace_id`` is the user's *current* workspace, not a key
    scope. A mismatch raises the same uniform ``_ContextNotFoundError``.

    #1954: the capacity policy is the running tool's (``mcp_capacity_policy``,
    set by the dispatcher from ``_capacity_gate.capacity_policy_for``). With
    BLOCKED the service checks the capacity-over lock after authorization and
    raises ``CapacityLockedError`` — the lock answers only for a context the
    caller may read.
    """
    from services.permission_service import PermissionService
    from utils.exceptions import NotFoundException

    try:
        # #1286 (P0-5): ``operation`` threads MAE audit identity into the
        # binding filter so an enforce-mode hard deny at THIS pre-gate — which
        # stops the request before any service-layer gate — still persists
        # its denied row (the MCP read face of the #1291/#1292 parity lesson).
        context = await PermissionService(db).resolve_context_for_workspace_read(
            user_id=user_id,
            context_id=context_id,
            required_role=required_role,
            key_workspace_id=get_mcp_key_workspace_scope(),
            operation=operation,
            # #1954: the running tool's policy (``mcp_capacity_policy``). Kept
            # at the viewer default ``required_role``, BLOCKED adds only the
            # lock here — a writer role would pull the #1943 slot check ahead
            # of the tools' own role gates.
            capacity=mcp_capacity_policy(),
        )
    except NotFoundException as exc:
        raise _ContextNotFoundError(
            context_id,
            "Context not found or you don't have access to it.",
        ) from exc
    return context


async def _touch_context_last_used(db: "AsyncSession", context: Any) -> bool:
    """Throttled touch of ``Context.last_used_at`` (Issue #1257).

    ``last_used_at`` feeds the ``list_contexts`` recency sort but was never
    written after row creation, so it was effectively ``created_at``. Memory
    operations call this on the Context row they already resolved. Same
    hot-row reasoning as the api_keys throttle (#947): the in-memory precheck
    against the loaded row costs no query at all while the stored timestamp is
    fresher than the window.

    CONTRACT — call this immediately before the handler's ``db.commit()``, and
    when touching several contexts in one request, in ascending ``id`` order:

    - The write is a single guarded Core UPDATE, not a dirty ORM attribute.
      A dirty attribute would be autoflushed into the service pipeline (row
      lock held across embedding/Qdrant I/O), persisted by any collaborator
      that commits the shared session mid-request (e.g.
      ``ContextSearchConfigRepository.create_or_get``), and would fire
      ``Context.updated_at``'s ``onupdate=func.now()``. Executing at commit
      time bounds the row lock to one round-trip and keeps error paths clean.
    - ``updated_at`` is pinned to itself in SET so the column-level
      ``onupdate`` does NOT fire — a recall must not rewrite the context's
      "last modified" timestamp shown in the REST API.
    - The WHERE clause re-checks the throttle so two concurrent requests that
      both pass the in-memory precheck race safely (second one matches 0 rows).
    - Ascending-id ordering across multiple touches keeps concurrent
      overlapping cross-context recalls deadlock-free.

    tz note: this column is ``DateTime(timezone=True)`` — one of the few AWARE
    columns (see .claude/rules/backend.md) — so the touch writes an aware UTC
    value; ``list_contexts`` sorts against an aware ``_UTC_MIN`` sentinel. A
    naive stored value (nullable legacy data / direct-SQL writes) is
    normalized to UTC rather than crashing the precheck.

    Args:
        db: The handler's session (the UPDATE rides its next commit).
        context: Resolved ORM ``Context`` (only ``id``/``last_used_at`` read).

    Returns:
        True if the guarded UPDATE was issued, False if throttled.
    """
    now = datetime.now(UTC)
    last = context.last_used_at
    if last is not None and last.tzinfo is None:
        last = last.replace(tzinfo=UTC)
    throttle = timedelta(seconds=get_settings().context_last_used_throttle_seconds)
    if last is not None and now - last < throttle:
        return False

    from sqlalchemy import or_, update

    from models.auth import Context

    await db.execute(
        update(Context)
        .where(Context.id == context.id)
        .where(or_(Context.last_used_at.is_(None), Context.last_used_at <= now - throttle))
        # Self-assignment pins updated_at so Context's onupdate does not fire
        # for this pure access touch. NOTE the sibling model solved the same
        # problem the other way: Memory.updated_at has NO onupdate at all
        # (#1317) and edit paths stamp it explicitly — don't "harmonize"
        # either model without reading #1317 first.
        .values(last_used_at=now, updated_at=Context.updated_at)
    )
    return True


def _resolve_context_id(arg_context_id: str) -> UUID:
    """Parse and return context_id from tool argument.

    Args:
        arg_context_id: Context ID from tool argument (required)

    Returns:
        Parsed UUID

    Raises:
        ValueError: If arg_context_id is invalid UUID format
    """
    try:
        return UUID(arg_context_id)
    except (ValueError, AttributeError, TypeError) as e:
        raise ValueError(
            f"Invalid context_id format: '{arg_context_id}'. "
            f"Expected a UUID (example: 'b3abeabe-7ab1-44bd-8e52-18a191bda66b'). "
            f"Use list_contexts() to discover valid context IDs."
        ) from e


# ============================================================================
# Validation
# ============================================================================


def _validate_memory_id(
    args: dict[str, Any], tool_name: str
) -> tuple[UUID | None, list[TextContent] | None]:
    """Validate and parse memory_id from args.

    Args:
        args: Tool arguments
        tool_name: Tool name for error messages

    Returns:
        (memory_uuid, None) on success, (None, error_response) on failure
    """
    if "memory_id" not in args:
        return None, _error_response(
            "memory_id_required",
            f"{tool_name} requires memory_id argument.",
            help="Get memory_id from recall() results first.",
        )
    try:
        return UUID(args["memory_id"]), None
    except (ValueError, AttributeError, TypeError):
        return None, _error_response(
            "invalid_memory_id_format",
            f"Invalid memory_id format: '{args['memory_id']}'. Expected a UUID.",
            help="Use recall() to get valid memory IDs.",
        )


# ============================================================================
# Permission checks
# ============================================================================


async def _get_workspace_member_role(
    db: "AsyncSession", user_id: str, workspace_id: UUID, *, require_seat: bool = True
) -> str | None:
    """Get user's role in workspace.

    Returns ``None`` when the workspace itself is soft-deleted
    (``Workspace.deleted_at IS NOT NULL``) so MCP write tools do not
    silently authorize ingest into a deleted workspace.

    Args:
        db: Database session
        user_id: User ID
        workspace_id: Workspace ID
        require_seat: Refuse a member without a seat on the plan (#1943).
            ``False`` for ``get_usage``, as the REST usage readouts (#2632),
            and for ``get_resource_impact`` / ``get_resource_schema``, which
            keep the access they had for members (#2928).

    Returns:
        Role string ('owner', 'admin', 'member', 'viewer') or ``None`` if
        not a member, the workspace is soft-deleted, or the request does not
        reach it (``services.workspace_side``, #3423).
    """
    from sqlalchemy import select

    from models.auth import Workspace, WorkspaceMember
    from services.workspace_side import in_scope_clause

    result = await db.execute(
        select(WorkspaceMember)
        .join(Workspace, Workspace.id == WorkspaceMember.workspace_id)
        .where(
            WorkspaceMember.user_id == user_id,
            WorkspaceMember.workspace_id == workspace_id,
            Workspace.deleted_at.is_(None),
            *in_scope_clause(),
        )
    )
    member = result.scalar_one_or_none()
    if member is None:
        return None
    # #2918: a slot-suspended workspace refuses every member (SLOT-001, MCP
    # ``workspace_suspended``), after membership so a non-member learns nothing.
    await ensure_slot_active(db, workspace_id, user_id=user_id)
    # #1943: a member without a seat on the plan is refused (FEAT-001), after
    # membership — the dispatcher's exception mapper renders the same envelope
    # as the other plan pauses.
    if require_seat:
        await plan_seats.ensure_member_seated(db, workspace_id, member)
    # A key issued by someone other than its holder never acts above the
    # member role: every owner/admin gate that reads the role here (connector
    # and resource setup, agent registry, secrets, context creation) refuses
    # it, whatever role its holder has or is promoted to later.
    from auth.credential_delegation import credential_is_delegated
    from auth.workspace_roles import WorkspaceRole

    if credential_is_delegated() and member.role in (WorkspaceRole.OWNER, WorkspaceRole.ADMIN):
        return WorkspaceRole.MEMBER.value
    return member.role


async def _check_workspace_membership(
    db: "AsyncSession",
    user_id: str,
    workspace_id: UUID | None,
    operation: str,
    *,
    require_seat: bool = True,
) -> list[TextContent] | None:
    """Membership-only gate for READ-ONLY MCP tools.

    Issue #485: read tools that accept an optional ``workspace_id``
    arg (e.g. ``get_file_download_url``, ``list_files``) need to deny
    callers who are NOT members of the target workspace, but MUST
    allow callers whose role is ``viewer`` — viewers ARE members and
    are entitled to read access by design.

    ``_check_viewer_permission`` (below) explicitly rejects viewers
    as part of write-tool fail-closed gating; using it on read tools
    accidentally blocks viewer reads. This helper is the read-friendly
    sibling: it short-circuits only when membership is missing.

    Args:
        db: Database session.
        user_id: User ID.
        workspace_id: Workspace ID (None = skip check).
        operation: Operation description for error message.
        require_seat: Also refuse a member without a seat on the plan.
            ``False`` for ``get_usage``, as the REST usage readouts (#2632),
            and for ``get_resource_impact`` / ``get_resource_schema``, which
            keep the access they had for members (#2928).

    Returns:
        Error response if the caller is NOT a member of the
        workspace, otherwise ``None``.
    """
    if not workspace_id:
        return None
    if _outside_key_workspace(workspace_id):
        return _workspace_not_accessible(operation, "viewer")
    user_role = await _get_workspace_member_role(
        db, user_id, workspace_id, require_seat=require_seat
    )
    if user_role is None:
        return _workspace_not_accessible(operation, "viewer")
    return None


def _outside_key_workspace(workspace_id: UUID) -> bool:
    """#963: the request uses a workspace-scoped key for another workspace.

    The file tools take a ``workspace_id`` argument; under such a key only the
    key's own workspace is reachable, refused before the membership lookup
    with the non-member answer (the other callers of the two gates pass the
    session's or a key-resolved context's workspace, so this never changes
    their outcome).
    """
    key_workspace_id = _mcp_key_workspace_scope.get()
    if key_workspace_id is None or workspace_id == key_workspace_id:
        return False
    logger.warning(
        "workspace_denied: reason=key_workspace_mismatch workspace_id=%s key_workspace_id=%s",
        str(workspace_id),
        str(key_workspace_id),
    )
    return True


def _workspace_not_accessible(operation: str, required_role: str) -> ToolErrorContent:
    """``permission_denied`` for a workspace the caller cannot use.

    The answer of the membership gates below for a non-member (or a deleted
    workspace); also given under a workspace-scoped API key for any other
    workspace (#963, ``_outside_key_workspace``), so the two cannot be told
    apart.

    Args:
        operation: Operation description for the message.
        required_role: ``"viewer"`` for a read tool, ``"member"`` for a write.
    """
    if required_role == "viewer":
        help_text = (
            "Verify the workspace is active and you are a member "
            "(any role — viewer is sufficient for read access)."
        )
    else:
        help_text = (
            "Verify the workspace is active and you are a member with at least 'member' role."
        )
    return _error_response(
        "permission_denied",
        f"Cannot {operation}: workspace not accessible.",
        your_role="not_a_member",
        required_role=required_role,
        help=help_text,
    )


async def _check_viewer_permission(
    db: "AsyncSession",
    user_id: str,
    workspace_id: UUID | None,
    operation: str,
) -> list[TextContent] | None:
    """Check if user is a viewer (read-only). Returns error response if so, None otherwise.

    A write tool that targets a context passes that context's own workspace
    (``context.workspace_id`` from the resolver), never the session's: the
    role that counts is the one in the workspace the write lands in.

    Args:
        db: Database session
        user_id: User ID
        workspace_id: Workspace the write lands in. ``None`` is refused: there
            is no role to check, so the write is not allowed.
        operation: Operation description for error message

    Returns:
        Error response if viewer, not a member, or no workspace; None if allowed
    """
    user_role = (
        await _get_workspace_member_role(db, user_id, workspace_id)
        if workspace_id and not _outside_key_workspace(workspace_id)
        else None
    )
    if user_role is None:
        # Caller is not a member of this workspace, the workspace is
        # soft-deleted (`_get_workspace_member_role` filters Workspace.deleted_at
        # IS NULL), or no workspace was given. Every case: deny writes
        # (fail-closed).
        return _workspace_not_accessible(operation, "member")
    from services.permission_service import is_below_member_role

    if is_below_member_role(user_role):
        return _viewer_read_only_response(operation, your_role=str(user_role))
    return None


def _viewer_read_only_response(operation: str, *, your_role: str = "viewer") -> ToolErrorContent:
    """``permission_denied`` for a write by a workspace viewer (read-only)."""
    return _error_response(
        "permission_denied",
        f"Viewers have read-only access. Cannot {operation}.",
        your_role=your_role,
        required_role="member",
        help="Contact your workspace owner to upgrade your role to 'member' for write access.",
    )


# ============================================================================
# Usage logging
# ============================================================================


@dataclass(frozen=True)
class _ToolUsageRow:
    """One usage row, its values fixed when the handler logged it (#3190)."""

    user_id: str
    tool_name: str
    status_code: int
    response_time_ms: int
    context_id: str | None
    workspace_id: str | None
    attributed_context_ids: tuple[UUID, ...]


class _DeferredToolUsage:
    """The usage rows of one tool call, written once its handler has returned.

    ``closed`` is set when the rows are written: a row logged after that (a
    task the handler left running) is written at once instead.
    """

    __slots__ = ("closed", "rows")

    def __init__(self) -> None:
        self.rows: list[_ToolUsageRow] = []
        self.closed = False


# #3190: the current tool call's usage rows. A list object, so the child tasks
# of the call (``execute_with_timeout`` copies the context on Python 3.11) add
# to the call's own.
_deferred_tool_usage: ContextVar[_DeferredToolUsage | None] = ContextVar(
    "mcp_deferred_tool_usage", default=None
)


@asynccontextmanager
async def deferred_tool_usage() -> AsyncIterator[None]:
    """Write the usage rows the block logs when it ends, on one session (#3190).

    A handler holds its database session until it returns, and the usage row
    needs a connection of its own (``log_usage`` commits, and on a foreign-key
    failure rolls back, which must not touch the handler's transaction). Written
    from inside the handler, every call held one pooled connection while it
    waited for a second: about as many concurrent calls as the pool holds took
    every connection and each waited for the pool timeout. ``execute_tool_call``
    runs the handler in this block, so the rows are written after the handler
    has given its connection back, whether it returned, failed or was
    cancelled; the values (status, latency, workspace) are the ones fixed when
    the handler logged. Outside the block :func:`_log_tool_usage` writes at once.
    """
    pending = _DeferredToolUsage()
    token = _deferred_tool_usage.set(pending)
    try:
        yield
    finally:
        _deferred_tool_usage.reset(token)
        pending.closed = True
        if pending.rows:
            await _write_tool_usage_rows(pending.rows)


async def _write_tool_usage_rows(rows: list[_ToolUsageRow]) -> None:
    """Write usage rows (and their #1228 attribution rows) on one fresh session.

    Never raises: a failed row is logged and the next one still written.
    """
    from db.base import get_db
    from utils.usage_logger import log_usage

    try:
        # Its own session: log_usage() commits, and rolls back on a
        # foreign-key failure, neither of which may touch a handler's
        # transaction.
        async with aclosing(get_db()) as sessions:
            async for log_db in sessions:
                for row in rows:
                    try:
                        await _write_tool_usage_row(log_db, row, log_usage)
                    except Exception as e:
                        await log_db.rollback()
                        logger.warning(
                            "tool_usage_log_failed: tool=%s error=%s", row.tool_name, str(e)
                        )
                break
    except Exception as e:
        logger.warning(
            "tool_usage_log_failed: tool=%s error=%s",
            ",".join(row.tool_name for row in rows),
            str(e),
        )


async def _write_tool_usage_row(log_db: "AsyncSession", row: _ToolUsageRow, log_usage: Any) -> None:
    billable_row_written = await log_usage(
        db=log_db,
        user_id=row.user_id,
        endpoint=f"mcp:{row.tool_name}",
        method="MCP",
        status_code=row.status_code,
        response_time_ms=row.response_time_ms,
        context_id=row.context_id,
        workspace_id=row.workspace_id,
    )
    # #1228: attribution rows only make sense alongside the billable row —
    # log_usage swallows its own failure, and writing the secondaries without
    # the primary would count reads on the listed contexts while the
    # primary's read stays invisible.
    if billable_row_written and row.attributed_context_ids:
        from models.auth import ContextReadAttribution
        from utils.datetime import utcnow

        now = utcnow()
        for cid in row.attributed_context_ids:
            log_db.add(
                ContextReadAttribution(
                    user_id=row.user_id,
                    context_id=cid,
                    endpoint=f"mcp:{row.tool_name}",
                    created_at=now,
                )
            )
        await log_db.commit()


async def _log_tool_usage(
    db: "AsyncSession",
    user_id: str,
    tool_name: str,
    start_time: float,
    status_code: int,
    context_id: UUID | str | None = None,
    workspace_id: UUID | None = None,
    *,
    attributed_context_ids: list[UUID] | None = None,
) -> None:
    """Log tool usage metrics.

    Inside a tool call (:func:`deferred_tool_usage`, which ``execute_tool_call``
    opens) the row is queued and written after the handler has released its
    session (#3190); elsewhere it is written at once on a session of its own.
    ``db`` (the handler's session) is never written to.

    Args:
        db: The handler's database session (unused; kept for the call sites)
        user_id: User ID
        tool_name: Tool name
        start_time: Start time from time.time()
        status_code: HTTP-style status code (200=success, 500=error)
        context_id: Context ID (optional)
        workspace_id: Workspace ID (optional)
        attributed_context_ids: #1228 — ADDITIONAL contexts read by this
            call (cross-context recall lists several but bills one unit).
            Each gets a diagnostic row in context_read_attributions,
            structurally invisible to UsageStats row-count consumers
            (quota, workspace analytics); the memory-health retrieval
            grading merges them into per-context read counts.
    """
    # #3001: the row goes where the call was charged (the rate limit read the
    # same workspace), whatever the handler passes. Read now: the charge
    # workspace is reset when the call ends, before a deferred row is written.
    charged = charged_workspace(workspace_id)
    row = _ToolUsageRow(
        user_id=user_id,
        tool_name=tool_name,
        status_code=status_code,
        response_time_ms=int((time.time() - start_time) * 1000),
        context_id=str(context_id) if context_id else None,
        workspace_id=str(charged) if charged else None,
        attributed_context_ids=tuple(attributed_context_ids or ()),
    )
    pending = _deferred_tool_usage.get()
    if pending is not None and not pending.closed:
        pending.rows.append(row)
        return
    await _write_tool_usage_rows([row])


def lane_row(context: Any, count: int, start: float) -> dict[str, Any]:
    """The fields of a read lane's access-event row (#3165, §4.3).

    For :func:`services.memory_access_event_writer.emit_read_success`: the
    context's workspace and privacy, the number of items returned and the
    latency since ``start`` (``time.time()``). Read lanes return summaries,
    so the row holds a count, never ids.
    """
    return {
        "workspace_id": context.workspace_id,
        "context_id": context.id,
        "context_private": bool(context.is_private),
        "result_count": count,
        "latency_ms": int((time.time() - start) * 1000),
    }
