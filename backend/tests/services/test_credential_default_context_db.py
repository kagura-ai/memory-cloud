"""The credential default context service against a real database (#2129).

``readable_context`` / ``readable_context_options`` (the read rules: private
contexts, other workspaces), ``set_grant_default_context`` (upsert, clear),
``list_grants`` (live tokens grouped by client, plus settings rows, and the
state of each). Needs the DB container (``TEST_DATABASE_URL``).
"""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from sqlalchemy import func, select, text

from api.routes.me_oauth_grants import disconnect_oauth_grant
from auth.deployment_clients import DEPLOYMENT_PROVIDER
from auth.oauth_registration_clients import OPERATOR_REGISTERED_PROVIDER
from models.auth import (
    APIKey,
    Context,
    OAuth2AuthorizationCode,
    OAuth2Client,
    OAuth2DeviceCode,
    OAuth2Token,
    OAuthGrantSetting,
    Workspace,
    WorkspaceMember,
    WorkspaceRole,
)
from models.memory import Memory
from models.memory_source import SOURCE_KIND_OAUTH_CLIENT, MemorySource
from services.credential_default_context import (
    grant_default_context_id,
    list_grants,
    readable_context,
    readable_context_options,
    set_grant_default_context,
)
from services.memory_source import ClientSource, own_oauth_client_sources
from services.oauth_grant_revocation import has_pending_approval, revoke_user_client_grants
from tests.integration._sign_in_pins import shapes
from tests.integration._slot_world import StatementRecorder
from utils.datetime import utcnow
from utils.exceptions import NotFoundException
from utils.public_id import PublicIdPrefix, new_public_id


async def _seed(db, user: str):
    """Two workspaces of ``user`` and one of a stranger, with a few contexts."""
    stranger = f"stranger-{uuid4().hex[:6]}"
    ws_a = Workspace(id=uuid4(), name=f"A-{uuid4().hex[:6]}", owner_user_id=user)
    ws_b = Workspace(id=uuid4(), name=f"B-{uuid4().hex[:6]}", owner_user_id=user)
    ws_x = Workspace(id=uuid4(), name=f"X-{uuid4().hex[:6]}", owner_user_id=stranger)
    db.add_all([ws_a, ws_b, ws_x])
    await db.flush()
    db.add_all(
        [
            WorkspaceMember(workspace_id=ws_a.id, user_id=user, role=WorkspaceRole.OWNER),
            WorkspaceMember(workspace_id=ws_b.id, user_id=user, role=WorkspaceRole.OWNER),
            WorkspaceMember(workspace_id=ws_x.id, user_id=stranger, role=WorkspaceRole.OWNER),
        ]
    )

    def ctx(ws, name, *, created_by=user, private=False):
        return Context(
            id=uuid4(),
            workspace_id=ws.id,
            name=name,
            display_name=name,
            created_by=created_by,
            is_private=private,
        )

    contexts = {
        "a1": ctx(ws_a, "zeta"),
        "a2": ctx(ws_a, "alpha"),
        "b1": ctx(ws_b, "beta"),
        "x1": ctx(ws_x, "foreign", created_by=stranger),
    }
    db.add_all(contexts.values())
    await db.flush()
    return ws_a, ws_b, contexts


async def _client(db, name: str = "Desktop App", **columns) -> str:
    client_id = f"c-{uuid4().hex[:12]}"
    db.add(
        OAuth2Client(
            client_id=client_id,
            client_secret_hash="x" * 64,
            client_name=name,
            redirect_uris=["http://127.0.0.1/cb"],
            grant_types=["authorization_code"],
            response_types=["code"],
            scope="memory:read memory:write",
            token_endpoint_auth_method="none",
            **columns,
        )
    )
    await db.flush()
    return client_id


def _token(
    client_id: str,
    user: str,
    scope: str,
    *,
    revoked=False,
    age_minutes=0,
    refresh=False,
    access_revoked=False,
    refresh_revoked=False,
    expires_in: int = 3600,
):
    now = utcnow()
    return OAuth2Token(
        client_id=client_id,
        user_id=user,
        access_token=uuid4().hex,
        refresh_token=uuid4().hex if refresh else None,
        scope=scope,
        revoked=revoked,
        expires_in=expires_in,
        issued_at=now - timedelta(minutes=age_minutes),
        access_token_revoked_at=now if access_revoked else None,
        refresh_token_revoked_at=now if refresh_revoked else None,
    )


@pytest.mark.asyncio
async def test_readable_context_follows_the_read_rules(db_session):
    user = f"u-{uuid4().hex[:8]}"
    ws_a, _ws_b, ctx = await _seed(db_session, user)

    assert (await readable_context(db_session, user_id=user, context_id=ctx["a1"].id)).id == (
        ctx["a1"].id
    )
    assert await readable_context(db_session, user_id=user, context_id=ctx["x1"].id) is None
    assert await readable_context(db_session, user_id=user, context_id=uuid4()) is None
    # A workspace-scoped key is confined to its workspace.
    assert (
        await readable_context(
            db_session, user_id=user, context_id=ctx["b1"].id, key_workspace_id=ws_a.id
        )
        is None
    )


@pytest.mark.asyncio
async def test_options_span_the_users_workspaces_sorted_and_capped(db_session):
    user = f"u-{uuid4().hex[:8]}"
    ws_a, ws_b, ctx = await _seed(db_session, user)

    options = await readable_context_options(db_session, user_id=user)

    assert [(o.workspace_name, o.name) for o in options] == [
        (ws_a.name, "alpha"),
        (ws_a.name, "zeta"),
        (ws_b.name, "beta"),
    ]
    assert ctx["x1"].id not in {o.context_id for o in options}
    assert len(await readable_context_options(db_session, user_id=user, limit=2)) == 2


@pytest.mark.asyncio
async def test_set_grant_default_upserts_and_clears(db_session):
    user = f"u-{uuid4().hex[:8]}"
    _ws_a, _ws_b, ctx = await _seed(db_session, user)
    client_id = await _client(db_session)

    # Clearing without a row writes nothing.
    await set_grant_default_context(db_session, user_id=user, client_id=client_id, context_id=None)
    assert await db_session.get(OAuthGrantSetting, (user, client_id)) is None

    await set_grant_default_context(
        db_session, user_id=user, client_id=client_id, context_id=ctx["a1"].id
    )
    assert (
        await grant_default_context_id(db_session, user_id=user, client_id=client_id)
        == ctx["a1"].id
    )

    await set_grant_default_context(
        db_session, user_id=user, client_id=client_id, context_id=ctx["b1"].id
    )
    assert (
        await grant_default_context_id(db_session, user_id=user, client_id=client_id)
        == ctx["b1"].id
    )

    await set_grant_default_context(db_session, user_id=user, client_id=client_id, context_id=None)
    row = await db_session.get(OAuthGrantSetting, (user, client_id))
    assert row is not None and row.default_context_id is None


@pytest.mark.asyncio
async def test_list_grants_groups_live_tokens_and_keeps_settings_rows(db_session):
    user = f"u-{uuid4().hex[:8]}"
    _ws_a, _ws_b, ctx = await _seed(db_session, user)
    newer = await _client(db_session, "Newer App")
    older = await _client(db_session, "Older App")
    gone = await _client(db_session, "Revoked App")
    other_users = await _client(db_session, "Someone Else's App")
    db_session.add_all(
        [
            _token(newer, user, "memory:read", age_minutes=1),
            _token(newer, user, "memory:read memory:write", age_minutes=2),
            _token(older, user, "memory:read", age_minutes=30),
            _token(gone, user, "memory:read", revoked=True),
            # Rotated / RFC 7009-revoked: both stamps set, ``revoked`` left False.
            _token(
                gone, user, "memory:admin", refresh=True, access_revoked=True, refresh_revoked=True
            ),
            # A revoked access token whose refresh token still works is live.
            _token(older, user, "memory:write", refresh=True, access_revoked=True, age_minutes=40),
            _token(other_users, "someone-else", "memory:read"),
        ]
    )
    await db_session.flush()
    await set_grant_default_context(
        db_session, user_id=user, client_id=older, context_id=ctx["a2"].id
    )
    # A revoked client whose setting is still stored stays listed (clearable).
    await set_grant_default_context(
        db_session, user_id=user, client_id=gone, context_id=ctx["a1"].id
    )

    grants = await list_grants(db_session, user_id=user)

    assert [g.client_id for g in grants] == [newer, older, gone]
    first, second, third = grants
    assert first.client_name == "Newer App"
    assert first.scopes == ["memory:read", "memory:write"]
    assert first.default_context_id is None
    assert second.default_context_id == ctx["a2"].id
    assert second.scopes == ["memory:read", "memory:write"]
    assert third.scopes == [] and third.last_issued_at is None
    assert third.default_context_id == ctx["a1"].id
    # The one-client form answers that client only.
    (only,) = await list_grants(db_session, user_id=user, client_id=older)
    assert only.client_id == older
    assert await list_grants(db_session, user_id=user, client_id=other_users) == []


# --- the state of a listed grant (#3364) ------------------------------------

_EXPIRED = {"age_minutes": 120}  # past the default one-hour access token


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tokens",
    [
        pytest.param([{}], id="unexpired-access-without-refresh"),
        pytest.param([{**_EXPIRED, "refresh": True}], id="expired-access-usable-refresh"),
        pytest.param([{"access_revoked": True, "refresh": True}], id="revoked-access-refresh"),
        pytest.param([_EXPIRED, {}], id="one-usable-of-two"),
        pytest.param([{"age_minutes": 90, "expires_in": 7200}], id="longer-lifetime"),
        # The access token works on, whatever happened to the refresh token.
        pytest.param([{"refresh": True, "refresh_revoked": True}], id="revoked-refresh"),
    ],
)
async def test_a_grant_with_a_usable_token_is_active(db_session, tokens):
    user = f"u-{uuid4().hex[:8]}"
    client_id = await _client(db_session)
    db_session.add_all([_token(client_id, user, "memory:read", **over) for over in tokens])
    await db_session.flush()

    (grant,) = await list_grants(db_session, user_id=user)

    assert grant.state == "active"
    assert grant.scopes == ["memory:read"]
    assert grant.last_issued_at is not None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "token",
    [
        pytest.param(_EXPIRED, id="no-refresh"),
        pytest.param({**_EXPIRED, "refresh": True, "refresh_revoked": True}, id="refresh-revoked"),
        pytest.param({"age_minutes": 2, "expires_in": 60}, id="shorter-lifetime"),
    ],
)
async def test_a_grant_without_a_usable_token_needs_reconnecting(db_session, token):
    user = f"u-{uuid4().hex[:8]}"
    client_id = await _client(db_session)
    row = _token(client_id, user, "memory:read", **token)
    db_session.add(row)
    await db_session.flush()

    (grant,) = await list_grants(db_session, user_id=user)

    assert grant.state == "reconnect_required"
    assert grant.scopes == []
    assert grant.last_issued_at == row.issued_at


@pytest.mark.asyncio
async def test_an_empty_refresh_token_is_none(db_session):
    """As ``OAuth2Token.is_refresh_token_active`` reads it."""
    user = f"u-{uuid4().hex[:8]}"
    row = _token(await _client(db_session), user, "memory:read", **_EXPIRED)
    row.refresh_token = ""
    db_session.add(row)
    await db_session.flush()

    assert not row.is_refresh_token_active()
    (grant,) = await list_grants(db_session, user_id=user)
    assert grant.state == "reconnect_required"


@pytest.mark.asyncio
@pytest.mark.parametrize("revoked_rows", [False, True])
async def test_a_setting_without_a_listed_token_is_settings_only(db_session, revoked_rows):
    user = f"u-{uuid4().hex[:8]}"
    _ws_a, _ws_b, ctx = await _seed(db_session, user)
    client_id = await _client(db_session)
    if revoked_rows:
        db_session.add_all(
            [
                _token(client_id, user, "memory:read", revoked=True),
                _token(
                    client_id,
                    user,
                    "memory:read",
                    refresh=True,
                    access_revoked=True,
                    refresh_revoked=True,
                ),
            ]
        )
    await set_grant_default_context(
        db_session, user_id=user, client_id=client_id, context_id=ctx["a1"].id
    )

    (grant,) = await list_grants(db_session, user_id=user)
    assert grant.state == "settings_only"
    assert grant.scopes == [] and grant.last_issued_at is None
    assert grant.default_context_id == ctx["a1"].id

    # Its default can still be cleared; the entry stays until it is disconnected.
    await set_grant_default_context(db_session, user_id=user, client_id=client_id, context_id=None)
    (cleared,) = await list_grants(db_session, user_id=user)
    assert cleared.state == "settings_only" and cleared.default_context_id is None


@pytest.mark.asyncio
async def test_scopes_come_from_usable_tokens_only(db_session):
    user = f"u-{uuid4().hex[:8]}"
    client_id = await _client(db_session)
    newest = _token(client_id, user, "memory:admin", age_minutes=5, expires_in=60)
    db_session.add_all(
        [_token(client_id, user, "memory:read", refresh=True, age_minutes=90), newest]
    )
    await db_session.flush()

    (grant,) = await list_grants(db_session, user_id=user)

    assert grant.state == "active"
    assert grant.scopes == ["memory:read"]
    # The newest issuance, whether or not that token still works.
    assert grant.last_issued_at == newest.issued_at


@pytest.mark.asyncio
async def test_the_state_is_the_callers_own_and_keeps_the_order(db_session):
    user = f"u-{uuid4().hex[:8]}"
    newest, expired, oldest = [await _client(db_session, name) for name in ("N", "E", "O")]
    db_session.add_all(
        [
            _token(newest, user, "memory:read", age_minutes=1),
            _token(expired, user, "memory:read", age_minutes=120),
            _token(oldest, user, "memory:read", refresh=True, age_minutes=240),
            # Someone else's usable token of the same client.
            _token(expired, "someone-else", "memory:admin", refresh=True),
        ]
    )
    await db_session.flush()

    grants = await list_grants(db_session, user_id=user)

    assert [(g.client_id, g.state) for g in grants] == [
        (newest, "active"),
        (expired, "reconnect_required"),
        (oldest, "active"),
    ]
    assert grants[1].scopes == []


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["active", "reconnect_required", "settings_only"])
async def test_every_state_can_be_disconnected(db_session, state):
    user = f"u-{uuid4().hex[:8]}"
    _ws_a, _ws_b, ctx = await _seed(db_session, user)
    client_id = await _client(db_session)
    if state != "settings_only":
        expired = _EXPIRED if state == "reconnect_required" else {}
        db_session.add(_token(client_id, user, "memory:read", **expired))
        await db_session.flush()
    await set_grant_default_context(
        db_session, user_id=user, client_id=client_id, context_id=ctx["a1"].id
    )
    (grant,) = await list_grants(db_session, user_id=user, client_id=client_id)
    assert grant.state == state

    await revoke_user_client_grants(db_session, user, client_id)

    assert await list_grants(db_session, user_id=user, client_id=client_id) == []


# --- the references the caller's memories carry (#3365) ---------------------


async def _written_by(db, user: str, client_id: str, context: Context) -> str:
    """One memory of ``user`` that ``client_id`` wrote; returns its reference."""
    ref = new_public_id(PublicIdPrefix.MEMORY_SOURCE)
    db.add(
        MemorySource(
            workspace_id=context.workspace_id,
            kind=SOURCE_KIND_OAUTH_CLIENT,
            subject=client_id,
            public_id=ref,
        )
    )
    db.add(
        Memory(
            id=uuid4(),
            user_id=user,
            workspace_id=context.workspace_id,
            context_id=context.id,
            summary="a summary",
            content="c",
            type="note",
            client="pytest",
            source_ref=ref,
        )
    )
    await db.flush()
    return ref


@pytest.mark.asyncio
async def test_each_grant_carries_its_own_sources(db_session):
    user = f"u-{uuid4().hex[:8]}"
    ws_a, _ws_b, ctx = await _seed(db_session, user)
    writer = await _client(db_session, "Writer")
    settings_only = await _client(db_session, "Setting")
    db_session.add(_token(writer, user, "memory:write"))
    ref = await _written_by(db_session, user, writer, ctx["a1"])
    await set_grant_default_context(
        db_session, user_id=user, client_id=settings_only, context_id=ctx["a1"].id
    )

    grants = {g.client_id: g for g in await list_grants(db_session, user_id=user)}

    assert grants[writer].sources == [ClientSource(workspace_id=ws_a.id, source_ref=ref)]
    assert grants[settings_only].sources == []
    # Read, and none: not the same as a failed read (#3381).
    assert grants[writer].sources_available is True
    assert grants[settings_only].sources_available is True


@pytest.mark.asyncio
async def test_the_number_of_queries_does_not_depend_on_the_clients(db_session):
    """#3381: three connected clients, each with a token, a saved default and
    a memory it wrote, are read with the statements one of them takes."""

    async def connected(clients: int) -> str:
        user = f"u-{uuid4().hex[:8]}"
        _ws_a, _ws_b, ctx = await _seed(db_session, user)
        for i, key in enumerate(("a1", "a2", "b1")[:clients]):
            provider = DEPLOYMENT_PROVIDER if i == 1 else None
            client_id = await _client(db_session, f"App {i}", provider=provider)
            db_session.add(_token(client_id, user, "memory:write"))
            await _written_by(db_session, user, client_id, ctx[key])
            await set_grant_default_context(
                db_session, user_id=user, client_id=client_id, context_id=ctx[key].id
            )
        await db_session.flush()
        return user

    issued = {}
    for clients in (1, 3):
        user = await connected(clients)
        with StatementRecorder(db_session.bind) as recorder:
            grants = await list_grants(db_session, user_id=user)
        assert len(grants) == clients
        assert all(g.sources and g.default_context_id and g.sources_available for g in grants)
        issued[clients] = recorder.statements

    assert any("oauth_tokens" in s for s in issued[1])  # the recorder saw the read
    assert len(issued[3]) == len(issued[1]), issued[3]


@pytest.mark.asyncio
async def test_a_failed_source_read_marks_every_grant_and_nothing_else(db_session):
    """#3381: the grants say that their sources were not read; the rest of
    each is what a working read returns."""
    user = f"u-{uuid4().hex[:8]}"
    system = await _client(db_session, "Example Connector", provider=DEPLOYMENT_PROVIDER)
    other = await _client(db_session)
    db_session.add_all(
        [
            _token(system, user, "memory:read", age_minutes=1),
            _token(other, user, "memory:write", age_minutes=2),
        ]
    )
    await db_session.flush()

    async def fail(db, **_kwargs):
        await db.execute(text("SELECT 1 / 0"))

    with patch(
        "services.credential_default_context.own_oauth_client_sources",
        new=AsyncMock(side_effect=fail),
    ):
        unread = await list_grants(db_session, user_id=user)
    read = await list_grants(db_session, user_id=user)

    assert [(g.client_id, g.sources, g.sources_available) for g in unread] == [
        (system, [], False),
        (other, [], False),
    ]
    assert [g.client_name_source for g in unread] == ["deployment", "self_declared"]
    assert [replace(g, sources_available=True) for g in unread] == read


@pytest.mark.asyncio
async def test_a_failed_source_read_keeps_the_grant(db_session):
    """Disconnect and the default context go through this list: they must not
    depend on a read of the memories."""
    user = f"u-{uuid4().hex[:8]}"
    client_id = await _client(db_session)
    db_session.add(_token(client_id, user, "memory:read"))
    await db_session.flush()

    async def fail(db, **_kwargs):
        await db.execute(text("SELECT 1 / 0"))

    with patch(
        "services.credential_default_context.own_oauth_client_sources",
        new=AsyncMock(side_effect=fail),
    ) as read:
        (grant,) = await list_grants(db_session, user_id=user, client_id=client_id)

    read.assert_awaited_once()
    assert grant.state == "active" and grant.sources == []
    assert grant.sources_available is False
    # The transaction is still usable.
    await revoke_user_client_grants(db_session, user, client_id)
    assert await list_grants(db_session, user_id=user) == []


# --- where a grant's client name comes from (#3381) -------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("provider", "owned", "in_workspace", "expected"),
    [
        pytest.param(DEPLOYMENT_PROVIDER, False, False, "deployment", id="system-row"),
        pytest.param(None, False, False, "self_declared", id="column-default"),
        pytest.param(
            OPERATOR_REGISTERED_PROVIDER,
            False,
            False,
            "self_declared",
            id="operator-allowed-registration",
        ),
        pytest.param("example", False, False, "self_declared", id="another-provider"),
        pytest.param("custom", True, False, "self_declared", id="created-by-a-user"),
        pytest.param(DEPLOYMENT_PROVIDER, True, False, "self_declared", id="marked-with-an-owner"),
        pytest.param(DEPLOYMENT_PROVIDER, False, True, "self_declared", id="marked-in-a-workspace"),
    ],
)
async def test_the_name_source_follows_the_client_row(
    db_session, provider, owned, in_workspace, expected
):
    """No deployment client is configured in this test, so the system-row case
    also shows that the answer does not read the settings."""
    user = f"u-{uuid4().hex[:8]}"
    ws_a, _ws_b, _ctx = await _seed(db_session, user)
    columns: dict = {}
    if provider is not None:
        columns["provider"] = provider
    if owned:
        columns["owner_id"] = user
    if in_workspace:
        columns["workspace_id"] = ws_a.id
    client_id = await _client(db_session, **columns)
    db_session.add(_token(client_id, user, "memory:read"))
    await db_session.flush()

    (grant,) = await list_grants(db_session, user_id=user)

    assert grant.client_name_source == expected


@pytest.mark.asyncio
async def test_a_settings_only_grant_has_a_name_source(db_session):
    user = f"u-{uuid4().hex[:8]}"
    _ws_a, _ws_b, ctx = await _seed(db_session, user)
    client_id = await _client(db_session, "Example Connector", provider=DEPLOYMENT_PROVIDER)
    await set_grant_default_context(
        db_session, user_id=user, client_id=client_id, context_id=ctx["a1"].id
    )

    (grant,) = await list_grants(db_session, user_id=user)

    assert (grant.state, grant.client_name_source) == ("settings_only", "deployment")


@pytest.mark.asyncio
async def test_the_name_source_changes_nothing_else(db_session):
    user = f"u-{uuid4().hex[:8]}"
    older = await _client(db_session, "Desktop App")
    newer = await _client(db_session, "Example Connector", provider=DEPLOYMENT_PROVIDER)
    db_session.add_all(
        [
            _token(older, user, "memory:read", age_minutes=30),
            _token(newer, user, "memory:read memory:write", age_minutes=1),
        ]
    )
    await db_session.flush()

    grants = await list_grants(db_session, user_id=user)

    assert [(g.client_id, g.client_name, g.scopes, g.state) for g in grants] == [
        (newer, "Example Connector", ["memory:read", "memory:write"], "active"),
        (older, "Desktop App", ["memory:read"], "active"),
    ]
    assert all(g.last_issued_at is not None for g in grants)


@pytest.mark.asyncio
async def test_api_key_default_is_cleared_when_its_context_is_deleted(db_session):
    """``ON DELETE SET NULL`` on both columns (the model's FKs)."""
    from sqlalchemy import delete

    user = f"u-{uuid4().hex[:8]}"
    _ws_a, _ws_b, ctx = await _seed(db_session, user)
    client_id = await _client(db_session)
    key = APIKey(
        key_hash=uuid4().hex.ljust(64, "0"),
        key_prefix="kagura_test",
        name=f"k-{uuid4().hex[:6]}",
        user_id=user,
        default_context_id=ctx["a1"].id,
    )
    db_session.add(key)
    await set_grant_default_context(
        db_session, user_id=user, client_id=client_id, context_id=ctx["a1"].id
    )
    await db_session.flush()

    await db_session.execute(delete(Context).where(Context.id == ctx["a1"].id))
    await db_session.flush()

    key_default = (
        await db_session.execute(select(APIKey.default_context_id).where(APIKey.id == key.id))
    ).scalar_one()
    grant_default = (
        await db_session.execute(
            select(OAuthGrantSetting.default_context_id).where(
                OAuthGrantSetting.user_id == user, OAuthGrantSetting.client_id == client_id
            )
        )
    ).scalar_one()
    assert key_default is None
    assert grant_default is None


# --- what the list and the pending approval run (#3414) --------------------

#: The memberships of the reach rule, then the sources.
_SOURCES_READ = ["SELECT workspace_members", "SELECT memory_sources"]


def _code(client_id: str, user: str, *, minutes: int = 10) -> OAuth2AuthorizationCode:
    return OAuth2AuthorizationCode(
        code=uuid4().hex,
        client_id=client_id,
        user_id=user,
        redirect_uri="http://127.0.0.1/cb",
        scope="memory:read",
        auth_time=utcnow(),
        expires_at=utcnow() + timedelta(minutes=minutes),
    )


def _device(client_id: str, user: str, *, minutes: int = 10, approved: bool = True):
    return OAuth2DeviceCode(
        device_code=uuid4().hex,
        user_code=uuid4().hex[:8].upper(),
        client_id=client_id,
        scope="memory:read",
        user_id=user,
        authorized_at=utcnow() if approved else None,
        expires_at=utcnow() + timedelta(minutes=minutes),
    )


@pytest.mark.asyncio
async def test_the_statements_of_the_list(db_session):
    user = f"u-{uuid4().hex[:8]}"
    ws_a, _ws_b, ctx = await _seed(db_session, user)
    client_id = await _client(db_session)
    newest = _token(client_id, user, "memory:write", age_minutes=1)
    db_session.add_all(
        [_token(client_id, user, "memory:read", refresh=True, age_minutes=9), newest]
    )
    ref = await _written_by(db_session, user, client_id, ctx["a1"])

    with StatementRecorder(db_session.bind) as recorder:
        (grant,) = await list_grants(db_session, user_id=user)

    assert shapes(recorder.statements) == [
        "SELECT oauth_tokens",
        "SELECT oauth_grant_settings",
        "SELECT oauth_clients",
        "SAVEPOINT",
        *_SOURCES_READ,
        "RELEASE SAVEPOINT",
    ]
    assert (grant.client_id, grant.client_name, grant.state) == (client_id, "Desktop App", "active")
    assert grant.scopes == ["memory:read", "memory:write"]
    assert grant.last_issued_at == newest.issued_at
    assert grant.sources == [ClientSource(workspace_id=ws_a.id, source_ref=ref)]

    with StatementRecorder(db_session.bind) as recorder:
        sources = await own_oauth_client_sources(db_session, user_id=user, client_ids=[client_id])
    assert shapes(recorder.statements) == _SOURCES_READ
    assert sources == {client_id: grant.sources}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("pending", "expected"),
    [
        pytest.param([], False, id="nothing"),
        pytest.param([_code], True, id="code"),
        pytest.param([_device], True, id="approved-device-code"),
        pytest.param([lambda *a: _code(*a, minutes=-1)], False, id="expired-code"),
        pytest.param([lambda *a: _device(*a, minutes=-1)], False, id="expired-device-code"),
        pytest.param([lambda *a: _device(*a, approved=False)], False, id="undecided-device-code"),
    ],
)
async def test_the_statement_of_a_pending_approval(db_session, pending, expected):
    user = f"u-{uuid4().hex[:8]}"
    client_id = await _client(db_session)
    db_session.add_all([build(client_id, user) for build in pending])
    await db_session.flush()

    with StatementRecorder(db_session.bind) as recorder:
        assert await has_pending_approval(db_session, user, client_id) is expected

    assert shapes(recorder.statements) == ["SELECT oauth_authorization_codes"]


# --- rows of an additional host profile (#3414) ----------------------------


def _of_profile(row):
    """The same row, issued on the profile ``second``."""
    row.host_profile = "second"
    row.grant_id = uuid4()
    return row


@pytest.mark.asyncio
async def test_the_list_counts_the_rows_of_the_default_profile_only(db_session):
    user = f"u-{uuid4().hex[:8]}"
    both, elsewhere = [await _client(db_session, name) for name in ("Both", "Elsewhere")]
    own = _token(both, user, "memory:read", age_minutes=120)
    db_session.add_all(
        [
            own,
            _of_profile(_token(both, user, "memory:write", refresh=True, age_minutes=1)),
            _of_profile(_token(elsewhere, user, "memory:write", refresh=True)),
        ]
    )
    await db_session.flush()

    (grant,) = await list_grants(db_session, user_id=user)

    # Its own token expired; the one of the other profile changes nothing.
    assert (grant.client_id, grant.state, grant.scopes) == (both, "reconnect_required", [])
    assert grant.last_issued_at == own.issued_at
    assert await list_grants(db_session, user_id=user, client_id=elsewhere) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("build", [_code, _device])
async def test_an_approval_on_another_profile_is_not_pending(db_session, build):
    user = f"u-{uuid4().hex[:8]}"
    client_id = await _client(db_session)
    db_session.add(_of_profile(build(client_id, user)))
    await db_session.flush()
    assert await has_pending_approval(db_session, user, client_id) is False

    db_session.add(build(client_id, user))
    await db_session.flush()
    assert await has_pending_approval(db_session, user, client_id) is True


async def _rows_left(db, client_id: str) -> int:
    return sum(
        [
            await db.scalar(
                select(func.count()).select_from(model).where(model.client_id == client_id)
            )
            for model in (OAuth2AuthorizationCode, OAuth2DeviceCode, OAuth2Token)
        ]
    )


@pytest.mark.asyncio
async def test_a_disconnect_of_a_client_with_rows_of_another_profile(db_session):
    """Alone they name no grant here; beside a grant of the default profile they
    are deleted with it."""
    user = f"u-{uuid4().hex[:8]}"
    client_id = await _client(db_session)
    db_session.add_all(
        _of_profile(row)
        for row in (
            _token(client_id, user, "memory:read", refresh=True),
            _code(client_id, user),
            _device(client_id, user),
        )
    )
    await db_session.flush()

    with patch.object(db_session, "commit", new=db_session.flush):
        with pytest.raises(NotFoundException) as refused:
            await disconnect_oauth_grant(client_id, {"user_id": user}, db_session)
        assert refused.value.status_code == 404
        assert await _rows_left(db_session, client_id) == 3

        db_session.add(_token(client_id, user, "memory:read"))
        await db_session.flush()
        await disconnect_oauth_grant(client_id, {"user_id": user}, db_session)
    assert await _rows_left(db_session, client_id) == 0
