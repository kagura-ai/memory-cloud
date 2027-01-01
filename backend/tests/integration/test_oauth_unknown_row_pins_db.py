"""What an unknown code or token runs on PostgreSQL, as literals (#3407).

``UNKNOWN_SHAPES`` holds the statements of the synchronous engine for a value
that no row carries, ``UNKNOWN_COMMANDS`` the commands of both Redis clients.
``FOUND_SHAPES`` holds the statements of the same grants for a row that
exists. A request is sent through the routes; the grants are also run at the
authorization server itself, which runs the same statements.

The entries that ``_oauth_profile_pins`` records are taken from there. That
module records both engines; for these requests the asyncio engine runs
nothing but the read of the access rows of a web session, with an entry
listed. The literals are never edited to follow a change.

Run on a private database only (``REQUIRE_TEST_DATABASE=1 TEST_DATABASE_URL=...``).
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Iterator
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import create_engine, delete, event
from sqlalchemy.orm import sessionmaker

from config.database import to_sync_database_url
from models.auth import AuditLog, OAuth2AuthorizationCode, OAuth2Client, User
from tests.auth._host_profiles import use_profiles
from tests.auth._oauth_server_layer import (
    HOSTS,
    ROLES,
    USER_ID,
    ModuleLog,
    OAuthRows,
    client_id_of,
    configure,
    seed,
)
from tests.conftest import TEST_DATABASE_URL
from tests.integration._oauth_profile_pins import (
    CLIENT_SECRET,
    DEVICE_GRANT,
    EXPECTED,
    RENEWING_READ,
    SESSION_READ,
    STATES,
    UNKNOWN_USER_CODE,
    UNKNOWN_VALUE,
    World,
    oauth_world,
)
from tests.integration._sign_in_pins import shapes

# --- through the routes ---------------------------------------------------------------


def _token(world: World, **form: str) -> dict[str, Any]:
    return {"url": "/api/v1/oauth/token", "data": form}


def _confirm(world: World, approve: bool) -> dict[str, Any]:
    return {
        "url": "/api/v1/oauth/device/confirm",
        "headers": world.cookie,
        "json": {"user_code": UNKNOWN_USER_CODE, "approve": approve},
    }


def _revoke(world: World, hint: str) -> dict[str, Any]:
    form = {"client_id": world.web, "token": UNKNOWN_VALUE, "token_type_hint": hint}
    return {"url": "/api/v1/oauth/revoke", "data": form}


REQUESTS: dict[str, Callable[[World], dict[str, Any]]] = {
    "code": lambda world: _token(
        world, grant_type="authorization_code", client_id=world.web, code=UNKNOWN_VALUE
    ),
    "refresh": lambda world: _token(
        world, grant_type="refresh_token", client_id=world.web, refresh_token=UNKNOWN_VALUE
    ),
    "device_code": lambda world: _token(
        world, grant_type=DEVICE_GRANT, client_id=world.device, device_code=UNKNOWN_VALUE
    ),
    "verify": lambda _world: {
        "url": "/api/v1/oauth/device/verify",
        "json": {"user_code": UNKNOWN_USER_CODE},
    },
    "confirm_approve": lambda world: _confirm(world, True),
    "confirm_deny": lambda world: _confirm(world, False),
    "introspect": lambda world: {
        "url": "/api/v1/oauth/introspect",
        "data": {
            "client_id": world.secret,
            "client_secret": CLIENT_SECRET,
            "token": UNKNOWN_VALUE,
        },
    },
    "revoke_access": lambda world: _revoke(world, "access_token"),
    "revoke_refresh": lambda world: _revoke(world, "refresh_token"),
}

UNKNOWN_SHAPES: dict[str, list[str]] = {
    "code": EXPECTED["code_exchange_unknown_code"].statements,
    "refresh": EXPECTED["refresh_unknown_token"].statements,
    "device_code": EXPECTED["device_poll_unknown_code"].statements,
    "verify": EXPECTED["device_verify_unknown_code"].statements,
    "confirm_approve": EXPECTED["device_confirm_unknown_code"].statements,
    "confirm_deny": ["SELECT oauth_device_codes FOR UPDATE"],
    "introspect": EXPECTED["introspect_unknown_token"].statements,
    "revoke_access": EXPECTED["revoke_unknown_token"].statements,
    "revoke_refresh": EXPECTED["revoke_unknown_token"].statements,
}

UNKNOWN_COMMANDS: dict[str, list[tuple[str, str]]] = {
    "code": [],
    "refresh": [],
    "device_code": [],
    "verify": [
        ("incr", "device_verify:<ip>"),
        ("ttl", "device_verify:<ip>"),
        ("expire", "device_verify:<ip>"),
    ],
    "confirm_approve": [*RENEWING_READ, SESSION_READ],
    "confirm_deny": RENEWING_READ,
    "introspect": [],
    "revoke_access": [],
    "revoke_refresh": [],
}

#: The requests of a web session: with an entry listed the session is read once more, first.
_OF_A_SESSION = ("confirm_approve", "confirm_deny")


class SyncStatements:
    """Every statement of one synchronous engine, in order."""

    def __init__(self, engine: Any) -> None:
        self._engine = engine
        self.statements: list[str] = []

    def _record(self, conn, cursor, statement, parameters, context, executemany) -> None:
        self.statements.append(" ".join(statement.split()))

    def __enter__(self) -> SyncStatements:
        event.listen(self._engine, "before_cursor_execute", self._record)
        return self

    def __exit__(self, *exc: Any) -> None:
        event.remove(self._engine, "before_cursor_execute", self._record)

    @property
    def shapes(self) -> list[str]:
        return shapes(self.statements)


@pytest_asyncio.fixture(loop_scope="session")
async def world(async_engine, monkeypatch) -> AsyncIterator[World]:
    async with oauth_world(async_engine, monkeypatch) as built:
        yield built


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("path", REQUESTS)
async def test_an_unknown_value_at_a_route(
    world: World, monkeypatch: pytest.MonkeyPatch, state: str, path: str
) -> None:
    use_profiles(monkeypatch, *STATES[state])
    request = REQUESTS[path](world)

    with SyncStatements(world.engines[1]) as ran:
        recorded = await world.record("POST", request.pop("url"), **request)

    assert ran.shapes == UNKNOWN_SHAPES[path]
    first = [SESSION_READ] if state == "listed" and path in _OF_A_SESSION else []
    assert [*recorded.store, *recorded.redis] == [*first, *UNKNOWN_COMMANDS[path]]


# --- at the authorization server ------------------------------------------------------

FOUND_SHAPES: dict[str, list[str]] = {
    "code": EXPECTED["code_exchange"].statements,
    "refresh": EXPECTED["refresh_rotating"].statements,
    "refresh_kept": EXPECTED["refresh_kept"].statements,
    "poll_pending": EXPECTED["device_poll_pending"].statements,
    "poll_approved": EXPECTED["device_poll_approved"].statements,
}


@pytest.fixture
def pg_rows(async_engine: Any, monkeypatch: pytest.MonkeyPatch) -> Iterator[OAuthRows]:
    """``OAuthRows`` on PostgreSQL, on a synchronous engine of its own.

    The tables are those of ``async_engine``.
    """
    configure(monkeypatch)
    engine = create_engine(to_sync_database_url(TEST_DATABASE_URL))
    factory = sessionmaker(engine, expire_on_commit=False)
    clients = [client_id_of(role, profile) for profile in HOSTS for role in ROLES]

    def clear() -> None:
        with factory() as db:
            for statement in (
                delete(OAuth2AuthorizationCode).where(OAuth2AuthorizationCode.user_id == USER_ID),
                # The device codes and the tokens of a client go with it.
                delete(OAuth2Client).where(OAuth2Client.client_id.in_(clients)),
                delete(AuditLog).where(AuditLog.user_id == USER_ID),
                # Its access rows go with the account.
                delete(User).where(User.user_id == USER_ID),
            ):
                db.execute(statement)
            db.commit()

    clear()
    seed(factory)
    try:
        yield OAuthRows(factory, ModuleLog(monkeypatch), engine)
    finally:
        clear()
        engine.dispose()


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("kind", ["code", "refresh", "device_code"])
def test_an_unknown_value_at_the_authorization_server(
    pg_rows: OAuthRows, monkeypatch: pytest.MonkeyPatch, state: str, kind: str
) -> None:
    use_profiles(monkeypatch, *STATES[state])

    with SyncStatements(pg_rows.engine) as ran:
        if kind == "code":
            pg_rows.exchange("default", UNKNOWN_VALUE)
        elif kind == "refresh":
            pg_rows.refresh("default", UNKNOWN_VALUE)
        else:
            pg_rows.poll(UNKNOWN_VALUE)

    assert ran.shapes == UNKNOWN_SHAPES[kind]


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("kind", FOUND_SHAPES)
def test_a_found_row_at_the_authorization_server(
    pg_rows: OAuthRows, monkeypatch: pytest.MonkeyPatch, state: str, kind: str
) -> None:
    use_profiles(monkeypatch, *STATES[state])
    kept = client_id_of("kept")
    seeded = {
        "code": pg_rows.code,
        "refresh": pg_rows.token,
        "refresh_kept": lambda: pg_rows.token(client=kept),
        "poll_pending": pg_rows.device,
        "poll_approved": lambda: pg_rows.device(approved=True),
    }[kind]()

    with SyncStatements(pg_rows.engine) as ran:
        if kind == "code":
            answer = pg_rows.exchange("default", seeded.value)
        elif kind.startswith("refresh"):
            answer = pg_rows.refresh(
                "default", seeded.value, kept if kind == "refresh_kept" else None
            )
        else:
            answer = pg_rows.poll(seeded.value)

    assert answer.status_code == (400 if kind == "poll_pending" else 200), answer.body
    assert ran.shapes == FOUND_SHAPES[kind]
