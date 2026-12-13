"""Business tables — docs/specs/contract-dictionary.md §5.

UNIQUE(operation_id) lives ONLY on DifficultyRecordRow (G13). AuditRecordRow
links by record_id and has no operation_id unique constraint.
"""
from typing import Optional

from sqlalchemy import JSON, String, Text, Integer, UniqueConstraint, Index, text
from sqlalchemy.orm import Mapped, mapped_column
from .db import Base


class TrainingRunRow(Base):
    __tablename__ = "training_runs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    training_run_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    user_id: Mapped[str] = mapped_column(String(64), nullable=False)
    tenant_id: Mapped[str] = mapped_column(String(64), nullable=False)
    class_id: Mapped[str] = mapped_column(String(64), nullable=False)
    published_task_id: Mapped[str] = mapped_column(String(64), nullable=False)
    task_version_id: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(32), default="active")


class PublishedTaskRow(Base):
    """已发布课次任务（学生 get_lesson_task 的权威来源）。

    V2-D01：这里同时承载「教师任务草稿 -> 发布」的生命周期。历史上本表
    只有发布后的行，没有状态、没有归属教师、没有期限，所以「教师发布任务」
    根本无处落库。新增列全部 nullable 或带 server_default，既能让
    create_all() 建新库，也能让 upgrade() 在已有库上原地加列而不丢行。

    状态机（status）：
        draft      -- 教师已创建，学生不可见
        published  -- 已发布，本班学生可见并可领取
        archived   -- 已归档，不再出现在学生任务列表（历史可查）

    注意：get_lesson_task 的三段式语义（存在性 404 / 权限 403 / scope 内取
    最大 version）不变；本表新增列不参与该判定，除非显式加 published 过滤。
    """
    __tablename__ = "published_tasks"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    task_version_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    published_task_id: Mapped[str] = mapped_column(String(64), nullable=False)
    class_id: Mapped[str] = mapped_column(String(64), nullable=False)
    goal: Mapped[str] = mapped_column(Text, nullable=False)
    steps_json: Mapped[str] = mapped_column(Text, default="[]")
    material_refs_json: Mapped[str] = mapped_column(Text, default="[]")
    version: Mapped[int] = mapped_column(Integer, default=1)
    # ---- V2-D01 教师发布生命周期 ----
    task_id: Mapped[str] = mapped_column(String(64), nullable=True)
    title: Mapped[str] = mapped_column(String(200), nullable=True)
    course_code: Mapped[str] = mapped_column(String(64), nullable=True)
    requirements: Mapped[str] = mapped_column(Text, nullable=True)
    deadline: Mapped[str] = mapped_column(String(32), nullable=True)
    status: Mapped[str] = mapped_column(String(32), nullable=True,
                                        server_default=text("'published'"))
    created_by: Mapped[str] = mapped_column(String(64), nullable=True)
    tenant_id: Mapped[str] = mapped_column(String(64), nullable=True)
    created_at: Mapped[str] = mapped_column(String(32), nullable=True)
    published_at: Mapped[str] = mapped_column(String(32), nullable=True)
    __table_args__ = (Index("ix_published_task_class", "class_id"),)


class TaskClaimRow(Base):
    """学生领取记录（V2-D01-B）。

    为什么需要独立于 training_runs
    ------------------------------
    training_runs 是「一次训练执行」，历史上由种子数据直接塞入，没有任何
    领取动作的痕迹（谁在什么时候领的、领取的幂等键是什么）。领取必须有
    自己的权威行：
      * UNIQUE(user_id, task_version_id) 是**幂等的物理保证** —— 重复领取
        不会产生第二行，服务层据此返回既有 training_run_id 且 created=false。
        仅靠「先查再插」在并发下会漏，唯一约束才是最终防线。
      * operation_id UNIQUE 让「响应丢失后重试」也能定位到同一业务操作。
      * status 独立于 TrainingRun.status：领取 -> 已提交 是教学语义，
        与训练执行状态解耦。

    审计：claim 与 submit 各写一条 audit_records（同事务），actor_hash 脱敏。
    """
    __tablename__ = "task_claims"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    claim_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    operation_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    user_id: Mapped[str] = mapped_column(String(64), nullable=False)
    tenant_id: Mapped[str] = mapped_column(String(64), nullable=False)
    class_id: Mapped[str] = mapped_column(String(64), nullable=False)
    task_version_id: Mapped[str] = mapped_column(String(64), nullable=False)
    published_task_id: Mapped[str] = mapped_column(String(64), nullable=False)
    training_run_id: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False,
                                        server_default=text("'claimed'"))
    claimed_at: Mapped[str] = mapped_column(String(32), nullable=False)
    submitted_at: Mapped[str] = mapped_column(String(32), nullable=True)
    __table_args__ = (
        UniqueConstraint("user_id", "task_version_id", name="uq_claim_user_task"),
        Index("ix_claim_task", "task_version_id"),
    )


class TrainingProgressEventRow(Base):
    """学生训练过程事件（V2-D01-B 的真实进度数据源）。

    每完成/记录一步就落一行，进度 = 该 run 下 DISTINCT step_no 的完成数
    / 任务总步数。绝不存「百分比」这种派生值：派生值一旦落库就会与事实
    漂移（这正是旧实现硬编码「已完成第 1 步」的根因）。

    operation_id UNIQUE：同一个提交动作重试不会重复记一步。
    """
    __tablename__ = "training_progress_events"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    event_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    operation_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    training_run_id: Mapped[str] = mapped_column(String(64), nullable=False)
    user_id: Mapped[str] = mapped_column(String(64), nullable=False)
    task_version_id: Mapped[str] = mapped_column(String(64), nullable=False)
    step_no: Mapped[int] = mapped_column(Integer, nullable=False)
    event: Mapped[str] = mapped_column(String(32), nullable=False)
    note: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("''"))
    created_at: Mapped[str] = mapped_column(String(32), nullable=False)
    __table_args__ = (Index("ix_progress_run", "training_run_id"),)


class MaterialRefRow(Base):
    __tablename__ = "material_refs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    evidence_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    task_version_id: Mapped[str] = mapped_column(String(64), nullable=False)
    file_version: Mapped[str] = mapped_column(String(32), default="v1")
    locator: Mapped[str] = mapped_column(String(256), default="")
    summary: Mapped[str] = mapped_column(Text, default="")
    authorized: Mapped[int] = mapped_column(Integer, default=1)
    #: 该材料在真实资料库中对应的文档 ID（`doc_*`）。
    #:
    #: 为什么需要它：授权体系按 doc_id 授权，而本表原先只有 evidence_id 与
    #: locator（合成路径），两者都推不出 doc_id。结果是「发布时校验收权」只能
    #: 退化成课程级判断，无法回答「这一条材料对应哪份文档、它还在授权内吗」。
    #:
    #: 空串表示「尚未绑定到资料库」（历史合成引用）。这类行不允许被当作
    #: 已授权材料下发给学生 —— 见 repository.search_lesson_materials。
    doc_id: Mapped[str] = mapped_column(String(64), nullable=False,
                                        server_default=text("''"))
    __table_args__ = (Index("ix_material_task", "task_version_id"),)


class EnrollmentRow(Base):
    __tablename__ = "enrollments"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(String(64), nullable=False)
    class_id: Mapped[str] = mapped_column(String(64), nullable=False)
    role: Mapped[str] = mapped_column(String(32), nullable=False)
    tenant_id: Mapped[str] = mapped_column(String(64), nullable=False)
    __table_args__ = (UniqueConstraint("user_id", "class_id", name="uq_enroll"),)


class DifficultyRecordRow(Base):
    __tablename__ = "difficulty_records"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    record_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    training_run_id: Mapped[str] = mapped_column(String(64), nullable=False)
    operation_id: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    evidence_refs_json: Mapped[str] = mapped_column(Text, default="[]")
    escalation_context: Mapped[Optional[dict]] = mapped_column(JSON(none_as_null=True), nullable=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="student_reported")
    proposal_version: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[str] = mapped_column(String(32), nullable=False)


class AuditRecordRow(Base):
    """Same transaction as the business row; no UNIQUE(operation_id) here (G13)."""
    __tablename__ = "audit_records"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    record_id: Mapped[str] = mapped_column(String(64), nullable=False)
    operation_id: Mapped[str] = mapped_column(String(64), nullable=False)
    actor_hash: Mapped[str] = mapped_column(String(32), nullable=False)
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    trace_id: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[str] = mapped_column(String(32), nullable=False)
    __table_args__ = (Index("ix_audit_op", "operation_id"),)


# ---------------------------------------------------------------------------
# Course material authorization (RAG-REAL-AUTHZ-02).
#
# WHY THESE TABLES LIVE IN THE CORE CONTEXT
#   The only authoritative description of "which class may read which material"
#   has to be ONE place, and it must be transactional with the rest of the core
#   domain (grants + audit rows commit or roll back together). The retrieval
#   layer (src/rag) then takes a *value object* resolved from here and pushes the
#   filter into SQL WHERE - it never reads these rows itself.
#
# NO CROSS-DATABASE FOREIGN KEYS
#   The real documents live in a separate SQLite file (assets/real/library.db,
#   table documents). doc_id / course_code are therefore STRING MIRRORS only:
#   there is no FK, no CHECK, and no join. A grant may reference a doc_id that
#   does not exist (yet); it simply never matches anything. This is deliberate:
#   the two databases are independent and either one may be rebuilt alone.
#
# LEAST PRIVILEGE (load-bearing rule)
#   course_grants grants a whole COURSE. material_grants grants ONE DOCUMENT and
#   its course_code column is an audit mirror ONLY - it must never be promoted
#   into MaterialScope.course_codes, otherwise a single-document grant would
#   silently become "the whole course is readable".
# ---------------------------------------------------------------------------


class CourseGrantRow(Base):
    """班级级课程授权：UNIQUE(class_id, course_code)."""
    __tablename__ = "course_grants"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    # canonical() class id (src/contracts/class_ids.py); reads expand aliases.
    class_id: Mapped[str] = mapped_column(String(64), nullable=False)
    course_code: Mapped[str] = mapped_column(String(64), nullable=False)
    grant_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    operation_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    granted_by: Mapped[str] = mapped_column(String(64), nullable=False)
    granted_at: Mapped[str] = mapped_column(String(32), nullable=False)
    note: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("''"))
    created_at: Mapped[str] = mapped_column(String(32), nullable=False)
    __table_args__ = (
        UniqueConstraint("class_id", "course_code", name="uq_course_grant"),
        Index("ix_course_grant_class", "class_id"),
    )


class MaterialGrantRow(Base):
    """单文档授权：UNIQUE(class_id, doc_id). course_code is audit-only."""
    __tablename__ = "material_grants"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    class_id: Mapped[str] = mapped_column(String(64), nullable=False)
    doc_id: Mapped[str] = mapped_column(String(64), nullable=False)
    course_code: Mapped[str] = mapped_column(String(64), nullable=False)
    grant_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    operation_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    granted_by: Mapped[str] = mapped_column(String(64), nullable=False)
    granted_at: Mapped[str] = mapped_column(String(32), nullable=False)
    note: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("''"))
    created_at: Mapped[str] = mapped_column(String(32), nullable=False)
    __table_args__ = (
        UniqueConstraint("class_id", "doc_id", name="uq_material_grant"),
        Index("ix_material_grant_class", "class_id"),
        Index("ix_material_grant_doc", "doc_id"),
    )


class MaterialShareRow(Base):
    """显式公共共享：UNIQUE(doc_id, scope)；当前只有 scope='all_classes' 生效。"""
    __tablename__ = "material_shares"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    doc_id: Mapped[str] = mapped_column(String(64), nullable=False)
    scope: Mapped[str] = mapped_column(String(32), nullable=False,
                                       server_default=text("'all_classes'"))
    share_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    operation_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    granted_by: Mapped[str] = mapped_column(String(64), nullable=False)
    granted_at: Mapped[str] = mapped_column(String(32), nullable=False)
    note: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("''"))
    created_at: Mapped[str] = mapped_column(String(32), nullable=False)
    __table_args__ = (UniqueConstraint("doc_id", "scope", name="uq_material_share"),);

# ---------------------------------------------------------------------------
# V2-D03-TEACHER-WORKBENCH / Agent B: 教师核验判定（task_review_records）
#
# WHY A SEPARATE DOMAIN FROM F09 (difficulty_records)
#   F09 核验的是「学生自述的困难记录」，产出 VerificationRecordRow；本表核验的是
#   「学生提交的训练记录」task_claims.status='submitted'。两者对象、状态机、审计
#   语义都不同，因此是独立表而不是给 F09 加一列 —— 混表会让 F09 的
#   「student_reported 绝不自动升级」纪律失去可判定性。
#
# WHY UNIQUE(claim_id) IS THE LOAD-BEARING CONSTRAINT
#   核验是**判定**，不是**日志**：一份提交只允许有一个结论。若允许同一 claim 多行，
#   「这个学生到底算通过还是退回」就没有唯一答案，工作台「已核验数」也会重复计数。
#   「先查再插」在并发下会漏，唯一约束才是最终防线：捕获 IntegrityError 后回查，
#   返回 already_processed（见 src/tasks/review.py）。
#
# WHY operation_id IS ALSO UNIQUE
#   UNIQUE(claim_id) 只保证「一份提交一条判定」，管不住**整批请求重放**：同一批
#   重放时 claim 已被核验会走 already_processed 分支，结果会与首次不一致。
#   请求层幂等需要自己的键，故 operation_id 独立唯一。
#
# AUDIT (same transaction, G13)
#   每条核验行配一条 audit_records(action='TEACHER_REVIEW_TASK')，同事务提交。
#   already_processed 不写审计（那是重放，不是新动作），因此恒等式
#   COUNT(audit WHERE action='TEACHER_REVIEW_TASK') == COUNT(task_review_records)
#   永远成立。audit_records.operation_id 没有唯一约束，所以幂等绝不能依赖审计表。
#
# NEVER WRITES BACK TO THE STUDENT'S RECORD
#   本表只追加。核验绝不 UPDATE task_claims.status / submitted_at，也不触碰
#   training_progress_events —— 学生自报事实与教师判定是两个独立事实，各自留痕。
# ---------------------------------------------------------------------------
class TaskReviewRow(Base):
    """教师对一次学生提交（task_claims）的判定。一份提交只有一条判定。"""
    __tablename__ = "task_review_records"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    review_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    operation_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    batch_id: Mapped[str] = mapped_column(String(64), nullable=False)
    #: UNIQUE：业务幂等的物理防线（见上方 WHY）。
    claim_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    class_id: Mapped[str] = mapped_column(String(64), nullable=False)
    task_version_id: Mapped[str] = mapped_column(String(64), nullable=False)
    #: 被核验学生的原始 id：内部排障用，响应里绝不出现。
    user_id: Mapped[str] = mapped_column(String(64), nullable=False)
    #: 冻结取值：'verified' / 'rejected'（服务层校验，非法值 FAIL_SCHEMA）。
    verdict: Mapped[str] = mapped_column(String(32), nullable=False)
    comment: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("''"))
    #: 核验教师原始 id：内部用；对外只给 reviewer_hash。
    reviewer_user_id: Mapped[str] = mapped_column(String(64), nullable=False)
    reviewer_hash: Mapped[str] = mapped_column(String(32), nullable=False)
    created_at: Mapped[str] = mapped_column(String(32), nullable=False)
    __table_args__ = (
        Index("ix_review_class", "class_id"),
        Index("ix_review_task", "task_version_id"),
        Index("ix_review_claim", "claim_id"),
    )


# ---------------------------------------------------------------------------
# WP01-A：课程项目 / 课次 / 课次任务正式修订
#
# WHY A SEPARATE MODEL INSTEAD OF ADDING COLUMNS TO published_tasks
#   旧模型里「一个已发布任务行」同时承担了三个概念：某一课次、某一版内容、
#   学生可见的发布记录。于是同一个课次的第二版只能**原地 UPDATE** 那一行，
#   而这一行已经被学生的 task_claims / training_runs 引用着 —— 一次改版就会
#   把「学生当初领的到底是什么」改写掉。WP01 要求的「同课次 v1/v2 可独立
#   回读，旧学生领取继续指向 v1」在这个形状下不可能成立。
#
#   因此拆成三层，每层只回答一个问题：
#       course_projects        这门课在这个班是谁的、叫什么（稳定身份）
#       lessons                哪一次课（时间与顺序稳定，跨版本不变）
#       lesson_task_versions   该课次第几次正式发布、指向哪个不可变内容行
#
# WHY lesson_task_versions DOES NOT STORE A CONTENT SNAPSHOT
#   内容快照已经在 published_tasks 的那一行里，并且那一行**发布后不再 UPDATE**
#   （见 src/tasks/publish.py：发布即冻结，改版必须新建行）。修订表再存一份
#   title/goal/steps 只会制造第二份真相：两份一旦漂移，"学生当初看到的版本"
#   就不可判定。所以修订表只存**引用**（task_version_id / published_task_id）
#   与版本生命周期（revision_no / status）。
#
# WHY (lesson_id, revision_no) IS UNIQUE
#   并发下两个教师同时给同一课次发版，只靠"先查 max 再插"会得到两个 v2。
#   唯一约束是物理防线，服务层捕获 IntegrityError 后回查既有修订。
#
# WHY status ONLY EVER MOVES FORWARD (published -> superseded)
#   修订一旦发布，内容与编号都不可变；唯一会变化的是"是否仍是该课次的当前
#   版本"。这属于生命周期，不是内容改写，因此不违反不可变性 —— 旧修订行
#   永远保留，学生的历史领取继续能顺着 task_version_id 读到当初的内容。
# ---------------------------------------------------------------------------
class CourseProjectRow(Base):
    """课程项目：一门课在一个班的稳定身份（跨课次、跨版本不变）。"""
    __tablename__ = "course_projects"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    project_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    #: canonical() 之后的班级 ID；写入路径必须规范化（见 class_ids.py）。
    class_id: Mapped[str] = mapped_column(String(64), nullable=False)
    course_code: Mapped[str] = mapped_column(String(64), nullable=False,
                                             server_default=text("''"))
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    tenant_id: Mapped[str] = mapped_column(String(64), nullable=False,
                                           server_default=text("''"))
    created_by: Mapped[str] = mapped_column(String(64), nullable=False,
                                            server_default=text("''"))
    created_at: Mapped[str] = mapped_column(String(32), nullable=False)
    __table_args__ = (
        Index("ix_course_project_class", "class_id"),
        UniqueConstraint("class_id", "course_code", "title",
                         name="uq_course_project_identity"),
    )


class LessonRow(Base):
    """课次：某一门课的具体一次课（时间/顺序稳定，内容随修订演进）。"""
    __tablename__ = "lessons"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    lesson_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    project_id: Mapped[str] = mapped_column(String(64), nullable=False)
    class_id: Mapped[str] = mapped_column(String(64), nullable=False)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    #: 课次顺序（1,2,3...）；同一项目内允许重复，仅作展示排序，不作身份。
    sequence_no: Mapped[int] = mapped_column(Integer, nullable=False,
                                             server_default=text("0"))
    #: 计划上课时间（ISO-8601 UTC）。空串表示尚未排期，不伪造时间。
    scheduled_at: Mapped[str] = mapped_column(String(32), nullable=False,
                                              server_default=text("''"))
    tenant_id: Mapped[str] = mapped_column(String(64), nullable=False,
                                           server_default=text("''"))
    created_by: Mapped[str] = mapped_column(String(64), nullable=False,
                                            server_default=text("''"))
    created_at: Mapped[str] = mapped_column(String(32), nullable=False)
    __table_args__ = (
        Index("ix_lesson_project", "project_id"),
        Index("ix_lesson_class", "class_id"),
    )


class PublishOperationRow(Base):
    """发布幂等键的**唯一**登记表（TA-03）。

    为什么需要一张独立的表，而不是靠审计行或修订行推断：
      幂等键 operation_id 必须同时绑定"做了什么目标"（哪条任务 + 哪个课次），
      并且要在**多个入口**之间行为一致：
        * 带课次发布与不带课次发布（历史 D01 语义）共用同一个键空间；
        * 同一键用于另一条草稿时必须被拒，而不是悄悄成功；
        * 在途重试（第一个请求还没提交）必须能等到结果，而不是报冲突。
      审计行只记 record_id（任务），分不清课次；修订行在不带课次时根本不存在。
      两处都推不出完整的三元组，所以需要一处权威登记。

    UNIQUE(operation_id) 是物理防线：一个幂等键只能绑定一个目标。并发下
    "先查再插"会漏，唯一约束才不会。

    target_lesson_id 用空串表示"无课次发布"，避免 NULL 在唯一约束里的
    语义陷阱（NULL 与 NULL 不相等，会导致同一键出现多行）。
    """
    __tablename__ = "publish_operations"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    operation_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    task_id: Mapped[str] = mapped_column(String(64), nullable=False)
    target_lesson_id: Mapped[str] = mapped_column(String(64), nullable=False,
                                                  server_default=text("''"))
    class_id: Mapped[str] = mapped_column(String(64), nullable=False)
    #: 冻结取值：'published'。为将来扩展（撤销/失败态）保留字段。
    status: Mapped[str] = mapped_column(String(32), nullable=False,
                                        server_default=text("'published'"))
    #: 幂等主体与发布主体：回执按发布人呈现。
    published_by: Mapped[str] = mapped_column(String(64), nullable=False,
                                              server_default=text("''"))
    #: 历史发布留下的脱敏发布者哈希（12 位）。
    #:
    #: 为什么单独存：审计表当初只保留了哈希，无法反推出用户 id。若是回填行，
    #: 回执必须**原样**呈现当初那个哈希，而不是用空 id 算出一个假的；若是运行
    #: 期写入的行，则该列留空，回执用 published_by 现算。
    published_by_hash: Mapped[str] = mapped_column(String(32), nullable=False,
                                                   server_default=text("''"))
    #: 历史键的处理状态：'published'（正常） / 'pending_review'（证据歧义）。
    #:
    #: 歧义键**必须**有一行 pending_review：只把不绑定当作"从没用过"，会让同一
    #: 键再发布一次，实际产生第三次成功写入（独立验收实测）。显式登记之后，运行
    #: 时见到它就直接拒绝，把决定权交回给人。
    resolution: Mapped[str] = mapped_column(String(32), nullable=False,
                                            server_default=text("'published'"))
    task_version_id: Mapped[str] = mapped_column(String(64), nullable=False,
                                                 server_default=text("''"))
    created_at: Mapped[str] = mapped_column(String(32), nullable=False)
    __table_args__ = (
        Index("ix_pub_op_task", "task_id"),
    )


class LessonTaskVersionRow(Base):
    """课次任务的一次正式修订（只追加；内容冻结在 task_version_id 指向的行）。"""
    __tablename__ = "lesson_task_versions"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    revision_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    lesson_id: Mapped[str] = mapped_column(String(64), nullable=False)
    class_id: Mapped[str] = mapped_column(String(64), nullable=False)
    #: 该课次内的修订号，从 1 开始。UNIQUE(lesson_id, revision_no) 是并发防线。
    revision_no: Mapped[int] = mapped_column(Integer, nullable=False)
    task_version_id: Mapped[str] = mapped_column(String(64), unique=True,
                                                 nullable=False)
    published_task_id: Mapped[str] = mapped_column(String(64), nullable=False)
    #: 该修订来自哪条教师任务行（published_tasks.task_id），仅用于排障与回溯。
    #: 刻意不叫 family：同一课次的多个修订通常来自**不同**的教师任务行
    #: （每次改版都是一次新的发布，从不原地改写）。
    source_task_id: Mapped[str] = mapped_column(String(64), nullable=False)
    #: 造成该修订的那一次发布操作（幂等键）。
    #:
    #: 为什么要落在修订行上：发布重试必须返回**同一份**回执（含 lesson_id 与
    #: revision_no）。审计行只记 record_id=task_id，分不清"同一草稿发到 A 课次"
    #: 与"发到 B 课次"，因此回执的唯一权威来源只能是修订行本身。
    #: NULL/空串表示历史行或未携带 operation_id 的发布（不影响唯一约束）。
    operation_id: Mapped[str] = mapped_column(String(64), nullable=True)
    #: 冻结取值：'published'（当前生效）/ 'superseded'（已被更新修订取代）。
    status: Mapped[str] = mapped_column(String(32), nullable=False,
                                        server_default=text("'published'"))
    published_by: Mapped[str] = mapped_column(String(64), nullable=False,
                                              server_default=text("''"))
    published_at: Mapped[str] = mapped_column(String(32), nullable=False,
                                              server_default=text("''"))
    created_at: Mapped[str] = mapped_column(String(32), nullable=False)
    __table_args__ = (
        UniqueConstraint("lesson_id", "revision_no", name="uq_lesson_revision"),
        Index("ix_ltv_lesson", "lesson_id"),
        Index("ix_ltv_operation", "operation_id"),
        Index("ix_ltv_class", "class_id"),
        Index("ix_ltv_source_task", "source_task_id"),
    )


# ---------------------------------------------------------------------------
# WP03-A（TA-28）：持久化方案修订 + 教师决定
#
# 三张表各管一件事，刻意不合并：
#   plans              一个课次的一次「安排方案」（改法追加修订，重开新方案）
#   plan_revisions     **只追加**的修订；内容冻结在 holds_json / evidence_json
#   teacher_decisions  教师决定；**每一行都绑定到一条具体修订**
#
# WHY A DECISION MUST CARRY revision_id
#   教师批准的是「他看过的那一版」。只记 plan_id + 时间，事后无法回答
#   「这条批准到底批准了哪一版」——Agent 在教师点开页面之后又追加一版时，
#   决定就会被算到新修订上。所以 revision_id 不是冗余，是语义本身。
#
# WHY UNIQUE(plan_id, revision_no)
#   「先查 max(revision_no) 再插入」在并发下会给同一方案产出两个 v2。
#   与 lesson_task_versions 同理，唯一约束才是物理防线，服务层捕获后回查。
# ---------------------------------------------------------------------------
class PlanRow(Base):
    """一个课次的安排方案（稳定身份；修订在其中演进）。"""
    __tablename__ = "plans"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    plan_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    lesson_id: Mapped[str] = mapped_column(String(64), nullable=False)
    class_id: Mapped[str] = mapped_column(String(64), nullable=False)
    title: Mapped[str] = mapped_column(String(200), nullable=False,
                                       server_default=text("''"))
    #: 冻结取值：draft / approved / rejected / cancelled / published。
    #: 只有 approved（核心域批准落地）与 published（业务域也读回）代表已有正式动作。
    status: Mapped[str] = mapped_column(String(32), nullable=False,
                                        server_default=text("'draft'"))
    #: 当前最新修订号；0 表示还没有任何修订。
    current_revision_no: Mapped[int] = mapped_column(Integer, nullable=False,
                                                    server_default=text('0'))
    #: 被批准的那一版；0 表示从未批准。旧审批不会把这里改成新修订号。
    approved_revision_no: Mapped[int] = mapped_column(Integer, nullable=False,
                                                     server_default=text('0'))
    created_by: Mapped[str] = mapped_column(String(64), nullable=False,
                                            server_default=text("''"))
    created_at: Mapped[str] = mapped_column(String(32), nullable=False)
    __table_args__ = (
        Index("ix_plan_lesson", "lesson_id"),
        Index("ix_plan_class", "class_id"),
    )

# ---------------------------------------------------------------------------
# WP03-B（TA-29）：跨域操作回执
#
# 为什么必须有一张"过程表"
#   core 与 business 是两个独立的库，**没有共享事务**。一次"批准并发布"由
#   两个不可原子化的写入组成：
#       1) business：按修订里的资源占用建预约（pending）
#       2) core：把修订挂在课次的正式版本上 / 对外可见
#   任何时刻崩溃，都可能停在"只写了一边"。此时唯一能回答"到底做到哪一步"的
#   只有一条持久化的过程记录——内存里的状态、日志里的行、调用方的重试都不行。
#
# 状态语义（冻结）
#   pending  已登记，尚未完成任何外部写入
#   partial  至少一个域已写入，另一个未确认（对账从这里继续）
#   committed 两个域都已读回确认
#   failed   明确失败且可安全重试（两个域都没有留下正式记录）
#
# UNIQUE(operation_id) 是幂等底座：同一 approve 决定重试多少次，都只对应
# 一条回执与（最多）一组业务写入。
# ---------------------------------------------------------------------------
class PlanPublishReceiptRow(Base):
    """一次"批准即发布"的跨域回执。每行对应一个 operation_id。"""
    __tablename__ = "plan_publish_receipts"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    operation_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    plan_id: Mapped[str] = mapped_column(String(64), nullable=False)
    revision_no: Mapped[int] = mapped_column(Integer, nullable=False)
    revision_id: Mapped[str] = mapped_column(String(64), nullable=False)
    decision_id: Mapped[str] = mapped_column(String(64), nullable=False,
                                             server_default=text("''"))
    class_id: Mapped[str] = mapped_column(String(64), nullable=False)
    #: 冻结取值：pending / partial / committed / failed。
    status: Mapped[str] = mapped_column(String(32), nullable=False,
                                        server_default=text("'pending'"))
    #: business 域读回结果的镜像（字符串，不是跨库外键）。
    booking_ids_json: Mapped[str] = mapped_column(Text, nullable=False,
                                                  server_default=text("'[]'"))
    #: core 域读回结果的镜像：该修订登记成的课次版本。
    published_task_version_id: Mapped[str] = mapped_column(
        String(64), nullable=False, server_default=text("''"))
    #: 最近一次失败的可读原因（供对账与教师重试判断）。
    last_error: Mapped[str] = mapped_column(String(500), nullable=False,
                                            server_default=text("''"))
    #: 已经完成的步骤名，JSON 数组。用它做**下一步**判定，而不是靠状态猜。
    steps_json: Mapped[str] = mapped_column(Text, nullable=False,
                                            server_default=text("'[]'"))
    created_at: Mapped[str] = mapped_column(String(32), nullable=False)
    updated_at: Mapped[str] = mapped_column(String(32), nullable=False)
    __table_args__ = (
        Index("ix_receipt_plan", "plan_id"),
        Index("ix_receipt_status", "status"),
    )



class PlanRevisionRow(Base):
    """方案的一条修订（只追加；批准后内容不再改写）。"""
    __tablename__ = "plan_revisions"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    revision_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    plan_id: Mapped[str] = mapped_column(String(64), nullable=False)
    lesson_id: Mapped[str] = mapped_column(String(64), nullable=False)
    class_id: Mapped[str] = mapped_column(String(64), nullable=False)
    revision_no: Mapped[int] = mapped_column(Integer, nullable=False)
    #: 该修订对应的课次任务版本；空串表示「只做资源安排，不改任务内容」。
    task_version_id: Mapped[str] = mapped_column(String(64), nullable=False,
                                                 server_default=text("''"))
    summary: Mapped[str] = mapped_column(String(500), nullable=False,
                                         server_default=text("''"))
    #: 资源占用 [(resource_id, date, start, end)]，JSON 文本。
    holds_json: Mapped[str] = mapped_column(Text, nullable=False,
                                           server_default=text("'[]'"))
    #: 该修订依据的事实（冲突/维修/可用性），便于教师与验收方复核。
    evidence_json: Mapped[str] = mapped_column(Text, nullable=False,
                                              server_default=text("'[]'"))
    #: 冻结取值：defined / approved / rejected / cancelled / superseded。
    status: Mapped[str] = mapped_column(String(32), nullable=False,
                                        server_default=text("'defined'"))
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False,
                                              server_default=text("''"))
    created_by: Mapped[str] = mapped_column(String(64), nullable=False,
                                            server_default=text("''"))
    created_at: Mapped[str] = mapped_column(String(32), nullable=False)
    #: 绑定内容在批准时的指纹（TA-30）。
    #:
    #: 为什么需要单独一列：方案允许绑定**草稿**（先审阅、后发布），而草稿是可变
    #: 对象。批准之后草稿被改写，"教师批准的那一版"就漂移了。发布前重算此列
    #: 对应的内容指纹并比对，不一致即要求重新审批——否则批准的是 A，发布的是 B。
    #: 空串表示该修订没有绑定任务内容（纯资源安排），不做比对。
    bound_content_hash: Mapped[str] = mapped_column(String(64), nullable=False,
                                                    server_default=text("''"))
    __table_args__ = (
        UniqueConstraint("plan_id", "revision_no", name="uq_plan_revision"),
        Index("ix_prevision_plan", "plan_id"),
        Index("ix_prevision_lesson", "lesson_id"),
    )


class TeacherDecisionRow(Base):
    """教师对**某一条修订**的决定（preview / approve / reject / cancel）。"""
    __tablename__ = "teacher_decisions"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    decision_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    plan_id: Mapped[str] = mapped_column(String(64), nullable=False)
    #: 语义核心：决定永远指向一条具体修订，绝不指向「方案当前版本」。
    revision_no: Mapped[int] = mapped_column(Integer, nullable=False)
    revision_id: Mapped[str] = mapped_column(String(64), nullable=False)
    decision: Mapped[str] = mapped_column(String(32), nullable=False)
    #: 冻结取值：recorded / committed。只有 approve 会写成 committed。
    status: Mapped[str] = mapped_column(String(32), nullable=False,
                                        server_default=text("'recorded'"))
    note: Mapped[str] = mapped_column(String(500), nullable=False,
                                      server_default=text("''"))
    #: 该决定是否真的产生了正式动作（预约 / 公开任务）。
    #: 预审、拒绝、取消恒为 0 —— 验收直接查这一列。
    committed: Mapped[int] = mapped_column(Integer, nullable=False,
                                           server_default=text('0'))
    committed_task_version_id: Mapped[str] = mapped_column(
        String(64), nullable=False, server_default=text("''"))
    decided_by: Mapped[str] = mapped_column(String(64), nullable=False,
                                            server_default=text("''"))
    decided_at: Mapped[str] = mapped_column(String(32), nullable=False)
    operation_id: Mapped[str] = mapped_column(String(64), nullable=True)
    __table_args__ = (
        Index("ix_decision_plan", "plan_id"),
        Index("ix_decision_revision", "revision_id"),
        Index("ix_decision_operation", "operation_id"),
    )

