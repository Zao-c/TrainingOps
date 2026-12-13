"""WP03-B: cross-domain publish receipts (TA-29)

Revision ID: b6e2c8f41d57
Revises: a9b4d1f7c3e8
Create Date: 2026-11-23 21:05:00.000000

WHY THIS REVISION EXISTS
------------------------
core and business are two independent databases with no shared transaction. One
"approve and publish" therefore consists of two writes that cannot be made
atomic together:

  1) business: create the booking rows for the revision resource holds;
  2) core:     expose the revision as the lesson formal version.

A crash between them leaves a half-done state. The only durable answer to "how
far did this operation actually get" is a persisted process record - in-memory
state, log lines and client retries cannot answer it.

DESIGN NOTES FOR REVIEWERS
--------------------------
* UNIQUE(operation_id) is the idempotency floor: retrying the same approval any
  number of times maps to exactly one receipt and at most one set of writes.
* status is frozen to pending / partial / committed / failed. partial is the
  state reconciliation resumes from, and it is deliberately NOT an error: it
  means "at least one domain wrote, the other is unconfirmed".
* steps_json records WHICH steps completed, so the next step is decided by
  recorded fact rather than inferred from status.
* booking_ids_json / published_task_version_id are string mirrors read back
  from each domain - no cross-database foreign keys, consistent with the rest
  of this schema.
* Old data is untouched: this table did not exist before, and no existing row
  gains or loses meaning.
"""
from alembic import op
import sqlalchemy as sa


revision = 'b6e2c8f41d57'
down_revision = 'a9b4d1f7c3e8'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'plan_publish_receipts',
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('operation_id', sa.String(length=64), nullable=False),
        sa.Column('plan_id', sa.String(length=64), nullable=False),
        sa.Column('revision_no', sa.Integer(), nullable=False),
        sa.Column('revision_id', sa.String(length=64), nullable=False),
        sa.Column('decision_id', sa.String(length=64), nullable=False,
                  server_default=sa.text("''")),
        sa.Column('class_id', sa.String(length=64), nullable=False),
        sa.Column('status', sa.String(length=32), nullable=False,
                  server_default=sa.text("'pending'")),
        sa.Column('booking_ids_json', sa.Text(), nullable=False,
                  server_default=sa.text("'[]'")),
        sa.Column('published_task_version_id', sa.String(length=64),
                  nullable=False, server_default=sa.text("''")),
        sa.Column('last_error', sa.String(length=500), nullable=False,
                  server_default=sa.text("''")),
        sa.Column('steps_json', sa.Text(), nullable=False,
                  server_default=sa.text("'[]'")),
        sa.Column('created_at', sa.String(length=32), nullable=False),
        sa.Column('updated_at', sa.String(length=32), nullable=False),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('operation_id'),
    )
    op.create_index('ix_receipt_plan', 'plan_publish_receipts', ['plan_id'],
                    unique=False)
    op.create_index('ix_receipt_status', 'plan_publish_receipts', ['status'],
                    unique=False)


def downgrade() -> None:
    # Dropping this table removes the reconciliation ledger only. Any booking or
    # lesson revision already written by a committed receipt remains in its own
    # domain - that is exactly why the ledger is a separate table.
    op.drop_index('ix_receipt_status', table_name='plan_publish_receipts')
    op.drop_index('ix_receipt_plan', table_name='plan_publish_receipts')
    op.drop_table('plan_publish_receipts')
