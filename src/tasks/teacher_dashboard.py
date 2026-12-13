# -*- coding: utf-8 -*-
"""V2-D03-A：教师看板只读统计服务（TeacherDashboardService）。

职责
----
教师工作台需要的每一个数字都从这里来。本模块**只读**：没有 INSERT /
UPDATE / DELETE，没有事务提交，没有审计写入。写路径在
src/tasks/publish.py（教师发布）与 Agent B 的批量核验里。

为什么单独一个服务而不是塞进 PublishService
-------------------------------------------
publish.py 是教师侧的**写入口**（create/publish + 审计行）。看板是纯读、
跨表聚合、且指标口径被 docs/specs/D-03-DASHBOARD-CONTRACT.md 冻结。
把读聚合混进写入口会让「发布」这件事和「统计数据长什么样」互相拖累。
两者共享的只有 ORM 表。

口径的唯一来源
--------------
docs/specs/D-03-DASHBOARD-CONTRACT.md §3 冻结了 M1..M11。本模块的每个
方法都返回一段 metrics[] 声明块（name / numerator / denominator / rate /
status_definition / rule / source_table / scope），Agent C 会逐项核对。
**指标声明不是文档，是可执行的自描述**：分子分母就写在返回体里。

三个率，三个分母（坚决不混用）
------------------------------
    领取率 = 已领取 / 应参与学生数              （M2 是分母）
    提交率 = 已提交 / 应参与学生数              （M2 是分母）
    完成率 = (已提交 + 已核验) / 应参与学生数    （M2 是分母）
    核验率 = 已核验 / 已提交                    （**M6 是分母**，不是 M2）

核验率的语义是「提交上来的里面核了多少」，所以它的分母必须是已提交数。
拿 M2 当核验率的分母会得到一个永远偏小的数，且失去「教师批改进度」的含义。

完成 = 学生已提交
-----------------
教师核验是**质量环节**，不是完成条件（契约 §3 M8）。核验不通过的学生仍然
"完成"了这次训练——他交了东西，只是还没通过质检。把核验当完成条件会让
"完成率"变成一个教师工作量的度量，而不是学生学习进度的度量。

核验数据源的容错读取（关键）
----------------------------
task_review_records 由 Agent B 建设，本模块落地时该表/模型**可能尚不存在**。
契约 §3 M7 明确要求：
    * 表不存在 -> 值 0，且**必须**显式返回 verified_source="not_available"
    * **不得**静默当成 0 而不标注（那是反模式 #5）

实现方式（三层降级，绝不因缺表 500）：
    1. 优先从 src.persistence.models 里找 ORM 类（Agent B 合入后自动生效）；
    2. 类不存在 -> 用 SQLAlchemy inspect() 反射同名真实表；
    3. 反射也失败 -> available=False，所有核验相关数字为 0，
       verified_source="not_available"，并在 metrics 的 rule 里写明原因。

时间口径
--------
契约反模式 #8：把本地时间当 UTC 比较会让逾期判定偏移 8 小时。
因此所有时间比较都先归一成 **UTC aware datetime**，再做比较：
    * 无时区的字符串按 UTC 解释（不是本地时间）；
    * 带时区的按自带偏移换算；
    * 解析失败 -> 该行视为"无期限"，**不算逾期**（宁可少判也不少判）。
"""
from __future__ import annotations
from src.shared.hashing import user_hash as user_hash_impl

import importlib
import json
from datetime import date, datetime, timezone
from hashlib import sha256
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from sqlalchemy import func, inspect, select
from sqlalchemy.orm import Session, sessionmaker

from src.contracts import ContractError, FailCode, TrustedContext
from src.contracts.class_ids import canonical, expand
from src.persistence.models import (
    EnrollmentRow, PublishedTaskRow, TaskClaimRow, TrainingProgressEventRow,
)
from src.tasks.progress import STEP_DONE_EVENT, compute_progress_summary

# ---------------------------------------------------------------------------
# 冻结常量（与契约 §2 / §3 一一对应）
# ---------------------------------------------------------------------------

#: 任务生命周期状态。
STATUS_DRAFT = "draft"
STATUS_PUBLISHED = "published"
STATUS_ARCHIVED = "archived"
TASK_STATUSES: Tuple[str, ...] = (STATUS_DRAFT, STATUS_PUBLISHED, STATUS_ARCHIVED)

#: claim 自报状态（只有两个，见 task_claims.status）。
CLAIM_CLAIMED = "claimed"
CLAIM_SUBMITTED = "submitted"
CLAIM_STATUSES: Tuple[str, ...] = (CLAIM_CLAIMED, CLAIM_SUBMITTED)

#: 核验结论（Agent B 契约 §4）。
VERDICT_VERIFIED = "verified"
VERDICT_REJECTED = "rejected"

#: 核验数据源状态。**"not_available" 必须真的被返回**，不能只写文档。
VERIFIED_SOURCE_TABLE = "database"
VERIFIED_SOURCE_UNAVAILABLE = "not_available"

#: 待核验记录的默认上限（防止教师页面一次拉爆整个学期）。
PENDING_DEFAULT_LIMIT = 200

#: 契约版本（与 docs/specs/D-03-DASHBOARD-CONTRACT.md 对齐）。
CONTRACT_VERSION = "dashboard-v1"


# ---------------------------------------------------------------------------
# 通用工具
# ---------------------------------------------------------------------------
def user_hash(user_id: str) -> str:
    """脉敏学生标识：sha256 前 12 位。

    W1: 实现收归 src.shared.hashing。响应体**绝不**出现明文 user_id。
    """
    return user_hash_impl(user_id)


def _ratio_pct(numerator: int, denominator: int) -> int:
    """整数百分比：round(n * 100 / d)，**封顶 100**；d = 0 -> 0。

    契约 M4/M6/M8 明确：分母为 0 时返回 **0**，不是 100，也不是 NULL。

    为什么必须封顶（Lead 复核时发现的真实缺陷）
    ------------------------------------------
    原实现只保护了"分母为 0"，没有保护"分子 > 分母"。当在册人数与领取记录
    不一致时（学生退课/转班后 enrollments 行被删、插班生、历史数据漂移），
    会算出 200% / 300% 的领取率与完成率。教师看到"200% 完成率"会当场质疑
    整个看板的可信度。

    纪律（两边都不能妥协）：
      * **不篡改分子分母** —— 原始值如实返回，否则数据不一致就被掩盖，
        老师永远发现不了"claims 比学生多"这件事；
      * 只把**展示用的百分比**封顶 100，并由 _ratio_detail() 附带 over_100
        告警，说明分子大于分母、可能存在在册人数与领取记录不一致。
    """
    d = int(denominator or 0)
    if d <= 0:
        return 0
    n = int(numerator or 0)
    pct = int(round(n * 100.0 / d))
    return 100 if pct > 100 else pct


def _ratio_detail(numerator: int, denominator: int) -> Dict[str, Any]:
    """比率的完整展示：原始分子/分母 + 封顶后的 rate + 数据一致性告警。

    返回：
        numerator   原始分子（绝不篡改）
        denominator 原始分母（绝不篡改）
        rate        封顶 100 的整数百分比（展示用）
        over_100    True 表示 分子 > 分母，数据存在不一致
        note        人可读的告警说明；无异常时为空串

    为什么把告警放进 metrics 而不是只放响应顶层：
    契约 §3 的 metrics[] 是"可执行的自描述"，Agent C 会逐项核对。告警如果只
    挂在顶层，某个指标的异常就会在逐项核对时被漏看。放在指标声明里，
    "这个率为什么是 100 而不是 200"就和该指标本身绑在一起了。
    """
    n = int(numerator or 0)
    d = int(denominator or 0)
    over = d > 0 and n > d
    note = ""
    if over:
        note = ("分子(%d)大于分母(%d)：可能存在在册人数与领取记录不一致"
                "（学生退课/转班后 enrollments 行已删除、插班生、或历史数据漂移）。"
                "原始值如实返回，rate 已封顶 100 以免出现超过 100%% 的完成率。"
                % (n, d))
    elif d <= 0:
        note = "分母为 0：没有可统计的人群，rate 按 0 处理（不是 100%）。"
    return {
        "numerator": n,
        "denominator": d,
        "rate": _ratio_pct(n, d),
        "over_100": over,
        "note": note,
    }


def parse_utc(raw: Any) -> Optional[datetime]:
    """把任意时间字符串归一成 UTC aware datetime；解析失败 -> None。

    纪律（契约反模式 #8）：
      * 无时区的字符串按 **UTC** 解释 —— 绝不能按本机时区解释，否则逾期
        判定会整体偏移 8 小时（这是明确的验收攻击面）；
      * 带时区/偏移的按其自身偏移换算到 UTC；
      * 解析不出来一律 None，调用方按"无期限"处理（不算逾期）。
    """
    if raw is None:
        return None
    if isinstance(raw, datetime):
        dt = raw
        return (dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None
                else dt.astimezone(timezone.utc))
    s = str(raw).strip()
    if not s:
        return None
    # 支持末尾的 Z（Python 3.9 的 fromisoformat 不认它）。
    if s.endswith(("Z", "z")):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        # 无时区后缀 = UTC（不是本机时区）。
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def parse_iso_date(raw: Any) -> Optional[date]:
    """解析筛选用的 ISO 日期（YYYY-MM-DD）；也接受完整 ISO 时间戳。"""
    if raw is None:
        return None
    s = str(raw).strip()
    if not s:
        return None
    try:
        return date.fromisoformat(s[:10])
    except ValueError:
        return None


def _metric(*, name: str, numerator: Any, denominator: Any, rate: Any,
            status_definition: str, rule: str, source_table: str,
            scope: str, over_100: Optional[bool] = None,
            note: str = "") -> Dict[str, Any]:
    """构造一条指标声明（契约 §3 固定字段，缺一不可）。

    over_100 / note 是本轮加固新增的**附加**字段（契约 v1.1 将记录）：
    比率型指标若出现"分子 > 分母"（历史数据漂移、退课/转班后 enrollments
    被删、插班生），必须在不篡改原始分子分母的前提下把 rate 封顶 100，
    并把数据不一致这件事显式标出来。计数型指标不适用，传 None 时不下发该键，
    以免给 Agent C 的逐项核对制造无意义的空字段。
    """
    out = {
        "name": name,
        "numerator": numerator,
        "denominator": denominator,
        "rate": rate,
        "status_definition": status_definition,
        "rule": rule,
        "source_table": source_table,
        "scope": scope,
    }
    if over_100 is not None:
        out["over_100"] = bool(over_100)
        out["note"] = str(note or "")
    return out


def _scope_text(class_ids: Sequence[str]) -> str:
    """作用域的可读描述：明确写出"只含这些班"，便于 Agent C 核对没混班。"""
    ids = [c for c in class_ids or () if c]
    return "class_id IN (" + ", ".join(ids) + ")" if ids else "class_id IN ()"


def _chunks(items: Sequence[Any], size: int) -> Iterable[Sequence[Any]]:
    """把序列切成固定大小的块（SQLite 绑定参数上限保护）。"""
    n = max(int(size or 1), 1)
    for i in range(0, len(items), n):
        yield items[i:i + n]


def _task_steps(task_row: PublishedTaskRow) -> List[Any]:
    """解析 steps_json；坏数据返回空列表（绝不 500）。"""
    try:
        raw = json.loads(task_row.steps_json or "[]")
    except (TypeError, ValueError):
        return []
    return raw if isinstance(raw, list) else []


# ---------------------------------------------------------------------------
# 服务
# ---------------------------------------------------------------------------
class TeacherDashboardService:
    """教师看板只读统计。一个实例 = 一个 sessionmaker。

    所有方法都先过 _require_teacher()，再从 ctx 取作用域 ——
    query 里的 class_id 只能**收窄**，绝不放大（契约 §1）。
    """

    def __init__(self, session_factory: sessionmaker):
        self.Session = session_factory

    # ==================================================================
    # 权限 / 作用域
    # ==================================================================
    @staticmethod
    def _require_teacher(ctx: TrustedContext) -> None:
        """非教师一律 403（含学生）。越权不是"找不到"，绝不用 404 掩盖。"""
        if not ctx.is_teacher():
            raise ContractError(
                FailCode.FAIL_AUTHZ,
                "only a teacher/admin may read the teaching dashboard")

    @staticmethod
    def _subject_scope_ids(ctx: TrustedContext) -> List[str]:
        """把教师作用域展开成该班全部历史写法（读侧兼容）。

        expand() 只对**原本就在作用域内**的班补别名，因此不会让越权请求
        变成有权（见 src/contracts/class_ids.py 规则 4）。
        """
        out: List[str] = []
        for cid in ctx.class_scope_ids or ():
            for x in expand(str(cid)) or [str(cid)]:
                if x and x not in out:
                    out.append(x)
        return out

    @classmethod
    def _scope_ids(cls, ctx: TrustedContext, class_id: str = "") -> List[str]:
        """解析本次请求实际使用的班级 ID 列表。

        * 没传 class_id -> 教师全部授权班的展开集（M1 授权范围）；
        * 传了 class_id -> 必须先过 ctx.has_class()，跨班直接 403（**绝不**
          退化成空列表，否则教师会以为"这个班没数据"）。
        """
        cls._require_teacher(ctx)
        wanted = str(class_id or "").strip()
        if wanted:
            if not ctx.has_class(wanted):
                raise ContractError(
                    FailCode.FAIL_AUTHZ,
                    "class_id is not in the teacher's class_scope_ids",
                    detail={"class_id": wanted})
            return expand(canonical(wanted)) or [canonical(wanted)]
        return cls._subject_scope_ids(ctx)

    @classmethod
    def _authorized_classes(cls, ctx: TrustedContext) -> List[str]:
        """教师授权班的 canonical 列表（M1 的分子来源：ctx，不是数据库）。"""
        cls._require_teacher(ctx)
        out: List[str] = []
        for cid in ctx.class_scope_ids or ():
            c = canonical(str(cid))
            if c and c not in out:
                out.append(c)
        return out

    # ==================================================================
    # 核验数据源（容错读取 —— 契约 M7 的硬要求）
    # ==================================================================
    @staticmethod
    def _review_table(session: Session) -> Optional[Any]:
        """探测 task_review_records：**物理表存在**才返回 table 对象。

        关键顺序（这里踩过坑，写清楚）：
          1. 先问真实库 inspect().has_table()。ORM 类存在**不等于**表存在 ——
             Agent B 的 TaskReviewRow 一旦合入 models.py，import 就能成功，
             但一个还没有执行迁移的旧库（或只 create_all 了旧模型的库）里
             根本没有名为 task_review_records 的物理表。此时若直接返回
             model.__table__，任何 SELECT 都会 OperationalError -> 500。
          2. 表在 -> 优先用 ORM 类的 __table__（列定义随 Agent B 演进自动跟随）。
          3. 类不在 -> 反射真实表（B 可能只建表未定类名）。
          4. 全部不可用 -> None，调用方据此返回 not_available（契约 M7）。

        绝不对缺表抛异常：缺表是**预期状态**，必须降级成诚实标注，
        而不是把 500 甩给教师页面。
        """
        try:
            bind = session.get_bind()
            table_exists = inspect(bind).has_table("task_review_records")
        except Exception:  # noqa: BLE001 - 探测失败等同于不可用
            return None
        if not table_exists:
            return None

        # 表在：优先 ORM 类（列名/类型集中维护在 Agent B 的模型里）。
        for mod_name in ("src.persistence.models", "src.tasks.review"):
            try:
                mod = importlib.import_module(mod_name)
            except Exception:  # noqa: BLE001 - 模块不存在是预期情况
                continue
            for attr in ("TaskReviewRow", "TaskReviewRecordRow"):
                model = getattr(mod, attr, None)
                if model is not None:
                    try:
                        return model.__table__
                    except Exception:  # noqa: BLE001 - 非 ORM 类
                        continue
        # 退化到真实库反射（B 只建了表、还没定类名）。
        try:
            from sqlalchemy import MetaData, Table
            return Table("task_review_records", MetaData(),
                         autoload_with=session.get_bind())
        except Exception:  # noqa: BLE001
            return None

    @classmethod
    def _review_counts(cls, session: Session,
                       claim_ids: Sequence[str]) -> Dict[str, Any]:
        """统计给定 claim 集合的核验事实。

        返回 {available, verified, rejected, reviewed, verified_claim_ids,
              reviewed_claim_ids}。
        表不存在 -> available=False 且全部计数为 0（**调用方必须把
        verified_source 标成 not_available**）。

        rejected 是独立计数：核验**不改写** claim.status，所以"退回了几条"
        只能从核验表的 verdict 读出来。教师需要看到"我退回了多少条"，
        否则工作台只剩"通过数"，退回的批次像是凭空消失了。
        """
        ids = [str(c) for c in claim_ids or () if c]
        table = cls._review_table(session)
        if table is None:
            return {"available": False, "verified": 0, "rejected": 0, "reviewed": 0,
                    "verified_claim_ids": set(), "reviewed_claim_ids": set()}
        if not ids:
            return {"available": True, "verified": 0, "rejected": 0, "reviewed": 0,
                    "verified_claim_ids": set(), "reviewed_claim_ids": set()}

        cols = table.c
        # 分批绑定参数：SQLite 的变量上限是 999，大班大任务也不能撞上限。
        verified = set()
        rejected = set()
        reviewed = set()
        try:
            for chunk in _chunks(ids, 500):
                stmt = select(cols.claim_id, cols.verdict).where(
                    cols.claim_id.in_(list(chunk)))
                for claim_id, verdict in session.execute(stmt).all():
                    reviewed.add(claim_id)
                    v = str(verdict or "")
                    if v == VERDICT_VERIFIED:
                        verified.add(claim_id)
                    elif v == VERDICT_REJECTED:
                        rejected.add(claim_id)
        except Exception:  # noqa: BLE001
            # 表在但读失败（例如迁移到一半、列不匹配）：
            # 契约反模式 #5 禁止静默 0，因此这里**降级成不可用并标注**，
            # 而不是抛 500 或者假装"核验数是 0"。
            return {"available": False, "verified": 0, "rejected": 0, "reviewed": 0,
                    "verified_claim_ids": set(), "reviewed_claim_ids": set()}
        return {"available": True, "verified": len(verified),
                "rejected": len(rejected), "reviewed": len(reviewed),
                "verified_claim_ids": verified, "reviewed_claim_ids": reviewed}

    @classmethod
    def _verdict_map(cls, session: Session,
                     claim_ids: Sequence[str]) -> Dict[str, str]:
        """claim_id -> verdict（表不存在时返回空映射，不抛异常）。"""
        ids = [str(c) for c in claim_ids or () if c]
        table = cls._review_table(session)
        if table is None or not ids:
            return {}
        out: Dict[str, str] = {}
        try:
            for chunk in _chunks(ids, 500):
                stmt = select(table.c.claim_id, table.c.verdict).where(
                    table.c.claim_id.in_(list(chunk)))
                for claim_id, verdict in session.execute(stmt).all():
                    out[str(claim_id)] = str(verdict or "")
        except Exception:  # noqa: BLE001 - 明细读失败不影响主指标，降级为空映射
            return {}
        return out

    # ==================================================================
    # 单任务指标（被多个接口复用 —— 保证同一口径只有一份实现）
    # ==================================================================
    def _task_metrics(
        self,
        session: Session,
        *,
        task_row: PublishedTaskRow,
        class_ids: Sequence[str],
        review: Optional[Dict[str, Any]] = None,
        now: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        """计算一个任务的 M2/M3/M5/M6/M7/M8/M9 与对应的 metrics[] 声明。

        这是**唯一**的任务指标实现：/tasks 列表、/tasks/{id} 明细、学生历史
        都调用它，因此不可能出现"两个页面两个完成率"。
        """
        tv = str(task_row.task_version_id or "")
        scope = _scope_text(class_ids)

        # M2 应参与学生数：enrollments 里 role='student' 的**行数**。
        # 用 COUNT 行数而不是 COUNT(DISTINCT user_id)：UNIQUE(user_id, class_id)
        # 保证同一人同一班只有一行，而跨别名班（C1-SYN / CLASS-SYN-BUS-1）
        # 的历史数据可能让同一人在两种写法下各有一行 —— 契约 §3 M2 明确
        # 写的是"行数"，这里严格照做，不擅自 DISTINCT。
        total_students = int(session.execute(
            select(func.count(EnrollmentRow.id)).where(
                EnrollmentRow.class_id.in_(list(class_ids) or [""]),
                EnrollmentRow.role == "student")).scalar_one())

        # M3 已领取：该 task_version_id 下的 claim 行（UNIQUE 保证一人一行，
        # 这里再按 claim_id 去重是防历史脏数据的双保险，绝不重复计数）。
        claims = session.execute(select(TaskClaimRow).where(
            TaskClaimRow.task_version_id == tv)).scalars().all()
        unique_claims = {c.claim_id: c for c in claims}
        claim_list = list(unique_claims.values())
        claimed_count = len(claim_list)

        # M5 进行中 / M6 已提交：全部来自 claim 自报状态。
        in_progress = sum(1 for c in claim_list if c.status == CLAIM_CLAIMED)
        submitted_count = sum(1 for c in claim_list if c.status == CLAIM_SUBMITTED)

        # M7 已核验：独立事实表，不改写 claim.status（F09 纪律）。
        if review is None:
            review = self._review_counts(session, list(unique_claims.keys()))
        verified_count = int(review.get("verified") or 0)
        verified_available = bool(review.get("available"))

        # M8 完成数 = 已提交 ∪ 已核验。
        # 契约 M8 写的是"已提交 + 已核验（互斥计数：一个 claim 只会处于其一）"。
        # 逐个 claim 相加在真实数据里可能把同一 claim 算两次（核验不改写
        # claim.status，所以一条 claim 可以既是 submitted 又有核验行），
        # 那会直接踩中反模式 #3（重复计数）。因此这里取**并集**大小：
        # 口径与契约文字一致，同时不可能重复计数。
        submitted_ids = {c.claim_id for c in claim_list if c.status == CLAIM_SUBMITTED}
        verified_ids = set(review.get("verified_claim_ids") or set())
        completed_count = len(submitted_ids | verified_ids)

        # 核验事实的完整计数：通过 / 退回 / 总核验。
        # rejected 必须显式统计，否则教师只能看到"通过了几条"，
        # 看不到"我退回了多少条"——退回的批次在工作台上像是凭空消失了。
        rejected_count = int(review.get("rejected") or 0)
        reviewed_count = int(review.get("reviewed") or 0)

        # 每个率都算一份 detail：原始分子/分母 + 封顶 rate + over_100 告警。
        # rate 单独再取一次是为了让返回体里的顶层字段与 metrics 同源。
        claim_detail = _ratio_detail(claimed_count, total_students)
        submit_detail = _ratio_detail(submitted_count, total_students)
        completion_detail = _ratio_detail(completed_count, total_students)
        # M7 不挂 over_100 告警：核验率分母就是已提交数，而已核验 claim
        # 必然属于已提交集合，逻辑上不可能出现分子 > 分母。
        verify_rate = _ratio_pct(verified_count, submitted_count)

        claim_rate = claim_detail["rate"]
        submit_rate = submit_detail["rate"]
        completion_rate = completion_detail["rate"]
        # 任一分母被分子超过 -> 整个任务打上数据不一致告警。
        data_inconsistent = any(d["over_100"] for d in
                                (claim_detail, submit_detail, completion_detail))

        is_overdue, deadline_utc, days_overdue = self._overdue(task_row, now=now)

        metrics: List[Dict[str, Any]] = [
            _metric(name="M2_class_students", numerator=None,
                    denominator=None, rate=None,
                    status_definition="在册学生 = enrollments.role='student'",
                    rule="COUNT(enrollments) WHERE class_id IN scope AND role='student'；"
                         "UNIQUE(user_id, class_id) 保证不重复；这是所有率的分母",
                    source_table="enrollments", scope=scope),
            _metric(name="M3_claimed", numerator=claimed_count,
                    denominator=None, rate=None,
                    status_definition="存在 task_claims 行即算已领取",
                    rule="COUNT(DISTINCT claim_id) WHERE task_version_id=tv",
                    source_table="task_claims", scope="task_version_id=" + tv),
            _metric(name="M4_claim_rate", numerator=claimed_count,
                    denominator=total_students, rate=claim_rate,
                    status_definition="已领取 / 应参与学生数",
                    rule="round(已领取 * 100 / 应参与)，封顶 100；分母为 0 -> 0（不是 100）"
                         + ("；" + claim_detail["note"] if claim_detail["note"] else ""),
                    source_table="task_claims / enrollments", scope=scope,
                    over_100=claim_detail["over_100"], note=claim_detail["note"]),
            _metric(name="M5_in_progress", numerator=in_progress,
                    denominator=None, rate=None,
                    status_definition="claimed = 已领取未提交",
                    rule="COUNT(task_claims) WHERE task_version_id=tv AND status='claimed'",
                    source_table="task_claims", scope="task_version_id=" + tv),
            _metric(name="M6_submitted", numerator=submitted_count,
                    denominator=total_students, rate=submit_rate,
                    status_definition="submitted = 已提交待核验",
                    rule="COUNT(task_claims) WHERE task_version_id=tv AND status='submitted'；"
                         "提交率 = 已提交 / 应参与，封顶 100"
                         + ("；" + submit_detail["note"] if submit_detail["note"] else ""),
                    source_table="task_claims / enrollments", scope=scope,
                    over_100=submit_detail["over_100"], note=submit_detail["note"]),
            _metric(name="M7_verified", numerator=verified_count,
                    denominator=submitted_count, rate=verify_rate,
                    status_definition="已核验 = task_review_records.verdict='verified'",
                    rule=("COUNT(task_review_records) WHERE verdict='verified' AND claim_id IN 本任务 claims；"
                          "核验率 = 已核验 / 已提交（分母是提交数，不是学生数）；"
                          "另有 rejected_count=%d（退回）与 reviewed_count=%d（全部核验行），"
                          "两者相加即已处理总数" % (rejected_count, reviewed_count)
                          if verified_available else
                          "task_review_records 表/模型当前不存在（Agent B 建设中）；"
                          "按契约 M7 返回 0 且 verified_source=not_available，绝不静默当 0"),
                    source_table=("task_review_records" if verified_available
                                  else "task_review_records(unavailable)"),
                    scope="claim_id IN 本任务 claims"),
            _metric(name="M8_completion_rate", numerator=completed_count,
                    denominator=total_students, rate=completion_rate,
                    status_definition="完成 = 学生已提交（教师核验是质量环节，不是完成条件）",
                    rule="round((已提交 ∪ 已核验) * 100 / 应参与学生数)，封顶 100；"
                         "与领取率分列，绝不混用"
                         + ("；" + completion_detail["note"]
                            if completion_detail["note"] else ""),
                    source_table="task_claims / task_review_records / enrollments",
                    scope=scope, over_100=completion_detail["over_100"],
                    note=completion_detail["note"]),
            _metric(name="M9_overdue", numerator=1 if is_overdue else 0,
                    denominator=None, rate=None,
                    status_definition="逾期 = deadline 非空 且 已过当前时刻 且 status='published'",
                    rule="deadline 为空不算逾期；时间一律按 UTC 比较（无时区串按 UTC 解释）",
                    source_table="published_tasks", scope="task_version_id=" + tv),
        ]
        return {
            "task_version_id": tv,
            "task_id": str(task_row.task_id or ""),
            "published_task_id": str(task_row.published_task_id or ""),
            "class_id": str(task_row.class_id or ""),
            "title": str(task_row.title or task_row.goal or ""),
            "status": str(task_row.status or STATUS_PUBLISHED),
            "version": int(task_row.version or 0),
            "deadline": str(task_row.deadline or ""),
            "created_at": str(task_row.created_at or ""),
            "published_at": str(task_row.published_at or ""),
            # ---- M2 ----
            "total_students": total_students,
            # ---- M3..M8 ----
            "claimed_count": claimed_count,
            "in_progress_count": in_progress,
            "submitted_count": submitted_count,
            "verified_count": verified_count,
            # 核验三态：通过 / 退回 / 全部核验行。
            # 教师必须能看到"我退回了多少条"，否则退回的批次在工作台上消失。
            "rejected_count": rejected_count,
            "reviewed_count": reviewed_count,
            "completed_count": completed_count,
            "claim_rate": claim_rate,
            "submit_rate": submit_rate,
            "verify_rate": verify_rate,
            "completion_rate": completion_rate,
            # 数据一致性告警：任一分母被分子超过 -> 原始值仍如实返回，
            # 但页面应提示"在册人数与领取记录不一致"。
            "data_inconsistent": data_inconsistent,
            # ---- 数据源标注（契约 M7 硬要求）----
            "verified_source": (VERIFIED_SOURCE_TABLE if verified_available
                                else VERIFIED_SOURCE_UNAVAILABLE),
            # ---- M9 ----
            "is_overdue": is_overdue,
            "deadline_utc": deadline_utc,
            "days_overdue": days_overdue,
            "metrics": metrics,
        }

    @staticmethod
    def _overdue(task_row: PublishedTaskRow,
                 now: Optional[datetime] = None) -> Tuple[bool, str, int]:
        """M9 逾期判定。返回 (是否逾期, deadline 的 UTC ISO, 逾期天数)。

        三条同时成立才算逾期：status='published'、deadline 非空、deadline < now。
        deadline 为空 -> 未设期限 -> **不是**逾期（契约 M9）。
        """
        status = str(task_row.status or STATUS_PUBLISHED)
        if status != STATUS_PUBLISHED:
            return False, "", 0
        raw = str(task_row.deadline or "").strip()
        if not raw:
            return False, "", 0
        deadline = parse_utc(raw)
        if deadline is None:
            # 解析不出来：无法证明已逾期，按"未设期限"处理（宁可少判）。
            return False, "", 0
        cur = (now or datetime.now(timezone.utc))
        if cur.tzinfo is None:
            cur = cur.replace(tzinfo=timezone.utc)
        cur = cur.astimezone(timezone.utc)
        if deadline >= cur:
            return False, deadline.isoformat(), 0
        days = max(int((cur - deadline).days), 0)
        return True, deadline.isoformat(), days

    # ==================================================================
    # GET /api/teacher/dashboard/classes
    # ==================================================================
    def classes(self, ctx: TrustedContext) -> Dict[str, Any]:
        """M1 授权班级列表 + 每班任务数 / 学生数。

        班级范围**只**来自 ctx.class_scope_ids（契约 §1），数据库只用来取
        每班的计数。绝不从 published_tasks 里"猜"教师管哪些班。
        """
        self._require_teacher(ctx)
        class_ids = self._authorized_classes(ctx)
        now = datetime.now(timezone.utc)
        out_classes: List[Dict[str, Any]] = []

        with self.Session() as s:
            review_available = self._review_table(s) is not None
            for cid in class_ids:
                ids = expand(cid) or [cid]
                scope = _scope_text(ids)
                students = int(s.execute(
                    select(func.count(EnrollmentRow.id)).where(
                        EnrollmentRow.class_id.in_(ids),
                        EnrollmentRow.role == "student")).scalar_one())
                # 任务数：本班全部行（含草稿），与 /tasks 列表的可见语义一致。
                task_rows = s.execute(select(PublishedTaskRow).where(
                    PublishedTaskRow.class_id.in_(ids))).scalars().all()
                published_rows = [r for r in task_rows
                                  if str(r.status or STATUS_PUBLISHED) == STATUS_PUBLISHED]
                overdue = sum(1 for r in published_rows
                              if self._overdue(r, now=now)[0])

                names = s.execute(select(EnrollmentRow.user_id).where(
                    EnrollmentRow.class_id.in_(ids),
                    EnrollmentRow.role == "student")).scalars().all()
                metrics = [
                    _metric(name="M1_authorized_classes", numerator=len(class_ids),
                            denominator=None, rate=None,
                            status_definition="授权班级 = 服务端注入的 class_scope_ids",
                            rule="直接取 ctx.class_scope_ids，不从数据库猜、不从 query 读",
                            source_table="TrustedContext.class_scope_ids (session table)",
                            scope="本身即权限边界"),
                    _metric(name="M2_class_students", numerator=None,
                            denominator=None, rate=None,
                            status_definition="在册学生 = enrollments.role='student'",
                            rule="COUNT(enrollments) WHERE class_id IN scope AND role='student'",
                            source_table="enrollments", scope=scope),
                    _metric(name="class_task_count", numerator=len(task_rows),
                            denominator=None, rate=None,
                            status_definition="本班全部任务（含 draft/published/archived）",
                            rule="COUNT(published_tasks) WHERE class_id IN scope",
                            source_table="published_tasks", scope=scope),
                    _metric(name="class_published_count", numerator=len(published_rows),
                            denominator=None, rate=None,
                            status_definition="本班已发布任务",
                            rule="COUNT(published_tasks) WHERE class_id IN scope AND status='published'",
                            source_table="published_tasks", scope=scope),
                    _metric(name="M9_overdue", numerator=overdue,
                            denominator=None, rate=None,
                            status_definition="逾期 = deadline 非空 且 已过 且 status='published'",
                            rule="逐个任务按 UTC 比较 deadline；deadline 为空不算逾期",
                            source_table="published_tasks", scope=scope),
                ]
                out_classes.append({
                    "class_id": cid,
                    "aliases": ids,
                    "student_count": students,
                    "task_count": len(task_rows),
                    "published_count": len(published_rows),
                    "overdue_count": overdue,
                    # 只给脱敏 ID，且只用于"这班有哪些人"的核对，绝不含明文。
                    "student_hashes": [user_hash(u) for u in names],
                    "metrics": metrics,
                })

        return {
            "ok": True,
            "contract_version": CONTRACT_VERSION,
            "class_count": len(out_classes),
            "classes": out_classes,
            "verified_source": (VERIFIED_SOURCE_TABLE if review_available
                                else VERIFIED_SOURCE_UNAVAILABLE),
            "metrics": [
                _metric(name="M1_authorized_classes", numerator=len(class_ids),
                        denominator=None, rate=None,
                        status_definition="授权班级 = 服务端注入的 class_scope_ids",
                        rule="len(unique(canonical(c) for c in ctx.class_scope_ids))",
                        source_table="TrustedContext.class_scope_ids (session table)",
                        scope="本身即权限边界"),
            ],
        }

    # ==================================================================
    # GET /api/teacher/dashboard/tasks?class_id=
    # ==================================================================
    def tasks(self, ctx: TrustedContext, *, class_id: str = "", task_id: str = "",
              status: str = "", date_from: str = "", date_to: str = "") -> Dict[str, Any]:
        """任务列表 + 每任务完整指标。

        筛选参数只做**收窄**：class_id 必须在作用域内（否则 403），
        task_id 不存在 -> 404、跨班 -> 403，status 非法 -> 400。
        """
        class_ids = self._scope_ids(ctx, class_id)
        task_status = self._validate_task_status(status)
        lo, hi = self._validate_dates(date_from, date_to)
        now = datetime.now(timezone.utc)

        with self.Session() as s:
            rows = s.execute(select(PublishedTaskRow).where(
                PublishedTaskRow.class_id.in_(list(class_ids) or [""]))).scalars().all()

            # task_id 筛选：按业务 task_id 或 task_version_id 都能命中（页面
            # 两种标识都可能拿到）。显式给了却没命中 -> 404，绝不静默空列表。
            wanted_task = str(task_id or "").strip()
            if wanted_task:
                matched = [r for r in rows
                           if wanted_task in (str(r.task_id or ""),
                                              str(r.task_version_id or ""))]
                if not matched:
                    raise ContractError(
                        FailCode.FAIL_NOT_FOUND,
                        "unknown task_id in this teacher's scope: " + wanted_task,
                        detail={"task_id": wanted_task})
                rows = matched

            if task_status:
                rows = [r for r in rows if str(r.status or STATUS_PUBLISHED) == task_status]
            rows = [r for r in rows if self._in_date_range(r, lo, hi)]

            rows.sort(key=lambda r: (r.published_at or r.created_at or "", r.id or 0),
                      reverse=True)
            out_tasks = [self._task_metrics(s, task_row=r, class_ids=class_ids, now=now)
                         for r in rows]

            # 列表级汇总：只汇总**本响应里出现的任务**，便于页面显示"共 N 个任务"。
            totals = {
                "task_count": len(out_tasks),
                "total_students": max([t["total_students"] for t in out_tasks], default=0),
                "claimed_count": sum(t["claimed_count"] for t in out_tasks),
                "in_progress_count": sum(t["in_progress_count"] for t in out_tasks),
                "submitted_count": sum(t["submitted_count"] for t in out_tasks),
                "verified_count": sum(t["verified_count"] for t in out_tasks),
                "rejected_count": sum(t["rejected_count"] for t in out_tasks),
                "reviewed_count": sum(t["reviewed_count"] for t in out_tasks),
                "completed_count": sum(t["completed_count"] for t in out_tasks),
                "overdue_count": sum(1 for t in out_tasks if t["is_overdue"]),
                # 有几个任务出现"分子 > 分母"的数据不一致，页面据此提示教师。
                "inconsistent_task_count": sum(
                    1 for t in out_tasks if t["data_inconsistent"]),
            }
            # 没有任务时也要如实探测一次，避免空列表把 not_available 掩盖成可用。
            if out_tasks:
                verified_source = (VERIFIED_SOURCE_TABLE
                                   if all(t["verified_source"] == VERIFIED_SOURCE_TABLE
                                          for t in out_tasks)
                                   else VERIFIED_SOURCE_UNAVAILABLE)
            else:
                verified_source = (VERIFIED_SOURCE_TABLE
                                   if self._review_table(s) is not None
                                   else VERIFIED_SOURCE_UNAVAILABLE)

        return {
            "ok": True,
            "contract_version": CONTRACT_VERSION,
            "filters": {"class_id": class_id, "task_id": task_id, "status": status,
                        "date_from": date_from, "date_to": date_to},
            "verified_source": verified_source,
            "totals": totals,
            "tasks": out_tasks,
            "metrics": [
                _metric(name="M4_claim_rate", numerator=totals["claimed_count"],
                        denominator=totals["total_students"], rate=None,
                        status_definition="已领取 / 应参与学生数",
                        rule="逐任务计算后按任务汇总；跨任务相加仅用于展示，不作为率的分母",
                        source_table="task_claims / enrollments",
                        scope=_scope_text(class_ids)),
                _metric(name="M8_completion_rate", numerator=totals["completed_count"],
                        denominator=totals["total_students"], rate=None,
                        status_definition="完成 = 学生已提交（核验不是完成条件）",
                        rule="逐任务 round((已提交 ∪ 已核验) * 100 / 应参与)；绝不与领取率混用",
                        source_table="task_claims / task_review_records / enrollments",
                        scope=_scope_text(class_ids)),
                _metric(name="M9_overdue", numerator=totals["overdue_count"],
                        denominator=None, rate=None,
                        status_definition="逾期 = deadline 非空 且 已过 且 status='published'",
                        rule="deadline 为空不算逾期；UTC 比较",
                        source_table="published_tasks", scope=_scope_text(class_ids)),
            ],
        }

    # ==================================================================
    # GET /api/teacher/dashboard/tasks/{task_id}
    # ==================================================================
    def task_detail(self, ctx: TrustedContext, task_id: str, *,
                    class_id: str = "") -> Dict[str, Any]:
        """单任务明细：指标 + 每个领取者的脱敏明细。

        顺序是刻意的：**先存在性(404)，再权限(403)** —— 不存在的东西对任何
        人都应是 404；存在但跨班才 403。
        """
        self._require_teacher(ctx)
        wanted = str(task_id or "").strip()
        if not wanted:
            raise ContractError(FailCode.FAIL_NOT_FOUND, "task_id is required")

        with self.Session() as s:
            row = s.execute(select(PublishedTaskRow).where(
                PublishedTaskRow.task_id == wanted)).scalars().first()
            if row is None:
                # 也允许用 task_version_id 查询（页面可能只拿到版本号）。
                row = s.execute(select(PublishedTaskRow).where(
                    PublishedTaskRow.task_version_id == wanted)).scalars().first()
            if row is None:
                raise ContractError(FailCode.FAIL_NOT_FOUND,
                                    "unknown task_id: " + wanted,
                                    detail={"task_id": wanted})

            # 权限：任务所属班必须在教师作用域内，跨班 403（绝不 404）。
            if not ctx.has_class(row.class_id or ""):
                raise ContractError(
                    FailCode.FAIL_AUTHZ,
                    "this task belongs to a class outside the teacher's scope",
                    detail={"task_id": wanted, "class_id": str(row.class_id or "")})
            # 显式传了 class_id 时，还必须与本任务班级一致。
            if class_id and canonical(class_id) != canonical(str(row.class_id or "")):
                raise ContractError(
                    FailCode.FAIL_AUTHZ,
                    "class_id does not match the task's class",
                    detail={"class_id": class_id, "task_class_id": str(row.class_id or "")})

            class_ids = (expand(canonical(str(row.class_id or "")))
                         or [str(row.class_id or "")])
            detail = self._task_metrics(s, task_row=row, class_ids=class_ids)
            detail["students"] = self._task_student_rows(s, task_row=row)
            detail["scope_class_ids"] = class_ids

        return {
            "ok": True,
            "contract_version": CONTRACT_VERSION,
            "task": detail,
            "metrics": detail["metrics"],
        }

    def _task_student_rows(self, session: Session,
                           *, task_row: PublishedTaskRow) -> List[Dict[str, Any]]:
        """任务下每个领取者的脱敏明细（用于明细页表格）。"""
        tv = str(task_row.task_version_id or "")
        total_steps = len(_task_steps(task_row))
        claims = session.execute(select(TaskClaimRow).where(
            TaskClaimRow.task_version_id == tv)).scalars().all()
        claim_ids = [c.claim_id for c in claims]
        review = self._review_counts(session, claim_ids)
        verdict_by_claim = self._verdict_map(session, claim_ids)

        out: List[Dict[str, Any]] = []
        for c in claims:
            done_nos = session.execute(select(TrainingProgressEventRow.step_no).where(
                TrainingProgressEventRow.training_run_id == c.training_run_id,
                TrainingProgressEventRow.event == STEP_DONE_EVENT)).scalars().all()
            summary = compute_progress_summary(
                task_version_id=tv, training_run_id=c.training_run_id,
                claim_status=c.status, total_steps=total_steps,
                completed_step_nos=[int(x) for x in done_nos])
            out.append({
                "claim_id": c.claim_id,
                # 契约 §1：只给 sha256 前 12 位，绝不给明文 user_id。
                "user_hash": user_hash(c.user_id),
                "status": str(c.status or ""),
                "claimed_at": str(c.claimed_at or ""),
                "submitted_at": str(c.submitted_at or ""),
                "completed_steps": summary["completed_steps"],
                "total_steps": summary["total_steps"],
                "percent": summary["percent"],
                "progress_text": summary["progress_text"],
                "verified": verdict_by_claim.get(c.claim_id) == VERDICT_VERIFIED,
                "verdict": verdict_by_claim.get(c.claim_id, ""),
                "verified_source": (VERIFIED_SOURCE_TABLE if review["available"]
                                    else VERIFIED_SOURCE_UNAVAILABLE),
            })
        out.sort(key=lambda r: (r["claimed_at"], r["claim_id"]), reverse=True)
        return out

    # ==================================================================
    # GET /api/teacher/dashboard/pending?class_id=
    # ==================================================================
    def pending(self, ctx: TrustedContext, *, class_id: str = "", task_id: str = "",
                date_from: str = "", date_to: str = "",
                limit: int = PENDING_DEFAULT_LIMIT) -> Dict[str, Any]:
        """M10 待核验训练记录：status='submitted' 且**尚无任何核验行**。

        "尚无核验行"用 claim_id NOT IN (SELECT claim_id FROM task_review_records)
        表达。表不存在时（Agent B 未合入），所有已提交记录都是"待核验"，
        这是**事实**而非猜测：确实没有任何核验发生。
        """
        class_ids = self._scope_ids(ctx, class_id)
        lo, hi = self._validate_dates(date_from, date_to)
        cap = max(int(limit or PENDING_DEFAULT_LIMIT), 0)

        with self.Session() as s:
            tasks = s.execute(select(PublishedTaskRow).where(
                PublishedTaskRow.class_id.in_(list(class_ids) or [""]))).scalars().all()
            wanted_task = str(task_id or "").strip()
            if wanted_task:
                tasks = [t for t in tasks
                         if wanted_task in (str(t.task_id or ""),
                                            str(t.task_version_id or ""))]
                if not tasks:
                    raise ContractError(
                        FailCode.FAIL_NOT_FOUND,
                        "unknown task_id in this teacher's scope: " + wanted_task,
                        detail={"task_id": wanted_task})
            tasks = [t for t in tasks if self._in_date_range(t, lo, hi)]
            tv_to_task = {str(t.task_version_id or ""): t for t in tasks}

            claims = s.execute(select(TaskClaimRow).where(
                TaskClaimRow.task_version_id.in_(list(tv_to_task.keys()) or [""]),
                TaskClaimRow.status == CLAIM_SUBMITTED)).scalars().all()
            # 去重：同一 claim_id 只出现一次（防脏数据重复行）。
            claims = list({c.claim_id: c for c in claims}.values())
            review = self._review_counts(s, [c.claim_id for c in claims])
            reviewed_ids = set(review.get("reviewed_claim_ids") or set())

            rows: List[Dict[str, Any]] = []
            for c in claims:
                if c.claim_id in reviewed_ids:
                    continue  # 已有核验行 -> 不再是"待核验"
                task_row = tv_to_task.get(str(c.task_version_id or ""))
                rows.append({
                    "claim_id": c.claim_id,
                    "task_version_id": str(c.task_version_id or ""),
                    "task_id": str((task_row.task_id if task_row else "") or ""),
                    "task_title": str((task_row.title or task_row.goal) if task_row else ""),
                    "class_id": str(c.class_id or ""),
                    "user_hash": user_hash(c.user_id),
                    "status": str(c.status or ""),
                    "submitted_at": str(c.submitted_at or ""),
                    "claimed_at": str(c.claimed_at or ""),
                })
            rows.sort(key=lambda r: (r["submitted_at"], r["claim_id"]), reverse=True)
            total = len(rows)
            truncated = cap > 0 and total > cap
            if cap > 0:
                rows = rows[:cap]

        scope = _scope_text(class_ids)
        return {
            "ok": True,
            "contract_version": CONTRACT_VERSION,
            "verified_source": (VERIFIED_SOURCE_TABLE if review["available"]
                                else VERIFIED_SOURCE_UNAVAILABLE),
            "total": total,
            "returned": len(rows),
            "truncated": truncated,
            "limit": cap,
            "records": rows,
            "metrics": [
                _metric(name="M10_pending_review", numerator=total, denominator=None,
                        rate=None,
                        status_definition="已提交且尚无任何核验行",
                        rule="COUNT(task_claims) WHERE status='submitted' AND "
                             "claim_id NOT IN (SELECT claim_id FROM task_review_records)"
                             + ("" if review["available"]
                                else "；task_review_records 不存在 -> 全部已提交记录均为待核验，"
                                     "verified_source=not_available"),
                        source_table=("task_claims LEFT JOIN task_review_records"
                                      if review["available"]
                                      else "task_claims(task_review_records unavailable)"),
                        scope=scope),
                _metric(name="M6_submitted", numerator=total, denominator=None, rate=None,
                        status_definition="submitted = 已提交待核验",
                        rule="本班已提交 claim 总数（含已核验的），用于核对待核验口径",
                        source_table="task_claims", scope=scope),
            ],
        }

    # ==================================================================
    # GET /api/teacher/dashboard/students/{user_hash}?class_id=
    # ==================================================================
    def student(self, ctx: TrustedContext, user_hash_value: str, *,
                class_id: str = "") -> Dict[str, Any]:
        """学生个人进度与历史（复用 compute_progress_summary，唯一进度实现）。

        user_hash 是 sha256[:12]，不是明文学号。反查方式：把作用域内
        enrollments 的 user_id 逐个 hash 后比对 —— 绝不接受明文 user_id 入参，
        也绝不返回明文。
        """
        class_ids = self._scope_ids(ctx, class_id)
        target = str(user_hash_value or "").strip()
        if not target:
            raise ContractError(FailCode.FAIL_NOT_FOUND, "user_hash is required")

        with self.Session() as s:
            # 只在**本班在册学生**里反查 hash，因此跨班的学生天然查不到（404），
            # 无法用 hash 探测器枚举别的班。这是有意的最小暴露面。
            enrolled = s.execute(select(EnrollmentRow.user_id).where(
                EnrollmentRow.class_id.in_(list(class_ids) or [""]),
                EnrollmentRow.role == "student")).scalars().all()
            matched_user_id = ""
            for uid in enrolled:
                if user_hash(uid) == target:
                    matched_user_id = str(uid)
                    break
            if not matched_user_id:
                raise ContractError(
                    FailCode.FAIL_NOT_FOUND,
                    "unknown user_hash in this teacher's class scope",
                    detail={"user_hash": target})

            claims = s.execute(select(TaskClaimRow).where(
                TaskClaimRow.user_id == matched_user_id).order_by(
                TaskClaimRow.claimed_at)).scalars().all()

            scope_classes = {canonical(x) for x in class_ids}
            history: List[Dict[str, Any]] = []
            for c in claims:
                # 只在作用域内的任务才显示（教师看不到别班任务的历史）。
                task_row = s.execute(select(PublishedTaskRow).where(
                    PublishedTaskRow.task_version_id == c.task_version_id)).scalars().first()
                if task_row is None:
                    continue
                if canonical(str(task_row.class_id or "")) not in scope_classes:
                    continue
                total_steps = len(_task_steps(task_row))
                done_nos = s.execute(select(TrainingProgressEventRow.step_no).where(
                    TrainingProgressEventRow.training_run_id == c.training_run_id,
                    TrainingProgressEventRow.event == STEP_DONE_EVENT)).scalars().all()
                summary = compute_progress_summary(
                    task_version_id=c.task_version_id,
                    training_run_id=c.training_run_id,
                    claim_status=c.status, total_steps=total_steps,
                    completed_step_nos=[int(x) for x in done_nos])
                verdict = self._verdict_map(s, [c.claim_id]).get(c.claim_id, "")
                history.append({
                    "claim_id": c.claim_id,
                    "task_version_id": str(c.task_version_id or ""),
                    "task_id": str(task_row.task_id or ""),
                    "task_title": str(task_row.title or task_row.goal or ""),
                    "status": str(c.status or ""),
                    "claimed_at": str(c.claimed_at or ""),
                    "submitted_at": str(c.submitted_at or ""),
                    "total_steps": summary["total_steps"],
                    "completed_steps": summary["completed_steps"],
                    "current_step": summary["current_step"],
                    "percent": summary["percent"],
                    "progress_text": summary["progress_text"],
                    "verdict": verdict,
                    "verified": verdict == VERDICT_VERIFIED,
                })
            review_available = self._review_table(s) is not None

        claimed_total = len(history)
        submitted_total = sum(1 for h in history if h["status"] == CLAIM_SUBMITTED)
        verified_total = sum(1 for h in history if h["verified"])
        scope = _scope_text(class_ids)
        # 该生的个人汇总率以"该生领取过的任务数"为分母 —— 这与班级口径
        # （分母=在册学生数）是**不同的问题**，因此在 metrics 里如实写明，
        # 不冒充班级完成率。
        return {
            "ok": True,
            "contract_version": CONTRACT_VERSION,
            "user_hash": target,
            "class_id": (canonical(class_id) if class_id
                         else (class_ids[0] if class_ids else "")),
            "scope_class_ids": class_ids,
            "verified_source": (VERIFIED_SOURCE_TABLE if review_available
                                else VERIFIED_SOURCE_UNAVAILABLE),
            "summary": {
                "task_count": claimed_total,
                "submitted_count": submitted_total,
                "verified_count": verified_total,
            },
            "history": history,
            "metrics": [
                _metric(name="M11_student_progress", numerator=None, denominator=None,
                        rate=None,
                        status_definition="completed_steps = 该 run 下 event='step_done' 的 DISTINCT step_no 数",
                        rule="复用 src/tasks/progress.compute_progress_summary（唯一实现）；"
                             "percent = completed * 100 // total（向下取整）；越界 step_no 丢弃",
                        source_table="training_progress_events / published_tasks.steps_json",
                        scope=scope),
                _metric(name="student_task_count", numerator=claimed_total,
                        denominator=None, rate=None,
                        status_definition="该生在作用域内领取过的任务数",
                        rule="COUNT(task_claims) WHERE user_id=<该生> AND 任务班级在作用域内",
                        source_table="task_claims", scope=scope),
                _metric(name="student_verified_count", numerator=verified_total,
                        denominator=submitted_total,
                        rate=_ratio_pct(verified_total, submitted_total),
                        status_definition="已核验通过 = task_review_records.verdict='verified'",
                        rule="COUNT(verdict='verified') / COUNT(该生已提交任务)；"
                             "分母是该生提交数，不是班级学生数"
                             + ("" if review_available
                                else "；task_review_records 不存在 -> 0"),
                        source_table=("task_review_records" if review_available
                                      else "task_review_records(unavailable)"),
                        scope=scope),
            ],
        }

    # ==================================================================
    # 参数校验
    # ==================================================================
    @staticmethod
    def _validate_task_status(status: str) -> str:
        """status 非法 -> 400 FAIL_SCHEMA（契约 §4）。"""
        s = str(status or "").strip()
        if not s:
            return ""
        if s not in TASK_STATUSES:
            raise ContractError(
                FailCode.FAIL_SCHEMA,
                "unknown status filter; allowed: " + ", ".join(TASK_STATUSES),
                detail={"status": s, "allowed": list(TASK_STATUSES)})
        return s

    @staticmethod
    def _validate_dates(date_from: str,
                        date_to: str) -> Tuple[Optional[date], Optional[date]]:
        """日期区间校验：非法格式 -> 400；from > to -> 400。"""
        has_from = bool(str(date_from or "").strip())
        has_to = bool(str(date_to or "").strip())
        lo = parse_iso_date(date_from) if has_from else None
        hi = parse_iso_date(date_to) if has_to else None
        if has_from and lo is None:
            raise ContractError(FailCode.FAIL_SCHEMA,
                                "date_from must be an ISO date (YYYY-MM-DD)",
                                detail={"date_from": date_from})
        if has_to and hi is None:
            raise ContractError(FailCode.FAIL_SCHEMA,
                                "date_to must be an ISO date (YYYY-MM-DD)",
                                detail={"date_to": date_to})
        if lo and hi and lo > hi:
            raise ContractError(FailCode.FAIL_SCHEMA,
                                "date_from must not be later than date_to",
                                detail={"date_from": date_from, "date_to": date_to})
        return lo, hi

    @staticmethod
    def _in_date_range(task_row: PublishedTaskRow,
                       lo: Optional[date], hi: Optional[date]) -> bool:
        """任务是否落在日期区间内（按 published_at，缺失回退 created_at）。

        区间**含端点**；解析不出的时间按"不在区间内"处理（筛选不猜）。
        """
        if lo is None and hi is None:
            return True
        dt = parse_utc(task_row.published_at or task_row.created_at)
        if dt is None:
            return False
        d = dt.date()
        if lo is not None and d < lo:
            return False
        if hi is not None and d > hi:
            return False
        return True
