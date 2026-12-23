"""The activity list is served by its own route in the application (#3301)."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from api.main import app
from api.routes import admin_user_activity
from auth.dependencies import require_admin
from db.base import get_db


@pytest.fixture
def client(monkeypatch):
    async def _db():
        yield AsyncMock()

    monkeypatch.setitem(app.dependency_overrides, require_admin, lambda: {"user_id": "admin-3301"})
    monkeypatch.setitem(app.dependency_overrides, get_db, _db)
    return TestClient(app)


def test_activity_is_not_read_as_a_user_id(client, monkeypatch):
    listed = AsyncMock(return_value=([], 0))
    monkeypatch.setattr(admin_user_activity, "list_user_activity", listed)
    answer = client.get("/api/v1/admin/users/activity")
    assert answer.status_code == 200
    assert (answer.json()["items"], answer.json()["total"]) == ([], 0)
    assert listed.await_args.kwargs == {
        "sort": "last_memory_at",
        "order": "desc",
        "limit": 50,
        "offset": 0,
    }
