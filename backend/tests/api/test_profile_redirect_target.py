"""Where a completed sign-in or sign-up sends the browser on a host profile (#3400).

On an additional profile the target stays on the origin of the entry's
``base_url``; anything else is that origin's root. The default profile, an
unknown id and a listed entry that is not enabled keep the answers of
``test_redirect_target_pins.py``. No database.
"""
# ruff: noqa: F811 - the fixtures are imported

from __future__ import annotations

import ast
import json
from collections import defaultdict
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from api.routes import auth as auth_routes
from api.routes import email_signup as signup_routes
from tests.api._profile_requests import DEFAULT_HOST, SECOND_HOST, profile_request
from tests.api.test_email_signup_host_profile import (
    OFFERS_SIGN_UP,
    log,  # noqa: F401
    signup,  # noqa: F401
    turnstile,  # noqa: F401 - autouse
)
from tests.api.test_profile_password_sign_in import (
    PASSWORD,
    World,
    second_step,  # noqa: F401
    world,  # noqa: F401
)
from tests.api.test_redirect_target_pins import TARGETS
from tests.auth._host_profiles import LISTED, SECOND, THIRD, use_access, use_profiles

ROUTES = Path(__file__).resolve().parents[2] / "src" / "api" / "routes"
ROOT = "https://second.example.org/"
KEPT_URL = "https://second.example.org/notes"
DASHBOARD = "https://app.example.org/workspace/dashboard"

KEPT = [
    "/",
    "/notes",
    "/notes?tab=1#top",
    "https://second.example.org",
    "https://second.example.org/notes?tab=1",
    "HTTPS://second.example.org/notes",
    "https://second.example.org/notes//x",
    "/%2F%2Fother.example",
    "/..//other.example",
]
REPLACED = [
    None,
    "",
    "notes",
    "?tab=1",
    "#top",
    "./notes",
    "//other.example/x",
    "//",
    "//?tab=1",
    "/\\other.example",
    " /notes",
    "/notes ",
    "/no\ttes",
    "/no\rtes",
    "/no\ntes",
    "/no\x00tes",
    "http://second.example.org/notes",
    "https://Second.Example.Org/notes",
    "https://second.example.org:443/notes",
    "https://second.example.org@other.example/",
    "https://second.example.org.other.example/",
    "https://www.second.example.org/notes",
    "https://second.example.org//x",
    "https://second.example.org//other.example/x",
    "https://second.example.org//",
    "https://app.example.org/workspace/dashboard",
    "https://api.example.org/x",
    "http://localhost:3000/x",
    "http://localhost:8080/x",
    "https://third.example.net/x",
    "javascript:alert(1)",
    "JAVASCRIPT:alert(1)",
    "data:text/html,x",
    "http://[",
    "https://[::1",
]
PROFILE_TARGETS: list[tuple[str | None, str]] = [
    *((value, value) for value in KEPT),
    *((value, ROOT) for value in REPLACED),
]


@pytest.fixture(autouse=True)
def _deployment(monkeypatch) -> None:
    monkeypatch.setenv("FRONTEND_URL", "https://app.example.org")
    monkeypatch.setenv("API_URL", "https://api.example.org")
    use_profiles(monkeypatch, SECOND, THIRD, LISTED)


# --- the function ---


@pytest.mark.parametrize(("return_to", "target"), PROFILE_TARGETS)
def test_the_targets_of_an_additional_profile(return_to: str | None, target: str) -> None:
    assert auth_routes._safe_redirect_url(return_to, host_profile="second") == target


def test_each_profile_has_its_own_origin() -> None:
    root = "https://third.example.net/"
    assert auth_routes._safe_redirect_url(None, host_profile="third") == root
    assert auth_routes._safe_redirect_url(KEPT_URL, host_profile="third") == root
    own = "https://third.example.net/notes"
    assert auth_routes._safe_redirect_url(own, host_profile="third") == own


@pytest.mark.parametrize("host_profile", ["default", "listed", "unknown"])
@pytest.mark.parametrize(("return_to", "target"), TARGETS)
def test_the_default_profile_and_unknown_ids_are_judged_as_before(
    host_profile: str, return_to: str | None, target: str
) -> None:
    answer = auth_routes._safe_redirect_url(return_to, host_profile=host_profile)
    assert answer == auth_routes._safe_redirect_url(return_to) == target


def test_the_frontend_base_is_not_read_on_an_additional_profile(monkeypatch) -> None:
    def _not_read() -> str:
        raise AssertionError("the base URL of the default profile is not read")

    monkeypatch.setattr(auth_routes, "frontend_base_url", _not_read)
    for return_to, target in PROFILE_TARGETS:
        assert auth_routes._safe_redirect_url(return_to, host_profile="second") == target


# --- the callers ---

PROFILE_CALLERS = {
    ("auth.py", "password_login"),
    ("auth.py", "mfa_verify"),
    ("auth.py", "_answer_profile_start"),
    ("profile_start.py", "confirm_start"),
    ("auth.py", "google_callback"),
    ("auth.py", "_answer_google_start"),
    ("auth.py", "_email_in_use_redirect"),
    ("auth.py", "_terms_required_redirect"),
    ("email_signup.py", "complete_email_signup"),
}
# Never reached on an additional profile: they ask without one.
DEFAULT_ONLY_CALLERS = {
    ("auth.py", "github_callback"),
    ("auth.py", "_maybe_link_redirect"),
    ("auth.py", "_offer_link_confirmation"),
    ("auth.py", "_invite_terms_bounce"),
    ("passkeys.py", "authenticate_verify"),
    ("passkeys.py", "second_step_verify"),
    ("provider_link_confirm.py", "complete_provider_link"),
}


def _redirect_calls(file: str) -> Iterator[tuple[tuple[str, str], str | None]]:
    """((file, function), the ``host_profile`` argument) of each call in a route module."""
    tree = ast.parse((ROUTES / file).read_text(encoding="utf-8"))
    for function in tree.body:
        if not isinstance(function, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        for node in ast.walk(function):
            if not isinstance(node, ast.Call):
                continue
            callee = node.func
            name = callee.attr if isinstance(callee, ast.Attribute) else getattr(callee, "id", "")
            if name == "_safe_redirect_url":
                given = [ast.unparse(k.value) for k in node.keywords if k.arg == "host_profile"]
                yield (file, function.name), given[0] if given else None


def test_the_routes_pass_their_profile() -> None:
    """Which other call passes a profile is the table of the session-store ratchet."""
    given: dict[tuple[str, str], set[str | None]] = defaultdict(set)
    for file in sorted({file for file, _ in PROFILE_CALLERS | DEFAULT_ONLY_CALLERS}):
        for caller, argument in _redirect_calls(file):
            given[caller].add(argument)
    assert {caller: given[caller] for caller in PROFILE_CALLERS} == dict.fromkeys(
        PROFILE_CALLERS, {"host_profile"}
    )
    assert {caller: given[caller] for caller in DEFAULT_ONLY_CALLERS} == dict.fromkeys(
        DEFAULT_ONLY_CALLERS, {None}
    )


# --- the answers ---


async def _sign_in(world: World, host: bytes, return_to: str | None) -> str:
    response = await auth_routes.password_login(
        auth_routes.PasswordLoginRequest(login_id=world.user.email, password=PASSWORD),
        profile_request(host),
        return_to=return_to,
    )
    assert response.status_code == 200
    return json.loads(response.body)["redirect_url"]


async def _sign_up(host: bytes, return_to: str | None) -> str:
    response: Any = await signup_routes.complete_email_signup(
        signup_routes.EmailSignupCompleteBody(token="t", new_password="pw", return_to=return_to),
        profile_request(host),
        db=MagicMock(),
    )
    assert response.status_code == 200
    return json.loads(response.body)["redirect_url"]


ANSWERS = [
    (SECOND_HOST, None, ROOT),
    (SECOND_HOST, KEPT_URL, KEPT_URL),
    (DEFAULT_HOST, None, DASHBOARD),
    (DEFAULT_HOST, KEPT_URL, DASHBOARD),
]


@pytest.mark.parametrize(("host", "return_to", "target"), ANSWERS)
async def test_the_answer_of_a_password_sign_in(
    monkeypatch, world, host: bytes, return_to: str | None, target: str
) -> None:
    use_access(monkeypatch, default="allow")
    assert await _sign_in(world, host, return_to) == target


@pytest.mark.parametrize(("host", "return_to", "target"), ANSWERS)
async def test_the_answer_of_a_second_step(
    monkeypatch, second_step, host: bytes, return_to: str | None, target: str
) -> None:
    use_access(monkeypatch, default="allow")
    pending = await second_step.login(host)
    response = await auth_routes.mfa_verify(
        auth_routes.MfaVerifyRequest(
            mfa_session_token=pending.mfa_session_token, totp_code="123456"
        ),
        profile_request(host),
        return_to=return_to,
    )
    assert response.status_code == 200
    assert json.loads(response.body)["redirect_url"] == target


@pytest.mark.parametrize(("host", "return_to", "target"), ANSWERS)
async def test_the_answer_of_a_sign_up(
    monkeypatch, signup, host: bytes, return_to: str | None, target: str
) -> None:
    use_profiles(monkeypatch, OFFERS_SIGN_UP)
    assert await _sign_up(host, return_to) == target
