"""Add operator-provisioned web login credentials."""

import sqlalchemy as sa
from alembic import op

revision = "0007_web_login"
down_revision = "0006_review_pagination"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("app_users", sa.Column("password_hash", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("app_users", "password_hash")
