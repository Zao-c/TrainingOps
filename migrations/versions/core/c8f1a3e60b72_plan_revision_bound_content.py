"""WP03-B fix: bound content fingerprint on plan revisions (TA-30)

Revision ID: c8f1a3e60b72
Revises: b6e2c8f41d57
Create Date: 2026-11-23 22:10:00.000000

WHY THIS REVISION EXISTS
------------------------
TA-30 allows a plan revision to bind a task that is still a DRAFT, so the
teacher can review unpublished content and approve it before it is published.
A draft is a mutable row: if it is edited after approval, "the version the
teacher approved" silently drifts and the publish step would release content
nobody reviewed.

so plan_revisions records the content fingerprint captured at approval time,
and the publish path recomputes it. A mismatch forces a new approval.

DESIGN NOTES FOR REVIEWERS
--------------------------
* Additive and nullable-safe: the column has server_default empty string, so
  every existing row keeps its exact meaning ("no bound content").
* Empty string means "this revision binds no task content" (resource-only
  plans); no fingerprint comparison is performed for those rows.
* No index: the column is only ever read together with its own row.
"""
from alembic import op
import sqlalchemy as sa


revision = 'c8f1a3e60b72'
down_revision = 'b6e2c8f41d57'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        'plan_revisions',
        sa.Column('bound_content_hash', sa.String(length=64), nullable=False,
                  server_default=sa.text("''")),
    )


def downgrade() -> None:
    # SQLite cannot drop a column in place on older engines; batch_alter_table
    # rebuilds the table and preserves every other column and row.
    with op.batch_alter_table('plan_revisions') as batch:
        batch.drop_column('bound_content_hash')
