"""The surface audience: one value for the REST API and the MCP endpoint together.

``auth.mcp_resource`` defines the value (``surface_resource_identifier``), the
exact match (``is_surface_resource``) and the one classifier of a stored
audience (``audience_class``). Validators accept the value and a client cannot
request it. The grants assign it to the clients the deployment lists, through
``assignable_surface_audience`` only.
"""

from __future__ import annotations

import ast
import importlib
import sys
from pathlib import Path

_BACKEND_SRC = Path(__file__).resolve().parents[2] / "src"
if str(_BACKEND_SRC) not in sys.path:
    sys.path.insert(0, str(_BACKEND_SRC))

import pytest  # noqa: E402

from auth import mcp_resource  # noqa: E402
from auth.mcp_resource import (  # noqa: E402
    AUDIENCE_CLASSES,
    SURFACE_RESOURCE_PATH,
    assignable_surface_audience,
    audience_class,
    audience_host,
    is_same_mcp_resource,
    is_surface_resource,
    mcp_resource_identifier,
    surface_resource_identifier,
)

ORIGIN = "https://memory.example.test"
MCP = f"{ORIGIN}/mcp"
SURFACE = f"{ORIGIN}{SURFACE_RESOURCE_PATH}"


@pytest.fixture(autouse=True)
def _frontend_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FRONTEND_URL", ORIGIN)
    monkeypatch.delenv("MCP_BASE_PATH", raising=False)


# Every value here is not the surface identifier of ``ORIGIN``.
_NOT_SURFACE = [
    # query, fragment, also empty ones
    f"{SURFACE}?profile=core",
    f"{SURFACE}?",
    f"{SURFACE}#fragment",
    f"{SURFACE}#",
    # trailing slash, sub-path, sibling and parent paths
    f"{SURFACE}/",
    f"{SURFACE}/w/3f2b8c1e",
    f"{SURFACE}x",
    f"{ORIGIN}/resource",
    f"{ORIGIN}/resource/",
    f"{ORIGIN}/Resource/Api-Mcp",
    f"{ORIGIN}/resource/api%2Dmcp",
    f"{ORIGIN}/resource/./api-mcp",
    f"{ORIGIN}/x/..{SURFACE_RESOURCE_PATH}",
    f"{ORIGIN}/{SURFACE_RESOURCE_PATH}",
    # other origins
    f"https://other.example{SURFACE_RESOURCE_PATH}",
    f"https://memory.example.test.other.example{SURFACE_RESOURCE_PATH}",
    f"http://memory.example.test{SURFACE_RESOURCE_PATH}",
    f"https://memory.example.test:8443{SURFACE_RESOURCE_PATH}",
    f"https://memory.example.test..{SURFACE_RESOURCE_PATH}",
    f"https://memory..example.test{SURFACE_RESOURCE_PATH}",
    # user information
    f"https://user@memory.example.test{SURFACE_RESOURCE_PATH}",
    f"https://user:secret@memory.example.test{SURFACE_RESOURCE_PATH}",
    f"https://@memory.example.test{SURFACE_RESOURCE_PATH}",
    # not an absolute URL, malformed
    SURFACE_RESOURCE_PATH,
    f"//memory.example.test{SURFACE_RESOURCE_PATH}",
    "not a url",
    "http://[::1",
    f"https://memory.example.test:port{SURFACE_RESOURCE_PATH}",
    # surrounding or embedded whitespace
    f" {SURFACE}",
    f"{SURFACE} ",
    f"{SURFACE}\n",
    f"{ORIGIN}/resource/api\t-mcp",
    # values a client could have sent before audiences were checked
    ORIGIN,
    f"{ORIGIN}/",
    f"{ORIGIN}/api/v1",
    f"{ORIGIN}/api",
]


class TestSurfaceResourceIdentifier:
    def test_the_path_is_a_fixed_string_of_its_own(self) -> None:
        # The value is compared with stored audiences: it does not change.
        assert SURFACE_RESOURCE_PATH == "/resource/api-mcp"

    def test_identifier_is_the_base_url_plus_the_path(self) -> None:
        assert surface_resource_identifier() == SURFACE

    @pytest.mark.parametrize(
        ("frontend", "expected"),
        [
            ("https://memory.example.test/", SURFACE),
            ("https://memory.example.test//", SURFACE),
            ("http://127.0.0.1:8080", f"http://127.0.0.1:8080{SURFACE_RESOURCE_PATH}"),
            ("https://example.org/app", f"https://example.org/app{SURFACE_RESOURCE_PATH}"),
        ],
    )
    def test_trailing_slashes_of_the_base_url_are_dropped(
        self, monkeypatch: pytest.MonkeyPatch, frontend: str, expected: str
    ) -> None:
        monkeypatch.setenv("FRONTEND_URL", frontend)
        assert surface_resource_identifier() == expected
        assert is_surface_resource(expected) is True

    def test_identifier_is_not_a_form_of_the_mcp_resource(self) -> None:
        assert is_same_mcp_resource(SURFACE) is False
        assert is_surface_resource(MCP) is False

    @pytest.mark.parametrize("base_path", ["/", "/resource", "/resource/", "/resource/api-mcp"])
    def test_no_identifier_when_it_would_name_the_mcp_resource(
        self, monkeypatch: pytest.MonkeyPatch, base_path: str
    ) -> None:
        monkeypatch.setenv("MCP_BASE_PATH", base_path)
        assert is_same_mcp_resource(SURFACE) is True
        assert surface_resource_identifier() is None
        assert is_surface_resource(SURFACE) is False
        assert audience_class(SURFACE) == "mcp"

    def test_another_mcp_base_path_keeps_the_identifier(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("MCP_BASE_PATH", "/custom-mcp")
        assert surface_resource_identifier() == SURFACE
        assert audience_class(SURFACE) == "surface"
        assert audience_class(f"{ORIGIN}/custom-mcp/w/x") == "mcp"

    @pytest.mark.parametrize("frontend", ["", "/", "memory.example.test", "not a url"])
    def test_base_url_without_an_origin_names_no_surface(
        self, monkeypatch: pytest.MonkeyPatch, frontend: str
    ) -> None:
        monkeypatch.setenv("FRONTEND_URL", frontend)
        identifier = surface_resource_identifier()
        assert identifier is None or is_surface_resource(identifier) is False
        assert is_surface_resource(SURFACE) is False
        assert is_surface_resource(SURFACE_RESOURCE_PATH) is False
        assert audience_class(SURFACE_RESOURCE_PATH) == "other"


class TestAssignableSurfaceAudience:
    """The value a grant may store: the identifier, when the validators accept it."""

    @pytest.mark.parametrize(
        ("frontend", "base_path", "assignable"),
        [
            (ORIGIN, None, True),
            (f"{ORIGIN}//", None, True),
            ("http://127.0.0.1:8080", None, True),
            ("https://example.org/app", None, True),
            (ORIGIN, "/custom-mcp", True),
            # The MCP base path swallows it.
            (ORIGIN, "/", False),
            (ORIGIN, "/resource", False),
            (ORIGIN, "/resource/", False),
            (ORIGIN, SURFACE_RESOURCE_PATH, False),
            # The base URL has no usable origin: no validator would accept it.
            ("", None, False),
            ("/", None, False),
            ("memory.example.test", None, False),
            ("not a url", None, False),
            ("https://memory..example.test", None, False),
            ("https://user@memory.example.test", None, False),
        ],
    )
    def test_equals_the_identifier_exactly_when_it_is_recognised(
        self,
        monkeypatch: pytest.MonkeyPatch,
        frontend: str,
        base_path: str | None,
        assignable: bool,
    ) -> None:
        monkeypatch.setenv("FRONTEND_URL", frontend)
        if base_path is not None:
            monkeypatch.setenv("MCP_BASE_PATH", base_path)
        value = assignable_surface_audience()
        assert (value is not None) is assignable
        if value is not None:
            assert value == surface_resource_identifier()
            assert audience_class(value) == "surface"


class TestBasePathRoot:
    """``MCP_BASE_PATH=/``: every path of the origin is the MCP resource."""

    @pytest.fixture(autouse=True)
    def _root(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("MCP_BASE_PATH", "/")

    @pytest.mark.parametrize("value", [SURFACE, MCP, *_NOT_SURFACE, None, ""])
    def test_no_value_is_classified_as_surface(self, value: str | None) -> None:
        assert surface_resource_identifier() is None
        if value is not None:
            assert is_surface_resource(value) is False
        assert audience_class(value) != "surface"

    def test_the_module_loads(self) -> None:
        # Nothing is computed at import: a process with this setting starts.
        reloaded = importlib.reload(mcp_resource)
        assert reloaded.surface_resource_identifier() is None
        assert reloaded.audience_class(SURFACE) == "mcp"


class TestIsSurfaceResource:
    @pytest.mark.parametrize(
        "value",
        [
            SURFACE,
            # The origin is compared as the MCP resource's is: scheme and host
            # case, the default port, one trailing dot, IDNA-equivalent hosts.
            f"HTTPS://Memory.Example.TEST{SURFACE_RESOURCE_PATH}",
            f"https://memory.example.test:443{SURFACE_RESOURCE_PATH}",
            f"https://memory.example.test.{SURFACE_RESOURCE_PATH}",
            f"https://ｍｅｍｏｒｙ.example.test{SURFACE_RESOURCE_PATH}",
        ],
    )
    def test_names_the_surface(self, value: str) -> None:
        assert is_surface_resource(value) is True
        assert audience_class(value) == "surface"

    @pytest.mark.parametrize("value", [*_NOT_SURFACE, MCP, f"{MCP}/w/x", ""])
    def test_does_not_name_the_surface(self, value: str) -> None:
        assert is_surface_resource(value) is False
        assert audience_class(value) != "surface"

    @pytest.mark.parametrize("value", [None, 12345, b"https://memory.example.test", [SURFACE]])
    def test_a_value_that_is_not_a_string(self, value: object) -> None:
        assert is_surface_resource(value) is False  # type: ignore[arg-type]

    def test_default_port_in_the_base_url(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("FRONTEND_URL", "https://memory.example.test:443")
        assert is_surface_resource(SURFACE) is True
        assert is_surface_resource(f"https://memory.example.test:8443{SURFACE_RESOURCE_PATH}") is (
            False
        )

    def test_explicit_port_in_the_base_url(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("FRONTEND_URL", "http://127.0.0.1:8080")
        assert is_surface_resource(f"http://127.0.0.1:8080{SURFACE_RESOURCE_PATH}") is True
        assert is_surface_resource(f"http://127.0.0.1{SURFACE_RESOURCE_PATH}") is False

    def test_idn_host_in_the_base_url(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("FRONTEND_URL", "https://Bücher.example.")
        assert is_surface_resource(f"https://xn--bcher-kva.example{SURFACE_RESOURCE_PATH}") is True
        assert is_surface_resource(f"https://bücher.example{SURFACE_RESOURCE_PATH}") is True
        assert is_surface_resource(f"https://buecher.example{SURFACE_RESOURCE_PATH}") is False

    @pytest.mark.parametrize("host", ["memory..example.test", f"{'a' * 64}.example.test"])
    def test_invalid_idna_host_matches_nothing(
        self, monkeypatch: pytest.MonkeyPatch, host: str
    ) -> None:
        monkeypatch.setenv("FRONTEND_URL", f"https://{host}")
        assert is_surface_resource(f"https://{host}{SURFACE_RESOURCE_PATH}") is False
        assert audience_class(f"https://{host}{SURFACE_RESOURCE_PATH}") == "other"

    def test_base_url_with_a_path(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("FRONTEND_URL", "https://example.org/app/")
        assert is_surface_resource(f"https://example.org/app{SURFACE_RESOURCE_PATH}") is True
        assert is_surface_resource(f"https://example.org{SURFACE_RESOURCE_PATH}") is False


class TestAudienceClass:
    def test_the_classes(self) -> None:
        assert AUDIENCE_CLASSES == ("none", "mcp", "surface", "other")

    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            (None, "none"),
            ("", "none"),
            (MCP, "mcp"),
            (f"{MCP}/", "mcp"),
            (f"{MCP}/w/3f2b8c1e", "mcp"),
            (f"{MCP}?profile=core", "mcp"),
            (f"{MCP}#fragment", "mcp"),
            ("https://memory.example.test:443/mcp", "mcp"),
            ("HTTPS://Memory.Example.Test/mcp", "mcp"),
            ("https://memory.example.test./mcp", "mcp"),
            (SURFACE, "surface"),
            (f"https://MEMORY.example.test:443{SURFACE_RESOURCE_PATH}", "surface"),
            (f"{SURFACE}/", "other"),
            (f"{SURFACE}?profile=core", "other"),
            (f"{SURFACE}#fragment", "other"),
            (f"{SURFACE}/w/3f2b8c1e", "other"),
            (f"https://other.example{SURFACE_RESOURCE_PATH}", "other"),
            (f"https://user@memory.example.test{SURFACE_RESOURCE_PATH}", "other"),
            ("https://other.example/mcp", "other"),
            ("https://user@memory.example.test/mcp", "other"),
            (f"{ORIGIN}/api/v1", "other"),
            (ORIGIN, "other"),
            ("not a url", "other"),
            (" ", "other"),
            (12345, "other"),
            (0, "none"),
        ],
    )
    def test_class_of_a_stored_audience(self, value: object, expected: str) -> None:
        assert audience_class(value) == expected
        assert expected in AUDIENCE_CLASSES


class TestAudienceHost:
    """The host a stored audience names, for the audience report (#3379)."""

    NAMED = [
        ("https://listed.example.org/aud", "listed.example.org"),
        ("https://LISTED.example.org./x", "listed.example.org"),
        ("https://user@listed.example.org:8443/", "listed.example.org"),
        ("http://listed.example.org", "listed.example.org"),
        ("https://x.listed.example.org/", "x.listed.example.org"),
        ("https://b\u00fccher.example/x", "xn--bcher-kva.example"),
    ]

    @pytest.mark.parametrize(("value", "host"), NAMED)
    def test_the_host_of_a_stored_audience(self, value: str, host: str) -> None:
        assert audience_host(value) == host

    @pytest.mark.parametrize(
        "value",
        [
            None,
            "",
            7,
            "listed.example.org",  # no scheme
            "not a url",
            "https://",
            "http://[::1",
            "https://a..example/",  # an empty label
        ],
    )
    def test_no_host(self, value: object) -> None:
        assert audience_host(value) is None

    def test_the_classes_are_not_changed(self) -> None:
        assert AUDIENCE_CLASSES == ("none", "mcp", "surface", "other")
        assert {audience_class(value) for value, _ in self.NAMED} == {"other"}


class TestOneBaseUrl:
    """Both identifiers are built from the same reader of the base URL."""

    def test_both_follow_a_change_of_the_variable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        assert mcp_resource_identifier() == MCP
        assert surface_resource_identifier() == SURFACE

        monkeypatch.setenv("FRONTEND_URL", "https://second.example.org/")
        assert mcp_resource_identifier() == "https://second.example.org/mcp"
        assert surface_resource_identifier() == (
            f"https://second.example.org{SURFACE_RESOURCE_PATH}"
        )
        # A value of the earlier origin is another audience now, on both sides.
        assert audience_class(MCP) == "other"
        assert audience_class(SURFACE) == "other"
        assert audience_class("https://second.example.org/mcp/w/x") == "mcp"
        assert audience_class(f"https://second.example.org{SURFACE_RESOURCE_PATH}") == "surface"

        monkeypatch.delenv("FRONTEND_URL")
        assert mcp_resource_identifier() == "http://localhost:3000/mcp"
        assert surface_resource_identifier() == f"http://localhost:3000{SURFACE_RESOURCE_PATH}"

    def test_both_use_the_reader_of_this_module(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls: list[bool] = []

        def reader(*, strip_trailing_slash: bool = False) -> str:
            calls.append(strip_trailing_slash)
            return "https://reader.example.org"

        monkeypatch.setattr(mcp_resource, "frontend_base_url", reader)

        assert mcp_resource_identifier() == "https://reader.example.org/mcp"
        assert surface_resource_identifier() == (
            f"https://reader.example.org{SURFACE_RESOURCE_PATH}"
        )
        assert is_surface_resource(f"https://reader.example.org{SURFACE_RESOURCE_PATH}") is True
        assert is_surface_resource(SURFACE) is False
        assert calls and all(calls)

    def test_the_settings_object_is_not_a_second_reader(self) -> None:
        tree = ast.parse(Path(mcp_resource.__file__).read_text(encoding="utf-8"))
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                imported.add(node.module or "")
        assert imported == {
            "__future__",
            "os",
            "urllib.parse",
            "utils.public_base_url",
            # #3405: the entries of ``HOST_PROFILES``, for the profile forms; not the base URL.
            "auth.host_profile",
            "config.host_profiles",
        }


class TestOneSourceOfTheSurfaceValue:
    """No other module builds the value; the start-up check and the grants ask for it."""

    def test_other_modules_use_the_assignable_value_only(self) -> None:
        names = {
            "surface_resource_identifier",
            "SURFACE_RESOURCE_PATH",
            "assignable_surface_audience",
        }
        found: list[str] = []
        for path in sorted(_BACKEND_SRC.rglob("*.py")):
            if path == Path(mcp_resource.__file__).resolve():
                continue
            text = path.read_text(encoding="utf-8")
            if SURFACE_RESOURCE_PATH in text:
                found.append(f"{path.relative_to(_BACKEND_SRC)}: the path")
            tree = ast.parse(text, filename=str(path))
            for node in ast.walk(tree):
                name = (
                    node.id
                    if isinstance(node, ast.Name)
                    else node.attr
                    if isinstance(node, ast.Attribute)
                    else None
                )
                if isinstance(node, ast.ImportFrom):
                    used = names & {alias.name for alias in node.names}
                    found.extend(f"{path.relative_to(_BACKEND_SRC)}: {n}" for n in sorted(used))
                elif name in names:
                    found.append(f"{path.relative_to(_BACKEND_SRC)}: {name}")
        assert sorted(set(found)) == [
            "auth/oauth2_server.py: assignable_surface_audience",
            "config/settings.py: assignable_surface_audience",
        ]
