"""Date arguments a caller can correct without a second call (#3246).

``changes_since`` takes the forms ``bootstrap``'s ``since`` takes (ISO 8601 or
``'<N>d'``) for ``since`` and ``until``; a refused date argument of
``changes_since``, ``bootstrap``, ``list`` or ``recall`` names the accepted
forms and carries ``argument`` and an ``example`` with a valid value, in the
shape ``context_id_required`` uses. The filters of ``list`` / ``recall`` still
take ISO 8601 only.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from db.lance_store import _build_date_clauses, extract_event_bounds, extract_observed_bounds
from db.qdrant import _build_date_filter_conditions
from mcp_server.tools._helpers import argument_example
from mcp_server.tools.bootstrap import SINCE_FORMS, handle_bootstrap, parse_since_value
from mcp_server.tools.listing import handle_changes_since, handle_list
from mcp_server.tools.memory import handle_recall
from mcp_server.tools.session_rollback import handle_rollback_session
from services.memory_listing import (
    Change,
    compile_memory_filters,
    encode_change_cursor,
    read_change_cursor,
)
from utils.datetime import DateArgumentError, parse_datetime_filter, utcnow
from utils.event_dates import parse_event_bound
from utils.observed_at import parse_observed_bound

CTX = "00000000-0000-4000-8000-000000000001"
# A refused value that must never reach an example or an argument name.
_SECRET = "hunter2-not-a-date"

DATETIME_FILTERS = ("created_after", "created_before", "updated_after", "updated_before")
DAY_FILTERS = ("observed_after", "observed_before", "event_after", "event_before")
DATE_FILTERS = DATETIME_FILTERS + DAY_FILTERS


async def _err(handler, args: dict) -> dict:
    (block,) = await handler(args, "user-1", None)
    return json.loads(block.text)


async def _changes_call(args: dict, now: datetime | None = None) -> tuple[dict, AsyncMock]:
    """``changes_since`` with the database mocked; returns the reply and the lane.

    ``now``: the handler's clock reading (default: the real clock).
    """
    from mcp_server.tools import listing
    from services.memory_listing import ChangePage

    db = MagicMock()

    async def get_db() -> AsyncIterator[object]:
        yield db

    lane = AsyncMock(return_value=ChangePage(changes=[], next_cursor=None))
    context = MagicMock(id=uuid.UUID(CTX), is_private=False)
    with (
        patch("db.base.get_db", get_db),
        patch.object(listing, "_resolve_context_for_read", AsyncMock(return_value=context)),
        patch.object(listing, "_context_response_fields", lambda _c: {}),
        patch.object(listing, "_log_tool_usage", AsyncMock()),
        patch.object(listing, "changes_since", lane),
        patch.object(listing, "utcnow", (lambda: now) if now is not None else utcnow),
    ):
        (block,) = await handle_changes_since({"context_id": CTX, **args}, "caller", None)
    return json.loads(block.text), lane


def _close(a: datetime, b: datetime) -> bool:
    return abs(a - b) < timedelta(seconds=5)


# ------------------------------------------------- changes_since: accepted


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("since", "days"),
    [("7d", 7), ("0d", 0), ("999d", 999), (" 30D ", 30), ("1d", 1)],
)
async def test_changes_since_takes_a_duration_for_since(since, days):
    payload, lane = await _changes_call({"since": since})
    assert payload["status"] == "success"
    kwargs = lane.await_args.kwargs
    assert _close(kwargs["since"], utcnow() - timedelta(days=days))
    assert kwargs["until"] is None
    assert payload["until"] is None
    # The reply echoes the resolved time, not the duration.
    assert payload["since"].endswith("Z") and payload["since"] != since


@pytest.mark.asyncio
async def test_changes_since_takes_a_duration_for_until():
    payload, lane = await _changes_call({"since": "7d", "until": "1d"})
    assert payload["status"] == "success"
    kwargs = lane.await_args.kwargs
    assert _close(kwargs["since"], utcnow() - timedelta(days=7))
    assert _close(kwargs["until"], utcnow() - timedelta(days=1))
    # One clock reading: exactly six days apart.
    assert kwargs["until"] - kwargs["since"] == timedelta(days=6)


@pytest.mark.asyncio
async def test_changes_since_mixes_a_duration_and_iso():
    payload, lane = await _changes_call({"since": "2020-01-01T00:00:00Z", "until": "0d"})
    assert payload["status"] == "success"
    kwargs = lane.await_args.kwargs
    assert kwargs["since"] == datetime(2020, 1, 1)
    assert _close(kwargs["until"], utcnow())


@pytest.mark.asyncio
async def test_a_duration_answers_like_the_equivalent_iso_timestamp():
    by_duration, lane_d = await _changes_call({"since": "7d"})
    resolved = lane_d.await_args.kwargs["since"]
    by_iso, lane_i = await _changes_call({"since": by_duration["since"]})
    assert by_iso["status"] == "success"
    # The echoed timestamp is the same instant, to the microsecond.
    assert lane_i.await_args.kwargs["since"] == resolved
    assert by_iso["since"] == by_duration["since"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("args", "since", "until", "echo_since", "echo_until"),
    [
        (
            {"since": "2026-10-01T00:00:00Z"},
            datetime(2026, 10, 1),
            None,
            "2026-10-01T00:00:00Z",
            None,
        ),
        (
            {"since": "2026-10-01T09:00:00+09:00", "until": "2026-10-02"},
            datetime(2026, 10, 1),
            datetime(2026, 10, 2),
            "2026-10-01T00:00:00Z",
            "2026-10-02T00:00:00Z",
        ),
        # An empty until still means "until now".
        ({"since": "2026-10-01T00:00:00", "until": ""}, datetime(2026, 10, 1), None, None, None),
    ],
)
async def test_iso_8601_is_read_as_before(args, since, until, echo_since, echo_until):
    payload, lane = await _changes_call(args)
    assert payload["status"] == "success"
    assert lane.await_args.kwargs["since"] == since
    assert lane.await_args.kwargs["until"] == until
    if echo_since is not None:
        assert payload["since"] == echo_since
    assert payload["until"] == echo_until


# ------------------------------------------------- changes_since: refused


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["since", "until"])
@pytest.mark.parametrize("value", ["24h", "1w", "1000d", "yesterday", "7", "d7", _SECRET])
async def test_changes_since_refuses_other_forms_with_an_example(name, value):
    args = {"since": "2026-10-01T00:00:00Z", name: value} if name == "until" else {name: value}
    payload = await _err(handle_changes_since, {"context_id": CTX, **args})
    assert payload["error"] == "validation_error"
    assert SINCE_FORMS in payload["message"]
    assert payload["argument"] == name
    # A fixed valid call: the refused value is never echoed into it.
    valid = "7d" if name == "since" else "0d"
    assert payload["example"] == f'changes_since(..., {name}="{valid}")'


@pytest.mark.asyncio
async def test_an_empty_since_is_refused_not_defaulted():
    """since stays required on changes_since; only bootstrap defaults it to 7 days."""
    payload = await _err(handle_changes_since, {"context_id": CTX, "since": ""})
    assert payload["error"] == "validation_error"
    assert payload["argument"] == "since"
    assert payload["example"] == 'changes_since(..., since="7d")'


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [7, ["7d"], {"days": 7}, True])
async def test_changes_since_refuses_a_non_string_until(value):
    payload = await _err(handle_changes_since, {"context_id": CTX, "since": "7d", "until": value})
    assert payload["error"] == "validation_error"
    assert SINCE_FORMS in payload["message"]
    assert payload["argument"] == "until"
    assert payload["example"] == 'changes_since(..., until="0d")'


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [None, 7, ["7d"]])
async def test_a_missing_since_names_the_forms_and_an_example(value):
    args: dict[str, Any] = {"context_id": CTX}
    if value is not None:
        args["since"] = value
    payload = await _err(handle_changes_since, args)
    assert payload["error"] == "missing_fields"  # the code is unchanged
    assert SINCE_FORMS in payload["message"]
    assert payload["argument"] == "since"
    assert payload["example"] == 'changes_since(..., since="7d")'


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "args",
    [
        {"since": "1d", "until": "7d"},
        {"since": "0d", "until": "0d"},
        {"since": "2026-10-02T00:00:00Z", "until": "2026-10-01T00:00:00Z"},
        {"since": "0d", "until": "2020-01-01T00:00:00Z"},
    ],
)
async def test_since_must_be_earlier_than_until(args):
    payload = await _err(handle_changes_since, {"context_id": CTX, **args})
    assert payload["error"] == "validation_error"
    assert payload["message"] == "until must be later than since."
    # Two arguments disagree: no single one is named.
    assert "argument" not in payload


# ------------------------------------------------- bootstrap shares the grammar


@pytest.mark.asyncio
async def test_bootstrap_since_error_carries_the_same_example():
    payload = await _err(handle_bootstrap, {"context_id": CTX, "since": "24h"})
    assert payload["error"] == "validation_error"
    assert SINCE_FORMS in payload["message"]
    assert payload["argument"] == "since"
    assert payload["example"] == 'bootstrap(..., since="7d")'


def test_parse_since_value_has_no_default():
    with pytest.raises(DateArgumentError):
        parse_since_value("", "since")
    with pytest.raises(DateArgumentError):
        parse_since_value(None, "until", example="1d")


# ------------------------------------------------- list / recall filters


@pytest.mark.parametrize("key", DATE_FILTERS)
@pytest.mark.parametrize("value", [_SECRET, 20240307, True, "7d"])
def test_every_date_filter_raises_a_date_argument_error(key, value):
    """The filters keep ISO 8601 only: a duration is refused like any other text."""
    with pytest.raises(DateArgumentError) as excinfo:
        compile_memory_filters({key: value})
    exc = excinfo.value
    assert exc.argument == f"filters.{key}"
    assert "ISO 8601" in str(exc) and "2024-03-07" in str(exc)
    assert _SECRET not in exc.example


@pytest.mark.parametrize("key", DATE_FILTERS)
def test_every_example_is_a_valid_value(key):
    with pytest.raises(DateArgumentError) as excinfo:
        compile_memory_filters({key: _SECRET})
    example = excinfo.value.example
    # The example passes the same parser that refused the value.
    assert compile_memory_filters({key: example})
    if key in DATETIME_FILTERS:
        parse_datetime_filter(example, key)
    elif key.startswith("observed"):
        parse_observed_bound(example, key)
    else:
        parse_event_bound(example, key)


@pytest.mark.parametrize("key", DATETIME_FILTERS)
def test_the_vector_store_filters_raise_the_same_error(key):
    for build in (_build_date_filter_conditions, _build_date_clauses):
        with pytest.raises(DateArgumentError) as excinfo:
            build({key: _SECRET})
        assert excinfo.value.argument == f"filters.{key}"


@pytest.mark.parametrize("key", DAY_FILTERS)
def test_the_vector_store_day_bounds_raise_the_same_error(key):
    extract = extract_observed_bounds if key.startswith("observed") else extract_event_bounds
    for build in (_build_date_filter_conditions, extract):
        with pytest.raises(DateArgumentError) as excinfo:
            build({key: _SECRET})
        assert excinfo.value.argument == f"filters.{key}"


def test_the_existing_messages_keep_their_prefix():
    """The text before the named forms is the one callers already saw."""
    with pytest.raises(DateArgumentError, match=r"^Invalid datetime for created_after: "):
        parse_datetime_filter("x", "created_after")
    with pytest.raises(DateArgumentError, match=r"^created_after must be an ISO 8601"):
        parse_datetime_filter(5, "created_after")
    with pytest.raises(DateArgumentError, match=r"^observed_after must be an ISO 8601 date"):
        parse_observed_bound("x", "observed_after")
    with pytest.raises(DateArgumentError, match=r"^event_before must be an ISO 8601 date"):
        parse_event_bound("x", "event_before")


@pytest.mark.asyncio
@pytest.mark.parametrize("key", DATE_FILTERS)
async def test_list_date_filter_error_carries_argument_and_example(key):
    payload = await _err(handle_list, {"context_id": CTX, "filters": {key: _SECRET}})
    assert payload["error"] == "validation_error"
    assert "ISO 8601" in payload["message"] and "2024-03-07" in payload["message"]
    assert payload["argument"] == f"filters.{key}"
    example = "2024-03-07T10:00:00Z" if key in DATETIME_FILTERS else "2024-03-07"
    assert payload["example"] == f'list(..., filters={{"{key}": "{example}"}})'
    assert _SECRET not in payload["example"]


@pytest.mark.asyncio
async def test_list_refuses_a_duration_filter():
    payload = await _err(handle_list, {"context_id": CTX, "filters": {"created_after": "7d"}})
    assert payload["error"] == "validation_error"
    assert payload["argument"] == "filters.created_after"


@pytest.mark.asyncio
async def test_other_list_filter_errors_name_no_argument():
    payload = await _err(handle_list, {"context_id": CTX, "filters": {"tags_match": "some"}})
    assert payload["error"] == "validation_error"
    assert "argument" not in payload and "example" not in payload


@contextmanager
def _patched_recall(service_recall: AsyncMock):
    db = AsyncMock()

    async def get_db():
        yield db

    ctx = SimpleNamespace(
        id=uuid.uuid4(), name="ctx", last_used_at=None, workspace_id=uuid.uuid4(), is_private=False
    )
    service = MagicMock()
    service.recall = service_recall
    with (
        patch("db.base.get_db", new=get_db),
        patch(
            "mcp_server.tools.memory._resolve_context_for_read",
            new=AsyncMock(return_value=ctx),
        ),
        patch("mcp_server.tools.memory._context_response_fields", return_value={}),
        patch("mcp_server.tools.memory._log_tool_usage", new=AsyncMock()) as log_mock,
        patch("services.memory_service.MemoryService", new=MagicMock(return_value=service)),
    ):
        yield log_mock


@pytest.mark.asyncio
@pytest.mark.parametrize("key", DATE_FILTERS)
async def test_recall_date_filter_error_carries_argument_and_example(key):
    filters = {key: _SECRET}

    async def search(*_args: Any, **_kwargs: Any):
        # The vector store's filter builder, as the search reaches it.
        _build_date_filter_conditions(filters)

    with _patched_recall(AsyncMock(side_effect=search)) as log_mock:
        (block,) = await handle_recall(
            {"query": "q", "context_id": str(uuid.uuid4()), "filters": filters},
            user_id="u1",
            workspace_id=None,
        )
    payload = json.loads(block.text)
    assert payload["error"] == "validation_error"
    assert payload["argument"] == f"filters.{key}"
    assert payload["example"].startswith(f'recall(..., filters={{"{key}": "2024-03-07')
    assert _SECRET not in payload["example"]
    assert log_mock.await_args.args[4] == 422  # a caller error, not a server fault


# ------------------------------------------------- the example's shape


@pytest.mark.parametrize(
    ("tool", "argument", "value", "expected"),
    [
        ("changes_since", "since", "7d", 'changes_since(..., since="7d")'),
        (
            "list",
            "filters.event_after",
            "2024-03-07",
            'list(..., filters={"event_after": "2024-03-07"})',
        ),
    ],
)
def test_argument_example_follows_context_id_required(tool, argument, value, expected):
    # context_id_required: f'{tool_name}(..., context_id="<uuid-from-list_contexts>")'
    assert argument_example(tool, argument, value) == expected


# ------------------------------------------------- paging with a duration


T0 = datetime(2026, 10, 10, 12, 0, 0)


def _cursor_at(at: datetime) -> str:
    return encode_change_cursor(
        Change(memory_id=uuid.uuid4(), kind="updated", at=at, summary="s", superseded_by=None)
    )


@pytest.mark.asyncio
async def test_a_duration_since_never_moves_past_the_cursor():
    """Page 2 of since="7d", sent later, still returns the rows page 1's window held.

    Page 1 at T0 covers [T0-7d, …) and stops at a row one minute after T0-7d.
    Page 2, ten minutes later, re-resolves "7d" to T0-7d+10min; without the
    floor the rows between the cursor and that instant would be on no page.
    """
    cursor_at = T0 - timedelta(days=7) + timedelta(minutes=1)
    later = T0 + timedelta(minutes=10)
    payload, lane = await _changes_call({"since": "7d", "cursor": _cursor_at(cursor_at)}, now=later)
    assert payload["status"] == "success"
    assert lane.await_args.kwargs["since"] == cursor_at
    assert lane.await_args.kwargs["cursor"] is not None


@pytest.mark.asyncio
async def test_a_cursor_later_than_a_duration_since_leaves_it():
    cursor_at = T0 - timedelta(days=1)
    _payload, lane = await _changes_call({"since": "7d", "cursor": _cursor_at(cursor_at)}, now=T0)
    assert lane.await_args.kwargs["since"] == T0 - timedelta(days=7)


@pytest.mark.asyncio
async def test_an_iso_since_is_never_lowered_by_a_cursor():
    """ISO behaviour is unchanged, even for a cursor older than the window."""
    _payload, lane = await _changes_call(
        {"since": "2026-10-01T00:00:00Z", "cursor": _cursor_at(datetime(2020, 1, 1))}, now=T0
    )
    assert lane.await_args.kwargs["since"] == datetime(2026, 10, 1)


@pytest.mark.asyncio
async def test_a_malformed_cursor_reaches_the_lane_unchanged():
    _payload, lane = await _changes_call({"since": "7d", "cursor": "not-a-cursor"}, now=T0)
    assert lane.await_args.kwargs["since"] == T0 - timedelta(days=7)
    assert lane.await_args.kwargs["cursor"] == "not-a-cursor"


# ------------------------------------------------- out of the datetime range


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("args", "name"),
    [
        ({"since": "0001-01-01T00:00:00+01:00"}, "since"),
        ({"since": "7d", "until": "9999-12-31T23:59:59-01:00"}, "until"),
    ],
)
async def test_changes_since_refuses_a_value_out_of_range(args, name):
    """A validation_error with an example, not a server failure."""
    payload = await _err(handle_changes_since, {"context_id": CTX, **args})
    assert payload["error"] == "validation_error"
    assert payload["argument"] == name
    assert "out of range" in payload["message"] and SINCE_FORMS in payload["message"]
    assert "example" in payload


@pytest.mark.asyncio
async def test_bootstrap_refuses_a_since_out_of_range():
    payload = await _err(
        handle_bootstrap, {"context_id": CTX, "since": "0001-01-01T00:00:00+01:00"}
    )
    assert payload["error"] == "validation_error"
    assert payload["argument"] == "since"
    assert payload["example"] == 'bootstrap(..., since="7d")'


@pytest.mark.parametrize("key", DATETIME_FILTERS)
@pytest.mark.parametrize("value", ["0001-01-01T00:00:00+01:00", "9999-12-31T23:59:59-01:00"])
def test_a_datetime_filter_out_of_range_is_a_date_argument_error(key, value):
    with pytest.raises(DateArgumentError) as excinfo:
        compile_memory_filters({key: value})
    assert excinfo.value.argument == f"filters.{key}"
    for build in (_build_date_filter_conditions, _build_date_clauses):
        with pytest.raises(DateArgumentError):
            build({key: value})


# ------------------------------------------------- rollback_session (ISO 8601 only)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("args", "name"),
    [
        ({"since": _SECRET}, "since"),
        ({"since": "7d"}, "since"),  # no durations on the destructive tool
        ({"since": 5}, "since"),
        ({"since": "2026-10-01T00:00:00Z", "until": _SECRET}, "until"),
        ({"since": "2026-10-01T00:00:00Z", "until": 5}, "until"),
        ({"since": "0001-01-01T00:00:00+05:00"}, "since"),
        ({"since": "2026-10-01T00:00:00Z", "until": "9999-12-31T23:59:59-05:00"}, "until"),
    ],
)
async def test_rollback_session_date_error_carries_argument_and_example(args, name):
    payload = await _err(handle_rollback_session, {"context_id": CTX, **args})
    assert payload["error"] == "validation_error"
    assert "ISO 8601" in payload["message"] and "2024-03-07" in payload["message"]
    assert payload["argument"] == name
    assert payload["example"] == f'rollback_session(..., {name}="2024-03-07T10:00:00Z")'


# ------------------------------------------------- other single-argument errors


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("handler", "args", "name"),
    [
        (handle_changes_since, {"since": "7d", "limit": "x"}, "limit"),
        (handle_changes_since, {"since": "7d", "max_chars": 1}, "max_chars"),
        (handle_changes_since, {"since": "7d", "by_me": "x"}, "by_me"),
        (handle_list, {"cursor": "x"}, "cursor"),
        (handle_list, {"limit": "x"}, "limit"),
        (handle_bootstrap, {"include_turns": "yes"}, "include_turns"),
        (handle_bootstrap, {"max_chars": 1}, "max_chars"),
    ],
)
async def test_a_single_failing_argument_is_named_without_an_example(handler, args, name):
    payload = await _err(handler, {"context_id": CTX, **args})
    assert payload["error"] == "validation_error"
    assert payload["argument"] == name
    assert "example" not in payload


# ------------------------------------------------- the window pinned in the cursor


def _change(at: datetime, summary: str = "s") -> Change:
    return Change(
        memory_id=uuid.uuid4(), kind="updated", at=at, summary=summary, superseded_by=None
    )


async def _paged_call(
    args: dict, now: datetime, changes: list[Change], *, more: bool = True
) -> tuple[dict, AsyncMock]:
    """``changes_since`` whose lane returns ``changes`` and, with ``more``, a cursor.

    The lane decodes the cursor it is handed, as the real lanes do, so a
    malformed token is refused the way the database lane refuses it.
    """
    from mcp_server.tools import listing
    from services.memory_listing import ChangePage, decode_change_cursor

    db = MagicMock()

    async def get_db() -> AsyncIterator[object]:
        yield db

    async def lane_fn(*_a: Any, **kw: Any) -> ChangePage:
        if kw.get("cursor"):
            decode_change_cursor(kw["cursor"])
        nxt = encode_change_cursor(changes[-1]) if more and changes else None
        return ChangePage(changes=changes, next_cursor=nxt)

    lane = AsyncMock(side_effect=lane_fn)
    context = MagicMock(id=uuid.UUID(CTX), is_private=False)
    with (
        patch("db.base.get_db", get_db),
        patch.object(listing, "_resolve_context_for_read", AsyncMock(return_value=context)),
        patch.object(listing, "_context_response_fields", lambda _c: {}),
        patch.object(listing, "_log_tool_usage", AsyncMock()),
        patch.object(listing, "emit_read_success", AsyncMock()),
        patch.object(listing, "changes_since", lane),
        patch.object(listing, "utcnow", lambda: now),
    ):
        (block,) = await handle_changes_since({"context_id": CTX, **args}, "caller", None)
    return json.loads(block.text), lane


def _raw_cursor(raw: str) -> str:
    import base64

    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


@pytest.mark.asyncio
async def test_a_duration_since_keeps_page_ones_order_against_an_iso_until():
    """Page 2 of since="7d" with an ISO until 30 s after page 1's since, sent 40 s later.

    "7d" re-resolved on page 2 lies past until; the order is checked on the
    first page's window, so the remaining rows are delivered.
    """
    since_1 = T0 - timedelta(days=7)
    args = {"since": "7d", "until": (since_1 + timedelta(seconds=30)).isoformat() + "Z"}
    page1, _lane = await _paged_call(args, T0, [_change(since_1 + timedelta(seconds=10))])
    assert page1["status"] == "success" and page1["has_more"] is True
    later = T0 + timedelta(seconds=40)
    page2, lane = await _paged_call(
        {**args, "cursor": page1["next_cursor"]}, later, [_change(since_1 + timedelta(seconds=20))]
    )
    assert page2["status"] == "success", page2
    assert lane.await_args.kwargs["since"] == since_1
    assert page2["since"] == page1["since"]


@pytest.mark.asyncio
async def test_a_duration_until_stays_where_page_one_put_it():
    """until="1d" resolves on page 1 only; page 2, an hour later, keeps its end."""
    args = {"since": "7d", "until": "1d"}
    page1, lane1 = await _paged_call(args, T0, [_change(T0 - timedelta(days=6))])
    assert lane1.await_args.kwargs["until"] == T0 - timedelta(days=1)
    later = T0 + timedelta(hours=1)
    page2, lane2 = await _paged_call(
        {**args, "cursor": page1["next_cursor"]}, later, [_change(T0 - timedelta(days=5))]
    )
    assert page2["status"] == "success", page2
    assert lane2.await_args.kwargs["until"] == T0 - timedelta(days=1)
    assert lane2.await_args.kwargs["since"] == T0 - timedelta(days=7)
    assert (page2["since"], page2["until"]) == (page1["since"], page1["until"])
    # Page 2's own cursor carries the same window to page 3.
    pinned = read_change_cursor(page2["next_cursor"])
    assert (pinned.since, pinned.until) == (T0 - timedelta(days=7), T0 - timedelta(days=1))


@pytest.mark.asyncio
async def test_only_the_duration_arguments_are_pinned():
    page, _lane = await _paged_call(
        {"since": "2026-10-01T00:00:00Z", "until": "1d"}, T0, [_change(datetime(2026, 10, 2))]
    )
    pinned = read_change_cursor(page["next_cursor"])
    assert (pinned.since, pinned.until) == (None, T0 - timedelta(days=1))
    page, _lane = await _paged_call({"since": "7d"}, T0, [_change(T0 - timedelta(days=1))])
    pinned = read_change_cursor(page["next_cursor"])
    assert (pinned.since, pinned.until) == (T0 - timedelta(days=7), None)


@pytest.mark.asyncio
async def test_an_explicit_iso_value_wins_over_the_pinned_one():
    page1, _lane = await _paged_call({"since": "7d"}, T0, [_change(T0 - timedelta(days=6))])
    page2, lane = await _paged_call(
        {"since": "2026-10-01T00:00:00Z", "cursor": page1["next_cursor"]},
        T0 + timedelta(hours=1),
        [_change(T0 - timedelta(days=5))],
    )
    assert page2["status"] == "success"
    assert lane.await_args.kwargs["since"] == datetime(2026, 10, 1)
    assert read_change_cursor(page2["next_cursor"]).since is None


@pytest.mark.asyncio
async def test_iso_arguments_leave_the_cursor_as_it_was():
    """No duration, no pinned fields: the token is byte-identical to before #3246."""
    change = _change(datetime(2026, 10, 2, 3, 4, 5, 678901))
    args = {"since": "2026-10-01T00:00:00Z", "until": "2026-10-09T00:00:00Z"}
    page, _lane = await _paged_call(args, T0, [change])
    assert page["next_cursor"] == encode_change_cursor(change)
    raw = f"{change.at.isoformat()}|updated|{change.memory_id}"
    assert page["next_cursor"] == _raw_cursor(raw)
    assert (page["since"], page["until"]) == ("2026-10-01T00:00:00Z", "2026-10-09T00:00:00Z")


@pytest.mark.asyncio
async def test_a_page_cut_by_max_chars_carries_the_pin():
    big = "x" * 6_000
    first, second = _change(T0 - timedelta(days=6), big), _change(T0 - timedelta(days=5), big)
    page, _lane = await _paged_call(
        {"since": "7d", "until": "1d", "max_chars": 10_000}, T0, [first, second], more=False
    )
    assert page["count"] == 1 and page["has_more"] is True
    assert len(json.dumps(page)) <= 10_000
    pinned = read_change_cursor(page["next_cursor"])
    assert (pinned.at, pinned.memory_id) == (first.at, first.memory_id)
    assert (pinned.since, pinned.until) == (T0 - timedelta(days=7), T0 - timedelta(days=1))
    page, _lane = await _paged_call(
        {"since": "2026-10-01T00:00:00Z", "max_chars": 10_000}, T0, [first, second], more=False
    )
    assert page["next_cursor"] == encode_change_cursor(first)


@pytest.mark.asyncio
async def test_a_cursor_from_before_the_pin_still_pages():
    """An old three-field token: since keeps its floor, until re-resolves as before."""
    cursor_at = T0 - timedelta(days=6)
    later = T0 + timedelta(hours=1)
    page, lane = await _paged_call(
        {"since": "7d", "until": "1d", "cursor": _cursor_at(cursor_at)}, later, [_change(T0)]
    )
    assert page["status"] == "success"
    assert lane.await_args.kwargs["since"] == later - timedelta(days=7)
    assert lane.await_args.kwargs["until"] == later - timedelta(days=1)


_AT = "2026-10-05T00:00:00"
_ID = "00000000-0000-4000-8000-0000000000aa"


@pytest.mark.parametrize(
    "tail",
    [
        "||",  # both pinned fields empty
        "|not-a-date|",
        "||not-a-date",
        "|2026-10-01T00:00:00+00:00|",  # aware
        "||2026-10-09T00:00:00+09:00",
        "|2026-10-06T00:00:00|",  # since after the position
        "||2026-10-05T00:00:00",  # until not after the position
        "|2026-10-01T00:00:00",  # one field only
        "|2026-10-01T00:00:00||",  # three
        "|2026-10-01T00:00:00|2026-10-09T00:00:00|x",
    ],
)
@pytest.mark.asyncio
async def test_a_malformed_pinned_window_is_the_invalid_cursor_error(tail):
    cursor = _raw_cursor(f"{_AT}|updated|{_ID}{tail}")
    with pytest.raises(ValueError, match="next_cursor of a previous changes_since"):
        read_change_cursor(cursor)
    payload, _lane = await _paged_call({"since": "7d", "until": "1d", "cursor": cursor}, T0, [])
    assert payload["status"] == "error"
    assert payload["error"] == "validation_error", payload
    assert "next_cursor of a previous changes_since" in payload["message"]


def test_a_pinned_cursor_round_trips():
    since, until = datetime(2026, 10, 1, 0, 0, 0, 123), datetime(2026, 10, 9)
    change = _change(datetime(2026, 10, 5))
    c = read_change_cursor(encode_change_cursor(change, since=since, until=until))
    assert (c.at, c.kind, c.memory_id, c.since, c.until) == (
        change.at,
        "updated",
        change.memory_id,
        since,
        until,
    )
    old = read_change_cursor(encode_change_cursor(change))
    assert (old.since, old.until) == (None, None)
