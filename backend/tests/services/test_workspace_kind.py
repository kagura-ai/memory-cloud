"""The kind of a workspace is read from its column alone (#3378), and an
operation is refused by it (#3394). No database."""

from __future__ import annotations

import ast
import inspect
import re
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any, get_args
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from sqlalchemy import CheckConstraint, String, create_engine, func, select
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import Session, aliased
from sqlalchemy.schema import CreateTable

from config import host_profiles
from db.migration_helpers import WORKSPACE_KIND_REVISION
from models.auth import WORKSPACE_KIND_PROFILE, WORKSPACE_KIND_STANDARD, User, Workspace
from services import workspace_kind
from services.workspace_kind import (
    RESTRICTED_ACTIONS,
    RestrictedAction,
    assert_standard_workspace,
    is_profile_row,
    is_profile_workspace_id,
    is_standard,
    refuse_on_profile_workspace,
)
from utils.exceptions import WorkspaceKindRestrictedError

_REVISION_FILE = (
    Path(__file__).resolve().parents[2] / "alembic" / "versions" / f"{WORKSPACE_KIND_REVISION}.py"
)


def _sql(clause: Any) -> str:
    return str(clause.compile(dialect=postgresql.dialect()))


def test_is_standard_is_the_null_test() -> None:
    assert _sql(is_standard()) == "workspaces.host_profile_id IS NULL"
    assert _sql(is_standard(aliased(Workspace, name="w"))) == "w.host_profile_id IS NULL"


def test_kind_follows_the_column() -> None:
    """An unflushed row built without the column is standard."""
    assert (WORKSPACE_KIND_STANDARD, WORKSPACE_KIND_PROFILE) == ("standard", "profile")
    assert Workspace(name="w", owner_user_id="u").kind == "standard"
    assert Workspace(name="w", owner_user_id="u", host_profile_id="second").kind == "profile"


def test_the_model_declares_the_index_and_the_check() -> None:
    table = Workspace.__table__
    index = next(i for i in table.indexes if i.name == "ux_workspaces_owner_host_profile")
    assert index.unique
    assert [c.name for c in index.columns] == ["owner_user_id", "host_profile_id"]
    assert str(index.dialect_options["postgresql"]["where"]) == (
        "host_profile_id IS NOT NULL AND deleted_at IS NULL"
    )
    assert "valid_workspace_host_profile_id" in {
        c.name for c in table.constraints if isinstance(c, CheckConstraint)
    }
    column = table.c.host_profile_id
    assert column.nullable
    assert isinstance(column.type, String) and column.type.length == 64
    assert column.default is None and column.server_default is None


def test_the_check_is_part_of_the_postgresql_table() -> None:
    ddl = str(CreateTable(Workspace.__table__).compile(dialect=postgresql.dialect()))
    assert (
        "CONSTRAINT valid_workspace_host_profile_id CHECK (host_profile_id IS NULL OR "
        "(host_profile_id ~ '^[a-z0-9][a-z0-9._-]{0,63}$' AND host_profile_id <> 'default'))"
    ) in ddl


def test_the_check_and_the_column_follow_the_settings_parser() -> None:
    """An id that ``HOST_PROFILES`` accepts can be stored, and no other id."""
    check = next(
        c
        for c in Workspace.__table__.constraints
        if isinstance(c, CheckConstraint) and c.name == "valid_workspace_host_profile_id"
    )
    sql = str(check.sqltext)
    pattern = "'^" + host_profiles._ID_RE.pattern + "$'"
    assert re.findall(r"host_profile_id ~ ('[^']*')", sql) == [pattern]
    reserved = f"host_profile_id <> '{host_profiles.DEFAULT_PROFILE_ID}'"
    assert re.findall(r"host_profile_id <> '[^']*'", sql) == [reserved]

    revision = _REVISION_FILE.read_text(encoding="utf-8")
    assert f"host_profile_id ~ {pattern}" in revision
    assert reserved in revision

    column_type = Workspace.__table__.c.host_profile_id.type
    assert isinstance(column_type, String) and column_type.length is not None
    accepted = [
        n for n in range(column_type.length * 2 + 1) if host_profiles._ID_RE.fullmatch("a" * n)
    ]
    assert max(accepted) == column_type.length


def test_the_tables_can_be_created_on_sqlite() -> None:
    """Several API tests build a few tables on SQLite, which has no ``~``.

    The unique index is not partial there; the NULLs of standard workspaces
    are distinct, so one owner still has any number of them.
    """
    engine = create_engine("sqlite://")
    try:
        User.__table__.create(engine)
        Workspace.__table__.create(engine)
        with Session(engine) as db:
            db.add_all(Workspace(id=uuid4(), name=name, owner_user_id="u") for name in ("a", "b"))
            db.commit()
            assert db.scalar(select(func.count()).select_from(Workspace)) == 2
    finally:
        engine.dispose()


def test_the_module_reads_no_setting() -> None:
    """A workspace keeps its kind when its profile leaves ``HOST_PROFILES``."""
    tree = ast.parse(Path(workspace_kind.__file__).read_text(encoding="utf-8"))
    imported = {
        node.module or "" for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
    } | {
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    }
    assert "models.auth" in imported
    assert not {name for name in imported if name.split(".")[0] == "config"}


class KindSession:
    """A session that answers ``scalar`` from a queue and records each read."""

    def __init__(self, *answers: Any) -> None:
        self.info: dict[str, Any] = {}
        self.answers = list(answers)
        self.reads: list[str] = []
        self.unflushed: list[bool] = []
        self._no_autoflush = False

    @property
    @contextmanager
    def no_autoflush(self) -> Iterator[None]:
        self._no_autoflush = True
        try:
            yield
        finally:
            self._no_autoflush = False

    async def scalar(self, statement: Any) -> Any:
        self.reads.append(" ".join(_sql(statement).split()))
        self.unflushed.append(self._no_autoflush)
        return self.answers.pop(0)


def test_the_vocabulary_of_restricted_actions() -> None:
    assert get_args(RestrictedAction) == (
        "member_add",
        "invitation_create",
        "invitation_accept",
        "member_role_change",
        "ownership_transfer",
        "workspace_delete",
        "share_key_create",
        "resource_token_create",
        "connector_create",
        "agent_register",
        "feed_setup",
        "plan_change",
        "billing_entitlement_change",
        "addon_grant",
        "spend_cap_change",
        "integration_eligibility_change",
        "billing_handoff",
        "api_key_create",
    )
    assert isinstance(RESTRICTED_ACTIONS, frozenset)
    assert frozenset(get_args(RestrictedAction)) == RESTRICTED_ACTIONS


@pytest.mark.parametrize(
    ("check", "signature", "awaited"),
    [
        (is_profile_row, "(workspace: 'Workspace') -> 'bool'", False),
        (
            refuse_on_profile_workspace,
            "(workspace: 'Workspace', *, action: 'RestrictedAction') -> 'None'",
            False,
        ),
        (
            is_profile_workspace_id,
            "(db: 'AsyncSession', workspace_id: 'UUID') -> 'bool'",
            True,
        ),
        (
            assert_standard_workspace,
            "(db: 'AsyncSession', workspace_id: 'UUID', *, action: 'RestrictedAction') -> 'None'",
            True,
        ),
    ],
)
def test_the_signature_of_each_check(check: Any, signature: str, awaited: bool) -> None:
    assert str(inspect.signature(check)) == signature
    assert inspect.iscoroutinefunction(check) is awaited


def test_a_loaded_row_is_read_from_its_attribute() -> None:
    assert is_profile_row(Workspace(host_profile_id=None)) is False
    assert is_profile_row(Workspace(host_profile_id="second")) is True
    stand_in: Any = MagicMock()
    assert is_profile_row(stand_in) is False
    stand_in = SimpleNamespace(host_profile_id=None)
    assert is_profile_row(stand_in) is False
    stand_in = SimpleNamespace()
    with pytest.raises(AttributeError):
        is_profile_row(stand_in)


@pytest.mark.parametrize("action", get_args(RestrictedAction))
def test_a_loaded_row_refuses_every_action(action: RestrictedAction) -> None:
    refuse_on_profile_workspace(Workspace(host_profile_id=None), action=action)
    with pytest.raises(WorkspaceKindRestrictedError) as refused:
        refuse_on_profile_workspace(Workspace(host_profile_id="second"), action=action)
    assert refused.value.details == {"reason": "workspace_kind", "action": action}


async def test_the_id_form_reads_once_per_session_and_workspace() -> None:
    profile, standard = uuid4(), uuid4()
    db: Any = KindSession("second", None)
    for _ in range(2):
        assert await is_profile_workspace_id(db, profile) is True
        assert await is_profile_workspace_id(db, standard) is False
    assert len(db.reads) == 2
    assert db.info == {"workspace_kinds": {profile: True, standard: False}}

    other: Any = KindSession("second")
    assert await is_profile_workspace_id(other, profile) is True
    assert len(other.reads) == 1


async def test_the_id_form_reads_one_column_without_a_lock_or_a_flush() -> None:
    db: Any = KindSession(None)
    await is_profile_workspace_id(db, uuid4())
    assert db.reads == [
        "SELECT workspaces.host_profile_id FROM workspaces WHERE workspaces.id = %(id_1)s::UUID"
    ]
    assert db.unflushed == [True]


async def test_a_memo_that_is_no_bool_is_read_again() -> None:
    workspace_id = uuid4()
    db: Any = KindSession("second")
    db.info["workspace_kinds"] = {workspace_id: MagicMock()}
    assert await is_profile_workspace_id(db, workspace_id) is True
    assert db.info == {"workspace_kinds": {workspace_id: True}}


async def test_a_session_stand_in_without_a_dict_is_not_memoised() -> None:
    db = AsyncMock()
    workspace_id = uuid4()
    for _ in range(2):
        assert await is_profile_workspace_id(db, workspace_id) is False
    assert db.scalar.await_count == 2


async def test_a_session_stand_in_needs_an_awaitable_scalar() -> None:
    with pytest.raises(TypeError):
        await is_profile_workspace_id(MagicMock(), uuid4())


async def test_the_id_form_refuses_and_shares_the_memo() -> None:
    standard, profile = uuid4(), uuid4()
    db: Any = KindSession(None, "second")
    await assert_standard_workspace(db, standard, action="billing_handoff")
    with pytest.raises(WorkspaceKindRestrictedError) as refused:
        await assert_standard_workspace(db, profile, action="share_key_create")
    assert refused.value.details == {"reason": "workspace_kind", "action": "share_key_create"}
    assert await is_profile_workspace_id(db, standard) is False
    assert await is_profile_workspace_id(db, profile) is True
    assert len(db.reads) == 2
