"""#3245: the experimental Sleep job switches under the lane-settings gate.

The REST field of a switch arrives with its job; until then the gate covers
the switches dormantly. These tests carry them on a subclass of the update
model, which is how a job's change will add them: an editor's change is
refused, the stored value is dropped, only the person's own credential (not
an agent-bound, delegated or connector key) changes a switch, and a real
change is named for the operation history. The history
vocabulary and its labels in both web catalogues are pinned here too.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest

from models.schemas import ContextSearchConfigResponse, ContextSearchConfigUpdate
from services.permission_service import (
    LANE_SETTINGS_FIELDS,
    SLEEP_JOB_SWITCH_FIELDS,
    gate_lane_settings_change,
    lane_settings_changed,
)
from tests.api.test_search_config_user_fact_mark_setting import _BASE, _perms, _put, _stored
from utils.exceptions import AuthorizationError

REPO = Path(__file__).resolve().parents[3]


class _WithSwitches(ContextSearchConfigUpdate):
    """The update model as a job's change will extend it."""

    sleep_lane_picker: bool | None = None
    sleep_lane_questions: bool | None = None
    sleep_topic_bundles: str | None = None


@pytest.fixture
def jobs_on(monkeypatch):
    from config.settings import get_settings

    monkeypatch.setattr(get_settings(), "sleep_experimental_jobs_enabled", True)


def _switches(picker=False, questions=False, bundles="off", **caps) -> SimpleNamespace:
    return SimpleNamespace(
        sleep_lane_picker=picker,
        sleep_lane_questions=questions,
        sleep_topic_bundles=bundles,
        user_facts_lane_rows=caps.get("rows"),
        user_facts_lane_chars=caps.get("chars"),
    )


async def _gate(update, *, current, owner: bool):
    perms = _perms(owner=owner)
    out = await gate_lane_settings_change(perms, "u-1", uuid4(), update, current=current)
    return out, perms


@pytest.fixture(autouse=True)
def _no_agent():
    from auth.agent_scope import set_agent_scope
    from auth.credential_delegation import set_credential_connector, set_credential_delegated

    set_agent_scope(None)
    yield
    set_agent_scope(None)
    set_credential_delegated(False)
    set_credential_connector(False)


def _connector_key(monkeypatch) -> None:
    """A connector's shared key on a route ``CONNECTOR_KEY_SCOPE=log`` lets it reach."""
    from auth.credential_delegation import set_credential_connector_from_verified
    from config.settings import get_settings

    monkeypatch.setattr(get_settings(), "connector_key_scope", "log")
    set_credential_connector_from_verified(SimpleNamespace(connector_scoped=True))


def _delegated_key(monkeypatch) -> None:
    """A key a workspace owner issued for the holder."""
    from auth.credential_delegation import set_credential_delegated_from_verified

    set_credential_delegated_from_verified(SimpleNamespace(issued_by_user_id="ws-owner"))


_NOT_OWN = {"connector": _connector_key, "delegated": _delegated_key}


def test_the_gate_names_the_caps_and_the_switches():
    assert LANE_SETTINGS_FIELDS == (
        "user_facts_lane_rows",
        "user_facts_lane_chars",
        "sleep_lane_picker",
        "sleep_lane_questions",
        "sleep_topic_bundles",
    )


def test_the_released_update_model_has_the_switch_fields_of_built_jobs():
    """The REST field of a job arrives with the job's change: the lane picker's
    with its phase (#3245 PR 3), ``sleep_topic_bundles`` with the topic bundle
    job (#3245 PR 4), ``sleep_lane_questions`` with the questions (#3245 PR 5):
    every job switch now."""
    exposed = set(SLEEP_JOB_SWITCH_FIELDS) & set(ContextSearchConfigUpdate.model_fields)
    assert exposed == {"sleep_lane_picker", "sleep_lane_questions", "sleep_topic_bundles"}
    assert "sleep_lane_questions" in ContextSearchConfigResponse.model_fields


@pytest.mark.asyncio
async def test_an_update_without_a_lane_setting_passes_unchecked():
    update = ContextSearchConfigUpdate(**_BASE)
    out, perms = await _gate(update, current=_switches(picker=True), owner=False)
    assert out is update
    perms.check_context_owner.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("current", "sent"),
    [
        (_switches(), {"sleep_lane_picker": True}),
        (_switches(picker=True), {"sleep_lane_picker": False}),
        (_switches(), {"sleep_lane_questions": True}),
        (_switches(), {"sleep_topic_bundles": "timeline"}),
        (_switches(bundles="timeline"), {"sleep_topic_bundles": "qa"}),
        (None, {"sleep_topic_bundles": "qa"}),
    ],
    ids=["picker-on", "picker-off", "questions-on", "bundles-on", "bundles-form", "no-row"],
)
async def test_an_editor_changing_a_switch_is_refused(current, sent):
    with pytest.raises(AuthorizationError) as exc:
        await _gate(_WithSwitches(**_BASE, **sent), current=current, owner=False)
    assert exc.value.status_code == 403
    assert exc.value.error_code == "AUTH-101"
    assert exc.value.reason == "lane_settings_owner_only"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("current", "sent"),
    [
        (_switches(picker=True), {"sleep_lane_picker": True}),
        (_switches(), {"sleep_lane_questions": False}),
        (_switches(bundles="qa"), {"sleep_topic_bundles": "qa"}),
        (None, {"sleep_topic_bundles": "off", "sleep_lane_picker": False}),
        (MagicMock(), {"sleep_lane_picker": False, "sleep_topic_bundles": "off"}),
    ],
    ids=["picker", "questions", "bundles", "no-row", "mock-row"],
)
async def test_the_stored_value_from_an_editor_is_dropped_unchecked(current, sent):
    update = _WithSwitches(**{**_BASE, "use_rerank": True}, **sent)
    out, perms = await _gate(update, current=current, owner=False)
    perms.check_context_owner.assert_not_awaited()
    assert not set(SLEEP_JOB_SWITCH_FIELDS) & out.model_fields_set
    assert lane_settings_changed(out) == []
    assert type(out) is _WithSwitches
    assert out.use_rerank is True


@pytest.mark.asyncio
async def test_an_owner_change_is_kept_and_named():
    update = _WithSwitches(
        **_BASE, sleep_lane_picker=True, sleep_topic_bundles="off", user_facts_lane_rows=5
    )
    out, perms = await _gate(update, current=_switches(rows=2), owner=True)
    perms.check_context_owner.assert_awaited_once()
    assert out.sleep_lane_picker is True
    assert lane_settings_changed(out) == ["user_facts_lane_rows", "sleep_lane_picker"]


@pytest.mark.asyncio
@pytest.mark.parametrize("owner", [True, False], ids=["owner", "editor"])
async def test_an_agent_bound_credential_cannot_change_a_switch(owner):
    from auth.agent_scope import AgentScope, set_agent_scope

    set_agent_scope(AgentScope(agent_id=uuid4(), enforcement_mode="enforce"))
    with pytest.raises(AuthorizationError) as exc:
        await _gate(
            _WithSwitches(**_BASE, sleep_lane_questions=True), current=_switches(), owner=owner
        )
    assert exc.value.error_code == "AUTH-101"
    assert exc.value.reason == "own_credential_required"


@pytest.mark.asyncio
async def test_an_agent_bound_owner_may_still_change_a_cap_or_send_a_stored_switch():
    """The agent rule is for a real change of a job switch only."""
    from auth.agent_scope import AgentScope, set_agent_scope

    set_agent_scope(AgentScope(agent_id=uuid4(), enforcement_mode="enforce"))
    update = _WithSwitches(**_BASE, user_facts_lane_rows=5, sleep_lane_picker=True)
    out, perms = await _gate(update, current=_switches(picker=True), owner=True)
    perms.check_context_owner.assert_awaited_once()
    assert lane_settings_changed(out) == ["user_facts_lane_rows"]


@pytest.mark.asyncio
@pytest.mark.parametrize("credential", sorted(_NOT_OWN))
@pytest.mark.parametrize("owner", [True, False], ids=["owner", "editor"])
async def test_a_connector_or_delegated_key_cannot_change_a_switch(monkeypatch, credential, owner):
    """The read rule of the jobs' output (``own_credential``) governs the change too."""
    _NOT_OWN[credential](monkeypatch)
    with pytest.raises(AuthorizationError) as exc:
        await _gate(
            _WithSwitches(**_BASE, sleep_topic_bundles="qa"), current=_switches(), owner=owner
        )
    assert exc.value.status_code == 403
    assert exc.value.error_code == "AUTH-101"
    assert exc.value.reason == "own_credential_required"


@pytest.mark.asyncio
@pytest.mark.parametrize("credential", sorted(_NOT_OWN))
async def test_a_connector_or_delegated_key_may_send_the_stored_switch_or_change_a_cap(
    monkeypatch, credential
):
    """Sending the stored value is no change; a cap keeps the owner rule alone."""
    _NOT_OWN[credential](monkeypatch)
    update = _WithSwitches(
        **_BASE, user_facts_lane_rows=5, sleep_lane_picker=True, sleep_topic_bundles="off"
    )
    out, perms = await _gate(update, current=_switches(picker=True), owner=True)
    perms.check_context_owner.assert_awaited_once()
    assert lane_settings_changed(out) == ["user_facts_lane_rows"]

    stored_only = _WithSwitches(**_BASE, sleep_lane_picker=True)
    out, perms = await _gate(stored_only, current=_switches(picker=True), owner=False)
    perms.check_context_owner.assert_not_awaited()
    assert lane_settings_changed(out) == []


@pytest.mark.asyncio
async def test_rest_a_switch_change_writes_one_history_event_naming_it():
    with patch("api.routes.context_search_config.record_operation") as record:
        stored = _stored()
        for name, value in vars(_switches()).items():
            setattr(stored, name, value)
        _, repo, _ = await _put(
            _WithSwitches(**_BASE, sleep_topic_bundles="timeline", sleep_lane_picker=False),
            stored=stored,
            owner=True,
        )
    record.assert_called_once()
    assert record.call_args.kwargs["changed_fields"] == ["sleep_topic_bundles"]
    assert repo.update.await_args.args[1].sleep_topic_bundles == "timeline"


def _agent_key(_monkeypatch) -> None:
    """An agent-bound key."""
    from auth.agent_scope import AgentScope, set_agent_scope

    set_agent_scope(AgentScope(agent_id=uuid4(), enforcement_mode="enforce"))


_NOT_OWN_REST = {**_NOT_OWN, "agent": _agent_key}


def _stored_switches(bundles: str) -> SimpleNamespace:
    stored = _stored()
    for name, value in vars(_switches(bundles=bundles)).items():
        setattr(stored, name, value)
    return stored


@pytest.mark.asyncio
@pytest.mark.parametrize("credential", sorted(_NOT_OWN_REST))
async def test_rest_the_bundle_field_needs_the_persons_own_credential(monkeypatch, credential):
    """The released ``sleep_topic_bundles`` field (#3245), not a test subclass:
    an owner on an agent-bound, delegated or connector key changes nothing."""
    _NOT_OWN_REST[credential](monkeypatch)
    order: list[str] = []
    with patch("api.routes.context_search_config.record_operation") as record:
        with pytest.raises(AuthorizationError) as exc:
            await _put(
                ContextSearchConfigUpdate(**_BASE, sleep_topic_bundles="timeline"),
                stored=_stored_switches("off"),
                owner=True,
                order=order,
            )
    assert exc.value.status_code == 403
    assert exc.value.error_code == "AUTH-101"
    assert exc.value.reason == "own_credential_required"
    assert "update" not in order
    record.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("credential", sorted(_NOT_OWN_REST))
async def test_rest_the_stored_bundle_value_on_a_key_not_their_own_is_a_no_op(
    monkeypatch, credential
):
    """Sending the stored value is no change, so the credential rule is not reached."""
    _NOT_OWN_REST[credential](monkeypatch)
    with patch("api.routes.context_search_config.record_operation") as record:
        perms, repo, _ = await _put(
            ContextSearchConfigUpdate(**_BASE, sleep_topic_bundles="timeline"),
            stored=_stored_switches("timeline"),
            owner=False,
        )
    perms.check_context_owner.assert_not_awaited()
    written = repo.update.await_args.args[1]
    assert "sleep_topic_bundles" not in written.model_fields_set
    record.assert_not_called()


# ------------------------------------------------------ history vocabulary


def test_the_lane_settings_are_in_the_history_vocabulary():
    from services.operation_history_writer import SAFE_FIELDS

    assert set(LANE_SETTINGS_FIELDS) <= SAFE_FIELDS


@pytest.mark.parametrize("lang", ["en", "ja"])
def test_every_history_field_has_a_label(lang):
    """The history page renders ``operationHistory.fields.<name>`` for each
    stored name; a missing key shows the raw key path."""
    from services.operation_history_writer import SAFE_FIELDS

    catalogue = json.loads((REPO / f"frontend/src/messages/{lang}.json").read_text())
    labels = catalogue["operationHistory"]["fields"]
    assert SAFE_FIELDS <= set(labels), sorted(SAFE_FIELDS - set(labels))
    assert all(isinstance(labels[name], str) and labels[name] for name in SAFE_FIELDS)


# --- #3245 PR 3: sleep_jobs_state on the search-config response ------------


@pytest.mark.asyncio
async def test_sleep_jobs_state_reads_nothing_while_the_switch_is_off():
    from api.routes.context_search_config import reported_sleep_jobs_state

    db = MagicMock()
    state = await reported_sleep_jobs_state(db, uuid4(), _switches())
    assert state == {
        "sleep_lane_picker": "off",
        "sleep_lane_questions": "off",
        "sleep_topic_bundles": "off",
    }
    db.get.assert_not_called()


@pytest.mark.asyncio
async def test_sleep_jobs_state_reads_nothing_while_the_deployment_switch_is_off():
    """#3245 PR 5: with SLEEP_EXPERIMENTAL_JOBS_ENABLED off a switch that is on
    reads deployment_off (what job_states would answer) and nothing is read."""
    from api.routes.context_search_config import reported_sleep_jobs_state

    db = MagicMock()
    state = await reported_sleep_jobs_state(db, uuid4(), _switches(questions=True))
    assert state == {
        "sleep_lane_picker": "off",
        "sleep_lane_questions": "deployment_off",
        "sleep_topic_bundles": "off",
    }
    db.get.assert_not_called()


@pytest.mark.asyncio
async def test_sleep_jobs_state_is_the_runs_answer_for_the_exposed_switches(jobs_on):
    from unittest.mock import AsyncMock

    from api.routes.context_search_config import reported_sleep_jobs_state

    class _Nested:
        async def __aenter__(self):
            return None

        async def __aexit__(self, *_exc):
            return False

    context = SimpleNamespace(id=uuid4(), workspace_id=uuid4())
    db = MagicMock()
    db.begin_nested = MagicMock(return_value=_Nested())
    db.get = AsyncMock(side_effect=[context, None])
    states = {
        "sleep_lane_picker": "not_private",
        "sleep_lane_questions": "off",
        "sleep_topic_bundles": "on",
    }
    with patch(
        "api.routes.context_search_config.job_states", new=AsyncMock(return_value=states)
    ) as computed:
        state = await reported_sleep_jobs_state(db, context.id, _switches(picker=True))
    assert state == states
    assert computed.await_args.args[1] is context


@pytest.mark.asyncio
async def test_sleep_jobs_state_is_null_when_a_read_fails(jobs_on):
    from unittest.mock import AsyncMock

    from api.routes.context_search_config import reported_sleep_jobs_state

    class _Nested:
        async def __aenter__(self):
            return None

        async def __aexit__(self, *_exc):
            return False

    db = MagicMock()
    db.begin_nested = MagicMock(return_value=_Nested())
    db.get = AsyncMock(side_effect=RuntimeError("down"))
    assert await reported_sleep_jobs_state(db, uuid4(), _switches(picker=True)) is None
