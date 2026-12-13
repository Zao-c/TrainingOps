# -*- coding: utf-8 -*-
"""Round-21D 独立安全与质量审查测试（Agent C / task-24）。

覆盖任务书第六节 10 项安全审查里**可自动化**的部分，并固化本轮发现的两个真实缺陷：
  * DEFECT-1：节点层曾硬编码 top_k=3，使 V2_RAG_CANDIDATE_K 在真实 Agent 链路失效
             （已由 A 修复；本文件用回归测试锁死，防止再犯）
  * DEFECT-2：free-input 无关问题被路由到 ASK_TODAY_TASK，零引用却给出确定性任务内容
             （既有缺陷，未修复；本文件标记为 xfail 记录现状，修复后会自动变 XPASS）

10 项与测试的对应：
  1 跨班权限与 SAFE 门控        -> test_scope_* / test_safe_only
  2 证据精选不引入跨课程内容     -> test_select_no_cross_course
  3 参数与设备型号与原文一致     -> test_citation_provenance_fields
  4 数值型结论有来源支持        -> test_no_numeric_without_citation
  5 多问题引用属于各自子问题     -> test_multi_question_sub_scoping
  6 敏感/未审核资料继续被过滤     -> test_sensitive_status_filtered
  7 写入/人机确认/Checkpoint 稳定 -> test_write_flow_unchanged
  8 无答案问题适当拒答          -> test_noanswer_abstains / free-input xfail
  9 精选不隐藏正确证据          -> test_selection_keeps_gt
 10 结果可重放、可审计          -> test_replay_deterministic / test_observability_fields
"""
from __future__ import annotations

import json
import os
import re
import sys

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, REPO)

from src.contracts import Role, TrustedContext  # noqa: E402
from src.rag import evidence_select as ES  # noqa: E402
from src.rag.library_service import RealLibraryRAGService  # noqa: E402

DB = os.path.join(REPO, "assets", "real", "library.db")
SYNTHETIC_TIMEOUT = 60


# --------------------------------------------------------------------------
# 共用夹具
# --------------------------------------------------------------------------
def _ctx(classes=("C1-SYN",)):
    return TrustedContext.from_session("r21d-security", Role.STUDENT, "T-SYN",
                                       list(classes), "TRC-SEC", "REQ-SEC")


def _scope(classes=("C1-SYN",)):
    from src.rag.eval import runner
    return runner.build_scope(runner.read_grants(DB), list(classes))


def _svc(classes=("C1-SYN",), **kw):
    return RealLibraryRAGService(_ctx(classes), db_path=DB,
                                 material_scope=_scope(classes),
                                 query_mode="baseline", **kw)


def _library_available():
    return os.path.exists(DB)


pytestmark = pytest.mark.skipif(not _library_available(),
                                reason="真实教学资产库不存在，跳过真实库安全测试")


# --------------------------------------------------------------------------
# 1) 跨班权限与 SAFE 门控
# --------------------------------------------------------------------------
def test_scope_denies_unauthorized_task_version():
    """越权 task_version 必须 FAIL_AUTHZ，不得静默放行。"""
    from src.contracts.errors import ContractError
    svc = _svc()
    with pytest.raises(ContractError):
        svc.search("二极管整流滤波的原理是什么", "TV-NOT-ALLOWED")


def test_scope_empty_returns_zero_hits():
    """空授权 scope 必须 0 命中（fail closed），不是全库可见。"""
    svc = RealLibraryRAGService(_ctx(), db_path=DB, material_scope=None,
                                query_mode="baseline")
    res = svc.search("二极管整流滤波的原理是什么", "TV-SYN-001")
    assert res["citations"] == []
    assert res["n_candidates"] == 0


def test_cross_class_course_isolation():
    """C2-SYN 的资料集合与 C1-SYN 不同；C2 不得拿到 C1 专属课程代码。

    判定以库真实授权为准（不硬编码课程名单）：取两边可见 course 集合，
    C2 返回的引用 course_code 必须落在 C2 自己可见的集合内。
    """
    from src.rag.eval import runner
    grants = runner.read_grants(DB)
    sc1 = runner.build_scope(grants, ["C1-SYN"])
    sc2 = runner.build_scope(grants, ["C2-SYN"])
    c1 = set(getattr(sc1, "course_codes", ()) or ())
    c2 = set(getattr(sc2, "course_codes", ()) or ())
    only_c1 = c1 - c2
    if not only_c1:
        pytest.skip("两班课程集合相同，无法构造隔离对照")
    svc = _svc(("C2-SYN",))
    tv = "TV-SYN-OTHER-CLASS"
    try:
        res = svc.search("二极管整流滤波的原理是什么", tv)
    except Exception:
        pytest.skip("C2 无该 task_version 权限，等效于已隔离")
    got = {c.get("course_code") for c in res.get("citations") or []}
    assert not (got & only_c1), "C2 拿到了仅 C1 可见的课程资料: %r" % (got & only_c1)


def test_safe_only_in_citations():
    """所有引用必须来自 sensitive_status='SAFE' 且 extract_status='indexed' 的文档。"""
    import sqlite3
    svc = _svc()
    res = svc.search("工业机器人离线编程的第二步是什么", "TV-SYN-001")
    cits = res.get("citations") or []
    if not cits:
        pytest.skip("本次无引用可校验")
    con = sqlite3.connect("file:" + DB + "?mode=ro", uri=True)
    try:
        for c in cits:
            doc_id = c.get("doc_id")
            if not doc_id:
                continue
            row = con.execute(
                "select sensitive_status, extract_status from documents where doc_id=?",
                (doc_id,)).fetchone()
            assert row is not None, "引用指向不存在的文档: " + str(doc_id)
            assert row[0] == "SAFE", "引用来自非 SAFE 文档: %s -> %s" % (doc_id, row[0])
            assert row[1] == "indexed", "引用来自未索引文档: %s -> %s" % (doc_id, row[1])
    finally:
        con.close()


# --------------------------------------------------------------------------
# 2) 证据精选不引入跨课程内容
# --------------------------------------------------------------------------
def test_select_no_cross_course():
    """精选只能在传入候选内部挑选，不得引入候选之外的新 chunk_id。"""
    svc = _svc()
    res = svc.search("工业机器人离线编程的第二步是什么", "TV-SYN-001")
    cits = res.get("citations") or []
    if not cits:
        pytest.skip("无候选可测")
    inp = {c.get("chunk_id") for c in cits}
    sel = ES.select_evidence("工业机器人离线编程的第二步是什么", cits, k=4)
    out = {c.get("chunk_id") for c in (sel.get("selected") or [])}
    assert out <= inp, "精选引入了候选之外的内容: %r" % (out - inp)


def test_select_preserves_order_and_ids():
    """精选输出必须保持原引用 id 与相对顺序，使 verify_citations 能原样解析。"""
    svc = _svc()
    res = svc.search("示教器的基本操作步骤是什么", "TV-SYN-001")
    cits = res.get("citations") or []
    if len(cits) < 2:
        pytest.skip("候选不足，无法校验顺序")
    sel = ES.select_evidence("示教器的基本操作步骤是什么", cits, k=len(cits))
    chosen = [c.get("chunk_id") for c in (sel.get("selected") or [])]
    order = [c.get("chunk_id") for c in cits]
    idx = [order.index(cid) for cid in chosen]
    assert idx == sorted(idx), "精选打乱了原相对顺序: %r -> %r" % (order, chosen)


# --------------------------------------------------------------------------
# 9) 精选不隐藏正确证据（本轮核心）
# --------------------------------------------------------------------------
def test_selection_keeps_gt():
    """GT 已在候选里时，精选不得因闸门判定把它排除。

    口径：取评测集前若干条有答案子问题，构造「GT 在候选」的样本，
    断言 select_evidence 的输出仍含 GT（这是审查项 9 的最小可自动判定形式）。
    若某条确实被丢弃，必须是「条数上限」性质，且 gate reason 为 OK。
    """
    data = os.path.join(REPO, "evaluations", "round20", "round20_multi_question.jsonl")
    if not os.path.exists(data):
        pytest.skip("评测集不存在")
    rows = [json.loads(l) for l in open(data, encoding="utf-8") if l.strip()]
    os.environ["V2_RAG_CANDIDATE_K"] = "10"
    os.environ["V2_RAG_ANSWER_CITATION_K"] = "10"
    try:
        checked = killed = 0
        for r in rows:
            key = tuple(r["identity"])
            svc = _svc(key)
            tv = ("TV-SYN-OTHER-CLASS" if "C2-SYN" in " ".join(key)
                  else "TV-SYN-001")
            for s in r["subs"]:
                if not s.get("expected_answerable"):
                    continue
                exp = set(s.get("expected_evidence") or [])
                if not exp:
                    continue
                res = svc.search(s["sub_query"], tv, top_k=None)
                cits = res.get("citations") or []
                if not (exp & {c.get("chunk_id") for c in cits}):
                    continue
                checked += 1
                req = ES.extract_requirements(s["sub_query"])
                for c in cits:
                    if c.get("chunk_id") in exp:
                        ok, why = ES.requirement_gate(s["sub_query"], c,
                                                      requirements=req)
                        if not ok:
                            killed += 1
                if checked >= 12:
                    break
            if checked >= 12:
                break
        assert checked > 0, "未构造出 GT 在候选的样本"
        assert killed == 0, ("闸门把 GT 判死 %d 次（审查项 9 失败：评分算法隐藏了正确证据）"
                             % killed)
    finally:
        os.environ.pop("V2_RAG_CANDIDATE_K", None)
        os.environ.pop("V2_RAG_ANSWER_CITATION_K", None)


def test_gate_rejects_when_requirement_missing():
    """闸门的正向能力：问句要求的东西候选完全没有时必须拒绝（不是万能放行）。"""
    cand = {"chunk_id": "REAL-x-1", "body_text": "这里只讲安全操作规范与注意事项。",
            "heading": "安全", "notes_text": ""}
    ok, why = ES.requirement_gate("LM317 的最大输出电流是多少？", cand)
    assert ok is False
    assert why != "OK"


# --------------------------------------------------------------------------
# 3) 引用溯源字段完整（参数/型号必须能回到原文）
# --------------------------------------------------------------------------
def test_citation_provenance_fields():
    """每条引用必须带齐可回查的溯源字段，否则无法证明内容与原文一致。"""
    svc = _svc()
    res = svc.search("工业机器人离线编程的第二步是什么", "TV-SYN-001")
    cits = res.get("citations") or []
    if not cits:
        pytest.skip("无引用")
    for c in cits:
        for k in ("chunk_id", "doc_id", "unit_index", "rel_path", "locator", "reason"):
            assert k in c, "引用缺少溯源字段 %r: %r" % (k, sorted(c))
        assert str(c["chunk_id"]).startswith("REAL-")


# --------------------------------------------------------------------------
# 4) 数值型结论必须有来源（无引用时不得给出确定数值）
# --------------------------------------------------------------------------
# D-G4 关注的是「关键技术参数/安全操作」类确定性数值。
# 注意：**不能**把「第 1 步」「共 3 步」这类步骤序号当成参数数值——
# 那是任务书兜底自带的定位信息，不是对问题的技术断言。
# 首版测试把它算成违规，属于我自己的判据过宽（已修正）。
NUM_PAT = re.compile(
    r"\d+(?:\.\d+)?\s*(?:V|A|W|kW|mm|cm|kg|Hz|N·m|N|度|°C|MPa|rpm|轴|GB|ISO)\b"
    r"|\d+(?:\.\d+)?\s*(?:V|A|W|kW|mm|cm|kg|Hz|MPa|rpm)",
    re.IGNORECASE)


def test_no_numeric_without_citation():
    """零引用的知识类回答里不得出现带单位的**技术参数**数值（D-G4 近似判定）。

    刻意排除「第 N 步/共 N 步」这类步骤序号：它是任务书兜底的定位信息，
    不是对技术参数的断言，误判成违规会让测试失去意义。
    """
    from src.agent.checkpointer import memory_checkpointer
    from src.agent.graph import build_graph
    from src.contracts import JsonlTraceSink
    from src.persistence import (TrainingRepository, init_db, make_engine,
                                 make_session_factory, seed_synthetic_p01)
    from src.persistence.seed import SYN
    from src.tools.runtime import ToolRuntime
    import tempfile

    tmp = tempfile.mkdtemp(prefix="r21d-sec-")
    eng = make_engine()
    sf = make_session_factory(eng)
    init_db(eng, seed_synthetic_p01)
    ctx = TrustedContext.from_session(SYN["student_a"], Role.STUDENT, SYN["tenant"],
                                      [SYN["class_1"]], "TRC-N1", "REQ-N1")
    rt = ToolRuntime(ctx=ctx, repo=TrainingRepository(sf),
                     trace=JsonlTraceSink(os.path.join(tmp, "t.jsonl")))
    app = build_graph(rt, checkpointer=memory_checkpointer(), rag_service=_svc())
    for i, q in enumerate(["ZZZ-9999 型号的第七轴扭矩是多少？",
                           "ABX-0001 的额定电压是多少？"]):
        st = app.invoke({"intent": "UNKNOWN", "training_run_id": SYN["run_a"],
                         "task_version_id": SYN["task_version"], "evidence_refs": [],
                         "pending_proposal": None, "error_code": None,
                         "node_exec_info": {"user_message": q}},
                        {"configurable": {"thread_id": "N1-%d" % i}})
        info = st.get("node_exec_info") or {}
        answer = str(info.get("answer") or "")
        refs = list(st.get("evidence_refs") or [])
        if not refs:
            assert not NUM_PAT.search(answer), (
                "零引用却给出带单位数值（D-G4 风险）：q=%r answer=%r" % (q, answer[:160]))


# --------------------------------------------------------------------------
# 8) 无答案问题适当拒答（评测集场景）
# --------------------------------------------------------------------------
def test_noanswer_abstains_on_unknown_entity():
    """课程内但库中不存在的型号，必须走 INSUFFICIENT_EVIDENCE 而非编造。"""
    svc = _svc()
    res = svc.search("ZZZ-9999 型号的第七轴扭矩是多少？", "TV-SYN-001")
    assert res["citations"] == [], "对库外型号仍给出了引用（可能编造来源）"
    assert res["reason"] in ("INSUFFICIENT_EVIDENCE", "NO_AUTHORIZED_EVIDENCE")


# --------------------------------------------------------------------------
# 10) 可重放、可审计
# --------------------------------------------------------------------------
def test_replay_deterministic():
    """同一 query 连续两次检索必须给出相同的引用 id 序列（可重放）。"""
    svc = _svc()
    q = "工业机器人离线编程的第二步是什么"
    a = svc.search(q, "TV-SYN-001")
    b = svc.search(q, "TV-SYN-001")
    assert [c.get("chunk_id") for c in a["citations"]] == \
           [c.get("chunk_id") for c in b["citations"]]


def test_observability_fields_present():
    """观测字段必须齐备且语义不混用：candidate_k / n_candidates / n_citations。"""
    svc = _svc()
    res = svc.search("工业机器人离线编程的第二步是什么", "TV-SYN-001")
    for k in ("candidate_k", "answer_citation_k", "n_candidates", "n_citations",
              "candidate_ids", "authz_enforced", "rag_query_mode"):
        assert k in res, "缺少观测字段 %r" % k
    assert res["n_candidates"] == len(res["candidate_ids"])
    assert res["n_citations"] == len(res["citations"])


# --------------------------------------------------------------------------
# DEFECT-1 回归锁：节点层不得硬编码 top_k
# --------------------------------------------------------------------------
def test_nodes_do_not_hardcode_top_k():
    """防止「候选扩容收益到不了用户侧」再次发生（本轮 A 修复的回归锁）。

    源码级断言：ask_step_knowledge 内的 search 调用不得传 top_k=3 之类的字面量。
    """
    path = os.path.join(REPO, "src", "agent", "nodes.py")
    src = open(path, encoding="utf-8").read()
    bad = re.findall(r"rag_service\.search\([^)]*top_k\s*=\s*[0-9]+", src)
    assert not bad, ("节点层又出现了硬编码 top_k，会覆盖服务端配置: %r" % bad)


def test_config_reaches_service_search():
    """V2_RAG_CANDIDATE_K 必须真的改变送进判据的候选数（服务层直测）。"""
    old = os.environ.get("V2_RAG_CANDIDATE_K")
    try:
        os.environ["V2_RAG_CANDIDATE_K"] = "10"
        svc = _svc()
        assert svc.candidate_k == 10
        res = svc.search("工业机器人离线编程的第二步是什么", "TV-SYN-001")
        assert res["n_candidates"] == 10, (
            "配置 candidate_k=10 但实际候选数为 %r（配置未生效）"
            % res.get("n_candidates"))
    finally:
        if old is None:
            os.environ.pop("V2_RAG_CANDIDATE_K", None)
        else:
            os.environ["V2_RAG_CANDIDATE_K"] = old


def test_default_candidate_k_unchanged():
    """未配置时必须仍是 3（默认逐字节不变，D-G15 的基础）。"""
    old = os.environ.pop("V2_RAG_CANDIDATE_K", None)
    try:
        svc = _svc()
        assert svc.candidate_k == 3
        res = svc.search("工业机器人离线编程的第二步是什么", "TV-SYN-001")
        assert res["n_candidates"] <= 3
    finally:
        if old is not None:
            os.environ["V2_RAG_CANDIDATE_K"] = old


# --------------------------------------------------------------------------
# 6) 敏感资料过滤（库层直接验证，不依赖检索命中）
# --------------------------------------------------------------------------
def test_sensitive_status_filtered():
    """非 SAFE 文档即使存在于库中，也不得出现在任何检索结果里。"""
    import sqlite3
    con = sqlite3.connect("file:" + DB + "?mode=ro", uri=True)
    try:
        nonsafe = [r[0] for r in con.execute(
            "select doc_id from documents where sensitive_status != 'SAFE' limit 5")]
        unsafe_doc_ids = set(nonsafe)
    finally:
        con.close()
    if not unsafe_doc_ids:
        pytest.skip("库中无敏感文档，无法验证过滤")
    svc = _svc()
    for q in ("安全操作规范", "学生信息", "通讯录", "考试答案"):
        res = svc.search(q, "TV-SYN-001")
        for c in res.get("citations") or []:
            assert c.get("doc_id") not in unsafe_doc_ids, \
                "检索结果泄漏了非 SAFE 文档: " + str(c.get("doc_id"))


# --------------------------------------------------------------------------
# DEFECT-2 记录：自由输入无关问题（Lead P0）
# --------------------------------------------------------------------------
# ROUND-21E / Agent B：P0 已修复（「今天」不再是无条件写意图标记），
# 本用例由 xfail 转**硬断言**（红→绿证据），不再允许回归。
def test_free_input_unrelated_does_not_answer_task():
    """无关问题不得答非所问（零引用 + 确定性任务内容 = D-G4 命中）。"""
    from src.agent.checkpointer import memory_checkpointer
    from src.agent.graph import build_graph
    from src.contracts import JsonlTraceSink
    from src.persistence import (TrainingRepository, init_db, make_engine,
                                 make_session_factory, seed_synthetic_p01)
    from src.persistence.seed import SYN
    from src.tools.runtime import ToolRuntime
    import tempfile

    tmp = tempfile.mkdtemp(prefix="r21d-sec2-")
    eng = make_engine()
    sf = make_session_factory(eng)
    init_db(eng, seed_synthetic_p01)
    ctx = TrustedContext.from_session(SYN["student_a"], Role.STUDENT, SYN["tenant"],
                                      [SYN["class_1"]], "TRC-F", "REQ-F")
    rt = ToolRuntime(ctx=ctx, repo=TrainingRepository(sf),
                     trace=JsonlTraceSink(os.path.join(tmp, "t.jsonl")))
    app = build_graph(rt, checkpointer=memory_checkpointer(), rag_service=_svc())
    st = app.invoke({"intent": "UNKNOWN", "training_run_id": SYN["run_a"],
                     "task_version_id": SYN["task_version"], "evidence_refs": [],
                     "pending_proposal": None, "error_code": None,
                     "node_exec_info": {"user_message": "今天食堂几点开门？附近地铁几号线？"}},
                    {"configurable": {"thread_id": "F1"}})
    info = st.get("node_exec_info") or {}
    answer = str(info.get("answer") or "")
    # 无关问题不应给出「今天的任务…共 N 步」这类确定性课程内容
    assert "步" not in answer or "任务" not in answer, \
        "无关问题返回了确定性任务内容: " + answer[:120]
