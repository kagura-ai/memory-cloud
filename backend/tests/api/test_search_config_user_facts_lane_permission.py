"""#3068: changing ``user_facts_lane`` while the user-fact mark is on takes the owner.

With the deployment's mark on (``USER_FACT_MARK_MODE=llm`` on the Qdrant
store, ``user_fact_mark.mark_enabled()``), turning the lane on sends the text
of the context's memories to the judge model, so a request that CHANGES the
stored value needs ``check_context_owner`` (the twin of the #2144
``llm_selector_enabled`` rule). A request that leaves it as it is (omitted, or
the stored value) is not a change and is not written. With the mark off the
switch keeps the role of every other search setting (owner or editor), as
released with #3014. Covered on every writer: the REST PUT, the REST reset and
MCP ``update_search_config``.
"""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from models.schemas import ContextSearchConfigUpdate
from utils.exceptions import AuthorizationError

_MODULE = "api.routes.context_search_config"
_MARK = "services.user_fact_mark.mark_enabled"

_BASE = {
    "semantic_weight": 0.6,
    "bm25_weight": 0.4,
    "fetch_factor": 3,
    "use_rerank": False,
    "reranker_provider": "voyage",
    "reranker_model": "rerank-2",
}


def _perms(*, owner: bool) -> MagicMock:
    perms = MagicMock()
    perms.check_context_write = AsyncMock()
    perms.check_context_owner = AsyncMock(side_effect=None if owner else AuthorizationError())
    return perms


def _stored(lane: bool) -> SimpleNamespace:
    return SimpleNamespace(
        content_chunks_enabled=False,
        llm_selector_enabled=False,
        user_facts_lane=lane,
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


def _repo(lane: bool) -> MagicMock:
    repo = MagicMock()
    repo.get_by_context = AsyncMock(return_value=_stored(lane))
    repo.update = AsyncMock(side_effect=lambda _ctx, data: data)
    repo.reset_to_default = AsyncMock(return_value=SimpleNamespace())
    return repo


async def _put(update: ContextSearchConfigUpdate, *, stored: bool, owner: bool, mark: bool):
    from api.routes.context_search_config import update_context_search_config

    perms, repo = _perms(owner=owner), _repo(stored)
    with (
        patch(_MARK, return_value=mark),
        patch(f"{_MODULE}.PermissionService", return_value=perms),
        patch(f"{_MODULE}.ContextSearchConfigRepository", return_value=repo),
        patch(f"{_MODULE}.build_search_config_response", AsyncMock(return_value=None)),
    ):
        await update_context_search_config(uuid4(), update, {"user_id": "u-1"}, db=AsyncMock())
    return perms, repo


async def _reset(*, stored: bool, owner: bool, mark: bool):
    from api.routes.context_search_config import reset_context_search_config

    perms, repo = _perms(owner=owner), _repo(stored)
    with (
        patch(_MARK, return_value=mark),
        patch(f"{_MODULE}.PermissionService", return_value=perms),
        patch(f"{_MODULE}.ContextSearchConfigRepository", return_value=repo),
        patch(f"{_MODULE}.build_search_config_response", AsyncMock(return_value=None)),
    ):
        await reset_context_search_config(uuid4(), {"user_id": "u-1"}, db=AsyncMock())
    return perms, repo


# ---------------------------------------------------------------------------
# The check itself
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_check_refuses_an_editor_with_a_typed_error_while_the_mark_is_on():
    from services.permission_service import (
        USER_FACTS_LANE_OWNER_ONLY_MESSAGE,
        check_user_facts_lane_change,
    )

    perms = _perms(owner=False)
    with patch(_MARK, return_value=True), pytest.raises(AuthorizationError) as exc:
        await check_user_facts_lane_change(perms, "u-1", uuid4())
    assert exc.value.status_code == 403
    assert exc.value.error_code == "AUTH-101"
    assert exc.value.message == USER_FACTS_LANE_OWNER_ONLY_MESSAGE
    assert "user_facts_lane" in exc.value.message


@pytest.mark.asyncio
async def test_the_owner_rule_stays_deployment_wide_under_the_plan_gate():
    """#3076: with the mark gated by plan, an editor of a context whose workspace
    lacks the feature is still refused: the rule does not read the plan."""
    from services.permission_service import check_user_facts_lane_change

    perms = _perms(owner=False)
    plan_read = AsyncMock(return_value="free")
    with (
        patch(_MARK, return_value=True),
        patch(
            "config.settings.get_settings",
            return_value=SimpleNamespace(user_fact_mark_require_plan=True),
        ),
        patch("services.user_fact_mark_policy.context_plan_name", plan_read),
        pytest.raises(AuthorizationError),
    ):
        await check_user_facts_lane_change(perms, "u-1", uuid4())
    perms.check_context_owner.assert_awaited_once()
    plan_read.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_check_asks_nothing_while_the_mark_is_off():
    from services.permission_service import check_user_facts_lane_change

    perms = _perms(owner=False)
    with patch(_MARK, return_value=False):
        await check_user_facts_lane_change(perms, "u-1", uuid4())
    perms.check_context_owner.assert_not_awaited()


def test_mark_enabled_follows_the_switch_and_the_store():
    from services.user_fact_mark import mark_enabled

    for mode, backend, expected in (
        ("off", "qdrant", False),
        ("llm", "qdrant", True),
        ("llm", "lance", False),
    ):
        settings = SimpleNamespace(user_fact_mark_mode=mode, vector_backend=backend)
        with patch("config.settings.get_settings", return_value=settings):
            assert mark_enabled() is expected


# ---------------------------------------------------------------------------
# REST PUT
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(("stored", "requested"), [(False, True), (True, False)])
async def test_rest_an_editor_cannot_change_the_lane_while_the_mark_is_on(stored, requested):
    perms, repo = _perms(owner=False), _repo(stored)
    from api.routes.context_search_config import update_context_search_config

    with (
        patch(_MARK, return_value=True),
        patch(f"{_MODULE}.PermissionService", return_value=perms),
        patch(f"{_MODULE}.ContextSearchConfigRepository", return_value=repo),
        pytest.raises(AuthorizationError) as exc,
    ):
        await update_context_search_config(
            uuid4(),
            ContextSearchConfigUpdate(**_BASE, user_facts_lane=requested),
            {"user_id": "u-1"},
            db=AsyncMock(),
        )
    assert exc.value.status_code == 403
    assert exc.value.error_code == "AUTH-101"
    assert "user_facts_lane" in exc.value.message
    repo.update.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(("stored", "requested"), [(False, True), (True, False)])
async def test_rest_an_owner_can_change_the_lane_while_the_mark_is_on(stored, requested):
    perms, repo = await _put(
        ContextSearchConfigUpdate(**_BASE, user_facts_lane=requested),
        stored=stored,
        owner=True,
        mark=True,
    )
    perms.check_context_owner.assert_awaited_once()
    applied = repo.update.await_args.args[1]
    assert applied.user_facts_lane is requested
    assert "user_facts_lane" in applied.model_fields_set


@pytest.mark.asyncio
@pytest.mark.parametrize(("stored", "requested"), [(False, True), (True, False)])
async def test_rest_with_the_mark_off_an_editor_changes_the_lane_as_released(stored, requested):
    perms, repo = await _put(
        ContextSearchConfigUpdate(**_BASE, user_facts_lane=requested),
        stored=stored,
        owner=False,
        mark=False,
    )
    perms.check_context_owner.assert_not_awaited()
    applied = repo.update.await_args.args[1]
    assert applied.user_facts_lane is requested
    assert "user_facts_lane" in applied.model_fields_set


@pytest.mark.asyncio
@pytest.mark.parametrize("stored", [True, False])
async def test_rest_an_editor_sending_the_stored_value_is_a_no_op(stored):
    perms, repo = await _put(
        ContextSearchConfigUpdate(**{**_BASE, "use_rerank": True}, user_facts_lane=stored),
        stored=stored,
        owner=False,
        mark=True,
    )
    perms.check_context_owner.assert_not_awaited()
    applied = repo.update.await_args.args[1]
    assert "user_facts_lane" not in applied.model_fields_set
    assert applied.use_rerank is True


@pytest.mark.asyncio
async def test_rest_an_editor_can_change_other_fields_while_the_mark_is_on():
    perms, repo = await _put(
        ContextSearchConfigUpdate(**_BASE), stored=True, owner=False, mark=True
    )
    perms.check_context_owner.assert_not_awaited()
    repo.update.assert_awaited_once()


@pytest.mark.asyncio
async def test_rest_a_missing_config_row_still_runs_the_check():
    perms, repo = _perms(owner=False), _repo(False)
    repo.get_by_context = AsyncMock(return_value=None)
    from api.routes.context_search_config import update_context_search_config

    with (
        patch(_MARK, return_value=True),
        patch(f"{_MODULE}.PermissionService", return_value=perms),
        patch(f"{_MODULE}.ContextSearchConfigRepository", return_value=repo),
        pytest.raises(AuthorizationError),
    ):
        await update_context_search_config(
            uuid4(),
            ContextSearchConfigUpdate(**_BASE, user_facts_lane=True),
            {"user_id": "u-1"},
            db=AsyncMock(),
        )
    repo.update.assert_not_awaited()


# ---------------------------------------------------------------------------
# REST reset
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_reset_an_editor_cannot_reset_while_the_lane_and_the_mark_are_on():
    with pytest.raises(AuthorizationError) as exc:
        await _reset(stored=True, owner=False, mark=True)
    assert "user_facts_lane" in exc.value.message


@pytest.mark.asyncio
async def test_reset_by_the_owner_turns_the_lane_off_while_the_mark_is_on():
    perms, repo = await _reset(stored=True, owner=True, mark=True)
    perms.check_context_owner.assert_awaited_once()
    assert repo.reset_to_default.await_args.kwargs["reset_user_facts_lane"] is True


@pytest.mark.asyncio
async def test_reset_by_an_editor_with_the_lane_off_leaves_it_alone_while_the_mark_is_on():
    """Not a change, so not written: a concurrent owner enable is not undone."""
    perms, repo = await _reset(stored=False, owner=False, mark=True)
    perms.check_context_owner.assert_not_awaited()
    assert repo.reset_to_default.await_args.kwargs["reset_user_facts_lane"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("stored", [True, False])
async def test_reset_with_the_mark_off_turns_the_lane_off_as_released(stored):
    perms, repo = await _reset(stored=stored, owner=False, mark=False)
    perms.check_context_owner.assert_not_awaited()
    assert repo.reset_to_default.await_args.kwargs["reset_user_facts_lane"] is True


@pytest.mark.asyncio
async def test_reset_to_default_leaves_the_lane_out_when_asked():
    from repositories.config_repository import ContextSearchConfigRepository

    repo = ContextSearchConfigRepository(AsyncMock())
    repo.update = AsyncMock(return_value=SimpleNamespace())
    await repo.reset_to_default(uuid4(), reset_user_facts_lane=False)
    assert "user_facts_lane" not in repo.update.await_args.args[1].model_fields_set


# ---------------------------------------------------------------------------
# MCP update_search_config
# ---------------------------------------------------------------------------


async def _call_update(args: dict, *, stored: bool, owner: bool, mark: bool):
    from mcp_server.tools.search_config import handle_update_search_config

    db = MagicMock()
    db.rollback = AsyncMock()

    async def fake_get_db():
        yield db

    perms = _perms(owner=owner)
    config = _stored(stored)
    repo = MagicMock()
    repo.get_by_context = AsyncMock(return_value=config)
    repo.update = AsyncMock(return_value=config)
    with (
        patch(_MARK, return_value=mark),
        patch("db.base.get_db", new=fake_get_db),
        patch("services.permission_service.PermissionService", return_value=perms),
        patch("repositories.config_repository.ContextSearchConfigRepository", return_value=repo),
        patch("mcp_server.tools.search_config._log_tool_usage", AsyncMock()),
    ):
        result = await handle_update_search_config(
            {"context_id": str(uuid4()), **args}, "user-1", uuid4()
        )
    return json.loads(result[0].text), perms, repo, db


@pytest.mark.asyncio
@pytest.mark.parametrize(("stored", "requested"), [(False, True), (True, False)])
async def test_mcp_an_editor_cannot_change_the_lane_while_the_mark_is_on(stored, requested):
    payload, _, repo, db = await _call_update(
        {"user_facts_lane": requested}, stored=stored, owner=False, mark=True
    )
    assert payload["error"] == "permission_denied"
    assert "user_facts_lane" in payload["message"]
    assert payload["required_role"] == "owner"
    assert "user_facts_lane" in payload["help"]
    repo.update.assert_not_awaited()
    db.rollback.assert_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(("stored", "requested"), [(False, True), (True, False)])
async def test_mcp_an_owner_can_change_the_lane_while_the_mark_is_on(stored, requested):
    payload, perms, repo, _ = await _call_update(
        {"user_facts_lane": requested}, stored=stored, owner=True, mark=True
    )
    assert payload["status"] == "success"
    perms.check_context_owner.assert_awaited_once()
    assert repo.update.await_args.args[1].user_facts_lane is requested


@pytest.mark.asyncio
@pytest.mark.parametrize(("stored", "requested"), [(False, True), (True, False)])
async def test_mcp_with_the_mark_off_an_editor_changes_the_lane_as_released(stored, requested):
    payload, perms, repo, _ = await _call_update(
        {"user_facts_lane": requested}, stored=stored, owner=False, mark=False
    )
    assert payload["status"] == "success"
    perms.check_context_owner.assert_not_awaited()
    applied = repo.update.await_args.args[1]
    assert applied.user_facts_lane is requested
    assert "user_facts_lane" in applied.model_fields_set


@pytest.mark.asyncio
@pytest.mark.parametrize("stored", [True, False])
async def test_mcp_an_editor_sending_the_stored_value_is_a_no_op(stored):
    payload, perms, repo, _ = await _call_update(
        {"user_facts_lane": stored, "use_rerank": True}, stored=stored, owner=False, mark=True
    )
    assert payload["status"] == "success"
    perms.check_context_owner.assert_not_awaited()
    applied = repo.update.await_args.args[1]
    assert "user_facts_lane" not in applied.model_fields_set
    assert applied.use_rerank is True


def test_mcp_tool_schema_names_the_owner_rule():
    from mcp_server.tools._definitions import get_tool_definitions

    tool = next(t for t in get_tool_definitions() if t["name"] == "update_search_config")
    description = tool["inputSchema"]["properties"]["user_facts_lane"]["description"]
    assert "context owner or workspace owner/admin" in description
