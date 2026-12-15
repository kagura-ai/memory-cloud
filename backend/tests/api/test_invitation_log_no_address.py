"""#3202: a refused invitation does not write the addresses into the API log.

The ``ValidationError`` messages name the invitee ("User with email … is
already a member", "Active invitation already exists for …") or both
addresses ("restricted to … You are logged in as …"). They go back to the
caller in the 400; the log line carries a fixed event name.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

from api.routes import invitations as inv_routes
from utils.exceptions import ValidationError

INVITEE = "invitee@example.com"
CALLER = "caller@example.com"


@pytest.mark.asyncio
async def test_create_refusal_logs_no_address(monkeypatch) -> None:
    message = f"User with email {INVITEE} is already a member of this workspace."
    monkeypatch.setattr(
        inv_routes,
        "authorize_workspace_management",
        AsyncMock(side_effect=ValidationError(message)),
    )
    logger = MagicMock()
    monkeypatch.setattr(inv_routes, "logger", logger)
    workspace_id = uuid.uuid4()

    with pytest.raises(HTTPException) as exc:
        await inv_routes.create_invitation(
            workspace_id=workspace_id,
            request=SimpleNamespace(email=INVITEE, role="member"),
            current_user={"user_id": "u-1", "email": CALLER},
            db=MagicMock(),
        )

    assert exc.value.status_code == 400
    assert INVITEE in exc.value.detail  # the caller still reads why
    logger.warning.assert_called_once_with(
        "invitation_create_rejected", workspace_id=str(workspace_id)
    )
    assert not any(INVITEE in repr(c) or CALLER in repr(c) for c in logger.mock_calls)


@pytest.mark.asyncio
async def test_accept_refusal_logs_no_address(monkeypatch) -> None:
    message = f"This invitation is restricted to {INVITEE}. You are logged in as {CALLER}."
    service = MagicMock()
    service.accept_invitation = AsyncMock(side_effect=ValidationError(message))
    monkeypatch.setattr(inv_routes, "InvitationService", lambda db: service)
    logger = MagicMock()
    monkeypatch.setattr(inv_routes, "logger", logger)

    with pytest.raises(HTTPException) as exc:
        await inv_routes.accept_invitation(
            request=SimpleNamespace(token="t" * 64),
            current_user={"user_id": "u-1", "email": CALLER},
            db=MagicMock(),
        )

    assert exc.value.status_code == 400
    logger.warning.assert_called_once_with("invitation_accept_rejected")
    assert not any(INVITEE in repr(c) or CALLER in repr(c) for c in logger.mock_calls)
