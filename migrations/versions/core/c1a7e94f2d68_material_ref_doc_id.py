"""WP01-C: material_refs.doc_id — bind a material ref to a real document

Revision ID: c1a7e94f2d68
Revises: b9d4e2a63c87
Create Date: 2026-11-21 21:15:00.000000

WHY THIS COLUMN
---------------
The authorization subsystem grants access by DOCUMENT (doc_id), but
material_refs only carried evidence_id and locator (a synthetic path).
Neither can be turned into a doc_id, so the publish-time audience check had to
fall back to a COURSE-level decision:

    "the class has the course granted"  ->  allow ANY material of that course

That is too coarse. It cannot answer "does THIS material still correspond to a
document the class may read", which is exactly what a revoked single-document
grant changes.

WHY EMPTY IS A MEANINGFUL VALUE
-------------------------------
Existing rows keep doc_id = empty, meaning "not bound to the library". That is
a testable state, not a placeholder: such rows are never served to students as
authorized material. Backfilling a guessed doc_id would fabricate provenance
for data we cannot verify — the same class of mistake this project has paid for
twice already.
"""
from alembic import op
import sqlalchemy as sa


revision = 'c1a7e94f2d68'
down_revision = 'b9d4e2a63c87'
branch_labels = None
depends_on = None

TABLE = 'material_refs'
COLUMN = 'doc_id'
INDEX = 'ix_material_doc'


def _columns(bind):
    insp = sa.inspect(bind)
    if TABLE not in insp.get_table_names():
        return set()
    return {c['name'] for c in insp.get_columns(TABLE)}


def _indexes(bind):
    insp = sa.inspect(bind)
    if TABLE not in insp.get_table_names():
        return set()
    return {i['name'] for i in insp.get_indexes(TABLE)}


def upgrade() -> None:
    bind = op.get_bind()
    if COLUMN not in _columns(bind):
        op.add_column(TABLE, sa.Column(COLUMN, sa.String(length=64),
                                       nullable=False,
                                       server_default=sa.text("''")))
    if INDEX not in _indexes(bind):
        op.create_index(INDEX, TABLE, [COLUMN], unique=False)


def downgrade() -> None:
    bind = op.get_bind()
    if INDEX in _indexes(bind):
        op.drop_index(INDEX, table_name=TABLE)
    if COLUMN in _columns(bind):
        op.drop_column(TABLE, COLUMN)
