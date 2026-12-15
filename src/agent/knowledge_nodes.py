"""知识问答节点：检索、任务书降级、引用核验及有依据的回答生成。"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

from src.contracts import ContractError, FailCode
from src.rag import answer as _answer_mod
from src.tools import dispatch
from src.tools.runtime import ToolRuntime
from .multi_question import split_questions
from .state import AgentState, info, with_info, error_patch as _error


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
    """读取已授权任务书：明确编号精确匹配，一般问句可展示标注来源的首步示例。"""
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


# 每个子问题独立检索、核验与作答。

#: 子问题缺证据时的固定说明（不编造、不借用其他子问题引用）。
SUBQ_NO_EVIDENCE_TEXT = "资料不足：当前课次没有与该问题直接匹配的已授权资料片段，不虚构来源。"


def _evidence_from_citation(c: Any) -> Dict[str, Any]:
    """保留引用的出处、正文及敏感检查状态，供核验与答案组装。"""
    return {
        "evidence_id": _as_field(c, "chunk_id"),
        "title": _as_field(c, "title"),
        "locator": _as_field(c, "locator"),
        "reason": _as_field(c, "reason"),
        "summary": (str(_as_field(c, "title")) + "（"
                    + str(_as_field(c, "locator")) + "）"),
        "context_text": str(_as_field(c, "context_text", "") or ""),
        "heading": str(_as_field(c, "heading", "") or ""),
        # 外发门禁要求明确的敏感检查结论。
        "sensitive_status": str(_as_field(c, "sensitive_status", "") or ""),
    }


def _answer_mode() -> str:
    return _answer_mod.resolve_answer_mode()


def _assemble_answer(query: str, citations, evidences) -> Dict[str, Any]:
    """依据服务端配置生成出处清单、课件摘录或抽取式正文。"""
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
    """真实库使用服务端候选数，合成服务使用自身默认参数。"""
    if hasattr(rag_service, "candidate_k"):
        return {"top_k": None}
    return {}


def _ask_multi_question(state: AgentState, rag_service, tv: str,
                        whole_query: str, sub_questions) -> Dict[str, Any]:
    """独立检索每个子问题，保留证据供后续核验与作答。"""
    sub_results = []
    all_ids = []
    for idx, sub_q in enumerate(sub_questions, start=1):
        res = rag_service.search(sub_q, tv, **_rag_search_kwargs(rag_service))
        if _as_field(res, "task_version_id", tv) != tv:
            raise ContractError(FailCode.FAIL_LLM_ROUTE,
                                "检索结果与当前课次版本不一致。")
        citations = list(_as_field(res, "citations", []) or [])
        evidences = [_evidence_from_citation(c) for c in citations]
        chunk_ids = [e["evidence_id"] for e in evidences]
        resolved = bool(_as_field(res, "resolved", False)) and bool(chunk_ids)
        sub_results.append({
            "index": idx,
            "question": sub_q,
            "sub_query": sub_q,
            "answerable": resolved,
            "reason": _as_field(res, "reason"),
            "chunk_ids": chunk_ids,
            "retrieved_chunk_ids": list(chunk_ids),
            "citations": citations,
            "evidences": evidences,
        })
        if resolved:
            for cid in chunk_ids:
                if cid not in all_ids:
                    all_ids.append(cid)

    any_hit = bool(all_ids)
    rag_out = {
        "task_version_id": tv,
        "query": whole_query,
        "multi_question": True,
        "n_sub_questions": len(sub_questions),
        "resolved": any_hit,
        "reason": "OK" if any_hit else "INSUFFICIENT_EVIDENCE",
        # 汇总元数据供响应层按核验结果展示来源。
        "evidences": [{"evidence_id": e["evidence_id"],
                       "title": e["title"],
                       "locator": e["locator"],
                       "reason": e["reason"],
                       "summary": e["summary"]}
                      for item in sub_results for e in item["evidences"]],
        "retrieval_status": "HIT" if any_hit else "MISS_NO_MATCH",
        "data_source": "authorized_course_material" if any_hit else "none",
        "sub_questions": sub_results,
    }
    return {"evidence_refs": all_ids,
            **with_info(state, rag_search_output=rag_out)}


def make_ask_step_knowledge(runtime: ToolRuntime, rag_service=None):
    """通过授权检索服务或合成工具路径收集候选证据。"""
    def ask_step_knowledge(state: AgentState) -> Dict[str, Any]:
        if rag_service is not None:
            tv = state.get("task_version_id") or ""
            query = info(state, "user_message", "")
            sub_questions = split_questions(query)
            if len(sub_questions) > 1:
                return _ask_multi_question(state, rag_service, tv, query, sub_questions)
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
                           "citations": citations,
                           "user_query": query}
                if ids:
                    rag_out["retrieval_status"] = "HIT"
                    rag_out["data_source"] = "authorized_course_material"
                else:
                    rag_out["retrieval_status"] = "MISS_NO_MATCH"
                    rag_out["data_source"] = "none"
                    # 任务书是独立授权来源，降级时明确标注。
                    fb = None if info(state, "courseware_task") else _task_step_fallback(runtime, state, query)
                    rag_out["task_step_fallback"] = fb
                    if fb:
                        rag_out["retrieval_status"] = "MISS_TASKBOOK_FALLBACK"
                        rag_out["data_source"] = "current_task_book"
                return {"evidence_refs": ids,
                        **with_info(state, rag_search_output=rag_out)}
            except ContractError as exc:
                # 保留发布闸门与授权错误的原始分类。
                return _error(state, exc)
            except Exception as exc:  # noqa: BLE001 - degrade, never fabricate
                return _error(state, ContractError(FailCode.FAIL_LLM_ROUTE,
                              "RAG 检索未取得已授权依据：" + type(exc).__name__))
        try:
            # 合成工具路径使用固定候选数。
            out = dispatch(runtime, "search_lesson_materials", {
                "task_version_id": state.get("task_version_id") or "",
                "query": info(state, "user_message", ""),
                "top_k": 3,
            }, called_by_model=True)
            ids = [e["evidence_id"] for e in out["evidences"]]
            return {"evidence_refs": ids, **with_info(state, search_output=out)}
        except ContractError as exc:
            return _error(state, exc)
    return ask_step_knowledge


def _verify_multi_question_citations(state: AgentState, rag_service,
                                     rag_out: Dict[str, Any]) -> Dict[str, Any]:
    """独立核验各子问题，保留通过核验的回答及失败诊断。"""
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
    sub_answers: List[Dict[str, Any]] = []
    model_calls = []

    for pos, item in enumerate(subs, start=1):
        # 兼容历史 checkpoint 中缺失的序号。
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
        # 分别记录检索候选与已核验引用。
        per_sub.append({"sub_query": q,
                        "answerable": bool(ok),
                        "reason": reason,
                        "retrieved_chunk_ids": list(own_ids),
                        "verified_chunk_ids": own_ids if ok else [],
                        "answer": "" if ok else SUBQ_NO_EVIDENCE_TEXT})
        if ok:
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
    # 公开 chunk_ids 仅包含核验通过的引用。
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
    """核对课次与证据归属，生成已核验的回答或明确的失败状态。"""
    def verify_citations(state: AgentState) -> Dict[str, Any]:
        # A failed retrieval already carries the error and has cleared evidence_refs.
        if state.get("error_code"):
            return {}
        if rag_service is not None:
            rag_out = info(state, "rag_search_output")
            if rag_out and rag_out.get("task_version_id") != state.get("task_version_id"):
                patch = _error(state, ContractError(
                    FailCode.FAIL_LLM_ROUTE, "检索结果与当前课次版本不一致。"))
                patch["node_exec_info"].update(
                    data_source="none", failure_kind="CITATION_VERIFICATION_FAILED",
                    rag_verification={"all_resolved": False, "reason": "TASK_VERSION_MISMATCH"})
                return patch
            # 多问题独立核验各自检索结果，核验通过后再生成正文。
            if isinstance(rag_out, dict) and rag_out.get("multi_question"):
                return _verify_multi_question_citations(state, rag_service, rag_out)
            ids = [e["evidence_id"] for e in (rag_out or {}).get("evidences", [])]
            if not rag_out or not ids:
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
            assembled = _assemble_verified_answer(
                rag_service, str(rag_out.get("user_query") or rag_out.get("query") or ""),
                list(rag_out.get("citations") or []),
                rag_out["evidences"])
            patch = with_info(state, verified_evidence_ids=ids,
                              rag_verification={"all_resolved": True,
                                                "checked": _as_field(ver, "checked", 0),
                                                "reason": _as_field(ver, "reason", "")},
                              answer=assembled["answer"])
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
