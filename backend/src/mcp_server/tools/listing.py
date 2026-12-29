"""``list`` and ``changes_since`` — the deterministic read lanes (#1852).

Both resolve the context like every read tool, scope a private context to the
caller's identity-link set, and return bounded envelopes; neither ranks, embeds
or writes (no Hebbian side effect). The SQL lives in ``services.memory_listing``.
"""

from __future__ import annotations

import time
from datetime import datetime
from typing import Any
from uuid import UUID

from mcp.types import TextContent

from mcp_server.tools._errors import _tool_exception_response, is_caller_value_error
from mcp_server.tools._helpers import (
    _budget_error_response,
    _context_response_fields,
    _ContextNotFoundError,
    _dumps,
    _error_response,
    _log_tool_usage,
    _resolve_context_for_read,
    _resolve_context_id,
    _validation_error_response,
    argument_example,
    execute_with_timeout,
    lane_row,
)
from mcp_server.tools.bootstrap import SINCE_FORMS, is_duration, parse_since_value
from services.measurement_service import count_measurements_by_memory
from services.memory_access_event_writer import emit_read_success
from services.memory_listing import (
    CHANGE_CURSOR_RESERVE,
    DEFAULT_LIMIT,
    DIRECTIONS,
    KINDS,
    MAX_LIMIT,
    ORDER_COLUMNS,
    SESSION_KINDS,
    Change,
    ChangeCursor,
    change_item,
    changes_in_session,
    changes_since,
    compile_memory_filters,
    encode_change_cursor,
    list_memories,
    names_turn_type,
    pin_change_cursor,
    read_change_cursor,
)
from services.memory_source import public_source_ref
from utils.datetime import to_utc_iso, utcnow
from utils.event_dates import event_dates_from_details, event_fields
from utils.observed_at import observed_at_from_details, observed_fields
from utils.response_budget import (
    BudgetArgumentError,
    fit_items,
    parse_limit,
    parse_max_chars,
    parse_offset_cursor,
)


def _memory_item(m: Any, *, include_details: bool, measurement_count: int = 0) -> dict[str, Any]:
    item: dict[str, Any] = {
        "memory_id": str(m.id),
        "summary": m.summary,
        "type": m.type,
        "importance": m.importance,
        "scope": m.scope,
        "tags": m.tags or [],
        "delivery_mode": m.delivery_mode,
        "source_type": m.source_type,
        "source_ref": public_source_ref(m.source_ref),  # #3346
        "created_at": to_utc_iso(m.created_at),
        "updated_at": to_utc_iso(m.updated_at),
        "version": m.version,  # #2043
    }
    # #2330: when the fact held, the details form; absent when unset.
    # #2689: its weekday right after it. Then the event's own days with the
    # weekday of event_start, when the memory has them.
    item.update(observed_fields(observed_at_from_details(m.details)))
    start, end, _ = event_dates_from_details(m.details)
    item.update(event_fields(start, end))
    # #3372: absent when the memory carries none.
    if measurement_count > 0:
        item["measurement_count"] = measurement_count
    if include_details:
        item["details"] = m.details
    return item


# #3246: the valid values a since / until error shows in its example. "0d"
# (now) is later than every accepted since but "0d", so the until example still
# works when it is pasted back beside the caller's since.
_SINCE_EXAMPLE = "7d"
_UNTIL_EXAMPLE = "0d"

# list's offset cursor is shorter than the change log's keyset token; one reserve serves both.
CURSOR_RESERVE = CHANGE_CURSOR_RESERVE


def _bound(
    envelope: dict[str, Any], lane: str, max_chars: int, cursor_reserve: int = CURSOR_RESERVE
) -> tuple[dict[str, Any], int]:
    """Keep the ``lane`` prefix that fits ``max_chars``; drop ``details`` first.

    Returns the envelope and how many items were kept, so the caller can point
    ``next_cursor`` at the first item that was cut — a truncated page must not
    skip rows. At least one item is kept even when it alone exceeds the budget.
    """
    items = envelope[lane]
    # Measure against the shell the caller may still grow: the two flags and a
    # continuation cursor are appended after the cut, so reserve their room —
    # a page that fit by a few characters must not overshoot once flagged.
    shell = {**envelope, lane: [], "truncated": True, "details_omitted": True}
    shell["next_cursor"] = "x" * max(len(str(envelope.get("next_cursor") or "")), cursor_reserve)
    budget = max_chars - len(_dumps(shell))
    if fit_items(items, budget) < len(items) and any("details" in it for it in items):
        envelope[lane] = items = [{k: v for k, v in it.items() if k != "details"} for it in items]
        envelope["details_omitted"] = True
    kept = max(1, fit_items(items, budget)) if items else 0
    if kept < len(items):
        envelope[lane] = items[:kept]
        envelope["truncated"] = True
    return envelope, kept


async def handle_list(
    args: dict[str, Any], user_id: str, workspace_id: UUID | None
) -> list[TextContent]:
    """Every live memory of a context matching exact filters, ordered and paged (#1852)."""
    from db.base import get_db

    if "context_id" not in args:
        return _error_response(
            "missing_fields", "Missing required field: context_id", argument="context_id"
        )
    order_by = args.get("order_by", "updated_at")
    direction = args.get("direction", "desc")
    if (
        not isinstance(order_by, str)
        or order_by not in ORDER_COLUMNS
        or not isinstance(direction, str)
        or direction not in DIRECTIONS
    ):
        return _error_response(
            "validation_error",
            f"order_by must be one of {', '.join(ORDER_COLUMNS)} and direction 'asc' or 'desc'.",
        )
    include_details = args.get("include_details", False)
    if not isinstance(include_details, bool):
        return _error_response(
            "validation_error", "include_details must be a boolean.", argument="include_details"
        )
    try:
        limit = parse_limit(args.get("limit"), default=DEFAULT_LIMIT, maximum=MAX_LIMIT)
        offset = parse_offset_cursor(args.get("cursor"))
        max_chars = parse_max_chars(args.get("max_chars"))
    except BudgetArgumentError as e:
        return _budget_error_response(e)
    # #3091: filters.include_turns (a boolean) lists stored conversation
    # turns too; so does a type filter that names their type.
    filters = args.get("filters")
    include_turns = False
    if isinstance(filters, dict) and "include_turns" in filters:
        filters = dict(filters)
        include_turns = filters.pop("include_turns")
        if not isinstance(include_turns, bool):
            return _error_response(
                "validation_error",
                "filters.include_turns must be a boolean.",
                argument="filters.include_turns",
            )
    try:
        # Pure: a bad filter is refused before any database round trip.
        predicates = compile_memory_filters(filters, viewer_user_id=user_id)
    except ValueError as e:
        return _validation_error_response("list", e)
    if isinstance(filters, dict):
        include_turns = include_turns or names_turn_type(filters.get("type"))
    start = time.time()
    async for db in get_db():
        context_id: UUID | None = None
        try:
            context_id = _resolve_context_id(args["context_id"])
            context = await _resolve_context_for_read(db, user_id, context_id, operation="list")
            owner = user_id if context.is_private else None
            page = await execute_with_timeout(
                list_memories(
                    db,
                    context_id=context_id,
                    owner_user_id=owner,
                    predicates=predicates,
                    order_by=order_by,
                    direction=direction,
                    offset=offset,
                    limit=limit,
                    include_turns=include_turns,
                ),
                operation_name="list",
            )
            counts = await count_measurements_by_memory(db, [m.id for m in page.rows])
            await _log_tool_usage(db, user_id, "list", start, 200, context_id, workspace_id)
            envelope: dict[str, Any] = {
                "status": "success",
                "memories": [
                    _memory_item(
                        m,
                        include_details=include_details,
                        measurement_count=counts.get(m.id, 0),
                    )
                    for m in page.rows
                ],
                "count": len(page.rows),
                "total": page.total,
                "has_more": page.has_more,
                "next_cursor": None,
                "order_by": order_by,
                "direction": direction,
                **_context_response_fields(context),
            }
            envelope, kept = _bound(envelope, "memories", max_chars)
            # A cut page continues from the first row that was cut, never from offset+limit.
            envelope["count"] = kept
            if kept < len(page.rows) or page.has_more:
                envelope["has_more"] = True
                envelope["next_cursor"] = str(offset + kept)
            # #3165 (§4.3): the lane's access-event row.
            await emit_read_success("list", user_id=user_id, **lane_row(context, kept, start))
            return [TextContent(type="text", text=_dumps(envelope))]
        except _ContextNotFoundError as e:
            await _log_tool_usage(db, user_id, "list", start, 404, context_id, workspace_id)
            return e.to_response()
        except ValueError as e:
            if not is_caller_value_error(e):
                await _log_tool_usage(db, user_id, "list", start, 500, context_id, workspace_id)
                return _tool_exception_response("list", e)
            await _log_tool_usage(db, user_id, "list", start, 422, context_id, workspace_id)
            return _validation_error_response("list", e)
    return _error_response("internal_error", "Database session unavailable")


def _parse_kinds(kinds_arg: Any, *, session: bool) -> tuple[str, ...] | list[TextContent]:
    """``kinds`` for the change log (``KINDS``) or the revision lane (#2044, #2121).

    The revision lane (``session_id`` or ``by_me``) lists recorded write
    events, so ``superseded`` (an edge, not a recorded write) is dropped from
    it; asking for ``superseded`` alone there is refused. Both list
    ``restored`` (an un-forget by rollback_session or restore_memory, #3216).
    """
    allowed = SESSION_KINDS if session else KINDS
    if kinds_arg is None:
        return allowed
    if (
        not isinstance(kinds_arg, list)
        or not kinds_arg
        or not all(isinstance(k, str) for k in kinds_arg)
    ):
        return _error_response(
            "validation_error",
            f"kinds must be a non-empty subset of {', '.join(allowed)}.",
            argument="kinds",
        )
    known = set(KINDS) | set(SESSION_KINDS)
    picked = tuple(dict.fromkeys(k for k in kinds_arg if k in allowed))
    if any(k not in known for k in kinds_arg) or not picked:
        hint = " (with session_id or by_me: superseded is not a recorded write)" if session else ""
        return _error_response(
            "validation_error",
            f"kinds must be a non-empty subset of {', '.join(allowed)}{hint}.",
            argument="kinds",
        )
    return picked


def _read_cursor_window(cursor: Any) -> ChangeCursor | None:
    """The decoded ``cursor`` argument, or ``None`` (absent or malformed).

    A malformed token is left to the lane, which refuses it with the
    invalid-cursor error as before (#3246).
    """
    if not isinstance(cursor, str) or not cursor:
        return None
    try:
        return read_change_cursor(cursor)
    except ValueError:
        return None


def _keep_first_page_window(
    since: datetime,
    until: datetime | None,
    args: dict[str, Any],
    cursor: ChangeCursor | None,
) -> tuple[datetime, datetime | None]:
    """A duration window on a follow-up page: the first page's window (#3246).

    ``since="7d"`` / ``until="1d"`` are resolved again on every call, so on
    page 2 they are later than on page 1. A cursor issued for a duration
    window carries the instants page 1 resolved them to, and a duration
    argument takes that pinned value; an ISO value is read as given. A cursor
    without a pinned ``since`` (issued before the pin, or for an ISO since)
    still never lets a duration ``since`` pass the cursor's own position: the
    keyset predicate already excludes every row up to it, so the earlier of
    the two returns what page 1's window still held.
    """
    if cursor is None:
        return since, until
    if is_duration(args["since"]):
        if cursor.since is not None:
            since = cursor.since
        elif cursor.at.tzinfo is None:  # an aware position is a forged token
            since = min(since, cursor.at)
    if until is not None and is_duration(args.get("until")) and cursor.until is not None:
        until = cursor.until
    return since, until


def _cursor_reserve(since: datetime | None, until: datetime | None) -> int:
    """Room for a continuation token carrying this pinned window (#3246)."""
    widest = Change(
        memory_id=UUID(int=0),
        kind=max(KINDS + SESSION_KINDS, key=len),
        at=datetime.fromisoformat("9999-12-31T23:59:59.999999"),  # widest naive form
        summary=None,
        superseded_by=None,
    )
    return max(CURSOR_RESERVE, len(encode_change_cursor(widest, since=since, until=until)))


async def handle_changes_since(
    args: dict[str, Any], user_id: str, workspace_id: UUID | None
) -> list[TextContent]:
    """A context's memory change log since a time, oldest first, keyset-paged (#1852)."""
    from db.base import get_db

    if "context_id" not in args:
        return _error_response(
            "missing_fields", "Missing required field: context_id", argument="context_id"
        )
    # #3246: since / until take bootstrap's forms — ISO 8601 (naive = UTC) or
    # '<N>d', N days before now. Both count back from one clock reading, so
    # since="7d", until="1d" is the window from 7 days ago to 1 day ago.
    now = utcnow()
    if not isinstance(args.get("since"), str):
        return _error_response(
            "missing_fields",
            f"Missing required field: since ({SINCE_FORMS})",
            argument="since",
            example=argument_example("changes_since", "since", _SINCE_EXAMPLE),
        )
    until_arg = args.get("until")
    try:
        since_naive = parse_since_value(args["since"], "since", now=now, example=_SINCE_EXAMPLE)
        # An empty until means "until now", as before.
        until_naive = (
            parse_since_value(until_arg, "until", now=now, example=_UNTIL_EXAMPLE)
            if until_arg is not None and until_arg != ""
            else None
        )
    except ValueError as e:
        return _validation_error_response("changes_since", e)
    # #3246: a follow-up page keeps the window its first page resolved, and
    # the order is checked on that window, not on a fresh clock reading.
    since_naive, until_naive = _keep_first_page_window(
        since_naive, until_naive, args, _read_cursor_window(args.get("cursor"))
    )
    # The instants a duration resolved to, pinned in every next_cursor.
    pinned_since = since_naive if is_duration(args["since"]) else None
    pinned_until = until_naive if until_naive is not None and is_duration(until_arg) else None
    if until_naive is not None and until_naive <= since_naive:
        return _error_response("validation_error", "until must be later than since.")
    session_id = args.get("session_id")
    if session_id is not None:
        from api.correlation import validate_correlation_token

        if not isinstance(session_id, str) or validate_correlation_token(session_id) is None:
            return _error_response(
                "validation_error",
                "session_id must be 1-128 characters of A-Z, a-z, 0-9, '.', '_' or '-'.",
                argument="session_id",
            )
    by_me = args.get("by_me")
    if by_me is None:  # omitted or null, like the other optional arguments
        by_me = False
    if not isinstance(by_me, bool):
        return _error_response("validation_error", "by_me must be a boolean.", argument="by_me")
    # #3091: stored conversation turns are left out unless asked for.
    include_turns = args.get("include_turns")
    if include_turns is None:
        include_turns = False
    if not isinstance(include_turns, bool):
        return _error_response(
            "validation_error", "include_turns must be a boolean.", argument="include_turns"
        )
    kinds_or_error = _parse_kinds(args.get("kinds"), session=session_id is not None or by_me)
    if not isinstance(kinds_or_error, tuple):
        return kinds_or_error
    kinds = kinds_or_error
    cursor = args.get("cursor")
    if cursor is not None and not isinstance(cursor, str):
        return _error_response(
            "validation_error",
            "cursor must be the next_cursor of a previous response.",
            argument="cursor",
        )
    try:
        limit = parse_limit(args.get("limit"), default=DEFAULT_LIMIT, maximum=MAX_LIMIT)
        max_chars = parse_max_chars(args.get("max_chars"))
    except BudgetArgumentError as e:
        return _budget_error_response(e)
    start = time.time()
    async for db in get_db():
        context_id: UUID | None = None
        try:
            context_id = _resolve_context_id(args["context_id"])
            context = await _resolve_context_for_read(
                db, user_id, context_id, operation="changes_since"
            )
            owner = user_id if context.is_private else None
            if session_id is not None or by_me:
                from services.session_rollback import addressable_principal, context_role
                from services.write_provenance import caller_principal_linked

                # #2044: the caller's own session (same sub, same agent
                # credential); a context owner may name any. Another
                # principal's session id lists nothing, like an unused one.
                # #2121: by_me is always the caller's own principal, also for
                # an owner (with session_id it narrows that session to them).
                # #2114: a sub linked to the caller's counts as the caller's.
                principal = (
                    await caller_principal_linked(db, user_id)
                    if by_me
                    else await addressable_principal(
                        db, user_id, await context_role(db, user_id, context_id)
                    )
                )
                lane = changes_in_session(
                    db,
                    context_id=context_id,
                    session_id=session_id,
                    principal=principal,
                    owner_user_id=owner,
                    since=since_naive,
                    until=until_naive,
                    kinds=kinds,
                    cursor=cursor or None,
                    limit=limit,
                    include_turns=include_turns,
                )
            else:
                lane = changes_since(
                    db,
                    context_id=context_id,
                    owner_user_id=owner,
                    since=since_naive,
                    until=until_naive,
                    kinds=kinds,
                    cursor=cursor or None,
                    limit=limit,
                    include_turns=include_turns,
                )
            page = await execute_with_timeout(lane, operation_name="changes_since")
            await _log_tool_usage(
                db, user_id, "changes_since", start, 200, context_id, workspace_id
            )
            envelope: dict[str, Any] = {
                "status": "success",
                "changes": [change_item(c) for c in page.changes],
                "count": len(page.changes),
                "has_more": page.next_cursor is not None,
                "next_cursor": (
                    pin_change_cursor(page.next_cursor, since=pinned_since, until=pinned_until)
                    if page.next_cursor is not None
                    else None
                ),
                "since": to_utc_iso(since_naive),
                "until": to_utc_iso(until_naive),
                **({"session_id": session_id} if session_id is not None else {}),
                **({"by_me": True} if by_me else {}),
                **_context_response_fields(context),
            }
            envelope, kept = _bound(
                envelope, "changes", max_chars, _cursor_reserve(pinned_since, pinned_until)
            )
            if kept < len(page.changes):
                # Continue from the last change that was kept, not from the page's end.
                envelope["count"] = kept
                envelope["has_more"] = True
                envelope["next_cursor"] = encode_change_cursor(
                    page.changes[kept - 1], since=pinned_since, until=pinned_until
                )
            # #3165 (§4.3): the lane's access-event row.
            await emit_read_success(
                "changes_since", user_id=user_id, **lane_row(context, kept, start)
            )
            return [TextContent(type="text", text=_dumps(envelope))]
        except _ContextNotFoundError as e:
            await _log_tool_usage(
                db, user_id, "changes_since", start, 404, context_id, workspace_id
            )
            return e.to_response()
        except ValueError as e:
            if not is_caller_value_error(e):
                await _log_tool_usage(
                    db, user_id, "changes_since", start, 500, context_id, workspace_id
                )
                return _tool_exception_response("changes_since", e)
            await _log_tool_usage(
                db, user_id, "changes_since", start, 422, context_id, workspace_id
            )
            return _error_response("validation_error", str(e))
    return _error_response("internal_error", "Database session unavailable")
