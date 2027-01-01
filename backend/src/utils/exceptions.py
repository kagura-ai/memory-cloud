"""Custom exceptions for Kagura Memory Cloud.

Exception hierarchy with error codes and HTTP status codes for API responses.

Based on: kagura-ai/src/kagura/exceptions.py
"""

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, ClassVar, Literal

from config.constants import (
    GATE_ALLOWLIST,
    GATE_CAPACITY,
    GATE_DEPLOYMENT,
    GATE_PLAN,
    GATE_QUOTA,
    GATE_WORKSPACE_SLOT,
    QUOTA_TYPES,
)
from utils.datetime import to_utc_iso


class MemoryCloudException(Exception):
    """Base exception for all Kagura Memory Cloud errors.

    Attributes:
        message: Human-readable error message
        status_code: HTTP status code for API responses
        error_code: Machine-readable error code (e.g., "AUTH-001")
        details: Additional context about the error
        log_level: The level the API's exception handler logs it at; a
            subclass that replaces a raw ``HTTPException`` keeps that
            handler's ``warning``; ``info`` for an expected refusal of client
            input that has a rate-limited warning of its own.
        logged: Set on an instance by a raiser that already wrote the
            request's log line; the API's exception handler then adds none.
    """

    log_level: ClassVar[Literal["error", "warning", "info"]] = "error"
    logged: bool = False

    def __init__(
        self,
        message: str,
        status_code: int = 500,
        error_code: str | None = None,
        **details: Any,
    ) -> None:
        """Initialize exception.

        Args:
            message: Error message
            status_code: HTTP status code
            error_code: Error code (e.g., "AUTH-001")
            **details: Additional context
        """
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.error_code = error_code or self.__class__.__name__
        self.details = details


# Authentication & Authorization Errors (4xx)


class AuthenticationError(MemoryCloudException):
    """Authentication failed (401)."""

    def __init__(
        self,
        message: str = "Authentication failed",
        *,
        status_code: int = 401,
        error_code: str = "AUTH-001",
        **details: Any,
    ) -> None:
        super().__init__(message, status_code=status_code, error_code=error_code, **details)


class InvalidCredentialsError(AuthenticationError):
    """Invalid credentials (401)."""

    def __init__(self, message: str = "Invalid credentials"):
        super().__init__(message, error_code="AUTH-002")


class TokenExpiredError(AuthenticationError):
    """Token expired (401)."""

    def __init__(self, message: str = "Token has expired"):
        super().__init__(message, error_code="AUTH-003")


class AuthorizationError(MemoryCloudException):
    """Authorization failed - insufficient permissions (403).

    ``reason`` is a private classification for structured logging — never
    serialized to clients. By CWE-639 design the response carries a uniform
    ``"Insufficient permissions"`` message; exposing the deny sub-reason
    (workspace_deleted / not_a_member / role_too_low / ...) would
    re-introduce the workspace-enumeration vector that this exception type
    is meant to close (#401 gate2 CSO finding).
    """

    def __init__(
        self,
        message: str = "Insufficient permissions",
        *,
        reason: str | None = None,
        **details: Any,
    ) -> None:
        super().__init__(message, status_code=403, error_code="AUTH-101", **details)
        self.reason = reason


class AdminProtectionError(MemoryCloudException):
    """System-admin invariant blocks this operation (403).

    Distinct from ``AuthorizationError``: the caller IS authorized to
    perform admin actions in general — the request is blocked by a
    per-invariant protection rule (initial-admin sanctity, last-admin
    existence) that exists to prevent the platform from being left
    without any administrator. Surfaces 403 because the caller cannot
    retry their way through it; the block is structural, not credential.

    Mirroring ``AuthorizationError``'s CWE-639 pattern, ``reason`` is a
    private classification (``"initial_admin"`` / ``"last_admin"``) for
    structured-log breadcrumbs only — kept off the response body so
    future ``**details`` kwargs cannot quietly create a leak path. The
    user-facing ``message`` already names the specific protection
    (admin governance is documented platform behavior), so the
    workspace-enumeration concern that motivated AuthorizationError's
    uniform message does not apply here.
    """

    def __init__(self, message: str, *, reason: str | None = None) -> None:
        super().__init__(message, status_code=403, error_code="ADMIN-001")
        self.reason = reason


# System-admin surface modes (#2767). ``SYSADMIN-*`` codes; ``ADMIN-*`` stays
# the admin-protection family above.


class SystemAdminNotConfiguredError(MemoryCloudException):
    """``SYSTEM_ADMIN_MODE=service`` without a service credential (503, fail-closed)."""

    def __init__(self) -> None:
        super().__init__(
            "The system-admin service credential is not configured on this server",
            status_code=503,
            error_code="SYSADMIN-001",
        )


class SystemAdminCredentialError(AuthenticationError):
    """Missing or wrong service credential in ``service`` mode (401).

    One message for a missing header, another scheme and a wrong value, so a
    caller learns nothing about which part failed.
    """

    def __init__(self) -> None:
        super().__init__(
            "A valid system-admin service credential is required",
            error_code="SYSADMIN-002",
        )
        self.response_headers = {"WWW-Authenticate": "Bearer"}


class ActingAdminGoneError(AuthenticationError):
    """The acting admin's account is gone (401, #3198).

    The admin passed ``require_admin`` before their account erasure (or
    deletion) committed; the write that would record them as its actor is
    refused (``services.erasure_write_guard.refuse_gone_actor``). The
    force-transfer routes answer it as ``WS-OWNER-003`` (#3176), every other
    admin write as ``SYSADMIN-005``.
    """

    def __init__(self, *, error_code: str = "SYSADMIN-005") -> None:
        super().__init__("The acting admin account no longer exists", error_code=error_code)


class OperatorPrincipalNotSupportedError(MemoryCloudException):
    """A service operator called a route that acts on the caller's own account (403)."""

    def __init__(
        self,
        message: str = (
            "This route acts on the calling admin's own account; a service operator has none"
        ),
    ) -> None:
        super().__init__(message, status_code=403, error_code="SYSADMIN-004")


class APIKeyError(MemoryCloudException):
    """API key related error (401)."""

    def __init__(
        self,
        message: str = "Invalid or missing API key",
        *,
        status_code: int = 401,
        error_code: str = "AUTH-201",
        **details: Any,
    ) -> None:
        super().__init__(message, status_code=status_code, error_code=error_code, **details)


class APIKeyRevokedError(APIKeyError):
    """API key has been revoked (401)."""

    def __init__(self) -> None:
        super().__init__("API key has been revoked", error_code="AUTH-202")


class APIKeyExpiredError(APIKeyError):
    """API key has expired (401)."""

    def __init__(self) -> None:
        super().__init__("API key has expired", error_code="AUTH-203")


class ConnectorKeyScopeError(MemoryCloudException):
    """A connector key used where a connector key is not accepted (403, #2929).

    A connector key authenticates the MCP tools a connector worker uses and no
    REST route (``auth.connector_key_scope``). The body names no route or tool
    list.
    """

    log_level = "warning"

    def __init__(self, message: str = "This credential is not accepted on this route") -> None:
        super().__init__(message, status_code=403, error_code="AUTH-204")


# Resource Errors (4xx)


class NotFoundException(MemoryCloudException):
    """Resource not found (404)."""

    def __init__(self, resource: str, resource_id: str | None = None):
        message = f"{resource} not found"
        if resource_id:
            message += f": {resource_id}"
        super().__init__(message, status_code=404, error_code="RES-001")


class MemoryGoneError(MemoryCloudException):
    """Resource existed but was soft-deleted (410 Gone).

    Distinct from NotFoundException so clients can stop retrying instead of
    interpreting 404 as "maybe transient". Used by Issue #439's PATCH path
    when the target memory has ``deleted_at IS NOT NULL``.
    """

    def __init__(self, resource: str, resource_id: str | None = None):
        message = f"{resource} has been deleted"
        if resource_id:
            message += f": {resource_id}"
        super().__init__(message, status_code=410, error_code="RES-003")


class CursorInvalidError(MemoryCloudException):
    """An export cursor that is not one this server issued (400, #2678)."""

    def __init__(self, message: str = "The cursor is not valid.") -> None:
        super().__init__(message, status_code=400, error_code="cursor_invalid")


class CursorExpiredError(MemoryCloudException):
    """An export cursor older than the retention purge mark (410 Gone, #2678).

    Rows at or before the cursor may have been purged, so continuing from it
    could skip events silently. ``details.oldest_cursor`` is where a client
    restarts, knowing there is a hole.
    """

    def __init__(self, oldest_cursor: str) -> None:
        super().__init__(
            "The cursor is older than the retained events; restart from oldest_cursor.",
            status_code=410,
            error_code="cursor_expired",
            oldest_cursor=oldest_cursor,
        )


class CursorAheadError(CursorExpiredError):
    """An export cursor ahead of this server (410 Gone, ``cursor_expired``, #3060).

    The database went back to an earlier state (a restore) after the cursor
    was issued: continuing from it could skip the events written since.
    ``details.oldest_cursor`` is where a client restarts; the events it then
    receives again carry the same ``event_id``.
    """

    # A client may retry with the same cursor: the reader logs one
    # rate-limited ``public_mcp_usage_cursor_ahead`` warning, so the handler
    # adds no warning per request.
    log_level = "info"

    def __init__(self, oldest_cursor: str) -> None:
        MemoryCloudException.__init__(
            self,
            "The cursor is ahead of this server; restart from oldest_cursor.",
            status_code=410,
            error_code="cursor_expired",
            oldest_cursor=oldest_cursor,
        )


# RES-004 is reserved for the deprecated /api/v1/attachments/* surface (Issue #555).
# Emitted directly as a JSONResponse from api/routes/attachments.py so the response
# can carry RFC 8594 Sunset/Deprecation/Link headers — which the global
# MemoryCloudException handler does not propagate. No exception subclass is defined
# here because nothing raises it; the route returns the response inline.


class ConflictError(MemoryCloudException):
    """Resource conflict (409)."""

    def __init__(self, message: str = "Resource conflict", **details: Any):
        super().__init__(message, status_code=409, error_code="RES-002", **details)


# Seconds a client waits before it sends a refused request again (#3075).
LOCK_BUSY_RETRY_AFTER_SECONDS = 1


class LockBusyError(ConflictError):
    """A row lock taken without waiting was held by another transaction (409, ``RES-002``).

    Nothing about the data is wrong: the same request succeeds once that
    transaction ends. The status, code and body are those of the plain
    ``ConflictError`` it replaces; the answer also carries ``Retry-After``
    (#3075), which tells this refusal apart from a real conflict where the
    body is only the code.
    """

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.response_headers = {"Retry-After": str(LOCK_BUSY_RETRY_AFTER_SECONDS)}


class SyncLockBusyError(LockBusyError):
    """A synchronization lock taken without waiting is held elsewhere (409, ``RES-002``).

    The same status, code and body as the plain ``ConflictError`` the
    synchronization locks raised before, so an HTTP caller sees no difference
    but the ``Retry-After`` header of every :class:`LockBusyError`.
    It says nothing about the data: the same work succeeds once the other
    transaction ends. The resource indexer therefore stops its batch before
    the event and runs it again later instead of recording it as failed (#2904).
    """

    def __init__(self, message: str = "Synchronization state is changing; retry") -> None:
        super().__init__(message)


class DuplicateFileError(ConflictError):
    """The workspace already holds an active file with this sha256 (409, ``RES-002``).

    Raised by ``FileStorageService.reserve_upload`` on the per-workspace dedup
    conflict. ``existing`` is the conflicting ``FileObject`` row, or ``None``
    when the caller may not learn about it or may not reuse it: #1136 discloses
    only a row bound to the SAME context as the upload (both unbound counts as
    the same), and only an ``uploaded`` row is reusable — a ``reserved`` row
    has no stored bytes yet.

    ``existing_file`` is that row in the files API's JSON shape, filled in by
    ``POST /files/reserve`` (#1693). The global handler sends it as a TOP-LEVEL
    ``existing_file`` key beside ``error`` / ``message`` / ``details`` — where
    the released SDKs read a dedup hit — and ``details`` stays empty, so no
    other 409 body changes. ``existing`` itself is never serialized.
    """

    def __init__(self, message: str, *, existing: Any | None = None) -> None:
        super().__init__(message)
        self.existing = existing
        self.existing_file: dict[str, Any] | None = None


class VersionConflictError(ConflictError):
    """``expected_version`` no longer matches the memory's version (409, #2043).

    Raised by an in-place update / PATCH carrying ``expected_version`` when
    another edit landed first; nothing was written. ``details`` carries the
    ``reason`` discriminator (the beta-invite / connector convention) and the
    current version, so a client can re-read and resend.
    """

    def __init__(self, *, memory_id: Any, expected_version: int, current_version: int) -> None:
        super().__init__(
            f"Memory {memory_id} is at version {current_version}, not the expected "
            f"version {expected_version}. Read it again and resend with its current version.",
            reason="version_conflict",
            expected_version=expected_version,
            current_version=current_version,
        )
        self.memory_id = memory_id
        self.expected_version = expected_version
        self.current_version = current_version


class IdempotencyKeyReusedError(ConflictError):
    """The key of a combined write or an append belongs to a different request (409, #3345).

    ``remember`` with ``observations`` and ``append_memory`` (#3416) are retried with
    the same key and the same request; the same key with another payload writes nothing.
    ``details.reason`` is ``idempotency_key_reused``.
    """

    REASON = "idempotency_key_reused"

    def __init__(self) -> None:
        super().__init__(
            "idempotency_key was already used with a different request. Nothing was "
            "written; send a new key for a new memory.",
            reason=self.REASON,
        )


class SupersedeEdgeConflictError(ConflictError):
    """Accepting a supersede suggestion met a different declared edge (409, #2308).

    ``update_memory(accept_supersede_candidate=true)`` writes the ``supersedes``
    edge through ``create_declared_edge``, whose duplicate contract (#1321)
    refuses to retype a declared link on the same pair. Nothing was written;
    ``existing`` is the serialized declared edge, as ``create_edge``'s
    ``edge_exists`` reply carries it. #2600: the REST PATCH accept answers it
    through the global handler, so ``details`` carries it as
    ``existing_edge``, the key ``POST /graph/edges``'s 409 uses.
    """

    def __init__(self, *, source_id: Any, target_id: Any, existing: dict[str, Any] | None) -> None:
        super().__init__(
            f"A declared edge already links {source_id} to {target_id} with different "
            "values, so the suggestion was not accepted. Keep that edge and dismiss the "
            "suggestion, or replace the edge with create_edge(overwrite=true).",
            reason="edge_exists",
            existing_edge=existing,
        )
        self.existing = existing


# ``SupersedeTargetError.reason`` values (#3210).
SUPERSEDE_TARGET_SUPERSEDED = "target_superseded"
SUPERSEDE_TARGET_BUSY = "supersede_target_busy"


class SupersedeTargetError(ConflictError):
    """Accepting a supersede suggestion whose target is already replaced (409, #3210).

    ``details.reason`` is ``target_superseded``: another live memory already
    supersedes the suggestion's target, and a second superseder would leave
    two current versions of one fact. ``details.target_superseded_by`` names
    the current memory (the head of the chain) when the caller may see it;
    when that head is the carrier itself (target <- B <- carrier), it is left
    out and ``details.already_current`` is true instead: the carrier already
    replaces the target through later links, so the suggestion can be
    dismissed. Or ``supersede_target_busy``: another transaction holds the target (a
    concurrent accept, an edit, a Sleep run); the answer carries
    ``Retry-After`` and the same request may be sent again. Nothing was
    written either way.
    """

    def __init__(
        self,
        *,
        reason: str,
        target_superseded_by: Any | None = None,
        already_current: bool = False,
    ) -> None:
        if reason == SUPERSEDE_TARGET_BUSY:
            message = (
                "The suggested memory is being changed by another request, so the "
                "suggestion was not accepted; send the same request again."
            )
        elif already_current:
            message = (
                "This memory already replaces the suggested memory through later links, "
                "so accepting would add nothing; the suggestion was not accepted and can "
                "be dismissed."
            )
        elif target_superseded_by is not None:
            message = (
                f"The suggested memory is already replaced by {target_superseded_by}, so "
                "accepting would leave two current versions; the suggestion was not accepted."
            )
        else:
            message = (
                "The suggested memory is already replaced by a memory you cannot see, so "
                "accepting would leave two current versions; the suggestion was not accepted."
            )
        details: dict[str, Any] = {"reason": reason}
        if already_current:
            details["already_current"] = True
        elif target_superseded_by is not None:
            details["target_superseded_by"] = str(target_superseded_by)
        super().__init__(message, **details)
        self.reason = reason
        self.target_superseded_by = None if already_current else target_superseded_by
        self.already_current = already_current
        if reason == SUPERSEDE_TARGET_BUSY:
            self.response_headers = {"Retry-After": str(LOCK_BUSY_RETRY_AFTER_SECONDS)}


class ContextNotInAccessListError(ConflictError):
    """A context member add for a member whose context access list misses the context (409, #2327).

    Such a row would grant nothing (``check_context_access`` refuses a context
    outside the list) and stay hidden from the context member list. Nothing
    was written. ``details.reason`` is the discriminator the web UI keys on to
    ask the operator whether to add the context to the member's list; the
    request is then resent with ``extend_access_list=true``.
    """

    def __init__(self, *, user_id: str, context_id: Any) -> None:
        super().__init__(
            "This member's context access list does not include this context, so a "
            "context role would give them nothing. A workspace owner or admin can add "
            "it to the list by resending with extend_access_list=true, or edit the "
            "member's context access first.",
            reason="context_not_in_access_list",
            user_id=user_id,
            context_id=str(context_id),
        )


# Platform team already connected (#1753)
#
# Both stay ``RES-002`` / 409 — the code a client already sees for this
# refusal — and gain a stable ``details.reason`` discriminator (the
# beta-invite convention), so the web UI can explain the conflict in the
# reader's language instead of echoing the English message.


class ConnectorTeamConnectedHereError(ConflictError):
    """The platform team is already connected in the CALLER's workspace (409).

    The caller can list that connector anyway, so the refusal names it
    (``connector_id``, ``display_name``) and the UI can point at its editor.
    """

    def __init__(self, *, connector_type: str, connector_id: Any, display_name: str | None) -> None:
        name = f" '{display_name}'" if display_name else ""
        super().__init__(
            f"This {connector_type} team is already connected in this workspace by "
            f"connector{name}. Edit that connector instead.",
            reason="connector_team_connected_here",
            connector_id=str(connector_id),
            display_name=display_name,
        )


class ConnectorTeamConnectedElsewhereError(ConflictError):
    """The platform team is already connected to ANOTHER workspace (409).

    Carries nothing about the other tenant — no connector or workspace id, no
    name, no owner — and does not echo the team id: the conflict itself is
    the only thing disclosed.
    """

    def __init__(self, *, connector_type: str) -> None:
        super().__init__(
            f"This {connector_type} team is already connected to another workspace. "
            "A team can be connected to one workspace only.",
            reason="connector_team_connected_elsewhere",
        )


class ConfigReadOnlyError(MemoryCloudException):
    """A write to the environment console was refused (409).

    Issue #1580: every key served by ``GET /config`` is env-backed and nothing
    reads ``config_overrides`` at runtime, so ``PUT /config/{key}`` and
    ``POST /config/batch`` refuse instead of storing a value that changes no
    behaviour. ``CFG-002`` is the stable code clients route on;
    ``details.keys`` lists the refused keys.
    """

    def __init__(self, keys: list[str]) -> None:
        super().__init__(
            "Configuration is read-only: values are set via environment "
            "variables and applied on restart/redeploy.",
            status_code=409,
            error_code="CFG-002",
            keys=keys,
        )


class ConnectorScopeError(MemoryCloudException):
    """The connector's Slack bot token lacks a scope required for this call (409).

    Issue #1391: ``GET /workspace-connectors/{id}/channels`` proxies Slack's
    ``conversations.list`` to back the settings channel picker. Legacy installs
    (or manual binds of older apps) whose bot token predates the
    ``channels:read`` scope get Slack's ``missing_scope`` error; the endpoint
    maps it to this structured 409 so the picker degrades to manual-ID entry
    instead of surfacing a raw 5xx. ``CONNECTOR-SCOPE`` is the stable code the
    frontend routes on. It is also used when the connector carries no bot token
    at all (never OAuth-installed / token cleared) — the client fallback is the
    same manual-entry lane, so a single signal keeps that contract simple.
    """

    def __init__(
        self,
        message: str = ("The connector's Slack token is missing a required scope (channels:read)."),
    ) -> None:
        super().__init__(message, status_code=409, error_code="CONNECTOR-SCOPE")


class ExportTooLargeError(MemoryCloudException):
    """Context has more memories than a single export can return (413).

    Issue #950: the context-portability export returns one JSON body with no
    pagination. A hard cap (``memory_count`` echoed in ``details``) is the
    zero-cost safety valve that keeps the endpoint's contract stable while a
    streaming / paginated variant — or workspace-wide export — is deferred to
    a follow-up. 413 (not 400/422): the request is well-formed; the *result*
    is too large to serve in this shape.
    """

    def __init__(self, memory_count: int, limit: int) -> None:
        super().__init__(
            f"Context has {memory_count} memories, exceeding the single-export "
            f"limit of {limit}. A paginated / workspace export is a planned follow-up.",
            status_code=413,
            error_code="EXPORT-001",
            memory_count=memory_count,
            limit=limit,
        )


class ValidationError(MemoryCloudException):
    """Validation error (422)."""

    def __init__(self, message: str, field: str | None = None, **details: Any):
        super().__init__(message, status_code=422, error_code="VAL-001", field=field, **details)


class BadRequestError(MemoryCloudException):
    """Request violates a state precondition (400).

    Generic 400 for service-layer state-precondition failures (e.g.
    "user is already an admin", "user is not an admin"). Each call site
    supplies a use-case-specific message and overrides ``error_code`` so
    SDK consumers can route on a stable identifier rather than parsing
    the free-form message.

    Distinct from ``ValidationError`` (422): this is a state mismatch
    against the *current* server-side state, not a shape/format failure
    in the request body. The request is well-formed; the world is not in
    the state the caller assumed.
    """

    def __init__(
        self,
        message: str,
        *,
        error_code: str = "REQ-001",
        **details: Any,
    ) -> None:
        super().__init__(message, status_code=400, error_code=error_code, **details)


# System-admin surface modes (#2767), SYSADMIN-003; the others sit after
# AdminProtectionError.
class OperatorEmailInvalidError(BadRequestError):
    """``X-Operator-Email`` missing, repeated or malformed (400). Never echoes the value."""

    def __init__(self) -> None:
        super().__init__(
            "Exactly one valid X-Operator-Email header is required",
            error_code="SYSADMIN-003",
        )


class WorkerAppNotFoundError(MemoryCloudException):
    """The app-qualified worker selector is unknown (404)."""

    def __init__(self, app_key: str) -> None:
        super().__init__(
            "Worker app identity not found",
            status_code=404,
            error_code="WORKER-APP-001",
            app_key=app_key,
        )


class WorkerAppDisabledError(MemoryCloudException):
    """The app identity is explicitly disabled and must be evicted (410)."""

    def __init__(self, app_key: str) -> None:
        super().__init__(
            "Worker app identity is disabled",
            status_code=410,
            error_code="WORKER-APP-002",
            app_key=app_key,
        )


class WorkerAppNotReadyError(MemoryCloudException):
    """The app identity exists but lacks active verification material (409)."""

    def __init__(self, app_key: str) -> None:
        super().__init__(
            "Worker app identity is not ready",
            status_code=409,
            error_code="WORKER-APP-003",
            app_key=app_key,
        )


class WorkerConnectorNotReadyError(MemoryCloudException):
    """No complete connector config exists for an app-qualified team (404)."""

    def __init__(self) -> None:
        super().__init__(
            "No ready connector for this team",
            status_code=404,
            error_code="WORKER-CONNECTOR-001",
        )


class WorkerAppOperationError(MemoryCloudException):
    """An app-identity lifecycle write failed without exposing secret context."""

    def __init__(self, operation: str) -> None:
        super().__init__(
            f"Failed to {operation} worker app identity",
            status_code=500,
            error_code="WORKER-APP-004",
        )


class UnsupportedMediaTypeError(MemoryCloudException):
    """Content-Type not in the platform allow-list (415).

    Issue #553: returned by ``FileStorageService.reserve_upload`` when the
    declared ``content_type`` is not in the platform allow-list. The
    comparison normalizes the declared value before lookup: RFC 7231
    parameters are stripped (``text/plain; charset=utf-8`` → ``text/plain``)
    and the bare type/subtype is lowercased (RFC 6838). So this 415 fires
    only after shape validation passes — malformed input (control chars,
    non type/subtype shape) is reported as ``ValidationError`` (422),
    preserving the policy-vs-shape semantic split.

    Distinct from ``ValidationError`` so REST callers receive HTTP 415
    (semantically correct for "I refuse to process this content_type")
    instead of the generic 422 used for shape/format failures, and so MCP
    callers see a dedicated ``unsupported_media_type`` vocab.

    The error_code uses the dedicated ``MEDIA-`` namespace rather than
    ``VAL-`` — this is a capability/policy rejection, not a shape/format
    failure, and SDKs that route on ``error_code`` should not have to
    distinguish 415 from 422 inside the same prefix.

    The ``allowed`` list is included in ``details`` so SDKs and UIs can
    render a precise rejection message without a separate API call.
    """

    def __init__(
        self,
        content_type: str,
        allowed: set[str] | list[str],
        inferred_content_type: str | None = None,
    ) -> None:
        # Issue #961: when ``inferred_content_type`` is supplied, the rejection
        # is an extension/declared-MIME *mismatch* (the declared value passed
        # the allow-list, but the filename extension implies a different — and
        # possibly disallowed — type, e.g. an .svg declared text/plain). Echo
        # both values so the caller sees why. When omitted, behaviour is
        # unchanged: a plain allow-list rejection of the declared type.
        details: dict[str, object] = {
            "content_type": content_type,
            "allowed": sorted(allowed),
        }
        if inferred_content_type is not None:
            message = (
                f"Content type '{content_type}' does not match the filename "
                f"extension (which implies '{inferred_content_type}')"
            )
            details["inferred_content_type"] = inferred_content_type
        else:
            message = f"Content type '{content_type}' not allowed"
        super().__init__(
            message,
            status_code=415,
            error_code="MEDIA-001",
            **details,
        )


class FileScanPendingError(MemoryCloudException):
    """The file has not been scanned for malware yet (409 ``SCAN-001``, #565).

    Raised for a download URL while scanning is on and the file's scan is
    still pending. ``Retry-After: 30``: the same request succeeds once the
    scan says clean. Raised only after the access checks, so a caller who
    cannot read the file still gets the uniform 404.
    """

    log_level = "warning"

    def __init__(self, file_id: str) -> None:
        super().__init__(
            "This file is still being checked for malware. Try again shortly.",
            status_code=409,
            error_code="SCAN-001",
            file_id=file_id,
            scan_status="pending",
        )
        self.response_headers = {"Retry-After": "30"}


class FileBlockedError(MemoryCloudException):
    """The malware scan blocked the file; it is not downloadable (409 ``SCAN-002``, #565).

    ``scan_status`` is ``infected`` (a finding) or ``error`` (the scanner could
    not check the file). The finding's name is never part of the response.
    """

    log_level = "warning"

    def __init__(self, file_id: str, scan_status: str) -> None:
        super().__init__(
            "This file cannot be downloaded: the malware scan blocked it.",
            status_code=409,
            error_code="SCAN-002",
            file_id=file_id,
            scan_status=scan_status,
        )


# Service notices over MCP (Issue #2762). Expected refusals: logged as warnings.
# No message or detail ever carries the notice text.


class McpNoticeTextRejectedError(MemoryCloudException):
    """The notice text breaks a rule of the sanitiser (422 ``MCPNOTICE-001``).

    ``details.reason``: ``empty``, ``too_long``, ``too_many_bytes``,
    ``control_or_format_char``, ``invisible_char``, ``markup_char`` or ``link``.
    """

    log_level = "warning"

    def __init__(self, reason: str) -> None:
        super().__init__(
            "The notice text is not accepted: it must be one line of plain text "
            "with no links, markup or hidden characters, 1-300 characters.",
            status_code=422,
            error_code="MCPNOTICE-001",
            reason=reason,
        )


class McpNoticeWindowInvalidError(MemoryCloudException):
    """The notice's ``starts_at`` / ``expires_at`` are refused (422 ``MCPNOTICE-002``).

    ``details.reason``: ``ends_before_start``, ``already_expired``,
    ``too_long`` (more than the maximum days), ``starts_too_far_ahead`` or
    ``starts_in_the_past``.
    """

    log_level = "warning"

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message, status_code=422, error_code="MCPNOTICE-002", reason=reason)


class McpNoticeActiveLimitError(MemoryCloudException):
    """Too many notices are live or scheduled (409 ``MCPNOTICE-003``)."""

    log_level = "warning"

    def __init__(self, limit: int) -> None:
        super().__init__(
            f"At most {limit} notices can be active or scheduled at a time. "
            "Withdraw one or wait until one expires.",
            status_code=409,
            error_code="MCPNOTICE-003",
            limit=limit,
        )


class McpNoticeNotFoundError(MemoryCloudException):
    """No notice has this id (404 ``MCPNOTICE-004``)."""

    log_level = "warning"

    def __init__(self) -> None:
        super().__init__("Notice not found.", status_code=404, error_code="MCPNOTICE-004")


class McpNoticesNotOfferedError(MemoryCloudException):
    """Turning notices on while the deployment does not offer them (409 ``MCPNOTICE-005``)."""

    log_level = "warning"

    def __init__(self) -> None:
        super().__init__(
            "Service notices in AI tools are not offered on this deployment.",
            status_code=409,
            error_code="MCPNOTICE-005",
        )


class McpNoticeWordingStaleError(MemoryCloudException):
    """Turning notices on with a wording version other than the current one (409 ``MCPNOTICE-006``)."""

    log_level = "warning"

    def __init__(self) -> None:
        super().__init__(
            "The wording of this setting has changed since the page was loaded. "
            "Reload to see the current wording.",
            status_code=409,
            error_code="MCPNOTICE-006",
        )


class McpNoticeDailyLimitError(MemoryCloudException):
    """Too many notices were created in the last 24 hours (409 ``MCPNOTICE-007``).

    Withdrawn notices count: withdrawing does not free this budget.
    """

    log_level = "warning"

    def __init__(self, limit: int) -> None:
        super().__init__(
            f"At most {limit} notices can be created in 24 hours, withdrawn ones included.",
            status_code=409,
            error_code="MCPNOTICE-007",
            limit=limit,
        )


class AnnouncementEmailsNotOfferedError(MemoryCloudException):
    """The one-time prompt's ``yes`` while the deployment does not offer
    announcement emails (409 ``ANNOUNCE-001``, #3264)."""

    log_level = "warning"

    def __init__(self) -> None:
        super().__init__(
            "Announcement emails are not offered on this deployment.",
            status_code=409,
            error_code="ANNOUNCE-001",
        )


class AnnouncementEmailsWordingStaleError(MemoryCloudException):
    """The one-time prompt's ``yes`` with a wording version other than the
    current one (409 ``ANNOUNCE-002``, #3264); reload to see the current wording."""

    log_level = "warning"

    def __init__(self) -> None:
        super().__init__(
            "The announcement email wording has changed since this page was loaded. "
            "Reload to see the current wording.",
            status_code=409,
            error_code="ANNOUNCE-002",
        )


class DailyLimitResetRefusedError(MemoryCloudException):
    """A daily creation limit reset cannot be used now (409 ``RESET-001``, #3260).

    ``details.reason``: ``not_offered`` (no resets for this workspace: the
    deployment does not offer them, not on its plan, or not in a workspace of a
    host profile), ``window_ended`` (the days after the workspace owner's
    account was created during which they can be used are over), ``none_left``
    (the owner has used all of them, across every workspace they own or have
    owned), ``not_at_limit`` (today's count
    has not reached today's allowance, so a reset would add nothing yet) or
    ``over_limit`` (today's count is more than one amount above today's
    allowance, so a reset would add nothing usable today) or
    ``memory_limit_reached`` (the workspace is at its total memory limit,
    which refuses every write first).
    """

    log_level = "info"

    _MESSAGES: ClassVar[dict[str, str]] = {
        "not_offered": "This workspace has no daily limit resets.",
        "window_ended": (
            "The period in which the workspace owner could use daily limit resets has ended."
        ),
        "none_left": "The workspace owner has used all of their daily limit resets.",
        "not_at_limit": (
            "Today's creations have not reached the daily limit yet. "
            "A reset can be used once the limit is reached."
        ),
        "over_limit": (
            "Today's creations are more than one reset above the daily limit, "
            "so a reset would not help today."
        ),
        "memory_limit_reached": (
            "The workspace is at its total memory limit, so a reset would not help. "
            "Delete memories first."
        ),
    }

    def __init__(self, reason: str, **details: Any) -> None:
        super().__init__(
            self._MESSAGES[reason],
            status_code=409,
            error_code="RESET-001",
            reason=reason,
            **details,
        )


# Workspace Slot Bonus Errors (Issue #676 — admin slot bonus UI)


class InsufficientReasonError(MemoryCloudException):
    """Admin tried to shrink workspace_slot_bonus past current owned_count without a reason (400).

    The PATCH /admin/users/{id}/workspace_slot_bonus endpoint requires a non-empty
    ``reason`` only when the operation would create an over-cap state
    (``new_cap < current_owned``). Other deltas (any non-negative delta, or a
    negative delta that still leaves the user at-or-under-cap) accept ``None``.
    The constraint is mirrored in the frontend modal so the admin is informed
    before submit.

    Distinct from ``ValidationError`` (422): the request body is well-formed —
    ``reason: null`` is a valid shape. The 400 fires because the *combination*
    of (delta, current_owned, current_bonus) makes the missing reason a
    business-rule violation.
    """

    def __init__(self) -> None:
        super().__init__(
            "Reason required: this change reduces the cap below the user's current owned count.",
            status_code=400,
            error_code="BONUS-001",
        )


class BonusBelowZeroError(MemoryCloudException):
    """Resulting workspace_slot_bonus would be negative (400).

    Defense-in-depth: the DB ``workspace_slot_bonus_nonneg`` CHECK constraint
    will also reject this at commit time, but doing so surfaces a generic
    IntegrityError to the client instead of a structured 400 with this
    error_code. The app-level guard runs before the UPDATE so SDK consumers
    can route on ``BONUS-002``.
    """

    def __init__(self, *, current: int, delta: int) -> None:
        super().__init__(
            f"Bonus cannot go below zero (current={current}, delta={delta}).",
            status_code=400,
            error_code="BONUS-002",
            current=current,
            delta=delta,
        )


class ReferralError(MemoryCloudException):
    """Base for referral-redemption refusals (#1470).

    Every subclass is a 400 with a distinct ``REFERRAL-*`` code so SDK
    consumers and the web UI can route on the reason without string-matching
    the message. All of them describe a *business-rule* refusal on a
    well-formed request, which is why they are 400 rather than 422.

    Deliberately uniform and vague about the referrer: none of these messages
    reveal whether a submitted code exists, who owns it, or how many slots it
    has left. A farmer probing codes learns nothing beyond "not usable".

    That uniformity has to hold for the ``error_code`` too, not just the message
    — a distinct code IS an oracle. So every refusal whose reachability depends
    on the SUBMITTED CODE (unknown code, exhausted referrer) goes out as
    ``REFERRAL-001``; only refusals about the CALLER'S OWN state
    (``REFERRAL-002`` self-referral, ``-003`` already redeemed, ``-004`` window
    closed) get a distinguishing code, and ``ReferralService.redeem`` checks
    those before it ever looks the code up so their reachability leaks nothing
    either. The precise reason is kept in the structured log.
    """

    def __init__(self, message: str, *, error_code: str, **details: Any) -> None:
        super().__init__(message, status_code=400, error_code=error_code, **details)


class ReferralCodeInvalidError(ReferralError):
    """The submitted referral code does not resolve to a usable referrer (400)."""

    def __init__(self) -> None:
        super().__init__(
            "This referral code is not valid.",
            error_code="REFERRAL-001",
        )


class ReferralSelfError(ReferralError):
    """A user submitted their own referral code (400).

    Also enforced by the ``ck_referral_grants_not_self`` CHECK; this app-level
    guard exists so the caller gets a routable code instead of a generic
    IntegrityError.
    """

    def __init__(self) -> None:
        super().__init__(
            "You cannot redeem your own referral code.",
            error_code="REFERRAL-002",
        )


class ReferralAlreadyRedeemedError(ReferralError):
    """This user has already been referred (400).

    ``ReferralService.redeem`` checks it before the code is looked up. The
    authoritative guard is ``uq_referral_grants_referred_user``; a concurrent
    double-submit surfaces here via the zero-row ``ON CONFLICT DO NOTHING``
    result rather than as a 500.
    """

    def __init__(self) -> None:
        super().__init__(
            "You have already redeemed a referral code.",
            error_code="REFERRAL-003",
        )


class ReferralWindowClosedError(ReferralError):
    """The account is too old to redeem a referral code (400)."""

    def __init__(self, *, window_hours: int) -> None:
        super().__init__(
            f"Referral codes can only be redeemed within {window_hours} hours of signup.",
            error_code="REFERRAL-004",
            window_hours=window_hours,
        )


class ReferralCapReachedError(ReferralError):
    """The referrer has used every referral slot they have (400).

    Emits ``REFERRAL-001`` — byte-identical to ``ReferralCodeInvalidError`` on
    the wire, message AND code. A dedicated ``REFERRAL-005`` would tell a prober
    "this code exists but is exhausted", which is exactly the code-enumeration
    signal the uniform messages were meant to deny. The class stays distinct so
    the server can log (and test) the real reason.
    """

    def __init__(self) -> None:
        super().__init__(
            "This referral code is not valid.",
            error_code="REFERRAL-001",
        )


# Closed-beta invite links (#1581)
#
# ``error`` follows the REST-wide ``NAMESPACE-NNN`` convention (``BETA-INVITE-``,
# multi-word like ``WORKER-APP-``). The snake_case names the #1581 issue uses for
# the two 409s (``quota_exceeded`` / ``already_redeemed``) stay on the wire as
# ``details.reason`` — a stable discriminator that does not depend on the number.
# #1595 adds the third (``already_revoked``), emitted by reissue only.


class BetaInviteQuotaExceededError(MemoryCloudException):
    """The user already holds as many invite links as the deployment allows (409)."""

    def __init__(self, *, quota: int) -> None:
        super().__init__(
            "You have used all of your invites.",
            status_code=409,
            error_code="BETA-INVITE-001",
            reason="quota_exceeded",
            quota=quota,
        )


class BetaInviteAlreadyRedeemedError(MemoryCloudException):
    """A redeemed invite link cannot be revoked or reissued (409)."""

    def __init__(
        self, message: str = "This invite has already been used and cannot be revoked."
    ) -> None:
        super().__init__(
            message,
            status_code=409,
            error_code="BETA-INVITE-002",
            reason="already_redeemed",
        )


class BetaInviteAlreadyRevokedError(MemoryCloudException):
    """A revoked invite link cannot be reissued (409, #1595).

    ``DELETE`` stays idempotent on a revoked invite; reissue must not be — a
    double-click that answered 201 twice would mint two links for one intent.
    """

    def __init__(self) -> None:
        super().__init__(
            "This invite has already been revoked and cannot be reissued.",
            status_code=409,
            error_code="BETA-INVITE-003",
            reason="already_revoked",
        )


class BetaInviteGoneError(MemoryCloudException):
    """The invite link existed but can no longer be used — expired or redeemed (410).

    One message for both reasons: the preview endpoint is public, and whether a
    link was used is the inviter's business, not the holder's.
    """

    def __init__(self) -> None:
        super().__init__(
            "This invite link is no longer valid.",
            status_code=410,
            error_code="RES-003",
        )


# Rate Limiting & Quota Errors (429)


class RateLimitError(MemoryCloudException):
    """Rate limit exceeded (429).

    ``reason`` (optional) names which limit refused, for a client that has
    more than one (#3035: the REST public search's ``anonymous_limit``,
    ``pre_auth_limit``, ``key_limit``, ``key_not_provisioned``); it is in
    ``details`` only when given.

    ``response_headers``: set by a raiser that sends headers with the body.
    """

    response_headers: dict[str, str] | None = None

    def __init__(
        self,
        message: str = "Rate limit exceeded",
        retry_after: int | None = None,
        *,
        reason: str | None = None,
    ):
        extra: dict[str, Any] = {} if reason is None else {"reason": reason}
        super().__init__(
            message, status_code=429, error_code="RATE-001", retry_after=retry_after, **extra
        )

    @property
    def retry_after(self) -> int | None:
        """Seconds the client should wait before retrying, if known."""
        retry = self.details.get("retry_after")
        return int(retry) if retry is not None else None


class PublicUsageBudgetExhaustedError(MemoryCloudException):
    """An anonymous public search met the workspace's exhausted usage budget (429).

    #2805: no count, limit, plan, workspace or absolute time — the caller is
    anonymous. ``retry_after`` is the capped hint (60–3600 seconds).
    """

    log_level = "warning"

    def __init__(self, retry_after: int) -> None:
        super().__init__(
            "This public endpoint has used its call allowance for the current period. "
            "Try again later.",
            status_code=429,
            error_code="usage_budget_exhausted",
            retry_after=retry_after,
        )
        self.response_headers = {"Retry-After": str(retry_after)}


class PublicUsageBudgetUnavailableError(MemoryCloudException):
    """The public usage budget could not be charged, so the search is refused (503).

    #2805: fail closed — a store failure or an unreadable per-minute bucket on
    the charged path never serves the request uncounted.
    """

    log_level = "warning"

    def __init__(self) -> None:
        super().__init__(
            "The data is briefly unavailable. Try again shortly.",
            status_code=503,
            error_code="temporarily_unavailable",
        )
        self.response_headers = {"Retry-After": "60"}


class QuotaExceededError(MemoryCloudException):
    """Quota exceeded (429 by default).

    A TYPED instance — one whose ``quota_type`` is in the frozen
    ``QUOTA_TYPES`` vocabulary — stamps ``details.gate = "quota"`` (#1644) so
    a client can tell a cap from a plan refusal without matching on prose.
    Callers add the canonical ``current`` / ``limit`` counts through
    ``config.plan_tiers.quota_gate_details``; the per-site legacy count names
    stay beside them, never replaced.

    An UNTYPED instance carries no ``gate`` at all, and a caller-supplied one
    is dropped. The type is also raised for limits that are not plan quotas —
    the 1 MB memory-size guard, the "workspace not found" anomalies — and a
    ``gate`` there would make a client offer an upgrade for a request-size
    limit no tier lifts. Keying the stamp on the type, rather than on an
    opt-out flag at those sites, means an untyped raise cannot be mislabelled
    by forgetting the flag: the default is "not a gate".

    ``status_code`` exists only so the two caps that have always answered 403
    (resource tokens, connector seats) can carry the details block without
    their status moving under existing clients. New caps use 429.

    ``response_headers``: set by a raiser that sends headers with the body.
    """

    response_headers: dict[str, str] | None = None

    def __init__(
        self,
        message: str = "Quota exceeded",
        quota_type: str | None = None,
        *,
        status_code: int = 429,
        **details: Any,
    ) -> None:
        # ``gate`` is a keyword here (not a parameter) so a caller that splatted
        # ``quota_gate_details`` does not hit a duplicate kwarg; it is then
        # overwritten from the type, never trusted from the caller.
        if quota_type in QUOTA_TYPES:
            details["gate"] = GATE_QUOTA
        else:
            details.pop("gate", None)
        super().__init__(
            message,
            status_code=status_code,
            error_code="QUOTA-001",
            quota_type=quota_type,
            **details,
        )


class ContentSizeExceededError(QuotaExceededError):
    """One memory's text (summary + context_summary + content + details) is over
    ``MAX_CONTENT_SIZE``. A request-size limit no plan lifts — it stays in the
    quota family so the REST body is byte-identical to before (untyped: no
    ``gate``, ``details == {"quota_type": None}``, pinned by
    ``tests/api/test_gate_error_contract.py``). The numbers ride on the
    exception as attributes, and the MCP tools answer it as
    ``payload_too_large`` with ``limit`` and ``actual`` so the caller can split
    or shorten instead of guessing.
    """

    def __init__(self, *, actual: int, limit: int) -> None:
        super().__init__(
            f"Memory size {actual:,} characters exceeds limit {limit:,} characters (1 MB). "
            "Split the content across several memories (one topic each) or shorten it."
        )
        self.limit = limit
        self.actual = actual


class EmbeddingSpendCapExceeded(QuotaExceededError):
    """BYOK embedding spend cap reached (429).

    Issue #709: raised when a workspace's daily or monthly embedding spend
    (summed from ``LLMCallLog.cost_usd WHERE paid_by='byok'`` via the Redis
    counter) has reached the effective cap for that workspace. Used as the
    pre-call gate in ``EmbeddingService._get_client`` so the actual external
    API call never fires for over-cap requests — protecting workspace owners
    from runaway BYOK costs (the #708 Option A "Embedding Drain Attack"
    threat).

    ``period`` is ``"daily"`` or ``"monthly"`` so the frontend can render the
    right message and link to the right settings panel. Concrete USD figures
    are kept in ``details`` so structured logs / responses can show the
    operator how far over the cap they are without leaking other workspace
    state.
    """

    def __init__(
        self,
        message: str = "Embedding spend cap exceeded",
        *,
        period: str,
        cap_usd: float,
        current_usd: float,
        workspace_id: str | None = None,
    ) -> None:
        super().__init__(
            message,
            quota_type=f"embedding_spend_{period}",
            period=period,
            cap_usd=cap_usd,
            current_usd=current_usd,
            workspace_id=workspace_id,
        )
        # QUOTA-002 distinguishes the embedding cap from the generic quota
        # error so client-side error handlers can branch (e.g. show a
        # "raise your cap" CTA instead of "upgrade your plan").
        self.error_code = "QUOTA-002"


class FeatureNotAvailableError(MemoryCloudException):
    """Feature not available (403).

    ``details.gate`` (#1644) says WHY: ``"plan"`` (the workspace's tier does
    not include it), ``"allowlist"`` (a rollout kill switch — plan-neutral,
    never an upsell) or ``"deployment"`` (the operator turned it off here).
    The three used to be wire-identical, which is why the analyses panel
    rendered a plan refusal as "not yet enabled … reach out".

    The default stays ``"plan"`` so the five pre-#1644 raisers keep their
    meaning; a non-plan refusal is built through ``for_rollout`` /
    ``for_deployment`` rather than by passing ``gate`` by hand.
    """

    def __init__(
        self,
        message: str = "Feature not available on current plan",
        feature: str | None = None,
        *,
        gate: str = GATE_PLAN,
        **details: Any,
    ) -> None:
        super().__init__(
            message,
            status_code=403,
            error_code="FEAT-001",
            feature=feature,
            gate=gate,
            **details,
        )

    @classmethod
    def for_feature(cls, plan_name: str | None, feature: str) -> "FeatureNotAvailableError":
        """Build the refusal for a plan that lacks ``feature`` (#1561).

        Single source for the wire text: the message comes from
        ``config.plan_tiers.feature_denied_message`` (it names the current
        tier only, #3328) and ``details.feature`` is
        always set, so every gate reads the same to clients.

        Args:
            plan_name: The workspace's plan; ``None`` reads as free.
            feature: Registry feature key, e.g. ``"connectors"``.

        Returns:
            The exception, ready to ``raise``.
        """
        # Local import: ``config.plan_tiers`` applies settings overrides at
        # import time and this module is imported everywhere, so keep it off
        # the module import path.
        from config.plan_tiers import feature_denied_message, feature_gate_details

        # ``feature_gate_details`` already carries ``feature`` and ``gate``,
        # so neither may also be passed positionally (duplicate kwarg).
        return cls(
            feature_denied_message(plan_name, feature),
            **feature_gate_details(plan_name, feature),
        )

    @classmethod
    def for_rollout(cls, message: str, feature: str) -> "FeatureNotAvailableError":
        """Allowlist / kill-switch refusal: plan-NEUTRAL, no upgrade path (#1644).

        The workspace's tier is not the reason, so the refusal deliberately
        carries no ``required_plan`` and the copy for this gate is CTA-free.

        Args:
            message: The refusal text, which must not name a tier.
            feature: Registry feature key, e.g. ``"memory_analysis"``.

        Returns:
            The exception, ready to ``raise``.
        """
        return cls(message, feature=feature, gate=GATE_ALLOWLIST)

    @classmethod
    def for_deployment(cls, message: str, feature: str) -> "FeatureNotAvailableError":
        """Operator turned the feature off on this deployment (#1644).

        Plan-neutral and CTA-free like ``for_rollout``: no tier the caller
        could buy turns it back on.

        Args:
            message: The refusal text, which must not name a tier.
            feature: Registry feature key, e.g. ``"managed_llm"``.

        Returns:
            The exception, ready to ``raise``.
        """
        return cls(message, feature=feature, gate=GATE_DEPLOYMENT)


class CapacityLockedError(MemoryCloudException):
    """The workspace is over its Free plan capacity and is locked (403, #1941).

    Raised for search and saving (recall, reference, explore, remember,
    uploads, context creation …) while a Free workspace that came back from a
    subscription still holds more memories or file bytes than Free allows.
    Listing, deleting and export are never refused with it.

    ``details`` carries ``gate="capacity"``, the counts on both axes, how far
    over each one is (``over_memories`` / ``over_bytes``, 0 when that axis is
    within the limit) and ``cleanup_url`` — the web page where the owner can
    clean up or re-subscribe. REST carries all of it; a tool reply leaves
    ``cleanup_url`` out (#3328).
    """

    def __init__(
        self,
        message: str | None = None,
        *,
        memory_count: int | None,
        memory_limit: int | None,
        over_memories: int | None,
        used_bytes: int | None,
        storage_limit_bytes: int | None,
        over_bytes: int | None,
        cleanup_url: str | None,
    ) -> None:
        super().__init__(
            message or capacity_locked_message(over_memories or 0, over_bytes or 0),
            status_code=403,
            error_code="CAPACITY-001",
            gate=GATE_CAPACITY,
            memory_count=memory_count,
            memory_limit=memory_limit,
            over_memories=over_memories,
            used_bytes=used_bytes,
            storage_limit_bytes=storage_limit_bytes,
            over_bytes=over_bytes,
            cleanup_url=cleanup_url,
        )

    @classmethod
    def for_outsider(cls) -> "CapacityLockedError":
        """The refusal for a caller who is not a member of the locked workspace.

        A public-context reader reaches another workspace's data; that
        workspace's counts and cleanup page are not theirs to see, so every
        number is ``None`` (omitted on MCP, ``null`` on REST).
        """
        return cls(
            "The workspace that owns this context is over its plan's capacity. Search and "
            "saving are paused until its owner cleans it up.",
            memory_count=None,
            memory_limit=None,
            over_memories=None,
            used_bytes=None,
            storage_limit_bytes=None,
            over_bytes=None,
            cleanup_url=None,
        )

    @property
    def help_text(self) -> str:
        """The next step for an MCP caller: what still works, how much to remove.

        The prose does not point at ``cleanup_url``, the plan page (#3328).
        """
        d = self.details
        if d.get("cleanup_url") is None:
            return (
                "This context belongs to a workspace you do not manage; ask its owner, or "
                "work in your own workspace's contexts."
            )
        return (
            f"Remove {capacity_overage_text(d['over_memories'] or 0, d['over_bytes'] or 0)} "
            "to resume search and saving. Until then you can still call list, "
            "list_contexts and get_usage, delete with forget, delete_context (which frees "
            "the context's files too) or delete_file, clear a context's files in bulk from "
            "the web UI's storage page, and export a context from the web UI."
        )


# Workspace slot suspension (#2918): ``SLOT-*`` codes. An owner whose allowance
# fell below the number of workspaces they own keeps some of them active and the
# rest suspended, data kept (``services.workspace_slots``).


class WorkspaceSlotSuspendedError(MemoryCloudException):
    """The workspace is suspended because its owner owns more workspaces than
    their allowance (403 ``SLOT-001``, Issue #2918).

    ``details.gate`` is ``workspace_slot``. What else ``details`` carries
    depends on who asked, so build it through the constructors:

    - ``for_owner``: ``workspace_id`` and ``manage_url``, the absolute address
      of the account page where the owner chooses which workspaces stay active;
    - ``for_member``: ``workspace_id`` and ``manage_url = None`` (the owner
      decides; the member is told to ask them);
    - ``for_outsider``: the gate only, for a caller outside the workspace (a
      public reader, a share key), who learns nothing about it.

    An expected refusal: logged at warning level.
    """

    log_level = "warning"

    def __init__(self, message: str, **details: Any) -> None:
        super().__init__(
            message,
            status_code=403,
            error_code="SLOT-001",
            gate=GATE_WORKSPACE_SLOT,
            **details,
        )

    @classmethod
    def for_owner(cls, workspace_id: Any, manage_url: str | None) -> "WorkspaceSlotSuspendedError":
        """The refusal for the workspace's owner, with the page that resumes it."""
        return cls(
            "This workspace is suspended because you own more workspaces than your plan "
            "allows. Its data is kept. Choose which workspaces stay active on your account "
            "page.",
            workspace_id=str(workspace_id),
            manage_url=manage_url,
        )

    @classmethod
    def for_member(cls, workspace_id: Any) -> "WorkspaceSlotSuspendedError":
        """The refusal for a member who is not the owner."""
        return cls(
            "This workspace is suspended because its owner has more workspaces than their "
            "plan allows. Its data is kept. Ask the workspace owner to resume it.",
            workspace_id=str(workspace_id),
            manage_url=None,
        )

    @classmethod
    def for_outsider(cls) -> "WorkspaceSlotSuspendedError":
        """The refusal for a caller outside the workspace: the gate and nothing else."""
        return cls("The workspace that holds this content is suspended.")


class WorkspaceSlotsFullError(MemoryCloudException):
    """No slot can be freed for the selected workspace (409 ``SLOT-002``, #2918).

    Raised by a selection that names a suspended workspace while workspaces
    under a billing contract already hold every active slot: a contracted
    workspace is never suspended, so no swap can make room. ``details`` says
    how many slots there are and what would add one (``next_tier`` /
    ``cap_on_next_tier``, ``None`` on the top tier); ``unmet`` lists the
    selected ids that stay suspended.
    """

    log_level = "warning"

    def __init__(
        self,
        *,
        cap: int,
        active_slots: int,
        active_count: int,
        contracted_count: int,
        next_tier: str | None,
        cap_on_next_tier: int | None,
        unmet: list[str],
    ) -> None:
        super().__init__(
            "All active slots are used by workspaces with a paid subscription. Upgrade a "
            "workspace, or delete one, to resume another.",
            status_code=409,
            error_code="SLOT-002",
            cap=cap,
            active_slots=active_slots,
            active_count=active_count,
            contracted_count=contracted_count,
            next_tier=next_tier,
            cap_on_next_tier=cap_on_next_tier,
            unmet=unmet,
        )


class WorkspaceSlotVersionConflictError(MemoryCloudException):
    """The selection was made against an older state (409 ``SLOT-003``, #2918).

    The owner's workspaces, plans or selection changed since the page read
    ``version``; nothing was saved. The client reads the state again.
    """

    log_level = "warning"

    def __init__(self, *, expected_version: int, current_version: int) -> None:
        super().__init__(
            "Your workspaces changed since this page loaded. Review the list and save again.",
            status_code=409,
            error_code="SLOT-003",
            expected_version=expected_version,
            current_version=current_version,
        )


class WorkspaceSlotTransferRefusedError(MemoryCloudException):
    """The recipient of an ownership transfer has no free workspace slot
    (409 ``SLOT-004``, #2918).

    Only while slot suspension is enforced: the transferred workspace would be
    suspended on arrival. Nothing about the recipient's workspaces is disclosed.
    """

    log_level = "warning"

    def __init__(self) -> None:
        super().__init__(
            "The new owner has no free workspace slot.",
            status_code=409,
            error_code="SLOT-004",
        )


class WorkspaceSlotsBusyError(ConflictError):
    """Another change to the same owner's workspace slots is in progress
    (409 ``RES-002``, ``details.reason = "workspace_slots_busy"``, #2918).

    Retryable with the same request: nothing was committed. The shape of the
    other retryable billing refusals (``sync_transition_busy``).
    """

    log_level = "warning"

    def __init__(self) -> None:
        super().__init__(
            "Workspace slots of this owner are changing; retry", reason="workspace_slots_busy"
        )


def _format_mb(n_bytes: int) -> str:
    """Bytes as megabytes for prose, rounded UP so "remove X MB" is enough."""
    mb = -(-n_bytes * 10 // (1024 * 1024)) / 10
    return f"{mb:g} MB"


def capacity_overage_text(over_memories: int, over_bytes: int) -> str:
    """``"12 memories and 3.5 MB"`` — only the axes that are over."""
    parts: list[str] = []
    if over_memories > 0:
        parts.append(f"{over_memories} {'memory' if over_memories == 1 else 'memories'}")
    if over_bytes > 0:
        parts.append(_format_mb(over_bytes))
    return " and ".join(parts) or "nothing"


def capacity_overage_text_ja(over_memories: int, over_bytes: int) -> str:
    """``"メモリー 12 件と 3.5 MB"`` — the Japanese form of :func:`capacity_overage_text`."""
    parts: list[str] = []
    if over_memories > 0:
        parts.append(f"メモリー {over_memories} 件")
    if over_bytes > 0:
        parts.append(_format_mb(over_bytes))
    return "と ".join(parts) or "なし"


def capacity_locked_message(over_memories: int, over_bytes: int) -> str:
    """The refusal text shared by REST and MCP."""
    return (
        "This workspace is over the Free plan's capacity "
        f"({capacity_overage_text(over_memories, over_bytes)} over). "
        "Search and saving are paused until it is cleaned up; "
        "listing, deleting and export still work."
    )


# Workspace kind (#3394): ``WS-KIND-*`` codes. What a workspace of a host
# profile does not allow, whoever asks (``services.workspace_kind``,
# ``services.fixed_settings``).


class WorkspaceKindError(MemoryCloudException):
    """A rule of the workspace's kind refuses the request (409). Never raised itself.

    Not a ``ConflictError``: handlers convert that one to an answer of their own.
    """

    log_level = "warning"


class WorkspaceKindRestrictedError(WorkspaceKindError):
    """The operation is not available in a workspace of a host profile (409 ``WS-KIND-001``).

    Whoever calls: the answer depends on the workspace only. ``details.action``
    names the operation (``services.workspace_kind.RESTRICTED_ACTIONS``).
    """

    MESSAGE: ClassVar[str] = "This operation is not available in a workspace of a host profile."

    def __init__(self, action: str) -> None:
        super().__init__(
            self.MESSAGE,
            status_code=409,
            error_code="WS-KIND-001",
            reason="workspace_kind",
            action=action,
        )


class KeyKindNotAcceptedError(MemoryCloudException):
    """The deployment does not accept external API keys of this kind (403 ``BYOK-001``).

    #3393: ``BYOK_KEY_KINDS`` names none of the kinds the provider's key is
    used for. A setting of the deployment, not of the plan or the caller's role.
    """

    log_level = "warning"

    def __init__(self, *, provider: str, accepted_kinds: Sequence[str]) -> None:
        super().__init__(
            "This deployment does not accept an API key of this provider.",
            status_code=403,
            error_code="BYOK-001",
            gate=GATE_DEPLOYMENT,
            provider=provider,
            accepted_kinds=list(accepted_kinds),
        )


class RerankerKeyNoticeRequiredError(MemoryCloudException):
    """The request does not acknowledge the notice of the reranker provider (422 ``BYOK-002``).

    #3393: storing or enabling a reranker key makes recalls send the search
    query and the text of the candidate memories to the provider, so the
    request names the version of the notice the caller was shown. Nothing was
    changed. ``details.reason``: ``missing``, or ``outdated`` for any version
    other than the provider's current one.
    """

    log_level = "warning"

    def __init__(
        self, *, provider: str, notice_version: str, reason: Literal["missing", "outdated"]
    ) -> None:
        super().__init__(
            "Storing or enabling this key sends search queries and the text of candidate "
            f"memories to {provider}. Set acknowledged_notice_version to the current version "
            "of the provider's notice to confirm.",
            status_code=422,
            error_code="BYOK-002",
            reason=reason,
            provider=provider,
            notice_version=notice_version,
        )


class FixedSettingError(WorkspaceKindError):
    """The request would change a setting that is fixed in a workspace of a host
    profile (409 ``WS-KIND-002``).

    ``details.settings``: every refused name, in the order of
    ``services.fixed_settings.FIXED_CONTEXT_SETTINGS``; ``details.setting``: the
    first of them.
    """

    MESSAGE: ClassVar[str] = (
        "This setting has a fixed value in a workspace of a host profile and cannot be changed."
    )

    def __init__(self, settings: Sequence[str]) -> None:
        names = list(settings)
        if not names:
            raise ValueError("settings must name at least one fixed setting")
        super().__init__(
            self.MESSAGE,
            status_code=409,
            error_code="WS-KIND-002",
            reason="fixed_setting",
            setting=names[0],
            settings=names,
        )


# Database Errors (5xx)


class DatabaseError(MemoryCloudException):
    """Database operation failed (500)."""

    def __init__(
        self,
        message: str = "Database operation failed",
        *,
        status_code: int = 500,
        error_code: str = "DB-001",
        **details: Any,
    ):
        super().__init__(message, status_code=status_code, error_code=error_code, **details)


class DatabaseConnectionError(DatabaseError):
    """Database connection failed (503)."""

    def __init__(self, message: str = "Database connection failed"):
        super().__init__(message, status_code=503, error_code="DB-002")


# External Service Errors (5xx)


class ExternalServiceError(MemoryCloudException):
    """External service error (502)."""

    def __init__(
        self, service: str, message: str | None = None, error_code: str = "EXT-001", **details: Any
    ):
        msg = f"{service} service error"
        if message:
            msg += f": {message}"
        super().__init__(msg, status_code=502, error_code=error_code, **details)


class QdrantError(ExternalServiceError):
    """Qdrant service error (502)."""

    def __init__(self, message: str | None = None):
        super().__init__("Qdrant", message)


class RedisError(ExternalServiceError):
    """Redis service error (502)."""

    def __init__(self, message: str | None = None):
        super().__init__("Redis", message, error_code="EXT-102")


class OpenAIError(ExternalServiceError):
    """OpenAI API error (502)."""

    def __init__(self, message: str | None = None):
        super().__init__("OpenAI", message, error_code="EXT-201")


class CohereError(ExternalServiceError):
    """Cohere API error (502)."""

    def __init__(self, message: str | None = None):
        super().__init__("Cohere", message, error_code="EXT-202")


class VoyageError(ExternalServiceError):
    """Voyage AI API error (502).

    Issue #105: Voyage AI reranker support.
    """

    def __init__(self, message: str | None = None):
        super().__init__("Voyage", message, error_code="EXT-203")


class StripeError(ExternalServiceError):
    """Stripe API error (502).

    Issue #468: raised when stripe-python returns an unexpected shape
    (e.g. a successful Session.create with no ``url`` populated) so the
    failure routes through ``memory_cloud_exception_handler`` instead of
    bubbling as an unhandled 500.
    """

    def __init__(self, message: str | None = None):
        super().__init__("Stripe", message, error_code="EXT-204")


class EmailDispatchError(ExternalServiceError):
    """Email-provider dispatch failed (503, overrides ExternalServiceError 502).

    Issue #469: raised by ``AccountErasureService.request_self_service_erasure``
    when ``send_erasure_confirmation`` fails for an OAuth user. The 503
    status (instead of the 502 default) signals retriable: the user can
    retry the request once the email backend recovers. The pending row
    has already been rolled back by the time this exception fires, so
    there is no committed request to cancel — the user simply re-issues
    ``POST /me/account/erasure-request``. There is no in-band fallback
    because the response body intentionally withholds the raw
    ``confirm_token`` for OAuth users — email is the canonical delivery
    channel for the OAuth confirm path.

    The constructor is **zero-argument by design**: any string passed
    here would land in ``self.message`` and ``memory_cloud_exception_handler``
    surfaces ``self.message`` directly in both structured logs and the
    JSON response body. SDK error messages and request bodies for the
    confirmation send embed ``confirm_url`` (which contains the raw
    token), so accepting a free-form ``message`` argument creates a
    quiet exfiltration path. Callers MUST log distinguishing metadata
    (``error_type``, ``status_code``) via structlog at the call site
    rather than embedding it in the exception.
    """

    def __init__(self) -> None:
        super().__init__("Email dispatch", message=None, error_code="EXT-205")
        # ExternalServiceError hardcodes 502; override to 503 so FastAPI's
        # global handler maps to a retriable response. Direct attribute
        # mutation avoids reworking the parent's signature.
        self.status_code = 503


# OAuth2 Token Errors (401) - RFC 6750


class TokenRevokedError(AuthenticationError):
    """OAuth2 access token has been revoked."""

    def __init__(self, message: str = "The access token has been revoked"):
        super().__init__(message)
        self.error_code = "invalid_token"
        self.error_description = message


class InvalidTokenError(AuthenticationError):
    """OAuth2 access token is invalid."""

    def __init__(self, message: str = "The access token is invalid"):
        super().__init__(message)
        self.error_code = "invalid_token"
        self.error_description = message


# Internal Errors (5xx)


class ConfigurationError(MemoryCloudException):
    """Configuration error (500)."""

    def __init__(self, message: str):
        super().__init__(message, status_code=500, error_code="CFG-001")


class SelfHostedUnreachableError(ConfigurationError):
    """The self-hosted inference server could not be reached (500, #2049).

    Raised for a transport error (connect timeout, refused, reset) of the
    ``/v1/models`` reachability probe, or for a 502 / 503 / 504 from a proxy
    in front of the server (#2957); either can be a transient blip. A server
    that answers with any other error status stays a plain
    ``ConfigurationError``.
    A subclass, so every existing ``ConfigurationError`` handling holds:
    CFG-001 on the API path, and the embedding sweep retries it without
    spending the retry budget; the class name tells the two apart in logs.
    """


class InternalError(MemoryCloudException):
    """Internal server error (500)."""

    def __init__(self, message: str = "Internal server error", **details: Any):
        super().__init__(message, status_code=500, error_code="INT-001", **details)


# Account Erasure Errors (Issue #360, GDPR Art.17 / APPI compliance)


class ErasureRequestNotFoundError(NotFoundException):
    """No erasure request found (404)."""

    def __init__(self, user_id: str | None = None):
        super().__init__("Erasure request", resource_id=user_id)
        self.error_code = "ERASURE-001"


# Email + password sign-in (Issue #1678)


class PasswordLinkInvalidError(MemoryCloudException):
    """A password reset / set-up link is unknown, expired or used (400).

    One message for every cause, so a probe cannot tell them apart.
    """

    def __init__(self, message: str = "This link is invalid or has expired") -> None:
        super().__init__(message, status_code=400, error_code="AUTH-301")


class CurrentPasswordMismatchError(MemoryCloudException):
    """The current password re-entered to change or remove it is wrong (403).

    403 rather than 401: the session is valid, and web clients treat a 401 as
    "signed out".
    """

    def __init__(self, message: str = "Current password is incorrect") -> None:
        super().__init__(message, status_code=403, error_code="AUTH-302")


class IdentityLinkSignInRequiredError(MemoryCloudException):
    """An identity link needs a recent proof of both accounts (403, #1803, #1818).

    A proof is a password sign-in or a Google sign-in with a recent
    ``auth_time``; see ``SessionManager.proven_at``.

    403 rather than 401: the session is valid, and web clients treat a 401 as
    "signed out". Raised only for an account this session holds, so it says
    nothing about accounts elsewhere.
    """

    def __init__(
        self,
        message: str = (
            "Prove both accounts again on this browser (a password sign-in, or a "
            "Google confirmation), then link them within a few minutes"
        ),
    ) -> None:
        super().__init__(message, status_code=403, error_code="AUTH-305")


class UnlinkedProviderSignInError(AuthenticationError):
    """A Google / GitHub identity with no link row may not sign in (401).

    Raised when the identity's ``(provider, oauth_sub)`` has no
    ``user_oauth_providers`` row although a ``users`` row carries its subject
    as ``user_id`` — the account it created, whose owner removed this sign-in
    method. The OAuth callbacks turn it into ``/login?error=provider_unlinked``
    and open no session.
    """

    def __init__(self, message: str = "This sign-in method was removed from its account") -> None:
        super().__init__(message, error_code="AUTH-306")


class PasswordSetupNotAllowedError(MemoryCloudException):
    """This account cannot receive a set-a-password link (400).

    Raised for local CLI accounts (``@local`` addresses), which have no
    mailbox to prove.
    """

    def __init__(
        self, message: str = "A password cannot be set up by email for this account"
    ) -> None:
        super().__init__(message, status_code=400, error_code="AUTH-303")


class SignupNotAllowedError(MemoryCloudException):
    """The sign-up controls refused an email sign-up at completion (403, #1734).

    The gate runs again, consuming, when the account would be created: the
    beta invite may have been used, revoked or expired since the link was
    sent, registration may have closed, or the workspace invitation may be
    gone. Reached only with a link mailed to the address, so the answer is
    visible to the mailbox holder alone.
    """

    def __init__(
        self,
        message: str = "Sign-up is not available for this address any more; ask for a new invitation",
    ) -> None:
        super().__init__(message, status_code=403, error_code="AUTH-308")


class SignupAccountExistsError(MemoryCloudException):
    """The address of an email sign-up already belongs to an account (409, #1734).

    Raised at completion (an account was created for the address after the
    link was sent). The link is spent. Reached only with a link mailed to the
    address.
    """

    def __init__(
        self,
        message: str = "An account with this email address already exists; sign in instead",
    ) -> None:
        super().__init__(message, status_code=409, error_code="AUTH-309")


class SurfaceSwitchedOffError(MemoryCloudException):
    """A route group switched off for this deployment (404, #1734, #2786).

    The body is the one an unknown path gets (``HTTP-404`` / ``Not Found``),
    so a switched-off surface cannot be told apart from no surface. Logged at
    ``warning``, as the raw ``HTTPException`` it replaces was.
    """

    log_level = "warning"

    def __init__(self) -> None:
        super().__init__("Not Found", status_code=404, error_code="HTTP-404")


class SignupSessionUnavailableError(MemoryCloudException):
    """The account change was committed but no session opened (503).

    Email sign-up (#1734): the account is committed; the person signs in with
    the address and the new password. A link confirmed by email (#2786): the
    provider is connected; the person signs in again (pass that message).
    The start of a host profile (#3401): no start ticket could be issued, or
    the session of a confirmed start could not be opened.
    The body keeps the ``HTTP-503`` code of a plain 503, and it is logged at
    ``warning`` as that raw ``HTTPException`` was.
    """

    log_level = "warning"

    def __init__(
        self,
        message: str = "Your account was created. Sign in with your email address and password.",
    ) -> None:
        super().__init__(message, status_code=503, error_code="HTTP-503")


class ProviderLinkConfirmable(ConflictError):
    """``ensure_user``: the address belongs to an email sign-up account that may
    take this identity once its owner confirms by email (#2786).

    A ``ConflictError`` with exactly the message of the plain refusal, so a
    caller that does not handle it still answers ``email_in_use``. The
    account id and the account stamp are attributes only: they never reach
    the message or the details, so an uncaught one serializes like any other
    conflict.
    """

    def __init__(self, *, account_user_id: str, account_stamp: str) -> None:
        super().__init__("Email address is already in use by another account")
        self.account_user_id = account_user_id
        self.account_stamp = account_stamp


class ProviderLinkWrongBrowserError(MemoryCloudException):
    """A provider link confirmation was opened in another browser (403, #2786).

    The confirmation links nothing unless the browser that opens the emailed
    link is the one that started the provider sign-in. The pending link is
    kept, so opening the link in the right browser still works.
    """

    def __init__(
        self,
        message: str = (
            "Open this link in the browser where you started the sign-in; nothing was connected"
        ),
    ) -> None:
        super().__init__(message, status_code=403, error_code="AUTH-310")


class MfaEnrolmentRequiredError(MemoryCloudException):
    """The account must set up a second step before anything else (403, #3162).

    ``REQUIRE_MFA_FOR_PASSWORD`` covers the account and it has neither TOTP
    nor a passkey: the session can reach the set-up routes only. 403 rather
    than 401: the session is valid, and web clients treat a 401 as "signed
    out".
    """

    log_level: ClassVar[Literal["error", "warning", "info"]] = "warning"

    def __init__(
        self,
        message: str = (
            "This deployment requires a second sign-in step. Set up an authenticator "
            "app or a passkey to continue"
        ),
    ) -> None:
        super().__init__(message, status_code=403, error_code="AUTH-311")


class PasswordLoginDisabledError(MemoryCloudException):
    """Password sign-in is switched off on this deployment (403, #3162).

    ``PASSWORD_LOGIN_ENABLED=false``: the password step, both second steps
    of a password sign-in and the emailed password links are refused before
    any lookup, password check or attempt budget is touched. Sign in with a
    passkey, Google or GitHub instead.
    """

    log_level: ClassVar[Literal["error", "warning", "info"]] = "info"

    def __init__(
        self,
        message: str = (
            "Password sign-in is turned off on this deployment. Sign in with a passkey, "
            "Google or GitHub"
        ),
    ) -> None:
        super().__init__(message, status_code=403, error_code="AUTH-312")


class TurnstileVerificationError(MemoryCloudException):
    """The request carried no Turnstile token siteverify accepts (403, #3243).

    Only while Turnstile is on (both keys set, ``TURNSTILE_ENABLED`` not false): password
    sign-in, the password reset request and the email sign-up request answer
    this for a missing, rejected, expired or already used token, a token solved
    for another form or hostname, and when siteverify cannot be reached. The
    form shows the widget again; a token is single-use.
    """

    log_level: ClassVar[Literal["error", "warning", "info"]] = "info"

    def __init__(
        self,
        message: str = "The verification could not be confirmed. Please try again",
    ) -> None:
        super().__init__(message, status_code=403, error_code="AUTH-314")


class SignInAgainRequiredError(MemoryCloudException):
    """The session must be opened again with the second step (401, #3162).

    ``REQUIRE_MFA_FOR_PASSWORD`` covers the account, it has a second step, and
    this session was not opened with it. The session is not deleted (it may
    hold other accounts); the next sign-in replaces it.
    """

    log_level: ClassVar[Literal["error", "warning", "info"]] = "warning"

    def __init__(
        self,
        message: str = "Sign in again with your second step to continue",
    ) -> None:
        super().__init__(message, status_code=401, error_code="AUTH-313")


class HostProfileAccessRefusedError(MemoryCloudException):
    """The account may not use the host the request came in on (403, #3388).

    Only while ``HOST_PROFILES`` lists a profile. One fixed message for every
    cause: it names no account, no host and no profile, and it does not say
    whether an account exists. No constructor argument on purpose: nothing
    about the request can reach the body. An expected answer, logged at
    ``info``.
    """

    log_level: ClassVar[Literal["error", "warning", "info"]] = "info"

    def __init__(self) -> None:
        super().__init__(
            "This sign-in is not available here.", status_code=403, error_code="AUTH-315"
        )


class HostProfileAccessUnavailableError(MemoryCloudException):
    """Whether the account may use the host could not be read (503, #3388).

    The code and the message of the sign-in policy's failed read
    (``auth.sign_in_policy.policy_unavailable_error``): nothing was done, the
    client retries. The failed read is logged where it happens
    (``host_profile_access_read_failed``). No constructor argument.
    """

    def __init__(self) -> None:
        super().__init__(
            "Sign-in check is temporarily unavailable. Please try again.",
            status_code=503,
            error_code="AUTH-304",
        )


class ProfileStartTicketError(MemoryCloudException):
    """The confirmation of a host profile start cannot be completed (400, #3401).

    One fixed message for every cause: no ticket, an unknown, used or expired
    one, a ticket of another host profile, an account that changed since it
    signed in, or an account that cannot start the profile any more. No row
    of the start was written; when the account is no longer allowed the route
    records one failed sign-in (``profile_not_allowed``). No constructor
    argument: nothing about the request can reach the body. An expected answer, logged at ``info``.
    """

    log_level: ClassVar[Literal["error", "warning", "info"]] = "info"

    def __init__(self) -> None:
        super().__init__(
            "This confirmation is no longer valid. Sign in again.",
            status_code=400,
            error_code="AUTH-316",
        )


class ProfileStartTermsError(MemoryCloudException):
    """The terms version sent with a host profile start is not the current one (409, #3401).

    The ticket is kept: the page reloads the preview and confirms again.
    """

    log_level: ClassVar[Literal["error", "warning", "info"]] = "info"

    def __init__(self) -> None:
        super().__init__(
            "The terms have changed since this page was loaded. Reload to see the current version.",
            status_code=409,
            error_code="AUTH-317",
        )


class ErasureTokenInvalidError(MemoryCloudException):
    """Confirmation token is missing, expired, or does not match (400)."""

    def __init__(self, message: str = "Invalid or expired confirmation token"):
        super().__init__(message, status_code=400, error_code="ERASURE-002")


class ErasureForbiddenError(MemoryCloudException):
    """Erasure cannot proceed for this user (403).

    Raised when the caller does not have permission to erase this account
    (e.g. password mismatch on self-service path) or when the operation is
    blocked by business rules other than initial-admin protection.
    """

    def __init__(self, message: str = "Erasure not permitted"):
        super().__init__(message, status_code=403, error_code="ERASURE-003")


class InitialAdminCannotBeErasedError(MemoryCloudException):
    """The initial system administrator cannot be erased (403).

    Mirrors SystemAdminService.can_delete_admin() — the initial admin row
    is permanently protected to prevent the platform from being left
    without any administrator.
    """

    def __init__(self) -> None:
        super().__init__(
            "Cannot erase the initial system administrator. This is a protected account.",
            status_code=403,
            error_code="ERASURE-004",
        )


class WorkspaceTransferRequiredError(MemoryCloudException):
    """User owns a shared workspace and must transfer ownership before erasure (409).

    Raised when the user is the sole owner of a workspace that has other
    members and no alternate admin to auto-transfer ownership to. The user
    must promote another member to admin (or remove members) before retrying.
    """

    def __init__(self, workspace_id: str, member_count: int):
        super().__init__(
            (
                f"Workspace {workspace_id} has {member_count} other member(s) "
                f"and no alternate admin. Transfer ownership before erasure."
            ),
            status_code=409,
            error_code="ERASURE-005",
            workspace_id=workspace_id,
            member_count=member_count,
        )


class BillingContractActiveError(MemoryCloudException):
    """A paid subscription is still running, so deletion is refused (409, Issue #1940).

    Raised when deleting a workspace that is under a billing contract, or when
    erasing an account that owns one. A scheduled cancellation still counts:
    the workspace can be deleted once the contract period has ended and it is
    back on the Free plan.
    """

    def __init__(self, workspace_ids: list[str]):
        super().__init__(
            (
                "A paid subscription is active for this workspace. Cancel the "
                "subscription first; you can delete it after the contract period ends. "
                "If it still cannot be deleted after that, contact support."
            ),
            status_code=409,
            error_code="BILLING-005",
            workspace_ids=workspace_ids,
        )


class ErasureAlreadyInProgressError(MemoryCloudException):
    """An erasure request for this user is already pending or in progress (409)."""

    def __init__(self, status: str):
        super().__init__(
            f"An erasure request is already {status} for this account.",
            status_code=409,
            error_code="ERASURE-006",
            existing_status=status,
        )


class ErasureRetryScheduledError(MemoryCloudException):
    """The vector store failed at an erasure's first step (#2282), or a row
    lock another operation holds stopped its workspace or Postgres step
    (#2418); the request is rescheduled (503).

    Nothing was erased in Postgres (the vector-store delete is the first
    step; a lock conflict rolls its step back), so the request goes back to
    ``cooling_off`` with ``scheduled_for`` = the retry time and the hourly
    sweep runs it again. ``attempt`` counts the failed attempts so far
    (1-based, both causes on one budget); the service gives up after its
    maximum and marks the request ``failed`` instead of raising this.
    ``lock_conflict`` picks the message.
    """

    def __init__(
        self,
        *,
        request_id: str,
        attempt: int,
        max_attempts: int,
        scheduled_for: datetime,
        error_class: str,
        lock_conflict: bool = False,
    ):
        when = to_utc_iso(scheduled_for)
        cause = (
            "Another operation holds rows the erasure needs"
            if lock_conflict
            else "The vector store is unavailable"
        )
        super().__init__(
            f"{cause}; the erasure request is kept and "
            f"will run again on the first hourly sweep after {when}.",
            status_code=503,
            error_code="ERASURE-007",
            request_id=request_id,
            attempt=attempt,
            max_attempts=max_attempts,
            scheduled_for=when,
            error_class=error_class,
        )
        self.request_id = request_id
        self.attempt = attempt
        self.max_attempts = max_attempts
        self.scheduled_for = scheduled_for
        self.error_class = error_class


# Deployment (5xx)


class ActiveColorUnavailableError(MemoryCloudException):
    """The blue-green deploy marker cannot be read (503, #1482).

    ``reason`` is one of ``missing`` / ``unreadable`` / ``invalid``. All three
    can be TRANSIENT during a color switch (the marker is republished in place
    with ``cp``, which truncates before it writes), so a consumer should treat
    every 503 from this endpoint as retryable. The endpoint never substitutes
    a guessed color: a consumer that cannot learn the live color must fall
    back to its own connect-level retry, not to a value this service made up.

    ``empty`` (not part of the response) tells the caller the ``invalid`` was
    a zero-byte read — the shape of that truncate window — so it can re-read
    once before answering.
    """

    def __init__(self, *, reason: str, path: str, empty: bool = False) -> None:
        super().__init__(
            f"Active deploy color is unavailable: marker {reason}",
            status_code=503,
            error_code="DEPLOY-001",
            reason=reason,
            # The container-side mount path only — it carries no host layout.
            marker_path=path,
        )
        self.empty = empty


# Observability API (#2679)
#
# ``response_headers`` (when set) is sent with the response by the global
# ``MemoryCloudException`` handler; every other exception sends none.


class ObservabilityNotFoundError(MemoryCloudException):
    """The observability API is switched off or the caller's address is outside
    the allow-list (404).

    The body is the one an unknown path gets (``HTTP-404`` / ``Not Found``), so
    a switched-off API cannot be told apart from no API.
    """

    def __init__(self) -> None:
        super().__init__("Not Found", status_code=404, error_code="HTTP-404")


class ObservabilityResourceNotFoundError(MemoryCloudException):
    """A resource outside the credential's scope, or no such resource (404).

    One body for both, so a credential cannot probe for slugs it may not read.
    """

    def __init__(self) -> None:
        super().__init__(
            "No resource with this id is in the credential's scope",
            status_code=404,
            error_code="resource_not_found",
        )


class ObservabilityRateLimitError(RateLimitError):
    """A credential exceeded its per-minute request budget (429, ``Retry-After: 60``)."""

    def __init__(self) -> None:
        super().__init__("Observation credential rate limit exceeded", retry_after=60)
        self.response_headers = {"Retry-After": "60"}


class PublicMcpUsageStatsRateLimitError(RateLimitError):
    """A workspace read its public endpoint statistics too often (429, ``Retry-After: 60``)."""

    log_level = "warning"

    def __init__(self) -> None:
        super().__init__("Usage statistics rate limit exceeded", retry_after=60)
        self.response_headers = {"Retry-After": "60"}


class PublicMcpUsageStatsUnavailableError(MemoryCloudException):
    """The day counts of the public endpoint statistics could not be read (503)."""

    log_level = "warning"

    def __init__(self) -> None:
        super().__init__(
            "Usage statistics are briefly unavailable. Try again shortly.",
            status_code=503,
            error_code="usage_stats_unavailable",
        )
        self.response_headers = {"Retry-After": "60"}


class SearchDiagnosisTimeoutError(MemoryCloudException):
    """A statement of the search diagnosis hit its timeout (503, #3101)."""

    log_level = "warning"

    def __init__(self) -> None:
        super().__init__(
            "The search diagnosis took too long. Try again later.",
            status_code=503,
            error_code="search_diagnosis_timeout",
        )


class PublicationUsageStatsOwnerRequiredError(MemoryCloudException):
    """The installation-bound statistics are the canonical owner's (403, ``owner_required``).

    For a current member of the workspace who reaches the installation; every
    other caller gets the uniform 404 (#3035).
    """

    log_level = "warning"

    def __init__(self) -> None:
        super().__init__(
            "Only the workspace owner can read the usage statistics.",
            status_code=403,
            error_code="owner_required",
        )


class UnsupportedSchemaVersionError(BadRequestError):
    """The requested ``schema_version`` is not served (400); ``supported`` lists those that are."""

    def __init__(self, requested: int, supported: list[int]) -> None:
        super().__init__(
            f"schema_version {requested} is not supported",
            error_code="unsupported_schema_version",
            supported=supported,
        )


class ManagementRequestTooLargeError(MemoryCloudException):
    """Reject an integration management body before parsing or persistence."""

    def __init__(self) -> None:
        super().__init__("Management request exceeds limit", status_code=413, error_code="MGMT-001")


class ManagedDataLockedError(MemoryCloudException):
    """Authorized callers must finish the feed stop barrier before editing data."""

    log_level: ClassVar[Literal["error", "warning"]] = "warning"

    def __init__(self, mode: str) -> None:
        super().__init__(
            "This data is feed-managed. Finish switching to manual operation before editing or deleting it.",
            status_code=409,
            error_code="SYNC-LOCKED",
            management_mode=mode,
        )


class SyncProtocolError(MemoryCloudException):
    """Canonical exception with the isolated sync protocol's fixed wire errors."""

    log_level: ClassVar[Literal["error", "warning"]] = "warning"

    def __init__(
        self,
        error: Literal[
            "invalid_request",
            "request_too_large",
            "invalid_manifest",
            "invalid_record",
            "run_too_large",
            "too_many_records",
            "invalid_cursor",
            "human_approval_required",
        ],
        status_code: Literal[400, 409, 413] = 400,
        *,
        detail: Mapping[str, int | str] | None = None,
    ) -> None:
        super().__init__(
            "Synchronization request refused", status_code=status_code, error_code=error
        )
        # Keys the worker route adds after ``error`` (#3055: a refused chunk's
        # record, field and reason). Never a value from the request.
        self.wire_detail: dict[str, int | str] = dict(detail or {})


class SyncSchemaUpgradeRunsActive(MemoryCloudException):
    """An installation with an active run keeps its record schema (409, #3055).

    The sender aborts its open runs (or lets them end) and asks again.
    """

    log_level: ClassVar[Literal["error", "warning"]] = "warning"

    def __init__(self) -> None:
        super().__init__(
            "Synchronization runs are active",
            status_code=409,
            error_code="sync_schema_upgrade_runs_active",
        )


class UsageOrderUnconfirmedError(MemoryCloudException):
    """The usage event order is not confirmed yet (503, ``Retry-After: 5``, #3060).

    The server checks its export order after a start (and once a minute);
    until that check succeeds a usage page is not served, so a cursor that is
    valid once the order is confirmed is never answered as expired.
    """

    # Clients retry after ``Retry-After``: the failed check logs one
    # rate-limited ``public_mcp_usage_epoch_check_failed`` warning, so the
    # handler adds no warning per request.
    log_level = "info"

    def __init__(self) -> None:
        super().__init__(
            "The usage events are briefly unavailable. Try again shortly.",
            status_code=503,
            error_code="temporarily_unavailable",
        )
        self.response_headers = {"Retry-After": "5"}


class TemporarilyUnavailableError(MemoryCloudException):
    """The workspace cannot be served right now (503, ``Retry-After: 300``).

    Raised for a plan pause or a capacity lock where the caller is an outsider
    to the workspace: no plan, quota or count details are given.
    """

    def __init__(self) -> None:
        super().__init__(
            "The data is briefly unavailable. Try again later.",
            status_code=503,
            error_code="temporarily_unavailable",
        )
        self.response_headers = {"Retry-After": "300"}
