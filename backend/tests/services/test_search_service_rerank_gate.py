"""#1572: the effective ``use_rerank`` flag and fail-open at the SearchService gate.

Before #1572 a context's ``use_rerank=true`` was inert — callers defaulted to
False and the gate is an AND. Now:

- ``use_rerank=None`` (caller omitted it) follows the context config;
- an explicit False forces reranking off; an explicit True still requires the
  context to allow it (#130, unchanged);
- ``ENABLE_RERANKING=false`` never reranks, whatever the flags say;
- the plan gate (``reranking`` feature) is unchanged: a free workspace does not
  rerank;
- a provider failure fails open to the un-reranked hybrid results and emits the
  stable ``rerank_failed_open`` event (the operator-alertable telemetry).

House style follows test_search_service.py: Qdrant/BM25/ContextService patched,
``_get_search_config`` replaced with a duck-typed config object.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
import structlog

from config.settings import Settings
from services.reranker_service import RerankerService, VLLMReranker
from services.search_service import SearchService

pytestmark = pytest.mark.usefixtures("no_identity_links")


_WS = "00000000-0000-0000-0000-000000000001"
_CTX = "00000000-0000-0000-0000-000000000002"

_RERANK_ENV = [
    "ENABLE_RERANKING",
    "HYBRID_FUSION",
    "RERANK_BASE_URL",
    "RERANK_MODEL",
    "SELF_HOSTED_BASE_URL",
    "DEFAULT_RERANKER_PROVIDER",
    "DEFAULT_USE_RERANK",
    "DEFAULT_RERANKER_MODEL",
]


def _config(use_rerank: bool, provider: str = "self_hosted", model: str | None = None):
    return type(
        "Cfg",
        (),
        {
            "semantic_weight": 0.6,
            "bm25_weight": 0.4,
            "fetch_factor": 3,
            "use_rerank": use_rerank,
            "reranker_provider": provider,
            "reranker_model": model,
            "embedding_model": "text-embedding-3-small",
            "embedding_dimensions": 512,
        },
    )()


@pytest.fixture(autouse=True)
def _routing():
    with patch(
        "services.search_service.resolve_routing_from_config",
        return_value=(
            "kagura_memories",
            MagicMock(
                embed_with_usage=AsyncMock(return_value=([0.1] * 512, 0)),
                provider="openai",
                model="text-embedding-3-small",
            ),
        ),
    ):
        yield


@pytest.fixture
def settings(monkeypatch) -> Settings:
    for key in _RERANK_ENV:
        monkeypatch.delenv(key, raising=False)
    s = Settings(_env_file=None)
    monkeypatch.setattr("services.search_service.get_settings", lambda: s)
    monkeypatch.setattr("config.settings.get_settings", lambda: s)
    return s


@pytest.fixture
def db():
    return MagicMock()


@pytest.fixture
def service(db):
    svc = SearchService(db)
    svc.reranker_service = MagicMock()
    svc.reranker_service.rerank = AsyncMock(
        return_value=[{"id": "m2", "score": 0.8, "payload": {"summary": "b"}, "rerank_score": 0.9}]
    )
    return svc


_SEMANTIC = [
    {"id": "m1", "score": 0.9, "payload": {"summary": "a"}},
    {"id": "m2", "score": 0.8, "payload": {"summary": "b"}},
]


async def _search(
    service,
    *,
    use_rerank,
    config,
    plan_allows=True,
    workspace_id=_WS,
    semantic=_SEMANTIC,
    context_id=_CTX,
):
    service._get_search_config = AsyncMock(return_value=config)
    ctx_svc = MagicMock()
    ctx_svc.is_context_shared = AsyncMock(return_value=False)
    quota = MagicMock()
    quota.check_feature_access = AsyncMock(
        return_value=(plan_allows, None if plan_allows else "reranking requires Basic")
    )
    with (
        patch(
            "services.search_service.search_memories_qdrant", new=AsyncMock(return_value=semantic)
        ),
        patch("services.search_service.search_memories_fulltext", new=AsyncMock(return_value=[])),
        patch("services.context_service.ContextService", return_value=ctx_svc),
        patch("services.quota_service.QuotaService", return_value=quota),
    ):
        return await service.hybrid_search(
            query="q",
            user_id="u",
            workspace_id=workspace_id,
            context_id=context_id,
            k=5,
            use_rerank=use_rerank,
        )


class TestEffectiveFlag:
    async def test_omitted_flag_follows_context_config_on(self, service, settings):
        await _search(service, use_rerank=None, config=_config(True))
        service.reranker_service.rerank.assert_awaited_once()

    async def test_omitted_flag_follows_context_config_off(self, service, settings):
        """Acceptance 4: existing contexts hold use_rerank=false → unchanged."""
        await _search(service, use_rerank=None, config=_config(False))
        service.reranker_service.rerank.assert_not_awaited()

    async def test_explicit_false_forces_off(self, service, settings):
        await _search(service, use_rerank=False, config=_config(True))
        service.reranker_service.rerank.assert_not_awaited()

    async def test_explicit_true_still_requires_the_context(self, service, settings):
        """#130 AND gate is unchanged for callers that pass a bool."""
        await _search(service, use_rerank=True, config=_config(False))
        service.reranker_service.rerank.assert_not_awaited()

    async def test_explicit_true_with_context_on_reranks(self, service, settings):
        await _search(service, use_rerank=True, config=_config(True))
        service.reranker_service.rerank.assert_awaited_once()

    async def test_reranker_gets_the_doubled_fetch_window(self, service, settings):
        """Issue #67: the fetch window doubles when reranking is effective, and
        that must key off the resolved flag, not the raw caller argument."""
        await _search(service, use_rerank=None, config=_config(True))
        kwargs = service.reranker_service.rerank.await_args.kwargs
        assert kwargs["context_id"] == _CTX and kwargs["workspace_id"] == _WS
        assert kwargs["context_ids"] is None

    async def test_reranker_gets_every_listed_context(self, service, settings):
        """#3393: a recall over several contexts names them all to the
        reranker service, which decides on them whether a key is used."""
        ids = [_CTX, "00000000-0000-0000-0000-000000000003"]
        await _search(service, use_rerank=None, config=_config(True), context_id=ids)
        kwargs = service.reranker_service.rerank.await_args.kwargs
        assert kwargs["context_id"] == _CTX and kwargs["context_ids"] == ids

    async def test_results_stay_in_search_order_when_no_provider_is_used(self, service, settings):
        """#3393: a list of contexts the key does not serve is answered un-reranked."""
        service.reranker_service = RerankerService(MagicMock())
        service.reranker_service.get_active_provider = AsyncMock(return_value=None)
        with structlog.testing.capture_logs() as logs:
            results = await _search(
                service,
                use_rerank=None,
                config=_config(True, "voyage"),
                context_id=[_CTX, "00000000-0000-0000-0000-000000000003"],
            )
        assert [r["id"] for r in results] == ["m1", "m2"]
        assert not any("rerank_score" in r for r in results)
        assert not [e for e in logs if e["event"] == "rerank_failed_open"]


class TestDeploymentAndPlanGates:
    async def test_enable_reranking_false_never_reranks(self, service, settings):
        """Acceptance 4: ENABLE_RERANKING=false wins even with both flags true."""
        settings.enable_reranking = False
        results = await _search(service, use_rerank=True, config=_config(True))
        service.reranker_service.rerank.assert_not_awaited()
        # Plain hybrid results still come back; the skip itself is logged at
        # debug (``reranking_disabled_by_deployment``), below the capture floor.
        assert [r["id"] for r in results] == ["m1", "m2"]

    async def test_free_workspace_does_not_rerank(self, service, settings):
        """Acceptance 1 (free half): the plan gate still decides."""
        with structlog.testing.capture_logs() as logs:
            await _search(service, use_rerank=None, config=_config(True), plan_allows=False)
        service.reranker_service.rerank.assert_not_awaited()
        assert any(e["event"] == "reranking_disabled_by_plan_tier" for e in logs)


class TestFailOpen:
    async def test_provider_failure_returns_hybrid_results_and_logs_stable_event(
        self, service, settings
    ):
        """Acceptance 3: reranker outage → un-reranked results + rerank_failed_open."""
        service.reranker_service.rerank = AsyncMock(
            side_effect=RuntimeError("self_hosted rerank backend unavailable")
        )
        with structlog.testing.capture_logs() as logs:
            results = await _search(service, use_rerank=None, config=_config(True, "self_hosted"))

        assert [r["id"] for r in results] == ["m1", "m2"], "hybrid order, never an empty recall"
        events = [e for e in logs if e["event"] == "rerank_failed_open"]
        assert len(events) == 1
        event = events[0]
        assert event["log_level"] == "warning"
        assert event["provider"] == "self_hosted"
        assert event["error_class"] == "RuntimeError"
        assert event["context_id"] == _CTX
        assert event["workspace_id"] == _WS

    async def test_http_error_from_vllm_fails_open_too(self, service, settings):
        service.reranker_service.rerank = AsyncMock(
            side_effect=httpx.ConnectError("connection refused")
        )
        with structlog.testing.capture_logs() as logs:
            results = await _search(service, use_rerank=None, config=_config(True))
        assert len(results) == 2
        assert [e["error_class"] for e in logs if e["event"] == "rerank_failed_open"] == [
            "ConnectError"
        ]

    async def test_fail_open_log_carries_no_error_text(self, service, settings):
        """#2033 (CSO): str(e) of an httpx error embeds the request URL, which
        may carry credentials — log the class and the status code instead."""
        request = httpx.Request("POST", "http://user:secret@gpu:8002/v1/rerank")
        response = httpx.Response(503, request=request)
        service.reranker_service.rerank = AsyncMock(
            side_effect=httpx.HTTPStatusError(
                "503 for url http://user:secret@gpu:8002/v1/rerank",
                request=request,
                response=response,
            )
        )
        with structlog.testing.capture_logs() as logs:
            await _search(service, use_rerank=None, config=_config(True))
        (event,) = [e for e in logs if e["event"] == "rerank_failed_open"]
        assert "error" not in event
        assert event["error_class"] == "HTTPStatusError"
        assert event["status_code"] == 503
        assert "secret" not in repr(event)

    async def test_fail_open_without_a_status_code(self, service, settings):
        service.reranker_service.rerank = AsyncMock(side_effect=RuntimeError("down"))
        with structlog.testing.capture_logs() as logs:
            await _search(service, use_rerank=None, config=_config(True))
        (event,) = [e for e in logs if e["event"] == "rerank_failed_open"]
        assert event["status_code"] is None

    async def test_unreachable_self_hosted_reranker_fails_open_to_unreranked_order(
        self, service, settings, monkeypatch
    ):
        """#2957: a self-hosted reranker whose server cannot be reached gives
        the un-reranked hybrid order, never a failed recall. Pins the existing
        path end to end: every per-document request fails with a connect
        error, ``SelfHostedReranker`` raises its "backend unavailable"
        ``RuntimeError`` and ``hybrid_search`` fails open with
        ``rerank_failed_open``."""
        from services.reranker_service import SelfHostedReranker

        async def _refused(self, url, json=None, headers=None, **kwargs):
            raise httpx.ConnectError("connection refused")

        monkeypatch.setattr(httpx.AsyncClient, "post", _refused)
        service.reranker_service = RerankerService(MagicMock())
        service.reranker_service.get_active_provider = AsyncMock(
            return_value=SelfHostedReranker("http://gpu.example.com:8002", prompt_format="raw")
        )
        with structlog.testing.capture_logs() as logs:
            results = await _search(service, use_rerank=None, config=_config(True, "self_hosted"))
        assert [r["id"] for r in results] == ["m1", "m2"]
        assert [
            e["error_class"] for e in logs if e["event"] == "self_hosted_rerank_score_failed"
        ] == [
            "ConnectError",
            "ConnectError",
        ]
        (event,) = [e for e in logs if e["event"] == "rerank_failed_open"]
        assert event["error_class"] == "RuntimeError"
        assert "error" not in event

    async def test_a_voyage_call_past_its_time_limit_fails_open(
        self, service, settings, monkeypatch
    ):
        """A Voyage rerank that does not answer within
        ``RERANK_PROVIDER_TIMEOUT_SECONDS`` gives the un-reranked hybrid order,
        like any other provider error."""
        import asyncio
        import sys
        import types

        import services.reranker_service as reranker_module
        from services.reranker_service import VoyageReranker

        class _StuckClient:
            def __init__(self, **kwargs):
                pass

            async def rerank(self, **kwargs):
                await asyncio.sleep(30)

        module = types.ModuleType("voyageai")
        module.AsyncClient = _StuckClient  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "voyageai", module)
        monkeypatch.setattr(reranker_module, "RERANK_PROVIDER_TIMEOUT_SECONDS", 0.05)
        service.reranker_service = RerankerService(MagicMock())
        service.reranker_service.get_active_provider = AsyncMock(return_value=VoyageReranker("k"))
        with structlog.testing.capture_logs() as logs:
            results = await asyncio.wait_for(
                _search(service, use_rerank=None, config=_config(True, "voyage")), timeout=5
            )
        assert [r["id"] for r in results] == ["m1", "m2"]
        (failed,) = [e for e in logs if e["event"] == "voyage_rerank_failed"]
        assert failed["error_class"] == "TimeoutError"
        (event,) = [e for e in logs if e["event"] == "rerank_failed_open"]
        assert event["error_class"] == "VoyageError"
        assert event["provider"] == "voyage"


class TestResourceIndexedCandidates:
    async def test_pool_with_a_resource_row_is_reranked_without_failing_open(
        self, service, settings
    ):
        """#3031: a resource-indexed point (no ``summary`` in its payload) in
        the pool reaches the provider instead of failing open for every row."""
        provider = MagicMock()
        provider.provider_name = "self_hosted"
        provider.rerank = AsyncMock(
            return_value=[
                {"index": 1, "relevance_score": 0.9},
                {"index": 0, "relevance_score": 0.1},
            ]
        )
        service.reranker_service = RerankerService(MagicMock())
        service.reranker_service.get_active_provider = AsyncMock(return_value=provider)
        pool = [
            {"id": "m1", "score": 0.9, "payload": {"summary": "a"}},
            {"id": "r1", "score": 0.8, "payload": {"content": "title: Q3 plan"}},
        ]
        with structlog.testing.capture_logs() as logs:
            results = await _search(service, use_rerank=None, config=_config(True), semantic=pool)

        assert not [e for e in logs if e["event"] == "rerank_failed_open"]
        provider.rerank.assert_awaited_once()
        documents = provider.rerank.await_args.args[1]
        assert len(documents) == 2 and all(d.strip() for d in documents)
        assert [r["id"] for r in results] == ["r1", "m1"]


class TestSelfHostedDefaultEndToEnd:
    """Acceptance 1 (recall half): a context stamped with the self_hosted
    deployment default reranks through RERANK_BASE_URL with use_rerank omitted
    and no ExternalAPIKey — the real RerankerService selects VLLMReranker."""

    async def test_omitted_flag_reranks_through_vllm_without_a_key(self, db, monkeypatch):
        for key in _RERANK_ENV:
            monkeypatch.delenv(key, raising=False)
        s = Settings(
            _env_file=None,
            rerank_base_url="http://gpu:8002",
            rerank_model="qwen3-reranker-0.6b",
            default_reranker_provider="self_hosted",
            default_use_rerank=True,
        )
        monkeypatch.setattr("services.search_service.get_settings", lambda: s)
        monkeypatch.setattr("config.settings.get_settings", lambda: s)

        # The stored row a fresh context gets under this deployment.
        ctx_row = MagicMock()
        ctx_row.use_rerank = True
        ctx_row.reranker_provider = "self_hosted"
        ctx_row.reranker_model = "qwen3-reranker-0.6b"
        db.execute = AsyncMock(return_value=MagicMock(scalar_one_or_none=lambda: ctx_row))

        posted: list[tuple[str, dict]] = []

        async def fake_post(self, url, json=None, **kwargs):
            posted.append((url, json))
            resp = MagicMock()
            resp.raise_for_status = lambda: None
            resp.json = lambda: {
                "results": [
                    {"index": 1, "relevance_score": 0.95},
                    {"index": 0, "relevance_score": 0.10},
                ]
            }
            return resp

        monkeypatch.setattr(httpx.AsyncClient, "post", fake_post, raising=True)

        service = SearchService(db)
        assert isinstance(service.reranker_service, RerankerService)
        chosen = await service.reranker_service.get_active_provider(
            "u", context_id=_CTX, workspace_id=_WS
        )
        assert isinstance(chosen, VLLMReranker)

        results = await _search(service, use_rerank=None, config=_config(True, "self_hosted"))

        assert len(posted) == 1 and posted[0][0] == "http://gpu:8002/v1/rerank"
        assert posted[0][1]["model"] == "qwen3-reranker-0.6b"
        assert [r["id"] for r in results] == ["m2", "m1"], "reranked order from /v1/rerank"
        assert results[0]["rerank_score"] == pytest.approx(0.95)
