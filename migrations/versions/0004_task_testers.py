"""Assign task testers."""
from alembic import op
import sqlalchemy as sa

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("tasks") as batch:
        batch.add_column(sa.Column("tester_id", sa.Integer(), nullable=True))
        batch.create_foreign_key("fk_tasks_tester", "users", ["tester_id"], ["id"])
        batch.create_index("ix_tasks_tester_id", ["tester_id"])


def downgrade():
    with op.batch_alter_table("tasks") as batch:
        batch.drop_index("ix_tasks_tester_id")
        batch.drop_constraint("fk_tasks_tester", type_="foreignkey")
        batch.drop_column("tester_id")
