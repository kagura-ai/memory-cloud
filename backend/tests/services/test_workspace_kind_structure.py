"""Every read of the workspaces an account owns says what it does with the kind (#3383).

A workspace of a host profile (``services.workspace_kind``) is outside
everything that counts or selects an account's standard workspaces. The scan
finds each comparison on ``Workspace.owner_user_id`` under ``backend/src`` and
``SITES`` classifies it per function: it carries the predicate, or it is about
every kind for a written reason. A new comparison fails until it is classified.
The scan matches the name ``Workspace``: a comparison through an alias is
outside it.

A second scan finds each hand-written NULL test on an attribute named
``host_profile_id``, whatever object it is read from: only the kind module and
the sites of ``KIND_TESTS`` spell one. A comparison with a profile id is not a
kind test. Raw SQL text and a truth test (``if ws.host_profile_id``) are
outside that scan.

Three more scans (#3394) keep the kind in one module: every read of an
attribute named ``host_profile_id`` (``KIND_READS``), every use of the two kind
constants and every comparison or ``match`` of a ``.kind`` with their values
(``KIND_NAMES``), and every call of a restricted-operation check, which names
its action as a literal and is listed in a ``restricted_sites_*.py`` module of
this folder. A ``.kind`` copied to a variable before it is compared, and a check
imported under another name, are outside them. Who asks for the kind or raises
its errors without one of these checks is in ``test_profile_row_readers.py``.
No database.
"""

from __future__ import annotations

import ast
import importlib
from collections import defaultdict
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, get_args

import pytest
from sqlalchemy.dialects import postgresql

from api.routes import me_workspaces
from models.auth import User
from services.workspace_kind import RESTRICTED_ACTIONS
from services.workspace_slots import suspension_in_force
from utils.plan_resolver import owned_live_workspace

SRC_ROOT = Path(__file__).resolve().parents[2] / "src"

STANDARD = "standard"  # the statement carries the kind predicate
CARRIERS = {"is_standard", "owned_live_workspace", "suspension_in_force"}

_ACCESS = "Access to a workspace the caller owns, whatever its kind."
_POLICY = (
    "Owning a live workspace of either kind puts the account in the scope of the "
    "admins mode; narrowing it is a separate decision."
)
_DELETION = "Every owned workspace goes with the account or is handed on, whatever its kind."
_SOMEONE_ELSES = "A != comparison: the row's workspace belongs to someone else."

# (file, function) -> (comparisons on ``Workspace.owner_user_id``, verdict).
# STANDARD: the function calls one of CARRIERS. Anything else is the reason
# the kind is not consulted there. A new read of the workspaces an account
# owns uses ``owned_live_workspace``; a new entry here needs a reason.
# One entry per line.
# fmt: off
SITES: dict[tuple[str, str], tuple[int, str]] = {
    ("api/routes/admin.py", "get_user_detail"): (1, "Lists every live workspace the user owns, each with its kind; profile_workspaces counts the others."),
    ("api/routes/admin_plans.py", "list_workspaces_with_plans"): (1, "An operator's owner filter over the list of every live workspace, not a count of what an account owns."),
    ("api/routes/me_workspaces.py", "_eligibility"): (1, STANDARD),
    ("auth/api_keys.py", "key_owner_holds_workspace"): (1, _ACCESS),
    ("auth/sign_in_policy.py", "count_in_scope_without_factor"): (1, _POLICY),
    ("auth/sign_in_policy.py", "load_account_state"): (1, _POLICY),
    ("cli/create_admin.py", "_leftover_owned_workspaces"): (1, "Rows left under an id that has no account, whatever their kind."),
    ("cli/delete_admin.py", "_delete_solo_admin"): (1, _DELETION),
    ("cli/delete_admin.py", "_owned_workspaces"): (1, _DELETION),
    ("cli/sign_in_status.py", "load_accounts"): (1, _POLICY),
    ("services/account_erasure_service.py", "_delete_postgres"): (2, _DELETION),
    ("services/account_erasure_service.py", "_list_owned_workspaces"): (1, _DELETION),
    ("services/account_erasure_service.py", "_lock_live_owned_workspaces_nowait"): (1, _DELETION),
    ("services/account_erasure_service.py", "_lock_owned_workspaces"): (1, _DELETION),
    ("services/billing_contract.py", "owned_workspaces_under_contract"): (1, "Every contract of the account must end before it goes, whatever the workspace."),
    ("services/connector_contexts.py", "reown_connector_contexts"): (1, _SOMEONE_ELSES),
    ("services/connector_key_ownership.py", "_not_owned_by"): (1, _SOMEONE_ELSES),
    ("services/daily_limit_reset.py", "use_daily_limit_reset"): (1, "The owner guard of one UPDATE; applies_to decided the kind before it."),
    ("services/memory_health_service.py", "_resolve_caller_scope"): (1, _ACCESS),
    ("services/profile_workspace.py", "_profile_workspaces"): (1, "The one workspace of an owner and a host profile, soft-deleted rows included (#3384): not a count for the allowance."),
    ("services/profile_workspace.py", "owned_profile_workspace_id"): (1, "The live workspace of one owner and one host profile, for a session of that profile (#3400): not a count for the allowance."),
    ("services/referral_notifications.py", "_credited_workspace"): (1, "The one workspace a grant already credits; placement never picks a workspace of a host profile."),
    ("services/user_deletion_service.py", "delete_user_rows"): (4, _DELETION),
    ("services/user_deletion_service.py", "soft_deleted_owned_workspaces"): (1, _DELETION),
    ("services/user_deletion_service.py", "transfer_user_ownership"): (2, _DELETION),
    ("services/workspace_slots.py", "owner_selection_required"): (1, STANDARD),
    ("services/workspace_slots.py", "suspension_in_force"): (1, STANDARD),
    ("tasks/missing_points.py", "_under_erasure"): (1, _DELETION),
}

_LOADED_ROW = "Reads a loaded row in Python, as Workspace.kind does; no statement is built from it."

# (file, function) -> (hand-written kind tests, reason). A statement uses
# ``is_standard``; a loaded row has ``Workspace.kind``. One entry per line.
KIND_TESTS: dict[tuple[str, str], tuple[int, str]] = {
    ("models/auth.py", "kind"): (1, "Workspace.kind itself: the model cannot import the kind module, which imports it."),
    ("services/daily_limit_reset.py", "applies_to"): (1, _LOADED_ROW),
    ("services/workspace_kind.py", "is_standard"): (1, "The kind module: the one SQL spelling."),
    ("services/workspace_service.py", "ensure_personal_workspace"): (2, _LOADED_ROW),
}

# (file, function) -> (reads of an attribute named ``host_profile_id``, reason).
# Any other code asks ``services.workspace_kind``. One entry per line.
KIND_READS: dict[tuple[str, str], tuple[int, str]] = {
    ("models/auth.py", "kind"): (1, "The kind property of the model itself."),
    ("services/daily_limit_reset.py", "applies_to"): (1, "No daily limit reset in a workspace of a host profile (#3383)."),
    ("services/profile_workspace.py", "_profile_workspaces"): (1, "Finds the workspaces of one host profile (#3384)."),
    ("services/profile_workspace.py", "owned_profile_workspace_id"): (1, "Finds the live workspace of one host profile for its owner (#3400)."),
    ("services/workspace_kind.py", "is_profile_row"): (1, "The kind module: the loaded-row form."),
    ("services/workspace_kind.py", "is_profile_workspace_id"): (1, "The kind module: the id form, the one read."),
    ("services/workspace_kind.py", "is_standard"): (1, "The kind module: the SQL form."),
    ("services/workspace_service.py", "ensure_personal_workspace"): (2, "The personal workspace is a standard one."),
    ("services/workspace_side.py", "in_scope_clause"): (1, "The workspaces of the one profile a request belongs to (#3423)."),
    ("services/workspace_side.py", "row_in_scope"): (1, "A loaded row against the profile of the request (#3423)."),
}
# fmt: on

# (file, function) -> uses of the two kind constants (imports and definitions
# included) plus comparisons of a ``.kind`` with one of their values.
KIND_NAMES: dict[tuple[str, str], int] = {
    ("api/routes/admin.py", "<module>"): 2,
    ("api/routes/admin.py", "get_user_detail"): 3,
    ("models/auth.py", "<module>"): 2,
    ("models/auth.py", "kind"): 2,
}

RESTRICTED_CHECKS = {"refuse_on_profile_workspace", "assert_standard_workspace"}


def _is_owner_operand(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Attribute)
        and node.attr == "owner_user_id"
        and isinstance(node.value, ast.Name)
        and node.value.id == "Workspace"
    )


def _walk(node: ast.AST, function: str = "<module>") -> Iterator[tuple[ast.AST, str]]:
    """Every node with the innermost function around it."""
    if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
        function = node.name
    yield node, function
    for child in ast.iter_child_nodes(node):
        yield from _walk(child, function)


def _owner_comparisons(tree: ast.AST) -> list[tuple[str, int]]:
    """(function, line) of each comparison with ``Workspace.owner_user_id`` as an operand."""
    return [
        (function, node.lineno)
        for node, function in _walk(tree)
        if isinstance(node, ast.Compare)
        and any(_is_owner_operand(operand) for operand in (node.left, *node.comparators))
    ]


def _is_none(node: ast.AST) -> bool:
    return isinstance(node, ast.Constant) and node.value is None


def _is_kind_column(node: ast.AST) -> bool:
    return isinstance(node, ast.Attribute) and node.attr == "host_profile_id"


def _is_kind_test(node: ast.AST) -> bool:
    """``x.host_profile_id`` against NULL: ``.is_(None)`` and its negations, or a comparison."""
    if isinstance(node, ast.Call):
        return (
            isinstance(node.func, ast.Attribute)
            and node.func.attr in {"is_", "is_not", "isnot"}
            and _is_kind_column(node.func.value)
            and any(_is_none(arg) for arg in node.args)
        )
    if isinstance(node, ast.Compare):
        operands = [node.left, *node.comparators]
        return any(
            isinstance(op, ast.Is | ast.IsNot | ast.Eq | ast.NotEq)
            and (
                (_is_kind_column(left) and _is_none(right))
                or (_is_none(left) and _is_kind_column(right))
            )
            for left, op, right in zip(operands, node.ops, operands[1:], strict=False)
        )
    return False


def _kind_tests(tree: ast.AST) -> list[tuple[str, int]]:
    """(function, line) of each hand-written kind test."""
    return [(function, node.lineno) for node, function in _walk(tree) if _is_kind_test(node)]


def _kind_reads(tree: ast.AST) -> list[tuple[str, int]]:
    """(function, line) of each read of an attribute named ``host_profile_id``."""
    return [
        (function, node.lineno)
        for node, function in _walk(tree)
        if isinstance(node, ast.Attribute)
        and node.attr == "host_profile_id"
        and isinstance(node.ctx, ast.Load)
    ]


def _is_kind(node: ast.AST) -> bool:
    return isinstance(node, ast.Attribute) and node.attr == "kind"


def _is_kind_value(node: ast.AST) -> bool:
    return isinstance(node, ast.Constant) and node.value in ("profile", "standard")


def _names_the_kind(node: ast.AST) -> bool:
    constants = {"WORKSPACE_KIND_PROFILE", "WORKSPACE_KIND_STANDARD"}
    if isinstance(node, ast.Name):
        return node.id in constants
    if isinstance(node, ast.Attribute):
        return node.attr in constants
    if isinstance(node, ast.alias):
        return node.name in constants
    if isinstance(node, ast.Compare):
        operands = [node.left, *node.comparators]
        # ``kind in ("profile",)``: the members of a literal collection count too.
        values = [
            value
            for operand in operands
            for value in (
                operand.elts if isinstance(operand, ast.Tuple | ast.List | ast.Set) else [operand]
            )
        ]
        return any(_is_kind(operand) for operand in operands) and any(map(_is_kind_value, values))
    if isinstance(node, ast.Match):
        return _is_kind(node.subject) and any(
            isinstance(pattern, ast.MatchValue) and _is_kind_value(pattern.value)
            for case in node.cases
            for pattern in ast.walk(case.pattern)
        )
    return False


def _kind_names(tree: ast.AST) -> list[tuple[str, int]]:
    """(function, line) of each use of a kind constant or comparison with its value."""
    return [
        (function, getattr(node, "lineno", 0))
        for node, function in _walk(tree)
        if _names_the_kind(node)
    ]


def _restricted_calls(tree: ast.AST) -> list[tuple[str, int, str | None]]:
    """(function, line, action) of each restricted-operation check, in source order.

    The action is ``None`` unless it is a literal ``action=`` keyword of the
    vocabulary.
    """
    found: list[tuple[int, int, str, str | None]] = []
    for node, function in _walk(tree):
        if not isinstance(node, ast.Call):
            continue
        name = getattr(node.func, "id", None) or getattr(node.func, "attr", None)
        if name not in RESTRICTED_CHECKS:
            continue
        action = None
        for keyword in node.keywords:
            value = keyword.value
            if (
                keyword.arg == "action"
                and isinstance(value, ast.Constant)
                and isinstance(value.value, str)
                and value.value in RESTRICTED_ACTIONS
            ):
                action = value.value
        found.append((node.lineno, node.col_offset, function, action))
    return [(function, line, action) for line, _, function, action in sorted(found, key=_position)]


def _position(call: tuple[int, int, str, str | None]) -> tuple[int, int]:
    return call[:2]


def _site_modules() -> list[str]:
    return sorted(p.stem for p in Path(__file__).parent.glob("restricted_sites_*.py"))


def _pinned_restricted_sites() -> dict[tuple[str, str], tuple[str, ...]]:
    """The union of ``SITES`` of the ``restricted_sites_*.py`` modules."""
    pinned: dict[tuple[str, str], tuple[str, ...]] = {}
    for stem in _site_modules():
        sites = importlib.import_module(f"tests.services.{stem}").SITES
        twice = pinned.keys() & sites.keys()
        assert not twice, f"{stem} repeats {sorted(twice)}"
        pinned |= sites
    return pinned


def _calls(tree: ast.AST) -> dict[str, set[str]]:
    """function -> the names it calls (``f()`` and ``x.f()`` both read as ``f``)."""
    called: dict[str, set[str]] = defaultdict(set)
    for node, function in _walk(tree):
        if isinstance(node, ast.Call):
            name = getattr(node.func, "id", None) or getattr(node.func, "attr", None)
            if name is not None:
                called[function].add(name)
    return called


def _tree(file: str) -> ast.Module:
    return ast.parse((SRC_ROOT / file).read_text(encoding="utf-8"))


def _sql(clause: Any) -> str:
    return " ".join(str(clause.compile(dialect=postgresql.dialect())).split())


def _differences(
    scan: Callable[[ast.AST], list[tuple[str, int]]], pinned: dict[tuple[str, str], tuple[int, str]]
) -> dict[tuple[str, str], str]:
    """The sites under ``backend/src`` whose count is not the pinned one."""
    lines: dict[tuple[str, str], list[int]] = defaultdict(list)
    for path in sorted(SRC_ROOT.rglob("*.py")):
        file = path.relative_to(SRC_ROOT).as_posix()
        for function, line in scan(_tree(file)):
            lines[(file, function)].append(line)
    expected = {site: count for site, (count, _) in pinned.items()}
    return {
        site: f"expected {expected.get(site, 0)}, found at lines {lines.get(site, [])}"
        for site in lines.keys() | expected.keys()
        if len(lines.get(site, [])) != expected.get(site, 0)
    }


def test_every_owner_comparison_is_classified() -> None:
    differs = _differences(_owner_comparisons, SITES)
    assert not differs, differs


def test_no_other_module_spells_the_kind_test_by_hand() -> None:
    differs = _differences(_kind_tests, KIND_TESTS)
    assert not differs, differs


def test_every_read_of_the_kind_column_is_pinned() -> None:
    differs = _differences(_kind_reads, KIND_READS)
    assert not differs, differs


def test_every_use_of_the_kind_names_is_pinned() -> None:
    differs = _differences(_kind_names, {site: (n, "") for site, n in KIND_NAMES.items()})
    assert not differs, differs


def test_every_restricted_call_is_pinned() -> None:
    found: dict[tuple[str, str], tuple[str, ...]] = {}
    unnamed: list[str] = []
    for path in sorted(SRC_ROOT.rglob("*.py")):
        file = path.relative_to(SRC_ROOT).as_posix()
        for function, line, action in _restricted_calls(_tree(file)):
            if action is None:
                unnamed.append(f"{file}:{line}")
            else:
                found[(file, function)] = (*found.get((file, function), ()), action)
    assert unnamed == [], "action= must be a literal of RESTRICTED_ACTIONS"
    assert found == _pinned_restricted_sites()


def test_every_restricted_action_is_called() -> None:
    called = {action for actions in _pinned_restricted_sites().values() for action in actions}
    assert called == RESTRICTED_ACTIONS


def test_a_standard_site_calls_the_predicate() -> None:
    standard = [site for site, (_, verdict) in SITES.items() if verdict == STANDARD]
    assert standard
    missing = [
        (file, function)
        for file, function in standard
        if not _calls(_tree(file))[function] & CARRIERS
    ]
    assert missing == []


def test_every_exception_has_a_reason() -> None:
    reasons = {site: verdict for site, (_, verdict) in SITES.items() if verdict != STANDARD}
    assert {site: r for site, r in reasons.items() if len(r.split()) < 4} == {}
    for table in (KIND_TESTS, KIND_READS):
        assert {site: r for site, (_, r) in table.items() if len(r.split()) < 4} == {}


@pytest.mark.parametrize(
    ("file", "function"),
    [
        ("utils/plan_resolver.py", "owned_live_workspace"),
        ("services/workspace_slots.py", "suspension_in_force"),
        ("cli/workspace_slots.py", "_over_allowance"),
    ],
)
def test_the_carriers_and_the_grouped_read_call_is_standard(file: str, function: str) -> None:
    assert "is_standard" in _calls(_tree(file))[function]


def test_the_carriers_compile_to_the_null_test() -> None:
    null_test = "workspaces.host_profile_id IS NULL"
    assert _sql(owned_live_workspace(User.user_id)).endswith(f"AND {null_test}")
    assert null_test in _sql(suspension_in_force())
    eligible = get_args(me_workspaces.EligibleFor)[0]
    clauses = [_sql(clause) for clause in me_workspaces._eligibility("u", eligible)]
    assert clauses.count(null_test) == 1
    assert me_workspaces._eligibility("u", None) == []


def test_the_kind_module_is_a_leaf() -> None:
    """``utils.plan_resolver`` imports it at module level: it must close no cycle."""
    modules: set[str] = set()
    for node in ast.walk(_tree("services/workspace_kind.py")):
        if isinstance(node, ast.Import):
            modules |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            modules.add("." * node.level + (node.module or ""))
    allowed = {"__future__", "typing", "uuid", "models.auth", "utils.exceptions"}
    assert {m for m in modules if m not in allowed and m.split(".")[0] != "sqlalchemy"} == set()


def test_the_scan_sees_a_new_comparison() -> None:
    counted = "Workspace.owner_user_id == x\nx != Workspace.owner_user_id\n"
    ignored = "ws.owner_user_id == x\nrow.owner_user_id == x\n"
    inner = "def f():\n    def g():\n        return Workspace.owner_user_id == x\n"
    assert _owner_comparisons(ast.parse(counted + ignored + inner)) == [
        ("<module>", 1),
        ("<module>", 2),
        ("g", 7),
    ]


@pytest.mark.parametrize(
    "source",
    [
        "Workspace.host_profile_id.is_(None)",
        "aliased_ws.host_profile_id.is_not(None)",
        "Workspace.host_profile_id.isnot(None)",
        "Workspace.host_profile_id == None",
        "Workspace.host_profile_id != None",
        "None == Workspace.host_profile_id",
        "ws.host_profile_id is None",
        "row.workspace.host_profile_id is not None",
        "x = 1 if ws.host_profile_id is None else 2",
        "select(W.id).where(W.owner_user_id == u, W.host_profile_id.is_(None))",
    ],
)
def test_the_kind_scan_sees_a_hand_written_test(source: str) -> None:
    assert _kind_tests(ast.parse(source)) == [("<module>", 1)]


@pytest.mark.parametrize(
    "source",
    [
        "Workspace.host_profile_id == profile_id",
        "Workspace.host_profile_id != profile.id",
        "Workspace.host_profile_id.is_(other)",
        "Workspace.host_profile_id.in_(ids)",
        "Workspace.deleted_at.is_(None)",
        "host_profile_id is None",
        "ws.host_profile_id == x is None",
        "is_standard(Workspace)",
        "ws.kind == 'profile'",
        "'host_profile_id IS NULL'",
    ],
)
def test_the_kind_scan_ignores_what_is_no_kind_test(source: str) -> None:
    assert _kind_tests(ast.parse(source)) == []


def test_the_kind_scan_names_the_innermost_function() -> None:
    source = "class C:\n    async def f(self):\n        def g():\n            return w.host_profile_id is None\n"
    assert _kind_tests(ast.parse(source)) == [("g", 4)]


@pytest.mark.parametrize(
    ("source", "reads"),
    [
        ("ws.host_profile_id", 1),
        ("select(Workspace.host_profile_id)", 1),
        ("isinstance(w.host_profile_id, str)", 1),
        ("ws.host_profile_id = p", 0),
        ("Workspace(host_profile_id=p)", 0),
        ("'host_profile_id'", 0),
    ],
)
def test_the_read_scan_sees_a_read_and_no_write(source: str, reads: int) -> None:
    assert _kind_reads(ast.parse(source)) == [("<module>", 1)] * reads


@pytest.mark.parametrize(
    ("source", "uses"),
    [
        ("ws.kind == 'profile'", 1),
        ("'standard' != ws.kind", 1),
        ("from models.auth import WORKSPACE_KIND_PROFILE", 1),
        ("ws.kind == WORKSPACE_KIND_STANDARD", 1),
        ("auth.WORKSPACE_KIND_PROFILE", 1),
        ("ws.kind in ('profile',)", 1),
        ("ws.kind not in ['standard']", 1),
        ("ws.kind in {'profile', 'other'}", 1),
        ("match ws.kind:\n    case 'other' | 'profile':\n        pass", 1),
        ("match ws.kind:\n    case 'operator':\n        pass", 0),
        ("match name:\n    case 'profile':\n        pass", 0),
        ("principal.kind in ('operator',)", 0),
        ("principal.kind == 'operator'", 0),
        ("kind = ws.kind", 0),
        ("kind == 'profile'", 0),
    ],
)
def test_the_name_scan_sees_the_kind_and_no_other_kind(source: str, uses: int) -> None:
    assert _kind_names(ast.parse(source)) == [("<module>", 1)] * uses


@pytest.mark.parametrize(
    ("source", "action"),
    [
        ("refuse_on_profile_workspace(ws, action=name)", None),
        ("refuse_on_profile_workspace(ws)", None),
        ("assert_standard_workspace(db, wid, 'plan_change')", None),
        ("refuse_on_profile_workspace(ws, action='no_such_action')", None),
        ("refuse_on_profile_workspace(ws, action='plan_change')", "plan_change"),
        (
            "await kind.assert_standard_workspace(db, wid, action='billing_handoff')",
            "billing_handoff",
        ),
    ],
)
def test_the_call_scan_reads_a_literal_action_only(source: str, action: str | None) -> None:
    assert _restricted_calls(ast.parse(source)) == [("<module>", 1, action)]


def test_the_call_scan_keeps_the_source_order() -> None:
    source = (
        "def f():\n"
        "    if refuse_on_profile_workspace(ws, action='plan_change'):\n"
        "        pass\n"
        "    refuse_on_profile_workspace(ws, action='addon_grant')\n"
        "    is_profile_row(ws)\n"
    )
    assert _restricted_calls(ast.parse(source)) == [
        ("f", 2, "plan_change"),
        ("f", 4, "addon_grant"),
    ]
