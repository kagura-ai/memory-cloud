"""Every action written to ``audit_logs`` is readable or reviewed (#3163).

The test walks ``backend/src`` (routes, services, auth, CLI, sync) for every
``AuditLog(...)`` and resolves its ``action`` to string literals: a literal, a
module constant (followed through imports), an enum member, a parameter
annotated with a ``Literal`` alias, a local variable assigned literals, an
f-string over those, or, for a helper's parameter, the arguments at every
call site of the helper (resolved the same way, recursively). A site whose
action cannot be resolved fails the test unless it is in ``REVIEWED_SITES``,
which names the actions it can write. Every resolved action must be listed in
``services.audit_log_catalog.AUDIT_ACTIONS`` (answered by
``GET /api/v1/admin/audit-logs``) or in ``EXCLUDED_ACTIONS``.

A new writer therefore turns this red until its action is listed: the MFA
enforcement's ``mfa_enrolment_required`` and the sign-in records of #3164
are expected to.
"""

from __future__ import annotations

import ast
import textwrap
from collections import defaultdict
from collections.abc import Iterable
from functools import cache
from pathlib import Path
from typing import get_args

import pytest

from models.sync_activity import SyncActivityAction
from services.audit_log_catalog import (
    AUDIT_ACTIONS,
    CREDENTIAL_REJECTED_ACTION,
    EXCLUDED_ACTIONS,
    OAUTH_TOKEN_ISSUED_ACTION,
    SIGN_IN_FAILED_ACTION,
    SIGN_IN_LOCKED_ACTION,
    SIGN_IN_SUCCEEDED_ACTION,
)

SRC = Path(__file__).resolve().parents[2] / "src"
_FUNC = (ast.FunctionDef, ast.AsyncFunctionDef)
_MAX_DEPTH = 12

# Sites whose action the walk cannot resolve, keyed by (module, function),
# with the actions each can write. Reviewed: keep the reason next to each.
REVIEWED_SITES: dict[tuple[str, str], frozenset[str]] = {
    # ``add_audit(action: str, ...)`` is called with many computed names
    # (``"sync.management." + action``); it raises ``ValueError`` for any
    # action outside ``sync_audit.ACTIONS`` before it writes.
    ("services.sync_audit", "add_audit"): frozenset(get_args(SyncActivityAction)),
    # ``_row(action=...)`` writes every sign-in row; its callers pass one of the
    # five sign-in action constants (#3164), carried on a queued attempt.
    ("services.sign_in_records", "_row"): frozenset(
        {
            SIGN_IN_SUCCEEDED_ACTION,
            SIGN_IN_FAILED_ACTION,
            SIGN_IN_LOCKED_ACTION,
            OAUTH_TOKEN_ISSUED_ACTION,
            CREDENTIAL_REJECTED_ACTION,
        }
    ),
}


class Unresolved(Exception):
    """The walk cannot name every action of a site."""


class Walker:
    """Resolves the ``action`` of each ``AuditLog(...)`` in a set of modules."""

    def __init__(self, modules: dict[str, ast.Module]) -> None:
        self.modules = modules
        self.parent: dict[ast.AST, ast.AST] = {}
        self.owner: dict[ast.AST, str] = {}
        self.assigns: dict[str, dict[str, ast.expr]] = defaultdict(dict)
        self.classes: dict[str, dict[str, ast.ClassDef]] = defaultdict(dict)
        self.imports: dict[str, dict[str, tuple[str, str]]] = defaultdict(dict)
        self.functions: dict[str, list[ast.AST]] = defaultdict(list)
        self.calls: dict[str, list[ast.Call]] = defaultdict(list)
        for name, tree in modules.items():
            for node in ast.walk(tree):
                self.owner[node] = name
                for child in ast.iter_child_nodes(node):
                    self.parent[child] = node
                if isinstance(node, ast.ImportFrom):
                    source = self._absolute(name, node.level, node.module)
                    for alias in node.names:
                        self.imports[name][alias.asname or alias.name] = (source, alias.name)
                elif isinstance(node, _FUNC):
                    self.functions[node.name].append(node)
                elif isinstance(node, ast.Call):
                    if isinstance(node.func, ast.Name):
                        self.calls[node.func.id].append(node)
                    elif isinstance(node.func, ast.Attribute):
                        self.calls[node.func.attr].append(node)
            for stmt in tree.body:
                if isinstance(stmt, ast.Assign):
                    for target in stmt.targets:
                        if isinstance(target, ast.Name):
                            self.assigns[name][target.id] = stmt.value
                elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
                    if stmt.value is not None:
                        self.assigns[name][stmt.target.id] = stmt.value
                elif isinstance(stmt, ast.ClassDef):
                    self.classes[name][stmt.name] = stmt

    @staticmethod
    def _absolute(module: str, level: int, target: str | None) -> str:
        if level == 0:
            return target or ""
        base = module.split(".")[:-level]
        return ".".join([*base, *(target.split(".") if target else [])])

    # --- the sites ---------------------------------------------------------------

    def _is_audit_log(self, func: ast.expr, module: str) -> bool:
        if isinstance(func, ast.Attribute):
            return func.attr == "AuditLog"
        if isinstance(func, ast.Name):
            if func.id == "AuditLog":
                return True
            return self.imports[module].get(func.id, ("", ""))[1] == "AuditLog"
        return False

    def sites(self) -> Iterable[tuple[str, str, int, ast.Call]]:
        """``(module, function, line, call)`` of every ``AuditLog(...)``."""
        for module, tree in self.modules.items():
            for node in ast.walk(tree):
                if isinstance(node, ast.Call) and self._is_audit_log(node.func, module):
                    func = self.enclosing_function(node)
                    yield module, func.name if func else "<module>", node.lineno, node

    def site_actions(self, call: ast.Call) -> set[str]:
        """The actions one site can write, or ``Unresolved``."""
        if any(kw.arg is None for kw in call.keywords) or call.args:
            raise Unresolved("AuditLog(...) with ** or positional arguments")
        action = next((kw.value for kw in call.keywords if kw.arg == "action"), None)
        if action is None:
            raise Unresolved("no action argument")
        module = self.owner[call]
        return self.resolve(action, module, self.enclosing_function(call), 0)

    # --- resolution --------------------------------------------------------------

    def enclosing_function(self, node: ast.AST) -> ast.AST | None:
        current = self.parent.get(node)
        while current is not None and not isinstance(current, _FUNC):
            current = self.parent.get(current)
        return current

    def _lookup(self, module: str, name: str, depth: int = 0) -> tuple[str, str, ast.AST]:
        if depth > _MAX_DEPTH:
            raise Unresolved(f"import chain of {module}.{name}")
        if name in self.assigns[module]:
            return module, "assign", self.assigns[module][name]
        if name in self.classes[module]:
            return module, "class", self.classes[module][name]
        if name in self.imports[module]:
            source, real = self.imports[module][name]
            if source in self.modules:
                return self._lookup(source, real, depth + 1)
        raise Unresolved(f"name {name} in {module}")

    def _enum_member(self, cls: ast.ClassDef, module: str, member: str) -> set[str]:
        for stmt in cls.body:
            if isinstance(stmt, ast.Assign) and any(
                isinstance(target, ast.Name) and target.id == member for target in stmt.targets
            ):
                return self.resolve(stmt.value, module, None, 0)
        raise Unresolved(f"enum member {cls.name}.{member}")

    def _literal_alias(self, annotation: ast.expr | None, module: str) -> set[str] | None:
        """The values of a parameter annotated with a ``Literal[...]`` alias."""
        if not isinstance(annotation, ast.Name):
            return None
        try:
            source, kind, node = self._lookup(module, annotation.id)
        except Unresolved:
            return None
        if kind != "assign" or not isinstance(node, ast.Subscript):
            return None
        if not (isinstance(node.value, ast.Name) and node.value.id == "Literal"):
            return None
        elements = node.slice.elts if isinstance(node.slice, ast.Tuple) else [node.slice]
        values: set[str] = set()
        for element in elements:
            values |= self.resolve(element, source, None, 0)
        return values

    @staticmethod
    def _parameters(func: ast.AST) -> list[ast.arg]:
        args = func.args  # type: ignore[attr-defined]
        return [*args.posonlyargs, *args.args, *args.kwonlyargs]

    def _local_values(self, func: ast.AST, name: str) -> list[ast.expr]:
        values: list[ast.expr] = []
        for node in ast.walk(func):
            if isinstance(node, ast.Assign):
                if any(isinstance(t, ast.Name) and t.id == name for t in node.targets):
                    values.append(node.value)
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                if node.target.id == name and node.value is not None:
                    values.append(node.value)
            elif isinstance(node, ast.For | ast.AsyncFor):
                if isinstance(node.target, ast.Name) and node.target.id == name:
                    values.append(ast.Starred(value=node.iter))
            elif isinstance(node, ast.NamedExpr) and node.target.id == name:
                values.append(node.value)
        return values

    def resolve(self, expr: ast.expr, module: str, func: ast.AST | None, depth: int) -> set[str]:
        """The string values ``expr`` can take, or ``Unresolved``."""
        if depth > _MAX_DEPTH:
            raise Unresolved("too deep")
        if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
            return {expr.value}
        if isinstance(expr, ast.IfExp):
            return self.resolve(expr.body, module, func, depth + 1) | self.resolve(
                expr.orelse, module, func, depth + 1
            )
        if isinstance(expr, ast.Starred):  # a loop over a literal collection
            if isinstance(expr.value, ast.Tuple | ast.List | ast.Set):
                values: set[str] = set()
                for element in expr.value.elts:
                    values |= self.resolve(element, module, func, depth + 1)
                return values
            raise Unresolved(f"loop over {ast.unparse(expr.value)}")
        if isinstance(expr, ast.JoinedStr):
            results = [""]
            for part in expr.values:
                if isinstance(part, ast.Constant) and isinstance(part.value, str):
                    results = [r + part.value for r in results]
                elif isinstance(part, ast.FormattedValue) and part.format_spec is None:
                    options = self.resolve(part.value, module, func, depth + 1)
                    results = [r + o for r in results for o in sorted(options)]
                else:
                    raise Unresolved("f-string part")
            return set(results)
        if isinstance(expr, ast.Name):
            if func is not None:
                parameters = {p.arg: p for p in self._parameters(func)}
                if expr.id in parameters:
                    alias = self._literal_alias(parameters[expr.id].annotation, module)
                    if alias is not None:
                        return alias
                    return self._resolve_parameter(func, module, expr.id, depth + 1)
                local = self._local_values(func, expr.id)
                if local:
                    values = set()
                    for value in local:
                        values |= self.resolve(value, module, func, depth + 1)
                    return values
            source, kind, node = self._lookup(module, expr.id)
            if kind != "assign":
                raise Unresolved(f"{expr.id} is a class")
            return self.resolve(node, source, None, depth + 1)  # type: ignore[arg-type]
        if isinstance(expr, ast.Attribute):
            if expr.attr == "value":
                return self.resolve(expr.value, module, func, depth + 1)
            if not isinstance(expr.value, ast.Name):
                raise Unresolved(f"attribute {ast.unparse(expr)}")
            if func is not None and expr.value.id in {p.arg for p in self._parameters(func)}:
                raise Unresolved(f"attribute of a parameter: {ast.unparse(expr)}")
            source, kind, node = self._lookup(module, expr.value.id)
            if kind != "class":
                raise Unresolved(f"attribute {ast.unparse(expr)}")
            return self._enum_member(node, source, expr.attr)  # type: ignore[arg-type]
        raise Unresolved(f"expression {ast.unparse(expr)}")

    def _call_sites(self, func: ast.AST, module: str) -> list[ast.Call]:
        name = func.name  # type: ignore[attr-defined]
        is_method = isinstance(self.parent.get(func), ast.ClassDef)
        unique = len(self.functions[name]) == 1
        sites: list[ast.Call] = []
        for call in self.calls[name]:
            caller = self.owner[call]
            target = call.func
            if isinstance(target, ast.Name):
                imported = self.imports[caller].get(name, ("", ""))[0] == module
                if not is_method and (caller == module or imported):
                    sites.append(call)
            elif isinstance(target, ast.Attribute):
                own = (
                    caller == module
                    and isinstance(target.value, ast.Name)
                    and target.value.id in {"self", "cls"}
                )
                if unique or own:
                    sites.append(call)
        return sites

    def _argument(self, call: ast.Call, func: ast.AST, name: str) -> tuple[ast.expr, bool]:
        """The expression bound to ``name`` at ``call``; True when it is the default."""
        for keyword in call.keywords:
            if keyword.arg == name:
                return keyword.value, False
            if keyword.arg is None:
                raise Unresolved("** at a call site")
        args = func.args  # type: ignore[attr-defined]
        positional = [p.arg for p in (*args.posonlyargs, *args.args)]
        if isinstance(self.parent.get(func), ast.ClassDef) and positional[:1] in (
            ["self"],
            ["cls"],
        ):
            positional = positional[1:]
        if name in positional:
            index = positional.index(name)
            if any(isinstance(arg, ast.Starred) for arg in call.args[: index + 1]):
                raise Unresolved("* at a call site")
            if index < len(call.args):
                return call.args[index], False
        defaults = dict(
            zip(
                reversed([p.arg for p in (*args.posonlyargs, *args.args)]),
                reversed(args.defaults),
                strict=False,
            )
        )
        for parameter, default in zip(args.kwonlyargs, args.kw_defaults, strict=True):
            if default is not None:
                defaults[parameter.arg] = default
        if name in defaults:
            return defaults[name], True
        raise Unresolved(f"no argument for {name}")

    def _resolve_parameter(self, func: ast.AST, module: str, name: str, depth: int) -> set[str]:
        sites = self._call_sites(func, module)
        if not sites:
            raise Unresolved(f"no call site of {module}.{func.name}")  # type: ignore[attr-defined]
        values: set[str] = set()
        for call in sites:
            argument, is_default = self._argument(call, func, name)
            if is_default:
                values |= self.resolve(argument, module, None, depth + 1)
            else:
                caller = self.owner[call]
                values |= self.resolve(argument, caller, self.enclosing_function(call), depth + 1)
        return values


def _parse(root: Path) -> dict[str, ast.Module]:
    modules: dict[str, ast.Module] = {}
    for path in sorted(root.rglob("*.py")):
        name = ".".join(path.relative_to(root).with_suffix("").parts).removesuffix(".__init__")
        modules[name] = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    return modules


@cache
def _written() -> tuple[dict[tuple[str, str, int], frozenset[str]], list[str]]:
    """The actions of every site in ``backend/src``, and the unresolved sites."""
    walker = Walker(_parse(SRC))
    resolved: dict[tuple[str, str, int], frozenset[str]] = {}
    unresolved: list[str] = []
    for module, function, line, call in walker.sites():
        try:
            resolved[module, function, line] = frozenset(walker.site_actions(call))
        except Unresolved as reason:
            if (module, function) in REVIEWED_SITES:
                resolved[module, function, line] = REVIEWED_SITES[module, function]
            else:
                unresolved.append(f"{module}:{line} ({function}): {reason}")
    return resolved, unresolved


# --- backend/src -----------------------------------------------------------------------


def test_the_walk_finds_the_writers() -> None:
    """A sanity floor: the walk sees the writers it is meant to check."""
    resolved, _ = _written()
    modules = {module for module, _, _ in resolved}
    for module in (
        "api.routes.admin",
        "api.routes.admin_audit_logs",
        "auth.programmatic_workspace_auth",
        "services.sync_audit",
        "services.audit_rows",
        "services.signup_gate_service",
        "cli.reprocess_erasures",
        "cli.transfer_context_creator",
    ):
        assert module in modules, module
    assert len(resolved) >= 50


def test_every_writer_site_resolves_or_is_reviewed() -> None:
    _, unresolved = _written()
    assert unresolved == [], "\n".join(unresolved)


def test_every_reviewed_site_still_exists() -> None:
    resolved, _ = _written()
    present = {(module, function) for module, function, _ in resolved}
    assert set(REVIEWED_SITES) <= present


def test_every_written_action_is_listed_or_excluded() -> None:
    resolved, _ = _written()
    missing = {
        f"{action} ({module}:{line})"
        for (module, _, line), actions in resolved.items()
        for action in actions
        if action not in AUDIT_ACTIONS and action not in EXCLUDED_ACTIONS
    }
    assert missing == set(), sorted(missing)


def test_every_listed_or_excluded_action_has_a_writer() -> None:
    """A renamed or removed action leaves no stale entry behind."""
    resolved, _ = _written()
    written = set().union(*resolved.values())
    assert set(AUDIT_ACTIONS) - written == set()
    assert set(EXCLUDED_ACTIONS) - written == set()
    assert set(AUDIT_ACTIONS).isdisjoint(EXCLUDED_ACTIONS)


# --- the walk fails closed --------------------------------------------------------------


def _walk(**sources: str) -> Walker:
    return Walker({name: ast.parse(textwrap.dedent(text)) for name, text in sources.items()})


def _actions(walker: Walker) -> list[set[str] | str]:
    answers: list[set[str] | str] = []
    for _, _, _, call in walker.sites():
        try:
            answers.append(walker.site_actions(call))
        except Unresolved:
            answers.append("unresolved")
    return answers


def test_literals_constants_enums_and_helpers_resolve() -> None:
    walker = _walk(
        consts="""
            from enum import StrEnum
            from typing import Literal
            NAME = "from_constant"
            Kind = Literal["a", "b"]
            class Event(StrEnum):
                DONE = "enum_value"
        """,
        writer="""
            from consts import NAME, Event, Kind
            def direct(db):
                db.add(AuditLog(action="literal"))
                db.add(AuditLog(action=NAME))
                db.add(AuditLog(action=Event.DONE.value))
            def by_enum(db, event):
                db.add(AuditLog(action=event.value))
            def by_alias(db, kind: Kind):
                db.add(AuditLog(action=f"thing.{kind}"))
            def helper(db, action, other="x"):
                db.add(AuditLog(action=action))
            def callers(db, flag):
                helper(db, "first")
                helper(db, action=NAME if flag else "second")
                by_enum(db, Event.DONE)
        """,
    )
    assert _actions(walker) == [
        {"literal"},
        {"from_constant"},
        {"enum_value"},
        {"enum_value"},  # ``event.value``: the enum member its call site passes
        {"thing.a", "thing.b"},
        {"first", "from_constant", "second"},
    ]


@pytest.mark.parametrize(
    "body",
    [
        # an f-string over an unresolvable value
        "def f(db, row):\n    db.add(AuditLog(action=f'x.{row.kind}'))",
        # a helper parameter no call site passes
        "def f(db, action):\n    db.add(AuditLog(action=action))",
        # a call site passing a value read at run time (one module of two
        # functions: the two literals are one string)
        (
            "def f(db, action):\n    db.add(AuditLog(action=action))\n"
            "def g(db, row):\n    f(db, row.action)"
        ),
        # ** at a call site
        "def f(db, action):\n    db.add(AuditLog(action=action))\ndef g(db, kw):\n    f(db, **kw)",
        # a computed name
        "def f(db, a):\n    db.add(AuditLog(action='x.' + a))\ndef g(db):\n    f(db, 'y')",
        # no action argument, or a spread
        "def f(db, kw):\n    db.add(AuditLog(**kw))",
        "def f(db):\n    db.add(AuditLog(resource='r'))",
        # an aliased import of the model
        "from models.auth import AuditLog as Row\ndef f(db, a):\n    db.add(Row(action=a))",
        # a name bound nowhere
        "def f(db):\n    db.add(AuditLog(action=UNKNOWN))",
        # an attribute of a parameter other than ``.value``
        "def f(db, row):\n    db.add(AuditLog(action=row.kind))\ndef g(db, r):\n    f(db, r)",
    ],
)
def test_an_indirect_writer_is_unresolved(body: str) -> None:
    walker = _walk(writer=body)
    answers = _actions(walker)
    assert answers and set(map(str, answers)) == {"unresolved"}, answers
