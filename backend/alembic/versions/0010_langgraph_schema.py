"""Reserve a separate schema for durable LangGraph checkpoints."""

from alembic import op
from langgraph.checkpoint.postgres import PostgresSaver

revision = "0010_langgraph_schema"
down_revision = "0009_agent_sourcing"
branch_labels = None
depends_on = None
INITIAL_CHECKPOINT_SCHEMA_VERSION = 9


def upgrade() -> None:
    op.execute("CREATE SCHEMA specsync_graph")
    op.execute("SET LOCAL search_path TO specsync_graph, pg_catalog")
    # PostgresSaver migrations are append-only. The initial tables are empty,
    # so their indexes can be built inside this migration's transaction.
    for version, statement in enumerate(PostgresSaver.MIGRATIONS[: INITIAL_CHECKPOINT_SCHEMA_VERSION + 1]):
        op.execute(statement.replace("CREATE INDEX CONCURRENTLY", "CREATE INDEX"))
        op.execute(f"INSERT INTO checkpoint_migrations (v) VALUES ({version})")
    op.execute("SET LOCAL search_path TO DEFAULT")


def downgrade() -> None:
    op.execute("DROP SCHEMA specsync_graph CASCADE")
