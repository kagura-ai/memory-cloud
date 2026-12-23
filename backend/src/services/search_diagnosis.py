"""The search diagnosis of a context (#3101): what it holds, as counts.

Read-only and computed per request, from ``memories`` alone, in two
statements:

1. One ``GROUP BY`` over the context's live rows: rows per origin and type,
   and how many of them are not in the search index in their current form
   (``embedding_status <> 'success'``). The origin is folded from the
   server-set columns: a stored conversation turn by ``source``; a row from a
   connected source by ``source = 'resource_ingest'`` or
   ``source_type = 'connector'`` (the indexer restamps ``source_type`` on a
   row it takes over, not ``source``); everything else was remembered by a
   client.
2. A sample of the ``SAMPLE_ROWS`` newest rows not from a connected source
   (connector rows are JSON payloads and generated summaries, code-like by
   construction): their summary and the first ``CONTENT_CHARS`` content
   characters are classified here, in the process, and dropped. The scope is
   a MATERIALIZED CTE so the planner cannot push the ORDER BY / LIMIT into
   the global ``idx_created_at`` and walk every workspace's rows backward.

Both run under a transaction-local ``statement_timeout`` of
``STATEMENT_TIMEOUT_MS``, and the read-only transaction is rolled back at the
end so the limit does not ride on the request's final commit. In a private
context only the caller's rows (and their linked accounts') are counted.

No text, tag, author or memory id leaves this module or reaches a log line.
"""

from __future__ import annotations

import re
import time
from collections.abc import Iterable, Sequence
from typing import Any
from uuid import UUID

from sqlalchemy import Select, and_, case, func, literal, literal_column, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import ColumnElement

from models.auth import Context
from models.memory import SOURCE_TYPE_CONNECTOR, TURN_SOURCE, Memory
from services.identity_link_service import owned_by
from services.resource_indexer import INDEXER_SOURCE
from utils.logger import get_logger
from utils.tokenizer import contains_cjk

logger = get_logger(__name__)

SAMPLE_ROWS = 200
CONTENT_CHARS = 500
TOP_TYPES = 10
STATEMENT_TIMEOUT_MS = 5000

ORIGIN_REMEMBERED = "remembered"
ORIGIN_RESOURCE = "resource"
ORIGIN_TURN = "turn"
_ORIGINS: tuple[str, ...] = (ORIGIN_REMEMBERED, ORIGIN_RESOURCE, ORIGIN_TURN)

# Removed before the code-like test: a date or date-time is not an id.
ISO_DATETIME = re.compile(
    r"\d{4}-\d{2}-\d{2}([T ]\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}:?\d{2})?)?"
)
# An ASCII run of letters / digits joined by ``-``, ``_``, ``.`` or ``/``. It is
# code-like when it is at least 3 characters long and either mixes letters
# and digits (``RTX4090``, ``gpt-4o``, ``v0.193.0``) or holds an ``_``
# between alphanumerics (``user_id``).
CODE_LIKE_TOKEN = re.compile(r"[A-Za-z0-9]+(?:[-_./][A-Za-z0-9]+)*")
_LETTER = re.compile(r"[A-Za-z]")
_DIGIT = re.compile(r"[0-9]")

_PG_QUERY_CANCELED = "57014"


def _code_like(token: str) -> bool:
    if len(token) < 3:
        return False
    if "_" in token:
        return True
    return bool(_LETTER.search(token) and _DIGIT.search(token))


def classify_text(summary: str | None, content_prefix: str | None) -> tuple[bool, bool]:
    """Whether one row's text has kana or kanji, and whether it has a code-like token.

    Args:
        summary: The row's summary.
        content_prefix: The start of its content; only the first
            ``CONTENT_CHARS`` characters are read.

    Returns:
        ``(cjk, code_like)``. ``cjk`` is the tokenizer's own test for text
        with kana or an ideograph, so Chinese text counts too.
    """
    text = f"{summary or ''}\n{(content_prefix or '')[:CONTENT_CHARS]}"
    cjk = contains_cjk(text)
    stripped = ISO_DATETIME.sub(" ", text)
    code_like = any(_code_like(m.group(0)) for m in CODE_LIKE_TOKEN.finditer(stripped))
    return cjk, code_like


def fold_groups(rows: Iterable[Sequence[Any]]) -> dict[str, Any]:
    """Fold statement 1's ``(origin, type, count, not_embedded)`` groups.

    Returns:
        ``memories``, ``origins`` (all three keys), ``types`` (at most
        ``TOP_TYPES``, count descending then type ascending), ``other_types``
        (how many further types and their rows) and ``not_embedded``.
    """
    origins = dict.fromkeys(_ORIGINS, 0)
    per_type: dict[str, int] = {}
    memories = 0
    not_embedded = 0
    for origin, type_, count, pending in rows:
        n = int(count)
        memories += n
        not_embedded += int(pending)
        origins[origin if origin in origins else ORIGIN_REMEMBERED] += n
        per_type[type_] = per_type.get(type_, 0) + n
    ranked = sorted(per_type.items(), key=lambda kv: (-kv[1], kv[0]))
    top, rest = ranked[:TOP_TYPES], ranked[TOP_TYPES:]
    return {
        "memories": memories,
        "origins": origins,
        "types": [{"type": t, "count": c} for t, c in top],
        "other_types": {"types": len(rest), "count": sum(c for _, c in rest)},
        "not_embedded": not_embedded,
    }


def is_query_cancel(exc: BaseException) -> bool:
    """Whether a driver error is Postgres cancelling the statement (SQLSTATE 57014)."""
    orig = getattr(exc, "orig", None)
    sqlstate = getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)
    return sqlstate == _PG_QUERY_CANCELED


def _scope(
    *, workspace_id: UUID, context_id: UUID, user_id: str, is_private: bool
) -> list[ColumnElement[bool]]:
    where: list[ColumnElement[bool]] = [
        Memory.workspace_id == workspace_id,
        Memory.context_id == context_id,
        Memory.deleted_at.is_(None),
    ]
    if is_private:
        where.append(owned_by(Memory.user_id, user_id))
    return where


def groups_statement(
    *, workspace_id: UUID, context_id: UUID, user_id: str, is_private: bool
) -> Select[Any, str, int, int]:
    """Statement 1: rows and not-indexed rows per origin and type."""
    origin = case(
        (Memory.source == literal(TURN_SOURCE), literal(ORIGIN_TURN)),
        (
            or_(
                Memory.source == literal(INDEXER_SOURCE),
                Memory.source_type == literal(SOURCE_TYPE_CONNECTOR),
            ),
            literal(ORIGIN_RESOURCE),
        ),
        else_=literal(ORIGIN_REMEMBERED),
    )
    return (
        select(
            origin.label("origin"),
            Memory.type,
            func.count(),
            func.count().filter(Memory.embedding_status != literal("success")),
        )
        .where(
            *_scope(
                workspace_id=workspace_id,
                context_id=context_id,
                user_id=user_id,
                is_private=is_private,
            )
        )
        # Positional: the CASE carries bind parameters, which Postgres would
        # not match between the select list and a repeated GROUP BY expression.
        .group_by(literal_column("1"), literal_column("2"))
    )


def sample_statement(
    *, workspace_id: UUID, context_id: UUID, user_id: str, is_private: bool
) -> Select[str, Any]:
    """Statement 2: summary and content prefix of the newest rows not from a connected source."""
    scope = (
        select(Memory.id, Memory.created_at)
        .where(
            *_scope(
                workspace_id=workspace_id,
                context_id=context_id,
                user_id=user_id,
                is_private=is_private,
            ),
            and_(
                Memory.source != literal(INDEXER_SOURCE),
                Memory.source_type != literal(SOURCE_TYPE_CONNECTOR),
            ),
        )
        .cte("scope")
        .prefix_with("MATERIALIZED")
    )
    recent = (
        select(scope.c.id)
        .order_by(scope.c.created_at.desc(), scope.c.id.desc())
        .limit(SAMPLE_ROWS)
        .cte("recent")
    )
    return (
        select(Memory.summary, func.left(Memory.content, CONTENT_CHARS))
        .select_from(Memory)
        .join(recent, recent.c.id == Memory.id)
    )


async def diagnose_context(db: AsyncSession, context: Context, *, user_id: str) -> dict[str, Any]:
    """The diagnosis counts of ``context`` for ``user_id`` (already authorized).

    Ends with a rollback of the read-only transaction (which expires ORM
    instances: the context's fields are read before the statements).

    Raises:
        sqlalchemy.exc.DBAPIError: a statement failed; ``is_query_cancel``
            tells a timeout apart. The transaction is left to the caller.
    """
    started = time.monotonic()
    workspace_id = context.workspace_id
    context_id = context.id
    is_private = bool(context.is_private)
    scope = {
        "workspace_id": workspace_id,
        "context_id": context_id,
        "user_id": user_id,
        "is_private": is_private,
    }

    await db.execute(select(func.set_config("statement_timeout", str(STATEMENT_TIMEOUT_MS), True)))
    groups = (await db.execute(groups_statement(**scope))).all()
    sample = (await db.execute(sample_statement(**scope))).all()
    await db.rollback()  # read only; ends the transaction and its timeout

    cjk = code_like = 0
    for row in sample:
        has_cjk, has_code = classify_text(row[0], row[1])
        cjk += has_cjk
        code_like += has_code
    out = fold_groups(groups)
    out["text_sample"] = {
        "rows": len(sample),
        "limit": SAMPLE_ROWS,
        "content_chars": CONTENT_CHARS,
        "cjk": cjk,
        "code_like": code_like,
    }
    logger.info(
        "search_diagnosis_read",
        context_id=str(context_id),
        user_id=user_id,
        memories=out["memories"],
        sample_rows=len(sample),
        duration_ms=int((time.monotonic() - started) * 1000),
    )
    return out
