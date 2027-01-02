"""The provider callbacks on a host profile (#3389).

A callback exists where provider sign-in is offered, finishes only a flow of
its own profile, and decides twice: for the account the identity reaches
before any gate can spend or write, and for the account that owns the identity
directly before the sweep. A holder of the address that is not linked yet is
decided where the link is made or offered.
"""

from __future__ import annotations

import ast
import inspect
import textwrap
from dataclasses import replace
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import fakeredis
import pytest

from api.routes import auth as auth_routes
from auth import oauth_browser
from auth.roles import Role, SignInTarget
from auth.session import SESSION_COOKIE_NAME
from config.settings import get_settings
from tests.api._profile_requests import (
    DEFAULT_HOST,
    SECOND_HOST,
    open_provider_surface,
    profile_request,
    record_rows,
)
from tests.auth._host_profiles import SECOND, use_access, use_google_clients, use_profiles
from tests.oauth_browser_helpers import BOUND_NONCE, bind_browser
from utils.exceptions import ProviderLinkConfirmable, SurfaceSwitchedOffError

SUBS = {"google": "108", "github": "583231"}
OWNER = "u-owner"
VERSION = "2026-09"
PROFILE_KEY = "oauth2_state_profile:st1"
HOSTS = {"default": DEFAULT_HOST, "second": SECOND_HOST}


class Flow:
    """A callback of ``provider`` whose collaborators append to ``log``."""

    def __init__(self, monkeypatch: Any, sink: Any, provider: str) -> None:
        self.mp = monkeypatch
        self.sink = sink
        self.provider = provider
        self.log: list[Any] = []
        self.redis = fakeredis.FakeRedis(decode_responses=True)
        self.target = SignInTarget("account", OWNER)

        self.manager = MagicMock(session_ttl=3600, _redis=self.redis)
        self.manager.create_session.side_effect = self._note("session", "sess-new")
        self.manager.add_account.side_effect = self._note("added", True)
        self.manager.delete_user_sessions.side_effect = self._note("sweep", 0)
        monkeypatch.setattr(auth_routes, "_session_manager", self.manager)

        identity = {"sub": SUBS[provider], "email": "n@example.test", "email_verified": True}
        self.google = MagicMock()
        self.google.get_user_info_web.return_value = identity
        self.exchange = AsyncMock(return_value="at")
        monkeypatch.setattr(auth_routes, "_oauth2_manager", self.google)
        monkeypatch.setattr(auth_routes, "_github_exchange_code", self.exchange)
        monkeypatch.setattr(
            auth_routes,
            "_github_get_user_info",
            AsyncMock(return_value={**identity, "login": "octo"}),
        )
        monkeypatch.setenv("GOOGLE_REDIRECT_URI", "http://localhost:8080/cb")
        monkeypatch.setattr(get_settings(), "terms_version", "")

        self.gate = AsyncMock(side_effect=self._note("gate", None))
        self.ensure_user = AsyncMock(side_effect=self._note("ensure_user", Role.USER))
        roles = SimpleNamespace(
            ensure_user=self.ensure_user, provider_sign_in_target=self._sign_in_target
        )
        monkeypatch.setattr(auth_routes, "get_role_manager", lambda: roles)
        monkeypatch.setattr(auth_routes, "check_signup_access", self.gate)
        monkeypatch.setattr(auth_routes, "_note_provider_sign_in", AsyncMock())
        monkeypatch.setattr(auth_routes, "_account_exists", AsyncMock(return_value=False))
        monkeypatch.setattr(
            auth_routes,
            "_session_owner",
            AsyncMock(return_value=auth_routes.SessionOwner(OWNER, "owner@example.test")),
        )
        for name, entry in (
            ("_terms_refusal", "terms gate"),
            ("_record_terms_acceptance", "terms record"),
        ):
            self._log_calls(name, entry)
        monkeypatch.setattr(auth_routes, "get_db", self._workspace_db)

    def _note(self, entry: str, result: Any) -> Any:
        def call(*_args: Any, **_kwargs: Any) -> Any:
            self.log.append(entry)
            return result

        return call

    def _log_calls(self, name: str, entry: str) -> None:
        real = getattr(auth_routes, name)

        async def call(*args: Any, **kwargs: Any) -> Any:
            self.log.append(entry)
            return await real(*args, **kwargs)

        self.mp.setattr(auth_routes, name, call)

    async def _sign_in_target(self, **identity: Any) -> SignInTarget:
        assert identity == {
            "auth_provider": self.provider,
            "user_id": SUBS[self.provider],
            "email": "n@example.test",
        }
        self.log.append("target")
        return self.target

    async def _workspace_db(self) -> Any:
        self.log.append("workspace")
        raise RuntimeError("no database here")
        yield  # pragma: no cover

    def started(self, profile: str = "second", **keys: str) -> None:
        """The keys a start on ``profile`` leaves, and further ``oauth2_<name>:st1`` ones."""
        self.redis.setex("oauth2_state:st1", 300, "pending")
        if profile != "default":
            self.redis.setex(PROFILE_KEY, 360, profile)
        bind_browser(self.redis, "st1")
        for name, value in keys.items():
            self.redis.setex(f"oauth2_{name}:st1", 300, value)

    async def callback(self, profile: str = "second", **query: Any) -> Any:
        route = (
            auth_routes.google_callback
            if self.provider == "google"
            else auth_routes.github_callback
        )
        cookies = {oauth_browser.cookie_name(): BOUND_NONCE, SESSION_COOKIE_NAME: "sess-1"}
        values = {"code": "c", "state": "st1", "error": None, "error_description": None, **query}
        return await route(profile_request(HOSTS[profile], cookies=cookies, method="GET"), **values)

    def keys(self) -> set[str]:
        return set(self.redis.keys("*"))

    def records(self) -> list[tuple[str, str, str | None, bool]]:
        return record_rows(self.sink.rows)

    def origin(self, error: str, profile: str) -> str:
        """Whose sign-in page shows ``error``.

        The profile's own after Google. GitHub is offered on no additional
        profile: it names one only where it shares a helper with Google.
        """
        own = profile != "default" and (self.provider == "google" or error == "terms_required")
        return SECOND.base_url if own else "http://localhost:3000"

    def refused_with(self, response: Any, error: str, profile: str = "second") -> None:
        """``response`` is the answer ``error`` on the sign-in page and nothing more."""
        assert response.status_code == 303
        assert response.headers["location"] == (
            f"{self.origin(error, profile)}/login?error={error}&provider={self.provider}"
        )
        assert SESSION_COOKIE_NAME not in response.headers.get("set-cookie", "")
        for effect in ("sweep", "session", "added", "workspace"):
            assert effect not in self.log


@pytest.fixture(params=["google", "github"])
def flow(request, monkeypatch, sign_in_sink) -> Flow:
    use_profiles(monkeypatch, SECOND)
    open_provider_surface(monkeypatch)
    return Flow(monkeypatch, sign_in_sink, request.param)


# --- where and which flow ------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("query", [{}, {"error": "access_denied", "code": None}])
async def test_a_callback_is_a_404_where_the_surface_is_not_offered(
    monkeypatch, flow, query
) -> None:
    monkeypatch.setattr(
        "auth.profile_surfaces.provider_sign_in_offered", lambda profile: profile == "default"
    )
    use_google_clients(monkeypatch)
    access = use_access(monkeypatch)
    flow.started()
    before = flow.keys()

    with pytest.raises(SurfaceSwitchedOffError):
        await flow.callback(**query)

    assert flow.keys() == before
    assert "oauth2_state:st1" in before
    assert flow.records() == []
    assert flow.log == [] and access.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(("started", "finished"), [("second", "default"), ("default", "second")])
async def test_a_state_of_another_profile_is_an_expired_state(
    monkeypatch, flow, started, finished
) -> None:
    access = use_access(monkeypatch, default="allow")
    flow.started(started, accepted_terms=VERSION, add_to_session="sess-1", return_to="/x")
    before = flow.keys()

    response = await flow.callback(finished)

    flow.refused_with(response, "oauth_expired", finished)
    assert flow.keys() == before
    assert flow.log == [] and access.calls == []
    flow.google.exchange_code_web.assert_not_called()
    flow.exchange.assert_not_awaited()

    # The same state is still good where it was started.
    await flow.callback(started)
    assert "ensure_user" in flow.log
    assert "oauth2_state:st1" not in flow.keys()


# --- the early decision ----------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("profile", ["default", "second"])
async def test_the_owner_of_a_link_row_is_decided_before_the_gates(
    monkeypatch, flow, profile
) -> None:
    access = use_access(monkeypatch, default="allow", log=flow.log)
    flow.started(profile)

    response = await flow.callback(profile)

    assert response.status_code == 303
    assert f"{SESSION_COOKIE_NAME}=sess-new" in response.headers["set-cookie"]
    decision = ("access", OWNER, profile)
    assert flow.log == [
        "target",
        decision,
        "terms gate",
        "gate",
        "ensure_user",
        "terms record",
        decision,
        "sweep",
        "sweep",
        "session",
        *(["workspace"] if profile == "default" or flow.provider == "google" else []),
    ]
    assert access.sessions == [None, None]


@pytest.mark.asyncio
async def test_a_refused_owner_reaches_no_gate(monkeypatch, flow) -> None:
    access = use_access(monkeypatch, default="refuse", log=flow.log)
    flow.started(return_to="/x", add_to_session="sess-1")

    response = await flow.callback()

    flow.refused_with(response, "profile_not_allowed")
    assert flow.log == ["target", ("access", OWNER, "second")]
    assert access.calls == [(OWNER, "second")]
    # The profile of the flow is left to expire; it belongs to a state that is gone.
    assert flow.keys() == {PROFILE_KEY}
    assert flow.records() == [("sign_in_failed", flow.provider, "profile_not_allowed", False)]


@pytest.mark.asyncio
async def test_a_new_account_is_decided_as_no_account(monkeypatch, flow) -> None:
    access = use_access(monkeypatch, default="refuse")
    flow.target = SignInTarget("new")
    flow.started()

    response = await flow.callback()

    flow.refused_with(response, "profile_not_allowed")
    assert access.calls == [(None, "second")]
    flow.gate.assert_not_awaited()
    flow.ensure_user.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_holder_is_not_decided_before_ensure_user(monkeypatch, flow) -> None:
    access = use_access(monkeypatch, default="allow", log=flow.log)
    flow.target = SignInTarget("holder")
    flow.started()

    await flow.callback()

    assert flow.log[:4] == ["target", "terms gate", "gate", "ensure_user"]
    assert access.calls == [(OWNER, "second")]
    assert flow.ensure_user.await_args.kwargs["host_profile"] == "second"


# --- the confirmation by mail ------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["allow", "refuse", "unavailable", "start"])
async def test_a_link_candidate_gets_no_mail_on_a_profile(monkeypatch, flow, outcome) -> None:
    access = use_access(monkeypatch, {("email:abc", "second"): outcome})
    spawn = MagicMock()
    monkeypatch.setattr(auth_routes, "spawn_link_offer", spawn)
    flow.target = SignInTarget("holder")
    flow.ensure_user.side_effect = ProviderLinkConfirmable(
        account_user_id="email:abc", account_stamp="stamp-1"
    )
    flow.started()

    response = await flow.callback()

    plain = auth_routes._email_in_use_redirect(host_profile="second")
    assert response.raw_headers == plain.raw_headers
    assert (response.status_code, response.body) == (303, plain.body)
    # The page and the route of the mailed link belong to the default host.
    assert access.calls == []
    assert flow.records() == [("sign_in_failed", flow.provider, "email_in_use", False)]
    spawn.assert_not_called()


# --- the late decision ---------------------------------------------------------------------------


@pytest.mark.parametrize("provider", ["google", "github"])
def test_the_late_decision_precedes_the_sweep(provider) -> None:
    """In the source, for every branch (the order of one run is asserted above)."""
    source = textwrap.dedent(inspect.getsource(getattr(auth_routes, f"{provider}_callback")))
    lines: dict[str, list[int]] = {}
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Call):
            name = getattr(node.func, "attr", getattr(node.func, "id", ""))
            lines.setdefault(name, []).append(node.lineno)

    (decision,) = lines["decide_session_grant"]
    assert max(lines["_take_add_account_intent"]) < decision
    assert decision < min(lines["delete_user_sessions"])
    assert max(lines["delete_user_sessions"]) < min(lines["add_account"] + lines["create_session"])


@pytest.mark.asyncio
async def test_a_late_refusal_sweeps_nothing_and_opens_no_session(monkeypatch, flow) -> None:
    access = use_access(monkeypatch, {(OWNER, "second"): ["allow", "refuse"]}, log=flow.log)
    flow.started(return_to="/x")

    response = await flow.callback()

    flow.refused_with(response, "profile_not_allowed")
    # What the sign-in wrote before the refusal stays: nothing undoes it.
    assert flow.log == [
        "target",
        ("access", OWNER, "second"),
        "terms gate",
        "gate",
        "ensure_user",
        "terms record",
        ("access", OWNER, "second"),
    ]
    assert access.count(OWNER, "second") == 2
    assert flow.keys() == {PROFILE_KEY}
    assert flow.records() == [("sign_in_failed", flow.provider, "profile_not_allowed", False)]


@pytest.mark.asyncio
async def test_an_account_that_appeared_during_creation_is_refused_late(monkeypatch, flow) -> None:
    access = use_access(monkeypatch, {(None, "second"): "allow", (OWNER, "second"): "refuse"})
    flow.target = SignInTarget("new")
    flow.started()

    response = await flow.callback()

    flow.refused_with(response, "profile_not_allowed")
    assert access.calls == [(None, "second"), (OWNER, "second")]
    flow.ensure_user.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("outcomes", [["unavailable"], ["allow", "unavailable"]])
async def test_an_unavailable_decision_ends_on_oauth_failed(monkeypatch, flow, outcomes) -> None:
    access = use_access(monkeypatch, {(OWNER, "second"): outcomes})
    flow.started()

    response = await flow.callback()

    flow.refused_with(response, "oauth_failed")
    assert len(access.calls) == len(outcomes)
    assert flow.records() == [("sign_in_failed", flow.provider, "oauth_failed", False)]


# --- what follows the profile ----------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("profile", ["default", "second"])
async def test_the_sweeps_and_the_workspace_follow_the_profile(monkeypatch, flow, profile) -> None:
    use_access(monkeypatch, default="allow")
    flow.started(profile)

    await flow.callback(profile)

    sweeps = flow.manager.delete_user_sessions.call_args_list
    assert [(call.args, call.kwargs) for call in sweeps] == [
        ((account,), {"exclude_session_id": None, "host_profile": profile})
        for account in (OWNER, SUBS[flow.provider])
    ]
    assert flow.manager.create_session.call_args.kwargs["host_profile"] == profile
    assert flow.log.count("workspace") == (
        1 if profile == "default" or flow.provider == "google" else 0
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("held", ["sess-1", "another-session"])
async def test_an_add_account_intent_off_the_default_profile_is_refused(
    monkeypatch, flow, held
) -> None:
    access = use_access(monkeypatch, default="allow")
    monkeypatch.setattr(auth_routes, "_session_may_add_account", AsyncMock(return_value=True))
    flow.started(add_to_session=held)

    response = await flow.callback()

    flow.refused_with(response, "oauth_failed")
    assert access.calls == [(OWNER, "second")]


@pytest.mark.asyncio
async def test_an_account_added_on_the_default_profile_is_decided_twice(monkeypatch, flow) -> None:
    access = use_access(monkeypatch, default="allow", log=flow.log)
    monkeypatch.setattr(auth_routes, "_session_may_add_account", AsyncMock(return_value=True))
    flow.started("default", add_to_session="sess-1")

    await flow.callback("default")

    assert access.calls == [(OWNER, "default")] * 2
    assert flow.manager.add_account.call_args.kwargs["expected_profile"] == "default"
    assert "added" in flow.log and "session" not in flow.log


# --- the terms of a profile ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("asked", "accepted", "passes"),
    [
        (VERSION, None, False),
        (VERSION, "2025-01", False),
        (VERSION, VERSION, True),
        ("", None, True),
        ("", VERSION, True),
    ],
)
async def test_the_terms_gate_asks_for_the_profiles_version(
    monkeypatch, flow, asked, accepted, passes
) -> None:
    use_profiles(monkeypatch, replace(SECOND, terms_version=asked))
    # The default profile's version is another one and is not asked for.
    monkeypatch.setattr(get_settings(), "terms_version", "2026-01")
    use_access(monkeypatch, default="allow")
    known = AsyncMock(return_value=False)
    monkeypatch.setattr(auth_routes, "_identity_exists", known)
    flow.target = SignInTarget("new")
    flow.started(**({"accepted_terms": accepted} if accepted else {}))

    response = await flow.callback()

    if not passes:
        flow.refused_with(response, "terms_required")
        flow.gate.assert_not_awaited()
        flow.ensure_user.assert_not_awaited()
        return
    flow.ensure_user.assert_awaited_once()
    # Only a version the profile asks for is carried on.
    assert flow.ensure_user.await_args.kwargs["accepted_terms"] == (accepted if asked else None)
    known.assert_not_awaited()


@pytest.mark.asyncio
async def test_no_default_terms_row_for_a_callback_on_another_profile(monkeypatch, flow) -> None:
    use_profiles(monkeypatch, replace(SECOND, terms_version=VERSION))
    monkeypatch.setattr(get_settings(), "terms_version", VERSION)
    use_access(monkeypatch, default="allow")
    service = MagicMock()
    monkeypatch.setattr(auth_routes, "TermsService", service)
    flow.started(accepted_terms=VERSION)

    await flow.callback()

    assert "session" in flow.log
    service.assert_not_called()
