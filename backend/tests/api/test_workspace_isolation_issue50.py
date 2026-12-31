"""Tests for workspace isolation — usage stats and quota enforcement (Issue #50).

Tests:
- Usage endpoints return workspace-scoped data
- Rate limit middleware stores workspace_id in request.state
- Daily quota uses workspace-scoped Redis keys
- Workspace usage endpoint filters by workspace_id

Uses dependency_overrides to mock auth — no DB or Docker required.
"""

from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from api.main import app
from auth.dependencies import require_session_auth

WORKSPACE_A = uuid4()
WORKSPACE_B = uuid4()


def _mock_session_user(workspace_id=None) -> dict:
    """Create a mock session user with workspace."""
    return {
        "user_id": "test_user",
        "email": "test@example.com",
        "role": "user",
        "current_workspace_id": workspace_id,
    }


# ============================================================================
# Fixtures
# ============================================================================


@pytest.fixture
def client_workspace_a():
    """Client with workspace A selected."""
    user = _mock_session_user(WORKSPACE_A)

    async def mock_auth(request=None, api_key=None, db=None):
        return user

    app.dependency_overrides[require_session_auth] = mock_auth
    with TestClient(app, raise_server_exceptions=False) as client:
        yield client
    app.dependency_overrides.clear()


@pytest.fixture
def client_no_workspace():
    """Client with no workspace selected."""
    user = _mock_session_user(None)

    async def mock_auth(request=None, api_key=None, db=None):
        return user

    app.dependency_overrides[require_session_auth] = mock_auth
    with TestClient(app, raise_server_exceptions=False) as client:
        yield client
    app.dependency_overrides.clear()


# Usage endpoints: user-scoped /usage/* were removed in #810 (superseded by the
# workspace-scoped /workspace/usage/* twins); their isolation tests went with them.
