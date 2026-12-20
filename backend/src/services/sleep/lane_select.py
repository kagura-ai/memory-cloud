"""Sleep phase ``lane_select``: the experimental lane picker (#3245, job 1).

Sleep reads a context's memories, asks the Sleep model how likely each states
a standing fact the user stated about themself, and retypes the likely ones
to ``fact`` (text unchanged) while the user facts lane has room under its
caps, so the lane delivers them. Off by default: the phase is listed only
while the deployment runs the experimental jobs
(``SLEEP_EXPERIMENTAL_JOBS_ENABLED``) and the context's ``sleep_lane_picker``
is on, or the ledger still holds a pick of the context (the no-model checks
keep running after the switch is turned off).

Job 2 (``sleep_lane_questions``) uses the same judgement: a row the pass does
not pick and whose ``p`` is unsure (:func:`question_band`: from
:data:`LANE_ASK_P` up to :data:`LANE_PICK_P`, every row from
:data:`LANE_ASK_P` up while the picker is off) becomes an open question
(ledger state ``asked``, step E.5), which the person answers through
``services.lane_questions``. The job runs with or without the picker: a
context may ask without picking on its own. The phase is listed while either
switch is on (or the ledger still holds a pick or an open question).

The order inside the phase is read, plan, judge, then one write block:

A. read (no lock): the ledger rows of the run user's memories in the context
   with their memory rows, the lane's size, the bindings' type filters and the
   candidates;
B. plan (pure functions, :func:`plan_reconcile`, :func:`plan_over_cap`,
   :func:`decide`): what the person did to a pick since (declined), what is
   no longer allowed (text changed, a binding's type filter, the context
   left private), what is over the caps (least used first), and the picks;
C. judge: one model call per :data:`LANE_BATCH` candidates, the summary and
   the head of the content each wrapped as untrusted, a number and a closed
   reason code back per label. Before each batch the context's state is
   read again (:func:`pick_gate_reason`, no lock): a switch turned off, a
   share key or a lost write access since the preflight sends no further
   batch; and only rows still pickable in the context are sent (a row
   forgotten since the fetch is left out, ``memory_gone``). A judge call
   that raises, or answers nothing usable for some rows, is followed by one
   call per row left without a verdict while calls remain (see *A judge call
   that fails* below);
D. when every judge call of the run raised (the earlier phases' and this
   phase's), the run grades ``failed`` and ``rollback_sleep_run`` would not
   take it: no pick is written (``run_failed``). The rest of step E is
   written all the same: the reconcile (evictions for ``text_changed``,
   ``binding_filter``, ``not_private`` and ``over_cap``, the ``declined`` /
   ``confirmed`` / ``expired`` / ``withdrawn`` records) and the rows tried
   with no verdict. These writes only ever move a row back to the type it
   had or record what the person did, and ``rollback_sleep_run`` leaves an
   eviction in place anyway, so they are safe to commit in a run that cannot
   be rolled back as a whole; skipping them would leave a pick whose text the
   person rewrote typed ``fact`` with unjudged text for as long as the
   provider is broken. When the run has already graded ``failed`` before the
   phase starts (``prior_tally``), the phase makes no judge call at all;
E. write: first the memory rows of the write set (the evictions and the
   picks the caps leave room for, :func:`plan_picks`) are locked in id
   order, before any ledger row (``lane_picks``' lock order); then each
   change in a savepoint of its own, with a guarded statement that
   repeats what it was planned on (``services.lane_picks``). Before the first
   pick the run holds the context's pick lock (``lane_picks.hold_pick_writes``)
   and reads again that the context is still private to the run's user, with
   no live share key and the lane on, the picker and the deployment switch
   still on and the creator still able to write (:func:`pick_gate_reason`),
   then the bindings' type filters and the lane's size: a context made
   shared (or given a share key) while the judge calls ran gets no pick
   (``not_private``), nor one whose picker was switched off
   (``picker_off``) or whose creator lost write access (``not_writable``);
   a binding whose filter a pick would cross gets none of those picks
   (``binding_type_filter``), rows stored in the lane meanwhile take their
   room (``cap_rows`` / ``cap_chars``), and a withdrawal that starts after
   the lock waits for this run's commit and takes the picks back
   (``lock_busy`` when a withdrawal holds the lock). While the questions
   job is on, the context's open questions hold their room (:class:`Room`):
   a pick never takes the room a yes to an open question needs;
E.5 (job 2, only while ``sleep_lane_questions`` is on): open questions about
   the rows judged this pass or stored in the question band, most valuable
   first, under the same pick lock and re-read (the questions switch instead
   of the picker's), at most :data:`MAX_OPEN_QUESTIONS` open per context and
   only while a yes to it would still fit the lane's caps together with a
   yes to every other open question (each open question holds the room its
   row would take); the lock is taken only for a row decided ``ask`` on
   the unlocked read, then that row is decided again; never in a run that
   grades ``failed`` (step D), never for a row with no verdict, a declined
   row or one Sleep may not pick (:meth:`LaneSelectPhase._ask_questions`).

A judge call that fails. A row whose batch call raised, or got no usable
answer for it, is sent again alone in the same pass, one row per call,
while the phase has calls left (each attempt counts against the calls the
phase had at its start, a call that raised included). A row first tried in
this pass that fails alone keeps the no-verdict mark (:func:`_no_verdict`,
counted under ``no_verdict``), as do rows left when the calls run out; the
next pass fetches them first and sends each alone, never batched with untried
rows, so one bad row fails at most one batch. A row that already carried the
mark and whose call alone the model answered again with no usable verdict
for it (the row's label missing, an invalid ``p``, or an answer that would
not parse: ``LLMServiceError`` raised from ``json.JSONDecodeError``,
:func:`_answered`) gets a real verdict that ends the retries: ``judged``,
``p`` 0, ``unclear``, with the prompt version and the model stored (counted
under ``judge_failed``), so it is not judged again until its text changes.
A row so needs failures in two passes to be settled: one outage does not.
A call alone that raised before the model answered (a rate limit, a
timeout, any other error) never settles the row: it keeps the mark and is
sent alone again next pass (one call per such row per pass), however many
passes that takes. In a pass where every judge call of the run raised (the
provider is down, not the row), no row is settled (``no_verdict``).

Runs for the creator of a private context only (``not_owner``): in a private
context nobody else reads another author's rows. A live share key makes the
context not private here (``sleep_jobs_policy.lane_private``): its holder
reads the context. A pick never changes what a bound agent may read
(``lane_picks.binding_conflict``).
"""

from __future__ import annotations

import hashlib
import json
import random
import string
from collections import deque
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import TYPE_CHECKING, Any
from uuid import UUID

from sqlalchemy import and_, case, exists, false, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from models.memory import Memory
from models.sleep import LANE_DECISION_REASONS, SleepLaneDecision
from services import lane_picks
from services.llm_service import LLMService, billed_usage
from services.sleep.judge_lane import judge_platform_only
from services.sleep.prompts import LANE_SELECT_SYSTEM, LANE_SELECT_USER, wrap_untrusted_content
from services.sleep.reporter import (
    LLMCallBreakdown,
    LLMSpendTracker,
    PhaseResult,
    SleepBudget,
    accumulate_llm_response,
    phase_outcome,
)
from services.supersede_verify import CONTENT_HEAD_CHARS, SUMMARY_CHARS
from utils.datetime import to_utc_iso, utcnow
from utils.logger import get_logger
from utils.recall_projection import RECALL_CONTENT_CHARS
from utils.user_facts_arm import USER_FACTS_TYPE

if TYPE_CHECKING:
    from neural.config import NeuralMemoryConfig
    from services.memory_counts import LaneSize
    from services.sleep.reporter import SleepReporter
    from services.sleep_jobs_policy import SleepJobs

logger = get_logger(__name__)

PHASE = "lane_select"
ACTION_PICK = "lane_pick"
ACTION_EVICT = "lane_evict"
ACTION_ASK = "lane_ask"

# The policy, recorded in the phase's blob.
LANE_PICK_P = 0.8
LANE_ASK_P = 0.4
LANE_BATCH = 10
LANE_PROMPT_VERSION = 1
# Job 2 (the questions, ``sleep_lane_questions``): at most this many open
# questions per context, each open this long (then ``expired``).
MAX_OPEN_QUESTIONS = 10
QUESTION_DAYS = 30

# Why the phase did not run (no write).
SKIP_NOT_OWNER = "not_owner"
SKIP_NOT_WRITABLE = "not_writable"
# Why the picks of a pass were not written (``no_action_reasons``).
REASON_NOT_PRIVATE = "not_private"
REASON_PICKER_OFF = "picker_off"
# The questions job is off (the deployment switch or ``sleep_lane_questions``).
REASON_QUESTIONS_OFF = "questions_off"
# The context holds :data:`MAX_OPEN_QUESTIONS` open questions already.
REASON_QUESTIONS_FULL = "questions_full"
REASON_LOCK_BUSY = "lock_busy"
# A pick that fits only because an earlier planned pick was not written:
# its memory row is not in the write set locked up front, the next pass.
REASON_DEFERRED = "deferred"
# A judged memory (or its context) hard-deleted before its ledger row was
# written: skipped (``_upsert_judgements``).
REASON_MEMORY_GONE = "memory_gone"
# A row tried in an earlier pass whose judge call alone the model answered
# again with no usable verdict for it: stored as a verdict (``p`` 0,
# ``unclear``) that ends its retries.
REASON_JUDGE_FAILED = "judge_failed"
# A row that failed alone and keeps the no-verdict mark (first tried in this
# pass, its call raised before the model answered, or every judge call of the
# run raised): tried again, alone, next pass.
REASON_NO_VERDICT = "no_verdict"
REASON_NOT_JUDGED_BUDGET = "not_judged_budget"

_REASONS = frozenset(LANE_DECISION_REASONS)


class _StaleLedgerError(Exception):
    """A ledger row left the state a write was planned on: the write's
    savepoint is rolled back and the change is not made."""


def row_chars(summary_len: int, content_len: int) -> int:
    """What a lane row counts against the character cap (``lane_size``'s rule)."""
    return int(summary_len) + min(int(content_len), RECALL_CONTENT_CHARS)


# ------------------------------------------------------------------ preflight


@dataclass
class Preflight:
    """What the phase can do in this run, read before the budget plan (#3245).

    ``needs_model`` decides whether the phase takes a share of the run's call
    budget: only when a call can be made and can lead somewhere.
    """

    picker_on: bool = False
    questions_on: bool = False
    # Open questions of the context (state ``asked``, not past their expiry),
    # read only while :attr:`questions_on`.
    open_questions: int = 0
    private: bool = False
    lane_on: bool = False
    owner: bool = False
    writable: bool = False
    has_llm: bool = False
    requested: bool = False
    rows: int = 0
    chars: int = 0
    fact_rows: int = 0
    marked_rows: int | None = None
    max_rows: int = 2
    max_chars: int | None = None
    mark_authors: list[str] | None = None
    filters: list[frozenset[str]] = field(default_factory=list)
    has_candidate: bool = False
    # ``lane_size`` was read (rows, chars, fact_rows, marked_rows are real).
    measured: bool = False

    @property
    def lane_ready(self) -> bool:
        """The context can carry picks: private to its creator with no live
        share key (``sleep_jobs_policy.lane_private``), the lane on."""
        return self.private and self.lane_on

    @property
    def room(self) -> bool:
        """The lane has room for one more row under both caps."""
        return self.rows < self.max_rows and (self.max_chars is None or self.chars < self.max_chars)

    @property
    def question_room(self) -> bool:
        """The questions job is on and the context has room for one more
        open question (:data:`MAX_OPEN_QUESTIONS`)."""
        return self.questions_on and self.open_questions < MAX_OPEN_QUESTIONS

    @property
    def needs_model(self) -> bool:
        """Whether a judge call can be made and can lead to a pick or a
        question. A question needs room in the lane as a pick does: a yes
        never puts the lane over a cap."""
        return (
            (self.picker_on or self.question_room)
            and self.has_llm
            and self.lane_ready
            and self.owner
            and self.writable
            and (self.room or self.requested)
            and self.has_candidate
        )


def _no_verdict(d: Any = SleepLaneDecision) -> Any:
    """A ``judged`` ledger row with no verdict: its judge call raised or the
    model gave no valid answer for it (``prompt_version`` NULL; a verdict
    always stores :data:`LANE_PROMPT_VERSION`). ``p`` 0 and ``unclear`` are
    placeholders: never picked (:func:`decide`); fetched again first and
    sent alone (:meth:`LaneSelectPhase._candidates`, :func:`plan_calls`)."""
    return and_(d.state == lane_picks.STATE_JUDGED, d.prompt_version.is_(None))


def _candidate_conditions(
    user_id: str, workspace_id: UUID, context_id: UUID, mark_authors: list[str] | None
) -> list[Any]:
    """The rows that need a judgement: pickable, and no ledger row that holds
    (a row with no verdict, :func:`_no_verdict`, does not hold)."""
    decided = exists().where(
        SleepLaneDecision.memory_id == Memory.id,
        or_(
            SleepLaneDecision.state.not_in(
                (lane_picks.STATE_JUDGED, lane_picks.STATE_EXPIRED, lane_picks.STATE_WITHDRAWN)
            ),
            and_(
                SleepLaneDecision.text_digest == Memory.embedded_text_digest,
                ~_no_verdict(),
            ),
        ),
    )
    conditions = [
        Memory.workspace_id == workspace_id,
        Memory.context_id == context_id,
        *lane_picks.pickable(user_id),
        ~decided,
    ]
    if mark_authors is not None:
        # The lane reads marks here: a validly marked row is delivered already.
        conditions.append(~_validly_marked())
    return conditions


def _validly_marked() -> Any:
    return and_(
        Memory.user_fact.is_(True),
        Memory.user_fact_digest == Memory.embedded_text_digest,
    )


async def preflight(
    db: AsyncSession,
    *,
    config: NeuralMemoryConfig,
    user_id: str,
    context_id: UUID,
    jobs: SleepJobs,
    search_config: Any,
    requested: bool,
) -> Preflight:
    """Read what the phase needs to know before the run's budget plan.

    The context row, the search config (both held by the orchestrator), then
    at most: the privacy check (``sleep_jobs_policy.lane_private``), the
    bindings' type filters, the write
    probe, the lane size and one ``EXISTS`` for a candidate; each only when
    the earlier ones leave work to do.
    """
    from models.auth import Context
    from services.sleep_jobs_policy import lane_private
    from services.user_facts_lane import USER_FACTS_ROWS, stored_lane_caps

    pf = Preflight(
        picker_on=jobs.lane_picker,
        questions_on=jobs.lane_questions,
        has_llm=config.sleep_llm_provider != "",
        requested=requested,
        lane_on=getattr(search_config, "user_facts_lane", None) is True,
    )
    caps = stored_lane_caps(search_config)
    pf.max_rows = caps.rows if caps.rows is not None else USER_FACTS_ROWS
    pf.max_chars = caps.chars
    context = await db.get(Context, context_id, populate_existing=True)
    if context is None:
        return pf
    pf.owner = context.created_by == user_id
    if not pf.lane_on:
        return pf
    pf.private = await lane_private(db, context)
    if not pf.private or not pf.owner:
        return pf
    pf.filters = await lane_picks.binding_type_filters(db, context_id)
    pf.writable = await _creator_can_write(db, context)
    if not pf.writable:
        return pf
    await _read_lane_size(db, pf, context, search_config, user_id)
    if pf.questions_on:
        pf.open_questions = await open_question_count(db, context_id, now=utcnow())
    if pf.picker_on or pf.question_room:
        pf.has_candidate = (
            await db.scalar(
                select(
                    exists().where(
                        *_candidate_conditions(
                            user_id, context.workspace_id, context_id, pf.mark_authors
                        )
                    )
                )
            )
        ) is True
    return pf


async def open_question_count(db: AsyncSession, context_id: UUID, *, now: datetime) -> int:
    """The context's open questions: ledger rows ``asked`` and not past their
    expiry (one count on the ``(context_id, state)`` index)."""
    return int(
        await db.scalar(
            select(func.count())
            .select_from(SleepLaneDecision)
            .where(
                SleepLaneDecision.context_id == context_id,
                SleepLaneDecision.state == lane_picks.STATE_ASKED,
                SleepLaneDecision.expires_at > now,
            )
        )
        or 0
    )


async def pick_gate_reason(
    db: AsyncSession, *, user_id: str, context_id: UUID, questions: bool = False
) -> str:
    """``""`` when picks may be written in the context as committed now, else
    the reason they may not:

    * ``not_private``: the context is gone, not created by ``user_id``, not
      private to them or has a live share key
      (``sleep_jobs_policy.lane_private``), or the lane is off;
    * ``picker_off``: the deployment switch or the context's
      ``sleep_lane_picker`` is off; with ``questions`` (an open question
      written by a pass, or a person's yes, ``services.lane_questions``),
      ``questions_off``: the deployment switch or ``sleep_lane_questions``
      is off;
    * ``not_writable``: the creator can no longer write there.

    Read again under the pick lock right before a write that makes a row
    ``fact`` (the run's config and preflight reads are minutes old by then):
    fresh statements, and the context row overwrites any copy the session
    holds.
    """
    from models.auth import Context
    from models.config import ContextSearchConfig
    from services.sleep_jobs_policy import jobs_enabled, lane_private

    context = (
        await db.execute(
            select(Context)
            .where(Context.id == context_id, Context.deleted_at.is_(None))
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if context is None or context.created_by != user_id:
        return REASON_NOT_PRIVATE
    switches = (
        await db.execute(
            select(
                ContextSearchConfig.user_facts_lane,
                ContextSearchConfig.sleep_lane_picker,
                ContextSearchConfig.sleep_lane_questions,
            ).where(ContextSearchConfig.context_id == context_id)
        )
    ).one_or_none()
    if switches is None or switches.user_facts_lane is not True:
        return REASON_NOT_PRIVATE
    if not await lane_private(db, context):
        return REASON_NOT_PRIVATE
    if questions:
        if not jobs_enabled() or switches.sleep_lane_questions is not True:
            return REASON_QUESTIONS_OFF
    elif not jobs_enabled() or switches.sleep_lane_picker is not True:
        return REASON_PICKER_OFF
    if not await _creator_can_write(db, context):
        return SKIP_NOT_WRITABLE
    return ""


async def _creator_can_write(db: AsyncSession, context: Any) -> bool:
    from services.supersede_acceptance import can_write_edges
    from utils.exceptions import WorkspaceSlotSuspendedError

    try:
        return await can_write_edges(
            db,
            user_id=context.created_by,
            workspace_id=context.workspace_id,
            context_id=context.id,
        )
    except WorkspaceSlotSuspendedError:
        return False


async def _lane_size_now(
    db: AsyncSession,
    *,
    user_id: str,
    workspace_id: UUID,
    context_id: UUID,
    mark_authors: list[str] | None,
) -> LaneSize:
    """``memory_counts.lane_size`` of the context for ``user_id``, read now."""
    from services.memory_counts import lane_size
    from services.search_service import own_author_ids

    fact_authors = await own_author_ids(
        db, user_id, workspace_id=workspace_id, context_ids=[context_id]
    )
    return await lane_size(db, context_id, fact_authors=fact_authors, mark_authors=mark_authors)


async def _read_lane_size(
    db: AsyncSession, pf: Preflight, context: Any, search_config: Any, user_id: str
) -> None:
    from services.user_fact_mark_policy import MARK_SETTING_OFF, stored_mark_setting
    from services.user_facts_lane import marked_arm_authors

    pf.mark_authors = await marked_arm_authors(
        db,
        user_id=user_id,
        workspace_id=context.workspace_id,
        context_id=context.id,
        context_mark_off=stored_mark_setting(search_config) == MARK_SETTING_OFF,
    )
    size = await _lane_size_now(
        db,
        user_id=user_id,
        workspace_id=context.workspace_id,
        context_id=context.id,
        mark_authors=pf.mark_authors,
    )
    pf.rows, pf.chars = size.rows, size.chars
    pf.fact_rows, pf.marked_rows = size.fact_rows, size.marked_rows
    pf.measured = True


async def lane_room(db: AsyncSession, *, user_id: str, context: Any, search_config: Any) -> Room:
    """The lane's size for ``user_id`` in ``context`` as committed now, against
    its caps: what a person's yes to a question must fit
    (``services.lane_questions``), read as a pass reads it (both arms where
    the lane reads marks)."""
    from services.user_facts_lane import USER_FACTS_ROWS, stored_lane_caps

    caps = stored_lane_caps(search_config)
    pf = Preflight()
    await _read_lane_size(db, pf, context, search_config, user_id)
    return Room(
        pf.rows,
        pf.chars,
        caps.rows if caps.rows is not None else USER_FACTS_ROWS,
        caps.chars,
    )


# ----------------------------------------------------------------------- plan


@dataclass(frozen=True)
class LedgerRow:
    """One ledger row of the run user's memories, with its memory row."""

    decision_id: UUID
    memory_id: UUID
    state: str
    p: float
    reason: str
    text_digest: str
    prior_type: str | None
    answered_via: str | None
    expires_at: datetime | None
    memory_type: str
    memory_version: int
    memory_digest: str | None
    memory_live: bool
    chars: int
    used: int
    last_delivered_at: datetime | None
    # Not erasure-suppressed and not hidden by a ``supersedes`` edge: the
    # rows ``memory_counts.lane_size`` counts when live and ``fact``.
    lane_visible: bool = True
    # A Sleep-managed row whose ``fact`` the person typed themself after
    # retyping the pick away (``lane_picks.typed_by_person``): theirs.
    person_typed: bool = False
    # The memory row meets ``lane_picks.pickable`` now (and is in the
    # context, and is not validly marked when the lane reads marks: the
    # candidate fetch's conditions): a stored judgement is offered to the
    # plan only then.
    pickable: bool = False
    # Where the lane reads marks: the row would stay in the lane's marked
    # arm once its old type is back (a valid mark of one of the arm's
    # authors, ``memory_counts.marked_arm`` on ``prior_type``). Evicting it
    # frees no room.
    stays_marked: bool = False
    # The stored ``p`` is a verdict (``prompt_version`` set): not a row tried
    # with no verdict (:func:`_no_verdict`), which is never asked about.
    verdict: bool = True
    # The memory waits for a re-embed (``embedding_status`` ``pending`` or
    # ``processing``, ``lane_picks.AWAITING_EMBEDDING``): not :attr:`pickable`
    # for that moment only. A ``failed`` embedding waits for nothing.
    reembedding: bool = False

    @property
    def managed(self) -> bool:
        """Sleep-managed (``lane_picks.sleep_managed``)."""
        return self.state == lane_picks.STATE_PICKED or (
            self.state == lane_picks.STATE_CONFIRMED
            and self.answered_via in lane_picks.RELAYED_CHANNELS
        )

    @property
    def in_lane(self) -> bool:
        """The row is live and typed ``fact``: the lane can return it."""
        return self.memory_live and self.memory_type == USER_FACTS_TYPE

    @property
    def counted(self) -> bool:
        """The lane's size counts the row in its fact arm."""
        return self.in_lane and self.lane_visible

    @property
    def frees(self) -> bool:
        """Taking the row back frees room: counted, and not staying in the
        lane through its mark (:attr:`stays_marked`)."""
        return self.counted and not self.stays_marked


def size_after(rows: int, chars: int, evictions: Iterable[Eviction]) -> tuple[int, int]:
    """The lane's size once ``evictions`` are written: only a row whose
    eviction frees room (:attr:`LedgerRow.frees`) takes a row and its
    characters off; a validly marked one moves to the marked arm."""
    for eviction in evictions:
        if eviction.row.frees:
            rows -= 1
            chars -= eviction.row.chars
    return rows, chars


@dataclass(frozen=True)
class Eviction:
    """A Sleep-managed row whose old type goes back."""

    row: LedgerRow
    cause: str
    state: str


@dataclass
class Plan:
    """What step B decided. ``ledger`` maps a decision id to its new state
    and, for a person's edit, ``answered_via='edit'``."""

    ledger: dict[UUID, tuple[str, str | None]] = field(default_factory=dict)
    evictions: list[Eviction] = field(default_factory=list)
    declined_seen: int = 0
    expired: int = 0


def plan_reconcile(
    rows: Sequence[LedgerRow],
    *,
    lane_ready: bool,
    filters: Sequence[frozenset[str]],
    now: datetime,
) -> Plan:
    """Reconcile the ledger with the rows as they are now (no model call).

    * the context left private (a live share key included), or the lane is
      off: every Sleep-managed row still ``fact`` is evicted (``not_private``,
      ``withdrawn``), a forgotten one included (a restore would bring
      Sleep's ``fact`` back); one the person retyped since is ``declined``
      (via ``edit``), as ``lane_picks.withdraw`` records it; open questions
      are withdrawn; nothing else;
    * a pick or a yes whose live row is no longer ``fact``: the person
      retyped it (``declined``, via ``edit``): never picked again;
    * an open question whose row is now ``fact``: the person typed it
      (``confirmed``, via ``edit``); one past ``expires_at``: ``expired``;
      one whose text changed since it was asked, one a binding's type
      filter now answers differently for, for its type and for ``fact`` (a
      yes could not be recorded), and one whose memory was forgotten or can
      no longer be picked (pinned, a guardrail, hidden by a ``supersedes``
      edge, validly marked where the lane reads marks, its embedding
      ``failed``: it can be neither delivered nor answered, and would hold a
      place among the open questions until it expires): ``withdrawn`` (asked
      again only after a text change). A row only waiting for a re-embed
      (:attr:`LedgerRow.reembedding`) keeps its question;
    * a pick whose text changed: evicted (``text_changed``, back to
      ``judged``: judged again once its text is read);
    * a Sleep-managed row a binding's type filter now answers differently
      for: evicted (``binding_filter``, ``withdrawn``).

    Before all of these, a Sleep-managed row typed ``fact`` whose ``fact``
    the person typed themself after retyping the pick away
    (:attr:`LedgerRow.person_typed`) is theirs: ``confirmed`` via ``edit``,
    never evicted or put back.
    """
    plan = Plan()
    for row in rows:
        if row.managed and row.memory_type == USER_FACTS_TYPE and row.person_typed:
            # Retyped away and typed ``fact`` again by the person between two
            # passes: their own ``fact``, never put back.
            plan.ledger[row.decision_id] = (lane_picks.STATE_CONFIRMED, "edit")
            continue
        if not lane_ready:
            if row.managed and row.memory_type == USER_FACTS_TYPE:
                plan.evictions.append(
                    Eviction(row, lane_picks.CAUSE_NOT_PRIVATE, lane_picks.STATE_WITHDRAWN)
                )
            elif row.managed:
                plan.ledger[row.decision_id] = (lane_picks.STATE_DECLINED, "edit")
                plan.declined_seen += 1
            elif row.state == lane_picks.STATE_ASKED:
                plan.ledger[row.decision_id] = (lane_picks.STATE_WITHDRAWN, None)
            continue
        if row.state in (lane_picks.STATE_PICKED, lane_picks.STATE_CONFIRMED):
            if not row.memory_live:
                continue
            if row.memory_type != USER_FACTS_TYPE:
                plan.ledger[row.decision_id] = (lane_picks.STATE_DECLINED, "edit")
                plan.declined_seen += 1
                continue
        if row.state == lane_picks.STATE_ASKED:
            if row.in_lane:
                plan.ledger[row.decision_id] = (lane_picks.STATE_CONFIRMED, "edit")
            elif row.expires_at is not None and row.expires_at <= now:
                plan.ledger[row.decision_id] = (lane_picks.STATE_EXPIRED, None)
                plan.expired += 1
            elif (
                not row.memory_live
                or (not row.reembedding and not row.pickable)
                or row.memory_digest != row.text_digest
                or lane_picks.binding_conflict(filters, row.memory_type)
            ):
                plan.ledger[row.decision_id] = (lane_picks.STATE_WITHDRAWN, None)
            continue
        if not (row.managed and row.in_lane):
            continue
        if row.state == lane_picks.STATE_PICKED and row.memory_digest != row.text_digest:
            plan.evictions.append(
                Eviction(row, lane_picks.CAUSE_TEXT_CHANGED, lane_picks.STATE_JUDGED)
            )
            continue
        if lane_picks.binding_conflict(filters, row.prior_type):
            plan.evictions.append(
                Eviction(row, lane_picks.CAUSE_BINDING_FILTER, lane_picks.STATE_WITHDRAWN)
            )
    return plan


def eviction_order(row: LedgerRow) -> tuple[Any, ...]:
    """Least used first: use count, then last delivery (never first), then
    lower ``p``, then id."""
    delivered = row.last_delivered_at
    return (
        row.used,
        delivered is not None,
        delivered.isoformat() if delivered is not None else "",
        row.p,
        str(row.memory_id),
    )


def plan_over_cap(
    rows: Sequence[LedgerRow],
    *,
    evicted: Iterable[UUID],
    size_rows: int,
    size_chars: int,
    max_rows: int,
    max_chars: int | None,
) -> tuple[list[Eviction], int, int]:
    """Evictions that bring the lane under its caps, and the size after them.

    ``size_rows`` / ``size_chars`` are the lane's size after the evictions
    already planned. Sleep's own picks leave first (back to ``judged``), then
    relayed yes rows (``withdrawn``), least used first within each. Firm yes
    rows and rows a person typed are never evicted: when they alone are over
    the caps, nothing more is done. A pick whose eviction frees nothing (one
    the size does not count, hidden by a ``supersedes`` edge, or one that
    stays in the lane's marked arm, :attr:`LedgerRow.stays_marked`) is left.
    """
    gone = set(evicted)
    out: list[Eviction] = []

    def over() -> bool:
        return size_rows > max_rows or (max_chars is not None and size_chars > max_chars)

    picks = sorted(
        (
            r
            for r in rows
            if r.state == lane_picks.STATE_PICKED
            and r.frees
            and not r.person_typed
            and r.memory_id not in gone
        ),
        key=eviction_order,
    )
    relayed = sorted(
        (
            r
            for r in rows
            if r.state == lane_picks.STATE_CONFIRMED
            and r.answered_via in lane_picks.RELAYED_CHANNELS
            and r.frees
            and not r.person_typed
            and r.memory_id not in gone
        ),
        key=eviction_order,
    )
    for group, state in ((picks, lane_picks.STATE_JUDGED), (relayed, lane_picks.STATE_WITHDRAWN)):
        for row in group:
            if not over():
                return out, size_rows, size_chars
            out.append(Eviction(row, lane_picks.CAUSE_OVER_CAP, state))
            size_rows -= 1
            size_chars -= row.chars
    return out, size_rows, size_chars


@dataclass
class Candidate:
    """A row up for a pick: a new judgement, or a stored one."""

    memory_id: UUID
    memory_type: str
    version: int
    digest: str
    chars: int
    p: float
    reason: str
    decision_id: UUID | None = None
    # Tried before with no verdict (:func:`_no_verdict`, same text): sent alone.
    tried: bool = False
    # ``access_count + reference_count``: a question's value (:func:`question_value`).
    used: int = 0


def plan_calls(candidates: Sequence[Candidate], calls: int) -> list[list[Candidate]]:
    """The judge calls for ``candidates``, at most ``calls`` of them: a row
    tried before with no verdict alone (one call each, first), the untried
    rows by :data:`LANE_BATCH` in fetch order. A row tried before never
    shares a call with an untried one, so one row whose batch always fails
    fails at most one batch."""
    units: list[list[Candidate]] = [[c] for c in candidates if c.tried]
    fresh = [c for c in candidates if not c.tried]
    units.extend(fresh[i : i + LANE_BATCH] for i in range(0, len(fresh), LANE_BATCH))
    return units[: max(0, calls)]


def _answered(exc: BaseException) -> bool:
    """Whether a judge call that raised ``exc`` got an answer from the model:
    the answer would not parse (``LLMService.complete_json`` raises
    ``LLMServiceError`` from ``json.JSONDecodeError``, with the billed usage on
    it, :func:`services.llm_service.billed_usage`). A rate limit, a timeout or
    any other error, the retry's included, is no answer."""
    return billed_usage(exc) is not None and isinstance(exc.__cause__, json.JSONDecodeError)


@dataclass
class Room:
    """The lane's size against its caps while picks are placed.

    ``held_rows`` / ``held_chars``: the room the context's open questions
    hold (#3245 job 2: each the room a yes to it would take). Not in the
    lane, so not in ``rows`` / ``chars`` (the report's lane size); a row
    fits only beside them, so neither a pick nor a later question takes
    the room a yes to an open question needs."""

    rows: int
    chars: int
    max_rows: int
    max_chars: int | None
    held_rows: int = 0
    held_chars: int = 0

    def fits(self, chars: int) -> str | None:
        """``None`` when a row of ``chars`` fits, else the cap it would pass."""
        if self.rows + self.held_rows + 1 > self.max_rows:
            return "cap_rows"
        if self.max_chars is not None and self.chars + self.held_chars + chars > self.max_chars:
            return "cap_chars"
        return None

    def take(self, chars: int) -> None:
        self.rows += 1
        self.chars += chars

    def hold(self, chars: int) -> None:
        """A question asked: its room is held, the lane is unchanged."""
        self.held_rows += 1
        self.held_chars += chars


def decide(
    candidate: Candidate,
    *,
    picker_on: bool,
    filters: Sequence[frozenset[str]],
    room: Room,
) -> str:
    """The decision for one judged row: ``pick`` or the reason it stays
    ``judged`` (``below_threshold``, ``picker_off``, ``binding_type_filter``,
    ``cap_rows``, ``cap_chars``). Questions are not asked by this job."""
    if candidate.p < LANE_PICK_P:
        return "below_threshold"
    if not picker_on:
        return "picker_off"
    if lane_picks.binding_conflict(filters, candidate.memory_type):
        return "binding_type_filter"
    return room.fits(candidate.chars) or "pick"


def plan_picks(
    ordered: Sequence[Candidate],
    *,
    picker_on: bool,
    filters: Sequence[frozenset[str]],
    room: Room,
) -> set[UUID]:
    """The rows the write block may pick, decided as it will (:func:`decide`,
    in ``ordered`` order) against ``room``, the lane's size once every
    planned eviction is written. Its memory rows are locked before the
    first write (``lane_picks.lock_memories``). The block picks no other
    row: an eviction not written, a gate that refuses or a binding read
    again only remove picks, and the room a pick that was not written left
    is filled by the next pass (``deferred``)."""
    sim = replace(room)
    out: set[UUID] = set()
    for cand in ordered:
        if decide(cand, picker_on=picker_on, filters=filters, room=sim) == "pick":
            sim.take(cand.chars)
            out.add(cand.memory_id)
    return out


def open_questions(
    ledger: Sequence[LedgerRow], *, settled: set[UUID], now: datetime
) -> list[LedgerRow]:
    """The context's open questions as the pass read them: ``asked``, not
    past their expiry, and not moved by the reconcile (``settled``: an open
    question confirmed, expired or withdrawn by step B)."""
    return [
        r
        for r in ledger
        if r.state == lane_picks.STATE_ASKED
        and r.decision_id not in settled
        and r.expires_at is not None
        and r.expires_at > now
    ]


def question_value(p: float, used: int) -> float:
    """How much a question is worth asking: the row's use times how unsure
    the judgement is, ``(1 + used) * max(1 - |2p - 1|, 0.2)``. Questions are
    asked, and read, highest first (``services.lane_questions`` orders by
    the same expression in SQL)."""
    return (1 + max(0, used)) * max(1 - abs(2 * p - 1), 0.2)


def question_band(p: float, *, picker_on: bool) -> bool:
    """Whether a judged row is one to ask about: ``p`` at or above
    :data:`LANE_ASK_P`, and below :data:`LANE_PICK_P` while the picker is on
    (a likelier row is picked, or waits for room). With the picker off,
    nothing enters the lane without a yes, so every row from
    :data:`LANE_ASK_P` up is asked about."""
    return p >= LANE_ASK_P and (not picker_on or p < LANE_PICK_P)


def decide_question(
    candidate: Candidate,
    *,
    picker_on: bool,
    filters: Sequence[frozenset[str]],
    room: Room,
    open_count: int,
) -> str:
    """The question decision for one judged row the pass did not pick:
    ``ask`` or why not (``below_threshold``, ``binding_type_filter``: a yes
    could not be recorded, ``questions_full``, ``cap_rows`` / ``cap_chars``:
    a yes would put the lane over a cap). Only rows in the question band
    (:func:`question_band`) are asked about."""
    if not question_band(candidate.p, picker_on=picker_on):
        return "below_threshold"
    if lane_picks.binding_conflict(filters, candidate.memory_type):
        return "binding_type_filter"
    if open_count >= MAX_OPEN_QUESTIONS:
        return REASON_QUESTIONS_FULL
    return room.fits(candidate.chars) or "ask"


# ---------------------------------------------------------------------- phase


class LaneSelectPhase(LLMSpendTracker):
    """The ``lane_select`` phase (see the module docstring)."""

    def __init__(
        self,
        db: AsyncSession,
        llm_service: LLMService,
        collection_name: str | None = None,
        *,
        jobs: SleepJobs,
        search_config: Any,
        preflight_result: Preflight | None,
        prior_tally: tuple[int, int] = (0, 0),
        requested: bool = False,
    ) -> None:
        self.db = db
        self.llm_service = llm_service
        self.collection_name = collection_name
        self.jobs = jobs
        self.search_config = search_config
        self.preflight_result = preflight_result
        self.prior_tally = prior_tally
        self.requested = requested
        self._llm_failures = 0
        # The judge calls that raised with no answer from the model (a rate
        # limit, a timeout): a subset of ``_llm_failures`` (:func:`_answered`).
        self._unanswered_calls = 0
        self._tokens_used = 0
        self._llm_breakdown: LLMCallBreakdown | None = None
        # The rows this phase retyped, patched after the run's commit.
        self.pending_type_syncs: list[lane_picks.TypeSync] = []

    async def execute(
        self,
        config: NeuralMemoryConfig,
        user_id: str,
        workspace_id: str | None,
        context_id: str | None,
        budget: SleepBudget,
        *,
        reporter: SleepReporter | None = None,
        report_id: UUID | None = None,
    ) -> PhaseResult:
        """Run the phase: read, plan, judge, check, write."""
        result = PhaseResult(phase_name=PHASE, content_changed_memory_ids=set())
        self.pending_type_syncs = []
        self._tokens_used = 0
        self._llm_failures = 0
        self._unanswered_calls = 0
        self._llm_breakdown = None
        calls_before = budget.llm_calls_used
        if not context_id or not workspace_id:
            result.skipped, result.skip_reason = True, "no_context"
            return result
        ctx_id, ws_id = UUID(context_id), UUID(workspace_id)
        pf = self.preflight_result
        if pf is None:
            pf = await preflight(
                self.db,
                config=config,
                user_id=user_id,
                context_id=ctx_id,
                jobs=self.jobs,
                search_config=self.search_config,
                requested=self.requested,
            )
        reasons: dict[str, int] = {}
        now = utcnow()
        # Every judge call of the run so far raised: it grades ``failed``
        # whatever this phase does, so no judge call is made (step D).
        prior_failed = self.prior_tally[0] > 0 and self.prior_tally[1] == 0

        # A. Read.
        ledger = await self._ledger_rows(user_id, ctx_id, pf.mark_authors)
        if pf.lane_ready and not pf.owner:
            result.skipped, result.skip_reason = True, SKIP_NOT_OWNER
            return result
        if pf.lane_ready and not pf.writable:
            result.skipped, result.skip_reason = True, SKIP_NOT_WRITABLE
            return result

        # The lane's size as committed now, next to the ledger read: the
        # preflight's is from before the run's earlier phases (a dedup merge
        # or a forget since then frees room, a fact stored since takes it).
        # The evictions, the picks' room and the report's ``*_before`` numbers
        # are planned from it; the pick gate reads it again under its lock.
        before: LaneSize | None = None
        if pf.lane_ready and pf.measured:
            before = await _lane_size_now(
                self.db,
                user_id=user_id,
                workspace_id=ws_id,
                context_id=ctx_id,
                mark_authors=pf.mark_authors,
            )
        base_rows = before.rows if before is not None else pf.rows
        base_chars = before.chars if before is not None else pf.chars

        # B. Plan.
        plan = plan_reconcile(ledger, lane_ready=pf.lane_ready, filters=pf.filters, now=now)
        candidates: list[Candidate] = []
        units: list[list[Candidate]] = []
        # Every judge call the phase may make, one that raised included: a
        # retry of a failed batch never makes the phase call more often than
        # the calls it had at its start.
        calls_left = 0
        stored: list[Candidate] = []
        over: list[Eviction] = []
        already_marked = 0
        more_due = False
        if pf.lane_ready:
            planned = {e.row.memory_id for e in plan.evictions}
            rows_after, chars_after = size_after(base_rows, base_chars, plan.evictions)
            over, _rows, _chars = plan_over_cap(
                ledger,
                evicted=planned,
                size_rows=rows_after,
                size_chars=chars_after,
                max_rows=pf.max_rows,
                max_chars=pf.max_chars,
            )
            stored = self._stored_judgements(ledger)
            if pf.needs_model and not prior_failed:
                calls_left = max(0, budget.max_llm_calls - budget.llm_calls_used)
                limit = max(0, min(budget.max_memories, calls_left * LANE_BATCH))
                fetched = await self._candidates(
                    user_id, ws_id, ctx_id, pf.mark_authors, limit=limit + 1
                )
                units = plan_calls(fetched[:limit], calls_left)
                candidates = [c for unit in units for c in unit]
                more_due = len(fetched) > len(candidates)
            if pf.mark_authors is not None and (pf.picker_on or pf.questions_on):
                already_marked = await self._marked_count(user_id, ws_id, ctx_id)

        # C. Judge.
        judged: list[Candidate] = []
        # Tried with no verdict this pass (a call raised, or no valid answer
        # for the row) and not resolved: stored as such, so the next pass
        # sends each alone first.
        unanswered: list[Candidate] = []
        # Answered when sent alone, with no usable verdict for the row: a
        # verdict that ends the retries (step E) for a row tried in an earlier
        # pass, the no-verdict mark again otherwise.
        failed_alone: list[Candidate] = []
        # Sent alone and the call raised before the model answered (a rate
        # limit, a timeout): the no-verdict mark again, whatever the row.
        no_answer: list[Candidate] = []
        # (rows, retried): a retry is a row this pass tried already.
        queue: deque[tuple[list[Candidate], bool]] = deque((unit, False) for unit in units)
        while queue:
            batch, retried = queue.popleft()
            refused = ""
            if calls_left <= 0 or not budget.can_afford(llm_calls=1):
                refused = REASON_NOT_JUDGED_BUDGET
            else:
                # The context as committed now, before any text leaves: the
                # preflight is minutes old by the later calls, and a switch
                # turned off, a share key or a lost write access since then
                # stops the judging (no model call, no judged row).
                refused = await pick_gate_reason(self.db, user_id=user_id, context_id=ctx_id)
                if refused == REASON_PICKER_OFF and pf.questions_on:
                    # Job 2 judges with the picker off: its own switch decides.
                    refused = await pick_gate_reason(
                        self.db, user_id=user_id, context_id=ctx_id, questions=True
                    )
            if refused:
                for rows, was_retried in [(batch, retried), *queue]:
                    reasons[refused] = reasons.get(refused, 0) + len(rows)
                    if was_retried:
                        unanswered.extend(rows)
                break
            # Only the rows still pickable here (a row forgotten, moved or
            # pinned since the fetch is never sent).
            texts = await self._texts(batch, user_id, ws_id, ctx_id)
            if len(texts) < len(batch):
                reasons[REASON_MEMORY_GONE] = (
                    reasons.get(REASON_MEMORY_GONE, 0) + len(batch) - len(texts)
                )
                batch = [c for c in batch if c.memory_id in texts]
                if not batch:
                    continue
            calls_left -= 1
            failures_before = self._llm_failures
            unanswered_before = self._unanswered_calls
            verdicts = await self._judge(
                batch, texts, user_id, context_id, workspace_id, budget, config
            )
            raised = self._llm_failures > failures_before
            not_answered = self._unanswered_calls > unanswered_before
            missed: list[Candidate] = []
            for cand in batch:
                verdict = None if raised else verdicts.get(cand.memory_id)
                if verdict is None:
                    missed.append(cand)
                    continue
                cand.p, cand.reason = verdict
                judged.append(cand)
            if len(batch) == 1:
                (no_answer if not_answered else failed_alone).extend(missed)
            else:
                # Each row without a verdict again, alone, before the next
                # batch: one bad row does not take its batch-mates with it.
                queue.extendleft(([c], True) for c in reversed(missed))

        result.llm_calls_used = budget.llm_calls_used - calls_before
        self.record_spend(result)

        # D. A run that grades failed writes no pick; the reconcile and the
        # rows tried with no verdict are written (see the module docstring).
        failures = self.prior_tally[0] + self._llm_failures
        successes = self.prior_tally[1] + sum(b.calls for b in result.llm_breakdown)
        run_failed = failures > 0 and successes == 0
        # A row settles only when the model answered its call alone with no
        # usable verdict for it, in its second pass: one outage (a 429, a
        # timeout) fails a row first tried this pass in its batch and alone
        # within seconds, and a call that raised before the model answered
        # says nothing about the row. When the provider failed, not the row,
        # none settles.
        again = [*no_answer, *(c for c in failed_alone if run_failed or not c.tried)]
        failed_alone = [c for c in failed_alone if c.tried and not run_failed]
        if again:
            reasons[REASON_NO_VERDICT] = len(again)
            unanswered.extend(again)
        if not run_failed:
            reasons[REASON_JUDGE_FAILED] = len(failed_alone)
            for cand in failed_alone:
                cand.p, cand.reason = 0.0, "unclear"

        # E. Write.
        counts = dict.fromkeys(("judged", "picked", "asked", "evicted"), 0)
        ordered = sorted(
            [*stored, *judged], key=lambda c: (c.decision_id is None, -c.p, str(c.memory_id))
        )
        # #3245 job 2: the context's open questions hold the room a yes to
        # each would take (while the questions job is on: with it off no
        # question can be answered), so no pick takes it: every yes to them
        # fits the caps together.
        held = open_questions(ledger, settled=set(plan.ledger), now=now) if pf.questions_on else []
        held_rows, held_chars = len(held), sum(r.chars for r in held)
        # The write set's memory rows first, in id order, before any ledger
        # row (``lane_picks``' lock order): the evictions and the picks the
        # caps leave room for. A row outside it is not picked this pass.
        planned_picks: set[UUID] = set()
        if pf.lane_ready and not run_failed:
            planned_picks = plan_picks(
                ordered,
                picker_on=pf.picker_on,
                filters=pf.filters,
                room=Room(
                    *size_after(base_rows, base_chars, [*plan.evictions, *over]),
                    pf.max_rows,
                    pf.max_chars,
                    held_rows,
                    held_chars,
                ),
            )
        await lane_picks.lock_memories(
            self.db, [*(e.row.memory_id for e in [*plan.evictions, *over]), *planned_picks]
        )
        await self._write_ledger(plan, {row.decision_id: row.state for row in ledger})
        evicted: list[Eviction] = []
        for eviction in [*plan.evictions, *over]:
            if await self._evict(eviction, user_id, ctx_id, reporter, report_id):
                evicted.append(eviction)
        counts["evicted"] = len(evicted)
        # The room the picks fill: what the evictions written freed (one whose
        # guarded write found the row changed freed nothing).
        room = Room(
            *size_after(base_rows, base_chars, evicted),
            pf.max_rows,
            pf.max_chars,
            held_rows,
            held_chars,
        )
        gone: set[UUID] = set()
        decision_ids = await self._upsert_judgements(
            judged, ws_id, ctx_id, config, report_id, now, reasons, gone
        )
        # Counted once already: a row gone since is not counted again.
        await self._upsert_judgements(
            failed_alone, ws_id, ctx_id, config, report_id, now, {}, set()
        )
        await self._upsert_judgements(
            unanswered, ws_id, ctx_id, config, report_id, now, {}, set(), verdict=False
        )
        counts["judged"] = len(judged)
        # #3245 job 2: rows judged this pass that were not picked because of
        # their ``p`` or the picker's switch (``decide``'s ``below_threshold``
        # / ``picker_off``), with that reason: the question step decides
        # them, and counts the reason only for a row it does not ask about.
        unpicked: dict[UUID, tuple[Candidate, str]] = {}
        asking = pf.lane_ready and not run_failed and pf.questions_on
        if pf.lane_ready and not run_failed:
            # Checked once, before the first pick ("" = the picks may be written).
            gate: str | None = None
            # The bindings' type filters: the preflight's until the gate reads
            # them again under the pick lock.
            filters: Sequence[frozenset[str]] = pf.filters
            for cand in ordered:
                if cand.memory_id in gone:
                    # Counted once, under memory_gone, by the upsert.
                    continue
                if cand.decision_id is None:
                    cand.decision_id = decision_ids.get(cand.memory_id)
                outcome = decide(cand, picker_on=pf.picker_on, filters=filters, room=room)
                if outcome == "pick" and gate is None:
                    gate, filters, size = await self._pick_gate(
                        user_id, ws_id, ctx_id, filters, pf.mark_authors
                    )
                    if size is not None:
                        # The size as committed now, the evictions above
                        # included: rows stored in the lane since the
                        # preflight take their room first.
                        room = Room(
                            size.rows,
                            size.chars,
                            pf.max_rows,
                            pf.max_chars,
                            held_rows,
                            held_chars,
                        )
                    if not gate:
                        outcome = decide(cand, picker_on=pf.picker_on, filters=filters, room=room)
                if outcome != "pick":
                    if asking and outcome in ("below_threshold", REASON_PICKER_OFF):
                        unpicked[cand.memory_id] = (cand, outcome)
                        continue
                    reasons[outcome] = reasons.get(outcome, 0) + 1
                    continue
                if gate:
                    reasons[gate] = reasons.get(gate, 0) + 1
                    continue
                if cand.memory_id not in planned_picks:
                    # Room an earlier pick left (its row changed since the
                    # fetch): its memory row is not locked, the next pass.
                    reasons[REASON_DEFERRED] = reasons.get(REASON_DEFERRED, 0) + 1
                    continue
                if await self._pick(cand, user_id, ctx_id, reporter, report_id, now):
                    room.take(cand.chars)
                    counts["picked"] += 1
                else:
                    reasons["changed_since_fetch"] = reasons.get("changed_since_fetch", 0) + 1
        questions: dict[str, int] | None = None
        if asking:
            questions = await self._ask_questions(
                pf,
                ledger,
                unpicked,
                held=held,
                room=replace(room),
                user_id=user_id,
                workspace_id=ws_id,
                context_id=ctx_id,
                reporter=reporter,
                report_id=report_id,
                now=now,
                reasons=reasons,
                counts=counts,
            )
        if already_marked:
            reasons["already_marked"] = already_marked

        result.memories_processed = counts["picked"] + counts["evicted"]
        result.details = {
            **phase_outcome(
                len(candidates),
                reasons,
                budget_cut=more_due or reasons.get(REASON_NOT_JUDGED_BUDGET, 0) > 0,
            ),
            **counts,
            "expired": plan.expired,
            "declined_seen": plan.declined_seen,
            "llm_call_failures": self._llm_failures,
            "lane": self._lane_blob(pf, before, room, evicted, counts["picked"]),
            # #3245 job 2: only while the questions job is on.
            **({"questions": questions} if questions is not None else {}),
            "policy": {
                "pick_p": LANE_PICK_P,
                "ask_p": LANE_ASK_P,
                "batch": LANE_BATCH,
                "prompt_version": LANE_PROMPT_VERSION,
            },
        }
        if run_failed:
            result.details["run_failed"] = True
        return result

    async def _ask_questions(
        self,
        pf: Preflight,
        ledger: Sequence[LedgerRow],
        unpicked: dict[UUID, tuple[Candidate, str]],
        *,
        held: Sequence[LedgerRow],
        room: Room,
        user_id: str,
        workspace_id: UUID,
        context_id: UUID,
        reporter: SleepReporter | None,
        report_id: UUID | None,
        now: datetime,
        reasons: dict[str, int],
        counts: dict[str, int],
    ) -> dict[str, int]:
        """Step E.5 (#3245 job 2): open questions about the rows the pass
        did not pick, most valuable first (:func:`question_value`).

        The candidates: the rows judged this pass that ``decide`` left for
        their ``p`` or the picker's switch, and the stored judgements in the
        question band (:meth:`_stored_questions`), never a row tried with no
        verdict, a declined row (never ``judged`` again) or one Sleep may
        not pick. Each one is decided by :func:`decide_question` against
        the open questions and the lane's room less the room the open
        questions hold (each the room a yes to it would take: the context's
        open questions and the ones this pass asks, so a yes to every one
        of them fits together), first on ``room`` (the room the picks left,
        unlocked), so a row that could not be asked about takes no lock and
        reads nothing, as the pick loop does. Before the first question the
        pass holds the context's pick lock and reads again that the context
        is private with the lane and the questions job on
        (:func:`pick_gate_reason`), then the bindings and the lane's size,
        and decides that row again on them, so a withdrawal (a privacy
        exit, a share key) that starts later waits for this run's commit
        and withdraws the questions too. Each question is a guarded ledger write in its own
        savepoint (``judged`` with the same verdict and text, the memory
        still pickable): state ``asked``, ``asked_at``, ``expires_at``
        (:data:`QUESTION_DAYS`), the delivery count reset, the answer
        columns cleared, ``applied_report_id`` the run (what a rollback
        matches), and one ``lane_ask`` action. A ledger-only write: the
        memory row is not locked (``lane_picks``' rule for the pass's
        ledger-only writes) and its type does not change.

        ``held``: the context's open questions (:func:`open_questions`);
        ``room``: the lane after the picks, holding their room.

        Returns the ``questions`` blob key: ``open`` after the pass and
        ``max_open``.
        """
        open_count = len(held)
        stored = self._stored_questions(ledger, pf.picker_on)
        seen = {c.memory_id for c in stored}
        pool = [*stored, *(c for c, _ in unpicked.values() if c.memory_id not in seen)]
        pool.sort(key=lambda c: (-question_value(c.p, c.used), str(c.memory_id)))
        gate: str | None = None
        filters: Sequence[frozenset[str]] = pf.filters
        for cand in pool:
            fresh = unpicked.get(cand.memory_id)
            if cand.decision_id is None or not question_band(cand.p, picker_on=pf.picker_on):
                # Not one to ask about: counted under the reason ``decide``
                # gave, with no lock taken and no state read for it.
                if fresh is not None:
                    reasons[fresh[1]] = reasons.get(fresh[1], 0) + 1
                continue
            outcome = gate or decide_question(
                cand, picker_on=pf.picker_on, filters=filters, room=room, open_count=open_count
            )
            if outcome == "ask" and gate is None:
                gate, filters, size = await self._pick_gate(
                    user_id, workspace_id, context_id, filters, pf.mark_authors, questions=True
                )
                if size is not None:
                    # The lane as committed now, beside the room the open
                    # questions hold.
                    room = Room(
                        size.rows,
                        size.chars,
                        pf.max_rows,
                        pf.max_chars,
                        room.held_rows,
                        room.held_chars,
                    )
                outcome = gate or decide_question(
                    cand,
                    picker_on=pf.picker_on,
                    filters=filters,
                    room=room,
                    open_count=open_count,
                )
            if outcome == "ask":
                if await self._ask(cand, user_id, context_id, reporter, report_id, now):
                    open_count += 1
                    counts["asked"] += 1
                    room.hold(cand.chars)
                    continue
                outcome = "changed_since_fetch"
            if fresh is None:
                continue  # a stored judgement: counted only when asked
            if outcome == "below_threshold":
                outcome = fresh[1]
            reasons[outcome] = reasons.get(outcome, 0) + 1
        return {"open": open_count, "max_open": MAX_OPEN_QUESTIONS}

    async def _ask(
        self,
        cand: Candidate,
        user_id: str,
        context_id: UUID,
        reporter: SleepReporter | None,
        report_id: UUID | None,
        now: datetime,
    ) -> bool:
        """One guarded question write in its own savepoint (see
        :meth:`_ask_questions`); ``False`` when the ledger row or the memory
        changed since the read."""
        from datetime import timedelta

        assert cand.decision_id is not None
        expires_at = now + timedelta(days=QUESTION_DAYS)
        async with self.db.begin_nested():
            written = await self.db.execute(
                update(SleepLaneDecision)
                .where(
                    SleepLaneDecision.id == cand.decision_id,
                    SleepLaneDecision.state == lane_picks.STATE_JUDGED,
                    SleepLaneDecision.prompt_version.is_not(None),
                    SleepLaneDecision.text_digest == cand.digest,
                    exists().where(
                        Memory.id == SleepLaneDecision.memory_id,
                        Memory.context_id == context_id,
                        Memory.type == cand.memory_type,
                        Memory.embedded_text_digest == cand.digest,
                        *lane_picks.pickable(user_id),
                    ),
                )
                .values(
                    state=lane_picks.STATE_ASKED,
                    asked_at=now,
                    expires_at=expires_at,
                    asked_count=0,
                    answer=None,
                    answered_at=None,
                    answered_by=None,
                    answered_via=None,
                    answered_client=None,
                    answered_agent_id=None,
                    answered_session_id=None,
                    applied_report_id=report_id,
                    updated_at=now,
                )
                .returning(SleepLaneDecision.id)
                .execution_options(synchronize_session=False)
            )
            if written.scalar_one_or_none() is None:
                return False
            if reporter is not None and report_id is not None:
                await reporter.add_action(
                    report_id=report_id,
                    phase=PHASE,
                    action_type=ACTION_ASK,
                    memory_id=cand.memory_id,
                    details={
                        "decision_id": str(cand.decision_id),
                        "p": cand.p,
                        "reason": cand.reason,
                        "expires_at": to_utc_iso(expires_at),
                    },
                )
        return True

    @staticmethod
    def _lane_blob(
        pf: Preflight,
        before: LaneSize | None,
        room: Room,
        evicted: Sequence[Eviction],
        picked: int,
    ) -> dict[str, Any] | None:
        """The lane's size after the pass and before it (``*_before``, read
        at the start of the phase), or ``None`` when the pass did not measure
        it (the lane is not ready). The numbers ``memory_counts.lane_size``
        would read after the pass: an evicted row that stays validly marked
        moves from the fact arm to the marked arm (``rows`` and ``chars``
        unchanged)."""
        if not pf.measured or before is None:
            return None
        left_fact = sum(1 for e in evicted if e.row.counted)
        to_marked = sum(1 for e in evicted if e.row.counted and e.row.stays_marked)
        return {
            "rows": room.rows,
            "chars": room.chars,
            "fact_rows": before.fact_rows - left_fact + picked,
            "rows_before": before.rows,
            "chars_before": before.chars,
            "fact_rows_before": before.fact_rows,
            "marked_rows": (
                before.marked_rows + to_marked if before.marked_rows is not None else None
            ),
            "max_rows": pf.max_rows,
            "max_chars": pf.max_chars,
        }

    # ------------------------------------------------------------------ reads

    async def _ledger_rows(
        self, user_id: str, context_id: UUID, mark_authors: list[str] | None
    ) -> list[LedgerRow]:
        from services.memory_counts import marked_arm

        d = SleepLaneDecision
        offered = [Memory.context_id == context_id, *lane_picks.pickable(user_id)]
        stays_marked: Any = false()
        if mark_authors is not None:
            # As in ``_candidate_conditions``: the lane delivers a validly
            # marked row already.
            offered.append(~_validly_marked())
            stays_marked = marked_arm(mark_authors, d.prior_type)
        result = await self.db.execute(
            select(
                d.id,
                d.memory_id,
                d.state,
                d.p,
                d.reason,
                d.text_digest,
                d.prior_type,
                d.answered_via,
                d.expires_at,
                d.prompt_version,
                Memory.type,
                Memory.version,
                Memory.embedded_text_digest,
                Memory.deleted_at,
                func.length(func.coalesce(Memory.summary, "")).label("summary_len"),
                func.length(func.coalesce(Memory.content, "")).label("content_len"),
                (Memory.access_count + Memory.reference_count).label("used"),
                Memory.last_delivered_at,
                and_(
                    Memory.embedding_suppressed_at.is_(None),
                    ~lane_picks.hidden_by_supersedes(Memory),
                ).label("lane_visible"),
                and_(*offered).label("pickable"),
                stays_marked.label("stays_marked"),
                Memory.embedding_status.in_(lane_picks.AWAITING_EMBEDDING).label("reembedding"),
            )
            .join(Memory, Memory.id == d.memory_id)
            .where(d.context_id == context_id, Memory.user_id == user_id)
            .order_by(Memory.id)
        )
        rows = result.all()
        typed = await lane_picks.typed_by_person(
            self.db,
            [
                r.memory_id
                for r in rows
                if r.type == USER_FACTS_TYPE
                and (
                    r.state == lane_picks.STATE_PICKED
                    or (
                        r.state == lane_picks.STATE_CONFIRMED
                        and r.answered_via in lane_picks.RELAYED_CHANNELS
                    )
                )
            ],
        )
        return [
            LedgerRow(
                decision_id=r.id,
                memory_id=r.memory_id,
                state=r.state,
                p=float(r.p),
                reason=r.reason,
                text_digest=r.text_digest,
                prior_type=r.prior_type,
                answered_via=r.answered_via,
                expires_at=r.expires_at,
                memory_type=r.type,
                memory_version=int(r.version),
                memory_digest=r.embedded_text_digest,
                memory_live=r.deleted_at is None,
                chars=row_chars(r.summary_len, r.content_len),
                used=int(r.used or 0),
                last_delivered_at=r.last_delivered_at,
                lane_visible=bool(r.lane_visible),
                person_typed=r.memory_id in typed,
                pickable=bool(r.pickable),
                stays_marked=bool(r.stays_marked),
                verdict=r.prompt_version is not None,
                reembedding=bool(r.reembedding),
            )
            for r in rows
        ]

    def _stored_judgements(self, ledger: Sequence[LedgerRow]) -> list[Candidate]:
        """Stored ``judged`` rows whose text is the one judged and whose row
        Sleep may pick now (``lane_picks.pickable``, the condition of the
        candidate fetch and of the guarded UPDATE, and not validly marked
        while the lane reads marks, as the candidate fetch): decided again, no
        model call. A row that became pinned, superseded, a guardrail and so on
        since its judgement is not offered, so it never takes a slot its
        guarded write would refuse, pass after pass."""
        return [
            Candidate(
                memory_id=r.memory_id,
                memory_type=r.memory_type,
                version=r.memory_version,
                digest=r.text_digest,
                chars=r.chars,
                p=r.p,
                reason=r.reason,
                decision_id=r.decision_id,
            )
            for r in ledger
            if r.state == lane_picks.STATE_JUDGED
            and r.pickable
            and r.memory_digest == r.text_digest
            and r.p >= LANE_PICK_P
        ]

    def _stored_questions(self, ledger: Sequence[LedgerRow], picker_on: bool) -> list[Candidate]:
        """Stored ``judged`` rows to ask about (#3245 job 2): a verdict (never a
        row tried with no verdict) in the question band
        (:func:`question_band`), the text the one judged, and a row Sleep may
        pick now (the same rule as :meth:`_stored_judgements`). Decided again
        with no model call."""
        return [
            Candidate(
                memory_id=r.memory_id,
                memory_type=r.memory_type,
                version=r.memory_version,
                digest=r.text_digest,
                chars=r.chars,
                p=r.p,
                reason=r.reason,
                decision_id=r.decision_id,
                used=r.used,
            )
            for r in ledger
            if r.state == lane_picks.STATE_JUDGED
            and r.verdict
            and r.pickable
            and r.memory_digest == r.text_digest
            and question_band(r.p, picker_on=picker_on)
        ]

    async def _candidates(
        self,
        user_id: str,
        workspace_id: UUID,
        context_id: UUID,
        mark_authors: list[str] | None,
        *,
        limit: int,
    ) -> list[Candidate]:
        if limit <= 0:
            return []
        # A row tried before with no verdict (same text) comes first, the
        # longest-waiting first, and is sent alone (:func:`plan_calls`): it
        # ends with a verdict, or one of failing alone, so it cannot keep
        # the head of the queue run after run, and never fails a batch of
        # untried rows. Aliased: the candidate conditions' EXISTS reads the
        # ledger too.
        tried_row = aliased(SleepLaneDecision)
        tried = and_(_no_verdict(tried_row), tried_row.text_digest == Memory.embedded_text_digest)
        rows = await self.db.execute(
            select(
                Memory.id,
                Memory.type,
                Memory.version,
                Memory.embedded_text_digest,
                func.length(func.coalesce(Memory.summary, "")).label("summary_len"),
                func.length(func.coalesce(Memory.content, "")).label("content_len"),
                case((tried, True), else_=False).label("tried"),
                (Memory.access_count + Memory.reference_count).label("used"),
            )
            .outerjoin(tried_row, tried_row.memory_id == Memory.id)
            .where(*_candidate_conditions(user_id, workspace_id, context_id, mark_authors))
            .order_by(
                case((tried, 0), else_=1),
                case((tried, tried_row.judged_at)).asc().nulls_first(),
                (Memory.access_count + Memory.reference_count).desc(),
                Memory.created_at.asc(),
                Memory.id.asc(),
            )
            .limit(limit)
        )
        return [
            Candidate(
                memory_id=r.id,
                memory_type=r.type,
                version=int(r.version),
                digest=r.embedded_text_digest,
                chars=row_chars(r.summary_len, r.content_len),
                p=0.0,
                reason="unclear",
                tried=bool(r.tried),
                used=int(r.used or 0),
            )
            for r in rows.all()
        ]

    async def _marked_count(self, user_id: str, workspace_id: UUID, context_id: UUID) -> int:
        conditions = _candidate_conditions(user_id, workspace_id, context_id, None)
        return int(
            await self.db.scalar(
                select(func.count()).select_from(Memory).where(*conditions, _validly_marked())
            )
            or 0
        )

    # ------------------------------------------------------------------ judge

    async def _judge(
        self,
        batch: list[Candidate],
        texts: dict[UUID, tuple[str, str]],
        user_id: str,
        context_id: str,
        workspace_id: str,
        budget: SleepBudget,
        config: NeuralMemoryConfig,
    ) -> dict[UUID, tuple[float, str]]:
        """One model call for ``batch`` (its ``texts``, :meth:`_texts`):
        ``memory_id -> (p, reason)``."""
        prompt, label_to_id = build_prompt(batch, texts)
        try:
            resp = await self.llm_service.complete_json(
                user_id=user_id,
                prompt=prompt,
                system_prompt=LANE_SELECT_SYSTEM,
                context_id=context_id,
                workspace_id=workspace_id,
                model=config.sleep_llm_model,
                provider=config.sleep_llm_provider,
                platform_only=judge_platform_only(config),
            )
            budget.consume(llm_calls=1)
            self._tokens_used += resp.total_tokens
            self._llm_breakdown = accumulate_llm_response(self._llm_breakdown, resp)
        except Exception as e:
            self._llm_failures += 1
            if not _answered(e):
                self._unanswered_calls += 1
            logger.warning("lane_select_llm_failed", error_type=type(e).__name__)
            if (usage := billed_usage(e)) is not None:
                budget.consume(llm_calls=1)
                self._tokens_used += usage.total_tokens
                self._llm_breakdown = accumulate_llm_response(
                    self._llm_breakdown, usage, count_call=False
                )
            return {}
        return parse_judgements(resp.parsed, label_to_id)

    async def _texts(
        self, batch: Sequence[Candidate], user_id: str, workspace_id: UUID, context_id: UUID
    ) -> dict[UUID, tuple[str, str]]:
        """The text the model is sent for each row of ``batch`` that is still
        in the context and pickable now (``lane_picks.pickable``): a row
        forgotten, moved or pinned since the candidate fetch is left out."""
        rows = await self.db.execute(
            select(
                Memory.id,
                func.substr(Memory.summary, 1, SUMMARY_CHARS).label("summary"),
                func.substr(Memory.content, 1, CONTENT_HEAD_CHARS).label("content"),
            ).where(
                Memory.id.in_([c.memory_id for c in batch]),
                Memory.workspace_id == workspace_id,
                Memory.context_id == context_id,
                *lane_picks.pickable(user_id),
            )
        )
        return {r.id: (r.summary or "", r.content or "") for r in rows.all()}

    # ------------------------------------------------------------------ write

    async def _write_ledger(self, plan: Plan, read_states: dict[UUID, str]) -> None:
        """The ledger-only changes of the plan, each only while the row is
        still in the state it was planned on (a withdrawal or an answer that
        committed since the read stands), and a person's retype only while
        the memory is still typed as the read saw it: an edit or a session
        rollback that changed the type while the judge calls ran holds no
        lock this pass would wait on, and its type stands."""
        for decision_id, (state, via) in plan.ledger.items():
            memory_is_fact: bool | None = None
            if state == lane_picks.STATE_DECLINED:
                memory_is_fact = False
            elif state == lane_picks.STATE_CONFIRMED and via == "edit":
                memory_is_fact = True
            async with self.db.begin_nested():
                await lane_picks.mark(
                    self.db,
                    [decision_id],
                    state,
                    answered_via=via,
                    only_from=(read_states[decision_id],),
                    memory_is_fact=memory_is_fact,
                )

    async def _evict(
        self,
        eviction: Eviction,
        user_id: str,
        context_id: UUID,
        reporter: SleepReporter | None,
        report_id: UUID | None,
    ) -> bool:
        row = eviction.row
        if not row.prior_type:
            return False
        try:
            async with self.db.begin_nested():
                restored = await self._evict_row(eviction, user_id, reporter, report_id)
        except _StaleLedgerError:
            return False
        if restored is None:
            return False
        if row.memory_live:
            self._retyped(row.memory_id, context_id, restored.version, row.prior_type)
        return True

    async def _evict_row(
        self,
        eviction: Eviction,
        user_id: str,
        reporter: SleepReporter | None,
        report_id: UUID | None,
    ) -> lane_picks.PutBack | None:
        """The guarded writes of one eviction, inside its savepoint.

        Raises:
            _StaleLedgerError: the ledger row left the state it was planned on
                (the savepoint takes the type change back).
        """
        row = eviction.row
        assert row.prior_type is not None
        restored = await lane_picks.put_back(
            self.db,
            memory_id=row.memory_id,
            prior_type=row.prior_type,
            user_id=user_id,
            version=row.memory_version,
            report_id=report_id,
            # Only ``not_private`` plans a forgotten row (no vector to patch).
            include_deleted=not row.memory_live,
        )
        if restored is None:
            return None
        if not await lane_picks.mark(
            self.db, [row.decision_id], eviction.state, only_from=(row.state,)
        ):
            raise _StaleLedgerError
        if reporter is not None and report_id is not None:
            await reporter.add_action(
                report_id=report_id,
                phase=PHASE,
                action_type=ACTION_EVICT,
                memory_id=row.memory_id,
                details={
                    "decision_id": str(row.decision_id),
                    "restored_type": row.prior_type,
                    "cause": eviction.cause,
                    "version_from": row.memory_version,
                    "version_to": restored.version,
                },
            )
        return restored

    async def _pick_gate(
        self,
        user_id: str,
        workspace_id: UUID,
        context_id: UUID,
        filters: Sequence[frozenset[str]],
        mark_authors: list[str] | None,
        *,
        questions: bool = False,
    ) -> tuple[str, Sequence[frozenset[str]], LaneSize | None]:
        """``""`` when this pass may write picks, else the reason it may not;
        the bindings' type filters the picks are decided on; and the lane's
        size (``memory_counts.lane_size``) read now, ``None`` when no pick
        may be written.

        Holds the context's pick lock (until the run commits), then reads the
        context's state (:func:`pick_gate_reason`), the bindings' type
        filters and the lane's size again: a privacy change, a switch turned
        off or a binding (``lane_picks.withdraw_binding_conflicts``) that
        committed while the judge calls ran is seen here, and one that
        starts later waits for this run's commit and withdraws its picks;
        rows stored in the lane meanwhile count against the caps.
        ``questions``: the gate of the pass's questions (the questions switch
        instead of the picker's, :func:`pick_gate_reason`).
        """
        if not await lane_picks.hold_pick_writes(self.db, context_id):
            return REASON_LOCK_BUSY, filters, None
        reason = await pick_gate_reason(
            self.db, user_id=user_id, context_id=context_id, questions=questions
        )
        if reason:
            return reason, filters, None
        size = await _lane_size_now(
            self.db,
            user_id=user_id,
            workspace_id=workspace_id,
            context_id=context_id,
            mark_authors=mark_authors,
        )
        return "", await lane_picks.binding_type_filters(self.db, context_id), size

    async def _upsert_judgements(
        self,
        judged: Sequence[Candidate],
        workspace_id: UUID,
        context_id: UUID,
        config: NeuralMemoryConfig,
        report_id: UUID | None,
        now: datetime,
        reasons: dict[str, int],
        gone: set[UUID],
        *,
        verdict: bool = True,
    ) -> dict[UUID, UUID]:
        """One ledger row per judged memory, whatever the outcome.

        ``verdict=False``: the rows were tried with no verdict (the call
        raised or gave no valid answer for them): ``judged`` with ``p`` 0,
        ``unclear`` and no model or prompt version (:func:`_no_verdict`).

        A memory (or the context) hard-deleted while the judge calls ran
        makes its INSERT fail on the foreign key: that savepoint is rolled
        back, the memory is skipped, added to ``gone`` and counted under
        :data:`REASON_MEMORY_GONE` (only there: the pick loop skips it), and
        the pass goes on.
        """
        from sqlalchemy.exc import IntegrityError

        from utils.db_helpers import is_foreign_key_violation

        out: dict[UUID, UUID] = {}
        for cand in judged:
            values = {
                "text_digest": cand.digest,
                "p": cand.p if verdict else 0.0,
                "reason": cand.reason if verdict else "unclear",
                "judged_at": now,
                "judged_report_id": report_id,
                "judge_model": (config.sleep_llm_model or None) if verdict else None,
                "prompt_version": LANE_PROMPT_VERSION if verdict else None,
                "state": lane_picks.STATE_JUDGED,
                "prior_type": None,
                "applied_at": None,
                "applied_report_id": None,
                "updated_at": now,
            }
            stmt = pg_insert(SleepLaneDecision).values(
                memory_id=cand.memory_id,
                workspace_id=workspace_id,
                context_id=context_id,
                **values,
            )
            stmt = stmt.on_conflict_do_update(
                index_elements=[SleepLaneDecision.memory_id],
                set_=values,
                # A row decided since the fetch (picked, asked, declined) is kept.
                where=SleepLaneDecision.state.in_(
                    (lane_picks.STATE_JUDGED, lane_picks.STATE_EXPIRED, lane_picks.STATE_WITHDRAWN)
                ),
            ).returning(SleepLaneDecision.id)
            try:
                async with self.db.begin_nested():
                    decision_id = (await self.db.execute(stmt)).scalar_one_or_none()
            except IntegrityError as exc:
                if not is_foreign_key_violation(exc):
                    raise
                reasons[REASON_MEMORY_GONE] = reasons.get(REASON_MEMORY_GONE, 0) + 1
                gone.add(cand.memory_id)
                continue
            if decision_id is not None:
                out[cand.memory_id] = decision_id
        return out

    async def _pick(
        self,
        cand: Candidate,
        user_id: str,
        context_id: UUID,
        reporter: SleepReporter | None,
        report_id: UUID | None,
        now: datetime,
    ) -> bool:
        if cand.decision_id is None:
            return False
        try:
            async with self.db.begin_nested():
                version = await self._pick_row(cand, user_id, reporter, report_id, now)
        except _StaleLedgerError:
            return False
        if version is None:
            return False
        self._retyped(cand.memory_id, context_id, version, USER_FACTS_TYPE)
        return True

    async def _pick_row(
        self,
        cand: Candidate,
        user_id: str,
        reporter: SleepReporter | None,
        report_id: UUID | None,
        now: datetime,
    ) -> int | None:
        """The guarded writes of one pick, inside its savepoint.

        Raises:
            _StaleLedgerError: the ledger row is no longer ``judged`` (the
                savepoint takes the retype back).
        """
        assert cand.decision_id is not None
        version = await lane_picks.pick(
            self.db,
            memory_id=cand.memory_id,
            user_id=user_id,
            version=cand.version,
            old_type=cand.memory_type,
            digest=cand.digest,
            report_id=report_id,
        )
        if version is None:
            return None
        written = await self.db.execute(
            update(SleepLaneDecision)
            .where(
                SleepLaneDecision.id == cand.decision_id,
                SleepLaneDecision.state == lane_picks.STATE_JUDGED,
            )
            .values(
                state=lane_picks.STATE_PICKED,
                prior_type=cand.memory_type,
                applied_at=now,
                applied_report_id=report_id,
                updated_at=now,
            )
            .returning(SleepLaneDecision.id)
            .execution_options(synchronize_session=False)
        )
        if written.scalar_one_or_none() is None:
            raise _StaleLedgerError
        if reporter is not None and report_id is not None:
            await reporter.add_action(
                report_id=report_id,
                phase=PHASE,
                action_type=ACTION_PICK,
                memory_id=cand.memory_id,
                details={
                    "decision_id": str(cand.decision_id),
                    "old_type": cand.memory_type,
                    "new_type": USER_FACTS_TYPE,
                    "p": cand.p,
                    "reason": cand.reason,
                    "chars": cand.chars,
                    "version_from": cand.version,
                    "version_to": version,
                },
            )
        return version

    def _retyped(self, memory_id: UUID, context_id: UUID, version: int, new_type: str) -> None:
        """Queue the vector payload's ``type`` for the patch after the run's
        commit (``SleepOrchestrator.sync_committed_payloads``).

        Not patched here: the phase, or the run, may still roll back, and a
        payload patched before that would say a type Postgres does not hold.
        The orchestrator takes the queue only from a phase whose savepoint
        held. Until the patch the payload says the old type; the lane reads
        the type from Postgres (``user_facts_lane.row_in_lane``). The
        durable repair is the embedding re-queue the retype wrote with it
        (``lane_picks.pick`` / ``put_back``): a patch that never runs (the
        process stopped after the commit) is made up by the embedding sweep.
        """
        self.pending_type_syncs.append(
            lane_picks.TypeSync(memory_id, context_id, version, new_type)
        )


def _shuffle_seed(ids: Iterable[UUID]) -> int:
    joined = ",".join(sorted(str(i) for i in ids))
    return int.from_bytes(hashlib.sha256(joined.encode()).digest()[:8], "big")


def build_prompt(
    batch: Sequence[Candidate], texts: dict[UUID, tuple[str, str]]
) -> tuple[str, dict[str, UUID]]:
    """The user prompt for one batch and its label map.

    Letter labels, shuffled with a seed from the sorted ids (the same batch
    gives the same prompt); the summary and the head of the content, each
    between the untrusted-content markers. Nothing else of the row is sent.
    """
    labels = list(string.ascii_uppercase[: len(batch)])
    items = list(zip(labels, batch, strict=True))
    # Positional-bias mitigation, deterministic per batch; not a security use.
    random.Random(_shuffle_seed(c.memory_id for c in batch)).shuffle(items)  # noqa: S311
    lines = []
    for label, cand in items:
        summary, content = texts.get(cand.memory_id, ("", ""))
        lines.append(
            f"[{label}]\n    summary:\n{wrap_untrusted_content(summary, max_chars=SUMMARY_CHARS)}\n"
            f"    content:\n{wrap_untrusted_content(content, max_chars=CONTENT_HEAD_CHARS)}"
        )
    return LANE_SELECT_USER.format(memories="\n".join(lines)), {
        label: cand.memory_id for label, cand in items
    }


def parse_judgements(parsed: Any, label_to_id: dict[str, UUID]) -> dict[UUID, tuple[float, str]]:
    """``memory_id -> (p, reason)`` from the model's answer.

    A label that is not a string of the batch, a repeated label or a ``p``
    that is not a number in [0, 1] is dropped; a reason that is not a known
    code (a list or an object included) is stored as ``unclear``. Never
    raises on the model's answer: a memory's text can steer its shape.
    """
    out: dict[UUID, tuple[float, str]] = {}
    items = parsed.get("judgements", []) if isinstance(parsed, dict) else []
    if not isinstance(items, list):
        return out
    for item in items:
        if not isinstance(item, dict):
            continue
        label, p, reason = item.get("label"), item.get("p"), item.get("reason")
        if not isinstance(label, str) or label not in label_to_id or label_to_id[label] in out:
            continue
        if isinstance(p, bool) or not isinstance(p, (int, float)) or not 0.0 <= p <= 1.0:
            continue
        code = reason if isinstance(reason, str) and reason in _REASONS else "unclear"
        out[label_to_id[label]] = (float(p), code)
    return out
