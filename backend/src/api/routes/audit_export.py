"""Export of the audit trails over HTTP (#3166).

``GET /api/v1/audit/export`` streams the rows of one trail (``audit_logs``,
``operation_history`` or ``access_events``) in a time window as
``kagura-audit-event/1`` JSON lines, oldest first: the same service
(``services.audit_export``), envelope and read row as the export CLI.

Who: a system admin of this ``SYSTEM_ADMIN_MODE`` (``session``: a signed-in
admin; ``service``: the operator console) or the audit reader token
(``AUDIT_READER_TOKEN``, every mode, ``off`` included); see
``auth.audit_reader``. With no reader token set, ``off`` answers 404 before
any credential is read.

The answer is ``application/x-ndjson``: one ``{"type": "event", "cursor": ...,
...envelope}`` line per row, then one ``{"type": "end", ...}`` line. An error
after the first byte cannot change the status: the stream then ends with
``{"type": "error", "code": ...}`` and no ``end`` line.

An answer that discloses rows stores one ``audit_export_read`` row, committed
before the first byte (fail closed); an empty window stores none. At most
``EXPORT_SLOTS`` exports run at once per process; another one answers 429.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from datetime import datetime
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Query
from sqlalchemy.exc import SQLAlchemyError
from starlette.responses import StreamingResponse
from starlette.types import Receive, Scope, Send

from api.routes.admin_audit_logs import ZonedDatetime
from auth.audit_reader import AuditExportPrincipal, is_audit_reader_principal
from auth.system_admin_mode import is_operator_principal
from services import audit_export
from services.audit_envelope import TRAILS, Trail
from services.audit_log_catalog import AUDIT_CATEGORIES, AuditCategory
from utils.exceptions import MemoryCloudException, RateLimitError
from utils.logger import get_logger

logger = get_logger(__name__)

router = APIRouter(prefix="/audit", tags=["audit-export"])

MEDIA_TYPE = "application/x-ndjson"
# Concurrent exports per process; another one answers 429.
EXPORT_SLOTS = 2
RETRY_AFTER_SECONDS = 30


class _ExportsBusyError(RateLimitError):
    """Both export slots are taken (429 RATE-001 with a ``Retry-After`` header).

    The global handler sends only ``response_headers``; ``details.retry_after``
    in the body alone would not reach a client that backs off on the header.
    """

    def __init__(self) -> None:
        super().__init__(
            "Too many audit exports are running; retry later",
            retry_after=RETRY_AFTER_SECONDS,
            reason="audit_export_concurrency",
        )
        self.response_headers = {"Retry-After": str(RETRY_AFTER_SECONDS)}


class _Slots:
    """A count of running exports (one event loop per process, no awaits inside)."""

    def __init__(self, size: int) -> None:
        self.size = size
        self.used = 0

    def take(self) -> _Permit:
        if self.used >= self.size:
            raise _ExportsBusyError()
        self.used += 1
        return _Permit(self)


class _Permit:
    """One taken slot; ``release`` may be called more than once."""

    def __init__(self, slots: _Slots) -> None:
        self._slots: _Slots | None = slots

    def release(self) -> None:
        if self._slots is not None:
            self._slots.used -= 1
            self._slots = None


_slots = _Slots(EXPORT_SLOTS)


class _ExportResponse(StreamingResponse):
    """A streamed export that gives its slot back when the response ends, however it ends."""

    def __init__(self, content: AsyncIterator[str], permit: _Permit) -> None:
        super().__init__(content, media_type=MEDIA_TYPE, headers={"Cache-Control": "no-store"})
        self._permit = permit

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            self._permit.release()


def _line(obj: dict[str, Any]) -> str:
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=True) + "\n"


def _via(principal: dict[str, Any]) -> str:
    if is_audit_reader_principal(principal):
        return "audit_reader"
    if is_operator_principal(principal):
        return "operator"
    return "session"


def _error_code(exc: Exception) -> str:
    if isinstance(exc, MemoryCloudException):
        return exc.error_code
    if isinstance(exc, SQLAlchemyError):
        return "DB-002"
    return "INTERNAL"


async def _stream(
    window: audit_export.ExportWindow,
    after: audit_export.Cursor | None,
    *,
    max_rows: int,
    via: str,
    permit: _Permit,
) -> AsyncIterator[str]:
    rows = 0
    last_cursor: str | None = None
    try:
        async for batch in audit_export.export_batches(
            window, after=after, max_rows=max_rows, include_query_hash=True
        ):
            rows += len(batch)
            last_cursor = batch[-1]["cursor"]
            yield "".join(_line(event) for event in batch)
        end = await audit_export.end_line(
            window, rows=rows, last_cursor=last_cursor, max_rows=max_rows
        )
        yield _line(end)
        logger.info(
            "audit_export_finished",
            trail=window.trail,
            rows=rows,
            complete=end["complete"],
            via=via,
        )
    except Exception as exc:  # noqa: BLE001 - the status is sent: end the stream with an error line
        logger.error("audit_export_failed", trail=window.trail, rows=rows, error=type(exc).__name__)
        yield _line({"type": "error", "code": _error_code(exc)})
    finally:
        permit.release()


async def _single(line: dict[str, Any], permit: _Permit) -> AsyncIterator[str]:
    try:
        yield _line(line)
    finally:
        permit.release()


def _description() -> str:
    return "\n".join(
        [
            "The rows of one audit trail in a time window as JSON lines "
            "(`application/x-ndjson`), oldest first, in the `kagura-audit-event/1` "
            "envelope: identifiers only, never an e-mail address, IP address, user "
            "agent, name or typed text (docs/ops/audit-trails.md).",
            "",
            "Callers: a system admin of this deployment's `SYSTEM_ADMIN_MODE`, or the "
            "audit reader token (`Authorization: Bearer <AUDIT_READER_TOKEN>`), which "
            "this route alone accepts, in every mode.",
            "",
            'Each event line carries `"type": "event"` and a `cursor` (the position '
            "after that row). The last line is "
            '`{"type":"end","window_end":...,"next_cursor":...,"complete":...,"rows":...}`. '
            "`window_end` is the end actually used, at most `to`: it is held back while "
            "a transaction that may still write into the window is open. When "
            "`complete` is true, start the next window at `window_end`; when false, "
            "`max_rows` was reached: call again with the same `from` / `to` and "
            "`cursor=<next_cursor>`. A broken stream resumes from the `cursor` of its "
            "last complete line. An error after the first byte ends the stream with "
            '`{"type":"error","code":...}` and no end line.',
            "",
            "An answer with at least one row stores one `audit_export_read` row "
            "(category `audit_read`) before the first line; an empty window stores "
            "none. These rows come back in the next `audit_logs` export: ask for the "
            "other categories to leave them out. At most "
            f"{EXPORT_SLOTS} exports run at once per API process; another answers 429.",
        ]
    )


@router.get(
    "/export",
    summary="Export an audit trail as JSON lines",
    description=_description(),
    response_class=StreamingResponse,
    responses={
        200: {
            "description": "Event lines, then one end line (or an error line).",
            "content": {MEDIA_TYPE: {"schema": {"type": "string"}}},
        },
        429: {"description": f"{EXPORT_SLOTS} exports are already running on this process."},
    },
)
async def export_audit_trail(
    principal: AuditExportPrincipal,
    trail: Trail = Query(description="`" + "`, `".join(TRAILS) + "`."),
    from_: ZonedDatetime = Query(
        alias="from", description="Rows at or after this time. ISO 8601 with a zone."
    ),
    to: ZonedDatetime = Query(
        description="Rows before this time (the end used may be earlier: `window_end`). "
        "ISO 8601 with a zone."
    ),
    workspace_id: UUID | None = Query(
        default=None,
        description="One workspace (`operation_history` and `access_events` only).",
    ),
    category: list[AuditCategory] | None = Query(
        default=None,
        description="Repeatable, `audit_logs` only: these catalog categories ("
        + ", ".join(f"`{c}`" for c in AUDIT_CATEGORIES)
        + ").",
    ),
    cursor: str | None = Query(
        default=None,
        min_length=1,
        max_length=audit_export.MAX_CURSOR_CHARS,
        description="Resume after this cursor (an event line's `cursor` or `next_cursor`).",
    ),
    max_rows: int = Query(
        default=audit_export.DEFAULT_MAX_ROWS,
        ge=1,
        le=audit_export.MAX_ROWS_LIMIT,
        description="Rows in this answer.",
    ),
) -> StreamingResponse:
    start: datetime = from_
    audit_export.validate_request(trail, start, to, workspace_id=workspace_id, categories=category)
    after = audit_export.decode_cursor(cursor, trail, start=start) if cursor is not None else None
    via = _via(principal)
    permit = _slots.take()
    try:
        window = await audit_export.open_window(
            trail, start, to, workspace_id=workspace_id, categories=category
        )
        if not await audit_export.has_rows(window, after=after):
            end = await audit_export.end_line(window, rows=0, last_cursor=None, max_rows=max_rows)
            logger.info("audit_export_finished", trail=trail, rows=0, complete=True, via=via)
            return _ExportResponse(_single(end, permit), permit)
        # Fail closed: the read is stored and committed before the first byte.
        actor_id = str(principal["user_id"])
        await audit_export.store_export_read(
            window,
            actor_id=actor_id,
            actor_email=str(principal.get("email") or actor_id),
            via=via,
            cursor_given=cursor is not None,
            max_rows=max_rows,
        )
        return _ExportResponse(
            _stream(window, after, max_rows=max_rows, via=via, permit=permit), permit
        )
    except BaseException:
        permit.release()
        raise
