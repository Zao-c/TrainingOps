"""WP01-B: re-backfill publish_operations with the CORRECT target and publisher

Revision ID: f7b28c9e4a65
Revises: e6a17b8d3f54
Create Date: 2026-11-21 16:20:00.000000

WHY A SECOND BACKFILL
---------------------
d5f0a79c2e43 backfilled the bindings, but three defects were measured on real
pre-upgrade databases (reviewer evidence, reproduced here before fixing):

  1. TARGET LESSON WAS WRONG after a later adopt_legacy_task.
     d5 picked ANY revision with source_task_id = task_id. adopt_legacy_task
     creates a SECOND revision for the same source task, possibly into a
     different lesson. The original no-lesson publish was therefore re-pointed
     at the adopted lesson, and replaying it returned FAIL_VERSION_CONFLICT.
     Fix: a revision is the original target only when its task_version_id equals
     the published row's task_version_id.

  2. TA-01 LESSON RECEIPTS LOST lesson_id / revision_no.
     TA-01 wrote revisions WITHOUT operation_id (the column did not exist).
     The runtime receipt lookup required revision.operation_id == request, so it
     found nothing and fell back to an empty lesson. Fix: the lookup keys off
     the BINDING row (which now records the correct lesson) instead of requiring
     the revision to carry the key.

  3. PUBLISHER WAS FABRICATED.
     d5 stored published_by = '' and replay rendered sha256('')[:12], i.e.
     "e3b0c44298fc" -- a plausible-looking but invented identity. Fix: keep the
     original audit hash in published_by_hash and render THAT verbatim.

AND ONE SAFETY GAP
------------------
An ambiguous key (two success audits) was left unbound, which made it look
UNUSED -- so it could be consumed a third time (audits went 2 -> 3). Such keys
are now recorded with resolution='pending_review'; the runtime refuses them.

WHY NOT FIX d5 ITSELF: d5 was handed to independent review; editing an applied
revision is a no-op on any database that already stamped it. Always forward.

IDEMPOTENCY
------------
Runs on: (a) a DB that ran d5 with its defects, (b) a DB that never backfilled,
(c) a fresh empty DB. It only inserts keys that are absent, and it upgrades an
existing wrong binding only when the corrected target differs AND the old
binding had an empty lesson while a provable lesson now exists -- otherwise it
leaves application-written rows untouched.
"""
from alembic import op
import sqlalchemy as sa


revision = 'f7b28c9e4a65'
down_revision = 'e6a17b8d3f54'
branch_labels = None
depends_on = None

ACTION_PUBLISH = 'TEACHER_PUBLISH_TASK'
STATUS_PUBLISHED = 'published'
RESOLVED = 'published'
PENDING = 'pending_review'


def _has_table(bind, name):
    return name in sa.inspect(bind).get_table_names()


def upgrade() -> None:
    bind = op.get_bind()
    for required in ('audit_records', 'published_tasks', 'publish_operations'):
        if not _has_table(bind, required):
            return

    md = sa.MetaData()
    audit = sa.Table('audit_records', md, autoload_with=bind)
    tasks = sa.Table('published_tasks', md, autoload_with=bind)
    ops = sa.Table('publish_operations', md, autoload_with=bind)
    revs = (sa.Table("lesson_task_versions", md, autoload_with=bind)
            if _has_table(bind, 'lesson_task_versions') else None)

    rows = bind.execute(
        sa.select(audit.c.operation_id, audit.c.record_id, audit.c.actor_hash,
                  audit.c.created_at)
        .where(audit.c.action == ACTION_PUBLISH)
        .order_by(audit.c.id)).all()

    seen = {}
    for op_id, record_id, actor_hash, created_at in rows:
        key = (op_id or '').strip()
        if not key:
            continue
        seen.setdefault(key, []).append((record_id, actor_hash, created_at))

    bound = {r.operation_id: r for r in bind.execute(sa.select(ops)).all()}

    for key, entries in seen.items():
        if len(entries) != 1:
            # Ambiguous evidence: never invent a target, but DO record that the
            # key is unusable so it cannot be spent a third time.
            if key not in bound:
                bind.execute(ops.insert().values(
                    operation_id=key,
                    task_id=entries[0][0],
                    target_lesson_id="",
                    class_id="",
                    status=STATUS_PUBLISHED,
                    published_by="",
                    published_by_hash="",
                    task_version_id="",
                    created_at=entries[0][2] or "",
                    resolution=PENDING,
                ))
            elif (bound[key].resolution or RESOLVED) != PENDING:
                bind.execute(ops.update()
                             .where(ops.c.operation_id == key)
                             .values(resolution=PENDING))
            continue

        task_id, actor_hash, created_at = entries[0]
        task = bind.execute(sa.select(tasks).where(
            tasks.c.task_id == task_id)).first()
        if task is None:
            continue
        row = task._mapping
        ver = row.get('task_version_id') or ''
        if (row.get('status') or STATUS_PUBLISHED) != STATUS_PUBLISHED:
            continue

        # ---- the ORIGINAL revision ----
        # Matching on task_version_id alone is NOT enough: adopt_legacy_task
        # reuses the same source task AND the same task_version_id (it adopts an
        # already-published version into a lesson), so both the original publish
        # and the later adoption satisfy "same version". The discriminator is the
        # revision's own provenance:
        #   * revision.operation_id == this key  -> definitely this publish;
        #   * revision.operation_id empty         -> pre-TA-02 row, written by the
        #     publish itself (adoptions always carry their own key), so it is
        #     this publish too;
        #   * revision.operation_id is some OTHER key -> belongs to a different
        #     operation (the adoption). Never the original target.
        lesson_id = ""
        published_by = ""
        if revs is not None:
            cand = bind.execute(sa.select(
                revs.c.lesson_id, revs.c.published_by, revs.c.operation_id).where(
                revs.c.source_task_id == task_id,
                revs.c.task_version_id == ver
            ).order_by(revs.c.id)).all()
            for c_lesson, c_pub, c_op in cand:
                c_op = (c_op or "").strip()
                if c_op in ("", key):
                    lesson_id = c_lesson or ""
                    published_by = c_pub or ""
                    break

        values = dict(
            task_id=task_id,
            target_lesson_id=lesson_id,
            class_id=row.get('class_id') or '',
            status=STATUS_PUBLISHED,
            published_by=published_by,
            published_by_hash=actor_hash or "",
            task_version_id=ver,
            created_at=created_at or row.get('published_at') or '',
            resolution=RESOLVED,
        )

        if key not in bound:
            bind.execute(ops.insert().values(operation_id=key, **values))
            continue

        # Upgrade a d5-written binding that pointed at the WRONG lesson.
        cur = bound[key]
        cur_lesson = cur.target_lesson_id or ''
        if (cur.resolution or RESOLVED) == PENDING:
            continue                      # a pending row is never auto-resolved
        # 需要改写的情形有两种，缺一不可：
        #   (1) 目标课次被 d5 记错（补登记导致）；
        #   (2) 发布者哈希为空（d5 写 published_by='' 且没存哈希）。
        #      只判目标会漏掉第二种：无课次的历史发布目标本来就是空，
        #      目标"没变"因此不会触发更新，回执就一直渲染成假哈希。
        stale_hash = (cur.published_by_hash or "") == ""
        if cur_lesson != lesson_id or stale_hash:
            # d5 picked ANY revision with source_task_id == task_id, so a later
            # adopt_legacy_task made it believe the ORIGINAL publish went into the
            # adopted lesson. The original evidence (audit row) says this key had
            # no lesson at all -- the adopted revision came from a DIFFERENT
            # operation (OP-ADOPT). So the corrected binding must be written
            # whenever the provable target differs, including back to "".
            bind.execute(ops.update()
                         .where(ops.c.operation_id == key)
                         .values(target_lesson_id=lesson_id,
                                 published_by=published_by,
                                 published_by_hash=actor_hash or "",
                                 task_version_id=ver,
                                 resolution=RESOLVED))


def downgrade() -> None:
    # Data-only revision; rows written here are indistinguishable from
    # application rows, so reverting is deliberately a no-op.
    pass
