"""Refused OAuth Bearer requests on the MCP endpoint, counted (#3361).

``authenticate_mcp_request`` counts a token bound to another resource and a
bearer token of the identity-provider namespace. Each request shape runs with
the counters off, on and failing; the whole outcome must be equal, the log
messages of the module included. The last test compares the HTTP answers.
"""

from __future__ import annotations

import json
import logging
from typing import Any

import pytest

import mcp_server.auth as mcp_auth
from auth import oauth_usage_observation as obs
from auth.history_principal import get_history_principal
from auth.oauth_usage_observation import OAuthUsageObserver
from mcp_server.auth import (
    OAuthGrant,
    authenticate_mcp_request,
    get_mcp_notice_eligible,
    get_mcp_oauth_scopes,
)
from mcp_server.tools._helpers import get_mcp_credential_default_context
from mcp_server.transport import mcp_asgi_app
from tests.mcp_server.test_oauth_usage_mcp_hook import (
    _SURFACE,
    ORIGIN,
    _Recorder,
    _SpyDb,
    _token,
)

MODES = ["off", "on", "record_refusal_raises", "shape_raises"]
_IDENTITY = "kmc_oidc_at_" + "A" * 43
_OTHER = "https://other.example/mcp"
_MISMATCH = {("mcp", "audience_mismatch", "client-1"): 1}
_WRONG_NAMESPACE = {("mcp", "wrong_namespace", None): 1}


@pytest.fixture(autouse=True)
def _origin(monkeypatch):
    monkeypatch.setenv("FRONTEND_URL", ORIGIN)
    monkeypatch.delenv("MCP_BASE_PATH", raising=False)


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


def _counts(mode: str, refused: dict) -> bool:
    """Whether ``mode`` counts ``refused``: the shape test decides one reason only."""
    return mode == "on" or (mode == "shape_raises" and refused == _MISMATCH)


async def _run(
    monkeypatch,
    caplog,
    mode: str,
    *,
    token: Any = None,
    bearer: str = "opaque-oauth-token",
    error: Exception | None = None,
) -> tuple[tuple[Any, ...], dict, int]:
    """One authentication in ``mode``: its outcome, the refusals and the accepted count."""
    with monkeypatch.context() as patched:
        observer = _install(patched, mode)
        db = _SpyDb(token, error=error)

        async def spy_sessions():
            yield db

        async def verify_api_key(_token):
            return None

        patched.setattr("db.base.get_db", spy_sessions)
        patched.setattr(mcp_auth, "_verify_api_key", verify_api_key)
        caplog.clear()
        result: Any
        with caplog.at_level(logging.DEBUG, logger=mcp_auth.logger.name):
            try:
                result = await authenticate_mcp_request(f"Bearer {bearer}")
            except Exception as exc:  # noqa: BLE001 - the error is part of the outcome
                result = (type(exc).__name__, str(exc))
        principal = get_history_principal()
        scopes = get_mcp_oauth_scopes()
        outcome = (
            result,
            None if scopes is None else tuple(sorted(scopes)),
            (principal.kind, principal.client_id),
            get_mcp_notice_eligible(),
            get_mcp_credential_default_context(),
            tuple(db.statements),
            [(r.levelname, r.getMessage()) for r in caplog.records if r.name == mcp_auth.__name__],
        )
        if observer is None:
            return outcome, {}, 0
        assert observer._refusal_overflow == {}
        return outcome, dict(observer._refusals), observer.pending()


_ACCEPTED = "user-1"
_REFUSED = "InvalidTokenError"

# (id, arguments, the user or the error type, refusals when on, accepted when on)
_CASES: list[tuple[str, dict[str, Any], str, dict, int]] = [
    ("valid_audience_mcp", {"token": _token()}, _ACCEPTED, {}, 1),
    ("valid_audience_none", {"token": _token(resource=None)}, _ACCEPTED, {}, 1),
    ("valid_audience_surface", {"token": _token(resource=_SURFACE)}, _ACCEPTED, {}, 1),
    ("audience_other", {"token": _token(resource=_OTHER)}, _REFUSED, _MISMATCH, 0),
    ("audience_near_surface", {"token": _token(resource=f"{_SURFACE}/")}, _REFUSED, _MISMATCH, 0),
    ("expired", {"token": _token(expired=True)}, _REFUSED, {}, 0),
    ("revoked", {"token": _token(revoked=True)}, _REFUSED, {}, 0),
    # An expired token of another audience was refused as expired.
    ("expired_other", {"token": _token(expired=True, resource=_OTHER)}, _REFUSED, {}, 0),
    ("unknown", {}, _REFUSED, {}, 0),
    # Authentication accepts it; the tool call is refused later for its scope.
    ("insufficient_scope", {"token": _token(scope="openid")}, _ACCEPTED, {}, 1),
    ("identity_token", {"bearer": _IDENTITY}, _REFUSED, _WRONG_NAMESPACE, 0),
    ("identity_token_too_long", {"bearer": _IDENTITY + "A"}, _REFUSED, {}, 0),
    (
        "identity_token_lookup_fails",
        {"bearer": _IDENTITY, "error": RuntimeError("down")},
        "RuntimeError",
        {},
        0,
    ),
    ("rejected_api_key", {"bearer": "kagura_nope"}, _REFUSED, {}, 0),
]


@pytest.mark.parametrize(
    ("case", "kwargs", "expected", "refused", "accepted"), _CASES, ids=[c[0] for c in _CASES]
)
async def test_outcome_is_the_same_in_every_mode(
    monkeypatch, caplog, case, kwargs, expected, refused, accepted
):
    baseline, _, _ = await _run(monkeypatch, caplog, "off", **kwargs)
    assert baseline[0][0] == expected
    assert baseline[6]  # the module's messages are compared, not an empty list

    for mode in MODES[1:]:
        outcome, refusals, count = await _run(monkeypatch, caplog, mode, **kwargs)
        assert outcome == baseline, mode
        assert refusals == (refused if _counts(mode, refused) else {}), mode
        assert count == accepted, mode


async def test_a_refusal_without_a_client_id_is_counted(monkeypatch):
    observer = _install(monkeypatch, "on")
    assert observer is not None

    async def verify(_token, *, host_profile: str):
        return OAuthGrant("user-1", "memory:read", _OTHER)

    monkeypatch.setattr(mcp_auth, "_verify_oauth2_token", verify)
    with pytest.raises(mcp_auth.InvalidTokenError):
        await authenticate_mcp_request("Bearer opaque")
    assert observer._refusals == {("mcp", "audience_mismatch", None): 1}


# ---------------------------------------------------------------------------
# On the wire: one per refused HTTP request
# ---------------------------------------------------------------------------


async def _wire(monkeypatch, mode: str, *, token: Any, bearer: str) -> tuple[list[dict], dict]:
    """One ``initialize`` request in ``mode``: every ASGI message and the refusals."""
    with monkeypatch.context() as patched:
        observer = _install(patched, mode)

        async def spy_sessions():
            yield _SpyDb(token)

        patched.setattr("db.base.get_db", spy_sessions)
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize"}).encode()

        async def receive():
            return {"type": "http.request", "body": body, "more_body": False}

        send = _Recorder()
        scope = {
            "type": "http",
            "method": "POST",
            "path": "/mcp/",
            "query_string": b"",
            "headers": [(b"authorization", f"Bearer {bearer}".encode())],
        }
        await mcp_asgi_app(scope, receive, send)
        return send.messages, dict(observer._refusals) if observer is not None else {}


@pytest.mark.parametrize(
    ("token", "bearer", "refused"),
    [
        pytest.param(_token(resource=_OTHER), "opaque", _MISMATCH, id="audience"),
        pytest.param(None, _IDENTITY, _WRONG_NAMESPACE, id="namespace"),
        pytest.param(None, "opaque", {}, id="unknown"),
    ],
)
async def test_a_refused_request_is_counted_once_and_answered_the_same(
    monkeypatch, token, bearer, refused
):
    baseline, _ = await _wire(monkeypatch, "off", token=token, bearer=bearer)
    assert baseline[0]["status"] == 401
    assert json.loads(baseline[1]["body"])["error"] == "invalid_token"

    for mode in MODES[1:]:
        messages, refusals = await _wire(monkeypatch, mode, token=token, bearer=bearer)
        assert messages == baseline, mode
        assert refusals == (refused if _counts(mode, refused) else {}), mode
