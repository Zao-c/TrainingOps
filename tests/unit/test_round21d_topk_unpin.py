# -*- coding: utf-8 -*-
"""D-G15 回滚/等价验证：默认配置下节点改动前后行为逐字节一致。

本测试**不依赖真实库**用合成 rag_service 桩，因此可以在全量 pytest 里跑：
  1) 节点不再硬编码 top_k：调用 search 时传的是 top_k=None（让服务端配置生效）
  2) 服务端配置默认值 = 3 时，节点输出的 evidence_refs 与「显式 top_k=3」完全一致
  3) 服务端配置回答引用数 = 5 时，节点输出确实能拿到 5 条（配置真的到达用户侧）
  4) 观测面不再撒谎：dispatch 之外的合成路径仍固定 3（有明确注释）
"""
from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))

from src.agent.nodes import make_ask_step_knowledge   # noqa: E402


class _StubRAG:
    """最小鸭子类型服务：记录被传入的 top_k，并回放固定引用。

    answer_citation_k 模拟服务端配置（节点不应覆盖它）。
    有 candidate_k 属性 = 真实库服务形态（节点应传 top_k=None）。
    """

    def __init__(self, n_citations=3, answer_citation_k=3):
        self.candidate_k = 3
        self.answer_citation_k = answer_citation_k
        self.calls = []
        self.last_search = None

    def search(self, query, task_version_id, top_k=None, **kw):
        self.calls.append({"query": query, "top_k": top_k})
        n = self.answer_citation_k if top_k is None else min(top_k, self.answer_citation_k)
        cits = [{"chunk_id": "REAL-doc-%d" % i, "title": "t%d" % i,
                 "locator": "第%d页" % i, "reason": "r", "score": 0.0}
                for i in range(n)]
        self.last_search = {"candidate_ids": ["REAL-doc-%d" % i for i in range(n)],
                            "n_candidates": n, "n_citations": n}
        return {"query": query, "task_version_id": task_version_id,
                "citations": cits, "resolved": bool(cits), "reason": "OK",
                "candidate_ids": ["REAL-doc-%d" % i for i in range(n)],
                "n_candidates": n, "n_citations": n}

    def verify_citations(self, ids):
        return {"all_resolved": True,
                "per_id": {i: "RESOLVED" for i in ids},
                "reason": "OK", "checked": len(ids),
                "resolved_count": len(ids)}


def _state(q="时序电路分析要先写出哪几种方程？"):
    """user_message 必须放在 node_exec_info 里（nodes.py 用 state.info() 读）。"""
    return {"task_version_id": "TV-SYN-001",
            "node_exec_info": {"user_message": q}}


def test_node_does_not_hardcode_top_k():
    """节点必须以 top_k=None 调用，让服务端 candidate_k 生效。"""
    svc = _StubRAG()
    node = make_ask_step_knowledge(None, svc)
    node(_state())
    assert svc.calls, "节点应至少调用一次 search"
    assert svc.calls[0]["top_k"] is None, (
        "节点硬编码 top_k 会让 V2_RAG_CANDIDATE_K 完全失效（Round 21-D 阻塞项）")


def test_default_config_matches_explicit_three():
    """服务端默认 3 时，节点输出与「显式传 3」逐字节等价（D-G15）。"""
    svc = _StubRAG(n_citations=3, answer_citation_k=3)
    node = make_ask_step_knowledge(None, svc)
    patch = node(_state())
    info = patch["node_exec_info"]["rag_search_output"]
    ids = [e["evidence_id"] for e in info["evidences"]]
    assert ids == ["REAL-doc-0", "REAL-doc-1", "REAL-doc-2"]
    assert patch["evidence_refs"] == ids


def test_answer_citation_k_reaches_node_output():
    """服务端把引用数配到 5 时，节点输出必须真的拿到 5 条。"""
    svc = _StubRAG(n_citations=5, answer_citation_k=5)
    node = make_ask_step_knowledge(None, svc)
    patch = node(_state())
    info = patch["node_exec_info"]["rag_search_output"]
    assert len(info["evidences"]) == 5
    assert len(patch["evidence_refs"]) == 5


def test_multi_question_path_also_unpinned():
    """多问句路径同样不得硬编码候选数。"""
    svc = _StubRAG(n_citations=3, answer_citation_k=3)
    node = make_ask_step_knowledge(None, svc)
    node(_state("实验课怎么分组？每组几个人？"))
    assert svc.calls == [
        {"query": "实验课怎么分组", "top_k": None},
        {"query": "每组几个人", "top_k": None},
    ]


def test_synthetic_service_gets_no_top_k_kwarg():
    """合成语料服务（无 candidate_k）不收 top_k=None —— 否则 strict_validate 失败。

    这是真实回归：无条件传 top_k=None 曾让 7 个既有测试报
    NO_AUTHORIZED_MATERIAL（CourseRAGService 的 top_k 必须是 int）。
    """

    class _SynthRAG:
        """模拟 CourseRAGService：签名 top_k: int = 3，收到 None 就报错。"""

        def __init__(self):
            self.calls = []
            self.last_search = None

        def search(self, query, task_version_id, top_k=3):
            if top_k is None:
                raise AssertionError("synthetic service must not receive top_k=None")
            self.calls.append({"query": query, "top_k": top_k})
            cits = [{"chunk_id": "SYN-1", "title": "t", "locator": "l",
                     "reason": "r", "score": 0.0}]
            return {"query": query, "task_version_id": task_version_id,
                    "citations": cits, "resolved": True, "reason": "OK"}

    svc = _SynthRAG()
    node = make_ask_step_knowledge(None, svc)
    patch = node(_state())
    assert len(svc.calls) >= 1
    # 未显式传参 -> 服务自身默认值 3
    assert all(c["top_k"] == 3 for c in svc.calls)
    assert patch["evidence_refs"] == ["SYN-1"]


def test_rag_citation_limit_helper_defaults_to_three():
    """响应层引用上限：服务端没配时回落到 3（等价改造前），配了就跟随。"""
    from src.agent.runner import _rag_citation_limit
    from src.api.app import _rag_citation_limit as app_limit

    class _Svc:
        pass

    class _Svc5:
        answer_citation_k = 5

    class _SvcBad:
        answer_citation_k = "x"

    assert _rag_citation_limit(_Svc()) == 3
    assert _rag_citation_limit(_Svc5()) == 5
    assert _rag_citation_limit(_SvcBad()) == 3
    assert app_limit(_Svc5()) == 5



def test_public_citations_filter_and_deduplicate_before_limiting():
    from types import SimpleNamespace
    from src.agent.response_citations import verified_citations

    service = SimpleNamespace(answer_citation_k=2, last_search={
        "rag_provenance": [{"chunk_id": cid} for cid in ("unverified", "a", "a", "b", "c")],
    })
    result = {"evidence_refs": ["a", "b", "c"]}
    assert verified_citations(result, service) == [{"chunk_id": "a"}, {"chunk_id": "b"}]
    assert verified_citations(dict(result, error_code="FAIL_LLM_ROUTE"), service) == []
    assert verified_citations({"evidence_refs": []}, service) == []


def test_public_multi_question_citations_keep_earlier_verified_sources():
    from types import SimpleNamespace
    from src.agent.response_citations import verified_citations

    earlier = {"evidence_id": "a", "title": "课件 A", "locator": "第 2 页", "reason": "match"}
    latest = {"chunk_id": "b", "title": "课件 B", "locator": "第 3 页", "reason": "match"}
    service = SimpleNamespace(answer_citation_k=2, last_search={
        "rag_provenance": [{"chunk_id": "bad"}, latest],
    })
    result = {"evidence_refs": ["a", "b"], "node_exec_info": {
        "sub_questions": [{"chunk_ids": ["a"]}, {"chunk_ids": [], "retrieved_chunk_ids": ["bad"]},
                          {"chunk_ids": ["b", "a"]}],
        "rag_search_output": {"evidences": [earlier, {"evidence_id": "bad"}]},
    }}
    expected = [{"chunk_id": "a", "title": "课件 A", "locator": "第 2 页", "reason": "match"}, latest]
    assert verified_citations(result, service) == expected
    service.last_search = None
    assert verified_citations(result, service) == expected[:1]
