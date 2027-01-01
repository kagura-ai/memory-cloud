"""What ends the OAuth grants of an account covers every host profile (#3407).

A user's Disconnect of an app is the exception: it covers the default one
(#3424).

One account and one client hold a code, an approved device code and a live
token twice: with no host profile and no grant id, and with both. Each path
that ends grants is driven through its own entry point, on PostgreSQL.

Run on a private database only (``REQUIRE_TEST_DATABASE=1 TEST_DATABASE_URL=...``).
"""

from __future__ import annotations

import ast
import inspect
import textwrap
import uuid
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlparse

import pytest
from sqlalchemy import delete, select, update
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession

from api.routes import oauth as oauth_routes
from api.routes.me_oauth_grants import disconnect_oauth_grant
from auth.mcp_resource import profile_mcp_resource_identifier
from auth.password import hash_password
from cli import reset_password
from config.host_profiles import DEFAULT_PROFILE_ID
from models.auth import (
    OAuth2AuthorizationCode,
    OAuth2Client,
    OAuth2DeviceCode,
    OAuth2Token,
    OAuthGrantSetting,
    User,
    Workspace,
    WorkspaceMember,
)
from models.operation_history import OperationHistory
from services.account_erasure_service import AccountErasureService
from services.member_credentials_service import MemberCredentialsService
from services.oauth_grant_revocation import (
    DisconnectedGrant,
    grant_revocation_statements,
    revoke_client_grants,
    revoke_oauth_grants,
    revoke_oauth_grants_sync,
    revoke_user_client_grants,
)
from services.password_account_service import PasswordAccountService
from tests.auth._host_profiles import SECOND, use_profiles
from tests.auth._oauth_server_layer import USER_ID, OAuthRows, Seeded, client_id_of
from tests.integration._sign_in_pins import shapes
from tests.integration._slot_world import StatementRecorder
from tests.integration.test_account_erasure_integration import (  # noqa: F401 - a fixture
    patched_external_stores,
)
from tests.integration.test_oauth_unknown_row_pins_db import pg_rows  # noqa: F401 - a fixture
from utils.datetime import utcnow
from utils.exceptions import NotFoundException

pytestmark = pytest.mark.asyncio(loop_scope="session")

CLIENT = client_id_of("web")
OLD, NEW = "Old-Password-123!", "New-Password-456!"
OWNER = "oauth-rows-workspace-owner"

#: A code, an approved device code and a live token, per host profile.
Grants = dict[tuple[str, str], Seeded]


@pytest.fixture
def grants(pg_rows: OAuthRows, monkeypatch: pytest.MonkeyPatch) -> Grants:  # noqa: F811
    use_profiles(monkeypatch, SECOND)
    second = profile_mcp_resource_identifier("second")
    use_profiles(monkeypatch)
    seeded: Grants = {}
    for name, profile, resource in ((DEFAULT_PROFILE_ID, None, None), ("second", "second", second)):
        grant_id = uuid.uuid4() if profile else None
        seeded[name, "code"] = pg_rows.code(profile=profile, resource=resource, grant_id=grant_id)
        seeded[name, "device"] = pg_rows.device(
            client=CLIENT, profile=profile, approved=True, grant_id=grant_id
        )
        seeded[name, "token"] = pg_rows.token(profile=profile, resource=resource, grant_id=grant_id)
    return seeded


def _outcome(rows: OAuthRows, grants: Grants) -> dict[str, dict[str, str]]:
    """Per host profile, whether each row is ``live``, ``revoked`` or ``gone``."""
    found: dict[str, dict[str, str]] = {}
    for (profile, kind), seeded in grants.items():
        columns = rows.columns(seeded)
        if columns is None:
            state = "gone"
        elif kind != "token":
            state = "live"
        else:
            stamps = (
                columns["revoked"],
                columns["access_token_revoked_at"] is not None,
                columns["refresh_token_revoked_at"] is not None,
            )
            state = {(False,) * 3: "live", (True,) * 3: "revoked"}.get(stamps, repr(stamps))
        found.setdefault(profile, {})[kind] = state
    return found


def _both(**states: str) -> dict[str, dict[str, str]]:
    return {DEFAULT_PROFILE_ID: states, "second": states}


def _assert_alike_without_device_and_token(outcome: dict[str, dict[str, str]]) -> None:
    assert outcome[DEFAULT_PROFILE_ID] == outcome["second"]
    assert (outcome["second"]["device"], outcome["second"]["token"]) == ("gone", "gone")


async def _set_user(db: AsyncSession, **values: Any) -> None:
    await db.execute(update(User).where(User.user_id == USER_ID).values(**values))
    await db.commit()


def _link_token(url: str) -> str:
    return parse_qs(urlparse(url).query)["token"][0]


async def test_a_password_reset_revokes_the_grants_of_every_profile(
    db_session: AsyncSession,
    pg_rows: OAuthRows,  # noqa: F811
    grants: Grants,
) -> None:
    await _set_user(db_session, password_hash=hash_password(OLD), email_verified_at=utcnow())
    service = PasswordAccountService(db_session, email_service=AsyncMock())
    pending = await service.request_reset(email="user@example.test")
    assert pending is not None

    await service.complete_reset(raw_token=_link_token(pending.reset_url), new_password=NEW)

    assert _outcome(pg_rows, grants) == _both(code="gone", device="gone", token="revoked")


async def test_a_password_set_up_revokes_the_grants_of_every_profile(
    db_session: AsyncSession,
    pg_rows: OAuthRows,  # noqa: F811
    grants: Grants,
) -> None:
    await _set_user(db_session, password_hash=None, email_verified_at=utcnow())
    email = AsyncMock()
    email.send_password_setup = AsyncMock(return_value=True)
    service = PasswordAccountService(db_session, email_service=email)
    await service.request_setup(user_id=USER_ID)
    url = email.send_password_setup.await_args.kwargs["setup_url"]

    await service.complete_setup(raw_token=_link_token(url), new_password=NEW)

    assert _outcome(pg_rows, grants) == _both(code="gone", device="gone", token="revoked")


@pytest.mark.usefixtures("patched_external_stores")
async def test_an_erasure_deletes_the_grants_of_every_profile(
    db_session: AsyncSession,
    pg_rows: OAuthRows,  # noqa: F811
    grants: Grants,
) -> None:
    subject = await db_session.scalar(select(User).where(User.user_id == USER_ID))

    await AccountErasureService(db_session)._delete_postgres(subject)

    assert _outcome(pg_rows, grants) == _both(code="gone", device="gone", token="gone")


async def test_the_recovery_command_revokes_the_grants_of_every_profile(
    pg_rows: OAuthRows,  # noqa: F811
    grants: Grants,
) -> None:
    with pg_rows.factory() as db:
        revoke_oauth_grants_sync(db, USER_ID)
        db.commit()

    assert _outcome(pg_rows, grants) == _both(code="gone", device="gone", token="revoked")
    (call,) = _calls(ast.parse(Path(reset_password.__file__).read_text()), revoke_oauth_grants_sync)
    assert (len(call.args), call.keywords) == (2, [])


def _calls(tree: ast.AST, function: Callable[..., Any]) -> list[ast.Call]:
    return [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == function.__name__
    ]


async def test_deleting_a_client_removes_its_rows_of_every_profile(
    db_session: AsyncSession,
    pg_rows: OAuthRows,  # noqa: F811
    grants: Grants,
) -> None:
    """The rows of both profiles are treated alike."""
    await db_session.execute(
        update(OAuth2Client).where(OAuth2Client.client_id == CLIENT).values(owner_id=USER_ID)
    )
    await db_session.commit()
    request: Any = SimpleNamespace(state=SimpleNamespace(user={"user_id": USER_ID}))

    await oauth_routes.delete_oauth2_client(request, CLIENT, {"user_id": USER_ID})

    _assert_alike_without_device_and_token(_outcome(pg_rows, grants))


async def test_removing_a_member_ends_its_clients_tokens_of_every_profile(
    db_session: AsyncSession,
    pg_rows: OAuthRows,  # noqa: F811
    grants: Grants,
) -> None:
    workspace_id = uuid.uuid4()
    db_session.add(User(user_id=OWNER, email="owner@example.test"))
    await db_session.flush()
    db_session.add(Workspace(id=workspace_id, name="grants", owner_user_id=OWNER, plan_name="pro"))
    await db_session.flush()
    for user_id, role in ((OWNER, "owner"), (USER_ID, "member")):
        db_session.add(WorkspaceMember(workspace_id=workspace_id, user_id=user_id, role=role))
    await db_session.execute(
        update(OAuth2Client)
        .where(OAuth2Client.client_id == CLIENT)
        .values(owner_id=USER_ID, workspace_id=workspace_id)
    )
    await db_session.commit()
    try:
        await MemberCredentialsService(db_session).cleanup_member_credentials(
            workspace_id, USER_ID, actor_user_id=OWNER
        )
        await db_session.commit()

        _assert_alike_without_device_and_token(_outcome(pg_rows, grants))
    finally:
        await db_session.rollback()
        for statement in (
            delete(OperationHistory).where(OperationHistory.workspace_id == workspace_id),
            delete(Workspace).where(Workspace.id == workspace_id),
            delete(User).where(User.user_id == OWNER),
        ):
            await db_session.execute(statement)
        await db_session.commit()


async def test_a_client_revocation_covers_every_profile_and_a_disconnect_the_default_one(
    db_session: AsyncSession,
    pg_rows: OAuthRows,  # noqa: F811
    grants: Grants,
) -> None:
    await revoke_client_grants(db_session, CLIENT)
    await db_session.commit()
    assert _outcome(pg_rows, grants) == _both(code="gone", device="gone", token="revoked")

    await revoke_user_client_grants(db_session, USER_ID, CLIENT)
    await db_session.commit()
    assert _outcome(pg_rows, grants) == {
        DEFAULT_PROFILE_ID: {"code": "gone", "device": "gone", "token": "gone"},
        "second": {"code": "gone", "device": "gone", "token": "revoked"},
    }


def _rows_of(rows: OAuthRows, grants: Grants, profile: str) -> dict[str, dict[str, Any] | None]:
    """Every column of the seeded rows of one host profile."""
    return {
        kind: rows.columns(seeded) for (name, kind), seeded in grants.items() if name == profile
    }


async def test_a_disconnect_deletes_the_rows_of_the_default_profile_only(
    db_session: AsyncSession,
    pg_rows: OAuthRows,  # noqa: F811
    grants: Grants,
) -> None:
    before = _rows_of(pg_rows, grants, "second")
    assert None not in before.values()

    await revoke_user_client_grants(db_session, USER_ID, CLIENT)
    await db_session.commit()

    assert _rows_of(pg_rows, grants, DEFAULT_PROFILE_ID) == dict.fromkeys(before)
    assert _rows_of(pg_rows, grants, "second") == before


async def _add_settings_row(db: AsyncSession) -> None:
    """Commit a settings row of the pair; it goes with the client in the cleanup."""
    db.add(OAuthGrantSetting(user_id=USER_ID, client_id=CLIENT))
    await db.commit()


async def test_the_statements_of_a_disconnect(
    db_session: AsyncSession,
    pg_rows: OAuthRows,  # noqa: F811
) -> None:
    pg_rows.code()
    pg_rows.device(client=CLIENT, approved=True)
    pg_rows.token()
    await _add_settings_row(db_session)

    with StatementRecorder(db_session.bind) as recorder:
        ended = await revoke_user_client_grants(db_session, USER_ID, CLIENT)
    await db_session.commit()

    assert shapes(recorder.statements) == [
        "SELECT users FOR UPDATE",
        "DELETE oauth_authorization_codes",
        "DELETE oauth_device_codes",
        "DELETE oauth_tokens",
        "DELETE oauth_grant_settings",
    ]
    assert not any("RETURNING" in statement for statement in recorder.statements)
    assert ended == DisconnectedGrant(
        authorization_codes=1, device_codes=1, tokens=1, grant_settings=1
    )


async def test_each_delete_of_a_disconnect_names_the_default_profile(
    db_session: AsyncSession,
    pg_rows: OAuthRows,  # noqa: F811
) -> None:
    with StatementRecorder(db_session.bind) as recorder:
        await revoke_user_client_grants(db_session, USER_ID, CLIENT)
    await db_session.commit()

    condition = "host_profile_id IS NOT DISTINCT FROM NULL"
    named = [shape for shape, sql in _shaped(recorder) if condition in sql]
    assert named == [
        "DELETE oauth_authorization_codes",
        "DELETE oauth_device_codes",
        "DELETE oauth_tokens",
    ]
    unnamed = [shape for shape, sql in _shaped(recorder) if "host_profile" not in sql]
    assert unnamed == ["SELECT users FOR UPDATE", "DELETE oauth_grant_settings"]


def _shaped(recorder: StatementRecorder) -> list[tuple[str, str]]:
    return list(zip(shapes(recorder.statements), recorder.statements, strict=True))


async def test_a_connection_of_another_profile_still_refreshes_after_a_disconnect(
    db_session: AsyncSession,
    pg_rows: OAuthRows,  # noqa: F811
    grants: Grants,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await disconnect_oauth_grant(CLIENT, {"user_id": USER_ID}, db_session)

    # A client that moved to another profile is how one pair has rows on two.
    await db_session.execute(
        update(OAuth2Client).where(OAuth2Client.client_id == CLIENT).values(host_profile="second")
    )
    await db_session.commit()
    use_profiles(monkeypatch, SECOND)
    answer = pg_rows.refresh("second", grants["second", "token"].value, client=CLIENT)

    assert answer.status_code == 200


async def test_a_settings_row_alone_is_disconnected_without_the_rows_of_another_profile(
    db_session: AsyncSession,
    pg_rows: OAuthRows,  # noqa: F811
    grants: Grants,
) -> None:
    for (profile, _kind), seeded in grants.items():
        if profile == DEFAULT_PROFILE_ID:
            await db_session.execute(delete(seeded.model).where(seeded.model.id == seeded.id))
    await _add_settings_row(db_session)
    before = _rows_of(pg_rows, grants, "second")
    assert None not in before.values()

    await disconnect_oauth_grant(CLIENT, {"user_id": USER_ID}, db_session)

    settings = select(OAuthGrantSetting.client_id).where(OAuthGrantSetting.client_id == CLIENT)
    assert await db_session.scalar(settings) is None
    assert _rows_of(pg_rows, grants, "second") == before
    with pytest.raises(NotFoundException) as refused:
        await disconnect_oauth_grant(CLIENT, {"user_id": USER_ID}, db_session)
    assert refused.value.status_code == 404


async def test_the_revocation_statements_name_no_profile_and_no_grant_id() -> None:
    """Of what ends every grant of an account or a client; one grant is ended by its id."""
    for function in (
        grant_revocation_statements,
        revoke_oauth_grants,
        revoke_oauth_grants_sync,
        revoke_client_grants,
    ):
        source = inspect.getsource(function)
        assert "host_profile" not in source, function.__name__
        assert "grant_id" not in source, function.__name__

    dialect = postgresql.dialect()
    for statements in (
        grant_revocation_statements("u"),
        grant_revocation_statements("u", delete_tokens=True),
    ):
        compiled = [str(statement.compile(dialect=dialect)) for statement in statements]
        assert len(compiled) == 5
        for sql in compiled:
            assert "host_profile_id" not in sql
            assert "grant_id" not in sql

    cleanup = MemberCredentialsService.cleanup_member_credentials
    body = ast.parse(textwrap.dedent(inspect.getsource(cleanup)))
    named = {node.attr for node in ast.walk(body) if isinstance(node, ast.Attribute)}
    named |= {node.arg for node in ast.walk(body) if isinstance(node, ast.keyword) and node.arg}
    assert "access_token_revoked_at" in named
    assert not named & {"host_profile", "host_profile_id", "grant_id"}


async def test_the_three_row_models_have_both_columns() -> None:
    """What the seeds above rest on."""
    for model in (OAuth2AuthorizationCode, OAuth2DeviceCode, OAuth2Token):
        assert {"host_profile_id", "grant_id"} <= set(model.__table__.columns.keys())
