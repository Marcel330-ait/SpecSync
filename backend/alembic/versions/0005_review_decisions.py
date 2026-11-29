"""Persist explicit import issue resolutions with the approved issue snapshot."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0005_review_decisions"
down_revision = "0004_worker_lookup"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "change_sets",
        sa.Column("review_decisions", JSONB(), server_default=sa.text("'[]'::jsonb"), nullable=False),
    )
    op.add_column("change_sets", sa.Column("review_issues_sha256", sa.CHAR(64), nullable=True))
    op.create_check_constraint(
        "ck_change_sets_review_decisions_array", "change_sets", "jsonb_typeof(review_decisions) = 'array'"
    )
    op.create_check_constraint(
        "ck_change_sets_review_decisions_approval",
        "change_sets",
        "(review_decisions = '[]'::jsonb AND review_issues_sha256 IS NULL) OR ("
        "review_decisions <> '[]'::jsonb AND review_issues_sha256 IS NOT NULL "
        "AND review_issues_sha256 ~ '^[0-9a-f]{64}$' "
        "AND approved_by IS NOT NULL AND approved_at IS NOT NULL)",
    )


def downgrade() -> None:
    op.drop_constraint("ck_change_sets_review_decisions_approval", "change_sets", type_="check")
    op.drop_constraint("ck_change_sets_review_decisions_array", "change_sets", type_="check")
    op.drop_column("change_sets", "review_issues_sha256")
    op.drop_column("change_sets", "review_decisions")
