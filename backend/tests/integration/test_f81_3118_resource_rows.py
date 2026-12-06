"""#3118 (f81): the missing ``resources`` row of every context with a resource ID.

1. A live context with a resource ID and no row gets one, named after its
   display name (its name when that is empty), created by its creator.
2. An existing row is kept as it is (no duplicate, name unchanged).
3. A soft-deleted context, and a context without a resource ID, get none.
4. A rerun inserts nothing more; the downgrade keeps the rows; the upgrade
   runs again.

Not executed in the local unit run: needs the DB container.
"""

from __future__ import annotations

import uuid

from sqlalchemy import text

from tests.integration.test_alembic_migrations import (
    _downgrade_to,
    _reset_alembic_state,
    _sync_engine,
    _upgrade_to,
)

REVISION = "f81_3118_resource_rows"
BEFORE = "f80_key_issuer"
OWNER = "f81-migration-test"


def _workspace(conn) -> uuid.UUID:
    wid = uuid.uuid4()
    conn.execute(
        text("INSERT INTO workspaces (id, name, owner_user_id) VALUES (:id, :name, :owner)"),
        {"id": wid, "name": f"f81-{wid.hex[:8]}", "owner": OWNER},
    )
    return wid


def _context(
    conn,
    workspace_id: uuid.UUID,
    resource_id: str | None,
    *,
    display_name: str | None = "Shown",
    deleted: bool = False,
) -> str:
    # The columns the previous release names on an insert.
    ctx_id = uuid.uuid4()
    name = f"f81-{ctx_id.hex[:8]}"
    conn.execute(
        text(
            "INSERT INTO contexts (id, workspace_id, name, display_name, created_by, "
            "is_private, is_public, resource_id, deleted_at) VALUES (:id, :ws, :name, :dn, "
            ":by, false, true, :rid, CASE WHEN :deleted THEN now() ELSE NULL END)"
        ),
        {
            "id": ctx_id,
            "ws": workspace_id,
            "name": name,
            "dn": display_name,
            "by": f"creator-{ctx_id.hex[:6]}",
            "rid": resource_id,
            "deleted": deleted,
        },
    )
    return name


def _rows(conn, workspace_id: uuid.UUID) -> dict[str, tuple[str | None, str | None]]:
    rows = conn.execute(
        text("SELECT resource_id, name, created_by FROM resources WHERE workspace_id = :ws"),
        {"ws": workspace_id},
    ).all()
    return {r[0]: (r[1], r[2]) for r in rows}


def test_f81_backfill_round_trip() -> None:
    _reset_alembic_state()
    engine = _sync_engine()
    tag = uuid.uuid4().hex[:8]
    try:
        _upgrade_to(BEFORE)
        with engine.connect() as conn:
            ws = _workspace(conn)
            other_ws = _workspace(conn)
            _context(conn, ws, f"missing-{tag}")
            unnamed = _context(conn, ws, f"unnamed-{tag}", display_name="")
            _context(conn, ws, f"kept-{tag}")
            conn.execute(
                text(
                    "INSERT INTO resources (workspace_id, resource_id, name, created_by) "
                    "VALUES (:ws, :rid, 'Kept', 'earlier')"
                ),
                {"ws": ws, "rid": f"kept-{tag}"},
            )
            _context(conn, ws, f"deleted-{tag}", deleted=True)
            _context(conn, ws, None)
            # The same slug in another workspace has a row there only.
            conn.execute(
                text("INSERT INTO resources (workspace_id, resource_id) VALUES (:ws, :rid)"),
                {"ws": other_ws, "rid": f"elsewhere-{tag}"},
            )
            _context(conn, ws, f"elsewhere-{tag}")
            conn.commit()

        _upgrade_to(REVISION)
        with engine.connect() as conn:
            rows = _rows(conn, ws)
            assert set(rows) == {
                f"missing-{tag}",
                f"unnamed-{tag}",
                f"kept-{tag}",
                f"elsewhere-{tag}",
            }
            assert rows[f"missing-{tag}"][0] == "Shown"
            assert rows[f"missing-{tag}"][1].startswith("creator-")
            assert rows[f"unnamed-{tag}"][0] == unnamed
            assert rows[f"kept-{tag}"] == ("Kept", "earlier")
            assert set(_rows(conn, other_ws)) == {f"elsewhere-{tag}"}

        # A rerun inserts nothing more.
        with engine.begin() as conn:
            conn.execute(text("UPDATE alembic_version SET version_num = :v"), {"v": BEFORE})
        _upgrade_to(REVISION)
        with engine.connect() as conn:
            assert _rows(conn, ws) == rows

        # The downgrade keeps the rows; the upgrade runs again.
        _downgrade_to(BEFORE)
        with engine.connect() as conn:
            assert _rows(conn, ws) == rows
        _upgrade_to(REVISION)
        with engine.connect() as conn:
            assert _rows(conn, ws) == rows
    finally:
        try:
            _reset_alembic_state()
            _upgrade_to("head")
            with engine.connect() as conn:
                conn.execute(
                    text(
                        "DELETE FROM contexts WHERE workspace_id IN "
                        "(SELECT id FROM workspaces WHERE owner_user_id = :o)"
                    ),
                    {"o": OWNER},
                )
                conn.execute(text("DELETE FROM workspaces WHERE owner_user_id = :o"), {"o": OWNER})
                conn.commit()
        finally:
            engine.dispose()
