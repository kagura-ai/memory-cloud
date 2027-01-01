"""An OAuth access token within the host profile of an MCP request (#3408).

The real ``authenticate_mcp_request`` and ``_verify_oauth2_token`` over the
session stand-in of ``tests/auth/test_oauth_bearer_profile.py``, which answers
a token only to a statement that asks for its host profile.
"""

from __future__ import annotations

import logging
from dataclasses import replace
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import pytest

import mcp_server.auth as mcp_auth
from auth import audience_policy
from auth.deployment_clients import DEPLOYMENT_PROVIDER
from auth.history_principal import get_history_principal
from auth.mcp_scopes import DCR_DEFAULT_SCOPE
from config.oauth_deployment_clients import DeploymentClient
from mcp_server.auth import (
    OAuthGrant,
    authenticate_mcp_request,
    get_mcp_oauth_scopes,
    granted_scopes,
)
from mcp_server.tools._helpers import get_mcp_credential_default_context
from tests.auth._host_profiles import LISTED, SECOND, use_profiles
from tests.auth.test_oauth_bearer_profile import ProfileDb, token_row
from tests.auth.test_oauth_usage_rest_hook import _install
from tests.mcp_server.test_mcp_host_profile_pins import ERAS, bearer, era, make_endpoint
from utils.exceptions import InvalidTokenError

ORIGIN = "https://memory.example.com"
TOKEN = "opaque-oauth-token"
CONTEXT = UUID("0b7f2c1e-4d3a-4e5f-9a8b-1c2d3e4f5a6b")
GRANT = UUID("7a1d9e40-52c6-4f0b-8f3e-6b5a4c3d2e1f")
UNKNOWN_LINE = "MCP auth failed: method=oauth2, reason=invalid_or_expired_token"
MISMATCH_LINE = "MCP auth failed: method=oauth2, reason=audience_mismatch"
OTHER_PROFILE = pytest.mark.parametrize(
    ("stored", "asked"), [("second", "default"), (None, "second")]
)


@pytest.fixture(autouse=True)
def _origin(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FRONTEND_URL", ORIGIN)
    monkeypatch.delenv("MCP_BASE_PATH", raising=False)


@pytest.fixture
def rejected(monkeypatch: pytest.MonkeyPatch) -> list[tuple[tuple, dict[str, Any]]]:
    """Every call for the record of a rejected credential."""
    calls: list[tuple[tuple, dict[str, Any]]] = []

    async def record(*args: Any, **kwargs: Any) -> None:
        calls.append((args, kwargs))

    monkeypatch.setattr("services.sign_in_records.record_rejected_credential", record)
    return calls


def use_db(monkeypatch: pytest.MonkeyPatch, db: ProfileDb) -> ProfileDb:
    async def sessions() -> Any:
        yield db

    monkeypatch.setattr("db.base.get_db", sessions)
    return db


def module_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.name == mcp_auth.__name__ and record.levelno >= logging.WARNING
    ]


async def refused(host_profile: str) -> str:
    """The message of the refusal; nothing of the credential is set."""
    with pytest.raises(InvalidTokenError) as caught:
        await authenticate_mcp_request(f"Bearer {TOKEN}", host_profile=host_profile)
    principal = get_history_principal()
    assert (principal.kind, principal.client_id) == ("unknown", None)
    assert get_mcp_oauth_scopes() is None
    assert get_mcp_credential_default_context() is None
    return str(caught.value)


@pytest.mark.parametrize("state", [{}, {"revoked": True}, {"expired": True}], ids=repr)
@OTHER_PROFILE
async def test_a_token_of_another_profile_is_an_unknown_token(
    monkeypatch, caplog, rejected, stored: str | None, asked: str, state: dict[str, bool]
) -> None:
    observer = _install(monkeypatch, "on")
    assert observer is not None
    answers = []
    for row in (None, token_row(host_profile=stored, **state)):
        caplog.clear()
        rejected.clear()
        db = use_db(monkeypatch, ProfileDb(row, default_context=CONTEXT))
        message = await refused(asked)
        answers.append(
            (
                message,
                module_lines(caplog),
                list(rejected),
                db.shapes,
                dict(observer._counts),
                dict(observer._refusals),
            )
        )
    assert answers[0] == answers[1]
    assert answers[1] == (
        "Invalid or expired Bearer token",
        [UNKNOWN_LINE],
        [((None,), {"kind": "oauth_bearer", "credential": TOKEN, "surface": "mcp"})],
        ["SELECT oauth_tokens"],
        {},
        {},
    )


@ERAS
@pytest.mark.parametrize(
    ("stored", "host"), [("second", b"memory.example.com"), (None, b"second.example.org")]
)
async def test_the_answer_on_the_wire_is_the_one_of_an_unknown_token(
    monkeypatch, era_name: str, stored: str | None, host: bytes
) -> None:
    use_profiles(monkeypatch, SECOND)
    endpoint = make_endpoint(monkeypatch, host)
    body, headers = era(era_name)
    use_db(monkeypatch, ProfileDb(None))
    unknown = await endpoint.call(body, headers | bearer(TOKEN))
    assert unknown.status == 401
    assert unknown.header(b"www-authenticate") is not None

    use_db(monkeypatch, ProfileDb(token_row(host_profile=stored)))
    assert await endpoint.call(body, headers | bearer(TOKEN)) == unknown


async def test_a_token_of_the_requests_own_additional_profile_without_an_audience_is_refused(
    monkeypatch, caplog, rejected
) -> None:
    observer = _install(monkeypatch, "on")
    assert observer is not None
    db = use_db(monkeypatch, ProfileDb(token_row(host_profile="second")))
    assert "different resource" in await refused("second")
    # #3419: the default context stored for the client is one of the default profile.
    assert db.shapes == ["SELECT oauth_tokens"]
    assert module_lines(caplog) == [MISMATCH_LINE]
    assert rejected == []
    assert observer._refusals == {("mcp", "audience_mismatch", "client-1"): 1}


# --------------------------------------------------------------- the credential


@pytest.mark.parametrize("grant_id", [GRANT, None], ids=["grant-id", "none"])
@pytest.mark.parametrize(("stored", "asked"), [("second", "second"), (None, "default")])
async def test_the_credential_carries_the_profile_and_the_grant_id(
    monkeypatch, stored: str | None, asked: str, grant_id: UUID | None
) -> None:
    row = token_row(host_profile=stored, grant_id=grant_id)
    use_db(monkeypatch, ProfileDb(row, default_context=CONTEXT))
    grant = await mcp_auth._verify_oauth2_token(TOKEN, host_profile=asked)
    assert grant is not None
    assert (grant.host_profile, grant.grant_id) == (asked, grant_id)
    assert (grant.user_id, grant.client_id, grant.default_context_id) == (
        "user-1",
        "client-1",
        CONTEXT if asked == "default" else None,
    )


def test_a_grant_built_without_them_is_one_of_the_default_profile() -> None:
    grant = OAuthGrant("user-1", "memory:read", None)
    assert (grant.host_profile, grant.grant_id) == ("default", None)


async def test_the_profile_is_a_required_keyword() -> None:
    with pytest.raises(TypeError):
        await mcp_auth._verify_oauth2_token(TOKEN)  # type: ignore[call-arg]


# ------------------------------------------- the registered scope of the client

SCOPE_LINE = "MCP OAuth client scope lookup failed: LookupError"
READ_CLIENT = ["SELECT oauth_tokens", "SELECT oauth_clients"]
#: On the default profile the default context stored for the client is read as well.
READ_ALL = [*READ_CLIENT, "SELECT oauth_grant_settings"]


def client_row(
    host_profile: str | None = None,
    scope: str | None = "memory:read",
    provider: str = "custom",
) -> SimpleNamespace:
    """A client row with every attribute the read looks at."""
    return SimpleNamespace(
        client_id="client-1",
        provider=provider,
        owner_id=None,
        workspace_id=None,
        host_profile=host_profile,
        scope=scope,
    )


async def grant_of(
    monkeypatch, client: Any, asked: str = "default"
) -> tuple[OAuthGrant, ProfileDb]:
    """The grant of a live token of ``asked`` that names no memory scope."""
    row = token_row(host_profile=None if asked == "default" else asked, scope="openid")
    db = use_db(monkeypatch, ProfileDb(row, client=client))
    grant = await mcp_auth._verify_oauth2_token(TOKEN, host_profile=asked)
    assert grant is not None
    assert db.shapes == (READ_ALL if asked == "default" else READ_CLIENT)
    return grant, db


def scopes_of(grant: OAuthGrant) -> frozenset[str]:
    return granted_scopes(
        grant.scope,
        grant.client_scope,
        client_scope_unavailable=grant.client_scope_unavailable,
    )


@pytest.mark.parametrize("scope", ["memory:read", None])
@pytest.mark.parametrize(("stored", "asked"), [(None, "default"), ("second", "second")])
async def test_the_registered_scope_of_a_client_of_the_tokens_profile(
    monkeypatch, caplog, stored: str | None, asked: str, scope: str | None
) -> None:
    grant, db = await grant_of(monkeypatch, client_row(stored, scope), asked)
    assert (grant.client_scope, grant.client_scope_unavailable) == (scope, False)
    assert module_lines(caplog) == []
    assert db.statements[1].compile().params == {"client_id_1": "client-1"}


@OTHER_PROFILE
async def test_a_client_of_another_profile_gives_no_memory_scope(
    monkeypatch, caplog, stored: str | None, asked: str
) -> None:
    grant, _db = await grant_of(monkeypatch, client_row(stored), asked)
    assert (grant.client_scope, grant.client_scope_unavailable) == (None, True)
    assert module_lines(caplog) == [SCOPE_LINE]
    assert scopes_of(grant) == {"openid"}


async def test_a_token_whose_client_is_of_another_profile_is_still_authenticated(
    monkeypatch,
) -> None:
    db = use_db(monkeypatch, ProfileDb(token_row(scope="openid"), client=client_row("second")))
    assert await authenticate_mcp_request(f"Bearer {TOKEN}") == ("user-1", None, None)
    assert get_mcp_oauth_scopes() == {"openid"}
    assert db.shapes == READ_ALL


@pytest.mark.parametrize("stored", [None, "listed", "second"])
async def test_a_deployment_defined_client_belongs_to_the_profile_its_entry_names(
    monkeypatch, caplog, stored: str | None
) -> None:
    use_profiles(monkeypatch, LISTED)
    entry = DeploymentClient(
        client_id="client-1",
        client_name="Deployment client",
        redirect_uris=("https://client.example.test/callback",),
        scope="memory:read",
        token_endpoint_auth_method="none",
        client_secret_sha256="0" * 64,
        host_profile="listed",
    )
    monkeypatch.setattr(
        "auth.deployment_clients.configured_deployment_client", lambda _client_id: entry
    )
    row = client_row(stored, provider=DEPLOYMENT_PROVIDER)
    grant, _db = await grant_of(monkeypatch, row)
    assert (grant.client_scope, grant.client_scope_unavailable) == (None, True)
    assert module_lines(caplog) == [SCOPE_LINE]
    assert scopes_of(grant) == {"openid"}
    assert await authenticate_mcp_request(f"Bearer {TOKEN}") == ("user-1", None, None)
    assert get_mcp_oauth_scopes() == {"openid"}

    # An entry that names no profile: a client of the default profile.
    caplog.clear()
    entry = replace(entry, host_profile="default")
    grant, _db = await grant_of(monkeypatch, row)
    assert (grant.client_scope, grant.client_scope_unavailable) == ("memory:read", False)
    assert module_lines(caplog) == []


async def test_a_client_id_without_a_row_keeps_the_default_registration_scope(
    monkeypatch, caplog
) -> None:
    grant, _db = await grant_of(monkeypatch, None)
    assert (grant.client_scope, grant.client_scope_unavailable) == (None, False)
    assert module_lines(caplog) == []
    assert scopes_of(grant) == {
        "openid",
        *(name for name in DCR_DEFAULT_SCOPE.split() if name.startswith("memory:")),
    }
    assert any(name.startswith("memory:") for name in scopes_of(grant))


@pytest.mark.parametrize("stored", [None, "second"])
async def test_a_token_that_names_a_memory_scope_reads_no_client(
    monkeypatch, stored: str | None
) -> None:
    db = use_db(monkeypatch, ProfileDb(token_row(), client=client_row(stored)))
    grant = await mcp_auth._verify_oauth2_token(TOKEN, host_profile="default")
    assert grant is not None
    assert (grant.client_scope, grant.client_scope_unavailable) == (None, False)
    assert db.shapes == ["SELECT oauth_tokens", "SELECT oauth_grant_settings"]


# ------------------------------------------------------------------ the audience


async def test_an_audience_on_a_listed_host_is_refused_as_another_resource(
    monkeypatch, caplog, rejected
) -> None:
    use_profiles(monkeypatch, LISTED)
    observer = _install(monkeypatch, "on")
    assert observer is not None
    answers = []
    for resource in ("https://other.example/api", "https://listed.example.org/aud"):
        caplog.clear()
        observer._refusals.clear()
        db = use_db(monkeypatch, ProfileDb(token_row(resource=resource)))
        message = await refused("default")
        answers.append((message, module_lines(caplog), db.shapes, dict(observer._refusals)))
    assert answers[0] == answers[1]
    message, lines, _shapes, refusals = answers[1]
    assert "different resource" in message
    assert lines == [MISMATCH_LINE]
    assert refusals == {("mcp", "audience_mismatch", "client-1"): 1}
    assert observer._counts == {}
    assert rejected == []


@pytest.mark.parametrize(
    ("asked", "stored", "resource", "judged"),
    [
        (
            "second",
            "second",
            "https://second.example.org/mcp",
            ("mcp", "additional", "profile_mcp"),
        ),
        ("second", "second", f"{ORIGIN}/mcp", ("mcp", "additional", "mcp")),
        ("default", None, "https://second.example.org/mcp", ("mcp", "default", "other_profile")),
        ("default", None, f"{ORIGIN}/mcp", ("mcp", "default", "mcp")),
    ],
)
async def test_the_verdict_is_asked_for_the_profile_of_the_request(
    monkeypatch, asked: str, stored: str | None, resource: str, judged: tuple[str, str, str]
) -> None:
    use_profiles(monkeypatch, SECOND)
    real = audience_policy.verdict
    calls: list[tuple[str, str, str]] = []

    def verdict(*args: str) -> str:
        calls.append(args)  # type: ignore[arg-type]
        return real(*args)

    monkeypatch.setattr(audience_policy, "verdict", verdict)
    use_db(monkeypatch, ProfileDb(token_row(host_profile=stored, resource=resource)))
    if judged[1:] in {("default", "mcp"), ("additional", "profile_mcp")}:
        answer = await authenticate_mcp_request(f"Bearer {TOKEN}", host_profile=asked)
        assert answer == ("user-1", None, None)
    else:
        assert "different resource" in await refused(asked)
    assert calls == [judged]
