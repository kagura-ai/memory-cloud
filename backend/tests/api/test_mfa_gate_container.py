"""Multi-account sessions under ``REQUIRE_MFA_FOR_PASSWORD`` (#3162).

The middleware judges the active identity. Code that takes authority from
another account of the same browser session judges that account itself:

- ``POST /me/account/identity-links`` refuses a target that is not full
  (``AUTH-305``, no link row), the check alone tested with a container built
  directly, since the add-account refusal would otherwise stop the scenario
  first;
- ``GET /me/account/identity-links`` marks such an account
  (``signed_in_recently`` false, ``second_step_required`` true for one at the
  gate), and one failed read marks only that account;
- adding an account from a session whose active identity is not full answers
  ``add_account_failed`` (shown as the generic sign-in failure) for both
  providers and deletes nothing;
- the provider-link callback refuses when the pinned account is no longer
  full;
- the account list and switch work at the gate; logout with ``scope=current``
  promotes the other account. The limit that stays: an active account that
  must sign in again makes list and switch answer ``AUTH-313``, and
  ``logout?scope=current`` is the way out that keeps the other accounts.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from fastapi import BackgroundTasks
from sqlalchemy import select

from api.routes import auth as auth_routes
from api.routes import me_account
from auth import sign_in_policy
from auth.password import hash_password
from auth.session import SESSION_COOKIE_NAME, SessionManager
from auth.sign_in_policy import AccountState
from models.auth import IdentityLink, User, UserOAuthProvider
from tests.api.test_linked_provider_session import (  # noqa: F401  (fixtures)
    PROVIDERS,
    _callback,
    github_idp,
    google_idp,
    signed_in_path,
)
from tests.api.test_linked_provider_session import FakeRedis as CallbackRedis
from tests.api.test_session_mfa_gate import _answer, manager, stack  # noqa: F401
from tests.auth._mfa_policy import FakePolicyDb, set_policy
from tests.auth.test_session_container import FakeRedis
from tests.oauth_browser_helpers import bind_browser
from utils.datetime import utcnow
from utils.exceptions import IdentityLinkSignInRequiredError

FULL = AccountState(has_password=True, has_totp=True, role="user", has_passkey=False)
NO_FACTOR = AccountState(has_password=True, has_totp=False, role="user", has_passkey=False)


def _per_account(monkeypatch, states: dict[str, AccountState | Exception]) -> None:
    """The verdict reads ``states[user_id]`` (or raises it), without a database."""
    monkeypatch.setattr(sign_in_policy, "_policy_db", FakePolicyDb())

    async def _load(_db, user_id, _mode):
        found = states[user_id]
        if isinstance(found, Exception):
            raise found
        return found

    monkeypatch.setattr(sign_in_policy, "load_account_state", _load)


def _identity(user_id: str, email: str | None = None) -> dict[str, Any]:
    return {
        "sub": user_id,
        "user_id": user_id,
        "email": email or f"{user_id}@example.test",
        "role": "user",
    }


@pytest.fixture
def callback_manager(monkeypatch) -> MagicMock:
    """The OAuth callbacks' session manager, as ``test_linked_provider_session`` has it."""
    stub = MagicMock()
    stub._redis = CallbackRedis()
    stub._redis.store["oauth2_state:st1"] = "pending"
    bind_browser(stub._redis, "st1")
    stub.delete_user_sessions.return_value = 0
    stub.create_session.return_value = "sess-1"
    monkeypatch.setattr(auth_routes, "_session_manager", stub)
    return stub


@pytest.fixture
def sessions(monkeypatch) -> SessionManager:
    fake = FakeRedis()
    monkeypatch.setattr(
        SessionManager, "_get_or_create_redis_client", staticmethod(lambda _url: fake)
    )
    store = SessionManager(redis_url="redis://fake:6379")
    monkeypatch.setattr(auth_routes, "_session_manager", store)
    return store


def _req(sid: str) -> SimpleNamespace:
    return SimpleNamespace(
        cookies={SESSION_COOKIE_NAME: sid},
        headers={"user-agent": "pytest"},
        client=SimpleNamespace(host="198.51.100.4"),
    )


async def _users(db, *specs: dict[str, Any]) -> list[User]:
    users = []
    for spec in specs:
        user = User(
            user_id=uuid4().hex,
            email=f"{uuid4().hex}@example.org",
            password_hash=hash_password("pass"),
            auth_provider="password",
            **spec,
        )
        db.add(user)
        users.append(user)
    await db.commit()
    return users


def _container(sessions: SessionManager, caller: User, *others: tuple[User, str]) -> str:
    """A session holding ``caller`` (active, ``pwd+mfa``) and ``others``, all just proved."""
    sid = sessions.create_session(_identity(caller.user_id), proven_at=utcnow(), amr="pwd+mfa")
    for account, amr in others:
        sessions.add_account(sid, _identity(account.user_id), proven_at=utcnow(), amr=amr)  # type: ignore[arg-type]
    assert sessions.switch_account(sid, caller.user_id)
    return sid


async def _links(db, user_id: str) -> list[IdentityLink]:
    return list(await db.scalars(select(IdentityLink).where(IdentityLink.user_id == user_id)))


# --- POST /me/account/identity-links ---------------------------------------------------


async def _link(db, sessions: SessionManager, sid: str, target: str):
    return await me_account.link_identity(
        me_account.IdentityLinkTarget(user_id=target),
        _req(sid),  # type: ignore[arg-type]
        BackgroundTasks(),
        sessions.get_session(sid),
        db,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("target_state", ["enrol", "reauth", "unavailable", "gone"])
async def test_a_target_that_is_not_full_is_not_linked(
    db_session, monkeypatch, sessions, target_state
):
    set_policy(monkeypatch, "all")
    caller, target = await _users(
        db_session,
        {"totp_enabled": True, "totp_secret": "enc"},
        {"totp_enabled": target_state == "reauth", "totp_secret": "enc"},
    )
    sid = _container(sessions, caller, (target, "pwd"))
    if target_state == "unavailable":
        monkeypatch.setattr(
            sign_in_policy, "load_account_state", AsyncMock(side_effect=RuntimeError("db"))
        )
    if target_state == "gone":
        monkeypatch.setattr(sessions, "account_identity", lambda _sid, _uid: None)
    target_id, caller_id = target.user_id, caller.user_id

    with pytest.raises(IdentityLinkSignInRequiredError) as refused:
        await _link(db_session, sessions, sid, target_id)

    assert refused.value.error_code == "AUTH-305"
    await db_session.rollback()
    assert await _links(db_session, caller_id) == []
    assert await _links(db_session, target_id) == []


@pytest.mark.asyncio
async def test_a_full_target_is_linked(db_session, monkeypatch, sessions):
    set_policy(monkeypatch, "all")
    caller, target = await _users(
        db_session,
        {"totp_enabled": True, "totp_secret": "enc"},
        {"totp_enabled": True, "totp_secret": "enc"},
    )
    sid = _container(sessions, caller, (target, "pwd+mfa"))
    result = await _link(db_session, sessions, sid, target.user_id)
    assert result.status == "ok"


@pytest.mark.asyncio
async def test_with_the_mode_off_no_identity_is_read(db_session, monkeypatch, sessions):
    set_policy(monkeypatch, "off")
    caller, target = await _users(db_session, {}, {})
    sid = _container(sessions, caller, (target, "pwd"))
    read = MagicMock(side_effect=AssertionError("no read expected"))
    monkeypatch.setattr(sessions, "account_identity", read)
    assert (await _link(db_session, sessions, sid, target.user_id)).status == "ok"


# --- GET /me/account/identity-links --------------------------------------------------


@pytest.mark.asyncio
async def test_the_list_marks_an_account_held_at_the_gate(db_session, monkeypatch, sessions):
    set_policy(monkeypatch, "all")
    caller, held, fine = await _users(
        db_session,
        {"totp_enabled": True, "totp_secret": "enc"},
        {},
        {"totp_enabled": True, "totp_secret": "enc"},
    )
    sid = _container(sessions, caller, (held, "pwd"), (fine, "pwd+mfa"))
    body = await me_account.list_identity_links(
        _req(sid),  # type: ignore[arg-type]
        sessions.get_session(sid),
        db_session,
    )
    rows = {item.user_id: item for item in body.linkable}
    assert (rows[held.user_id].signed_in_recently, rows[held.user_id].second_step_required) == (
        False,
        True,
    )
    assert (rows[fine.user_id].signed_in_recently, rows[fine.user_id].second_step_required) == (
        True,
        False,
    )


@pytest.mark.asyncio
async def test_a_failed_read_marks_that_account_only_and_the_list_answers(
    db_session, monkeypatch, sessions
):
    set_policy(monkeypatch, "all")
    caller, broken, fine = await _users(
        db_session,
        {"totp_enabled": True, "totp_secret": "enc"},
        {"totp_enabled": True, "totp_secret": "enc"},
        {"totp_enabled": True, "totp_secret": "enc"},
    )
    sid = _container(sessions, caller, (broken, "pwd+mfa"), (fine, "pwd+mfa"))
    real = sign_in_policy.load_account_state
    broken_id = broken.user_id

    async def _load(db, user_id, mode):
        if user_id == broken_id:
            raise RuntimeError("db")
        return await real(db, user_id, mode)

    monkeypatch.setattr(sign_in_policy, "load_account_state", _load)
    body = await me_account.list_identity_links(
        _req(sid),  # type: ignore[arg-type]
        sessions.get_session(sid),
        db_session,
    )
    rows = {item.user_id: item for item in body.linkable}
    assert (rows[broken_id].signed_in_recently, rows[broken_id].second_step_required) == (
        False,
        False,
    )
    assert rows[fine.user_id].signed_in_recently is True
    assert body.signed_in_recently is True


@pytest.mark.asyncio
async def test_with_the_mode_off_the_list_is_unchanged(db_session, monkeypatch, sessions):
    set_policy(monkeypatch, "off")
    caller, other = await _users(db_session, {}, {})
    sid = _container(sessions, caller, (other, "pwd"))
    monkeypatch.setattr(
        sessions, "account_identity", MagicMock(side_effect=AssertionError("no read"))
    )
    body = await me_account.list_identity_links(
        _req(sid),  # type: ignore[arg-type]
        sessions.get_session(sid),
        db_session,
    )
    (row,) = body.linkable
    assert (row.signed_in_recently, row.second_step_required) == (True, False)


# --- adding an account ----------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(("provider", "sub", "idp"), PROVIDERS)
@pytest.mark.parametrize("held", [NO_FACTOR, RuntimeError("db")])
async def test_a_session_not_full_cannot_add_an_account(
    callback_manager,
    signed_in_path,  # noqa: F811
    request,
    monkeypatch,
    provider,
    sub,
    idp,
    held,
):
    request.getfixturevalue(idp)
    set_policy(monkeypatch, "all")
    _per_account(monkeypatch, {"u-active": held})
    active = {**_identity("u-active"), "amr": "pwd"}
    monkeypatch.setattr(
        auth_routes,
        "_take_add_account_intent",
        lambda _state, _req: auth_routes.AddAccountIntent("add", "sess-A", active),
    )

    refusals: list[tuple[str, str]] = []
    real_redirect = auth_routes._oauth_error_redirect

    def _spy(name: str, reason: str, **profile: str):
        refusals.append((name, reason))
        return real_redirect(name, reason, **profile)

    monkeypatch.setattr(auth_routes, "_oauth_error_redirect", _spy)

    response = await _callback(provider)

    # The refusal an unusable intent gets (the login page shows it as the
    # generic sign-in failure: the reason is not one it names).
    assert refusals == [(provider, "add_account_failed")]
    assert f"error=oauth_failed&provider={provider}" in response.headers["location"]
    # Nothing was deleted: the returning account's other sessions stay.
    callback_manager.delete_user_sessions.assert_not_called()
    callback_manager.add_account.assert_not_called()
    callback_manager.create_session.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(("provider", "sub", "idp"), PROVIDERS)
async def test_a_full_session_still_adds_an_account(
    callback_manager,
    signed_in_path,  # noqa: F811
    request,
    monkeypatch,
    provider,
    sub,
    idp,
):
    request.getfixturevalue(idp)
    set_policy(monkeypatch, "all")
    _per_account(monkeypatch, {"u-active": FULL})
    active = {**_identity("u-active"), "amr": "pwd+mfa"}
    monkeypatch.setattr(
        auth_routes,
        "_take_add_account_intent",
        lambda _state, _req: auth_routes.AddAccountIntent("add", "sess-A", active),
    )
    callback_manager.add_account.return_value = True

    response = await _callback(provider)

    assert "kagura_session=sess-A" in response.headers["set-cookie"]


# --- the provider-link callback --------------------------------------------------------


def _link_state(sessions: SessionManager, sid: str, user_id: str, state: str = "st-l") -> None:
    redis = sessions._redis
    redis.setex(f"oauth2_state_intent:{state}", 300, "link")
    redis.setex(f"oauth2_state_user:{state}", 300, user_id)
    redis.setex(f"oauth2_state_session:{state}", 300, sid)


async def _maybe_link(db, monkeypatch, sessions, sid: str, user_id: str):
    async def _db():
        yield db

    monkeypatch.setattr(auth_routes, "get_db", _db)
    _link_state(sessions, sid, user_id)
    return await auth_routes._maybe_link_redirect(
        state="st-l",
        request=_req(sid),  # type: ignore[arg-type]
        provider="google",
        idp_sub=uuid4().hex,
        idp_email="idp@example.test",
        ip_address=None,
        user_agent=None,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("pinned", ["enrol", "unavailable"])
async def test_the_link_callback_refuses_a_pinned_account_that_is_not_full(
    db_session, monkeypatch, sessions, pinned
):
    set_policy(monkeypatch, "all")
    (account,) = await _users(db_session, {})
    account_id = account.user_id
    sid = sessions.create_session(_identity(account_id), amr="pwd")
    if pinned == "unavailable":
        monkeypatch.setattr(
            sign_in_policy, "load_account_state", AsyncMock(side_effect=RuntimeError("db"))
        )

    response = await _maybe_link(db_session, monkeypatch, sessions, sid, account_id)

    assert "error=link_failed" in response.headers["location"]
    providers = await db_session.scalars(
        select(UserOAuthProvider).where(UserOAuthProvider.user_id == account_id)
    )
    assert list(providers) == []


@pytest.mark.asyncio
async def test_the_link_callback_attaches_for_a_full_pinned_account(
    db_session, monkeypatch, sessions
):
    set_policy(monkeypatch, "all")
    (account,) = await _users(db_session, {"totp_enabled": True, "totp_secret": "enc"})
    sid = sessions.create_session(_identity(account.user_id), amr="pwd+mfa")
    response = await _maybe_link(db_session, monkeypatch, sessions, sid, account.user_id)
    assert "linked=1" in response.headers["location"]


# --- list, switch and logout at the gate --------------------------------------------


def _client_session(stack, states: dict[str, Any], monkeypatch, *accounts: tuple[str, str]):  # noqa: F811
    client, store = stack
    set_policy(monkeypatch, "all")
    _per_account(monkeypatch, states)
    (first, first_amr), *rest = accounts
    sid = store.create_session(_identity(first), amr=first_amr)
    for user_id, amr in rest:
        store.add_account(sid, _identity(user_id), amr=amr)
    client.cookies.set(SESSION_COOKIE_NAME, sid)
    return client, store, sid


_OFF_LIST = "/api/v1/agents"


def test_list_and_switch_work_at_the_gate(monkeypatch, stack):  # noqa: F811
    client, store, sid = _client_session(
        stack,
        {"u-full": FULL, "u-held": NO_FACTOR},
        monkeypatch,
        ("u-full", "oauth"),
        ("u-held", "pwd"),
    )
    # Active: the held account.
    assert _answer(client.get(_OFF_LIST)) == (403, "AUTH-311")
    listed = client.get("/api/v1/auth/accounts")
    assert listed.status_code == 200
    assert {a["user_id"] for a in listed.json()["accounts"]} == {"u-full", "u-held"}
    # Switch to the full account, and back into the held one.
    assert (
        client.post("/api/v1/auth/accounts/switch", json={"user_id": "u-full"}).status_code == 200
    )
    assert _answer(client.get(_OFF_LIST))[1] not in ("AUTH-311", "AUTH-313", "AUTH-304")
    assert (
        client.post("/api/v1/auth/accounts/switch", json={"user_id": "u-held"}).status_code == 200
    )
    assert _answer(client.get(_OFF_LIST)) == (403, "AUTH-311")


def test_logout_current_promotes_the_other_account(monkeypatch, stack):  # noqa: F811
    client, store, sid = _client_session(
        stack,
        {"u-full": FULL, "u-held": NO_FACTOR},
        monkeypatch,
        ("u-full", "oauth"),
        ("u-held", "pwd"),
    )
    body = client.post("/api/v1/auth/logout?scope=current").json()
    assert body["session_ended"] is False and body["active_user_id"] == "u-full"
    assert _answer(client.get(_OFF_LIST))[1] not in ("AUTH-311", "AUTH-313", "AUTH-304")


def test_an_active_account_that_must_sign_in_again_locks_list_and_switch(monkeypatch, stack):  # noqa: F811
    """The limit that stays (4.8): ``logout?scope=current`` is the way out."""
    client, store, sid = _client_session(
        stack,
        {"u-full": FULL, "u-again": FULL},
        monkeypatch,
        ("u-full", "oauth"),
        ("u-again", "pwd"),
    )
    assert _answer(client.get("/api/v1/auth/accounts")) == (401, "AUTH-313")
    assert _answer(client.post("/api/v1/auth/accounts/switch", json={"user_id": "u-full"})) == (
        401,
        "AUTH-313",
    )
    body = client.post("/api/v1/auth/logout?scope=current").json()
    assert body["session_ended"] is False and body["active_user_id"] == "u-full"
    assert [a["user_id"] for a in store.list_accounts(sid)] == ["u-full"]
    assert client.get("/api/v1/auth/accounts").status_code == 200
