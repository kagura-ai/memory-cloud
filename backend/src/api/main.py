"""Kagura Memory Cloud - FastAPI Application Entry Point.

Based on: kagura-ai/src/kagura/api/server.py
"""

import asyncio
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.base import BaseHTTPMiddleware

sys.path.insert(0, str(Path(__file__).parent.parent))

from config.constants import APP_VERSION
from config.settings import get_settings
from utils.db_helpers import is_deadlock
from utils.exceptions import (
    AdminProtectionError,
    AuthorizationError,
    DatabaseConnectionError,
    DuplicateFileError,
    MemoryCloudException,
    SurfaceSwitchedOffError,
)
from utils.logger import ensure_logger_configured, get_logger
from utils.url_redact import redact_invite_tokens

# Configure logging before anything below logs: building the app (route
# imports, middleware registration) already emits log lines, and uvicorn's
# handlers get the redacting formatter before its startup lines. Once per
# process: a host that configured logging first keeps it (#2241).
ensure_logger_configured()
logger = get_logger(__name__)


async def _start_scheduler_leader(app: FastAPI) -> None:
    """Start the APScheduler leader loop unless ``SCHEDULER_LEADER_ENABLED`` is off.

    The leader object (and through it the loop task) is held strongly on
    ``app.state``; ``None`` there tells the shutdown path there is nothing
    to stop. Test processes switch the leader off (#1988) so no cron job
    runs inside pytest and no lifespan holds the lock connection across
    event loops; a deployment that switches it off in every worker runs no
    background job at all, hence the warning.
    """
    settings = get_settings()
    if not settings.scheduler_leader_enabled:
        app.state.scheduler_leader = None
        logger.warning("scheduler_leader_disabled", reason="SCHEDULER_LEADER_ENABLED=false")
        return
    from tasks import register_scheduled_jobs
    from tasks.scheduler_leader import SchedulerLeader

    scheduler_leader = SchedulerLeader(
        register_jobs=register_scheduled_jobs,
        retry_seconds=settings.scheduler_leader_retry_seconds,
        ping_seconds=settings.scheduler_leader_ping_seconds,
    )
    app.state.scheduler_leader = scheduler_leader
    await scheduler_leader.start()
    logger.info("background_tasks_scheduled", scheduler_leader="pending")


# Upper bound on writing the audit mirror's pending lines at shutdown (#3166).
_AUDIT_MIRROR_DRAIN_TIMEOUT_S = 2.0

# Upper bound on closing the worker's Redis pool at shutdown (#1995).
_REDIS_CLOSE_TIMEOUT_SECONDS = 5.0


async def _close_redis_on_shutdown() -> None:
    """Close this worker's async Redis pool; bounded, logs and never raises (#1995)."""
    from db import redis as redis_db

    try:
        await asyncio.wait_for(redis_db.close_redis(), timeout=_REDIS_CLOSE_TIMEOUT_SECONDS)
    except Exception as exc:
        logger.warning("redis_close_failed", error_type=type(exc).__name__, error=str(exc))


# Upper bound on closing the worker's Qdrant client at shutdown (#2241).
_QDRANT_CLOSE_TIMEOUT_SECONDS = 5.0


async def _close_qdrant_on_shutdown() -> None:
    """Close this worker's async Qdrant client; bounded, logs and never raises (#2241)."""
    from db import qdrant as qdrant_db

    try:
        await asyncio.wait_for(qdrant_db.close_qdrant(), timeout=_QDRANT_CLOSE_TIMEOUT_SECONDS)
    except Exception as exc:
        logger.warning("qdrant_close_failed", error_type=type(exc).__name__, error=str(exc))


def _log_system_admin_mode() -> None:
    """Say at startup where the system-admin surface is served (#2767).

    WARNING in ``service``: such a process must sit on an internal network
    only. Never logs the credential, only whether one is configured.
    """
    from auth.system_admin_mode import system_admin_mode

    mode = system_admin_mode()
    settings = get_settings()
    log = logger.warning if mode == "service" else logger.info
    log(
        "system_admin_mode",
        mode=mode,
        service_token_configured=bool(settings.system_admin_service_token),
        previous_service_tokens=len(settings.system_admin_service_previous_tokens),
        allowed_cidrs_configured=bool(settings.system_admin_service_allowed_networks),
    )


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan events."""
    # Startup
    logger.info("application_starting", version=app.version)
    _log_system_admin_mode()
    # #3166: the stdout mirror of the audit trails, in every API worker
    # process and never in a CLI. With AUDIT_STDOUT_MIRROR empty (default)
    # nothing is registered.
    mirrored_trails = get_settings().audit_stdout_mirror_trails
    if mirrored_trails:
        from services.audit_mirror import install_audit_mirror

        install_audit_mirror(mirrored_trails)
    # #3162: one line while REQUIRE_MFA_FOR_PASSWORD is on (the mode and how
    # many accounts it covers have no second step yet). Never refuses startup.
    from auth.sign_in_policy import log_enforcement_at_startup, log_password_login_at_startup

    await log_enforcement_at_startup()
    # #3162: one line while PASSWORD_LOGIN_ENABLED is false (how many accounts
    # have only a password; error level when no system admin could sign in).
    await log_password_login_at_startup()
    from mcp_server.public.domains import log_application_hosts

    log_application_hosts()  # #2809: the hosts kept for the application (switch on)

    # Fail-closed: refuse to boot if OAuth endpoint overrides (E2E test-IdP
    # harness, #937) are active in production — they would redirect token
    # exchange to a non-Google/non-GitHub host.
    from auth.oauth_endpoints import assert_oauth_endpoints_safe

    assert_oauth_endpoints_safe()

    # #2918: WORKSPACE_SLOT_SUSPENSION=shadow|enforce refuses to start before
    # migration f56 created the slot tables (no database access while off).
    from services.workspace_slots import assert_slot_tables_ready

    await assert_slot_tables_ready()

    # #3262: write the OAUTH_DEPLOYMENT_CLIENTS clients into oauth_clients as
    # marked system rows. A client id held by another client refuses to start;
    # with the setting empty (default) there is no database access.
    from services.oauth_deployment_clients import sync_deployment_clients_at_startup

    await sync_deployment_clients_at_startup()

    # Migrations are managed by Alembic: `alembic upgrade head`

    # Initialize auth routes (Issue #13, #31)
    import auth.roles
    from api.routes.auth import initialize_auth_routes
    from auth.oauth2 import OAuth2Manager
    from auth.session import SessionManager
    from config.database import get_redis_url

    # Initialize RoleManager first (required for user role assignment)
    # Issue #38: Now using PostgreSQL persistence with async sessions
    auth.roles._role_manager = auth.roles.RoleManager(use_postgres=True)
    logger.info("role_manager_initialized (postgresql mode)")

    # Initialize OAuth2 and Session managers
    # Issue #51: OAuth2Manager is optional (only when Google OAuth is configured)
    import os

    global _session_middleware_manager
    google_client_id = os.getenv("GOOGLE_CLIENT_ID", "")
    oauth2_manager = OAuth2Manager(provider="google") if google_client_id else None
    _session_middleware_manager = SessionManager(redis_url=get_redis_url())
    # An additional host profile signs people in with a Google client of its own,
    # also when the default host has none. The manager then built is for the
    # profiles only, so the default host keeps its answers.
    from auth.profile_google import any_profile_google_client

    profile_oauth2_manager = (
        OAuth2Manager(provider="google")
        if oauth2_manager is None and any_profile_google_client()
        else None
    )
    initialize_auth_routes(
        oauth2_manager,
        _session_middleware_manager,
        profile_oauth2_manager=profile_oauth2_manager,
    )
    if oauth2_manager:
        logger.info("auth_routes_initialized (google oauth enabled)")
    else:
        logger.info("auth_routes_initialized (password only, google oauth disabled)")

    # Issue #1570: write LLM_PRICING_OVERRIDES into ``llm_pricing`` so the price
    # service, the SQL cost aggregation and the analysis pricing FK all see the
    # operator's prices. Append-only, no-op when nothing changed, and never a
    # reason not to boot — a transient DB error is logged and the previous
    # rows keep serving (``python -m src.cli.sync_llm_pricing --apply`` re-syncs).
    pricing_overrides = get_settings().parsed_llm_pricing_overrides
    if pricing_overrides:
        from db.base import get_db
        from services.llm_pricing_service import sync_llm_pricing_overrides
        from utils.datetime import utcnow

        try:
            async for db in get_db():
                await sync_llm_pricing_overrides(db, pricing_overrides, now=utcnow())
        except Exception as e:  # noqa: BLE001 — startup must not die on a pricing sync
            logger.error("llm_pricing_overrides_sync_failed", error=str(e))

    # #3060: confirm the usage export order. After a restore that left the
    # transaction counter behind the stored order it raises the export epoch
    # (public_mcp_usage_epoch_raised). Bounded, never a reason not to boot (a
    # failure is logged; the writer and the usage page check again).
    from services.public_mcp_usage_epoch import check_usage_epoch_at_startup

    await check_usage_epoch_at_startup()

    # Start background task scheduler — in ONE process of the deployment
    # (#1980). With UVICORN_WORKERS > 1 every worker runs this lifespan; the
    # Postgres advisory-lock leader registers the jobs and starts APScheduler,
    # the other workers stand by and take over when the leader dies. start()
    # only creates the background loop (its first tick tries the lock), so
    # startup never waits on Postgres. The leader object (and through it the
    # loop task) is held strongly on app.state.
    await _start_scheduler_leader(app)

    # MCP session cleanup runs in EVERY worker (#1980): it cleans this
    # process's own session table, which the scheduler leader cannot reach.
    # Strong reference on app.state (the loop holds tasks only weakly).
    from tasks.mcp_tasks import start_local_session_cleanup

    app.state.mcp_session_cleanup_task = start_local_session_cleanup()

    # #2678: public MCP usage events, one bounded queue + writer per process
    # (only when MCP_PUBLIC_TELEMETRY_ENABLED). A public tools/call only
    # enqueues; the writer is held on app.state for a strong reference.
    from services.public_mcp_usage_writer import start_usage_writer

    app.state.public_mcp_usage_writer = start_usage_writer()

    # #3356: counters of accepted OAuth Bearer requests, reported once a
    # minute by a task of this process (only when
    # OAUTH_USAGE_OBSERVATION_ENABLED). Held on app.state for a strong reference.
    from auth.oauth_usage_observation import start_oauth_usage_observation

    app.state.oauth_usage_observer = start_oauth_usage_observation()

    # WHERE axis (#1332): one-shot geo payload backfill for points embedded
    # before the location payload existed. Best-effort, one process at a time
    # under a Postgres advisory lock (#2459) — but hold a strong reference on
    # app.state: the loop keeps tasks only weakly, and an unreferenced
    # fire-and-forget task can be garbage-collected mid-run.
    from tasks.geo_backfill import run_location_payload_backfill

    app.state.geo_backfill_task = asyncio.create_task(run_location_payload_backfill())

    # #1990: reconcile every kagura_memories* collection with the configured
    # dense vector layout (int8 quantization, on-disk originals). Background
    # task so a slow Qdrant delays nothing at boot; one worker at a time
    # under a Postgres advisory lock so N workers send one update, not N.
    from tasks.dense_vector_config import run_dense_vector_config_reconcile

    app.state.dense_vector_config_task = asyncio.create_task(run_dense_vector_config_reconcile())

    # #2729: a payload index added after a collection was created (#2015
    # chunk_of, #2724 event_start / event_end, ...) is otherwise retrofitted
    # only when a context is created or migrated, so every API start adds the
    # missing ones to every collection. Idempotent and fail-soft, once per
    # process, in the background.
    from db.qdrant import ensure_payload_indexes_on_all

    app.state.payload_index_task = asyncio.create_task(ensure_payload_indexes_on_all())

    # #2020 / #2033: one cheap calibration smoke check of the local rerank
    # model — /v1/rerank, or the Ollama path for a self_hosted default — (a
    # relevant vs an irrelevant document) per process, so a mis-formatted
    # reranker shows up in the log (rerank_model_uncalibrated, or the raw
    # scores as rerank_calibration_observed) instead of silently wrecking
    # recall. Background
    # and fail-soft: never on the recall path, never a reason not to boot.
    # Only when ENABLE_RERANKING is on and RERANK_BASE_URL is set or
    # DEFAULT_RERANKER_PROVIDER=self_hosted with DEFAULT_USE_RERANK=true.
    from tasks.rerank_calibration import start_rerank_calibration

    app.state.rerank_calibration_task = start_rerank_calibration(get_settings())

    logger.info("application_started")

    yield

    # Shutdown
    logger.info("application_shutting_down")

    # #3166: the access-event lines of the stdout mirror still being written
    # (a read back each), before the pool goes away; bounded.
    if mirrored_trails:
        from services.audit_mirror import wait_for_pending_lines

        await wait_for_pending_lines(timeout=_AUDIT_MIRROR_DRAIN_TIMEOUT_S)

    # Stop the geo backfill first (#1332 Copilot review): later shutdown
    # steps close the DB/loop out from under a still-running sweep, which
    # would surface as pending-task warnings or spurious errors at exit.
    backfill_task = getattr(app.state, "geo_backfill_task", None)
    if backfill_task is not None and not backfill_task.done():
        backfill_task.cancel()
        try:
            await backfill_task
        except asyncio.CancelledError:
            logger.info("geo_payload_backfill_cancelled_on_shutdown")

    # Stop the dense layout reconcile pass if it is still waiting on the
    # lock or on Qdrant (#1990): it holds a pooled DB session.
    dense_task = getattr(app.state, "dense_vector_config_task", None)
    if dense_task is not None and not dense_task.done():
        dense_task.cancel()
        try:
            await dense_task
        except asyncio.CancelledError:
            logger.info("dense_vector_config_cancelled_on_shutdown")

    payload_index_task = getattr(app.state, "payload_index_task", None)
    if payload_index_task is not None and not payload_index_task.done():
        payload_index_task.cancel()
        try:
            await payload_index_task
        except asyncio.CancelledError:
            pass  # expected: we cancelled it ourselves

    # Stop the rerank calibration check if it is still waiting on a
    # reranker that has not come up (#2020).
    from tasks.rerank_calibration import stop_rerank_calibration

    await stop_rerank_calibration(getattr(app.state, "rerank_calibration_task", None))

    # Flush this worker's public MCP usage events within a bounded budget (#2678).
    from services.public_mcp_usage_writer import stop_usage_writer

    await stop_usage_writer(timeout=5.0)

    # Report this worker's last window of OAuth usage counters (#3356); the
    # report reads the database, closed below.
    from auth.oauth_usage_observation import stop_oauth_usage_observation

    await stop_oauth_usage_observation(timeout=5.0)

    # Wait briefly for this worker's pending sign-in rows (#3164); they use
    # Redis and the database, both closed below.
    from services.sign_in_records import stop_writes

    await stop_writes(timeout=5.0)

    # Wait briefly for the usage rows of the last requests (#3397); they use
    # the database, closed below.
    from api.middleware.request_logger import stop_usage_writes

    await stop_usage_writes(timeout=5.0)

    # Stop this worker's MCP session cleanup loop (#1980).
    cleanup_task = getattr(app.state, "mcp_session_cleanup_task", None)
    if cleanup_task is not None and not cleanup_task.done():
        cleanup_task.cancel()
        try:
            await cleanup_task
        except asyncio.CancelledError:
            pass  # expected: we cancelled it ourselves

    # Cancel this process's manual Sleep runs while the database is still
    # open, so each closes its reports as interrupted (#2856).
    # The wait (MANUAL_SLEEP_SHUTDOWN_WAIT_SECONDS) exceeds the batches' own
    # cleanup deadline (SLEEP_BATCH_CLEANUP_SECONDS).
    from api.routes.admin_sleep import stop_manual_sleep_runs

    await stop_manual_sleep_runs()

    # Stop the leader loop and scheduler, release the leader lock (#1980).
    # Before close_db(): the lock connection belongs to the engine's pool.
    scheduler_leader = getattr(app.state, "scheduler_leader", None)
    if scheduler_leader is not None:
        await scheduler_leader.stop()
    logger.info("scheduler_stopped")

    # After the scheduler (its cron jobs use Redis), before close_db(). A job
    # that touches Redis after this builds a new client lazily (#1995).
    await _close_redis_on_shutdown()

    # After the scheduler and the cancelled background tasks (they query
    # Qdrant), before close_db(). A later caller builds a new client (#2241).
    await _close_qdrant_on_shutdown()

    # Cancel this process's malware scans and give their claims back, while
    # blob storage and the DB are still open (#565).
    from services.file_scan_service import stop_file_scans

    await stop_file_scans(timeout=5.0)

    # Release blob storage (Issue #485)
    from storage.factory import close_blob_storage

    await close_blob_storage()
    logger.info("blob_storage_closed")

    # Close database
    from db.base import close_db

    await close_db()
    logger.info("application_stopped")


# Create FastAPI app
openapi_tags = [
    # Authentication & Users
    {"name": "authentication", "description": "OAuth2 login and session management"},
    {"name": "google-oauth2", "description": "Google OAuth2 login and callback flow"},
    {"name": "github-oauth2", "description": "GitHub OAuth2 login and callback flow"},
    {
        "name": "oidc",
        "description": "Isolated OpenID Connect provider for pre-registered confidential web clients",
    },
    {"name": "users", "description": "User profile and settings"},
    {"name": "account-access", "description": "OIDC workspace membership and effective access"},
    {
        "name": "account-erasure",
        "description": (
            "GDPR Art.17 / APPI 第22条 right-to-erasure self-service flow "
            "(Issue #360). Session-only auth (no API keys)."
        ),
    },
    {
        "name": "account-linking",
        "description": (
            "Sign-in providers: attach, detach and list the external login providers "
            "(Google, GitHub) of the current account — several ways to sign in to ONE "
            "account. Not to be confused with identity-links."
        ),
    },
    {
        "name": "identity-links",
        "description": (
            "Identity links (Issue #1784): count several accounts of one person — each "
            "with its own sign-in — as one owner of their private contexts. Roles and "
            "workspace membership stay per account. Browser session only."
        ),
    },
    {
        "name": "me-oauth",
        "description": "Refresh the current user's OAuth-backed session credentials",
    },
    {
        "name": "me-sign-ins",
        "description": (
            "The signed-in user's own recent sign-ins (Issue #3164): successes, "
            "failed attempts per window, lockouts. Browser session only."
        ),
    },
    {
        "name": "me-terms",
        "description": (
            "Terms-of-service re-acceptance (Issue #1665): the signed-in user "
            "accepts the current TERMS_VERSION. 404s unless the deployment sets it."
        ),
    },
    {
        "name": "workspace-slots",
        "description": (
            "Workspace slots (Issue #2918, experimental): the signed-in owner's workspace "
            "allowance, which owned workspaces are active or suspended, the selection of "
            "workspaces to keep, and the exportable contexts of an owned workspace. "
            "Browser session only; the whole surface 404s unless the deployment sets "
            "WORKSPACE_SLOT_SUSPENSION=enforce."
        ),
    },
    {
        "name": "announcement-emails",
        "description": (
            "Announcement-email consent (Issues #2761, #3264): the signed-in user's "
            "opt-in toggle and the answer to the one-time prompt (session only), and "
            "the public unsubscribe link from announcement emails, which answers the "
            "same for every token."
        ),
    },
    {
        "name": "mcp-notices",
        "description": (
            "Service notices over MCP (Issues #2762, #3324): the signed-in user's opt-in "
            "toggle and the answer to the one-time question (session only). Off by default; offered only while "
            "MCP_NOTICES_ENABLED is on, turning it off always works."
        ),
    },
    {
        "name": "account-password",
        "description": (
            "Set up, change or remove the signed-in account's password (Issue #1678). "
            "Session-only auth (no API keys)."
        ),
    },
    # Workspace
    {"name": "workspace", "description": "Workspace dashboard and stats"},
    {"name": "workspaces", "description": "Workspace CRUD operations"},
    {"name": "workspace-plan", "description": "Workspace plan management (self-service)"},
    {
        "name": "workspace-sync",
        "description": "Workspace-owned synchronization consent and installation controls",
    },
    {"name": "invitations", "description": "Team member invitations"},
    {"name": "member-credentials", "description": "API key and OAuth credential management"},
    {
        "name": "agents",
        "description": (
            "Agent Control Plane preview: workspace Agent Registry, subtractive context "
            "bindings, and composed session bootstrap"
        ),
    },
    {
        "name": "billing-handoff",
        "description": "Create a signed handoff from Memory Cloud to the external billing service",
    },
    # Memory & Search
    {"name": "contexts", "description": "Context management"},
    {"name": "context-search-config", "description": "Per-context search settings"},
    {
        "name": "context-topic-bundles",
        "description": "Topic bundles Sleep built from the caller's memories (experimental)",
    },
    {
        "name": "memory-health",
        "description": "Per-context memory health report for the contexts the caller created",
    },
    {
        "name": "memory",
        "description": "MCP memory operations (remember, recall, forget, explore, reference)",
    },
    {
        "name": "attachments",
        "description": (
            "DEPRECATED (Issue #555): legacy file attachment routes return HTTP 410 Gone. "
            "Use the `files` tag (`/api/v1/files/*`) instead."
        ),
    },
    {
        "name": "files",
        "description": (
            "Platform-managed file storage (Issue #485). Presigned upload to "
            "Cloudflare R2, per-workspace quota."
        ),
    },
    {"name": "graph", "description": "Neural Memory graph operations"},
    {
        "name": "agent-state",
        "description": (
            "Agent Memory Substrate (epic #885): per-context key→value scratch "
            "state lane with optional TTL. Structurally excluded from recall(). "
            "REST companion to the set_state / get_state MCP tools."
        ),
    },
    {
        "name": "measurements",
        "description": (
            "The numeric measurement series of a context: the recorded (metric, unit) "
            "pairs and the raw observations, keyset-paged, and one metric bucketed by "
            "day, week or month. REST companion to the list_measurement_metrics / "
            "list_measurements / recall_series MCP tools."
        ),
    },
    {
        "name": "retrieval-feedback",
        "description": (
            "Agent Memory Substrate (epic #885): append-only retrieval-helpful "
            "signal per (context, memory). Read-adjacent (Viewer+); collected but "
            "not auto-acted-on until the golden eval gate (#344) is green. REST "
            "companion to the feedback MCP tool."
        ),
    },
    # Integrations
    {"name": "api-keys", "description": "MCP API key management"},
    {
        "name": "share-keys",
        "description": "Share-key lifecycle, public recall, and share-session inspection",
    },
    {"name": "oauth2-server", "description": "OAuth2 client management"},
    {"name": "external-keys", "description": "External API keys (OpenAI, Cohere, etc.)"},
    {
        "name": "secrets",
        "description": "Zero-knowledge secret store (age ciphertext; server never decrypts)",
    },
    {"name": "resources", "description": "Resource listing and event-history inspection"},
    {"name": "resource-tokens", "description": "Resource token management"},
    {"name": "resource-management", "description": "Scoped integration management"},
    {"name": "resource-management-grants", "description": "Owner-provisioned management grants"},
    {
        "name": "observation-credentials",
        "description": "Scoped read-only credentials for the observability API",
    },
    {
        "name": "observability",
        "description": "Internal read-only observability API (observation credential only)",
    },
    {"name": "resource-ingest", "description": "External data ingestion API"},
    {"name": "resource-schema", "description": "Resource schema registry"},
    {"name": "resource-indexer", "description": "Resource indexer runtime state"},
    {
        "name": "workspace-connectors",
        "description": "ai-worker chat-ingest connector provisioning",
    },
    {
        "name": "connectors",
        "description": "External connector installation and callback flows (currently Slack)",
    },
    {
        "name": "workers",
        "description": "Authenticated connector-worker runtime configuration and deployment discovery",
    },
    {
        "name": "analyses",
        "description": (
            "Memory Analysis runs. REST companion to the "
            "5 MCP tools (analyze_context / get_analysis / list_analyses "
            "/ get_active_analysis / get_cluster). Behind a 4-stage gate: "
            "workspace owner + Pro tier + per-day quota + workspace allowlist."
        ),
    },
    {
        "name": "referrals",
        "description": (
            "Referral program (Issue #1470): the caller's own referral code and "
            "standing, plus code redemption. Session auth only, and the whole "
            "surface 404s unless the deployment sets ENABLE_REFERRALS."
        ),
    },
    {
        "name": "beta-invites",
        "description": (
            "Closed-beta invite links (Issue #1581): a signed-in user mints a "
            "one-time link that lets one new person through the signup gate. "
            "Session auth only except the public preview, and the whole surface "
            "404s unless the deployment sets ENABLE_BETA_INVITES."
        ),
    },
    # Public API
    {"name": "public-search", "description": "Public REST API for search"},
    {"name": "mcp-api", "description": "MCP server tools listing and status"},
    # Admin
    {"name": "admin", "description": "Admin: user management and system stats"},
    {"name": "admin-plans", "description": "Admin: plan tier and quota management"},
    {
        "name": "audit-export",
        "description": (
            "Export of the audit trails as JSON lines (Issue #3166): system admins "
            "and the audit reader token (AUDIT_READER_TOKEN), which no other route "
            "accepts"
        ),
    },
    {
        "name": "admin-oauth-registration-clients",
        "description": (
            "Admin: OAuth clients allowed to register dynamically beside the built-in "
            "ones (Issue #3298)"
        ),
    },
    {
        "name": "admin-operations",
        "description": (
            "Admin: scheduled job runs, work queue backlogs and platform LLM lane "
            "health (aggregates only, Issue #2768)"
        ),
    },
    {
        "name": "admin-mcp-notices",
        "description": (
            "Admin: write, list and withdraw service notices delivered once per "
            "opted-in user in the MCP bootstrap reply (Issue #2762)"
        ),
    },
    {
        "name": "admin-worker-apps",
        "description": "Admin: worker app identity and signing-secret lifecycle",
    },
    {
        "name": "admin-memory-health",
        "description": (
            "Admin: deprecated alias of GET /api/v1/memory-health, removed in a later release"
        ),
    },
    {"name": "admin-neural", "description": "Admin: trigger Neural Memory recalibration"},
    {
        "name": "admin-referrals",
        "description": "Admin: referral grant ledger and per-grant revocation",
    },
    {
        "name": "admin-signup-gate",
        "description": "Admin: signup-gate configuration and allowlist management",
    },
    {
        "name": "admin-sleep",
        "description": "Admin: manually run Sleep Maintenance and undo individual merges",
    },
    {"name": "neural-config", "description": "Admin: neural memory configuration"},
    {
        "name": "sleep-reports",
        "description": "Admin: Sleep Maintenance execution reports and audit log",
    },
    {
        "name": "bm25-drift",
        "description": (
            "Admin: BM25 IDF drift observability (Issue #343). "
            "Cron is disabled by default and scheduled for production "
            "enablement in v0.14.0 alongside Privacy Policy (#359) and "
            "right-to-erasure (#360)."
        ),
    },
    {"name": "system-admins", "description": "Admin: system administrator management"},
    {
        "name": "internal-billing",
        "description": "Internal service-authenticated plan and downgrade-eligibility endpoints",
    },
    # System
    {"name": "config", "description": "Environment configuration management (admin)"},
    {"name": "system", "description": "System health and info"},
    {"name": "well-known", "description": "OAuth2 discovery endpoints"},
]

app = FastAPI(
    title="Kagura Memory Cloud",
    description="Universal AI Memory Platform - Remote MCP Server + Web Management",
    version=APP_VERSION,
    docs_url="/docs",
    redoc_url="/redoc",
    openapi_tags=openapi_tags,
    lifespan=lifespan,
)

# Get settings
settings = get_settings()

# Request limits per account (Issue #251). Added first, so it is the innermost
# middleware: the session is resolved before it runs, and its answers pass
# through the CORS middleware.
from api.middleware.rate_limit import RateLimitMiddleware  # noqa: E402

app.add_middleware(RateLimitMiddleware)
logger.info("rate_limit_middleware_registered")

# CORS middleware. The arguments are the policy of the default host profile; an
# additional one allows its own origins (#3426).
from api.middleware.profile_cors import EXPOSED_HEADERS, ProfileCORSMiddleware  # noqa: E402

app.add_middleware(
    ProfileCORSMiddleware,
    allow_origins=settings.cors_origins_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=EXPOSED_HEADERS,
)

# Session middleware (Issue #13, #31)
# Note: SessionManager is initialized in lifespan() and assigned to global
_session_middleware_manager = None


# Wrapper middleware to use global SessionManager
from auth.host_profile import request_profile_id  # noqa: E402
from auth.profile_route_scope import is_profile_read  # noqa: E402
from auth.profile_routes import route_served  # noqa: E402
from services.workspace_side import additional_profile, request_side  # noqa: E402


def _unlisted_route(request: Request, host_profile: str) -> JSONResponse:
    """The answer of an unknown path, for a route the host profile does not serve (#3425).

    Returned, not raised: an exception of a middleware reaches no exception handler.
    """
    logger.info(
        "host_profile_route_closed",
        profile=host_profile,
        method=request.method,
        path=redact_invite_tokens(request.scope["path"]),
    )
    unknown = SurfaceSwitchedOffError()
    return JSONResponse(
        status_code=unknown.status_code,
        content={
            "error": unknown.error_code,
            "message": unknown.message,
            "details": unknown.details,
        },
    )


class SessionMiddlewareWrapper(BaseHTTPMiddleware):
    """Wrapper to inject SessionManager after lifespan initialization."""

    async def dispatch(self, request: Request, call_next):
        host_profile = request_profile_id(request)
        # #3423: the workspaces the request reaches, for everything it runs.
        with request_side(host_profile):
            # #3425: before the session store, a credential or the body is read.
            if not route_served(host_profile, request.scope):
                return _unlisted_route(request, host_profile)
            if _session_middleware_manager:
                from api.middleware.session import SessionMiddleware

                middleware = SessionMiddleware(app, _session_middleware_manager)
                response = await middleware.dispatch(request, call_next)
            else:
                # Before initialization, skip session check
                response = await call_next(request)
            if is_profile_read(host_profile, request.method, request.scope["path"]):
                # The data of the person the cookie names, and refusals of it.
                response.headers.setdefault("Cache-Control", "no-store")
            return response


app.add_middleware(SessionMiddlewareWrapper)

# Request Logging Middleware (Issue #48, #50)
# Added after Session (so it runs outside it) but BEFORE CorrelationMiddleware,
# so the correlation context is already set when request/response logging runs.
# It is no longer the outermost layer — CorrelationMiddleware (added last) is.
# Execution order (outermost→inner): Correlation → RequestLogger → Session → CORS → RateLimit → Route handler
from api.middleware.request_logger import RequestLoggingMiddleware  # noqa: E402

app.add_middleware(RequestLoggingMiddleware)
logger.info("request_logging_middleware_registered")

# Correlation Middleware (RFC-0002 P0-4, Issue #1277)
# Parses W3C traceparent + baggage into the per-request correlation contextvar
# for audit/usage stamping. Added last so it runs outermost (the correlation
# context is available to every inner layer, including the request logger).
from api.middleware.correlation import CorrelationMiddleware  # noqa: E402

app.add_middleware(CorrelationMiddleware)
logger.info("correlation_middleware_registered")

# Host guard of verified custom domains (#2809). Added LAST so that it wraps
# every middleware above: a request under a Host that is neither the
# application's nor an internal caller's reaches only the public MCP transport
# (on /mcp) or a 404, never the session, rate-limit, logging, correlation or
# CORS layers. While MCP_PUBLIC_DOMAINS_ENABLED is off it applies no Host rule.
# Execution order (outermost→inner): HostGuard → Correlation → RequestLogger
# → Session → CORS → RateLimit → Route handler. Keep this the last add_middleware.
from api.middleware.public_mcp_domain_host import PublicMcpDomainHostGuard  # noqa: E402

app.add_middleware(PublicMcpDomainHostGuard)
logger.info("public_mcp_domain_host_guard_registered")

# Gate of listed, not enabled hosts (#3355). Registered only while
# HOST_PROFILES lists a host, and then after the guard above, so that it wraps
# every middleware: a request for such a host gets a constant 404 before the
# custom-domain guard, the session or a route can treat it as the default
# host. With HOST_PROFILES empty nothing is added and the guard stays the
# outermost middleware. Keep this after the last add_middleware.
from api.middleware.host_profile_gate import register_host_profile_gate  # noqa: E402

if register_host_profile_gate(app, settings):
    logger.info("host_profile_gate_registered")


# ============================================================================
# Exception Handlers
# ============================================================================


@app.exception_handler(MemoryCloudException)
async def memory_cloud_exception_handler(
    request: Request, exc: MemoryCloudException
) -> JSONResponse:
    """Handle MemoryCloudException."""
    if not exc.logged:
        log = {"warning": logger.warning, "info": logger.info}.get(exc.log_level, logger.error)
        log(
            "exception_occurred",
            error=exc.error_code,
            message=exc.message,
            status_code=exc.status_code,
            path=request.url.path,
        )

    # CWE-639 defense in depth: deny-class exceptions carry log-only
    # ``reason`` on a private attribute and must never leak forensics
    # through ``details``. Strip uniformly so future ``**details`` drift
    # on either type cannot reopen the workspace-enumeration vector.
    details = {} if isinstance(exc, (AuthorizationError, AdminProtectionError)) else exc.details

    content = {
        "error": exc.error_code,
        "message": exc.message,
        "details": details,
    }
    # #1693: the files dedup 409 carries the existing file as a top-level key,
    # where the released SDKs read it. Only set for a same-context (#1136),
    # uploaded duplicate; every other exception keeps the three-key body.
    if isinstance(exc, DuplicateFileError) and exc.existing_file is not None:
        content["existing_file"] = exc.existing_file

    # #2679: a typed exception may carry response headers (``Retry-After``).
    return JSONResponse(
        status_code=exc.status_code,
        content=content,
        headers=getattr(exc, "response_headers", None),
    )


@app.exception_handler(RequestValidationError)
async def request_validation_exception_handler(
    request: Request, exc: RequestValidationError
) -> JSONResponse:
    """Map FastAPI's default 422 onto the canonical ``{error, message, details}``
    envelope (#992 Phase 1).

    Without this handler, request-body validation failures emit FastAPI's
    default ``{"detail": [ ... ]}`` array, which (a) diverges from the
    canonical shape that ``ValidationError`` (``VAL-001``) already produces
    via ``memory_cloud_exception_handler``, and (b) **echoes the rejected
    ``input``** (plus ``ctx``/``url``) — a payload-reflection / info-disclosure
    risk on a surface that freezes at 1.0. We project each error to a trimmed
    ``{loc, msg, type}`` and drop ``input``/``ctx``/``url`` entirely so a
    mistyped password, token, or PII field is never reflected back.
    """
    errors = [
        {
            "loc": list(err.get("loc", [])),
            "msg": err.get("msg", ""),
            "type": err.get("type", ""),
        }
        for err in exc.errors()
    ]
    logger.warning(
        "request_validation_error",
        path=request.url.path,
        error_count=len(errors),
    )
    return JSONResponse(
        status_code=422,
        content={
            "error": "VAL-001",
            "message": "Request validation failed",
            "details": {"errors": errors},
        },
    )


@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
    """Reshape FastAPI/Starlette's default ``{"detail": ...}`` into the canonical
    ``{error, message, details}`` envelope (#992 Phase 2 stopgap).

    The ~330 route-level ``raise HTTPException`` sites not yet assigned a
    semantic ``NAMESPACE-NNN`` code still emit FastAPI's default shape. This
    handler freezes the error *shape* across all of them in one place so the
    1.0 contract exposes a single envelope; per-site semantic-code assignment
    is a post-1.0 improvement. ``error`` carries the reserved ``HTTP-<status>``
    placeholder namespace (distinct from the semantic ``AUTH-``/``ADMIN-``/
    ``VAL-``/``REQ-`` codes), and ``exc.headers`` is passed through so RFC 6750
    ``WWW-Authenticate`` challenges (Bearer / insufficient_scope) survive.

    A string ``detail`` becomes ``message`` with empty ``details``; a structured
    (dict/list) ``detail`` is preserved verbatim under ``details.detail`` (the
    only such sites are the external-keys conflict payloads) with a generic
    ``message``. Shape-only: it does NOT apply the CWE-639 deny-class ``details``
    strip that ``memory_cloud_exception_handler`` does. The remaining raw 403
    detail strings were audited for forensic leakage in the #992 review; the one
    cross-workspace existence-oracle smell is tracked in #1011.

    On the reads of an additional host profile a 500 a route raised from a
    database error is answered as that error, 503 ``DB-002``.
    """
    if exc.status_code == 500 and (unavailable := await _unreadable_store(request, exc.__cause__)):
        return unavailable
    detail = exc.detail
    if isinstance(detail, str):
        message = detail
        details: dict = {}
    else:
        # Structured (dict/list) detail — e.g. the external-keys reranker /
        # embeddings conflict payloads (external_keys.py). Preserve it under
        # ``details.detail`` so consumers that branch on the structured object
        # keep working; ``message`` stays generic since there is no single
        # human string.
        message = "Request failed"
        details = {"detail": detail}
    logger.warning(
        "http_exception",
        status_code=exc.status_code,
        path=request.url.path,
    )
    return JSONResponse(
        status_code=exc.status_code,
        content={
            "error": f"HTTP-{exc.status_code}",
            "message": message,
            "details": details,
        },
        headers=getattr(exc, "headers", None),
    )


DatabaseUnavailableReason = Literal[
    "pool_exhausted", "connection_refused", "deadlock", "database_error"
]


def _database_unavailable_response(
    request: Request, exc: Exception, reason: DatabaseUnavailableReason
) -> JSONResponse:
    """Shared 503 response for any DB-backend failure (#193).

    Reuses the ``DatabaseConnectionError`` exception class so that the
    status code, error code, and message stay in one place and match the
    shape emitted by ``memory_cloud_exception_handler`` for any code path
    that raises it directly.

    Args:
        request: The failing request.
        exc: The exception that reached the handler.
        reason: Cause reported as ``details.reason`` and in the log (#1980),
            so pool exhaustion is told apart from the database being down
            without changing the frozen ``DB-002`` code, status or message.

    Returns:
        503 ``DB-002`` response with ``Retry-After: 5``.
    """
    wrapped = DatabaseConnectionError()
    logger.error(
        "database_error",
        error_code=wrapped.error_code,
        error_type=type(exc).__name__,
        reason=reason,
        path=request.url.path,
        exc_info=True,
    )
    return JSONResponse(
        status_code=wrapped.status_code,
        content={
            "error": wrapped.error_code,
            "message": wrapped.message,
            "details": {**wrapped.details, "reason": reason},
        },
        headers={"Retry-After": "5"},
    )


@app.exception_handler(SQLAlchemyError)
async def sqlalchemy_exception_handler(request: Request, exc: SQLAlchemyError) -> JSONResponse:
    """Handle SQLAlchemy failures as 503 ``DB-002`` (#193).

    A ``QueuePool`` checkout timeout (``sqlalchemy.exc.TimeoutError``) is
    reported as ``pool_exhausted``, a deadlock victim (SQLSTATE ``40P01``,
    #1985) as ``deadlock``; anything else as ``database_error``.
    """
    reason: DatabaseUnavailableReason
    if isinstance(exc, PoolTimeoutError):
        reason = "pool_exhausted"
    elif is_deadlock(exc):
        reason = "deadlock"
    else:
        reason = "database_error"
    return _database_unavailable_response(request, exc, reason)


async def connection_error_handler(request: Request, exc: ConnectionError) -> JSONResponse:
    """Handle raw network errors from the DB driver (#193).

    When the async engine cannot even open a connection, asyncpg raises a
    bare ``ConnectionRefusedError`` (``OSError`` subclass) that SQLAlchemy
    does not wrap, so the ``SQLAlchemyError`` handler above never sees it.
    Before this handler, public routes like ``GET /public/{context_id}/info``
    and ``GET /invitations/{token}`` — which run before any auth dependency
    — would bubble a bare "Internal Server Error" 500 whenever the DB was
    briefly unreachable.

    Registered on the specific subclasses (``ConnectionRefusedError``,
    ``ConnectionResetError``, ``ConnectionAbortedError``, ``BrokenPipeError``)
    rather than the base ``ConnectionError`` so we do NOT catch the plain
    ``ConnectionError("Failed to connect to Redis: ...")`` raised from
    ``auth/session.py``, which is a Redis-specific failure that should not
    be reported as a database outage.
    """
    return _database_unavailable_response(request, exc, "connection_refused")


# Register on specific OSError subclasses raised by asyncpg / low-level
# socket code, NOT on the base ConnectionError. See docstring above.
_DB_NETWORK_ERRORS = (
    ConnectionRefusedError,
    ConnectionResetError,
    ConnectionAbortedError,
    BrokenPipeError,
)
for _exc_cls in _DB_NETWORK_ERRORS:
    app.add_exception_handler(_exc_cls, connection_error_handler)


async def _unreadable_store(request: Request, cause: BaseException | None) -> JSONResponse | None:
    """The 503 for a read of an additional host profile that a database error ended.

    Some of these routes turn every error into a 500. There the person is told
    to try again. None for another cause, another route and the default host.
    """
    profile = additional_profile()
    if profile is None or not is_profile_read(profile, request.method, request.scope["path"]):
        return None
    if isinstance(cause, SQLAlchemyError):
        return await sqlalchemy_exception_handler(request, cause)
    if isinstance(cause, _DB_NETWORK_ERRORS):
        return await connection_error_handler(request, cause)
    return None


# ============================================================================
# Routes
# ============================================================================

from api.routes import (  # noqa: E402
    access_events,  # Issue #3165: a workspace's memory access events
    admin,
    admin_access_events,  # Issue #3165: system-admin read of the access events
    admin_audit_logs,  # Issue #2835: admin read of the audit log
    admin_environment,  # Issue #2837: admin read of the effective environment settings
    admin_erasure_requests,  # Issue #2834: admin reads of erasure requests
    admin_mcp_notices,  # Issue #2762: service notices over MCP (create/list/withdraw)
    admin_memory_health,  # Issue #2764: deprecated alias of memory_health
    admin_neural,  # Issue #406: Manual kNN calibration recalibrate trigger
    admin_oauth_registration_clients,  # Issue #3298: dynamic registration allowlist
    admin_operations,  # Issue #2768: operations status (jobs, backlogs, LLM lanes)
    admin_plans,
    admin_referrals,  # Issue #1470: referral ledger + per-grant revoke
    admin_signup_gate,  # Issue #358: admin-configurable signup gate
    admin_sleep,  # Issue #247: Manual Sleep Maintenance trigger
    admin_user_activity,  # Issue #3301: activity per user and per day
    agent_state,  # Issue #906: REST surface for the agent session-state lane
    agents,  # Issue #1274: Agent Registry CRUD (RFC-0002 P0-1)
    analyses,  # Issue #496: Memory Analysis API endpoints
    announcement_emails,  # Issue #2761: announcement-email consent + unsubscribe link
    api_keys,
    attachments,  # Issue #330 → deprecated by #555 (returns HTTP 410 Gone)
    audit_export,  # Issue #3166: export of the audit trails (admins, audit reader token)
    auth,
    beta_invites,  # Issue #1581: closed-beta invite links
    billing_handoff,  # Issue #1093: owner-only billing handoff token (/api/v1/billing/handoff)
    bm25_drift,  # Issue #343: BM25 IDF drift admin (preview, cron disabled by default)
    config,
    connectors_slack,  # Spec 2026-06-02: Slack connector OAuth install/callback
    context_lane,  # Issue #3245: the lane picker's decisions and their revert
    context_search_config,
    context_store_turns,  # Issue #3091: the store_turns setting of a context
    context_topic_bundles,  # Issue #3245: the topic bundles Sleep built (experimental)
    contexts,
    cost_aggregation,  # Issue #472: cost aggregation API (admin + workspace-scoped)
    daily_limit_resets,  # #3260: daily creation limit resets
    email_signup,  # Issue #1734: email + password sign-up (ENABLE_EMAIL_SIGNUP)
    external_keys,
    feedback,  # Issue #888: retrieval feedback signal
    files,  # Issue #485: platform-managed R2 file storage
    graph,
    internal_billing,  # Issue #954: billing-service entitlement push (/internal)
    internal_integrations,  # #2798: finite paid-integration rights (/internal)
    internal_public_mcp_domains,  # #2809: TLS permission call for custom domains (/internal)
    internal_sync_installations,  # #2802: recorded-consent paid activation
    invitations,
    management_grants,
    mcp,
    mcp_notices,  # Issue #2762: the per-user opt-in for service notices over MCP
    me_account,  # Issue #360: GDPR right-to-erasure self-service endpoints
    me_oauth,  # Issue #515: manual IdP refresh endpoint
    me_oauth_grants,  # Issue #2129: authorized OAuth apps and their default context
    me_sign_ins,  # Issue #3164: the caller's own recent sign-ins
    me_terms,  # Issue #1665: terms-of-service re-acceptance
    me_workspace_slots,  # Issue #2918: the owner's workspace slots (experimental)
    me_workspaces,  # #2793: identity-only membership and effective access inspection
    measurements,  # Issue #3344: recorded metrics and raw observations of a context
    member_credentials,
    memory,
    memory_health,  # Issue #1211 / #2764: per-context memory-health report
    mfa_settings,
    neural_config,
    oauth,
    observability,  # Issue #2679: internal read-only observability API
    observation_credentials,  # Issue #2679: read-only observability credentials
    oidc,  # #2781: identity provider with independent clients and grants
    operation_history,
    passkeys,
    password,  # Issue #1678: self-service password endpoints
    profile_oauth_connections,  # #3414: connections of a host profile; registered as profile_start
    profile_start,  # #3401: start of a host profile; registered only while HOST_PROFILES lists an entry
    provider_link_confirm,  # Issue #2786: connect a provider after an email confirmation
    public_mcp_domains,  # #2809: verified custom domains of a public MCP endpoint
    public_mcp_endpoints,  # Issue #2675: publish a resource as a public MCP endpoint
    public_mcp_usage,  # Issue #2678: public MCP usage health
    public_search,  # Issue #238: Public Search API
    referrals,  # Issue #1470: user-facing referral code + redeem
    resource_indexer,  # Issue #326: Indexer status visibility API
    resource_ingest,  # Issue #238: Resource Ingest API
    resource_management,
    resource_schema,  # Issue #238: Schema Management API
    resource_tokens,  # Issue #242: Resource Token Management API
    resources,  # Issue #47: Workspace resource list
    secrets,  # Issue #1128: zero-knowledge secret store
    share_keys,  # Issue #1027: context-scoped read-only TTL share key
    sleep_reports,  # Issue #179: Sleep Report admin UI
    sync_activity,  # #2810: current-member metadata and trusted request provenance
    sync_feeds,  # #2807: staged atomic feed synchronization
    sync_installations,  # #2802: workspace-owned synchronization controls
    sync_management,  # #2808: durable feed/manual ownership transitions
    sync_records,  # #2807: explicitly scoped human projection
    sync_worker,  # #2806: installation-bound service credentials
    system,
    system_admins,
    users,
    well_known,
    worker_apps,  # Issue #1315: worker app identity lifecycle
    workers,  # Spec 2026-06-02: ai-worker config endpoint
    workspace,
    workspace_connectors,  # Issue #851: ai-worker connector setup
    workspace_plan,
    workspaces,
)

# Auth routes (Phase 1 - OAuth2 user login)
app.include_router(auth.router, prefix="/api/v1")

# User profile routes (Issue #175 - Timezone settings)
app.include_router(users.router, prefix="/api/v1")

# Account erasure self-service routes (Issue #360 - GDPR Art.17 / APPI compliance)
app.include_router(me_account.router, prefix="/api/v1")
app.include_router(me_workspaces.router, prefix="/api/v1")
app.include_router(sync_installations.router, prefix="/api/v1")
app.include_router(sync_worker.router, prefix="/api/v1")
app.include_router(sync_feeds.router, prefix="/api/v1")
app.include_router(sync_management.router, prefix="/api/v1")
app.include_router(sync_activity.router, prefix="/api/v1")
app.include_router(sync_records.router, prefix="/api/v1")

# Manual OAuth refresh endpoint (Issue #515 - manual IdP re-sync)
app.include_router(me_oauth.router, prefix="/api/v1")

# Authorized OAuth apps and their MCP default context (Issue #2129)
app.include_router(me_oauth_grants.router, prefix="/api/v1")
# The caller's connections on an additional host profile (#3414). Registered
# only while HOST_PROFILES lists an entry; 404 on the default host profile.
profile_oauth_connections.register_profile_oauth_connection_routes(app, settings)

# The caller's own recent sign-ins (Issue #3164)
app.include_router(me_sign_ins.router, prefix="/api/v1")

# Terms-of-service re-acceptance (Issue #1665)
app.include_router(me_terms.router, prefix="/api/v1")

# The owner's workspace allowance and slot selection (Issue #2918, experimental;
# 404 unless WORKSPACE_SLOT_SUSPENSION=enforce)
app.include_router(me_workspace_slots.router, prefix="/api/v1")

# Announcement-email consent: settings toggle + unsubscribe link (Issue #2761)
app.include_router(announcement_emails.me_router, prefix="/api/v1")
app.include_router(announcement_emails.public_router, prefix="/api/v1")
# Service notices over MCP: the per-user opt-in (Issue #2762, session only)
app.include_router(mcp_notices.router, prefix="/api/v1")

# Email + password sign-in: reset / set up / change / remove (Issue #1678)
app.include_router(passkeys.router, prefix="/api/v1")
app.include_router(mfa_settings.router, prefix="/api/v1")
app.include_router(password.router, prefix="/api/v1")
app.include_router(password.me_router, prefix="/api/v1")
# Email + password sign-up (Issue #1734); 404 unless ENABLE_EMAIL_SIGNUP
app.include_router(email_signup.router, prefix="/api/v1")
# Provider link confirmed by email (Issue #2786); 404 when
# ENABLE_PROVIDER_LINK_CONFIRMATION=false
app.include_router(provider_link_confirm.router, prefix="/api/v1")
# Start of a host profile by its account (#3401). Registered only while
# HOST_PROFILES lists an entry; 404 on the default host profile.
profile_start.register_profile_start_routes(app, settings)

# OAuth2 Server routes (Issue #33 - OAuth2 client management)
app.include_router(oauth.router, prefix="/api/v1")
app.include_router(oidc.router, prefix="/oidc")

# API Keys routes (Issue #34 - API Keys management)
app.include_router(api_keys.router, prefix="/api/v1")

# Issue #1027: context-scoped, read-only, TTL-bounded share keys.
#   - share_keys.router (/config/share-keys): session-auth mint/list/revoke
#   - share_keys.recall_router (/share): the ONLY share-key-authenticated
#     surface (read-only recall confined to the bound context).
app.include_router(share_keys.router, prefix="/api/v1")
app.include_router(share_keys.recall_router, prefix="/api/v1")

# Issue #1128: zero-knowledge secret store (owner/admin management + member fetch).
app.include_router(secrets.router, prefix="/api/v1")

# Issue #1274 (RFC-0002 P0-1): Agent Registry — owner/admin-gated CRUD over
# the workspace-scoped agents table (kill switch + enforcement ramp).
app.include_router(agents.router, prefix="/api/v1")

# Issue #3301: before admin.router, whose /admin/users/{user_id} would match /admin/users/activity
app.include_router(admin_user_activity.router, prefix="/api/v1")

# Admin routes (Issue #43 - User management and system-wide stats)
app.include_router(admin.router, prefix="/api/v1")

# Admin Plans routes (Issue #149 - Plan tier management)
app.include_router(admin_plans.router, prefix="/api/v1")

# System Admins routes (Issue #166 - System Admin vs Workspace Admin RBAC)
app.include_router(system_admins.router)

# Workspace routes (Issue #115 - Workspace-level stats)
app.include_router(workspace.router, prefix="/api/v1")

# Workspaces CRUD routes (Issue #115 Phase B - Multi-tenancy)
app.include_router(workspaces.router, prefix="/api/v1/workspaces")

# Workspace Invitation routes (Issue #165 - Team Collaboration)
app.include_router(invitations.router, prefix="/api/v1")

# Workspace Plan routes (Issue #164 - User Management拡張)
app.include_router(workspace_plan.router, prefix="/api/v1")
# #3260: daily creation limit resets
app.include_router(daily_limit_resets.router, prefix="/api/v1")

# Member Credentials routes (Migration 034 - Zero-knowledge credential management)
app.include_router(member_credentials.router)

# Neural Config routes (Issue #107 - Neural Memory configuration)
app.include_router(neural_config.router, prefix="/api/v1")

# Sleep Reports admin routes (Issue #179 - Sleep Report admin UI)
app.include_router(sleep_reports.router, prefix="/api/v1")

# Cost Aggregation routes (Issue #472 - admin cross-workspace + workspace-scoped)
app.include_router(cost_aggregation.router, prefix="/api/v1")

# Memory Analysis API (Issue #496 - 4-stage gate + 6 endpoints)
app.include_router(analyses.router, prefix="/api/v1")

# Admin Sleep trigger (Issue #247 - Manual Sleep Maintenance trigger)
app.include_router(admin_sleep.router, prefix="/api/v1")
# The same run and merge undo for a target user (Issue #2838)
app.include_router(admin_sleep.target_router, prefix="/api/v1")

# Consolidated memory-health report (Issue #1211); session users since #2764,
# the admin path is a deprecated alias for one release.
app.include_router(memory_health.router, prefix="/api/v1")
app.include_router(admin_memory_health.router, prefix="/api/v1")

# Operations status: scheduled jobs, work queue backlogs, LLM lanes (Issue #2768)
app.include_router(admin_operations.router, prefix="/api/v1")

# Service notices over MCP: create / list / withdraw (Issue #2762)
app.include_router(admin_mcp_notices.router, prefix="/api/v1")

# Dynamic client registration allowlist: operator-managed entries (Issue #3298)
app.include_router(admin_oauth_registration_clients.router, prefix="/api/v1")

# Admin Neural calibrate trigger (Issue #406 Phase B - Manual kNN recalibration)
app.include_router(admin_neural.router, prefix="/api/v1")

# Admin signup gate (Issue #358: admin-configurable signup gate)
app.include_router(admin_signup_gate.router, prefix="/api/v1")

# Closed-beta invite links (Issue #1581). Every route 404s unless
# settings.enable_beta_invites; redeemed invitees show up on the admin signup
# gate above as source='beta_invite' allowlist rows.
app.include_router(beta_invites.router, prefix="/api/v1")

# Referral program (Issue #1470). The user-facing routes 404 unless
# settings.enable_referrals; the admin ledger/revoke stays reachable regardless
# so an operator can unwind grants after flipping the kill switch off.
app.include_router(referrals.router, prefix="/api/v1")
app.include_router(admin_referrals.router, prefix="/api/v1")

# Admin reads of erasure requests: a filtered page and one by id (Issue #2834)
app.include_router(admin_erasure_requests.router, prefix="/api/v1")

# Admin read of the audit log: admin actions and sign-up decisions (Issue #2835)
app.include_router(admin_audit_logs.router, prefix="/api/v1")

# Export of the audit trails as JSON lines: system admins and the audit reader
# token (Issue #3166)
app.include_router(audit_export.router, prefix="/api/v1")

# Admin read of the effective environment settings (Issue #2837)
app.include_router(admin_environment.router, prefix="/api/v1")

# BM25 IDF Drift admin (Issue #343 - cron disabled by default until v0.14.0)
app.include_router(bm25_drift.router, prefix="/api/v1")

# File storage routes (Issue #485 - platform-managed R2)
app.include_router(files.router, prefix="/api/v1")

# External API Keys routes (Issue #45 - External keys management)
app.include_router(external_keys.router, prefix="/api/v1")

# Config routes (Issue #45 - Configuration management)
app.include_router(config.router, prefix="/api/v1")

# Contexts routes (Issue #82 → #160 - Context-based multi-collection, renamed from projects)
app.include_router(contexts.router, prefix="/api/v1")

# Context Search Config routes (Issue #130 → #160 - Context-scoped search settings, renamed from project)
app.include_router(context_search_config.router)

# Issue #3245: the topic bundles Sleep built (/api/v1/contexts/{id}/topic-bundles)
app.include_router(context_topic_bundles.router)

# Issue #3091: the store_turns setting of a context (/api/v1/contexts/{id}/store-turns)
app.include_router(context_store_turns.router)

# Issue #3245: Sleep's lane picker decisions (/api/v1/contexts/{id}/lane-decisions)
app.include_router(context_lane.router)

# Agent session-state lane REST routes (Issue #906, follow-up to #889 — router carries its own prefix)
app.include_router(agent_state.router)

# Issue #3344: measurement lists (/api/v1/contexts/{id}/measurements)
app.include_router(measurements.router)

# Retrieval feedback signal route (Issue #888 — router carries its own /api/v1/contexts prefix)
app.include_router(feedback.router)

# MCP API routes (Issue #45 - MCP tools list and status)
app.include_router(mcp.router, prefix="/api/v1")

# Memory routes (Phase 2.2)
app.include_router(memory.router, prefix="/api/v1/memory")

# Attachments routes — DEPRECATED (Issue #330 → #555); routes return HTTP 410 Gone
app.include_router(attachments.router, prefix="/api/v1")

# Resource Ingest routes (Issue #238 - Public Context incremental indexing)
app.include_router(resource_ingest.router, prefix="/api/v1")

# Resource Schema routes (Issue #238 - Schema Registry)
app.include_router(resource_schema.router, prefix="/api/v1")

# Resource Indexer Status routes (Issue #326 - per-resource observability)
app.include_router(resource_indexer.router, prefix="/api/v1")

# Resource list route (Issue #47 - Web UI resource list)
app.include_router(resources.router, prefix="/api/v1")

# Public MCP endpoint publication (Issue #2675 - owner-only, metadata)
app.include_router(public_mcp_endpoints.router, prefix="/api/v1")

# Verified custom domains of a public MCP endpoint (#2809 - owner-only, 404 while off)
app.include_router(public_mcp_domains.router, prefix="/api/v1")

# Public MCP usage event health (Issue #2678 - owner-only)
app.include_router(public_mcp_usage.router, prefix="/api/v1")

# Resource Token routes (Issue #242 - Resource Token Management)
app.include_router(resource_tokens.router, prefix="/api/v1")

# Observation credentials (Issue #2679 - owner issues read-only credentials
# for the observability API; always mounted, works while the API is off)
app.include_router(observation_credentials.router, prefix="/api/v1")
app.include_router(management_grants.router, prefix="/api/v1")
app.include_router(resource_management.router, prefix="/api/v1")
# Observability API (Issue #2679 - read with a scoped observation credential
# only; every route answers 404 unless OBSERVABILITY_API_ENABLED)
app.include_router(observability.router, prefix="/api/v1")

# Workspace connector setup route (Issue #851 - ai-worker connector provisioning)
app.include_router(workspace_connectors.router, prefix="/api/v1")
app.include_router(operation_history.router, prefix="/api/v1")
# Issue #3165: memory access events, scoped by workspace / for the system admin
app.include_router(access_events.router, prefix="/api/v1")
app.include_router(admin_access_events.router, prefix="/api/v1")
app.include_router(workers.router, prefix="/api/v1")
app.include_router(worker_apps.router, prefix="/api/v1")
# Issue #954: internal billing entitlement push. Mounted WITHOUT /api/v1 — it
# lives under /internal so it stays off the public API surface (#622) and is
# blocked at the edge (Caddyfile.tpl `handle /internal*` -> 404, enforced every
# deploy by deploy.sh `verify_internal_blocked`); reachable only over the
# internal Docker network, with BILLING_SERVICE_TOKEN as the in-app control.
app.include_router(internal_billing.router)
app.include_router(internal_integrations.router)
app.include_router(internal_sync_installations.router)
# #2809: a proxy's certificate permission call for verified custom domains. No
# credential and no dependency; reachable under application or internal Hosts
# only (the Host guard answers 404 for /internal under any other Host).
app.include_router(internal_public_mcp_domains.router)
# Issue #1093: owner-only billing handoff token. Public surface (/api/v1/billing),
# session-auth + owner-only, Stripe-agnostic — always mounted (unlike the
# BILLING_ENABLED-gated Stripe plugin); fail-closed (503) when the signing key is unset.
app.include_router(billing_handoff.router, prefix="/api/v1")
app.include_router(connectors_slack.router, prefix="/api/v1")

# Public Search routes (Issue #238 - Public REST API)
app.include_router(public_search.router, prefix="/api/v1")

# Graph routes (Issue #46 Phase 5 - Neural Memory stats)
app.include_router(graph.router, prefix="/api/v1")

# Usage routes removed in #810: the user-scoped /usage/{current,history,breakdown}
# endpoints were orphaned after #668 dropped per-user plans and were superseded by
# the workspace-scoped /workspace/usage/* twins. The api.routes.usage module is
# retained only for the shared response models + helpers that workspace.py imports.

# System routes
app.include_router(system.router, prefix="/api/v1")

# Well-known endpoints (OAuth2 metadata)
app.include_router(well_known.router, prefix="/.well-known")


def _system_admin_mode_openapi() -> dict:
    """The OpenAPI document, without the admin operations in ``off`` mode (#2767).

    ``off`` answers 404 on every route behind ``require_admin``; a public
    document should not advertise them. Covers ``/openapi.json``, ``/docs``,
    ``/redoc`` and the ``/static/api/openapi.json`` fallback (all call
    ``app.openapi()``). Tags left without an operation by the filter are
    dropped too. ``session`` and ``service`` serve the stock document.
    """
    from fastapi.openapi.utils import get_openapi
    from fastapi.routing import APIRoute, iter_route_contexts

    from auth.audit_reader import audit_reader_enabled, route_accepts_audit_reader
    from auth.system_admin_mode import route_requires_admin, system_admin_mode

    if system_admin_mode() != "off":
        return FastAPI.openapi(app)
    # #3166: the audit export accepts the reader token in every mode; with no
    # token set it is as closed as the admin routes in ``off``.
    reader = audit_reader_enabled()
    # Built once per route table, like FastAPI caches the stock document.
    key = (len(app.routes), reader)
    cached = _off_mode_openapi_cache.get(key)
    if cached is not None:
        return cached
    shown, hidden = [], []
    for context in iter_route_contexts(app.routes):
        gated = isinstance(context.original_route, APIRoute) and (
            route_requires_admin(context) or (not reader and route_accepts_audit_reader(context))
        )
        (hidden if gated else shown).append(context)
    shown_tags = {tag for context in shown for tag in getattr(context, "tags", None) or []}
    emptied = {tag for context in hidden for tag in context.tags or []} - shown_tags
    tags = [tag for tag in app.openapi_tags or [] if tag.get("name") not in emptied]
    schema = get_openapi(
        title=app.title,
        version=app.version,
        openapi_version=app.openapi_version,
        summary=app.summary,
        description=app.description,
        terms_of_service=app.terms_of_service,
        contact=app.contact,
        license_info=app.license_info,
        routes=shown,
        webhooks=app.webhooks.routes,
        tags=tags or None,
        servers=app.servers,
        separate_input_output_schemas=app.separate_input_output_schemas,
        external_docs=app.openapi_external_docs,
    )
    _off_mode_openapi_cache.clear()
    _off_mode_openapi_cache[key] = schema
    return schema


_off_mode_openapi_cache: dict[tuple[int, bool], dict] = {}
app.openapi = _system_admin_mode_openapi  # type: ignore[method-assign]

# In-process Stripe billing plugin removed (#1096): the OSS backend is now
# Stripe-agnostic. Entitlement arrives via the internal billing endpoint
# (/internal, #954); the billing handoff (#1093) is the owner-facing entry, and
# admin plan changes remain under /admin/plans.

# MCP Remote Server (Phase 3)
# Custom route to avoid 307 redirect from app.mount
from auth.profile_surfaces import require_default_profile, require_mcp_surface  # noqa: E402
from mcp_server.transport import mcp_asgi_app  # noqa: E402


@app.api_route(
    "/mcp/w/{workspace_id}{path:path}",
    methods=["GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"],
    include_in_schema=False,
    # #3419: an additional host profile has one workspace per account and one
    # address, ``/mcp``. Refused as an unknown path, before Origin and credentials.
    dependencies=[Depends(require_default_profile)],
)
async def mcp_workspace_handler(request: Request, workspace_id: str, path: str):
    """Handle workspace-scoped MCP requests.

    Issue #XXX: Allows Claude Desktop to register multiple workspaces
    with unique URLs (same URL limitation workaround).

    URL format: /mcp/w/{workspace_id} or /mcp/w/{workspace_id}/
    The workspace_id is validated against the API key's workspace scope.
    """
    scope = dict(request.scope)
    # Store workspace_id from URL for validation in transport layer
    scope["workspace_id_from_url"] = workspace_id
    # Normalize path to /mcp/ (strip workspace prefix)
    if not path:
        scope["path"] = "/mcp/"
    else:
        scope["path"] = f"/mcp{path}"

    return await mcp_asgi_app(scope, request.receive, request._send)


# Issue #2675: the anonymous read-only public MCP endpoint. Registered above
# the ``/mcp{path:path}`` catch-all, which would otherwise serve it with the
# authenticated transport. Never authenticates; the public app revalidates
# the publication on every request.
from mcp_server.public.transport import public_mcp_asgi_app  # noqa: E402


@app.api_route(
    "/mcp/public/{public_id}{path:path}",
    methods=["GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"],
    include_in_schema=False,
    # #3420: the published endpoints belong to the default host profile.
    dependencies=[Depends(require_default_profile)],
)
async def public_mcp_handler(request: Request, public_id: str, path: str):
    """Serve ``/mcp/public/{public_id}`` (and its trailing-slash form)."""
    scope = dict(request.scope)
    scope["public_endpoint_public_id"] = public_id
    scope["path"] = "/mcp/public/" if path in ("", "/") else f"/mcp/public{path}"
    return await public_mcp_asgi_app(scope, request.receive, request._send)


@app.api_route(
    "/mcp{path:path}",
    methods=["GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"],
    include_in_schema=False,
    # #3420: an additional host profile serves ``/mcp`` on its issuer's host only.
    # Refused as an unknown path, before Origin and credentials.
    dependencies=[Depends(require_mcp_surface)],
)
async def mcp_handler(request: Request, path: str):
    """Handle MCP requests without 307 redirect.

    FastAPI's app.mount() enforces trailing slash redirect, which causes
    issues with MCP clients. This custom handler allows both /mcp and /mcp/
    to work seamlessly.
    """
    scope = dict(request.scope)
    # Normalize path: /mcp → /mcp/ (FastAPI strips /mcp prefix, leaving empty path)
    if not path:
        scope["path"] = "/mcp/"
    else:
        scope["path"] = f"/mcp{path}"

    return await mcp_asgi_app(scope, request.receive, request._send)


# API documentation endpoint (Issue #39)
# Serve generated OpenAPI spec from file
from pathlib import Path  # noqa: E402

from fastapi.responses import FileResponse  # noqa: E402


@app.get("/static/api/openapi.json", include_in_schema=False)
async def serve_openapi_spec():
    """Serve the generated OpenAPI specification file."""
    openapi_file = Path(__file__).parent.parent.parent / "public" / "api" / "openapi.json"
    if openapi_file.exists():
        return FileResponse(openapi_file, media_type="application/json")
    # Fallback: generate on-the-fly from FastAPI
    return JSONResponse(app.openapi())


@app.get("/", tags=["system"])
async def root():
    """Root endpoint."""
    return {
        "name": "Kagura Memory Cloud",
        "version": APP_VERSION,
        "description": "Remote MCP Server + Web Management",
        "status": "ok",
    }


@app.get("/health", tags=["system"])
async def health():
    """Health check endpoint (liveness probe — always fast)."""
    return {"status": "ok"}


@app.get("/readiness", tags=["system"])
async def readiness():
    """Readiness probe for blue-green deploy.

    Checks PostgreSQL, Qdrant, and Redis connectivity with tight timeouts.
    Returns 200 only when all backends are reachable.
    Returns 503 if any backend is unavailable.

    Note: Uses _get_session_factory() directly (not Depends(get_db)) because
    this is a standalone probe, not a typical route handler.
    """

    async def _check_postgres() -> str:
        try:
            from sqlalchemy import text

            from db.base import _get_session_factory

            async with _get_session_factory()() as session:
                await session.execute(text("SELECT 1"))
            return "ok"
        except Exception as exc:
            logger.warning("readiness_check_failed", backend="postgres", error=str(exc))
            return "error"

    async def _check_qdrant() -> str:
        try:
            from db.qdrant import get_qdrant_client

            qdrant = get_qdrant_client()
            await qdrant.get_collections()
            return "ok"
        except Exception as exc:
            logger.warning("readiness_check_failed", backend="qdrant", error=str(exc))
            return "error"

    async def _check_redis() -> str:
        try:
            from db.redis import get_redis_client

            redis = get_redis_client()
            await redis.ping()
            return "ok"
        except Exception as exc:
            logger.warning("readiness_check_failed", backend="redis", error=str(exc))
            return "error"

    # Run all checks concurrently with a single 3s budget
    try:
        pg, qd, rd = await asyncio.wait_for(
            asyncio.gather(_check_postgres(), _check_qdrant(), _check_redis()),
            timeout=3.0,
        )
    except TimeoutError:
        logger.warning("readiness_check_timeout", timeout=3.0)
        pg, qd, rd = "error", "error", "error"

    checks = {"postgres": pg, "qdrant": qd, "redis": rd}
    all_ok = all(v == "ok" for v in checks.values())
    status_code = 200 if all_ok else 503
    return JSONResponse(
        content={"status": "ready" if all_ok else "not_ready", "checks": checks},
        status_code=status_code,
    )


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        "api.main:app",
        host=settings.api_host,
        port=settings.api_port,
        reload=True,
        log_level=settings.log_level.lower(),
    )
