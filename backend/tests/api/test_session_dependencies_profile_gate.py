"""The session dependencies and a session held for its host profile (#3390).

The session middleware takes the decision once and withholds the user. Every
session branch of ``auth.dependencies`` reads ``request.state.user`` only, so
none admits a held session and none asks the decision again.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
import structlog
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

import api.main as api_main
from api.middleware.session import SessionMiddleware
from auth import dependencies as auth_dependencies
from auth.dependencies import (
    get_current_user,
    get_current_user_optional,
    get_user_from_api_key_or_session,
    require_admin,
    require_session_auth,
)
from auth.session import SESSION_COOKIE_NAME, SessionManager
from db.base import get_db
from tests.api.test_session_mfa_gate import GATED, _answer, _quiet_db
from tests.auth._host_profiles import (
    LISTED,
    AccessRecorder,
    no_access_read,
    recording_store,
    use_access,
    use_profiles,
)
from tests.auth._mfa_policy import no_policy_db, set_policy
from utils.exceptions import MemoryCloudException

SRC = Path(__file__).resolve().parents[2] / "src"

# The probe route of each dependency.
NEEDS_USER: dict[str, Any] = {
    "/current": get_current_user,
    "/session": require_session_auth,
    "/key-or-session": get_user_from_api_key_or_session,
    "/admin": require_admin,
}
OPTIONAL = "/optional"
PROBES = [*NEEDS_USER, OPTIONAL]
OUTCOMES = ["allow", "refuse", "start", "unavailable"]
ONE_DECISION = [("u-gated", "default")]


class _Probe:
    def __init__(self, client: TestClient, sessions: SessionManager) -> None:
        self.client = client
        self.sessions = sessions

    def get(self, path: str, *, cookie: bool = True, **kwargs: Any) -> tuple[Any, list[Any]]:
        """(the response, the events logged for the request)."""
        self.client.cookies.clear()
        if cookie:
            identity = {**GATED, "role": "admin"}
            sid = self.sessions.create_session(identity, amr="pwd")
            self.client.cookies.set(SESSION_COOKIE_NAME, sid)
        with structlog.testing.capture_logs() as logs:
            response = self.client.get(path, **kwargs)
        return response, [(e["event"], e["log_level"]) for e in logs]


@pytest.fixture
def probe(monkeypatch) -> Iterator[_Probe]:
    set_policy(monkeypatch, "off")
    no_policy_db(monkeypatch)
    use_profiles(monkeypatch, LISTED)
    sessions, _redis = recording_store(monkeypatch, 3600)
    replica = FastAPI()

    def _route(path: str, dependency: Any) -> None:
        async def _handler(user: dict | None = Depends(dependency)) -> dict[str, Any]:
            return {"user_id": user["user_id"] if user else None}

        replica.add_api_route(path, _handler, methods=["GET"])

    for path, dependency in NEEDS_USER.items():
        _route(path, dependency)
    _route(OPTIONAL, get_current_user_optional)
    replica.add_middleware(SessionMiddleware, session_manager=sessions)
    replica.add_exception_handler(MemoryCloudException, api_main.memory_cloud_exception_handler)  # type: ignore[arg-type]
    replica.dependency_overrides[get_db] = _quiet_db
    yield _Probe(TestClient(replica, raise_server_exceptions=False), sessions)


def _decide(monkeypatch, outcome: str) -> AccessRecorder:
    return use_access(monkeypatch, {("u-gated", "default"): outcome}, default="allow")


@pytest.mark.parametrize("path", PROBES)
def test_an_allowed_session_reaches_every_branch(monkeypatch, probe, path):
    recorder = _decide(monkeypatch, "allow")
    response, _events = probe.get(path)
    assert (response.status_code, response.json()) == (200, {"user_id": "u-gated"})
    assert recorder.calls == ONE_DECISION


@pytest.mark.parametrize("path", PROBES)
@pytest.mark.parametrize("outcome", ["refuse", "start"])
def test_a_refused_session_is_answered_as_no_session(monkeypatch, probe, path, outcome):
    recorder = _decide(monkeypatch, outcome)
    anonymous, anonymous_events = probe.get(path, cookie=False)
    assert recorder.calls == []
    held, held_events = probe.get(path)
    assert (held.status_code, held.json()) == (anonymous.status_code, anonymous.json())
    if path == OPTIONAL:
        assert (held.status_code, held.json()) == (200, {"user_id": None})
    else:
        assert (held.status_code, held.json()) == (401, {"detail": "Not authenticated"})
    assert held_events == anonymous_events
    assert recorder.calls == ONE_DECISION


@pytest.mark.parametrize("path", PROBES)
def test_an_unreadable_decision_is_503(monkeypatch, probe, path):
    recorder = _decide(monkeypatch, "unavailable")
    response, events = probe.get(path)
    if path == OPTIONAL:
        assert (response.status_code, response.json()) == (200, {"user_id": None})
    else:
        assert _answer(response) == (503, "AUTH-304")
        assert events == [("exception_occurred", "error")]
    assert recorder.calls == ONE_DECISION


@pytest.mark.parametrize("path", PROBES)
@pytest.mark.parametrize("outcome", OUTCOMES)
def test_no_branch_decides_again(monkeypatch, probe, path, outcome):
    entered = no_access_read(monkeypatch)
    recorder = _decide(monkeypatch, outcome)
    probe.get(path)
    assert recorder.calls == ONE_DECISION
    assert entered == []


def test_a_valid_api_key_with_a_held_cookie_is_served_by_the_key(monkeypatch, probe):
    _decide(monkeypatch, "refuse")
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
    served, _events = probe.get(
        "/key-or-session", headers={"Authorization": "Bearer kagura_x_secret"}
    )
    assert (served.status_code, served.json()) == (200, {"user_id": "key-owner"})
    # Without the key the same cookie is no session.
    refused, _events = probe.get("/key-or-session")
    assert (refused.status_code, refused.json()) == (401, {"detail": "Not authenticated"})


# --- the decision has two askers ----------------------------------------------------------


def _names(tree: ast.AST) -> set[str]:
    """Identifiers, attributes, imported names and definitions; no text."""
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            found.add(node.id)
        elif isinstance(node, ast.Attribute):
            found.add(node.attr)
        elif isinstance(node, ast.alias):
            found.add(node.name)
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            found.add(node.name)
    return found


def _reads_profile_gate(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "getattr"
        and len(node.args) >= 2
        and isinstance(node.args[1], ast.Constant)
        and node.args[1].value == "profile_gate"
    )


def test_the_decision_is_named_in_three_files():
    askers: list[str] = []
    attributes: list[tuple[str, str]] = []
    reads: list[str] = []
    dependency_names: set[str] = set()
    for path in sorted(SRC.rglob("*.py")):
        name = str(path.relative_to(SRC))
        source = path.read_text(encoding="utf-8")
        if name == "auth/dependencies.py":
            dependency_names = _names(ast.parse(source))
        if "request_profile_access" not in source and "profile_gate" not in source:
            continue
        tree = ast.parse(source)
        if "request_profile_access" in _names(tree):
            askers.append(name)
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr == "profile_gate":
                attributes.append((name, type(node.ctx).__name__))
            if _reads_profile_gate(node):
                reads.append(name)
    assert askers == ["api/middleware/session.py", "auth/session_grant.py", "mcp_server/auth.py"]
    assert attributes == [("api/middleware/session.py", "Store")]
    assert reads == ["auth/sign_in_policy.py"]
    assert dependency_names and not dependency_names & {
        "request_profile_access",
        "require_profile_access",
        "profile_access",
        "profile_access_in_force",
        "decide_session_grant",
        "PROFILE_GATE_EXEMPT",
    }
