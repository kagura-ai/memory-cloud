"""Tests for Sleep Maintenance MCP tool handlers.

Issue #164: get_sleep_history, get_sleep_report, rollback_sleep_run.
"""

import contextlib
import json
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from mcp_server.tools.sleep import (
    _archive_restore,
    _merge_restore,
    _restores_tombstone,
    _shadow_merge,
    handle_get_sleep_history,
    handle_get_sleep_report,
    handle_rollback_sleep_run,
)
from services.sleep.prompts import EDGE_DISCOVERY_PROMPT_REVISION
from services.sleep.undo import ShadowEdgeRevert


@pytest.fixture(autouse=True)
def _report_context_authorized():
    """The handlers below run with the report's context authorized.

    Both tools authorize against the report's context before touching its
    actions; that gate has its own tests (``test_sleep_report_authz.py`` and
    ``tests/integration/test_sleep_report_authz_db.py``). Here it lets every
    request through, so these tests keep exercising what comes after it.
    """
    with (
        patch(
            "mcp_server.tools.sleep._authorize_report_read",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "mcp_server.tools.sleep._authorize_report_rollback",
            new=AsyncMock(return_value=None),
        ),
    ):
        yield


@pytest.fixture(autouse=True)
def _own_credential():
    """The handlers below run with the person's own credential (#3245): with
    another one ``get_sleep_report`` also counts the lane picker's actions it
    leaves out. That case has its own tests at the end of the file."""
    from mcp_server.auth import get_mcp_notice_eligible, set_mcp_notice_eligible

    before = get_mcp_notice_eligible()
    set_mcp_notice_eligible(True)
    try:
        yield
    finally:
        set_mcp_notice_eligible(before)


class _Savepoint:
    """``AsyncSession.begin_nested()`` double: an async context manager that
    records whether its block raised (#2065: every rollback undo runs in one)."""

    def __init__(self, log: list[bool]) -> None:
        self._log = log

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        self._log.append(exc_type is not None)
        return False


def _with_savepoints(db):
    """Give an AsyncMock session a working ``begin_nested``; ``db.savepoints``
    lists, per savepoint, whether it was rolled back."""
    db.savepoints = []
    db.begin_nested = MagicMock(side_effect=lambda: _Savepoint(db.savepoints))
    return db


@pytest.fixture(autouse=True)
def _point_writer_lock():
    """#1798: a restore takes the point-writer lock — one ``db.execute`` more
    than the mocked sessions in this module script."""
    with patch("mcp_server.tools.sleep.hold_point_writer_lock", new=AsyncMock()) as lock:
        yield lock


def _sleep_action(action_type, memory_id=None, target_id=None, details=None):
    action = MagicMock()
    action.action_type = action_type
    action.memory_id = memory_id
    action.target_id = target_id
    action.details = details
    return action


@pytest.mark.parametrize(
    ("action", "shadow", "merge", "archive"),
    [
        (_sleep_action("merge", uuid4(), uuid4(), {}), False, True, False),
        (_sleep_action("merge", uuid4(), uuid4(), None), False, True, False),
        (_sleep_action("merge", uuid4(), None, {}), False, False, False),
        (_sleep_action("merge", uuid4(), uuid4(), {"mode": "shadow"}), True, False, False),
        (_sleep_action("archive", uuid4(), None, {"mode": "tombstone"}), False, False, True),
        (_sleep_action("archive", None, None, {"mode": "tombstone"}), False, False, False),
        (_sleep_action("archive", uuid4(), None, {}), False, False, False),  # legacy
        (_sleep_action("create_edge", uuid4(), uuid4(), {}), False, False, False),
    ],
    ids=[
        "merge",
        "merge-no-details",
        "merge-no-target",
        "shadow-merge",
        "archive-tombstone",
        "archive-no-memory",
        "archive-legacy",
        "create-edge",
    ],
)
def test_tombstone_restore_predicates(action, shadow, merge, archive):
    """#2157: one definition for the rollback's lock, undo and prefetch."""
    assert _shadow_merge(action) is shadow
    assert _merge_restore(action) is merge
    assert _archive_restore(action) is archive
    assert _restores_tombstone(action) is (merge or archive)


class TestGetSleepHistory:
    """Test get_sleep_history MCP tool handler."""

    @pytest.fixture
    def user_id(self):
        return "test_user_123"

    @pytest.fixture
    def workspace_id(self):
        return uuid4()

    @pytest.fixture
    def context_id(self):
        return uuid4()

    def _mock_report(self, context_id, status="completed", source="sleep"):
        r = MagicMock()
        r.id = uuid4()
        r.context_id = context_id
        r.status = status
        r.source = source  # #2219
        r.started_at = datetime(2026, 4, 5, 2, 0, 0, tzinfo=UTC)
        r.completed_at = datetime(2026, 4, 5, 2, 3, 0, tzinfo=UTC)
        r.memories_processed = 45
        r.edges_created = 3
        r.memories_merged = 2
        r.memories_promoted = 5
        r.llm_calls_made = 4
        r.llm_tokens_used = 1200
        r.llm_call_failures = 0  # #1183
        return r

    def _setup_history_mocks(self, reports):
        """Set up mock DB for get_sleep_history (reports query + log)."""
        mock_db = AsyncMock()
        mock_reports_result = MagicMock()
        mock_reports_result.scalars.return_value.all.return_value = reports
        mock_log_result = MagicMock()
        mock_db.execute.side_effect = [mock_reports_result, mock_log_result]
        mock_db.commit = AsyncMock()
        return mock_db

    @pytest.mark.asyncio
    async def test_returns_history(self, user_id, workspace_id, context_id):
        report = self._mock_report(context_id)
        mock_db = self._setup_history_mocks([report])

        async def mock_get_db():
            yield mock_db

        mock_ctx = MagicMock()
        mock_ctx.id = context_id

        with (
            patch("db.base.get_db", new=mock_get_db),
            patch(
                "mcp_server.tools.sleep._resolve_context_for_read",
                new_callable=AsyncMock,
                return_value=mock_ctx,
            ),
        ):
            result = await handle_get_sleep_history(
                {"context_id": str(context_id)}, user_id, workspace_id
            )

        data = json.loads(result[0].text)
        assert data["status"] == "success"
        assert data["count"] == 1
        assert data["reports"][0]["status"] == "completed"
        assert data["reports"][0]["memories_processed"] == 45

    @pytest.mark.asyncio
    async def test_empty_history(self, user_id, workspace_id, context_id):
        mock_db = self._setup_history_mocks([])

        async def mock_get_db():
            yield mock_db

        mock_ctx = MagicMock()
        mock_ctx.id = context_id

        with (
            patch("db.base.get_db", new=mock_get_db),
            patch(
                "mcp_server.tools.sleep._resolve_context_for_read",
                new_callable=AsyncMock,
                return_value=mock_ctx,
            ),
        ):
            result = await handle_get_sleep_history(
                {"context_id": str(context_id)}, user_id, workspace_id
            )

        data = json.loads(result[0].text)
        assert data["status"] == "success"
        assert data["count"] == 0
        assert data["reports"] == []


class TestGetSleepHistorySource:
    """#2219: ``source`` (sleep | analysis | all), default ``sleep``."""

    async def _call(self, args, reports=()):
        context_id = uuid4()
        mock_db = AsyncMock()
        reports_result = MagicMock()
        reports_result.scalars.return_value.all.return_value = list(reports)
        mock_db.execute.side_effect = [reports_result, MagicMock()]
        mock_db.commit = AsyncMock()

        async def mock_get_db():
            yield mock_db

        mock_ctx = MagicMock()
        mock_ctx.id = context_id
        with (
            patch("db.base.get_db", new=mock_get_db),
            patch(
                "mcp_server.tools.sleep._resolve_context_for_read",
                new_callable=AsyncMock,
                return_value=mock_ctx,
            ),
        ):
            result = await handle_get_sleep_history(
                {"context_id": str(context_id), **args}, "test_user_123", uuid4()
            )
        return json.loads(result[0].text), mock_db

    @staticmethod
    def _query(mock_db) -> tuple[str, dict]:
        compiled = mock_db.execute.await_args_list[0].args[0].compile()
        return str(compiled), dict(compiled.params)

    def _report(self, source):
        return TestGetSleepHistory()._mock_report(uuid4(), source=source)

    @pytest.mark.asyncio
    async def test_default_lists_sleep_runs_only(self):
        data, mock_db = await self._call({}, [self._report("sleep")])

        assert data["status"] == "success"
        assert data["reports"][0]["source"] == "sleep"
        sql, params = self._query(mock_db)
        assert "sleep_reports.source =" in sql
        assert "sleep" in params.values()

    @pytest.mark.asyncio
    async def test_analysis_lists_analysis_rows(self):
        data, mock_db = await self._call({"source": "analysis"}, [self._report("analysis")])

        assert data["reports"][0]["source"] == "analysis"
        sql, params = self._query(mock_db)
        assert "sleep_reports.source =" in sql
        assert "analysis" in params.values()

    @pytest.mark.asyncio
    async def test_all_does_not_filter_on_source(self):
        data, mock_db = await self._call(
            {"source": "all"}, [self._report("sleep"), self._report("analysis")]
        )

        assert [r["source"] for r in data["reports"]] == ["sleep", "analysis"]
        sql, _ = self._query(mock_db)
        assert "sleep_reports.source =" not in sql

    @pytest.mark.asyncio
    async def test_unknown_source_is_refused_before_the_query(self):
        data, mock_db = await self._call({"source": "bogus"})

        assert data["status"] == "error"
        assert "source" in json.dumps(data)
        mock_db.execute.assert_not_awaited()


class TestGetSleepReport:
    """Test get_sleep_report MCP tool handler."""

    @pytest.fixture
    def user_id(self):
        return "test_user_123"

    @pytest.fixture
    def workspace_id(self):
        return uuid4()

    def _mock_report(self, report_id, user_id):
        r = MagicMock()
        r.id = report_id
        r.user_id = user_id
        r.context_id = uuid4()
        r.workspace_id = uuid4()
        r.status = "completed"
        r.source = "sleep"  # #2219
        r.started_at = datetime(2026, 4, 5, 2, 0, 0, tzinfo=UTC)
        r.completed_at = datetime(2026, 4, 5, 2, 3, 0, tzinfo=UTC)
        r.memories_processed = 10
        r.edges_created = 2
        r.memories_merged = 1
        r.memories_promoted = 3
        r.memories_flagged = 0
        r.llm_calls_made = 2
        r.llm_tokens_used = 500
        r.llm_call_failures = 0  # #1183
        r.embedding_calls_made = 0
        r.error_message = None
        r.edge_discovery_result = {"success": True}
        r.dedup_result = {"success": True}
        r.importance_result = None
        r.consolidation_result = None
        r.reindex_result = None
        r.merge_retention_result = None  # #1209
        return r

    def _mock_action(self, phase="edge_discovery", action_type="create_edge"):
        a = MagicMock()
        a.id = 1
        a.phase = phase
        a.action_type = action_type
        a.memory_id = uuid4()
        a.target_id = uuid4()
        a.details = {"edge_type": "related_to"}
        a.created_at = datetime(2026, 4, 5, 2, 1, 0, tzinfo=UTC)
        return a

    @pytest.mark.asyncio
    async def test_returns_report_with_actions(self, user_id, workspace_id):
        report_id = uuid4()
        report = self._mock_report(report_id, user_id)
        action = self._mock_action()

        mock_db = AsyncMock()
        # Query 1: SELECT sleep_reports
        mock_report_result = MagicMock()
        mock_report_result.scalar_one_or_none.return_value = report
        # Query 2: SELECT sleep_actions
        mock_actions_result = MagicMock()
        mock_actions_result.scalars.return_value.all.return_value = [action]
        # Query 3: _log_tool_usage
        mock_log_result = MagicMock()

        mock_db.execute.side_effect = [mock_report_result, mock_actions_result, mock_log_result]
        mock_db.commit = AsyncMock()

        async def mock_get_db():
            yield mock_db

        with patch("db.base.get_db", new=mock_get_db):
            result = await handle_get_sleep_report(
                {"report_id": str(report_id)}, user_id, workspace_id
            )

        data = json.loads(result[0].text)
        assert data["status"] == "success"
        assert data["action_count"] == 1
        assert data["report"]["status"] == "completed"
        assert data["actions"][0]["action_type"] == "create_edge"
        # #2547: the analysis-row note is absent on a Sleep run.
        assert "note" not in data

    @pytest.mark.asyncio
    async def test_analysis_report_explains_itself(self, user_id, workspace_id):
        """#2547: an analysis row says what it is and that nothing rolls back."""
        report_id = uuid4()
        report = self._mock_report(report_id, user_id)
        report.source = "analysis"

        mock_db = AsyncMock()
        mock_report_result = MagicMock()
        mock_report_result.scalar_one_or_none.return_value = report
        mock_actions_result = MagicMock()
        mock_actions_result.scalars.return_value.all.return_value = []
        mock_db.execute.side_effect = [mock_report_result, mock_actions_result, MagicMock()]
        mock_db.commit = AsyncMock()

        async def mock_get_db():
            yield mock_db

        with patch("db.base.get_db", new=mock_get_db):
            result = await handle_get_sleep_report(
                {"report_id": str(report_id)}, user_id, workspace_id
            )

        data = json.loads(result[0].text)
        assert data["status"] == "success"
        assert data["report"]["source"] == "analysis"
        assert data["actions"] == []
        assert data["action_count"] == 0
        note = data["note"]
        assert "Memory Analysis" in note
        assert "no Sleep actions" in note
        assert "rollback_sleep_run" in note

    @pytest.mark.asyncio
    async def test_report_not_found(self, user_id, workspace_id):
        mock_db = AsyncMock()
        mock_report_result = MagicMock()
        mock_report_result.scalar_one_or_none.return_value = None
        mock_db.execute.return_value = mock_report_result
        mock_db.rollback = AsyncMock()

        async def mock_get_db():
            yield mock_db

        with patch("db.base.get_db", new=mock_get_db):
            result = await handle_get_sleep_report(
                {"report_id": str(uuid4())}, user_id, workspace_id
            )

        data = json.loads(result[0].text)
        assert data["status"] == "error"
        assert data["error"] == "report_not_found"

    @pytest.mark.asyncio
    async def test_missing_report_id(self, user_id, workspace_id):
        result = await handle_get_sleep_report({}, user_id, workspace_id)
        data = json.loads(result[0].text)
        assert data["status"] == "error"
        assert data["error"] == "missing_required_fields"

    @pytest.mark.asyncio
    async def test_invalid_report_id(self, user_id, workspace_id):
        result = await handle_get_sleep_report({"report_id": "not-a-uuid"}, user_id, workspace_id)
        data = json.loads(result[0].text)
        assert data["status"] == "error"
        assert data["error"] == "invalid_report_id"

    @pytest.mark.asyncio
    async def test_get_sleep_report_includes_edge_discovery_metrics(self, user_id, workspace_id):
        """Issues #306 / #372: edge_discovery_result JSON column passes new
        metric keys through `_report_to_detail` to the MCP response untouched.

        Verifies that the JSON column contract — sleep_reports.details written
        by `execute()` → SQLAlchemy JSON serialize → `_report_to_detail` read —
        round-trips every documented metric key without filtering or reshaping.
        Covers the accept-side (#306) keys and the parallel reject-side
        (#372) `_rejected` suffix keys.
        """
        report_id = uuid4()
        report = self._mock_report(report_id, user_id)
        report.edge_discovery_result = {
            "success": True,
            "skipped": False,
            "skip_reason": None,
            "error": None,
            "llm_calls": 2,
            "memories_processed": 10,
            "details": {
                "sampled": 10,
                "candidates": 6,
                "filtered": 5,
                "edges_created": 3,
                "llm_accepted": 3,
                "llm_rejected": 2,
                "llm_call_failures": 0,
                "auto_accepted": 0,
                "edge_type_dist": {"related_to": 2, "depends_on": 1},
                "avg_confidence": 0.78,
                # PhD-review additions (#306 follow-up): 5-number summary +
                # sample size + imputation counter must also round-trip.
                "median_confidence": 0.80,
                "p25_confidence": 0.65,
                "p75_confidence": 0.92,
                "confidence_n": 3,
                "confidence_imputed": 0,
                "confidence_histogram": {
                    "0.0-0.5": 0,
                    "0.5-0.7": 1,
                    "0.7-0.85": 1,
                    "0.85-1.0": 1,
                },
                # #372: reject-side parallel metrics must round-trip identically.
                "avg_confidence_rejected": 0.42,
                "median_confidence_rejected": 0.40,
                "p25_confidence_rejected": 0.35,
                "p75_confidence_rejected": 0.50,
                "confidence_n_rejected": 2,
                "confidence_imputed_rejected": 0,
                "confidence_histogram_rejected": {
                    "0.0-0.5": 1,
                    "0.5-0.7": 1,
                    "0.7-0.85": 0,
                    "0.85-1.0": 0,
                },
                "llm_model": "gpt-5-nano",
                "prompt_revision": EDGE_DISCOVERY_PROMPT_REVISION,
            },
        }

        mock_db = AsyncMock()
        mock_report_result = MagicMock()
        mock_report_result.scalar_one_or_none.return_value = report
        mock_actions_result = MagicMock()
        mock_actions_result.scalars.return_value.all.return_value = []
        mock_log_result = MagicMock()
        mock_db.execute.side_effect = [mock_report_result, mock_actions_result, mock_log_result]
        mock_db.commit = AsyncMock()

        async def mock_get_db():
            yield mock_db

        with patch("db.base.get_db", new=mock_get_db):
            result = await handle_get_sleep_report(
                {"report_id": str(report_id)}, user_id, workspace_id
            )

        data = json.loads(result[0].text)
        assert data["status"] == "success"
        ed = data["report"]["edge_discovery_result"]["details"]
        # Every #306 metric key must reach the MCP response untouched.
        assert ed["llm_accepted"] == 3
        assert ed["llm_rejected"] == 2
        assert ed["llm_call_failures"] == 0
        assert ed["auto_accepted"] == 0
        assert ed["edge_type_dist"] == {"related_to": 2, "depends_on": 1}
        assert ed["avg_confidence"] == 0.78
        assert ed["confidence_histogram"] == {
            "0.0-0.5": 0,
            "0.5-0.7": 1,
            "0.7-0.85": 1,
            "0.85-1.0": 1,
        }
        assert ed["llm_model"] == "gpt-5-nano"
        # Track the constant rather than hardcoding "v1" so this test stays
        # green when EDGE_DISCOVERY_PROMPT_REVISION is bumped on prompt edits
        # (addresses Copilot review #371 finding, loop 5).
        assert ed["prompt_revision"] == EDGE_DISCOVERY_PROMPT_REVISION
        # PhD-review additions (#306 follow-up FB loop) — without these
        # assertions, a future filter/reshape regression in _report_to_detail
        # could silently drop the new keys.
        assert ed["median_confidence"] == 0.80
        assert ed["p25_confidence"] == 0.65
        assert ed["p75_confidence"] == 0.92
        assert ed["confidence_n"] == 3
        assert ed["confidence_imputed"] == 0
        # #372 reject-side parallel keys — dropping any of these from
        # `_report_to_detail` would silently hide half of the decision-
        # boundary signal that #372 was specifically filed to restore.
        assert ed["avg_confidence_rejected"] == 0.42
        assert ed["median_confidence_rejected"] == 0.40
        assert ed["p25_confidence_rejected"] == 0.35
        assert ed["p75_confidence_rejected"] == 0.50
        assert ed["confidence_n_rejected"] == 2
        assert ed["confidence_imputed_rejected"] == 0
        assert ed["confidence_histogram_rejected"] == {
            "0.0-0.5": 1,
            "0.5-0.7": 1,
            "0.7-0.85": 0,
            "0.85-1.0": 0,
        }


class TestRollbackSleepRun:
    """Test rollback_sleep_run MCP tool handler."""

    @pytest.fixture
    def user_id(self):
        return "test_user_123"

    @pytest.fixture
    def workspace_id(self):
        return uuid4()

    @pytest.mark.asyncio
    async def test_missing_report_id(self, user_id, workspace_id):
        result = await handle_rollback_sleep_run({}, user_id, workspace_id)
        data = json.loads(result[0].text)
        assert data["status"] == "error"
        assert data["error"] == "missing_required_fields"

    @pytest.mark.asyncio
    async def test_invalid_report_id(self, user_id, workspace_id):
        result = await handle_rollback_sleep_run({"report_id": "bad-uuid"}, user_id, workspace_id)
        data = json.loads(result[0].text)
        assert data["status"] == "error"
        assert data["error"] == "invalid_report_id"

    @pytest.mark.asyncio
    async def test_report_not_found(self, user_id, workspace_id):
        mock_db = AsyncMock()
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = None
        mock_db.execute.return_value = mock_result
        mock_db.rollback = AsyncMock()

        async def mock_get_db():
            yield mock_db

        with patch("db.base.get_db", new=mock_get_db):
            result = await handle_rollback_sleep_run(
                {"report_id": str(uuid4())}, user_id, workspace_id
            )

        data = json.loads(result[0].text)
        assert data["status"] == "error"
        assert data["error"] == "report_not_found"

    @pytest.mark.asyncio
    # "failed" is what a partial rollback leaves behind: a repeat is refused,
    # so it cannot undo the already-reversed actions a second time (#1684).
    @pytest.mark.parametrize("status", ["running", "failed"])
    async def test_cannot_rollback_non_completed(self, user_id, workspace_id, status):
        report_id = uuid4()
        report = MagicMock()
        report.id = report_id
        report.user_id = user_id
        report.status = status

        mock_db = AsyncMock()
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = report
        mock_db.execute.return_value = mock_result
        mock_db.rollback = AsyncMock()

        async def mock_get_db():
            yield mock_db

        with patch("db.base.get_db", new=mock_get_db):
            result = await handle_rollback_sleep_run(
                {"report_id": str(report_id)}, user_id, workspace_id
            )

        data = json.loads(result[0].text)
        assert data["status"] == "error"
        assert data["error"] == "invalid_status"
        assert status in data["message"]

    @pytest.mark.asyncio
    async def test_cannot_rollback_already_rolled_back(self, user_id, workspace_id):
        report_id = uuid4()
        report = MagicMock()
        report.id = report_id
        report.user_id = user_id
        report.status = "rolled_back"

        mock_db = AsyncMock()
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = report
        mock_db.execute.return_value = mock_result
        mock_db.rollback = AsyncMock()

        async def mock_get_db():
            yield mock_db

        with patch("db.base.get_db", new=mock_get_db):
            result = await handle_rollback_sleep_run(
                {"report_id": str(report_id)}, user_id, workspace_id
            )

        data = json.loads(result[0].text)
        assert data["status"] == "error"
        assert data["error"] == "invalid_status"
        assert "rolled_back" in data["message"]

    @pytest.mark.asyncio
    async def test_no_actions_to_rollback(self, user_id, workspace_id):
        report_id = uuid4()
        report = MagicMock()
        report.id = report_id
        report.user_id = user_id
        report.status = "completed"
        report.context_id = uuid4()

        mock_db = AsyncMock()
        # Query 1: SELECT report
        mock_report_result = MagicMock()
        mock_report_result.scalar_one_or_none.return_value = report
        # Query 2: SELECT actions (empty)
        mock_actions_result = MagicMock()
        mock_actions_result.scalars.return_value.all.return_value = []

        mock_db.execute.side_effect = [mock_report_result, mock_actions_result]
        mock_db.rollback = AsyncMock()

        async def mock_get_db():
            yield mock_db

        with (
            patch("db.base.get_db", new=mock_get_db),
            patch(
                "mcp_server.tools.sleep._authorize_report_rollback",
                new_callable=AsyncMock,
                return_value=None,
            ),
        ):
            result = await handle_rollback_sleep_run(
                {"report_id": str(report_id)}, user_id, workspace_id
            )

        data = json.loads(result[0].text)
        assert data["status"] == "error"
        assert data["error"] == "no_actions"


class TestRollbackRefusesAnalysisReports:
    """#2547: an analysis row (#2088) has no Sleep actions to roll back.

    The rollback used to treat it like a Sleep run: a completed analysis row
    passed the status check and answered ``no_actions`` ("may pre-date action
    recording"), a failed or cancelled one ``invalid_status``. It is now
    refused as what it is, after the context gate and before anything else.
    """

    @staticmethod
    def _report(source, status="completed"):
        report = MagicMock()
        report.id = uuid4()
        report.user_id = "test_user_123"
        report.status = status
        report.source = source
        report.context_id = uuid4()
        return report

    @staticmethod
    def _db(report, *more):
        mock_db = AsyncMock()
        report_result = MagicMock()
        report_result.scalar_one_or_none.return_value = report
        mock_db.execute.side_effect = [report_result, *more]
        mock_db.rollback = AsyncMock()
        return mock_db

    async def _call(self, mock_db, report):
        async def mock_get_db():
            yield mock_db

        with patch("db.base.get_db", new=mock_get_db):
            result = await handle_rollback_sleep_run(
                {"report_id": str(report.id)}, report.user_id, uuid4()
            )
        return json.loads(result[0].text)

    @pytest.mark.asyncio
    # A failed or cancelled analysis run writes its spend row too (#2088).
    @pytest.mark.parametrize("status", ["completed", "degraded", "failed", "cancelled"])
    async def test_analysis_report_is_refused_before_its_actions_are_read(self, status):
        report = self._report("analysis", status)
        mock_db = self._db(report)

        data = await self._call(mock_db, report)

        assert data["status"] == "error"
        assert data["error"] == "analysis_report"
        assert "no Sleep actions" in data["message"]
        assert "nothing to roll back" in data["message"]
        assert "get_sleep_history" in data["help"]
        # Only the report was read: no action query, no write, no commit.
        assert mock_db.execute.await_count == 1
        mock_db.commit.assert_not_awaited()
        assert report.status == status

    @pytest.mark.asyncio
    async def test_sleep_report_proceeds_to_its_actions(self):
        report = self._report("sleep")
        actions_result = MagicMock()
        actions_result.scalars.return_value.all.return_value = []
        mock_db = self._db(report, actions_result)

        data = await self._call(mock_db, report)

        # Past the source check: the actions were read (this run has none).
        assert data["error"] == "no_actions"
        assert mock_db.execute.await_count == 2

    @pytest.mark.asyncio
    async def test_the_context_gate_answers_first(self):
        """A caller who cannot reach the context learns nothing about the row."""
        report = self._report("analysis")
        mock_db = self._db(report)
        refusal = [MagicMock(text=json.dumps({"status": "error", "error": "report_not_found"}))]

        with patch(
            "mcp_server.tools.sleep._authorize_report_rollback",
            new=AsyncMock(return_value=refusal),
        ):
            data = await self._call(mock_db, report)

        assert data["error"] == "report_not_found"


class TestShadowMergeRollbackEdgeMismatch:
    """#1440: the edge-mismatch branch must log a warning, not fail the rollback.

    ``mcp_server.tools.sleep`` bound the STDLIB logger (``logging.getLogger``)
    while calling it with structlog-style kwargs, so this branch raised
    ``TypeError: Logger._log() got an unexpected keyword argument 'src_id'``.
    The per-action ``except`` swallowed it into ``rollback_summary["errors"]``,
    so an edge mismatch — a benign "log it and carry on" condition — was
    reported to the operator as ``partial_rollback``, the report was marked
    ``failed``, and the recorded reason was Python internals rather than the
    actual mismatch. Same bug class the comment at ``api/routes/auth.py:50``
    documents being fixed in PR #522.
    """

    @pytest.fixture
    def user_id(self):
        return "user-1440"

    @pytest.fixture
    def workspace_id(self):
        return uuid4()

    @staticmethod
    def _rollback_db_for_shadow_merge(report, action):
        """AsyncSession double that yields one shadow merge action (#1440)."""
        mock_report_result = MagicMock()
        mock_report_result.scalar_one_or_none.return_value = report
        mock_actions_result = MagicMock()
        mock_actions_result.scalars.return_value.all.return_value = [action]

        mock_db = AsyncMock()
        results = [mock_report_result, mock_actions_result]

        async def _execute(*_args, **_kwargs):
            if results:
                return results.pop(0)
            generic = MagicMock()
            generic.rowcount = 1
            generic.scalars.return_value.all.return_value = []
            generic.scalar_one_or_none.return_value = None
            return generic

        mock_db.execute.side_effect = _execute
        mock_db.rollback = AsyncMock()
        return _with_savepoints(mock_db)

    @pytest.mark.asyncio
    async def test_edge_mismatch_does_not_raise(self, user_id, workspace_id):
        report_id = uuid4()
        report = MagicMock()
        report.id = report_id
        report.user_id = user_id
        report.status = "completed"
        report.context_id = uuid4()

        # One shadow-mode merge action whose edge was ALREADY undone — the
        # benign half of what used to be a single `False` (#1450).
        action = MagicMock()
        action.action_type = "merge"
        action.memory_id = uuid4()
        action.target_id = uuid4()
        action.details = {"mode": "shadow", "prior_edge": None}

        mock_db = self._rollback_db_for_shadow_merge(report, action)

        async def mock_get_db():
            yield mock_db

        with (
            patch("db.base.get_db", new=mock_get_db),
            patch(
                "mcp_server.tools.sleep._authorize_report_rollback",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "services.sleep.undo.revert_shadow_merge_edge",
                new_callable=AsyncMock,
                return_value=ShadowEdgeRevert.ALREADY_UNDONE,
            ),
        ):
            result = await handle_rollback_sleep_run(
                {"report_id": str(report_id)}, user_id, workspace_id
            )

        data = json.loads(result[0].text)
        recorded_errors = data.get("rollback_summary", {}).get("errors", [])

        # The warning call itself must not become a rollback error.
        assert not any("Logger._log()" in e for e in recorded_errors), (
            f"the logger.warning(...) call raised instead of logging: {recorded_errors}"
        )
        # An edge mismatch is a degraded-but-successful rollback, not a failure.
        assert data.get("error") != "partial_rollback", (
            f"edge mismatch was misreported as a failed rollback: {data}"
        )
        assert recorded_errors == [], f"unexpected rollback errors: {recorded_errors}"
        # The mismatch is still not counted as a reversal.
        assert data["rollback_summary"]["merges_reversed"] == 0
        # …nor as something that could not be reversed (#1450).
        assert data["rollback_summary"]["merges_unreversible"] == 0

    @pytest.mark.asyncio
    async def test_retyped_edge_is_reported_not_silently_successful(self, user_id, workspace_id):
        """#1450: a merge the rollback could NOT reverse must reach the response.

        Before this, the retyped-edge case took the same log-and-continue path
        as "already undone", so the run answered ``status=success`` /
        ``errors=[]`` while the action had not been reversed — a zero counter was
        the only trace, and only for someone who thought to look.
        """
        report_id = uuid4()
        report = MagicMock()
        report.id = report_id
        report.user_id = user_id
        report.status = "completed"
        report.context_id = uuid4()

        action = MagicMock()
        action.action_type = "merge"
        action.memory_id = uuid4()
        action.target_id = uuid4()
        action.details = {"mode": "shadow", "prior_edge": None}

        mock_db = self._rollback_db_for_shadow_merge(report, action)

        async def mock_get_db():
            yield mock_db

        with (
            patch("db.base.get_db", new=mock_get_db),
            patch(
                "mcp_server.tools.sleep._authorize_report_rollback",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "services.sleep.undo.revert_shadow_merge_edge",
                new_callable=AsyncMock,
                return_value=ShadowEdgeRevert.BLOCKED_BY_NEWER_STATE,
            ),
        ):
            result = await handle_rollback_sleep_run(
                {"report_id": str(report_id)}, user_id, workspace_id
            )

        data = json.loads(result[0].text)
        summary = data["rollback_summary"]

        assert summary["merges_unreversible"] == 1
        assert summary["merges_reversed"] == 0
        # Visible in the response, not only in a log line.
        assert any("not reversed" in e for e in summary["errors"]), summary["errors"]
        assert data.get("error") == "partial_rollback", (
            f"an un-reversed merge was reported as a clean rollback: {data}"
        )


class TestRollbackActionDispatch:
    """#1456: the per-action dispatch, after if/elif became a handler table.

    The old chain fell through silently for any action_type it did not name,
    and the rewrite must keep that: ``undo_merge`` rows are written onto the
    SAME report by the per-merge undo path (services/sleep/undo.py), so a
    rollback run reads them back and MUST ignore them. Turning that silence
    into an error — or worse, into a handler lookup that raises — would make
    every report that had one memory individually undone un-rollbackable.
    """

    @staticmethod
    def _db(report, actions, extra=None):
        """AsyncSession double.

        ``extra`` is appended to the positional result queue, which the handler
        drains in order: report → actions → embedding config (report has a
        context) → workspace fallback (only when the report has no
        workspace_id) → re-embed prefetch. Pass results for the queries a given
        test needs to control; anything past the queue gets a permissive
        generic result.
        """
        report_result = MagicMock()
        report_result.scalar_one_or_none.return_value = report
        actions_result = MagicMock()
        actions_result.scalars.return_value.all.return_value = actions

        db = AsyncMock()
        queued = [report_result, actions_result, *(extra or [])]

        async def _execute(*_args, **_kwargs):
            if queued:
                return queued.pop(0)
            generic = MagicMock()
            generic.rowcount = 1
            generic.scalars.return_value.all.return_value = []
            generic.scalar_one_or_none.return_value = None
            return generic

        db.execute.side_effect = _execute
        db.rollback = AsyncMock()
        return _with_savepoints(db)

    @staticmethod
    def _action(action_type, **kw):
        a = MagicMock()
        a.action_type = action_type
        a.id = kw.pop("id", 1)
        a.memory_id = kw.pop("memory_id", uuid4())
        a.target_id = kw.pop("target_id", uuid4())
        a.details = kw.pop("details", {})
        return a

    async def _run(self, actions, user_id, workspace_id, extra=None):
        report_id = uuid4()
        report = MagicMock()
        report.id = report_id
        report.user_id = user_id
        report.status = "completed"
        report.context_id = uuid4()
        # Real UUIDs: the edge repository parses these, so a bare MagicMock
        # surfaces as "badly formed hexadecimal UUID string" inside a handler.
        report.workspace_id = uuid4()
        db = self._db(report, actions, extra)

        async def mock_get_db():
            yield db

        with (
            patch("db.base.get_db", new=mock_get_db),
            patch(
                "mcp_server.tools.sleep._authorize_report_rollback",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "mcp_server.tools.sleep._re_embed_to_qdrant",
                new_callable=AsyncMock,
                return_value=None,
            ),
        ):
            result = await handle_rollback_sleep_run(
                {"report_id": str(report_id)}, user_id, workspace_id
            )
        return json.loads(result[0].text)

    @pytest.fixture
    def user_id(self):
        return "user-1456"

    @pytest.fixture
    def workspace_id(self):
        return uuid4()

    @pytest.mark.asyncio
    async def test_unknown_action_type_is_skipped_not_an_error(self, user_id, workspace_id):
        """An ``undo_merge`` row must not fail the run or inflate any counter."""
        data = await self._run(
            [self._action("undo_merge", details={"undone_action_id": 7})],
            user_id,
            workspace_id,
        )

        assert data.get("error") != "partial_rollback", data
        summary = data["rollback_summary"]
        assert summary["errors"] == []
        assert all(
            summary[k] == 0
            for k in (
                "edges_deleted",
                "merges_reversed",
                "merges_unreversible",
                "importance_restored",
                "promotions_reversed",
                "importance_kept",
                "promotions_kept",
                "archives_restored",
                "chunks_requeued",
            )
        ), summary

    @pytest.mark.asyncio
    async def test_each_action_type_reaches_its_own_undoer(self, user_id, workspace_id):
        """Every non-merge counter moves exactly once, nothing bleeds across.

        ``merge`` is covered separately below — it needs the re-embed prefetch
        primed, and it is the branch most worth pinning on its own (review).
        """
        archived = MagicMock()
        archived.id = uuid4()
        actions = [
            self._action("create_edge", id=1),
            self._action("promote", id=2),
            self._action("archive", id=3, memory_id=archived.id, details={"mode": "tombstone"}),
            self._action("update_importance", id=4, details={"old_importance": 0.4}),
            # Unknown type mixed in — it must not disturb its neighbours.
            self._action("undo_merge", id=5),
        ]
        # #1520: an archive restore is real only when the tombstone row is
        # still there — prime the re-embed prefetch like the merge test does.
        # Queue after report/actions: embedding config, then the prefetch.
        cfg = MagicMock()
        cfg.scalar_one_or_none.return_value = None
        prefetch = MagicMock()
        prefetch.scalars.return_value.all.return_value = [archived]
        data = await self._run(actions, user_id, workspace_id, extra=[cfg, prefetch])

        summary = data["rollback_summary"]
        assert summary["errors"] == [], summary
        assert summary["edges_deleted"] == 1
        assert summary["promotions_reversed"] == 1
        assert summary["archives_restored"] == 1
        assert summary["importance_restored"] == 1
        assert summary["merges_reversed"] == 0

    @pytest.mark.asyncio
    async def test_archive_undo_on_missing_row_is_an_error_not_a_restore(
        self, user_id, workspace_id
    ):
        """#1520: before this fix the archive was a hard DELETE, so the undo's
        UPDATE matched zero rows and ``archives_restored`` was incremented
        anyway. A zero-row restore must be reported, never counted."""
        gone = MagicMock()
        gone.id = uuid4()
        actions = [self._action("archive", id=1, memory_id=gone.id, details={"mode": "tombstone"})]
        cfg = MagicMock()
        cfg.scalar_one_or_none.return_value = None
        prefetch = MagicMock()
        prefetch.scalars.return_value.all.return_value = [gone]
        update_result = MagicMock()
        update_result.rowcount = 0
        data = await self._run(actions, user_id, workspace_id, extra=[cfg, prefetch, update_result])

        summary = data["rollback_summary"]
        assert summary["archives_restored"] == 0
        assert len(summary["errors"]) == 1
        assert str(gone.id) in summary["errors"][0]
        assert "purged" in summary["errors"][0]  # a tombstone that is gone was purged

    @pytest.mark.asyncio
    async def test_legacy_archive_action_is_reported_as_hard_deleted(self, user_id, workspace_id):
        """An archive action recorded before tombstone archives carries no ``mode``:
        the row was hard-deleted, and the message must say so deterministically
        (no release number, no guess)."""
        gone = MagicMock()
        gone.id = uuid4()
        actions = [self._action("archive", id=1, memory_id=gone.id, details={})]
        cfg = MagicMock()
        cfg.scalar_one_or_none.return_value = None
        update_result = MagicMock()
        update_result.rowcount = 0
        # No lock and no prefetch: a legacy archive restores no tombstone.
        data = await self._run(actions, user_id, workspace_id, extra=[cfg, update_result])

        summary = data["rollback_summary"]
        assert summary["archives_restored"] == 0
        assert len(summary["errors"]) == 1
        assert "hard-deleted" in summary["errors"][0]
        assert "v0." not in summary["errors"][0]

    @pytest.mark.asyncio
    async def test_pinned_promotion_is_kept_not_demoted_and_not_an_error(
        self, user_id, workspace_id
    ):
        """#1523: the demote UPDATE carries the shared not-pinned predicate, so a
        row pinned after its promotion matches 0 rows. That is a by-design skip:
        counted under ``promotions_kept``, never ``promotions_reversed``, and NOT
        an ``errors`` entry — an error would flip the report to ``failed`` and
        make the whole run unretryable for something that is working as intended."""
        pinned = self._action("promote", id=1, memory_id=uuid4())
        cfg = MagicMock()
        cfg.scalar_one_or_none.return_value = None
        demote = MagicMock()
        demote.rowcount = 0  # WHERE ... AND delivery_mode != 'always' matched nothing
        data = await self._run([pinned], user_id, workspace_id, extra=[cfg, demote])

        summary = data["rollback_summary"]
        assert summary["promotions_reversed"] == 0
        assert summary["promotions_kept"] == 1
        assert summary["errors"] == []
        assert data.get("error") != "partial_rollback", data

    @pytest.mark.asyncio
    async def test_pinned_importance_is_kept_not_restored(self, user_id, workspace_id):
        """#1523: same contract for update_importance — a pinned (or forgotten)
        row keeps the importance its owner set; no Qdrant patch, no counter, no error."""
        action = self._action("update_importance", id=1, details={"old_importance": 0.4})
        cfg = MagicMock()
        cfg.scalar_one_or_none.return_value = None
        restore = MagicMock()
        restore.rowcount = 0
        restore.one_or_none.return_value = None  # #2065: the UPDATE returns the row
        qdrant = AsyncMock()
        with patch("db.qdrant.update_memory_payload_in_qdrant", qdrant):
            data = await self._run([action], user_id, workspace_id, extra=[cfg, restore])

        summary = data["rollback_summary"]
        assert summary["importance_restored"] == 0
        assert summary["importance_kept"] == 1
        assert summary["errors"] == []
        qdrant.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_importance_rollback_refuses_a_row_marked_as_a_guardrail(
        self, user_id, workspace_id
    ):
        """A row marked with details.tool_trigger after the run keeps the
        importance its author set (load_guardrails orders by it): the refusal is
        the UPDATE's own predicate — the same one the re-evaluation write uses —
        so a marking that lands between read and write still wins. Kept, not an
        error, exactly like the pinned case."""
        action = self._action("update_importance", id=1, details={"old_importance": 0.4})
        report_id = uuid4()
        report = MagicMock()
        report.id = report_id
        report.user_id = user_id
        report.status = "completed"
        report.context_id = uuid4()
        report.workspace_id = uuid4()
        cfg = MagicMock()
        cfg.scalar_one_or_none.return_value = None
        restore = MagicMock()
        restore.rowcount = 0
        restore.one_or_none.return_value = None  # #2065: the UPDATE returns the row  # WHERE ... AND details->'tool_trigger' IS NULL matched nothing
        db = self._db(report, [action], [cfg, restore])
        captured: list[str] = []
        original = db.execute.side_effect

        async def _capture(*args, **kwargs):
            if args:
                captured.append(str(args[0]))
            return await original(*args, **kwargs)

        db.execute.side_effect = _capture

        async def mock_get_db():
            yield db

        qdrant = AsyncMock()
        with (
            patch("db.base.get_db", new=mock_get_db),
            patch(
                "mcp_server.tools.sleep._authorize_report_rollback",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch("db.qdrant.update_memory_payload_in_qdrant", qdrant),
        ):
            result = await handle_rollback_sleep_run(
                {"report_id": str(report_id)}, user_id, workspace_id
            )
        data = json.loads(result[0].text)

        restore_sql = [s for s in captured if s.startswith("UPDATE memories") and "importance" in s]
        assert restore_sql, f"no importance restore issued; saw: {captured}"
        assert "memories.delivery_mode !=" in restore_sql[0]
        assert "memories.details[" in restore_sql[0] and "IS NULL" in restore_sql[0], (
            f"importance rollback is not guarded by the tool-trigger predicate: {restore_sql[0]}"
        )
        summary = data["rollback_summary"]
        assert summary["importance_restored"] == 0
        assert summary["importance_kept"] == 1
        assert summary["errors"] == []
        qdrant.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("exc", "cause"),
        [
            (RuntimeError("edge store unavailable"), "internal_error"),
            # #1684: driver / provider text — a DSN and a server path here —
            # never reaches the returned summary.
            (
                ConnectionError("postgresql://svc:hunter2@10.0.0.5/kagura via /srv/app/db.py"),
                "service_unavailable",
            ),
        ],
    )
    async def test_one_failing_action_does_not_abandon_the_rest(
        self, user_id, workspace_id, exc, cause
    ):
        """Per-action isolation: the loop keeps going and records the failure,
        by action, cause and correlation_id — the exception stays in the log."""
        boom = self._action("create_edge", id=1)
        ok = self._action("promote", id=2)

        report_id = uuid4()
        report = MagicMock()
        report.id = report_id
        report.user_id = user_id
        report.status = "completed"
        report.context_id = uuid4()
        report.workspace_id = uuid4()
        db = self._db(report, [boom, ok])

        async def mock_get_db():
            yield db

        class _ExplodingEdgeRepo:
            def __init__(self, _db):
                pass

            async def delete_edge(self, **_kw):
                raise exc

        with (
            patch("db.base.get_db", new=mock_get_db),
            patch(
                "mcp_server.tools.sleep._authorize_report_rollback",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch("repositories.neural_edge.NeuralEdgeRepository", new=_ExplodingEdgeRepo),
            patch("mcp_server.tools.sleep.logger") as log,
        ):
            result = await handle_rollback_sleep_run(
                {"report_id": str(report_id)}, user_id, workspace_id
            )

        data = json.loads(result[0].text)
        summary = data["rollback_summary"]
        # The failure is recorded by action, cause and correlation_id…
        assert summary["errors"] == [
            f"Action 1 (create_edge) failed: {cause} (correlation_id {data['correlation_id']})"
        ], summary
        # …and the following action still ran.
        assert summary["promotions_reversed"] == 1, summary
        # #2065: each undo ran in its own savepoint; only the failed one rolled back.
        assert db.savepoints == [True, False]
        assert data.get("error") == "partial_rollback"
        self._assert_partial_rollback_advice(data)
        # The exception text is in the log only.
        for fragment in (str(exc), "hunter2", "/srv/app"):
            assert fragment not in result[0].text
        event = log.warning.call_args_list[-1]
        assert event.args == ("rollback_action_failed",)
        assert event.kwargs["exc_info"] is exc
        assert event.kwargs["exc"] == str(exc)
        assert event.kwargs["correlation_id"] == data["correlation_id"]

    @staticmethod
    def _assert_partial_rollback_advice(data):
        """#1684 review: ``partial_rollback`` says what a repeat does. The
        report is now ``failed``, which the status check refuses (see
        ``test_cannot_rollback_non_completed``), so it is not retryable and
        ``help`` names the read instead of inviting a retry. The outcome is
        known — ``rollback_summary`` lists it — so there is no ``outcome``."""
        assert data["retryable"] is False
        assert "refused" in data["help"]
        assert "get_sleep_report" in data["help"]
        assert "retry" not in data["message"]
        assert "'failed'" in data["message"]
        assert "outcome" not in data

    async def _run_with_extra(self, actions, extra, user_id, workspace_id, patch_re_embed=True):
        report_id = uuid4()
        report = MagicMock()
        report.id = report_id
        report.user_id = user_id
        report.status = "completed"
        report.context_id = uuid4()
        report.workspace_id = uuid4()
        db = self._db(report, actions, extra)

        async def mock_get_db():
            yield db

        stack = [
            patch("db.base.get_db", new=mock_get_db),
            patch(
                "mcp_server.tools.sleep._authorize_report_rollback",
                new_callable=AsyncMock,
                return_value=None,
            ),
        ]
        re_embed = AsyncMock(return_value=None)
        if patch_re_embed:
            stack.append(patch("mcp_server.tools.sleep._re_embed_to_qdrant", new=re_embed))

        with contextlib.ExitStack() as es:
            for cm in stack:
                es.enter_context(cm)
            result = await handle_rollback_sleep_run(
                {"report_id": str(report_id)}, user_id, workspace_id
            )
        return json.loads(result[0].text), re_embed

    @pytest.mark.asyncio
    async def test_hard_merge_restores_the_loser_and_re_embeds(self, user_id, workspace_id):
        """#1456: the non-shadow merge branch — the one the mixed test omits.

        A restored loser must be un-deleted AND re-embedded: the merge hard-
        deleted its vector, so a row restored without a vector is invisible to
        every search path.
        """
        loser_id = uuid4()
        loser = MagicMock()
        loser.id = loser_id

        config_result = MagicMock()
        config_result.scalar_one_or_none.return_value = None  # no per-context config
        prefetch_result = MagicMock()
        prefetch_result.scalars.return_value.all.return_value = [loser]

        action = self._action("merge", id=1, target_id=loser_id, details={})
        data, re_embed = await self._run_with_extra(
            [action], [config_result, prefetch_result], user_id, workspace_id
        )

        summary = data["rollback_summary"]
        assert summary["errors"] == [], summary
        assert summary["merges_reversed"] == 1, summary
        re_embed.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_hard_merge_reports_a_purged_loser_instead_of_a_phantom_restore(
        self, user_id, workspace_id
    ):
        """#1209 semantics survive the extraction: a loser the retention policy
        purged is an ERROR, not a counted reversal. Reporting a restore that
        never happened is the failure mode this branch exists to prevent."""
        loser_id = uuid4()
        config_result = MagicMock()
        config_result.scalar_one_or_none.return_value = None
        prefetch_result = MagicMock()
        prefetch_result.scalars.return_value.all.return_value = []  # purged

        action = self._action("merge", id=1, target_id=loser_id, details={})
        data, re_embed = await self._run_with_extra(
            [action], [config_result, prefetch_result], user_id, workspace_id
        )

        summary = data["rollback_summary"]
        assert summary["merges_reversed"] == 0, summary
        assert any("not restorable" in e for e in summary["errors"]), summary
        assert any("sleep_merge_retention_days" in e for e in summary["errors"]), summary
        re_embed.assert_not_awaited()
        assert data.get("error") == "partial_rollback"
        self._assert_partial_rollback_advice(data)
        # No action raised, so there is no server failure to correlate.
        assert "correlation_id" not in data

    @pytest.mark.asyncio
    async def test_prefetch_is_scoped_to_the_caller(self, user_id, workspace_id):
        """#1460 review: the re-embed cache must not reach another user's rows.

        ``SleepAction.memory_id`` / ``target_id`` are plain UUID columns, not
        foreign keys, so a corrupted or tampered action can name any row. Every
        rollback WRITE is user-scoped already, but the archive undo re-embeds
        straight from this cache without re-checking — an unscoped prefetch
        would push another user's summary and content into the caller's Qdrant
        space.
        """
        captured = []

        report_id = uuid4()
        report = MagicMock()
        report.id = report_id
        report.user_id = user_id
        report.status = "completed"
        report.context_id = uuid4()
        report.workspace_id = uuid4()

        # A tombstone archive: a legacy one (no mode) has no row to prefetch.
        action = self._action("archive", id=1, details={"mode": "tombstone"})
        config_result = MagicMock()
        config_result.scalar_one_or_none.return_value = None
        lock_result = MagicMock()  # the point-writer lock: a tombstone restore
        prefetch_result = MagicMock()
        prefetch_result.scalars.return_value.all.return_value = []
        db = self._db(report, [action], [lock_result, config_result, prefetch_result])

        original = db.execute.side_effect

        async def _capture(*args, **kwargs):
            if args:
                captured.append(str(args[0]))
            return await original(*args, **kwargs)

        db.execute.side_effect = _capture

        async def mock_get_db():
            yield db

        with (
            patch("db.base.get_db", new=mock_get_db),
            patch(
                "mcp_server.tools.sleep._authorize_report_rollback",
                new_callable=AsyncMock,
                return_value=None,
            ),
        ):
            await handle_rollback_sleep_run({"report_id": str(report_id)}, user_id, workspace_id)

        prefetch_sql = [s for s in captured if "memories.id IN" in s]
        assert prefetch_sql, f"no prefetch query issued; saw: {captured}"
        assert "memories.user_id = " in prefetch_sql[0], (
            f"re-embed prefetch is not scoped to the caller: {prefetch_sql[0]}"
        )


class TestGetSleepReportPaging:
    """#1743: get_sleep_report pages the run's actions."""

    def _report(self):
        return TestGetSleepReport._mock_report(None, uuid4(), "u-1743")

    @staticmethod
    def _action(i, details_chars=50):
        a = MagicMock()
        a.id = i
        a.phase = "edge_discovery"
        a.action_type = "create_edge"
        a.memory_id = uuid4()
        a.target_id = uuid4()
        a.details = {"note": "x" * details_chars}
        a.created_at = datetime(2026, 4, 5, 2, 1, 0, tzinfo=UTC)
        return a

    async def _run(self, args, actions, total=None):
        mock_db = AsyncMock()
        report_result = MagicMock()
        report_result.scalar_one_or_none.return_value = self._report()
        actions_result = MagicMock()
        actions_result.scalars.return_value.all.return_value = actions
        count_result = MagicMock()
        count_result.scalar_one.return_value = total
        results = [report_result, actions_result]
        if total is not None:
            results.append(count_result)
        results.append(MagicMock())  # _log_tool_usage
        mock_db.execute.side_effect = results

        async def mock_get_db():
            yield mock_db

        with patch("db.base.get_db", new=mock_get_db):
            result = await handle_get_sleep_report(
                {"report_id": str(uuid4()), **args}, "u-1743", uuid4()
            )
        return json.loads(result[0].text), result[0].text, mock_db

    @pytest.mark.asyncio
    async def test_default_page_is_50_with_cursor_and_total(self):
        body, _, db = await self._run({}, [self._action(i) for i in range(1, 52)], total=120)
        stmt = db.execute.await_args_list[1].args[0]
        assert stmt._limit_clause.value == 51
        assert len(body["actions"]) == 50
        assert body["actions_has_more"] is True
        assert body["actions_next_cursor"] == "50"
        assert body["action_count"] == 120

    @pytest.mark.asyncio
    async def test_last_page_has_no_cursor(self):
        body, _, _ = await self._run(
            {"actions_cursor": "50"}, [self._action(i) for i in range(51, 61)], total=60
        )
        assert body["actions_has_more"] is False
        assert body["actions_next_cursor"] is None
        assert body["action_count"] == 60

    @pytest.mark.asyncio
    async def test_page_stops_at_the_budget(self):
        actions = [self._action(i, details_chars=3_000) for i in range(1, 30)]
        body, text, _ = await self._run({}, actions, total=29)
        assert 0 < len(body["actions"]) < 29
        assert body["actions_has_more"] is True
        assert body["actions_next_cursor"] == body["actions"][-1]["id"]
        assert len(text) <= 20_000

    @pytest.mark.asyncio
    async def test_one_huge_action_comes_back_with_details_omitted(self):
        body, text, _ = await self._run({}, [self._action(1, details_chars=90_000)])
        action = body["actions"][0]
        assert action["details_omitted"] is True
        assert action["details_total_chars"] > 90_000
        assert "details" not in action
        assert len(text) <= 20_000

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "extra",
        [{"actions_limit": "5"}, {"actions_cursor": "abc"}, {"max_chars": 1}],
    )
    async def test_bad_paging_arguments_are_refused(self, extra):
        result = await handle_get_sleep_report(
            {"report_id": str(uuid4()), **extra}, "u-1743", uuid4()
        )
        assert json.loads(result[0].text)["error"] == "validation_error"


def test_apply_supersede_actions_reach_their_undoer():
    """#3020: rollback_sleep_run reverses the links Sleep applied."""
    from mcp_server.tools.sleep import _UNDO_HANDLERS
    from services.sleep.supersede_apply import undo_apply_supersede

    assert _UNDO_HANDLERS["apply_supersede"] is undo_apply_supersede


# --- #3245: the lane picker's actions ---------------------------------------


def _lane_ctx():
    from mcp_server.tools.sleep import _RollbackCtx

    return _RollbackCtx(
        user_id="u1",
        ws_id="",
        ctx_id_str=str(uuid4()),
        collection_name="c",
        embedding_svc=None,
        memory_cache={},
        edge_repo=None,
    )


def test_the_lane_actions_dispatch_to_their_handlers() -> None:
    """A pick is undone; an eviction is left in place by design (#3245):
    putting a pick back would need the ledger, privacy, bindings and caps
    checked again, and the next pass may pick the row on its own."""
    from mcp_server.tools import sleep as sleep_tools
    from mcp_server.tools.sleep import (
        _UNDO_HANDLERS,
        NOT_UNDONE_ACTION_TYPES,
        _undo_lane_pick,
    )

    assert _UNDO_HANDLERS["lane_pick"] is _undo_lane_pick
    assert "lane_evict" not in _UNDO_HANDLERS
    assert NOT_UNDONE_ACTION_TYPES == {"purge", "undo_merge", "lane_evict", "bundle_drop"}
    assert not hasattr(sleep_tools, "_undo_lane_evict")


def test_the_rollback_description_says_an_eviction_is_left_in_place() -> None:
    """The tool text matches the code: an eviction is never reversed and no
    ``lane_evictions_reversed`` counter is ever returned."""
    from mcp_server.tools._definitions import get_tool_definitions

    (tool,) = [t for t in get_tool_definitions() if t["name"] == "rollback_sleep_run"]
    text = tool["description"]
    assert "lane_evict → left in place (lane_evictions_kept)" in text
    assert "lane_evictions_reversed" not in text
    assert "fact again" not in text


@pytest.mark.asyncio
async def test_a_pick_no_longer_held_is_kept() -> None:
    from mcp_server.tools.sleep import _undo_lane_pick

    db = MagicMock()
    db.scalar = AsyncMock(return_value=None)
    db.execute = AsyncMock()
    action = MagicMock(
        memory_id=uuid4(),
        report_id=uuid4(),
        details={"decision_id": str(uuid4()), "old_type": "preference"},
    )
    summary: dict = {"errors": []}
    await _undo_lane_pick(db, action, _lane_ctx(), summary)
    assert summary == {"errors": [], "lane_picks_kept": 1}
    db.execute.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(("lane_actions", "blob"), [(2, False), (0, True), (0, False)])
async def test_another_credential_gets_the_withheld_count(lane_actions, blob) -> None:
    """#3245: without the person's own credential the report comes without
    the lane picker's actions and blob, and with how many actions were left
    out whenever there was something to leave out (``LaneView``)."""
    from mcp_server.auth import set_mcp_notice_eligible
    from mcp_server.tools.sleep import handle_get_sleep_report

    set_mcp_notice_eligible(False)
    report = TestGetSleepReport()._mock_report(uuid4(), "u1")
    report.importance_result = {
        "rule_promoted": 1,
        **({"lane_select": {"picked": 1}} if blob else {}),
    }
    mock_db = AsyncMock()
    found = MagicMock()
    found.scalar_one_or_none.return_value = report
    actions = MagicMock()
    actions.scalars.return_value.all.return_value = []
    count = MagicMock()
    count.scalar.return_value = lane_actions
    mock_db.execute.side_effect = [found, actions, count, MagicMock()]
    mock_db.commit = AsyncMock()

    async def mock_get_db():
        yield mock_db

    with patch("db.base.get_db", new=mock_get_db):
        result = await handle_get_sleep_report({"report_id": str(report.id)}, "u1", uuid4())
    data = json.loads(result[0].text)
    assert data["status"] == "success", data
    assert data["report"]["importance_result"] == {"rule_promoted": 1}
    shown_sql = str(mock_db.execute.await_args_list[1].args[0])
    assert "sleep_actions.phase !=" in shown_sql
    if lane_actions or blob:
        assert data["withheld"]["lane_select_actions"] == lane_actions
    else:
        assert "withheld" not in data


@pytest.mark.asyncio
async def test_another_credential_cannot_roll_back_a_run_with_lane_actions() -> None:
    """#3245: refused before anything is undone; the report stays as it was."""
    from mcp_server.auth import set_mcp_notice_eligible
    from mcp_server.tools.sleep import handle_rollback_sleep_run

    set_mcp_notice_eligible(False)
    report = TestGetSleepReport()._mock_report(uuid4(), "u1")
    lane = TestGetSleepReport()._mock_action(phase="lane_select", action_type="lane_pick")
    other = TestGetSleepReport()._mock_action()
    mock_db = AsyncMock()
    found = MagicMock()
    found.scalar_one_or_none.return_value = report
    rows = MagicMock()
    rows.scalars.return_value.all.return_value = [lane, other]
    mock_db.execute.side_effect = [found, rows]

    async def mock_get_db():
        yield mock_db

    with (
        patch("db.base.get_db", new=mock_get_db),
        patch("services.sync_managed_guard.assert_context_mutable", new=AsyncMock()),
    ):
        result = await handle_rollback_sleep_run({"report_id": str(report.id)}, "u1", uuid4())
    data = json.loads(result[0].text)
    assert (data["status"], data["error"]) == ("error", "permission_denied"), data
    assert data["reason"] == "own_credential_required"
    assert mock_db.execute.await_count == 2
    assert report.status == "completed"
    mock_db.commit.assert_not_awaited()


def test_bundle_write_reaches_its_undoer_and_bundle_drop_is_not_undone():
    """#3245: rollback_sleep_run reverses a topic bundle a run wrote; a drop
    is left as it is (the bundle was not being served)."""
    from mcp_server.tools.sleep import _UNDO_HANDLERS, NOT_UNDONE_ACTION_TYPES
    from services.sleep.topic_bundle import undo_bundle_write

    assert _UNDO_HANDLERS["bundle_write"] is undo_bundle_write
    assert "bundle_drop" in NOT_UNDONE_ACTION_TYPES
    assert "bundle_drop" not in _UNDO_HANDLERS
    assert not NOT_UNDONE_ACTION_TYPES & set(_UNDO_HANDLERS)


def _topic_bundle_action_types(source: str) -> list[str | None]:
    """The ``action_type`` of every ``add_action`` call in ``source``, resolved
    as the undo-coverage guard resolves it: a string literal, or a
    module-level constant of the same file assigned one; ``None`` otherwise."""
    import ast

    tree = ast.parse(source)
    constants = {
        target.id: node.value.value
        for node in tree.body
        if isinstance(node, ast.Assign)
        and isinstance(node.value, ast.Constant)
        and isinstance(node.value.value, str)
        for target in node.targets
        if isinstance(target, ast.Name)
    }
    found: list[str | None] = []
    for node in ast.walk(tree):
        if not (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "add_action"
        ):
            continue
        expr = next((k.value for k in node.keywords if k.arg == "action_type"), None)
        if expr is None and len(node.args) > 2:
            expr = node.args[2]
        if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
            found.append(expr.value)
        elif isinstance(expr, ast.Name):
            found.append(constants.get(expr.id))
        else:
            found.append(None)
    return found


def test_every_topic_bundle_action_type_is_undone_or_exempt():
    """#3245: every ``add_action`` call of the topic bundle phase names its
    action type as a literal or a module constant of that file (what the
    undo-coverage guard over services/sleep/*.py can resolve), and each one
    has an undo or is in NOT_UNDONE_ACTION_TYPES."""
    from pathlib import Path

    import services.sleep.topic_bundle as phase
    from mcp_server.tools.sleep import _UNDO_HANDLERS, NOT_UNDONE_ACTION_TYPES

    found = _topic_bundle_action_types(Path(phase.__file__).read_text(encoding="utf-8"))
    assert None not in found
    assert set(found) == {phase.BUNDLE_WRITE, phase.BUNDLE_DROP} == {"bundle_write", "bundle_drop"}
    for action_type in found:
        assert action_type in _UNDO_HANDLERS or action_type in NOT_UNDONE_ACTION_TYPES


def test_an_action_type_passed_through_a_parameter_is_not_resolved():
    source = (
        "async def _action(self, action_type):\n"
        "    await self._reporter.add_action(report_id=1, phase='p', action_type=action_type)\n"
    )
    assert _topic_bundle_action_types(source) == [None]


def test_the_two_descriptions_name_the_bundle_actions():
    from mcp_server.tools._definitions import get_tool_definitions

    tools = {t["name"]: t["description"] for t in get_tool_definitions()}
    assert "bundle_write | bundle_drop" in tools["get_sleep_report"]
    assert "bundle_write →" in tools["rollback_sleep_run"]
    assert "bundles_reverted?, bundles_kept?" in tools["rollback_sleep_run"]
