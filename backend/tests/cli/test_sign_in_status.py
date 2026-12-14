"""``python -m src.cli.sign_in_status``: who the sign-in policy covers (#3162).

Read-only. The report lists the accounts in scope of a mode (the running
one, or ``--mode`` as a preview) with their second steps, sign-in providers,
linked accounts, API keys and OAuth / MCP tokens; with password sign-in off
(or ``--password-login off``) the accounts whose only method is a password.
``--check`` exits 1 while an account in scope has no second step, or, with
password sign-in off, while a system admin has no other way in.
"""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from datetime import timedelta
from uuid import uuid4

import pytest
from sqlalchemy import func, select

import config.settings as config_settings
from cli import sign_in_status
from models.auth import (
    APIKey,
    IdentityLink,
    OAuth2Client,
    OAuth2Token,
    User,
    UserOAuthProvider,
    WebAuthnCredential,
    Workspace,
    WorkspaceMember,
)
from tests.auth._mfa_policy import set_password_login, set_policy, set_providers
from utils.datetime import utcnow


@pytest.fixture(autouse=True)
def _providers_configured(monkeypatch):
    """Both providers configured unless a test says otherwise."""
    set_providers(monkeypatch, "google", "github")


def _passkey(user_id: str) -> WebAuthnCredential:
    return WebAuthnCredential(
        user_id=user_id,
        credential_id=uuid4().bytes,
        public_key=b"k",
        sign_count=0,
        transports=[],
        aaguid="00000000-0000-0000-0000-000000000000",
        backup_eligible=False,
        backup_state=False,
        name="Passkey",
    )


async def _user(db, label: str, **kw) -> User:
    user = User(
        user_id=f"u-{label}-{uuid4().hex[:8]}", email=f"{label}-{uuid4().hex[:6]}@example.org", **kw
    )
    db.add(user)
    await db.flush()
    return user


async def _world(db) -> dict[str, User]:
    """Accounts covering each row of the report."""
    users = {
        "admin_plain": await _user(db, "admin-plain", password_hash="h", role="admin"),
        "admin_totp": await _user(
            db, "admin-totp", password_hash="h", role="admin", totp_enabled=True, totp_secret="e"
        ),
        "owner": await _user(db, "owner", password_hash="h"),
        "member_passkey": await _user(db, "member-pk", password_hash="h"),
        "oauth_only": await _user(db, "oauth-only"),
        "plain": await _user(db, "plain", password_hash="h"),
    }
    db.add(_passkey(users["member_passkey"].user_id))
    db.add(
        UserOAuthProvider(
            user_id=users["oauth_only"].user_id, provider="github", oauth_sub=uuid4().hex
        )
    )
    db.add(
        UserOAuthProvider(user_id=users["plain"].user_id, provider="google", oauth_sub=uuid4().hex)
    )
    workspace = Workspace(id=uuid.uuid4(), name="ws", owner_user_id=users["owner"].user_id)
    db.add(workspace)
    await db.flush()
    db.add(
        WorkspaceMember(
            workspace_id=workspace.id, user_id=users["member_passkey"].user_id, role="member"
        )
    )
    old = utcnow() - timedelta(days=30)
    db.add(
        APIKey(
            key_hash=uuid4().hex,
            key_prefix="kmc_x",
            name="old",
            user_id=users["admin_plain"].user_id,
            created_at=old,
        )
    )
    db.add(
        APIKey(
            key_hash=uuid4().hex,
            key_prefix="kmc_y",
            name="revoked",
            user_id=users["admin_plain"].user_id,
            revoked_at=utcnow(),
        )
    )
    group = uuid.uuid4()
    db.add(IdentityLink(group_id=group, user_id=users["admin_plain"].user_id))
    db.add(IdentityLink(group_id=group, user_id=users["oauth_only"].user_id))
    await db.flush()
    return users


def _by_id(rows) -> dict[str, sign_in_status.AccountRow]:
    return {row.user_id: row for row in rows}


@pytest.mark.asyncio
async def test_each_account_row_reads_what_the_report_shows(monkeypatch, db_session):
    set_policy(monkeypatch, "off")
    users = await _world(db_session)
    rows = _by_id(await sign_in_status.load_accounts(db_session))
    admin = rows[users["admin_plain"].user_id]
    assert admin.has_password and not admin.has_totp and admin.passkeys == 0
    assert admin.api_keys == 1 and admin.api_key_oldest is not None
    assert admin.linked_accounts == 1
    assert admin.system_admin and not admin.has_factor
    assert rows[users["admin_totp"].user_id].has_factor
    assert rows[users["owner"].user_id].owns_workspace
    member = rows[users["member_passkey"].user_id]
    assert member.passkeys == 1 and not member.manages_workspace
    assert rows[users["oauth_only"].user_id].providers == ("github",)
    assert rows[users["oauth_only"].user_id].linked_accounts == 1
    assert rows[users["plain"].user_id].usable_without_password


@pytest.mark.asyncio
async def test_unrevoked_oauth_tokens_are_counted_with_the_oldest(monkeypatch, db_session):
    user = await _user(db_session, "grants", password_hash="h")
    client = OAuth2Client(
        client_id=f"c-{uuid4().hex[:8]}",
        client_secret_hash="x" * 64,
        client_name="App",
        redirect_uris=["https://app.example/cb"],
        grant_types=["authorization_code"],
        response_types=["code"],
        scope="read",
        token_endpoint_auth_method="none",
    )
    db_session.add(client)
    await db_session.flush()
    old = utcnow() - timedelta(days=9)
    for revoked, issued in ((False, old), (False, utcnow()), (True, old - timedelta(days=1))):
        db_session.add(
            OAuth2Token(
                client_id=client.client_id,
                user_id=user.user_id,
                access_token=uuid4().hex,
                revoked=revoked,
                issued_at=issued,
            )
        )
    await db_session.flush()
    row = _by_id(await sign_in_status.load_accounts(db_session))[user.user_id]
    assert row.grants == 2
    assert row.grant_oldest is not None and row.grant_oldest.date() == old.date()


def _report(rows, mode="off", local_sign_in=True):
    return sign_in_status.build_report(
        rows,
        mode=mode,
        mode_is_preview=False,
        local_sign_in=local_sign_in,
        local_sign_in_is_preview=False,
    )


@pytest.mark.asyncio
async def test_scope_follows_the_mode(monkeypatch, db_session):
    set_policy(monkeypatch, "off")
    users = await _world(db_session)
    rows = await sign_in_status.load_accounts(db_session)
    mine = {u.user_id for u in users.values()}
    rows = [row for row in rows if row.user_id in mine]

    def in_scope(report):
        return {row.user_id for row in report.in_scope}

    assert in_scope(_report(rows, "off")) == set()
    assert in_scope(_report(rows, "admins")) == {
        users["admin_plain"].user_id,
        users["admin_totp"].user_id,
        users["owner"].user_id,
    }
    assert in_scope(_report(rows, "all")) == {
        users[k].user_id for k in ("admin_plain", "admin_totp", "owner", "member_passkey", "plain")
    }
    report = _report(rows, "admins")
    assert {row.user_id for row in report.in_scope_without_factor} == {
        users["admin_plain"].user_id,
        users["owner"].user_id,
    }
    assert report.exposed
    text = sign_in_status.render(report)
    assert "NO SECOND STEP" in text and "In scope under 'admins': 3 account(s), 2 without" in text
    assert "linked accounts: 1" in text and "active API keys: 1 (oldest" in text


@pytest.mark.asyncio
async def test_password_off_lists_password_only_accounts_admins_first(monkeypatch, db_session):
    set_policy(monkeypatch, "off")
    users = await _world(db_session)
    mine = {u.user_id for u in users.values()}
    rows = [r for r in await sign_in_status.load_accounts(db_session) if r.user_id in mine]
    report = _report(rows, "all", local_sign_in=False)
    only = [row.user_id for row in report.local_only]
    assert set(only) == {users[k].user_id for k in ("admin_plain", "admin_totp", "owner")}
    assert report.local_only[0].system_admin and report.local_only[1].system_admin
    assert len(report.admins_without_a_way_in) == 2
    # The mode governs password sign-in: no effect while it is off.
    assert not report.mode_applies
    assert report.exposed
    text = sign_in_status.render(report)
    assert "the requirement has no effect" in text
    assert "Password is the only sign-in method of 3 account(s)" in text


def _admin_row(**kw) -> sign_in_status.AccountRow:
    base = {
        "user_id": "u",
        "label": "a",
        "role": "admin",
        "has_password": True,
        "has_totp": True,
        "passkeys": 0,
        "providers": ("google",),
        "linked_accounts": 0,
        "api_keys": 0,
        "api_key_oldest": None,
        "grants": 0,
        "grant_oldest": None,
        "last_sign_in": None,
        "manages_workspace": False,
        "owns_workspace": False,
    }
    base.update(kw)
    return sign_in_status.AccountRow(**base)


def test_check_passes_when_nothing_is_exposed():
    row = _admin_row()
    assert not _report([row], "all").exposed
    assert not _report([row], "all", local_sign_in=False).exposed


def test_a_provider_not_configured_here_is_no_way_in(monkeypatch):
    """The login page offers a provider only with its client id set."""
    row = _admin_row(providers=("github",))
    set_providers(monkeypatch, "google")
    assert not row.usable_without_password
    report = _report([row], "off", local_sign_in=False)
    assert report.exposed and report.admins_without_a_way_in == [row]
    text = sign_in_status.render(report)
    assert "sign-in providers: github (not configured)" in text
    assert "without a passkey or provider" in sign_in_status._check_line(report)
    set_providers(monkeypatch, "google", "github")
    assert row.usable_without_password
    assert not _report([row], "off", local_sign_in=False).exposed


def test_an_admin_without_a_password_and_no_way_in_fails_the_check(monkeypatch):
    """An OAuth-only admin whose only provider is not configured cannot sign in."""
    set_providers(monkeypatch, "google")
    row = _admin_row(has_password=False, has_totp=False, providers=("github",))
    report = _report([row], "off", local_sign_in=False)
    assert report.local_only == []
    assert report.admins_without_a_way_in == [row]
    assert report.exposed
    assert "without a passkey or provider" in sign_in_status._check_line(report)
    text = sign_in_status.render(report)
    assert "1 system admin(s) have neither a passkey" in text
    assert "sign-in providers: github (not configured)" in text
    # Password sign-in on: the check is about the mode only.
    assert not _report([row], "off").exposed


def test_the_mode_reaches_the_report_as_one_of_the_modes():
    assert [sign_in_status._mode_name(m) for m in sign_in_status.MODES] == list(
        sign_in_status.MODES
    )
    with pytest.raises(ValueError):
        sign_in_status._mode_name("sometimes")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("argv", "setting", "switch", "expected_exit", "expected_text"),
    [
        (["--check"], "off", True, 0, "check: ok"),
        (["--check", "--mode", "all"], "off", True, 1, "check: FAILED"),
        (["--mode", "all"], "off", True, 0, "(preview, not the running setting)"),
        (["--check"], "all", True, 1, "without a second step"),
        (["--check", "--password-login", "off"], "off", True, 1, "without a passkey or provider"),
        (["--check"], "off", False, 1, "PASSWORD_LOGIN_ENABLED: false"),
    ],
)
async def test_run_exit_codes(
    monkeypatch, capsys, db_session, argv, setting, switch, expected_exit, expected_text
):
    set_policy(monkeypatch, setting)
    set_password_login(monkeypatch, switch)
    users = await _world(db_session)
    mine = {u.user_id for u in users.values()}
    real_load = sign_in_status.load_accounts

    async def _mine(db):
        return [row for row in await real_load(db) if row.user_id in mine]

    async def _db():
        yield db_session

    monkeypatch.setattr(sign_in_status, "load_accounts", _mine)
    monkeypatch.setattr(sign_in_status, "get_db", _db)
    monkeypatch.setattr(sign_in_status, "configure_logging", lambda level: None)
    # The rollback at the end would drop the fixture rows: keep them for the count below.
    monkeypatch.setattr(db_session, "rollback", _noop)
    before = await db_session.scalar(select(func.count()).select_from(User))
    code = await sign_in_status.run(sign_in_status.parse(argv))
    out = capsys.readouterr().out
    assert code == expected_exit, out
    assert expected_text in out
    assert await db_session.scalar(select(func.count()).select_from(User)) == before


async def _noop() -> None:
    return None


@pytest.mark.asyncio
async def test_a_failed_read_is_exit_1(monkeypatch, capsys):
    @asynccontextmanager
    async def _never():
        yield None

    async def _boom(db):
        raise RuntimeError("down")

    async def _db():
        yield object()

    monkeypatch.setattr(sign_in_status, "load_accounts", _boom)
    monkeypatch.setattr(sign_in_status, "get_db", _db)
    monkeypatch.setattr(sign_in_status, "configure_logging", lambda level: None)
    assert await sign_in_status.run(sign_in_status.parse(["--check"])) == 1
    assert "error: RuntimeError" in capsys.readouterr().err


def test_usage_errors_exit_2():
    with pytest.raises(SystemExit) as caught:
        sign_in_status.parse(["--mode", "All"])
    assert caught.value.code == 2


def test_the_command_reads_the_running_settings_by_default():
    settings = config_settings.get_settings()
    assert settings.require_mfa_for_password in sign_in_status.MODES
