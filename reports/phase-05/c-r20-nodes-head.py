"""Graph node factories — all business logic goes through the 5 frozen tools.

Hard constraint (V1.1 §2.1 / Spec §2.1): the model may select read-only tools
only; the write is performed by a deterministic route + business service.
"""
from __future__ import annotations
from typing import Any, Dict
from langgraph.types import interrupt

from src.contracts import (
    ContractError, FailCode, Intent, ConfirmAction, Proposal, DifficultyStatus,
)
from src.tools import dispatch, route_confirm_action
from src.tools.runtime import ToolRuntime
from .state import AgentState, info, with_info
from .write_router import NOTICE_KEY as WR_NOTICE_KEY  # leaf module: no cycle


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


# ---------- 2. route_intent ----------
# RAG-RETRIEVAL-ROUTING-06 / task-14: 可解释、可审计的知识问题识别。
# 设计原则（不引入模型、不新增 Intent 值、不硬编码任何评测题面/答案/doc_id）：
#   1) 写意图优先：记录/进度/今日任务/异常上报 等写类词最先判定，绝不能被
#      知识句式抢走（异常上报在架构里是 REQUEST_DIFFICULTY + write_kind=auto
#      由 write_router 分派，不是新的 Intent）。
#   2) 知识意图 = 「疑问/求解释句式」OR「学科术语 + 求解释语义」，两者都留
#      下可审计的命中理由（_explain_classify），不是不可解释的关键词堆叠。
#   3) 领域词典只含**真实学科术语/型号类别**，不含任何口语题面别名。

# 写意图标记（有序：先判定，优先级高于知识句式）
_WRITE_INTENT_MARKERS = (
    # (标记词, Intent)。「上报/异常」归入 REQUEST_DIFFICULTY，由 write_router
    # 的 derive_write_decision(... write_kind="auto") 决定 anomaly/difficulty 子类型。
    ("记录", Intent.REQUEST_DIFFICULTY),
    ("不会", Intent.REQUEST_DIFFICULTY),
    ("困难", Intent.REQUEST_DIFFICULTY),
    ("上报", Intent.REQUEST_DIFFICULTY),
    ("异常", Intent.REQUEST_DIFFICULTY),
    ("报修", Intent.REQUEST_DIFFICULTY),
    ("进度", Intent.ASK_PROGRESS),
    ("今天", Intent.ASK_TODAY_TASK),
    ("做什么", Intent.ASK_TODAY_TASK),
)

# 疑问 / 求解释句式（真实语言学模式，不是题目别名）
_KNOWLEDGE_QUESTION_PATTERNS = (
    "是什么", "为啥", "为什么", "为何", "怎么", "如何", "怎样", "咋",
    "按多少", "是多少", "多少", "几个", "啥意思", "什么意思", "含义",
    "解释", "理解", "原理", "作用", "区别", "用途", "指的是", "什么叫",
    "资料", "?", "？",
)

# 真实学科术语 / 型号类别（只列客观学科词汇，绝不列口语题面短语、
# 不列 evaluation id / 答案文本 / doc_id / chunk_id）
_DOMAIN_TERMS = (
    "示教器", "二极管", "整流", "滤波", "稳压", "电阻", "电容", "电压",
    "电流", "压降", "led", "led灯", "电源", "电路", "报警", "报警码",
    "机器人", "机械臂", "夹爪", "伺服", "传感器", "plc", "梯形图",
    "基尔霍夫", "欧姆", "晶体管", "继电器", "变频器", "气动", "液压",
)


def _explain_classify(t: str):
    """返回 (Intent, 命中理由列表)；纯函数，供 classify() 与测试/审计复用。"""
    low = (t or "").strip().lower()
    if not low:
        return Intent.UNKNOWN, ["empty input"]

    # 1) 写意图优先（含异常上报：REQUEST_DIFFICULTY + write_kind=auto 分派）
    for marker, intent in _WRITE_INTENT_MARKERS:
        if marker in low:
            return intent, ["write-intent marker: %s" % marker]

    # 2) 疑问/求解释句式
    q_hits = [p for p in _KNOWLEDGE_QUESTION_PATTERNS if p in low]
    # 3) 学科术语
    d_hits = [p for p in _DOMAIN_TERMS if p in low]
    reasons = []
    if q_hits:
        reasons.append("question/explanation pattern: " + ",".join(q_hits))
    if d_hits:
        reasons.append("domain term: " + ",".join(d_hits))
    # 知识意图：有疑问句式（无论是否命中术语）；或「术语 + 求解释语义」
    # （「是什么」等也已在句式里）。仅凭单个术语不足以判定，避免把陈述句
    # 误当知识查询。
    if q_hits:
        return Intent.ASK_STEP_KNOWLEDGE, reasons
    return Intent.UNKNOWN, reasons or ["no question pattern / no domain term"]


class DeterministicRouter:
    """LOCAL SUBSTITUTE intent router (no verified model interface, HALT-4).

    A real model interface would plug in here via the same .classify() method;
    the graph does not change. Deterministic routing is NOT labelled as a real
    model E2E result anywhere.

    task-14: knowledge questions are recognized by an explainable, auditable
    predicate (question/explanation pattern + optional real domain term), with
    write intents taking precedence. No model, no new Intent value, no hidden
    evaluation-id / answer-text coupling. See _explain_classify().
    """
    def __init__(self, *, forced: str = None):
        self.forced = forced

    def classify(self, text: str) -> Intent:
        if self.forced:
            return Intent(self.forced)
        intent, _reasons = _explain_classify(text)
        return intent

    def classify_explained(self, text: str):
        """可审计入口：返回 (Intent, 命中理由列表)，不改图/不改状态。"""
        if self.forced:
            return Intent(self.forced), ["forced override"]
        return _explain_classify(text)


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
        notice = SS.screen(msg)
        # Phase 02: the picture is an independent evidence source. It is merged
        # BEFORE the guard so an image-only danger still yields the STOP advisory
        # even when the student's sentence looks like a plain question.
        vision = WR.vision_from_state(state)
        vnotice = VF.vision_notice(vision) if vision else {}
        if vnotice:
            notice = VF.merge_notice(notice, vnotice)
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
        try:
            if hasattr(router, "classify_with_meta"):
                intent, meta = router.classify_with_meta(msg)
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
            out = dispatch(runtime, "get_lesson_task", {}, called_by_model=True)
            return with_info(state, lesson_output=out,
                             answer=("今天的任务（" + out["task_version_id"] + "）：" + out["goal"]
                                     + "；共 " + str(len(out["steps"])) + " 步。"))
        except ContractError as exc:
            return _error(state, exc)
    return ask_today_task


_CN_DIGITS = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
              "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}


def _step_no_in(query: str) -> int:
    """Extract a step number from a natural sentence ("第二步" / "step 2" / "3步").

    Returns 0 when the sentence names no step. Pure function, no I/O.
    """
    q = str(query or "")
    for ch in q:
        if ch in _CN_DIGITS:
            return _CN_DIGITS[ch]
    digits = ""
    for ch in q:
        if ch.isdigit():
            digits += ch
        elif digits:
            break
    if digits:
        try:
            n = int(digits)
        except ValueError:
            return 0
        return n if 1 <= n <= 50 else 0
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

    Returns None on any failure: a fallback must never turn a clean refusal into
    an error, and must never invent a step.
    """
    try:
        out = dispatch(runtime, "get_lesson_task", {}, called_by_model=True)
    except Exception:  # noqa: BLE001 - fallback is optional, never fatal
        return None
    steps = list(out.get("steps") or [])
    if not steps:
        return None
    want = _step_no_in(query)
    chosen = None
    for s in steps:
        try:
            if want and int(s.get("step_no") or 0) == want:
                chosen = s
                break
        except (TypeError, ValueError):
            continue
    if chosen is None:
        chosen = steps[0]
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
            try:
                res = rag_service.search(query, tv, top_k=3)
                citations = list(_as_field(res, "citations", []) or [])
                evidences = [
                    {"evidence_id": _as_field(c, "chunk_id"),
                     "title": _as_field(c, "title"),
                     "locator": _as_field(c, "locator"),
                     "reason": _as_field(c, "reason"),
                     "summary": (str(_as_field(c, "title")) + "（"
                                 + str(_as_field(c, "locator")) + "）")}
                    for c in citations
                ]
                ids = [e["evidence_id"] for e in evidences]
                rag_out = {"task_version_id": _as_field(res, "task_version_id", tv),
                           "query": _as_field(res, "query", query),
                           "resolved": bool(_as_field(res, "resolved", False)),
                           "reason": _as_field(res, "reason"),
                           "evidences": evidences}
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
                    fb = _task_step_fallback(runtime, state, query)
                    rag_out["task_step_fallback"] = fb
                    if fb:
                        rag_out["retrieval_status"] = "MISS_TASKBOOK_FALLBACK"
                        rag_out["data_source"] = "current_task_book"
                return {"evidence_refs": ids,
                        **with_info(state, rag_search_output=rag_out)}
            except Exception as exc:  # noqa: BLE001 - degrade, never fabricate
                # _error needs a ContractError; wrap authz/schema failures as FAIL_LLM_ROUTE.
                return _error(state, ContractError(FailCode.FAIL_LLM_ROUTE,
                              "RAG 检索未取得已授权依据：" + type(exc).__name__))
        try:
            out = dispatch(runtime, "search_lesson_materials", {
                "task_version_id": state.get("task_version_id") or "",
                "query": info(state, "user_message", ""), "top_k": 3,
            }, called_by_model=True)
            ids = [e["evidence_id"] for e in out["evidences"]]
            return {"evidence_refs": ids, **with_info(state, search_output=out)}
        except ContractError as exc:
            return _error(state, exc)
    return ask_step_knowledge


def make_verify_citations(runtime: ToolRuntime, rag_service=None):
    """Citation verification.

    DEFAULT (rag_service=None): byte-identical EV-SYN-* path (test_S3/test_F08).

    INJECTED: a SECOND independent readback via CourseRAGService.verify_citations()
    (NOT_FOUND_FABRICATED / UNAUTHORIZED_DRAFT / OUT_OF_SCOPE / RESOLVED). Only when
    search.resolved AND verification.all_resolved do we answer; otherwise FAIL_LLM_ROUTE
    with "no authorized basis, do not fabricate". No citation -> never an answer.
    """
    def verify_citations(state: AgentState) -> Dict[str, Any]:
        if rag_service is not None:
            rag_out = info(state, "rag_search_output")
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
                return _error(state, ContractError(FailCode.FAIL_LLM_ROUTE,
                              "引用核验失败：" + type(exc).__name__))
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
                return patch
            summaries = "；".join(e["summary"] for e in rag_out["evidences"])
            patch = with_info(state, verified_evidence_ids=ids,
                              rag_verification={"all_resolved": True,
                                                "checked": _as_field(ver, "checked", 0),
                                                "reason": _as_field(ver, "reason", "")},
                              answer="依据当前课次已授权资料：" + summaries)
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
        try:
            out = dispatch(runtime, "propose_difficulty_record", {
                "training_run_id": state.get("training_run_id") or "",
                "summary": info(state, "user_message", "")[:200],
                "evidence_refs": list(state.get("evidence_refs") or []),
            })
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
                    "真实模型这一轮没有成功返回，系统已降级为本地规则，并且没有猜测你的意图。"
                    "这句话没有被当作任何已授权操作，也没有写入任何数据。"
                    "你可以重试一次，或改用页面上的固定按钮（不依赖模型）。"))
            return with_info(state, answer=apply_safety_advisory(
                state, "我没有把这句话理解成已授权的操作，未调用任何写入，也未虚构资料来源。"))
        return with_info(state, answer=apply_safety_advisory(state, "已完成查询。"))
    return compose_answer
