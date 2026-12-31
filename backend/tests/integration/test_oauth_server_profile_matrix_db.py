"""The authorization server of each host profile over the rows of each, on PostgreSQL (#3407).

A server for ``default``, ``second`` and ``third`` is asked with every pair of a
client's profile and a row's profile. The client loader, the grants, the access
decision and the Bearer lookup are the real ones, over real rows.

Run on a private database only (``REQUIRE_TEST_DATABASE=1 TEST_DATABASE_URL=...``).
"""

from __future__ import annotations

import uuid
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest
from authlib.oauth2 import OAuth2Error
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker

from auth.audience_policy import ACCEPT, REFUSE, ROUTES, profile_kind, verdict
from auth.mcp_resource import request_audience_class
from auth.oauth2_bearer import find_active_oauth_token
from auth.oauth_profile import AUTHORIZATION_CODE, DEVICE_CODE, REFRESH_TOKEN
from models.account_host_profile import AccountHostProfile
from models.auth import OAuth2AuthorizationCode, OAuth2Client, OAuth2Token
from tests.api.test_oauth_unknown_row_pins import UNKNOWN_GRANT_ANSWERS
from tests.auth._host_profiles import SECOND, THIRD, use_profiles
from tests.auth._oauth_server_layer import (
    CALLBACK,
    HOSTS,
    KEPT_CALLBACK,
    ROLES,
    USER_ID,
    VERIFIER,
    OAuthRows,
    Seeded,
    client_id_of,
    own_resource,
)
from tests.integration.test_oauth_unknown_row_pins_db import (  # noqa: F401 - a fixture
    FOUND_SHAPES,
    UNKNOWN_SHAPES,
    SyncStatements,
    pg_rows,
)

pytestmark = pytest.mark.timeout(120)

PROFILES = tuple(HOSTS)
UNKNOWN_CLIENT = "client-without-a-row"
#: What is presented, and the role of the client that presents it.
KINDS = {"code": "web", "refresh": "web", "refresh_kept": "kept", "device_code": "device"}
_ACCESS_READ = ["SAVEPOINT", "SELECT account_host_profiles", "RELEASE SAVEPOINT"]


@pytest.fixture(autouse=True)
def _two_additional_profiles(monkeypatch: pytest.MonkeyPatch) -> None:
    use_profiles(monkeypatch, SECOND, THIRD)


def _seed(oauth: OAuthRows, kind: str, client: str, profile: str) -> Seeded:
    stored = None if profile == "default" else profile
    grant_id = uuid.uuid4()
    if kind == "device_code":
        return oauth.device(client=client, profile=stored, approved=True, grant_id=grant_id)
    make = oauth.code if kind == "code" else oauth.token
    return make(client=client, profile=stored, resource=own_resource(profile), grant_id=grant_id)


def _present(oauth: OAuthRows, server: str, kind: str, client: str, value: str) -> Any:
    form = {
        "code": {
            "grant_type": AUTHORIZATION_CODE,
            "code": value,
            "redirect_uri": CALLBACK,
            "code_verifier": VERIFIER,
        },
        "device_code": {"grant_type": DEVICE_CODE, "device_code": value},
    }.get(kind, {"grant_type": REFRESH_TOKEN, "refresh_token": value})
    return oauth.ask(server, {"client_id": client, **form})


def _clients(oauth: OAuthRows) -> list[dict[str, Any]]:
    """Every client of the module, column by column."""
    ids = [client_id_of(role, profile) for profile in PROFILES for role in ROLES]
    with oauth.factory() as db:
        rows = db.execute(
            select(OAuth2Client.__table__)
            .where(OAuth2Client.client_id.in_(ids))
            .order_by(OAuth2Client.id)
        )
        return [dict(row) for row in rows.mappings()]


def _access(oauth: OAuthRows, profile: str, state: str | None) -> None:
    """Give the account's row of ``profile`` the state, or remove it."""
    mine = (AccountHostProfile.user_id == USER_ID, AccountHostProfile.host_profile == profile)
    with oauth.factory() as db:
        if state is None:
            db.execute(delete(AccountHostProfile).where(*mine))
        else:
            changed = db.execute(update(AccountHostProfile).where(*mine).values(state=state))
            assert changed.rowcount == 1
        db.commit()


# --- which pairs are found --------------------------------------------------------------------


@pytest.mark.parametrize("row", PROFILES)
@pytest.mark.parametrize("client", PROFILES)
@pytest.mark.parametrize("server", PROFILES)
@pytest.mark.parametrize("kind", KINDS)
def test_only_a_client_and_a_row_of_the_servers_profile_are_found(
    pg_rows: OAuthRows,  # noqa: F811
    kind: str,
    server: str,
    client: str,
    row: str,
) -> None:
    client_id = client_id_of(KINDS[kind], client)
    seeded = _seed(pg_rows, kind, client_id, row)
    before, counts, clients = pg_rows.columns(seeded), pg_rows.counts(), _clients(pg_rows)

    with SyncStatements(pg_rows.engine) as ran:
        answer = _present(pg_rows, server, kind, client_id, seeded.value)
    seen = (answer.status_code, answer.body)

    if server == client == row and (kind != "device_code" or server == "default"):
        assert answer.status_code == 200, answer.body
        token = pg_rows.all(OAuth2Token)[-1]
        assert before is not None
        assert (token.host_profile, token.grant_id, token.resource) == (
            before["host_profile"],
            before["grant_id"],
            own_resource(server),
        )
        assert ("SELECT account_host_profiles" in ran.shapes) == (server != "default")
    else:
        if kind == "device_code" and server != "default":
            assert seen == (400, {"error": "unsupported_grant_type"})
            assert ran.shapes == []
        elif server != client:
            unknown = _present(pg_rows, server, kind, UNKNOWN_CLIENT, seeded.value)
            assert seen == (unknown.status_code, unknown.body)
            assert answer.body["error"] == "invalid_client"
            assert ran.shapes == ["SELECT oauth_clients"]
        else:
            pin = "refresh" if kind == "refresh_kept" else kind
            assert seen == UNKNOWN_GRANT_ANSWERS[pin]
            assert ran.shapes == UNKNOWN_SHAPES[pin]
        assert pg_rows.columns(seeded) == before
        assert pg_rows.counts() == counts
    assert _clients(pg_rows) == clients


@pytest.mark.parametrize("client", PROFILES)
@pytest.mark.parametrize("server", PROFILES)
def test_an_approval_is_given_to_a_client_of_the_servers_profile_only(
    pg_rows: OAuthRows,  # noqa: F811
    server: str,
    client: str,
) -> None:
    def approve(client_id: str) -> Any:
        try:
            answer = pg_rows.approve(server, client_id=client_id)
        except OAuth2Error as error:
            return error.error, error.description
        return answer.status_code, answer.body, answer.location

    if server == client:
        status, _body, location = approve(client_id_of("web", client))
        assert (status, "code" in parse_qs(urlparse(location).query)) == (302, True)
        (code,) = pg_rows.all(OAuth2AuthorizationCode)
        assert code.host_profile == (None if server == "default" else server)
        assert code.resource == own_resource(server)
        assert isinstance(code.grant_id, uuid.UUID)
        return
    assert approve(client_id_of("web", client)) == approve(UNKNOWN_CLIENT)
    assert pg_rows.all(OAuth2AuthorizationCode) == []


# --- the access decision ----------------------------------------------------------------------


@pytest.mark.parametrize("state", ["active", "ended", None])
@pytest.mark.parametrize("role", ["web", "kept"])
@pytest.mark.parametrize("server", ["second", "third"])
def test_the_accounts_row_of_the_profile_decides_a_refresh(
    pg_rows: OAuthRows,  # noqa: F811
    server: str,
    role: str,
    state: str | None,
) -> None:
    """Its row of the other additional profile stays active and decides nothing."""
    _access(pg_rows, server, state)
    client_id = client_id_of(role, server)
    seeded = _seed(pg_rows, "refresh", client_id, server)
    before, counts = pg_rows.columns(seeded), pg_rows.counts()

    with SyncStatements(pg_rows.engine) as ran:
        answer = pg_rows.refresh(server, seeded.value, client_id)

    found = FOUND_SHAPES["refresh_kept" if role == "kept" else "refresh"]
    asked = found.index("SELECT oauth_tokens FOR UPDATE") + 1
    if state == "active":
        assert answer.status_code == 200, answer.body
        assert ran.shapes == [*found[:asked], *_ACCESS_READ, *found[asked:]]
        return
    assert (answer.status_code, answer.body) == UNKNOWN_GRANT_ANSWERS["refresh"]
    assert ran.shapes == [*found[:asked], *_ACCESS_READ]
    assert pg_rows.columns(seeded) == before
    assert pg_rows.counts() == counts

    # The refusal ended nothing: the token works once the account may use the profile.
    if state == "ended":
        _access(pg_rows, server, "active")
        assert pg_rows.refresh(server, seeded.value, client_id).status_code == 200


# --- one approval, end to end ------------------------------------------------------------------


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("role", ["web", "kept"])
@pytest.mark.parametrize("server", PROFILES)
async def test_what_an_approval_issues_is_known_on_its_own_profile_only(
    pg_rows: OAuthRows,  # noqa: F811
    async_engine: Any,
    server: str,
    role: str,
) -> None:
    client_id = client_id_of(role, server)
    callback = KEPT_CALLBACK if role == "kept" else CALLBACK
    others = [profile for profile in PROFILES if profile != server]
    maker = async_sessionmaker(async_engine, expire_on_commit=False)

    async def known_on(token: str) -> list[str]:
        found = []
        async with maker() as db:
            for profile in PROFILES:
                if await find_active_oauth_token(token, db, host_profile=profile) is not None:
                    found.append(profile)
        return found

    def refused_elsewhere(kind: str, value: str) -> None:
        for profile in others:
            for client in (client_id, client_id_of(role, profile)):
                answer = _present(pg_rows, profile, kind, client, value)
                assert answer.status_code == 400
                assert answer.body["error"] in {"invalid_client", "invalid_grant"}

    approval = pg_rows.approve(server, client_id=client_id, redirect_uri=callback)
    code = parse_qs(urlparse(approval.location).query)["code"][0]
    refused_elsewhere("code", code)
    answer = pg_rows.exchange(server, code, client_id, redirect_uri=callback)
    assert answer.status_code == 200, answer.body
    for _ in range(2):
        assert await known_on(answer.body["access_token"]) == [server]
        refused_elsewhere("refresh", answer.body["refresh_token"])
        answer = pg_rows.refresh(server, answer.body["refresh_token"], client_id)
        assert answer.status_code == 200, answer.body
    assert await known_on(answer.body["access_token"]) == [server]

    tokens = pg_rows.all(OAuth2Token)
    assert len(tokens) == (1 if role == "kept" else 3)
    assert len({token.grant_id for token in tokens}) == 1
    assert {token.host_profile for token in tokens} == {None if server == "default" else server}
    if server != "default":
        # Found on its own profile, and accepted by the MCP endpoint there only.
        audience = request_audience_class(tokens[-1].resource, server)
        assert audience == "profile_mcp"
        judged = {route: verdict(route, profile_kind(server), audience) for route in ROUTES}
        assert judged == {"mcp": ACCEPT, "rest": REFUSE}
