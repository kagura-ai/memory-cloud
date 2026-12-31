"""#3401: the terms acceptance source ``start``.

An account that starts using a host profile itself accepts that profile's terms
in the confirmation. The acceptance is a ``terms_acceptances`` row with the
source ``start``, so the CHECK ``valid_terms_acceptance_source`` gains that
value.

The CHECK literal is kept byte-identical to the model's and to the ordered
``TERMS_ACCEPTANCE_SOURCES`` tuple in ``models/terms.py`` (pinned by
``tests/services/test_terms_service.py`` and ``tests/test_schema_drift.py``).
New values are APPENDED, never reordered.

Locks: the upgrade starts with a commit point, so the locks of the revisions
before it in the same ``alembic upgrade`` (the one the new table of
``g00_3385_host_profile_access`` takes on ``users`` for its foreign key) are
released before it waits for one of its own. Then one ``ALTER TABLE ... DROP CONSTRAINT ..., ADD CONSTRAINT ... NOT
VALID`` (a brief ``ACCESS EXCLUSIVE`` on ``terms_acceptances``, no scan), then
``validate_constraint`` in a transaction of its own (``SHARE UPDATE
EXCLUSIVE``: reads and writes continue). The new CHECK only widens the set, so
every existing row satisfies it. This revision locks no other table. A lock
timeout here leaves the revisions before it applied and stamped; the rerun
starts at this revision.

Order: before or after starting the new code; the previous release never writes
the new value and works with the wider CHECK. Re-runnable (``DROP CONSTRAINT IF
EXISTS``).

Downgrade refuses, before changing anything, while a row has the source
``start``: the previous CHECK does not accept it. It is a registered floor
(``check_downgrade_floors``), so a command to a lower revision refuses the same
way. The probe runs again under the table lock, held until the previous CHECK
is in place. The validation commits (``validate_constraint``): when a command
to a lower revision fails in a later step, after this revision's own step has
finished, the database stays stamped at this revision with the previous CHECK.
Run the downgrade again, or stamp the revision before this one and upgrade.

Revision ID: g01_3401_terms_source_start
Revises: g00_3385_host_profile_access
"""

import sqlalchemy as sa

from alembic import op
from db.migration_helpers import (
    TERMS_SOURCE_START_DOWNGRADE_REFUSAL,
    check_downgrade_floors,
    commit_point,
    terms_source_start_rows_exist,
    validate_constraint,
)

revision: str = "g01_3401_terms_source_start"
down_revision: str | None = "g00_3385_host_profile_access"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    """DROP + ADD as one ALTER TABLE: no moment without a source CHECK."""
    # Release the earlier revisions' locks (g00's on users) before waiting for
    # ACCESS EXCLUSIVE on terms_acceptances.
    commit_point()
    op.execute(
        sa.text(
            "ALTER TABLE terms_acceptances "
            "DROP CONSTRAINT IF EXISTS valid_terms_acceptance_source, "
            "ADD CONSTRAINT valid_terms_acceptance_source "
            "CHECK (source IN ('login', 'join', 'password', 'reaccept', 'start')) NOT VALID"
        )
    )
    validate_constraint("terms_acceptances", "valid_terms_acceptance_source")


def downgrade() -> None:
    # This revision's own floor: refuses here while a row has the source.
    check_downgrade_floors()
    op.execute("LOCK TABLE terms_acceptances IN ACCESS EXCLUSIVE MODE")
    # Again under the lock: no such row can appear between this probe and the swap.
    if terms_source_start_rows_exist():
        raise RuntimeError(TERMS_SOURCE_START_DOWNGRADE_REFUSAL)
    op.execute(
        sa.text(
            "ALTER TABLE terms_acceptances "
            "DROP CONSTRAINT IF EXISTS valid_terms_acceptance_source, "
            "ADD CONSTRAINT valid_terms_acceptance_source "
            "CHECK (source IN ('login', 'join', 'password', 'reaccept')) NOT VALID"
        )
    )
    validate_constraint("terms_acceptances", "valid_terms_acceptance_source")
