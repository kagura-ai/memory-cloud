"""The handlers of the fixed tool set, over the existing services (#3417).

Each one takes its validated arguments, works in the one context of the
workspace the request is confined to, and builds its reply from an explicit list of fields. A failure is
an exception; ``_dispatch`` turns it into the answer.
"""

from __future__ import annotations

import hashlib
import time
from collections.abc import AsyncIterator, Sequence
from contextlib import aclosing, asynccontextmanager
from typing import TYPE_CHECKING, Any
from uuid import UUID

from mcp.types import TextContent
from pydantic import ValidationError
from sqlalchemy import select

from auth.workspace_roles import ACCESS_READ, ACCESS_WRITE, Access
from mcp_server.auth import get_mcp_profile_credential
from mcp_server.tools._constants import REFERENCE_DEFAULT_MAX_CHARS
from mcp_server.tools._errors import is_caller_value_error
from mcp_server.tools._helpers import (
    _ContextNotFoundError,
    _dumps,
    _log_tool_usage,
    _resolve_context,
    _resolve_context_for_read,
    _touch_context_last_used,
    _WriteRoleRefusedError,
    execute_with_timeout,
    get_mcp_credential_default_context,
    get_mcp_key_workspace_scope,
    lane_row,
)
from mcp_server.tools.restricted._models import (
    AppendArguments,
    AppendRequest,
    ArgumentError,
    ListArguments,
    PinArguments,
    ReadArguments,
    SearchArguments,
    TagsArguments,
    describe_problems,
)
from utils.datetime import to_utc_iso
from utils.exceptions import ContentSizeExceededError, MemoryCloudException
from utils.observed_at import observed_at_from_details
from utils.response_budget import DEFAULT_MAX_CHARS, json_chars, parse_offset_cursor

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

TAGS_MAX = 200
# ``delivery_mode`` of a memory that is not pinned.
_NOT_PINNED = ["on_recall", "on_trigger"]


def _workspace() -> UUID:
    """The workspace the request is confined to. ``restricted_refusal`` requires it."""
    workspace_id = get_mcp_key_workspace_scope()
    if workspace_id is None:
        raise RuntimeError("the request is not confined to a workspace")
    return workspace_id


def _context() -> UUID:
    """The one context the request works in. The dispatch refused a call without one."""
    context_id = get_mcp_credential_default_context()
    if context_id is None:
        raise RuntimeError("the request has no context")
    return context_id


async def _only_context(
    named: UUID | None, user_id: str, *, operation: str, access: Access
) -> UUID:
    """The context of a call that takes one: the one of the request (#3435).

    Any other id is an unknown one, also an id of the same workspace. It is not
    looked up, so nothing tells the two apart; the refusal is recorded like
    that of an unknown id.
    """
    from services.memory_access_event_writer import emit_request_deny

    context_id = _context()
    if named is not None and named != context_id:
        await emit_request_deny(operation, user_id, access=access, context_id=named)
        raise _ContextNotFoundError(named, "Context not found or you don't have access to it.")
    return context_id


def _status_code(exc: Exception) -> int:
    """The status the usage row of a failed call carries."""
    if isinstance(exc, ContentSizeExceededError):
        return 413  # a limit of one request, not of the plan
    if isinstance(exc, MemoryCloudException):
        return exc.status_code
    if isinstance(exc, _WriteRoleRefusedError):
        return 403
    if isinstance(exc, _ContextNotFoundError):
        return 404
    return 422 if isinstance(exc, ArgumentError) or is_caller_value_error(exc) else 500


@asynccontextmanager
async def _operation(name: str, user_id: str) -> AsyncIterator[AsyncSession]:
    """The session of one call; the call's usage row, whatever its outcome.

    The row names no context: the newest row with one picks the context whose
    guardrails open the user's other connections.
    """
    from db.base import get_db

    start = time.time()
    status = 500  # of a call that is cancelled
    async with aclosing(get_db()) as sessions:  # type: ignore[type-var]
        async for db in sessions:
            try:
                yield db
                status = 200
            except Exception as exc:
                status = _status_code(exc)
                raise
            finally:
                await _log_tool_usage(db, user_id, name, start, status, None, _workspace())
            return


def _reply(**fields: Any) -> list[TextContent]:
    return [TextContent(type="text", text=_dumps({"status": "success", **fields}))]


def _observed(value: str | None) -> dict[str, str]:
    return {} if value is None else {"observed_at": value}


def _measured(count: int) -> dict[str, int]:
    return {"measurement_count": count} if count else {}


async def _measurement_counts(db: AsyncSession, ids: Sequence[UUID]) -> dict[UUID, int]:
    from services.measurement_service import count_measurements_by_memory

    return await count_measurements_by_memory(db, list(ids))


async def _pinned_ids(db: AsyncSession, ids: Sequence[UUID]) -> set[UUID]:
    """Which of ``ids`` are pinned; the read services return no delivery mode."""
    from models.memory import Memory

    if not ids:
        return set()
    rows = await db.execute(select(Memory.id, Memory.delivery_mode).where(Memory.id.in_(ids)))
    return {memory_id for memory_id, mode in rows if mode == "always"}


def caller_scope_of(client_id: str) -> str:
    """The client as the caller scope of its appends: a digest, not the id itself."""
    return "oc:" + hashlib.sha256(client_id.encode()).hexdigest()[:32]


def derived_summary(content: str) -> str:
    """The summary of an append that names none: the start of its content.

    The results must stay as they are. The summary is part of what tells a
    repeated append from another one, so with a different result the repeat of
    an earlier append would be refused as a reused key.
    """
    from mcp_server.tools.memory import fit_summary

    return fit_summary({"summary": content, "content": content})[0]["summary"].strip()


def _append_request(args: AppendArguments) -> AppendRequest:
    try:
        return AppendRequest(
            type="note",
            summary=derived_summary(args.content) if args.summary is None else args.summary,
            content=args.content,
            tags=args.tags,
            observed_at=args.observed_at,
            observations=args.observations or None,
            idempotency_key=args.idempotency_key,
        )
    except ValidationError as exc:
        raise ArgumentError(describe_problems(exc)) from None


async def append_memory(args: AppendArguments, user_id: str) -> list[TextContent]:
    """Store one memory under the caller's key; a repeat answers with the first write."""
    from services.memory_service import MemoryService

    credential = get_mcp_profile_credential()
    assert credential is not None  # the dispatch saw to it
    async with _operation("append_memory", user_id) as db:
        request = _append_request(args)
        context_id = await _only_context(
            args.context_id, user_id, operation="remember", access=ACCESS_WRITE
        )
        context = await _resolve_context(
            db, user_id, context_id, operation="remember", write_role="create memories"
        )
        stored = await execute_with_timeout(
            MemoryService(db).append_memory(
                request,
                user_id,
                caller_scope=caller_scope_of(credential.client_id),
                client="mcp",
                current_context_id=context_id,
                current_workspace_id=_workspace(),
                key_workspace_id=_workspace(),
            ),
            operation_name="remember",
        )
        await _touch_context_last_used(db, context)
        await db.commit()
    fields: dict[str, Any] = {"memory_id": str(stored.memory_id), "replayed": stored.replayed}
    if stored.measurement_ids:
        fields["measurement_ids"] = [str(measurement) for measurement in stored.measurement_ids]
    return _reply(**fields, **_observed(stored.observed_at))


def _tag_filter(args: SearchArguments | ListArguments) -> dict[str, Any]:
    """The tag filter of a read, as recall and list take it; empty without one."""
    if args.tag_groups is not None:
        return {"tag_groups": args.tag_groups}
    return {"tags": args.tags} if args.tags else {}


async def search_memories(args: SearchArguments, user_id: str) -> list[TextContent]:
    """Search one context. No memory, edge or context row changes."""
    from mcp_server.tools.memory import _bound_list_envelope
    from models.schemas import RecallRequest
    from services.memory_service import MemoryService

    async with _operation("search_memories", user_id) as db:
        context_id = await _only_context(
            args.context_id, user_id, operation="recall", access=ACCESS_READ
        )
        context = await _resolve_context_for_read(db, user_id, context_id, operation="recall")
        request = RecallRequest(query=args.query, k=args.k, filters=_tag_filter(args) or None)
        found = await execute_with_timeout(
            MemoryService(db).recall(
                request,
                user_id=user_id,
                current_context_id=context_id,
                current_workspace_id=_workspace(),
                context_workspace_id=context.workspace_id,
                supersede_acceptance=False,
                learning=False,
                stamp_delivery=False,
                record_access=False,
            ),
            operation_name="recall",
        )
        ids = [row.memory_id for row in found.results]
        pinned = await _pinned_ids(db, ids)
        counts = await _measurement_counts(db, ids)
    results = [
        {
            "memory_id": str(row.memory_id),
            "summary": row.summary,
            "tags": row.tags or [],
            "created_at": to_utc_iso(row.created_at),
            **_observed(row.observed_at),
            "pinned": row.memory_id in pinned,
            **_measured(counts.get(row.memory_id, 0)),
        }
        for row in found.results
    ]
    fields: dict[str, Any] = {"results": results, "count": len(results)}
    if found.confidence is not None:
        fields["confidence"] = found.confidence.level
    if found.degraded:
        fields["degraded"] = True
    # Measured with the flag, so that a cut reply still fits with it.
    fields, cut = _bound_list_envelope(
        {**fields, "truncated": True}, ("results",), DEFAULT_MAX_CHARS
    )
    fields["count"] = len(fields["results"])
    if not cut["results"]:
        del fields["truncated"]
    return _reply(**fields)


async def list_memories(args: ListArguments, user_id: str) -> list[TextContent]:
    """One page of a context, newest first. A pin moves no row between pages."""
    from mcp_server.tools.listing import _bound
    from services import memory_listing
    from services.memory_access_event_writer import emit_read_success

    filters = _tag_filter(args)
    if args.pinned is not None:
        filters["delivery_mode"] = "always" if args.pinned else _NOT_PINNED
    predicates = memory_listing.compile_memory_filters(filters)
    offset = parse_offset_cursor(args.cursor)
    start = time.time()
    async with _operation("list_memories", user_id) as db:
        context_id = await _only_context(
            args.context_id, user_id, operation="list", access=ACCESS_READ
        )
        # The listing itself checks no access.
        context = await _resolve_context_for_read(db, user_id, context_id, operation="list")
        page = await execute_with_timeout(
            memory_listing.list_memories(
                db,
                context_id=context_id,
                owner_user_id=user_id if context.is_private else None,
                predicates=predicates,
                order_by="created_at",
                direction="desc",
                offset=offset,
                limit=args.limit,
                include_turns=False,
            ),
            operation_name="list",
        )
        counts = await _measurement_counts(db, [row.id for row in page.rows])
        fields: dict[str, Any] = {
            "memories": [
                {
                    "memory_id": str(row.id),
                    "summary": row.summary,
                    "tags": row.tags or [],
                    "created_at": to_utc_iso(row.created_at),
                    "updated_at": to_utc_iso(row.updated_at or row.created_at),
                    **_observed(observed_at_from_details(row.details)),
                    "pinned": row.is_pinned,
                    **_measured(counts.get(row.id, 0)),
                }
                for row in page.rows
            ],
            "count": len(page.rows),
            "total": page.total,
            "has_more": page.has_more,
            "next_cursor": None,
        }
        fields, kept = _bound(fields, "memories", DEFAULT_MAX_CHARS)
        # A cut page goes on with the first row that was cut.
        more = kept < len(page.rows) or page.has_more
        fields.pop("truncated", None)
        fields.update(count=kept, has_more=more, next_cursor=str(offset + kept) if more else None)
        await emit_read_success("list", user_id=user_id, **lane_row(context, kept, start))
    return _reply(**fields)


async def read_memory(args: ReadArguments, user_id: str) -> list[TextContent]:
    """One memory with a page of its content. The read is not recorded on it."""
    from mcp_server.tools.memory import _reference_page, _ReferenceOffsetError
    from services.memory_service import MemoryService

    async with _operation("read_memory", user_id) as db:
        found = await execute_with_timeout(
            MemoryService(db).reference(
                args.memory_id,
                user_id,
                record_access=False,
                key_workspace_id=_workspace(),
                context_id=_context(),
            ),
            operation_name="reference",
        )
        pinned = await _pinned_ids(db, [found.memory_id])
        counts = await _measurement_counts(db, [found.memory_id])
        memory: dict[str, Any] = {
            "memory_id": str(found.memory_id),
            "summary": found.summary,
            "content": "",
            "tags": found.tags or [],
            "created_at": to_utc_iso(found.created_at),
            "updated_at": to_utc_iso(found.updated_at),
            **_observed(found.observed_at),
            "pinned": found.memory_id in pinned,
            **_measured(counts.get(found.memory_id, 0)),
        }
        room = REFERENCE_DEFAULT_MAX_CHARS - json_chars({"status": "success", "memory": memory})
        try:
            page = _reference_page(
                "content", found.content or "", args.content_offset, room, progress=True
            )
        except _ReferenceOffsetError as error:
            raise ArgumentError(
                f"content_offset is past the end of content ({error.total} characters)."
            ) from None
    memory["content"] = page["content"]
    if page["content_next_offset"] is not None:
        memory["content_next_offset"] = page["content_next_offset"]
    return _reply(memory=memory)


async def list_memory_tags(args: TagsArguments, user_id: str) -> list[TextContent]:
    """The tags of one context, most used first."""
    from services.context_service import ContextService

    async with _operation("list_memory_tags", user_id) as db:
        context_id = await _only_context(
            args.context_id, user_id, operation="list", access=ACCESS_READ
        )
        await _resolve_context_for_read(db, user_id, context_id, operation="list")
        found = await execute_with_timeout(
            ContextService(db).aggregate_tags(
                user_id,
                context_id,
                # One more than a reply holds tells whether there are more.
                limit=TAGS_MAX + 1,
                key_workspace_id=_workspace(),
            ),
            operation_name="list_tags",
        )
    rows = found["rows"]
    tags = [{"tag": row["tag"], "count": row["count"]} for row in rows[:TAGS_MAX]]
    return _reply(tags=tags, total=len(tags), has_more=len(rows) > TAGS_MAX)


async def set_memory_pin(args: PinArguments, user_id: str) -> list[TextContent]:
    """Pin or unpin one memory; ``changed`` is false when it already was as asked."""
    from services.memory_service import MemoryService

    async with _operation("set_memory_pin", user_id) as db:
        changed = await execute_with_timeout(
            MemoryService(db).set_pinned(
                args.memory_id,
                args.pinned,
                user_id,
                key_workspace_id=_workspace(),
                context_id=_context(),
            ),
            operation_name="update_memory",
        )
    return _reply(memory_id=str(args.memory_id), pinned=args.pinned, changed=changed)
