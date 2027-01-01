"""Authorize and consent on an additional host profile, on PostgreSQL (#3412).

The application over the recorders of ``_oauth_profile_pins.py``: what each answer
runs, what an approval writes, and the way of a client from the page to the end of
its connection.

Run on a private database only (``REQUIRE_TEST_DATABASE=1 TEST_DATABASE_URL=...``).
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any
from unittest.mock import MagicMock
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import delete, select

from api.routes import oauth as oauth_routes
from auth.session import SESSION_COOKIE_NAME, get_session_manager
from db.redis import increment_counter
from models.account_host_profile import AccountHostProfile
from models.auth import OAuth2AuthorizationCode, OAuth2Client, OAuth2Token
from services import request_limits
from tests.auth._host_profiles import use_profiles
from tests.auth._oauth_server_layer import page_token
from tests.auth.test_oauth_surface_table import SPLIT
from tests.integration._oauth_profile_pins import (
    CALLBACK,
    CLIENT_SECRET,
    EXPECTED,
    RENEWING_READ,
    SESSION_READ,
    VERIFIER,
    Recorded,
    World,
)
from tests.integration.test_oauth_client_profile_pins_db import configure, deployment_entry, start
from tests.integration.test_oauth_host_profile_walk_db import _client, world
from utils.datetime import utcnow

pytestmark = [pytest.mark.asyncio(loop_scope="session"), pytest.mark.timeout(120)]

#: Shared fixtures.
__all__ = ["world"]

BROWSER_HOST = "second.example.org"
ISSUER_HOST = "www.second.example.org"
RESOURCE = "https://www.second.example.org/mcp"
ACCESS = "SELECT account_host_profiles"
#: The session is read, and renewed once its account may use the profile.
READ_ONCE = [SESSION_READ]


@dataclass
class Second:
    """The account, its session and its clients on the profile ``second``."""

    world: World
    sid: str
    web: str
    secret: str
    created: list[str] = field(default_factory=list)

    @property
    def cookie(self) -> dict[str, str]:
        return {"cookie": f"{SESSION_COOKIE_NAME}={self.sid}", "host": BROWSER_HOST}

    async def page(self, client_id: str, **params: str) -> Recorded:
        url = self.world.authorize_url(client_id, **params)
        return await self.world.record("GET", url, headers=self.cookie)

    async def form(self, client_id: str, url: str, confirm: str = "yes") -> dict[str, str]:
        """The form of a page for ``url``, also of one that is not shown."""
        async with self.world.maker() as session:
            found = await session.execute(
                select(OAuth2Client).where(OAuth2Client.client_id == client_id)
            )
            token = page_token(
                found.scalar_one(), url, session_id=self.sid, user_id=self.world.user_id
            )
        return {"confirm": confirm, "csrf_token": token}

    async def answer(self, client_id: str, confirm: str = "yes", **params: str) -> Recorded:
        url = self.world.authorize_url(client_id, **params)
        form = await self.form(client_id, url, confirm)
        return await self.world.record("POST", url, headers=self.cookie, data=form)

    async def code(self, client_id: str) -> str:
        """The code of one approval, as the client receives it."""
        url = self.world.authorize_url(client_id)
        form = await self.form(client_id, url)
        answer = await self.world.request("POST", url, headers=self.cookie, data=form)
        assert answer.status_code == 303, answer.text
        address = urlsplit(answer.headers["location"])
        assert f"{address.scheme}://{address.netloc}{address.path}" == CALLBACK
        return parse_qs(address.query)["code"][0]

    async def call(self, endpoint: str, client_id: str, **form: str) -> dict[str, Any]:
        """A request of the client to the issuer host."""
        if client_id == self.secret:
            form["client_secret"] = CLIENT_SECRET
        answer = await self.world.request(
            "POST",
            f"/api/v1/oauth/{endpoint}",
            headers={"host": ISSUER_HOST},
            data={"client_id": client_id, **form},
        )
        return {"status": answer.status_code, **answer.json()}

    async def exchange(self, client_id: str, code: str) -> dict[str, Any]:
        return await self.call(
            "token",
            client_id,
            grant_type="authorization_code",
            code=code,
            redirect_uri=CALLBACK,
            code_verifier=VERIFIER,
        )

    async def refresh(self, client_id: str, token: str) -> dict[str, Any]:
        return await self.call("token", client_id, grant_type="refresh_token", refresh_token=token)

    async def rows(self, model: Any, client_id: str) -> list[Any]:
        async with self.world.maker() as session:
            found = await session.execute(
                select(model).where(model.client_id == client_id).order_by(model.id)
            )
            return list(found.scalars())

    async def join_default(self) -> None:
        """The account may use the default profile too."""
        await self.join("default")

    async def join(self, profile: str) -> None:
        """The account may use ``profile``."""
        async with self.world.maker() as session:
            session.add(
                AccountHostProfile(
                    user_id=self.world.user_id,
                    host_profile=profile,
                    state="active",
                    started_via="operator",
                )
            )
            await session.commit()

    async def withdraw(self) -> None:
        """The account may not use the profile any more."""
        async with self.world.maker() as session:
            await session.execute(
                delete(AccountHostProfile).where(AccountHostProfile.user_id == self.world.user_id)
            )
            await session.commit()


@pytest_asyncio.fixture(loop_scope="session")
async def second(world: World, monkeypatch) -> AsyncIterator[Second]:  # noqa: F811
    use_profiles(monkeypatch, SPLIT)
    async with account_of_second(world) as built:
        yield built


@asynccontextmanager
async def account_of_second(world: World) -> AsyncIterator[Second]:  # noqa: F811
    """The rows and the session on ``second``, a profile that is in place already."""
    tag = uuid4().hex[:12]
    ids = {role: f"{role}-second-{tag}" for role in ("web", "secret")}
    manager = get_session_manager()
    assert manager is not None
    account = {
        "sub": world.user_id,
        "user_id": world.user_id,
        "email": f"{world.user_id}@example.test",
        "name": "A",
        "role": "user",
    }
    sid = manager.create_session(account, amr="pwd", host_profile="second")
    async with world.maker() as session:
        for role, client_id in ids.items():
            row = _client(role, client_id, world.user_id)
            row.host_profile = "second"
            session.add(row)
        session.add(
            AccountHostProfile(
                user_id=world.user_id, host_profile="second", state="active", started_via="signup"
            )
        )
        await session.commit()
    world.names[sid] = "<sid>"
    world.names.update({client_id: f"<{role}>" for role, client_id in ids.items()})
    built = Second(world, sid, **ids, created=list(ids.values()))
    try:
        yield built
    finally:
        await built.withdraw()
        async with world.maker() as session:
            for model in (OAuth2AuthorizationCode, OAuth2Token, OAuth2Client):
                await session.execute(delete(model).where(model.client_id.in_(built.created)))
            await session.commit()


# --- what each answer runs -----------------------------------------------------------------------


async def test_the_page(second: Second) -> None:
    answer = await second.page(second.web)
    assert answer.status == 200
    assert BROWSER_HOST in "\n".join(answer.body)
    assert answer.statements == [ACCESS, "SELECT oauth_clients", "SELECT users"]
    assert (answer.store, answer.redis) == ([SESSION_READ, *RENEWING_READ], [])


async def test_an_approval(second: Second) -> None:
    answer = await second.answer(second.web)
    assert (answer.status, answer.headers) == (
        EXPECTED["consent"].status,
        EXPECTED["consent"].headers,
    )
    assert answer.statements == [
        ACCESS,
        "SELECT oauth_clients",
        "SELECT oauth_clients",
        "SELECT oauth_clients",
        "SET",
        "SELECT users FOR KEY SHARE",
        "SET",
        "SELECT oauth_clients",
        "SELECT oauth_tokens",
        "INSERT oauth_authorization_codes",
    ]
    assert (answer.store, answer.redis) == ([SESSION_READ, *RENEWING_READ, SESSION_READ], [])
    schedule = oauth_routes.schedule_security_notification
    assert isinstance(schedule, MagicMock)
    assert schedule.call_args.kwargs["host_profile"] == "second"


async def test_a_denial(second: Second) -> None:
    answer = await second.answer(second.web, confirm="no")
    assert answer.headers == {"location": f"{CALLBACK}?error=access_denied&state=client-state"}
    assert answer.statements == [ACCESS, "SELECT oauth_clients", "SELECT oauth_clients"]
    assert (answer.store, answer.redis) == ([SESSION_READ, *RENEWING_READ], [])
    assert await second.rows(OAuth2AuthorizationCode, second.web) == []


async def test_signed_out(second: Second) -> None:
    url = second.world.authorize_url(second.web)
    without = await second.world.record("GET", url, headers={"host": BROWSER_HOST})
    other = await second.world.record(
        "GET", url, headers={**second.world.cookie, "host": BROWSER_HOST}
    )
    assert without.status == other.status == 307
    assert without.headers == other.headers
    assert (without.statements, without.store, without.redis) == ([], [], [])
    assert (other.statements, other.store, other.redis) == ([], READ_ONCE, [])


async def test_the_access_ends_between_the_page_and_the_approval(second: Second) -> None:
    assert (await second.page(second.web)).status == 200
    await second.withdraw()
    for answer in (await second.page(second.web), await second.answer(second.web)):
        assert (answer.status, answer.headers) == (403, {"cache-control": "no-store"})
        assert answer.statements == [ACCESS]
        assert (answer.store, answer.redis) == (READ_ONCE, [])
    assert await second.rows(OAuth2AuthorizationCode, second.web) == []


# --- the connection ------------------------------------------------------------------------------


@pytest.mark.parametrize("role", ["web", "secret"])
async def test_from_the_page_to_the_end_of_the_connection(second: Second, role: str) -> None:
    client_id = getattr(second, role)
    assert (await second.page(client_id)).status == 200
    code = await second.code(client_id)
    (stored,) = await second.rows(OAuth2AuthorizationCode, client_id)
    assert (stored.host_profile, stored.resource) == ("second", RESOURCE)
    assert stored.grant_id is not None

    issued = await second.exchange(client_id, code)
    assert issued["status"] == 200, issued
    renewed = await second.refresh(client_id, issued["refresh_token"])
    assert renewed["status"] == 200, renewed
    tokens = await second.rows(OAuth2Token, client_id)
    assert len(tokens) == 2
    for token in tokens:
        assert (token.host_profile, token.grant_id, token.resource) == (
            "second",
            stored.grant_id,
            RESOURCE,
        )

    if role == "secret":  # introspection takes no public client
        live = await second.call("introspect", client_id, token=renewed["access_token"])
        assert (live["active"], live["aud"]) == (True, RESOURCE)
    ended = await second.call("revoke", client_id, token=renewed["refresh_token"])
    assert ended == {"status": "ok"}
    if role == "secret":
        ended = await second.call("introspect", client_id, token=renewed["access_token"])
        assert ended == {"status": 200, "active": False}
    refused = await second.refresh(client_id, renewed["refresh_token"])
    assert (refused["status"], refused["error"]) == (400, "invalid_grant")


async def test_access_removed_between_approval_and_exchange(second: Second) -> None:
    code = await second.code(second.web)
    (stored,) = await second.rows(OAuth2AuthorizationCode, second.web)
    await second.withdraw()

    refused = await second.exchange(second.web, code)
    assert refused == {"status": 400, "error": "invalid_grant"}
    (kept,) = await second.rows(OAuth2AuthorizationCode, second.web)
    assert kept.id == stored.id
    assert await second.rows(OAuth2Token, second.web) == []

    await second.join("second")
    issued = await second.exchange(second.web, code)
    assert issued["status"] == 200, issued
    (token,) = await second.rows(OAuth2Token, second.web)
    assert stored.grant_id is not None and token.grant_id == stored.grant_id


async def test_two_approvals_are_two_connections(second: Second) -> None:
    first, other = [
        await second.exchange(second.web, await second.code(second.web)) for _ in range(2)
    ]
    grants = {row.grant_id for row in await second.rows(OAuth2Token, second.web)}
    assert len(grants) == 2 and None not in grants
    first = await second.refresh(second.web, first["refresh_token"])
    other = await second.refresh(second.web, other["refresh_token"])
    assert (first["status"], other["status"]) == (200, 200)

    await second.call("revoke", second.web, token=first["refresh_token"])
    assert (await second.refresh(second.web, first["refresh_token"]))["status"] == 400
    assert (await second.refresh(second.web, other["refresh_token"]))["status"] == 200


@pytest.mark.parametrize(
    ("resource", "accepted"),
    [(RESOURCE, True), (f"{RESOURCE}/sub", True), ("https://memory.example.test/mcp", False)],
)
async def test_the_resource_at_the_page_and_at_the_approval(
    second: Second, resource: str, accepted: bool
) -> None:
    page = await second.page(second.web, resource=resource)
    approval = await second.answer(second.web, resource=resource)
    assert (page.status, approval.status) == (200 if accepted else 400, 303)
    query = parse_qs(urlsplit(approval.headers["location"]).query)
    assert query.get("error") == (None if accepted else ["invalid_target"])
    stored = await second.rows(OAuth2AuthorizationCode, second.web)
    assert [row.resource for row in stored] == ([RESOURCE] if accepted else [])


async def test_a_client_of_the_deployment_settings(second: Second, monkeypatch) -> None:
    client_id = f"deployment-second-{uuid4().hex[:12]}"
    second.created.append(client_id)
    configure(monkeypatch, deployment_entry(client_id, CLIENT_SECRET, host_profile="second"))
    await start(second.world, monkeypatch)
    await second.join_default()

    assert (await second.page(client_id)).status == 200
    url = second.world.authorize_url(client_id)
    elsewhere = await second.world.record("GET", url, headers=second.world.cookie)
    assert (elsewhere.status, elsewhere.body["message"]) == (404, "Client not found")


# --- the request limit ----------------------------------------------------------------------------


async def test_the_limit_is_shared_with_the_default_profile(second: Second, monkeypatch) -> None:
    """From the 11th request of the account in a minute on, on whichever host."""
    await second.join_default()
    monkeypatch.setattr(request_limits, "increment_counter", increment_counter)
    # One minute, however long the requests take.
    now = utcnow()
    monkeypatch.setattr(request_limits, "utcnow", lambda: now)
    world = second.world
    statuses = []
    for index in range(12):
        if index % 2:
            url, headers = world.authorize_url(world.web), world.cookie
        else:
            url, headers = world.authorize_url(second.web), second.cookie
        answer = await world.request("GET", url, headers=headers)
        statuses.append((answer.status_code, answer.headers["content-type"]))
    page = "text/html; charset=utf-8"
    # Refused on the host of ``second`` with a page (#3427), on the default one with JSON.
    assert statuses == [(200, page)] * 10 + [(429, page), (429, "application/json")]
