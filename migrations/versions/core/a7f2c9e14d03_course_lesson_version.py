"""WP01-A: course project / lesson / lesson task revision (TA-01)

Revision ID: a7f2c9e14d03
Revises: c9d1e5f2a3b4
Create Date: 2026-11-21 05:00:00.000000

WHY THIS REVISION EXISTS
------------------------
Before it, "a published task row" was simultaneously (a) one lesson, (b) one
version of its content and (c) the student-visible publish record. A second
version of the SAME lesson could therefore only be an in-place UPDATE of the row
that student claims already pointed at - which silently rewrites what a student
was given. WP01 requires lesson v1 and v2 to be independently readable while old
claims keep pointing at v1; that shape cannot express it.

So this revision adds the missing identity layers:

  course_projects       one course, in one class (stable, never re-created)
  lessons               one lesson of that course (stable across revisions)
  lesson_task_versions  one formal revision of that lesson (append-only)

DESIGN NOTES FOR REVIEWERS
--------------------------
* NO content is copied here. A revision row stores only references
  (task_version_id / published_task_id) into published_tasks. The content row is
  frozen at publication time (src/tasks/publish.py publishes by INSERTING a new
  row, never by UPDATE). A snapshot column would create a second source of truth
  that can drift, making "what did the student actually receive" unanswerable.
* UNIQUE(lesson_id, revision_no) is the physical defence against two concurrent
  publishes both producing v2 on the same lesson. A "select max then insert"
  alone loses under concurrency.
* status only ever moves forward: published -> superseded. Content and version
  numbers never change after publication; only "is this still the current
  revision of the lesson" does.
* Old data is untouched: published_tasks, training_runs and task_claims keep
  their exact shape and meaning. A pre-existing published row simply has no
  lesson_task_versions row, and every read path treats that as "legacy task",
  not as "invalid task". Backfill is deliberately NOT attempted in SQL: the
  original lesson identity of a legacy row is not recorded anywhere, so inventing
  one here would fabricate history. The service offers an explicit, auditable
  adoption path instead (src/teaching/lesson.py).
* create_all() and upgrade() must produce the SAME schema; the ORM columns above
  mirror these definitions one-for-one (tests/unit/test_ta01_lesson_version.py
  compares both bootstrap paths).
* No foreign keys across bounded contexts, and none here either: lesson_id /
  task_version_id are string mirrors, consistent with task_claims.
"""
from alembic import op
import sqlalchemy as sa


revision = 'a7f2c9e14d03'
down_revision = 'c9d1e5f2a3b4'
branch_labels = None
depends_on = None


def upgrade() -> None:
    # ---- 1. course_projects: stable course identity per class ----
    op.create_table(
        'course_projects',
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('project_id', sa.String(length=64), nullable=False),
        sa.Column('class_id', sa.String(length=64), nullable=False),
        sa.Column('course_code', sa.String(length=64), nullable=False,
                  server_default=sa.text("''")),
        sa.Column('title', sa.String(length=200), nullable=False),
        sa.Column('tenant_id', sa.String(length=64), nullable=False,
                  server_default=sa.text("''")),
        sa.Column('created_by', sa.String(length=64), nullable=False,
                  server_default=sa.text("''")),
        sa.Column('created_at', sa.String(length=32), nullable=False),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('project_id'),
        sa.UniqueConstraint('class_id', 'course_code', 'title',
                            name='uq_course_project_identity'),
    )
    op.create_index('ix_course_project_class', 'course_projects',
                    ['class_id'], unique=False)

    # ---- 2. lessons: one lesson of a project ----
    op.create_table(
        'lessons',
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('lesson_id', sa.String(length=64), nullable=False),
        sa.Column('project_id', sa.String(length=64), nullable=False),
        sa.Column('class_id', sa.String(length=64), nullable=False),
        sa.Column('title', sa.String(length=200), nullable=False),
        sa.Column('sequence_no', sa.Integer(), nullable=False,
                  server_default=sa.text('0')),
        sa.Column('scheduled_at', sa.String(length=32), nullable=False,
                  server_default=sa.text("''")),
        sa.Column('tenant_id', sa.String(length=64), nullable=False,
                  server_default=sa.text("''")),
        sa.Column('created_by', sa.String(length=64), nullable=False,
                  server_default=sa.text("''")),
        sa.Column('created_at', sa.String(length=32), nullable=False),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('lesson_id'),
    )
    op.create_index('ix_lesson_project', 'lessons', ['project_id'], unique=False)
    op.create_index('ix_lesson_class', 'lessons', ['class_id'], unique=False)

    # ---- 3. lesson_task_versions: append-only formal revisions ----
    op.create_table(
        'lesson_task_versions',
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('revision_id', sa.String(length=64), nullable=False),
        sa.Column('lesson_id', sa.String(length=64), nullable=False),
        sa.Column('class_id', sa.String(length=64), nullable=False),
        sa.Column('revision_no', sa.Integer(), nullable=False),
        sa.Column('task_version_id', sa.String(length=64), nullable=False),
        sa.Column('published_task_id', sa.String(length=64), nullable=False),
        sa.Column('source_task_id', sa.String(length=64), nullable=False),
        sa.Column('status', sa.String(length=32), nullable=False,
                  server_default=sa.text("'published'")),
        sa.Column('published_by', sa.String(length=64), nullable=False,
                  server_default=sa.text("''")),
        sa.Column('published_at', sa.String(length=32), nullable=False,
                  server_default=sa.text("''")),
        sa.Column('created_at', sa.String(length=32), nullable=False),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('revision_id'),
        sa.UniqueConstraint('task_version_id'),
        sa.UniqueConstraint('lesson_id', 'revision_no', name='uq_lesson_revision'),
    )
    op.create_index('ix_ltv_lesson', 'lesson_task_versions', ['lesson_id'],
                    unique=False)
    op.create_index('ix_ltv_class', 'lesson_task_versions', ['class_id'],
                    unique=False)
    op.create_index('ix_ltv_source_task', 'lesson_task_versions', ['source_task_id'],
                    unique=False)


def downgrade() -> None:
    # Exact reverse order: indexes first, then the tables that own them.
    # Dropping these three tables loses only the lesson identity layer; every
    # published_tasks row, claim and training run survives untouched.
    op.drop_index('ix_ltv_source_task', table_name='lesson_task_versions')
    op.drop_index('ix_ltv_class', table_name='lesson_task_versions')
    op.drop_index('ix_ltv_lesson', table_name='lesson_task_versions')
    op.drop_table('lesson_task_versions')

    op.drop_index('ix_lesson_class', table_name='lessons')
    op.drop_index('ix_lesson_project', table_name='lessons')
    op.drop_table('lessons')

    op.drop_index('ix_course_project_class', table_name='course_projects')
    op.drop_table('course_projects')
