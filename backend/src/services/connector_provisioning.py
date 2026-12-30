"""ai-worker connector provisioning service (Issue #851, F6-b of #755).

This service is the shared backend path for REST and MCP connector setup. It
reuses the Resource Foundation instead of introducing connector-specific ingest
tables: one ``resources`` row, one ``workspace_connectors`` row, and one
resource token scoped to that resource.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, cast
from uuid import UUID

from sqlalchemy import and_, case, delete, func, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from auth.connector_keys import connector_key_name
from auth.resource_tokens import ResourceTokenManager
from config.constants import is_valid_resource_id
from config.plan_tiers import has_feature, quota_gate_details, upgrade_tier_holding
from models.auth import Workspace, WorkspaceMember
from models.resource import Resource, ResourceSchema, ResourceToken, WorkspaceConnector
from services.connector_channel_routes import (
    ROUTE,
    ROUTING_DISABLED_MESSAGE,
    UNROUTED_SKIP,
    UNROUTED_VALUES,
    ChannelRouteInput,
    ChannelRouteView,
    check_route_channel_ids_for,
    effective_unrouted,
    parse_channel_routes,
    route_views,
    stored_routes,
)
from services.memory_source import carry_api_key_source
from services.resource_lookup import resolve_resource_pk, upsert_resource
from services.workspace_kind import refuse_on_profile_workspace
from utils.datetime import utcnow
from utils.exceptions import (
    ConflictError,
    ConnectorTeamConnectedElsewhereError,
    ConnectorTeamConnectedHereError,
    FeatureNotAvailableError,
    MemoryCloudException,
    NotFoundException,
    ValidationError,
)
from utils.logger import get_logger

logger = get_logger(__name__)

CONNECTOR_TYPES = frozenset({"slack", "discord", "teams"})


def _flatten_runtime_fields(value: dict[str, Any], prefix: str = "") -> set[str]:
    """Return dotted leaf names for secret-free audit logging."""
    fields: set[str] = set()
    for key, child in value.items():
        name = f"{prefix}.{key}" if prefix else key
        if isinstance(child, dict):
            fields.update(_flatten_runtime_fields(child, name))
        else:
            fields.add(name)
    return fields


def _runtime_field(value: dict[str, Any], dotted_name: str) -> object:
    """Read a dotted leaf from a normalized runtime document."""
    current: object = value
    for part in dotted_name.split("."):
        if not isinstance(current, dict):
            return None
        current = current.get(part)
    return current


# Issue #910: canonical chat resource schema provisioned at connector
# registration. The ai-worker writes ``payload={"text": <llm_summary>, ...}`` on
# every ingest_event upsert; ``text`` is the single agreed fulltext field
# (confirmed with ai-worker 2026-06-03) so the indexer's _project_payload
# projects the summary into ``fulltext_content`` (and the vector path). Shape
# matches ``api.routes.resource_schema.FieldDefinition.model_dump()``. Lineage
# (source_uri / memory_details) stays in event_metadata, NOT the payload (#896).
_CANONICAL_CHAT_FIELD_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "text",
        "type": "text",
        "description": "Chat message / LLM summary fulltext content (ai-worker ingest payload).",
        "classification": "public",
        "index_hint": "fulltext+vector",
        "unit": None,
        "enum_values": None,
        "example": None,
        "required": False,
    }
]


@dataclass(frozen=True)
class ConnectorProvisioningResult:
    """Result returned after provisioning a connector."""

    connector: WorkspaceConnector
    token: ResourceToken
    plaintext_token: str
    resource_id: str
    resource_pk: UUID
    # Spec 2026-06-02 (registration flow). Both NULL on the legacy path that
    # does not pass context info; populated when the connector is registered
    # with a write-target context.
    context_id: UUID | None = None
    plaintext_kmc_api_key: str | None = None
    # Name of the minted KMC key (never its value), for the owner's security
    # notice (#1752). None when no key was minted.
    kmc_api_key_name: str | None = None


@dataclass(frozen=True)
class ConnectorListItem:
    """One connector row for the workspace list view, paired with its public
    ``resource_id`` slug (resolved via a JOIN so the internal ``resource_pk``
    DB key is never exposed on the surface — #991). ``display_name`` (the
    joined resource's human-readable label) and ``context_name`` (the
    write-target context's display name) ride the same query (#1389)."""

    connector: WorkspaceConnector
    resource_id: str
    display_name: str | None = None
    context_name: str | None = None
    # #1449: ingest OUTCOME, not liveness. A worker heartbeat says the process
    # is up, which is exactly what stayed true through the 6-day 2026-07-21..27
    # ingest outage. When a connector last actually wrote a memory is already
    # in this database and was simply never surfaced.
    last_memory_at: datetime | None = None
    memories_last_7d: int = 0
    # True when another connector in this workspace writes to the SAME context,
    # so the two figures above cover both and cannot be read as this connector's
    # own traffic (#1449 review).
    ingest_context_shared: bool = False
    # #1759: per-channel destinations and the unrouted-private switch.
    channel_routes: list[ChannelRouteView] = field(default_factory=list)
    unrouted_private_channels: str = "default"


@dataclass(frozen=True)
class KmcKeyRotationResult:
    """Result returned after rotating a connector's KMC write key (#892)."""

    plaintext_kmc_api_key: str
    expires_at: datetime
    config_version: int
    # The key's owner (not necessarily the rotating admin) and its name, for
    # the owner's security notice (#1752).
    key_owner_user_id: str = ""
    key_name: str = ""


@dataclass(frozen=True)
class ConnectorRuntimeUpdateResult:
    """Normalized runtime controls (None = cleared) and revision after an admin update."""

    runtime_config: dict[str, Any] | None
    config_version: int


@dataclass(frozen=True)
class ConnectorSettingsUpdateResult:
    """Post-update connector settings (#1376). The LLM bundle is write-only —
    only a presence flag is surfaced."""

    channel_ids: list[Any] | None
    litellm_virtual_key_id: str | None
    llm_config_present: bool
    locale: str | None
    config_version: int
    context_id: UUID | None
    # #1759: per-channel destinations and the unrouted-private switch.
    channel_routes: list[ChannelRouteView] = field(default_factory=list)
    unrouted_private_channels: str = "default"


# Sentinel distinguishing "field not provided" from an explicit null (clear)
# in the PATCH-semantics settings update (#1376).
_UNSET: Any = object()

# Bounds for tenant-writable channel selections (#1376): Slack channel ids are
# ~11 chars; the caps only exist to keep a hostile payload from bloating the
# JSONB column / worker config body.
_MAX_CHANNEL_IDS = 500
_MAX_CHANNEL_ID_CHARS = 64


def _route_key(route: ChannelRouteInput) -> tuple[str, str, UUID | None]:
    return (route.channel_id, route.action, route.context_id)


def _changed_routes(
    routes: list[ChannelRouteInput], stored: set[tuple[str, str, UUID | None]]
) -> list[ChannelRouteInput]:
    """The items of a ``channel_routes`` PATCH that are not identical to a
    stored row (#1759): only these are checked; the rest are carried over."""
    return [r for r in routes if _route_key(r) not in stored]


class ConnectorProvisioningService:
    """Provision ai-worker chat-ingest connectors atomically.

    The caller owns transaction finalization. The service only flushes staged
    ORM objects so REST and MCP handlers can commit on success or rollback on
    any exception.
    """

    def __init__(self, db: AsyncSession):
        self.db = db

    async def provision_connector(
        self,
        *,
        workspace_id: UUID,
        user_id: str,
        connector_type: str,
        resource_id: str,
        display_name: str | None = None,
        oauth_tokens: dict[str, Any] | None = None,
        pii_guardrail_config: dict[str, Any] | None = None,
        litellm_virtual_key_id: str | None = None,
        virtual_key_valid_until: datetime | None = None,
        quota_events_per_hour: int = 1000,
        context_id: UUID | None = None,
        auto_create_context_name: str | None = None,
        llm_config: dict[str, Any] | None = None,
        channel_ids: list[Any] | None = None,
        locale: str | None = None,
        external_team_id: str | None = None,
        app_key: str = "default",
        runtime_config: dict[str, Any] | None = None,
    ) -> ConnectorProvisioningResult:
        """Create resource + connector + connector-scoped token in one flow.

        Spec 2026-06-02 (registration flow): when ``context_id`` or
        ``auto_create_context_name`` is supplied, the connector is bound to a
        write-target context and a workspace-scoped KMC write key is minted and
        stored Fernet-encrypted so the worker config endpoint can hand it back.
        Callers that pass neither keep the legacy behaviour (no context, no
        KMC key) for backward compatibility.

        Raises:
            WorkspaceKindRestrictedError: The workspace is a workspace of a host
                profile (409 ``WS-KIND-001``, Issue #3396).
        """
        self._validate_inputs(connector_type, resource_id, quota_events_per_hour)

        # #1377: strict write boundary for the worker Locale contract (see
        # WORKER_LOCALES) — a connector must never be born un-vendable.
        from models.worker_runtime import normalize_worker_locale

        try:
            locale = normalize_worker_locale(locale)
        except ValueError as ve:
            raise ValidationError(str(ve), field="locale") from ve

        # #1376 review: same un-vendable guards as the settings PATCH — CREATE
        # must not be able to store a shape PATCH would reject.
        self._validate_llm_config(llm_config)
        self._validate_channel_ids(channel_ids)

        normalized_runtime_config = None
        if runtime_config is not None:
            from models.worker_runtime import WorkerRuntimeConfig

            normalized_runtime_config = WorkerRuntimeConfig.model_validate(
                runtime_config
            ).model_dump(mode="json")

        workspace = await self._get_workspace(workspace_id)
        # #3396: no connector in a workspace of a host profile. Before the plan gate.
        refuse_on_profile_workspace(workspace, action="connector_create")
        self._enforce_connector_feature(workspace)

        # Non-default identities must already be active. ``default`` stays
        # compatible during the migration window while its signing secret is
        # still supplied by the worker environment — but an EXPLICITLY
        # disabled default is an admin revocation and must fail closed here
        # too, or the new connector would be born unusable (dispatch 410s).
        from services.worker_app_identity import WorkerAppIdentityService

        app_identity = await WorkerAppIdentityService(self.db).get_identity(connector_type, app_key)
        if app_key != "default":
            if (
                app_identity is None
                or app_identity.status != "active"
                or not app_identity.active_signing_secret_encrypted
            ):
                raise ValidationError(
                    "app_key must identify an active worker app identity",
                    field="app_key",
                )
        elif app_identity is not None and app_identity.status == "disabled":
            raise ValidationError(
                "The default worker app identity is disabled; re-enable it "
                "before binding new connectors",
                field="app_key",
            )

        # One app-qualified platform team maps to one connector — check BEFORE creating
        # any context so a duplicate is rejected without leaving orphan rows.
        # Falsy check (not `is not None`) also rejects empty-string team_id from
        # a malformed OAuth response. Do NOT include the conflicting connector_id —
        # it may belong to a different workspace (cross-tenant UUID disclosure).
        if external_team_id:
            await self._assert_team_unclaimed(
                workspace_id=workspace_id,
                connector_type=connector_type,
                app_key=app_key,
                external_team_id=external_team_id,
            )

        # ``auto_create_context_name`` goes through ContextService.create_context,
        # which COMMITS mid-flow — that would release the seat-cap advisory lock
        # before the connector insert and re-open the TOCTOU over-provision hole.
        # So for the auto-create path: non-locking pre-check → create+commit the
        # context → THEN take the lock for the authoritative gate (held through
        # the connector flush + the caller's commit). The legacy / existing-
        # context paths keep the original order (lock first) since they never
        # commit before the insert.
        # Track an auto-created context so we can clean it up on ANY downstream
        # failure: ContextService.create_context() COMMITS the context, so the
        # route-layer rollback cannot undo it. Without this, a seat-cap hit,
        # resource_id conflict, UNIQUE-on-team race at flush, key mint, or token
        # mint failure would all leave an orphan context with no connector.
        auto_created_context_id: UUID | None = None
        if auto_create_context_name:
            await self._check_seat_cap_available(workspace, workspace_id)
            resolved_context_id = await self._resolve_context(
                workspace=workspace,
                user_id=user_id,
                context_id=None,
                auto_create_context_name=auto_create_context_name,
            )
            auto_created_context_id = resolved_context_id
        else:
            await self._enforce_connector_seat_cap(workspace, workspace_id)
            resolved_context_id = await self._resolve_context(
                workspace=workspace,
                user_id=user_id,
                context_id=context_id,
                auto_create_context_name=None,
            )

        try:
            # For the auto-create path the authoritative locked seat-cap gate runs
            # here (after the context commit) so the advisory lock is held through
            # the connector flush below without an intervening commit releasing it.
            if auto_create_context_name:
                await self._enforce_connector_seat_cap(workspace, workspace_id)
                # Issue #887: a freshly auto-created connector context receives
                # external ingestion, so stamp it 'external' — the authoritative,
                # server-side trust signal that excludes it from behaviour-
                # influencing reads regardless of any client-supplied per-row
                # source_type (survives BYOK key leakage). Scoped to the
                # auto-create path; a bring-your-own existing context is the
                # user's own and is not silently re-tiered. Placed INSIDE the
                # try so a failure here triggers the orphan-context cleanup in
                # the except below (it would otherwise leak a committed context).
                from models.auth import CONTEXT_TRUST_TIER_EXTERNAL, Context

                await self.db.execute(
                    update(Context)
                    .where(Context.id == resolved_context_id)
                    .values(trust_tier=CONTEXT_TRUST_TIER_EXTERNAL)
                )

            existing_resource_pk = await resolve_resource_pk(self.db, workspace_id, resource_id)
            resource_pk = await upsert_resource(
                self.db,
                workspace_id=workspace_id,
                resource_id=resource_id,
                name=display_name or f"{connector_type} connector",
                created_by=user_id,
            )

            existing_connector = await self._get_connector_for_resource(resource_pk)
            # A live context holding the slug makes the row a context's. Read
            # after the upsert: a context given the slug concurrently inserts
            # the same row, so the upsert waits for its commit and this read
            # sees the context (the context paths re-check for a connector the
            # same way).
            from models.auth import Context

            held_by_context = await self.db.scalar(
                select(Context.id)
                .where(
                    Context.workspace_id == workspace_id,
                    Context.resource_id == resource_id,
                    Context.deleted_at.is_(None),
                )
                .limit(1)
            )
            if held_by_context is not None or (
                existing_resource_pk is not None and existing_connector is None
            ):
                raise ConflictError(
                    (
                        f"Resource '{resource_id}' already exists and is not connector-owned. "
                        "Choose a fresh resource_id for this connector."
                    ),
                    resource_pk=str(resource_pk),
                )
            if existing_connector is not None:
                raise ConflictError(
                    f"Resource '{resource_id}' already has a workspace connector.",
                    connector_id=str(existing_connector.id),
                )

            # Issue #910: provision the canonical chat resource schema so the
            # ai-worker's LLM summary (written as ``payload={"text": ...}`` on
            # ingest_event) lands in an indexed fulltext field. Without a schema
            # the indexer's _project_payload skips the summary entirely (lost
            # from search), and schema registration is owner/UI-only so the
            # worker can't self-bootstrap one.
            await self._ensure_chat_resource_schema(resource_pk, resource_id)

            connector = WorkspaceConnector(
                resource_pk=resource_pk,
                workspace_id=workspace_id,
                connector_type=connector_type,
                app_key=app_key,
                context_id=resolved_context_id,
                locale=locale,
                channel_ids=channel_ids,
                external_team_id=external_team_id,
                pii_guardrail_config=pii_guardrail_config,
                runtime_config=normalized_runtime_config,
                litellm_virtual_key_id=litellm_virtual_key_id,
                virtual_key_valid_until=virtual_key_valid_until,
                created_by=user_id,
            )
            connector.set_oauth_tokens(oauth_tokens)
            connector.set_llm_config(llm_config)
            self.db.add(connector)
            await self.db.flush()

            # Mint the workspace-scoped KMC write key (path a) when this connector
            # has a write-target context. Stored Fernet-encrypted on the connector
            # so the worker config endpoint can return it on every fetch.
            plaintext_kmc_api_key: str | None = None
            kmc_api_key_name: str | None = None
            if resolved_context_id is not None:
                from auth.api_keys import APIKeyManager

                plaintext_kmc_api_key, kmc_key_row = await APIKeyManager(self.db).create_key(
                    name=connector_key_name(connector.id),
                    user_id=user_id,
                    workspace_id=workspace_id,
                    connector_id=connector.id,  # #1952: the FK is the link
                )
                kmc_api_key_name = kmc_key_row.name
                connector.set_kmc_api_key(plaintext_kmc_api_key)
                # #1537: the key now expires by default, and the worker config
                # endpoint's expiry warning reads only this connector column —
                # mirror the row's expires_at exactly as rotate_kmc_key does so
                # the two never drift.
                connector.kmc_api_key_expires_at = kmc_key_row.expires_at
                await self.db.flush()

            plaintext_token, token_record = await ResourceTokenManager(self.db).create_token(
                resource_id=resource_id,
                resource_pk=resource_pk,
                workspace_id=workspace_id,
                description=f"Connector token for {connector_type}:{connector.id}",
                actor_user_id=user_id,
                quota_events_per_hour=quota_events_per_hour,
                created_by=user_id,
            )
            # #895: capture the one-time resource-token plaintext encrypted on
            # the connector so the worker config endpoint can return it for the
            # resource-ingest write path. resource_tokens only stores the hash.
            # Guarded by context (mirrors the kmc key): the worker config
            # endpoint 404s without a write-target context, so a context-less
            # connector is never worker-usable and need not store the token.
            if resolved_context_id is not None:
                connector.set_resource_token(plaintext_token)
                await self.db.flush()
        except Exception:
            # Delete the committed auto-created context so it is not orphaned.
            if auto_created_context_id is not None:
                await self._delete_orphan_context(auto_created_context_id)
            raise

        # #1350 review: initial runtime controls set at provisioning must be
        # auditable too — otherwise the changed-fields contract is bypassable
        # by setting values at creation instead of via PATCH. Names of the
        # fields that diverge from defaults only, never values.
        runtime_fields: list[str] = []
        if normalized_runtime_config is not None:
            from models.worker_runtime import WorkerRuntimeConfig as _WRC

            _defaults = _WRC().model_dump(mode="json")
            runtime_fields = sorted(
                key
                for key in _flatten_runtime_fields(normalized_runtime_config)
                if _runtime_field(normalized_runtime_config, key) != _runtime_field(_defaults, key)
            )

        logger.info(
            "workspace_connector_provisioned",
            connector_id=str(connector.id),
            connector_type=connector_type,
            resource_id=resource_id,
            resource_pk=str(resource_pk),
            workspace_id=str(workspace_id),
            user_id=user_id,
            runtime_fields=runtime_fields,
        )

        from services.operation_history_writer import record_operation

        record_operation(
            self.db,
            operation="integration.created",
            actor_user_id=user_id,
            workspace_id=workspace_id,
            context_id=connector.context_id,
            target_id=connector.id,
            event_key=f"connector-created:{connector.id}",
        )
        return ConnectorProvisioningResult(
            connector=connector,
            token=token_record,
            plaintext_token=plaintext_token,
            resource_id=resource_id,
            resource_pk=resource_pk,
            context_id=resolved_context_id,
            plaintext_kmc_api_key=plaintext_kmc_api_key,
            kmc_api_key_name=kmc_api_key_name,
        )

    async def _resolve_context(
        self,
        *,
        workspace: Workspace,
        user_id: str,
        context_id: UUID | None,
        auto_create_context_name: str | None,
    ) -> UUID | None:
        """Resolve the write-target context for a connector.

        ``context_id`` selects an existing workspace context (verified to belong
        to the workspace); ``auto_create_context_name`` creates a fresh private
        context. Returns ``None`` when neither is given (legacy path).

        Auto-created contexts are attributed to the workspace owner
        (``created_by=workspace.owner_user_id``) so the private-context
        owner-only rule in ``ContextService`` is satisfied even when the acting
        principal is a workspace admin (the endpoint admits both).
        """
        if context_id is not None and auto_create_context_name:
            raise ValidationError(
                "Provide either context_id or auto_create_context_name, not both.",
                field="context_id",
            )
        if context_id is not None:
            from models.auth import Context

            result = await self.db.execute(
                select(Context).where(
                    Context.id == context_id,
                    Context.workspace_id == workspace.id,
                    # A soft-deleted context is the same NotFound as an
                    # unknown one: the write path refuses it anyway.
                    Context.deleted_at.is_(None),
                )
            )
            if result.scalar_one_or_none() is None:
                raise NotFoundException("Context", str(context_id))
            # #3091: a context that stores conversation turns (or still holds
            # stored turns) is never a connector's write target.
            from services.turn_store import refuse_if_turns

            await refuse_if_turns(self.db, context_id)
            # #3245: a connector's write target is not private: Sleep's lane
            # picks go back in this transaction.
            from services import lane_picks

            await lane_picks.withdraw(self.db, context_id, cause=lane_picks.CAUSE_NOT_PRIVATE)
            return context_id
        if auto_create_context_name:
            from services.context_service import ContextService

            context = await ContextService(self.db).create_context(
                workspace_id=workspace.id,
                name=auto_create_context_name,
                created_by=workspace.owner_user_id,
                actor_user_id=user_id,
            )
            return context.id
        return None

    @staticmethod
    def _validate_inputs(
        connector_type: str,
        resource_id: str,
        quota_events_per_hour: int,
    ) -> None:
        if connector_type not in CONNECTOR_TYPES:
            raise ValidationError(
                "connector_type must be one of: slack, discord, teams",
                field="connector_type",
            )
        if not is_valid_resource_id(resource_id):
            raise ValidationError(
                "resource_id must be lowercase alphanumeric with hyphen/underscore only",
                field="resource_id",
            )
        if quota_events_per_hour < 1 or quota_events_per_hour > 10000:
            raise ValidationError(
                "quota_events_per_hour must be between 1 and 10000",
                field="quota_events_per_hour",
            )

    async def _delete_orphan_context(self, context_id: UUID) -> None:
        """Hard-delete a context that was committed before a provisioning failure.

        ContextService.create_context() issues its own db.commit(), so the context
        row is durable before provision_connector finishes. If the seat-cap check
        subsequently fails, the already-committed context must be deleted explicitly
        — the route-layer rollback cannot undo a prior commit. Uses a new session
        connection via a raw Core DELETE so it commits independently.
        """
        from models.auth import Context

        try:
            # Roll back any half-applied work (e.g. a connector INSERT that hit a
            # UNIQUE violation at flush) so the session is clean before we delete
            # the already-committed context in its own transaction.
            await self.db.rollback()
            await self.db.execute(delete(Context).where(Context.id == context_id))
            await self.db.commit()
            logger.info("orphan_context_cleaned_up", context_id=str(context_id))
        except Exception:
            logger.error(
                "orphan_context_cleanup_failed",
                context_id=str(context_id),
                note="Manual cleanup required for orphaned context",
            )

    async def _get_workspace(self, workspace_id: UUID) -> Workspace:
        result = await self.db.execute(select(Workspace).where(Workspace.id == workspace_id))
        workspace = result.scalar_one_or_none()
        if workspace is None:
            raise NotFoundException("Workspace", str(workspace_id))
        return workspace

    @staticmethod
    def _enforce_connector_feature(workspace: Workspace) -> None:
        """CREATE-only "may create" gate (#1551): connectors are an XL feature.

        Runs before the seat cap, the advisory lock and any write. The seat
        cap stays as the second gate for tiers that have the feature — M/L
        keep positive caps so connectors they already own are still listed,
        re-configured, dispatched and ingested; none of those paths call this.
        """
        if not has_feature(workspace.plan_name, "connectors"):
            raise FeatureNotAvailableError.for_feature(workspace.plan_name, "connectors")

    @staticmethod
    def _raise_seat_cap(
        max_connectors: int,
        active_connectors: int,
        plan_name: str | None = None,
        *,
        bonus: int = 0,
    ) -> None:
        """Refuse the provision at the seat cap.

        #3111: the upgrade hint is the first higher tier whose seats, with the
        kept ``addon_connector_bonus`` (``bonus``), hold one more connector.

        #1644: the code (``CONNECTOR-001``) and the status (403) are a
        documented contract with existing clients and do not move; the
        refusal gains the shared quota details block instead, so a client
        reads it the same way it reads every other cap.
        """
        raise MemoryCloudException(
            (
                f"Connector seat limit reached. Your plan allows {max_connectors} connector(s). "
                "Remove a connector that is no longer used to add another."
            ),
            status_code=403,
            error_code="CONNECTOR-001",
            **quota_gate_details(
                plan_name,
                "connectors",
                current=active_connectors,
                limit=max_connectors,
                required_plan=upgrade_tier_holding(
                    "max_connectors", plan_name, active_connectors + 1, bonus=bonus
                ),
                feature="connectors",
            ),
            # #1644: the legacy names stay beside the canonical counts.
            max_connectors=max_connectors,
            active_connectors=active_connectors,
        )

    async def _count_active_connectors(self, workspace_id: UUID) -> int:
        result = await self.db.execute(
            select(func.count(WorkspaceConnector.id)).where(
                WorkspaceConnector.workspace_id == workspace_id
            )
        )
        return result.scalar() or 0

    async def _check_seat_cap_available(self, workspace: Workspace, workspace_id: UUID) -> None:
        """Non-locking seat-cap pre-check.

        Used on the auto-create-context path BEFORE creating (committing) a
        context, so a plainly-full cap is rejected without leaving an orphan
        context behind. The authoritative locked re-check
        (``_enforce_connector_seat_cap``) still runs afterwards to close the
        TOCTOU race.
        """
        max_connectors = workspace.effective_max_connectors
        if max_connectors <= 0:
            self._raise_seat_cap(
                max_connectors, 0, workspace.plan_name, bonus=workspace.addon_connector_bonus
            )
        active_count = await self._count_active_connectors(workspace_id)
        if active_count >= max_connectors:
            self._raise_seat_cap(
                max_connectors,
                active_count,
                workspace.plan_name,
                bonus=workspace.addon_connector_bonus,
            )

    async def _enforce_connector_seat_cap(self, workspace: Workspace, workspace_id: UUID) -> None:
        max_connectors = workspace.effective_max_connectors

        # Zero-cap plans (Free: max_connectors == 0) can never provision, so deny
        # deterministically WITHOUT taking the advisory lock. Acquiring it first
        # would let lock contention / lock_timeout turn this guaranteed 403
        # (CONNECTOR-001) into a retriable 503 (CONNECTOR-002) for a request that
        # can never succeed — and waste a lock + count round-trip (PR #860 review).
        if max_connectors <= 0:
            self._raise_seat_cap(
                max_connectors, 0, workspace.plan_name, bonus=workspace.addon_connector_bonus
            )

        # Issue #857: for a positive cap, acquire a per-workspace
        # ``pg_advisory_xact_lock`` before the count read so two concurrent
        # provisions for the last seat cannot both observe ``count < cap`` and
        # both insert (TOCTOU over-provision). The lock is xact-scoped, so the
        # caller's transaction — which extends from this gate through
        # ``db.flush()`` of the new connector — keeps the serialization across
        # the read-then-write. Mirrors the workspace-create cap (#677,
        # ``quota_service.py``) and the admin-bonus path (``admin.py``).
        await self._acquire_connector_seat_lock(workspace_id)

        active_count = await self._count_active_connectors(workspace_id)
        if active_count >= max_connectors:
            self._raise_seat_cap(
                max_connectors,
                active_count,
                workspace.plan_name,
                bonus=workspace.addon_connector_bonus,
            )

    async def _acquire_connector_seat_lock(self, workspace_id: UUID) -> None:
        """Take the per-workspace advisory lock guarding seat-cap enforcement.

        Unlike the workspace-creation cap (#677), connector seat-cap is always
        enforced — there is no log-only rollout flag — so the lock-error policy
        is unconditionally **fail-closed**: a lock-acquire failure denies the
        provision rather than letting it through.

        ``SET LOCAL lock_timeout = '5s'`` bounds the wait so a pathologically
        long peer transaction cannot stall the worker indefinitely. On SQLSTATE
        ``55P03`` (``lock_not_available``) we rollback the poisoned session and
        raise a retriable 503; any other DB error propagates after rollback. The
        reset to ``'0'`` after a successful acquire keeps the 5s timeout from
        bleeding into the subsequent count SELECT, connector INSERT, and token
        mint that share this transaction.

        ``hashtextextended(:key, 0)`` returns the 64-bit hash matching the
        bigint signature of single-key ``pg_advisory_xact_lock``; 32-bit
        ``hashtext`` would collide at ~65k workspaces and block unrelated
        tenants (PR #686 loop 4).
        """
        await self._acquire_xact_lock(
            f"connector_seat:{workspace_id}",
            timeout_event="connector_seat_lock_timeout",
            message="Connector seat lock unavailable; please retry.",
            error_code="CONNECTOR-002",
            workspace_id=str(workspace_id),
        )

    async def _acquire_xact_lock(
        self,
        lock_key: str,
        *,
        timeout_event: str,
        message: str,
        error_code: str,
        **log_fields: str,
    ) -> None:
        """Take a transaction-scoped advisory lock, waiting at most 5 s.

        On SQLSTATE ``55P03`` (``lock_not_available``) the poisoned session is
        rolled back and a retriable 503 ``error_code`` raised; any other DB
        error propagates after rollback. The timeout is reset to ``'0'`` after
        a successful acquire so it does not bleed into the rest of the
        transaction (see ``_acquire_connector_seat_lock``).
        """
        await self.db.execute(text("SET LOCAL lock_timeout = '5s'"))
        try:
            await self.db.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))").bindparams(
                    key=lock_key
                )
            )
        except DBAPIError as exc:
            sqlstate = getattr(exc.orig, "sqlstate", None) or getattr(exc.orig, "pgcode", None)
            # The session is poisoned until rollback — issue it before raising
            # so the next request on this session starts clean.
            await self.db.rollback()
            if sqlstate == "55P03":
                logger.warning(timeout_event, **log_fields)
                raise MemoryCloudException(
                    message,
                    status_code=503,
                    error_code=error_code,
                ) from exc
            raise
        # Reset is on the success path only; on failure the rollback above has
        # already cleared the SET LOCAL along with the rest of the transaction.
        await self.db.execute(text("SET LOCAL lock_timeout = '0'"))

    async def _live_workspace_owner(self, workspace_id: UUID) -> str:
        """The workspace's owner, with their ``users`` row share-locked (#2305).

        A key minted for the owner on someone else's behalf (the rotate heal,
        or a rotation whose key owner left the workspace) must not land under
        an owner whose erasure is in flight: the erasure takes the ``users``
        row FOR UPDATE first (``revoke_oauth_grants``, #1738), so this waits
        for it. A row gone after the wait is an erased owner — retry, and the
        read then finds the workspace's new owner.
        """
        from models.auth import User

        owner_user_id = (
            await self.db.execute(
                select(Workspace.owner_user_id).where(Workspace.id == workspace_id)
            )
        ).scalar_one()
        locked = (
            await self.db.execute(
                select(User.user_id)
                .where(User.user_id == owner_user_id)
                .with_for_update(read=True, key_share=True)
            )
        ).first()
        if locked is None:
            raise ValidationError(
                "The workspace owner's account is being erased; retry the rotation"
            )
        return owner_user_id

    async def list_connectors(self, workspace_id: UUID) -> list[ConnectorListItem]:
        """Return all connectors for a workspace, newest first.

        Each row is paired with its public ``resource_id`` slug via a single
        JOIN on ``resources`` (no per-row lookup / N+1), so the surface exposes
        the slug instead of the internal ``resource_pk`` DB key (#991). The
        human-readable identity for the list row rides the same query (#1389):
        ``display_name`` from the resource's label and ``context_name`` from
        the write-target context (outer join — context_id is nullable).
        """
        from models.auth import Context

        result = await self.db.execute(
            select(
                WorkspaceConnector,
                Resource.resource_id,
                Resource.name,
                # NULL-only fallback (service-layer coalesce precedent):
                # an empty-string display_name stays authoritative.
                func.coalesce(Context.display_name, Context.name),
            )
            .join(Resource, WorkspaceConnector.resource_pk == Resource.id)
            .outerjoin(Context, WorkspaceConnector.context_id == Context.id)
            .where(WorkspaceConnector.workspace_id == workspace_id)
            .order_by(WorkspaceConnector.created_at.desc())
        )
        rows = result.all()
        bound_contexts = [c.context_id for c, _, _, _ in rows if c.context_id is not None]
        activity = await self._ingest_activity(workspace_id, set(bound_contexts))
        # #1449 review: two connectors may write to the SAME context, and the
        # aggregate cannot tell their memories apart — a broken connector would
        # then read as healthy off its sibling's traffic, which is the exact
        # masking this feature exists to remove. Attributing by the memory's
        # ``resource_id`` instead would fix that but introduces the opposite
        # failure: connectors on the legacy kmc/remember fallback write no
        # ``details.resource_id`` at all (#895) and would report a false zero.
        # Under-reporting is a false alarm; over-reporting hides an outage — so
        # keep the never-under-reporting key and mark the ambiguity instead.
        shared = {ctx for ctx in bound_contexts if bound_contexts.count(ctx) > 1}
        # #1759: every connector's routes in one more query.
        views = await route_views(self.db, [(c.id, workspace_id) for c, _, _, _ in rows])
        items: list[ConnectorListItem] = []
        for connector, resource_id, resource_name, context_name in rows:
            last_memory_at, memories_last_7d = (
                activity.get(connector.context_id, (None, 0))
                if connector.context_id is not None
                else (None, 0)
            )
            items.append(
                ConnectorListItem(
                    connector=connector,
                    resource_id=resource_id,
                    display_name=resource_name,
                    context_name=context_name,
                    last_memory_at=last_memory_at,
                    memories_last_7d=memories_last_7d,
                    ingest_context_shared=connector.context_id in shared,
                    channel_routes=views.get(connector.id, []),
                    unrouted_private_channels=effective_unrouted(
                        connector.unrouted_private_channels
                    ),
                )
            )
        return items

    async def _ingest_activity(
        self, workspace_id: UUID, context_ids: set[UUID]
    ) -> dict[UUID, tuple[datetime | None, int]]:
        """Last write + 7-day write count per context (#1449).

        One grouped aggregate for the whole list — never per row. Contexts that
        have never been written to are simply absent from the result; the caller
        renders that as "no writes yet", not as an error (a low-traffic tenant
        legitimately has none, and a permanently-red row gets ignored exactly
        like a permanently-firing alert).

        ``workspace_id`` is redundant with ``context_id`` but kept as
        defence-in-depth: it stops a drifted context row from leaking another
        tenant's counts into this workspace's list. It also lets Postgres use
        the partial ``idx_memories_ws_ctx`` (workspace_id, context_id) WHERE
        deleted_at IS NULL index.

        Soft-deleted memories are excluded deliberately (review): a memory
        written and later deleted did prove the pipeline worked, so counting it
        would be defensible — but the two errors are not symmetric. Excluding
        can only make a working connector look quieter than it is (a false
        alarm the operator investigates); including could keep a row looking
        fresh off memories that are gone, which is the outage-masking direction
        this feature exists to remove.

        Cost note: the partial index narrows to the right rows, but
        ``max(created_at)`` still visits all of them. A context with millions of
        live memories makes this page slower; a covering index on
        (workspace_id, context_id, created_at) is the follow-up if that shows up.
        """
        if not context_ids:
            return {}

        from models.memory import Memory

        cutoff = utcnow() - timedelta(days=7)
        result = await self.db.execute(
            select(
                Memory.context_id,
                func.max(Memory.created_at),
                # COUNT over a CASE, not a WHERE: the same scan yields both the
                # all-time last write and the recent count.
                func.count(case((Memory.created_at >= cutoff, 1))),
            )
            .where(
                Memory.workspace_id == workspace_id,
                Memory.context_id.in_(context_ids),
                Memory.deleted_at.is_(None),
            )
            .group_by(Memory.context_id)
        )
        return {
            context_id: (last_write, recent or 0)
            for context_id, last_write, recent in result.all()
            if context_id is not None
        }

    async def _assert_team_unclaimed(
        self,
        *,
        workspace_id: UUID,
        connector_type: str,
        app_key: str,
        external_team_id: str,
    ) -> None:
        """Reject binding a platform team that is already claimed.

        Two layers (#1360): the app-qualified exact match keeps one
        connector per ``(type, app_key, team)`` anywhere, and the
        cross-tenant guard blocks a team bound to ANOTHER workspace from
        being pre-bound here under a *different* ``app_key`` — the #1315
        app-qualification would otherwise let a second tenant route that
        team's future events to a workspace its owner never authorized.
        Same-workspace multi-app stays allowed (one tenant, several
        platform apps).

        #1753: both are ``RES-002`` / 409 with a ``details.reason``. A team
        already connected in THIS workspace is
        ``connector_team_connected_here`` and names that connector (the caller
        can list it anyway). A team held by ANY other workspace — same app or
        not — is ``connector_team_connected_elsewhere`` with one fixed message
        and no other details: no id, name or owner of the other tenant, and
        no echo of the team id. No cross-tenant disclosure beyond the conflict
        itself.
        """
        # Serialize concurrent claims on the same (type, team): the
        # cross-tenant arm below is a read-then-write check with NO unique
        # backstop (the index is app_key-qualified), so two workspaces
        # racing under different app_keys would both pass the SELECT. The
        # xact-scoped advisory lock holds until commit — same pattern as
        # the seat-cap lock.
        await self.db.execute(
            select(
                func.pg_advisory_xact_lock(
                    func.hashtext(f"wct:{connector_type}:{external_team_id}")
                )
            )
        )
        existing_team = await self.get_connector_for_dispatch(
            connector_type=connector_type,
            external_team_id=external_team_id,
            app_key=app_key,
        )
        if existing_team is not None:
            # #1753: split arm (a) by workspace. The caller's own connector is
            # named (they can list it anyway); a same-app connector in another
            # workspace answers exactly like the cross-tenant arm below, and
            # nothing of that tenant is read.
            if existing_team.workspace_id == workspace_id:
                display_name = (
                    await self.db.execute(
                        select(Resource.name).where(
                            Resource.id == existing_team.resource_pk,
                            Resource.workspace_id == workspace_id,
                        )
                    )
                ).scalar_one_or_none()
                raise ConnectorTeamConnectedHereError(
                    connector_type=connector_type,
                    connector_id=existing_team.id,
                    display_name=display_name,
                )
            raise ConnectorTeamConnectedElsewhereError(connector_type=connector_type)
        other_tenant = (
            await self.db.execute(
                select(WorkspaceConnector.id)
                .where(
                    WorkspaceConnector.connector_type == connector_type,
                    WorkspaceConnector.external_team_id == external_team_id,
                    WorkspaceConnector.workspace_id != workspace_id,
                )
                .limit(1)
            )
        ).scalar_one_or_none()
        if other_tenant is not None:
            raise ConnectorTeamConnectedElsewhereError(connector_type=connector_type)

    async def get_connector(
        self, workspace_id: UUID, connector_id: UUID
    ) -> WorkspaceConnector | None:
        """Read-only workspace-predicated connector lookup (no row lock) (#1391).

        Mirrors the settings-PATCH authorization invariant — a connector from
        another workspace is indistinguishable from a missing one, so both
        return ``None`` and the caller raises a uniform 404 (no cross-tenant
        existence oracle). Unlike ``_get_connector_for_update`` this takes no
        ``SELECT FOR UPDATE`` because the channel-list endpoint is read-only and
        cannot mutate connector state.
        """
        result = await self.db.execute(
            select(WorkspaceConnector).where(
                WorkspaceConnector.id == connector_id,
                WorkspaceConnector.workspace_id == workspace_id,
            )
        )
        return result.scalar_one_or_none()

    async def refresh_slack_bot_token(
        self,
        workspace_id: UUID,
        connector_id: UUID,
        bot_token: str,
        *,
        actor_user_id: str | None = None,
    ) -> bool:
        """Store a fresh Slack install's bot token on an existing connector (#1880).

        Called when an OAuth install lands on a Slack workspace this workspace
        already has a connector for: creating a second connector is refused,
        but the install may carry a new bot token (app removed and
        reinstalled, token revoked), and keeping the old one would leave the
        connector dead with delete-and-recreate as the only repair.

        Only ``bot_token`` is replaced; the rest of the encrypted bundle is
        the connector's own. ``config_version`` is bumped when the token
        changed so the worker refetches its config; an unchanged token (a
        re-consent that only widened the grant) writes nothing.

        The lookup carries the workspace predicate and is Slack-only, so a
        connector of another workspace or platform is never written. The
        caller owns the commit.

        Returns:
            ``True`` when the connector now holds ``bot_token``; ``False``
            when there is no such Slack connector in this workspace.
        """
        result = await self.db.execute(
            select(WorkspaceConnector)
            .where(
                WorkspaceConnector.id == connector_id,
                WorkspaceConnector.workspace_id == workspace_id,
                WorkspaceConnector.connector_type == "slack",
            )
            .with_for_update()
        )
        connector = result.scalar_one_or_none()
        if connector is None:
            return False
        tokens = dict(connector.get_oauth_tokens() or {})
        if tokens.get("bot_token") == bot_token:
            return True
        tokens["bot_token"] = bot_token
        connector.set_oauth_tokens(tokens)
        connector.config_version += 1
        from services.operation_history_writer import record_operation

        record_operation(
            self.db,
            operation="integration.updated",
            actor_user_id=actor_user_id,
            workspace_id=workspace_id,
            context_id=connector.context_id,
            target_id=connector.id,
            changed_fields=["credential"],
            event_key=f"connector-update:{connector.id}:{connector.config_version}",
        )
        await self.db.flush()
        logger.info(
            "workspace_connector_slack_bot_token_refreshed",
            connector_id=str(connector.id),
            workspace_id=str(workspace_id),
            config_version=connector.config_version,
        )
        return True

    async def get_connector_for_dispatch(
        self, connector_type: str, external_team_id: str, app_key: str = "default"
    ) -> WorkspaceConnector | None:
        """Resolve the connector serving an app-qualified platform team."""
        result = await self.db.execute(
            select(WorkspaceConnector)
            .where(
                WorkspaceConnector.connector_type == connector_type,
                WorkspaceConnector.app_key == app_key,
                WorkspaceConnector.external_team_id == external_team_id,
            )
            .limit(1)
        )
        return result.scalar_one_or_none()

    async def delete_connector(
        self, workspace_id: UUID, connector_id: UUID, *, actor_user_id: str | None = None
    ) -> bool:
        """Delete a connector: drop its resource, and with it its KMC write key.

        Deletes the owning ``resources`` row; CASCADE removes the connector,
        its resource token and — through ``api_keys.connector_id`` (#1952) —
        its KMC write key row, so the worker's next verify finds no key (401)
        and its next config fetch finds no connector. A key named after the
        connector but not linked to it — minted by the previous image while it
        still served after the f13 backfill (blue-green or rollback window) —
        cannot be reached by the cascade, so it is revoked by name first. The
        write-target context is intentionally preserved (it holds user data).
        Returns ``False`` if no matching connector exists in the workspace.
        """
        from models.auth import APIKey
        from models.resource import Resource
        from utils.datetime import utcnow

        result = await self.db.execute(
            select(WorkspaceConnector).where(
                WorkspaceConnector.id == connector_id,
                WorkspaceConnector.workspace_id == workspace_id,
            )
        )
        connector = result.scalar_one_or_none()
        if connector is None:
            return False

        from services.operation_history_writer import record_operation

        record_operation(
            self.db,
            operation="integration.deleted",
            actor_user_id=actor_user_id,
            workspace_id=workspace_id,
            context_id=connector.context_id,
            target_id=connector.id,
            event_key=f"connector-deleted:{connector.id}",
        )
        # #1952: only unlinked rows — linked ones go with the cascade below.
        await self.db.execute(
            update(APIKey)
            .where(
                APIKey.workspace_id == workspace_id,
                APIKey.connector_id.is_(None),
                APIKey.name == connector_key_name(connector_id),
                APIKey.revoked_at.is_(None),
            )
            .values(revoked_at=utcnow())
        )
        await self.db.execute(delete(Resource).where(Resource.id == connector.resource_pk))
        return True

    async def update_runtime_config(
        self,
        *,
        workspace_id: UUID,
        connector_id: UUID,
        runtime_config: dict[str, Any] | None,
        user_id: str,
        expected_config_version: int | None = None,
    ) -> ConnectorRuntimeUpdateResult:
        """Replace (or clear) normalized tenant controls and bump the revision.

        The workspace predicate and row lock are part of the authorization and
        monotonic-revision contract: a connector from another workspace is
        indistinguishable from a missing connector, and concurrent updates
        cannot lose a revision increment.

        ``runtime_config=None`` clears the stored block back to NULL — the
        "worker built-in defaults" state existing rows start in — so a tuned
        connector is not a one-way door (#1350 review). The full-document
        replacement semantics make lost updates possible from stale readers,
        so callers can pass ``expected_config_version`` (the version their
        snapshot came from) to fail the write with ConflictError instead of
        silently reverting a concurrent change.
        """
        connector = await self._get_connector_for_update(
            workspace_id, connector_id, expected_config_version
        )

        from models.worker_runtime import WorkerRuntimeConfig

        normalized_runtime_config = (
            None
            if runtime_config is None
            else WorkerRuntimeConfig.model_validate(runtime_config).model_dump(mode="json")
        )
        # from_stored (lenient) for the previous side: a drifted stored doc
        # must never make the repair PATCH itself 500 (#1350 review).
        previous = (
            WorkerRuntimeConfig.from_stored(connector.runtime_config) or WorkerRuntimeConfig()
        ).model_dump(mode="json")
        # Diff against effective values: clearing shows the fields returning
        # to worker defaults.
        effective_new = (
            normalized_runtime_config
            if normalized_runtime_config is not None
            else WorkerRuntimeConfig().model_dump(mode="json")
        )
        changed_fields = sorted(
            key
            for key in _flatten_runtime_fields(previous) | _flatten_runtime_fields(effective_new)
            if _runtime_field(previous, key) != _runtime_field(effective_new, key)
        )
        connector.runtime_config = normalized_runtime_config
        from services.operation_history_writer import record_operation

        if changed_fields:
            record_operation(
                self.db,
                operation="integration.updated",
                actor_user_id=user_id,
                workspace_id=workspace_id,
                context_id=connector.context_id,
                target_id=connector.id,
                changed_fields=["runtime"],
                event_key=f"connector-update:{connector.id}:{connector.config_version + 1}",
            )
        connector.config_version += 1
        await self.db.flush()

        logger.info(
            "workspace_connector_runtime_updated",
            connector_id=str(connector_id),
            workspace_id=str(workspace_id),
            updated_by=user_id,
            changed_fields=changed_fields,
            cleared=normalized_runtime_config is None,
            config_version=connector.config_version,
        )
        return ConnectorRuntimeUpdateResult(
            runtime_config=normalized_runtime_config,
            config_version=connector.config_version,
        )

    async def _get_connector_for_update(
        self,
        workspace_id: UUID,
        connector_id: UUID,
        expected_config_version: int | None,
    ) -> WorkspaceConnector:
        """Lock and version-check a connector for an admin update.

        Shared by the runtime and settings PATCH paths so the authorization
        invariant (workspace predicate — a cross-tenant connector is
        indistinguishable from a missing one) and the optimistic-lock
        contract cannot drift between them.

        Raises:
            NotFoundException: unknown or cross-workspace connector.
            ConflictError: stale ``expected_config_version``.
        """
        result = await self.db.execute(
            select(WorkspaceConnector)
            .where(
                WorkspaceConnector.id == connector_id,
                WorkspaceConnector.workspace_id == workspace_id,
            )
            .with_for_update()
        )
        connector = result.scalar_one_or_none()
        if connector is None:
            raise NotFoundException("Connector", str(connector_id))
        if (
            expected_config_version is not None
            and connector.config_version != expected_config_version
        ):
            raise ConflictError(
                f"Connector config_version is {connector.config_version}, "
                f"expected {expected_config_version} — reload and retry."
            )
        return connector

    @staticmethod
    def _validate_llm_config(config: dict[str, Any] | None) -> None:
        """Reject an LLM bundle that could never vend (#1376 review).

        The vend hands the bundle to the worker verbatim, so a junk dict
        stored here reads as ``llm_config_present=true`` in the admin UI
        while the tenant stays un-vendable. ``provider`` and ``model`` are
        the universal minimum; ``api_key`` is intentionally NOT required
        (provider-dependent — e.g. local ollama has none) and extra keys
        pass through opaquely.
        """
        if config is None:
            return
        if not all(
            isinstance(config.get(key), str) and config[key].strip()
            for key in ("provider", "model")
        ):
            raise ValidationError(
                "llm_config requires non-empty string 'provider' and 'model' "
                "(api_key and extra keys are provider-dependent); pass null to clear",
                field="llm_config",
            )

    @staticmethod
    def _validate_channel_ids(channel_ids: list[Any] | None) -> None:
        """Reject a channel_ids list that could never vend cleanly (#1376).

        Shared by CREATE (``provision_connector``) and PATCH
        (``update_connector_settings``) so a connector can never be *born* via
        CREATE in a shape PATCH refuses to produce — and so non-string/oversized
        ids never reach ``GET /workers/config`` and the worker contract.
        ``None`` is the canonical "no channels" state and is allowed; the only
        other valid shape is a non-empty list of non-blank id strings.
        """
        if channel_ids is None:
            return
        if (
            not channel_ids
            or len(channel_ids) > _MAX_CHANNEL_IDS
            or not all(
                isinstance(cid, str) and cid.strip() and len(cid) <= _MAX_CHANNEL_ID_CHARS
                for cid in channel_ids
            )
        ):
            raise ValidationError(
                "channel_ids must be a non-empty list of non-blank channel "
                f"id strings (max {_MAX_CHANNEL_IDS} ids, "
                f"{_MAX_CHANNEL_ID_CHARS} chars each); pass null to clear",
                field="channel_ids",
            )

    @staticmethod
    def _validate_pii_guardrail_update(raw: Any) -> dict[str, Any]:
        """Validate a settings-PATCH ``pii_guardrail_config`` (#2971).

        Same schema, message and field as the create path (#866). An explicit
        null is refused: stored null means "never configured", and masking is
        turned off with ``enabled: false``.
        """
        from models.schemas import validate_pii_guardrail_config

        if raw is None:
            raise ValidationError(
                "pii_guardrail_config cannot be null; send enabled=false to turn masking off",
                field="pii_guardrail_config",
            )
        try:
            # Not None: ``raw`` is not None, and the validator passes only None through.
            return cast(dict[str, Any], validate_pii_guardrail_config(raw))
        except ValueError as ve:
            raise ValidationError(str(ve), field="pii_guardrail_config") from ve

    async def update_connector_settings(
        self,
        *,
        workspace_id: UUID,
        connector_id: UUID,
        user_id: str,
        expected_config_version: int | None = None,
        channel_ids: list[Any] | None = _UNSET,
        litellm_virtual_key_id: str | None = _UNSET,
        llm_config: dict[str, Any] | None = _UNSET,
        locale: str | None = _UNSET,
        context_id: UUID | None = _UNSET,
        channel_routes: list[Any] | None = _UNSET,
        unrouted_private_channels: str | None = _UNSET,
        pii_guardrail_config: dict[str, Any] | None = _UNSET,
    ) -> ConnectorSettingsUpdateResult:
        """PATCH-update connector vend settings (#1376, #1428, #1759).

        Fields left at ``_UNSET`` are untouched; an explicit ``None`` clears.
        Repairs UI-created connectors born un-vendable (the create endpoint is
        the only other writer of these columns) and re-points the write-target
        ``context_id`` in place (#1428) — the CREATE path was previously the
        only writer of the binding, so changing where an already-registered
        Slack team writes meant delete→recreate. Shares the runtime PATCH's
        contract: workspace-predicated ``SELECT FOR UPDATE``, optional
        ``expected_config_version`` optimistic lock (409 on staleness), and a
        ``config_version`` bump so the worker refetches.

        A non-null ``context_id`` must name a live context in the SAME
        workspace (soft-deleted contexts are rejected); an explicit ``None``
        clears the binding back to the legacy no-context state.

        ``channel_routes`` (#1759) replaces the connector's per-channel
        destinations as a whole (``[]`` / ``None`` removes them all);
        ``unrouted_private_channels`` is ``default`` or ``skip`` (never null).
        ``pii_guardrail_config`` (#2971) is validated as on create and replaces
        the stored config; it is never null (``enabled: false`` turns masking
        off). The ``config_version`` bump makes the worker's next config poll
        return it, so it applies to content ingested after that poll.
        Where ``CONNECTOR_CHANNEL_ROUTING_ENABLED`` is off, only clearing is
        accepted. Each ``route`` destination must be a live context of this
        workspace the CALLER can read (otherwise the uniform "Context"
        NotFound) and one the connector key's OWNER may write (the write path's
        own check, otherwise a ValidationError naming the channel).

        Raises:
            ValidationError: no field provided, malformed ``channel_ids``
                (empty list / blank or non-string ids are rejected so the
                stored "no channels" state has exactly one canonical shape —
                the explicit null the vend already coalesces to ``[]``), an
                un-vendable ``llm_config`` shape, a locale outside the
                worker contract, malformed ``channel_routes`` / switch, routing
                while the deployment flag is off, routes on a connector
                without a write key or default context, or a destination the
                key's owner cannot write.
            NotFoundException: unknown or cross-workspace connector, or a
                ``context_id`` / route destination that is not a live context
                in this workspace the caller can read.
            ConflictError: stale ``expected_config_version``.
        """
        provided_names = sorted(
            name
            for name, value in (
                ("channel_ids", channel_ids),
                ("litellm_virtual_key_id", litellm_virtual_key_id),
                ("llm_config", llm_config),
                ("locale", locale),
                ("context_id", context_id),
                ("channel_routes", channel_routes),
                ("unrouted_private_channels", unrouted_private_channels),
                ("pii_guardrail_config", pii_guardrail_config),
            )
            if value is not _UNSET
        )
        if not provided_names:
            raise ValidationError(
                "Provide at least one of channel_ids, litellm_virtual_key_id, "
                "llm_config, locale, context_id, channel_routes, "
                "unrouted_private_channels, pii_guardrail_config",
                field="body",
            )

        if channel_ids is not _UNSET:
            self._validate_channel_ids(channel_ids)

        if llm_config is not _UNSET:
            self._validate_llm_config(llm_config)

        if locale is not _UNSET:
            from models.worker_runtime import normalize_worker_locale

            try:
                locale = normalize_worker_locale(locale)
            except ValueError as ve:
                raise ValidationError(str(ve), field="locale") from ve

        if pii_guardrail_config is not _UNSET:
            pii_guardrail_config = self._validate_pii_guardrail_update(pii_guardrail_config)

        new_routes: list[ChannelRouteInput] | None = None
        if channel_routes is not _UNSET:
            new_routes = parse_channel_routes(channel_routes)
        if unrouted_private_channels is not _UNSET and (
            unrouted_private_channels not in UNROUTED_VALUES
        ):
            raise ValidationError(
                "unrouted_private_channels must be 'default' or 'skip'",
                field="unrouted_private_channels",
            )
        self._refuse_routing_when_disabled(new_routes, unrouted_private_channels)

        # Re-point validation runs BEFORE the connector row lock so a bad
        # target fails without holding SELECT FOR UPDATE. A cross-workspace or
        # soft-deleted context surfaces as NotFound — no existence disclosure
        # beyond "not a context you can bind here" (#1428).
        if context_id is not _UNSET and context_id is not None:
            from models.auth import Context

            target = (
                await self.db.execute(
                    select(Context.id).where(
                        Context.id == context_id,
                        Context.workspace_id == workspace_id,
                        Context.deleted_at.is_(None),
                    )
                )
            ).scalar_one_or_none()
            if target is None:
                raise NotFoundException("Context", str(context_id))

        # #1759 check 1, before the lock too: each destination the PATCH adds
        # or changes is a live context of this workspace the caller can read.
        # An item identical to a stored row is carried over unchecked: the
        # list is a full replacement, so another admin's route to a context
        # this caller cannot see must not block every later save (it grants
        # nothing — pointing a channel there is a changed item). The stored
        # set is re-read under the lock below.
        stored_unlocked: set[tuple[str, str, UUID | None]] = set()
        if new_routes:
            stored_unlocked = await stored_routes(self.db, connector_id, workspace_id)
            await self._check_route_destinations_readable(
                _changed_routes(new_routes, stored_unlocked), workspace_id, user_id
            )

        # #3091: a context that stores conversation turns (or still holds
        # stored turns) is never a write target: the new default context and
        # every route destination, in ascending id order. Before the connector
        # row lock, so the workspace row is the first row this request locks.
        chosen = {r.context_id for r in new_routes or [] if r.action == ROUTE and r.context_id}
        if context_id is not _UNSET and context_id is not None:
            chosen.add(context_id)
        if chosen:
            from services import lane_picks
            from services.turn_store import refuse_if_turns

            for chosen_id in sorted(chosen, key=str):
                await refuse_if_turns(self.db, chosen_id)
                # #3245: a write target is not private: Sleep's lane picks go
                # back in this transaction.
                await lane_picks.withdraw(self.db, chosen_id, cause=lane_picks.CAUSE_NOT_PRIVATE)

        connector = await self._get_connector_for_update(
            workspace_id, connector_id, expected_config_version
        )

        # A connector created without a context never had its workspace-scoped
        # KMC write key / resource token minted (CREATE only mints them when a
        # write-target context is present). Re-pointing such a connector to a
        # context would set context_id but leave it un-worker-usable — GET
        # /workers/config requires BOTH context_id and the KMC key — so the
        # PATCH would 200 yet silently do nothing. Reject and steer to recreate
        # (#1428). Non-null → non-null re-point is fine: the key is
        # workspace-scoped, not bound to the old context.
        if (
            context_id is not _UNSET
            and context_id is not None
            and not connector.kmc_api_key_encrypted
        ):
            raise ValidationError(
                "This connector has no write credentials (it was created "
                "without a context). Re-create it bound to the target context "
                "instead of re-pointing.",
                field="context_id",
            )

        if new_routes:
            # #1759 check 2 (needs the connector's key): the key's owner may
            # write each destination. Same reasoning as the #1428 guard above
            # for a connector without a key or a default context.
            # A route only the connector's platform can tell is unmatchable
            # (a Slack channel name, a lowercased id) is refused, not stored.
            check_route_channel_ids_for(connector.connector_type, new_routes)
            default_context = connector.context_id if context_id is _UNSET else context_id
            if not connector.kmc_api_key_encrypted or default_context is None:
                raise ValidationError(
                    "This connector has no write credentials or no default context; "
                    "channel routes need both. Re-create it bound to a context first.",
                    field="channel_routes",
                )
            stored_locked = await stored_routes(self.db, connector.id, workspace_id)
            # An item that matched before the lock but no longer does (a
            # concurrent save changed the stored row) is a changed item: it
            # gets the read check it skipped.
            await self._check_route_destinations_readable(
                [
                    r
                    for r in _changed_routes(new_routes, stored_locked)
                    if _route_key(r) in stored_unlocked
                ],
                workspace_id,
                user_id,
            )
            await self._check_route_destinations_writable(
                _changed_routes(new_routes, stored_locked), connector
            )

        llm_changed = False
        if llm_config is not _UNSET:
            try:
                llm_changed = connector.get_llm_config() != llm_config
            except ValueError:
                # Replacing an unreadable old bundle must still repair the
                # connector. Only the field name is recorded, never values.
                llm_changed = True
        settings_changed = llm_changed or any(
            value is not _UNSET and getattr(connector, name) != value
            for name, value in (
                ("channel_ids", channel_ids),
                ("litellm_virtual_key_id", litellm_virtual_key_id),
                ("locale", locale),
                ("context_id", context_id),
            )
        )
        # #2971: recorded under its own field name, not folded into settings.
        pii_changed = (
            pii_guardrail_config is not _UNSET
            and connector.pii_guardrail_config != pii_guardrail_config
        )
        routes_changed = False
        if new_routes is not None:
            routes_changed = await self._replace_channel_routes(
                connector.id, workspace_id, new_routes
            )
        if unrouted_private_channels is not _UNSET:
            if connector.unrouted_private_channels != unrouted_private_channels:
                routes_changed = True
            # Validated above: 'default' or 'skip'.
            connector.unrouted_private_channels = str(unrouted_private_channels)

        if channel_ids is not _UNSET:
            connector.channel_ids = channel_ids
        if litellm_virtual_key_id is not _UNSET:
            connector.litellm_virtual_key_id = litellm_virtual_key_id
        if llm_config is not _UNSET:
            connector.set_llm_config(llm_config)
        if locale is not _UNSET:
            connector.locale = locale
        if pii_guardrail_config is not _UNSET:
            connector.pii_guardrail_config = pii_guardrail_config
        from services.operation_history_writer import record_operation

        # Keep the old boundary on a rebind/unbind; otherwise a private
        # connector's actor and identifier would become workspace-wide.
        history_context_id = connector.context_id
        if context_id is not _UNSET:
            connector.context_id = context_id
            if context_id is not None and context_id != history_context_id:
                from models.auth import Context

                history_context_id = await self.db.scalar(
                    select(Context.id)
                    .where(
                        Context.workspace_id == workspace_id,
                        Context.id.in_([history_context_id, context_id]),
                    )
                    .order_by(Context.is_private.desc())
                    .limit(1)
                )
        if history_context_id is None:
            history_context_id = connector.context_id
        history_fields = (
            (["channel_routes"] if routes_changed else [])
            + (["settings"] if settings_changed else [])
            + (["pii_guardrail_config"] if pii_changed else [])
        )
        if history_fields:
            record_operation(
                self.db,
                operation="integration.updated",
                actor_user_id=user_id,
                workspace_id=workspace_id,
                context_id=history_context_id,
                target_id=connector.id,
                changed_fields=history_fields,
                event_key=f"connector-update:{connector.id}:{connector.config_version + 1}",
            )
        connector.config_version += 1
        await self.db.flush()

        # Field NAMES only — the llm_config bundle carries credentials, and a
        # route's context is never named here.
        logger.info(
            "workspace_connector_settings_updated",
            connector_id=str(connector_id),
            workspace_id=str(workspace_id),
            updated_by=user_id,
            changed_fields=provided_names,
            config_version=connector.config_version,
        )
        views = await route_views(self.db, [(connector.id, workspace_id)])
        return ConnectorSettingsUpdateResult(
            channel_ids=connector.channel_ids,
            litellm_virtual_key_id=connector.litellm_virtual_key_id,
            llm_config_present=bool(connector.llm_config_encrypted),
            locale=connector.locale,
            config_version=connector.config_version,
            context_id=connector.context_id,
            channel_routes=views.get(connector.id, []),
            unrouted_private_channels=effective_unrouted(connector.unrouted_private_channels),
        )

    @staticmethod
    def _refuse_routing_when_disabled(
        new_routes: list[ChannelRouteInput] | None, unrouted_private_channels: Any
    ) -> None:
        """Deployment flag off (#1759): only clearing is accepted.

        A non-empty ``channel_routes`` or the switch set to ``skip`` would need
        a worker that honours them; the flag says the operator upgraded it.
        Routes already stored keep applying whatever the flag says.
        """
        from config.settings import get_settings

        if get_settings().connector_channel_routing_enabled:
            return
        if new_routes:
            raise ValidationError(ROUTING_DISABLED_MESSAGE, field="channel_routes")
        if unrouted_private_channels == UNROUTED_SKIP:
            raise ValidationError(ROUTING_DISABLED_MESSAGE, field="unrouted_private_channels")

    async def _check_route_destinations_readable(
        self, routes: list[ChannelRouteInput], workspace_id: UUID, user_id: str
    ) -> None:
        """Each ``route`` destination is a live context of ``workspace_id`` the
        caller can read: the uniform "Context" NotFound otherwise, the same
        answer for unknown, other-workspace, soft-deleted and "exists but you
        cannot see it" (no existence disclosure)."""
        from services.capacity_lock import CapacityPolicy
        from services.permission_service import PermissionService
        from utils.exceptions import AuthorizationError

        permissions = PermissionService(self.db)
        for route in routes:
            if route.action != ROUTE or route.context_id is None:
                continue
            try:
                await permissions.check_context_access(
                    user_id,
                    route.context_id,
                    capacity=CapacityPolicy.ALLOWED,
                    key_workspace_id=workspace_id,
                )
            except (NotFoundException, AuthorizationError) as exc:
                raise NotFoundException("Context", str(route.context_id)) from exc

    async def _check_route_destinations_writable(
        self, routes: list[ChannelRouteInput], connector: WorkspaceConnector
    ) -> None:
        """The connector writes as its KMC key's owner: each ``route``
        destination must pass the write path's own check for that user
        (``check_context_write``; ``ALLOWED``: this is configuration, not a
        memory write). The key itself is not changed or narrowed."""
        from auth.credential_delegation import credential_delegated_as
        from services.capacity_lock import CapacityPolicy
        from services.permission_service import PermissionService
        from utils.exceptions import AuthorizationError

        targets = [r for r in routes if r.action == ROUTE and r.context_id is not None]
        if not targets:
            return
        key_holder = await self._connector_key_owner(connector)
        if key_holder is None:
            raise ValidationError(
                "This connector's write key matches no active API key; rotate it "
                "before adding channel routes.",
                field="channel_routes",
            )
        owner, issued_by = key_holder
        permissions = PermissionService(self.db)
        for route in targets:
            if route.context_id is None:  # narrowed above; for the type checker
                continue
            try:
                # The check is the key's, not the configuring caller's: a key
                # issued by someone other than its owner reaches no private
                # context of the owner (``auth.credential_delegation``).
                with credential_delegated_as(issued_by is not None):
                    await permissions.check_context_write(
                        owner,
                        route.context_id,
                        capacity=CapacityPolicy.ALLOWED,
                        key_workspace_id=connector.workspace_id,
                    )
            except (NotFoundException, AuthorizationError, FeatureNotAvailableError) as exc:
                raise ValidationError(
                    f"channel_routes: channel {route.channel_id} cannot be routed there. "
                    "The connector writes as its key's owner, who cannot write to that "
                    "context; pick a shared context or one that user created.",
                    field="channel_routes",
                    channel_id=route.channel_id,
                ) from exc

    async def _connector_key_owner(
        self, connector: WorkspaceConnector
    ) -> tuple[str, str | None] | None:
        """The user the connector's stored KMC key acts as and the account
        that issued it when that is someone else (``issued_by_user_id``): from
        the live ``api_keys`` row it hashes to (the row ``rotate_kmc_key``
        revokes), or ``None`` when there is none or it cannot be read."""
        from models.auth import APIKey
        from utils.hashing import sha256_hex

        try:
            plaintext = connector.get_kmc_api_key()
        except Exception:
            return None
        if not plaintext:
            return None
        row = (
            await self.db.execute(
                select(APIKey.user_id, APIKey.issued_by_user_id).where(
                    APIKey.workspace_id == connector.workspace_id,
                    or_(APIKey.connector_id == connector.id, APIKey.connector_id.is_(None)),
                    APIKey.key_hash == sha256_hex(plaintext),
                    APIKey.revoked_at.is_(None),
                )
            )
        ).one_or_none()
        return None if row is None else (row[0], row[1])

    async def _replace_channel_routes(
        self, connector_id: UUID, workspace_id: UUID, routes: list[ChannelRouteInput]
    ) -> bool:
        """Replace the connector's route rows with ``routes`` (the caller holds
        the connector row lock); returns whether the stored set changed."""
        from models.resource import WorkspaceConnectorChannelRoute as Route

        before = await stored_routes(self.db, connector_id, workspace_id)
        after = {_route_key(r) for r in routes}
        if before == after:
            return False
        await self.db.execute(delete(Route).where(Route.connector_id == connector_id))
        if routes:
            await self.db.execute(
                pg_insert(Route).values(
                    [
                        {
                            "connector_id": connector_id,
                            "channel_id": r.channel_id,
                            "action": r.action,
                            "context_id": r.context_id,
                        }
                        for r in routes
                    ]
                )
            )
        return True

    async def rotate_kmc_key(
        self,
        workspace_id: UUID,
        connector_id: UUID,
        user_id: str,
        expires_days: int = 365,
    ) -> KmcKeyRotationResult:
        """Revoke the current KMC write key and mint a replacement.

        Revokes the connector's current write key (the active
        ``api_keys.connector_id`` row the stored key hashes to), mints a fresh
        workspace-scoped key linked to the connector with the given expiry, Fernet-encrypts it on
        the connector row, and bumps ``config_version`` so the worker
        re-fetches on its next poll.

        Returns:
            ``KmcKeyRotationResult`` with the one-time plaintext key, the new
            expiry, and the bumped config_version (so the caller need not
            re-query the connector).

        When the stored key's row is gone and no active key is linked to the
        connector (#2305), nothing is revoked: the replacement is minted under
        the workspace's owner, which heals a connector whose key an account
        erasure deleted before #2305. A key whose owner is no longer a member
        of the workspace is revoked as usual and its replacement minted under
        the workspace's owner. Candidate owners are key-share-locked before
        API key rows; the fallback owner must remain in that locked set.

        Raises:
            NotFoundException: if no matching connector exists in workspace.
            ValidationError: if the connector has no KMC key to rotate
                (registration flow was not completed), or if its stored key
                matches no active row while that row survives revoked or
                another active key is linked to the connector or named after
                it, or if the workspace owner it would mint for is being erased.
            MemoryCloudException: 503 ``CONNECTOR-003`` when the heal lock is
                not acquired within 5 s.
        """
        from auth.api_keys import APIKeyManager
        from models.auth import APIKey
        from utils.datetime import utcnow
        from utils.hashing import sha256_hex

        result = await self.db.execute(
            select(WorkspaceConnector).where(
                WorkspaceConnector.id == connector_id,
                WorkspaceConnector.workspace_id == workspace_id,
            )
        )
        connector = result.scalar_one_or_none()
        if connector is None:
            raise NotFoundException("Connector", str(connector_id))
        current_key = connector.get_kmc_api_key()
        if not current_key:
            raise ValidationError(
                "Connector has no KMC write key; register with a write-target context first"
            )

        # #2370: lock candidate users BEFORE api_keys. Every deletion/member
        # removal takes the departing user's exclusive lock before re-owning.
        # A rotation therefore finishes before that sweep or observes its new
        # owner afterwards; it cannot mint into the re-own/delete gap.
        from models.auth import User

        candidate = (
            await self.db.execute(
                select(APIKey.user_id).where(
                    APIKey.key_hash == sha256_hex(current_key),
                    APIKey.workspace_id == workspace_id,
                )
            )
        ).scalar_one_or_none()
        workspace_owner = (
            await self.db.execute(
                select(Workspace.owner_user_id).where(
                    Workspace.id == workspace_id,
                )
            )
        ).scalar_one()
        candidate_users = {workspace_owner}
        if candidate is not None:
            candidate_users.add(candidate)
        locked_users = set(
            (
                await self.db.execute(
                    select(User.user_id)
                    .where(User.user_id.in_(candidate_users))
                    .order_by(User.user_id)
                    .with_for_update(read=True, key_share=True)
                )
            ).scalars()
        )
        # A departure that held a candidate's lock has re-keyed the connector
        # (``settle_departing_credentials``): re-read the stored key under the
        # connector's row lock (users, then connector, then api_keys — the
        # departure's order) so the rotation replaces the key it holds now.
        connector = (
            await self.db.execute(
                select(WorkspaceConnector)
                .where(WorkspaceConnector.id == connector_id)
                .with_for_update(key_share=True)
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if connector is None:
            raise NotFoundException("Connector", str(connector_id))
        current_key = connector.get_kmc_api_key()
        if not current_key:
            raise ValidationError(
                "Connector has no KMC write key; register with a write-target context first"
            )

        # Locate the exact active APIKey row backing the stored key (matched by
        # key_hash, NOT name — create_key only enforces name uniqueness per
        # (user_id, workspace_id), so a name match could hit an unrelated user's
        # key). Fetching the row lets us (a) fail loudly if the stored key is
        # stale instead of silently minting a duplicate, and (b) preserve the
        # original owner's user_id on the replacement so rotation by a different
        # admin doesn't transfer key ownership.
        # #1952: the row must be linked to THIS connector, or not linked at
        # all — a key minted under the name convention after the f13 backfill
        # ran (old code still serving during a rollout) is the connector's own
        # stored key by its hash; rotating it revokes it and the replacement
        # is linked, so rotation also heals that row.
        # #2305: FOR UPDATE, re-read — an account erasure hands the subject's
        # connector keys to the workspace owner; a rotation racing it waits
        # for that commit and then mints under the row's owner as it is now,
        # never under the erased subject.
        old_key_result = await self.db.execute(
            select(APIKey)
            .where(
                APIKey.workspace_id == workspace_id,
                or_(APIKey.connector_id == connector_id, APIKey.connector_id.is_(None)),
                APIKey.key_hash == sha256_hex(current_key),
                APIKey.revoked_at.is_(None),
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        old_key = old_key_result.scalar_one_or_none()
        if old_key is None:
            # #2305: the stored key's row is gone. When it is gone for good (no
            # row has its hash: deleted by an account erasure before #2305, or
            # outside the service) and no active key is linked to this
            # connector or carries its name, there is nothing to duplicate:
            # mint a replacement under the workspace's owner, the one member
            # every workspace has. A revoked row (someone revoked this
            # credential) or another active key (Fernet secret rotated, DB
            # drift) is the diagnostic below, never a new key — and never
            # create_key's opaque name clash. Concurrent heals of one
            # connector queue on a transaction lock, so the second sees the
            # first's key and stops here.
            await self._acquire_xact_lock(
                f"connector_kmc_key_heal:{connector_id}",
                timeout_event="connector_kmc_key_heal_lock_timeout",
                message="Connector key heal lock unavailable; please retry.",
                error_code="CONNECTOR-003",
                connector_id=str(connector_id),
                workspace_id=str(workspace_id),
            )
            blocking_result = await self.db.execute(
                select(APIKey.id).where(
                    or_(
                        APIKey.key_hash == sha256_hex(current_key),
                        and_(
                            APIKey.revoked_at.is_(None),
                            or_(
                                APIKey.connector_id == connector_id,
                                and_(
                                    APIKey.workspace_id == workspace_id,
                                    APIKey.name == connector_key_name(connector_id),
                                ),
                            ),
                        ),
                    )
                )
            )
            if blocking_result.first() is not None:
                raise ValidationError(
                    "Connector's stored KMC key matches no active API key; "
                    "re-register the connector to mint a fresh key"
                )
            owner_user_id = await self._locked_rotation_owner(workspace_id, locked_users)
            event = "connector_kmc_key_healed"
        else:
            # #2305 review: a key owner who is no longer a member (removed, or
            # an erased subject a racing rotation minted under) would keep the
            # key authenticating and failing every write, rotation after
            # rotation; the replacement goes to the workspace's owner instead.
            still_member = (
                await self.db.execute(
                    select(WorkspaceMember.user_id).where(
                        WorkspaceMember.workspace_id == workspace_id,
                        WorkspaceMember.user_id == old_key.user_id,
                    )
                )
            ).first()
            if still_member is not None and old_key.user_id in locked_users:
                owner_user_id = old_key.user_id
                event = "connector_kmc_key_rotated"
            else:
                owner_user_id = await self._locked_rotation_owner(workspace_id, locked_users)
                event = "connector_kmc_key_reowned_on_rotate"
            # Revoke the old key immediately — no grace period for v1. Operators
            # should schedule rotation during a maintenance window or worker pause.
            old_key.revoked_at = utcnow()

        # Mint replacement key under the ORIGINAL owner (not the rotating admin)
        # so per-user key listings stay correct. create_key computes and stores
        # expires_at on the row; reuse that exact value for the connector column
        # so the two never drift (a second utcnow() would differ by microseconds).
        plaintext_new_key, new_key_row = await APIKeyManager(self.db).create_key(
            name=connector_key_name(connector_id),
            user_id=owner_user_id,
            workspace_id=workspace_id,
            expires_days=expires_days,
            connector_id=connector_id,  # #1952
        )
        connector.set_kmc_api_key(plaintext_new_key)
        connector.kmc_api_key_expires_at = new_key_row.expires_at
        connector.config_version = connector.config_version + 1
        from services.operation_history_writer import record_operation

        if old_key is not None:
            # #3346: the connector stays one creation source, also when the
            # replacement goes to another owner. A healed connector has no old
            # key to carry it from and starts a new source.
            await carry_api_key_source(self.db, old_key.public_id, new_key_row.public_id)
            record_operation(
                self.db,
                operation="credential.revoked",
                actor_user_id=user_id,
                subject_user_id=old_key.user_id,
                workspace_id=workspace_id,
                context_id=connector.context_id,
                target_id=old_key.public_id,
                event_key=f"api-key:{old_key.public_id}:credential.revoked",
            )
        record_operation(
            self.db,
            operation="credential.issued",
            actor_user_id=user_id,
            subject_user_id=owner_user_id,
            workspace_id=workspace_id,
            context_id=connector.context_id,
            target_id=new_key_row.public_id,
            event_key=f"api-key:{new_key_row.public_id}:credential.issued",
        )
        record_operation(
            self.db,
            operation="integration.updated",
            actor_user_id=user_id,
            workspace_id=workspace_id,
            context_id=connector.context_id,
            target_id=connector.id,
            changed_fields=["credential"],
            event_key=f"connector-update:{connector.id}:{connector.config_version}",
        )
        await self.db.flush()

        logger.info(
            event,
            connector_id=str(connector_id),
            workspace_id=str(workspace_id),
            rotated_by=user_id,
            key_owner=owner_user_id,
            expires_days=expires_days,
        )
        return KmcKeyRotationResult(
            plaintext_kmc_api_key=plaintext_new_key,
            expires_at=new_key_row.expires_at,
            config_version=connector.config_version,
            key_owner_user_id=owner_user_id,
            key_name=new_key_row.name,
        )

    async def _locked_rotation_owner(self, workspace_id: UUID, locked_users: set[str]) -> str:
        """Re-read the fallback owner without taking a user lock after key locks."""
        owner = (
            await self.db.execute(
                select(Workspace.owner_user_id).where(
                    Workspace.id == workspace_id,
                )
            )
        ).scalar_one_or_none()
        if owner is None or owner not in locked_users:
            raise ValidationError(
                "Workspace ownership changed or owner is being erased; retry the rotation"
            )
        return owner

    async def _get_connector_for_resource(
        self,
        resource_pk: UUID,
    ) -> WorkspaceConnector | None:
        result = await self.db.execute(
            select(WorkspaceConnector).where(WorkspaceConnector.resource_pk == resource_pk)
        )
        return result.scalar_one_or_none()

    async def _ensure_chat_resource_schema(self, resource_pk: UUID, resource_id: str) -> None:
        """Provision the canonical chat resource schema (v1) if none exists (#910).

        Idempotent: a re-provision (or a resource that already carries a schema,
        e.g. a manually registered one) is left untouched so an operator's custom
        schema is never clobbered. Only the first registration seeds the
        canonical ``text`` fulltext field the worker writes to.

        The pre-check skips seeding when ANY schema version already exists; the
        insert itself is ``ON CONFLICT DO NOTHING`` on the partial unique index
        ``uq_resource_schemas_version (resource_pk, schema_version)`` so two
        concurrent first-provisions for the same resource can't raise a UNIQUE
        violation (the loser's insert is a no-op — the desired end state holds).
        """
        existing = (
            await self.db.execute(
                select(ResourceSchema.id).where(ResourceSchema.resource_pk == resource_pk).limit(1)
            )
        ).scalar_one_or_none()
        if existing is not None:
            return
        await self.db.execute(
            pg_insert(ResourceSchema)
            .values(
                resource_pk=resource_pk,
                resource_id=resource_id,
                schema_version=1,
                field_definitions=_CANONICAL_CHAT_FIELD_DEFINITIONS,
            )
            .on_conflict_do_nothing(
                index_elements=["resource_pk", "schema_version"],
                index_where=text("resource_pk IS NOT NULL"),
            )
        )


async def get_connector_id_for_resource_pk(
    db: AsyncSession,
    resource_pk: UUID | None,
) -> UUID | None:
    """Return the connector ID for a connector-owned resource, if any."""
    if resource_pk is None:
        return None
    result = await db.execute(
        select(WorkspaceConnector.id).where(WorkspaceConnector.resource_pk == resource_pk)
    )
    return result.scalar_one_or_none()


def validate_connector_idempotency_key(
    *,
    connector_id: UUID | None,
    idempotency_key: str | None,
) -> None:
    """Enforce the ``{connector_id}:{summary_id}`` idempotency contract.

    Non-connector resources are unchanged. Connector-owned resources must send
    an idempotency key prefixed by their connector UUID so the globally unique
    ``resource_events.idempotency_key`` column cannot collide across connector
    namespaces.
    """
    if connector_id is None:
        return

    expected_prefix = f"{connector_id}:"
    if not idempotency_key or not idempotency_key.startswith(expected_prefix):
        raise ValidationError(
            f"Connector events must use idempotency_key prefix '{expected_prefix}'.",
            field="idempotency_key",
            connector_id=str(connector_id),
        )
