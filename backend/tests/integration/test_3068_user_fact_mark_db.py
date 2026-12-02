"""The server-side user-fact mark (#3068), on Postgres.

The judgement writes the row under a lock and the ledger row; the lane reads a
validly marked row of the caller (or a linked account) whatever its type, and
drops a stale one or another member's; ``recall_row_predicates`` holds the same
arm; a copy starts unmarked. Stubbed at the module boundary only: the judge
model, the vector store's payload write, the daily counter, and (through the
#3014 lane harness) the embedding task, the Redis quota and
``SearchService.hybrid_search``.

Not executed in the local unit run — needs the DB container.

These tests commit, so each deletes what it wrote.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete, select, update

from db.base import isolated_session
from models.auth import IdentityLink, User, WorkspaceMember, WorkspaceRole
from models.llm_call_log import LLMCallLog
from models.memory import Memory
from services.llm_service import LLMResponse, LLMService
from services.memory_listing import recall_row_predicates
from services.supersede_verify import embedded_text_digest
from tests.integration.test_3014_user_facts_lane_db import (
    _created,
    _delete_committed_rows,  # noqa: F401 — autouse fixture
    _remember,
    _run,
    _scope,
    _Search,
    quiet_write,  # noqa: F401 — fixture
)
from utils.user_facts_arm import USER_FACTS_ARM_FILTER_KEY

pytestmark = pytest.mark.usefixtures("quiet_write")

KNEE = "The user has a knee injury"
KNEE_BODY = "Stairs hurt since the fall."

# Users created beside the #3014 harness's owners, and ledger rows' authors.
_extra_users: list[str] = []


@pytest.fixture(autouse=True)
async def _delete_extra_rows(db_session):
    _extra_users.clear()
    yield
    await db_session.rollback()
    owners = [owner for owner, _ in _created] + list(_extra_users)
    await db_session.execute(delete(LLMCallLog).where(LLMCallLog.user_id.in_(owners)))
    if _extra_users:
        await db_session.execute(delete(IdentityLink).where(IdentityLink.user_id.in_(owners)))
        await db_session.execute(
            delete(WorkspaceMember).where(WorkspaceMember.user_id.in_(_extra_users))
        )
        await db_session.execute(
            update(Memory).where(Memory.user_id.in_(_extra_users)).values(user_id=owners[0])
        )
        await db_session.execute(delete(User).where(User.user_id.in_(_extra_users)))
    await db_session.commit()
    _extra_users.clear()


async def _user(db, ws_id: UUID, role: WorkspaceRole = WorkspaceRole.ADMIN) -> str:
    user_id = f"facts_{uuid4().hex[:8]}"
    db.add(User(email=f"{user_id}@test.example", user_id=user_id, name=user_id, role="user"))
    await db.flush()
    db.add(WorkspaceMember(workspace_id=ws_id, user_id=user_id, role=role))
    await db.commit()
    _extra_users.append(user_id)
    return user_id


async def _link(db, *user_ids: str) -> None:
    group = uuid4()
    for user_id in user_ids:
        db.add(IdentityLink(group_id=group, user_id=user_id))
    await db.commit()


async def _row(db, memory_id: UUID) -> Memory:
    db.expire_all()
    return (await db.execute(select(Memory).where(Memory.id == memory_id))).scalar_one()


async def _set_mark(db, memory_id: UUID, *, value: bool | None, digest: str | None) -> None:
    await db.execute(
        update(Memory)
        .where(Memory.id == memory_id)
        .values(user_fact=value, user_fact_digest=digest)
    )
    await db.commit()


def _answer(about_user: object) -> LLMResponse:
    return LLMResponse(
        parsed={"about_user": about_user},
        total_tokens=20,
        input_tokens=15,
        output_tokens=5,
        cached_input_tokens=0,
        provider="openai",
        model="judge-model",
    )


class _Judge:
    """The model, the payload write and the counter around ``mark_memory``."""

    def __init__(
        self,
        answer: object,
        *,
        during_call=None,
        payloads: list | None = None,
        timeouts: int = 0,
    ):
        self.answer = answer
        self.during_call = during_call
        # The first ``timeouts`` calls get no answer in time.
        self.timeouts = timeouts
        self.calls = 0
        self.waits: list[float] = []
        # Shared between two judges when the test needs the order of both.
        self.payloads: list[dict] = payloads if payloads is not None else []

    async def mark(self, db, memory_id: UUID) -> str:
        from services import user_fact_mark

        async def complete_json(_llm, **kwargs):
            self.calls += 1
            if self.calls <= self.timeouts:
                raise TimeoutError
            if self.during_call is not None:
                await self.during_call()
            return _answer(self.answer)

        async def wait(delay):
            self.waits.append(delay)

        async def payload(**kwargs):
            self.payloads.append(kwargs["payload_updates"])

        async def sessions():
            async with isolated_session(db) as session:
                yield session

        config = SimpleNamespace(
            sleep_llm_provider="openai",
            sleep_llm_model="judge-model",
            sleep_llm_from_managed_lane=False,
        )
        with (
            patch.object(user_fact_mark, "mark_enabled", return_value=True),
            patch.object(user_fact_mark, "_under_daily_cap", AsyncMock(return_value=True)),
            patch("neural.config.NeuralMemoryConfig.from_db", AsyncMock(return_value=config)),
            patch.object(LLMService, "complete_json", complete_json),
            patch.object(LLMService, "resolve_paid_by", return_value="platform"),
            patch("db.qdrant.update_memory_payload_in_qdrant", payload),
            patch.object(user_fact_mark, "_retry_wait", wait),
        ):
            return await user_fact_mark.mark_memory(memory_id, session_factory=sessions)


async def _ledger(db, user_id: str) -> list[LLMCallLog]:
    return list(
        (
            await db.execute(
                select(LLMCallLog).where(
                    LLMCallLog.user_id == user_id, LLMCallLog.caller == "user_fact_mark"
                )
            )
        )
        .scalars()
        .all()
    )


# ------------------------------------------------------------- the judgement


@pytest.mark.asyncio
async def test_a_note_about_the_user_is_marked_and_billed(db_session):
    owner, ws, ctx = await _scope(db_session)
    note = await _remember(db_session, owner, ws, ctx, KNEE, KNEE_BODY, "note")

    judge = _Judge(True)
    assert await judge.mark(db_session, note) == "marked"

    row = await _row(db_session, note)
    assert row.user_fact is True
    assert row.user_fact_digest == embedded_text_digest(KNEE, KNEE_BODY)
    assert row.type == "note"  # the writer's type is never changed
    assert judge.payloads == [{"user_fact": True}]
    (ledger,) = await _ledger(db_session, owner)
    assert ledger.call_type == "completion"
    assert ledger.call_metadata["outcome"] == "judged"
    assert ledger.call_metadata["about_user"] is True
    assert KNEE not in str(ledger.call_metadata)

    # The same text again: no call, the payload is re-asserted.
    judge_again = _Judge(True)
    assert await judge_again.mark(db_session, note) == "reasserted"
    assert len(await _ledger(db_session, owner)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(("answer", "outcome"), [(False, "unmarked"), ("yes", "unusable")])
async def test_false_or_unusable_is_stored_and_not_tried_again(db_session, answer, outcome):
    owner, ws, ctx = await _scope(db_session)
    note = await _remember(db_session, owner, ws, ctx, "How to boil rice", "Rinse first.", "note")

    assert await _Judge(answer).mark(db_session, note) == outcome
    row = await _row(db_session, note)
    assert row.user_fact is False
    assert row.user_fact_digest == embedded_text_digest("How to boil rice", "Rinse first.")
    assert await _Judge(True).mark(db_session, note) == "judged_before"
    assert len(await _ledger(db_session, owner)) == 1


@pytest.mark.asyncio
async def test_an_edit_during_the_call_writes_nothing_to_the_row_or_the_payload(db_session):
    owner, ws, ctx = await _scope(db_session)
    note = await _remember(db_session, owner, ws, ctx, KNEE, KNEE_BODY, "note")

    async def edit():
        async with isolated_session(db_session) as other:
            await other.execute(
                update(Memory).where(Memory.id == note).values(summary="Shopping list")
            )
            await other.commit()

    judge = _Judge(True, during_call=edit)
    assert await judge.mark(db_session, note) == "text_changed"
    row = await _row(db_session, note)
    assert row.user_fact is None and row.user_fact_digest is None
    # The text is compared under the row lock before the payload is written.
    assert judge.payloads == []


@pytest.mark.asyncio
async def test_the_erased_author_marker_set_during_the_call_keeps_the_verdict_off(db_session):
    """The account erasure marks a surviving row of an erased author while
    its call runs: the locked read finds the marker and writes nothing; the
    billed call keeps its ledger row."""
    from utils.datetime import utcnow

    owner, ws, ctx = await _scope(db_session)
    note = await _remember(db_session, owner, ws, ctx, KNEE, KNEE_BODY, "note")

    async def erase():
        async with isolated_session(db_session) as other:
            await other.execute(
                update(Memory)
                .where(Memory.id == note)
                .values(embedding_status="failed", embedding_suppressed_at=utcnow())
            )
            await other.commit()

    judge = _Judge(True, during_call=erase)
    assert await judge.mark(db_session, note) == "ineligible"
    row = await _row(db_session, note)
    assert row.user_fact is None and row.user_fact_digest is None
    assert judge.payloads == []
    (ledger,) = await _ledger(db_session, owner)
    assert ledger.call_metadata["outcome"] == "judged"


@pytest.mark.asyncio
async def test_a_late_true_for_the_old_text_leaves_the_newer_true_mark_in_the_lane(db_session):
    """The user edits the text while the old text is judged; the judgement of
    the new text answers first. The late verdict changes nothing."""
    owner, ws, ctx = await _scope(db_session)
    note = await _remember(
        db_session, owner, ws, ctx, "Groceries for the week", "Bags of rice", "note"
    )
    payloads: list[dict] = []

    async def edit_and_judge_the_new_text():
        async with isolated_session(db_session) as other:
            await other.execute(
                update(Memory).where(Memory.id == note).values(summary=KNEE, content=KNEE_BODY)
            )
            await other.commit()
        newer = _Judge(True, payloads=payloads)
        assert await newer.mark(db_session, note) == "marked"

    older = _Judge(True, during_call=edit_and_judge_the_new_text, payloads=payloads)
    assert await older.mark(db_session, note) == "text_changed"
    row = await _row(db_session, note)
    assert row.user_fact is True
    assert row.user_fact_digest == embedded_text_digest(KNEE, KNEE_BODY)
    # The last payload write agrees with the row: the point stays in the arm.
    assert payloads[-1] == {"user_fact": True}
    assert payloads == [{"user_fact": True}]


@pytest.mark.asyncio
async def test_a_timeout_then_an_answer_marks_the_row_and_bills_one_call(db_session):
    owner, ws, ctx = await _scope(db_session)
    note = await _remember(db_session, owner, ws, ctx, KNEE, KNEE_BODY, "note")

    judge = _Judge(True, timeouts=1)
    assert await judge.mark(db_session, note) == "marked"
    assert judge.calls == 2 and judge.waits == [2.0]
    row = await _row(db_session, note)
    assert row.user_fact is True
    assert row.user_fact_digest == embedded_text_digest(KNEE, KNEE_BODY)
    # The attempt that got no answer writes no ledger row.
    (ledger,) = await _ledger(db_session, owner)
    assert ledger.call_metadata["outcome"] == "judged"


@pytest.mark.asyncio
async def test_three_timeouts_leave_the_row_unjudged_for_the_next_embed(db_session):
    owner, ws, ctx = await _scope(db_session)
    note = await _remember(db_session, owner, ws, ctx, KNEE, KNEE_BODY, "note")

    judge = _Judge(True, timeouts=3)
    assert await judge.mark(db_session, note) == "failed"
    assert judge.calls == 3 and judge.waits == [2.0, 8.0]
    row = await _row(db_session, note)
    assert row.user_fact is None and row.user_fact_digest is None
    assert judge.payloads == []
    assert await _ledger(db_session, owner) == []
    # Nothing marks the text judged: the next embed judges it.
    assert await _Judge(True).mark(db_session, note) == "marked"


@pytest.mark.asyncio
async def test_a_lane_off_context_or_a_fact_row_makes_no_call(db_session):
    owner, ws, ctx = await _scope(db_session, lane=False)
    note = await _remember(db_session, owner, ws, ctx, KNEE, KNEE_BODY, "note")
    assert await _Judge(True).mark(db_session, note) == "lane_off"

    owner2, ws2, ctx2 = await _scope(db_session)
    fact = await _remember(db_session, owner2, ws2, ctx2, KNEE, KNEE_BODY, "fact")
    assert await _Judge(True).mark(db_session, fact) == "ineligible"
    assert (await _row(db_session, fact)).user_fact is None
    assert await _ledger(db_session, owner) == [] and await _ledger(db_session, owner2) == []


# ----------------------------------------------------------------- the lane


def _lane_ids(response) -> list[UUID]:
    return [row.memory_id for row in response.user_facts or []]


@pytest.mark.asyncio
async def test_a_marked_note_comes_back_under_user_facts_with_its_type(db_session):
    owner, ws, ctx = await _scope(db_session)
    bags = await _remember(db_session, owner, ws, ctx, "Shopping list", "Bags of rice", "note")
    note = await _remember(db_session, owner, ws, ctx, KNEE, KNEE_BODY, "note")
    await _set_mark(db_session, note, value=True, digest=embedded_text_digest(KNEE, KNEE_BODY))

    search = _Search(main=[bags], lane=[note])
    with patch("services.user_fact_mark.mark_enabled", return_value=True):
        response = await _run(db_session, owner, ws, ctx, search)
    assert _lane_ids(response) == [note]
    assert response.user_facts[0].type == "note"
    assert search.lane_calls[0]["filters"] == {USER_FACTS_ARM_FILTER_KEY: [owner]}

    # With the switch off the lane reads type='fact' only, marked rows too.
    search_off = _Search(main=[bags], lane=[note])
    with patch("services.user_fact_mark.mark_enabled", return_value=False):
        response = await _run(db_session, owner, ws, ctx, search_off)
    assert _lane_ids(response) == []
    assert search_off.lane_calls[0]["filters"] == {"type": "fact"}


@pytest.mark.asyncio
async def test_a_stale_or_unjudged_payload_hit_is_dropped(db_session):
    owner, ws, ctx = await _scope(db_session)
    stale = await _remember(db_session, owner, ws, ctx, KNEE, KNEE_BODY, "note")
    await _set_mark(db_session, stale, value=True, digest=embedded_text_digest("old", "text"))
    unjudged = await _remember(db_session, owner, ws, ctx, "My back hurts", "Since May", "note")

    search = _Search(main=[], lane=[stale, unjudged])
    with patch("services.user_fact_mark.mark_enabled", return_value=True):
        response = await _run(db_session, owner, ws, ctx, search)
    assert _lane_ids(response) == []


@pytest.mark.asyncio
async def test_shared_context_a_marked_row_goes_to_its_author_and_linked_accounts_only(db_session):
    owner, ws, ctx = await _scope(db_session)
    other = await _user(db_session, ws.id)
    linked = await _user(db_session, ws.id)
    await _link(db_session, owner, linked)
    note = await _remember(db_session, owner, ws, ctx, KNEE, KNEE_BODY, "note")
    await _set_mark(db_session, note, value=True, digest=embedded_text_digest(KNEE, KNEE_BODY))
    fact = await _remember(db_session, owner, ws, ctx, "The user is vegetarian", "No meat.")

    def search() -> _Search:
        return _Search(main=[], lane=[note, fact])

    with patch("services.user_fact_mark.mark_enabled", return_value=True):
        mine = await _run(db_session, owner, ws, ctx, search())
        theirs_search = search()
        theirs = await _run(db_session, other, ws, ctx, theirs_search)
        via_link_search = search()
        via_link = await _run(db_session, linked, ws, ctx, via_link_search)

    assert set(_lane_ids(mine)) == {note, fact}
    # Another member gets the fact row (as released), not the marked note.
    assert _lane_ids(theirs) == [fact]
    assert theirs_search.lane_calls[0]["filters"] == {USER_FACTS_ARM_FILTER_KEY: [other]}
    # The author's linked account gets both.
    assert set(_lane_ids(via_link)) == {note, fact}
    assert via_link_search.lane_calls[0]["filters"] == {
        USER_FACTS_ARM_FILTER_KEY: sorted([owner, linked])
    }


@pytest.mark.asyncio
async def test_a_caller_cannot_send_the_arm_on_an_ordinary_recall(db_session):
    owner, ws, ctx = await _scope(db_session)
    note = await _remember(db_session, owner, ws, ctx, "Shopping list", "Bags", "note")
    search = _Search(main=[note], lane=[])
    await _run(
        db_session,
        owner,
        ws,
        ctx,
        search,
        opt_in=False,
        filters={USER_FACTS_ARM_FILTER_KEY: ["someone-else"], "scope": "working"},
    )
    (main,) = search.calls
    assert USER_FACTS_ARM_FILTER_KEY not in (main["filters"] or {})


# ---------------------------------------------------- recall_row_predicates


@pytest.mark.asyncio
async def test_recall_row_predicates_keep_a_supersede_target_inside_the_arm(db_session):
    owner, ws, ctx = await _scope(db_session)
    other = await _user(db_session, ws.id)
    fact = await _remember(db_session, owner, ws, ctx, "The user is vegetarian", "No meat.")
    valid = await _remember(db_session, owner, ws, ctx, KNEE, KNEE_BODY, "note")
    stale = await _remember(db_session, owner, ws, ctx, "My back hurts", "Since May", "note")
    theirs = await _remember(db_session, owner, ws, ctx, "Their knee", "Theirs.", "note")
    plain = await _remember(db_session, owner, ws, ctx, "How to boil rice", "Rinse.", "note")
    for memory_id, summary, content, digest in [
        (valid, KNEE, KNEE_BODY, None),
        (stale, "My back hurts", "Since May", embedded_text_digest("old", "x")),
        (theirs, "Their knee", "Theirs.", None),
    ]:
        current = embedded_text_digest(summary, content)
        await db_session.execute(
            update(Memory)
            .where(Memory.id == memory_id)
            .values(
                user_fact=True,
                user_fact_digest=digest or current,
                embedded_text_digest=current,
            )
        )
    await db_session.execute(update(Memory).where(Memory.id == theirs).values(user_id=other))
    await db_session.commit()

    ids = set(
        (
            await db_session.execute(
                select(Memory.id).where(
                    Memory.context_id == ctx.id,
                    *recall_row_predicates({USER_FACTS_ARM_FILTER_KEY: [owner]}),
                )
            )
        )
        .scalars()
        .all()
    )
    assert ids == {fact, valid}
    assert plain not in ids


# ------------------------------------------------------------------- copies


@pytest.mark.asyncio
async def test_a_merged_copy_starts_unmarked(db_session):
    from services.context_service import ContextService
    from tests.integration.test_3014_user_facts_lane_db import _context

    owner, ws, ctx = await _scope(db_session)
    note = await _remember(db_session, owner, ws, ctx, KNEE, KNEE_BODY, "note")
    await _set_mark(db_session, note, value=True, digest=embedded_text_digest(KNEE, KNEE_BODY))
    target = await _context(db_session, owner, ws)
    source_id, target_id = ctx.id, target.id

    with (
        patch(
            "services.permission_service.PermissionService.check_context_owner",
            AsyncMock(),
        ),
        patch(
            "db.qdrant.copy_context_points",
            AsyncMock(side_effect=lambda **kw: set(kw["memory_id_mapping"].values())),
        ),
    ):
        await ContextService(db_session).merge_contexts(owner, source_id, target_id)

    db_session.expire_all()
    copy = (
        await db_session.execute(
            select(Memory).where(Memory.context_id == target_id, Memory.summary == KNEE)
        )
    ).scalar_one()
    assert copy.id != note
    assert copy.user_fact is None and copy.user_fact_digest is None


@pytest.mark.asyncio
async def test_an_exported_and_reimported_copy_starts_unmarked(db_session):
    """The import path: an export carries no mark, and the row written from it
    (``remember`` with the exported fields, in another context) is unjudged."""
    from services.context_service import ContextService
    from tests.integration.test_3014_user_facts_lane_db import _context, _switch

    owner, ws, ctx = await _scope(db_session)
    note = await _remember(db_session, owner, ws, ctx, KNEE, KNEE_BODY, "note")
    await _set_mark(db_session, note, value=True, digest=embedded_text_digest(KNEE, KNEE_BODY))

    export = await ContextService(db_session).export_context(owner, ctx.id)
    exported = next(m for m in export.memories if m.id == note)
    dumped = exported.model_dump()
    assert "user_fact" not in dumped and "user_fact_digest" not in dumped

    target = await _context(db_session, owner, ws)
    target_id = target.id
    await _switch(db_session, target_id, on=True)
    copy_id = await _remember(
        db_session, owner, ws, target, exported.summary, exported.content or "", exported.type
    )
    copy = await _row(db_session, copy_id)
    assert copy.id != note and copy.context_id == target_id
    assert copy.user_fact is None and copy.user_fact_digest is None
    # The source keeps its own judgement.
    assert (await _row(db_session, note)).user_fact is True
