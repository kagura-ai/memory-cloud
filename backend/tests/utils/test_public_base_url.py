"""The one reader of the public base URL (#3355).

``utils.public_base_url.frontend_base_url`` replaces the direct reads of
``FRONTEND_URL``. The move changes no URL: every call-site family is pinned
here with and without a trailing slash in the variable, a change of the
environment is seen by the next call, and no direct read is left under
``backend/src`` outside the helper.
"""

from __future__ import annotations

import ast
import asyncio
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from utils.public_base_url import frontend_base_url

_SRC = Path(__file__).resolve().parents[2] / "src"
_HELPER = _SRC / "utils" / "public_base_url.py"

_PLAIN = "https://app.example.com"
_SLASH = "https://app.example.com/"


# --- the helper --------------------------------------------------------------


def test_default_when_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FRONTEND_URL", raising=False)
    assert frontend_base_url() == "http://localhost:3000"
    assert frontend_base_url(strip_trailing_slash=True) == "http://localhost:3000"


def test_value_is_returned_as_set(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FRONTEND_URL", _SLASH)
    assert frontend_base_url() == _SLASH
    assert frontend_base_url(strip_trailing_slash=True) == _PLAIN


def test_strip_removes_every_trailing_slash_and_nothing_else(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Same result as ``str.rstrip("/")``: no whitespace handling."""
    monkeypatch.setenv("FRONTEND_URL", " https://app.example.com// ")
    assert frontend_base_url(strip_trailing_slash=True) == " https://app.example.com// "
    monkeypatch.setenv("FRONTEND_URL", "https://app.example.com//")
    assert frontend_base_url(strip_trailing_slash=True) == _PLAIN


def test_empty_value_is_not_replaced_by_the_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FRONTEND_URL", "")
    assert frontend_base_url() == ""
    assert frontend_base_url(strip_trailing_slash=True) == ""


def test_strip_flag_is_keyword_only() -> None:
    with pytest.raises(TypeError):
        frontend_base_url(True)  # type: ignore[misc]


def test_a_change_of_the_environment_is_seen_by_the_next_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FRONTEND_URL", "https://one.example.com")
    assert frontend_base_url() == "https://one.example.com"
    monkeypatch.setenv("FRONTEND_URL", "https://two.example.com")
    assert frontend_base_url() == "https://two.example.com"
    monkeypatch.delenv("FRONTEND_URL")
    assert frontend_base_url() == "http://localhost:3000"


# --- call-site families ------------------------------------------------------
#
# Each entry is one function that builds a URL from the variable. ``strips``
# says whether the site drops a trailing slash; the expected values are what
# the site produced before the helper existed.


def _resource_identifier() -> str:
    from auth.mcp_resource import mcp_resource_identifier

    return mcp_resource_identifier()


def _protected_resource_servers() -> str:
    from api.routes.well_known import oauth_protected_resource

    doc = asyncio.run(oauth_protected_resource())
    assert doc["resource"] == _resource_identifier()
    (server,) = doc["authorization_servers"]
    return server


def _openid_issuer() -> str:
    from api.routes.well_known import openid_configuration

    doc = asyncio.run(openid_configuration(MagicMock()))
    assert doc["authorization_endpoint"] == f"{doc['issuer']}/api/v1/oauth/authorize"
    return doc["issuer"]


def _authorization_server_issuer() -> str:
    from api.routes.well_known import oauth_authorization_server

    doc = asyncio.run(oauth_authorization_server(MagicMock()))
    assert doc["authorization_endpoint"] == f"{doc['issuer']}/api/v1/oauth/authorize"
    return doc["issuer"]


def _invitation_link() -> str:
    from services.invitation_service import build_invitation_url

    return build_invitation_url("tok")


def _beta_invite_link() -> str:
    from services.beta_invite_service import build_beta_invite_url

    return build_beta_invite_url("tok")


def _signup_blocked() -> str:
    from services.signup_gate_service import SignupGateService

    return SignupGateService._blocked_response(MagicMock(), provider="google").headers["location"]


def _email_in_use() -> str:
    from api.routes.auth import _email_in_use_redirect

    return _email_in_use_redirect().headers["location"]


def _refresh_expired() -> str:
    from api.routes.auth import _refresh_expired_answer

    return _refresh_expired_answer().headers["location"]


def _refresh_mismatch() -> str:
    from api.routes.auth import _refresh_mismatch_answer

    return _refresh_mismatch_answer(expected_user_id="a", user_id="b").headers["location"]


def _oauth_error() -> str:
    from api.routes.auth import _oauth_error_redirect

    return _oauth_error_redirect("google", "oauth_failed").headers["location"]


def _oauth_cancel() -> str:
    from api.routes.auth import _oauth_cancel_redirect

    return _oauth_cancel_redirect("google", "access_denied", None).headers["location"]


def _terms_required() -> str:
    from api.routes.auth import _terms_required_redirect

    return _terms_required_redirect("google", None).headers["location"]


def _safe_redirect_default() -> str:
    from api.routes.auth import _safe_redirect_url

    return _safe_redirect_url(None)


# (name, build, strips, expected for the plain value, expected for the slash value)
_SITES = [
    (
        "resource_identifier",
        _resource_identifier,
        True,
        f"{_PLAIN}/mcp",
        f"{_PLAIN}/mcp",
    ),
    ("protected_resource", _protected_resource_servers, True, _PLAIN, _PLAIN),
    ("openid_configuration", _openid_issuer, True, _PLAIN, _PLAIN),
    ("authorization_server", _authorization_server_issuer, True, _PLAIN, _PLAIN),
    (
        "invitation_link",
        _invitation_link,
        False,
        f"{_PLAIN}/invite/tok",
        f"{_PLAIN}//invite/tok",
    ),
    (
        "beta_invite_link",
        _beta_invite_link,
        True,
        f"{_PLAIN}/join/tok",
        f"{_PLAIN}/join/tok",
    ),
    (
        "signup_blocked",
        _signup_blocked,
        False,
        f"{_PLAIN}/signup-blocked?provider=google",
        f"{_PLAIN}//signup-blocked?provider=google",
    ),
    (
        "email_in_use",
        _email_in_use,
        False,
        f"{_PLAIN}/login?error=email_in_use&link_hint=true",
        f"{_PLAIN}//login?error=email_in_use&link_hint=true",
    ),
    (
        "refresh_expired",
        _refresh_expired,
        False,
        f"{_PLAIN}/profile?error=refresh_state_expired",
        f"{_PLAIN}//profile?error=refresh_state_expired",
    ),
    (
        "refresh_mismatch",
        _refresh_mismatch,
        False,
        f"{_PLAIN}/profile?error=refresh_user_mismatch",
        f"{_PLAIN}//profile?error=refresh_user_mismatch",
    ),
    (
        "oauth_error",
        _oauth_error,
        True,
        f"{_PLAIN}/login?error=oauth_failed&provider=google",
        f"{_PLAIN}/login?error=oauth_failed&provider=google",
    ),
    (
        "oauth_cancel",
        _oauth_cancel,
        True,
        f"{_PLAIN}/login?cancelled=1&provider=google&reason=access_denied",
        f"{_PLAIN}/login?cancelled=1&provider=google&reason=access_denied",
    ),
    (
        "terms_required",
        _terms_required,
        True,
        f"{_PLAIN}/login?error=terms_required&provider=google",
        f"{_PLAIN}/login?error=terms_required&provider=google",
    ),
    (
        "safe_redirect_default",
        _safe_redirect_default,
        False,
        f"{_PLAIN}/workspace/dashboard",
        f"{_PLAIN}//workspace/dashboard",
    ),
]
_SITE_IDS = [site[0] for site in _SITES]


@pytest.fixture
def _site_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MCP_BASE_PATH", raising=False)
    monkeypatch.setenv("API_URL", "https://api.example.com")


@pytest.mark.usefixtures("_site_env")
@pytest.mark.parametrize(("_name", "build", "strips", "plain", "slash"), _SITES, ids=_SITE_IDS)
def test_site_output_with_and_without_a_trailing_slash(
    monkeypatch: pytest.MonkeyPatch,
    _name: str,
    build,
    strips: bool,
    plain: str,
    slash: str,
) -> None:
    monkeypatch.setenv("FRONTEND_URL", _PLAIN)
    assert build() == plain
    monkeypatch.setenv("FRONTEND_URL", _SLASH)
    assert build() == slash
    # A stripping site gives one URL for both spellings; the others keep the
    # value as it is set.
    assert (plain == slash) is strips


@pytest.mark.usefixtures("_site_env")
@pytest.mark.parametrize(("_name", "build", "strips", "plain", "slash"), _SITES, ids=_SITE_IDS)
def test_site_follows_a_change_of_the_environment(
    monkeypatch: pytest.MonkeyPatch,
    _name: str,
    build,
    strips: bool,
    plain: str,
    slash: str,
) -> None:
    monkeypatch.setenv("FRONTEND_URL", _PLAIN)
    first = build()
    monkeypatch.setenv("FRONTEND_URL", "https://other.example.org")
    second = build()
    assert first == plain
    assert second == plain.replace(_PLAIN, "https://other.example.org")
    assert second != first


@pytest.mark.usefixtures("_site_env")
def test_safe_redirect_allows_the_configured_origin_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The same-origin list is built from the value as it is set."""
    from api.routes.auth import _safe_redirect_url

    monkeypatch.setenv("FRONTEND_URL", _SLASH)
    assert _safe_redirect_url(f"{_PLAIN}/profile") == f"{_PLAIN}/profile"
    assert _safe_redirect_url("https://elsewhere.example.org/profile") == (
        f"{_SLASH}/workspace/dashboard"
    )


# --- no direct read is left --------------------------------------------------


def _is_environ(node: ast.expr) -> bool:
    return (isinstance(node, ast.Attribute) and node.attr == "environ") or (
        isinstance(node, ast.Name) and node.id == "environ"
    )


def _names_the_variable(node: ast.expr | None) -> bool:
    return isinstance(node, ast.Constant) and node.value == "FRONTEND_URL"


def _direct_reads(tree: ast.AST) -> list[int]:
    """Lines that read ``FRONTEND_URL`` from the process environment."""
    lines: list[int] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
            first = node.args[0] if node.args else None
            if name == "getenv" and _names_the_variable(first):
                lines.append(node.lineno)
            elif (
                name in {"get", "pop", "setdefault"}
                and isinstance(func, ast.Attribute)
                and _is_environ(func.value)
                and _names_the_variable(first)
            ):
                lines.append(node.lineno)
        elif (
            isinstance(node, ast.Subscript)
            and _is_environ(node.value)
            and _names_the_variable(node.slice)
        ):
            lines.append(node.lineno)
    return lines


def test_the_scan_recognises_each_form_of_a_direct_read() -> None:
    sample = (
        "import os\n"
        "from os import environ, getenv\n"
        "a = os.getenv('FRONTEND_URL', 'x')\n"
        "b = getenv('FRONTEND_URL')\n"
        "c = os.environ.get('FRONTEND_URL')\n"
        "d = os.environ['FRONTEND_URL']\n"
        "e = environ['FRONTEND_URL']\n"
        "f = os.getenv('API_URL')\n"
        "g = 'os.getenv(\"FRONTEND_URL\")'\n"
    )
    assert _direct_reads(ast.parse(sample)) == [3, 4, 5, 6, 7]


def test_no_direct_read_of_the_variable_outside_the_helper() -> None:
    assert _HELPER.is_file()
    found: list[str] = []
    for path in sorted(_SRC.rglob("*.py")):
        if path == _HELPER:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        found.extend(f"{path.relative_to(_SRC)}:{line}" for line in _direct_reads(tree))
    assert found == []


def test_the_helper_reads_the_variable_once_and_imports_only_os() -> None:
    tree = ast.parse(_HELPER.read_text(encoding="utf-8"))
    assert len(_direct_reads(tree)) == 1
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add(node.module or "")
    assert imported == {"__future__", "os"}


# --- every call site, by function --------------------------------------------
#
# The sites the URL pins above do not call directly (they need a session, a
# database or a request) are pinned here by shape: which function calls the
# helper, and whether it drops a trailing slash. A site that gains or loses
# the flag changes a URL for a value that ends in ``/``.

_CALL_SITES = {
    ("auth/mcp_resource.py", "mcp_resource_identifier"): True,
    ("auth/mcp_resource.py", "surface_resource_identifier"): True,
    ("auth/oauth_profile.py", "oauth_profile"): True,
    ("services/invitation_service.py", "build_invitation_url"): False,
    ("services/beta_invite_service.py", "build_beta_invite_url"): True,
    ("services/signup_gate_service.py", "_blocked_response"): False,
    ("api/routes/well_known.py", "oauth_protected_resource"): True,
    ("api/routes/well_known.py", "openid_configuration"): True,
    ("api/routes/well_known.py", "oauth_authorization_server"): True,
    ("api/routes/oauth.py", "oauth_authorize_get"): False,
    ("api/routes/auth.py", "_check_registration_allowed._run"): False,
    ("api/routes/auth.py", "_email_in_use_redirect"): False,
    ("api/routes/auth.py", "_refresh_expired_answer"): False,
    ("api/routes/auth.py", "_refresh_mismatch_answer"): False,
    ("api/routes/auth.py", "_maybe_refresh_redirect"): False,
    ("api/routes/auth.py", "_maybe_link_redirect"): False,
    ("api/routes/auth.py", "_oauth_error_redirect"): True,
    ("api/routes/auth.py", "_oauth_cancel_redirect"): True,
    ("api/routes/auth.py", "_invite_terms_bounce"): True,
    ("api/routes/auth.py", "_terms_required_redirect"): True,
    ("api/routes/auth.py", "_safe_redirect_url"): False,
}


def _helper_calls(tree: ast.AST) -> list[tuple[str, bool]]:
    """``(enclosing function, strips)`` of every call of the helper in ``tree``.

    A nested function is named ``outer.inner``.
    """
    calls: list[tuple[str, bool]] = []

    def visit(node: ast.AST, function: str) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            function = f"{function}.{node.name}" if function else node.name
        if isinstance(node, ast.Call):
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
            if name == "frontend_base_url":
                assert not node.args, "the flag is keyword-only"
                flags = {kw.arg: kw.value for kw in node.keywords}
                assert set(flags) <= {"strip_trailing_slash"}
                value = flags.get("strip_trailing_slash")
                # A literal only: a computed flag would hide the site's choice.
                assert value is None or isinstance(value, ast.Constant)
                calls.append((function, value is not None and value.value is True))
        for child in ast.iter_child_nodes(node):
            visit(child, function)

    visit(tree, "")
    return calls


def test_the_call_sites_and_their_slash_handling_are_the_known_ones() -> None:
    found: dict[tuple[str, str], bool] = {}
    for path in sorted(_SRC.rglob("*.py")):
        if path == _HELPER:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for function, strips in _helper_calls(tree):
            key = (path.relative_to(_SRC).as_posix(), function)
            assert key not in found, f"two calls in {key}"
            found[key] = strips
    assert found == _CALL_SITES
    assert len(found) == 21
    assert sum(found.values()) == 11


def test_no_call_site_strips_the_value_again() -> None:
    """The flag is the one place a trailing slash is dropped at these sites."""
    offenders: list[str] = []
    for path in sorted(_SRC.rglob("*.py")):
        if path == _HELPER:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Call)
                and getattr(node.func.value.func, "id", "") == "frontend_base_url"
            ):
                offenders.append(f"{path.relative_to(_SRC)}:{node.lineno}")
    assert offenders == []
