"""Which workspaces a request reaches: the rule by itself (#3423). No database."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import aliased

from models.auth import Workspace
from services import workspace_side
from services.workspace_side import (
    id_in_scope,
    in_scope_clause,
    key_workspace_clause,
    request_side,
    row_in_scope,
)
from tests.auth._host_profiles import LISTED, SECOND, use_profiles

STANDARD_SQL = "workspaces.host_profile_id IS NULL"


def _sql(clauses: list[Any]) -> list[str]:
    return [
        str(c.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))
        for c in clauses
    ]


def _row(profile: str | None) -> Workspace:
    return Workspace(name="w", owner_user_id="u", host_profile_id=profile)


def _db(*answers: Any) -> Any:
    db = MagicMock()
    db.info = {}
    db.scalar = AsyncMock(side_effect=list(answers))
    return db


@pytest.fixture(params=["empty", "listed", "enabled"])
def configured(request, monkeypatch) -> str:
    use_profiles(
        monkeypatch, *{"empty": (), "listed": (LISTED,), "enabled": (SECOND,)}[request.param]
    )
    return request.param


async def test_without_a_side_there_is_no_rule(configured: str) -> None:
    db = _db()
    for profile in (None, "second", "third"):
        assert row_in_scope(_row(profile)) is True
    assert await id_in_scope(db, uuid4()) is True
    assert in_scope_clause() == []
    db.scalar.assert_not_awaited()


def test_the_default_side_judges_a_loaded_row_by_its_column(configured: str) -> None:
    """Also after the setting was emptied."""
    with request_side("default"):
        assert row_in_scope(_row(None)) is True
        assert row_in_scope(_row("second")) is False


async def test_the_default_side_asks_about_an_id_only_while_an_entry_is_listed(
    configured: str,
) -> None:
    db = _db("second", None)
    standard, profile = uuid4(), uuid4()
    with request_side("default"):
        if configured == "empty":
            assert await id_in_scope(db, profile) is True
            assert in_scope_clause() == []
            db.scalar.assert_not_awaited()
            return
        assert await id_in_scope(db, profile) is False
        # A standard workspace, and one that does not exist: the caller's own not-found follows.
        assert await id_in_scope(db, standard) is True
        assert await id_in_scope(db, profile) is False
        assert _sql(in_scope_clause()) == [STANDARD_SQL]
    assert db.scalar.await_count == 2


async def test_a_profile_reaches_its_own_workspaces(monkeypatch) -> None:
    use_profiles(monkeypatch, SECOND)
    own, missing = uuid4(), uuid4()
    db = _db(own, None, None)
    with request_side("second"):
        assert row_in_scope(_row("second")) is True
        assert row_in_scope(_row("third")) is False
        assert row_in_scope(_row(None)) is False
        assert _sql(in_scope_clause()) == ["workspaces.host_profile_id = 'second'"]
        for _ in range(2):  # one read per session, profile and id
            assert await id_in_scope(db, own) is True
            assert await id_in_scope(db, missing) is False
    assert db.scalar.await_count == 2
    assert "workspace_kinds" not in db.info
    with request_side("third"):
        assert await id_in_scope(db, own) is False
    assert db.scalar.await_count == 3


def test_the_clauses_take_an_alias(monkeypatch) -> None:
    use_profiles(monkeypatch, LISTED)
    other = aliased(Workspace, name="w")
    assert _sql(key_workspace_clause(other)) == ["w.host_profile_id IS NULL"]
    with request_side("default"):
        assert _sql(in_scope_clause(other)) == ["w.host_profile_id IS NULL"]
    with request_side("second"):
        assert _sql(in_scope_clause(other)) == ["w.host_profile_id = 'second'"]


@pytest.mark.parametrize("side", [None, "default", "second"])
def test_the_condition_of_a_key_depends_on_the_list_alone(configured: str, side) -> None:
    expected = [] if configured == "empty" else [STANDARD_SQL]
    if side is None:
        assert _sql(key_workspace_clause()) == expected
    else:
        with request_side(side):
            assert _sql(key_workspace_clause()) == expected


def test_the_side_ends_with_its_block() -> None:
    with pytest.raises(RuntimeError):
        with request_side("default"):
            with request_side("second"):
                assert workspace_side._request_side.get() == "second"
            assert workspace_side._request_side.get() == "default"
            raise RuntimeError
    assert workspace_side._request_side.get() is None


async def test_a_failed_read_is_an_error(monkeypatch) -> None:
    use_profiles(monkeypatch, SECOND)
    for side in ("default", "second"):
        with request_side(side):
            with pytest.raises(ConnectionError):
                await id_in_scope(_db(ConnectionError()), uuid4())


async def test_a_session_stand_in_without_a_memo_is_read_every_time(monkeypatch) -> None:
    use_profiles(monkeypatch, SECOND)
    db, own = _db(None, None), uuid4()
    db.info = MagicMock()
    with request_side("second"):
        assert await id_in_scope(db, own) is False
        assert await id_in_scope(db, own) is False
    assert db.scalar.await_count == 2
