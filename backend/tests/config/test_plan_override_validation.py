"""Numeric plan limit overrides are 0 or more (#3112).

0 keeps the zero-floor meaning (the tier does not have it); a negative value
refuses startup with an error naming the variable.
"""

import re
import types

import pytest
from pydantic import ValidationError

from config.settings import PLAN_LIMIT_OVERRIDE_FIELDS, Settings

_TIER_FIELD = re.compile(r"^plan_(free|basic|pro|promax)_")
_NOT_LIMITS = ("_display_name", "_features")


def _numeric_plan_fields() -> set[str]:
    names = set()
    for name, field in Settings.model_fields.items():
        if not _TIER_FIELD.match(name) or name.endswith(_NOT_LIMITS):
            continue
        annotation = field.annotation
        args = getattr(annotation, "__args__", (annotation,))
        if any(arg in (int, float) for arg in args):
            names.add(name)
    return names


def test_every_numeric_plan_override_is_validated():
    """A new ``PLAN_<KEY>_*`` number must join the list the validator reads."""
    assert _numeric_plan_fields() == set(PLAN_LIMIT_OVERRIDE_FIELDS)


@pytest.mark.parametrize("field", PLAN_LIMIT_OVERRIDE_FIELDS)
def test_a_negative_override_refuses_to_start(monkeypatch, field):
    monkeypatch.setenv(field.upper(), "-1")
    with pytest.raises(ValidationError, match=re.escape(field.upper())):
        Settings(_env_file=None)


@pytest.mark.parametrize("field", PLAN_LIMIT_OVERRIDE_FIELDS)
def test_zero_is_accepted(monkeypatch, field):
    monkeypatch.setenv(field.upper(), "0")
    assert getattr(Settings(_env_file=None), field) == 0


def test_the_error_says_what_zero_means(monkeypatch):
    monkeypatch.setenv("PLAN_FREE_STORAGE_LIMIT_BYTES", "-1")
    with pytest.raises(ValidationError) as exc_info:
        Settings(_env_file=None)
    message = str(exc_info.value)
    assert "PLAN_FREE_STORAGE_LIMIT_BYTES must be 0 or more (got -1)" in message
    assert "0 means the tier does not have it" in message


def test_a_zero_storage_override_reaches_the_tier():
    """PLAN_<KEY>_STORAGE_LIMIT_BYTES=0 gives the tier 0 bytes (no file storage)."""
    from config import plan_tiers

    tiers = dict(plan_tiers.PLAN_TIERS)
    settings = types.SimpleNamespace(
        **{name: None for name in Settings.model_fields if name.startswith("plan_")}
    )
    settings.plan_free_storage_limit_bytes = 0
    settings.operation_history_all_workspaces = False  # #3166, read beside the plan_* values
    plan_tiers._apply_settings_overrides(
        settings, tiers=tiers, feature_min_plans=dict(plan_tiers.FEATURE_MIN_PLANS)
    )
    assert tiers["free"].storage_limit_bytes == 0
    assert tiers["basic"].storage_limit_bytes == plan_tiers.PLAN_TIERS["basic"].storage_limit_bytes
