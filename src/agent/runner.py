"""One-turn runner + CLI used by the two-process persistence test.

Integration-upgrade CLI flags (default RAG source = real teaching library;
  every other integration flag defaults OFF -> test_F07 baseline intact):
  --credential-file  -> RealModelRouter (real DeepSeek flash intent routing)
  --force-intent     -> DeterministicRouter(forced=...) for offline E2E replay
  --use-rag          -> EXPLICIT legacy synthetic CH-SYN-* RAG (rollback)
  --rag-source       -> library(default) | synthetic | none; env V2_RAG_SOURCE also works
  --write-kind anomaly + --anomaly-payload JSON -> anomaly bounded-context write
  --write-kind auto     -> real model decides difficulty vs anomaly per turn (Round-5)
  --mode turn           -> another user message on the SAME thread (Round-6 multi-turn)
  --image-scene NAME    -> Phase 02: observe a synthetic scene with the REAL vision model
  --image-path P        -> Phase 02: observe a local PNG file (never a teaching-asset dir)
  --image-base64 B64    -> Phase 02: observe raw base64 / data-URL image bytes
                           (no image flag at all -> text-only behaviour, unchanged)

Usage (subprocess, unchanged for the 120-test baseline):
  python scripts/agent_turn.py --mode start  --biz-db P --ckpt-db Q --thread-id T \
        --message "..." --training-run-id TR [--task-version-id TV]
  python scripts/agent_turn.py --mode resume --biz-db P --ckpt-db Q --thread-id T \
        --confirm-action CONFIRM
"""
from __future__ import annotations
import argparse
import json
import os
import sys
import warnings
from typing import Any

warnings.filterwarnings("ignore", category=PendingDeprecationWarning)

from langgraph.types import Command

from src.contracts import TrustedContext, JsonlTraceSink, ConfirmAction
from src.persistence import make_engine, make_session_factory, init_db, seed_synthetic_p01, TrainingRepository
from src.persistence.seed import SYN
from src.tools.runtime import ToolRuntime
from src.agent.graph import build_graph
from src.agent.checkpointer import make_checkpointer

# 100% synthetic anomaly sample. No real student data ever leaves this process.
# The DEFAULT knowledge source, however, is the REAL teaching asset library
# (SAFE-only, provenance kept); synthetic / none are explicit rollback modes.
#: RAG-EVIDENCE-SELECTION-04 / Round 21-D：响应层引用上限的来源。
#: 以前这里硬编码 [:3]，导致「服务层放行了 10 条引用、用户侧只看到 3 条」——
#: 候选/引用扩容的收益在响应层被悄悄吃掉。现在统一从服务端配置读取，
#: 服务对象没有该属性时回落到 3（等价于改造前的行为，逐字节不变）。
DEFAULT_RAG_CITATION_LIMIT = 3


def _rag_citation_limit(rag_service: Any) -> int:
    """返回本次响应允许带出的引用条数（服务端配置优先，默认 3）。"""
    try:
        v = int(getattr(rag_service, "answer_citation_k",
                        DEFAULT_RAG_CITATION_LIMIT))
    except (TypeError, ValueError):
        return DEFAULT_RAG_CITATION_LIMIT
    return v if v > 0 else DEFAULT_RAG_CITATION_LIMIT


DEFAULT_ANOMALY_PAYLOAD = {
    "reporter_run_id": SYN["run_a"],
    "category": "SAFETY",
    "severity": 2,
    "description": "第二步上电时急停按钮位置与操作顺序仍不清楚（合成样例）",
    "image_ref": "synthetic/step2.png",
    "extracted_features": {"has_emergency_stop": True, "step": 2},
}


def make_runtime(biz_db: str, trace_path: str = None, *, fresh: bool = False):
    # Round-9: single resolver; V2_PG_CORE_DSN switches this to real PostgreSQL.
    from src.persistence import target as TGT
    url = TGT.core_url(biz_db)
    eng = make_engine(url)
    sf = make_session_factory(eng)
    if fresh:
        init_db(eng, seed_synthetic_p01)
    ctx = TrustedContext.from_session(
        SYN["student_a"], "student", SYN["tenant"], [SYN["class_1"]],
        "TRC-AGENT", "REQ-AGENT")
    sink = JsonlTraceSink(trace_path) if trace_path else None
    return ToolRuntime(ctx=ctx, repo=TrainingRepository(sf), trace=sink)


def _seed_business_once(session):
    """Idempotent seed guard: process restart must not duplicate equipment rows."""
    from sqlalchemy import func, select
    from src.business import EquipmentRow
    n = int(session.execute(select(func.count(EquipmentRow.id))).scalar_one())
    if n > 0:
        return
    from src.business import seed_business
    seed_business(session)


def make_anomaly_service(biz_db: str):
    """Separate business-domain SQLite file (mirrors src/api/extended.py:41-63)."""
    from src.business import (make_engine as bus_engine,
                              make_session_factory as bus_sf,
                              init_db as bus_init, AnomalyService)
    # Round-9: single resolver; V2_PG_BIZ_DSN switches this to real PostgreSQL.
    from src.persistence import target as TGT
    url = TGT.business_url(biz_db)
    eng = bus_engine(url)
    sf = bus_sf(eng)
    bus_init(eng, _seed_business_once)
    return AnomalyService(sf)


def _make_router(kw):
    cred = kw.get("credential_file") or ""
    if cred:
        from .model_router import make_real_router
        return make_real_router(cred, base_url=kw.get("base_url") or None,
                                model=kw.get("model") or "deepseek-flash")
    forced = kw.get("force_intent") or ""
    if forced:
        from . import nodes as N
        return N.DeterministicRouter(forced=forced)
    return None  # build_graph default = DeterministicRouter (LOCAL SUBSTITUTE)


def run(mode: str, biz_db: str, ckpt_db: str, thread_id: str, **kw) -> dict:
    fresh = (mode == "start")
    runtime = make_runtime(biz_db, kw.get("trace_path"), fresh=fresh)
    cfg = {"configurable": {"thread_id": thread_id}}
    router = _make_router(kw)
    # RAG-REAL-DEFAULT-01: the real teaching asset library is the default for
    # the Agent main graph; "synthetic" / "none" are EXPLICIT rollback modes
    # (constructor/env only, never from a request body). A real-library miss or
    # an unavailable DB never silently degrades to the synthetic corpus.
    from src.rag.source import (build_rag_service, library_available,
                                  resolve_rag_source)
    source = resolve_rag_source(rag_source=kw.get("rag_source"), use_rag=kw.get("use_rag"))
    library_path = kw.get("library_db_path")
    # RAG-REAL-AUTHZ-02: the SAME per-class material scope the HTTP layer uses.
    # Derived from runtime.ctx (server-side identity) only; a caller cannot pass
    # a scope in kw because there is nowhere in this signature to put one.
    from src.authz import resolve_material_scope
    with runtime.repo.Session() as _authz_session:
        material_scope = resolve_material_scope(_authz_session, runtime.ctx)
    # RAG-QUALITY-GATE-05：查询处理模式（baseline/improved）由服务端配置决定，
    # 默认 baseline；这里透传，绝不由请求体控制。
    rag_service = build_rag_service(source, runtime.ctx, db_path=library_path,
                                    material_scope=material_scope,
                                    query_mode=kw.get("rag_query_mode"))
    library_ok = library_available(library_path)
    write_kind = kw.get("write_kind") or "difficulty"
    anomaly_service = (make_anomaly_service(biz_db)
                       if write_kind in ("anomaly", "auto") else None)
    # Round-9: V2_PG_CKPT_DSN makes this a REAL PostgresSaver (HALT-4).
    from src.persistence import target as TGT
    saver = make_checkpointer(TGT.checkpoint_ref(ckpt_db))
    def _graph(cp):
        return build_graph(runtime, checkpointer=cp, router=router,
                           rag_service=rag_service, write_kind=write_kind,
                           anomaly_service=anomaly_service)
    # SqliteSaver.from_conn_string returns a context manager.
    if hasattr(saver, "__enter__"):
        with saver as cp:
            return _invoke(_graph(cp), runtime, cfg, mode, kw, fresh, anomaly_service,
                           source, library_ok, rag_service)
    return _invoke(_graph(saver), runtime, cfg, mode, kw, fresh, anomaly_service,
                   source, library_ok, rag_service)


def observe_for_run(kw):
    """Phase 02: one real vision call for this turn, or None for text-only turns.

    No image flag -> None, so every pre-existing CLI invocation (and the whole
    two-process Checkpoint recovery test) behaves exactly as before.
    """
    scene = kw.get("image_scene")
    path = kw.get("image_path")
    b64 = kw.get("image_base64")
    if not (scene or path or b64):
        return None
    from src.vision.observe import observe_image
    client = None
    cred = kw.get("credential_file")
    if cred:
        from src.vision.client import make_vision_client
        client = make_vision_client(cred,
                                    base_url=kw.get("base_url") or None,
                                    model=kw.get("model") or "deepseek-flash")
    return observe_image(client, scene=scene or None, image_path=path or None,
                         image_base64=b64 or None)


def _invoke(app, runtime, cfg, mode, kw, fresh, anomaly_service=None,
            rag_source="none", library_ok=True, rag_service=None) -> dict:
    # Round-6: mode "turn" is a NEW user message on an EXISTING thread (real
    # multi-turn). It shares the state construction with "start" but never
    # re-seeds the business DB (fresh is False), so turn 2..N see turn 1..N-1.
    if mode in ("start", "turn"):
        node_info = {"user_message": kw.get("message", "")}
        obs = observe_for_run(kw)
        if obs is not None:
            from . import write_router as WR
            node_info[WR.VISION_KEY] = obs
        if (kw.get("write_kind") or "difficulty") == "anomaly":
            node_info["anomaly_payload"] = kw.get("anomaly_payload") or DEFAULT_ANOMALY_PAYLOAD
        state = {
            "intent": "UNKNOWN",
            "training_run_id": kw.get("training_run_id") or SYN["run_a"],
            "task_version_id": kw.get("task_version_id") or SYN["task_version"],
            "evidence_refs": [],
            "pending_proposal": None,
            "error_code": None,
            "node_exec_info": node_info,
        }
        result = app.invoke(state, cfg)
    else:
        action = kw.get("confirm_action") or ConfirmAction.CONFIRM.value
        result = app.invoke(Command(resume={"confirm_action": action}), cfg)
    st = app.get_state(cfg)
    proposal = (st.values.get("pending_proposal") or {})
    nei = result.get("node_exec_info") or {}
    out = {
        "mode": mode,
        "answer": nei.get("answer", ""),
        "intent": result.get("intent"),
        "next": list(st.next),
        "interrupt_value": _interrupt_value(st),
        "operation_id": proposal.get("operation_id"),
        "proposal_id": proposal.get("proposal_id"),
        "difficulty_count": runtime.repo.count_difficulties(),
        "audit_count": runtime.repo.count_audits(),
        "confirm_action": nei.get("confirm_action"),
        "created": nei.get("write_output", {}).get("created"),
        "readback_found": nei.get("readback_found"),
        "rag_source": rag_source,
        "rag_library_available": library_ok,
    }
    last = getattr(rag_service, "last_search", None)
    # RAG-EVIDENCE-SELECTION-04：引用数由服务端配置决定（默认 3），
    # 不再硬编码 [:3]——否则服务层扩了引用数，用户侧仍只能看到 3 条，
    # 「候选扩容的收益到不了用户侧」的问题会在响应层复现一次。
    out["rag_citations"] = list((last or {}).get("rag_provenance") or [])[
        :_rag_citation_limit(rag_service)]
    if (rag_source == "library" and not library_ok
            and result.get("intent") == "ASK_STEP_KNOWLEDGE"):
        from src.contracts.enums import FailCode
        out["answer"] = ("真实教学资产库不可用；已停止知识检索，"
                         "不会改用合成资料冒充真实引用。")
        out["error_code"] = FailCode.FAIL_DB.value
        out["retrieval_status"] = "REAL_LIBRARY_UNAVAILABLE"
        out["data_source"] = "none"
        out["failure_kind"] = "REAL_LIBRARY_UNAVAILABLE"
    if nei.get("route_meta") is not None:
        out["route_meta"] = nei["route_meta"]
    if nei.get("write_kind") is not None:
        out["write_kind"] = nei["write_kind"]
    if nei.get("safety_notice") is not None:
        # Round-6: the student-facing safety posture travels with the result so
        # a caller (CLI, GUI, script) can render it without re-scanning the text.
        notice = nei["safety_notice"]
        out["safety_level"] = notice.get("level")
        out["safety_advisory"] = notice.get("advisory")
        out["safety_matched"] = list(notice.get("matched") or [])
        out["safety_negated"] = bool(notice.get("negated"))
    if nei.get("input_guard") is not None:
        out["input_guard"] = nei["input_guard"]
    if nei.get("vision_observation") is not None:
        # Phase 02: bounded observation (no pixels) so a caller can prove that a
        # real vision model actually looked at the image this turn.
        obs = nei["vision_observation"] or {}
        out["vision"] = {
            "ok": bool(obs.get("ok")), "degraded": bool(obs.get("degraded")),
            "reason": obs.get("reason"), "image_ref": obs.get("image_ref"),
            "image_sha256_12": obs.get("image_sha256_12"),
            "model_id": obs.get("model_id"),
            "visible_objects": list(obs.get("visible_objects") or [])[:8],
            "hazard_signals": list(obs.get("hazard_signals") or [])[:8],
            "confidence": obs.get("confidence"),
            "is_clear": obs.get("is_clear"),
            "uncertainty": obs.get("uncertainty"),
            "latency_ms": obs.get("latency_ms"),
        }
    if anomaly_service is not None:
        out["anomaly_report_count"] = anomaly_service.count_reports()
        out["anomaly_audit_count"] = anomaly_service.count_audits()
    return out


def _interrupt_value(st):
    for t in st.tasks:
        for it in getattr(t, "interrupts", ()) or ():
            return it.value
    return None


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", required=True, choices=["start", "turn", "resume"])
    ap.add_argument("--biz-db", required=True)
    ap.add_argument("--ckpt-db", required=True)
    ap.add_argument("--thread-id", required=True)
    ap.add_argument("--message", default="")
    ap.add_argument("--training-run-id", default="")
    ap.add_argument("--task-version-id", default="")
    ap.add_argument("--confirm-action", default="CONFIRM")
    ap.add_argument("--trace-path", default="")
    ap.add_argument("--credential-file", default="")
    ap.add_argument("--base-url", default="")
    ap.add_argument("--model", default="deepseek-flash")
    ap.add_argument("--use-rag", action="store_true", default=None,
                    help="EXPLICIT legacy synthetic CH-SYN-* RAG (rollback mode)")
    ap.add_argument("--rag-source", default="", choices=["", "library", "synthetic", "none"],
                    help="library (default) | synthetic | none; overrides V2_RAG_SOURCE/--use-rag")
    ap.add_argument("--force-intent", default="")
    ap.add_argument("--write-kind", default="difficulty",
                    choices=["difficulty", "anomaly", "auto"])
    ap.add_argument("--anomaly-payload", default="")
    ap.add_argument("--image-scene", default="")
    ap.add_argument("--image-path", default="")
    ap.add_argument("--image-base64", default="")
    a = ap.parse_args(argv)
    payload = json.loads(a.anomaly_payload) if a.anomaly_payload else dict(DEFAULT_ANOMALY_PAYLOAD)
    out = run(a.mode, a.biz_db, a.ckpt_db, a.thread_id,
              message=a.message, training_run_id=a.training_run_id,
              task_version_id=a.task_version_id, confirm_action=a.confirm_action,
              trace_path=a.trace_path or None,
              credential_file=a.credential_file or None,
              base_url=a.base_url or None, model=a.model,
              use_rag=(a.use_rag or None), rag_source=a.rag_source or None,
              force_intent=a.force_intent or None,
              write_kind=a.write_kind, anomaly_payload=payload,
              image_scene=a.image_scene or None, image_path=a.image_path or None,
              image_base64=a.image_base64 or None)
    print(json.dumps(out, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
