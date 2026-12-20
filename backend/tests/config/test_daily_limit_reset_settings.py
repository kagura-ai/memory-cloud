"""The settings of daily creation limit resets for new workspaces (#3260).

DAILY_LIMIT_RESET_COUNT (0 = off, the default), _AMOUNT and _DAYS (at least 1,
required when the count is above 0) and _PLANS (known plan keys, default the
lowest tier).
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from config.settings import Settings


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

    @pytest.mark.parametrize(
        ("field", "ceiling"),
        [
            ("daily_limit_reset_count", 1_000),
            ("daily_limit_reset_amount", 1_000_000),
            ("daily_limit_reset_days", 36_500),
        ],
    )
    def test_each_number_has_a_ceiling(self, field: str, ceiling: int) -> None:
        """A value past the ceiling refuses startup: the day's extra allowance
        is a 32-bit column holding up to count x amount, and the window's end
        must stay a valid date."""
        complete = {
            "daily_limit_reset_count": 3,
            "daily_limit_reset_amount": 20,
            "daily_limit_reset_days": 7,
        }
        assert getattr(Settings(_env_file=None, **{**complete, field: ceiling}), field) == ceiling
        with pytest.raises(ValidationError, match="less than or equal"):
            Settings(_env_file=None, **{**complete, field: ceiling + 1})

    def test_the_ceilings_keep_the_extra_allowance_in_a_32_bit_column(self) -> None:
        fields = Settings.model_fields
        count = next(m.le for m in fields["daily_limit_reset_count"].metadata if hasattr(m, "le"))
        amount = next(m.le for m in fields["daily_limit_reset_amount"].metadata if hasattr(m, "le"))
        assert count * amount <= 2**31 - 1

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
