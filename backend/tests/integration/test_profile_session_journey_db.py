"""One account on an additional host profile, from the sign-in to the sign-out (#3401).

Everything goes through the application (its middlewares included) with a
browser's cookie jar, on PostgreSQL. ``test_an_account_starts_uses_and_leaves_the_profile``
is one journey: the password sign-in answers a start ticket, the confirmation
opens the session, the workspace of the profile is there, the session reaches
the routes of the route scope and no other, the MCP endpoint takes no
credential of any kind, and the sign-out ends this session only. The account's
session and current workspace of the default profile are the same afterwards.

The two start routes are registered on the shared application for the time of
the test, as a non-empty ``HOST_PROFILES`` does it. No profile can be enabled
through the settings: the profile is put into the resolver's table. The vector
collection call is recorded, not made.

Run on a private database only (``REQUIRE_TEST_DATABASE=1 TEST_DATABASE_URL=...``).
"""
# ruff: noqa: F811 - the fixtures are imported

from __future__ import annotations

import secrets
from collections.abc import AsyncIterator
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from sqlalchemy import delete, select

import db.base
import mcp_server.transport as transport
from api import main
from api.routes.profile_start import register_profile_start_routes
from auth.api_keys import APIKeyManager
from auth.oauth_token_storage import hash_oauth_token
from auth.profile_account_id import profile_account_id
from auth.profile_route_scope import PROFILE_SESSION_ROUTES
from auth.session import SESSION_COOKIE_NAME
from config.settings import get_settings
from mcp_server.session import MCPSessionManager
from models.account_host_profile import AccountHostProfile
from models.auth import APIKey, OAuth2Client, OAuth2Token, Workspace
from models.terms import TermsAcceptance
from services.profile_start import PROFILE_START_COOKIE
from tests.api._profile_requests import record_rows
from tests.api.test_host_profile_gate import PROFILES, _settings
from tests.api.test_session_mfa_gate import (
    AGED_TTL,
    BODIES,
    FORMS,
    _answer,
    _quiet_db,
    _routes,
    _url,
)
from tests.auth._host_profiles import use_profiles
from tests.integration import _sign_in_pins as pins
from tests.integration._slot_world import StatementRecorder
from tests.integration.test_sign_in_route_pins_db import (  # noqa: F401
    PASSWORD,
    PASSWORD_HASH,
    World,
    env,
    maker,
    someone,
    world,
)
from tests.mcp_server.test_mcp_host_profile_pins import (
    NO_CREDENTIAL,
    UNKNOWN_BEARER,
    era,
)
from utils.datetime import utcnow

from .test_profile_workspace_db import (
    ONE_OF_EACH,
    SECOND,
    _build,
    _current,
    _remove_account,
    _rows,
    collections,  # noqa: F401 - autouse
)

pytestmark = [pytest.mark.asyncio(loop_scope="session"), pytest.mark.timeout(300)]

#: The dependency the routes were declared with; the fixtures replace the name.
_GET_DB = db.base.get_db

VERSION = "2026-09"
HERE = "https://second.example.org"
DEFAULT = "https://app.example.com"
STEP = {"success": True, "mfa_required": False, "profile_start_required": True}
OTHER_RESOURCE = (
    b'{"error": "invalid_token", "error_description": "The access token was issued for a '
    b'different resource. Re-authorize this server to get a token for it."}'
)
INVALID_KEY = "Invalid or expired API key"


@dataclass
class Journey:
    """The application, the account and the browser that signs in on the profile."""

    app: FastAPI
    world: World
    account: Any
    browser: httpx.AsyncClient

    def client(self, base_url: str) -> httpx.AsyncClient:
        """A browser of its own: no cookie of the journey."""
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app, raise_app_exceptions=False),
            base_url=base_url,
        )

    async def sign_in(self) -> httpx.Response:
        return await self.browser.post(
            "/api/v1/auth/login",
            json={"login_id": self.account.email, "password": PASSWORD},
        )

    def session(self) -> str | None:
        """The session id in the browser's jar."""
        return self.browser.cookies.get(SESSION_COOKIE_NAME)


@pytest_asyncio.fixture(loop_scope="session")
async def journey(monkeypatch, world) -> AsyncIterator[Journey]:
    use_profiles(monkeypatch, replace(SECOND, self_start=True, terms_version=VERSION))
    app = main.app
    # The application object is shared by the test process: its route list is
    # replaced for this test and restored afterwards.
    monkeypatch.setattr(app.router, "routes", list(app.router.routes))
    assert register_profile_start_routes(app, _settings(monkeypatch, PROFILES)) is True
    monkeypatch.setitem(app.dependency_overrides, _GET_DB, db.base.get_db)
    monkeypatch.setattr(main, "_session_middleware_manager", world.manager)
    monkeypatch.setattr("api.middleware.request_logger.log_usage", AsyncMock())
    # The custom-domain guard would answer the hosts of this test itself.
    monkeypatch.setattr(get_settings(), "mcp_public_domains_enabled", False)
    sessions = MCPSessionManager()
    monkeypatch.setattr(transport, "get_session_manager", lambda: sessions)

    account = await world.account("owner", password_hash=PASSWORD_HASH)
    await _build(world.maker, account.user_id, host_profile_id=None, current=True)
    built = Journey(app, world, account, None)  # type: ignore[arg-type]
    async with built.client(HERE) as browser:
        built.browser = browser
        yield built
    async with world.maker() as db_session:
        await db_session.execute(delete(APIKey).where(APIKey.user_id == account.user_id))
        await db_session.execute(
            delete(OAuth2Client).where(OAuth2Client.client_id == account.user_id)
        )
        await db_session.commit()
    await _remove_account(world.maker, account.user_id)


async def _access(journey: Journey) -> dict[str, tuple[str, str]]:
    """Host profile -> how it was started and its state."""
    async with journey.world.maker() as db_session:
        rows = await db_session.scalars(
            select(AccountHostProfile).where(AccountHostProfile.user_id == journey.account.user_id)
        )
        return {row.host_profile: (row.started_via, row.state) for row in rows}


async def _acceptances(journey: Journey) -> list[tuple[str, str, str | None]]:
    async with journey.world.maker() as db_session:
        rows = await db_session.scalars(
            select(TermsAcceptance).where(TermsAcceptance.user_id == journey.account.user_id)
        )
        return [(row.version, row.source, row.host_profile) for row in rows]


async def _credentials(journey: Journey) -> dict[str, str]:
    """A live API key and a live OAuth access token of the account."""
    owner = journey.account.user_id
    token = secrets.token_urlsafe(32)
    async with journey.world.maker() as db_session:
        db_session.add(
            OAuth2Client(
                client_id=owner,
                client_name="OAuth client",
                client_secret_hash="unused",
                redirect_uris=["https://client.example.test/callback"],
                grant_types=["authorization_code"],
                response_types=["code"],
                scope="memory:read memory:write",
                provider="custom",
            )
        )
        await db_session.flush()
        db_session.add(
            OAuth2Token(
                client_id=owner,
                user_id=owner,
                access_token=hash_oauth_token(token),
                scope="memory:read memory:write",
                issued_at=utcnow(),
                expires_in=3600,
            )
        )
        key, _ = await APIKeyManager(db_session).create_key(name="own", user_id=owner)
        await db_session.commit()
    return {"key": key, "token": token}


async def _start(journey: Journey) -> None:
    """Sign in, look at the preview, confirm: the browser holds a session of the profile."""
    step = await journey.sign_in()
    assert (step.status_code, step.json()) == (200, STEP)
    assert journey.browser.cookies.get(PROFILE_START_COOKIE)
    assert journey.session() is None
    # Nothing was started and nothing was prepared yet.
    assert await _access(journey) == {}
    assert (await _rows(journey.world.maker, journey.account.user_id)).live == []
    assert record_rows(journey.world.sink.rows) == []

    preview = await journey.browser.post("/api/v1/auth/profile-start/preview")
    assert preview.status_code == 200
    assert preview.json()["terms_version"] == VERSION
    assert datetime.fromisoformat(preview.json()["expires_at"])

    confirmed = await journey.browser.post(
        "/api/v1/auth/profile-start/confirm", json={"accepted_terms": VERSION}
    )
    assert (confirmed.status_code, confirmed.json()) == (200, {"redirect_url": f"{HERE}/"})
    assert journey.browser.cookies.get(PROFILE_START_COOKIE) is None
    assert journey.session() is not None


async def _every_other_route(journey: Journey, monkeypatch, sid: str) -> list[str]:
    """Each route outside the route scope that answers the session otherwise than no cookie.

    The database is a stand-in here: what a route does without a session is
    not the subject, and no route may read or renew the session record.
    """
    recording = journey.world.recording
    record = f"session:{sid}"
    recording.fake.expire(record, AGED_TTL)
    stored = recording.fake.get(record)
    wrong: list[str] = []
    asked = 0
    with monkeypatch.context() as patch:
        pins._rebind(patch, "get_db", db.base.get_db, _quiet_db)
        patch.setitem(journey.app.dependency_overrides, _GET_DB, _quiet_db)
        async with journey.client(HERE) as client:
            for method, path, route in _routes():
                key = (method, path)
                if key in PROFILE_SESSION_ROUTES:
                    continue
                asked += 1
                body: dict[str, Any] = {}
                if key in FORMS:
                    body["data"] = FORMS[key]
                elif key in BODIES:
                    body["json"] = BODIES[key]
                url = _url(method, path, route)
                without = _answer(await client.request(method, url, **body))
                client.cookies.clear()
                recording.commands.clear()
                held = _answer(
                    await client.request(
                        method, url, headers={"cookie": f"{SESSION_COOKIE_NAME}={sid}"}, **body
                    )
                )
                client.cookies.clear()
                if held != without:
                    wrong.append(f"{method} {path}: {held}, without the cookie {without}")
                if any(record in str(key) for _command, key in recording.commands):
                    wrong.append(f"{method} {path}: used the session record")
                if recording.fake.get(record) != stored or recording.fake.ttl(record) > AGED_TTL:
                    wrong.append(f"{method} {path}: changed or renewed the session")
    assert asked > 400
    return wrong


async def test_an_account_starts_uses_and_leaves_the_profile(
    monkeypatch, journey, collections
) -> None:
    world, uid = journey.world, journey.account.user_id
    current = await _current(world.maker, uid)
    assert current is not None
    elsewhere = world.session(journey.account, "<default sid>")

    # --- the start
    await _start(journey)
    sid = journey.session()
    assert sid is not None
    assert await _access(journey) == {
        "default": ("implicit", "active"),
        "second": ("start", "active"),
    }
    assert await _acceptances(journey) == [(VERSION, "start", "second")]
    assert record_rows(world.sink.rows) == [("sign_in_succeeded", "password", None, True)]

    # --- the workspace of the profile
    prepared = await _rows(world.maker, uid)
    assert prepared.counts() == ONE_OF_EACH
    assert prepared.members == [(uid, "owner")]
    assert len(collections) == 1
    (workspace_id,) = prepared.live

    # --- the four routes of the route scope
    opaque = profile_account_id("second", uid)
    identity = await journey.browser.get("/api/v1/auth/me")
    assert identity.status_code == 200
    user = identity.json()["user"]
    assert user["id"] == opaque
    assert user["current_workspace_id"] == str(workspace_id)
    assert user["linked_user_ids"] == []
    assert (user["terms_acceptance_required"], user["terms_version"]) == (False, VERSION)
    accounts = await journey.browser.get("/api/v1/auth/accounts")
    assert accounts.status_code == 200
    assert [entry["user_id"] for entry in accounts.json()["accounts"]] == [opaque]
    terms = await journey.browser.post("/api/v1/me/terms-acceptance", json={"version": VERSION})
    assert (terms.status_code, terms.json()["recorded"]) == (200, False)
    for answer in (identity, accounts, terms):
        assert f'"{uid}"' not in answer.text  # the address of the account holds it

    # --- every other route
    wrong = await _every_other_route(journey, monkeypatch, sid)
    assert wrong == [], "\n".join(wrong)

    # --- the session belongs to this profile: elsewhere it is none, and a
    # sign-out there does not end it
    async with journey.client(DEFAULT) as other:
        cookie = {"cookie": f"{SESSION_COOKIE_NAME}={sid}"}
        assert (await other.get("/api/v1/auth/me", headers=cookie)).status_code == 401
        assert (await other.post("/api/v1/auth/logout", headers=cookie)).status_code == 200
    assert (await journey.browser.get("/api/v1/auth/me")).status_code == 200

    # --- the sign-out
    left = await journey.browser.post("/api/v1/auth/logout")
    assert left.status_code == 200
    assert journey.session() is None
    assert world.recording.fake.get(f"session:{sid}") is None
    async with journey.client(HERE) as replayed:
        again = await replayed.get(
            "/api/v1/auth/me", headers={"cookie": f"{SESSION_COOKIE_NAME}={sid}"}
        )
        assert again.status_code == 401

    # --- the next sign-in is an ordinary one and creates nothing
    returned = await journey.sign_in()
    assert returned.status_code == 200
    assert returned.json()["redirect_url"] == f"{HERE}/"
    assert "profile_start_required" not in returned.json()
    assert await _rows(world.maker, uid) == prepared
    assert await _acceptances(journey) == [(VERSION, "start", "second")]

    # --- the default side is as it was
    assert await _current(world.maker, uid) == current
    assert world.manager.get_session(elsewhere, expected_profile="default") is not None
    async with world.maker() as db_session:
        standard = await db_session.scalars(
            select(Workspace.id).where(
                Workspace.owner_user_id == uid, Workspace.host_profile_id.is_(None)
            )
        )
        assert standard.all() == [current]


@pytest.mark.parametrize("era_name", ["session", "stateless"])
async def test_the_mcp_endpoint_of_the_profile_takes_no_credential(
    journey, async_engine, era_name
) -> None:
    """A session of the profile, a live API key and a live OAuth access token."""
    await _start(journey)
    sid = journey.session()
    live = await _credentials(journey)
    # The account may use the default side as well, so the key and the token
    # are refused below for the profile and for no other reason.
    body, era_headers = era(era_name)
    headers = {name.decode(): value.decode() for name, value in era_headers.items()}
    cookie = {"cookie": f"{SESSION_COOKIE_NAME}={sid}"}
    key = {"authorization": f"Bearer {live['key']}"}
    token = {"authorization": f"Bearer {live['token']}"}

    async def send(base_url: str, credential: dict[str, str]) -> tuple[httpx.Response, list[str]]:
        journey.world.recording.commands.clear()
        async with journey.client(base_url) as client:
            with StatementRecorder(async_engine) as recorder:
                answer = await client.post("/mcp", json=body, headers=headers | credential)
        return answer, pins.shapes(recorder.statements)

    for credential in (key, token):
        admitted, _statements = await send(DEFAULT, credential)
        assert admitted.status_code == 200, admitted.text

    expected: list[tuple[dict[str, str], bytes, str | None, list[str]]] = [
        ({}, NO_CREDENTIAL, None, []),
        (cookie, NO_CREDENTIAL, None, []),
        (key, UNKNOWN_BEARER, "invalid_token", []),
        (key | cookie, UNKNOWN_BEARER, "invalid_token", []),
    ]
    for credential, content, error, statements in expected:
        answer, ran = await send(HERE, credential)
        assert (answer.status_code, answer.content) == (401, content)
        challenge = answer.headers["www-authenticate"]
        assert (f'error="{error}"' in challenge) if error else ("error=" not in challenge)
        assert ran == statements
        assert not [name for _c, name in journey.world.recording.commands if sid in str(name)]
        assert "mcp-session-id" not in answer.headers

    refused, ran = await send(HERE, token)
    assert (refused.status_code, refused.content) == (401, OTHER_RESOURCE)
    assert 'error="invalid_token"' in refused.headers["www-authenticate"]
    assert ran[0] == "SELECT oauth_tokens"

    # The key is no credential of the REST API there either.
    async with journey.client(HERE) as client:
        rest = await client.get("/api/v1/auth/me", headers=key | cookie)
    assert rest.status_code == 401
    assert INVALID_KEY in rest.text


async def test_a_start_that_is_not_confirmed_leaves_nothing(journey) -> None:
    """The browser that walks away has no session, no row and no workspace."""
    step = await journey.sign_in()
    assert step.json() == STEP
    assert (await journey.browser.get("/api/v1/auth/me")).status_code == 401
    # Another browser cannot confirm it.
    async with journey.client(HERE) as other:
        answer = await other.post(
            "/api/v1/auth/profile-start/confirm", json={"accepted_terms": VERSION}
        )
    assert _answer(answer) == (400, "AUTH-316")
    assert await _access(journey) == {}
    # A sign-out ends the pending start: this browser holds no ticket any more.
    preview = "/api/v1/auth/profile-start/preview"
    assert (await journey.browser.post(preview)).status_code == 200
    assert (await journey.browser.post("/api/v1/auth/logout")).status_code == 200
    assert _answer(await journey.browser.post(preview)) == (400, "AUTH-316")
    assert await _acceptances(journey) == []
    assert (await _rows(journey.world.maker, journey.account.user_id)).live == []
