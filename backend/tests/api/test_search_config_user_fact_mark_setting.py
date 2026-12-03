"""#3095: a context's ``user_fact_mark`` setting (auto / off) on the search config.

The column, the schemas, :func:`stored_mark_setting`, the owner gate and its log
line, the REST route, the export and the MCP surfaces.
"""

from __future__ import annotations

from models.config import CONTEXT_USER_FACT_MARK_VALUES, ContextSearchConfig

# ------------------------------------------------------------------ model


def test_the_column_is_not_null_with_auto_as_default() -> None:
    column = ContextSearchConfig.__table__.c.user_fact_mark
    assert column.nullable is False
    assert column.server_default is not None
    assert column.server_default.arg == "auto"
    assert column.default is not None
    assert column.default.arg == "auto"
    assert CONTEXT_USER_FACT_MARK_VALUES == ("auto", "off")


def test_the_table_has_the_check() -> None:
    names = {c.name for c in ContextSearchConfig.__table__.constraints}
    assert "user_fact_mark_check" in names
    check = next(
        c for c in ContextSearchConfig.__table__.constraints if c.name == "user_fact_mark_check"
    )
    assert str(check.sqltext) == "user_fact_mark IN ('auto', 'off')"
