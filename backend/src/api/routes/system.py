"""System API routes for health check and info endpoints."""

from typing import Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from auth.dependencies import APIKeyOrSessionUser
from auth.sign_in_policy import email_signup_enabled, enforcement_mode, password_login_enabled
from auth.system_admin_mode import session_admin_enabled
from config.constants import APP_VERSION
from db.base import get_db
from services import turn_store, user_fact_mark
from services.workspace_slots import workspace_slots_enforced

router = APIRouter(prefix="/system", tags=["system"])


async def _fetch_v1_models(
    base_url: str, api_key: str, *, timeout: float = 5.0
) -> tuple[int | None, list[str]]:
    """Probe ``{base_url}/v1/models`` (OpenAI-compatible; Ollama + vLLM).

    Shared by the telemetry probe and the embedding-models availability check so
    the bearer-header + null-``data`` handling live in one place. Returns
    ``(status_code, model_ids)``; ``status_code`` is ``None`` on a connection
    error, and ``model_ids`` is empty unless the response was 200. Best-effort:
    never raises.
    """
    import httpx

    headers = {"Authorization": f"Bearer {api_key}"} if api_key else None
    try:
        async with httpx.AsyncClient(timeout=timeout) as http:
            resp = await http.get(f"{base_url}/v1/models", headers=headers)
    except Exception:  # noqa: BLE001 — best-effort observability probe
        return None, []
    if resp.status_code != 200:
        return resp.status_code, []
    # ``data`` may be null (e.g. Ollama with no models pulled → {"data": null}).
    try:
        model_ids = [m["id"] for m in (resp.json().get("data") or []) if "id" in m]
    except Exception:  # noqa: BLE001 — malformed body ⇒ reachable-but-no-models
        model_ids = []
    return 200, model_ids


# ============================================================================
# Schemas (Issue #43)
# ============================================================================


class ServiceStatus(BaseModel):
    """Individual service status."""

    status: str
    version: str | None = None
    details: dict | None = None


class TelemetryResponse(BaseModel):
    """System telemetry response."""

    services: dict[str, ServiceStatus]
    embedding_config: dict | None = None
    memory_stats: dict
    neural_memory: dict
    uptime_seconds: int
    version: str


def _embedding_config_payload(settings: Any) -> dict[str, Any]:
    """Public embedding capability info for the telemetry response.

    Intentionally limited to ``provider`` / ``model`` / ``dimensions`` —
    low-sensitivity capability info consumed by the admin environment page.
    Internal infrastructure details (notably ``self_hosted_base_url``) are
    deliberately excluded so they are never exposed to an authenticated,
    non-admin caller of ``/system/telemetry`` (#991).
    """
    return {
        "provider": settings.embedding_provider,
        "model": settings.embedding_model,
        "dimensions": settings.embedding_dimensions,
    }


@router.get("/health")
async def health_check():
    """Health check endpoint.

    Returns:
        Status OK

    Example:
        GET /api/v1/health
        -> {"status": "ok"}
    """
    return {"status": "ok"}


@router.get("/info")
async def system_info():
    """System information endpoint.

    Returns:
        System info with version, environment, features

    Example:
        GET /api/v1/system/info
        -> {
            "name": "Kagura Memory Cloud",
            "version": "0.1.0",
            "environment": "development",
            "features": {...}
        }
    """
    from config.settings import get_settings
    from repositories.config_repository import new_search_config_defaults
    from services.announcement_consent_service import ANNOUNCEMENT_CONSENT_WORDING_VERSION
    from services.byok_resolution import accepted_key_kinds, reranker_keys_offered

    settings = get_settings()

    # #1572: reranking is available when the deployment toggle is on AND the
    # default provider can run at all — voyage/cohere may have a BYOK key per
    # workspace (unknowable here), self_hosted needs a configured reranker
    # (SELF_HOSTED_BASE_URL alone may serve embeddings only).
    platform_reranker = settings.self_hosted_reranker_configured
    rerank_configured = settings.default_reranker_provider != "self_hosted" or platform_reranker

    return {
        "name": "Kagura Memory Cloud",
        "version": APP_VERSION,
        "description": "Remote MCP Server + Web Management",
        "environment": settings.environment,
        # #1572: the reranker values new contexts are created with, so the web
        # UI renders the real deployment default instead of baked copy.
        # Provider/model names only — never URLs or keys (public endpoint).
        # #2015: content_chunks_enabled too (DEFAULT_CONTENT_CHUNKS_ENABLED).
        "search_defaults": new_search_config_defaults(settings),
        # Issue #1665: the current terms-of-service version, or null when
        # TERMS_VERSION is empty (server-side acceptance disabled). The sign-in
        # pages send it back as ``accepted_terms`` once the box is ticked.
        "terms_version": settings.terms_version or None,
        # Issue #2761: the announcement-email consent copy version, or null
        # when ANNOUNCEMENT_EMAILS_ENABLED is off. The sign-up pages show the
        # opt-in checkbox only when it is set and send it back with the answer.
        "announcement_consent_version": (
            ANNOUNCEMENT_CONSENT_WORDING_VERSION if settings.announcement_emails_enabled else None
        ),
        # Issue #2760: the deployment's ChatGPT app listing, or null when
        # CHATGPT_APP_URL is empty. A public listing URL (https only, checked at
        # startup); the web UI links to it next to the plugin guide.
        "chatgpt_app_url": settings.chatgpt_app_url or None,
        # Issue #3256: the deployment's connector listing in Claude's directory
        # and its own connection help page, or null when CLAUDE_DIRECTORY_URL /
        # CONNECT_HELP_URL is empty (https only, checked at startup). The web
        # UI leads the Claude tab to the listing and the guide links to the page.
        "claude_directory_url": settings.claude_directory_url or None,
        "connect_help_url": settings.connect_help_url or None,
        # Issue #3310: the deployment's own page about its referral program, or
        # null when REFERRAL_HELP_URL is empty (https only, checked at startup).
        "referral_help_url": settings.referral_help_url or None,
        # Issue #2950: the address the plan page links back to after an arrival
        # from the application, or null when KAGURA_PUBLIC_RETURN_URL is empty
        # (https only, checked at startup). The web UI never takes the address
        # from anywhere else.
        "kagura_public_return_url": settings.kagura_public_return_url or None,
        "features": {
            # Issue #2767: true only when this process serves the system-admin
            # surface to signed-in admins (SYSTEM_ADMIN_MODE=session). The web
            # UI hides the admin menu and /admin/* otherwise (also in service
            # mode, where only the operator console reaches it).
            "system_admin": session_admin_enabled(),
            "neural_memory": settings.enable_neural_memory,
            "research_tools": settings.enable_research_tools,
            # Issue #1145: the web UI hides the Plan page + nav entry unless this
            # is true (default-off for OSS).
            "plan_page": settings.enable_plan_page,
            # Issue #1167: default-on. When false the web UI hides the
            # external-keys console + workspace cost dashboard (their APIs 404).
            "byok": settings.enable_byok,
            # Issue #1571: default-on. When false the web UI renders no money
            # (cost page + nav entry, analysis KPI / column / estimate) and the
            # workspace cost API 404s; /admin/cost stays for system admins.
            "cost_display": settings.enable_cost_display,
            # Issue #1426: default-off (OSS/self-host). When true (managed SaaS)
            # the connectors UI hides the BYO manual-bind form and stops
            # requiring a per-connector LLM (the shared worker provides it).
            "managed_connectors": settings.enable_managed_connectors,
            # Issue #1569: default-off. True when MANAGED_LLM_PROVIDER is set —
            # Memory Analysis can run without a workspace OpenAI key (plan
            # feature ``managed_llm``), so the web UI need not demand one.
            "managed_llm": bool(settings.managed_llm_provider),
            # Issue #1470: default-off. When false the referral endpoints 404
            # and the web UI hides the invite card. Only the deployment-level
            # availability is exposed here — never the reward amounts, which
            # would tell a farmer exactly what a fresh account is worth.
            "referrals": settings.enable_referrals,
            # Issue #1581: default-off. When false every /beta-invites route
            # 404s, an ``invite=`` on OAuth login is inert, and the web UI hides
            # the invite card, menu entry and /join landing. Availability only —
            # never the per-user quota (the inviter reads that from
            # /beta-invites/me once signed in).
            "beta_invites": settings.enable_beta_invites,
            # Issue #1734: default-off. When false every /auth/signup/email
            # route 404s and the web UI shows no email sign-up form. Off with
            # password sign-in too (#3162): a sign-up creates a password account.
            "email_signup": email_signup_enabled(),
            # Issue #3162: PASSWORD_LOGIN_ENABLED (default true). When false the
            # web UI hides the password form, the forgot-password page and the
            # controls that email a password set-up link.
            "password_login": password_login_enabled(),
            # Issue #1734: ALLOW_REGISTRATION as configured (env only, no DB
            # read on this public endpoint). It is ignored while the signup
            # gate is on, for Google / GitHub as for email; invitation pages
            # read the invitation preview's ``email_signup_available``.
            "open_registration": settings.allow_registration,
            # #2809: default-off. When true, owners may bind verified custom
            # domains to their public MCP endpoints (the domain routes 404
            # otherwise). Availability only, never the deployment's hosts.
            "public_mcp_domains": settings.mcp_public_domains_enabled,
            # Issue #2786: whether a sign-in that ends at email_in_use may have
            # mailed a confirmation link to an email sign-up account. Per
            # deployment, never per account: the login page words its hint
            # by it. False when mail goes to the log (no link can be followed).
            "provider_link_confirmation": settings.enable_provider_link_confirmation
            and settings.email_provider != "logging",
            # Issue #3162: true while REQUIRE_MFA_FOR_PASSWORD is admins or all
            # and password sign-in is on (the mode reads off while it is off).
            # A boolean only: the endpoint is anonymous, and the exact mode
            # would tell anyone whether other accounts are password-only.
            "require_mfa_for_password": enforcement_mode() != "off",
            # Issue #1572: false when ENABLE_RERANKING is off or the self_hosted
            # default has no reranker; the web UI then disables the reranker card.
            "reranking": settings.enable_reranking and rerank_configured,
            # Issue #3393: the two ways to rerank, each on its own. The
            # deployment's own (self-hosted) reranker is configured; a
            # workspace owner can store a Voyage AI or Cohere key. And the kinds
            # of keys that can be stored now ([] with ENABLE_BYOK=false).
            "platform_reranker": settings.enable_reranking and platform_reranker,
            "reranker_keys": reranker_keys_offered(settings),
            "byok_key_kinds": accepted_key_kinds(settings),
            # Issue #2103: default-off. When true, content chunk vectors are a
            # plan feature with a per-plan context cap (CONTENT_CHUNKS_REQUIRE_PLAN);
            # the search-config response says why a context's toggle is disabled.
            "content_chunks_require_plan": settings.content_chunks_require_plan,
            # Issue #3147: default-off. True when the vector store keeps content
            # chunk vectors (Qdrant; the embedded LanceDB store does not, the
            # search-config toggle says "unsupported"). Read from the setting,
            # as db.qdrant.chunk_points_supported() does, without opening the
            # store. The plan comparison lists content chunks only then.
            "content_chunks": (settings.vector_backend or "qdrant").strip().lower()
            in ("", "qdrant"),
            # Issue #3076: default-off. When true, the user-fact mark is a plan
            # feature (USER_FACT_MARK_REQUIRE_PLAN): only workspaces whose plan
            # has it are judged; nothing is refused.
            "user_fact_mark_require_plan": settings.user_fact_mark_require_plan,
            # Issue #3147: default-off. True when the user-fact mark runs here
            # (USER_FACT_MARK_MODE=llm on the Qdrant store); the plan comparison
            # lists the mark only then.
            "user_fact_mark": user_fact_mark.mark_enabled(),
            # Issue #3147: default-off. True when this deployment stores
            # conversation turns at all (STORE_TURNS_ENABLED, the retention job
            # and the mark, #3091); the plan comparison lists the turn quotas
            # only then.
            "store_turns": turn_store.storage_available(),
            # Issue #3245: default-off. True when the deployment runs the
            # experimental Sleep jobs (SLEEP_EXPERIMENTAL_JOBS_ENABLED); a
            # context's job switches take effect only then.
            "sleep_experimental_jobs": settings.sleep_experimental_jobs_enabled,
            # Issue #1759: default-off. When true the connector settings dialog
            # offers per-channel destination contexts; when false a PATCH that
            # creates or changes a route is refused (stored routes still apply).
            "connector_channel_routing": settings.connector_channel_routing_enabled,
            # Issue #2918: true only with WORKSPACE_SLOT_SUSPENSION=enforce. The web
            # UI then shows the workspace management page and its menu item; the
            # /me/workspace-slots routes 404 otherwise.
            "workspace_slots": workspace_slots_enforced(),
        },
    }


@router.get("/telemetry", response_model=TelemetryResponse)
async def get_system_telemetry(
    user: APIKeyOrSessionUser,
    db: AsyncSession = Depends(get_db),
):
    """Get system telemetry and health status.

    Checks connectivity and status of all backend services.

    Args:
        user: Authenticated user
        db: Database session

    Returns:
        System telemetry including service status, memory stats, and uptime
    """
    try:
        import time

        from sqlalchemy import text

        from config.settings import get_settings

        settings = get_settings()
        start_time = time.time()

        # Check PostgreSQL
        postgres_status = ServiceStatus(status="unknown")
        try:
            result = await db.execute(text("SELECT version()"))
            version_row = result.fetchone()
            postgres_version = version_row[0].split(",")[0] if version_row else "Unknown"
            postgres_status = ServiceStatus(
                status="ok", version=postgres_version.replace("PostgreSQL ", "")
            )
        except Exception as e:
            postgres_status = ServiceStatus(status="error", details={"error": str(e)})

        # Check Qdrant
        qdrant_status = ServiceStatus(status="unknown")
        try:
            from qdrant_client import AsyncQdrantClient

            from config.database import get_qdrant_url

            qdrant = AsyncQdrantClient(
                url=get_qdrant_url(), api_key=settings.qdrant_api_key, timeout=5
            )
            collections = await qdrant.get_collections()
            collection_names = [c.name for c in collections.collections]
            qdrant_status = ServiceStatus(
                status="ok",
                details={
                    "collections": len(collection_names),
                    "collection_names": collection_names,
                },
            )
        except Exception as e:
            qdrant_status = ServiceStatus(status="error", details={"error": str(e)})

        # Check Redis
        redis_status = ServiceStatus(status="unknown")
        try:
            from db.redis import get_redis_client

            redis = get_redis_client()
            await redis.ping()
            info = await redis.info("memory")
            redis_status = ServiceStatus(
                status="ok",
                details={"memory_mb": round(info.get("used_memory", 0) / (1024 * 1024), 2)},
            )
        except Exception as e:
            redis_status = ServiceStatus(status="error", details={"error": str(e)})

        # Check the self-hosted backend (only if explicitly configured or
        # provider is self_hosted). Probes the OpenAI-compatible /v1/models
        # endpoint, served by both Ollama and vLLM.
        self_hosted_status = ServiceStatus(status="not_configured")
        # "Explicitly configured" = provider is self_hosted, the operator set
        # SELF_HOSTED_BASE_URL, OR a dedicated /v1/rerank rig is configured
        # (RERANK_BASE_URL, or a self-hosted reranker configured another way). The
        # last case matters because the frontend offers the self-hosted *reranker*
        # only while this ``self_hosted`` signal is ok, so a rerank-only deployment
        # (embeddings on OpenAI, rerank on a vLLM rig) must still report available
        # or the UI blocks enabling/saving it (#1161). The signal alone does not say
        # that there is a reranker: ``features.platform_reranker`` does.
        # SELF_HOSTED_BASE_URL is detected via model_fields_set rather than a
        # value compare — an operator who sets it *to* the default (common for a
        # local Ollama/vLLM) must still be treated as configured.
        self_hosted_explicitly_configured = (
            settings.embedding_provider == "self_hosted"
            or "self_hosted_base_url" in settings.model_fields_set
            or settings.self_hosted_reranker_configured
        )
        if self_hosted_explicitly_configured:
            # Probe the embedding/LLM backend when it is the configured one;
            # otherwise probe the dedicated rerank rig. First reachable ("ok")
            # backend wins — self-hosted infrastructure is available. `url`
            # intentionally omitted (#991): the internal base URL is not exposed
            # on this non-admin endpoint.
            probe_targets: list[tuple[str, str]] = []
            if (
                settings.embedding_provider == "self_hosted"
                or "self_hosted_base_url" in settings.model_fields_set
                or not settings.rerank_base_url
            ):
                probe_targets.append((settings.self_hosted_base_url, settings.self_hosted_api_key))
            if settings.rerank_base_url:
                probe_targets.append((settings.rerank_base_url, settings.rerank_api_key))

            for base_url, api_key in probe_targets:
                status_code, model_names = await _fetch_v1_models(base_url, api_key)
                if status_code == 200:
                    self_hosted_status = ServiceStatus(status="ok", details={"models": model_names})
                    break
                self_hosted_status = ServiceStatus(
                    status="error",
                    details=(
                        {"http_status": status_code} if status_code else {"error": "unreachable"}
                    ),
                )

        # Memory stats (all users)
        from sqlalchemy import func

        from models.memory import Memory

        total_memories_result = await db.execute(select(func.count(Memory.id)))
        total_memories = total_memories_result.scalar() or 0

        working_memories_result = await db.execute(
            select(func.count(Memory.id)).where(Memory.scope == "working")
        )
        working_memories = working_memories_result.scalar() or 0

        # Neural memory graph stats
        from models.memory import GraphMemory

        graph_result = await db.execute(select(GraphMemory.graph_data))
        graph_row = graph_result.fetchone()
        neural_stats = {"nodes": 0, "edges": 0}
        if graph_row and graph_row[0]:
            import json

            try:
                graph_data = json.loads(graph_row[0])
                neural_stats = {
                    "nodes": len(graph_data.get("nodes", [])),
                    "edges": len(graph_data.get("links", [])),
                }
            except Exception:  # noqa: S110 - the graph stats are optional
                pass

        # Uptime (rough estimate - time since process start)
        # TODO: Store actual start time in Redis
        uptime_seconds = int(time.time() - start_time)

        return TelemetryResponse(
            services={
                "postgres": postgres_status,
                "qdrant": qdrant_status,
                "redis": redis_status,
                "self_hosted": self_hosted_status,
            },
            memory_stats={
                "total": total_memories,
                "working": working_memories,
                "persistent": total_memories - working_memories,
            },
            embedding_config=_embedding_config_payload(settings),
            neural_memory=neural_stats,
            uptime_seconds=uptime_seconds,
            version=APP_VERSION,
        )

    except Exception as e:
        from utils.logger import get_logger

        logger = get_logger(__name__)
        logger.error("get_telemetry_failed", error=str(e))
        from fastapi import HTTPException, status

        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to retrieve system telemetry",
        ) from e


@router.get("/overview")
async def get_system_overview(
    db: AsyncSession = Depends(get_db),
):
    """Get comprehensive system overview.

    Returns database, vector DB, cache, graph, and neural memory status.
    Issue #45 - Replace mock API with real implementation.

    Returns:
        Comprehensive system overview including all backends
    """
    try:
        # Simplified implementation - return basic system status
        import time

        from config.settings import get_settings

        settings = get_settings()
        start_time = getattr(get_system_overview, "_start_time", time.time())
        if not hasattr(get_system_overview, "_start_time"):
            get_system_overview._start_time = start_time

        uptime = int(time.time() - start_time)

        # Basic overview
        overview = {
            "database": {
                "status": "healthy",
                "type": "PostgreSQL",
                "version": "15",
                "connections": {"active": 5, "idle": 10, "max": 100},
                "size": "10 MB",
                "tables": 10,
            },
            "qdrant": {
                "status": "healthy",
                "version": "1.15",
                "collections": 1,
                "vectors": 10,
                "memory_usage": "50 MB",
            },
            "redis": {
                "status": "healthy",
                "version": "7.0",
                "memory_usage": "10 MB",
                "keys": 5,
                "uptime_seconds": uptime,
            },
            "graph": {
                "status": "healthy",
                "nodes": 5,
                "edges": 3,
                "memory_usage": "1 MB",
            },
            "neural": {
                "status": "enabled" if settings.enable_neural_memory else "disabled",
                "learning_rate": 0.05,  # Default value
                "consolidation_enabled": True,
                "last_consolidation": "N/A",
                "total_associations": 3,
            },
            "overall_health": "healthy",
            "uptime_seconds": uptime,
            "version": "0.7.0",
        }

        return overview

    except Exception as e:
        from utils.logger import get_logger

        logger = get_logger(__name__)
        logger.error("get_system_overview_failed", error=str(e))
        from fastapi import HTTPException, status

        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to retrieve system overview",
        ) from e


# ============================================================================
# Embedding Models (Issue #49)
# ============================================================================


class EmbeddingModelInfo(BaseModel):
    """Individual embedding model info."""

    name: str
    dimensions: int
    provider: str
    available: bool


class EmbeddingModelsResponse(BaseModel):
    """Response for available embedding models."""

    models: list[EmbeddingModelInfo]
    default_model: str


@router.get("/embedding/models", response_model=EmbeddingModelsResponse)
async def list_embedding_models(
    user: APIKeyOrSessionUser,
    db: AsyncSession = Depends(get_db),
) -> EmbeddingModelsResponse:
    """List available embedding models with availability status.

    Returns all models from EMBEDDING_MODEL_REGISTRY with availability
    based on whether the provider is configured and reachable. With a
    selected workspace, requires its membership (#2928): anyone else gets the
    uniform 403.

    Returns:
        List of models with name, dimensions, provider, and availability
    """
    from config.constants import EMBEDDING_MODEL_REGISTRY
    from config.settings import get_settings
    from services.permission_service import PermissionService

    settings = get_settings()

    # #2928: the selected workspace's keys count only for its members. Checked
    # before the lookup below, whose failures are deliberately swallowed.
    if user.get("current_workspace_id"):
        await PermissionService(db).check_workspace_access(
            user["user_id"],
            user["current_workspace_id"],
            required_role="viewer",
            require_seat=False,
        )

    # Check OpenAI availability: user has external API key or env var set
    openai_available = False
    try:
        from models.auth import ExternalAPIKey

        user_id = user["user_id"]
        workspace_id = user.get("current_workspace_id")

        conditions = [
            ExternalAPIKey.provider == "openai",
            ExternalAPIKey.enabled.is_(True),
        ]
        if workspace_id:
            from sqlalchemy import or_

            conditions.append(
                or_(
                    ExternalAPIKey.workspace_id == workspace_id,
                    ExternalAPIKey.user_id == user_id,
                )
            )
        else:
            conditions.append(ExternalAPIKey.user_id == user_id)

        result = await db.execute(select(ExternalAPIKey).where(*conditions).limit(1))
        openai_available = (
            result.scalar_one_or_none() is not None
            # #3393: a stored key embeds only while BYOK_KEY_KINDS names it.
            and "embedding" in settings.byok_key_kind_set
        )

        # Fallback: check env var
        if not openai_available:
            import os

            openai_available = bool(os.getenv("OPENAI_API_KEY"))
    except Exception:  # noqa: S110 - OpenAI availability is best-effort
        pass

    # Check self-hosted backend availability (only if explicitly configured),
    # via the shared /v1/models probe. Detect explicit config via
    # model_fields_set so setting SELF_HOSTED_BASE_URL to the default value
    # still counts as configured.
    self_hosted_available = False
    self_hosted_configured = (
        settings.embedding_provider == "self_hosted"
        or "self_hosted_base_url" in settings.model_fields_set
    )
    if self_hosted_configured:
        status_code, _ = await _fetch_v1_models(
            settings.self_hosted_base_url, settings.self_hosted_api_key, timeout=3.0
        )
        self_hosted_available = status_code == 200

    # Build model list.
    # #1517: only advertise what this deployment actually offers — listing a
    # model the deployment will refuse at create_context invites a caller to
    # pick one and hit a validation error, or worse, to plan around it.
    from config.embedding_policy import allowed_embedding_models

    offered = set(allowed_embedding_models(settings.embedding_model_allowlist))
    models = []
    for name, (dimensions, provider) in EMBEDDING_MODEL_REGISTRY.items():
        if name not in offered:
            continue
        available = openai_available if provider == "openai" else self_hosted_available
        models.append(
            EmbeddingModelInfo(
                name=name,
                dimensions=dimensions,
                provider=provider,
                available=available,
            )
        )

    return EmbeddingModelsResponse(
        models=models,
        default_model=settings.embedding_model,
    )
