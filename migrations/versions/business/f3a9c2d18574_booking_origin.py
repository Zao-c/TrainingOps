"""WP03-A fix: booking origin registry (TA-37)

Revision ID: f3a9c2d18574
Revises: e2a7c15d9b43
Create Date: 2026-11-24 21:10:00.000000

WHY THIS REVISION EXISTS
------------------------
TA-36 was rejected on a real HTTP business chain: a student booked a
workstation, the teacher published a plan for the same slot and got
resource_conflict, then cancelled the plan and compensated - and the system
cancelled the STUDENT booking.

Root cause: ownership was inferred from request-controlled values. The old
format looked for a marker inside `purpose` (a free-text request field), and
the new format matched on the operation_id child key (the ordinary booking
entry accepts any key shape). Anything the caller can write cannot serve as
proof of origin.

So the coordinator now records origin in its own table, written in the SAME
transaction that creates the booking. The ordinary booking entry knows nothing
about this table and therefore cannot forge it.

DESIGN NOTES FOR REVIEWERS
--------------------------
* UNIQUE(booking_id) is the physical defence: one booking has one origin.
* operation_id / revision_id are string mirrors into the core domain, not
  cross-database foreign keys - consistent with the rest of this schema.
* Additive only: no existing row changes meaning. Historical bookings have no
  origin row, and readers must treat that as "ownership unknown" (keep the
  booking, report pending review), never as "belongs to this plan".
"""
from alembic import op
import sqlalchemy as sa


revision = 'f3a9c2d18574'
down_revision = 'e2a7c15d9b43'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'booking_origins',
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('booking_id', sa.String(length=64), nullable=False),
        sa.Column('operation_id', sa.String(length=64), nullable=False),
        sa.Column('revision_id', sa.String(length=64), nullable=False,
                  server_default=sa.text("''")),
        sa.Column('hold_index', sa.Integer(), nullable=False,
                  server_default=sa.text('0')),
        sa.Column('class_id', sa.String(length=64), nullable=False),
        sa.Column('created_at', sa.String(length=32), nullable=False),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('booking_id'),
    )
    op.create_index('ix_booking_origin_op', 'booking_origins', ['operation_id'],
                    unique=False)
    op.create_index('ix_booking_origin_rev', 'booking_origins', ['revision_id'],
                    unique=False)


def downgrade() -> None:
    op.drop_index('ix_booking_origin_rev', table_name='booking_origins')
    op.drop_index('ix_booking_origin_op', table_name='booking_origins')
    op.drop_table('booking_origins')
