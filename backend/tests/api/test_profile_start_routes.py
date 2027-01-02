"""The two routes of a host profile start (#3401).

The tickets are real, over a fake Redis; the transaction, the session's
completion and what surrounds them are replaced. ``client`` sends the requests
through a fresh application with the router and the application's error
handlers, ``world`` calls the route functions.
"""

from __future__ import annotations

import ast
import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import fakeredis.aioredis
import pytest
from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.testclient import TestClient
from starlette.exceptions import HTTPException as StarletteHTTPException
from structlog.testing import capture_logs

from api.main import (
    http_exception_handler,
    memory_cloud_exception_handler,
    request_validation_exception_handler,
)
from api.routes import auth as auth_routes
from api.routes import profile_start as routes
from auth.session import SESSION_COOKIE_NAME
from auth.session_grant import SessionGrant
from db.base import get_db
from services import profile_start
from services.profile_start import PROFILE_START_COOKIE, StartedAccount, issue_start_ticket
from tests.api._profile_requests import DEFAULT_HOST, SECOND_HOST, profile_request, record_rows
from tests.api.test_session_mfa_gate import _SESSION_NAMES, _SESSION_READERS
from tests.auth._host_profiles import SECOND, THIRD, recording_store, use_access, use_profiles
from tests.auth._mfa_policy import set_password_login
from utils.exceptions import (
    HostProfileAccessRefusedError,
    HostProfileAccessUnavailableError,
    MemoryCloudException,
    ProfileStartTicketError,
    RateLimitError,
    RedisError,
    SignupSessionUnavailableError,
)
from utils.hashing import sha256_hex

VERSION = "2026-09"
PREFIX = "/api/v1/auth/profile-start"
IP = "203.0.113.7"
STARTED = StartedAccount(
    id=7, user_id="u-1", email="person@example.test", name="Person", role="user"
)
NO_TICKET = {
    "error": "AUTH-316",
    "message": "This confirmation is no longer valid. Sign in again.",
    "details": {},
}
OTHER_TERMS = {
    "error": "AUTH-317",
    "message": "The terms have changed since this page was loaded. Reload to see the current version.",
    "details": {},
}
TRY_AGAIN = {
    "error": "HTTP-503",
    "message": "Sign-in is temporarily unavailable. Please try again.",
    "details": {},
}
SIGN_IN_AGAIN = "Your account can be used here now. Sign in again."


class World(SimpleNamespace):
    """The routes and everything they call, sharing one log."""

    async def ticket(self, host_profile: str = "second", return_to: str | None = None) -> str:
        user: Any = SimpleNamespace(
            id=7,
            user_id="u-1",
            email="person@example.test",
            password_hash="hash",
            mfa_generation=None,
            totp_enabled=True,
            role="user",
            provider_auto_link_blocked_at=None,
        )
        return await issue_start_ticket(
            user,
            amr="pwd+mfa",
            method="password_totp",
            host_profile=host_profile,
            return_to=return_to,
        )

    async def stored(self) -> set[str]:
        return set(await self.redis.keys("*"))

    def records(self) -> list[tuple[str, str, str | None, bool]]:
        return record_rows(self.sink.rows)

    def sessions(self) -> set[str]:
        return set(self.recording.fake.scan_iter("session:*"))

    async def preview(self, value: str | None, host: bytes = SECOND_HOST) -> Any:
        return await routes.preview_start(_request(value, host))

    async def confirm(self, value: str | None, accepted_terms: str | None = VERSION) -> Any:
        body = routes.ProfileStartConfirmBody(accepted_terms=accepted_terms)
        return await routes.confirm_start(body, _request(value), self.db)


def _request(value: str | None, host: bytes = SECOND_HOST) -> Any:
    return profile_request(host, cookies={PROFILE_START_COOKIE: value} if value else None)


def _answer(error: MemoryCloudException) -> dict[str, Any]:
    return {"error": error.error_code, "message": error.message, "details": error.details}


@pytest.fixture
def world(monkeypatch, sign_in_sink) -> World:
    second = replace(SECOND, self_start=True, terms_version=VERSION)
    use_profiles(monkeypatch, second, replace(THIRD, self_start=True))
    set_password_login(monkeypatch, True)
    log: list[Any] = []
    manager, recording = recording_store(monkeypatch, 3600)
    monkeypatch.setattr(auth_routes, "_session_manager", manager)
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    monkeypatch.setattr(profile_start, "get_redis_client", lambda: redis)

    def logged(name: str, answer: Any) -> AsyncMock:
        async def call(*args: Any, **kwargs: Any) -> Any:
            log.append(name)
            return await answer(*args, **kwargs) if callable(answer) else answer

        return AsyncMock(side_effect=call)

    built = World(
        entry=second,
        log=log,
        manager=manager,
        recording=recording,
        redis=redis,
        sink=sign_in_sink,
        db=MagicMock(rollback=logged("rollback", None)),
        counter=AsyncMock(return_value=1),
        read=logged("read", profile_start.read_start_ticket),
        take=logged("take", profile_start.take_start_ticket),
        transaction=logged("transaction", STARTED),
        unchanged=logged("stamp", True),
        complete=logged("complete", True),
        notice=logged("notice", None),
        access=use_access(monkeypatch, default="allow"),
    )
    create_session = manager.create_session

    def create(*args: Any, **kwargs: Any) -> str:
        log.append("create_session")
        return create_session(*args, **kwargs)

    built.create = MagicMock(side_effect=create)
    monkeypatch.setattr(manager, "create_session", built.create)
    monkeypatch.setattr(routes, "increment_counter", built.counter)
    monkeypatch.setattr(routes, "read_start_ticket", built.read)
    monkeypatch.setattr(routes, "take_start_ticket", built.take)
    monkeypatch.setattr(routes, "confirm_profile_start", built.transaction)
    monkeypatch.setattr(routes, "account_stamp_unchanged", built.unchanged)
    monkeypatch.setattr(auth_routes, "_complete_password_sign_in", built.complete)
    monkeypatch.setattr(routes, "note_browser_sign_in", built.notice)
    return built


@pytest.fixture
def client(world) -> Any:
    """Send a request as a browser would; ``world.opened`` holds the database sessions."""
    application = FastAPI()
    application.include_router(routes.router, prefix="/api/v1")
    application.add_exception_handler(MemoryCloudException, memory_cloud_exception_handler)  # type: ignore[arg-type]
    application.add_exception_handler(StarletteHTTPException, http_exception_handler)  # type: ignore[arg-type]
    application.add_exception_handler(
        RequestValidationError,
        request_validation_exception_handler,  # type: ignore[arg-type]
    )
    world.opened = []

    async def database() -> Any:
        world.opened.append("session")
        yield world.db

    application.dependency_overrides[get_db] = database

    def send(
        method: str,
        path: str,
        *,
        value: str | None = None,
        host: bytes = SECOND_HOST,
        cookies: dict[str, str] | None = None,
        **kwargs: Any,
    ) -> Any:
        sent = {**(cookies or {}), **({PROFILE_START_COOKIE: value} if value else {})}
        headers = {"cookie": "; ".join(f"{k}={v}" for k, v in sent.items())} if sent else {}
        headers.update(kwargs.pop("headers", {}))
        browser = TestClient(
            application, base_url=f"http://{host.decode()}", raise_server_exceptions=False
        )
        return browser.request(method, f"{PREFIX}{path}", headers=headers, **kwargs)

    return send


# --- the preview ----------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("version", [VERSION, ""])
async def test_the_preview(monkeypatch, world, client, version) -> None:
    use_profiles(monkeypatch, replace(world.entry, terms_version=version))
    value = await world.ticket()
    stored = json.loads(await world.redis.get(f"profile_start:{sha256_hex(value)}"))

    answer = client("POST", "/preview", value=value)

    assert answer.status_code == 200
    assert answer.json() == {
        "terms_version": version or None,
        "expires_at": stored["expires_at"] + "Z",
    }
    assert "set-cookie" not in answer.headers
    world.read.assert_awaited_once_with(value)
    world.take.assert_not_awaited()
    assert world.opened == []
    assert world.access.calls == []
    assert len(await world.stored()) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["no cookie", "unknown", "another profile"])
async def test_the_preview_refuses(world, client, case) -> None:
    value = {
        "no cookie": None,
        "unknown": "A" * 43,
        "another profile": await world.ticket("third"),
    }[case]

    answer = client("POST", "/preview", value=value)

    assert (answer.status_code, answer.json()) == (400, NO_TICKET)
    assert len(await world.stored()) == 1


# --- the confirmation -----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_confirmation(world, client) -> None:
    value = await world.ticket()
    ticket = await profile_start.read_start_ticket(value)
    assert ticket is not None

    answer = client(
        "POST",
        "/confirm",
        value=value,
        json={"accepted_terms": VERSION},
        headers={"x-forwarded-for": IP, "user-agent": "a browser"},
    )

    assert (answer.status_code, answer.json()) == (
        200,
        {"redirect_url": "https://second.example.org/"},
    )
    session, ticket_cookie = answer.headers.get_list("set-cookie")
    assert session.startswith(f"{SESSION_COOKIE_NAME}=")
    sid = session.split(";", 1)[0].split("=", 1)[1]
    assert ticket_cookie.startswith('kagura_profile_start="";')
    assert "Max-Age=0" in ticket_cookie and f"Path={PREFIX}" in ticket_cookie
    assert "Domain" not in session + ticket_cookie
    assert world.log == [
        "read",
        "take",
        "transaction",
        "create_session",
        "stamp",
        "rollback",
        "complete",
        "notice",
    ]
    assert await world.stored() == set()

    transaction = world.transaction.await_args
    assert transaction.args == (world.db, ticket)
    request_ip = transaction.kwargs.pop("ip_address")
    assert request_ip == world.counter.await_args.args[0].removeprefix("profile_start_ip:")
    assert transaction.kwargs == {
        "host_profile": "second",
        "accepted_terms": VERSION,
        "user_agent": "a browser",
    }
    world.create.assert_called_once_with(
        {
            "sub": "u-1",
            "user_id": "u-1",
            "email": "person@example.test",
            "name": "Person",
            "picture": None,
            "role": "user",
        },
        proven_at=ticket.identity_proven_at,
        amr="pwd+mfa",
        host_profile="second",
        grant=SessionGrant("u-1", "second"),
    )
    assert world.unchanged.await_args.args == (world.db, "u-1", ticket.account_stamp)
    assert world.complete.await_args.args == ("u-1", "person@example.test", sid)
    assert world.complete.await_args.kwargs == {"host_profile": "second"}
    assert world.notice.await_args.kwargs == {"user_id": "u-1", "sign_in_method": "Password"}
    assert world.records() == [("sign_in_succeeded", "password_totp", None, True)]
    assert world.sessions() == {f"session:{sid}"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case", "accepted", "answered"),
    [
        ("no cookie", VERSION, (400, NO_TICKET)),
        ("unknown", VERSION, (400, NO_TICKET)),
        ("another profile", VERSION, (400, NO_TICKET)),
        ("terms", None, (409, OTHER_TERMS)),
        ("terms", "2026-08", (409, OTHER_TERMS)),
    ],
)
async def test_a_confirmation_refuses_before_the_ticket_is_taken(
    world, client, case, accepted, answered
) -> None:
    value = {
        "no cookie": None,
        "unknown": "A" * 43,
        "another profile": await world.ticket("third"),
        "terms": await world.ticket(),
    }[case]
    before = await world.stored()
    body = {} if accepted is None else {"accepted_terms": accepted}

    answer = client("POST", "/confirm", value=value, json=body)

    assert (answer.status_code, answer.json()) == answered
    assert "set-cookie" not in answer.headers
    world.take.assert_not_awaited()
    world.transaction.assert_not_awaited()
    assert await world.stored() == before
    assert world.records() == []
    assert world.sessions() == set()


@pytest.mark.asyncio
async def test_a_profile_without_terms_ignores_the_version(monkeypatch, world) -> None:
    use_profiles(monkeypatch, replace(world.entry, terms_version=""))

    answer = await world.confirm(await world.ticket(), "anything")

    assert answer.status_code == 200
    assert world.transaction.await_args.kwargs["accepted_terms"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kept", "target"),
    [
        (None, "https://second.example.org/"),
        ("/notes?a=%2B", "/notes?a=%2B"),
        ("https://second.example.org/notes", "https://second.example.org/notes"),
        # Kept while the profile had another base URL: judged again.
        ("https://earlier.example.org/notes", "https://second.example.org/"),
    ],
)
async def test_where_a_confirmation_sends_the_browser(world, kept, target) -> None:
    answer = await world.confirm(await world.ticket(return_to=kept))
    assert json.loads(answer.body) == {"redirect_url": target}


@pytest.mark.asyncio
async def test_a_ticket_taken_by_another_request(world) -> None:
    value = await world.ticket()
    world.take.side_effect = None
    world.take.return_value = None

    with pytest.raises(ProfileStartTicketError) as refused:
        await world.confirm(value)

    assert _answer(refused.value) == NO_TICKET
    world.transaction.assert_not_awaited()
    assert world.sessions() == set()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "answered", "records"),
    [
        (
            HostProfileAccessRefusedError(),
            (400, "AUTH-316"),
            [("sign_in_failed", "password_totp", "profile_not_allowed", True)],
        ),
        (ProfileStartTicketError(), (400, "AUTH-316"), []),
        (HostProfileAccessUnavailableError(), (503, "AUTH-304"), []),
    ],
    ids=["refused", "no longer valid", "unavailable"],
)
async def test_a_refused_decision_is_recorded(world, error, answered, records) -> None:
    value = await world.ticket()
    world.transaction.side_effect = error

    with pytest.raises(MemoryCloudException) as refused:
        await world.confirm(value)

    assert (refused.value.status_code, refused.value.error_code) == answered
    assert world.records() == records
    if records:
        assert world.sink.rows[0].user_id == "u-1"
    world.create.assert_not_called()
    assert await world.stored() == set()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", ["grant refused", "grant unavailable", "write", "stamp", "re-read", "swept", "sweep"]
)
async def test_a_session_that_cannot_be_kept(monkeypatch, world, case) -> None:
    value = await world.ticket()
    if case == "grant refused":
        use_access(monkeypatch, default="refuse")
    elif case == "grant unavailable":
        use_access(monkeypatch, default="unavailable")
    elif case == "write":
        world.create.side_effect = ConnectionError("down")
    elif case == "stamp":
        world.unchanged.side_effect = None
        world.unchanged.return_value = False
    elif case == "re-read":
        world.unchanged.side_effect = RuntimeError("database down")
    elif case == "sweep":
        world.complete.side_effect = TimeoutError()
    else:

        async def swept(_user: str, _email: str, session_id: str, **_kw: Any) -> bool:
            # The completion finds the session gone and deletes nothing itself.
            world.recording.fake.delete(f"session:{session_id}")
            return False

        world.complete.side_effect = swept

    with pytest.raises(SignupSessionUnavailableError) as failed:
        await world.confirm(value)

    assert (failed.value.status_code, _answer(failed.value)) == (
        503,
        {"error": "HTTP-503", "message": SIGN_IN_AGAIN, "details": {}},
    )
    assert world.sessions() == set()
    world.notice.assert_not_awaited()
    assert world.records() == (
        [("sign_in_failed", "password_totp", "profile_not_allowed", True)]
        if case == "grant refused"
        else []
    )
    if case in ("stamp", "re-read"):
        world.db.rollback.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/preview", "/confirm"])
@pytest.mark.parametrize("other", ["a ticket", "no ticket"])
async def test_two_cookies_of_the_name_are_no_ticket(world, client, path, other) -> None:
    """Which of them this browser was given cannot be told: neither is read or taken."""
    own = await world.ticket()
    second = await world.ticket() if other == "a ticket" else "x"
    before = await world.stored()

    for first, last in ((own, second), (second, own)):
        cookie = f"{PROFILE_START_COOKIE}={first}; a=b; {PROFILE_START_COOKIE}={last}"
        answer = client("POST", path, headers={"cookie": cookie}, json={"accepted_terms": VERSION})
        assert (answer.status_code, answer.json()) == (400, NO_TICKET)

    assert await world.stored() == before
    world.transaction.assert_not_awaited()
    assert world.sessions() == set()
    beside = {"a": "b", f"{PROFILE_START_COOKIE}_2": "x"}
    assert client("POST", "/preview", value=own, cookies=beside).status_code == 200


# --- before the ticket is read --------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["preview", "confirm"])
async def test_the_attempt_counter(world, route) -> None:
    value = await world.ticket()
    send = getattr(world, route)
    world.counter.return_value = 21

    with pytest.raises(RateLimitError) as limited:
        await send(value)

    assert (limited.value.status_code, limited.value.message) == (
        429,
        "Too many attempts. Please try again later.",
    )
    world.counter.assert_awaited_once_with(f"profile_start_ip:{IP}", ttl=900)
    world.read.assert_not_awaited()

    world.counter.return_value = 20
    await send(value)
    world.read.assert_awaited_once()

    world.counter.side_effect = RedisError("down")
    with capture_logs() as lines:
        await send(await world.ticket())
    assert [line for line in lines if line["log_level"] == "warning"] == [
        {
            "event": "profile_start_rate_limit_unavailable",
            "log_level": "warning",
            "error_type": "RedisError",
        }
    ]
    assert world.read.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("route", "broken"), [("preview", "read"), ("confirm", "read"), ("confirm", "take")]
)
async def test_the_ticket_store_is_down(world, route, broken) -> None:
    value = await world.ticket()
    getattr(world, broken).side_effect = ConnectionError("down")

    with capture_logs() as lines, pytest.raises(SignupSessionUnavailableError) as failed:
        await getattr(world, route)(value)

    assert (failed.value.status_code, _answer(failed.value)) == (503, TRY_AGAIN)
    assert lines == [
        {
            "event": "profile_start_ticket_unavailable",
            "log_level": "error",
            "error_type": "ConnectionError",
        }
    ]
    world.transaction.assert_not_awaited()
    assert world.sessions() == set()


@pytest.mark.asyncio
async def test_no_session_manager(monkeypatch, world) -> None:
    value = await world.ticket()
    monkeypatch.setattr(auth_routes, "_session_manager", None)

    with pytest.raises(SignupSessionUnavailableError) as failed:
        await world.confirm(value)

    assert (failed.value.status_code, _answer(failed.value)) == (503, TRY_AGAIN)
    world.read.assert_not_awaited()
    assert len(await world.stored()) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/preview", "/confirm"])
async def test_password_sign_in_switched_off(monkeypatch, world, client, path) -> None:
    value = await world.ticket()
    set_password_login(monkeypatch, False)

    answer = client("POST", path, value=value, json={"accepted_terms": VERSION})

    assert (answer.status_code, answer.json()["error"]) == (403, "AUTH-312")
    world.counter.assert_not_awaited()
    world.read.assert_not_awaited()
    world.take.assert_not_awaited()
    assert len(await world.stored()) == 1
    # The default profile keeps the answer of an unknown path.
    on_default = client("POST", path, value=value, host=DEFAULT_HOST, json={})
    assert (on_default.status_code, on_default.json()["error"]) == (404, "HTTP-404")


# --- the module -----------------------------------------------------------------------------


def test_the_module_raises_no_raw_exception() -> None:
    source = Path(routes.__file__).read_text(encoding="utf-8")
    assert "HTTPException" not in source


@pytest.mark.asyncio
async def test_what_the_new_lines_carry(world) -> None:
    """No line of a start names the account id, the ticket or the address."""
    issued: list[str] = []

    async def _once(**changed: Any) -> None:
        value = await world.ticket(changed.pop("on", "second"))
        issued.append(value)
        mocks = {name: getattr(world, name) for name in changed}
        kept = {name: mock.side_effect for name, mock in mocks.items()}
        for name, effect in changed.items():
            mocks[name].side_effect = effect
        try:
            await world.confirm(value)
        except MemoryCloudException:
            pass
        finally:
            for name, mock in mocks.items():
                mock.side_effect = kept[name]

    async def _false(*_args: Any, **_kwargs: Any) -> bool:
        return False

    with capture_logs() as lines:
        await _once()
        await _once(on="third")
        await _once(counter=RedisError("down"))
        await _once(read=ConnectionError("down"))
        await _once(transaction=HostProfileAccessRefusedError())
        await _once(transaction=ProfileStartTicketError())
        await _once(unchanged=_false)
        await _once(complete=_false)
        await _once(complete=TimeoutError())

    ours = [line for line in lines if line["event"].startswith("profile_start_")]
    assert {line["event"] for line in ours} == {
        "profile_start_signed_in",
        "profile_start_rate_limit_unavailable",
        "profile_start_ticket_unavailable",
        "profile_start_session_superseded",
        "profile_start_session_swept",
        "profile_start_session_failed",
    }
    unnamed = ["u-1", IP, *issued, *(sha256_hex(value) for value in issued)]
    for line in ours:
        assert "user_id" not in line
        assert not [value for value in unnamed if value in str(list(line.values()))], line


@pytest.mark.asyncio
@pytest.mark.parametrize("listed", [True, False], ids=["one enabled", "none"])
async def test_on_the_default_profile_the_routes_are_unknown(
    monkeypatch, world, client, listed
) -> None:
    value = await world.ticket()
    if not listed:
        use_profiles(monkeypatch)
    not_found = {"error": "HTTP-404", "message": "Not Found", "details": {}}
    for path, body in (
        ("/preview", None),
        ("/confirm", {"accepted_terms": VERSION}),
        ("/confirm", {}),
        ("/confirm", {"accepted_terms": 5}),
    ):
        answer = client("POST", path, value=value, host=DEFAULT_HOST, json=body)
        assert (answer.status_code, answer.json()) == (404, not_found), (path, body)

    malformed = client(
        "POST",
        "/confirm",
        value=value,
        host=DEFAULT_HOST,
        content=b"{not json",
        headers={"content-type": "application/json"},
    )
    assert malformed.status_code == 422
    for path in ("/preview", "/confirm"):
        assert client("GET", path, host=DEFAULT_HOST).status_code == 405
    world.counter.assert_not_awaited()
    world.read.assert_not_awaited()
    world.take.assert_not_awaited()
    assert world.opened == []


@pytest.mark.asyncio
async def test_the_routes_take_no_session(world, client) -> None:
    for route in routes.router.routes:
        dependant = route.dependant  # type: ignore[attr-defined]
        calls = {dependency.call.__name__ for dependency in dependant.dependencies}
        assert "require_additional_profile" in calls
        assert not calls & _SESSION_READERS
    named = {
        node.id if isinstance(node, ast.Name) else node.attr
        for node in ast.walk(ast.parse(Path(routes.__file__).read_text(encoding="utf-8")))
        if isinstance(node, ast.Name | ast.Attribute)
    }
    assert not named & (_SESSION_NAMES | _SESSION_READERS)

    sid = world.manager.create_session(
        {"sub": "u-2", "user_id": "u-2", "email": "other@example.test", "role": "user"},
        amr="pwd",
        host_profile="second",
        grant=SessionGrant("u-2", "second"),
    )
    for path in ("/preview", "/confirm"):
        answer = client(
            "POST", path, cookies={SESSION_COOKIE_NAME: sid}, json={"accepted_terms": VERSION}
        )
        assert (answer.status_code, answer.json()) == (400, NO_TICKET)
