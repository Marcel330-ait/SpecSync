"""Store resumable agent task checkpoints, budgets and fenced executions."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0008_agent_runtime"
down_revision = "0007_web_login"
branch_labels = None
depends_on = None

TASK_TABLE = "agent_tasks"
STATUS_NAME = "agent_tasks_status_check"
OLD_STATUS = "status IN ('queued','running','waiting_for_review','succeeded','failed','cancelled')"
TASK_COLUMNS = (
    sa.Column("task_kind", sa.Text(), nullable=False, server_default=sa.text("'legacy'")),
    sa.Column("source_file_ids", sa.ARRAY(sa.Uuid()), nullable=False, server_default=sa.text("'{}'::uuid[]")),
    sa.Column("input_payload", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
    sa.Column("resume_payload", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
    sa.Column("provider_override", sa.Text()),
    sa.Column("error_code", sa.Text()),
    sa.Column("lease_token", sa.Uuid()),
    sa.Column("lease_expires_at", sa.DateTime(timezone=True)),
    sa.Column("step_attempts", sa.Integer(), nullable=False, server_default=sa.text("0")),
    sa.Column("steps_used", sa.Integer(), nullable=False, server_default=sa.text("0")),
    sa.Column("model_calls_used", sa.Integer(), nullable=False, server_default=sa.text("0")),
    sa.Column("tool_calls_used", sa.Integer(), nullable=False, server_default=sa.text("0")),
    sa.Column("tokens_used", sa.Integer(), nullable=False, server_default=sa.text("0")),
    sa.Column("cost_micros_used", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
    sa.Column("max_steps", sa.Integer(), nullable=False, server_default=sa.text("240")),
    sa.Column("max_model_calls", sa.Integer(), nullable=False, server_default=sa.text("12")),
    sa.Column("max_tool_calls", sa.Integer(), nullable=False, server_default=sa.text("240")),
    sa.Column("max_tokens", sa.Integer(), nullable=False, server_default=sa.text("160000")),
    sa.Column("max_cost_micros", sa.BigInteger(), nullable=False, server_default=sa.text("2000000")),
    sa.Column("next_available_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
    sa.Column(
        "deadline_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now() + interval '7 days'")
    ),
    sa.Column("finished_at", sa.DateTime(timezone=True)),
)
TASK_CHECKS = {
    STATUS_NAME: "status IN ('queued','running','waiting_for_review','waiting_for_input','paused',"
    "'succeeded','failed','cancelled')",
    "ck_agent_tasks_kind": "task_kind IN ('legacy','product_ingestion','catalog_edit','sourcing','diagnose')",
    "ck_agent_tasks_inputs": "jsonb_typeof(input_payload) = 'object' AND jsonb_typeof(resume_payload) = 'object'",
    "ck_agent_tasks_provider_override": "provider_override = 'fallback'",
    "ck_agent_tasks_lease": "task_kind = 'legacy' OR (num_nonnulls(lease_token, lease_expires_at) = "
    "CASE WHEN status = 'running' THEN 2 ELSE 0 END)",
    "ck_agent_tasks_budget": "steps_used BETWEEN 0 AND max_steps AND model_calls_used BETWEEN 0 AND max_model_calls "
    "AND tool_calls_used BETWEEN 0 AND max_tool_calls AND tokens_used BETWEEN 0 AND max_tokens "
    "AND cost_micros_used BETWEEN 0 AND max_cost_micros AND step_attempts >= 0",
}


def upgrade() -> None:
    op.drop_constraint(STATUS_NAME, TASK_TABLE, type_="check")
    for column in TASK_COLUMNS:
        op.add_column(TASK_TABLE, column)
    for name, condition in TASK_CHECKS.items():
        op.create_check_constraint(name, TASK_TABLE, condition)
    op.create_index("idx_agent_tasks_requester", TASK_TABLE, ["company_id", "requested_by", "created_at", "task_id"])
    op.create_index(
        "idx_agent_tasks_queue",
        TASK_TABLE,
        ["next_available_at", "task_id"],
        postgresql_where=sa.text("status = 'queued' AND task_kind <> 'legacy'"),
    )
    op.create_index(
        "idx_agent_tasks_lease",
        TASK_TABLE,
        ["lease_expires_at", "task_id"],
        postgresql_where=sa.text("status = 'running' AND task_kind <> 'legacy'"),
    )
    op.create_table(
        "agent_executions",
        sa.Column("execution_id", sa.Uuid(), primary_key=True),
        sa.Column("company_id", sa.Uuid(), nullable=False),
        sa.Column("task_id", sa.Uuid(), nullable=False),
        sa.Column("role", sa.Text(), nullable=False),
        sa.Column("step", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False, server_default=sa.text("'running'")),
        sa.Column("attempt", sa.Integer(), nullable=False),
        sa.Column("trace_payload", JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("finished_at", sa.DateTime(timezone=True)),
        sa.Column("error_code", sa.Text()),
        sa.ForeignKeyConstraint(["company_id", "task_id"], ["agent_tasks.company_id", "agent_tasks.task_id"]),
        sa.CheckConstraint(
            "status IN ('running','succeeded','failed','interrupted')", name="ck_agent_executions_status"
        ),
        sa.CheckConstraint("(status = 'running') = (finished_at IS NULL)", name="ck_agent_executions_finished"),
        sa.CheckConstraint("attempt > 0", name="ck_agent_executions_attempt"),
        sa.CheckConstraint("jsonb_typeof(trace_payload) = 'array'", name="ck_agent_executions_trace"),
    )
    op.create_index(
        "idx_agent_executions_task", "agent_executions", ["company_id", "task_id", "started_at", "execution_id"]
    )


def downgrade() -> None:
    op.drop_table("agent_executions")
    for index in ("idx_agent_tasks_lease", "idx_agent_tasks_queue", "idx_agent_tasks_requester"):
        op.drop_index(index, table_name=TASK_TABLE)
    for name in TASK_CHECKS:
        op.drop_constraint(name, TASK_TABLE, type_="check")
    op.execute("UPDATE agent_tasks SET status = 'cancelled' WHERE status IN ('paused', 'waiting_for_input')")
    for column in reversed(TASK_COLUMNS):
        op.drop_column(TASK_TABLE, column.name)
    op.create_check_constraint(STATUS_NAME, TASK_TABLE, OLD_STATUS)
