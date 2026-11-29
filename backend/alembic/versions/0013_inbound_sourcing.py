"""Link an inbound sourcing wish to its automatically queued task."""

import sqlalchemy as sa
from alembic import op

revision = "0013_inbound_sourcing"
down_revision = "0012_member_invitations"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("wish_requests", sa.Column("sourcing_task_id", sa.Uuid(), nullable=True))
    op.create_unique_constraint("uq_wish_requests_sourcing_task", "wish_requests", ["company_id", "sourcing_task_id"])
    op.create_foreign_key(
        "fk_wish_requests_sourcing_task",
        "wish_requests",
        "agent_tasks",
        ["company_id", "sourcing_task_id"],
        ["company_id", "task_id"],
    )


def downgrade() -> None:
    op.drop_constraint("fk_wish_requests_sourcing_task", "wish_requests", type_="foreignkey")
    op.drop_constraint("uq_wish_requests_sourcing_task", "wish_requests", type_="unique")
    op.drop_column("wish_requests", "sourcing_task_id")
