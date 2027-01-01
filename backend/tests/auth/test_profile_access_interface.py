"""The shared interface of the host profile access decision (#3388).

What the sign-in paths, the request paths and e-mail sign-up build on: the two
answers of a decision that does not allow, the functions of
``auth.session_grant`` that ask it, the surfaces and the entry of a profile,
the test helpers that stand in for the decision, and the failure reason a
refusal is recorded under. How a grant is issued is in
``test_session_grant.py``. No test here opens a database.
"""

from __future__ import annotations

import dataclasses
import inspect
from collections.abc import Callable
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import AsyncMock

import pytest
import structlog
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from auth import host_profile_access as access
from auth.flow_profile import flow_profile_matches, remember_flow_profile
from auth.host_profile import profile_entry
from auth.profile_surfaces import (
    provider_sign_in_offered,
    require_additional_profile,
    require_default_profile,
)
from auth.session import SessionManager
from auth.session_grant import (
    PROFILE_GATE_EXEMPT,
    SessionGrant,
    decide_session_grant,
    profile_access,
    profile_access_in_force,
    request_profile_access,
    require_profile_access,
    session_account_id,
)
from auth.sign_in_policy import ENROLMENT_ROUTES, policy_unavailable_error
from services.audit_envelope import CLOSED_VALUE_KEYS
from services.audit_log_catalog import SIGN_IN_FAILED_ACTION
from services.sign_in_records import FAILURE_REASONS
from tests.api._profile_requests import DEFAULT_HOST, SECOND_HOST, profile_request
from tests.auth._host_profiles import (
    LISTED,
    SECOND,
    THIRD,
    http_scope,
    no_access_read,
    use_access,
    use_profiles,
)
from utils.exceptions import (
    HostProfileAccessRefusedError,
    HostProfileAccessUnavailableError,
    MemoryCloudException,
    SurfaceSwitchedOffError,
)

ANSWERS = [HostProfileAccessRefusedError, HostProfileAccessUnavailableError]
# Outcome -> what a decision that raises answers with.
RAISED = [
    ("allow", None),
    ("start", HostProfileAccessRefusedError),
    ("refuse", HostProfileAccessRefusedError),
    ("unavailable", HostProfileAccessUnavailableError),
]
OUTCOMES = [outcome for outcome, _raised in RAISED]
WITHOUT_ID = [None, {}, {"email": "a@example.org"}, {"user_id": 7}]


def _rows(monkeypatch, rows: dict[str, str]) -> list[int]:
    """The real reader over ``rows``, without a database; one entry per session opened."""
    opened: list[int] = []

    def _db() -> Any:
        @asynccontextmanager
        async def _cm():
            opened.append(1)
            yield object()

        return _cm()

    monkeypatch.setattr(access, "_access_db", _db)
    monkeypatch.setattr(access, "_account_rows", AsyncMock(return_value=rows))
    return opened


# --- the two answers ---------------------------------------------------------------


def test_the_refusal_is_one_fixed_answer():
    error = HostProfileAccessRefusedError()
    assert (error.status_code, error.error_code, error.message, error.details, error.log_level) == (
        403,
        "AUTH-315",
        "This sign-in is not available here.",
        {},
        "info",
    )


def test_the_unavailable_answer_is_the_sign_in_policys():
    error, policys = HostProfileAccessUnavailableError(), policy_unavailable_error()
    assert (error.status_code, error.error_code) == (503, "AUTH-304")
    assert (error.status_code, error.error_code, error.message) == (
        policys.status_code,
        policys.error_code,
        policys.message,
    )
    assert error.log_level == "error"
    assert error.details == {}


@pytest.mark.parametrize("answer", ANSWERS)
def test_neither_takes_an_argument(answer):
    """Nothing about the request can reach the body."""
    assert list(inspect.signature(answer).parameters) == []
    with pytest.raises(TypeError):
        answer("u-1")
    with pytest.raises(TypeError):
        answer(user_id="u-1")


@pytest.mark.parametrize("answer", ANSWERS)
def test_the_wire_answers(answer):
    from api.main import memory_cloud_exception_handler

    app = FastAPI()
    app.add_exception_handler(MemoryCloudException, memory_cloud_exception_handler)  # type: ignore[arg-type]

    @app.get("/probe")
    async def _probe() -> None:
        raise answer()

    expected = answer()
    with structlog.testing.capture_logs() as logs:
        response = TestClient(app).get("/probe")
    assert response.status_code == expected.status_code
    assert response.json() == {
        "error": expected.error_code,
        "message": expected.message,
        "details": {},
    }
    (line,) = [entry for entry in logs if entry["event"] == "exception_occurred"]
    assert line["log_level"] == expected.log_level


# --- the shape of the interface ----------------------------------------------------


@pytest.mark.parametrize(
    "function",
    [
        profile_access,
        require_profile_access,
        decide_session_grant,
        request_profile_access,
        remember_flow_profile,
        flow_profile_matches,
        SessionManager.delete_user_sessions,
    ],
)
def test_the_host_profile_is_keyword_only(function: Callable[..., Any]):
    """The session-store ratchet finds a call by its ``host_profile=`` keyword."""
    parameter = inspect.signature(function).parameters["host_profile"]
    assert parameter.kind is inspect.Parameter.KEYWORD_ONLY


def test_the_decisions_are_coroutine_functions():
    for function in (
        profile_access,
        require_profile_access,
        decide_session_grant,
        request_profile_access,
    ):
        assert inspect.iscoroutinefunction(function), function.__name__
    assert not inspect.iscoroutinefunction(profile_access_in_force)
    assert not inspect.iscoroutinefunction(session_account_id)


def test_in_force_means_listed(monkeypatch):
    use_profiles(monkeypatch)
    assert profile_access_in_force() is False
    use_profiles(monkeypatch, LISTED)
    assert profile_access_in_force() is True
    use_profiles(monkeypatch, SECOND, THIRD)
    assert profile_access_in_force() is True
    use_profiles(monkeypatch)
    assert profile_access_in_force() is False


# --- the outcome and the early decision --------------------------------------------


@pytest.mark.parametrize("outcome", OUTCOMES)
async def test_the_outcome_is_handed_on_as_it_is(monkeypatch, outcome):
    recorder = use_access(monkeypatch, {("u-1", "second"): outcome})
    db: Any = object()
    assert await profile_access("u-1", host_profile="second", db=db) == outcome
    assert await profile_access(None, host_profile="second") == "refuse"
    assert recorder.calls == [("u-1", "second"), (None, "second")]
    assert recorder.sessions == [db, None]


@pytest.mark.parametrize(("outcome", "raised"), RAISED)
async def test_the_early_decision_raises_unless_allowed(monkeypatch, outcome, raised):
    recorder = use_access(monkeypatch, {("u-1", "second"): outcome})
    if raised is None:
        assert await require_profile_access("u-1", host_profile="second") is None
    else:
        with pytest.raises(raised):
            await require_profile_access("u-1", host_profile="second")
    assert recorder.calls == [("u-1", "second")]


async def test_a_new_account_is_asked_as_none(monkeypatch):
    recorder = use_access(monkeypatch, {(None, "default"): "allow"})
    await require_profile_access(None, host_profile="default")
    assert recorder.calls == [(None, "default")]


async def test_a_new_account_is_settled_by_the_settings(monkeypatch):
    entered = no_access_read(monkeypatch)
    use_profiles(monkeypatch, SECOND)
    await require_profile_access(None, host_profile="default")
    with pytest.raises(HostProfileAccessRefusedError):
        await require_profile_access(None, host_profile="second")
    use_profiles(monkeypatch, dataclasses.replace(SECOND, self_signup=True))
    await require_profile_access(None, host_profile="second")
    assert entered == []


async def test_start_is_answered_like_refuse(monkeypatch):
    use_profiles(monkeypatch, dataclasses.replace(SECOND, self_start=True))
    opened = _rows(monkeypatch, {})
    assert await profile_access("u-1", host_profile="second") == "start"
    with pytest.raises(HostProfileAccessRefusedError):
        await require_profile_access("u-1", host_profile="second")
    with pytest.raises(HostProfileAccessRefusedError):
        await decide_session_grant("u-1", host_profile="second")
    assert await request_profile_access({"user_id": "u-1"}, host_profile="second") == "start"
    assert len(opened) == 4


# --- the active identity of a session ----------------------------------------------


@pytest.mark.parametrize(
    ("identity", "account_id"),
    [
        ({"user_id": "u-1", "sub": "s-1"}, "u-1"),
        ({"sub": "s-1"}, "s-1"),
        ({"user_id": "", "sub": "s-1"}, "s-1"),
        ({"user_id": None, "sub": None}, None),
        ({"user_id": 7}, None),
        ({"email": "a@example.org"}, None),
        ({}, None),
        (None, None),
    ],
)
def test_the_account_id_of_an_identity(identity, account_id):
    assert session_account_id(identity) == account_id


@pytest.mark.parametrize("outcome", OUTCOMES)
async def test_the_request_decision_is_for_the_active_identity(monkeypatch, outcome):
    recorder = use_access(monkeypatch, {("u-1", "second"): outcome})
    identity = {"user_id": "u-1", "sub": "s-1"}
    assert await request_profile_access(identity, host_profile="second") == outcome
    assert recorder.calls == [("u-1", "second")]
    assert recorder.sessions == [None]


@pytest.mark.parametrize("identity", WITHOUT_ID)
async def test_an_identity_without_an_account_id_is_never_a_new_account(monkeypatch, identity):
    recorder = use_access(monkeypatch, {(None, "default"): "allow"})
    assert await request_profile_access(identity, host_profile="default") == "refuse"
    assert recorder.calls == [("", "default")]


@pytest.mark.parametrize("profile", ["default", "second"])
@pytest.mark.parametrize("identity", [None, {}, {"user_id": 7}])
async def test_an_identity_without_an_account_id_is_refused_without_a_read(
    monkeypatch, identity, profile
):
    entered = no_access_read(monkeypatch)
    use_profiles(monkeypatch, dataclasses.replace(SECOND, self_signup=True, self_start=True))
    assert await request_profile_access(identity, host_profile=profile) == "refuse"
    assert entered == []


def test_the_exempt_routes():
    assert PROFILE_GATE_EXEMPT == frozenset(
        {("GET", "/api/v1/auth/accounts"), ("POST", "/api/v1/auth/accounts/switch")}
    )
    assert PROFILE_GATE_EXEMPT <= set(ENROLMENT_ROUTES)


# --- no profile configured ---------------------------------------------------------


@pytest.mark.parametrize("account", ["u-1", "", None])
async def test_no_profile_configured_everything_is_allowed_without_a_read(monkeypatch, account):
    entered = no_access_read(monkeypatch)
    with structlog.testing.capture_logs() as logs:
        assert await profile_access(account, host_profile="default") == "allow"
        assert await require_profile_access(account, host_profile="default") is None
        assert await request_profile_access({"user_id": account}, host_profile="default") == "allow"
        if account is not None:
            grant = await decide_session_grant(account, host_profile="default")
            assert grant == SessionGrant(account, "default")
    assert entered == []
    assert logs == []


async def test_no_profile_configured_the_callers_session_is_not_touched():
    class _Untouchable:
        def __getattr__(self, name: str) -> Any:
            raise AssertionError(f"the caller's session is not used: {name}")

    db: Any = _Untouchable()
    assert await profile_access("u-1", host_profile="default", db=db) == "allow"
    await require_profile_access("u-1", host_profile="default", db=db)
    grant = await decide_session_grant("u-1", host_profile="default", db=db)
    assert grant == SessionGrant("u-1", "default")


async def test_another_profile_with_none_configured_is_refused_without_a_read(monkeypatch):
    entered = no_access_read(monkeypatch)
    assert await profile_access("u-1", host_profile="second") == "refuse"
    with pytest.raises(HostProfileAccessRefusedError):
        await decide_session_grant("u-1", host_profile="second")
    assert entered == []


# --- surfaces and entries ----------------------------------------------------------


def test_provider_sign_in_is_offered_on_the_default_profile_only(monkeypatch):
    for profiles in ((), (SECOND, THIRD)):
        use_profiles(monkeypatch, *profiles)
        assert provider_sign_in_offered("default") is True
        assert provider_sign_in_offered("second") is False
        assert provider_sign_in_offered("") is False


async def test_the_default_profile_dependency(monkeypatch):
    use_profiles(monkeypatch)
    await require_default_profile(Request(http_scope(b"second.example.org")))

    use_profiles(monkeypatch, SECOND)
    await require_default_profile(Request(http_scope(b"app.example.org")))
    with pytest.raises(SurfaceSwitchedOffError) as refused:
        await require_default_profile(Request(http_scope(b"second.example.org")))
    error = refused.value
    assert (error.status_code, error.error_code, error.message) == (404, "HTTP-404", "Not Found")


@pytest.mark.parametrize("profiles", [(), (LISTED,)], ids=["empty", "listed"])
async def test_the_additional_profile_dependency_without_an_enabled_profile(monkeypatch, profiles):
    use_profiles(monkeypatch, *profiles)
    nothing_to_read: Any = object()
    with pytest.raises(SurfaceSwitchedOffError) as refused:
        await require_additional_profile(nothing_to_read)
    error = refused.value
    assert (error.status_code, error.error_code, error.message) == (404, "HTTP-404", "Not Found")


# With ``SECOND`` enabled: the host of a request -> whether it is of an additional profile.
HOSTS = [
    (DEFAULT_HOST, False),
    (SECOND_HOST, True),
    (b"www.second.example.org", True),
    (b"third.example.net", False),
]


@pytest.mark.parametrize(("host", "additional"), HOSTS)
async def test_the_additional_profile_dependency(monkeypatch, host, additional):
    use_profiles(monkeypatch, SECOND)
    if additional:
        assert await require_additional_profile(profile_request(host)) is None
        return
    with pytest.raises(SurfaceSwitchedOffError) as refused:
        await require_additional_profile(profile_request(host))
    error = refused.value
    assert (error.status_code, error.error_code, error.message) == (404, "HTTP-404", "Not Found")


@pytest.mark.parametrize("profiles", [(), (LISTED,), (SECOND,)])
@pytest.mark.parametrize("host", [host for host, _additional in HOSTS])
async def test_the_two_dependencies_are_mirrors(monkeypatch, profiles, host):
    use_profiles(monkeypatch, *profiles)
    refused = []
    for dependency in (require_default_profile, require_additional_profile):
        try:
            await dependency(profile_request(host))
        except SurfaceSwitchedOffError:
            refused.append(dependency)
    assert len(refused) == 1


def test_the_dependencies_run_on_the_event_loop():
    """They read settings and the request only, so no request waits for a worker thread."""
    for dependency in (require_default_profile, require_additional_profile):
        assert inspect.iscoroutinefunction(dependency)


def test_the_entry_of_a_profile(monkeypatch):
    use_profiles(monkeypatch)
    assert profile_entry("default") is None
    assert profile_entry("second") is None

    use_profiles(monkeypatch, SECOND, LISTED)
    assert profile_entry("second") is SECOND
    for profile_id in ("default", "listed", "third", ""):
        assert profile_entry(profile_id) is None, profile_id


# --- the test helpers --------------------------------------------------------------


async def test_the_recorder_serves_the_uses_of_the_other_changes(monkeypatch):
    log: list[Any] = []
    recorder = use_access(
        monkeypatch,
        {("u-1", "default"): ["allow", "refuse"], (None, "second"): "allow"},
        log=log,
    )
    answers = [await profile_access("u-1", host_profile="default")]
    log.append(("side effect",))
    answers.append(await profile_access("u-1", host_profile="default"))
    answers.append(await profile_access("u-1", host_profile="default"))
    # One outcome per decision, the last one repeats.
    assert answers == ["allow", "refuse", "refuse"]
    assert await profile_access(None, host_profile="second") == "allow"
    assert await profile_access("u-2", host_profile="default") == "refuse"
    assert recorder.calls == [
        ("u-1", "default"),
        ("u-1", "default"),
        ("u-1", "default"),
        (None, "second"),
        ("u-2", "default"),
    ]
    assert recorder.count("u-1", "default") == 3
    assert recorder.log is log
    assert log[:3] == [
        ("access", "u-1", "default"),
        ("side effect",),
        ("access", "u-1", "default"),
    ]
    assert recorder.sessions == [None] * 5

    everyone = use_access(monkeypatch, default="allow")
    assert await profile_access("u-9", host_profile="second") == "allow"
    assert await profile_access(None, host_profile="default") == "allow"
    assert everyone.log is not log
    assert everyone.log == [("access", "u-9", "second"), ("access", None, "default")]


def test_the_signatures_of_the_helpers():
    assert str(inspect.signature(use_access)).startswith("(monkeypatch, outcomes")
    parameters = inspect.signature(use_access).parameters
    assert list(parameters) == ["monkeypatch", "outcomes", "default", "log"]
    assert parameters["outcomes"].default is None
    assert parameters["default"].default == "refuse"
    assert parameters["log"].default is None
    assert parameters["log"].kind is inspect.Parameter.KEYWORD_ONLY
    assert list(inspect.signature(no_access_read).parameters) == ["monkeypatch"]


# --- the failure reason ------------------------------------------------------------


def test_the_failure_reason_of_a_refusal():
    assert "profile_not_allowed" in FAILURE_REASONS
    assert FAILURE_REASONS[-1] == "other"
    assert len(FAILURE_REASONS) == len(set(FAILURE_REASONS))
    assert "profile_not_allowed" in CLOSED_VALUE_KEYS[SIGN_IN_FAILED_ACTION]["reason"]
