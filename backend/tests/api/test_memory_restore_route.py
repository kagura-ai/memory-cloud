"""``POST /api/v1/memory/{memory_id}/restore`` (#3216): what the route itself decides.

The service is mocked; ``tests/integration/test_restore_memory_db.py`` covers
the rules. The route passes the key scope and no context, and answers the
service's refusals with their statuses: 404, 409 with ``details.reason``, 403
for a guardrail, 429 for a full plan.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from models.schemas import RestoreMemoryResponse
from services.memory_restore import LIVE_NOTE, REASON_MERGED_BY_SLEEP, RESTORED_NOTE
from utils.exceptions import (
    AuthorizationError,
    ConflictError,
    NotFoundException,
    QuotaExceededError,
)


def _client(service: MagicMock, user: dict[str, Any] | None = None) -> Any:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from api.main import memory_cloud_exception_handler
    from api.routes.memory import get_memory_service, router
    from auth.dependencies import get_user_from_api_key_or_session
    from utils.exceptions import MemoryCloudException

    app = FastAPI()
    app.include_router(router, prefix="/api/v1/memory")
    app.add_exception_handler(MemoryCloudException, memory_cloud_exception_handler)  # type: ignore[arg-type]
    app.dependency_overrides[get_user_from_api_key_or_session] = lambda: user or {"user_id": "u1"}
    app.dependency_overrides[get_memory_service] = lambda: service
    return TestClient(app)


def _reply(memory_id: Any, *, restored: bool) -> RestoreMemoryResponse:
    return RestoreMemoryResponse(
        restored=restored,
        memory_id=memory_id,
        context_id=uuid4(),
        version=3,
        embedding_status="pending" if restored else "success",
        note=RESTORED_NOTE if restored else LIVE_NOTE,
    )


@pytest.mark.parametrize("restored", [True, False])
def test_restore_answers_200_and_passes_the_key_scope(restored: bool) -> None:
    memory_id, key_ws = uuid4(), uuid4()
    service = MagicMock(
        restore_forgotten=AsyncMock(return_value=_reply(memory_id, restored=restored))
    )
    user = {"user_id": "u1", "api_key_workspace_id": key_ws}
    with _client(service, user) as client:
        response = client.post(f"/api/v1/memory/{memory_id}/restore")
    assert response.status_code == 200
    body = response.json()
    assert body["restored"] is restored and body["edges_restored"] is False
    assert body["memory_id"] == str(memory_id) and body["version"] == 3
    call = service.restore_forgotten.await_args
    assert call.args == (memory_id, "u1")
    assert call.kwargs == {"key_workspace_id": key_ws}


@pytest.mark.parametrize(
    ("error", "status", "details"),
    [
        (NotFoundException("Memory", "x"), 404, {}),
        (
            ConflictError("merged", reason=REASON_MERGED_BY_SLEEP),
            409,
            {"reason": REASON_MERGED_BY_SLEEP},
        ),
        (AuthorizationError("context editor needed"), 403, {}),
        (QuotaExceededError("full"), 429, None),
        (
            ValueError("invalid details.tool_trigger: tool_trigger_requires_user_credential"),
            422,
            None,
        ),
    ],
)
def test_refusals_keep_their_status(error: Exception, status: int, details: Any) -> None:
    service = MagicMock(restore_forgotten=AsyncMock(side_effect=error))
    with _client(service) as client:
        response = client.post(f"/api/v1/memory/{uuid4()}/restore")
    assert response.status_code == status
    if details is not None:
        assert response.json()["details"] == details


def test_a_malformed_id_is_a_validation_error() -> None:
    service = MagicMock(restore_forgotten=AsyncMock())
    with _client(service) as client:
        response = client.post("/api/v1/memory/not-a-uuid/restore")
    assert response.status_code == 422
    service.restore_forgotten.assert_not_awaited()
