"""V2-D01: teaching task lifecycle (teacher publish + student claim/progress)

Revision ID: 7e21d4a9c5f3
Revises: 3c1f7a4d9b20
Create Date: 2026-11-12 00:30:00.000000

V2-D01-TASK-LIFECYCLE. Adds the storage the teaching business loop was missing:

  * published_tasks gains the teacher-publish lifecycle columns
    (task_id / title / course_code / requirements / deadline / status /
     created_by / tenant_id / created_at / published_at).
    Every column is nullable or carries a server_default, so upgrade() on an
    already-populated database neither fails nor rewrites existing rows. Rows
    created before this revision are backfilled to status='published' - they
    WERE published (that is the only way a row could exist here), so claiming
    them keeps working exactly as before.

  * task_claims  - one authoritative claim per (user_id, task_version_id).
    The UNIQUE constraint is the physical idempotency guarantee; a service-level
    "select then insert" alone loses under concurrency.

  * training_progress_events - append-only training events. Real progress is
    COUNT(DISTINCT step_no) over these rows; no percentage is ever stored,
    because a stored derived value is exactly what drifted into the old
    hardcoded "already finished step 1" string.

Design notes for reviewers
--------------------------
* create_all() and upgrade() must produce the SAME schema; the ORM uses the same
  nullable / server_default definitions mirrored here. tests/unit/test_migrations.py
  and the D01 schema-parity test compare both paths.
* downgrade() drops the two new tables first (index before table), then removes
  the added columns, in the exact reverse order.
* No foreign keys: task_claims.training_run_id / task_version_id are string
  mirrors, consistent with the rest of this core context.
"""
from alembic import op
import sqlalchemy as sa


revision = '7e21d4a9c5f3'
down_revision = '3c1f7a4d9b20'
branch_labels = None
depends_on = None


#: Columns added to published_tasks, in creation order. Kept as one list so
#: upgrade() and downgrade() can never drift apart.
_PUBLISHED_TASK_COLUMNS = (
    ('task_id', sa.String(length=64), {}),
    ('title', sa.String(length=200), {}),
    ('course_code', sa.String(length=64), {}),
    ('requirements', sa.Text(), {}),
    ('deadline', sa.String(length=32), {}),
    ('status', sa.String(length=32), {'server_default': sa.text("'published'")}),
    ('created_by', sa.String(length=64), {}),
    ('tenant_id', sa.String(length=64), {}),
    ('created_at', sa.String(length=32), {}),
    ('published_at', sa.String(length=32), {}),
)


def upgrade() -> None:
    # ---- 1. published_tasks: teacher-publish lifecycle columns ----
    for name, type_, kwargs in _PUBLISHED_TASK_COLUMNS:
        op.add_column('published_tasks', sa.Column(name, type_, nullable=True, **kwargs))

    # Backfill: a row can only exist here because it WAS published. Without this
    # the new status filter would hide every pre-existing task from students.
    op.execute("UPDATE published_tasks SET status = 'published' WHERE status IS NULL")

    op.create_index('ix_published_task_class', 'published_tasks', ['class_id'], unique=False)

    # ---- 2. task_claims: authoritative, idempotent student claims ----
    op.create_table(
        'task_claims',
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('claim_id', sa.String(length=64), nullable=False),
        sa.Column('operation_id', sa.String(length=64), nullable=False),
        sa.Column('user_id', sa.String(length=64), nullable=False),
        sa.Column('tenant_id', sa.String(length=64), nullable=False),
        sa.Column('class_id', sa.String(length=64), nullable=False),
        sa.Column('task_version_id', sa.String(length=64), nullable=False),
        sa.Column('published_task_id', sa.String(length=64), nullable=False),
        sa.Column('training_run_id', sa.String(length=64), nullable=False),
        sa.Column('status', sa.String(length=32), nullable=False,
                  server_default=sa.text("'claimed'")),
        sa.Column('claimed_at', sa.String(length=32), nullable=False),
        sa.Column('submitted_at', sa.String(length=32), nullable=True),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('claim_id'),
        sa.UniqueConstraint('operation_id'),
        sa.UniqueConstraint('user_id', 'task_version_id', name='uq_claim_user_task'),
    )
    op.create_index('ix_claim_task', 'task_claims', ['task_version_id'], unique=False)

    # ---- 3. training_progress_events: append-only real progress ----
    op.create_table(
        'training_progress_events',
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('event_id', sa.String(length=64), nullable=False),
        sa.Column('operation_id', sa.String(length=64), nullable=False),
        sa.Column('training_run_id', sa.String(length=64), nullable=False),
        sa.Column('user_id', sa.String(length=64), nullable=False),
        sa.Column('task_version_id', sa.String(length=64), nullable=False),
        sa.Column('step_no', sa.Integer(), nullable=False),
        sa.Column('event', sa.String(length=32), nullable=False),
        sa.Column('note', sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.Column('created_at', sa.String(length=32), nullable=False),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('event_id'),
        sa.UniqueConstraint('operation_id'),
    )
    op.create_index('ix_progress_run', 'training_progress_events',
                    ['training_run_id'], unique=False)


def downgrade() -> None:
    # Exact reverse order: indexes, then tables, then columns.
    op.drop_index('ix_progress_run', table_name='training_progress_events')
    op.drop_table('training_progress_events')

    op.drop_index('ix_claim_task', table_name='task_claims')
    op.drop_table('task_claims')

    op.drop_index('ix_published_task_class', table_name='published_tasks')
    for name, _type, _kwargs in reversed(_PUBLISHED_TASK_COLUMNS):
        op.drop_column('published_tasks', name)
