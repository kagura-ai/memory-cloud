"""One account connected on two host profiles, from the approval to every end (#3414).

An application is connected on the default profile and twice on ``second``, all
through the served routes on PostgreSQL. Then each thing that can end or stop a
connection happens: a reset, the set-up of a first password, the recovery
command, an erasure, the loss of the access to the profile, access rows that
cannot be read, and the end of one connection by its account.

Run on a private database only (``REQUIRE_TEST_DATABASE=1 TEST_DATABASE_URL=...``).
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import pytest
import pytest_asyncio
from sqlalchemy import select, text, update

from auth import host_profile_access
from auth.password import hash_password
from models.account_host_profile import AccountHostProfile
from models.auth import OAuth2Client, OAuth2Token, User
from services.account_erasure_service import AccountErasureService
from services.oauth_grant_revocation import revoke_oauth_grants_sync
from services.password_account_service import PasswordAccountService
from tests.api._profile_connection_routes import CONNECTIONS, serve_connection_routes
from tests.integration._oauth_profile_pins import CALLBACK, CLIENT_SECRET, VERIFIER
from tests.integration.test_account_erasure_integration import patched_external_stores
from tests.integration.test_oauth_profile_authorize_db import Second, second, world
from tests.integration.test_oauth_revocation_across_profiles_db import NEW, OLD, _link_token
from utils.datetime import utcnow

pytestmark = [pytest.mark.asyncio(loop_scope="session"), pytest.mark.timeout(120)]

#: Shared fixtures.
__all__ = ["patched_external_stores", "second", "world"]

GRANTS = "/api/v1/me/oauth/grants"
REFUSED = (400, "invalid_grant")


@dataclass
class Connections:
    """The newest tokens of each connection: ``default``, ``first`` and ``other``."""

    second: Second
    #: Name -> (access token, refresh token).
    tokens: dict[str, tuple[str, str]] = field(default_factory=dict)

    async def _default(self, endpoint: str, **form: str) -> dict[str, Any]:
        """A request of the default profile's client to the default host."""
        world = self.second.world  # noqa: F811
        answer = await world.request(
            "POST",
            f"/api/v1/oauth/{endpoint}",
            data={"client_id": world.secret, "client_secret": CLIENT_SECRET, **form},
        )
        return {"status": answer.status_code, **answer.json()}

    async def _call(self, name: str, endpoint: str, **form: str) -> dict[str, Any]:
        if name == "default":
            return await self._default(endpoint, **form)
        return await self.second.call(endpoint, self.second.secret, **form)

    async def connect(self) -> None:
        world = self.second.world  # noqa: F811
        approved = await world.request(
            "POST", world.authorize_url(world.secret), **world.consent_form()
        )
        code = parse_qs(urlsplit(approved.headers["location"]).query)["code"][0]
        exchange = {
            "grant_type": "authorization_code",
            "redirect_uri": CALLBACK,
            "code_verifier": VERIFIER,
        }
        issued = {"default": await self._default("token", code=code, **exchange)}
        for name in ("first", "other"):
            code = await self.second.code(self.second.secret)
            issued[name] = await self.second.exchange(self.second.secret, code)
        assert [answer["status"] for answer in issued.values()] == [200] * 3, issued
        self.tokens = {
            name: (answer["access_token"], answer["refresh_token"])
            for name, answer in issued.items()
        }

    async def refresh(self, name: str) -> tuple[int, str | None]:
        """Status and error of a refresh; the tokens it returns are kept."""
        answer = await self._call(
            name, "token", grant_type="refresh_token", refresh_token=self.tokens[name][1]
        )
        if answer["status"] == 200:
            self.tokens[name] = (answer["access_token"], answer["refresh_token"])
        return answer["status"], answer.get("error")

    async def active(self) -> dict[str, bool]:
        """What introspection says of the access token of each connection."""
        found = {}
        for name, (access_token, _refresh_token) in self.tokens.items():
            answer = await self._call(name, "introspect", token=access_token)
            assert answer["status"] == 200, answer
            found[name] = answer["active"]
        return found

    async def listed(self) -> list[dict[str, Any]]:
        answer = await self.second.world.request("GET", CONNECTIONS, headers=self.second.cookie)
        assert answer.status_code == 200, answer.text
        return answer.json()["connections"]

    async def applications(self) -> list[dict[str, Any]]:
        world = self.second.world  # noqa: F811
        answer = await world.request("GET", GRANTS, headers=world.cookie)
        assert answer.status_code == 200, answer.text
        return answer.json()

    async def rows(self) -> list[dict[str, Any]]:
        """Every column of the account's token rows on every profile."""
        async with self.second.world.maker() as db:
            rows = await db.scalars(
                select(OAuth2Token)
                .where(OAuth2Token.user_id == self.second.world.user_id)
                .order_by(OAuth2Token.id)
            )
            return [
                {attr.key: getattr(row, attr.key) for attr in OAuth2Token.__mapper__.column_attrs}
                for row in rows
            ]

    async def set_access(self, state: str) -> None:
        ended_at = datetime.now(UTC) if state == "ended" else None
        async with self.second.world.maker() as db:
            await db.execute(
                update(AccountHostProfile)
                .where(
                    AccountHostProfile.user_id == self.second.world.user_id,
                    AccountHostProfile.host_profile == "second",
                )
                .values(state=state, ended_at=ended_at)
            )
            await db.commit()


@pytest_asyncio.fixture(loop_scope="session")
async def connected(second: Second, monkeypatch) -> AsyncIterator[Connections]:  # noqa: F811
    serve_connection_routes(monkeypatch)
    await second.join_default()
    # A client of nobody, so that it outlives the account. Changed an hour ago: a
    # client that changes in the second of an approval refuses the code.
    async with second.world.maker() as db:
        await db.execute(
            update(OAuth2Client)
            .where(OAuth2Client.client_id == second.secret)
            .values(owner_id=None, updated_at=utcnow() - timedelta(hours=1))
        )
        await db.commit()
    connections = Connections(second)
    await connections.connect()
    yield connections


async def test_each_profile_lists_its_own(connected: Connections) -> None:
    world = connected.second.world  # noqa: F811
    (application,) = await connected.applications()
    assert (application["client_id"], application["state"]) == (world.secret, "active")
    first, other = await connected.listed()
    assert first["grant_id"] != other["grant_id"]
    assert await connected.active() == {"default": True, "first": True, "other": True}

    # The list of the other profile's kind does not exist on either host.
    statuses = [
        (await world.request("GET", CONNECTIONS, headers=world.cookie)).status_code,
        (await world.request("GET", GRANTS, headers=connected.second.cookie)).status_code,
    ]
    assert statuses == [404, 404]


# --- what ends every connection -----------------------------------------------------------------


async def _reset(second: Second) -> None:  # noqa: F811
    async with second.world.maker() as db:
        service = PasswordAccountService(db, email_service=AsyncMock())
        pending = await service.request_reset(email=f"{second.world.user_id}@example.test")
        assert pending is not None
        await service.complete_reset(raw_token=_link_token(pending.reset_url), new_password=NEW)


async def _set_up(second: Second) -> None:  # noqa: F811
    email = AsyncMock()
    email.send_password_setup = AsyncMock(return_value=True)
    async with second.world.maker() as db:
        service = PasswordAccountService(db, email_service=email)
        await service.request_setup(user_id=second.world.user_id)
        url = email.send_password_setup.await_args.kwargs["setup_url"]
        await service.complete_setup(raw_token=_link_token(url), new_password=NEW)


async def _recovery(second: Second) -> None:  # noqa: F811
    """What the command runs (``test_oauth_revocation_across_profiles_db.py`` pins its call)."""
    with second.world.sync_factory() as db:
        revoke_oauth_grants_sync(db, second.world.user_id)
        db.commit()


async def _erasure(second: Second) -> None:  # noqa: F811
    async with second.world.maker() as db:
        subject = await db.scalar(select(User).where(User.user_id == second.world.user_id))
        assert subject is not None
        await AccountErasureService(db)._delete_postgres(subject)


@pytest.mark.usefixtures("patched_external_stores")
@pytest.mark.parametrize(
    ("end", "password", "rows_stay"),
    [
        pytest.param(_reset, OLD, True, id="reset"),
        pytest.param(_set_up, None, True, id="first-password"),
        pytest.param(_recovery, OLD, True, id="recovery-command"),
        pytest.param(_erasure, OLD, False, id="erasure"),
    ],
)
async def test_what_ends_every_connection_of_the_account(
    connected: Connections,
    end: Callable[[Second], Awaitable[None]],
    password: str | None,
    rows_stay: bool,
) -> None:
    async with connected.second.world.maker() as db:
        await db.execute(
            update(User)
            .where(User.user_id == connected.second.world.user_id)
            .values(password_hash=password and hash_password(password), email_verified_at=utcnow())
        )
        await db.commit()
    assert await connected.active() == {"default": True, "first": True, "other": True}

    await end(connected.second)

    rows = await connected.rows()
    assert len(rows) == (3 if rows_stay else 0)
    for row in rows:
        assert row["revoked"] is True
        assert None not in (row["access_token_revoked_at"], row["refresh_token_revoked_at"])
    assert await connected.active() == {"default": False, "first": False, "other": False}
    for name in connected.tokens:
        assert await connected.refresh(name) == REFUSED, name


# --- what stops the connections of one profile --------------------------------------------------


async def test_access_that_is_taken_away_and_given_back(connected: Connections) -> None:
    listed, before = await connected.listed(), await connected.rows()

    await connected.set_access("ended")
    for name in ("first", "other"):
        assert await connected.refresh(name) == REFUSED
    assert await connected.rows() == before
    for method, path in (
        ("GET", CONNECTIONS),
        ("DELETE", f"{CONNECTIONS}/{listed[0]['grant_id']}"),
    ):
        answer = await connected.second.world.request(method, path, headers=connected.second.cookie)
        assert answer.status_code == 401
    assert await connected.rows() == before
    # The other profile is not concerned.
    assert await connected.refresh("default") == (200, None)

    await connected.set_access("active")
    assert await connected.listed() == listed
    # The same refresh token, and the same connection.
    assert await connected.refresh("first") == (200, None)
    assert {item["grant_id"] for item in await connected.listed()} == {
        item["grant_id"] for item in listed
    }


async def test_access_rows_that_cannot_be_read(connected: Connections, monkeypatch) -> None:
    before = await connected.rows()
    with monkeypatch.context() as unreadable:
        unreadable.setattr(
            host_profile_access,
            "_rows_statement",
            lambda _user_id: text("SELECT 1 FROM no_such_table"),
        )
        assert await connected.refresh("first") == (400, "temporarily_unavailable")
    assert await connected.rows() == before
    assert await connected.refresh("first") == (200, None)


async def test_the_end_of_one_connection(connected: Connections) -> None:
    # The newest is the one that was connected last.
    other, first = await connected.listed()
    answer = await connected.second.world.request(
        "DELETE", f"{CONNECTIONS}/{first['grant_id']}", headers=connected.second.cookie
    )
    assert answer.status_code == 204

    assert await connected.active() == {"default": True, "first": False, "other": True}
    assert await connected.refresh("first") == REFUSED
    assert await connected.refresh("other") == (200, None)
    assert await connected.refresh("default") == (200, None)
    (left,) = await connected.listed()
    assert left["grant_id"] == other["grant_id"]
    assert len(await connected.applications()) == 1
