"""Graph node factories — all business logic goes through the 5 frozen tools.

Hard constraint (V1.1 §2.1 / Spec §2.1): the model may select read-only tools
only; the write is performed by a deterministic route + business service.
"""
from __future__ import annotations
import re
from typing import Any, Dict, Optional
from langgraph.types import interrupt

from src.contracts import (
    ContractError, FailCode, Intent, ConfirmAction, Proposal, DifficultyStatus,
)
from src.tools import dispatch, route_confirm_action
from src.tools.runtime import ToolRuntime
from .state import AgentState, info, with_info
from .intent_rules import DeterministicRouter
from .multi_question import split_questions  # leaf module: no cycle
from .write_router import NOTICE_KEY as WR_NOTICE_KEY  # leaf module: no cycle
from . import proposal_ownership as POWN  # leaf module: no cycle
# RAG-ANSWER-TRUST-05（Round 21-E）：抽取式答案生成器（纯规则、零 LLM）。
# leaf module：只依赖标准库 + src.contracts.errors，不反向依赖 agent 层，无环。
from src.rag import answer as _answer_mod


def _error(state: AgentState, exc: ContractError) -> Dict[str, Any]:
    """F08: classified failure, traceable, never a fabricated source."""
    patch = with_info(state, answer=("操作未完成（" + exc.fail_code.value + "）：" + exc.message))
    patch["error_code"] = exc.fail_code.value
    patch["evidence_refs"] = []
    return patch


# ---------- 1. load_training_context ----------
def make_load_training_context(runtime: ToolRuntime):
    def load_training_context(state: AgentState) -> Dict[str, Any]:
        # training_run_id / task_version_id are injected by the SERVER at entry.
        # They are never accepted from tool input (P01-F11).
        patch = with_info(state, entry="load_training_context",
                          user_message=info(state, "user_message", ""))
        runtime.emit(tool_name="", response_status="ok", validation_result="PASS",
                     node_name="load_training_context", **{"model_id": "n/a"})
        return patch
    return load_training_context


def _safety_patch(state: AgentState, notice: Any) -> Dict[str, Any]:
    """Only the 7th AgentState field; the NONE notice is never persisted."""
    from . import write_router as WR
    if isinstance(notice, dict) and notice.get("level") in ("STOP", "WARN"):
        return {WR.NOTICE_KEY: notice}
    return {}


def apply_safety_advisory(state: AgentState, answer: str) -> str:
    """Prepend the stop-and-contact-teacher line to a student-facing answer.

    Text only. It never claims the system stopped the machine, and it is added
    to every terminal answer so a read-only question about a smoking machine
    still carries the warning (Round-6 two-rule design, see write_router).
    """
    from . import write_router as WR
    notice = info(state, WR.NOTICE_KEY) or {}
    adv = (notice.get("advisory") or "") if isinstance(notice, dict) else ""
    if not adv or adv in (answer or ""):
        return answer
    return adv + "\n" + (answer or "")


def make_route_intent(router, anomaly_service=None):
    # Real-model routers expose classify_with_meta() for traceable evidence.
    # DeterministicRouter (the default) has only classify() -> identical old path.
    def route_intent(state: AgentState) -> Dict[str, Any]:
        msg = info(state, "user_message", "")
        # Round-6, PROGRAM-DIRECT rules. These run BEFORE any model call, so an
        # identity/parameter injection is refused by server code (never by a
        # coin-flip of the model) and the safety screen also runs before the
        # 4000-char model short-circuit (a long message cannot slip past it).
        from . import input_guard as IG
        from . import safety_screen as SS
        from . import write_router as WR
        from ..vision import features as VF
        escalation = info(state, "escalation_context")
        safety_text = "\n".join((msg, escalation["tried_methods"], escalation["student_note"])) if escalation else msg
        notice = SS.screen(safety_text)
        # Phase 02: the picture is an independent evidence source. It is merged
        # BEFORE the guard so an image-only danger still yields the STOP advisory
        # even when the student's sentence looks like a plain question.
        vision = WR.vision_from_state(state)
        vnotice = VF.vision_notice(vision) if vision else {}
        if vnotice:
            notice = VF.merge_notice(notice, vnotice)
        if info(state, "courseware_task") and (notice.get("tier") == "A" or notice.get("level") == "STOP"):
            return {"intent": Intent.UNKNOWN.value,
                    **with_info(state, route="program_direct", answer=SS.ADVISORY_STOP,
                                safety_notice=notice)}
        guard = IG.guard_input(msg, notice.get("tier", "NONE"))
        if guard.get("blocked"):
            meta = {"router_kind": "program_direct", "http_status": None,
                    "finish_reason": None, "model_tool_call": None,
                    "latency_ms": 0, "degraded": True,
                    "reason": guard.get("reason", ""), "model_write": None,
                    "input_guard": guard}
            patch = {"intent": Intent.UNKNOWN.value,
                     **with_info(state, route="program_direct", error_code=None,
                                 route_meta=meta, input_guard=guard)}
            patch["node_exec_info"].update(_safety_patch(state, notice))
            return patch
        if escalation:
            patch = {"intent": Intent.REQUEST_DIFFICULTY.value,
                     **with_info(state, route="program_direct", write_kind=WR.DIFFICULTY)}
            patch["node_exec_info"].update(_safety_patch(state, notice))
            return patch
        try:
            if hasattr(router, "classify_with_meta"):
                intent, meta = router.classify_with_meta(msg)
                if (info(state, "courseware_task")
                        and (intent == Intent.UNKNOWN or info(state, "courseware_lookup"))
                        and not (meta or {}).get("degraded")):
                    intent = Intent.ASK_STEP_KNOWLEDGE
                patch = {"intent": intent.value,
                         **with_info(state, route="ok", error_code=None, route_meta=meta)}
                decision = WR.derive_write_decision(intent.value, meta,
                                                    anomaly_service, msg, vision)
                wk = decision["write_kind"]
                if anomaly_service is not None:
                    # Round-5: persist the chosen write SUBTYPE inside the 7th
                    # AgentState field so a DIFFERENT-OS-process resume dispatches
                    # identically from the checkpoint (no --message on resume).
                    patch["node_exec_info"][WR.WRITE_KIND_KEY] = wk
                    if wk == WR.ANOMALY:
                        patch["node_exec_info"][WR.PAYLOAD_KEY] = \
                            WR.build_anomaly_payload(state, meta, decision, vision)
                # Round-6: a server-side safety keyword may PROMOTE a non-record
                # intent into the record flow (e.g. "机械臂刚才突然乱动" asked as
                # a knowledge question). Monotone: it can only add a record that
                # a HUMAN still has to confirm; it never writes by itself.
                if (wk == WR.ANOMALY and anomaly_service is not None
                        and intent.value != Intent.REQUEST_DIFFICULTY.value):
                    patch["intent"] = Intent.REQUEST_DIFFICULTY.value
                    patch["node_exec_info"]["route_meta"] = dict(
                        meta, intent_override="SAFETY_KEYWORD")
                patch["node_exec_info"].update(_safety_patch(state, notice))
                # Round-9 req.5: a DEGRADED router is a routing failure, which is
                # a different thing from "retrieval found nothing". Label it so
                # the UI/JSON can tell a student the truth about which happened.
                if isinstance(meta, dict) and meta.get("degraded"):
                    patch["node_exec_info"]["failure_kind"] = "ROUTER_DEGRADED"
                    patch["node_exec_info"]["failure_reason"] = meta.get("reason")
                return patch
            intent = router.classify(msg)
            if info(state, "courseware_task") and (intent == Intent.UNKNOWN or info(state, "courseware_lookup")):
                intent = Intent.ASK_STEP_KNOWLEDGE
            patch = {"intent": intent.value,
                     **with_info(state, route="ok", error_code=None)}
            if anomaly_service is not None:
                # Round-7: the deterministic router has no model subtype, so the
                # SAME ordered server rules (derive_write_decision with meta=None)
                # decide. A hard safety phrase may still PROMOTE the intent, but
                # the record is only a proposal: human_confirm is never skipped.
                decision = WR.derive_write_decision(intent.value, None,
                                                    anomaly_service, msg, vision)
                wk = decision["write_kind"]
                patch["node_exec_info"][WR.WRITE_KIND_KEY] = wk
                if wk == WR.ANOMALY:
                    patch["node_exec_info"][WR.PAYLOAD_KEY] = \
                        WR.build_anomaly_payload(state, None, decision, vision)
                    if intent.value != Intent.REQUEST_DIFFICULTY.value:
                        patch["intent"] = Intent.REQUEST_DIFFICULTY.value
                        patch["node_exec_info"]["intent_override"] = "SAFETY_KEYWORD"
            patch["node_exec_info"].update(_safety_patch(state, notice))
            return patch
        except Exception as exc:
            patch = {"intent": Intent.UNKNOWN.value,
                     **with_info(state, route="degraded", route_error=str(exc))}
            patch["node_exec_info"].update(_safety_patch(state, notice))
            return patch
    return route_intent


# ---------- 3. read-only branch nodes ----------
def make_ask_today_task(runtime: ToolRuntime):
    def ask_today_task(state: AgentState) -> Dict[str, Any]:
        try:
            task = info(state, "courseware_task")
            out = (dict(task, task_version_id=task["version_id"]) if task
                   else dispatch(runtime, "get_lesson_task", {}, called_by_model=True))
            return with_info(state, lesson_output=out,
                             answer=("今天的任务（" + out["task_version_id"] + "）：" + out["goal"]
                                     + "；共 " + str(len(out["steps"])) + " 步。"))
        except ContractError as exc:
            return _error(state, exc)
    return ask_today_task


_CN_DIGITS = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
              "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}


_STEP_REFERENCE = re.compile(
    r"第\s*([0-9]+|[一二两三四五六七八九十零]+)\s*步"
    r"|([0-9]+)\s*步|\bstep\s+([0-9]+)\b", re.IGNORECASE)


def _step_no_in(query: str) -> Optional[int]:
    """Return the explicitly named step, or None for a general question.

    Zero represents an invalid step reference; a positive number need not
    exist in the task book. Both cases are checked against the actual steps.
    """
    match = _STEP_REFERENCE.search(query or "")
    if match is None:
        return None
    number = next(group for group in match.groups() if group is not None)
    if number.isascii() and number.isdecimal():
        try:
            return int(number)
        except ValueError:
            return 0
    if number in _CN_DIGITS:
        return _CN_DIGITS[number]
    if re.fullmatch(r"[二两三四五六七八九]?十[一二三四五六七八九]?", number):
        tens, units = number.split("十")
        return 10 * (_CN_DIGITS[tens] if tens else 1) + _CN_DIGITS.get(units, 0)
    return 0


def _task_step_fallback(runtime: ToolRuntime, state: AgentState,
                        query: str) -> Dict[str, Any]:
    """ROUND-8: authorized fallback when lexical retrieval finds no chunk.

    A follow-up like "那第二步怎么理解" carries almost no content words, so the
    BM25 index legitimately returns nothing. Refusing flatly dead-ends the
    student; silently answering from the model's memory would fabricate a
    source. The task book IS an authorized source (get_lesson_task already
    enforces class scope), so we read it and label it explicitly as a task-book
    step, never as a retrieved course-material citation.

    General questions may receive a labelled first-step example. An explicit
    step reference requires an exact match in the authorized task book.
    """
    try:
        out = dispatch(runtime, "get_lesson_task", {}, called_by_model=True)
    except Exception:  # noqa: BLE001 - fallback is optional, never fatal
        return None
    steps = list(out.get("steps") or [])
    if not steps:
        return None
    want = _step_no_in(query)
    if want is None:
        # General questions retain the first task-book step as a labelled example.
        chosen = steps[0]
    else:
        chosen = None
        for step in steps:
            try:
                if want > 0 and int(step.get("step_no") or 0) == want:
                    chosen = step
                    break
            except (TypeError, ValueError):
                continue
        if chosen is None:
            return None
    return {"step_no": chosen.get("step_no"),
            "title": str(chosen.get("title") or ""),
            "detail": str(chosen.get("detail") or ""),
            "source": "get_lesson_task",
            "is_retrieved_citation": False}


def _no_evidence_answer(rag_out: Any) -> str:
    """Explain a retrieval miss WITHOUT fabricating a citation.

    If an authorized task-book step was loaded, quote it and label the source;
    otherwise keep the original honest refusal.
    """
    fb = (rag_out or {}).get("task_step_fallback") if isinstance(rag_out, dict) else None
    if not fb:
        return "当前课次没有已授权资料片段，不虚构来源。"
    return ("当前课次没有与该问法直接匹配的已授权资料片段，不虚构来源。"
            "不过我可以给你当前课次任务书的第 " + str(fb.get("step_no")) + " 步「"
            + str(fb.get("title")) + "」：" + str(fb.get("detail"))
            + "（来源：当前课次任务书，不是检索到的资料片段）"
            "如果你补充具体对象（例如工件坐标系、插补方式、碰撞检测），我再检索已授权资料。")


def _as_field(obj: Any, key: str, default: Any = "") -> Any:
    """Read a field from a pydantic model OR a plain dict (RAG results)."""
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


# =========================================================================== #
# RAG-MULTI-QUESTION-20：多问句 —— 子问题独立检索、独立判证据、独立引用
# =========================================================================== #
# 设计（与 Round 19 的分工）
#   * 拆分：src/agent/multi_question.split_questions()（纯文本、可解释）
#   * 判据：完全复用 Round 19 的 assess_evidence —— 由 rag_service.search()
#     内部调用，本模块**不新增任何判据**。
#   * 本模块只做「按子问题循环调用 + 汇总」，不改 AgentState 7 字段契约
#     （子问题明细放 node_exec_info，属于 transient）。
# 硬约束
#   * 每个子问题独立走授权过滤（各自调 search()，不共享结果）。
#   * 每个子问题的引用只来自它自己的检索结果，**绝不借用**别的子问题的引用。
#   * 某个子问题缺证据只影响它自己，不得让整句被拒。
# --------------------------------------------------------------------------- #

#: 子问题缺证据时的固定说明（不编造、不借用其他子问题引用）。
SUBQ_NO_EVIDENCE_TEXT = "资料不足：当前课次没有与该问题直接匹配的已授权资料片段，不虚构来源。"


# =========================================================================== #
# RAG-ANSWER-TRUST-05（Round 21-E）：答案正文组装
# =========================================================================== #
# 根因（阶段 0 已定位）：改造前的 evidences 只取 title/locator/reason，
# **丢掉了 citation.context_text（正文）**，于是 answer 只剩
# 「依据当前课次已授权资料：文件名（页码）；…」的出处清单 —— 实测 69 条
# 有答案子问题里 64 条是这种形态，正确率 0/69。
# 数据不缺（context_text 里就有「① 时钟方程 ② 输出方程 ③ 驱动方程」），
# 缺的是组装层把它取出来并组装成答案。
#
# 修复方式是**纯增量**：
#   * evidences 多带 context_text / heading 两个字段（原有 5 个字段一字不改，
#     summary 仍是 title（locator），所以 citation_only 默认输出逐字节等价）；
#   * 新增开关 V2_RAG_ANSWER_MODE，默认 citation_only（输出与改造前一致）；
#     设为 grounded 时才用 src/rag/answer.py 的抽取式生成器。
# --------------------------------------------------------------------------- #
def _evidence_from_citation(c: Any) -> Dict[str, Any]:
    """citation -> evidence。

    原有 5 个字段（evidence_id/title/locator/reason/summary）保持原值不变，
    只**追加** context_text 与 heading。默认 citation_only 路径只使用
    summary，所以对既有输出零影响。
    """
    return {
        "evidence_id": _as_field(c, "chunk_id"),
        "title": _as_field(c, "title"),
        "locator": _as_field(c, "locator"),
        "reason": _as_field(c, "reason"),
        "summary": (str(_as_field(c, "title")) + "（"
                    + str(_as_field(c, "locator")) + "）"),
        # 纯增量：正文与标题层级，供 grounded 模式抽句（默认模式不读）。
        "context_text": str(_as_field(c, "context_text", "") or ""),
        "heading": str(_as_field(c, "heading", "") or ""),
        # TO-SEC-02：外发门禁要看片段的敏感检查结论，缺省即"未检查"（拒绝外发）。
        # 真实库的 citation 一定带 SAFE（SQL 已卡死），合成课件按来源标注。
        "sensitive_status": str(_as_field(c, "sensitive_status", "") or ""),
    }


def _answer_mode() -> str:
    """当前答案生成模式；未知取值 fail closed 由 resolve_answer_mode 保证。

    读环境变量而不是构造参数：nodes.py 的工行签名是冻结契约（既有测试按
    位置/关键字调用），新增构造参数会扩散到 app/runner 两处调用点，
    超出本任务的写作用域。环境变量同样满足「服务端配置」的语义。
    """
    try:
        return _answer_mod.resolve_answer_mode()
    except ContractError:
        # 配置错误必须暴露，不得静默降级成 citation_only 让运维误以为已开启。
        raise
    except Exception:
        return _answer_mod.DEFAULT_ANSWER_MODE


def _assemble_answer(query: str, citations, evidences) -> Dict[str, Any]:
    """按开关组装 answer。

    citation_only（默认）：返回与改造前**逐字节一致**的出处清单文本。
    grounded：抽取式答案；生成失败或无支持性时降级回出处清单并说明缺口。
    """
    if evidences and all(str(e.get("evidence_id", "")).startswith("CW-") for e in evidences):
        from src.teaching.course_assistant import quote_answer
        return {"answer": quote_answer(query, evidences),
                "mode": "courseware_extract", "level": "quoted", "claims": []}
    mode = _answer_mode()
    if mode != _answer_mod.MODE_GROUNDED:
        return {"answer": _answer_mod.format_citation_only(evidences),
                "level": _answer_mod.LEVEL_CITATION_ONLY,
                "mode": mode, "fallback": True,
                "claims": [], "enum_items": [], "gap": None}
    res = _answer_mod.format_grounded(query, citations, evidences)
    res["mode"] = mode
    return res


def _assemble_verified_answer(rag_service, query, citations, evidences):
    answer_verified = getattr(rag_service, "answer_verified", None)
    model_answer = answer_verified(query, evidences) if answer_verified else None
    return model_answer or _assemble_answer(query, citations, evidences)


def _rag_search_kwargs(rag_service) -> Dict[str, Any]:
    """节点调用 search() 时该不该显式传 top_k（RAG-EVIDENCE-SELECTION-04）。

    背景（Round 21-D 阻塞项）：节点曾硬编码 `search(..., top_k=3)`，
    而 RealLibraryRAGService.search() 的语义是
        top_k=None -> 用服务端配置 self.candidate_k（默认 3）
        显式传 3  -> 直接覆盖配置，V2_RAG_CANDIDATE_K 完全失效
    结果「候选扩容的收益只存在于服务层直调，从未到达用户侧」。

    但**不能无条件传 top_k=None**：合成语料服务 CourseRAGService.search()
    的签名是 `top_k: int = 3` 且经 strict_validate(RAGSearchInput) 校验，
    传 None 会校验失败（实测导致 7 个既有测试回归）。因此按服务类型分派：

      * 真实库服务（有 candidate_k 属性）-> 传 top_k=None，让服务端配置生效；
      * 其它（合成 CourseRAGService / 测试桩）-> **不传** top_k，用其自身默认值 3。

    两种情况下默认行为都等价于改造前的 `top_k=3`（真实库 self.candidate_k 默认 3）。
    """
    if hasattr(rag_service, "candidate_k"):
        return {"top_k": None}
    return {}


def _ask_multi_question(runtime: ToolRuntime, state: AgentState, rag_service,
                        tv: str, whole_query: str,
                        sub_questions) -> Dict[str, Any]:
    """多问句路径：逐个子问题检索 + 判定，汇总成分段回答。

    返回 state patch：evidence_refs 汇总**所有有证据子问题**的引用
    （每条的来源仍是它自己那一次检索），并把分段明细写进 node_exec_info。
    """
    sub_results = []
    all_ids = []
    any_hit = False
    for idx, sub_q in enumerate(sub_questions, start=1):
        item = {"index": idx, "question": sub_q}
        # Each subquestion is searched under the same task authorization.
        res = rag_service.search(sub_q, tv, **_rag_search_kwargs(rag_service))

        citations = list(_as_field(res, "citations", []) or [])
        evidences = [_evidence_from_citation(c) for c in citations]
        chunk_ids = [e["evidence_id"] for e in evidences]
        resolved = bool(_as_field(res, "resolved", False)) and bool(chunk_ids)
        item.update({
            "resolved": resolved,
            "reason": _as_field(res, "reason"),
            "evidences": evidences,
            # 只记录**本子问题自己**的引用，绝不掺入其他子问题的 chunk_id。
            "chunk_ids": chunk_ids,
            # 结构化披露（C 的判定口径）：sub_query / answerable / reason /
            # chunk_ids / answer。answerable=False 时 chunk_ids 必为空。
            "sub_query": sub_q,
            "answerable": bool(resolved),
            # RAG-ANSWER-TRUST-05：保留本子问题自己的 citations，供逐子问题
            # 抽取式作答（绝不借用其他子问题的证据）。
            "citations": citations,
            # 默认 citation_only 时下面的文本与改造前逐字节一致。
            "answer": (_assemble_answer(sub_q, citations, evidences)["answer"]
                       if resolved else SUBQ_NO_EVIDENCE_TEXT),
        })
        if resolved:
            any_hit = True
            for cid in chunk_ids:
                if cid not in all_ids:
                    all_ids.append(cid)
        sub_results.append(item)

    # 分段回答：每个子问题一段，有证据给依据、没证据明确说明资料不足。
    lines = []
    for item in sub_results:
        if item.get("resolved"):
            summaries = "；".join(e["summary"] for e in item["evidences"])
            lines.append("%d. %s —— 依据当前课次已授权资料：%s"
                         % (item["index"], item["question"], summaries))
        else:
            lines.append("%d. %s —— %s"
                         % (item["index"], item["question"],
                            SUBQ_NO_EVIDENCE_TEXT))
    answer = "按子问题分别回答：\n" + "\n".join(lines)

    rag_out = {
        "task_version_id": tv,
        "query": whole_query,
        "multi_question": True,
        "n_sub_questions": len(sub_questions),
        # 整句层面：只要**至少一个**子问题有证据就算 HIT（不得整句拒绝）。
        "resolved": bool(any_hit),
        "reason": ("OK" if any_hit else "INSUFFICIENT_EVIDENCE"),
        # 汇总引用仅用于 UI 展示与回查；每个子问题各自的 chunk_ids 在上方明细里。
        "evidences": [{"evidence_id": e["evidence_id"],
                       "title": e["title"],
                       "locator": e["locator"],
                       "reason": e["reason"],
                       "summary": e["summary"]}
                      for item in sub_results for e in item.get("evidences", [])],
        "retrieval_status": ("HIT" if any_hit else "MISS_NO_MATCH"),
        "data_source": ("authorized_course_material" if any_hit else "none"),
        # 结构化披露：每个子问题的依据状态（程序可读，不依赖自然语言）。
        # RAG-ANSWER-TRUST-05：额外带 index / citations / evidences，
        # 让 verify 阶段能**按子问题各自**的正文抽取式作答。这些都是
        # node_exec_info 的 transient 字段，不进 AgentState 契约。
        "sub_questions": [{"index": s.get("index"),
                           "question": s.get("question"),
                           "sub_query": s.get("sub_query"),
                           "answerable": bool(s.get("answerable")),
                           "reason": s.get("reason"),
                           "chunk_ids": list(s.get("chunk_ids") or []),
                           "answer": s.get("answer"),
                           "retrieved_chunk_ids": list(s.get("chunk_ids") or []),
                           "citations": list(s.get("citations") or []),
                           "evidences": list(s.get("evidences") or [])}
                          for s in sub_results],
    }
    patch = {"evidence_refs": all_ids,
             **with_info(state, rag_search_output=rag_out)}
    patch["node_exec_info"]["multi_question_answer"] = answer
    # 响应层直接从 node_exec_info 取，避免把 AgentState 契约撑大。
    patch["node_exec_info"]["sub_questions"] = rag_out["sub_questions"]
    return patch


def make_ask_step_knowledge(runtime: ToolRuntime, rag_service=None):
    """Knowledge retrieval.

    DEFAULT (rag_service=None): the frozen EV-SYN-* business-repository path,
    byte-identical to the Phase 01 closeout (test_S3 asserts EV-SYN-* ids).

    INJECTED (CourseRAGService): the real RAG module path CH-SYN-* —
    authorization filtering FILTER-BEFORE-RANK + per-citation index.get()
    readback. This closes the "verify_citations not wired to RAG" gap.
    """
    def ask_step_knowledge(state: AgentState) -> Dict[str, Any]:
        if rag_service is not None:
            tv = state.get("task_version_id") or ""
            query = info(state, "user_message", "")
            sub_questions = split_questions(query)
            if len(sub_questions) > 1:
                return _ask_multi_question(runtime, state, rag_service,
                                           tv, query, sub_questions)
            try:
                # Use the retrieval service configuration for candidate count.
                res = rag_service.search(query, tv,
                                         **_rag_search_kwargs(rag_service))
                citations = list(_as_field(res, "citations", []) or [])
                evidences = [_evidence_from_citation(c) for c in citations]
                ids = [e["evidence_id"] for e in evidences]
                rag_out = {"task_version_id": _as_field(res, "task_version_id", tv),
                           "query": _as_field(res, "query", query),
                           "resolved": bool(_as_field(res, "resolved", False)),
                           "reason": _as_field(res, "reason"),
                           "evidences": evidences,
                           # RAG-ANSWER-TRUST-05：抽取式生成需要的正文原样带上。
                           # node_exec_info 是 transient，不撑大 AgentState 契约。
                           "citations": citations,
                           "user_query": query}
                if ids:
                    # Retrieval HIT: the quote came from an authorized material.
                    rag_out["retrieval_status"] = "HIT"
                    rag_out["data_source"] = "authorized_course_material"
                else:
                    # Round-9 req.5: a retrieval MISS is NOT a routing failure.
                    # Record the distinction explicitly instead of reusing the
                    # FAIL_LLM_ROUTE code for both ("nothing matched" vs "the
                    # model/route itself broke").
                    rag_out["retrieval_status"] = "MISS_NO_MATCH"
                    rag_out["data_source"] = "none"
                    # ROUND-8: a retrieval miss must not dead-end the student.
                    # The task book is a DIFFERENT authorized source, so we load
                    # it as an explicitly labelled fallback instead of refusing.
                    fb = None if info(state, "courseware_task") else _task_step_fallback(runtime, state, query)
                    rag_out["task_step_fallback"] = fb
                    if fb:
                        rag_out["retrieval_status"] = "MISS_TASKBOOK_FALLBACK"
                        rag_out["data_source"] = "current_task_book"
                return {"evidence_refs": ids,
                        **with_info(state, rag_search_output=rag_out)}
            except ContractError as exc:
                # V2-D02 / L1 第 3 层（核心修复）：契约错误是**判定结果**，
                # 不是可降级的运行时故障，必须原样透传。
                #
                # 修复前：这个分支被下面的 except Exception 吞掉，发布闸门抛出的
                # FAIL_NOT_FOUND("任务未发布") / FAIL_AUTHZ("跨班无权") 被统一包装成
                # FAIL_LLM_ROUTE("RAG 检索未取得已授权依据")，再经 verify_citations
                # 的零证据分支落成 failure_kind=RETRIEVAL_MISS。
                # 后果：**授权拒绝被降级成"检索没命中"**，用户与审计都无法区分
                # "这个任务没发布"和"检索没找到资料"，违反任务书 §三.7
                # 「数据源不可用时返回可解释的授权或服务状态」。
                #
                # 安全方向本来就是拒绝（fail closed），所以这不是越权漏洞；
                # 但它让「拒绝的理由」不可观测，属于可诊断性缺陷。
                # 现在透传后，上层 _error 会按 FailCode 给出 403/404，
                # 且 detail 里保留 publish_registry / reason 供独立验收断言。
                return _error(state, exc)
            except Exception as exc:  # noqa: BLE001 - degrade, never fabricate
                # 真正的运行时故障（连接断开、驱动异常等）仍然降级为路由失败，
                # 绝不虚构引用。
                return _error(state, ContractError(FailCode.FAIL_LLM_ROUTE,
                              "RAG 检索未取得已授权依据：" + type(exc).__name__))
        try:
            # 合成语料旧路径（rag_service is None 时才走到这里）：
            # 这里**没有**服务端 candidate_k 配置可读——search_lesson_materials
            # 走的是 CourseRAGService（合成索引），不受 V2_RAG_CANDIDATE_K
            # 影响。固定 3 是该路径的真实取值，不是被截断的结果。
            # RAG-EVIDENCE-SELECTION-04：此处的 top_k 仅作该路径的观测字段，
            # 不得被引用为「真实库候选扩容仍然只取 3 条」的证据。
            out = dispatch(runtime, "search_lesson_materials", {
                "task_version_id": state.get("task_version_id") or "",
                "query": info(state, "user_message", ""),
                # 合成路径无服务端配置：固定 3（真实值，非截断）。
                "top_k": 3,
            }, called_by_model=True)
            ids = [e["evidence_id"] for e in out["evidences"]]
            return {"evidence_refs": ids, **with_info(state, search_output=out)}
        except ContractError as exc:
            return _error(state, exc)
    return ask_step_knowledge


def _verify_multi_question_citations(state: AgentState, rag_service,
                                     rag_out: Dict[str, Any]) -> Dict[str, Any]:
    """多问句路径的引用核验：**逐子问题**独立回查。

    关键约束（C 会专门攻击）：
      * 每个子问题只核验它自己那一次检索返回的 chunk_id；
      * 某个子问题的引用核验失败，只把它自己标记为「无依据」，
        不得影响其他子问题，也不得让整句失败；
      * 不虚构、不借用：失败子问题的引用一律从答案里剔除。
    """
    subs = list(rag_out.get("sub_questions") or [])
    if not subs:
        # 结构异常：退回诚实拒答（不虚构）
        patch = with_info(state, answer=_no_evidence_answer(rag_out))
        patch["error_code"] = FailCode.FAIL_LLM_ROUTE.value
        patch["evidence_refs"] = []
        return patch

    verified_ids: List[str] = []
    lines: List[str] = []
    any_verified = False
    verification_failed = False
    per_sub: List[Dict[str, Any]] = []
    # RAG-ANSWER-TRUST-05：逐子问题的答案级别/结论/缺口（结构化披露）。
    sub_answers: List[Dict[str, Any]] = []
    model_calls = []

    for pos, item in enumerate(subs, start=1):
        # 经 checkpoint 反序列化后字段可能缺失/为 None，一律用位置兜底，
        # 绝不让格式化异常把整条知识问答打成 500（真实踩坑：%d 收到 None）。
        try:
            idx = int(item.get("index") or pos)
        except (TypeError, ValueError):
            idx = pos
        q = str(item.get("question") or item.get("sub_query") or "")
        own_ids = [str(x) for x in (item.get("chunk_ids") or [])]
        # 兼容两种结构：检索阶段写 resolved，结构化披露写 answerable。
        resolved = bool(item.get("resolved")) or bool(item.get("answerable"))
        ok = False
        reason = item.get("reason") or "INSUFFICIENT_EVIDENCE"
        if resolved and own_ids:
            try:
                ver = rag_service.verify_citations(own_ids)
                ok = bool(_as_field(ver, "all_resolved", False))
                reason = _as_field(ver, "reason") or (
                    "OK" if ok else "UNRESOLVED_REAL_CITATIONS")
            except Exception:  # noqa: BLE001 - preserve independently verified answers
                reason = "CITATION_VERIFICATION_ERROR"
            if ok:
                any_verified = True
                for cid in own_ids:
                    if cid not in verified_ids:
                        verified_ids.append(cid)
            else:
                verification_failed = True
                if reason == "OK":
                    reason = "UNRESOLVED_REAL_CITATIONS"
        # 字段语义必须**显式区分**两个不同的东西（避免下游误读）：
        #   retrieved_chunk_ids = 检索阶段拿到的引用（真实值，即使未通过核验）
        #   verified_chunk_ids  = 通过独立回查的引用（未通过时为空）
        # 只叫 chunk_ids 会让消费者把「核验失败」误读成「什么都没检索到」。
        per_sub.append({"sub_query": q,
                        "answerable": bool(ok),
                        "reason": reason,
                        "retrieved_chunk_ids": list(own_ids),
                        "verified_chunk_ids": own_ids if ok else [],
                        "answer": (item.get("answer") or "") if ok
                                  else SUBQ_NO_EVIDENCE_TEXT})
        if ok:
            # RAG-ANSWER-TRUST-05：逐子问题**独立**作答、独立引用。
            # 默认 citation_only 时 _assemble_answer 返回的仍是原来的
            # 「依据当前课次已授权资料：<summary 清单>」，逐字节一致。
            assembled = _assemble_verified_answer(
                rag_service, q,
                list(item.get("citations") or []),
                list(item.get("evidences") or []))
            body = str(assembled.get("answer") or "")
            per_sub[-1]["answer"] = body
            if assembled.get("model"):
                model_calls.append(assembled["model"])
            lines.append("%d. %s —— %s" % (idx, q, body))
            sub_answers.append({"index": idx, "sub_query": q,
                                "answer": body,
                                "level": assembled.get("level"),
                                "claims": [{"chunk_id": c.get("chunk_id"),
                                            "text": c.get("text")}
                                           for c in (assembled.get("claims") or [])],
                                "enum_items": list(assembled.get("enum_items") or []),
                                "gap": assembled.get("gap")})
        else:
            lines.append("%d. %s —— %s" % (idx, q, SUBQ_NO_EVIDENCE_TEXT))

    answer = "按子问题分别回答：\n" + "\n".join(lines)
    patch = with_info(
        state,
        answer=answer,
        rag_verification={"all_resolved": any_verified,
                          "mode": "multi_question",
                          "sub_questions": per_sub},
        multi_question_answer=answer,
    )
    patch["evidence_refs"] = verified_ids
    # 用**核验后**的结果覆盖结构化披露，保证 answer 与 sub_questions 一致：
    # 未通过回查的子问题，其 chunk_ids 必须为空（绝不保留未核验的引用）。
    #
    # 对外契约（C 与 Lead 约定）统一为 {sub_query, answerable, reason,
    # chunk_ids, answer}；chunk_ids 的语义是「已验证可回查的引用」。
    # 内部 per_sub 额外保留 retrieved_chunk_ids，供诊断区分
    # 「没检索到」与「检索到但核验失败」。
    public_subs = [{"sub_query": s["sub_query"],
                    "answerable": s["answerable"],
                    "reason": s["reason"],
                    "chunk_ids": list(s["verified_chunk_ids"]),
                    "answer": s["answer"],
                    "retrieved_chunk_ids": list(s["retrieved_chunk_ids"])}
                   for s in per_sub]
    patch["node_exec_info"]["sub_questions"] = public_subs
    patch["node_exec_info"]["sub_question_verification"] = per_sub
    patch["node_exec_info"]["answer_mode"] = _answer_mode()
    patch["node_exec_info"]["sub_answers"] = sub_answers
    if model_calls:
        patch["node_exec_info"]["answer_model_calls"] = model_calls
    rag_out["sub_questions"] = public_subs
    patch["node_exec_info"]["retrieval_status"] = (
        "HIT" if any_verified or verification_failed else "MISS_NO_MATCH")
    patch["node_exec_info"]["data_source"] = (
        "authorized_course_material" if any_verified else "none")
    if not any_verified:
        patch["error_code"] = FailCode.FAIL_LLM_ROUTE.value
        patch["node_exec_info"]["failure_kind"] = (
            "CITATION_VERIFICATION_FAILED" if verification_failed else "RETRIEVAL_MISS")
    return patch


def make_verify_citations(runtime: ToolRuntime, rag_service=None):
    """Citation verification.

    DEFAULT (rag_service=None): byte-identical EV-SYN-* path (test_S3/test_F08).

    INJECTED: a SECOND independent readback via CourseRAGService.verify_citations()
    (NOT_FOUND_FABRICATED / UNAUTHORIZED_DRAFT / OUT_OF_SCOPE / RESOLVED). Only when
    search.resolved AND verification.all_resolved do we answer; otherwise FAIL_LLM_ROUTE
    with "no authorized basis, do not fabricate". No citation -> never an answer.
    """
    def verify_citations(state: AgentState) -> Dict[str, Any]:
        # A failed retrieval already carries the error and has cleared evidence_refs.
        if state.get("error_code"):
            return {}
        if rag_service is not None:
            rag_out = info(state, "rag_search_output")
            # RAG-MULTI-QUESTION-20：多问句路径的分段回答已在
            # ask_step_knowledge 里逐子问题判定并组装，这里**逐子问题**回查
            # 引用（每个子问题只核验它自己的 chunk_id），不能因为某个子问题
            # 缺证据就把整句判失败。
            if isinstance(rag_out, dict) and rag_out.get("multi_question"):
                return _verify_multi_question_citations(state, rag_service, rag_out)
            ids = [e["evidence_id"] for e in (rag_out or {}).get("evidences", [])]
            if not rag_out or rag_out.get("task_version_id") != state.get("task_version_id") or not ids:
                # ROUND-8: still no citation is invented. If an authorized
                # task-book step was loaded, quote it and label the source;
                # otherwise keep the plain refusal.
                # Round-9 req.5: keep the frozen FailCode (the enum has exactly
                # 10 values and test_T_U1 asserts that), but record WHY there is
                # no answer. "Nothing matched" and "the route itself broke" are
                # different failures and must not share one message.
                patch = with_info(state, answer=_no_evidence_answer(rag_out))
                patch["error_code"] = FailCode.FAIL_LLM_ROUTE.value
                patch["evidence_refs"] = []
                status = ((rag_out or {}).get("retrieval_status")
                          if isinstance(rag_out, dict) else None) or "NO_AUTHORIZED_MATERIAL"
                patch["node_exec_info"]["retrieval_status"] = status
                patch["node_exec_info"]["data_source"] = (
                    (rag_out or {}).get("data_source") if isinstance(rag_out, dict)
                    else None) or "none"
                patch["node_exec_info"]["failure_kind"] = "RETRIEVAL_MISS"
                return patch
            try:
                ver = rag_service.verify_citations(ids)
            except Exception as exc:  # noqa: BLE001 - degrade, never fabricate
                patch = _error(state, ContractError(FailCode.FAIL_LLM_ROUTE,
                               "引用核验失败：" + type(exc).__name__))
                patch["node_exec_info"].update(
                    retrieval_status="HIT", data_source="none",
                    failure_kind="CITATION_VERIFICATION_FAILED")
                return patch
            all_resolved = bool(_as_field(ver, "all_resolved", False))
            resolved = bool(rag_out.get("resolved"))
            if not (resolved and all_resolved):
                patch = with_info(state,
                    answer=("无已授权依据，不虚构来源（resolved=" + str(resolved)
                            + "，all_resolved=" + str(all_resolved) + "）。"),
                    rag_verification={"all_resolved": all_resolved,
                                      "checked": _as_field(ver, "checked", 0),
                                      "reason": _as_field(ver, "reason", "")})
                patch["error_code"] = FailCode.FAIL_LLM_ROUTE.value
                patch["evidence_refs"] = []
                if resolved and not all_resolved:
                    patch["node_exec_info"].update(
                        retrieval_status="HIT", data_source="none",
                        failure_kind="CITATION_VERIFICATION_FAILED")
                return patch
            # RAG-ANSWER-TRUST-05：默认 citation_only 时此调用返回的文本与
            # 改造前逐字节一致（format_citation_only 复刻原拼接式）；只有
            # V2_RAG_ANSWER_MODE=grounded 才会走抽取式答案生成。
            assembled = _assemble_verified_answer(
                rag_service, str(rag_out.get("user_query") or rag_out.get("query") or ""),
                list(rag_out.get("citations") or []),
                rag_out["evidences"])
            patch = with_info(state, verified_evidence_ids=ids,
                              rag_verification={"all_resolved": True,
                                                "checked": _as_field(ver, "checked", 0),
                                                "reason": _as_field(ver, "reason", "")},
                              answer=assembled["answer"])
            # 结构化披露：答案级别与开关值（程序可读，不依赖自然语言）。
            patch["node_exec_info"]["answer_mode"] = assembled.get("mode")
            if assembled.get("model"):
                patch["node_exec_info"]["answer_model_calls"] = [assembled["model"]]
            patch["node_exec_info"]["answer_level"] = assembled.get("level")
            patch["node_exec_info"]["answer_claims"] = [
                {"chunk_id": c.get("chunk_id"), "text": c.get("text")}
                for c in (assembled.get("claims") or [])]
            patch["node_exec_info"]["answer_enum_items"] = list(
                assembled.get("enum_items") or [])
            if assembled.get("gap"):
                patch["node_exec_info"]["answer_gap"] = assembled["gap"]
            # Round-9 req.5: the SUCCESS path records the same provenance keys,
            # so a UI never has to infer "no failure_kind means it was fine".
            patch["node_exec_info"]["retrieval_status"] = (
                rag_out.get("retrieval_status") or "HIT")
            patch["node_exec_info"]["data_source"] = (
                rag_out.get("data_source") or "authorized_course_material")
            return patch
        out = info(state, "search_output")
        if not out or out.get("task_version_id") != state.get("task_version_id"):
            patch = with_info(state, answer="未能取得与当前课次匹配的资料引用，不给出无依据回答。")
            patch["error_code"] = FailCode.FAIL_LLM_ROUTE.value
            patch["evidence_refs"] = []
            return patch
        ids = [e["evidence_id"] for e in out.get("evidences", [])]
        if not ids:
            patch = with_info(state, answer="当前课次没有已授权资料片段，不虚构来源。")
            patch["error_code"] = FailCode.FAIL_LLM_ROUTE.value
            return patch
        summaries = "；".join(e["summary"] for e in out["evidences"])
        return with_info(state, verified_evidence_ids=ids,
                         answer="依据当前课次已授权资料：" + summaries)
    return verify_citations


def make_ask_progress(runtime: ToolRuntime):
    def ask_progress(state: AgentState) -> Dict[str, Any]:
        try:
            out = dispatch(runtime, "get_training_progress", {
                "training_run_id": state.get("training_run_id") or ""}, called_by_model=True)
            unresolved = [d["summary"] for d in out["unresolved_difficulties"]]
            return with_info(state, progress_output=out,
                             answer=("当前进度：" + out["self_reported_progress"]
                                     + "；未解决困难 " + str(len(unresolved)) + " 条"
                                     + ("（" + "、".join(unresolved) + "）" if unresolved else "")
                                     + "；已核验成果由教师独立写入，学生自报不会自动变为核验通过。"))
        except ContractError as exc:
            return _error(state, exc)
    return ask_progress


# ---------- 4. difficulty-proposal + human confirmation ----------
def make_prepare_difficulty_proposal(runtime: ToolRuntime):
    def prepare_difficulty_proposal(state: AgentState) -> Dict[str, Any]:
        escalation = info(state, "escalation_context")
        message = info(state, "user_message", "")
        kwargs = {}
        if escalation:
            message = escalation["student_note"] or escalation["tried_methods"] or "课件提示后仍需教师协助"
            kwargs = {"escalation_context": escalation, "task_version_id": state["task_version_id"]}
        try:
            out = dispatch(runtime, "propose_difficulty_record", {
                "training_run_id": state.get("training_run_id") or "",
                "summary": message[:200],
                "evidence_refs": list(state.get("evidence_refs") or []),
            }, **kwargs)
            # operation_id is generated HERE, server-side, 1:1 with the proposal.
            # On resume this node is NOT re-executed (checkpoint resumes at
            # human_confirm), so the operation_id stays stable (F07).
            return {"pending_proposal": out["proposal"],
                    **with_info(state, proposal_preview=out["preview_text"],
                                proposal_output=out)}
        except ContractError as exc:
            return _error(state, exc)
    return prepare_difficulty_proposal


def make_human_confirm(runtime: ToolRuntime):
    def human_confirm(state: AgentState) -> Dict[str, Any]:
        # No side effects before interrupt(): on resume this node re-runs, but
        # interrupt() returns the resume value instead of pausing again.
        proposal = state.get("pending_proposal") or {}
        prompt = {
            "kind": "HUMAN_CONFIRM_REQUIRED",
            "training_run_id": proposal.get("training_run_id", ""),
            "proposal_id": proposal.get("proposal_id", ""),
            "operation_id": proposal.get("operation_id", ""),
            "summary": proposal.get("normalized_summary", ""),
            "evidence_refs": proposal.get("evidence_refs", []),
            "proposal_version": proposal.get("proposal_version", 1),
            "preview": info(state, "proposal_preview", ""),
            "choices": ["CONFIRM", "MODIFY", "CANCEL"],
        }
        if proposal.get("escalation_context"):
            prompt["escalation_context"] = proposal["escalation_context"]
        # Round-6: the human sees the safety line INSIDE the confirmation prompt,
        # so a confirm/cancel decision is never taken without it. Extra keys here
        # are prompt payload, not AgentState schema.
        notice = info(state, WR_NOTICE_KEY) or {}
        if isinstance(notice, dict) and notice.get("level") in ("STOP", "WARN"):
            prompt["safety_notice"] = notice.get("level")
            prompt["advisory"] = notice.get("advisory", "")
            prompt["safety_matched"] = list(notice.get("matched") or [])
            prompt["safety_negated"] = bool(notice.get("negated"))
        ans = interrupt(prompt)
        if isinstance(ans, dict):
            action = str(ans.get("confirm_action", ConfirmAction.CANCEL.value))
        else:
            action = str(ans)
        try:
            action = ConfirmAction(action).value
        except ValueError:
            action = ConfirmAction.CANCEL.value
        # ----------------------------------------------------------------------
        # A-D1 defence in depth (V2-R22C0-SECURITY): the API layer already rejects a
        # non-owner before resuming the graph. This second check protects any caller
        # that drives the compiled graph directly (scripts, future entry points) and
        # keeps the invariant close to the state transition it protects.
        #
        # Deliberately AFTER interrupt(): on resume interrupt() returns the resume
        # value without re-pausing, so a rejected caller still leaves the pending
        # proposal and checkpoint untouched - it never reaches a terminal node.
        # ----------------------------------------------------------------------
        #
        # R22C1: the decision itself lives in ONE place and is FAIL-CLOSED for
        # legacy checkpoints (no owner field) unless training_runs proves the
        # owner. C0 only checked when the field was present.
        allowed, evidence, why = POWN.authorize_proposal(
            proposal, runtime.ctx,
            core_session_factory=getattr(getattr(runtime, "repo", None), "Session", None))
        if not allowed:
            runtime.emit(tool_name="", response_status="confirm_rejected_non_owner",
                         validation_result="DENY", node_name="human_confirm",
                         training_run_id=proposal.get("training_run_id", ""),
                         operation_id=proposal.get("operation_id", ""))
            return _error(state, ContractError(
                FailCode.FAIL_AUTHZ, POWN.failure_message(why)))
        runtime.emit(tool_name="", response_status="confirm_" + action,
                     validation_result="PASS", node_name="human_confirm",
                     training_run_id=proposal.get("training_run_id", ""),
                     operation_id=proposal.get("operation_id", ""))
        return with_info(state, confirm_action=action, confirm_answer=ans)
    return human_confirm


def make_end_without_write(runtime: ToolRuntime):
    def end_without_write(state: AgentState) -> Dict[str, Any]:
        runtime.emit(tool_name="", response_status="cancelled",
                     validation_result="PASS", node_name="end_without_write")
        return with_info(state, answer="已取消保存，业务库没有任何新增记录（F01）。",
                         no_write=True)
    return end_without_write


def make_recompose(runtime: ToolRuntime):
    def recompose(state: AgentState) -> Dict[str, Any]:
        return with_info(state, answer="已按「修改」取消本次写入；请修改摘要后重新提出，确认前不会写入。",
                         no_write=True)
    return recompose


def make_validate_and_commit(runtime: ToolRuntime):
    def validate_and_commit(state: AgentState) -> Dict[str, Any]:
        prop_dict = state.get("pending_proposal")
        if not prop_dict:
            patch = with_info(state, answer="没有待确认提案，未写入。")
            patch["error_code"] = FailCode.FAIL_BUSINESS_VALIDATION.value
            return patch
        proposal = Proposal(**prop_dict)
        try:
            out = dispatch(runtime, "save_difficulty_record", {
                "proposal_id": proposal.proposal_id,
                "operation_id": proposal.operation_id,
                "proposal_version": proposal.proposal_version,
                "confirm_action": ConfirmAction.CONFIRM.value,
            }, proposal=proposal)
            return {"error_code": None, **with_info(state, write_output=out)}
        except ContractError as exc:
            return _error(state, exc)
    return validate_and_commit


def make_read_after_write(runtime: ToolRuntime):
    def read_after_write(state: AgentState) -> Dict[str, Any]:
        try:
            out = dispatch(runtime, "get_training_progress", {
                "training_run_id": state.get("training_run_id") or ""}, called_by_model=True)
            w = info(state, "write_output") or {}
            found = any(d["operation_id"] == w.get("operation_id")
                        for d in out["unresolved_difficulties"])
            return with_info(state, readback=out, readback_found=found,
                             answer=("已保存并从业务库读回：record_id=" + str(w.get("record_id"))
                                     + "，status=" + str(getattr(w.get("status"), "value", w.get("status")))
                                     + "，created=" + str(w.get("created"))
                                     + "，读回命中=" + str(found)))
        except ContractError as exc:
            return _error(state, exc)
    return read_after_write


def make_compose_result():
    def compose_result(state: AgentState) -> Dict[str, Any]:
        if info(state, "answer"):
            return {}
        w = info(state, "write_output")
        if w:
            return with_info(state, answer=apply_safety_advisory(
                state, "已保存（幂等结果 created=" + str(w["created"]) + "）。"))
        return with_info(state, answer=apply_safety_advisory(
            state, "写入未发生；错误类别=" + str(state.get("error_code"))))
    return compose_result


def make_compose_answer():
    def compose_answer(state: AgentState) -> Dict[str, Any]:
        if info(state, "answer"):
            return {}
        if state.get("intent") == Intent.UNKNOWN.value:
            # Round-9 req.5: tell the truth about WHY nothing happened. A broken
            # model call must not be described as "I didn't understand you".
            kind = info(state, "failure_kind")
            if kind == "ROUTER_DEGRADED":
                return with_info(state, answer=apply_safety_advisory(
                    state,
                    "DEGRADED · 真实模型这一轮没有成功返回，系统已降级为本地规则，并且没有猜测你的意图。"
                    "这句话没有被当作任何已授权操作，也没有写入任何数据。"
                    "你可以重试一次，或改用页面上的固定按钮（不依赖模型）。"))
            return with_info(state, answer=apply_safety_advisory(
                state, "我没有把这句话理解成已授权的操作，未调用任何写入，也未虚构资料来源。"))
        return with_info(state, answer=apply_safety_advisory(state, "已完成查询。"))
    return compose_answer
