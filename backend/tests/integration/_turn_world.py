"""Committed rows for the stored-turn DB tests (#3091).

Users, workspaces, contexts and memories are committed through sessions of
their own, so a second session can see them and contend for the workspace
row lock; ``cleanup`` deletes everything that was seeded, by id.
"""

from __future__ import annotations

import asyncio
from time import monotonic
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from models.auth import Context, User, Workspace, WorkspaceMember, WorkspaceRole
from models.memory import TURN_SOURCE, Memory


class TurnWorld:
    """A committed workspace with an owner, and helpers to add rows."""

    def __init__(self, maker: async_sessionmaker[AsyncSession]) -> None:
        self.maker = maker
        self.users: list[str] = []
        self.workspaces: list[UUID] = []

    async def user(self, prefix: str = "turns") -> str:
        user_id = f"{prefix}-{uuid4().hex[:10]}"
        async with self.maker() as db:
            db.add(User(user_id=user_id, email=f"{user_id}@example.com"))
            await db.commit()
        self.users.append(user_id)
        return user_id

    async def workspace(self, owner: str, *, plan: str = "pro") -> UUID:
        ws_id = uuid4()
        async with self.maker() as db:
            db.add(
                Workspace(
                    id=ws_id, name=f"turns-{ws_id.hex[:8]}", owner_user_id=owner, plan_name=plan
                )
            )
            await db.flush()
            db.add(WorkspaceMember(workspace_id=ws_id, user_id=owner, role=WorkspaceRole("owner")))
            await db.commit()
        self.workspaces.append(ws_id)
        return ws_id

    async def member(self, ws_id: UUID, user_id: str, role: str = "member") -> None:
        async with self.maker() as db:
            db.add(WorkspaceMember(workspace_id=ws_id, user_id=user_id, role=WorkspaceRole(role)))
            await db.commit()

    async def context(self, ws_id: UUID, creator: str, **fields: Any) -> UUID:
        ctx_id = uuid4()
        values: dict[str, Any] = {
            "id": ctx_id,
            "workspace_id": ws_id,
            "name": f"turns_{ctx_id.hex[:8]}",
            "display_name": "Turns",
            "created_by": creator,
            "is_private": True,
        }
        values.update(fields)
        async with self.maker() as db:
            db.add(Context(**values))
            await db.commit()
        return ctx_id

    async def memory(self, ctx_id: UUID, *, turn: bool = False, **fields: Any) -> UUID:
        async with self.maker() as db:
            ctx = await db.get(Context, ctx_id)
            assert ctx is not None
            mem_id = uuid4()
            values: dict[str, Any] = {
                "id": mem_id,
                "user_id": ctx.created_by or "turns",
                "workspace_id": ctx.workspace_id,
                "context_id": ctx_id,
                "summary": "a summary",
                "content": "c",
                "type": "conversation" if turn else "note",
                "client": "pytest",
            }
            if turn:
                values["source"] = TURN_SOURCE
            values.update(fields)
            db.add(Memory(**values))
            await db.commit()
        return mem_id

    async def execute(self, statement: Any, params: dict | None = None) -> Any:
        async with self.maker() as db:
            result = await db.execute(statement, params or {})
            await db.commit()
            return result

    async def cleanup(self) -> None:
        async with self.maker() as db:
            for ws_id in self.workspaces:
                # Rows that reference a workspace without a cascade first.
                for table in (
                    "workspace_operation_history",
                    "share_keys",
                    "audit_logs",
                    "memories",
                    "context_search_configs",
                ):
                    if table == "memories":
                        await db.execute(delete(Memory).where(Memory.workspace_id == ws_id))
                        continue
                    if table == "context_search_configs":
                        await db.execute(
                            text(
                                "DELETE FROM context_search_configs WHERE context_id IN "
                                "(SELECT id FROM contexts WHERE workspace_id = :ws)"
                            ),
                            {"ws": ws_id},
                        )
                        continue
                    if table == "audit_logs":
                        await db.execute(
                            text(
                                "DELETE FROM audit_logs WHERE resource IN "
                                "(SELECT 'context:' || id::text FROM contexts "
                                "WHERE workspace_id = :ws)"
                            ),
                            {"ws": ws_id},
                        )
                        continue
                    if table == "share_keys":
                        await db.execute(
                            text(
                                "DELETE FROM share_keys WHERE context_id IN "
                                "(SELECT id FROM contexts WHERE workspace_id = :ws)"
                            ),
                            {"ws": ws_id},
                        )
                        continue
                    if table == "workspace_operation_history":
                        await db.execute(
                            text(
                                "DELETE FROM workspace_operation_history WHERE workspace_id = :ws"
                            ),
                            {"ws": ws_id},
                        )
                        continue
                await db.execute(delete(Context).where(Context.workspace_id == ws_id))
                await db.execute(
                    delete(WorkspaceMember).where(WorkspaceMember.workspace_id == ws_id)
                )
                await db.execute(delete(Workspace).where(Workspace.id == ws_id))
            if self.users:
                await db.execute(
                    text("DELETE FROM audit_logs WHERE user_id = ANY(:u)"), {"u": self.users}
                )
                await db.execute(delete(User).where(User.user_id.in_(self.users)))
            await db.commit()


async def backend_pid(db: AsyncSession) -> int:
    return int(await db.scalar(text("SELECT pg_backend_pid()")))


async def wait_blocked(maker: async_sessionmaker[AsyncSession], pid: int) -> None:
    """Wait until the backend ``pid`` waits on a lock (fails after 5 s)."""
    deadline = monotonic() + 5
    while monotonic() < deadline:
        async with maker() as observer:
            blocked = await observer.scalar(
                text("SELECT cardinality(pg_blocking_pids(:pid)) > 0"), {"pid": pid}
            )
        if blocked:
            return
        await asyncio.sleep(0.02)
    pytest.fail("the expected lock wait was not observed")
