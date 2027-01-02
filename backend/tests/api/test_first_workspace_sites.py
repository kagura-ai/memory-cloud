"""Every place that ensures a first workspace, and what it does on a host profile (#3400).

An account of the default profile gets a personal workspace; an account that
signs in on an additional host profile gets the workspace of that profile. The
table names each call under ``src`` by file and function; a call that is not
listed fails here until someone says which of the two it is.
"""

from __future__ import annotations

import ast
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest

SRC_ROOT = Path(__file__).resolve().parents[2] / "src"
NAMES = frozenset(
    {
        "ensure_personal_workspace",
        "ensure_first_workspace",
        "ensure_profile_workspace",
        "_prepare_profile_workspace",
    }
)

DEFAULT_ONLY = "the call sits under the comparison with the default profile"
PREPARES = "prepares the workspace of the profile"
INNER = "reached only from a site that is default-only"

# (file, innermost enclosing function, callee) ->
# (count, what the site does on an additional host profile)
SITES: dict[tuple[str, str, str], tuple[int, str]] = {
    ("api/routes/auth.py", "google_callback", "ensure_personal_workspace"): (1, DEFAULT_ONLY),
    ("api/routes/auth.py", "google_callback", "_prepare_profile_workspace"): (1, PREPARES),
    ("api/routes/auth.py", "github_callback", "ensure_personal_workspace"): (1, DEFAULT_ONLY),
    ("api/routes/auth.py", "_complete_password_sign_in", "ensure_personal_workspace"): (
        1,
        DEFAULT_ONLY,
    ),
    ("api/routes/auth.py", "_complete_password_sign_in", "_prepare_profile_workspace"): (
        1,
        PREPARES,
    ),
    ("api/routes/auth.py", "_prepare_profile_workspace", "ensure_profile_workspace"): (
        1,
        PREPARES,
    ),
    ("api/routes/email_signup.py", "complete_email_signup", "ensure_first_workspace"): (
        1,
        DEFAULT_ONLY,
    ),
    ("api/routes/email_signup.py", "complete_email_signup", "_prepare_profile_workspace"): (
        1,
        PREPARES,
    ),
    ("services/workspace_service.py", "ensure_first_workspace", "ensure_personal_workspace"): (
        1,
        INNER,
    ),
}


@dataclass(frozen=True)
class Site:
    """One call of a name of ``NAMES``."""

    function: str
    callee: str
    default_only: bool  # in the body of ``if host_profile == DEFAULT_PROFILE_ID``
    call: ast.Call


def _name(node: ast.AST) -> str | None:
    """The name a reference uses: ``f`` or the last part of ``module.f``."""
    if isinstance(node, ast.Name):
        return node.id
    return node.attr if isinstance(node, ast.Attribute) else None


def _is_default_comparison(node: ast.AST) -> bool:
    return ast.unparse(node) == "host_profile == DEFAULT_PROFILE_ID"


def _sites(node: ast.AST, function: str = "<module>", default_only: bool = False) -> Iterator[Site]:
    """The calls below ``node``, each with its innermost function."""
    if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
        function, default_only = node.name, False
    if isinstance(node, ast.Call) and (callee := _name(node.func)) in NAMES:
        yield Site(function, callee, default_only, node)
    guarded: set[int] = set()
    if isinstance(node, ast.If) and _is_default_comparison(node.test):
        guarded = {id(statement) for statement in node.body}
    for child in ast.iter_child_nodes(node):
        yield from _sites(child, function, default_only or id(child) in guarded)


def _handed_on(tree: ast.AST) -> list[int]:
    """Lines where one of the names is used other than by calling, defining or importing it.

    An import under another name counts: the calls of that name are not seen.
    """
    called = {id(node.func) for node in ast.walk(tree) if isinstance(node, ast.Call)}
    return sorted(
        node.lineno
        for node in ast.walk(tree)
        if (
            isinstance(node, ast.Name | ast.Attribute)
            and _name(node) in NAMES
            and id(node) not in called
        )
        or (isinstance(node, ast.alias) and node.name in NAMES and node.asname is not None)
    )


@pytest.fixture(scope="module")
def trees() -> dict[str, ast.Module]:
    return {
        path.relative_to(SRC_ROOT).as_posix(): ast.parse(path.read_text(encoding="utf-8"))
        for path in sorted(SRC_ROOT.rglob("*.py"))
    }


@pytest.fixture(scope="module")
def found(trees) -> list[tuple[str, Site]]:
    return [(file, site) for file, tree in trees.items() for site in _sites(tree)]


def test_the_sites_are_the_listed_set(found) -> None:
    counted = Counter((file, site.function, site.callee) for file, site in found)
    assert counted == {key: count for key, (count, _what) in SITES.items()}


def test_no_site_passes_a_function_on(trees) -> None:
    assert {file: lines for file, tree in trees.items() if (lines := _handed_on(tree))} == {}


def test_a_default_only_call_sits_under_the_comparison(found) -> None:
    for file, site in found:
        key = (file, site.function, site.callee)
        assert site.default_only is (SITES[key][1] == DEFAULT_ONLY), key


def test_an_inner_site_is_reached_from_default_only_sites() -> None:
    inner = {function for (_file, function, _callee), (_n, what) in SITES.items() if what == INNER}
    assert inner == {"ensure_first_workspace"}
    for (_file, _function, callee), (_count, what) in SITES.items():
        if callee in inner:
            assert what in (DEFAULT_ONLY, INNER)


def test_a_preparing_call_hands_on_the_profile(trees, found) -> None:
    calls = [site for _file, site in found if site.callee == "_prepare_profile_workspace"]
    assert calls
    for site in calls:
        assert [ast.unparse(keyword) for keyword in site.call.keywords] == [
            "host_profile=host_profile"
        ]
        assert site.default_only is False

    (helper,) = (
        node
        for node in ast.walk(trees["api/routes/auth.py"])
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "_prepare_profile_workspace"
    )
    first = helper.body[1]  # after the docstring
    assert isinstance(first, ast.If)
    assert _is_default_comparison(first.test)
    assert [ast.unparse(statement) for statement in first.body] == ["return"]
    assert [
        (file, site.function) for file, site in found if site.callee == "ensure_profile_workspace"
    ] == [("api/routes/auth.py", "_prepare_profile_workspace")]


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        (
            "def f():\n"
            "    if host_profile == DEFAULT_PROFILE_ID:\n"
            "        ensure_first_workspace(db)\n",
            [("f", "ensure_first_workspace", True)],
        ),
        (
            "def f():\n"
            "    if host_profile == DEFAULT_PROFILE_ID:\n"
            "        pass\n"
            "    else:\n"
            "        ensure_first_workspace(db)\n",
            [("f", "ensure_first_workspace", False)],
        ),
        (
            "def f():\n    if host_profile != DEFAULT_PROFILE_ID:\n        ensure_first_workspace(db)",
            [("f", "ensure_first_workspace", False)],
        ),
        (
            "async def f():\n    await ensure_first_workspace(db)",
            [("f", "ensure_first_workspace", False)],
        ),
        (
            "def f():\n    def g():\n        service.ensure_personal_workspace(u)",
            [("g", "ensure_personal_workspace", False)],
        ),
        (
            "auth_module._prepare_profile_workspace(u)",
            [("<module>", "_prepare_profile_workspace", False)],
        ),
    ],
)
def test_the_walk_sees_a_site(source: str, expected: list[tuple[str, str, bool]]) -> None:
    sites = [(site.function, site.callee, site.default_only) for site in _sites(ast.parse(source))]
    assert sites == expected


@pytest.mark.parametrize(
    ("source", "lines"),
    [
        ("run(ensure_first_workspace)", [1]),
        ("run(service.ensure_personal_workspace, user)", [1]),
        ("from a import ensure_first_workspace as ensure", [1]),
        ("from a import ensure_first_workspace\n\nensure_first_workspace(db)", []),
        ("async def ensure_first_workspace(db): ...", []),
    ],
)
def test_the_walk_sees_a_function_passed_on(source: str, lines: list[int]) -> None:
    assert _handed_on(ast.parse(source)) == lines
