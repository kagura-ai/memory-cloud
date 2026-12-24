"""``/api/v1/me/mcp-notices``: the per-user opt-in for service notices (#2762).

The contract the account-settings page builds against (fixed for the
frontend run):

- GET -> ``{offered, mcp_notices, answered, source, recorded_at,
  wording_version}``; ``wording_version`` is the version to send back when
  turning it on, null while not offered;
- PUT ``{mcp_notices, wording_version}`` -> the GET shape plus ``recorded``;
  turning it on needs ``MCP_NOTICES_ENABLED`` (409 ``MCPNOTICE-005``) and the
  current wording (409 ``MCPNOTICE-006``); turning it off always works and is
  never refused by the rate limit; 20 requests that turn it on an hour per
  user, unchanged answers included (429, fails open); session only (an API
  key or an OAuth bearer is refused, 401 without a session);
- POST ``/prompt`` ``{answer, wording_version}`` (#3324) -> ``{recorded,
  mcp_notices, answered, source, recorded_at}``; ``yes`` has the PUT's rules
  and shares its per-user counter, ``no`` and ``dismissed`` are never refused
  or counted; session only.
"""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.main import app
from api.routes import mcp_notices as routes
from auth import dependencies as deps
from auth.api_keys import APIKeyManager, VerifiedKey
from auth.dependencies import APIKeyOrSessionUser, require_session_auth
from config.settings import get_settings
from db.base import get_db
from services.mcp_notice_service import (
    MCP_NOTICES_WORDING_VERSION as V,
)
from services.mcp_notice_service import (
    McpNoticeConsentRecordResult,
    McpNoticeConsentState,
    McpNoticePromptOutcome,
)
from utils.exceptions import RedisError

URL = "/api/v1/me/mcp-notices"
PROMPT_URL = f"{URL}/prompt"
USER = {"user_id": "u1", "email": "u@example.test"}
WHEN = datetime(2026, 11, 13, 9, 0, tzinfo=UTC)
GET_KEYS = {"offered", "mcp_notices", "answered", "source", "recorded_at", "wording_version"}


@pytest.fixture
def enabled(monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "mcp_notices_enabled", True)


@pytest.fixture
def disabled(monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "mcp_notices_enabled", False)


@pytest.fixture
def db() -> MagicMock:
    session = MagicMock()
    session.commit = AsyncMock()
    session.rollback = AsyncMock()
    return session


@pytest.fixture
def client(db):
    async def _db():
        yield db

    async def _user():
        return dict(USER)

    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[require_session_auth] = _user
    yield TestClient(app, raise_server_exceptions=False)
    app.dependency_overrides.clear()


@pytest.fixture
def counter(monkeypatch) -> AsyncMock:
    stub = AsyncMock(return_value=1)
    monkeypatch.setattr(routes, "increment_counter", stub)
    return stub


@pytest.fixture
def record(monkeypatch) -> AsyncMock:
    async def _record(db, *, user_id, value, wording_version):
        return McpNoticeConsentRecordResult(
            state=McpNoticeConsentState(
                value=value, source="settings", wording_version=wording_version, recorded_at=WHEN
            ),
            recorded=True,
        )

    stub = AsyncMock(side_effect=_record)
    monkeypatch.setattr(routes, "record_mcp_notice_consent", stub)
    return stub


@pytest.fixture
def close(monkeypatch) -> AsyncMock:
    """The prompt's service call: records any answer but ``dismissed``."""

    async def _close(db, *, user_id, answer, wording_version):
        if answer == "dismissed":
            return McpNoticePromptOutcome(state=None, recorded=False)
        value = answer == "yes"
        return McpNoticePromptOutcome(
            state=McpNoticeConsentState(
                value=value,
                source="prompt",
                wording_version=wording_version if value else None,
                recorded_at=WHEN,
            ),
            recorded=True,
        )

    stub = AsyncMock(side_effect=_close)
    monkeypatch.setattr(routes, "record_mcp_notice_prompt_outcome", stub)
    return stub


def _current(monkeypatch, state: McpNoticeConsentState | None) -> None:
    monkeypatch.setattr(routes, "current_mcp_notice_consent", AsyncMock(return_value=state))


class TestGet:
    def test_never_answered_while_offered(self, client, enabled, monkeypatch) -> None:
        _current(monkeypatch, None)

        body = client.get(URL).json()

        assert body == {
            "offered": True,
            "mcp_notices": False,
            "answered": False,
            "source": None,
            "recorded_at": None,
            "wording_version": V,
        }

    def test_on_while_not_offered_still_shows_it(self, client, disabled, monkeypatch) -> None:
        _current(
            monkeypatch,
            McpNoticeConsentState(
                value=True, source="settings", wording_version=V, recorded_at=WHEN
            ),
        )

        body = client.get(URL).json()

        assert set(body) == GET_KEYS
        assert body["offered"] is False
        assert body["mcp_notices"] is True
        assert body["answered"] is True
        assert body["source"] == "settings"
        assert body["recorded_at"] == "2026-11-13T09:00:00Z"
        assert body["wording_version"] is None

    def test_a_yes_to_an_earlier_wording_shows_as_off(self, client, enabled, monkeypatch) -> None:
        _current(
            monkeypatch,
            McpNoticeConsentState(
                value=True, source="settings", wording_version="2026-11", recorded_at=WHEN
            ),
        )

        body = client.get(URL).json()

        assert body["mcp_notices"] is False
        assert body["answered"] is True
        assert body["recorded_at"] == "2026-11-13T09:00:00Z"
        assert body["wording_version"] == V


class TestPut:
    def test_on_records_with_the_version(self, client, db, enabled, counter, record) -> None:
        response = client.put(URL, json={"mcp_notices": True, "wording_version": V})

        assert response.status_code == 200, response.text
        body = response.json()
        assert set(body) == GET_KEYS | {"recorded"}
        assert body["mcp_notices"] is True and body["recorded"] is True
        assert body["answered"] is True and body["source"] == "settings"
        assert body["wording_version"] == V
        assert record.await_args.kwargs == {"user_id": "u1", "value": True, "wording_version": V}
        db.commit.assert_awaited_once()
        assert counter.await_args.args[0] == "mcp_notice_pref_user:u1"

    def test_off_records_without_a_version(self, client, enabled, counter, record) -> None:
        response = client.put(URL, json={"mcp_notices": False, "wording_version": V})

        assert response.status_code == 200
        assert record.await_args.kwargs["wording_version"] is None

    def test_off_works_while_not_offered(self, client, disabled, counter, record) -> None:
        response = client.put(URL, json={"mcp_notices": False, "wording_version": None})

        assert response.status_code == 200, response.text
        body = response.json()
        assert body["offered"] is False and body["mcp_notices"] is False
        assert body["wording_version"] is None

    def test_on_while_not_offered_is_409(self, client, db, disabled, counter, record) -> None:
        response = client.put(URL, json={"mcp_notices": True, "wording_version": V})

        assert response.status_code == 409
        assert response.json()["error"] == "MCPNOTICE-005"
        record.assert_not_awaited()
        db.commit.assert_not_awaited()

    @pytest.mark.parametrize("version", [None, "", "2020-01", V + "x"])
    def test_on_with_stale_wording_is_409(self, client, enabled, counter, record, version) -> None:
        response = client.put(URL, json={"mcp_notices": True, "wording_version": version})

        assert response.status_code == 409
        assert response.json()["error"] == "MCPNOTICE-006"
        record.assert_not_awaited()

    def test_per_user_limit(self, client, enabled, record, monkeypatch) -> None:
        monkeypatch.setattr(routes, "increment_counter", AsyncMock(return_value=21))

        response = client.put(URL, json={"mcp_notices": True, "wording_version": V})

        assert response.status_code == 429
        record.assert_not_awaited()

    def test_turning_it_off_is_never_refused_by_the_limit(
        self, client, enabled, record, monkeypatch
    ) -> None:
        """Withdrawing consent must always work, however many requests came first."""
        hits: dict[str, int] = {}

        async def _counter(key, ttl):
            hits[key] = hits.get(key, 0) + 1
            return hits[key]

        monkeypatch.setattr(routes, "increment_counter", AsyncMock(side_effect=_counter))
        statuses = [
            client.put(URL, json={"mcp_notices": True, "wording_version": V}).status_code
            for _ in range(25)
        ]
        assert statuses[:20] == [200] * 20
        assert statuses[20:] == [429] * 5

        response = client.put(URL, json={"mcp_notices": False, "wording_version": None})

        assert response.status_code == 200, response.text
        assert record.await_args.kwargs["value"] is False
        # Turning it off is not counted, so it cannot use up the allowance either.
        assert hits == {"mcp_notice_pref_user:u1": 25}

    def test_off_never_touches_the_counter(self, client, enabled, record, monkeypatch) -> None:
        stub = AsyncMock(return_value=10_000)
        monkeypatch.setattr(routes, "increment_counter", stub)

        response = client.put(URL, json={"mcp_notices": False, "wording_version": None})

        assert response.status_code == 200
        stub.assert_not_awaited()

    def test_redis_outage_fails_open(self, client, enabled, record, monkeypatch) -> None:
        monkeypatch.setattr(routes, "increment_counter", AsyncMock(side_effect=RedisError("x")))

        response = client.put(URL, json={"mcp_notices": True, "wording_version": V})

        assert response.status_code == 200
        assert response.json()["recorded"] is True

    @pytest.mark.parametrize(
        "body",
        [
            {"mcp_notices": "true", "wording_version": V},
            {"mcp_notices": 1, "wording_version": V},
            {"wording_version": V},
            {"mcp_notices": True, "wording_version": "x" * 65},
            {"mcp_notices": True, "wording_version": V, "extra": 1},
        ],
    )
    def test_strict_body(self, client, enabled, counter, record, body) -> None:
        assert client.put(URL, json=body).status_code == 422
        record.assert_not_awaited()


class TestPrompt:
    """``POST /prompt`` (#3324)."""

    def test_yes(self, client, db, enabled, counter, close) -> None:
        response = client.post(PROMPT_URL, json={"answer": "yes", "wording_version": V})

        assert response.status_code == 200, response.text
        assert response.json() == {
            "recorded": True,
            "mcp_notices": True,
            "answered": True,
            "source": "prompt",
            "recorded_at": "2026-11-13T09:00:00Z",
        }
        assert close.await_args.kwargs == {
            "user_id": "u1",
            "answer": "yes",
            "wording_version": V,
        }
        db.commit.assert_awaited_once()
        assert counter.await_args.args[0] == "mcp_notice_pref_user:u1"

    @pytest.mark.parametrize("version", [V, "2020-01", None])
    @pytest.mark.parametrize("answer", ["no", "dismissed"])
    @pytest.mark.parametrize("offered", [True, False])
    def test_no_and_dismissed_are_never_refused_or_counted(
        self, client, db, monkeypatch, close, offered, answer, version
    ) -> None:
        monkeypatch.setattr(get_settings(), "mcp_notices_enabled", offered)
        stub = AsyncMock(return_value=10_000)
        monkeypatch.setattr(routes, "increment_counter", stub)

        response = client.post(PROMPT_URL, json={"answer": answer, "wording_version": version})

        assert response.status_code == 200, response.text
        body = response.json()
        assert body["recorded"] is (answer == "no") and body["answered"] is (answer == "no")
        assert body["mcp_notices"] is False
        # The version on screen goes to the service, which decides whether
        # the current wording counts as asked.
        assert close.await_args.kwargs["wording_version"] == version
        stub.assert_not_awaited()
        db.commit.assert_awaited_once()

    def test_a_kept_yes_to_an_earlier_wording_is_reported_as_off(
        self, client, enabled, monkeypatch
    ) -> None:
        state = McpNoticeConsentState(
            value=True, source="settings", wording_version="2026-12", recorded_at=WHEN
        )
        monkeypatch.setattr(
            routes,
            "record_mcp_notice_prompt_outcome",
            AsyncMock(return_value=McpNoticePromptOutcome(state=state, recorded=False)),
        )

        body = client.post(PROMPT_URL, json={"answer": "dismissed", "wording_version": V}).json()

        assert body["mcp_notices"] is False
        assert body["answered"] is True and body["source"] == "settings"

    def test_yes_while_not_offered_is_409(self, client, db, disabled, counter, close) -> None:
        response = client.post(PROMPT_URL, json={"answer": "yes", "wording_version": V})

        assert response.status_code == 409
        assert response.json()["error"] == "MCPNOTICE-005"
        close.assert_not_awaited()
        db.commit.assert_not_awaited()

    @pytest.mark.parametrize("version", [None, "", "2026-12", V + "x"])
    def test_yes_with_stale_wording_is_409(self, client, enabled, counter, close, version) -> None:
        response = client.post(PROMPT_URL, json={"answer": "yes", "wording_version": version})

        assert response.status_code == 409
        assert response.json()["error"] == "MCPNOTICE-006"
        close.assert_not_awaited()
        counter.assert_not_awaited()

    def test_yes_shares_the_per_user_limit(self, client, enabled, close, monkeypatch) -> None:
        monkeypatch.setattr(routes, "increment_counter", AsyncMock(return_value=21))

        response = client.post(PROMPT_URL, json={"answer": "yes", "wording_version": V})

        assert response.status_code == 429
        close.assert_not_awaited()

    @pytest.mark.parametrize(
        "body",
        [
            {"answer": "later", "wording_version": V},
            {"answer": True, "wording_version": V},
            {"wording_version": V},
            {"answer": "no", "wording_version": "x" * 65},
            {"answer": "no", "wording_version": V, "extra": 1},
        ],
    )
    def test_strict_body(self, client, enabled, counter, close, body) -> None:
        assert client.post(PROMPT_URL, json=body).status_code == 422
        close.assert_not_awaited()


class TestSessionOnly:
    @pytest.mark.parametrize("token", ["kagura_not_a_real_key", "oauth-access-token-value"])
    def test_bearer_credentials_are_refused(self, token) -> None:
        client = TestClient(app, raise_server_exceptions=False)
        for method in ("get", "put"):
            response = getattr(client, method)(
                URL,
                headers={"Authorization": f"Bearer {token}"},
                **(
                    {"json": {"mcp_notices": True, "wording_version": V}} if method == "put" else {}
                ),
            )
            assert response.status_code in (401, 403), (method, token)
        prompt = client.post(
            PROMPT_URL,
            headers={"Authorization": f"Bearer {token}"},
            json={"answer": "no", "wording_version": V},
        )
        assert prompt.status_code in (401, 403), token

    @pytest.mark.parametrize(
        "token",
        ["kagura_valid_key_for_the_test", "oauth-access-token-value"],
        ids=["api_key", "oauth"],
    )
    def test_a_valid_bearer_credential_is_still_refused(
        self, token, db, enabled, counter, record, close, monkeypatch
    ) -> None:
        """The test above sends tokens that fail verification, which a route on
        ``APIKeyOrSessionUser`` refuses too. Here the credential VERIFIES: the
        key and OAuth verifiers are patched to return a real principal (the
        probe route on ``APIKeyOrSessionUser`` accepts it), and the
        ``/me/mcp-notices`` routes still refuse it and record nothing."""
        _current(monkeypatch, None)
        monkeypatch.setattr(
            APIKeyManager,
            "verify_key",
            AsyncMock(
                return_value=VerifiedKey(
                    id=1,
                    user_id="u1",
                    workspace_id=None,
                    bound_context_id=None,
                    key_prefix="kagura_valid",
                )
            ),
        )
        monkeypatch.setattr(
            deps,
            "verify_oauth_bearer_token",
            AsyncMock(return_value=("u1", "memory:read memory:write")),
        )
        monkeypatch.setattr(deps, "_build_api_key_user_dict", AsyncMock(return_value=dict(USER)))
        monkeypatch.setattr(deps, "_build_oauth_user_dict", AsyncMock(return_value=dict(USER)))
        monkeypatch.setattr(deps, "_get_user_workspace_id", AsyncMock(return_value=None))
        headers = {"Authorization": f"Bearer {token}"}
        put_body = {"mcp_notices": True, "wording_version": V}

        async def _db():
            yield db

        async def _probe_db():
            # Its own session: an accepted key's verification is committed
            # (#3052), and ``db`` pins that the refusing routes commit nothing.
            yield AsyncMock()

        probe = FastAPI()

        @probe.get("/probe")
        async def _probe_get(user: APIKeyOrSessionUser) -> dict:
            return {"user_id": user["user_id"]}

        @probe.put("/probe")
        async def _probe_put(user: APIKeyOrSessionUser) -> dict:
            return {"user_id": user["user_id"]}

        probe.dependency_overrides[get_db] = _probe_db
        probe_client = TestClient(probe)
        assert probe_client.get("/probe", headers=headers).json() == {"user_id": "u1"}
        assert probe_client.put("/probe", headers=headers).json() == {"user_id": "u1"}

        app.dependency_overrides[get_db] = _db
        try:
            client = TestClient(app, raise_server_exceptions=False)
            got = client.get(URL, headers=headers)
            put = client.put(URL, headers=headers, json=put_body)
            prompt = client.post(
                PROMPT_URL, headers=headers, json={"answer": "yes", "wording_version": V}
            )
        finally:
            app.dependency_overrides.pop(get_db, None)

        assert got.status_code in (401, 403), got.text
        assert put.status_code in (401, 403), put.text
        assert prompt.status_code in (401, 403), prompt.text
        record.assert_not_awaited()
        close.assert_not_awaited()
        db.commit.assert_not_awaited()

    def test_the_routes_depend_on_the_session_dependency_only(self) -> None:
        """Structural: the bearer test above gets 401 from an invalid token
        whatever the dependency is, so pin the dependency itself. Each route
        takes ``require_session_auth`` and nothing in its dependency tree
        accepts an API key or an OAuth bearer."""
        from fastapi.routing import APIRoute

        from auth.dependencies import get_user_from_api_key_or_session

        def calls(dependant) -> set:
            found = set()
            for dep in dependant.dependencies:
                found.add(dep.call)
                found |= calls(dep)
            return found

        routes_here = [r for r in routes.router.routes if isinstance(r, APIRoute)]
        assert {m for r in routes_here for m in r.methods} == {"GET", "PUT", "POST"}
        for route in routes_here:
            direct = {d.call for d in route.dependant.dependencies}
            assert require_session_auth in direct, route.methods
            assert get_user_from_api_key_or_session not in calls(route.dependant)

    def test_no_session_is_401(self) -> None:
        client = TestClient(app, raise_server_exceptions=False)
        assert client.get(URL).status_code == 401
        assert client.put(URL, json={"mcp_notices": False}).status_code == 401
        assert client.post(PROMPT_URL, json={"answer": "no"}).status_code == 401
