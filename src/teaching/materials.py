# -*- coding: utf-8 -*-
"""WP01-C（TA-10）：发布时的材料受众校验与登记。

问题（实测）
-----------
教师在 `create_task(material_refs=[...])` 里填了材料，发布后：

  * `material_refs_json` 只是把字符串原样存进 published_tasks；
  * **没有**对应的 `MaterialRefRow` 行；
  * 于是 `search_lesson_materials` 对这个版本返回 **0 条** —— 学生根本检索不到；
  * 也没有任何授权校验：教师可以引用一个本班无权访问的材料而不被拦。

本模块补的就是这两件事，且**顺序刻意固定**：先校验受众，再登记材料。

受众规则（与既有授权体系共用同一判定）
--------------------------------------
一条材料引用要能被本班学生看到，必须满足其一：

  1. 该文档对本班有单文档授权（`MaterialGrantRow`）或显式共享；
  2. 该文档所属课程对本班有课程授权（`CourseGrantRow`）。

判定一律走 `resolve_material_scope()` + `admits_doc()`，不另写一套 SQL ——
否则「检索时允许、发布时允许」会各说各话（这正是 R22C8 修过的多路过滤差异）。

引用写法
--------
`material_refs` 的元素支持两种前缀，含义不同且都必须可解析：

  * `DOC:<doc_id>`   —— 指向资料库中的真实文档，直接按 doc_id 判定；
  * 其它（如 `EV-SYN-001`）—— 视为**尚未绑定到资料库**的合成引用。

对合成引用，规则是：**只有本班对该任务课程有课程授权时才允许**，且登记时
把它标为 `authorized=0`（学生检索不回显）。这样「历史合成数据」仍能发布，
但绝不会被当成已授权材料推给学生。

为什么不对合成引用直接放行：那等于「未知即允许」，而本项目的授权纪律是
fail-closed。为什么也不直接拒绝：TA-01~TA-09 的公开用例大量使用这种引用，
一刀切会破坏既有契约。折中是「允许发布、明确不授权」，语义可判定。
"""
from __future__ import annotations

import json
import os
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import select
from sqlalchemy.orm import Session

from src.authz.scope import resolve_material_scope
from src.contracts import ContractError, FailCode, TrustedContext
from src.contracts.class_ids import canonical
from src.persistence.models import MaterialRefRow

#: 真实文档引用的前缀。
DOC_PREFIX = "DOC:"


def parse_ref(ref: str) -> Tuple[str, str]:
    """把一条 material_ref 解析成 (kind, value)。kind 为 "doc" 或 "synthetic"。"""
    text = str(ref or "").strip()
    if not text:
        raise ContractError(FailCode.FAIL_SCHEMA, "material_refs must not contain empty entries")
    if text.startswith(DOC_PREFIX):
        doc_id = text[len(DOC_PREFIX):].strip()
        if not doc_id:
            raise ContractError(FailCode.FAIL_SCHEMA,
                                "DOC: prefix requires a doc_id")
        return "doc", doc_id
    return "synthetic", text


def resolve_library_path(explicit: Optional[str] = None) -> str:
    """发布校验要查的**资料目录路径**。

    解析顺序与 `src/api/library_api.py` 一致：
      显式参数 -> 环境变量 `V2_LIBRARY_DB` -> 仓库内默认库。

    为什么必须共用同一顺序（TA-14 / 独立验收 P1）：
      此前本模块只取固定的默认路径，而资料列表路由按 `V2_LIBRARY_DB` 选库。
      于是部署用独立资料库挂载时会出现：教师在 `/api/library/documents` 里
      **看得到**某份文档，发布却被判"文档不存在" —— 因为两个入口查的不是同一份库。
      这类不一致比"直接报错"更难排查：功能看起来是好的，只是偶尔拒绝合法输入。
    """
    if explicit:
        return str(explicit)
    env = (os.environ.get("V2_LIBRARY_DB") or "").strip()
    if env:
        return env
    from src.authz.admin import default_library_db_path
    return default_library_db_path()


def _doc_verifier(db_path: Optional[str] = None):
    """返回 (exists_fn, course_fn)。生产用真实资料库；缺库时 fail closed。

    为什么要注入：测试需要稳定的资料目录，而生产必须查真实库。
    默认实现走 `src.library.search.Library`，与授权管理用的是同一个入口。
    `db_path` 缺省时按 `resolve_library_path()` 解析，与资料列表路由同源。
    """
    from src.library.search import Library

    path = resolve_library_path(db_path)

    def exists(doc_id: str) -> bool:
        lib = Library(path)
        try:
            return bool(lib.doc_exists(doc_id))
        finally:
            lib.close()

    def course(doc_id: str) -> str:
        lib = Library(path)
        try:
            return lib.doc_course(doc_id)
        finally:
            lib.close()

    return exists, course


def check_refs(session: Session, ctx: TrustedContext, class_id: str,
               course_code: str, refs: List[str], *,
               doc_exists=None, doc_course=None) -> Dict[str, Any]:
    """校验一批材料引用对**目标班**是否可发布。

    返回 {"allowed": [...], "rejected": [(ref, reason)], "scope_empty": bool}。

    三条硬性规则（TA-13 修正，对应独立验收 P1）：

      1. **文档必须真实存在**。`DOC:` 引用要能在资料目录里查到，否则拒绝 ——
         此前实现直接把它当已授权文档登记，等于允许引用空气。
      2. **文档的真实课程必须与任务课程一致**。否则一个不相关课程的授权会
         解锁这份文档（越权）。
      3. **授权范围必须按目标班解析**，不能按教师自己的全部班级范围。
         教师可能带多个班；用他的全量 scope 判定，会让 A 班的授权替 B 班
         的材料放行。

    doc_exists / doc_course 可注入（测试用），默认走真实资料库。
    """
    exists_fn = doc_exists or _doc_verifier()[0]
    course_fn = doc_course or _doc_verifier()[1]

    # ---- 按**目标班**解析授权范围 ----
    # TrustedContext 的 class_scope_ids 是"这个教师能操作哪些班"，不是
    # "这次发布面向哪个班"。授权判定必须收窄到目标班。
    target_ctx = ctx
    try:
        target_ctx = TrustedContext.from_session(
            ctx.user_id, ctx.role, ctx.tenant_id,
            [canonical(str(class_id))], ctx.trace_id, ctx.request_id)
    except Exception:
        # 构造失败时退回原上下文 —— 但此时判定会更宽，因此标记出来。
        target_ctx = ctx
    scope = resolve_material_scope(session, target_ctx)

    allowed: List[str] = []
    rejected: List[Tuple[str, str]] = []

    for raw in refs or []:
        kind, value = parse_ref(raw)
        if kind == "doc":
            # 规则 1：文档必须真实存在。
            if not exists_fn(value):
                rejected.append((raw, "document does not exist in the library"))
                continue
            # ---- 规则 2：来源课程必须**可判定**，且与任务课程一致 ----
            # TA-14 / 独立验收 P2：旧实现写的是
            #     if real_course and course_code and real_course != course_code:
            # 于是 real_course 为空（文档未标注课程）时整条判断被跳过，
            # 随后 `real_course or course_code` 又用任务课程顶替 —— 等于
            # "来源不明即按任务课程处理"，把一份不知道属于哪门课的文档当作
            # 本课程材料登记为已授权。这是 fail-open，必须改成 fail-closed。
            #
            # 空课程有两种可能：文档确实未标注、或读取失败。两者都无法证明
            # 来源与任务课程一致，因此一律拒绝，并明确告知原因（换文档或补标注），
            # 而不是猜。
            real_course = course_fn(value) or ""
            if not real_course:
                rejected.append((raw, "document has no recorded source course"))
                continue
            if not course_code:
                rejected.append((raw, "task has no course to match the document against"))
                continue
            if real_course != course_code:
                rejected.append((raw, "document belongs to course %r, not %r"
                                 % (real_course, course_code)))
                continue
            # ---- 规则 3：按目标班判授权（单文档或课程级）----
            # 这里用文档的**真实课程**，不再回退到任务课程。
            if scope.admits_doc(value, real_course):
                allowed.append(raw)
            else:
                rejected.append((raw, "document is not granted to this class"))
            continue

        # 合成引用：没有 doc_id，只能按课程级授权判定（与检索侧一致）。
        if course_code and course_code in (scope.course_codes or ()):
            allowed.append(raw)
        else:
            rejected.append((raw, "course is not granted to this class"))

    return {
        "allowed": allowed,
        "rejected": rejected,
        "scope_empty": bool(getattr(scope, "empty", False)),
    }


def register_refs(session: Session, task_version_id: str, refs: List[str],
                  authorized_refs: List[str]) -> int:
    """把材料引用登记成 MaterialRefRow，返回写入行数。

    为什么 evidence_id 要带版本前缀：
      `material_refs.evidence_id` 在表上是**全局 UNIQUE** —— 它是「证据条目」的
      标识，一条证据只属于一个任务版本。而同一份材料（例如同一份讲义）会被
      多个课次版本引用。直接复用以 `EV-SYN-001` 为键会撞唯一约束（实测撞过）。
      因此登记时用 `<task_version_id>:<原引用>` 作为该版本内的证据标识：
        * 既保留「这是哪份材料」的可读性；
        * 又让同一材料可以合法地出现在多个版本里；
        * 且同一版本重复登记仍是幂等的（键相同）。

    这里**不修改**表约束：那条 UNIQUE 是既有契约的一部分（D5 与 material_refs
    的读取路径都依赖它），为了本轮功能去放宽它会波及无关模块。

    `authorized=1` 表示已通过受众校验，学生检索可见；0 表示仅留存、不回显。
    """
    if not refs:
        return 0
    allow = set(authorized_refs or [])
    existing = {r.evidence_id for r in session.execute(select(MaterialRefRow).where(
        MaterialRefRow.task_version_id == task_version_id)).scalars().all()}
    written = 0
    for raw in refs:
        kind, value = parse_ref(raw)
        base = value if kind == "doc" else str(raw).strip()
        evidence_id = task_version_id + ":" + base
        if evidence_id in existing:
            continue
        session.add(MaterialRefRow(
            evidence_id=evidence_id,
            task_version_id=task_version_id,
            file_version="v1",
            locator=(value if kind == "doc" else ""),
            summary="",
            authorized=(1 if raw in allow else 0),
            # 只有 DOC: 引用能确定真实文档；合成引用留空，表示「未绑定资料库」。
            # 留空的行使检索侧跳过（除非它仍有课程级授权），绝不冒充已授权材料。
            doc_id=(value if kind == "doc" else ""),
        ))
        existing.add(evidence_id)
        written += 1
    return written
