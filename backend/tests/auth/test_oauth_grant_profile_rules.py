"""Codes and tokens within a host profile (#3407), ``auth.oauth2_server``.

The first part is about the audience: the default profile answers as before,
and a grant of an additional profile is bound to that profile's own MCP
resource. The second part is about what a row records: its host profile and
the grant id of the approval it descends from. The third part is about what a
server finds: a row of another host profile is an unknown row. The last part is
about the end of one grant (#3410). The settings parser enables no additional
profile, so one is put in place with ``use_profiles``.
"""

from __future__ import annotations

import ast
import json
import uuid
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest
from authlib.oauth2.rfc6749.requests import BasicOAuth2Payload
from fastapi.testclient import TestClient
from sqlalchemy import event

from api.main import app
from api.routes import oauth as oauth_routes
from auth import oauth2_server
from auth.mcp_resource import SURFACE_RESOURCE_PATH, profile_mcp_resource_identifier
from auth.oauth2_server import (
    InvalidTargetError,
    create_authorization_server,
    default_surface_audience,
    requested_resource,
    settle_audience,
    validate_authorization_parameters,
)
from config.host_profiles import HostProfile
from config.settings import get_settings
from models.auth import OAuth2AuthorizationCode, OAuth2Client, OAuth2DeviceCode, OAuth2Token
from services.oauth_grant_revocation import grant_end_statements
from tests.api.test_oauth_unknown_row_pins import UNKNOWN_GRANT_ANSWERS, UNKNOWN_GRANT_EVENTS
from tests.auth._host_profiles import LISTED, SECOND, THIRD, use_profiles
from tests.auth._oauth_server_layer import (
    ORIGIN,
    SESSION_ID,
    USER_ID,
    OAuthRows,
    Seeded,
    client_id_of,
    configure,
    own_resource,
    rows,  # noqa: F401 - a fixture
)
from utils.datetime import utcnow

SRC = Path(oauth2_server.__file__).parents[1]

MCP = f"{ORIGIN}/mcp"
SURFACE = f"{ORIGIN}{SURFACE_RESOURCE_PATH}"
FOREIGN = "https://other.example.net/mcp"
SECOND_MCP = "https://second.example.org/mcp"
THIRD_MCP = "https://third.example.net/mcp"
#: Every form that names the MCP resource of ``second``.
SECOND_FORMS = (
    SECOND_MCP,
    f"{SECOND_MCP}/",
    f"{SECOND_MCP}/w/3f2b8c1e",
    f"{SECOND_MCP}?profile=core",
    "HTTPS://Second.Example.ORG/mcp",
    "https://second.example.org:443/mcp",
)
NOT_OF_SECOND = (MCP, SURFACE, THIRD_MCP, FOREIGN, "https://www.second.example.org/mcp")

UNKNOWN = "Unknown resource. Use the resource published at /.well-known/oauth-protected-resource."
CANNOT_BE_REQUESTED = (
    "This grant is bound to a resource that cannot be requested. "
    "Send the request without a resource."
)
DIFFERS = "The resource differs from the one this grant is bound to."


@pytest.fixture(autouse=True)
def _settings(monkeypatch: pytest.MonkeyPatch) -> None:
    configure(monkeypatch)
    monkeypatch.setattr(get_settings(), "oauth_surface_audience_clients", "listed-client")


def _payload(*resources: str, **params: str) -> BasicOAuth2Payload:
    payload = BasicOAuth2Payload(params)
    payload.datalist["resource"] = list(resources)
    return payload


def _client(client_id: str = "a-client") -> OAuth2Client:
    return OAuth2Client(client_id=client_id, scope="memory:read", provider="custom")


def _answer(call: Callable[[], Any]) -> Any:
    """What ``call`` returns, or the class name and description of what it raises."""
    try:
        return call()
    except InvalidTargetError as error:
        return ("InvalidTargetError", error.description)


# --- the audience ---------------------------------------------------------------------

#: The answers for the default profile.
REQUESTED: list[tuple[tuple[str, ...], Any]] = [
    ((), None),
    (("",), None),
    ((MCP,), MCP),
    ((f"{MCP}/w/3f2b8c1e",), MCP),
    ((MCP, f"{MCP}?profile=core"), MCP),
    ((SURFACE,), ("InvalidTargetError", UNKNOWN)),
    ((FOREIGN,), ("InvalidTargetError", UNKNOWN)),
    ((MCP, FOREIGN), ("InvalidTargetError", UNKNOWN)),
    ((SECOND_MCP,), ("InvalidTargetError", UNKNOWN)),
]
SETTLED: list[tuple[str | None, str | None, Any]] = [
    (None, None, None),
    (None, "", None),
    (MCP, None, MCP),
    (None, MCP, MCP),
    (MCP, f"{MCP}/w/3f2b8c1e", MCP),
    (None, SURFACE, SURFACE),
    (MCP, SURFACE, ("InvalidTargetError", CANNOT_BE_REQUESTED)),
    (None, FOREIGN, FOREIGN),
    (MCP, FOREIGN, ("InvalidTargetError", DIFFERS)),
]
ASSIGNED = [("listed-client", SURFACE), ("a-client", None)]


@pytest.mark.parametrize(
    "profiles",
    [
        pytest.param((), id="empty"),
        pytest.param((LISTED,), id="listed"),
        pytest.param((SECOND,), id="second"),
    ],
)
def test_the_default_profile_answers_as_before(
    monkeypatch: pytest.MonkeyPatch, profiles: tuple[HostProfile, ...]
) -> None:
    use_profiles(monkeypatch, *profiles)
    for resources, expected in REQUESTED:
        payload = _payload(*resources)
        assert _answer(lambda p=payload: requested_resource(p, "default")) == expected, resources
        # The consent check answers the scope, or refuses the same resource.
        page = _payload(*resources, scope="memory:read", code_challenge="c" * 43)
        page.data["code_challenge_method"] = "S256"
        accepted = expected if isinstance(expected, tuple) else "memory:read"
        assert (
            _answer(lambda p=page: validate_authorization_parameters(_client(), p, "default"))
            == accepted
        )
    for requested, bound, expected in SETTLED:
        assert _answer(lambda r=requested, b=bound: settle_audience(r, b, "default")) == expected
    for client_id, expected in ASSIGNED:
        assert default_surface_audience(_client(client_id), "default") == expected


def test_an_additional_profile_accepts_only_its_own_resource(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    use_profiles(monkeypatch, SECOND, THIRD)
    assert profile_mcp_resource_identifier("second") == SECOND_MCP
    for accepted in ((), ("",), SECOND_FORMS, *((form,) for form in SECOND_FORMS)):
        assert requested_resource(_payload(*accepted), "second") == SECOND_MCP, accepted
    for refused in (*((value,) for value in NOT_OF_SECOND), (SECOND_MCP, FOREIGN)):
        answer = _answer(lambda r=refused: requested_resource(_payload(*r), "second"))
        assert answer == ("InvalidTargetError", UNKNOWN), refused


def test_a_grant_of_an_additional_profile_is_bound_to_its_own_resource(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    use_profiles(monkeypatch, SECOND, THIRD)
    for bound in SECOND_FORMS:
        for requested in (SECOND_MCP, None):
            assert settle_audience(requested, bound, "second") == SECOND_MCP, bound
    refused = [
        (requested, bound)
        for bound in (None, "", *NOT_OF_SECOND)
        for requested in (SECOND_MCP, None)
    ]
    refused += [(requested, SECOND_MCP) for requested in ("", *NOT_OF_SECOND)]
    for requested, bound in refused:
        answer = _answer(lambda r=requested, b=bound: settle_audience(r, b, "second"))
        assert answer == ("InvalidTargetError", DIFFERS), (requested, bound)


def test_the_surface_value_is_never_assigned_on_an_additional_profile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    use_profiles(monkeypatch, SECOND)
    assert default_surface_audience(_client("listed-client"), "default") == SURFACE

    def _no_settings() -> Any:
        raise AssertionError("no setting expected")

    monkeypatch.setattr(oauth2_server, "get_settings", _no_settings)
    assert default_surface_audience(_client("listed-client"), "second") is None


@pytest.mark.parametrize("host_profile", ["listed", "nope"])
def test_an_id_without_a_resource_fails_closed(
    monkeypatch: pytest.MonkeyPatch, host_profile: str
) -> None:
    use_profiles(monkeypatch, LISTED)
    for resource in (None, MCP, "https://listed.example.org/mcp"):
        payload = _payload(*([resource] if resource else []))
        assert _answer(lambda p=payload: requested_resource(p, host_profile)) == (
            "InvalidTargetError",
            UNKNOWN,
        )
        for requested in (None, resource):
            assert _answer(lambda r=requested, b=resource: settle_audience(r, b, host_profile)) == (
                "InvalidTargetError",
                DIFFERS,
            )


def test_the_consent_check_follows_the_profile(monkeypatch: pytest.MonkeyPatch) -> None:
    use_profiles(monkeypatch, SECOND)

    def page(resource: str) -> BasicOAuth2Payload:
        pkce = {"code_challenge": "c" * 43, "code_challenge_method": "S256"}
        return _payload(resource, scope="memory:read", **pkce)

    check = validate_authorization_parameters
    refused = ("InvalidTargetError", UNKNOWN)
    assert check(_client(), page(SECOND_MCP), "second") == "memory:read"
    assert _answer(lambda: check(_client(), page(MCP), "second")) == refused
    assert check(_client(), page(MCP)) == "memory:read"
    assert _answer(lambda: check(_client(), page(SECOND_MCP))) == refused


_AUDIENCE = ("requested_resource", "settle_audience", "default_surface_audience")


def _calls(tree: ast.AST) -> list[ast.Call]:
    return [node for node in ast.walk(tree) if isinstance(node, ast.Call)]


def test_the_grants_hand_on_the_profile_of_their_server() -> None:
    tree = ast.parse(Path(oauth2_server.__file__).read_text(encoding="utf-8"))
    in_grants = [
        call
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name.endswith("Grant")
        for call in _calls(node)
        if ast.unparse(call.func) in _AUDIENCE
    ]
    assert len(in_grants) == 9
    for call in in_grants:
        assert ast.unparse(call.args[-1]) == "self.server.host_profile"
        assert not call.keywords

    elsewhere = []
    for path in sorted(SRC.rglob("*.py")):
        source = path.read_text(encoding="utf-8")
        if not any(name in source for name in _AUDIENCE):
            continue
        for call in _calls(ast.parse(source)):
            if ast.unparse(call.func).rsplit(".", 1)[-1] in _AUDIENCE:
                elsewhere.append((path.name, ast.unparse(call)))
    known = {ast.unparse(call) for call in in_grants}
    assert [call for call in elsewhere if call[1] not in known] == [
        ("oauth2_server.py", "requested_resource(payload, host_profile)")
    ]
    assert len(elsewhere) == len(in_grants) + 1


# --- what a row records ---------------------------------------------------------------


def _code_of(answer: Any) -> str:
    return parse_qs(urlparse(answer.location).query)["code"][0]


def _tokens(answer: Any) -> dict[str, Any]:
    assert answer.status_code == 200, answer.body
    return answer.body if isinstance(answer.body, dict) else json.loads(answer.body)


def test_a_code_of_the_default_profile_stores_null_and_a_new_grant_id(
    rows: OAuthRows,  # noqa: F811
) -> None:
    for _ in range(2):
        assert _code_of(rows.approve("default"))

    codes = rows.all(OAuth2AuthorizationCode)
    assert [code.host_profile for code in codes] == [None, None]
    ids = [code.grant_id for code in codes]
    assert all(isinstance(grant_id, uuid.UUID) for grant_id in ids)
    assert ids[0] != ids[1]


@pytest.mark.parametrize("named", [True, False], ids=["with_resource", "without_resource"])
@pytest.mark.parametrize("profile", ["default", "second"])
def test_the_grant_id_follows_code_token_refresh_refresh(
    rows: OAuthRows,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    profile: str,
    named: bool,
) -> None:
    use_profiles(monkeypatch, SECOND)
    own = {"default": MCP, "second": SECOND_MCP}[profile]
    resource = {"resource": own} if named else {}

    value = _code_of(rows.approve(profile, **resource))
    (code,) = rows.all(OAuth2AuthorizationCode)
    answer = _tokens(rows.exchange(profile, value, **resource))
    for _ in range(2):
        answer = _tokens(rows.refresh(profile, answer["refresh_token"], **resource))

    tokens = rows.all(OAuth2Token)
    assert len(tokens) == 3
    stored = None if profile == "default" else profile
    audience = own if named or profile == "second" else None
    for row in (code, *tokens):
        assert (row.host_profile, row.grant_id) == (stored, code.grant_id)
        assert row.resource == audience
    assert isinstance(code.grant_id, uuid.UUID)
    # The rotated rows are revoked and keep what they recorded.
    assert [row.refresh_token_revoked_at is None for row in tokens] == [False, False, True]


@pytest.mark.parametrize("profile", ["default", "second"])
def test_a_refresh_of_a_row_without_a_grant_id_keeps_none(
    rows: OAuthRows,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    profile: str,
) -> None:
    use_profiles(monkeypatch, SECOND)
    seeded = _seed_token(rows, profile, grant_id=None)
    _tokens(rows.refresh(profile, seeded.value))
    assert [row.grant_id for row in rows.all(OAuth2Token)] == [None, None]


def _seed_token(oauth: OAuthRows, profile: str, role: str = "web", **columns: Any) -> Seeded:
    """A live token of ``profile``, of the client ``role`` of that profile."""
    return oauth.token(
        client=client_id_of(role, profile),
        profile=None if profile == "default" else profile,
        resource=own_resource(profile),
        **columns,
    )


@pytest.mark.parametrize("profile", ["default", "second"])
def test_the_kept_refresh_token_path_writes_neither_column(
    rows: OAuthRows,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    profile: str,
) -> None:
    use_profiles(monkeypatch, SECOND)
    seeded = _seed_token(rows, profile, "kept", grant_id=uuid.uuid4())
    before = rows.columns(seeded)
    statements: list[str] = []

    @event.listens_for(rows.engine, "before_cursor_execute")
    def _record(conn, cursor, statement, parameters, context, executemany) -> None:
        statements.append(" ".join(statement.split()))

    _tokens(rows.refresh(profile, seeded.value, client_id_of("kept", profile)))

    after = rows.columns(seeded)
    assert before is not None and after is not None
    assert rows.counts()["oauth_tokens"] == 1
    assert after["access_token"] != before["access_token"]
    for column in ("host_profile", "grant_id", "refresh_token"):
        assert after[column] == before[column]
    (update,) = [s for s in statements if s.startswith("UPDATE oauth_tokens")]
    assignments = update.split(" SET ")[1].split(" WHERE ")[0].split(", ")
    assert {assignment.split("=")[0] for assignment in assignments} == {
        "access_token",
        "access_token_revoked_at",
        "issued_at",
        "expires_in",
        "token_type",
        "scope",
        "resource",
    }


def test_a_device_approval_makes_the_grant_id_and_the_token_carries_it(
    rows: OAuthRows,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _not_limited(*_args: Any) -> bool:
        return False

    monkeypatch.setattr(oauth_routes, "_device_flow_rate_limited", _not_limited)
    started = TestClient(app, base_url="https://testserver").post(
        "/api/v1/oauth/device/authorize", data={"client_id": client_id_of("device")}
    )
    assert started.status_code == 200, started.text
    (written,) = rows.all(OAuth2DeviceCode)
    assert (written.host_profile, written.grant_id) == (None, None)

    def decide(user_code: str, approve: bool) -> None:
        oauth_routes._confirm_device_sync(
            user_id=USER_ID,
            session_id=SESSION_ID,
            user_code=user_code,
            approve=approve,
            host_profile="default",
        )

    denied = rows.device()
    decide(denied.other, False)
    after = rows.columns(denied)
    assert after is not None and after["denied_at"] is not None
    assert after["grant_id"] is None

    decide(started.json()["user_code"], True)
    approved = rows.columns(Seeded(OAuth2DeviceCode, written.id, written.device_code))
    assert approved is not None
    assert isinstance(approved["grant_id"], uuid.UUID)
    assert approved["user_id"] == USER_ID
    assert approved["authorized_at"] is not None

    _tokens(rows.poll(written.device_code))
    (token,) = rows.all(OAuth2Token)
    assert (token.host_profile, token.grant_id) == (None, approved["grant_id"])


@pytest.mark.parametrize("profile", ["default", "second"])
def test_the_fallback_writer_stores_the_profile_of_the_server(
    rows: OAuthRows,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    profile: str,
) -> None:
    use_profiles(monkeypatch, SECOND)
    request = SimpleNamespace(
        client=SimpleNamespace(client_id=client_id_of("web", profile)),
        user=SimpleNamespace(user_id=USER_ID),
        grant_type="authorization_code",
    )
    with rows.factory() as db:
        server = create_authorization_server(db, host_profile=profile).server
        server.save_token({"access_token": "a", "refresh_token": "r"}, request)

    (token,) = rows.all(OAuth2Token)
    assert token.host_profile == (None if profile == "default" else profile)
    assert token.grant_id is None


def test_no_token_writer_passes_the_profile_as_a_keyword() -> None:
    names = {
        "save_token",
        "filter_by",
        "OAuth2AuthorizationCode",
        "OAuth2DeviceCode",
        "OAuth2Token",
    }
    seen = set()
    for path in sorted(SRC.rglob("*.py")):
        for call in _calls(ast.parse(path.read_text(encoding="utf-8"))):
            name = ast.unparse(call.func).rsplit(".", 1)[-1]
            if name in names:
                seen.add(name)
                assert "host_profile" not in {keyword.arg for keyword in call.keywords}, path
    assert seen == names


# --- what a server finds --------------------------------------------------------------


def _seed_code(oauth: OAuthRows, profile: str, client_profile: str, **columns: Any) -> Seeded:
    return oauth.code(
        client=client_id_of("web", client_profile),
        profile=None if profile == "default" else profile,
        resource=own_resource(profile),
        grant_id=uuid.uuid4(),
        **columns,
    )


#: How a row of ``row`` is seeded for the client of ``server``, and presented there.
SEEDS: dict[str, Callable[[OAuthRows, str, str], Seeded]] = {
    "code": lambda oauth, row, server: _seed_code(oauth, row, server),
    "expired_code": lambda oauth, row, server: _seed_code(oauth, row, server, expires_in=-60),
    "refresh": lambda oauth, row, server: _token_for(oauth, row, server),
    "revoked_refresh": lambda oauth, row, server: _token_for(
        oauth, row, server, revoked_at=utcnow()
    ),
    "device_code": lambda oauth, row, server: oauth.device(
        client=client_id_of("device", server),
        profile=None if row == "default" else row,
        approved=True,
        grant_id=uuid.uuid4(),
    ),
}


def _token_for(oauth: OAuthRows, row: str, server: str, **columns: Any) -> Seeded:
    return oauth.token(
        client=client_id_of("web", server),
        profile=None if row == "default" else row,
        resource=own_resource(row),
        grant_id=uuid.uuid4(),
        **columns,
    )


def _present(oauth: OAuthRows, kind: str, server: str, seeded: Seeded) -> Any:
    if kind.endswith("refresh"):
        return oauth.refresh(server, seeded.value)
    if kind == "device_code":
        return oauth.poll(seeded.value)
    return oauth.exchange(server, seeded.value)


@pytest.mark.parametrize(
    ("server", "row", "kind"),
    [
        (server, row, kind)
        for server, row in (("default", "second"), ("second", "default"), ("second", "third"))
        for kind in SEEDS
        if kind != "device_code" or server == "default"
    ],
)
def test_a_row_of_another_profile_is_an_unknown_row(
    rows: OAuthRows,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    server: str,
    row: str,
    kind: str,
) -> None:
    use_profiles(monkeypatch, SECOND, THIRD)
    seeded = SEEDS[kind](rows, row, server)
    before, counts = rows.columns(seeded), rows.counts()

    answer = _present(rows, kind, server, seeded)

    pin = kind.removeprefix("expired_").removeprefix("revoked_")
    assert (answer.status_code, answer.body) == UNKNOWN_GRANT_ANSWERS[pin]
    assert rows.log.events() == UNKNOWN_GRANT_EVENTS[pin]
    assert rows.columns(seeded) == before
    assert rows.counts() == counts


@pytest.mark.parametrize(
    ("server", "kind"),
    [
        ("default", "code"),
        ("default", "refresh"),
        ("default", "device_code"),
        ("second", "code"),
        ("second", "refresh"),
    ],
)
def test_a_row_of_the_servers_profile_is_found(
    rows: OAuthRows,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    server: str,
    kind: str,
) -> None:
    use_profiles(monkeypatch, SECOND, THIRD)
    seeded = SEEDS[kind](rows, server, server)
    assert _tokens(_present(rows, kind, server, seeded))["access_token"]


@pytest.mark.parametrize("kind", ["code", "refresh"])
def test_a_refused_row_still_works_once_at_its_own_server(
    rows: OAuthRows,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> None:
    use_profiles(monkeypatch, SECOND)
    seeded = SEEDS[kind](rows, "second", "second")
    web = client_id_of("web", "second")

    def present(server: str) -> Any:
        # The client is one of the server that is asked; the row is not.
        with rows.factory() as db:
            client = db.query(OAuth2Client).filter_by(client_id=web).one()
            client.host_profile = None if server == "default" else server
            # The move is older than the code, which would be refused otherwise (#3413).
            client.updated_at = utcnow() - timedelta(hours=1)
            db.commit()
        ask = rows.exchange if kind == "code" else rows.refresh
        return ask(server, seeded.value, web)

    elsewhere = present("default")
    assert (elsewhere.status_code, elsewhere.body) == UNKNOWN_GRANT_ANSWERS[kind]
    assert _tokens(present("second"))["access_token"]
    again = present("second")
    assert (again.status_code, again.body) == UNKNOWN_GRANT_ANSWERS[kind]


def test_the_user_code_of_another_profile_gives_no_user_grant(
    rows: OAuthRows,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    use_profiles(monkeypatch, SECOND)
    found = rows.device(approved=True)
    other = rows.device(profile="second", approved=True)
    with rows.factory() as db:
        server = create_authorization_server(db, host_profile="default").server
        (grant,) = [cls for cls, _ in server._token_grants if hasattr(cls, "query_user_grant")]
        device_grant = grant(None, server)
        assert device_grant.query_user_grant(found.other) is not None
        assert device_grant.query_user_grant(other.other) is None


# --- the end of one grant (#3410) ----------------------------------------------------


def _changed(before: dict[str, Any] | None, after: dict[str, Any] | None) -> set[str]:
    assert before is not None and after is not None
    return {key for key, value in after.items() if value != before[key]}


STAMPS = {"access_token_revoked_at", "refresh_token_revoked_at"}


@pytest.fixture
def _second(monkeypatch: pytest.MonkeyPatch) -> None:
    use_profiles(monkeypatch, SECOND)


@pytest.mark.usefixtures("_second")
@pytest.mark.parametrize(
    ("profile", "changed"), [("default", STAMPS), ("second", {*STAMPS, "revoked"})]
)
def test_a_revocation_of_the_newest_refresh_token(
    rows: OAuthRows,  # noqa: F811
    profile: str,
    changed: set[str],
) -> None:
    grant, other = rows.grant(profile), rows.grant(profile)
    before, untouched = rows.grant_state(grant), rows.grant_state(other)

    answer = rows.revoke(profile, grant.live.value)

    assert (answer.status_code, answer.json()) == (200, {"status": "ok"})
    after = rows.grant_state(grant)
    assert after[:2] == before[:2]
    assert _changed(before[2], after[2]) == changed
    refused = rows.refresh(profile, grant.live.value)
    assert (refused.status_code, refused.body) == UNKNOWN_GRANT_ANSWERS["refresh"]
    assert rows.grant_state(other) == untouched
    assert rows.refresh(profile, other.live.value).status_code == 200


@pytest.mark.usefixtures("_second")
@pytest.mark.parametrize("how", ["revoke", "refresh"])
@pytest.mark.parametrize(("profile", "ends"), [("default", False), ("second", True)])
def test_a_rotated_refresh_token_ends_the_grant_of_an_additional_profile(
    rows: OAuthRows,  # noqa: F811
    how: str,
    profile: str,
    ends: bool,
) -> None:
    grant, other = rows.grant(profile), rows.grant(profile)
    before, untouched = rows.grant_state(grant), rows.grant_state(other)

    if how == "revoke":
        answer = rows.revoke(profile, grant.rotated[0].value)
        assert (answer.status_code, answer.json()) == (200, {"status": "ok"})
    else:
        answer = rows.refresh(profile, grant.rotated[0].value)
        assert (answer.status_code, answer.body) == UNKNOWN_GRANT_ANSWERS["refresh"]

    after = rows.grant_state(grant)
    assert after[:2] == before[:2]
    assert _changed(before[2], after[2]) == ({*STAMPS, "revoked"} if ends else set())
    assert rows.refresh(profile, grant.live.value).status_code == (400 if ends else 200)
    assert rows.grant_state(other) == untouched


@pytest.mark.usefixtures("_second")
@pytest.mark.parametrize("profile", ["default", "second"])
def test_a_revocation_of_an_access_token_stamps_that_token_only(
    rows: OAuthRows,  # noqa: F811
    profile: str,
) -> None:
    grant = rows.grant(profile)
    before = rows.grant_state(grant)

    answer = rows.revoke(profile, grant.live.other)

    assert (answer.status_code, answer.json()) == (200, {"status": "ok"})
    after = rows.grant_state(grant)
    assert after[:2] == before[:2]
    assert _changed(before[2], after[2]) == {"access_token_revoked_at"}
    assert rows.refresh(profile, grant.live.value).status_code == 200


@pytest.mark.usefixtures("_second")
@pytest.mark.parametrize("profile", ["default", "second"])
@pytest.mark.parametrize("newest", [True, False])
def test_the_token_of_another_client_changes_nothing(
    rows: OAuthRows,  # noqa: F811
    profile: str,
    newest: bool,
) -> None:
    grant = rows.grant(profile)
    value = (grant.live if newest else grant.rotated[0]).value
    before = rows.grant_state(grant)
    # A public client of the same profile that the token was not issued to.
    stranger = client_id_of("kept", profile)

    revoked = rows.revoke(profile, value, stranger)
    refreshed = rows.refresh(profile, value, stranger)

    assert (revoked.status_code, revoked.json()) == (200, {"status": "ok"})
    assert (refreshed.status_code, refreshed.body) == UNKNOWN_GRANT_ANSWERS["refresh"]
    assert rows.grant_state(grant) == before


@pytest.mark.usefixtures("_second")
def test_a_row_without_a_grant_id_stands_for_itself(
    rows: OAuthRows,  # noqa: F811
) -> None:
    first, second = rows.grant("second", with_id=False), rows.grant("second", with_id=False)
    before, untouched = rows.grant_state(first), rows.grant_state(second)

    refused = rows.refresh("second", first.rotated[0].value)
    assert (refused.status_code, refused.body) == UNKNOWN_GRANT_ANSWERS["refresh"]
    assert rows.grant_state(first) == before

    answer = rows.revoke("second", first.live.value)
    assert (answer.status_code, answer.json()) == (200, {"status": "ok"})
    after = rows.grant_state(first)
    assert after[:2] == before[:2]
    assert _changed(before[2], after[2]) == STAMPS
    assert rows.grant_state(second) == untouched


@pytest.mark.parametrize(
    ("host_profile", "grant_id"), [("second", None), ("default", uuid.uuid4())]
)
def test_a_grant_is_ended_by_its_id_on_an_additional_profile_only(
    host_profile: str, grant_id: Any
) -> None:
    statements = grant_end_statements(USER_ID, host_profile=host_profile, grant_id=grant_id)
    with pytest.raises(ValueError, match="additional host profile"):
        next(statements)
