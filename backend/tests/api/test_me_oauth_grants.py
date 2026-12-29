"""The connected-apps routes (#2129): list grants, set / clear a default context.

``GET /api/v1/me/oauth/grants``, ``PUT`` and ``DELETE
/api/v1/me/oauth/grants/{client_id}/default-context``. The service layer is
patched; the routes are called directly. The DB-backed behaviour of the
service is pinned in ``tests/services/test_credential_default_context_db.py``.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import get_args
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from api.routes.me_oauth_grants import (
    OAuthGrantDefaultContextUpdate,
    OAuthGrantResponse,
    OAuthGrantSource,
    clear_oauth_grant_default_context,
    disconnect_oauth_grant,
    list_oauth_grants,
    set_oauth_grant_default_context,
)
from services.credential_default_context import GrantSummary
from services.memory_source import ClientSource
from utils.datetime import utcnow
from utils.exceptions import MemoryCloudException

USER = {"user_id": "user-1", "email": "u@example.com", "role": "user"}
CONTEXT_ID = uuid.uuid4()
MODULE = "api.routes.me_oauth_grants"
REF = "msrc_" + "a" * 22
STATES = ("active", "reconnect_required", "settings_only")


def _grant(**over) -> GrantSummary:
    base = {
        "client_id": "client-1",
        "client_name": "Desktop App",
        "scopes": ["memory:read", "memory:write"],
        "default_context_id": None,
        "last_issued_at": utcnow(),
        "state": "active",
        "client_name_source": "self_declared",
    }
    base.update(over)
    return GrantSummary(**base)


def _db() -> MagicMock:
    return MagicMock(commit=AsyncMock())


@pytest.mark.asyncio
async def test_list_returns_the_grants_with_readable_names():
    grants = [_grant(default_context_id=CONTEXT_ID), _grant(client_id="client-2")]
    names = AsyncMock(return_value="proj-alpha")
    with (
        patch(f"{MODULE}.list_grants", new=AsyncMock(return_value=grants)) as listed,
        patch(f"{MODULE}.readable_context_name", new=names),
    ):
        response = await list_oauth_grants(user=USER, db=_db())

    assert listed.await_args.kwargs == {"user_id": "user-1"}
    assert [r.client_id for r in response] == ["client-1", "client-2"]
    assert response[0].default_context_name == "proj-alpha"
    assert response[1].default_context_name is None
    assert response[0].scopes == ["memory:read", "memory:write"]
    # Only the grant with a default is read.
    names.assert_awaited_once()


@pytest.mark.asyncio
async def test_put_sets_a_readable_default():
    db = _db()
    setter = AsyncMock()
    with (
        patch(f"{MODULE}.list_grants", new=AsyncMock(return_value=[_grant()])),
        patch(
            f"{MODULE}.readable_context",
            new=AsyncMock(return_value=SimpleNamespace(name="proj-alpha")),
        ),
        patch(f"{MODULE}.set_grant_default_context", new=setter),
    ):
        response = await set_oauth_grant_default_context(
            client_id="client-1",
            data=OAuthGrantDefaultContextUpdate(default_context_id=CONTEXT_ID),
            user=USER,
            db=db,
        )

    setter.assert_awaited_once_with(
        db, user_id="user-1", client_id="client-1", context_id=CONTEXT_ID
    )
    db.commit.assert_awaited_once()
    assert response.default_context_id == CONTEXT_ID
    assert response.default_context_name == "proj-alpha"


@pytest.mark.asyncio
async def test_put_with_an_unreadable_context_is_a_uniform_404():
    db = _db()
    setter = AsyncMock()
    with (
        patch(f"{MODULE}.list_grants", new=AsyncMock(return_value=[_grant()])),
        patch(f"{MODULE}.readable_context", new=AsyncMock(return_value=None)),
        patch(f"{MODULE}.set_grant_default_context", new=setter),
        pytest.raises(MemoryCloudException) as exc,
    ):
        await set_oauth_grant_default_context(
            client_id="client-1",
            data=OAuthGrantDefaultContextUpdate(default_context_id=CONTEXT_ID),
            user=USER,
            db=db,
        )

    assert exc.value.status_code == 404
    assert exc.value.message == "Context not found"
    setter.assert_not_awaited()
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["put", "delete"])
async def test_a_grant_the_caller_does_not_hold_is_404(method):
    db = _db()
    setter = AsyncMock()
    listed = AsyncMock(return_value=[])  # no grant of this caller for that client
    with (
        patch(f"{MODULE}.list_grants", new=listed),
        patch(f"{MODULE}.set_grant_default_context", new=setter),
        pytest.raises(MemoryCloudException) as exc,
    ):
        if method == "put":
            await set_oauth_grant_default_context(
                client_id="someone-elses",
                data=OAuthGrantDefaultContextUpdate(default_context_id=None),
                user=USER,
                db=db,
            )
        else:
            await clear_oauth_grant_default_context(client_id="someone-elses", user=USER, db=db)

    assert exc.value.status_code == 404
    assert exc.value.message == "OAuth grant not found"
    assert listed.await_args.kwargs == {"user_id": "user-1", "client_id": "someone-elses"}
    setter.assert_not_awaited()


@pytest.mark.asyncio
async def test_put_null_and_delete_clear_without_a_read():
    for call in ("put", "delete"):
        db = _db()
        setter = AsyncMock()
        reader = AsyncMock()
        grants = [_grant(default_context_id=CONTEXT_ID)]
        with (
            patch(f"{MODULE}.list_grants", new=AsyncMock(return_value=grants)),
            patch(f"{MODULE}.readable_context", new=reader),
            patch(f"{MODULE}.readable_context_name", new=reader),
            patch(f"{MODULE}.set_grant_default_context", new=setter),
        ):
            if call == "put":
                response = await set_oauth_grant_default_context(
                    client_id="client-1",
                    data=OAuthGrantDefaultContextUpdate(default_context_id=None),
                    user=USER,
                    db=db,
                )
                assert response.default_context_id is None
            else:
                assert (
                    await clear_oauth_grant_default_context(client_id="client-1", user=USER, db=db)
                    is None
                )

        setter.assert_awaited_once_with(db, user_id="user-1", client_id="client-1", context_id=None)
        reader.assert_not_awaited()
        db.commit.assert_awaited_once()


def test_the_routes_are_session_only():
    """An API key or another app's bearer token cannot manage app grants."""
    import inspect

    from auth.dependencies import SessionUser

    for route in (
        list_oauth_grants,
        set_oauth_grant_default_context,
        clear_oauth_grant_default_context,
        disconnect_oauth_grant,
    ):
        assert inspect.signature(route).parameters["user"].annotation in (
            SessionUser,
            "SessionUser",
        )


def test_the_routes_are_registered_under_api_v1_me_oauth():
    from tests.api.test_capacity_lock_route_table import _registered_routes

    routes = _registered_routes()
    assert routes[("GET", "/api/v1/me/oauth/grants")] == "me_oauth_grants"
    assert routes[("PUT", "/api/v1/me/oauth/grants/{client_id}/default-context")]
    assert routes[("DELETE", "/api/v1/me/oauth/grants/{client_id}/default-context")]
    assert routes[("DELETE", "/api/v1/me/oauth/grants/{client_id}")] == "me_oauth_grants"
    assert routes[("PATCH", "/api/v1/config/api-keys/{key_id}")] == "api_keys"


@pytest.mark.asyncio
async def test_disconnect_revokes_the_callers_grant_of_that_app():
    """#3262: the caller ends their own grant of one app."""
    db = _db()
    revoke = AsyncMock()
    with (
        patch(f"{MODULE}.list_grants", new=AsyncMock(return_value=[_grant()])) as listed,
        patch(f"{MODULE}.revoke_user_client_grants", new=revoke),
    ):
        assert await disconnect_oauth_grant(client_id="client-1", user=USER, db=db) is None

    assert listed.await_args.kwargs == {"user_id": "user-1", "client_id": "client-1"}
    revoke.assert_awaited_once_with(db, "user-1", "client-1")
    db.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_disconnect_of_an_approval_not_yet_collected():
    """#3262: an app approved but without a token yet (a pending authorization
    code or an approved device code of the caller) is disconnected too."""
    db = _db()
    revoke = AsyncMock()
    pending = AsyncMock(return_value=True)
    with (
        patch(f"{MODULE}.list_grants", new=AsyncMock(return_value=[])),
        patch(f"{MODULE}.has_pending_approval", new=pending),
        patch(f"{MODULE}.revoke_user_client_grants", new=revoke),
    ):
        assert await disconnect_oauth_grant(client_id="client-1", user=USER, db=db) is None

    pending.assert_awaited_once_with(db, "user-1", "client-1")
    revoke.assert_awaited_once_with(db, "user-1", "client-1")
    db.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_disconnect_of_a_grant_the_caller_does_not_hold_is_404():
    db = _db()
    revoke = AsyncMock()
    with (
        patch(f"{MODULE}.list_grants", new=AsyncMock(return_value=[])),
        patch(f"{MODULE}.has_pending_approval", new=AsyncMock(return_value=False)),
        patch(f"{MODULE}.revoke_user_client_grants", new=revoke),
        pytest.raises(MemoryCloudException) as exc,
    ):
        await disconnect_oauth_grant(client_id="someone-elses", user=USER, db=db)

    assert exc.value.status_code == 404
    assert exc.value.message == "OAuth grant not found"
    revoke.assert_not_awaited()
    db.commit.assert_not_awaited()


# --- the state of a grant (#3364) -------------------------------------------


@pytest.mark.asyncio
async def test_list_returns_the_state_of_each_grant():
    grants = [_grant(client_id=state, state=state) for state in STATES]
    with patch(f"{MODULE}.list_grants", new=AsyncMock(return_value=grants)):
        response = await list_oauth_grants(user=USER, db=_db())

    assert [(r.client_id, r.state) for r in response] == [(s, s) for s in STATES]


@pytest.mark.asyncio
@pytest.mark.parametrize("state", STATES)
async def test_put_returns_the_grant_it_changed(state):
    """Every field but the default context is the listed grant's."""
    source = ClientSource(workspace_id=uuid.uuid4(), source_ref=REF)
    grant = _grant(
        state=state,
        sources=[source],
        client_name_source="deployment",
        sources_available=False,
    )
    with (
        patch(f"{MODULE}.list_grants", new=AsyncMock(return_value=[grant])),
        patch(
            f"{MODULE}.readable_context",
            new=AsyncMock(return_value=SimpleNamespace(name="proj-alpha")),
        ),
        patch(f"{MODULE}.set_grant_default_context", new=AsyncMock()),
    ):
        response = await set_oauth_grant_default_context(
            client_id="client-1",
            data=OAuthGrantDefaultContextUpdate(default_context_id=CONTEXT_ID),
            user=USER,
            db=_db(),
        )

    assert response.state == state
    assert [s.source_ref for s in response.sources] == [REF]
    assert response.scopes == grant.scopes
    assert response.default_context_id == CONTEXT_ID
    assert response.client_name_source == "deployment"
    assert response.sources_available is False


@pytest.mark.asyncio
@pytest.mark.parametrize("state", STATES)
async def test_a_grant_in_any_state_can_be_disconnected(state):
    db = _db()
    revoke = AsyncMock()
    with (
        patch(f"{MODULE}.list_grants", new=AsyncMock(return_value=[_grant(state=state)])),
        patch(f"{MODULE}.revoke_user_client_grants", new=revoke),
    ):
        await disconnect_oauth_grant(client_id="client-1", user=USER, db=db)

    revoke.assert_awaited_once_with(db, "user-1", "client-1")
    db.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_the_default_of_a_settings_only_grant_can_be_cleared():
    db = _db()
    setter = AsyncMock()
    grant = _grant(
        state="settings_only", scopes=[], last_issued_at=None, default_context_id=CONTEXT_ID
    )
    with (
        patch(f"{MODULE}.list_grants", new=AsyncMock(return_value=[grant])),
        patch(f"{MODULE}.set_grant_default_context", new=setter),
    ):
        await clear_oauth_grant_default_context(client_id="client-1", user=USER, db=db)

    setter.assert_awaited_once_with(db, user_id="user-1", client_id="client-1", context_id=None)
    db.commit.assert_awaited_once()


def test_the_response_says_neither_online_nor_last_used():
    fields = OAuthGrantResponse.model_fields
    assert set(fields) == {
        "client_id",
        "client_name",
        "client_name_source",
        "scopes",
        "default_context_id",
        "default_context_name",
        "last_issued_at",
        "state",
        "sources",
        "sources_available",
    }
    assert get_args(fields["state"].annotation) == STATES
    assert fields["state"].is_required()
    assert get_args(fields["client_name_source"].annotation) == ("deployment", "self_declared")
    assert fields["client_name_source"].is_required()
    assert fields["sources_available"].is_required()


# --- the references the caller's memories carry (#3365) ---------------------


@pytest.mark.asyncio
async def test_list_returns_the_sources_of_each_grant():
    sources = [
        ClientSource(workspace_id=uuid.uuid4(), source_ref="msrc_" + letter * 22) for letter in "ab"
    ]
    grants = [_grant(sources=sources), _grant(client_id="client-2")]
    with patch(f"{MODULE}.list_grants", new=AsyncMock(return_value=grants)):
        first, second = await list_oauth_grants(user=USER, db=_db())

    assert first.model_dump(mode="json")["sources"] == [
        {"workspace_id": str(s.workspace_id), "source_ref": s.source_ref} for s in sources
    ]
    assert second.sources == []


def test_a_source_names_a_workspace_and_a_reference_only():
    assert set(OAuthGrantSource.model_fields) == {"workspace_id", "source_ref"}


# --- the name's origin and the read of the sources (#3381) ------------------


@pytest.mark.asyncio
async def test_list_returns_the_name_source_of_each_grant():
    grants = [_grant(client_name_source="deployment"), _grant(client_id="client-2")]
    with patch(f"{MODULE}.list_grants", new=AsyncMock(return_value=grants)):
        response = await list_oauth_grants(user=USER, db=_db())

    assert [r.model_dump(mode="json")["client_name_source"] for r in response] == [
        "deployment",
        "self_declared",
    ]


@pytest.mark.asyncio
async def test_list_tells_unread_sources_from_none():
    grants = [_grant(sources_available=False), _grant(client_id="client-2")]
    with patch(f"{MODULE}.list_grants", new=AsyncMock(return_value=grants)):
        response = await list_oauth_grants(user=USER, db=_db())

    unread, none = (r.model_dump(mode="json") for r in response)
    assert unread["sources"] == [] and unread["sources_available"] is False
    assert none["sources"] == [] and none["sources_available"] is True


@pytest.mark.asyncio
async def test_a_grant_whose_sources_were_not_read_can_be_disconnected():
    db = _db()
    revoke = AsyncMock()
    with (
        patch(
            f"{MODULE}.list_grants", new=AsyncMock(return_value=[_grant(sources_available=False)])
        ),
        patch(f"{MODULE}.revoke_user_client_grants", new=revoke),
    ):
        await disconnect_oauth_grant(client_id="client-1", user=USER, db=db)

    revoke.assert_awaited_once_with(db, "user-1", "client-1")
    db.commit.assert_awaited_once()
