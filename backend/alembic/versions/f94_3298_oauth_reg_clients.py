"""#3298: operator-managed entries of the dynamic client registration allowlist.

- ``oauth_registration_clients``: id (UUID), name, name_key (the form under
  which names are compared; UNIQUE ``uq_oauth_registration_clients_name_key``),
  enabled, created_by / updated_by (a user id or ``operator:<address>``: no
  foreign key), created_at, updated_at.
- ``oauth_registration_client_uris``: redirect_uri (PRIMARY KEY: one URI is in
  one entry), client_id (``ON DELETE CASCADE``, indexed), position.

New, empty tables: nothing to backfill, and no existing table is touched or
locked. Without a row, registration accepts what it accepted before.

Order: run this migration BEFORE starting the new code, which reads the tables
when a registration names a redirect URI that no built-in client uses. The
previous release never names them.

Downgrade drops both tables and the entries in them. Clients that registered
through an entry are rows of ``oauth_clients`` and stay.

Revision ID: f94_3298_oauth_reg_clients
Revises: f93_3288_sleep_merge_winner_idx
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op
from db.migration_helpers import check_downgrade_floors

# revision identifiers, used by Alembic.
revision: str = "f94_3298_oauth_reg_clients"
down_revision: str | None = "f93_3288_sleep_merge_winner_idx"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    """Create the two tables."""
    op.create_table(
        "oauth_registration_clients",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("name", sa.String(length=100), nullable=False),
        sa.Column("name_key", sa.String(length=100), nullable=False),
        sa.Column("enabled", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("created_by", sa.String(length=255), nullable=True),
        sa.Column("updated_by", sa.String(length=255), nullable=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("name_key", name="uq_oauth_registration_clients_name_key"),
    )
    op.create_table(
        "oauth_registration_client_uris",
        sa.Column("redirect_uri", sa.String(length=512), nullable=False),
        sa.Column("client_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("redirect_uri", name="oauth_registration_client_uris_pkey"),
        sa.ForeignKeyConstraint(
            ["client_id"],
            ["oauth_registration_clients.id"],
            name="fk_oauth_registration_client_uris_client_id",
            ondelete="CASCADE",
        ),
    )
    op.create_index(
        "ix_oauth_registration_client_uris_client_id",
        "oauth_registration_client_uris",
        ["client_id"],
    )


def downgrade() -> None:
    """Drop the two tables."""
    check_downgrade_floors()
    op.drop_index(
        "ix_oauth_registration_client_uris_client_id",
        table_name="oauth_registration_client_uris",
    )
    op.drop_table("oauth_registration_client_uris")
    op.drop_table("oauth_registration_clients")
