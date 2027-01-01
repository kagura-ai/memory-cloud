"""The callers of ``find_active_oauth_token`` under ``src`` (#3408).

Two functions look up an OAuth access token, and each hands on the host profile
it was given: ``host_profile=host_profile`` and no other keyword. The function
is imported by one module, under its own name, and is passed nowhere as a value.
"""

from __future__ import annotations

import ast
from pathlib import Path

NAME = "find_active_oauth_token"
_BACKEND_SRC = Path(__file__).resolve().parents[2] / "src"


def _is_named(node: ast.AST) -> bool:
    return (isinstance(node, ast.Name) and node.id == NAME) or (
        isinstance(node, ast.Attribute) and node.attr == NAME
    )


def _hands_on_the_profile(call: ast.Call) -> bool:
    if len(call.keywords) != 1:
        return False
    keyword = call.keywords[0]
    return (
        keyword.arg == "host_profile"
        and isinstance(keyword.value, ast.Name)
        and keyword.value.id == "host_profile"
    )


def _uses(tree: ast.AST) -> tuple[list[tuple[str, bool]], list[str], int]:
    """The calls ``(function, hands on the profile)``, the imports, the other uses."""
    calls: list[tuple[str, bool]] = []
    callees: set[int] = set()

    def visit(node: ast.AST, scope: list[str]) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                visit(child, [*scope, child.name])
                continue
            if isinstance(child, ast.Call) and _is_named(child.func):
                callees.add(id(child.func))
                calls.append((".".join(scope), _hands_on_the_profile(child)))
            visit(child, scope)

    visit(tree, [])
    imports = [
        alias.asname or alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
        for alias in node.names
        if alias.name == NAME
    ]
    others = sum(1 for node in ast.walk(tree) if _is_named(node) and id(node) not in callees)
    return calls, imports, others


def test_two_functions_call_it_and_hand_on_the_profile() -> None:
    calls: list[tuple[str, str, bool]] = []
    imports: list[tuple[str, str]] = []
    values: list[str] = []
    for path in sorted(_BACKEND_SRC.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        if NAME not in text:
            continue
        rel = path.relative_to(_BACKEND_SRC).as_posix()
        found, imported, others = _uses(ast.parse(text))
        calls.extend((rel, *call) for call in found)
        imports.extend((rel, name) for name in imported)
        values.extend([rel] * others)
    assert calls == [
        ("auth/oauth2_bearer.py", "verify_oauth_bearer_token", True),
        ("mcp_server/auth.py", "_verify_oauth2_token", True),
    ]
    assert imports == [("mcp_server/auth.py", NAME)]
    assert values == []


def test_the_walk_sees_a_call_in_another_form() -> None:
    sample = (
        "from auth.oauth2_bearer import find_active_oauth_token as lookup\n"
        "async def good(token, db, host_profile):\n"
        "    return await find_active_oauth_token(token, db, host_profile=host_profile)\n"
        "async def without(token, db):\n"
        "    return await find_active_oauth_token(token, db)\n"
        "async def literal(token, db):\n"
        "    return await bearer.find_active_oauth_token(token, db, host_profile='default')\n"
        "async def one_more(token, db, host_profile):\n"
        "    return await find_active_oauth_token(token, db=db, host_profile=host_profile)\n"
        "def value():\n"
        "    return run(find_active_oauth_token)\n"
    )
    assert _uses(ast.parse(sample)) == (
        [("good", True), ("without", False), ("literal", False), ("one_more", False)],
        ["lookup"],
        1,
    )
