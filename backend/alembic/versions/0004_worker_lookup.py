"""Index eligible import item lookups by tenant, job and chunk."""

from alembic import op

revision = "0004_worker_lookup"
down_revision = "0003_review_disposition"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index(
        "idx_import_items_chunk_status",
        "import_items",
        ["company_id", "job_id", "chunk_id", "status"],
    )


def downgrade() -> None:
    op.drop_index("idx_import_items_chunk_status", table_name="import_items")
