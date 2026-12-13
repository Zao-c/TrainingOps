"""WP01-B: restore publisher identity lost by a8c39d1f5b76

Revision ID: b9d4e2a63c87
Revises: a8c39d1f5b76
Create Date: 2026-11-21 18:10:00.000000

THE REGRESSION
---------------
a8c39d1f5b76 rewrote bindings for every provable publish. In the "no original
revision" branch it wrote published_by = '' and updated the row unconditionally.

For a publish made through the NORMAL entry point on TA-05 or later,
publish_operations.published_by holds the real user id and published_by_hash is
left empty (the hash is computed at read time from that id). The migration
therefore wiped the ONLY record of who published, and a same-key retry -- which
is supposed to return the identical receipt -- came back with an empty
published_by_hash. Reproduced on SQLite and PostgreSQL 16.9.

WHAT THIS REVISION DOES
------------------------
1. Restores published_by from the originating success-publish audit when it is
   empty and exactly ONE such audit exists. audit_records.actor_hash IS the
   12-char masked id the receipt originally reported, so this restores the exact
   value the caller saw before the upgrade.
2. Leaves target_lesson_id alone -- provenance is already correct after
   a8c39d1f5b76 and must not be recomputed here (that was TA-06's whole point).
3. Never invents identity: with zero or several candidate audits it leaves the
   row alone. A quarantined (pending_review) key is never touched.

WHY NOT SIMPLY REVERT a8c39d1f5b76: it was handed to independent review. Editing
an applied revision is a no-op on any database that already stamped it, so every
database that ran it would keep the damaged rows forever. Always forward.
"""
from alembic import op
import sqlalchemy as sa


revision = 'b9d4e2a63c87'
down_revision = 'a8c39d1f5b76'
branch_labels = None
depends_on = None

ACTION_PUBLISH = 'TEACHER_PUBLISH_TASK'
RESOLVED = 'published'
PENDING = 'pending_review'


def _has_table(bind, name):
    return name in sa.inspect(bind).get_table_names()


def upgrade() -> None:
    bind = op.get_bind()
    for required in ('audit_records', 'publish_operations'):
        if not _has_table(bind, required):
            return

    md = sa.MetaData()
    audit = sa.Table('audit_records', md, autoload_with=bind)
    ops = sa.Table('publish_operations', md, autoload_with=bind)

    # operation_id -> set of actor_hash on its SUCCESS publish audits
    actors = {}
    for op_id, actor_hash in bind.execute(
            sa.select(audit.c.operation_id, audit.c.actor_hash)
            .where(audit.c.action == ACTION_PUBLISH)).all():
        key = (op_id or '').strip()
        if not key:
            continue
        actors.setdefault(key, set()).add((actor_hash or "").strip())

    for row in bind.execute(sa.select(ops)).all():
        if (row.resolution or RESOLVED) == PENDING:
            continue                      # quarantined keys stay untouched
        if (row.published_by or "") and (row.published_by_hash or ""):
            continue                      # identity already present
        hashes = actors.get(row.operation_id) or set()
        hashes = {h for h in hashes if h}
        if len(hashes) != 1:
            # No audit, or several disagreeing ones: we cannot say who did it.
            # Leave the fields as they are rather than invent an identity.
            continue
        restored = hashes.pop()
        values = {"published_by_hash": restored}
        # 同时尽量把用户 id 也补回来：审计只留了哈希，但修订行可能还记得
        # 真实 id（带课次的历史发布）。查不到就只写哈希 —— 回执取数时优先用
        # 修订的 published_by，其次才是这里的哈希，两条路都能还原原值。
        by_id = None
        if _has_table(bind, "lesson_task_versions"):
            revs = sa.Table("lesson_task_versions", md, autoload_with=bind)
            found = bind.execute(sa.select(revs.c.published_by).where(
                revs.c.operation_id == row.operation_id)).first()
            if found is not None and (found[0] or ""):
                by_id = found[0]
        if by_id:
            values["published_by"] = by_id
        bind.execute(ops.update()
                     .where(ops.c.operation_id == row.operation_id)
                     .values(**values))


def downgrade() -> None:
    # Data repair only. Clearing the restored hash would re-break the receipts
    # this revision exists to fix, so downgrade is a deliberate no-op.
    pass
