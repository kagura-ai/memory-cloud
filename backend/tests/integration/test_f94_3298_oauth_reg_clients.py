"""DB contract for f94 (#3298): the two registration allowlist tables.

- upgrade creates both tables empty, with the unique name key, the redirect
  URI as primary key, its index and the cascade from an entry to its URIs;
- downgrade drops both and leaves ``oauth_clients`` as it is;
- the round trip is repeatable.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.engine import Connection
from sqlalchemy.exc import IntegrityError

from alembic import command
from tests.integration.test_alembic_migrations import (
    _alembic_at_test_db,
    _get_alembic_config,
    _reset_alembic_state,
    _sync_engine,
)

_PATH = Path(__file__).resolve().parents[2] / "alembic/versions/f94_3298_oauth_reg_clients.py"
_SPEC = importlib.util.spec_from_file_location("_f94_3298_migration", _PATH)
assert _SPEC is not None and _SPEC.loader is not None
_MODULE = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_MODULE)
TABLES = ("oauth_registration_clients", "oauth_registration_client_uris")
URI = "https://client.example.com/cb"


def _exists(conn: Connection, table: str) -> bool:
    return conn.execute(text(f"SELECT to_regclass('public.{table}')")).scalar_one() is not None


def _entry(conn: Connection, name: str):
    return conn.execute(
        text(
            "INSERT INTO oauth_registration_clients (name, name_key)"
            " VALUES (:name, lower(:name)) RETURNING id, enabled, created_by, created_at"
        ),
        {"name": name},
    ).one()


def _add_uri(conn: Connection, client_id, uri: str = URI) -> None:
    conn.execute(
        text(
            "INSERT INTO oauth_registration_client_uris (redirect_uri, client_id, position)"
            " VALUES (:uri, :id, 0)"
        ),
        {"uri": uri, "id": client_id},
    )


def test_upgrade_downgrade_round_trip() -> None:
    _reset_alembic_state()
    engine = _sync_engine()
    config = _get_alembic_config()
    with _alembic_at_test_db():
        try:
            command.upgrade(config, _MODULE.down_revision)
            with engine.begin() as conn:
                assert not any(_exists(conn, table) for table in TABLES)
                conn.execute(
                    text(
                        "INSERT INTO oauth_clients (client_id, client_secret_hash, client_name, provider, redirect_uris,"
                        " grant_types, response_types, scope, token_endpoint_auth_method)"
                        " VALUES ('f94-client', 'none', 'Kept', 'operator_registered',"
                        " '[\"https://client.example.com/cb\"]', '[]', '[]', 'memory:read', 'none')"
                    )
                )
            for _ in range(2):
                command.upgrade(config, _MODULE.revision)
                with engine.begin() as conn:
                    for table in TABLES:
                        assert conn.execute(text(f"SELECT count(*) FROM {table}")).scalar_one() == 0
                    first = _entry(conn, "Example")
                    assert first.enabled is True
                    assert first.created_by is None
                    assert first.created_at is not None
                    _add_uri(conn, first.id)
                    second = _entry(conn, "Other")
                    for savepoint_write, constraint in (
                        (
                            lambda conn=conn: _entry(conn, "EXAMPLE"),
                            "uq_oauth_registration_clients_name_key",
                        ),
                        (
                            lambda conn=conn, id_=second.id: _add_uri(conn, id_),
                            "oauth_registration_client_uris_pkey",
                        ),
                    ):
                        with pytest.raises(IntegrityError, match=constraint), conn.begin_nested():
                            savepoint_write()
                    assert conn.execute(
                        text(
                            "SELECT to_regclass('ix_oauth_registration_client_uris_client_id')"
                            " IS NOT NULL"
                        )
                    ).scalar_one()
                    conn.execute(
                        text("DELETE FROM oauth_registration_clients WHERE id = :id"),
                        {"id": first.id},
                    )
                    assert (
                        conn.execute(
                            text("SELECT count(*) FROM oauth_registration_client_uris")
                        ).scalar_one()
                        == 0
                    )
                command.downgrade(config, _MODULE.down_revision)
                with engine.begin() as conn:
                    assert not any(_exists(conn, table) for table in TABLES)
                    assert (
                        conn.execute(
                            text(
                                "SELECT count(*) FROM oauth_clients WHERE client_id = 'f94-client'"
                            )
                        ).scalar_one()
                        == 1
                    )
            with engine.begin() as conn:
                conn.execute(text("DELETE FROM oauth_clients WHERE client_id = 'f94-client'"))
        finally:
            engine.dispose()
            command.upgrade(config, "head")
