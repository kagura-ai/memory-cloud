"""The experimental Sleep jobs: switches, state and credential rule (#3245).

Three jobs, each behind a per-context switch on ``context_search_configs`` and
all behind one deployment switch, ``SLEEP_EXPERIMENTAL_JOBS_ENABLED``:

* ``sleep_lane_picker`` (job 1): Sleep selects rows for the user facts lane;
* ``sleep_lane_questions`` (job 2): Sleep asks the user when it is unsure;
* ``sleep_topic_bundles`` (job 3): ``'off'``, ``'timeline'`` or ``'qa'``.

This module holds what every job shares: whether the deployment runs them
(:func:`jobs_enabled`), what a context stores (:func:`stored_jobs`), why a
stored switch does or does not take effect (:func:`job_states`, computed from
the inputs a Sleep run reads) and the rule that a person's own credential is
needed to see what the jobs wrote (:func:`require_own_credential`). With every
switch off nothing here reads the database.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from config.settings import get_settings
from utils.exceptions import AuthorizationError

# The per-context switch columns, in the order of the jobs.
SLEEP_LANE_PICKER = "sleep_lane_picker"
SLEEP_LANE_QUESTIONS = "sleep_lane_questions"
SLEEP_TOPIC_BUNDLES = "sleep_topic_bundles"
JOB_SWITCH_FIELDS: tuple[str, ...] = (SLEEP_LANE_PICKER, SLEEP_LANE_QUESTIONS, SLEEP_TOPIC_BUNDLES)
# The jobs that retype rows for the user facts lane: they run only in a
# private context with the lane on, for a creator who can write there.
LANE_JOB_FIELDS: frozenset[str] = frozenset({SLEEP_LANE_PICKER, SLEEP_LANE_QUESTIONS})
# The stored values of ``sleep_topic_bundles`` that build bundles.
TOPIC_BUNDLE_FORMS: tuple[str, ...] = ("timeline", "qa")

# Why a stored switch does or does not take effect, first match wins.
STATE_OFF = "off"
STATE_DEPLOYMENT_OFF = "deployment_off"
STATE_SLEEP_OFF = "sleep_off"
STATE_LANE_OFF = "lane_off"
STATE_NOT_PRIVATE = "not_private"
STATE_NOT_WRITABLE = "not_writable"
STATE_ON = "on"
JOB_STATES: tuple[str, ...] = (
    STATE_OFF,
    STATE_DEPLOYMENT_OFF,
    STATE_SLEEP_OFF,
    STATE_LANE_OFF,
    STATE_NOT_PRIVATE,
    STATE_NOT_WRITABLE,
    STATE_ON,
)

OWN_CREDENTIAL_MESSAGE = (
    "Sign in with your own account or your own API key to read what Sleep's experimental jobs wrote"
)


def jobs_enabled() -> bool:
    """Whether this deployment runs the experimental Sleep jobs (env switch, default off)."""
    return get_settings().sleep_experimental_jobs_enabled is True


@dataclass(frozen=True)
class SleepJobs:
    """The job switches of one context.

    Attributes:
        lane_picker: Job 1 is on.
        lane_questions: Job 2 is on.
        topic_bundles: Job 3's form: ``'off'``, ``'timeline'`` or ``'qa'``.
    """

    lane_picker: bool = False
    lane_questions: bool = False
    topic_bundles: str = "off"

    @property
    def any_on(self) -> bool:
        """Whether at least one job is switched on."""
        return self.lane_picker or self.lane_questions or self.topic_bundles != "off"


ALL_OFF = SleepJobs()


def stored_switch(search_config: object, name: str) -> bool | str:
    """The stored value of one switch, read strictly.

    ``True`` only for a stored ``True`` and a bundle form only for one of
    :data:`TOPIC_BUNDLE_FORMS`; anything else (no row, NULL, a test double's
    attribute) reads as off (``False`` / ``'off'``).
    """
    value = getattr(search_config, name, None)
    if name == SLEEP_TOPIC_BUNDLES:
        return value if isinstance(value, str) and value in TOPIC_BUNDLE_FORMS else "off"
    return value is True


def _read_switches(search_config: object) -> SleepJobs:
    """The switches as stored, whatever the deployment switch says."""
    if search_config is None:
        return ALL_OFF
    return SleepJobs(
        lane_picker=stored_switch(search_config, SLEEP_LANE_PICKER) is True,
        lane_questions=stored_switch(search_config, SLEEP_LANE_QUESTIONS) is True,
        topic_bundles=str(stored_switch(search_config, SLEEP_TOPIC_BUNDLES)),
    )


def stored_jobs(search_config: object) -> SleepJobs:
    """The jobs a Sleep run of this context may list.

    All off while the deployment switch is off, for a missing row and for a
    row that is not a real one (a ``MagicMock`` config reads off: every
    comparison is ``is True`` or a membership test on a ``str``). No I/O.
    """
    if not jobs_enabled():
        return ALL_OFF
    return _read_switches(search_config)


async def job_states(
    db: Any, context: Any, workspace: Any, search_config: object
) -> dict[str, str]:
    """Why each job switch of ``context`` does or does not take effect.

    One value per switch column (:data:`JOB_SWITCH_FIELDS`), the first match
    of :data:`JOB_STATES` in order:

    * ``off``: the stored switch is off;
    * ``deployment_off``: ``SLEEP_EXPERIMENTAL_JOBS_ENABLED`` is off;
    * ``sleep_off``: a run would not reach the phase: the effective Sleep
      mode is not ``full`` (the stored mode, Sleep suspended by the plan, a
      slot-suspended workspace) or the context is sync-managed;
    * ``lane_off`` (lane jobs): the user facts lane is off;
    * ``not_private`` (lane jobs): the context is not private to its creator
      (``turn_store.is_private_target``) or a live share key reads it
      (``turn_store.has_live_share_key``: unrevoked and unexpired, as for
      stored turns);
    * ``not_writable`` (lane jobs): the context's creator cannot write there
      (``supersede_acceptance.can_write_edges``, judged as the run's own
      credential, not the caller's);
    * ``on``.

    Reads nothing while every stored switch is off (or while the deployment
    switch is off). Each later check is read once and only when a switch
    reaches it.

    Args:
        db: The session.
        context: The ``Context`` row.
        workspace: The context's ``Workspace`` row (``None`` reads as not
            suspended by the plan).
        search_config: The context's ``ContextSearchConfig`` row, or ``None``.
    """
    stored = _read_switches(search_config)
    on = {
        SLEEP_LANE_PICKER: stored.lane_picker,
        SLEEP_LANE_QUESTIONS: stored.lane_questions,
        SLEEP_TOPIC_BUNDLES: stored.topic_bundles != "off",
    }
    states = dict.fromkeys(JOB_SWITCH_FIELDS, STATE_OFF)
    pending = [name for name in JOB_SWITCH_FIELDS if on[name]]
    if not pending:
        return states
    if not jobs_enabled():
        return {**states, **dict.fromkeys(pending, STATE_DEPLOYMENT_OFF)}
    if not await _sleep_reaches_the_phases(db, context, workspace):
        return {**states, **dict.fromkeys(pending, STATE_SLEEP_OFF)}

    lane_jobs = [name for name in pending if name in LANE_JOB_FIELDS]
    states.update(dict.fromkeys(pending, STATE_ON))
    if lane_jobs:
        states.update(dict.fromkeys(lane_jobs, await _lane_job_state(db, context, search_config)))
    return states


async def _sleep_reaches_the_phases(db: Any, context: Any, workspace: Any) -> bool:
    """Whether a Sleep run of ``context`` would run its full-mode phases.

    The orchestrator's own inputs (``SleepOrchestrator._get_sleep_mode`` and
    its sync-managed check), read in the same order: the stored mode, the
    workspace's slot suspension, the plan's Sleep allowance, the sync fence.
    """
    from services.plan_suspension import sleep_suspended
    from services.sync_managed_guard import management_modes
    from services.workspace_slot_gate import slot_suspended

    if getattr(context, "sleep_mode", None) != "full":
        return False
    if await slot_suspended(db, context.workspace_id):
        return False
    if workspace is not None and sleep_suspended(workspace):
        return False
    mode = (await management_modes(db, [context.id])).get(context.id)
    return mode in (None, "manual")


async def _lane_job_state(db: Any, context: Any, search_config: object) -> str:
    """The state of a lane job in a context Sleep reaches."""
    from services.supersede_acceptance import can_write_edges
    from utils.exceptions import WorkspaceSlotSuspendedError

    if getattr(search_config, "user_facts_lane", None) is not True:
        return STATE_LANE_OFF
    if not await lane_private(db, context):
        return STATE_NOT_PRIVATE
    with _as_the_run():
        try:
            writable = await can_write_edges(
                db,
                user_id=context.created_by,
                workspace_id=context.workspace_id,
                context_id=context.id,
            )
        except WorkspaceSlotSuspendedError:
            writable = False
    return STATE_ON if writable else STATE_NOT_WRITABLE


async def lane_private(db: Any, context: Any) -> bool:
    """Whether the lane jobs may write in ``context``: its creator is the one
    reader.

    The context is private to its creator (``turn_store.is_private_target``)
    and no live share key reads it (``turn_store.has_live_share_key``:
    unrevoked and unexpired; a share key reads the context through
    ``POST /api/v1/share/recall``), the rule of stored turns. One rule for
    :func:`job_states` and the ``lane_select`` phase (its preflight, its
    re-read under the pick lock and the undo of an eviction), so the state a
    person reads and what a run does agree. A revoked or expired key does
    not count.
    """
    from services.turn_store import has_live_share_key, is_private_target

    return await is_private_target(db, context) and not await has_live_share_key(db, context.id)


@contextmanager
def _as_the_run() -> Iterator[None]:
    """Judge a probe as a Sleep run is judged: no agent scope, not delegated.

    A Sleep run carries no credential of the person who reads the settings;
    an agent-bound, delegated or connector caller must not change the answer.
    Every flag is restored on exit (``set_agent_scope`` clears the other two).
    """
    from auth.agent_scope import get_agent_scope, set_agent_scope
    from auth.credential_delegation import (
        credential_is_connector,
        credential_is_delegated,
        set_credential_connector,
        set_credential_delegated,
    )

    scope = get_agent_scope()
    delegated = credential_is_delegated()
    connector = credential_is_connector()
    set_agent_scope(None)
    set_credential_delegated(False)
    set_credential_connector(False)
    try:
        yield
    finally:
        set_agent_scope(scope)
        set_credential_delegated(delegated)
        set_credential_connector(connector)


def own_credential() -> bool:
    """Whether the request authenticated with the person's own credential.

    Not an agent-bound key, not a key someone else issued for the holder and
    not a connector's shared key (refused here even where
    ``CONNECTOR_KEY_SCOPE=log`` lets it reach a REST route). The REST twin of
    the MCP ``get_mcp_notice_eligible()``.
    """
    from auth.agent_scope import get_agent_scope
    from auth.credential_delegation import credential_is_connector, credential_is_delegated

    return (
        get_agent_scope() is None
        and not credential_is_delegated()
        and not credential_is_connector()
    )


def require_own_credential() -> None:
    """Refuse a request that is not made with the person's own credential.

    Every read of what the experimental jobs wrote (lane decisions, questions,
    bundles) shows a person's memory text or a judgement about it, so it is
    for that person only.

    Raises:
        AuthorizationError: 403 (``AUTH-101``, reason ``own_credential_required``).
    """
    if not own_credential():
        raise AuthorizationError(OWN_CREDENTIAL_MESSAGE, reason="own_credential_required")
