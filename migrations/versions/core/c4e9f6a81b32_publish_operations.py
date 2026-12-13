"""WP01-B: publish_operations — the authoritative idempotency binding table

Revision ID: c4e9f6a81b32
Revises: b3d8e5f70a21
Create Date: 2026-11-21 14:00:00.000000

WHY A SEPARATE TABLE
--------------------
The operation_id of a publish must bind BOTH the task and the lesson target, and
must behave identically across entry points (with lesson / without lesson, i.e.
the historic D01 path). Neither existing table can express that:

    audit_records        records record_id = task_id only -> no lesson target
    lesson_task_versions exists only when a lesson IS given

So a replay could not answer "did this exact operation already succeed on THIS
target". Two concrete failures were reproduced before this revision:

    * same key, different lesson target  -> returned a success receipt anyway;
    * same key, different draft          -> created a second published task and
                                            a second success audit.

UNIQUE(operation_id) is the physical guarantee that one key binds one target.
A "select then insert" alone loses under concurrency; the unique constraint is
the only defence that holds.

target_lesson_id uses '' (not NULL) for "no lesson", because NULL != NULL in a
unique constraint and would allow the same key to appear many times.
"""
from alembic import op
import sqlalchemy as sa


revision = 'c4e9f6a81b32'
down_revision = 'b3d8e5f70a21'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'publish_operations',
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('operation_id', sa.String(length=64), nullable=False),
        sa.Column('task_id', sa.String(length=64), nullable=False),
        sa.Column('target_lesson_id', sa.String(length=64), nullable=False,
                  server_default=sa.text("''")),
        sa.Column('class_id', sa.String(length=64), nullable=False),
        sa.Column('status', sa.String(length=32), nullable=False,
                  server_default=sa.text("'published'")),
        sa.Column('published_by', sa.String(length=64), nullable=False,
                  server_default=sa.text("''")),
        sa.Column('task_version_id', sa.String(length=64), nullable=False,
                  server_default=sa.text("''")),
        sa.Column('created_at', sa.String(length=32), nullable=False),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('operation_id'),
    )
    op.create_index('ix_pub_op_task', 'publish_operations', ['task_id'],
                    unique=False)


def downgrade() -> None:
    op.drop_index('ix_pub_op_task', table_name='publish_operations')
    op.drop_table('publish_operations')
