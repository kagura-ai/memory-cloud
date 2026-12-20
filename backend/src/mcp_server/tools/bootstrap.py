"""``bootstrap`` — the interactive session's one-call start (#1851).

Context block + guardrails + pinned + upcoming + changes since a time, each
bounded and filtered like its standalone tool, fail-soft per component. The
agent-side sibling is ``get_agent_bootstrap``; this one takes the user's own
credential and a ``context_id``.

``format="index"`` (#2126) returns pointer rows instead of the full shape; it
is the default under ``max_chars`` 10,000, so every call that was valid before
(``max_chars`` ≥ 10,000) keeps the full shape.

Service notices (#2762) travel only in this reply, for the people who turned
them on: see ``mcp_server.tools._notices``. So do Sleep's questions about the
user's own memories (#3245, experimental): see ``mcp_server.tools._questions``.
"""

from __future__ import annotations

import re
import time
from datetime import datetime, timedelta
from functools import partial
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
    _plan_headroom_field,
    _resolve_context_for_read,
    _resolve_context_id,
    _validation_error_response,
    execute_with_timeout,
)
from utils.datetime import DateArgumentError, parse_iso8601_to_aware, to_naive_utc, utcnow
from utils.response_budget import (
    MIN_MAX_CHARS,
    BudgetArgumentError,
    json_chars,
    parse_max_chars,
)

DEFAULT_SINCE_DAYS = 7
MAX_SINCE_DAYS = 999
_RELATIVE = re.compile(r"^(\d{1,3})d$", re.IGNORECASE)
# The relative form with more digits than the range holds: reported as out of
# range instead of being handed to the ISO 8601 parser.
_RELATIVE_TOO_LONG = re.compile(r"^\d{4,}d$", re.IGNORECASE)
# Every ``since`` error ends with this; the schema description states the same
# range (#1883).
SINCE_FORMS = f"ISO 8601 or '<N>d' (days back, '0d' to '{MAX_SINCE_DAYS}d', e.g. '7d')"
# #2126: bootstrap's own max_chars floor — the index format fits a small
# budget; every other tool keeps the shared MIN_MAX_CHARS floor.
BOOTSTRAP_INDEX_MIN_CHARS = 2_000
# Under this budget an absent format means "index", and "full" is refused: it
# is the floor every call had to respect before the index format existed.
FULL_FORMAT_MIN_CHARS = MIN_MAX_CHARS


def parse_since_value(
    raw: Any, name: str = "since", *, now: datetime | None = None, example: str = "7d"
) -> datetime:
    """The ``since`` grammar: ISO 8601 (naive = UTC) or ``"<N>d"`` (0-999 days before ``now``).

    Shared by ``bootstrap``'s ``since`` and ``changes_since``'s ``since`` /
    ``until`` (#3246), so the two tools accept the same forms. ``"<N>d"`` is
    case-insensitive and may carry surrounding spaces; the ISO 8601 form is
    read as given. No default: the caller decides what an absent value means.

    Args:
        raw: The argument as sent.
        name: The argument's name, for the message and the error.
        now: The instant a ``"<N>d"`` counts back from (naive UTC); one value
            for every argument of a call keeps their order. Default: the clock.
        example: A valid value for the error's ``example``.

    Returns:
        Naive UTC, the convention of the ``memories`` timestamps.

    Raises:
        DateArgumentError: any other value; the message names the accepted forms.
    """
    if now is None:
        now = utcnow()
    if not isinstance(raw, str):
        raise DateArgumentError(
            f"{name} must be a string: {SINCE_FORMS}", argument=name, example=example
        )
    text = raw.strip()
    m = _RELATIVE.match(text)
    if m:
        return now - timedelta(days=int(m.group(1)))
    if _RELATIVE_TOO_LONG.match(text):
        raise DateArgumentError(
            f"{name} '{text}' is not accepted — pass {SINCE_FORMS}; "
            "an ISO 8601 timestamp reaches further back",
            argument=name,
            example=example,
        )
    try:
        aware = parse_iso8601_to_aware(raw, name)
    except ValueError as e:
        raise DateArgumentError(f"{e} — pass {SINCE_FORMS}", argument=name, example=example) from e
    try:
        return to_naive_utc(aware)
    except OverflowError as e:
        # A year-1 / year-9999 value with an offset leaves the datetime range
        # when it is moved to UTC.
        raise DateArgumentError(
            f"{name} is out of range once moved to UTC — pass {SINCE_FORMS}",
            argument=name,
            example=example,
        ) from e


def is_duration(raw: Any) -> bool:
    """Whether ``raw`` is the ``"<N>d"`` form :func:`parse_since_value` accepts."""
    return isinstance(raw, str) and _RELATIVE.match(raw.strip()) is not None


def parse_since(raw: Any) -> datetime:
    """``since``: ISO 8601 (naive = UTC), ``"<N>d"`` (0-999 days back), or absent → 7 days back.

    Returns naive UTC, the convention of the ``memories`` timestamps, through
    the same conversion ``changes_since`` applies to its ``since``.
    """
    now = utcnow()
    if raw is None or raw == "":
        return now - timedelta(days=DEFAULT_SINCE_DAYS)
    return parse_since_value(raw, "since", now=now)


def parse_include(raw: Any) -> tuple[str, ...]:
    """``include``: absent → every component; else a non-empty subset, deduplicated in order."""
    from services.session_bootstrap_service import COMPONENTS

    if raw is None:
        return COMPONENTS
    if not isinstance(raw, list) or not raw or not all(r in COMPONENTS for r in raw):
        raise ValueError(f"include must be a non-empty subset of {', '.join(COMPONENTS)}")
    return tuple(dict.fromkeys(raw))


def parse_format(raw: Any) -> str | None:
    """``format``: absent → ``None`` (chosen from ``max_chars``), else ``"full"`` or ``"index"``."""
    from services.session_bootstrap_service import FORMATS

    if raw is None:
        return None
    if raw not in FORMATS:
        raise ValueError(f"format must be one of {', '.join(FORMATS)}")
    return raw


def resolve_format(requested: str | None, max_chars: int) -> str:
    """The reply's format: ``index`` iff absent and ``max_chars`` < 10,000, else ``full``.

    Raises:
        ValueError: ``format="full"`` with a budget below 10,000.
    """
    from services.session_bootstrap_service import FORMAT_FULL, FORMAT_INDEX

    if requested is None:
        return FORMAT_INDEX if max_chars < FULL_FORMAT_MIN_CHARS else FORMAT_FULL
    if requested == FORMAT_FULL and max_chars < FULL_FORMAT_MIN_CHARS:
        raise ValueError(
            f'format="full" needs max_chars of at least {FULL_FORMAT_MIN_CHARS}; '
            'pass format="index" (or omit format) under it.'
        )
    return requested


def envelope_budget(max_chars: int, reply_format: str, context_fields: dict[str, Any]) -> int:
    """The budget the service fits the envelope to.

    The handler adds the ``context_*`` fields after the fit; in index mode
    their room (about 200 characters, a tenth of the smallest budget) comes off
    first, so the reply holds ``max_chars``. The full shape keeps its v0.114.0
    fit unchanged.
    """
    from services.session_bootstrap_service import FORMAT_INDEX

    if reply_format != FORMAT_INDEX:
        return max_chars
    return max_chars - json_chars(context_fields)


# #2615: the plan headroom notice takes at most this share of bootstrap's budget.
_HEADROOM_SHARE = 4


def fit_headroom(headroom: dict[str, Any], max_chars: int) -> dict[str, Any]:
    """Hold the ``plan_headroom`` field to a quarter of ``max_chars``.

    Past it (three entries against the 2,000 floor), ``help`` stays on the
    most severe entry only (the first ``critical``, else the first); past it
    still, that entry alone stays. The lanes keep the rest of the budget.
    """
    cap = max_chars // _HEADROOM_SHARE
    if not headroom or json_chars(headroom) <= cap:
        return headroom
    notices = headroom["plan_headroom"]
    lead = next((n for n in notices if n["level"] == "critical"), notices[0])
    trimmed = {
        "plan_headroom": [
            n if n is lead else {k: v for k, v in n.items() if k != "help"} for n in notices
        ]
    }
    return trimmed if json_chars(trimmed) <= cap else {"plan_headroom": [lead]}


_FULL_TOO_SMALL_HELP = (
    'format="index" returns one short row per memory (an 80-character summary head, '
    "summary_cut when cut; pinned keeps its text) and no instructions; read a row "
    "with reference(memory_id)."
)


def bootstrap_component_counts(envelope: dict[str, Any]) -> dict[str, int]:
    """``pinned_count`` / ``upcoming_count`` / ``changes_count``: the items each
    component of a session-start envelope returned (#3165). A component that
    was not asked for has no count; a failed one counts 0."""
    from services.session_bootstrap_service import COMPONENT_ITEM_KEYS

    components = envelope.get("components") or {}
    counts: dict[str, int] = {}
    for name, items_key in COMPONENT_ITEM_KEYS:
        component = components.get(name)
        if isinstance(component, dict):
            items = component.get(items_key)
            counts[f"{name}_count"] = len(items) if isinstance(items, list) else 0
    return counts


async def handle_bootstrap(
    args: dict[str, Any], user_id: str, workspace_id: UUID | None
) -> list[TextContent]:
    """Rehydrate an interactive session on one context in one call (#1851)."""
    from db.base import get_db, isolated_session
    from mcp_server.tools._notices import (
        claim_notices,
        fit_notices,
        notice_delivery_allowed,
        place_notices,
        read_notice_items,
    )
    from mcp_server.tools._questions import (
        claim_questions,
        fit_questions,
        place_questions,
        questions_delivery_allowed,
        read_question_items,
    )
    from mcp_server.tools.context import _guardrails_field
    from services.session_bootstrap_service import SessionBootstrapService

    if "context_id" not in args:
        return _error_response(
            "missing_fields", "Missing required field: context_id", argument="context_id"
        )
    try:
        since = parse_since(args.get("since"))
        include = parse_include(args.get("include"))
        max_chars = parse_max_chars(args.get("max_chars"), minimum=BOOTSTRAP_INDEX_MIN_CHARS)
        requested_format = parse_format(args.get("format"))
    except BudgetArgumentError as e:
        return _budget_error_response(e)
    except ValueError as e:
        return _validation_error_response("bootstrap", e)
    # #3091: the changes component leaves stored conversation turns out unless asked.
    include_turns = args.get("include_turns")
    if include_turns is None:
        include_turns = False
    if not isinstance(include_turns, bool):
        return _error_response(
            "validation_error", "include_turns must be a boolean.", argument="include_turns"
        )
    try:
        reply_format = resolve_format(requested_format, max_chars)
    except ValueError as e:
        return _error_response("validation_error", str(e), help=_FULL_TOO_SMALL_HELP)
    start = time.time()
    async for db in get_db():
        context_id: UUID | None = None
        try:
            context_id = _resolve_context_id(args["context_id"])
            context = await _resolve_context_for_read(
                db, user_id, context_id, operation="bootstrap"
            )
            # Read before any lane runs: the guardrails read and the lanes roll
            # the session back when they fail, which expires this instance.
            context_fields = _context_response_fields(context)
            # #2800: the plan a targeted service notice is matched against is
            # that of the context's workspace, never the handler's
            # ``workspace_id`` (a session / OAuth / global-key caller's current
            # workspace). Read here, before the lanes: a failed lane expires
            # the context instance, and the claim runs after them.
            notice_workspace_id: UUID = context.workspace_id
            # #2615: a session start always carries the notice (no throttle).
            # Its reads run in a session of their own, so a failed one cannot
            # abort the transaction the lanes read in; its room comes off the
            # budget like the context fields'. That session is closed, never
            # committed: a read the timeout cancelled invalidates its
            # connection, and a commit there would raise past the helper.
            # #2762: the service notices are read in the same read-only
            # session when the gate allows it (no query otherwise), and fitted
            # whole into what the headroom leaves of its quarter, so the two
            # server notices together never take more than a quarter.
            deliver_notices = notice_delivery_allowed(user_id)
            # #3245: Sleep's questions, read in the same side session only
            # when their gate allows it (no query otherwise: not the person's
            # own credential, not a private context they created, or a URL
            # whose tools/list does not name lane_questions), fitted
            # whole into an eighth of max_chars.
            deliver_questions = questions_delivery_allowed(user_id, context)
            # #3190: end the read transaction first (nothing was written; the
            # context stays loaded), so the call does not hold this session's
            # connection while the headroom session waits for one.
            await db.commit()
            async with isolated_session(db) as headroom_db:
                headroom = await _plan_headroom_field(
                    headroom_db, context, workspace_id, throttle=False
                )
                notice_items = (
                    await read_notice_items(headroom_db, user_id, workspace_id=notice_workspace_id)
                    if deliver_notices
                    else []
                )
                question_items = (
                    await read_question_items(headroom_db, user_id, context_id=context_id)
                    if deliver_questions
                    else []
                )
            headroom = fit_headroom(headroom, max_chars)
            notices = fit_notices(
                notice_items, max_chars, reserved=json_chars(headroom) if headroom else 0
            )
            questions, question_ids = fit_questions(question_items, max_chars)
            budget = envelope_budget(max_chars, reply_format, context_fields)
            if headroom:
                budget -= json_chars(headroom)
            if notices:
                budget -= json_chars(notices)
            if questions:
                budget -= json_chars(questions)
            envelope = await execute_with_timeout(
                SessionBootstrapService(db).build(
                    user_id=user_id,
                    workspace_id=workspace_id,
                    context=context,
                    since=since,
                    include=include,
                    max_chars=budget,
                    guardrails_provider=partial(_guardrails_field, db, user_id, context),
                    format=reply_format,
                    include_turns=include_turns,
                ),
                operation_name="bootstrap",
            )
            await _log_tool_usage(db, user_id, "bootstrap", start, 200, context_id, workspace_id)
            # #3190: the claim opens a session of its own when there is
            # something to claim. The lanes are done and nothing below reads
            # this session: end its transaction first (the close would roll it
            # back too), so the claim's connection is not waited for while
            # this one is held.
            if notices or questions:
                await db.rollback()
            # #2762: the claim is the last fallible step; only what it returns
            # is placed (right after ``status``), and a failure places nothing.
            notices = await claim_notices(db, user_id, notices, workspace_id=notice_workspace_id)
            # #3245: the same for the questions (stamped one after the other,
            # each in a session of its own; right after the notices).
            questions = await claim_questions(db, user_id, questions, question_ids)
            envelope = place_notices(envelope, notices)
            envelope = place_questions(envelope, questions)
            envelope.update(context_fields)
            envelope.update(headroom)
            # #3165 (§4.3): one access-event row for the session start, with the
            # counts its components returned. The pinned lane writes its own
            # load_pinned row; upcoming and changes are covered by this one.
            from services.memory_access_event_writer import emit_read_success

            # Scalars read before the lanes (a failed lane expires the context
            # instance); the INSERT reads the context's privacy itself.
            counts = bootstrap_component_counts(envelope)
            await emit_read_success(
                "bootstrap",
                workspace_id=notice_workspace_id,
                user_id=user_id,
                context_id=context_id,
                result_count=sum(counts.values()),
                latency_ms=int((time.time() - start) * 1000),
                outcome="partial" if envelope.get("degraded") else "success",
                lane="session_bootstrap",
                extra=counts,
            )
            return [TextContent(type="text", text=_dumps(envelope))]
        except _ContextNotFoundError as e:
            await _log_tool_usage(db, user_id, "bootstrap", start, 404, context_id, workspace_id)
            return e.to_response()
        except ValueError as e:
            if not is_caller_value_error(e):
                await _log_tool_usage(
                    db, user_id, "bootstrap", start, 500, context_id, workspace_id
                )
                return _tool_exception_response("bootstrap", e)
            await _log_tool_usage(db, user_id, "bootstrap", start, 422, context_id, workspace_id)
            return _error_response("validation_error", str(e))
    return _error_response("internal_error", "Database session unavailable")
