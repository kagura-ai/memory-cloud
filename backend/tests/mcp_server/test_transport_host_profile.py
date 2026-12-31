"""The MCP endpoint on the host of an additional host profile (#3403).

A session of the endpoint belongs to the host profile of the request that
opened it, and a request of another profile is answered like one of another
account. An additional profile serves its own ``Origin`` only. A session cookie
and an API key are no credential there, nor is an OAuth access token that is not
bound to its MCP resource; the accepted one is in ``test_mcp_profile_endpoint.py``.
``mcp_asgi_app`` is called directly; the ``Host`` header selects the profile.
"""

from __future__ import annotations

import ast
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

import mcp_server.transport as transport
import mcp_server.transport_stateless as transport_stateless
from mcp_server.profile_connection import ProfileConnection
from tests.auth._host_profiles import SECOND, THIRD, use_profiles
from tests.mcp_server.test_mcp_host_profile_pins import (
    ACCOUNT,
    COOKIE,
    DEFAULT_HOST,
    DEFAULT_ORIGINS,
    INITIALIZE,
    JSON_TYPE,
    KEY,
    LONG_AGO,
    MINTED,
    NO_CREDENTIAL,
    ORIGIN_REFUSED,
    TOKEN,
    UNKNOWN_BEARER,
    UNKNOWN_KEY_WARNINGS,
    Answer,
    Endpoint,
    admit,
    bearer,
    era,
    make_endpoint,
    replace_stores,
    warnings,
)

SRC = Path(__file__).resolve().parents[2] / "src"
SECOND_HOST = b"second.example.org"
THIRD_HOST = b"third.example.net"
# #3420: on an additional profile the challenge names that profile and its document.
_METADATA_HERE = (
    b'resource_metadata="https://second.example.org/.well-known/oauth-protected-resource/mcp"'
)
NO_CREDENTIAL_CHALLENGE_HERE = b'Bearer realm="second.example.org", ' + _METADATA_HERE
UNKNOWN_BEARER_CHALLENGE_HERE = (
    b'Bearer realm="second.example.org", error="invalid_token", '
    b'error_description="Invalid or expired Bearer token", '
) + _METADATA_HERE


def _id(value: Any) -> str:
    return value.decode() if isinstance(value, bytes) else str(value)


@pytest.fixture
def endpoint(monkeypatch: pytest.MonkeyPatch) -> Endpoint:
    """Two additional profiles are enabled; a request names its host itself."""
    use_profiles(monkeypatch, SECOND, THIRD)
    return make_endpoint(monkeypatch, DEFAULT_HOST)


@pytest.fixture
def admitted(endpoint: Endpoint, monkeypatch: pytest.MonkeyPatch) -> Endpoint:
    """Admits one account on every host, whatever the request carries.
    Its workspace is the same on every host, so only the profile tells two
    sessions apart."""
    admit(monkeypatch, endpoint)

    async def connection(_user_id: str, *, host_profile: str) -> ProfileConnection:
        return ProfileConnection(endpoint.workspace, None)  # type: ignore[arg-type]

    monkeypatch.setattr(transport, "resolve_profile_connection", connection)
    return endpoint


# ------------------------------------------------------------------- sessions


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("host", "profile"), [(DEFAULT_HOST, "default"), (SECOND_HOST, "second")], ids=_id
)
async def test_a_session_records_the_profile_of_its_host(
    admitted: Endpoint, host: bytes, profile: str
) -> None:
    session_id = await admitted.open(host)
    assert admitted.manager._sessions[session_id].host_profile == profile


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("opened", "asked"),
    [(DEFAULT_HOST, SECOND_HOST), (SECOND_HOST, DEFAULT_HOST), (SECOND_HOST, THIRD_HOST)],
    ids=_id,
)
async def test_a_post_from_another_profile_is_answered_as_a_session_not_owned(
    admitted: Endpoint, monkeypatch: pytest.MonkeyPatch, opened: bytes, asked: bytes
) -> None:
    session_id = await admitted.open(opened)
    session = admitted.manager._sessions[session_id]
    session.last_active_at = LONG_AGO
    handled: list[Any] = []

    async def handler(*args: Any) -> None:
        handled.append(args)

    monkeypatch.setattr(transport, "handle_streamable_http_post", handler)
    answer = await admitted.named(session_id, host=asked)
    # What another account gets for the same id on the session's own profile.
    admitted.account = "user-2"
    not_owned = await admitted.named(session_id, host=opened)
    assert answer.status == 404
    assert answer == not_owned
    assert session.last_active_at == LONG_AGO
    assert handled == []


@pytest.mark.asyncio
async def test_a_delete_from_another_profile_ends_nothing(admitted: Endpoint) -> None:
    session_id = await admitted.open()
    assert (await admitted.named(session_id, "DELETE", host=SECOND_HOST)).status == 404
    assert (await admitted.named(session_id)).status == 200


@pytest.mark.asyncio
async def test_a_get_from_another_profile_is_404(admitted: Endpoint) -> None:
    session_id = await admitted.open()
    assert (await admitted.named(session_id, "GET", host=SECOND_HOST)).status == 404
    assert (await admitted.named(session_id, "GET")).status == 405


@pytest.mark.asyncio
async def test_an_unknown_minted_id_is_adopted_under_the_requests_profile(
    admitted: Endpoint,
) -> None:
    assert (await admitted.named(MINTED, host=SECOND_HOST)).status == 200
    assert admitted.manager._sessions[MINTED].host_profile == "second"
    assert (await admitted.named(MINTED)).status == 404


@pytest.mark.asyncio
async def test_an_id_adopted_meanwhile_by_another_profile_is_404(
    admitted: Endpoint, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = admitted.manager
    held = await manager.get_or_create_session(ACCOUNT, None, MINTED)
    held.last_active_at = LONG_AGO

    async def missing(*_args: Any, **_kwargs: Any) -> tuple[str, None]:
        return "missing", None

    # The lookup ran before the other request adopted the id.
    monkeypatch.setattr(manager, "get_owned_session", missing)
    assert (await admitted.named(MINTED, host=SECOND_HOST)).status == 404
    assert manager._sessions == {MINTED: held}
    assert held.last_active_at == LONG_AGO


class _RecordingManager:
    """Records the profile each call of the transport passes."""

    def __init__(self, lookup: str) -> None:
        self.lookup = lookup
        self.calls: list[tuple[str, str | None]] = []
        self.session = SimpleNamespace(session_id=MINTED, user_id=ACCOUNT, workspace_id=None)

    async def get_owned_session(self, *_args: Any, **kwargs: Any) -> tuple[str, Any]:
        self.calls.append(("get_owned_session", kwargs.get("host_profile")))
        return self.lookup, self.session if self.lookup == "owned" else None

    async def get_or_create_session(self, **kwargs: Any) -> Any:
        self.calls.append(("get_or_create_session", kwargs.get("host_profile")))
        return self.session

    async def terminate_session(self, _session_id: str) -> None:
        pass


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("host", "profile"), [(DEFAULT_HOST, "default"), (SECOND_HOST, "second")], ids=_id
)
@pytest.mark.parametrize(
    ("method", "named", "lookup", "status", "expected"),
    [
        ("POST", False, "missing", 200, ["get_or_create_session"]),
        ("POST", True, "owned", 200, ["get_owned_session"]),
        ("POST", True, "missing", 200, ["get_owned_session", "get_or_create_session"]),
        ("DELETE", True, "owned", 204, ["get_owned_session"]),
        ("GET", True, "owned", 405, ["get_owned_session"]),
    ],
    ids=["open", "use", "adopt", "delete", "get"],
)
async def test_every_session_call_passes_the_requests_profile(
    admitted: Endpoint,
    monkeypatch: pytest.MonkeyPatch,
    host: bytes,
    profile: str,
    method: str,
    named: bool,
    lookup: str,
    status: int,
    expected: list[str],
) -> None:
    async def handler(_scope: Any, _receive: Any, send: Any, *_rest: Any) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"{}"})

    monkeypatch.setattr(transport, "handle_streamable_http_post", handler)
    manager = admitted.manager = _RecordingManager(lookup)
    if named:
        answer = await admitted.named(MINTED, method, host=host)
    else:
        answer = await admitted.call(INITIALIZE, host=host)
    assert answer.status == status
    assert manager.calls == [(name, profile) for name in expected]


#: The functions of the endpoint that take the host profile of a request.
PROFILED = frozenset(
    {
        "_allowed_origins",
        "_end_session",
        "_refuse_get_stream",
        "_reject_disallowed_origin",
        "get_or_create_session",
        "get_owned_session",
    }
)


def test_the_session_calls_of_the_transport_name_the_profile() -> None:
    """Every call of these functions passes the profile, with one exception.

    The public MCP endpoint passes none: its sessions are of a principal of
    their own and belong to the default profile, as does its Origin check.
    """
    without: Counter[tuple[str, str]] = Counter()
    callers: set[str] = set()
    for path in sorted(SRC.rglob("*.py")):
        file = path.relative_to(SRC).as_posix()
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call):
                continue
            name = getattr(node.func, "attr", None) or getattr(node.func, "id", None)
            if name not in PROFILED:
                continue
            callers.add(file)
            if not any(keyword.arg == "host_profile" for keyword in node.keywords):
                without[(file, name)] += 1
    assert callers == {"mcp_server/transport.py", "mcp_server/public/transport.py"}
    assert dict(without) == {
        ("mcp_server/public/transport.py", "_end_session"): 1,
        ("mcp_server/public/transport.py", "_reject_disallowed_origin"): 1,
        ("mcp_server/public/transport.py", "get_or_create_session"): 2,
        ("mcp_server/public/transport.py", "get_owned_session"): 1,
    }


# --------------------------------------------------------------------- Origin


@pytest.mark.usefixtures("endpoint")
def test_the_origin_set_of_each_profile() -> None:
    assert transport._allowed_origins() == set(DEFAULT_ORIGINS)
    assert transport._allowed_origins(host_profile="default") == set(DEFAULT_ORIGINS)
    assert transport._allowed_origins(host_profile="second") == {"https://second.example.org"}
    assert transport._allowed_origins(host_profile="third") == {"https://third.example.net"}
    # An id without an entry: nothing, never the default profile's set.
    assert transport._allowed_origins(host_profile="unknown") == set()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "origin",
    [
        "https://memory.example.com",
        "http://localhost:3000",
        "https://tools.example.com",
        "https://third.example.net",
        "https://www.second.example.org",
        "http://second.example.org",
        "null",
    ],
)
async def test_an_additional_profile_refuses_every_other_origin(
    admitted: Endpoint, origin: str
) -> None:
    answer = await admitted.call(INITIALIZE, {b"origin": origin.encode()}, host=SECOND_HOST)
    assert answer == Answer(403, [JSON_TYPE], ORIGIN_REFUSED)
    assert admitted.authenticated == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "origin", ["https://second.example.org", "https://SECOND.example.org:443", None]
)
async def test_an_additional_profile_serves_its_own_origin_and_no_origin(
    admitted: Endpoint, origin: str | None
) -> None:
    headers = {} if origin is None else {b"origin": origin.encode()}
    assert (await admitted.call(INITIALIZE, headers, host=SECOND_HOST)).status == 200
    assert admitted.authenticated == 1


@pytest.mark.asyncio
async def test_the_default_profile_refuses_the_origin_of_an_additional_profile(
    admitted: Endpoint,
) -> None:
    refused = await admitted.call(INITIALIZE, {b"origin": b"https://second.example.org"})
    assert refused == Answer(403, [JSON_TYPE], ORIGIN_REFUSED)
    assert admitted.authenticated == 0
    for origin in DEFAULT_ORIGINS:
        assert (await admitted.call(INITIALIZE, {b"origin": origin.encode()})).status == 200


@pytest.mark.asyncio
@pytest.mark.parametrize("host", [DEFAULT_HOST, SECOND_HOST], ids=_id)
async def test_the_origin_is_judged_before_the_credentials_on_every_profile(
    endpoint: Endpoint, monkeypatch: pytest.MonkeyPatch, host: bytes
) -> None:
    replace_stores(monkeypatch, endpoint)
    reads: list[bytes] = []

    async def verify(cookie: bytes, **_kwargs: Any) -> str:
        reads.append(cookie)
        return ACCOUNT

    monkeypatch.setattr("mcp_server.auth._verify_session_cookie", verify)
    for credential in (bearer(KEY), {b"cookie": COOKIE}, bearer(TOKEN)):
        headers = credential | {b"origin": b"https://other.example"}
        assert (await endpoint.call(INITIALIZE, headers, host=host)).status == 403
    assert endpoint.lookups == []
    assert reads == []


# ---------------------------------------------------------------- credentials

ERAS = pytest.mark.parametrize("era_name", ["session", "stateless"])
OTHER_RESOURCE = (
    "The access token was issued for a different resource. "
    "Re-authorize this server to get a token for it."
)


@pytest.fixture
def credentials(endpoint: Endpoint, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """The real authentication over readers that would accept every credential.

    ``cookies`` and ``handled`` record the reads of a session cookie and the
    requests that reached a handler.
    """
    replace_stores(monkeypatch, endpoint)
    state = SimpleNamespace(endpoint=endpoint, cookies=[], handled=[])

    async def verify(cookie: bytes, *, host_profile: str, **_kwargs: Any) -> str:
        state.cookies.append((cookie, host_profile))
        return ACCOUNT

    async def answered(send: Any) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"{}"})

    async def handle_post(_scope: Any, _receive: Any, send: Any, *_rest: Any) -> None:
        state.handled.append("session")
        await answered(send)

    async def handle_stateless(send: Any, *_args: Any, **_kwargs: Any) -> None:
        state.handled.append("stateless")
        await answered(send)

    monkeypatch.setattr("mcp_server.auth._verify_session_cookie", verify)
    monkeypatch.setattr(transport, "handle_streamable_http_post", handle_post)
    monkeypatch.setattr(transport_stateless, "handle_stateless_post", handle_stateless)

    async def send(
        era_name: str, credential: dict[bytes, bytes], host: bytes = SECOND_HOST
    ) -> Answer:
        body, headers = era(era_name)
        return await endpoint.call(body, headers | credential, host=host)

    state.send = send
    return state


@pytest.mark.asyncio
@ERAS
async def test_a_session_cookie_is_no_credential_on_an_additional_profile(
    credentials: SimpleNamespace, era_name: str
) -> None:
    # The answer of a request without credentials.
    assert await credentials.send(era_name, {b"cookie": COOKIE}) == Answer(
        401, [JSON_TYPE, [b"www-authenticate", NO_CREDENTIAL_CHALLENGE_HERE]], NO_CREDENTIAL
    )
    assert credentials.cookies == []


@pytest.mark.asyncio
@ERAS
async def test_an_api_key_is_refused_without_a_lookup_on_an_additional_profile(
    credentials: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    era_name: str,
) -> None:
    rejected = AsyncMock()
    monkeypatch.setattr("services.sign_in_records.record_rejected_credential", rejected)
    # The answer of an unknown key.
    assert await credentials.send(era_name, bearer(KEY)) == Answer(
        401, [JSON_TYPE, [b"www-authenticate", UNKNOWN_BEARER_CHALLENGE_HERE]], UNKNOWN_BEARER
    )
    assert credentials.endpoint.lookups == []
    rejected.assert_awaited_once_with(None, kind="api_key", credential=KEY, surface="mcp")
    assert warnings(caplog) == UNKNOWN_KEY_WARNINGS


@pytest.mark.asyncio
@ERAS
async def test_a_live_token_is_refused_on_an_additional_profile(
    credentials: SimpleNamespace, era_name: str
) -> None:
    answer = await credentials.send(era_name, bearer(TOKEN))
    assert answer.status == 401
    assert answer.body == (
        f'{{"error": "invalid_token", "error_description": "{OTHER_RESOURCE}"}}'.encode()
    )
    assert credentials.endpoint.lookups == [("oauth", TOKEN)]


@pytest.mark.asyncio
@ERAS
async def test_an_unknown_token_is_refused_on_an_additional_profile(
    credentials: SimpleNamespace, era_name: str
) -> None:
    credentials.endpoint.token_known = False
    assert await credentials.send(era_name, bearer(TOKEN)) == Answer(
        401, [JSON_TYPE, [b"www-authenticate", UNKNOWN_BEARER_CHALLENGE_HERE]], UNKNOWN_BEARER
    )
    assert credentials.endpoint.lookups == [("oauth", TOKEN)]


@pytest.mark.asyncio
@ERAS
async def test_no_credential_opens_a_session_on_an_additional_profile(
    credentials: SimpleNamespace, era_name: str
) -> None:
    for credential in ({b"cookie": COOKIE}, bearer(KEY), bearer(TOKEN), {}):
        assert (await credentials.send(era_name, credential)).status == 401
    credentials.endpoint.token_known = False
    assert (await credentials.send(era_name, bearer(TOKEN))).status == 401
    assert credentials.endpoint.manager._sessions == {}
    assert credentials.handled == []


@pytest.mark.asyncio
@ERAS
async def test_the_default_profile_takes_all_three_while_a_profile_is_enabled(
    credentials: SimpleNamespace, era_name: str
) -> None:
    for credential in ({b"cookie": COOKIE}, bearer(KEY), bearer(TOKEN)):
        assert (await credentials.send(era_name, credential, DEFAULT_HOST)).status == 200
    assert credentials.cookies == [(COOKIE, "default")]
    assert credentials.endpoint.lookups == [("api_key", KEY), ("oauth", TOKEN)]
    assert credentials.handled == [era_name] * 3
