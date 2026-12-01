"""The workspace quota answer's effective ``max_llm_selector_contexts`` (#2144 / #3077).

Since #3077 the value limits nothing, but the admin quota answer keeps the
shape and the value it had: 0 on a tier without the ``llm_selector`` feature
whatever its per-plan setting, the tier's value otherwise, never below 0
(the ``PLAN_<KEY>_MAX_LLM_SELECTOR_CONTEXTS`` overrides have no lower bound).
"""

from __future__ import annotations

import dataclasses

from api.routes.admin_plans import effective_llm_selector_contexts
from config.plan_tiers import PLAN_ORDER, PLAN_TIERS


def test_a_tier_without_the_feature_gives_zero_even_with_a_positive_override() -> None:
    free = PLAN_TIERS["free"]
    assert "llm_selector" not in free.features
    overridden = dataclasses.replace(free, max_llm_selector_contexts=3)

    assert effective_llm_selector_contexts(overridden) == 0


def test_pro_gives_its_tier_value() -> None:
    assert effective_llm_selector_contexts(PLAN_TIERS["pro"]) == 5


def test_a_negative_override_gives_zero() -> None:
    pro = PLAN_TIERS["pro"]
    assert "llm_selector" in pro.features
    overridden = dataclasses.replace(pro, max_llm_selector_contexts=-2)

    assert effective_llm_selector_contexts(overridden) == 0


def test_every_tier_keeps_its_value() -> None:
    assert [effective_llm_selector_contexts(PLAN_TIERS[name]) for name in PLAN_ORDER] == [
        0,
        1,
        5,
        20,
    ]
