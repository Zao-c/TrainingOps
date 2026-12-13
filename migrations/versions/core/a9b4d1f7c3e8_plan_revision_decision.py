"""WP03-A: persisted plan revisions + teacher decisions (TA-28)

Revision ID: a9b4d1f7c3e8
Revises: c1a7e94f2d68
Create Date: 2026-11-23 20:10:00.000000

WHY THIS REVISION EXISTS
------------------------
WP03 requires that a teacher approves ONE specific revision, and that a stale
decision can never publish a newer one. Before this revision there was nowhere
to express either fact:

  * a task draft has no revision identity, so 'which version did the teacher
    approve' was unanswerable;
  * nothing distinguished 'the teacher looked at it' from 'the teacher approved
    it', so a preview could be mistaken for a formal action after the fact.

So this revision adds three tables:

  plans              one arrangement for one lesson (stable identity)
  plan_revisions     APPEND-ONLY revisions; content frozen per revision
  teacher_decisions  every row is BOUND to one concrete revision

DESIGN NOTES FOR REVIEWERS
--------------------------
* teacher_decisions.revision_id is not redundant bookkeeping. A plan_id plus a
  timestamp cannot answer 'which version was approved' - and when the agent
  appends a revision between the teacher opening the page and clicking approve,
  a 'latest revision' reading would approve content nobody reviewed.
* UNIQUE(plan_id, revision_no) is the physical defence against two concurrent
  appends both producing v2. 'Select max then insert' alone loses under
  concurrency; the service catches IntegrityError and re-reads.
* No cross-context foreign keys: lesson_id / task_version_id are string mirrors,
  consistent with task_claims and lesson_task_versions.
* Old data is untouched. Nothing here backfills a plan for historical lessons:
  the plan the agent proposed was never recorded, so inventing one would
  fabricate history (same rule as a7f2c9e14d03).
* create_all() and upgrade() must produce the SAME schema; tests compare both
  bootstrap paths.
"""
from alembic import op
import sqlalchemy as sa


revision = 'a9b4d1f7c3e8'
down_revision = 'c1a7e94f2d68'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'plans',
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('plan_id', sa.String(length=64), nullable=False),
        sa.Column('lesson_id', sa.String(length=64), nullable=False),
        sa.Column('class_id', sa.String(length=64), nullable=False),
        sa.Column('title', sa.String(length=200), nullable=False,
                  server_default=sa.text("''")),
        sa.Column('status', sa.String(length=32), nullable=False,
                  server_default=sa.text("'draft'")),
        sa.Column('current_revision_no', sa.Integer(), nullable=False,
                  server_default=sa.text('0')),
        sa.Column('approved_revision_no', sa.Integer(), nullable=False,
                  server_default=sa.text('0')),
        sa.Column('created_by', sa.String(length=64), nullable=False,
                  server_default=sa.text("''")),
        sa.Column('created_at', sa.String(length=32), nullable=False),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('plan_id'),
    )
    op.create_index('ix_plan_lesson', 'plans', ['lesson_id'], unique=False)
    op.create_index('ix_plan_class', 'plans', ['class_id'], unique=False)

    op.create_table(
        'plan_revisions',
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('revision_id', sa.String(length=64), nullable=False),
        sa.Column('plan_id', sa.String(length=64), nullable=False),
        sa.Column('lesson_id', sa.String(length=64), nullable=False),
        sa.Column('class_id', sa.String(length=64), nullable=False),
        sa.Column('revision_no', sa.Integer(), nullable=False),
        sa.Column('task_version_id', sa.String(length=64), nullable=False,
                  server_default=sa.text("''")),
        sa.Column('summary', sa.String(length=500), nullable=False,
                  server_default=sa.text("''")),
        sa.Column('holds_json', sa.Text(), nullable=False,
                  server_default=sa.text("'[]'")),
        sa.Column('evidence_json', sa.Text(), nullable=False,
                  server_default=sa.text("'[]'")),
        sa.Column('status', sa.String(length=32), nullable=False,
                  server_default=sa.text("'defined'")),
        sa.Column('content_hash', sa.String(length=64), nullable=False,
                  server_default=sa.text("''")),
        sa.Column('created_by', sa.String(length=64), nullable=False,
                  server_default=sa.text("''")),
        sa.Column('created_at', sa.String(length=32), nullable=False),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('revision_id'),
        sa.UniqueConstraint('plan_id', 'revision_no', name='uq_plan_revision'),
    )
    op.create_index('ix_prevision_plan', 'plan_revisions', ['plan_id'],
                    unique=False)
    op.create_index('ix_prevision_lesson', 'plan_revisions', ['lesson_id'],
                    unique=False)

    op.create_table(
        'teacher_decisions',
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('decision_id', sa.String(length=64), nullable=False),
        sa.Column('plan_id', sa.String(length=64), nullable=False),
        sa.Column('revision_no', sa.Integer(), nullable=False),
        sa.Column('revision_id', sa.String(length=64), nullable=False),
        sa.Column('decision', sa.String(length=32), nullable=False),
        sa.Column('status', sa.String(length=32), nullable=False,
                  server_default=sa.text("'recorded'")),
        sa.Column('note', sa.String(length=500), nullable=False,
                  server_default=sa.text("''")),
        sa.Column('committed', sa.Integer(), nullable=False,
                  server_default=sa.text('0')),
        sa.Column('committed_task_version_id', sa.String(length=64),
                  nullable=False, server_default=sa.text("''")),
        sa.Column('decided_by', sa.String(length=64), nullable=False,
                  server_default=sa.text("''")),
        sa.Column('decided_at', sa.String(length=32), nullable=False),
        sa.Column('operation_id', sa.String(length=64), nullable=True),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('decision_id'),
    )
    op.create_index('ix_decision_plan', 'teacher_decisions', ['plan_id'],
                    unique=False)
    op.create_index('ix_decision_revision', 'teacher_decisions', ['revision_id'],
                    unique=False)
    op.create_index('ix_decision_operation', 'teacher_decisions', ['operation_id'],
                    unique=False)


def downgrade() -> None:
    # Exact reverse order: indexes first, then the tables that own them.
    # Dropping these three tables removes only the approval layer; every
    # published_tasks row, lesson revision and claim survives untouched.
    op.drop_index('ix_decision_operation', table_name='teacher_decisions')
    op.drop_index('ix_decision_revision', table_name='teacher_decisions')
    op.drop_index('ix_decision_plan', table_name='teacher_decisions')
    op.drop_table('teacher_decisions')

    op.drop_index('ix_prevision_lesson', table_name='plan_revisions')
    op.drop_index('ix_prevision_plan', table_name='plan_revisions')
    op.drop_table('plan_revisions')

    op.drop_index('ix_plan_class', table_name='plans')
    op.drop_index('ix_plan_lesson', table_name='plans')
    op.drop_table('plans')
