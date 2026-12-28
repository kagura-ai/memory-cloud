"""``remember_batch`` — several memories in one call (#1853).

Each item carries ``remember``'s arguments (no ``context_id``: the batch's
applies; ``dedupe`` / ``tags_normalize`` / ``verbose`` are set on the batch,
and an item that repeats one with the batch's value is accepted, #2753)
and is validated and limited like a single ``remember`` — an undeclared key is
refused per item (#1873). Without ``atomic`` the items are written
independently and reported per item; with ``atomic=true`` the service writes
them in one transaction and a single failure — a ``dedupe="check"`` candidate
included — rolls everything back.
"""

from __future__ import annotations

import difflib
import time
from typing import Any, NamedTuple
from uuid import UUID

from mcp.types import TextContent
from pydantic import ValidationError

from mcp_server.tools._arg_coercion import (
    _MAX_UNKNOWN_SHOWN,
    _TOOL_SCHEMAS,
    _shown_name,
    coerce_mcp_arguments,
)
from mcp_server.tools._errors import describe_tool_exception, is_caller_value_error
from mcp_server.tools._helpers import (
    _context_response_fields,
    _ContextNotFoundError,
    _dumps,
    _error_response,
    _format_validation_error,
    _lint_response_field,
    _log_tool_usage,
    _persistence_response_field,
    _plan_headroom_field,
    _resolve_context,
    _resolve_context_id,
    _session_response_field,
    _touch_context_last_used,
    execute_with_timeout,
)
from mcp_server.tools.memory import (
    MISSING_FIELDS_HELP,
    PAYLOAD_HELP,
    fit_summary,
    lint_after_fit,
    parse_write_options,
    remember_request_from_args,
)
from services.memory_cap_refusal import is_memory_cap, memory_cap_fields
from services.memory_service import (
    DEDUPE_MODES,
    MAX_BATCH_ITEMS,
    BatchCommittedError,
    BatchItemError,
    DedupeUnavailableError,
    DuplicateCandidateError,
)
from services.permission_service import VIEWER_READ_ONLY_REASON
from services.plan_headroom import MEMORIES, drop_quota_reading, memory_cap_help
from utils.event_dates import event_write_fields
from utils.exceptions import (
    AuthorizationError,
    ConflictError,
    ContentSizeExceededError,
    FeatureNotAvailableError,
    NotFoundException,
    QuotaExceededError,
)
from utils.logger import get_logger
from utils.observed_at import observed_fields

logger = get_logger(__name__)

_REQUIRED = ("summary", "content", "type")
# remember arguments that are set once, on the batch, and not per item.
_BATCH_LEVEL = ("dedupe", "tags_normalize", "verbose")
# remember arguments a batch does not take (#3345): a memory with observations is
# one transaction and one idempotency key of its own.
_SINGLE_ONLY = ("idempotency_key", "observations")
# What an item may carry: remember's declared arguments minus the batch-level
# ones. context_id stays in (accepted when it repeats the batch's).
_ITEM_KEYS = frozenset(_TOOL_SCHEMAS["remember"]) - frozenset(_BATCH_LEVEL + _SINGLE_ONLY)


def _valid_batch_value(key: str, value: Any) -> bool:
    if key == "dedupe":
        return isinstance(value, str) and value in DEDUPE_MODES
    return isinstance(value, bool)


def _same_value(a: Any, b: Any) -> bool:
    """JSON equality: ``true`` is not ``1``."""
    return type(a) is type(b) and a == b


def _item_batch_value(item: dict[str, Any], key: str) -> Any:
    """An item's ``key`` with remember's JSON-string coercion (``"true"`` → true)."""
    return coerce_mcp_arguments("remember", {key: item[key]})[key]


def batch_level_values(
    args: dict[str, Any], items: list[Any]
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """The batch-level values an item may repeat, and the lint for adopted ones (#2753).

    A key passed on ``remember_batch`` is the batch's. A key the batch does not
    set, carried by otherwise accepted items that all agree on one valid value
    (a refused item counts for nothing), becomes the batch's,
    and one ``batch_level_argument`` lint entry says to set it once on the
    batch. Items that disagree with each other (or agree on an invalid value)
    leave the key out, so every item carrying it is refused, as before.

    Returns:
        ``(values, lint)``: ``values`` maps each key an item may carry to the
        value it must equal; ``lint`` holds the adopted keys' entries.
    """
    values: dict[str, Any] = {}
    lint: list[dict[str, Any]] = []
    # Only items that are otherwise accepted count: a refused item sets nothing.
    accepted = [
        item
        for item in items
        if isinstance(item, dict)
        and not isinstance(
            _request_from_item(
                {k: v for k, v in item.items() if k not in _BATCH_LEVEL}, str(args["context_id"])
            ),
            dict,
        )
    ]
    for key in _BATCH_LEVEL:
        if key in args:
            values[key] = args[key]
            continue
        carried = [_item_batch_value(i, key) for i in accepted if key in i]
        if not carried:
            continue
        first = carried[0]
        if not _valid_batch_value(key, first) or not all(_same_value(first, v) for v in carried):
            continue
        values[key] = first
        shown = _dumps(first)
        lint.append(
            {
                "code": "batch_level_argument",
                "hint": (
                    f"{key} is a batch-level argument: the items' {key}={shown} was applied "
                    f"to the whole batch. Set it once on remember_batch ({key}={shown}), "
                    "not on each item."
                ),
                "subject": key,
            }
        )
    return values, lint


def _undeclared_keys(
    item: dict[str, Any], batch_level: dict[str, Any] | None = None
) -> dict[str, Any] | None:
    """The per-item ``invalid_argument`` for keys an item may not carry (#1873).

    A single ``remember`` refuses unknown arguments (#1742); an item that
    dropped ``importnace`` silently and reported ``success`` did not. The
    echoed names are client-controlled, hence bounded as in
    ``find_unknown_arguments``. #2753: a batch-level key whose value equals
    ``batch_level[key]`` (see :func:`batch_level_values`) is accepted.
    """
    batch_level = batch_level or {}
    accepted = {
        key
        for key in _BATCH_LEVEL
        if key in item
        and key in batch_level
        and _same_value(_item_batch_value(item, key), batch_level[key])
    }
    unknown = sorted(str(key) for key in item if key not in _ITEM_KEYS and key not in accepted)
    if not unknown:
        return None
    allowed = sorted(_ITEM_KEYS - {"context_id"})
    parts: list[str] = []
    for name in unknown[:_MAX_UNKNOWN_SHOWN]:
        shown = _shown_name(name)
        if name in _BATCH_LEVEL:
            parts.append(f"{shown} (batch-level)")
            continue
        if name in _SINGLE_ONLY:
            parts.append(f"{shown} (single remember only)")
            continue
        close = difflib.get_close_matches(name, allowed, n=1, cutoff=0.6)
        parts.append(f"{shown} (did you mean '{close[0]}'?)" if close else shown)
    more = len(unknown) - _MAX_UNKNOWN_SHOWN
    listed = ", ".join(parts) + (f" and {more} more" if more > 0 else "")
    # The batch's own (validated) values, for an item that tried to change one.
    conflicts = "".join(
        f"The batch's {key} is {_dumps(batch_level[key])}; an item may repeat it, not change it. "
        for key in _BATCH_LEVEL
        if key in unknown and key in batch_level
    )
    return {
        "error": "invalid_argument",
        "message": (
            f"item does not accept {listed}. {conflicts}{', '.join(_BATCH_LEVEL)} are "
            "batch-level arguments: set them on remember_batch itself, not on an item. "
            f"An item accepts: {', '.join(allowed)}."
        ),
    }


class ParsedItem(NamedTuple):
    """One valid item: the request to write, and the response fields that
    report a summary cut (``summary_truncated``, ``summary_original_length``)."""

    request: Any
    fitted: dict[str, Any]


def _request_from_item(
    item: Any, batch_context_id: str, batch_level: dict[str, Any] | None = None
) -> ParsedItem | dict[str, Any]:
    """A ``ParsedItem`` for one item, or a per-item error dict.

    ``batch_level``: the values an item's batch-level keys must repeat
    (:func:`batch_level_values`); without it every batch-level key is refused.
    """
    if not isinstance(item, dict):
        return {"error": "validation_error", "message": "item must be an object"}
    undeclared = _undeclared_keys(item, batch_level)
    if undeclared:
        return undeclared
    # Accepted repeats of the batch's values: the batch's apply.
    item = {key: value for key, value in item.items() if key not in _BATCH_LEVEL}
    # #1873: the JSON-string coercion a single remember gets at dispatch
    # (tags sent as '["a"]', details as '{"k": 1}').
    item = coerce_mcp_arguments("remember", item)
    if "context_id" in item and item["context_id"] != batch_context_id:
        return {
            "error": "validation_error",
            "message": "items carry no context_id of their own; the batch's applies",
        }
    missing = [f for f in _REQUIRED if f not in item]
    if missing:
        return {
            "error": "missing_fields",
            "message": f"Missing: {', '.join(missing)}",
            "help": MISSING_FIELDS_HELP,
        }
    item, fitted = fit_summary(item)
    try:
        return ParsedItem(remember_request_from_args(item), fitted)
    except ValidationError as e:
        return {"error": "validation_error", "message": _format_validation_error(e)}


#: The quota types of the stored-turn pool and day counter (#3091).
_TURN_QUOTA_TYPES = frozenset({"turn_memories", "turns_per_day"})


def item_error(exc: BaseException) -> dict[str, Any]:
    """Map a write failure onto the per-item ``{error, message}`` the batch reports."""
    if isinstance(exc, DuplicateCandidateError):
        return {"status": "duplicate_candidate", "candidate": exc.candidate}
    if isinstance(exc, DedupeUnavailableError):
        return {"error": "dedupe_unavailable", "message": "duplicate check unavailable"}
    if isinstance(exc, ContentSizeExceededError):
        return {
            "error": "payload_too_large",
            "message": exc.message,
            "limit": exc.limit,
            "actual": exc.actual,
            "help": PAYLOAD_HELP,
        }
    if isinstance(exc, QuotaExceededError):
        # #3091: a turn quota names itself (a client stops sending turns on
        # it); every other quota item keeps its {error, message} (#3022).
        quota_type = exc.details.get("quota_type")
        if quota_type in _TURN_QUOTA_TYPES:
            return {"error": "quota_exceeded", "message": str(exc), "quota_type": quota_type}
        if "resets_left" in exc.details:
            # #3260: a daily-limit refusal of a workspace with daily limit
            # resets keeps the count (the hint would repeat on every item).
            return {
                "error": "quota_exceeded",
                "message": str(exc),
                "resets_left": exc.details["resets_left"],
            }
        return {"error": "quota_exceeded", "message": str(exc)}
    if isinstance(exc, (FeatureNotAvailableError, ConflictError)):
        # #3091: a paused stored turn (``store_turns_paused``, ``gate``) or a
        # conflict (``reason``): the payload a single remember answers.
        failure = describe_tool_exception("remember_batch", exc)
        return {"error": failure.error, "message": failure.message, **failure.fields}
    if isinstance(exc, AuthorizationError):
        if exc.reason == VIEWER_READ_ONLY_REASON:
            return {"error": "forbidden", "message": "viewers have read-only access"}
        return {
            "error": "forbidden",
            "message": "marking a memory as a tool guardrail needs the context editor role",
        }
    if isinstance(exc, NotFoundException):
        return {"error": "not_found", "message": str(exc)}
    if isinstance(exc, ValueError) and is_caller_value_error(exc):
        return {"error": "validation_error", "message": str(exc)}
    logger.error("remember_batch_item_failed", error=str(exc), exc_info=exc)
    return {"error": "internal_error", "message": "memory write failed"}


async def _memory_cap_envelope_fields(
    db: Any, cap: QuotaExceededError | None, *, user_id: str
) -> dict[str, Any]:
    """#3022: ``remedies``, ``never_delivered_count`` and ``help`` for a batch
    in which the total memory cap refused an item; read once per call, never
    per item (the items keep their ``{error, message}``)."""
    if cap is None:
        return {}
    fields = await memory_cap_fields(db, cap, user_id=user_id)
    return {
        **fields,
        "help": memory_cap_help(fields.get("never_delivered_count"), fields.get("remedies", [])),
    }


def _success_item(
    result: Any, *, verbose: bool, fitted: dict[str, Any] | None = None
) -> dict[str, Any]:
    """One written item; ``fitted`` reports a summary cut and mutes the lint it moots.

    #2689: ``observed_at`` + ``observed_weekday`` when the stored memory has one;
    the event dates (or ``event_unresolved``) the same way.
    """
    fitted = fitted or {}
    return {
        "status": "success",
        "memory_id": str(result.memory_id),
        "scope": result.scope,
        **observed_fields(getattr(result, "observed_at", None)),
        **event_write_fields(result),
        **_persistence_response_field(result.persistence, verbose=verbose),
        **_lint_response_field(lint_after_fit(result.lint, fitted)),
        **fitted,
    }


def _finish(index: int, body: dict[str, Any]) -> dict[str, Any]:
    status = body.get("status") or ("error" if "error" in body else "success")
    return {"index": index, "status": status, **{k: v for k, v in body.items() if k != "status"}}


def _envelope(
    results: list[dict[str, Any]], context_fields: dict[str, Any], **extra: Any
) -> list[TextContent]:
    """``success`` (every item written), ``partial`` (some written), or
    ``duplicate_candidate`` (nothing written and no item failed: the refusals
    are candidates — a decision, not an error, as for ``remember``); an error
    envelope through ``_error_response`` (so the transport marks it) only when
    nothing was written and something failed.

    ``skipped`` items — the rest of a rolled-back atomic batch — are counted
    on their own (#1873): they did not fail, so an atomic batch whose only
    refusal is a candidate is ``duplicate_candidate`` too."""
    succeeded = sum(1 for r in results if r["status"] == "success")
    candidates = sum(1 for r in results if r["status"] == "duplicate_candidate")
    skipped = sum(1 for r in results if r["status"] == "skipped")
    failed = len(results) - succeeded - candidates - skipped
    body = {
        "results": results,
        "count": len(results),
        "succeeded": succeeded,
        "candidates": candidates,
        "failed": failed,
        "skipped": skipped,
        **(_session_response_field() if succeeded else {}),  # #2044
        **context_fields,
        **extra,
    }
    if succeeded == 0 and failed:
        return _error_response("batch_failed", "No item was written; see results.", **body)
    if succeeded == 0:
        status = "duplicate_candidate"
    else:
        status = "success" if failed == 0 and candidates == 0 else "partial"
    return [TextContent(type="text", text=_dumps({"status": status, **body}))]


def usage_status(results: list[dict[str, Any]]) -> int:
    """The HTTP-style status the usage log records for the batch, as the single
    ``remember`` would for the same outcome: 200 when something was written or
    every refusal was a candidate; otherwise the error class that dominated."""
    if any(r["status"] in ("success", "duplicate_candidate") for r in results):
        return 200
    errors = [r.get("error") for r in results if r["status"] == "error"]
    if errors and all(e == "quota_exceeded" for e in errors):
        return 429
    if errors and all(e == "payload_too_large" for e in errors):
        return 413  # as remember's
    if errors and all(
        e in ("validation_error", "missing_fields", "invalid_argument") for e in errors
    ):
        return 422
    if errors and all(e == "dedupe_unavailable" for e in errors):
        return 503  # as remember's (#1873)
    if errors and all(e in ("forbidden", "not_found", "feature_not_available") for e in errors):
        return 403
    if errors and all(e == "conflict" for e in errors):
        return 409
    return 500


async def handle_remember_batch(
    args: dict[str, Any], user_id: str, workspace_id: UUID | None
) -> list[TextContent]:
    """Store up to ``MAX_BATCH_ITEMS`` memories in one call (#1853)."""
    from db.base import get_db
    from services.memory_service import MemoryService

    if "context_id" not in args:
        return _error_response("missing_fields", "Missing required field: context_id")
    items = args.get("items")
    if not isinstance(items, list) or not items:
        return _error_response("validation_error", "items must be a non-empty array of objects.")
    if len(items) > MAX_BATCH_ITEMS:
        return _error_response(
            "validation_error", f"items holds {len(items)} items; the limit is {MAX_BATCH_ITEMS}."
        )
    atomic = args.get("atomic", False)
    if not isinstance(atomic, bool) or not isinstance(args.get("verbose", False), bool):
        return _error_response("validation_error", "atomic and verbose must be booleans.")
    try:
        parse_write_options(args)
    except ValueError as e:
        return _error_response("validation_error", str(e))
    # #2753: items that all repeat one batch-level value set it for the batch.
    batch_level, batch_lint = batch_level_values(args, items)
    effective = {**args, **batch_level}
    verbose = effective.get("verbose", False)
    tags_normalize, dedupe = parse_write_options(effective)
    lint_field = {"lint": batch_lint} if batch_lint else {}

    parsed = [_request_from_item(item, str(args["context_id"]), batch_level) for item in items]
    invalid = {i: p for i, p in enumerate(parsed) if isinstance(p, dict)}
    if atomic and invalid:
        # Nothing touches the database: the batch is refused whole.
        results = [
            _finish(i, invalid[i])
            if i in invalid
            else {
                "index": i,
                "status": "skipped",
                "message": "batch refused: another item is invalid",
            }
            for i in range(len(parsed))
        ]
        return _error_response(
            "batch_refused",
            f"{len(invalid)} of {len(parsed)} items are invalid; atomic=true writes nothing.",
            results=results,
            count=len(results),
            succeeded=0,
            candidates=0,
            failed=len(invalid),
            skipped=len(results) - len(invalid),
            **lint_field,
        )

    start = time.time()
    async for db in get_db():
        context_id: UUID | None = None
        try:
            context_id = _resolve_context_id(args["context_id"])
            # operation="remember": the items are remembers, and the memory-access
            # audit vocabulary (MAE_OPERATIONS) has no batch entry.
            # write_role: the member role on the context's own workspace, not
            # the session's.
            context = await _resolve_context(
                db, user_id, context_id, operation="remember", write_role="create memories"
            )
            # Read now: a failing item rolls the session back, which expires
            # this instance (reading it afterwards would be a lazy load outside
            # the async greenlet).
            context_fields = _context_response_fields(context)
            rolled_back = False
            service = MemoryService(db)
            write = {
                "user_id": user_id,
                "client": "mcp",
                "current_context_id": context_id,
                "current_workspace_id": workspace_id,
                "tags_normalize": tags_normalize,
                "dedupe": dedupe,
            }
            results: list[dict[str, Any]] = []
            note: dict[str, Any] = {}
            # #3022: the first item the total memory cap refused, if any.
            cap: QuotaExceededError | None = None
            if atomic:
                # Every item is valid here: an invalid one refused the batch above.
                valid = [p for p in parsed if isinstance(p, ParsedItem)]
                try:
                    responses = await execute_with_timeout(
                        service.remember_many([p.request for p in valid], **write),
                        operation_name="remember_batch",
                    )
                except BatchCommittedError as e:
                    # #1873: the time limit passed AFTER the commit. The rows
                    # exist and have their embedding tasks; saying "rolled
                    # back" would make the caller resend and duplicate them.
                    # A cancelled statement may have left the session mid-flight.
                    await db.rollback()
                    rolled_back = True
                    results = [
                        _finish(i, _success_item(r, verbose=verbose, fitted=valid[i].fitted))
                        for i, r in enumerate(e.responses)
                    ]
                    note = {
                        "committed_after_timeout": True,
                        "message": (
                            "The call passed its time limit after the batch was committed: "
                            "every item is stored (memory_id per item). Do NOT send the batch "
                            "again. Post-commit steps were cut short, so declared links "
                            "(supersedes, linked_memory_ids) of some items may be missing — "
                            "check with reference()."
                        ),
                    }
                except QuotaExceededError as e:
                    # #1873: the batch's one daily reservation did not fit —
                    # nothing was reserved or written, so a smaller batch may
                    # still fit. Same envelope and details as remember's.
                    await db.rollback()
                    await _log_tool_usage(
                        db, user_id, "remember_batch", start, 429, context_id, workspace_id
                    )
                    return _error_response(
                        "quota_exceeded",
                        e.message,
                        **{
                            **{k: v for k, v in e.details.items() if v is not None},
                            "count": len(parsed),
                            **context_fields,
                        },
                    )
                except TimeoutError:
                    # Cancelled before the commit (it is shielded): remember_many
                    # rolled back and released its quota reservation.
                    await _log_tool_usage(
                        db, user_id, "remember_batch", start, 504, context_id, workspace_id
                    )
                    return _error_response(
                        "timeout",
                        "The atomic batch did not finish in time and was rolled back; "
                        "nothing was written. Send fewer items, or drop atomic.",
                        count=len(parsed),
                        **context_fields,
                    )
                except BatchItemError as e:
                    rolled_back = True
                    if isinstance(e.cause, QuotaExceededError) and is_memory_cap(e.cause):
                        cap = e.cause
                    results = [
                        _finish(i, item_error(e.cause))
                        if i == e.index
                        else {
                            "index": i,
                            "status": "skipped",
                            "message": f"batch rolled back: item {e.index} failed",
                        }
                        for i in range(len(parsed))
                    ]
                else:
                    results = [
                        _finish(i, _success_item(r, verbose=verbose, fitted=valid[i].fitted))
                        for i, r in enumerate(responses)
                    ]
            else:
                # One fold map for the whole batch, so item 2's 'dev_env' lands on
                # item 1's 'Dev-Env' even before the vocabulary cache sees it.
                canonical = (
                    await service.tag_canonical_map(
                        workspace_id=context.workspace_id, context_id=context_id, user_id=user_id
                    )
                    if tags_normalize
                    else None
                )
                for i, parsed_item in enumerate(parsed):
                    if isinstance(parsed_item, dict):
                        results.append(_finish(i, parsed_item))
                        continue
                    try:
                        result = await execute_with_timeout(
                            service.remember(parsed_item.request, **write, tag_canonical=canonical),
                            operation_name="remember",
                        )
                    except Exception as exc:  # per item: the batch goes on
                        await db.rollback()
                        rolled_back = True
                        # #2615: its quota check recorded a row that was rolled back.
                        drop_quota_reading(MEMORIES)
                        if (
                            cap is None
                            and isinstance(exc, QuotaExceededError)
                            and is_memory_cap(exc)
                        ):
                            cap = exc
                        results.append(_finish(i, item_error(exc)))
                    else:
                        results.append(
                            _finish(
                                i,
                                _success_item(result, verbose=verbose, fitted=parsed_item.fitted),
                            )
                        )
            await _log_tool_usage(
                db,
                user_id,
                "remember_batch",
                start,
                usage_status(results),
                context_id,
                workspace_id,
            )
            headroom: dict[str, Any] = {}
            if any(r["status"] == "success" for r in results):
                if rolled_back:
                    await db.refresh(context)  # expired by the rollback; one indexed read
                await _touch_context_last_used(db, context)
                await db.commit()
                # #2615: one notice set per call, from the last item's counts.
                headroom = await _plan_headroom_field(db, context, workspace_id)
            cap_fields = await _memory_cap_envelope_fields(db, cap, user_id=user_id)
            return _envelope(
                results, context_fields, **note, **headroom, **lint_field, **cap_fields
            )
        except _ContextNotFoundError as e:
            await db.rollback()
            return e.to_response()
    return _error_response("internal_error", "Database session unavailable")
