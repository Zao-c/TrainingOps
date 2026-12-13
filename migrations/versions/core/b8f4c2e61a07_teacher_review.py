"""V2-D03: teacher bulk review records (task_review_records)

Revision ID: b8f4c2e61a07
Revises: 7e21d4a9c5f3
Create Date: 2026-11-12 23:10:00.000000

V2-D03-TEACHER-WORKBENCH / Agent B.

教师核验的**判定**表（不是日志表）：一条学生提交（task_claims.status='submitted'）
只允许有一个结论。这与 F09 的 difficulty_records 核验是两个独立域，因此是独立表
而不是给 F09 加列 —— 混表会让「student_reported 绝不自动升级」失去可判定性。

约束为什么必须是这样
-------------------
* UNIQUE(claim_id)  —— 业务幂等的物理防线。若允许同一 claim 多行，「这学生到底算
  通过还是退回」就没有唯一答案，工作台「已核验数」也会重复计数。
  「先查再插」在并发下会漏（两个线程同时查不到行再各自插入），唯一约束才是最终防线。
* UNIQUE(operation_id) —— 请求/行级幂等。一批 N 条若共用一个 operation_id，第二行
  就会撞唯一键，所以行级 operation_id 由 (batch_id, claim_id) 确定性派生。
* UNIQUE(review_id)  —— 业务主键。
* 无外键：claim_id / task_version_id / user_id 是字符串镜像，与 core 上下文其余
  表一致（跨上下文不做 FK）。

审计（同事务）
-------------
每条核验行配一条 audit_records(action='TEACHER_REVIEW_TASK')。audit_records 的
operation_id **没有**唯一约束（G13 历史裁决），所以幂等只能依赖本表的唯一约束，
不能依赖审计表。already_processed 不写审计，因此恒等式
    COUNT(audit_records WHERE action='TEACHER_REVIEW_TASK') == COUNT(task_review_records)
永远成立。

与 create_all 的一致性
----------------------
upgrade() 与 Base.metadata.create_all() 必须产出同一 schema：
column 类型、nullable、server_default('') 与索引名逐项对齐 TaskReviewRow。
tests/unit/test_d03_bulk_review.py 里有 schema 一致性断言。
"""
from alembic import op
import sqlalchemy as sa


revision = 'b8f4c2e61a07'
down_revision = '7e21d4a9c5f3'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'task_review_records',
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('review_id', sa.String(length=64), nullable=False),
        sa.Column('operation_id', sa.String(length=64), nullable=False),
        sa.Column('batch_id', sa.String(length=64), nullable=False),
        sa.Column('claim_id', sa.String(length=64), nullable=False),
        sa.Column('class_id', sa.String(length=64), nullable=False),
        sa.Column('task_version_id', sa.String(length=64), nullable=False),
        sa.Column('user_id', sa.String(length=64), nullable=False),
        sa.Column('verdict', sa.String(length=32), nullable=False),
        sa.Column('comment', sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.Column('reviewer_user_id', sa.String(length=64), nullable=False),
        sa.Column('reviewer_hash', sa.String(length=32), nullable=False),
        sa.Column('created_at', sa.String(length=32), nullable=False),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('review_id'),
        sa.UniqueConstraint('operation_id'),
        # 业务幂等物理防线：一份提交只有一条判定。
        sa.UniqueConstraint('claim_id'),
    )
    op.create_index('ix_review_class', 'task_review_records', ['class_id'], unique=False)
    op.create_index('ix_review_task', 'task_review_records',
                    ['task_version_id'], unique=False)
    op.create_index('ix_review_claim', 'task_review_records', ['claim_id'], unique=False)


def downgrade() -> None:
    # 逆序：先索引，再表。
    op.drop_index('ix_review_claim', table_name='task_review_records')
    op.drop_index('ix_review_task', table_name='task_review_records')
    op.drop_index('ix_review_class', table_name='task_review_records')
    op.drop_table('task_review_records')
