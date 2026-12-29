"""``account_host_profiles`` and the two ``host_profile`` columns (#3385). No database."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from sqlalchemy import CheckConstraint, String, UniqueConstraint, create_engine, inspect

from models.account_host_profile import (
    PROFILE_ACCESS_ACTIVE,
    PROFILE_ACCESS_STATES,
    STARTED_VIA_VALUES,
    AccountHostProfile,
)
from models.auth import EmailSignupRequest, User
from models.terms import TermsAcceptance

SRC_DIR = Path(__file__).resolve().parents[2] / "src"
TABLE = AccountHostProfile.__table__


def _checks() -> dict[str, str]:
    return {
        str(c.name): str(c.sqltext) for c in TABLE.constraints if isinstance(c, CheckConstraint)
    }


def test_the_models_package_registers_the_table() -> None:
    """In a fresh interpreter: another test module may have imported the model."""
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import models.auth\n"
            "from db.base import Base\n"
            "assert 'account_host_profiles' in Base.metadata.tables\n"
            "assert 'account_host_profiles' in {t.name for t in Base.metadata.sorted_tables}\n",
        ],
        capture_output=True,
        text=True,
        check=False,
        cwd=SRC_DIR,
        env={**os.environ, "PYTHONPATH": str(SRC_DIR)},
        timeout=120,
    )
    assert result.returncode == 0, result.stderr[-2000:]


def test_the_constraints_have_the_migration_names() -> None:
    (unique,) = [c for c in TABLE.constraints if isinstance(c, UniqueConstraint)]
    assert unique.name == "uq_account_host_profiles_user_profile"
    assert [c.name for c in unique.columns] == ["user_id", "host_profile"]
    assert set(_checks()) == {
        "valid_account_host_profile_state",
        "valid_account_host_profile_started_via",
        "valid_account_host_profile_id",
    }
    (fk,) = TABLE.foreign_keys
    assert fk.name == "fk_account_host_profiles_user"
    assert fk.target_fullname == "users.user_id"
    assert fk.ondelete == "CASCADE"
    # Every read is by user_id, the leading column of the unique constraint.
    assert TABLE.indexes == set()


def test_the_vocabularies_are_the_checks() -> None:
    checks = _checks()
    for name, values in (
        ("valid_account_host_profile_state", PROFILE_ACCESS_STATES),
        ("valid_account_host_profile_started_via", STARTED_VIA_VALUES),
    ):
        text = checks[name]
        assert all(f"'{value}'" in text for value in values)
        assert text.count("'") == 2 * len(values)
    assert PROFILE_ACCESS_ACTIVE in PROFILE_ACCESS_STATES


def test_the_timestamps_are_timezone_aware() -> None:
    assert TABLE.c.started_at.type.timezone is True
    assert TABLE.c.started_at.server_default is not None
    assert TABLE.c.started_at.nullable is False
    assert TABLE.c.ended_at.type.timezone is True
    assert TABLE.c.ended_at.nullable is True


def test_the_profile_columns_of_the_two_tables() -> None:
    for model in (TermsAcceptance, EmailSignupRequest):
        table = model.__table__
        column = table.c.host_profile
        assert isinstance(column.type, String)
        assert column.type.length == 64
        assert column.nullable is True
        assert column.default is None
        assert column.server_default is None
        assert all(column.name not in index.columns for index in table.indexes)
        for constraint in table.constraints:
            assert column.name not in constraint.columns
            if isinstance(constraint, CheckConstraint):
                assert column.name not in str(constraint.sqltext)


def test_the_tables_can_be_created_on_sqlite() -> None:
    """Some fixtures build single tables on SQLite, which has no regex operator."""
    engine = create_engine("sqlite://")
    try:
        for model in (User, AccountHostProfile, TermsAcceptance, EmailSignupRequest):
            model.__table__.create(engine)
        found = {c["name"] for c in inspect(engine).get_check_constraints("account_host_profiles")}
    finally:
        engine.dispose()
    assert found == {"valid_account_host_profile_state", "valid_account_host_profile_started_via"}
