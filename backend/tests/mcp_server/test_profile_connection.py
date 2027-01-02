"""What a connection on an additional host profile may reach (#3419).

``resolve_profile_connection`` over stand-ins for its four reads, then
``mcp_asgi_app`` over a stand-in for ``resolve_profile_connection``. The real
rows are in ``tests/integration/test_mcp_profile_confinement_db.py``.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import pytest
from structlog.testing import capture_logs

import mcp_server.transport as transport
import mcp_server.transport_stateless as transport_stateless
from auth.history_principal import get_history_principal
from config.plan_tiers import PlanName
from mcp_server.auth import (
    ProfileCredential,
    get_mcp_notice_eligible,
    get_mcp_profile_credential,
    set_mcp_profile_credential,
)
from mcp_server.profile_connection import (
    ProfileConnection,
    ProfileConnectionRefusal,
    resolve_profile_connection,
)
from mcp_server.tools import _charge_workspace
from mcp_server.tools._default_context import NO_DEFAULT_CONTEXT
from mcp_server.tools._helpers import (
    get_mcp_credential_default_context,
    get_mcp_default_context_selection,
    get_mcp_guardrails_selection,
    get_mcp_key_workspace_scope,
    get_mcp_profile_context_unavailable,
    get_mcp_tool_view_query,
    set_mcp_credential_default_context,
    set_mcp_profile_context_unavailable,
)
from mcp_server.tools._workspace_binding import connection_is_unbound, get_mcp_workspace_binding
from services.guardrail_digest import GuardrailSelection
from services.profile_workspace import FixedContext
from services.request_limits import RequestAllowance
from tests.auth._host_profiles import SECOND, use_profiles
from tests.mcp_server.test_mcp_host_profile_pins import (
    ACCOUNT,
    DEFAULT_HOST,
    ERAS,
    JSON_TYPE,
    LONG_AGO,
    MINTED,
    TOKEN,
    Answer,
    Endpoint,
    bearer,
    era,
    make_endpoint,
)
from utils.exceptions import HostProfileAccessUnavailableError

pytestmark = pytest.mark.asyncio

SECOND_HOST = b"second.example.org"
CLIENT = "client-1"
WORKSPACE = UUID("0b7f2c1e-4d3a-4e5f-9a8b-1c2d3e4f5a6b")
CONTEXT = UUID("7a1d9e40-52c6-4f0b-8f3e-6b5a4c3d2e1f")
OTHER = UUID("3f0c5a77-8f0e-4a52-9d0c-2b1a4c5d6e7f")
PLAN = RequestAllowance(PlanName.BASIC, str(WORKSPACE))
NO_ACCESS = ProfileConnectionRefusal("no_access")
NO_WORKSPACE = ProfileConnectionRefusal("no_workspace")


@pytest.fixture(autouse=True)
def _credential() -> Iterator[None]:
    set_mcp_profile_credential(ProfileCredential(host_profile="second", client_id=CLIENT))
    yield
    set_mcp_profile_credential(None)
    set_mcp_credential_default_context(None)
    set_mcp_profile_context_unavailable(False)


# ---------------------------------------------------------------- the four reads


class _ReadOnlySession:
    """Only handed on: the module itself uses nothing of it."""

    def __getattribute__(self, name: str) -> Any:
        pytest.fail(f"the session was used: {name}")


@dataclass
class Reads:
    """The answers of the reads (an exception is raised), and what was called."""

    access: Any = "allow"
    workspace: Any = WORKSPACE
    context: Any = FixedContext(CONTEXT)
    plan: Any = PLAN
    calls: list[tuple[Any, ...]] = field(default_factory=list)
    opened: int = 0
    closed: int = 0

    def answer(self, value: Any) -> Any:
        if isinstance(value, BaseException):
            raise value
        return value


@pytest.fixture
def reads(monkeypatch) -> Reads:
    state = Reads()
    session = _ReadOnlySession()

    async def get_db() -> Any:
        state.opened += 1
        try:
            yield session
        finally:
            state.closed += 1

    async def access(user_id: str, *, host_profile: str, db: Any) -> Any:
        assert db is session
        state.calls.append(("access", user_id, host_profile))
        return state.answer(state.access)

    async def workspace(db: Any, user_id: str, *, host_profile: str) -> Any:
        assert db is session
        state.calls.append(("workspace", user_id, host_profile))
        return state.answer(state.workspace)

    async def context(db: Any, user_id: str, workspace_id: UUID, *, host_profile: str) -> Any:
        assert db is session
        state.calls.append(("context", user_id, workspace_id, host_profile))
        return state.answer(state.context)

    async def plan(db: Any, workspace_id: UUID) -> Any:
        assert db is session
        state.calls.append(("plan", workspace_id))
        return state.answer(state.plan)

    monkeypatch.setattr("db.base.get_db", get_db)
    monkeypatch.setattr("mcp_server.profile_connection.profile_access", access)
    monkeypatch.setattr("services.profile_workspace.owned_profile_workspace_id", workspace)
    monkeypatch.setattr("services.profile_workspace.profile_fixed_context", context)
    monkeypatch.setattr("services.request_limits.workspace_allowance", plan)
    return state


ACCESS = ("access", ACCOUNT, "second")
OWNED = ("workspace", ACCOUNT, "second")
FIXED_CONTEXT = ("context", ACCOUNT, WORKSPACE, "second")
THE_PLAN = ("plan", WORKSPACE)


@pytest.mark.parametrize(
    ("answers", "expected", "calls"),
    [
        (
            {},
            ProfileConnection(WORKSPACE, CONTEXT, PLAN),
            [ACCESS, OWNED, FIXED_CONTEXT, THE_PLAN],
        ),
        (
            {"context": FixedContext(None)},
            ProfileConnection(WORKSPACE, None, PLAN),
            [ACCESS, OWNED, FIXED_CONTEXT, THE_PLAN],
        ),
        (
            {"context": FixedContext(None, unavailable=True)},
            ProfileConnection(WORKSPACE, None, PLAN, context_unavailable=True),
            [ACCESS, OWNED, FIXED_CONTEXT, THE_PLAN],
        ),
        ({"workspace": None}, NO_WORKSPACE, [ACCESS, OWNED]),
        ({"access": "refuse"}, NO_ACCESS, [ACCESS]),
        ({"access": "start"}, NO_ACCESS, [ACCESS]),
        ({"access": "a-new-outcome"}, NO_ACCESS, [ACCESS]),
    ],
    ids=["allow", "not-prepared", "unavailable", "no-workspace", "refuse", "start", "unknown"],
)
async def test_the_outcomes(
    reads: Reads, answers: dict[str, Any], expected: Any, calls: list[tuple[Any, ...]]
) -> None:
    for name, value in answers.items():
        setattr(reads, name, value)
    assert await resolve_profile_connection(ACCOUNT, host_profile="second") == expected
    assert reads.calls == calls
    assert (reads.opened, reads.closed) == (1, 1)


@pytest.mark.parametrize(
    ("answers", "raised", "calls"),
    [
        ({"access": "unavailable"}, HostProfileAccessUnavailableError, [ACCESS]),
        ({"workspace": OSError("down")}, OSError, [ACCESS, OWNED]),
        ({"context": OSError("down")}, OSError, [ACCESS, OWNED, FIXED_CONTEXT]),
    ],
    ids=["access", "workspace", "context"],
)
async def test_a_failed_read_is_never_a_refusal(
    reads: Reads, answers: dict[str, Any], raised: type[Exception], calls: list[tuple[Any, ...]]
) -> None:
    for name, value in answers.items():
        setattr(reads, name, value)
    with pytest.raises(raised):
        await resolve_profile_connection(ACCOUNT, host_profile="second")
    assert reads.calls == calls
    assert (reads.opened, reads.closed) == (1, 1)


async def test_a_plan_that_is_not_read_limits_nothing(monkeypatch) -> None:
    rolled_back: list[bool] = []

    async def rollback() -> None:
        rolled_back.append(True)

    async def get_db() -> Any:
        yield SimpleNamespace(rollback=rollback)

    async def found(*_args: Any, **_kwargs: Any) -> Any:
        return WORKSPACE

    async def fixed(*_args: Any, **_kwargs: Any) -> Any:
        return FixedContext(CONTEXT)

    async def fails(_db: Any, _workspace_id: UUID) -> Any:
        raise OSError("a detail")

    async def allowed(*_args: Any, **_kwargs: Any) -> str:
        return "allow"

    monkeypatch.setattr("db.base.get_db", get_db)
    monkeypatch.setattr("mcp_server.profile_connection.profile_access", allowed)
    monkeypatch.setattr("services.profile_workspace.owned_profile_workspace_id", found)
    monkeypatch.setattr("services.profile_workspace.profile_fixed_context", fixed)
    monkeypatch.setattr("services.request_limits.workspace_allowance", fails)
    with capture_logs() as logs:
        connection = await resolve_profile_connection(ACCOUNT, host_profile="second")
    assert connection == ProfileConnection(WORKSPACE, CONTEXT, None)
    assert rolled_back == [True]
    assert logs == [{"event": "mcp_profile_plan_unread", "log_level": "error", "error": "OSError"}]


@pytest.mark.parametrize(
    "record", [None, ProfileCredential("third", CLIENT)], ids=["none", "third"]
)
async def test_a_request_without_the_record_of_its_profile_is_refused(
    reads: Reads, record: ProfileCredential | None
) -> None:
    set_mcp_profile_credential(record)
    with capture_logs() as logs:
        assert await resolve_profile_connection(ACCOUNT, host_profile="second") == NO_ACCESS
    assert logs == [
        {
            "event": "mcp_profile_connection_without_credential",
            "log_level": "error",
            "profile": "second",
        }
    ]
    assert (reads.calls, reads.opened) == ([], 0)


# ------------------------------------------------------------------ the endpoint


@dataclass
class Door:
    """The endpoint behind an admitting authentication, and what a handler saw."""

    endpoint: Endpoint
    resolved: Any = field(default_factory=lambda: ProfileConnection(WORKSPACE, CONTEXT))
    asked: list[tuple[str, str]] = field(default_factory=list)
    seen: list[SimpleNamespace] = field(default_factory=list)

    async def send(
        self,
        body: Any,
        headers: dict[bytes, bytes] | None = None,
        *,
        method: str = "POST",
        host: bytes = SECOND_HOST,
        query: bytes = b"",
        **scope: Any,
    ) -> Answer:
        raw = json.dumps(body).encode()
        messages: list[Any] = []

        async def receive() -> dict[str, Any]:
            return {"type": "http.request", "body": raw, "more_body": False}

        async def unread() -> dict[str, Any]:
            pytest.fail("the body was read")

        async def send(message: Any) -> None:
            messages.append(message)

        await transport.mcp_asgi_app(
            {
                "type": "http",
                "method": method,
                "path": "/mcp/",
                "query_string": query,
                "headers": [(b"host", host), *(headers or {}).items()],
                **scope,
            },
            receive if isinstance(self.resolved, ProfileConnection) else unread,
            send,
        )
        return Answer(
            messages[0]["status"],
            [list(header) for header in messages[0]["headers"]],
            b"".join(message.get("body", b"") for message in messages[1:]),
        )


async def _look(workspace_id: UUID | None) -> SimpleNamespace:
    """What a handler sees of the request."""
    return SimpleNamespace(
        workspace=workspace_id,
        scope=get_mcp_key_workspace_scope(),
        binding=get_mcp_workspace_binding(),
        unbound=connection_is_unbound(),
        charged=await _charge_workspace("remember", {}, ACCOUNT, workspace_id),
        default=get_mcp_credential_default_context(),
        unavailable=get_mcp_profile_context_unavailable(),
        url_default=get_mcp_default_context_selection(),
        guardrails=get_mcp_guardrails_selection(),
        view=get_mcp_tool_view_query(),
        history=get_history_principal().scope_workspace_id,
    )


CONFINED = SimpleNamespace(
    workspace=WORKSPACE,
    scope=WORKSPACE,
    binding="profile",
    unbound=False,
    charged=WORKSPACE,
    default=CONTEXT,
    unavailable=False,
    url_default=NO_DEFAULT_CONTEXT,
    guardrails=GuardrailSelection("off"),
    view=b"",
    history=WORKSPACE,
)


@pytest.fixture
def door(monkeypatch) -> Door:
    use_profiles(monkeypatch, SECOND)
    endpoint = make_endpoint(monkeypatch, SECOND_HOST)
    state = Door(endpoint)

    async def authenticate(**_kwargs: Any) -> tuple[str, None, None]:
        # A default of the credential that the connection does not work in.
        set_mcp_credential_default_context(OTHER)
        return ACCOUNT, None, None

    async def resolve(user_id: str, *, host_profile: str) -> Any:
        state.asked.append((user_id, host_profile))
        if isinstance(state.resolved, BaseException):
            raise state.resolved
        return state.resolved

    async def answered(send: Any) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"{}"})

    async def handle_post(_scope: Any, _receive: Any, send: Any, session: Any, *_: Any) -> None:
        state.seen.append(await _look(session.workspace_id))
        await answered(send)

    async def handle_stateless(send: Any, *_args: Any, workspace_id: Any, **_kwargs: Any) -> None:
        state.seen.append(await _look(workspace_id))
        await answered(send)

    monkeypatch.setattr(transport, "authenticate_mcp_request", authenticate)
    monkeypatch.setattr(transport, "resolve_profile_connection", resolve)
    monkeypatch.setattr(transport, "handle_streamable_http_post", handle_post)
    monkeypatch.setattr(transport_stateless, "handle_stateless_post", handle_stateless)
    return state


REFUSALS = [
    pytest.param(
        NO_ACCESS,
        b'{"error": "access_denied", "error_description": "This account cannot use this service."}',
        id="access",
    ),
    pytest.param(
        NO_WORKSPACE,
        b'{"error": "workspace_not_available", "error_description": '
        b'"No workspace is available for this connection."}',
        id="workspace",
    ),
]


@pytest.mark.parametrize(("refusal", "body"), REFUSALS)
@pytest.mark.parametrize(
    ("method", "era_name", "named"),
    [
        ("POST", "session", False),
        ("POST", "session", True),
        ("POST", "stateless", False),
        ("GET", "session", True),
        ("DELETE", "session", True),
    ],
)
async def test_a_refusal_comes_before_the_session(
    door: Door, refusal: Any, body: bytes, method: str, era_name: str, named: bool
) -> None:
    held = await door.endpoint.manager.get_or_create_session(
        ACCOUNT, WORKSPACE, MINTED, host_profile="second"
    )
    held.last_active_at = LONG_AGO
    door.resolved = refusal
    message, headers = era(era_name)
    if named:
        headers[b"mcp-session-id"] = MINTED.encode()
    # No ``WWW-Authenticate``: signing in again changes nothing.
    assert await door.send(message, headers, method=method) == Answer(403, [JSON_TYPE], body)
    assert door.endpoint.manager._sessions == {MINTED: held}
    assert held.last_active_at == LONG_AGO
    assert door.seen == []


@pytest.mark.parametrize("error", [HostProfileAccessUnavailableError(), OSError("secret detail")])
@ERAS
async def test_a_failed_read_is_a_503(door: Door, era_name: str, error: Exception) -> None:
    door.resolved = error
    answer = await door.send(*era(era_name))
    assert (answer.status, answer.header(b"retry-after")) == (503, b"5")
    assert answer.header(b"www-authenticate") is None
    payload = json.loads(answer.body)
    assert payload.pop("correlation_id")
    assert payload == {
        "error": "temporarily_unavailable",
        "error_description": "Could not verify credentials right now; retry shortly.",
    }
    assert door.endpoint.manager._sessions == {}


@pytest.mark.parametrize(
    "query",
    [b"", f"context={OTHER}&guardrails={OTHER}&profile=full&strict=1".encode(), b"context=x"],
    ids=["plain", "selections", "invalid"],
)
@ERAS
async def test_what_a_call_sees(door: Door, era_name: str, query: bytes) -> None:
    assert (await door.send(*era(era_name), query=query)).status == 200
    assert door.seen == [CONFINED]
    assert door.asked == [(ACCOUNT, "second")]


@ERAS
async def test_a_workspace_named_by_the_scope_is_not_read(door: Door, era_name: str) -> None:
    for value in (str(OTHER), "not-a-uuid"):
        answer = await door.send(*era(era_name), workspace_id_from_url=value)
        assert answer.status == 200
    assert door.seen == [CONFINED, CONFINED]


@ERAS
async def test_a_workspace_without_a_context_is_served(door: Door, era_name: str) -> None:
    for unavailable in (True, False):
        door.resolved = ProfileConnection(WORKSPACE, None, context_unavailable=unavailable)
        assert (await door.send(*era(era_name))).status == 200
        expected = {"default": None, "unavailable": unavailable}
        assert door.seen.pop() == SimpleNamespace(**(vars(CONFINED) | expected))


@ERAS
async def test_the_next_request_on_the_default_host_keeps_nothing(
    door: Door, monkeypatch, era_name: str
) -> None:
    door.endpoint.workspace = OTHER

    async def unbound(*_args: Any) -> None:
        return None

    monkeypatch.setattr(
        "mcp_server.tools._workspace_binding.resolve_default_context_binding", unbound
    )
    before = await door.send(*era(era_name), host=DEFAULT_HOST)
    assert before.status == 200
    assert door.asked == []
    # The stand-in authentication does not reset what the real one resets first.
    from auth.history_principal import set_history_principal

    assert (await door.send(*era(era_name))).status == 200
    set_history_principal()
    assert (await door.send(*era(era_name), host=DEFAULT_HOST)).status == 200
    first, confined, last = door.seen
    assert confined == CONFINED
    assert first == last
    assert (last.scope, last.binding, last.default) == (None, "unbound", OTHER)
    assert door.asked == [(ACCOUNT, "second")]


# ----------------------------------------------------------- the authentication


@pytest.mark.parametrize(
    ("host_profile", "eligible"), [("default", True), ("second", False)], ids=["default", "second"]
)
async def test_the_service_notices_belong_to_the_default_profile(
    monkeypatch, host_profile: str, eligible: bool
) -> None:
    import mcp_server.auth as mcp_auth
    from auth.mcp_resource import profile_mcp_resource_identifier

    use_profiles(monkeypatch, SECOND)

    async def verify(_token: str, *, host_profile: str) -> Any:
        resource = profile_mcp_resource_identifier(host_profile)
        return mcp_auth.OAuthGrant(
            ACCOUNT, "memory:read", resource, client_id=CLIENT, host_profile=host_profile
        )

    monkeypatch.setattr(mcp_auth, "_verify_oauth2_token", verify)
    header = bearer(TOKEN)[b"authorization"]
    await mcp_auth.authenticate_mcp_request(header, host_profile=host_profile)
    assert get_mcp_notice_eligible() is eligible
    assert (get_mcp_profile_credential() is None) is eligible
