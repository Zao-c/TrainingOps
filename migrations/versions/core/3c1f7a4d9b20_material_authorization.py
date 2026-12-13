"""material authorization: course_grants / material_grants / material_shares

Revision ID: 3c1f7a4d9b20
Revises: d962b85a378c
Create Date: 2026-11-09 19:45:00.000000

RAG-REAL-AUTHZ-02. Adds the three authorization tables to the CORE context only:
"which class may read which course / document" is a core-domain fact and must be
transactional with audit_records.

Notes for reviewers
-------------------
* No foreign keys to the real teaching library. documents live in a separate
  SQLite file (assets/real/library.db); doc_id / course_code are STRING MIRRORS,
  so either database can be rebuilt alone.
* server_default '' on note / 'all_classes' on scope mirrors the ORM exactly, so
  create_all() and upgrade() produce the same schema (tests compare both paths).
* downgrade() reverses in the exact opposite order and drops the indexes first;
  it is exercised by tests/unit/test_authz_model.py.
"""
from alembic import op
import sqlalchemy as sa


revision = '3c1f7a4d9b20'
down_revision = 'd962b85a378c'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'course_grants',
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('class_id', sa.String(length=64), nullable=False),
        sa.Column('course_code', sa.String(length=64), nullable=False),
        sa.Column('grant_id', sa.String(length=64), nullable=False),
        sa.Column('operation_id', sa.String(length=64), nullable=False),
        sa.Column('granted_by', sa.String(length=64), nullable=False),
        sa.Column('granted_at', sa.String(length=32), nullable=False),
        sa.Column('note', sa.Text(), server_default=sa.text("''"), nullable=False),
        sa.Column('created_at', sa.String(length=32), nullable=False),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('grant_id'),
        sa.UniqueConstraint('operation_id'),
        sa.UniqueConstraint('class_id', 'course_code', name='uq_course_grant'),
    )
    op.create_index('ix_course_grant_class', 'course_grants', ['class_id'], unique=False)

    op.create_table(
        'material_grants',
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('class_id', sa.String(length=64), nullable=False),
        sa.Column('doc_id', sa.String(length=64), nullable=False),
        sa.Column('course_code', sa.String(length=64), nullable=False),
        sa.Column('grant_id', sa.String(length=64), nullable=False),
        sa.Column('operation_id', sa.String(length=64), nullable=False),
        sa.Column('granted_by', sa.String(length=64), nullable=False),
        sa.Column('granted_at', sa.String(length=32), nullable=False),
        sa.Column('note', sa.Text(), server_default=sa.text("''"), nullable=False),
        sa.Column('created_at', sa.String(length=32), nullable=False),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('grant_id'),
        sa.UniqueConstraint('operation_id'),
        sa.UniqueConstraint('class_id', 'doc_id', name='uq_material_grant'),
    )
    op.create_index('ix_material_grant_class', 'material_grants', ['class_id'], unique=False)
    op.create_index('ix_material_grant_doc', 'material_grants', ['doc_id'], unique=False)

    op.create_table(
        'material_shares',
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('doc_id', sa.String(length=64), nullable=False),
        sa.Column('scope', sa.String(length=32),
                  server_default=sa.text("'all_classes'"), nullable=False),
        sa.Column('share_id', sa.String(length=64), nullable=False),
        sa.Column('operation_id', sa.String(length=64), nullable=False),
        sa.Column('granted_by', sa.String(length=64), nullable=False),
        sa.Column('granted_at', sa.String(length=32), nullable=False),
        sa.Column('note', sa.Text(), server_default=sa.text("''"), nullable=False),
        sa.Column('created_at', sa.String(length=32), nullable=False),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('share_id'),
        sa.UniqueConstraint('operation_id'),
        sa.UniqueConstraint('doc_id', 'scope', name='uq_material_share'),
    )


def downgrade() -> None:
    op.drop_table('material_shares')
    op.drop_index('ix_material_grant_doc', table_name='material_grants')
    op.drop_index('ix_material_grant_class', table_name='material_grants')
    op.drop_table('material_grants')
    op.drop_index('ix_course_grant_class', table_name='course_grants')
    op.drop_table('course_grants')
