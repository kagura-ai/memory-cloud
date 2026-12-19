"""#3245: the experimental Sleep jobs' shared policy (services.sleep_jobs_policy).

The deployment switch, the stored switches read strictly, ``job_states`` with
each of its values (first match wins, nothing read while every switch is off)
and the own-credential rule. The database side is in
tests/integration/test_3245_sleep_job_switches_db.py.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from config.settings import get_settings
from services import sleep_jobs_policy as policy
from utils.exceptions import AuthorizationError, WorkspaceSlotSuspendedError

_SWITCHES = policy.JOB_SWITCH_FIELDS


@pytest.fixture
def deployment(monkeypatch):
    """Set the deployment switch: ``deployment(True)``."""

    def _set(value: bool) -> None:
        monkeypatch.setattr(get_settings(), "sleep_experimental_jobs_enabled", value)

    _set(False)
    return _set


def _config(picker=False, questions=False, bundles="off", lane=True) -> SimpleNamespace:
    return SimpleNamespace(
        sleep_lane_picker=picker,
        sleep_lane_questions=questions,
        sleep_topic_bundles=bundles,
        user_facts_lane=lane,
    )


ALL_ON = {"picker": True, "questions": True, "bundles": "timeline"}


# ------------------------------------------------------------ the switches


def test_the_deployment_switch_is_off_by_default():
    from config.settings import Settings

    assert Settings(_env_file=None).sleep_experimental_jobs_enabled is False


def test_jobs_enabled_follows_the_setting(deployment):
    assert policy.jobs_enabled() is False
    deployment(True)
    assert policy.jobs_enabled() is True


@pytest.mark.parametrize(
    "row",
    [None, MagicMock(), _config(**ALL_ON)],
    ids=["missing-row", "mock-row", "real-row"],
)
def test_stored_jobs_are_all_off_with_the_deployment_switch_off(deployment, row):
    assert policy.stored_jobs(row) == policy.ALL_OFF
    assert policy.stored_jobs(row).any_on is False


@pytest.mark.parametrize("row", [None, MagicMock()], ids=["missing-row", "mock-row"])
def test_a_missing_or_mock_row_is_all_off_with_the_switch_on(deployment, row):
    deployment(True)
    assert policy.stored_jobs(row) == policy.ALL_OFF


def test_stored_jobs_read_the_row_with_the_switch_on(deployment):
    deployment(True)
    assert policy.stored_jobs(_config(**ALL_ON)) == policy.SleepJobs(
        lane_picker=True, lane_questions=True, topic_bundles="timeline"
    )
    assert policy.stored_jobs(_config(bundles="qa")).topic_bundles == "qa"
    assert policy.stored_jobs(_config(questions=True)).any_on is True


@pytest.mark.parametrize(
    ("picker", "bundles"),
    [(1, "weekly"), ("true", ""), (None, None), (MagicMock(), MagicMock())],
)
def test_anything_but_true_or_a_known_form_reads_off(deployment, picker, bundles):
    deployment(True)
    jobs = policy.stored_jobs(_config(picker=picker, bundles=bundles))
    assert jobs == policy.ALL_OFF


def test_the_bundle_forms_match_the_model_check():
    from models.config import SLEEP_TOPIC_BUNDLE_VALUES

    assert ("off", *policy.TOPIC_BUNDLE_FORMS) == SLEEP_TOPIC_BUNDLE_VALUES


def test_the_switch_columns_exist_with_their_defaults():
    from models.config import ContextSearchConfig

    table = ContextSearchConfig.__table__
    for name in _SWITCHES:
        column = table.c[name]
        assert column.nullable is False, name
    assert table.c.sleep_lane_picker.server_default.arg == "false"
    assert table.c.sleep_lane_questions.server_default.arg == "false"
    assert table.c.sleep_topic_bundles.server_default.arg == "off"
    assert table.c.sleep_topic_bundles.type.length == 10
    checks = {c.name: str(c.sqltext) for c in table.constraints if hasattr(c, "sqltext")}
    assert checks["sleep_topic_bundles_check"] == (
        "sleep_topic_bundles IN ('off', 'timeline', 'qa')"
    )


def test_the_migration_literals_match_the_models():
    """The f88 CHECK literals are the models', byte for byte."""
    import re
    from pathlib import Path

    from models.config import ContextSearchConfig
    from models.sleep import SleepReportLLMUsage

    source = (
        Path(__file__).resolve().parents[2] / "alembic/versions/f88_3245_sleep_job_switches.py"
    ).read_text()
    flat = re.sub(r'"\s*\n\s*"', "", source)
    bundles = next(
        c
        for c in ContextSearchConfig.__table__.constraints
        if c.name == "sleep_topic_bundles_check"
    )
    assert f"CHECK ({bundles.sqltext}) NOT VALID" in flat
    phase = next(
        c
        for c in SleepReportLLMUsage.__table__.constraints
        if c.name == "valid_sleep_report_llm_usage_phase"
    )
    assert f"CHECK ({phase.sqltext}) NOT VALID" in flat
    assert "'lane_select'" in str(phase.sqltext) and "'topic_bundle'" in str(phase.sqltext)


# -------------------------------------------------------------- job_states


def _context(**fields) -> SimpleNamespace:
    base = {
        "id": uuid4(),
        "workspace_id": uuid4(),
        "created_by": "creator-1",
        "sleep_mode": "full",
    }
    return SimpleNamespace(**{**base, **fields})


def _workspace(limit: int = 3) -> SimpleNamespace:
    return SimpleNamespace(effective_sleep_enabled_contexts_limit=limit)


class _Probes:
    """The five reads ``job_states`` may make, each a recording mock."""

    def __init__(
        self,
        *,
        slot: bool = False,
        managed: str | None = None,
        private: bool = True,
        shared: bool = False,
        writable: bool | BaseException = True,
    ) -> None:
        self.slot = AsyncMock(return_value=slot)
        self.modes = AsyncMock(side_effect=lambda _db, ids: {ids[0]: managed} if managed else {})
        self.private = AsyncMock(return_value=private)
        self.shared = AsyncMock(return_value=shared)
        self.write = AsyncMock(
            side_effect=writable if isinstance(writable, BaseException) else None,
            return_value=writable,
        )

    @property
    def calls(self) -> int:
        probes = (self.slot, self.modes, self.private, self.shared, self.write)
        return sum(m.await_count for m in probes)

    def patched(self) -> ExitStack:
        stack = ExitStack()
        stack.enter_context(patch("services.workspace_slot_gate.slot_suspended", self.slot))
        stack.enter_context(patch("services.sync_managed_guard.management_modes", self.modes))
        stack.enter_context(patch("services.turn_store.is_private_target", self.private))
        stack.enter_context(patch("services.turn_store.has_live_share_key", self.shared))
        stack.enter_context(patch("services.supersede_acceptance.can_write_edges", self.write))
        return stack


async def _states(config, *, context=None, workspace=None, probes=None):
    probes = probes or _Probes()
    db = MagicMock()
    with probes.patched():
        states = await policy.job_states(
            db, context or _context(), workspace or _workspace(), config
        )
    return states, probes, db


def _expect(picker: str, questions: str, bundles: str) -> dict[str, str]:
    return dict(zip(_SWITCHES, (picker, questions, bundles), strict=True))


@pytest.mark.asyncio
@pytest.mark.parametrize("row", [None, _config(), MagicMock()], ids=["no-row", "off", "mock"])
async def test_every_switch_off_reads_nothing(deployment, row):
    deployment(True)
    states, probes, db = await _states(row)
    assert states == _expect("off", "off", "off")
    assert probes.calls == 0
    assert db.mock_calls == []


@pytest.mark.asyncio
async def test_deployment_off_reads_nothing(deployment):
    states, probes, db = await _states(_config(**ALL_ON))
    assert states == _expect("deployment_off", "deployment_off", "deployment_off")
    assert probes.calls == 0
    assert db.mock_calls == []


@pytest.mark.asyncio
async def test_only_the_switches_that_are_on_get_a_reason(deployment):
    states, _, _ = await _states(_config(questions=True))
    assert states == _expect("off", "deployment_off", "off")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("context", "workspace", "probes"),
    [
        (_context(sleep_mode="edges_only"), _workspace(), _Probes()),
        (_context(sleep_mode="skip"), _workspace(), _Probes()),
        (_context(), _workspace(limit=0), _Probes()),
        (_context(), _workspace(), _Probes(slot=True)),
        (_context(), _workspace(), _Probes(managed="feed")),
        (_context(), _workspace(), _Probes(managed="stopping")),
    ],
    ids=["edges-only", "skip", "plan-suspended", "slot-suspended", "feed", "stopping"],
)
async def test_sleep_off_when_a_run_would_not_reach_the_phase(
    deployment, context, workspace, probes
):
    deployment(True)
    states, probes, _ = await _states(
        _config(**ALL_ON), context=context, workspace=workspace, probes=probes
    )
    assert states == _expect("sleep_off", "sleep_off", "sleep_off")
    # The lane checks are not reached.
    probes.private.assert_not_awaited()
    probes.write.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_manual_sync_target_still_runs(deployment):
    deployment(True)
    states, _, _ = await _states(_config(**ALL_ON), probes=_Probes(managed="manual"))
    assert states == _expect("on", "on", "on")


@pytest.mark.asyncio
async def test_lane_off_applies_to_the_lane_jobs_only(deployment):
    deployment(True)
    states, probes, _ = await _states(_config(**ALL_ON, lane=False))
    assert states == _expect("lane_off", "lane_off", "on")
    probes.private.assert_not_awaited()


@pytest.mark.asyncio
async def test_not_private_applies_to_the_lane_jobs_only(deployment):
    deployment(True)
    states, probes, _ = await _states(_config(**ALL_ON), probes=_Probes(private=False))
    assert states == _expect("not_private", "not_private", "on")
    probes.write.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_live_share_key_is_not_private_for_the_lane_jobs(deployment):
    """A share key reads the context, so its creator is not the one reader."""
    deployment(True)
    context = _context()
    states, probes, db = await _states(
        _config(**ALL_ON), context=context, probes=_Probes(shared=True)
    )
    assert states == _expect("not_private", "not_private", "on")
    probes.shared.assert_awaited_once_with(db, context.id)
    probes.write.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_shared_context_never_reads_the_share_keys(deployment):
    deployment(True)
    states, probes, _ = await _states(_config(**ALL_ON), probes=_Probes(private=False))
    assert states == _expect("not_private", "not_private", "on")
    probes.shared.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "writable", [False, WorkspaceSlotSuspendedError("suspended")], ids=["no-write", "slot-raised"]
)
async def test_not_writable_when_the_creator_cannot_write(deployment, writable):
    deployment(True)
    context = _context()
    states, probes, _ = await _states(
        _config(**ALL_ON), context=context, probes=_Probes(writable=writable)
    )
    assert states == _expect("not_writable", "not_writable", "on")
    kwargs = probes.write.await_args.kwargs
    assert kwargs == {
        "user_id": "creator-1",
        "workspace_id": context.workspace_id,
        "context_id": context.id,
    }


@pytest.mark.asyncio
async def test_on_with_one_read_of_each_lane_check(deployment):
    deployment(True)
    states, probes, _ = await _states(_config(**ALL_ON))
    assert states == _expect("on", "on", "on")
    assert probes.private.await_count == 1
    assert probes.shared.await_count == 1
    assert probes.write.await_count == 1


@pytest.mark.asyncio
async def test_bundles_alone_never_read_the_lane_checks(deployment):
    deployment(True)
    states, probes, _ = await _states(_config(bundles="qa", lane=False))
    assert states == _expect("off", "off", "on")
    probes.private.assert_not_awaited()
    probes.shared.assert_not_awaited()
    probes.write.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_write_probe_is_judged_without_the_callers_agent_or_delegation(deployment):
    """The run has no credential of the reader: an agent-bound or delegated
    caller must not turn ``on`` into ``not_writable`` (or back)."""
    from auth.agent_scope import AgentScope, get_agent_scope, set_agent_scope
    from auth.credential_delegation import credential_is_delegated, set_credential_delegated

    deployment(True)
    seen: list[tuple[object, bool]] = []
    probes = _Probes()

    async def _write(*_a, **_kw):
        seen.append((get_agent_scope(), credential_is_delegated()))
        return True

    probes.write = AsyncMock(side_effect=_write)
    scope = AgentScope(agent_id=uuid4(), enforcement_mode="enforce")
    set_agent_scope(scope)
    set_credential_delegated(True)
    try:
        states, _, _ = await _states(_config(picker=True), probes=probes)
        assert states[policy.SLEEP_LANE_PICKER] == "on"
        assert seen == [(None, False)]
        # Restored for the rest of the request.
        assert get_agent_scope() is scope
        assert credential_is_delegated() is True
    finally:
        set_agent_scope(None)


@pytest.mark.asyncio
async def test_the_write_probe_clears_and_restores_every_credential_flag(deployment):
    """A delegated or connector caller without an agent scope: the probe sees
    neither flag, and both are back when it returns."""
    from auth.agent_scope import set_agent_scope
    from auth.credential_delegation import (
        credential_is_connector,
        credential_is_delegated,
        set_credential_connector,
        set_credential_delegated,
    )

    deployment(True)
    seen: list[tuple[bool, bool]] = []
    probes = _Probes()

    async def _write(*_a, **_kw):
        seen.append((credential_is_delegated(), credential_is_connector()))
        return True

    probes.write = AsyncMock(side_effect=_write)
    set_agent_scope(None)
    set_credential_delegated(True)
    set_credential_connector(True)
    try:
        states, _, _ = await _states(_config(picker=True), probes=probes)
        assert states[policy.SLEEP_LANE_PICKER] == "on"
        assert seen == [(False, False)]
        assert credential_is_delegated() is True
        assert credential_is_connector() is True
    finally:
        set_agent_scope(None)


# -------------------------------------------------------- own credential


@pytest.fixture
def credential() -> Iterator[None]:
    from auth.agent_scope import set_agent_scope

    set_agent_scope(None)
    yield
    set_agent_scope(None)


def test_own_credential_for_a_plain_request(credential):
    assert policy.own_credential() is True
    policy.require_own_credential()


def test_an_agent_bound_credential_is_refused(credential):
    from auth.agent_scope import AgentScope, set_agent_scope

    set_agent_scope(AgentScope(agent_id=uuid4(), enforcement_mode="shadow"))
    assert policy.own_credential() is False
    with pytest.raises(AuthorizationError) as exc:
        policy.require_own_credential()
    assert exc.value.error_code == "AUTH-101"
    assert exc.value.reason == "own_credential_required"


def test_a_delegated_key_is_refused(credential):
    from auth.credential_delegation import set_credential_delegated

    set_credential_delegated(True)
    assert policy.own_credential() is False
    with pytest.raises(AuthorizationError):
        policy.require_own_credential()


def test_a_connector_key_is_refused(credential):
    """A connector's shared key speaks for its owner, not for the person on
    the other end of the connector (``get_mcp_notice_eligible`` on MCP)."""
    from auth.credential_delegation import set_credential_connector

    set_credential_connector(True)
    assert policy.own_credential() is False
    with pytest.raises(AuthorizationError) as exc:
        policy.require_own_credential()
    assert exc.value.reason == "own_credential_required"
