"""WP01-B: publish_operations gains published_by_hash and resolution

Revision ID: e6a17b8d3f54
Revises: d5f0a79c2e43
Create Date: 2026-11-21 16:00:00.000000

WHY THESE TWO COLUMNS
---------------------
published_by_hash
    The publish audit only ever kept a 12-char hash of the publisher, so a
    backfilled binding CANNOT reconstruct the user id. The previous backfill
    stored published_by='' and the replay therefore rendered
    sha256('')[:12] -- a real-looking but fabricated value ('e3b0c44298fc').
    Keeping the original hash lets a replay return exactly what the original
    response said.

resolution
    An ambiguous key (two success audits under one key) was left unbound. That
    was correct as far as "do not invent a target" goes, but it left the key
    looking UNUSED, so a teacher could publish a third thing under it. The
    reviewer measured exactly that: success audits went 2 -> 3. A key whose
    evidence is ambiguous must be recorded as pending_review so the runtime
    refuses it and hands the decision to a human.

WHY A NEW REVISION AND NOT AN EDIT TO d5f0a79c2e43
-------------------------------------------------
Same reason as b3d8e5f70a21: editing an applied revision does nothing on any
database that already stamped it. Always forward.

BOTH BOOTSTRAP PATHS
--------------------
create_all() reads the ORM, which declares both columns with server_default, so
a fresh database matches. upgrade() adds them idempotently, so a database that
somehow already has them (dev build) does not fail.
"""
from alembic import op
import sqlalchemy as sa


revision = 'e6a17b8d3f54'
down_revision = 'd5f0a79c2e43'
branch_labels = None
depends_on = None

TABLE = 'publish_operations'


def _columns(bind) -> set:
    insp = sa.inspect(bind)
    if TABLE not in insp.get_table_names():
        return set()
    return {c['name'] for c in insp.get_columns(TABLE)}


def upgrade() -> None:
    bind = op.get_bind()
    cols = _columns(bind)
    if not cols:
        return                    # table not created yet (fresh DB, odd order)
    if 'published_by_hash' not in cols:
        op.add_column(TABLE, sa.Column('published_by_hash', sa.String(length=32),
                                       nullable=False,
                                       server_default=sa.text("''")))
    if 'resolution' not in cols:
        op.add_column(TABLE, sa.Column('resolution', sa.String(length=32),
                                       nullable=False,
                                       server_default=sa.text("'published'")))


def downgrade() -> None:
    bind = op.get_bind()
    cols = _columns(bind)
    if 'resolution' in cols:
        op.drop_column(TABLE, 'resolution')
    if 'published_by_hash' in cols:
        op.drop_column(TABLE, 'published_by_hash')
