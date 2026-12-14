"""Rows for the #3166 append-only tests, deleted after the triggers are dropped.

``AppendOnlyWorld`` seeds ``audit_logs`` rows (also with a raw ``json`` text,
such as a legacy escaped U+0000), workspaces and operation history rows, and
deletes them afterwards: each test module's ``triggers`` fixture drops the
shipped triggers (``tests/audit_triggers``) before the world cleans up.
"""

from __future__ import annotations

import uuid
from datetime import UTC, timedelta
from typing import Any

import pytest
from sqlalchemy import JSON, String, cast, delete, insert, literal, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from models.auth import AuditLog, Workspace
from models.erasure import ErasureRequest
from models.operation_history import OperationHistory
from utils.datetime import utcnow

RESTRICT_VIOLATION = "23001"


def sqlstate(error: IntegrityError) -> str | None:
    orig = error.orig
    return getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)


class AppendOnlyWorld:
    """Rows of one test, deleted afterwards (after the triggers are dropped)."""

    def __init__(self, maker: async_sessionmaker[AsyncSession]) -> None:
        self.maker = maker
        self.tag = uuid.uuid4().hex[:12]
        self.workspaces: list[uuid.UUID] = []
        self.audit_ids: list[int] = []
        # what a test's erasures and re-keys leave under ids it computes
        self.audit_actors: list[str] = []
        self.erasure_users: list[str] = []

    @property
    def action(self) -> str:
        """The action of the rows ``audit`` writes unless told otherwise."""
        return f"append-only-{self.tag}"

    async def audit(
        self, *, age_days: float = 0, metadata_json: str | None = None, **values: Any
    ) -> int:
        """One ``audit_logs`` row; ``metadata_json`` is stored as the raw
        ``json`` text (a legacy row with an escaped U+0000, #2348)."""
        row: dict[str, Any] = {
            "user_email": f"actor-{self.tag}@example.invalid",
            "user_id": f"actor-{self.tag}",
            "action": self.action,
            "resource": f"user:subject-{self.tag}",
            "old_value_hash": "a" * 64,
            "new_value_hash": "b" * 64,
            "user_metadata": {"target_user_id": f"subject-{self.tag}"},
            "ip_address": "192.0.2.10",
            "user_agent": "agent/1",
            "created_at": utcnow() - timedelta(days=age_days),
            **values,
        }
        if metadata_json is not None:
            row["user_metadata"] = cast(literal(metadata_json, String), JSON)
        async with self.maker() as db:
            row_id = (
                await db.execute(insert(AuditLog).values(row).returning(AuditLog.id))
            ).scalar()
            await db.commit()
        assert row_id is not None
        self.audit_ids.append(row_id)
        return row_id

    async def workspace(self, *, soft_deleted: bool = False) -> uuid.UUID:
        workspace_id = uuid.uuid4()
        async with self.maker() as db:
            db.add(
                Workspace(
                    id=workspace_id,
                    name=f"append-only-{self.tag}",
                    owner_user_id=f"owner-{self.tag}",
                    plan_name="free",
                    deleted_at=utcnow() if soft_deleted else None,
                )
            )
            await db.commit()
        self.workspaces.append(workspace_id)
        return workspace_id

    async def history(
        self, workspace_id: uuid.UUID, *, age_days: float = 0, **values: Any
    ) -> uuid.UUID:
        event_id = uuid.uuid4()
        if workspace_id not in self.workspaces:
            self.workspaces.append(workspace_id)
        row = {
            "id": event_id,
            "workspace_id": workspace_id,
            "context_id": uuid.uuid4(),
            "context_private": False,
            "context_owner_id": f"owner-{self.tag}",
            "occurred_at": utcnow().replace(tzinfo=UTC) - timedelta(days=age_days),
            "actor_user_id": f"actor-{self.tag}",
            "subject_user_id": f"subject-{self.tag}",
            "principal_kind": "session",
            "surface": "web",
            "operation": "memory.updated",
            "target_type": "memory",
            "target_id": str(uuid.uuid4()),
            "outcome": "success",
            "count": 1,
            "changed_fields": ["summary"],
            **values,
        }
        async with self.maker() as db:
            await db.execute(insert(OperationHistory.__table__).values(row))
            await db.commit()
        return event_id

    async def cleanup(self) -> None:
        async with self.maker() as db:
            await db.execute(
                delete(AuditLog).where(
                    (AuditLog.action == self.action)
                    | AuditLog.id.in_(self.audit_ids)
                    | AuditLog.user_id.in_(self.audit_actors)
                )
            )
            await db.execute(
                delete(ErasureRequest).where(ErasureRequest.user_id.in_(self.erasure_users))
            )
            await db.execute(
                delete(OperationHistory).where(OperationHistory.workspace_id.in_(self.workspaces))
            )
            await db.execute(delete(Workspace).where(Workspace.id.in_(self.workspaces)))
            await db.commit()


async def refused(maker: async_sessionmaker[AsyncSession], sql: str, **params: Any) -> str:
    """Run ``sql`` and commit; it must be refused. Returns the message."""
    async with maker() as db:
        with pytest.raises(IntegrityError) as error:
            await db.execute(text(sql), params)
            await db.commit()
        await db.rollback()
    assert sqlstate(error.value) == RESTRICT_VIOLATION
    return str(error.value.orig)


async def audit_row(maker: async_sessionmaker[AsyncSession], row_id: int) -> dict[str, Any] | None:
    async with maker() as db:
        row = (
            (await db.execute(select(AuditLog.__table__).where(AuditLog.id == row_id)))
            .mappings()
            .first()
        )
    return None if row is None else dict(row)


async def history_row(
    maker: async_sessionmaker[AsyncSession], event_id: uuid.UUID
) -> dict[str, Any] | None:
    async with maker() as db:
        row = (
            (
                await db.execute(
                    select(OperationHistory.__table__).where(OperationHistory.id == event_id)
                )
            )
            .mappings()
            .first()
        )
    return None if row is None else dict(row)
