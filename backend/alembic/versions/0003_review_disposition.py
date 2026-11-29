"""Record auditable rejection reasons on drafts and proposals."""

import sqlalchemy as sa
from alembic import op

revision = "0003_review_disposition"
down_revision = "0002_workflow_guards"
branch_labels = None
depends_on = None

TABLES = ("product_drafts", "change_sets")


def upgrade() -> None:
    for table in TABLES:
        op.add_column(table, sa.Column("rejection_reason", sa.Text(), nullable=True))
        op.create_check_constraint(
            f"ck_{table}_rejection_reason",
            table,
            "rejection_reason IS NULL OR (status = 'rejected' AND length(btrim(rejection_reason)) BETWEEN 1 AND 1000)",
        )


def downgrade() -> None:
    for table in reversed(TABLES):
        op.drop_constraint(f"ck_{table}_rejection_reason", table, type_="check")
        op.drop_column(table, "rejection_reason")
