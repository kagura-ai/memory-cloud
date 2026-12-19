"""#3245: Sleep's lane picks when a context stops being private, on Postgres.

1. ``PUT /api/v1/contexts/{id}`` making a context shared, public or giving it
   a resource id puts every Sleep pick back to its old type in the same
   transaction (version + 1, a ``sleep`` revision, the row re-queued for
   embedding, the ledger row ``withdrawn``); a pick the person confirmed in
   the web UI stays ``fact``. A context made a connector's write target does
   the same, and so does creating a share key (its holder reads the
   context).
2. After the change, another member's recall has none of the withdrawn rows
   under ``user_facts`` (the stale vector payload still says ``fact``; the
   lane's Postgres check drops them), and neither has the share key's
   recall.
3. ``merge_contexts`` copies a Sleep-picked row with its old type, as
   ``pending``; a row a person typed ``fact`` is copied as ``fact``.

Not executed in the local unit run — needs the DB container.
"""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from typing import Any
from unittest.mock import AsyncMock, patch
from uuid import UUID

import pytest
import pytest_asyncio
from sqlalchemy import event, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from models.auth import Context, Workspace
from models.memory import Memory, MemoryRevision
from models.sleep import SleepLaneDecision
from services import lane_picks
from services.supersede_verify import embedded_text_digest
from tests.integration._turn_world import TurnWorld
from utils.datetime import utcnow

pytestmark = pytest.mark.asyncio(loop_scope="session")


@pytest_asyncio.fixture(loop_scope="session")
async def world(async_engine):
    w = TurnWorld(async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False))
    try:
        yield w
    finally:
        await w.cleanup()


def _principal(user_id: str) -> dict:
    return {"user_id": user_id, "sub": user_id, "email": f"{user_id}@example.com", "role": "user"}


@contextlib.asynccontextmanager
async def _client(world: TurnWorld, principal: dict):
    import httpx

    import api.routes.contexts as contexts_routes
    import api.routes.share_keys as share_routes
    from api.main import app
    from db.base import get_db as orig_get_db

    async def _db() -> AsyncIterator[AsyncSession]:
        async with world.maker() as db:
            try:
                yield db
                await db.commit()
            except Exception:
                await db.rollback()
                raise

    for fn in {orig_get_db, contexts_routes.get_db, share_routes.get_db}:
        app.dependency_overrides[fn] = _db
    try:
        with patch("auth.dependencies.get_current_user", AsyncMock(return_value=principal)):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://t"
            ) as client:
                yield client
    finally:
        app.dependency_overrides.clear()


async def _setup(world: TurnWorld) -> tuple[str, UUID, UUID]:
    owner = await world.user("lane")
    # The top plan: public contexts are allowed there.
    ws = await world.workspace(owner, plan="promax")
    ctx = await world.context(ws, owner)
    return owner, ws, ctx


async def _picked(
    world: TurnWorld, ctx: UUID, *, summary: str, state: str = "picked", via: str | None = None
) -> UUID:
    """A ``preference`` row that Sleep picked (or that a yes confirmed)."""
    content = f"{summary} (content)"
    mem = await world.memory(
        ctx,
        summary=summary,
        content=content,
        type="preference",
        embedding_status="success",
        embedded_text_digest=embedded_text_digest(summary, content),
    )
    async with world.maker() as db:
        row = await db.get(Memory, mem)
        assert row is not None
        version = await lane_picks.pick(
            db,
            memory_id=mem,
            user_id=row.user_id,
            version=row.version,
            old_type="preference",
            digest=row.embedded_text_digest or "",
            report_id=None,
        )
        assert version == 2
        # The pick re-queued the row for embedding (its payload is rewritten
        # from the row); the sweep has embedded it again since.
        status = await db.scalar(select(Memory.embedding_status).where(Memory.id == mem))
        assert status == "pending"
        await db.execute(update(Memory).where(Memory.id == mem).values(embedding_status="success"))
        db.add(
            SleepLaneDecision(
                memory_id=mem,
                workspace_id=row.workspace_id,
                context_id=ctx,
                text_digest=row.embedded_text_digest,
                p=0.93,
                reason="preference",
                judged_at=utcnow(),
                state=state,
                prior_type="preference",
                applied_at=utcnow(),
                answered_via=via,
                answer="yes" if via else None,
            )
        )
        await db.commit()
    return mem


async def _state(world: TurnWorld, mem: UUID) -> tuple[str, int, str, str]:
    async with world.maker() as db:
        row = (
            await db.execute(
                select(
                    Memory.type, Memory.version, Memory.embedding_status, SleepLaneDecision.state
                )
                .join(SleepLaneDecision, SleepLaneDecision.memory_id == Memory.id)
                .where(Memory.id == mem)
            )
        ).one()
    return row[0], row[1], row[2], row[3]


async def _sleep_revisions(world: TurnWorld, mem: UUID) -> list[dict[str, Any]]:
    async with world.maker() as db:
        rows = await db.execute(
            select(MemoryRevision)
            .where(MemoryRevision.memory_id == mem, MemoryRevision.writer == "sleep")
            .order_by(MemoryRevision.version)
        )
        return [
            {
                "version": r.version,
                "prior": r.prior,
                "actor": r.actor_user_id,
                "agent": r.agent_id,
                "session": r.session_id,
            }
            for r in rows.scalars()
        ]


@pytest.mark.parametrize(
    "change", [{"is_private": False}, {"is_public": True}, {"resource_id": "lane-slug-3245"}]
)
async def test_leaving_private_withdraws_the_picks(world: TurnWorld, change) -> None:
    owner, _ws, ctx = await _setup(world)
    picked = await _picked(world, ctx, summary="The user cannot climb stairs")
    firm = await _picked(world, ctx, summary="The user lives alone", state="confirmed", via="web")
    relayed = await _picked(
        world, ctx, summary="The user takes the bus", state="confirmed", via="mcp"
    )

    async with _client(world, _principal(owner)) as c:
        r = await c.put(f"/api/v1/contexts/{ctx}", json=change)
    assert r.status_code == 200, r.text

    for mem in (picked, relayed):
        assert await _state(world, mem) == ("preference", 3, "pending", "withdrawn")
        revisions = await _sleep_revisions(world, mem)
        assert [rev["version"] for rev in revisions] == [2, 3]
        assert revisions[1]["prior"] == {"type": "fact"}
        assert {rev["actor"] for rev in revisions} == {"sleep_maintenance"}
        assert all(rev["agent"] is None and rev["session"] is None for rev in revisions)
    # A firm yes is the person's own: it stays.
    assert await _state(world, firm) == ("fact", 2, "success", "confirmed")


async def test_leaving_private_puts_back_a_forgotten_pick_and_keeps_a_persons_no(
    world: TurnWorld,
) -> None:
    """A forgotten pick gets its old type back while forgotten (a restore
    would otherwise bring Sleep's ``fact`` back into a shared context, out of
    every reconcile). A pick the person retyped since is their no:
    ``declined``, never picked again, not ``withdrawn``."""
    owner, _ws, ctx = await _setup(world)
    forgotten = await _picked(world, ctx, summary="The user has a pacemaker")
    await world.execute(update(Memory).where(Memory.id == forgotten).values(deleted_at=utcnow()))
    retyped = await _picked(world, ctx, summary="The user owns a cat")
    await world.execute(update(Memory).where(Memory.id == retyped).values(type="note", version=3))

    async with _client(world, _principal(owner)) as c:
        r = await c.put(f"/api/v1/contexts/{ctx}", json={"is_private": False})
    assert r.status_code == 200, r.text

    # Forgotten: not queued for embedding (a restore embeds it from the row).
    assert await _state(world, forgotten) == ("preference", 3, "success", "withdrawn")
    assert await _state(world, retyped) == ("note", 3, "success", "declined")
    async with world.maker() as db:
        via = await db.scalar(
            select(SleepLaneDecision.answered_via).where(SleepLaneDecision.memory_id == retyped)
        )
    assert via == "edit"


async def test_a_connector_target_withdraws_the_picks(world: TurnWorld) -> None:
    from services.connector_provisioning import ConnectorProvisioningService

    owner, ws, ctx = await _setup(world)
    picked = await _picked(world, ctx, summary="The user is allergic to peanuts")
    async with world.maker() as db:
        workspace = await db.get(Workspace, ws)
        assert workspace is not None
        await ConnectorProvisioningService(db)._resolve_context(
            workspace=workspace, user_id=owner, context_id=ctx, auto_create_context_name=None
        )
        await db.commit()
    assert await _state(world, picked) == ("preference", 3, "pending", "withdrawn")


async def test_a_share_key_withdraws_the_picks(world: TurnWorld) -> None:
    """A share key's holder reads the context (``POST /api/v1/share/recall``):
    minting one takes Sleep's picks back in that transaction, like making the
    context shared, and the holder's recall shows none of them as a fact."""
    from repositories.config_repository import ContextSearchConfigRepository
    from tests.integration.test_3014_user_facts_lane_db import _patched, _Search

    owner, _ws, ctx = await _setup(world)
    async with world.maker() as db:
        config = await ContextSearchConfigRepository(db).create_or_get(ctx)
        config.user_facts_lane = True
        await db.commit()
    picked = await _picked(world, ctx, summary="The user prefers tea")
    relayed = await _picked(
        world, ctx, summary="The user walks to work", state="confirmed", via="rest"
    )
    firm = await _picked(world, ctx, summary="The user is diabetic", state="confirmed", via="web")

    async with _client(world, _principal(owner)) as c:
        r = await c.post("/api/v1/config/share-keys", json={"name": "k", "context_id": str(ctx)})
        assert r.status_code == 201, r.text
        plaintext = r.json()["share_key"]

        for mem in (picked, relayed):
            assert await _state(world, mem) == ("preference", 3, "pending", "withdrawn")
            revisions = await _sleep_revisions(world, mem)
            assert [rev["version"] for rev in revisions] == [2, 3]
            assert revisions[1]["prior"] == {"type": "fact"}
        # A firm yes is the person's own: it stays.
        assert await _state(world, firm) == ("fact", 2, "success", "confirmed")

        # The stale payload still says fact: the vector search returns the
        # rows to the share key's recall, which reads their type from Postgres.
        search = _Search(main=[picked, relayed], lane=[picked, relayed])
        with _patched(search):
            r = await c.post(
                "/api/v1/share/recall",
                json={"query": "what does the user drink"},
                headers={"Authorization": f"Bearer {plaintext}"},
            )
    assert r.status_code == 200, r.text
    body = r.json()
    assert not body.get("user_facts")
    types = {row["memory_id"]: row["type"] for row in body["results"]}
    assert types == {str(picked): "preference", str(relayed): "preference"}


async def test_another_member_recall_has_no_withdrawn_row(world: TurnWorld) -> None:
    from repositories.config_repository import ContextSearchConfigRepository
    from services.context_service import ContextService
    from tests.integration.test_3014_user_facts_lane_db import _run, _Search

    owner, ws, ctx = await _setup(world)
    picked = await _picked(world, ctx, summary="The user works night shifts")
    async with world.maker() as db:
        config = await ContextSearchConfigRepository(db).create_or_get(ctx)
        config.user_facts_lane = True
        await db.commit()
    member = await world.user("lane-member")
    await world.member(ws, member)

    async with world.maker() as db:
        await ContextService(db).update_context(owner, ctx, is_private=False)
        await db.commit()
    assert (await _state(world, picked))[0] == "preference"

    # The stale payload still says fact: the vector search returns the row.
    search = _Search(main=[], lane=[picked])
    async with world.maker() as db:
        context = await db.get(Context, ctx)
        workspace = await db.get(Workspace, ws)
        response = await _run(db, member, workspace, context, search, k=5)
    assert search.lane_calls, "the lane ran"
    assert not response.user_facts


async def test_a_merge_copies_the_old_type(world: TurnWorld) -> None:
    from services.context_service import ContextService

    owner, ws, source = await _setup(world)
    target = await world.context(ws, owner, is_private=False)
    picked = await _picked(world, source, summary="The user drives an old car")
    # A pick the person retyped to a third type before the next pass (the
    # ledger still says ``picked``): the copy keeps the person's type.
    retyped = await _picked(world, source, summary="The user moved to Osaka")
    await world.execute(update(Memory).where(Memory.id == retyped).values(type="event", version=3))
    person = await world.memory(
        source,
        summary="The user speaks French",
        content="c",
        type="fact",
        embedding_status="success",
    )

    copied: dict[str, Any] = {}

    async def _copy(**kwargs: Any) -> set[str]:
        copied.update(kwargs["memory_id_mapping"])
        return set(kwargs["memory_id_mapping"].values())

    async with world.maker() as db:
        with patch("db.qdrant.copy_context_points", new=_copy):
            await ContextService(db).merge_contexts(owner, source, target)
        await db.commit()
    # The picked row's vector is not copied (its payload says fact).
    assert str(picked) not in copied and str(person) in copied
    assert str(retyped) in copied

    async with world.maker() as db:
        copies = {
            row.summary: (row.type, row.embedding_status)
            for row in (
                await db.execute(select(Memory).where(Memory.context_id == target))
            ).scalars()
        }
        source_rows = await db.scalar(
            select(func.count()).select_from(Memory).where(Memory.context_id == source)
        )
    assert copies["The user drives an old car"] == ("preference", "pending")
    assert copies["The user speaks French"][0] == "fact"
    assert copies["The user moved to Osaka"] == ("event", "success")
    assert source_rows == 3
    # The source rows themselves are untouched by the copy.
    assert (await _state(world, picked))[0] == "fact"


async def _withdraw_statements(world: TurnWorld, ctx: UUID) -> tuple[Any, list[str], str]:
    """``withdraw`` with nothing picked: its result, its statements and the
    session's ``lock_timeout`` afterwards."""
    from sqlalchemy import text

    async with world.maker() as db:
        statements: list[str] = []

        def _record(_conn, _cursor, statement, *_args) -> None:
            statements.append(statement)

        sync_engine = db.bind.sync_engine  # type: ignore[union-attr]
        event.listen(sync_engine, "before_cursor_execute", _record)
        try:
            result = await lane_picks.withdraw(db, ctx, cause=lane_picks.CAUSE_NOT_PRIVATE)
        finally:
            event.remove(sync_engine, "before_cursor_execute", _record)
        timeout = await db.scalar(text("SELECT current_setting('lock_timeout')"))
        await db.rollback()
    return result, statements, timeout


async def test_withdraw_reads_one_statement_when_nothing_is_picked(world: TurnWorld) -> None:
    """Deployment switch off (the off state of every deployment): one indexed
    read of the ledger, no lock at all."""
    _owner, _ws, ctx = await _setup(world)
    result, statements, _timeout = await _withdraw_statements(world, ctx)
    assert (result.reverted, result.kept, result.questions_withdrawn) == (0, 0, 0)
    assert len(statements) == 1 and "sleep_lane_decisions" in statements[0]
    assert "FOR UPDATE" not in statements[0] and "advisory" not in statements[0]


async def test_withdraw_with_the_switch_on_takes_the_lock_without_waiting(
    world: TurnWorld, monkeypatch
) -> None:
    """Deployment switch on: a run may be writing its first picks, so the pick
    lock is taken, tried once (the caller holds the workspace row), and the
    ledger read ``NOWAIT``: two statements, no ``lock_timeout`` change."""
    from config.settings import get_settings

    monkeypatch.setattr(get_settings(), "sleep_experimental_jobs_enabled", True)
    _owner, _ws, ctx = await _setup(world)
    result, statements, timeout = await _withdraw_statements(world, ctx)
    assert (result.reverted, result.kept, result.questions_withdrawn) == (0, 0, 0)
    assert len(statements) == 2, statements
    assert "pg_try_advisory_xact_lock(" in statements[0]
    assert "NOWAIT" in statements[1] and "lock_timeout" not in "\n".join(statements)
    assert timeout == "0"


async def test_erasure_returns_the_subjects_picks_and_drops_the_ledger(world: TurnWorld) -> None:
    """``lane_picks.erase_subject`` as account erasure calls it (actor: the
    pseudonym) and as user deletion calls it (no actor)."""
    from models.sleep import SleepAction, SleepReport

    owner, ws, ctx = await _setup(world)
    other = await world.user("lane-other")
    await world.member(ws, other)
    picked = await _picked(world, ctx, summary="The user is vegetarian")
    others_row = await _picked(world, ctx, summary="Another author's pick")
    async with world.maker() as db:
        report = SleepReport(user_id=owner, workspace_id=ws, context_id=ctx, status="completed")
        db.add(report)
        await db.flush()
        db.add(SleepAction(report_id=report.id, phase="lane_select", action_type="lane_pick"))
        db.add(SleepAction(report_id=report.id, phase="consolidation", action_type="promote"))
        # The other row is another author's, answered by the subject.
        await db.execute(
            Memory.__table__.update().where(Memory.id == others_row).values(user_id=other)
        )
        await db.execute(
            SleepLaneDecision.__table__.update()
            .where(SleepLaneDecision.memory_id == others_row)
            .values(answered_by=owner, answered_session_id="s1")
        )
        await db.commit()
        report_id = report.id

    async with world.maker() as db:
        counts = await lane_picks.erase_subject(db, owner, actor_user_id="erased-pseudonym")
        await db.commit()
    assert counts == {
        "lane_picks_reverted": 1,
        "lane_decisions_deleted": 1,
        "lane_answers_cleared": 1,
        "lane_select_actions_deleted": 1,
    }
    async with world.maker() as db:
        row = await db.get(Memory, picked)
        assert row is not None and (row.type, row.version) == ("preference", 3)
        erasure = (
            await db.execute(
                select(MemoryRevision).where(
                    MemoryRevision.memory_id == picked, MemoryRevision.writer == "erasure"
                )
            )
        ).scalar_one()
        assert erasure.actor_user_id == "erased-pseudonym" and erasure.prior == {"type": "fact"}
        assert (
            await db.scalar(
                select(func.count())
                .select_from(SleepLaneDecision)
                .where(SleepLaneDecision.memory_id == picked)
            )
        ) == 0
        kept = await db.scalar(
            select(SleepLaneDecision).where(SleepLaneDecision.memory_id == others_row)
        )
        assert kept is not None and kept.answered_by is None and kept.answered_session_id is None
        phases = (
            await db.execute(select(SleepAction.phase).where(SleepAction.report_id == report_id))
        ).scalars()
        assert list(phases) == ["consolidation"]
        await db.execute(SleepReport.__table__.delete().where(SleepReport.id == report_id))
        await db.commit()


@pytest.mark.parametrize("deleted", ["memory", "context", "workspace"])
async def test_the_ledger_rows_go_with_their_memory_context_or_workspace(
    world: TurnWorld, deleted: str
) -> None:
    """The ledger has no foreign key on the workspace row (a ledger insert
    would hold it until the Sleep run commits); its rows still go with the
    memory, the context, and with a deleted workspace through those."""
    from sqlalchemy import text

    _owner, ws, ctx = await _setup(world)
    mem = await _picked(world, ctx, summary="The user cycles to work")
    async with world.maker() as db:
        if deleted == "memory":
            await db.execute(text("DELETE FROM memories WHERE id = :m"), {"m": mem})
        elif deleted == "context":
            await db.execute(
                text("DELETE FROM context_search_configs WHERE context_id = :c"), {"c": ctx}
            )
            await db.execute(text("DELETE FROM contexts WHERE id = :c"), {"c": ctx})
        else:
            await db.execute(text("DELETE FROM workspaces WHERE id = :w"), {"w": ws})
        await db.commit()
    async with world.maker() as db:
        left = await db.scalar(
            select(func.count())
            .select_from(SleepLaneDecision)
            .where(SleepLaneDecision.memory_id == mem)
        )
    assert left == 0


@pytest.mark.parametrize(
    ("status_before", "status_after"),
    [("success", "pending"), ("processing", "pending"), ("failed", "pending")],
)
async def test_put_back_requeues_a_row_being_embedded(
    world: TurnWorld, status_before: str, status_after: str
) -> None:
    """A row an embedding run holds (``processing``) is re-queued by
    ``put_back`` like an embedded one: the run in flight loses its claim
    (its success UPDATE needs ``processing``) and cannot stamp the payload
    with the ``fact`` it loaded as done. A ``failed`` row is queued too
    (round 7 P2): no payload patch after the commit has to reach it."""
    _owner, _ws, ctx = await _setup(world)
    mem = await _picked(world, ctx, summary=f"The user drinks tea ({status_before})")
    async with world.maker() as db:
        await db.execute(
            update(Memory).where(Memory.id == mem).values(embedding_status=status_before)
        )
        back = await lane_picks.put_back(db, memory_id=mem, prior_type="preference")
        assert back is not None and back.prior_type == "preference"
        await db.commit()
    async with world.maker() as db:
        row = (
            await db.execute(select(Memory.type, Memory.embedding_status).where(Memory.id == mem))
        ).one()
    assert (row.type, row.embedding_status) == ("preference", status_after)
