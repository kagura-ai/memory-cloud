"""The grant code looks a client up within its server's host profile (#3406).

``query_client`` reads through the client loader, and the authorization server
hands it the profile the server was created for. The read runs on an in-memory
SQLite engine whose statements are recorded.
"""

from __future__ import annotations

import base64
import hashlib
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from authlib.oauth2.rfc6749.errors import InvalidClientError
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool
from structlog.testing import capture_logs

from auth.oauth2_server import (
    OAuth2AuthorizationServer,
    authenticate_client_secret_basic,
    query_client,
)
from models.auth import OAuth2Client
from tests.auth._host_profiles import SECOND, use_profiles

SECRET = "grant-lookup-client-secret"
UNKNOWN_LINE = "query_client: client_id=<unknown>, found=False"


def _row(client_id: str, host_profile: str | None = None) -> OAuth2Client:
    row = OAuth2Client(
        client_id=client_id,
        client_secret_hash=hashlib.sha256(SECRET.encode()).hexdigest(),
        client_name="OAuth client",
        redirect_uris=["https://client.example.test/callback"],
        grant_types=["authorization_code"],
        response_types=["code"],
        scope="memory:read",
        token_endpoint_auth_method="client_secret_basic",
        provider="custom",
    )
    row.host_profile = host_profile
    return row


@pytest.fixture
def session() -> Iterator[Session]:
    """``client-a`` of the default profile and ``client-b`` of ``second``, stored."""
    engine = create_engine("sqlite://", poolclass=StaticPool)
    OAuth2Client.__table__.create(engine)
    with Session(engine) as db:
        db.add_all([_row("client-a"), _row("client-b", "second")])
        db.commit()
        yield db
    engine.dispose()


@pytest.fixture
def statements(session: Session) -> list[str]:
    sent: list[str] = []

    @event.listens_for(session.get_bind(), "before_cursor_execute")
    def _record(conn, cursor, statement, parameters, context, executemany) -> None:
        sent.append(" ".join(statement.split()))

    return sent


@pytest.mark.parametrize(("own", "other"), [("client-a", "client-b"), ("client-b", "client-a")])
def test_the_lookup_finds_the_clients_of_its_profile(session, own, other) -> None:
    profile = "default" if own == "client-a" else "second"
    found = query_client(session, own, host_profile=profile)
    assert found is not None
    assert found.client_id == own
    assert query_client(session, other, host_profile=profile) is None


def test_a_client_of_another_profile_is_logged_as_an_unknown_id(session, statements) -> None:
    lines: dict[str, list[Any]] = {}
    sent: dict[str, list[str]] = {}
    for client_id in ("client-a", "client-b", "client-without-a-row"):
        statements.clear()
        with capture_logs() as logs:
            query_client(session, client_id, host_profile="default")
        lines[client_id] = logs
        sent[client_id] = list(statements)

    assert lines["client-b"] == lines["client-without-a-row"]
    assert lines["client-b"] == [{"event": UNKNOWN_LINE, "log_level": "info"}]
    assert lines["client-a"] == [
        {"event": "query_client: client_id=client-a, found=True", "log_level": "info"}
    ]
    assert len(sent["client-a"]) == 1
    assert sent["client-a"] == sent["client-b"] == sent["client-without-a-row"]


def test_an_id_with_a_nul_is_neither_read_nor_logged(session, statements) -> None:
    with capture_logs() as logs:
        assert query_client(session, "client-a\x00", host_profile="default") is None
    assert logs == []
    assert statements == []


def test_the_profile_is_required_and_named(session) -> None:
    with pytest.raises(TypeError):
        query_client(session, "client-a")  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        query_client(session, "client-a", "default")  # type: ignore[misc]


@pytest.mark.parametrize(
    ("host_profile", "own", "other"),
    [("default", "client-a", "client-b"), ("second", "client-b", "client-a")],
)
def test_a_server_finds_the_clients_of_its_profile(
    session, monkeypatch, host_profile, own, other
) -> None:
    use_profiles(monkeypatch, SECOND)
    server = OAuth2AuthorizationServer(session, host_profile=host_profile).server
    assert server.query_client(own).client_id == own
    assert server.query_client(other) is None


def test_http_basic_answers_an_unknown_client_and_compares_no_secret(session, monkeypatch) -> None:
    server = OAuth2AuthorizationServer(session, host_profile="default").server
    secret_check = MagicMock(return_value=True)
    monkeypatch.setattr(OAuth2Client, "check_client_secret", secret_check)

    refusals = []
    for client_id in ("client-b", "client-without-a-row"):
        credentials = base64.b64encode(f"{client_id}:{SECRET}".encode()).decode()
        request = SimpleNamespace(headers={"Authorization": f"Basic {credentials}"})
        with pytest.raises(InvalidClientError) as refused:
            authenticate_client_secret_basic(server.query_client, request)
        error = refused.value
        refusals.append((error.status_code, error.error, error.description))

    assert refusals == [(401, "invalid_client", "The client does not exist on this server.")] * len(
        refusals
    )
    secret_check.assert_not_called()
