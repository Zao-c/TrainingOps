# -*- coding: utf-8 -*-
"""Round-8 (m04212): two REAL defects found by the live web demo.

Defect 1 (teacher queue): a genuinely dangerous report ("现在还有焦味") produced
category=EQUIPMENT because rule #2 respected the model's own category. The queue
sorts SAFETY first, so a severity=3 smoke report was buried under routine rows -
exactly what the round-7 queue exists to prevent. Fix is MONOTONIC: an A-tier
(level=STOP) hard event can only RAISE category/severity, never lower it, never
skip human_confirm, never write.

Defect 2 (RAG dead-end): a follow-up ("那第二步怎么理解") carries almost no
content words, so lexical retrieval correctly returns nothing - and the student
got a flat refusal. Fix quotes the AUTHORIZED task book, explicitly labelled as a
task-book step and NOT as a retrieved course-material citation.

No network, no paid API, SQLite LOCAL SUBSTITUTE (real PostgreSQL still open).
"""
import json
import os
import sys
import warnings

warnings.filterwarnings("ignore", category=PendingDeprecationWarning)

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from src.contracts.enums import Intent
from src.persistence.seed import SYN
from src.agent import knowledge_nodes as N
from src.agent import write_router as WR
from src.agent.graph import build_graph
from src.agent.runner import make_runtime, make_anomaly_service
from src.agent.checkpointer import memory_checkpointer
from src.rag import CourseRAGService, build_syn_index
from src.rag.seed import SYN_PRIMARY_CLASS_ID, SYN_PRIMARY_TASK_VERSION
from src.contracts import Role, TrustedContext


class FakeRouter:
    """Stand-in exposing the real-model classify_with_meta contract."""

    def __init__(self, intent=Intent.REQUEST_DIFFICULTY, model_write=None,
                 degraded=False):
        self.intent = intent
        self.model_write = model_write or {}
        self.degraded = degraded

    def classify_with_meta(self, text):
        return self.intent, {"router_kind": "real_model_stub",
                             "degraded": self.degraded,
                             "model_write": self.model_write,
                             "model_tool_call": self.intent.value,
                             "http_status": 200, "reason": ""}


def _state(message, intent="UNKNOWN"):
    return {"intent": intent, "training_run_id": SYN["run_a"],
            "task_version_id": SYN["task_version"], "evidence_refs": [],
            "pending_proposal": None, "error_code": None,
            "node_exec_info": {"user_message": message}}


# --------------------------------------------------------------------------- #
# 1. A-tier hard event can only RAISE the anomaly category / severity
# --------------------------------------------------------------------------- #
def test_S1_stop_event_upgrades_model_equipment_to_safety():
    # Model said anomaly, but guessed EQUIPMENT/1. The text is a tier-A event.
    meta = {"degraded": False,
            "model_write": {"write_kind": "anomaly", "category": "EQUIPMENT",
                            "severity": 1}}
    d = WR.derive_write_decision(Intent.REQUEST_DIFFICULTY.value, meta,
                                 anomaly_service=object(), text="现在还有焦味，帮我上报")
    assert d["write_kind"] == WR.ANOMALY
    assert d["category"] == "SAFETY"
    assert d["source"] == "model_plus_server_safety_category"
    assert d["severity"] >= 2
    assert d["safety_notice"]["level"] == "STOP"


def test_S2_upgrade_is_monotonic_never_lowers():
    # Model already said SAFETY/3 - must stay SAFETY/3, not be recomputed down.
    meta = {"degraded": False,
            "model_write": {"write_kind": "anomaly", "category": "SAFETY",
                            "severity": 3}}
    d = WR.derive_write_decision(Intent.REQUEST_DIFFICULTY.value, meta,
                                 anomaly_service=object(), text="设备冒烟了，登记一下")
    assert d["category"] == "SAFETY" and d["severity"] == 3


def test_S3_tier_b_soft_signal_keeps_model_category():
    # "夹具松动了" is tier-B (WARN, suppressed by the follow-up wording):
    # no over-escalation, the model's own category stands.
    meta = {"degraded": False,
            "model_write": {"write_kind": "anomaly", "category": "EQUIPMENT",
                            "severity": 2}}
    d = WR.derive_write_decision(Intent.REQUEST_DIFFICULTY.value, meta,
                                 anomaly_service=object(),
                                 text="夹具松动了，帮我上报")
    assert d["category"] == "EQUIPMENT"
    assert d["source"] == "model"


def test_S4_payload_uses_server_decision_not_model_raw():
    meta = {"degraded": False,
            "model_write": {"write_kind": "anomaly", "category": "EQUIPMENT",
                            "severity": 1}}
    st = _state("现在还有焦味，帮我上报")
    d = WR.derive_write_decision(Intent.REQUEST_DIFFICULTY.value, meta,
                                 anomaly_service=object(), text=st["node_exec_info"]["user_message"])
    p = WR.build_anomaly_payload(st, meta, decision=d)
    assert set(p) == {"reporter_run_id", "category", "severity", "description",
                      "image_ref", "extracted_features"}
    assert p["category"] == "SAFETY" and p["severity"] >= 2
    assert p["reporter_run_id"] == SYN["run_a"]      # server-side, never model


def test_S5_plain_learning_difficulty_still_not_escalated():
    meta = {"degraded": False,
            "model_write": {"write_kind": "difficulty"}}
    d = WR.derive_write_decision(Intent.REQUEST_DIFFICULTY.value, meta,
                                 anomaly_service=object(),
                                 text="第二步上电时急停按钮位置与操作顺序仍不清楚")
    assert d["write_kind"] == WR.DIFFICULTY


# --------------------------------------------------------------------------- #
# 2. RAG retrieval miss -> labelled task-book fallback, never a fake citation
# --------------------------------------------------------------------------- #
def _ctx():
    return TrustedContext.from_session("U-SYN-A", Role.STUDENT, "TEN-SYN",
                                       [SYN_PRIMARY_CLASS_ID], "TRC-T", "REQ-T")


def _rag_graph(tmp_path):
    biz = str(tmp_path / "r8.db")
    runtime = make_runtime(biz, fresh=True)
    svc = CourseRAGService(build_syn_index(), _ctx())
    app = build_graph(runtime, checkpointer=memory_checkpointer(), router=None,
                      rag_service=svc, write_kind="difficulty", anomaly_service=None)
    return app, runtime


def _run(app, message, tid):
    st = _state(message)
    cfg = {"configurable": {"thread_id": tid}}
    return app.invoke(st, cfg), cfg


def test_S6_retrieval_hit_cites_real_authorized_material(tmp_path):
    app, _ = _rag_graph(tmp_path)
    out, _cfg = _run(app, "安全规范里上电和急停怎么理解", "T-HIT")
    ans = out["node_exec_info"]["answer"]
    assert "依据当前课次已授权资料" in ans
    assert "synthetic/" in ans                    # a real index locator
    assert out.get("error_code") is None


def test_S7_retrieval_miss_falls_back_to_labelled_task_book(tmp_path):
    app, _ = _rag_graph(tmp_path)
    out, _cfg = _run(app, "那第二步怎么理解", "T-MISS")
    ans = out["node_exec_info"]["answer"]
    # Honest: refuses to invent a citation, and says so.
    assert "不虚构来源" in ans
    # Useful: quotes the authorized task book, labelled as such.
    assert "任务书" in ans
    assert "第 2 步" in ans
    assert "不是检索到的资料片段" in ans
    # Never fabricates an index locator / evidence id.
    assert "synthetic/" not in ans
    assert out["evidence_refs"] == []
    assert out["error_code"] is not None       # still not a verified citation


@pytest.mark.parametrize("question, expected", [
    ("那第二步怎么理解", 2),
    ("第3步怎么做", 3),
    ("step 2 please", 2),
    ("第二十一步怎么理解", 21),
    ("第十二步", 12),
    ("3步怎么做", 3),
    ("第99步", 99),
    ("第0步", 0),
    ("今天要做什么", None),
    ("二极管怎么理解", None),
    ("如何进一步理解", None),
    ("报警码 10036 怎么处理", None),
    ("9V 电源如何设置", None),
    ("先检查电压 9V，再看第二步", 2),
])
def test_S8_step_number_is_parsed_from_the_question(question, expected):
    assert N._step_no_in(question) == expected


@pytest.mark.parametrize("question", ["第99步怎么理解", "第0步怎么理解"])
def test_taskbook_fallback_requires_requested_step(tmp_path, question):
    _, runtime = _rag_graph(tmp_path)
    task = N.dispatch(runtime, "get_lesson_task", {}, called_by_model=True)
    assert task["steps"]
    assert all(int(step["step_no"]) not in (0, 99) for step in task["steps"])

    fallback = N._task_step_fallback(runtime, _state(question), question)
    assert fallback is None

    # Positive control: the same runtime can read the requested existing step.
    first = task["steps"][0]
    first_query = "第%d步怎么理解" % int(first["step_no"])
    actual = N._task_step_fallback(runtime, _state(first_query), first_query)
    assert actual["step_no"] == first["step_no"]
    assert actual["detail"] == str(first.get("detail") or "")
    assert actual["source"] == "get_lesson_task"
    assert actual["is_retrieved_citation"] is False


def test_S9_fallback_is_optional_and_never_fatal():
    # get_lesson_task unavailable -> clean refusal, not an exception.
    class _BadRuntime:
        ctx = None
    assert N._task_step_fallback(_BadRuntime(), _state("第二步"), "第二步") is None
    assert N._no_evidence_answer({}) == "当前课次没有已授权资料片段，不虚构来源。"
    assert N._no_evidence_answer(None) == "当前课次没有已授权资料片段，不虚构来源。"


# --------------------------------------------------------------------------- #
# 3. Graph-level: dangerous report reaches the queue as SAFETY (not EQUIPMENT)
# --------------------------------------------------------------------------- #
def test_S10_auto_graph_dangerous_report_lands_as_safety(tmp_path):
    biz = str(tmp_path / "r8b.db")
    runtime = make_runtime(biz, fresh=True)
    svc = make_anomaly_service(biz)
    router = FakeRouter(intent=Intent.REQUEST_DIFFICULTY,
                        model_write={"write_kind": "anomaly",
                                     "category": "EQUIPMENT", "severity": 1})
    app = build_graph(runtime, checkpointer=memory_checkpointer(), router=router,
                      write_kind="auto", anomaly_service=svc)
    cfg = {"configurable": {"thread_id": "T-R8-SAFETY"}}
    app.invoke(_state("现在还有焦味，帮我上报"), cfg)
    nei = app.get_state(cfg).values["node_exec_info"]
    assert nei["write_kind"] == "anomaly"
    payload = nei[WR.PAYLOAD_KEY]
    assert payload["category"] == "SAFETY"
    assert payload["severity"] >= 2
    # Nothing is written before a human confirms.
    assert svc.count_reports() == 0 and runtime.repo.count_difficulties() == 0