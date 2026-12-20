"""Tests for workspace-scoped Sleep Reports API endpoints (Issue #526).

Covers:
- GET /api/v1/workspaces/{workspace_id}/sleep-reports — list scoped to one workspace
- GET /api/v1/workspaces/{workspace_id}/sleep-reports/{id} — detail scoped to one workspace

Uses dependency_overrides to mock auth and DB — no real Docker/Postgres required.
"""

from __future__ import annotations

from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from api.main import app
from auth.dependencies import get_current_user
from db.base import get_db
from services.permission_service import PermissionService
from utils.exceptions import AuthorizationError

_WORKSPACE_ID = uuid4()
_OTHER_WORKSPACE_ID = uuid4()


def _owner_user() -> dict:
    return {"user_id": "owner_1", "email": "owner@test.com", "role": "user"}


def _regular_user() -> dict:
    return {"user_id": "user_1", "email": "user@test.com", "role": "user"}


def _make_mock_report(
    *,
    status: str = "completed",
    workspace_id=_WORKSPACE_ID,
    context_id=None,
    source: str = "sleep",
):
    r = MagicMock()
    r.id = uuid4()
    r.user_id = "local:owner"
    r.workspace_id = workspace_id
    r.context_id = context_id
    r.status = status
    r.source = source  # #2219
    r.started_at = datetime(2026, 4, 6, 3, 0, 0)
    r.completed_at = datetime(2026, 4, 6, 3, 3, 0)
    r.memories_processed = 7
    r.edges_created = 2
    r.memories_merged = 1
    r.memories_promoted = 3
    r.memories_flagged = 0
    r.llm_calls_made = 4
    r.llm_tokens_used = 1200
    r.embedding_calls_made = 2
    r.error_message = None
    r.edge_discovery_result = {"success": True}
    r.dedup_result = {"success": True}
    r.importance_result = None
    r.consolidation_result = {"success": True}
    r.reindex_result = {"success": True}
    r.merge_retention_result = None  # #1209
    return r


def _make_mock_action():
    a = MagicMock()
    a.id = 1
    a.report_id = uuid4()
    a.phase = "edge_discovery"
    a.action_type = "create_edge"
    a.memory_id = uuid4()
    a.target_id = uuid4()
    a.details = {"edge_type": "related_to"}
    a.created_at = datetime(2026, 4, 6, 3, 1, 0)
    return a


def _user_result(rows=(("local:owner", "owner@test.com"),)):
    """Mock result for the #1201 batch ``user_id → email`` query."""
    r = MagicMock()
    r.all.return_value = list(rows)
    return r


def _ws_result(rows=((_WORKSPACE_ID, "Path Workspace"),)):
    """Mock result for the #2844 batch ``workspace_id → name`` query."""
    r = MagicMock()
    r.all.return_value = list(rows)
    return r


@pytest.fixture
def client(monkeypatch):
    """TestClient that exposes monkeypatch + auto-clears overrides."""

    class _ClientWithPatch:
        def __init__(self, tc, mp):
            self._tc = tc
            self.monkeypatch = mp

        def __getattr__(self, name):
            return getattr(self._tc, name)

    yield _ClientWithPatch(TestClient(app, raise_server_exceptions=False), monkeypatch)
    app.dependency_overrides.clear()


def _install_workspace_overrides(
    client,
    *,
    user: dict,
    db_mock=None,
    permission_raises: AuthorizationError | None = None,
):
    """Wire mocks for the workspace route."""

    async def mock_user():
        return user

    async def mock_db():
        yield db_mock if db_mock is not None else AsyncMock()

    app.dependency_overrides[get_current_user] = mock_user
    app.dependency_overrides[get_db] = mock_db

    if permission_raises is not None:

        async def _mock_check_reject(_self, _user_id, _workspace_id):
            raise permission_raises

        client.monkeypatch.setattr(
            PermissionService,
            "check_workspace_admin",
            _mock_check_reject,
        )
    else:

        async def _mock_check_allow(_self, _user_id, _workspace_id):
            return MagicMock()

        client.monkeypatch.setattr(
            PermissionService,
            "check_workspace_admin",
            _mock_check_allow,
        )

    # The Sleep-plan gate (#1137) loads the workspace and checks
    # effective_sleep_enabled_contexts_limit before the service queries run.
    # No-op it here so these route tests keep their tight mock_db.execute
    # side_effect sequences; the gate's own logic is unit-tested in
    # TestSleepPlanGate below.
    import api.routes.sleep_reports as _sleep_routes

    async def _mock_sleep_gate(_db, _workspace_id):
        return None

    client.monkeypatch.setattr(_sleep_routes, "_enforce_sleep_plan", _mock_sleep_gate)


# ============================================================================
# Workspace list route
# ============================================================================


class TestWorkspaceListSleepReports:
    """GET /api/v1/workspaces/{workspace_id}/sleep-reports"""

    def test_owner_sees_workspace_reports(self, client):
        reports = [_make_mock_report() for _ in range(3)]

        mock_db = AsyncMock()
        count_result = MagicMock()
        count_result.scalar.return_value = 3
        list_result = MagicMock()
        list_result.scalars.return_value.all.return_value = reports
        # No context query (all context_ids None); then the batch user query.
        mock_db.execute.side_effect = [count_result, list_result, _ws_result(), _user_result()]

        _install_workspace_overrides(client, user=_owner_user(), db_mock=mock_db)

        response = client.get(f"/api/v1/workspaces/{_WORKSPACE_ID}/sleep-reports")
        assert response.status_code == 200
        data = response.json()
        assert data["total"] == 3
        assert len(data["reports"]) == 3
        # All reports belong to the requested workspace
        for r in data["reports"]:
            assert r["workspace_id"] == str(_WORKSPACE_ID)

    def test_non_owner_gets_403(self, client):
        _install_workspace_overrides(
            client,
            user=_regular_user(),
            permission_raises=AuthorizationError("Insufficient permissions"),
        )

        response = client.get(f"/api/v1/workspaces/{_WORKSPACE_ID}/sleep-reports")
        assert response.status_code == 403

    def test_cross_workspace_probe_gets_403(self, client):
        """A caller hitting a workspace they aren't a member of must 403."""
        _install_workspace_overrides(
            client,
            user=_regular_user(),
            permission_raises=AuthorizationError("Insufficient permissions"),
        )

        response = client.get(f"/api/v1/workspaces/{_OTHER_WORKSPACE_ID}/sleep-reports")
        assert response.status_code == 403

    def test_invalid_status_returns_400(self, client):
        _install_workspace_overrides(client, user=_owner_user())

        response = client.get(f"/api/v1/workspaces/{_WORKSPACE_ID}/sleep-reports?status=bogus")
        assert response.status_code == 400
        assert "Invalid status" in response.json()["message"]

    def test_filters_by_status(self, client):
        reports = [_make_mock_report(status="failed")]

        mock_db = AsyncMock()
        count_result = MagicMock()
        count_result.scalar.return_value = 1
        list_result = MagicMock()
        list_result.scalars.return_value.all.return_value = reports
        mock_db.execute.side_effect = [count_result, list_result, _ws_result(), _user_result()]

        _install_workspace_overrides(client, user=_owner_user(), db_mock=mock_db)

        response = client.get(f"/api/v1/workspaces/{_WORKSPACE_ID}/sleep-reports?status=failed")
        assert response.status_code == 200
        data = response.json()
        assert data["total"] == 1
        assert data["reports"][0]["status"] == "failed"

    def test_respects_limit_and_offset(self, client):
        mock_db = AsyncMock()
        count_result = MagicMock()
        count_result.scalar.return_value = 100
        list_result = MagicMock()
        list_result.scalars.return_value.all.return_value = []
        mock_db.execute.side_effect = [count_result, list_result]

        _install_workspace_overrides(client, user=_owner_user(), db_mock=mock_db)

        response = client.get(
            f"/api/v1/workspaces/{_WORKSPACE_ID}/sleep-reports?limit=25&offset=50"
        )
        assert response.status_code == 200
        data = response.json()
        assert data["limit"] == 25
        assert data["offset"] == 50
        assert data["total"] == 100

    def test_list_includes_user_email(self, client):
        """#1201: each row carries the owning user's email so same-named
        contexts on different partitions are distinguishable."""
        report = _make_mock_report()  # user_id = "local:owner"

        mock_db = AsyncMock()
        count_result = MagicMock()
        count_result.scalar.return_value = 1
        list_result = MagicMock()
        list_result.scalars.return_value.all.return_value = [report]
        # No context query (context_id None); then the batch user resolution.
        user_result = MagicMock()
        user_result.all.return_value = [("local:owner", "owner@test.com")]
        mock_db.execute.side_effect = [count_result, list_result, _ws_result(), user_result]

        _install_workspace_overrides(client, user=_owner_user(), db_mock=mock_db)

        response = client.get(f"/api/v1/workspaces/{_WORKSPACE_ID}/sleep-reports")
        assert response.status_code == 200
        data = response.json()
        assert data["reports"][0]["user_email"] == "owner@test.com"

    def test_list_user_email_null_when_unresolved(self, client):
        """A connector/non-human user_id with no users row → user_email is null,
        letting the frontend fall back to a shortened id."""
        report = _make_mock_report()
        report.user_id = "connector:worker"

        mock_db = AsyncMock()
        count_result = MagicMock()
        count_result.scalar.return_value = 1
        list_result = MagicMock()
        list_result.scalars.return_value.all.return_value = [report]
        user_result = MagicMock()
        user_result.all.return_value = []  # not in users table
        mock_db.execute.side_effect = [count_result, list_result, _ws_result(), user_result]

        _install_workspace_overrides(client, user=_owner_user(), db_mock=mock_db)

        response = client.get(f"/api/v1/workspaces/{_WORKSPACE_ID}/sleep-reports")
        assert response.status_code == 200
        data = response.json()
        assert data["reports"][0]["user_email"] is None


class TestWorkspaceListSleepReportsSourceFilter:
    """#2219: ``source`` filter (sleep | analysis | all, default all)."""

    def _db(self, reports):
        mock_db = AsyncMock()
        count_result = MagicMock()
        count_result.scalar.return_value = len(reports)
        list_result = MagicMock()
        list_result.scalars.return_value.all.return_value = reports
        mock_db.execute.side_effect = [count_result, list_result, _ws_result(), _user_result()]
        return mock_db

    @staticmethod
    def _list_sql(mock_db) -> tuple[str, dict]:
        compiled = mock_db.execute.await_args_list[1].args[0].compile()
        return str(compiled), dict(compiled.params)

    def test_default_lists_every_source_and_rows_carry_source(self, client):
        mock_db = self._db(
            [_make_mock_report(source="sleep"), _make_mock_report(source="analysis")]
        )
        _install_workspace_overrides(client, user=_owner_user(), db_mock=mock_db)

        response = client.get(f"/api/v1/workspaces/{_WORKSPACE_ID}/sleep-reports")

        assert response.status_code == 200
        assert [r["source"] for r in response.json()["reports"]] == ["sleep", "analysis"]
        sql, _ = self._list_sql(mock_db)
        assert "sleep_reports.source =" not in sql

    @pytest.mark.parametrize("source", ["sleep", "analysis"])
    def test_source_narrows_the_query(self, client, source):
        mock_db = self._db([_make_mock_report(source=source)])
        _install_workspace_overrides(client, user=_owner_user(), db_mock=mock_db)

        response = client.get(f"/api/v1/workspaces/{_WORKSPACE_ID}/sleep-reports?source={source}")

        assert response.status_code == 200
        assert response.json()["reports"][0]["source"] == source
        sql, params = self._list_sql(mock_db)
        assert "sleep_reports.source =" in sql
        assert "sleep_reports.workspace_id =" in sql
        assert source in params.values()

    def test_unknown_source_returns_422(self, client):
        mock_db = AsyncMock()
        _install_workspace_overrides(client, user=_owner_user(), db_mock=mock_db)

        response = client.get(f"/api/v1/workspaces/{_WORKSPACE_ID}/sleep-reports?source=bogus")

        assert response.status_code == 422
        mock_db.execute.assert_not_awaited()


# ============================================================================
# Workspace detail route
# ============================================================================


class TestWorkspaceGetSleepReportDetail:
    """GET /api/v1/workspaces/{workspace_id}/sleep-reports/{id}"""

    def test_owner_sees_report_detail(self, client):
        report = _make_mock_report()
        actions = [_make_mock_action()]

        mock_db = AsyncMock()
        report_result = MagicMock()
        report_result.scalar_one_or_none.return_value = report
        actions_result = MagicMock()
        actions_result.scalars.return_value.all.return_value = actions
        # No context query (context_id None); then the user query.
        mock_db.execute.side_effect = [report_result, actions_result, _ws_result(), _user_result()]

        _install_workspace_overrides(client, user=_owner_user(), db_mock=mock_db)

        response = client.get(f"/api/v1/workspaces/{_WORKSPACE_ID}/sleep-reports/{report.id}")
        assert response.status_code == 200
        data = response.json()
        assert data["action_count"] == 1
        assert data["report"]["memories_processed"] == 7

    @pytest.mark.parametrize(
        ("caller", "own", "shown"),
        [
            ("local:owner", True, True),
            ("owner_1", True, False),
            # The report's own user, with a credential that is not their own
            # (an agent-bound, delegated or connector key).
            ("local:owner", False, False),
        ],
    )
    def test_another_members_lane_actions_are_left_out(self, client, caller, own, shown):
        """#3245: the lane picker's actions and blob are the report's own
        user's, read with their own credential: a workspace owner reading
        another member's report, or any other credential, gets the rest of
        it."""
        report = _make_mock_report()  # user_id = "local:owner"
        report.importance_result = {"rule_promoted": 1, "lane_select": {"picked": 1}}
        lane = _make_mock_action()
        lane.id, lane.phase, lane.action_type = 2, "lane_select", "lane_pick"
        lane.details = {"p": 0.93, "reason": "preference", "old_type": "preference"}
        actions = [_make_mock_action(), lane]

        mock_db = AsyncMock()
        report_result = MagicMock()
        report_result.scalar_one_or_none.return_value = report
        actions_result = MagicMock()
        actions_result.scalars.return_value.all.return_value = actions
        mock_db.execute.side_effect = [report_result, actions_result, _ws_result(), _user_result()]

        _install_workspace_overrides(
            client, user={**_owner_user(), "user_id": caller}, db_mock=mock_db
        )

        with patch("services.sleep_jobs_policy.own_credential", return_value=own):
            response = client.get(f"/api/v1/workspaces/{_WORKSPACE_ID}/sleep-reports/{report.id}")
        assert response.status_code == 200
        data = response.json()
        phases = [a["phase"] for a in data["actions"]]
        assert ("lane_select" in phases) is shown
        assert ("lane_select" in data["report"]["importance_result"]) is shown
        assert data["report"]["importance_result"]["rule_promoted"] == 1
        assert data["action_count"] == len(phases)
        assert data["lane_select_actions_withheld"] == (None if shown else 1)

    def test_detail_includes_user_email(self, client):
        """#1201: detail view also carries the owning user's email."""
        report = _make_mock_report()  # user_id = "local:owner", context_id None
        actions = [_make_mock_action()]

        mock_db = AsyncMock()
        report_result = MagicMock()
        report_result.scalar_one_or_none.return_value = report
        actions_result = MagicMock()
        actions_result.scalars.return_value.all.return_value = actions
        # report + actions; context skipped (context_id None); then user resolution.
        user_result = MagicMock()
        user_result.all.return_value = [("local:owner", "owner@test.com")]
        mock_db.execute.side_effect = [report_result, actions_result, _ws_result(), user_result]

        _install_workspace_overrides(client, user=_owner_user(), db_mock=mock_db)

        response = client.get(f"/api/v1/workspaces/{_WORKSPACE_ID}/sleep-reports/{report.id}")
        assert response.status_code == 200
        data = response.json()
        assert data["report"]["user_email"] == "owner@test.com"

    def test_report_from_other_workspace_returns_404(self, client):
        """Cross-workspace report probe returns 404 (not 403) — CWE-639 uniform disclosure."""
        report = _make_mock_report(workspace_id=_OTHER_WORKSPACE_ID)

        mock_db = AsyncMock()
        report_result = MagicMock()
        report_result.scalar_one_or_none.return_value = report
        actions_result = MagicMock()
        actions_result.scalars.return_value.all.return_value = []
        mock_db.execute.side_effect = [report_result, actions_result]

        _install_workspace_overrides(client, user=_owner_user(), db_mock=mock_db)

        response = client.get(f"/api/v1/workspaces/{_WORKSPACE_ID}/sleep-reports/{report.id}")
        assert response.status_code == 404
        assert "not found" in response.json()["message"].lower()

    def test_not_found_returns_404(self, client):
        mock_db = AsyncMock()
        report_result = MagicMock()
        report_result.scalar_one_or_none.return_value = None
        actions_result = MagicMock()
        actions_result.scalars.return_value.all.return_value = []
        # Sequential await: only the report query runs when report is missing
        mock_db.execute.side_effect = [report_result]

        _install_workspace_overrides(client, user=_owner_user(), db_mock=mock_db)

        response = client.get(f"/api/v1/workspaces/{_WORKSPACE_ID}/sleep-reports/{uuid4()}")
        assert response.status_code == 404

    def test_non_owner_gets_403(self, client):
        _install_workspace_overrides(
            client,
            user=_regular_user(),
            permission_raises=AuthorizationError("Insufficient permissions"),
        )

        response = client.get(f"/api/v1/workspaces/{_WORKSPACE_ID}/sleep-reports/{uuid4()}")
        assert response.status_code == 403


# ============================================================================
# Former-member emails (#1882)
# ============================================================================

_USERS = {"member_1": "member@test.com", "former_1": "former@test.com"}
_MEMBERSHIPS = {(_WORKSPACE_ID, "member_1")}


async def _membership_aware_resolver(_db, user_ids, *, member_of=None):
    """Stand-in for ``label_resolver.resolve_user_labels`` over a fixed
    ``users`` / ``workspace_members`` pair: both accounts have a ``users``
    row, only ``member_1`` is still a member of ``_WORKSPACE_ID``."""
    return {
        uid: email
        for uid, email in _USERS.items()
        if uid in user_ids and (member_of is None or (member_of, uid) in _MEMBERSHIPS)
    }


class TestWorkspaceSleepReportsHideFormerMemberEmail:
    """#1882: the workspace routes resolve emails of current members only —
    the same rule as the workspace cost route (#1862). A report outlives the
    membership of the account it ran for."""

    @pytest.fixture(autouse=True)
    def _resolver(self, monkeypatch):
        import services.sleep_reporter_service as _service_module

        monkeypatch.setattr(_service_module, "resolve_user_labels", _membership_aware_resolver)

    def _list_db(self, reports):
        mock_db = AsyncMock()
        count_result = MagicMock()
        count_result.scalar.return_value = len(reports)
        list_result = MagicMock()
        list_result.scalars.return_value.all.return_value = reports
        # The user label query is replaced by the resolver above; the
        # workspace name query (#2844) is the real one.
        mock_db.execute.side_effect = [count_result, list_result, _ws_result()]
        return mock_db

    def _detail_db(self, report):
        mock_db = AsyncMock()
        report_result = MagicMock()
        report_result.scalar_one_or_none.return_value = report
        actions_result = MagicMock()
        actions_result.scalars.return_value.all.return_value = []
        mock_db.execute.side_effect = [report_result, actions_result, _ws_result()]
        return mock_db

    def test_list_hides_former_member_and_keeps_current_member(self, client):
        former, member = _make_mock_report(), _make_mock_report()
        former.user_id = "former_1"
        member.user_id = "member_1"
        _install_workspace_overrides(
            client, user=_owner_user(), db_mock=self._list_db([former, member])
        )

        response = client.get(f"/api/v1/workspaces/{_WORKSPACE_ID}/sleep-reports")

        assert response.status_code == 200
        emails = {r["user_id"]: r["user_email"] for r in response.json()["reports"]}
        assert emails == {"former_1": None, "member_1": "member@test.com"}

    def test_detail_hides_former_member_email(self, client):
        report = _make_mock_report()
        report.user_id = "former_1"
        _install_workspace_overrides(client, user=_owner_user(), db_mock=self._detail_db(report))

        response = client.get(f"/api/v1/workspaces/{_WORKSPACE_ID}/sleep-reports/{report.id}")

        assert response.status_code == 200
        body = response.json()["report"]
        assert body["user_id"] == "former_1"
        assert body["user_email"] is None

    def test_detail_keeps_current_member_email(self, client):
        report = _make_mock_report()
        report.user_id = "member_1"
        _install_workspace_overrides(client, user=_owner_user(), db_mock=self._detail_db(report))

        response = client.get(f"/api/v1/workspaces/{_WORKSPACE_ID}/sleep-reports/{report.id}")

        assert response.status_code == 200
        assert response.json()["report"]["user_email"] == "member@test.com"


class TestWorkspaceSleepReportsMembershipQuery:
    """The real resolver runs with the path workspace as ``member_of``: the
    label query is narrowed by ``workspace_members`` for that workspace."""

    def _label_sql(self, mock_db) -> str:
        from sqlalchemy.dialects import postgresql

        statement = mock_db.execute.await_args_list[-1].args[0]
        return str(
            statement.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})
        )

    def test_list_label_query_is_scoped_to_path_workspace(self, client):
        mock_db = AsyncMock()
        count_result = MagicMock()
        count_result.scalar.return_value = 1
        list_result = MagicMock()
        list_result.scalars.return_value.all.return_value = [_make_mock_report()]
        mock_db.execute.side_effect = [count_result, list_result, _ws_result(), _user_result()]
        _install_workspace_overrides(client, user=_owner_user(), db_mock=mock_db)

        response = client.get(f"/api/v1/workspaces/{_WORKSPACE_ID}/sleep-reports")

        assert response.status_code == 200
        sql = self._label_sql(mock_db)
        assert "workspace_members" in sql
        assert str(_WORKSPACE_ID) in sql

    def test_detail_label_query_is_scoped_to_path_workspace(self, client):
        report = _make_mock_report()
        mock_db = AsyncMock()
        report_result = MagicMock()
        report_result.scalar_one_or_none.return_value = report
        actions_result = MagicMock()
        actions_result.scalars.return_value.all.return_value = []
        mock_db.execute.side_effect = [report_result, actions_result, _ws_result(), _user_result()]
        _install_workspace_overrides(client, user=_owner_user(), db_mock=mock_db)

        response = client.get(f"/api/v1/workspaces/{_WORKSPACE_ID}/sleep-reports/{report.id}")

        assert response.status_code == 200
        sql = self._label_sql(mock_db)
        assert "workspace_members" in sql
        assert str(_WORKSPACE_ID) in sql


# ============================================================================
# Workspace name (#2844)
# ============================================================================


class TestWorkspaceSleepReportsWorkspaceName:
    """#2844: the workspace routes share the model and fill ``workspace_name``
    the same way: the name of the workspace in the path, resolved once."""

    @staticmethod
    def _workspace_statements(mock_db) -> list[str]:
        return [
            sql
            for sql in (str(call.args[0].compile()) for call in mock_db.execute.await_args_list)
            if "FROM workspaces" in sql
        ]

    def test_list_rows_carry_the_path_workspaces_name(self, client):
        mock_db = AsyncMock()
        count_result = MagicMock()
        count_result.scalar.return_value = 2
        list_result = MagicMock()
        list_result.scalars.return_value.all.return_value = [
            _make_mock_report(),
            _make_mock_report(),
        ]
        mock_db.execute.side_effect = [count_result, list_result, _ws_result(), _user_result()]
        _install_workspace_overrides(client, user=_owner_user(), db_mock=mock_db)

        response = client.get(f"/api/v1/workspaces/{_WORKSPACE_ID}/sleep-reports")

        assert response.status_code == 200, response.text
        assert [r["workspace_name"] for r in response.json()["reports"]] == ["Path Workspace"] * 2
        statements = self._workspace_statements(mock_db)
        assert len(statements) == 1
        assert "workspaces.deleted_at IS NULL" in statements[0]

    def test_detail_carries_the_path_workspaces_name(self, client):
        report = _make_mock_report()
        mock_db = AsyncMock()
        report_result = MagicMock()
        report_result.scalar_one_or_none.return_value = report
        actions_result = MagicMock()
        actions_result.scalars.return_value.all.return_value = []
        mock_db.execute.side_effect = [report_result, actions_result, _ws_result(), _user_result()]
        _install_workspace_overrides(client, user=_owner_user(), db_mock=mock_db)

        response = client.get(f"/api/v1/workspaces/{_WORKSPACE_ID}/sleep-reports/{report.id}")

        assert response.status_code == 200, response.text
        assert response.json()["report"]["workspace_name"] == "Path Workspace"
        assert len(self._workspace_statements(mock_db)) == 1


# ============================================================================
# Anonymous access
# ============================================================================


class TestAnonymousAccess:
    def test_list_rejects_anonymous(self, client):
        response = client.get(f"/api/v1/workspaces/{_WORKSPACE_ID}/sleep-reports")
        assert response.status_code == 401

    def test_detail_rejects_anonymous(self, client):
        response = client.get(f"/api/v1/workspaces/{_WORKSPACE_ID}/sleep-reports/{uuid4()}")
        assert response.status_code == 401


# ============================================================================
# Sleep-plan gate (#1137): Sleep reports are Pro-only
# ============================================================================


class TestSleepPlanGate:
    """_enforce_sleep_plan gates the report view by the workspace's tier."""

    @pytest.mark.asyncio
    async def test_free_workspace_blocked_403(self):
        from fastapi import HTTPException

        from api.routes.sleep_reports import _enforce_sleep_plan

        db = AsyncMock()
        ws = MagicMock()
        ws.effective_sleep_enabled_contexts_limit = 0  # free/basic
        db.execute.return_value = MagicMock(scalar_one_or_none=MagicMock(return_value=ws))

        with pytest.raises(HTTPException) as exc:
            await _enforce_sleep_plan(db, _WORKSPACE_ID)
        assert exc.value.status_code == 403

    @pytest.mark.asyncio
    async def test_missing_workspace_blocked_403(self):
        from fastapi import HTTPException

        from api.routes.sleep_reports import _enforce_sleep_plan

        db = AsyncMock()
        db.execute.return_value = MagicMock(scalar_one_or_none=MagicMock(return_value=None))

        with pytest.raises(HTTPException) as exc:
            await _enforce_sleep_plan(db, _WORKSPACE_ID)
        assert exc.value.status_code == 403

    @pytest.mark.asyncio
    async def test_pro_workspace_allowed(self):
        from api.routes.sleep_reports import _enforce_sleep_plan

        db = AsyncMock()
        ws = MagicMock()
        ws.effective_sleep_enabled_contexts_limit = 3  # pro
        db.execute.return_value = MagicMock(scalar_one_or_none=MagicMock(return_value=ws))

        # Pro tier supports Sleep → no raise.
        await _enforce_sleep_plan(db, _WORKSPACE_ID)
