"""The allocation of the workspace of a host profile, without a database (#3384).

``ensure_profile_workspace`` has no caller in this release and refuses an id
that names no enabled profile before any statement. Both are what makes it
unreachable in a deployment, so both are pinned here, together with what the
module must not use. What it writes is tested against PostgreSQL
(``tests/integration/test_profile_workspace_db.py``).
"""

from __future__ import annotations

import ast
from collections.abc import Iterator
from dataclasses import FrozenInstanceError
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from config.host_profiles import HostProfile
from config.settings import get_settings
from services import profile_workspace
from services.profile_workspace import (
    HostProfileNotEnabledError,
    ProfileWorkspaceResult,
    ProfileWorkspaceStatus,
    ensure_profile_workspace,
)

SRC_ROOT = Path(__file__).resolve().parents[2] / "src"
MODULE = "services/profile_workspace.py"
_MODULE_NAME = "services.profile_workspace"
_FUNCTION = "ensure_profile_workspace"

SECOND = HostProfile(
    id="second",
    hosts=("second.example.org",),
    base_url="https://second.example.org",
    enabled=True,
)
LISTED = HostProfile(
    id="listed",
    hosts=("listed.example.org",),
    base_url="https://listed.example.org",
    enabled=False,
)


def _trees() -> Iterator[tuple[str, ast.Module]]:
    for path in sorted(SRC_ROOT.rglob("*.py")):
        yield path.relative_to(SRC_ROOT).as_posix(), ast.parse(path.read_text(encoding="utf-8"))


def _imported_modules(node: ast.AST) -> set[str]:
    """The dotted names an import statement may load (``from a import b``: a, a.b)."""
    if isinstance(node, ast.Import):
        return {alias.name for alias in node.names}
    if isinstance(node, ast.ImportFrom) and node.module:
        return {node.module, *(f"{node.module}.{alias.name}" for alias in node.names)}
    return set()


def _uses(tree: ast.AST) -> list[int]:
    """Lines that import the module, name the function or hold the module's name."""
    return sorted(
        node.lineno  # type: ignore[attr-defined]
        for node in ast.walk(tree)
        if _MODULE_NAME in _imported_modules(node)
        or (isinstance(node, ast.Name) and node.id == _FUNCTION)
        or (isinstance(node, ast.Attribute) and node.attr == _FUNCTION)
        or (isinstance(node, ast.Constant) and node.value == _MODULE_NAME)
    )


def _identifiers(tree: ast.AST) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            names.add(node.id)
        elif isinstance(node, ast.Attribute):
            names.add(node.attr)
        elif isinstance(node, ast.keyword) and node.arg:
            names.add(node.arg)
        elif isinstance(node, ast.Import | ast.ImportFrom):
            names.update(alias.name for alias in node.names)
    return names


# --- structure ---


def test_nothing_under_src_calls_the_function() -> None:
    """The change that adds the first caller replaces ``{}`` by that caller."""
    sites = {file: lines for file, tree in _trees() if file != MODULE and (lines := _uses(tree))}
    assert sites == {}


@pytest.mark.parametrize(
    "source",
    [
        "import services.profile_workspace",
        "import services.profile_workspace as p",
        "from services.profile_workspace import ensure_profile_workspace",
        "from services.profile_workspace import ProfileWorkspaceStatus",
        "from services import profile_workspace",
        "ensure_profile_workspace(db, u, p)",
        "module.ensure_profile_workspace(db, u, p)",
        "import_module('services.profile_workspace')",
    ],
)
def test_the_scan_sees_a_caller(source: str) -> None:
    assert _uses(ast.parse(source)) == [1]


@pytest.mark.parametrize(
    "source",
    [
        "# ensure_profile_workspace",
        "'''See services.profile_workspace.ensure_profile_workspace.'''",
        "from services import workspace_service",
        "ensure_personal_workspace(db)",
    ],
)
def test_the_scan_ignores_a_comment_and_an_unrelated_name(source: str) -> None:
    assert _uses(ast.parse(source)) == []


def test_the_module_stays_off_the_standard_side() -> None:
    """No current workspace, no manual creation, no gate, no referral reward."""
    tree = ast.parse((SRC_ROOT / MODULE).read_text(encoding="utf-8"))
    assert not _identifiers(tree) & {
        "current_workspace_id",
        "create_workspace",
        "WorkspaceService",
        "QuotaService",
        "check_workspace_creation_allowed",
        "ReferralService",
        "apply_pending_grants",
    }
    imported = {name for node in ast.walk(tree) for name in _imported_modules(node)}
    assert not imported & {
        "services.workspace_service",
        "services.quota_service",
        "services.referral_service",
    }


def test_only_the_allocation_reads_the_allocation_keys() -> None:
    files = {
        file
        for file, tree in _trees()
        if _identifiers(tree) & {"WorkspaceAllocation", "initial_context_name"}
    }
    assert files == {"config/host_profiles.py", MODULE}


# --- the refusal ---


class _UntouchedSession:
    """Stands in for the session of a call that must not run a statement."""

    def __getattribute__(self, name: str) -> Any:
        pytest.fail(f"the session was used: {name}")


@pytest.mark.asyncio
@pytest.mark.parametrize("profile_id", ["third", "listed", "default", "", None, 5])
async def test_an_id_that_names_no_enabled_profile_raises_before_any_statement(
    monkeypatch, profile_id: Any
) -> None:
    monkeypatch.setattr(profile_workspace, "_profiles", lambda: (SECOND, LISTED))
    with pytest.raises(HostProfileNotEnabledError) as excinfo:
        await ensure_profile_workspace(_UntouchedSession(), "u", profile_id)  # type: ignore[arg-type]
    assert isinstance(excinfo.value, LookupError)
    assert str(excinfo.value) == "Host profile is not configured or not enabled"


@pytest.mark.asyncio
async def test_no_configured_profile_refuses_every_id() -> None:
    """The state of every deployment: the parser accepts no enabled profile."""
    assert get_settings().host_profile_list == ()
    with pytest.raises(HostProfileNotEnabledError):
        await ensure_profile_workspace(_UntouchedSession(), "u", "second")  # type: ignore[arg-type]


# --- the result ---


def test_the_result_statuses() -> None:
    assert [status.value for status in ProfileWorkspaceStatus] == [
        "ready",
        "busy",
        "incomplete",
        "ended",
    ]
    result = ProfileWorkspaceResult(ProfileWorkspaceStatus.BUSY)
    assert (result.workspace_id, result.context_id) == (None, None)
    with pytest.raises(FrozenInstanceError):
        result.workspace_id = uuid4()  # type: ignore[misc]
