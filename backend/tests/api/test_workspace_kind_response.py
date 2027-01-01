"""``WorkspaceResponse.kind`` (#3378): ``standard``, or ``profile`` for a
workspace of a host profile. The profile id is not returned. No database."""

from __future__ import annotations

import inspect
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from api.main import app
from api.routes import workspaces
from api.routes.workspaces import WorkspaceResponse, switch_workspace
from db.base import get_db


def _row(kind: str) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid4(),
        name="W",
        description=None,
        owner_user_id="someone",
        plan_name="free",
        effective_max_contexts=1,
        created_at=datetime(2026, 1, 1),
        kind=kind,
        host_profile_id=None if kind == "standard" else "second",
    )


@pytest.fixture
def list_client(monkeypatch):
    """GET /workspaces with the workspace service patched: one row of each kind."""
    service = MagicMock()
    service.list_user_workspaces = AsyncMock(return_value=[_row("standard"), _row("profile")])
    service.get_workspace_stats = AsyncMock(return_value={"member_count": 1, "context_count": 0})
    service.get_member = AsyncMock(return_value=MagicMock(role="owner"))
    monkeypatch.setattr("api.routes.workspaces.WorkspaceService", lambda db: service)
    monkeypatch.setattr(
        "api.routes.workspaces.get_current_user",
        AsyncMock(return_value={"user_id": "member-1", "email": "m@example.com"}),
    )
    session = MagicMock()
    session.execute = AsyncMock()

    async def _db():
        yield session

    app.dependency_overrides[get_db] = _db
    yield TestClient(app)
    app.dependency_overrides.pop(get_db, None)


def test_the_field_is_declared() -> None:
    assert WorkspaceResponse.model_fields["kind"].default == "standard"
    schema = WorkspaceResponse.model_json_schema()
    assert schema["properties"]["kind"]["enum"] == ["standard", "profile"]
    assert "host_profile_id" not in WorkspaceResponse.model_fields


def test_every_handler_populates_it() -> None:
    source = inspect.getsource(workspaces)
    constructions = [
        line
        for line in source.splitlines()
        if "WorkspaceResponse(" in line and not line.lstrip().startswith("class ")
    ]
    assert constructions, "no WorkspaceResponse constructions found: test is stale"
    assert source.count("kind=workspace.kind") == len(constructions)


def test_the_list_reports_each_rows_kind(list_client) -> None:
    response = list_client.get("/api/v1/workspaces")
    assert response.status_code == 200
    body = response.json()
    assert [row["kind"] for row in body] == ["standard", "profile"]
    assert not [row for row in body if "host_profile_id" in row]


def test_switching_has_no_kind_condition() -> None:
    """The route asks nothing itself: the access check before it refuses a
    workspace the request does not reach like one the caller is no member of."""
    source = inspect.getsource(switch_workspace)
    assert "kind" not in source
    assert "host_profile" not in source
    assert "check_workspace_access" in source
