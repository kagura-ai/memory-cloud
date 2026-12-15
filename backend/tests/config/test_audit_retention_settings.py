"""Retention, suspension and all-workspace settings of the audit trails (#3166).

Defaults keep the behaviour of earlier releases: operation history 90 days,
``audit_logs`` kept, purges running, history only on entitled tiers. The
minimums sit one day above the windows the append-only triggers (#3166 PR D)
hard-code, so no configured purge can reach a row the database refuses to
delete.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from config.retention import (
    AUDIT_LOG_MIN_RETENTION_DAYS,
    AUDIT_TRAIL_MAX_RETENTION_DAYS,
    DEFAULT_OPERATION_HISTORY_RETENTION_DAYS,
    OPERATION_HISTORY_MIN_RETENTION_DAYS,
)
from config.settings import Settings

_ENV_KEYS = [
    "OPERATION_HISTORY_RETENTION_DAYS",
    "AUDIT_LOG_RETENTION_DAYS",
    "AUDIT_RETENTION_PURGES_SUSPENDED",
    "OPERATION_HISTORY_ALL_WORKSPACES",
]


@pytest.fixture
def clean_env(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    for key in _ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    return monkeypatch


def test_defaults_keep_the_earlier_behaviour(clean_env: pytest.MonkeyPatch) -> None:
    s = Settings(_env_file=None)
    assert s.operation_history_retention_days == 90 == DEFAULT_OPERATION_HISTORY_RETENTION_DAYS
    assert s.audit_log_retention_days == 0
    assert s.audit_retention_purges_suspended is False
    assert s.operation_history_all_workspaces is False


def test_minimums_sit_one_day_above_the_trigger_floors() -> None:
    """PR D's triggers refuse deleting operation history newer than 29 days
    and ``audit_logs`` rows newer than 89 days; the settings stop one day
    above, and ``audit_logs`` also above the sync prune's 90 days."""
    assert OPERATION_HISTORY_MIN_RETENTION_DAYS == 30
    assert AUDIT_LOG_MIN_RETENTION_DAYS == 90
    assert AUDIT_TRAIL_MAX_RETENTION_DAYS == 36500


@pytest.mark.parametrize("value", ["30", "45", "90", "400", "36500"])
def test_operation_history_retention_accepted(clean_env: pytest.MonkeyPatch, value: str) -> None:
    clean_env.setenv("OPERATION_HISTORY_RETENTION_DAYS", value)
    assert Settings(_env_file=None).operation_history_retention_days == int(value)


@pytest.mark.parametrize("value", ["0", "1", "29", "-1", "36501"])
def test_operation_history_retention_refused(clean_env: pytest.MonkeyPatch, value: str) -> None:
    clean_env.setenv("OPERATION_HISTORY_RETENTION_DAYS", value)
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


@pytest.mark.parametrize("value", ["0", "90", "91", "365", "36500"])
def test_audit_log_retention_accepted(clean_env: pytest.MonkeyPatch, value: str) -> None:
    clean_env.setenv("AUDIT_LOG_RETENTION_DAYS", value)
    assert Settings(_env_file=None).audit_log_retention_days == int(value)


@pytest.mark.parametrize("value", ["1", "30", "89"])
def test_audit_log_retention_below_the_minimum_names_it(
    clean_env: pytest.MonkeyPatch, value: str
) -> None:
    clean_env.setenv("AUDIT_LOG_RETENTION_DAYS", value)
    with pytest.raises(ValidationError, match="0 .*or at least 90"):
        Settings(_env_file=None)


@pytest.mark.parametrize("value", ["-1", "36501"])
def test_audit_log_retention_out_of_range(clean_env: pytest.MonkeyPatch, value: str) -> None:
    clean_env.setenv("AUDIT_LOG_RETENTION_DAYS", value)
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def test_switches_read_the_environment(clean_env: pytest.MonkeyPatch) -> None:
    clean_env.setenv("AUDIT_RETENTION_PURGES_SUSPENDED", "true")
    clean_env.setenv("OPERATION_HISTORY_ALL_WORKSPACES", "true")
    s = Settings(_env_file=None)
    assert s.audit_retention_purges_suspended is True
    assert s.operation_history_all_workspaces is True
