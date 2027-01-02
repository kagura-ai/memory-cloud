"""A Google sign-in on an additional host profile, through the application, on PostgreSQL.

The browser is a cookie jar on the host of the profile. Google is a stand-in: a code
names the identity it returns. Nothing leaves the process.

Run on a private database only (``REQUIRE_TEST_DATABASE=1 TEST_DATABASE_URL=...``).
"""
# ruff: noqa: F811 - the fixtures are imported

from __future__ import annotations

import asyncio
import io
import logging
from collections.abc import AsyncIterator
from dataclasses import replace
from typing import Any
from unittest.mock import MagicMock
from urllib.parse import parse_qs, urlencode, urlsplit
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from google.oauth2.credentials import Credentials
from sqlalchemy import func, select, update
from structlog.testing import capture_logs

from api.routes import auth as auth_routes
from auth.host_profile_access import add_account_host_profile
from auth.oauth2 import OAuth2Manager
from auth.session import SESSION_COOKIE_NAME
from config.settings import get_settings
from models.account_host_profile import AccountHostProfile
from models.auth import User, UserOAuthProvider
from models.terms import TermsAcceptance
from services.profile_start import PROFILE_START_COOKIE, PROFILE_START_TTL
from tests.api._profile_requests import record_rows
from tests.auth._host_profiles import (
    SECOND,
    SECOND_GOOGLE,
    THIRD,
    THIRD_GOOGLE,
    use_google_clients,
    use_profiles,
)
from tests.auth._mfa_policy import set_password_login
from tests.integration.test_profile_session_journey_db import (  # noqa: F401
    Journey,
    collections,
    env,
    journey,
    maker,
    someone,
    world,
)
from tests.integration.test_profile_sign_in_db import _rows as sign_in_rows
from tests.integration.test_profile_workspace_db import _remove_account, _rows
from tests.integration.test_sign_in_route_pins_db import PASSWORD
from utils.datetime import utcnow
from utils.logger import _RedactingStdlibFormatter

pytestmark = [pytest.mark.asyncio(loop_scope="session"), pytest.mark.timeout(120)]

VERSION = "2026-09"
NEWER = "2026-10"
HERE = "https://second.example.org"
ELSEWHERE = "https://third.example.net"
DEFAULT = "https://app.example.com"
AUTH = "/api/v1/auth"
ENTRY = replace(SECOND, self_signup=True, self_start=True, terms_version=VERSION)
OTHER = replace(THIRD, self_start=True)


class Google(OAuth2Manager):
    """Google: the address is the real one, a code stands for an identity."""

    def __init__(self) -> None:
        self.provider = "google"
        self.identities: dict[str, dict[str, Any]] = {}
        #: (redirect URI, client id, client secret) of every exchange.
        self.exchanges: list[tuple[str, str | None, str | None]] = []

    def code(self, sub: str, email: str, **claims: Any) -> str:
        code = f"code-{uuid4().hex}"
        self.identities[code] = {
            "sub": sub,
            "email": email,
            "email_verified": True,
            "name": "Name at Google",
            **claims,
        }
        return code

    def exchange_code_web(self, code: str, redirect_uri: str, client: Any = None) -> Credentials:
        self.exchanges.append(
            (redirect_uri, getattr(client, "client_id", None), getattr(client, "client_secret", ""))
        )
        if code not in self.identities:
            raise RuntimeError("invalid_grant")
        return Credentials(token=code)

    def get_user_info_web(self, credentials: Credentials) -> dict[str, Any]:
        # A code is good once.
        return self.identities.pop(credentials.token)


class Person:
    """An account with a Google identity, its browser and what Google is asked."""

    def __init__(self, journey: Journey, google: Google, sub: str) -> None:
        self.journey = journey
        self.google = google
        self.sub = sub
        self.browser = journey.browser

    @property
    def user_id(self) -> str:
        return self.journey.account.user_id

    def code(self, email: str | None = None) -> str:
        return self.google.code(self.sub, email or self.journey.account.email)

    async def begin(self, browser: httpx.AsyncClient | None = None, **query: str) -> str:
        """Press the button; the state of the sign-in."""
        answer = await (browser or self.browser).get(
            f"{AUTH}/google/login", params={"return_to": "/", **query}
        )
        assert answer.status_code == 303, answer.text
        return parse_qs(urlsplit(answer.headers["location"]).query)["state"][0]

    async def finish(
        self, state: str, code: str | None = None, browser: httpx.AsyncClient | None = None
    ) -> httpx.Response:
        params = {"state": state, "code": code or self.code()}
        return await (browser or self.browser).get(f"{AUTH}/google/callback", params=params)

    async def sign_in(self, code: str | None = None, **query: str) -> httpx.Response:
        return await self.finish(await self.begin(**query), code)

    async def confirm(self, accepted: str | None = VERSION) -> httpx.Response:
        return await self.browser.post(
            f"{AUTH}/profile-start/confirm", json={"accepted_terms": accepted}
        )

    def signed_in(self) -> bool:
        return SESSION_COOKIE_NAME in self.browser.cookies

    def records(self) -> list[tuple[str, str, str | None, bool]]:
        return record_rows(self.journey.world.sink.rows)

    async def access(self, user_id: str | None = None) -> dict[str, str]:
        async with self.journey.world.maker() as db:
            rows = await db.scalars(
                select(AccountHostProfile).where(
                    AccountHostProfile.user_id == (user_id or self.user_id)
                )
            )
            return {row.host_profile: row.started_via for row in rows}

    async def allow(self) -> None:
        async with self.journey.world.maker() as db:
            assert await add_account_host_profile(db, self.user_id, "second", via="operator")
            await db.commit()

    async def change(self, **values: Any) -> None:
        async with self.journey.world.maker() as db:
            await db.execute(update(User).where(User.user_id == self.user_id).values(**values))
            await db.commit()

    async def workspaces(self, user_id: str | None = None) -> int:
        found = await _rows(self.journey.world.maker, user_id or self.user_id)
        return len(found.live)

    async def nothing_happened(self, answer: httpx.Response, error: str) -> None:
        """The sign-in page of the profile, and no session, access row or workspace."""
        page = urlsplit(answer.headers["location"])
        assert (answer.status_code, f"{page.scheme}://{page.netloc}{page.path}") == (
            303,
            f"{HERE}/login",
        )
        assert parse_qs(page.query).get("error", ["cancelled"]) == [error]
        assert not self.signed_in()
        assert PROFILE_START_COOKIE not in self.browser.cookies
        assert await self.access() == {}
        assert await self.workspaces() == 0


@pytest_asyncio.fixture(loop_scope="session")
async def person(monkeypatch, journey: Journey) -> AsyncIterator[Person]:
    use_profiles(monkeypatch, ENTRY, OTHER)
    use_google_clients(monkeypatch, SECOND_GOOGLE, THIRD_GOOGLE)
    for name in ("GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET"):
        monkeypatch.setenv(name, "the-client-of-the-default-host")
    monkeypatch.setenv("GOOGLE_REDIRECT_URI", f"{DEFAULT}{AUTH}/google/callback")
    google = Google()
    monkeypatch.setattr(auth_routes, "_oauth2_manager", google)
    monkeypatch.setattr(auth_routes, "spawn_link_offer", MagicMock())
    for module in ("api.routes.auth", "services.security_notification_service"):
        monkeypatch.setattr(f"{module}.spawn_security_notification", MagicMock())
    sub = await journey.world.link(journey.account, "google")
    yield Person(journey, google, sub)


# --- an account that uses the profile --------------------------------------------------------


async def test_a_sign_in_of_an_account_that_has_access(person: Person) -> None:
    await person.allow()
    world = person.journey.world
    default_session = world.session(person.journey.account, "<default sid>")
    older = world.manager.create_session(
        {"sub": person.user_id, "user_id": person.user_id, "email": "x", "role": "user"},
        amr="pwd",
        host_profile="second",
        grant=await auth_routes.decide_session_grant(person.user_id, host_profile="second"),
    )

    config = (await person.browser.get(f"{AUTH}/config")).json()
    assert (config["google_oauth_enabled"], config["github_oauth_enabled"]) == (True, False)
    answer = await person.sign_in(return_to=f"{HERE}/notes")

    assert (answer.status_code, answer.headers["location"]) == (303, f"{HERE}/notes")
    assert person.google.exchanges == [
        (f"{HERE}{AUTH}/google/callback", SECOND_GOOGLE.client_id, SECOND_GOOGLE.client_secret)
    ]
    me = await person.browser.get(f"{AUTH}/me")
    assert (me.status_code, me.json()["user"]["email"]) == (200, person.journey.account.email)
    assert await person.workspaces() == 1
    assert me.json()["user"]["current_workspace_id"]
    assert person.records() == [("sign_in_succeeded", "google", None, True)]
    # Only the other session of this profile ended.
    assert world.manager.get_session(older, expected_profile="second") is None
    assert world.manager.get_session(default_session, expected_profile="default") is not None
    # The new session is none on the default host.
    async with person.journey.client(DEFAULT) as elsewhere:
        elsewhere.cookies.set(SESSION_COOKIE_NAME, person.browser.cookies[SESSION_COOKIE_NAME])
        assert (await elsewhere.get(f"{AUTH}/me")).status_code == 401


# --- the first use ---------------------------------------------------------------------------


@pytest.mark.parametrize("password_sign_in", [True, False])
async def test_the_first_use_needs_a_confirmation(
    monkeypatch, person: Person, password_sign_in
) -> None:
    set_password_login(monkeypatch, password_sign_in)
    world = person.journey.world
    before = await sign_in_rows(world, person.user_id)

    step = await person.sign_in(
        person.code(f"changed-{person.journey.account.email}"), accepted_terms=VERSION
    )

    assert step.headers["location"] == (
        f"{HERE}/login?profile_start_required=1&provider=google&return_to=%2F"
    )
    assert PROFILE_START_COOKIE in person.browser.cookies
    assert not person.signed_in()
    # Nothing at all was written: no access, name, address, sign-in time or acceptance.
    assert await sign_in_rows(world, person.user_id) == before
    assert (await person.access(), await person.workspaces()) == ({}, 0)
    assert person.records() == []

    preview = await person.browser.post(f"{AUTH}/profile-start/preview")
    assert (preview.status_code, preview.json()["terms_version"]) == (200, VERSION)
    confirmed = await person.confirm()
    assert (confirmed.status_code, confirmed.json()) == (200, {"redirect_url": "/"})
    assert person.signed_in()
    assert await person.access() == {"default": "implicit", "second": "start"}
    assert await person.workspaces() == 1
    assert person.records() == [("sign_in_succeeded", "google", None, True)]
    sid = person.browser.cookies[SESSION_COOKIE_NAME]
    session = world.manager.get_session(sid, expected_profile="second")
    assert session["amr"] == "oauth"
    assert world.manager.proven_at(sid, person.user_id) is None
    async with world.maker() as db:
        row = (
            await db.scalars(
                select(TermsAcceptance).where(TermsAcceptance.user_id == person.user_id)
            )
        ).one()
        assert (row.version, row.source, row.host_profile) == (VERSION, "start", "second")

    # Sent again, the ticket is spent; the next sign-in is an ordinary one.
    again = await person.confirm()
    assert (again.status_code, again.json()["error"]) == (400, "AUTH-316")
    ordinary = await person.sign_in()
    assert ordinary.headers["location"] == "/"


@pytest.mark.parametrize("origin", ["", HERE])
async def test_the_first_use_goes_on_to_the_authorize_request(person: Person, origin) -> None:
    """Byte for byte: nothing of the request of the client is lost or converted twice."""
    query = urlencode(
        {
            "response_type": "code",
            "client_id": "a-client",
            "redirect_uri": "https://client.example.test/cb?a=1&b=2",
            "state": "s+1/2== 100%25",
            "code_challenge": "c" * 43,
            "code_challenge_method": "S256",
        }
    )
    asked = f"{origin}/api/v1/oauth/authorize?{query}"
    step = await person.sign_in(return_to=asked)
    page = parse_qs(urlsplit(step.headers["location"]).query)
    assert (page["profile_start_required"], page["return_to"]) == (["1"], [asked])
    confirmed = await person.confirm()
    assert (confirmed.status_code, confirmed.json()) == (200, {"redirect_url": asked})


@pytest.mark.parametrize("target", [f"{DEFAULT}/notes", "//other.example.net/x"])
async def test_the_first_use_never_leads_to_another_host(person: Person, target) -> None:
    await person.sign_in(return_to=target)
    confirmed = await person.confirm()
    assert (confirmed.status_code, confirmed.json()) == (200, {"redirect_url": f"{HERE}/"})


async def test_a_first_use_that_is_not_confirmed_leaves_nothing(person: Person) -> None:
    await person.sign_in()
    redis = person.journey.world.redis
    (key,) = await redis.keys("profile_start:*")
    assert 0 < await redis.ttl(key) <= PROFILE_START_TTL
    await redis.delete(key)  # expired
    expired = await person.confirm()
    assert (expired.status_code, expired.json()["error"]) == (400, "AUTH-316")
    assert not person.signed_in()
    assert (await person.access(), await person.workspaces()) == ({}, 0)


async def test_newer_terms_keep_the_ticket(monkeypatch, person: Person) -> None:
    await person.sign_in()
    use_profiles(monkeypatch, replace(ENTRY, terms_version=NEWER), OTHER)
    stale = await person.confirm()
    assert (stale.status_code, stale.json()["error"]) == (409, "AUTH-317")
    assert await person.access() == {}
    assert (await person.confirm(NEWER)).status_code == 200


async def test_a_ticket_is_good_on_its_own_profile_only(person: Person) -> None:
    await person.sign_in()
    value = person.browser.cookies[PROFILE_START_COOKIE]
    async with person.journey.client(ELSEWHERE) as elsewhere:
        other = await elsewhere.post(
            f"{AUTH}/profile-start/confirm",
            json={"accepted_terms": None},
            headers={"cookie": f"{PROFILE_START_COOKIE}={value}"},
        )
    assert (other.status_code, other.json()["error"]) == (400, "AUTH-316")
    assert await person.access() == {}
    assert (await person.confirm()).status_code == 200
    assert set(await person.access()) == {"default", "second"}


async def test_an_account_that_changed_is_not_started(person: Person) -> None:
    """What an unlink and a password reset write on the account."""
    await person.sign_in()
    await person.change(provider_auto_link_blocked_at=utcnow())
    refused = await person.confirm()
    assert (refused.status_code, refused.json()["error"]) == (400, "AUTH-316")
    assert await person.access() == {}
    assert not person.signed_in()


async def test_a_password_ticket_needs_the_password_sign_in(monkeypatch, person: Person) -> None:
    step = await person.journey.sign_in()
    assert step.json()["profile_start_required"] is True
    set_password_login(monkeypatch, False)
    for path, body in (("preview", None), ("confirm", {"accepted_terms": VERSION})):
        refused = await person.browser.post(f"{AUTH}/profile-start/{path}", json=body)
        assert (refused.status_code, refused.json()["error"]) == (403, "AUTH-312")
    assert await person.access() == {}
    set_password_login(monkeypatch, True)
    assert (await person.confirm()).status_code == 200


async def test_a_google_ticket_needs_the_google_sign_in(monkeypatch, person: Person) -> None:
    await person.sign_in()
    use_google_clients(monkeypatch, THIRD_GOOGLE)
    refused = await person.confirm()
    assert (refused.status_code, refused.json()["error"]) == (400, "AUTH-316")
    assert await person.access() == {}


# --- what does not finish --------------------------------------------------------------------


async def test_cancelled_reused_and_failed(person: Person) -> None:
    state = await person.begin()
    cancelled = await person.browser.get(
        f"{AUTH}/google/callback", params={"state": state, "error": "access_denied"}
    )
    await person.nothing_happened(cancelled, "cancelled")
    assert person.google.exchanges == []

    await person.nothing_happened(await person.finish(state, "no-such-code"), "oauth_failed")
    # The state was used by the failed attempt.
    await person.nothing_happened(await person.finish(state), "oauth_expired")
    assert len(person.google.exchanges) == 1


async def test_a_state_and_a_code_are_used_once(person: Person) -> None:
    await person.allow()
    state, code = await person.begin(), person.code()
    assert (await person.finish(state, code)).headers["location"] == "/"
    sid = person.browser.cookies[SESSION_COOKIE_NAME]
    assert "error=oauth_expired" in (await person.finish(state, code)).headers["location"]
    assert "error=oauth_failed" in (await person.sign_in(code)).headers["location"]
    assert person.browser.cookies[SESSION_COOKIE_NAME] == sid


async def test_a_state_finishes_where_it_was_started(person: Person) -> None:
    await person.allow()
    code = person.code()
    async with (
        person.journey.client(DEFAULT) as default,
        person.journey.client(ELSEWHERE) as third,
    ):
        for start, others in (
            (person.browser, (default, third)),
            (default, (person.browser, third)),
            (third, (person.browser, default)),
        ):
            state = await person.begin(start)
            for other in others:
                refused = await person.finish(state, code, other)
                assert "error=oauth_expired" in refused.headers["location"]
                assert SESSION_COOKIE_NAME not in other.cookies
        assert person.google.exchanges == []
        # Still good at home, and on the default host with its own client.
        state = await person.begin(default)
        await person.finish(state, code, person.browser)
        done = await person.finish(state, code, default)
        assert SESSION_COOKIE_NAME in default.cookies, done.headers["location"]
        assert person.google.exchanges == [(f"{DEFAULT}{AUTH}/google/callback", None, "")]


async def test_another_browser_finishes_nothing(person: Person) -> None:
    await person.allow()
    state = await person.begin()
    async with person.journey.client(HERE) as stranger:
        refused = await person.finish(state, browser=stranger)
        assert refused.headers["location"] == (
            f"{HERE}/login?error=oauth_other_browser&provider=google"
        )
        assert SESSION_COOKIE_NAME not in stranger.cookies
    assert person.google.exchanges == []
    assert await person.workspaces() == 0


async def test_no_second_account_and_no_other_provider(person: Person) -> None:
    for path in ("google/login?add_account=true", "github/login", "github/callback?code=c&state=s"):
        answer = await person.browser.get(f"{AUTH}/{path}")
        assert (answer.status_code, answer.json()["error"]) == (404, "HTTP-404"), path


@pytest.mark.parametrize("ending", ["cancelled", "exchange", "state"])
async def test_a_sign_in_that_fails_keeps_the_open_session(person: Person, ending) -> None:
    await person.allow()
    await person.sign_in()
    sid = person.browser.cookies[SESSION_COOKIE_NAME]
    state = await person.begin()
    if ending == "cancelled":
        answer = await person.browser.get(
            f"{AUTH}/google/callback", params={"state": state, "error": "access_denied"}
        )
    else:
        answer = await person.finish("another" if ending == "state" else state, "no-such-code")
    assert urlsplit(answer.headers["location"]).path == "/login"
    assert SESSION_COOKIE_NAME not in answer.headers.get("set-cookie", "")
    assert person.browser.cookies[SESSION_COOKIE_NAME] == sid
    assert (await person.browser.get(f"{AUTH}/me")).status_code == 200


async def test_an_account_whose_access_ended_is_not_started_again(person: Person) -> None:
    await person.allow()
    async with person.journey.world.maker() as db:
        await db.execute(
            update(AccountHostProfile)
            .where(
                AccountHostProfile.user_id == person.user_id,
                AccountHostProfile.host_profile == "second",
            )
            .values(state="ended", ended_at=func.now())
        )
        await db.commit()

    answer = await person.sign_in(accepted_terms=VERSION)

    assert answer.headers["location"].startswith(f"{HERE}/login?error=profile_not_allowed")
    assert not person.signed_in()
    assert PROFILE_START_COOKIE not in person.browser.cookies
    assert await person.workspaces() == 0
    async with person.journey.world.maker() as db:
        states = await db.scalars(
            select(AccountHostProfile.state).where(
                AccountHostProfile.user_id == person.user_id,
                AccountHostProfile.host_profile == "second",
            )
        )
        assert list(states) == ["ended"]


async def test_parallel_requests_start_the_profile_once(person: Person) -> None:
    state = await person.begin()
    answers = await asyncio.gather(*(person.finish(state) for _ in range(2)))
    queries = sorted(urlsplit(answer.headers["location"]).query for answer in answers)
    assert queries[0] == "error=oauth_expired&provider=google"
    assert queries[1].startswith("profile_start_required=1&")
    assert len(await person.journey.world.redis.keys("profile_start:*")) == 1

    confirmed = await asyncio.gather(*(person.confirm() for _ in range(2)))
    assert sorted(answer.status_code for answer in confirmed) == [200, 400]
    assert await person.access() == {"default": "implicit", "second": "start"}
    assert await person.workspaces() == 1


# --- a new account ---------------------------------------------------------------------------


async def _account_of(person: Person, email: str) -> str | None:
    async with person.journey.world.maker() as db:
        return await db.scalar(select(User.user_id).where(User.email == email))


@pytest.mark.parametrize("accepted", [None, "2025-01"])
async def test_a_new_account_needs_the_terms_of_the_profile(
    monkeypatch, person: Person, accepted
) -> None:
    monkeypatch.setattr(get_settings(), "allow_registration", True)
    email = f"new-{uuid4().hex[:10]}@example.test"
    query = {"accepted_terms": accepted} if accepted else {}
    answer = await person.sign_in(
        person.google.code(f"g-{uuid4().hex}", email), return_to="/notes", **query
    )
    assert answer.headers["location"] == (
        f"{HERE}/login?error=terms_required&provider=google&return_to=%2Fnotes"
    )
    assert await _account_of(person, email) is None
    assert not person.signed_in()


@pytest.mark.parametrize(
    ("self_signup", "registration", "error"),
    [(False, True, "profile_not_allowed"), (True, False, "registration_disabled")],
)
async def test_a_new_account_that_is_not_admitted(
    monkeypatch, person: Person, self_signup, registration, error
) -> None:
    use_profiles(monkeypatch, replace(ENTRY, self_signup=self_signup))
    monkeypatch.setattr(get_settings(), "allow_registration", registration)
    email = f"new-{uuid4().hex[:10]}@example.test"
    answer = await person.sign_in(
        person.google.code(f"g-{uuid4().hex}", email), accepted_terms=VERSION
    )
    await person.nothing_happened(answer, error)
    assert await _account_of(person, email) is None


async def test_a_new_account_belongs_to_the_profile_only(monkeypatch, person: Person) -> None:
    monkeypatch.setattr(get_settings(), "allow_registration", True)
    sub, email = f"g-{uuid4().hex}", f"new-{uuid4().hex[:10]}@example.test"
    answer = await person.sign_in(person.google.code(sub, email), accepted_terms=VERSION)
    try:
        assert answer.headers["location"] == "/"
        assert person.signed_in()
        assert await person.access(sub) == {"second": "signup"}
        assert await person.workspaces(sub) == 1
        # The same identity opens nothing on the default host.
        async with person.journey.client(DEFAULT) as default:
            refused = await person.finish(
                await person.begin(default), person.google.code(sub, email), default
            )
            assert "error=profile_not_allowed" in refused.headers["location"]
            assert SESSION_COOKIE_NAME not in default.cookies
    finally:
        await _remove_account(person.journey.world.maker, sub)


@pytest.mark.parametrize("self_signup", [False, True])
@pytest.mark.parametrize("holder", ["moves", "is deleted"])
async def test_the_holder_of_the_address_goes_away_during_the_sign_in(
    monkeypatch, person: Person, holder, self_signup
) -> None:
    """The lookup found a holder; the account is created only where sign-up is offered."""
    use_profiles(monkeypatch, replace(ENTRY, self_signup=self_signup))
    monkeypatch.setattr(get_settings(), "allow_registration", True)
    maker = person.journey.world.maker
    email = f"held-{uuid4().hex[:10]}@example.test"
    other, sub = f"u-{uuid4().hex}", f"g-{uuid4().hex}"
    async with maker() as db:
        db.add(User(user_id=other, email=email, role="user"))
        await db.commit()
    gate = auth_routes.check_signup_access

    async def check(**kwargs: Any) -> Any:
        answer = await gate(**kwargs)
        if holder == "moves":
            async with maker() as db:
                await db.execute(
                    update(User).where(User.user_id == other).values(email=f"new-{email}")
                )
                await db.commit()
        else:
            await _remove_account(maker, other)
        return answer

    monkeypatch.setattr(auth_routes, "check_signup_access", check)
    try:
        answer = await person.sign_in(person.google.code(sub, email), accepted_terms=VERSION)
        if self_signup:
            assert answer.headers["location"] == "/"
            assert await person.access(sub) == {"second": "signup"}
        else:
            await person.nothing_happened(answer, "profile_not_allowed")
            assert await _account_of(person, email) is None
            assert await person.access(sub) == {}
            assert await _link_count(person, sub) == 0
    finally:
        await _remove_account(maker, sub)
        await _remove_account(maker, other)


async def test_an_identity_its_account_removed_is_told_so(monkeypatch, person: Person) -> None:
    """Also where no account can be created: it is no new one."""
    use_profiles(monkeypatch, replace(ENTRY, self_signup=False))
    async with person.journey.world.maker() as db:
        await db.execute(
            UserOAuthProvider.__table__.delete().where(UserOAuthProvider.oauth_sub == person.sub)
        )
        await db.commit()
    code = person.google.code(person.user_id, f"free-{uuid4().hex[:10]}@example.test")
    answer = await person.sign_in(code, accepted_terms=VERSION)
    await person.nothing_happened(answer, "provider_unlinked")


# --- an address match alone ------------------------------------------------------------------


async def _link_count(person: Person, sub: str) -> int:
    async with person.journey.world.maker() as db:
        found = await db.scalar(
            select(func.count())
            .where(UserOAuthProvider.oauth_sub == sub)
            .select_from(UserOAuthProvider)
        )
        return found or 0


@pytest.mark.parametrize(
    ("access", "columns", "claims", "error"),
    [
        # It may start the profile: still no ticket, no row and no link.
        ("start", {}, {"hd": "example.test"}, "profile_not_allowed"),
        ("allow", {"totp_enabled": True}, {"hd": "example.test"}, "email_in_use"),
        ("allow", {"role": "admin"}, {"hd": "example.test"}, "email_in_use"),
        ("allow", {"provider_auto_link_blocked_at": "now"}, {"hd": "example.test"}, "email_in_use"),
        # Google does not vouch for the mailbox.
        ("allow", {}, {}, "email_in_use"),
        ("allow", {}, {"hd": "example.test", "email_verified": False}, "email_in_use"),
        ("allow", {}, {"hd": "example.test"}, None),
    ],
)
async def test_the_address_of_an_account_gives_no_access(
    person: Person, access, columns, claims, error
) -> None:
    world = person.journey.world
    async with world.maker() as db:
        await db.execute(
            UserOAuthProvider.__table__.delete().where(UserOAuthProvider.oauth_sub == person.sub)
        )
        await db.commit()
    await person.change(**{k: utcnow() if v == "now" else v for k, v in columns.items()})
    if access == "allow":
        await person.allow()
    before = await person.access()
    sub = f"g-{uuid4().hex}"

    answer = await person.sign_in(
        person.google.code(sub, person.journey.account.email, **claims), accepted_terms=VERSION
    )

    assert await person.access() == before
    auth_routes.spawn_link_offer.assert_not_called()
    if error is None:
        # The existing rule: an account that already uses the profile gets it linked.
        assert answer.headers["location"] == "/"
        assert await _link_count(person, sub) == 1
        return
    assert answer.headers["location"].startswith(f"{HERE}/login?error={error}")
    assert not person.signed_in()
    assert PROFILE_START_COOKIE not in person.browser.cookies
    assert await _link_count(person, sub) == 0


# --- the logs --------------------------------------------------------------------------------


async def test_nothing_secret_is_logged(person: Person) -> None:
    sink = io.StringIO()
    handler = logging.StreamHandler(sink)
    handler.setFormatter(_RedactingStdlibFormatter(logging.Formatter("%(message)s")))
    root = logging.getLogger()
    root.addHandler(handler)
    try:
        with capture_logs() as logs:
            code = person.code()
            state = await person.begin()
            await person.finish(state, code)
            ticket = person.browser.cookies[PROFILE_START_COOKIE]
            await person.confirm()
            # What uvicorn prints for the callback.
            path = f"{AUTH}/google/callback?{urlencode({'state': state, 'code': code})}"
            root.warning('%s - "%s %s HTTP/%s" %d', "198.51.100.7:1", "GET", path, "1.1", 303)
    finally:
        root.removeHandler(handler)
    written = repr(logs) + sink.getvalue()
    assert "profile_start_confirmed" in written and "/google/callback?[REDACTED]" in written
    for secret in (
        code,
        state,
        ticket,
        person.browser.cookies[SESSION_COOKIE_NAME],
        SECOND_GOOGLE.client_secret,
        person.journey.account.email,
        PASSWORD,
    ):
        assert secret not in written
