"""GET /api/v1/contexts/{context_id}/search-config/diagnosis (#3101), without a database.

The route is session only, authorizes with ``check_context_write`` under
``CapacityPolicy.ALLOWED`` before anything is counted, maps a cancelled
statement to 503 ``search_diagnosis_timeout`` and re-raises any other driver
error. The Postgres side is in tests/integration/test_3101_search_diagnosis_db.py.
"""

from __future__ import annotations

import inspect
from types import SimpleNamespace
from typing import get_args
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from sqlalchemy.exc import DBAPIError

from api.routes import context_search_config as routes
from auth.dependencies import require_session_auth
from services.capacity_lock import CapacityPolicy
from utils.exceptions import SearchDiagnosisTimeoutError

USER = {"user_id": "editor-1"}

COUNTS = {
    "memories": 3,
    "origins": {"remembered": 2, "resource": 0, "turn": 1},
    "types": [{"type": "note", "count": 3}],
    "other_types": {"types": 0, "count": 0},
    "not_embedded": 1,
    "text_sample": {"rows": 3, "limit": 200, "content_chars": 500, "cjk": 1, "code_like": 0},
}


def _db() -> MagicMock:
    db = MagicMock()
    db.rollback = AsyncMock()
    return db


async def _call(diagnose: AsyncMock, db: MagicMock | None = None):
    order: list[str] = []
    context = SimpleNamespace(id=uuid4())
    perm = MagicMock()

    async def write(*args, **kwargs):
        order.append("authorize")
        return context

    perm.check_context_write = AsyncMock(side_effect=write)

    async def run(*args, **kwargs):
        order.append("diagnose")
        return await diagnose(*args, **kwargs)

    context_id = uuid4()
    db = db or _db()
    with (
        patch.object(routes, "PermissionService", return_value=perm),
        patch.object(routes, "diagnose_context", AsyncMock(side_effect=run)),
    ):
        body = await routes.get_search_diagnosis(context_id=context_id, user=USER, db=db)
    return body, perm, order, context_id, context


def test_the_route_is_session_only():
    annotation = inspect.signature(routes.get_search_diagnosis).parameters["user"].annotation
    dependency = get_args(annotation)[1]
    assert dependency.dependency is require_session_auth


@pytest.mark.asyncio
async def test_authorizes_first_then_counts():
    body, perm, order, context_id, _ = await _call(AsyncMock(return_value=COUNTS))
    assert order == ["authorize", "diagnose"]
    perm.check_context_write.assert_awaited_once_with(
        "editor-1", context_id, capacity=CapacityPolicy.ALLOWED, key_workspace_id=None
    )
    assert body.model_dump(mode="json") == {"context_id": str(context_id), **COUNTS}


@pytest.mark.asyncio
async def test_a_cancelled_statement_is_a_503():
    cancel = DBAPIError("SELECT", {}, Exception("canceled"))
    cancel.orig = SimpleNamespace(sqlstate="57014")  # type: ignore[assignment]
    db = _db()
    with pytest.raises(SearchDiagnosisTimeoutError) as info:
        await _call(AsyncMock(side_effect=cancel), db)
    assert info.value.status_code == 503
    assert info.value.error_code == "search_diagnosis_timeout"
    db.rollback.assert_awaited_once()


@pytest.mark.asyncio
async def test_any_other_driver_error_is_re_raised():
    other = DBAPIError("SELECT", {}, Exception("boom"))
    with pytest.raises(DBAPIError):
        await _call(AsyncMock(side_effect=other))
