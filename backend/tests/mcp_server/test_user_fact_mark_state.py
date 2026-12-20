"""#3076: ``user_fact_mark_state`` in the MCP search-config results.

``update_search_config``'s ``config`` and ``get_context_info``'s
``search_config`` carry the key next to ``user_facts_lane``: off / on / plan,
and absent (never null) when the plan read failed.
"""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

_STATE = "services.user_fact_mark_policy.reported_mark_state"


def _mcp_config():
    return SimpleNamespace(
        content_chunks_enabled=False,
        semantic_weight=0.6,
        bm25_weight=0.4,
        fetch_factor=3,
        use_rerank=False,
        reranker_provider="voyage",
        reranker_model="rerank-2",
        reinforce_enabled=True,
        reinforce_max_boost=0.15,
        reinforce_require_host_arbitration=False,
        routing_mode="off",
    )


async def _call_update(args: dict, *, owner: bool):
    from mcp_server.tools.search_config import handle_update_search_config
    from utils.exceptions import AuthorizationError

    db = MagicMock()
    db.rollback = AsyncMock()

    async def fake_get_db():
        yield db

    perms = MagicMock()
    perms.check_context_write = AsyncMock()
    perms.check_context_owner = AsyncMock(side_effect=None if owner else AuthorizationError())
    config = _mcp_config()
    repo = MagicMock()
    repo.get_by_context = AsyncMock(return_value=config)
    repo.update = AsyncMock(return_value=config)
    with (
        patch("db.base.get_db", new=fake_get_db),
        patch("services.permission_service.PermissionService", return_value=perms),
        patch("repositories.config_repository.ContextSearchConfigRepository", return_value=repo),
        patch("mcp_server.tools.search_config._log_tool_usage", AsyncMock()),
    ):
        result = await handle_update_search_config(
            {"context_id": str(uuid4()), **args}, "user-1", uuid4()
        )
    return json.loads(result[0].text), perms, repo, db


async def _context_info(row):
    from mcp_server.tools.context import handle_get_context_info

    ctx = SimpleNamespace(
        id=uuid4(),
        name="dev",
        display_name="Dev",
        summary="s",
        usage_guide="g",
        is_private=True,
        is_locked=False,
        workspace_id=uuid4(),
    )
    db = AsyncMock()

    async def execute(stmt, *args, **kwargs):
        # The search-config row for its own SELECT; nothing for the others.
        result = MagicMock()
        is_config = "context_search_configs" in str(stmt)
        result.scalar_one_or_none.return_value = row if is_config else None
        return result

    db.execute = AsyncMock(side_effect=execute)

    async def fake_get_db():
        yield db

    stats = SimpleNamespace(
        total_count=0,
        working_count=0,
        persistent_count=0,
        by_type={},
        by_importance={},
        recent_activity={},
    )
    service = MagicMock()
    service.get_stats = AsyncMock(return_value=stats)
    patches = [
        patch("db.base.get_db", new=fake_get_db),
        patch(
            "mcp_server.tools.context._resolve_context_for_read",
            new=AsyncMock(return_value=ctx),
        ),
        patch("mcp_server.tools.context._log_tool_usage", new=AsyncMock()),
        patch("services.memory_service.MemoryService", new=MagicMock(return_value=service)),
        patch("mcp_server.tools.context._guardrails_field", new=AsyncMock(return_value={})),
    ]
    for p in patches:
        p.start()
    try:
        result = await handle_get_context_info(
            {"context_id": str(ctx.id)}, user_id="u1", workspace_id=None
        )
    finally:
        for p in reversed(patches):
            p.stop()
    return json.loads(result[0].text)["context"]["search_config"], None


def _row():
    return SimpleNamespace(
        semantic_weight=0.6,
        bm25_weight=0.4,
        fetch_factor=3,
        use_rerank=False,
        reranker_provider="voyage",
        reranker_model="rerank-2",
        embedding_model="text-embedding-3-small",
        embedding_dimensions=512,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["off", "on", "plan", "context_off"])
async def test_update_search_config_reports_the_state(state):
    reported = AsyncMock(return_value=state)
    with patch(_STATE, reported):
        payload, _, _, db = await _call_update({"use_rerank": True}, owner=True)
    assert payload["config"]["user_fact_mark_state"] == state
    assert reported.await_args.args[0] is db


@pytest.mark.asyncio
async def test_update_search_config_omits_an_undetermined_state():
    with patch(_STATE, AsyncMock(return_value=None)):
        payload, _, _, _ = await _call_update({"use_rerank": True}, owner=True)
    assert payload["status"] == "success"
    assert "user_fact_mark_state" not in payload["config"]


@pytest.mark.asyncio
async def test_update_search_config_with_the_mark_off_reports_off():
    # The default deployment: the mark is off, no query.
    payload, _, _, _ = await _call_update({"use_rerank": True}, owner=True)
    assert payload["config"]["user_fact_mark_state"] == "off"


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["off", "on", "plan", "context_off"])
async def test_get_context_info_reports_the_state(state):
    with patch(_STATE, AsyncMock(return_value=state)):
        config, _ = await _context_info(_row())
    assert config["user_fact_mark_state"] == state


@pytest.mark.asyncio
async def test_get_context_info_omits_an_undetermined_state():
    with patch(_STATE, AsyncMock(return_value=None)):
        config, _ = await _context_info(_row())
    assert "user_fact_mark_state" not in config
    assert config["user_facts_lane"] is False


def test_the_returns_lists_name_the_key():
    from mcp_server.tools._definitions import get_tool_definitions
    from mcp_server.tools.guide import GUIDE_TOPICS

    tool = next(t for t in get_tool_definitions() if t["name"] == "update_search_config")
    expected = "user_facts_lane, user_fact_mark, user_fact_mark_state?"
    assert expected + "}" in tool["description"]
    # #3245: get_context_info's search_config also carries the lane caps when set
    # (update_search_config neither sets nor returns them), and (PR 3) the
    # experimental Sleep job states while a switch is on.
    caps = ", user_facts_lane_rows?, user_facts_lane_chars?, sleep_jobs?}"
    assert expected + caps in GUIDE_TOPICS["get_context_info.returns"]


# ------------------------------------------- #3095: the context setting


@pytest.mark.asyncio
@pytest.mark.parametrize(("setting", "state"), [("auto", "on"), ("off", "context_off")])
async def test_update_search_config_passes_the_stored_setting(setting, state):
    from services import user_fact_mark_policy

    real = user_fact_mark_policy.reported_mark_state
    seen: list[str] = []

    async def reported(db, context_id, *, setting):
        seen.append(setting)
        return await real(db, context_id, setting=setting)

    config = _mcp_config()
    config.user_fact_mark = setting
    with (
        patch(_STATE, reported),
        patch("services.user_fact_mark.mark_enabled", return_value=True),
        patch("services.user_fact_mark_policy.mark_gated", return_value=False),
        patch(f"{__name__}._mcp_config", return_value=config),
    ):
        payload, _, _, _ = await _call_update({"use_rerank": True}, owner=True)
    assert seen == [setting]
    assert payload["config"]["user_fact_mark_state"] == state


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("setting", "state"), [(None, "on"), ("auto", "on"), ("off", "context_off")]
)
async def test_get_context_info_passes_the_stored_setting(setting, state):
    row = _row()
    if setting is not None:
        row.user_fact_mark = setting
    with (
        patch("services.user_fact_mark.mark_enabled", return_value=True),
        patch("services.user_fact_mark_policy.mark_gated", return_value=False),
    ):
        config, _ = await _context_info(row)
    assert config["user_fact_mark_state"] == state


@pytest.mark.asyncio
async def test_get_context_info_without_a_config_row_reads_auto():
    with (
        patch("services.user_fact_mark.mark_enabled", return_value=True),
        patch("services.user_fact_mark_policy.mark_gated", return_value=False),
    ):
        config, _ = await _context_info(None)
    assert config["user_fact_mark_state"] == "on"
