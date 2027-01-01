"""The audience verdict of a route (#3375, #3379).

``auth.audience_policy.verdict`` is one table over route family, kind of host
profile and class of the stored audience. ``TABLE`` below is that table,
written out; it is the specification and is not derived from the module.

The rows of the default profile are what the two routes answered before they
asked the policy. They are pinned by literal tables that do not go through it
(``MCP_ACCEPTED_TODAY`` and the status codes), against the real
``authenticate_mcp_request`` (only the token lookups are stubbed) and the real
REST dependency over a session double. On an additional profile only its own
MCP resource is accepted, on the MCP endpoint (#3420).

The last class pins the two calls of ``verdict`` under ``src`` and that both
routes follow it. Its tests reach an additional profile by replacing the
resolver's reader; the settings enable none.
"""

from __future__ import annotations

import ast
import itertools
from collections.abc import Callable
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

import mcp_server.auth as mcp_auth
from auth import audience_policy, mcp_resource, oauth_usage_observation
from auth.api_keys import APIKeyManager, VerifiedKey
from auth.audience_policy import (
    ACCEPT,
    AUDIENCE_CLASSES,
    PROFILE_KINDS,
    REFUSE,
    ROUTES,
    profile_kind,
    verdict,
)
from auth.host_profile import record_profile_id
from auth.mcp_resource import SURFACE_RESOURCE_PATH, audience_class
from config.host_profiles import DEFAULT_PROFILE_ID
from mcp_server.auth import OAuthGrant, authenticate_mcp_request, get_mcp_oauth_scopes
from tests.auth._host_profiles import SECOND, use_profiles
from tests.auth.test_oauth_usage_rest_hook import _BEARER, _app, _install, _SpyDb, _token
from utils.exceptions import InvalidTokenError

ORIGIN = "https://memory.example.com"
MCP = f"{ORIGIN}/mcp"
SURFACE = f"{ORIGIN}{SURFACE_RESOURCE_PATH}"

_BACKEND_SRC = Path(__file__).resolve().parents[2] / "src"


@pytest.fixture(autouse=True)
def _origin(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FRONTEND_URL", ORIGIN)
    monkeypatch.delenv("MCP_BASE_PATH", raising=False)


# (route, profile, audience, verdict). Rows 1 to 8: the default profile. Rows 9 to
# 16: an additional one. Rows 17 to 24: the two classes that exist only beside a
# configured host profile (#3408); one row accepts one of them (#3420).
TABLE: list[tuple[str, str, str, str]] = [
    ("rest", "default", "none", ACCEPT),
    ("rest", "default", "mcp", ACCEPT),
    ("rest", "default", "surface", ACCEPT),
    ("rest", "default", "other", ACCEPT),
    ("mcp", "default", "none", ACCEPT),
    ("mcp", "default", "mcp", ACCEPT),
    ("mcp", "default", "surface", ACCEPT),
    ("mcp", "default", "other", REFUSE),
    ("rest", "additional", "none", REFUSE),
    ("rest", "additional", "mcp", REFUSE),
    ("rest", "additional", "surface", REFUSE),
    ("rest", "additional", "other", REFUSE),
    ("mcp", "additional", "none", REFUSE),
    ("mcp", "additional", "mcp", REFUSE),
    ("mcp", "additional", "surface", REFUSE),
    ("mcp", "additional", "other", REFUSE),
    ("rest", "default", "profile_mcp", REFUSE),
    ("rest", "default", "other_profile", REFUSE),
    ("mcp", "default", "profile_mcp", REFUSE),
    ("mcp", "default", "other_profile", REFUSE),
    ("rest", "additional", "profile_mcp", REFUSE),
    ("rest", "additional", "other_profile", REFUSE),
    ("mcp", "additional", "profile_mcp", ACCEPT),
    ("mcp", "additional", "other_profile", REFUSE),
]

# Stored audiences: the accepted and the refused values of
# ``tests/mcp_server/test_transport_oauth.py``, and three more.
STORED: list[str | None] = [
    None,
    "",
    f"{ORIGIN}/mcp",
    f"{ORIGIN}/mcp/",
    f"{ORIGIN}/mcp/w/0b7f2c1e-4d3a-4e5f-9a8b-1c2d3e4f5a6b",
    f"{ORIGIN}/mcp?profile=core",
    "https://memory.example.com:443/mcp",
    "https://Memory.Example.COM/mcp",
    SURFACE,
    f"https://memory.example.com:443{SURFACE_RESOURCE_PATH}",
    f"https://Memory.Example.COM{SURFACE_RESOURCE_PATH}",
    "https://other.example.com/mcp",
    f"{ORIGIN}/api/v1",
    f"{ORIGIN}/mcpx",
    f"{ORIGIN}/mcp/../api",
    "http://memory.example.com/mcp",
    "https://memory.example.com:8443/mcp",
    "https://user@memory.example.com/mcp",
    f"{SURFACE}?profile=core",
    f"{SURFACE}#fragment",
    f"{SURFACE}/",
    f"{SURFACE}/w/0b7f2c1e-4d3a-4e5f-9a8b-1c2d3e4f5a6b",
    f"{SURFACE}x",
    f"{ORIGIN}/resource",
    f"https://other.example.com{SURFACE_RESOURCE_PATH}",
    f"http://memory.example.com{SURFACE_RESOURCE_PATH}",
    f"https://memory.example.com:8443{SURFACE_RESOURCE_PATH}",
    f"https://user@memory.example.com{SURFACE_RESOURCE_PATH}",
    f" {SURFACE}",
    " ",
    "not a url",
    ORIGIN,
]

# What the MCP endpoint accepts of ``STORED`` today, written out: the accepted
# values of ``tests/mcp_server/test_transport_oauth.py``. It refuses the rest.
MCP_ACCEPTED_TODAY: list[str | None] = [
    None,
    "",
    f"{ORIGIN}/mcp",
    f"{ORIGIN}/mcp/",
    f"{ORIGIN}/mcp/w/0b7f2c1e-4d3a-4e5f-9a8b-1c2d3e4f5a6b",
    f"{ORIGIN}/mcp?profile=core",
    "https://memory.example.com:443/mcp",
    "https://Memory.Example.COM/mcp",
    SURFACE,
    f"https://memory.example.com:443{SURFACE_RESOURCE_PATH}",
    f"https://Memory.Example.COM{SURFACE_RESOURCE_PATH}",
]

# One stored audience or more of every class, for the REST API.
REST_STORED: list[str | None] = [
    None,
    "",
    MCP,
    f"{MCP}/w/3f1c?profile=core",
    SURFACE,
    f"{SURFACE}/",
    "https://other.example/api",
]


class TestTheTable:
    def test_the_values_of_each_argument(self) -> None:
        assert ROUTES == ("rest", "mcp")
        assert PROFILE_KINDS == ("default", "additional")
        assert AUDIENCE_CLASSES == (
            "none",
            "mcp",
            "surface",
            "other",
            "profile_mcp",
            "other_profile",
        )
        assert (ACCEPT, REFUSE) == ("accept", "refuse")

    def test_the_values_are_the_ones_the_code_already_uses(self) -> None:
        assert ROUTES == oauth_usage_observation.ROUTE_FAMILIES
        assert mcp_resource.AUDIENCE_CLASSES == ("none", "mcp", "surface", "other")
        assert (
            AUDIENCE_CLASSES
            == mcp_resource.AUDIENCE_CLASSES + mcp_resource.PROFILE_AUDIENCE_CLASSES
        )
        assert PROFILE_KINDS[0] == DEFAULT_PROFILE_ID

    def test_the_table_has_every_combination_once(self) -> None:
        rows = [row[:3] for row in TABLE]
        assert len(rows) == len(set(rows)) == 24
        assert set(rows) == set(itertools.product(ROUTES, PROFILE_KINDS, AUDIENCE_CLASSES))

    @pytest.mark.parametrize(("route", "profile", "audience", "expected"), TABLE)
    def test_verdict(self, route: str, profile: str, audience: str, expected: str) -> None:
        assert verdict(route, profile, audience) == expected

    def test_the_rest_api_of_an_additional_profile_accepts_nothing(self) -> None:
        for audience in AUDIENCE_CLASSES:
            assert verdict("rest", "additional", audience) == REFUSE

    def test_the_mcp_endpoint_of_an_additional_profile_accepts_its_own_resource(self) -> None:
        accepted = [a for a in AUDIENCE_CLASSES if verdict("mcp", "additional", a) == ACCEPT]
        assert accepted == ["profile_mcp"]

    @pytest.mark.parametrize(
        ("profile_id", "kind"),
        [
            ("default", "default"),
            ("second", "additional"),
            ("", "additional"),
            ("Default", "additional"),
            ("default ", "additional"),
            (None, "additional"),
            (7, "additional"),
        ],
    )
    def test_profile_kind(self, profile_id: object, kind: str) -> None:
        assert profile_kind(profile_id) == kind
        assert kind in PROFILE_KINDS
        assert profile_kind(DEFAULT_PROFILE_ID) == "default"

    @pytest.mark.parametrize(
        ("stored", "kind"),
        [(None, "default"), ("default", "default"), ("second", "additional"), (7, "additional")],
    )
    def test_a_stored_value_goes_through_record_profile_id(self, stored: object, kind: str) -> None:
        """A record without a profile is one of the default profile."""
        assert profile_kind(record_profile_id(stored)) == kind

    @pytest.mark.parametrize(
        ("arguments", "name"),
        [
            (("oidc", "default", "none"), "route"),
            (("MCP", "default", "none"), "route"),
            ((None, "default", "none"), "route"),
            (("mcp", "second", "none"), "profile"),
            (("mcp", "", "none"), "profile"),
            (("mcp", None, "none"), "profile"),
            (("mcp", "default", None), "audience"),
            (("mcp", "default", ""), "audience"),
            (("mcp", "default", "Other"), "audience"),
            (("mcp", "default", f"{ORIGIN}/mcp"), "audience"),
            (("mcp", "default", True), "audience"),
            (("mcp", "default", ["none"]), "audience"),
        ],
    )
    def test_a_value_outside_the_table_is_an_error(self, arguments: tuple, name: str) -> None:
        with pytest.raises(ValueError) as caught:
            verdict(*arguments)
        message = str(caught.value)
        assert message.startswith(f"{name} must be one of: ")
        # The message never repeats what was passed (a stored audience could be passed by mistake).
        for given in ("oidc", "MCP", "second", "Other", "example.com"):
            assert given not in message


async def _mcp_bearer_check(
    monkeypatch: pytest.MonkeyPatch, resource: str | None, *, host_profile: str | None = None
) -> str:
    """What the MCP endpoint does with an active token of this audience.

    ``host_profile`` is handed on only when given; the default is the endpoint's.
    """

    async def _unreachable(token: str) -> None:
        raise AssertionError("an OAuth token was looked up as an API key")

    async def _grant(token: str, *, host_profile: str) -> OAuthGrant:
        return OAuthGrant("user-1", "memory:read", resource)

    monkeypatch.setattr(mcp_auth, "_verify_api_key", _unreachable)
    monkeypatch.setattr(mcp_auth, "_verify_oauth2_token", _grant)
    try:
        if host_profile is None:
            answer = await authenticate_mcp_request("Bearer tok")
        else:
            answer = await authenticate_mcp_request("Bearer tok", host_profile=host_profile)
    except InvalidTokenError as refused:
        assert "different resource" in str(refused)
        return REFUSE
    assert answer == ("user-1", None, None)
    return ACCEPT


class TestTheDefaultProfileIsTodaysMcpCheck:
    def test_the_stored_values_cover_every_class(self) -> None:
        assert {audience_class(value) for value in STORED} == set(mcp_resource.AUDIENCE_CLASSES)
        assert len(MCP_ACCEPTED_TODAY) == 11
        assert set(MCP_ACCEPTED_TODAY) < set(STORED)

    @pytest.mark.parametrize("resource", STORED, ids=repr)
    async def test_same_result_as_the_mcp_endpoint(
        self, monkeypatch: pytest.MonkeyPatch, resource: str | None
    ) -> None:
        expected = ACCEPT if resource in MCP_ACCEPTED_TODAY else REFUSE
        today = await _mcp_bearer_check(monkeypatch, resource)
        assert today == expected
        assert verdict("mcp", "default", audience_class(resource)) == expected

    @pytest.mark.parametrize(
        ("resource", "expected"),
        [
            (None, ACCEPT),
            (MCP, ACCEPT),
            (SURFACE, ACCEPT),
            (f"{SURFACE}/", ACCEPT),
            (f"{ORIGIN}/api/v1", ACCEPT),
            ("https://other.example.com/mcp", REFUSE),
        ],
        ids=repr,
    )
    async def test_same_result_when_the_endpoint_is_at_the_root(
        self, monkeypatch: pytest.MonkeyPatch, resource: str | None, expected: str
    ) -> None:
        """``MCP_BASE_PATH=/``: no surface class; every path of the origin is the MCP resource."""
        monkeypatch.setenv("MCP_BASE_PATH", "/")
        today = await _mcp_bearer_check(monkeypatch, resource)
        assert today == expected
        assert verdict("mcp", "default", audience_class(resource)) == expected


class TestTheDefaultProfileIsTodaysRestApi:
    def test_the_stored_values_cover_every_class(self) -> None:
        assert {audience_class(value) for value in REST_STORED} == set(
            mcp_resource.AUDIENCE_CLASSES
        )

    @pytest.mark.parametrize("resource", REST_STORED, ids=repr)
    def test_the_rest_api_accepts_every_class(self, resource: str | None) -> None:
        client = TestClient(_app(_SpyDb(_token(resource=resource))), raise_server_exceptions=False)
        response = client.get("/_t/read", headers={"Authorization": "Bearer opaque-oauth-token"})
        assert response.status_code == 200
        assert verdict("rest", "default", audience_class(resource)) == ACCEPT


class TestNothingElseIsRead:
    def test_the_verdicts_do_not_follow_the_environment(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        before = [verdict(*row[:3]) for row in TABLE]
        monkeypatch.setenv("FRONTEND_URL", "https://elsewhere.example.org")
        monkeypatch.setenv("MCP_BASE_PATH", "/")
        monkeypatch.setenv("HOST_PROFILES", "not json")
        assert [verdict(*row[:3]) for row in TABLE] == before

    def test_the_module_imports_nothing_but_annotations(self) -> None:
        tree = ast.parse(Path(audience_policy.__file__).read_text(encoding="utf-8"))
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                imported.add(node.module or "")
        assert imported == {"__future__"}


# ---------------------------------------------------------------------------
# The two callers (#3379)
# ---------------------------------------------------------------------------

_NOT_THE_FORM = "not the pinned form"


def _is_call_of(node: ast.expr, *names: str) -> bool:
    """Whether ``node`` calls ``a.b`` (two names) or ``a`` (one)."""
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    if len(names) == 1:
        return isinstance(func, ast.Name) and func.id == names[0]
    return (
        isinstance(func, ast.Attribute)
        and func.attr == names[1]
        and isinstance(func.value, ast.Name)
        and func.value.id == names[0]
    )


def _verdict_form(call: ast.Call) -> str:
    """The route literal of a ``verdict`` call in the pinned form.

    The form is ``audience_policy.verdict("<route>",
    audience_policy.profile_kind(host_profile),
    request_audience_class(<stored value>, host_profile))``.
    """
    if len(call.args) != 3 or call.keywords:
        return _NOT_THE_FORM
    route, kind, audience = call.args
    if (
        isinstance(route, ast.Constant)
        and isinstance(route.value, str)
        and isinstance(kind, ast.Call)
        and _is_call_of(kind, "audience_policy", "profile_kind")
        and len(kind.args) == 1
        and not kind.keywords
        and isinstance(kind.args[0], ast.Name)
        and kind.args[0].id == "host_profile"
        and isinstance(audience, ast.Call)
        and _is_call_of(audience, "request_audience_class")
        and len(audience.args) == 2
        and not audience.keywords
        and isinstance(audience.args[1], ast.Name)
        and audience.args[1].id == "host_profile"
    ):
        return route.value
    return _NOT_THE_FORM


def _verdict_calls(tree: ast.AST, rel: str) -> list[tuple[str, str, str]]:
    """``(file, function, route or _NOT_THE_FORM)`` per call of the verdict."""
    found: list[tuple[str, str, str]] = []

    def visit(node: ast.AST, scope: list[str]) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                visit(child, [*scope, child.name])
                continue
            if isinstance(child, ast.Call) and _is_call_of(child, "audience_policy", "verdict"):
                found.append((rel, ".".join(scope), _verdict_form(child)))
            visit(child, scope)

    visit(tree, [])
    return found


def _policy_users() -> dict[str, str]:
    """The files under ``src`` that name the policy, with their text."""
    own = Path(audience_policy.__file__).resolve()
    assert own == _BACKEND_SRC / "auth" / "audience_policy.py"
    texts = {
        path.relative_to(_BACKEND_SRC).as_posix(): path.read_text(encoding="utf-8")
        for path in sorted(_BACKEND_SRC.rglob("*.py"))
        if path.resolve() != own
    }
    return {rel: text for rel, text in texts.items() if "audience_policy" in text}


def _spy(answer: str) -> tuple[Callable[[str, str, str], str], list[tuple[str, str, str]]]:
    """A stand-in for ``verdict`` that always answers ``answer``, and its calls."""
    calls: list[tuple[str, str, str]] = []

    def _verdict(route: str, profile: str, audience: str) -> str:
        calls.append((route, profile, audience))
        return answer

    return _verdict, calls


def _read(db: _SpyDb, *, host: str | None = None, headers: dict[str, str] | None = None):
    """``GET /_t/read`` over the real REST dependency."""
    sent = dict(_BEARER if headers is None else headers)
    if host is not None:
        sent["Host"] = host
    return TestClient(_app(db), raise_server_exceptions=False).get("/_t/read", headers=sent)


_SECOND_HOST = "second.example.org"


class TestTheTwoRoutesAskIt:
    def test_the_modules_under_src_that_name_the_policy(self) -> None:
        assert set(_policy_users()) == {"auth/oauth2_bearer.py", "mcp_server/auth.py"}

    def test_the_two_calls_of_the_verdict(self) -> None:
        found: list[tuple[str, str, str]] = []
        for rel, text in _policy_users().items():
            tree = ast.parse(text)
            found.extend(_verdict_calls(tree, rel))
            # A call is recognised by the module's name, so the module is bound
            # to that name and nothing is imported from it.
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom):
                    assert node.module != "auth.audience_policy", rel
                if isinstance(node, ast.Import | ast.ImportFrom):
                    for alias in node.names:
                        if alias.name.endswith("audience_policy"):
                            assert (alias.asname or alias.name) == "audience_policy", rel
        assert sorted(found) == [
            ("auth/oauth2_bearer.py", "verify_oauth_bearer_token", "rest"),
            ("mcp_server/auth.py", "authenticate_mcp_request", "mcp"),
        ]

    def test_the_walk_sees_a_verdict_call(self) -> None:
        sample = (
            "def good(host_profile, value):\n"
            "    return audience_policy.verdict(\n"
            "        'mcp',\n"
            "        audience_policy.profile_kind(host_profile),\n"
            "        request_audience_class(value, host_profile),\n"
            "    )\n"
            "def four_classes(host_profile, value):\n"
            "    return audience_policy.verdict(\n"
            "        'mcp', audience_policy.profile_kind(host_profile), audience_class(value)\n"
            "    )\n"
            "def literal_profile(host_profile, value):\n"
            "    return audience_policy.verdict(\n"
            "        'mcp',\n"
            "        audience_policy.profile_kind(host_profile),\n"
            "        request_audience_class(value, 'default'),\n"
            "    )\n"
            "def literal_kind(value):\n"
            "    return audience_policy.verdict('mcp', 'default', audience_class(value))\n"
            "def computed_class(host_profile, name):\n"
            "    kind = audience_policy.profile_kind(host_profile)\n"
            "    return audience_policy.verdict(\n"
            "        'mcp', audience_policy.profile_kind(host_profile), name\n"
            "    )\n"
        )
        assert _verdict_calls(ast.parse(sample), "sample.py") == [
            ("sample.py", "good", "mcp"),
            ("sample.py", "four_classes", _NOT_THE_FORM),
            ("sample.py", "literal_profile", _NOT_THE_FORM),
            ("sample.py", "literal_kind", _NOT_THE_FORM),
            ("sample.py", "computed_class", _NOT_THE_FORM),
        ]

    async def test_the_mcp_endpoint_follows_the_verdict(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        refusing, calls = _spy(REFUSE)
        monkeypatch.setattr(audience_policy, "verdict", refusing)
        assert await _mcp_bearer_check(monkeypatch, MCP) == REFUSE
        assert calls == [("mcp", "default", "mcp")]

        accepting, calls = _spy(ACCEPT)
        monkeypatch.setattr(audience_policy, "verdict", accepting)
        assert await _mcp_bearer_check(monkeypatch, "https://other.example.com/mcp") == ACCEPT
        assert calls == [("mcp", "default", "other")]

    @pytest.mark.parametrize(
        ("resource", "audience"),
        [
            (None, "none"),
            (MCP, "mcp"),
            (SURFACE, "surface"),
            ("https://other.example/api", "other"),
        ],
    )
    def test_the_rest_api_follows_the_verdict(
        self, monkeypatch: pytest.MonkeyPatch, resource: str | None, audience: str
    ) -> None:
        unknown = _read(_SpyDb(None))
        assert unknown.status_code == 401

        refusing, calls = _spy(REFUSE)
        monkeypatch.setattr(audience_policy, "verdict", refusing)
        refused = _read(_SpyDb(_token(resource=resource)))
        assert (refused.status_code, refused.text) == (401, unknown.text)
        assert calls == [("rest", "default", audience)]

        accepting, calls = _spy(ACCEPT)
        monkeypatch.setattr(audience_policy, "verdict", accepting)
        assert _read(_SpyDb(_token(resource=resource))).status_code == 200
        assert calls == [("rest", "default", audience)]

    @pytest.mark.parametrize(
        "resource", [None, MCP, SURFACE, "https://other.example.com/mcp"], ids=repr
    )
    async def test_an_additional_profile_accepts_no_other_audience_on_the_mcp_endpoint(
        self, monkeypatch: pytest.MonkeyPatch, resource: str | None
    ) -> None:
        assert await _mcp_bearer_check(monkeypatch, resource, host_profile="second") == REFUSE
        assert get_mcp_oauth_scopes() is None

    async def test_an_api_key_is_not_judged_on_the_mcp_endpoint(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        refusing, calls = _spy(REFUSE)
        monkeypatch.setattr(audience_policy, "verdict", refusing)
        monkeypatch.setattr(
            mcp_auth, "_verify_api_key", AsyncMock(return_value=("owner-1", None, None))
        )
        answer = await authenticate_mcp_request("Bearer kagura_test")
        assert answer == ("owner-1", None, None)
        assert calls == []

    async def test_an_api_key_is_refused_unjudged_on_an_additional_profile(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        refusing, calls = _spy(REFUSE)
        monkeypatch.setattr(audience_policy, "verdict", refusing)
        lookup = AsyncMock(return_value=("owner-1", None, None))
        monkeypatch.setattr(mcp_auth, "_verify_api_key", lookup)
        with pytest.raises(InvalidTokenError):
            await authenticate_mcp_request("Bearer kagura_test", host_profile="second")
        lookup.assert_not_awaited()
        assert calls == []

    @pytest.mark.parametrize("resource", REST_STORED, ids=repr)
    def test_an_additional_profile_accepts_no_token_on_the_rest_api(
        self, monkeypatch: pytest.MonkeyPatch, resource: str | None
    ) -> None:
        use_profiles(monkeypatch, SECOND)
        unknown = _read(_SpyDb(None), host=_SECOND_HOST)
        refused = _read(_SpyDb(_token(resource=resource)), host=_SECOND_HOST)
        assert (refused.status_code, refused.text) == (401, unknown.text)
        accepted = _read(_SpyDb(_token(resource=resource)), host="app.example.com")
        assert accepted.status_code == 200

    def test_a_refused_audience_reads_the_token_and_nothing_else(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        use_profiles(monkeypatch, SECOND)
        observer = _install(monkeypatch, "on")
        assert observer is not None
        db = _SpyDb(_token(resource=MCP))
        assert _read(db, host=_SECOND_HOST).status_code == 401
        assert len(db.statements) == 1
        assert "FROM oauth_tokens" in db.statements[0]
        assert db.other_calls == []
        assert observer.pending() == 0

    def test_an_api_key_and_a_session_are_not_judged_on_the_rest_api(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        use_profiles(monkeypatch, SECOND)
        refusing, calls = _spy(REFUSE)
        monkeypatch.setattr(audience_policy, "verdict", refusing)
        verified = VerifiedKey(
            id=1,
            user_id="owner-1",
            workspace_id=None,
            bound_context_id=None,
            key_prefix="kagura_mine",
            public_id="akey_" + "a" * 22,
        )
        verify_key = AsyncMock(return_value=verified)
        by_key = {"Authorization": "Bearer kagura_test"}
        with patch.object(APIKeyManager, "verify_key", new=verify_key):
            # Refused there without a lookup (#3402), not by the audience.
            refused = _read(_SpyDb(None), host=_SECOND_HOST, headers=by_key)
            assert refused.status_code == 401
            verify_key.assert_not_awaited()
            accepted = _read(_SpyDb(None), host="app.example.com", headers=by_key)
            assert accepted.status_code == 200
            verify_key.assert_awaited_once()

        # The current workspace of a session of the profile (#3400): not the subject.
        monkeypatch.setattr(
            "services.profile_workspace.owned_profile_workspace_id", AsyncMock(return_value=None)
        )
        user = {"user_id": "user-9", "email": "u9@example.com", "role": "user"}
        client = TestClient(_app(_SpyDb(None), session_user=user), raise_server_exceptions=False)
        assert client.get("/_t/read", headers={"Host": _SECOND_HOST}).status_code == 200
        assert calls == []

    @pytest.mark.parametrize("resource", REST_STORED, ids=repr)
    def test_without_profiles_the_host_changes_nothing(self, resource: str | None) -> None:
        for host in (None, _SECOND_HOST):
            assert _read(_SpyDb(_token(resource=resource)), host=host).status_code == 200
