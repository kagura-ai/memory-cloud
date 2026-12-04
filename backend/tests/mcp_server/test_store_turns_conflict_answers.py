"""#3091: the stored-turn guards answer ``conflict`` with their ``reason`` on
every MCP tool that can hit them (update_search_config, merge_contexts,
setup_connector), as docs/mcp-tools.md promises; other failures keep the
tool's own code."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from utils.exceptions import ConflictError


def _refusal(reason: str) -> ConflictError:
    return ConflictError("Turn store_turns off first.", reason=reason)


async def _update_search_config(raised: BaseException) -> dict:
    from mcp_server.tools.search_config import handle_update_search_config

    db = MagicMock()
    db.rollback = AsyncMock()

    async def fake_get_db():
        yield db

    perms = MagicMock()
    perms.check_context_write = AsyncMock()
    perms.check_context_owner = AsyncMock()
    repo = MagicMock()
    repo.get_by_context = AsyncMock(
        return_value=SimpleNamespace(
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
    )
    repo.update = AsyncMock(side_effect=raised)
    with (
        patch("db.base.get_db", new=fake_get_db),
        patch("services.permission_service.PermissionService", return_value=perms),
        patch("repositories.config_repository.ContextSearchConfigRepository", return_value=repo),
        patch("mcp_server.tools.search_config._log_tool_usage", AsyncMock()),
    ):
        result = await handle_update_search_config(
            {"context_id": str(uuid4()), "user_facts_lane": False}, "user-1", uuid4()
        )
    return json.loads(result[0].text)


@pytest.mark.asyncio
async def test_update_search_config_answers_conflict_with_the_reason():
    payload = await _update_search_config(_refusal("store_turns_on"))
    assert payload["error"] == "conflict"
    assert payload["reason"] == "store_turns_on"


@pytest.mark.asyncio
async def test_update_search_config_keeps_its_code_for_a_server_failure():
    payload = await _update_search_config(RuntimeError("boom"))
    assert payload["error"] == "update_search_config_error"


async def _merge(raised: BaseException) -> dict:
    from mcp_server.tools.context import handle_merge_contexts

    db = AsyncMock()

    async def fake_get_db():
        yield db

    ws = uuid4()
    ctx = MagicMock()
    ctx.workspace_id = ws
    service = MagicMock()
    service.merge_contexts = AsyncMock(side_effect=raised)
    with (
        patch("db.base.get_db", new=fake_get_db),
        patch(
            "mcp_server.tools.context._resolve_context_for_read",
            new=AsyncMock(side_effect=[ctx, ctx]),
        ),
        patch("services.context_service.ContextService", return_value=service),
        patch("mcp_server.tools.context._log_tool_usage", new_callable=AsyncMock),
    ):
        result = await handle_merge_contexts(
            args={"source_context_id": str(uuid4()), "target_context_id": str(uuid4())},
            user_id="user-1",
            workspace_id=ws,
        )
    return json.loads(result[0].text)


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["store_turns_on", "stored_turns_remain"])
async def test_merge_contexts_answers_conflict_with_the_reason(reason: str):
    payload = await _merge(_refusal(reason))
    assert payload["error"] == "conflict"
    assert payload["reason"] == reason


@pytest.mark.asyncio
async def test_merge_contexts_keeps_its_code_for_another_conflict():
    payload = await _merge(ConflictError("Something else"))
    assert payload["error"] == "merge_contexts_error"


async def _setup_connector(raised: BaseException) -> dict:
    from mcp_server.tools.resource import handle_setup_connector

    db = MagicMock()
    db.rollback = AsyncMock()
    db.commit = AsyncMock()

    async def fake_get_db():
        yield db

    service = MagicMock()
    service.provision_connector = AsyncMock(side_effect=raised)
    with (
        patch("db.base.get_db", side_effect=lambda: fake_get_db()),
        patch(
            "mcp_server.tools.resource._check_owner_admin_role", new=AsyncMock(return_value=None)
        ),
        patch("mcp_server.tools.resource._log_tool_usage", new=AsyncMock()),
        patch("services.worker_app_identity.WorkerAppIdentityService") as identity,
        patch(
            "services.connector_provisioning.ConnectorProvisioningService",
            return_value=service,
        ),
    ):
        identity.return_value.get_identity = AsyncMock(return_value=None)
        result = await handle_setup_connector(
            {"connector_type": "slack", "resource_id": "slack_general"}, "user-1", uuid4()
        )
    return json.loads(result[0].text)


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["store_turns_on", "stored_turns_remain"])
async def test_setup_connector_answers_conflict_with_the_reason(reason: str):
    payload = await _setup_connector(_refusal(reason))
    assert payload["error"] == "conflict"
    assert payload["reason"] == reason


@pytest.mark.asyncio
async def test_setup_connector_keeps_the_code_of_another_conflict():
    payload = await _setup_connector(ConflictError("Something else"))
    assert payload["error"] == "RES-002"
