"""The user-fact mark as a plan feature (#3076), without a database.

Whether a context's workspace is judged: the deployment switch
(``USER_FACT_MARK_REQUIRE_PLAN``), the ``user_fact_mark`` plan feature and the
state the search config reports. The DB-backed half is in
tests/integration/test_3076_user_fact_mark_plan_db.py.
"""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from services import user_fact_mark_policy as policy


def _settings(*, gated: bool) -> SimpleNamespace:
    return SimpleNamespace(user_fact_mark_require_plan=gated)


@pytest.fixture
def gate_on():
    with patch("config.settings.get_settings", return_value=_settings(gated=True)):
        yield


@pytest.fixture
def gate_off():
    with patch("config.settings.get_settings", return_value=_settings(gated=False)):
        yield


# ------------------------------------------------------------------ settings


def test_the_gate_is_off_by_default_and_read_from_the_environment(monkeypatch):
    from config.settings import Settings

    assert Settings.model_fields["user_fact_mark_require_plan"].default is False
    monkeypatch.delenv("USER_FACT_MARK_REQUIRE_PLAN", raising=False)
    assert Settings().user_fact_mark_require_plan is False
    monkeypatch.setenv("USER_FACT_MARK_REQUIRE_PLAN", "true")
    assert Settings().user_fact_mark_require_plan is True


def test_mark_gated_follows_the_setting():
    with patch("config.settings.get_settings", return_value=_settings(gated=True)):
        assert policy.mark_gated() is True
    with patch("config.settings.get_settings", return_value=_settings(gated=False)):
        assert policy.mark_gated() is False


# ---------------------------------------------------------------- the tiers


@pytest.mark.parametrize(
    ("plan", "expected"),
    [
        ("free", False),
        ("basic", True),
        ("pro", True),
        ("promax", True),
        (None, False),
        ("nope", False),
    ],
)
def test_the_feature_is_on_the_paid_tiers_only(plan, expected):
    assert policy.plan_allows_mark(plan) is expected


def test_a_features_override_is_honoured():
    from config import plan_tiers

    free = replace(
        plan_tiers.PLAN_TIERS["free"],
        features=plan_tiers.PLAN_TIERS["free"].features | {"user_fact_mark"},
    )
    basic = replace(
        plan_tiers.PLAN_TIERS["basic"],
        features=plan_tiers.PLAN_TIERS["basic"].features - {"user_fact_mark"},
    )
    tiers = {**plan_tiers.PLAN_TIERS, "free": free, "basic": basic}
    with patch.dict(plan_tiers.PLAN_TIERS, tiers):
        assert policy.plan_allows_mark("free") is True
        assert policy.plan_allows_mark("basic") is False


def test_the_registry_declares_the_feature():
    from config.plan_tiers import (
        FEATURE_ENFORCEMENT,
        FEATURE_MIN_PLANS,
        KNOWN_FEATURES,
        FeatureEnforcement,
    )

    assert policy.USER_FACT_MARK_FEATURE == "user_fact_mark"
    assert "user_fact_mark" in KNOWN_FEATURES
    assert FEATURE_MIN_PLANS["user_fact_mark"] == "basic"
    assert FEATURE_ENFORCEMENT["user_fact_mark"].mode is FeatureEnforcement.CONDITIONAL
    assert "USER_FACT_MARK_REQUIRE_PLAN" in FEATURE_ENFORCEMENT["user_fact_mark"].note


# ------------------------------------------------------------ the plan read


def _db(plan: str | None) -> MagicMock:
    db = MagicMock()
    db.scalar = AsyncMock(return_value=plan)
    return db


@pytest.mark.asyncio
async def test_the_plan_is_read_through_the_contexts_workspace():
    db = _db("pro")
    assert await policy.context_plan_name(db, uuid4()) == "pro"
    (stmt,), _ = db.scalar.await_args
    assert " ".join(str(stmt).split()) == (
        "SELECT workspaces.plan_name FROM contexts JOIN workspaces "
        "ON workspaces.id = contexts.workspace_id WHERE contexts.id = :id_1"
    )


@pytest.mark.asyncio
async def test_a_missing_context_has_no_plan():
    assert await policy.context_plan_name(_db(None), uuid4()) is None


@pytest.mark.asyncio
async def test_a_failed_plan_read_raises():
    db = MagicMock()
    db.scalar = AsyncMock(side_effect=ConnectionError("down"))
    with pytest.raises(ConnectionError):
        await policy.context_plan_name(db, uuid4())


# ------------------------------------------------- mark_runs_for_context


@pytest.mark.asyncio
async def test_mark_off_runs_nothing_and_reads_nothing(gate_on):
    db = _db("pro")
    with patch("services.user_fact_mark.mark_enabled", return_value=False):
        assert await policy.mark_runs_for_context(db, uuid4()) is False
        assert await policy.mark_state(db, uuid4(), setting="auto") == "off"
    db.scalar.assert_not_awaited()


@pytest.mark.asyncio
async def test_gate_off_runs_for_every_plan_without_a_read(gate_off):
    db = _db("free")
    with patch("services.user_fact_mark.mark_enabled", return_value=True):
        assert await policy.mark_runs_for_context(db, uuid4()) is True
        assert await policy.mark_state(db, uuid4(), setting="auto") == "on"
    db.scalar.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("plan", "runs", "state"),
    [("free", False, "plan"), ("basic", True, "on"), ("promax", True, "on"), (None, False, "plan")],
)
async def test_gate_on_reads_the_plan(gate_on, plan, runs, state):
    with patch("services.user_fact_mark.mark_enabled", return_value=True):
        assert await policy.mark_runs_for_context(_db(plan), uuid4()) is runs
        assert await policy.mark_state(_db(plan), uuid4(), setting="auto") == state


# ------------------------------------------------- the reported state


class _Nested:
    def __init__(self, calls: list[str]) -> None:
        self.calls = calls

    async def __aenter__(self):
        self.calls.append("savepoint")
        return self

    async def __aexit__(self, exc_type, *exc):
        self.calls.append("rollback" if exc_type else "release")
        return False


def _nested_db(*, plan: str | None = None, error: Exception | None = None) -> MagicMock:
    db = MagicMock()
    db.calls = []
    db.begin_nested = MagicMock(side_effect=lambda: _Nested(db.calls))
    db.scalar = AsyncMock(return_value=plan, side_effect=error)
    return db


@pytest.mark.asyncio
async def test_the_reported_state_reads_in_a_savepoint(gate_on):
    db = _nested_db(plan="free")
    with patch("services.user_fact_mark.mark_enabled", return_value=True):
        assert await policy.reported_mark_state(db, uuid4(), setting="auto") == "plan"
    assert db.calls == ["savepoint", "release"]


@pytest.mark.asyncio
async def test_a_failed_read_reports_no_state_and_logs_once(gate_on):
    db = _nested_db(error=ConnectionError("down"))
    with (
        patch("services.user_fact_mark.mark_enabled", return_value=True),
        patch.object(policy, "logger") as log,
    ):
        assert await policy.reported_mark_state(db, uuid4(), setting="auto") is None
    assert db.calls == ["savepoint", "rollback"]
    assert [c.args for c in log.warning.call_args_list] == [("user_fact_mark_state_load_failed",)]


@pytest.mark.asyncio
async def test_off_and_ungated_states_open_no_savepoint(gate_off):
    db = _nested_db(plan="free")
    with patch("services.user_fact_mark.mark_enabled", return_value=False):
        assert await policy.reported_mark_state(db, uuid4(), setting="auto") == "off"
    with patch("services.user_fact_mark.mark_enabled", return_value=True):
        assert await policy.reported_mark_state(db, uuid4(), setting="auto") == "on"
    assert db.calls == []
    db.scalar.assert_not_awaited()


# ------------------------------------------------- #3095: the context setting


@pytest.mark.parametrize(
    ("config", "expected"),
    [
        (None, "auto"),
        (SimpleNamespace(), "auto"),
        (SimpleNamespace(user_fact_mark="auto"), "auto"),
        (SimpleNamespace(user_fact_mark="off"), "off"),
        (SimpleNamespace(user_fact_mark="always"), "off"),
        (SimpleNamespace(user_fact_mark=None), "off"),
        (SimpleNamespace(user_fact_mark=""), "off"),
        # A bare MagicMock's attribute is a mock, not "auto": fail closed.
        (MagicMock(), "off"),
    ],
)
def test_stored_mark_setting(config, expected):
    assert policy.stored_mark_setting(config) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("setting", ["auto", "off"])
async def test_mark_off_is_off_for_both_settings(gate_on, setting):
    db = _nested_db(plan="pro")
    with patch("services.user_fact_mark.mark_enabled", return_value=False):
        assert await policy.mark_state(db, uuid4(), setting=setting) == "off"
        assert await policy.reported_mark_state(db, uuid4(), setting=setting) == "off"
    assert db.calls == []
    db.scalar.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(("setting", "state"), [("auto", "on"), ("off", "context_off")])
async def test_ungated_answers_from_the_setting_without_a_query(gate_off, setting, state):
    db = _nested_db(plan="free")
    with patch("services.user_fact_mark.mark_enabled", return_value=True):
        assert await policy.mark_state(db, uuid4(), setting=setting) == state
        assert await policy.reported_mark_state(db, uuid4(), setting=setting) == state
    assert db.calls == []
    db.scalar.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(("setting", "state"), [("auto", "on"), ("off", "context_off")])
async def test_gated_with_the_feature_answers_from_the_setting(gate_on, setting, state):
    with patch("services.user_fact_mark.mark_enabled", return_value=True):
        assert await policy.mark_state(_db("pro"), uuid4(), setting=setting) == state
        db = _nested_db(plan="pro")
        assert await policy.reported_mark_state(db, uuid4(), setting=setting) == state
    assert db.calls == ["savepoint", "release"]


@pytest.mark.asyncio
@pytest.mark.parametrize("setting", ["auto", "off"])
async def test_gated_without_the_feature_is_plan_for_both_settings(gate_on, setting):
    with patch("services.user_fact_mark.mark_enabled", return_value=True):
        assert await policy.mark_state(_db("free"), uuid4(), setting=setting) == "plan"
        db = _nested_db(plan="free")
        assert await policy.reported_mark_state(db, uuid4(), setting=setting) == "plan"


@pytest.mark.asyncio
@pytest.mark.parametrize("setting", ["auto", "off"])
async def test_a_failed_read_is_none_for_both_settings(gate_on, setting):
    db = _nested_db(error=ConnectionError("down"))
    with patch("services.user_fact_mark.mark_enabled", return_value=True):
        assert await policy.reported_mark_state(db, uuid4(), setting=setting) is None
