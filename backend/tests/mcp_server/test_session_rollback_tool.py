"""The ``rollback_session`` MCP handler (#2044): arguments, authorization and envelopes.

The service is stubbed; its planner / executor are covered in
tests/services/test_session_rollback_planner.py and on Postgres in
tests/integration/test_session_rollback_db.py (cross-principal included).
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from auth.agent_scope import AgentScope, set_agent_scope
from auth.workspace_roles import ContextRole
from mcp_server.tools import session_rollback as tool
from services import session_rollback as sr
from utils.datetime import to_utc_iso

CTX = uuid.UUID("00000000-0000-4000-8000-000000000044")
WS = uuid.uuid4()


async def _call(args: dict[str, Any], **patches: Any) -> tuple[dict[str, Any], MagicMock]:
    db = MagicMock()
    db.commit = AsyncMock()
    db.rollback = AsyncMock()

    async def get_db() -> AsyncIterator[Any]:
        yield db

    defaults: dict[str, Any] = {
        "role": ContextRole.EDITOR,
        "result": sr.RollbackResult(dry_run=True, items=[], events=0, remaining=0),
        "unfinished_until": None,
        "now": datetime.now(UTC).replace(tzinfo=None),
        "linked": frozenset(),
    }
    defaults.update(patches)
    service = AsyncMock(side_effect=defaults["result"])
    if not isinstance(defaults["result"], BaseException):
        service = AsyncMock(return_value=defaults["result"])
    with (
        patch("db.base.get_db", get_db),
        patch.object(
            tool,
            "_resolve_context",
            AsyncMock(return_value=MagicMock(id=CTX, workspace_id=WS)),
        ),
        patch.object(tool, "_context_response_fields", lambda _c: {"context_id": str(CTX)}),
        patch.object(tool, "_log_tool_usage", AsyncMock()),
        patch.object(sr, "context_role", AsyncMock(return_value=defaults["role"])),
        patch.object(sr, "rollback_session", service),
        patch.object(sr, "finish", AsyncMock()) as finish,
        patch.object(
            sr, "unfinished_window_until", AsyncMock(return_value=defaults["unfinished_until"])
        ) as unfinished,
        patch.object(tool, "utcnow", return_value=defaults["now"]),
        patch.object(sr, "lock_window_principal", AsyncMock()) as window_lock,
        patch(
            "services.identity_link_service.linked_user_ids",
            AsyncMock(side_effect=lambda _db, uid: frozenset({uid, *defaults["linked"]})),
        ) as linked,
    ):
        (block,) = await tool.handle_rollback_session(
            {"context_id": str(CTX), **args}, "caller", WS
        )
        db.finish = finish
        db.service = service
        db.unfinished = unfinished
        db.window_lock = window_lock
        db.linked = linked
    return json.loads(block.text), db


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("args", "error"),
    [
        ({}, "missing_fields"),
        ({"session_id": ""}, "missing_fields"),
        ({"session_id": "has space"}, "validation_error"),
        ({"session_id": "x" * 129}, "validation_error"),
        ({"session_id": "s", "dry_run": "false"}, "validation_error"),
    ],
)
async def test_arguments_are_checked_before_the_database(args, error):
    (block,) = await tool.handle_rollback_session({"context_id": str(CTX), **args}, "u", None)
    payload = json.loads(block.text)
    assert payload["status"] == "error" and payload["error"] == error


@pytest.mark.asyncio
@pytest.mark.parametrize("role", [ContextRole.VIEWER, None])
async def test_below_editor_is_refused(role):
    payload, db = await _call({"session_id": "s"}, role=role)
    assert payload["error"] == "permission_denied"
    assert payload["required_role"] == "editor"
    db.service.assert_not_awaited()


@pytest.mark.asyncio
async def test_principal_is_the_caller_unless_a_user_credential_owner():
    _, db = await _call({"session_id": "s"}, role=ContextRole.EDITOR)
    scope = db.service.await_args.kwargs["scope"]
    assert scope == sr.SessionScope(CTX, "s", sr.SessionPrincipal("caller", None))

    _, db = await _call({"session_id": "s"}, role=ContextRole.OWNER)
    assert db.service.await_args.kwargs["scope"].principal is None

    agent = uuid.uuid4()
    set_agent_scope(AgentScope(agent_id=agent, enforcement_mode="enforce"))
    try:
        _, db = await _call({"session_id": "s"}, role=ContextRole.OWNER)
    finally:
        set_agent_scope(None)
    assert db.service.await_args.kwargs["scope"].principal == sr.SessionPrincipal("caller", agent)
    assert db.service.await_args.kwargs["dry_run"] is True  # the default


@pytest.mark.asyncio
async def test_another_principals_session_is_not_found():
    payload, db = await _call({"session_id": "theirs"}, result=sr.SessionNotFoundError())
    assert payload["error"] == "session_not_found"
    assert payload["session_id"] == "theirs"
    assert "rollback" not in payload  # nothing about whether it exists elsewhere
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_finished_rollback_is_refused():
    payload, db = await _call(
        {"session_id": "s", "dry_run": False},
        result=sr.AlreadyRolledBackError(5, "completed"),
    )
    assert payload["error"] == "already_rolled_back"
    assert payload["retryable"] is False
    assert (payload["rollback_id"], payload["rollback_status"]) == (5, "completed")
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_dry_run_lists_the_plan_and_commits_nothing():
    mid = uuid.uuid4()
    result = sr.RollbackResult(
        dry_run=True,
        items=[
            sr.PlanItem(mid, "created", sr.ACTION_FORGET, event_ids=(1,)),
            sr.PlanItem(uuid.uuid4(), "updated", sr.ACTION_SKIP, cause="modified_since"),
        ],
        events=2,
        remaining=0,
    )
    payload, db = await _call({"session_id": "s"}, result=result)
    assert payload["status"] == "dry_run" and payload["dry_run"] is True
    assert payload["plan"] == {
        "forget": 1,
        "restore": 0,
        "unforget": 0,
        "skip": 1,
        "blocked": 0,
    }
    assert "blocked" not in payload and "help" not in payload
    assert payload["items"][0] == {"memory_id": str(mid), "kind": "created", "action": "forget"}
    assert payload["items"][1]["cause"] == "modified_since"
    db.commit.assert_not_awaited()
    db.rollback.assert_awaited()
    db.finish.assert_not_awaited()


@pytest.mark.asyncio
async def test_rollback_commits_then_finishes():
    result = sr.RollbackResult(
        dry_run=False,
        items=[],
        events=3,
        remaining=7,
        rollback_id=9,
        status="in_progress",
        summary={"forgotten": 3, "errors": []},
        totals={"forgotten": 3, "calls": 1},
    )
    payload, db = await _call({"session_id": "s", "dry_run": False}, result=result)
    assert payload["status"] == "in_progress" and payload["remaining"] == 7
    assert payload["rollback_id"] == 9 and payload["rollback_status"] == "in_progress"
    db.commit.assert_awaited_once()
    db.finish.assert_awaited_once_with(result, db)
    # v0.113.0 review F2: the call is time-boxed at half the tool timeout.
    from mcp_server.tools._constants import get_tool_timeout

    budget = db.service.await_args.kwargs["time_budget"]
    assert budget == get_tool_timeout("rollback_session") * 0.5


@pytest.mark.asyncio
async def test_failed_items_answer_partial_rollback():
    result = sr.RollbackResult(
        dry_run=False,
        items=[],
        events=2,
        remaining=0,
        rollback_id=9,
        status="partial",
        summary={"failed": 1, "errors": ["Memory x (restore) failed: internal_error"]},
        totals={"failed": 1},
        errors=["Memory x (restore) failed: internal_error"],
        correlation_id="cid",
    )
    payload, db = await _call({"session_id": "s", "dry_run": False}, result=result)
    assert payload["status"] == "error" and payload["error"] == "partial_rollback"
    # The failed items are retried by the next call; nothing is reversed twice.
    assert payload["retryable"] is True and payload["correlation_id"] == "cid"
    assert "again" in payload["help"]
    assert payload["rollback_status"] == "partial"
    assert payload["summary"]["failed"] == 1
    db.commit.assert_awaited_once()  # what did succeed is saved


def test_registration():
    from mcp_server.tools import _TOOLS_WITHOUT_CONTEXT_ID
    from mcp_server.tools._annotations import TOOL_ANNOTATIONS
    from mcp_server.tools._capacity_gate import CAPACITY_LOCK_BLOCKED_TOOLS
    from mcp_server.tools._constants import get_tool_timeout
    from mcp_server.tools._definitions import get_tool_definitions
    from mcp_server.tools._profiles import CORE_TOOLS

    (definition,) = [t for t in get_tool_definitions() if t["name"] == "rollback_session"]
    # #2121: session_id or since — exactly one, checked by the handler;
    # #2125: context_id may come from the ?context= default.
    assert definition["inputSchema"]["required"] == []
    props = definition["inputSchema"]["properties"]
    assert {"context_id", "session_id", "since", "until", "dry_run"} <= set(props)
    assert "since" in definition["description"] and "7 days" in definition["description"]
    annotations = TOOL_ANNOTATIONS["rollback_session"]
    assert annotations["destructiveHint"] is True and annotations["readOnlyHint"] is False
    assert "rollback_session" in CAPACITY_LOCK_BLOCKED_TOOLS
    assert "rollback_session" not in CORE_TOOLS
    assert "rollback_session" not in _TOOLS_WITHOUT_CONTEXT_ID
    assert get_tool_timeout("rollback_session") == 120.0


def test_write_tools_echo_the_recorded_session():
    """A client without baggage learns its MCP session id from its writes."""
    from api.correlation import CorrelationContext, set_correlation
    from mcp_server.tools._definitions import get_tool_definitions
    from mcp_server.tools._helpers import _session_response_field

    set_correlation(None)
    assert _session_response_field() == {}
    set_correlation(
        CorrelationContext(trace_id="0" * 31 + "1", span_id="0" * 15 + "1", session_id="mcp-1")
    )
    try:
        assert _session_response_field() == {"session_id": "mcp-1"}
    finally:
        set_correlation(None)
    returns = {t["name"]: t["description"] for t in get_tool_definitions()}
    for name in ("remember", "remember_batch", "update_memory", "forget"):
        assert "session_id?" in returns[name], name


# ------------------------------------------------------------- #2121 window


def _iso(dt: datetime) -> str:
    return dt.replace(tzinfo=UTC).isoformat().replace("+00:00", "Z")


NOW = datetime.now(UTC).replace(tzinfo=None)
HOUR_AGO = _iso(NOW - timedelta(hours=1))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("args", "error", "words"),
    [
        ({}, "missing_fields", "since"),
        ({"session_id": "s", "since": HOUR_AGO}, "validation_error", "not both"),
        ({"session_id": "s", "until": HOUR_AGO}, "validation_error", "until needs since"),
        ({"until": HOUR_AGO}, "validation_error", "until needs since"),
        ({"since": "yesterday"}, "validation_error", "since"),
        ({"since": HOUR_AGO, "until": "soon"}, "validation_error", "until"),
        ({"since": 5}, "validation_error", "ISO 8601"),
        ({"since": HOUR_AGO, "until": ""}, "validation_error", "until"),
        ({"since": HOUR_AGO, "until": HOUR_AGO}, "validation_error", "later than since"),
        (
            {"since": HOUR_AGO, "until": _iso(NOW - timedelta(hours=2))},
            "validation_error",
            "later than since",
        ),
        ({"since": HOUR_AGO, "dry_run": "no"}, "validation_error", "dry_run"),
        # Out of the datetime range once moved to UTC (gate2: no internal_error).
        ({"since": "0001-01-01T00:00:00+05:00"}, "validation_error", "since"),
        ({"since": HOUR_AGO, "until": "9999-12-31T23:59:59-05:00"}, "validation_error", "until"),
    ],
)
async def test_window_arguments_are_checked_before_the_database(args, error, words):
    (block,) = await tool.handle_rollback_session({"context_id": str(CTX), **args}, "u", None)
    payload = json.loads(block.text)
    assert payload["status"] == "error" and payload["error"] == error
    assert words in payload["message"]


@pytest.mark.asyncio
async def test_window_is_the_callers_own_principal_even_for_an_owner():
    for role in (ContextRole.OWNER, ContextRole.EDITOR):
        _, db = await _call({"since": HOUR_AGO}, role=role)
        scope = db.service.await_args.kwargs["scope"]
        assert scope.window and scope.session_id is None
        assert scope.principal == sr.SessionPrincipal("caller", None), role

    agent = uuid.uuid4()
    set_agent_scope(AgentScope(agent_id=agent, enforcement_mode="enforce"))
    try:
        _, db = await _call({"since": HOUR_AGO}, role=ContextRole.OWNER)
    finally:
        set_agent_scope(None)
    assert db.service.await_args.kwargs["scope"].principal == sr.SessionPrincipal("caller", agent)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("args", "words"),
    [
        ({"since": _iso(NOW + timedelta(hours=1))}, "earlier than now"),
        (
            {"since": _iso(NOW - timedelta(days=8)), "until": _iso(NOW - timedelta(hours=1))},
            "7 days",
        ),
    ],
)
async def test_window_against_now_is_checked_on_the_server_clock(args, words):
    payload, db = await _call(args, now=NOW)
    assert payload["error"] == "validation_error" and words in payload["message"]
    db.service.assert_not_awaited()
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_past_until_is_kept_and_echoed():
    since, until = NOW - timedelta(hours=2), NOW - timedelta(hours=1)
    payload, db = await _call({"since": _iso(since), "until": _iso(until)}, now=NOW)
    scope = db.service.await_args.kwargs["scope"]
    assert (scope.since, scope.until) == (since, until)
    assert payload["since"] == _iso(since) and "session_id" not in payload
    assert payload["until"] == to_utc_iso(until)
    assert "dry_run=false" in payload["help"]  # act on exactly this window
    db.unfinished.assert_not_awaited()  # an explicit past until is never replaced


@pytest.mark.asyncio
async def test_a_future_until_counts_as_omitted():
    """Clamped to now, or continuing the unfinished window: a retry with the
    same arguments lands on the same record instead of a new now."""
    since = NOW - timedelta(hours=1)
    future = {"since": _iso(since), "until": _iso(NOW + timedelta(days=1))}
    _, db = await _call(future, now=NOW)
    assert db.service.await_args.kwargs["scope"].until == NOW
    earlier = NOW - timedelta(minutes=30)
    _, db = await _call(future, now=NOW + timedelta(minutes=5), unfinished_until=earlier)
    assert db.service.await_args.kwargs["scope"].until == earlier


@pytest.mark.asyncio
async def test_an_omitted_until_continues_the_unfinished_window():
    since = NOW - timedelta(hours=3)
    earlier = NOW - timedelta(hours=2)
    payload, db = await _call({"since": _iso(since)}, unfinished_until=earlier)
    assert db.service.await_args.kwargs["scope"].until == earlier
    assert payload["until_from"] == "unfinished_rollback"  # an earlier call's until
    db.window_lock.assert_not_awaited()  # a dry run takes no lock
    _, db = await _call({"since": _iso(since), "dry_run": False}, unfinished_until=earlier)
    # Resolved under the principal's window lock: concurrent first calls share a record.
    db.window_lock.assert_awaited_once()
    principal = db.unfinished.await_args.args[2]
    assert principal == sr.SessionPrincipal("caller", None)
    # None unfinished: the window ends now.
    _, db = await _call({"since": _iso(since)}, now=NOW)
    assert db.service.await_args.kwargs["scope"].until == NOW


@pytest.mark.asyncio
async def test_an_omitted_until_on_an_old_since_is_capped():
    payload, db = await _call({"since": _iso(NOW - timedelta(days=8))})
    assert payload["error"] == "validation_error" and "7 days" in payload["message"]
    db.service.assert_not_awaited()


@pytest.mark.asyncio
async def test_window_in_progress_says_call_again_with_the_same_window():
    result = sr.RollbackResult(
        dry_run=False,
        items=[],
        events=500,
        remaining=20,
        rollback_id=9,
        status="in_progress",
        summary={"forgotten": 500, "errors": []},
        totals={"forgotten": 500, "calls": 1},
    )
    payload, _ = await _call({"since": HOUR_AGO, "dry_run": False}, result=result)
    assert payload["status"] == "in_progress"
    assert "same since and until" in payload["help"]
    assert {"since", "until"} <= set(payload) and "session_id" not in payload


@pytest.mark.asyncio
async def test_no_writes_in_window_and_a_finished_window():
    payload, db = await _call({"since": HOUR_AGO}, result=sr.NoWritesInWindowError())
    assert payload["error"] == "no_writes_in_window" and payload["retryable"] is False
    assert payload["since"] and payload["until"]
    assert "by_me=true" in payload["help"] and "agent key" in payload["help"]
    db.commit.assert_not_awaited()

    payload, _ = await _call(
        {"since": HOUR_AGO, "dry_run": False}, result=sr.AlreadyRolledBackError(None, "completed")
    )
    assert payload["error"] == "already_rolled_back" and "rollback_id" not in payload
    assert payload["since"] and "by_me=true" in payload["help"]


@pytest.mark.asyncio
async def test_exactly_seven_days_is_allowed():
    since = NOW - timedelta(days=8)
    until = since + sr.MAX_ROLLBACK_WINDOW
    payload, db = await _call({"since": _iso(since), "until": _iso(until)}, now=NOW)
    assert payload["status"] == "dry_run"
    assert db.service.await_args.kwargs["scope"].until == until


@pytest.mark.asyncio
async def test_window_now_is_the_server_clock_and_asks_the_database_nothing():
    """#2135: every revision's ``at`` is stamped by the server clock, so "now"
    is that clock — the database is not asked for one."""
    server = datetime(2026, 10, 19, 12, 0, 0)
    since = server - timedelta(hours=1)
    db = MagicMock()
    db.scalar = AsyncMock()
    db.execute = AsyncMock()
    with (
        patch.object(tool, "utcnow", return_value=server),
        patch.object(sr, "unfinished_window_until", AsyncMock(return_value=None)) as unfinished,
    ):
        resolved = await tool._resolve_window(db, CTX, MagicMock(), since, None)
        assert resolved == (since, server, False)  # an omitted until is now
        later = server + timedelta(minutes=5)
        assert await tool._resolve_window(db, CTX, MagicMock(), since, later) == (
            since,
            server,
            False,
        )  # an until later than now is treated like an omitted one
    assert unfinished.await_count == 2
    db.scalar.assert_not_awaited()
    db.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_window_partial_rollback_says_continue_with_the_same_window():
    result = sr.RollbackResult(
        dry_run=False,
        items=[],
        events=2,
        remaining=1,
        rollback_id=9,
        status="partial",
        summary={"failed": 1, "errors": ["Memory x (restore) failed: internal_error"]},
        totals={"failed": 1},
        errors=["Memory x (restore) failed: internal_error"],
    )
    payload, _ = await _call({"since": HOUR_AGO, "dry_run": False}, result=result)
    assert payload["error"] == "partial_rollback"
    assert "same since and until" in payload["help"]
    assert payload["since"] and payload["until"] and "session_id" not in payload


def test_a_window_wider_than_the_cap_is_refused_by_the_scope_too():
    since = NOW - timedelta(days=10)
    with pytest.raises(ValueError, match="MAX_ROLLBACK_WINDOW"):
        sr.SessionScope(
            CTX,
            None,
            sr.SessionPrincipal("caller", None),
            since=since,
            until=since + sr.MAX_ROLLBACK_WINDOW + timedelta(microseconds=1),
        )


# ----------------------------------------------------- #2114 linked identities


@pytest.mark.asyncio
async def test_a_linked_identitys_session_is_addressed_once_per_call():
    _, db = await _call({"session_id": "s"}, linked=frozenset({"other"}))
    principal = db.service.await_args.kwargs["scope"].principal
    assert principal == sr.SessionPrincipal("caller", None, frozenset({"caller", "other"}))
    db.linked.assert_awaited_once()

    # An owner with a user credential keeps the every-principal scope.
    _, db = await _call({"session_id": "s"}, role=ContextRole.OWNER, linked=frozenset({"other"}))
    assert db.service.await_args.kwargs["scope"].principal is None


@pytest.mark.asyncio
async def test_an_agent_credential_never_widens_past_its_agent():
    agent = uuid.uuid4()
    set_agent_scope(AgentScope(agent_id=agent, enforcement_mode="enforce"))
    try:
        _, db = await _call(
            {"session_id": "s"}, role=ContextRole.OWNER, linked=frozenset({"other"})
        )
    finally:
        set_agent_scope(None)
    principal = db.service.await_args.kwargs["scope"].principal
    assert principal == sr.SessionPrincipal("caller", agent, frozenset({"caller", "other"}))


@pytest.mark.asyncio
async def test_a_stranger_session_is_not_found_also_for_a_linked_caller():
    payload, _ = await _call(
        {"session_id": "theirs"}, result=sr.SessionNotFoundError(), linked=frozenset({"other"})
    )
    assert payload["error"] == "session_not_found"
    # Uniform refusal: nothing names the link set or another identity.
    assert "rollback" not in payload and "other" not in json.dumps(payload)


@pytest.mark.asyncio
async def test_a_window_covers_the_link_set_under_one_lock():
    since = datetime.now(UTC) - timedelta(hours=1)
    _, db = await _call({"since": to_utc_iso(since), "dry_run": False}, linked=frozenset({"other"}))
    principal = db.service.await_args.kwargs["scope"].principal
    assert principal.actor_user_ids == frozenset({"caller", "other"})
    assert db.window_lock.await_args.args[2] == principal
    assert db.unfinished.await_args.args[2] == principal
    db.linked.assert_awaited_once()


# ------------------------------------------------- the memory limit (#3223)

_CAP = {"current": 3, "limit": 3, "remedies": ["cleanup"]}


def _blocked_result(
    *, errors: list[str] | None = None, events: int = 0, remaining: int = 2
) -> sr.RollbackResult:
    errors = errors or []
    return sr.RollbackResult(
        dry_run=False,
        items=[],
        events=events,
        remaining=remaining,
        rollback_id=9,
        status="partial" if errors else "in_progress",
        summary={"restored": 0, "blocked": 2, "blocked_items": [], "errors": errors},
        totals={"restored": 0, "calls": 1},
        errors=errors,
        correlation_id="cid" if errors else None,
        blocked=2,
        blocked_events=2,
        memory_cap=_CAP,
    )


@pytest.mark.asyncio
async def test_a_blocked_rollback_says_why_and_is_not_in_progress():
    payload, db = await _call({"session_id": "s", "dry_run": False}, result=_blocked_result())
    # Not in_progress: a client loops on that, and a call before space is
    # freed restores nothing.
    assert payload["status"] == "blocked"
    assert payload["rollback_status"] == "in_progress"
    assert payload["blocked"] == {
        "cause": "memory_limit",
        "count": 2,
        "current": 3,
        "limit": 3,
        "remedies": ["cleanup"],
    }
    assert payload["help"].startswith(
        "2 forgotten memories were not restored: the workspace is at its memory limit (3/3)."
    )
    assert "Free capacity: forget memories" in payload["help"]
    assert "upgrade" not in payload["help"]
    assert payload["help"].endswith(
        "Then call rollback_session again; calling before that restores none of them."
    )
    db.commit.assert_awaited_once()
    db.finish.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_blocked_window_rollback_names_the_window_in_its_one_retry_step():
    """A final blocked reply in window mode does not end with "call again now"
    (#3223): the same since and until belong to the retry after freeing space."""
    payload, _ = await _call({"since": HOUR_AGO, "dry_run": False}, result=_blocked_result())
    assert payload["status"] == "blocked"
    assert payload["help"].endswith(
        "Then call rollback_session again with the same since and until; calling "
        "before that restores none of them."
    )
    assert tool._CONTINUE_HELP not in payload["help"]
    assert payload["help"].count("call rollback_session again") == 1


@pytest.mark.asyncio
async def test_blocked_when_only_the_blocked_items_remain_after_progress():
    payload, _ = await _call(
        {"session_id": "s", "dry_run": False}, result=_blocked_result(events=5, remaining=2)
    )
    assert payload["status"] == "blocked"
    assert payload["help"].endswith("restores none of them.")


@pytest.mark.asyncio
@pytest.mark.parametrize("args", [{"session_id": "s"}, {"since": HOUR_AGO}])
async def test_blocked_items_with_other_work_left_answer_in_progress(args):
    """Events beyond the blocked ones remain (a stored turn or skips behind the
    event cap): the next call still makes progress, so a client must not stop."""
    payload, _ = await _call(
        {**args, "dry_run": False}, result=_blocked_result(events=5, remaining=7)
    )
    assert payload["status"] == "in_progress"
    assert payload["remaining"] == 7
    assert payload["blocked"]["count"] == 2
    assert payload["help"].startswith(
        "2 forgotten memories were not restored: the workspace is at its memory limit (3/3)."
    )
    assert "restores none" not in payload["help"]
    window = " with the same since and until" if "since" in args else ""
    assert f"Call rollback_session again{window} to roll back the rest" in payload["help"]
    assert tool._CONTINUE_HELP not in payload["help"]  # one retry step, not two


@pytest.mark.asyncio
async def test_blocked_and_failed_items_answer_partial_rollback_with_the_block():
    payload, _ = await _call(
        {"session_id": "s", "dry_run": False},
        result=_blocked_result(errors=["Memory x (restore) failed: internal_error"]),
    )
    assert payload["error"] == "partial_rollback"
    assert payload["blocked"]["count"] == 2
    assert "were not restored" in payload["help"] and "retry the failed items" in payload["help"]
    # The failed items are retried by the next call: it is not a dead end.
    assert "restores none" not in payload["help"]


@pytest.mark.asyncio
async def test_a_partial_window_rollback_with_blocked_items_gives_the_window_once():
    payload, _ = await _call(
        {"since": HOUR_AGO, "dry_run": False},
        result=_blocked_result(errors=["Memory x (restore) failed: internal_error"]),
    )
    assert payload["error"] == "partial_rollback"
    assert "again with the same since and until to roll back the rest" in payload["help"]
    assert tool._CONTINUE_HELP not in payload["help"]


@pytest.mark.asyncio
async def test_a_dry_run_shows_the_items_that_would_be_blocked():
    blocked = sr.PlanItem(
        uuid.uuid4(), "forgotten", sr.ACTION_BLOCKED, cause="memory_limit", event_ids=(2,)
    )
    result = sr.RollbackResult(
        dry_run=True,
        items=[sr.PlanItem(uuid.uuid4(), "forgotten", sr.ACTION_UNFORGET, event_ids=(1,)), blocked],
        events=1,
        remaining=1,
        blocked=1,
        memory_cap={"current": 2, "limit": 3, "remedies": ["cleanup"]},
    )
    payload, _ = await _call({"session_id": "s"}, result=result)
    assert payload["status"] == "dry_run"
    assert payload["plan"]["blocked"] == 1 and payload["plan"]["unforget"] == 1
    assert payload["items"][1] == {
        "memory_id": str(blocked.memory_id),
        "kind": "forgotten",
        "action": "blocked",
        "cause": "memory_limit",
    }
    assert payload["blocked"]["count"] == 1
    assert payload["help"].startswith(
        "1 forgotten memory would not be restored: the memory limit leaves no room for it "
        "(2/3 in use now, before the rollback)."
    )
    # a dry run's count is from before the rollback: never "at its limit"
    assert "at its memory limit" not in payload["help"]

    window, _ = await _call({"since": HOUR_AGO}, result=result)
    assert window["help"].startswith("1 forgotten memory would not be restored")
    assert window["help"].endswith(tool._DRY_RUN_WINDOW_HELP)
