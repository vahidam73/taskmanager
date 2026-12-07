"""Store each user's last viewed version of a feedback item or task."""
from alembic import op
import sqlalchemy as sa

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade():
    for table, target in (("feedback_views", "feedback"), ("task_views", "tasks")):
        op.create_table(
            table,
            sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
            sa.Column("item_id", sa.Integer(), sa.ForeignKey(f"{target}.id", ondelete="CASCADE"), primary_key=True),
            sa.Column("seen_version", sa.DateTime(timezone=True), nullable=False),
        )


def downgrade():
    op.drop_table("task_views")
    op.drop_table("feedback_views")
