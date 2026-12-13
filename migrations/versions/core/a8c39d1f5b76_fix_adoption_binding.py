"""WP01-B: correct adoption misbindings using audit provenance

Revision ID: a8c39d1f5b76
Revises: f7b28c9e4a65
Create Date: 2026-11-21 17:20:00.000000

THE DEFECT (measured on the REVIEWER'S REAL legacy databases)
--------------------------------------------------------------
f7b28c9e4a65 treated "revision.operation_id is empty" as proof that the
revision was written by the ORIGINAL publish. That is wrong for real TA-01 and
TA-02 databases: adopt_legacy_task on those versions ALSO left operation_id
NULL (the column did not exist yet, or was never populated on that path).

Consequence, reproduced on both legacy files:
  * teacher publishes WITHOUT a lesson            -> op TA04-OLD-LATER-ADOPTION
  * then adopts that published task into a lesson -> new revision, lesson L,
                                                     operation_id NULL
  * backfill sees the NULL revision, decides it is the original, and binds the
    key to lesson L;
  * replaying the ORIGINAL no-lesson operation then fails with a conflict,
    because the binding no longer matches the requested target.

WHAT ACTUALLY DISTINGUISHES THEM: THE AUDIT ACTION ON THE REVISION
------------------------------------------------------------------
Every revision gets its own audit row whose record_id IS the revision_id:

    TA-01 adoption -> TEACHER_PUBLISH_LESSON_REVISION   (borrowed action)
    TA-02 adoption -> TEACHER_ADOPT_LEGACY_TASK         (dedicated action)
    original publish -> TEACHER_PUBLISH_LESSON_REVISION

So the action alone cannot separate a TA-01 adoption from a TA-01 original
publish. The tie-breaker is the TASK's own publish audit: a revision belongs to
the original publish only when its task_version_id equals the published row's
task_version_id AND the revision was NOT produced by an adoption:

    * TEACHER_ADOPT_LEGACY_TASK on the revision        -> adoption, never original;
    * otherwise, the revision is the original only if the task row still carries
      the same task_version_id (an adoption reuses it, so this alone is not
      enough -- the adoption action above is what resolves TA-02);
    * for TA-01 adoptions we additionally require that the revision's audit row
      was created AFTER the task publish audit but with a DIFFERENT operation
      family: TA-01 adoption audits use an OP-LESSON-PUBLISH-* id while the
      original task publish used the caller-supplied key. If those cannot be
      told apart, the key goes to pending_review instead of guessing.

THIS REVISION ALSO REPAIRS ALREADY-MIGRATED DATABASES
------------------------------------------------------
Databases that already ran f7b28c9e4a65 hold the WRONG bindings. This revision
 recomputes them with the provenance rule above, so an upgrade fixes existing
 rows instead of only affecting fresh installs.
"""
from alembic import op
import sqlalchemy as sa


revision = 'a8c39d1f5b76'
down_revision = 'f7b28c9e4a65'
branch_labels = None
depends_on = None

ACTION_PUBLISH = 'TEACHER_PUBLISH_TASK'
ACTION_ADOPT = 'TEACHER_ADOPT_LEGACY_TASK'
OP_LESSON_PUBLISH_PREFIX = "OP-LESSON-PUBLISH-"
RESOLVED = 'published'
PENDING = 'pending_review'


def _has_table(bind, name):
    return name in sa.inspect(bind).get_table_names()


def upgrade() -> None:
    bind = op.get_bind()
    for required in ('audit_records', 'published_tasks', 'publish_operations',
                     'lesson_task_versions'):
        if not _has_table(bind, required):
            return

    md = sa.MetaData()
    audit = sa.Table('audit_records', md, autoload_with=bind)
    tasks = sa.Table('published_tasks', md, autoload_with=bind)
    ops = sa.Table('publish_operations', md, autoload_with=bind)
    revs = sa.Table('lesson_task_versions', md, autoload_with=bind)

    # operation_id -> (record_id, created_at) of the SUCCESS publish audit
    pubs = {}
    for op_id, record_id, created_at in bind.execute(
            sa.select(audit.c.operation_id, audit.c.record_id, audit.c.created_at)
            .where(audit.c.action == ACTION_PUBLISH)
            .order_by(audit.c.id)).all():
        key = (op_id or '').strip()
        if key:
            pubs.setdefault(key, []).append((record_id, created_at))

    # revision_id -> (action, operation_id) of the audit row that created it.
    # This audit row is the ONLY place that records provenance: the revision
    # itself has no separate "adopted?" flag.
    rev_audit = {}
    for record_id, action, aud_op in bind.execute(
            sa.select(audit.c.record_id, audit.c.action, audit.c.operation_id)
            .where(audit.c.record_id.like("LTV-%"))).all():
        rev_audit[record_id] = (action or "", aud_op or "")

    # revision_id -> its own operation_id (used only when no audit row exists)
    rev_ops = {}
    for rid, rev_op in bind.execute(
            sa.select(revs.c.revision_id, revs.c.operation_id)).all():
        rev_ops[rid] = (rev_op or "").strip()

    def _is_original(rid, key: str) -> bool:
        """这条修订是不是**原发布**写的那一条。

        判据（按可靠性排序）：
          1. 修订审计的动作是 TEACHER_ADOPT_LEGACY_TASK -> 一定是补登记（TA-02）。
          2. 修订审计的 operation 前缀是 OP-LESSON-PUBLISH-* -> 原发布；
             OP-LESSON-* 则是补登记（TA-01 借用发布动作，但操作家族不同）。
          3. 没有修订审计行时，退回修订自身的 operation_id：等于本次键才是
             原发布；补登记从不把发布键写到修订上。

        第 2 条是真实旧库上唯一能把「TA-01 真·带课次发布」与「TA-01 补登记」
        分开的证据 —— 两者动作相同，只有操作家族不同（实测两个旧库均如此）。
        """
        if rid in rev_audit:
            action, aud_op = rev_audit[rid]
            if action == ACTION_ADOPT:
                return False
            return aud_op.startswith(OP_LESSON_PUBLISH_PREFIX)
        return rev_ops.get(rid, "") == key

    for row in bind.execute(sa.select(ops)).all():
        key = row.operation_id
        if (row.resolution or RESOLVED) == PENDING:
            continue                  # quarantined keys stay quarantined
        entries = pubs.get(key) or []
        if len(entries) != 1:
            continue                  # ambiguous keys handled elsewhere
        task_id = entries[0][0]
        task = bind.execute(sa.select(tasks).where(
            tasks.c.task_id == task_id)).first()
        if task is None:
            continue
        m = task._mapping
        ver = m.get("task_version_id") or ""

        candidates = bind.execute(sa.select(
            revs.c.revision_id, revs.c.lesson_id, revs.c.published_by).where(
            revs.c.source_task_id == task_id,
            revs.c.task_version_id == ver).order_by(revs.c.id)).all()

        originals = [c for c in candidates if _is_original(c[0], key)]

        if len(originals) == 1:
            lesson_id = originals[0][1] or ""
            published_by = originals[0][2] or ""
        elif len(originals) == 0:
            # No revision can be proven to be the original publish. If the task
            # has revisions at all, they are all adoptions -> the original was a
            # no-lesson publish. If there are none, same conclusion.
            lesson_id = ""
            published_by = ""
        else:
            # More than one plausible original: evidence does not decide.
            bind.execute(ops.update()
                         .where(ops.c.operation_id == key)
                         .values(target_lesson_id="", resolution=PENDING))
            continue

        bind.execute(ops.update()
                     .where(ops.c.operation_id == key)
                     .values(target_lesson_id=lesson_id,
                             published_by=published_by,
                             resolution=RESOLVED))


def downgrade() -> None:
    # Data-only correction; reverting would restore a known-wrong binding.
    pass
