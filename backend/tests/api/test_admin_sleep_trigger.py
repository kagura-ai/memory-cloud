"""Tests for the manual Sleep Maintenance trigger endpoint (Issue #247).

Covers:
- POST /api/v1/admin/sleep/run — happy path (single context) returns 202
  with a report_id and schedules one sleep batch task.
- POST /api/v1/admin/sleep/run — 409 structured error when a sleep run is
  already in progress for the calling admin.
- POST /api/v1/admin/sleep/run — 404 when the admin has no eligible
  contexts (no silent orphan report).

Uses dependency_overrides to mock auth and DB, and monkeypatches
``asyncio.create_task`` in the admin_sleep module so background phase
execution never runs during unit tests.
"""

from datetime import datetime
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from api.main import app
from api.routes import admin_sleep
from auth.dependencies import require_admin
from db.base import get_db


def _mock_admin_user() -> dict:
    return {
        "user_id": "admin_user_1",
        "email": "admin@test.com",
        "role": "admin",
    }


def _install_overrides(db_mock) -> None:
    async def mock_admin():
        return _mock_admin_user()

    async def mock_get_db():
        yield db_mock

    app.dependency_overrides[require_admin] = mock_admin
    app.dependency_overrides[get_db] = mock_get_db


@pytest.fixture
def client():
    yield TestClient(app, raise_server_exceptions=False)
    app.dependency_overrides.clear()


@pytest.fixture
def no_background_tasks(monkeypatch):
    """Replace ``asyncio.create_task`` in the admin_sleep module with a no-op.

    The real create_task would try to execute the sleep batch with a
    mocked AsyncSession and blow up on the first DB call. In these unit
    tests we only care that a task was scheduled, not that phases run.
    """

    scheduled: list = []

    def fake_create_task(coro, *_args, **_kwargs):
        # Close the coroutine so Python does not emit
        # "coroutine was never awaited" warnings.
        coro.close()
        task = MagicMock()
        task.cancelled.return_value = False
        task.exception.return_value = None
        scheduled.append(task)
        return task

    monkeypatch.setattr(admin_sleep.asyncio, "create_task", fake_create_task)
    return scheduled


def _reports(rows: list) -> MagicMock:
    """A result whose ``.scalars().all()`` is ``rows`` (the guard's two reads, #2856)."""
    result = MagicMock()
    result.scalars.return_value.all.return_value = rows
    return result


def _running_report(report_id: UUID, started_at: datetime) -> MagicMock:
    report = MagicMock()
    report.id = report_id
    report.started_at = started_at
    return report


def _patch_create_report(monkeypatch, report_ids: list[UUID]):
    """Replace SleepReporter.create_report so it yields stable UUIDs.

    With an AsyncMock database session, SQLAlchemy's ``default=uuid4`` on
    SleepReport.id never fires, so the real create_report would hand back
    a report with ``id=None`` and the endpoint serialization would break.
    """

    iterator = iter(report_ids)

    async def fake_create_report(_self, user_id, workspace_id=None, context_id=None):
        report = MagicMock()
        report.id = next(iterator)
        report.user_id = user_id
        report.workspace_id = workspace_id
        report.context_id = context_id
        report.status = "running"
        return report

    monkeypatch.setattr(
        admin_sleep.SleepReporter,
        "create_report",
        fake_create_report,
    )


class TestTriggerSleepRun:
    """POST /api/v1/admin/sleep/run"""

    def test_happy_path_returns_202_with_report_id(self, client, monkeypatch, no_background_tasks):
        context_id = uuid4()
        workspace_id = uuid4()
        new_report_id = uuid4()

        # DB execute sequence:
        #   1-2. concurrency guard → no running report held, none running
        #   3. target contexts query → one eligible row (.all() → [(ws, ctx)])
        target_result = MagicMock()
        target_result.all.return_value = [(workspace_id, context_id)]

        mock_db = AsyncMock()
        mock_db.execute.side_effect = [_reports([]), _reports([]), target_result]

        _install_overrides(mock_db)
        _patch_create_report(monkeypatch, [new_report_id])

        response = client.post(
            "/api/v1/admin/sleep/run",
            json={"context_id": str(context_id)},
        )

        assert response.status_code == 202, response.text
        data = response.json()
        assert data == {"report_ids": [str(new_report_id)]}
        # Exactly one background batch task is scheduled regardless of how
        # many contexts are in the batch.
        assert len(no_background_tasks) == 1
        # Endpoint must commit the reports before returning.
        mock_db.commit.assert_awaited()

    def test_returns_409_when_run_in_progress(self, client, no_background_tasks):
        running_id = uuid4()
        started_at = datetime(2026, 4, 9, 11, 30, 0)

        # Not among the rows this request could lock: another transaction
        # holds it, so it is live whatever its age (#2856).
        mock_db = AsyncMock()
        mock_db.execute.side_effect = [
            _reports([]),
            _reports([_running_report(running_id, started_at)]),
        ]

        _install_overrides(mock_db)

        response = client.post(
            "/api/v1/admin/sleep/run",
            json={"context_id": str(uuid4())},
        )

        assert response.status_code == 409, response.text
        body = response.json()
        assert body["error"] == "SLEEP-002"
        assert "already in progress" in body["message"].lower()
        assert body["details"]["running_report_id"] == str(running_id)
        # to_utc_iso renders with a trailing Z.
        assert body["details"]["started_at"].endswith("Z")
        # Must not schedule any background task when rejected.
        assert no_background_tasks == []
        # Must not commit when rejected.
        mock_db.commit.assert_not_awaited()

    def test_returns_404_when_no_eligible_contexts(self, client, no_background_tasks):
        target_result = MagicMock()
        target_result.all.return_value = []  # admin has no eligible contexts

        mock_db = AsyncMock()
        mock_db.execute.side_effect = [_reports([]), _reports([]), target_result]

        _install_overrides(mock_db)

        response = client.post(
            "/api/v1/admin/sleep/run",
            json={"context_id": str(uuid4())},
        )

        assert response.status_code == 404, response.text
        body = response.json()
        assert body["error"] == "SLEEP-003"
        assert no_background_tasks == []
        mock_db.commit.assert_not_awaited()


class TestBatchTaskTracking:
    """#2856: a started batch is held strongly, and its reports count as live
    for this process's guard, until the batch ends."""

    @pytest.mark.asyncio
    async def test_the_task_and_its_report_ids_are_tracked_while_it_runs(self, monkeypatch):
        import asyncio

        release = asyncio.Event()
        seen: list[tuple[list, str]] = []

        async def fake_batch(jobs, user_id):
            seen.append((jobs, user_id))
            await release.wait()

        monkeypatch.setattr(admin_sleep, "_run_sleep_batch", fake_batch)
        report_ids = [uuid4(), uuid4()]
        jobs = [(report_id, "ws", "ctx") for report_id in report_ids]

        admin_sleep._start_sleep_batch(jobs, "user-1")
        [task] = [t for t in admin_sleep._IN_FLIGHT_BATCHES if not t.done()]
        await asyncio.sleep(0)

        assert seen == [(jobs, "user-1")]
        assert set(report_ids) <= admin_sleep._LIVE_REPORT_IDS

        release.set()
        await task
        await asyncio.sleep(0)  # the done callback runs on the next loop step

        assert task not in admin_sleep._IN_FLIGHT_BATCHES
        assert not set(report_ids) & admin_sleep._LIVE_REPORT_IDS

    @pytest.mark.asyncio
    async def test_a_crashed_batch_is_released_and_logged(self, monkeypatch):
        import asyncio

        from structlog.testing import capture_logs

        async def crashing_batch(_jobs, _user_id):
            raise RuntimeError("boom")

        monkeypatch.setattr(admin_sleep, "_run_sleep_batch", crashing_batch)
        report_id = uuid4()

        with capture_logs() as logs:
            admin_sleep._start_sleep_batch([(report_id, "ws", "ctx")], "user-1")
            [task] = [t for t in admin_sleep._IN_FLIGHT_BATCHES if not t.done()]
            with pytest.raises(RuntimeError):
                await task
            await asyncio.sleep(0)

        assert task not in admin_sleep._IN_FLIGHT_BATCHES
        assert report_id not in admin_sleep._LIVE_REPORT_IDS
        assert [e["event"] for e in logs] == ["manual_sleep_background_task_crashed"]

    @pytest.mark.asyncio
    async def test_shutdown_with_no_batch_does_nothing(self):
        await admin_sleep.stop_manual_sleep_runs(timeout=0.1)

    @pytest.mark.asyncio
    async def test_shutdown_cancels_a_running_batch_and_waits_for_it(self, monkeypatch):
        import asyncio

        started, finished = asyncio.Event(), []

        async def endless_batch(_jobs, _user_id):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                finished.append("finally")

        monkeypatch.setattr(admin_sleep, "_run_sleep_batch", endless_batch)
        report_id = uuid4()
        admin_sleep._start_sleep_batch([(report_id, "ws", "ctx")], "user-1")
        [task] = [t for t in admin_sleep._IN_FLIGHT_BATCHES if not t.done()]
        await started.wait()

        await admin_sleep.stop_manual_sleep_runs(timeout=1.0)

        # The batch was cancelled and had run its cleanup before the step returned.
        assert task.cancelled()
        assert finished == ["finally"]
        await asyncio.sleep(0)
        assert task not in admin_sleep._IN_FLIGHT_BATCHES
        assert report_id not in admin_sleep._LIVE_REPORT_IDS


class TestLifespanStopsManualSleepRuns:
    def test_shutdown_stops_the_runs_before_redis_qdrant_and_the_db_close(self):
        """Awaited calls after ``yield`` in ``lifespan()``, read from the AST (#2856).

        The cancelled batches close their reports in a database session of
        their own, so the stop step runs while the database is still open.
        """
        import ast
        from pathlib import Path

        src = (Path(__file__).resolve().parents[2] / "src" / "api" / "main.py").read_text(
            encoding="utf-8"
        )
        lifespan = next(
            node
            for node in ast.walk(ast.parse(src))
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "lifespan"
        )
        yield_line = next(n.lineno for n in ast.walk(lifespan) if isinstance(n, ast.Yield))
        awaited = [
            ast.unparse(node.value.func)
            for node in sorted(
                (n for n in ast.walk(lifespan) if isinstance(n, ast.Await)),
                key=lambda n: (n.lineno, n.col_offset),
            )
            if node.lineno > yield_line and isinstance(node.value, ast.Call)
        ]

        assert awaited.count("stop_manual_sleep_runs") == 1
        assert (
            awaited.index("stop_manual_sleep_runs")
            < awaited.index("_close_redis_on_shutdown")
            < awaited.index("_close_qdrant_on_shutdown")
            < awaited.index("close_db")
        )


class TestBatchCleanupDeadline:
    """#2856: a cancelled batch's cleanup steps share one deadline, and the
    shutdown step waits longer than that deadline."""

    def test_the_shutdown_wait_exceeds_the_batch_cleanup_deadline(self):
        import ast
        import inspect
        from pathlib import Path

        assert (
            admin_sleep.MANUAL_SLEEP_SHUTDOWN_WAIT_SECONDS
            >= admin_sleep.SLEEP_BATCH_CLEANUP_SECONDS + 2.0
        )
        default = inspect.signature(admin_sleep.stop_manual_sleep_runs).parameters["timeout"]
        assert default.default == admin_sleep.MANUAL_SLEEP_SHUTDOWN_WAIT_SECONDS

        # main.py's lifespan relies on that default: no wait of its own.
        src = (Path(__file__).resolve().parents[2] / "src" / "api" / "main.py").read_text(
            encoding="utf-8"
        )
        calls = [
            node
            for node in ast.walk(ast.parse(src))
            if isinstance(node, ast.Call) and ast.unparse(node.func) == "stop_manual_sleep_runs"
        ]
        assert len(calls) == 1
        assert calls[0].args == [] and calls[0].keywords == []

    @pytest.mark.asyncio
    async def test_a_cancelled_batch_whose_every_step_hangs_ends_by_the_one_deadline(
        self, monkeypatch
    ):
        """Claim, rollback, invalidate and close all hang: the batch still ends
        within ``SLEEP_BATCH_CLEANUP_SECONDS`` of its cancellation, not one
        bound per step."""
        import asyncio

        monkeypatch.setattr(admin_sleep, "SLEEP_BATCH_CLEANUP_SECONDS", 0.3)
        entered = asyncio.Event()
        calls: list[str] = []

        class HangingSession:
            async def _hang(self, name: str) -> None:
                calls.append(name)
                entered.set()
                await asyncio.Event().wait()

            async def execute(self, *_args, **_kwargs):
                await self._hang("execute")

            async def rollback(self) -> None:
                await self._hang("rollback")

            async def invalidate(self) -> None:
                await self._hang("invalidate")

        async def hanging_get_db():
            yield HangingSession()

        monkeypatch.setattr("db.base.get_db", hanging_get_db)
        jobs = [(uuid4(), "ws", "ctx"), (uuid4(), "ws", "ctx")]
        task = asyncio.create_task(admin_sleep._run_sleep_batch(jobs, "user-1"))
        await entered.wait()

        loop = asyncio.get_running_loop()
        cancelled_at = loop.time()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=5.0)
        took = loop.time() - cancelled_at

        assert calls == ["execute", "rollback", "invalidate", "execute"]
        assert took < 0.3 + 0.5, took


class TestPhases3245:
    """#3245: ``phases`` on the own-account trigger and through the batch.

    The own-account trigger writes no audit row, with or without it; an
    unknown or empty list is 422 before any statement; the batch helpers carry
    the set to the orchestrator, and a trigger without it starts the batch
    exactly as before."""

    @staticmethod
    def _record_start(monkeypatch) -> list[tuple]:
        started: list[tuple] = []

        def fake_start(jobs, user_id, **kwargs):
            started.append((jobs, user_id, kwargs))

        monkeypatch.setattr(admin_sleep, "_start_sleep_batch", fake_start)
        return started

    def _post(self, client, monkeypatch, body: dict):
        context_id, workspace_id, report_id = uuid4(), uuid4(), uuid4()
        target_result = MagicMock()
        target_result.all.return_value = [(workspace_id, context_id)]
        mock_db = AsyncMock()
        mock_db.add = MagicMock()
        mock_db.execute.side_effect = [_reports([]), _reports([]), target_result]
        _install_overrides(mock_db)
        _patch_create_report(monkeypatch, [report_id])
        response = client.post(
            "/api/v1/admin/sleep/run", json={"context_id": str(context_id), **body}
        )
        return response, mock_db, (report_id, str(workspace_id), str(context_id))

    def test_phases_reach_the_batch_and_no_audit_row_is_written(self, client, monkeypatch):
        started = self._record_start(monkeypatch)

        response, mock_db, job = self._post(
            client, monkeypatch, {"phases": ["consolidation", "edge_discovery"]}
        )

        assert response.status_code == 202, response.text
        assert started == [
            ([job], "admin_user_1", {"phases": frozenset({"consolidation", "edge_discovery"})})
        ]
        mock_db.add.assert_not_called()

    def test_without_phases_the_batch_gets_none(self, client, monkeypatch):
        started = self._record_start(monkeypatch)

        response, mock_db, job = self._post(client, monkeypatch, {})

        assert response.status_code == 202, response.text
        assert started == [([job], "admin_user_1", {"phases": None})]
        mock_db.add.assert_not_called()

    @pytest.mark.parametrize(
        "phases",
        [["not_a_phase"], ["reindex"], [], "dedup_merge"],
        ids=["unknown", "reindex", "empty", "not-a-list"],
    )
    def test_an_unknown_or_empty_phase_list_is_422(self, client, monkeypatch, phases):
        started = self._record_start(monkeypatch)
        mock_db = AsyncMock()
        _install_overrides(mock_db)

        response = client.post(
            "/api/v1/admin/sleep/run", json={"context_id": str(uuid4()), "phases": phases}
        )

        assert response.status_code == 422, response.text
        mock_db.execute.assert_not_awaited()
        mock_db.commit.assert_not_awaited()
        assert started == []

    @pytest.mark.asyncio
    async def test_the_batch_is_started_as_before_without_phases(self, monkeypatch):
        """A trigger without phases calls the batch with (jobs, user_id) only."""
        import asyncio

        calls: list[tuple] = []

        async def fake_batch(*args, **kwargs):
            calls.append((args, kwargs))

        monkeypatch.setattr(admin_sleep, "_run_sleep_batch", fake_batch)
        jobs = [(uuid4(), "ws", "ctx")]
        admin_sleep._start_sleep_batch(jobs, "user-1")
        admin_sleep._start_sleep_batch(jobs, "user-1", phases=frozenset({"dedup_merge"}))
        tasks = [t for t in admin_sleep._IN_FLIGHT_BATCHES if not t.done()]
        await asyncio.gather(*tasks)

        assert calls == [
            ((jobs, "user-1"), {}),
            ((jobs, "user-1"), {"phases": frozenset({"dedup_merge"})}),
        ]

    @pytest.mark.asyncio
    async def test_each_job_of_the_batch_gets_the_phases(self, monkeypatch):
        seen: list[tuple] = []

        async def fake_job(report_id, user_id, workspace_id, context_id, **kwargs):
            seen.append((report_id, kwargs["only_phases"]))

        monkeypatch.setattr(admin_sleep, "_run_sleep_job", fake_job)
        jobs = [(uuid4(), "ws", "ctx-1"), (uuid4(), "ws", "ctx-2")]
        phases = frozenset({"forget_retention"})

        await admin_sleep._run_sleep_batch(jobs, "user-1", phases=phases)
        await admin_sleep._run_sleep_batch(jobs[:1], "user-1")

        assert seen == [(jobs[0][0], phases), (jobs[1][0], phases), (jobs[0][0], None)]

    @pytest.mark.asyncio
    async def test_the_job_hands_the_phases_to_the_orchestrator(self, monkeypatch):
        report = MagicMock()
        report.status = "running"
        result = MagicMock()
        result.scalar_one_or_none.return_value = report
        session = AsyncMock()
        session.execute = AsyncMock(return_value=result)
        session.begin_nested = AsyncMock(return_value=AsyncMock())

        async def fake_get_db():
            yield session

        orchestrator = MagicMock()
        orchestrator.run = AsyncMock()
        orchestrator.delete_committed_points = AsyncMock()
        orchestrator.sync_committed_payloads = AsyncMock()
        monkeypatch.setattr("db.base.get_db", fake_get_db)
        monkeypatch.setattr(admin_sleep, "SleepOrchestrator", MagicMock(return_value=orchestrator))
        phases = frozenset({"dedup_merge"})

        await admin_sleep._run_sleep_job(uuid4(), "user-1", "ws", "ctx", only_phases=phases)

        assert orchestrator.run.await_args.kwargs == {"report": report, "only_phases": phases}
        assert orchestrator.run.await_args.args == ("user-1", "ws", "ctx")

        # Without phases the orchestrator is called as before.
        orchestrator.run.reset_mock()
        await admin_sleep._run_sleep_job(uuid4(), "user-1", "ws", "ctx")
        assert orchestrator.run.await_args.kwargs == {"report": report}
