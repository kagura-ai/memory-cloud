"""The stored-turn pool on the plan and its two gates (#3091).

Unit level, the gates called directly: ``QuotaService.check_turn_quota``
(the live pool, under the same workspace row lock as the memory cap) and
``QuotaService.check_turns_per_day`` (a day counter of its own). The plan
fields default to the tier's memory values and follow a deployment's memory
override. Redis is patched where ``quota_service`` imports it.

The concurrent case (two turn writes at limit minus one) runs against a
database in ``tests/integration/test_turn_pool_db.py``.
"""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from config.constants import QUOTA_TYPES
from config.plan_tiers import (
    PLAN_ORDER,
    PLAN_TIERS,
    PlanName,
    get_plan_tier,
    lowest_tier_with_limit,
)
from services.quota_service import QuotaService
from utils.exceptions import QuotaExceededError, RedisError

NOW = datetime(2026, 9, 18, 12, 0, 0)
TODAY = "2026-09-18"
RESETS_AT = "2026-09-19T00:00:00Z"
TOP = PLAN_ORDER[-1]


def _results(*values: object) -> MagicMock:
    db = MagicMock()
    db.execute = AsyncMock(side_effect=list(values))
    return db


def _workspace_result(workspace: object) -> MagicMock:
    result = MagicMock()
    result.scalar_one_or_none.return_value = workspace
    return result


def _scalar(value: int) -> MagicMock:
    result = MagicMock()
    result.scalar.return_value = value
    return result


def _effective(turn_limit: int) -> MagicMock:
    return MagicMock(
        get_effective_quotas=AsyncMock(
            return_value={"memory_limit": 5, "turn_memory_limit": turn_limit}
        )
    )


async def _turn_gate(
    count: int, limit: int, *, plan: str = PlanName.FREE, billing: bool = True
) -> tuple[bool, str | None]:
    db = _results(_workspace_result(SimpleNamespace(plan_name=plan)), _scalar(count))
    with (
        patch("services.quota_service.EffectiveQuotaService", return_value=_effective(limit)),
        patch("services.plan_headroom.billing_configured", return_value=billing),
    ):
        return await QuotaService(db).check_turn_quota(uuid4(), raise_on_exceeded=True)


async def _turn_refusal(plan: str = PlanName.FREE, *, billing: bool = True) -> QuotaExceededError:
    with pytest.raises(QuotaExceededError) as exc:
        await _turn_gate(10, 10, plan=plan, billing=billing)
    return exc.value


# ------------------------------------------------------------ the plan fields


class TestPlanFields:
    def test_the_quota_types(self) -> None:
        assert {"turn_memories", "turns_per_day"} <= QUOTA_TYPES

    @pytest.mark.parametrize("plan", list(PLAN_ORDER))
    def test_code_defaults_equal_the_memory_values(self, plan: str) -> None:
        from config import plan_tiers

        # The code literals, not the process registry a deployment may override.
        tier = {
            PlanName.FREE: plan_tiers.PLAN_FREE,
            PlanName.BASIC: plan_tiers.PLAN_BASIC,
            PlanName.PRO: plan_tiers.PLAN_PRO,
            PlanName.PROMAX: plan_tiers.PLAN_PROMAX,
        }[plan]
        assert tier.turn_memory_limit == tier.memory_limit
        assert tier.turns_per_day == tier.memories_per_day

    def _apply(self, monkeypatch: pytest.MonkeyPatch, **env: str) -> dict:
        from config import plan_tiers
        from config.settings import Settings

        for name, value in env.items():
            monkeypatch.setenv(name, value)
        settings = Settings(_env_file=None)  # type: ignore[call-arg]
        tiers = dict(plan_tiers.PLAN_TIERS)
        plan_tiers._apply_settings_overrides(
            settings, tiers=tiers, feature_min_plans=dict(plan_tiers.FEATURE_MIN_PLANS)
        )
        return tiers

    def test_a_memory_override_alone_moves_the_turn_pool(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        tiers = self._apply(
            monkeypatch, PLAN_BASIC_MEMORY_LIMIT="1234", PLAN_BASIC_MEMORIES_PER_DAY="77"
        )
        assert tiers["basic"].memory_limit == 1234
        assert tiers["basic"].turn_memory_limit == 1234
        assert tiers["basic"].turns_per_day == 77

    def test_an_explicit_turn_override_wins(self, monkeypatch: pytest.MonkeyPatch) -> None:
        tiers = self._apply(
            monkeypatch,
            PLAN_BASIC_MEMORY_LIMIT="1234",
            PLAN_BASIC_TURN_MEMORY_LIMIT="99",
            PLAN_BASIC_TURNS_PER_DAY="5",
        )
        assert tiers["basic"].memory_limit == 1234
        assert tiers["basic"].turn_memory_limit == 99
        assert tiers["basic"].turns_per_day == 5

    def test_no_override_keeps_the_code_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from config import plan_tiers

        tiers = self._apply(monkeypatch)
        assert tiers["pro"].turn_memory_limit == plan_tiers.PLAN_PRO.turn_memory_limit

    def test_lowest_tier_with_a_larger_turn_pool(self) -> None:
        free = PLAN_TIERS[PlanName.FREE].turn_memory_limit
        assert lowest_tier_with_limit("turn_memory_limit", free) is not None
        top = PLAN_TIERS[TOP].turn_memory_limit
        assert lowest_tier_with_limit("turn_memory_limit", top) is None

    def test_the_effective_properties(self) -> None:
        from models.auth import Workspace

        ws = Workspace(plan_name=PlanName.BASIC)
        tier = get_plan_tier(PlanName.BASIC)
        assert ws.effective_turn_memory_limit == tier.turn_memory_limit
        assert ws.effective_turns_per_day == tier.turns_per_day


@pytest.mark.asyncio
async def test_effective_quotas_carry_the_two_keys() -> None:
    from models.auth import Workspace
    from services.effective_quota_service import EffectiveQuotaService

    ws = Workspace(id=uuid4(), plan_name=PlanName.PRO)
    db = _results(_workspace_result(ws))
    quotas = await EffectiveQuotaService(db).get_effective_quotas(ws.id)
    tier = get_plan_tier(PlanName.PRO)
    assert quotas["turn_memory_limit"] == tier.turn_memory_limit
    assert quotas["turns_per_day"] == tier.turns_per_day


# ------------------------------------------------------------ the live pool


@pytest.mark.asyncio
class TestTurnQuota:
    async def test_below_the_limit_passes(self) -> None:
        assert await _turn_gate(9, 10) == (True, None)

    async def test_the_gate_locks_the_workspace_row(self) -> None:
        db = _results(_workspace_result(SimpleNamespace(plan_name="free")), _scalar(0))
        with patch("services.quota_service.EffectiveQuotaService", return_value=_effective(10)):
            await QuotaService(db).check_turn_quota(uuid4())
        statement = db.execute.await_args_list[0].args[0]
        assert statement._for_update_arg is not None

    async def test_the_refusal_payload(self) -> None:
        exc = await _turn_refusal()
        details = exc.details
        assert details["quota_type"] == "turn_memories"
        assert details["gate"] == "quota"
        assert (details["current"], details["limit"]) == (10, 10)
        base = get_plan_tier(PlanName.FREE).turn_memory_limit
        assert details["required_plan"] == lowest_tier_with_limit("turn_memory_limit", base)
        assert exc.message.startswith("Turn storage is full (10/10). Nothing was stored.")

    async def test_remedies_without_billing(self) -> None:
        exc = await _turn_refusal(billing=False)
        assert exc.details["remedies"] == ["cleanup", "admin"]

    async def test_remedies_with_billing_below_a_larger_tier(self) -> None:
        exc = await _turn_refusal(PlanName.FREE, billing=True)
        assert exc.details["remedies"] == ["cleanup", "upgrade"]

    async def test_remedies_with_billing_on_the_top_tier(self) -> None:
        exc = await _turn_refusal(TOP, billing=True)
        assert exc.details["remedies"] == ["cleanup"]
        assert "wait" not in exc.details["remedies"]

    async def test_replacing_a_live_turn_row_makes_room(self) -> None:
        among = MagicMock()
        among.one.return_value = (10, 1)
        db = _results(_workspace_result(SimpleNamespace(plan_name="free")), among)
        with patch("services.quota_service.EffectiveQuotaService", return_value=_effective(10)):
            allowed = await QuotaService(db).check_turn_quota(
                uuid4(), raise_on_exceeded=True, replacing=[uuid4()]
            )
        assert allowed == (True, None)

    async def test_no_headroom_reading(self) -> None:
        with patch("services.quota_service.record_quota_reading") as reading:
            await _turn_gate(1, 10)
        reading.assert_not_called()


# ------------------------------------------------------------ the day counter


@pytest.fixture
def incrby():
    with patch("services.quota_service.incrby_counter", new_callable=AsyncMock) as m:
        yield m


@pytest.fixture(autouse=True)
def frozen_clock():
    with patch("services.quota_service.utcnow", return_value=NOW) as clock:
        yield clock


def _day_workspace(limit: int) -> MagicMock:
    ws = MagicMock()
    ws.id = uuid4()
    ws.plan_name = "free"
    ws.effective_turns_per_day = limit
    ws.effective_memories_per_day = 999
    return ws


def _turn_key(workspace_id) -> str:
    return f"quota:workspace:{workspace_id}:turns:{TODAY}"


@pytest.mark.asyncio
class TestTurnsPerDay:
    async def test_a_turn_moves_only_the_turn_key(self, incrby) -> None:
        ws = _day_workspace(5)
        incrby.return_value = 1
        allowed = await QuotaService(_results(_workspace_result(ws))).check_turns_per_day(ws.id)
        assert allowed == (True, None)
        incrby.assert_awaited_once_with(_turn_key(ws.id), 1, ttl=86400)

    async def test_refusal_refunds_and_carries_the_details(self, incrby) -> None:
        ws = _day_workspace(5)
        incrby.return_value = 6
        with pytest.raises(QuotaExceededError) as exc:
            await QuotaService(_results(_workspace_result(ws))).check_turns_per_day(
                ws.id, raise_on_exceeded=True
            )
        assert incrby.await_args_list[1].args == (_turn_key(ws.id), -1)
        details = exc.value.details
        assert details["quota_type"] == "turns_per_day"
        assert details["resets_at"] == RESETS_AT
        assert (details["current"], details["limit"]) == (5, 5)
        assert (details["used_today"], details["requested"]) == (5, 1)
        assert "remedies" not in details
        assert exc.value.message == (
            "Daily quota for stored turns exceeded. Limit: 5/day, stored today: 5, "
            f"requested: 1. Resets at {RESETS_AT}."
        )

    async def test_redis_down_fails_open(self, incrby) -> None:
        ws = _day_workspace(5)
        incrby.side_effect = RedisError("down")
        assert await QuotaService(_results(_workspace_result(ws))).check_turns_per_day(ws.id) == (
            True,
            None,
        )

    async def test_reserve_and_release(self, incrby) -> None:
        ws = _day_workspace(5)
        incrby.return_value = 2
        service = QuotaService(_results(_workspace_result(ws)))
        reservation = await service.reserve_turns_per_day(ws.id, 2)
        assert reservation is not None and reservation.key == _turn_key(ws.id)
        await service.release_turns_per_day(reservation)
        assert incrby.await_args_list[-1].args == (_turn_key(ws.id), -2)

    async def test_count_today_reads_the_turn_key(self) -> None:
        ws_id = uuid4()
        with patch(
            "services.quota_service.get_cache", new_callable=AsyncMock, return_value="3"
        ) as cache:
            assert await QuotaService(MagicMock()).count_turns_created_today(ws_id) == 3
        cache.assert_awaited_once_with(_turn_key(ws_id))

    async def test_the_memory_counter_is_unchanged(self, incrby) -> None:
        ws = _day_workspace(5)
        incrby.return_value = 1
        await QuotaService(_results(_workspace_result(ws))).check_memories_per_day(ws.id)
        incrby.assert_awaited_once_with(f"quota:workspace:{ws.id}:memories:{TODAY}", 1, ttl=86400)


@pytest.mark.asyncio
async def test_quota_status_has_the_two_turn_blocks() -> None:
    ws = MagicMock()
    ws.plan_name = "free"
    ws.effective_memory_limit = 1000
    ws.effective_memories_per_day = 50
    ws.effective_turn_memory_limit = 100
    ws.effective_turns_per_day = 10
    db = _results(_workspace_result(ws), _scalar(0), _scalar(80))
    with patch("services.quota_service.get_cache", new_callable=AsyncMock, return_value="4"):
        status = await QuotaService(db).get_quota_status(uuid4())
    assert status["turn_memory"] == {
        "current": 80,
        "limit": 100,
        "percentage": 80.0,
        "warning": True,
        "exceeded": False,
    }
    assert status["turns_today"]["current"] == 4
    assert status["turns_today"]["limit"] == 10
    assert status["turns_today"]["resets_at"] == RESETS_AT
