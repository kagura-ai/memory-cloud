"""DB contract for g02 (#3393): ``reranker_key_notices``.

- upgrade creates the empty table with its keys, CHECK and indexes, as the
  model declares them, and changes no stored key; it can be run again and runs
  offline;
- the rows go with the account and with the workspace, not with the key;
- downgrade drops the table and leaves the keys, and refuses before that when a
  lower target is refused by a registered floor.
"""

from __future__ import annotations

import importlib.util
import io
from collections.abc import Iterator
from contextlib import redirect_stdout
from pathlib import Path
from uuid import uuid4

import pytest
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from sqlalchemy import text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import IntegrityError

from alembic import command
from models.reranker_key_notice import RerankerKeyNotice
from tests.integration.test_alembic_migrations import (
    _alembic_at_test_db,
    _get_alembic_config,
    _reset_alembic_state,
    _sync_engine,
)

_MIGRATION_PATH = (
    Path(__file__).resolve().parents[2] / "alembic" / "versions" / "g02_3393_reranker_key_notice.py"
)
_TABLE = "reranker_key_notices"


def _migration_module():
    spec = importlib.util.spec_from_file_location("_g02_3393_migration", _MIGRATION_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_MODULE = _migration_module()
G02_REV = _MODULE.revision
PRIOR_REV = _MODULE.down_revision


def _upgrade(rev: str) -> None:
    with _alembic_at_test_db():
        command.upgrade(_get_alembic_config(), rev)


def _downgrade(rev: str) -> None:
    with _alembic_at_test_db():
        command.downgrade(_get_alembic_config(), rev)


def _version(conn: Connection) -> str:
    return conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()


def _exists(conn: Connection) -> bool:
    return conn.scalar(text(f"SELECT to_regclass('{_TABLE}')")) is not None


class _Seed:
    """Two accounts, a workspace of the first one and a reranker key in it."""

    def __init__(self, engine: Engine) -> None:
        self.engine = engine
        self.owner = f"g02-{uuid4().hex[:8]}"
        self.other = f"g02-{uuid4().hex[:8]}"
        self.workspace_id = uuid4()

    def run(self, sql: str, **params: object) -> None:
        with self.engine.begin() as conn:
            conn.execute(text(sql), params)

    def create(self) -> None:
        for user_id in (self.owner, self.other):
            self.run(
                "INSERT INTO users (email, user_id, role, timezone, locale, is_initial_admin)"
                " VALUES (:e, :u, 'user', 'UTC', 'en', false)",
                u=user_id,
                e=f"{user_id}@example.org",
            )
        self.run(
            "INSERT INTO workspaces (id, name, owner_user_id, plan_name)"
            " VALUES (:ws, 'g02', :u, 'free')",
            ws=self.workspace_id,
            u=self.owner,
        )
        self.run(
            "INSERT INTO external_api_keys (key_name, provider, encrypted_value, user_id,"
            " workspace_id) VALUES ('VOYAGE_API_KEY', 'voyage', 'x', :u, :ws)",
            ws=self.workspace_id,
            u=self.owner,
        )

    def acknowledge(self, user_id: str, provider: str = "voyage") -> None:
        self.run(
            f"INSERT INTO {_TABLE} (user_id, workspace_id, provider, notice_version)"
            " VALUES (:u, :ws, :p, 'v1')",
            u=user_id,
            ws=self.workspace_id,
            p=provider,
        )

    def count(self, table: str) -> int:
        with self.engine.begin() as conn:
            return conn.execute(
                text(f"SELECT count(*) FROM {table} WHERE workspace_id = :ws"),
                {"ws": self.workspace_id},
            ).scalar_one()

    def cleanup(self) -> None:
        self.run("DELETE FROM workspaces WHERE id = :ws", ws=self.workspace_id)
        self.run("DELETE FROM users WHERE user_id IN (:a, :b)", a=self.owner, b=self.other)


@pytest.fixture
def seed() -> Iterator[_Seed]:
    """A schema at the prior revision with the seeded rows; left at head."""
    _reset_alembic_state()
    engine = _sync_engine()
    seeded = _Seed(engine)
    try:
        _upgrade(PRIOR_REV)
        seeded.create()
        yield seeded
    finally:
        try:
            _upgrade("head")
            seeded.cleanup()
        finally:
            engine.dispose()


def test_the_revision_id() -> None:
    assert G02_REV == "g02_3393_reranker_key_notice"
    assert len(G02_REV) <= 32
    assert PRIOR_REV == "g01_3401_terms_source_start"


def test_upgrade_creates_the_table_the_model_declares(seed: _Seed) -> None:
    with seed.engine.begin() as conn:
        assert not _exists(conn)
    _upgrade(G02_REV)
    with seed.engine.begin() as conn:
        assert _version(conn) == G02_REV
        context = MigrationContext.configure(
            conn,
            opts={
                "include_object": lambda obj, name, type_, _reflected, _to: (
                    name == _TABLE if type_ == "table" else obj.table.name == _TABLE
                ),
                "compare_server_default": True,
            },
        )
        assert compare_metadata(context, RerankerKeyNotice.metadata) == []
        cascades = conn.execute(
            text(
                "SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint"
                " WHERE conrelid = CAST(:t AS regclass) AND contype = 'f' ORDER BY oid"
            ),
            {"t": _TABLE},
        ).all()
    # users first: the order an insert checks (and locks) them in.
    assert [name for name, _ in cascades] == [
        "fk_reranker_key_notices_user",
        "fk_reranker_key_notices_workspace",
    ]
    assert all("ON DELETE CASCADE" in definition for _, definition in cascades)
    assert (seed.count(_TABLE), seed.count("external_api_keys")) == (0, 1)
    with pytest.raises(IntegrityError, match="valid_reranker_key_notice_provider"):
        seed.acknowledge(seed.owner, "openai")


def test_upgrade_can_be_run_again(seed: _Seed) -> None:
    _upgrade(G02_REV)
    seed.acknowledge(seed.owner)
    with _alembic_at_test_db():
        command.stamp(_get_alembic_config(), PRIOR_REV)
    _upgrade(G02_REV)
    assert seed.count(_TABLE) == 1


def test_a_row_goes_with_the_account_and_the_workspace_not_with_the_key(seed: _Seed) -> None:
    _upgrade(G02_REV)
    seed.acknowledge(seed.owner)
    seed.acknowledge(seed.other, "cohere")
    seed.run("DELETE FROM external_api_keys WHERE workspace_id = :ws", ws=seed.workspace_id)
    assert seed.count(_TABLE) == 2
    seed.run("DELETE FROM users WHERE user_id = :u", u=seed.other)
    assert seed.count(_TABLE) == 1
    seed.run("DELETE FROM workspaces WHERE id = :ws", ws=seed.workspace_id)
    assert seed.count(_TABLE) == 0


def test_downgrade_drops_the_table_and_keeps_the_keys(seed: _Seed) -> None:
    _upgrade(G02_REV)
    seed.acknowledge(seed.owner)
    _downgrade(PRIOR_REV)
    with seed.engine.begin() as conn:
        assert not _exists(conn)
        assert _version(conn) == PRIOR_REV
    assert seed.count("external_api_keys") == 1
    _upgrade(G02_REV)
    assert seed.count(_TABLE) == 0


def test_a_lower_target_is_refused_before_the_table_is_dropped(seed: _Seed) -> None:
    _upgrade(G02_REV)
    seed.acknowledge(seed.owner)
    seed.run(
        "INSERT INTO terms_acceptances (user_id, version, source) VALUES (:u, 'v1', 'start')",
        u=seed.owner,
    )
    with pytest.raises(RuntimeError, match="cannot go below g01_"):
        _downgrade("g00_3385_host_profile_access")
    with seed.engine.begin() as conn:
        assert _version(conn) == G02_REV
    assert seed.count(_TABLE) == 1


def test_upgrade_runs_offline() -> None:
    config = _get_alembic_config()
    out = io.StringIO()
    config.output_buffer = out
    with redirect_stdout(io.StringIO()), _alembic_at_test_db():
        command.upgrade(config, f"{PRIOR_REV}:{G02_REV}", sql=True)
    script = out.getvalue()
    assert f"CREATE TABLE IF NOT EXISTS {_TABLE}" in script
    assert script.index("COMMIT;") < script.index("CREATE TABLE")
