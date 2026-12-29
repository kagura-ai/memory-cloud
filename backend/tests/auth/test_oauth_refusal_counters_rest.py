"""Refused OAuth Bearer requests on the REST API, counted (#3361).

``get_user_from_api_key_or_session`` counts a bearer token of the
identity-provider namespace after its OAuth lookup missed. Each request shape
runs with the counters off, on and failing; the whole outcome must be equal:
status, body, challenge, statements, session calls and log events.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
import structlog
from fastapi import Depends
from fastapi.testclient import TestClient

from auth import oauth_usage_observation as obs
from auth.api_keys import APIKeyManager
from auth.dependencies import require_session_auth
from auth.oauth_usage_observation import OAuthUsageObserver
from config.settings import get_settings
from tests.auth.test_oauth_usage_rest_hook import _MCP, _SURFACE, _app, _SpyDb, _token

MODES = ["off", "on", "record_refusal_raises", "shape_raises"]
_IDENTITY = {"Authorization": "Bearer kmc_oidc_at_" + "A" * 43}
_WRONG_NAMESPACE = {("rest", "wrong_namespace", None): 1}


@pytest.fixture(autouse=True)
def _published_resource(monkeypatch):
    get_settings()  # building the settings logs once; keep that out of the comparison
    monkeypatch.setenv("FRONTEND_URL", "https://memory.example.com")
    monkeypatch.delenv("MCP_BASE_PATH", raising=False)


class _FailingDb(_SpyDb):
    """The token lookup itself fails."""

    async def execute(self, statement: Any, *args: Any, **kwargs: Any) -> Any:
        self.statements.append(" ".join(str(statement).split()))
        raise RuntimeError("down")


def _install(monkeypatch, mode: str) -> OAuthUsageObserver | None:
    observer = None if mode == "off" else OAuthUsageObserver(session_factory=lambda: None)
    monkeypatch.setattr(obs, "_observer", observer)

    def boom(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("observation failed")

    if mode == "record_refusal_raises":
        monkeypatch.setattr(OAuthUsageObserver, "record_refusal", boom)
    elif mode == "shape_raises":
        monkeypatch.setattr(obs, "has_identity_token_shape", boom)
    return observer


def _run(
    monkeypatch,
    mode: str,
    *,
    token: Any = None,
    method: str = "GET",
    path: str = "/_t/read",
    authorization: str = "Bearer opaque-oauth-token",
    lookup_fails: bool = False,
) -> tuple[tuple[Any, ...], dict, int]:
    """One request in ``mode``: its whole outcome, the refusals and the accepted count."""
    with monkeypatch.context() as patched:
        observer = _install(patched, mode)
        db = (_FailingDb if lookup_fails else _SpyDb)(token)
        client = TestClient(_app(db), raise_server_exceptions=False)
        with structlog.testing.capture_logs() as logs:
            response = client.request(method, path, headers={"Authorization": authorization})
        outcome = (
            response.status_code,
            response.text,
            dict(response.headers),
            tuple(db.statements),
            tuple(db.other_calls),
            logs,
        )
        if observer is None:
            return outcome, {}, 0
        assert observer._refusal_overflow == {}
        return outcome, dict(observer._refusals), observer.pending()


_WRITE = {"method": "POST", "path": "/_t/write"}
# (id, request, status, refusals when on, accepted when on)
_CASES: list[tuple[str, dict[str, Any], int, dict, int]] = [
    ("valid_audience_none", {"token": _token()}, 200, {}, 1),
    ("valid_audience_mcp", {"token": _token(resource=_MCP)}, 200, {}, 1),
    ("valid_audience_surface", {"token": _token(resource=_SURFACE)}, 200, {}, 1),
    # The REST API does not evaluate the audience: accepted, no refusal.
    ("valid_audience_other", {"token": _token(resource="https://other.example/x")}, 200, {}, 1),
    ("expired", {"token": _token(expired=True)}, 401, {}, 0),
    ("revoked", {"token": _token(revoked=True)}, 401, {}, 0),
    ("unknown", {}, 401, {}, 0),
    ("insufficient_scope", {"token": _token(scope="memory:read"), **_WRITE}, 403, {}, 0),
    (
        "identity_token",
        {"authorization": _IDENTITY["Authorization"]},
        401,
        _WRONG_NAMESPACE,
        0,
    ),
    (
        "identity_token_on_a_write",
        {"authorization": _IDENTITY["Authorization"], **_WRITE},
        401,
        _WRONG_NAMESPACE,
        0,
    ),
    ("identity_refresh_token", {"authorization": "Bearer kmc_oidc_rt_" + "A" * 43}, 401, {}, 0),
    # A lookup that failed refused nothing.
    (
        "identity_token_lookup_fails",
        {"authorization": _IDENTITY["Authorization"], "lookup_fails": True},
        500,
        {},
        0,
    ),
]


@pytest.mark.parametrize(
    ("case", "kwargs", "status", "refused", "accepted"), _CASES, ids=[c[0] for c in _CASES]
)
def test_outcome_is_the_same_in_every_mode(monkeypatch, case, kwargs, status, refused, accepted):
    baseline, _, _ = _run(monkeypatch, "off", **kwargs)
    assert baseline[0] == status

    for mode in MODES[1:]:
        outcome, refusals, count = _run(monkeypatch, mode, **kwargs)
        assert outcome == baseline, mode
        assert refusals == (refused if mode == "on" else {}), mode
        assert count == accepted, mode


@pytest.mark.parametrize("mode", MODES)
def test_rejected_api_key_is_not_counted(monkeypatch, mode):
    with patch.object(APIKeyManager, "verify_key", new=AsyncMock(return_value=None)):
        baseline, _, _ = _run(monkeypatch, "off", authorization="Bearer kagura_nope")
        outcome, refusals, _ = _run(monkeypatch, mode, authorization="Bearer kagura_nope")
    assert outcome == baseline
    assert outcome[0] == 401
    assert refusals == {}


def test_a_route_that_takes_no_bearer_token_counts_nothing(monkeypatch):
    """A session-only route refuses any bearer before a token lookup (403)."""
    observer = _install(monkeypatch, "on")
    assert observer is not None
    db = _SpyDb(None)
    app = _app(db)

    @app.get("/_t/session")
    async def session_route(user: dict = Depends(require_session_auth)) -> dict:
        return {}

    response = TestClient(app).get("/_t/session", headers=_IDENTITY)
    assert response.status_code == 403
    assert not any("oauth_tokens" in sql for sql in db.statements)
    assert observer.pending_refusals() == 0
