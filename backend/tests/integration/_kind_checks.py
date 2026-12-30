"""Rows and helpers for the tests of the workspace kind checks (#3394)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from models.auth import Context
from services.fixed_settings import FIXED_CONTEXT_SETTINGS

if TYPE_CHECKING:
    from tests.integration._slot_world import SlotWorld, StatementRecorder

# The one read of the id form, as ``StatementRecorder`` sees it.
KIND_READ = "SELECT workspaces.host_profile_id FROM workspaces WHERE workspaces.id = $1::UUID"


def kind_reads(recorder: StatementRecorder) -> list[str]:
    """The kind reads among the recorded statements."""
    return [
        s
        for s in recorder.statements
        if s.startswith("SELECT workspaces.host_profile_id FROM workspaces")
    ]


def violating_value(name: str) -> object:
    """A value that breaks row ``name`` of the table: the other bool, or a non-empty string."""
    fixed = FIXED_CONTEXT_SETTINGS[name]
    return (not fixed) if isinstance(fixed, bool) else "fixed-setting-probe"


@dataclass(frozen=True)
class KindWorld:
    """One owner with a standard workspace and a workspace of a host profile.

    Both are on plan ``free`` with ``entitlement_source`` ``admin_grant`` and
    hold one private context that the owner created.
    """

    owner: str
    standard: UUID
    profile: UUID
    standard_context: UUID
    profile_context: UUID
    maker: async_sessionmaker[AsyncSession]


@pytest_asyncio.fixture(loop_scope="session")
async def kind_world(slot_world: SlotWorld) -> KindWorld:
    """Committed rows; ``slot_world`` deletes them, the contexts with their workspace."""
    owner = await slot_world.user("kind")
    standard = await slot_world.workspace(owner)
    profile = await slot_world.workspace(owner, profile="second")
    contexts = {standard: uuid4(), profile: uuid4()}
    async with slot_world.maker() as db:
        for workspace_id, context_id in contexts.items():
            db.add(
                Context(
                    id=context_id,
                    workspace_id=workspace_id,
                    name=f"kind-{context_id.hex[:8]}",
                    created_by=owner,
                    is_private=True,
                )
            )
        await db.commit()
    return KindWorld(
        owner=owner,
        standard=standard,
        profile=profile,
        standard_context=contexts[standard],
        profile_context=contexts[profile],
        maker=slot_world.maker,
    )
