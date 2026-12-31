"""#3077 step 2: the recall LLM selector is removed.

Recall stopped running the selector in v0.191.0; this release removes what
was left: the two service modules, the search-config field, the tool
argument, the reply keys, the plan feature, its limit and quota type, and the
settings; v0.193.0 also drops the three admin answer keys that were kept with
fixed values for one release. These tests pin the removal and the few things that deliberately
stay:

- the ``llm_selector`` cost source (ledger rows of earlier releases stay
  visible and filterable);
- ``recall_selector`` in the operations lane literal (the migrated CHECK still
  allows it until the constraint is narrowed);
- an environment written for an earlier release still boots.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

_SRC = Path(__file__).resolve().parents[2] / "src"

# Invariant 2: the only files under backend/src that may still name the
# selector, each with the reason it does.
_ALLOWED = {
    "services/cost_aggregation_service.py": "the llm_selector cost source of earlier releases",
    "models/operations_status.py": "recall_selector is still a value of the migrated CHECK",
    "config/plan_tiers.py": "RETIRED_FEATURES accepts the old feature name in an env value",
    "mcp_server/tools/_arg_coercion.py": "the retired-argument note of update_search_config",
}
_NEEDLES = ("llm_selector", "llm-selector", "recall_selector", "selector_system")

# The v0.191.0 example line of .env.example.
_OLD_BASIC_FEATURES = (
    "api_keys,oauth,reranking,managed_embeddings,secret_store,content_chunks,"
    "llm_selector,user_fact_mark"
)


def test_the_two_modules_are_gone() -> None:
    for name in ("services.recall_selector", "services.llm_selector_policy"):
        assert importlib.util.find_spec(name) is None, name
    assert not (_SRC / "services" / "recall_selector.py").exists()
    assert not (_SRC / "services" / "llm_selector_policy.py").exists()


def test_only_the_allow_listed_files_name_the_selector() -> None:
    """The class guard: a mention anywhere else under backend/src fails here."""
    hits = set()
    for path in sorted(_SRC.rglob("*.py")):
        text = path.read_text(encoding="utf-8").lower()
        if any(needle in text for needle in _NEEDLES):
            hits.add(path.relative_to(_SRC).as_posix())
    assert hits == set(_ALLOWED)


def test_the_orm_maps_no_selector_column() -> None:
    from models.config import ContextSearchConfig

    names = [column.name for column in ContextSearchConfig.__table__.columns]
    assert [name for name in names if name.startswith("llm_selector")] == []
    assert "content_chunks_enabled" in names  # the walk sees the table's columns


def test_an_environment_of_an_earlier_release_still_boots(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from config import plan_tiers
    from config.settings import Settings

    monkeypatch.setenv("LLM_SELECTOR_REQUIRE_PLAN", "true")
    monkeypatch.setenv("LLM_SELECTOR_TIMEOUT_SECONDS", "0")  # refused before
    monkeypatch.setenv("LLM_SELECTOR_MAX_ROWS", "10")
    monkeypatch.setenv("LLM_SELECTOR_MAX_PROMPT_CHARS", "24000")
    monkeypatch.setenv("LLM_SELECTOR_MAX_CALLS_PER_DAY", "2000")
    monkeypatch.setenv("PLAN_PRO_MAX_LLM_SELECTOR_CONTEXTS", "10")
    monkeypatch.setenv("PLAN_BASIC_FEATURES", _OLD_BASIC_FEATURES)
    settings = Settings(_env_file=None)  # type: ignore[call-arg]

    tiers = dict(plan_tiers.PLAN_TIERS)
    min_plans = dict(plan_tiers.FEATURE_MIN_PLANS)
    plan_tiers._apply_settings_overrides(settings, tiers=tiers, feature_min_plans=min_plans)

    expected = frozenset(_OLD_BASIC_FEATURES.split(",")) - {"llm_selector"}
    assert tiers["basic"].features == expected
    assert "llm_selector" not in min_plans
    assert [name for name in Settings.model_fields if "llm_selector" in name] == []


def test_an_unknown_feature_that_is_not_retired_still_refuses_to_boot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from config import plan_tiers
    from config.settings import Settings

    monkeypatch.setenv("PLAN_BASIC_FEATURES", _OLD_BASIC_FEATURES + ",no_such_feature")
    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    with pytest.raises(ValueError, match="no_such_feature"):
        plan_tiers._apply_settings_overrides(
            settings,
            tiers=dict(plan_tiers.PLAN_TIERS),
            feature_min_plans=dict(plan_tiers.FEATURE_MIN_PLANS),
        )


# --------------------------------------------------------------- write surface

_BASE = {
    "semantic_weight": 0.6,
    "bm25_weight": 0.4,
    "fetch_factor": 3,
    "use_rerank": False,
    "reranker_provider": "voyage",
    "reranker_model": "rerank-2",
}


def test_rest_ignores_the_field_from_an_old_client() -> None:
    from models.schemas import ContextSearchConfigUpdate

    update = ContextSearchConfigUpdate.model_validate({**_BASE, "llm_selector_enabled": True})
    assert "llm_selector_enabled" not in update.model_fields_set
    assert "llm_selector_enabled" not in update.model_dump(exclude_unset=True)


@pytest.mark.asyncio
async def test_rest_put_by_an_editor_carrying_the_field_is_answered() -> None:
    """An old client's PUT: no refusal, nothing written for the key, and the
    answer names no ``llm_selector_*`` key."""
    from api.routes.context_search_config import update_context_search_config
    from models.schemas import ContextSearchConfigUpdate
    from tests.api.test_search_config_content_chunks_permission import (
        _MODULE,
        _perms,
        _row,
        _status,
    )

    perms = _perms(owner=False)
    repo = MagicMock()
    repo.get_by_context = AsyncMock(return_value=SimpleNamespace(content_chunks_enabled=False))
    repo.update = AsyncMock(return_value=_row(enabled=False))
    update = ContextSearchConfigUpdate.model_validate({**_BASE, "llm_selector_enabled": True})
    with (
        patch(f"{_MODULE}.PermissionService", return_value=perms),
        patch(f"{_MODULE}.ContextSearchConfigRepository", return_value=repo),
        patch(f"{_MODULE}.content_chunks_status", AsyncMock(return_value=_status(False))),
    ):
        response = await update_context_search_config(
            uuid4(), update, {"user_id": "u-1"}, db=AsyncMock()
        )

    # Answered, not refused: the editor's owner check (the response builder
    # asks it for content_chunks_can_change) fails without effect.
    assert response.content_chunks_can_change is False
    applied = repo.update.await_args.args[1]
    assert "llm_selector_enabled" not in applied.model_dump(exclude_unset=True)
    assert [key for key in response.model_dump() if key.startswith("llm_selector")] == []


def test_mcp_refuses_the_removed_argument_without_a_look_alike() -> None:
    from mcp_server.tools._arg_coercion import find_unknown_arguments

    refusal = find_unknown_arguments(
        "update_search_config", {"context_id": "c", "llm_selector_enabled": True}
    )
    assert refusal is not None
    assert refusal["unknown_arguments"] == ["llm_selector_enabled"]
    assert refusal["suggestions"] == {}
    assert "removed" in refusal["message"]
    assert "did you mean" not in refusal["message"]
    assert "llm_selector_enabled" not in refusal["allowed_arguments"]

    both = find_unknown_arguments(
        "update_search_config",
        {"context_id": "c", "llm_selector_enabled": True, "content_chunk_enabled": True},
    )
    assert both is not None
    assert both["unknown_arguments"] == ["content_chunk_enabled", "llm_selector_enabled"]
    assert both["suggestions"] == {"content_chunk_enabled": "content_chunks_enabled"}


@pytest.mark.asyncio
async def test_mcp_dispatch_refuses_the_removed_argument_before_the_handler(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json

    import mcp_server.tools as tools_mod
    from mcp_server.tools import execute_tool_call, get_tool_definitions

    called: list[str] = []

    def stub(name: str):
        async def handler(_args, _user_id, _workspace_id):
            called.append(name)
            return [tools_mod.TextContent(type="text", text='{"status":"success"}')]

        return handler

    monkeypatch.setattr(
        tools_mod, "_TOOL_REGISTRY", {d["name"]: stub(d["name"]) for d in get_tool_definitions()}
    )
    with patch.object(tools_mod, "_check_rate_limit", new=AsyncMock(return_value=(True, 0, 100))):
        result = await execute_tool_call(
            "update_search_config",
            {"context_id": str(uuid4()), "llm_selector_enabled": False},
            "user-1",
            uuid4(),
        )
    payload = json.loads(result[0].text)
    assert payload["error"] == "invalid_argument"
    assert payload["unknown_arguments"] == ["llm_selector_enabled"]
    assert payload["suggestions"] == {}
    assert called == []


# ----------------------------------------------------------------- vocabulary


def test_the_quota_and_feature_vocabularies_no_longer_list_it() -> None:
    from config.constants import QUOTA_TYPES
    from config.plan_tiers import (
        FEATURE_ENFORCEMENT,
        FEATURE_MIN_PLANS,
        KNOWN_FEATURES,
        PLAN_TIERS,
        RETIRED_FEATURES,
    )
    from services.recall_timings import STAGES
    from utils.recall_projection import RECALL_CONTENT_KEYS

    assert "llm_selector_contexts" not in QUOTA_TYPES
    assert "llm_selector" not in KNOWN_FEATURES
    assert "llm_selector" not in FEATURE_MIN_PLANS
    assert "llm_selector" not in FEATURE_ENFORCEMENT
    assert [name for name, tier in PLAN_TIERS.items() if "llm_selector" in tier.features] == []
    assert RETIRED_FEATURES == frozenset({"llm_selector"})
    assert "select" not in STAGES
    assert "spans" not in RECALL_CONTENT_KEYS


# ------------------------------------------------- admin answers (v0.193.0)


@pytest.mark.asyncio
async def test_the_admin_answers_no_longer_carry_the_selector_keys() -> None:
    """The plan tiers, both quota breakdowns and the plan-change result name no
    selector key (kept with fixed values in v0.192.0, removed in v0.193.0)."""
    from fastapi.testclient import TestClient

    from api.main import app
    from api.routes.admin_plans import (
        AdminUpdatePlanRequest,
        PlanTierInfo,
        QuotaBreakdown,
        WorkspaceQuotaDetail,
        update_workspace_plan,
    )
    from auth.dependencies import require_admin
    from db.base import get_db

    for model in (PlanTierInfo, QuotaBreakdown):
        assert [name for name in model.model_fields if "selector" in name] == [], model.__name__
    for name in ("base", "effective"):
        assert WorkspaceQuotaDetail.model_fields[name].annotation is QuotaBreakdown

    async def mock_admin() -> dict:
        return {"user_id": "admin_runner", "email": "admin@test.invalid", "role": "admin"}

    async def mock_db():
        yield MagicMock()

    app.dependency_overrides[require_admin] = mock_admin
    app.dependency_overrides[get_db] = mock_db
    try:
        tiers = TestClient(app, raise_server_exceptions=False).get("/api/v1/admin/plans/tiers")
    finally:
        app.dependency_overrides.clear()
    assert tiers.status_code == 200
    tiers = tiers.json()
    assert len(tiers) == 4
    assert [key for t in tiers for key in t if "selector" in key] == []
    assert [t["name"] for t in tiers if "llm_selector" in t["features"]] == []

    workspace = SimpleNamespace(
        id=uuid4(),
        plan_name="pro",
        entitlement_source=None,
        daily_api_limit=0,
        weekly_api_limit=0,
        owner_user_id="owner-1",
        host_profile_id=None,
    )
    result = MagicMock()
    result.scalar_one_or_none = MagicMock(return_value=workspace)
    db = MagicMock()
    db.execute = AsyncMock(return_value=result)
    db.flush = AsyncMock()
    db.commit = AsyncMock()
    with (
        patch(
            "services.content_chunk_policy.contexts_losing_content_chunks",
            new=AsyncMock(return_value=[]),
        ),
        patch("services.workspace_slots.reconcile_plan_change", new=AsyncMock()),
    ):
        answer = await update_workspace_plan(
            workspace_id=workspace.id,
            request=AdminUpdatePlanRequest(plan_name="pro"),
            admin_user={"user_id": "admin_runner", "role": "admin"},
            db=db,
        )
    assert set(answer) == {"message", "content_chunks_deactivated"}


def test_the_cost_source_of_earlier_releases_stays() -> None:
    from services.cost_aggregation_service import COST_SOURCES

    assert "llm_selector" in COST_SOURCES
