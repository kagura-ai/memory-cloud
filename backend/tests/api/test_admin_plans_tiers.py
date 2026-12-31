"""API tests for admin plan tiers listing endpoint (Issue #664).

Direct TestClient pattern (mirrors ``test_admin_signup_gate``). The endpoint
returns process-global ``PLAN_TIERS`` config and never touches the DB, so the
``get_db`` override returns a MagicMock — DB calls in the handler would be
a regression caught by ``MagicMock`` failing on awaited calls.

Env-override coverage is via direct ``PLAN_TIERS`` monkeypatch because the
override map is applied once, when the settings are first built; mutating
``os.environ`` afterwards is a no-op (see
``config.plan_tiers._apply_settings_overrides``).
"""

from __future__ import annotations

import dataclasses
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from api.main import app
from auth.dependencies import require_admin
from db.base import get_db


def _mock_admin_user() -> dict:
    return {"user_id": "admin_runner", "email": "admin@test.invalid", "role": "admin"}


@pytest.fixture
def client():
    async def mock_admin():
        return _mock_admin_user()

    async def mock_db():
        yield MagicMock()

    app.dependency_overrides[require_admin] = mock_admin
    app.dependency_overrides[get_db] = mock_db
    yield TestClient(app, raise_server_exceptions=False)
    app.dependency_overrides.clear()


def test_list_plan_tiers_returns_four_tiers_in_canonical_order(client: TestClient) -> None:
    resp = client.get("/api/v1/admin/plans/tiers")
    assert resp.status_code == 200
    data = resp.json()
    assert isinstance(data, list)
    assert [t["name"] for t in data] == ["free", "basic", "pro", "promax"]


def test_list_plan_tiers_exposes_memories_per_day(client: TestClient) -> None:
    """#1549: the admin tiers table gets the daily memory-creation quota."""
    resp = client.get("/api/v1/admin/plans/tiers")
    assert resp.status_code == 200
    assert [t["memories_per_day"] for t in resp.json()] == [50, 300, 2000, 10000]


def test_list_plan_tiers_exposes_pivot_corrected_mcp_quota(client: TestClient) -> None:
    """The renamed ``apiCalls`` row must show actual ``mcp_calls_per_day``
    (not the legacy ``daily_api_limit``), since the frontend now binds to
    this field. Lock the rename in.
    """
    resp = client.get("/api/v1/admin/plans/tiers")
    assert resp.status_code == 200
    free, basic, pro, _promax = resp.json()

    assert free["mcp_calls_per_day"] == 1000
    assert basic["mcp_calls_per_day"] == 10000
    assert pro["mcp_calls_per_day"] == 50000

    # Legacy field must not leak into the public surface — admins should
    # not see ``daily_api_limit`` numbers (100/2000/10000) that diverge
    # from the actual quota enforced server-side.
    assert "daily_api_limit" not in free
    assert "weekly_api_limit" not in basic


def test_list_plan_tiers_serializes_pro_only_features(client: TestClient) -> None:
    resp = client.get("/api/v1/admin/plans/tiers")
    free, basic, pro, _promax = resp.json()

    # Features arrive sorted for deterministic output.
    assert pro["features"] == sorted(pro["features"])

    # PRO+ features (public_contexts moved to XL in #1551)
    for pro_only in ("memory_analysis", "shared_contexts"):
        assert pro_only in pro["features"]
        assert pro_only not in free["features"]
        assert pro_only not in basic["features"]
    assert "public_contexts" not in pro["features"]

    # Reranking: BASIC+ only
    assert "reranking" in basic["features"]
    assert "reranking" not in free["features"]

    # OAuth (MCP App Credentials): all tiers
    for tier in (free, basic, pro):
        assert "oauth" in tier["features"]


def test_list_plan_tiers_exposes_new_quota_fields(client: TestClient) -> None:
    """Cover the 10 new rows added by #664 (data side — values come from
    the dataclass, which already had these fields)."""
    resp = client.get("/api/v1/admin/plans/tiers")
    free, basic, pro, _promax = resp.json()

    # storage_limit_bytes
    assert free["storage_limit_bytes"] == 100 * 1024 * 1024
    assert basic["storage_limit_bytes"] == 1024 * 1024 * 1024
    assert pro["storage_limit_bytes"] == 10 * 1024 * 1024 * 1024

    # max_members_per_workspace
    assert free["max_members_per_workspace"] == 1
    assert pro["max_members_per_workspace"] == 10

    # #1550: owned-workspace grant (raw tier field) + the resulting per-user
    # cap with zero slot bonus (1 + grant) as its own row.
    assert (free["owned_workspace_grant"], pro["owned_workspace_grant"]) == (0, 2)
    assert (
        free["owned_workspaces"],
        basic["owned_workspaces"],
        pro["owned_workspaces"],
        _promax["owned_workspaces"],
    ) == (1, 1, 3, 20)

    # max_resource_tokens (zero-floored on FREE)
    assert free["max_resource_tokens"] == 0
    assert pro["max_resource_tokens"] == 30

    # REST + public + bound-public PRO-only rate-limits
    assert (free["rest_calls_per_day"], free["rest_calls_per_week"]) == (100, 500)
    assert pro["rest_calls_per_day"] == 5000
    assert pro["public_calls_per_day"] == 1000
    assert pro["bound_public_calls_per_minute"] == 100

    # sleep_enabled_contexts_limit (PRO-only)
    assert free["sleep_enabled_contexts_limit"] == 0
    assert pro["sleep_enabled_contexts_limit"] == 3

    # allows_shared_contexts (PRO-only)
    assert free["allows_shared_contexts"] is False
    assert pro["allows_shared_contexts"] is True


def test_list_plan_tiers_reflects_runtime_override(client: TestClient, monkeypatch) -> None:
    """``_apply_settings_overrides`` runs once per process, so we monkeypatch
    ``PLAN_TIERS`` directly to simulate an env-driven override taking
    effect. Locks in the "values from server, not hardcoded" contract.
    """
    import config.plan_tiers as plan_tiers_module

    overridden = dataclasses.replace(plan_tiers_module.PLAN_TIERS["free"], memory_limit=42)
    monkeypatch.setitem(plan_tiers_module.PLAN_TIERS, "free", overridden)

    resp = client.get("/api/v1/admin/plans/tiers")
    assert resp.status_code == 200
    free = resp.json()[0]
    assert free["memory_limit"] == 42


# Route-level negative-auth assertion intentionally omitted: this repo's
# admin-test pattern (see ``test_admin_signup_gate.py``) trusts the
# ``require_admin`` dependency, whose own behavior is covered by tests in
# ``tests/auth/``. Exercising the unauthenticated path here would route
# through SessionMiddleware → Redis, leaking the test out of the api-tier
# unit boundary (and failing in local environments without a running
# Redis container).


def test_list_plan_tiers_serves_promax_last_with_pro_features(client: TestClient) -> None:
    """#1548: XL (``promax``) is the fourth row and carries every PRO feature."""
    resp = client.get("/api/v1/admin/plans/tiers")
    _free, _basic, pro, promax = resp.json()
    assert promax["name"] == "promax"
    assert set(promax["features"]) >= set(pro["features"])
    assert promax["max_contexts_per_workspace"] == 1000
    assert promax["max_members_per_workspace"] == 50


def test_list_plan_tiers_carries_no_price(client: TestClient) -> None:
    """#1733: pricing lives in the billing service (#1096); no tier row has a price."""
    resp = client.get("/api/v1/admin/plans/tiers")
    assert resp.status_code == 200, resp.text
    for tier in resp.json():
        assert "price_monthly" not in tier


def test_list_plan_tiers_exposes_xl_only_feature_booleans(client: TestClient) -> None:
    """#1551: the admin table reads the three create-gates as booleans; the
    numeric caps on M/L are served unchanged (serve-only for existing objects)."""
    free, basic, pro, promax = client.get("/api/v1/admin/plans/tiers").json()
    for key in ("resources", "connectors", "public_contexts"):
        assert (free[key], basic[key], pro[key], promax[key]) == (False, False, False, True), key
    assert (basic["max_resource_tokens"], pro["max_resource_tokens"]) == (3, 30)
    assert (basic["max_connectors"], pro["max_connectors"]) == (3, 10)
    assert pro["public_calls_per_day"] == 1000
    assert (promax["max_resource_tokens"], promax["max_connectors"]) == (150, 50)


def test_list_plan_tiers_exposes_the_content_chunk_cap(client: TestClient) -> None:
    """#2103: the admin table shows the per-tier context cap and the feature."""
    tiers = client.get("/api/v1/admin/plans/tiers").json()
    assert [t["max_content_chunk_contexts"] for t in tiers] == [0, 1, 5, 20]
    assert ["content_chunks" in t["features"] for t in tiers] == [False, True, True, True]


def test_list_plan_tiers_exposes_the_stored_turn_pool(client: TestClient) -> None:
    """#3147: the admin table shows each tier's stored-turn pool (#3091), the
    same values the workspace plan comparison serves."""
    from config.plan_tiers import PLAN_ORDER, PLAN_TIERS

    tiers = client.get("/api/v1/admin/plans/tiers").json()
    assert [t["turn_memory_limit"] for t in tiers] == [
        PLAN_TIERS[plan].turn_memory_limit for plan in PLAN_ORDER
    ]
    assert [t["turns_per_day"] for t in tiers] == [
        PLAN_TIERS[plan].turns_per_day for plan in PLAN_ORDER
    ]
    # The code defaults: the tier's memory pool.
    assert [t["turn_memory_limit"] for t in tiers] == [1000, 10000, 100000, 100000]
    assert [t["turns_per_day"] for t in tiers] == [50, 300, 2000, 10000]


def test_list_plan_tiers_stored_turn_pool_follows_env_overrides(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#3147: the turn rows are the env-overridden tier, an explicit turn
    override winning over the memory override it otherwise follows."""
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
    monkeypatch.setattr("api.routes.admin_plans.PLAN_TIERS", tiers)

    _free, basic, pro, _promax = client.get("/api/v1/admin/plans/tiers").json()
    assert (basic["turn_memory_limit"], basic["turns_per_day"]) == (1234, 77)
    assert (pro["turn_memory_limit"], pro["turns_per_day"]) == (99, 5)


def test_list_plan_tiers_lists_the_user_fact_mark_feature(client: TestClient) -> None:
    """#3147: kagura-adm reads the plan-gated marks from ``features``."""
    tiers = client.get("/api/v1/admin/plans/tiers").json()
    assert ["user_fact_mark" in t["features"] for t in tiers] == [False, True, True, True]
