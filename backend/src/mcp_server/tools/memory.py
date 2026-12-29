"""MCP tool handlers: memory operations (remember, recall, forget, reference).

Extracted from tools.py for modularity (Issue #7).
"""

import asyncio
import contextlib
import logging
import time
from datetime import datetime
from typing import Any
from uuid import UUID

from mcp.types import TextContent

from mcp_server.auth import get_mcp_notice_eligible
from mcp_server.tools._constants import (
    REFERENCE_DEFAULT_MAX_CHARS,
    REFERENCE_MAX_CHARS_LIMIT,
    REFERENCE_MIN_MAX_CHARS,
    REFERENCE_MIN_PAGE_CHARS,
    get_tool_timeout,
)
from mcp_server.tools._errors import _tool_exception_response, is_caller_value_error
from mcp_server.tools._helpers import (
    _budget_error_response,
    _context_response_fields,
    _ContextNotFoundError,
    _degraded_response_fields,
    _dumps,
    _error_response,
    _format_validation_error,
    _lint_response_field,
    _log_tool_usage,
    _persistence_response_field,
    _plan_headroom_field,
    _resolve_context,
    _resolve_context_for_read,
    _resolve_context_id,
    _session_response_field,
    _touch_context_last_used,
    _validate_memory_id,
    _validation_error_response,
    _viewer_read_only_response,
    execute_with_timeout,
    get_mcp_key_workspace_scope,
    get_mcp_tool_view_query,
    lane_row,
)
from mcp_server.tools._profiles import is_google_view, not_listed_reason
from mcp_server.tools._reference_adoption import mark_first_read, unmark_read
from models.schemas import RecallHybridWeights
from services.measurement_service import attach_measurement_counts, count_measurements_by_memory
from services.memory_cap_refusal import is_memory_cap, memory_cap_fields, refusal_message
from services.memory_origin import attach_origins, load_origins
from services.memory_service import (
    DEDUPE_MODES,
    DEDUPE_SUGGEST,
    SIMILAR_ID_TIMEOUT_SECONDS,
    DedupeUnavailableError,
    DuplicateCandidateError,
)
from services.memory_versions import ORIGIN_TEXT_FIELDS
from services.permission_service import VIEWER_READ_ONLY_REASON
from services.plan_headroom import MEMORIES, drop_quota_reading, memory_cap_help
from utils.datetime import to_utc_iso
from utils.event_dates import event_fields, event_write_fields
from utils.exceptions import (
    AuthorizationError,
    ConflictError,
    ContentSizeExceededError,
    FeatureNotAvailableError,
    IdempotencyKeyReusedError,
    NotFoundException,
    QuotaExceededError,
    SupersedeEdgeConflictError,
    SupersedeTargetError,
    VersionConflictError,
)
from utils.hybrid_weights import validate_hybrid_weights
from utils.logger import get_logger
from utils.observed_at import observed_fields
from utils.recall_order import RECALL_ORDERS, date_sort_key, row_date
from utils.recall_projection import (
    COMPACT_SUMMARY_CHARS,
    RECALL_CONTENT_KEYS,
    RECALL_MAX_FULL,
    RECALL_VERBOSITIES,
    compact_summary,
    recall_result_item,
)
from utils.response_budget import (
    DEFAULT_MAX_CHARS,
    MIN_MAX_CHARS,
    RECALL_MIN_MAX_CHARS,
    BudgetArgumentError,
    fit_items,
    fit_lanes,
    json_chars,
    omit_field_to_fit,
    parse_max_chars,
)

logger = logging.getLogger(__name__)
# Key-value events (structlog), for the #2959 id hint.
_struct_logger = get_logger(__name__)


_TURN_WRITE_REASONS = frozenset({"store_turns_changed", "store_turns_off"})


def is_stored_turn_refusal(exc: BaseException) -> bool:
    """#3091: a refusal of a conversation write (``store_turns_paused``, the
    conflict of a write a turn-off overtook, or, #3104, a ``conversation``
    write or type change to a context that does not store turns)."""
    details = getattr(exc, "details", None) or {}
    return "store_turns_paused" in details or details.get("reason") in _TURN_WRITE_REASONS


# #1743: recall_upcoming / recall_nearby with include_details=true. Items keep
# their order; from the last one backwards, details is replaced by
# details_omitted + details_total_chars until the results fit this many
# characters (read those with reference()).
_DETAILS_RESULTS_BUDGET = DEFAULT_MAX_CHARS - 1_000


_CONTEXT_SUMMARY_OMITTED_RESERVE = len('"context_summary_omitted":true,')


def _target_superseded_help(
    memory_id: Any, successor: Any | None, *, already_current: bool = False
) -> str:
    """What to do when an accept met a candidate already replaced (#3210).

    Neither memory is assumed stale: the carrier may be the old fact or a
    newer update than the successor, so both links are offered. When the
    carrier itself heads the chain (``already_current``), only the dismissal.
    """
    if already_current:
        return (
            "This memory already replaces the suggested one through later links; "
            "dismiss the suggestion (dismiss_supersede_candidate=true)."
        )
    if successor is None:
        return (
            "The suggested memory is already replaced by a memory you cannot see; "
            "dismiss the suggestion (dismiss_supersede_candidate=true) or leave it."
        )
    this = str(memory_id) if memory_id else "<this memory>"
    return (
        f"reference() both memories. If this memory states the old fact: "
        f'create_edge(source_id="{successor}", target_id="{this}", edge_type="supersedes"). '
        f"If it is the newer fact: "
        f'create_edge(source_id="{this}", target_id="{successor}", edge_type="supersedes"), '
        "then update_memory(dismiss_supersede_candidate=true). "
        "If they are separate facts: dismiss the suggestion."
    )


def _bound_list_envelope(
    envelope: dict[str, Any], lanes: tuple[str, ...], max_chars: int
) -> tuple[dict[str, Any], dict[str, bool]]:
    """Fit the item lists of a recall / load_pinned / load_guardrails reply into ``max_chars``.

    #1743: at the default caps (100 pinned + 50 tool-triggered, each with a
    context_summary of up to 2,000 characters) the reply could pass 300k
    characters. When it does not fit, ``context_summary`` is left out of every
    item first (``context_summary_omitted: true`` — reference() has it), then
    each lane keeps the prefix that fits, in ``lanes`` order. The caller turns
    a lane cut into its ``*_truncated`` flag; ``total_available`` keeps the
    real count.

    Returns:
        The bounded envelope and, per lane key, whether items were cut.
    """
    shell = {**envelope, **{lane: [] for lane in lanes}}
    budget = max_chars - json_chars(shell) - _CONTEXT_SUMMARY_OMITTED_RESERVE
    bounded, cut, dropped = fit_lanes(
        [envelope[lane] for lane in lanes], budget, droppable="context_summary"
    )
    out = {**envelope, **dict(zip(lanes, bounded, strict=True))}
    if dropped:
        out["context_summary_omitted"] = True
    return out, dict(zip(lanes, cut, strict=True))


def _parse_max_chars_arg(args: dict[str, Any]) -> tuple[int, list[TextContent] | None]:
    try:
        return parse_max_chars(args.get("max_chars")), None
    except BudgetArgumentError as e:
        return 0, _budget_error_response(e)


# #1228: server-side cap for cross-context recall — MUST stay in sync with
# the recall inputSchema's context_ids maxItems in _definitions.py.
MAX_CROSS_CONTEXT_IDS = 20


def _guardrail_author_denied(operation: str) -> list[TextContent]:
    """``permission_denied`` for a tool-guardrail write below context EDITOR.

    Same envelope shape as ``_check_viewer_permission``; the message is uniform
    (no deny sub-reason — the caller already proved the context exists via the
    resolution gate, so this adds no enumeration vector).
    """
    return _error_response(
        "permission_denied",
        f"Cannot {operation}: tool guardrails require context editor or above.",
        required_role="editor",
        help=(
            "A memory carrying details.tool_trigger is injected into every member's "
            "agent session by client hooks, so only a context editor/owner (or a "
            "workspace owner/admin) may add, change, remove or delete one."
        ),
    )


# Sentence ends: an ASCII terminator followed by whitespace or the end of the
# text, a CJK terminator, or a line break. Scanned by hand — this module never
# compiles a pattern (tests/utils/test_tool_trigger_regex.py keeps the stored
# tool_trigger regexes from ever running server-side, and the guard is per
# module).
_ASCII_SENTENCE_END = frozenset(".!?")
_CJK_SENTENCE_END = frozenset("。！？")


def _sentence_ends(text: str) -> list[int]:
    """Indexes just past each sentence end of ``text``, in order."""
    ends: list[int] = []
    last = len(text) - 1
    for i, ch in enumerate(text):
        if ch in _CJK_SENTENCE_END or ch == "\n":
            ends.append(i + 1)
        elif ch in _ASCII_SENTENCE_END and (i == last or text[i + 1].isspace()):
            ends.append(i + 1)
    return ends


# Below this many characters a sentence boundary is not worth the loss; cut at a word.
_SUMMARY_KEEP_AT_LEAST = 200
PAYLOAD_HELP = (
    "One memory holds up to 1,000,000 characters across summary, context_summary, "
    "content and details. Split long material into several memories, one topic each, "
    "and keep the summary to one or two sentences."
)
MISSING_FIELDS_HELP = (
    "summary, content and type are required. If the call carried a large payload, the "
    "client may have dropped fields: " + PAYLOAD_HELP
)
# A lint the cut makes moot: the agent cannot shorten a summary the server just cut.
_LINT_MOOT_AFTER_CUT = frozenset({"summary_long"})


def fit_summary(args: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Cut a too-long ``summary`` to ``SUMMARY_MAX_LENGTH`` instead of refusing it.

    Surrounding whitespace never counts. The cut lands on the last sentence end
    at or before the cap (at least ``_SUMMARY_KEEP_AT_LEAST`` characters in,
    judged on the whole text so a period right at the cap followed by more text
    is not an end), else on a word boundary with ``…``. The full text is kept:
    when ``content`` does not already open with it, it is prepended there — unless
    that alone would push the memory over ``MAX_CONTENT_SIZE``, in which case the
    content is left as sent. Returns the arguments to build the request from and
    the response fields that report the cut (``summary_truncated``,
    ``summary_original_length``); the arguments unchanged with ``{}`` when the
    summary fits. A non-string summary passes through for the schema to refuse.
    """
    from config.constants import MAX_CONTENT_SIZE
    from models.schemas import SUMMARY_MAX_LENGTH, SUMMARY_MIN_LENGTH

    raw = args.get("summary")
    if not isinstance(raw, str):
        return args, {}
    summary = raw.strip()
    if len(summary) <= SUMMARY_MAX_LENGTH:
        return args, {}
    cut: str | None = None
    for end in _sentence_ends(summary):
        if end > SUMMARY_MAX_LENGTH:
            break
        if end - 1 >= _SUMMARY_KEEP_AT_LEAST:
            cut = summary[:end].rstrip()
    if cut is None:
        head = summary[: SUMMARY_MAX_LENGTH - 1].rstrip()
        if summary[SUMMARY_MAX_LENGTH - 1].isspace():
            stem = head  # the word that ends right at the cap is whole: keep it
        else:
            words = head.rsplit(None, 1)
            stem = words[0] if len(words) == 2 and len(words[0]) >= _SUMMARY_KEEP_AT_LEAST else head
        if len(stem) < SUMMARY_MIN_LENGTH:
            # Mostly whitespace: keep the raw head so the schema's minimum still holds.
            stem = summary[: SUMMARY_MAX_LENGTH - 1]
        cut = stem + "…"
    fitted = dict(args)
    fitted["summary"] = cut
    content = args.get("content")
    if isinstance(content, str):
        # Whitespace-insensitive, and only the opening of the content is read:
        # a content that already starts with the summary (CRLF, wrapped lines)
        # is not given a second copy, and a 1 MB content is not re-joined.
        opening = " ".join(content[: 2 * len(summary)].split())
        already = " ".join(summary.split()) in opening
        fits = len(summary) + 2 + len(content) <= MAX_CONTENT_SIZE
        if not already and fits:
            fitted["content"] = summary + "\n\n" + content if content else summary
    return fitted, {"summary_truncated": True, "summary_original_length": len(summary)}


def lint_after_fit(lint: Any, fitted: dict[str, Any]) -> Any:
    """The write lint minus the hints a summary cut makes moot."""
    if not fitted or not lint:
        return lint
    return [hint for hint in lint if hint.code not in _LINT_MOOT_AFTER_CUT]


def remember_request_from_args(args: dict[str, Any]) -> Any:
    """The ``RememberRequest`` for ``remember``'s arguments — also one ``remember_batch``
    item, so a new ``remember`` field reaches both tools from this one place."""
    from models.schemas import RememberRequest

    return RememberRequest(
        summary=args["summary"],
        context_summary=args.get("context_summary"),
        content=args["content"],
        details=args.get("details"),
        type=args["type"],
        importance=args.get("importance", 0.5),
        tags=args.get("tags", []),
        context=args.get("context"),
        delivery_mode=args.get("delivery_mode", "on_recall"),  # Issue #886
        source_uri=args.get("source_uri"),
        source_type=args.get("source_type"),
        linked_memory_ids=args.get("linked_memory_ids"),
        linked_source_uris=args.get("linked_source_uris"),
        supersedes=args.get("supersedes"),  # #1208
        observed_at=args.get("observed_at"),  # #2330
        observations=args.get("observations"),  # #3345 (remember only)
        idempotency_key=args.get("idempotency_key"),
    )


def observations_write_fields(result: Any) -> dict[str, Any]:
    """``measurement_ids`` of a write with observations and ``replayed``, true
    when it answered a retry (#3345); nothing for any other write."""
    ids = getattr(result, "measurement_ids", None)
    if not isinstance(ids, list) or not ids:
        return {}
    return {
        "measurement_ids": [str(mid) for mid in ids],
        "replayed": bool(result.replayed),
    }


def parse_write_options(args: dict[str, Any]) -> tuple[bool, str]:
    """``tags_normalize`` (bool, default false) and ``dedupe`` (suggest | check | off) of a write (#1853)."""
    tags_normalize = args.get("tags_normalize", False)
    if not isinstance(tags_normalize, bool):
        raise ValueError("tags_normalize must be a boolean.")
    dedupe = args.get("dedupe", DEDUPE_SUGGEST)
    if dedupe not in DEDUPE_MODES:
        raise ValueError(f"dedupe must be one of {', '.join(DEDUPE_MODES)}.")
    return tags_normalize, dedupe


async def memory_cap_response(
    db: Any, exc: QuotaExceededError, *, user_id: str
) -> list[TextContent]:
    """The ``quota_exceeded`` envelope of the total memory cap (#3022).

    The refusal's details (the gate block and ``remedies``), the caller's
    ``never_delivered_count`` in the target context when it could be read,
    the message with the count sentence when the count is above 0, and a
    ``help`` that says how to review and delete. Call after the
    refused transaction was rolled back.
    """
    fields = await memory_cap_fields(db, exc, user_id=user_id)
    count = fields.get("never_delivered_count")
    return _error_response(
        "quota_exceeded",
        refusal_message(exc.message, count),
        **{
            **{k: v for k, v in exc.details.items() if v is not None},
            **fields,
            "help": memory_cap_help(count, fields.get("remedies", [])),
        },
    )


async def handle_remember(
    args: dict[str, Any], user_id: str, workspace_id: UUID | None
) -> list[TextContent]:
    """Store a new memory."""
    # #1742: name only the fields that are actually missing.
    missing = [name for name in ("summary", "content", "type") if name not in args]
    if missing:
        return _error_response(
            "missing_fields",
            f"Missing required fields: {', '.join(missing)}",
            missing_fields=missing,
            help=MISSING_FIELDS_HELP,
        )

    from db.base import get_db
    from services.memory_service import MemoryService

    verbose = args.get("verbose", False)
    if not isinstance(verbose, bool):
        return _error_response("validation_error", "verbose must be a boolean.")
    try:
        tags_normalize, dedupe = parse_write_options(args)
    except ValueError as e:
        return _error_response("validation_error", str(e))
    args, summary_fit = fit_summary(args)
    request = remember_request_from_args(args)

    start_time = time.time()
    async for db in get_db():
        try:
            current_context_id = _resolve_context_id(args["context_id"])

            # write_role: the member role on the context's own workspace, not
            # the session's.
            current_context = await _resolve_context(
                db, user_id, current_context_id, operation="remember", write_role="create memories"
            )
            # Read now: a refused write with observations rolls the session
            # back, which expires this instance.
            context_fields = _context_response_fields(current_context)

            service = MemoryService(db)
            result = await execute_with_timeout(
                service.remember(
                    request,
                    user_id=user_id,
                    client="mcp",
                    current_context_id=current_context_id,
                    current_workspace_id=workspace_id,
                    tags_normalize=tags_normalize,
                    dedupe=dedupe,
                ),
                operation_name="remember",
            )

            await _log_tool_usage(
                db, user_id, "remember", start_time, 200, current_context_id, workspace_id
            )
            # #1257: memory ops mark the context as used (guarded UPDATE at
            # commit time — see the helper's contract).
            await _touch_context_last_used(db, current_context)
            await db.commit()
            # #2615: after the commit, from the counts the quota checks recorded.
            headroom = await _plan_headroom_field(db, current_context, workspace_id)

            return [
                TextContent(
                    type="text",
                    text=_dumps(
                        {
                            "status": "success",
                            "memory_id": str(result.memory_id),
                            "scope": result.scope,
                            "version": result.version,  # #2043
                            **observations_write_fields(result),  # #3345
                            # #2689: the stored observed_at and its weekday, so
                            # the writer can check a resolved relative date.
                            **observed_fields(getattr(result, "observed_at", None)),
                            # The event dates resolved from details.event_phrase
                            # (or event_unresolved when the phrase did not resolve).
                            **event_write_fields(result),
                            # #1505: scope alone reads as "not saved yet" — say
                            # what it actually implies for durability.
                            **_persistence_response_field(result.persistence, verbose=verbose),
                            # #1502: advisory recall-ability hints; absent when
                            # the write looks fine.
                            **_lint_response_field(lint_after_fit(result.lint, summary_fit)),
                            # The summary was over the cap and cut at a sentence
                            # boundary; the full text went into content.
                            **summary_fit,
                            # #2615: a dimension at 80 %+ of its plan limit;
                            # absent below it, and hourly per level.
                            **headroom,
                            **_session_response_field(),  # #2044
                            **context_fields,
                        }
                    ),
                )
            ]
        except DuplicateCandidateError as e:
            # #1853 dedupe="check": a decision for the caller, not an error —
            # nothing was written. Store with supersedes=<id>, update the
            # existing memory, or repeat with dedupe="off".
            await db.rollback()
            await _log_tool_usage(
                db, user_id, "remember", start_time, 200, current_context_id, workspace_id
            )
            return [
                TextContent(
                    type="text",
                    text=_dumps(
                        {
                            "status": "duplicate_candidate",
                            "candidate": e.candidate,
                            **context_fields,
                        }
                    ),
                )
            ]
        except DedupeUnavailableError as e:
            # #1684: the envelope carries no exception text (#1873 removed
            # ``detail``); the cause is logged here.
            await db.rollback()
            logger.warning("remember_dedupe_unavailable: %s", e, exc_info=e.__cause__ or e)
            await _log_tool_usage(
                db, user_id, "remember", start_time, 503, args.get("context_id"), workspace_id
            )
            return _error_response(
                "dedupe_unavailable",
                "The duplicate check could not run (embedding unavailable); nothing was "
                "written. Retry with dedupe='suggest' or 'off'.",
            )
        except _ContextNotFoundError as e:
            await db.rollback()
            return e.to_response()
        except ContentSizeExceededError as e:
            # A request-size limit, not a plan quota: the caller splits or
            # shortens, and the numbers say by how much.
            await db.rollback()
            await _log_tool_usage(
                db, user_id, "remember", start_time, 413, args.get("context_id"), workspace_id
            )
            return _error_response(
                "payload_too_large",
                e.message,
                limit=e.limit,
                actual=e.actual,
                help=PAYLOAD_HELP,
            )
        except QuotaExceededError as e:
            # The quota family (total memory_limit, #1549 daily memories_per_day)
            # is a 429, not a crash: same ``quota_exceeded`` envelope as
            # analysis / files, with the structured details (quota_type, limit,
            # used_today, requested, resets_at) forwarded so clients can show
            # the reset time instead of parsing the message.
            await db.rollback()
            await _log_tool_usage(
                db, user_id, "remember", start_time, 429, args.get("context_id"), workspace_id
            )
            if is_memory_cap(e):
                return await memory_cap_response(db, e, user_id=user_id)
            return _error_response(
                "quota_exceeded",
                e.message,
                **{k: v for k, v in e.details.items() if v is not None},
            )
        except ValueError as e:
            # MemoryService raises ValueError as its "bad request" signal (e.g.
            # an invalid type="time" details.trigger). Return a structured
            # validation_error rather than re-raising as an opaque tool crash.
            await db.rollback()
            if not is_caller_value_error(e):
                # #1742: a pydantic / JSON / Unicode error from server code is a
                # server failure (outcome unknown), not the caller's argument.
                await _log_tool_usage(
                    db, user_id, "remember", start_time, 500, args.get("context_id"), workspace_id
                )
                return _tool_exception_response("remember", e)
            await _log_tool_usage(
                db, user_id, "remember", start_time, 422, args.get("context_id"), workspace_id
            )
            return _error_response("validation_error", str(e))
        except AuthorizationError as e:
            # Tool guardrails: details.tool_trigger needs context EDITOR or
            # above — membership (already proven by the context resolution
            # above) is not enough. Uniform message: no deny sub-reason.
            await db.rollback()
            await _log_tool_usage(
                db, user_id, "remember", start_time, 403, args.get("context_id"), workspace_id
            )
            if e.reason == VIEWER_READ_ONLY_REASON:
                return _viewer_read_only_response("create memories")
            return _guardrail_author_denied("mark a memory as a tool guardrail")
        except IdempotencyKeyReusedError as e:
            # #3345: the key of an earlier write with another payload; nothing written.
            await db.rollback()
            await _log_tool_usage(
                db, user_id, "remember", start_time, 409, args.get("context_id"), workspace_id
            )
            return _error_response(e.REASON, e.message)
        except (FeatureNotAvailableError, ConflictError) as e:
            # #3091: a conversation write to a context whose stored turns are
            # paused, or one a concurrent turn-off overtook. Others re-raise; a
            # conflict (LockBusyError, #3345) is logged with its status all the same.
            await db.rollback()
            await _log_tool_usage(
                db,
                user_id,
                "remember",
                start_time,
                e.status_code if isinstance(e, ConflictError) or is_stored_turn_refusal(e) else 500,
                args.get("context_id"),
                workspace_id,
            )
            if not is_stored_turn_refusal(e):
                raise
            return _tool_exception_response("remember", e)
        except Exception:
            await db.rollback()
            await _log_tool_usage(
                db,
                user_id,
                "remember",
                start_time,
                500,
                args.get("context_id"),
                workspace_id,
            )
            raise

    # Safety: should never reach here (get_db always yields)
    return _error_response("internal_error", "Database session unavailable")


async def handle_update_memory(
    args: dict[str, Any], user_id: str, workspace_id: UUID | None
) -> list[TextContent]:
    """Update an existing memory or upsert by external ID."""
    from pydantic import ValidationError

    from db.base import get_db
    from models.schemas import UpdateMemoryRequest
    from services.memory_service import MemoryService

    memory_id = args.get("memory_id")
    external_id = args.get("external_id")

    verbose = args.get("verbose", False)
    if not isinstance(verbose, bool):
        return _error_response("validation_error", "verbose must be a boolean.")
    # #2308: fail closed, like create_edge's overwrite — the flag writes a
    # shadowing edge, so a value the coercion layer left as a string is refused.
    accept_supersede = args.get("accept_supersede_candidate")
    if accept_supersede is None:
        accept_supersede = False
    elif not isinstance(accept_supersede, bool):
        return _error_response(
            "validation_error", "accept_supersede_candidate must be a boolean (true or false)."
        )
    try:
        request = UpdateMemoryRequest(
            memory_id=UUID(memory_id) if memory_id else None,
            external_id=external_id,
            summary=args.get("summary"),
            context_summary=args.get("context_summary"),
            content=args.get("content"),
            details=args.get("details"),
            type=args.get("type"),
            importance=args.get("importance"),
            tags=args.get("tags"),
            # #2585: edit the stored tags / details instead of replacing them.
            add_tags=args.get("add_tags"),
            remove_tags=args.get("remove_tags"),
            details_patch=args.get("details_patch"),
            context=args.get("context"),
            delivery_mode=args.get("delivery_mode"),  # Issue #886 (pin/unpin)
            observed_at=args.get("observed_at"),  # #2330 D7
            # #1504: rejection path for a supersede suggestion.
            dismiss_supersede_candidate=bool(args.get("dismiss_supersede_candidate", False)),
            # #2308: the acceptance path for a client that does not list create_edge.
            accept_supersede_candidate=accept_supersede,
            # #2043: optimistic concurrency (None = last writer wins).
            expected_version=args.get("expected_version"),
        )
    except ValidationError as e:
        # #1323: plain field/constraint summary — no pydantic internals.
        return _error_response("validation_error", _format_validation_error(e))
    except ValueError as e:
        return _error_response("validation_error", str(e))

    start_time = time.time()
    async for db in get_db():
        try:
            current_context_id = _resolve_context_id(args["context_id"])

            # write_role: the member role on the context's own workspace, not
            # the session's.
            current_context = await _resolve_context(
                db, user_id, current_context_id, operation="update", write_role="update memories"
            )

            service = MemoryService(db)
            result = await execute_with_timeout(
                service.update_memory(
                    request,
                    user_id=user_id,
                    client="mcp",
                    current_context_id=current_context_id,
                    current_workspace_id=workspace_id,
                    key_workspace_id=get_mcp_key_workspace_scope(),
                ),
                operation_name="update_memory",
            )

            await _log_tool_usage(
                db, user_id, "update_memory", start_time, 200, current_context_id, workspace_id
            )
            # #1257 review: update_memory is a memory op too — a context kept
            # alive purely by external_id upserts must not sort as never-used.
            await _touch_context_last_used(db, current_context)
            await db.commit()
            # #2615: an external_id replacement deleted the row it replaced, so
            # remember's recorded count + 1 is one too many: count again.
            if result.operation == "replaced":
                drop_quota_reading(MEMORIES)
            headroom = await _plan_headroom_field(db, current_context, workspace_id)
            # #3237: an in-place edit names the memory's own context.
            edited_context = await _edited_memory_context(
                db, current_context, getattr(result, "context_id", None)
            )

            return [
                TextContent(
                    type="text",
                    text=_dumps(
                        {
                            "status": "success",
                            "memory_id": str(result.memory_id),
                            "operation": result.operation,
                            "re_embedded": result.re_embedded,
                            "scope": result.scope,
                            "version": result.version,  # #2043
                            # #2689: the memory's observed_at after the edit.
                            **observed_fields(getattr(result, "observed_at", None)),
                            **event_write_fields(result),
                            **_persistence_response_field(
                                result.persistence, verbose=verbose
                            ),  # #1505
                            # #1504: echo WHICH pairing was tombstoned, so the
                            # caller can confirm it rejected what it meant to.
                            **(
                                {
                                    "supersede_candidate_dismissed": str(
                                        result.supersede_candidate_dismissed
                                    )
                                }
                                if result.supersede_candidate_dismissed
                                else {}
                            ),
                            # #2308: the memory the accepted suggestion named.
                            **(
                                {"superseded_memory_id": str(result.superseded_memory_id)}
                                if result.superseded_memory_id
                                else {}
                            ),
                            **_lint_response_field(result.lint),  # #1502
                            **headroom,  # #2615
                            **_session_response_field(),  # #2044
                            **_context_response_fields(edited_context),
                        }
                    ),
                )
            ]
        except _ContextNotFoundError as e:
            await db.rollback()
            return e.to_response()
        except VersionConflictError as e:
            # #2043: another edit landed since the caller read the memory;
            # nothing was written. Not retryable as is — re-read, then decide.
            await db.rollback()
            await _log_tool_usage(
                db, user_id, "update_memory", start_time, 409, current_context_id, workspace_id
            )
            return _error_response(
                "version_conflict",
                e.message,
                memory_id=str(e.memory_id),
                expected_version=e.expected_version,
                current_version=e.current_version,
                retryable=False,
                help=(
                    "reference() the memory and resend with its current version, "
                    "or omit expected_version to overwrite."
                ),
            )
        except SupersedeEdgeConflictError as e:
            # #2308: create_edge's duplicate contract refused to retype a
            # declared link on the pair; same code and payload as create_edge.
            await db.rollback()
            await _log_tool_usage(
                db, user_id, "update_memory", start_time, 409, current_context_id, workspace_id
            )
            return _error_response("edge_exists", e.message, existing_edge=e.existing)
        except SupersedeTargetError as e:
            # #3210: the candidate is already replaced (or held by another
            # transaction); nothing was written.
            await db.rollback()
            await _log_tool_usage(
                db, user_id, "update_memory", start_time, 409, current_context_id, workspace_id
            )
            if e.reason == "supersede_target_busy":
                return _error_response(
                    "supersede_target_busy",
                    e.message,
                    retryable=True,
                    help="Send the same update_memory call again in a moment.",
                )
            return _error_response(
                "target_superseded",
                e.message,
                **(
                    {"already_current": True}
                    if e.already_current
                    else {"target_superseded_by": str(e.target_superseded_by)}
                    if e.target_superseded_by is not None
                    else {}
                ),
                help=_target_superseded_help(
                    args.get("memory_id"),
                    e.target_superseded_by,
                    already_current=e.already_current,
                ),
            )
        except NotFoundException as e:
            # #1323: structured envelope for a missing/inaccessible memory,
            # mirroring handle_reference — previously this fell through to the
            # generic dispatch handler as a raw slug-less string.
            await db.rollback()
            await _log_tool_usage(
                db, user_id, "update_memory", start_time, 404, current_context_id, workspace_id
            )
            # The upsert path (external_id) can surface the service's
            # NotFoundException("Context", ...) from the isolation gate — the
            # same variant handle_recall re-casts. Keep the deny shape
            # byte-identical to a regular context deny (CWE-639 uniformity).
            if str(e).startswith("Context"):
                return _ContextNotFoundError(
                    current_context_id,
                    "Context not found or you don't have access to it.",
                ).to_response()
            target_id = args.get("memory_id") or args.get("external_id")
            return _error_response(
                "memory_not_found",
                f"Memory not found or you don't have access: {target_id}",
                help="Use recall() to find memories you have access to.",
            )
        except ValueError as e:
            # _apply_time_trigger raises ValueError for an invalid type="time"
            # details.trigger on the update path. Return a structured
            # validation_error rather than re-raising as an opaque tool crash
            # (mirrors handle_remember).
            await db.rollback()
            if not is_caller_value_error(e):
                # #1742: see handle_remember.
                await _log_tool_usage(
                    db,
                    user_id,
                    "update_memory",
                    start_time,
                    500,
                    args.get("context_id"),
                    workspace_id,
                )
                return _tool_exception_response("update_memory", e)
            await _log_tool_usage(
                db, user_id, "update_memory", start_time, 422, args.get("context_id"), workspace_id
            )
            return _error_response("validation_error", str(e))
        except AuthorizationError as e:
            # Tool guardrails: editing a guardrail row, or adding / removing
            # details.tool_trigger, needs context EDITOR or above.
            await db.rollback()
            await _log_tool_usage(
                db, user_id, "update_memory", start_time, 403, args.get("context_id"), workspace_id
            )
            if e.reason == VIEWER_READ_ONLY_REASON:
                return _viewer_read_only_response("update memories")
            if e.reason == "supersedes_endpoint_not_owned":
                # The candidate can become unavailable after resolution; keep
                # the final edge owner check's uniform refusal, not a guardrail hint.
                return _error_response("permission_denied", e.message)
            return _guardrail_author_denied("change a tool guardrail")
        except QuotaExceededError as e:
            # The create half of an external_id upsert is a remember: a quota
            # refusal is a 429 and the 1 MB size guard a 413 (both used to be
            # logged as a 500 on their way to the dispatcher). The total cap
            # answers like remember's (#3022); the others keep the envelope the
            # dispatcher gave them.
            await db.rollback()
            status_code = 413 if isinstance(e, ContentSizeExceededError) else 429
            await _log_tool_usage(
                db,
                user_id,
                "update_memory",
                start_time,
                status_code,
                args.get("context_id"),
                workspace_id,
            )
            if is_memory_cap(e):
                return await memory_cap_response(db, e, user_id=user_id)
            return _tool_exception_response("update_memory", e)
        except (FeatureNotAvailableError, ConflictError) as e:
            # #3091: the create half of an external_id upsert is a remember.
            await db.rollback()
            await _log_tool_usage(
                db,
                user_id,
                "update_memory",
                start_time,
                e.status_code if is_stored_turn_refusal(e) else 500,
                args.get("context_id"),
                workspace_id,
            )
            if not is_stored_turn_refusal(e):
                raise
            return _tool_exception_response("update_memory", e)
        except Exception:
            await db.rollback()
            await _log_tool_usage(
                db,
                user_id,
                "update_memory",
                start_time,
                500,
                args.get("context_id"),
                workspace_id,
            )
            raise

    # Safety: should never reach here (get_db always yields)
    return _error_response("internal_error", "Database session unavailable")


async def handle_recall_upcoming(
    args: dict[str, Any], user_id: str, workspace_id: UUID | None
) -> list[TextContent]:
    """Pull Time Memories (#877) whose trigger window overlaps a time range.

    Deterministic filter+sort over type='time' memories — NOT semantic recall,
    so it has no Hebbian write side-effects (the recall()-vs-list design rule).
    Soonest-first by trigger_from. The trigger_from/trigger_until columns are
    TEXT fixed-width ISO, so string comparison == chronological comparison.
    """
    if "context_id" not in args:
        return _error_response("missing_fields", "Missing required field: context_id")

    from db.base import get_db
    from services.time_memory import clamp_upcoming_k, query_upcoming_time_memories
    from utils.time_trigger import TriggerValidationError, parse_query_bound

    # Validate inputs up front (before opening a DB session) so a malformed
    # argument is a structured validation_error, not an unhandled crash.
    # #1276: the coerce+clamp is hoisted into the shared time_memory helper so
    # the tool and get_agent_bootstrap share one implementation.
    try:
        k = clamp_upcoming_k(args.get("k", 20))
    except (TypeError, ValueError):
        return _error_response("validation_error", f"k must be an integer, got {args.get('k')!r}")

    try:
        # Re-normalize bounds to fixed-width ISO (and resolve 'now') so the
        # lexical comparison against the TEXT columns is correct. None => no
        # bound on that side.
        q_from = parse_query_bound(args.get("from"))
        q_until = parse_query_bound(args.get("until"))
    except TriggerValidationError as e:
        return _error_response("validation_error", str(e))

    # #1599: items carry `trigger` by default; the full `details` is opt-in.
    # Strictly True (string booleans are coerced at dispatch) so anything
    # unrecognized falls back to the lean shape.
    include_details = args.get("include_details") is True

    start_time = time.time()
    async for db in get_db():
        current_context_id: UUID | None = None
        try:
            current_context_id = _resolve_context_id(args["context_id"])
            # Read path: uniform context_not_found on any deny (CWE-639 / OWASP
            # A01), mirroring handle_recall. #2007: the operation makes an
            # agent binding deny here leave its audit row.
            current_context = await _resolve_context_for_read(
                db, user_id, current_context_id, operation="recall_upcoming"
            )

            results = await query_upcoming_time_memories(
                db,
                current_context_id,
                q_from=q_from,
                q_until=q_until,
                k=k,
                include_details=include_details,
            )
            if include_details:
                results = omit_field_to_fit(results, "details", _DETAILS_RESULTS_BUDGET)
            await _log_tool_usage(
                db, user_id, "recall_upcoming", start_time, 200, current_context_id, workspace_id
            )
            # #3165 (§4.3): the lane's access-event row.
            from services.memory_access_event_writer import emit_read_success

            await emit_read_success(
                "recall_upcoming",
                user_id=user_id,
                **lane_row(current_context, len(results), start_time),
            )
            return [
                TextContent(
                    type="text",
                    text=_dumps(
                        {
                            "status": "success",
                            "results": results,
                            **_context_response_fields(current_context),
                        }
                    ),
                )
            ]
        except _ContextNotFoundError as e:
            await _log_tool_usage(
                db, user_id, "recall_upcoming", start_time, 404, current_context_id, workspace_id
            )
            return e.to_response()

    return _error_response("internal_error", "Database session unavailable")


async def handle_recall_nearby(
    args: dict[str, Any], user_id: str, workspace_id: UUID | None
) -> list[TextContent]:
    """List memories near a point (#1331) — recall_upcoming's spatial twin.

    Deterministic filter+sort over the generated location_lat/location_lon
    columns — NOT semantic recall, so no Hebbian write side-effects. Nearest
    first with distance_m.

    Privacy invariant (spec §7-6): the query point is precise user location —
    neither this handler nor the geo_memory service logs lat/lon, and the
    validation errors below never echo the coordinate values.
    """
    missing = [field for field in ("context_id", "lat", "lon") if field not in args]
    if missing:
        return _error_response("missing_fields", f"Missing required field(s): {', '.join(missing)}")

    from db.base import get_db
    from services.geo_memory import query_nearby_memories
    from utils.geo_location import (
        LocationValidationError,
        clamp_nearby_k,
        clamp_radius_m,
        validate_query_coords,
    )

    # Validate inputs up front (before opening a DB session) so a malformed
    # argument is a structured validation_error — the recall_upcoming pattern.
    # Query coordinates are held to the write-side standard (bool/string
    # numerics rejected; MCP arg coercion does not recurse into numbers here).
    try:
        lat, lon = validate_query_coords(args["lat"], args["lon"])
    except LocationValidationError as e:
        return _error_response("validation_error", str(e))
    try:
        radius_m = clamp_radius_m(args.get("radius_m"))
    except (LocationValidationError, TypeError, ValueError):
        return _error_response("validation_error", "radius_m must be a finite number")
    try:
        k = clamp_nearby_k(args.get("k", 20))
    except (TypeError, ValueError):
        return _error_response("validation_error", f"k must be an integer, got {args.get('k')!r}")
    # #1743: items carry details.location by default; the full details is
    # opt-in (strictly True, as recall_upcoming) and held to a reply budget.
    include_details = args.get("include_details") is True

    start_time = time.time()
    async for db in get_db():
        current_context_id: UUID | None = None
        try:
            current_context_id = _resolve_context_id(args["context_id"])
            # Read path: uniform context_not_found on any deny (CWE-639 / OWASP
            # A01), mirroring handle_recall. Cross-context nearby deliberately
            # does not exist — it would be a location-disclosure oracle across
            # private contexts. #2007: the operation makes an agent binding
            # deny here leave its audit row.
            current_context = await _resolve_context_for_read(
                db, user_id, current_context_id, operation="recall_nearby"
            )

            results = await query_nearby_memories(
                db,
                current_context_id,
                lat=lat,
                lon=lon,
                radius_m=radius_m,
                k=k,
                include_details=include_details,
            )
            if include_details:
                results = omit_field_to_fit(results, "details", _DETAILS_RESULTS_BUDGET)
            await _log_tool_usage(
                db, user_id, "recall_nearby", start_time, 200, current_context_id, workspace_id
            )
            # #3165 (§4.3): the lane's access-event row.
            from services.memory_access_event_writer import emit_read_success

            await emit_read_success(
                "recall_nearby",
                user_id=user_id,
                **lane_row(current_context, len(results), start_time),
            )
            return [
                TextContent(
                    type="text",
                    text=_dumps(
                        {
                            "status": "success",
                            "results": results,
                            **_context_response_fields(current_context),
                        }
                    ),
                )
            ]
        except _ContextNotFoundError as e:
            await _log_tool_usage(
                db, user_id, "recall_nearby", start_time, 404, current_context_id, workspace_id
            )
            return e.to_response()

    return _error_response("internal_error", "Database session unavailable")


async def handle_load_pinned(
    args: dict[str, Any], user_id: str, workspace_id: UUID | None
) -> list[TextContent]:
    """Deterministically load a context's always-delivery memories (#886).

    The deterministic counterpart to recall(): returns the complete, unranked,
    bounded delivery_mode='always' set for the context — no embeddings, no
    Hebbian write side-effects (the recall()-vs-list design rule). Items are
    L1+L2 only; fetch full content via reference(). On cap-exceeded the response
    carries truncated=true + total_available (never a silent truncation).
    """
    if "context_id" not in args:
        return _error_response("missing_fields", "Missing required field: context_id")

    from db.base import get_db
    from services.memory_service import MemoryService

    cap = args.get("cap")
    max_chars, arg_error = _parse_max_chars_arg(args)
    if arg_error:
        return arg_error
    start_time = time.time()
    async for db in get_db():
        current_context_id: UUID | None = None
        try:
            current_context_id = _resolve_context_id(args["context_id"])
            # Read path: uniform context_not_found on any deny (CWE-639 / OWASP
            # A01), mirroring handle_recall / handle_recall_upcoming.
            current_context = await _resolve_context_for_read(
                db, user_id, current_context_id, operation="load_pinned"
            )

            service = MemoryService(db)
            result = await execute_with_timeout(
                service.load_pinned(
                    user_id=user_id,
                    current_context_id=current_context_id,
                    current_workspace_id=workspace_id,
                    cap=cap,
                ),
                operation_name="load_pinned",
            )

            await _log_tool_usage(
                db, user_id, "load_pinned", start_time, 200, current_context_id, workspace_id
            )
            envelope, cut = _bound_list_envelope(
                {
                    "status": "success",
                    "memories": [
                        {
                            "memory_id": str(m.memory_id),
                            "summary": m.summary,
                            "context_summary": m.context_summary,
                            "type": m.type,
                            "importance": m.importance,
                            "delivery_mode": m.delivery_mode,
                        }
                        for m in result.memories
                    ],
                    "total_available": result.total_available,
                    "truncated": result.truncated,
                    "cap": result.cap,
                    **_context_response_fields(current_context),
                },
                ("memories",),
                max_chars,
            )
            envelope["truncated"] = result.truncated or cut["memories"]
            return [TextContent(type="text", text=_dumps(envelope))]
        except _ContextNotFoundError as e:
            await _log_tool_usage(
                db, user_id, "load_pinned", start_time, 404, current_context_id, workspace_id
            )
            return e.to_response()
        except ValueError as e:
            if not is_caller_value_error(e):
                # #1742: server-side library error, not the caller's argument.
                await _log_tool_usage(
                    db, user_id, "load_pinned", start_time, 500, current_context_id, workspace_id
                )
                return _tool_exception_response("load_pinned", e)
            await _log_tool_usage(
                db, user_id, "load_pinned", start_time, 422, current_context_id, workspace_id
            )
            return _error_response("validation_error", str(e))

    return _error_response("internal_error", "Database session unavailable")


def _guardrail_item_payload(item: Any) -> dict[str, Any]:
    """Project one ``GuardrailItem`` onto the MCP envelope (timestamps as UTC ``Z``)."""
    return {
        "memory_id": str(item.memory_id),
        "summary": item.summary,
        "context_summary": item.context_summary,
        "type": item.type,
        "importance": item.importance,
        "delivery_mode": item.delivery_mode,
        "tool_trigger": item.tool_trigger,
        "source_type": item.source_type,
        "authored_by_caller": item.authored_by_caller,
        "created_at": to_utc_iso(item.created_at),
        "updated_at": to_utc_iso(item.updated_at),
    }


def _guardrail_index_payload(item: Any) -> dict[str, Any]:
    """Project one ``GuardrailIndexItem`` onto the MCP envelope (``summary_cut`` only when cut)."""
    return {
        "memory_id": str(item.memory_id),
        "summary": item.summary,
        **({"summary_cut": True} if item.summary_cut else {}),
        "type": item.type,
        "authored_by_caller": item.authored_by_caller,
        "updated_at": to_utc_iso(item.updated_at),
    }


# The index lane's keys at their longest (``null`` is longer than ``[]``).
_INDEX_KEYS_RESERVE = max(
    len(',"index":[],"index_truncated":false'),
    len(',"index":null,"index_truncated":false'),
)


def _fit_index_lane(
    envelope: dict[str, Any], index: list[dict[str, Any]] | None, max_chars: int
) -> dict[str, Any]:
    """Add the index lane (#2334) into what the guardrail lanes left of ``max_chars``.

    The pinned and tool-triggered lanes are fitted first and keep priority;
    the index keeps the newest rows that fit and ``index_truncated`` says
    when rows were cut (``index_total_available`` keeps the count before the cut).
    """
    if index is None:
        return {**envelope, "index": None, "index_truncated": False}
    shell = {**envelope, "index": [], "index_truncated": False}
    kept = fit_items(index, max_chars - json_chars(shell))
    return {**envelope, "index": index[:kept], "index_truncated": kept < len(index)}


async def handle_load_guardrails(
    args: dict[str, Any], user_id: str, workspace_id: UUID | None
) -> list[TextContent]:
    """Deterministically load a context's guardrail set for a client-side hook.

    ``handle_load_pinned``'s twin: pinned memories (``delivery_mode='always'``)
    plus memories marked with ``details.tool_trigger``, trusted tier only, each
    lane ordered ``importance DESC, created_at ASC, id ASC`` and capped on its
    own. No embeddings, no Hebbian write; the response carries the shared
    payload ``format`` and the served-set ``version`` (docs/mcp-tools.md §
    Tool guardrails). The stored patterns are returned as data — never
    compiled or run here.
    """
    if "context_id" not in args:
        return _error_response("missing_fields", "Missing required field: context_id")

    from db.base import get_db
    from services.memory_service import MemoryService

    cap = args.get("cap")
    max_chars, arg_error = _parse_max_chars_arg(args)
    if arg_error:
        return arg_error
    start_time = time.time()
    async for db in get_db():
        current_context_id: UUID | None = None
        try:
            current_context_id = _resolve_context_id(args["context_id"])
            # Read path: uniform context_not_found on any deny (CWE-639),
            # mirroring handle_load_pinned.
            current_context = await _resolve_context_for_read(
                db, user_id, current_context_id, operation="load_guardrails"
            )

            service = MemoryService(db)
            result = await execute_with_timeout(
                service.load_guardrails(
                    user_id=user_id,
                    current_context_id=current_context_id,
                    current_workspace_id=workspace_id,
                    cap=cap,
                ),
                operation_name="load_guardrails",
            )

            await _log_tool_usage(
                db, user_id, "load_guardrails", start_time, 200, current_context_id, workspace_id
            )
            # The tool-triggered lane goes first: a client hook enforces it,
            # while the pinned lane is advisory context (#1743).
            envelope, cut = _bound_list_envelope(
                {
                    "status": "success",
                    "format": result.format,
                    "version": result.version,
                    "pinned": [_guardrail_item_payload(i) for i in result.pinned],
                    "tool_triggered": [_guardrail_item_payload(i) for i in result.tool_triggered],
                    "total_available": result.total_available,
                    "truncated": result.truncated,
                    "cap": result.cap,
                    "pinned_cap": result.pinned_cap,
                    "pinned_total_available": result.pinned_total_available,
                    "pinned_truncated": result.pinned_truncated,
                    "tool_triggered_total_available": result.tool_triggered_total_available,
                    "tool_triggered_truncated": result.tool_triggered_truncated,
                    "index_total_available": result.index_total_available,
                    **_context_response_fields(current_context),
                },
                ("tool_triggered", "pinned"),
                # Room for the index lane's keys, so the guardrail lanes are
                # fitted against the same envelope the index is added to.
                max_chars - _INDEX_KEYS_RESERVE,
            )
            envelope["pinned_truncated"] = result.pinned_truncated or cut["pinned"]
            envelope["tool_triggered_truncated"] = (
                result.tool_triggered_truncated or cut["tool_triggered"]
            )
            envelope["truncated"] = (
                envelope["pinned_truncated"] or envelope["tool_triggered_truncated"]
            )
            envelope = _fit_index_lane(
                envelope,
                None
                if result.index is None
                else [_guardrail_index_payload(i) for i in result.index],
                max_chars,
            )
            return [TextContent(type="text", text=_dumps(envelope))]
        except _ContextNotFoundError as e:
            await _log_tool_usage(
                db, user_id, "load_guardrails", start_time, 404, current_context_id, workspace_id
            )
            return e.to_response()
        except ValueError as e:
            if not is_caller_value_error(e):
                # #1742: server-side library error, not the caller's argument.
                await _log_tool_usage(
                    db,
                    user_id,
                    "load_guardrails",
                    start_time,
                    500,
                    current_context_id,
                    workspace_id,
                )
                return _tool_exception_response("load_guardrails", e)
            await _log_tool_usage(
                db, user_id, "load_guardrails", start_time, 422, current_context_id, workspace_id
            )
            return _error_response("validation_error", str(e))

    return _error_response("internal_error", "Database session unavailable")


def _recall_envelope(
    result: Any,
    context: Any,
    verbosity: str = "full",
    explore_hints_omitted: str | None = None,
    order: str = "relevance",
) -> dict[str, Any]:
    """Build the recall MCP envelope from a ``RecallResponse``.

    Kept out of the handler so the response-size guard
    (``tests/mcp_server/test_recall_envelope.py``) measures the text clients
    actually receive rather than a copy of this projection.

    Args:
        result: The ``RecallResponse`` from ``MemoryService.recall``.
        context: The resolved primary context.
        verbosity: ``"full"``, ``"compact"`` (#2002) or ``"minimal"`` (#3155:
            minimal rows; ``confidence`` is its level only; no ``context_*``,
            ``related_tags`` or ``hint``; lane rows without content).
        explore_hints_omitted: Why hints were not generated, when asked for (#2470).
        order: ``"relevance"`` or ``"date"`` (#3004). With ``"date"`` each item
            carries ``date`` / ``date_source`` right after ``memory_id`` and the
            envelope says ``order: "date"``; the items stay in relevance order
            here (``_recall_reply`` sorts them after the budget steps).

    Returns:
        The envelope ``handle_recall`` serializes.
    """
    results_data = [recall_result_item(r, verbosity) for r in result.results]
    if order == "date":
        results_data = [
            _dated_item(item, r) for item, r in zip(results_data, result.results, strict=True)
        ]
    response_data: dict[str, Any] = {}
    # Issue #1047: top-level relevance confidence (level=none → the agent
    # can stop probing early / go external instead of hallucinating). #2002:
    # the first key, so the verdict is read before the hits.
    minimal = verbosity == "minimal"
    if result.confidence is not None:
        response_data["confidence"] = (
            {"level": result.confidence.level} if minimal else result.confidence.model_dump()
        )
    response_data |= {
        "status": "success",
        "results": results_data,
        "count": len(results_data),
    }
    if order == "date":
        response_data["order"] = "date"
    # #3149: the request's own weights and the fusion they ran; absent without.
    hybrid_weights = getattr(result, "hybrid_weights", None)
    if isinstance(hybrid_weights, RecallHybridWeights):
        response_data["hybrid_weights"] = hybrid_weights.model_dump()
    # #3014: the user facts lane's rows, after count (which counts results
    # only); present, possibly empty, when the lane ran. The type check keeps a
    # loose stand-in result (a bare mock) from inventing one.
    user_facts = getattr(result, "user_facts", None)
    if isinstance(user_facts, list):
        response_data["user_facts"] = [
            _without_content(recall_result_item(r, verbosity))
            if minimal
            else recall_result_item(r, verbosity)
            for r in user_facts
        ]
    # #3245: one Sleep topic bundle, right after the lane; never at minimal
    # verbosity. Absent unless the recall attached one.
    topic_bundles = getattr(result, "topic_bundles", None)
    if isinstance(topic_bundles, list) and topic_bundles and not minimal:
        response_data["topic_bundles"] = [b.model_dump(mode="json") for b in topic_bundles]
    if minimal:
        # #3155: the caller named the context; related_tags and the hint are
        # suggestions a minimal reply leaves out.
        response_data |= _recall_signals(result, explore_hints_omitted)
        return response_data
    response_data |= _context_response_fields(context)
    # #1599: tag + count only. ``RelatedTagItem.sample_summary`` (still served
    # over REST) repeats, in full, a summary that is already in ``results`` —
    # up to 10 times per response on this surface. #1851: absent when there
    # are none (an empty recall), like the other empty annotations.
    if result.related_tags:
        response_data["related_tags"] = [
            {"tag": tag.tag, "count": tag.count} for tag in result.related_tags
        ]
    # #2754: the opt-in pointer at list(), right after related_tags; absent
    # (never null) when there is none. The type check keeps a loose stand-in
    # result (a bare mock) from inventing one.
    hint = getattr(result, "hint", None)
    if isinstance(hint, str):
        response_data["hint"] = hint
    response_data |= _recall_signals(result, explore_hints_omitted)
    return response_data


def _recall_signals(result: Any, explore_hints_omitted: str | None) -> dict[str, Any]:
    """The tail of a recall envelope every verbosity keeps: hints, suggestions, degraded."""
    response_data: dict[str, Any] = {}
    if result.explore_hints is not None:
        response_data["explore_hints"] = [
            {"memory_id": str(h.memory_id), "reason": h.reason} for h in result.explore_hints
        ]
    if explore_hints_omitted is not None:
        response_data["explore_hints_omitted"] = explore_hints_omitted

    # #1503: only present on an empty tag-filtered recall — it tells the
    # agent whether the topic is absent or just spelled differently.
    if result.tag_suggestions:
        response_data["tag_suggestions"] = result.tag_suggestions

    # #1515: this envelope is hand-built, so a new RecallResponse field
    # does NOT reach MCP clients on its own — it has to be copied.
    # The agent needs it: served without the semantic arm, ``confidence``
    # rests on a different basis, so a low level here means "the search
    # was impaired", not "nothing relevant is stored".
    response_data.update(_degraded_response_fields(result))
    return response_data


def _without_content(item: dict[str, Any]) -> dict[str, Any]:
    """``item`` without its content keys (``RECALL_CONTENT_KEYS``)."""
    return {key: value for key, value in item.items() if key not in RECALL_CONTENT_KEYS}


def _dated_item(item: dict[str, Any], r: Any) -> dict[str, Any]:
    """``item`` with ``date`` and ``date_source`` right after ``memory_id`` (#3004)."""
    day, source = row_date(r)
    memory_id = item["memory_id"]
    rest = {key: value for key, value in item.items() if key != "memory_id"}
    return {"memory_id": memory_id, "date": day, "date_source": source, **rest}


# What _bound_recall_envelope keeps back before it counts a reply as fitting:
# room for the omitted flag (_CONTEXT_SUMMARY_OMITTED_RESERVE, which
# _bound_list_envelope subtracts) and one separator per item where the
# serialized array has one fewer. A reply within this much of max_chars is
# still cut there, so the content fit aims below it (#2124).
_RECALL_BOUND_RESERVE = _CONTEXT_SUMMARY_OMITTED_RESERVE + 1


# #3245: the share of max_chars the rows past the USER_FACTS_ROWS-th of a lane
# (a context's row cap) may bring it to: max_chars // _LANE_SHARE_DIVISOR.
_LANE_SHARE_DIVISOR = 4

# #3245: present, true, only when lane rows were dropped (#1599: absence is the
# signal), so a reply that dropped none keeps its shape.
_LANE_TRUNCATED_KEY = "user_facts_truncated"


def _fit_user_facts(envelope: dict[str, Any], max_chars: int) -> dict[str, Any]:
    """Hold the rows past the second of a longer lane to a quarter (#3245).

    The steps after this one were written for a lane of at most
    ``USER_FACTS_ROWS`` rows: all its rows lose their content together, and
    the lane is dropped whole. A lane a context's row cap made longer is
    first fitted here, so that a cap never gives fewer rows than the lane
    without one:

    - its first ``USER_FACTS_ROWS`` rows (the head) are never changed here;
      the later steps treat them as they treat a lane without a cap;
    - the rows past them (the tail) fit when ``json_chars`` of the whole lane
      is at most ``max_chars // 4``, so the head counts against the share and
      the tail gets what it leaves. Over that, the tail's rows lose their
      content from the lowest rank up, then are dropped from the lowest rank,
      until the lane fits or the tail is empty.

    The head and the tail's rows are the same whatever the cap, and the tail
    keeps its longest prefix that fits once its content is off, so a higher
    cap never keeps fewer rows. When rows were dropped the reply carries
    ``user_facts_truncated: true``. A lane of at most two rows is returned
    untouched, so a reply without a cap stays as it was.
    """
    from services.user_facts_lane import USER_FACTS_ROWS

    lane = envelope.get("user_facts")
    if not isinstance(lane, list) or len(lane) <= USER_FACTS_ROWS:
        return envelope
    share = max_chars // _LANE_SHARE_DIVISOR
    items = list(lane)
    for index in range(len(items) - 1, USER_FACTS_ROWS - 1, -1):
        if json_chars(items) <= share:
            break
        if any(key in items[index] for key in RECALL_CONTENT_KEYS):
            items[index] = _without_content(items[index])
    while len(items) > USER_FACTS_ROWS and json_chars(items) > share:
        items.pop()
    if items == lane:
        return envelope
    fitted = {**envelope, "user_facts": items}
    if len(items) < len(lane):
        fitted[_LANE_TRUNCATED_KEY] = True
    return fitted


def _without_unfit_bundle(envelope: dict[str, Any], max_chars: int) -> dict[str, Any]:
    """``envelope`` without ``topic_bundles`` when it does not fit with it (#3245).

    The bundle is derived and optional: it goes whole before any stored row
    (a results row or a lane row) gives up its content or is cut. Runs after
    :func:`_fit_user_facts`, whose cut of a long lane's tail does not depend
    on the bundle, so the bundle is measured against the lane as shipped.
    """
    if "topic_bundles" not in envelope:
        return envelope
    if json_chars(envelope) <= max_chars - _RECALL_BOUND_RESERVE:
        return envelope
    return {key: value for key, value in envelope.items() if key != "topic_bundles"}


def _fit_recall_content(envelope: dict[str, Any], max_chars: int) -> dict[str, Any]:
    """Lower the number of results that carry content until the reply fits (#2124).

    Content is the first thing to go over ``max_chars``: from the lowest-ranked
    result that carries it upwards, a result loses its content keys (it keeps
    its whole summary) until the reply fits or no content is left. When any was
    removed, ``full_applied`` is the number of results still carrying content;
    it is absent otherwise. Whatever still does not fit is then cut by
    :func:`_bound_recall_envelope` as before.
    """
    limit = max_chars - _RECALL_BOUND_RESERVE
    total = json_chars(envelope)
    if total <= limit:
        return envelope
    results = envelope["results"]
    with_content = [i for i, item in enumerate(results) if "content" in item]
    if not with_content:
        return envelope
    # Room for the flag itself (its value is at most a three-digit count).
    target = limit - json_chars({"full_applied": RECALL_MAX_FULL}) + 1
    results = list(results)
    while with_content and total > target:
        index = with_content.pop()
        item = dict(results[index])
        for key in RECALL_CONTENT_KEYS:
            if key in item:
                # Never the first member (memory_id is), so it costs its comma.
                total -= _member_chars(key, item.pop(key))
        results[index] = item
    return {**envelope, "results": results, "full_applied": len(with_content)}


def _bound_recall_envelope(envelope: dict[str, Any], max_chars: int) -> dict[str, Any]:
    """Hold a recall reply to ``max_chars`` characters (#1743).

    k=100 measured 86k characters on real data. Over budget, context_summary
    is left out of every result first (``context_summary_omitted``), then the
    lowest-ranked results are cut: ``truncated: true`` and ``count`` is the
    number returned. Absent when nothing was cut (#1599: absence is the signal).
    """
    bounded, cut = _bound_list_envelope(envelope, ("results",), max_chars)
    if cut["results"]:
        bounded["count"] = len(bounded["results"])
        bounded["truncated"] = True
        # #2754: the hint's "N shown" counted the page before the cut; a reply
        # never states a count that is not true, so a cut reply carries none.
        bounded.pop("hint", None)
    return bounded


# The cut flag _bound_recall_envelope adds after it has counted the rows.
_TRUNCATED_RESERVE = len('"truncated":true,')


def _cut_recall_envelope(envelope: dict[str, Any], max_chars: int) -> dict[str, Any]:
    """:func:`_bound_recall_envelope`, without the overshoot of its cut flag (#3155).

    The bound keeps back room for ``context_summary_omitted`` but not for
    ``truncated``, so a cut that also omits context_summary could end up to
    16 characters over ``max_chars`` with rows left. Such a reply is cut once
    more with the flag's room kept back: one row fewer, never a shell part.
    A reply that fits is returned as the bound made it.
    """
    reply = _bound_recall_envelope(envelope, max_chars)
    if reply.get("truncated") and reply["results"] and json_chars(reply) > max_chars:
        reply = _bound_recall_envelope(envelope, max_chars - _TRUNCATED_RESERVE)
    return reply


def _recall_reply(
    result: Any,
    context: Any,
    verbosity: str,
    max_chars: int,
    explore_hints_omitted: str | None = None,
    order: str = "relevance",
) -> dict[str, Any]:
    """The reply ``handle_recall`` serializes: the envelope, fitted then cut.

    One function, so that whatever measures a recall reply (the local
    related-index runner, #2728) builds the text the tool sends.

    #3004: under ``order="date"`` the content fit and the cut run on the
    relevance order, as without it (a row loses content or is cut because it
    ranks lowest, never because of its day); only then are the rows sorted by
    date (:func:`utils.recall_order.date_sort_key`). Sorting moves no
    character, so the reply still fits ``max_chars``.

    #3155: only when the cut leaves no row of a recall that found some, or a
    recall that found none is over ``max_chars``, does :func:`_fit_recall_shell`
    trim the shell. A reply with rows left is never touched by it.

    #3245: the rows past the second of a longer lane (a context's row cap)
    are first held to a quarter of ``max_chars`` by :func:`_fit_user_facts`,
    before any results row gives up its content; the first two rows are
    fitted as a lane without a cap is. A topic bundle (#3245) is left out
    whole when the reply with it does not fit (:func:`_without_unfit_bundle`),
    measured after that lane cut (which holds the tail to its share whatever
    the rest of the reply is) and before any results row gives up content.
    """
    # #3245: the rows past the second of a longer lane are held to its share
    # first (whatever the reply's size); then a topic bundle that does not
    # fit is left out, before any results row gives up its content.
    fitted = _fit_recall_content(
        _without_unfit_bundle(
            _fit_user_facts(
                _recall_envelope(result, context, verbosity, explore_hints_omitted, order),
                max_chars,
            ),
            max_chars,
        ),
        max_chars,
    )
    # #3014: the user facts rows keep their content while results can give
    # theirs up; when that is not enough they lose it too, then results are cut.
    if "user_facts" in fitted and json_chars(fitted) > max_chars - _RECALL_BOUND_RESERVE:
        fitted["user_facts"] = [_without_content(item) for item in fitted["user_facts"]]
    reply = _cut_recall_envelope(fitted, max_chars)
    if not reply["results"] and (fitted["results"] or json_chars(reply) > max_chars):
        reply = _fit_recall_shell(fitted, max_chars)
    if order == "date":
        # #3212: the rows' own key (instant, created_at, id), not the day alone.
        keys = {str(r.memory_id): date_sort_key(r) for r in result.results}
        reply["results"] = sorted(reply["results"], key=lambda item: keys[item["memory_id"]])
    return reply


# #3155: the shell parts a small-budget reply gives up, in this order, before
# it gives up its top row.
_RECALL_SHELL_TRIM_ORDER = ("related_tags", "hint", "explore_hints", "user_facts")


def _fit_recall_shell(fitted: dict[str, Any], max_chars: int) -> dict[str, Any]:
    """Fit a reply whose shell leaves no room for a row (#3155).

    From ``fitted`` (content already fitted), the shell parts of
    ``_RECALL_SHELL_TRIM_ORDER`` are left out one at a time, each followed by
    the usual cut, until the reply fits with at least one row (or, for a
    recall that found none, just fits). When even the bare shell leaves no room,
    the top row is kept anyway, over budget, as public recall does: one row
    the agent can read beats ``results: []``. ``count`` and ``truncated``
    follow the rows returned.
    """
    from services.user_facts_lane import USER_FACTS_ROWS

    shell = dict(fitted)
    reply = _cut_recall_envelope(shell, max_chars)
    for key in _RECALL_SHELL_TRIM_ORDER:
        if key not in shell:
            continue
        if key == "user_facts" and len(shell[key]) > USER_FACTS_ROWS:
            # #3245: the rows past the second go before the lane goes whole,
            # so a row cap never leaves out a lane a reply without one keeps.
            shell[key] = shell[key][:USER_FACTS_ROWS]
            shell[_LANE_TRUNCATED_KEY] = True
            reply = _cut_recall_envelope(shell, max_chars)
            if json_chars(reply) <= max_chars and (reply["results"] or not shell["results"]):
                return reply
        del shell[key]
        if key == "user_facts":
            shell.pop(_LANE_TRUNCATED_KEY, None)
        reply = _cut_recall_envelope(shell, max_chars)
        if json_chars(reply) <= max_chars and (reply["results"] or not shell["results"]):
            return reply
    if shell["results"] and not reply["results"]:
        top = {k: v for k, v in shell["results"][0].items() if k != "context_summary"}
        reply["results"] = [top]
        reply["count"] = 1
        if len(shell["results"]) == 1:
            reply.pop("truncated", None)
    return reply


# #3022: the most a recall reply waits for its delivery stamp (a connection
# from the pool plus one SKIP LOCKED statement).
DELIVERY_STAMP_TIMEOUT_SECONDS = 2.0


async def _record_reply_delivery(service: Any, reply: dict[str, Any]) -> None:
    """Stamp the delivery (#3022) of the rows whose content ``reply`` carries.

    The reply is final here (fitted, cut and sorted by :func:`_recall_reply`),
    so a row the fit left summary-only, or cut, is not stamped. The stamp is
    bookkeeping: it runs within :data:`DELIVERY_STAMP_TIMEOUT_SECONDS`, and a
    stamp that fails or runs out of time is logged and leaves the reply as it
    is, as with the access statistics.
    """
    lane = reply.get("user_facts") or []
    shipped = [UUID(item["memory_id"]) for item in (*reply["results"], *lane) if "content" in item]
    if not shipped:
        return
    try:
        await asyncio.wait_for(
            service.record_delivery(shipped), timeout=DELIVERY_STAMP_TIMEOUT_SECONDS
        )
    except TimeoutError:
        logger.warning("delivery_stamp_timeout rows=%d", len(shipped))


async def handle_recall(
    args: dict[str, Any], user_id: str, workspace_id: UUID | None
) -> list[TextContent]:
    """Search memories with configurable mode (hybrid/semantic/keyword)."""
    if "query" not in args:
        return _error_response("missing_fields", "Missing required field: query")

    # Issue #81: Require either context_id or context_ids
    if "context_id" not in args and "context_ids" not in args:
        return _error_response(
            "missing_fields",
            "Missing required field: context_id or context_ids. Use list_contexts() to find available IDs.",
        )

    from db.base import get_db
    from models.schemas import RecallRequest
    from services.memory_service import MemoryService

    # #3155: recall's own floor (2,000); verbosity="full" is checked below.
    try:
        max_chars = parse_max_chars(args.get("max_chars"), minimum=RECALL_MIN_MAX_CHARS)
    except BudgetArgumentError as e:
        return _budget_error_response(e)
    # #2002: an omitted (or null) verbosity follows the deployment default,
    # "compact" unless MCP_RECALL_DEFAULT_VERBOSITY says otherwise.
    from config.settings import get_settings

    settings = get_settings()
    verbosity = args.get("verbosity")
    defaulted = verbosity is None
    if defaulted:
        verbosity = settings.mcp_recall_default_verbosity
    if verbosity not in RECALL_VERBOSITIES:
        return _error_response(
            "validation_error",
            "verbosity must be 'compact', 'minimal' or 'full'",
            received=verbosity,
        )
    # #3155: as bootstrap refuses format="full" under 10,000 (#2126).
    if verbosity == "full" and max_chars < MIN_MAX_CHARS:
        which = "verbosity 'full' (this deployment's default)" if defaulted else "verbosity 'full'"
        return _error_response(
            "validation_error",
            f"{which} needs max_chars of at least {MIN_MAX_CHARS}; pass verbosity "
            "'compact' or 'minimal', or raise max_chars.",
            received=max_chars,
        )

    # #2124: how many of the top results carry content. ``type(x) is int`` so
    # bool, which subclasses int, is refused. The tool's default (3) is applied
    # here, not in the service, which ships no content unless asked.
    full = args.get("full")
    # #2124: a defaulted full inlines content on trusted rows only; an
    # explicit one is the caller's deliberate request, every row eligible.
    content_trusted_only = full is None
    if full is None:
        # #2140: the deployment default (MCP_RECALL_DEFAULT_FULL, 3 unless
        # set); still a default, so the trusted-only rule above holds.
        full = settings.mcp_recall_default_full
    elif type(full) is not int or not 0 <= full <= RECALL_MAX_FULL:
        return _error_response(
            "invalid_argument",
            f"full must be an integer between 0 and {RECALL_MAX_FULL} "
            "(how many of the top results carry content; 0 for summaries only).",
            received=full,
        )

    # #3004: "date" returns the same rows oldest first. Omitted (or null) is
    # "relevance", the reply as before.
    order = args.get("order")
    if order is None:
        order = "relevance"
    if not isinstance(order, str) or order not in RECALL_ORDERS:
        return _error_response(
            "invalid_argument", "order must be 'relevance' or 'date'", received=order
        )

    # #3149: this call's own hybrid weights; checked here so a bad pair is an
    # invalid_argument, not a RecallRequest validation error.
    try:
        validate_hybrid_weights(
            args.get("semantic_weight"), args.get("bm25_weight"), args.get("search_mode")
        )
    except ValueError as exc:
        return _error_response("invalid_argument", str(exc))

    # #2470: a hint is a seed for explore(), so a URL that does not list explore
    # gets a reason instead of seeds its model cannot follow up.
    include_explore_hints = args.get("include_explore_hints", False)
    explore_hints_omitted = (
        not_listed_reason("explore", get_mcp_tool_view_query()) if include_explore_hints else None
    )
    # #2773: on the google view recall is advertised read-only, so it makes no
    # learning writes (Hebbian pass, promotion) and adds no hint naming list().
    learning = not is_google_view(get_mcp_tool_view_query())

    request = RecallRequest(
        query=args["query"],
        k=args.get("k", 5),
        full=full,
        # #1572: None when omitted → SearchService follows the context's config.
        use_rerank=args.get("use_rerank"),
        filters=args.get("filters"),
        # #1212: pass None through when the caller omitted search_mode so the
        # query router can act on contexts with routing_mode='active';
        # MemoryService resolves None to "hybrid" everywhere else.
        search_mode=args.get("search_mode"),
        include_explore_hints=False if explore_hints_omitted else include_explore_hints,
        # #1208; #3004: a date-ordered recall is a change history, so it
        # includes superseded rows unless the caller says otherwise.
        include_superseded=args.get("include_superseded", order == "date"),
        order=order,
        semantic_weight=args.get("semantic_weight"),
        bm25_weight=args.get("bm25_weight"),
    )

    start_time = time.time()
    async for db in get_db():
        # Bind defensively so the NotFoundException handler below can
        # always reference a concrete context_id. In normal flow this is
        # re-bound at lines below before any path that raises.
        current_context_id: UUID | None = None
        try:
            # Issue #81: Cross-context recall — context_ids overrides context_id
            context_ids_arg = args.get("context_ids")
            cross_context_ids: list[UUID] | None = None
            # #1257: every context read by this call gets its last_used_at
            # touched — but only at commit time on the success path (see the
            # helper's contract), so collect the resolved rows here.
            secondary_contexts: list[Any] = []

            if isinstance(context_ids_arg, list) and context_ids_arg:
                # #1228 review: enforce the inputSchema's maxItems server-side
                # (the schema is advisory for non-validating clients) — a
                # single billable call must not fan out into unbounded
                # permission resolves and attribution rows.
                if len(context_ids_arg) > MAX_CROSS_CONTEXT_IDS:
                    return _error_response(
                        "too_many_context_ids",
                        f"context_ids accepts at most {MAX_CROSS_CONTEXT_IDS} entries.",
                    )
                # Multi-context mode. Use _resolve_context_for_read so deny
                # reasons (private non-creator, not a workspace member, etc.)
                # surface as a uniform context_not_found (CWE-639 / OWASP A01).
                # Order-preserving dedup (#1228 review): duplicated ids would
                # each burn a permission resolve and write an attribution row
                # (including one for the primary itself), inflating the
                # per-context read counts the attribution table exists to fix.
                cross_context_ids = list(
                    dict.fromkeys(_resolve_context_id(cid) for cid in context_ids_arg)
                )
                current_context_id = cross_context_ids[0]
                current_context = await _resolve_context_for_read(
                    db, user_id, current_context_id, operation="recall"
                )
                # #708 H3: all contexts must belong to the same workspace —
                # Option A paid_by routing has a single source-of-truth
                # workspace. Check inline so a mismatch short-circuits
                # before paying further permission lookups.
                #
                # #708 loop 6 (Copilot): also reject MIXED privacy across
                # the list. ``SearchService`` derives a single
                # ``is_shared_context`` value from the primary and applies
                # it to every context's Qdrant filter. If primary is
                # shared and a secondary is private (which the handler
                # permits when the caller is that private context's
                # creator / ContextMember), dropping the ``user_id`` filter
                # would leak memories authored by other users in the
                # private secondary. Rejecting at API boundary mirrors
                # the same-embedding-model invariant pattern below.
                for cid in cross_context_ids[1:]:
                    cross_ctx = await _resolve_context_for_read(
                        db, user_id, cid, operation="recall"
                    )
                    if cross_ctx.workspace_id != current_context.workspace_id:
                        return _error_response(
                            "workspace_mismatch",
                            "All contexts in cross-context recall must belong to "
                            "the same workspace.",
                        )
                    if cross_ctx.is_private != current_context.is_private:
                        return _error_response(
                            "context_privacy_mismatch",
                            "All contexts in cross-context recall must share the "
                            "same privacy setting (all shared or all private).",
                        )
                    secondary_contexts.append(cross_ctx)

                # Validate all contexts use the same embedding model
                from repositories.config_repository import ContextSearchConfigRepository

                config_repo = ContextSearchConfigRepository(db)
                primary_config = await config_repo.create_or_get(current_context_id)
                for cid in cross_context_ids[1:]:
                    cid_config = await config_repo.create_or_get(cid)
                    if cid_config.embedding_model != primary_config.embedding_model:
                        return _error_response(
                            "embedding_model_mismatch",
                            f"All contexts must use the same embedding model. "
                            f"Context {cid} uses '{cid_config.embedding_model}' "
                            f"but primary uses '{primary_config.embedding_model}'.",
                        )
            else:
                # Single context mode (backward compatible)
                if "context_id" not in args:
                    return _error_response(
                        "missing_fields",
                        "Missing required field: context_id (or provide context_ids with 2+ UUIDs).",
                    )
                current_context_id = _resolve_context_id(args["context_id"])
                current_context = await _resolve_context_for_read(
                    db, user_id, current_context_id, operation="recall"
                )

            service = MemoryService(db)
            result = await execute_with_timeout(
                service.recall(
                    request,
                    user_id=user_id,
                    current_context_id=current_context_id,
                    current_workspace_id=workspace_id,
                    # #708 Option A: source workspace pays for shared-context reads.
                    context_workspace_id=current_context.workspace_id,
                    context_ids=cross_context_ids,
                    content_trusted_only=content_trusted_only,
                    # #2728: may add Sleep-indexed one-hop candidates when
                    # RECALL_RELATED_INDEX_ENABLED is set.
                    related_index=True,
                    # #2754: may add the hint towards list() when
                    # RECALL_LIST_HINT_ENABLED is set; only this tool has list.
                    # Not on the google view, whose replies name no other tool
                    # (the opt-in literal is pinned by test_recall_list_hint_callers).
                    list_hint=True if learning else False,
                    # #2773: False on the google view: no Hebbian pass, no
                    # promotion (access bookkeeping still runs).
                    learning=learning,
                    # #3014: the context's user facts lane, where it is on.
                    user_facts_lane=True,
                    # #3245: one Sleep topic bundle, where it is on, and only
                    # for the person's own credential (not an agent-bound,
                    # delegated or connector key): it shows their memories
                    # beyond the page.
                    topic_bundles=get_mcp_notice_eligible(),
                    # #3022: the reply below is fitted to max_chars; the
                    # delivery stamp follows what it carries, not the page.
                    stamp_delivery=False,
                ),
                operation_name="recall",
            )

            # #3288: before the reply is built, so max_chars counts the field.
            lane_rows = result.user_facts if isinstance(result.user_facts, list) else []
            await attach_origins(db, [*result.results, *lane_rows], user_id=user_id)
            # #3372: likewise.
            await attach_measurement_counts(db, [*result.results, *lane_rows])

            # Built before the usage row / commit, as the item projection always
            # was: a result that cannot be rendered fails the call as a whole.
            response_data = _recall_reply(
                result, current_context, verbosity, max_chars, explore_hints_omitted, order
            )

            await _log_tool_usage(
                db,
                user_id,
                "recall",
                start_time,
                200,
                current_context_id,
                workspace_id,
                # #1228: the primary context carries the billable UsageStats
                # row; the other listed contexts get diagnostic attribution
                # rows so per-context read visibility sees them.
                attributed_context_ids=(cross_context_ids[1:] if cross_context_ids else None),
            )
            # #1257: mark every recalled context as used. Ascending-id order
            # keeps concurrent overlapping cross-context recalls deadlock-free
            # (see the helper's contract).
            for touch_ctx in sorted(
                [current_context, *secondary_contexts], key=lambda c: str(c.id)
            ):
                await _touch_context_last_used(db, touch_ctx)
            await db.commit()
            # After the commit: the stamp takes a connection of its own.
            await _record_reply_delivery(service, response_data)

            return [
                TextContent(
                    type="text",
                    text=_dumps(response_data),
                )
            ]
        except _ContextNotFoundError as e:
            await db.rollback()
            return e.to_response()
        except NotFoundException:
            # #708 H2: service raises NotFoundException("Context", ...) for
            # shared-context reads that cannot proceed (e.g. source has no
            # BYOK). Re-cast through _ContextNotFoundError so the response
            # body is byte-identical to a regular deny — callers cannot
            # distinguish "source missing BYOK" from "context does not
            # exist for you" (CWE-639 / OWASP A01).
            await db.rollback()
            await _log_tool_usage(
                db, user_id, "recall", start_time, 404, current_context_id, workspace_id
            )
            if current_context_id is None:
                # Unreachable in practice — current_context_id is bound
                # before any path that can raise NotFoundException — but
                # static analysis cannot prove the invariant.
                return _error_response(
                    "context_not_found",
                    "Context not found or you don't have access to it.",
                    context_id=args.get("context_id"),
                    help="Use list_contexts() to see contexts you have access to.",
                )
            return _ContextNotFoundError(
                current_context_id,
                "Context not found or you don't have access to it.",
            ).to_response()
        except ValueError as e:
            # Malformed free-form ``filters`` input — importance range,
            # score_threshold (#1229), near (#1332; LocationValidationError
            # subclasses ValueError) — is routine client input: return the
            # structured validation_error envelope (the REST route's 422
            # mirror), not an opaque 500-shaped tool crash.
            await db.rollback()
            if not is_caller_value_error(e):
                # #1742: server-side library error, not the caller's filters.
                await _log_tool_usage(
                    db, user_id, "recall", start_time, 500, current_context_id, workspace_id
                )
                return _tool_exception_response("recall", e)
            await _log_tool_usage(
                db, user_id, "recall", start_time, 422, current_context_id, workspace_id
            )
            return _validation_error_response("recall", e)
        except Exception:
            await db.rollback()
            await _log_tool_usage(
                db, user_id, "recall", start_time, 500, args.get("context_id"), workspace_id
            )
            raise

    # Safety: should never reach here (get_db always yields)
    return _error_response("internal_error", "Database session unavailable")


FORGET_CONTEXT_NAMES_TIMEOUT_SECONDS = 2.0


async def _forget_context_names(
    db: Any, current_id: UUID, current_name: str, deleted_context_ids: set[UUID]
) -> dict[UUID, str]:
    """Name only the contexts of successful deletions, in at most one lookup (#3224)."""
    from sqlalchemy import select

    from models.auth import Context

    names = {current_id: current_name}
    other = deleted_context_ids - {current_id}
    if other and db is not None:
        # The deletes have committed. A failed lookup can cost us the name,
        # never the context id or the result of the write.
        try:
            async with asyncio.timeout(FORGET_CONTEXT_NAMES_TIMEOUT_SECONDS):
                stmt = select(Context.id, Context.name).where(Context.id.in_(other))
                names.update((await db.execute(stmt)).all())
        except Exception:
            logger.warning("forget_context_names_unavailable", exc_info=True)
    return names


async def _edited_memory_context(db: Any, current: Any, context_id: UUID | None) -> Any:
    """The context of the memory an in-place update_memory edited (#3237).

    A by-id edit writes the memory where it is; the call's context names
    the reply only when it is that context. The edit has committed, so a
    failed lookup costs the name and flags, never the context id.
    """
    from types import SimpleNamespace

    from models.auth import Context

    if context_id is None or current is None or context_id == current.id:
        return current
    context = None
    try:
        async with asyncio.timeout(FORGET_CONTEXT_NAMES_TIMEOUT_SECONDS):
            context = await db.get(Context, context_id)
    except Exception:
        logger.warning("update_memory_context_unavailable", exc_info=True)
    if context is not None:
        return context
    return SimpleNamespace(
        id=context_id, name=None, display_name=None, is_private=None, is_locked=None
    )


def _context_mismatch_field(
    deleted_context_id: UUID | None, call_context_id: UUID, call_context_name: str
) -> dict[str, Any]:
    """Name the call's context when a by-id forget deleted a memory of another (#3235).

    The call's context, passed or defaulted, does not filter a by-id forget.
    Only for a deletion whose context is known: an unknown one is no mismatch
    the reply can state, and a skipped id never gets the field (it must not
    tell where a memory lives).
    """
    if deleted_context_id is None or deleted_context_id == call_context_id:
        return {}
    return {
        "context_mismatch": {
            "call_context_id": str(call_context_id),
            "call_context_name": call_context_name,
        }
    }


def _deleted_context(prepared: dict[UUID, tuple[UUID, datetime]], memory_uuid: UUID) -> UUID | None:
    """The context a successful by-id deletion was in, or None when the
    service did not record it: never the call's context, which a by-id forget
    does not filter on (#3224)."""
    entry = prepared.get(memory_uuid)
    if entry is None:
        logger.warning("forget_deleted_context_unknown memory_id=%s", memory_uuid)
        return None
    return entry[0]


async def handle_forget(
    args: dict[str, Any], user_id: str, workspace_id: UUID | None
) -> list[TextContent]:
    """Delete memories (soft delete).

    #2480: the committed rows' search points are deleted after the tool
    budget, not inside it (``delete_forgotten_points``, with its own bound,
    ``FORGET_POINT_DELETE_TIMEOUT_SECONDS``). A by-query forget that spent
    most of the budget before its commit would otherwise answer a timeout for
    rows it had deleted. The step never raises and what it leaves stays
    queued for the deferred point delete drain (#2476), so the reply is the
    committed rows either way, as when ``forget`` defers the delete itself.

    #3224: the reply names the context the memory was in, which a by-id
    forget does not filter on. When that is not the call's context, its name
    is read after the commit, also outside the budget, in one lookup bounded
    by ``FORGET_CONTEXT_NAMES_TIMEOUT_SECONDS``; a failed lookup leaves
    ``context_name`` null and never the result of the write.
    """
    from db.base import get_db
    from models.schemas import ForgetRequest
    from services.memory_service import MemoryService

    if args.get("memory_ids") is not None:
        return await _handle_forget_many(args, user_id, workspace_id)

    memory_id = args.get("memory_id")
    request = ForgetRequest(
        memory_id=UUID(memory_id) if memory_id else None,
        query=args.get("query"),
        k=args.get("k", 10),
    )

    start_time = time.time()
    async for db in get_db():
        try:
            current_context_id = _resolve_context_id(args["context_id"])

            # write_role: the member role on the context's own workspace, not
            # the session's.
            current_context = await _resolve_context(
                db, user_id, current_context_id, operation="forget", write_role="delete memories"
            )

            service = MemoryService(db)
            forgotten_points: list[tuple[UUID, UUID, str]] = []
            prepared: dict[UUID, tuple[UUID, datetime]] = {}
            result = await execute_with_timeout(
                service.forget(
                    request,
                    user_id=user_id,
                    current_context_id=current_context_id,
                    key_workspace_id=get_mcp_key_workspace_scope(),
                    # forget(query=...) recalls from the session workspace.
                    current_workspace_id=workspace_id,
                    point_queue=forgotten_points,
                    prepared_deletions=prepared,
                ),
                operation_name="forget",
            )
            if forgotten_points:
                # #2480: outside the budget; never raises.
                await service.delete_forgotten_points(forgotten_points)

            await _log_tool_usage(
                db, user_id, "forget", start_time, 200, current_context_id, workspace_id
            )
            # #1257 review: forget is a memory op too — deletion-only
            # maintenance still counts as using the context.
            await _touch_context_last_used(db, current_context)
            await db.commit()

            # By query, the matches come from the call's context. Nothing
            # deleted answers the call's context too.
            target_id: UUID | None = current_context.id
            if result.deleted_count and request.memory_id is not None:
                target_id = _deleted_context(prepared, request.memory_id)
            names = await _forget_context_names(
                db,
                current_context.id,
                current_context.name,
                {target_id} if target_id is not None else set(),
            )
            return [
                TextContent(
                    type="text",
                    text=_dumps(
                        {
                            "status": "success",
                            "deleted_count": result.deleted_count,
                            "memory_ids": [str(mid) for mid in result.memory_ids],
                            **_restore_help_field(result.deleted_count),  # #3216
                            **_session_response_field(),  # #2044
                            "context_id": str(target_id) if target_id else None,
                            "context_name": names.get(target_id) if target_id else None,
                            **_context_mismatch_field(
                                target_id, current_context.id, current_context.name
                            ),  # #3235
                        }
                    ),
                )
            ]
        except _ContextNotFoundError as e:
            await db.rollback()
            return e.to_response()
        except Exception:
            await db.rollback()
            await _log_tool_usage(
                db, user_id, "forget", start_time, 500, args.get("context_id"), workspace_id
            )
            raise

    # Safety: should never reach here (get_db always yields)
    return _error_response("internal_error", "Database session unavailable")


# #2127: forget(memory_ids=[...]) — the single form applied per id.
FORGET_MAX_IDS = 50
# A per-id row status inside a success/partial reply, not a tool error envelope
# (those go through ``_error_response``).
_FORGET_ROW_ERROR = "error"
# #2191: why an id was left untried. ``error`` stays ``not_attempted``; the
# message carries the reason.
_FORGET_NOT_ATTEMPTED_SESSION = (
    "Not attempted: the database session failed on an earlier id. Retry it."
)
_FORGET_NOT_ATTEMPTED_BUDGET = (
    "Not attempted: the call's time budget was spent on earlier ids. Retry it in a new call."
)
# #2480: the context check before the first id did not finish in the budget.
_FORGET_NOT_ATTEMPTED_GATE = (
    "Not attempted: the call's time budget was spent checking the context. Retry it in a new call."
)
# The least of the budget an id must still have to be tried: an id started
# with a sliver left would only be cancelled mid-forget — rolled back and
# reported ``error`` / ``timeout`` for the caller to verify. A tenth of the
# budget, at most 1 s.
_FORGET_MIN_SLICE_FRACTION = 0.1
_FORGET_MIN_SLICE_MAX = 1.0
# The batch deadline's clock. Tests patch this alias, never ``time.monotonic``
# itself (the event loop reads that).
_monotonic = time.monotonic


def _parse_forget_ids(args: dict[str, Any]) -> tuple[list[UUID], list[TextContent] | None]:
    """The validated ``memory_ids`` of a batch forget, or an ``invalid_argument``."""
    # Falsy counts as absent, as in the single form (some clients send every
    # declared parameter, empty).
    if args.get("memory_id") or args.get("query"):
        return [], _error_response(
            "invalid_argument",
            "Supply exactly ONE of memory_id, memory_ids or query.",
        )
    raw = args.get("memory_ids")
    if not isinstance(raw, list) or not raw:
        return [], _error_response(
            "invalid_argument", "memory_ids must be a non-empty array of memory UUIDs."
        )
    if len(raw) > FORGET_MAX_IDS:
        return [], _error_response(
            "invalid_argument",
            f"memory_ids holds {len(raw)} ids; the limit is {FORGET_MAX_IDS}.",
        )
    ids: list[UUID] = []
    seen: set[UUID] = set()
    for index, value in enumerate(raw):
        try:
            memory_uuid = UUID(value) if isinstance(value, str) else None
        except ValueError:
            memory_uuid = None
        if memory_uuid is None:
            return [], _error_response(
                "invalid_argument", f"memory_ids[{index}] is not a memory UUID."
            )
        if memory_uuid in seen:
            return [], _error_response(
                "invalid_argument", f"memory_ids lists {memory_uuid} more than once."
            )
        seen.add(memory_uuid)
        ids.append(memory_uuid)
    return ids, None


def _forget_error_row(memory_uuid: UUID, failure: Any) -> dict[str, Any]:
    """The row of an id whose forget raised: the canonical error / message."""
    row: dict[str, Any] = {
        "memory_id": str(memory_uuid),
        "status": _FORGET_ROW_ERROR,
        "error": failure.error,
        "message": failure.message,
    }
    if "correlation_id" in failure.fields:
        row["correlation_id"] = failure.fields["correlation_id"]
    return row


def _forget_not_attempted(memory_uuid: UUID, message: str) -> dict[str, Any]:
    """The row of an id left untried (failed session or spent time budget)."""
    return {
        "memory_id": str(memory_uuid),
        "status": _FORGET_ROW_ERROR,
        "error": "not_attempted",
        "message": message,
    }


async def _forgotten_by(
    db: Any, memory_uuid: UUID, user_id: str, prepared: tuple[UUID, datetime] | None
) -> UUID | None:
    """Recover only this attempt's deletion, never a concurrent call by the same user."""
    from sqlalchemy import select

    from models.memory import Memory

    if prepared is None:
        return None
    context_id, deleted_at = prepared
    return await db.scalar(
        select(Memory.context_id).where(
            Memory.id == memory_uuid,
            Memory.context_id == context_id,
            Memory.deleted_by == user_id,
            Memory.deleted_at == deleted_at,
        )
    )


_FORGET_REFUSALS = {"permission_denied": 403, "not_found": 404, "validation_error": 422}


def _forget_usage_status(results: list[dict[str, Any]]) -> int:
    """The status the usage log records: 200 unless every id failed, then the
    refusal class they share (as the single forget would log it), else 500."""
    errors = {r.get("error") for r in results if r["status"] == _FORGET_ROW_ERROR}
    if len(errors) == 0 or any(r["status"] != _FORGET_ROW_ERROR for r in results):
        return 200
    if len(errors) == 1 and (code := next(iter(errors))) in _FORGET_REFUSALS:
        return _FORGET_REFUSALS[code]
    return 500


async def _handle_forget_many(
    args: dict[str, Any], user_id: str, workspace_id: UUID | None
) -> list[TextContent]:
    """``forget(memory_ids=[...])``: each id is forgotten exactly as
    ``forget(memory_id=...)`` would forget it, and reported on its own row.

    ``MemoryService.forget`` commits each id itself, so every id is its own
    transaction, as a sequence of single forgets would be: an id that raises is rolled back
    alone and the others stay deleted. ``deleted`` / ``skipped`` (not found,
    not yours, already gone — one word, so the row is no existence oracle) /
    ``error``. One usage row and one context touch for the whole call.

    #2191: the call has one time budget, the ``forget`` timeout
    (``MCP_TIMEOUT_FORGET``), measured on a monotonic clock from just before
    the first id. Each id waits at most what is left of it, and once it is
    spent — or too little is left for an id to finish (``min_slice``) — every
    remaining id is ``not_attempted`` without being tried, so the
    loop never outlasts one ``forget`` timeout however many ids stall (the
    usage row, touch and commit after it are the single form's own tail, as
    is the one bounded lookup of the deleted rows' context names,
    ``FORGET_CONTEXT_NAMES_TIMEOUT_SECONDS``, #3224).
    An id cancelled at the deadline takes the ordinary exception path: rolled
    back, then ``deleted`` if its commit had landed, else ``error`` /
    ``timeout`` with a correlation id — exactly what the single form reports
    for the same event, and that row's help says to verify before retrying.
    A rollback that fails after such a cancel still flips ``session_ok`` and
    ends the loop — keep that bail-out if the rollback path changes.

    #2201: the search points of the committed ids go once, after the loop
    (``delete_forgotten_points``), not per id: that step takes the global
    point-writer lock. It has its own short bound, which comes after the
    budget like the usage row, and it fails soft: each forget queued its
    points in its own commit, and the deferred point delete drain (#2476)
    retries what this step did not delete.

    #2480: the context gate (``MemoryService.forget_context_gate``) runs once,
    inside the budget, before the first id, and each id's forget reuses it:
    its checks are the caller's on the context, the same for every id. The
    per-memory checks still run per id. A gate that raises fails every id
    with that error, none of them tried — what each would have answered. A
    gate that outlasts the budget leaves every id ``not_attempted``: nothing
    was tried, so nothing can have been deleted.
    """
    from types import SimpleNamespace

    from db.base import get_db
    from mcp_server.tools._errors import CAUSE_TIMEOUT, describe_tool_exception
    from models.schemas import ForgetRequest
    from services.memory_service import MemoryService

    memory_ids, error = _parse_forget_ids(args)
    if error:
        return error

    start_time = time.time()
    async for db in get_db():
        try:
            current_context_id = _resolve_context_id(args["context_id"])

            # write_role: the member role on the context's own workspace, not
            # the session's.
            current_context = await _resolve_context(
                db, user_id, current_context_id, operation="forget", write_role="delete memories"
            )
            # A rollback below expires the ORM row; keep what the reply and
            # the touch read from it.
            current_id, current_name = current_context.id, current_context.name
            # The context each deleted id was in; None when it is unknown (#3224).
            deleted_contexts: dict[str, UUID | None] = {}
            touch_target = SimpleNamespace(id=current_id, last_used_at=current_context.last_used_at)

            service = MemoryService(db)
            results: list[dict[str, Any]] = []
            forgotten_points: list[tuple[UUID, UUID, str]] = []
            prepared: dict[UUID, tuple[UUID, datetime]] = {}
            session_ok = True
            budget_left = True
            budget = get_tool_timeout("forget")
            min_slice = min(_FORGET_MIN_SLICE_MAX, budget * _FORGET_MIN_SLICE_FRACTION)
            deadline = _monotonic() + budget
            key_scope = get_mcp_key_workspace_scope()
            gate = None
            try:
                gate = await execute_with_timeout(
                    service.forget_context_gate(
                        user_id, current_context_id, key_workspace_id=key_scope
                    ),
                    timeout=budget,
                    operation_name="forget",
                )
            except Exception as exc:
                failure = describe_tool_exception("forget", exc)
                if failure.error == CAUSE_TIMEOUT:
                    # The budget ran out before the first id: none was tried,
                    # so none can have been deleted — not_attempted, as when
                    # the budget is spent on earlier ids (#2191), not a timeout
                    # whose delete may have landed.
                    results = [
                        _forget_not_attempted(memory_uuid, _FORGET_NOT_ATTEMPTED_GATE)
                        for memory_uuid in memory_ids
                    ]
                else:
                    results = [
                        _forget_error_row(memory_uuid, failure) for memory_uuid in memory_ids
                    ]
                try:
                    await db.rollback()
                except Exception:
                    logger.warning("forget_batch_session_failed", exc_info=True)
                    session_ok = False
            # A refused gate refused every id alike: none is tried.
            to_try = memory_ids if gate is not None else []
            for memory_uuid in to_try:
                if not session_ok:
                    results.append(
                        _forget_not_attempted(memory_uuid, _FORGET_NOT_ATTEMPTED_SESSION)
                    )
                    continue
                remaining = deadline - _monotonic() if budget_left else 0.0
                if remaining < min_slice:
                    budget_left = False
                    results.append(_forget_not_attempted(memory_uuid, _FORGET_NOT_ATTEMPTED_BUDGET))
                    continue
                try:
                    result = await execute_with_timeout(
                        service.forget(
                            ForgetRequest(memory_id=memory_uuid),
                            user_id=user_id,
                            current_context_id=current_context_id,
                            key_workspace_id=key_scope,
                            current_workspace_id=workspace_id,
                            point_queue=forgotten_points,
                            context_gate=gate,
                            prepared_deletions=prepared,
                        ),
                        timeout=remaining,
                        operation_name="forget",
                    )
                except Exception as exc:
                    failure = describe_tool_exception("forget", exc)
                    try:
                        await db.rollback()
                        # The service commits before its audit write, so a
                        # failure after that commit left the memory deleted.
                        committed = await _forgotten_by(
                            db, memory_uuid, user_id, prepared.get(memory_uuid)
                        )
                    except Exception:
                        logger.warning("forget_batch_session_failed", exc_info=True)
                        session_ok = False
                        committed = None
                    if committed is not None:
                        deleted_contexts[str(memory_uuid)] = committed
                        results.append({"memory_id": str(memory_uuid), "status": "deleted"})
                    else:
                        results.append(_forget_error_row(memory_uuid, failure))
                    continue
                if result.deleted_count:
                    deleted_contexts[str(memory_uuid)] = _deleted_context(prepared, memory_uuid)
                results.append(
                    {
                        "memory_id": str(memory_uuid),
                        "status": "deleted" if result.deleted_count else "skipped",
                    }
                )

            if forgotten_points:
                await service.delete_forgotten_points(forgotten_points)

            deleted = [r["memory_id"] for r in results if r["status"] == "deleted"]
            skipped = sum(1 for r in results if r["status"] == "skipped")
            failed = len(results) - len(deleted) - skipped

            if session_ok:
                await _log_tool_usage(
                    db,
                    user_id,
                    "forget",
                    start_time,
                    _forget_usage_status(results),
                    current_context_id,
                    workspace_id,
                )
                await _touch_context_last_used(db, touch_target)
                await db.commit()

            context_ids = set(deleted_contexts.values())
            names = await _forget_context_names(
                db if session_ok else None,
                current_id,
                current_name,
                {cid for cid in context_ids if cid is not None},
            )
            for row in results:
                if row["status"] == "deleted":
                    cid = deleted_contexts[row["memory_id"]]
                    row.update(
                        context_id=str(cid) if cid else None,
                        context_name=names.get(cid) if cid else None,
                        **_context_mismatch_field(cid, current_id, current_name),  # #3235
                    )
            # Keep the call context for no deletions. A mixed batch, or one with
            # an unknown context, has no single context.
            shared = next(iter(context_ids), current_id) if len(context_ids) <= 1 else None
            body = {
                "deleted_count": len(deleted),
                "memory_ids": deleted,
                "results": results,
                "count": len(results),
                "succeeded": len(deleted),
                "skipped": skipped,
                "failed": failed,
                **_restore_help_field(len(deleted)),  # #3216
                **_session_response_field(),  # #2044
                "context_id": str(shared) if shared else None,
                "context_name": names.get(shared) if shared else None,
            }
            if failed == len(results):
                # As remember_batch: nothing done and every id failed is an
                # error envelope (isError), still with the rows.
                return _error_response("batch_failed", "No id was deleted; see results.", **body)
            return [
                TextContent(
                    type="text",
                    text=_dumps({"status": "partial" if failed else "success", **body}),
                )
            ]
        except _ContextNotFoundError as e:
            await db.rollback()
            return e.to_response()
        except Exception:
            await db.rollback()
            await _log_tool_usage(
                db, user_id, "forget", start_time, 500, args.get("context_id"), workspace_id
            )
            raise

    # Safety: should never reach here (get_db always yields)
    return _error_response("internal_error", "Database session unavailable")


# #3216: how a client that just deleted a memory gets it back.
FORGET_RESTORE_HELP = (
    "restore_memory(memory_id) brings a deleted memory back until the purge (default 30 days), "
    "without its graph edges."
)
# A restore's next step where a supersedes link should hold again.
RESTORE_RELINK_HELP = (
    "Relink with create_edge(edge_type='supersedes', source_id=<the newer memory>, "
    "target_id=<the older one>) where one memory should shadow the other again."
)
RESTORE_NOT_FOUND_HELP = (
    "changes_since lists the ids of the memories forget deleted (kind forgotten)."
)
# A named context is a filter: forget deletes by id in any context.
RESTORE_NOT_FOUND_IN_CONTEXT_HELP = (
    "Call restore_memory without context_id to look in every context you can write. "
    + RESTORE_NOT_FOUND_HELP
)
# Per refusal reason, the tool that can still bring the memory back.
_NOT_RESTORABLE_HELP = {
    "merged_by_sleep": (
        "rollback_sleep_run(report_id) undoes the Sleep run that merged it; "
        "get_sleep_history lists the runs."
    ),
}


def _restore_help_field(deleted_count: int) -> dict[str, str]:
    """forget's ``help`` when it deleted something: ``restore_memory``, and how
    to enable it on a connection that does not list it (#3216)."""
    if not deleted_count:
        return {}
    return {"help": _with_listing(FORGET_RESTORE_HELP, "restore_memory")}


def _with_listing(text: str, tool: str) -> str:
    """``text``, plus how to enable ``tool`` where this connection does not list it."""
    reason = not_listed_reason(tool, get_mcp_tool_view_query())
    return f"{text} {reason}" if reason else text


async def handle_restore_memory(
    args: dict[str, Any], user_id: str, workspace_id: UUID | None
) -> list[TextContent]:
    """Bring back one memory ``forget`` deleted (#3216).

    ``MemoryService.restore_forgotten`` decides; this maps its refusals:
    ``memory_not_found`` (also for a memory the caller may not see, or one
    outside a named context), ``not_restorable`` with ``reason``,
    ``quota_exceeded`` and ``permission_denied`` (a viewer, or a guardrail
    below context editor). A memory that is not deleted answers
    ``restored: false``.

    ``context_id`` is optional and never filled from the connection default:
    ``forget`` deletes by id in whichever context the memory is, so without
    one the memory is restored where it lives and the reply names that context.
    """
    from db.base import get_db
    from models.auth import Context
    from services.memory_restore import RESTORE_REFUSAL_REASONS
    from services.memory_service import MemoryService

    memory_uuid, error = _validate_memory_id(args, "restore_memory")
    if error:
        return error
    assert memory_uuid is not None
    named_context_id: UUID | None = None
    if args.get("context_id") is not None:
        try:
            named_context_id = _resolve_context_id(args["context_id"])
        except ValueError as e:
            return _error_response("invalid_context_id_format", str(e))

    start_time = time.time()
    async for db in get_db():
        current_context_id = named_context_id
        try:
            current_context = None
            if named_context_id is not None:
                current_context = await _resolve_context(
                    db,
                    user_id,
                    named_context_id,
                    operation="update",
                    write_role="restore memories",
                )
            result = await execute_with_timeout(
                MemoryService(db).restore_forgotten(
                    memory_uuid,
                    user_id,
                    context_id=named_context_id,
                    key_workspace_id=get_mcp_key_workspace_scope(),
                ),
                operation_name="restore_memory",
            )
            if current_context is None:
                # The service has checked write access to the memory's context.
                current_context_id = result.context_id
                current_context = await db.get(Context, result.context_id)
            await _log_tool_usage(
                db, user_id, "restore_memory", start_time, 200, current_context_id, workspace_id
            )
            await _touch_context_last_used(db, current_context)
            await db.commit()
            body: dict[str, Any] = {
                "status": "success",
                "restored": result.restored,
                "memory_id": str(result.memory_id),
                "version": result.version,
                "embedding_status": result.embedding_status,
                "edges_restored": result.edges_restored,
                "note": result.note,
            }
            if result.restored:
                body["help"] = RESTORE_RELINK_HELP
            body.update(_session_response_field())  # #2044
            body["context_id"] = str(current_context.id) if current_context else None
            body["context_name"] = current_context.name if current_context else None
            return [TextContent(type="text", text=_dumps(body))]
        except _ContextNotFoundError as e:
            await db.rollback()
            return e.to_response()
        except NotFoundException:
            await db.rollback()
            await _log_tool_usage(
                db, user_id, "restore_memory", start_time, 404, current_context_id, workspace_id
            )
            return _error_response(
                "memory_not_found",
                f"Memory not found or you don't have access: {memory_uuid}",
                help=(
                    RESTORE_NOT_FOUND_IN_CONTEXT_HELP
                    if named_context_id is not None
                    else RESTORE_NOT_FOUND_HELP
                ),
            )
        except ConflictError as e:
            reason = e.details.get("reason")
            await db.rollback()
            await _log_tool_usage(
                db, user_id, "restore_memory", start_time, 409, current_context_id, workspace_id
            )
            if reason not in RESTORE_REFUSAL_REASONS:
                raise
            extra = (
                {"help": _with_listing(_NOT_RESTORABLE_HELP[reason], "rollback_sleep_run")}
                if reason in _NOT_RESTORABLE_HELP
                else {}
            )
            return _error_response("not_restorable", e.message, reason=reason, **extra)
        except AuthorizationError as e:
            await db.rollback()
            await _log_tool_usage(
                db, user_id, "restore_memory", start_time, 403, current_context_id, workspace_id
            )
            if e.reason == VIEWER_READ_ONLY_REASON:
                return _viewer_read_only_response("restore memories")
            return _guardrail_author_denied("restore a tool guardrail")
        except ValueError as e:
            # An agent credential restoring a guardrail.
            await db.rollback()
            caller = is_caller_value_error(e)
            await _log_tool_usage(
                db,
                user_id,
                "restore_memory",
                start_time,
                422 if caller else 500,
                current_context_id,
                workspace_id,
            )
            if not caller:
                return _tool_exception_response("restore_memory", e)
            return _error_response("validation_error", str(e))
        except QuotaExceededError as e:
            await db.rollback()
            await _log_tool_usage(
                db, user_id, "restore_memory", start_time, 429, current_context_id, workspace_id
            )
            if is_memory_cap(e):
                return await memory_cap_response(db, e, user_id=user_id)
            return _tool_exception_response("restore_memory", e)
        except Exception:
            await db.rollback()
            await _log_tool_usage(
                db, user_id, "restore_memory", start_time, 500, current_context_id, workspace_id
            )
            raise

    # Safety: should never reach here (get_db always yields)
    return _error_response("internal_error", "Database session unavailable")


# ============================================================================
# #1685: bounded reference() responses
# ============================================================================
#
# reference() returns one memory. Its "light" fields (ids, summary,
# context_summary, tags, timestamps, provenance, supersede_candidate) always
# come back whole. The heavy fields — content, details, context and the
# declared links — are selectable (`fields`) and share what is left of a
# per-call budget (`max_chars`, in characters of the serialized tool result).
# A field that does not fit is never cut silently:
#
# * content (plain text) comes back as a slice with content_offset /
#   content_total_chars / content_truncated / content_next_offset, or, when
#   no slice fits, as content_omitted + content_total_chars +
#   content_next_offset;
# * details, context and links (JSON) come back whole or are left out with
#   <field>_omitted + <field>_total_chars — never sliced mid-structure.
#   details and context can be paged as their compact JSON text
#   (<field>_offset -> <field>_json), so a caller can always rebuild 100% of
#   either; links are capped by the service (50 per direction), which in
#   practice fits a raised max_chars (list_edges pages them otherwise).
#
# The whole-or-omitted fields are placed first, because they cannot be
# sliced; the page the caller asked for, then content from the start, fill
# what is left. Room for every marker and for a minimum page is held back
# before a whole field is placed, so the response stays within max_chars
# unless the light fields alone leave less than that minimum. Offsets count
# Python str characters (code points). Every page goes through this same
# handler, so context resolution and the memory-level access check run again
# on each continuation — but only a call without an offset that selects
# content, details or context records the read in the memory's access stats,
# plus a continuation that is the session's first read of the memory (#2139:
# reading on from a recall result's cut content; see handle_reference).

_REFERENCE_FIELD_KEYS: dict[str, tuple[str, ...]] = {
    "content": ("content",),
    "details": ("details",),
    "context": ("context",),
    "links": ("outgoing_links", "outgoing_has_more", "incoming_links", "incoming_has_more"),
}
_REFERENCE_FIELDS = tuple(_REFERENCE_FIELD_KEYS)
_REFERENCE_KEY_FIELD = {key: field for field, keys in _REFERENCE_FIELD_KEYS.items() for key in keys}
# Fields a caller can page with ``<field>_offset``.
_REFERENCE_PAGEABLE = ("content", "details", "context")
# Budget order of the whole-or-omitted fields: smallest-in-practice first, so
# one oversized field does not push out the smaller ones. They all go before
# content, so a large details that fits comes back whole while content, which
# can be sliced, continues via content_next_offset.
_REFERENCE_WHOLE_ORDER = ("links", "context", "details")
# The fields whose read counts as fetching Layer-3 detail (#1046 adoption).
_REFERENCE_LAYER3 = frozenset(_REFERENCE_PAGEABLE)


class _ReferenceView:
    """The validated selection / paging / budget arguments of one reference() call."""

    __slots__ = ("fields", "page_field", "offset", "max_chars")

    def __init__(
        self, fields: frozenset[str], page_field: str | None, offset: int, max_chars: int
    ) -> None:
        self.fields = fields
        self.page_field = page_field
        self.offset = offset
        self.max_chars = max_chars


class _ReferenceOffsetError(Exception):
    """An offset past the end of the field it pages (known only after the read)."""

    def __init__(self, field: str, offset: int, total: int) -> None:
        self.field = field
        self.offset = offset
        self.total = total
        super().__init__(field)

    def to_response(self) -> list[TextContent]:
        return _error_response(
            "invalid_argument",
            f"{self.field}_offset {self.offset} is beyond the end of {self.field} "
            f"({self.total} characters).",
            received=self.offset,
            help=f"Use {self.field}_next_offset from the previous response, or 0 to start over.",
            **{f"{self.field}_total_chars": self.total},
        )


def _parse_reference_view(
    args: dict[str, Any],
) -> tuple[_ReferenceView | None, list[TextContent] | None]:
    """Validate ``fields`` / ``*_offset`` / ``max_chars`` before any read."""
    # ``type(x) is int`` (not isinstance) so bool, which subclasses int, is refused.
    offsets: dict[str, int] = {}
    for field in _REFERENCE_PAGEABLE:
        name = f"{field}_offset"
        value = args.get(name)
        if value is None:
            continue
        if type(value) is not int or value < 0:
            return None, _error_response(
                "invalid_argument",
                f"{name} must be a non-negative integer (a character offset).",
                received=value,
                help=f"Pass the {name.replace('_offset', '_next_offset')} of the previous response.",
            )
        offsets[field] = value
    if len(offsets) > 1:
        return None, _error_response(
            "invalid_argument",
            "Pass only one of content_offset, details_offset, context_offset per call.",
            received=sorted(f"{field}_offset" for field in offsets),
        )
    page_field, offset = next(iter(offsets.items()), (None, 0))

    raw_fields = args.get("fields")
    if raw_fields is None:
        # An offset alone asks for the next page of that one field.
        fields = frozenset([page_field] if page_field else _REFERENCE_FIELDS)
    elif type(raw_fields) is not list or any(f not in _REFERENCE_FIELDS for f in raw_fields):
        return None, _error_response(
            "invalid_argument",
            f"fields must be an array of: {', '.join(_REFERENCE_FIELDS)}.",
            received=raw_fields,
        )
    else:
        fields = frozenset(raw_fields)
        if page_field and page_field not in fields:
            return None, _error_response(
                "invalid_argument",
                f"{page_field}_offset needs '{page_field}' in fields.",
                received=raw_fields,
            )

    max_chars = args.get("max_chars")
    if max_chars is None:
        max_chars = REFERENCE_DEFAULT_MAX_CHARS
    elif type(max_chars) is not int or not (
        REFERENCE_MIN_MAX_CHARS <= max_chars <= REFERENCE_MAX_CHARS_LIMIT
    ):
        return None, _error_response(
            "invalid_argument",
            f"max_chars must be an integer between {REFERENCE_MIN_MAX_CHARS} and "
            f"{REFERENCE_MAX_CHARS_LIMIT} (characters, not tokens).",
            received=max_chars,
        )
    return _ReferenceView(fields, page_field, offset, max_chars), None


def _member_chars(key: str, value: Any) -> int:
    """Characters that ``,"key":value`` adds to a compact JSON object."""
    return len(_dumps(key)) + len(_dumps(value)) + 2


def _fit_slice(text: str, start: int, budget: int) -> int:
    """Longest ``n`` whose ``text[start:start + n]`` serializes within ``budget``.

    Measured on the escaped JSON string (quotes excluded): a quote, backslash or
    newline costs two characters and a control character six, so the slice
    length cannot be read off the budget. Escaped length only grows with ``n``,
    which makes a binary search exact; every probe is at most ``budget`` long.
    """
    lo, hi = 0, min(len(text) - start, max(budget, 0))
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if len(_dumps(text[start : start + mid])) - 2 <= budget:
            lo = mid
        else:
            hi = mid - 1
    return lo


def _omitted_marker(field: str, total: int, next_offset: int | None) -> dict[str, Any]:
    """The markers that stand in for a field left out of the response."""
    marker: dict[str, Any] = {f"{field}_omitted": True, f"{field}_total_chars": total}
    if next_offset is not None:
        marker[f"{field}_next_offset"] = next_offset
    return marker


def _reference_page(
    field: str, text: str, offset: int, remaining: int, *, progress: bool
) -> dict[str, Any]:
    """One page of ``text`` from ``offset`` that fits ``remaining`` characters.

    ``text`` is the content itself, or the compact JSON of details / context
    (returned under ``<field>_json``). With ``progress`` (the caller is paging
    this field) a page carries at least ``REFERENCE_MIN_PAGE_CHARS`` serialized
    characters of the field, or the rest of it, so a continuation loop makes
    real progress even when the light fields crowd the budget. Without it
    (content read from the start), a page that fits nothing is reported as
    omitted instead of as an empty slice.
    """
    total = len(text)
    if offset > total:
        raise _ReferenceOffsetError(field, offset, total)
    value_key = field if field == "content" else f"{field}_json"

    def meta(next_offset: int | None, truncated: bool) -> dict[str, Any]:
        return {
            f"{field}_offset": offset,
            f"{field}_total_chars": total,
            f"{field}_truncated": truncated,
            f"{field}_next_offset": next_offset,
        }

    # Reserve room for the metadata at its widest (``false`` > ``true``; the
    # next offset is either ``null`` or at most ``total``).
    reserve = max(
        sum(_member_chars(k, v) for k, v in meta(nxt, False).items()) for nxt in (None, total)
    )
    budget = remaining - reserve - _member_chars(value_key, "")
    if progress:
        # One character escapes to at most six, so this always advances.
        budget = max(budget, REFERENCE_MIN_PAGE_CHARS)
    size = _fit_slice(text, offset, budget)
    if size == 0 and offset < total:
        return _omitted_marker(field, total, offset)
    end = offset + size
    return {
        value_key: text[offset:end],
        **meta(end if end < total else None, end < total),
    }


def _part_chars(part: dict[str, Any]) -> int:
    """Characters that the members of ``part`` add to the memory object."""
    return sum(_member_chars(k, v) for k, v in part.items())


def _bound_reference_memory(memory: dict[str, Any], view: _ReferenceView) -> dict[str, Any]:
    """Apply field selection, paging and the character budget to ``memory``.

    ``memory`` is the full projection in the historical key order. The result
    keeps that order, with each field's markers next to it. Before a whole
    field is placed, room is held back for what every later field needs at
    least — its omitted marker (or itself, when smaller) and, for a requested
    page, a ``REFERENCE_MIN_PAGE_CHARS`` page with its metadata — so the
    serialized ``{"status": "success", "memory": ...}`` stays within
    ``view.max_chars`` unless the always-returned light fields alone leave less
    than those minimums.
    """
    head = {k: v for k, v in memory.items() if k not in _REFERENCE_KEY_FIELD}
    # ``head`` always holds memory_id, so every added member costs its comma.
    remaining = view.max_chars - len(_dumps({"status": "success", "memory": head}))
    parts: dict[str, dict[str, Any]] = {}

    def take(field: str, part: dict[str, Any]) -> None:
        nonlocal remaining
        parts[field] = part
        remaining -= _part_chars(part)

    # What each field needs at least: a whole field its omitted marker (or
    # itself, when smaller), content likewise, a requested page its minimum.
    wholes = [f for f in _REFERENCE_WHOLE_ORDER if f in view.fields and f != view.page_field]
    whole = {f: {key: memory[key] for key in _REFERENCE_FIELD_KEYS[f]} for f in wholes}
    # Each whole field is serialized once: its compact JSON length is the
    # <field>_total_chars of its marker and, with its key(s), its size in place
    # (the four link keys in place are their JSON object less the braces, plus
    # a leading comma).
    total = {f: len(_dumps(part if f == "links" else memory[f])) for f, part in whole.items()}
    whole_chars = {
        f: total[f] - 1 if f == "links" else len(_dumps(f)) + total[f] + 2 for f in wholes
    }
    omitted = {f: _omitted_marker(f, total[f], None if f == "links" else 0) for f in wholes}
    need = {f: min(whole_chars[f], _part_chars(omitted[f])) for f in wholes}

    content = memory["content"]
    content_after_page = "content" in view.fields and view.page_field != "content"
    content_chars = 0
    if content_after_page:
        # Escaping only lengthens text, so content at least as long as the
        # budget cannot fit whole; it is not serialized just to be measured.
        content_chars = (
            view.max_chars + 1
            if len(content) >= view.max_chars
            else _member_chars("content", content)
        )
    content_need = (
        min(content_chars, _part_chars(_omitted_marker("content", len(content), 0)))
        if content_after_page
        else 0
    )
    page_text, page_need = "", 0
    if view.page_field:
        field = view.page_field
        page_text = memory[field] if field == "content" else _dumps(memory[field])
        # The smallest page this call returns (raises on a past-the-end offset).
        page_need = _part_chars(_reference_page(field, page_text, view.offset, 0, progress=True))

    # 1. JSON fields: whole, or left out with their size and where paging
    #    starts, keeping back what the fields after them need.
    tail = page_need + content_need + sum(need.values())
    for field in wholes:
        tail -= need[field]
        take(field, whole[field] if whole_chars[field] <= remaining - tail else omitted[field])

    # 2. The requested page, then content from the start, fill what is left.
    if view.page_field:
        take(
            view.page_field,
            _reference_page(
                view.page_field, page_text, view.offset, remaining - content_need, progress=True
            ),
        )
    if content_after_page:
        if content_chars <= remaining:
            take("content", {"content": content})
        else:
            take("content", _reference_page("content", content, 0, remaining, progress=False))

    bounded: dict[str, Any] = {}
    for key, value in memory.items():
        field = _REFERENCE_KEY_FIELD.get(key)
        if field is None:
            bounded[key] = value
        elif key == _REFERENCE_FIELD_KEYS[field][0]:
            bounded.update(parts.get(field, {}))
    return bounded


async def _record_session_read(
    service: Any, user_id: str, memory_id: UUID, *, continuation: bool
) -> None:
    """Mark a delivered Layer-3 read in the session; count a first continuation (#2139).

    A ``*_offset`` continuation counts as an adoption only when it is the
    session's first read of the memory (an agent reading on from a recall
    result's cut content). An offset-less read was already counted by
    ``service.reference``; marking it keeps a later continuation in the same
    session from counting again. Without a session id nothing is marked and a
    continuation is not counted. Runs only after the page was built and the
    request committed, so a refused or past-the-end page leaves no mark. When
    a first continuation's bump does not land (row locked, database error),
    the mark is removed so a later page of the session can count instead.

    Args:
        service: The request's MemoryService.
        user_id: The caller's sub.
        memory_id: The memory read.
        continuation: True for a call with an offset.
    """
    from services.write_provenance import current_provenance

    provenance = current_provenance()
    if provenance.session_id is None:
        return
    first = await mark_first_read(
        user_id=user_id,
        agent_id=provenance.agent_id,
        session_id=provenance.session_id,
        memory_id=memory_id,
    )
    if continuation and first and not await service.record_adoption(memory_id):
        await unmark_read(
            user_id=user_id,
            agent_id=provenance.agent_id,
            session_id=provenance.session_id,
            memory_id=memory_id,
        )


_REFERENCE_NOT_FOUND_HELP = "Use recall() to find memories you have access to."
# #2959: the help of a reference miss that names memories with a similar id.
# The retry sentence names no other tool, so the google view keeps it; the
# second keeps the pointer for an agent that finds none of them is the memory
# it meant (the google view drops it, as it drops every pointer to another tool).
_REFERENCE_SIMILAR_IDS_HELP = (
    "The memories in similar_ids are in this context and their ids start like the one "
    "you sent; if one of them is the memory you meant, call reference again with its "
    "memory_id exactly as listed. Otherwise use recall() to find memories you have "
    "access to."
)


def _reference_not_found(
    memory_id: UUID, similar: list[tuple[UUID, str]] | None = None
) -> list[TextContent]:
    """The ``memory_not_found`` answer of ``reference``.

    ``similar`` (#2959) are memories of the named context whose ids start like
    ``memory_id``, as ``MemoryService.similar_id_candidates`` found them. With
    any, they follow as ``similar_ids`` (summaries cut as compact recall rows
    are) and ``help`` says to retry with one exactly as listed, and otherwise
    to use recall; ``error`` and ``message`` stay the same. Without any, the
    answer is the one ``reference`` always gave.
    """
    message = f"Memory not found or you don't have access: {memory_id}"
    if not similar:
        return _error_response("memory_not_found", message, help=_REFERENCE_NOT_FOUND_HELP)
    listed = []
    for similar_id, summary in similar:
        head, cut = compact_summary(summary, COMPACT_SUMMARY_CHARS)
        listed.append(
            {
                "memory_id": str(similar_id),
                "summary": head,
                **({"summary_cut": True} if cut else {}),
            }
        )
    return _error_response(
        "memory_not_found", message, help=_REFERENCE_SIMILAR_IDS_HELP, similar_ids=listed
    )


async def _similar_ids_for_miss(
    db: Any,
    service: Any,
    memory_id: UUID,
    user_id: str,
    *,
    context_id: UUID,
    workspace_id: UUID,
) -> list[tuple[UUID, str]]:
    """The #2959 lookup for a ``reference`` miss, bounded and fail-soft.

    Advisory only: it has a short budget of its own
    (``SIMILAR_ID_TIMEOUT_SECONDS``, under the name ``reference_id_hint``), and
    a failure or a timeout logs one warning (the error class, never its text)
    while the miss answers as it always did. The lookup is read-only: its
    transaction is rolled back whatever happened, and that rollback cannot
    raise.
    """
    try:
        return await execute_with_timeout(
            service.similar_id_candidates(
                memory_id,
                user_id,
                context_id=context_id,
                workspace_id=workspace_id,
                key_workspace_id=get_mcp_key_workspace_scope(),
            ),
            timeout=SIMILAR_ID_TIMEOUT_SECONDS,
            operation_name="reference_id_hint",
        )
    except Exception as exc:
        _struct_logger.warning("reference_id_hint_failed", error_class=type(exc).__name__)
        return []
    finally:
        # The session is closed right after the answer; a failed rollback
        # here must not turn the miss into an error.
        with contextlib.suppress(Exception):
            await db.rollback()


async def handle_reference(
    args: dict[str, Any], user_id: str, workspace_id: UUID | None
) -> list[TextContent]:
    """Get complete memory details (Layer 3), within a character budget (#1685)."""
    memory_uuid, error = _validate_memory_id(args, "reference")
    if error or memory_uuid is None:
        return error or _error_response("invalid_memory_id_format", "Invalid memory_id")

    view, error = _parse_reference_view(args)
    if error or view is None:
        return error or _error_response("invalid_argument", "Invalid reference arguments")
    # #2043: an earlier version. ``type(x) is int`` so bool is refused.
    version = args.get("version")
    if version is not None and (type(version) is not int or version < 1):
        return _error_response(
            "invalid_argument",
            "version must be a positive integer (a version list_revisions returned).",
            received=version,
        )

    from db.base import get_db
    from models.schemas import ReferenceRequest
    from services.memory_service import MemoryService
    from services.memory_versions import UnknownVersionError

    request = ReferenceRequest(memory_id=memory_uuid, version=version)

    start_time = time.time()
    async for db in get_db():
        try:
            current_context_id = _resolve_context_id(args["context_id"])
            # Issue #708 bundle: migrate read paths to the CWE-639-uniform
            # resolver so deny reasons (private non-creator, not a workspace
            # member, etc.) cannot be distinguished by callers.
            current_context = await _resolve_context_for_read(
                db, user_id, current_context_id, operation="reference"
            )

            service = MemoryService(db)
            # #1685: one logical read is one adoption (#1046). A call with an
            # offset does not record the read here, and a call that selects no
            # Layer-3 field (fields=[] / ["links"]) fetched no Layer-3 detail
            # and never counts. A continuation that is the session's first read
            # of the memory counts once after its page is built (#2139, below).
            # The access check and the access audit event run on every call.
            record_access = view.page_field is None and not view.fields.isdisjoint(
                _REFERENCE_LAYER3
            )
            try:
                result = await execute_with_timeout(
                    service.reference(
                        request.memory_id,
                        user_id=user_id,
                        record_access=record_access,
                        version=request.version,
                        key_workspace_id=get_mcp_key_workspace_scope(),
                    ),
                    operation_name="reference",
                )
            except UnknownVersionError as e:
                # #2043: ``version`` names no version of this memory (the
                # memory itself was found and readable).
                await db.rollback()
                await _log_tool_usage(
                    db, user_id, "reference", start_time, 422, current_context_id, workspace_id
                )
                return _error_response(
                    "validation_error",
                    e.message,
                    received=request.version,
                    current_version=e.current_version,
                    help="list_revisions(memory_id) lists the versions.",
                )
            except NotFoundException:
                # #2959: plain values for the id hint, read before the
                # rollback: it expires the context row, and an attribute read
                # after it would load under the async session and fail.
                hint_context_id = current_context.id
                hint_workspace_id = current_context.workspace_id
                # #1316 review: record the 404 in usage telemetry, keeping
                # reference and explore symmetric for the identical outcome.
                await db.rollback()
                similar = await _similar_ids_for_miss(
                    db,
                    service,
                    request.memory_id,
                    user_id,
                    context_id=hint_context_id,
                    workspace_id=hint_workspace_id,
                )
                await _log_tool_usage(
                    db, user_id, "reference", start_time, 404, current_context_id, workspace_id
                )
                return _reference_not_found(request.memory_id, similar)

            origins = await load_origins(
                db,
                [result.memory_id],
                user_id=user_id,
                version=result.version if result.historical else None,
                written=(
                    [f for f in ORIGIN_TEXT_FIELDS if getattr(result, f, None)]
                    if result.historical
                    else None
                ),
            )
            origin = origins.get(result.memory_id)
            measurement_counts = await count_measurements_by_memory(db, [result.memory_id])
            measurement_count = measurement_counts.get(result.memory_id, 0)

            # Surface the FULL ReferenceResponse the service already builds: the
            # handler previously dropped scope/updated_at (#434), source provenance
            # (#215), and the declared-link references (#440), so an agent could not
            # see a memory's links or staleness via reference() (#1054).
            reference_data = {
                "memory_id": str(result.memory_id),
                "summary": result.summary,
                "context_summary": result.context_summary,
                "content": result.content,
                "details": result.details,
                "type": result.type,
                "scope": result.scope,
                "importance": result.importance,
                "tags": result.tags,
                "context": result.context,
                "created_at": to_utc_iso(result.created_at),
                "updated_at": to_utc_iso(result.updated_at),
                # #2330: when the fact held; absent when the memory has none.
                # #2689: observed_weekday right after it. Then the event's own
                # days with the weekday of event_start, when present.
                **observed_fields(result.observed_at),
                **event_fields(
                    getattr(result, "event_start", None), getattr(result, "event_end", None)
                ),
                "version": result.version,  # #2043: update_memory's expected_version
                "client": result.client,
                "source_uri": result.source_uri,
                "source_type": result.source_type,
                "source_ref": result.source_ref,  # #3346
                # #3288: absent on the caller's own manual write.
                **({"origin": origin} if origin else {}),
                # #3372: absent when it carries none. A light key, and on an
                # earlier version too: measurements belong to the memory.
                **({"measurement_count": measurement_count} if measurement_count else {}),
                "outgoing_links": [ref.model_dump(mode="json") for ref in result.outgoing_links],
                "outgoing_has_more": result.outgoing_has_more,
                "incoming_links": [ref.model_dump(mode="json") for ref in result.incoming_links],
                "incoming_has_more": result.incoming_has_more,
                # #1403: liveness-guarded supersede suggestion (from the
                # server-only supersede_candidate column, not the details blob).
                "supersede_candidate": (
                    result.supersede_candidate.model_dump(mode="json", exclude_none=True)
                    if result.supersede_candidate
                    else None
                ),
            }

            if result.historical:
                # #2043: an earlier version. The links and the supersede
                # suggestion describe the memory now, so they are left out
                # (not returned empty); the live version is named.
                for key in (*_REFERENCE_FIELD_KEYS["links"], "supersede_candidate"):
                    reference_data.pop(key)
                reference_data["historical"] = True
                reference_data["current_version"] = result.current_version
                if result.unavailable_fields:
                    reference_data["unavailable_fields"] = result.unavailable_fields
                # #2389: keys account erasure removed, counted per field
                if result.partially_unavailable_fields:
                    reference_data["partially_unavailable_fields"] = (
                        result.partially_unavailable_fields
                    )
                view = _ReferenceView(
                    view.fields - {"links"}, view.page_field, view.offset, view.max_chars
                )
            else:
                # #3033: present only while the current version is not
                # searchable yet (never on an earlier version's read). A light
                # key, so field selection and paging keep it.
                index_state = getattr(result, "index_state", None)
                if isinstance(index_state, str):
                    reference_data["search_index"] = {"searchable": False, "state": index_state}

            # #1685: only the selected / paged / bounded projection is
            # serialized, never the full one. A default call whose full
            # projection fits keeps every field whole, so its text is exactly
            # what reference() returned before.
            try:
                bounded = _bound_reference_memory(reference_data, view)
            except _ReferenceOffsetError as e:
                await db.rollback()
                await _log_tool_usage(
                    db, user_id, "reference", start_time, 400, current_context_id, workspace_id
                )
                return e.to_response()
            text = _dumps({"status": "success", "memory": bounded})

            await _log_tool_usage(
                db, user_id, "reference", start_time, 200, current_context_id, workspace_id
            )
            # #1257: reference marks the context as used (guarded UPDATE at
            # commit time; the memory_not_found return above never touches).
            await _touch_context_last_used(db, current_context)
            await db.commit()

            # #2139: after the request commit, so neither the Redis call nor
            # the isolated stats write runs while this transaction is open.
            if not result.historical and (record_access or view.page_field is not None):
                await _record_session_read(
                    service,
                    user_id,
                    request.memory_id,
                    continuation=view.page_field is not None,
                )

            return [TextContent(type="text", text=text)]
        except _ContextNotFoundError as e:
            await db.rollback()
            return e.to_response()
        except Exception:
            await db.rollback()
            await _log_tool_usage(
                db,
                user_id,
                "reference",
                start_time,
                500,
                args.get("context_id"),
                workspace_id,
            )
            raise

    # Safety: should never reach here (get_db always yields)
    return _error_response("internal_error", "Database session unavailable")
