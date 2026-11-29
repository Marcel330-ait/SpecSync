"""Index source-ordered import review pages and their supporting claims."""

import sqlalchemy as sa
from alembic import op

revision = "0006_review_pagination"
down_revision = "0005_review_decisions"
branch_labels = None
depends_on = None

POSITION_SQL = (
    "CASE WHEN (unit_payload ->> 'sequence') ~ '^[0-9]{1,9}$' "
    "THEN (unit_payload ->> 'sequence')::integer ELSE 2147483647 END"
)
FAILED_ITEMS = "status = 'failed_final'"


def upgrade() -> None:
    op.add_column(
        "import_items",
        sa.Column("review_position", sa.Integer(), sa.Computed(POSITION_SQL, persisted=True), nullable=False),
    )
    op.create_index(
        "idx_import_items_review_page", "import_items", ["company_id", "job_id", "review_position", "item_id"]
    )
    op.create_index(
        "idx_import_items_review_failed",
        "import_items",
        ["company_id", "job_id", "review_position", "item_id"],
        postgresql_where=sa.text(FAILED_ITEMS),
    )
    op.create_index(
        "idx_import_items_review_error",
        "import_items",
        ["company_id", "job_id", "error_code", "review_position", "item_id"],
        postgresql_where=sa.text(FAILED_ITEMS),
    )
    op.create_index("idx_product_drafts_review_status", "product_drafts", ["company_id", "status", "import_item_id"])
    op.create_index(
        "idx_extracted_claims_review", "extracted_claims", ["company_id", "draft_id", "attribute_path", "claim_id"]
    )


def downgrade() -> None:
    op.drop_index("idx_extracted_claims_review", table_name="extracted_claims")
    op.drop_index("idx_product_drafts_review_status", table_name="product_drafts")
    op.drop_index("idx_import_items_review_error", table_name="import_items")
    op.drop_index("idx_import_items_review_failed", table_name="import_items")
    op.drop_index("idx_import_items_review_page", table_name="import_items")
    op.drop_column("import_items", "review_position")
