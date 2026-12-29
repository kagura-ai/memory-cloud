"""``update_context`` shares the feed-management fence of the REST update (#3367).

Real PostgreSQL sessions: the fence guards are no-ops for mocked sessions (see
``tests/conftest.py``), so only a database proves that the tool is fenced. On a
``feed`` / ``stopping`` context (or a retained one not enrolled yet) MCP
``update_context`` answers ``conflict`` and REST ``PUT /api/v1/contexts/{id}``
answers 409 ``SYNC-LOCKED``, for every field, and no column changes.
``manual`` and unmanaged contexts are updated as before.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import select, update

from config.settings import get_settings
from mcp_server.tools.context import _UPDATABLE_CONTEXT_FIELDS, handle_update_context
from models.auth import Context
from models.public_mcp import PublicMcpEndpoint
from models.resource import Resource
from services.sync_managed_guard import target_fence
from tests.integration.test_sync_edge_fence_db import (
    FENCED_MODES,
    OPEN_MODES,
    managed_as,
    session_client,
)
from tests.observability_helpers import world_rows

pytestmark = pytest.mark.asyncio(loop_scope="session")

# One value per updatable field, each different from the stored one. Unpublishing
# is last: it clears the resource ID the case before it set.
MCP_FIELDS: dict[str, Any] = {
    "display_name": "Synthetic new name",
    "description": "Synthetic new description",
    "summary": "Synthetic new summary",
    "usage_guide": "Synthetic new usage guide",
    "is_locked": True,
    "store_turns": False,
    "resource_id": "",  # replaced by a fresh slug, see _value
    "is_public": False,
}
# The REST update takes ``sleep_mode`` as well, and ``store_turns`` has a route
# of its own there.
REST_FIELDS = {name: value for name, value in MCP_FIELDS.items() if name != "store_turns"} | {
    "sleep_mode": "full"
}


def _value(name: str, value: Any) -> Any:
    return f"feed-guard-{uuid4().hex[:12]}" if name == "resource_id" else value


@pytest_asyncio.fixture(loop_scope="session")
async def w(async_engine, monkeypatch):
    """World A; its public context a1 has the endpoint an installation points to."""
    monkeypatch.setattr(get_settings(), "sync_managed_enabled", True)
    monkeypatch.setattr("mcp_server.tools.context._log_tool_usage", AsyncMock())
    async with world_rows(async_engine) as rows:
        endpoint = PublicMcpEndpoint(
            id=uuid4(),
            workspace_id=rows.ws,
            resource_pk=rows.resource_pk["a1"],
            context_id=rows.ctx["a1"],
            resource_id=rows.slugs["a1"],
            public_name="Synthetic public resource",
            created_by=rows.owner,
        )
        async with rows.factory() as s:
            s.add(endpoint)
            await s.commit()
        rows.endpoint_id = endpoint.id  # type: ignore[attr-defined]
        yield rows


async def update_context(w, user_id: str | None = None, **fields: Any) -> dict:
    async def _get_db():
        async with w.factory() as s:
            yield s

    with patch("db.base.get_db", new=_get_db):
        result = await handle_update_context(
            {"context_id": str(w.ctx["a1"]), **fields}, user_id or w.owner, w.ws
        )
    return json.loads(result[0].text)


async def shape(w, *, stores_turns: bool) -> None:
    """Make a1 a private context that stores turns, or the public one it was.

    Only a private context without a resource ID can store turns
    (``ck_contexts_store_turns_private``).
    """
    async with w.factory() as s:
        await s.execute(
            update(Context)
            .where(Context.id == w.ctx["a1"])
            .values(
                store_turns=stores_turns,
                is_private=stores_turns,
                is_public=not stores_turns,
                resource_id=None if stores_turns else w.slugs["a1"],
            )
        )
        await s.commit()


async def snapshot(w) -> tuple[dict[str, Any], set[tuple]]:
    """Every column of the context row, and the workspace's ``resources`` rows."""
    async with w.factory() as s:
        row = await s.get(Context, w.ctx["a1"])
        resources = (
            await s.execute(
                select(Resource.id, Resource.resource_id).where(Resource.workspace_id == w.ws)
            )
        ).all()
        return (
            {c.key: getattr(row, c.key) for c in Context.__table__.columns},
            {tuple(r) for r in resources},
        )


def shown(mode: str) -> str:
    """The mode a refusal reports: a retained context counts as ``feed``."""
    return "feed" if mode == "retained" else mode


def assert_refused(reply: dict, mode: str) -> None:
    assert reply["status"] == "error", reply
    assert reply["error"] == "conflict", reply
    assert reply["management_mode"] == shown(mode), reply
    assert "feed-managed" in reply["message"]


def test_the_cases_cover_every_updatable_field():
    assert set(MCP_FIELDS) == set(_UPDATABLE_CONTEXT_FIELDS)


@pytest.mark.parametrize("mode", FENCED_MODES)
async def test_every_field_is_refused_on_a_feed_managed_context(w, mode):
    async with managed_as(w, mode):
        for name, value in MCP_FIELDS.items():
            if name == "store_turns":
                # On, so that a call that got through would change it.
                await shape(w, stores_turns=True)
            before = await snapshot(w)
            reply = await update_context(w, **{name: _value(name, value)})
            assert await snapshot(w) == before, name
            assert_refused(reply, mode)
            if name == "store_turns":
                await shape(w, stores_turns=False)


@pytest.mark.parametrize("mode", FENCED_MODES)
async def test_a_call_naming_several_fields_changes_none(w, mode):
    await shape(w, stores_turns=True)
    before = await snapshot(w)
    async with managed_as(w, mode):
        reply = await update_context(
            w, display_name="Synthetic new name", is_locked=True, store_turns=False
        )
        # Publishing a context that stores turns is a conflict of its own: the
        # fence answers before that check.
        publish = await update_context(w, is_public=True)
    assert_refused(reply, mode)
    assert_refused(publish, mode)
    assert await snapshot(w) == before


@pytest.mark.parametrize("mode", OPEN_MODES)
async def test_unmanaged_and_manual_contexts_are_updated_as_before(w, mode):
    async with managed_as(w, mode):
        for name, value in MCP_FIELDS.items():
            value = _value(name, value)
            if name == "store_turns":
                await shape(w, stores_turns=True)
            reply = await update_context(w, **{name: value})
            assert reply["status"] == "success", reply
            assert reply["updated_fields"] == [name]
            assert "management_mode" not in reply
            row, resources = await snapshot(w)
            assert row[name] == value, name
            if name == "resource_id":
                assert value in {slug for _, slug in resources}
            if name == "store_turns":
                await shape(w, stores_turns=False)
        assert row["resource_id"] is None


async def test_a_caller_without_access_gets_the_access_answer_first(w):
    before = await snapshot(w)
    async with managed_as(w, "feed"):
        for user_id in (w.member, w.other_owner):
            reply = await update_context(w, user_id, display_name="Synthetic new name")
            assert reply["error"] == "context_not_found", reply
            assert "management_mode" not in reply
    assert await snapshot(w) == before


async def test_a_mode_change_in_progress_is_a_conflict_to_retry(w):
    """The transition holds the fence exclusively; the caller does not wait for it."""
    before = await snapshot(w)
    async with w.factory() as other:
        await target_fence(other, w.ctx["a1"], exclusive=True)
        reply = await update_context(w, display_name="Synthetic new name")
        assert reply["error"] == "conflict", reply
        assert "management_mode" not in reply
        assert await snapshot(w) == before
        await other.rollback()
    reply = await update_context(w, display_name="Synthetic new name")
    assert reply["status"] == "success", reply


@pytest.mark.parametrize("mode", FENCED_MODES)
async def test_the_rest_update_is_refused_the_same_way(w, mode):
    before = await snapshot(w)
    async with managed_as(w, mode), session_client(w) as client:
        for name, value in REST_FIELDS.items():
            response = await client.put(
                f"/api/v1/contexts/{w.ctx['a1']}", json={name: _value(name, value)}
            )
            assert response.status_code == 409, (name, response.text)
            assert response.json()["error"] == "SYNC-LOCKED"
            assert response.json()["details"]["management_mode"] == shown(mode)
            assert await snapshot(w) == before, name


@pytest.mark.parametrize("mode", OPEN_MODES)
async def test_the_rest_update_works_on_unmanaged_and_manual_contexts(w, mode):
    async with managed_as(w, mode), session_client(w) as client:
        response = await client.put(
            f"/api/v1/contexts/{w.ctx['a1']}", json={"display_name": "Synthetic new name"}
        )
    assert response.status_code == 200, response.text
    assert (await snapshot(w))[0]["display_name"] == "Synthetic new name"
