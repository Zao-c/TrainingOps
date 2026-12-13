# -*- coding: utf-8 -*-
"""V2-D01-A：教师任务发布业务逻辑（创建草稿 / 发布 / 列表 / 完成情况）。

职责边界
--------
本模块是教师侧**唯一**的写入口，所有写操作都在一个真实 DB 事务里完成：

    create_task()   -> 写一条 published_tasks 行（status='draft'）+ 一条审计行
    publish_task()  -> 把 draft 行原地升级为 published + 一条审计行

读接口（list_tasks / completions）只做 SELECT，绝不写。

为什么草稿也落在 published_tasks 表里
------------------------------------
数据模型（Lead 维护）已经给 published_tasks 加了 status/task_id/title/... 等
生命周期列，注释里明确写了「教师创建任务后可能先落一行 status='draft' 再发布」。
配套地，repository.get_lesson_task 增加了「第零段草稿隔离」：status 不为
published 的行对学生一律等价于不存在（404）。所以草稿与已发布可以共用一张表，
既不需要第二张表，也不会让学生提前看到未发布内容。

草稿的 task_version_id 用 **占位值** TV-DRAFT-<task_id>：
该列在模型上是 UNIQUE NOT NULL，草稿必须有一个值才能落库；但它绝不参与任何
对外可见路径（草稿已被 status 过滤掉），发布时才替换成正式 TV-<...>。

状态机
------
    draft --publish--> published --archive--> archived
    重复 publish 已发布的行 -> 409 FAIL_VERSION_CONFLICT（不是幂等重放）

幂等（operation_id）
-------------------
写操作接受可选 operation_id。同一 operation_id 重复提交返回**既有结果**，
不再第二次 INSERT，也不写第二条审计行。实现方式与 repository.commit_difficulty
一致：先按 operation_id 查审计行（audit_records.record_id 指向本次写入的业务
主键），命中即回查业务行返回 created=False；并发下再由唯一约束兜底。

审计
----
创建与发布各写一条 audit_records，action 为
    TEACHER_CREATE_TASK / TEACHER_PUBLISH_TASK
actor_hash 由 TrustedContext.user_hash() 脱敏，绝不落明文 user_id。

身份
----
身份**只**来自 TrustedContext（服务端由 X-Session-Token 解析注入）。
本模块从不接收 user_id / role / tenant_id / class_scope_ids。
"""
from __future__ import annotations
from src.shared.timeutil import now_iso_utc
from src.shared.ids import new_business_id
from src.shared.hashing import user_hash

import json
import uuid
from datetime import datetime, timezone
from hashlib import sha256
from typing import Any, Dict, List, Optional

from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from src.contracts import (
    ContractError, CreateTaskInput, FailCode, PublishTaskOutput,
    TaskCompletionOutput, TaskCompletionRow, TaskStep, TaskView, TrustedContext,
)
from src.contracts.class_ids import canonical, expand
from src.teaching import materials
from src.persistence.models import (
    AuditRecordRow, EnrollmentRow, LessonRow, LessonTaskVersionRow,
    PublishOperationRow, PublishedTaskRow, TaskClaimRow, TrainingProgressEventRow,
)

#: PUBLISH-STATE.md 第七节：publish_operations.resolution 的**全部**合法取值。
#: 任何不在此列的取值都必须被拒绝 —— 见 publish_task 的绑定校验分支。
RESOLUTION_PUBLISHED = "published"
RESOLUTION_PENDING = "pending_review"
RESOLUTIONS = (RESOLUTION_PUBLISHED, RESOLUTION_PENDING)

#: WP01-A：课次修订的生命周期常量（与 src/teaching/lesson.py 同源同名）。
REVISION_PUBLISHED = "published"
REVISION_SUPERSEDED = "superseded"

#: WP01-A：登记课次修订的审计动作名（冻结）。
ACTION_PUBLISH_REVISION = "TEACHER_PUBLISH_LESSON_REVISION"

#: 任务状态（冻结字符串，验收按此断言）。
STATUS_DRAFT = "draft"
STATUS_PUBLISHED = "published"
STATUS_ARCHIVED = "archived"

#: 审计动作名（冻结）。
ACTION_CREATE = "TEACHER_CREATE_TASK"
ACTION_PUBLISH = "TEACHER_PUBLISH_TASK"

#: 学生完成情况里「完成一步」的事件名（与 tasks.claim/progress 保持一致）。
STEP_DONE_EVENT = "step_done"


# W1: 时间格式逐字节不变，实现收归 src.shared.timeutil（保留本地别名）
def _now() -> str:
    return now_iso_utc()


#: 仅测试用：在 publish_task 取锁之前调用。生产环境恒为 no-op。
def _TEST_BEFORE_LOCK() -> None:  # pragma: no cover - overridden by tests
    return None


def _begin_write_transaction(session: Session) -> None:
    """让 SQLite 事务在**第一条读语句之前**就拿到写锁（PG 上是 no-op）。

    为什么必须这样：
      PostgreSQL 有行锁（FOR UPDATE），两个并发发布者会在取锁处排队，排队后
      读到的是已提交的 max(version)，不会重号。SQLite 没有行锁，且默认是
      deferred 事务 —— 第一条**写**语句才升级为写事务。于是：
        * 两个连接都先读到 max(version)=1，随后各写 2  -> 版次重号；
        * 同一操作的第二个请求读到 draft，再写时撞车 -> 被误判成"已发布冲突"。

    BEGIN IMMEDIATE 把取锁提前到事务起点：第二个连接在**第一次读之前**就排队，
    之后的 max()+1、回执复查与条件 UPDATE 全在同一个串行化边界内。
    这与 PG 的 FOR UPDATE 语义等价，且不改变 PG 的加锁顺序。

    只在 SQLite 上生效。两条实测约束（都不是猜的）：
      1) 必须显式发 BEGIN IMMEDIATE。pysqlite 的隐式 BEGIN 是 DEFERRED，
         而 SQLAlchemy 在第一条语句前会替我们发它 —— 那正是问题所在。
      2) 因此连接必须处于 AUTOCOMMIT 隔离级别（见 _BEGIN_HOOK_ATTR），
         否则 SQLAlchemy 自己的 BEGIN 先落地，我们这条会被忽略，两个连接
         照旧同时读到 max=1。实测：不设 AUTOCOMMIT 时第二个连接 0.0s 就
         拿到"锁"，设了之后才等满 2.6s。
    """
    bind = session.get_bind()
    if bind.dialect.name != "sqlite":
        return
    conn = session.connection()
    # TA-35：同一个连接可能被调用两次（外层持锁事务 + 内部发布），
    # 重复的 BEGIN IMMEDIATE 会抛 "cannot start a transaction within a
    # transaction"。这里用驱动层实际状态判断：已经有事务就不再开。
    try:
        if conn.connection.dbapi_connection.in_transaction:
            return
    except Exception:  # pragma: no cover - 驱动不暴露该属性时按原语义继续
        pass
    # 注意：这里**不能**用 in_transaction() 做守卫。实测在 AUTOCOMMIT 隔离级别
    # 下它一进来就是 True（SQLAlchemy 已经为会话开了逻辑事务），条件成立会让
    # 我们直接 return —— 于是 BEGIN IMMEDIATE 从未真正发出，两个连接照旧同时
    # 读到 max=1。必须无条件发出 BEGIN IMMEDIATE。
    #
    # busy timeout：第二个连接必须**等待**而不是立刻失败。sqlite3 默认
    # timeout=5s，但 SQLAlchemy 的 QueuePool 连接沿用驱动默认值，实测在这个
    # 场景下直接抛 "database is locked"。显式设一个足够长的等待窗口，语义才与
    # PG 的行锁排队一致（排队，不是失败）。
    try:
        conn.exec_driver_sql("PRAGMA busy_timeout = 15000")
    except Exception:  # pragma: no cover - 极老的 sqlite 没有该 pragma
        pass
    conn.exec_driver_sql("BEGIN IMMEDIATE")


# W1: 12 位十六进制契约不变（保留本地别名）
def _new_id(prefix: str) -> str:
    return new_business_id(prefix)


def _user_hash(user_id: str) -> str:
    """脉敏用户标识：sha256 前 12 位。

    W1: 实现收归 src.shared.hashing（保留本地别名，供本模块内部调用）。
    """
    return user_hash(user_id)


def _draft_task_version_id(task_id: str) -> str:
    """草稿占位 task_version_id：唯一、可辨识，且绝不冒充正式版本。"""
    return "TV-DRAFT-" + task_id


def _draft_published_task_id(task_id: str) -> str:
    return "PT-DRAFT-" + task_id


def _require_teacher_scope(ctx: TrustedContext, class_id: str) -> str:
    """教师身份 + 班级作用域校验；返回规范化后的班级 ID。

    顺序是刻意的：
      1. 先判角色（不是教师 -> 403，因为「你不是教师」与「这个班不存在」无关）；
      2. 再判班级是否在**服务端注入**的 class_scope_ids 内（跨班 -> 403）。
    两条都是 FAIL_AUTHZ(403)：越权不是「找不到」，绝不能用 404 掩盖。
    """
    if not ctx.is_teacher():
        raise ContractError(FailCode.FAIL_AUTHZ,
                            "only a teacher/admin may publish teaching tasks")
    if not ctx.has_class(class_id):
        raise ContractError(FailCode.FAIL_AUTHZ,
                            "class_id is not in the teacher's class_scope_ids")
    return canonical(str(class_id))


def _task_steps(row: PublishedTaskRow) -> List[TaskStep]:
    """解析步骤定义；坏数据返回空列表而不是 500。"""
    try:
        raw = json.loads(row.steps_json or "[]")
    except (TypeError, ValueError):
        return []
    out: List[TaskStep] = []
    for item in raw if isinstance(raw, list) else []:
        if isinstance(item, dict):
            try:
                out.append(TaskStep(**item))
            except Exception:
                continue
    return out


def _audit_for_operation(session: Session, operation_id: str,
                         action: str) -> Optional[AuditRecordRow]:
    """按 (operation_id, action) 找本次写操作留下的审计行。"""
    if not operation_id:
        return None
    return session.execute(select(AuditRecordRow).where(
        AuditRecordRow.operation_id == operation_id,
        AuditRecordRow.action == action)).scalars().first()


def _publisher_hash(rev, bound) -> str:
    """回执里的脱敏发布者标识。

    优先级：
      1. 修订行的 published_by（运行时写入的行，有真实用户 id）；
      2. 绑定行的 published_by_hash（历史回填行，只有当初那个哈希）；
      3. 绑定行的 published_by（回填可能从修订里找到真实 id）；
      4. 空串 —— 明确表示"当时没有记录"，绝不用空 id 算一个假哈希。
    """
    if rev is not None and getattr(rev, "published_by", ""):
        return _user_hash(rev.published_by)
    hist = getattr(bound, "published_by_hash", "") or ""
    if hist:
        return hist
    if getattr(bound, "published_by", ""):
        return _user_hash(bound.published_by)
    return ""


def _publish_receipt_for(session: Session, task_id: str, operation_id: str,
                         lesson_id: str,
                         task_version_id: str = "") -> Optional[LessonTaskVersionRow]:
    """按发布**目标**找回那一次发布产生的修订行。

    为什么不再要求"修订上的 operation_id 等于本次请求"：
      TA-01 写修订时还没有 operation_id 列，历史修订的该字段是空的。用等值
      匹配去找，必然找不到，回执随即退回"无课次"，lesson_id/revision_no 全丢。
      而"这次发布到底进了哪个课次"这件事，绑定行已经记着（回填时按
      task_version_id 认定，见 f7b28c9e4a65）。所以判定目标是 binding 的职责，
      本函数只负责按那个目标把修订行取回来。

    用 task_version_id 而不是任意 source_task_id 匹配：adopt_legacy_task 会给
    同一 source_task 再建一条修订（可能进另一个课次），那不是原发布目标。
    """
    stmt = select(LessonTaskVersionRow).where(
        LessonTaskVersionRow.source_task_id == task_id,
        LessonTaskVersionRow.lesson_id == lesson_id)
    if task_version_id:
        stmt = stmt.where(LessonTaskVersionRow.task_version_id == task_version_id)
    rows = session.execute(stmt).scalars().all()
    if not rows:
        return None
    # ---- 多条时优先**仍然生效**的修订（PUBLISH-STATE.md 第七节 U5）----
    # 适用范围要说清楚：当前唯一调用点总会传 task_version_id（值取自绑定行），
    # 而 task_version_id 在修订表上是 UNIQUE，因此 rows 实际最多一条，这段
    # 排序**通常不会生效**。保留它有两个理由：① 不传 task_version_id 的调用方
    # （将来的读侧）需要确定的选择规则；② 万一历史数据里出现同版本多修订，
    # 优先取生效的那条比取最小号更安全。
    #
    # 若一条都不在 published（例如被人工改动），返回最早的作为**可解释**的
    # 兜底；调用方无法从回执字段判断这一点，因此这里不假装它是当前版本。
    live = [r for r in rows if (r.status or "") == REVISION_PUBLISHED]
    pool = live or rows
    pool = sorted(pool, key=lambda r: (int(r.revision_no or 0), r.id or 0))
    return pool[0]


class _OwnedSession(Session):
    """在关闭时**归还**外部连接的会话。

    为什么需要它：
      `Session(bind=connection)` 不会在 close() 时关闭那个 Connection —— 它假定
      连接是调用方的、由调用方管理。发布专用会话正是自己从池里取了一个连接，
      所以必须自己还。

    不还的后果（独立验收实测）：故障注入后数据库已回滚，但池中 1 条连接仍处于
    借出状态，直到 Python 回收对象才释放。池吃紧时会表现为随机的
    "queue pool limit reached" 等待。因此 close 必须覆盖 —— **失败路径不归还**
    比成功路径不归还更容易被忽略。
    """

    _owned = False

    def close(self):  # type: ignore[override]
        try:
            super().close()
        finally:
            if self._owned:
                self._owned = False
                conn = self.get_bind()
                try:
                    conn.close()
                except Exception:
                    pass


class PublishService:
    """教师发布任务的唯一写入口。一个实例 = 一个 sessionmaker。"""

    def __init__(self, session_factory: sessionmaker):
        self.Session = session_factory

    def _publish_session(self):
        """发布专用会话：SQLite 上以 AUTOCOMMIT 隔离级别打开连接。

        为什么要单独开，而不是改全局 make_engine：
          把整个应用的 SQLite 连接改成 AUTOCOMMIT 会改变**所有**模块的事务
          语义（既有 2000+ 项测试都建立在默认隔离级别上）。发布路径需要的是
          一个更窄的保证：事务开始时就要拿到写锁，好让 max(version)+1 与
          回执复查落在同一个串行化边界里。因此只在发布这一个入口上开。

        PG 上不需要也不应该这么做：行锁（FOR UPDATE）已经提供了更强的语义，
        所以这里原样返回普通会话。
        """
        bind = self.Session.kw.get("bind")
        if bind is None or bind.dialect.name != "sqlite":
            return self.Session()
        # SQLite：以 AUTOCOMMIT 隔离级别取连接，由 BEGIN IMMEDIATE 自己开事务。
        #
        # 连接由本方法**拥有**，必须在会话结束时显式关闭归还。
        # 只给 Session 一个 Connection，Session 关闭时不会替你 close 它 ——
        # 追加 after_transaction_end/close 还不够可靠，因此用 _OwnedSession
        # 在 __exit__ / close 里 close 连接：正常路径与异常路径都归还。
        # 独立验收实测：故障注入后池里仍有 1 条借出连接，直到 GC 才释放。
        conn = bind.connect().execution_options(isolation_level="AUTOCOMMIT")
        session = _OwnedSession(bind=conn, autoflush=False, expire_on_commit=False)
        session._owned = True
        return session

    # ------------------------------------------------------------------
    # 创建草稿
    # ------------------------------------------------------------------
    def create_task(self, ctx: TrustedContext, payload: CreateTaskInput, *,
                    operation_id: str = "") -> Dict[str, Any]:
        """创建教学任务草稿。返回 TaskView 等价 dict（含 created 标志）。

        created=True -> HTTP 201；created=False -> HTTP 200（幂等重放）。
        """
        class_id = _require_teacher_scope(ctx, payload.class_id)
        op = str(operation_id or "").strip()

        with self.Session() as s:
            # ---- 幂等重放：同一 operation_id 直接返回既有结果 ----
            if op:
                prior = _audit_for_operation(s, op, ACTION_CREATE)
                if prior is not None:
                    row = s.execute(select(PublishedTaskRow).where(
                        PublishedTaskRow.task_id == prior.record_id)).scalars().first()
                    if row is not None:
                        return {**self._task_view(row), "created": False}

            task_id = _new_id("T-")
            now = _now()
            steps = [{"step_no": i + 1, "title": st.title, "detail": st.detail}
                     for i, st in enumerate(payload.steps or [])]
            row = PublishedTaskRow(
                task_id=task_id,
                # 草稿占位标识；发布时替换成正式值。
                task_version_id=_draft_task_version_id(task_id),
                published_task_id=_draft_published_task_id(task_id),
                class_id=class_id,
                title=payload.title,
                goal=payload.goal,
                course_code=payload.course_code or "",
                requirements=payload.requirements or "",
                deadline=payload.deadline or "",
                steps_json=json.dumps(steps, ensure_ascii=False),
                material_refs_json=json.dumps(list(payload.material_refs or []),
                                               ensure_ascii=False),
                version=0,               # 草稿尚未发布，没有版本号
                status=STATUS_DRAFT,
                created_by=ctx.user_id,
                tenant_id=ctx.tenant_id,
                created_at=now,
                published_at=None,
            )
            audit = AuditRecordRow(
                record_id=task_id,
                operation_id=op or _new_id("OP-TASK-CREATE-"),
                actor_hash=ctx.user_hash(),
                action=ACTION_CREATE,
                trace_id=ctx.trace_id,
                created_at=now,
            )
            try:
                s.add(row)
                s.add(audit)
                s.commit()
            except IntegrityError:
                # 并发下同一 operation_id 撞唯一键：回查既有结果，绝不二次写入。
                s.rollback()
                prior = _audit_for_operation(s, op, ACTION_CREATE) if op else None
                if prior is None:
                    raise ContractError(FailCode.FAIL_DB,
                                        "create_task unique conflict but no prior audit row")
                existing = s.execute(select(PublishedTaskRow).where(
                    PublishedTaskRow.task_id == prior.record_id)).scalars().first()
                if existing is None:
                    raise ContractError(FailCode.FAIL_DB,
                                        "create_task unique conflict but no task row")
                return {**self._task_view(existing), "created": False}
            except ContractError:
                # 同上：契约错误不得被兜底包装成 FAIL_DB，否则错误码语义丢失。
                s.rollback()
                raise
            except Exception as exc:
                s.rollback()
                raise ContractError(FailCode.FAIL_DB,
                                    "create_task failed and rolled back: " + str(exc))

            return {**self._task_view(row), "created": True}

    # ------------------------------------------------------------------
    # 发布
    # ------------------------------------------------------------------
    def publish_task(self, ctx: TrustedContext, task_id: str, *,
                     operation_id: str = "", lesson_id: str = "",
                     session=None) -> Dict[str, Any]:
        """把草稿发布为已发布任务；可选地同时登记为该课次的下一修订。

        关键业务不变量
        --------------
        * 只有本班教师能发布（403）；
        * 不存在的 task_id -> 404；
        * 已经发布过的任务再次发布 -> 409 FAIL_VERSION_CONFLICT
          （这与「同一 operation_id 的幂等重放」是两件事：前者是不同的发布
          动作，后者是同一次动作的重复提交）；
        * 发布后的行必须能被既有 repository.get_lesson_task 的三段式读到：
          class_id 用 canonical() 落库，version 取本班当前最大值 + 1，
          因此新任务会立刻成为本班学生在默认路径下看到的最新课次。

        WP01-A：课次（lesson_id）
        -------------------------
        传入 lesson_id 时，"发布内容" 与 "登记课次修订" 在**同一个事务**里完成：
        要么两者都成立，要么都回滚。分两次提交会产生"内容已发布但没有修订"
        或"有 v2 修订但内容行还是草稿"的半成功状态，而这两种状态都无法从
        外部判定该课次究竟发了什么。

        修订号由 max(revision_no)+1 推导，UNIQUE(lesson_id, revision_no) 兜底；
        旧修订在同一事务里被置为 superseded（只改生命周期，不改内容与编号）。
        """
        op = str(operation_id or "").strip()

        # 会话归属：外部会话时，提交/回滚由调用方决定。
        def _commit(sess):
            if session is None:
                sess.commit()
            else:
                sess.flush()

        def _rollback(sess):
            if session is None:
                sess.rollback()

        # TA-34：允许调用方把**已经持有方案行锁**的事务传进来（跨域协调层）。
        # 为什么必须复用同一个会话而不是另起一个：
        #   里程碑要求"生效批准检查、正式版本写入、状态更新"在同一事务内完成。
        #   若这里自己开事务，锁在调用方那边早已释放，取消仍能插进来——那正是
        #   TA-33 验收复现的窗口。传会话进来后，锁与写入天然同生共死。
        # 事务归属仍在调用方：本方法只 add/flush，**不 commit**。
        self._external_session = session

        class _NoClose:
            """不接管生命周期的会话包装：with 退出时只 flush，不 close。

            外部会话属于调用方（跨域协调层的持锁事务）。用 `with session` 直接
            包它，块一结束就关闭会话，调用方的 commit 便落在已关闭的事务上——
            写入看似成功、实际被丢弃（实测：返回了版本号，库里任务仍是 draft）。
            """

            def __init__(self, sess):
                self._sess = sess

            def __enter__(self):
                return self._sess

            def __exit__(self, exc_type, exc, tb):
                if exc_type is None:
                    self._sess.flush()
                return False

        _ctx = (_NoClose(session) if session is not None else self._publish_session())
        with _ctx as s:
            # ---- SQLite：把事务**立刻**升级为写事务 ----
            # PG 靠行锁（FOR UPDATE）串行化；SQLite 没有行锁，而且默认是
            # deferred 事务：直到第一条写语句才拿写锁。于是两个连接都能先读到
            # max(version)=1，再各自写 2 —— 同班版次重号；同一操作的第二个请求
            # 也会在读到旧状态后撞上后面的写入，被误判成"已发布冲突"。
            #
            # BEGIN IMMEDIATE 在事务开头就取 RESERVED 锁：第二个连接在第一次
            # 读之前就排队，随后的 max()+1 与回执复查都在同一串行化边界内。
            # 这正是独立验收要求的"让 SQLite 的版次分配与回执复查在实际串行化
            # 的事务边界内运行"，且不改变 PG 已通过的加锁顺序。
            _begin_write_transaction(s)

            # ---- 存在性（404）先于权限（403）----
            # 先按主键取一次只读行拿到 class_id，才能判断调用者是否有权。
            probe = s.execute(select(PublishedTaskRow).where(
                PublishedTaskRow.task_id == task_id)).scalars().first()
            if probe is None:
                raise ContractError(FailCode.FAIL_NOT_FOUND,
                                    "unknown task_id: " + str(task_id))
            # 权限：跨班一律 403，绝不退化成 404。
            class_id = _require_teacher_scope(ctx, probe.class_id)
            if probe.tenant_id and probe.tenant_id != ctx.tenant_id:
                raise ContractError(FailCode.FAIL_AUTHZ, "task belongs to another tenant")

            # ---- 幂等键绑定校验（在校验之后、加锁之前）----
            # 这里只做"这个键是不是绑给了**别的**目标"的判定，命中即明确冲突。
            # 真正的回执查询放在**加锁之后**（见下），否则在途重试会误判：
            # 第一个请求尚未提交时，回执还不存在，旧实现会让第二个请求继续
            # 往下走，最后以"版本冲突"收场 —— 而它其实只是同一次操作的重试。
            if op:
                bound = s.execute(select(PublishOperationRow).where(
                    PublishOperationRow.operation_id == op)).scalars().first()
                if bound is not None:
                    # ---- 只认**已定义**的 resolution，其余一律拒绝 ----
                    # 旧写法是 `if resolution == "pending_review": 拒绝`，等价于
                    # "只要不是 pending 就放行"。于是任何未知值（迁移写错、手工
                    # 改动、将来新增状态）都会被当成正常。这是 PUBLISH-STATE.md
                    # 第七节的 U3：未知状态默认放行。
                    #
                    # 改为白名单：只允许 PUBLISHED 继续；PENDING 与任何其它值都
                    # 明确拒绝。新增状态时必须同时改这里 —— 这是刻意的摩擦。
                    _res = (getattr(bound, "resolution", "") or "").strip()
                    if _res == RESOLUTION_PENDING:
                        raise ContractError(
                            FailCode.FAIL_VERSION_CONFLICT,
                            "this operation_id was used more than once before a "
                            "historical upgrade; its original target cannot be "
                            "determined, so it cannot be reused. Use a new "
                            "operation_id.",
                            detail={"operation_id": op,
                                    "resolution": RESOLUTION_PENDING})
                    if _res != RESOLUTION_PUBLISHED:
                        # 未知状态：绝不假定正常。历史上出过"迁移写错/手工改动
                        # 导致 state 变成任意字符串"的情形，旧逻辑会直接放行。
                        raise ContractError(
                            FailCode.FAIL_VERSION_CONFLICT,
                            "this operation_id carries an unrecognised resolution "
                            "state and cannot be reused; inspect publish_operations "
                            "for this key.",
                            detail={"operation_id": op, "resolution": _res or "(empty)"})
                    same_target = (bound.task_id == task_id
                                   and (bound.target_lesson_id or "") == (lesson_id or ""))
                    if not same_target:
                        # 冲突响应只给**请求者有权查看**的信息。
                        # bound_task_id / bound_lesson_id 属于旧绑定的目标，可能
                        # 在另一个班；把原始 ID 回显给一个只能看到本班的人，等于
                        # 用一个错误响应泄漏了别人的业务标识。因此默认只回通用
                        # 语义 + 调用方自己的请求参数；只有旧绑定确实在调用方
                        # 作用域内时才附加详细信息。
                        detail = {"operation_id": op,
                                  "requested_task_id": task_id,
                                  "requested_lesson_id": lesson_id or ""}
                        if ctx.has_class(bound.class_id):
                            detail["bound_task_id"] = bound.task_id
                            detail["bound_lesson_id"] = bound.target_lesson_id
                        raise ContractError(
                            FailCode.FAIL_VERSION_CONFLICT,
                            "this operation_id is already bound to a different target; "
                            "the same key cannot publish another task or lesson",
                            detail=detail)

            # 仅测试用钩子：让并发测试能精确停在"即将加锁"这一点上。
            # 为什么需要它：加锁点之后两个事务已经串行化，再插屏障只能测串行
            # 结果；要复现/回归**死锁**必须让两个事务都还没拿到锁时对齐。
            # 生产路径下这里是 None，零开销。
            _TEST_BEFORE_LOCK()

            # ---- 唯一的加锁点：按主键顺序锁住本班全部任务行 ----
            #
            # 为什么必须是"一个加锁点 + 固定顺序"：
            #   TA-02 让每个事务先锁**自己的**草稿，再 UPDATE 整班行去申请班级
            #   级互斥。两个不同草稿并发时，A 已锁草稿A、B 已锁草稿B，随后双方
            #   都申请对方持有的行 —— PostgreSQL 判定死锁并回滚其中一个
            #   （SQLSTATE 40P01）。表现为"两份合法草稿只有一份发布成功"。
            #
            #   现在所有发布者都先做同一件事：ORDER BY id 锁住本班的全部任务行。
            #   同一资源不可能形成循环等待，第二个事务只会排队。排队期间它读到
            #   的是上一个事务已提交的 version 与 status，因此：
            #     * 版次必然不重号（max 在锁内读取）；
            #     * 同一草稿的第二个事务会看到 published，被状态机拒绝。
            #
            # 为什么不再单独 FOR UPDATE 草稿行：本班全部行已经包含它 ——
            # 草稿本身就是 published_tasks 的一行。多锁一次只会重新引入
            # "先锁单个、再锁范围"的顺序问题。
            #
            # SQLite 忽略 FOR UPDATE（其写事务本身串行），两种后端结论一致。
            s.execute(select(PublishedTaskRow.id).where(
                PublishedTaskRow.class_id.in_(expand(class_id) or [class_id])
            ).order_by(PublishedTaskRow.id).with_for_update()).scalars().all()

            # 锁内重新读取（此前那次 probe 只是为判权限，值可能已过期）。
            #
            # s.expire_all() 是必需的，否则不会真的重读：sessionmaker 配了
            # expire_on_commit=False，而刚才那次 probe 已经把该行放进 identity
            # map。SQLAlchemy 遇到同一个主键会直接返回**缓存实例**，于是拿到
            # 的仍是 draft —— 明明 FOR UPDATE 已经等到对方提交，读到的却是旧
            # 快照，在途重试因此被误判成"已发布冲突"。这个坑在 SQLite 上不可见
            # （写事务串行，根本走不到交错），只在真实 PG 并发下暴露。
            s.expire_all()
            row = s.execute(select(PublishedTaskRow).where(
                PublishedTaskRow.task_id == task_id)).scalars().first()
            if row is None:
                # 极窄的竞态：probe 之后、加锁之前该行被删。按 404 处理，
                # 不重复做一次权限判断（class_id 已在上方确定）。
                raise ContractError(FailCode.FAIL_NOT_FOUND,
                                    "unknown task_id: " + str(task_id))

            # ---- 串行化之后：再查一次回执 ----
            # 走到这里意味着本事务已经拿到班级锁。若同一操作已成功（可能是
            # 刚才那个在途事务刚刚提交），现在必然能看到它的登记行，直接返回
            # 同一份回执 —— 这才是"在途重试"应有的结果，而不是版本冲突。
            if op:
                done = s.execute(select(PublishOperationRow).where(
                    PublishOperationRow.operation_id == op)).scalars().first()
                # TA-34：外部会话（跨域协调层传入持锁事务）时，本事务自己
                # 刚 flush 进去的登记行也会被读到，于是"发布一次"被误判成
                # "幂等重放"，正式版本根本没写出来（实测：事务里查不到任何
                # 课次修订）。判据是"这不是本事务写入的行"，用 session.new /
                # identity 判断都不稳，直接看它是否属于待提交集合。
                _own_write = session is not None and done is not None and (
                    done in getattr(s, "new", ()) or
                    done in getattr(s, "identity_map", {}).values() and
                    any(done is obj for obj in getattr(s, "new", ())))
                if done is not None and not _own_write:
                    replay = self._replay_receipt(s, op, task_id, lesson_id, class_id)
                    if replay is not None:
                        return {**replay, "created": False}

            # 状态机：只有 draft 可以发布。
            status = row.status or STATUS_DRAFT
            if status == STATUS_PUBLISHED:
                raise ContractError(
                    FailCode.FAIL_VERSION_CONFLICT,
                    "task is already published; republishing would create a conflicting version",
                    detail={"task_id": task_id,
                            "task_version_id": row.task_version_id,
                            "status": status})
            if status != STATUS_DRAFT:
                raise ContractError(
                    FailCode.FAIL_VERSION_CONFLICT,
                    "only a draft task can be published (current status: " + status + ")",
                    detail={"task_id": task_id, "status": status})

            # WP01-A：课次归属校验（必须在写入前完成，否则半成功）。
            lesson = None
            if lesson_id:
                lesson = s.execute(select(LessonRow).where(
                    LessonRow.lesson_id == lesson_id)).scalars().first()
                if lesson is not None and lesson.tenant_id and lesson.tenant_id != ctx.tenant_id:
                    raise ContractError(FailCode.FAIL_AUTHZ, "lesson belongs to another tenant")
                if lesson is None:
                    raise ContractError(FailCode.FAIL_NOT_FOUND,
                                        "unknown lesson_id: " + str(lesson_id))
                if canonical(str(lesson.class_id)) != class_id:
                    raise ContractError(
                        FailCode.FAIL_AUTHZ,
                        "lesson belongs to another class; a task cannot be published "
                        "into it")

            # ---- WP01-C（TA-10）：材料受众校验 ----
            # 为什么放在写正式行**之前**：材料是本班学生随后要检索的东西，
            # 若等写完再校验，一旦被拒就得回滚整笔发布，而调用方已经拿到
            # 「发布成功」之前的中间状态（修订号、版次都算过了）。提前判定
            # 让失败点在写入之前，语义更简单。
            #
            # 判定走 resolve_material_scope()，与检索侧共用同一套授权谓词；
            # 不另写 SQL，否则「发布时允许、检索时拒绝」会再次出现 R22C8 那类
            # 多路过滤差异。
            try:
                material_refs = list(json.loads(row.material_refs_json or "[]"))
            except (TypeError, ValueError):
                material_refs = []
            material_plan = materials.check_refs(s, ctx, class_id,
                                                 probe.course_code or "",
                                                 material_refs)
            if material_plan["rejected"]:
                # fail-closed：任何一条材料对本班不可发布，整次发布拒绝。
                # 不静默丢弃，因为教师以为发布出去的材料和学生实际能看到的
                # 不一致，是比直接报错更糟的状态。
                _rollback(s)
                detail = [{"ref": r, "reason": why}
                          for r, why in material_plan["rejected"]]
                # 把**具体原因**带进消息：只报"未授权"会让调用方无法区分
                # "文档不存在"、"文档属于别的课程"、"本班没有该授权"这三种
                # 完全不同的处置方式（换文档 / 换课程 / 改授权）。
                reasons = "; ".join("%s (%s)" % (r, why)
                                    for r, why in material_plan["rejected"])
                raise ContractError(
                    FailCode.FAIL_AUTHZ,
                    "materials are not authorized for this class: " + reasons,
                    detail={"rejected_materials": detail})

            # ---- 两个**不同**的编号，刻意不合并 ----
            #
            # version（published_tasks.version）：本班"第几次发布"，全局单调。
            #   D5 三段式读路径靠"本班 scope 内取最大 version"选出学生默认看到的
            #   任务。它必须是**班级全局**单调的，否则两个不同课次可以各自出现
            #   version=1，默认路径就只能靠 id 大小猜 —— 那不是一个可判定的规则。
            #
            # revision_no（lesson_task_versions.revision_no）：该课次的"第几版"，
            #   课次内部从 1 开始。WP01 要的"同课次 v1/v2 可独立回读"说的是这个号。
            #
            # 两者曾经被我合并成一个，后果是：A 课次的 v1 与 B 课次的 v1 都等于
            # version=1，学生默认路径出现并列。分开之后，version 保持原有语义
            # 逐字节不变，lesson 内的版本由 revision_no 独立表达。
            # ---- 班级版次：在锁内取 max，因此不会重号 ----
            # 上方的 ORDER BY id ... FOR UPDATE 已经让同班发布者串行；
            # 这里的 max() 读到的是上一个事务已提交的值。
            #
            # 曾经用一条"无值变化的 UPDATE"来拿班级级互斥（TA-02），它有两个
            # 问题：① 它是第二个加锁点，与草稿行锁形成相反的加锁顺序 -> 死锁；
            # ② 它把整班行都写了一遍（虽然值不变），放大锁范围与 WAL 量。
            # 现在没有这行 —— 互斥完全由上面那一个加锁点负责。
            #
            # 为什么不在数据库上加 UNIQUE(class_id, version)：既有测试与历史数据
            # 里允许同班两行同 version（显式构造的夹具），加唯一约束会破坏
            # 向后兼容，而且**历史行无法回填**出一个不冲突的编号。
            max_v = s.execute(
                select(func.max(PublishedTaskRow.version)).where(
                    PublishedTaskRow.class_id.in_(expand(class_id) or [class_id]))
            ).scalar()
            version = int(max_v or 0) + 1

            revision_no = 0
            if lesson is not None:
                max_rev = s.execute(
                    select(func.max(LessonTaskVersionRow.revision_no)).where(
                        LessonTaskVersionRow.lesson_id == lesson.lesson_id)).scalar()
                revision_no = int(max_rev or 0) + 1

            now = _now()
            new_tv = _new_id("TV-")
            new_pt = _new_id("PT-")

            # ---- 条件 UPDATE：draft -> published 只能成功**一次** ----
            # 这是 P1 的物理防线，行锁（FOR UPDATE）只是让并发排队，
            # 真正保证"一份草稿只完成一次发布"的是下面这个 WHERE status='draft'：
            # 第二个事务即便侥幸走到这里，UPDATE 也影响 0 行，随后被明确拒绝。
            #
            # 旧实现是"读出草稿状态 -> 用 ORM 赋值 -> commit"，两个事务都能读到
            # draft，各自写入自己的 task_version_id，后写者覆盖先写者 ——
            # 先写者的修订于是指向一个已不存在的正式任务（无正文修订）。
            changed = s.execute(
                PublishedTaskRow.__table__.update()
                .where(PublishedTaskRow.task_id == task_id,
                       PublishedTaskRow.status == STATUS_DRAFT)
                .values(status=STATUS_PUBLISHED, task_version_id=new_tv,
                        published_task_id=new_pt, class_id=class_id,
                        version=version, published_at=now)
            ).rowcount
            if changed != 1:
                _rollback(s)
                raise ContractError(
                    FailCode.FAIL_VERSION_CONFLICT,
                    "task is already published; republishing would create a "
                    "conflicting version",
                    detail={"task_id": task_id})

            # 刷新 ORM 实例，让后续视图与修订写作读到刚写入的值。
            s.refresh(row)
            # ---- 作者与发布人是**两个**身份，不可互相覆盖 ----
            # created_by 记录"谁建的这条草稿"，是正式记录的一部分，发布**不得**
            # 改写它（TA-02 曾改成发布人，导致作者归属丢失）。
            # 发布人记在修订行 published_by、发布审计 actor_hash 与 publish_
            # operations.published_by 上；回执从这些地方取。
            row.tenant_id = row.tenant_id or ctx.tenant_id

            # ---- WP01-C：把通过校验的材料登记成正式行 ----
            # 在此之前，教师的 material_refs 只存在于 published_tasks 的 JSON
            # 列里，没有任何 MaterialRefRow —— 于是 search_lesson_materials
            # 对该版本返回 0 条，学生根本检索不到（实测确认）。
            #
            # 登记与发布同事务：要么材料与版本一起成立，要么都不成立。
            materials.register_refs(s, new_tv, material_refs,
                                    material_plan["allowed"])

            # ---- 幂等键绑定（与内容发布同事务）----
            # UNIQUE(operation_id) 是物理防线：同一键不可能绑定两个目标。
            # 并发下两个同键请求会在这里撞唯一约束，由外层 IntegrityError
            # 分支回查既有登记并返回同一份回执。
            # ---- TA-35：每次正式发布都必须留下发布身份 ----
            # 此前只在调用方给了 operation_id 时才登记，于是"无键发布"在库里
            # 毫无痕迹：修订行的 operation_id 为空，publish_operations 也没有行。
            # 后果是别人无法判断"这一版是谁发的"——中断的方案会把它认成自己的
            # 成果（验收复现）。这里为无键发布生成一个服务端键（前缀标明它是
            # 服务端补的），让每一条正式版本都能追溯到具体的发布动作。
            effective_op = op or ("AUTO-" + new_tv)
            s.add(PublishOperationRow(
                operation_id=effective_op, task_id=task_id,
                target_lesson_id=(lesson_id or ""), class_id=class_id,
                status=STATUS_PUBLISHED, published_by=ctx.user_id,
                task_version_id=new_tv, created_at=now))

            audit = AuditRecordRow(
                record_id=task_id,
                operation_id=op or _new_id("OP-TASK-PUBLISH-"),
                actor_hash=ctx.user_hash(),
                action=ACTION_PUBLISH,
                trace_id=ctx.trace_id,
                created_at=now,
            )
            revision = None
            try:
                s.add(audit)
                if lesson is not None:
                    # 旧修订只改变生命周期（published -> superseded），
                    # 内容与编号一字不动；学生历史领取仍指向旧 task_version_id。
                    s.execute(
                        LessonTaskVersionRow.__table__.update().where(
                            LessonTaskVersionRow.lesson_id == lesson.lesson_id,
                            LessonTaskVersionRow.status == REVISION_PUBLISHED,
                        ).values(status=REVISION_SUPERSEDED))
                    revision = LessonTaskVersionRow(
                        revision_id=_new_id("LTV-"),
                        lesson_id=lesson.lesson_id,
                        class_id=class_id,
                        revision_no=revision_no,
                        task_version_id=new_tv,
                        published_task_id=new_pt,
                        source_task_id=task_id,
                        # 幂等键落在修订行上：重放时据此还原**同一份**回执。
                        operation_id=effective_op,
                        status=REVISION_PUBLISHED,
                        published_by=ctx.user_id,
                        published_at=now,
                        created_at=now)
                    s.add(revision)
                    s.add(AuditRecordRow(
                        record_id=revision.revision_id,
                        operation_id=_new_id("OP-LESSON-PUBLISH-"),
                        actor_hash=ctx.user_hash(),
                        action=ACTION_PUBLISH_REVISION,
                        trace_id=ctx.trace_id,
                        created_at=now))
                _commit(s)
            except IntegrityError as exc:
                # 并发撞唯一约束有两种可能，必须分开处理：
                #   (1) 同一 operation_id 的**同目标**重试：另一个事务刚成功，
                #       这是合法的幂等重放 -> 回查回执并原样返回；
                #   (2) 其它冲突（不同操作争同一资源）-> 才是版本冲突。
                # TA-02 把所有 IntegrityError 一律报成冲突，于是"在途重试"
                # 明明只是重试却被判失败。
                _rollback(s)
                if op:
                    replay = self._replay_receipt(s, op, task_id, lesson_id, class_id)
                    if replay is not None:
                        return {**replay, "created": False}
                raise ContractError(
                    FailCode.FAIL_VERSION_CONFLICT,
                    "concurrent publish detected; task version already advanced",
                    detail={"task_id": task_id, "reason": str(exc)})
            except ContractError:
                # WP01-A：契约错误必须原样向上传递。若被下面的兜底 except
                # 捕获，跨班发布就会从 403 变成 500 —— 越权被包装成"服务故障"，
                # 既误导调用方，也让授权测试失去可判定性。
                _rollback(s)
                raise
            except Exception as exc:
                _rollback(s)
                raise ContractError(FailCode.FAIL_DB,
                                    "publish_task failed and rolled back: " + str(exc))

            return {**self._publish_view(
                        row,
                        lesson_id=(revision.lesson_id if revision is not None else ""),
                        revision_no=(int(revision.revision_no)
                                     if revision is not None else 0),
                        # 回执的发布主体 = 本次执行发布的教师。
                        published_by=ctx.user_id),
                    "created": True}

    # ------------------------------------------------------------------
    # 教师任务列表
    # ------------------------------------------------------------------
    def list_tasks(self, ctx: TrustedContext, class_id: str = "") -> List[Dict[str, Any]]:
        """教师查看自己班级的任务列表（含草稿与已发布）。

        class_id 为空时使用服务端作用域里的第一个班；显式传了就必须在作用域内，
        否则 403。作用域永远来自 ctx，不来自 query 的任意字符串。
        """
        if not ctx.is_teacher():
            raise ContractError(FailCode.FAIL_AUTHZ,
                                "only a teacher/admin may list teaching tasks")
        if class_id:
            _require_teacher_scope(ctx, class_id)
            ids = expand(canonical(class_id)) or [canonical(class_id)]
        else:
            ids = []
            for c in ctx.class_scope_ids or ():
                for x in expand(str(c)) or [str(c)]:
                    if x and x not in ids:
                        ids.append(x)
            if not ids:
                return []

        with self.Session() as s:
            rows = s.execute(select(PublishedTaskRow).where(
                PublishedTaskRow.class_id.in_(ids), or_(PublishedTaskRow.tenant_id == ctx.tenant_id,
                    PublishedTaskRow.tenant_id.is_(None), PublishedTaskRow.tenant_id == ""))).scalars().all()
            rows = sorted(rows, key=lambda r: (r.created_at or "", r.id or 0), reverse=True)
            # WP01-A：一次查出这些任务各自属于哪个课次、是第几修订，
            # 再逐行填充。绝不在循环里逐行查询（那是 N+1）。
            #
            # 为什么按 task_version_id 匹配而不是 task_id：修订记的是**发布后**
            # 的内容版本；一条草稿的 task_version_id 是占位值 TV-DRAFT-<id>，
            # 因此草稿天然匹配不到任何修订，也就正确地显示为"未挂课次"。
            tvs = [r.task_version_id for r in rows if r.task_version_id]
            revs = {}
            if tvs:
                for rev in s.execute(select(LessonTaskVersionRow).where(
                        LessonTaskVersionRow.task_version_id.in_(tvs))).scalars().all():
                    revs[rev.task_version_id] = rev
            return [self._task_view(
                        r,
                        lesson_id=(revs.get(r.task_version_id).lesson_id
                                   if r.task_version_id in revs else ""),
                        revision_no=(int(revs.get(r.task_version_id).revision_no)
                                     if r.task_version_id in revs else 0))
                    for r in rows]

    # ------------------------------------------------------------------
    # 完成情况
    # ------------------------------------------------------------------
    def completions(self, ctx: TrustedContext, task_id: str) -> Dict[str, Any]:
        """教师查看某个任务的完成情况：领取人数 / 提交人数 / 完成率。

        完成率的分母是**本班在册学生数**（enrollments），不是领取人数 ——
        否则「1 人领取 1 人提交」永远等于 100%，失去教学意义。
        所有数字都由真实行计算，没有任何硬编码。
        """
        with self.Session() as s:
            row = s.execute(select(PublishedTaskRow).where(
                PublishedTaskRow.task_id == task_id)).scalars().first()
            if row is None:
                # 也允许用 task_version_id 查询（页面可能只拿到版本号）。
                row = s.execute(select(PublishedTaskRow).where(
                    PublishedTaskRow.task_version_id == task_id)).scalars().first()
            if row is None:
                raise ContractError(FailCode.FAIL_NOT_FOUND,
                                    "unknown task_id: " + str(task_id))
            class_id = _require_teacher_scope(ctx, row.class_id)
            if row.tenant_id and row.tenant_id != ctx.tenant_id:
                raise ContractError(FailCode.FAIL_AUTHZ, "task belongs to another tenant")

            claims = s.execute(select(TaskClaimRow).where(
                TaskClaimRow.task_version_id == row.task_version_id)).scalars().all()

            total_students = int(s.execute(
                select(func.count(EnrollmentRow.id)).where(
                    EnrollmentRow.class_id.in_(expand(class_id) or [class_id]),
                    EnrollmentRow.role == "student", EnrollmentRow.tenant_id == ctx.tenant_id)).scalar_one())

            total_steps = len(_task_steps(row))
            out_rows: List[TaskCompletionRow] = []
            submitted_count = 0
            for c in claims:
                done_nos = s.execute(select(TrainingProgressEventRow.step_no).where(
                    TrainingProgressEventRow.training_run_id == c.training_run_id,
                    TrainingProgressEventRow.event == STEP_DONE_EVENT)).scalars().all()
                completed = len(set(int(x) for x in done_nos))
                percent = int(round(completed * 100.0 / total_steps)) if total_steps else 0
                if c.status == "submitted":
                    submitted_count += 1
                out_rows.append(TaskCompletionRow(
                    # 契约要求脱敏：只返回 sha256 前 12 位，绝不给明文 user_id。
                    claim_id=c.claim_id, user_hash=_user_hash(c.user_id),
                    status=c.status, claimed_at=c.claimed_at,
                    submitted_at=c.submitted_at or "",
                    completed_steps=completed, total_steps=total_steps,
                    percent=percent))

            claimed_count = len(claims)
            rate = (int(round(submitted_count * 100.0 / total_students))
                    if total_students else 0)
            out = TaskCompletionOutput(
                task_version_id=row.task_version_id, class_id=class_id,
                total_students=total_students, claimed_count=claimed_count,
                submitted_count=submitted_count, completion_rate=rate,
                rows=out_rows)
            return out.model_dump()

    # ------------------------------------------------------------------
    # 视图
    # ------------------------------------------------------------------
    @staticmethod
    def _task_view(row: PublishedTaskRow, *, lesson_id: str = "",
                   revision_no: int = 0) -> Dict[str, Any]:
        return TaskView(
            task_id=row.task_id or "",
            task_version_id=row.task_version_id or "",
            published_task_id=row.published_task_id or "",
            class_id=row.class_id or "",
            title=row.title or "",
            goal=row.goal or "",
            course_code=row.course_code or "",
            requirements=row.requirements or "",
            deadline=row.deadline or "",
            status=row.status or STATUS_DRAFT,
            version=int(row.version or 0),
            steps=_task_steps(row),
            created_at=row.created_at or "",
            published_at=row.published_at or "",
            lesson_id=lesson_id,
            revision_no=revision_no,
        ).model_dump()

    @staticmethod
    def _replay_receipt(session: Session, op: str, task_id: str,
                        lesson_id: str, class_id: str) -> Optional[Dict[str, Any]]:
        """按 operation_id 还原**同一次**发布的正式回执；没有则返回 None。

        回执的权威来源按是否有课次分两种，但语义只有一条：
          * 带课次 -> 修订行（lesson_id / revision_no 只存在于那里）；
          * 不带课次 -> 发布审计行 + 内容行（历史 D01 语义，没有修订行）。

        为什么必须校验目标：同一 operation_id 若被用来指向**另一个**课次，
        返回旧回执就等于撒谎（调用方以为发到了 B，实际只发到了 A）。
        这类请求一律按"该 operation 未在该目标上成功过"处理，随后自然会被
        状态机拒绝。
        """
        if not op:
            return None
        # 登记行是"这个键成功过、且绑给哪个目标"的唯一权威来源。
        bound = session.execute(select(PublishOperationRow).where(
            PublishOperationRow.operation_id == op)).scalars().first()
        if bound is None:
            return None
        if (bound.task_id != task_id
                or (bound.target_lesson_id or "") != (lesson_id or "")):
            return None
        rev = _publish_receipt_for(session, task_id, op, lesson_id,
                                   bound.task_version_id or "")
        row = session.execute(select(PublishedTaskRow).where(
            PublishedTaskRow.task_id == task_id)).scalars().first()
        if row is None:
            return None
        # 已发布才算"这次操作成功过"；草稿说明操作没落地。
        if (row.status or STATUS_DRAFT) != STATUS_PUBLISHED:
            return None
        return PublishTaskOutput(
            task_id=row.task_id or "",
            task_version_id=row.task_version_id or "",
            published_task_id=row.published_task_id or "",
            class_id=row.class_id or "",
            status=STATUS_PUBLISHED,
            version=int(row.version or 0),
            published_at=row.published_at or "",
            created=False,
            lesson_id=(rev.lesson_id if rev is not None else ""),
            revision_no=(int(rev.revision_no or 0) if rev is not None else 0),
            # 发布主体：优先修订行（同一事务写的），其次幂等登记行。
            # 绝不退回 created_by —— 那是**作者**，不是发布人。
            # 历史回填行没有用户 id，只有当初那个哈希；此时**原样**返回它，
            # 而不是用空 id 现算一个（那会得到 e3b0c44298fc，看起来像真的）。
            published_by_hash=_publisher_hash(rev, bound),
        ).model_dump()

    @staticmethod
    def _publish_view(row: PublishedTaskRow, *, lesson_id: str = "",
                      revision_no: int = 0,
                      published_by: str = "") -> Dict[str, Any]:
        return PublishTaskOutput(
            task_id=row.task_id or "",
            task_version_id=row.task_version_id,
            published_task_id=row.published_task_id,
            class_id=row.class_id,
            status=row.status or STATUS_PUBLISHED,
            version=int(row.version or 1),
            published_at=row.published_at or "",
            created=True,
            lesson_id=lesson_id,
            revision_no=revision_no,
            # 脱敏：只给 sha256 前 12 位，绝不给明文 user_id。
            # 取**发布人**（调用方显式传入），不是 created_by（那是草稿作者）。
            published_by_hash=_user_hash(published_by or ""),
        ).model_dump()
