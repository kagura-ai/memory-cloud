"""#3346: the creation source of a memory.

- ``memories.source_ref`` VARCHAR(32) NULL: the opaque id of the client
  registration that created the memory. NULL is unknown; every existing row
  stays NULL, nothing is inferred.
- ``memory_sources`` (new): one row per client registration and workspace, with
  the public id the memories carry. No foreign key joins the two: a stored
  reference outlives its registration row.
- ``idx_memories_context_source_ref`` on ``memories (context_id, source_ref)``
  where a source is recorded, for the source filter. Empty when it is built.

Locks: ``ADD COLUMN`` of a nullable column without a default is metadata-only,
a brief ``ACCESS EXCLUSIVE`` on ``memories``. Creating the table takes a brief
``SHARE ROW EXCLUSIVE`` on ``workspaces`` (its foreign key). The index is built
``CONCURRENTLY`` (``SHARE UPDATE EXCLUSIVE`` on ``memories``, writes continue;
no ``lock_timeout``). A commit point separates the steps. The INVALID-index
probe reads the database, so the revision does not run offline (``--sql``).

Order: run this migration BEFORE starting the new code, which names the column
in every read of ``memories``. The previous release never names it: the rows it
writes meanwhile are unknown.

Re-runnable (``IF NOT EXISTS``; an INVALID leftover of the index is dropped and
built again).

Downgrade drops the column and the table. Lost: the source of every memory; a
later upgrade starts from unknown again, with new references.

Revision ID: f98_3346_memory_source
Revises: f97_3345_measurement_memory_link
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op
from db.migration_helpers import check_downgrade_floors, commit_point, index_is_invalid

revision: str = "f98_3346_memory_source"
down_revision: str | None = "f97_3345_measurement_memory_link"
branch_labels: str | None = None
depends_on: str | None = None

_MEMORIES = "memories"
_INDEX = "idx_memories_context_source_ref"
_SOURCES = "memory_sources"
_UUID = postgresql.UUID(as_uuid=True)


def upgrade() -> None:
    op.add_column(
        _MEMORIES, sa.Column("source_ref", sa.String(length=32), nullable=True), if_not_exists=True
    )
    commit_point()
    op.create_table(
        _SOURCES,
        sa.Column("workspace_id", _UUID, nullable=False),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("subject", sa.String(length=64), nullable=False),
        sa.Column("public_id", sa.String(length=32), nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("workspace_id", "kind", "subject"),
        sa.UniqueConstraint("public_id", name="uq_memory_sources_public_id"),
        sa.CheckConstraint(
            "kind IN ('oauth_client', 'api_key', 'agent')", name="valid_memory_source_kind"
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name="fk_memory_sources_workspace",
            ondelete="CASCADE",
        ),
        if_not_exists=True,
    )
    op.create_index(
        "idx_memory_sources_kind_subject", _SOURCES, ["kind", "subject"], if_not_exists=True
    )
    # Release the locks above before the build.
    commit_point()
    invalid = index_is_invalid(_INDEX)
    with op.get_context().autocommit_block():
        if invalid:
            op.drop_index(
                _INDEX, table_name=_MEMORIES, postgresql_concurrently=True, if_exists=True
            )
        op.create_index(
            _INDEX,
            _MEMORIES,
            ["context_id", "source_ref"],
            postgresql_where=sa.text("source_ref IS NOT NULL"),
            postgresql_concurrently=True,
            if_not_exists=True,
        )


def downgrade() -> None:
    # Before the drop's commit: a refusal further down stops here.
    check_downgrade_floors()
    with op.get_context().autocommit_block():
        op.drop_index(_INDEX, table_name=_MEMORIES, postgresql_concurrently=True, if_exists=True)
    op.drop_column(_MEMORIES, "source_ref", if_exists=True)
    commit_point()
    op.drop_table(_SOURCES, if_exists=True)
