"""#3055: the feed kinds of record schema version 2 (``page`` and ``review``).

Replaces the CHECK ``ck_sync_feed_kind`` on ``sync_feeds``: ``kind IN
('product', 'faq')`` becomes ``kind IN ('product', 'faq', 'page', 'review')``.
The new CHECK is added ``NOT VALID`` and validated in a transaction of its own.
No column, no backfill: an installation's schema version is its existing
``resource_schemas`` row.

Locks: the upgrade starts with a commit point, so the locks of the revisions
before it in the same ``alembic upgrade`` (``f68``'s ``ACCESS EXCLUSIVE`` on
``memories``) are released before it waits for one of its own: behind a
transaction on ``sync_feeds`` it holds nothing on ``memories``, and a sync
transaction that touches ``memories`` next cannot deadlock with it. The
``DROP CONSTRAINT`` and the ``ADD CONSTRAINT ... NOT VALID`` then take a brief
``ACCESS EXCLUSIVE`` lock on ``sync_feeds`` under the migration
``lock_timeout``; the commit point before the VALIDATE releases it. The
VALIDATE scan then holds ``SHARE UPDATE EXCLUSIVE`` on ``sync_feeds`` (reads
and writes continue). No lock is taken on ``users``, ``workspaces``,
``contexts`` or any other table. A lock timeout here leaves the revisions
before it applied and stamped; the rerun starts at this revision.

Order: before or after the new code. The previous release writes only
``product`` and ``faq`` and keeps working against the wider CHECK; the new
code writes ``page`` or ``review`` only for an installation on schema version
2, which needs this revision.

Re-runnable (``DROP CONSTRAINT IF EXISTS``, ``ADD ... NOT VALID``).

Downgrade restores the two-kind CHECK. It refuses, before changing anything,
while a ``page`` or ``review`` feed exists, or while any installation's stored
schema is version 2 (the latest ``resource_schemas`` row of its resource by
``schema_version``, the row ``services.sync_feed_authority.current_schema``
reads), feeds or not: v0.187.0 compares that row with version 1's pair and
answers 409 on every feed route of such an installation.

Revision ID: f70_3055_sync_schema_v2
Revises: f69_3053_usage_rollup
"""

import sqlalchemy as sa

from alembic import op
from db.migration_helpers import commit_point, validate_constraint

revision: str = "f70_3055_sync_schema_v2"
down_revision: str | None = "f69_3053_usage_rollup"
branch_labels: str | None = None
depends_on: str | None = None

_TABLE = "sync_feeds"
_CONSTRAINT = "ck_sync_feed_kind"
_DROP = "ALTER TABLE sync_feeds DROP CONSTRAINT IF EXISTS ck_sync_feed_kind"
_ADD_VERSION_2_KINDS = (
    "ALTER TABLE sync_feeds ADD CONSTRAINT ck_sync_feed_kind "
    "CHECK (kind IN ('product', 'faq', 'page', 'review')) NOT VALID"
)
# An installation whose latest schema row (by version, as the sync routes read
# it) is past version 1. Bound, not interpolated: version 1 is the only one
# v0.187.0 serves.
_VERSION_1 = 1
_INSTALLATION_PAST_VERSION_1 = (
    "SELECT 1 FROM sync_installations i "
    "JOIN LATERAL (SELECT s.schema_version FROM resource_schemas s "
    "WHERE s.resource_pk = i.resource_pk ORDER BY s.schema_version DESC LIMIT 1) latest "
    "ON true WHERE latest.schema_version > :version_1 LIMIT 1"
)
_ADD_VERSION_1_KINDS = (
    "ALTER TABLE sync_feeds ADD CONSTRAINT ck_sync_feed_kind "
    "CHECK (kind IN ('product', 'faq')) NOT VALID"
)


def upgrade() -> None:
    # Release the earlier revisions' locks (f68's on memories) before waiting
    # for ACCESS EXCLUSIVE on sync_feeds.
    commit_point()
    op.execute(_DROP)
    op.execute(_ADD_VERSION_2_KINDS)
    validate_constraint(_TABLE, _CONSTRAINT)


def downgrade() -> None:
    bind = op.get_bind()
    leftover = bind.execute(
        sa.text("SELECT 1 FROM sync_feeds WHERE kind IN ('page', 'review') LIMIT 1")
    ).first()
    if leftover is not None:
        raise RuntimeError(
            "sync_feeds holds page or review feeds (schema version 2); "
            "the previous release cannot serve them, so this downgrade stops"
        )
    upgraded = bind.execute(
        sa.text(_INSTALLATION_PAST_VERSION_1), {"version_1": _VERSION_1}
    ).first()
    if upgraded is not None:
        raise RuntimeError(
            "a sync installation stores record schema version 2; "
            "the previous release answers 409 on its feed routes, so this downgrade stops"
        )
    op.execute(_DROP)
    op.execute(_ADD_VERSION_1_KINDS)
    validate_constraint(_TABLE, _CONSTRAINT)
