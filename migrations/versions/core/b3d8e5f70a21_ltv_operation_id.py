"""WP01-B: add lesson_task_versions.operation_id (forward-only fix)

Revision ID: b3d8e5f70a21
Revises: a7f2c9e14d03
Create Date: 2026-11-21 13:30:00.000000

WHY THIS IS A NEW REVISION INSTEAD OF AN EDIT TO a7f2c9e14d03
-------------------------------------------------------------
TA-02 added the operation_id column by editing the a7f2c9e14d03 body directly.
That is wrong for any database that had already stamped a7f2c9e14d03:

    * Alembic records the revision id, not a hash of its body. A database that
      ran the ORIGINAL a7f2c9e14d03 reports "already at a7f2c9e14d03" and will
      NEVER re-run the edited body, so operation_id stays missing forever.
    * The symptom is not loud: publishing still works, but the replay path reads
      a column that does not exist -> every retry raises instead of returning
      the receipt. An upgraded production database would be silently broken.

Two databases exist in the wild, and BOTH must upgrade with this revision:

    (a) upgraded with the ORIGINAL a7f2c9e14d03   -> table without the column
    (b) initialised by a TA-02 dev build          -> table WITH the column

So upgrade() must be idempotent with respect to the column's presence. It
inspects the live schema instead of assuming; a blind ADD COLUMN would fail on
(b) with DuplicateColumn and leave the deployment stuck.

REVIEWER NOTE
-------------
Editing an applied revision is never acceptable, even during development, when
the revision has already been handed to someone else for review. The fix is
always a new revision that is tolerant of both states.
"""
from alembic import op
import sqlalchemy as sa


revision = 'b3d8e5f70a21'
down_revision = 'a7f2c9e14d03'
branch_labels = None
depends_on = None

TABLE = 'lesson_task_versions'
COLUMN = 'operation_id'
INDEX = 'ix_ltv_operation'


def _columns() -> set:
    insp = sa.inspect(op.get_bind())
    if TABLE not in insp.get_table_names():
        return set()
    return {c['name'] for c in insp.get_columns(TABLE)}


def _indexes() -> set:
    insp = sa.inspect(op.get_bind())
    if TABLE not in insp.get_table_names():
        return set()
    return {i['name'] for i in insp.get_indexes(TABLE)}


def upgrade() -> None:
    # Idempotent by design: handles both (a) and (b) above.
    if COLUMN not in _columns():
        op.add_column(TABLE, sa.Column(COLUMN, sa.String(length=64), nullable=True))

    if INDEX not in _indexes():
        op.create_index(INDEX, TABLE, [COLUMN], unique=False)


def downgrade() -> None:
    # Symmetric: only remove what we would have added.
    if INDEX in _indexes():
        op.drop_index(INDEX, table_name=TABLE)
    if COLUMN in _columns():
        op.drop_column(TABLE, COLUMN)
