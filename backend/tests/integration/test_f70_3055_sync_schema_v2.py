"""#3055 (f70): the feed kind CHECK admits the kinds of record schema version 2.

1. Before f70 the CHECK admits ``product`` and ``faq``; at f70 it also admits
   ``page`` and ``review`` and is validated.
2. A rerun of the upgrade is a no-op; the downgrade refuses while a page or
   review feed exists and changes nothing; it also refuses, without such a
   feed, while an installation's latest ``resource_schemas`` row is version 2
   (the row the sync routes read); without either it restores the two-kind
   CHECK.

Not executed in the local unit run: needs the DB container.
"""

from __future__ import annotations

from uuid import uuid4

import pytest
from sqlalchemy import delete, text
from sqlalchemy.orm import Session

from models.auth import User
from models.resource import Resource, ResourceSchema
from models.sync_feed import SyncFeed
from models.sync_feed_schemas import SCHEMA_V1, SCHEMA_V2
from models.sync_installation import SyncInstallation, SyncService
from tests.integration._legacy_context import insert_workspace
from tests.integration.test_alembic_migrations import (
    _downgrade_to,
    _reset_alembic_state,
    _sync_engine,
    _upgrade_to,
)

REVISION = "f70_3055_sync_schema_v2"
BEFORE = "f69_3053_usage_rollup"


def _check(conn) -> tuple[str, bool]:
    row = conn.execute(
        text(
            "SELECT pg_get_constraintdef(oid), convalidated FROM pg_constraint "
            "WHERE conname = 'ck_sync_feed_kind' AND conrelid = 'sync_feeds'::regclass"
        )
    ).one()
    return row[0], row[1]


def _installation(db: Session) -> dict:
    uid, sid = "f70-" + uuid4().hex, "f70-service-" + uuid4().hex
    wid, rid, cid, iid = uuid4(), uuid4(), uuid4(), uuid4()
    slug = "sync-" + rid.hex
    db.add(User(user_id=uid, email=uid + "@example.test"))
    db.flush()
    insert_workspace(db, id=wid, name="f70", owner_user_id=uid)
    db.add(
        SyncService(
            service_id=sid, browser_client_id=sid + "-browser", service_client_id=sid + "-worker"
        )
    )
    db.flush()
    db.add(Resource(id=rid, workspace_id=wid, resource_id=slug))
    # Raw SQL: the tests run this at older revisions, before columns the ORM
    # model has today (#3091's store_turns) exist.
    db.execute(
        text(
            "INSERT INTO contexts (id, workspace_id, name, resource_id, is_public, is_private) "
            "VALUES (:id, :ws, :name, :slug, true, false)"
        ),
        {"id": cid, "ws": wid, "name": slug, "slug": slug},
    )
    db.flush()
    db.add(
        SyncInstallation(
            id=iid,
            workspace_id=wid,
            service_id=sid,
            service_client_id=sid + "-worker",
            authorization_id=uuid4(),
            application_id="migration",
            operations=["records:write"],
            resource_pk=rid,
            context_id=cid,
            endpoint_id=uuid4(),
            resource_id=slug,
            state="active",
            generation=1,
        )
    )
    db.flush()
    return {"uid": uid, "sid": sid, "wid": wid, "rid": rid, "cid": cid, "iid": iid}


def test_f70_widens_the_kind_check_and_refuses_a_lossy_downgrade() -> None:
    engine = _sync_engine()
    try:
        _reset_alembic_state()
        _upgrade_to(BEFORE)
        with engine.connect() as conn:
            definition, validated = _check(conn)
        assert "'page'" not in definition and "'faq'" in definition and validated

        _upgrade_to(REVISION)
        with engine.connect() as conn:
            definition, validated = _check(conn)
        assert validated
        for kind in ("product", "faq", "page", "review"):
            assert f"'{kind}'" in definition

        with Session(engine) as db, db.begin():
            ids = _installation(db)
            db.add(
                SyncFeed(id=uuid4(), installation_id=ids["iid"], kind="page", config_hash="1" * 64)
            )
            db.add(
                SyncFeed(
                    id=uuid4(), installation_id=ids["iid"], kind="product", config_hash="1" * 64
                )
            )

        # A rerun is a no-op.
        with engine.begin() as conn:
            conn.execute(text("UPDATE alembic_version SET version_num = :v"), {"v": BEFORE})
        _upgrade_to(REVISION)
        with engine.connect() as conn:
            assert _check(conn)[1]

        with pytest.raises(RuntimeError, match="page or review feeds"):
            _downgrade_to(BEFORE)
        with engine.connect() as conn:
            assert conn.scalar(text("SELECT version_num FROM alembic_version")) == REVISION
            assert "'review'" in _check(conn)[0]

        with Session(engine) as db, db.begin():
            db.execute(
                delete(SyncFeed).where(
                    SyncFeed.installation_id == ids["iid"], SyncFeed.kind == "page"
                )
            )
            for version, entry in ((1, SCHEMA_V1), (2, SCHEMA_V2)):
                db.add(
                    ResourceSchema(
                        resource_pk=ids["rid"],
                        resource_id="sync-" + ids["rid"].hex,
                        schema_version=version,
                        field_definitions=entry.stored_definitions(),
                    )
                )

        # Only product feeds, but the installation stores version 2.
        with pytest.raises(RuntimeError, match="stores record schema version 2"):
            _downgrade_to(BEFORE)
        with engine.connect() as conn:
            assert conn.scalar(text("SELECT version_num FROM alembic_version")) == REVISION
            assert "'review'" in _check(conn)[0]

        with Session(engine) as db, db.begin():
            db.execute(
                delete(ResourceSchema).where(
                    ResourceSchema.resource_pk == ids["rid"], ResourceSchema.schema_version == 2
                )
            )
        _downgrade_to(BEFORE)
        with engine.connect() as conn:
            definition, validated = _check(conn)
        assert "'page'" not in definition and validated
        _upgrade_to(REVISION)
    finally:
        try:
            # Drops every table (the rows above included) and leaves the
            # database at head for the other modules.
            _reset_alembic_state()
            _upgrade_to("head")
        finally:
            engine.dispose()
