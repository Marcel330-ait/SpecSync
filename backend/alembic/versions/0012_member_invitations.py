"""Store expiring company member invitations and one-time token digests."""

import sqlalchemy as sa
from alembic import op

revision = "0012_member_invitations"
down_revision = "0011_agent_workshop"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "member_invitations",
        sa.Column("invitation_id", sa.Uuid(), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("company_id", sa.Uuid(), nullable=False),
        sa.Column("created_by", sa.Uuid(), nullable=False),
        sa.Column("username", sa.String(120), nullable=False),
        sa.Column("display_name", sa.String(160), nullable=False),
        sa.Column("role", sa.String(16), nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default=sa.text("'pending'")),
        sa.Column("token_hash", sa.LargeBinary(), nullable=False, unique=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["company_id", "created_by"],
            ["company_members.company_id", "company_members.user_id"],
        ),
        sa.CheckConstraint("role IN ('manager','employee')", name="ck_member_invitations_role"),
        sa.CheckConstraint("status IN ('pending','accepted','revoked','expired')", name="ck_member_invitations_status"),
        sa.CheckConstraint("expires_at > created_at", name="ck_member_invitations_expiry"),
        sa.CheckConstraint("octet_length(token_hash) = 32", name="ck_member_invitations_token_hash"),
    )
    op.create_index(
        "uq_member_invitations_pending_username",
        "member_invitations",
        ["company_id", "username"],
        unique=True,
        postgresql_where=sa.text("status = 'pending'"),
    )
    op.create_index(
        "idx_member_invitations_company_history",
        "member_invitations",
        ["company_id", "created_at", "invitation_id"],
    )


def downgrade() -> None:
    op.drop_table("member_invitations")
