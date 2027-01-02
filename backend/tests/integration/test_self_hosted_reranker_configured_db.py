"""The self-hosted reranker is offered and used only where one is configured.

``SELF_HOSTED_BASE_URL`` also serves embeddings and language models, so on its
own it says nothing about a reranker. ``Settings.self_hosted_reranker_configured``
is the one rule; here are the surfaces that follow it, on Postgres: system info
and telemetry, the search-config writes over REST and MCP, the defaults of a new
or reset context, and a recall of a context that already stores the provider.
The HTTP transport is stubbed and records the requests.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID

import httpx
import pytest
import pytest_asyncio
import structlog
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from api.routes.context_search_config import (
    reset_context_search_config,
    update_context_search_config,
)
from api.routes.system import get_system_telemetry, system_info
from config.settings import Settings
from mcp_server.tools.search_config import handle_update_search_config
from models.auth import User, Workspace, WorkspaceMember, WorkspaceRole
from models.config import ContextSearchConfig
from models.schemas import ContextSearchConfigUpdate
from repositories.config_repository import ContextSearchConfigRepository
from services.search_service import SearchService
from utils.exceptions import ValidationError

from ._admin_helpers import make_context, make_user, make_workspace

pytestmark = pytest.mark.asyncio

ENDPOINT = "http://inference.example.com:8000"
LOCAL = "http://localhost:11434"
EMBEDDING_ONLY: dict[str, Any] = {
    "embedding_provider": "self_hosted",
    "self_hosted_base_url": ENDPOINT,
    "self_hosted_api_key": "test-key",
}
CONFIGURED: list[dict[str, Any]] = [
    {"rerank_base_url": "http://reranker.example.com:8002"},
    {**EMBEDDING_ONLY, "self_hosted_rerank_model": "dengcao/Qwen3-Reranker-8B:Q5_K_M"},
    {**EMBEDDING_ONLY, "default_reranker_provider": "self_hosted"},
]


@pytest.fixture
def deployment(monkeypatch):
    """Install a deployment's settings; reranking is on, as by default."""
    for name in (
        "RERANK_BASE_URL",
        "RERANK_MODEL",
        "SELF_HOSTED_BASE_URL",
        "SELF_HOSTED_RERANK_MODEL",
        "DEFAULT_RERANKER_PROVIDER",
        "DEFAULT_USE_RERANK",
        "DEFAULT_RERANKER_MODEL",
        "ENABLE_RERANKING",
    ):
        monkeypatch.delenv(name, raising=False)

    def _install(**overrides: Any) -> Settings:
        settings = Settings(_env_file=None, enable_reranking=True, **overrides)
        monkeypatch.setattr("config.settings._settings", settings)
        return settings

    _install(**EMBEDDING_ONLY)
    return _install


@pytest.fixture
def sent(monkeypatch) -> list[httpx.Request]:
    """Every request that reached the HTTP transport; each one is answered."""
    requests: list[httpx.Request] = []

    async def _handle(self: Any, request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/v1/rerank":
            results = [{"index": i, "relevance_score": s} for i, s in enumerate((0.2, 0.9))]
            return httpx.Response(200, json={"results": results}, request=request)
        score = "0.9" if b"second" in request.content else "0.2"
        return httpx.Response(200, json={"choices": [{"text": score}]}, request=request)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", _handle)
    return requests


class _World:
    def __init__(self, db: AsyncSession, owner_id: str, ws_id: UUID, ctx_id: UUID) -> None:
        self.db, self.owner_id, self.ws_id, self.ctx_id = db, owner_id, ws_id, ctx_id

    async def store(self, **values: Any) -> None:
        await self.db.execute(
            update(ContextSearchConfig)
            .where(ContextSearchConfig.context_id == self.ctx_id)
            .values(**values)
        )
        await self.db.commit()
        self.db.expire_all()

    async def stored(self) -> tuple[bool, str | None, str | None, int]:
        row = (
            await self.db.execute(
                select(
                    ContextSearchConfig.use_rerank,
                    ContextSearchConfig.reranker_provider,
                    ContextSearchConfig.reranker_model,
                    ContextSearchConfig.fetch_factor,
                ).where(ContextSearchConfig.context_id == self.ctx_id)
            )
        ).one()
        await self.db.commit()
        return tuple(row)  # type: ignore[return-value]

    async def rest(self, **fields: Any) -> Any:
        body = {
            "semantic_weight": 0.6,
            "bm25_weight": 0.4,
            "fetch_factor": 3,
            "use_rerank": False,
            "reranker_provider": "voyage",
            "reranker_model": "rerank-3-lite",
            **fields,
        }
        return await update_context_search_config(
            self.ctx_id,
            ContextSearchConfigUpdate(**body),
            {"user_id": self.owner_id},
            db=self.db,
        )

    async def mcp(self, **fields: Any) -> dict[str, Any]:
        async def _get_db():
            yield self.db

        with patch("db.base.get_db", new=_get_db):
            content = await handle_update_search_config(
                {"context_id": str(self.ctx_id), **fields}, self.owner_id, self.ws_id
            )
        items = content if isinstance(content, list) else content.content
        return json.loads(items[0].text)

    async def recall(self) -> list[dict[str, Any]]:
        """A hybrid search of the context; only the two vector/keyword reads
        and the query embedding are stubbed."""
        embedder = MagicMock(
            embed_with_usage=AsyncMock(return_value=([0.1] * 512, 0)),
            provider="openai",
            model="text-embedding-3-small",
        )
        rows = [
            {"id": "m1", "score": 0.9, "payload": {"summary": "first memory"}},
            {"id": "m2", "score": 0.8, "payload": {"summary": "second memory"}},
        ]
        with (
            patch(
                "services.search_service.resolve_routing_from_config",
                return_value=("kagura_memories", embedder),
            ),
            patch(
                "services.search_service.search_memories_qdrant", new=AsyncMock(return_value=rows)
            ),
            patch(
                "services.search_service.search_memories_fulltext", new=AsyncMock(return_value=[])
            ),
        ):
            return await SearchService(self.db).hybrid_search(
                query="a question",
                user_id=self.owner_id,
                workspace_id=str(self.ws_id),
                context_id=str(self.ctx_id),
                k=5,
                use_rerank=None,
            )


@pytest_asyncio.fixture
async def world(db_session: AsyncSession, async_engine: Any, deployment: Any):
    owner = make_user()
    db_session.add(owner)
    await db_session.flush()
    ws = make_workspace(owner_user_id=owner.user_id)
    ws.plan_name = "basic"
    db_session.add(ws)
    await db_session.flush()
    db_session.add(
        WorkspaceMember(workspace_id=ws.id, user_id=owner.user_id, role=WorkspaceRole.OWNER)
    )
    context = make_context(workspace_id=ws.id, created_by=owner.user_id)
    db_session.add(context)
    await db_session.flush()
    db_session.add(
        ContextSearchConfig(
            context_id=context.id,
            use_rerank=False,
            reranker_provider="voyage",
            reranker_model="rerank-3-lite",
        )
    )
    owner_id, ws_id, ctx_id = owner.user_id, ws.id, context.id
    await db_session.commit()
    yield _World(db_session, owner_id, ws_id, ctx_id)
    async with async_sessionmaker(async_engine, class_=AsyncSession)() as s:
        await s.execute(delete(Workspace).where(Workspace.id == ws_id))
        await s.execute(delete(User).where(User.user_id == owner_id))
        await s.commit()


STORED = {
    "use_rerank": True,
    "reranker_provider": "self_hosted",
    "reranker_model": "any-model-name",
}


# ---------------------------------------------------------------------------
# Embeddings only: no reranker
# ---------------------------------------------------------------------------


async def test_system_info_reports_no_platform_reranker(deployment: Any) -> None:
    info = await system_info()
    assert info["features"]["platform_reranker"] is False
    assert info["search_defaults"]["reranker_provider"] == "voyage"
    # A workspace can still rerank with its own key.
    assert info["features"]["reranking"] is True
    assert info["features"]["reranker_keys"] is True


@pytest.mark.parametrize(
    ("overrides", "probed"),
    [
        (EMBEDDING_ONLY, ENDPOINT),
        ({"embedding_provider": "openai"}, None),
        ({"embedding_provider": "openai", "self_hosted_rerank_model": "rr"}, LOCAL),
        ({"embedding_provider": "openai", "rerank_base_url": ENDPOINT}, ENDPOINT),
    ],
)
async def test_telemetry_probes_the_backend_that_is_in_use(
    db_session: AsyncSession,
    deployment: Any,
    monkeypatch: pytest.MonkeyPatch,
    overrides: dict[str, Any],
    probed: str | None,
) -> None:
    """``services.self_hosted`` is the state of the backend, embeddings
    included; whether it reranks is ``features.platform_reranker``."""
    probe = AsyncMock(return_value=(200, []))
    monkeypatch.setattr("api.routes.system._fetch_v1_models", probe)
    monkeypatch.setattr("qdrant_client.AsyncQdrantClient", MagicMock(side_effect=RuntimeError))
    deployment(**overrides)
    telemetry = await get_system_telemetry(user={"user_id": "u"}, db=db_session)
    assert [call.args[0] for call in probe.await_args_list] == ([probed] if probed else [])
    assert telemetry.services["self_hosted"].status == ("ok" if probed else "not_configured")


async def test_rest_refuses_the_provider(world: _World) -> None:
    with pytest.raises(ValidationError) as refused:
        await world.rest(**STORED)
    assert refused.value.status_code == 422
    assert refused.value.details["field"] == "reranker_provider"
    await world.db.rollback()
    assert await world.stored() == (False, "voyage", "rerank-3-lite", 3)


async def test_mcp_refuses_the_provider(world: _World) -> None:
    answer = await world.mcp(**STORED)
    assert answer["error"] == "invalid_search_config"
    assert "self_hosted" in answer["message"]
    assert await world.stored() == (False, "voyage", "rerank-3-lite", 3)


@pytest.mark.parametrize("stored_model", ["any-model-name", None])
async def test_a_context_that_stores_the_provider_is_not_reranked(
    world: _World,
    sent: list[httpx.Request],
    monkeypatch: pytest.MonkeyPatch,
    stored_model: str | None,
) -> None:
    await world.store(**{**STORED, "reranker_model": stored_model})
    # The signal is a debug line, which the configured log level drops, and one
    # warning per process.
    log = MagicMock()
    monkeypatch.setattr("services.reranker_service.logger", log)
    monkeypatch.setattr("services.reranker_service._SELF_HOSTED_NOT_CONFIGURED_WARNED", False)
    with structlog.testing.capture_logs() as logs:
        results = await world.recall()
        await world.recall()
    assert sent == []
    assert [r["id"] for r in results] == ["m1", "m2"]
    assert all("rerank_score" not in r for r in results)
    # Not a failure: the signal of a reranker that is not configured.
    assert [e for e in logs if e["event"] == "rerank_failed_open"] == []
    log.warning.assert_called_once()
    assert log.warning.call_args.args == ("self_hosted_reranker_not_configured",)
    assert "SELF_HOSTED_RERANK_MODEL" in log.warning.call_args.kwargs["hint"]
    assert log.debug.call_count == 2
    log.debug.assert_called_with(
        "no_reranker_configured",
        user_id=world.owner_id,
        context_id=str(world.ctx_id),
        reason="self_hosted_reranker_not_configured",
    )


async def test_it_does_not_fall_back_to_the_key_of_the_workspace(
    world: _World, sent: list[httpx.Request], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The context did not choose the provider of that key."""
    lookup = MagicMock(side_effect=AssertionError("the stored keys were read"))
    monkeypatch.setattr("services.reranker_service._reranker_key_query", lookup)
    await world.store(**STORED)
    assert [r["id"] for r in await world.recall()] == ["m1", "m2"]
    assert sent == []


async def test_the_other_settings_of_such_a_context_stay_editable(world: _World) -> None:
    """A stored value sent back is no change, and reranking can be turned off."""
    await world.store(**STORED)
    await world.rest(**STORED, fetch_factor=4)
    assert await world.stored() == (True, "self_hosted", "any-model-name", 4)
    assert (await world.mcp(fetch_factor=5))["status"] == "success"
    assert await world.stored() == (True, "self_hosted", "any-model-name", 5)
    assert (await world.mcp(reranker_model="another-model"))["error"] == "invalid_search_config"
    assert (await world.mcp(use_rerank=False))["status"] == "success"
    assert (await world.mcp(use_rerank=True))["error"] == "invalid_search_config"
    assert await world.stored() == (False, "self_hosted", "any-model-name", 5)
    await world.rest()
    assert await world.stored() == (False, "voyage", "rerank-3-lite", 3)


async def test_a_stored_provider_without_a_model_does_not_block_other_settings(
    world: _World,
) -> None:
    await world.store(use_rerank=False, reranker_provider="self_hosted", reranker_model=None)
    assert (await world.mcp(fetch_factor=5))["status"] == "success"


async def test_defaults_never_write_the_provider(world: _World, deployment: Any) -> None:
    """A self-hosted default without any endpoint: new and reset contexts get
    the key-based default, off."""
    deployment(
        embedding_provider="openai",
        default_reranker_provider="self_hosted",
        default_reranker_model="served-model",
    )
    await world.store(**STORED)
    await reset_context_search_config(world.ctx_id, {"user_id": world.owner_id}, db=world.db)
    assert (await world.stored())[:3] == (False, "voyage", "rerank-3-lite")

    await world.db.execute(
        delete(ContextSearchConfig).where(ContextSearchConfig.context_id == world.ctx_id)
    )
    await world.db.commit()
    world.db.expire_all()
    await ContextSearchConfigRepository(world.db).create_or_get(world.ctx_id)
    assert (await world.stored())[:3] == (False, "voyage", "rerank-3-lite")
    assert (await system_info())["features"]["platform_reranker"] is False


# ---------------------------------------------------------------------------
# A reranker is configured: as before
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("overrides", CONFIGURED, ids=["endpoint", "model", "default-provider"])
async def test_a_configured_reranker_is_offered_and_used(
    world: _World, deployment: Any, sent: list[httpx.Request], overrides: dict[str, Any]
) -> None:
    deployment(rerank_prompt_format="raw", **overrides)
    assert (await system_info())["features"]["platform_reranker"] is True
    await world.rest(**STORED)
    await world.rest()
    assert (await world.mcp(**STORED))["status"] == "success"
    assert await world.stored() == (True, "self_hosted", "any-model-name", 3)
    results = await world.recall()
    assert [r["id"] for r in results] == ["m2", "m1"]
    hosts = {r.url.host for r in sent}
    assert hosts == {httpx.URL(overrides.get("rerank_base_url", ENDPOINT)).host}
