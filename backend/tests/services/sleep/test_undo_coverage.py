"""#3245: every Sleep action type has an undo handler or is exempt by name.

Walks ``backend/src/services/sleep/*.py`` for every ``add_action(...)`` call and
every direct ``SleepAction(...)`` construction and resolves its
``action_type`` through the AST: a string literal, or a module-level constant
assigned a literal. Any other expression fails unless its call site is in
:data:`_ALLOWLIST`, which names the values it can carry. Each value must be a
key of ``_UNDO_HANDLERS`` or in ``NOT_UNDONE_ACTION_TYPES``, so a new action
type cannot be silently skipped by ``rollback_sleep_run``.
"""

from __future__ import annotations

import ast
from pathlib import Path

from mcp_server.tools.sleep import _UNDO_HANDLERS, NOT_UNDONE_ACTION_TYPES

SLEEP_SRC = Path(__file__).resolve().parents[3] / "src" / "services" / "sleep"

# (file, enclosing function) -> the action types that call site can write.
_ALLOWLIST: dict[tuple[str, str], frozenset[str]] = {
    # ``_record_action(..., action_type, ...)``: the phase records promotions only.
    ("consolidation.py", "_record_action"): frozenset({"promote"}),
    # The reporter's own ``add_action`` builds the row from its argument.
    ("reporter.py", "add_action"): frozenset(),
}


def _module_constants(tree: ast.Module) -> dict[str, str]:
    out: dict[str, str] = {}
    for node in tree.body:
        targets: list[ast.expr] = []
        value: ast.expr | None = None
        if isinstance(node, ast.Assign):
            targets, value = list(node.targets), node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets, value = [node.target], node.value
        if isinstance(value, ast.Constant) and isinstance(value.value, str):
            for target in targets:
                if isinstance(target, ast.Name):
                    out[target.id] = value.value
    return out


def _action_type_arg(call: ast.Call, *, positional_index: int) -> ast.expr | None:
    for keyword in call.keywords:
        if keyword.arg == "action_type":
            return keyword.value
    if len(call.args) > positional_index:
        return call.args[positional_index]
    return None


def _call_name(call: ast.Call) -> str | None:
    func = call.func
    if isinstance(func, ast.Attribute):
        return func.attr
    if isinstance(func, ast.Name):
        return func.id
    return None


def _sites() -> list[tuple[str, str, ast.expr | None]]:
    """(file, enclosing function, the action_type expression) per write."""
    sites: list[tuple[str, str, ast.expr | None]] = []
    for path in sorted(SLEEP_SRC.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for func in ast.walk(tree):
            if not isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for node in ast.walk(func):
                if not isinstance(node, ast.Call):
                    continue
                name = _call_name(node)
                if name == "add_action":
                    # add_action(report_id, phase, action_type, ...)
                    sites.append((path.name, func.name, _action_type_arg(node, positional_index=2)))
                elif name == "SleepAction":
                    sites.append(
                        (path.name, func.name, _action_type_arg(node, positional_index=99))
                    )
    # A call in a nested function is seen from its outer function too: keep
    # the innermost one only.
    seen: dict[int, tuple[str, str, ast.expr | None]] = {}
    for site in sites:
        seen[id(site[2])] = site
    return list(seen.values())


def _resolved() -> dict[tuple[str, str], set[str]]:
    out: dict[tuple[str, str], set[str]] = {}
    constants = {
        path.name: _module_constants(ast.parse(path.read_text(encoding="utf-8")))
        for path in SLEEP_SRC.glob("*.py")
    }
    unresolved: list[tuple[str, str, str]] = []
    for file, func, expr in _sites():
        key = (file, func)
        values = out.setdefault(key, set())
        if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
            values.add(expr.value)
        elif isinstance(expr, ast.Name) and expr.id in constants[file]:
            values.add(constants[file][expr.id])
        elif key in _ALLOWLIST:
            values.update(_ALLOWLIST[key])
        else:
            unresolved.append((file, func, ast.unparse(expr) if expr is not None else "<none>"))
    assert unresolved == [], (
        "an action_type the test cannot resolve: use a literal or a module constant, "
        f"or allowlist the call site with the values it can carry: {unresolved}"
    )
    return out


def test_every_action_type_is_undone_or_exempt() -> None:
    written = set().union(*_resolved().values())
    missing = sorted(written - set(_UNDO_HANDLERS) - NOT_UNDONE_ACTION_TYPES)
    assert missing == []


def test_the_scan_sees_the_known_writers() -> None:
    written = set().union(*_resolved().values())
    assert {
        "create_edge",
        "merge",
        "update_importance",
        "promote",
        "purge",
        "index_related",
        "apply_supersede",
        "undo_merge",
        "lane_pick",
        "lane_evict",
        "lane_ask",
        "bundle_write",
        "bundle_drop",
    } <= written


def test_the_exempt_set_is_not_also_undone() -> None:
    assert NOT_UNDONE_ACTION_TYPES == {"purge", "undo_merge", "lane_evict", "bundle_drop"}
    assert not NOT_UNDONE_ACTION_TYPES & set(_UNDO_HANDLERS)


def test_a_question_is_undone_and_an_eviction_is_not() -> None:
    """#3245: ``lane_ask`` is undone (an open question the run asked is
    withdrawn, an answered one stands); ``lane_evict`` is left in place."""
    assert "lane_ask" in _UNDO_HANDLERS
    assert "lane_evict" in NOT_UNDONE_ACTION_TYPES


def test_an_unresolvable_expression_fails(tmp_path, monkeypatch) -> None:
    import tests.services.sleep.test_undo_coverage as me

    (tmp_path / "phase.py").write_text(
        "async def f(reporter, kind):\n    await reporter.add_action(1, 'p', kind)\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(me, "SLEEP_SRC", tmp_path)
    try:
        me._resolved()
    except AssertionError as exc:
        assert "phase.py" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("an unresolved action_type passed")
