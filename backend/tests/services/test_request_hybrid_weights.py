"""#3149: optional per-request hybrid weights on recall / search.

- validation: both or neither, each 0..1, summing to 1 within 1e-6, only with
  the hybrid search mode (an omitted mode counts as hybrid);
- a search with weights runs the weighted fusion with them, whatever the
  context's stored fusion (auto / weighted / rrf) and the deployment's
  HYBRID_FUSION, and reports ``weighted`` in ``timings.fusion``; the rerank
  still runs after the fusion;
- the context's config is read, never written, so a sync-managed (locked)
  context accepts weights;
- without weights nothing changes, the serialized response included.

The search harness is test_search_fusion.py's (legs, config, settings).
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from pydantic import ValidationError

from models.schemas import RecallHybridWeights, RecallRequest, RecallResponse
from services.recall_timings import RecallTimings
from tests.services import test_search_fusion as _fusion
from tests.services.test_search_fusion import (
    _CTX,
    _KEYWORD,
    _SEMANTIC,
    _WS,
    _ctx,
    _ids,
    _service,
    _without_ranks,
)
from utils.hybrid_weights import WEIGHT_SUM_TOLERANCE, validate_hybrid_weights

pytestmark = pytest.mark.usefixtures("no_identity_links")

# test_search_fusion's fixtures: its autouse embedding routing and use_fusion.
_routing = _fusion._routing
use_fusion = _fusion.use_fusion


# --- validation --------------------------------------------------------------------


class TestValidate:
    @pytest.mark.parametrize("mode", [None, "hybrid"])
    @pytest.mark.parametrize(
        "pair", [(0.8, 0.2), (0.6, 0.4), (1, 0), (0.0, 1.0), (0.3, 0.7 + WEIGHT_SUM_TOLERANCE / 2)]
    )
    def test_a_valid_pair_comes_back_as_floats(self, pair, mode):
        result = validate_hybrid_weights(*pair, mode)
        assert result == (float(pair[0]), float(pair[1]))
        assert all(type(v) is float for v in result)

    @pytest.mark.parametrize("mode", [None, "hybrid", "keyword", "semantic"])
    def test_neither_is_none_in_every_mode(self, mode):
        assert validate_hybrid_weights(None, None, mode) is None

    @pytest.mark.parametrize(
        ("semantic", "bm25", "mode", "message"),
        [
            (0.8, None, None, "both or neither"),
            (None, 0.2, "hybrid", "both or neither"),
            (0.8, 0.3, None, "sum to 1"),
            (0.6, 0.4 + 1e-5, None, "sum to 1"),
            (1.2, -0.2, None, "from 0 to 1"),
            (-0.1, 1.1, None, "from 0 to 1"),
            (True, 0, None, "semantic_weight must be"),
            ("0.8", 0.2, None, "semantic_weight must be"),
            (0.8, float("nan"), None, "bm25_weight must be"),
            (0.8, 0.2, "keyword", "search_mode 'hybrid'"),
            (0.8, 0.2, "semantic", "search_mode 'hybrid'"),
        ],
    )
    def test_refusals(self, semantic, bm25, mode, message):
        with pytest.raises(ValueError, match=message):
            validate_hybrid_weights(semantic, bm25, mode)


class TestRecallRequest:
    def test_weights_are_optional_and_absent_by_default(self):
        request = RecallRequest(query="q")
        assert request.semantic_weight is None and request.bm25_weight is None
        assert request.hybrid_weights is None

    def test_a_pair_is_carried(self):
        request = RecallRequest(query="q", semantic_weight=0.8, bm25_weight=0.2)
        assert request.hybrid_weights == (0.8, 0.2)
        # search_mode stays as sent (None): the recall pins hybrid itself.
        assert request.search_mode is None

    @pytest.mark.parametrize(
        "extra",
        [
            {"semantic_weight": 0.8},
            {"bm25_weight": 0.2},
            {"semantic_weight": 0.8, "bm25_weight": 0.3},
            {"semantic_weight": 1.5, "bm25_weight": -0.5},
            {"semantic_weight": 0.8, "bm25_weight": 0.2, "search_mode": "keyword"},
            {"semantic_weight": 0.8, "bm25_weight": 0.2, "search_mode": "semantic"},
            {"semantic_weight": True, "bm25_weight": False},
            {"semantic_weight": "0.8", "bm25_weight": "0.2"},
        ],
    )
    def test_refused_at_the_schema(self, extra):
        with pytest.raises(ValidationError):
            RecallRequest(query="q", **extra)

    def test_the_response_without_weights_serializes_as_before(self):
        body = RecallResponse(results=[]).model_dump()
        assert "hybrid_weights" not in body
        assert "hybrid_weights" not in RecallResponse(results=[]).model_dump_json()

    def test_the_response_with_weights_reports_them_and_weighted(self):
        response = RecallResponse(
            results=[], hybrid_weights=RecallHybridWeights(semantic_weight=0.8, bm25_weight=0.2)
        )
        assert response.model_dump(exclude_none=True)["hybrid_weights"] == {
            "semantic_weight": 0.8,
            "bm25_weight": 0.2,
            "fusion": "weighted",
        }


# --- the search --------------------------------------------------------------------


async def _search(service, *, config, weights=None, use_rerank=None, timings=None):
    service._get_search_config = AsyncMock(return_value=config)
    ctx_svc = MagicMock()
    ctx_svc.is_context_shared = AsyncMock(return_value=False)
    quota = MagicMock()
    quota.check_feature_access = AsyncMock(return_value=(True, None))
    with (
        patch(
            "services.search_service.search_memories_qdrant",
            new=AsyncMock(return_value=[dict(r) for r in _SEMANTIC]),
        ),
        patch(
            "services.search_service.search_memories_fulltext",
            new=AsyncMock(return_value=[dict(r) for r in _KEYWORD]),
        ),
        patch("services.context_service.ContextService", return_value=ctx_svc),
        patch("services.quota_service.QuotaService", return_value=quota),
    ):
        kwargs = {} if weights is None else {"hybrid_weights": weights}
        return await service.hybrid_search(
            query="q",
            user_id="u",
            workspace_id=_WS,
            context_id=_CTX,
            k=8,
            use_rerank=use_rerank,
            timings=timings,
            **kwargs,
        )


_RRF_ORDER = ["A", "K", "B", "C", "Z", "D", "E", "F"]


class TestSearchWithWeights:
    @pytest.mark.parametrize("deployment", ["weighted", "rrf", "keyword_floor"])
    @pytest.mark.parametrize("stored", [None, "auto", "weighted", "rrf"])
    async def test_weights_run_weighted_fusion_whatever_the_stored_fusion(
        self, use_fusion, deployment, stored
    ):
        use_fusion(deployment)
        timings = RecallTimings()
        rows = await _search(_service(), config=_ctx(stored), weights=(0.2, 0.8), timings=timings)
        expected = _service()._merge_results(
            [dict(r) for r in _SEMANTIC], [dict(r) for r in _KEYWORD], 0.2, 0.8
        )
        assert _without_ranks(rows) == expected
        assert timings.fusion == "weighted"
        # The keyword-leaning pair lifts the keyword-only hit K to the top.
        assert _ids(rows)[0] == "K"

    async def test_the_request_weights_replace_the_contexts(self, use_fusion):
        use_fusion("weighted")
        cfg = _ctx("weighted", semantic=0.7, bm25=0.3)
        rows = await _search(_service(), config=cfg, weights=(0.6, 0.4))
        assert rows[0]["hybrid_score"] == pytest.approx(0.6 + 0.4 * 0.5)

    @pytest.mark.parametrize("stored", ["auto", "rrf"])
    async def test_without_weights_the_stored_fusion_still_rules(self, use_fusion, stored):
        use_fusion("rrf")
        before = await _search(_service(), config=_ctx(stored))
        assert _ids(before) == _RRF_ORDER
        with_none = await _search(_service(), config=_ctx(stored), weights=None)
        assert with_none == before

    async def test_the_config_is_not_written(self, use_fusion):
        use_fusion("rrf")
        cfg = _ctx("rrf", semantic=0.6, bm25=0.4)
        await _search(_service(), config=cfg, weights=(0.9, 0.1))
        assert (cfg.semantic_weight, cfg.bm25_weight, cfg.fusion) == (0.6, 0.4, "rrf")

    async def test_rerank_still_runs_after_the_weighted_fusion(self, use_fusion):
        """k=8 with rerank on: the pool is the weighted list (with the
        request's weights), handed to the reranker."""
        use_fusion("rrf")
        service = _service()
        await _search(service, config=_ctx("rrf", use_rerank=True), weights=(0.2, 0.8))
        service.reranker_service.rerank.assert_awaited_once()
        candidates = service.reranker_service.rerank.await_args.kwargs["candidates"]
        assert _ids(candidates)[0] == "K"


class TestSyncManagedContext:
    async def test_a_locked_context_accepts_weights_and_its_config_stays_locked(self, use_fusion):
        """The search reads the config through the repository and never
        writes it: the sync lock's write guard is not reached, and the
        stored row is untouched."""
        use_fusion("weighted")
        cfg = _ctx("auto", semantic=0.6, bm25=0.4)
        repo = MagicMock()
        repo.create_or_get = AsyncMock(return_value=cfg)
        repo.update = AsyncMock(side_effect=AssertionError("config written"))
        lock = AsyncMock(side_effect=AssertionError("sync guard reached"))
        service = _service()
        ctx_svc = MagicMock()
        ctx_svc.is_context_shared = AsyncMock(return_value=False)
        with (
            patch("services.search_service.ContextSearchConfigRepository", return_value=repo),
            patch("services.sync_managed_guard.assert_context_mutable", new=lock),
            patch(
                "services.search_service.search_memories_qdrant",
                new=AsyncMock(return_value=[dict(r) for r in _SEMANTIC]),
            ),
            patch(
                "services.search_service.search_memories_fulltext",
                new=AsyncMock(return_value=[dict(r) for r in _KEYWORD]),
            ),
            patch("services.context_service.ContextService", return_value=ctx_svc),
        ):
            rows = await service.hybrid_search(
                query="q",
                user_id="u",
                workspace_id=_WS,
                context_id=str(uuid4()),
                k=8,
                hybrid_weights=(0.2, 0.8),
            )
        assert _ids(rows)[0] == "K"
        repo.create_or_get.assert_awaited_once()
        repo.update.assert_not_awaited()
        lock.assert_not_awaited()
        assert (cfg.semantic_weight, cfg.bm25_weight, cfg.fusion) == (0.6, 0.4, "auto")


# --- the recall's mode resolution -----------------------------------------------


class TestRecallPinsHybrid:
    async def test_weights_keep_the_router_off_an_active_context(self):
        from services.memory_service import MemoryService

        svc = MemoryService.__new__(MemoryService)
        request = RecallRequest(query="ABC-123 spec", semantic_weight=0.3, bm25_weight=0.7)
        config = SimpleNamespace(routing_mode="active")
        with patch("services.memory_service.classify_query") as classify:
            mode = await svc._resolve_search_mode(
                request, uuid4(), cross_context=False, config=config
            )
        assert mode == "hybrid"
        classify.assert_not_called()


async def _real_recall(request: RecallRequest):
    """MemoryService.recall with its IO boundaries mocked; the search finds nothing."""
    from services.memory_service import MemoryService

    service = MemoryService(db=AsyncMock())
    service._recall_check_agent_bindings = AsyncMock()
    service._recall_prepare = AsyncMock(
        return_value=SimpleNamespace(
            request=request.model_copy(update={"search_mode": request.search_mode or "hybrid"}),
            effective_workspace_id=uuid4(),
            is_shared_context_read=False,
            neural_enabled=False,
            search_context_id=str(uuid4()),
            search_config=None,
        )
    )
    service._recall_resolve_cluster_filter = AsyncMock(return_value=None)
    service._empty_recall_response = AsyncMock(side_effect=lambda **_k: RecallResponse(results=[]))
    service.search_service = MagicMock()
    service.search_service.hybrid_search = AsyncMock(return_value=[])
    response = await service.recall(
        request,
        user_id="u",
        current_context_id=uuid4(),
        current_workspace_id=uuid4(),
        capacity_gate=False,
    )
    return response, service.search_service.hybrid_search.await_args.kwargs


class TestRecallWiring:
    async def test_weights_reach_the_search_and_the_response(self):
        response, kwargs = await _real_recall(
            RecallRequest(query="q", semantic_weight=0.6, bm25_weight=0.4)
        )
        assert kwargs["hybrid_weights"] == (0.6, 0.4)
        assert kwargs["search_mode"] == "hybrid"
        assert response.model_dump(exclude_none=True)["hybrid_weights"] == {
            "semantic_weight": 0.6,
            "bm25_weight": 0.4,
            "fusion": "weighted",
        }

    async def test_without_weights_nothing_is_added(self):
        response, kwargs = await _real_recall(RecallRequest(query="q"))
        assert kwargs["hybrid_weights"] is None
        assert response.hybrid_weights is None
        assert "hybrid_weights" not in response.model_dump()
