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

    @pytest.mark.parametrize(
        ("deployment", "mark", "expected"),
        [(True, True, True), (True, False, False), (False, True, False)],
    )
    def test_storage_needs_the_mark_too(self, deployment, mark, expected) -> None:
        """#3147: what the plan route's ``store_turns_available`` and
        /system/info ``features.store_turns`` serve. Without the mark every
        turn write is refused as paused, so the pool is not offered."""
        with (
            patch.object(turn_store, "deployment_enabled", return_value=deployment),
            patch("services.user_fact_mark.mark_enabled", return_value=mark),
        ):
            assert turn_store.storage_available() is expected

    @pytest.mark.parametrize(
        ("storage", "gated", "plan_has_mark", "expected"),
        [
            (True, False, False, True),
            (True, True, True, True),
            (True, True, False, False),
            (False, False, True, False),
        ],
    )
    def test_storage_for_a_plan_follows_the_mark_plan_gate(
        self, storage, gated, plan_has_mark, expected
    ) -> None:
        """#3147: a plan without the mark on a deployment that gates it by
        plan gets no turn pool; context_turn_state pauses its writes ("plan")."""
        with (
            patch.object(turn_store, "storage_available", return_value=storage),
            patch("services.user_fact_mark_policy.mark_gated", return_value=gated),
            patch("services.user_fact_mark_policy.plan_allows_mark", return_value=plan_has_mark),
        ):
            assert turn_store.storage_available_for_plan("free") is expected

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


# ------------------------------------------------------------------ 3b


class TestTheOffState:
    """#3104: a ``conversation`` write while the setting is off is refused,
    and an edit does not move a memory into or out of the turn class."""

    def test_raise_off(self) -> None:
        with pytest.raises(ConflictError) as exc:
            turn_store.raise_off()
        assert exc.value.details["reason"] == "store_turns_off"
        assert "does not store conversation turns" in exc.value.message
        assert "Nothing was stored" in exc.value.message
        assert "web UI" in exc.value.message

    @staticmethod
    def _memory(**over) -> SimpleNamespace:
        values = {"source": None, "type": "note", "context_id": uuid4()}
        values.update(over)
        return SimpleNamespace(**values)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("new_type", [None, "note", "fact", "time", "Conversation"])
    async def test_other_types_read_nothing(self, new_type) -> None:
        await turn_store.check_type_change(_no_query_db(), self._memory(), new_type)

    @pytest.mark.asyncio
    async def test_a_turn_row_may_take_any_type_and_back(self) -> None:
        turn = self._memory(source="conversation_turn", type="time")
        await turn_store.check_type_change(_no_query_db(), turn, "conversation")

    @pytest.mark.asyncio
    async def test_a_row_that_has_the_type_keeps_it(self) -> None:
        # A row stored as an ordinary memory before #3104 keeps its type.
        legacy = self._memory(type="conversation")
        await turn_store.check_type_change(_no_query_db(), legacy, "conversation")

    @pytest.mark.asyncio
    async def test_to_conversation_while_off_is_store_turns_off(self) -> None:
        with (
            patch.object(turn_store, "still_on", AsyncMock(return_value=False)),
            pytest.raises(ConflictError) as exc,
        ):
            await turn_store.check_type_change(MagicMock(), self._memory(), "conversation")
        assert exc.value.details["reason"] == "store_turns_off"

    @pytest.mark.asyncio
    async def test_to_conversation_while_on_is_a_validation_error(self) -> None:
        with (
            patch.object(turn_store, "still_on", AsyncMock(return_value=True)),
            pytest.raises(ValueError, match="only when it is written"),
        ):
            await turn_store.check_type_change(MagicMock(), self._memory(), "conversation")

    def test_a_turn_is_replaced_by_a_turn_only(self) -> None:
        turn = self._memory(source="conversation_turn", type="conversation")
        ordinary = self._memory()
        turn_store.check_turn_replacement([turn], "conversation")
        turn_store.check_turn_replacement([ordinary], "note")
        turn_store.check_turn_replacement([], "note")
        with pytest.raises(ValueError, match="replacement is a turn too"):
            turn_store.check_turn_replacement([ordinary, turn], "note")


class TestTheWebSession:
    """#3104: who counts as a web session (``auth.programmatic_workspace_auth``)."""

    @pytest.mark.parametrize(
        ("user", "expected"),
        [
            ({"user_id": "u", "sub": "u"}, True),
            ({"user_id": "u", "api_key_workspace_id": None, "api_key_prefix": "k"}, False),
            ({"user_id": "u", "oauth_scope": "memory:read memory:write"}, False),
            ({"user_id": "u", "sub": "u", "api_key_workspace_id": None}, False),
            ({"user_id": "u", "sub": "u", "oauth_scope": "memory:write"}, False),
            ({"user_id": "u"}, False),
        ],
    )
    def test_is_web_session(self, user, expected) -> None:
        assert turn_store.is_web_session(user) is expected

    def test_the_refusal_names_the_web_setting(self) -> None:
        from utils.exceptions import AuthorizationError

        with pytest.raises(AuthorizationError) as exc:
            turn_store.refuse_enable_without_web_session()
        assert exc.value.reason == "store_turns_web_session"
        assert "web UI" in exc.value.message
        assert "turn it off" in exc.value.message


@pytest.mark.asyncio
class TestAuthorizeTurnOff:
    """#3104: withdrawal for the owner role and for the person whose private
    context it is, whatever their workspace role; served under the capacity lock."""

    @staticmethod
    def _perm(role: str, *, is_private: bool) -> MagicMock:
        perm = MagicMock()
        perm.check_context_access = AsyncMock(return_value=(_context(is_private=is_private), role))
        return perm

    async def test_a_viewer_creator_of_a_private_context(self) -> None:
        from auth.workspace_roles import ContextRole
        from services.capacity_lock import CapacityPolicy

        perm = self._perm(ContextRole.VIEWER, is_private=True)
        await turn_store.authorize_turn_off(perm, "u", uuid4(), key_workspace_id=None)
        kwargs = perm.check_context_access.call_args.kwargs
        assert kwargs["required_role"] == ContextRole.VIEWER
        assert kwargs["capacity"] == CapacityPolicy.ALLOWED

    async def test_a_viewer_of_a_shared_context_is_refused(self) -> None:
        from auth.workspace_roles import ContextRole
        from utils.exceptions import AuthorizationError

        perm = self._perm(ContextRole.VIEWER, is_private=False)
        with pytest.raises(AuthorizationError) as exc:
            await turn_store.authorize_turn_off(perm, "u", uuid4(), key_workspace_id=None)
        assert exc.value.reason == "store_turns_owner_only"

    async def test_the_owner_role(self) -> None:
        from auth.workspace_roles import ContextRole

        perm = self._perm(ContextRole.OWNER, is_private=False)
        await turn_store.authorize_turn_off(perm, "u", uuid4(), key_workspace_id=None)


@pytest.mark.asyncio
class TestTheStatusReason:
    async def _status(self, **kw) -> dict:
        db = MagicMock()
        settings = SimpleNamespace(
            turn_retention_days=30, turn_tombstone_grace_days=7, turn_unjudged_hold_days=7
        )
        with (
            patch.object(turn_store, "enable_blocker", AsyncMock(return_value=kw.pop("blocker"))),
            patch("services.memory_counts.count_turns_in_context", AsyncMock(return_value=(0, 0))),
            patch("config.settings.get_settings", return_value=settings),
        ):
            context = _context(
                store_turns=False, store_turns_changed_at=None, store_turns_changed_by=None
            )
            return await turn_store.store_turns_status(db, context, **kw)

    async def test_web_session_after_the_enable_checks(self) -> None:
        status = await self._status(blocker=None, can_change_role=True, web_session=False)
        assert status["can_change"] is False
        assert status["disabled_reason"] == "web_session"

    async def test_an_enable_check_comes_first(self) -> None:
        status = await self._status(blocker="share_key", can_change_role=True, web_session=False)
        assert status["disabled_reason"] == "share_key"

    async def test_a_web_session(self) -> None:
        status = await self._status(
            blocker=None, can_change_role=True, web_session=True, can_turn_off=True
        )
        assert status["can_change"] is True and status["disabled_reason"] is None
        assert status["can_turn_off"] is True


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
        # #3098: version 2 named the hold; #3104: version 3 names what is
        # stored and what is kept exactly.
        assert turn_store.TURN_NOTICE_VERSION == "3"

    def test_the_hold_is_named_when_above_zero(self) -> None:
        text = turn_store.turn_notice_text(17, 4, 7)
        lines = text.splitlines()
        assert len(lines) == 7
        assert lines[4] == (
            "Other turns are deleted 17 days after they were stored. A turn the model has "
            "not judged yet can stay up to 7 more days so that it is judged first. Deleted "
            "turns are erased up to 4 days later."
        )

    def test_without_a_hold_the_retention_paragraph_names_none(self) -> None:
        assert turn_store.turn_notice_text(17, 4, 0).splitlines()[4] == (
            "Other turns are deleted 17 days after they were stored and erased up to 4 days later."
        )
        assert turn_store.turn_notice_text(17, 4) == turn_store.turn_notice_text(17, 4, 0)

    def test_the_notice_of_a_context_reads_the_hold_setting(self) -> None:
        settings = SimpleNamespace(
            turn_retention_days=30, turn_tombstone_grace_days=7, turn_unjudged_hold_days=5
        )
        with patch("config.settings.get_settings", return_value=settings):
            assert turn_store.unjudged_hold_days() == 5
            text = turn_store.notice_for(_context(turn_retention_days=12))
        assert "deleted 12 days after they were stored. A turn the model" in text
        assert "up to 5 more days" in text

    def test_both_sides_are_stored_as_sent(self) -> None:
        first = turn_store.turn_notice_text(30, 7).splitlines()[0]
        assert "the text of both your messages and the assistant's replies" in first
        assert "exactly" not in first
        assert "Nothing is masked" in first

    def test_secrets_and_sensitive_information(self) -> None:
        second = turn_store.turn_notice_text(30, 7).splitlines()[1]
        assert "sensitive personal information" in second
        assert "Do not put passwords or other secrets" in second

    def test_the_judgement_is_turned_on_for_the_context(self) -> None:
        third = turn_store.turn_notice_text(30, 7).splitlines()[2]
        # #3104 review: no count (a daily job judges what the write did not;
        # an edit is judged again); the whole context, not only its turns.
        assert "once" not in third
        assert "after it is stored (or by a daily job later" in third
        assert "again when its text is edited" in third
        assert "turns that judgement on for the whole context" in third
        assert "its other memories are judged too" in third
        assert "recall gains a group of facts about you" in third

    def test_the_kept_turns_follow_the_retention_predicate(self) -> None:
        """#3104: the kept list is the one ``removable_predicate`` keeps: the
        mark, a pin, a guardrail, type ``time``, a declared or supersedes edge."""
        import inspect

        from services import turn_retention

        source = inspect.getsource(turn_retention.removable_predicate)
        for kept in (
            "Memory.user_fact.is_not(True)",
            "not_pinned_predicate()",
            "not_tool_triggered_predicate()",
            "Memory.type != MEMORY_TYPE_TIME",
            "_keeping_edge(NeuralMemoryEdge.src_id)",
            "_keeping_edge(NeuralMemoryEdge.dst_id)",
        ):
            assert kept in source
        kept_line = turn_store.turn_notice_text(30, 7).splitlines()[3]
        assert kept_line.startswith("Some turns are kept until you delete them: ")
        for phrase in (
            "turns judged to state a fact about you",
            "pinned turns",
            "guardrails",
            "Time Memories",
            "a declared link or a supersedes link",
            "recall can return any of them",
            "they are listed when a tool asks for them",
            "also come back in recall's group of facts about you",
        ):
            assert phrase in kept_line

    def test_turning_off_refuses_new_turns(self) -> None:
        last = turn_store.turn_notice_text(30, 7).splitlines()[-1]
        assert "new turns are refused from then on" in last
        assert "deletes nothing" in last
        assert "the kept turns listed above stay until you delete them" in last
        assert "the other stored turns are deleted at the end of their retention period" in last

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
        assert "deleted 17 days after" in text
        assert "erased up to 4 days later" in text
        assert len(text.splitlines()) == 7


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
