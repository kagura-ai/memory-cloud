"""``SessionBootstrapService`` composes the session-start lanes on real Postgres (#1851)."""

from __future__ import annotations

from datetime import datetime, timedelta
from functools import partial
from unittest.mock import patch
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text

from mcp_server.tools._helpers import _context_response_fields
from mcp_server.tools.bootstrap import envelope_budget
from mcp_server.tools.context import _guardrails_field
from models.auth import Context, User, Workspace, WorkspaceMember, WorkspaceRole
from models.memory import EDGE_TYPE_SUPERSEDES, Memory, NeuralMemoryEdge
from services.memory_listing import changes_since, decode_change_cursor
from services.session_bootstrap_service import (
    COMPONENTS,
    INDEX_GUARDRAIL_ROWS,
    SessionBootstrapService,
    window_start_cursor,
)
from utils.datetime import utcnow
from utils.response_budget import json_chars


async def _scope(db, owner: str, *, private: bool = False) -> tuple[Workspace, Context]:
    db.add(User(email=f"{owner}@test.example", user_id=owner, role="user"))
    await db.flush()
    ws = Workspace(
        id=uuid4(),
        name=f"sb-ws-{uuid4().hex[:8]}",
        plan_name="free",
        owner_user_id=owner,
        daily_api_limit=5000,
        weekly_api_limit=25000,
    )
    db.add(ws)
    await db.flush()
    # load_pinned reads through ContextService.get_context: membership is required.
    db.add(WorkspaceMember(workspace_id=ws.id, user_id=owner, role=WorkspaceRole.OWNER))
    ctx = Context(
        id=uuid4(),
        workspace_id=ws.id,
        name=f"sb-ctx-{uuid4().hex[:8]}",
        created_by=owner,
        is_private=private,
        trust_tier="trusted",
    )
    db.add(ctx)
    await db.flush()
    return ws, ctx


async def _row(db, user_id: str, ws: UUID, ctx: UUID, **over) -> Memory:
    base = {
        "id": uuid4(),
        "user_id": user_id,
        "workspace_id": ws,
        "context_id": ctx,
        "summary": over.pop("summary", "row"),
        "content": "content",
        "type": "note",
        "importance": 0.5,
        "confidence": 1.0,
        "client": "pytest",
        "source": "manual",
        "source_type": "manual",
        "created_at": utcnow(),
        "embedding_status": "success",
    }
    base.update(over)
    mem = Memory(**base)
    db.add(mem)
    await db.flush()
    return mem


@pytest.fixture
async def seeded(db_session):
    owner = f"o-{uuid4().hex[:6]}"
    ws, ctx = await _scope(db_session, owner)
    now = utcnow()
    next_month = now + timedelta(days=40)
    rows = {
        "pinned": await _row(
            db_session, owner, ws.id, ctx.id, summary="standing rule", delivery_mode="always"
        ),
        "due": await _row(
            db_session,
            owner,
            ws.id,
            ctx.id,
            summary="renew the certificate",
            type="time",
            # Normalised the way remember() stores it (MemoryService._apply_time_trigger).
            details={
                "trigger": {
                    "year": next_month.year,
                    "month": next_month.month,
                    "from": next_month.strftime("%Y-%m-01T00:00:00"),
                    "until": next_month.strftime("%Y-%m-28T23:59:59"),
                }
            },
        ),
        "recent": await _row(
            db_session,
            owner,
            ws.id,
            ctx.id,
            summary="yesterday's decision",
            created_at=now - timedelta(days=1),
        ),
        "old": await _row(
            db_session,
            owner,
            ws.id,
            ctx.id,
            summary="last month's note",
            created_at=now - timedelta(days=30),
        ),
    }
    await db_session.commit()
    await db_session.refresh(ctx)
    return owner, ws, ctx, rows


async def _build(db, owner, ws, ctx, **kw):
    kw.setdefault("since", utcnow() - timedelta(days=7))
    kw.setdefault("max_chars", 20_000)
    return await SessionBootstrapService(db).build(
        user_id=owner, workspace_id=ws.id, context=ctx, **kw
    )


@pytest.mark.asyncio
async def test_all_lanes_return_in_one_envelope(db_session, seeded):
    owner, ws, ctx, rows = seeded

    async def provider():
        return {"guardrails": {"items": []}}

    env = await _build(db_session, owner, ws, ctx, guardrails_provider=provider)

    assert env["status"] == "success" and env["degraded"] is False
    assert env["context"]["id"] == str(ctx.id)
    assert env["guardrails"] == {"items": []}  # the handler's block passes through unchanged
    assert set(env["components"]) == set(COMPONENTS)
    pinned = env["components"]["pinned"]
    assert pinned["status"] == "ok"
    assert [m["memory_id"] for m in pinned["memories"]] == [str(rows["pinned"].id)]
    assert pinned["cap"] == 20 and pinned["truncated"] is False
    upcoming = env["components"]["upcoming"]
    assert upcoming["status"] == "ok"
    assert [r["memory_id"] for r in upcoming["results"]] == [str(rows["due"].id)]
    changes = env["components"]["changes"]
    assert changes["status"] == "ok" and changes["has_more"] is False
    created = {c["memory_id"] for c in changes["changes"] if c["kind"] == "created"}
    assert str(rows["recent"].id) in created and str(rows["pinned"].id) in created
    assert str(rows["old"].id) not in {c["memory_id"] for c in changes["changes"]}
    assert env["since"].endswith("Z") and env["generated_at"].endswith("Z")


@pytest.mark.asyncio
async def test_include_narrows_the_components(db_session, seeded):
    owner, ws, ctx, _ = seeded
    env = await _build(db_session, owner, ws, ctx, include=("changes",))
    assert set(env["components"]) == {"changes"}
    assert "guardrails" not in env  # none passed: the key is simply absent


@pytest.mark.asyncio
async def test_a_failing_lane_degrades_without_sinking_the_others(db_session, seeded, monkeypatch):
    owner, ws, ctx, rows = seeded
    pinned_id = str(rows["pinned"].id)  # read before the lane's rollback expires the row

    async def boom(self, context_id):
        raise RuntimeError("time index down")

    monkeypatch.setattr(SessionBootstrapService, "_upcoming", boom)
    env = await _build(db_session, owner, ws, ctx)
    assert env["degraded"] is True
    assert env["components"]["upcoming"] == {"status": "error", "error": "component_failed"}
    assert env["components"]["pinned"]["status"] == "ok"
    assert env["components"]["changes"]["status"] == "ok"
    assert [m["memory_id"] for m in env["components"]["pinned"]["memories"]] == [pinned_id]


@pytest.mark.asyncio
async def test_a_small_budget_truncates_and_says_so(db_session, seeded):
    owner, ws, ctx, _ = seeded
    for i in range(12):
        await _row(db_session, owner, ws.id, ctx.id, summary=f"filler {i} " + "x" * 300)
    await db_session.commit()
    full = await _build(db_session, owner, ws, ctx)
    # The context block and instructions are never cut: the budget must leave
    # room for them plus a few items.
    shell = dict(full, components={})
    budget = json_chars(shell) + 1_200
    env = await _build(db_session, owner, ws, ctx, max_chars=budget)
    assert json_chars(env) <= budget < json_chars(full)
    changes = env["components"]["changes"]
    assert changes["truncated"] is True and changes["has_more"] is True
    assert len(changes["changes"]) < len(full["components"]["changes"]["changes"])
    assert env["components"]["pinned"]["memories"]  # the pinned lane is cut last
    assert env["context"]["id"] == str(ctx.id)
    # Paging on from the cut page reproduces the rest: nothing skipped, nothing twice.
    rest = await changes_since(
        db_session,
        context_id=ctx.id,
        owner_user_id=None,
        since=utcnow() - timedelta(days=7),
        until=None,
        cursor=changes["next_cursor"],
        limit=50,
    )
    seen = [c["memory_id"] for c in changes["changes"]] + [str(c.memory_id) for c in rest.changes]
    assert seen == [c["memory_id"] for c in full["components"]["changes"]["changes"]]


@pytest.mark.asyncio
async def test_a_failing_guardrails_read_rolls_back_without_sinking_the_lanes(db_session, seeded):
    """The guardrails block is read between the context block and the lanes; its
    fail-open rollback (as ``_guardrails_field`` does) must leave the lanes and
    the caller's Context usable."""
    owner, ws, ctx, rows = seeded
    pinned_id = str(rows["pinned"].id)

    async def failing_provider():
        try:
            await db_session.execute(text("SELECT * FROM no_such_table_1851"))
        except Exception:
            await db_session.rollback()  # what the fail-open read does
            return {"guardrails": None}
        return {}

    env = await _build(db_session, owner, ws, ctx, guardrails_provider=failing_provider)
    assert env["guardrails"] is None
    assert env["degraded"] is False
    assert [m["memory_id"] for m in env["components"]["pinned"]["memories"]] == [pinned_id]
    assert env["context"]["id"] == str(ctx.id)


def test_window_start_cursor_sorts_before_every_event_in_the_window():
    since = datetime(2026, 10, 1, 12, 0)
    at, kind, mid = decode_change_cursor(window_start_cursor(since))
    assert (at, kind, mid) == (since, "created", UUID(int=0))


@pytest.mark.asyncio
async def test_a_database_error_in_one_lane_does_not_poison_the_session(db_session, seeded):
    """A failed statement leaves the session in a failed transaction; the lane's
    rollback must let the later lanes run (the agent bootstrap's boundary)."""
    owner, ws, ctx, rows = seeded
    recent_id = str(rows["recent"].id)  # read before the rollback expires the row
    ctx_id = ctx.id

    async def bad_sql(self, user_id, workspace_id, context_id):
        await self.db.execute(text("SELECT * FROM no_such_table_1851"))
        return {}

    with patch.object(SessionBootstrapService, "_pinned", bad_sql):
        env = await _build(db_session, owner, ws, ctx)
    assert env["degraded"] is True
    assert env["components"]["pinned"]["status"] == "error"
    assert env["components"]["upcoming"]["status"] == "ok"
    assert env["components"]["changes"]["status"] == "ok"
    assert recent_id in {c["memory_id"] for c in env["components"]["changes"]["changes"]}
    # The rollback expired the caller's Context; the handler reads its context
    # fields before build() for exactly this reason, and the envelope's block
    # was read before the lanes ran.
    assert env["context"]["id"] == str(ctx_id)


@pytest.mark.asyncio
async def test_private_context_lists_only_the_owners_changes(db_session):
    owner, other = f"o-{uuid4().hex[:6]}", f"x-{uuid4().hex[:6]}"
    ws, ctx = await _scope(db_session, owner, private=True)
    mine = await _row(db_session, owner, ws.id, ctx.id, summary="mine")
    await _row(db_session, other, ws.id, ctx.id, summary="theirs")
    await db_session.commit()
    await db_session.refresh(ctx)
    env = await _build(db_session, owner, ws, ctx, include=("changes",))
    assert [c["memory_id"] for c in env["components"]["changes"]["changes"]] == [str(mine.id)]


@pytest.mark.asyncio
async def test_changes_component_withholds_the_summary_of_a_forgotten_memory(db_session, seeded):
    """#1876: bootstrap reads the same log as ``changes_since`` — a forgotten
    memory's events are listed with their kind and time, without the summary."""
    owner, ws, ctx, rows = seeded
    now = utcnow()
    gone = await _row(
        db_session,
        owner,
        ws.id,
        ctx.id,
        summary="stored by mistake",
        created_at=now - timedelta(days=2),
        deleted_at=now - timedelta(days=1, hours=23),
    )
    await db_session.commit()
    await db_session.refresh(ctx)
    env = await _build(db_session, owner, ws, ctx, include=("changes",))
    changes = env["components"]["changes"]["changes"]
    events = [c for c in changes if c["memory_id"] == str(gone.id)]
    assert [c["kind"] for c in events] == ["created", "forgotten"]
    assert all(set(c) == {"memory_id", "kind", "at"} for c in events)
    assert "stored by mistake" not in str(env)
    recent = next(c for c in changes if c["memory_id"] == str(rows["recent"].id))
    assert recent["summary"] == "yesterday's decision"  # live rows keep theirs


# ------------------------------------------------------- format="index" (#2126)


def _key_paths(node, prefix=""):
    """Every key path in ``node`` in order; list members collapse to ``[]``."""
    if isinstance(node, dict):
        out = []
        for key, value in node.items():
            path = f"{prefix}.{key}" if prefix else key
            out.append(path)
            out.extend(_key_paths(value, path))
        return out
    if isinstance(node, list):
        seen: list[str] = []
        for item in node:
            for path in _key_paths(item, f"{prefix}[]"):
                if path not in seen:
                    seen.append(path)
        return seen
    return []


def _guardrails_provider(n: int = 3):
    async def provider():
        return {
            "guardrails": {
                "provenance": "notes context editors stored",
                "items": [
                    {
                        "memory_id": str(uuid4()),
                        "summary": f"guardrail {i} " + "never do the risky thing " * 8,
                        "importance": 0.9,
                        "authored_by_caller": False,
                        "source_type": "manual",
                    }
                    for i in range(n)
                ],
                "total_available": n,
                "truncated": False,
                "tool_triggered_version": 4,
            }
        }

    return provider


# The v0.114.0 key paths of a default call (no format, max_chars 20,000) on the
# ``seeded`` fixture with a guardrails block: an old plugin's reply must not change.
_V0114_DEFAULT_PATHS = [
    "status",
    "degraded",
    "context",
    "instructions",
    "guardrails",
    "guardrails.provenance",
    "guardrails.items",
    "guardrails.items[].memory_id",
    "guardrails.items[].summary",
    "guardrails.items[].importance",
    "guardrails.items[].authored_by_caller",
    "guardrails.items[].source_type",
    "guardrails.total_available",
    "guardrails.truncated",
    "guardrails.tool_triggered_version",
    "components",
    "components.pinned",
    "components.pinned.status",
    "components.pinned.memories",
    "components.pinned.memories[].memory_id",
    "components.pinned.memories[].summary",
    "components.pinned.memories[].context_summary",
    "components.pinned.memories[].type",
    "components.pinned.memories[].importance",
    "components.pinned.memories[].delivery_mode",
    "components.pinned.total_available",
    "components.pinned.truncated",
    "components.pinned.cap",
    "components.upcoming",
    "components.upcoming.status",
    "components.upcoming.results",
    "components.upcoming.results[].memory_id",
    "components.upcoming.results[].summary",
    "components.upcoming.results[].type",
    "components.upcoming.results[].trigger",
    "components.upcoming.results[].trigger.year",
    "components.upcoming.results[].trigger.month",
    "components.upcoming.results[].trigger.from",
    "components.upcoming.results[].trigger.until",
    "components.upcoming.from",
    "components.changes",
    "components.changes.status",
    "components.changes.changes",
    "components.changes.changes[].memory_id",
    "components.changes.changes[].kind",
    "components.changes.changes[].at",
    "components.changes.changes[].summary",
    "components.changes.has_more",
    "components.changes.next_cursor",
    "since",
    "generated_at",
]


@pytest.mark.asyncio
async def test_default_call_keeps_the_v0114_shape(db_session, seeded):
    """C8: an old plugin (no format, default budget) sees no change."""
    owner, ws, ctx, _ = seeded
    env = await _build(db_session, owner, ws, ctx, guardrails_provider=_guardrails_provider())
    paths = [p for p in _key_paths(env) if not p.startswith("context.")]
    assert paths == _V0114_DEFAULT_PATHS
    assert "format" not in env
    explicit = await _build(
        db_session, owner, ws, ctx, guardrails_provider=_guardrails_provider(), format="full"
    )
    assert [p for p in _key_paths(explicit) if not p.startswith("context.")] == paths


@pytest.mark.asyncio
async def test_index_envelope_rows_per_lane(db_session, seeded):
    owner, ws, ctx, rows = seeded
    now = utcnow()
    successor = await _row(db_session, owner, ws.id, ctx.id, summary="the newer fact")
    long_summary = "a decision about " + "the shape of the index rows " * 6
    replaced = await _row(
        db_session,
        owner,
        ws.id,
        ctx.id,
        summary=long_summary,
        created_at=now - timedelta(days=2),
    )
    db_session.add(
        NeuralMemoryEdge(
            user_id=owner,
            src_id=successor.id,
            dst_id=replaced.id,
            workspace_id=ws.id,
            context_id=ctx.id,
            edge_type=EDGE_TYPE_SUPERSEDES,
            weight=1.0,
            confidence=1.0,
            origin="declared",
            created_at=now - timedelta(days=1),
        )
    )
    gone = await _row(
        db_session,
        owner,
        ws.id,
        ctx.id,
        summary="stored by mistake",
        created_at=now - timedelta(days=2),
        deleted_at=now - timedelta(days=1, hours=23),
    )
    await db_session.commit()
    await db_session.refresh(ctx)
    env = await _build(
        db_session,
        owner,
        ws,
        ctx,
        guardrails_provider=_guardrails_provider(),
        format="index",
        max_chars=20_000,
    )
    assert list(env)[:4] == ["status", "format", "degraded", "context"]
    assert env["format"] == "index"
    assert "instructions" not in env and "context_summary_omitted" not in env

    pinned = env["components"]["pinned"]["memories"]
    assert pinned == [
        {
            "memory_id": str(rows["pinned"].id),
            "summary": "standing rule",
            "type": "note",
            "importance": 0.5,
        }
    ]
    assert list(pinned[0]) == ["memory_id", "summary", "type", "importance"]

    guard = env["guardrails"]
    assert list(guard) == [
        "provenance",
        "items",
        "total_available",
        "truncated",
        "tool_triggered_version",
    ]
    for item in guard["items"]:
        assert list(item) == ["memory_id", "summary", "summary_cut", "importance"]
        assert len(item["summary"]) <= 80

    (due,) = env["components"]["upcoming"]["results"]
    trigger = rows["due"].details["trigger"]
    assert due == {
        "memory_id": str(rows["due"].id),
        "summary": "renew the certificate",
        "from": trigger["from"],
        "until": trigger["until"],
    }
    assert list(due) == ["memory_id", "summary", "from", "until"]

    changes = env["components"]["changes"]["changes"]
    cut = [c for c in changes if c["memory_id"] == str(replaced.id)]
    assert cut and all(len(c["summary"]) <= 80 and c["summary_cut"] is True for c in cut)
    sup = next(c for c in cut if c["kind"] == "superseded")
    assert list(sup) == ["memory_id", "kind", "at", "summary", "summary_cut", "superseded_by"]
    assert sup["superseded_by"] == str(successor.id)
    forgotten = [c for c in changes if c["memory_id"] == str(gone.id)]
    assert forgotten and all(set(c) == {"memory_id", "kind", "at"} for c in forgotten)
    short = next(c for c in changes if c["memory_id"] == str(rows["recent"].id))
    assert short["summary"] == "yesterday's decision" and "summary_cut" not in short


@pytest.mark.asyncio
async def test_index_at_three_thousand_cuts_lanes_in_order(db_session, seeded):
    owner, ws, ctx, _ = seeded
    for i in range(30):
        await _row(db_session, owner, ws.id, ctx.id, summary=f"busy change {i} " + "y" * 200)
    await db_session.commit()
    full_index = await _build(
        db_session, owner, ws, ctx, guardrails_provider=_guardrails_provider(6), format="index"
    )
    env = await _build(
        db_session,
        owner,
        ws,
        ctx,
        guardrails_provider=_guardrails_provider(6),
        format="index",
        max_chars=3_000,
    )
    assert json_chars(env) <= 3_000
    comps = env["components"]
    assert comps["pinned"]["memories"]  # the first lane keeps its rows
    changes = comps["changes"]
    assert changes["truncated"] is True and changes["has_more"] is True
    assert len(changes["changes"]) < len(full_index["components"]["changes"]["changes"])
    # #2485: pinned, the first INDEX_GUARDRAIL_ROWS guardrails, upcoming, changes,
    # then the other guardrails. A later lane of the first four keeps rows only
    # when every earlier one kept all it may.
    whole = full_index["components"]
    guard, whole_guard = env["guardrails"]["items"], full_index["guardrails"]["items"]
    lanes = [
        (comps["pinned"]["memories"], len(whole["pinned"]["memories"])),
        (guard[:INDEX_GUARDRAIL_ROWS], INDEX_GUARDRAIL_ROWS),
        (comps["upcoming"]["results"], len(whole["upcoming"]["results"])),
        (changes["changes"], len(whole["changes"]["changes"])),
    ]
    earlier_cut = False
    for kept, room in lanes:
        if earlier_cut:
            assert kept == []
        assert len(kept) <= room
        earlier_cut = earlier_cut or len(kept) < room
    for block, key, rows in (
        (comps["pinned"], "memories", whole["pinned"]["memories"]),
        (comps["upcoming"], "results", whole["upcoming"]["results"]),
    ):
        if len(block[key]) < len(rows):
            assert block["truncated"] is True
    # The guardrails are a prefix of the provider's six (fresh ids per call, so
    # by summary), and say they were cut.
    heads = [g["summary"] for g in whole_guard]
    assert len(heads) == 6 and [g["summary"] for g in guard] == heads[: len(guard)]
    assert env["guardrails"]["truncated"] is True


_TOOL_TRIGGER = {"tool": "Bash", "on": "pre", "match": "gh pr merge", "action": "inform"}


@pytest.mark.asyncio
async def test_index_guardrails_do_not_starve_upcoming_and_changes(db_session):
    """#2485: on a context whose guardrail rows alone fill the session-start
    budget, the upcoming rows and a changes page still come back; the
    guardrails keep their first rows ahead of both and say they were cut."""
    owner = f"o-{uuid4().hex[:6]}"
    ws, ctx = await _scope(db_session, owner)
    now = utcnow()
    for i in range(50):
        await _row(
            db_session,
            owner,
            ws.id,
            ctx.id,
            summary=f"guardrail {i}: " + "never merge before the checks are green " * 4,
            importance=0.8,
            details={"tool_trigger": dict(_TOOL_TRIGGER)},
            created_at=now - timedelta(days=30),  # outside the changes window
        )
    pinned = [
        await _row(
            db_session, owner, ws.id, ctx.id, summary=f"standing rule {i}", delivery_mode="always"
        )
        for i in range(2)
    ]
    upcoming = []
    for months in (1, 2):
        due = now + timedelta(days=31 * months)
        upcoming.append(
            await _row(
                db_session,
                owner,
                ws.id,
                ctx.id,
                summary=f"follow-up due in {months} month(s)",
                type="time",
                details={
                    "trigger": {
                        "year": due.year,
                        "month": due.month,
                        "from": due.strftime("%Y-%m-01T00:00:00"),
                        "until": due.strftime("%Y-%m-28T23:59:59"),
                    }
                },
            )
        )
    for i in range(40):
        await _row(
            db_session,
            owner,
            ws.id,
            ctx.id,
            summary=f"busy change {i} " + "y" * 200,
            created_at=now - timedelta(hours=40 - i),
        )
    await db_session.commit()
    await db_session.refresh(ctx)
    pinned_ids = {str(m.id) for m in pinned}
    upcoming_ids = {str(m.id) for m in upcoming}

    # What the handler passes: get_context_info's block, read from the rows.
    provider = partial(_guardrails_field, db_session, owner, ctx)

    full_index = await _build(
        db_session, owner, ws, ctx, guardrails_provider=provider, format="index"
    )
    assert full_index["guardrails"]["total_available"] == 50
    assert json_chars(full_index["guardrails"]) > 3_000 // 2  # half the budget, alone
    env = await _build(
        db_session,
        owner,
        ws,
        ctx,
        guardrails_provider=provider,
        format="index",
        max_chars=3_000,
    )
    assert json_chars(env) <= 3_000
    comps = env["components"]
    assert {m["memory_id"] for m in comps["pinned"]["memories"]} == pinned_ids
    assert {r["memory_id"] for r in comps["upcoming"]["results"]} == upcoming_ids
    assert not comps["upcoming"].get("truncated")
    changes = comps["changes"]
    assert changes["changes"], "the changes page must not be empty"
    assert changes["truncated"] is True and changes["has_more"] is True
    guard = env["guardrails"]
    # The first pass keeps INDEX_GUARDRAIL_ROWS; the second gets what changes left.
    assert INDEX_GUARDRAIL_ROWS <= len(guard["items"]) < len(full_index["guardrails"]["items"])
    # The first rows of the provider's order (importance first), not any rows.
    whole_ids = [g["memory_id"] for g in full_index["guardrails"]["items"]]
    assert [g["memory_id"] for g in guard["items"]] == whole_ids[: len(guard["items"])]
    assert guard["truncated"] is True and guard["total_available"] == 50


_JA = (
    "設計判断とリリース手順の記録。MCP ツールの使い方、テスト用 DB の作り方、"
    "レビューで指摘された点をまとめる。"
)
_EN = "Release checklist: bump the version files, run the suites, open the PR, wait for review. "


def _text(phrase: str, chars: int, lead: str = "") -> str:
    """``chars`` characters (not bytes) of ``lead`` then ``phrase`` repeated."""
    return (lead + phrase * (chars // len(phrase) + 1))[:chars]


async def _live_like_context(db):
    """A context sized like the one #2485 was reproduced on (characters, not
    bytes): summary 150 and usage_guide 160, mostly Japanese; 2 pinned
    (160 and 230, one Japanese); 3 upcoming Time Memories (200); 48 tool
    guardrails; 40 changes (120) in the window. Everything but the changes
    is older than the window, so the change log holds the 40 alone."""
    owner = f"o-{uuid4().hex[:6]}"
    ws, ctx = await _scope(db, owner)
    ctx.display_name = "Kagura 開発メモ"
    ctx.summary = _text(_JA, 150)
    ctx.usage_guide = _text(_JA, 160, "使い方: ")
    now = utcnow()
    old = now - timedelta(days=30)
    for i in range(48):
        await _row(
            db,
            owner,
            ws.id,
            ctx.id,
            summary=_text(_EN, 150, f"guardrail {i}: "),
            importance=0.8,
            details={"tool_trigger": dict(_TOOL_TRIGGER)},
            created_at=old,
        )
    for summary in (_text(_EN, 160, "Standing rule: "), _text(_JA, 230, "常設ルール: ")):
        await _row(
            db, owner, ws.id, ctx.id, summary=summary, delivery_mode="always", created_at=old
        )
    for months in (1, 2, 3):
        due = now + timedelta(days=31 * months)
        await _row(
            db,
            owner,
            ws.id,
            ctx.id,
            summary=_text(_JA, 200, f"{months} か月後の確認: "),
            type="time",
            details={
                "trigger": {
                    "year": due.year,
                    "month": due.month,
                    "from": due.strftime("%Y-%m-01T00:00:00"),
                    "until": due.strftime("%Y-%m-28T23:59:59"),
                }
            },
            created_at=old,
        )
    for i in range(40):
        await _row(
            db,
            owner,
            ws.id,
            ctx.id,
            summary=_text(_JA, 120, f"変更 {i}: "),
            created_at=now - timedelta(hours=40 - i),
        )
    await db.commit()
    await db.refresh(ctx)
    return owner, ws, ctx


async def _session_start(db, owner, ws, ctx, max_chars: int):
    """``bootstrap(format="index", max_chars=...)`` as the handler runs it: its
    guardrails provider and its budget for the ``context_*`` fields it adds."""
    fields = _context_response_fields(ctx)  # before any lane can expire ctx
    env = await _build(
        db,
        owner,
        ws,
        ctx,
        guardrails_provider=partial(_guardrails_field, db, owner, ctx),
        format="index",
        max_chars=envelope_budget(max_chars, "index", fields),
    )
    env.update(fields)
    return env


@pytest.mark.asyncio
async def test_index_session_start_on_a_live_sized_context_at_5000(db_session):
    """#2485 on a context sized like the reproduction, at the session-start
    skill's max_chars=5000.

    Measured on these sizes with the two-pass guardrails fit (upcoming /
    guardrail / change rows): 3,000 gives 2 / 3 / 0 — the context block, the
    pinned text and three guardrail rows leave room for two upcoming rows and
    no change row; 4,000 gives 3 / 3 / 4; 5,000 gives 3 / 3 / 10; 6,000 gives
    3 / 3 / 16 (a cut changes page leaves the second pass no room). Before it,
    with guardrails capped after upcoming, 3,000 gave 3 / 2 / 0 and 4,000 to
    6,000 the same as now. The skill asks for 5,000
    (plugins/kagura-memory-claude/skills/session-start/SKILL.md, pinned by
    tests/plugin/test_session_start_bootstrap_index.py): upcoming whole, at
    least INDEX_GUARDRAIL_ROWS guardrail rows, and a changes page of three
    rows or more that says it was cut."""
    owner, ws, ctx = await _live_like_context(db_session)
    env = await _session_start(db_session, owner, ws, ctx, 5_000)
    assert json_chars(env) <= 5_000
    comps = env["components"]
    assert len(comps["pinned"]["memories"]) == 2
    assert len(comps["upcoming"]["results"]) == 3 and not comps["upcoming"].get("truncated")
    guard = env["guardrails"]
    assert INDEX_GUARDRAIL_ROWS <= len(guard["items"]) < 10  # the provider's 10, cut
    assert guard["truncated"] is True and guard["total_available"] == 48
    changes = comps["changes"]
    assert len(changes["changes"]) >= 3
    assert changes["truncated"] is True and changes["has_more"] is True


@pytest.mark.asyncio
async def test_index_pinned_alone_over_budget_keeps_a_prefix(db_session, seeded):
    owner, ws, ctx, _ = seeded
    for i in range(12):
        await _row(
            db_session,
            owner,
            ws.id,
            ctx.id,
            summary=f"pinned rule {i} " + "z" * 400,
            delivery_mode="always",
        )
    await db_session.commit()
    env = await _build(db_session, owner, ws, ctx, format="index", max_chars=3_000)
    pinned = env["components"]["pinned"]
    assert 0 < len(pinned["memories"]) < pinned["total_available"]
    assert pinned["truncated"] is True
    # Pinned text is never demoted to an 80-character head.
    assert all(len(m["summary"]) > 80 for m in pinned["memories"] if "pinned rule" in m["summary"])
    assert json_chars(env) <= 3_000


@pytest.mark.asyncio
async def test_index_passes_absent_and_null_guardrails_through(db_session, seeded):
    owner, ws, ctx, _ = seeded
    env = await _build(db_session, owner, ws, ctx, format="index")
    assert "guardrails" not in env

    async def failed():
        return {"guardrails": None}

    env = await _build(db_session, owner, ws, ctx, format="index", guardrails_provider=failed)
    assert env["guardrails"] is None


def _headroom_entry(dimension: str, level: str) -> dict:
    return {
        "dimension": dimension,
        "level": level,
        "used": 9,
        "limit": 10,
        "percentage": 90.0,
        "plan": "free",
        "remedies": ["wait", "upgrade"],
        "help": "x" * 250,
    }


async def _bootstrap_through_the_handler(
    db_session, monkeypatch, *, owner: str, context_id: str, workspace_id, headroom: dict, notice_id
):
    """One bootstrap(index, 5,000) through the handler, notices on and the
    caller signed in, with ``headroom`` as the plan_headroom field and
    ``workspace_id`` as the handler's own argument. Returns (reply, reply
    length, delivery rows of ``notice_id``)."""
    import json
    from contextlib import ExitStack
    from unittest.mock import AsyncMock

    from config.settings import get_settings
    from mcp_server.auth import set_mcp_notice_eligible
    from mcp_server.tools import bootstrap as module

    async def gen():
        yield db_session

    monkeypatch.setattr(get_settings(), "mcp_notices_enabled", True)
    set_mcp_notice_eligible(True)
    try:
        with ExitStack() as stack:
            stack.enter_context(patch("db.base.get_db", new=gen))
            stack.enter_context(patch.object(module, "_log_tool_usage", new=AsyncMock()))
            stack.enter_context(
                patch.object(module, "_plan_headroom_field", new=AsyncMock(return_value=headroom))
            )
            (block,) = await module.handle_bootstrap(
                {"context_id": context_id, "format": "index", "max_chars": 5_000},
                owner,
                workspace_id,
            )
        delivered = (
            await db_session.execute(
                text("SELECT count(*) FROM mcp_notice_deliveries WHERE notice_id = :id"),
                {"id": notice_id},
            )
        ).scalar_one()
    finally:
        set_mcp_notice_eligible(False)
        await db_session.rollback()
    return json.loads(block.text), len(block.text), delivered


async def _live_notice_for(db_session, owner: str, plans: list[str] | None = None):
    """The owner opts in; one live 300-character Japanese notice (for
    ``plans``, or everyone). Returns its id."""
    from datetime import UTC

    from models.mcp_notice import McpNotice
    from services import mcp_notice_service as notices

    await notices.record_mcp_notice_consent(
        db_session, user_id=owner, value=True, wording_version=notices.MCP_NOTICES_WORDING_VERSION
    )
    notice_id = uuid4()
    live_from = datetime.now(UTC) - timedelta(hours=1)
    db_session.add(
        McpNotice(
            id=notice_id,
            text="お" * 300,
            starts_at=live_from,
            expires_at=live_from + timedelta(days=1),
            plans=plans,
        )
    )
    await db_session.commit()
    return notice_id


async def _drop_notice(db_session, notice_id) -> None:
    await db_session.rollback()
    await db_session.execute(text("DELETE FROM mcp_notices WHERE id = :id"), {"id": notice_id})
    await db_session.commit()


async def _session_start_with_a_notice(db_session, monkeypatch, headroom: dict):
    """bootstrap(index, 5,000) through the handler on the #2485-sized context,
    with ``headroom`` as the plan_headroom field and one live 300-character
    Japanese service notice the owner opted into. Returns (reply text, the
    delivery rows written)."""
    owner, ws, ctx = await _live_like_context(db_session)
    notice_id = await _live_notice_for(db_session, owner)
    try:
        return await _bootstrap_through_the_handler(
            db_session,
            monkeypatch,
            owner=owner,
            context_id=str(ctx.id),
            workspace_id=ws.id,
            headroom=headroom,
            notice_id=notice_id,
        )
    finally:
        await _drop_notice(db_session, notice_id)


@pytest.mark.asyncio
async def test_a_plan_notice_follows_the_context_workspace_plan(db_session, monkeypatch):
    """#2800, the handler and the SQL together: a notice for ``pro`` is not
    delivered while the workspace of the context the call opens is on
    ``free``, whatever the handler's own ``workspace_id`` says (here another
    id); once that workspace moves to ``pro`` the next call delivers it,
    claimed once. No headroom, so there is room."""
    owner, ws, ctx = await _live_like_context(db_session)
    notice_id = await _live_notice_for(db_session, owner, plans=["pro"])
    context_id, context_ws = str(ctx.id), ws.id
    try:
        reply, _, delivered = await _bootstrap_through_the_handler(
            db_session,
            monkeypatch,
            owner=owner,
            context_id=context_id,
            workspace_id=uuid4(),
            headroom={},
            notice_id=notice_id,
        )
        assert "notices" not in reply and delivered == 0
        assert reply["status"] == "success"

        await db_session.execute(
            text("UPDATE workspaces SET plan_name = 'pro' WHERE id = :id"), {"id": context_ws}
        )
        await db_session.commit()

        reply, length, delivered = await _bootstrap_through_the_handler(
            db_session,
            monkeypatch,
            owner=owner,
            context_id=context_id,
            workspace_id=uuid4(),
            headroom={},
            notice_id=notice_id,
        )
        assert length <= 5_000
        assert list(reply)[:2] == ["status", "notices"]
        assert [i["text"] for i in reply["notices"]["items"]] == ["お" * 300]
        assert delivered == 1
    finally:
        await _drop_notice(db_session, notice_id)


@pytest.mark.asyncio
async def test_session_start_at_5000_with_three_headroom_entries_and_a_notice(
    db_session, monkeypatch
):
    """#2762: three full plan_headroom entries fill the server-notice
    quarter, so the 300-character notice waits (unclaimed: it comes with a
    later call that has room for it) and the lanes keep their room: the reply holds
    max_chars and at least one changes row survives on the guardrail-heavy
    context."""
    headroom = {
        "plan_headroom": [
            _headroom_entry("memories", "warning"),
            _headroom_entry("memories_per_day", "critical"),
            _headroom_entry("mcp_calls_per_day", "warning"),
        ]
    }
    reply, length, delivered = await _session_start_with_a_notice(db_session, monkeypatch, headroom)
    assert length <= 5_000 and json_chars(reply) <= 5_000
    assert len(reply["plan_headroom"]) == 3
    assert "notices" not in reply and delivered == 0
    assert len(reply["components"]["changes"]["changes"]) >= 1


@pytest.mark.asyncio
async def test_session_start_at_5000_with_one_headroom_entry_and_a_notice(db_session, monkeypatch):
    """#2762: with one headroom entry the notice fits what is left of the
    quarter and arrives whole, claimed once; the reply holds max_chars and at
    least one changes row survives."""
    headroom = {"plan_headroom": [_headroom_entry("memories", "critical")]}
    reply, length, delivered = await _session_start_with_a_notice(db_session, monkeypatch, headroom)
    assert length <= 5_000 and json_chars(reply) <= 5_000
    assert list(reply)[:2] == ["status", "notices"]
    assert [i["text"] for i in reply["notices"]["items"]] == ["お" * 300]
    assert delivered == 1
    assert len(reply["components"]["changes"]["changes"]) >= 1
