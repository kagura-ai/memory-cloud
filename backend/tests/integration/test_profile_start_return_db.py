"""Back to the authorize request after the first start of a host profile, on PostgreSQL.

A browser without a session asks for the consent page of an additional profile, signs in
(with a second step when the account has one), confirms that it starts using the profile
and gets back to the same authorize address. Only the consent page answers the client.

The harness is the one of ``test_profile_front_contract_db.py``: the application with its
middleware, a browser with a cookie jar, and only routes the profile lists.

Run on a private database only (``REQUIRE_TEST_DATABASE=1 TEST_DATABASE_URL=...``).
"""
# ruff: noqa: F811 - the fixtures are imported

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import AsyncIterator
from dataclasses import dataclass, replace
from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, parse_qsl, quote, urlencode, urlsplit

import httpx
import pyotp
import pytest
import pytest_asyncio
from sqlalchemy import delete, func, select, update
from structlog.testing import capture_logs

from api.main import app
from api.routes import profile_start as start_routes
from api.routes.profile_start import register_profile_start_routes
from auth import sign_in_policy
from auth.recovery_codes import issue_codes
from auth.totp import generate_totp_secret
from models.account_host_profile import AccountHostProfile
from models.auth import OAuth2AuthorizationCode, User
from services import profile_start
from services.profile_start import PROFILE_START_COOKIE
from tests.auth._host_profiles import THIRD, use_profiles
from tests.auth._mfa_policy import set_policy
from tests.integration._oauth_profile_pins import CALLBACK
from tests.integration.test_mcp_profile_endpoint_db import BROWSER, ISSUER, Served
from tests.integration.test_profile_front_contract_db import (  # noqa: F401
    AUTH,
    ENTRY,
    NEWER,
    VERSION,
    Front,
    opened,
    served,
)
from tests.integration.test_sign_in_route_pins_db import PASSWORD_HASH
from utils.datetime import utcnow
from utils.encryption import get_encryptor

pytestmark = [pytest.mark.asyncio(loop_scope="session"), pytest.mark.timeout(120)]

ROOT = f"{BROWSER}/"
STEP = {"success": True, "mfa_required": False, "profile_start_required": True}
THIRD_ORIGIN = "https://third.example.net"
CONFIRM = f"{AUTH}/profile-start/confirm"
#: Values a second conversion, or a missing one, would change.
STATES = [
    "s+1/2==",
    "a b&c=d",
    "100%25 %2B",
    "x#fragment",
    "\u65e5\u672c\u8a9e",
    "https://client.example.test/?a=1&b=2",
]


@dataclass
class Starting:
    """An account that has not started the profile, its browser and an OAuth client."""

    served: Served
    front: Front

    @property
    def login_id(self) -> str:
        return f"{self.user_id}@example.test"

    @property
    def user_id(self) -> str:
        return self.served.second.world.user_id

    def asked(self, **params: str) -> str:
        """The authorize address the client sends the browser to."""
        second = self.served.second
        return BROWSER + second.world.authorize_url(second.web, **params)

    async def sent_to_sign_in(self, asked: str) -> str:
        """Open the consent page without a session: the ``return_to`` of the sign-in page."""
        away = await self.front.browser.get(asked)
        assert away.status_code == 307, away.text
        page = urlsplit(away.headers["location"])
        assert f"{page.scheme}://{page.netloc}{page.path}" == f"{BROWSER}/login"
        ((name, return_to),) = parse_qsl(page.query)
        assert name == "return_to"
        return return_to

    async def sign_in(self, return_to: str | None) -> None:
        step = await self.front.sign_in(self.login_id, return_to=return_to)
        assert (step.status_code, step.json()) == (200, STEP)
        assert not self.front.signed_in()

    async def kept_target(self) -> str | None:
        """The target in the stored ticket of this browser."""
        ticket = await profile_start.read_start_ticket(
            self.front.browser.cookies[PROFILE_START_COOKIE]
        )
        assert ticket is not None
        return ticket.return_to

    async def confirm(self, terms: str = VERSION) -> httpx.Response:
        return await self.front.browser.post(CONFIRM, json={"accepted_terms": terms})

    async def confirmed(self) -> str:
        """Where a successful confirmation sends the browser."""
        answer = await self.confirm()
        assert answer.status_code == 200, answer.text
        assert list(answer.json()) == ["redirect_url"]
        assert self.front.signed_in()
        return answer.json()["redirect_url"]

    async def refused(self) -> None:
        answer = await self.confirm()
        assert (answer.status_code, answer.json()["error"]) == (400, "AUTH-316")

    async def set_account(self, **values: Any) -> None:
        async with self.served.second.world.maker() as db:
            await db.execute(update(User).where(User.user_id == self.user_id).values(**values))
            await db.commit()

    async def count(self, model: Any) -> int:
        async with self.served.second.world.maker() as db:
            found = await db.scalar(
                select(func.count()).select_from(model).where(model.user_id == self.user_id)
            )
        return int(found or 0)

    async def started(self) -> int:
        """Rows of the account for the profile."""
        async with self.served.second.world.maker() as db:
            rows = await db.scalars(
                select(AccountHostProfile.host_profile).where(
                    AccountHostProfile.user_id == self.user_id
                )
            )
            return list(rows).count("second")

    async def unstart(self) -> None:
        async with self.served.second.world.maker() as db:
            await db.execute(
                delete(AccountHostProfile).where(AccountHostProfile.user_id == self.user_id)
            )
            await db.commit()

    async def answer_consent(self, address: str, confirm: str = "yes") -> dict[str, str]:
        """Open the consent page at ``address`` and answer it: what the client receives."""
        shown = await self.front.browser.get(address)
        assert shown.status_code == 200, shown.text
        csrf = re.search(r'name="csrf_token"\s+value="([^"]+)"', shown.text)
        assert csrf is not None
        # Neither the start nor the page issued a code.
        assert await self.count(OAuth2AuthorizationCode) == 0
        answer = await self.front.browser.post(
            address, data={"confirm": confirm, "csrf_token": csrf.group(1)}
        )
        assert answer.status_code == 303, answer.text
        back = urlsplit(answer.headers["location"])
        assert f"{back.scheme}://{back.netloc}{back.path}" == CALLBACK
        return dict(parse_qsl(back.query))


@pytest_asyncio.fixture(loop_scope="session")
async def starting(served: Served, monkeypatch) -> AsyncIterator[Starting]:
    monkeypatch.setattr(app.router, "routes", list(app.router.routes))
    settings: Any = SimpleNamespace(host_profile_list=(ENTRY,))
    assert register_profile_start_routes(app, settings) is True
    async with opened() as front:
        built = Starting(served, front)
        await built.unstart()
        yield built


# --- the whole way -------------------------------------------------------------------------------


@pytest.mark.parametrize("proof", ["password", "code", "recovery code"])
async def test_from_the_consent_page_over_the_start_and_back(starting: Starting, proof) -> None:
    secret = generate_totp_secret()
    codes, hashes = issue_codes()
    if proof != "password":
        await starting.set_account(
            totp_enabled=True,
            totp_secret=get_encryptor().encrypt(secret),
            totp_recovery_hashes=hashes,
        )
    asked = starting.asked()
    return_to = await starting.sent_to_sign_in(asked)
    assert return_to == asked

    if proof == "password":
        await starting.sign_in(return_to)
    else:
        step = await starting.front.sign_in(starting.login_id, return_to=return_to)
        assert step.json()["mfa_required"] is True
        verified = await starting.front.browser.post(
            f"{AUTH}/mfa/verify",
            params={"return_to": return_to},
            json={
                "mfa_session_token": step.json()["mfa_session_token"],
                "totp_code": pyotp.TOTP(secret).now() if proof == "code" else codes[0],
            },
        )
        assert (verified.status_code, verified.json()) == (200, STEP)

    # The preview says nothing about the target.
    preview = await starting.front.browser.post(f"{AUTH}/profile-start/preview")
    assert sorted(preview.json()) == ["expires_at", "terms_version"]

    target = await starting.confirmed()
    assert target == asked
    back = await starting.answer_consent(target)
    assert sorted(back) == ["code", "state"]
    assert back["state"] == "client-state"


async def test_a_denial_after_the_start(starting: Starting) -> None:
    await starting.sign_in(await starting.sent_to_sign_in(starting.asked()))
    back = await starting.answer_consent(await starting.confirmed(), confirm="no")
    assert (back["error"], back["state"]) == ("access_denied", "client-state")
    assert await starting.count(OAuth2AuthorizationCode) == 0


@pytest.mark.parametrize("state", STATES)
async def test_the_parameters_arrive_as_they_were_sent(starting: Starting, state: str) -> None:
    asked = starting.asked(state=state)
    await starting.sign_in(await starting.sent_to_sign_in(asked))
    target = await starting.confirmed()
    assert target == asked
    assert (await starting.answer_consent(target))["state"] == state


async def test_a_parameter_sent_twice_stays_twice(starting: Starting) -> None:
    asked = f"{starting.asked()}&{urlencode({'ui_locales': 'ja'})}&ui_locales=en"
    await starting.sign_in(await starting.sent_to_sign_in(asked))
    target = await starting.confirmed()
    assert target == asked
    assert parse_qs(urlsplit(target).query)["ui_locales"] == ["ja", "en"]


# --- cancelled, expired, replaced ------------------------------------------------------------------


async def test_a_start_that_is_cancelled(starting: Starting) -> None:
    await starting.sign_in(starting.asked())
    assert await starting.started() == 0
    assert (await starting.front.browser.post(f"{AUTH}/logout")).status_code == 200
    await starting.refused()
    assert await starting.started() == 0
    assert not starting.front.signed_in()

    # The next sign-in names no target: nothing is left of the one before.
    await starting.sign_in(None)
    assert await starting.confirmed() == ROOT


async def test_a_start_that_expired(starting: Starting, monkeypatch) -> None:
    asked = starting.asked()
    await starting.sign_in(asked)
    later = utcnow() + timedelta(seconds=601)
    with monkeypatch.context() as patched:
        patched.setattr(profile_start, "utcnow", lambda: later)
        await starting.refused()
    assert await starting.started() == 0

    await starting.sign_in(asked)
    assert await starting.confirmed() == asked


async def test_a_second_tab_replaces_the_account_and_the_target_together(
    starting: Starting,
) -> None:
    """Two tabs, two accounts, one cookie: the last sign-in counts, as a whole."""
    world = starting.served.second.world
    other = f"{starting.user_id}-other"
    async with world.maker() as db:
        db.add(
            User(
                user_id=other,
                email=f"{other}@example.test",
                role="user",
                password_hash=PASSWORD_HASH,
                email_verified_at=utcnow(),
            )
        )
        await db.commit()
    try:
        first, second = starting.asked(state="first"), starting.asked(state="second")
        step = await starting.front.sign_in(f"{other}@example.test", return_to=first)
        assert step.json() == STEP
        await starting.sign_in(second)

        assert await starting.confirmed() == second
        assert (await starting.front.user())["email"] == starting.login_id
        # The other tab finds no start of its own, and its account started nothing.
        await starting.refused()
        async with world.maker() as db:
            rows = await db.scalars(
                select(AccountHostProfile).where(AccountHostProfile.user_id == other)
            )
            assert list(rows) == []
    finally:
        async with world.maker() as db:
            await db.execute(delete(User).where(User.user_id == other))
            await db.commit()


# --- other hosts -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "target",
    [
        "https://app.example.org/workspace/dashboard",
        f"{THIRD_ORIGIN}/api/v1/oauth/authorize?client_id=x",
        f"{ISSUER}/api/v1/oauth/authorize?client_id=x",
        CALLBACK,
        "//other.example.test/x",
        "/\\other.example.test",
        f"{BROWSER}//other.example.test",
        f"{BROWSER}@other.example.test/",
        "javascript:alert(1)",
    ],
)
async def test_a_target_elsewhere_is_not_kept(starting: Starting, target: str) -> None:
    await starting.sign_in(target)
    # Judged before it is stored; the confirmation judges what was kept once more.
    assert await starting.kept_target() is None
    assert await starting.confirmed() == ROOT


async def test_the_start_of_one_profile_is_none_on_another(starting: Starting, monkeypatch) -> None:
    use_profiles(monkeypatch, ENTRY, replace(THIRD, self_start=True))
    asked = starting.asked()
    await starting.sign_in(asked)
    value = starting.front.browser.cookies[PROFILE_START_COOKIE]
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url=THIRD_ORIGIN
    ) as elsewhere:
        answer = await elsewhere.post(
            CONFIRM, json={}, headers={"cookie": f"{PROFILE_START_COOKIE}={value}"}
        )
    assert (answer.status_code, answer.json()["error"]) == (400, "AUTH-316")
    assert await starting.confirmed() == asked


@pytest.mark.parametrize(("length", "kept"), [(8192, True), (8193, False)])
async def test_the_longest_target(starting: Starting, length: int, kept: bool) -> None:
    target = f"{BROWSER}/notes?x=".ljust(length, "a")
    await starting.sign_in(target)
    assert await starting.kept_target() == (target if kept else None)
    assert await starting.confirmed() == (target if kept else ROOT)


# --- terms, twice, no session ------------------------------------------------------------------------


async def test_the_terms_change_before_the_confirmation(starting: Starting, monkeypatch) -> None:
    asked = starting.asked()
    await starting.sign_in(asked)
    use_profiles(monkeypatch, replace(ENTRY, terms_version=NEWER))
    answer = await starting.confirm(VERSION)
    assert (answer.status_code, answer.json()["error"]) == (409, "AUTH-317")
    assert await starting.started() == 0
    preview = await starting.front.browser.post(f"{AUTH}/profile-start/preview")
    assert preview.json()["terms_version"] == NEWER
    answer = await starting.confirm(NEWER)
    assert (answer.status_code, answer.json()) == (200, {"redirect_url": asked})


async def test_a_confirmation_sent_twice(starting: Starting) -> None:
    asked = starting.asked()
    await starting.sign_in(asked)
    answers = await asyncio.gather(starting.confirm(), starting.confirm())
    assert sorted(answer.status_code for answer in answers) == [200, 400]
    bodies = {answer.status_code: answer.json() for answer in answers}
    assert bodies[200] == {"redirect_url": asked}
    assert bodies[400]["error"] == "AUTH-316"
    assert asked not in str(bodies[400])
    assert await starting.started() == 1


async def test_no_session_after_the_start(starting: Starting, monkeypatch) -> None:
    asked = starting.asked()
    await starting.sign_in(asked)
    with monkeypatch.context() as down:
        down.setattr(
            start_routes, "_write_started_session", AsyncMock(side_effect=ConnectionError("down"))
        )
        answer = await starting.confirm()
    assert answer.status_code == 503
    assert "redirect_url" not in answer.json()
    assert not starting.front.signed_in()
    assert await starting.started() == 1

    # An ordinary sign-in now, and the same way back.
    entered = await starting.front.sign_in(starting.login_id, return_to=asked)
    assert (entered.status_code, entered.json()["redirect_url"]) == (200, asked)


# --- a second step that is not set up ----------------------------------------------------------------


async def test_a_held_session_says_so_before_the_target_is_opened(
    starting: Starting, monkeypatch
) -> None:
    """``REQUIRE_MFA_FOR_PASSWORD`` covers an account without a second step.

    The start opens a session that is held, and the authorize address answers it with a
    page, not with the way back to the sign-in page. The front can say so earlier: it
    asks ``/auth/me`` first (docs/deployment.md, "The web front of a host profile").
    """
    set_policy(monkeypatch, "all")
    monkeypatch.setattr(sign_in_policy, "_policy_db", starting.served.second.world.maker)
    asked = starting.asked()
    await starting.sign_in(asked)
    target = await starting.confirmed()
    assert target == asked

    assert (await starting.front.user())["mfa_enrolment_required"] is True
    shown = await starting.front.browser.get(target)
    assert (shown.status_code, "location" in shown.headers) == (403, False)
    assert "<h1>Set up a second factor</h1>" in shown.text
    assert await starting.count(OAuth2AuthorizationCode) == 0
    terms = await starting.front.browser.post("/api/v1/me/terms-acceptance", json={"version": "x"})
    assert (terms.status_code, terms.json()["error"]) == (403, "AUTH-311")

    # The same answers after an ordinary sign-in.
    entered = await starting.front.sign_in(starting.login_id, return_to=asked)
    assert (entered.status_code, entered.json()["redirect_url"]) == (200, asked)
    assert (await starting.front.user())["mfa_enrolment_required"] is True
    assert (await starting.front.browser.get(asked)).status_code == 403

    # With a second step set up elsewhere the same address leads to the sign-in page
    # once more, and a new sign-in asks for the step and goes on.
    secret = generate_totp_secret()
    await starting.set_account(totp_enabled=True, totp_secret=get_encryptor().encrypt(secret))
    assert await starting.sent_to_sign_in(asked) == asked
    step = await starting.front.sign_in(starting.login_id, return_to=asked)
    verified = await starting.front.browser.post(
        f"{AUTH}/mfa/verify",
        params={"return_to": asked},
        json={
            "mfa_session_token": step.json()["mfa_session_token"],
            "totp_code": pyotp.TOTP(secret).now(),
        },
    )
    assert (verified.status_code, verified.json()["redirect_url"]) == (200, asked)
    assert (await starting.front.user())["mfa_enrolment_required"] is False
    assert sorted(await starting.answer_consent(asked)) == ["code", "state"]


# --- the log -----------------------------------------------------------------------------------------


async def test_no_line_carries_the_request(starting: Starting, caplog) -> None:
    asked = starting.asked(state="state-of-the-client")
    caplog.set_level(logging.DEBUG)
    with capture_logs() as lines:
        await starting.sign_in(await starting.sent_to_sign_in(asked))
        value = starting.front.browser.cookies[PROFILE_START_COOKIE]
        code = (await starting.answer_consent(await starting.confirmed()))["code"]
    assert {"profile_start_ticket_issued", "profile_start_signed_in"} <= {
        line["event"] for line in lines
    }
    challenge = dict(parse_qsl(urlsplit(asked).query))["code_challenge"]
    # The client of this test logs the addresses it asks for.
    library = [record for record in caplog.records if not record.name.startswith("http")]
    written = repr(lines) + "\n".join(record.getMessage() for record in library)
    for secret in ("state-of-the-client", challenge, value, code, asked, quote(asked, safe="")):
        assert secret not in written
