"""Persist teacher courseware drafts independently of published reading material."""
from alembic import op
import sqlalchemy as sa

revision = "8d2f11c7a490"
down_revision = "4b1cd80fa625"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table("learning_courseware_drafts",
        sa.Column("lesson_id", sa.String(64), sa.ForeignKey("lessons.lesson_id"), primary_key=True),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("published_revision", sa.Integer(), nullable=False),
        sa.Column("source", sa.String(160), nullable=False),
        sa.Column("pages", sa.JSON(), nullable=False),
        sa.Column("materials", sa.JSON(), nullable=False))


def downgrade():
    op.drop_table("learning_courseware_drafts")
