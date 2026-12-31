"""API tests for the workspace plan-tiers comparison-matrix endpoint (#1138).

Direct TestClient pattern (mirrors ``test_admin_plans_tiers``). The endpoint
returns process-global ``PLAN_TIERS`` config and never touches the DB, so the
``get_db`` override returns a MagicMock; the session auth dependency is
overridden with a stub user. Expected values are the ``config/plan_tiers.py``
defaults.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from api.main import app
from auth.dependencies import require_session_auth
from db.base import get_db

# Two-segment path (like /workspaces/plans/available) so it isn't shadowed by
# the earlier GET /workspaces/{workspace_id} route (a one-segment /plan-tiers
# would 422 on the UUID parse).
ENDPOINT = "/api/v1/workspaces/plans/tiers"


def _mock_session_user() -> dict:
    return {"user_id": "session_runner", "email": "user@test.invalid"}


@pytest.fixture
def client():
    async def mock_session():
        return _mock_session_user()

    async def mock_db():
        yield MagicMock()

    app.dependency_overrides[require_session_auth] = mock_session
    app.dependency_overrides[get_db] = mock_db
    yield TestClient(app, raise_server_exceptions=False)
    app.dependency_overrides.clear()


def test_returns_four_tiers_in_upgrade_order(client: TestClient) -> None:
    resp = client.get(ENDPOINT)
    assert resp.status_code == 200
    data = resp.json()
    assert isinstance(data, list)
    assert [t["name"] for t in data] == ["free", "basic", "pro", "promax"]


def test_curated_numeric_limits_match_plan_tiers(client: TestClient) -> None:
    free, basic, pro, _promax = client.get(ENDPOINT).json()

    # #1551: connectors are XL-only to CREATE. The matrix is the creation
    # view, so non-XL rows read 0 (✗) even though the tier dataclass keeps
    # basic=3 / pro=10 as serve-only caps for existing connectors.
    assert (free["max_connectors"], basic["max_connectors"], pro["max_connectors"]) == (0, 0, 0)
    assert (
        free["analysis_runs_per_day"],
        basic["analysis_runs_per_day"],
        pro["analysis_runs_per_day"],
    ) == (0, 0, 3)
    assert (
        free["sleep_enabled_contexts_limit"],
        basic["sleep_enabled_contexts_limit"],
        pro["sleep_enabled_contexts_limit"],
    ) == (0, 0, 3)

    # Headline quotas.
    assert (free["max_contexts"], basic["max_contexts"], pro["max_contexts"]) == (1, 3, 20)
    assert (free["max_members"], basic["max_members"], pro["max_members"]) == (1, 1, 10)
    # #1550: owned-workspace cap a user on this tier gets (1 base + tier grant).
    assert (
        free["owned_workspaces"],
        basic["owned_workspaces"],
        pro["owned_workspaces"],
        _promax["owned_workspaces"],
    ) == (1, 1, 3, 20)
    assert (free["memory_limit"], basic["memory_limit"], pro["memory_limit"]) == (
        1000,
        10000,
        100000,
    )
    assert (
        free["rest_calls_per_day"],
        basic["rest_calls_per_day"],
        pro["rest_calls_per_day"],
    ) == (100, 1000, 5000)
    # #1551: same creation-view rule for public calls and resource tokens.
    assert (
        free["public_calls_per_day"],
        basic["public_calls_per_day"],
        pro["public_calls_per_day"],
    ) == (0, 0, 0)
    assert (
        free["max_resource_tokens"],
        basic["max_resource_tokens"],
        pro["max_resource_tokens"],
    ) == (0, 0, 0)


def test_matrix_zeroes_xl_only_rows_without_touching_the_tier_numbers(
    client: TestClient,
) -> None:
    """The "—" for M/L comes from the matrix builder, NOT from the dataclass:
    existing M/L tokens / connectors / public contexts still serve against
    the unchanged tier caps (block-new-only, #1551)."""
    from config.plan_tiers import get_plan_tier

    _free, basic, pro, promax = client.get(ENDPOINT).json()
    assert (basic["max_resource_tokens"], pro["max_resource_tokens"]) == (0, 0)
    assert (
        get_plan_tier("basic").max_resource_tokens,
        get_plan_tier("pro").max_resource_tokens,
    ) == (
        3,
        30,
    )
    assert get_plan_tier("pro").public_calls_per_day == 1000
    # XL carries the real creation numbers.
    assert (
        promax["max_resource_tokens"],
        promax["max_connectors"],
        promax["public_calls_per_day"],
    ) == (150, 50, 5000)


def test_xl_only_feature_booleans(client: TestClient) -> None:
    free, basic, pro, promax = client.get(ENDPOINT).json()
    for key in ("resources", "connectors", "public_contexts"):
        assert (free[key], basic[key], pro[key], promax[key]) == (False, False, False, True), key


def test_memories_per_day_row(client: TestClient) -> None:
    """#1549: the daily memory-creation quota is a matrix row (S 50 · M 300 ·
    L 2,000 · XL 10,000)."""
    tiers = client.get(ENDPOINT).json()
    assert [t["memories_per_day"] for t in tiers] == [50, 300, 2000, 10000]


def test_boolean_capabilities(client: TestClient) -> None:
    free, basic, pro, _promax = client.get(ENDPOINT).json()
    assert (free["reranking"], basic["reranking"], pro["reranking"]) == (False, True, True)
    assert (
        free["managed_embeddings"],
        basic["managed_embeddings"],
        pro["managed_embeddings"],
    ) == (False, True, True)
    # #1569: Analysis on the platform-managed LLM lane rides with memory_analysis (L+).
    assert (free["managed_llm"], basic["managed_llm"], pro["managed_llm"]) == (
        False,
        False,
        True,
    )
    assert (
        free["shared_contexts"],
        basic["shared_contexts"],
        pro["shared_contexts"],
    ) == (False, False, True)
    assert (
        free["team_invitations"],
        basic["team_invitations"],
        pro["team_invitations"],
    ) == (False, False, True)
    # secret_store (Volt, #1128) is available on every tier.
    assert (
        free["secret_store"],
        basic["secret_store"],
        pro["secret_store"],
    ) == (True, True, True)


def test_price_is_omitted(client: TestClient) -> None:
    """#1138 / #1141: the OSS Plan page must not surface a price — pricing lives
    on the payment side. The matrix payload carries no price field."""
    free, _basic, _pro, _promax = client.get(ENDPOINT).json()
    assert "price_monthly" not in free
    assert "price" not in free


def test_available_plans_carry_no_price(client: TestClient) -> None:
    """#1733: the billing service owns prices (Stripe); a hardcoded one here went
    stale, so no plan payload carries a price field at all."""
    resp = client.get("/api/v1/workspaces/plans/available")
    assert resp.status_code == 200, resp.text
    plans = resp.json()
    assert [plan["name"] for plan in plans] == ["free", "basic", "pro", "promax"]
    for plan in plans:
        assert "price_monthly" not in plan
        assert "price" not in plan


def test_promax_row_is_pro_or_better(client: TestClient) -> None:
    """#1548: the XL tier is served last and never below pro on any row."""
    _free, _basic, pro, promax = client.get(ENDPOINT).json()
    assert promax["name"] == "promax"
    assert (promax["max_contexts"], promax["memory_limit"], promax["max_members"]) == (
        1000,
        100000,
        50,
    )
    for key, value in pro.items():
        if isinstance(value, bool):
            assert promax[key] or not value, key
        elif isinstance(value, int):
            assert promax[key] >= value, key


def test_feature_enforcement_modes_ride_on_every_row(client: TestClient) -> None:
    """#1648: the matrix says what each feature DOES at runtime, not just who has it.

    A feature name in the plan registry is not by itself a gate — ``api_keys``,
    ``oauth`` and ``secret_store`` are checked nowhere, and ``reranking`` only
    degrades. The mode rides on every tier row (it is a property of the code,
    not of the tier) so a client gating a control can look up a feature the
    current tier does NOT have.
    """
    from config.plan_tiers import KNOWN_FEATURES

    tiers = client.get(ENDPOINT).json()
    modes = tiers[0]["feature_enforcement"]

    assert set(modes) == set(KNOWN_FEATURES)
    assert all(t["feature_enforcement"] == modes for t in tiers), (
        "feature_enforcement is tier-independent and must be identical on every row"
    )
    assert modes["api_keys"] == "advertised"
    assert modes["oauth"] == "advertised"
    assert modes["secret_store"] == "advertised"
    assert modes["reranking"] == "degrades"
    # The gate exists but is off by default, so a client must not hard-gate it.
    assert modes["managed_embeddings"] == "conditional"
    for feature in ("team_invitations", "shared_contexts", "resources", "connectors"):
        assert modes[feature] == "enforced", feature


def test_feature_enforcement_is_additive_for_older_clients(client: TestClient) -> None:
    """#1648 must not move an existing row: the field is new, everything else is untouched."""
    free, basic, pro, promax = client.get(ENDPOINT).json()

    # The booleans #1645 will gate on keep their pre-#1648 values.
    assert (free["reranking"], basic["reranking"]) == (False, True)
    assert (free["secret_store"], promax["secret_store"]) == (True, True)
    assert (pro["team_invitations"], basic["team_invitations"]) == (True, False)
    # A client that drops the unknown key sees exactly the pre-#1648 payload:
    # nothing was renamed, removed or re-typed alongside the addition.
    pre_1648_keys = {
        "name",
        "display_name",
        "max_contexts",
        "max_members",
        "owned_workspaces",
        "memory_limit",
        "memories_per_day",
        "storage_limit_bytes",
        "mcp_calls_per_day",
        "rest_calls_per_day",
        "public_calls_per_day",
        "max_resource_tokens",
        "max_connectors",
        "analysis_runs_per_day",
        "sleep_enabled_contexts_limit",
        "reranking",
        "managed_embeddings",
        "managed_llm",
        "secret_store",
        "shared_contexts",
        "team_invitations",
        "resources",
        "connectors",
        "public_contexts",
    }
    # #2103 adds the content chunk row (additive, like #1648's field).
    added_since = {
        "operation_history",
        "feature_enforcement",
        "content_chunks",
        "max_content_chunk_contexts",
        "user_fact_mark",
        "turn_memory_limit",  # #3147
        "turns_per_day",  # #3147
    }
    for tier in (free, basic, pro, promax):
        assert set(tier) - added_since == pre_1648_keys, tier["name"]


def test_content_chunks_row(client: TestClient) -> None:
    """#2103: M and above have the feature; the cap is S 0 / M 1 / L 5 / XL 20,
    and the mode says the gate is deployment-conditional."""
    tiers = client.get(ENDPOINT).json()
    assert [t["content_chunks"] for t in tiers] == [False, True, True, True]
    assert [t["max_content_chunk_contexts"] for t in tiers] == [0, 1, 5, 20]
    assert tiers[0]["feature_enforcement"]["content_chunks"] == "conditional"


def test_user_fact_mark_row(client: TestClient) -> None:
    """#3076: M and above have the feature, and the mode says the gate is
    deployment-conditional (nothing is refused; with the gate on a plan
    without it is not judged)."""
    tiers = client.get(ENDPOINT).json()
    assert [t["user_fact_mark"] for t in tiers] == [False, True, True, True]
    assert all(t["feature_enforcement"]["user_fact_mark"] == "conditional" for t in tiers)


def test_operation_history_is_pro_and_max_and_enforced(client: TestClient) -> None:
    tiers = client.get(ENDPOINT).json()
    assert [tier["operation_history"] for tier in tiers] == [False, False, True, True]
    assert all(tier["feature_enforcement"]["operation_history"] == "enforced" for tier in tiers)


def test_stored_turn_quota_rows(client: TestClient) -> None:
    """#3147: every row serves the tier's stored-turn pool (#3091), so the plan
    comparison can show which plan stores how many turns."""
    from config.plan_tiers import PLAN_TIERS

    tiers = client.get(ENDPOINT).json()
    assert [t["turn_memory_limit"] for t in tiers] == [
        tier.turn_memory_limit for tier in PLAN_TIERS.values()
    ]
    assert [t["turns_per_day"] for t in tiers] == [
        tier.turns_per_day for tier in PLAN_TIERS.values()
    ]
    # The code defaults: the tier's memory pool.
    assert [t["turn_memory_limit"] for t in tiers] == [1000, 10000, 100000, 100000]
    assert [t["turns_per_day"] for t in tiers] == [50, 300, 2000, 10000]


def test_stored_turn_quota_rows_follow_env_overrides(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#3147: the rows are the env-overridden tier, an explicit turn override
    winning over the memory override it otherwise follows."""
    from config import plan_tiers
    from config.settings import Settings

    monkeypatch.setenv("PLAN_BASIC_MEMORY_LIMIT", "1234")
    monkeypatch.setenv("PLAN_BASIC_MEMORIES_PER_DAY", "77")
    monkeypatch.setenv("PLAN_PRO_TURN_MEMORY_LIMIT", "99")
    monkeypatch.setenv("PLAN_PRO_TURNS_PER_DAY", "5")
    tiers = dict(plan_tiers.PLAN_TIERS)
    plan_tiers._apply_settings_overrides(
        Settings(_env_file=None),  # type: ignore[call-arg]
        tiers=tiers,
        feature_min_plans=dict(plan_tiers.FEATURE_MIN_PLANS),
    )
    monkeypatch.setattr("api.routes.workspace_plan.PLAN_TIERS", tiers)

    _free, basic, pro, _promax = client.get(ENDPOINT).json()
    assert (basic["turn_memory_limit"], basic["turns_per_day"]) == (1234, 77)
    assert (pro["turn_memory_limit"], pro["turns_per_day"]) == (99, 5)
