"""Store sanitized, ordered execution events for the Agent Workshop."""

import sqlalchemy as sa
from alembic import op

revision = "0011_agent_workshop"
down_revision = "0010_langgraph_schema"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "agent_tasks", sa.Column("workshop_sequence", sa.BigInteger(), nullable=False, server_default=sa.text("0"))
    )
    op.create_table(
        "agent_workshop_events",
        sa.Column("company_id", sa.Uuid(), primary_key=True),
        sa.Column("task_id", sa.Uuid(), primary_key=True),
        sa.Column("sequence", sa.BigInteger(), primary_key=True, autoincrement=False),
        sa.Column(
            "recorded_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("clock_timestamp()")
        ),
        sa.Column("event_type", sa.String(40), nullable=False),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("origin", sa.String(16), nullable=False),
        sa.Column("role", sa.String(32)),
        sa.Column("target_role", sa.String(32)),
        sa.Column("step", sa.String(100)),
        sa.Column("tool_name", sa.String(100)),
        sa.Column("error_code", sa.String(100)),
        sa.Column("operation_id", sa.Uuid()),
        sa.Column("execution_id", sa.Uuid()),
        sa.ForeignKeyConstraint(
            ["company_id", "task_id"], ["agent_tasks.company_id", "agent_tasks.task_id"], ondelete="CASCADE"
        ),
        sa.CheckConstraint("sequence > 0", name="ck_agent_workshop_sequence"),
        sa.CheckConstraint("origin IN ('langgraph','baseline','worker')", name="ck_agent_workshop_origin"),
    )


def downgrade() -> None:
    op.drop_table("agent_workshop_events")
    op.drop_column("agent_tasks", "workshop_sequence")
