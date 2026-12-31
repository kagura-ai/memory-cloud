"""Rows, snapshots and measured calls for the tests of the fixed context settings (#3395)."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from structlog.testing import capture_logs

from auth.resource_tokens import ResourceTokenManager
from config.plan_tiers import PLAN_TIERS, has_feature
from config.settings import get_settings
from models.auth import AuditLog, Context
from models.config import ContextSearchConfig
from models.memory import Memory
from models.operation_history import OperationHistory
from models.public_mcp import PublicMcpEndpoint
from models.resource import Resource, ResourceToken
from models.sleep import SleepLaneDecision
from services import lane_picks, resource_lookup, turn_store, workspace_slot_gate
from services.fixed_settings import FIXED_CONTEXT_SETTINGS
from tests.integration._kind_checks import KIND_READ, kind_reads, violating_value
from tests.integration._slot_world import SlotWorld, StatementRecorder
from tests.structlog_state import preserved_structlog_config
from utils.datetime import utcnow
from utils.exceptions import FixedSettingError

FIXED_MESSAGE = (
    "This setting has a fixed value in a workspace of a host profile and cannot be changed."
)
KIND_HELP = (
    "A workspace of a host profile does not allow this. Repeating the call gives the same answer."
)
KINDS = ("standard", "profile")
NO_FEATURE = "free"


def plan_with(feature: str) -> str:
    """The lowest plan that carries ``feature``."""
    return next(name for name in PLAN_TIERS if has_feature(name, feature))


def plan_gate(feature: str, plan: str, required: str, label: str) -> dict[str, Any]:
    """The details of the plan refusal of ``feature`` (REST and MCP carry the same)."""
    return {
        "gate": "plan",
        "feature": feature,
        "required_plan": required,
        "required_plan_display": label,
        "current_plan": plan,
    }


# The one plan that has every feature these tests need; and a plan without
# shared contexts that has room for a second context.
EVERY_FEATURE = plan_with("resources")
ROOM_WITHOUT_SHARED = next(
    name
    for name, tier in PLAN_TIERS.items()
    if tier.max_contexts_per_workspace > 1 and not has_feature(name, "shared_contexts")
)


@dataclass(frozen=True)
class Pair:
    """A standard and a profile workspace of one owner on one plan, each with
    one private context of the owner."""

    owner: str
    workspaces: dict[str, UUID]
    contexts: dict[str, UUID]
    maker: async_sessionmaker[AsyncSession]


async def make_pair(
    world: SlotWorld, plan: str, *, members: dict[str, str] | None = None, **values: Any
) -> Pair:
    """``values``: further columns of both contexts."""
    owner = await world.user("fixed")
    workspaces = {
        "standard": await world.workspace(owner, plan=plan, members=members),
        "profile": await world.workspace(owner, plan=plan, members=members, profile="third"),
    }
    contexts = {kind: uuid4() for kind in KINDS}
    async with world.maker() as db:
        for kind, context_id in contexts.items():
            row = {"is_private": True, **values}
            db.add(
                Context(
                    id=context_id,
                    workspace_id=workspaces[kind],
                    name=f"fixed-{context_id.hex[:8]}",
                    created_by=owner,
                    **row,
                )
            )
        await db.commit()
    return Pair(owner, workspaces, contexts, world.maker)


def changes_of(names: Any) -> list[tuple[str, object]]:
    """Each fixed setting among ``names`` with a value other than the fixed one."""
    return [(name, violating_value(name)) for name in FIXED_CONTEXT_SETTINGS if name in names]


def unique(change: dict[str, Any]) -> dict[str, Any]:
    """The change with a slug of its own: resource IDs are unique on the server."""
    if not change.get("resource_id"):
        return change
    return {**change, "resource_id": f"fixed-{uuid4().hex[:12]}"}


async def stored(maker: async_sessionmaker[AsyncSession], workspace_id: UUID) -> dict[str, Any]:
    """What a refused call must leave as it is: every column of the workspace's
    contexts, its tokens, and the number of rows of the other tables."""
    async with maker() as db:
        contexts = list(
            await db.scalars(
                select(Context).where(Context.workspace_id == workspace_id).order_by(Context.id)
            )
        )
        ids = [c.id for c in contexts]
        tokens = await db.execute(
            select(ResourceToken.id, ResourceToken.is_active)
            .where(ResourceToken.workspace_id == workspace_id)
            .order_by(ResourceToken.id)
        )
        picks = await db.execute(
            select(SleepLaneDecision.memory_id, SleepLaneDecision.state)
            .where(SleepLaneDecision.workspace_id == workspace_id)
            .order_by(SleepLaneDecision.memory_id)
        )

        async def count(model: Any, where: Any) -> int:
            return await db.scalar(select(func.count()).select_from(model).where(where)) or 0

        return {
            "contexts": [columns(row) for row in contexts],
            "tokens": [tuple(row) for row in tokens],
            "picks": [tuple(row) for row in picks],
            "configs": await count(ContextSearchConfig, ContextSearchConfig.context_id.in_(ids)),
            "resources": await count(Resource, Resource.workspace_id == workspace_id),
            "endpoints": await count(
                PublicMcpEndpoint, PublicMcpEndpoint.workspace_id == workspace_id
            ),
            "history": await count(OperationHistory, OperationHistory.workspace_id == workspace_id),
            "audit": await count(
                AuditLog, AuditLog.resource.in_([f"context:{context_id}" for context_id in ids])
            ),
        }


def columns(row: Context) -> dict[str, Any]:
    return {c.key: getattr(row, c.key) for c in Context.__table__.columns}


def fixed_details(*settings: str) -> dict[str, Any]:
    return {"reason": "fixed_setting", "setting": settings[0], "settings": list(settings)}


@dataclass(frozen=True)
class Run:
    """One call: what it returned or raised, its statements and its log events."""

    answer: Any
    statements: list[str]
    kind_reads: list[str]
    events: list[str]

    @property
    def cost(self) -> tuple[int, int]:
        """(statements, kind reads among them)."""
        return len(self.statements), len(self.kind_reads)

    @property
    def writes(self) -> list[str]:
        return [s for s in self.statements if s.startswith(("INSERT", "UPDATE", "DELETE"))]


def assert_fixed_setting_error(answer: Any, *settings: str) -> None:
    assert isinstance(answer, FixedSettingError), answer
    assert (answer.status_code, answer.error_code) == (409, "WS-KIND-002")
    assert (answer.message, answer.details) == (FIXED_MESSAGE, fixed_details(*settings))


def fixed_envelope(*settings: str) -> dict[str, Any]:
    """The whole reply of an MCP tool."""
    return {
        "status": "error",
        "error": "conflict",
        "message": FIXED_MESSAGE,
        "help": KIND_HELP,
        **fixed_details(*settings),
    }


def assert_stopped_at_the_kind_read(done: Run) -> None:
    """Nothing was written, and the kind read was the last statement."""
    assert done.writes == []
    assert done.kind_reads == [KIND_READ]
    assert done.statements[-1] == KIND_READ


async def measure(engine: Any, call: Callable[[], Awaitable[Any]]) -> Run:
    get_settings()  # the first read logs the effective plans
    with preserved_structlog_config(), capture_logs() as logs:
        with StatementRecorder(engine) as recorder:
            try:
                answer: Any = await call()
            except Exception as exc:  # noqa: BLE001 — the refusal is the answer
                answer = exc
            statements = list(recorder.statements)
    return Run(answer, statements, kind_reads(recorder), [str(entry["event"]) for entry in logs])


async def run(
    engine: Any,
    maker: async_sessionmaker[AsyncSession],
    call: Callable[[AsyncSession], Awaitable[Any]],
) -> Run:
    """``call`` on a session of its own (the kind memo lives in the session),
    rolled back afterwards. A returned context is shown by its columns."""
    async with maker() as db:
        measured = await measure(engine, lambda: call(db))
        if isinstance(measured.answer, Context):
            measured = replace(measured, answer=columns(measured.answer))
        await db.rollback()
    return measured


async def run_tool(
    engine: Any,
    maker: async_sessionmaker[AsyncSession],
    handler: Callable[..., Awaitable[Any]],
    args: dict[str, Any],
    user_id: str,
    workspace_id: UUID,
) -> Run:
    """An MCP handler on a session of its own; the answer is the decoded reply."""

    async def get_db() -> AsyncIterator[AsyncSession]:
        async with maker() as db:
            yield db

    with (
        patch("db.base.get_db", new=get_db),
        patch("mcp_server.tools.context._log_tool_usage", new=AsyncMock()),
        patch("mcp_server.tools.resource._log_tool_usage", new=AsyncMock()) as usage,
    ):
        measured = await measure(engine, lambda: handler(args, user_id, workspace_id))
    if isinstance(measured.answer, Exception):
        raise measured.answer
    reply = json.loads(measured.answer[0].text)
    if reply.get("error"):
        assert usage.await_count == 0, "a refusal before the first write logs no usage"
    return replace(measured, answer=reply)


async def add_token(pair: Pair, kind: str, resource_id: str) -> None:
    """The ``resources`` row of ``resource_id`` with one active token."""
    async with pair.maker() as db:
        resource_pk = await resource_lookup.upsert_resource(
            db, pair.workspaces[kind], resource_id, name=resource_id, created_by=pair.owner
        )
        await ResourceTokenManager(db).create_token(
            resource_id,
            resource_pk=resource_pk,
            workspace_id=pair.workspaces[kind],
            created_by=pair.owner,
        )
        await db.commit()


async def add_pick(pair: Pair, kind: str) -> None:
    """One memory of the context that Sleep's lane picker picked."""
    async with pair.maker() as db:
        memory = Memory(
            id=uuid4(),
            user_id=pair.owner,
            workspace_id=pair.workspaces[kind],
            context_id=pair.contexts[kind],
            summary="Picked",
            content="Picked",
            type="fact",
            client="pytest",
        )
        db.add(memory)
        await db.flush()
        db.add(
            SleepLaneDecision(
                memory_id=memory.id,
                workspace_id=pair.workspaces[kind],
                context_id=pair.contexts[kind],
                text_digest="0" * 32,
                p=0.9,
                reason="preference",
                judged_at=utcnow(),
                state="picked",
                prior_type="note",
                applied_at=utcnow(),
            )
        )
        await db.commit()


@contextmanager
def side_effects() -> Iterator[SimpleNamespace]:
    """The side effects of the context writers, watched: ``ran()`` names those
    that ran. The slot gate is apart (``slot``): reading a context passes it too."""
    collection = AsyncMock()
    with (
        patch.object(
            turn_store, "refuse_if_turns", side_effect=turn_store.refuse_if_turns
        ) as guard,
        patch.object(lane_picks, "withdraw", side_effect=lane_picks.withdraw) as withdraw,
        patch.object(
            turn_store, "set_store_turns", side_effect=turn_store.set_store_turns
        ) as set_turns,
        patch.object(
            resource_lookup, "upsert_resource", side_effect=resource_lookup.upsert_resource
        ) as upsert,
        patch(
            "services.context_service.ensure_slot_active",
            side_effect=workspace_slot_gate.ensure_slot_active,
        ) as slot,
        patch("services.context_service.ContextService._ensure_context_collection", collection),
    ):
        watched = {
            "refuse_if_turns": guard,
            "withdraw": withdraw,
            "set_store_turns": set_turns,
            "upsert_resource": upsert,
            "collection": collection,
        }
        yield SimpleNamespace(
            slot=slot, ran=lambda: [name for name, spy in watched.items() if spy.await_count]
        )
