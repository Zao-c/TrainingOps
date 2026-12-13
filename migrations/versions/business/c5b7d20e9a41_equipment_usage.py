"""WP05: equipment usage records (actual use vs booking)

Revision ID: c5b7d20e9a41
Revises: f3a9c2d18574
Create Date: 2026-11-28 01:05:00.000000

WHY THIS REVISION EXISTS
------------------------
WP05 has to prove four separate facts about a student's execution:
  1. booking eligibility (teacher-approved slot),
  2. equipment actually used,
  3. student submission (self-reported),
  4. teacher verification.

The existing `bookings.status` walks pending -> approved -> in_use ->
completed -> released, which looks like it already says 'it was used'. It
does not answer two questions that the demo and the interview case both need:
  * which TRAINING RUN did this use belong to (one student may book twice
    on the same day);
  * what about use that happens WITHOUT a booking (teacher opens the lab
    for ad-hoc practice)? That is a real fact with no booking row.

DESIGN NOTES FOR REVIEWERS
--------------------------
* Additive only: no existing table or row changes meaning.
* UNIQUE(usage_id) and UNIQUE(operation_id): retries cannot insert a second
  usage row, which is what makes record_usage idempotent.
* booking_id / training_run_id are string mirrors into the other domains,
  NOT cross-database foreign keys - consistent with the rest of this schema.
* status only says in_use / released. It never encodes a teaching verdict.
"""
from alembic import op
import sqlalchemy as sa


revision = 'c5b7d20e9a41'
down_revision = 'f3a9c2d18574'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'equipment_usage',
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('usage_id', sa.String(length=64), nullable=False),
        sa.Column('operation_id', sa.String(length=64), nullable=False),
        sa.Column('booking_id', sa.String(length=64), nullable=False,
                  server_default=sa.text("''")),
        sa.Column('training_run_id', sa.String(length=64), nullable=False,
                  server_default=sa.text("''")),
        sa.Column('resource_id', sa.String(length=64), nullable=False),
        sa.Column('class_id', sa.String(length=64), nullable=False),
        sa.Column('source', sa.String(length=32), nullable=False,
                  server_default=sa.text("'manual_open_lab'")),
        sa.Column('started_at', sa.String(length=32), nullable=False),
        sa.Column('ended_at', sa.String(length=32), nullable=False,
                  server_default=sa.text("''")),
        sa.Column('status', sa.String(length=16), nullable=False,
                  server_default=sa.text("'in_use'")),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('usage_id'),
        sa.UniqueConstraint('operation_id'),
    )
    op.create_index('ix_usage_run', 'equipment_usage', ['training_run_id'],
                    unique=False)
    op.create_index('ix_usage_booking', 'equipment_usage', ['booking_id'],
                    unique=False)
    op.create_index('ix_usage_class', 'equipment_usage', ['class_id'],
                    unique=False)


def downgrade() -> None:
    op.drop_index('ix_usage_class', table_name='equipment_usage')
    op.drop_index('ix_usage_booking', table_name='equipment_usage')
    op.drop_index('ix_usage_run', table_name='equipment_usage')
    op.drop_table('equipment_usage')
