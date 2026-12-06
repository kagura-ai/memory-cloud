"""#3118: the missing ``resources`` row of every context with a resource ID.

A resource ID set through ``PUT /api/v1/contexts/{id}`` or MCP
``update_context`` was written to ``contexts.resource_id`` only, with no
``resources`` row. The token and schema routes resolve the slug through that
row (#1863), so such a context could not list or mint tokens or save a schema.
The new code creates the row when the ID is set, when it is sent again, and
when a context is restored; this revision creates it for every context that
is not soft-deleted, has a resource ID and has no row of the same
``(workspace_id, resource_id)``. The row takes the context's display name
(its name when that is empty), as the new code does, and the context's
creator as ``created_by`` (the new code stores the acting user when the ID is
set, and the context's creator on a restore). Soft-deleted contexts are
skipped: a retired resource gets no row from here (a restore creates it).

Locks: a commit point first releases the locks of the revisions before it in
the same upgrade. The ``INSERT ... SELECT`` then reads ``contexts`` without
locking its rows and takes row locks only on the rows it inserts into
``resources``, under the migration ``lock_timeout``.

Order: either way round. A context that the previous release gives a resource
ID after this revision ran has no row until the new code saves it: saving the
context again with the same ID (REST or MCP) creates the row. To repair every
such context at once, run the backfill again with ``alembic downgrade
f80_key_issuer`` followed by ``alembic upgrade head`` (the downgrade changes
nothing).

Re-runnable: ``ON CONFLICT DO NOTHING`` on ``uq_resources_workspace_resource_id``
keeps every existing row as it is.

Downgrade checks the floors below it first
(``db.migration_helpers.check_downgrade_floors``) and changes nothing: the
rows are the ones the new code creates too, the previous release reads them
(setup_resource and the token routes bind to an existing row), and a row
cannot be told apart from one created by ``setup_resource`` or by a later ID
change.

Revision ID: f81_3118_resource_rows
Revises: f80_key_issuer
"""

import sqlalchemy as sa

from alembic import op
from db.migration_helpers import check_downgrade_floors, commit_point

revision: str = "f81_3118_resource_rows"
down_revision: str | None = "f80_key_issuer"
branch_labels: str | None = None
depends_on: str | None = None

_BACKFILL = """
INSERT INTO resources (workspace_id, resource_id, name, created_by)
SELECT c.workspace_id, c.resource_id, COALESCE(NULLIF(c.display_name, ''), c.name), c.created_by
FROM contexts c
WHERE c.resource_id IS NOT NULL
  AND c.deleted_at IS NULL
  AND NOT EXISTS (
      SELECT 1 FROM resources r
      WHERE r.workspace_id = c.workspace_id AND r.resource_id = c.resource_id
  )
ON CONFLICT ON CONSTRAINT uq_resources_workspace_resource_id DO NOTHING
"""


def upgrade() -> None:
    # Release the earlier revisions' locks before the inserts.
    commit_point()
    op.execute(sa.text(_BACKFILL))


def downgrade() -> None:
    check_downgrade_floors()
    # Nothing to undo: see the module docstring.
