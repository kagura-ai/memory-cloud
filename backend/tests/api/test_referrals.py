"""Referral program tests (Issue #1470).

Split in two:

- ``TestEffectiveMemoryLimit`` exercises the entitlement math directly on the
  ORM object (no DB) — that property is the only existing quota path this
  feature changes, so it gets a dedicated regression net.
- The HTTP classes patch the service layer and assert wiring: the deployment
  kill switch, the refusal-to-error-code mapping, and admin-only access.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from api.main import app
from auth.dependencies import require_admin, require_session_auth
from config.plan_tiers import PLAN_TIERS
from config.settings import (
    _DEFAULT_BASIC_MEMORY_LIMIT,
    _DEFAULT_FREE_MEMORY_LIMIT,
    REFERRAL_TOTAL_PAYOUT_BUDGET_MEMORIES,
    Settings,
    get_settings,
)
from db.base import get_db
from models.auth import Workspace
from services.referral_service import ReferralSummary
from utils.exceptions import (
    ConflictError,
    ReferralAlreadyRedeemedError,
    ReferralCapReachedError,
    ReferralCodeInvalidError,
    ReferralSelfError,
    ReferralWindowClosedError,
)


def _upper_bound(field_name: str) -> int:
    """Read a ``Field(le=...)`` ceiling off the Settings model.

    Read from the model rather than hardcoded here so that raising a ceiling in
    ``settings.py`` is what trips the bounds tests — a copied number would
    silently agree with any change.
    """
    for constraint in Settings.model_fields[field_name].metadata:
        bound = getattr(constraint, "le", None)
        if bound is not None:
            return int(bound)
    raise AssertionError(f"Settings.{field_name} has no `le=` ceiling — it must be bounded.")


def _worst_case(settings: Settings) -> int:
    """Mirror ``Settings._validate_referral_payout_budget``'s arithmetic.

    A workspace is the referee at most once (``UNIQUE(referred_user_id)``) and
    the referrer up to ``max_grants`` times, so both terms accrue to the SAME
    workspace and both must be counted.
    """
    return (
        settings.referral_max_grants_per_referrer * settings.referral_referrer_reward_memories
        + settings.referral_referee_reward_memories
    )


class TestPayoutBudget:
    """The cross-field guard that per-field ``le=`` bounds cannot express (#1470)."""

    def test_payout_budget_matches_the_free_to_basic_gap(self) -> None:
        """Pin the hardcoded budget to the tier values it was derived from.

        ``settings.py`` cannot import ``plan_tiers`` (that module calls
        ``get_settings()`` at import time), so the two tier defaults are
        duplicated there and pinned here instead. If someone retunes the FREE
        or BASIC memory limit, this is what tells them the referral budget
        moved too.
        """
        assert _DEFAULT_FREE_MEMORY_LIMIT == PLAN_TIERS["free"].memory_limit
        assert _DEFAULT_BASIC_MEMORY_LIMIT == PLAN_TIERS["basic"].memory_limit
        assert REFERRAL_TOTAL_PAYOUT_BUDGET_MEMORIES == (
            PLAN_TIERS["basic"].memory_limit - PLAN_TIERS["free"].memory_limit
        )

    def test_effective_budget_is_the_constant_when_no_tier_is_overridden(self) -> None:
        settings = Settings(_env_file=None, enable_referrals=False)
        assert settings.referral_payout_budget_memories == REFERRAL_TOTAL_PAYOUT_BUDGET_MEMORIES

    def test_effective_budget_follows_env_lowered_tiers(self) -> None:
        """#1552: hosted deployments lower the tiers via ``PLAN_*_MEMORY_LIMIT``.

        The gap — and so the budget — shrinks with them: 3000 - 500 = 2500. The
        default rewards (3 x 500 + 500 = 2000) still fit, so lowering the tiers
        alone does not break boot.
        """
        settings = Settings(
            _env_file=None,
            enable_referrals=True,
            plan_free_memory_limit=500,
            plan_basic_memory_limit=3000,
        )
        assert settings.referral_payout_budget_memories == 2500
        assert _worst_case(settings) == 2000

    def test_an_in_budget_default_config_can_blow_a_lowered_gap(self) -> None:
        """5 x 500 + 500 = 3000 is well under the default 9000 gap but reaches
        the lowered 2500 one — a fully-used chain would hand out the whole
        (smaller) BASIC tier. Refused at load, naming the EFFECTIVE gap so the
        operator retunes against the right number."""
        with pytest.raises(ValidationError, match="2500"):
            Settings(
                _env_file=None,
                enable_referrals=True,
                plan_free_memory_limit=500,
                plan_basic_memory_limit=3000,
                referral_max_grants_per_referrer=5,
            )

    def test_an_inverted_ladder_is_named_as_the_cause(self) -> None:
        """BASIC <= FREE leaves no gap to protect. Refuse with the ladder named,
        not a nonsensical negative budget that points at REFERRAL_*."""
        with pytest.raises(ValidationError, match="PLAN_BASIC_MEMORY_LIMIT must exceed"):
            Settings(
                _env_file=None,
                enable_referrals=True,
                plan_free_memory_limit=3000,
                plan_basic_memory_limit=3000,
            )

    def test_per_field_ceilings_alone_would_blow_the_budget(self) -> None:
        """Documents WHY the cross-field validator has to exist.

        If this ever stops being true the validator may look redundant — it is
        not: it is what makes the individually-bounded fields safe *together*.
        """
        product = _upper_bound("referral_referee_reward_memories") * _upper_bound(
            "referral_max_grants_per_referrer"
        )
        assert product > REFERRAL_TOTAL_PAYOUT_BUDGET_MEMORIES

    def test_defaults_are_within_budget(self) -> None:
        settings = get_settings()
        # Strictly under: the budget is the gap itself, so landing ON it means
        # landing on BASIC's limit.
        assert _worst_case(settings) < REFERRAL_TOTAL_PAYOUT_BUDGET_MEMORIES

    def test_a_config_that_lands_exactly_on_basic_is_rejected(self) -> None:
        """Equality is not "within budget" — it IS the paid tier.

        4 x 2000 + 1000 = 9000 exactly. FREE base 1000 + 9000 = 10000 =
        BASIC's memory_limit, so a config that exactly closes the gap hands out
        BASIC for free. The guard therefore has to be an EXCLUSIVE bound; with
        ``>`` this config would have been accepted.
        """
        assert 4 * 2000 + 1000 == REFERRAL_TOTAL_PAYOUT_BUDGET_MEMORIES
        with pytest.raises(ValidationError, match="reaching the"):
            Settings(
                enable_referrals=True,
                referral_max_grants_per_referrer=4,
                referral_referrer_reward_memories=2000,
                referral_referee_reward_memories=1000,
            )

    def test_one_memory_under_the_budget_is_accepted(self) -> None:
        """The bound is exclusive, not a blanket ban near the gap."""
        settings = Settings(
            enable_referrals=True,
            referral_max_grants_per_referrer=4,
            referral_referrer_reward_memories=2000,
            referral_referee_reward_memories=999,
        )
        assert _worst_case(settings) == REFERRAL_TOTAL_PAYOUT_BUDGET_MEMORIES - 1

    def test_over_budget_config_fails_closed_at_load(self) -> None:
        """An operator cannot dial away the tier ladder one field at a time."""
        with pytest.raises(ValidationError, match="reaching the"):
            Settings(
                enable_referrals=True,
                referral_max_grants_per_referrer=10,
                referral_referrer_reward_memories=2000,
                referral_referee_reward_memories=2000,
            )

    def test_budget_counts_the_referee_reward_too(self) -> None:
        """A workspace is referee once AND referrer up to max_grants times.

        4 x 2000 = 8000 is under the 9000 budget on its own, but the workspace
        also collects its own 2000-memory referee reward, reaching 10000. A guard
        that took ``max(referrer, referee)`` would wave this through — and the
        FREE base plus 10000 lands exactly on BASIC's limit.
        """
        with pytest.raises(ValidationError, match="reaching the"):
            Settings(
                enable_referrals=True,
                referral_max_grants_per_referrer=4,
                referral_referrer_reward_memories=2000,
                referral_referee_reward_memories=2000,
            )

    def test_budget_formula_matches_what_the_recompute_can_sum(self) -> None:
        """Pin the validator's arithmetic to the ledger SUM it is bounding."""
        settings = Settings(
            enable_referrals=True,
            referral_max_grants_per_referrer=3,
            referral_referrer_reward_memories=500,
            referral_referee_reward_memories=400,
        )
        assert _worst_case(settings) == 3 * 500 + 400

    def test_budget_guard_is_inert_when_referrals_are_disabled(self) -> None:
        """OSS deployments that never enable referrals need not keep these coherent."""
        settings = Settings(
            enable_referrals=False,
            referral_max_grants_per_referrer=10,
            referral_referrer_reward_memories=2000,
            referral_referee_reward_memories=2000,
        )
        assert settings.referral_max_grants_per_referrer == 10

    def test_field_ceilings_still_reject_a_single_absurd_value(self) -> None:
        with pytest.raises(ValidationError):
            Settings(enable_referrals=True, referral_referee_reward_memories=500000)


class TestEffectiveMemoryLimit:
    """``Workspace.effective_memory_limit`` stacks the referral bonus (#1470)."""

    def test_referral_bonus_stacks_on_free(self) -> None:
        ws = Workspace(plan_name="free", addon_memory_bonus=0, referral_memory_bonus=500)
        # FREE base is 1000 -> a felt +50%, which is the whole point of the number.
        assert ws.effective_memory_limit == 1500

    def test_referral_and_addon_bonuses_both_apply(self) -> None:
        ws = Workspace(plan_name="free", addon_memory_bonus=10000, referral_memory_bonus=500)
        assert ws.effective_memory_limit == 11500

    def test_zero_bonus_is_unchanged_from_plan_base(self) -> None:
        ws = Workspace(plan_name="basic", addon_memory_bonus=0, referral_memory_bonus=0)
        assert ws.effective_memory_limit == 10000

    def test_any_config_the_validator_accepts_stays_under_basic(self) -> None:
        """The ladder invariant, stated as the validator enforces it.

        The budget EQUALS the gap, so ``free_base + budget`` lands exactly on
        BASIC. That is why the validator rejects ``worst_case >= budget`` rather
        than ``>``: the strictest config it accepts is one memory short of
        BASIC, never at it.
        """
        free_only = Workspace(
            plan_name="free", addon_memory_bonus=0, referral_memory_bonus=0
        ).effective_memory_limit
        basic_only = Workspace(
            plan_name="basic", addon_memory_bonus=0, referral_memory_bonus=0
        ).effective_memory_limit
        max_accepted = REFERRAL_TOTAL_PAYOUT_BUDGET_MEMORIES - 1
        assert free_only + max_accepted < basic_only

    def test_zero_floor_still_applies(self) -> None:
        """A tier that excludes memories cannot be lifted by a referral.

        ``_zero_floor`` is the #569 defense-in-depth guard. The referral bonus is
        summed with the addon bonus *before* that guard precisely so it inherits
        the protection rather than bypassing it.
        """
        ws = Workspace(plan_name="free", addon_memory_bonus=0, referral_memory_bonus=500)
        object.__setattr__(ws, "_plan_tier", MagicMock(memory_limit=0))
        assert ws.effective_memory_limit == 0


class TestPendingGrantSQL:
    """The re-homing UPDATE must emit SQL PostgreSQL actually accepts (#1470).

    None of the other tests touch a database, so a predicate that only fails at
    execution time would ship silently. Compiling the statement is the cheap
    assertion that catches it.
    """

    def _sql(self) -> str:
        from sqlalchemy.dialects import postgresql

        from models.referral import ReferralGrant
        from services.referral_service import build_pending_grant_update

        stmt = build_pending_grant_update(
            ReferralGrant.referrer_user_id,
            ReferralGrant.referrer_workspace_id,
            "user_1",
            uuid4(),
        )
        return str(stmt.compile(dialect=postgresql.dialect()))

    def test_uses_null_safe_inequality(self) -> None:
        assert "IS DISTINCT FROM" in self._sql()

    def test_does_not_emit_is_not_against_a_uuid(self) -> None:
        """``IS NOT <uuid>`` is a PostgreSQL syntax error.

        PostgreSQL allows ``IS NOT`` only against NULL / TRUE / FALSE / UNKNOWN.
        SQLAlchemy's ``is_not()`` happily compiles it for any operand.
        """
        sql = self._sql()
        assert "IS NOT DISTINCT FROM" not in sql  # wrong polarity
        # The only legitimate IS NOT in this statement is the NULL check on
        # workspaces.deleted_at inside the dead-workspace subquery.
        assert sql.count("IS NOT NULL") == 1
        assert re.search(r"IS NOT (?!NULL|DISTINCT|TRUE|FALSE|UNKNOWN)", sql) is None

    def test_matches_rows_whose_workspace_is_unset(self) -> None:
        """The NULL branch is the whole point — assert it survives compilation."""
        assert "IS NULL" in self._sql()

    @staticmethod
    def _flat(stmt) -> str:
        from sqlalchemy.dialects import postgresql

        return " ".join(str(stmt.compile(dialect=postgresql.dialect())).split())

    def _locked_rows_update_sql(self) -> str:
        from models.referral import ReferralGrant
        from services.referral_service import build_pending_grant_update

        return self._flat(
            build_pending_grant_update(
                ReferralGrant.referred_user_id,
                ReferralGrant.referred_workspace_id,
                "user_1",
                uuid4(),
                ids=[uuid4(), uuid4()],
            )
        )

    def _pending_rows_lock_sql(self) -> str:
        from services.referral_service import build_pending_grant_lock

        return self._flat(build_pending_grant_lock("user_1", uuid4()))

    def test_the_update_touches_only_the_rows_the_apply_locked(self) -> None:
        """#2602: restricted to the ids the ``SKIP LOCKED`` select returned (by
        default none), and still carrying the whole pending predicate."""
        for sql in (" ".join(self._sql().split()), self._locked_rows_update_sql()):
            assert "referral_grants.id IN (" in sql
            assert "IS DISTINCT FROM" in sql
            assert "workspace_id IS NULL" in sql
            assert "workspaces.deleted_at IS NOT NULL" in sql
            assert "referral_grants.revoked_at IS NULL" in sql

    def test_the_pending_rows_are_locked_skip_locked_in_id_order(self) -> None:
        """#2602: one select over both sides' pending rows, ``FOR UPDATE SKIP
        LOCKED`` in id order, so the apply never waits on a grant row."""
        sql = self._pending_rows_lock_sql()
        assert sql.startswith("SELECT referral_grants.id FROM referral_grants WHERE ")
        assert sql.endswith("ORDER BY referral_grants.id FOR UPDATE SKIP LOCKED")
        assert "referral_grants.referrer_user_id = " in sql
        assert "referral_grants.referred_user_id = " in sql
        assert sql.count("IS DISTINCT FROM") == 2
        assert "referral_grants.revoked_at IS NULL" in sql
        assert re.search(r"IS NOT (?!NULL|DISTINCT|TRUE|FALSE|UNKNOWN)", sql) is None


class TestEntitlementConsistency:
    """Every consumer of the memory limit must agree with the ORM property (#1470).

    The referral bonus stacks into ``effective_memory_limit`` but lives outside
    the addon machinery, so any code that recomputes a memory limit from
    ``plan_tier + addon_memory_bonus`` silently under-reports. Each test here
    pins one such consumer to the property.
    """

    def test_admin_quota_guard_matches_effective_memory_limit(self) -> None:
        """``_effective_for_guard`` drives the LD-7 wedge in the admin quota PUT.

        Under-computing there rejects admin addon reductions that are actually
        safe, telling the operator the workspace is over a limit it is not over.
        """
        from api.routes.admin_plans import _effective_for_guard

        tier = PLAN_TIERS["free"]
        ws = Workspace(
            plan_name="free",
            addon_memory_bonus=10000,
            referral_memory_bonus=1500,
        )
        assert (
            _effective_for_guard(tier, "memory", ws.addon_memory_bonus, ws.referral_memory_bonus)
            == ws.effective_memory_limit
        )

    def test_admin_quota_guard_keeps_the_zero_base_gate(self) -> None:
        """A referral bonus must not open a dimension the tier excludes."""
        from api.routes.admin_plans import _effective_for_guard

        tier = PLAN_TIERS["free"]
        # public_calls_per_day is 0 on FREE; the guard's zero-base rule must win
        # regardless of any extra bonus passed in.
        assert _effective_for_guard(tier, "sleep_contexts", 5, 1500) == 0

    def test_downgrade_eligibility_uses_the_same_memory_limit(self) -> None:
        """The MEMORIES downgrade blocker must not ignore the referral bonus.

        Otherwise a user is told to delete memories they are still entitled to
        keep — the bonus survives a plan change because it is locally-owned.
        """
        from models.auth import _zero_floor

        tier = PLAN_TIERS["basic"]
        ws = Workspace(plan_name="basic", addon_memory_bonus=0, referral_memory_bonus=1500)
        downgrade_limit = _zero_floor(
            tier.memory_limit,
            (ws.addon_memory_bonus or 0) + (ws.referral_memory_bonus or 0),
        )
        assert downgrade_limit == ws.effective_memory_limit


def _session_user() -> dict:
    return {"user_id": "user_referee", "email": "referee@test.com", "role": "user"}


def _admin_user() -> dict:
    return {"user_id": "admin_1", "email": "admin@test.com", "role": "admin"}


@pytest.fixture
def client():
    async def mock_session():
        return _session_user()

    async def mock_admin():
        return _admin_user()

    async def mock_db():
        yield MagicMock()

    app.dependency_overrides[require_session_auth] = mock_session
    app.dependency_overrides[require_admin] = mock_admin
    app.dependency_overrides[get_db] = mock_db
    yield TestClient(app, raise_server_exceptions=False)
    app.dependency_overrides.clear()


@pytest.fixture
def referrals_enabled(monkeypatch):
    """Turn the deployment kill switch on for the duration of a test."""
    settings = get_settings()
    monkeypatch.setattr(settings, "enable_referrals", True)
    return settings


def _mock_grant() -> MagicMock:
    return MagicMock(
        id=uuid4(),
        referrer_user_id="user_referrer",
        referrer_workspace_id=uuid4(),
        referred_user_id="user_referee",
        referred_workspace_id=uuid4(),
        referrer_bonus_memories=500,
        referred_bonus_memories=500,
        granted_at=datetime(2026, 8, 1, tzinfo=UTC),
        revoked_at=None,
        revoked_reason=None,
    )


class TestKillSwitch:
    """``enable_referrals`` gates the user-facing surface but not the admin one."""

    def test_summary_404s_when_disabled(self, client, monkeypatch) -> None:
        monkeypatch.setattr(get_settings(), "enable_referrals", False)
        assert client.get("/api/v1/referrals/me").status_code == 404

    def test_redeem_404s_when_disabled(self, client, monkeypatch) -> None:
        monkeypatch.setattr(get_settings(), "enable_referrals", False)
        response = client.post("/api/v1/referrals/redeem", json={"code": "abc"})
        assert response.status_code == 404

    def test_admin_ledger_stays_reachable_when_disabled(self, client, monkeypatch) -> None:
        """An operator must be able to unwind grants after hitting the kill switch."""
        monkeypatch.setattr(get_settings(), "enable_referrals", False)
        monkeypatch.setattr(
            "services.referral_service.ReferralService.list_grants",
            AsyncMock(return_value=([], 0)),
        )
        response = client.get("/api/v1/admin/referrals")
        assert response.status_code == 200

    def test_admin_ledger_passes_the_referred_user_filter_to_the_service(
        self, client, monkeypatch
    ) -> None:
        """#2836: ``referred_user_id`` reaches ``list_grants``; absent, it is ``None``."""
        service = AsyncMock(return_value=([], 0))
        monkeypatch.setattr("services.referral_service.ReferralService.list_grants", service)

        response = client.get(
            "/api/v1/admin/referrals",
            params={"referred_user_id": "u-referred", "referrer_user_id": "u-referrer"},
        )
        assert response.status_code == 200
        assert response.json() == {"items": [], "total": 0, "limit": 50, "offset": 0}
        service.assert_awaited_once_with(
            referrer_user_id="u-referrer",
            referred_user_id="u-referred",
            include_revoked=True,
            limit=50,
            offset=0,
        )

        service.reset_mock()
        assert client.get("/api/v1/admin/referrals").status_code == 200
        service.assert_awaited_once_with(
            referrer_user_id=None,
            referred_user_id=None,
            include_revoked=True,
            limit=50,
            offset=0,
        )

    def test_admin_ledger_filter_answers_an_operator_in_service_mode(self, monkeypatch) -> None:
        """#2836: the filter works for an operator principal, which has no ``users`` row."""
        import secrets

        token = secrets.token_hex(32)
        settings = get_settings()
        monkeypatch.setattr(settings, "system_admin_mode", "service")
        monkeypatch.setattr(settings, "system_admin_service_token", token)
        monkeypatch.setattr(settings, "system_admin_service_token_previous", "")
        monkeypatch.setattr(settings, "system_admin_service_allowed_cidrs", "")
        service = AsyncMock(return_value=([_mock_grant()], 1))
        monkeypatch.setattr("services.referral_service.ReferralService.list_grants", service)

        async def _db():
            yield MagicMock()

        app.dependency_overrides[get_db] = _db
        try:
            response = TestClient(app, raise_server_exceptions=False).get(
                "/api/v1/admin/referrals",
                params={"referred_user_id": "u-referred"},
                headers={"Authorization": f"Bearer {token}", "X-Operator-Email": "ops@example.com"},
            )
        finally:
            app.dependency_overrides.clear()

        assert response.status_code == 200, response.text
        assert response.json()["total"] == 1
        assert service.await_args.kwargs["referred_user_id"] == "u-referred"

    def test_disabled_404_is_indistinguishable_from_a_missing_route(
        self, client, monkeypatch
    ) -> None:
        """A feature-specific detail would make the route enumerable.

        "Referral program is not enabled" tells a prober the endpoint exists and
        what it is — the same leak the uniform REFERRAL-001 refusals close.
        """
        monkeypatch.setattr(get_settings(), "enable_referrals", False)
        disabled = client.get("/api/v1/referrals/me")
        missing = client.get("/api/v1/this-route-does-not-exist")
        assert disabled.status_code == missing.status_code == 404
        assert disabled.json() == missing.json()

    def test_disabled_surface_404s_for_unauthenticated_callers_too(self, monkeypatch) -> None:
        """The kill switch must be evaluated BEFORE auth.

        If it ran after, an anonymous caller would get 401 while a logged-in one
        got 404 — the split itself advertises that the endpoint exists.
        """
        monkeypatch.setattr(get_settings(), "enable_referrals", False)

        async def mock_db():
            yield MagicMock()

        app.dependency_overrides[get_db] = mock_db
        try:
            unauth = TestClient(app, raise_server_exceptions=False)
            assert unauth.get("/api/v1/referrals/me").status_code == 404
            assert unauth.post("/api/v1/referrals/redeem", json={"code": "x"}).status_code == 404
        finally:
            app.dependency_overrides.clear()

    def test_system_info_exposes_the_flag(self, client) -> None:
        features = client.get("/api/v1/system/info").json()["features"]
        assert "referrals" in features

    def test_system_info_does_not_leak_reward_amounts(self, client) -> None:
        """Telling an unauthenticated caller what a fresh account is worth is free
        reconnaissance for a farmer."""
        body = client.get("/api/v1/system/info").text
        assert "reward" not in body.lower()


class TestSummary:
    def test_returns_code_and_remaining_slots(self, client, referrals_enabled, monkeypatch) -> None:
        monkeypatch.setattr(
            "services.referral_service.ReferralService.get_summary",
            AsyncMock(
                return_value=ReferralSummary(
                    code="abc123",
                    max_grants=3,
                    used_grants=1,
                    referee_reward_memories=500,
                    referrer_reward_memories=500,
                    earned_memories=500,
                )
            ),
        )
        body = client.get("/api/v1/referrals/me").json()
        assert body["code"] == "abc123"
        assert body["remaining_grants"] == 2
        assert body["earned_memories"] == 500

    def test_remaining_never_goes_negative(self, client, referrals_enabled, monkeypatch) -> None:
        """The cap can be lowered by config while users sit above it."""
        monkeypatch.setattr(
            "services.referral_service.ReferralService.get_summary",
            AsyncMock(
                return_value=ReferralSummary(
                    code="abc123",
                    max_grants=1,
                    used_grants=4,
                    referee_reward_memories=500,
                    referrer_reward_memories=500,
                    earned_memories=2000,
                )
            ),
        )
        assert client.get("/api/v1/referrals/me").json()["remaining_grants"] == 0

    def test_says_whether_the_caller_can_still_redeem(
        self, client, referrals_enabled, monkeypatch
    ) -> None:
        """#3310: the naive-UTC end of the window goes out with a ``Z``."""
        monkeypatch.setattr(
            "services.referral_service.ReferralService.get_summary",
            AsyncMock(
                return_value=ReferralSummary(
                    code="abc123",
                    max_grants=3,
                    used_grants=0,
                    referee_reward_memories=500,
                    referrer_reward_memories=500,
                    earned_memories=0,
                    can_redeem=True,
                    redeem_window_ends_at=datetime(2026, 8, 4, 9, 30),
                )
            ),
        )
        body = client.get("/api/v1/referrals/me").json()
        assert body["can_redeem"] is True
        assert body["redeem_window_ends_at"] == "2026-08-04T09:30:00Z"


class TestRedeem:
    def test_success_returns_the_grant(self, client, referrals_enabled, monkeypatch) -> None:
        monkeypatch.setattr(
            "services.referral_service.ReferralService.redeem",
            AsyncMock(return_value=_mock_grant()),
        )
        response = client.post("/api/v1/referrals/redeem", json={"code": "abc123"})
        assert response.status_code == 201
        assert response.json()["referred_bonus_memories"] == 500

    @pytest.mark.parametrize(
        ("exc", "expected_code"),
        [
            (ReferralCodeInvalidError(), "REFERRAL-001"),
            (ReferralSelfError(), "REFERRAL-002"),
            (ReferralAlreadyRedeemedError(), "REFERRAL-003"),
            (ReferralWindowClosedError(window_hours=72), "REFERRAL-004"),
            # Cap-reached deliberately shares 001 — see the next test.
            (ReferralCapReachedError(), "REFERRAL-001"),
        ],
    )
    def test_refusals_map_to_400_with_routable_codes(
        self, client, referrals_enabled, monkeypatch, exc, expected_code
    ) -> None:
        monkeypatch.setattr(
            "services.referral_service.ReferralService.redeem",
            AsyncMock(side_effect=exc),
        )
        response = client.post("/api/v1/referrals/redeem", json={"code": "abc123"})
        assert response.status_code == 400
        assert expected_code in response.text

    def test_invalid_code_and_cap_reached_are_byte_identical_to_the_caller(self) -> None:
        """Probing a code must not reveal whether it exists or who owns it.

        Both the message AND the error_code have to match: a distinct code is
        just as good an oracle as a distinct message, and would tell a prober
        "this code is real, merely exhausted".
        """
        invalid, capped = ReferralCodeInvalidError(), ReferralCapReachedError()
        assert invalid.message == capped.message
        assert invalid.error_code == capped.error_code

    def test_missing_user_row_is_404_not_a_referral_refusal(
        self, client, referrals_enabled, monkeypatch
    ) -> None:
        """A missing ``users`` row is resource-not-found, not a code refusal.

        The caller is session-authenticated; an absent row means an erased
        account with a live session. Answering ``REFERRAL-001`` ("this referral
        code is not valid") would be a lie for ``GET /referrals/me``, where no
        code was submitted at all, and would blur what the REFERRAL-* codes mean.
        """
        from utils.exceptions import NotFoundException

        monkeypatch.setattr(
            "services.referral_service.ReferralService.get_summary",
            AsyncMock(side_effect=NotFoundException("User", "user_referee")),
        )
        response = client.get("/api/v1/referrals/me")
        assert response.status_code == 404
        assert "REFERRAL-" not in response.text

    def test_missing_user_row_on_redeem_is_also_404(
        self, client, referrals_enabled, monkeypatch
    ) -> None:
        from utils.exceptions import NotFoundException

        monkeypatch.setattr(
            "services.referral_service.ReferralService.redeem",
            AsyncMock(side_effect=NotFoundException("User", "user_referee")),
        )
        response = client.post("/api/v1/referrals/redeem", json={"code": "abc123"})
        assert response.status_code == 404
        assert "REFERRAL-" not in response.text

    def test_caller_state_refusals_keep_distinct_codes(self) -> None:
        """Refusals about the CALLER's own state may stay distinguishable.

        They leak nothing about the submitted code because ``redeem`` evaluates
        them before it ever looks the code up.
        """
        codes = {
            ReferralSelfError().error_code,
            ReferralAlreadyRedeemedError().error_code,
            ReferralWindowClosedError(window_hours=72).error_code,
        }
        assert len(codes) == 3
        assert ReferralCodeInvalidError().error_code not in codes

    def test_empty_code_is_rejected_before_the_service(self, client, referrals_enabled) -> None:
        assert client.post("/api/v1/referrals/redeem", json={"code": ""}).status_code == 422

    def test_a_busy_workspace_is_a_409_the_client_retries(
        self, client, referrals_enabled, monkeypatch
    ) -> None:
        """#2443: ``redeem`` takes the workspace rows it credits ``NOWAIT``; one
        another transaction still holds after the tries is a 409 (nothing was
        paid), not a ``REFERRAL-*`` refusal."""
        monkeypatch.setattr(
            "services.referral_service.ReferralService.redeem",
            AsyncMock(
                side_effect=ConflictError("Workspace is being modified; retry the operation")
            ),
        )
        response = client.post("/api/v1/referrals/redeem", json={"code": "abc123"})
        assert response.status_code == 409
        assert response.json() == {
            "error": "RES-002",
            "message": "Workspace is being modified; retry the operation",
            "details": {},
        }


class TestAdminRevoke:
    def test_revoke_requires_a_reason(self, client) -> None:
        response = client.post(f"/api/v1/admin/referrals/{uuid4()}/revoke", json={"reason": ""})
        assert response.status_code == 422

    def test_revoke_404s_for_unknown_grant(self, client, monkeypatch) -> None:
        monkeypatch.setattr(
            "services.referral_service.ReferralService.revoke",
            AsyncMock(return_value=(None, False)),
        )
        response = client.post(
            f"/api/v1/admin/referrals/{uuid4()}/revoke", json={"reason": "abuse"}
        )
        assert response.status_code == 404

    def _revoke_client(self, monkeypatch, grant, changed: bool) -> tuple[TestClient, list[dict]]:
        """A client whose session can actually commit, capturing AuditLog rows.

        The shared ``client`` fixture yields a bare ``MagicMock`` session, so
        ``await db.commit()`` raises — fine for the paths that reject before
        committing, not for these.
        """

        async def mock_admin():
            return _admin_user()

        db = MagicMock()
        db.commit = AsyncMock()
        db.rollback = AsyncMock()

        async def mock_db():
            yield db

        added: list[dict] = []

        def capture(**kwargs):
            added.append(kwargs)
            return MagicMock()

        monkeypatch.setattr(
            "services.referral_service.ReferralService.revoke",
            AsyncMock(return_value=(grant, changed)),
        )
        monkeypatch.setattr("api.routes.admin_referrals.AuditLog", capture)
        # What is mailed is tested on a real database
        # (tests/integration/test_referral_revoke_notices_db.py, #3316).
        self.scheduled = MagicMock()
        monkeypatch.setattr("api.routes.admin_referrals.schedule_revoke_notices", self.scheduled)
        app.dependency_overrides[require_admin] = mock_admin
        app.dependency_overrides[get_db] = mock_db
        return TestClient(app, raise_server_exceptions=False), added

    def test_first_revoke_writes_an_audit_row(self, monkeypatch) -> None:
        grant = _mock_grant()
        client, added = self._revoke_client(monkeypatch, grant, changed=True)
        try:
            response = client.post(
                f"/api/v1/admin/referrals/{grant.id}/revoke", json={"reason": "farming"}
            )
            assert response.status_code == 200
            assert len(added) == 1
            assert added[0]["user_metadata"]["reason"] == "farming"
            self.scheduled.assert_called_once()
            assert self.scheduled.call_args.args[1] is grant
        finally:
            app.dependency_overrides.clear()

    def test_retried_revoke_writes_no_second_audit_row(self, monkeypatch) -> None:
        """A no-op retry must not record a reason the ledger never stored.

        ``ReferralService.revoke`` keeps the ORIGINAL ``revoked_reason`` on a
        repeat call, so auditing unconditionally would leave an audit trail
        claiming a revocation happened for a reason written nowhere.
        """
        grant = _mock_grant()
        grant.revoked_at = datetime(2026, 8, 1, tzinfo=UTC)
        grant.revoked_reason = "farming"
        client, added = self._revoke_client(monkeypatch, grant, changed=False)
        try:
            response = client.post(
                f"/api/v1/admin/referrals/{grant.id}/revoke",
                json={"reason": "a different reason"},
            )
            assert response.status_code == 200
            assert added == []
            # The row is still returned, so the retry looks successful to the admin.
            assert response.json()["revoked_reason"] == "farming"
            self.scheduled.assert_not_called()
        finally:
            app.dependency_overrides.clear()

    def test_a_busy_workspace_is_a_409_with_the_revocation_rolled_back(self, monkeypatch) -> None:
        """#2443: the recompute takes the workspace rows ``NOWAIT``; one still
        held after the tries is a 409 the admin retries (the transaction
        wrapper rolls back and re-raises it rather than making it a 500), and
        nothing is audited."""

        async def mock_admin():
            return _admin_user()

        db = MagicMock()
        db.commit = AsyncMock()
        db.rollback = AsyncMock()

        async def mock_db():
            yield db

        audited = MagicMock()
        monkeypatch.setattr(
            "services.referral_service.ReferralService.revoke",
            AsyncMock(
                side_effect=ConflictError("Workspace is being modified; retry the operation")
            ),
        )
        monkeypatch.setattr("api.routes.admin_referrals.AuditLog", audited)
        scheduled = MagicMock()
        monkeypatch.setattr("api.routes.admin_referrals.schedule_revoke_notices", scheduled)
        app.dependency_overrides[require_admin] = mock_admin
        app.dependency_overrides[get_db] = mock_db
        try:
            response = TestClient(app, raise_server_exceptions=False).post(
                f"/api/v1/admin/referrals/{uuid4()}/revoke", json={"reason": "farming"}
            )
            assert response.status_code == 409
            # the ConflictError itself, through ``db_transaction``, as the
            # global handler renders it (the redeem's 409 is the same)
            assert response.json() == {
                "error": "RES-002",
                "message": "Workspace is being modified; retry the operation",
                "details": {},
            }
            db.rollback.assert_awaited()
            db.commit.assert_not_awaited()
            audited.assert_not_called()
            scheduled.assert_not_called()
        finally:
            app.dependency_overrides.clear()

    def test_non_admin_is_rejected(self) -> None:
        """The signup-gate router never got this test; this one does.

        No ``with`` block: entering the TestClient context runs the app lifespan,
        which needs a live Redis. These routes are reachable without it.
        """

        async def mock_db():
            yield MagicMock()

        app.dependency_overrides[get_db] = mock_db
        try:
            unauth = TestClient(app, raise_server_exceptions=False)
            assert unauth.get("/api/v1/admin/referrals").status_code in (401, 403)
            assert unauth.post(
                f"/api/v1/admin/referrals/{uuid4()}/revoke", json={"reason": "x"}
            ).status_code in (401, 403)
        finally:
            app.dependency_overrides.clear()
