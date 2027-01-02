"""HTTP/serialization tests for ``api/routes/analyses.py`` (Issue #496).

The full 4-stage gate behavior is covered by
``tests/api/test_analyses_quota_precedence.py``; this suite uses
``app.dependency_overrides`` to bypass the gate and focuses on:

- Route → service wiring (POST /preview returns the cost shape, GET /list
  paginates, GET /{run_id} 404s on unknown ids, DELETE soft-cancels).
- Pydantic response shape (``run_id``, ``status``, ``analysis_runs_today``).
- Context-boundary 404 on a context belonging to another workspace.
- Idempotent DELETE when the run is already terminal.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from api.main import app
from auth.analysis_gates import (
    require_memory_analysis_access,
    require_memory_analysis_read,
)
from db.base import get_db

# ============================================================================
# Test fixtures
# ============================================================================


_TEST_USER_ID = "test_user_analyses"
_TEST_WORKSPACE_ID = uuid4()
_TEST_CONTEXT_ID = uuid4()
_TEST_TZ = "Asia/Tokyo"


def _gate_payload() -> tuple[str, UUID, str]:
    return (_TEST_USER_ID, _TEST_WORKSPACE_ID, _TEST_TZ)


@pytest.fixture
def db_mock():
    """A MagicMock standing in for AsyncSession.

    Per-test ``execute`` side effects are configured inside each test;
    this fixture just supplies the bare object so the route handler's
    ``db.execute(...)`` calls don't AttributeError.
    """
    m = MagicMock()
    m.execute = AsyncMock()
    m.commit = AsyncMock()
    m.rollback = AsyncMock()
    m.refresh = AsyncMock()
    return m


@pytest.fixture
def client(db_mock):
    async def _override_write_gate():
        return _gate_payload()

    async def _override_read_gate():
        return _gate_payload()

    async def _override_db():
        yield db_mock

    app.dependency_overrides[require_memory_analysis_access] = _override_write_gate
    app.dependency_overrides[require_memory_analysis_read] = _override_read_gate
    app.dependency_overrides[get_db] = _override_db
    yield TestClient(app, raise_server_exceptions=False)
    app.dependency_overrides.clear()


def _scalar_one(value: Any) -> MagicMock:
    """Mock ``await db.execute(...)``'s ``.scalar_one_or_none()`` return."""
    res = MagicMock()
    res.scalar_one_or_none = MagicMock(return_value=value)
    res.scalar = MagicMock(return_value=value)
    return res


def _scalars_all(values: list) -> MagicMock:
    """Mock ``await db.execute(...).scalars().all()``."""
    res = MagicMock()
    scalars = MagicMock()
    scalars.all = MagicMock(return_value=values)
    res.scalars = MagicMock(return_value=scalars)
    return res


# ============================================================================
# POST /preview
# ============================================================================


def _pricing_row(unit_type: str, price: str) -> MagicMock:
    """A gpt-5-nano ``LLMPricing`` row as ``try_resolve_pricing_row`` reads it."""
    row = MagicMock()
    row.provider = "openai"
    row.model = "gpt-5-nano"
    row.unit_type = unit_type
    row.price_per_unit = Decimal(price)
    row.unit_denominator = 1_000_000
    row.effective_from = datetime(2026, 4, 28)
    return row


class TestPreview:
    def test_returns_cost_estimate_shape(self, client, db_mock):
        # Boundary check passes (Context exists in workspace) → memory count = 100.
        db_mock.execute.side_effect = [
            _scalar_one(_TEST_CONTEXT_ID),  # Context boundary
            _scalar_one(100),  # _count_filtered_memories
            _scalar_one(1),  # #1569 lane: an enabled OpenAI key exists → BYOK
            # #1570: the default model's pricing rows → priced estimate.
            _scalars_all(
                [_pricing_row("input_tokens", "0.2"), _pricing_row("output_tokens", "1.25")]
            ),
        ]
        response = client.post(
            f"/api/v1/contexts/{_TEST_CONTEXT_ID}/analyses/preview",
            json={},
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["memory_count"] == 100
        assert body["model_id"] == "gpt-5-nano"
        assert body["cluster_count_estimate"] >= 1
        assert body["estimated_cost_cents"] >= 1
        assert "input_tokens" in body["breakdown"]

    def test_preview_without_pricing_rows_returns_null_estimate(self, client, db_mock):
        """#1570: an unpriced default model → 200 with ``estimated_cost_cents: null``,
        not the 500 the run path raises for the missing FK row."""
        db_mock.execute.side_effect = [
            _scalar_one(_TEST_CONTEXT_ID),  # Context boundary
            _scalar_one(100),  # count_context_memories
            _scalar_one(1),  # #1569 lane: BYOK key exists
            _scalars_all([]),  # no llm_pricing rows for openai/gpt-5-nano
        ]
        response = client.post(
            f"/api/v1/contexts/{_TEST_CONTEXT_ID}/analyses/preview",
            json={},
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["estimated_cost_cents"] is None
        assert body["memory_count"] == 100
        assert body["cluster_count_estimate"] == 10

    def test_preview_prices_the_pinned_model(self, client, db_mock):
        """#1570: ``body.model_id`` picks the rate card exactly as ``start``
        does (``_resolve_pricing_row``), and the response names that model —
        a preview pinned to a custom model must not quote the default's price."""
        pinned = _pricing_row("input_tokens", "50")
        sibling = _pricing_row("output_tokens", "150")
        for row in (pinned, sibling):
            row.provider = "self_hosted"
            row.model = "my-llm"
        pinned.id = 42
        db_mock.execute.side_effect = [
            _scalar_one(_TEST_CONTEXT_ID),  # Context boundary
            _scalar_one(100),  # count_context_memories
            _scalar_one(1),  # #1569 lane: BYOK key exists
            _scalar_one(pinned),  # LLMPricing.id == 42
            _scalars_all([pinned, sibling]),  # its effective_from siblings
        ]
        response = client.post(
            f"/api/v1/contexts/{_TEST_CONTEXT_ID}/analyses/preview",
            json={"model_id": 42},
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["model_id"] == "my-llm"
        # 11 calls * (1500 in @ $50/M + 80 out @ $150/M) = $0.957 → 96 cents;
        # the default card (0.2 / 1.25) would have said 1 cent.
        assert body["estimated_cost_cents"] == 96

    def test_preview_refuses_pinned_model_on_managed_lane(self, client, db_mock):
        """#1569: on the managed lane a pinned ``model_id`` is the same 422
        ``start`` raises — the preview must not quote a rate card for a model
        the deployment's fixed lane will never call."""
        from services.analysis.llm_lane import managed_lane

        db_mock.execute.side_effect = [
            _scalar_one(_TEST_CONTEXT_ID),  # Context boundary
            _scalar_one(100),  # count_context_memories
        ]
        with patch(
            "services.analysis.llm_lane.try_resolve_analysis_lane",
            new=AsyncMock(return_value=managed_lane("self_hosted", "qwen3:8b")),
        ):
            response = client.post(
                f"/api/v1/contexts/{_TEST_CONTEXT_ID}/analyses/preview",
                json={"model_id": 42},
            )
        assert response.status_code == 422, response.text
        assert "model_id" in response.text
        assert "self_hosted/qwen3:8b" in response.text

    def test_preview_unknown_pinned_model_is_422(self, client, db_mock):
        """A ``model_id`` with no ``llm_pricing`` row is the client error
        ``start`` returns, not a silent fall-back to the default model."""
        db_mock.execute.side_effect = [
            _scalar_one(_TEST_CONTEXT_ID),  # Context boundary
            _scalar_one(100),  # count_context_memories
            _scalar_one(1),  # #1569 lane: BYOK key exists
            _scalar_one(None),  # no LLMPricing.id == 999
        ]
        response = client.post(
            f"/api/v1/contexts/{_TEST_CONTEXT_ID}/analyses/preview",
            json={"model_id": 999},
        )
        assert response.status_code == 422, response.text
        assert "model_id" in response.text

    def test_preview_rejects_over_cap_context(self, client, db_mock, monkeypatch):
        """#1244: preview 422s (naming the limit) instead of quoting a
        price for a run that start would refuse."""
        from config.settings import get_settings

        monkeypatch.setattr(get_settings(), "analysis_max_memory_count", 50)
        db_mock.execute.side_effect = [
            _scalar_one(_TEST_CONTEXT_ID),  # Context boundary
            _scalar_one(51),  # count_context_memories → over cap
        ]
        response = client.post(
            f"/api/v1/contexts/{_TEST_CONTEXT_ID}/analyses/preview",
            json={},
        )
        assert response.status_code == 422, response.text
        assert "50" in response.text
        assert "51" in response.text


@pytest.mark.parametrize("path", ["analyses/preview", "analyses"])
@pytest.mark.parametrize("other", [{}, {"tags": ["A"]}])
@pytest.mark.parametrize("value", [[["A", "B"], ["C"]], [], None])
def test_tag_groups_are_refused_and_never_ignored(client, db_mock, path, other, value):
    """Ignored, the run would analyze (and pay for) memories outside the groups."""
    with patch("api.routes.analyses.AnalysisOrchestrator") as orchestrator:
        response = client.post(
            f"/api/v1/contexts/{_TEST_CONTEXT_ID}/{path}", json={"tag_groups": value, **other}
        )
    assert response.status_code == 422, response.text
    assert "analyses do not take tag_groups" in response.text
    orchestrator.assert_not_called()
    db_mock.execute.assert_not_called()


# ============================================================================
# POST / (start)
# ============================================================================


class TestStartRun:
    def test_returns_202_with_run_id_on_success(self, client, db_mock):
        run_id = uuid4()
        started_at = datetime(2026, 5, 2, 0, 0, 0)
        # Boundary check passes; #1244 cap count under the limit;
        # orchestrator stub returns a fake row.
        db_mock.execute.side_effect = [
            _scalar_one(_TEST_CONTEXT_ID),
            _scalar_one(100),  # count_context_memories (run-size cap)
        ]

        fake_analysis = MagicMock(id=run_id, status="running", started_at=started_at)
        with (
            patch("api.routes.analyses.AnalysisOrchestrator") as orch_cls,
            patch(
                "api.routes.analyses.run_analysis_task",
                AsyncMock(),
            ),
        ):
            orch_cls.return_value.start = AsyncMock(return_value=fake_analysis)
            response = client.post(
                f"/api/v1/contexts/{_TEST_CONTEXT_ID}/analyses",
                json={},
            )
        assert response.status_code == 202, response.text
        body = response.json()
        assert body["run_id"] == str(run_id)
        assert body["status"] == "running"

    def test_404_on_foreign_context(self, client, db_mock):
        # Boundary check returns None → context_not_found.
        db_mock.execute.side_effect = [_scalar_one(None)]
        response = client.post(
            f"/api/v1/contexts/{_TEST_CONTEXT_ID}/analyses",
            json={},
        )
        assert response.status_code == 404

    def test_start_rejects_over_cap_before_creating_run(self, client, db_mock, monkeypatch):
        """#1244: over-cap context → 422 BEFORE orchestrator.start()
        creates any row (no quota slot consumed, no running row)."""
        from config.settings import get_settings

        monkeypatch.setattr(get_settings(), "analysis_max_memory_count", 50)
        db_mock.execute.side_effect = [
            _scalar_one(_TEST_CONTEXT_ID),  # Context boundary
            _scalar_one(51),  # count_context_memories → over cap
        ]
        with patch("api.routes.analyses.AnalysisOrchestrator") as orch_cls:
            orch_cls.return_value.start = AsyncMock()
            response = client.post(
                f"/api/v1/contexts/{_TEST_CONTEXT_ID}/analyses",
                json={},
            )
        assert response.status_code == 422, response.text
        assert "50" in response.text
        orch_cls.return_value.start.assert_not_called()


# ============================================================================
# GET / (list)
# ============================================================================


class TestListRuns:
    def test_returns_items_and_next_cursor(self, client, db_mock):
        db_mock.execute.side_effect = [_scalar_one(_TEST_CONTEXT_ID)]  # boundary

        run_id = uuid4()
        fake_run = MagicMock(
            id=run_id,
            workspace_id=_TEST_WORKSPACE_ID,
            context_id=_TEST_CONTEXT_ID,
            status="succeeded",
            triggered_by=_TEST_USER_ID,
            started_at=datetime(2026, 5, 2),
            finished_at=datetime(2026, 5, 2),
            input_count=10,
            cost_estimated_cents=5,
            cost_actual_cents=4,
            error=None,
            cancellation_reason=None,
        )
        with patch(
            "services.analysis.query_service.list_analyses",
            AsyncMock(return_value=([fake_run], "2026-05-01T00:00:00")),
        ):
            response = client.get(f"/api/v1/contexts/{_TEST_CONTEXT_ID}/analyses?limit=20")
        assert response.status_code == 200, response.text
        body = response.json()
        assert len(body["items"]) == 1
        assert body["items"][0]["run_id"] == str(run_id)
        assert body["next_cursor"] == "2026-05-01T00:00:00"


# ============================================================================
# GET /{run_id}
# ============================================================================


class TestGetRun:
    def test_returns_404_for_unknown_run(self, client, db_mock):
        db_mock.execute.side_effect = [_scalar_one(_TEST_CONTEXT_ID)]
        with patch(
            "services.analysis.query_service.get_analysis",
            AsyncMock(return_value=None),
        ):
            response = client.get(f"/api/v1/contexts/{_TEST_CONTEXT_ID}/analyses/{uuid4()}")
        assert response.status_code == 404

    def test_returns_404_when_run_belongs_to_different_context(self, client, db_mock):
        """Run exists in workspace but is bound to ANOTHER context."""
        db_mock.execute.side_effect = [_scalar_one(_TEST_CONTEXT_ID)]
        run_id = uuid4()
        fake_run = MagicMock(
            id=run_id,
            workspace_id=_TEST_WORKSPACE_ID,
            context_id=uuid4(),  # different context
            status="succeeded",
            triggered_by=_TEST_USER_ID,
            started_at=datetime(2026, 5, 2),
            finished_at=datetime(2026, 5, 2),
            input_count=10,
            cost_estimated_cents=5,
            cost_actual_cents=4,
            error=None,
            cancellation_reason=None,
        )
        with patch(
            "services.analysis.query_service.get_analysis",
            AsyncMock(return_value=fake_run),
        ):
            response = client.get(f"/api/v1/contexts/{_TEST_CONTEXT_ID}/analyses/{run_id}")
        assert response.status_code == 404


# ============================================================================
# GET /{run_id}/clusters (#497 list_run_clusters)
# ============================================================================


class TestListRunClusters:
    def test_returns_clusters_ordered_by_index(self, client, db_mock):
        """Happy path: existing run, non-empty cluster list."""
        run_id = uuid4()
        db_mock.execute.side_effect = [_scalar_one(_TEST_CONTEXT_ID)]
        fake_run = MagicMock(
            id=run_id,
            workspace_id=_TEST_WORKSPACE_ID,
            context_id=_TEST_CONTEXT_ID,
            status="succeeded",
        )
        fake_clusters = [
            MagicMock(
                cluster_index=0,
                label="Cluster A",
                description="first cluster",
                count=42,
                centroid_2d=[0.1, 0.2],
                representative_memory_ids=[uuid4(), uuid4()],
                property_stats={"top_tags": []},
                label_confidence=0.91,
            ),
            MagicMock(
                cluster_index=1,
                label="Cluster B",
                description=None,
                count=15,
                centroid_2d=[1.5, -0.4],
                representative_memory_ids=[],
                property_stats={},
                label_confidence=0.78,
            ),
        ]
        with (
            patch(
                "services.analysis.query_service.get_analysis",
                AsyncMock(return_value=fake_run),
            ),
            patch(
                "services.analysis.query_service.list_clusters",
                AsyncMock(return_value=fake_clusters),
            ),
        ):
            response = client.get(f"/api/v1/contexts/{_TEST_CONTEXT_ID}/analyses/{run_id}/clusters")
        assert response.status_code == 200, response.text
        body = response.json()
        assert len(body["items"]) == 2
        assert body["items"][0]["cluster_index"] == 0
        assert body["items"][0]["label"] == "Cluster A"
        assert body["items"][0]["centroid_2d"] == [0.1, 0.2]
        assert body["items"][1]["description"] is None

    def test_returns_empty_items_for_running_run(self, client, db_mock):
        """No 404 when the labeler has not produced clusters yet."""
        run_id = uuid4()
        db_mock.execute.side_effect = [_scalar_one(_TEST_CONTEXT_ID)]
        fake_run = MagicMock(
            id=run_id,
            workspace_id=_TEST_WORKSPACE_ID,
            context_id=_TEST_CONTEXT_ID,
            status="running",
        )
        with (
            patch(
                "services.analysis.query_service.get_analysis",
                AsyncMock(return_value=fake_run),
            ),
            patch(
                "services.analysis.query_service.list_clusters",
                AsyncMock(return_value=[]),
            ),
        ):
            response = client.get(f"/api/v1/contexts/{_TEST_CONTEXT_ID}/analyses/{run_id}/clusters")
        assert response.status_code == 200, response.text
        assert response.json()["items"] == []

    def test_404_when_run_belongs_to_another_context(self, client, db_mock):
        """Cross-context run lookup returns 404, not the foreign clusters."""
        run_id = uuid4()
        db_mock.execute.side_effect = [_scalar_one(_TEST_CONTEXT_ID)]
        foreign_run = MagicMock(
            id=run_id,
            workspace_id=_TEST_WORKSPACE_ID,
            context_id=uuid4(),  # different context
            status="succeeded",
        )
        with patch(
            "services.analysis.query_service.get_analysis",
            AsyncMock(return_value=foreign_run),
        ):
            response = client.get(f"/api/v1/contexts/{_TEST_CONTEXT_ID}/analyses/{run_id}/clusters")
        assert response.status_code == 404


# ============================================================================
# GET /{run_id}/positions (#497 list_run_positions)
# ============================================================================


class TestListRunPositions:
    def test_returns_position_rows(self, client, db_mock):
        run_id = uuid4()
        memory_a, memory_b = uuid4(), uuid4()
        db_mock.execute.side_effect = [_scalar_one(_TEST_CONTEXT_ID)]
        fake_run = MagicMock(
            id=run_id,
            workspace_id=_TEST_WORKSPACE_ID,
            context_id=_TEST_CONTEXT_ID,
            status="succeeded",
        )
        fake_positions = [
            {
                "memory_id": str(memory_a),
                "x": 1.23,
                "y": -0.45,
                "cluster_index": 0,
            },
            {
                "memory_id": str(memory_b),
                "x": 0.0,
                "y": 0.0,
                "cluster_index": 1,
            },
        ]
        with (
            patch(
                "services.analysis.query_service.get_analysis",
                AsyncMock(return_value=fake_run),
            ),
            patch(
                "services.analysis.query_service.list_positions",
                AsyncMock(return_value=fake_positions),
            ),
        ):
            response = client.get(
                f"/api/v1/contexts/{_TEST_CONTEXT_ID}/analyses/{run_id}/positions"
            )
        assert response.status_code == 200, response.text
        body = response.json()
        assert len(body["items"]) == 2
        assert body["items"][0]["memory_id"] == str(memory_a)
        assert body["items"][0]["x"] == 1.23
        assert body["items"][1]["cluster_index"] == 1

    def test_404_when_run_unknown(self, client, db_mock):
        run_id = uuid4()
        db_mock.execute.side_effect = [_scalar_one(_TEST_CONTEXT_ID)]
        with patch(
            "services.analysis.query_service.get_analysis",
            AsyncMock(return_value=None),
        ):
            response = client.get(
                f"/api/v1/contexts/{_TEST_CONTEXT_ID}/analyses/{run_id}/positions"
            )
        assert response.status_code == 404


# ============================================================================
# DELETE /{run_id} (soft cancel)
# ============================================================================


class TestCancelRun:
    def test_soft_cancels_running_run(self, client, db_mock):
        run_id = uuid4()
        fake_run = MagicMock(
            id=run_id,
            workspace_id=_TEST_WORKSPACE_ID,
            context_id=_TEST_CONTEXT_ID,
            status="running",
            triggered_by=_TEST_USER_ID,
            started_at=datetime(2026, 5, 2),
            finished_at=None,
            input_count=10,
            cost_estimated_cents=5,
            cost_actual_cents=None,
            error=None,
            cancellation_reason=None,
        )
        db_mock.execute.side_effect = [_scalar_one(_TEST_CONTEXT_ID)]
        with (
            patch(
                "services.analysis.query_service.get_analysis",
                AsyncMock(return_value=fake_run),
            ),
            patch(
                "api.routes.analyses.cancel_run_task",
                return_value=True,
            ) as mock_cancel,
        ):
            response = client.delete(f"/api/v1/contexts/{_TEST_CONTEXT_ID}/analyses/{run_id}")
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["status"] == "cancelled"
        assert body["cancellation_reason"] == "user"
        assert fake_run.status == "cancelled"
        assert fake_run.cancellation_reason == "user"
        # #1241: the locked re-check MUST be refresh(with_for_update=True) —
        # a plain locked SELECT would return the identity-mapped instance
        # with STALE attributes (see services/workspace_locks.py) and the
        # lock-loser would clobber the winner's committed terminal state.
        db_mock.refresh.assert_awaited_once_with(fake_run, with_for_update=True)
        # #1241: a confirmed cancel also stops the in-process compute.
        mock_cancel.assert_called_once_with(run_id)

    def test_cancel_lost_race_returns_actual_terminal_state(self, client, db_mock):
        """#1241: if persist_results wins the row lock and commits
        'succeeded' first, the locked re-check must NOT flip the run to
        cancelled (and must not cancel the finished task) — the response
        reports the actual terminal state.
        """
        run_id = uuid4()
        stale_run = MagicMock(
            id=run_id,
            workspace_id=_TEST_WORKSPACE_ID,
            context_id=_TEST_CONTEXT_ID,
            status="running",  # stale pre-lock read
            triggered_by=_TEST_USER_ID,
            started_at=datetime(2026, 5, 2),
            finished_at=None,
            input_count=10,
            cost_estimated_cents=5,
            cost_actual_cents=None,
            error=None,
            cancellation_reason=None,
        )
        db_mock.execute.side_effect = [_scalar_one(_TEST_CONTEXT_ID)]

        async def _refresh_reveals_success(instance, **kwargs):
            # Simulates the locked repopulating read: persist_results won
            # the lock and committed 'succeeded' — refresh(with_for_update)
            # overwrites the stale in-memory 'running'.
            instance.status = "succeeded"
            instance.finished_at = datetime(2026, 5, 2)
            instance.cost_actual_cents = 4

        db_mock.refresh = AsyncMock(side_effect=_refresh_reveals_success)
        with (
            patch(
                "services.analysis.query_service.get_analysis",
                AsyncMock(return_value=stale_run),
            ),
            patch(
                "api.routes.analyses.cancel_run_task",
                return_value=True,
            ) as mock_cancel,
        ):
            response = client.delete(f"/api/v1/contexts/{_TEST_CONTEXT_ID}/analyses/{run_id}")
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["status"] == "succeeded"
        assert stale_run.status == "succeeded"
        assert stale_run.cancellation_reason is None  # never clobbered
        mock_cancel.assert_not_called()

    def test_cancel_hard_deleted_run_returns_404(self, client, db_mock):
        """#1241: the run row vanished (context/workspace CASCADE) between
        the initial read and the locked refresh — 404, not a 200 with a
        stale 'running' body implying the cancel is still possible."""
        from sqlalchemy.orm.exc import ObjectDeletedError

        run_id = uuid4()
        stale_run = MagicMock(
            id=run_id,
            workspace_id=_TEST_WORKSPACE_ID,
            context_id=_TEST_CONTEXT_ID,
            status="running",
            triggered_by=_TEST_USER_ID,
            started_at=datetime(2026, 5, 2),
            finished_at=None,
            input_count=10,
            cost_estimated_cents=5,
            cost_actual_cents=None,
            error=None,
            cancellation_reason=None,
        )
        db_mock.execute.side_effect = [_scalar_one(_TEST_CONTEXT_ID)]
        db_mock.refresh = AsyncMock(
            side_effect=ObjectDeletedError(MagicMock(), "row deleted by CASCADE")
        )
        with patch(
            "services.analysis.query_service.get_analysis",
            AsyncMock(return_value=stale_run),
        ):
            response = client.delete(f"/api/v1/contexts/{_TEST_CONTEXT_ID}/analyses/{run_id}")
        assert response.status_code == 404, response.text

    def test_idempotent_when_already_terminal(self, client, db_mock):
        """Already-succeeded runs return 200 with current state, no flip."""
        db_mock.execute.side_effect = [_scalar_one(_TEST_CONTEXT_ID)]
        run_id = uuid4()
        fake_run = MagicMock(
            id=run_id,
            workspace_id=_TEST_WORKSPACE_ID,
            context_id=_TEST_CONTEXT_ID,
            status="succeeded",
            triggered_by=_TEST_USER_ID,
            started_at=datetime(2026, 5, 2),
            finished_at=datetime(2026, 5, 2),
            input_count=10,
            cost_estimated_cents=5,
            cost_actual_cents=4,
            error=None,
            cancellation_reason=None,
        )
        with patch(
            "services.analysis.query_service.get_analysis",
            AsyncMock(return_value=fake_run),
        ):
            response = client.delete(f"/api/v1/contexts/{_TEST_CONTEXT_ID}/analyses/{run_id}")
        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "succeeded"  # NOT flipped to cancelled
        assert fake_run.status == "succeeded"
