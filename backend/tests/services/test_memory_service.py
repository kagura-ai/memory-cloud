"""Tests for MemoryService."""

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from models.schemas import (
    ForgetRequest,
    PatchMemoryRequest,
    RecallRequest,
    RememberRequest,
    UpdateMemoryRequest,
)
from services.memory_service import MemoryService
from services.reranker_service import RERANK_UNSCORED_KEY


class TestMemoryServiceInit:
    """Test MemoryService initialization."""

    def test_init(self):
        """Test MemoryService creates all sub-services."""
        mock_db = MagicMock()
        service = MemoryService(mock_db)
        assert service.db == mock_db
        assert service.memory_repo is not None
        assert service.embedding_service is not None
        assert service.search_service is not None


class TestRecall:
    """Test recall (search) operations."""

    @pytest.fixture
    def service(self):
        return MemoryService(MagicMock())

    @pytest.fixture
    def context_id(self):
        return uuid4()

    @pytest.fixture
    def workspace_id(self):
        return uuid4()

    @pytest.mark.asyncio
    async def test_recall_requires_context(self, service):
        """recall() requires current_workspace_id and current_context_id."""
        request = RecallRequest(query="test query", k=5)

        with pytest.raises(ValueError, match="requires current_workspace_id"):
            await service.recall(request=request, user_id="test_user")

    @pytest.mark.asyncio
    async def test_recall_basic(self, service, context_id, workspace_id):
        """Test basic recall with mocked search."""
        request = RecallRequest(query="test query", k=5)

        memory_id = str(uuid4())

        # Mock search results
        search_results = [
            {
                "id": memory_id,
                "score": 0.9,
                "hybrid_score": 0.9,
                "payload": {
                    "summary": "Test result",
                    "type": "code",
                    "created_at": datetime.utcnow().isoformat(),
                },
            }
        ]
        service.search_service.hybrid_search = AsyncMock(return_value=search_results)

        # Mock DB execute for PostgreSQL memory fetch
        mock_memory = MagicMock()
        mock_memory.id = memory_id
        mock_memory.summary = "Test result"
        mock_memory.content = "Test content"  # #2124: top results carry it
        mock_memory.context_summary = None
        mock_memory.type = "code"
        mock_memory.importance = 0.8
        mock_memory.scope = "working"
        mock_memory.created_at = datetime.utcnow()
        mock_memory.client = "test"
        mock_memory.tags = []
        mock_memory.context = None
        mock_memory.source_uri = None
        mock_memory.source_type = None
        mock_memory.source_ref = None

        mock_scalars = MagicMock()
        mock_scalars.all.return_value = [mock_memory]
        mock_result = MagicMock()
        mock_result.scalars.return_value = mock_scalars
        service.db.execute = AsyncMock(return_value=mock_result)
        service.db.commit = AsyncMock()

        service.memory_repo.update_access_stats = AsyncMock()

        response = await service.recall(
            request=request,
            user_id="test_user",
            current_context_id=context_id,
            current_workspace_id=workspace_id,
        )

        assert response.results is not None
        assert len(response.results) > 0

    @pytest.mark.asyncio
    async def test_recall_no_results(self, service, context_id, workspace_id):
        """Test recall with no results."""
        request = RecallRequest(query="nonexistent", k=5)

        mock_context = MagicMock(
            id=context_id, workspace_id=workspace_id, is_private=True, created_by="test_user"
        )
        service.context_service.get_context = AsyncMock(return_value=mock_context)

        service.search_service.hybrid_search = AsyncMock(return_value=[])

        response = await service.recall(
            request=request,
            user_id="test_user",
            current_context_id=context_id,
            current_workspace_id=workspace_id,
        )

        assert len(response.results) == 0


class TestRemember:
    """Test remember (store) operations."""

    @pytest.fixture
    def service(self):
        return MemoryService(MagicMock())

    @pytest.mark.asyncio
    async def test_remember_requires_context(self, service):
        """remember() requires current_context_id."""
        request = RememberRequest(
            summary="Test memory for search",
            content="Test content body",
            type="code",
        )

        with pytest.raises(ValueError, match="requires current_context_id"):
            await service.remember(
                request=request,
                user_id="test_user",
            )


class TestReference:
    """Test reference (get details) operations."""

    @pytest.fixture
    def service(self):
        return MemoryService(MagicMock())

    @pytest.mark.asyncio
    async def test_reference_not_found(self, service):
        """reference() with nonexistent memory raises NotFoundException."""
        from utils.exceptions import NotFoundException

        memory_id = uuid4()
        service.memory_repo.get = AsyncMock(return_value=None)

        with pytest.raises(NotFoundException):
            await service.reference(memory_id=memory_id, user_id="test_user")

    @pytest.mark.asyncio
    async def test_reference_soft_deleted_raises_not_found(self, service):
        """#1316: repo.get() excludes tombstones by default and reference()
        must NOT opt in — a forgotten memory is uniformly not found by
        direct-id fetch during the retention window."""
        from utils.exceptions import NotFoundException

        memory_id = uuid4()
        # The real repo filters deleted_at IS NULL by default → None.
        service.memory_repo.get = AsyncMock(return_value=None)

        with pytest.raises(NotFoundException):
            await service.reference(memory_id=memory_id, user_id="test_user")

        # Pins that reference() does not pass include_deleted=True.
        service.memory_repo.get.assert_awaited_once_with(memory_id)

    @pytest.mark.asyncio
    async def test_reference_found(self, service):
        """reference() returns full memory details."""
        memory_id = uuid4()
        mock_memory = MagicMock(
            id=memory_id,
            user_id="test_user",
            summary="Test",
            content="Test content",
            context_summary="Context",
            details={"key": "value"},
            type="code",
            importance=0.8,
            tags=["python"],
            context={"description": "test context"},
            scope="working",
            client="claude",
            created_at=datetime.utcnow(),
            updated_at=datetime.utcnow(),
            embedding_status="success",
            workspace_id=uuid4(),
            context_id=uuid4(),
            deleted_at=None,
            source_uri=None,
            source_type=None,
            source_ref=None,
        )
        service.memory_repo.get = AsyncMock(return_value=mock_memory)
        service.memory_repo.update_access_stats = AsyncMock()
        service.db.commit = AsyncMock()

        with (
            patch("services.permission_service.PermissionService") as mock_perm_cls,
            patch("repositories.neural_edge.NeuralEdgeRepository") as mock_edge_cls,
        ):
            mock_perm = MagicMock()
            mock_perm.can_access_memory = AsyncMock(return_value=True)
            mock_perm_cls.return_value = mock_perm

            # Issue #440: reference() now fetches declared_link refs after the
            # access check. With both edge lists empty, _fetch_declared_link_refs
            # short-circuits before touching db.execute.
            mock_edge_repo = MagicMock()
            mock_edge_repo.get_outgoing_edges = AsyncMock(return_value=[])
            mock_edge_repo.get_incoming_edges = AsyncMock(return_value=[])
            mock_edge_cls.return_value = mock_edge_repo

            response = await service.reference(memory_id=memory_id, user_id="test_user")

        assert response.memory_id == memory_id
        assert response.summary == "Test"
        assert response.scope == "working"
        assert response.outgoing_links == []
        assert response.outgoing_has_more is False
        assert response.incoming_links == []
        assert response.incoming_has_more is False

    @pytest.mark.asyncio
    async def test_reference_records_adoption_signal(self, service):
        """Issue #1046: reference() bumps the adoption signal (count_as_adoption=True),
        distinct from surfacing call sites (recall/explore) which leave it False."""
        memory_id = uuid4()
        mock_memory = MagicMock(
            id=memory_id,
            user_id="test_user",
            summary="Test",
            content="Test content",
            context_summary="Context",
            details={},
            type="code",
            importance=0.8,
            tags=[],
            context=None,
            scope="working",
            client="claude",
            created_at=datetime.utcnow(),
            updated_at=datetime.utcnow(),
            embedding_status="success",
            workspace_id=uuid4(),
            context_id=uuid4(),
            deleted_at=None,
            source_uri=None,
            source_type=None,
            source_ref=None,
        )
        service.memory_repo.get = AsyncMock(return_value=mock_memory)
        service.memory_repo.update_access_stats = AsyncMock()
        service.db.commit = AsyncMock()

        with (
            patch("services.permission_service.PermissionService") as mock_perm_cls,
            patch("repositories.neural_edge.NeuralEdgeRepository") as mock_edge_cls,
        ):
            mock_perm = MagicMock()
            mock_perm.can_access_memory = AsyncMock(return_value=True)
            mock_perm_cls.return_value = mock_perm

            mock_edge_repo = MagicMock()
            mock_edge_repo.get_outgoing_edges = AsyncMock(return_value=[])
            mock_edge_repo.get_incoming_edges = AsyncMock(return_value=[])
            mock_edge_cls.return_value = mock_edge_repo

            await service.reference(memory_id=memory_id, user_id="test_user")

        service.memory_repo.update_access_stats.assert_awaited_once_with(
            memory_id, client="api", count_as_adoption=True
        )

    @pytest.mark.asyncio
    async def test_reference_without_record_access_leaves_access_stats_alone(self, service):
        """#1685: a continuation page (record_access=False) is not another adoption.

        The access check still runs and the memory is still returned; only the
        access_count / reference_count / last_used_at bump and its commit are
        skipped.
        """
        memory_id = uuid4()
        mock_memory = MagicMock(
            id=memory_id,
            user_id="test_user",
            summary="Test",
            content="Test content",
            context_summary="Context",
            details={},
            type="code",
            importance=0.8,
            tags=[],
            context=None,
            scope="working",
            client="claude",
            created_at=datetime.utcnow(),
            updated_at=datetime.utcnow(),
            embedding_status="success",
            workspace_id=uuid4(),
            context_id=uuid4(),
            deleted_at=None,
            source_uri=None,
            source_type=None,
            source_ref=None,
        )
        service.memory_repo.get = AsyncMock(return_value=mock_memory)
        service.memory_repo.update_access_stats = AsyncMock()
        service.db.commit = AsyncMock()

        with (
            patch("services.permission_service.PermissionService") as mock_perm_cls,
            patch("repositories.neural_edge.NeuralEdgeRepository") as mock_edge_cls,
        ):
            mock_perm = MagicMock()
            mock_perm.can_access_memory = AsyncMock(return_value=True)
            mock_perm_cls.return_value = mock_perm

            mock_edge_repo = MagicMock()
            mock_edge_repo.get_outgoing_edges = AsyncMock(return_value=[])
            mock_edge_repo.get_incoming_edges = AsyncMock(return_value=[])
            mock_edge_cls.return_value = mock_edge_repo

            response = await service.reference(
                memory_id=memory_id, user_id="test_user", record_access=False
            )

        assert response.memory_id == memory_id
        mock_perm.can_access_memory.assert_awaited_once()
        service.memory_repo.update_access_stats.assert_not_awaited()
        service.db.commit.assert_not_awaited()


class TestRecordAdoption:
    """#2139: a continuation that is the session's first read bumps adoption once."""

    @staticmethod
    def _isolated(stats_db):
        cm = MagicMock()
        cm.__aenter__ = AsyncMock(return_value=stats_db)
        cm.__aexit__ = AsyncMock(return_value=False)
        return cm

    @pytest.mark.asyncio
    async def test_record_adoption_bumps_once_with_count_as_adoption(self):
        service = MemoryService(MagicMock())
        memory_id = uuid4()
        stats_db = MagicMock(commit=AsyncMock())
        repo = MagicMock(bulk_update_access_stats=AsyncMock(return_value={memory_id: object()}))
        with (
            patch.object(service, "_isolated_session", return_value=self._isolated(stats_db)),
            patch("services.memory_service.MemoryRepository", return_value=repo) as repo_cls,
        ):
            assert await service.record_adoption(memory_id) is True
        repo_cls.assert_called_once_with(stats_db)
        repo.bulk_update_access_stats.assert_awaited_once_with(
            [memory_id], "api", count_as_adoption=True
        )
        stats_db.commit.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_record_adoption_of_a_skipped_row_is_false(self):
        """A row another transaction holds is skipped (SKIP LOCKED): not landed."""
        service = MemoryService(MagicMock())
        stats_db = MagicMock(commit=AsyncMock())
        repo = MagicMock(bulk_update_access_stats=AsyncMock(return_value={}))
        with (
            patch.object(service, "_isolated_session", return_value=self._isolated(stats_db)),
            patch("services.memory_service.MemoryRepository", return_value=repo),
        ):
            assert await service.record_adoption(uuid4()) is False

    @pytest.mark.asyncio
    async def test_record_adoption_failure_is_logged_not_raised(self):
        service = MemoryService(MagicMock())
        stats_db = MagicMock(commit=AsyncMock())
        repo = MagicMock(
            bulk_update_access_stats=AsyncMock(side_effect=RuntimeError("postgresql://u:pw@h/db"))
        )
        with (
            patch.object(service, "_isolated_session", return_value=self._isolated(stats_db)),
            patch("services.memory_service.MemoryRepository", return_value=repo),
            patch("services.memory_service.logger") as log,
        ):
            assert await service.record_adoption(uuid4()) is False
        stats_db.commit.assert_not_awaited()
        log.warning.assert_called_once_with(
            "access_stats_update_failed", error_type="RuntimeError", memory_count=1
        )


class TestReferenceWithLinks:
    """Issue #440: reference() exposes outgoing/incoming declared_link refs."""

    @pytest.fixture
    def workspace_id(self):
        return uuid4()

    @pytest.fixture
    def context_id(self):
        return uuid4()

    @pytest.fixture
    def source_memory(self, workspace_id, context_id):
        return MagicMock(
            id=uuid4(),
            user_id="user-a",
            summary="Source",
            content="src content",
            context_summary=None,
            details=None,
            type="note",
            importance=0.5,
            tags=[],
            context=None,
            scope="working",
            client="api",
            created_at=datetime.utcnow(),
            updated_at=datetime.utcnow(),
            workspace_id=workspace_id,
            context_id=context_id,
            deleted_at=None,
            source_uri=None,
            source_type=None,
            source_ref=None,
        )

    @staticmethod
    def _linked_memory(workspace_id, context_id, summary="linked", deleted=False):
        return MagicMock(
            id=uuid4(),
            user_id="user-a",
            summary=summary,
            type="note",
            importance=0.6,
            workspace_id=workspace_id,
            context_id=context_id,
            deleted_at=datetime.utcnow() if deleted else None,
        )

    @staticmethod
    def _edge(src_id, dst_id, weight=1.0):
        return MagicMock(
            src_id=src_id,
            dst_id=dst_id,
            weight=weight,
            edge_type="declared_link",
            created_at=datetime.utcnow(),
        )

    def _make_service(self, source_memory):
        service = MemoryService(MagicMock())
        service.memory_repo.get = AsyncMock(return_value=source_memory)
        service.memory_repo.update_access_stats = AsyncMock()
        service.db.commit = AsyncMock()
        return service

    @staticmethod
    def _bulk_select_returning(linked_memories):
        """Build the AsyncMock used as ``service.db.execute`` for the
        bulk Memory re-scope query in ``_fetch_declared_link_refs``."""
        execute_result = MagicMock()
        scalars = MagicMock()
        scalars.all.return_value = linked_memories
        execute_result.scalars.return_value = scalars
        return AsyncMock(return_value=execute_result)

    @pytest.mark.asyncio
    async def test_returns_outgoing_declared_links(self, source_memory, workspace_id, context_id):
        service = self._make_service(source_memory)
        target_a = self._linked_memory(workspace_id, context_id, summary="A")
        target_b = self._linked_memory(workspace_id, context_id, summary="B")
        out_edges = [
            self._edge(source_memory.id, target_a.id, weight=0.9),
            self._edge(source_memory.id, target_b.id, weight=0.4),
        ]
        service.db.execute = self._bulk_select_returning([target_a, target_b])

        with (
            patch("services.permission_service.PermissionService") as mock_perm_cls,
            patch("repositories.neural_edge.NeuralEdgeRepository") as mock_edge_cls,
        ):
            mock_perm = MagicMock()
            mock_perm.can_access_memory = AsyncMock(return_value=True)
            mock_perm_cls.return_value = mock_perm

            mock_edge_repo = MagicMock()
            mock_edge_repo.get_outgoing_edges = AsyncMock(return_value=out_edges)
            mock_edge_repo.get_incoming_edges = AsyncMock(return_value=[])
            mock_edge_cls.return_value = mock_edge_repo

            response = await service.reference(memory_id=source_memory.id, user_id="user-a")

        assert len(response.outgoing_links) == 2
        summaries = {ref.summary for ref in response.outgoing_links}
        assert summaries == {"A", "B"}
        assert response.outgoing_has_more is False
        assert response.incoming_links == []
        assert response.incoming_has_more is False

    @pytest.mark.asyncio
    async def test_returns_incoming_declared_links(self, source_memory, workspace_id, context_id):
        service = self._make_service(source_memory)
        backlink = self._linked_memory(workspace_id, context_id, summary="Origin")
        in_edges = [self._edge(backlink.id, source_memory.id)]
        service.db.execute = self._bulk_select_returning([backlink])

        with (
            patch("services.permission_service.PermissionService") as mock_perm_cls,
            patch("repositories.neural_edge.NeuralEdgeRepository") as mock_edge_cls,
        ):
            mock_perm = MagicMock()
            mock_perm.can_access_memory = AsyncMock(return_value=True)
            mock_perm_cls.return_value = mock_perm

            mock_edge_repo = MagicMock()
            mock_edge_repo.get_outgoing_edges = AsyncMock(return_value=[])
            mock_edge_repo.get_incoming_edges = AsyncMock(return_value=in_edges)
            mock_edge_cls.return_value = mock_edge_repo

            response = await service.reference(memory_id=source_memory.id, user_id="user-a")

        assert response.outgoing_links == []
        assert len(response.incoming_links) == 1
        assert response.incoming_links[0].summary == "Origin"

    @pytest.mark.asyncio
    async def test_caps_at_50_and_sets_has_more(self, source_memory, workspace_id, context_id):
        """When >50 edges exist, response truncates to 50 and signals has_more."""
        service = self._make_service(source_memory)
        targets = [
            self._linked_memory(workspace_id, context_id, summary=f"T{i}") for i in range(51)
        ]
        # repository sees limit=51 and returns all 51; service should cap at 50.
        out_edges = [self._edge(source_memory.id, t.id) for t in targets]
        service.db.execute = self._bulk_select_returning(targets)

        with (
            patch("services.permission_service.PermissionService") as mock_perm_cls,
            patch("repositories.neural_edge.NeuralEdgeRepository") as mock_edge_cls,
        ):
            mock_perm = MagicMock()
            mock_perm.can_access_memory = AsyncMock(return_value=True)
            mock_perm_cls.return_value = mock_perm

            mock_edge_repo = MagicMock()
            mock_edge_repo.get_outgoing_edges = AsyncMock(return_value=out_edges)
            mock_edge_repo.get_incoming_edges = AsyncMock(return_value=[])
            mock_edge_cls.return_value = mock_edge_repo

            response = await service.reference(memory_id=source_memory.id, user_id="user-a")

            # Repo must have been called with limit=51 (cap+1) so service can
            # detect has_more without paginating.
            # Issue #741: declared-link filter pivoted from edge_types=[...] to
            # origin='declared'.
            from models.memory import EDGE_ORIGIN_DECLARED

            kwargs = mock_edge_repo.get_outgoing_edges.await_args.kwargs
            assert kwargs["limit"] == 51
            assert kwargs.get("origin") == EDGE_ORIGIN_DECLARED

        assert len(response.outgoing_links) == 50
        assert response.outgoing_has_more is True

    @pytest.mark.asyncio
    async def test_drops_soft_deleted_target(self, source_memory, workspace_id, context_id):
        """Soft-deleted linked memory is dropped silently (defense-in-depth)."""
        service = self._make_service(source_memory)
        live = self._linked_memory(workspace_id, context_id, summary="Live")
        dead = self._linked_memory(workspace_id, context_id, summary="Dead", deleted=True)
        out_edges = [
            self._edge(source_memory.id, live.id),
            self._edge(source_memory.id, dead.id),
        ]
        # Bulk re-scope SQL filters `deleted_at IS NULL`, so only `live` is
        # returned by the query — the test simulates that behavior directly.
        service.db.execute = self._bulk_select_returning([live])

        with (
            patch("services.permission_service.PermissionService") as mock_perm_cls,
            patch("repositories.neural_edge.NeuralEdgeRepository") as mock_edge_cls,
        ):
            mock_perm = MagicMock()
            mock_perm.can_access_memory = AsyncMock(return_value=True)
            mock_perm_cls.return_value = mock_perm

            mock_edge_repo = MagicMock()
            mock_edge_repo.get_outgoing_edges = AsyncMock(return_value=out_edges)
            mock_edge_repo.get_incoming_edges = AsyncMock(return_value=[])
            mock_edge_cls.return_value = mock_edge_repo

            response = await service.reference(memory_id=source_memory.id, user_id="user-a")

        assert len(response.outgoing_links) == 1
        assert response.outgoing_links[0].summary == "Live"

    @pytest.mark.asyncio
    async def test_passes_declared_link_filter_to_repo(
        self, source_memory, workspace_id, context_id
    ):
        """Edge fetch is restricted to user-asserted (origin='declared') edges.

        Issue #741: discriminator pivoted from edge_type='declared_link' to
        origin='declared'. The consumer in ``_fetch_declared_link_refs`` now
        passes ``origin=EDGE_ORIGIN_DECLARED`` instead of
        ``edge_types=['declared_link']``.
        """
        from models.memory import EDGE_ORIGIN_DECLARED

        service = self._make_service(source_memory)
        service.db.execute = self._bulk_select_returning([])

        with (
            patch("services.permission_service.PermissionService") as mock_perm_cls,
            patch("repositories.neural_edge.NeuralEdgeRepository") as mock_edge_cls,
        ):
            mock_perm = MagicMock()
            mock_perm.can_access_memory = AsyncMock(return_value=True)
            mock_perm_cls.return_value = mock_perm

            mock_edge_repo = MagicMock()
            mock_edge_repo.get_outgoing_edges = AsyncMock(return_value=[])
            mock_edge_repo.get_incoming_edges = AsyncMock(return_value=[])
            mock_edge_cls.return_value = mock_edge_repo

            await service.reference(memory_id=source_memory.id, user_id="user-a")

        out_kwargs = mock_edge_repo.get_outgoing_edges.await_args.kwargs
        in_kwargs = mock_edge_repo.get_incoming_edges.await_args.kwargs
        assert out_kwargs.get("origin") == EDGE_ORIGIN_DECLARED
        assert in_kwargs.get("origin") == EDGE_ORIGIN_DECLARED
        # Both edge fetches are scoped to the source memory's workspace+context.
        assert out_kwargs["workspace_id"] == str(workspace_id)
        assert out_kwargs["context_id"] == str(context_id)
        assert in_kwargs["workspace_id"] == str(workspace_id)
        assert in_kwargs["context_id"] == str(context_id)


class TestRememberRequest:
    """Test RememberRequest schema validation for #213/#215 fields."""

    def test_source_uri_accepted(self):
        """source_uri and source_type are accepted as optional fields."""
        req = RememberRequest(
            summary="Test memory for search quality",
            content="Test content",
            type="note",
            source_uri="vault://my-vault/note.md",
            source_type="vault",
        )
        assert req.source_uri == "vault://my-vault/note.md"
        assert req.source_type == "vault"

    def test_source_fields_optional(self):
        """source_uri/source_type default to None."""
        req = RememberRequest(
            summary="Test memory for search quality",
            content="Test content",
            type="note",
        )
        assert req.source_uri is None
        assert req.source_type is None

    def test_invalid_source_type_rejected(self):
        """Invalid source_type is rejected by Literal validation."""
        with pytest.raises(ValueError):
            RememberRequest(
                summary="Test memory for search quality",
                content="Test content",
                type="note",
                source_type="invalid_type",
            )

    def test_linked_fields_accepted(self):
        """linked_memory_ids and linked_source_uris are accepted."""
        target_id = uuid4()
        req = RememberRequest(
            summary="Test memory for search quality",
            content="Test content",
            type="note",
            linked_memory_ids=[target_id],
            linked_source_uris=["vault://my-vault/other.md"],
        )
        assert req.linked_memory_ids == [target_id]
        assert req.linked_source_uris == ["vault://my-vault/other.md"]


class TestDeclaredLinks:
    """Test _create_declared_links logic (#215)."""

    @pytest.fixture
    def service(self):
        return MemoryService(MagicMock())

    @pytest.mark.asyncio
    async def test_skips_when_no_links(self, service):
        """No-op when neither linked_memory_ids nor linked_source_uris provided."""
        request = RememberRequest(
            summary="Test memory for search quality",
            content="Test content",
            type="note",
        )
        # Should return immediately without touching DB
        await service._create_declared_links(
            memory_id=uuid4(),
            request=request,
            user_id="test_user",
            workspace_id=str(uuid4()),
            context_id=str(uuid4()),
        )
        service.db.execute.assert_not_called()

    @pytest.mark.asyncio
    async def test_skips_without_isolation(self, service):
        """Skips when workspace_id or context_id is None."""
        request = RememberRequest(
            summary="Test memory for search quality",
            content="Test content",
            type="note",
            linked_memory_ids=[uuid4()],
        )
        await service._create_declared_links(
            memory_id=uuid4(),
            request=request,
            user_id="test_user",
            workspace_id=None,
            context_id=None,
        )
        service.db.execute.assert_not_called()

    @pytest.mark.asyncio
    async def test_self_link_filtered(self, service):
        """Self-links are filtered out before DB query."""
        memory_id = uuid4()
        request = RememberRequest(
            summary="Test memory for search quality",
            content="Test content",
            type="note",
            linked_memory_ids=[memory_id],  # self-link
        )
        # Mock the validation query to return empty (self-link filtered before query)
        mock_result = MagicMock()
        mock_result.__iter__ = MagicMock(return_value=iter([]))
        service.db.execute = AsyncMock(return_value=mock_result)

        await service._create_declared_links(
            memory_id=memory_id,
            request=request,
            user_id="test_user",
            workspace_id=str(uuid4()),
            context_id=str(uuid4()),
        )
        # The empty requested_ids list means no DB query at all
        service.db.execute.assert_not_called()

    @pytest.mark.asyncio
    async def test_supersedes_emits_declared_supersedes_telemetry(self, service):
        """#1403: creating a declared supersedes edge emits a dedicated
        declared_supersedes_created event so adoption of the dominant stale-
        suppression lever is visible in telemetry (not buried in the generic
        declared_links_created count)."""
        memory_id = uuid4()
        target_id = uuid4()
        request = RememberRequest(
            summary="Updated version of a previously stored fact",
            content="fresh content",
            type="note",
            supersedes=target_id,
        )
        # The target-existence validation query returns the predecessor row.
        mock_result = MagicMock()
        mock_result.scalar_one_or_none = MagicMock(return_value=target_id)
        service.db.execute = AsyncMock(return_value=mock_result)
        service.db.commit = AsyncMock()

        mock_repo = MagicMock()
        mock_repo.create_or_update_edge = AsyncMock()

        with (
            patch(
                "repositories.neural_edge.NeuralEdgeRepository",
                return_value=mock_repo,
            ),
            patch("services.memory_service.logger") as mock_logger,
        ):
            await service._create_declared_links(
                memory_id=memory_id,
                request=request,
                user_id="test_user",
                workspace_id=str(uuid4()),
                context_id=str(uuid4()),
            )

        # The supersedes edge was created…
        mock_repo.create_or_update_edge.assert_awaited_once()
        # …and its adoption telemetry fired, naming the superseded predecessor.
        events = {c.args[0]: c.kwargs for c in mock_logger.info.call_args_list if c.args}
        assert "declared_supersedes_created" in events
        assert events["declared_supersedes_created"]["superseded_memory_id"] == str(target_id)
        assert events["declared_supersedes_created"]["memory_id"] == str(memory_id)

    @pytest.mark.asyncio
    async def test_supersedes_missing_target_emits_no_telemetry(self, service):
        """#1403: when the supersedes target does not exist (validation query
        returns None), no edge is created and the declared_supersedes_created
        adoption event must NOT fire — it counts only real supersessions."""
        request = RememberRequest(
            summary="Update pointing at a non-existent predecessor",
            content="fresh content",
            type="note",
            supersedes=uuid4(),
        )
        # Target-existence validation returns None (predecessor absent).
        mock_result = MagicMock()
        mock_result.scalar_one_or_none = MagicMock(return_value=None)
        service.db.execute = AsyncMock(return_value=mock_result)
        service.db.commit = AsyncMock()

        mock_repo = MagicMock()
        mock_repo.create_or_update_edge = AsyncMock()

        with (
            patch(
                "repositories.neural_edge.NeuralEdgeRepository",
                return_value=mock_repo,
            ),
            patch("services.memory_service.logger") as mock_logger,
        ):
            await service._create_declared_links(
                memory_id=uuid4(),
                request=request,
                user_id="test_user",
                workspace_id=str(uuid4()),
                context_id=str(uuid4()),
            )

        mock_repo.create_or_update_edge.assert_not_awaited()
        emitted = [c.args[0] for c in mock_logger.info.call_args_list if c.args]
        assert "declared_supersedes_created" not in emitted


class TestSupersedeCandidateExposure:
    """#1403 option B: read-time exposure of the stored supersede candidate
    (server-only column) on recall()/reference(), with the self-healing liveness
    guard and the (workspace, context) scoping."""

    WS = uuid4()
    CTX = uuid4()

    @pytest.fixture
    def service(self):
        return MemoryService(MagicMock())

    @classmethod
    def _mem(cls, candidate, *, workspace_id=None, context_id=None):
        m = MagicMock()
        m.id = uuid4()
        m.supersede_candidate = candidate
        m.workspace_id = workspace_id or cls.WS
        m.context_id = context_id or cls.CTX
        # #2059: the source's own text is half of what a verdict is about.
        m.summary = "the newer fact"
        m.content = "the newer content"
        return m

    @staticmethod
    def _candidate(target_id, similarity=0.93, detected_at="2026-07-20T00:00:00Z"):
        return {
            "memory_id": str(target_id),
            "similarity": similarity,
            "detected_at": detected_at,
        }

    @classmethod
    def _target_row(
        cls,
        target_id,
        summary="the older fact",
        *,
        workspace_id=None,
        context_id=None,
        content_head="the older content",
    ):
        return SimpleNamespace(
            id=target_id,
            summary=summary,
            workspace_id=workspace_id or cls.WS,
            context_id=context_id or cls.CTX,
            content_head=content_head,
        )

    def _mock_rows(self, service, rows):
        result = MagicMock()
        result.all = MagicMock(return_value=rows)
        service.db.execute = AsyncMock(return_value=result)

    @pytest.mark.asyncio
    async def test_resolve_enriches_live_candidate(self, service):
        """A stored candidate whose target is live and same-context is returned as
        a SupersedeCandidate enriched with the target's summary."""
        target_id = uuid4()
        source = self._mem(self._candidate(target_id, similarity=0.91))
        self._mock_rows(service, [self._target_row(target_id)])

        resolved = await service._resolve_supersede_candidates(
            {str(source.id): source}, user_id="u1", operation="recall"
        )

        assert source.id in resolved
        cand = resolved[source.id]
        assert cand.memory_id == target_id
        assert cand.summary == "the older fact"
        assert cand.similarity == 0.91
        assert cand.detected_at is not None

    @staticmethod
    def _verification(verdict, confidence, *, old_fingerprint=None):
        from services.supersede_verify import pair_fingerprint, text_fingerprint

        if old_fingerprint is None:  # matches _target_row's defaults
            old_fingerprint = text_fingerprint("the older fact", "the older content")
        # Both sides as _target_row and _mem default them (#2059).
        fingerprint = pair_fingerprint(
            SimpleNamespace(summary="the older fact", content="the older content"),
            SimpleNamespace(summary="the newer fact", content="the newer content"),
        )
        return {
            "verdict": verdict,
            "confidence": confidence,
            "verified": False,
            "at": "2026-10-01T12:00:00Z",
            "fingerprint": fingerprint,
            "old_fingerprint": old_fingerprint,
        }

    @pytest.mark.asyncio
    async def test_resolve_skips_parallel_verdict(self, service):
        """#2016: a candidate the judge called a parallel fact stays in the
        column (no re-judge) but is never surfaced."""
        target_id = uuid4()
        cand = self._candidate(target_id)
        cand["verification"] = self._verification("parallel", 0.9)
        source = self._mem(cand)
        self._mock_rows(service, [self._target_row(target_id)])

        resolved = await service._resolve_supersede_candidates(
            {str(source.id): source}, user_id="u1", operation="recall"
        )

        assert resolved == {}

    @pytest.mark.asyncio
    async def test_resolve_surfaces_verified_flag_against_the_current_floor(
        self, service, monkeypatch
    ):
        """#2016: ``verified=True`` only for a supersedes verdict at or above the
        CURRENT floor (env); unclear or below the floor leaves it None — the
        stored audit boolean does not count."""
        monkeypatch.setenv("SUPERSEDE_VERIFY_MIN_CONFIDENCE", "0.9")
        confirmed, unclear, low = uuid4(), uuid4(), uuid4()
        c1 = self._candidate(confirmed)
        c1["verification"] = {**self._verification("supersedes", 0.95), "verified": True}
        c2 = self._candidate(unclear)
        c2["verification"] = self._verification("unclear", 0.99)
        c3 = self._candidate(low)
        c3["verification"] = {**self._verification("supersedes", 0.8), "verified": True}
        s1, s2, s3 = self._mem(c1), self._mem(c2), self._mem(c3)
        self._mock_rows(
            service,
            [self._target_row(confirmed), self._target_row(unclear), self._target_row(low)],
        )

        resolved = await service._resolve_supersede_candidates(
            {str(s1.id): s1, str(s2.id): s2, str(s3.id): s3}, user_id="u1", operation="recall"
        )

        assert resolved[s1.id].verified is True
        assert resolved[s2.id].verified is None
        assert resolved[s3.id].verified is None

    @pytest.mark.asyncio
    async def test_resolve_sets_a_verdict_aside_when_the_old_text_changed(self, service):
        """#2016: the judge saw the old text as it was; once the old memory's
        summary or content head differs from that, a parallel verdict no
        longer hides the pair and a supersedes verdict no longer verifies it."""
        parallel_t, verified_t = uuid4(), uuid4()
        c1 = self._candidate(parallel_t)
        c1["verification"] = self._verification("parallel", 0.9)
        c2 = self._candidate(verified_t)
        c2["verification"] = self._verification("supersedes", 0.99)
        s1, s2 = self._mem(c1), self._mem(c2)
        rows = [
            self._target_row(parallel_t, content_head="edited since the verdict"),
            self._target_row(verified_t, summary="the older fact, reworded"),
        ]
        self._mock_rows(service, rows)

        resolved = await service._resolve_supersede_candidates(
            {str(s1.id): s1, str(s2.id): s2}, user_id="u1", operation="recall"
        )

        assert resolved[s1.id].verified is None  # surfaced again, unverified
        assert resolved[s2.id].verified is None

    @pytest.mark.asyncio
    async def test_resolve_sets_a_verdict_aside_when_the_source_text_changed(self, service):
        """#2059: a verdict about the NEW memory's earlier text (an edit landed
        during the judge call, or moved the memory away from every neighbour)
        neither verifies nor hides the pair: it surfaces unverified."""
        parallel_t, verified_t = uuid4(), uuid4()
        c1 = self._candidate(parallel_t)
        c1["verification"] = self._verification("parallel", 0.9)
        c2 = self._candidate(verified_t)
        c2["verification"] = {**self._verification("supersedes", 0.99), "verified": True}
        s1, s2 = self._mem(c1), self._mem(c2)
        s1.content = "the newer content, rewritten"
        s2.summary = "the newer fact, about something else now"
        self._mock_rows(service, [self._target_row(parallel_t), self._target_row(verified_t)])

        resolved = await service._resolve_supersede_candidates(
            {str(s1.id): s1, str(s2.id): s2}, user_id="u1", operation="recall"
        )

        assert resolved[s1.id].verified is None  # surfaced, unverified
        assert resolved[s2.id].verified is None  # no verified:true for the edited text

    @pytest.mark.asyncio
    async def test_resolve_does_not_verify_a_verdict_without_a_pair_fingerprint(self, service):
        """A stored verdict that predates the pair check (no ``fingerprint``)
        cannot be shown to still describe the source: it surfaces unverified."""
        target_id = uuid4()
        cand = self._candidate(target_id)
        verification = self._verification("supersedes", 0.99)
        del verification["fingerprint"]
        cand["verification"] = verification
        source = self._mem(cand)
        self._mock_rows(service, [self._target_row(target_id)])

        resolved = await service._resolve_supersede_candidates(
            {str(source.id): source}, user_id="u1", operation="recall"
        )

        assert resolved[source.id].verified is None

    @pytest.mark.asyncio
    async def test_resolve_drops_dead_target(self, service):
        """Self-healing: a candidate pointing at a deleted/missing memory (not in
        the live set) is dropped — the suggestion silently stops surfacing."""
        target_id = uuid4()
        source = self._mem(self._candidate(target_id))
        self._mock_rows(service, [])  # target not live

        resolved = await service._resolve_supersede_candidates(
            {str(source.id): source}, user_id="u1", operation="recall"
        )

        assert resolved == {}

    @pytest.mark.asyncio
    async def test_resolve_drops_cross_context_target(self, service):
        """Security: even a live target is dropped when it is in a DIFFERENT
        (workspace, context) than the source — the enrichment must never surface a
        memory's summary across a context the caller isn't already reading."""
        target_id = uuid4()
        source = self._mem(self._candidate(target_id))
        # Same workspace, different context → refused.
        self._mock_rows(service, [self._target_row(target_id, context_id=uuid4())])

        resolved = await service._resolve_supersede_candidates(
            {str(source.id): source}, user_id="u1", operation="recall"
        )

        assert resolved == {}

    @pytest.mark.asyncio
    async def test_resolve_no_candidates_runs_no_query(self, service):
        """When no memory in the page carries a candidate, no liveness query runs
        (the read path stays free)."""
        plain = self._mem(None)
        service.db.execute = AsyncMock()

        resolved = await service._resolve_supersede_candidates(
            {str(plain.id): plain}, user_id="u1", operation="recall"
        )

        assert resolved == {}
        service.db.execute.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_resolve_ignores_malformed_candidate(self, service):
        """A stored candidate missing similarity or memory_id is ignored (old /
        malformed values must not blow up recall)."""
        source = self._mem({"memory_id": str(uuid4())})  # no similarity
        service.db.execute = AsyncMock()

        resolved = await service._resolve_supersede_candidates(
            {str(source.id): source}, user_id="u1", operation="recall"
        )

        assert resolved == {}
        service.db.execute.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_resolve_drops_candidate_with_bad_detected_at(self, service):
        """Per-item fail-open: a non-ISO detected_at raises inside SupersedeCandidate
        coercion and drops ONLY that suggestion, never blanking the whole call."""
        target_id = uuid4()
        source = self._mem(self._candidate(target_id, detected_at="not-a-real-date"))
        self._mock_rows(service, [self._target_row(target_id)])

        resolved = await service._resolve_supersede_candidates(
            {str(source.id): source}, user_id="u1", operation="recall"
        )

        assert resolved == {}

    @pytest.mark.asyncio
    async def test_resolve_fails_open_on_db_error(self, service):
        """Fail-open: a query error returns {} rather than blanking recall."""
        target_id = uuid4()
        source = self._mem(self._candidate(target_id))
        service.db.execute = AsyncMock(side_effect=RuntimeError("boom"))

        resolved = await service._resolve_supersede_candidates(
            {str(source.id): source}, user_id="u1", operation="recall"
        )

        assert resolved == {}


class TestTagCooccurrenceSeeding:
    """Unit tests for _create_tag_cooccurrence_seed_edges (Issue #223).

    Mock-based: the function lives at module scope in memory_service.py. We
    pass a fake AsyncSession + Memory and assert which paths short-circuit vs
    invoke create_edge_if_absent.
    """

    @pytest.fixture
    def base_memory(self):
        """A memory with two tags, in a fully-isolated (ws, ctx) scope."""
        from models.memory import Memory

        m = Memory(
            id=uuid4(),
            user_id="user-1",
            workspace_id=uuid4(),
            context_id=uuid4(),
            summary="seed summary",
            content="seed content",
            type="note",
            tags=["python", "backend", "memory-cloud"],
            scope="working",
            client="test",
        )
        return m

    @pytest.fixture
    def cfg(self):
        from neural.config import NeuralMemoryConfig

        return NeuralMemoryConfig()  # defaults: enabled=True, min_shared=2, etc.

    def _async_session_with(
        self,
        *,
        hub_tags: list[str] | None,
        candidates: list,
        table_exists: bool = True,
    ):
        """Build a MagicMock AsyncSession.

        Three execute() calls happen in the happy path, in order:
        1. ``SELECT to_regclass('hub_tag_cache')`` (pre-migration guard)
        2. ``SELECT hub_tags FROM hub_tag_cache WHERE ...`` (hub-tag fetch)
        3. ``SELECT id, ... FROM memories WHERE ...`` (candidate query)

        ``table_exists=False`` simulates the pre-migration window where the
        ``hub_tag_cache`` table does not yet exist; the function should
        return immediately after the first execute().
        """
        session = MagicMock()
        # to_regclass result: .scalar() returns 'hub_tag_cache' or None
        table_result = MagicMock()
        table_result.scalar = MagicMock(return_value="hub_tag_cache" if table_exists else None)
        # hub-tag row: scalar_one_or_none() returns the hub_tags list (or None).
        hub_result = MagicMock()
        hub_result.scalar_one_or_none = MagicMock(return_value=hub_tags)
        # candidate query: .all() returns the rows
        cand_result = MagicMock()
        cand_result.all = MagicMock(return_value=candidates)
        if table_exists:
            session.execute = AsyncMock(side_effect=[table_result, hub_result, cand_result])
        else:
            session.execute = AsyncMock(side_effect=[table_result])
        session.commit = AsyncMock()
        session.rollback = AsyncMock()
        # SAVEPOINT context manager
        savepoint = MagicMock()
        savepoint.__aenter__ = AsyncMock(return_value=None)
        savepoint.__aexit__ = AsyncMock(return_value=None)
        session.begin_nested = MagicMock(return_value=savepoint)
        return session

    @pytest.mark.asyncio
    async def test_disabled_config_is_noop(self, base_memory, cfg):
        from services import memory_service as ms

        cfg.tag_cooccurrence_enabled = False
        session = MagicMock()
        session.execute = AsyncMock()
        with patch(
            "neural.config.NeuralMemoryConfig.from_db",
            new=AsyncMock(return_value=cfg),
        ):
            await ms._create_tag_cooccurrence_seed_edges(session, base_memory)
        session.execute.assert_not_called()

    @pytest.mark.asyncio
    async def test_no_tags_is_noop(self, base_memory, cfg):
        from services import memory_service as ms

        base_memory.tags = []
        session = MagicMock()
        session.execute = AsyncMock()
        with patch(
            "neural.config.NeuralMemoryConfig.from_db",
            new=AsyncMock(return_value=cfg),
        ):
            await ms._create_tag_cooccurrence_seed_edges(session, base_memory)
        session.execute.assert_not_called()

    @pytest.mark.asyncio
    async def test_missing_context_is_noop(self, base_memory, cfg):
        """A row without a context cannot be placed, so seeding is skipped.
        (workspace_id is NOT NULL since e95 / #1951, so that half of the old
        guard is gone.)"""
        from services import memory_service as ms

        base_memory.context_id = None
        session = MagicMock()
        session.execute = AsyncMock()
        with patch(
            "neural.config.NeuralMemoryConfig.from_db",
            new=AsyncMock(return_value=cfg),
        ):
            await ms._create_tag_cooccurrence_seed_edges(session, base_memory)
        session.execute.assert_not_called()

    @pytest.mark.asyncio
    async def test_pre_migration_skips_when_table_missing(self, base_memory, cfg):
        """Copilot loop 1: if hub_tag_cache table does not exist (pre-migration
        deploy window), the function returns silently after the to_regclass
        check — no idempotency call, no hub fetch, no candidate query."""
        from services import memory_service as ms

        edge_repo_cls = MagicMock()
        repo_inst = MagicMock()
        repo_inst.get_outgoing_edges = AsyncMock(return_value=[])
        edge_repo_cls.return_value = repo_inst

        session = self._async_session_with(hub_tags=None, candidates=[], table_exists=False)
        with (
            patch(
                "neural.config.NeuralMemoryConfig.from_db",
                new=AsyncMock(return_value=cfg),
            ),
            patch("repositories.neural_edge.NeuralEdgeRepository", new=edge_repo_cls),
        ):
            await ms._create_tag_cooccurrence_seed_edges(session, base_memory)

        # Only one execute: the to_regclass check. No edge_repo, no hub fetch,
        # no candidate query.
        assert session.execute.await_count == 1
        repo_inst.get_outgoing_edges.assert_not_called()

    @pytest.mark.asyncio
    async def test_idempotency_guard_skips_when_seeded(self, base_memory, cfg):
        """If tag_cooccurrence edges already exist for this memory, skip the
        SQL candidate query entirely. Issue #741: edge_type='tag_cooccurrence'
        merged into 'neural_association'; the discriminator moved to
        ``edge_metadata['source']`` on hebbian-origin rows. Pure-semantic
        edges (origin='semantic', no source metadata) must NOT trigger this skip."""
        from services import memory_service as ms

        # Build a fake hebbian edge that carries the tag_cooccurrence stamp.
        seeded_edge = MagicMock()
        seeded_edge.edge_metadata = {"source": "tag_cooccurrence"}

        edge_repo_cls = MagicMock()
        repo_inst = MagicMock()
        repo_inst.get_outgoing_edges = AsyncMock(return_value=[seeded_edge])
        edge_repo_cls.return_value = repo_inst

        # to_regclass returns table; idempotency then short-circuits
        session = self._async_session_with(hub_tags=None, candidates=[])
        with (
            patch(
                "neural.config.NeuralMemoryConfig.from_db",
                new=AsyncMock(return_value=cfg),
            ),
            patch("repositories.neural_edge.NeuralEdgeRepository", new=edge_repo_cls),
        ):
            await ms._create_tag_cooccurrence_seed_edges(session, base_memory)

        # to_regclass ran (1 execute), then idempotency fired
        assert session.execute.await_count == 1
        repo_inst.get_outgoing_edges.assert_awaited_once()
        # Post-#741: filter pivots from edge_types=[...] to origin='hebbian',
        # then Python-side scan of edge_metadata['source'].
        from models.memory import EDGE_ORIGIN_HEBBIAN

        call_kwargs = repo_inst.get_outgoing_edges.call_args.kwargs
        assert call_kwargs.get("origin") == EDGE_ORIGIN_HEBBIAN
        assert "edge_types" not in call_kwargs or call_kwargs["edge_types"] is None

    @pytest.mark.asyncio
    async def test_all_tags_are_hub_skips_query(self, base_memory, cfg):
        """When every tag on the new memory is in the hub-set for this
        (workspace, context), there are no non-hub tags left to correlate on
        and we short-circuit before issuing the candidate query."""
        from services import memory_service as ms

        edge_repo_cls = MagicMock()
        repo_inst = MagicMock()
        repo_inst.get_outgoing_edges = AsyncMock(return_value=[])
        edge_repo_cls.return_value = repo_inst

        # Every tag on the memory is in the hub set
        session = self._async_session_with(hub_tags=list(base_memory.tags), candidates=[])
        with (
            patch(
                "neural.config.NeuralMemoryConfig.from_db",
                new=AsyncMock(return_value=cfg),
            ),
            patch("repositories.neural_edge.NeuralEdgeRepository", new=edge_repo_cls),
        ):
            await ms._create_tag_cooccurrence_seed_edges(session, base_memory)

        # Two executes: to_regclass + hub-tag SELECT. Candidate query never fired.
        assert session.execute.await_count == 2

    @pytest.mark.asyncio
    async def test_creates_edges_with_correct_weight_and_confidence(self, base_memory, cfg):
        """Two candidates with shared=2 and shared=3 produce edges with the
        spec'd weight (0.25, 0.35) and confidence (0.50, 0.75)."""
        from services import memory_service as ms

        cand_a_id = uuid4()
        cand_b_id = uuid4()
        candidates = [
            MagicMock(id=cand_b_id, shared_count=3),  # higher shared first (ORDER BY DESC)
            MagicMock(id=cand_a_id, shared_count=2),
        ]
        session = self._async_session_with(hub_tags=None, candidates=candidates)

        repo_inst = MagicMock()
        repo_inst.get_outgoing_edges = AsyncMock(return_value=[])
        repo_inst.create_edge_if_absent = AsyncMock(side_effect=[MagicMock(), MagicMock()])

        with (
            patch(
                "neural.config.NeuralMemoryConfig.from_db",
                new=AsyncMock(return_value=cfg),
            ),
            patch(
                "repositories.neural_edge.NeuralEdgeRepository",
                new=MagicMock(return_value=repo_inst),
            ),
        ):
            await ms._create_tag_cooccurrence_seed_edges(session, base_memory)

        assert repo_inst.create_edge_if_absent.await_count == 2
        # First call: shared=3 → weight=0.35, confidence=0.75
        # Issue #741: edge_type='tag_cooccurrence' merged into
        # 'neural_association'; the discriminator moved to
        # edge_metadata['source'].
        from models.memory import EDGE_TYPE_NEURAL_ASSOCIATION

        first = repo_inst.create_edge_if_absent.call_args_list[0].kwargs
        assert first["edge_type"] == EDGE_TYPE_NEURAL_ASSOCIATION
        assert first.get("edge_metadata") == {"source": "tag_cooccurrence"}
        assert first["dst_id"] == cand_b_id
        assert first["weight"] == pytest.approx(0.35)
        assert first["confidence"] == pytest.approx(0.75)
        # Second call: shared=2 → weight=0.25, confidence=0.50
        second = repo_inst.create_edge_if_absent.call_args_list[1].kwargs
        assert second["dst_id"] == cand_a_id
        assert second["weight"] == pytest.approx(0.25)
        assert second["confidence"] == pytest.approx(0.50)
        session.commit.assert_awaited()

    @pytest.mark.asyncio
    async def test_weight_capped_at_max(self, base_memory, cfg):
        """4+ shared tags caps weight at 0.40, confidence at 1.00."""
        from services import memory_service as ms

        candidates = [MagicMock(id=uuid4(), shared_count=7)]
        session = self._async_session_with(hub_tags=None, candidates=candidates)
        repo_inst = MagicMock()
        repo_inst.get_outgoing_edges = AsyncMock(return_value=[])
        repo_inst.create_edge_if_absent = AsyncMock(return_value=MagicMock())

        with (
            patch(
                "neural.config.NeuralMemoryConfig.from_db",
                new=AsyncMock(return_value=cfg),
            ),
            patch(
                "repositories.neural_edge.NeuralEdgeRepository",
                new=MagicMock(return_value=repo_inst),
            ),
        ):
            await ms._create_tag_cooccurrence_seed_edges(session, base_memory)

        kw = repo_inst.create_edge_if_absent.call_args.kwargs
        assert kw["weight"] == pytest.approx(0.40)
        assert kw["confidence"] == pytest.approx(1.0)

    @pytest.mark.asyncio
    async def test_degree_cap_truncates_writes(self, base_memory, cfg):
        """At ``tag_cooccurrence_max_degree_per_node`` writes, stop creating."""
        from services import memory_service as ms

        cfg.tag_cooccurrence_max_degree_per_node = 2  # tiny cap for the test
        candidates = [
            MagicMock(id=uuid4(), shared_count=3),
            MagicMock(id=uuid4(), shared_count=3),
            MagicMock(id=uuid4(), shared_count=3),  # would exceed cap
        ]
        session = self._async_session_with(hub_tags=None, candidates=candidates)
        repo_inst = MagicMock()
        repo_inst.get_outgoing_edges = AsyncMock(return_value=[])
        repo_inst.create_edge_if_absent = AsyncMock(return_value=MagicMock())

        with (
            patch(
                "neural.config.NeuralMemoryConfig.from_db",
                new=AsyncMock(return_value=cfg),
            ),
            patch(
                "repositories.neural_edge.NeuralEdgeRepository",
                new=MagicMock(return_value=repo_inst),
            ),
        ):
            await ms._create_tag_cooccurrence_seed_edges(session, base_memory)

        # Only 2 writes despite 3 candidates
        assert repo_inst.create_edge_if_absent.await_count == 2

    @pytest.mark.asyncio
    async def test_per_edge_failure_does_not_abort_remaining(self, base_memory, cfg):
        """SAVEPOINT-per-edge: one failure logs a warning but the next edge
        still attempts."""
        from services import memory_service as ms

        candidates = [
            MagicMock(id=uuid4(), shared_count=2),
            MagicMock(id=uuid4(), shared_count=3),
        ]
        session = self._async_session_with(hub_tags=None, candidates=candidates)
        repo_inst = MagicMock()
        repo_inst.get_outgoing_edges = AsyncMock(return_value=[])
        # First call raises, second succeeds
        repo_inst.create_edge_if_absent = AsyncMock(side_effect=[RuntimeError("boom"), MagicMock()])

        with (
            patch(
                "neural.config.NeuralMemoryConfig.from_db",
                new=AsyncMock(return_value=cfg),
            ),
            patch(
                "repositories.neural_edge.NeuralEdgeRepository",
                new=MagicMock(return_value=repo_inst),
            ),
        ):
            # Must not raise — best-effort error swallowing.
            await ms._create_tag_cooccurrence_seed_edges(session, base_memory)

        assert repo_inst.create_edge_if_absent.await_count == 2


class TestForget:
    """Test forget (delete) operations."""

    @pytest.fixture
    def service(self):
        return MemoryService(MagicMock())

    @pytest.mark.asyncio
    async def test_forget_by_id_not_found(self, service):
        """forget() with nonexistent memory returns empty response (no exception)."""
        memory_id = uuid4()
        request = ForgetRequest(memory_id=memory_id)
        # _get_context_isolation_params calls context_service.get_context only when
        # current_context_id is provided; here it is None so returns (None, None, None)
        service.memory_repo.get = AsyncMock(return_value=None)
        service.db.commit = AsyncMock()

        response = await service.forget(request=request, user_id="test_user")
        assert response.deleted_count == 0
        assert response.memory_ids == []

    @pytest.mark.asyncio
    async def test_forget_by_id_already_deleted_counts_zero(self, service):
        """#1320: a second forget of the same id must report deleted_count=0
        and must not re-stamp deleted_at/deleted_by. repo.get() excludes
        tombstones by default and forget() must NOT opt in."""
        memory_id = uuid4()
        # The real repo filters deleted_at IS NULL by default → None.
        service.memory_repo.get = AsyncMock(return_value=None)
        service.memory_repo.update = AsyncMock()
        service.db.commit = AsyncMock()

        response = await service.forget(
            request=ForgetRequest(memory_id=memory_id), user_id="test_user"
        )

        assert response.deleted_count == 0
        assert response.memory_ids == []
        service.memory_repo.update.assert_not_awaited()
        # Pins that forget() does not pass include_deleted=True.
        service.memory_repo.get.assert_awaited_once_with(memory_id)


class TestUpdateInPlaceTombstone:
    """#1316 review sweep: _update_in_place relies on the repo default filter."""

    @pytest.mark.asyncio
    async def test_update_does_not_opt_into_tombstones(self):
        """Opting in (include_deleted=True) here would let an edit stamp new
        content and re-embed onto a still-tombstoned row (searchable-but-
        deleted inconsistency) — pin the default-filtered fetch."""
        from utils.exceptions import NotFoundException

        service = MemoryService(MagicMock())
        service.memory_repo.get = AsyncMock(return_value=None)
        request = UpdateMemoryRequest(
            memory_id=uuid4(), summary="a new summary long enough for schema"
        )

        with pytest.raises(NotFoundException):
            await service._update_in_place(request, user_id="test_user")

        service.memory_repo.get.assert_awaited_once_with(request.memory_id)


class TestGetContextIsolationParamsKeyWorkspaceConfinement:
    """Issue #963/#1281 item 2: pure API-key workspace-scope confinement on the
    declared-context path (remember / load_pinned / forget), mirroring the MCP
    _resolve_context check."""

    @pytest.fixture
    def service(self):
        return MemoryService(MagicMock())

    @staticmethod
    def _ctx(ws_id):
        c = MagicMock()
        c.workspace_id = ws_id
        return c

    @pytest.mark.asyncio
    async def test_foreign_key_scope_denies_as_not_found(self, service):
        # Workspace-scoped key (key_ws) declaring a context owned by another
        # workspace (ctx_ws) the member also belongs to → uniform NotFound.
        from utils.exceptions import NotFoundException

        key_ws, ctx_ws, ctx_id = uuid4(), uuid4(), uuid4()
        service.context_service.get_context = AsyncMock(return_value=self._ctx(ctx_ws))
        with patch(
            "services.agent_binding_service.agent_binding_permits",
            new=AsyncMock(return_value=True),
        ):
            with pytest.raises(NotFoundException):
                await service._get_context_isolation_params(
                    "u", ctx_id, access="write", key_workspace_id=key_ws
                )

    @pytest.mark.asyncio
    async def test_matching_key_scope_allows(self, service):
        ws, ctx_id = uuid4(), uuid4()
        service.context_service.get_context = AsyncMock(return_value=self._ctx(ws))
        with (
            patch(
                "services.agent_binding_service.agent_binding_permits",
                new=AsyncMock(return_value=True),
            ),
            patch(
                "services.permission_service.PermissionService.ensure_memory_write_role",
                new=AsyncMock(),
            ),
        ):
            _ctx, ws_str, cid_str = await service._get_context_isolation_params(
                "u", ctx_id, access="write", key_workspace_id=ws
            )
        assert ws_str == str(ws)
        assert cid_str == str(ctx_id)

    @pytest.mark.asyncio
    async def test_no_key_scope_skips_confinement(self, service):
        # OAuth/session/global-key: scope None → a foreign workspace is NOT
        # confined here (over-confinement guard).
        ctx_ws, ctx_id = uuid4(), uuid4()
        service.context_service.get_context = AsyncMock(return_value=self._ctx(ctx_ws))
        with patch(
            "services.agent_binding_service.agent_binding_permits",
            new=AsyncMock(return_value=True),
        ):
            _ctx, ws_str, _cid = await service._get_context_isolation_params(
                "u", ctx_id, key_workspace_id=None
            )
        assert ws_str == str(ctx_ws)


class TestExploreHints:
    """Test explore_hints generation in recall (Issue #216)."""

    @pytest.fixture
    def service(self):
        return MemoryService(MagicMock())

    @pytest.fixture
    def context_id(self):
        return uuid4()

    @pytest.fixture
    def workspace_id(self):
        return uuid4()

    def _make_mock_memory(self, memory_id=None, summary="Test", tags=None):
        m = MagicMock()
        m.id = memory_id or str(uuid4())
        m.summary = summary
        m.content = "Test content"  # #2124
        m.context_summary = None
        m.type = "note"
        m.importance = 0.7
        m.scope = "persistent"
        m.created_at = datetime.utcnow()
        m.updated_at = datetime.utcnow()  # #1047: staleness cue
        m.last_used_at = datetime.utcnow()
        m.access_count = 1
        m.confidence = 0.8
        m.client = "test"
        m.tags = tags or []
        m.context = None
        m.source_uri = None
        m.source_type = None
        m.source_ref = None
        return m

    @pytest.mark.asyncio
    async def test_recall_no_hints_when_opt_out(self, service, context_id, workspace_id):
        """When include_explore_hints=False (default), explore_hints is None."""
        request = RecallRequest(query="test", k=5)
        mid = str(uuid4())

        service.search_service.hybrid_search = AsyncMock(
            return_value=[{"id": mid, "score": 0.9, "hybrid_score": 0.9}]
        )
        mock_mem = self._make_mock_memory(memory_id=mid)
        mock_scalars = MagicMock()
        mock_scalars.all.return_value = [mock_mem]
        mock_result = MagicMock()
        mock_result.scalars.return_value = mock_scalars
        service.db.execute = AsyncMock(return_value=mock_result)
        service.db.commit = AsyncMock()
        service._recall_record_access = AsyncMock()

        response = await service.recall(
            request=request,
            user_id="test_user",
            current_context_id=context_id,
            current_workspace_id=workspace_id,
        )

        assert response.explore_hints is None

        # Issue #1047: recall always populates a confidence signal, and results
        # carry the updated_at staleness cue.
        assert response.confidence is not None
        assert response.confidence.level in {"high", "moderate", "low", "none"}
        assert response.confidence.result_count == 1
        assert response.results[0].updated_at is not None

        # Issue #1046 / #1985: recall records the shipped page as *surfacing*
        # after its commit (the adoption flag is pinned in
        # tests/services/test_recall_post_commit_writes.py).
        service._recall_record_access.assert_awaited_once()
        assert service._recall_record_access.await_args.kwargs == {
            "client": "api",
            "stamp_delivery": True,  # #3022: shipped as it is, stamped here
        }

    @pytest.mark.asyncio
    async def test_recall_hints_with_opt_in(self, service, context_id, workspace_id):
        """When include_explore_hints=True, at least top_result hint is returned."""
        request = RecallRequest(query="test", k=5, include_explore_hints=True)
        mid = str(uuid4())

        service.search_service.hybrid_search = AsyncMock(
            return_value=[{"id": mid, "score": 0.9, "hybrid_score": 0.9}]
        )
        mock_mem = self._make_mock_memory(memory_id=mid)
        mock_scalars = MagicMock()
        mock_scalars.all.return_value = [mock_mem]
        mock_result = MagicMock()
        mock_result.scalars.return_value = mock_scalars
        service.db.execute = AsyncMock(return_value=mock_result)
        service.db.commit = AsyncMock()
        service.memory_repo.update_access_stats = AsyncMock()

        with patch.dict("os.environ", {"ENABLE_NEURAL_MEMORY": "true"}):
            with patch("repositories.neural_edge.NeuralEdgeRepository") as MockEdgeRepo:
                mock_repo = MockEdgeRepo.return_value
                mock_repo.get_node_degree = AsyncMock(return_value=(2, 3))

                response = await service.recall(
                    request=request,
                    user_id="test_user",
                    current_context_id=context_id,
                    current_workspace_id=workspace_id,
                )

        assert response.explore_hints is not None
        assert len(response.explore_hints) >= 1
        assert response.explore_hints[0].reason == "top_result"

    @pytest.mark.asyncio
    async def test_recall_hints_empty_when_no_results(self, service, context_id, workspace_id):
        """When include_explore_hints=True but no results, hints are empty."""
        request = RecallRequest(query="nothing", k=5, include_explore_hints=True)

        mock_context = MagicMock(
            id=context_id,
            workspace_id=workspace_id,
            is_private=True,
            created_by="test_user",
        )
        service.context_service.get_context = AsyncMock(return_value=mock_context)

        service.search_service.hybrid_search = AsyncMock(return_value=[])

        response = await service.recall(
            request=request,
            user_id="test_user",
            current_context_id=context_id,
            current_workspace_id=workspace_id,
        )

        assert response.explore_hints is None or response.explore_hints == []

    @pytest.mark.asyncio
    async def test_recall_hints_failure_does_not_fail_recall(
        self, service, context_id, workspace_id
    ):
        """Hint generation failures are swallowed — recall still succeeds."""
        request = RecallRequest(query="test", k=5, include_explore_hints=True)
        mid = str(uuid4())

        service.search_service.hybrid_search = AsyncMock(
            return_value=[{"id": mid, "score": 0.9, "hybrid_score": 0.9}]
        )
        mock_mem = self._make_mock_memory(memory_id=mid)
        mock_scalars = MagicMock()
        mock_scalars.all.return_value = [mock_mem]
        mock_result = MagicMock()
        mock_result.scalars.return_value = mock_scalars
        service.db.execute = AsyncMock(return_value=mock_result)
        service.db.commit = AsyncMock()
        service.memory_repo.update_access_stats = AsyncMock()

        with patch.dict("os.environ", {"ENABLE_NEURAL_MEMORY": "true"}):
            with patch("repositories.neural_edge.NeuralEdgeRepository") as MockEdgeRepo:
                mock_repo = MockEdgeRepo.return_value
                mock_repo.get_node_degree = AsyncMock(side_effect=Exception("DB error"))

                response = await service.recall(
                    request=request,
                    user_id="test_user",
                    current_context_id=context_id,
                    current_workspace_id=workspace_id,
                )

        # Recall succeeded despite hint failure
        assert response.results is not None
        assert len(response.results) == 1


class TestRecallConfidence:
    """Issue #1047: the FALLBACK (keyword-only / no raw semantic cosines) path —
    per-context-relative z-score separation. Since #1052 this is only the fallback;
    the main hybrid/semantic path is covered by TestRecallConfidenceSemantic."""

    def test_empty_is_none(self):
        c = MemoryService._compute_recall_confidence([])
        assert c.level == "none"
        assert c.result_count == 0
        assert c.top_score is None
        assert c.relative_margin is None

    def test_single_result_is_moderate_no_margin(self):
        c = MemoryService._compute_recall_confidence([0.8])
        assert c.level == "moderate"
        assert c.result_count == 1
        assert c.relative_margin is None

    def test_clear_separation_is_high(self):
        c = MemoryService._compute_recall_confidence([0.95, 0.30, 0.31, 0.29, 0.30])
        assert c.level == "high"
        assert c.relative_margin is not None and c.relative_margin >= 2.0

    def test_flat_background_top_indistinguishable_is_none(self):
        # All scores ~equal → top doesn't stand out from background → "none".
        c = MemoryService._compute_recall_confidence([0.50, 0.50, 0.50, 0.50])
        assert c.level == "none"

    def test_scale_invariance_not_absolute_cutoff(self):
        # Fallback path only: same separation SHAPE at very different absolute
        # magnitudes yields the SAME level (z-score is scale-invariant). Note the
        # MAIN semantic path (#1052) deliberately is NOT scale-invariant in this
        # way — it weighs absolute cosine — see TestRecallConfidenceSemantic.
        low_scale = MemoryService._compute_recall_confidence([0.20, 0.05, 0.06, 0.04, 0.05])
        high_scale = MemoryService._compute_recall_confidence([0.95, 0.80, 0.81, 0.79, 0.80])
        assert low_scale.level == high_scale.level == "high"


class TestRecallConfidenceSemantic:
    """Issue #1052: the MAIN path — ``level`` from RAW semantic cosines so an
    off-topic ("absent") query is NOT reported as relevant. Distributions below
    mirror a live 398-memory benchmark (real embeddings, 2026-06-20)."""

    # --- present (on-topic): high absolute cosine, clearly prominent ---
    PRESENT = [0.919, 0.676, 0.670, 0.615, 0.608, 0.537, 0.520, 0.500]
    # --- absent (off-topic): mediocre top, flat cluster just above background ---
    ABSENT = [0.645, 0.572, 0.572, 0.561, 0.560, 0.531, 0.510, 0.500]

    def _c(self, sem):
        # Pass scores=[] so result_count derives from the semantic pool.
        return MemoryService._compute_recall_confidence([], semantic_scores=sem)

    def test_present_is_high(self):
        c = self._c(self.PRESENT)
        assert c.level == "high"
        assert c.top_score == 0.919  # raw cosine, not the normalized hybrid 0.6
        assert c.prominence is not None and c.prominence >= 0.40

    def test_absent_is_not_relevant(self):
        # The core #1052 fix: the OLD z-score margin called this "high" because the
        # top barely separates from a flat low tail; absolute strength reveals it.
        c = self._c(self.ABSENT)
        assert c.level in ("low", "none")
        # And the misleading z-margin is in fact high here — proving why level
        # must not rely on it.
        assert c.relative_margin is not None and c.relative_margin >= 2.0

    def test_high_zmargin_but_low_absolute_is_downgraded(self):
        # Top sits well above a perfectly flat tail → huge z-margin → the old code
        # said "high". New code: prominence (0.60-0.55)/0.55 ≈ 0.09 → "none".
        c = self._c([0.60, 0.55, 0.55, 0.55, 0.55, 0.55])
        assert c.level == "none"

    def test_near_duplicate_low_spread_is_rescued(self):
        # Low-spread model: cosines clustered high → small prominence, but a 0.90
        # top is a near-duplicate match and must not read as absent.
        c = self._c([0.90, 0.88, 0.88, 0.87, 0.88])
        assert c.level == "moderate"

    def test_semantic_takes_precedence_over_hybrid_fallback(self):
        # Hybrid scores alone (flat 0.6) would be "none" via the fallback; raw
        # semantic must drive the verdict instead.
        c = MemoryService._compute_recall_confidence(
            [0.6, 0.6, 0.6, 0.6], semantic_scores=self.PRESENT
        )
        assert c.level == "high"
        assert c.result_count == 4  # from the hybrid pool length

    def test_single_strong_semantic_is_moderate(self):
        c = self._c([0.91])
        assert c.level == "moderate"
        assert c.prominence is None

    def test_single_weak_semantic_is_low(self):
        c = self._c([0.40])
        assert c.level == "low"

    def test_top_score_is_raw_cosine(self):
        c = self._c([0.873, 0.4, 0.39, 0.38])
        assert c.top_score == 0.873

    def test_zero_or_negative_background_weak_top_is_not_relevant(self):
        # Qdrant returns raw cosines with no score_threshold, so an off-topic
        # query can produce a ~zero/negative background mean. The ratio is
        # meaningless there; a weak absolute top must NOT be forced to "high".
        c = self._c([0.05, -0.20, -0.30, -0.25])
        assert c.level == "none"
        assert c.prominence is None  # no usable relative frame

    def test_negative_background_strong_top_is_high(self):
        # Same degenerate background, but a near-duplicate top is still detected.
        c = self._c([0.90, -0.10, 0.00, -0.05])
        assert c.level == "high"

    def test_weak_top_over_weaker_background_not_high(self):
        # Pure ratio would call this "high" (prominence = (0.30-0.10)/0.10 = 2.0),
        # but an absolute top of 0.30 is a weak match — the absolute floor caps it.
        c = self._c([0.30, 0.10, 0.10, 0.10])
        assert c.level != "high"
        assert c.level == "moderate"


class TestRecallConfidenceRationaleWording:
    """#3240: the rationale says how close the top hit is, never that it answers.

    The level measures closeness to the query, so a close row about another
    subject can read high; the note must not read as a correctness verdict.
    """

    def _rationale(self, sem: list[float], level: str) -> str:
        c = MemoryService._compute_recall_confidence([], semantic_scores=sem)
        assert c.level == level
        return c.rationale

    def test_high_says_closeness_not_proof(self):
        text = self._rationale(TestRecallConfidenceSemantic.PRESENT, "high")
        assert text.endswith(
            "; top hit is close and clearly separated — closeness, not proof that it "
            "answers the question."
        )
        assert "match" not in text

    def test_moderate_says_read_it_to_check(self):
        text = self._rationale([0.55, 0.4, 0.4, 0.4], "moderate")
        assert text.endswith("; top hit is plausibly related — read it to check that it answers.")
        assert "plausible match" not in text

    def test_single_strong_candidate_says_read_it_to_check(self):
        text = self._rationale([0.91], "moderate")
        assert text.endswith(
            "; single close candidate, no background to compare — read it to check that it answers."
        )
        assert "match" not in text

    def test_low_and_none_are_unchanged(self):
        low = self._rationale(TestRecallConfidenceSemantic.ABSENT, "low")
        assert low.endswith("; top hit is weak — relevance uncertain, consider going external.")
        none = self._rationale([0.60, 0.55, 0.55, 0.55, 0.55, 0.55], "none")
        assert none.endswith("; top hit barely exceeds the background — likely nothing relevant.")


@pytest.mark.asyncio
class TestRecallConfidencePool:
    """#2479: ``confidence`` describes the hits the reply could carry. A hit
    that hydrates to nothing (row gone, or the #214 / #887 / #496 filters keep
    it out) or that the #1299 binding hides must not count, or a query reports
    ``high`` with that hit missing from the reply."""

    STRONG = 0.95
    WEAK = (0.55, 0.54, 0.53, 0.52)

    def _pool(self):
        """One strong hit over four weak ones: ``high`` while the strong one counts."""
        rows = [SimpleNamespace(id=uuid4()) for _ in range(1 + len(self.WEAK))]
        cosines = (self.STRONG, *self.WEAK)
        search_results = [
            {
                "id": str(row.id),
                "score": 1.0 - i * 0.1,
                "hybrid_score": 1.0 - i * 0.1,
                "semantic_score_raw": cos,
            }
            for i, (row, cos) in enumerate(zip(rows, cosines, strict=True))
        ]
        memories = {str(row.id): row for row in rows}
        return rows, search_results, memories

    async def _recall(self, search_results, hydrated):
        """Drive the real recall() with every lane but hydration's output, the
        binding row filter and the page builder stubbed."""
        service = MemoryService(db=AsyncMock())
        ctx, ws = uuid4(), uuid4()
        request = RecallRequest(query="q", k=5)
        plan = SimpleNamespace(
            request=request,
            effective_workspace_id=ws,
            is_shared_context_read=False,
            neural_enabled=False,
            search_config=None,
            search_context_id=str(ctx),
        )
        service._recall_check_agent_bindings = AsyncMock()
        service._recall_prepare = AsyncMock(return_value=plan)
        service._recall_resolve_cluster_filter = AsyncMock(return_value=None)
        service.search_service = MagicMock()
        service.search_service.hybrid_search = AsyncMock(return_value=search_results)
        service._recall_hydrate_memories = AsyncMock(return_value=hydrated)
        service._apply_supersede_shadowing = AsyncMock(return_value=({}, {}))
        service._apply_supersede_fold = AsyncMock(return_value={})
        service._maybe_reinforce_rerank = AsyncMock()
        service._maybe_graph_boost = AsyncMock()
        service._recall_build_responses = AsyncMock(return_value=[])
        service._recall_record_access = AsyncMock()
        with patch("services.memory_access_event_writer.emit_memory_access_event", new=AsyncMock()):
            return await service.recall(
                request,
                "u",
                current_context_id=ctx,
                current_workspace_id=ws,
                capacity_gate=False,
            )

    async def test_the_pool_reads_high_while_every_hit_hydrates(self):
        _rows, search_results, memories = self._pool()
        response = await self._recall(search_results, memories)
        assert response.confidence.level == "high"
        assert response.confidence.result_count == 5

    async def test_a_hit_that_does_not_hydrate_is_left_out(self):
        rows, search_results, memories = self._pool()
        del memories[str(rows[0].id)]  # the strong hit's row is gone

        response = await self._recall(search_results, memories)

        assert response.confidence.level != "high"
        assert response.confidence.top_score == self.WEAK[0]
        assert response.confidence.result_count == len(memories) == 4

    async def test_a_hit_the_binding_hides_is_left_out(self):
        rows, search_results, memories = self._pool()
        strong = rows[0]

        async def deny_strong(_db, candidates, *, operation, user_id):
            kept = [m for m in candidates if m.id != strong.id]
            return kept, len(candidates) - len(kept)

        with patch("services.agent_binding_service.filter_memory_rows_by_binding", new=deny_strong):
            response = await self._recall(search_results, memories)

        assert response.confidence.level != "high"
        assert response.confidence.top_score == self.WEAK[0]
        assert response.confidence.result_count == 4

    async def test_no_hit_hydrating_reads_none(self):
        _rows, search_results, _memories = self._pool()
        response = await self._recall(search_results, {})
        assert response.confidence.level == "none"
        assert response.confidence.result_count == 0
        assert response.confidence.top_score is None


def _hit(hit_id, score, **extra):
    """One hybrid-search hit with its ranking score."""
    return {"id": str(hit_id), "score": score, "hybrid_score": score, **extra}


class TestPruneUnhydratedHits:
    """#2546: the pool keeps one hit per hydrated memory, in pool order."""

    def test_hits_without_a_row_leave_the_pool(self):
        from services.memory_service import _prune_unhydrated_hits

        kept, gone = SimpleNamespace(id=uuid4()), uuid4()
        pool = [_hit(gone, 0.9), _hit(kept.id, 0.8)]

        assert _prune_unhydrated_hits(pool, {str(kept.id): kept}) == (1, 0)
        assert [h["id"] for h in pool] == [str(kept.id)]

    def test_a_memory_hit_twice_keeps_one_hit_at_its_best_place(self):
        from services.memory_service import _prune_unhydrated_hits

        resource, other = SimpleNamespace(id=uuid4()), SimpleNamespace(id=uuid4())
        point = uuid4()  # the resource row's summary point; the row id is a chunk's
        pool = [
            _hit(point, 0.9, semantic_score_raw=0.7, embedding=[1.0, 0.0]),
            _hit(other.id, 0.85, semantic_score_raw=0.6),
            _hit(resource.id, 0.8, semantic_score_raw=0.8, embedding=[]),
        ]
        memories = {str(point): resource, str(resource.id): resource, str(other.id): other}

        assert _prune_unhydrated_hits(pool, memories) == (0, 1)

        assert [h["id"] for h in pool] == [str(point), str(other.id)]
        survivor = pool[0]
        assert survivor["hybrid_score"] == survivor["score"] == 0.9
        # Confidence reads the raw cosine maximum (absence detection), so the
        # collapse must not lower it — as a fold group's head does (#2123).
        assert survivor["semantic_score_raw"] == 0.8
        assert survivor["embedding"] == [1.0, 0.0]

    def test_the_best_scored_duplicate_survives_in_an_unranked_pool(self):
        from services.memory_service import _prune_unhydrated_hits

        row, other = SimpleNamespace(id=uuid4()), SimpleNamespace(id=uuid4())
        point = uuid4()
        pool = [_hit(point, 0.5), _hit(other.id, 0.7), _hit(row.id, 0.9)]
        memories = {str(point): row, str(row.id): row, str(other.id): other}

        assert _prune_unhydrated_hits(pool, memories) == (0, 1)

        assert [h["id"] for h in pool] == [str(row.id), str(other.id)]
        assert pool[0]["hybrid_score"] == 0.9

    def test_a_tie_keeps_the_earlier_hit(self):
        from services.memory_service import _prune_unhydrated_hits

        row = SimpleNamespace(id=uuid4())
        point = uuid4()
        pool = [_hit(point, 0.9), _hit(row.id, 0.9)]

        _prune_unhydrated_hits(pool, {str(point): row, str(row.id): row})

        assert [h["id"] for h in pool] == [str(point)]

    def test_a_chunk_only_survivor_takes_the_summary_points_vector(self):
        """The chunk group's hit has no vector (``collapse_chunk_hits``); the
        Hebbian pass would skip its cosine gate without the summary one."""
        from services.memory_service import _prune_unhydrated_hits

        row = SimpleNamespace(id=uuid4())
        point = uuid4()
        pool = [_hit(row.id, 0.9, embedding=[]), _hit(point, 0.6, embedding=[0.0, 1.0])]

        _prune_unhydrated_hits(pool, {str(point): row, str(row.id): row})

        assert [h["id"] for h in pool] == [str(row.id)]
        assert pool[0]["embedding"] == [0.0, 1.0]
        assert pool[0]["hybrid_score"] == 0.9

    def test_a_clean_pool_is_left_as_it_is(self):
        from services.memory_service import _prune_unhydrated_hits

        rows = [SimpleNamespace(id=uuid4()) for _ in range(3)]
        pool = [_hit(r.id, 0.9 - i * 0.1) for i, r in enumerate(rows)]
        before = [dict(h) for h in pool]

        assert _prune_unhydrated_hits(pool, {str(r.id): r for r in rows}) == (0, 0)
        assert pool == before


def _page_row(context_id, **overrides):
    """A hydrated Memory stand-in with every field the page builder reads."""
    row_id = uuid4()
    values = {
        "id": row_id,
        "summary_embedding_id": row_id,
        "context_id": context_id,
        "summary": "s",
        "context_summary": None,
        "content": None,
        "type": "fact",
        "importance": 0.5,
        "scope": "working",
        "created_at": datetime(2026, 10, 1),
        "updated_at": None,
        "client": "test",
        "tags": [],
        "context": None,
        "details": None,
        "source_uri": None,
        "source_type": None,
        "version": 1,
        "supersede_candidate": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


@pytest.mark.asyncio
class TestRecallPoolPrunedAfterHydration:
    """#2546: a hit with no hydrated row, or a second hit of one memory, used
    to stay in the pool after hydration: it took a top-k page slot (the page
    could not fill from deeper candidates), ``recall_completed.candidates``
    counted it, and reinforce, the fold and the Hebbian pass all saw it.

    Real hydration (on a stubbed SELECT) and the real page builder; the
    stages after hydration are recorders."""

    K = 3

    def _scenario(self):
        ctx, other_ctx = uuid4(), uuid4()
        resource = _page_row(ctx)
        point = uuid4()  # resource point id != Memory.id (#972)
        resource.summary_embedding_id = point
        top, deep, deeper = _page_row(ctx), _page_row(ctx), _page_row(ctx)
        # Its row lives in ``ctx``, the point says ``other_ctx``: post-filtered.
        moved = _page_row(ctx)
        # No row comes back for it: deleted, or kept out by the trust tier /
        # source / cluster filters in the SELECT.
        gone = uuid4()
        search_results = [
            _hit(gone, 0.95, semantic_score_raw=0.9),
            _hit(point, 0.9, semantic_score_raw=0.7, embedding=[1.0, 0.0]),
            _hit(top.id, 0.85, semantic_score_raw=0.6, embedding=[0.0, 1.0]),
            # The same resource memory again, through a chunk point (row id).
            _hit(resource.id, 0.8, semantic_score_raw=0.8, embedding=[]),
            _hit(moved.id, 0.75, semantic_score_raw=0.5, payload={"context_id": str(other_ctx)}),
            _hit(deep.id, 0.7, semantic_score_raw=0.4, embedding=[0.5, 0.5]),
            _hit(deeper.id, 0.65, semantic_score_raw=0.3, embedding=[0.5, 0.4]),
        ]
        rows = [resource, top, moved, deep, deeper]
        return SimpleNamespace(
            ctx=ctx,
            point=point,
            resource=resource,
            top=top,
            deep=deep,
            deeper=deeper,
            search_results=search_results,
            rows=rows,
        )

    async def _recall(self, s, monkeypatch):
        from config.settings import get_settings
        from services import memory_service as ms

        log = MagicMock()
        monkeypatch.setattr(ms, "logger", log)
        monkeypatch.setattr(get_settings(), "recall_association_learning_enabled", True)  # #3023
        db = AsyncMock()
        selected = MagicMock()
        selected.scalars.return_value.all.return_value = s.rows
        db.execute = AsyncMock(return_value=selected)
        service = MemoryService(db=db)
        ws = uuid4()
        request = RecallRequest(query="q", k=self.K)
        plan = SimpleNamespace(
            request=request,
            effective_workspace_id=ws,
            is_shared_context_read=False,
            neural_enabled=True,
            search_config=None,
            search_context_id=str(s.ctx),
        )
        seen: dict[str, list[dict]] = {}

        def recorder(name, result=None):
            async def _record(pool, *_args, **_kwargs):
                seen[name] = [dict(h) for h in pool]
                return result

            return _record

        service._recall_check_agent_bindings = AsyncMock()
        service._recall_prepare = AsyncMock(return_value=plan)
        service._recall_resolve_cluster_filter = AsyncMock(return_value=None)
        service.search_service = MagicMock()
        service.search_service.hybrid_search = AsyncMock(return_value=s.search_results)
        service._recall_filter_rows_by_binding = AsyncMock(side_effect=lambda _r, m, **_k: (m, 0))
        service._apply_supersede_shadowing = recorder("shadowing", ({}, {}))
        service._apply_supersede_fold = recorder("fold", {})
        service._maybe_reinforce_rerank = recorder("reinforce")
        service._maybe_graph_boost = recorder("graph_boost")
        service._resolve_supersede_candidates = AsyncMock(return_value={})
        service._recall_record_access = AsyncMock()
        service._recall_run_hebbian_learning = AsyncMock()
        with patch("services.memory_access_event_writer.emit_memory_access_event", new=AsyncMock()):
            response = await service.recall(
                request,
                "u",
                current_context_id=s.ctx,
                current_workspace_id=ws,
                capacity_gate=False,
            )
        hebbian = service._recall_run_hebbian_learning.await_args
        seen["hebbian"] = list(hebbian.args[1]) if hebbian is not None else []
        completed = [c.kwargs for c in log.info.call_args_list if c.args[0] == "recall_completed"]
        return response, seen, completed

    def _pruned_ids(self, s):
        return [str(s.point), str(s.top.id), str(s.deep.id), str(s.deeper.id)]

    async def test_every_stage_after_hydration_sees_the_pruned_pool(self, monkeypatch):
        s = self._scenario()
        _response, seen, _completed = await self._recall(s, monkeypatch)

        for stage in ("shadowing", "fold", "reinforce", "graph_boost", "hebbian"):
            assert [h["id"] for h in seen[stage]] == self._pruned_ids(s), stage

    async def test_the_page_fills_from_deeper_candidates(self, monkeypatch):
        s = self._scenario()
        response, _seen, _completed = await self._recall(s, monkeypatch)

        assert [r.memory_id for r in response.results] == [s.resource.id, s.top.id, s.deep.id]

    async def test_candidates_and_confidence_count_each_hydrated_memory_once(self, monkeypatch):
        s = self._scenario()
        response, _seen, completed = await self._recall(s, monkeypatch)

        assert len(completed) == 1
        assert completed[0]["candidates"] == 4
        assert completed[0]["results"] == self.K
        assert response.confidence.result_count == 4
        # The gone hit's 0.9 does not count; the resource memory counts once,
        # with the higher raw cosine of its two hits.
        assert response.confidence.top_score == 0.8

    async def test_the_resource_memory_keeps_its_best_hit(self, monkeypatch):
        s = self._scenario()
        _response, seen, _completed = await self._recall(s, monkeypatch)

        survivor = seen["reinforce"][0]
        assert survivor["id"] == str(s.point)
        assert survivor["hybrid_score"] == 0.9
        assert survivor["semantic_score_raw"] == 0.8
        assert survivor["embedding"] == [1.0, 0.0]


class TestReinforceFactor:
    """Issue #1048: bounded, importance-weighted reinforce factor — the 2-population
    eval guard (adopted improves; rare-but-correct does not regress; popularity is
    bounded; cold-start surfaces new zero-adoption memories)."""

    MAX = 0.15

    def _f(self, **kw):
        kw.setdefault("max_boost", self.MAX)
        return MemoryService._reinforce_factor(**kw)

    def test_bounded_within_max_boost(self):
        hi = self._f(reference_count=10_000, net_helpful=1000, importance=1.0, age_days=0)
        lo = self._f(reference_count=0, net_helpful=-1000, importance=1.0, age_days=0)
        assert (1 - self.MAX) - 1e-9 <= lo <= hi <= (1 + self.MAX) + 1e-9

    def test_known_value_pins_formula(self):
        # Zero adoption, no feedback, importance 0.5, fresh → cold prior = 0.25 →
        # factor = 1 + 0.15 * (0 + 0.25). Pins the actual formula, not just the clamp.
        f = self._f(reference_count=0, net_helpful=0, importance=0.5, age_days=0)
        assert abs(f - 1.0375) < 1e-9

    def test_adopted_and_helpful_boosts(self):
        assert self._f(reference_count=5, net_helpful=5, importance=0.8, age_days=100) > 1.0

    def test_not_helpful_penalizes(self):
        assert self._f(reference_count=0, net_helpful=-5, importance=0.8, age_days=100) < 1.0

    def test_rare_but_correct_not_regressed(self):
        # Zero adoption, no feedback, high importance, OLD → neutral (>=1): never
        # demoted without explicit not-helpful feedback (the rare-but-correct guard).
        assert self._f(reference_count=0, net_helpful=0, importance=0.9, age_days=365) >= 1.0

    def test_cold_start_surfaces_new_zero_adoption(self):
        fresh = self._f(reference_count=0, net_helpful=0, importance=0.5, age_days=0)
        old = self._f(reference_count=0, net_helpful=0, importance=0.5, age_days=365)
        assert fresh > old >= 1.0

    def test_not_purely_usage_monotonic(self):
        # A fresh zero-adoption memory outranks an old, barely-important one —
        # the cold-start term makes the boost NOT purely usage-monotonic.
        fresh_unadopted = self._f(reference_count=0, net_helpful=0, importance=0.5, age_days=0)
        old_trivial = self._f(reference_count=0, net_helpful=0, importance=0.01, age_days=365)
        assert fresh_unadopted > old_trivial

    def test_popularity_bias_capped_by_importance(self):
        # A super-popular but TRIVIAL memory must not out-boost a rare, important,
        # recent one (importance-weighting + adoption cap).
        popular_trivial = self._f(
            reference_count=10_000, net_helpful=100, importance=0.05, age_days=200
        )
        rare_important_recent = self._f(
            reference_count=0, net_helpful=0, importance=0.9, age_days=0
        )
        assert rare_important_recent >= popular_trivial


class TestReinforceRerank:
    """Issue #1048: _maybe_reinforce_rerank is config-gated and only reorders the
    relevance-filtered pool within the bound. (#1207: the per-context default is
    now ON for new/materialized config rows; a stored explicit ``false`` opts
    out — each test below pins the gate state via an explicit mock config.)"""

    @pytest.mark.asyncio
    async def test_noop_when_disabled(self):
        svc = MemoryService(MagicMock())
        cfg = MagicMock(reinforce_enabled=False)
        sr = [{"id": "a", "hybrid_score": 0.9}, {"id": "b", "hybrid_score": 0.8}]
        with patch("repositories.config_repository.ContextSearchConfigRepository") as Repo:
            Repo.return_value.get_by_context = AsyncMock(return_value=cfg)
            await svc._maybe_reinforce_rerank(sr, {}, uuid4())
        assert [r["id"] for r in sr] == ["a", "b"]  # unchanged

    @pytest.mark.asyncio
    async def test_reorders_within_bound_when_enabled(self):
        from decimal import Decimal

        from services.feedback_service import FeedbackAggregate

        svc = MemoryService(MagicMock())
        cfg = MagicMock(
            reinforce_enabled=True,
            reinforce_max_boost=Decimal("0.15"),
            reinforce_require_host_arbitration=False,
        )
        old = datetime(2020, 1, 1)
        mem_a = MagicMock(id=uuid4(), reference_count=0, importance=0.5, created_at=old)
        mem_b = MagicMock(id=uuid4(), reference_count=10, importance=0.9, created_at=old)
        memories = {"a": mem_a, "b": mem_b}
        # a has the higher raw hybrid, but b is heavily adopted + helpful.
        sr = [{"id": "a", "hybrid_score": 0.85}, {"id": "b", "hybrid_score": 0.80}]
        with (
            patch("repositories.config_repository.ContextSearchConfigRepository") as Repo,
            patch("services.feedback_service.FeedbackService") as FB,
        ):
            Repo.return_value.get_by_context = AsyncMock(return_value=cfg)
            FB.return_value.aggregate_for_memories = AsyncMock(
                return_value={
                    str(mem_b.id): FeedbackAggregate(
                        memory_id=str(mem_b.id), helpful_count=5, not_helpful_count=0
                    )
                }
            )
            await svc._maybe_reinforce_rerank(sr, memories, uuid4())
        # The adopted+helpful b overtakes a (within the bound).
        assert [r["id"] for r in sr][0] == "b"

    @pytest.mark.asyncio
    async def test_bound_keeps_clearly_more_relevant_on_top(self):
        from decimal import Decimal

        svc = MemoryService(MagicMock())
        cfg = MagicMock(
            reinforce_enabled=True,
            reinforce_max_boost=Decimal("0.15"),
            reinforce_require_host_arbitration=False,
        )
        old = datetime(2020, 1, 1)
        mem_a = MagicMock(id=uuid4(), reference_count=0, importance=0.5, created_at=old)
        mem_b = MagicMock(id=uuid4(), reference_count=50, importance=1.0, created_at=old)
        memories = {"a": mem_a, "b": mem_b}
        # a is MUCH more relevant (0.95 vs 0.50); even max boost on b cannot overtake.
        sr = [{"id": "a", "hybrid_score": 0.95}, {"id": "b", "hybrid_score": 0.50}]
        with (
            patch("repositories.config_repository.ContextSearchConfigRepository") as Repo,
            patch("services.feedback_service.FeedbackService") as FB,
        ):
            Repo.return_value.get_by_context = AsyncMock(return_value=cfg)
            FB.return_value.aggregate_for_memories = AsyncMock(return_value={})
            await svc._maybe_reinforce_rerank(sr, memories, uuid4())
        assert [r["id"] for r in sr][0] == "a"  # relevance still dominates

    @pytest.mark.asyncio
    async def test_unscored_rerank_candidates_stay_after_scored_ones(self):
        """#2062: a self-hosted rerank stamps a candidate it could not score
        (``RERANK_UNSCORED_KEY``) while the scored ones carry P(yes). The
        fixture keeps hand-built off-scale hybrid scores on purpose (#2084
        floors them in RerankerService; this guards the sort key alone): the
        unscored ones stay after every scored one, and only reorder among
        themselves by their own adjusted score."""
        from decimal import Decimal

        from services.feedback_service import FeedbackAggregate

        svc = MemoryService(MagicMock())
        cfg = MagicMock(
            reinforce_enabled=True,
            reinforce_max_boost=Decimal("0.15"),
            reinforce_require_host_arbitration=False,
        )
        old = datetime(2020, 1, 1)
        memories = {
            key: MagicMock(id=uuid4(), reference_count=0, importance=0.5, created_at=old)
            for key in ("s1", "s2", "u1", "u2")
        }
        # u2 is heavily adopted + helpful: it may pass u1, never a scored one.
        memories["u2"].reference_count = 10
        memories["u2"].importance = 0.9
        sr = [
            {"id": "s1", "hybrid_score": 0.30, "rerank_score": 0.30},
            {"id": "s2", "hybrid_score": 0.20, "rerank_score": 0.20},
            {"id": "u1", "hybrid_score": 0.85, RERANK_UNSCORED_KEY: True},
            {"id": "u2", "hybrid_score": 0.80, RERANK_UNSCORED_KEY: True},
        ]
        with (
            patch("repositories.config_repository.ContextSearchConfigRepository") as Repo,
            patch("services.feedback_service.FeedbackService") as FB,
        ):
            Repo.return_value.get_by_context = AsyncMock(return_value=cfg)
            u2 = str(memories["u2"].id)
            FB.return_value.aggregate_for_memories = AsyncMock(
                return_value={
                    u2: FeedbackAggregate(memory_id=u2, helpful_count=5, not_helpful_count=0)
                }
            )
            await svc._maybe_reinforce_rerank(sr, memories, uuid4(), top_k=10)
        assert [r["id"] for r in sr] == ["s1", "s2", "u2", "u1"]

    @pytest.mark.asyncio
    async def test_require_host_arbitration_forwards_host_only(self):
        # Issue #1065: when forge-resistant mode is on, the actuator aggregates
        # ONLY host-arbitrated feedback (agent self-feedback cannot move ranking).
        from decimal import Decimal

        svc = MemoryService(MagicMock())
        cfg = MagicMock(
            reinforce_enabled=True,
            reinforce_max_boost=Decimal("0.15"),
            reinforce_require_host_arbitration=True,
        )
        old = datetime(2020, 1, 1)
        memories = {
            "a": MagicMock(id=uuid4(), reference_count=0, importance=0.5, created_at=old),
            "b": MagicMock(id=uuid4(), reference_count=0, importance=0.5, created_at=old),
        }
        sr = [{"id": "a", "hybrid_score": 0.9}, {"id": "b", "hybrid_score": 0.8}]
        agg = AsyncMock(return_value={})
        with (
            patch("repositories.config_repository.ContextSearchConfigRepository") as Repo,
            patch("services.feedback_service.FeedbackService") as FB,
        ):
            Repo.return_value.get_by_context = AsyncMock(return_value=cfg)
            FB.return_value.aggregate_for_memories = agg
            await svc._maybe_reinforce_rerank(sr, memories, uuid4(), top_k=10)
        assert agg.await_args.kwargs.get("host_only") is True

    @pytest.mark.asyncio
    async def test_default_counts_all_feedback(self):
        # Default (flag off) keeps pre-#1065 behaviour: all feedback counts.
        from decimal import Decimal

        svc = MemoryService(MagicMock())
        cfg = MagicMock(
            reinforce_enabled=True,
            reinforce_max_boost=Decimal("0.15"),
            reinforce_require_host_arbitration=False,
        )
        old = datetime(2020, 1, 1)
        memories = {
            "a": MagicMock(id=uuid4(), reference_count=0, importance=0.5, created_at=old),
            "b": MagicMock(id=uuid4(), reference_count=0, importance=0.5, created_at=old),
        }
        sr = [{"id": "a", "hybrid_score": 0.9}, {"id": "b", "hybrid_score": 0.8}]
        agg = AsyncMock(return_value={})
        with (
            patch("repositories.config_repository.ContextSearchConfigRepository") as Repo,
            patch("services.feedback_service.FeedbackService") as FB,
        ):
            Repo.return_value.get_by_context = AsyncMock(return_value=cfg)
            FB.return_value.aggregate_for_memories = agg
            await svc._maybe_reinforce_rerank(sr, memories, uuid4(), top_k=10)
        assert agg.await_args.kwargs.get("host_only") is False

    @pytest.mark.asyncio
    async def test_emits_telemetry_when_enabled(self):
        # Issue #1069: a fired re-rank emits one reinforce_rerank_applied event so a
        # staged rollout is observable; a disabled context emits nothing.
        from decimal import Decimal

        svc = MemoryService(MagicMock())
        cfg = MagicMock(
            reinforce_enabled=True,
            reinforce_max_boost=Decimal("0.15"),
            reinforce_require_host_arbitration=False,
        )
        old = datetime(2020, 1, 1)
        mem_a = MagicMock(id=uuid4(), reference_count=0, importance=0.5, created_at=old)
        mem_b = MagicMock(id=uuid4(), reference_count=10, importance=0.9, created_at=old)
        memories = {"a": mem_a, "b": mem_b}
        sr = [{"id": "a", "hybrid_score": 0.85}, {"id": "b", "hybrid_score": 0.80}]
        with (
            patch("repositories.config_repository.ContextSearchConfigRepository") as Repo,
            patch("services.feedback_service.FeedbackService") as FB,
            patch("services.memory_service.logger") as log,
        ):
            Repo.return_value.get_by_context = AsyncMock(return_value=cfg)
            FB.return_value.aggregate_for_memories = AsyncMock(return_value={})
            await svc._maybe_reinforce_rerank(sr, memories, uuid4(), top_k=10)
        events = [c.args[0] for c in log.info.call_args_list]
        assert events.count("reinforce_rerank_applied") == 1
        # The emitted summary carries the popularity-bias guard metric.
        kwargs = next(
            c.kwargs for c in log.info.call_args_list if c.args[0] == "reinforce_rerank_applied"
        )
        assert kwargs["candidates"] == 2
        assert "zero_adoption_in_topk" in kwargs

    @pytest.mark.asyncio
    async def test_no_telemetry_when_disabled(self):
        svc = MemoryService(MagicMock())
        cfg = MagicMock(reinforce_enabled=False)
        sr = [{"id": "a", "hybrid_score": 0.9}, {"id": "b", "hybrid_score": 0.8}]
        with (
            patch("repositories.config_repository.ContextSearchConfigRepository") as Repo,
            patch("services.memory_service.logger") as log,
        ):
            Repo.return_value.get_by_context = AsyncMock(return_value=cfg)
            await svc._maybe_reinforce_rerank(sr, {}, uuid4())
        events = [c.args[0] for c in log.info.call_args_list]
        assert "reinforce_rerank_applied" not in events

    @pytest.mark.asyncio
    async def test_telemetry_failure_does_not_mask_applied_rerank(self):
        # A telemetry/log failure must NOT emit the misleading "skipped" signal the
        # rollout is monitored on (the re-rank already fired), and must not break
        # recall. It surfaces as a distinct reinforce_telemetry_failed instead.
        from decimal import Decimal

        svc = MemoryService(MagicMock())
        cfg = MagicMock(
            reinforce_enabled=True,
            reinforce_max_boost=Decimal("0.15"),
            reinforce_require_host_arbitration=False,
        )
        old = datetime(2020, 1, 1)
        mem_a = MagicMock(id=uuid4(), reference_count=0, importance=0.5, created_at=old)
        mem_b = MagicMock(id=uuid4(), reference_count=10, importance=0.9, created_at=old)
        memories = {"a": mem_a, "b": mem_b}
        sr = [{"id": "a", "hybrid_score": 0.85}, {"id": "b", "hybrid_score": 0.80}]
        with (
            patch("repositories.config_repository.ContextSearchConfigRepository") as Repo,
            patch("services.feedback_service.FeedbackService") as FB,
            patch.object(MemoryService, "_reinforce_telemetry", side_effect=RuntimeError("boom")),
            patch("services.memory_service.logger") as log,
        ):
            Repo.return_value.get_by_context = AsyncMock(return_value=cfg)
            FB.return_value.aggregate_for_memories = AsyncMock(return_value={})
            await svc._maybe_reinforce_rerank(sr, memories, uuid4(), top_k=10)
        warn_events = [c.args[0] for c in log.warning.call_args_list]
        assert "reinforce_telemetry_failed" in warn_events
        assert "reinforce_rerank_skipped" not in warn_events  # the re-rank DID fire
        assert {r["id"] for r in sr} == {"a", "b"}  # recall results intact


class TestReinforceTelemetry:
    """Issue #1069: the pure per-recall reinforce summary that makes enabling and any
    popularity-bias regression observable per context (structlog, no metrics backend)."""

    def _t(self, **kw):
        kw.setdefault("order_before", [])
        kw.setdefault("order_after", [])
        kw.setdefault("factors", {})
        kw.setdefault("zero_adoption_ids", set())
        kw.setdefault("top_k", 10)
        return MemoryService._reinforce_telemetry(**kw)

    def test_no_reorder_when_order_identical(self):
        t = self._t(order_before=["a", "b"], order_after=["a", "b"], factors={"a": 1.0, "b": 1.0})
        assert t["reordered"] is False
        assert t["top1_changed"] is False
        assert t["candidates"] == 2

    def test_detects_reorder_and_top1_change(self):
        t = self._t(order_before=["a", "b"], order_after=["b", "a"], factors={"a": 0.9, "b": 1.1})
        assert t["reordered"] is True
        assert t["top1_changed"] is True

    def test_reorder_without_top1_change(self):
        # Lower ranks shuffle but the head is stable → reordered, not top1_changed.
        t = self._t(
            order_before=["a", "b", "c"],
            order_after=["a", "c", "b"],
            factors={"a": 1.0, "b": 0.95, "c": 1.05},
        )
        assert t["reordered"] is True
        assert t["top1_changed"] is False

    def test_factor_distribution(self):
        t = self._t(
            order_before=["a", "b", "c"],
            order_after=["a", "b", "c"],
            factors={"a": 1.1, "b": 1.0, "c": 0.9},
        )
        assert abs(t["factor_min"] - 0.9) < 1e-9
        assert abs(t["factor_max"] - 1.1) < 1e-9
        assert abs(t["factor_mean"] - 1.0) < 1e-9
        assert t["boosted"] == 1
        assert t["demoted"] == 1

    def test_zero_adoption_surfacing_counted_within_topk_only(self):
        # z and w are both zero-adoption, but only z is inside the user-visible top-2.
        t = self._t(
            order_before=["z", "a", "w"],
            order_after=["z", "a", "w"],
            factors={"z": 1.03, "a": 1.0, "w": 1.03},
            zero_adoption_ids={"z", "w"},
            top_k=2,
        )
        assert t["zero_adoption_in_topk"] == 1
        assert t["topk"] == 2

    def test_empty_pool_is_safe(self):
        t = self._t()
        assert t["candidates"] == 0
        assert t["reordered"] is False
        assert t["top1_changed"] is False
        assert t["factor_min"] == 1.0
        assert t["factor_max"] == 1.0
        assert t["factor_mean"] == 1.0
        assert t["zero_adoption_in_topk"] == 0
        assert t["topk"] == 0


class TestExploreAccessStats:
    """Issue #644: explore() bumps access_count / last_used_at on returned memories
    consistent with recall() and reference()."""

    @pytest.fixture
    def service(self):
        return MemoryService(MagicMock())

    @pytest.mark.asyncio
    async def test_explore_bumps_seed_when_seed_not_in_graph(self, service):
        """Path A: has_node() returns False → only seed is bumped, then return."""
        # #1834: the seed context's privacy is read with the real session; the
        # mocked one cannot be awaited, so answer "shared" (per-account graph).
        service._is_private_context = AsyncMock(return_value=False)
        from models.schemas import ExploreRequest

        seed_id = uuid4()
        workspace_id = uuid4()
        context_id = uuid4()

        mock_seed = MagicMock(
            id=seed_id,
            user_id="test_user",
            summary="Seed",
            context_summary=None,
            type="note",
            importance=0.5,
            scope="working",
            created_at=datetime.utcnow(),
            client="api",
            tags=[],
            context=None,
            workspace_id=workspace_id,
            context_id=context_id,
            deleted_at=None,
        )
        service.memory_repo.get = AsyncMock(return_value=mock_seed)
        service.memory_repo.update_access_stats = AsyncMock()
        service.db.commit = AsyncMock()

        with (
            patch("services.permission_service.PermissionService") as mock_perm_cls,
            patch("repositories.graph.GraphRepository") as mock_graph_repo_cls,
            patch("services.graph_service.GraphService") as mock_graph_service_cls,
        ):
            mock_perm = MagicMock()
            mock_perm.can_access_memory = AsyncMock(return_value=True)
            mock_perm_cls.return_value = mock_perm

            mock_graph_repo = MagicMock()
            mock_graph_repo.get_or_create = AsyncMock()
            mock_graph_repo_cls.return_value = mock_graph_repo

            mock_graph_service = MagicMock()
            mock_graph_service.has_node = AsyncMock(return_value=False)
            mock_graph_service_cls.return_value = mock_graph_service

            response = await service.explore(
                request=ExploreRequest(memory_id=seed_id, depth=2),
                user_id="test_user",
            )

        assert response.metadata.get("reason") == "seed_not_in_graph"
        assert response.related_memories == []

        # Only one update_access_stats call: for the seed, with client="api".
        service.memory_repo.update_access_stats.assert_awaited_once_with(seed_id, client="api")
        service.db.commit.assert_awaited()

    @pytest.mark.asyncio
    async def test_explore_soft_deleted_seed_raises_not_found(self, service):
        """#1316: a forgotten memory must not surface as an exploration seed
        (previously leaked its summary as seed_not_in_graph). repo.get()
        excludes tombstones by default and explore() must NOT opt in; the
        message must match the access-denied shape (no existence oracle)."""
        from models.schemas import ExploreRequest
        from utils.exceptions import NotFoundException

        seed_id = uuid4()
        # The real repo filters deleted_at IS NULL by default → None.
        service.memory_repo.get = AsyncMock(return_value=None)

        with pytest.raises(NotFoundException) as exc_info:
            await service.explore(
                request=ExploreRequest(memory_id=seed_id, depth=2),
                user_id="test_user",
            )

        # Uniform two-arg shape — and never the doubled "not found not found".
        assert str(exc_info.value) == f"Memory not found: {seed_id}"
        service.memory_repo.get.assert_awaited_once_with(seed_id)


@pytest.fixture
def point_writer_lock_free():
    """#2201: the post-commit delete's lock and live-owner look need a real
    session; here the lock is free and no live row owns the point. #2476: the
    queue INSERT before the commit needs one too; here it is a mock."""
    import contextlib

    @contextlib.asynccontextmanager
    async def free(self, point_deletes):
        yield list(point_deletes)

    with (
        patch.object(MemoryService, "_points_free_to_delete", free),
        patch("db.qdrant.delete_chunk_points", AsyncMock()),
        patch("services.deferred_point_deletes.queue_point_deletes", AsyncMock()),
    ):
        yield


@pytest.mark.usefixtures("point_writer_lock_free")
class TestAccessEventEmission:
    """#1286 item 2 (P0-5): update/patch/forget success-event emission.

    The emission lives in the service layer so REST and MCP get it for free
    (the writer stamps surface from the correlation contextvar and no-ops
    unless a verified AgentScope is set — these tests patch the writer, so
    they pin the CALL contract, not the writer's own gating).
    """

    @staticmethod
    def _memory_row(ws, ctx, mid):
        from datetime import datetime

        memory = MagicMock()
        memory.id = mid
        # #1829: an API-written memory's point id is its row id (point_id property).
        memory.summary_embedding_id = mid
        memory.point_id = mid
        memory.user_id = "author"
        memory.workspace_id = ws
        memory.context_id = ctx
        memory.deleted_at = None
        memory.summary = "s"
        memory.context_summary = None
        memory.content = "c"
        memory.details = None
        # A bare MagicMock attribute would read as a tool guardrail (the #1523
        # is_pinned trap) and route forget() through the editor gate.
        memory.is_tool_triggered = False
        memory.type = "note"
        memory.scope = "working"
        memory.importance = 0.5
        memory.tags = []
        memory.context = None
        memory.created_at = datetime(2026, 1, 1)
        memory.client = "test"
        memory.source_uri = None
        memory.source_type = None
        memory.source_ref = None
        return memory

    @pytest.mark.asyncio
    async def test_update_in_place_emits_update_event(self):
        service = MemoryService(MagicMock())
        ws, ctx, mid = uuid4(), uuid4(), uuid4()
        service.memory_repo.get = AsyncMock(return_value=self._memory_row(ws, ctx, mid))
        service.db.commit = AsyncMock()
        service.db.flush = AsyncMock()

        with (
            patch(
                "services.permission_service.PermissionService.can_access_memory",
                AsyncMock(return_value=True),
            ) as can_access,
            patch("services.memory_service.resolve_collection_name", AsyncMock(return_value="c")),
            patch("services.memory_service.update_memory_payload_in_qdrant", AsyncMock()),
            patch(
                "services.memory_access_event_writer.emit_memory_access_event", AsyncMock()
            ) as emit,
        ):
            res = await service.update_memory(
                UpdateMemoryRequest(memory_id=mid, tags=["x"]), "caller"
            )

        assert res.operation == "updated"
        emit.assert_awaited_once()
        kw = emit.await_args.kwargs
        assert kw["operation"] == "update"
        assert kw["outcome"] == "success"
        assert kw["workspace_id"] == ws
        assert kw["context_id"] == ctx
        assert kw["memory_id"] == mid
        assert kw["user_id"] == "caller"
        # #1286 deny-capture audit identity must reach the permission gate —
        # dropping it silently reverts deny rows for this op to log-only.
        perm_kw = can_access.await_args.kwargs
        assert perm_kw["operation"] == "update"
        assert perm_kw["memory_id"] == mid

    @pytest.mark.asyncio
    async def test_patch_memory_emits_update_event(self):
        # PATCH is the REST-side update surface (#439) — it must emit the
        # same operation="update" as MCP's _update_in_place (REST/MCP parity).
        service = MemoryService(MagicMock())
        ws, ctx, mid = uuid4(), uuid4(), uuid4()
        service.memory_repo.get = AsyncMock(return_value=self._memory_row(ws, ctx, mid))
        service.db.commit = AsyncMock()
        service.db.flush = AsyncMock()
        service._fetch_declared_link_refs = AsyncMock(return_value=([], False, [], False))

        with (
            patch(
                "services.permission_service.PermissionService.can_access_memory",
                AsyncMock(return_value=True),
            ),
            patch("services.memory_service.resolve_collection_name", AsyncMock(return_value="c")),
            patch("services.memory_service.update_memory_payload_in_qdrant", AsyncMock()),
            patch(
                "services.memory_access_event_writer.emit_memory_access_event", AsyncMock()
            ) as emit,
        ):
            await service.patch_memory(mid, PatchMemoryRequest(tags=["x"]), "caller")

        emit.assert_awaited_once()
        kw = emit.await_args.kwargs
        assert kw["operation"] == "update"
        assert kw["outcome"] == "success"
        assert kw["workspace_id"] == ws
        assert kw["memory_id"] == mid

    @pytest.mark.asyncio
    async def test_forget_by_id_falls_back_to_memory_row_workspace(self):
        # REST forget declares no context (#246): the isolation helper
        # resolves no workspace there. The emission must fall back to the
        # deleted row's own (hard-validated) workspace, not silently no-op.
        service = MemoryService(MagicMock())
        ws, ctx, mid = uuid4(), uuid4(), uuid4()
        service.memory_repo.get = AsyncMock(return_value=self._memory_row(ws, ctx, mid))
        service.memory_repo.update = AsyncMock()
        service.db.commit = AsyncMock()

        with (
            patch(
                "services.permission_service.PermissionService.can_access_memory",
                AsyncMock(return_value=True),
            ) as can_access,
            patch("services.memory_service.resolve_collection_name", AsyncMock(return_value="c")),
            patch("db.qdrant.delete_points_from_qdrant", AsyncMock()),
            patch("repositories.neural_edge.NeuralEdgeRepository") as edge_cls,
            patch(
                "services.memory_access_event_writer.emit_memory_access_event", AsyncMock()
            ) as emit,
        ):
            edge_cls.return_value.delete_node_edges = AsyncMock(return_value=0)
            res = await service.forget(ForgetRequest(memory_id=mid), "caller")

        assert res.deleted_count == 1
        emit.assert_awaited_once()
        kw = emit.await_args.kwargs
        assert kw["operation"] == "forget"
        assert kw["outcome"] == "success"
        assert kw["workspace_id"] == ws
        assert kw["context_id"] == ctx
        assert kw["memory_id"] == mid
        assert kw["result_count"] == 1
        # #1286 deny-capture audit identity must reach the permission gate.
        perm_kw = can_access.await_args.kwargs
        assert perm_kw["operation"] == "forget"
        assert perm_kw["memory_id"] == mid

    @pytest.mark.asyncio
    async def test_forget_deletes_the_point_by_summary_embedding_id(self):
        """#1829: a resource-ingested memory's point id is uuid5(resource:doc:v),
        kept in summary_embedding_id — deleting by the row id missed it."""
        service = MemoryService(MagicMock())
        ws, ctx, mid, point_id = uuid4(), uuid4(), uuid4(), uuid4()
        row = self._memory_row(ws, ctx, mid)
        row.summary_embedding_id = point_id
        row.point_id = point_id
        service.memory_repo.get = AsyncMock(return_value=row)
        service.memory_repo.update = AsyncMock()
        service.db.commit = AsyncMock()
        # No other live row names the point.
        service.db.execute = AsyncMock(return_value=MagicMock(scalar=MagicMock(return_value=0)))

        with (
            patch(
                "services.permission_service.PermissionService.can_access_memory",
                AsyncMock(return_value=True),
            ),
            patch("services.memory_service.resolve_collection_name", AsyncMock(return_value="c")),
            patch("db.qdrant.delete_points_from_qdrant", AsyncMock()) as delete_point,
            patch("repositories.neural_edge.NeuralEdgeRepository") as edge_cls,
            patch("services.memory_access_event_writer.emit_memory_access_event", AsyncMock()),
        ):
            edge_cls.return_value.delete_node_edges = AsyncMock(return_value=0)
            res = await service.forget(ForgetRequest(memory_id=mid), "caller")

        assert res.deleted_count == 1
        delete_point.assert_awaited_once_with([str(point_id)], "c")

    @pytest.mark.asyncio
    async def test_forget_keeps_a_point_another_live_row_still_owns(self):
        """#1829: one document indexed into two contexts of one collection is ONE
        point for TWO rows; forgetting one row must not blind the other."""
        service = MemoryService(MagicMock())
        ws, ctx, mid, point_id = uuid4(), uuid4(), uuid4(), uuid4()
        row = self._memory_row(ws, ctx, mid)
        row.summary_embedding_id = point_id
        row.point_id = point_id
        service.memory_repo.get = AsyncMock(return_value=row)
        service.memory_repo.update = AsyncMock()
        service.db.commit = AsyncMock()
        service.db.execute = AsyncMock(return_value=MagicMock(scalar=MagicMock(return_value=1)))

        with (
            patch(
                "services.permission_service.PermissionService.can_access_memory",
                AsyncMock(return_value=True),
            ),
            patch("services.memory_service.resolve_collection_name", AsyncMock(return_value="c")),
            patch("db.qdrant.delete_points_from_qdrant", AsyncMock()) as delete_point,
            patch("repositories.neural_edge.NeuralEdgeRepository") as edge_cls,
            patch("services.memory_access_event_writer.emit_memory_access_event", AsyncMock()),
        ):
            edge_cls.return_value.delete_node_edges = AsyncMock(return_value=0)
            res = await service.forget(ForgetRequest(memory_id=mid), "caller")

        assert res.deleted_count == 1  # the row is still tombstoned
        delete_point.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_forget_by_id_records_the_rows_own_workspace_and_context(self):
        # #3236: a declared context (MCP always) does not filter a by-id
        # forget, so the row's own workspace and context win over it.
        service = MemoryService(MagicMock())
        ws_call, ws_row, ctx_call, ctx_row, mid = uuid4(), uuid4(), uuid4(), uuid4(), uuid4()
        mock_context = MagicMock(id=ctx_call, workspace_id=ws_call)
        service.context_service.get_context = AsyncMock(return_value=mock_context)
        service.memory_repo.get = AsyncMock(return_value=self._memory_row(ws_row, ctx_row, mid))
        service.memory_repo.update = AsyncMock()
        service.db.commit = AsyncMock()

        with (
            patch(
                "services.permission_service.PermissionService.can_access_memory",
                AsyncMock(return_value=True),
            ),
            patch(
                "services.permission_service.PermissionService.ensure_memory_write_role",
                AsyncMock(),
            ),
            patch("services.memory_service.resolve_collection_name", AsyncMock(return_value="c")),
            patch("db.qdrant.delete_points_from_qdrant", AsyncMock()),
            patch("repositories.neural_edge.NeuralEdgeRepository") as edge_cls,
            patch(
                "services.memory_access_event_writer.emit_memory_access_event", AsyncMock()
            ) as emit,
        ):
            edge_cls.return_value.delete_node_edges = AsyncMock(return_value=0)
            res = await service.forget(
                ForgetRequest(memory_id=mid), "caller", current_context_id=ctx_call
            )

        assert res.deleted_count == 1
        kw = emit.await_args.kwargs
        assert (kw["workspace_id"], kw["context_id"]) == (ws_row, ctx_row)

    @pytest.mark.asyncio
    async def test_forget_denied_by_id_emits_no_success_event(self):
        # The silent-filter deny (empty success-shaped response) must not
        # produce a success audit row. #3165: the silent return writes the
        # request's one deny row (the gate's own is mocked away here).
        service = MemoryService(MagicMock())
        ws, ctx, mid = uuid4(), uuid4(), uuid4()
        service.memory_repo.get = AsyncMock(return_value=self._memory_row(ws, ctx, mid))

        with (
            patch(
                "services.permission_service.PermissionService.can_access_memory",
                AsyncMock(return_value=False),
            ),
            patch(
                "services.memory_access_event_writer.emit_memory_access_event", AsyncMock()
            ) as emit,
        ):
            res = await service.forget(ForgetRequest(memory_id=mid), "caller")

        assert res.deleted_count == 0
        emit.assert_awaited_once()
        kw = emit.await_args.kwargs
        assert kw["outcome"] == "denied"
        assert kw["extra_metadata"] == {"requested_memory_id": str(mid), "access": "write"}

    @pytest.mark.asyncio
    async def test_forget_by_query_multi_row_metadata_contract(self):
        # #1286 review finding: plural deletes must NOT stamp a single
        # authoritative memory_id — the ids ride event_metadata (capped at
        # MAX_METADATA_MEMORY_IDS) with result_count carrying the total.
        from types import SimpleNamespace

        service = MemoryService(MagicMock())
        ws, ctx = uuid4(), uuid4()
        ids = [uuid4(), uuid4()]
        rows = {mid: self._memory_row(ws, ctx, mid) for mid in ids}
        service.context_service.get_context = AsyncMock(
            return_value=MagicMock(id=ctx, workspace_id=ws)
        )
        service.recall = AsyncMock(
            return_value=SimpleNamespace(
                results=[SimpleNamespace(memory_id=m) for m in ids],
                # #1515: forget() refuses a degraded candidate set; a healthy
                # search reports None here.
                degraded=None,
                degraded_reason=None,
            )
        )
        service.memory_repo.get = AsyncMock(side_effect=lambda m: rows.get(m))
        service.memory_repo.update = AsyncMock()
        service.db.commit = AsyncMock()

        with (
            patch(
                "services.permission_service.PermissionService.ensure_memory_write_role",
                AsyncMock(),
            ),
            patch("services.memory_service.resolve_collection_name", AsyncMock(return_value="c")),
            patch("db.qdrant.delete_points_from_qdrant", AsyncMock()),
            patch("repositories.neural_edge.NeuralEdgeRepository") as edge_cls,
            patch(
                "services.memory_access_event_writer.emit_memory_access_event", AsyncMock()
            ) as emit,
        ):
            edge_cls.return_value.delete_node_edges = AsyncMock(return_value=0)
            res = await service.forget(
                ForgetRequest(query="q", k=10), "caller", current_context_id=ctx
            )

        assert res.deleted_count == 2
        emit.assert_awaited_once()
        kw = emit.await_args.kwargs
        assert kw["memory_id"] is None  # plural: no single authoritative id
        assert kw["result_count"] == 2
        assert kw["extra_metadata"]["memory_ids"] == [str(m) for m in ids]


@pytest.mark.usefixtures("point_writer_lock_free")
class TestForgetDeletesThePointAfterTheCommit:
    """#2201: the vector store follows Postgres. A point deleted before the
    commit was lost for good when the commit never landed (a cancellation at
    the forget batch deadline, a failed commit): a live row without its
    vector. After the commit a cancellation or a failed delete only leaves a
    tombstone's point, which is no hit and which the orphan sweep removes."""

    @staticmethod
    def _service(rows, order):
        service = MemoryService(MagicMock())
        service.memory_repo.get = AsyncMock(side_effect=lambda m: rows.get(m))
        service.memory_repo.update = AsyncMock()

        async def commit():
            order.append("commit")

        service.db.commit = AsyncMock(side_effect=commit)
        return service

    @staticmethod
    def _patches(order, delete_point, *, real_queue=False):
        import contextlib

        async def emit(**kwargs):
            order.append("audit")

        async def queue(db, entries):
            order.append(("queue", *entries))

        stack = contextlib.ExitStack()
        if not real_queue:
            stack.enter_context(
                patch(
                    "services.deferred_point_deletes.queue_point_deletes",
                    AsyncMock(side_effect=queue),
                )
            )
        for target, mock in (
            (
                "services.permission_service.PermissionService.can_access_memory",
                AsyncMock(return_value=True),
            ),
            ("services.permission_service.PermissionService.ensure_memory_write_role", AsyncMock()),
            ("services.memory_service.resolve_collection_name", AsyncMock(return_value="c")),
            ("db.qdrant.delete_points_from_qdrant", delete_point),
            (
                "services.memory_access_event_writer.emit_memory_access_event",
                AsyncMock(side_effect=emit),
            ),
        ):
            stack.enter_context(patch(target, mock))
        edge_cls = stack.enter_context(patch("repositories.neural_edge.NeuralEdgeRepository"))
        edge_cls.return_value.delete_node_edges = AsyncMock(return_value=0)
        return stack

    @staticmethod
    def _row(mid=None):
        return TestAccessEventEmission._memory_row(uuid4(), uuid4(), mid or uuid4())

    @pytest.mark.asyncio
    async def test_by_id_commits_then_audits_then_deletes_the_point(self):
        row = self._row()
        order: list[str] = []
        service = self._service({row.id: row}, order)

        async def delete_point(points, collection):
            order.append(f"point:{points[0]}")

        with self._patches(order, AsyncMock(side_effect=delete_point)):
            res = await service.forget(ForgetRequest(memory_id=row.id), "caller")

        assert res.deleted_count == 1
        # #2476: the point is queued in the tombstone's transaction.
        assert order == [("queue", (row.id, row.id, "c")), "commit", "audit", f"point:{row.id}"]

    @pytest.mark.asyncio
    async def test_by_query_deletes_every_point_in_one_request_after_the_commit(self):
        ws, ctx = uuid4(), uuid4()
        ids = [uuid4(), uuid4()]
        rows = {m: TestAccessEventEmission._memory_row(ws, ctx, m) for m in ids}
        order: list[str] = []
        service = self._service(rows, order)
        service.context_service.get_context = AsyncMock(
            return_value=MagicMock(id=ctx, workspace_id=ws)
        )
        service.recall = AsyncMock(
            return_value=SimpleNamespace(
                results=[SimpleNamespace(memory_id=m) for m in ids],
                degraded=None,
                degraded_reason=None,
            )
        )

        async def delete_point(points, collection):
            order.append(tuple(points))

        with self._patches(order, AsyncMock(side_effect=delete_point)):
            res = await service.forget(
                ForgetRequest(query="q", k=10), "caller", current_context_id=ctx
            )

        assert res.deleted_count == 2
        assert order == [
            ("queue", *((m, m, "c") for m in ids)),
            "commit",
            "audit",
            tuple(str(m) for m in ids),
        ]

    @pytest.mark.asyncio
    async def test_a_batch_caller_gets_the_points_queued_not_deleted(self):
        row = self._row()
        order: list[str] = []
        service = self._service({row.id: row}, order)
        delete_point = AsyncMock()
        queue: list = []
        with self._patches(order, delete_point):
            await service.forget(ForgetRequest(memory_id=row.id), "caller", point_queue=queue)

        assert queue == [(row.id, row.id, "c")]
        delete_point.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_failed_point_delete_after_the_commit_fails_soft(self):
        """The row is a committed tombstone: forget succeeds, the failure is
        logged, and the orphan sweep removes the point later."""
        from utils.exceptions import QdrantError

        row = self._row()
        order: list[str] = []
        service = self._service({row.id: row}, order)
        failing = AsyncMock(side_effect=QdrantError("qdrant down"))
        with self._patches(order, failing), patch("services.memory_service.logger") as log:
            res = await service.forget(ForgetRequest(memory_id=row.id), "caller")

        assert res.deleted_count == 1
        failing.assert_awaited_once()
        log.warning.assert_any_call(
            "forget_point_delete_deferred", points=1, error_class="QdrantError"
        )

    @pytest.mark.asyncio
    async def test_a_stalled_point_delete_is_bounded_and_reports_the_delete(self):
        """A stall must neither hold the global lock past the bound nor turn a
        committed delete, by id or by query, into a tool timeout."""
        import asyncio

        row = self._row()
        order: list[str] = []
        service = self._service({row.id: row}, order)
        never = asyncio.Event()

        async def stall(points, collection):
            await never.wait()

        with (
            self._patches(order, AsyncMock(side_effect=stall)),
            patch("services.memory_service.FORGET_POINT_DELETE_TIMEOUT_SECONDS", 0.05),
        ):
            res = await asyncio.wait_for(
                service.forget(ForgetRequest(memory_id=row.id), "caller"), timeout=5
            )

        assert res.deleted_count == 1

    @pytest.mark.asyncio
    async def test_a_cancel_between_commit_and_point_delete_leaves_a_tombstone(self):
        """A cancel while the point delete stalls: the row is already committed
        as deleted, never a live row without its vector."""
        import asyncio

        row = self._row()
        order: list[str] = []
        service = self._service({row.id: row}, order)
        never = asyncio.Event()

        async def stall(points, collection):
            order.append("point-started")
            await never.wait()

        with self._patches(order, AsyncMock(side_effect=stall)), pytest.raises(TimeoutError):
            await asyncio.wait_for(
                service.forget(ForgetRequest(memory_id=row.id), "caller"), timeout=0.2
            )

        assert order == [("queue", (row.id, row.id, "c")), "commit", "audit", "point-started"]
        assert row.deleted_at is not None
        assert row.deleted_by == "caller"

    @pytest.mark.asyncio
    async def test_a_failed_commit_deletes_no_point(self):
        """The case the old order lost the vector: the commit raises, so the
        row stays live — and so must its point."""
        row = self._row()
        service = self._service({row.id: row}, [])
        delete_point = AsyncMock()
        service.db.commit = AsyncMock(side_effect=RuntimeError("commit failed"))
        with self._patches([], delete_point), pytest.raises(RuntimeError, match="commit failed"):
            await service.forget(ForgetRequest(memory_id=row.id), "caller")

        delete_point.assert_not_awaited()


class TestPointsFreeToDelete:
    """#2201: after forget's commit a point may have a live owner again — a
    session rollback / Sleep undo restoring the row, or a re-sync of the same
    document version (#1829). The delete runs under the point-writer lock taken
    exclusively on an isolated session, and only for points no live row names."""

    @staticmethod
    def _session(execute=None):
        session = MagicMock()
        session.execute = execute or AsyncMock()
        session.__aenter__ = AsyncMock(return_value=session)
        session.__aexit__ = AsyncMock(return_value=False)
        return session

    @pytest.mark.asyncio
    async def test_writers_holding_the_lock_leave_the_points_to_the_sweep(self):
        service = MemoryService(MagicMock())
        session = self._session()
        delete_point = AsyncMock()
        with (
            patch("db.base.isolated_session", return_value=session),
            patch(
                "db.point_writer_lock.try_exclude_point_writers", AsyncMock(return_value=False)
            ) as lock,
            patch("db.qdrant.delete_points_from_qdrant", delete_point),
            patch("db.qdrant.delete_chunk_points", AsyncMock()),
        ):
            await service.delete_forgotten_points([(uuid4(), uuid4(), "c")])
        lock.assert_awaited_once_with(session)
        session.execute.assert_not_awaited()
        delete_point.assert_not_awaited()
        session.__aexit__.assert_awaited_once()  # the session closes: lock released

    @pytest.mark.asyncio
    async def test_a_point_a_live_row_names_again_is_kept_and_the_rest_go_under_the_lock(self):
        service = MemoryService(MagicMock())
        restored, freed = (uuid4(), uuid4(), "c"), (uuid4(), uuid4(), "c")
        session = self._session(
            AsyncMock(return_value=MagicMock(scalars=MagicMock(return_value=[restored[1]])))
        )

        async def delete_point(points, collection):
            session.__aexit__.assert_not_awaited()  # still under the lock

        chunks = AsyncMock()
        with (
            patch("db.base.isolated_session", return_value=session),
            patch("db.point_writer_lock.try_exclude_point_writers", AsyncMock(return_value=True)),
            patch(
                "db.qdrant.delete_points_from_qdrant", AsyncMock(side_effect=delete_point)
            ) as deleted,
            patch("db.qdrant.delete_chunk_points", chunks),
        ):
            await service.delete_forgotten_points([restored, freed])
        deleted.assert_awaited_once_with([str(freed[1])], "c")
        chunks.assert_awaited_once_with([freed[0]], "c")
        sql = str(session.execute.await_args.args[0])
        assert "deleted_at IS NULL" in sql
        assert "summary_embedding_id" in sql
        session.__aexit__.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_a_failed_look_defers_and_never_touches_the_forget_session(self):
        db = MagicMock()
        service = MemoryService(db)
        session = self._session(AsyncMock(side_effect=RuntimeError("db")))
        delete_point = AsyncMock()
        with (
            patch("db.base.isolated_session", return_value=session),
            patch("db.point_writer_lock.try_exclude_point_writers", AsyncMock(return_value=True)),
            patch("db.qdrant.delete_points_from_qdrant", delete_point),
        ):
            await service.delete_forgotten_points([(uuid4(), uuid4(), "c")])
        delete_point.assert_not_awaited()
        session.__aexit__.assert_awaited_once()
        db.rollback.assert_not_called()
        db.execute.assert_not_called()

    @pytest.mark.asyncio
    async def test_nothing_queued_opens_no_session(self):
        service = MemoryService(MagicMock())
        with patch("db.base.isolated_session") as opened:
            await service.delete_forgotten_points([])
        opened.assert_not_called()


class TestFastPathDequeue:
    """#2476: forget queued each point in its tombstone's transaction; the
    post-commit delete removes the queue rows of what it handled — deleted, or
    kept for a live owner seen under the lock — and commits while it still
    holds the lock. Whatever it did not handle stays for the drain job."""

    @staticmethod
    def _session(owned=(), queued=()):
        rows = [SimpleNamespace(id=uuid4(), queued_at=MagicMock(name="queued_at")) for _ in queued]
        calls: list[str] = []

        async def execute(stmt, *args, **kwargs):
            sql = str(stmt)
            if sql.startswith("DELETE"):
                calls.append("dequeue")
                return MagicMock()
            if "deferred_point_deletes" in sql:
                calls.append("queued")
                return MagicMock(all=MagicMock(return_value=rows))
            calls.append("look")
            return MagicMock(scalars=MagicMock(return_value=list(owned)))

        session = MagicMock()
        session.execute = AsyncMock(side_effect=execute)

        async def commit():
            calls.append("commit")

        session.commit = AsyncMock(side_effect=commit)
        session.__aenter__ = AsyncMock(return_value=session)
        session.__aexit__ = AsyncMock(return_value=False)
        return session, calls, rows

    @staticmethod
    def _patches(session, lock_free=True, delete_point=None):
        import contextlib

        stack = contextlib.ExitStack()
        stack.enter_context(patch("db.base.isolated_session", return_value=session))
        stack.enter_context(
            patch(
                "db.point_writer_lock.try_exclude_point_writers",
                AsyncMock(return_value=lock_free),
            )
        )
        stack.enter_context(
            patch("db.qdrant.delete_points_from_qdrant", delete_point or AsyncMock())
        )
        stack.enter_context(patch("db.qdrant.delete_chunk_points", AsyncMock()))
        return stack

    @pytest.mark.asyncio
    async def test_deleted_and_kept_entries_leave_the_queue_under_the_lock(self):
        kept, freed = (uuid4(), uuid4(), "c"), (uuid4(), uuid4(), "c")
        session, calls, rows = self._session(owned=[kept[1]], queued=[kept, freed])
        deleted = AsyncMock()
        with self._patches(session, delete_point=deleted):
            await MemoryService(MagicMock()).delete_forgotten_points([kept, freed])

        deleted.assert_awaited_once_with([str(freed[1])], "c")
        assert calls == ["queued", "look", "dequeue", "commit"]
        dequeue_sql = session.execute.await_args_list[-1].args[0]
        compiled = dequeue_sql.compile()
        assert "deferred_point_deletes" in str(compiled)
        assert {pair[0] for pair in compiled.params["param_1"]} == {row.id for row in rows}
        session.__aexit__.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_a_busy_lock_leaves_the_rows_queued(self):
        session, calls, _ = self._session(queued=[(uuid4(), uuid4(), "c")])
        with self._patches(session, lock_free=False):
            await MemoryService(MagicMock()).delete_forgotten_points([(uuid4(), uuid4(), "c")])

        assert calls == []
        session.commit.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_failed_vector_delete_leaves_the_rows_queued(self):
        from utils.exceptions import QdrantError

        entry = (uuid4(), uuid4(), "c")
        session, calls, _ = self._session(queued=[entry])
        failing = AsyncMock(side_effect=QdrantError("qdrant down"))
        with self._patches(session, delete_point=failing):
            await MemoryService(MagicMock()).delete_forgotten_points([entry])

        assert calls == ["queued", "look"]
        session.commit.assert_not_awaited()
        session.__aexit__.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_a_timeout_after_the_delete_leaves_the_rows_queued(self):
        """The bound fires after the vector delete: re-deleting is idempotent,
        so the rows stay and the drain repeats it."""
        import asyncio

        entry = (uuid4(), uuid4(), "c")
        session, calls, _ = self._session(queued=[entry])
        never = asyncio.Event()

        async def stall_chunks(*args):
            await never.wait()

        with (
            self._patches(session),
            patch("db.qdrant.delete_chunk_points", AsyncMock(side_effect=stall_chunks)),
            patch("services.memory_service.FORGET_POINT_DELETE_TIMEOUT_SECONDS", 0.05),
        ):
            await MemoryService(MagicMock()).delete_forgotten_points([entry])

        assert calls == ["queued", "look"]
        session.commit.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_no_queue_row_found_commits_nothing(self):
        entry = (uuid4(), uuid4(), "c")
        session, calls, _ = self._session(queued=[])
        with self._patches(session):
            await MemoryService(MagicMock()).delete_forgotten_points([entry])

        assert calls == ["queued", "look"]
        session.commit.assert_not_awaited()


class TestForgetQueuesItsPoints:
    """#2476: the queue rows are written by forget's own session, before its
    commit — the tombstone and its retry land together or not at all."""

    @pytest.mark.asyncio
    async def test_the_insert_carries_the_rows_and_runs_before_the_commit(self):
        row = TestForgetDeletesThePointAfterTheCommit._row()
        order: list = []
        service = TestForgetDeletesThePointAfterTheCommit._service({row.id: row}, order)

        async def execute(stmt, *args, **kwargs):
            order.append(stmt)
            return MagicMock()

        service.db.execute = AsyncMock(side_effect=execute)
        with TestForgetDeletesThePointAfterTheCommit._patches([], AsyncMock(), real_queue=True):
            await service.forget(ForgetRequest(memory_id=row.id), "caller", point_queue=[])

        insert, commit = order
        assert commit == "commit"
        sql = str(insert)
        assert sql.startswith("INSERT INTO deferred_point_deletes")
        assert "ON CONFLICT ON CONSTRAINT uq_deferred_point_delete DO UPDATE" in sql
        params = insert.compile().params
        assert params["memory_id_m0"] == row.id
        assert params["point_id_m0"] == row.id
        assert params["collection_m0"] == "c"

    @pytest.mark.asyncio
    async def test_nothing_to_delete_queues_nothing(self):
        row = TestForgetDeletesThePointAfterTheCommit._row()
        order: list = []
        service = TestForgetDeletesThePointAfterTheCommit._service({row.id: row}, order)
        service.db.execute = AsyncMock()
        with (
            TestForgetDeletesThePointAfterTheCommit._patches(order, AsyncMock(), real_queue=True),
            patch.object(MemoryService, "_point_to_delete", AsyncMock(return_value=None)),
        ):
            await service.forget(ForgetRequest(memory_id=row.id), "caller")

        service.db.execute.assert_not_awaited()
        assert order == ["commit", "audit"]


@pytest.mark.usefixtures("point_writer_lock_free")
class TestForgetContextGate:
    """#2480: the context gate (``_get_context_isolation_params``) checks the
    caller against the context — membership, key-workspace confinement, the
    agent binding's context-level write gate, the member role — and nothing
    about the memory. A batch resolves it once and passes it to every id."""

    @staticmethod
    def _service(order):
        ws, ctx = uuid4(), uuid4()
        rows = {}
        for _ in range(3):
            row = TestAccessEventEmission._memory_row(ws, ctx, uuid4())
            rows[row.id] = row
        service = TestForgetDeletesThePointAfterTheCommit._service(rows, order)
        service._get_context_isolation_params = AsyncMock(  # type: ignore[method-assign]
            return_value=(MagicMock(), str(ws), str(ctx))
        )
        return service, ctx, list(rows)

    @pytest.mark.asyncio
    async def test_the_gate_is_forgets_write_gate(self):
        service, ctx, _ = self._service([])
        key_ws = uuid4()
        gate = await service.forget_context_gate("caller", ctx, key_workspace_id=key_ws)
        service._get_context_isolation_params.assert_awaited_once_with(
            "caller", ctx, access="write", key_workspace_id=key_ws, operation="forget"
        )
        assert (gate.user_id, gate.context_id, gate.key_workspace_id) == ("caller", ctx, key_ws)

    @pytest.mark.asyncio
    async def test_a_batch_runs_the_gate_once_for_all_its_ids(self):
        order: list = []
        service, ctx, ids = self._service(order)
        with TestForgetDeletesThePointAfterTheCommit._patches(order, AsyncMock()):
            gate = await service.forget_context_gate("caller", ctx)
            for mid in ids:
                res = await service.forget(
                    ForgetRequest(memory_id=mid),
                    "caller",
                    current_context_id=ctx,
                    point_queue=[],
                    context_gate=gate,
                )
                assert res.deleted_count == 1
        assert service._get_context_isolation_params.await_count == 1
        # The per-memory checks still run for every id.
        assert order.count("commit") == len(ids)

    @pytest.mark.asyncio
    async def test_without_a_gate_each_call_runs_it(self):
        order: list = []
        service, ctx, ids = self._service(order)
        with TestForgetDeletesThePointAfterTheCommit._patches(order, AsyncMock()):
            for mid in ids:
                await service.forget(
                    ForgetRequest(memory_id=mid), "caller", current_context_id=ctx, point_queue=[]
                )
        assert service._get_context_isolation_params.await_count == len(ids)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("field", ["user", "context", "key_scope", "agent_scope"])
    async def test_a_gate_resolved_for_another_call_is_refused(self, field):
        from auth.agent_scope import AgentScope, get_agent_scope, set_agent_scope

        order: list = []
        service, ctx, ids = self._service(order)
        assert get_agent_scope() is None
        gate = await service.forget_context_gate("caller", ctx)
        kwargs = {
            "user_id": "someone-else" if field == "user" else "caller",
            "current_context_id": uuid4() if field == "context" else ctx,
            "key_workspace_id": uuid4() if field == "key_scope" else None,
        }
        if field == "agent_scope":
            # Resolved without an agent credential, used under one: the
            # binding's context-level write gate never ran for this agent.
            set_agent_scope(AgentScope(agent_id=uuid4(), enforcement_mode="enforce"))
        try:
            with (
                TestForgetDeletesThePointAfterTheCommit._patches(order, AsyncMock()),
                pytest.raises(ValueError, match="context_gate"),
            ):
                await service.forget(ForgetRequest(memory_id=ids[0]), context_gate=gate, **kwargs)
        finally:
            set_agent_scope(None)
        assert "commit" not in order

    @pytest.mark.asyncio
    async def test_the_gate_records_the_agent_scope_it_ran_under(self):
        from auth.agent_scope import AgentScope, set_agent_scope

        order: list = []
        service, ctx, ids = self._service(order)
        scope = AgentScope(agent_id=uuid4(), enforcement_mode="enforce")
        set_agent_scope(scope)
        try:
            gate = await service.forget_context_gate("caller", ctx)
            assert gate.agent_scope == scope
            # The same request's scope: accepted.
            with TestForgetDeletesThePointAfterTheCommit._patches(order, AsyncMock()):
                res = await service.forget(
                    ForgetRequest(memory_id=ids[0]),
                    "caller",
                    current_context_id=ctx,
                    point_queue=[],
                    context_gate=gate,
                )
        finally:
            set_agent_scope(None)
        assert res.deleted_count == 1
        assert service._get_context_isolation_params.await_count == 1


def test_no_age_based_working_memory_cleanup_exists():
    """#3021: a memory is kept until its owner or writer deletes it. The
    working-memory cleanup that hard-deleted rows 30 days old is gone, with
    its repository query, so nothing can call it again."""
    from repositories.memory import MemoryRepository

    assert not hasattr(MemoryService, "cleanup_old_working_memories")
    assert not hasattr(MemoryRepository, "get_old_working_memories")


class TestFlooredUnscoredRerankCandidates:
    """#2084: a candidate the reranker could not score reaches the readers of
    ``hybrid_score`` — recall ``score`` and the co-activation activation — at
    or under the weakest scored row, as RerankerService floors it."""

    @staticmethod
    async def _reranked_pool():
        from services.reranker_service import RerankerService

        mems = [
            SimpleNamespace(
                id=uuid4(),
                context_id=uuid4(),
                summary=f"fact {i}",
                context_summary=None,
                content=None,
                type="fact",
                importance=0.5,
                confidence=0.5,
                scope="working",
                created_at=datetime(2026, 10, 1),
                updated_at=None,
                last_used_at=None,
                access_count=0,
                client="test",
                tags=[],
                context=None,
                details=None,  # #2330
                source_uri=None,
                source_type=None,
                version=1,
                supersede_candidate=None,
            )
            for i in range(4)
        ]
        # Hybrid scores far above the rerank scale for the unscored ones.
        candidates = [
            {
                "id": str(m.id),
                "score": h,
                "hybrid_score": h,
                "embedding": [1.0, 0.0],
                "payload": {"summary": m.summary},
            }
            for m, h in zip(mems, [0.9, 3.2, 0.7, 2.4], strict=True)
        ]
        provider = MagicMock(provider_name="self_hosted")
        provider.rerank = AsyncMock(
            return_value=[
                {"index": 0, "relevance_score": 0.6},
                {"index": 2, "relevance_score": 0.3},
                {"index": 1, "relevance_score": None},
                {"index": 3, "relevance_score": None},
            ]
        )
        reranker = RerankerService(MagicMock())
        reranker.get_active_provider = AsyncMock(return_value=provider)
        out = await reranker.rerank("q", candidates, "u", k=4)
        return out, {str(m.id): m for m in mems}

    @pytest.mark.asyncio
    async def test_recall_score_of_an_unscored_row_is_at_most_the_lowest_scored(self):
        out, memories = await self._reranked_pool()
        svc = MemoryService(MagicMock())
        svc._resolve_supersede_candidates = AsyncMock(return_value={})
        svc._recall_trusted_context_ids = AsyncMock(return_value=set())
        responses = await svc._recall_build_responses(
            RecallRequest(query="q", k=4),
            out,
            memories,
            shadow_map={},
            contradiction_map={},
            user_id="u",
        )
        scores = [r.score for r in responses]
        assert scores == pytest.approx([0.6, 0.3, 0.3, 0.3 * 2.4 / 3.2])
        assert all(s <= 0.3 for s in scores[2:])

    @pytest.mark.asyncio
    async def test_coactivation_uses_the_floored_score(self):
        from neural.config import NeuralMemoryConfig

        out, memories = await self._reranked_pool()
        captured: dict[str, float] = {}

        class _Stop(Exception):
            pass

        async def no_db():
            raise RuntimeError("no DB in this test")
            yield  # pragma: no cover

        def record_activation(user_id, activated_nodes, **kwargs):
            captured.update({n.node_id: n.activation for n in activated_nodes})
            raise _Stop

        tracker = MagicMock()
        tracker.load_from_redis = AsyncMock()
        tracker.record_activation = record_activation
        graph_repo = MagicMock()
        graph_repo.get_or_create = AsyncMock()
        with (
            patch(
                "services.memory_service.try_lock_graph_learning",
                AsyncMock(return_value=True),
            ),
            patch(
                "neural.config.NeuralMemoryConfig.from_db",
                AsyncMock(return_value=NeuralMemoryConfig()),
            ),
            patch("repositories.graph.GraphRepository", return_value=graph_repo),
            patch("services.graph_service.GraphService"),
            patch("neural.hebbian.HebbianLearner"),
            patch("db.base.get_db", no_db),
            patch("neural.co_activation.CoActivationTracker", return_value=tracker),
            pytest.raises(_Stop),
        ):
            await MemoryService(MagicMock())._recall_learn_on_session(
                MagicMock(),
                RecallRequest(query="q", k=4),
                out,
                memories,
                user_id="u",
                current_context_id=uuid4(),
                effective_workspace_id=uuid4(),
            )

        # top_k_coactivation=3: the two scored rows and the top unscored one.
        ids = [r["id"] for r in out[:3]]
        activations = [captured[str(memories[i].id)] for i in ids]
        assert activations == pytest.approx([0.6, 0.3, 0.3])

    @pytest.mark.asyncio
    async def test_edge_threshold_read_on_the_graph_session(self):
        """#3190: the edge-gate threshold is read under a SAVEPOINT of the
        learning session, never on a second pooled connection while that
        session holds its own."""
        from neural.config import NeuralMemoryConfig

        out, memories = await self._reranked_pool()
        opened: list[str] = []
        seen: list[object] = []

        class _Stop(Exception):
            pass

        async def recording_get_db():
            opened.append("get_db")
            yield MagicMock()

        def record_activation(user_id, activated_nodes, **kwargs):
            raise _Stop

        class _Repo:
            def __init__(self, db):
                seen.append(db)

            async def get_by_context(self, context_id):
                return SimpleNamespace(embedding_model="m")

        tracker = MagicMock()
        tracker.load_from_redis = AsyncMock()
        tracker.record_activation = record_activation
        graph_repo = MagicMock()
        graph_repo.get_or_create = AsyncMock()
        graph_db = MagicMock()
        savepoint = MagicMock()
        savepoint.__aenter__ = AsyncMock(return_value=savepoint)
        savepoint.__aexit__ = AsyncMock(return_value=False)
        graph_db.begin_nested = MagicMock(return_value=savepoint)
        resolve = AsyncMock(return_value=0.42)
        with (
            patch(
                "services.memory_service.try_lock_graph_learning",
                AsyncMock(return_value=True),
            ),
            patch(
                "neural.config.NeuralMemoryConfig.from_db",
                AsyncMock(return_value=NeuralMemoryConfig()),
            ),
            patch("repositories.graph.GraphRepository", return_value=graph_repo),
            patch("services.graph_service.GraphService"),
            patch("neural.hebbian.HebbianLearner"),
            patch("db.base.get_db", recording_get_db),
            patch("repositories.config_repository.ContextSearchConfigRepository", _Repo),
            patch("neural.calibration.resolve_edge_threshold", resolve),
            patch("neural.co_activation.CoActivationTracker", return_value=tracker),
            pytest.raises(_Stop),
        ):
            await MemoryService(MagicMock())._recall_learn_on_session(
                graph_db,
                RecallRequest(query="q", k=4),
                out,
                memories,
                user_id="u",
                current_context_id=uuid4(),
                effective_workspace_id=uuid4(),
            )

        assert opened == []
        assert seen == [graph_db]
        graph_db.begin_nested.assert_called_once()
        assert resolve.await_args.kwargs["db"] is graph_db
