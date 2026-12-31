"""The host profile of an OAuth client and the reads within a profile (#3406).

``client_profile`` names the profile of a client; ``load_client_sync`` and
``load_registered_scope`` read a client by id within one. The synchronous read
runs on an in-memory SQLite engine whose statements are recorded; the read of
a registered scope runs on a stand-in session that keeps its statement.
"""

from __future__ import annotations

import inspect
import json
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
import structlog
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

import auth.oauth_client_profile as loader
from auth.deployment_clients import DEPLOYMENT_PROVIDER
from auth.oauth_client_profile import client_profile, load_client_sync, load_registered_scope
from config.oauth_deployment_clients import DeploymentClient, parse_deployment_clients
from models.auth import OAuth2Client

CALLBACK = "https://client.example.test/callback"
DIGEST = "ab" * 32
SCOPE = "memory:read"
CONFIGURED = "example-connector"


def _row(client_id: str, host_profile: Any = None, **columns: Any) -> OAuth2Client:
    row = OAuth2Client(
        **{
            "client_id": client_id,
            "client_secret_hash": DIGEST,
            "client_name": "OAuth client",
            "redirect_uris": [CALLBACK],
            "grant_types": ["authorization_code"],
            "response_types": ["code"],
            "scope": SCOPE,
            "token_endpoint_auth_method": "client_secret_post",
            "provider": "custom",
            **columns,
        }
    )
    row.host_profile = host_profile
    return row


def _system_row(host_profile: str | None = None, **columns: Any) -> OAuth2Client:
    """The marked row of the configured client, as the start-up sync writes it."""
    return _row(CONFIGURED, host_profile, **{"provider": DEPLOYMENT_PROVIDER, **columns})


def _entry(**fields: Any) -> DeploymentClient:
    return DeploymentClient(
        client_id=CONFIGURED,
        client_name="Example Connector",
        redirect_uris=(CALLBACK,),
        token_endpoint_auth_method="client_secret_post",
        client_secret_sha256=DIGEST,
        scope=SCOPE,
        **fields,
    )


def _configure(monkeypatch: pytest.MonkeyPatch, *entries: DeploymentClient) -> None:
    configured = {entry.client_id: entry for entry in entries}
    monkeypatch.setattr("auth.deployment_clients.configured_deployment_client", configured.get)


@pytest.fixture(autouse=True)
def _nothing_configured(monkeypatch) -> None:
    _configure(monkeypatch)


# --- the profile of a client --------------------------------------------------------------


def test_a_stored_client_belongs_to_the_profile_its_row_stores() -> None:
    assert client_profile(_row("client-a")) == "default"
    assert client_profile(_row("client-b", "second")) == "second"


@pytest.mark.parametrize("value", [7, b"second", ""])
def test_a_stored_value_that_is_no_id_is_no_profile(value: Any) -> None:
    assert client_profile(_row("client-a", value)) == ""


def test_an_object_without_the_attribute_is_an_error() -> None:
    with pytest.raises(AttributeError):
        client_profile(SimpleNamespace(client_id="x", provider="custom"))


@pytest.mark.parametrize("stored", [None, "second"])
def test_an_entry_without_a_profile_names_the_default_one(monkeypatch, stored) -> None:
    _configure(monkeypatch, _entry())
    assert client_profile(_system_row(stored)) == "default"


@pytest.mark.parametrize("stored", [None, "second", "third"])
def test_the_entry_decides_whatever_the_row_stores(monkeypatch, stored) -> None:
    _configure(monkeypatch, _entry(host_profile="second"))
    assert client_profile(_system_row(stored)) == "second"


@pytest.mark.parametrize(("stored", "profile"), [(None, "default"), ("third", "third")])
@pytest.mark.parametrize("case", ["entry_removed", "marked_with_owner", "unmarked"])
def test_a_row_that_fails_the_deployment_rule_keeps_the_stored_profile(
    monkeypatch, case, stored, profile
) -> None:
    if case != "entry_removed":
        _configure(monkeypatch, _entry(host_profile="second"))
    columns = {"marked_with_owner": {"owner_id": "user-a"}, "unmarked": {"provider": "custom"}}
    assert client_profile(_system_row(stored, **columns.get(case, {}))) == profile


# --- the read of a client -------------------------------------------------------------------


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


def test_a_client_of_the_profile_is_the_row_itself(session) -> None:
    rows = {row.client_id: row for row in session.query(OAuth2Client)}
    found = load_client_sync(session, "client-a", host_profile="default")
    assert found is rows["client-a"]
    found = load_client_sync(session, "client-b", host_profile="second")
    assert found is rows["client-b"]


def test_a_client_of_another_profile_is_an_unknown_id(session, statements) -> None:
    session.query(OAuth2Client).filter_by(client_id="client-a").first()
    (plain,) = statements
    assert "host_profile_id" not in plain.split(" WHERE ")[1]

    for client_id, profile in (
        ("client-b", "default"),
        ("client-a", "second"),
        ("client-without-a-row", "default"),
    ):
        statements.clear()
        assert load_client_sync(session, client_id, host_profile=profile) is None
        assert statements == [plain]


def test_a_deployment_defined_client_is_read_within_the_profile_of_its_entry(
    session, statements, monkeypatch
) -> None:
    session.add(_system_row())
    session.commit()
    _configure(monkeypatch, _entry(host_profile="second"))
    statements.clear()
    assert load_client_sync(session, CONFIGURED, host_profile="default") is None
    found = load_client_sync(session, CONFIGURED, host_profile="second")
    assert found is not None
    assert found.client_id == CONFIGURED
    assert len(statements) == 2


def test_the_read_logs_nothing_and_checks_nothing(session, monkeypatch) -> None:
    secret_check, redirect_check = MagicMock(), MagicMock()
    monkeypatch.setattr(OAuth2Client, "check_client_secret", secret_check)
    monkeypatch.setattr(OAuth2Client, "check_redirect_uri", redirect_check)
    with structlog.testing.capture_logs() as logs:
        for client_id in ("client-a", "client-b", "client-without-a-row"):
            load_client_sync(session, client_id, host_profile="default")
    assert logs == []
    secret_check.assert_not_called()
    redirect_check.assert_not_called()


# --- the registered scope -------------------------------------------------------------------


def _answering(row: OAuth2Client | None) -> MagicMock:
    result = MagicMock()
    result.scalar_one_or_none.return_value = row
    return MagicMock(execute=AsyncMock(return_value=result))


async def _registered_scope(db: MagicMock, client_id: str, host_profile: str) -> str | None:
    """The scope read, checked to send its one statement and to log nothing."""
    try:
        with structlog.testing.capture_logs() as logs:
            return await load_registered_scope(db, client_id, host_profile=host_profile)
    finally:
        assert logs == []
        db.execute.assert_awaited_once()
        (statement,) = db.execute.await_args.args
        compiled = statement.compile()
        text = " ".join(str(compiled).split())
        assert text.startswith("SELECT oauth_clients.")
        assert text.endswith(" FROM oauth_clients WHERE oauth_clients.client_id = :client_id_1")
        assert compiled.params == {"client_id_1": client_id}


@pytest.mark.parametrize(("stored", "profile"), [(None, "default"), ("second", "second")])
@pytest.mark.parametrize("scope", [SCOPE, None])
async def test_the_scope_of_a_client_of_the_profile(stored, profile, scope) -> None:
    db = _answering(_row("client-a", stored, scope=scope))
    assert await _registered_scope(db, "client-a", profile) == scope


@pytest.mark.parametrize("profile", ["default", "second"])
async def test_an_id_without_a_row_registered_no_scope(profile) -> None:
    assert await _registered_scope(_answering(None), "client-a", profile) is None


@pytest.mark.parametrize("case", ["second_row", "default_row", "deployment_defined"])
async def test_a_client_of_another_profile_fails_the_scope_read(monkeypatch, case) -> None:
    _configure(monkeypatch, _entry(host_profile="second"))
    row, profile = {
        "second_row": (_row("client-b", "second"), "default"),
        "default_row": (_row("client-a"), "second"),
        "deployment_defined": (_system_row(), "default"),
    }[case]
    with pytest.raises(LookupError) as refused:
        await _registered_scope(_answering(row), row.client_id, profile)
    message = str(refused.value)
    assert not [word for word in (row.client_id, "default", "second") if word in message]


# --- the module ------------------------------------------------------------------------------


async def test_the_profile_is_required_and_named(session) -> None:
    with pytest.raises(TypeError):
        load_client_sync(session, "client-a")  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        load_client_sync(session, "client-a", "default")  # type: ignore[misc]
    db = _answering(None)
    with pytest.raises(TypeError):
        await load_registered_scope(db, "client-a")  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        await load_registered_scope(db, "client-a", "default")  # type: ignore[misc]
    db.execute.assert_not_called()


def test_the_module_has_three_functions() -> None:
    public = {
        name
        for name, value in vars(loader).items()
        if not name.startswith("_") and getattr(value, "__module__", None) == loader.__name__
    }
    assert public == {"client_profile", "load_client_sync", "load_registered_scope"}
    assert all(inspect.isfunction(getattr(loader, name)) for name in public)


def test_an_entry_belongs_to_the_default_profile_by_default() -> None:
    assert _entry().host_profile == "default"


def test_the_parser_does_not_know_the_key() -> None:
    entry = {
        "client_id": CONFIGURED,
        "client_name": "Example Connector",
        "redirect_uris": [CALLBACK],
        "client_secret_sha256": DIGEST,
        "host_profile": "default",
    }
    with pytest.raises(ValueError, match=r"has unknown key\(s\): host_profile"):
        parse_deployment_clients(json.dumps([entry]))
