"""Associate standalone and converted tasks with projects."""
from alembic import op
import sqlalchemy as sa

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("tasks") as batch:
        batch.add_column(sa.Column("project_id", sa.Integer(), nullable=True))
        batch.create_foreign_key("fk_tasks_project", "projects", ["project_id"], ["id"])
        batch.create_index("ix_tasks_project_id", ["project_id"])
    op.execute("UPDATE tasks SET project_id = (SELECT project_id FROM feedback WHERE feedback.id = tasks.feedback_id) "
               "WHERE feedback_id IS NOT NULL")


def downgrade():
    with op.batch_alter_table("tasks") as batch:
        batch.drop_index("ix_tasks_project_id")
        batch.drop_constraint("fk_tasks_project", type_="foreignkey")
        batch.drop_column("project_id")
