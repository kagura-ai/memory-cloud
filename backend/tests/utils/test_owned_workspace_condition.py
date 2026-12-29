"""One condition for "live standard workspace owned by this user" (#3378, #3383).

``utils.plan_resolver.owned_live_workspace`` is the set the owned-workspace
allowance counts: owner, live, and not a workspace of a host profile. The
creation gate, ``/usage/current``, the administrator's user list and detail,
the slot planner and account routes and the placement of a referral reward
build their statements on it. The SQL of the two joins and the callers are
pinned. Every other comparison on ``Workspace.owner_user_id`` is classified in
``tests/services/test_workspace_kind_structure.py``. No database.
"""

from __future__ import annotations

import ast
from collections import Counter
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import aliased

from api.routes.admin import _fetch_workspace_caps
from models.auth import User, Workspace
from utils import plan_resolver
from utils.plan_resolver import get_user_workspace_cap_summary

SRC_ROOT = Path(__file__).resolve().parents[2] / "src"

_JOIN = (
    "LEFT OUTER JOIN workspaces ON workspaces.owner_user_id = users.user_id "
    "AND workspaces.deleted_at IS NULL AND workspaces.host_profile_id IS NULL"
)


def _sql(clause: Any) -> str:
    return " ".join(str(clause.compile(dialect=postgresql.dialect())).split())


def _trees() -> list[tuple[str, ast.Module]]:
    return [
        (path.relative_to(SRC_ROOT).as_posix(), ast.parse(path.read_text(encoding="utf-8")))
        for path in sorted(SRC_ROOT.rglob("*.py"))
    ]


def _condition_calls(tree: ast.Module) -> list[str]:
    """The innermost function around each call of ``owned_live_workspace``."""
    found: list[str] = []

    def _visit(node: ast.AST, function: str) -> None:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            function = node.name
        if isinstance(node, ast.Call):
            name = getattr(node.func, "id", None) or getattr(node.func, "attr", None)
            if name == "owned_live_workspace":
                found.append(function)
        for child in ast.iter_child_nodes(node):
            _visit(child, function)

    _visit(tree, "<module>")
    return found


def test_the_condition_is_owner_live_and_standard() -> None:
    assert _sql(plan_resolver.owned_live_workspace(User.user_id)) == (
        "workspaces.owner_user_id = users.user_id AND workspaces.deleted_at IS NULL "
        "AND workspaces.host_profile_id IS NULL"
    )

    alias = aliased(Workspace, name="w")
    assert _sql(plan_resolver.owned_live_workspace(User.user_id, alias)) == (
        "w.owner_user_id = users.user_id AND w.deleted_at IS NULL AND w.host_profile_id IS NULL"
    )


@pytest.mark.asyncio
async def test_the_cap_summary_joins_on_it() -> None:
    result = MagicMock()
    result.one_or_none.return_value = None
    db = MagicMock()
    db.execute = AsyncMock(return_value=result)
    await get_user_workspace_cap_summary(db, "u")
    assert _JOIN in _sql(db.execute.await_args.args[0])


@pytest.mark.asyncio
async def test_the_admin_list_joins_on_it() -> None:
    result = MagicMock()
    result.all.return_value = []
    db = MagicMock()
    db.execute = AsyncMock(return_value=result)
    await _fetch_workspace_caps(db, ["u"])
    assert _JOIN in _sql(db.execute.await_args.args[0])


def test_the_allowance_reads_call_the_shared_condition() -> None:
    calls = Counter(
        (file, function) for file, tree in _trees() for function in _condition_calls(tree)
    )
    assert dict(calls) == {
        ("utils/plan_resolver.py", "get_user_workspace_cap_summary"): 1,
        ("api/routes/admin.py", "_fetch_workspace_caps"): 1,
        ("api/routes/admin.py", "get_user_detail"): 1,
        ("services/workspace_slots.py", "_read_owner"): 1,
        ("api/routes/me_workspace_slots.py", "list_exportable_contexts"): 1,
        ("services/referral_service.py", "_resolve_owned_workspace_id"): 1,
        ("services/referral_service.py", "_owns_live_workspace"): 1,
        ("services/referral_service.py", "users_with_pending_grants"): 1,
        ("services/operations/backlogs.py", "_referral_grants_pending"): 1,
    }
