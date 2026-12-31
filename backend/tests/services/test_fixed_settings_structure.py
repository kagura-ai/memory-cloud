"""Every writer of a fixed context setting is listed with why it is safe (#3395).

``services.fixed_settings.FIXED_CONTEXT_SETTINGS`` names the settings with one
value in a workspace of a host profile. The scans take the names from it and
read ``backend/src``: what stores one of them, a keyword of
``Context(...)`` included (``STORES``), writes to the two
tables whose column names the source does not show (``UNNAMED_WRITES``), what
constructs or inserts a context or a search config (``CONSTRUCTIONS``), and
the functions that check a request, with the place of the check in each
(``CALL_SITES``). A new writer, or a new row of the table, fails until its
writers are classified.

Not seen: a statement built in a variable and given ``.values(**x)`` on a later
line, a ``setattr`` with a computed name on an object called otherwise than
``ROW_NAMES``, a model under another name (``Ctx = Context``, ``aliased``),
``Context.__table__.update()``, rows given to ``execute`` beside the statement
(``execute(update(Context), [{...}])``) and raw SQL text. No database.
"""

from __future__ import annotations

import ast
from collections.abc import Collection, Iterator
from functools import partial

import pytest

from services.fixed_settings import FIXED_CONTEXT_SETTINGS
from tests.services.test_workspace_kind_structure import SRC_ROOT, _differences, _tree, _walk

MODELS = {"Context", "ContextSearchConfig"}
INSERTS = {"insert", "pg_insert"}
UPDATES = {"update", "sa_update"}
ROW_NAMES = {
    "context",
    "ctx",
    "config",
    "search_config",
    "existing_context",
    "new_context",
    "new_config",
}
CHECKS = {"assert_fixed_settings", "assert_fixed_context_settings"}

_SERVICE = "Behind the check of the service function itself."
_HANDLER = "Called by _apply_context_updates only, behind the check of handle_update_context."
_PREFLIGHT = "Behind the check of its preflight."
_TOP = "Behind the check at its top."
_SEED = "A test seed command, on a standard workspace."
_CONFIG_ONLY = "A search config: it has no column of the table."
_CHUNK_GAPS = "Writes the columns of the chunk gaps only."

# (file, function) -> (count, reason). One entry per line.
# fmt: off
STORES: dict[tuple[str, str], tuple[int, str]] = {
    ("cli/seed_e2e_admin.py", "seed_slot_owner"): (1, _SEED),
    ("mcp_server/tools/context.py", "_apply_public_flag"): (2, _HANDLER),
    ("mcp_server/tools/context.py", "_apply_resource_id"): (1, _HANDLER),
    ("mcp_server/tools/resource.py", "handle_setup_resource"): (3, _PREFLIGHT),
    ("services/context_service.py", "_handle_privacy_transition"): (1, "A private helper with one caller, behind the same check."),
    ("services/context_service.py", "create_context"): (1, _SERVICE),
    ("services/context_service.py", "update_context"): (3, _SERVICE),
    ("services/sync_provisioning.py", "create_sync_target"): (3, _TOP),
}

UNNAMED_WRITES: dict[tuple[str, str], tuple[int, str]] = {
    ("repositories/config_repository.py", "create_or_get"): (1, "Inserts the defaults of a new search config."),
    ("repositories/config_repository.py", "update"): (1, "Its update mapping passes the check of the fixed settings."),
    ("services/content_chunk_gaps.py", "_move_stamp"): (1, _CHUNK_GAPS),
    ("services/content_chunk_gaps.py", "record_content_chunk_gap"): (1, _CHUNK_GAPS),
    ("services/content_chunk_gaps.py", "seed_content_chunk_gaps"): (1, _CHUNK_GAPS),
    ("services/profile_workspace.py", "_search_settings"): (1, "Inserts the defaults of a new search config."),
    ("services/turn_store.py", "turn_off_for_handover"): (2, "The turn storage columns, turned off by the system."),
}

CONSTRUCTIONS: dict[tuple[str, str], tuple[int, str]] = {
    ("api/routes/admin.py", "recover_context"): (2, "Sets no fixed setting (see STORES): the column defaults are the fixed values."),
    ("cli/seed_e2e_admin.py", "seed_slot_owner"): (1, _SEED),
    ("mcp_server/tools/resource.py", "handle_setup_resource"): (2, _PREFLIGHT),
    ("repositories/config_repository.py", "create_or_get"): (1, _CONFIG_ONLY),
    ("services/context_service.py", "create_context"): (2, _SERVICE),
    ("services/embedding_migration_service.py", "switch_context_embedding"): (1, _CONFIG_ONLY),
    ("services/profile_workspace.py", "_search_settings"): (1, "A search config; the context itself goes through create_context."),
    ("services/sync_provisioning.py", "create_sync_target"): (2, _TOP),
    ("services/turn_store.py", "_turn_lane_on"): (1, _CONFIG_ONLY),
}
# fmt: on

STORE = "<attribute store>"  # stands for every assignment to an attribute

# (file, function) -> (calls that come before the check, calls that come after
# it). The check follows the authorization or the lock that gave the row, and
# precedes the first plan gate, write and side effect.
CALL_SITES: dict[tuple[str, str], tuple[set[str], set[str]]] = {
    ("api/routes/contexts.py", "create_context"): (
        {"check_context_creation_allowed"},
        {"has_feature", "create_context"},
    ),
    ("api/routes/contexts.py", "update_context"): (
        {"check_context_owner", "check_context_access"},
        {"refuse_if_turns", "withdraw", "has_feature", "update_context"},
    ),
    ("mcp_server/tools/context.py", "handle_update_context"): (
        {"check_context_owner", "check_context_access", "assert_context_mutable"},
        {"refuse_if_turns", "withdraw", "set_store_turns", "_apply_context_updates"},
    ),
    ("mcp_server/tools/resource.py", "_setup_resource_preflight"): (
        {"_check_owner_admin_role"},
        {"validate_context_name", "has_feature", "check_context_creation_allowed"},
    ),
    ("repositories/config_repository.py", "update"): (
        {"assert_context_mutable"},
        {"refuse_lane_or_mark_off", "refresh", "setattr", "commit"},
    ),
    ("services/context_service.py", "create_context"): (
        {"credential_is_delegated"},
        {"ensure_slot_active", "ensure_not_capacity_locked", "has_feature", "Context"},
    ),
    ("services/context_service.py", "update_context"): (
        {"assert_context_mutable"},
        {"_handle_privacy_transition", "record_operation", STORE},
    ),
    ("services/sync_provisioning.py", "create_sync_target"): (
        set(),
        {
            "has_feature",
            "ensure_not_capacity_locked",
            "check_context_creation_allowed",
            "Resource",
            "Context",
        },
    ),
    ("services/turn_store.py", "set_store_turns"): ({"_lock"}, {"_audit", STORE}),
    ("services/turn_store.py", "set_turn_retention_days"): ({"_lock"}, {"_audit", STORE}),
}


def _name(node: ast.AST) -> str | None:
    """``f`` of ``f`` and of ``x.f``."""
    return getattr(node, "id", None) or getattr(node, "attr", None)


def _literal(node: ast.AST | None) -> object:
    return node.value if isinstance(node, ast.Constant) else None


def _on_a_model(call: ast.Call, verbs: Collection[str]) -> bool:
    """``call`` is ``verb(Model)`` or ``verb(Model.__table__)`` of one of the two tables."""
    if _name(call.func) not in verbs or not call.args:
        return False
    model = call.args[0]
    if isinstance(model, ast.Attribute) and model.attr == "__table__":
        model = model.value
    return _name(model) in MODELS


def _values_of_a_model(node: ast.AST) -> ast.Call | None:
    """``node`` when it is ``<statement on one of the two tables>.values(...)``."""
    if not (isinstance(node, ast.Call) and _name(node.func) == "values"):
        return None
    inner: ast.AST = node.func
    while isinstance(inner, ast.Attribute | ast.Call):
        if isinstance(inner, ast.Call) and _on_a_model(inner, INSERTS | UPDATES):
            return node
        inner = inner.func if isinstance(inner, ast.Call) else inner.value
    return None


def _written_columns(values: ast.Call) -> Iterator[object]:
    """The column names ``.values(...)`` spells; ``None`` for what it does not show."""
    for keyword in values.keywords:
        yield keyword.arg
    for arg in values.args:
        if isinstance(arg, ast.Dict):
            for key in arg.keys:
                yield _literal(key)
        else:
            yield None


def _stores(tree: ast.AST, names: Collection[str]) -> list[tuple[str, int]]:
    """(function, line) of each write that spells one of ``names``."""
    found = []
    for node, function in _walk(tree):
        written: list[object] = []
        if isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Store):
            written = [node.attr]
        elif isinstance(node, ast.Call) and _name(node.func) in {"setattr", "set_committed_value"}:
            written = [_literal(node.args[1])]
        elif values := _values_of_a_model(node):
            written = list(_written_columns(values))
        elif isinstance(node, ast.Call) and _name(node.func) in MODELS:
            written = [keyword.arg for keyword in node.keywords]
        found += [(function, node.lineno) for name in written if name in names]  # type: ignore[attr-defined]
    return found


def _unnamed_writes(tree: ast.AST) -> list[tuple[str, int]]:
    """(function, line) of each write to the two tables that hides a column name."""
    found = []
    for node, function in _walk(tree):
        if not isinstance(node, ast.Call):
            continue
        name = _name(node.func)
        if name == "set_committed_value":
            hidden = _literal(node.args[1]) is None
        elif name == "setattr":
            hidden = _literal(node.args[1]) is None and _name(node.args[0]) in ROW_NAMES
        else:
            values = node if name == "Context" else _values_of_a_model(node)
            hidden = values is not None and None in _written_columns(values)
        if hidden:
            found.append((function, node.lineno))
    return found


def _constructions(tree: ast.AST) -> list[tuple[str, int]]:
    """(function, line) of each ``Context(...)`` / ``ContextSearchConfig(...)`` and insert."""
    return [
        (function, node.lineno)
        for node, function in _walk(tree)
        if isinstance(node, ast.Call) and (_name(node.func) in MODELS or _on_a_model(node, INSERTS))
    ]


def _named_calls(tree: ast.AST, names: Collection[str]) -> list[tuple[str, int]]:
    return [
        (function, node.lineno)
        for node, function in _walk(tree)
        if isinstance(node, ast.Call) and _name(node.func) in names
    ]


def _sites(names: Collection[str]) -> dict[tuple[str, str], list[int]]:
    """(file, function) -> the lines that call one of ``names``."""
    found: dict[tuple[str, str], list[int]] = {}
    for path in sorted(SRC_ROOT.rglob("*.py")):
        file = path.relative_to(SRC_ROOT).as_posix()
        for function, line in _named_calls(_tree(file), names):
            found.setdefault((file, function), []).append(line)
    return found


def test_every_store_of_a_fixed_setting_is_classified() -> None:
    differs = _differences(partial(_stores, names=FIXED_CONTEXT_SETTINGS), STORES)
    assert not differs, differs


def test_every_write_with_hidden_columns_is_classified() -> None:
    differs = _differences(_unnamed_writes, UNNAMED_WRITES)
    assert not differs, differs


def test_every_construction_is_classified() -> None:
    differs = _differences(_constructions, CONSTRUCTIONS)
    assert not differs, differs


def test_every_entry_has_a_reason() -> None:
    for table in (STORES, UNNAMED_WRITES, CONSTRUCTIONS):
        assert {site: r for site, (_, r) in table.items() if len(r.split()) < 4} == {}


def test_the_check_is_called_once_in_each_listed_function() -> None:
    found = _sites(CHECKS)
    # ``assert_fixed_context_settings`` ends in the other one.
    del found[("services/fixed_settings.py", "assert_fixed_context_settings")]
    assert {site: len(lines) for site, lines in found.items()} == dict.fromkeys(CALL_SITES, 1)


@pytest.mark.parametrize(("file", "function"), CALL_SITES)
def test_the_place_of_the_check(file: str, function: str) -> None:
    lines: dict[str, list[int]] = {}
    for node, inside in _walk(_tree(file)):
        if inside != function:
            continue
        if isinstance(node, ast.Call):
            lines.setdefault(_name(node.func) or "", []).append(node.lineno)
        elif isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Store):
            lines.setdefault(STORE, []).append(node.lineno)
    (check,) = [line for name in CHECKS for line in lines.get(name, [])]
    before, after = CALL_SITES[(file, function)]
    assert (before | after) - lines.keys() == set(), "a listed call is gone"
    assert {name: lines[name] for name in before if max(lines[name]) >= check} == {}
    assert {name: lines[name] for name in after if min(lines[name]) <= check} == {}


@pytest.mark.parametrize(
    ("writer", "file", "caller"),
    [
        ("_handle_privacy_transition", "services/context_service.py", "update_context"),
        ("_apply_context_updates", "mcp_server/tools/context.py", "handle_update_context"),
        ("_apply_public_flag", "mcp_server/tools/context.py", "_apply_context_updates"),
        ("_apply_resource_id", "mcp_server/tools/context.py", "_apply_context_updates"),
    ],
)
def test_a_private_writer_has_one_caller(writer: str, file: str, caller: str) -> None:
    sites = {site: len(lines) for site, lines in _sites({writer}).items()}
    assert sites == {(file, caller): 1}


def test_a_later_row_names_its_writers() -> None:
    """A row added to the table fails the store test at every writer of its column."""
    pinned = {
        ("services/context_service.py", "update_context"): (1, ""),
        ("services/sync_management.py", "enroll"): (1, ""),
        ("services/sync_management.py", "finish_stopping"): (1, ""),
        ("services/sync_resume.py", "confirm_resume"): (1, ""),
    }
    differs = _differences(partial(_stores, names={"sleep_mode"}), pinned)
    assert not differs, differs


@pytest.mark.parametrize(
    ("source", "count"),
    [
        ("context.is_public = x", 1),
        ("row.context.resource_id = None", 1),
        ("setattr(context, 'is_public', x)", 1),
        ("set_committed_value(context, 'is_public', x)", 1),
        ("update(Context).where(a).values(is_public=x, is_private=y)", 2),
        ("sa_update(Context).values({'resource_id': x})", 1),
        ("pg_insert(models.Context).values(is_public=x).returning(a)", 1),
        ("x = context.is_public", 0),
        ("context.is_public == x", 0),
        ("setattr(context, 'summary', x)", 0),
        ("update(SyncFeed).values(resource_id=x)", 0),
        ("select(Context).where(Context.is_public.is_(True))", 0),
        ("update(Context.__table__).values(is_public=x)", 1),
        ("Context(is_public=x)", 1),
        ("Context(name=x)", 0),
        ("ContextMember(is_public=x)", 0),
    ],
)
def test_the_store_scan(source: str, count: int) -> None:
    found = _stores(ast.parse(source), FIXED_CONTEXT_SETTINGS)
    assert found == [("<module>", 1)] * count


@pytest.mark.parametrize(
    ("source", "count"),
    [
        ("update(Context).where(a).values(**x)", 1),
        ("update(Context).values(x)", 1),
        ("update(Context).values({name: x})", 1),
        ("update(Context).values({'summary': x, **y})", 1),
        ("pg_insert(ContextSearchConfig).values(context_id=c, **x).on_conflict_do_nothing()", 1),
        ("Context(name=y, **x)", 1),
        ("Context(is_public=x)", 0),
        ("setattr(config, name, x)", 1),
        ("setattr(row.context, name, x)", 1),
        ("set_committed_value(context, name, x)", 1),
        ("update(Context).values(summary=x)", 0),
        ("update(Memory).values(**x)", 0),
        ("setattr(memory, name, x)", 0),
        ("setattr(context, 'summary', x)", 0),
    ],
)
def test_the_scan_of_hidden_columns(source: str, count: int) -> None:
    assert _unnamed_writes(ast.parse(source)) == [("<module>", 1)] * count


@pytest.mark.parametrize(
    ("source", "count"),
    [
        ("Context(is_public=x)", 1),
        ("models.ContextSearchConfig()", 1),
        ("insert(Context)", 1),
        ("pg_insert(ContextSearchConfig).values(**x)", 1),
        ("update(Context)", 0),
        ("ContextMember()", 0),
        ("insert(Memory)", 0),
    ],
)
def test_the_construction_scan(source: str, count: int) -> None:
    assert _constructions(ast.parse(source)) == [("<module>", 1)] * count
