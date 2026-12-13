"""Add courseware and per-student reading state to the core database."""
from alembic import op
import sqlalchemy as sa

revision = "4b1cd80fa625"
down_revision = "c8f1a3e60b72"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "learning_courseware",
        sa.Column("lesson_id", sa.String(64), sa.ForeignKey("lessons.lesson_id"), primary_key=True),
        sa.Column("source", sa.String(160), nullable=False),
        sa.Column("pages", sa.JSON(), nullable=False),
        sa.Column("materials", sa.JSON(), nullable=False),
    )
    op.create_table(
        "learning_reading",
        sa.Column("tenant_id", sa.String(64), primary_key=True),
        sa.Column("user_id", sa.String(64), primary_key=True),
        sa.Column("lesson_id", sa.String(64), sa.ForeignKey("learning_courseware.lesson_id"), primary_key=True),
        sa.Column("page", sa.Integer(), nullable=False),
        sa.Column("visited", sa.JSON(), nullable=False),
        sa.Column("notes", sa.JSON(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("updated_at", sa.String(32), nullable=False),
    )


def downgrade():
    op.drop_table("learning_reading")
    op.drop_table("learning_courseware")
