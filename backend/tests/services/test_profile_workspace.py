"""The allocation of the workspace of a host profile, without a database (#3384).

``ensure_profile_workspace`` is called from one helper of the sign-in routes
(#3400) and refuses an id that names no enabled profile before any statement.
The refusal is what makes it unreachable while no profile is enabled (one is only
outside production), so both are pinned here, together with what the
module must not use. What it writes is tested against PostgreSQL
(``tests/integration/test_profile_workspace_db.py``).
"""

from __future__ import annotations

import ast
import re
from collections.abc import Iterator
from dataclasses import FrozenInstanceError, replace
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest

from config.host_profiles import HostProfile, WorkspaceAllocation
from config.settings import get_settings
from services.profile_workspace import (
    HostProfileNotEnabledError,
    ProfileWorkspaceResult,
    ProfileWorkspaceStatus,
    _Pick,
    ensure_profile_workspace,
    profile_default_context_id,
)
from tests.auth._host_profiles import use_profiles

SRC_ROOT = Path(__file__).resolve().parents[2] / "src"
MODULE = "services/profile_workspace.py"
_MODULE_NAME = "services.profile_workspace"
_FUNCTION = "ensure_profile_workspace"
# The module or the function named in a text ("services.profile_workspace:...").
_TEXT_REFERENCE = re.compile(r"\b(?:ensure_)?profile_workspace\b")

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


def _package(file: str) -> str:
    """The dotted package of a file given relative to ``src``."""
    return ".".join(Path(file).parent.parts)


def _imported_modules(node: ast.AST, package: str) -> set[str]:
    """The dotted names an import statement may load (``from a import b``: a, a.b).

    A relative import is resolved against ``package``, the package of the file.
    """
    if isinstance(node, ast.Import):
        return {alias.name for alias in node.names}
    if not isinstance(node, ast.ImportFrom):
        return set()
    parents = package.split(".") if node.level and package else []
    base = parents[: max(len(parents) - (node.level - 1), 0)]
    if node.module:
        base.append(node.module)
    module = ".".join(base)
    return {name for name in (module, *(".".join([*base, a.name]) for a in node.names)) if name}


def _uses(tree: ast.AST, package: str) -> list[int]:
    """Lines that import the module, name the function or hold a string with
    either name. A string that is a statement (a docstring) is no reference."""
    prose = {id(node.value) for node in ast.walk(tree) if isinstance(node, ast.Expr)}
    return sorted(
        {
            node.lineno  # type: ignore[attr-defined]
            for node in ast.walk(tree)
            if _MODULE_NAME in _imported_modules(node, package)
            or (isinstance(node, ast.Name) and node.id == _FUNCTION)
            or (isinstance(node, ast.Attribute) and node.attr == _FUNCTION)
            or (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and id(node) not in prose
                and _TEXT_REFERENCE.search(node.value)
            )
        }
    )


def _enclosing_function(tree: ast.AST, line: int) -> str:
    """The innermost function that holds the line, or ``<module>``."""
    holding = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
        and node.lineno <= line <= (node.end_lineno or node.lineno)
    ]
    return max(holding, key=lambda node: node.lineno).name if holding else "<module>"


def _users(tree: ast.AST, package: str) -> set[str]:
    """The functions of a file that use the module."""
    return {_enclosing_function(tree, line) for line in _uses(tree, package)}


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


# File -> the functions that use the module (#3400): the helper that prepares
# the workspace after a sign-in, the reader for a session of the profile, the
# plan the request limits read for such a session, the context such a session
# sees marked as the default one, and the workspace an MCP
# connection of the profile is confined to (#3419).
# Each imports it inside the function, after the default profile has returned.
USERS = {
    "api/routes/contexts.py": {"_contexts_of_profile"},
    "api/routes/auth.py": {"_prepare_profile_workspace"},
    "auth/dependencies.py": {"_session_workspace_id"},
    "mcp_server/profile_connection.py": {"resolve_profile_connection"},
    "services/request_limits.py": {"session_allowance"},
}


def test_the_users_of_the_module_are_the_listed_functions() -> None:
    users = {
        file: functions
        for file, tree in _trees()
        if file != MODULE and (functions := _users(tree, _package(file)))
    }
    assert users == USERS


@pytest.mark.parametrize(
    ("source", "function"),
    [
        ("from services import profile_workspace\n\ndef f():\n    pass", "<module>"),
        (
            "def outer():\n"
            "    async def inner():\n"
            "        from services.profile_workspace import ensure_profile_workspace\n"
            "    return inner",
            "inner",
        ),
    ],
)
def test_a_use_belongs_to_the_innermost_function(source: str, function: str) -> None:
    assert _users(ast.parse(source), "api.routes") == {function}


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
        "from services.profile_workspace import ensure_profile_workspace as allocate",
        "run('services.profile_workspace:ensure_profile_workspace')",
        "JOBS = {'allocate': 'services.profile_workspace.ensure_profile_workspace'}",
        "import_module('.profile_workspace', 'services')",
        "getattr(module, 'ensure_profile_workspace')",
        "run(f'services.profile_workspace:{name}')",
    ],
)
def test_the_scan_sees_a_caller(source: str) -> None:
    assert _uses(ast.parse(source), "api.routes") == [1]


@pytest.mark.parametrize(
    ("package", "source"),
    [
        ("services", "from .profile_workspace import ensure_profile_workspace as allocate"),
        ("services", "from .profile_workspace import ProfileWorkspaceStatus"),
        ("services", "from . import profile_workspace"),
        ("services", "from . import workspace_service, profile_workspace as pw"),
        ("services.operations", "from ..profile_workspace import ensure_profile_workspace as a"),
        ("services.operations", "from .. import profile_workspace as pw"),
        ("api.routes", "from ...services.profile_workspace import ProfileWorkspaceStatus"),
        ("api.routes", "from ...services import profile_workspace as pw"),
    ],
)
def test_the_scan_sees_a_relative_import(package: str, source: str) -> None:
    assert _uses(ast.parse(source), package) == [1]


@pytest.mark.parametrize(
    "source",
    [
        "# ensure_profile_workspace",
        "from . import workspace_service",
        "from .workspace_service import WorkspaceService",
        "from .. import services",
        "logger.info('profile_workspace_created')",
        "'''See services.profile_workspace.ensure_profile_workspace.'''",
        "from services import workspace_service",
        "ensure_personal_workspace(db)",
    ],
)
def test_the_scan_ignores_a_comment_and_an_unrelated_name(source: str) -> None:
    assert _uses(ast.parse(source), "services") == []


@pytest.mark.parametrize(
    ("file", "package"),
    [
        ("main.py", ""),
        ("services/x.py", "services"),
        ("services/__init__.py", "services"),
        ("services/operations/x.py", "services.operations"),
    ],
)
def test_the_package_of_a_file(file: str, package: str) -> None:
    assert _package(file) == package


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
    package = _package(MODULE)
    imported = {name for node in ast.walk(tree) for name in _imported_modules(node, package)}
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
    use_profiles(monkeypatch, SECOND, LISTED)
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


# --- the default context of a connection ---


@pytest.mark.asyncio
@pytest.mark.parametrize("profile_id", ["third", "listed", "default"])
async def test_the_default_context_of_no_enabled_profile_raises_before_any_statement(
    monkeypatch, profile_id: str
) -> None:
    use_profiles(monkeypatch, SECOND, LISTED)
    with pytest.raises(HostProfileNotEnabledError):
        await profile_default_context_id(
            _UntouchedSession(),  # type: ignore[arg-type]
            uuid4(),
            host_profile=profile_id,
        )


_CONTEXT = uuid4()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("pick", "expected"),
    [
        (_Pick(_CONTEXT, True), _CONTEXT),
        (_Pick(_CONTEXT, False), _CONTEXT),
        (_Pick(None, False), None),
        (None, None),
    ],
    ids=["named", "oldest", "none-live", "never-held"],
)
async def test_the_default_context_is_the_one_the_allocation_picks(
    monkeypatch, pick: _Pick | None, expected: UUID | None
) -> None:
    use_profiles(
        monkeypatch, replace(SECOND, workspace=WorkspaceAllocation(initial_context_name="notes"))
    )
    workspace_id, session = uuid4(), _UntouchedSession()
    asked: list[tuple[Any, ...]] = []

    async def pick_context(*args: Any) -> _Pick | None:
        asked.append(args)
        return pick

    monkeypatch.setattr("services.profile_workspace._pick_context", pick_context)
    found = await profile_default_context_id(
        session,  # type: ignore[arg-type]
        workspace_id,
        host_profile="second",
    )
    assert found == expected
    assert asked == [(session, workspace_id, "notes")]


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
