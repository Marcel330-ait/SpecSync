"""Add private Gmail sender and message metadata for the local pilot."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0014_gmail_pilot"
down_revision = "0013_inbound_sourcing"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("channel_connections", sa.Column("gmail_owner_id", sa.Uuid(), nullable=True))
    op.create_check_constraint(
        "ck_gmail_channel_private_owner", "channel_connections", "(provider = 'gmail') = (gmail_owner_id IS NOT NULL)"
    )
    op.create_foreign_key(
        "fk_gmail_channel_private_owner",
        "channel_connections",
        "company_members",
        ["company_id", "gmail_owner_id"],
        ["company_id", "user_id"],
    )
    op.add_column("customers", sa.Column("gmail_connection_id", sa.Uuid(), nullable=True))
    op.create_unique_constraint(
        "uq_customer_gmail_sender", "customers", ["company_id", "gmail_connection_id", "display_name"]
    )
    op.create_foreign_key(
        "fk_customer_gmail_connection",
        "customers",
        "channel_connections",
        ["company_id", "gmail_connection_id"],
        ["company_id", "connection_id"],
    )
    op.add_column("channel_messages", sa.Column("provider_details", JSONB(), nullable=True))


def downgrade() -> None:
    # Do not make private Gmail messages or contacts visible when rolling back the code.
    if op.get_bind().scalar(sa.text("SELECT EXISTS (SELECT 1 FROM channel_connections WHERE provider = 'gmail')")):
        raise RuntimeError("Cannot downgrade while a Gmail pilot connection and its private data are present.")
    op.drop_column("channel_messages", "provider_details")
    op.drop_constraint("fk_customer_gmail_connection", "customers", type_="foreignkey")
    op.drop_constraint("uq_customer_gmail_sender", "customers", type_="unique")
    op.drop_column("customers", "gmail_connection_id")
    op.drop_constraint("fk_gmail_channel_private_owner", "channel_connections", type_="foreignkey")
    op.drop_constraint("ck_gmail_channel_private_owner", "channel_connections", type_="check")
    op.drop_column("channel_connections", "gmail_owner_id")
