"""What the identity, account list, sign-out and provider routes do with no host profile (#3402).

Written before the route scope of a session on an additional host profile
reached these routes and the REST credential dependencies, and not edited
since: the answers, the Redis commands of the session store, what is left of
the session record, and what the three REST dependencies make of a Bearer
credential. Every expected value is a literal.

``run_case`` and ``run_dependency`` do not touch the profile table, so a test
of another state can run the same cases and compare with ``EXPECTED`` and
``EXPECTED_DEPENDENCIES``.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from typing import Any, NamedTuple
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
import structlog
from fastapi import HTTPException
from fastapi.testclient import TestClient
from starlette.requests import Request

import api.main as api_main
from api.routes import auth as auth_routes
from auth import dependencies
from auth.api_keys import APIKeyManager, VerifiedKey
from auth.session import SESSION_COOKIE_NAME, SessionManager
from config.settings import get_settings
from tests.api._profile_requests import in_index_order
from tests.api.test_session_mfa_gate import (
    AGED_TTL,
    GATED,
    OTHER,
    RENEWAL_TTL,
    RecordingRedis,
    manager,  # noqa: F401
    stack,  # noqa: F401
)
from tests.auth._host_profiles import no_access_read, recording_store
from tests.auth._mfa_policy import set_policy, set_providers

ME = "/api/v1/auth/me"
LIST = "/api/v1/auth/accounts"
LOGOUT = "/api/v1/auth/logout"
PROVIDERS = "/api/v1/auth/providers"


# --- the cookies -------------------------------------------------------------------------


Store = tuple[SessionManager, RecordingRedis]


def _one_account(store: Store) -> str:
    return store[0].create_session(GATED, amr="pwd")


def _two_accounts(store: Store) -> str:
    sid = store[0].create_session(OTHER, amr="oauth")
    assert store[0].add_account(sid, GATED, amr="pwd")
    return sid


def _flat_record(store: Store) -> str:
    """A record written before the container shape."""
    store[1].fake.setex("session:flat-1", AGED_TTL, json.dumps(dict(GATED)))
    return "flat-1"


def _not_a_record(value: str) -> Callable[[Store], str]:
    def _write(store: Store) -> str:
        store[1].fake.setex("session:broken-1", AGED_TTL, value)
        return "broken-1"

    return _write


class Case(NamedTuple):
    """One request. ``session`` writes what the cookie names; None sends no cookie."""

    method: str
    path: str
    session: Callable[[Store], str] | None = None
    #: The configured sign-in providers and ``AUTH_PROVIDERS``.
    providers: tuple[str, ...] = ()
    auth_providers: str = "auto"


CASES: dict[str, Case] = {
    "identity": Case("GET", ME, _one_account),
    "account list": Case("GET", LIST, _one_account),
    "sign-out": Case("POST", LOGOUT, _one_account),
    "sign-out of the only account": Case("POST", f"{LOGOUT}?scope=current", _one_account),
    "sign-out of one of two accounts": Case("POST", f"{LOGOUT}?scope=current", _two_accounts),
    "sign-out of two accounts": Case("POST", LOGOUT, _two_accounts),
    "sign-out without a cookie": Case("POST", LOGOUT),
    "sign-out without a cookie, current": Case("POST", f"{LOGOUT}?scope=current"),
    "sign-out of no session": Case("POST", LOGOUT, lambda _store: "nope"),
    "sign-out of no session, current": Case(
        "POST", f"{LOGOUT}?scope=current", lambda _store: "nope"
    ),
    "sign-out of a flat record": Case("POST", LOGOUT, _flat_record),
    "sign-out of a text": Case("POST", LOGOUT, _not_a_record("not json")),
    "sign-out of a list": Case("POST", LOGOUT, _not_a_record("[1]")),
    "providers, none": Case("GET", PROVIDERS),
    "providers, one": Case("GET", PROVIDERS, providers=("google",)),
    "providers, both": Case("GET", PROVIDERS, providers=("google", "github")),
    "providers, both, one allowed": Case(
        "GET", PROVIDERS, providers=("google", "github"), auth_providers="github"
    ),
}


class Seen(NamedTuple):
    """What a request did.

    ``set_cookie`` is the header that clears the session cookie, or None;
    ``record`` the stored value afterwards (its accounts, the active one and
    whether its lifetime was renewed), None when it is gone; ``indexes`` the
    accounts whose index set still holds the session.
    """

    status: int
    body: Any
    set_cookie: str | None
    commands: list[tuple[str, str]]
    record: dict[str, Any] | None
    indexes: list[str]


def _in_order(commands: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """``in_index_order``, and each run of index removals sorted as well."""
    ordered: list[tuple[str, str]] = []
    run: list[tuple[str, str]] = []
    for command in in_index_order(commands):
        if command[0] == "srem":
            run.append(command)
            continue
        ordered += sorted(run)
        run = []
        ordered.append(command)
    return ordered + sorted(run)


def _record(recording: RecordingRedis, sid: str) -> dict[str, Any] | None:
    raw = recording.fake.get(f"session:{sid}")
    if raw is None:
        return None
    stored = json.loads(raw)
    return {
        "accounts": sorted(stored["accounts"]),
        "active": stored["active"],
        "renewed": recording.fake.ttl(f"session:{sid}") > AGED_TTL,
    }


def bind_store(monkeypatch) -> Store:
    """A recording session store behind the middleware and the auth routes."""
    store = recording_store(monkeypatch, RENEWAL_TTL)
    monkeypatch.setattr(api_main, "_session_middleware_manager", store[0])
    monkeypatch.setattr(auth_routes, "_session_manager", store[0])
    return store


def run_case(monkeypatch, client: TestClient, name: str) -> Seen:
    """Send the request of ``CASES[name]`` through the application."""
    case = CASES[name]
    set_policy(monkeypatch, "off")
    monkeypatch.setattr(get_settings(), "terms_version", "")
    set_providers(monkeypatch, *case.providers)
    monkeypatch.setenv("AUTH_PROVIDERS", case.auth_providers)
    store = bind_store(monkeypatch)
    recording = store[1]
    client.cookies.clear()
    sid = ""
    if case.session is not None:
        sid = case.session(store)
        client.cookies.set(SESSION_COOKIE_NAME, sid)
    for key in recording.fake.keys("*"):
        recording.fake.expire(key, AGED_TTL)
    recording.commands.clear()

    response = client.request(case.method, case.path, follow_redirects=False)

    commands = [
        (command, str(key).replace(sid, "SID") if sid else str(key))
        for command, key in recording.commands
    ]
    body = response.json()
    if "user" in body:
        body["user"]["server_time"] = "<now>"
    header = response.headers.get("set-cookie")
    return Seen(
        response.status_code,
        body,
        re.sub(r"expires=[^;]+", "expires=<now>", header) if header else None,
        _in_order(commands),
        _record(recording, sid) if sid else None,
        [
            user["user_id"]
            for user in (GATED, OTHER)
            if sid and recording.fake.sismember(f"user_sessions:{user['user_id']}", sid)
        ],
    )


_CLEARED = 'kagura_session=""; expires=<now>; Max-Age=0; Path=/; SameSite=lax'

EXPECTED: dict[str, Seen] = {
    "identity": Seen(
        status=200,
        body={
            "user": {
                "id": "u-gated",
                "email": "gated@example.test",
                "name": "Gated",
                "picture": None,
                "role": "user",
                "timezone": "UTC",
                "locale": "en",
                "created_at": None,
                "server_time": "<now>",
                "current_workspace_id": None,
                "auth_method": "oauth",
                "auth_provider": None,
                "has_password": False,
                "mfa_enabled": False,
                "mfa_recovery_codes_remaining": 0,
                "linked_user_ids": [],
                "is_initial_admin": False,
                "terms_acceptance_required": False,
                "terms_version": None,
                "workspace_selection_required": True,
                "announcement_prompt_version": None,
                "mcp_notice_prompt_version": None,
                "mfa_enrolment_required": False,
                "mfa_enforced": False,
                "mfa_password_removal_allowed": False,
            }
        },
        set_cookie=None,
        commands=[
            ("get", "session:SID"),
            ("expire", "session:SID"),
            ("sadd", "user_sessions:u-gated"),
            ("expire", "user_sessions:u-gated"),
        ],
        record={"accounts": ["u-gated"], "active": "u-gated", "renewed": True},
        indexes=["u-gated"],
    ),
    "account list": Seen(
        status=200,
        body={
            "accounts": [
                {
                    "user_id": "u-gated",
                    "email": "gated@example.test",
                    "name": "Gated",
                    "picture": None,
                    "is_active": True,
                }
            ]
        },
        set_cookie=None,
        commands=[
            ("get", "session:SID"),
            ("expire", "session:SID"),
            ("sadd", "user_sessions:u-gated"),
            ("expire", "user_sessions:u-gated"),
            ("get", "session:SID"),
        ],
        record={"accounts": ["u-gated"], "active": "u-gated", "renewed": True},
        indexes=["u-gated"],
    ),
    "sign-out": Seen(
        status=200,
        body={
            "success": True,
            "scope": "all",
            "session_ended": True,
            "message": "Logged out successfully",
        },
        set_cookie=_CLEARED,
        commands=[
            ("get", "session:SID"),
            ("expire", "session:SID"),
            ("sadd", "user_sessions:u-gated"),
            ("expire", "user_sessions:u-gated"),
            ("get", "session:SID"),
            ("delete", "session:SID"),
            ("srem", "user_sessions:u-gated"),
        ],
        record=None,
        indexes=[],
    ),
    "sign-out of the only account": Seen(
        status=200,
        body={
            "success": True,
            "scope": "current",
            "session_ended": True,
            "message": "Logged out successfully",
        },
        set_cookie=_CLEARED,
        commands=[
            ("get", "session:SID"),
            ("expire", "session:SID"),
            ("sadd", "user_sessions:u-gated"),
            ("expire", "user_sessions:u-gated"),
            ("get", "session:SID"),
            ("get", "session:SID"),
            ("get", "session:SID"),
            ("delete", "session:SID"),
            ("srem", "user_sessions:u-gated"),
            ("get", "session:SID"),
            ("get", "session:SID"),
            ("delete", "session:SID"),
        ],
        record=None,
        indexes=[],
    ),
    "sign-out of one of two accounts": Seen(
        status=200,
        body={
            "success": True,
            "scope": "current",
            "session_ended": False,
            "active_user_id": "u-other",
            "message": "Signed out of the active account",
        },
        set_cookie=None,
        commands=[
            ("get", "session:SID"),
            ("expire", "session:SID"),
            ("sadd", "user_sessions:u-gated"),
            ("expire", "user_sessions:u-gated"),
            ("sadd", "user_sessions:u-other"),
            ("expire", "user_sessions:u-other"),
            ("get", "session:SID"),
            ("get", "session:SID"),
            ("get", "session:SID"),
            ("set", "session:SID"),
            ("sadd", "user_sessions:u-other"),
            ("expire", "user_sessions:u-other"),
            ("srem", "user_sessions:u-gated"),
            ("get", "session:SID"),
        ],
        record={"accounts": ["u-other"], "active": "u-other", "renewed": True},
        indexes=["u-other"],
    ),
    "sign-out of two accounts": Seen(
        status=200,
        body={
            "success": True,
            "scope": "all",
            "session_ended": True,
            "message": "Logged out successfully",
        },
        set_cookie=_CLEARED,
        commands=[
            ("get", "session:SID"),
            ("expire", "session:SID"),
            ("sadd", "user_sessions:u-gated"),
            ("expire", "user_sessions:u-gated"),
            ("sadd", "user_sessions:u-other"),
            ("expire", "user_sessions:u-other"),
            ("get", "session:SID"),
            ("delete", "session:SID"),
            ("srem", "user_sessions:u-gated"),
            ("srem", "user_sessions:u-other"),
        ],
        record=None,
        indexes=[],
    ),
    "sign-out without a cookie": Seen(
        status=200,
        body={
            "success": True,
            "scope": "all",
            "session_ended": True,
            "message": "Logged out successfully",
        },
        set_cookie=None,
        commands=[],
        record=None,
        indexes=[],
    ),
    "sign-out without a cookie, current": Seen(
        status=200,
        body={
            "success": True,
            "scope": "current",
            "session_ended": True,
            "message": "Logged out successfully",
        },
        set_cookie=None,
        commands=[],
        record=None,
        indexes=[],
    ),
    "sign-out of no session": Seen(
        status=200,
        body={
            "success": True,
            "scope": "all",
            "session_ended": True,
            "message": "Logged out successfully",
        },
        set_cookie=_CLEARED,
        commands=[("get", "session:SID"), ("get", "session:SID"), ("delete", "session:SID")],
        record=None,
        indexes=[],
    ),
    "sign-out of no session, current": Seen(
        status=200,
        body={
            "success": True,
            "scope": "current",
            "session_ended": True,
            "message": "Logged out successfully",
        },
        set_cookie=_CLEARED,
        commands=[
            ("get", "session:SID"),
            ("get", "session:SID"),
            ("get", "session:SID"),
            ("delete", "session:SID"),
        ],
        record=None,
        indexes=[],
    ),
    "sign-out of a flat record": Seen(
        status=200,
        body={
            "success": True,
            "scope": "all",
            "session_ended": True,
            "message": "Logged out successfully",
        },
        set_cookie=_CLEARED,
        commands=[
            ("get", "session:SID"),
            ("set", "session:SID"),
            ("sadd", "user_sessions:u-gated"),
            ("expire", "user_sessions:u-gated"),
            ("get", "session:SID"),
            ("delete", "session:SID"),
            ("srem", "user_sessions:u-gated"),
        ],
        record=None,
        indexes=[],
    ),
    "sign-out of a text": Seen(
        status=200,
        body={
            "success": True,
            "scope": "all",
            "session_ended": True,
            "message": "Logged out successfully",
        },
        set_cookie=_CLEARED,
        commands=[("get", "session:SID"), ("get", "session:SID"), ("delete", "session:SID")],
        record=None,
        indexes=[],
    ),
    "sign-out of a list": Seen(
        status=200,
        body={
            "success": True,
            "scope": "all",
            "session_ended": True,
            "message": "Logged out successfully",
        },
        set_cookie=_CLEARED,
        commands=[("get", "session:SID"), ("get", "session:SID"), ("delete", "session:SID")],
        record=None,
        indexes=[],
    ),
    "providers, none": Seen(
        status=200, body={"providers": []}, set_cookie=None, commands=[], record=None, indexes=[]
    ),
    "providers, one": Seen(
        status=200,
        body={"providers": [{"name": "google"}]},
        set_cookie=None,
        commands=[],
        record=None,
        indexes=[],
    ),
    "providers, both": Seen(
        status=200,
        body={"providers": [{"name": "google"}, {"name": "github"}]},
        set_cookie=None,
        commands=[],
        record=None,
        indexes=[],
    ),
    "providers, both, one allowed": Seen(
        status=200,
        body={"providers": [{"name": "github"}]},
        set_cookie=None,
        commands=[],
        record=None,
        indexes=[],
    ),
}


@pytest.mark.parametrize("name", CASES)
def test_the_routes_do_what_they_did(monkeypatch, stack, name) -> None:  # noqa: F811
    entered = no_access_read(monkeypatch)
    client, _sessions = stack

    assert run_case(monkeypatch, client, name) == EXPECTED[name]
    assert entered == []


def test_the_identity_answer_keeps_the_order_of_its_keys(monkeypatch, stack) -> None:  # noqa: F811
    client, _sessions = stack
    seen = run_case(monkeypatch, client, "identity")
    assert list(seen.body["user"]) == list(EXPECTED["identity"].body["user"])


# --- the three REST dependencies ------------------------------------------------------------


KEY = "kagura_" + "k" * 40
TOKEN = "t" * 40
_VERIFIED = VerifiedKey(
    id=1,
    user_id="owner-1",
    workspace_id=UUID("00000000-0000-4000-8000-000000000001"),
    bound_context_id=None,
    key_prefix="kagura_mine",
    public_id="akey_" + "a" * 22,
)


class DependencyCase(NamedTuple):
    dependency: str
    bearer: str | None
    #: What the key lookup answers.
    verified: VerifiedKey | None = None


DEPENDENCY_CASES: dict[str, DependencyCase] = {
    "key only, none": DependencyCase("verify_api_key_user", None),
    "key only, unknown key": DependencyCase("verify_api_key_user", KEY),
    "key only, known key": DependencyCase("verify_api_key_user", KEY, _VERIFIED),
    "session only, key": DependencyCase("require_session_auth", KEY, _VERIFIED),
    "session only, token": DependencyCase("require_session_auth", TOKEN),
    "key or session, unknown key": DependencyCase("get_user_from_api_key_or_session", KEY),
    "key or session, known key": DependencyCase("get_user_from_api_key_or_session", KEY, _VERIFIED),
    "key or session, token": DependencyCase("get_user_from_api_key_or_session", TOKEN),
}

#: The events a Bearer credential can cause in the three dependencies.
_EVENTS = {
    "invalid_api_key_attempt",
    "api_key_rejected_for_web_ui",
    "invalid_oauth_bearer_attempt",
}


class SeenByDependency(NamedTuple):
    """The principal or the refusal, the awaited lookups and records, and the events."""

    outcome: Any
    lookups: list[str]
    rejected: list[tuple[str, str]]
    commits: int
    events: list[dict[str, Any]]


def plain_request() -> Request:
    return Request({"type": "http", "method": "POST", "path": "/api/v1/probe", "headers": []})


async def run_dependency(
    monkeypatch, name: str, request: Request | None = None
) -> SeenByDependency:
    """Call the dependency of ``DEPENDENCY_CASES[name]`` as FastAPI would."""
    case = DEPENDENCY_CASES[name]
    lookup = AsyncMock(return_value=case.verified)
    rejected = AsyncMock()
    monkeypatch.setattr(APIKeyManager, "verify_key", lookup)
    monkeypatch.setattr(dependencies, "_record_rejected", rejected)
    monkeypatch.setattr(dependencies, "verify_oauth_bearer_token", AsyncMock(return_value=None))
    db = AsyncMock()
    with structlog.testing.capture_logs() as logs:
        try:
            principal = await getattr(dependencies, case.dependency)(
                request or plain_request(), api_key=case.bearer, db=db
            )
        except HTTPException as exc:
            outcome: Any = (exc.status_code, exc.detail)
        else:
            outcome = {key: principal[key] for key in ("user_id", "current_workspace_id")}
    return SeenByDependency(
        outcome,
        [call.args[0] for call in lookup.await_args_list],
        [call.args[1:] for call in rejected.await_args_list],
        db.commit.await_count,
        [log for log in logs if log["event"] in _EVENTS],
    )


EXPECTED_DEPENDENCIES: dict[str, SeenByDependency] = {
    "key only, none": SeenByDependency(
        outcome=(401, "API key required"), lookups=[], rejected=[], commits=0, events=[]
    ),
    "key only, unknown key": SeenByDependency(
        outcome=(401, "Invalid or expired API key"),
        lookups=[KEY],
        rejected=[("api_key", KEY)],
        commits=0,
        events=[
            {
                "key_prefix": "kagura_kkkkkkkkk",
                "event": "invalid_api_key_attempt",
                "log_level": "warning",
            }
        ],
    ),
    "key only, known key": SeenByDependency(
        outcome={
            "user_id": "owner-1",
            "current_workspace_id": UUID("00000000-0000-4000-8000-000000000001"),
        },
        lookups=[KEY],
        rejected=[],
        commits=1,
        events=[],
    ),
    "session only, key": SeenByDependency(
        outcome=(
            403,
            "API keys and OAuth access tokens are not accepted on Web UI endpoints. Sign in with a browser session.",
        ),
        lookups=[],
        rejected=[],
        commits=0,
        events=[
            {
                "path": "/api/v1/probe",
                "token_kind": "api_key",
                "token_prefix": "kagura_k",
                "event": "api_key_rejected_for_web_ui",
                "log_level": "warning",
            }
        ],
    ),
    "session only, token": SeenByDependency(
        outcome=(
            403,
            "API keys and OAuth access tokens are not accepted on Web UI endpoints. Sign in with a browser session.",
        ),
        lookups=[],
        rejected=[],
        commits=0,
        events=[
            {
                "path": "/api/v1/probe",
                "token_kind": "oauth",
                "event": "api_key_rejected_for_web_ui",
                "log_level": "warning",
            }
        ],
    ),
    "key or session, unknown key": SeenByDependency(
        outcome=(401, "Invalid or expired API key"),
        lookups=[KEY],
        rejected=[("api_key", KEY)],
        commits=0,
        events=[
            {
                "key_prefix": "kagura_kkkkkkkkk",
                "event": "invalid_api_key_attempt",
                "log_level": "warning",
            }
        ],
    ),
    "key or session, known key": SeenByDependency(
        outcome={
            "user_id": "owner-1",
            "current_workspace_id": UUID("00000000-0000-4000-8000-000000000001"),
        },
        lookups=[KEY],
        rejected=[],
        commits=1,
        events=[],
    ),
    "key or session, token": SeenByDependency(
        outcome=(401, "Invalid or expired Bearer token"),
        lookups=[],
        rejected=[("oauth_bearer", TOKEN)],
        commits=0,
        events=[{"event": "invalid_oauth_bearer_attempt", "log_level": "warning"}],
    ),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("name", DEPENDENCY_CASES)
async def test_the_dependencies_do_what_they_did(monkeypatch, name) -> None:
    entered = no_access_read(monkeypatch)

    assert await run_dependency(monkeypatch, name) == EXPECTED_DEPENDENCIES[name]
    assert entered == []
