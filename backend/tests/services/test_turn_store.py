"""The ``store_turns`` setting's pure rules (#3091), no database.

1. The deployment switch takes effect only with the retention job on
   (``STORE_TURNS_ENABLED`` and ``TURN_RETENTION_SWEEP_ENABLED``).
2. ``context_turn_state``: off / paused (deployment, plan) / on.
3. ``item_turn_kind``: only the exact type ``conversation`` is a turn.
4. ``check_turn_write``: no pin, guardrail, supersede or link on a turn.
5. ``validate_target`` / ``enable_blocker``: the enable checks 4 to 7 in
   order (the share-key rows run against a database in
   ``tests/integration/test_store_turns_setting_db.py``).
6. The notice text and its version.
7. ``store_turns_block``.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from models.schemas import RememberRequest
from services import turn_store
from services.turn_store import ContextTurnState, item_turn_kind
from utils.exceptions import ConflictError, FeatureNotAvailableError


def _context(**over) -> SimpleNamespace:
    values = {
        "id": uuid4(),
        "workspace_id": uuid4(),
        "store_turns": True,
        "turn_retention_days": None,
        "is_private": True,
        "is_public": False,
        "resource_id": None,
        "trust_tier": "trusted",
    }
    values.update(over)
    return SimpleNamespace(**values)


def _no_query_db() -> MagicMock:
    db = MagicMock()
    db.scalar = AsyncMock(side_effect=AssertionError("no query expected"))
    db.execute = AsyncMock(side_effect=AssertionError("no query expected"))
    return db


def _switches(*, deployment: bool = True, mark: bool = True, gated: bool = False, plan=True):
    return (
        patch.object(turn_store, "deployment_enabled", return_value=deployment),
        patch("services.user_fact_mark.mark_enabled", return_value=mark),
        patch("services.user_fact_mark_policy.mark_gated", return_value=gated),
        patch("services.user_fact_mark_policy.plan_allows_mark", return_value=plan),
        patch(
            "services.user_fact_mark_policy.context_plan_name",
            AsyncMock(return_value="basic"),
        ),
    )


class _Switches:
    def __init__(self, **kw) -> None:
        self._patches = _switches(**kw)

    def __enter__(self):
        for p in self._patches:
            p.__enter__()
        return self

    def __exit__(self, *exc):
        for p in reversed(self._patches):
            p.__exit__(*exc)


# ------------------------------------------------------------------ 1


class TestTheDeploymentSwitch:
    @pytest.mark.parametrize(
        ("store", "sweep", "expected"),
        [(True, True, True), (True, False, False), (False, True, False), (False, False, False)],
    )
    def test_both_settings_are_needed(self, store, sweep, expected) -> None:
        settings = SimpleNamespace(store_turns_enabled=store, turn_retention_sweep_enabled=sweep)
        with patch("config.settings.get_settings", return_value=settings):
            assert turn_store.deployment_enabled() is expected

    def test_the_constant_is_gone(self) -> None:
        assert not hasattr(turn_store, "RETENTION_SWEEP_IN_CODE")

    def test_the_startup_warning(self) -> None:
        with patch.object(turn_store.logger, "warning") as warning:
            for store, sweep in ((True, False), (True, True), (False, False)):
                turn_store.warn_if_paused_without_retention(
                    SimpleNamespace(store_turns_enabled=store, turn_retention_sweep_enabled=sweep)
                )
        assert warning.call_count == 1
        assert warning.call_args.args[0] == "store_turns_paused_no_retention"


# ------------------------------------------------------------------ 2


@pytest.mark.asyncio
class TestContextTurnState:
    async def test_stored_off_reads_nothing(self) -> None:
        state = await turn_store.context_turn_state(_no_query_db(), _context(store_turns=False))
        assert state == ContextTurnState("off")

    async def test_switch_off_is_paused_by_deployment(self) -> None:
        with _Switches(deployment=False):
            state = await turn_store.context_turn_state(_no_query_db(), _context())
        assert state == ContextTurnState("paused", "deployment")

    async def test_mark_off_is_paused_by_deployment(self) -> None:
        with _Switches(mark=False):
            state = await turn_store.context_turn_state(_no_query_db(), _context())
        assert state == ContextTurnState("paused", "deployment")

    async def test_gated_without_the_feature_is_paused_by_plan(self) -> None:
        with _Switches(gated=True, plan=False):
            state = await turn_store.context_turn_state(MagicMock(), _context())
        assert state == ContextTurnState("paused", "plan")

    async def test_gated_with_the_feature_is_on(self) -> None:
        with _Switches(gated=True, plan=True):
            state = await turn_store.context_turn_state(MagicMock(), _context())
        assert state == ContextTurnState("on")

    async def test_not_gated_is_on(self) -> None:
        with _Switches():
            state = await turn_store.context_turn_state(_no_query_db(), _context())
        assert state == ContextTurnState("on")


# ------------------------------------------------------------------ 3


class TestItemTurnKind:
    @pytest.mark.parametrize(
        ("state", "kind"),
        [
            (ContextTurnState("off"), "off"),
            (ContextTurnState("on"), "turn"),
            (ContextTurnState("paused", "plan"), "paused"),
        ],
    )
    def test_conversation_takes_the_state(self, state, kind) -> None:
        assert item_turn_kind(state, "conversation") == kind

    @pytest.mark.parametrize(
        "memory_type", ["Conversation", " conversation", "conversation_turn", "note", None]
    )
    def test_any_other_spelling_is_ordinary(self, memory_type) -> None:
        for state in (ContextTurnState("on"), ContextTurnState("off")):
            assert item_turn_kind(state, memory_type) == "ordinary"


# ------------------------------------------------------------------ 4


class TestCheckTurnWrite:
    def _request(self, **over) -> RememberRequest:
        return RememberRequest(
            summary="The user asked about the weather.",
            content="turn",
            type="conversation",
            **over,
        )

    def test_a_plain_turn_passes(self) -> None:
        turn_store.check_turn_write(self._request())

    @pytest.mark.parametrize(
        "over",
        [
            {"delivery_mode": "always"},
            {"details": {"tool_trigger": {"tool": "Bash", "pattern": "rm"}}},
            {"supersedes": str(uuid4())},
            {"linked_memory_ids": [str(uuid4())]},
            {"linked_source_uris": ["https://example.com/a"]},
        ],
    )
    def test_each_refused_argument(self, over) -> None:
        request = SimpleNamespace(
            delivery_mode=None,
            details=None,
            supersedes=None,
            linked_memory_ids=None,
            linked_source_uris=None,
        )
        for key, value in over.items():
            setattr(request, key, value)
        with pytest.raises(ValueError, match="stored conversation turn cannot"):
            turn_store.check_turn_write(request)


# ------------------------------------------------------------------ 5


@pytest.mark.asyncio
class TestTheEnableChecks:
    async def _check(self, context, *, targets=(), share=False, blocker=None):
        with (
            patch(
                "services.connector_contexts.connector_write_targets_among",
                AsyncMock(return_value=set(targets)),
            ),
            patch.object(turn_store, "has_live_share_key", AsyncMock(return_value=share)),
            patch.object(turn_store, "mark_blocker", AsyncMock(return_value=blocker)),
        ):
            reason = await turn_store.enable_blocker(MagicMock(), context)
            try:
                await turn_store.validate_target(MagicMock(), context)
                raised = None
            except (ConflictError, FeatureNotAvailableError) as exc:
                raised = exc
        return reason, raised

    async def test_all_pass(self) -> None:
        with _Switches():
            reason, raised = await self._check(_context())
        assert (reason, raised) == (None, None)

    async def test_deployment_first(self) -> None:
        with _Switches(deployment=False):
            reason, raised = await self._check(_context(is_public=True), share=True)
        assert reason == "deployment"
        assert isinstance(raised, FeatureNotAvailableError)
        assert raised.details["gate"] == "deployment"
        assert raised.details["feature"] == "store_turns"

    @pytest.mark.parametrize(
        "over",
        [
            {"is_private": False},
            {"is_public": True},
            {"resource_id": "slug"},
            {"trust_tier": "external"},
        ],
    )
    async def test_not_private(self, over) -> None:
        with _Switches():
            reason, raised = await self._check(_context(**over), share=True)
        assert reason == "not_private"
        assert isinstance(raised, ConflictError)
        assert raised.details["reason"] == "store_turns_private_only"
        assert raised.status_code == 409

    async def test_a_connector_target(self) -> None:
        context = _context()
        with _Switches():
            reason, raised = await self._check(context, targets=[context.id])
        assert reason == "not_private"
        assert raised is not None and raised.details["reason"] == "store_turns_private_only"

    async def test_a_share_key_before_the_mark(self) -> None:
        with _Switches():
            reason, raised = await self._check(_context(), share=True, blocker="mark_off")
        assert reason == "share_key"
        assert raised is not None and raised.details["reason"] == "store_turns_share_key"

    async def test_mark_deployment(self) -> None:
        with _Switches():
            reason, raised = await self._check(_context(), blocker="deployment")
        assert reason == "deployment"
        assert isinstance(raised, FeatureNotAvailableError)
        assert raised.details["gate"] == "deployment"

    async def test_mark_plan(self) -> None:
        with _Switches():
            reason, raised = await self._check(_context(), blocker="plan")
        assert reason == "plan"
        assert isinstance(raised, FeatureNotAvailableError)
        assert raised.details["gate"] == "plan"
        assert raised.details["feature"] == "user_fact_mark"

    async def test_mark_off(self) -> None:
        with _Switches():
            reason, raised = await self._check(_context(), blocker="mark_off")
        assert reason == "mark_off"
        assert raised is not None and raised.details["reason"] == "store_turns_mark_off"


@pytest.mark.asyncio
class TestMarkBlocker:
    async def test_deployment(self) -> None:
        with _Switches(mark=False):
            assert await turn_store.mark_blocker(_no_query_db(), _context()) == "deployment"

    async def test_plan(self) -> None:
        with _Switches(gated=True, plan=False):
            assert await turn_store.mark_blocker(MagicMock(), _context()) == "plan"

    @pytest.mark.parametrize(("stored", "expected"), [("off", "mark_off"), ("auto", None)])
    async def test_the_context_setting(self, stored, expected) -> None:
        db = MagicMock()
        db.scalar = AsyncMock(return_value=stored)
        with _Switches():
            assert await turn_store.mark_blocker(db, _context()) == expected

    async def test_no_search_config_row_is_auto(self) -> None:
        db = MagicMock()
        db.scalar = AsyncMock(return_value=None)
        with _Switches():
            assert await turn_store.mark_blocker(db, _context()) is None


# ------------------------------------------------------------------ 6


class TestTheNotice:
    def test_version(self) -> None:
        # #3098: version 2 names the hold for turns the mark has not judged.
        assert turn_store.TURN_NOTICE_VERSION == "2"

    def test_the_hold_is_named_when_above_zero(self) -> None:
        text = turn_store.turn_notice_text(17, 4, 7)
        lines = text.splitlines()
        assert len(lines) == 5
        assert lines[2] == (
            "Turns that are not marked that way, pinned or linked are removed 17 days after "
            "they were stored, or up to 7 days later while the judge model has not judged "
            "them yet, and erased 4 days after removal. Marked turns are kept until you "
            "delete them."
        )

    def test_without_a_hold_the_third_paragraph_is_the_version_1_one(self) -> None:
        assert turn_store.turn_notice_text(17, 4, 0).splitlines()[2] == (
            "Turns that are not marked that way, pinned or linked are removed 17 days after "
            "they were stored and erased 4 days later. Marked turns are kept until you "
            "delete them."
        )
        assert turn_store.turn_notice_text(17, 4) == turn_store.turn_notice_text(17, 4, 0)

    def test_the_notice_of_a_context_reads_the_hold_setting(self) -> None:
        settings = SimpleNamespace(
            turn_retention_days=30, turn_tombstone_grace_days=7, turn_unjudged_hold_days=5
        )
        with patch("config.settings.get_settings", return_value=settings):
            assert turn_store.unjudged_hold_days() == 5
            text = turn_store.notice_for(_context(turn_retention_days=12))
        assert "removed 12 days after they were stored, or up to 5 days later" in text

    @pytest.mark.asyncio
    @pytest.mark.parametrize("hold", [0, 5])
    async def test_the_audit_row_records_the_hold_the_text_named(self, hold) -> None:
        """#3098: the third paragraph a user acknowledges depends on the hold,
        so the audit row records it next to the version."""
        settings = SimpleNamespace(
            turn_retention_days=30, turn_tombstone_grace_days=7, turn_unjudged_hold_days=hold
        )
        db = MagicMock()
        db.scalar = AsyncMock(return_value="owner@example.com")
        with patch("config.settings.get_settings", return_value=settings):
            await turn_store._audit(
                db,
                _context(turn_retention_days=12),
                user_id="owner",
                action="context.store_turns_enabled",
                via="web",
            )
        row = db.add.call_args.args[0]
        assert row.user_metadata["notice_version"] == turn_store.TURN_NOTICE_VERSION
        assert row.user_metadata["unjudged_hold_days"] == hold

    def test_the_text_carries_both_numbers(self) -> None:
        text = turn_store.turn_notice_text(17, 4)
        assert "removed 17 days after" in text
        assert "erased 4 days later" in text
        assert len(text.splitlines()) == 5


def test_require_user_credential() -> None:
    from utils.exceptions import AuthorizationError

    turn_store.require_user_credential()
    with (
        patch("auth.agent_scope.get_agent_scope", return_value=object()),
        pytest.raises(AuthorizationError) as exc,
    ):
        turn_store.require_user_credential()
    assert exc.value.message == turn_store.AGENT_CREDENTIAL_MESSAGE


# ------------------------------------------------------------------ 7


@pytest.mark.asyncio
class TestTheBlock:
    async def test_none_when_off(self) -> None:
        assert (
            await turn_store.store_turns_block(_no_query_db(), _context(store_turns=False)) is None
        )

    async def test_on(self) -> None:
        settings = SimpleNamespace(turn_retention_days=30, turn_tombstone_grace_days=7)
        with _Switches(), patch("config.settings.get_settings", return_value=settings):
            block = await turn_store.store_turns_block(_no_query_db(), _context())
        assert block == {
            "enabled": True,
            "send": True,
            "type": "conversation",
            "retention_days": 30,
        }

    async def test_paused_with_the_context_period(self) -> None:
        with _Switches(deployment=False):
            block = await turn_store.store_turns_block(
                _no_query_db(), _context(turn_retention_days=12)
            )
        assert block == {
            "enabled": True,
            "send": False,
            "reason": "deployment",
            "type": "conversation",
            "retention_days": 12,
        }
        assert list(block) == ["enabled", "send", "reason", "type", "retention_days"]

    async def test_paused_by_plan(self) -> None:
        with _Switches(gated=True, plan=False):
            block = await turn_store.store_turns_block(MagicMock(), _context(turn_retention_days=5))
        assert block is not None and block["reason"] == "plan"
