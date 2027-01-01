"""DB contract for g04 (#3410): the index on the grant id of ``oauth_tokens``.

- upgrade builds the partial index ``ix_oauth_tokens_grant_id``, valid;
- an interrupted build (the index left INVALID) is finished by running the
  upgrade again;
- downgrade drops it; the round trip is repeatable;
- a downgrade below g03 that the floor of g03 refuses is refused before the
  index is dropped; a downgrade to g03 itself is not refused;
- one that stops at a lock below g04 leaves g04 stamped without its index.
"""

from __future__ import annotations

import importlib.util
from collections.abc import Iterator
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.dialects import postgresql
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import DBAPIError

from alembic import command
from models.auth import OAuth2Token
from tests.integration.test_alembic_migrations import (
    _alembic_at_test_db,
    _get_alembic_config,
    _reset_alembic_state,
    _sync_engine,
)
from tests.integration.test_f70_3055_commit_point_lock_db import _lock_timeout

_MIGRATION_PATH = (
    Path(__file__).resolve().parents[2]
    / "alembic"
    / "versions"
    / "g04_3410_oauth_grant_id_index.py"
)


def _migration_module():
    spec = importlib.util.spec_from_file_location("_oauth_grant_id_index", _MIGRATION_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_MODULE = _migration_module()
G04_REV = _MODULE.revision
PRIOR_REV = _MODULE.down_revision
_G02_REV = "g02_3393_reranker_key_notice"
_INDEX = "ix_oauth_tokens_grant_id"
_CLIENT = "g04-client"


def _index(conn: Connection) -> tuple[bool, str] | None:
    row = conn.execute(
        text(
            "SELECT i.indisvalid, pg_get_indexdef(i.indexrelid) FROM pg_index i"
            " JOIN pg_class c ON c.oid = i.indexrelid WHERE c.relname = :n"
        ),
        {"n": _INDEX},
    ).first()
    return None if row is None else (bool(row[0]), str(row[1]))


def _version(conn: Connection) -> str:
    return conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()


def _upgrade(rev: str) -> None:
    with _alembic_at_test_db():
        command.upgrade(_get_alembic_config(), rev)


def _downgrade(rev: str) -> None:
    with _alembic_at_test_db():
        command.downgrade(_get_alembic_config(), rev)


@pytest.fixture
def engine() -> Iterator[Engine]:
    """A schema at the revision before; left at head."""
    _reset_alembic_state()
    sync = _sync_engine()
    try:
        _upgrade(PRIOR_REV)
        yield sync
    finally:
        try:
            _upgrade("head")
        finally:
            sync.dispose()


@pytest.fixture
def profile_client(engine: Engine) -> Iterator[None]:
    """One client of an additional host profile: it holds the floor of g03."""
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO oauth_clients (client_id, client_secret_hash, client_name,"
                " redirect_uris, grant_types, response_types, scope,"
                " token_endpoint_auth_method, provider, host_profile_id)"
                " VALUES (:key, '', 'Client', '[]', '[\"authorization_code\"]', '[\"code\"]',"
                " 'memory:read', 'none', 'custom', 'second')"
            ),
            {"key": _CLIENT},
        )
    try:
        yield
    finally:
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM oauth_clients WHERE client_id = :key"), {"key": _CLIENT})


def _assert_as_upgraded(engine: Engine) -> None:
    with engine.begin() as conn:
        found = _index(conn)
        assert found is not None
        valid, definition = found
        assert valid
        assert "ON public.oauth_tokens" in definition
        assert definition.endswith("(grant_id) WHERE (grant_id IS NOT NULL)")
        assert "UNIQUE" not in definition
        assert _version(conn) == G04_REV


def test_the_revision_ids() -> None:
    assert G04_REV == "g04_3410_oauth_grant_id_index"
    assert len(G04_REV) <= 32
    assert PRIOR_REV == "g03_3405_oauth_host_profile"


def test_upgrade_rerun_downgrade_round_trip(engine: Engine) -> None:
    with engine.begin() as conn:
        assert _index(conn) is None

    _upgrade(G04_REV)
    _assert_as_upgraded(engine)

    # An interrupted build: the index left INVALID, the version still at the
    # prior revision. Running the upgrade again finishes it.
    with engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE pg_index SET indisvalid = false"
                " WHERE indexrelid = 'ix_oauth_tokens_grant_id'::regclass"
            )
        )
    with _alembic_at_test_db():
        command.stamp(_get_alembic_config(), PRIOR_REV)
    _upgrade(G04_REV)
    _assert_as_upgraded(engine)

    _downgrade(PRIOR_REV)
    with engine.begin() as conn:
        assert _index(conn) is None
        assert _version(conn) == PRIOR_REV

    # Repeatable.
    _upgrade(G04_REV)
    _assert_as_upgraded(engine)


@pytest.mark.usefixtures("profile_client")
def test_a_refused_lower_target_keeps_the_index(engine: Engine) -> None:
    _upgrade(G04_REV)
    with pytest.raises(RuntimeError, match="cannot go below g03_"):
        _downgrade(_G02_REV)
    _assert_as_upgraded(engine)


@pytest.mark.usefixtures("profile_client")
def test_a_downgrade_to_the_revision_before_is_not_refused(engine: Engine) -> None:
    _upgrade(G04_REV)
    _downgrade(PRIOR_REV)
    with engine.begin() as conn:
        assert _index(conn) is None
        assert _version(conn) == PRIOR_REV


def test_a_stop_below_leaves_the_revision_without_its_index(engine: Engine) -> None:
    """The drop is committed; stamping the revision before and upgrading builds it again."""
    _upgrade(G04_REV)
    with engine.connect() as blocker:
        blocker.execute(text("LOCK TABLE oauth_clients IN ACCESS SHARE MODE"))
        try:
            with pytest.raises(DBAPIError) as excinfo, _lock_timeout("300ms"):
                _downgrade(_G02_REV)
        finally:
            blocker.rollback()
    assert getattr(excinfo.value.orig, "sqlstate", None) == "55P03"
    with engine.begin() as conn:
        assert _index(conn) is None
        assert _version(conn) == G04_REV

    with _alembic_at_test_db():
        command.stamp(_get_alembic_config(), PRIOR_REV)
    _upgrade(G04_REV)
    _assert_as_upgraded(engine)


def test_the_model_mirrors_the_index() -> None:
    """The create_all schema carries the same index (the drift test)."""
    (index,) = [index for index in OAuth2Token.__table__.indexes if index.name == _INDEX]
    assert [column.name for column in index.columns] == ["grant_id"]
    assert index.unique is False
    predicate = index.dialect_options["postgresql"]["where"]
    assert str(predicate.compile(dialect=postgresql.dialect())) == "grant_id IS NOT NULL"
