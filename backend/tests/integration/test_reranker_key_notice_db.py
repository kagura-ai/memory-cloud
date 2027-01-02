"""Reranker keys and the recorded acknowledgement of their notice (#3393).

Storing, replacing or enabling a Voyage AI or Cohere key needs the current
version of the provider's notice in the request and writes one
``reranker_key_notices`` row in the same transaction. Disabling and deleting
need nothing and leave the rows. The rows go with the workspace and with the
account. With ``BYOK_KEY_KINDS=reranker`` no other key can be stored or enabled.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID

import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from api.routes.context_search_config import build_search_config_response
from api.routes.contexts import get_context
from api.routes.external_keys import (
    ExternalKeyCreate,
    ExternalKeyToggle,
    ExternalKeyUpdate,
    create_external_key,
    delete_external_key,
    encrypt_value,
    list_external_keys,
    toggle_external_key,
    update_external_key,
)
from config.settings import Settings
from models.auth import ExternalAPIKey, User, Workspace, WorkspaceMember, WorkspaceRole
from models.config import ContextSearchConfig
from models.reranker_key_notice import RerankerKeyNotice
from repositories.config_repository import ContextSearchConfigRepository
from services.context_service import ContextService
from services.permission_service import PermissionService
from services.reranker_key_notice import COHERE_NOTICE_VERSION, VOYAGE_NOTICE_VERSION
from services.reranker_service import RerankerService, reported_key_reranker
from services.workspace_service import WorkspaceService
from utils.exceptions import KeyKindNotAcceptedError, RerankerKeyNoticeRequiredError

from ._admin_helpers import make_context, make_user, make_workspace

pytestmark = pytest.mark.asyncio


@pytest.fixture
def deployment(monkeypatch):
    def _install(**overrides: Any) -> None:
        monkeypatch.setattr(
            "config.settings._settings",
            Settings(_env_file=None, embedding_provider="openai", **overrides),
        )

    _install()
    return _install


class _World:
    def __init__(self, db: AsyncSession, engine: Any, owner: User, ws_id: UUID) -> None:
        self.db, self.engine = db, engine
        self.owner_id = owner.user_id
        self.ws_id = ws_id
        self.user = {
            "user_id": owner.user_id,
            "email": owner.email,
            "current_workspace_id": ws_id,
        }

    async def create(self, provider: str, notice: str | None = None, **fields: Any) -> Any:
        return await create_external_key(
            ExternalKeyCreate(
                key_name=f"{provider.upper()}_API_KEY",
                provider=provider,
                value="not-a-real-key",
                acknowledged_notice_version=notice,
                **fields,
            ),
            user=self.user,
            db=self.db,
        )

    async def toggle(self, provider: str, enabled: bool, notice: str | None = None) -> Any:
        return await toggle_external_key(
            f"{provider.upper()}_API_KEY",
            ExternalKeyToggle(enabled=enabled, acknowledged_notice_version=notice),
            user=self.user,
            db=self.db,
        )

    async def replace(self, provider: str, notice: str | None = None) -> Any:
        return await update_external_key(
            f"{provider.upper()}_API_KEY",
            ExternalKeyUpdate(value="another-key", acknowledged_notice_version=notice),
            user=self.user,
            db=self.db,
        )

    async def store(self, provider: str, *, enabled: bool) -> None:
        """A row as an earlier release wrote it: no acknowledgement."""
        async with async_sessionmaker(self.engine, class_=AsyncSession)() as s:
            s.add(
                ExternalAPIKey(
                    key_name=f"{provider.upper()}_API_KEY",
                    provider=provider,
                    encrypted_value=encrypt_value("not-a-real-key"),
                    user_id=self.owner_id,
                    workspace_id=self.ws_id,
                    enabled=enabled,
                )
            )
            await s.commit()

    async def notices(self) -> list[tuple[Any, ...]]:
        async with async_sessionmaker(self.engine, class_=AsyncSession)() as s:
            rows = (
                await s.execute(
                    select(RerankerKeyNotice)
                    .where(RerankerKeyNotice.workspace_id == self.ws_id)
                    .order_by(RerankerKeyNotice.acknowledged_at)
                )
            ).scalars()
            return [(r.user_id, r.context_id, r.provider, r.notice_version) for r in rows]

    async def keys(self) -> list[tuple[str, bool]]:
        async with async_sessionmaker(self.engine, class_=AsyncSession)() as s:
            rows = await s.execute(
                select(ExternalAPIKey.provider, ExternalAPIKey.enabled)
                .where(ExternalAPIKey.workspace_id == self.ws_id)
                .order_by(ExternalAPIKey.provider)
            )
            return [tuple(row) for row in rows]


@pytest_asyncio.fixture
async def world(db_session: AsyncSession, async_engine: Any, deployment: Any):
    owner = make_user()
    db_session.add(owner)
    await db_session.flush()
    ws = make_workspace(owner_user_id=owner.user_id)
    db_session.add(ws)
    await db_session.commit()
    w = _World(db_session, async_engine, owner, ws.id)
    yield w
    async with async_sessionmaker(async_engine, class_=AsyncSession)() as s:
        await s.execute(delete(Workspace).where(Workspace.id == w.ws_id))
        await s.execute(delete(User).where(User.user_id == w.owner_id))
        await s.commit()


@pytest.mark.parametrize(
    ("notice", "reason"),
    [(None, "missing"), ("", "missing"), ("v0", "outdated"), (COHERE_NOTICE_VERSION, "outdated")],
)
@pytest.mark.parametrize("enabled", [True, False])
async def test_storing_without_the_current_notice_is_refused(
    world: _World, notice: str | None, reason: str, enabled: bool
) -> None:
    with pytest.raises(RerankerKeyNoticeRequiredError) as refused:
        await world.create("voyage", notice, enabled=enabled)
    assert (refused.value.error_code, refused.value.status_code) == ("BYOK-002", 422)
    assert refused.value.details == {
        "reason": reason,
        "provider": "voyage",
        "notice_version": VOYAGE_NOTICE_VERSION,
    }
    assert (await world.keys(), await world.notices()) == ([], [])


async def test_every_acknowledged_change_is_recorded(world: _World) -> None:
    row = (world.owner_id, None, "voyage", VOYAGE_NOTICE_VERSION)
    await world.create("voyage", VOYAGE_NOTICE_VERSION)
    assert await world.notices() == [row]
    await world.replace("voyage", VOYAGE_NOTICE_VERSION)
    await world.toggle("voyage", False)
    assert await world.notices() == [row] * 2
    await world.toggle("voyage", True, VOYAGE_NOTICE_VERSION)
    assert await world.notices() == [row] * 3
    assert await world.keys() == [("voyage", True)]


async def test_a_refused_change_records_nothing(world: _World) -> None:
    await world.create("voyage", VOYAGE_NOTICE_VERSION)
    with pytest.raises(HTTPException) as conflict:
        await world.create("cohere", COHERE_NOTICE_VERSION)
    assert conflict.value.status_code == 409
    await world.db.rollback()
    assert len(await world.notices()) == 1


async def test_a_key_stored_before_keeps_working_until_the_next_change(world: _World) -> None:
    await world.store("cohere", enabled=True)
    with pytest.raises(RerankerKeyNoticeRequiredError):
        await world.replace("cohere")
    await world.toggle("cohere", False)
    with pytest.raises(RerankerKeyNoticeRequiredError):
        await world.toggle("cohere", True)
    assert (await world.keys(), await world.notices()) == ([("cohere", False)], [])


async def test_the_record_of_a_scoped_key_names_its_context(world: _World) -> None:
    await world.store("voyage", enabled=False)
    context = make_context(workspace_id=world.ws_id, created_by=world.owner_id)
    world.db.add(context)
    await world.db.flush()
    context_id = context.id
    await world.db.execute(
        update(ExternalAPIKey)
        .where(ExternalAPIKey.workspace_id == world.ws_id)
        .values(context_id=context_id)
    )
    await world.db.commit()
    await world.toggle("voyage", True, VOYAGE_NOTICE_VERSION)
    assert await world.notices() == [(world.owner_id, context_id, "voyage", VOYAGE_NOTICE_VERSION)]


async def test_other_providers_need_no_notice(world: _World) -> None:
    await world.create("openai")
    await world.create("anthropic")
    assert await world.notices() == []


async def test_the_record_outlives_the_key_and_goes_with_the_workspace(world: _World) -> None:
    await world.create("voyage", VOYAGE_NOTICE_VERSION)
    await delete_external_key("VOYAGE_API_KEY", user=world.user, db=world.db)
    assert await world.keys() == []
    assert len(await world.notices()) == 1
    with patch("db.qdrant.list_memory_collections", new=AsyncMock(return_value=[])):
        await WorkspaceService(world.db).delete_workspace(world.ws_id, deleted_by=world.owner_id)
    assert await world.notices() == []


async def test_the_record_goes_with_the_account(world: _World) -> None:
    """A co-owner's record in a workspace that stays; the owner's own is kept."""
    from services.account_erasure_service import AccountErasureService

    other = make_user()
    world.db.add(other)
    await world.db.commit()
    other_id = other.user_id
    for user_id in (world.owner_id, other_id):
        world.db.add(
            RerankerKeyNotice(
                user_id=user_id,
                workspace_id=world.ws_id,
                provider="voyage",
                notice_version=VOYAGE_NOTICE_VERSION,
            )
        )
    await world.db.commit()
    service = AccountErasureService(world.db)
    target = await service._load_user_or_404(other_id)
    erased = await service._delete_postgres(target)
    assert erased.counts["reranker_key_notices"] == 1
    assert [row[0] for row in await world.notices()] == [world.owner_id]


async def test_reranker_only_takes_no_other_key(world: _World, deployment: Any) -> None:
    await world.store("openai", enabled=False)
    deployment(byok_key_kinds="reranker")
    for attempt in (
        world.create("anthropic"),
        world.replace("openai"),
        world.toggle("openai", True),
    ):
        with pytest.raises(KeyKindNotAcceptedError) as refused:
            await attempt
        assert refused.value.details["accepted_kinds"] == ["reranker"]
    assert await world.keys() == [("openai", False)]
    await world.create("cohere", COHERE_NOTICE_VERSION)
    # A key that is not used any more can still be switched off and removed.
    await world.toggle("openai", False)
    await delete_external_key("OPENAI_API_KEY", user=world.user, db=world.db)
    assert await world.keys() == [("cohere", True)]


async def test_a_switched_off_kind_is_not_used(world: _World, deployment: Any) -> None:
    await world.store("voyage", enabled=True)
    service = RerankerService(world.db)

    async def provider() -> str | None:
        active = await service.get_active_provider("u", None, str(world.ws_id))
        return active.provider_name if active else None

    assert await provider() == "voyage"
    deployment(byok_key_kinds="reranker")
    assert await provider() == "voyage"
    deployment(byok_key_kinds="llm,embedding")
    assert await provider() is None


async def test_the_list_says_what_can_be_stored(world: _World, deployment: Any) -> None:
    listed = await list_external_keys(user=world.user, db=world.db)
    assert listed.accepted_key_kinds == ["llm", "embedding", "reranker"]
    assert listed.reranker_notices == {
        "voyage": VOYAGE_NOTICE_VERSION,
        "cohere": COHERE_NOTICE_VERSION,
    }
    deployment(byok_key_kinds="reranker")
    assert (await list_external_keys(user=world.user, db=world.db)).accepted_key_kinds == [
        "reranker"
    ]


@pytest_asyncio.fixture
async def reranking_context(world: _World) -> ContextSearchConfig:
    context = make_context(workspace_id=world.ws_id, created_by=world.owner_id)
    world.db.add(context)
    await world.db.flush()
    config = ContextSearchConfig(
        context_id=context.id,
        use_rerank=True,
        reranker_provider="voyage",
        reranker_model="rerank-3-lite",
    )
    world.db.add(config)
    await world.db.commit()
    return config


async def test_the_search_config_names_the_external_reranker(
    world: _World, deployment: Any, reranking_context: ContextSearchConfig
) -> None:
    """The response agrees with what a recall of the context would call."""
    config = reranking_context
    context_id = config.context_id

    async def shown() -> tuple[str | None, str | None]:
        return await reported_key_reranker(world.db, context_id, config)

    async def set_plan(plan: str) -> None:
        await world.db.execute(
            update(Workspace).where(Workspace.id == world.ws_id).values(plan_name=plan)
        )
        await world.db.commit()

    assert await shown() == (None, None)
    await world.store("cohere", enabled=False)
    assert await shown() == (None, None)
    await world.toggle("cohere", True, COHERE_NOTICE_VERSION)
    # The key decides the provider, not the context's stored choice.
    assert await shown() == ("cohere", "cohere")
    active = await RerankerService(world.db).get_active_provider(
        "u", str(context_id), str(world.ws_id)
    )
    assert active is not None and active.provider_name == "cohere"

    config.use_rerank = False
    assert await shown() == (None, "cohere")
    config.use_rerank, config.reranker_provider = True, "self_hosted"
    assert await shown() == (None, "cohere")
    config.reranker_provider = "voyage"
    await world.db.commit()

    await set_plan("free")
    assert await shown() == (None, "cohere")
    await set_plan("basic")
    assert await shown() == ("cohere", "cohere")

    for overrides in (
        {"enable_reranking": False},
        {"byok_key_kinds": "llm,embedding"},
        {"enable_byok": False, "resolve_stored_byok_keys": False},
    ):
        deployment(**overrides)
        assert await shown() == (None, None)


async def test_a_recall_over_several_contexts_sends_only_when_each_one_does(
    world: _World,
    deployment: Any,
    reranking_context: ContextSearchConfig,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A key-based reranker is used for a list of contexts only when every one
    of them reranks with a key it can use, whatever the first one says."""
    first = reranking_context.context_id
    other_context = make_context(workspace_id=world.ws_id, created_by=world.owner_id)
    world.db.add(other_context)
    await world.db.flush()
    other = ContextSearchConfig(
        context_id=other_context.id,
        use_rerank=True,
        reranker_provider="cohere",
        reranker_model="rerank-multilingual-v3.0",
    )
    world.db.add(other)
    bare = make_context(workspace_id=world.ws_id, created_by=world.owner_id)
    world.db.add(bare)
    await world.db.commit()
    await world.store("voyage", enabled=True)
    service = RerankerService(world.db)
    sent = AsyncMock(return_value=[{"index": 0, "relevance_score": 0.9}])
    monkeypatch.setattr("services.reranker_service.VoyageReranker.rerank", sent)

    async def reranked(*context_ids: UUID) -> bool:
        sent.reset_mock()
        outcome: dict[str, Any] = {}
        candidates = [{"id": "m", "score": 0.5, "payload": {"summary": "text"}}]
        ids = [str(cid) for cid in context_ids]
        rows = await service.rerank(
            "q",
            candidates,
            "u",
            5,
            context_id=ids[0],
            workspace_id=str(world.ws_id),
            outcome=outcome,
            context_ids=ids,
        )
        assert outcome["scored"] is bool(sent.await_count)
        assert [row["id"] for row in rows] == ["m"]
        return outcome["scored"]

    # The stored provider name does not matter: the workspace's key serves both.
    assert await reranked(first, other.context_id)
    assert await reranked(other.context_id, first)
    # A context without stored settings does not have reranking on.
    assert not await reranked(first, bare.id)

    other.use_rerank = False
    await world.db.commit()
    assert not await reranked(first, other.context_id)
    assert await reranked(first)

    other.use_rerank, other.reranker_provider = True, "self_hosted"
    await world.db.commit()
    assert not await reranked(first, other.context_id)
    # The deployment's own reranker follows the first context.
    deployment(rerank_base_url="http://reranker.example.com:8002")
    local = await service.get_active_provider(
        "u",
        str(other.context_id),
        str(world.ws_id),
        context_ids=[str(other.context_id), str(first)],
    )
    assert local is not None and local.provider_name in ("self_hosted", "vllm")
    # A deployment without one reranks such a list with nothing.
    deployment()
    assert not await reranked(other.context_id, first)


async def test_a_key_scoped_to_one_context_does_not_serve_the_others(
    world: _World, reranking_context: ContextSearchConfig
) -> None:
    first = reranking_context.context_id
    other_context = make_context(workspace_id=world.ws_id, created_by=world.owner_id)
    world.db.add(other_context)
    await world.db.flush()
    world.db.add(
        ContextSearchConfig(
            context_id=other_context.id, use_rerank=True, reranker_provider="voyage"
        )
    )
    await world.db.commit()
    await world.store("voyage", enabled=True)
    await world.db.execute(
        update(ExternalAPIKey)
        .where(ExternalAPIKey.workspace_id == world.ws_id)
        .values(context_id=first)
    )
    await world.db.commit()
    service = RerankerService(world.db)

    async def provider(*context_ids: UUID) -> Any:
        ids = [str(cid) for cid in context_ids]
        return await service.get_active_provider("u", ids[0], str(world.ws_id), context_ids=ids)

    assert await provider(first) is not None
    assert await provider(first, other_context.id) is None
    # Another provider's key for the other context does not make it usable there.
    await world.store("cohere", enabled=True)
    assert (await provider(other_context.id)).provider_name == "cohere"
    assert await provider(first, other_context.id) is None


async def test_the_response_carries_the_provider_and_no_key(
    world: _World, reranking_context: ContextSearchConfig
) -> None:
    context_id = reranking_context.context_id
    world.db.add(
        WorkspaceMember(workspace_id=world.ws_id, user_id=world.owner_id, role=WorkspaceRole.OWNER)
    )
    await world.create("voyage", VOYAGE_NOTICE_VERSION)
    repo = ContextSearchConfigRepository(world.db)
    config = await repo.create_or_get(context_id)
    response = await build_search_config_response(
        repo, PermissionService(world.db), world.owner_id, context_id, config
    )
    assert response.external_reranker_provider == "voyage"
    assert response.reranker_key_provider == "voyage"
    assert "not-a-real-key" not in response.model_dump_json()


async def test_a_viewer_reads_the_provider_with_the_context(
    world: _World, reranking_context: ContextSearchConfig
) -> None:
    """The context itself carries it: a viewer cannot read the search config."""
    viewer = make_user()
    world.db.add(viewer)
    await world.db.flush()
    world.db.add(
        WorkspaceMember(workspace_id=world.ws_id, user_id=viewer.user_id, role=WorkspaceRole.VIEWER)
    )
    await world.db.commit()

    async def shown() -> str | None:
        response = await get_context(
            reranking_context.context_id,
            user={"user_id": viewer.user_id},
            service=ContextService(world.db),
            db=world.db,
        )
        assert "not-a-real-key" not in response.model_dump_json()
        return response.external_reranker_provider

    assert await shown() is None
    await world.create("voyage", VOYAGE_NOTICE_VERSION)
    assert await shown() == "voyage"
    await world.toggle("voyage", False)
    assert await shown() is None


async def test_a_failed_read_answers_null(reranking_context: ContextSearchConfig) -> None:
    db = MagicMock()
    db.execute = AsyncMock(side_effect=RuntimeError("down"))
    assert await reported_key_reranker(db, reranking_context.context_id, reranking_context) == (
        None,
        None,
    )
