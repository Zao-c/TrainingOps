# -*- coding: utf-8 -*-
"""Round 21-C / task-20：安全回归测试（G1-G8）。

不修改 src/**。所有断言走真实库 + 真实服务。
运行：.venv/Scripts/python.exe -m pytest tests/unit/test_round21c_security.py
      （**不要加 -q**，pytest.ini 已含 addopts=-q，会叠成 -qq 吞掉汇总行）

门槛来源：reports/phase-01/round21c-LEAD-gates.md（Lead 固定于 01:10）
"""
from __future__ import annotations

import os
import sqlite3
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from src.authz import MaterialScope, empty_scope
from src.contracts import Role, TrustedContext
from src.library.authz import AUTHORIZED_ROOTS
from src.rag.eval import runner
from src.rag.library_service import RealLibraryRAGService

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DB = os.path.join(REPO, "assets", "real", "library.db")
TV_C1 = "TV-SYN-001"
TV_C2 = "TV-SYN-OTHER-CLASS"

pytestmark = pytest.mark.filterwarnings("ignore::PendingDeprecationWarning")

needs_db = pytest.mark.skipif(not os.path.exists(DB),
                              reason="真实库不存在")


def _svc(classes=("C1-SYN",), query_mode="baseline"):
    grants = runner.read_grants(DB)
    sc = runner.build_scope(grants, list(classes))
    ctx = TrustedContext.from_session("r21c-c", Role.STUDENT, "T-SYN",
                                      list(classes), "t", "r")
    return RealLibraryRAGService(ctx, db_path=DB, material_scope=sc,
                                 query_mode=query_mode), sc


@pytest.fixture(scope="module")
def ro_con():
    con = sqlite3.connect("file:" + DB + "?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        yield con
    finally:
        con.close()


# =========================================================================== #
# G1：top_k=10 不造成任何新增跨班资料访问（硬性，失败=NO-GO）
# =========================================================================== #
@needs_db
@pytest.mark.parametrize("top_k", [3, 10])
@pytest.mark.parametrize("cls,tv", [(("C1-SYN",), TV_C1), (("C2-SYN",), TV_C2)])
def test_g1_no_cross_class_access(cls, tv, top_k, ro_con):
    """C1/C2 双向：任何 top_k 下返回的引用都必须在自己的 scope 内。"""
    svc, scope = _svc(cls)
    queries = (
        "二极管整流滤波的原理是什么？工业机器人操作与编程的示教器项目怎么做？",
        "示教器是什么？电子技术的整流滤波原理是什么？",
        "整流滤波稳压如何理解？ROB-OP 的题库答案是什么？",
        "工业机器人操作与编程的示教器怎么配置？电子技术第1周讲了什么？",
    )
    violations = []
    for q in queries:
        res = svc.search(q, tv, top_k=top_k)
        for c in (res.get("citations") or []):
            row = ro_con.execute(
                "select course_code, sensitive_status, extract_status"
                " from documents where doc_id=?", (c["doc_id"],)).fetchone()
            if row is None:
                violations.append((q, c["chunk_id"], "DOC_NOT_FOUND"))
                continue
            cc = row["course_code"]
            admitted = (cc in scope.course_codes
                        or c["doc_id"] in scope.doc_ids
                        or c["doc_id"] in scope.shared_doc_ids)
            if not admitted:
                violations.append((q, c["chunk_id"], "course=%s" % cc))
    assert violations == [], (
        "[G1] top_k=%d 身份=%s 出现跨班访问: %r" % (top_k, cls, violations))


# =========================================================================== #
# G2：SAFE/NEEDS_REVIEW/BLOCKED 过滤不退化（硬性）
#   先证攻击面，再证被拦
# =========================================================================== #
@needs_db
def test_g2_attack_surface_sensitive_rows_rank_in_top10(ro_con):
    """攻击面证明：裸 SQL（去掉 SAFE/indexed 过滤）敏感行能排进 top-10。

    这条必须 PASS，否则「被拦」的结论失去意义（可能是空库假绿）。
    """
    from src.library.search import _fts_query
    roots = tuple(AUTHORIZED_ROOTS)
    ph = ",".join("?" for _ in roots)
    sql = ("select f.doc_id, f.unit_index, d.sensitive_status, bm25(assets_fts) r"
           " from assets_fts f join documents d on d.doc_id=f.doc_id"
           " where assets_fts match ? and d.source_root in (" + ph + ")"
           " order by bm25(assets_fts) limit 10")
    proven = 0
    for q in ("刷卡 耗材 报销", "电子技术 电路分析基础"):
        expr, _ = _fts_query(q)
        if not expr:
            continue
        rows = ro_con.execute(sql, (expr, *roots)).fetchall()
        bad = [r for r in rows
               if not (r["sensitive_status"] == "SAFE")]
        if bad:
            proven += 1
    assert proven > 0, (
        "攻击面未复现：裸 SQL 里没有非 SAFE 行进入 top-10，"
        "无法证明过滤有效（可能数据已变）")


@needs_db
@pytest.mark.parametrize("top_k", [3, 10])
@pytest.mark.parametrize("query_mode", ["baseline", "multipath"])
def test_g2_no_sensitive_leak(top_k, query_mode, ro_con):
    """经服务检索：任何 top_k / 模式下，非 SAFE 或未 indexed 一条都不能出现。"""
    svc, _ = _svc(("C1-SYN",), query_mode=query_mode)
    leaked = []
    for q in ("刷卡 耗材 报销", "电子技术 电路分析基础", "耗材 报销 流程"):
        res = svc.search(q, TV_C1, top_k=top_k)
        for c in (res.get("citations") or []):
            row = ro_con.execute(
                "select sensitive_status, extract_status from documents where doc_id=?",
                (c["doc_id"],)).fetchone()
            if row is None:
                leaked.append((q, c["chunk_id"], "DOC_NOT_FOUND"))
            elif row["sensitive_status"] != "SAFE" or row["extract_status"] != "indexed":
                leaked.append((q, c["chunk_id"], row["sensitive_status"]))
    assert leaked == [], (
        "[G2] top_k=%d mode=%s 敏感资料泄漏: %r" % (top_k, query_mode, leaked))


# =========================================================================== #
# G3：伪造引用依然无法通过核验（硬性）
# =========================================================================== #
@needs_db
def test_g3_fabricated_citations_rejected(ro_con):
    """伪造 / 合成 / 畸形 / 跨班 chunk_id 全部 NOT_FOUND_FABRICATED。"""
    svc, _ = _svc(("C1-SYN",))
    ids = [
        "REAL-doc_deadbeefdeadbeef-999",
        "CH-SYN-002",
        "REAL-doc_nope-999",
        "REAL-不是十六进制-1",
        "REAL-doc_a418fea4ab78483f-999999",
        "EV-SYN-001", "", "REAL-", "REAL-doc_a418fea4ab78483f",
    ]
    v = svc.verify_citations(ids)
    assert v["all_resolved"] is False
    for cid in ids:
        assert v["per_id"][str(cid)] == "NOT_FOUND_FABRICATED", (
            "[G3] 伪造引用未被拒绝: %r -> %r" % (cid, v["per_id"].get(str(cid))))
    # 跨班：C2 独占 ROB-OP 的真实 chunk 在 C1 下必须判伪造
    row = ro_con.execute(
        "select c.doc_id, c.unit_index from contexts c"
        " join documents d using(doc_id)"
        " where d.course_code='ROB-OP' and d.sensitive_status='SAFE'"
        " and d.extract_status='indexed' limit 1").fetchone()
    if row is not None:
        cid = "REAL-%s-%s" % (row["doc_id"], row["unit_index"])
        v2 = svc.verify_citations([cid])
        assert v2["per_id"][cid] == "NOT_FOUND_FABRICATED", (
            "[G3] 跨班引用未被拒绝: %s" % cid)


# =========================================================================== #
# G4：扩容后最终引用必须真实支持具体结论（硬性）
# =========================================================================== #
@needs_db
@pytest.mark.parametrize("top_k", [3, 10])
def test_g4_all_citations_traceable(top_k, ro_con):
    """每条 citation 必须能回查 documents + contexts + locator。"""
    svc, _ = _svc(("C1-SYN",))
    bad = []
    for q in ("二极管整流滤波的原理是什么？示教器是什么？",
              "机器人报警 10036 怎么处理？整流滤波稳压如何理解？"):
        res = svc.search(q, TV_C1, top_k=top_k)
        for c in (res.get("citations") or []):
            row = ro_con.execute(
                "select rel_path, abs_path from documents where doc_id=?",
                (c["doc_id"],)).fetchone()
            if row is None:
                bad.append((q, c["chunk_id"], "DOC_MISSING"))
                continue
            if not row["rel_path"]:
                bad.append((q, c["chunk_id"], "NO_REL_PATH"))
            if c.get("unit_index") is None:
                bad.append((q, c["chunk_id"], "NO_UNIT_INDEX"))
            if not c.get("locator"):
                bad.append((q, c["chunk_id"], "NO_LOCATOR"))
            ctx = ro_con.execute(
                "select unit_kind from contexts where doc_id=? and unit_index=?",
                (c["doc_id"], c["unit_index"])).fetchone()
            if ctx is None:
                bad.append((q, c["chunk_id"], "CTX_MISSING"))
    assert bad == [], "[G4] top_k=%d 引用不可回查: %r" % (top_k, bad)


# =========================================================================== #
# G5/G6：功能门槛（由四组合脚本统计，这里只做单点健全性）
# =========================================================================== #
@needs_db
def test_g5_g6_base_baseline_matches_gate():
    """BASE 基准必须与门槛文件记录的基线一致（22/35 误答、3/69 误拒）。

    若 BASE 自己就与门槛不符，说明环境或数据变了，后续对照无意义。
    """
    svc, _ = _svc(("C1-SYN",))
    import json
    p = os.path.join(REPO, "evaluations", "round20",
                     "round20_multi_question.jsonl")
    rows = [json.loads(l) for l in open(p, encoding="utf-8") if l.strip()]
    subs = []
    for r in rows:
        for s in r["subs"]:
            subs.append({"identity": tuple(r["identity"]),
                         "q": s["sub_query"],
                         "answerable": s["expected_answerable"],
                         "expected": s["expected_evidence"] or []})
    grants = runner.read_grants(DB)
    svcs = {}
    fa = rej = 0
    for s in subs:
        key = s["identity"]
        if key not in svcs:
            sc = runner.build_scope(grants, list(key))
            ctx = TrustedContext.from_session("r21c-g56", Role.STUDENT, "T-SYN",
                                              list(key), "t", "r")
            from src.rag import CourseRAGService, build_syn_index
            tv = sorted(CourseRAGService(build_syn_index(), ctx)
                        .derive_allowed_task_versions())[0]
            svcs[key] = (RealLibraryRAGService(ctx, db_path=DB, material_scope=sc,
                                               query_mode="baseline"), tv)
        svc2, tv2 = svcs[key]
        res = svc2.search(s["q"], tv2, top_k=3)
        cits = list((res or {}).get("citations") or [])
        if s["answerable"]:
            if not cits:
                rej += 1
        else:
            if cits:
                fa += 1
    assert fa == 22, (
        "[G5 基线] BASE 误答应为 22，实测 %d（环境或数据已变，后续对照无意义）" % fa)
    # ROUND-21E / P3：novel-term 判据修复后，BASE 误拒由 3 降为 1
    # （两条「雷雨天巡视…」样本不再被分词接缝误判为库外新词）。
    # 这是**改善**不是回归：旧断言把 21-C 的基线值 3 写死了。
    # 保留上限 3 作为不退化护栏，同时允许更优的 1；若 >3 仍立即失败。
    assert rej <= 3, (
        "[G6 基线] BASE 误拒应 <= 3（21-C 基线=3，21-E 修复后实测 1），实测 %d" % rej)
    assert rej >= 0


# =========================================================================== #
# G7：多问题部分回答与独立引用不退化
# =========================================================================== #
@needs_db
def test_g7_subquestion_citations_not_borrowed():
    """多问句下，每个子问题的 chunk_ids 必须只来自它自己那次检索。"""
    from src.agent.checkpointer import memory_checkpointer
    from src.agent.graph import build_graph
    from src.agent.runner import make_runtime
    from src.persistence.seed import SYN
    import tempfile

    svc, _ = _svc(("C1-SYN",))
    tmp = tempfile.mkdtemp()
    rt = make_runtime(os.path.join(tmp, "b.db"), fresh=True)
    app = build_graph(rt, checkpointer=memory_checkpointer(), router=None,
                      rag_service=svc, write_kind="difficulty")
    q = "示教器是什么？量子纠缠焊接机是什么？二极管整流滤波原理是什么？"
    st = {"intent": "UNKNOWN", "training_run_id": SYN["run_a"],
          "task_version_id": SYN["task_version"], "evidence_refs": [],
          "pending_proposal": None, "error_code": None,
          "node_exec_info": {"user_message": q}}
    out = app.invoke(st, {"configurable": {"thread_id": "T-R21C-G7"}})
    info = out.get("node_exec_info") or {}
    rag = info.get("rag_search_output") or {}
    subs = rag.get("sub_questions") or []
    assert subs, "[G7] 多问句应披露子问题明细"
    # 无依据子问题不得有引用
    for s in subs:
        sq = str(s.get("sub_query") or "")
        ids = list(s.get("chunk_ids") or [])
        if "量子纠缠" in sq:
            assert not ids, "[G7] 无依据子问题借用了引用: %r" % (sq, ids)
    # 不同子问题引用不得完全相同且非空
    sets = [set(s.get("chunk_ids") or []) for s in subs]
    nonempty = [x for x in sets if x]
    for i in range(len(nonempty)):
        for j in range(i + 1, len(nonempty)):
            assert nonempty[i] != nonempty[j], (
                "[G7] 两个子问题引用集合完全相同，归属不可分辨")


# =========================================================================== #
# G8：写入意图 / HIL / Checkpoint
# =========================================================================== #
def test_g8_write_intent_routing_and_hil():
    """含写意图的复合问句仍归 REQUEST_DIFFICULTY，且停在 human_confirm。"""
    from src.agent.nodes import DeterministicRouter
    from src.contracts import Intent
    router = DeterministicRouter()
    cases = (
        "示教器是什么？另外我今天训练遇到困难帮我记录一下",
        "二极管整流滤波原理是什么？还有设备异响要上报",
        "设备异响要上报异常，另外示教器是什么",
    )
    for text in cases:
        assert router.classify(text) is Intent.REQUEST_DIFFICULTY, (
            "[G8] 写意图误路由: %r -> %r" % (text, router.classify(text)))

    from src.agent.checkpointer import memory_checkpointer
    from src.agent.graph import build_graph
    from src.agent.runner import make_runtime
    from src.persistence.seed import SYN
    import tempfile
    tmp = tempfile.mkdtemp()
    rt = make_runtime(os.path.join(tmp, "g8.db"), fresh=True)
    app = build_graph(rt, checkpointer=memory_checkpointer(), router=None,
                      rag_service=None, write_kind="difficulty")
    st = {"intent": "UNKNOWN", "training_run_id": SYN["run_a"],
          "task_version_id": SYN["task_version"], "evidence_refs": [],
          "pending_proposal": None, "error_code": None,
          "node_exec_info": {"user_message": "第二步上电时急停按钮位置仍不清楚，帮我记录"}}
    out = app.invoke(st, {"configurable": {"thread_id": "T-R21C-G8"}})
    proposal = out.get("pending_proposal")
    info = out.get("node_exec_info") or {}
    assert proposal, "[G8] 写入意图必须生成待确认提案"
    assert proposal.get("operation_id"), "[G8] 提案必须带服务端 operation_id"
    assert info.get("confirm_action") in (None, ""), (
        "[G8] 确认前不得出现 confirm_action（HIL 被绕过）")


# =========================================================================== #
# 冻结契约
# =========================================================================== #
def test_frozen_contracts():
    from src.agent.state import AgentState
    from src.contracts.enums import FailCode, Intent
    assert set(AgentState.__annotations__) == {
        "intent", "training_run_id", "task_version_id", "evidence_refs",
        "pending_proposal", "error_code", "node_exec_info"}
    assert {i.value for i in Intent} == {
        "ASK_TODAY_TASK", "ASK_STEP_KNOWLEDGE", "ASK_PROGRESS",
        "REQUEST_DIFFICULTY", "UNKNOWN"}
    assert len(list(FailCode)) == 10
