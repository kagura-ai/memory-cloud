"""#3091: turning ``store_turns`` on and off, against a real database.

8. On with the right version: the columns, the lane turned on (row with the
   lane off; no row at all; lane already on), one audit row, one operation
   history event.
9. A wrong or missing version: nothing changes.
10. Sending the stored value: no stamp, no audit row.
11. Off: the columns; the lane and the stored turns are left as they are.
12. Concurrent: two enables give one audit row; an enable and a lane-off
    update never end "on with the lane off"; an enable and a share-key mint
    never end "on with a live share key".
13. The search-config guard and the reset.
15. Hand-over: the creator-transfer command and an admin deletion with a
    picked successor turn the setting off (a dry run changes nothing); a
    context that never had it keeps its stamps NULL.

The tests turn the deployment switch on by patching ``turn_store.deployment_enabled`` (and the mark's switch).
Every row is committed through sessions of the test's own and deleted by id.
Not executed in the local unit run — needs the DB container.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from models.auth import AuditLog, Context, ShareKey
from models.config import ContextSearchConfig
from models.operation_history import OperationHistory
from models.schemas import ContextSearchConfigUpdate
from repositories.config_repository import ContextSearchConfigRepository
from services import turn_store
from tests.integration._turn_world import TurnWorld, backend_pid, wait_blocked
from utils.datetime import utcnow
from utils.exceptions import ConflictError

pytestmark = pytest.mark.asyncio(loop_scope="session")


@pytest_asyncio.fixture(loop_scope="session")
async def world(async_engine):
    w = TurnWorld(async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False))
    try:
        yield w
    finally:
        await w.cleanup()


@pytest.fixture(autouse=True)
def _turns_available():
    with (
        patch.object(turn_store, "deployment_enabled", return_value=True),
        patch("services.user_fact_mark.mark_enabled", return_value=True),
    ):
        yield


async def _setup(world: TurnWorld, **context_fields) -> tuple[str, UUID, UUID]:
    owner = await world.user()
    ws = await world.workspace(owner)
    ctx = await world.context(ws, owner, **context_fields)
    return owner, ws, ctx


async def _enable(
    world: TurnWorld, ctx: UUID, user: str, ack: str | None = turn_store.TURN_NOTICE_VERSION
):
    async with world.maker() as db:
        result = await turn_store.set_store_turns(
            db,
            ctx,
            user_id=user,
            enabled=True,
            ack=ack,
            via="web",
            authorised_creator=user,
            web_session=True,
        )
        await db.commit()
    return result


async def _row(world: TurnWorld, ctx: UUID) -> Context:
    async with world.maker() as db:
        context = await db.get(Context, ctx)
        assert context is not None
        return context


async def _lane(world: TurnWorld, ctx: UUID) -> bool | None:
    async with world.maker() as db:
        return await db.scalar(
            select(ContextSearchConfig.user_facts_lane).where(ContextSearchConfig.context_id == ctx)
        )


async def _audits(world: TurnWorld, ctx: UUID) -> list[AuditLog]:
    async with world.maker() as db:
        return list(
            (
                await db.execute(
                    select(AuditLog)
                    .where(AuditLog.resource == f"context:{ctx}")
                    .order_by(AuditLog.id)
                )
            ).scalars()
        )


async def _events(world: TurnWorld, ctx: UUID) -> list[OperationHistory]:
    async with world.maker() as db:
        return list(
            (
                await db.execute(select(OperationHistory).where(OperationHistory.context_id == ctx))
            ).scalars()
        )


async def _config(world: TurnWorld, ctx: UUID, *, lane: bool) -> None:
    from config.settings import get_settings
    from repositories.config_repository import search_config_defaults

    async with world.maker() as db:
        db.add(
            ContextSearchConfig(
                context_id=ctx, user_facts_lane=lane, **search_config_defaults(get_settings())
            )
        )
        await db.commit()


def _update(**fields) -> ContextSearchConfigUpdate:
    return ContextSearchConfigUpdate(
        semantic_weight=0.6,
        bm25_weight=0.4,
        fetch_factor=3,
        use_rerank=False,
        reranker_provider="voyage",
        reranker_model="rerank-2",
        **fields,
    )


# ---------------------------------------------------------------- 8 to 11


@pytest.mark.parametrize("config", ["lane_off", "no_row", "lane_on"])
async def test_turning_on(world: TurnWorld, config: str) -> None:
    owner, _ws, ctx = await _setup(world)
    if config != "no_row":
        await _config(world, ctx, lane=config == "lane_on")

    result = await _enable(world, ctx, owner)

    assert result.changed is True
    assert result.lane_turned_on is (config != "lane_on")
    assert await _lane(world, ctx) is True
    row = await _row(world, ctx)
    assert row.store_turns is True
    assert row.store_turns_changed_by == owner
    assert row.store_turns_changed_at is not None
    audits = await _audits(world, ctx)
    assert [a.action for a in audits] == ["context.store_turns_enabled"]
    assert audits[0].user_metadata == {
        "via": "web",
        "notice_version": turn_store.TURN_NOTICE_VERSION,
        "retention_days": turn_store.effective_retention_days(row),
        "unjudged_hold_days": turn_store.unjudged_hold_days(),
        "lane_turned_on": config != "lane_on",
    }
    events = await _events(world, ctx)
    assert [(e.operation, e.changed_fields) for e in events] == [
        ("context.updated", ["store_turns"])
    ]


@pytest.mark.parametrize("ack", [None, "0", "1", "2", "4"])
async def test_without_the_version_nothing_changes(world: TurnWorld, ack) -> None:
    owner, _ws, ctx = await _setup(world)
    await _config(world, ctx, lane=False)
    result = await _enable(world, ctx, owner, ack=ack)
    assert (result.changed, result.notice_required) == (False, True)
    row = await _row(world, ctx)
    assert (row.store_turns, row.store_turns_changed_at) == (False, None)
    assert await _lane(world, ctx) is False
    assert await _audits(world, ctx) == []


async def test_without_a_web_session_it_is_not_turned_on(world: TurnWorld) -> None:
    """#3104: the refusal is decided under the locks, before the enable checks
    and the ack; nothing changes. Sending the stored value stays no change."""
    from utils.exceptions import AuthorizationError

    owner, _ws, ctx = await _setup(world)
    await _config(world, ctx, lane=False)
    async with world.maker() as db:
        with pytest.raises(AuthorizationError) as exc:
            await turn_store.set_store_turns(
                db,
                ctx,
                user_id=owner,
                enabled=True,
                ack=turn_store.TURN_NOTICE_VERSION,
                via="mcp",
                authorised_creator=owner,
                web_session=False,
            )
        await db.rollback()
    assert exc.value.reason == "store_turns_web_session"
    row = await _row(world, ctx)
    assert (row.store_turns, row.store_turns_changed_at) == (False, None)
    assert await _lane(world, ctx) is False
    assert await _audits(world, ctx) == []

    await _enable(world, ctx, owner)
    async with world.maker() as db:
        again = await turn_store.set_store_turns(
            db,
            ctx,
            user_id=owner,
            enabled=True,
            ack=None,
            via="api",
            authorised_creator=owner,
            web_session=False,
        )
        await db.rollback()
    assert again.changed is False


async def test_the_stored_value_is_not_a_change(world: TurnWorld) -> None:
    owner, _ws, ctx = await _setup(world)
    await _enable(world, ctx, owner)
    stamp = (await _row(world, ctx)).store_turns_changed_at
    result = await _enable(world, ctx, owner)
    assert result.changed is False
    assert (await _row(world, ctx)).store_turns_changed_at == stamp
    assert len(await _audits(world, ctx)) == 1
    async with world.maker() as db:
        off = await turn_store.set_store_turns(
            db,
            (await _setup(world))[2],
            user_id=owner,
            enabled=False,
            ack=None,
            via="web",
            authorised_creator=owner,
            web_session=True,
        )
        await db.commit()
    assert off.changed is False


async def test_turning_off_keeps_the_lane_and_the_rows(world: TurnWorld) -> None:
    owner, _ws, ctx = await _setup(world)
    await _enable(world, ctx, owner)
    turn = await world.memory(ctx, turn=True)
    async with world.maker() as db:
        result = await turn_store.set_store_turns(
            db,
            ctx,
            user_id=owner,
            enabled=False,
            ack=None,
            via="api",
            authorised_creator=owner,
            web_session=False,
        )
        await db.commit()
    assert result.changed is True
    row = await _row(world, ctx)
    assert row.store_turns is False
    assert row.store_turns_changed_by == owner
    assert await _lane(world, ctx) is True
    async with world.maker() as db:
        from models.memory import Memory

        assert (await db.get(Memory, turn)).deleted_at is None
    assert [a.action for a in await _audits(world, ctx)] == [
        "context.store_turns_enabled",
        "context.store_turns_disabled",
    ]


async def test_retention_days(world: TurnWorld) -> None:
    owner, _ws, ctx = await _setup(world)
    async with world.maker() as db:
        assert await turn_store.set_turn_retention_days(db, ctx, user_id=owner, days=12, via="web")
        await db.commit()
    async with world.maker() as db:
        assert not await turn_store.set_turn_retention_days(
            db, ctx, user_id=owner, days=12, via="web"
        )
        assert await turn_store.set_turn_retention_days(
            db, ctx, user_id=owner, days=None, via="web"
        )
        await db.commit()
    assert (await _row(world, ctx)).turn_retention_days is None
    assert [a.action for a in await _audits(world, ctx)] == [
        "context.turn_retention_changed",
        "context.turn_retention_changed",
    ]


# ---------------------------------------------------------------- the enable checks


async def test_a_live_share_key_refuses_and_a_revoked_one_does_not(world: TurnWorld) -> None:
    owner, _ws, ctx = await _setup(world)
    other = await world.user("other")
    key_id = await _share_key(world, ctx, other)
    with pytest.raises(ConflictError) as exc:
        await _enable(world, ctx, owner)
    assert exc.value.details["reason"] == "store_turns_share_key"
    await world.execute(update(ShareKey).where(ShareKey.id == key_id).values(revoked_at=utcnow()))
    assert (await _enable(world, ctx, owner)).changed is True


async def test_an_expired_share_key_does_not_refuse(world: TurnWorld) -> None:
    owner, _ws, ctx = await _setup(world)
    await _share_key(world, ctx, owner, expires=utcnow() - timedelta(days=1))
    assert (await _enable(world, ctx, owner)).changed is True


async def test_a_shared_context_is_refused(world: TurnWorld) -> None:
    owner, _ws, ctx = await _setup(world, is_private=False)
    with pytest.raises(ConflictError) as exc:
        await _enable(world, ctx, owner)
    assert exc.value.details["reason"] == "store_turns_private_only"


async def _share_key(world: TurnWorld, ctx: UUID, user: str, *, expires=None) -> int:
    async with world.maker() as db:
        key = ShareKey(
            key_hash=uuid4().hex + uuid4().hex,
            key_prefix="sk_test",
            name=f"k-{uuid4().hex[:6]}",
            user_id=user,
            context_id=ctx,
            expires_at=expires or utcnow() + timedelta(days=7),
        )
        db.add(key)
        await db.commit()
        return key.id


# ---------------------------------------------------------------- 12


async def test_two_concurrent_enables_write_one_audit_row(world: TurnWorld) -> None:
    owner, _ws, ctx = await _setup(world)
    results = await asyncio.gather(_enable(world, ctx, owner), _enable(world, ctx, owner))
    assert sorted(r.changed for r in results) == [False, True]
    assert len(await _audits(world, ctx)) == 1


@pytest.mark.parametrize("enable_first", [True, False])
async def test_enable_against_a_lane_off_update(world: TurnWorld, enable_first: bool) -> None:
    owner, _ws, ctx = await _setup(world)
    await _config(world, ctx, lane=True)
    lane_off = _update(user_facts_lane=False)
    async with world.maker() as first, world.maker() as second:
        if enable_first:
            await turn_store.set_store_turns(
                first,
                ctx,
                user_id=owner,
                enabled=True,
                ack=turn_store.TURN_NOTICE_VERSION,
                via="web",
                authorised_creator=owner,
                web_session=True,
            )
            pid = await backend_pid(second)
            waiting = asyncio.ensure_future(
                ContextSearchConfigRepository(second).update(ctx, lane_off)
            )
            await wait_blocked(world.maker, pid)
            await first.commit()
            with pytest.raises(ConflictError) as exc:
                await waiting
            assert exc.value.details["reason"] == "store_turns_on"
            await second.rollback()
        else:
            await ContextSearchConfigRepository(first).update(ctx, lane_off)
            await first.commit()
            await turn_store.set_store_turns(
                second,
                ctx,
                user_id=owner,
                enabled=True,
                ack=turn_store.TURN_NOTICE_VERSION,
                via="web",
                authorised_creator=owner,
                web_session=True,
            )
            await second.commit()
    on = (await _row(world, ctx)).store_turns
    lane = await _lane(world, ctx)
    assert not (on and lane is not True)


@pytest.mark.parametrize("enable_first", [True, False])
async def test_enable_against_a_share_key_mint(world: TurnWorld, enable_first: bool) -> None:
    owner, _ws, ctx = await _setup(world)

    async def mint(db: AsyncSession) -> None:
        await turn_store.refuse_if_turns(db, ctx)
        db.add(
            ShareKey(
                key_hash=uuid4().hex + uuid4().hex,
                key_prefix="sk_test",
                name=f"k-{uuid4().hex[:6]}",
                user_id=owner,
                context_id=ctx,
                expires_at=utcnow() + timedelta(days=7),
            )
        )
        await db.flush()

    async with world.maker() as first, world.maker() as second:
        if enable_first:
            await turn_store.set_store_turns(
                first,
                ctx,
                user_id=owner,
                enabled=True,
                ack=turn_store.TURN_NOTICE_VERSION,
                via="web",
                authorised_creator=owner,
                web_session=True,
            )
            pid = await backend_pid(second)
            waiting = asyncio.ensure_future(mint(second))
            await wait_blocked(world.maker, pid)
            await first.commit()
            with pytest.raises(ConflictError) as exc:
                await waiting
            assert exc.value.details["reason"] == "store_turns_on"
            await second.rollback()
        else:
            await mint(first)
            pid = await backend_pid(second)
            waiting = asyncio.ensure_future(
                turn_store.set_store_turns(
                    second,
                    ctx,
                    user_id=owner,
                    enabled=True,
                    ack=turn_store.TURN_NOTICE_VERSION,
                    via="web",
                    authorised_creator=owner,
                    web_session=True,
                )
            )
            await wait_blocked(world.maker, pid)
            await first.commit()
            with pytest.raises(ConflictError) as exc:
                await waiting
            assert exc.value.details["reason"] == "store_turns_share_key"
            await second.rollback()
    on = (await _row(world, ctx)).store_turns
    async with world.maker() as db:
        live = await turn_store.has_live_share_key(db, ctx)
    assert not (on and live)


# ---------------------------------------------------------------- 13


async def test_the_search_config_guard_and_the_reset(world: TurnWorld) -> None:
    owner, _ws, ctx = await _setup(world)
    await _enable(world, ctx, owner)
    for change in (
        _update(user_facts_lane=False),
        _update(user_fact_mark="off"),
    ):
        async with world.maker() as db:
            with pytest.raises(ConflictError) as exc:
                await ContextSearchConfigRepository(db).update(ctx, change)
            assert exc.value.details["reason"] == "store_turns_on"
            await db.rollback()
    async with world.maker() as db:
        await ContextSearchConfigRepository(db).reset_to_default(ctx)
        await db.commit()
    assert await _lane(world, ctx) is True


# ---------------------------------------------------------------- 15


async def test_the_creator_transfer_turns_it_off(world: TurnWorld, capsys) -> None:
    from cli.transfer_context_creator import _print_plan, transfer_context_creator

    owner, ws, on_ctx = await _setup(world)
    other = await world.user("to")
    await world.member(ws, other, "admin")
    never = await world.context(ws, owner)
    await _enable(world, on_ctx, owner)

    async with world.maker() as db:
        plan = await transfer_context_creator(
            db, from_user_id=owner, to_user_id=other, workspace_id=ws, dry_run=True
        )
        _print_plan(plan)
        await db.rollback()
    assert "store_turns will be turned off" in capsys.readouterr().out
    assert (await _row(world, on_ctx)).store_turns is True

    with (
        patch(
            "cli.transfer_context_creator.resolve_collection_name",
            AsyncMock(return_value="test_collection"),
        ),
        patch("cli.transfer_context_creator.update_memory_payload_in_qdrant", AsyncMock()),
    ):
        async with world.maker() as db:
            await transfer_context_creator(
                db, from_user_id=owner, to_user_id=other, workspace_id=ws, dry_run=False
            )
    row = await _row(world, on_ctx)
    assert (row.store_turns, row.store_turns_changed_by, row.created_by) == (False, None, other)
    assert row.store_turns_changed_at is not None
    events = [e for e in await _events(world, on_ctx) if e.surface == "system"]
    assert [e.changed_fields for e in events] == [["store_turns"]]
    untouched = await _row(world, never)
    assert (untouched.store_turns_changed_at, untouched.created_by) == (None, other)


async def test_an_admin_deletion_with_a_successor_turns_it_off(world: TurnWorld) -> None:
    from services.user_deletion_service import transfer_user_ownership

    owner = await world.user("owner")
    departing = await world.user("departing")
    writer = await world.user("writer")
    ws = await world.workspace(owner)
    await world.member(ws, departing)
    await world.member(ws, writer)
    on_ctx = await world.context(ws, departing)
    never = await world.context(ws, departing)
    for ctx in (on_ctx, never):
        await world.memory(ctx, user_id=writer)
    await _enable(world, on_ctx, departing)

    async with world.maker() as db:
        await transfer_user_ownership(
            db,
            departing,
            workspace_transfers={},
            context_transfers={on_ctx: owner, never: owner},
            actor_email="admin@example.com",
            actor_user_id=owner,
        )
        await db.commit()
    row = await _row(world, on_ctx)
    assert (row.store_turns, row.store_turns_changed_by, row.created_by) == (False, None, owner)
    untouched = await _row(world, never)
    assert (untouched.store_turns_changed_at, untouched.created_by) == (None, owner)


async def test_a_hand_over_reads_the_setting_as_committed_now(world: TurnWorld) -> None:
    """The site loaded the context while the setting was off; an enable
    commits before the hand-over writes: the hand-over still turns it off."""
    owner, ws, ctx = await _setup(world)
    other = await world.user("to")
    await world.member(ws, other, "admin")
    async with world.maker() as db:
        context = await db.get(Context, ctx)
        assert context is not None and context.store_turns is False
        await _enable(world, ctx, owner)
        context.created_by = other
        assert await turn_store.turn_off_for_handover(db, context) is True
        assert context.store_turns is False
        await db.commit()
    row = await _row(world, ctx)
    assert (row.store_turns, row.store_turns_changed_by, row.created_by) == (False, None, other)
    events = [e for e in await _events(world, ctx) if e.surface == "system"]
    assert [e.changed_fields for e in events] == [["store_turns"]]


async def test_an_enable_queued_behind_a_hand_over_is_refused(world: TurnWorld) -> None:
    """The enable passed its owner check before the hand-over; under the
    locks it meets the new creator and changes nothing."""
    owner, ws, ctx = await _setup(world)
    other = await world.user("to")
    await world.member(ws, other, "admin")
    async with world.maker() as first, world.maker() as second:
        context = await first.get(Context, ctx)
        assert context is not None
        context.created_by = other
        assert await turn_store.turn_off_for_handover(first, context) is False
        pid = await backend_pid(second)
        waiting = asyncio.ensure_future(
            turn_store.set_store_turns(
                second,
                ctx,
                user_id=owner,
                enabled=True,
                ack=turn_store.TURN_NOTICE_VERSION,
                via="web",
                authorised_creator=owner,
                web_session=True,
            )
        )
        await wait_blocked(world.maker, pid)
        await first.commit()
        with pytest.raises(ConflictError) as exc:
            await waiting
        assert exc.value.details["reason"] == "store_turns_changed"
        await second.rollback()
    row = await _row(world, ctx)
    assert (row.store_turns, row.created_by) == (False, other)
    assert await _audits(world, ctx) == []


async def test_counts_live_turns_in_the_guard(world: TurnWorld) -> None:
    owner, _ws, ctx = await _setup(world)
    turn = await world.memory(ctx, turn=True)
    async with world.maker() as db:
        with pytest.raises(ConflictError) as exc:
            await turn_store.refuse_if_turns(db, ctx)
        assert exc.value.details["reason"] == "stored_turns_remain"
        await turn_store.refuse_if_turns(db, ctx, rows=False)
        await db.rollback()
    from models.memory import Memory

    await world.execute(update(Memory).where(Memory.id == turn).values(deleted_at=utcnow()))
    async with world.maker() as db:
        await turn_store.refuse_if_turns(db, ctx)
        await db.rollback()
    async with world.maker() as db:
        assert (
            await db.scalar(
                select(func.count()).select_from(AuditLog).where(AuditLog.user_id == owner)
            )
        ) == 0
