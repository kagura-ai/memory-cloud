"""Tests for connector provisioning service (Issue #851, F6-b of #755)."""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from sqlalchemy.exc import DBAPIError

from models.resource import WorkspaceConnector
from services.connector_provisioning import (
    ConnectorProvisioningService,
    validate_connector_idempotency_key,
)
from utils.exceptions import (
    ConflictError,
    FeatureNotAvailableError,
    MemoryCloudException,
    ValidationError,
)


@pytest.fixture(autouse=True)
def _no_stored_turns():
    """#3091: the write-target store_turns guard reads the database; these
    mocked sessions script none of it (the guard has its own DB tests)."""
    # #3245: and the lane picks' withdrawal beside it (DB-tested in
    # tests/integration/test_3245_lane_leave_private_db.py).
    with (
        patch("services.turn_store.refuse_if_turns", new_callable=AsyncMock) as guard,
        patch("services.lane_picks.withdraw", new_callable=AsyncMock),
    ):
        yield guard


@pytest.fixture(autouse=True)
def _no_channel_routes():
    """#1759: these mocked-DB tests script every ``execute`` result; the route
    reads (one per list / settings result) are DB-tested in
    ``tests/integration/test_1759_channel_routes_db.py``."""
    with patch("services.connector_provisioning.route_views", new=AsyncMock(return_value={})):
        yield


def _result(*, one=None, scalar=None):
    result = MagicMock()
    result.scalar_one_or_none.return_value = one
    result.scalar.return_value = scalar
    return result


def _lock_results():
    """Mock execute() results for the #857 advisory-lock acquire sequence.

    ``_acquire_connector_seat_lock`` issues three statements before the
    seat-count SELECT — ``SET LOCAL lock_timeout='5s'``, the
    ``pg_advisory_xact_lock`` SELECT, then ``SET LOCAL lock_timeout='0'`` — and
    ignores all three return values. Splice these into ``execute.side_effect``
    right after the workspace lookup so the count read still lands on the
    intended mock result.
    """
    return [_result(), _result(), _result()]


class TestConnectorProvisioningService:
    @pytest.fixture
    def mock_db(self):
        db = MagicMock()
        db.execute = AsyncMock()
        db.add = MagicMock()
        db.flush = AsyncMock()
        db.rollback = AsyncMock()
        # The read of a live context holding the slug: none.
        db.scalar = AsyncMock(return_value=None)
        return db

    @pytest.fixture(autouse=True)
    def _absent_worker_app_identity(self):
        """provision_connector always resolves the app identity now (an
        explicitly disabled default fails closed — #1337 review), which
        would consume one extra db.execute from the positional side_effect
        sequences below. Stub the identity lookup as absent (allowed
        migration-window state) so the plan-cap sequences stay aligned."""
        with patch("services.worker_app_identity.WorkerAppIdentityService") as svc:
            svc.return_value.get_identity = AsyncMock(return_value=None)
            yield

    @pytest.mark.asyncio
    async def test_zero_connector_cap_blocks_before_writes(self, mock_db):
        workspace_id = uuid4()
        # #857/PR #860: a zero-cap plan short-circuits to 403 BEFORE the advisory
        # lock and count — so only the workspace lookup runs (no lock results).
        # #1551: the tier has the feature (XL) but an env override left the
        # seat cap at 0 — the numeric cap is the second gate.
        mock_db.execute.side_effect = [
            _result(
                one=SimpleNamespace(
                    plan_name="promax",
                    effective_max_connectors=0,
                    addon_connector_bonus=0,
                    host_profile_id=None,
                )
            ),
        ]

        with patch("services.connector_provisioning.upsert_resource", new=AsyncMock()) as upsert:
            with pytest.raises(MemoryCloudException) as exc_info:
                await ConnectorProvisioningService(mock_db).provision_connector(
                    workspace_id=workspace_id,
                    user_id="user-1",
                    connector_type="slack",
                    resource_id="slack_general",
                )

        assert exc_info.value.status_code == 403
        assert exc_info.value.error_code == "CONNECTOR-001"
        upsert.assert_not_awaited()
        mock_db.add.assert_not_called()
        # Only the workspace lookup ran — the zero-cap path never reached the
        # advisory-lock SET LOCAL / pg_advisory_xact_lock or the count query.
        assert mock_db.execute.call_count == 1

    @pytest.mark.asyncio
    async def test_seat_cap_keeps_connector_001_and_gains_the_quota_details(self, mock_db):
        """#1644 S6: the code and the status are a documented contract and do
        not move; the refusal gains the shared quota block so a client reads
        it like every other cap."""
        from config.plan_tiers import get_plan_tier

        cap = get_plan_tier("pro").max_connectors
        mock_db.execute.side_effect = [
            _result(
                one=SimpleNamespace(
                    plan_name="promax",
                    effective_max_connectors=cap,
                    addon_connector_bonus=0,
                    host_profile_id=None,
                )
            ),
            *_lock_results(),
            _result(scalar=cap),
        ]

        with patch("services.connector_provisioning.upsert_resource", new=AsyncMock()):
            with pytest.raises(MemoryCloudException) as exc_info:
                await ConnectorProvisioningService(mock_db).provision_connector(
                    workspace_id=uuid4(),
                    user_id="user-1",
                    connector_type="slack",
                    resource_id="slack_general",
                )

        exc = exc_info.value
        assert exc.status_code == 403
        assert exc.error_code == "CONNECTOR-001"
        details = exc.details
        assert details["gate"] == "quota"
        assert details["quota_type"] == "connectors"
        assert (details["current"], details["limit"]) == (cap, cap)
        assert details["feature"] == "connectors"
        assert details["current_plan"] == "promax"
        # #3111: the hint names a tier ABOVE the workspace's; it used to name
        # the workspace's own tier here (its base beat the reduced cap).
        assert details["required_plan"] is None
        # The legacy names an older client reads stay beside the canonical ones.
        assert details["max_connectors"] == cap
        assert details["active_connectors"] == cap

    @pytest.mark.asyncio
    @pytest.mark.parametrize("plan_name", ["free", "basic", "pro"])
    async def test_non_xl_plan_is_refused_by_the_feature_gate(self, mock_db, plan_name):
        """#1551: connectors are XL-only to CREATE. Refused before the seat
        cap, the advisory lock and any write — with the registry-derived tier
        in the message, not a hardcoded "Pro"."""
        workspace_id = uuid4()
        mock_db.execute.side_effect = [
            # M/L keep their seat caps (3 / 10) for existing connectors; the
            # feature gate refuses regardless of headroom.
            _result(
                one=SimpleNamespace(
                    plan_name=plan_name,
                    effective_max_connectors=10,
                    addon_connector_bonus=0,
                    host_profile_id=None,
                )
            ),
        ]

        with patch("services.connector_provisioning.upsert_resource", new=AsyncMock()) as upsert:
            with pytest.raises(FeatureNotAvailableError) as exc_info:
                await ConnectorProvisioningService(mock_db).provision_connector(
                    workspace_id=workspace_id,
                    user_id="user-1",
                    connector_type="slack",
                    resource_id="slack_general",
                )

        assert exc_info.value.status_code == 403
        assert exc_info.value.error_code == "FEAT-001"
        assert exc_info.value.details["feature"] == "connectors"
        assert exc_info.value.details["required_plan_display"] == "XL"
        assert "Pro plan" not in exc_info.value.message
        upsert.assert_not_awaited()
        mock_db.add.assert_not_called()
        assert mock_db.execute.call_count == 1

    @pytest.mark.asyncio
    async def test_basic_plan_at_cap_blocks_paid_boundary(self, mock_db):
        """AC2: cap=1 and active=1 must reject; >= cannot regress to >."""
        workspace_id = uuid4()
        mock_db.execute.side_effect = [
            _result(
                one=SimpleNamespace(
                    plan_name="promax",
                    effective_max_connectors=1,
                    addon_connector_bonus=0,
                    host_profile_id=None,
                )
            ),
            *_lock_results(),
            _result(scalar=1),
        ]

        with patch("services.connector_provisioning.upsert_resource", new=AsyncMock()) as upsert:
            with pytest.raises(MemoryCloudException) as exc_info:
                await ConnectorProvisioningService(mock_db).provision_connector(
                    workspace_id=workspace_id,
                    user_id="user-1",
                    connector_type="slack",
                    resource_id="slack_general",
                )

        assert exc_info.value.status_code == 403
        assert exc_info.value.details["max_connectors"] == 1
        assert exc_info.value.details["active_connectors"] == 1
        upsert.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_basic_plan_below_cap_allows_provision(self, mock_db):
        """AC2: positive cap with active_count below boundary must proceed."""
        workspace_id = uuid4()
        resource_pk = uuid4()
        token = SimpleNamespace(id=123, quota_events_per_hour=1000)
        mock_db.execute.side_effect = [
            _result(
                one=SimpleNamespace(
                    plan_name="promax",
                    effective_max_connectors=1,
                    addon_connector_bonus=0,
                    host_profile_id=None,
                )
            ),
            *_lock_results(),
            _result(scalar=0),
            _result(one=None),
            _result(one=None),  # #910: canonical chat schema existence check → none → provision
            _result(),  # #910: ON CONFLICT DO NOTHING insert (return not consumed)
        ]

        with (
            patch(
                "services.connector_provisioning.resolve_resource_pk",
                new=AsyncMock(return_value=None),
            ),
            patch(
                "services.connector_provisioning.upsert_resource",
                new=AsyncMock(return_value=resource_pk),
            ),
            patch(
                "services.connector_provisioning.ResourceTokenManager.create_token",
                new=AsyncMock(return_value=("kagura_resource_plain", token)),
            ),
        ):
            result = await ConnectorProvisioningService(mock_db).provision_connector(
                workspace_id=workspace_id,
                user_id="user-1",
                connector_type="slack",
                resource_id="slack_general",
            )

        assert result.resource_pk == resource_pk
        assert result.token is token

    @pytest.mark.asyncio
    async def test_basic_connector_token_bypasses_resource_token_gate(self, mock_db):
        """Regression: connector tokens are seat-gated, not max_resource_tokens-gated."""
        workspace_id = uuid4()
        resource_pk = uuid4()
        token = SimpleNamespace(id=123, quota_events_per_hour=1000)
        mock_db.execute.side_effect = [
            _result(
                one=SimpleNamespace(
                    plan_name="promax",
                    effective_max_connectors=1,
                    effective_max_resource_tokens=0,
                    host_profile_id=None,
                )
            ),
            *_lock_results(),
            _result(scalar=0),
            _result(one=None),
            _result(one=None),  # #910: canonical chat schema existence check → none → provision
            _result(),  # #910: ON CONFLICT DO NOTHING insert (return not consumed)
        ]

        with (
            patch(
                "services.connector_provisioning.resolve_resource_pk",
                new=AsyncMock(return_value=None),
            ),
            patch(
                "services.connector_provisioning.upsert_resource",
                new=AsyncMock(return_value=resource_pk),
            ),
            patch(
                "services.connector_provisioning.ResourceTokenManager.create_token",
                new=AsyncMock(return_value=("kagura_resource_plain", token)),
            ) as create_token,
        ):
            result = await ConnectorProvisioningService(mock_db).provision_connector(
                workspace_id=workspace_id,
                user_id="user-1",
                connector_type="slack",
                resource_id="slack_general",
            )

        assert result.plaintext_token == "kagura_resource_plain"
        assert result.token is token
        create_token.assert_awaited_once()
        assert any(
            isinstance(call.args[0], WorkspaceConnector) and call.args[0].resource_pk == resource_pk
            for call in mock_db.add.call_args_list
        )

    @pytest.mark.asyncio
    async def test_seat_lock_timeout_fails_closed_503(self, mock_db):
        """#857: lock-acquire 55P03 → rollback + retriable 503 (fail-closed)."""
        workspace_id = uuid4()

        class _Orig(Exception):
            sqlstate = "55P03"

        lock_timeout = DBAPIError("SELECT pg_advisory_xact_lock(...)", {}, _Orig())
        mock_db.execute.side_effect = [
            _result(
                one=SimpleNamespace(
                    plan_name="promax",
                    effective_max_connectors=1,
                    addon_connector_bonus=0,
                    host_profile_id=None,
                )
            ),
            _result(),  # SET LOCAL lock_timeout = '5s'
            lock_timeout,  # pg_advisory_xact_lock raises
        ]

        with patch("services.connector_provisioning.upsert_resource", new=AsyncMock()) as upsert:
            with pytest.raises(MemoryCloudException) as exc_info:
                await ConnectorProvisioningService(mock_db).provision_connector(
                    workspace_id=workspace_id,
                    user_id="user-1",
                    connector_type="slack",
                    resource_id="slack_general",
                )

        assert exc_info.value.status_code == 503
        assert exc_info.value.error_code == "CONNECTOR-002"
        mock_db.rollback.assert_awaited_once()
        upsert.assert_not_awaited()
        mock_db.add.assert_not_called()

    @pytest.mark.asyncio
    async def test_existing_connector_for_resource_rejects_duplicate(self, mock_db):
        workspace_id = uuid4()
        resource_pk = uuid4()
        connector_id = uuid4()
        mock_db.execute.side_effect = [
            _result(
                one=SimpleNamespace(
                    plan_name="promax",
                    effective_max_connectors=5,
                    addon_connector_bonus=0,
                    host_profile_id=None,
                )
            ),
            *_lock_results(),
            _result(scalar=0),
            _result(one=SimpleNamespace(id=connector_id)),
        ]

        with (
            patch(
                "services.connector_provisioning.resolve_resource_pk",
                new=AsyncMock(return_value=resource_pk),
            ),
            patch(
                "services.connector_provisioning.upsert_resource",
                new=AsyncMock(return_value=resource_pk),
            ),
            patch(
                "services.connector_provisioning.ResourceTokenManager.create_token"
            ) as create_token,
        ):
            with pytest.raises(ConflictError):
                await ConnectorProvisioningService(mock_db).provision_connector(
                    workspace_id=workspace_id,
                    user_id="user-1",
                    connector_type="slack",
                    resource_id="slack_general",
                )

        create_token.assert_not_called()

    @pytest.mark.asyncio
    async def test_existing_non_connector_resource_slug_is_rejected(self, mock_db):
        """Small guard: a regular resource slug must not become connector-owned."""
        workspace_id = uuid4()
        resource_pk = uuid4()
        mock_db.execute.side_effect = [
            _result(
                one=SimpleNamespace(
                    plan_name="promax",
                    effective_max_connectors=5,
                    addon_connector_bonus=0,
                    host_profile_id=None,
                )
            ),
            *_lock_results(),
            _result(scalar=0),
            _result(one=None),
        ]

        with (
            patch(
                "services.connector_provisioning.resolve_resource_pk",
                new=AsyncMock(return_value=resource_pk),
            ),
            patch(
                "services.connector_provisioning.upsert_resource",
                new=AsyncMock(return_value=resource_pk),
            ),
            patch(
                "services.connector_provisioning.ResourceTokenManager.create_token"
            ) as create_token,
        ):
            with pytest.raises(ConflictError) as exc_info:
                await ConnectorProvisioningService(mock_db).provision_connector(
                    workspace_id=workspace_id,
                    user_id="user-1",
                    connector_type="slack",
                    resource_id="existing_resource",
                )

        assert "not connector-owned" in exc_info.value.message
        create_token.assert_not_called()


class TestConnectorIdempotencyKey:
    def test_non_connector_resources_are_unchanged(self):
        validate_connector_idempotency_key(connector_id=None, idempotency_key=None)

    def test_accepts_connector_prefix(self):
        connector_id = uuid4()
        validate_connector_idempotency_key(
            connector_id=connector_id,
            idempotency_key=f"{connector_id}:summary-123",
        )

    def test_rejects_missing_or_wrong_prefix(self):
        connector_id = uuid4()
        with pytest.raises(ValidationError):
            validate_connector_idempotency_key(connector_id=connector_id, idempotency_key=None)
        with pytest.raises(ValidationError):
            validate_connector_idempotency_key(
                connector_id=connector_id,
                idempotency_key=f"{uuid4()}:summary-123",
            )


@pytest.fixture
def create_gate_must_not_run():
    """#1551: the ``connectors`` feature gate is CREATE-only. Existing
    connectors on M/L are listed, re-configured and dispatched without it —
    so any call into the flag from these paths is a regression."""
    with patch(
        "services.connector_provisioning.has_feature",
        side_effect=AssertionError("serve path consulted the create-only feature gate"),
    ):
        yield


@pytest.mark.asyncio
async def test_existing_connector_paths_bypass_the_create_gate(create_gate_must_not_run):
    """A basic-tier workspace's existing connector: list → runtime update →
    worker dispatch lookup all succeed with the feature flag unreachable."""
    ws_id = uuid4()
    connector = SimpleNamespace(
        id=uuid4(),
        workspace_id=ws_id,
        context_id=uuid4(),
        runtime_config=None,
        config_version=1,
        unrouted_private_channels="default",
    )

    list_db = MagicMock()
    list_result = MagicMock()
    list_result.all.return_value = [(connector, "slack-sales", "Sales", "sales")]
    activity_result = MagicMock()
    activity_result.all.return_value = []
    list_db.execute = AsyncMock(side_effect=[list_result, activity_result])
    listed = await ConnectorProvisioningService(list_db).list_connectors(ws_id)
    assert [item.connector for item in listed] == [connector]

    runtime_db = MagicMock()
    runtime_db.execute = AsyncMock(return_value=_result(one=connector))
    runtime_db.flush = AsyncMock()
    updated = await ConnectorProvisioningService(runtime_db).update_runtime_config(
        workspace_id=ws_id,
        connector_id=connector.id,
        runtime_config={"vision_enabled": False},
        user_id="admin-1",
    )
    assert updated.config_version == 2

    dispatch_db = MagicMock()
    dispatch_db.execute = AsyncMock(return_value=_result(one=connector))
    resolved = await ConnectorProvisioningService(dispatch_db).get_connector_for_dispatch(
        connector_type="slack", external_team_id="T01"
    )
    assert resolved is connector


@pytest.mark.asyncio
async def test_list_connectors_returns_workspace_scoped_rows_newest_first():
    from services.connector_provisioning import ConnectorListItem

    ws_id = uuid4()
    ctx_a = uuid4()
    conn_a = SimpleNamespace(id=uuid4(), unrouted_private_channels="default", context_id=ctx_a)
    # #1449: a context-less connector must not break the activity join.
    conn_b = SimpleNamespace(id=uuid4(), unrouted_private_channels="default", context_id=None)
    # The JOIN yields (WorkspaceConnector, resource_id-slug, resource name,
    # coalesced context name) tuples (#991, #1389) — the display_name-or-name
    # fallback happens in SQL via func.coalesce, NULL-only semantics.
    rows = [
        (conn_a, "slug-a", "Sales Slack", "Sales Context"),
        (conn_b, "slug-b", None, "slack-support"),
    ]
    last_write = datetime(2026, 7, 19, 12, 0, tzinfo=UTC)

    db = MagicMock()
    list_result = MagicMock()
    list_result.all.return_value = rows
    activity_result = MagicMock()
    activity_result.all.return_value = [(ctx_a, last_write, 3)]
    db.execute = AsyncMock(side_effect=[list_result, activity_result])

    service = ConnectorProvisioningService(db)
    result = await service.list_connectors(ws_id)

    assert result == [
        ConnectorListItem(
            connector=conn_a,
            resource_id="slug-a",
            display_name="Sales Slack",
            context_name="Sales Context",
            last_memory_at=last_write,
            memories_last_7d=3,
        ),
        ConnectorListItem(
            connector=conn_b,
            resource_id="slug-b",
            display_name=None,
            context_name="slack-support",
        ),
    ]


@pytest.mark.asyncio
async def test_list_connectors_reports_never_written_context_as_zero():
    """#1449: a context with no memories is absent from the aggregate.

    It must read as "nothing written yet" — the honest fact — and NOT as an
    error. A brand-new or low-traffic connector legitimately has no writes, and
    a row that is permanently red gets ignored exactly like an alert that fires
    permanently — a "no successful writes" alarm that cannot distinguish "idle"
    from "broken" trains operators to dismiss it.
    """
    from services.connector_provisioning import ConnectorListItem

    ws_id = uuid4()
    conn = SimpleNamespace(id=uuid4(), unrouted_private_channels="default", context_id=uuid4())

    db = MagicMock()
    list_result = MagicMock()
    list_result.all.return_value = [(conn, "slug", "Name", "Ctx")]
    activity_result = MagicMock()
    activity_result.all.return_value = []  # never written to
    db.execute = AsyncMock(side_effect=[list_result, activity_result])

    result = await ConnectorProvisioningService(db).list_connectors(ws_id)

    assert result == [
        ConnectorListItem(
            connector=conn,
            resource_id="slug",
            display_name="Name",
            context_name="Ctx",
            last_memory_at=None,
            memories_last_7d=0,
        )
    ]


@pytest.mark.asyncio
async def test_ingest_activity_query_is_scoped_and_grouped():
    """#1449 (review): assert the SQL, not just that values move around.

    The plumbing tests above would stay green if the workspace predicate were
    dropped (cross-tenant counts), if the 7-day COUNT became ``count(*)`` (every
    row counted as recent), or if the GROUP BY were lost. Compile the statement
    and check the parts that carry those guarantees.
    """
    ws_id = uuid4()
    conn = SimpleNamespace(id=uuid4(), unrouted_private_channels="default", context_id=uuid4())

    db = MagicMock()
    list_result = MagicMock()
    list_result.all.return_value = [(conn, "slug", "Name", "Ctx")]
    activity_result = MagicMock()
    activity_result.all.return_value = []
    db.execute = AsyncMock(side_effect=[list_result, activity_result])

    await ConnectorProvisioningService(db).list_connectors(ws_id)

    stmt = str(db.execute.await_args_list[1].args[0])
    assert "memories.workspace_id = " in stmt, "tenant scope dropped"
    assert "memories.context_id IN " in stmt
    assert "memories.deleted_at IS NULL" in stmt
    assert "GROUP BY memories.context_id" in stmt
    # The recency filter must live inside the COUNT, not replace the scan —
    # a bare count(*) would report every all-time memory as written this week.
    assert "count(CASE WHEN (memories.created_at >= " in stmt
    assert "max(memories.created_at)" in stmt


@pytest.mark.asyncio
async def test_list_connectors_flags_a_context_two_connectors_share():
    """#1449 (review): a shared context makes the figures the pair's combined
    traffic, so a dead connector could read as healthy off its sibling — the one
    way these numbers mislead. Mark it rather than let it pass as own traffic."""
    ws_id = uuid4()
    shared_ctx = uuid4()
    conn_a = SimpleNamespace(id=uuid4(), unrouted_private_channels="default", context_id=shared_ctx)
    conn_b = SimpleNamespace(id=uuid4(), unrouted_private_channels="default", context_id=shared_ctx)
    conn_solo = SimpleNamespace(id=uuid4(), unrouted_private_channels="default", context_id=uuid4())

    db = MagicMock()
    list_result = MagicMock()
    list_result.all.return_value = [
        (conn_a, "a", None, None),
        (conn_b, "b", None, None),
        (conn_solo, "c", None, None),
    ]
    activity_result = MagicMock()
    activity_result.all.return_value = []
    db.execute = AsyncMock(side_effect=[list_result, activity_result])

    result = await ConnectorProvisioningService(db).list_connectors(ws_id)

    assert [r.ingest_context_shared for r in result] == [True, True, False]


@pytest.mark.asyncio
async def test_list_connectors_skips_the_activity_query_without_contexts():
    """#1449: no bound contexts → no second round trip. The aggregate is one
    grouped query for the whole page, never per row, and an empty ``IN ()`` is
    not worth issuing at all."""
    ws_id = uuid4()
    conn = SimpleNamespace(id=uuid4(), unrouted_private_channels="default", context_id=None)

    db = MagicMock()
    list_result = MagicMock()
    list_result.all.return_value = [(conn, "slug", "Name", None)]
    db.execute = AsyncMock(return_value=list_result)

    result = await ConnectorProvisioningService(db).list_connectors(ws_id)

    assert db.execute.await_count == 1
    assert result[0].last_memory_at is None
    assert result[0].memories_last_7d == 0
    db.execute.assert_awaited_once()


@pytest.mark.asyncio
async def test_update_runtime_config_is_workspace_scoped_and_bumps_revision():
    connector_id = uuid4()
    workspace_id = uuid4()
    connector = SimpleNamespace(
        id=connector_id,
        workspace_id=workspace_id,
        runtime_config={"vision_enabled": True},
        context_id=None,
        config_version=7,
    )
    db = MagicMock()
    db.execute = AsyncMock(return_value=_result(one=connector))
    db.flush = AsyncMock()

    with patch("services.connector_provisioning.logger.info") as log_info:
        result = await ConnectorProvisioningService(db).update_runtime_config(
            workspace_id=workspace_id,
            connector_id=connector_id,
            runtime_config={"vision_enabled": False},
            user_id="admin-1",
        )

    assert connector.runtime_config["vision_enabled"] is False
    assert connector.runtime_config["buffer"] == {
        "ttl_seconds": 86400,
        "max_len": 10_000,
    }
    assert connector.config_version == 8
    assert result.config_version == 8
    db.flush.assert_awaited_once()
    statement = db.execute.await_args.args[0]
    assert "workspace_connectors.workspace_id" in str(statement)
    assert "FOR UPDATE" in str(statement)
    log_info.assert_called_once_with(
        "workspace_connector_runtime_updated",
        connector_id=str(connector_id),
        workspace_id=str(workspace_id),
        updated_by="admin-1",
        changed_fields=["vision_enabled"],
        cleared=False,
        config_version=8,
    )


@pytest.mark.asyncio
async def test_update_runtime_config_null_clears_back_to_worker_defaults():
    """#1350 review: runtime_config=None returns the row to NULL (the worker
    built-in defaults state) — a tuned connector is not a one-way door."""
    connector_id = uuid4()
    workspace_id = uuid4()
    connector = SimpleNamespace(
        id=connector_id,
        workspace_id=workspace_id,
        runtime_config={"vision_enabled": False},
        context_id=None,
        config_version=3,
    )
    db = MagicMock()
    db.execute = AsyncMock(return_value=_result(one=connector))
    db.flush = AsyncMock()

    with patch("services.connector_provisioning.logger.info") as log_info:
        result = await ConnectorProvisioningService(db).update_runtime_config(
            workspace_id=workspace_id,
            connector_id=connector_id,
            runtime_config=None,
            user_id="admin-1",
        )

    assert connector.runtime_config is None
    assert result.runtime_config is None
    assert connector.config_version == 4
    kwargs = log_info.call_args.kwargs
    assert kwargs["cleared"] is True
    # Diff shows the field returning to its default.
    assert kwargs["changed_fields"] == ["vision_enabled"]


@pytest.mark.asyncio
async def test_update_runtime_config_stale_expected_version_conflicts():
    """#1350 review: the full-document replacement gets an optimistic guard —
    a stale snapshot 409s instead of silently reverting concurrent changes."""
    from utils.exceptions import ConflictError

    connector = SimpleNamespace(
        id=uuid4(),
        workspace_id=uuid4(),
        runtime_config=None,
        config_version=5,
    )
    db = MagicMock()
    db.execute = AsyncMock(return_value=_result(one=connector))
    db.flush = AsyncMock()

    with pytest.raises(ConflictError):
        await ConnectorProvisioningService(db).update_runtime_config(
            workspace_id=connector.workspace_id,
            connector_id=connector.id,
            runtime_config={"vision_enabled": False},
            user_id="admin-1",
            expected_config_version=4,
        )
    assert connector.config_version == 5  # untouched
    db.flush.assert_not_awaited()


@pytest.mark.asyncio
async def test_update_runtime_config_survives_drifted_stored_document():
    """#1350 review: a stored doc the current schema rejects must not make
    the repair PATCH itself fail — previous falls back to defaults."""
    connector = SimpleNamespace(
        id=uuid4(),
        workspace_id=uuid4(),
        runtime_config={"future_field": True, "buffer": {"max_len": 10**15}},
        context_id=None,
        config_version=1,
    )
    db = MagicMock()
    db.execute = AsyncMock(return_value=_result(one=connector))
    db.flush = AsyncMock()

    result = await ConnectorProvisioningService(db).update_runtime_config(
        workspace_id=connector.workspace_id,
        connector_id=connector.id,
        runtime_config={"vision_enabled": False},
        user_id="admin-1",
    )
    assert result.config_version == 2
    assert connector.runtime_config["vision_enabled"] is False


@pytest.mark.asyncio
async def test_provision_connector_rejects_non_contract_locale():
    """#1377: locale is validated at the service choke point BEFORE any DB work,
    so a non-conforming value 422s instead of producing an un-vendable connector."""
    db = MagicMock()
    db.execute = AsyncMock()
    svc = ConnectorProvisioningService(db)

    with pytest.raises(ValidationError) as exc:
        await svc.provision_connector(
            workspace_id=uuid4(),
            user_id="u1",
            connector_type="slack",
            resource_id="slack-x",
            locale="fr",
        )

    assert "locale" in str(exc.value).lower()
    db.execute.assert_not_awaited()


class TestTeamUniquenessGuard:
    """#1360: the #1315 app-qualified uniqueness must not re-open
    cross-tenant pre-binding of an already-bound platform team."""

    @pytest.mark.asyncio
    async def test_cross_tenant_prebind_rejected_even_under_different_app_key(self):
        db = MagicMock()
        db.execute = AsyncMock(return_value=_result(one=uuid4()))  # other-tenant hit
        svc = ConnectorProvisioningService(db)
        svc.get_connector_for_dispatch = AsyncMock(return_value=None)  # app-qualified miss

        with pytest.raises(ConflictError):
            await svc._assert_team_unclaimed(
                workspace_id=uuid4(),
                connector_type="slack",
                app_key="second-app",
                external_team_id="T123",
            )

    @pytest.mark.asyncio
    async def test_same_workspace_multi_app_allowed(self):
        db = MagicMock()
        db.execute = AsyncMock(return_value=_result(one=None))  # no OTHER-workspace row
        svc = ConnectorProvisioningService(db)
        svc.get_connector_for_dispatch = AsyncMock(return_value=None)

        await svc._assert_team_unclaimed(
            workspace_id=uuid4(),
            connector_type="slack",
            app_key="second-app",
            external_team_id="T123",
        )

        # The cross-tenant probe excludes the caller's own workspace.
        sql = str(db.execute.await_args.args[0])
        assert "workspace_id !=" in sql

    @pytest.mark.asyncio
    async def test_exact_app_qualified_duplicate_rejected_first(self):
        db = MagicMock()
        db.execute = AsyncMock()
        svc = ConnectorProvisioningService(db)
        svc.get_connector_for_dispatch = AsyncMock(
            return_value=SimpleNamespace(id=uuid4(), workspace_id=uuid4(), resource_pk=uuid4())
        )

        with pytest.raises(ConflictError):
            await svc._assert_team_unclaimed(
                workspace_id=uuid4(),
                connector_type="slack",
                app_key="default",
                external_team_id="T123",
            )
        # Only the (type, team) advisory lock ran — the cross-tenant probe
        # never fires once the app-qualified duplicate rejects.
        assert db.execute.await_count == 1
        lock_sql = str(db.execute.await_args_list[0].args[0])
        assert "pg_advisory_xact_lock" in lock_sql

    # #1753: the two arms answer with a machine-readable ``details.reason`` so
    # the dialog can explain the conflict. "here" names the caller's own
    # connector; "elsewhere" carries nothing about the other tenant.

    @pytest.mark.asyncio
    async def test_same_workspace_duplicate_is_connected_here(self):
        workspace_id = uuid4()
        existing = SimpleNamespace(id=uuid4(), workspace_id=workspace_id, resource_pk=uuid4())
        db = MagicMock()
        # The lock, then the name lookup for the caller's own connector.
        db.execute = AsyncMock(side_effect=[_result(), _result(one="Acme Slack")])
        svc = ConnectorProvisioningService(db)
        svc.get_connector_for_dispatch = AsyncMock(return_value=existing)

        with pytest.raises(ConflictError) as exc:
            await svc._assert_team_unclaimed(
                workspace_id=workspace_id,
                connector_type="slack",
                app_key="default",
                external_team_id="T123",
            )

        assert exc.value.status_code == 409
        assert exc.value.error_code == "RES-002"
        assert exc.value.details == {
            "reason": "connector_team_connected_here",
            "connector_id": str(existing.id),
            "display_name": "Acme Slack",
        }
        assert "T123" not in exc.value.message
        # The advisory lock still runs first; the name lookup reads the
        # caller's own connector resource only.
        assert "pg_advisory_xact_lock" in str(db.execute.await_args_list[0].args[0])
        name_sql = str(db.execute.await_args_list[1].args[0])
        assert "resources" in name_sql

    @pytest.mark.asyncio
    async def test_same_app_duplicate_in_other_workspace_is_connected_elsewhere(self):
        other = SimpleNamespace(id=uuid4(), workspace_id=uuid4(), resource_pk=uuid4())
        db = MagicMock()
        db.execute = AsyncMock()
        svc = ConnectorProvisioningService(db)
        svc.get_connector_for_dispatch = AsyncMock(return_value=other)

        with pytest.raises(ConflictError) as exc:
            await svc._assert_team_unclaimed(
                workspace_id=uuid4(),
                connector_type="slack",
                app_key="default",
                external_team_id="T123",
            )

        _assert_elsewhere(exc.value, other)
        # Nothing of the other tenant is read — only the lock ran.
        assert db.execute.await_count == 1

    @pytest.mark.asyncio
    async def test_other_app_in_other_workspace_is_connected_elsewhere(self):
        other_id = uuid4()
        db = MagicMock()
        db.execute = AsyncMock(return_value=_result(one=other_id))
        svc = ConnectorProvisioningService(db)
        svc.get_connector_for_dispatch = AsyncMock(return_value=None)

        with pytest.raises(ConflictError) as exc:
            await svc._assert_team_unclaimed(
                workspace_id=uuid4(),
                connector_type="slack",
                app_key="second-app",
                external_team_id="T123",
            )

        _assert_elsewhere(exc.value, SimpleNamespace(id=other_id, workspace_id=None))


def _assert_elsewhere(exc: ConflictError, other: SimpleNamespace) -> None:
    """#1753: the "elsewhere" refusal discloses nothing about the other tenant."""
    assert exc.status_code == 409
    assert exc.error_code == "RES-002"
    assert exc.details == {"reason": "connector_team_connected_elsewhere"}
    text = f"{exc.message} {exc.details}"
    assert "T123" not in text
    assert str(other.id) not in text
    if other.workspace_id is not None:
        assert str(other.workspace_id) not in text


class _SettingsConn(SimpleNamespace):
    """Connector stub with a real-ish write-only llm_config setter (#1376)."""

    def set_llm_config(self, config):
        self._llm_config = config
        self.llm_config_encrypted = "ENC:test" if config else None

    def get_llm_config(self):
        return getattr(
            self,
            "_llm_config",
            {"provider": "stored", "model": "stored"} if self.llm_config_encrypted else None,
        )


def _settings_conn(**over):
    base = {
        "id": uuid4(),
        "workspace_id": uuid4(),
        "channel_ids": ["C-old"],
        "litellm_virtual_key_id": None,
        "llm_config_encrypted": None,
        "locale": None,
        "config_version": 3,
        "context_id": uuid4(),
        # Truthy = already provisioned for a context (has a write key), so a
        # re-point is allowed. Tests that exercise the no-credentials guard
        # override this to a falsy value.
        "kmc_api_key_encrypted": "ENC:kmc",
        "unrouted_private_channels": "default",
        "connector_type": "slack",
    }
    base.update(over)
    return _SettingsConn(**base)


@pytest.mark.asyncio
async def test_update_settings_partial_update_bumps_revision():
    """#1376: only provided fields change; locale rides the #1377 normalizer."""
    conn = _settings_conn(llm_config_encrypted="ENC:kept")
    db = MagicMock()
    db.execute = AsyncMock(return_value=_result(one=conn))
    db.flush = AsyncMock()

    with patch("services.connector_provisioning.logger.info") as log_info:
        result = await ConnectorProvisioningService(db).update_connector_settings(
            workspace_id=conn.workspace_id,
            connector_id=conn.id,
            user_id="admin-1",
            channel_ids=["C01", "C02"],
            locale="ja-JP",
        )

    assert conn.channel_ids == ["C01", "C02"]
    assert conn.locale == "ja"
    assert conn.llm_config_encrypted == "ENC:kept"  # untouched
    assert conn.litellm_virtual_key_id is None  # untouched
    assert conn.config_version == 4
    assert result.config_version == 4
    assert result.llm_config_present is True
    assert result.locale == "ja"
    statement = db.execute.await_args.args[0]
    assert "workspace_connectors.workspace_id" in str(statement)
    assert "FOR UPDATE" in str(statement)
    assert log_info.call_args.kwargs["changed_fields"] == ["channel_ids", "locale"]


@pytest.mark.asyncio
async def test_update_settings_null_clears_provided_fields():
    """#1376: explicit null clears; a tuned connector is not a one-way door."""
    conn = _settings_conn(llm_config_encrypted="ENC:x", litellm_virtual_key_id="vk-1", locale="ja")
    db = MagicMock()
    db.execute = AsyncMock(return_value=_result(one=conn))
    db.flush = AsyncMock()

    result = await ConnectorProvisioningService(db).update_connector_settings(
        workspace_id=conn.workspace_id,
        connector_id=conn.id,
        user_id="admin-1",
        channel_ids=None,
        litellm_virtual_key_id=None,
        llm_config=None,
        locale=None,
    )

    assert conn.channel_ids is None
    assert conn.litellm_virtual_key_id is None
    assert conn.llm_config_encrypted is None
    assert conn.locale is None
    assert conn.config_version == 4
    assert result.llm_config_present is False


@pytest.mark.asyncio
async def test_update_settings_sets_llm_config_write_only():
    """#1376: llm bundle is stored encrypted and never appears in the log."""
    conn = _settings_conn()
    db = MagicMock()
    db.execute = AsyncMock(return_value=_result(one=conn))
    db.flush = AsyncMock()

    with patch("services.connector_provisioning.logger.info") as log_info:
        result = await ConnectorProvisioningService(db).update_connector_settings(
            workspace_id=conn.workspace_id,
            connector_id=conn.id,
            user_id="admin-1",
            llm_config={"provider": "openai", "model": "gpt", "api_key": "sk-secret"},
        )

    assert conn.llm_config_encrypted == "ENC:test"
    assert result.llm_config_present is True
    assert "sk-secret" not in str(log_info.call_args)


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [[], ["", "C1"], ["   "], [123]])
async def test_update_settings_rejects_bad_channel_ids(bad):
    """#1376: empty list / blank or non-string ids 422 BEFORE any DB work —
    an empty selection would re-create the un-vendable connector this
    endpoint exists to repair (clearing is the explicit null)."""
    db = MagicMock()
    db.execute = AsyncMock()

    with pytest.raises(ValidationError) as exc:
        await ConnectorProvisioningService(db).update_connector_settings(
            workspace_id=uuid4(),
            connector_id=uuid4(),
            user_id="admin-1",
            channel_ids=bad,
        )

    assert "channel_ids" in str(exc.value).lower()
    db.execute.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [[], ["", "C1"], ["   "], [123]])
async def test_provision_connector_rejects_bad_channel_ids(bad):
    """#1376: CREATE validates channel_ids with the SAME guard as PATCH, so a
    connector can't be *born* in a shape PATCH refuses to produce (and junk /
    non-string ids never reach GET /workers/config). Rejected BEFORE any DB
    work — mirrors ``test_update_settings_rejects_bad_channel_ids``."""
    db = MagicMock()
    db.execute = AsyncMock()

    with pytest.raises(ValidationError) as exc:
        await ConnectorProvisioningService(db).provision_connector(
            workspace_id=uuid4(),
            user_id="admin-1",
            connector_type="slack",
            resource_id="r-1",
            channel_ids=bad,
        )

    assert "channel_ids" in str(exc.value).lower()
    db.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_update_settings_rejects_non_contract_locale():
    db = MagicMock()
    db.execute = AsyncMock()

    with pytest.raises(ValidationError):
        await ConnectorProvisioningService(db).update_connector_settings(
            workspace_id=uuid4(),
            connector_id=uuid4(),
            user_id="admin-1",
            locale="fr",
        )

    db.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_update_settings_requires_at_least_one_field():
    """#1376: an empty PATCH must not silently bump config_version."""
    db = MagicMock()
    db.execute = AsyncMock()

    with pytest.raises(ValidationError):
        await ConnectorProvisioningService(db).update_connector_settings(
            workspace_id=uuid4(),
            connector_id=uuid4(),
            user_id="admin-1",
        )

    db.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_update_settings_stale_expected_version_conflicts():
    conn = _settings_conn(config_version=5)
    db = MagicMock()
    db.execute = AsyncMock(return_value=_result(one=conn))
    db.flush = AsyncMock()

    with pytest.raises(ConflictError):
        await ConnectorProvisioningService(db).update_connector_settings(
            workspace_id=conn.workspace_id,
            connector_id=conn.id,
            user_id="admin-1",
            channel_ids=["C01"],
            expected_config_version=4,
        )

    assert conn.channel_ids == ["C-old"]  # no mutation on conflict
    assert conn.config_version == 5
    db.flush.assert_not_awaited()


@pytest.mark.asyncio
async def test_update_settings_hides_cross_workspace_as_not_found():
    from utils.exceptions import NotFoundException

    db = MagicMock()
    db.execute = AsyncMock(return_value=_result(one=None))

    with pytest.raises(NotFoundException):
        await ConnectorProvisioningService(db).update_connector_settings(
            workspace_id=uuid4(),
            connector_id=uuid4(),
            user_id="admin-1",
            channel_ids=["C01"],
        )


@pytest.mark.asyncio
async def test_update_settings_repoint_context_binds_and_bumps():
    """#1428: a valid same-workspace context re-points the write target in
    place (no delete→recreate) and context_id counts as a provided field."""
    conn = _settings_conn()
    new_ctx = uuid4()
    db = MagicMock()
    # First execute: context validation SELECT (found). Second: connector lock.
    db.execute = AsyncMock(side_effect=[_result(one=new_ctx), _result(one=conn)])
    db.scalar = AsyncMock(return_value=new_ctx)
    db.flush = AsyncMock()

    with patch("services.connector_provisioning.logger.info") as log_info:
        result = await ConnectorProvisioningService(db).update_connector_settings(
            workspace_id=conn.workspace_id,
            connector_id=conn.id,
            user_id="admin-1",
            context_id=new_ctx,
        )

    assert conn.context_id == new_ctx
    assert conn.channel_ids == ["C-old"]  # untouched
    assert conn.config_version == 4
    assert result.context_id == new_ctx
    assert result.config_version == 4
    assert log_info.call_args.kwargs["changed_fields"] == ["context_id"]
    db.flush.assert_awaited_once()


@pytest.mark.asyncio
async def test_update_settings_repoint_cross_workspace_context_not_found():
    """#1428: a context outside the workspace (or soft-deleted) surfaces as
    NotFound BEFORE the connector row is locked or mutated."""
    from utils.exceptions import NotFoundException

    conn = _settings_conn()
    original_ctx = conn.context_id
    db = MagicMock()
    db.execute = AsyncMock(return_value=_result(one=None))  # context not found
    db.flush = AsyncMock()

    with pytest.raises(NotFoundException):
        await ConnectorProvisioningService(db).update_connector_settings(
            workspace_id=conn.workspace_id,
            connector_id=conn.id,
            user_id="admin-1",
            context_id=uuid4(),
        )

    assert conn.context_id == original_ctx  # no mutation
    db.flush.assert_not_awaited()


@pytest.mark.asyncio
async def test_update_settings_clear_context_to_null():
    """#1428: explicit null clears the binding (no context-validation query)."""
    conn = _settings_conn()
    db = MagicMock()
    db.execute = AsyncMock(return_value=_result(one=conn))
    db.flush = AsyncMock()

    with patch("services.connector_provisioning.logger.info") as log_info:
        result = await ConnectorProvisioningService(db).update_connector_settings(
            workspace_id=conn.workspace_id,
            connector_id=conn.id,
            user_id="admin-1",
            context_id=None,
        )

    assert conn.context_id is None
    assert result.context_id is None
    assert conn.config_version == 4
    assert log_info.call_args.kwargs["changed_fields"] == ["context_id"]
    # Only the connector-lock SELECT ran — null clear needs no context lookup.
    assert db.execute.await_count == 1


@pytest.mark.asyncio
async def test_update_settings_repoint_without_write_credentials_rejected():
    """#1428: re-pointing a context-less connector (no KMC write key) to a
    context is rejected — it would 200 yet leave the connector un-worker-usable
    (GET /workers/config needs both context_id and the key). No mutation, no
    config bump."""
    conn = _settings_conn(context_id=None, kmc_api_key_encrypted=None)
    new_ctx = uuid4()
    db = MagicMock()
    db.execute = AsyncMock(side_effect=[_result(one=new_ctx), _result(one=conn)])
    db.flush = AsyncMock()

    with pytest.raises(ValidationError) as exc:
        await ConnectorProvisioningService(db).update_connector_settings(
            workspace_id=conn.workspace_id,
            connector_id=conn.id,
            user_id="admin-1",
            context_id=new_ctx,
        )

    assert "write credentials" in str(exc.value).lower()
    assert conn.context_id is None  # untouched
    assert conn.config_version == 3  # not bumped
    db.flush.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_llm",
    [{}, {"provider": "openai"}, {"model": "gpt"}, {"provider": " ", "model": "gpt"}],
)
async def test_update_settings_rejects_unvendable_llm_config(bad_llm):
    """#1376 review: a junk bundle would read llm_config_present=true while the
    tenant stays un-vendable — reject before any DB work."""
    db = MagicMock()
    db.execute = AsyncMock()

    with pytest.raises(ValidationError) as exc:
        await ConnectorProvisioningService(db).update_connector_settings(
            workspace_id=uuid4(),
            connector_id=uuid4(),
            user_id="admin-1",
            llm_config=bad_llm,
        )

    assert "llm_config" in str(exc.value).lower()
    db.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_update_settings_accepts_llm_config_without_api_key():
    """#1376 review: api_key is provider-dependent (e.g. local ollama) — only
    provider/model are the universal minimum."""
    conn = _settings_conn()
    db = MagicMock()
    db.execute = AsyncMock(return_value=_result(one=conn))
    db.flush = AsyncMock()

    result = await ConnectorProvisioningService(db).update_connector_settings(
        workspace_id=conn.workspace_id,
        connector_id=conn.id,
        user_id="admin-1",
        llm_config={"provider": "ollama", "model": "qwen3"},
    )

    assert result.llm_config_present is True


@pytest.mark.asyncio
async def test_provision_connector_rejects_unvendable_llm_config():
    """#1376 review: the create path shares the same un-vendable guard."""
    db = MagicMock()
    db.execute = AsyncMock()

    with pytest.raises(ValidationError):
        await ConnectorProvisioningService(db).provision_connector(
            workspace_id=uuid4(),
            user_id="u1",
            connector_type="slack",
            resource_id="slack-x",
            llm_config={"foo": "bar"},
        )

    db.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_auto_context_creation_passes_actor_independently_of_owner():
    workspace = SimpleNamespace(id=uuid4(), owner_user_id="workspace-owner")
    created = SimpleNamespace(id=uuid4())
    with patch(
        "services.context_service.ContextService.create_context",
        new_callable=AsyncMock,
        return_value=created,
    ) as create:
        result = await ConnectorProvisioningService(MagicMock())._resolve_context(
            workspace=workspace,
            user_id="acting-admin",
            context_id=None,
            auto_create_context_name="chat",
        )
    assert result == created.id
    assert create.await_args.kwargs["created_by"] == "workspace-owner"
    assert create.await_args.kwargs["actor_user_id"] == "acting-admin"


# ---------------------------------------------------------------------------
# #1759: per-channel destinations — the deployment flag and the shapes
# (the destination checks and the stored rows: tests/integration/
# test_1759_channel_routes_db.py)
# ---------------------------------------------------------------------------


def _routing_flag(enabled: bool):
    return patch(
        "config.settings.get_settings",
        return_value=SimpleNamespace(connector_channel_routing_enabled=enabled),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kwargs", "field"),
    [
        ({"channel_routes": [{"channel_id": "C01", "action": "skip"}]}, "channel_routes"),
        (
            {"channel_routes": [{"channel_id": "C01", "context_id": str(uuid4())}]},
            "channel_routes",
        ),
        ({"unrouted_private_channels": "skip"}, "unrouted_private_channels"),
    ],
)
async def test_update_settings_refuses_routing_while_the_flag_is_off(kwargs, field):
    db = MagicMock()
    db.execute = AsyncMock()
    with _routing_flag(False), pytest.raises(ValidationError) as exc:
        await ConnectorProvisioningService(db).update_connector_settings(
            workspace_id=uuid4(), connector_id=uuid4(), user_id="admin-1", **kwargs
        )
    assert "channel routing is not enabled on this deployment" in str(exc.value)
    assert exc.value.details["field"] == field
    db.execute.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("routes", [[], None])
async def test_update_settings_clearing_routes_is_allowed_with_the_flag_off(routes):
    conn = _settings_conn(unrouted_private_channels="skip")
    db = MagicMock()
    db.execute = AsyncMock(return_value=_result(one=conn))
    db.flush = AsyncMock()
    with (
        _routing_flag(False),
        patch(
            "services.connector_provisioning.stored_routes",
            new=AsyncMock(return_value={("C01", "skip", None)}),
        ),
        patch("services.operation_history_writer.record_operation") as record,
    ):
        result = await ConnectorProvisioningService(db).update_connector_settings(
            workspace_id=conn.workspace_id,
            connector_id=conn.id,
            user_id="admin-1",
            channel_routes=routes,
            unrouted_private_channels="default",
        )
    assert conn.unrouted_private_channels == "default"
    assert result.unrouted_private_channels == "default"
    assert result.config_version == 4
    assert record.call_args.kwargs["changed_fields"] == ["channel_routes"]


@pytest.mark.asyncio
async def test_update_settings_switch_null_is_invalid():
    db = MagicMock()
    db.execute = AsyncMock()
    with _routing_flag(True), pytest.raises(ValidationError) as exc:
        await ConnectorProvisioningService(db).update_connector_settings(
            workspace_id=uuid4(),
            connector_id=uuid4(),
            user_id="admin-1",
            unrouted_private_channels=None,
        )
    assert exc.value.details["field"] == "unrouted_private_channels"
    db.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_update_settings_malformed_routes_fail_before_any_db_work():
    db = MagicMock()
    db.execute = AsyncMock()
    with _routing_flag(True), pytest.raises(ValidationError) as exc:
        await ConnectorProvisioningService(db).update_connector_settings(
            workspace_id=uuid4(),
            connector_id=uuid4(),
            user_id="admin-1",
            channel_routes=[{"channel_id": "C01", "action": "skip", "context_id": str(uuid4())}],
        )
    assert exc.value.details["field"] == "channel_routes"
    db.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_update_settings_at_least_one_field_names_the_routing_fields():
    db = MagicMock()
    db.execute = AsyncMock()
    with pytest.raises(ValidationError) as exc:
        await ConnectorProvisioningService(db).update_connector_settings(
            workspace_id=uuid4(), connector_id=uuid4(), user_id="admin-1"
        )
    assert "channel_routes" in str(exc.value)
    assert "unrouted_private_channels" in str(exc.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("channel_id", ["#secret", "c01abc"])
async def test_update_settings_refuses_a_slack_route_no_channel_can_match(channel_id):
    """#1759 review: a Slack route names a conversation id. A channel name or
    a lowercased id would never match, and the channel would silently keep
    landing in the default context."""
    conn = _settings_conn()
    db = MagicMock()
    db.execute = AsyncMock(return_value=_result(one=conn))
    db.flush = AsyncMock()
    with (
        _routing_flag(True),
        patch("services.connector_provisioning.stored_routes", new=AsyncMock(return_value=set())),
        pytest.raises(ValidationError) as exc,
    ):
        await ConnectorProvisioningService(db).update_connector_settings(
            workspace_id=conn.workspace_id,
            connector_id=conn.id,
            user_id="admin-1",
            channel_routes=[{"channel_id": channel_id, "action": "skip"}],
        )
    assert exc.value.details["field"] == "channel_routes"
    assert channel_id in str(exc.value)
    db.flush.assert_not_awaited()


@pytest.mark.asyncio
async def test_update_settings_routes_need_a_write_key_and_a_default_context():
    """Same reasoning as the #1428 re-point guard: a connector the worker
    cannot be served does not take routes. Checked under the row lock, after
    the destination checks, so it is reached here with a skip-only list."""
    conn = _settings_conn(kmc_api_key_encrypted=None)
    db = MagicMock()
    db.execute = AsyncMock(return_value=_result(one=conn))
    db.flush = AsyncMock()
    with _routing_flag(True), pytest.raises(ValidationError) as exc:
        await ConnectorProvisioningService(db).update_connector_settings(
            workspace_id=conn.workspace_id,
            connector_id=conn.id,
            user_id="admin-1",
            channel_routes=[{"channel_id": "C01", "action": "skip"}],
        )
    assert exc.value.details["field"] == "channel_routes"
    db.flush.assert_not_awaited()

    conn = _settings_conn(context_id=None)
    db.execute = AsyncMock(return_value=_result(one=conn))
    with _routing_flag(True), pytest.raises(ValidationError):
        await ConnectorProvisioningService(db).update_connector_settings(
            workspace_id=conn.workspace_id,
            connector_id=conn.id,
            user_id="admin-1",
            channel_routes=[{"channel_id": "C01", "action": "skip"}],
        )


@pytest.mark.asyncio
async def test_resolve_context_refuses_a_soft_deleted_context_like_an_unknown_one():
    """The create path binds only a live context of the workspace: a
    soft-deleted one is the same NotFound as an unknown one (the write path
    refuses it anyway, and the settings re-point already does)."""
    from utils.exceptions import NotFoundException

    workspace = SimpleNamespace(id=uuid4(), owner_user_id="owner-1")
    ctx = uuid4()
    db = MagicMock()
    db.execute = AsyncMock(return_value=_result(one=None))
    with pytest.raises(NotFoundException) as exc:
        await ConnectorProvisioningService(db)._resolve_context(
            workspace=workspace,
            user_id="admin-1",
            context_id=ctx,
            auto_create_context_name=None,
        )
    assert str(ctx) in str(exc.value)
    statement = str(db.execute.await_args.args[0])
    assert "contexts.workspace_id" in statement
    assert "contexts.deleted_at IS NULL" in statement


# ---------------------------------------------------------------------------
# #2971: PII masking edited after creation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_update_settings_stores_the_normalized_pii_config_and_bumps():
    conn = _settings_conn(pii_guardrail_config=None)
    db = MagicMock()
    db.execute = AsyncMock(return_value=_result(one=conn))
    db.flush = AsyncMock()

    with patch("services.connector_provisioning.logger.info") as log_info:
        await ConnectorProvisioningService(db).update_connector_settings(
            workspace_id=conn.workspace_id,
            connector_id=conn.id,
            user_id="admin-1",
            pii_guardrail_config={"enabled": True, "detectors": ["EMAIL_ADDRESS"]},
        )

    assert conn.pii_guardrail_config == {
        "enabled": True,
        "detectors": ["EMAIL_ADDRESS"],
        "redaction": "mask",
        "locale": "en",
        "fail_closed": True,
    }
    # The bump changes the worker's config revision, so its next poll refetches.
    assert conn.config_version == 4
    assert conn.channel_ids == ["C-old"]  # untouched
    assert log_info.call_args.kwargs["changed_fields"] == ["pii_guardrail_config"]


@pytest.mark.asyncio
async def test_update_settings_turns_pii_masking_off_with_enabled_false():
    stored = {
        "enabled": True,
        "detectors": ["PERSON"],
        "redaction": "mask",
        "locale": "ja",
        "fail_closed": True,
    }
    conn = _settings_conn(pii_guardrail_config=stored)
    db = MagicMock()
    db.execute = AsyncMock(return_value=_result(one=conn))
    db.flush = AsyncMock()

    await ConnectorProvisioningService(db).update_connector_settings(
        workspace_id=conn.workspace_id,
        connector_id=conn.id,
        user_id="admin-1",
        pii_guardrail_config={"enabled": False, "detectors": [], "locale": "ja"},
    )

    assert conn.pii_guardrail_config["enabled"] is False
    assert conn.pii_guardrail_config["locale"] == "ja"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad",
    [
        pytest.param({"enabled": True, "detectors": []}, id="enabled-without-detectors"),
        pytest.param({"enabled": True, "detector": ["PERSON"]}, id="unknown-key"),
        pytest.param({"enabled": True, "detectors": ["PERSON"], "redaction": "x"}, id="redaction"),
        pytest.param(None, id="null"),
    ],
)
async def test_update_settings_refuses_an_invalid_pii_config_before_any_db_work(bad):
    db = MagicMock()
    db.execute = AsyncMock()

    with pytest.raises(ValidationError) as exc:
        await ConnectorProvisioningService(db).update_connector_settings(
            workspace_id=uuid4(),
            connector_id=uuid4(),
            user_id="admin-1",
            pii_guardrail_config=bad,
        )

    assert exc.value.details["field"] == "pii_guardrail_config"
    db.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_update_settings_pii_config_counts_as_a_provided_field():
    db = MagicMock()
    db.execute = AsyncMock()
    with pytest.raises(ValidationError) as exc:
        await ConnectorProvisioningService(db).update_connector_settings(
            workspace_id=uuid4(), connector_id=uuid4(), user_id="admin-1"
        )
    assert "pii_guardrail_config" in str(exc.value)


class TestSeatCapUpgradeHint:
    """#3111: the seat-cap hint counts the kept ``addon_connector_bonus``."""

    def test_hint_is_the_first_tier_whose_seats_plus_bonus_hold_one_more(self) -> None:
        from config.plan_tiers import get_plan_tier

        basic = get_plan_tier("basic").max_connectors
        pro = get_plan_tier("pro").max_connectors
        bonus = pro - basic  # basic + bonus == pro's base (3 + 7 = 10)

        with pytest.raises(MemoryCloudException) as exc:
            ConnectorProvisioningService._raise_seat_cap(
                basic + bonus, basic + bonus, "basic", bonus=bonus
            )

        assert exc.value.details["required_plan"] == "pro"

    def test_no_bonus_keeps_the_old_hint_and_the_top_tier_has_none(self) -> None:
        from config.plan_tiers import PLAN_ORDER, get_plan_tier

        basic = get_plan_tier("basic").max_connectors
        with pytest.raises(MemoryCloudException) as exc:
            ConnectorProvisioningService._raise_seat_cap(basic, basic, "basic")
        assert exc.value.details["required_plan"] == "pro"

        top = PLAN_ORDER[-1]
        cap = get_plan_tier(top).max_connectors
        with pytest.raises(MemoryCloudException) as exc:
            ConnectorProvisioningService._raise_seat_cap(cap, cap, top, bonus=5)
        assert exc.value.details["required_plan"] is None
