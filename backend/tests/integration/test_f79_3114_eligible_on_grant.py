"""#3114 (f79): ``workspaces.eligible_on_grant`` and its one-time backfill.

1. The upgrade adds ``workspaces.eligible_on_grant`` (NOT NULL, default false)
   and the two nullable ``plan_changes`` columns.
2. Backfill: every workspace on Max whose plan is not from billing
   (``admin_grant``; soft-deleted rows included) is permitted; a billed Max
   workspace and every workspace below Max stay false.
3. A workspace granted Max after the upgrade starts false.
4. A rerun keeps a permission an administrator cleared; downgrade drops the
   three columns; the upgrade runs again.

Not executed in the local unit run: needs the DB container.
"""

from __future__ import annotations

import uuid

from sqlalchemy import text

from config.plan_tiers import PlanName
from models.auth import ENTITLEMENT_SOURCE_ADMIN_GRANT, ENTITLEMENT_SOURCE_EXTERNAL_BILLING
from tests.integration.test_alembic_migrations import (
    _downgrade_to,
    _reset_alembic_state,
    _sync_engine,
    _upgrade_to,
)

REVISION = "f79_3114_eligible_on_grant"
BEFORE = "f78_3091_store_turns"
OWNER = "f79-migration-test"


def _columns(conn) -> dict[tuple[str, str], tuple[str, str, str | None]]:
    rows = conn.execute(
        text(
            "SELECT table_name, column_name, is_nullable, data_type, column_default "
            "FROM information_schema.columns WHERE column_name = ANY(:names)"
        ),
        {"names": ["eligible_on_grant", "old_eligible_on_grant", "new_eligible_on_grant"]},
    ).all()
    return {(r[0], r[1]): (r[2], r[3], r[4]) for r in rows}


def _workspace(conn, plan: str, source: str, *, deleted: bool = False) -> uuid.UUID:
    # The columns the previous release names on an insert.
    wid = uuid.uuid4()
    conn.execute(
        text(
            "INSERT INTO workspaces (id, name, owner_user_id, plan_name, entitlement_source, "
            "deleted_at) VALUES (:id, :name, :owner, :plan, :source, "
            "CASE WHEN :deleted THEN now() ELSE NULL END)"
        ),
        {
            "id": wid,
            "name": f"f79-{wid.hex[:8]}",
            "owner": OWNER,
            "plan": plan,
            "source": source,
            "deleted": deleted,
        },
    )
    return wid


def _permitted(conn, wid: uuid.UUID) -> bool:
    return conn.scalar(text("SELECT eligible_on_grant FROM workspaces WHERE id = :id"), {"id": wid})


def test_constants_match_the_migration_literals() -> None:
    assert PlanName.PROMAX == "promax"
    assert ENTITLEMENT_SOURCE_EXTERNAL_BILLING == "external_billing"
    assert ENTITLEMENT_SOURCE_ADMIN_GRANT == "admin_grant"


def test_f79_backfill_round_trip() -> None:
    _reset_alembic_state()
    engine = _sync_engine()
    try:
        _upgrade_to(BEFORE)
        with engine.connect() as conn:
            assert _columns(conn) == {}
            granted_max = _workspace(conn, "promax", "admin_grant")
            granted_max_deleted = _workspace(conn, "promax", "admin_grant", deleted=True)
            billed_max = _workspace(conn, "promax", "external_billing")
            granted_pro = _workspace(conn, "pro", "admin_grant")
            billed_basic = _workspace(conn, "basic", "external_billing")
            free = _workspace(conn, "free", "admin_grant")
            conn.commit()

        _upgrade_to(REVISION)
        with engine.connect() as conn:
            cols = _columns(conn)
            assert cols[("workspaces", "eligible_on_grant")][:2] == ("NO", "boolean")
            assert cols[("workspaces", "eligible_on_grant")][2] == "false"
            for name in ("old_eligible_on_grant", "new_eligible_on_grant"):
                assert cols[("plan_changes", name)] == ("YES", "boolean", None)
            assert _permitted(conn, granted_max) is True
            assert _permitted(conn, granted_max_deleted) is True
            for wid in (billed_max, granted_pro, billed_basic, free):
                assert _permitted(conn, wid) is False, wid
            # Granted Max after the upgrade (the previous release's insert).
            later = _workspace(conn, "promax", "admin_grant")
            assert _permitted(conn, later) is False
            # An administrator clears the backfilled permission.
            conn.execute(
                text("UPDATE workspaces SET eligible_on_grant = false WHERE id = :id"),
                {"id": granted_max},
            )
            conn.commit()

        # A rerun of the revision does not backfill again.
        with engine.begin() as conn:
            conn.execute(text("UPDATE alembic_version SET version_num = :v"), {"v": BEFORE})
        _upgrade_to(REVISION)
        with engine.connect() as conn:
            assert _permitted(conn, granted_max) is False
            assert _permitted(conn, granted_max_deleted) is True

        _downgrade_to(BEFORE)
        with engine.connect() as conn:
            assert _columns(conn) == {}
        _upgrade_to(REVISION)
        with engine.connect() as conn:
            assert len(_columns(conn)) == 3
            # A fresh add backfills from the state at that time.
            assert _permitted(conn, granted_max) is True
            assert _permitted(conn, later) is True
            assert _permitted(conn, billed_max) is False
    finally:
        try:
            _reset_alembic_state()
            _upgrade_to("head")
            with engine.connect() as conn:
                conn.execute(text("DELETE FROM workspaces WHERE owner_user_id = :o"), {"o": OWNER})
                conn.commit()
        finally:
            engine.dispose()
