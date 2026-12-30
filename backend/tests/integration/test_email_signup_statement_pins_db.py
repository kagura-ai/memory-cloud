"""Today's SQL statements of an e-mail sign-up with no host profile (#3391).

Literals captured before sign-up followed the host profile of its request, on
real PostgreSQL: the request (a new address, and one with an account), the
preview, and the completion through the service and through the route. Every
statement text is the engine's own with the whitespace collapsed.

Run on a private database only (``REQUIRE_TEST_DATABASE=1 TEST_DATABASE_URL=...``).
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import services.email_signup_service as svc_module
from api.routes import email_signup as routes
from auth.session import SESSION_COOKIE_NAME
from config.settings import get_settings
from models.account_host_profile import AccountHostProfile
from models.auth import EmailSignupRequest, User, Workspace, WorkspaceMember
from models.signup_gate import SignupGateConfig
from models.terms import TermsAcceptance
from services.email_signup_service import (
    AccountExistsNotice,
    EmailSignupService,
    PendingSignupEmail,
    SignupConsents,
)
from services.signup_gate_service import SignupGateService
from tests.api.test_email_signup_pins import Log
from tests.auth._host_profiles import no_access_read, recording_store
from tests.auth._mfa_policy import set_policy
from tests.integration._slot_world import StatementRecorder
from utils.datetime import utcnow
from utils.exceptions import PasswordLinkInvalidError

pytestmark = pytest.mark.asyncio(loop_scope="session")

PASSWORD = "Correct-Horse-Battery-42"
TERMS = "2026-01"
FRONTEND = "https://app.example.org"

GATE_CONFIG_SELECT = (
    "SELECT signup_gate_config.id, signup_gate_config.enabled, signup_gate_config.mode, "
    "signup_gate_config.github_sponsors_account, "
    "signup_gate_config.github_sponsors_token_encrypted, "
    "signup_gate_config.github_sponsors_webhook_secret_encrypted, "
    "signup_gate_config.github_sponsors_min_tier_cents, "
    "signup_gate_config.github_sponsors_grace_period_days, signup_gate_config.last_sync_at, "
    "signup_gate_config.created_at, signup_gate_config.updated_at FROM signup_gate_config WHERE "
    "signup_gate_config.id = $1::INTEGER"
)

USER_COUNT = "SELECT count(*) AS count_1 FROM users"

ACCOUNT_LOOKUP = (
    "SELECT users.email, users.email_verified_at, users.locale FROM users WHERE "
    "lower(users.email) = $1::VARCHAR LIMIT $2::INTEGER"
)

ADDRESS_LOCK = "SELECT pg_advisory_xact_lock(hashtextextended('email_signup:' || $1, 0))"

ADDRESS_CHECK = (
    "SELECT users.id FROM users WHERE lower(users.email) = $1::VARCHAR LIMIT $2::INTEGER"
)

REQUEST_INSERT = (
    "INSERT INTO email_signup_requests (email, token_hash, beta_invite_token_hash, locale, "
    "timezone, host_profile, expires_at) VALUES ($1::VARCHAR, $2::VARCHAR, $3::VARCHAR, "
    "$4::VARCHAR, $5::VARCHAR, $6::VARCHAR, $7::TIMESTAMP WITHOUT TIME ZONE) RETURNING "
    "email_signup_requests.id, email_signup_requests.created_at"
)

LIVE_REQUEST_SELECT = (
    "SELECT email_signup_requests.id, email_signup_requests.email, "
    "email_signup_requests.token_hash, email_signup_requests.beta_invite_token_hash, "
    "email_signup_requests.locale, email_signup_requests.timezone, "
    "email_signup_requests.host_profile, email_signup_requests.created_at, "
    "email_signup_requests.expires_at FROM email_signup_requests WHERE "
    "email_signup_requests.token_hash = $1::VARCHAR AND email_signup_requests.expires_at > "
    "$2::TIMESTAMP WITHOUT TIME ZONE"
)

CONSUME_DELETE = (
    "DELETE FROM email_signup_requests WHERE email_signup_requests.token_hash = $1::VARCHAR AND "
    "email_signup_requests.expires_at > $2::TIMESTAMP WITHOUT TIME ZONE RETURNING "
    "email_signup_requests.id, email_signup_requests.beta_invite_token_hash, "
    "email_signup_requests.locale, email_signup_requests.timezone"
)

REQUEST_STATEMENTS = [
    GATE_CONFIG_SELECT,
    USER_COUNT,
    ACCOUNT_LOOKUP,
    ADDRESS_LOCK,
    ADDRESS_CHECK,
    "DELETE FROM email_signup_requests WHERE email_signup_requests.email = $1::VARCHAR",
    REQUEST_INSERT,
]

EXISTING_ACCOUNT_STATEMENTS = [
    GATE_CONFIG_SELECT,
    USER_COUNT,
    ACCOUNT_LOOKUP,
]

PREVIEW_STATEMENTS = [
    LIVE_REQUEST_SELECT,
]

COMPLETION_STATEMENTS = [
    LIVE_REQUEST_SELECT,
    GATE_CONFIG_SELECT,
    USER_COUNT,
    ADDRESS_LOCK,
    CONSUME_DELETE,
    ADDRESS_CHECK,
    USER_COUNT,
    USER_COUNT,
    (
        "INSERT INTO users (email, user_id, name, picture, timezone, locale, role, "
        "is_initial_admin, current_workspace_id, login_id, password_hash, auth_method, "
        "totp_secret, totp_enabled, mfa_generation, totp_recovery_hashes, email_verified_at, "
        "provider_auto_link_blocked_at, announcement_prompt_seen_at, "
        "mcp_notice_prompt_seen_version, updated_at, last_login_at, known_devices_since, "
        "auth_provider, workspace_slot_bonus, referral_code, admitted_via, "
        "admitted_beta_invite_id, admitted_invite_issuer, admitted_by_user_id) VALUES "
        "($1::VARCHAR, $2::VARCHAR, $3::VARCHAR, $4::VARCHAR, $5::VARCHAR, $6::VARCHAR, "
        "$7::VARCHAR, $8::BOOLEAN, $9::UUID, $10::VARCHAR, $11::VARCHAR, $12::VARCHAR, "
        "$13::VARCHAR, $14::BOOLEAN, $15::VARCHAR, $16::JSONB, $17::TIMESTAMP WITHOUT TIME ZONE, "
        "$18::TIMESTAMP WITHOUT TIME ZONE, $19::TIMESTAMP WITHOUT TIME ZONE, $20::VARCHAR, "
        "$21::TIMESTAMP WITHOUT TIME ZONE, $22::TIMESTAMP WITHOUT TIME ZONE, $23::TIMESTAMP "
        "WITHOUT TIME ZONE, $24::VARCHAR, $25::INTEGER, $26::VARCHAR, $27::VARCHAR, $28::UUID, "
        "$29::VARCHAR, $30::VARCHAR) RETURNING users.id, users.created_at, "
        "users.daily_limit_resets_used"
    ),
    (
        "INSERT INTO audit_logs (user_email, user_id, action, resource, old_value_hash, "
        "new_value_hash, user_metadata, ip_address, user_agent) SELECT p0::VARCHAR, p1::VARCHAR, "
        "p2::VARCHAR, p3::VARCHAR, p4::VARCHAR, p5::VARCHAR, p6::JSON, p7::VARCHAR, p8::VARCHAR "
        "FROM (VALUES ($1::VARCHAR, $2::VARCHAR, $3::VARCHAR, $4::VARCHAR, $5::VARCHAR, "
        "$6::VARCHAR, $7::JSON, $8::VARCHAR, $9::VARCHAR, 0), ($10::VARCHAR, $11::VARCHAR, "
        "$12::VARCHAR, $13::VARCHAR, $14::VARCHAR, $15::VARCHAR, $16::JSON, $17::VARCHAR, "
        "$18::VARCHAR, 1)) AS imp_sen(p0, p1, p2, p3, p4, p5, p6, p7, p8, sen_counter) ORDER BY "
        "sen_counter RETURNING audit_logs.id, audit_logs.created_at, audit_logs.id AS id__1"
    ),
    (
        "INSERT INTO terms_acceptances (id, user_id, version, source, host_profile) VALUES "
        "($1::UUID, $2::VARCHAR, $3::VARCHAR, $4::VARCHAR, $5::VARCHAR) RETURNING "
        "terms_acceptances.accepted_at"
    ),
]

# The service's, then the personal workspace of a first sign-in.
ROUTE_COMPLETION_STATEMENTS = [
    *COMPLETION_STATEMENTS,
    (
        "SELECT workspace_invitations.id, workspace_invitations.public_id, "
        "workspace_invitations.workspace_id, workspace_invitations.token, "
        "workspace_invitations.email, workspace_invitations.role, "
        "workspace_invitations.invited_by, workspace_invitations.expires_at, "
        "workspace_invitations.accepted_at, workspace_invitations.accepted_by, "
        "workspace_invitations.allowed_context_ids, workspace_invitations.created_at, "
        "workspace_invitations.updated_at FROM workspace_invitations JOIN workspaces ON "
        "workspaces.id = workspace_invitations.workspace_id WHERE workspaces.deleted_at IS NULL "
        "AND lower(workspace_invitations.email) = $1::VARCHAR AND "
        "workspace_invitations.accepted_at IS NULL AND (workspace_invitations.expires_at IS NULL "
        "OR workspace_invitations.expires_at > $2::TIMESTAMP WITHOUT TIME ZONE) AND "
        "workspaces.plan_name IN ($3::VARCHAR, $4::VARCHAR) ORDER BY "
        "workspace_invitations.created_at DESC"
    ),
    (
        "SELECT users.id, users.email, users.user_id, users.name, users.picture, users.timezone, "
        "users.locale, users.role, users.is_initial_admin, users.current_workspace_id, "
        "users.login_id, users.password_hash, users.auth_method, users.totp_secret, "
        "users.totp_enabled, users.mfa_generation, users.totp_recovery_hashes, "
        "users.email_verified_at, users.provider_auto_link_blocked_at, "
        "users.announcement_prompt_seen_at, users.mcp_notice_prompt_seen_version, "
        "users.created_at, users.updated_at, users.last_login_at, users.known_devices_since, "
        "users.auth_provider, users.workspace_slot_bonus, users.daily_limit_resets_used, "
        "users.referral_code, users.admitted_via, users.admitted_beta_invite_id, "
        "users.admitted_invite_issuer, users.admitted_by_user_id, workspaces_1.id AS id_1, "
        "workspaces_1.name AS name_1, workspaces_1.description, workspaces_1.owner_user_id, "
        "workspaces_1.ownership_epoch, workspaces_1.host_profile_id, workspaces_1.plan_name, "
        "workspaces_1.daily_api_limit, workspaces_1.weekly_api_limit, "
        "workspaces_1.addon_memory_bonus, workspaces_1.addon_mcp_quota_bonus, "
        "workspaces_1.addon_rest_quota_bonus, workspaces_1.addon_public_quota_bonus, "
        "workspaces_1.addon_member_bonus, workspaces_1.addon_context_bonus, "
        "workspaces_1.addon_analysis_bonus, workspaces_1.addon_storage_bonus_mb, "
        "workspaces_1.addon_sleep_contexts_bonus, workspaces_1.addon_connector_bonus, "
        "workspaces_1.addon_memories_per_day_bonus, "
        "workspaces_1.addon_history_retention_days_bonus, workspaces_1.referral_memory_bonus, "
        "workspaces_1.daily_limit_reset_extra, workspaces_1.daily_limit_reset_last_used_at, "
        "workspaces_1.entitlement_source, workspaces_1.eligible_on_grant, "
        "workspaces_1.capacity_locked_since, workspaces_1.capacity_purge_final_notice_at, "
        "workspaces_1.capacity_purge_first_notice_at, workspaces_1.embedding_daily_cap_usd, "
        "workspaces_1.embedding_monthly_cap_usd, workspaces_1.analysis_default_model_id, "
        "workspaces_1.analysis_quality_model_id, workspaces_1.created_at AS created_at_1, "
        "workspaces_1.updated_at AS updated_at_1, workspaces_1.deleted_at FROM users LEFT OUTER "
        "JOIN workspaces AS workspaces_1 ON workspaces_1.id = users.current_workspace_id AND "
        "workspaces_1.deleted_at IS NULL WHERE users.user_id = $1::VARCHAR"
    ),
    "SELECT current_setting('lock_timeout')",
    "SAVEPOINT sa_savepoint_1",
    "SELECT set_config('lock_timeout', $1, true)",
    "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
    "RELEASE SAVEPOINT sa_savepoint_1",
    "SELECT set_config('lock_timeout', $1, true)",
    (
        "SELECT users.id, users.email, users.user_id, users.name, users.picture, users.timezone, "
        "users.locale, users.role, users.is_initial_admin, users.current_workspace_id, "
        "users.login_id, users.password_hash, users.auth_method, users.totp_secret, "
        "users.totp_enabled, users.mfa_generation, users.totp_recovery_hashes, "
        "users.email_verified_at, users.provider_auto_link_blocked_at, "
        "users.announcement_prompt_seen_at, users.mcp_notice_prompt_seen_version, "
        "users.created_at, users.updated_at, users.last_login_at, users.known_devices_since, "
        "users.auth_provider, users.workspace_slot_bonus, users.daily_limit_resets_used, "
        "users.referral_code, users.admitted_via, users.admitted_beta_invite_id, "
        "users.admitted_invite_issuer, users.admitted_by_user_id, workspaces_1.id AS id_1, "
        "workspaces_1.name AS name_1, workspaces_1.description, workspaces_1.owner_user_id, "
        "workspaces_1.ownership_epoch, workspaces_1.host_profile_id, workspaces_1.plan_name, "
        "workspaces_1.daily_api_limit, workspaces_1.weekly_api_limit, "
        "workspaces_1.addon_memory_bonus, workspaces_1.addon_mcp_quota_bonus, "
        "workspaces_1.addon_rest_quota_bonus, workspaces_1.addon_public_quota_bonus, "
        "workspaces_1.addon_member_bonus, workspaces_1.addon_context_bonus, "
        "workspaces_1.addon_analysis_bonus, workspaces_1.addon_storage_bonus_mb, "
        "workspaces_1.addon_sleep_contexts_bonus, workspaces_1.addon_connector_bonus, "
        "workspaces_1.addon_memories_per_day_bonus, "
        "workspaces_1.addon_history_retention_days_bonus, workspaces_1.referral_memory_bonus, "
        "workspaces_1.daily_limit_reset_extra, workspaces_1.daily_limit_reset_last_used_at, "
        "workspaces_1.entitlement_source, workspaces_1.eligible_on_grant, "
        "workspaces_1.capacity_locked_since, workspaces_1.capacity_purge_final_notice_at, "
        "workspaces_1.capacity_purge_first_notice_at, workspaces_1.embedding_daily_cap_usd, "
        "workspaces_1.embedding_monthly_cap_usd, workspaces_1.analysis_default_model_id, "
        "workspaces_1.analysis_quality_model_id, workspaces_1.created_at AS created_at_1, "
        "workspaces_1.updated_at AS updated_at_1, workspaces_1.deleted_at FROM users LEFT OUTER "
        "JOIN workspaces AS workspaces_1 ON workspaces_1.id = users.current_workspace_id AND "
        "workspaces_1.deleted_at IS NULL WHERE users.user_id = $1::VARCHAR"
    ),
    (
        "SELECT workspace_members.id, workspace_members.workspace_id, workspace_members.user_id, "
        "workspace_members.role, workspace_members.allowed_context_ids, "
        "workspace_members.invited_by, workspace_members.invited_at, workspace_members.joined_at, "
        "workspace_members.created_at, workspace_members.updated_at, workspaces.id AS id_1, "
        "workspaces.name, workspaces.description, workspaces.owner_user_id, "
        "workspaces.ownership_epoch, workspaces.host_profile_id, workspaces.plan_name, "
        "workspaces.daily_api_limit, workspaces.weekly_api_limit, workspaces.addon_memory_bonus, "
        "workspaces.addon_mcp_quota_bonus, workspaces.addon_rest_quota_bonus, "
        "workspaces.addon_public_quota_bonus, workspaces.addon_member_bonus, "
        "workspaces.addon_context_bonus, workspaces.addon_analysis_bonus, "
        "workspaces.addon_storage_bonus_mb, workspaces.addon_sleep_contexts_bonus, "
        "workspaces.addon_connector_bonus, workspaces.addon_memories_per_day_bonus, "
        "workspaces.addon_history_retention_days_bonus, workspaces.referral_memory_bonus, "
        "workspaces.daily_limit_reset_extra, workspaces.daily_limit_reset_last_used_at, "
        "workspaces.entitlement_source, workspaces.eligible_on_grant, "
        "workspaces.capacity_locked_since, workspaces.capacity_purge_final_notice_at, "
        "workspaces.capacity_purge_first_notice_at, workspaces.embedding_daily_cap_usd, "
        "workspaces.embedding_monthly_cap_usd, workspaces.analysis_default_model_id, "
        "workspaces.analysis_quality_model_id, workspaces.created_at AS created_at_1, "
        "workspaces.updated_at AS updated_at_1, workspaces.deleted_at FROM workspace_members JOIN "
        "workspaces ON workspaces.id = workspace_members.workspace_id WHERE "
        "workspace_members.user_id = $1::VARCHAR AND workspaces.host_profile_id IS NULL"
    ),
    "SELECT users.user_id FROM users WHERE users.user_id = $1::VARCHAR FOR UPDATE",
    (
        "INSERT INTO workspaces (name, description, owner_user_id, host_profile_id, plan_name, "
        "daily_limit_reset_last_used_at, eligible_on_grant, capacity_locked_since, "
        "capacity_purge_final_notice_at, capacity_purge_first_notice_at, embedding_daily_cap_usd, "
        "embedding_monthly_cap_usd, analysis_default_model_id, analysis_quality_model_id, "
        "updated_at, deleted_at) VALUES ($1::VARCHAR, $2::VARCHAR, $3::VARCHAR, $4::VARCHAR, "
        "$5::VARCHAR, $6::TIMESTAMP WITHOUT TIME ZONE, $7::BOOLEAN, $8::TIMESTAMP WITHOUT TIME "
        "ZONE, $9::TIMESTAMP WITHOUT TIME ZONE, $10::TIMESTAMP WITHOUT TIME ZONE, "
        "$11::NUMERIC(10, 6), $12::NUMERIC(10, 6), $13::BIGINT, $14::BIGINT, $15::TIMESTAMP "
        "WITHOUT TIME ZONE, $16::TIMESTAMP WITHOUT TIME ZONE) RETURNING workspaces.id, "
        "workspaces.ownership_epoch, workspaces.daily_api_limit, workspaces.weekly_api_limit, "
        "workspaces.addon_memory_bonus, workspaces.addon_mcp_quota_bonus, "
        "workspaces.addon_rest_quota_bonus, workspaces.addon_public_quota_bonus, "
        "workspaces.addon_member_bonus, workspaces.addon_context_bonus, "
        "workspaces.addon_analysis_bonus, workspaces.addon_storage_bonus_mb, "
        "workspaces.addon_sleep_contexts_bonus, workspaces.addon_connector_bonus, "
        "workspaces.addon_memories_per_day_bonus, workspaces.addon_history_retention_days_bonus, "
        "workspaces.referral_memory_bonus, workspaces.daily_limit_reset_extra, "
        "workspaces.entitlement_source, workspaces.created_at"
    ),
    (
        "INSERT INTO workspace_members (workspace_id, user_id, role, allowed_context_ids, "
        "invited_by, invited_at, joined_at, updated_at) VALUES ($1::UUID, $2::VARCHAR, $3, "
        "$4::UUID[], $5::VARCHAR, $6::TIMESTAMP WITHOUT TIME ZONE, now(), $7::TIMESTAMP WITHOUT "
        "TIME ZONE) RETURNING workspace_members.id, workspace_members.created_at"
    ),
    (
        "SELECT users.id, users.email, users.user_id, users.name, users.picture, users.timezone, "
        "users.locale, users.role, users.is_initial_admin, users.current_workspace_id, "
        "users.login_id, users.password_hash, users.auth_method, users.totp_secret, "
        "users.totp_enabled, users.mfa_generation, users.totp_recovery_hashes, "
        "users.email_verified_at, users.provider_auto_link_blocked_at, "
        "users.announcement_prompt_seen_at, users.mcp_notice_prompt_seen_version, "
        "users.created_at, users.updated_at, users.last_login_at, users.known_devices_since, "
        "users.auth_provider, users.workspace_slot_bonus, users.daily_limit_resets_used, "
        "users.referral_code, users.admitted_via, users.admitted_beta_invite_id, "
        "users.admitted_invite_issuer, users.admitted_by_user_id FROM users WHERE users.user_id = "
        "$1::VARCHAR"
    ),
    "UPDATE users SET current_workspace_id=$1::UUID, updated_at=now() WHERE users.id = $2::INTEGER",
    (
        "SELECT workspaces.id, workspaces.name, workspaces.description, workspaces.owner_user_id, "
        "workspaces.ownership_epoch, workspaces.host_profile_id, workspaces.plan_name, "
        "workspaces.daily_api_limit, workspaces.weekly_api_limit, workspaces.addon_memory_bonus, "
        "workspaces.addon_mcp_quota_bonus, workspaces.addon_rest_quota_bonus, "
        "workspaces.addon_public_quota_bonus, workspaces.addon_member_bonus, "
        "workspaces.addon_context_bonus, workspaces.addon_analysis_bonus, "
        "workspaces.addon_storage_bonus_mb, workspaces.addon_sleep_contexts_bonus, "
        "workspaces.addon_connector_bonus, workspaces.addon_memories_per_day_bonus, "
        "workspaces.addon_history_retention_days_bonus, workspaces.referral_memory_bonus, "
        "workspaces.daily_limit_reset_extra, workspaces.daily_limit_reset_last_used_at, "
        "workspaces.entitlement_source, workspaces.eligible_on_grant, "
        "workspaces.capacity_locked_since, workspaces.capacity_purge_final_notice_at, "
        "workspaces.capacity_purge_first_notice_at, workspaces.embedding_daily_cap_usd, "
        "workspaces.embedding_monthly_cap_usd, workspaces.analysis_default_model_id, "
        "workspaces.analysis_quality_model_id, workspaces.created_at, workspaces.updated_at, "
        "workspaces.deleted_at FROM workspaces WHERE workspaces.id = $1::UUID"
    ),
    (
        "SELECT workspaces.id FROM workspaces WHERE workspaces.owner_user_id = $1::VARCHAR AND "
        "workspaces.deleted_at IS NULL AND workspaces.host_profile_id IS NULL ORDER BY "
        "workspaces.created_at ASC LIMIT $2::INTEGER"
    ),
    (
        "SELECT EXISTS (SELECT referral_grants.id FROM referral_grants WHERE "
        "referral_grants.revoked_at IS NULL AND (referral_grants.referrer_user_id = $1::VARCHAR "
        "AND (referral_grants.referrer_workspace_id IS NULL OR "
        "referral_grants.referrer_workspace_id IN (SELECT workspaces.id FROM workspaces WHERE "
        "workspaces.deleted_at IS NOT NULL)) OR referral_grants.referred_user_id = $2::VARCHAR "
        "AND (referral_grants.referred_workspace_id IS NULL OR "
        "referral_grants.referred_workspace_id IN (SELECT workspaces.id FROM workspaces WHERE "
        "workspaces.deleted_at IS NOT NULL)))) AS anon_1"
    ),
]

ROUTE_COMPLETION_COMMANDS = [
    ("setex", "session:<sid>"),
    ("sadd", "user_sessions:<user>"),
    ("expire", "user_sessions:<user>"),
]


def address(prefix: str = "p") -> str:
    return f"{prefix}-{uuid4().hex[:10]}@example.test"


def token_of(pending: Any) -> str:
    assert isinstance(pending, PendingSignupEmail)
    return pending.verify_url.split("token=", 1)[1]


async def ask(maker, email: str, **profile: str) -> Any:
    """``EmailSignupService.request`` on a session of its own."""
    async with maker() as db:
        return await EmailSignupService(db).request(
            email=email,
            beta_invite_token_hash=None,
            locale="ja",
            timezone="Asia/Tokyo",
            **profile,
        )


async def finish(maker, token: str, *, terms: str | None = TERMS, **profile: str) -> Any:
    """``EmailSignupService.complete`` on a session of its own."""
    async with maker() as db:
        return await EmailSignupService(db).complete(
            raw_token=token,
            new_password=PASSWORD,
            name="N",
            consents=SignupConsents(terms_version=terms),
            ip_address="192.0.2.10",
            user_agent="pytest",
            **profile,
        )


def plain_request() -> Any:
    return SimpleNamespace(
        client=SimpleNamespace(host="192.0.2.10"), headers={"user-agent": "pytest"}
    )


def route_store(monkeypatch) -> tuple[Any, Any]:
    """The session store of the route over a recording Redis; the limiter, the
    first-browser note and the sign-in policy do nothing."""
    set_policy(monkeypatch, "off")
    monkeypatch.setattr(routes, "increment_counter", AsyncMock(return_value=1))
    monkeypatch.setattr(routes, "note_browser_sign_in", AsyncMock())
    manager, recorder = recording_store(monkeypatch, 3600)
    monkeypatch.setattr(routes.auth_module, "_session_manager", manager)
    return manager, recorder


async def finish_through_route(
    maker, token: str, request: Any, *, terms: str | None = TERMS
) -> Any:
    async with maker() as db:
        return await routes.complete_email_signup(
            routes.EmailSignupCompleteBody(
                token=token, new_password=PASSWORD, name="N", accepted_terms=terms
            ),
            request,
            db=db,
        )


def session_id_of(response: Any) -> str:
    name, value = response.headers["set-cookie"].split(";", 1)[0].split("=", 1)
    assert name == SESSION_COOKIE_NAME
    return value


def stable(commands: list[tuple[str, str]], sid: str, user_id: str) -> list[tuple[str, str]]:
    return [(name, key.replace(sid, "<sid>").replace(user_id, "<user>")) for name, key in commands]


async def account_of(db: AsyncSession, email: str) -> User | None:
    db.expire_all()
    return (await db.execute(select(User).where(User.email == email))).scalar_one_or_none()


async def request_rows(db: AsyncSession, email: str) -> list[str | None]:
    """The stored profile of every pending request for the address."""
    rows = await db.execute(
        select(EmailSignupRequest.host_profile).where(EmailSignupRequest.email == email)
    )
    return list(rows.scalars().all())


async def acceptances(db: AsyncSession, user_id: str) -> list[tuple[str, str | None]]:
    rows = await db.execute(
        select(TermsAcceptance.version, TermsAcceptance.host_profile).where(
            TermsAcceptance.user_id == user_id
        )
    )
    return [(row.version, row.host_profile) for row in rows.all()]


async def access_rows(db: AsyncSession, user_id: str) -> list[tuple[str, str, str]]:
    rows = await db.execute(
        select(
            AccountHostProfile.host_profile,
            AccountHostProfile.state,
            AccountHostProfile.started_via,
        ).where(AccountHostProfile.user_id == user_id)
    )
    return [(row.host_profile, row.state, row.started_via) for row in rows.all()]


async def owned_workspaces(db: AsyncSession, user_id: str) -> int:
    return int(
        await db.scalar(
            select(func.count()).select_from(Workspace).where(Workspace.owner_user_id == user_id)
        )
        or 0
    )


async def forget_workspaces(db: AsyncSession, user_id: str) -> None:
    """Delete the workspaces a completion through the route committed."""
    await db.rollback()
    await db.execute(update(User).where(User.user_id == user_id).values(current_workspace_id=None))
    owned = select(Workspace.id).where(Workspace.owner_user_id == user_id)
    await db.execute(delete(WorkspaceMember).where(WorkspaceMember.workspace_id.in_(owned)))
    await db.execute(delete(Workspace).where(Workspace.owner_user_id == user_id))
    await db.commit()


@pytest_asyncio.fixture(loop_scope="session")
async def maker(async_engine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)


@pytest_asyncio.fixture(loop_scope="session")
async def verified(db_session: AsyncSession) -> AsyncIterator[User]:
    """One account with a verified address; no test is the first account."""
    user = User(
        email=address("verified"),
        user_id=f"seed-{uuid4().hex[:10]}",
        role="user",
        auth_method="oauth",
        auth_provider="google",
        email_verified_at=utcnow(),
    )
    db_session.add(user)
    await db_session.commit()
    yield user


@pytest_asyncio.fixture(loop_scope="session", autouse=True)
async def env(monkeypatch: pytest.MonkeyPatch, db_session: AsyncSession, verified: User):
    """Open registration, gate off, one terms version, announcements off."""
    settings = get_settings()
    monkeypatch.setattr(settings, "enable_email_signup", True)
    monkeypatch.setattr(settings, "allow_registration", True)
    monkeypatch.setattr(settings, "terms_version", TERMS)
    monkeypatch.setattr(settings, "announcement_emails_enabled", False)
    monkeypatch.setattr(settings, "frontend_url", FRONTEND)
    monkeypatch.setenv("FRONTEND_URL", FRONTEND)
    slot = AsyncMock(return_value=True)
    monkeypatch.setattr(svc_module, "_claim_notice_slot", slot)
    monkeypatch.setattr(svc_module, "_over_daily_invite_limit", AsyncMock(return_value=False))
    log = Log()
    monkeypatch.setattr(svc_module, "logger", log)
    gate = SignupGateService(db_session)
    config = await gate.get_config()
    previous = (config.enabled, config.mode)
    await gate.update_config(enabled=False, mode="manual")
    yield SimpleNamespace(settings=settings, slot=slot, log=log)
    await db_session.rollback()
    await db_session.execute(
        update(SignupGateConfig)
        .where(SignupGateConfig.id == 1)
        .values(enabled=previous[0], mode=previous[1])
    )
    await db_session.commit()


async def test_the_request_statements(env, maker, async_engine, db_session) -> None:
    email = address()
    with StatementRecorder(async_engine) as recorded:
        pending = await ask(maker, email)
    assert recorded.statements == REQUEST_STATEMENTS, recorded.statements
    assert [s for s in recorded.statements if s.startswith("INSERT")] == [REQUEST_INSERT]
    assert await request_rows(db_session, email) == [None]
    assert pending.verify_url.startswith(f"{FRONTEND}/signup/verify?token=")
    ((level, event, fields),) = env.log.calls
    assert (level, event) == ("info", "email_signup_requested")
    assert set(fields) == {"request_id", "admission", "email_hmac"}


async def test_the_request_statements_for_an_existing_account(
    env, maker, async_engine, db_session, verified
) -> None:
    with StatementRecorder(async_engine) as recorded:
        notice = await ask(maker, verified.email)
    assert recorded.statements == EXISTING_ACCOUNT_STATEMENTS, recorded.statements
    # A new address runs the same lookup.
    assert recorded.statements[-1] in REQUEST_STATEMENTS
    assert isinstance(notice, AccountExistsNotice)
    assert (notice.to_email, notice.locale) == (verified.email, "ja")
    env.slot.assert_awaited_once_with(verified.email)
    assert await request_rows(db_session, verified.email) == []
    assert [event for _, event, _ in env.log.calls] == ["email_signup_request_existing_account"]


async def test_the_preview_statements(maker, async_engine) -> None:
    email = address()
    token = token_of(await ask(maker, email))
    async with maker() as db:
        with StatementRecorder(async_engine) as recorded:
            previewed, _expires = await EmailSignupService(db).preview(token)
    assert previewed == email
    assert recorded.statements == PREVIEW_STATEMENTS, recorded.statements


async def test_the_completion_statements(env, maker, async_engine, db_session) -> None:
    email = address()
    token = token_of(await ask(maker, email))
    env.log.calls.clear()
    with StatementRecorder(async_engine) as recorded:
        created = await finish(maker, token)
    assert recorded.statements == COMPLETION_STATEMENTS, recorded.statements
    assert [s for s in recorded.statements if s.startswith("DELETE")] == [CONSUME_DELETE]
    assert not [s for s in recorded.statements if "account_host_profiles" in s]
    user = await account_of(db_session, email)
    assert user is not None
    assert (user.user_id, user.auth_method, user.role) == (created.user_id, "password", "user")
    assert await acceptances(db_session, created.user_id) == [(TERMS, None)]
    assert await access_rows(db_session, created.user_id) == []
    assert await request_rows(db_session, email) == []
    assert [event for _, event, _ in env.log.calls] == ["email_signup_completed"]


async def test_a_refused_completion_spends_nothing_more_than_today(
    maker, async_engine, monkeypatch
) -> None:
    hashed = MagicMock()
    monkeypatch.setattr(svc_module, "hash_password", hashed)
    with StatementRecorder(async_engine) as recorded:
        with pytest.raises(PasswordLinkInvalidError):
            await finish(maker, "unknown-token")
    assert recorded.statements == PREVIEW_STATEMENTS, recorded.statements
    hashed.assert_not_called()


async def test_the_completion_through_the_route(
    maker, async_engine, db_session, monkeypatch, sign_in_sink
) -> None:
    _manager, recorder = route_store(monkeypatch)
    entered = no_access_read(monkeypatch)
    email = address()
    token = token_of(await ask(maker, email))
    with StatementRecorder(async_engine) as recorded:
        response = await finish_through_route(maker, token, plain_request())
    user = await account_of(db_session, email)
    assert user is not None
    user_id = user.user_id
    assert await owned_workspaces(db_session, user_id) == 1
    await forget_workspaces(db_session, user_id)

    assert response.status_code == 200
    assert json.loads(response.body) == {"redirect_url": f"{FRONTEND}/workspace/dashboard"}
    commands = stable(recorder.commands, session_id_of(response), user_id)
    assert recorded.statements == ROUTE_COMPLETION_STATEMENTS, recorded.statements
    assert recorded.statements[: len(COMPLETION_STATEMENTS)] == COMPLETION_STATEMENTS
    assert commands == ROUTE_COMPLETION_COMMANDS, commands
    assert entered == []
    assert [(r.action, r.user_id) for r in sign_in_sink.rows] == [("sign_in_succeeded", user_id)]
