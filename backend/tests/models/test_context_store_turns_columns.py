"""#3091: the ``store_turns`` columns of ``contexts`` and their CHECKs (no database).

The two CHECK texts of ``models.auth.Context`` are byte-identical to the
migration's ``_CHECKS`` (the create_all-versus-alembic drift test reads the
database; this one keeps the two literals together), and the boolean defaults
to false on both sides.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

from sqlalchemy import CheckConstraint

from models.auth import Context

_MIGRATION = (
    Path(__file__).resolve().parents[2] / "alembic" / "versions" / "f78_3091_store_turns.py"
)


def _migration():
    spec = importlib.util.spec_from_file_location("f78_3091_store_turns", _MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _model_checks() -> dict[str, str]:
    return {
        str(c.name): str(c.sqltext)
        for c in Context.__table__.constraints
        if isinstance(c, CheckConstraint) and str(c.name).startswith("ck_contexts_")
    }


def test_the_check_texts_equal_the_migration() -> None:
    assert _model_checks() == _migration()._CHECKS


def test_the_revision_follows_the_column_drop() -> None:
    module = _migration()
    assert module.revision == "f78_3091_store_turns"
    assert module.down_revision == "f77_3077_drop_selector_columns"


def test_the_columns() -> None:
    table = Context.__table__
    assert table.c.store_turns.nullable is False
    assert str(table.c.store_turns.server_default.arg) == "false"
    assert table.c.store_turns_changed_at.type.timezone is True
    assert table.c.store_turns_changed_by.type.length == 255
    assert table.c.turn_retention_days.nullable is True
    # No constraint name may contain the substrings the slug-conflict mapping reads.
    for name in _model_checks():
        assert "resource_id" not in name and "unique" not in name
