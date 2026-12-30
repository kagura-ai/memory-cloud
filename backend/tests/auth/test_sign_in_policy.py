"""The sign-in policy of #3162: account state, scope, verdict, plan.

The verdict rows are tested over seven sign-in method inputs: the four
recorded values, none (a session written before the method was recorded), an
unknown string and a value that is not a string. The last three read as
``pwd`` in every rule.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
import structlog
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from sqlalchemy import select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError

from auth import sign_in_policy
from auth.sign_in_policy import (
    ENROLMENT_ROUTES,
    AccountState,
    SignInPlan,
    applies,
    enrolment_route_allows,
    load_account_state,
    second_step_methods,
    session_verdict,
    sign_in_plan,
)
from auth.workspace_roles import WorkspaceRole
from models.auth import User, WebAuthnCredential, Workspace, WorkspaceMember
from tests.auth._mfa_policy import no_policy_db, patch_state, set_password_login, set_policy
from utils.datetime import utcnow
from utils.exceptions import (
    HostProfileAccessUnavailableError,
    MemoryCloudException,
    SignInAgainRequiredError,
)


def _state(**kw) -> AccountState:
    base = {"has_password": True, "has_totp": False, "role": "user", "has_passkey": False}
    base.update(kw)
    return AccountState(**base)


@pytest.mark.parametrize(
    ("totp", "passkey", "expected"),
    [
        (False, False, []),
        (True, False, ["totp"]),
        (False, True, ["passkey"]),
        (True, True, ["totp", "passkey"]),
    ],
)
def test_second_step_methods(totp, passkey, expected):
    assert second_step_methods(_state(has_totp=totp, has_passkey=passkey)) == expected


async def _account(db, **kw) -> User:
    user = User(user_id=uuid4().hex, email=f"{uuid4().hex}@example.org", **kw)
    db.add(user)
    await db.commit()
    return user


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


@pytest.mark.asyncio
async def test_load_account_state_reads_each_method(db_session):
    plain = await _account(db_session, password_hash="h", auth_provider="password")
    assert await load_account_state(db_session, plain.user_id, "off") == AccountState(
        has_password=True, has_totp=False, role="user", has_passkey=False
    )

    both = await _account(
        db_session,
        password_hash="h",
        totp_enabled=True,
        totp_secret="enc",
        role="admin",
        auth_provider="password",
    )
    db_session.add_all([_passkey(both.user_id), _passkey(both.user_id)])
    await db_session.commit()
    assert await load_account_state(db_session, both.user_id, "all") == AccountState(
        has_password=True, has_totp=True, role="admin", has_passkey=True
    )


@pytest.mark.asyncio
async def test_totp_counts_only_when_enabled_with_a_secret(db_session):
    """The condition of the password step: ``totp_enabled and totp_secret``."""
    half_set_up = await _account(db_session, totp_enabled=False, totp_secret="enc")
    no_secret = await _account(db_session, totp_enabled=True, totp_secret=None)
    for user in (half_set_up, no_secret):
        state = await load_account_state(db_session, user.user_id, "off")
        assert state is not None and state.has_totp is False
        assert state.has_password is False


@pytest.mark.asyncio
async def test_another_accounts_passkey_does_not_count(db_session):
    mine = await _account(db_session, password_hash="h")
    other = await _account(db_session)
    db_session.add(_passkey(other.user_id))
    await db_session.commit()
    state = await load_account_state(db_session, mine.user_id, "off")
    assert state is not None and state.has_passkey is False


@pytest.mark.asyncio
async def test_a_missing_account(db_session):
    assert await load_account_state(db_session, uuid4().hex, "admins") is None


# --- scope ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("mode", "kw", "expected"),
    [
        ("off", {}, False),
        ("off", {"role": "admin"}, False),
        ("all", {}, True),
        ("all", {"has_password": False}, False),
        ("admins", {}, False),
        ("admins", {"role": "admin"}, True),
        ("admins", {"manages_workspace": True}, True),
        ("admins", {"owns_workspace": True}, True),
        ("admins", {"role": "admin", "has_password": False}, False),
        ("admins", {"owns_workspace": True, "has_password": False}, False),
    ],
)
def test_scope_per_mode(monkeypatch, mode, kw, expected):
    set_policy(monkeypatch, mode)
    assert applies(mode, _state(**kw)) is expected


@pytest.mark.parametrize("admin_mode", ["off", "service"])
def test_admins_scope_outside_session_admin_mode_covers_workspaces_only(monkeypatch, admin_mode):
    set_policy(monkeypatch, "admins", admin_mode=admin_mode)
    assert applies("admins", _state(role="admin")) is False
    assert applies("admins", _state(role="admin"), "admin") is False
    assert applies("admins", _state(manages_workspace=True)) is True
    assert applies("admins", _state(owns_workspace=True)) is True


def test_admins_scope_follows_the_role_the_admin_surface_reads(monkeypatch):
    """Under ``admins`` the session's own role counts as well as ``users.role``."""
    set_policy(monkeypatch, "admins")
    assert applies("admins", _state(role="user"), "admin") is True
    assert applies("admins", _state(role="admin"), "user") is True
    assert applies("admins", _state(role="user"), "user") is False
    for not_a_role in (None, 1, ["admin"], {"admin": True}):
        assert applies("admins", _state(role="user"), not_a_role) is False


# --- the verdict -----------------------------------------------------------------

_MISSING = object()
AMR_INPUTS: list[Any] = ["pwd", "pwd+mfa", "passkey", "oauth", _MISSING, "totp", 42]
_FULL_AMR = {"pwd+mfa", "passkey", "oauth"}


def _identity(amr: Any, **kw: Any) -> dict[str, Any]:
    identity: dict[str, Any] = {"sub": "u-1", "user_id": "u-1", "email": "a@x.test", "role": "user"}
    if amr is not _MISSING:
        identity["amr"] = amr
    identity.update(kw)
    return identity


@pytest.mark.asyncio
@pytest.mark.parametrize("amr", AMR_INPUTS)
async def test_row_1_mode_off_is_full_with_no_session_and_no_statement(monkeypatch, amr):
    set_policy(monkeypatch, "off")
    no_policy_db(monkeypatch)
    read = AsyncMock(side_effect=AssertionError("no statement expected"))
    monkeypatch.setattr(sign_in_policy, "load_account_state", read)
    result = await session_verdict(_identity(amr))
    assert result.verdict == "full"
    assert result.state is None and result.in_scope is False
    read.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("amr", AMR_INPUTS)
async def test_row_2_account_gone_is_reauth(monkeypatch, amr):
    set_policy(monkeypatch, "all")
    patch_state(monkeypatch, None)
    assert (await session_verdict(_identity(amr))).verdict == "reauth"


@pytest.mark.asyncio
@pytest.mark.parametrize("amr", AMR_INPUTS)
@pytest.mark.parametrize(
    ("mode", "kw"),
    [
        ("all", {"has_password": False}),
        ("admins", {}),
        ("admins", {"has_totp": True}),
    ],
)
async def test_row_3_out_of_scope_is_full(monkeypatch, amr, mode, kw):
    set_policy(monkeypatch, mode)
    patch_state(monkeypatch, _state(**kw))
    result = await session_verdict(_identity(amr))
    assert result.verdict == "full"
    assert result.in_scope is False
    assert result.state == _state(**kw)


@pytest.mark.asyncio
@pytest.mark.parametrize("amr", AMR_INPUTS)
@pytest.mark.parametrize("mode", ["all", "admins"])
async def test_row_4_in_scope_without_a_factor_is_enrol_whatever_the_method(monkeypatch, amr, mode):
    set_policy(monkeypatch, mode)
    patch_state(monkeypatch, _state(role="admin" if mode == "admins" else "user"))
    result = await session_verdict(_identity(amr))
    assert result.verdict == "enrol"
    assert result.in_scope is True


@pytest.mark.asyncio
@pytest.mark.parametrize("amr", AMR_INPUTS)
@pytest.mark.parametrize("factor", [{"has_totp": True}, {"has_passkey": True}])
async def test_rows_5_and_6_in_scope_with_a_factor(monkeypatch, amr, factor):
    """Full for a session that passed a second step; reauth for the password alone.

    A session without a recorded method, or with an unknown or non-string
    value, reads as ``pwd``.
    """
    set_policy(monkeypatch, "all")
    patch_state(monkeypatch, _state(**factor))
    result = await session_verdict(_identity(amr))
    assert result.verdict == ("full" if amr in _FULL_AMR else "reauth")
    assert result.in_scope is True


@pytest.mark.asyncio
@pytest.mark.parametrize("amr", AMR_INPUTS)
@pytest.mark.parametrize(
    "error",
    [RuntimeError("boom"), PoolTimeoutError("pool"), OperationalError("SELECT", {}, Exception())],
)
async def test_row_7_a_failed_read_is_unavailable(monkeypatch, amr, error):
    set_policy(monkeypatch, "all")
    fake_db = patch_state(monkeypatch, error)
    result = await session_verdict(_identity(amr))
    assert result.verdict == "unavailable"
    assert result.state is None
    assert fake_db.opened == fake_db.closed == 1


@pytest.mark.asyncio
async def test_a_base_exception_is_not_swallowed(monkeypatch):
    set_policy(monkeypatch, "all")
    patch_state(monkeypatch, asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError):
        await session_verdict(_identity("pwd"))


@pytest.mark.asyncio
async def test_the_account_comes_from_user_id_or_sub_never_the_email(monkeypatch):
    set_policy(monkeypatch, "all")
    patch_state(monkeypatch, _state())
    read = sign_in_policy.load_account_state
    await session_verdict({"sub": "s-1", "email": "a@x.test", "amr": "pwd"})
    assert read.await_args.args[1:] == ("s-1", "all")
    await session_verdict({"user_id": "u-9", "sub": "s-9", "amr": "pwd"})
    assert read.await_args.args[1:] == ("u-9", "all")
    for nobody in ({"email": "a@x.test"}, {"user_id": 7}, None):
        assert (await session_verdict(nobody)).verdict == "reauth"


@pytest.mark.asyncio
async def test_the_own_session_is_opened_once_and_closed(monkeypatch):
    set_policy(monkeypatch, "all")
    fake_db = patch_state(monkeypatch, _state(has_totp=True))
    await session_verdict(_identity("pwd+mfa"))
    assert fake_db.opened == fake_db.closed == 1


# --- the session role under ``admins`` ----------------------------------------------


@pytest.mark.asyncio
async def test_session_role_puts_the_account_in_scope_under_admins(monkeypatch):
    set_policy(monkeypatch, "admins")
    admin_session = _identity("pwd", role="admin")

    patch_state(monkeypatch, _state(role="user"))
    assert (await session_verdict(admin_session)).verdict == "enrol"

    patch_state(monkeypatch, _state(role="user", has_totp=True))
    assert (await session_verdict(admin_session)).verdict == "reauth"

    patch_state(monkeypatch, _state(role="user", has_passkey=True))
    assert (await session_verdict(_identity("passkey", role="admin"))).verdict == "full"


@pytest.mark.asyncio
@pytest.mark.parametrize("admin_mode", ["off", "service"])
async def test_session_role_counts_only_in_session_admin_mode(monkeypatch, admin_mode):
    set_policy(monkeypatch, "admins", admin_mode=admin_mode)
    patch_state(monkeypatch, _state(role="user"))
    result = await session_verdict(_identity("pwd", role="admin"))
    assert result.verdict == "full" and result.in_scope is False


@pytest.mark.asyncio
@pytest.mark.parametrize("role", [None, 1, ["admin"], {"admin": True}])
async def test_a_non_string_session_role_counts_as_none(monkeypatch, role):
    set_policy(monkeypatch, "admins")
    patch_state(monkeypatch, _state(role="user"))
    result = await session_verdict(_identity("pwd", role=role))
    assert result.verdict == "full" and result.in_scope is False


# --- the allow-list -------------------------------------------------------------------


@pytest.mark.parametrize("amr", AMR_INPUTS)
def test_removing_the_password_at_the_gate_needs_a_session_not_opened_with_it_alone(amr):
    """A ``pwd`` session cannot take the account out of scope by removing the password."""
    allowed = enrolment_route_allows("DELETE", "/api/v1/me/password", _identity(amr))
    assert allowed is (amr in _FULL_AMR)


@pytest.mark.parametrize("amr", AMR_INPUTS)
def test_every_other_enrolment_route_admits_any_method(amr):
    for (method, path), allowed in ENROLMENT_ROUTES.items():
        if allowed is None:
            assert enrolment_route_allows(method, path, _identity(amr))


def test_the_match_is_exact():
    identity = _identity("pwd")
    assert not enrolment_route_allows("POST", "/api/v1/auth/me", identity)
    assert not enrolment_route_allows("GET", "/api/v1/auth/me/", identity)
    assert not enrolment_route_allows("GET", "/api/v1/auth/passkeys/", identity)
    assert not enrolment_route_allows("GET", "/api/v1/auth/me?x=1", identity)


# --- the sign-in plan -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("mode", "kw", "expected"),
    [
        ("off", {}, SignInPlan([])),
        ("off", {"has_passkey": True}, SignInPlan([])),
        ("off", {"has_totp": True}, SignInPlan(["totp"])),
        ("off", {"has_totp": True, "has_passkey": True}, SignInPlan(["totp", "passkey"])),
        ("all", {"has_totp": True}, SignInPlan(["totp"])),
        ("all", {"has_totp": True, "has_passkey": True}, SignInPlan(["totp", "passkey"])),
        ("all", {"has_passkey": True}, SignInPlan(["passkey"])),
        ("all", {}, SignInPlan([], enrolment_required=True)),
        ("admins", {"has_passkey": True}, SignInPlan([])),
        ("admins", {}, SignInPlan([])),
        ("admins", {"has_totp": True}, SignInPlan(["totp"])),
        ("admins", {"role": "admin", "has_passkey": True}, SignInPlan(["passkey"])),
        ("admins", {"owns_workspace": True}, SignInPlan([], enrolment_required=True)),
    ],
)
def test_the_plan_table(monkeypatch, mode, kw, expected):
    set_policy(monkeypatch, mode)
    assert sign_in_plan(mode, _state(**kw)) == expected


# --- with the database ---------------------------------------------------------------


async def _workspace(db, owner_user_id: str, *, deleted: bool = False) -> Workspace:
    workspace = Workspace(
        name=f"ws-{uuid4().hex[:8]}",
        owner_user_id=owner_user_id,
        deleted_at=utcnow() if deleted else None,
    )
    db.add(workspace)
    await db.flush()
    return workspace


async def _member(db, workspace: Workspace, user_id: str, role: WorkspaceRole) -> None:
    db.add(WorkspaceMember(workspace_id=workspace.id, user_id=user_id, role=role))
    await db.flush()


@pytest.mark.asyncio
async def test_the_admins_probes(db_session):
    """Owner and admin rows on a live workspace count; member, viewer, deleted do not."""
    other = uuid4().hex

    async def _probe(user: User) -> tuple[bool, bool]:
        await db_session.commit()
        found = await load_account_state(db_session, user.user_id, "admins")
        assert found is not None
        return found.manages_workspace, found.owns_workspace

    for role, expected in (
        (WorkspaceRole.OWNER, True),
        (WorkspaceRole.ADMIN, True),
        (WorkspaceRole.MEMBER, False),
        (WorkspaceRole.VIEWER, False),
    ):
        user = await _account(db_session, password_hash="h")
        await _member(db_session, await _workspace(db_session, other), user.user_id, role)
        assert await _probe(user) == (expected, False), role

    gone = await _account(db_session, password_hash="h")
    deleted = await _workspace(db_session, gone.user_id, deleted=True)
    await _member(db_session, deleted, gone.user_id, WorkspaceRole.OWNER)
    assert await _probe(gone) == (False, False)

    # ``owner_user_id`` is the source of truth even without an owner row.
    holder = await _account(db_session, password_hash="h")
    await _workspace(db_session, holder.user_id)
    assert await _probe(holder) == (False, True)

    # Other modes ask nothing about workspaces.
    found = await load_account_state(db_session, holder.user_id, "all")
    assert found is not None and (found.manages_workspace, found.owns_workspace) == (False, False)


@pytest.mark.asyncio
async def test_owning_a_workspace_of_a_host_profile_counts_for_admins(db_session):
    """#3383 leaves the scope as it is: a live workspace of either kind counts.
    The column is written directly; no code path makes such a workspace."""
    user = await _account(db_session, password_hash="h")
    workspace = await _workspace(db_session, user.user_id)
    workspace.host_profile_id = "second"
    await db_session.flush()
    await _member(db_session, workspace, user.user_id, WorkspaceRole.OWNER)
    await db_session.commit()

    state = await load_account_state(db_session, user.user_id, "admins")
    assert state is not None
    assert (state.manages_workspace, state.owns_workspace) == (True, True)
    assert applies("admins", state) is True


@pytest.mark.asyncio
async def test_a_failed_read_on_the_callers_session_leaves_it_usable(db_session, monkeypatch):
    """The read runs in a SAVEPOINT: the caller keeps its transaction and its lock."""
    set_policy(monkeypatch, "all")
    user = await _account(db_session, password_hash="h")
    locked = await db_session.scalar(
        select(User).where(User.user_id == user.user_id).with_for_update()
    )
    assert locked is not None

    async def _failing(db, user_id, mode):
        await db.execute(text("SELECT 1 / 0"))

    monkeypatch.setattr(sign_in_policy, "load_account_state", _failing)
    result = await session_verdict({"user_id": user.user_id, "amr": "pwd"}, db_session)
    assert result.verdict == "unavailable"

    # The caller's next statement on the same session still works.
    again = await db_session.scalar(select(User.user_id).where(User.user_id == user.user_id))
    assert again == user.user_id
    await db_session.rollback()


@pytest.mark.asyncio
async def test_the_verdict_on_a_passed_session_reads_the_real_rows(db_session, monkeypatch):
    set_policy(monkeypatch, "all")
    user = await _account(db_session, password_hash="h")
    identity = {"user_id": user.user_id, "amr": "pwd"}
    assert (await session_verdict(identity, db_session)).verdict == "enrol"
    db_session.add(_passkey(user.user_id))
    await db_session.commit()
    assert (await session_verdict(identity, db_session)).verdict == "reauth"
    assert (await session_verdict({**identity, "amr": "passkey"}, db_session)).verdict == "full"


@pytest.mark.asyncio
async def test_a_failed_provider_link_read_refuses_and_leaves_the_session_usable(
    db_session, monkeypatch
):
    """The provider-link read runs in a SAVEPOINT too, and a failure refuses the link."""
    import structlog

    from auth.sign_in_policy import provider_link_refusal

    set_policy(monkeypatch, "all")
    user = await _account(db_session, password_hash="h")
    locked = await db_session.scalar(
        select(User).where(User.user_id == user.user_id).with_for_update()
    )
    assert locked is not None

    async def _failing(db, user_id, mode):
        await db.execute(text("SELECT 1 / 0"))

    monkeypatch.setattr(sign_in_policy, "load_account_state", _failing)
    with structlog.testing.capture_logs() as logs:
        assert await provider_link_refusal(db_session, locked) == "policy_unavailable"
    assert [e["event"] for e in logs] == ["sign_in_policy_read_failed"]

    # The caller's next statement on the same session still works.
    again = await db_session.scalar(select(User.user_id).where(User.user_id == user.user_id))
    assert again == user.user_id
    await db_session.rollback()


# --- PASSWORD_LOGIN_ENABLED=false: rows 0a to 0c (PR 3) -------------------------------


@pytest.mark.parametrize("mode", ["off", "admins", "all"])
def test_the_mode_is_off_while_password_sign_in_is_off(monkeypatch, mode):
    set_policy(monkeypatch, mode)
    set_password_login(monkeypatch, False)
    assert sign_in_policy.enforcement_mode() == "off"
    set_password_login(monkeypatch, True)
    assert sign_in_policy.enforcement_mode() == mode


@pytest.mark.parametrize(
    ("switch", "signup", "expected"),
    [(True, True, True), (True, False, False), (False, True, False), (False, False, False)],
)
def test_email_signup_is_on_only_with_password_sign_in(monkeypatch, switch, signup, expected):
    import config.settings as config_settings

    monkeypatch.setattr(config_settings.get_settings(), "enable_email_signup", signup)
    set_password_login(monkeypatch, switch)
    assert sign_in_policy.email_signup_enabled() is expected


@pytest.mark.parametrize(
    ("mode", "switch", "expected"),
    [("off", True, False), ("all", True, True), ("off", False, True), ("admins", False, True)],
)
def test_a_verdict_is_needed_while_the_mode_is_on_or_the_switch_is_off(
    monkeypatch, mode, switch, expected
):
    set_policy(monkeypatch, mode)
    set_password_login(monkeypatch, switch)
    assert sign_in_policy.verdict_needed() is expected


def test_require_password_login_raises_auth_312_only_when_off(monkeypatch):
    from utils.exceptions import PasswordLoginDisabledError

    set_password_login(monkeypatch, True)
    sign_in_policy.require_password_login()
    set_password_login(monkeypatch, False)
    with pytest.raises(PasswordLoginDisabledError) as caught:
        sign_in_policy.require_password_login()
    assert caught.value.status_code == 403
    assert caught.value.error_code == "AUTH-312"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["off", "admins", "all"])
@pytest.mark.parametrize(
    ("amr", "expected"),
    [("pwd", "reauth"), ("pwd+mfa", "reauth"), ("passkey", "full"), ("oauth", "full")],
)
async def test_rows_0a_0b_a_recorded_method_needs_no_read(monkeypatch, mode, amr, expected):
    """Before the mode, whatever it is: password sessions end, others stay."""
    set_policy(monkeypatch, mode)
    set_password_login(monkeypatch, False)
    no_policy_db(monkeypatch)
    monkeypatch.setattr(
        sign_in_policy, "load_account_state", AsyncMock(side_effect=AssertionError("no read"))
    )
    result = await session_verdict(_identity(amr))
    assert result.verdict == expected
    assert result.in_scope is False


@pytest.mark.asyncio
@pytest.mark.parametrize("amr", [_MISSING, "totp", 42])
@pytest.mark.parametrize(
    ("state", "expected"),
    [
        (_state(), "reauth"),
        (_state(has_totp=True, has_passkey=True), "reauth"),
        (_state(has_password=False, has_passkey=True), "full"),
        (_state(has_password=False), "full"),
        (None, "reauth"),
    ],
)
async def test_row_0c_no_recorded_method_reads_whether_the_account_has_a_password(
    monkeypatch, amr, state, expected
):
    set_policy(monkeypatch, "all")
    set_password_login(monkeypatch, False)
    fake_db = patch_state(monkeypatch, state)
    result = await session_verdict(_identity(amr))
    assert result.verdict == expected
    assert fake_db.opened == fake_db.closed == 1
    # Read as for mode ``off``: no workspace probes.
    assert sign_in_policy.load_account_state.await_args.args[1:] == ("u-1", "off")


@pytest.mark.asyncio
async def test_row_0c_a_failed_read_is_unavailable(monkeypatch):
    set_policy(monkeypatch, "off")
    set_password_login(monkeypatch, False)
    patch_state(monkeypatch, RuntimeError("down"))
    assert (await session_verdict(_identity(_MISSING))).verdict == "unavailable"


@pytest.mark.asyncio
async def test_row_0c_without_an_account_id_is_reauth(monkeypatch):
    set_policy(monkeypatch, "off")
    set_password_login(monkeypatch, False)
    no_policy_db(monkeypatch)
    assert (await session_verdict({"email": "a@x.test"})).verdict == "reauth"
    assert (await session_verdict(None)).verdict == "reauth"


@pytest.mark.asyncio
async def test_row_0c_runs_in_a_savepoint_on_a_passed_session(monkeypatch, db_session):
    set_policy(monkeypatch, "off")
    set_password_login(monkeypatch, False)
    with_password = await _account(db_session, password_hash="h")
    without = await _account(db_session)
    for user, expected in ((with_password, "reauth"), (without, "full")):
        identity = {"user_id": user.user_id, "sub": user.user_id}
        assert (await session_verdict(identity, db_session)).verdict == expected
    # The caller's transaction stays usable.
    assert (await db_session.execute(text("SELECT 1"))).scalar() == 1


@pytest.mark.parametrize(
    ("switch", "message_part"),
    [(True, "second step"), (False, "Password sign-in is turned off")],
)
def test_the_reauth_refusal_says_why(monkeypatch, switch, message_part):
    set_password_login(monkeypatch, switch)
    request = SimpleNamespace(
        state=SimpleNamespace(mfa_gate="reauth"),
        url=SimpleNamespace(path="/api/v1/x"),
        method="GET",
    )
    with pytest.raises(SignInAgainRequiredError) as caught:
        sign_in_policy.refuse_gated_request(request)  # type: ignore[arg-type]
    assert message_part in caught.value.message
    assert caught.value.error_code == "AUTH-313"


# ------------------------------------- a session held for its host profile (#3390)


def _held(**request_state: Any) -> Any:
    return SimpleNamespace(
        state=SimpleNamespace(**request_state),
        url=SimpleNamespace(path="/api/v1/x"),
        method="GET",
    )


def test_a_profile_gate_unavailable_is_503_auth_304():
    with pytest.raises(HostProfileAccessUnavailableError) as caught:
        sign_in_policy.refuse_gated_request(_held(profile_gate="unavailable"))
    assert (caught.value.status_code, caught.value.error_code) == (503, "AUTH-304")
    assert caught.value.message == sign_in_policy.policy_unavailable_error().message


def test_a_profile_gate_refused_returns():
    with structlog.testing.capture_logs() as logs:
        sign_in_policy.refuse_gated_request(_held(profile_gate="refused"))
    assert logs == []


def test_the_profile_gate_is_read_before_the_policy_gate():
    with pytest.raises(HostProfileAccessUnavailableError):
        sign_in_policy.refuse_gated_request(_held(profile_gate="unavailable", mfa_gate="enrol"))
    sign_in_policy.refuse_gated_request(_held(profile_gate="refused", mfa_gate="enrol"))


@pytest.mark.parametrize("value", [None, "allow", "start", True, MagicMock()])
def test_any_other_profile_gate_value_changes_nothing(monkeypatch, value):
    set_password_login(monkeypatch, True)
    sign_in_policy.refuse_gated_request(_held(profile_gate=value))
    with pytest.raises(SignInAgainRequiredError) as caught:
        sign_in_policy.refuse_gated_request(_held(profile_gate=value, mfa_gate="reauth"))
    assert (caught.value.status_code, caught.value.error_code) == (401, "AUTH-313")


def test_a_mock_request_state_is_not_held():
    request = _held()
    request.state = MagicMock()
    sign_in_policy.refuse_gated_request(request)
    request.state.mfa_gate = "unavailable"
    with pytest.raises(MemoryCloudException) as caught:
        sign_in_policy.refuse_gated_request(request)
    assert not isinstance(caught.value, HostProfileAccessUnavailableError)
    assert caught.value.error_code == "AUTH-304"


def test_the_unavailable_refusal_is_logged_by_the_handler_only():
    from api.main import memory_cloud_exception_handler

    probe = FastAPI()
    probe.add_exception_handler(MemoryCloudException, memory_cloud_exception_handler)  # type: ignore[arg-type]

    @probe.get("/probe")
    async def _probe(request: Request) -> dict:
        request.state.profile_gate = "unavailable"
        sign_in_policy.refuse_gated_request(request)
        return {}

    client = TestClient(probe, raise_server_exceptions=False)
    with structlog.testing.capture_logs() as logs:
        response = client.get("/probe")
    assert (response.status_code, response.json()["error"]) == (503, "AUTH-304")
    assert [(e["event"], e["log_level"]) for e in logs] == [("exception_occurred", "error")]
