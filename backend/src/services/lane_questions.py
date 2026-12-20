"""Sleep's questions about the user facts lane: reading and answering (#3245, job 2).

The experimental ``lane_select`` phase (``services.sleep.lane_select``, step
E.5) turns a row it is unsure about into an open question: a ledger row of
``sleep_lane_decisions`` in state ``asked``. This module is everything that
reads or answers one, shared by the MCP tool ``lane_questions``, its REST
twins (``api.routes.context_lane``) and the ``bootstrap`` block
(``mcp_server.tools._questions``):

* :func:`read_open`: the answerable questions about the caller's own
  memories in one context, most valuable first;
* :func:`read_for_bootstrap` / :func:`claim_deliveries`: at most
  :data:`BOOTSTRAP_QUESTIONS` per person per :data:`DELIVERY_WINDOW_HOURS`
  across contexts, each question delivered at most :data:`MAX_DELIVERIES`
  times;
* :func:`answer`: a person's yes or no.

The ledger holds no memory text and no question text. A question is rendered
when read: a fixed sentence in the person's language (:data:`QUESTION_TEXT`)
and the head of the memory's own summary (``about``), never model-written
text.

An answer needs the person's own credential (the caller checks it) and is
taken only for the caller's own memories, only with ``confirmed_by_user``.
For each answer, in memory-id order, the memory row and then its ledger row
are locked ``NOWAIT`` (``lane_picks``' lock order; a row a Sleep run holds
answers ``busy`` at once), each answer in a savepoint of its own. Every
other lock wait of the answers (the retype's write, the related-index rows
it deletes) is bounded by ``lane_picks.LANE_LOCK_TIMEOUT`` and answers
``busy`` past it, that answer rolled back, the next one going on:

* either answer: only while the context is still private to the caller
  with the lane and the questions job on and the caller can write there
  (the context's pick lock held, without waiting, and the state read again,
  ``lane_select.pick_gate_reason``; ``not_open`` while the job is off,
  ``not_private`` / ``not_writable`` otherwise), and while it is not
  feed-managed (``sync_managed_guard.assert_context_mutable``, the fence of
  every ordinary writer: ``not_writable``; the questions of such a context
  are not listed, delivered or counted either). A yes holds the pick lock
  exclusively (``busy`` while a pass's picks or another yes hold it), so
  two writers never fill the same room; a no holds it shared;
* no: ledger state ``declined`` and the answer columns (never asked or
  picked again);
* yes: only while no binding's type filter answers
  differently for the row's type and for ``fact``, and the row fits the
  lane's caps as the lane reads them now (``no_room`` otherwise; the
  question stays open), and while the memory is embedded (``busy`` while it
  waits for a re-embed, ``lane_picks.awaits_embedding``; the question stays
  open; a ``failed`` embedding is ``not_open``, the next pass withdraws the
  question): the guarded retype ``lane_picks.pick`` and the
  ledger row ``confirmed`` with who, when, the channel and, over MCP, the
  agent and the session. A yes given in the web UI (``answered_via``
  ``web``) is firm: the revision is the person's (writer ``api``, their
  id). A yes relayed over MCP or an API credential stays Sleep-managed
  (``lane_picks.sleep_managed``): the revision is Sleep's (writer
  ``sleep``), Sleep may evict it over a cap, a privacy exit withdraws it
  and the revert route takes it back with ``include_relayed``.

The vector payloads of the rows a yes retyped are patched after the commit,
by the caller, after its own bounded section (:func:`sync_answer_payloads`,
best effort); the retype also re-queued them for embedding, which repairs a
patch that did not run.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import Float, and_, cast, exists, func, select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from models.memory import REVISION_WRITER_API, Memory
from models.sleep import SleepLaneDecision
from services import lane_picks
from utils.datetime import to_utc_iso, utcnow
from utils.logger import get_logger
from utils.user_facts_arm import USER_FACTS_TYPE

logger = get_logger(__name__)

# How many questions one listing returns (the open cap of a context).
LIST_LIMIT = 10
# The bootstrap block: at most this many questions per person per window,
# across contexts, and each question at most this many times.
BOOTSTRAP_QUESTIONS = 3
DELIVERY_WINDOW_HOURS = 12
MAX_DELIVERIES = 3
# The head of the memory's summary a question carries.
ABOUT_CHARS = 160
# Answers one call takes.
MAX_ANSWERS = 10

ANSWER_YES = "yes"
ANSWER_NO = "no"
ANSWERS: tuple[str, ...] = (ANSWER_YES, ANSWER_NO)

# Where an answer came from (``sleep_lane_decisions.answered_via``).
VIA_MCP = "mcp"
VIA_REST = "rest"
VIA_WEB = "web"

# Per-answer outcomes.
RECORDED = "recorded"
UNCONFIRMED = "unconfirmed"
NOT_OPEN = "not_open"
NO_ROOM = "no_room"
BUSY = "busy"
FAILED = "failed"
BINDING_TYPE_FILTER = "binding_type_filter"
NOT_PRIVATE = "not_private"
NOT_WRITABLE = "not_writable"

# The fixed question, per UI language (``users.locale``); English otherwise.
QUESTION_TEXT: dict[str, str] = {
    "en": "Is this a lasting fact about you that should always be kept in mind?",
    "ja": "これは、いつも覚えておくべきあなた自身についての事実ですか?",
}


def question_text(locale: str | None) -> str:
    """The fixed question in ``locale`` (English for any other value)."""
    return QUESTION_TEXT.get(locale or "", QUESTION_TEXT["en"])


def _value() -> Any:
    """SQL twin of ``lane_select.question_value``: the row's use times how
    unsure its judgement is."""
    p = cast(SleepLaneDecision.p, Float)
    return (1 + Memory.access_count + Memory.reference_count) * func.greatest(
        1 - func.abs(2 * p - 1), 0.2
    )


def _job_on(user_id: str) -> Any:
    """The context of the ledger row is the caller's, private to them with no
    live share key (``turn_store.turn_restore_allowed_clause``), with the
    lane and the questions job on, and not feed-managed (:func:`_unmanaged`)."""
    from models.auth import Context
    from models.config import ContextSearchConfig
    from services.turn_store import turn_restore_allowed_clause

    return and_(
        _unmanaged(),
        exists().where(
            Context.id == SleepLaneDecision.context_id,
            Context.created_by == user_id,
            Context.deleted_at.is_(None),
        ),
        exists().where(
            ContextSearchConfig.context_id == SleepLaneDecision.context_id,
            ContextSearchConfig.user_facts_lane.is_(True),
            ContextSearchConfig.sleep_lane_questions.is_(True),
        ),
        turn_restore_allowed_clause(SleepLaneDecision.context_id),
    )


def _unmanaged() -> Any:
    """The context of the ledger row is not feed-managed
    (``sync_managed_guard.mutable_context_clause``): in a ``feed`` or
    ``stopping`` context every ordinary writer is refused and an answer is
    ``not_writable`` (:func:`_job_gate`), so its questions are not listed,
    delivered or counted either. Nothing withdraws them there (Sleep does
    not run in a managed context): they are listed again if the context
    goes back to ``manual``, while they have not expired."""
    from services.sync_managed_guard import mutable_context_clause

    return mutable_context_clause(SleepLaneDecision.context_id)


def answerable(user_id: str, now: datetime) -> list[Any]:
    """The conditions on a ledger row (joined to its memory) for its question
    to be answerable: open and not past its expiry, the memory the caller's
    own, in the ledger row's context, Sleep may still pick it
    (``lane_picks.pickable``: live, embedded, not ``fact`` and so on) and its
    text is the one judged."""
    return [
        SleepLaneDecision.state == lane_picks.STATE_ASKED,
        SleepLaneDecision.expires_at > now,
        Memory.id == SleepLaneDecision.memory_id,
        Memory.context_id == SleepLaneDecision.context_id,
        Memory.embedded_text_digest == SleepLaneDecision.text_digest,
        *lane_picks.pickable(user_id),
    ]


@dataclass(frozen=True)
class Question:
    """One open question, rendered for the reader."""

    decision_id: UUID
    memory_id: UUID
    context_id: UUID
    question: str
    about: str
    asked_at: datetime | None
    expires_at: datetime | None

    def item(self, *, with_asked_at: bool = True) -> dict[str, Any]:
        """The reply item (no ids but the memory's), its times to the whole
        second. ``with_asked_at=False`` (``bootstrap``'s item, which must fit
        an eighth of the session start's budget) leaves ``asked_at`` out."""
        item: dict[str, Any] = {
            "memory_id": str(self.memory_id),
            "question": self.question,
            "about": self.about,
        }
        if with_asked_at:
            item["asked_at"] = _to_second(self.asked_at)
        item["expires_at"] = _to_second(self.expires_at)
        return item


def _to_second(at: datetime | None) -> str | None:
    """``to_utc_iso`` to the whole second (a stored time carries microseconds)."""
    return to_utc_iso(at.replace(microsecond=0) if at is not None else None)


def _select_questions(user_id: str) -> Any:
    from models.auth import User

    return (
        select(
            SleepLaneDecision.id,
            SleepLaneDecision.memory_id,
            SleepLaneDecision.context_id,
            SleepLaneDecision.asked_at,
            SleepLaneDecision.expires_at,
            func.substr(func.coalesce(Memory.summary, ""), 1, ABOUT_CHARS).label("about"),
            select(User.locale).where(User.user_id == user_id).scalar_subquery().label("locale"),
        )
        .select_from(SleepLaneDecision)
        .join(Memory, Memory.id == SleepLaneDecision.memory_id)
        .order_by(
            _value().desc(),
            SleepLaneDecision.asked_at.asc(),
            SleepLaneDecision.id.asc(),
        )
    )


def _questions(rows: Sequence[Any]) -> list[Question]:
    return [
        Question(
            decision_id=r.id,
            memory_id=r.memory_id,
            context_id=r.context_id,
            question=question_text(r.locale),
            about=r.about or "",
            asked_at=r.asked_at,
            expires_at=r.expires_at,
        )
        for r in rows
    ]


async def read_open(
    db: AsyncSession, *, user_id: str, context_id: UUID, limit: int = LIST_LIMIT
) -> list[Question]:
    """The answerable questions about ``user_id``'s own memories in
    ``context_id`` (:func:`answerable`), most valuable first, while the
    context is the caller's private one with the lane and the questions job
    on. Nothing (and no statement) while the deployment switch is off. One
    statement; read only."""
    from services.sleep_jobs_policy import jobs_enabled

    if not jobs_enabled():
        return []
    now = utcnow()
    rows = await db.execute(
        _select_questions(user_id)
        .where(
            SleepLaneDecision.context_id == context_id,
            *answerable(user_id, now),
            _job_on(user_id),
        )
        .limit(limit)
    )
    return _questions(rows.all())


def _recently_delivered(user_id: str, cutoff: datetime) -> Any:
    """Whether a question about any of ``user_id``'s memories, in any
    context, was delivered after ``cutoff`` (the partial index on
    ``last_asked_at``)."""
    recent = SleepLaneDecision.__table__.alias("recent")
    return exists().where(
        recent.c.last_asked_at > cutoff,
        exists().where(Memory.id == recent.c.memory_id, Memory.user_id == user_id),
    )


async def read_for_bootstrap(db: AsyncSession, *, user_id: str, context_id: UUID) -> list[Question]:
    """The questions a ``bootstrap`` of ``context_id`` may deliver: answerable
    questions about the caller's own memories there (as :func:`read_open`),
    delivered fewer than :data:`MAX_DELIVERIES` times, at most
    :data:`BOOTSTRAP_QUESTIONS`, and none at all when a question about any
    of the caller's memories, in any context, was delivered in the last
    :data:`DELIVERY_WINDOW_HOURS`. One statement; read only (the caller
    bounds its time and fails open)."""
    now = utcnow()
    cutoff = now - timedelta(hours=DELIVERY_WINDOW_HOURS)
    rows = await db.execute(
        _select_questions(user_id)
        .where(
            SleepLaneDecision.context_id == context_id,
            *answerable(user_id, now),
            SleepLaneDecision.asked_count < MAX_DELIVERIES,
            _job_on(user_id),
            ~_recently_delivered(user_id, cutoff),
        )
        .limit(BOOTSTRAP_QUESTIONS)
    )
    return _questions(rows.all())


# The per-person lock of a delivery claim: two bootstraps of one person (in
# two contexts) claim one after the other, so the window check sees the
# first one's claim.
_CLAIM_LOCK_SQL = text("SELECT pg_try_advisory_xact_lock(hashtextextended(:key, 0))")
# The claim's bound, as the service notices' claim
# (``mcp_notice_service.claim_notice_deliveries``): set first in its
# transaction, so a session start never waits long on the database.
_CLAIM_LOCK_TIMEOUT_SQL = text("SET LOCAL lock_timeout = '1s'")
_CLAIM_STATEMENT_TIMEOUT_SQL = text("SET LOCAL statement_timeout = '2s'")


async def claim_deliveries(
    db: AsyncSession, *, user_id: str, decision_ids: Sequence[UUID]
) -> set[UUID]:
    """Stamp the delivery of the given questions; the ids stamped.

    Bounded first (``lock_timeout`` 1 s, ``statement_timeout`` 2 s for the
    transaction), then takes the person's claim lock without waiting
    (another bootstrap of the person claiming: nothing is stamped), then one
    ``UPDATE``: ``asked_count + 1`` and ``last_asked_at = now`` for each id
    that is still open, delivered fewer than :data:`MAX_DELIVERIES` times,
    about the caller's memory, while no question of the caller was
    delivered in the last :data:`DELIVERY_WINDOW_HOURS` (read after the
    lock: a claim committed since is seen). A ledger row another
    transaction holds (a pass, a rollback, an answer, a withdrawal) is
    skipped, never waited for (``SKIP LOCKED``): it is not stamped, and the
    caller does not place it. A ledger-only writer: it locks no memory row.
    Commits. The caller places only the ids returned.
    """
    if not decision_ids:
        return set()
    await db.execute(_CLAIM_LOCK_TIMEOUT_SQL)
    await db.execute(_CLAIM_STATEMENT_TIMEOUT_SQL)
    key = f"lane_questions:{user_id}"
    if not (await db.execute(_CLAIM_LOCK_SQL, {"key": key})).scalar():
        await db.rollback()
        return set()
    now = utcnow()
    cutoff = now - timedelta(hours=DELIVERY_WINDOW_HOURS)
    free = (
        select(SleepLaneDecision.id)
        .where(SleepLaneDecision.id.in_(list(decision_ids)))
        .with_for_update(skip_locked=True)
    )
    won = (
        (
            await db.execute(
                update(SleepLaneDecision)
                .where(
                    SleepLaneDecision.id.in_(free),
                    SleepLaneDecision.state == lane_picks.STATE_ASKED,
                    SleepLaneDecision.expires_at > now,
                    SleepLaneDecision.asked_count < MAX_DELIVERIES,
                    exists().where(
                        Memory.id == SleepLaneDecision.memory_id, Memory.user_id == user_id
                    ),
                    ~_recently_delivered(user_id, cutoff),
                )
                .values(asked_count=SleepLaneDecision.asked_count + 1, last_asked_at=now)
                .returning(SleepLaneDecision.id)
                .execution_options(synchronize_session=False)
            )
        )
        .scalars()
        .all()
    )
    await db.commit()
    return set(won)


async def open_count(db: AsyncSession, *, user_id: str, context_id: UUID) -> int:
    """How many answerable questions about ``user_id``'s memories
    ``context_id`` holds (``get_context_info``'s ``questions_open``), none
    while it is feed-managed (:func:`_unmanaged`). One count; nothing (and
    no statement) while the deployment switch is off."""
    from services.sleep_jobs_policy import jobs_enabled

    if not jobs_enabled():
        return 0
    now = utcnow()
    return int(
        await db.scalar(
            select(func.count())
            .select_from(SleepLaneDecision)
            .join(Memory, Memory.id == SleepLaneDecision.memory_id)
            .where(
                SleepLaneDecision.context_id == context_id,
                *answerable(user_id, now),
                _unmanaged(),
            )
        )
        or 0
    )


# ---------------------------------------------------------------- answering


@dataclass(frozen=True)
class Answer:
    """One answer as sent."""

    memory_id: UUID
    answer: str


@dataclass
class AnswerResult:
    """What :func:`answer` did, one item per distinct memory sent."""

    items: list[dict[str, str]] = field(default_factory=list)
    type_syncs: list[lane_picks.TypeSync] = field(default_factory=list)

    @property
    def recorded(self) -> int:
        """How many answers were recorded."""
        return sum(1 for item in self.items if item["status"] == RECORDED)


async def sync_answer_payloads(db: AsyncSession, result: AnswerResult) -> None:
    """Patch the vector payload ``type`` of the rows :func:`answer` retyped,
    after its commit, in the same session. Best effort: never raises, and
    the patch's ``FOR SHARE`` read waits at most ``lane_picks.
    LANE_LOCK_TIMEOUT`` on a row a Sleep run (or an edit) holds.

    Nothing is lost when it does not run: the retype (``lane_picks.pick``)
    put the row back in the embedding queue in the answer's own transaction
    (``embedding_status`` ``pending``, ``lane_picks._requeue_values``), and
    the embedding sweep's upsert rewrites the whole payload from the row. A
    read that times out leaves the row queued (``lane_answer_payload_read_
    failed`` in the log); a failed patch re-queues it (``RequeueEmbedding
    OnFailure``). This is the fast path only. No yes recorded: no
    statement."""
    await lane_picks.sync_types_after_commit(
        db,
        result.type_syncs,
        event_prefix="lane_answer_payload",
        reason="lane_answer",
        lock_timeout=lane_picks.LANE_LOCK_TIMEOUT,
    )


class _NotOpenError(Exception):
    """The question is not open any more (or never was the caller's)."""


async def answer(
    db: AsyncSession,
    *,
    user_id: str,
    context_id: UUID,
    answers: Sequence[Answer],
    confirmed_by_user: bool,
    via: str,
    client: str | None = None,
) -> AnswerResult:
    """Record the person's answers (see the module docstring) and commit.

    The vector payloads of the rows a yes retyped are not patched here: the
    caller runs :func:`sync_answer_payloads` with the result after its own
    bounded section (the MCP tool's timeout), so an answer committed is
    always reported as recorded, however slow the patch.

    ``via``: ``mcp``, ``rest`` or ``web`` (a browser session: a firm yes).
    ``client``: the credential kind the answer came through, recorded as
    ``answered_client`` (``None`` when not known). The caller has checked the
    person's own credential and the context's access. Without
    ``confirmed_by_user`` nothing is read or written: every item answers
    ``unconfirmed``. While the deployment switch is off every item answers
    ``not_open`` with no statement. A repeated memory id counts once (the
    first answer).
    """
    from services.sleep_jobs_policy import jobs_enabled

    result = AnswerResult()
    wanted: dict[UUID, str] = {}
    for item in answers:
        wanted.setdefault(item.memory_id, item.answer)
    if not confirmed_by_user or not jobs_enabled():
        status = UNCONFIRMED if not confirmed_by_user else NOT_OPEN
        result.items = [
            {"memory_id": str(m), "answer": a, "status": status} for m, a in wanted.items()
        ]
        return result
    outcomes: dict[UUID, str] = {}
    # Every lock wait of the answers is bounded (``lane_picks.
    # LANE_LOCK_TIMEOUT``, set before the first savepoint so a savepoint's
    # rollback keeps it): a row a Sleep run deleted or wrote and has not
    # committed answers ``busy`` instead of holding the memory row, the
    # ledger row and the pick lock until the run commits. The answer that
    # timed out is rolled back to its savepoint; the next one goes on.
    async with lane_picks.bounded_lock_wait(db):
        for memory_id in sorted(wanted):
            outcomes[memory_id] = await _answer_in_savepoint(
                db,
                user_id=user_id,
                context_id=context_id,
                memory_id=memory_id,
                value=wanted[memory_id],
                via=via,
                client=client,
                syncs=result.type_syncs,
            )
    await db.commit()
    result.items = [
        {"memory_id": str(m), "answer": wanted[m], "status": outcomes[m]} for m in wanted
    ]
    logger.info(
        "lane_questions_answered",
        context_id=str(context_id),
        via=via,
        recorded=result.recorded,
        answers=len(result.items),
    )
    return result


async def _answer_in_savepoint(
    db: AsyncSession,
    *,
    user_id: str,
    context_id: UUID,
    memory_id: UUID,
    value: str,
    via: str,
    client: str | None,
    syncs: list[lane_picks.TypeSync],
) -> str:
    """One answer in a savepoint of its own: rolled back whole unless it is
    recorded (a refusal, a held row and a failure leave nothing)."""
    from utils.db_helpers import is_deadlock, is_lock_not_available
    from utils.exceptions import LockBusyError

    queued = len(syncs)
    try:
        async with db.begin_nested():
            outcome = await _answer_one(
                db,
                user_id=user_id,
                context_id=context_id,
                memory_id=memory_id,
                value=value,
                via=via,
                client=client,
                syncs=syncs,
            )
            if outcome != RECORDED:
                raise _Refused(outcome)
    except _Refused as refused:
        del syncs[queued:]
        return refused.outcome
    except _NotOpenError:
        del syncs[queued:]
        return NOT_OPEN
    except LockBusyError:
        del syncs[queued:]
        return BUSY
    except DBAPIError as exc:
        del syncs[queued:]
        if is_lock_not_available(exc) or is_deadlock(exc):
            return BUSY
        logger.warning(
            "lane_question_answer_failed",
            memory_id=str(memory_id),
            error_class=type(exc).__name__,
        )
        return FAILED
    except Exception as exc:  # noqa: BLE001 — one answer fails, the rest go on
        del syncs[queued:]
        logger.warning(
            "lane_question_answer_failed",
            memory_id=str(memory_id),
            error_class=type(exc).__name__,
        )
        return FAILED
    return RECORDED


class _Refused(Exception):
    """An answer not recorded, for this reason (its savepoint is rolled back)."""

    def __init__(self, outcome: str) -> None:
        super().__init__(outcome)
        self.outcome = outcome


async def _answer_one(
    db: AsyncSession,
    *,
    user_id: str,
    context_id: UUID,
    memory_id: UUID,
    value: str,
    via: str,
    client: str | None,
    syncs: list[lane_picks.TypeSync],
) -> str:
    from services.write_provenance import current_provenance

    now = utcnow()
    # The memory row first, then its ledger row, both NOWAIT (``lane_picks``'
    # lock order): a row a Sleep run holds answers busy at once.
    memory = (
        await db.execute(
            select(
                Memory.id,
                Memory.type,
                Memory.version,
                Memory.embedded_text_digest,
                func.length(func.coalesce(Memory.summary, "")).label("summary_len"),
                func.length(func.coalesce(Memory.content, "")).label("content_len"),
            )
            .where(
                Memory.id == memory_id,
                Memory.user_id == user_id,
                Memory.context_id == context_id,
                Memory.deleted_at.is_(None),
            )
            .with_for_update(key_share=True, nowait=True)
        )
    ).one_or_none()
    if memory is None:
        raise _NotOpenError
    decision = (
        await db.execute(
            select(SleepLaneDecision.id, SleepLaneDecision.text_digest)
            .where(
                SleepLaneDecision.memory_id == memory_id,
                SleepLaneDecision.context_id == context_id,
                SleepLaneDecision.state == lane_picks.STATE_ASKED,
                SleepLaneDecision.expires_at > now,
            )
            .with_for_update(nowait=True)
        )
    ).one_or_none()
    if decision is None:
        raise _NotOpenError
    provenance = current_provenance()
    answered = {
        "answer": value,
        "answered_at": now,
        "answered_by": user_id,
        "answered_via": via,
        "answered_client": client,
        "answered_agent_id": provenance.agent_id,
        "answered_session_id": provenance.session_id,
        "updated_at": now,
    }
    if memory.embedded_text_digest != decision.text_digest:
        # The text changed since the question was asked: it was about
        # other words (the next pass withdraws it).
        raise _NotOpenError
    reason = await _job_gate(db, user_id=user_id, context_id=context_id, yes=value == ANSWER_YES)
    if reason:
        return reason
    if value == ANSWER_NO:
        await _mark_answered(db, decision.id, state=lane_picks.STATE_DECLINED, values=answered)
        return RECORDED
    reason = await _yes_fits(db, user_id=user_id, context_id=context_id, memory=memory)
    if reason:
        return reason
    firm = via == VIA_WEB
    version = await lane_picks.pick(
        db,
        memory_id=memory_id,
        user_id=user_id,
        version=int(memory.version),
        old_type=memory.type,
        digest=decision.text_digest,
        report_id=None,
        **(
            {"writer": REVISION_WRITER_API, "actor_user_id": user_id}
            if firm
            else {}  # relayed: Sleep-managed, Sleep's revision
        ),
    )
    if version is None:
        if await lane_picks.awaits_embedding(
            db,
            memory_id=memory_id,
            user_id=user_id,
            version=int(memory.version),
            old_type=memory.type,
            digest=decision.text_digest,
        ):
            # Only a re-embed in flight stops it (the reconcile keeps such
            # a question): send it again once the row is embedded.
            return BUSY
        raise _NotOpenError
    await _mark_answered(
        db,
        decision.id,
        state=lane_picks.STATE_CONFIRMED,
        values={**answered, "prior_type": memory.type, "applied_at": now},
    )
    syncs.append(lane_picks.TypeSync(memory_id, context_id, version, USER_FACTS_TYPE))
    return RECORDED


async def _job_gate(db: AsyncSession, *, user_id: str, context_id: UUID, yes: bool) -> str:
    """``""`` when an answer may be recorded now, else why not, for a yes
    and a no alike: the context's pick lock held (``busy`` when another
    writer holds it), then the context still the caller's private one with
    the lane and the questions job on (``not_open`` while the job is off)
    and the caller able to write there (``lane_select.pick_gate_reason``),
    then not feed-managed (``sync_managed_guard.assert_context_mutable``,
    the fence every ordinary writer takes, held shared until the commit so
    the context cannot become managed meanwhile): ``not_writable`` in a
    ``feed`` or ``stopping`` context, ``busy`` while its mode is changing.
    A no writes only the ledger, but it follows the yes: the question is
    not listed there either (:func:`_unmanaged`).

    A yes holds the lock exclusively: two yeses in one context, or a yes and
    a pass's picks (which hold it shared until the run commits), never read
    the lane's size side by side, so a yes never takes room another writer
    took meanwhile. A no changes no type and holds it shared."""
    from services.sleep.lane_select import REASON_QUESTIONS_OFF, pick_gate_reason
    from utils.exceptions import LockBusyError

    if not await lane_picks.hold_pick_writes(db, context_id, exclusive=yes):
        raise LockBusyError(lane_picks.LANE_LOCK_BUSY_MESSAGE)
    reason = await pick_gate_reason(db, user_id=user_id, context_id=context_id, questions=True)
    if reason == REASON_QUESTIONS_OFF:
        raise _NotOpenError
    if reason:
        return reason
    from services import sync_managed_guard
    from utils.exceptions import ManagedDataLockedError

    try:
        # A mode change in flight raises ``SyncLockBusyError``, a
        # ``LockBusyError``: ``busy``.
        await sync_managed_guard.assert_context_mutable(db, context_id)
    except ManagedDataLockedError:
        return NOT_WRITABLE
    return ""


async def _yes_fits(db: AsyncSession, *, user_id: str, context_id: UUID, memory: Any) -> str:
    """``""`` when a yes may retype the row (after :func:`_job_gate`), else
    why not: no binding's type filter crossed, and room in the lane's caps
    as the lane reads them now."""
    from models.auth import Context
    from models.config import ContextSearchConfig
    from services.sleep.lane_select import lane_room, row_chars

    filters = await lane_picks.binding_type_filters(db, context_id)
    if lane_picks.binding_conflict(filters, memory.type):
        return BINDING_TYPE_FILTER
    context = await db.get(Context, context_id)
    search_config = (
        await db.execute(
            select(ContextSearchConfig).where(ContextSearchConfig.context_id == context_id)
        )
    ).scalar_one_or_none()
    room = await lane_room(db, user_id=user_id, context=context, search_config=search_config)
    if room.fits(row_chars(memory.summary_len, memory.content_len)) is not None:
        return NO_ROOM
    return ""


async def _mark_answered(
    db: AsyncSession, decision_id: UUID, *, state: str, values: dict[str, Any]
) -> None:
    written = await db.execute(
        update(SleepLaneDecision)
        .where(
            SleepLaneDecision.id == decision_id,
            SleepLaneDecision.state == lane_picks.STATE_ASKED,
        )
        .values(state=state, **values)
        .returning(SleepLaneDecision.id)
        .execution_options(synchronize_session=False)
    )
    if written.scalar_one_or_none() is None:
        raise _NotOpenError
