"""The texts a client of the default host profile sees, recorded (#3427).

The answer over the request limit on the consent page, the Basic challenges, what the
MCP endpoint calls itself, the arguments of a password reset and three mails. Each is
asked with no ``HOST_PROFILES`` entry, with a listed one and with an enabled one, always
on the default host. The literals are never edited to follow a change.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

import mcp_server.tools as mcp_tools
import mcp_server.transport as transport
import services.email_providers.resend as resend_module
from api.main import app
from api.routes import oauth as oauth_routes
from api.routes import password as password_routes
from config.constants import APP_VERSION
from mcp_server.tools import restricted
from services import request_limits
from services.email_providers.resend import ResendEmailService
from tests.api.test_oauth_profile_authorize import Site, site  # noqa: F401 - a fixture
from tests.api.test_oauth_revoke_introspect import (
    CONFIDENTIAL,
    PUBLIC_A,
    _basic,
    db_factory,  # noqa: F401 - a fixture
)
from tests.auth._host_profiles import LISTED, SECOND, use_profiles
from tests.mcp_server.test_mcp_host_profile_pins import (
    DEFAULT_HOST,
    INITIALIZE,
    Endpoint,
    admit,
    make_endpoint,
)
from tests.mcp_server.test_transport_tool_profiles import _modern_headers, _modern_request

HOST = "memory.example.test"
OAUTH = "/api/v1/oauth"
STATES = pytest.mark.parametrize(
    "profiles", [(), (LISTED,), (SECOND,)], ids=["empty", "listed", "enabled"]
)
MALFORMED = {"Authorization": "Basic not-base64!"}

# --- the request limit of the consent page ----------------------------------------------------


@STATES
@pytest.mark.parametrize("method", ["GET", "POST"])
def test_the_consent_page_over_the_limit(
    site: Site,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    profiles: Any,
    method: str,
) -> None:
    use_profiles(monkeypatch, *profiles)
    monkeypatch.setattr(request_limits, "increment_counter", AsyncMock(return_value=11))
    monkeypatch.setattr(request_limits, "time", SimpleNamespace(time=lambda: 1_000_000))
    answer = site.ask(method, site.session("default"), host=HOST, headers={"accept": "text/html"})
    assert answer.status_code == 429
    assert answer.content == (
        b'{"error":"RATE-001","message":"Rate limit exceeded: 11/10 requests per minute",'
        b'"details":{"retry_after":60,"limit":10,"remaining":0,"reset":1000060}}'
    )
    assert dict(answer.headers) == {
        "content-length": "149",
        "content-type": "application/json",
        "x-ratelimit-limit": "10",
        "x-ratelimit-remaining": "0",
        "x-ratelimit-reset": "1000060",
        "retry-after": "60",
        "vary": "Origin",
    }


# --- the Basic challenges ---------------------------------------------------------------------

REALM = 'Basic realm="Kagura Memory Cloud OAuth"'
REQUIRED = "Client authentication is required."
FAILED = "Client authentication failed."
#: Case -> the form, the headers and the description of the 401.
ENDPOINT_REFUSALS: dict[str, tuple[dict[str, str], dict[str, str], str]] = {
    "malformed": ({}, MALFORMED, "Malformed client credentials."),
    "none": ({}, {}, REQUIRED),
    "unknown": ({"client_id": "no-such-client"}, {}, FAILED),
    "secret": ({}, _basic(CONFIDENTIAL, "wrong"), FAILED),
}


@pytest.fixture
def oauth_api(monkeypatch: pytest.MonkeyPatch, db_factory: Any) -> TestClient:  # noqa: F811
    """The application over the clients of ``db_factory``, asked on the default host."""
    monkeypatch.setattr(oauth_routes, "get_sync_session", db_factory)
    return TestClient(app, base_url=f"https://{HOST}")


def _refused(answer: Any, challenge: str, description: str) -> None:
    assert answer.status_code == 401
    assert answer.headers["www-authenticate"] == challenge
    assert answer.json() == {"error": "invalid_client", "error_description": description}


@STATES
@pytest.mark.parametrize("endpoint", ["revoke", "introspect"])
def test_the_challenge_of_revocation_and_introspection(
    oauth_api: TestClient, monkeypatch: pytest.MonkeyPatch, profiles: Any, endpoint: str
) -> None:
    use_profiles(monkeypatch, *profiles)
    for form, headers, description in ENDPOINT_REFUSALS.values():
        answer = oauth_api.post(f"{OAUTH}/{endpoint}", data={"token": "t", **form}, headers=headers)
        _refused(answer, REALM, description)


@STATES
def test_the_challenge_of_introspection_for_a_public_client(
    oauth_api: TestClient, monkeypatch: pytest.MonkeyPatch, profiles: Any
) -> None:
    use_profiles(monkeypatch, *profiles)
    form = {"token": "t", "client_id": PUBLIC_A}
    _refused(
        oauth_api.post(f"{OAUTH}/introspect", data=form),
        REALM,
        "This endpoint requires a confidential client's credentials.",
    )


#: Case -> the headers and the description of the 401 of the token endpoint.
TOKEN_REFUSALS: dict[str, tuple[dict[str, str], str]] = {
    "unknown": (_basic("no-such-client", "x"), "The client does not exist on this server."),
    "secret": (
        _basic(CONFIDENTIAL, "wrong"),
        "The client cannot authenticate with methods: "
        "['none', 'client_secret_post', 'client_secret_basic']",
    ),
    "malformed": (MALFORMED, "Malformed client credentials."),
}
TOKEN_FORM = {"grant_type": "authorization_code", "code": "c", "redirect_uri": "https://x.example"}


@STATES
@pytest.mark.parametrize("case", TOKEN_REFUSALS)
def test_the_challenge_of_the_token_endpoint(
    oauth_api: TestClient, monkeypatch: pytest.MonkeyPatch, profiles: Any, case: str
) -> None:
    use_profiles(monkeypatch, *profiles)
    headers, description = TOKEN_REFUSALS[case]
    answer = oauth_api.post(f"{OAUTH}/token", data=TOKEN_FORM, headers=headers)
    _refused(
        answer, f'Basic error="invalid_client", error_description="{description}"', description
    )


@STATES
def test_a_wrong_secret_in_the_form_has_no_challenge(
    oauth_api: TestClient, monkeypatch: pytest.MonkeyPatch, profiles: Any
) -> None:
    use_profiles(monkeypatch, *profiles)
    form = {**TOKEN_FORM, "client_id": "no-such-client", "client_secret": "wrong"}
    answer = oauth_api.post(f"{OAUTH}/token", data=form)
    assert (answer.status_code, answer.json()["error"]) == (400, "invalid_client")
    assert "www-authenticate" not in answer.headers


# --- the MCP endpoint -------------------------------------------------------------------------

SERVER = {"name": "kagura-memory-cloud", "version": APP_VERSION}
META = "io.modelcontextprotocol/serverInfo"


@pytest.fixture
def endpoint(monkeypatch: pytest.MonkeyPatch) -> Endpoint:
    """The endpoint for an admitted account; a tool answers a constant."""
    built = make_endpoint(monkeypatch, DEFAULT_HOST)
    admit(monkeypatch, built)
    result = [SimpleNamespace(type="text", text="{}")]
    monkeypatch.setattr(mcp_tools, "execute_tool_call", AsyncMock(return_value=result))
    return built


@STATES
@pytest.mark.asyncio
async def test_the_name_of_the_server(
    endpoint: Endpoint, monkeypatch: pytest.MonkeyPatch, profiles: Any
) -> None:
    use_profiles(monkeypatch, *profiles)
    opened = json.loads((await endpoint.call(INITIALIZE)).body)["result"]
    assert opened["serverInfo"] == SERVER

    async def ask(method: str, **params: Any) -> dict[str, Any]:
        body = _modern_request(method, **params)
        answer = await endpoint.call(body, _modern_headers(body))
        assert answer.status == 200, answer.body
        return json.loads(answer.body)["result"]["_meta"]

    assert await ask("server/discover") == {META: SERVER}
    assert await ask("ping") == {META: SERVER}
    assert await ask("tools/list") == {META: SERVER}
    assert await ask("tools/call", name="recall", arguments={}) == {META: SERVER}
    monkeypatch.setattr(restricted, "restricted_mode_active", lambda: True)
    assert await ask("tools/list") == {META: SERVER}


@STATES
@pytest.mark.asyncio
async def test_the_name_of_the_server_in_a_session(
    monkeypatch: pytest.MonkeyPatch, profiles: Any
) -> None:
    """``server/discover`` handed to the session handler itself."""
    use_profiles(monkeypatch, *profiles)
    sent: list[Any] = []

    async def send(message: Any) -> None:
        sent.append(message)

    scope = {"type": "http", "headers": [(b"host", DEFAULT_HOST)], "query_string": b""}
    session: Any = SimpleNamespace(session_id="mcp-1", user_id="user-1", workspace_id=None)
    body = {"jsonrpc": "2.0", "id": 1, "method": "server/discover"}
    await transport._dispatch_message(scope, send, session, body)
    assert json.loads(sent[1]["body"])["result"]["_meta"] == {META: SERVER}


# --- the password reset -----------------------------------------------------------------------


@STATES
def test_the_arguments_of_a_password_reset(monkeypatch: pytest.MonkeyPatch, profiles: Any) -> None:
    use_profiles(monkeypatch, *profiles)
    task = AsyncMock()
    monkeypatch.setattr(password_routes, "process_reset_request", task)
    monkeypatch.setattr(password_routes, "increment_counter", AsyncMock(return_value=1))
    answer = TestClient(app, base_url=f"https://{HOST}").post(
        "/api/v1/auth/password/reset-request",
        json={"email": " Person@Example.test "},
        headers={"user-agent": "pytest"},
    )
    assert answer.status_code == 202, answer.text
    task.assert_awaited_once_with(
        email="person@example.test", ip_address="testclient", user_agent="pytest"
    )


# --- the mails --------------------------------------------------------------------------------

LINK = "https://memory.example.test/a?token=t"
SIGN_IN = "https://memory.example.test/login"
FORGOT = "https://memory.example.test/password/forgot"
VERIFY = {"verify_url": LINK, "expires_in_minutes": 60}
EXISTS = {"sign_in_url": SIGN_IN, "reset_url": FORGOT}

#: Case -> the method, its arguments, the subject and the text.
MAILS: dict[str, tuple[str, dict[str, Any], str, str]] = {
    "reset": (
        "send_password_reset",
        {"reset_url": LINK, "expires_in_minutes": 30},
        "Reset your Kagura password",
        """\
We received a request to reset the password for your Kagura Memory
Cloud account.

Open the link below to choose a new password:

  https://memory.example.test/a?token=t

The link expires in 30 minutes and works once.
Resetting your password signs you out of every browser session,
disconnects every app and MCP client connected to your account
(they will ask you to sign in again) and removes your passkeys
and your Google / GitHub sign-ins (add them again from your
profile). API keys and other integration credentials keep working:
if you think someone else had access, review them in Settings.

If you did not ask for this, ignore this email — your password
stays unchanged.
""",
    ),
    "verify-en": (
        "send_signup_verification",
        {**VERIFY, "locale": None},
        "Finish creating your Kagura account",
        """\
Someone asked to create a Kagura Memory Cloud account with this
email address.

Open the link below and choose a password to create the account:

  https://memory.example.test/a?token=t

The link expires in 60 minutes and works once.

If you did not ask for this, ignore this email — no account is
created.
""",
    ),
    "verify-ja": (
        "send_signup_verification",
        {**VERIFY, "locale": "ja"},
        "Kagura アカウントの登録を完了してください",
        """\
Kagura Memory Cloud へのアカウント登録を受け付けました。

下のリンクを開いてパスワードを設定すると、アカウントが作成されます。

  https://memory.example.test/a?token=t

リンクの有効期限は 60 分で、1 回だけ使えます。

心当たりがない場合は、このメールを無視してください。アカウントは作成されません。
""",
    ),
    "exists-en": (
        "send_signup_account_exists",
        {**EXISTS, "locale": None},
        "You already have a Kagura account",
        """\
Someone asked to create a Kagura Memory Cloud account with this
email address, but the address already has an account.

Sign in the way you did before (Google, GitHub, or this email
address and your password):

  https://memory.example.test/login

If you forgot your password, you can reset it here:

  https://memory.example.test/password/forgot

If you did not ask for this, ignore this email — nothing changes.
""",
    ),
    "exists-ja": (
        "send_signup_account_exists",
        {**EXISTS, "locale": "ja"},
        "このメールアドレスの Kagura アカウントはすでにあります",
        """\
このメールアドレスで Kagura Memory Cloud のアカウント登録が
申し込まれましたが、このアドレスのアカウントはすでにあります。

これまでと同じ方法(Google、GitHub、またはメールアドレスとパスワード)で
サインインしてください:

  https://memory.example.test/login

パスワードを忘れた場合は、こちらから再設定できます:

  https://memory.example.test/password/forgot

心当たりがない場合は、このメールを無視してください。何も変更されません。
""",
    ),
}


@STATES
@pytest.mark.asyncio
@pytest.mark.parametrize("case", MAILS)
async def test_a_mail(monkeypatch: pytest.MonkeyPatch, profiles: Any, case: str) -> None:
    use_profiles(monkeypatch, *profiles)
    method, arguments, subject, text = MAILS[case]
    service = ResendEmailService(api_key="re_test", from_email="noreply@example.test")
    with patch.object(resend_module.resend.Emails, "send", return_value={"id": "m"}) as sent:
        assert await getattr(service, method)(to_email="person@example.test", **arguments) is True
    (mail,), _ = sent.call_args
    assert (mail["subject"], mail["text"]) == (subject, text)
