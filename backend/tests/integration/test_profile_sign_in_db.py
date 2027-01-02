"""Host profile access at the sign-in routes, on PostgreSQL (#3389).

- An account created on a profile has its access row and its terms row in the
  commit that creates it.
- A refusal before the gates leaves every row as it was; one directly before
  the session write leaves what the sign-in wrote and opens nothing.
- An automatic link is not made for an account that may not use the profile.
- A refused passkey is not counted as used; a sign-in ends only sessions of its
  own profile.
- While a profile is listed the paths of the default host answer as before and
  only add the reads named here.

The harness is the one of ``test_sign_in_route_pins_db.py``: real routes,
session store and services, with the provider exchange and mail replaced.

Run on a private database only (``REQUIRE_TEST_DATABASE=1 TEST_DATABASE_URL=...``).
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import select, text

from api.routes import auth as auth_routes
from api.routes import passkeys as pk
from auth.host_profile_access import host_profile_access
from auth.roles import RoleManager
from config.settings import get_settings
from models.account_host_profile import AccountHostProfile
from models.auth import AuditLog, User, UserOAuthProvider, WebAuthnCredential
from models.terms import TermsAcceptance
from tests.api._profile_requests import (
    DEFAULT_HOST,
    SECOND_HOST,
    open_provider_surface,
    profile_request,
)
from tests.auth._host_profiles import LISTED, SECOND, use_access, use_profiles
from tests.integration import test_sign_in_route_pins_db as pins
from tests.integration.test_profile_workspace_db import _remove_account
from tests.integration.test_sign_in_route_pins_db import (  # noqa: F401
    World,
    _email_account,
    env,
    maker,
    someone,
    world,
)

pytestmark = [pytest.mark.asyncio(loop_scope="session"), pytest.mark.timeout(60)]

VERSION = "2026-09"
_OWN_ROWS = {
    "users": "user_id = :owner",
    "user_oauth_providers": "user_id = :owner",
    "terms_acceptances": "user_id = :owner",
    "workspace_members": "user_id = :owner",
    "audit_logs": "user_id = :owner AND action NOT LIKE 'sign_in_%'",
    "signup_allowlist": "true",
    "beta_invites": "true",
}


async def _rows(world: World, owner: str) -> dict[str, list[dict[str, Any]]]:  # noqa: F811
    """Every row a provider sign-in of ``owner`` could change."""
    found = {}
    async with world.maker() as db:
        for table, condition in _OWN_ROWS.items():
            statement = text(f"SELECT * FROM {table} WHERE {condition}")  # noqa: S608
            result = await db.execute(statement, {"owner": owner} if ":owner" in condition else {})
            found[table] = sorted((dict(row) for row in result.mappings()), key=repr)
    return found


def _changed(before: dict[str, Any], after: dict[str, Any]) -> set[str]:
    """``table`` for rows that came or went, ``table.column`` for a changed value."""
    changed: set[str] = set()
    for table, rows in after.items():
        if len(rows) != len(before[table]):
            changed.add(table)
            continue
        for old, new in zip(before[table], rows, strict=True):
            changed |= {f"{table}.{column}" for column in new if new[column] != old[column]}
    return changed


def _sessions(world: World) -> list[str]:  # noqa: F811
    return sorted(world.recording.fake.keys("session:*"))


def _refused(world: World, provider: str) -> None:  # noqa: F811
    """The last request ended on the refusal of the profile, without a session."""
    seen = world.seen[-1]
    assert seen.answer == (
        303,
        f"http://localhost:3000/login?error=profile_not_allowed&provider={provider}",
    )
    assert seen.session_cookie is False
    assert seen.records == [("sign_in_failed", provider, "profile_not_allowed", False)]


@pytest.mark.parametrize("provider", ["google", "github"])
async def test_an_account_created_on_a_profile_has_its_rows_in_one_commit(
    monkeypatch,
    world,  # noqa: F811
    provider,
) -> None:
    use_profiles(monkeypatch, replace(SECOND, self_signup=True, terms_version=VERSION))
    open_provider_surface(monkeypatch)
    monkeypatch.setattr(get_settings(), "allow_registration", True)
    monkeypatch.setattr(pins, "DEFAULT_HOST", SECOND_HOST)

    def _own_session() -> Any:
        return world.maker()

    monkeypatch.setattr("auth.host_profile_access._access_db", _own_session)
    fake = world.recording.fake
    fake.setex("oauth2_state_profile:st1", 360, "second")
    fake.setex("oauth2_accepted_terms:st1", 300, VERSION)
    sub = f"new-{uuid4().hex[:10]}"

    await world.callback(provider, sub, f"{sub}@example.test")

    seen = world.seen[-1]
    assert seen.session_cookie is True
    assert seen.records == [("sign_in_succeeded", provider, None, True)]
    async with world.maker() as db:
        # One transaction wrote all four: they carry the same xmin.
        writers = set()
        for table in (
            "users",
            "user_oauth_providers",
            "account_host_profiles",
            "terms_acceptances",
        ):
            found = await db.execute(
                text(f"SELECT xmin::text FROM {table} WHERE user_id = :sub"),  # noqa: S608
                {"sub": sub},
            )
            (writer,) = found.scalars().all()
            if table != "users":  # the sign-in updated the account row afterwards
                writers.add(writer)
        assert len(writers) == 1
        access = await db.scalar(
            select(AccountHostProfile).where(AccountHostProfile.user_id == sub)
        )
        assert access is not None
        assert (access.host_profile, access.state, access.started_via) == (
            "second",
            "active",
            "signup",
        )
        terms = await db.scalar(select(TermsAcceptance).where(TermsAcceptance.user_id == sub))
        assert terms is not None
        assert (terms.host_profile, terms.version, terms.source) == ("second", VERSION, "login")
    # The Google sign-in prepares the workspace of the profile.
    workspaces = (await _rows(world, sub))["workspace_members"]
    assert len(workspaces) == (1 if provider == "google" else 0)
    assert await host_profile_access(sub, "second") == "allow"
    assert await host_profile_access(sub, "default") == "refuse"
    await _remove_account(world.maker, sub)


@pytest.mark.parametrize("provider", ["google", "github"])
async def test_a_refused_owner_changes_no_row(monkeypatch, world, provider) -> None:  # noqa: F811
    use_profiles(monkeypatch, SECOND)
    monkeypatch.setattr(get_settings(), "terms_version", VERSION)
    account = await world.account("owner")
    sub = await world.link(account, provider)
    access = use_access(monkeypatch, default="refuse")
    before = await _rows(world, account.user_id)
    world.recording.fake.setex("oauth2_accepted_terms:st1", 300, VERSION)

    await world.callback(provider, sub, f"changed-{account.email}")

    _refused(world, provider)
    assert access.calls == [(account.user_id, "default")]
    assert await _rows(world, account.user_id) == before
    assert _sessions(world) == []


@pytest.mark.parametrize("provider", ["google", "github"])
async def test_a_late_refusal_at_a_callback_leaves_what_the_sign_in_wrote(
    monkeypatch,
    world,  # noqa: F811
    provider,
) -> None:
    use_profiles(monkeypatch, SECOND)
    monkeypatch.setattr(get_settings(), "terms_version", VERSION)
    account = await world.account("owner")
    sub = await world.link(account, provider)
    held = world.session(account, "<old sid>")
    access = use_access(monkeypatch, {(account.user_id, "default"): ["allow", "refuse"]})
    before = await _rows(world, account.user_id)
    world.recording.fake.setex("oauth2_accepted_terms:st1", 300, VERSION)

    await world.callback(provider, sub, account.email)

    _refused(world, provider)
    assert access.calls == [(account.user_id, "default")] * 2
    after = await _rows(world, account.user_id)
    changed = _changed(before, after)
    assert {"users.last_login_at", "user_oauth_providers.last_used_at"} <= changed
    # The acceptance (its row and its audit row); no workspace.
    assert {entry for entry in changed if "." not in entry} == {"terms_acceptances", "audit_logs"}
    assert [row["version"] for row in after["terms_acceptances"]] == [VERSION]
    assert after["workspace_members"] == []
    # No sweep: the session the account had is still the only one.
    assert _sessions(world) == [f"session:{held}"]


async def test_a_refused_automatic_link_writes_no_link(monkeypatch, world) -> None:  # noqa: F811
    """The sign-up gate has run by then: what it spent stays spent, as for every holder."""
    use_profiles(monkeypatch, SECOND)
    email, holder = await _email_account(world.maker)
    access = use_access(monkeypatch, {(holder, "default"): "refuse"}, default="allow")
    before = await _rows(world, holder)
    order: list[str] = []
    gate, ensure_user = auth_routes.check_signup_access, RoleManager.ensure_user

    async def _gate(**kwargs: Any) -> Any:
        order.append("gate")
        return await gate(**kwargs)

    async def _ensure_user(self: RoleManager, **kwargs: Any) -> Any:
        order.append("ensure_user")
        return await ensure_user(self, **kwargs)

    monkeypatch.setattr(auth_routes, "check_signup_access", _gate)
    monkeypatch.setattr(RoleManager, "ensure_user", _ensure_user)

    sub = f"g-{uuid4().hex[:10]}"
    await world.callback("google", sub, email)

    _refused(world, "google")
    assert access.calls == [(holder, "default")]
    assert access.sessions[0] is not None
    assert order == ["gate", "ensure_user"]
    assert await _rows(world, holder) == before
    async with world.maker() as db:
        assert not (await db.scalars(select(User.id).where(User.user_id == sub))).all()
        links = select(UserOAuthProvider.id).where(UserOAuthProvider.oauth_sub == sub)
        assert not (await db.scalars(links)).all()
        linked = select(AuditLog.id).where(
            AuditLog.user_id == holder, AuditLog.action == "oauth_provider_auto_linked"
        )
        assert not (await db.scalars(linked)).all()
    assert _sessions(world) == []


async def test_a_refused_passkey_does_not_advance_the_counter(monkeypatch, world) -> None:  # noqa: F811
    use_profiles(monkeypatch, SECOND)
    account = await world.account("owner")
    device = await world.passkey(account)
    access = use_access(monkeypatch, {(account.user_id, "default"): "refuse"})
    request = profile_request(DEFAULT_HOST)
    options = await world.request(pk.authenticate_options, request=request)
    binding = (await world.redis.keys("webauthn_browser:*"))[0].split(":", 1)[1]

    await world.request(
        pk.authenticate_verify,
        db=True,
        body=pk.SignIn(
            challenge=options["challenge"],
            credential=device.response(options["challenge"], pk._handle(account), count=2),
        ),
        request=profile_request(DEFAULT_HOST, cookies={pk._BROWSER_COOKIE: binding}),
        return_to=None,
    )

    seen = world.seen[-1]
    assert seen.answer[:3] == ("HostProfileAccessRefusedError", 403, "AUTH-315")
    assert seen.session_cookie is False
    assert seen.records == [("sign_in_failed", "passkey", "profile_not_allowed", True)]
    assert access.calls == [(account.user_id, "default")]
    async with world.maker() as db:
        count = select(WebAuthnCredential.sign_count).where(
            WebAuthnCredential.user_id == account.user_id
        )
        assert await db.scalar(count) == 1
    assert _sessions(world) == []


async def test_a_sign_in_ends_only_sessions_of_its_profile(monkeypatch, world) -> None:  # noqa: F811
    use_profiles(monkeypatch, SECOND)
    account = await world.account("owner", password_hash=pins.PASSWORD_HASH)
    use_access(monkeypatch, default="allow")
    on_default = world.session(account, "<default sid>")
    monkeypatch.setattr(pins, "DEFAULT_HOST", SECOND_HOST)
    monkeypatch.setattr(auth_routes, "_prepare_profile_workspace", AsyncMock())

    await world.password(account.email)
    first = world.sid
    await world.password(account.email)

    assert first and world.sid and first != world.sid
    # The second sign-in ended the first one of its profile and nothing else.
    assert _sessions(world) == sorted([f"session:{on_default}", f"session:{world.sid}"])
    assert world.manager.get_session(on_default, expected_profile="default") is not None
    assert world.manager.get_session(world.sid, expected_profile="second") is not None
    assert (await _rows(world, account.user_id))["workspace_members"] == []


# --- a profile is listed, none is enabled ----------------------------------------------------

#: A decision read on the transaction of the caller.
IN_THE_TRANSACTION = ["SAVEPOINT", "SELECT account_host_profiles", "RELEASE SAVEPOINT"]

#: What a listed profile adds to a path of ``pins.EXPECTED_DB``, in order.
LISTED_STATEMENTS = {
    # After the password check; the grant.
    "password": ["SELECT account_host_profiles", "SELECT account_host_profiles"],
    # The password step; the second step; the grant.
    "password, then a code": [
        "SELECT account_host_profiles",
        "SELECT account_host_profiles",
        "SELECT account_host_profiles",
    ],
    # Whom the identity reaches; before the gates; the grant.
    "google, linked account": [
        "SELECT users",
        "SELECT account_host_profiles",
        "SELECT account_host_profiles",
    ],
    # The grant, while the account's rows are locked.
    "passkey": IN_THE_TRANSACTION,
    # The password step; the second step; the grant, while the rows are locked.
    "password, then a passkey": [
        "SELECT account_host_profiles",
        "SELECT account_host_profiles",
        *IN_THE_TRANSACTION,
    ],
    # Whom the identity reaches; under the row lock of the link; the grant.
    "google, linked automatically": [
        "SELECT users",
        "SELECT users",
        *IN_THE_TRANSACTION,
        "SELECT account_host_profiles",
    ],
    # The callback: whom the identity reaches; before the mail is offered. The
    # confirmation: before the link is taken; under the row lock; the grant.
    "github, confirmed by mail": [
        "SELECT users",
        "SELECT users",
        "SELECT account_host_profiles",
        *IN_THE_TRANSACTION,
        *IN_THE_TRANSACTION,
        "SELECT account_host_profiles",
    ],
}
LISTED_COMMANDS: dict[str, list[tuple[str, str]]] = {
    "password": [],
    "password, then a code": [("get", "mfa_pending_profile:<token>")],
    "google, linked account": [("get", "oauth2_state_profile:st1")],
    "passkey": [],
    "password, then a passkey": [("get", "mfa_pending_profile:<token>")] * 2,
    "google, linked automatically": [("get", "oauth2_state_profile:st1")],
    "github, confirmed by mail": [("get", "oauth2_state_profile:st1")],
}


def _is_pinned_plus(recorded: list[Any], pinned: list[Any], added: list[Any]) -> bool:
    """Whether ``recorded`` is ``pinned`` with ``added`` put in, both in their order."""
    if len(recorded) != len(pinned) + len(added):
        return False
    reached = {0}  # how many entries of ``added`` the entries so far can account for
    for position, entry in enumerate(recorded):
        following = set()
        for used in reached:
            kept = position - used
            if used < len(added) and added[used] == entry:
                following.add(used + 1)
            if kept < len(pinned) and pinned[kept] == entry:
                following.add(used)
        reached = following
    return len(added) in reached


@pytest.mark.parametrize("name", LISTED_STATEMENTS)
async def test_a_listed_profile_adds_only_these_reads(monkeypatch, world, name) -> None:  # noqa: F811
    """The real decision, on the default host: every answer is today's."""
    use_profiles(monkeypatch, LISTED)
    monkeypatch.setattr("auth.host_profile_access._access_db", lambda: world.maker())

    await pins.PATHS[name](world)

    expected = pins.EXPECTED_DB[name]
    assert [seen[:3] for seen in world.seen] == [seen[:3] for seen in expected]
    statements = [shape for seen in world.seen for shape in seen.sql]
    pinned = [shape for seen in expected for shape in seen.sql]
    assert _is_pinned_plus(statements, pinned, LISTED_STATEMENTS[name]), statements
    commands = [command for seen in world.seen for command in seen.redis]
    pinned_commands = [command for seen in expected for command in seen.redis]
    assert _is_pinned_plus(commands, pinned_commands, LISTED_COMMANDS[name]), commands
    # Reads only, without a lock.
    on_the_rows = [sql for sql in world.statements if "account_host_profiles" in sql]
    assert len(on_the_rows) == LISTED_STATEMENTS[name].count("SELECT account_host_profiles")
    for sql in on_the_rows:
        assert sql.startswith("SELECT ") and " FOR " not in sql
