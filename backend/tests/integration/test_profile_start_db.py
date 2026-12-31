"""An account starts using a host profile, on PostgreSQL (#3401).

The password sign-in that answers a start ticket, the preview and the
confirmation, with the real decision on real rows. The harness is the one of
``test_profile_start_pins_db.py``. ``EXPECTED`` and ``ASYNC_COMMANDS`` hold what
each request does as literals.

Run on a private database only (``REQUIRE_TEST_DATABASE=1 TEST_DATABASE_URL=...``).
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import datetime
from typing import Any
from unittest.mock import AsyncMock

import pyotp
import pytest
from sqlalchemy import text
from structlog.testing import capture_logs

from api.routes import auth as auth_routes
from api.routes import profile_start as routes
from services.profile_start import PROFILE_START_COOKIE, read_start_ticket
from tests.api._profile_requests import DEFAULT_HOST, SECOND_HOST, profile_request, raised
from tests.auth._host_profiles import SECOND, THIRD, use_profiles
from tests.integration.test_profile_sign_in_db import _changed, _rows, _sessions
from tests.integration.test_profile_start_pins_db import (  # noqa: F401
    StartWorld,
    _start_world_class,
    start_world,
)
from tests.integration.test_sign_in_route_pins_db import (  # noqa: F401
    PASSWORD_HASH,
    Seen,
    env,
    maker,
    someone,
    world,
)
from utils.exceptions import MemoryCloudException
from utils.hashing import sha256_hex

pytestmark = [pytest.mark.asyncio(loop_scope="session"), pytest.mark.timeout(60)]

VERSION = "2026-09"
THIRD_HOST = b"third.example.net"
STEP = (200, '{"success":true,"mfa_required":false,"profile_start_required":true}')
CONFIRMED = (200, '{"redirect_url":"https://second.example.org/"}')
NO_TICKET = (
    "ProfileStartTicketError",
    400,
    "AUTH-316",
    "This confirmation is no longer valid. Sign in again.",
)
OTHER_TERMS = (
    "ProfileStartTermsError",
    409,
    "AUTH-317",
    "The terms have changed since this page was loaded. Reload to see the current version.",
)
SIGN_IN_AGAIN = "Your account can be used here now. Sign in again."

#: What each request does (``Seen``): the sign-in steps, then the confirmation of a
#: one-step sign-in by an account with an open session on both profiles.
EXPECTED: dict[str, Seen] = {
    "one step": Seen(
        answer=STEP,
        session_cookie=False,
        records=[],
        redis=[("get", "login_attempts:user:<owner>"), ("delete", "login_attempts:user:<owner>")],
        sql=[
            "SELECT users",
            "SELECT users",
            "SELECT account_host_profiles",
            "SELECT users FOR SHARE",
        ],
    ),
    "password step": Seen(
        answer=("PasswordLoginStep", ["totp"]),
        session_cookie=False,
        records=[],
        redis=[
            ("get", "login_attempts:user:<owner>"),
            ("setex", "mfa_pending_profile:<token>"),
            ("setex", "mfa_pending:<token>"),
            ("setex", "mfa_pending_cred:<token>"),
        ],
        sql=[
            "SELECT users",
            "SELECT users",
            "SELECT account_host_profiles",
            "SELECT webauthn_credentials",
        ],
    ),
    "a code": Seen(
        answer=STEP,
        session_cookie=False,
        records=[],
        redis=[
            ("get", "mfa_pending:<token>"),
            ("get", "mfa_pending_profile:<token>"),
            ("incr", "login_attempts:user:<owner>"),
            ("expire", "login_attempts:user:<owner>"),
            ("get", "mfa_pending_cred:<token>"),
            ("delete", "mfa_pending_cred:<token>"),
            ("get", "mfa_pending_terms:<token>"),
            ("set", "mfa_totp_used:<owner>:<digest>"),
            ("delete", "mfa_pending:<token>"),
            ("delete", "login_attempts:user:<owner>"),
        ],
        sql=["SELECT account_host_profiles", "SELECT users", "SELECT users FOR SHARE"],
    ),
    "a recovery code": Seen(
        answer=STEP,
        session_cookie=False,
        records=[],
        redis=[
            ("get", "mfa_pending:<token>"),
            ("get", "mfa_pending_profile:<token>"),
            ("incr", "login_attempts:user:<owner>"),
            ("expire", "login_attempts:user:<owner>"),
            ("get", "mfa_pending_cred:<token>"),
            ("delete", "mfa_pending_cred:<token>"),
            ("get", "mfa_pending_terms:<token>"),
            ("delete", "mfa_pending:<token>"),
            ("delete", "login_attempts:user:<owner>"),
        ],
        sql=[
            "SELECT account_host_profiles",
            "SELECT users",
            "SELECT users FOR UPDATE",
            "UPDATE users",
            "SELECT users FOR SHARE",
            "SELECT users FOR UPDATE",
            "INSERT audit_logs",
            "UPDATE users",
        ],
    ),
    "confirmed, terms": Seen(
        answer=CONFIRMED,
        session_cookie=True,
        records=[("sign_in_succeeded", "password", None, True)],
        redis=[
            ("setex", "session:<new sid>"),
            ("sadd", "user_sessions:<owner>"),
            ("expire", "user_sessions:<owner>"),
            ("set", "signin_sweep_lock:<owner>"),
            ("get", "session:<new sid>"),
            ("watch", "signin_sweep_lock:<owner>"),
            ("get", "signin_sweep_lock:<owner>"),
            ("multi", ""),
            ("set", "signin_sweep_fence:<owner>"),
            ("smembers", "user_sessions:<owner>"),
            ("set", "session_index:since"),
            ("get", "session_index:since"),
            ("scan", "0"),
            ("get", "session:<older sid>"),
            ("get", "session:<default sid>"),
            ("watch", "signin_sweep_fence:<owner>"),
            ("get", "signin_sweep_fence:<owner>"),
            ("multi", ""),
            ("delete", "session:<older sid>"),
            ("srem", "user_sessions:<owner>"),
            ("get", "session:<new sid>"),
            ("watch", "signin_sweep_lock:<owner>"),
            ("get", "signin_sweep_lock:<owner>"),
            ("multi", ""),
            ("delete", "signin_sweep_lock:<owner>"),
        ],
        sql=[
            "SELECT users FOR UPDATE",
            "SAVEPOINT",
            "SELECT account_host_profiles",
            "RELEASE SAVEPOINT",
            "INSERT account_host_profiles",
            "INSERT audit_logs",
            "INSERT terms_acceptances",
            "SELECT account_host_profiles",
            "SELECT users FOR SHARE",
            "SELECT users",
            "UPDATE users",
            "SET",
            "SELECT users FOR NO KEY UPDATE",
            "UPDATE users",
            "INSERT user_known_devices",
        ],
    ),
    "confirmed, no terms": Seen(
        answer=CONFIRMED,
        session_cookie=True,
        records=[("sign_in_succeeded", "password", None, True)],
        redis=[
            ("setex", "session:<new sid>"),
            ("sadd", "user_sessions:<owner>"),
            ("expire", "user_sessions:<owner>"),
            ("set", "signin_sweep_lock:<owner>"),
            ("get", "session:<new sid>"),
            ("watch", "signin_sweep_lock:<owner>"),
            ("get", "signin_sweep_lock:<owner>"),
            ("multi", ""),
            ("set", "signin_sweep_fence:<owner>"),
            ("smembers", "user_sessions:<owner>"),
            ("set", "session_index:since"),
            ("get", "session_index:since"),
            ("scan", "0"),
            ("get", "session:<older sid>"),
            ("get", "session:<default sid>"),
            ("watch", "signin_sweep_fence:<owner>"),
            ("get", "signin_sweep_fence:<owner>"),
            ("multi", ""),
            ("delete", "session:<older sid>"),
            ("srem", "user_sessions:<owner>"),
            ("get", "session:<new sid>"),
            ("watch", "signin_sweep_lock:<owner>"),
            ("get", "signin_sweep_lock:<owner>"),
            ("multi", ""),
            ("delete", "signin_sweep_lock:<owner>"),
        ],
        sql=[
            "SELECT users FOR UPDATE",
            "SAVEPOINT",
            "SELECT account_host_profiles",
            "RELEASE SAVEPOINT",
            "INSERT account_host_profiles",
            "SELECT account_host_profiles",
            "SELECT users FOR SHARE",
            "SELECT users",
            "UPDATE users",
            "SET",
            "SELECT users FOR NO KEY UPDATE",
            "UPDATE users",
            "INSERT user_known_devices",
        ],
    ),
}

#: The commands of the asyncio Redis client per request.
ASYNC_COMMANDS: dict[str, list[tuple[str, str]]] = {
    "one step": [("set", "profile_start:<digest>")],
    "password step": [],
    "a code": [("set", "profile_start:<digest>")],
    "a recovery code": [("set", "profile_start:<digest>")],
    "confirmed, terms": [
        ("incrby", "profile_start_ip:203.0.113.7"),
        ("ttl", "profile_start_ip:203.0.113.7"),
        ("expire", "profile_start_ip:203.0.113.7"),
        ("get", "profile_start:<digest>"),
        ("getdel", "profile_start:<digest>"),
    ],
    "confirmed, no terms": [
        ("incrby", "profile_start_ip:203.0.113.7"),
        ("ttl", "profile_start_ip:203.0.113.7"),
        ("expire", "profile_start_ip:203.0.113.7"),
        ("get", "profile_start:<digest>"),
        ("getdel", "profile_start:<digest>"),
    ],
    "preview": [
        ("incrby", "profile_start_ip:203.0.113.7"),
        ("ttl", "profile_start_ip:203.0.113.7"),
        ("expire", "profile_start_ip:203.0.113.7"),
        ("get", "profile_start:<digest>"),
    ],
}


class Start:
    """The two profiles, one account and the requests of a start."""

    def __init__(self, world: StartWorld, account: Any) -> None:  # noqa: F811
        self.world = world
        self.account = account
        self.second = replace(SECOND, self_start=True, terms_version=VERSION)
        self.third = replace(THIRD, self_start=True)
        #: The cookies the last answer set.
        self.cookies: dict[str, str] = {}

    def configure(self, **second: Any) -> None:
        use_profiles(self.world.mp, replace(self.second, **second), self.third)

    async def sign_in(self, host: bytes = SECOND_HOST) -> str:
        """The ticket of a one-step sign-in."""
        await self.world.password_on(host, self.account.email)
        return self.ticket()

    def ticket(self) -> str:
        """The ticket the last request set, by its cookie."""
        assert self.world.seen[-1].answer == STEP
        return self.cookies[PROFILE_START_COOKIE]

    async def preview(self, value: str | None) -> Any:
        return await self.world.request_model(routes.preview_start, request=_request(value))

    async def confirm(self, value: str | None, accepted_terms: str | None = VERSION) -> Any:
        """The answer of a confirmation."""
        await self.world.request(
            routes.confirm_start,
            db=True,
            body=routes.ProfileStartConfirmBody(accepted_terms=accepted_terms),
            request=_request(value),
        )
        return self.world.seen[-1].answer

    async def confirm_beside(self, value: str) -> Any:
        """A confirmation on a database session of its own, beside others."""
        async with self.world.maker() as db:
            try:
                answer = await routes.confirm_start(
                    routes.ProfileStartConfirmBody(accepted_terms=VERSION), _request(value), db
                )
                await db.commit()
            except MemoryCloudException as exc:
                await db.rollback()
                return raised(exc)
        return (answer.status_code, bytes(answer.body).decode())

    async def rows(self) -> dict[str, list[dict[str, Any]]]:
        """Every row a start could write for the account."""
        found = await _rows(self.world, self.account.user_id)
        owner = {"owner": self.account.user_id}
        async with self.world.maker() as db:
            for table, condition in (
                ("account_host_profiles", "user_id = :owner"),
                ("user_known_devices", "user_id = :owner"),
                ("workspaces", "owner_user_id = :owner"),
            ):
                result = await db.execute(
                    text(f"SELECT * FROM {table} WHERE {condition}"),  # noqa: S608
                    owner,
                )
                found[table] = sorted((dict(row) for row in result.mappings()), key=repr)
        return found

    async def access(self) -> set[tuple[str, str, str]]:
        return {
            (row["host_profile"], row["started_via"], row["state"])
            for row in (await self.rows())["account_host_profiles"]
        }

    async def execute(self, statement: str, **values: Any) -> None:
        async with self.world.maker() as db:
            await db.execute(text(statement), {"owner": self.account.user_id, **values})
            await db.commit()

    async def stored(self) -> set[str]:
        """The ticket records."""
        return set(await self.world.redis.keys("profile_start:*"))


def _request(value: str | None) -> Any:
    return profile_request(SECOND_HOST, cookies={PROFILE_START_COOKIE: value} if value else None)


def _key(value: str) -> str:
    return f"profile_start:{sha256_hex(value)}"


@pytest.fixture
def make_start(monkeypatch, start_world) -> Any:  # noqa: F811
    """``Start`` for an account; the profiles, the decision and the cookies are set up."""
    monkeypatch.setattr("auth.host_profile_access._access_db", lambda: start_world.maker())
    monkeypatch.setattr(auth_routes, "_prepare_profile_workspace", AsyncMock())

    def _make(account: Any) -> Start:
        start = Start(start_world, account)
        start.configure()
        request = start_world.request

        async def _keep_cookies(route: Any, **kwargs: Any) -> Any:
            result = await request(route, **kwargs)
            headers = getattr(result, "headers", None)
            if headers is not None:
                pairs = (h.split(";", 1)[0] for h in headers.getlist("set-cookie"))
                start.cookies = dict(pair.split("=", 1) for pair in pairs)
            return result

        monkeypatch.setattr(start_world, "request", _keep_cookies)
        return start

    return _make


@pytest.fixture
def one_step(start_world, make_start) -> Any:  # noqa: F811
    """A coroutine function: ``Start`` of an account with a password only."""

    async def _one_step() -> Start:
        return make_start(await start_world.account("owner", password_hash=PASSWORD_HASH))

    return _one_step


#: The sweep reads the open sessions in the order of their random ids.
_READ_BY_THE_SCAN = [("get", "session:<older sid>"), ("get", "session:<default sid>")]


def _as_recorded(start: Start, name: str) -> None:
    """The last request did what the literals say."""
    seen = start.world.seen[-1]
    in_a_fixed_order = iter(_READ_BY_THE_SCAN)
    named = [next(in_a_fixed_order) if c in _READ_BY_THE_SCAN else c for c in seen.redis]
    assert seen._replace(redis=named) == EXPECTED[name]
    assert sorted(set(seen.redis)) == sorted(set(named))
    assert start.world.asynchronous()[-1] == ASYNC_COMMANDS[name]


# --- the sign-in ----------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["one step", "a code", "a recovery code"])
async def test_a_start_sign_in_writes_nothing_but_the_ticket(start_world, make_start, name) -> None:  # noqa: F811
    if name == "one step":
        account = await start_world.account("owner", password_hash=PASSWORD_HASH)
    else:
        account = await start_world.two_step_account()
    start = make_start(account)
    before = await start.rows()

    token = await start_world.password_on(SECOND_HOST, account.email, accepted_terms=VERSION)
    if name != "one step":
        _as_recorded(start, "password step")
        assert await start.stored() == set()
        assert await start.rows() == before
        code = account.codes[0] if name == "a recovery code" else pyotp.TOTP(account.secret).now()
        await start_world.code_on(SECOND_HOST, token, code)

    value = start.ticket()
    _as_recorded(start, name)
    assert await start.stored() == {_key(value)}
    assert _sessions(start_world) == []
    changed = _changed(before, await start.rows())
    # A recovery code is spent where it is used; nothing else is written.
    assert changed == (
        {"users.totp_recovery_hashes", "users.updated_at", "audit_logs"}
        if name == "a recovery code"
        else set()
    )


# --- the preview ----------------------------------------------------------------------------


async def test_the_preview_reads_only_the_ticket(one_step) -> None:
    start = await one_step()
    value = await start.sign_in()
    before = await start.rows()
    record = await start.world.redis.get(_key(value))

    for number in range(2):
        preview = await start.preview(value)
        assert preview.terms_version == VERSION
        name, body = start.world.seen[-1].answer
        assert name == "ProfileStartPreviewResponse"
        assert body["expires_at"].endswith("Z")
        assert start.world.seen[-1].sql == []
        assert start.world.seen[-1].redis == []
        # The counter's window is set by its first count only.
        assert start.world.asynchronous()[-1] == [
            command
            for command in ASYNC_COMMANDS["preview"]
            if number == 0 or command[0] != "expire"
        ]

    assert await start.rows() == before
    assert await start.world.redis.get(_key(value)) == record


# --- the confirmation -----------------------------------------------------------------------


@pytest.mark.parametrize("with_terms", [True, False], ids=["terms", "no terms"])
async def test_a_confirmed_start(one_step, with_terms) -> None:
    start = await one_step()
    if not with_terms:
        start.configure(terms_version="")
    world, owner = start.world, start.account.user_id  # noqa: F811
    on_default = world.session_on("default", start.account, "<default sid>")
    older = world.session_on("second", start.account, "<older sid>")
    value = await start.sign_in()
    ticket = await read_start_ticket(value)
    assert ticket is not None
    # The time of the proof is the sign-in's, not the confirmation's.
    proven = datetime(2026, 1, 2, 3, 4, 5)
    await world.redis.set(_key(value), replace(ticket, identity_proven_at=proven).to_json(), ex=600)
    before = await start.rows()

    assert await start.confirm(value, VERSION if with_terms else "ignored") == CONFIRMED

    _as_recorded(start, "confirmed, terms" if with_terms else "confirmed, no terms")
    after = await start.rows()
    assert await start.access() == {
        ("default", "implicit", "active"),
        ("second", "start", "active"),
    }
    assert [
        (row["version"], row["source"], row["host_profile"]) for row in after["terms_acceptances"]
    ] == ([(VERSION, "start", "second")] if with_terms else [])
    accepted = [row for row in after["audit_logs"] if row["action"] == "terms.accepted"]
    assert [
        (row["user_metadata"], str(row["ip_address"]), row["user_agent"]) for row in accepted
    ] == ([({"version": VERSION}, *_client())] if with_terms else [])
    assert before["users"][0]["last_login_at"] is None
    assert after["users"][0]["last_login_at"] is not None
    assert after["workspace_members"] == after["workspaces"] == []
    assert await start.stored() == set()

    # One session on the profile; the one of the default profile is kept.
    assert world.sid is not None
    assert _sessions(world) == sorted([f"session:{on_default}", f"session:{world.sid}"])
    assert older not in "".join(_sessions(world))
    assert world.manager.get_session(world.sid, expected_profile="second") is not None
    assert world.manager.get_session(world.sid, expected_profile="default") is None
    stored = json.loads(world.recording.fake.get(f"session:{world.sid}"))
    assert stored["accounts"] == {
        owner: {
            "sub": owner,
            "user_id": owner,
            "email": start.account.email,
            "name": "owner",
            "picture": None,
            "role": "user",
            "amr": "pwd",
        }
    }
    assert stored["proven_at"] == {owner: proven.isoformat()}


def _client() -> tuple[str, str]:
    """The address and the user agent of a request of this file."""
    request = _request(None)
    return auth_routes._login_client_ip(request), request.headers.get("user-agent")


async def test_an_account_with_rows_of_another_profile(one_step) -> None:
    start = await one_step()
    await start.execute(
        "INSERT INTO account_host_profiles (user_id, host_profile, state, started_via) "
        "VALUES (:owner, 'third', 'active', 'signup')"
    )

    assert await start.confirm(await start.sign_in()) == CONFIRMED

    assert await start.access() == {
        ("third", "signup", "active"),
        ("second", "start", "active"),
    }
    await start.world.password_on(DEFAULT_HOST, start.account.email)
    assert start.world.seen[-1].answer[:3] == ("HostProfileAccessRefusedError", 403, "AUTH-315")


async def _ended(start: Start) -> None:
    await start.execute(
        "INSERT INTO account_host_profiles (user_id, host_profile, state, started_via, ended_at) "
        "VALUES (:owner, 'second', 'ended', 'operator', now())"
    )


async def _switched_off(start: Start) -> None:
    start.configure(self_start=False)


async def _role(start: Start) -> None:
    await start.execute("UPDATE users SET role = 'admin' WHERE user_id = :owner")


async def _password(start: Start) -> None:
    await start.execute("UPDATE users SET password_hash = 'another' WHERE user_id = :owner")


async def _deleted(start: Start) -> None:
    await start.execute("DELETE FROM users WHERE user_id = :owner")


async def _failed_read(start: Start) -> None:
    async def _read(db: Any, _user_id: str) -> Any:
        await db.execute(text("SELECT 1 FROM no_such_table"))

    start.world.mp.setattr("auth.host_profile_access._account_rows", _read)


_REFUSED = [("sign_in_failed", "password", "profile_not_allowed", True)]


@pytest.mark.parametrize(
    ("change", "answer", "records", "reason"),
    [
        (_role, NO_TICKET, [], "account_changed"),
        (_password, NO_TICKET, [], "account_changed"),
        (_deleted, NO_TICKET, [], "account_gone"),
        (_ended, NO_TICKET, _REFUSED, "not_allowed"),
        (_switched_off, NO_TICKET, _REFUSED, "not_allowed"),
        (_failed_read, ("HostProfileAccessUnavailableError", 503, "AUTH-304"), [], None),
    ],
    ids=["role", "password", "account deleted", "ended row", "self_start off", "failed read"],
)
async def test_a_confirmation_refused_after_the_take(
    one_step, change, answer, records, reason
) -> None:
    start = await one_step()
    value = await start.sign_in()
    await change(start)
    before = await start.rows()

    with capture_logs() as lines:
        answered = await start.confirm(value)

    assert answered[: len(answer)] == answer
    refused = [line["reason"] for line in lines if line["event"] == "profile_start_refused"]
    assert refused == ([reason] if reason else [])
    assert start.world.seen[-1].records == records
    assert start.world.seen[-1].session_cookie is False
    assert await start.rows() == before
    assert _sessions(start.world) == []
    # The ticket is spent, whatever the reason.
    assert await start.stored() == set()
    assert await start.confirm(value) == NO_TICKET


@pytest.mark.parametrize("case", ["no cookie", "never issued", "malformed", "expired", "third"])
async def test_a_confirmation_without_a_ticket_of_the_profile(one_step, case) -> None:
    start = await one_step()
    value: str | None = await start.sign_in(THIRD_HOST if case == "third" else SECOND_HOST)
    issued = _key(str(value))
    if case == "no cookie":
        value = None
    elif case == "never issued":
        value = "A" * 43
    elif case == "malformed":
        value = "x*y"
    elif case == "expired":
        await start.world.redis.delete(issued)
    before = await start.rows()

    assert await start.confirm(value) == NO_TICKET

    assert start.world.seen[-1].records == []
    assert start.world.seen[-1].sql == []
    assert await start.rows() == before
    assert _sessions(start.world) == []
    # A ticket of another profile, or of another browser, is kept.
    assert await start.stored() == (set() if case == "expired" else {issued})


async def test_a_wrong_terms_version_keeps_the_ticket(one_step) -> None:
    start = await one_step()
    value = await start.sign_in()
    before = await start.rows()

    for accepted in (None, "2026-08"):
        assert await start.confirm(value, accepted) == OTHER_TERMS
        assert start.world.seen[-1].records == []
        assert await start.rows() == before
        assert _sessions(start.world) == []
        assert await start.stored() == {_key(value)}

    assert await start.confirm(value) == CONFIRMED


async def test_a_ticket_used_before(one_step) -> None:
    start = await one_step()
    value = await start.sign_in()
    assert await start.confirm(value) == CONFIRMED
    before, sessions = await start.rows(), _sessions(start.world)

    assert await start.confirm(value) == NO_TICKET

    assert start.world.seen[-1].records == []
    assert await start.rows() == before
    assert _sessions(start.world) == sessions


async def _assert_one_start(start: Start) -> None:
    rows = await start.rows()
    assert await start.access() == {
        ("default", "implicit", "active"),
        ("second", "start", "active"),
    }
    assert len(rows["terms_acceptances"]) == 1
    assert [row["action"] for row in rows["audit_logs"]].count("terms.accepted") == 1
    assert len(_sessions(start.world)) == 1
    assert [row.action for row in start.world.sink.rows].count("sign_in_succeeded") == 1
    assert await start.stored() == set()


async def test_two_confirmations_of_one_ticket(one_step) -> None:
    start = await one_step()
    value = await start.sign_in()

    answers = await asyncio.gather(start.confirm_beside(value), start.confirm_beside(value))

    assert sorted(answers, key=repr) == sorted([CONFIRMED, NO_TICKET], key=repr)
    await _assert_one_start(start)


async def test_two_tickets_of_one_account(one_step) -> None:
    start = await one_step()
    values = [await start.sign_in(), await start.sign_in()]
    assert await start.stored() == {_key(value) for value in values}

    with capture_logs() as lines:
        async with start.world.maker() as held:
            await held.execute(
                text("SELECT 1 FROM users WHERE user_id = :owner FOR UPDATE"),
                {"owner": start.account.user_id},
            )
            both = [asyncio.create_task(start.confirm_beside(value)) for value in values]
            await _until_waiting(start.world, 2)
            await held.rollback()
        answers = await asyncio.gather(*both)

    assert sorted(answers, key=repr) == sorted([CONFIRMED, NO_TICKET], key=repr)
    refused = [line["reason"] for line in lines if line["event"] == "profile_start_refused"]
    assert refused == ["already_started"]
    await _assert_one_start(start)


async def _until_waiting(world: StartWorld, count: int) -> None:  # noqa: F811
    """Until ``count`` sessions of this database wait for a lock."""
    waiting = text(
        "SELECT count(*) FROM pg_stat_activity "
        "WHERE datname = current_database() AND wait_event_type = 'Lock'"
    )
    for _ in range(200):
        async with world.maker() as db:
            if await db.scalar(waiting) == count:
                return
        await asyncio.sleep(0.05)
    raise AssertionError(f"{count} sessions never waited")


async def test_a_start_whose_session_cannot_be_opened(monkeypatch, one_step) -> None:
    start = await one_step()
    value = await start.sign_in()
    with monkeypatch.context() as down:
        down.setattr(
            routes, "_write_started_session", AsyncMock(side_effect=ConnectionError("down"))
        )
        answered = await start.confirm(value)

    assert answered == ("SignupSessionUnavailableError", 503, "HTTP-503", SIGN_IN_AGAIN)
    assert start.world.seen[-1].records == []
    # The start stands; only the session is missing.
    assert await start.access() == {
        ("default", "implicit", "active"),
        ("second", "start", "active"),
    }
    assert len((await start.rows())["terms_acceptances"]) == 1
    assert _sessions(start.world) == []
    assert await start.stored() == set()

    # The next sign-in is an ordinary one.
    await start.world.password_on(SECOND_HOST, start.account.email)
    seen = start.world.seen[-1]
    assert seen.session_cookie is True
    assert "profile_start_required" not in seen.answer[1]
    assert seen.records == [("sign_in_succeeded", "password", None, True)]
    assert await start.stored() == set()


async def test_after_a_start_both_profiles_are_open(one_step) -> None:
    start = await one_step()
    assert await start.confirm(await start.sign_in()) == CONFIRMED
    rows = await start.access()

    for host in (DEFAULT_HOST, SECOND_HOST):
        await start.world.password_on(host, start.account.email)
        assert start.world.seen[-1].session_cookie is True
        assert start.world.seen[-1].records == [("sign_in_succeeded", "password", None, True)]
        assert PROFILE_START_COOKIE not in start.cookies

    assert await start.stored() == set()
    assert await start.access() == rows
    # One session on each profile.
    assert len(_sessions(start.world)) == 2
