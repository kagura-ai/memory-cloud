"""#3378: the kind of a workspace.

- ``workspaces.host_profile_id`` VARCHAR(64) NULL: the id of the host profile
  the workspace belongs to. NULL is the standard kind; every existing row stays
  NULL, nothing is backfilled, and nothing in this release writes a value.
- CHECK ``valid_workspace_host_profile_id``: NULL, or an id of the form the
  ``HOST_PROFILES`` parser accepts, never its reserved ``default`` (the standard
  kind has one spelling, NULL).
- ``ux_workspaces_owner_host_profile`` on ``workspaces (owner_user_id,
  host_profile_id)`` over live rows that have a profile: one live workspace per
  owner and profile. Standard and soft-deleted workspaces are outside it.

Locks: ``ADD COLUMN`` of a nullable column without a default and the
``NOT VALID`` add of the CHECK are metadata-only, a brief ``ACCESS EXCLUSIVE``
on ``workspaces`` bounded by the migration lock timeout. The validation scans
under ``SHARE UPDATE EXCLUSIVE`` in a transaction of its own. The index is built
``CONCURRENTLY`` (writes continue; no ``lock_timeout``). The INVALID-index probe
reads the database, so the revision does not run offline (``--sql``).

Order: run this migration BEFORE starting the new code, which names the column
in every read of ``workspaces``. The previous release never names it and keeps
working on the migrated schema.

Re-runnable (``IF NOT EXISTS``; the CHECK is dropped and added again; an INVALID
leftover of the index is dropped and built again).

Downgrade refuses, before changing anything, while any row has a value
(soft-deleted ones too): without the column that workspace would read as a
standard one. It is a registered floor (``check_downgrade_floors``), so a
command to a lower revision refuses the same way. Otherwise it drops the CHECK,
the index and the column in one transaction.

Revision ID: f99_3378_workspace_kind
Revises: f98_3346_memory_source
"""

import sqlalchemy as sa

from alembic import op
from db.migration_helpers import (
    WORKSPACE_KIND_DOWNGRADE_REFUSAL,
    check_downgrade_floors,
    index_is_invalid,
    profile_workspaces_exist,
    validate_constraint,
)

revision: str = "f99_3378_workspace_kind"
down_revision: str | None = "f98_3346_memory_source"
branch_labels: str | None = None
depends_on: str | None = None

_TABLE = "workspaces"
_COLUMN = "host_profile_id"
_CHECK = "valid_workspace_host_profile_id"
_INDEX = "ux_workspaces_owner_host_profile"


def upgrade() -> None:
    op.add_column(
        _TABLE, sa.Column(_COLUMN, sa.String(length=64), nullable=True), if_not_exists=True
    )
    op.execute(
        "ALTER TABLE workspaces "
        "DROP CONSTRAINT IF EXISTS valid_workspace_host_profile_id, "
        "ADD CONSTRAINT valid_workspace_host_profile_id CHECK ("
        "host_profile_id IS NULL OR (host_profile_id ~ '^[a-z0-9][a-z0-9._-]{0,63}$' "
        "AND host_profile_id <> 'default')) NOT VALID"
    )
    validate_constraint(_TABLE, _CHECK)
    invalid = index_is_invalid(_INDEX)
    with op.get_context().autocommit_block():
        if invalid:
            op.drop_index(_INDEX, table_name=_TABLE, postgresql_concurrently=True, if_exists=True)
        op.create_index(
            _INDEX,
            _TABLE,
            ["owner_user_id", _COLUMN],
            unique=True,
            postgresql_where=sa.text("host_profile_id IS NOT NULL AND deleted_at IS NULL"),
            postgresql_concurrently=True,
            if_not_exists=True,
        )


def downgrade() -> None:
    # This revision's own floor: refuses here while a workspace has a host profile.
    check_downgrade_floors()
    op.execute("ALTER TABLE workspaces DROP CONSTRAINT IF EXISTS valid_workspace_host_profile_id")
    # Again under the ALTER's ACCESS EXCLUSIVE lock: no such row can appear
    # between this probe and the drop. Nothing has been committed.
    if profile_workspaces_exist():
        raise RuntimeError(WORKSPACE_KIND_DOWNGRADE_REFUSAL)
    op.drop_index(_INDEX, table_name=_TABLE, if_exists=True)
    op.drop_column(_TABLE, _COLUMN, if_exists=True)
