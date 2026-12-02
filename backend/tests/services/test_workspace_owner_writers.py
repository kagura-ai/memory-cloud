"""Writers of a workspace's owner, ownership epoch and deletion mark lock its row FOR UPDATE (#3075).

A synchronization activity read holds the workspace row ``FOR KEY SHARE``. That
conflicts only with ``FOR UPDATE`` and ``DELETE``: a plain ``UPDATE`` of the row
passes it. The documented exclusions of an open read (ownership transfer,
ownership-epoch change, deletion) therefore hold because each of these writers
locks the row with ``lock_workspace_for_update`` before it writes. This test
pins the writers of ``ownership_epoch``, ``owner_user_id`` and ``deleted_at`` on
a workspace to the reviewed functions; a new one locks the row first and is
added here. Raw SQL is outside this scan.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

_SRC = Path(__file__).resolve().parents[2] / "src"
_COLUMNS = {"ownership_epoch", "owner_user_id", "deleted_at"}

# (file, function): each locks the workspace row FOR UPDATE before the write
# (``_apply_force_transfer``'s callers hold that lock, per its docstring).
_ALLOWED = {
    ("services/workspace_ownership_service.py", "transfer_ownership"),
    ("services/workspace_ownership_service.py", "_apply_force_transfer"),
    ("services/account_erasure_service.py", "_handle_owned_workspaces"),
    ("services/workspace_service.py", "delete_workspace"),
}

# A name that holds a workspace row: by its own name, or by what it was bound to.
_WORKSPACE_NAME = re.compile(r"(^|_)(ws|workspace)$")
_WORKSPACE_CALL = re.compile(r"lock_\w*workspace|workspace\w*_for_update|(^|_)get_workspace$")


def _call_name(node: ast.Call) -> str:
    func = node.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return ""


def _mentions_workspace(node: ast.AST | None) -> bool:
    if node is None:
        return False
    for child in ast.walk(node):
        if isinstance(child, ast.Name) and child.id == "Workspace":
            return True
        if isinstance(child, ast.Call) and _WORKSPACE_CALL.search(_call_name(child)):
            return True
    return False


def _bound_names(target: ast.AST) -> list[str]:
    if isinstance(target, ast.Name):
        return [target.id]
    if isinstance(target, (ast.Tuple, ast.List)):
        return [name for element in target.elts for name in _bound_names(element)]
    return []


def _workspace_names(function: ast.AsyncFunctionDef | ast.FunctionDef) -> set[str]:
    names = set()
    arguments = function.args
    for argument in [*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs]:
        if _mentions_workspace(argument.annotation):
            names.add(argument.arg)
    for node in ast.walk(function):
        if isinstance(node, ast.Assign) and _mentions_workspace(node.value):
            for target in node.targets:
                names.update(_bound_names(target))
        elif isinstance(node, ast.AnnAssign) and (
            _mentions_workspace(node.annotation) or _mentions_workspace(node.value)
        ):
            names.update(_bound_names(node.target))
        elif isinstance(node, (ast.For, ast.AsyncFor)) and _mentions_workspace(node.iter):
            names.update(_bound_names(node.target))
    return names


def _is_workspace(node: ast.AST, names: set[str]) -> bool:
    return isinstance(node, ast.Name) and (
        node.id in names or bool(_WORKSPACE_NAME.search(node.id))
    )


def _values_columns(call: ast.Call) -> set[str]:
    columns = {keyword.arg for keyword in call.keywords if keyword.arg}
    for argument in call.args:
        if isinstance(argument, ast.Dict):
            columns.update(
                key.value
                for key in argument.keys
                if isinstance(key, ast.Constant) and isinstance(key.value, str)
            )
    return columns & _COLUMNS


def _chain_root(node: ast.AST) -> ast.Call | None:
    """The innermost call of a method chain (``update(Workspace)`` in ``update(Workspace).where().values()``)."""
    current = node
    while isinstance(current, ast.Call) and isinstance(current.func, ast.Attribute):
        current = current.func.value
    return current if isinstance(current, ast.Call) else None


def _targets_workspace_table(call: ast.Call) -> bool:
    root = _chain_root(call)
    return (
        root is not None
        and _call_name(root) in {"update", "insert", "pg_insert"}
        and any(
            isinstance(argument, ast.Name) and argument.id == "Workspace" for argument in root.args
        )
    )


def _writes(function: ast.AsyncFunctionDef | ast.FunctionDef) -> list[tuple[int, str]]:
    names = _workspace_names(function)
    found = []
    for node in ast.walk(function):
        targets: list[ast.AST] = []
        if isinstance(node, ast.Assign):
            targets = list(node.targets)
        elif isinstance(node, (ast.AugAssign, ast.AnnAssign)):
            targets = [node.target]
        flat: list[ast.AST] = []
        for target in targets:
            flat.extend(target.elts if isinstance(target, (ast.Tuple, ast.List)) else [target])
        for target in flat:
            if (
                isinstance(target, ast.Attribute)
                and target.attr in _COLUMNS
                and _is_workspace(target.value, names)
            ):
                found.append((node.lineno, ast.unparse(target)))
        if not isinstance(node, ast.Call):
            continue
        name = _call_name(node)
        if (
            name == "setattr"
            and len(node.args) >= 2
            and isinstance(node.args[1], ast.Constant)
            and node.args[1].value in _COLUMNS
            and _is_workspace(node.args[0], names)
        ):
            found.append((node.lineno, ast.unparse(node)))
        elif name == "values" and _targets_workspace_table(node) and _values_columns(node):
            found.append((node.lineno, "values(" + ", ".join(sorted(_values_columns(node))) + ")"))
        elif name == "on_conflict_do_update" and _targets_workspace_table(node):
            for keyword in node.keywords:
                if keyword.arg == "set_" and (
                    isinstance(keyword.value, ast.Dict)
                    and {key.value for key in keyword.value.keys if isinstance(key, ast.Constant)}
                    & _COLUMNS
                ):
                    found.append((node.lineno, "on_conflict_do_update(set_=...)"))
    return found


def _all_writers() -> dict[tuple[str, str], list[tuple[int, str]]]:
    writers: dict[tuple[str, str], list[tuple[int, str]]] = {}
    for path in sorted(_SRC.rglob("*.py")):
        relative = str(path.relative_to(_SRC))
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for function in ast.walk(tree):
            if isinstance(function, (ast.AsyncFunctionDef, ast.FunctionDef)):
                writes = _writes(function)
                if writes:
                    writers.setdefault((relative, function.name), []).extend(writes)
    return writers


def test_workspace_owner_epoch_and_deletion_writers_are_the_reviewed_ones() -> None:
    writers = _all_writers()
    unexpected = {key: writes for key, writes in writers.items() if key not in _ALLOWED}
    assert unexpected == {}, (
        "A new writer of a workspace's ownership_epoch, owner_user_id or deleted_at locks "
        "the row with lock_workspace_for_update first, or synchronization activity reads "
        "(FOR KEY SHARE) are not excluded by it; then add it to _ALLOWED. "
        f"Found: {unexpected}"
    )
    # The scan is not vacuous: every reviewed writer is still found.
    assert set(writers) == _ALLOWED, sorted(set(writers) ^ _ALLOWED)


def test_the_scan_does_not_count_other_models_or_references() -> None:
    sample = ast.parse(
        "async def f(db, user_id, context):\n"
        "    context.deleted_at = now\n"
        "    update(APIKey).values(user_id=Workspace.owner_user_id)\n"
        "    update(Agent).values(owner_user_id=Workspace.owner_user_id)\n"
    )
    function = sample.body[0]
    assert isinstance(function, ast.AsyncFunctionDef)
    assert _writes(function) == []


def test_the_scan_counts_each_kind_of_workspace_write() -> None:
    sample = ast.parse(
        "async def f(db, row: Workspace, wid):\n"
        "    locked = await lock_workspace_for_update(db, wid)\n"
        "    locked.owner_user_id = 'u'\n"
        "    row.ownership_epoch += 1\n"
        "    a, row.deleted_at = 1, now\n"
        "    setattr(locked, 'deleted_at', now)\n"
        "    update(Workspace).where(Workspace.id == wid).values(ownership_epoch=2)\n"
        "    update(Workspace).values({'owner_user_id': 'u'})\n"
        "    insert(Workspace).values(id=wid).on_conflict_do_update(set_={'deleted_at': now})\n"
    )
    function = sample.body[0]
    assert isinstance(function, ast.AsyncFunctionDef)
    assert len(_writes(function)) == 7, _writes(function)
