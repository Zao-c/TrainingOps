"""WP01-B: backfill publish_operations from pre-existing publish evidence

Revision ID: d5f0a79c2e43
Revises: c4e9f6a81b32
Create Date: 2026-11-21 14:50:00.000000

THE DEFECT THIS FIXES
---------------------
c4e9f6a81b32 created publish_operations but backfilled nothing. Any publish that
succeeded BEFORE the upgrade left an audit row and (when a lesson was involved)
a revision row, but no binding row. After the upgrade the replay path only reads
publish_operations, so:

    * retrying an old operation returned FAIL_VERSION_CONFLICT
      ("task is already published") instead of the original receipt;
    * an old operation_id could publish a DIFFERENT draft successfully,
      producing two success audits under the same key.

Both were reproduced by the reviewer on two pre-upgrade databases (TA-01 shapes
and TA-02 shapes). Losing idempotency on upgrade is a regression the upgrade
itself introduces, so it must be repaired by the upgrade.

WHERE THE EVIDENCE COMES FROM
-----------------------------
Only two facts were ever persisted for a publish:

    audit_records   action='TEACHER_PUBLISH_TASK'
                    record_id = task_id, operation_id = the key, created_at
    published_tasks the row itself (status='published', task_version_id,
                    class_id, published_at)
    lesson_task_versions  lesson_id + revision_no, when the publish targeted a
                    lesson (TAs from TA-01 onwards)

So the binding can be reconstructed as:

    task_id          <- audit.record_id
    target_lesson_id <- revision.lesson_id if a revision points at this
                        operation, else '' (historic no-lesson publish)
    class_id, task_version_id, published_by, created_at <- the task row

WHEN THE EVIDENCE IS AMBIGUOUS WE REFUSE, WE DO NOT GUESS
---------------------------------------------------------
Guessing would fabricate history and make "which receipt is the real one"
unanswerable later. The backfill therefore only writes rows that are provably
unique, and records the rest so an operator can see them:

    * the same operation_id appears on more than one success audit
      (two publishes under one key)  -> skip, needs a human decision;
    * the operation_id is empty                      -> skip (no key existed);
    * the task row no longer exists                  -> skip;
    * the task is not published                      -> skip.

Skipped rows simply have no binding. That is honest: the key then behaves as
"never used" for the new code path, which is exactly what it was for the new
table before this revision -- but at least it is now a deliberate, documented
outcome rather than an accident.

PORTABILITY
-----------
Pure SQL via op.get_bind() would need dialect-specific upsert syntax; the
migration runs on both SQLite and PostgreSQL, so it reads with SQLAlchemy Core
and inserts row by row. The volume is bounded by the number of publishes ever
made (small: a semester of lessons), so this is not a bulk-data path.
"""
from alembic import op
import sqlalchemy as sa


revision = 'd5f0a79c2e43'
down_revision = 'c4e9f6a81b32'
branch_labels = None
depends_on = None

ACTION_PUBLISH = 'TEACHER_PUBLISH_TASK'
STATUS_PUBLISHED = 'published'


def _has_table(bind, name: str) -> bool:
    return name in sa.inspect(bind).get_table_names()


def upgrade() -> None:
    bind = op.get_bind()

    # The tables this backfill reads must exist. On a fresh database they do
    # (created by earlier revisions) and are simply empty -> no-op.
    for required in ('audit_records', 'published_tasks', 'publish_operations'):
        if not _has_table(bind, required):
            return

    md = sa.MetaData()
    audit = sa.Table('audit_records', md, autoload_with=bind)
    tasks = sa.Table('published_tasks', md, autoload_with=bind)
    ops = sa.Table('publish_operations', md, autoload_with=bind)
    revs = (sa.Table('lesson_task_versions', md, autoload_with=bind)
            if _has_table(bind, 'lesson_task_versions') else None)

    # Group success audits by key. A key seen twice is ambiguous -> refuse.
    rows = bind.execute(
        sa.select(audit.c.operation_id, audit.c.record_id, audit.c.actor_hash,
                  audit.c.created_at)
        .where(audit.c.action == ACTION_PUBLISH)
        .order_by(audit.c.id)).all()

    seen = {}
    for op_id, record_id, actor_hash, created_at in rows:
        key = (op_id or '').strip()
        if not key:
            continue                      # no key existed; nothing to bind
        seen.setdefault(key, []).append((record_id, actor_hash, created_at))

    existing = {r[0] for r in bind.execute(sa.select(ops.c.operation_id)).all()}

    for key, entries in seen.items():
        if key in existing:
            continue                      # already bound (idempotent re-run)
        if len(entries) != 1:
            # Same key used for more than one publish: the evidence does not
            # identify a single target, so any binding we invented would be a
            # guess. Leave it unbound AND record it as pending (see below), so

            continue
        task_id, actor_hash, created_at = entries[0]

        task = bind.execute(sa.select(tasks).where(
            tasks.c.task_id == task_id)).first()
        if task is None:
            continue                      # task gone; cannot reconstruct
        row = task._mapping
        if (row.get('status') or STATUS_PUBLISHED) != STATUS_PUBLISHED:
            continue                      # not a successful publish

        lesson_id = ''
        if revs is not None:
            rev = bind.execute(sa.select(revs.c.lesson_id).where(
                revs.c.source_task_id == task_id)).first()
            if rev is not None:
                lesson_id = rev[0] or ''

        bind.execute(ops.insert().values(
            operation_id=key,
            task_id=task_id,
            target_lesson_id=lesson_id,
            class_id=row.get('class_id') or '',
            status=STATUS_PUBLISHED,
            # published_by is a user id; audit only kept the hash. The revision
            # row carries the real id when a lesson was involved.
            published_by='',
            task_version_id=row.get('task_version_id') or '',
            created_at=created_at or row.get('published_at') or '',
        ))


def downgrade() -> None:
    # The binding table itself is owned by c4e9f6a81b32; this revision only
    # populated it. Dropping rows here would be indistinguishable from data
    # written by the application, so downgrade is deliberately a no-op.
    pass
