"""Daily creation limit resets for new workspaces (#3260): settings, eligibility,
today's allowance and the refusal fields, without a database.

The use route, its atomicity and the day boundary against PostgreSQL are in
``tests/integration/test_daily_limit_reset_db.py``.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from pydantic import ValidationError

from config.settings import Settings, get_settings
from services import daily_limit_reset
from services.quota_service import QuotaService
from utils.exceptions import QuotaExceededError

NOW = datetime(2026, 9, 18, 12, 0, 0)
TODAY = NOW.date()


@pytest.fixture
def resets_on(monkeypatch: pytest.MonkeyPatch):
    """3 resets of 20 for 7 days on the lowest tier (placeholder values)."""
    settings = get_settings()
    monkeypatch.setattr(settings, "daily_limit_reset_count", 3)
    monkeypatch.setattr(settings, "daily_limit_reset_amount", 20)
    monkeypatch.setattr(settings, "daily_limit_reset_days", 7)
    monkeypatch.setattr(settings, "daily_limit_reset_plans", "free")
    return settings


@pytest.fixture
def resets_off(monkeypatch: pytest.MonkeyPatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "daily_limit_reset_count", 0)
    return settings


def _workspace(**overrides) -> SimpleNamespace:
    values = {
        "id": uuid4(),
        "plan_name": "free",
        "effective_memories_per_day": 50,
        "addon_memories_per_day_bonus": 0,
        "created_at": NOW - timedelta(days=1),
        "daily_limit_resets_used": 0,
        "daily_limit_reset_extra": 0,
        "daily_limit_reset_last_used_at": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


class _NoResetColumns:
    """A workspace whose reset columns must not be read (the feature is off)."""

    def __init__(self, limit: int) -> None:
        self.id = uuid4()
        self.plan_name = "free"
        self.effective_memories_per_day = limit
        self.addon_memories_per_day_bonus = 0

    def __getattr__(self, name: str):
        raise AssertionError(f"read {name} while daily limit resets are off")


# --- settings --------------------------------------------------------------------


class TestSettings:
    def test_defaults_are_off(self) -> None:
        settings = Settings(_env_file=None)
        assert settings.daily_limit_reset_count == 0
        assert settings.daily_limit_reset_amount is None
        assert settings.daily_limit_reset_days is None
        assert settings.daily_limit_reset_plan_keys == frozenset({"free"})

    def test_a_negative_count_refuses_startup(self) -> None:
        with pytest.raises(ValidationError):
            Settings(_env_file=None, daily_limit_reset_count=-1)

    @pytest.mark.parametrize("field", ["daily_limit_reset_amount", "daily_limit_reset_days"])
    def test_amount_and_days_are_at_least_one(self, field: str) -> None:
        with pytest.raises(ValidationError):
            Settings(_env_file=None, **{field: 0})

    def test_a_positive_count_needs_amount_and_days(self) -> None:
        with pytest.raises(ValidationError) as caught:
            Settings(_env_file=None, daily_limit_reset_count=3)
        message = str(caught.value)
        assert "DAILY_LIMIT_RESET_AMOUNT" in message and "DAILY_LIMIT_RESET_DAYS" in message
        with pytest.raises(ValidationError, match="DAILY_LIMIT_RESET_PLANS"):
            Settings(
                _env_file=None,
                daily_limit_reset_count=3,
                daily_limit_reset_amount=20,
                daily_limit_reset_days=7,
                daily_limit_reset_plans=" , ",
            )

    def test_a_complete_configuration_is_accepted(self) -> None:
        settings = Settings(
            _env_file=None,
            daily_limit_reset_count=3,
            daily_limit_reset_amount=20,
            daily_limit_reset_days=7,
            daily_limit_reset_plans=" Basic, free ,free",
        )
        # Normalised to the keys in tier order.
        assert settings.daily_limit_reset_plans == "free,basic"
        assert settings.daily_limit_reset_plan_keys == frozenset({"free", "basic"})

    def test_an_unknown_plan_refuses_startup(self) -> None:
        with pytest.raises(ValidationError, match="DAILY_LIMIT_RESET_PLANS names unknown"):
            Settings(_env_file=None, daily_limit_reset_plans="free,gold")

    def test_the_variables_are_read_from_the_environment(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("DAILY_LIMIT_RESET_COUNT", "3")
        monkeypatch.setenv("DAILY_LIMIT_RESET_AMOUNT", "20")
        monkeypatch.setenv("DAILY_LIMIT_RESET_DAYS", "7")
        monkeypatch.setenv("DAILY_LIMIT_RESET_PLANS", "free,pro")
        settings = Settings(_env_file=None)
        assert (
            settings.daily_limit_reset_count,
            settings.daily_limit_reset_amount,
            settings.daily_limit_reset_days,
            settings.daily_limit_reset_plans,
        ) == (3, 20, 7, "free,pro")


# --- eligibility ------------------------------------------------------------------


class TestResetStatus:
    def test_off_means_no_status_and_no_column_read(self, resets_off) -> None:
        ws = _NoResetColumns(50)
        assert daily_limit_reset.reset_status(ws, NOW) is None  # type: ignore[arg-type]
        assert daily_limit_reset.extra_today(ws, TODAY) == 0  # type: ignore[arg-type]
        assert daily_limit_reset.memories_per_day_today(ws, TODAY) == 50  # type: ignore[arg-type]
        assert daily_limit_reset.refusal_details(ws, NOW) == {}  # type: ignore[arg-type]

    def test_a_new_workspace_on_a_listed_plan_has_every_reset(self, resets_on) -> None:
        ws = _workspace()
        status = daily_limit_reset.reset_status(ws, NOW)  # type: ignore[arg-type]
        assert status is not None
        assert (status.total, status.used, status.left, status.amount) == (3, 0, 3, 20)
        assert status.window_open and status.available
        assert status.expires_at == ws.created_at + timedelta(days=7)
        assert (status.daily_limit, status.extra_today) == (50, 0)

    def test_a_plan_not_listed_has_none(self, resets_on) -> None:
        assert daily_limit_reset.reset_status(_workspace(plan_name="pro"), NOW) is None  # type: ignore[arg-type]

    def test_a_tier_that_cannot_create_gets_none(self, resets_on) -> None:
        ws = _workspace(effective_memories_per_day=0)
        assert daily_limit_reset.reset_status(ws, NOW) is None  # type: ignore[arg-type]
        assert daily_limit_reset.memories_per_day_today(ws, TODAY) == 0  # type: ignore[arg-type]

    def test_the_window_ends_at_exactly_the_configured_days(self, resets_on) -> None:
        inside = _workspace(created_at=NOW - timedelta(days=7) + timedelta(microseconds=1))
        edge = _workspace(created_at=NOW - timedelta(days=7))
        open_status = daily_limit_reset.reset_status(inside, NOW)  # type: ignore[arg-type]
        closed = daily_limit_reset.reset_status(edge, NOW)  # type: ignore[arg-type]
        assert open_status is not None and open_status.window_open and open_status.left == 3
        assert closed is not None and not closed.window_open and closed.left == 0
        assert not closed.available

    def test_used_resets_count_down_and_never_below_zero(self, resets_on) -> None:
        for used, left in ((1, 2), (3, 0), (5, 0)):
            status = daily_limit_reset.reset_status(  # type: ignore[arg-type]
                _workspace(daily_limit_resets_used=used), NOW
            )
            assert status is not None and status.left == left, used

    def test_todays_extra_applies_on_its_day_only(self, resets_on) -> None:
        today = _workspace(daily_limit_reset_extra=40, daily_limit_reset_last_used_at=NOW)
        yesterday = _workspace(
            daily_limit_reset_extra=40, daily_limit_reset_last_used_at=NOW - timedelta(days=1)
        )
        assert daily_limit_reset.memories_per_day_today(today, TODAY) == 90  # type: ignore[arg-type]
        assert daily_limit_reset.memories_per_day_today(yesterday, TODAY) == 50  # type: ignore[arg-type]
        status = daily_limit_reset.reset_status(today, NOW)  # type: ignore[arg-type]
        assert status is not None and (status.daily_limit, status.extra_today) == (90, 40)


# --- refusal fields -------------------------------------------------------------


class TestRefusalDetails:
    def test_resets_left_and_how_to_use_one(self, resets_on) -> None:
        ws = _workspace(daily_limit_resets_used=1)
        details = daily_limit_reset.refusal_details(ws, NOW)  # type: ignore[arg-type]
        assert details["resets_left"] == 2
        hint = details["reset_hint"]
        assert hint.startswith("2 daily limit reset(s) left")
        assert "web app" in hint
        assert f"/api/v1/workspaces/{ws.id}/daily-limit-resets" in hint

    def test_none_left(self, resets_on) -> None:
        details = daily_limit_reset.refusal_details(  # type: ignore[arg-type]
            _workspace(daily_limit_resets_used=3), NOW
        )
        assert details == {
            "resets_left": 0,
            "reset_hint": "This workspace has no daily limit resets left.",
        }

    @pytest.mark.parametrize(
        "workspace",
        [
            _workspace(plan_name="pro"),
            _workspace(created_at=NOW - timedelta(days=8)),
            _workspace(effective_memories_per_day=0),
        ],
        ids=["plan-not-listed", "window-ended", "zero-floor"],
    )
    def test_nothing_when_the_feature_does_not_apply(self, resets_on, workspace) -> None:
        assert daily_limit_reset.refusal_details(workspace, NOW) == {}  # type: ignore[arg-type]


# --- the write gate ----------------------------------------------------------------


def _db_returning(workspace) -> MagicMock:
    db = MagicMock()
    result = MagicMock()
    result.scalar_one_or_none.return_value = workspace
    db.execute = AsyncMock(return_value=result)
    return db


@pytest.fixture
def frozen_clock():
    with (
        patch("services.quota_service.utcnow", return_value=NOW),
        patch("services.daily_limit_reset.utcnow", return_value=NOW),
    ):
        yield


class TestWriteGate:
    async def test_off_reads_no_reset_column_and_runs_one_statement(
        self, resets_off, frozen_clock
    ) -> None:
        ws = _NoResetColumns(50)
        db = _db_returning(ws)
        with patch("services.quota_service.incrby_counter", new=AsyncMock(return_value=51)):
            with pytest.raises(QuotaExceededError) as caught:
                await QuotaService(db).check_memories_per_day(ws.id, raise_on_exceeded=True)
        assert db.execute.await_count == 1
        assert "resets_left" not in caught.value.details
        assert "reset_hint" not in caught.value.details

    async def test_todays_extra_raises_the_gate(self, resets_on, frozen_clock) -> None:
        ws = _workspace(daily_limit_reset_extra=20, daily_limit_reset_last_used_at=NOW)
        db = _db_returning(ws)
        with patch("services.quota_service.incrby_counter", new=AsyncMock(return_value=70)):
            allowed, error = await QuotaService(db).check_memories_per_day(ws.id)
        assert (allowed, error) == (True, None)
        assert db.execute.await_count == 1

    async def test_yesterdays_extra_does_not_carry_over(self, resets_on, frozen_clock) -> None:
        ws = _workspace(
            daily_limit_reset_extra=20,
            daily_limit_reset_last_used_at=NOW - timedelta(days=1),
        )
        db = _db_returning(ws)
        incrby = AsyncMock(side_effect=[51, 50])
        with patch("services.quota_service.incrby_counter", new=incrby):
            with pytest.raises(QuotaExceededError) as caught:
                await QuotaService(db).check_memories_per_day(ws.id, raise_on_exceeded=True)
        assert caught.value.details["limit"] == 50

    async def test_the_refusal_names_the_resets_left(self, resets_on, frozen_clock) -> None:
        ws = _workspace(daily_limit_resets_used=1)
        db = _db_returning(ws)
        incrby = AsyncMock(side_effect=[51, 50])
        with patch("services.quota_service.incrby_counter", new=incrby):
            with pytest.raises(QuotaExceededError) as caught:
                await QuotaService(db).check_memories_per_day(ws.id, raise_on_exceeded=True)
        details = caught.value.details
        # The existing refusal is unchanged ...
        assert caught.value.error_code == "QUOTA-001"
        assert caught.value.message.startswith("Daily memory-creation quota exceeded.")
        assert (details["quota_type"], details["limit"], details["used_today"]) == (
            "memories_per_day",
            50,
            50,
        )
        # ... and gains the two keys.
        assert details["resets_left"] == 2
        assert "/daily-limit-resets" in details["reset_hint"]

    async def test_turns_keep_their_own_limit(self, resets_on, frozen_clock) -> None:
        ws = _workspace(
            effective_turns_per_day=50,
            daily_limit_reset_extra=20,
            daily_limit_reset_last_used_at=NOW,
        )
        db = _db_returning(ws)
        incrby = AsyncMock(side_effect=[51, 50])
        with patch("services.quota_service.incrby_counter", new=incrby):
            with pytest.raises(QuotaExceededError) as caught:
                await QuotaService(db).check_turns_per_day(ws.id, raise_on_exceeded=True)
        assert caught.value.details["limit"] == 50
        assert "resets_left" not in caught.value.details
