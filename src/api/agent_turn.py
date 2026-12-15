# -*- coding: utf-8 -*-
"""V2-R22C5-W4-1：POST /api/agent/turn 的完整语义（从 src/api/app.py 原样平移）。

这是 app.py 里最长的一段业务代码（改造前约 280 行）。平移后它不再和路由
派发混在一起，但仍**完整保留**以下契约：

  * mode = start / turn / resume 三态，非法值 FAIL_SCHEMA；
  * thread_id 必填，缺失 FAIL_SCHEMA；
  * 每请求新建一个 SqliteSaver/持久 Checkpointer，绑定同一个 checkpoint 文件；
  * RAG 检索服务按服务端配置装配（来源、query_mode、material_scope、
    发布资格注册表都指向**核心库**）；
  * 写通道 auto（困难 / 异常由图自己判定），人工确认后才落库；
  * **A-D1 / R22C1 提案归属校验在 app.invoke 之前**，且 FAIL-CLOSED
    （见 _authorize_pending）；
  * 响应字段集合一个都不少（前端与验收脚本都依赖），包括可观测面
    rag_task_version_id / rag_publish_check / rag_layer1_check / sub_questions。

为什么归属校验必须留在这里而不是挪进节点
--------------------------------------
CANCEL 走 end_without_write，根本不调用写工具，所以工具层里的 owner 检查
对 CANCEL 不生效。第二个人知道别人的 thread_id 就能把别人的待确认提案
CANCEL 掉（HTTP 200，静默作废）。因此校验必须在**图移动之前**、在 HTTP 层
的唯一恢复入口上完成。R22C1 把决策收进 src/agent/proposal_ownership 并改成
fail-closed；本模块只是调用它，不重新实现判定。

恢复入口覆盖（R22C1 要求"继续覆盖所有恢复入口"）
------------------------------------------------
恢复入口只有一处：mode == "resume" 且 confirm_action ∈ {CONFIRM, CANCEL, MODIFY}。
dispatch 里所有 resume 请求都走同一个 turn()，所以归属校验无法被绕过。
tests/unit/test_r22c5_http_equivalence.py::test_r22c1_ownership_still_covers_all_resume_entries
对整个动作集合逐一断言。
"""
from __future__ import annotations

import re
from typing import Any, Dict, Optional

from src.contracts import ConfirmAction, ContractError, FailCode, TrustedContext
from src.agent.graph import build_graph
from src.agent.checkpointer import make_checkpointer
from src.agent.nodes import DeterministicRouter
from src.agent import proposal_ownership as POWN
from src.agent.courseware_answer import courseware_hint
from src.agent.safety_screen import ADVISORY_STOP
from src.persistence import target as TGT
from src.rag.source import build_rag_service, library_available
from langgraph.types import Command
from src.teaching.course_assistant import ChapterRAG, THREAD_PREFIX, chapter_context, scoped_thread
from src.teaching.student_facts import StudentFactsService


#: RAG-EVIDENCE-SELECTION-04 / Round 21-D：响应层引用条数的默认值。
#: 与 src/agent/runner.py 的同名常量一致；这里保留是为了让 app._rag_citation_limit
#: 这个**模块级兼容入口**继续可导入（tests/unit/test_round21d_topk_unpin.py）。
DEFAULT_RAG_CITATION_LIMIT = 3


def rag_citation_limit(rag_service: Any) -> int:
    """返回本次响应允许带出的引用条数（服务端配置优先，默认 3）。"""
    try:
        v = int(getattr(rag_service, "answer_citation_k",
                        DEFAULT_RAG_CITATION_LIMIT))
    except (TypeError, ValueError):
        return DEFAULT_RAG_CITATION_LIMIT
    return v if v > 0 else DEFAULT_RAG_CITATION_LIMIT


def interrupt_value(st) -> Optional[Dict[str, Any]]:
    for task in st.tasks:
        for it in getattr(task, "interrupts", ()) or ():
            return it.value
    return None


def _escalation_context(value, context):
    fields = {"ai_hint", "tried_methods", "student_note"}
    if not isinstance(value, dict) or value.keys() - fields:
        raise ContractError(FailCode.FAIL_SCHEMA, "invalid escalation_context fields")
    inputs = {field: value.get(field, "") for field in sorted(fields)}
    if any(not isinstance(text, str) or len(text) > 500 for text in inputs.values()):
        raise ContractError(FailCode.FAIL_SCHEMA, "escalation_context fields must be text up to 500 characters")
    step = {"index": context["current_step_index"], "title": context["current_step_title"]}
    return {**context, **{field: text.strip() for field, text in inputs.items()},
            "current_step": step if step["index"] is not None else None}


class AgentTurnService:
    """Agent 一轮对话的完整 HTTP 语义。一个实例 = 一套已装配的依赖。"""

    def __init__(self, *, session_factory, extended, router_factory,
                 router_mode: str, vision_factory, vision_mode: str,
                 rag_source: str, rag_query_mode: str,
                 material_scope_for, library, state_reader,
                 ckpt_path: str, db_path: str, json_response):
        self.Session = session_factory
        self.extended = extended
        self.router_factory = router_factory
        self.router_mode = router_mode
        self.vision_factory = vision_factory
        self.vision_mode = vision_mode
        self.rag_source = rag_source
        self.rag_query_mode = rag_query_mode
        self.material_scope_for = material_scope_for
        self.library = library
        self.state = state_reader
        self.ckpt_path = ckpt_path
        self.db_path = db_path
        self._json = json_response
        self.use_rag = (rag_source != "none")
        self.facts = StudentFactsService(self.Session, self.extended.Session)

    # ------------------------------------------------------------------
    def turn(self, ctx: TrustedContext, body: Dict[str, Any]):
        mode = str(body.get("mode") or "start")
        if mode not in ("start", "turn", "resume"):
            raise ContractError(FailCode.FAIL_SCHEMA,
                                "mode must be start, turn or resume")
        thread_id = str(body.get("thread_id") or "").strip()
        if not thread_id:
            raise ContractError(FailCode.FAIL_SCHEMA, "thread_id is required")
        lesson_id = body.get("lesson_id")
        chapter_task = None
        context = None
        escalation = None
        graph_thread = thread_id
        if "lesson_id" in body:
            if (not isinstance(lesson_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", lesson_id)
                    or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", thread_id)):
                raise ContractError(FailCode.FAIL_SCHEMA, "invalid classroom context")
            chapter_task, run_id, context = chapter_context(
                self.Session, ctx, lesson_id, facts=self.facts,
                resource_tree=self.extended.resource_tree)
            task_version_id = chapter_task["version_id"]
            graph_thread = scoped_thread(ctx, lesson_id, task_version_id, thread_id)
        else:
            if thread_id.startswith(THREAD_PREFIX):
                raise ContractError(FailCode.FAIL_AUTHZ, "reserved classroom thread")
        if "escalation_context" in body:
            if context is None or mode == "resume":
                raise ContractError(FailCode.FAIL_SCHEMA, "escalation requires a classroom message")
            if not run_id:
                raise ContractError(FailCode.FAIL_BUSINESS_VALIDATION, "请先领取本课次实训任务")
            escalation = _escalation_context(body["escalation_context"], context)
        runtime = self.state.runtime(ctx)
        cfg = {"configurable": {"thread_id": graph_thread}}
        # A fresh SqliteSaver per request, bound to the SAME persistent file:
        # no cross-thread connection sharing, and the checkpoint survives
        # both HTTP requests and a full server restart.
        with make_checkpointer(TGT.checkpoint_ref(self.ckpt_path)) as cp:
            router = (self.router_factory() if self.router_factory is not None
                      else DeterministicRouter())
            # RAG-REAL-DEFAULT-01: 真实教学资产库是默认知识来源。来源只能来自系统
            # 配置（构造参数 / V2_RAG_SOURCE），绝不读请求体/query/header。真实库
            # 未命中或不可用都**不会**静默改用合成语料冒充真实引用。
            # RAG-REAL-AUTHZ-02：检索服务必须拿到**同一个**授权集合，
            # 否则「SELECT 拉不到但引用能回查」「检索受限但 preview 直出」这类
            # 缝隙就会出现。scope 只由服务端 ctx 推导，客户端无法注入。
            # V2-D02 / L1 第 2 层：发布资格注册表必须指向**核心库**（D-01 教师
            # 发布真正写入的地方），而不是资产库 assets/real/library.db。
            #
            # 这是 L1 的生产装配点：不传 publish_session_factory 时，
            # library_service 会回退到「按 db_path 打开资产库」的旧口径 ——
            # 于是教师新发布的任务在 RAG 眼里永远"未发布"，学生就该课次
            # 问 AI 会被 fail-closed 拒绝（Agent C 独立实测确认过这个回退）。
            # 传 self.Session（核心库 session 工厂）后，注册表读的是同一张
            # published_tasks 表，且只认 status='published'（草稿不可见）。
            if chapter_task is None:
                rag_service = build_rag_service(
                    self.rag_source, ctx, db_path=self.library.db_path,
                    material_scope=self.material_scope_for(ctx),
                    query_mode=self.rag_query_mode,
                    publish_session_factory=self.Session)
            else:
                rag_service = ChapterRAG(self.Session, ctx, lesson_id, task_version_id,
                                         answerer=getattr(router, "courseware_answerer", None),
                                         current_step=context["current_step_title"])
                if mode != "start":
                    checkpoint = cp.get_tuple(cfg)
                    if checkpoint is None:
                        raise ContractError(FailCode.FAIL_NOT_FOUND, "classroom thread not found")
                    prior = checkpoint.checkpoint.get("channel_values", {}).get("node_exec_info") or {}
                    rag_service.recent = prior.get("verified_evidence_ids") or []
            library_ok = library_available(self.library.db_path)
            app = build_graph(runtime, checkpointer=cp, router=router,
                              rag_service=rag_service,
                              write_kind="auto",
                              anomaly_service=self.extended.anomaly)
            # Round-7: mode="turn" is another user message on the SAME thread_id.
            # The checkpoint (not Python memory) carries the context, so the GUI
            # can demo a real multi-turn conversation across HTTP requests.
            if mode in ("start", "turn"):
                # Only the authorized resume path may advance a paused confirmation.
                if interrupt_value(app.get_state(cfg)) is not None:
                    return self._json(409, {"ok": False, "message": "finish confirmation before continuing"})
                node_info = {"user_message": str(body.get("message") or "")}
                if chapter_task is not None:
                    node_info["courseware_task"] = chapter_task
                    if escalation is not None:
                        node_info["escalation_context"] = escalation
                    else:
                        node_info["courseware_lookup"] = rag_service.names_source(node_info["user_message"])
                # Phase 02: ONE real vision call per turn, BEFORE the graph runs.
                # Doing it here (not inside a node) keeps the graph's node set,
                # state shape and conditional edges byte-identical to Phase 01,
                # so every existing checkpoint-recovery test keeps its meaning.
                obs = self._observe_for_turn(body)
                if obs is not None:
                    from src.agent import write_router as WR
                    node_info[WR.VISION_KEY] = obs
                    # Phase 02: the image observation must be auditable too. The
                    # trace whitelist is frozen (tests/unit/test_contracts.py),
                    # so we do NOT add a field: the image fingerprint travels in
                    # evidence_ids and the outcome in response_status. Raw bytes,
                    # base64 and the file path never reach the trace.
                    try:
                        runtime.emit(
                            tool_name="vision_observe",
                            response_status=("ok" if obs.get("ok")
                                             and not obs.get("degraded")
                                             else "degraded"),
                            validation_result=str(obs.get("reason") or "PASS"),
                            evidence_ids=[x for x in [obs.get("image_sha256_12")] if x],
                            model_id=str(obs.get("model_id") or ""),
                            thread_id=thread_id,
                            training_run_id=self.state.run_id(ctx))
                    except Exception:
                        pass
                state = {
                    "intent": "UNKNOWN",
                    "training_run_id": run_id if chapter_task else self.state.run_id(ctx),
                    "task_version_id": task_version_id if chapter_task else self.state.task_version(ctx),
                    "evidence_refs": [], "pending_proposal": None, "error_code": None,
                    "node_exec_info": node_info,
                }
                result = app.invoke(state, cfg)
            else:
                action = str(body.get("confirm_action") or ConfirmAction.CANCEL.value)
                try:
                    action = ConfirmAction(action).value
                except ValueError:
                    raise ContractError(FailCode.FAIL_SCHEMA, "invalid confirm_action")
                # ------------------------------------------------------------------
                # A-D1 (V2-R22C0-SECURITY): ownership check BEFORE the graph moves.
                #
                # R22C1 (V2-R22C1-SECURITY-HARDENING-DOCS): the ownership
                # decision now lives in ONE place (src/agent/proposal_ownership)
                # and is FAIL-CLOSED. C0 let a proposal with no owner field
                # through ("if owner and ..."), which kept the historical
                # hole open for every checkpoint written before the fix.
                # The resolver still recovers those legacy proposals - but only
                # when the server can PROVE ownership from training_runs (or
                # from an already-committed record), never from the client.
                # ------------------------------------------------------------------
                snapshot = app.get_state(cfg)
                pending = (snapshot.values or {}).get("pending_proposal") or {}
                self._authorize_pending(ctx, pending)
                if "expected_operation_id" in body:
                    expected = body["expected_operation_id"]
                    if not isinstance(expected, str) or not expected.strip():
                        raise ContractError(FailCode.FAIL_SCHEMA, "invalid expected_operation_id")
                    if expected != pending.get("operation_id"):
                        return self._json(409, {
                            "ok": False, "message": "confirmation target changed",
                            "detail": {"reason_code": "confirmation_target_changed"},
                        })
                    if interrupt_value(snapshot) is None:
                        previous = (snapshot.values.get("node_exec_info") or {}).get("confirm_action")
                        if snapshot.next or previous != action:
                            return self._json(409, {
                                "ok": False, "message": "confirmation is no longer pending",
                                "detail": {"reason_code": "confirmation_not_pending"},
                            })
                        # Replay the completed result after a lost response without moving the graph.
                        result = snapshot.values
                    else:
                        result = app.invoke(Command(resume={"confirm_action": action}), cfg)
                else:
                    result = app.invoke(Command(resume={"confirm_action": action}), cfg)
            st = app.get_state(cfg)
            info = result.get("node_exec_info") or {}
            prop = st.values.get("pending_proposal") or {}
            # RAG-REAL-DEFAULT-01: 有界真实引用清单，只来自本轮真实库检索的
            # last_search（不是新的 AgentState 字段；每次请求构造独立服务实例）。
            last = getattr(rag_service, "last_search", None)
            # RAG-EVIDENCE-SELECTION-04：引用上限取服务端配置（默认 3），
            # 不硬编码，避免响应层把服务层已放行的引用又截掉。
            rag_citations = list((last or {}).get("rag_provenance") or [])[
                :rag_citation_limit(rag_service)]
            # RAG-MULTI-QUESTION-20：多问句时 last_search 只是**最后一个**子问题
            # 的检索结果，可能是「无证据」那条，直接用它会让有依据的子问题
            # 引用丢失。这里改从节点的结构化披露里按子问题汇总。
            multi_subs = info.get("sub_questions") if isinstance(info, dict) else None
            if multi_subs:
                merged = []
                for s in multi_subs:
                    for cid in (s.get("chunk_ids") or []):
                        if cid not in merged:
                            merged.append(cid)
                if merged:
                    # provenance 优先用 last_search（单子问题时它是对的）；
                    # 多子问题时 last_search 只是**最后一个**子问题的检索，
                    # 因此从节点输出的 rag_search_output.evidences 取，
                    # 那里每条都带真实 title/locator/reason（不伪造来源）。
                    prov = list((last or {}).get("rag_provenance") or [])
                    by_id = {str(p.get("chunk_id")): p for p in prov}
                    rag_out = info.get("rag_search_output") or {}
                    for e in (rag_out.get("evidences") or []):
                        cid = str(e.get("evidence_id"))
                        if cid and cid not in by_id:
                            by_id[cid] = {"chunk_id": cid,
                                          "title": e.get("title"),
                                          "locator": e.get("locator"),
                                          "reason": e.get("reason")}
                    agg = [by_id[c] for c in merged if c in by_id]
                    if agg:
                        rag_citations = agg[:rag_citation_limit(rag_service)]
            # Only publish citations that survived the graph's independent verification.
            verified_ids = set(result.get("evidence_refs") or [])
            if result.get("error_code"):
                verified_ids.clear()
            rag_citations = [
                citation for citation in rag_citations
                if citation["chunk_id"] in verified_ids
            ]
            # 真实库不可用 + 知识类提问：给明确、可观测的错误，不伪装成合成引用。
            # 非知识类提问（写困难/进度/异常）不经过 RAG 节点，保持原有答案。
            lib_unavailable = (chapter_task is None and self.rag_source == "library" and not library_ok
                               and result.get("intent") == "ASK_STEP_KNOWLEDGE")
            if lib_unavailable:
                answer = ("真实教学资产库不可用（未找到 %s）；已停止知识检索，"
                          "不会改用合成资料冒充真实引用。" % self.library.db_path)
                error_code = FailCode.FAIL_DB.value
                retrieval_status = "REAL_LIBRARY_UNAVAILABLE"
                data_source = "none"
                failure_kind = "REAL_LIBRARY_UNAVAILABLE"
                failure_reason = ("real library db missing: %s; explicit fail, "
                                  "no synthetic fallback" % self.library.db_path)
            else:
                answer = info.get("answer", "")
                error_code = result.get("error_code")
                retrieval_status = info.get("retrieval_status")
                data_source = info.get("data_source")
                failure_kind = info.get("failure_kind")
                failure_reason = info.get("failure_reason")
            notice = info.get("safety_notice") or {}
            chapter_stop = chapter_task is not None and (notice.get("tier") == "A" or notice.get("level") == "STOP")
            if chapter_task is None:
                extra = {"difficulty_count": runtime.repo.count_difficulties(),
                         "audit_count": runtime.repo.count_audits(),
                         "anomaly_report_count": self.extended.anomaly.count_reports(),
                         "anomaly_audit_count": self.extended.anomaly.count_audits()}
            else:
                verified = set(info.get("verified_evidence_ids") or result.get("evidence_refs") or [])
                rag_citations = [rag_service.retrieved_sources[c["chunk_id"]]
                                 for c in rag_citations if c["chunk_id"] in verified]
                hint = None
                if chapter_stop:
                    answer = ADVISORY_STOP
                    rag_citations = []
                else:
                    claims = info.get("answer_claims") or [
                        claim for sub in (info.get("sub_answers") or []) for claim in sub["claims"]]
                    hint = courseware_hint(rag_citations, claims)
                rag_citations = [{k: c[k] for k in ("chunk_id", "title", "locator", "reason", "position", "kind")}
                                 for c in rag_citations]
                model_calls = info.get("answer_model_calls") or []
                degraded = (info.get("route_meta") or {}).get("degraded") or any(
                    call.get("reason") for call in model_calls)
                extra = {"lesson_id": lesson_id,
                         "chapter_context": context,
                         "hint": hint,
                         "safety_tier": notice.get("tier"),
                         "model_status": "DEGRADED" if degraded else self.router_mode.upper(),
                         "answer_mode": info.get("answer_mode"),
                         "answer_model_calls": model_calls}
                if failure_kind == "RETRIEVAL_MISS" and not chapter_stop:
                    reason = (info.get("rag_search_output") or {}).get("reason")
                    if reason == "clarify":
                        answer = "请补充你想了解的设备、步骤或术语，我会在本章课件中查找。"
                        retrieval_status = "CLARIFY"
                    else:
                        answer = "本章课件和配套资料没有找到可支持这个问题的内容。"
            return self._json(200, {
                **extra, "ok": True, "mode": mode, "thread_id": thread_id,
                "identity": ctx.masked(),
                "intent": result.get("intent"),
                "answer": answer,
                "next": list(st.next),
                "interrupt_value": interrupt_value(st),
                "operation_id": prop.get("operation_id"),
                "proposal_id": prop.get("proposal_id"),
                "confirm_action": info.get("confirm_action"),
                "created": (info.get("write_output") or {}).get("created"),
                "readback_found": info.get("readback_found"),
                "error_code": error_code,
                # Round-6: safety posture is part of the API contract, so a UI
                # cannot drop the advisory while still showing the record.
                "safety_level": notice.get("level"),
                "safety_advisory": ADVISORY_STOP if chapter_stop else notice.get("advisory"),
                # Round-7: which channel did the server actually take (difficulty
                # vs anomaly) and how many anomaly rows exist. A UI must be able
                # to show "this went to the safety channel" without guessing.
                "write_kind": info.get("write_kind"),
                # Round-8 (m04212 task 1): the page must be able to say TRUTHFULLY
                # which brain answered this turn, and whether the real model
                # actually answered or silently degraded. A UI that shows a
                # "real AI" badge on a degraded turn would be a lie.
                "router_mode": self.router_mode,
                "router_is_local_substitute": self.router_mode != "real_model",
                "router_degraded": bool((info.get("route_meta") or {}).get("degraded"))
                if isinstance(info.get("route_meta"), dict) else False,
                "router_reason": (info.get("route_meta") or {}).get("reason")
                if isinstance(info.get("route_meta"), dict) else None,
                "route_meta": info.get("route_meta"),
                "rag_enabled": chapter_task is not None or self.use_rag,
                # RAG-REAL-DEFAULT-01: 真实库默认 + 可控回退 + 真实引用可回查。
                "rag_source": "courseware" if chapter_task is not None else self.rag_source,
                # RAG-QUALITY-GATE-05：本次 Agent 检索实际使用的查询处理模式（观测）。
                "rag_query_mode": self.rag_query_mode,
                "rag_library_available": library_ok,
                # V2-D02 / L1 可观测面（Agent C 独立验收所需，只读）。
                # 为什么必须在 HTTP 响应里：L1 的修复效果无法只靠"答案有没有内容"
                # 判断 —— 若学生实际问的是旧任务 TV-SYN-001，检索当然会命中，
                # 看上去"正常"，实则新任务从未被验证过。只有把"本轮实际使用的
                # task_version_id"暴露出来，验收才能断言它 == 教师刚发布的版本。
                # 这些字段只读、不含身份明文，且不参与任何授权判断。
                "rag_task_version_id": task_version_id if chapter_task else self.state.task_version(ctx),
                "rag_publish_check": getattr(rag_service, "last_publish_check", None)
                if rag_service is not None else None,
                # 第 1 层（班级白名单）来源：real_publish / synthetic_fallback / denied。
                # 由 Agent A 在 library_service 侧提供；缺失时为 None（向后兼容）。
                "rag_layer1_check": getattr(rag_service, "last_layer1_check", None)
                if rag_service is not None else None,
                "rag_citations": rag_citations,
                # RAG-MULTI-QUESTION-20：多问句的结构化披露（程序可读）。
                # 单问题/非知识路径为 None，保持向后兼容。
                "sub_questions": (info.get("sub_questions")
                                  if isinstance(info, dict) else None),
                # Round-9 req.5: "the search found nothing" and "the model/route
                # broke" are different answers. A UI must be able to say which.
                "retrieval_status": retrieval_status,
                "data_source": data_source,
                "failure_kind": failure_kind,
                "failure_reason": failure_reason,
                # Phase 02: what the vision model ACTUALLY reported this turn.
                # Only a bounded observation (no pixels, no bytes) is returned.
                "vision": None if chapter_stop else self._vision_public(info.get("vision_observation")),
                "vision_mode": self.vision_mode,
            })

    # ------------------------------------------------------------------
    def _authorize_pending(self, ctx: TrustedContext, pending: Dict[str, Any]) -> None:
        """A-D1 / R22C1：恢复入口的提案归属校验（fail-closed）。

        抽取成独立方法只为可读性；判定逻辑一字未改，仍然是
        proposal_ownership.authorize_proposal() + is_resumable()。
        """
        allowed, _evidence, why = POWN.authorize_proposal(
            pending, ctx, core_session_factory=self.Session,
            business_session_factory=self.extended.Session)
        if not allowed:
            raise ContractError(
                FailCode.FAIL_AUTHZ, POWN.failure_message(why),
                detail={"proposal_id": why.get("proposal_id"),
                        "operation_id": why.get("operation_id"),
                        "reason": why.get("reason"),
                        "evidence": why.get("evidence")})
        # R22C1: ownership proven, but a pre-C0 checkpoint may still lack
        # the fields the write path requires (Proposal.owner_user_id is
        # required). Say so at the resume entry instead of letting the
        # graph raise a bare pydantic ValidationError -> FAIL_DB 500.
        if pending and not POWN.is_resumable(pending):
            raise ContractError(
                FailCode.FAIL_BUSINESS_VALIDATION,
                POWN.failure_message({"reason": "legacy_proposal_incomplete"}),
                detail={"proposal_id": pending.get("proposal_id"),
                        "operation_id": pending.get("operation_id"),
                        "missing": POWN.resumability_gap(pending),
                        "reason": "legacy_proposal_incomplete"})

    # ------------------------------------------------------------------
    # ---------- Phase 02: multi-modal helpers ----------
    def _observe_for_turn(self, body: Dict[str, Any]):
        """Observe the image supplied with this turn, or None for text-only turns.

        Returns None (not a degraded dict) when no image was supplied so that
        every pre-existing text-only request keeps its exact old behaviour.
        """
        scene = body.get("image_scene")
        path = body.get("image_path")
        b64 = body.get("image_base64")
        if not (scene or path or b64):
            return None
        from src.vision.observe import observe_image
        client = self.vision_factory() if self.vision_factory is not None else None
        return observe_image(client, scene=scene, image_path=path,
                             image_base64=b64)

    @staticmethod
    def _vision_public(obs: Any) -> Optional[Dict[str, Any]]:
        """Bounded, PII-free projection of the observation for the HTTP response."""
        if not isinstance(obs, dict) or not obs:
            return None
        return {
            "ok": bool(obs.get("ok")),
            "degraded": bool(obs.get("degraded")),
            "reason": obs.get("reason"),
            "image_ref": obs.get("image_ref"),
            "image_sha256_12": obs.get("image_sha256_12"),
            "model_id": obs.get("model_id"),
            "visible_objects": list(obs.get("visible_objects") or [])[:8],
            "hazard_signals": list(obs.get("hazard_signals") or [])[:8],
            "confidence": obs.get("confidence"),
            "is_clear": obs.get("is_clear"),
            "uncertainty": obs.get("uncertainty"),
            "latency_ms": obs.get("latency_ms"),
        }
