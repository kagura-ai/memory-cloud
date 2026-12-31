"""A browser session the sign-in policy holds reaches nothing it should not (#3162).

With ``REQUIRE_MFA_FOR_PASSWORD`` on, ``SessionMiddleware`` takes a verdict on
the active identity of every session cookie: ``full``; ``enrol`` (the account
must set up a second step: only the routes of ``ENROLMENT_ROUTES`` see a
user); ``reauth`` (the session must be opened again with the second step); or
``unavailable`` (the read failed). The user is withheld, and the routes that
need one answer with the typed refusal.

The walk below is a black box: it sends a request to **every** route of the
app with a held session cookie and no other credential, and each route must
be in exactly one class:

- the allow-list: passes under ``enrol`` (for the allowed sign-in methods),
  refused like any other route under ``reauth`` and ``unavailable``;
- ``NO_SESSION_AUTHORITY``: a full session cookie alone gets nothing more
  from the route than no cookie does (public, or its credential is a token in
  the request), with the reason per row;
- ``OWN_MEANS``: the route answers a missing user by its own means (the login
  redirect, the protocol's error, the MCP transport's own cookie reader);
- everything else: exactly 403 ``AUTH-311`` (enrol), 401 ``AUTH-313``
  (reauth) or 503 ``AUTH-304`` (unavailable), for each sign-in method. The
  typed errors are not ``HTTPException``: a handler that resolved the user
  inside ``try / except Exception`` would answer 500 here and fail the walk.

Surfaces that a switch hides (404 before any credential is read) are switched
on, so the walk sees what a session gets from them.
"""

from __future__ import annotations

import ast
import json
import re
import uuid
from collections.abc import Iterator
from enum import Enum
from types import SimpleNamespace
from typing import Any, Literal, get_args, get_origin
from unittest.mock import AsyncMock, MagicMock

import fakeredis
import pytest
from fastapi import Depends, FastAPI, Request
from fastapi.testclient import TestClient

import api.main as api_main
import config.settings as config_settings
from api.main import app
from api.middleware.session import SessionMiddleware
from api.routes import auth as auth_routes
from api.routes import oidc as oidc_routes
from auth import dependencies as auth_dependencies
from auth import sign_in_policy
from auth.dependencies import _session_user_or_401, get_user_from_api_key_or_session
from auth.session import SESSION_COOKIE_NAME, SessionManager, is_container
from auth.sign_in_policy import ENROLMENT_ROUTES
from db.base import get_db
from tests.api._route_inventory import _iter_routes, function_ast, route_dependency_calls
from tests.auth._mfa_policy import (
    IN_SCOPE_NO_FACTOR,
    IN_SCOPE_TOTP,
    no_policy_db,
    patch_state,
    set_policy,
    state,
)
from tests.auth.test_session_container import FakeRedis
from tests.redis_fake_ops import DeferredPipeline
from utils.exceptions import MemoryCloudException

GATED = {
    "sub": "u-gated",
    "user_id": "u-gated",
    "email": "gated@example.test",
    "name": "Gated",
    "role": "user",
}
OTHER = {
    "sub": "u-other",
    "user_id": "u-other",
    "email": "other@example.test",
    "name": "Other",
    "role": "user",
}

GATE_ANSWER = {
    "enrol": (403, "AUTH-311"),
    "reauth": (401, "AUTH-313"),
    "unavailable": (503, "AUTH-304"),
}
# (verdict, sign-in method). ``reauth`` only meets a session opened with the
# password alone (or with no method recorded); ``enrol`` meets every method.
CASES: list[tuple[str, str | None]] = [
    ("enrol", "pwd"),
    ("enrol", "pwd+mfa"),
    ("enrol", "passkey"),
    ("enrol", "oauth"),
    ("enrol", None),
    ("reauth", "pwd"),
    ("reauth", None),
    ("unavailable", "pwd"),
    ("unavailable", "oauth"),
]

# The switches that hide a surface (404 before any credential is read).
SURFACE_SWITCHES: dict[str, Any] = {
    "enable_beta_invites": True,
    "enable_referrals": True,
    "enable_email_signup": True,
    "workspace_slot_suspension": "enforce",
    "sync_integrations_enabled": True,
    "sync_runs_enabled": True,
    "sync_managed_enabled": True,
    "oidc_enabled": True,
    "mcp_public_domains_enabled": True,
}

# ``(method, path) -> reason``: a full session cookie alone gets nothing more
# from these than no cookie does.
_PUBLIC = "public: no credential"
_PUBLIC_PATH = "PUBLIC_PATHS: the session middleware skips it"
_TOKEN = "the credential is a token in the request"
NO_SESSION_AUTHORITY: dict[tuple[str, str], str] = {
    ("GET", "/"): _PUBLIC_PATH,
    ("GET", "/health"): _PUBLIC_PATH,
    ("GET", "/readiness"): _PUBLIC,
    ("GET", "/docs"): _PUBLIC_PATH,
    ("GET", "/redoc"): _PUBLIC_PATH,
    ("GET", "/static/api/openapi.json"): "static files: the middleware skips /static/",
    ("GET", "/.well-known/google-connected-apps"): "discovery",
    ("GET", "/.well-known/kmc-sync-configuration"): "discovery",
    ("GET", "/.well-known/muse-challenge/{token}"): "discovery",
    ("GET", "/.well-known/oauth-authorization-server"): "discovery",
    ("GET", "/.well-known/oauth-protected-resource"): "discovery",
    ("GET", "/.well-known/oauth-protected-resource/mcp"): "discovery",
    ("GET", "/.well-known/openid-configuration"): "discovery",
    ("GET", "/api/v1/system/health"): _PUBLIC,
    ("GET", "/api/v1/system/info"): _PUBLIC_PATH,
    ("GET", "/api/v1/system/overview"): _PUBLIC,
    ("GET", "/api/v1/config/schema"): "public: the static configuration schema",
    ("GET", "/api/v1/contexts/current"): "removed endpoint: always 404",
    ("GET", "/api/v1/auth/config"): _PUBLIC_PATH,
    ("GET", "/api/v1/auth/providers"): _PUBLIC_PATH,
    ("POST", "/api/v1/auth/login"): _PUBLIC_PATH,
    ("POST", "/api/v1/auth/mfa/verify"): f"{_PUBLIC_PATH}; the pending token",
    ("POST", "/api/v1/auth/passkeys/authenticate/options"): _PUBLIC_PATH,
    ("POST", "/api/v1/auth/passkeys/authenticate/verify"): _PUBLIC_PATH,
    ("POST", "/api/v1/auth/passkeys/mfa/options"): f"{_PUBLIC_PATH}; the pending token",
    ("POST", "/api/v1/auth/passkeys/mfa/verify"): f"{_PUBLIC_PATH}; the pending token",
    ("POST", "/api/v1/auth/password/reset-request"): _PUBLIC_PATH,
    ("POST", "/api/v1/auth/password/reset"): f"{_PUBLIC_PATH}; the emailed token",
    ("POST", "/api/v1/auth/password/setup"): (
        f"{_PUBLIC_PATH}; the emailed token (the cookie only names a session to spare)"
    ),
    ("GET", "/api/v1/auth/google/login"): (
        f"{_PUBLIC_PATH}; the cookie only pins an add-account or link intent, "
        "checked at the callback"
    ),
    ("GET", "/api/v1/auth/github/login"): (
        f"{_PUBLIC_PATH}; the cookie only pins an add-account or link intent, "
        "checked at the callback"
    ),
    ("GET", "/api/v1/auth/google/callback"): (
        f"{_PUBLIC_PATH}; add-account and link take the verdict themselves"
    ),
    ("GET", "/api/v1/auth/github/callback"): (
        f"{_PUBLIC_PATH}; add-account and link take the verdict themselves"
    ),
    ("POST", "/api/v1/auth/logout"): "no auth dependency: ends the session in every state",
    ("POST", "/api/v1/auth/link-confirm/preview"): f"{_TOKEN} (the emailed link)",
    ("POST", "/api/v1/auth/link-confirm/complete"): f"{_TOKEN} (the emailed link)",
    ("POST", "/api/v1/auth/link-confirm/cancel"): f"{_TOKEN} (the emailed link)",
    ("POST", "/api/v1/auth/signup/email/request"): "public sign-up: no session",
    ("POST", "/api/v1/auth/signup/email/preview"): f"{_TOKEN} (the emailed link)",
    ("POST", "/api/v1/auth/signup/email/complete"): f"{_TOKEN} (the emailed link)",
    ("POST", "/api/v1/announcement-emails/unsubscribe"): f"{_TOKEN} (the signed link)",
    ("GET", "/api/v1/announcement-emails/unsubscribe/{token}"): f"{_TOKEN} (the signed link)",
    ("POST", "/api/v1/announcement-emails/unsubscribe/{token}"): f"{_TOKEN} (the signed link)",
    ("GET", "/api/v1/beta-invites/{token}/preview"): f"{_TOKEN} (the invite link)",
    ("GET", "/api/v1/invitations/{token}"): f"{_TOKEN} (the invitation link)",
    ("POST", "/api/v1/oauth/token"): f"{_TOKEN} (OAuth client credentials and grant)",
    ("POST", "/api/v1/oauth/token/"): f"{_TOKEN} (OAuth client credentials and grant)",
    ("POST", "/api/v1/oauth/introspect"): f"{_TOKEN} (OAuth client credentials)",
    ("POST", "/api/v1/oauth/revoke"): f"{_TOKEN} (OAuth client credentials)",
    ("POST", "/api/v1/oauth/register"): "public dynamic client registration",
    ("POST", "/api/v1/oauth/device/authorize"): f"{_TOKEN} (OAuth client)",
    ("POST", "/api/v1/oauth/device/verify"): f"{_TOKEN} (the user code)",
    ("POST", "/api/v1/oauth/device/audit-unauth"): "public: logs a /device page hit",
    ("POST", "/api/v1/share/recall"): f"{_TOKEN} (a share key)",
    ("GET", "/api/v1/share/sessions"): f"{_TOKEN} (a share key)",
    **{
        (m, "/mcp/public/{public_id}{path:path}"): "public MCP: anonymous by design"
        for m in ("DELETE", "GET", "PATCH", "POST", "PUT")
    },
}

# ``router module -> reason``: every route of the module authenticates with a
# credential in the request and none reads the session (checked statically
# below as well).
NO_SESSION_AUTHORITY_MODULES: dict[str, str] = {
    "api.routes.internal_billing": "service token of the billing service",
    "api.routes.internal_integrations": "service token of the billing service",
    "api.routes.internal_sync_installations": "service token of the billing service",
    "api.routes.internal_public_mcp_domains": "service token of the domain service",
    "api.routes.workers": "worker service token",
    "api.routes.observability": "observation credential",
    "api.routes.resource_management": "resource management token",
    "api.routes.resource_ingest": "resource ingest token",
    "api.routes.public_search": "public context key",
    "api.routes.me_workspaces": "OIDC access token",
    "api.routes.sync_installations": "OIDC access token",
    "api.routes.sync_records": "OIDC access token",
    "api.routes.sync_management": "OIDC access token",
    "api.routes.sync_activity": "OIDC access token",
    "api.routes.sync_feeds": "sync service token",
    "api.routes.sync_worker": "sync service token",
    "api.routes.oidc": (
        "OIDC token, userinfo, revocation, discovery and JWKS; /oidc/authorize is in OWN_MEANS"
    ),
}

# ``(method, path) -> (status, error)``: the answer to a held session, given
# by the route's own means. None: the protocol answers before the user
# matters (here the OIDC configuration, which the test has none of); the walk
# then checks only that the answer is not a gate code, and
# ``test_the_oidc_authorize_route_sees_no_browser_user`` shows the reader.
_MCP_OWN_READER = (401, "invalid_request")
OWN_MEANS: dict[tuple[str, str], tuple[int, str | None] | None] = {
    # The login redirect; the login page then shows the gate or the form.
    ("GET", "/api/v1/oauth/authorize"): (307, None),
    # The protocol's own answer; a missing browser user is a login redirect.
    ("GET", "/oidc/authorize"): None,
    ("POST", "/oidc/authorize"): None,
    # The MCP transport reads the cookie itself and takes the verdict.
    **{("DELETE", "/mcp{path:path}"): _MCP_OWN_READER},
    **{(m, "/mcp{path:path}"): _MCP_OWN_READER for m in ("GET", "PATCH", "POST", "PUT")},
    **{
        (m, "/mcp/w/{workspace_id}{path:path}"): _MCP_OWN_READER
        for m in ("DELETE", "GET", "PATCH", "POST", "PUT")
    },
}

# Routes that read the user in the handler body, after parsing a body: a
# minimal valid body, so the walk reaches the user check.
BODIES: dict[tuple[str, str], dict[str, Any]] = {
    ("POST", "/api/v1/contexts/{context_id}/members"): {"user_id": "u-2", "role": "viewer"},
    ("PUT", "/api/v1/contexts/{context_id}/members/{user_id}"): {"role": "viewer"},
    ("POST", "/api/v1/workspaces"): {"name": "Workspace"},
    ("PUT", "/api/v1/workspaces/{workspace_id}"): {"name": "Workspace"},
    ("POST", "/api/v1/oauth/device/confirm"): {"user_code": "ABCDEFGH", "approve": True},
}
FORMS: dict[tuple[str, str], dict[str, str]] = {
    ("POST", "/api/v1/oauth/authorize"): {"confirm": "yes", "csrf_token": "x"},
}
QUERIES: dict[tuple[str, str], str] = {
    ("GET", "/api/v1/oauth/authorize"): (
        "client_id=c-1&redirect_uri=https%3A%2F%2Fclient.example%2Fcb&response_type=code"
    ),
}


# --- the request machinery ---------------------------------------------------------


def _value(annotation: Any, name: str) -> str:
    if get_origin(annotation) is Literal:
        return str(get_args(annotation)[0])
    if isinstance(annotation, type) and issubclass(annotation, Enum):
        return str(next(iter(annotation)).value)
    if annotation is int:
        return "1"
    if annotation is uuid.UUID or name.endswith("id"):
        return str(uuid.uuid4())
    return "x"


def _path_params(dependant: Any, found: dict[str, Any]) -> dict[str, Any]:
    for field in getattr(dependant, "path_params", ()):
        found.setdefault(field.name, field.field_info.annotation)
    for sub in getattr(dependant, "dependencies", ()):
        _path_params(sub, found)
    return found


def _url(method: str, path: str, route: Any) -> str:
    params = _path_params(getattr(route, "dependant", None), {})
    url = re.sub(
        r"\{(\w+)(?::\w+)?\}",
        lambda m: "" if m.group(1) == "path" else _value(params.get(m.group(1), str), m.group(1)),
        path,
    )
    query = QUERIES.get((method, path))
    return f"{url}?{query}" if query else url


def _answer(response: Any) -> tuple[int, str | None]:
    try:
        body = response.json()
    except ValueError:
        body = None
    return response.status_code, body.get("error") if isinstance(body, dict) else None


async def _quiet_db() -> Iterator[Any]:
    """A database stand-in for the handlers an allowed request reaches."""
    db = MagicMock()
    result = MagicMock()
    result.scalar_one_or_none.return_value = None
    result.all.return_value = []
    db.execute = AsyncMock(return_value=result)
    db.scalar = AsyncMock(return_value=None)
    db.scalars = AsyncMock(return_value=[])
    for name in ("commit", "rollback", "flush", "close"):
        setattr(db, name, AsyncMock())
    yield db


@pytest.fixture
def manager(monkeypatch) -> SessionManager:
    fake = FakeRedis()
    monkeypatch.setattr(
        SessionManager, "_get_or_create_redis_client", staticmethod(lambda _url: fake)
    )
    mgr = SessionManager(redis_url="redis://fake:6379")
    monkeypatch.setattr(api_main, "_session_middleware_manager", mgr)
    monkeypatch.setattr(auth_routes, "_session_manager", mgr)
    return mgr


@pytest.fixture
def stack(monkeypatch, manager) -> Iterator[tuple[TestClient, SessionManager]]:
    settings = config_settings.get_settings()
    for name, value in SURFACE_SWITCHES.items():
        monkeypatch.setattr(settings, name, value)
    # The OIDC limiter's own Redis budget is not what the walk is about, and
    # no request of the walk is recorded as usage.
    monkeypatch.setattr(oidc_routes, "check_oidc_rate_limit", AsyncMock(return_value=None))
    monkeypatch.setattr("api.middleware.request_logger.log_usage", AsyncMock())
    app.dependency_overrides[get_db] = _quiet_db
    try:
        yield TestClient(app, raise_server_exceptions=False), manager
    finally:
        app.dependency_overrides.pop(get_db, None)


def _verdict(monkeypatch, verdict: str) -> None:
    set_policy(monkeypatch, "all")
    if verdict == "enrol":
        patch_state(monkeypatch, IN_SCOPE_NO_FACTOR)
    elif verdict == "reauth":
        patch_state(monkeypatch, IN_SCOPE_TOTP)
    else:
        patch_state(monkeypatch, RuntimeError("database down"))


def _send(client: TestClient, manager: SessionManager, method: str, path: str, route, amr):
    client.cookies.set(SESSION_COOKIE_NAME, manager.create_session(GATED, amr=amr))
    url = _url(method, path, route)
    key = (method, path)
    if key in FORMS:
        return client.request(method, url, data=FORMS[key], follow_redirects=False)
    if key in BODIES:
        return client.request(method, url, json=BODIES[key], follow_redirects=False)
    return client.request(method, url, follow_redirects=False)


def _module(route: Any) -> str:
    return getattr(route, "endpoint", None).__module__  # type: ignore[union-attr]


def _routes() -> list[tuple[str, str, Any]]:
    return [(m, p, r) for m, p, r, _ in _iter_routes(include_mcp=True)]


# --- the walk ------------------------------------------------------------------------


@pytest.mark.timeout(300)
@pytest.mark.usefixtures("request_limits_reported")
@pytest.mark.parametrize(("verdict", "amr"), CASES)
def test_every_route_answers_a_held_session_as_its_class(monkeypatch, stack, verdict, amr):
    client, manager = stack
    _verdict(monkeypatch, verdict)
    status, code = GATE_ANSWER[verdict]
    wrong: list[str] = []
    for method, path, route in _routes():
        key = (method, path)
        answer = _answer(_send(client, manager, method, path, route, amr))
        gated = answer == (status, code)
        if key in ENROLMENT_ROUTES:
            allowed = ENROLMENT_ROUTES[key]
            passes = verdict == "enrol" and (allowed is None or amr in allowed)
            if passes and (gated or answer[0] == 401 or answer[1] in ("AUTH-311", "AUTH-313")):
                wrong.append(f"{method} {path}: allow-listed but answered {answer}")
            if not passes and not gated:
                wrong.append(f"{method} {path}: expected {(status, code)}, got {answer}")
        elif key in OWN_MEANS:
            expected = OWN_MEANS[key]
            if (expected is None and gated) or (expected is not None and answer != expected):
                wrong.append(f"{method} {path}: own means {expected}, got {answer}")
        elif key in NO_SESSION_AUTHORITY or _module(route) in NO_SESSION_AUTHORITY_MODULES:
            if gated:
                wrong.append(f"{method} {path}: pinned as no session authority but gated")
        elif not gated:
            wrong.append(f"{method} {path}: expected {(status, code)}, got {answer}")
    assert wrong == [], "\n".join(wrong)


def test_every_pinned_row_matches_a_route_and_one_class_only():
    routes = {(m, p): r for m, p, r in _routes()}
    modules = {_module(r) for r in routes.values()}
    for table in (NO_SESSION_AUTHORITY, OWN_MEANS, ENROLMENT_ROUTES, BODIES, FORMS, QUERIES):
        assert set(table) - set(routes) == set(), "a pinned row matches no route"
    assert set(NO_SESSION_AUTHORITY_MODULES) - modules == set()
    assert not set(NO_SESSION_AUTHORITY) & set(OWN_MEANS)
    assert not set(NO_SESSION_AUTHORITY) & set(ENROLMENT_ROUTES)
    assert not set(OWN_MEANS) & set(ENROLMENT_ROUTES)
    for key, route in routes.items():
        if _module(route) in NO_SESSION_AUTHORITY_MODULES:
            assert key not in ENROLMENT_ROUTES and key not in NO_SESSION_AUTHORITY, key
    # The two handler-body readers of the consent and device routes are in the
    # gate class, not in a pinned one.
    for key in (("POST", "/api/v1/oauth/authorize"), ("POST", "/api/v1/oauth/device/confirm")):
        assert key not in NO_SESSION_AUTHORITY and key not in OWN_MEANS


_SESSION_READERS = {
    "get_current_user",
    "get_current_user_optional",
    "require_session_auth",
    "get_user_from_api_key_or_session",
    "require_admin",
}
_SESSION_NAMES = {
    "get_current_user",
    "get_current_user_id",
    "get_current_user_from_session",
    "_get_user_from_session",
    "SESSION_COOKIE_NAME",
}


def test_the_module_rows_read_no_session():
    """Static check of ``NO_SESSION_AUTHORITY_MODULES``, besides the black box.

    No route of those modules has a session dependency, and no handler names
    a session reader or the user the middleware sets. ``/oidc/authorize``
    reads the browser user (``_browser``) and is pinned in ``OWN_MEANS``.
    """
    found: list[str] = []
    for method, path, route, extra in _iter_routes(include_mcp=True):
        if _module(route) not in NO_SESSION_AUTHORITY_MODULES or (method, path) in OWN_MEANS:
            continue
        deps = {getattr(c, "__name__", "") for c in route_dependency_calls(route, extra)}
        if deps & _SESSION_READERS:
            found.append(f"{method} {path}: depends on {sorted(deps & _SESSION_READERS)}")
        tree = function_ast(route.endpoint)
        names = {
            node.id if isinstance(node, ast.Name) else node.attr
            for node in ast.walk(tree or ast.Module(body=[], type_ignores=[]))
            if isinstance(node, ast.Name | ast.Attribute)
        }
        if names & (_SESSION_NAMES | {"_browser"}):
            found.append(f"{method} {path}: names {sorted(names & _SESSION_NAMES)}")
    assert found == []


# --- the allow-list --------------------------------------------------------------------

_ENDPOINTS = {
    ("GET", "/api/v1/auth/me"): "api.routes.auth.get_current_user_info",
    ("GET", "/api/v1/auth/accounts"): "api.routes.auth.list_signed_in_accounts",
    ("POST", "/api/v1/auth/accounts/switch"): "api.routes.auth.switch_active_account",
    ("POST", "/api/v1/auth/mfa/setup"): "api.routes.mfa_settings.setup_mfa",
    ("POST", "/api/v1/auth/mfa/enable"): "api.routes.mfa_settings.enable_mfa",
    ("GET", "/api/v1/auth/passkeys"): "api.routes.passkeys.list_passkeys",
    ("POST", "/api/v1/auth/passkeys/register/options"): "api.routes.passkeys.register_options",
    ("POST", "/api/v1/auth/passkeys/register/verify"): "api.routes.passkeys.register_verify",
    ("DELETE", "/api/v1/me/password"): "api.routes.password.remove_password",
}


def test_the_allow_list_is_exactly_the_set_up_routes():
    assert set(ENROLMENT_ROUTES) == set(_ENDPOINTS)
    routes = {(m, p): r for m, p, r in _routes()}
    for key, qualified in _ENDPOINTS.items():
        endpoint = routes[key].endpoint
        assert f"{endpoint.__module__}.{endpoint.__name__}" == qualified
    assert ENROLMENT_ROUTES[("DELETE", "/api/v1/me/password")] == {"oauth", "passkey", "pwd+mfa"}
    assert all(v is None for k, v in ENROLMENT_ROUTES.items() if k[0] != "DELETE")


def test_an_allowed_request_of_a_held_session_passes_the_user_check():
    user = dict(GATED)
    request = MagicMock(spec=Request)
    request.state = SimpleNamespace(user=user, mfa_gate="enrol")
    request.url.path = "/api/v1/auth/me"
    assert _session_user_or_401(request, user) is user


# --- logout in every state -----------------------------------------------------------


@pytest.mark.parametrize("verdict", ["enrol", "reauth", "unavailable"])
@pytest.mark.parametrize("scope", ["all", "current"])
def test_logout_works_in_every_state(monkeypatch, manager, verdict, scope):
    _verdict(monkeypatch, verdict)
    sid = manager.create_session(OTHER, amr="oauth")
    manager.add_account(sid, GATED, amr="pwd")
    client = TestClient(app, raise_server_exceptions=False)
    client.cookies.set(SESSION_COOKIE_NAME, sid)
    response = client.post(f"/api/v1/auth/logout?scope={scope}")
    assert response.status_code == 200
    body = response.json()
    if scope == "all":
        assert body["session_ended"] is True
        assert manager.get_session(sid, update_access=False) is None
    else:
        # The held account is signed out; the other one is promoted.
        assert body["session_ended"] is False
        assert body["active_user_id"] == OTHER["user_id"]
        remaining = manager.list_accounts(sid)
        assert [a["user_id"] for a in remaining] == [OTHER["user_id"]]


# --- the middleware itself ---------------------------------------------------------------


def _replica(manager: SessionManager) -> tuple[FastAPI, list[dict[str, Any]]]:
    seen: list[dict[str, Any]] = []
    replica = FastAPI()

    @replica.get("/probe")
    async def _probe(request: Request) -> dict[str, Any]:
        seen.append(
            {
                "user": getattr(request.state, "user", "unset"),
                "user_id": getattr(request.state, "user_id", None),
                "gate": getattr(request.state, "mfa_gate", "unset"),
                "check": hasattr(request.state, "mfa_check"),
            }
        )
        return {}

    replica.add_middleware(SessionMiddleware, session_manager=manager)
    return replica, seen


def test_the_verdict_session_is_closed_before_the_handler_runs(monkeypatch, manager):
    set_policy(monkeypatch, "all")
    fake_db = patch_state(monkeypatch, IN_SCOPE_TOTP)
    at_handler: list[tuple[int, int]] = []
    replica = FastAPI()

    @replica.get("/probe")
    async def _probe() -> dict[str, Any]:
        at_handler.append((fake_db.opened, fake_db.closed))
        return {}

    replica.add_middleware(SessionMiddleware, session_manager=manager)
    client = TestClient(replica)
    client.cookies.set(SESSION_COOKIE_NAME, manager.create_session(GATED, amr="pwd+mfa"))
    assert client.get("/probe").status_code == 200
    assert at_handler == [(1, 1)]


def test_a_withheld_user_is_unassigned_and_user_id_is_still_set(monkeypatch, manager):
    _verdict(monkeypatch, "reauth")
    replica, seen = _replica(manager)
    client = TestClient(replica)
    client.cookies.set(SESSION_COOKIE_NAME, manager.create_session(GATED, amr="pwd"))
    client.get("/probe")
    assert seen == [{"user": "unset", "user_id": "u-gated", "gate": "reauth", "check": True}]


def test_mode_off_takes_todays_path_with_no_io(monkeypatch, manager):
    set_policy(monkeypatch, "off")
    no_policy_db(monkeypatch)
    monkeypatch.setattr(
        sign_in_policy, "load_account_state", AsyncMock(side_effect=AssertionError("no read"))
    )
    replica, seen = _replica(manager)
    client = TestClient(replica)
    client.cookies.set(SESSION_COOKIE_NAME, manager.create_session(GATED, amr="pwd"))
    client.get("/probe")
    assert seen[0]["user"]["user_id"] == "u-gated"
    assert seen[0]["gate"] == "unset" and seen[0]["check"] is False


def test_an_exception_in_the_check_is_unavailable_never_a_500(monkeypatch, manager):
    set_policy(monkeypatch, "all")
    monkeypatch.setattr(
        sign_in_policy, "session_verdict", AsyncMock(side_effect=RuntimeError("bug"))
    )
    replica, seen = _replica(manager)
    client = TestClient(replica, raise_server_exceptions=True)
    client.cookies.set(SESSION_COOKIE_NAME, manager.create_session(GATED, amr="pwd+mfa"))
    assert client.get("/probe").status_code == 200
    assert seen[0]["user"] == "unset" and seen[0]["gate"] == "unavailable"


def test_a_failing_read_answers_503_inside_cors(monkeypatch, manager):
    """The refusal comes from the route, so the browser can read it."""
    _verdict(monkeypatch, "unavailable")
    origin = config_settings.get_settings().cors_origins_list[0]
    client = TestClient(app, raise_server_exceptions=False)
    client.cookies.set(SESSION_COOKIE_NAME, manager.create_session(GATED, amr="pwd+mfa"))
    response = client.get("/api/v1/agents", headers={"Origin": origin})
    assert _answer(response) == (503, "AUTH-304")
    assert response.headers.get("access-control-allow-origin") == origin


def test_a_pre_container_flat_record_is_judged_as_pwd(monkeypatch, manager):
    """A session written before the container shape (and before ``amr``)."""
    _verdict(monkeypatch, "reauth")
    manager._redis.store["session:flat-1"] = json.dumps(dict(GATED))
    replica, seen = _replica(manager)
    client = TestClient(replica)
    client.cookies.set(SESSION_COOKIE_NAME, "flat-1")
    client.get("/probe")
    assert seen[0]["user"] == "unset" and seen[0]["gate"] == "reauth"


def test_the_session_record_is_not_touched_on_reauth(monkeypatch, manager):
    _verdict(monkeypatch, "reauth")
    sid = manager.create_session(OTHER, amr="oauth")
    manager.add_account(sid, GATED, amr="pwd")
    before = manager._redis.store[f"session:{sid}"]
    replica, _seen = _replica(manager)
    client = TestClient(replica)
    client.cookies.set(SESSION_COOKIE_NAME, sid)
    client.get("/probe")
    assert manager._redis.store[f"session:{sid}"] == before


def test_a_valid_api_key_with_a_held_cookie_is_served_by_the_key(monkeypatch, manager):
    _verdict(monkeypatch, "enrol")
    replica = FastAPI()

    @replica.get("/probe")
    async def _probe(user: dict = Depends(get_user_from_api_key_or_session)) -> dict[str, Any]:
        return {"user_id": user["user_id"]}

    replica.add_middleware(SessionMiddleware, session_manager=manager)
    replica.add_exception_handler(MemoryCloudException, api_main.memory_cloud_exception_handler)
    replica.dependency_overrides[get_db] = _quiet_db
    verified = SimpleNamespace(
        bound_context_id=None,
        public_id="akey_x",
        user_id="key-owner",
        workspace_id=None,
        key_prefix="kagura_x",
    )
    monkeypatch.setattr("auth.api_keys.APIKeyManager.verify_key", AsyncMock(return_value=verified))
    monkeypatch.setattr(auth_dependencies, "_apply_connector_key_scope", lambda *_a: None)
    monkeypatch.setattr(auth_dependencies, "_commit_key_verification", AsyncMock())
    monkeypatch.setattr(
        auth_dependencies,
        "_build_api_key_user_dict",
        AsyncMock(return_value={"user_id": "key-owner"}),
    )
    monkeypatch.setattr("auth.agent_scope.set_agent_scope_from_verified", lambda *_a: None)
    client = TestClient(replica)
    client.cookies.set(SESSION_COOKIE_NAME, manager.create_session(GATED, amr="pwd"))
    response = client.get("/probe", headers={"Authorization": "Bearer kagura_x_secret"})
    assert response.status_code == 200
    assert response.json() == {"user_id": "key-owner"}
    # Without the key the same cookie is refused with the gate's answer.
    assert _answer(client.get("/probe")) == (403, "AUTH-311")


# --- readers that answer by their own means --------------------------------------------


def test_the_consent_page_sends_a_held_session_to_the_login_page(monkeypatch, stack):
    client, manager = stack
    _verdict(monkeypatch, "enrol")
    client.cookies.set(SESSION_COOKIE_NAME, manager.create_session(GATED, amr="pwd"))
    response = client.get(
        "/api/v1/oauth/authorize?" + QUERIES[("GET", "/api/v1/oauth/authorize")],
        follow_redirects=False,
    )
    assert response.status_code == 307
    assert "/login?return_to=" in response.headers["location"]


def test_the_oidc_authorize_route_sees_no_browser_user(monkeypatch, stack):
    client, manager = stack
    seen: list[Any] = []
    real = oidc_routes._browser

    def _recording(request):
        seen.append(real(request))
        return seen[-1]

    monkeypatch.setattr(oidc_routes, "_browser", _recording)
    for verdict, expected_user in (("enrol", None), ("reauth", None)):
        _verdict(monkeypatch, verdict)
        seen.clear()
        client.cookies.set(SESSION_COOKIE_NAME, manager.create_session(GATED, amr="pwd"))
        client.get("/oidc/authorize")
        assert seen and seen[0] is expected_user
    # A full session is seen.
    set_policy(monkeypatch, "off")
    seen.clear()
    client.cookies.set(SESSION_COOKIE_NAME, manager.create_session(GATED, amr="pwd"))
    client.get("/oidc/authorize")
    assert seen and seen[0] is not None and seen[0][0] == "u-gated"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("verdict", "amr", "expected"),
    [
        ("enrol", "pwd+mfa", None),
        ("reauth", "pwd", None),
        ("unavailable", "oauth", None),
        ("full", "pwd+mfa", "u-gated"),
    ],
)
async def test_the_mcp_cookie_reader_refuses_unless_full(
    monkeypatch, manager, verdict, amr, expected
):
    from mcp_server.auth import _verify_session_cookie

    if verdict == "full":
        set_policy(monkeypatch, "all")
        patch_state(monkeypatch, IN_SCOPE_TOTP)
    else:
        _verdict(monkeypatch, verdict)
    sid = manager.create_session(GATED, amr=amr)
    assert await _verify_session_cookie(f"{SESSION_COOKIE_NAME}={sid}".encode()) == expected


@pytest.mark.asyncio
async def test_the_mcp_cookie_reader_does_no_io_with_the_mode_off(monkeypatch, manager):
    from mcp_server.auth import _verify_session_cookie

    set_policy(monkeypatch, "off")
    no_policy_db(monkeypatch)
    sid = manager.create_session(GATED, amr="pwd")
    assert await _verify_session_cookie(f"{SESSION_COOKIE_NAME}={sid}".encode()) == "u-gated"


# --- the lifetime is renewed for admitted requests only (#3366) -------------------------

RENEWAL_TTL = 3600
AGED_TTL = 100
_INDEX_KEY = "user_sessions:u-gated"


class RecordingRedis:
    """Forwards to a fakeredis client (real TTL semantics) and records each command."""

    def __init__(self) -> None:
        self._fake = fakeredis.FakeRedis(decode_responses=True)
        self.commands: list[tuple[str, str]] = []

    def __getattr__(self, name: str) -> Any:
        real = getattr(self._fake, name)

        def _call(*args: Any, **kwargs: Any) -> Any:
            self.commands.append((name, args[0]))
            return real(*args, **kwargs)

        return _call

    def pipeline(self, transaction: bool = True) -> DeferredPipeline:
        return DeferredPipeline(self)

    @property
    def fake(self) -> fakeredis.FakeRedis:
        """The client itself, for set-up and assertions that are not recorded."""
        return self._fake


@pytest.fixture
def recorder(monkeypatch) -> RecordingRedis:
    recording = RecordingRedis()
    monkeypatch.setattr(
        SessionManager, "_get_or_create_redis_client", staticmethod(lambda _url: recording)
    )
    return recording


@pytest.fixture
def renewing(recorder) -> SessionManager:
    return SessionManager(redis_url="redis://fake:6379", session_ttl=RENEWAL_TTL)


def _aged_session(renewing: SessionManager, recorder: RecordingRedis, amr) -> str:
    sid = renewing.create_session(GATED, amr=amr)
    _age(recorder, sid)
    return sid


def _aged_flat_session(recorder: RecordingRedis) -> str:
    recorder.fake.setex("session:flat-1", AGED_TTL, json.dumps(dict(GATED)))
    recorder.commands.clear()
    return "flat-1"


def _age(recorder: RecordingRedis, sid: str) -> None:
    recorder.fake.expire(f"session:{sid}", AGED_TTL)
    recorder.fake.expire(_INDEX_KEY, AGED_TTL)
    recorder.commands.clear()


def _ttls(recorder: RecordingRedis, sid: str) -> tuple[int, int]:
    return recorder.fake.ttl(f"session:{sid}"), recorder.fake.ttl(_INDEX_KEY)


def _is_renewed(recorder: RecordingRedis, sid: str) -> bool:
    record, index = _ttls(recorder, sid)
    assert (record > AGED_TTL) == (index > AGED_TTL), "the index moves with the record"
    return record > AGED_TTL


def _full_verdict(monkeypatch) -> None:
    """A full verdict with the policy on, for a record of any shape."""
    set_policy(monkeypatch, "all")
    patch_state(monkeypatch, state(has_password=False))


def _probe_client(renewing: SessionManager, sid: str) -> tuple[TestClient, list[dict[str, Any]]]:
    replica, seen = _replica(renewing)

    @replica.get("/api/v1/auth/me")
    async def _me(request: Request) -> dict[str, Any]:
        return {"user_id": request.state.user["user_id"]}

    client = TestClient(replica)
    client.cookies.set(SESSION_COOKIE_NAME, sid)
    return client, seen


async def _mcp_read(sid: str) -> str | None:
    from mcp_server.auth import _verify_session_cookie

    return await _verify_session_cookie(f"{SESSION_COOKIE_NAME}={sid}".encode())


def _renewing_read(sid: str) -> list[tuple[str, str]]:
    """The commands of the renewing read of a session with ONE index id.

    ``GATED`` has one (``sub`` and ``user_id`` are equal); the order of the
    index writes of a container with several ids is not fixed.
    """
    return [
        ("get", f"session:{sid}"),
        ("expire", f"session:{sid}"),
        ("sadd", _INDEX_KEY),
        ("expire", _INDEX_KEY),
    ]


def test_policy_off_the_middleware_issues_todays_commands(monkeypatch, renewing, recorder):
    set_policy(monkeypatch, "off")
    sid = _aged_session(renewing, recorder, "pwd")
    client, seen = _probe_client(renewing, sid)
    client.get("/probe")
    assert seen[0]["user"]["user_id"] == "u-gated"
    assert recorder.commands == _renewing_read(sid)
    assert _is_renewed(recorder, sid)


@pytest.mark.parametrize("verdict", ["enrol", "reauth", "unavailable"])
def test_a_refused_request_leaves_the_ttls_alone(monkeypatch, renewing, recorder, verdict):
    _verdict(monkeypatch, verdict)
    sid = _aged_session(renewing, recorder, "pwd")
    before = recorder.fake.get(f"session:{sid}")
    client, seen = _probe_client(renewing, sid)
    client.get("/probe")
    assert seen[0]["user"] == "unset" and seen[0]["gate"] == verdict
    assert recorder.commands == [("get", f"session:{sid}")]
    assert not _is_renewed(recorder, sid)
    assert recorder.fake.get(f"session:{sid}") == before


def test_a_check_that_raises_does_not_renew(monkeypatch, renewing, recorder):
    set_policy(monkeypatch, "all")
    monkeypatch.setattr(
        sign_in_policy, "session_verdict", AsyncMock(side_effect=RuntimeError("bug"))
    )
    sid = _aged_session(renewing, recorder, "pwd+mfa")
    client, seen = _probe_client(renewing, sid)
    client.get("/probe")
    assert seen[0]["gate"] == "unavailable"
    assert recorder.commands == [("get", f"session:{sid}")]
    assert not _is_renewed(recorder, sid)


def test_an_admitted_request_renews_the_ttls(monkeypatch, renewing, recorder):
    """One round trip more than with the policy off: the renewal reads again."""
    _full_verdict(monkeypatch)
    sid = _aged_session(renewing, recorder, "pwd")
    client, seen = _probe_client(renewing, sid)
    client.get("/probe")
    assert seen[0]["user"]["user_id"] == "u-gated"
    assert recorder.commands == [("get", f"session:{sid}"), *_renewing_read(sid)]
    assert _is_renewed(recorder, sid)


def test_a_held_session_on_a_set_up_route_renews(monkeypatch, renewing, recorder):
    _verdict(monkeypatch, "enrol")
    sid = _aged_session(renewing, recorder, "pwd")
    client, _seen = _probe_client(renewing, sid)
    client.get("/probe")
    assert not _is_renewed(recorder, sid)
    assert client.get("/api/v1/auth/me").json() == {"user_id": "u-gated"}
    assert _is_renewed(recorder, sid)


def test_a_flat_record_is_rewritten_by_the_first_admitted_request_only(
    monkeypatch, renewing, recorder
):
    sid = _aged_flat_session(recorder)
    flat = recorder.fake.get(f"session:{sid}")
    client, seen = _probe_client(renewing, sid)

    _verdict(monkeypatch, "reauth")
    client.get("/probe")
    assert seen[-1]["gate"] == "reauth"
    assert recorder.fake.get(f"session:{sid}") == flat
    assert recorder.fake.ttl(f"session:{sid}") <= AGED_TTL
    assert not recorder.fake.exists(_INDEX_KEY)

    _full_verdict(monkeypatch)
    client.get("/probe")
    assert seen[-1]["user"]["user_id"] == "u-gated"
    assert is_container(json.loads(recorder.fake.get(f"session:{sid}")))
    assert recorder.fake.smembers(_INDEX_KEY) == {sid}
    assert _is_renewed(recorder, sid)

    recorder.commands.clear()
    client.get("/probe")
    assert "set" not in [name for name, _key in recorder.commands]


def test_a_session_deleted_during_the_verdict_is_not_brought_back(monkeypatch, renewing, recorder):
    _full_verdict(monkeypatch)
    sid = _aged_session(renewing, recorder, "pwd")
    real = sign_in_policy.session_verdict

    async def _delete_then_judge(identity):
        renewing.delete_session(sid)
        return await real(identity)

    monkeypatch.setattr(sign_in_policy, "session_verdict", _delete_then_judge)
    client, _seen = _probe_client(renewing, sid)
    assert client.get("/probe").status_code == 200
    assert recorder.fake.keys("*") == []


@pytest.mark.asyncio
async def test_policy_off_the_mcp_reader_issues_todays_commands(monkeypatch, renewing, recorder):
    set_policy(monkeypatch, "off")
    sid = _aged_session(renewing, recorder, "pwd")
    # The reader builds its own manager with the default lifetime.
    assert await _mcp_read(sid) == "u-gated"
    assert recorder.commands == _renewing_read(sid)
    assert _is_renewed(recorder, sid)


@pytest.mark.asyncio
@pytest.mark.parametrize("verdict", ["enrol", "reauth", "unavailable"])
async def test_the_mcp_reader_does_not_renew_a_refused_session(
    monkeypatch, renewing, recorder, verdict
):
    _verdict(monkeypatch, verdict)
    sid = _aged_session(renewing, recorder, "pwd")
    assert await _mcp_read(sid) is None
    assert recorder.commands == [("get", f"session:{sid}")]
    assert not _is_renewed(recorder, sid)


@pytest.mark.asyncio
async def test_the_mcp_reader_does_not_renew_when_the_verdict_raises(
    monkeypatch, renewing, recorder
):
    set_policy(monkeypatch, "all")
    monkeypatch.setattr(
        sign_in_policy, "session_verdict", AsyncMock(side_effect=RuntimeError("bug"))
    )
    sid = _aged_session(renewing, recorder, "pwd+mfa")
    assert await _mcp_read(sid) is None
    assert recorder.commands == [("get", f"session:{sid}")]
    assert not _is_renewed(recorder, sid)


@pytest.mark.asyncio
async def test_the_mcp_reader_renews_a_full_session(monkeypatch, renewing, recorder):
    _full_verdict(monkeypatch)
    sid = _aged_session(renewing, recorder, "pwd")
    assert await _mcp_read(sid) == "u-gated"
    assert recorder.commands == [("get", f"session:{sid}"), *_renewing_read(sid)]
    assert _is_renewed(recorder, sid)


@pytest.mark.asyncio
async def test_the_mcp_reader_rewrites_a_flat_record_only_when_full(
    monkeypatch, renewing, recorder
):
    sid = _aged_flat_session(recorder)
    flat = recorder.fake.get(f"session:{sid}")
    _verdict(monkeypatch, "reauth")
    assert await _mcp_read(sid) is None
    assert recorder.fake.get(f"session:{sid}") == flat
    assert not recorder.fake.exists(_INDEX_KEY)
    _full_verdict(monkeypatch)
    assert await _mcp_read(sid) == "u-gated"
    assert is_container(json.loads(recorder.fake.get(f"session:{sid}")))


# --- one log line per refusal ------------------------------------------------------


@pytest.mark.parametrize(
    ("gate", "status", "code", "expected"),
    [
        # The policy's own line at info carries the verdict and the method;
        # the exception handler adds none.
        ("enrol", 403, "AUTH-311", [("mfa_gate_refused", "info")]),
        ("reauth", 401, "AUTH-313", [("mfa_gate_refused", "info")]),
        # A failed read: the handler's line only.
        ("unavailable", 503, "AUTH-304", [("exception_occurred", "error")]),
    ],
)
def test_a_refusal_is_logged_once(gate, status, code, expected):
    import structlog

    from api.main import memory_cloud_exception_handler
    from auth.sign_in_policy import RequestCheck, SessionVerdict, refuse_gated_request

    probe = FastAPI()
    probe.add_exception_handler(MemoryCloudException, memory_cloud_exception_handler)  # type: ignore[arg-type]

    @probe.get("/probe")
    async def _probe(request: Request) -> dict:
        request.state.mfa_gate = gate
        request.state.mfa_check = RequestCheck(
            verdict=SessionVerdict(gate),  # type: ignore[arg-type]
            amr="pwd",
            amr_recorded=True,
            admitted=False,
        )
        refuse_gated_request(request)
        return {}

    client = TestClient(probe, raise_server_exceptions=False)
    with structlog.testing.capture_logs() as logs:
        response = client.get("/probe")
    assert (response.status_code, response.json()["error"]) == (status, code)
    assert [(e["event"], e["log_level"]) for e in logs] == expected
