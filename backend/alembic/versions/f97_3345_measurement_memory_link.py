"""#3345: observations attached to a memory, and receipts of combined writes.

- ``measurements.memory_id`` UUID NULL: the memory an observation was stored
  with. NULL is a standalone observation; every existing row stays NULL, no link
  is inferred.
- ``idx_measurements_memory_id`` on ``measurements (memory_id)`` where it is not
  NULL, for the cascade and the read of one memory's observations.
- ``fk_measurements_memory``: to ``memories (id)``, ``ON DELETE CASCADE``.
- ``memory_write_receipts`` (new): the ids a combined write made, by context,
  caller and idempotency key; ``memory_id`` cascades with the memory and is
  indexed (``idx_memory_write_receipts_memory``).

Order inside the revision: the index is built and valid before the foreign key
exists, so a memory delete never scans ``measurements`` for its rows.

Locks: ``ADD COLUMN`` of a nullable column without a default is metadata-only,
a brief ``ACCESS EXCLUSIVE`` on ``measurements``. Creating the receipts table
takes a brief ``SHARE ROW EXCLUSIVE`` on ``memories`` (its foreign key). The
index is built ``CONCURRENTLY`` (``SHARE UPDATE EXCLUSIVE`` on ``measurements``,
inserts continue; no ``lock_timeout``). The foreign key is added ``NOT VALID``
(brief ``ACCESS EXCLUSIVE`` on ``measurements``, of the ``DROP CONSTRAINT IF
EXISTS`` before it, and ``SHARE ROW EXCLUSIVE`` on ``memories``, bounded by the
migration ``lock_timeout``) and validated in a transaction of its own; every row
is NULL. A commit point separates the steps. The INVALID-index probe reads the database, so the
revision does not run offline (``--sql``).

Order: run this migration BEFORE starting the new code, which names the column
in every read of the lane. The previous release never names either.

Re-runnable (``IF NOT EXISTS`` / ``DROP CONSTRAINT IF EXISTS``; an INVALID
leftover of the index is dropped and built again).

Downgrade refuses while an observation has a ``memory_id``: without the column
those of a memory in the trash would read as standalone ones. Delete or detach
them first. It is a registered floor (``check_downgrade_floors``), so a command
from a higher revision refuses before anything changes. Otherwise it drops the
foreign key, the column with its index, and the receipts table in one
transaction. Lost: the idempotency keys of earlier combined writes. Standalone
observations stay.

It asks again under the ``ACCESS EXCLUSIVE`` locks on ``measurements`` and
``memories`` that the foreign key's drop takes, so a combined write that commits
while the command runs is not detached. The revisions above may be down by then:
it commits them before it asks, so a refusal here leaves the schema and the
version stamp of this revision, and ``alembic upgrade head`` goes back up. The
downgrade reads the database, so it does not run offline either.

Revision ID: f97_3345_measurement_memory_link
Revises: f96_3344_measurements_time_idx
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op
from db.migration_helpers import (
    MEASUREMENT_MEMORY_DOWNGRADE_REFUSAL,
    attached_observations_exist,
    check_downgrade_floors,
    commit_point,
    index_is_invalid,
    validate_constraint,
)

revision: str = "f97_3345_measurement_memory_link"
down_revision: str | None = "f96_3344_measurements_time_idx"
branch_labels: str | None = None
depends_on: str | None = None

_TABLE = "measurements"
_INDEX = "idx_measurements_memory_id"
_FK = "fk_measurements_memory"
_RECEIPTS = "memory_write_receipts"
_RECEIPTS_INDEX = "idx_memory_write_receipts_memory"
_UUID = postgresql.UUID(as_uuid=True)


def upgrade() -> None:
    op.add_column(_TABLE, sa.Column("memory_id", _UUID, nullable=True), if_not_exists=True)
    commit_point()
    op.create_table(
        _RECEIPTS,
        sa.Column("context_id", _UUID, nullable=False),
        sa.Column("user_id", sa.String(length=255), nullable=False),
        sa.Column("idempotency_key", sa.String(length=128), nullable=False),
        sa.Column("request_hash", sa.String(length=64), nullable=False),
        sa.Column("memory_id", _UUID, nullable=True),
        sa.Column(
            "measurement_ids",
            postgresql.ARRAY(_UUID),
            server_default=sa.text("'{}'::uuid[]"),
            nullable=False,
        ),
        sa.Column("created_at", sa.DateTime(), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("context_id", "user_id", "idempotency_key"),
        sa.ForeignKeyConstraint(
            ["memory_id"],
            ["memories.id"],
            name="fk_memory_write_receipts_memory",
            ondelete="CASCADE",
        ),
        if_not_exists=True,
    )
    op.create_index(_RECEIPTS_INDEX, _RECEIPTS, ["memory_id"], if_not_exists=True)
    # Release the locks above before the build.
    commit_point()
    invalid = index_is_invalid(_INDEX)
    with op.get_context().autocommit_block():
        if invalid:
            op.drop_index(_INDEX, table_name=_TABLE, postgresql_concurrently=True, if_exists=True)
        op.create_index(
            _INDEX,
            _TABLE,
            ["memory_id"],
            postgresql_where=sa.text("memory_id IS NOT NULL"),
            postgresql_concurrently=True,
            if_not_exists=True,
        )
    op.execute(f"ALTER TABLE {_TABLE} DROP CONSTRAINT IF EXISTS {_FK}")
    op.execute(
        f"ALTER TABLE {_TABLE} ADD CONSTRAINT {_FK} FOREIGN KEY (memory_id)"
        " REFERENCES memories (id) ON DELETE CASCADE NOT VALID"
    )
    validate_constraint(_TABLE, _FK)


def downgrade() -> None:
    # Keeps the finished downgrades of the revisions above, with their stamps.
    # f98 has committed half of its own: a refusal below would roll back the
    # rest and leave the stamp of f98 without f98's column.
    commit_point()
    # This revision's own floor: refuses here while an observation is attached.
    check_downgrade_floors()
    op.execute(f"ALTER TABLE {_TABLE} DROP CONSTRAINT IF EXISTS {_FK}")
    # Again under the ALTER's ACCESS EXCLUSIVE lock: no such row can appear
    # between this probe and the drop. This revision has committed nothing.
    if attached_observations_exist():
        raise RuntimeError(MEASUREMENT_MEMORY_DOWNGRADE_REFUSAL)
    # The index goes with the column.
    op.drop_column(_TABLE, "memory_id", if_exists=True)
    op.drop_table(_RECEIPTS, if_exists=True)
