"""``OPERATION_HISTORY_ALL_WORKSPACES``: operation history on every tier (#3166).

``_apply_settings_overrides`` runs once per process against the module-level
registry, so each test hands it a ``Settings`` built in-process and lets it
mutate copies of ``PLAN_TIERS`` / ``FEATURE_MIN_PLANS`` monkeypatched onto the
module (the gate helpers resolve those globals at call time). The writer's
side is in ``tests/integration/test_operation_history_db.py``.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

import config.plan_tiers as plan_tiers
from config.plan_tiers import (
    PLAN_BASIC,
    PLAN_FREE,
    PLAN_ORDER,
    PlanName,
    get_plan_tier,
    get_required_plan_for_feature,
    has_feature,
    plans_with_feature,
)
from config.settings import Settings


@pytest.fixture
def registry(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    """Isolate the module registry and stub the startup logger."""
    monkeypatch.setattr(plan_tiers, "PLAN_TIERS", dict(plan_tiers.PLAN_TIERS))
    monkeypatch.setattr(plan_tiers, "FEATURE_MIN_PLANS", dict(plan_tiers.FEATURE_MIN_PLANS))
    fake_logger = MagicMock()
    monkeypatch.setattr(plan_tiers, "logger", fake_logger)
    return fake_logger


def _apply(**overrides: object) -> None:
    plan_tiers._apply_settings_overrides(Settings(_env_file=None, **overrides))


def test_switch_on_gives_every_tier_operation_history(registry: MagicMock) -> None:
    _apply(operation_history_all_workspaces=True)

    for plan in PLAN_ORDER:
        assert has_feature(plan, "operation_history"), plan
    assert plans_with_feature("operation_history") == tuple(PLAN_ORDER)
    # The matrix follows the effective tiers: the lowest tier now has it.
    assert get_required_plan_for_feature("operation_history") == PlanName.FREE
    # Nothing else moved.
    assert get_plan_tier("free").features == PLAN_FREE.features | {"operation_history"}
    assert get_plan_tier("basic").memory_limit == PLAN_BASIC.memory_limit
    assert get_required_plan_for_feature("shared_contexts") == PlanName.PRO
    assert get_required_plan_for_feature("resources") == PlanName.PROMAX


def test_switch_on_adds_it_to_a_feature_override_without_it(registry: MagicMock) -> None:
    _apply(
        operation_history_all_workspaces=True,
        plan_pro_features="api_keys,oauth,secret_store,shared_contexts",
    )
    assert get_plan_tier("pro").features == frozenset(
        {"api_keys", "oauth", "secret_store", "shared_contexts", "operation_history"}
    )
    assert all(has_feature(plan, "operation_history") for plan in PLAN_ORDER)


def test_switch_on_is_logged_with_the_effective_sets(registry: MagicMock) -> None:
    _apply(operation_history_all_workspaces=True)
    registry.info.assert_called_once()
    kwargs = registry.info.call_args.kwargs
    assert registry.info.call_args.args[0] == "plan_tier_features_effective"
    assert kwargs["operation_history_all_workspaces"] is True
    assert kwargs["overridden"] == []
    assert "operation_history" in kwargs["free"]


def test_switch_off_changes_nothing(registry: MagicMock) -> None:
    before = dict(plan_tiers.FEATURE_MIN_PLANS)
    _apply()
    assert get_plan_tier("free") is PLAN_FREE
    assert get_plan_tier("basic") is PLAN_BASIC
    assert plan_tiers.FEATURE_MIN_PLANS == before
    assert plans_with_feature("operation_history") == (PlanName.PRO, PlanName.PROMAX)
    assert registry.info.call_args.kwargs["operation_history_all_workspaces"] is False
