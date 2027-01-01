"""What the web front of a host profile calls, in its order, on PostgreSQL (#3425).

Each test is one way through the pages of an additional host profile with two
origins: the browser on the host of ``base_url``, an OAuth client on the host of the
issuer. Every request is recorded, and at the end each one is a route the profile
lists for that host (``auth.profile_routes``): a front that follows
``docs/deployment.md`` needs no other.

What leaves the process is replaced: mail, notification tasks, the vector store.

Run on a private database only (``REQUIRE_TEST_DATABASE=1 TEST_DATABASE_URL=...``).
"""
# ruff: noqa: F811 - the fixtures are imported

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import httpx
import pyotp
import pytest
import pytest_asyncio
from sqlalchemy import select, update

from api.main import app
from api.routes import auth as auth_routes
from auth.host_profile_access import add_account_host_profile
from auth.profile_routes import route_served
from auth.roles import RoleManager
from auth.session import SESSION_COOKIE_NAME, get_session_manager
from auth.totp import generate_totp_secret
from models.auth import User
from services.profile_start import PROFILE_START_COOKIE
from tests.api._profile_connection_routes import CONNECTIONS, serve_connection_routes
from tests.auth._host_profiles import http_scope, use_profiles
from tests.auth._mfa_policy import set_password_login
from tests.auth.test_oauth_surface_table import SPLIT
from tests.integration._oauth_profile_pins import CALLBACK, VERIFIER, oauth_world
from tests.integration.test_mcp_profile_endpoint_db import (
    BROWSER,
    ISSUER,
    Client,
    Served,
    serve,
)
from tests.integration.test_oauth_profile_authorize_db import account_of_second
from tests.integration.test_profile_session_journey_db import (  # noqa: F401
    Journey,
    collections,
    env,
    journey,
    maker,
    someone,
    world,
)
from tests.integration.test_profile_workspace_db import _remove_account
from tests.integration.test_sign_in_route_pins_db import PASSWORD, PASSWORD_HASH
from utils.datetime import utcnow
from utils.encryption import get_encryptor

pytestmark = [pytest.mark.asyncio(loop_scope="session"), pytest.mark.timeout(120)]

VERSION = "2026-09"
NEWER = "2026-10"
ENTRY = replace(SPLIT, self_signup=True, self_start=True, terms_version=VERSION)
NEW_PASSWORD = "Another horse battery 2"
AUTH = "/api/v1/auth"


@dataclass
class Front:
    """The browser of one person and an OAuth client; what both of them sent."""

    browser: httpx.AsyncClient
    client: httpx.AsyncClient
    #: (method, path, host) of every request, in order.
    sent: list[tuple[str, str, str]] = field(default_factory=list)

    async def note(self, request: httpx.Request) -> None:
        self.sent.append((request.method, request.url.path, request.headers["host"]))

    async def sign_in(
        self, login_id: str, password: str = PASSWORD, *, return_to: str | None = None
    ) -> httpx.Response:
        return await self.browser.post(
            f"{AUTH}/login",
            params={"return_to": return_to} if return_to else None,
            json={"login_id": login_id, "password": password},
        )

    async def user(self) -> dict[str, Any]:
        answer = await self.browser.get(f"{AUTH}/me")
        assert answer.status_code == 200, answer.text
        return answer.json()["user"]

    def signed_in(self) -> bool:
        return SESSION_COOKIE_NAME in self.browser.cookies


@asynccontextmanager
async def opened() -> AsyncIterator[Front]:
    """A front whose requests are all listed for the host they were sent to."""

    def client(origin: str) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url=origin
        )

    async with client(BROWSER) as browser, client(ISSUER) as other:
        front = Front(browser, other)
        for each in (browser, other):
            each.event_hooks["request"].append(front.note)
        yield front
    assert front.sent
    for method, path, host in front.sent:
        scope = {**http_scope(host.encode()), "method": method, "path": path}
        assert route_served("second", scope), (method, path, host)


@pytest.fixture
def mail(monkeypatch) -> Iterator[MagicMock]:
    """The mails the two services send."""
    service = MagicMock()
    service.send_signup_verification = AsyncMock(return_value=True)
    service.send_password_reset = AsyncMock(return_value=True)
    for module in ("email_signup_service", "password_account_service"):
        monkeypatch.setattr(f"services.{module}.get_email_service", lambda: service)
    yield service


def token_in(sent: AsyncMock, name: str) -> str:
    """The token of the link in the one mail ``sent``."""
    return parse_qs(urlsplit(sent.await_args.kwargs[name]).query)["token"][0]


@pytest_asyncio.fixture(loop_scope="session")
async def front(monkeypatch, journey: Journey) -> AsyncIterator[Front]:
    """The pages over the application of ``journey``, whose account has a password."""
    use_profiles(monkeypatch, ENTRY)
    monkeypatch.setattr(
        "services.security_notification_service.schedule_security_notification", MagicMock()
    )
    monkeypatch.setattr("api.routes.password.schedule_security_notification", MagicMock())
    async with opened() as built:
        yield built


async def _give_access(journey: Journey) -> None:
    async with journey.world.maker() as db:
        assert await add_account_host_profile(db, journey.account.user_id, "second", via="operator")
        await db.commit()


# --- connect an application ---------------------------------------------------------------------


@pytest_asyncio.fixture(loop_scope="session")
async def served(monkeypatch, async_engine, sign_in_sink) -> AsyncIterator[Served]:
    """An account of the profile with a password, an OAuth client and the MCP endpoint."""
    monkeypatch.setattr(
        "utils.encryption.get_encryptor",
        lambda: SimpleNamespace(encrypt=str, decrypt=str),
    )
    async with oauth_world(async_engine, monkeypatch) as built:
        serve_connection_routes(monkeypatch)
        use_profiles(monkeypatch, ENTRY)
        set_password_login(monkeypatch, True)
        monkeypatch.setattr(auth_routes, "_session_manager", get_session_manager())
        monkeypatch.setattr(auth_routes, "get_role_manager", lambda: RoleManager(use_postgres=True))
        for name in ("api.routes.auth", "services.security_notification_service"):
            monkeypatch.setattr(f"{name}.spawn_security_notification", MagicMock())
        async with built.maker() as db:
            await db.execute(
                update(User)
                .where(User.user_id == built.user_id)
                .values(password_hash=PASSWORD_HASH, email_verified_at=utcnow())
            )
            await db.commit()
        async with account_of_second(built) as second, serve(second, monkeypatch) as endpoint:
            yield endpoint


async def test_an_application_is_connected_used_and_disconnected(served: Served) -> None:
    second = served.second
    asked = second.world.authorize_url(second.web)
    async with opened() as front:
        # --- the application opens the consent page; the browser has no session
        away = await front.browser.get(asked)
        assert away.status_code == 307
        page = urlsplit(away.headers["location"])
        assert f"{page.scheme}://{page.netloc}{page.path}" == f"{BROWSER}/login"
        return_to = parse_qs(page.query)["return_to"][0]

        # --- the sign-in page
        config = await front.browser.get(f"{AUTH}/config")
        assert config.json()["password_login_enabled"] is True
        entered = await front.sign_in(f"{second.world.user_id}@example.test", return_to=return_to)
        assert entered.status_code == 200, entered.text
        consent = entered.json()["redirect_url"]
        assert consent == return_to == f"{BROWSER}{asked}"

        # --- the consent page and its answer
        shown = await front.browser.get(consent)
        assert shown.status_code == 200, shown.text
        csrf = re.search(r'name="csrf_token"\s+value="([^"]+)"', shown.text)
        assert csrf is not None
        approved = await front.browser.post(
            consent, data={"confirm": "yes", "csrf_token": csrf.group(1)}
        )
        assert approved.status_code == 303, approved.text
        back = urlsplit(approved.headers["location"])
        assert f"{back.scheme}://{back.netloc}{back.path}" == CALLBACK

        # --- the application on the host of the issuer
        async def token(**form: str) -> httpx.Response:
            return await front.client.post(
                "/api/v1/oauth/token", data={"client_id": second.web, **form}
            )

        issued = await token(
            grant_type="authorization_code",
            code=parse_qs(back.query)["code"][0],
            redirect_uri=CALLBACK,
            code_verifier=VERIFIER,
        )
        assert issued.status_code == 200, issued.text
        caller = Client(served, "stateless", issued.json()["access_token"])
        tool = {"name": "list_memories", "arguments": {}}
        called = await front.client.post("/mcp", **caller.built("tools/call", tool))
        assert called.status_code == 200, called.text
        reply = json.loads(called.json()["result"]["content"][0]["text"])
        assert (reply["status"], reply["total"]) == ("success", 0)

        # --- the connections of the account
        listed = await front.browser.get(CONNECTIONS)
        (connection,) = listed.json()["connections"]
        ended = await front.browser.delete(f"{CONNECTIONS}/{connection['grant_id']}")
        assert ended.status_code == 204
        assert (await front.browser.get(CONNECTIONS)).json()["connections"] == []
        refused = await token(
            grant_type="refresh_token", refresh_token=issued.json()["refresh_token"]
        )
        assert (refused.status_code, refused.json()["error"]) == (400, "invalid_grant")

        # --- the sign-out
        accounts = await front.browser.get(f"{AUTH}/accounts")
        assert len(accounts.json()["accounts"]) == 1
        assert (await front.browser.post(f"{AUTH}/logout")).status_code == 200
        assert (await front.browser.get(f"{AUTH}/me")).status_code == 401


# --- the outcomes of a sign-in ------------------------------------------------------------------


async def test_a_sign_in_with_a_second_factor(front: Front, journey: Journey) -> None:
    await _give_access(journey)
    secret = generate_totp_secret()
    async with journey.world.maker() as db:
        await db.execute(
            update(User)
            .where(User.user_id == journey.account.user_id)
            .values(totp_enabled=True, totp_secret=get_encryptor().encrypt(secret))
        )
        await db.commit()

    step = await front.sign_in(journey.account.email)
    assert step.status_code == 200, step.text
    assert (step.json()["mfa_required"], step.json()["mfa_methods"]) == (True, ["totp"])
    assert not front.signed_in()

    page = f"{BROWSER}/connections"
    entered = await front.browser.post(
        f"{AUTH}/mfa/verify",
        params={"return_to": page},
        json={
            "mfa_session_token": step.json()["mfa_session_token"],
            "totp_code": pyotp.TOTP(secret).now(),
        },
    )
    assert (entered.status_code, entered.json()["redirect_url"]) == (200, page)
    assert (await front.user())["email"] == journey.account.email


async def test_the_first_start_of_the_profile(front: Front, journey: Journey) -> None:
    step = await front.sign_in(journey.account.email)
    assert (step.status_code, step.json()["profile_start_required"]) == (200, True)
    assert PROFILE_START_COOKIE in front.browser.cookies
    assert not front.signed_in()

    preview = await front.browser.post(f"{AUTH}/profile-start/preview")
    assert (preview.status_code, preview.json()["terms_version"]) == (200, VERSION)
    confirmed = await front.browser.post(
        f"{AUTH}/profile-start/confirm", json={"accepted_terms": VERSION}
    )
    assert (confirmed.status_code, confirmed.json()) == (200, {"redirect_url": f"{BROWSER}/"})
    assert PROFILE_START_COOKIE not in front.browser.cookies
    assert (await front.user())["terms_acceptance_required"] is False


# --- sign-up, reset, terms ----------------------------------------------------------------------


async def test_a_sign_up_by_mail(front: Front, journey: Journey, env, mail, monkeypatch) -> None:
    monkeypatch.setattr(env, "allow_registration", True)
    email = f"new-{uuid4().hex[:10]}@example.test"
    asked = await front.browser.post(f"{AUTH}/signup/email/request", json={"email": email})
    assert asked.status_code == 202
    link = mail.send_signup_verification.await_args.kwargs["verify_url"]
    assert link.startswith(f"{BROWSER}/signup/verify?token=")
    token = token_in(mail.send_signup_verification, "verify_url")

    preview = await front.browser.post(f"{AUTH}/signup/email/preview", json={"token": token})
    assert (preview.status_code, preview.json()["email"]) == (200, email)
    # The front knows the version from its own configuration; another one is refused.
    body = {"token": token, "new_password": NEW_PASSWORD, "name": "New"}
    other = await front.browser.post(
        f"{AUTH}/signup/email/complete", json={**body, "accepted_terms": NEWER}
    )
    assert other.status_code == 422
    assert "accepted_terms" in other.text
    created = await front.browser.post(
        f"{AUTH}/signup/email/complete", json={**body, "accepted_terms": VERSION}
    )
    try:
        assert (created.status_code, created.json()) == (200, {"redirect_url": f"{BROWSER}/"})
        user = await front.user()
        assert (user["email"], user["terms_acceptance_required"]) == (email, False)
    finally:
        async with journey.world.maker() as db:
            user_id = await db.scalar(select(User.user_id).where(User.email == email))
        if user_id is not None:
            await _remove_account(journey.world.maker, user_id)


async def test_a_forgotten_password(front: Front, journey: Journey, mail) -> None:
    await _give_access(journey)
    email = journey.account.email
    asked = await front.browser.post(f"{AUTH}/password/reset-request", json={"email": email})
    assert asked.status_code == 202
    # Only the token is of interest here, not the address of the link.
    token = token_in(mail.send_password_reset, "reset_url")
    done = await front.browser.post(
        f"{AUTH}/password/reset", json={"token": token, "new_password": NEW_PASSWORD}
    )
    assert done.status_code == 204, done.text
    assert not front.signed_in()

    assert (await front.sign_in(email)).status_code == 401
    entered = await front.sign_in(email, NEW_PASSWORD)
    assert (entered.status_code, entered.json()["redirect_url"]) == (200, f"{BROWSER}/")
    assert front.signed_in()


async def test_a_newer_version_of_the_terms(front: Front, journey: Journey, monkeypatch) -> None:
    await _give_access(journey)
    assert (await front.sign_in(journey.account.email)).status_code == 200
    use_profiles(monkeypatch, replace(ENTRY, terms_version=NEWER))
    user = await front.user()
    assert (user["terms_acceptance_required"], user["terms_version"]) == (True, NEWER)

    accepted = await front.browser.post(
        "/api/v1/me/terms-acceptance", json={"version": user["terms_version"]}
    )
    assert accepted.status_code == 200, accepted.text
    assert (await front.user())["terms_acceptance_required"] is False
