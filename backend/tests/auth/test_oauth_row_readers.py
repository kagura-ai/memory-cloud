"""Every lookup of a code or a token by its value compares the host profile (#3407).

A walk over the two files that look a row up by a value the client presents.
A new lookup fails the first test until it is in the table.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator
from pathlib import Path

import auth

SRC = Path(auth.__file__).parents[1]
FILES = ("auth/oauth2_server.py", "api/routes/oauth.py")
MODELS = ("OAuth2AuthorizationCode", "OAuth2DeviceCode", "OAuth2Token")
_VALUE_KEYWORDS = {"code", "device_code", "user_code"}
_VALUE_COLUMNS = {"OAuth2Token.access_token", "OAuth2Token.refresh_token"}

#: The function that looks a row up -> its comparisons of the host profile.
LOOKUPS = {
    ("auth/oauth2_server.py", "AuthorizationCodeGrant.query_authorization_code"): 1,
    ("auth/oauth2_server.py", "RefreshTokenGrant.authenticate_refresh_token"): 1,
    ("auth/oauth2_server.py", "DeviceAuthorizationGrant.query_device_credential"): 1,
    ("auth/oauth2_server.py", "DeviceAuthorizationGrant.query_user_grant"): 1,
    ("api/routes/oauth.py", "device_verify._sync"): 1,
    ("api/routes/oauth.py", "_confirm_device_sync"): 1,
    ("api/routes/oauth.py", "introspect_token._sync"): 1,
    ("api/routes/oauth.py", "oauth_revoke._sync"): 1,
}

_Scope = ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef


def _tree(file: str) -> ast.Module:
    return ast.parse((SRC / file).read_text(encoding="utf-8"))


def _functions(node: ast.AST, prefix: str = "") -> Iterator[tuple[str, ast.AST]]:
    """Every function with its qualified name."""
    for child in ast.iter_child_nodes(node):
        name = prefix
        if isinstance(child, _Scope):
            name = f"{prefix}.{child.name}" if prefix else child.name
            if not isinstance(child, ast.ClassDef):
                yield name, child
        yield from _functions(child, name)


def _own(function: ast.AST) -> Iterator[ast.AST]:
    """The nodes of a function without those of the functions inside it."""
    for child in ast.iter_child_nodes(function):
        if not isinstance(child, _Scope):
            yield child
            yield from _own(child)


def _method_calls(nodes: Iterator[ast.AST] | list[ast.AST], method: str) -> list[ast.Call]:
    return [
        node
        for node in nodes
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == method
    ]


def _looks_up(nodes: list[ast.AST]) -> bool:
    by_keyword = any(
        keyword.arg in _VALUE_KEYWORDS
        for call in _method_calls(nodes, "filter_by")
        for keyword in call.keywords
    )
    by_column = any(
        ast.unparse(call.func).removesuffix(".in_") in _VALUE_COLUMNS
        for call in _method_calls(nodes, "in_")
    )
    return by_keyword or by_column


def test_every_lookup_of_a_row_by_its_value_compares_the_profile() -> None:
    found: dict[tuple[str, str], int] = {}
    for file in FILES:
        for name, function in _functions(_tree(file)):
            nodes = list(_own(function))
            if _looks_up(nodes):
                found[file, name] = len(_method_calls(nodes, "is_not_distinct_from"))
    assert found == LOOKUPS


def test_both_reads_of_a_refresh_use_the_one_comparison() -> None:
    functions = dict(_functions(_tree("auth/oauth2_server.py")))
    nodes = list(_own(functions["RefreshTokenGrant.authenticate_refresh_token"]))
    reads = [call for call in _method_calls(nodes, "filter") if len(call.args) == 2]
    assert [ast.unparse(call.args[1]) for call in reads] == ["within", "within"]


def test_the_comparison_has_one_form() -> None:
    for file in FILES:
        nodes = list(ast.walk(_tree(file)))
        for call in _method_calls(nodes, "is_not_distinct_from"):
            assert not call.keywords
            (argument,) = call.args
            assert isinstance(argument, ast.Call)
            assert ast.unparse(argument.func) == "stored_profile"
        for node in nodes:
            if isinstance(node, ast.Compare):
                assert ast.unparse(node.left) not in {f"{model}.host_profile" for model in MODELS}
            if isinstance(node, ast.Attribute):
                assert node.attr != "host_profile_id"
