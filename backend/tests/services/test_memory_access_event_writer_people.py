"""Unit tests for the person branch of the memory_access_events writer (#3165).

The person branch is inert until the setting that chooses the people level
exists: :func:`people_level` returns ``"off"``. These tests patch it to reach
the branch, and pin the field mapping per principal kind, the per-account
query hash, the caller-scope workspace order, the live-user guard, the write
deadline and the lost-row ERROR line. DB access is mocked; the integration
tests run the guard and the INSERT against Postgres.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from auth.history_principal import (
    get_history_principal,
    set_history_principal,
    set_history_scope_workspace,
)
from services import memory_access_event_writer as writer
from services.memory_access_event_writer import (
    MAE_WRITE_DEADLINE_S,
    dropped_row_count,
    emit_memory_access_event,
    people_level,
    person_query_hash,
    record_memory_access_event,
)

WS_TARGET = uuid.uuid4()
WS_KEY = uuid.uuid4()
WS_CURRENT = uuid.uuid4()
AGENT_ID = uuid.uuid4()
CTX = uuid.uuid4()
WRITER = "services.memory_access_event_writer"


@pytest.fixture(autouse=True)
def _clean_principal():
    set_history_principal()
    yield
    set_history_principal()


def _emit_patches(stack: ExitStack, *, level: str = "all", scope=None) -> AsyncMock:
    recorder = AsyncMock()
    stack.enter_context(patch(f"{WRITER}.people_level", return_value=level))
    stack.enter_context(patch("auth.agent_scope.get_agent_scope", return_value=scope))
    stack.enter_context(patch("api.correlation.get_correlation", return_value=None))
    stack.enter_context(patch(f"{WRITER}.record_memory_access_event", new=recorder))
    return recorder


async def _emit(**overrides) -> None:
    kwargs = {
        "operation": "reference",
        "outcome": "success",
        "workspace_id": WS_TARGET,
        "user_id": "person-1",
        "context_id": CTX,
    }
    kwargs.update(overrides)
    await emit_memory_access_event(**kwargs)


class TestInertByDefault:
    def test_people_level_is_off(self):
        # No setting yet: the person branch is unreachable in every configuration.
        assert people_level() == "off"

    @pytest.mark.asyncio
    async def test_off_never_calls_the_recorder_nor_hashes(self):
        set_history_principal("session", session_ref="r" * 32)
        recorder = AsyncMock()
        hmac = MagicMock()
        with (
            patch("auth.agent_scope.get_agent_scope", return_value=None),
            patch(f"{WRITER}.record_memory_access_event", new=recorder),
            patch("utils.hashing.hmac_sha256_hex", new=hmac),
            patch("api.correlation.get_correlation") as corr,
        ):
            await _emit(query="what did I write", outcome="denied")
            await _emit(operation="export")
        recorder.assert_not_awaited()
        hmac.assert_not_called()
        corr.assert_not_called()


class TestPersonPopulation:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "kind", ["unknown", "system", "operator", "resource_token", "management_grant"]
    )
    async def test_non_person_kinds_write_nothing(self, kind):
        set_history_principal(kind, credential_id="cred")
        with ExitStack() as stack:
            recorder = _emit_patches(stack)
            await _emit()
        recorder.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_no_user_writes_nothing(self):
        set_history_principal("session")
        with ExitStack() as stack:
            recorder = _emit_patches(stack)
            await _emit(user_id=None)
        recorder.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "operation,outcome,written",
        [
            ("reference", "success", False),
            ("recall", "denied", True),
            ("export", "success", True),
        ],
    )
    async def test_denies_level_keeps_refusals_and_exports(self, operation, outcome, written):
        set_history_principal("session")
        with ExitStack() as stack:
            recorder = _emit_patches(stack, level="denies")
            await _emit(operation=operation, outcome=outcome)
        assert recorder.await_count == (1 if written else 0)

    @pytest.mark.asyncio
    async def test_unscoped_row_not_attributed_to_the_caller_writes_nothing(self):
        # Like the agent branch: no target workspace and no deny attribution
        # → no row, never the account's current workspace by guess.
        set_history_principal("session", session_ref="u" * 32)
        with ExitStack() as stack:
            recorder = _emit_patches(stack)
            await _emit(operation="forget", workspace_id=None, context_id=None)
        recorder.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_unscoped_deny_attributed_to_the_caller_is_written(self):
        set_history_principal("session", session_ref="u" * 32)
        with ExitStack() as stack:
            recorder = _emit_patches(stack)
            await _emit(outcome="denied", workspace_id=None, attribute_to_caller=True)
        assert recorder.await_count == 1
        assert recorder.await_args.kwargs["workspace_id"] is None


class TestFieldMapping:
    @pytest.mark.asyncio
    async def test_session(self):
        set_history_principal("session", session_ref="s" * 32, credential_id="ignored")
        with ExitStack() as stack:
            recorder = _emit_patches(stack)
            await _emit(result_count=2)
        kw = recorder.await_args.kwargs
        assert kw["principal_type"] == "session"
        assert kw["auth_session_ref"] == "s" * 32
        assert kw["credential_id"] is None
        assert kw["api_key_prefix"] is None
        assert kw["client_id"] is None
        assert kw["agent_id"] is None
        assert kw["workspace_id"] == WS_TARGET
        assert kw["context_id"] == CTX
        assert kw["result_count"] == 2
        assert kw["require_live_user"] is True
        assert kw["surface"] == "rest"

    @pytest.mark.asyncio
    async def test_plain_api_key(self):
        set_history_principal(
            "api_key",
            credential_id="akey_" + "a" * 22,
            key_prefix="kagura_abc123",
            session_ref="never-on-a-key-row",
        )
        with ExitStack() as stack:
            recorder = _emit_patches(stack)
            await _emit()
        kw = recorder.await_args.kwargs
        assert kw["principal_type"] == "api_key"
        assert kw["credential_id"] == "akey_" + "a" * 22
        assert kw["api_key_prefix"] == "kagura_abc123"
        assert kw["auth_session_ref"] is None
        assert kw["agent_id"] is None

    @pytest.mark.asyncio
    async def test_oauth_client_id_is_stored_as_history_stores_it(self):
        long_id = "c" * 100
        set_history_principal("oauth", client_id=long_id)
        with ExitStack() as stack:
            recorder = _emit_patches(stack)
            await _emit()
        kw = recorder.await_args.kwargs
        assert kw["principal_type"] == "oauth"
        assert kw["client_id"].startswith("sha256:")
        assert len(kw["client_id"]) == 48
        assert kw["credential_id"] is None and kw["auth_session_ref"] is None

    @pytest.mark.asyncio
    async def test_metadata_is_copied(self):
        set_history_principal("session")
        metadata = {"access": "read"}
        with ExitStack() as stack:
            recorder = _emit_patches(stack)
            await _emit(extra_metadata=metadata)
        assert recorder.await_args.kwargs["event_metadata"] == {"access": "read"}
        assert recorder.await_args.kwargs["event_metadata"] is not metadata


class TestQueryHash:
    @pytest.mark.asyncio
    async def test_per_account_hash(self):
        set_history_principal("session")
        hashes = []
        for user in ("person-1", "person-2"):
            with ExitStack() as stack:
                recorder = _emit_patches(stack)
                await _emit(operation="recall", user_id=user, query="same query")
            kw = recorder.await_args.kwargs
            assert "query" not in kw
            hashes.append(kw["query_hash"])
        assert hashes[0] != hashes[1]
        assert hashes[0] == person_query_hash("person-1", "same query")
        assert len(hashes[0]) == 64

    @pytest.mark.asyncio
    async def test_person_ignores_a_pre_hashed_value(self):
        set_history_principal("session")
        with ExitStack() as stack:
            recorder = _emit_patches(stack)
            await _emit(query_hash="f" * 64)
        assert recorder.await_args.kwargs["query_hash"] is None

    @pytest.mark.asyncio
    async def test_agent_rows_keep_the_deployment_keyed_hash(self):
        from config.settings import get_settings
        from utils.hashing import hmac_sha256_hex

        scope = SimpleNamespace(agent_id=AGENT_ID, workspace_id=WS_KEY, key_prefix=None)
        with ExitStack() as stack:
            recorder = _emit_patches(stack, scope=scope)
            await _emit(operation="recall", query="same query")
        expected = hmac_sha256_hex("same query", get_settings().audit_hmac_key)
        assert recorder.await_args.kwargs["query_hash"] == expected


class TestCallerScope:
    """D5: a deny row lands in the caller's scope, never the target's."""

    @pytest.mark.asyncio
    async def test_person_bound_scope_is_passed(self):
        set_history_principal("api_key", credential_id="k", scope_workspace_id=WS_KEY)
        with ExitStack() as stack:
            recorder = _emit_patches(stack)
            await _emit(outcome="denied", attribute_to_caller=True)
        kw = recorder.await_args.kwargs
        assert kw["workspace_id"] is None
        assert kw["caller_scope_workspace_id"] == WS_KEY

    @pytest.mark.asyncio
    async def test_mcp_binding_sets_the_scope(self):
        set_history_principal("oauth", client_id="client")
        set_history_scope_workspace(WS_KEY)
        assert get_history_principal().client_id == "client"
        with ExitStack() as stack:
            recorder = _emit_patches(stack)
            await _emit(outcome="denied", attribute_to_caller=True)
        assert recorder.await_args.kwargs["caller_scope_workspace_id"] == WS_KEY

    @pytest.mark.asyncio
    async def test_success_rows_keep_the_given_workspace(self):
        set_history_principal("session", scope_workspace_id=WS_KEY)
        with ExitStack() as stack:
            recorder = _emit_patches(stack)
            await _emit()
        kw = recorder.await_args.kwargs
        assert kw["workspace_id"] == WS_TARGET
        assert kw["caller_scope_workspace_id"] is None

    @pytest.mark.asyncio
    async def test_agent_rows_use_the_key_workspace(self):
        set_history_principal("api_key", credential_id="akey_agent", key_prefix="kagura_x")
        scope = SimpleNamespace(agent_id=AGENT_ID, workspace_id=WS_KEY, key_prefix="kagura_x")
        with ExitStack() as stack:
            recorder = _emit_patches(stack, scope=scope)
            await _emit(outcome="denied", attribute_to_caller=True)
        kw = recorder.await_args.kwargs
        assert kw["workspace_id"] == WS_KEY
        # #3165: the agent key's public id on agent rows too.
        assert kw["credential_id"] == "akey_agent"

    @pytest.mark.asyncio
    async def test_agent_without_key_workspace_writes_nothing(self):
        scope = SimpleNamespace(agent_id=AGENT_ID, workspace_id=None, key_prefix=None)
        with ExitStack() as stack:
            recorder = _emit_patches(stack, scope=scope)
            await _emit(outcome="denied", attribute_to_caller=True)
        recorder.assert_not_awaited()


# ---------------------------------------------------------------- record


class _FakeDb:
    """An independent session: the guard's result, then add + commit."""

    def __init__(self, *, live=("row",), execute_raises=None, commit_delay=0.0):
        self.live = live
        self.execute_raises = execute_raises
        self.commit_delay = commit_delay
        self.statements: list = []
        self.added: list = []
        self.committed = 0

    async def execute(self, stmt):
        self.statements.append(stmt)
        if self.execute_raises is not None:
            raise self.execute_raises
        return SimpleNamespace(first=lambda: self.live)

    def add(self, row):
        self.added.append(row)

    async def commit(self):
        if self.commit_delay:
            await asyncio.sleep(self.commit_delay)
        self.committed += 1


def _patch_get_db(stack: ExitStack, db: _FakeDb, *, close_delay: float = 0.0) -> list[bool]:
    """Patch ``get_db``; the returned list gets ``True`` once its teardown ends."""
    closed: list[bool] = []

    async def gen():
        try:
            yield db
        finally:
            if close_delay:
                await asyncio.sleep(close_delay)  # a slow rollback / session.close()
            closed.append(True)

    stack.enter_context(patch("db.base.get_db", new=gen))
    return closed


async def _record(**overrides) -> None:
    kwargs = {
        "user_id": "person-1",
        "principal_type": "session",
        "operation": "reference",
        "outcome": "denied",
        "surface": "rest",
        "require_live_user": True,
    }
    kwargs.update(overrides)
    await record_memory_access_event(**kwargs)


class TestLiveUserGuard:
    @pytest.mark.asyncio
    async def test_guard_locks_the_user_row_for_key_share(self):
        db = _FakeDb(live=(WS_CURRENT,))
        with ExitStack() as stack:
            _patch_get_db(stack, db)
            await _record()
        lock, guard = db.statements
        assert "lock_timeout = '500ms'" in str(lock)
        compiled = str(guard.compile(dialect=_pg()))
        assert "FOR KEY SHARE" in compiled
        assert "users" in compiled
        (row,) = db.added
        assert row.workspace_id == WS_CURRENT
        assert db.committed == 1

    @pytest.mark.asyncio
    async def test_account_gone_writes_nothing(self):
        db = _FakeDb(live=None)
        with ExitStack() as stack:
            _patch_get_db(stack, db)
            debug = stack.enter_context(patch(f"{WRITER}.logger.debug"))
            await _record(workspace_id=WS_TARGET)
        assert db.added == [] and db.committed == 0
        assert debug.call_args.args[0] == "mae_person_row_skipped"

    @pytest.mark.asyncio
    async def test_lock_timeout_drops_the_row_and_returns(self):
        db = _FakeDb(execute_raises=RuntimeError("canceling statement due to lock timeout"))
        before = dropped_row_count()
        with ExitStack() as stack:
            _patch_get_db(stack, db)
            error = stack.enter_context(patch(f"{WRITER}.logger.error"))
            await _record()  # must not raise
        assert db.added == []
        assert error.call_args.args[0] == "memory_access_event_write_failed"
        assert "lock timeout" not in str(error.call_args.kwargs)
        assert dropped_row_count() == before + 1

    @pytest.mark.asyncio
    async def test_agent_rows_skip_the_guard(self):
        db = _FakeDb()
        with ExitStack() as stack:
            _patch_get_db(stack, db)
            await record_memory_access_event(
                workspace_id=WS_KEY,
                user_id="u",
                principal_type="api_key",
                operation="recall",
                outcome="success",
                surface="mcp",
                agent_id=AGENT_ID,
            )
        assert db.statements == []
        assert len(db.added) == 1


class TestWorkspaceOrder:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "given,caller,current,expected",
        [
            (WS_TARGET, WS_KEY, WS_CURRENT, WS_TARGET),
            (None, WS_KEY, WS_CURRENT, WS_KEY),
            (None, None, WS_CURRENT, WS_CURRENT),
            (None, None, None, None),
        ],
    )
    async def test_order(self, given, caller, current, expected):
        db = _FakeDb(live=(current,))
        with ExitStack() as stack:
            _patch_get_db(stack, db)
            await _record(workspace_id=given, caller_scope_workspace_id=caller)
        if expected is None:
            assert db.added == [] and db.committed == 0
        else:
            (row,) = db.added
            assert row.workspace_id == expected


class TestContextPrivate:
    @pytest.mark.asyncio
    async def test_filled_by_the_insert_when_not_given(self):
        from sqlalchemy.sql.elements import ClauseElement

        db = _FakeDb(live=(WS_CURRENT,))
        with ExitStack() as stack:
            _patch_get_db(stack, db)
            await _record(context_id=CTX)
        (row,) = db.added
        assert isinstance(row.context_private, ClauseElement)
        assert "contexts.is_private" in str(row.context_private)

    @pytest.mark.asyncio
    async def test_given_value_is_kept(self):
        db = _FakeDb(live=(WS_CURRENT,))
        with ExitStack() as stack:
            _patch_get_db(stack, db)
            await _record(context_id=CTX, context_private=False)
        assert db.added[0].context_private is False

    @pytest.mark.asyncio
    async def test_no_context_no_value(self):
        db = _FakeDb(live=(WS_CURRENT,))
        with ExitStack() as stack:
            _patch_get_db(stack, db)
            await _record()
        assert db.added[0].context_private is None


class TestDeadline:
    @pytest.mark.asyncio
    async def test_a_slow_write_is_dropped_within_the_deadline(self):
        assert MAE_WRITE_DEADLINE_S == 0.5
        db = _FakeDb(live=(WS_CURRENT,), commit_delay=5.0)
        before = dropped_row_count()
        with ExitStack() as stack:
            _patch_get_db(stack, db)
            error = stack.enter_context(patch(f"{WRITER}.logger.error"))
            started = time.monotonic()
            await _record()
            elapsed = time.monotonic() - started
        assert elapsed < 0.6 + 0.4  # the deadline plus scheduling slack
        assert db.committed == 0
        assert error.call_args.kwargs["error_type"] == "deadline"
        assert dropped_row_count() == before + 1

    @pytest.mark.asyncio
    async def test_a_slow_teardown_does_not_extend_the_deadline(self):
        # Cancelling the write still unwinds get_db() (rollback, session.close());
        # the caller must not wait for that unwind (Copilot review, PR #3179).
        db = _FakeDb(live=(WS_CURRENT,), commit_delay=5.0)
        before = dropped_row_count()
        with ExitStack() as stack:
            closed = _patch_get_db(stack, db, close_delay=1.5)
            error = stack.enter_context(patch(f"{WRITER}.logger.error"))
            started = time.monotonic()
            await _record()
            elapsed = time.monotonic() - started
            assert elapsed < 0.6 + 0.4  # not 0.5 s + the 1.5 s teardown
            assert closed == []  # the teardown is still running, detached
            assert error.call_args.kwargs["error_type"] == "deadline"
            assert dropped_row_count() == before + 1
            # The detached write is still referenced and finishes its teardown.
            pending = set(writer._write_tasks)
            assert pending
            await asyncio.gather(*pending, return_exceptions=True)
        assert closed == [True]
        assert db.committed == 0
        assert not (pending & writer._write_tasks)

    @pytest.mark.asyncio
    async def test_a_cancelled_caller_cancels_the_write(self):
        db = _FakeDb(live=(WS_CURRENT,), commit_delay=5.0)
        with ExitStack() as stack:
            closed = _patch_get_db(stack, db)
            stack.enter_context(patch(f"{WRITER}.logger.error"))
            caller = asyncio.create_task(_record())
            await asyncio.sleep(0.05)
            pending = set(writer._write_tasks)
            caller.cancel()
            with pytest.raises(asyncio.CancelledError):
                await caller
            await asyncio.gather(*pending, return_exceptions=True)
        assert all(t.cancelled() for t in pending)
        assert closed == [True]
        assert db.committed == 0

    @pytest.mark.asyncio
    async def test_the_caller_of_emit_returns_within_the_deadline(self):
        set_history_principal("session")
        db = _FakeDb(live=(WS_CURRENT,), commit_delay=5.0)
        with ExitStack() as stack:
            _patch_get_db(stack, db)
            stack.enter_context(patch(f"{WRITER}.people_level", return_value="all"))
            stack.enter_context(patch("auth.agent_scope.get_agent_scope", return_value=None))
            stack.enter_context(patch(f"{WRITER}.logger.error"))
            started = time.monotonic()
            await _emit()
            assert time.monotonic() - started < 1.0


def _pg():
    from sqlalchemy.dialects import postgresql

    return postgresql.dialect()


def test_writer_exports():
    assert writer.PERSON_PRINCIPAL_KINDS == frozenset({"session", "api_key", "oauth"})
