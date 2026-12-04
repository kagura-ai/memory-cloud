"""#3098: the settings of the turn lane, the catch-up and the hold."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from config.settings import Settings

_NAMES = (
    "USER_FACT_MARK_MAX_TURN_CALLS_PER_DAY",
    "TURN_MARK_CATCH_UP_ENABLED",
    "TURN_UNJUDGED_HOLD_DAYS",
)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in _NAMES:
        monkeypatch.delenv(name, raising=False)


def test_the_defaults() -> None:
    settings = Settings(_env_file=None)
    # No ceiling: the turn lane's cap is the plan's turns_per_day.
    assert settings.user_fact_mark_max_turn_calls_per_day is None
    assert settings.turn_mark_catch_up_enabled is True
    assert settings.turn_unjudged_hold_days == 7


@pytest.mark.parametrize("value", ["0", "1", "5000"])
def test_the_turn_ceiling_takes_zero_and_up(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("USER_FACT_MARK_MAX_TURN_CALLS_PER_DAY", value)
    assert Settings(_env_file=None).user_fact_mark_max_turn_calls_per_day == int(value)


def test_a_negative_turn_ceiling_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("USER_FACT_MARK_MAX_TURN_CALLS_PER_DAY", "-1")
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


@pytest.mark.parametrize("value", ["0", "30"])
def test_the_hold_takes_zero_to_thirty(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("TURN_UNJUDGED_HOLD_DAYS", value)
    assert Settings(_env_file=None).turn_unjudged_hold_days == int(value)


@pytest.mark.parametrize("value", ["-1", "31"])
def test_the_hold_out_of_range_is_refused(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("TURN_UNJUDGED_HOLD_DAYS", value)
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def test_the_catch_up_switch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TURN_MARK_CATCH_UP_ENABLED", "false")
    assert Settings(_env_file=None).turn_mark_catch_up_enabled is False


def test_env_example_lists_the_three() -> None:
    from pathlib import Path

    text = (Path(__file__).resolve().parents[3] / ".env.example").read_text()
    for name in _NAMES:
        assert f"# {name}=" in text


@pytest.mark.parametrize("blank", ["", "  "])
def test_a_blank_turn_ceiling_is_no_ceiling(monkeypatch: pytest.MonkeyPatch, blank: str) -> None:
    monkeypatch.setenv("USER_FACT_MARK_MAX_TURN_CALLS_PER_DAY", blank)
    assert Settings(_env_file=None).user_fact_mark_max_turn_calls_per_day is None
