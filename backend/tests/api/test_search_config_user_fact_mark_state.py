"""#3076: ``user_fact_mark_state`` on the search-config response.

Whether the deployment runs the user-fact mark for the context's workspace:
``off`` (the mark is off; no query), ``on`` (it runs; with the plan gate off
no query either), ``plan`` (gated by plan and the plan lacks the feature), or
``null`` when the plan read failed (logged once; the response, and so a PUT
that already committed, still answers).
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from utils.exceptions import AuthorizationError

_MODULE = "api.routes.context_search_config"
_POLICY = "services.user_fact_mark_policy"


def _perms(*, owner: bool) -> MagicMock:
    perms = MagicMock()
    perms.check_context_write = AsyncMock()
    perms.check_context_owner = AsyncMock(side_effect=None if owner else AuthorizationError())
    return perms


def _row():
    from datetime import UTC, datetime

    now = datetime(2026, 10, 19, tzinfo=UTC)
    return SimpleNamespace(
        context_id=uuid4(),
        semantic_weight=0.6,
        bm25_weight=0.4,
        fetch_factor=3,
        use_rerank=False,
        reranker_provider="voyage",
        reranker_model="rerank-2",
        embedding_model="qwen3-embedding:4b",
        embedding_dimensions=2560,
        reinforce_enabled=True,
        reinforce_max_boost=0.15,
        reinforce_require_host_arbitration=False,
        routing_mode="off",
        content_chunks_enabled=False,
        created_at=now,
        updated_at=now,
    )


async def _get(row, *, owner: bool):
    from api.routes.context_search_config import get_context_search_config
    from services.content_chunk_policy import ContentChunksStatus

    repo = MagicMock()
    repo.create_or_get = AsyncMock(return_value=row)
    repo.content_chunk_backfill_pending = AsyncMock(return_value=0)
    chunks = ContentChunksStatus(stored=False, supported=True, gated=False, in_use=0)
    with (
        patch(f"{_MODULE}.PermissionService", return_value=_perms(owner=owner)),
        patch(f"{_MODULE}.ContextSearchConfigRepository", return_value=repo),
        patch(f"{_MODULE}.chunk_points_supported", return_value=True),
        patch(f"{_MODULE}.content_chunks_status", AsyncMock(return_value=chunks)),
    ):
        return await get_context_search_config(uuid4(), {"user_id": "u-1"}, db=AsyncMock())


async def _state(*, mark: bool, gated: bool, plan: object = "free"):
    plan_read = (
        AsyncMock(side_effect=plan)
        if isinstance(plan, BaseException)
        else AsyncMock(return_value=plan)
    )
    with (
        patch("services.user_fact_mark.mark_enabled", return_value=mark),
        patch(f"{_POLICY}.mark_gated", return_value=gated),
        patch(f"{_POLICY}.context_plan_name", plan_read),
        patch(f"{_POLICY}.logger") as log,
    ):
        response = await _get(_row(), owner=True)
    return response, plan_read, log


@pytest.mark.asyncio
async def test_off_runs_no_query():
    response, plan_read, _ = await _state(mark=False, gated=True)
    assert response.user_fact_mark_state == "off"
    plan_read.assert_not_awaited()


@pytest.mark.asyncio
async def test_on_with_the_gate_off_runs_no_query():
    response, plan_read, _ = await _state(mark=True, gated=False, plan="free")
    assert response.user_fact_mark_state == "on"
    plan_read.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("plan", "state"), [("free", "plan"), ("basic", "on"), ("pro", "on"), ("promax", "on")]
)
async def test_gated_follows_the_plan(plan, state):
    response, plan_read, _ = await _state(mark=True, gated=True, plan=plan)
    assert response.user_fact_mark_state == state
    plan_read.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_failed_read_answers_null_and_logs_once():
    response, _, log = await _state(mark=True, gated=True, plan=ConnectionError("down"))
    assert response.user_fact_mark_state is None
    assert [c.args for c in log.warning.call_args_list] == [("user_fact_mark_state_load_failed",)]
    # The rest of the response is built as usual.
    assert response.content_chunks_can_change is True


@pytest.mark.asyncio
async def test_a_put_answers_after_a_failed_read():
    """The PUT has committed when the response is built: a failed plan read
    must not turn it into an error."""
    from api.routes.context_search_config import build_search_config_response
    from services.content_chunk_policy import ContentChunksStatus

    repo = MagicMock()
    repo.content_chunk_backfill_pending = AsyncMock(return_value=0)
    perms = MagicMock()
    perms.check_context_owner = AsyncMock()
    chunks = ContentChunksStatus(stored=False, supported=True, gated=False, in_use=0)
    with (
        patch("services.user_fact_mark.mark_enabled", return_value=True),
        patch(f"{_POLICY}.mark_gated", return_value=True),
        patch(f"{_POLICY}.context_plan_name", AsyncMock(side_effect=RuntimeError("x"))),
        patch(
            "api.routes.context_search_config.content_chunks_status", AsyncMock(return_value=chunks)
        ),
        patch("api.routes.context_search_config.chunk_points_supported", return_value=True),
    ):
        response = await build_search_config_response(repo, perms, "u-1", uuid4(), _row())
    assert response.user_fact_mark_state is None


def test_the_field_defaults_to_null():
    from models.schemas import ContextSearchConfigResponse

    field = ContextSearchConfigResponse.model_fields["user_fact_mark_state"]
    assert field.default is None
