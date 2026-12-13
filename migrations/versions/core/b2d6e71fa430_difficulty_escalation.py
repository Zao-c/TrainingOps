"""Store a classroom escalation snapshot on the existing difficulty record."""

from alembic import op
import sqlalchemy as sa

revision = "b2d6e71fa430"
down_revision = "8d2f11c7a490"
branch_labels = None
depends_on = None


def upgrade():
    columns = sa.inspect(op.get_bind()).get_columns("difficulty_records")
    if not any(column["name"] == "escalation_context" for column in columns):
        op.add_column("difficulty_records", sa.Column("escalation_context", sa.JSON()))


def downgrade():
    op.drop_column("difficulty_records", "escalation_context")
