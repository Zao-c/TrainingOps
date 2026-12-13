# -*- coding: utf-8 -*-
"""Round-9 (m04739 req.5): a retrieval MISS is not a ROUTING FAILURE.

Before this round both outcomes produced the same frozen FailCode
(FAIL_LLM_ROUTE, which cannot gain a new value: test_T_U1 asserts the enum has
exactly 10 members) and therefore the same student-facing sentence. That is
dishonest in two different directions:

  * a working router that simply found no authorized passage was reported as if
    the model/route had broken;
  * a genuinely broken model call was reported as "I didn't understand you",
    hiding an infrastructure failure.

The fix adds NO enum value and NO state field: the distinction lives inside the
7th AgentState field (node_exec_info) as retrieval_status / data_source /
failure_kind, and the answer wording follows it.

No network, no paid API, SQLite LOCAL SUBSTITUTE (real PostgreSQL still open).
"""
import json
import os
import sys
import warnings

warnings.filterwarnings("ignore", category=PendingDeprecationWarning)

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from src.agent.checkpointer import memory_checkpointer
from src.agent.graph import build_graph
from src.agent.runner import make_runtime
from src.contracts import Role, TrustedContext
from src.contracts.enums import FailCode, Intent
from src.persistence.seed import SYN
from src.rag import CourseRAGService, build_syn_index
from src.rag.seed import SYN_PRIMARY_CLASS_ID


def _ctx():
    return TrustedContext.from_session("U-SYN-A", Role.STUDENT, "TEN-SYN",
                                       [SYN_PRIMARY_CLASS_ID], "TRC-R9", "REQ-R9")


def _state(message, intent="UNKNOWN"):
    return {"intent": intent, "training_run_id": SYN["run_a"],
            "task_version_id": SYN["task_version"], "evidence_refs": [],
            "pending_proposal": None, "error_code": None,
            "node_exec_info": {"user_message": message}}


def _graph(tmp_path, router=None):
    runtime = make_runtime(str(tmp_path / "r9.db"), fresh=True)
    svc = CourseRAGService(build_syn_index(), _ctx())
    return build_graph(runtime, checkpointer=memory_checkpointer(), router=router,
                       rag_service=svc, write_kind="difficulty",
                       anomaly_service=None)


def _run(app, message, tid):
    cfg = {"configurable": {"thread_id": tid}}
    return app.invoke(_state(message), cfg)


class DegradedRouter(object):
    """A real-model-shaped router whose call FAILED (HTTP 500-like)."""

    def classify(self, text):
        return Intent.UNKNOWN

    def classify_with_meta(self, text):
        return Intent.UNKNOWN, {"router_kind": "real_model_stub", "degraded": True,
                                "reason": "http_500", "model_write": {},
                                "http_status": 500, "finish_tool_call": None,
                                "latency_ms": 1}


def test_R1_retrieval_hit_is_labelled_as_authorized_material(tmp_path):
    out = _run(_graph(tmp_path), "安全规范里上电和急停怎么理解", "T-R9-HIT")
    info = out["node_exec_info"]
    assert info["retrieval_status"] == "HIT"
    assert info["data_source"] == "authorized_course_material"
    assert "failure_kind" not in info            # a hit is not a failure
    assert out.get("error_code") is None
    assert "synthetic/" in info["answer"]        # a real index locator


def test_R2_retrieval_miss_is_not_labelled_a_route_failure(tmp_path):
    out = _run(_graph(tmp_path), "那第二步怎么理解", "T-R9-MISS")
    info = out["node_exec_info"]
    assert info["retrieval_status"] == "MISS_TASKBOOK_FALLBACK"
    assert info["data_source"] == "current_task_book"
    # The frozen FailCode is unchanged (it still means "no verified citation")...
    assert out["error_code"] == FailCode.FAIL_LLM_ROUTE.value
    # ...but the recorded cause is a retrieval miss, NOT a broken route.
    assert info["failure_kind"] == "RETRIEVAL_MISS"
    assert "不虚构来源" in info["answer"]
    assert "任务书" in info["answer"]


def test_R3_degraded_model_call_is_a_route_failure_not_a_misunderstanding(tmp_path):
    out = _run(_graph(tmp_path, router=DegradedRouter()), "今天要做什么", "T-R9-DEG")
    info = out["node_exec_info"]
    assert info["failure_kind"] == "ROUTER_DEGRADED"
    assert info["failure_reason"] == "http_500"
    ans = info["answer"]
    # Must say the call failed - not blame the student's phrasing.
    assert "降级" in ans
    assert "没有猜测你的意图" in ans
    assert "我没有把这句话理解成已授权的操作" not in ans
    # And it must not pretend anything was written.
    assert "没有写入任何数据" in ans


def test_R4_the_two_failure_kinds_never_collapse_into_one(tmp_path):
    miss = _run(_graph(tmp_path), "那第二步怎么理解", "T-R9-A")["node_exec_info"]
    deg = _run(_graph(tmp_path, router=DegradedRouter()), "今天要做什么",
               "T-R9-B")["node_exec_info"]
    assert miss["failure_kind"] != deg["failure_kind"]
    assert miss["answer"] != deg["answer"]
