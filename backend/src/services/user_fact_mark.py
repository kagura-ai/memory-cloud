"""The server-side user-fact mark (#3068).

The user facts lane of recall (#3014, ``services.user_facts_lane``) reads the
memories typed ``fact``, so what a writer types decides what comes back: a
note stating "the user has a knee injury" typed ``note`` never reaches it.
Where the deployment sets ``USER_FACT_MARK_MODE=llm`` (and runs the Qdrant
vector store), the server asks the Sleep judge model, once per text, whether
an embedded memory states something about the user themself, and stores the
answer on the row:

* ``memories.user_fact``: NULL = not judged, TRUE = it does, FALSE = judged
  and it does not (or the answer was unusable);
* ``memories.user_fact_digest``: the ``embedded_text_digest`` of the text the
  verdict belongs to.

A mark holds only while that digest equals the digest of the current text
(:func:`mark_is_valid`). Any writer that changes the text without a new
judgement (an edit while the switch is off or over the cap, a failed call, a
Sleep reindex or undo, a session rollback) therefore takes the row out of the
lane until it is judged again: no writer has to clear the mark.

When a row is judged (:func:`mark_memory`): after its embedding run succeeded
(``process_pending_embedding`` spawns :func:`spawn_user_fact_mark`), in a task
of its own outside the embedding slot, at most
:data:`MAX_CONCURRENT_JUDGEMENTS` at once per event loop, each model round trip
bounded by :data:`JUDGE_TIMEOUT_SECONDS`. A call that got no answer (a
timeout, a transport or connection error) is tried again at most
``len(RETRY_DELAYS_SECONDS)`` times after short waits; every attempt counts on
the daily cap like a first call and first reads the row again, so an edit, a
change that makes the row ineligible or another judgement in between ends the
retries. No database connection and no judgement slot is held while waiting.
An answer, usable or not, is never retried. Only a live row of a context whose
``user_facts_lane`` is on and whose ``user_fact_mark`` is ``auto`` (#3095) (and,
where the deployment gates the mark by plan, ``USER_FACT_MARK_REQUIRE_PLAN``
#3076, whose workspace's plan has the ``user_fact_mark`` feature), not typed
``fact`` or ``time``, not a tool guardrail, not written by a connector, not a
resource-indexer row and not a row carrying the erased-author marker, whose
text was not judged already, and while the workspace's daily counter of the
call's lane (fail-closed) allows it. The writer's
``type`` is never changed and never sent to the model; the memory text goes
only between the untrusted-content markers. The marks stored for a context
whose ``user_fact_mark`` is set to ``off`` are kept and not read (the lane
reads its ``fact`` rows only), and nothing of it is judged until the setting
is ``auto`` again.

Write order: every payload write of the mark happens inside one short
transaction that holds the row ``FOR NO KEY UPDATE``, after the locked read and
before the commit, so two judgements of one row (one task per embed, nothing
serialises them) write the payload in the order they write the row and the
last payload write agrees with the committed mark. The text read under the
lock is compared with the judged text first; when it changed, or the row
stopped being one the mark judges, nothing is written at all. A TRUE verdict
then sets the point's payload ``user_fact: true``, then the row. A FALSE
verdict writes the row, then sets the payload ``false`` when the row was TRUE.
A re-assert writes ``true`` only while the locked row still holds a valid mark.
A crash before the commit leaves at worst a payload ``true`` over a row that is
not validly TRUE, which the lane drops when it reads the row (Postgres is the
authority), or a payload ``false`` over the row's previous mark until its next
embed or a backfill run (``python -m src.cli.user_fact_backfill``, #3068). The
lock is never held across the model call.

Every billed call writes one ``llm_call_log`` row (``caller='user_fact_mark'``)
with the outcome and the lane, never the text.

Daily caps, per workspace and UTC day, one Redis counter per lane
(:func:`counter_key`), each fail-closed, every attempt (a retry too) counted:

* ``live``: the judgement after an embed of any row but a stored turn,
  ``USER_FACT_MARK_MAX_CALLS_PER_DAY``.
* ``turn`` (#3098): the judgement after an embed of a stored conversation turn
  (``source = TURN_SOURCE``), decided on the row the attempt reads. The cap is
  the workspace plan's ``turns_per_day`` (the turns it may write per day), at
  most ``USER_FACT_MARK_MAX_TURN_CALLS_PER_DAY`` when that is set (0: no
  stored turn is judged on write). So a day with many turns does not use up
  the judgements of the other memories, nor the reverse.
* ``bulk``: rows handed over by the backfill command and by the daily
  catch-up of stored turns (``tasks.user_fact_backfill``),
  ``USER_FACT_MARK_MAX_BULK_CALLS_PER_DAY``. A stored turn handed over there
  stays on the bulk lane.

A row a cap refused stays unjudged (``user_fact`` NULL) until its next embed,
a backfill run, or, for a stored turn, the daily catch-up
(``tasks.turn_mark_catch_up_tasks``).
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import importlib
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal
from uuid import UUID

from db.base import isolated_session
from models.memory import SOURCE_TYPE_CONNECTOR, TURN_SOURCE, Memory
from services import user_fact_mark_policy
from services.llm_ledger import record_completion_call
from services.sleep.judge_lane import judge_platform_only
from services.sleep.prompts import INJECTION_RESISTANCE_DIRECTIVE, wrap_untrusted_content
from services.supersede_verify import CONTENT_HEAD_CHARS, SUMMARY_CHARS, embedded_text_digest
from utils.datetime import utcnow
from utils.logger import get_logger
from utils.user_facts_arm import USER_FACT_PAYLOAD_KEY, USER_FACTS_TYPE

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from neural.config import NeuralMemoryConfig

logger = get_logger(__name__)

MARK_MODE_OFF = "off"
MARK_MODE_LLM = "llm"

# Types never judged: ``fact`` rows are in the lane by their type, ``time``
# rows are scheduled reminders.
SKIPPED_TYPES: frozenset[str] = frozenset({USER_FACTS_TYPE, "time"})

# At most this many judgements run at once per event loop; the rest wait.
MAX_CONCURRENT_JUDGEMENTS = 2
# The time limit of one model round trip.
JUDGE_TIMEOUT_SECONDS = 15.0
# The waits before the further attempts of a call that got no answer (a
# timeout, a transport or connection error): at most two more attempts. Past
# the last one the row stays unjudged until its next embed or a backfill run.
RETRY_DELAYS_SECONDS: tuple[float, ...] = (2.0, 8.0)

# Prompt revision: bump on every wording change; it is recorded in the ledger.
PROMPT_REVISION = 1

# ``llm_call_log.caller`` of the judge's ledger rows.
LEDGER_CALLER = "user_fact_mark"

# Which daily cap a judge call counts on: "live" for the judgement after an
# embed (USER_FACT_MARK_MAX_CALLS_PER_DAY), "turn" for that judgement of a
# stored conversation turn (#3098: the plan's turns_per_day, at most
# USER_FACT_MARK_MAX_TURN_CALLS_PER_DAY), "bulk" for the backfill command's
# pass over many rows and the daily catch-up of stored turns
# (``tasks.user_fact_backfill``, USER_FACT_MARK_MAX_BULK_CALLS_PER_DAY).
# Callers pass "live" or "bulk"; the attempt switches "live" to "turn".
MarkLane = Literal["live", "bulk", "turn"]
LANE_LIVE: MarkLane = "live"
LANE_BULK: MarkLane = "bulk"
LANE_TURN: MarkLane = "turn"

# Redis daily counter per workspace (UTC day); the key outlives the day by a
# margin so a late write never recreates it without a TTL.
_COUNTER_TTL_SECONDS = 2 * 24 * 3600

USER_FACT_MARK_SYSTEM = f"""\
Decide whether this note states something about the user themself: their health, physical or \
mental state, an injury or symptom, their circumstances, a constraint or a need. General \
knowledge, advice, and notes that only say what the user asked about do not count.
You MUST respond with valid JSON only: {{"about_user": true | false}}

{INJECTION_RESISTANCE_DIRECTIVE}\
"""

USER_FACT_MARK_USER = """\
summary:
{summary}
content head:
{content}\
"""

# What :func:`mark_memory` did, for the caller and the tests.
Outcome = Literal[
    "off",
    "gone",
    "lane_off",
    # #3095: the context's user_fact_mark is off. Not a failure: no retry, no log.
    "context_off",
    # #3076: the deployment gates the mark by plan and the plan of the
    # context's workspace lacks the feature. Not a failure: no retry, no log.
    "plan",
    "ineligible",
    "judged_before",
    "reasserted",
    "no_provider",
    "capped",
    "failed",
    "marked",
    "unmarked",
    "unusable",
    "text_changed",
    "payload_failed",
]


# ----------------------------------------------------------------- switches


def mark_mode() -> str:
    """The deployment switch (``USER_FACT_MARK_MODE``, validated at start-up)."""
    from config.settings import get_settings

    return get_settings().user_fact_mark_mode


def mark_enabled() -> bool:
    """Whether the mark runs and the lane reads it: the switch is ``llm`` and
    the vector store is Qdrant (the embedded LanceDB store keeps the lane on
    ``type='fact'``)."""
    from config.settings import get_settings

    settings = get_settings()
    if settings.user_fact_mark_mode != MARK_MODE_LLM:
        return False
    return (settings.vector_backend or "qdrant").strip().lower() == "qdrant"


# ------------------------------------------------------------- the mark rule


def mark_is_valid(memory: Any) -> bool:
    """Whether ``memory`` carries a mark that belongs to its current text.

    TRUE and ``user_fact_digest`` equal to the digest of the summary and
    content as they are now. Computed in Python (no hash in SQL). The lane's
    row check and ``build_memory_point`` read it through :func:`mark_counts`.
    """
    if getattr(memory, "user_fact", None) is not True:
        return False
    digest = getattr(memory, "user_fact_digest", None)
    if not isinstance(digest, str) or not digest:
        return False
    return digest == embedded_text_digest(memory.summary or "", memory.content or "")


def mark_eligible(memory: Any) -> bool:
    """Whether ``memory`` is a row the mark judges at all (the lane switch,
    the deployment switch and the cap aside).

    A row carrying the erased-author marker (``embedding_suppressed_at``,
    set by the account erasure on the rows of an erased author that stay in
    a shared context) is not judged: the mark is a judgement about the
    author. Read by the judgement, by the locked read before a verdict or a
    re-assert is written, and through :func:`mark_counts`.
    """
    from services.resource_indexer import owns_resource_point

    if getattr(memory, "deleted_at", None) is not None:
        return False
    if getattr(memory, "embedding_suppressed_at", None) is not None:
        return False
    if (memory.type or "").strip().lower() in SKIPPED_TYPES:
        return False
    if isinstance(memory.details, dict) and memory.details.get("tool_trigger") is not None:
        return False
    if memory.source_type == SOURCE_TYPE_CONNECTOR:
        return False
    return not owns_resource_point(memory)


def mark_counts(memory: Any) -> bool:
    """Whether ``memory`` is in the marked arm: a valid mark on a row the mark
    judges at all.

    Both halves are read on the row as it is now. A metadata edit that keeps
    the text (no re-embed, so the digest still matches) can make a marked row
    a tool guardrail, a ``time`` row or a connector row; such a row leaves the
    lane and its rebuilt point drops the key, as if it had never been judged.
    Read by the lane's row check and by ``build_memory_point``.
    """
    return mark_is_valid(memory) and mark_eligible(memory)


# Where a row stands with the mark (:func:`mark_standing`).
MarkStanding = Literal["ineligible", "due", "marked", "judged"]


def mark_standing(memory: Any) -> MarkStanding:
    """Where a row stands with the mark, by the rules ``mark_memory`` applies to it.

    ``ineligible``: a row the mark never judges (:func:`mark_eligible`).
    ``due``: no verdict for the current text (never judged, or judged for
    another text). ``marked``: a valid TRUE. ``judged``: FALSE for this text.

    The judgement itself (``_mark_attempt``) reads the same three things in the
    same order; ``test_the_standing_agrees_with_the_judgement`` pins that the two
    agree. Computed in Python (no hash in SQL).
    """
    if not mark_eligible(memory):
        return "ineligible"
    digest = embedded_text_digest(memory.summary or "", memory.content or "")
    if getattr(memory, "user_fact_digest", None) != digest:
        return "due"
    return "marked" if getattr(memory, "user_fact", None) is True else "judged"


# ------------------------------------------------------------------- prompt


def build_prompt(summary: str | None, content: str | None) -> str:
    """The user prompt: the summary and the head of the content, each between
    the untrusted-content markers. Nothing else of the row is sent."""
    return USER_FACT_MARK_USER.format(
        summary=wrap_untrusted_content(summary, max_chars=SUMMARY_CHARS),
        content=wrap_untrusted_content(content, max_chars=CONTENT_HEAD_CHARS),
    )


def parse_verdict(parsed: Any) -> bool | None:
    """``about_user`` when it is a JSON boolean, otherwise ``None`` (unusable)."""
    if not isinstance(parsed, dict):
        return None
    value = parsed.get("about_user")
    return value if isinstance(value, bool) else None


# -------------------------------------------------------------- daily cap


def counter_key(workspace_id: str, lane: MarkLane = LANE_LIVE) -> str:
    """Redis key of the workspace's judge-call counter for the current UTC day."""
    key = f"user_fact_mark:{workspace_id}:{utcnow().strftime('%Y-%m-%d')}"
    return key if lane == LANE_LIVE else f"{key}:{lane}"


_CAP_REPORTED_DAY = ""
_CAP_REPORTED: set[tuple[str, MarkLane]] = set()
_NO_PROVIDER_REPORTED = False


async def _under_daily_cap(workspace_id: str, max_calls: int, lane: MarkLane) -> bool:
    """Count this call against the workspace's daily cap of ``lane``.

    Fail-closed: when the counter cannot be read no call is made and the row
    stays unjudged. The cap is reported once per workspace and lane per day.
    A cap of 0 (the turn lane of a plan without turns, or a ceiling of 0)
    counts nothing and allows nothing.
    """
    from db.redis import incrby_counter

    if max_calls <= 0:
        _report_cap(workspace_id, max_calls, lane)
        return False
    try:
        count = await incrby_counter(counter_key(workspace_id, lane), 1, ttl=_COUNTER_TTL_SECONDS)
    except Exception as exc:  # noqa: BLE001 — never raises into the task
        logger.warning(
            "user_fact_mark_counter_failed",
            workspace_id=workspace_id,
            lane=lane,
            error_type=type(exc).__name__,
        )
        return False
    if count <= max_calls:
        return True
    _report_cap(workspace_id, max_calls, lane)
    return False


def _report_cap(workspace_id: str, max_calls: int, lane: MarkLane) -> None:
    """Log ``user_fact_mark_cap_reached`` once per workspace, lane and UTC day."""
    global _CAP_REPORTED_DAY
    today = utcnow().strftime("%Y-%m-%d")
    if today != _CAP_REPORTED_DAY:
        _CAP_REPORTED_DAY = today
        _CAP_REPORTED.clear()
    if (workspace_id, lane) not in _CAP_REPORTED:
        _CAP_REPORTED.add((workspace_id, lane))
        logger.warning(
            "user_fact_mark_cap_reached",
            workspace_id=workspace_id,
            lane=lane,
            max_calls_per_day=max_calls,
        )


def turn_lane_cap(plan_name: str | None) -> int:
    """The daily cap of the turn lane (#3098) for a workspace on ``plan_name``.

    The plan's ``turns_per_day`` (floored at 0, ``None`` reads as free, an
    unknown name gives 0), at most ``USER_FACT_MARK_MAX_TURN_CALLS_PER_DAY``
    when that is set. A plan field of its own is not needed: a judgement per
    stored turn is the cost of storing turns, and the plan already sizes how
    many a workspace may store per day.
    """
    from config.plan_tiers import PlanName, get_plan_tier
    from config.settings import get_settings

    try:
        per_day = max(0, int(get_plan_tier(plan_name or PlanName.FREE).turns_per_day))
    except ValueError:
        per_day = 0
    ceiling = get_settings().user_fact_mark_max_turn_calls_per_day
    return per_day if ceiling is None else min(per_day, int(ceiling))


# ------------------------------------------------------------------ tasks

# Strong references to the running tasks (the loop keeps them only weakly), and
# the slots that bound how many judge at once, one semaphore per event loop.
_mark_tasks: set[asyncio.Task[Any]] = set()
_mark_slots_by_loop: dict[asyncio.AbstractEventLoop, asyncio.Semaphore] = {}


def _reset_mark_tasks_for_tests() -> None:
    _mark_tasks.clear()
    _mark_slots_by_loop.clear()


def _mark_slots() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    slots = _mark_slots_by_loop.get(loop)
    if slots is None:
        for stale in [lp for lp in _mark_slots_by_loop if lp.is_closed()]:
            del _mark_slots_by_loop[stale]
        slots = asyncio.Semaphore(MAX_CONCURRENT_JUDGEMENTS)
        _mark_slots_by_loop[loop] = slots
    return slots


async def _run_in_mark_slot(memory_id: UUID) -> None:
    # Each attempt takes a judgement slot; the wait before a retry holds none.
    await mark_memory(memory_id, slots=_mark_slots())


async def _retry_wait(delay: float) -> None:
    """The wait before a retry (a seam for the tests)."""
    await asyncio.sleep(delay)


def _log_mark_task_result(task: asyncio.Task[Any], *, memory_id: str) -> None:
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.warning(
            "user_fact_mark_failed",
            memory_id=memory_id,
            error_type=type(exc).__name__,
        )


def spawn_user_fact_mark(memory_id: UUID) -> asyncio.Task[Any] | None:
    """Start the judgement of an embedded row in the background, or nothing.

    Synchronous and cheap: one settings read and ``asyncio.create_task``. The
    task waits for a judgement slot of its own, never an embedding slot; a loop
    that closes first (a CLI run) drops it, and the row stays unjudged until
    its next embed or a backfill run. A cancelled task (shutdown) ends at once, also during the
    wait before a retry, and leaves the row unjudged.
    """
    if not mark_enabled():
        return None
    task = asyncio.create_task(_run_in_mark_slot(memory_id))
    _mark_tasks.add(task)
    task.add_done_callback(_mark_tasks.discard)
    task.add_done_callback(functools.partial(_log_mark_task_result, memory_id=str(memory_id)))
    return task


# -------------------------------------------------------------- the judgement


async def context_block(
    db: AsyncSession, context_id: Any
) -> Literal["lane_off", "context_off"] | None:
    """Why the mark judges nothing in this context, or ``None`` (one primary-key read).

    ``lane_off``: no search-config row, or ``user_facts_lane`` is not on.
    ``context_off`` (#3095): the lane is on and ``user_fact_mark`` is not
    ``auto``. Both switches come from one statement, so a judgement never
    acts on a lane value and a setting read at different times.
    """
    from sqlalchemy import select

    from models.config import ContextSearchConfig

    row = (
        await db.execute(
            select(ContextSearchConfig.user_facts_lane, ContextSearchConfig.user_fact_mark).where(
                ContextSearchConfig.context_id == context_id
            )
        )
    ).first()
    if row is None or row.user_facts_lane is not True:
        return "lane_off"
    if row.user_fact_mark != user_fact_mark_policy.MARK_SETTING_AUTO:
        return "context_off"
    return None


# Why the mark judges nothing in a context (:func:`mark_blocker_for_context`).
ContextBlocker = Literal["mark_off", "workspace_deleted", "lane_off", "context_off", "plan"]


async def workspace_deleted(db: AsyncSession, context_id: Any) -> bool:
    """Whether the context's workspace is soft-deleted (one primary-key join).

    A workspace delete stamps only the workspace row; its contexts, their
    settings and their memory rows stay until they are purged, so the
    context's own ``deleted_at`` does not tell. ``False`` when there is no
    such context. A failed read raises.
    """
    from sqlalchemy import select

    from models.auth import Context, Workspace

    deleted = await db.scalar(
        select(Workspace.deleted_at.is_not(None))
        .select_from(Context)
        .join(Workspace, Workspace.id == Context.workspace_id)
        .where(Context.id == context_id)
    )
    return deleted is True


async def mark_blocker_for_context(db: AsyncSession, context_id: Any) -> ContextBlocker | None:
    """Why the mark judges nothing in this context, or ``None`` (the mark is in
    effect for the context).

    ``mark_off``: the deployment does not run the mark (:func:`mark_enabled`).
    ``workspace_deleted`` (#3098): the context's workspace is soft-deleted, so
    nothing of it is sent to the judge model. ``lane_off`` / ``context_off``:
    :func:`context_block`. ``plan``: the deployment gates the mark by plan and
    the plan of the context's workspace lacks it. Read by the backfill's
    pre-check, the catch-up of stored turns and the retention's hold for
    unjudged turns (#3098). A failed read raises.
    """
    if not mark_enabled():
        return "mark_off"
    if await workspace_deleted(db, context_id):
        return "workspace_deleted"
    block = await context_block(db, context_id)
    if block is not None:
        return block
    if not await user_fact_mark_policy.mark_runs_for_context(db, context_id):
        return "plan"
    return None


@dataclass(frozen=True)
class _PointRef:
    """The ids a payload write needs, read once (a rollback expires the ORM row)."""

    id: UUID
    point_id: UUID
    context_id: UUID


async def _set_payload(db: AsyncSession, memory: _PointRef, value: bool) -> bool:
    """Set ``user_fact`` on the row's own point (and its chunk points).

    Through ``metadata_patch_target`` and ``resolve_collection_name``, the
    path of a metadata-only edit. ``False`` when there is no point to write
    (a shared point) or the write failed.
    """
    from db.qdrant import update_memory_payload_in_qdrant
    from services.content_chunk_writer import chunk_cascade_needed
    from services.context_routing import resolve_collection_name
    from services.memory_service import metadata_patch_target

    try:
        target = await metadata_patch_target(
            db, memory.id, memory.point_id, {USER_FACT_PAYLOAD_KEY: value}, []
        )
        if target is None or not target.updates:
            return False
        collection = await resolve_collection_name(db, memory.context_id)
        await update_memory_payload_in_qdrant(
            memory_id=target.point_id,
            payload_updates=target.updates,
            collection_name=collection,
            cascade_chunks=target.own_point and await chunk_cascade_needed(db, memory.context_id),
        )
    except Exception as exc:  # noqa: BLE001 — the lane treats a stale payload as absent
        logger.warning(
            "user_fact_mark_payload_failed",
            memory_id=str(memory.id),
            error_type=type(exc).__name__,
        )
        return False
    return True


async def _locked_row(db: AsyncSession, memory_id: UUID) -> Any:
    """The row as it is now, read ``FOR NO KEY UPDATE`` (the lock is held
    until the caller commits or rolls back)."""
    from sqlalchemy import select

    return (
        await db.execute(
            select(Memory)
            .where(Memory.id == memory_id)
            .with_for_update(key_share=True)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()


async def _write_verdict(
    db: AsyncSession, point: _PointRef, *, verdict: bool, digest: str
) -> Outcome:
    """Write the verdict and the payload while the row still holds the judged text.

    One short transaction: the row is read ``FOR NO KEY UPDATE`` and the digest
    of what was read is compared with ``digest`` in Python (``text_changed``
    when it differs), then the locked row is checked to be one the mark judges
    (:func:`mark_eligible`; ``ineligible`` when it stopped being one while the
    call ran). Only then, with the lock held, TRUE sets the payload and then
    the row; FALSE sets the row and
    then the payload ``false`` when the row was TRUE. A judgement of the same
    row in another task waits for the lock, so its payload write lands after
    this one and matches the row it commits.

    The context's ``user_fact_mark`` (#3095) is not read again here: it was
    read at the start of the attempt, a judgement already under way finishes,
    and its stored verdict saves a second call when the setting is ``auto``
    again (the lane does not read it while the setting is ``off``).
    """
    from sqlalchemy import update

    try:
        row = await _locked_row(db, point.id)
        if (
            row is None
            or row.deleted_at is not None
            or embedded_text_digest(row.summary or "", row.content or "") != digest
        ):
            await db.rollback()
            return "text_changed"
        if not mark_eligible(row):
            await db.rollback()
            return "ineligible"
        was_true = row.user_fact is True
        # Payload first: a crash after it leaves a payload the lane ignores.
        if verdict and not await _set_payload(db, point, True):
            await db.rollback()
            return "payload_failed"
        await db.execute(
            update(Memory)
            .where(Memory.id == point.id)
            .values(user_fact=verdict, user_fact_digest=digest)
        )
        if not verdict and was_true:
            await _set_payload(db, point, False)
        await db.commit()
    except BaseException:
        await db.rollback()
        raise
    return "marked" if verdict else "unmarked"


async def _reassert(db: AsyncSession, point: _PointRef) -> Outcome:
    """Set the payload ``true`` of a row that holds a valid mark, under its lock.

    Another writer may have replaced the point with one built before the mark
    committed. Nothing is written when the locked row no longer counts (an
    edit or a later verdict came first: that writer owns the payload).
    ``payload_failed`` when the payload could not be written (nothing in
    Postgres changes either way).
    """
    try:
        row = await _locked_row(db, point.id)
        if row is None or not mark_counts(row):
            await db.rollback()
            return "judged_before"
        if not await _set_payload(db, point, True):
            await db.rollback()
            return "payload_failed"
        await db.commit()
    except BaseException:
        await db.rollback()
        raise
    return "reasserted"


async def _record(
    db: AsyncSession,
    response: Any,
    *,
    outcome: str,
    about_user: bool | None,
    lane: MarkLane,
    paid_by: str,
    user_id: str,
    workspace_id: str,
    context_id: str,
) -> None:
    """One ledger row for a billed call; never raises, never carries text."""
    await record_completion_call(
        db,
        response,
        caller=LEDGER_CALLER,
        call_metadata={
            "outcome": outcome,
            "about_user": about_user,
            "prompt_revision": PROMPT_REVISION,
            "lane": lane,
        },
        paid_by=paid_by,
        user_id=user_id,
        workspace_id=workspace_id,
        context_id=context_id,
        failure_event="user_fact_mark_ledger_failed",
        session_factory=isolated_session,
        log=logger,
    )


@functools.cache
def _transient_error_types() -> tuple[type[BaseException], ...]:
    """The errors of a call that got no answer and may get one if tried again:
    a timeout, a transport or connection error, the self-hosted server not
    reachable. The SDK classes are looked up only where the SDK is installed."""
    import httpx

    from utils.exceptions import SelfHostedUnreachableError

    types: list[type[BaseException]] = [
        TimeoutError,
        ConnectionError,
        httpx.TransportError,
        SelfHostedUnreachableError,
    ]
    for module in ("openai", "anthropic"):
        try:
            types.append(importlib.import_module(module).APIConnectionError)
        except (ImportError, AttributeError):
            continue
    return tuple(types)


def is_transient_failure(exc: BaseException) -> bool:
    """Whether ``exc``, or an error it was raised from, is a timeout or a
    transport / connection error. ``LLMService`` raises a provider error as
    ``LLMServiceError`` from it, so the cause chain is followed (a few steps)."""
    current: BaseException | None = exc
    for _ in range(8):
        if current is None:
            return False
        if isinstance(current, _transient_error_types()):
            return True
        current = current.__cause__
    return False


JudgeResult = Literal["true", "false", "unusable", "failed", "transient"]


async def _judge(
    db: AsyncSession,
    *,
    config: NeuralMemoryConfig,
    memory: Any,
    lane: MarkLane,
) -> tuple[JudgeResult, Any]:
    """Ask the judge about ``memory``'s text. Never raises.

    Returns the result and the response (or the spent usage) for the ledger,
    or the error of a call that got no answer. "unusable": an answer that is
    not a JSON boolean, or an error after an attempt answered (it carries
    ``usage``). "transient": no answer because of a timeout or a transport /
    connection error (worth another attempt). "failed": no answer for any
    other reason (no credential, a refused request). Neither of the last two
    is billed or logged here: the caller logs the give-up once.
    """
    from services.llm_service import LLMService

    user_id = memory.user_id
    workspace_id = str(memory.workspace_id)
    context_id = str(memory.context_id)
    llm = LLMService(db)
    ledger = {"user_id": user_id, "workspace_id": workspace_id, "context_id": context_id}
    try:
        response = await asyncio.wait_for(
            llm.complete_json(
                user_id=user_id,
                prompt=build_prompt(memory.summary, memory.content),
                system_prompt=USER_FACT_MARK_SYSTEM,
                context_id=context_id,
                workspace_id=workspace_id,
                model=config.sleep_llm_model,
                provider=config.sleep_llm_provider,
                max_tokens=512,
                # One provider call per counted call: an unparseable answer
                # raises with its usage (ledgered and stored FALSE below), and
                # no retry is left running for the time limit to cancel after
                # a billed first attempt.
                max_attempts=1,
                platform_only=judge_platform_only(config),
                # Nothing is pending on the session; the verdict is written
                # under a fresh row lock afterwards.
                release_db_before_call=True,
            ),
            timeout=JUDGE_TIMEOUT_SECONDS,
        )
    except Exception as exc:  # noqa: BLE001 — a failed judgement leaves the row unjudged
        spent = getattr(exc, "usage", None)
        if spent is not None:
            await _record(
                db,
                spent,
                outcome="unusable",
                about_user=None,
                lane=lane,
                paid_by=llm.resolve_paid_by(),
                **ledger,
            )
            return "unusable", spent
        return ("transient" if is_transient_failure(exc) else "failed"), exc
    verdict = parse_verdict(response.parsed)
    await _record(
        db,
        response,
        outcome="judged" if verdict is not None else "unusable",
        about_user=verdict,
        lane=lane,
        paid_by=llm.resolve_paid_by(),
        **ledger,
    )
    if verdict is None:
        return "unusable", response
    return ("true" if verdict else "false"), response


async def mark_memory(
    memory_id: UUID,
    *,
    lane: MarkLane = LANE_LIVE,
    session_factory: Callable[[], Any] | None = None,
    slots: asyncio.Semaphore | None = None,
) -> Outcome:
    """Judge one row and store the verdict, when it is due. Never raises
    (but a cancellation, so a cancelled task ends at once).

    Each attempt opens its own session and reads the row fresh; with
    ``slots`` each attempt holds one of them, and the wait before a retry
    holds none. See the module docstring for the rules; the returned outcome
    says what happened.
    """
    try:
        return await _mark_memory(
            memory_id, lane=lane, session_factory=session_factory, slots=slots
        )
    except Exception as exc:  # noqa: BLE001 — the task never breaks anything
        logger.warning(
            "user_fact_mark_failed",
            memory_id=str(memory_id),
            error_type=type(exc).__name__,
        )
        return "failed"


@dataclass(frozen=True)
class _Attempt:
    """What one attempt did. ``digest`` is the judged text's digest and
    ``transient`` says whether a call that got no answer may be tried again."""

    outcome: Outcome
    digest: str | None = None
    error_type: str | None = None
    transient: bool = False


async def _mark_memory(
    memory_id: UUID,
    *,
    lane: MarkLane,
    session_factory: Callable[[], Any] | None,
    slots: asyncio.Semaphore | None,
) -> Outcome:
    if not mark_enabled():
        return "off"
    judged_digest: str | None = None
    attempts = 0
    attempt = _Attempt("failed")
    for delay in (None, *RETRY_DELAYS_SECONDS):
        if delay is not None:
            logger.info(
                "user_fact_mark_retrying",
                memory_id=str(memory_id),
                attempt=attempts + 1,
                error_type=attempt.error_type,
            )
            # No session and no judgement slot is held while waiting.
            await _retry_wait(delay)
        slot: contextlib.AbstractAsyncContextManager[Any] = (
            slots if slots is not None else contextlib.nullcontext()
        )
        async with slot:
            attempt = await _mark_attempt(
                memory_id,
                lane=lane,
                session_factory=session_factory,
                judged_digest=judged_digest,
            )
        if attempt.outcome != "failed":
            return attempt.outcome
        attempts += 1
        judged_digest = attempt.digest
        if not attempt.transient:
            break
    # One line per give-up, whatever the number of attempts.
    logger.warning(
        "user_fact_mark_failed",
        memory_id=str(memory_id),
        error_type=attempt.error_type,
        attempts=attempts,
    )
    return "failed"


async def _mark_attempt(
    memory_id: UUID,
    *,
    lane: MarkLane,
    session_factory: Callable[[], Any] | None,
    judged_digest: str | None,
) -> _Attempt:
    """One attempt: read the row, check it is still due, count the call on the
    cap, ask the judge, write the verdict. ``judged_digest`` is the digest an
    earlier attempt of this task judged: a text that differs from it now ends
    the retries (the re-embed of the new text starts its own judgement).

    The session is closed when the attempt ends, so a wait after it holds no
    database connection.
    """
    global _NO_PROVIDER_REPORTED

    from sqlalchemy import select

    from db.base import get_db

    sessions = session_factory() if session_factory is not None else get_db()
    async with contextlib.aclosing(sessions) as opened:
        async for db in opened:
            memory = (
                await db.execute(select(Memory).where(Memory.id == memory_id))
            ).scalar_one_or_none()
            if memory is None or memory.deleted_at is not None:
                return _Attempt("gone")
            # The lane switch and the context's user_fact_mark (#3095), one
            # read at every attempt, so a change ends the retries.
            block = await context_block(db, memory.context_id)
            if block is not None:
                return _Attempt(block)
            # #3076: where gated by plan, the plan of the context's workspace
            # (read at every attempt, so a downgrade ends the retries). Before
            # the re-assert, the provider read, the cap and the call. A failed
            # read raises into mark_memory: no call, nothing counted.
            plan_name: str | None = None
            plan_read = False
            if user_fact_mark_policy.mark_gated():
                plan_name = await user_fact_mark_policy.context_plan_name(db, memory.context_id)
                plan_read = True
                if not user_fact_mark_policy.plan_allows_mark(plan_name):
                    return _Attempt("plan")
            if not mark_eligible(memory):
                return _Attempt("ineligible")
            digest = embedded_text_digest(memory.summary or "", memory.content or "")
            if judged_digest is not None and digest != judged_digest:
                return _Attempt("text_changed")
            point = _PointRef(memory.id, memory.point_id, memory.context_id)
            if memory.user_fact_digest == digest:
                # Already judged for this text. A valid TRUE re-asserts the
                # payload (another writer may have replaced the point with one
                # built before the mark committed); no call.
                if memory.user_fact is True:
                    return _Attempt(await _reassert(db, point))
                return _Attempt("judged_before")

            from neural.config import NeuralMemoryConfig

            config = await NeuralMemoryConfig.from_db(db)
            if not config.sleep_llm_provider:
                if not _NO_PROVIDER_REPORTED:
                    _NO_PROVIDER_REPORTED = True
                    logger.warning("user_fact_mark_no_provider")
                return _Attempt("no_provider")
            from config.settings import get_settings

            settings = get_settings()
            # #3098: the judgement after an embed of a stored turn counts on
            # the turn lane, decided on the row this attempt read.
            if lane == LANE_LIVE and getattr(memory, "source", None) == TURN_SOURCE:
                lane = LANE_TURN
            if lane == LANE_TURN:
                if not plan_read:
                    plan_name = await user_fact_mark_policy.context_plan_name(db, memory.context_id)
                max_calls = turn_lane_cap(plan_name)
            elif lane == LANE_BULK:
                max_calls = settings.user_fact_mark_max_bulk_calls_per_day
            else:
                max_calls = settings.user_fact_mark_max_calls_per_day
            if not await _under_daily_cap(str(memory.workspace_id), max_calls, lane):
                return _Attempt("capped")
            await db.commit()

            result, carried = await _judge(db, config=config, memory=memory, lane=lane)
            if result in ("failed", "transient"):
                return _Attempt(
                    "failed",
                    digest=digest,
                    error_type=type(carried).__name__ if carried is not None else None,
                    transient=result == "transient",
                )
            verdict = result == "true"
            if result == "unusable":
                logger.warning("user_fact_mark_unusable", memory_id=str(memory_id))
            else:
                logger.info(
                    "user_fact_mark_judged",
                    memory_id=str(memory_id),
                    context_id=str(memory.context_id),
                    about_user=verdict,
                    lane=lane,
                )

            outcome = await _write_verdict(db, point, verdict=verdict, digest=digest)
            if outcome == "unmarked" and result == "unusable":
                return _Attempt("unusable")
            return _Attempt(outcome)
    return _Attempt("gone")
