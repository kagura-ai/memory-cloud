r"""Unit tests for ``_safe_redirect_url`` (Issue #776).

Closes a CWE-601 defense-in-depth gap on the server-side redirect validator
used by every login callback (password, MFA, Google, GitHub).

The validator previously accepted any input whose ``urlparse().netloc`` was
empty — including ``javascript:``, ``data:``, ``vbscript:``, and the
backslash trick ``/\evil.com/path`` (browsers normalize ``\`` → ``/``,
turning it into a cross-origin nav). The frontend ``safeReturnTo`` helper
(#773) rejected these, but the server-side equivalent did not, so a Redis
write-side attacker could bypass the frontend layer.

TDD order — these tests are written BEFORE the function hardening so the
new cases (scheme allow-list, backslash, whitespace) start RED and turn
GREEN when the function is fixed.
"""

from __future__ import annotations

import pytest

from api.routes.auth import _safe_redirect_url


@pytest.fixture(autouse=True)
def _frontend_url(monkeypatch: pytest.MonkeyPatch) -> str:
    """Pin FRONTEND_URL/API_URL to the dev defaults so the same-origin
    allow-list is deterministic regardless of the operator's shell env."""
    monkeypatch.setenv("FRONTEND_URL", "http://localhost:3000")
    monkeypatch.setenv("API_URL", "http://localhost:8080")
    return "http://localhost:3000"


DEFAULT = "http://localhost:3000/workspace/dashboard"


class TestPreservedInputs:
    """Inputs that must pass through unchanged."""

    def test_relative_path_preserved(self):
        assert _safe_redirect_url("/workspace/dashboard") == "/workspace/dashboard"

    def test_same_origin_frontend_preserved(self):
        assert _safe_redirect_url("http://localhost:3000/foo") == "http://localhost:3000/foo"

    def test_relative_with_query_preserved(self):
        assert _safe_redirect_url("/profile?refreshed=1") == "/profile?refreshed=1"


class TestCrossOriginRejection:
    """Existing cross-origin defense — regression pins."""

    def test_cross_origin_falls_back(self):
        assert _safe_redirect_url("https://evil.com/path") == DEFAULT

    def test_protocol_relative_falls_back(self):
        # //evil.com/path → urlparse sees netloc=evil.com → cross-origin path
        assert _safe_redirect_url("//evil.com/path") == DEFAULT


class TestDangerousSchemes:
    """NEW (Issue #776) — scheme allow-list (http/https only)."""

    def test_javascript_scheme_falls_back(self):
        assert _safe_redirect_url("javascript:alert(1)") == DEFAULT

    def test_data_uri_falls_back(self):
        assert _safe_redirect_url("data:text/html,<script>alert(1)</script>") == DEFAULT

    def test_vbscript_scheme_falls_back(self):
        assert _safe_redirect_url("vbscript:msgbox") == DEFAULT

    def test_file_scheme_falls_back(self):
        assert _safe_redirect_url("file:///etc/passwd") == DEFAULT

    def test_uppercase_scheme_falls_back(self):
        # urlparse lowercases scheme, so allow-list comparison catches this.
        # Pin here so a future refactor that introspects raw input doesn't
        # silently regress.
        assert _safe_redirect_url("JAVASCRIPT:alert(1)") == DEFAULT


class TestBackslashTrick:
    r"""NEW (Issue #776) — browser normalizes ``\`` → ``/`` so
    ``/\evil.com/path`` becomes ``//evil.com/path`` and navigates
    cross-origin. urlparse leaves netloc empty (it stops at the first ``/``),
    so the old impl returned the input verbatim."""

    def test_backslash_after_slash_falls_back(self):
        assert _safe_redirect_url("/\\evil.com/path") == DEFAULT

    def test_double_backslash_falls_back(self):
        assert _safe_redirect_url("\\\\evil.com/path") == DEFAULT


class TestWhitespaceAndControlChars:
    """NEW (Issue #776) — strip-and-compare defense.

    Leading/trailing/embedded whitespace and control characters can confuse
    URL parsers vs. browsers. CR/LF in particular enables header injection
    if the value ever reaches a response Location header before FastAPI's
    own validation. Belt and suspenders."""

    def test_leading_whitespace_falls_back(self):
        assert _safe_redirect_url(" http://evil.com") == DEFAULT

    def test_trailing_whitespace_falls_back(self):
        # Symmetric with leading: strict strip() rejection (frontend
        # ``safeReturnTo`` does the same).
        assert _safe_redirect_url("/foo ") == DEFAULT

    def test_embedded_newline_falls_back(self):
        assert _safe_redirect_url("/foo\nLocation: evil.com") == DEFAULT

    def test_embedded_carriage_return_falls_back(self):
        assert _safe_redirect_url("/foo\rLocation: evil.com") == DEFAULT

    def test_embedded_tab_falls_back(self):
        assert _safe_redirect_url("/foo\tbar") == DEFAULT

    def test_null_byte_falls_back(self):
        assert _safe_redirect_url("/foo\x00bar") == DEFAULT


class TestEmptyInputs:
    """Existing default behavior — pinned so the if/else collapse in
    google/github callback (which relies on this branch) stays correct."""

    def test_none_returns_default(self):
        assert _safe_redirect_url(None) == DEFAULT

    def test_empty_string_returns_default(self):
        assert _safe_redirect_url("") == DEFAULT


class TestPathsStartWithOneSlash:
    """A target without an origin is a path: one ``/`` first, not two."""

    @pytest.mark.parametrize(
        "value",
        [
            "/",
            "/?tab=a",
            "/#section",
            "/device?user_code=ABCD-EFGH",
            "/invite/abc_DEF-123",
            "/account/erasure/confirm?token=a%2Bb",
            "/oidc/authorize?client_id=c&redirect_uri=https%3A%2F%2Fapp.example%2Fcb",
            "/search?next=https://other.example/x",
            "/a//b",
            "/a:b",
            "/[id]",
            "/@name",
            "/%2F%2Fother.example",
        ],
    )
    def test_a_single_slash_path_is_kept(self, value):
        assert _safe_redirect_url(value) == value

    @pytest.mark.parametrize(
        "value",
        [
            "//",
            "//other.example",
            "///",
            "///other.example/x",
            "////other.example",
            "/////other.example/x?y=1",
            "///localhost:3000/x",
            "//localhost:3000/x",
            "//[",
        ],
    )
    def test_more_than_one_leading_slash_falls_back(self, value):
        assert _safe_redirect_url(value) == DEFAULT

    @pytest.mark.parametrize(
        "value",
        [
            "dashboard",
            "workspace/dashboard",
            "./profile",
            "../profile",
            "?tab=a",
            "#section",
            "other.example",
            "%2F%2Fother.example",
        ],
    )
    def test_a_value_without_a_leading_slash_or_a_scheme_falls_back(self, value):
        assert _safe_redirect_url(value) == DEFAULT


class TestAbsoluteTargetsNameAListedOrigin:
    """A target with a scheme is ``http(s)://`` and a listed host and port."""

    @pytest.mark.parametrize(
        "value",
        [
            "http://localhost:3000",
            "http://localhost:3000/",
            "http://localhost:3000?tab=a",
            "http://localhost:3000/device?user_code=ABCD-EFGH",
            "http://localhost:8080/api/v1/oauth/authorize?client_id=c&state=s",
            "HTTP://localhost:3000/foo",
        ],
    )
    def test_a_listed_origin_is_kept(self, value):
        assert _safe_redirect_url(value) == value

    def test_the_configured_origins_are_listed(self, monkeypatch):
        monkeypatch.setenv("FRONTEND_URL", "https://app.example")
        monkeypatch.setenv("API_URL", "https://api.example")
        for value in ("https://app.example/device?c=1", "https://api.example/api/v1/oauth"):
            assert _safe_redirect_url(value) == value

    @pytest.mark.parametrize(
        ("frontend", "api", "value", "kept"),
        [
            ("https://app.example", "https://api.example", "https://app.example/x", True),
            ("https://app.example", "https://api.example", "HTTPS://api.example/x", True),
            ("https://app.example", "https://api.example", "http://app.example/x", False),
            ("https://app.example", "https://api.example", "http://api.example/x", False),
            ("https://app.example", "https://api.example", "HTTP://app.example", False),
            ("https://app.example:8443", "https://api.example", "http://app.example:8443/x", False),
            ("https://app.example", "https://api.example", "http://localhost:3000/x", True),
            # A site served over https whose configured URL says http.
            ("http://app.example", "http://api.example", "https://app.example/x", True),
            ("http://app.example", "http://api.example", "http://app.example/x", True),
            # One host for both, configured with both schemes.
            ("https://app.example", "http://app.example", "http://app.example/x", True),
        ],
    )
    def test_the_scheme_belongs_to_the_origin(self, monkeypatch, frontend, api, value, kept):
        monkeypatch.setenv("FRONTEND_URL", frontend)
        monkeypatch.setenv("API_URL", api)
        expected = value if kept else f"{frontend}/workspace/dashboard"
        assert _safe_redirect_url(value) == expected

    @pytest.mark.parametrize(
        "value",
        [
            "http://localhost:3000//x",
            "http://localhost:3000//",
            "http://localhost:3000///x",
            "https://localhost:3000//x",
            "http://localhost:8080//other.example/x",
            "HTTP://localhost:8080//other.example/x",
        ],
    )
    def test_a_path_with_more_than_one_leading_slash_falls_back(self, value):
        assert _safe_redirect_url(value) == DEFAULT

    @pytest.mark.parametrize(
        "value",
        [
            "http://localhost:3000/x//y",
            "http://localhost:3000/?next=//y",
            "http://localhost:3000/#//y",
            "http://localhost:3000?next=//y",
        ],
    )
    def test_two_slashes_further_on_are_kept(self, value):
        assert _safe_redirect_url(value) == value

    @pytest.mark.parametrize("frontend", ["https://app.example/", "https://app.example//"])
    def test_a_trailing_slash_of_the_configured_origin_is_not_repeated(self, monkeypatch, frontend):
        monkeypatch.setenv("FRONTEND_URL", frontend)
        assert _safe_redirect_url(None) == "https://app.example/workspace/dashboard"
        assert _safe_redirect_url("https://app.example/x") == "https://app.example/x"
        assert _safe_redirect_url("https://app.example//x") == _safe_redirect_url(None)

    @pytest.mark.parametrize(
        "value",
        [
            "http:other.example",
            "https:other.example",
            "HTTP:other.example",
            "http:/other.example/a",
            "https:/other.example",
            "http:///other.example",
            "https:///other.example",
            "https:////other.example/a",
            "http:localhost:3000/foo",
            "http:/localhost:3000/foo",
            "http:///localhost:3000/foo",
            "http:",
            "http:/",
            "http://",
            "http:foo",
            "http:?tab=a",
        ],
    )
    def test_a_scheme_without_a_host_falls_back(self, value):
        assert _safe_redirect_url(value) == DEFAULT

    @pytest.mark.parametrize(
        "value",
        [
            "http://other.example@localhost:3000/foo",
            "http://localhost:3000@other.example/foo",
            "http://localhost:3000.other.example/foo",
            "http://localhost:30000/foo",
            "http://localhost/foo",
            "http://%6cocalhost:3000/foo",
        ],
    )
    def test_the_host_and_port_match_as_a_whole(self, value):
        assert _safe_redirect_url(value) == DEFAULT

    def test_an_empty_configured_origin_lists_nothing(self, monkeypatch):
        monkeypatch.setenv("API_URL", "")
        assert _safe_redirect_url("https:///other.example") == DEFAULT
        assert _safe_redirect_url("http://") == DEFAULT


class TestLeadingControlCharacters:
    """A target starts with ``/`` or with its scheme, nothing before it."""

    @pytest.mark.parametrize(
        "value",
        [
            "\x01//other.example",
            "\x01/profile",
            "\x01http://other.example",
            "\x01http://localhost:3000/foo",
            "\x08///other.example",
            "\x1b//other.example",
            "\x7f//other.example",
            "\ufeff//other.example",
            "\u200b//other.example",
        ],
    )
    def test_a_character_before_the_target_falls_back(self, value):
        assert _safe_redirect_url(value) == DEFAULT


class TestUnreadableValues:
    """A value ``urlparse`` cannot read answers the fallback."""

    @pytest.mark.parametrize(
        "value",
        [
            "http://[",
            "http://]",
            "https://[::1",
            "http://[other.example]/a",
            "http://localhost:3000[/a",
            "http://a\u2100b.example/x",
        ],
    )
    def test_the_fallback_is_answered(self, value):
        assert _safe_redirect_url(value) == DEFAULT
