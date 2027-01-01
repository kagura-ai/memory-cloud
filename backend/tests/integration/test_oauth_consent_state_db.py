"""A consent page beside a change of what it showed, on PostgreSQL (#3413).

An additional host profile through the application: the settings of a client
change while its page is open or its code is pending, a connection is revoked
while a page is open, and an approval meets a revocation on the owner's row.

Run on a private database only (``REQUIRE_TEST_DATABASE=1 TEST_DATABASE_URL=...``).
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import delete, select, update

from api.routes import auth as auth_routes
from api.routes.password import _session_revoker
from auth import oauth2_server
from auth.password import hash_password
from auth.session import get_session_manager
from models.auth import OAuth2AuthorizationCode, OAuth2Client, OAuth2Token, User
from services.oauth_grant_revocation import (
    revoke_grant,
    revoke_grant_sync,
    revoke_oauth_grants_sync,
)
from services.password_account_service import PasswordAccountService
from tests.api.test_oauth_consent_state_routes import PageForms
from tests.auth._host_profiles import SECOND, use_profiles
from tests.auth._oauth_server_layer import USER_ID, OAuthRows, client_id_of
from tests.integration._oauth_profile_pins import CALLBACK, CLIENT_SECRET, EXPECTED, VERIFIER
from tests.integration.test_oauth_client_profile_pins_db import (
    client_row,
    configure,
    deployment_entry,
    start,
)
from tests.integration.test_oauth_google_connected_apps_db import _wait_for_lock_waiters
from tests.integration.test_oauth_host_profile_walk_db import world
from tests.integration.test_oauth_profile_authorize_db import ACCESS, Second, second
from tests.integration.test_oauth_unknown_row_pins_db import pg_rows
from utils.datetime import utcnow

pytestmark = [pytest.mark.asyncio(loop_scope="session"), pytest.mark.timeout(120)]

#: Shared fixtures.
__all__ = ["pg_rows", "second", "world"]

OTHER_CALLBACK = "https://client.example.test/other"
NEW_SECRET = "another-client-secret-of-the-tests"
NEW_PASSWORD = "New-Password-456!"
SCOPE = "memory:read"

#: What the settings entry of the client can change to.
CHANGES: dict[str, dict[str, Any]] = {
    "client_name": {"client_name": "Another Connector"},
    "redirect_uris": {"redirect_uris": [CALLBACK, OTHER_CALLBACK]},
    "scope": {"scope": SCOPE},
    "token_endpoint_auth_method": {"token_endpoint_auth_method": "client_secret_basic"},
    "client_secret_sha256": {
        "client_secret_sha256": hashlib.sha256(NEW_SECRET.encode()).hexdigest()
    },
}


@dataclass
class Page:
    """An open consent page: the address and the token of its form."""

    action: str
    token: str


@dataclass
class Connector:
    """A client of the deployment settings on ``second``, and its settings entry."""

    second: Second  # noqa: F811
    client_id: str
    monkeypatch: pytest.MonkeyPatch
    entry: dict[str, Any] = field(default_factory=dict)

    async def sync(self, **values: Any) -> list[Any]:
        """The process starts with the changed entry; what the sync wrote."""
        self.entry = {
            **deployment_entry(self.client_id, CLIENT_SECRET, host_profile="second"),
            **self.entry,
            **values,
        }
        configure(self.monkeypatch, self.entry)
        _statements, results = await start(self.second.world, self.monkeypatch)
        return [result.updated for result in results]

    async def page(self) -> Page:
        world = self.second.world  # noqa: F811
        answer = await world.request(
            "GET", world.authorize_url(self.client_id, scope=SCOPE), headers=self.second.cookie
        )
        assert answer.status_code == 200, answer.text
        action, fields = PageForms(answer.text).forms[-1]
        return Page(action, fields["csrf_token"])

    async def answer(self, page: Page, confirm: str = "yes") -> Any:
        return await self.second.world.request(
            "POST",
            page.action,
            headers=self.second.cookie,
            data={"confirm": confirm, "csrf_token": page.token},
        )

    async def approve(self, page: Page) -> dict[str, list[str]]:
        """What the answer to an approval hands to the client."""
        answer = await self.answer(page)
        assert answer.status_code == 303, answer.text
        address = urlsplit(answer.headers["location"])
        assert f"{address.scheme}://{address.netloc}{address.path}" == CALLBACK
        return parse_qs(address.query)

    async def code(self) -> str:
        return (await self.approve(await self.page()))["code"][0]

    async def exchange(self, code: str, secret: str = CLIENT_SECRET) -> dict[str, Any]:
        return await self.second.call(
            "token",
            self.client_id,
            client_secret=secret,
            grant_type="authorization_code",
            code=code,
            redirect_uri=CALLBACK,
            code_verifier=VERIFIER,
        )

    async def connect(self) -> dict[str, Any]:
        issued = await self.exchange(await self.code())
        assert issued["status"] == 200, issued
        return issued

    async def refresh(self, token: str) -> dict[str, Any]:
        return await self.second.call(
            "token",
            self.client_id,
            client_secret=CLIENT_SECRET,
            grant_type="refresh_token",
            refresh_token=token,
        )

    async def codes(self) -> list[Any]:
        return await self.second.rows(OAuth2AuthorizationCode, self.client_id)

    async def tokens(self) -> list[Any]:
        return await self.second.rows(OAuth2Token, self.client_id)


@pytest_asyncio.fixture(loop_scope="session")
async def connector(second: Second, monkeypatch) -> Connector:  # noqa: F811
    client_id = f"connector-{uuid4().hex[:12]}"
    second.created.append(client_id)
    # The store the sessions of the account are ended in.
    monkeypatch.setattr(auth_routes, "_session_manager", get_session_manager())
    built = Connector(second, client_id, monkeypatch)
    assert await built.sync() == [{}]
    return built


def _later(monkeypatch: pytest.MonkeyPatch, seconds: int = 2) -> None:
    """The clock of the pages goes on: times are compared in whole seconds."""
    monkeypatch.setattr("auth.consent_csrf.utcnow", lambda: utcnow() + timedelta(seconds=seconds))


def _is_the_stale_page(answer: Any) -> None:
    assert answer.status_code == 400
    assert "location" not in answer.headers
    assert "This consent page can no longer be used." in answer.text


REFUSED = {
    "error": ["access_denied"],
    "error_description": ["The consent page is no longer valid."],
    "state": ["client-state"],
}


# --- a page is open while the client changes ----------------------------------------------


@pytest.mark.parametrize("confirm", ["yes", "no"])
@pytest.mark.parametrize("changed", CHANGES)
async def test_a_page_of_the_earlier_settings_is_refused(
    connector: Connector, changed: str, confirm: str
) -> None:
    page = await connector.page()
    before = await client_row(connector.second.world, connector.client_id)

    updated = await connector.sync(**CHANGES[changed])

    after = await client_row(connector.second.world, connector.client_id)
    if changed == "client_secret_sha256":  # the row holds nothing of the secret
        assert (updated, after) == ([{}], before)
    else:
        assert updated == [{connector.client_id: (changed,)}]
    _is_the_stale_page(await connector.answer(page, confirm))
    assert await connector.codes() == []
    assert "code" in await connector.approve(await connector.page())


@pytest.mark.parametrize("change", ["redirect_uri", "profile", "entry"])
async def test_a_page_whose_redirect_uri_is_no_longer_accepted(
    connector: Connector, change: str
) -> None:
    page = await connector.page()
    if change == "redirect_uri":
        await connector.sync(redirect_uris=[OTHER_CALLBACK])
    elif change == "profile":
        await connector.sync(host_profile="default")
    else:
        configure(connector.monkeypatch)
    answer = await connector.answer(page)
    assert (answer.status_code, "location" in answer.headers) == (400, False)
    assert "Attempted redirect_uri" in answer.text
    assert await connector.codes() == []


async def test_a_start_without_a_change_keeps_the_page_and_the_code(connector: Connector) -> None:
    page = await connector.page()
    assert await connector.sync() == [{}]
    sent = await connector.approve(page)
    assert await connector.sync() == [{}]
    assert (await connector.exchange(sent["code"][0]))["status"] == 200


# --- a page is open while a connection ends -------------------------------------------------


async def test_a_page_opened_before_a_revocation_gives_no_code(
    connector: Connector, monkeypatch: pytest.MonkeyPatch
) -> None:
    await connector.connect()
    page = await connector.page()
    (token,) = await connector.tokens()
    world = connector.second.world  # noqa: F811
    async with world.maker() as session:
        ended = await revoke_grant(
            session, world.user_id, host_profile="second", grant_id=token.grant_id
        )
        await session.commit()
    assert ended == 1

    assert await connector.approve(page) == REFUSED
    assert await connector.codes() == []

    _later(monkeypatch)
    assert "code" in await connector.approve(await connector.page())


async def _password_link(connector: Connector, purpose: str) -> str:
    """The token of a link the account asked for."""
    world = connector.second.world  # noqa: F811
    email = AsyncMock()
    email.send_password_setup = AsyncMock(return_value=True)
    async with world.maker() as session:
        await session.execute(
            update(User)
            .where(User.user_id == world.user_id)
            .values(
                email_verified_at=utcnow(),
                password_hash=None if purpose == "set-up" else hash_password("Old-Password-123!"),
            )
        )
        await session.commit()
        service = PasswordAccountService(session, email_service=email)
        if purpose == "set-up":
            await service.request_setup(user_id=world.user_id)
            url = email.send_password_setup.await_args.kwargs["setup_url"]
        else:
            pending = await service.request_reset(email=f"{world.user_id}@example.test")
            assert pending is not None
            url = pending.reset_url
    return parse_qs(urlsplit(url).query)["token"][0]


async def _set_up_a_password(connector: Connector) -> None:
    """In the browser of the page: its session is kept."""
    link = await _password_link(connector, "set-up")
    async with connector.second.world.maker() as session:
        await PasswordAccountService(session).complete_setup(
            raw_token=link,
            new_password=NEW_PASSWORD,
            revoke_sessions=_session_revoker(keep_session_id=connector.second.sid),
        )


async def test_a_page_opened_before_a_password_set_up_gives_no_code(connector: Connector) -> None:
    await connector.connect()
    page = await connector.page()
    await _set_up_a_password(connector)
    (token,) = await connector.tokens()
    assert token.revoked is True

    assert await connector.approve(page) == REFUSED
    assert await connector.codes() == []


async def test_without_a_connection_a_page_opened_before_a_set_up_is_accepted(
    connector: Connector,
) -> None:
    # Accepted: no connection existed, and the approving session made the set-up.
    page = await connector.page()
    pending = await connector.code()
    await _set_up_a_password(connector)
    assert await connector.codes() == []
    assert (await connector.exchange(pending))["error"] == "invalid_grant"

    assert "code" in await connector.approve(page)


async def test_a_page_opened_before_a_password_reset_has_no_session(connector: Connector) -> None:
    await connector.connect()
    page = await connector.page()
    link = await _password_link(connector, "reset")
    async with connector.second.world.maker() as session:
        await PasswordAccountService(session).complete_reset(
            raw_token=link,
            new_password=NEW_PASSWORD,
            revoke_sessions=_session_revoker(keep_session_id=None),
        )
    answer = await connector.answer(page)
    assert (answer.status_code, answer.json()["error"]) == (401, "AUTH-001")
    assert await connector.codes() == []


async def test_two_open_pages_give_two_connections(connector: Connector) -> None:
    pages = [await connector.page() for _ in range(2)]
    codes = [(await connector.approve(page))["code"][0] for page in pages]
    assert len({row.grant_id for row in await connector.codes()}) == 2
    assert [(await connector.exchange(code))["status"] for code in codes] == [200, 200]
    assert len({row.grant_id for row in await connector.tokens()}) == 2


# --- a code or a connection exists while the client changes ---------------------------------


@pytest.mark.parametrize("changed", [name for name in CHANGES if name != "client_secret_sha256"])
async def test_a_code_approved_before_a_change_is_not_exchanged(
    connector: Connector, changed: str
) -> None:
    code = await connector.code()
    await connector.sync(**CHANGES[changed])
    if changed == "token_endpoint_auth_method":  # back to the method the tests present
        await connector.sync(token_endpoint_auth_method="client_secret_post")

    refused = await connector.exchange(code)

    unknown = await connector.exchange("no-such-code")
    assert refused == unknown
    assert (refused["status"], refused["error"]) == (400, "invalid_grant")
    assert len(await connector.codes()) == 1
    assert await connector.tokens() == []


async def test_a_changed_secret_does_not_refuse_a_code(connector: Connector) -> None:
    code = await connector.code()
    assert await connector.sync(**CHANGES["client_secret_sha256"]) == [{}]
    assert (await connector.exchange(code))["error"] == "invalid_client"
    assert (await connector.exchange(code, NEW_SECRET))["status"] == 200


async def test_a_connection_survives_a_change(connector: Connector) -> None:
    issued = await connector.connect()
    await connector.sync(**CHANGES["client_name"])
    renewed = await connector.refresh(issued["refresh_token"])
    assert renewed["status"] == 200, renewed


async def test_a_connection_takes_the_narrower_scope(connector: Connector) -> None:
    world = connector.second.world  # noqa: F811
    url = world.authorize_url(connector.client_id)
    form = await connector.second.form(connector.client_id, url)
    sent = await connector.approve(Page(url, form["csrf_token"]))
    issued = await connector.exchange(sent["code"][0])
    assert issued["scope"] == "memory:read memory:write"
    await connector.sync(scope="memory:read")
    renewed = await connector.refresh(issued["refresh_token"])
    assert (renewed["status"], renewed["scope"]) == (200, "memory:read")


# --- an approval and a revocation at the same time ------------------------------------------

WEB = client_id_of("web", "second")


@pytest.fixture
def oauth(pg_rows: OAuthRows, monkeypatch: pytest.MonkeyPatch) -> OAuthRows:  # noqa: F811
    use_profiles(monkeypatch, SECOND)
    return pg_rows


@pytest.fixture
def consent(oauth: OAuthRows) -> tuple[datetime, str]:
    """A page that was opened a minute ago."""
    return utcnow().replace(microsecond=0) - timedelta(minutes=1), oauth.client_state(WEB)


def _handed_on(answer: Any) -> dict[str, list[str]]:
    return parse_qs(urlsplit(answer.location).query)


Revocation = Callable[[Any], Any]


def _revocations(oauth: OAuthRows) -> dict[str, Revocation]:
    """The two ways to end the one connection the account has."""
    grant = oauth.grant("second")
    assert grant.grant_id is not None
    grant_id = grant.grant_id
    return {
        "grant": lambda db: revoke_grant_sync(
            db, USER_ID, host_profile="second", grant_id=grant_id
        ),
        "reset": lambda db: revoke_oauth_grants_sync(db, USER_ID),
    }


@pytest.mark.parametrize("kind", ["grant", "reset"])
def test_an_approval_after_a_revocation_with_the_session_still_live(
    oauth: OAuthRows, consent: tuple[datetime, str], kind: str
) -> None:
    with oauth.factory() as db:
        _revocations(oauth)[kind](db)
        db.commit()
    assert _handed_on(oauth.approve("second", consent=consent)) == REFUSED
    assert oauth.all(OAuth2AuthorizationCode) == []


@pytest.mark.parametrize("kind", ["grant", "reset"])
def test_an_approval_that_waited_for_a_revocation_is_refused(
    oauth: OAuthRows, consent: tuple[datetime, str], kind: str
) -> None:
    revoke = _revocations(oauth)[kind]
    with oauth.factory() as holder, ThreadPoolExecutor(max_workers=1) as executor:
        revoke(holder)
        approval = executor.submit(oauth.approve, "second", consent=consent)
        _wait_for_lock_waiters(oauth, 1)
        holder.commit()
        answer = approval.result(timeout=30)
    assert _handed_on(answer) == REFUSED
    assert oauth.all(OAuth2AuthorizationCode) == []


@pytest.mark.parametrize("change", ["renamed", "deleted"])
def test_an_approval_that_waited_while_the_client_changed(
    oauth: OAuthRows, consent: tuple[datetime, str], change: str
) -> None:
    with oauth.factory() as holder, ThreadPoolExecutor(max_workers=1) as executor:
        holder.execute(select(User.user_id).where(User.user_id == USER_ID).with_for_update())
        approval = executor.submit(oauth.approve, "second", consent=consent)
        _wait_for_lock_waiters(oauth, 1)
        with oauth.factory() as other:
            this_client = OAuth2Client.client_id == WEB
            if change == "renamed":
                other.execute(update(OAuth2Client).where(this_client).values(client_name="Another"))
            else:
                other.execute(delete(OAuth2Client).where(this_client))
            other.commit()
        holder.rollback()
        answer = approval.result(timeout=30)
    assert _handed_on(answer) == REFUSED
    assert oauth.log.named("authorization_code_refused") == [
        {"client_id": WEB, "user_id": USER_ID, "reason": "client_changed"}
    ]
    assert oauth.all(OAuth2AuthorizationCode) == []


@pytest.mark.parametrize("kind", ["grant", "reset"])
def test_a_revocation_that_waited_for_an_approval(
    oauth: OAuthRows, consent: tuple[datetime, str], monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    revoke = _revocations(oauth)[kind]
    asked = oauth2_server.grant_revoked_since_sync
    started: list[Future[None]] = []

    def run() -> None:
        with oauth.factory() as db:
            revoke(db)
            db.commit()

    with ThreadPoolExecutor(max_workers=1) as executor:

        def ask(*args: Any, **kwargs: Any) -> bool:
            # The approval holds the owner's row here.
            found = asked(*args, **kwargs)
            started.append(executor.submit(run))
            _wait_for_lock_waiters(oauth, 1)
            return found

        monkeypatch.setattr(oauth2_server, "grant_revoked_since_sync", ask)
        answer = oauth.approve("second", consent=consent)
        (revocation,) = started
        revocation.result(timeout=30)

    assert "code" in _handed_on(answer)
    # The new code is a connection of its own: the end of another one leaves it, and a
    # reset ends them all.
    assert len(oauth.all(OAuth2AuthorizationCode)) == (1 if kind == "grant" else 0)
    assert [row.revoked for row in oauth.all(OAuth2Token)] == [False, False, True]


# --- what the requests run --------------------------------------------------------------------


async def test_the_statements_of_a_refused_answer(connector: Connector) -> None:
    second = connector.second  # noqa: F811
    page = await connector.page()
    answer = await second.world.record(
        "POST",
        page.action,
        headers=second.cookie,
        data={"confirm": "yes", "csrf_token": "wrong"},
    )
    assert answer.status == 400
    assert answer.statements == [
        ACCESS,
        "SELECT oauth_clients",
        "SELECT oauth_clients",
        "SELECT users",
    ]
    assert answer.redis == []


async def test_the_statements_of_an_exchange(connector: Connector) -> None:
    record = connector.second.world.record
    form = {
        "grant_type": "authorization_code",
        "client_id": connector.client_id,
        "client_secret": CLIENT_SECRET,
        "redirect_uri": CALLBACK,
        "code_verifier": VERIFIER,
    }
    headers = {"host": "www.second.example.org"}
    url = "/api/v1/oauth/token"
    issued = await record(
        "POST", url, headers=headers, data={**form, "code": await connector.code()}
    )
    assert issued.status == 200
    # The client and the code, the question whether the account may use the profile, the rest.
    of_default = EXPECTED["code_exchange"].statements
    assert issued.statements == [
        *of_default[:2],
        *("SAVEPOINT", ACCESS, "RELEASE SAVEPOINT"),
        *of_default[2:],
    ]

    code = await connector.code()
    await connector.sync(**CHANGES["client_name"])
    refused = await record("POST", url, headers=headers, data={**form, "code": code})
    assert refused.status == 400
    assert refused.statements == of_default[:2]
