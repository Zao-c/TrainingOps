# -*- coding: utf-8 -*-
"""V2-R22C7-W6-2：两层授权闸门（从 library_service.py 原样平移）。

本模块回答的是"**这次检索允不允许发生**"，在打开数据库之前决定。

两层闸门（缺一不可）
--------------------
**第 1 层 · 班级层白名单**（`layer1_decide`）
  优先问真实发布记录 published_tasks：
    * 已发布给本班        -> `real_publish`（放行）
    * 已发布给**别班**    -> FAIL_AUTHZ（403，绝不回退合成白名单）
    * 注册表不可用        -> 标记 `registry_unavailable`，交给第 2 层拒绝
    * 确定查无此版本      -> 回退既有合成白名单（历史兼容语义）

  ★ 关键区分：`None`（注册表坏了/没配）与 `frozenset()`（确定没有这一行）
    **语义完全不同**。前者必须 fail closed，后者才允许回退合成白名单。
    把两者混为一谈，就等于用一份陈旧名单给"查不到"放行。

**第 2 层 · 发布资格**（`authorize_published`）
  只在「课次绑定问答 + 闸门开启」时生效：task_version 必须能在
  published_tasks 找到**属于本 ctx 班级**的发布行，否则 FAIL_NOT_FOUND。

  为什么未发布用 FAIL_NOT_FOUND 而不是 FAIL_AUTHZ：工具层
  search_lesson_materials 对未发布/不存在的 id 就是 404。两条路径口径必须
  一致，否则同一个 id 在 RAG 与工具上给出不同结论——那正是 D6 的分叉本身。

状态由调用方持有
----------------
本模块**不持有状态**：观测字段（`last_layer1_check` / `last_publish_check`）
写在传入的 `svc` 上，读取的 `ctx` / `_allowed_task_versions` /
`require_published_task` / `_published_tasks` 也都来自 `svc`。
这样既有测试引用的 `svc.last_layer1_check` 语义完全不变。
"""
from __future__ import annotations

from typing import Any, Dict

from src.contracts.enums import FailCode
from src.contracts.errors import ContractError

def layer1_decide(svc, task_version_id: str) -> str:
    """决定第 1 层结论，并写入 last_layer1_check（可观测）。

    返回 'not_lesson_bound' / 'real_publish' / 'synthetic_fallback' / 'denied'。

    ★ L1 根因（Lead 实测确认）：修复前第 1 层的白名单来自
      CourseRAGService(build_syn_index(), ctx).derive_allowed_task_versions()，
      即**合成语料注册关系**（实测 C1 只有 TV-SYN-001）。于是教师真实发布
      的 TV-<hash> 在第 1 层就被 FAIL_AUTHZ 拦下，第 2 层发布闸门
      **一次都没被调用**（publish_check=None）。这是比"读错库"更深的根因：
      即使把注册表数据源统一到核心库，新任务仍然进不来。

    修复口径（Lead 裁决 Q1，三条硬约束）：
      a) 真实发布记录命中且属于 ctx 班级 -> 放行（新任务走这条）
      b) 真实记录存在但属于**别班** -> FAIL_AUTHZ，**绝不回退**合成白名单
         （否则跨班会因"回退"意外通过 = 安全倒退）
      c) 真实记录**不可用**（None）-> 按不可用 fail closed，**不回退**
         （只有"确定查无此版本"即 frozenset() 空集时才回退合成白名单）

    为什么 c) 要区分 None 与 frozenset()：
      None 表示"注册表坏了/没配"，此时回退合成白名单等于用一份**陈旧且
      不完整**的名单放行，正是「未配置是最危险的情况」所禁止的。
      frozenset() 表示"注册表好、确实没有这一行"，此时合成白名单是
      既有的兼容语义（TV-SYN-001 等合成课次本来就没有真实发布行）。
    """
    from src.rag.service import (QUESTION_SCOPE_LESSON_BOUND,
                                 classify_question_scope)
    if classify_question_scope(task_version_id) != QUESTION_SCOPE_LESSON_BOUND:
        svc.last_layer1_check = {
            "task_version_id": str(task_version_id or ""),
            "question_scope": "course_knowledge",
            "decision": "not_lesson_bound",
            "enforced": False,
            "note": "普通课程知识问答不绑定课次，第 1 层不适用",
        }
        return "not_lesson_bound"

    # ---- 闸门显式关闭时：第 1 层回到**既有合成白名单**口径 ----
    #
    # 为什么必须这样（既有回归锁，实测 28 条测试因此转红后修正）：
    #   大量既有测试直接构造 RealLibraryRAGService(ctx, db_path=迷你库)，
    #   require_published_task 取默认值 False，而迷你库**没有** published_tasks
    #   表。若此时仍去问注册表，会得到 None（不可用）-> fail closed ->
    #   把「这条路径本就不承担发布契约」误判成「注册表坏了」，既有测试全红。
    #
    # 语义依据：闸门关闭意味着**不承担任务发布契约**（与 D6 时期的
    # GATE_DISABLED_BY_SERVER_CONFIG 口径一致）。既然不承担，第 1 层就应
    # 保持改造前的判定：只看合成语料注册关系，逐字节不变。
    # 这不是放宽 —— 闸门关闭的路径本来就不做发布核实，且会被如实标注。
    # 生产装配写死 require_published_task=True（src/rag/source.py），
    # 因此生产链路永远走下面的真实发布记录分支。
    if not svc.require_published_task:
        if task_version_id in svc._allowed_task_versions:
            svc.last_layer1_check = {
                "task_version_id": str(task_version_id),
                "question_scope": "lesson_bound",
                "decision": "synthetic_fallback",
                "enforced": False,
                "reason": "GATE_DISABLED_BY_SERVER_CONFIG",
                "note": "闸门显式关闭：不承担发布契约，第1层沿用既有合成白名单",
            }
            return "synthetic_fallback"
        svc.last_layer1_check = {
            "task_version_id": str(task_version_id),
            "question_scope": "lesson_bound",
            "decision": "denied",
            "enforced": False,
            "reason": "NOT_IN_SYNTHETIC_ALLOWLIST",
            "derived_allowed": sorted(svc._allowed_task_versions),
        }
        raise ContractError(
            FailCode.FAIL_AUTHZ,
            "task_version_id 不在 class_scope_ids 推导的白名单内: " + str(task_version_id),
            detail={"task_version_id": task_version_id,
                    "publish_registry": "not_consulted",
                    "reason": "NOT_IN_SYNTHETIC_ALLOWLIST",
                    "class_scope_ids": list(svc.ctx.class_scope_ids),
                    "derived_allowed": sorted(svc._allowed_task_versions)},
        )

    # ---- 闸门开启：优先问真实发布记录（a / b / c 三条都在这里判定）----
    published = svc._published_tasks.published_classes(task_version_id)
    registry_info = registry_diagnosis(svc)

    if published is None:
        # (c) 注册表不可用 -> fail closed，**绝不**回退合成白名单。
        #
        # ★ 为什么这里**不**直接抛 FAIL_AUTHZ（既有契约回归锁）：
        #   「注册表不可用」不是授权结论，而是**无法核实**。既有 D6 契约
        #   （tests/unit/test_delivery01_d6d7_publish_gate.py::
        #   test_missing_publish_table_fails_closed）要求它返回
        #   FAIL_NOT_FOUND（404，"无法核实"），与工具层口径同源。
        #   若第 1 层抢先用 FAIL_AUTHZ 抛错，就把"服务配置问题"误报成
        #   "你无权访问"——那是另一种口径分叉。
        #   所以这里只**记录**结论并交给第 2 层，由 _authorize_published
        #   统一抛 FAIL_NOT_FOUND（detail 带 publish_registry=unavailable）。
        #   仍然**不回退**合成白名单：decision 不是 synthetic_fallback，
        #   第 2 层会立刻拒绝，绝不放行。
        svc.last_layer1_check = {
            "task_version_id": str(task_version_id),
            "question_scope": "lesson_bound",
            "decision": "registry_unavailable",
            "enforced": True,
            "reason": "PUBLISH_REGISTRY_UNAVAILABLE",
            "registry": registry_info,
            "note": "注册表不可用时不回退合成白名单；由第 2 层以 FAIL_NOT_FOUND 拒绝",
        }
        return "registry_unavailable"

    if published:
        # (a) 已发布：属于本班 -> 放行；属于别班 -> FAIL_AUTHZ（不退化 404）。
        if any(svc.ctx.has_class(cl) for cl in published):
            svc.last_layer1_check = {
                "task_version_id": str(task_version_id),
                "question_scope": "lesson_bound",
                "decision": "real_publish",
                "enforced": True,
                "published_classes": sorted(published),
                "registry": registry_info,
                "note": "真实发布记录命中且属于本 ctx 班级",
            }
            return "real_publish"
        # (b) 已发布给别班 -> 明确 403，**绝不**回退合成白名单放行。
        svc.last_layer1_check = {
            "task_version_id": str(task_version_id),
            "question_scope": "lesson_bound",
            "decision": "denied",
            "enforced": True,
            "reason": "PUBLISHED_TO_OTHER_CLASS",
            "published_classes": sorted(published),
            "registry": registry_info,
        }
        raise ContractError(
            FailCode.FAIL_AUTHZ,
            "task_version_id 已发布但发布班级不在 class_scope_ids 内: "
            + str(task_version_id),
            detail={
                "task_version_id": task_version_id,
                "publish_registry": "available",
                "reason": "PUBLISHED_TO_OTHER_CLASS",
                "class_scope_ids": list(svc.ctx.class_scope_ids),
                "published_classes": sorted(published),
            },
        )

    # ---- (c') 注册表可用且确定查无此行 -> 回退既有合成白名单 ----
    # 这是**历史兼容**语义，不是放宽：合成课次（TV-SYN-001 等）本来就没有
    # 真实发布行，既有测试与演示会话依赖它们通过第 1 层。
    if task_version_id in svc._allowed_task_versions:
        svc.last_layer1_check = {
            "task_version_id": str(task_version_id),
            "question_scope": "lesson_bound",
            "decision": "synthetic_fallback",
            "enforced": True,
            "reason": "NOT_IN_REAL_PUBLISH_FALLBACK_TO_SYNTHETIC",
            "registry": registry_info,
            "note": "注册表可用且确定未发布该版本，回退既有合成白名单（兼容语义）",
        }
        return "synthetic_fallback"

    svc.last_layer1_check = {
        "task_version_id": str(task_version_id),
        "question_scope": "lesson_bound",
        "decision": "denied",
        "enforced": True,
        "reason": "NOT_IN_ANY_ALLOWLIST",
        "registry": registry_info,
        "derived_allowed": sorted(svc._allowed_task_versions),
    }
    raise ContractError(
        FailCode.FAIL_AUTHZ,
        "task_version_id 不在 class_scope_ids 推导的白名单内: " + str(task_version_id),
        detail={"task_version_id": task_version_id,
                "publish_registry": "available",
                "reason": "NOT_IN_ANY_ALLOWLIST",
                "class_scope_ids": list(svc.ctx.class_scope_ids),
                "derived_allowed": sorted(svc._allowed_task_versions)},
    )

def registry_diagnosis(svc) -> Dict[str, Any]:
    """注册表诊断信息（只读观测面，不参与放行判断）。"""
    try:
        return dict(svc._published_tasks.describe() or {})
    except Exception:  # noqa: BLE001 - 诊断失败不得影响授权判断
        return {"registry_kind": "unknown", "status": "unknown"}

def authorize(svc, task_version_id: str) -> None:
    """两层闸门，缺一不可（D6 / L1）。

    第 1 层（L1 修复后）：**班级层**白名单。优先问真实发布记录：
      * 已发布给本班 -> 放行
      * 已发布给别班 -> FAIL_AUTHZ（403，绝不退化 404，绝不回退放行）
      * 注册表不可用 -> FAIL_AUTHZ（fail closed，不回退）
      * 确定未发布 -> 回退既有合成白名单（历史兼容语义）
    详见 _layer1_decide()。

    第 2 层（D6 新增）：**发布层**资格。仅当本次是课次绑定问答
    （classify_question_scope == lesson_bound）且闸门开启时生效：
    task_version 必须能在真实 published_tasks 中找到**属于本 ctx 班级**的
    发布行；否则 FAIL_NOT_FOUND（与工具层 search_lesson_materials 同源语义）。

    为什么未发布用 FAIL_NOT_FOUND 而不是 FAIL_AUTHZ：工具层对未发布 /
    不存在的 task_version_id 就是 FAIL_NOT_FOUND（404）。两条路径口径必须
    一致，否则同一个 id 在 RAG 与工具上给出不同结论，这正是 D6 的分叉本身。
    而「别班的已发布版本」仍被 FAIL_AUTHZ（403）拦下 —— 语义不退化。
    """
    decision = layer1_decide(svc, task_version_id)
    if decision == "registry_unavailable" and not svc.require_published_task:
        # 闸门被显式关闭时第 2 层不会兜底，此时第 1 层必须自己拒绝：
        # 注册表不可用**绝不**回退合成白名单放行（未配置是最危险的情况）。
        raise ContractError(
            FailCode.FAIL_NOT_FOUND,
            "无法核实任务发布记录（发布注册表不可用），拒绝课次绑定检索: "
            + str(task_version_id),
            detail={
                "task_version_id": task_version_id,
                "publish_registry": "unavailable",
                "reason": "PUBLISH_REGISTRY_UNAVAILABLE_FAIL_CLOSED",
                "registry": registry_diagnosis(svc),
                "note": "fail closed; an unconfigured registry never widens access",
            },
        )
    authorize_published(svc, task_version_id)

def authorize_published(svc, task_version_id: str) -> None:
    """第 2 层：真实发布记录资格（D6 闸门）。

    只在「课次绑定问答 + 闸门开启」时执行。判定顺序刻意如下：
      1. 先看这次问答是不是课次绑定（纯函数区分点，可单测）；
      2. 再问真实发布记录：这个版本发布了没有、发布给谁；
      3. 查不到（None = 表缺失/库打不开/查询失败）-> 拒绝（fail closed）。
    **绝不**因为「查不到注册表」而放行 —— 未配置是最危险的情况。
    """
    from src.rag.service import (QUESTION_SCOPE_LESSON_BOUND,
                                 REASON_TASK_NOT_PUBLISHED,
                                 classify_question_scope)
    scope_kind = classify_question_scope(task_version_id)
    if scope_kind != QUESTION_SCOPE_LESSON_BOUND:
        # 普通课程知识问答：不承担任务发布契约，只走 MaterialScope + SAFE
        # + 班级课程授权三层（它们在本类的 _scoped_sql / _scope_empty 里）。
        svc.last_publish_check = {
            "question_scope": scope_kind,
            "task_version_id": str(task_version_id or ""),
            "enforced": False,
            "reason": "COURSE_KNOWLEDGE_NOT_BOUND_TO_TASK",
        }
        return
    if not svc.require_published_task:
        # 显式关闭的离线对照口径：如实标注未承担该契约，不伪装成已校验。
        svc.last_publish_check = {
            "question_scope": scope_kind,
            "task_version_id": str(task_version_id or ""),
            "enforced": False,
            "reason": "GATE_DISABLED_BY_SERVER_CONFIG",
        }
        return
    published = svc._published_tasks.published_classes(task_version_id)
    registry_info = registry_diagnosis(svc)
    if published is None:
        # 无法确定（表不存在 / 库不可读 / SQL 失败）-> 拒绝，不放行。
        # ★ L1 可诊断性（Lead 裁决）：detail 必须让上层能区分
        #   "注册表不可用"（运维问题）与 "确定未发布"（业务结论）。
        svc.last_publish_check = {
            "question_scope": scope_kind,
            "task_version_id": str(task_version_id or ""),
            "enforced": True,
            "reason": "PUBLISH_REGISTRY_UNAVAILABLE_FAIL_CLOSED",
            "registry": registry_info,
        }
        raise ContractError(
            FailCode.FAIL_NOT_FOUND,
            "无法核实任务发布记录（published_tasks 不可用），拒绝课次绑定检索: "
            + str(task_version_id),
            # ★ 可区分性（Lead 硬要求）：不可用分支的 reason 必须与
            #   "确定未发布"不同，否则上层无法区分"运维没配好"与
            #   "业务上确实没发布"。注意不能复用 REASON_TASK_NOT_PUBLISHED
            #   （那个值是 NOT_PUBLISHED 分支的既有契约，被 D6 测试锁定）。
            detail={"task_version_id": task_version_id,
                    "reason": "PUBLISH_REGISTRY_UNAVAILABLE_FAIL_CLOSED",
                    "publish_registry": "unavailable",
                    "failure_kind": "PUBLISH_NOT_VERIFIED",
                    "registry": registry_info,
                    "note": "fail closed; an unconfigured registry never widens access"},
        )
    if not published:
        svc.last_publish_check = {
            "question_scope": scope_kind,
            "task_version_id": str(task_version_id or ""),
            "enforced": True,
            "reason": "NOT_PUBLISHED",
            "registry": registry_info,
        }
        raise ContractError(
            FailCode.FAIL_NOT_FOUND,
            "task_version_id 未在 published_tasks 中发布: " + str(task_version_id),
            detail={"task_version_id": task_version_id,
                    "reason": REASON_TASK_NOT_PUBLISHED,
                    "publish_registry": "available",
                    "failure_kind": "TASK_NOT_PUBLISHED",
                    "registry": registry_info,
                    "note": "与工具层 search_lesson_materials 同源：未发布即不可访问"},
        )
    if not any(svc.ctx.has_class(cl) for cl in published):
        # 已发布但属于别班：第 1 层通常会先拦；这里再兜一层纵深防御。
        svc.last_publish_check = {
            "question_scope": scope_kind,
            "task_version_id": str(task_version_id or ""),
            "enforced": True,
            "reason": "PUBLISHED_TO_OTHER_CLASS",
            "registry": registry_info,
        }
        raise ContractError(
            FailCode.FAIL_AUTHZ,
            "task_version_id 已发布但发布班级不在 class_scope_ids 内: "
            + str(task_version_id),
            detail={"task_version_id": task_version_id,
                    "publish_registry": "available",
                    "reason": "PUBLISHED_TO_OTHER_CLASS",
                    "failure_kind": "PUBLISHED_TO_OTHER_CLASS",
                    "class_scope_ids": list(svc.ctx.class_scope_ids),
                    "published_classes": sorted(published),
                    "registry": registry_info},
        )
    svc.last_publish_check = {
        "question_scope": scope_kind,
        "task_version_id": str(task_version_id or ""),
        "enforced": True,
        "reason": "PUBLISHED_AND_AUTHORIZED",
        "published_classes": sorted(published),
    }
