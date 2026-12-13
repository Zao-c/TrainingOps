"""Write-channel routing + SAFETY escalation (Round-5 m02481, hardened Round-6 m02839).

Design (subagent d50e42c4 "方案 A"): the model's write SUBTYPE is dispatched
INSIDE the 4 existing write nodes. ZERO new LangGraph nodes, ZERO new Intent
enum values, ZERO new top-level AgentState fields.

The 5 frozen pseudo-tools still name the 5 frozen Intents. Only the
REQUEST_DIFFICULTY tool carries WHITELISTED arguments (write_kind/category/
severity). Those arguments are parsed by model_router._sanitize_model_write()
and land in route_meta["model_write"] -> node_exec_info["write_kind"] (the 7th
AgentState field) -> checkpoint. Because start/resume are DIFFERENT OS processes
and resume has no --message, the decision MUST be serialized in the checkpoint;
selected_write_kind() reads it back from state instead of re-classifying.

Round-6 addition - TWO SEPARATE RULES (do not conflate them):
  * write_kind  = "which channel does the record go to". Minimal authority:
    default difficulty; anomaly requires POSITIVE evidence (model subtype, or a
    server-side safety keyword hit). An unknown/degraded route alone never
    creates an anomaly record unless the TEXT itself carries a risk signal.
  * safety_posture = "what do we tell the student right now". Maximal
    prevention: any hint of equipment risk yields the stop-and-contact-teacher
    advisory, INDEPENDENT of whether a record is written and independent of
    intent (a read-only question about a smoking machine still gets the
    advisory). The advisory is TEXT, never a machine interlock: it must never
    claim "已停机/已断电".

  When the two disagree we choose the REVERSIBLE error (an extra record the
  student can CANCEL, status always student_reported pending teacher review)
  over the IRREVERSIBLE one (a hidden incident).

Server-side keyword escalation does NOT violate "the model must not decide
writes": it is our own code, it can only ever produce "please let a HUMAN
confirm one student_reported record", it cannot write, change a status, skip the
interrupt or inject an identity, and it is monotone (text can only move
difficulty -> anomaly, never the reverse).

Safety invariants (unchanged, V1.1 §2.4 / project HANDOFF):
  - The model NEVER touches the database; it only returns an Intent + subtype.
  - ANY exception / unknown value -> "difficulty" (most verified path), and the
    human confirmation is NEVER bypassed because the model said "anomaly".
  - reporter_run_id is taken from state["training_run_id"] (server-injected);
    class_id from TrustedContext.class_scope_ids[0] inside AnomalyService.
  - No identity field is ever accepted from the model or the user payload.
"""
from __future__ import annotations
from typing import Any, Dict, Optional

from . import safety_screen as SS
from .state import AgentState, info
from ..vision import features as VF

PAYLOAD_KEY = "anomaly_payload"
WRITE_KIND_KEY = "write_kind"
NOTICE_KEY = "safety_notice"
# Phase 02: the REAL vision observation for this turn lives in node_exec_info.
# It is computed ONCE before the graph runs (it costs a real model call), so the
# graph keeps ZERO new nodes, ZERO new enums and ZERO new top-level fields.
VISION_KEY = "vision_observation"
DIFFICULTY = "difficulty"
ANOMALY = "anomaly"
WRITE_NODES = ("prepare_difficulty_proposal", "human_confirm",
               "validate_and_commit", "read_after_write")

_CATEGORIES = ("EQUIPMENT", "SAFETY", "PROCESS", "MATERIAL", "OTHER")


def vision_from_state(state: AgentState) -> Optional[Dict[str, Any]]:
    """The per-turn vision observation, or None for a text-only request."""
    v = info(state, VISION_KEY, None)
    return v if isinstance(v, dict) and v else None


def _model_write(meta: Any) -> Dict[str, Any]:
    mw = (meta or {}).get("model_write") if isinstance(meta, dict) else None
    return mw if isinstance(mw, dict) else {}


def _model_severity(mw: Dict[str, Any]) -> int:
    try:
        sev = int(mw.get("severity"))
    except (TypeError, ValueError):
        sev = 1
    return max(1, min(3, sev))


def derive_write_decision(intent_value: str, meta: Any, anomaly_service: Any,
                          text: str = "", vision: Any = None) -> Dict[str, Any]:
    """The ONE ordered decision. first match wins; server-side, deterministic.

    Returns {write_kind, source, category, severity, safety_notice}.
    """
    notice = SS.screen(text)
    # Phase 02: the image is a SECOND, independent evidence source. merge_notice
    # takes the STRICTER level/tier, so a calm sentence cannot damp a smoking
    # photo, and a blank photo cannot damp a sentence that already said 冒烟.
    vnotice = VF.vision_notice(vision) if vision else {}
    if vnotice:
        notice = VF.merge_notice(notice, vnotice)
    mw = _model_write(meta)
    degraded = bool(meta.get("degraded")) if isinstance(meta, dict) else True
    tier = notice.get("tier", "NONE")
    risky = tier in ("A", "B") and not notice.get("suppressed")

    out = {"write_kind": DIFFICULTY, "source": "default_conservative",
           "category": "", "severity": 0, "safety_notice": notice}

    # 1. no anomaly service wired -> only the verified difficulty path exists.
    if anomaly_service is None:
        out["source"] = "no_service"
        return out
    # 2. the model gave a valid, non-degraded anomaly subtype -> respect it.
    #    Placed BEFORE the keyword rules so a model-chosen EQUIPMENT category is
    #    not forcibly rewritten to SAFETY by a keyword (test_W4 contract).
    #    ROUND-8 EXCEPTION (hard events only): the teacher safety queue sorts on
    #    CATEGORY before severity, so a real event (tier A: 冒烟/焦味/明火/异常
    #    运动 ...) filed by the model as a milder category would be buried under
    #    every SAFETY row - exactly the failure the queue exists to prevent.
    #    We therefore keep the model's write_kind=anomaly but MONOTONICALLY raise
    #    category/severity. This can only ever make a human-review row MORE
    #    urgent; it cannot write, cannot skip human_confirm, cannot lower a value.
    if not degraded and mw.get("write_kind") == ANOMALY:
        cat = mw.get("category") if mw.get("category") in _CATEGORIES else "OTHER"
        sev = _model_severity(mw)
        source = "model"
        if notice.get("level") == "STOP":
            if cat != "SAFETY":
                cat, source = "SAFETY", "model_plus_server_safety_category"
            sev = max(sev, int(notice.get("severity_floor") or 2))
        out.update(write_kind=ANOMALY, source=source, category=cat, severity=sev)
        return out
    # 3. hard event-level keyword -> escalate (fail-safe, even if negated).
    if notice.get("level") == "STOP":
        out.update(write_kind=ANOMALY, source="server_keyword_stop",
                   category="SAFETY",
                   severity=max(2, int(notice.get("severity_floor") or 2)))
        return out
    # 4/5. degraded or subtype-less model answer, but the text carries a risk
    #      signal that was not suppressed by a study/question cue.
    if risky:
        if degraded:
            out.update(write_kind=ANOMALY, source="server_keyword_degraded",
                       category=notice.get("category") or "EQUIPMENT",
                       severity=max(1, int(notice.get("severity_floor") or 1)))
            return out
        if not mw.get("write_kind"):
            out.update(write_kind=ANOMALY, source="server_keyword_missing_write",
                       category=notice.get("category") or "EQUIPMENT",
                       severity=max(1, int(notice.get("severity_floor") or 1)))
            return out
    # 6/7. not a record request, or no positive evidence -> difficulty channel.
    if intent_value != "REQUEST_DIFFICULTY":
        out["source"] = "not_a_record_request"
    return out


def derive_write_kind(intent_value: str, meta: Any, anomaly_service: Any,
                      text: str = "") -> str:
    """Thin wrapper kept for the Round-5 call sites / tests (W3)."""
    return derive_write_decision(intent_value, meta, anomaly_service, text)["write_kind"]


def build_anomaly_payload(state: AgentState, meta: Any,
                          decision: Optional[Dict[str, Any]] = None,
                          vision: Any = None) -> Dict[str, Any]:
    """Produce EXACTLY the 6 AnomalyInput fields (extra="forbid").

    The model may suggest category/severity ONLY; the server owns the run id,
    the summary text and every identity field. When the decision came from a
    server keyword rule, the server also owns category/severity.
    """
    mw = _model_write(meta)
    cat = mw.get("category")
    if cat not in _CATEGORIES:
        cat = "OTHER"
    sev = _model_severity(mw)
    # Round-8: whenever a decision exists AND chose the anomaly channel, the
    # decision is authoritative. It is still SERVER-computed by
    # derive_write_decision() (which itself only ever escalates a model category,
    # never invents one), so a hard event the model filed as EQUIPMENT lands in
    # the teacher queue as SAFETY instead of being buried.
    if decision and decision.get("write_kind") == ANOMALY:
        cat = decision.get("category") if decision.get("category") in _CATEGORIES else "OTHER"
        sev = max(1, min(3, int(decision.get("severity") or 1)))
    text = str(info(state, "user_message", "") or "").strip()
    if not text:
        text = "学生自报设备/安全异常（合成样例）"
    # Phase 02: a real observation fills the two fields that used to be empty.
    # image_ref is a LABEL (synthetic/<scene>.png or the uploaded file name),
    # never the bytes. extracted_features carries the model observation plus the
    # SERVER-side suggestion; raw pixels are never persisted anywhere.
    image_ref = ""
    features = None
    if isinstance(vision, dict) and vision:
        image_ref = str(vision.get("image_ref") or "")[:128]
        features = VF.to_extracted_features(vision)
    return {
        "reporter_run_id": str(state.get("training_run_id") or ""),
        "category": cat,
        "severity": sev,
        "description": text[:500],
        "image_ref": image_ref,
        "extracted_features": features,
    }


def selected_write_kind(state: AgentState, anomaly_service: Any) -> str:
    """Read the checkpointed decision back (used by every write node)."""
    if anomaly_service is None:
        return DIFFICULTY
    wk = info(state, WRITE_KIND_KEY, DIFFICULTY)
    return ANOMALY if wk == ANOMALY else DIFFICULTY


def make_write_node(which: str, runtime: Any, anomaly_service: Any):
    """Return 1 of the 4 SAME-NAMED nodes that dispatches at CALL time.

    build_graph(write_kind="auto") wires these; the default "difficulty" mode
    still wires the original nodes module directly (byte-identical baseline).
    """
    from . import nodes as N
    from . import anomaly_nodes as AN

    diff_map = {
        "prepare_difficulty_proposal": N.make_prepare_difficulty_proposal(runtime),
        "human_confirm": N.make_human_confirm(runtime),
        "validate_and_commit": N.make_validate_and_commit(runtime),
        "read_after_write": N.make_read_after_write(runtime),
    }
    ano_map = {
        "prepare_difficulty_proposal": AN.make_anomaly_prepare(anomaly_service, runtime),
        "human_confirm": AN.make_anomaly_human_confirm(runtime),
        "validate_and_commit": AN.make_anomaly_validate_and_commit(anomaly_service, runtime),
        "read_after_write": AN.make_anomaly_read_after_write(anomaly_service, runtime),
    }
    diff_node = diff_map[which]
    ano_node = ano_map[which]

    def dispatched(state: AgentState) -> Dict[str, Any]:
        if selected_write_kind(state, anomaly_service) == ANOMALY:
            return ano_node(state)
        return diff_node(state)
    return dispatched
