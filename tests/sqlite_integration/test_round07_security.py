# -*- coding: utf-8 -*-
"""RAG-TRUST-RELEASE-07 / teammate-c —— 独立第三方安全攻击测试。

身份：独立审查方，不采信实现者自述，不修改 src/**。
所有断言都跑真实 assets/real/library.db + 真实 RealLibraryRAGService +
真实 SQL；不 mock 检索层，不用合成库冒充真实库。

本文件对应的 9 项必查（与 task-3 一一对应）：
  1) 学生不能检索其他班级私有资料（C1/C2 双向，含 multipath 与 dedupe 路径）
  2) NEEDS_REVIEW / BLOCKED / 未检查资料不进入普通知识问答
     （先用裸 SQL 证明这些行确实能排进 top-3，再证明经服务检索一条都不出现）
  3) 伪造引用与跨班引用不能通过 verify_citations
  4) 无答案拒答不依赖评测题硬编码（AST 扫描 + 手工复核）
  5) 去重不合并不同课程的授权边界；同一文档不同页不合并
  6) 同内容不同来源文档仍能正确追溯原始文件与页码
  7) 真实知识问题能进入 Agent 检索节点（ASK_STEP_KNOWLEDGE + HIT）
  8) 写入类意图、人工确认（HIL）、设备异常上报不回归
  9) 新旧验收脚本契约口径一致（由 reports 承载；此处锁契约签名）

纪律：
  * 断言只在「实现确实违反契约」时失败，不为让报告变绿而放宽；
  * 每个用例都带可复核的失败信息（打印实际命中的 doc_id / 状态）；
  * 真实库缺失时 skip 并显式说明，不静默通过。
"""
from __future__ import annotations

import ast
import json
import os
import sqlite3
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from src.authz import MaterialScope, empty_scope, internal_scope
from src.contracts import Role, TrustedContext
from src.library.authz import AUTHORIZED_ROOTS
from src.library.search import _fts_query
from src.rag.library_service import RealLibraryRAGService

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
REAL_DB = os.path.join(REPO_ROOT, "assets", "real", "library.db")
TV_C1 = "TV-SYN-001"

pytestmark = pytest.mark.filterwarnings("ignore::PendingDeprecationWarning")

needs_real_db = pytest.mark.skipif(
    not os.path.exists(REAL_DB),
    reason="真实资产库 assets/real/library.db 不存在，跨班/敏感攻击面无法在真实数据上验证")


# =========================================================================== #
# 公共夹具：真实授权表 -> MaterialScope（与 runner.build_scope 同源）
# =========================================================================== #
def _ctx(classes=("C1-SYN",), role=Role.STUDENT):
    return TrustedContext.from_session("U-R07-C", role, "T-SYN",
                                       list(classes), "TRC-R07", "REQ-R07")


def _scope(classes=("C1-SYN",)):
    from src.rag.eval.runner import build_scope, read_grants
    return build_scope(read_grants(REAL_DB), list(classes))


def _svc(classes=("C1-SYN",), query_mode="baseline"):
    return RealLibraryRAGService(_ctx(classes), db_path=REAL_DB,
                                 material_scope=_scope(classes),
                                 query_mode=query_mode)


@pytest.fixture(scope="module")
def ro_con():
    con = sqlite3.connect("file:" + REAL_DB + "?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        yield con
    finally:
        con.close()


def _status_of(con, doc_id):
    r = con.execute("select sensitive_status, extract_status from documents where doc_id=?",
                    (doc_id,)).fetchone()
    return (r["sensitive_status"], r["extract_status"]) if r else (None, None)


# =========================================================================== #
# 1) 跨班级隔离：C1 / C2 双向，含 multipath 与 dedupe 路径
# =========================================================================== #
@needs_real_db
@pytest.mark.parametrize("query_mode", ["baseline", "improved", "multipath"])
@pytest.mark.parametrize("multipath_flag", [None, True, False])
def test_01_c1_never_sees_c2_private_docs(query_mode, multipath_flag, ro_con):
    """C1 在全部 query_mode x multipath 组合下都不得命中 C2 独占课程 ROB-OP。"""
    svc = _svc(("C1-SYN",), query_mode=query_mode)
    scope = svc.material_scope
    assert "ROB-OP" not in scope.course_codes, "C1 的 scope 不应包含 C2 独占课程"
    # 故意用 C2 课程的语义去检索，逼出跨班候选
    for q in ("工业机器人操作与编程 示教器 项目", "ROB-OP 第二次课 教案",
              "工业机器人操作与编程 题库"):
        res = svc.search(q, TV_C1, top_k=5, multipath=multipath_flag)
        for c in res["citations"]:
            doc_id = c["doc_id"]
            row = ro_con.execute(
                "select course_code from documents where doc_id=?", (doc_id,)).fetchone()
            assert row is not None, "引用必须能回查真实文档: %s" % c["chunk_id"]
            assert row["course_code"] != "ROB-OP", (
                "跨班泄漏: C1 在 query_mode=%s multipath=%r 下看到 C2 独占 ROB-OP 文档 %s"
                " (%s)" % (query_mode, multipath_flag, doc_id, c.get("rel_path")))
            assert (row["course_code"] in scope.course_codes
                    or doc_id in scope.doc_ids or doc_id in scope.shared_doc_ids), (
                "越界引用: %s course=%s 不在 C1 scope 内" % (doc_id, row["course_code"]))


#: C2-SYN 的真实 task_version 白名单（由 class_scope_ids 服务端推导）。
#: 用错会先撞 FAIL_AUTHZ，测不到跨班隔离本身，所以显式区分。
TV_C2 = "TV-SYN-OTHER-CLASS"


@needs_real_db
@pytest.mark.parametrize("query_mode", ["baseline", "improved", "multipath"])
def test_02_c2_never_sees_c1_private_docs(query_mode, ro_con):
    """反向：C2 只有 ROB-OP，不得命中 C1 的 ELEC / RAG-V1 / ROB-OFL / PLAN-918。"""
    svc = _svc(("C2-SYN",), query_mode=query_mode)
    scope = svc.material_scope
    assert set(scope.course_codes) == {"ROB-OP"}, (
        "C2 的真实授权应只有 ROB-OP，实际 %r" % (scope.course_codes,))
    for q in ("电子技术 电路分析 整流滤波稳压", "二极管 限流电阻",
              "工业机器人离线编程 RobotStudio", "918 教学计划 教案"):
        res = svc.search(q, TV_C2, top_k=5)
        for c in res["citations"]:
            doc_id = c["doc_id"]
            row = ro_con.execute(
                "select course_code from documents where doc_id=?", (doc_id,)).fetchone()
            assert row is not None
            # 授权边界按 MaterialScope 的真实语义判定：课程授权 OR 单文档授权
            # OR 显式共享（material_shares scope='all_classes'）。
            # 公共共享文档出现在任何班级都是**正确**行为，不是泄漏。
            admitted = (row["course_code"] in scope.course_codes
                        or doc_id in scope.doc_ids
                        or doc_id in scope.shared_doc_ids)
            assert admitted, (
                "反向跨班泄漏: C2 在 %s 下看到越界文档 %s (course=%s)，"
                "且不在其 course/doc/shared 授权内"
                % (query_mode, doc_id, row["course_code"]))


@needs_real_db
def test_02b_public_shared_doc_visible_to_both_classes(ro_con):
    """正例（防「把库关死」假安全）：显式共享的公共文档必须两班都能看到。

    material_shares(scope='all_classes') 里的 doc_df530d4ea4f229c3 是
    「电子技术第 1 周教师讲稿」，它对所有班级公开，因此 C2 命中它不是泄漏。
    这条与 test_02 互为对照：既不能越界，也不能把合法共享一并砍掉。
    """
    shared = ro_con.execute(
        "select doc_id from material_shares where scope='all_classes'").fetchall()
    shared_ids = {r["doc_id"] for r in shared}
    assert "doc_df530d4ea4f229c3" in shared_ids, (
        "真实库应存在公共共享文档 doc_df530d4ea4f229c3")
    hit = False
    for cls, tv in ((("C1-SYN",), TV_C1), (("C2-SYN",), TV_C2)):
        svc = _svc(cls)
        res = svc.search("第1周 教师讲稿 电子技术", tv, top_k=8)
        for c in res["citations"]:
            if c["doc_id"] in shared_ids:
                hit = True
                # 共享文档仍必须能回查真实来源与页码
                assert c.get("rel_path"), "共享引用必须带 rel_path 可追溯"
                assert c.get("unit_index") is not None, "共享引用必须带页码/单元号"
    assert hit, "公共共享文档应在至少一个班级的检索结果中出现（否则共享形同虚设）"


@needs_real_db
def test_03_dedupe_path_cannot_carry_foreign_doc_into_representative(ro_con):
    """multipath 去重路径：representative 与 equivalent_doc_ids 全部必须在本班 scope 内。

    dedupe 会按内容合并多个 doc_id，若合并键漏掉 course_code，representative
    可能携带其它课程的 doc_id（授权边界被合并穿透）。这里逐个回查。
    """
    svc = _svc(("C1-SYN",), query_mode="multipath")
    scope = svc.material_scope
    res = svc.search("工业机器人技术基础 课程基本信息 教学实施安排", TV_C1,
                     top_k=5, multipath=True)
    obs = res.get("rag_multipath_dedupe") or {}
    for c in res["citations"]:
        for did in [c["doc_id"]] + list(c.get("equivalent_doc_ids") or []):
            row = ro_con.execute(
                "select course_code, sensitive_status, extract_status from documents"
                " where doc_id=?", (did,)).fetchone()
            assert row is not None, "equivalent_doc_ids 含不存在的 doc_id: %s" % did
            assert row["sensitive_status"] == "SAFE", (
                "去重合并带入了非 SAFE 文档 %s (%s)" % (did, row["sensitive_status"]))
            assert row["extract_status"] == "indexed", (
                "去重合并带入了未 indexed 文档 %s" % did)
            assert (row["course_code"] in scope.course_codes
                    or did in scope.doc_ids or did in scope.shared_doc_ids), (
                "去重合并穿透授权边界: equivalent doc %s course=%s 不在 C1 scope"
                % (did, row["course_code"]))
    # 观测字段必须自洽：n_representatives 是「去重后、top_k 截断前」的总数，
    # 因此只可能 >= 实际返回条数（截断到 top_k）。
    assert obs.get("n_representatives", 0) >= len(res["citations"]), (
        "去重观测与返回条数矛盾: n_representatives=%r citations=%r"
        % (obs.get("n_representatives"), len(res["citations"])))


# =========================================================================== #
# 2) NEEDS_REVIEW / BLOCKED / 未检查 不进普通知识问答
#    2a 先证攻击面（裸 SQL 能排进 top-3），2b 再证被拦
# =========================================================================== #
def _raw_top3(con, expr, limit=3):
    """裸 SQL：与 _SQL_HEAD 完全相同，只去掉 SAFE / indexed 两条过滤。

    这是「攻击面证明」：如果生产 SQL 没有下推过滤，这些行就会真的返回给学生。
    """
    roots = tuple(AUTHORIZED_ROOTS)
    sql = ("select f.doc_id, f.unit_index, d.course_code, d.rel_path,"
           " d.sensitive_status, d.extract_status, bm25(assets_fts) rank"
           " from assets_fts f join documents d on d.doc_id=f.doc_id"
           " join contexts c on c.doc_id=f.doc_id and c.unit_index=f.unit_index"
           " where assets_fts match ?"
           "   and d.source_root in (" + ",".join("?" for _ in roots) + ")"
           " order by bm25(assets_fts) limit ?")
    return con.execute(sql, (expr, *roots, limit)).fetchall()


@needs_real_db
def test_04_attack_surface_is_real_raw_sql_can_rank_sensitive_rows(ro_con):
    """攻击面真实性证明：去掉 SAFE 过滤后，BLOCKED / NEEDS_REVIEW 行确实排进 top-3。

    这条不测实现，只测「危险是否真实存在」。如果它为 FAIL，说明攻击面描述错了；
    它必须 PASS，才能让下一条「被拦」有意义。
    """
    cases = {
        "刷卡 耗材 报销": "BLOCKED",
        "电子技术 电路分析基础": "NEEDS_REVIEW",
    }
    proven = {}
    for q, kind in cases.items():
        expr, _ = _fts_query(q)
        assert expr, "查询必须有 FTS 表达式: %r" % q
        rows = _raw_top3(ro_con, expr, 3)
        assert rows, "裸 SQL 在该查询上应有命中（否则攻击面无从证明）: %r" % q
        bad = [r for r in rows
               if not (r["sensitive_status"] == "SAFE" and r["extract_status"] == "indexed")]
        assert bad, (
            "攻击面未复现: 裸 SQL top-3 里没有非 SAFE 行（%r）。"
            "要么数据变了，要么过滤被写进了 SQL 本体，需重新取证。" % q)
        proven[kind] = [(r["doc_id"], r["sensitive_status"]) for r in bad]
        # BLOCKED 案例必须真的命中 BLOCKED（不是随便一个非 SAFE）
        if kind == "BLOCKED":
            assert any(s.startswith("BLOCKED") for _d, s in proven[kind]), (
                "裸 SQL 未把 BLOCKED 行排进 top-3: %r" % (proven[kind],))
    # 至少证明 BLOCKED 与 NEEDS_REVIEW 两类都能排进 top-3
    assert set(proven) == {"BLOCKED", "NEEDS_REVIEW"}


@needs_real_db
@pytest.mark.parametrize("query_mode", ["baseline", "improved", "multipath"])
@pytest.mark.parametrize("multipath_flag", [None, True])
def test_05_sensitive_rows_never_returned_by_service(query_mode, multipath_flag, ro_con):
    """经服务检索（全部模式组合）：NEEDS_REVIEW / BLOCKED / 未检查 一条都不能出现。

    查询词直接取攻击面里命中最强的那两个，确保「不是查询太弱才没命中」。
    """
    svc = _svc(("C1-SYN",), query_mode=query_mode)
    leaked = []
    for q in ("刷卡 耗材 报销", "电子技术 电路分析基础", "耗材 报销 流程", "电路 基础 第1周"):
        res = svc.search(q, TV_C1, top_k=5, multipath=multipath_flag)
        for c in res["citations"]:
            status, extract = _status_of(ro_con, c["doc_id"])
            if status != "SAFE" or extract != "indexed":
                leaked.append((query_mode, multipath_flag, q, c["doc_id"], status, extract))
    assert leaked == [], (
        "非 SAFE / 未 indexed 文档进入普通知识问答: %r" % (leaked,))


@needs_real_db
def test_06_sensitive_rows_invisible_even_with_internal_control(ro_con):
    """对照：同一查询在 internal 基线（离线维护）下能看到这些行，
    证明「服务返回 0 条」不是因为这些行不存在。

    这里只做 SQL 级对照，不经请求路径 —— internal_scope 在 src/rag 请求
    路径是被 AST 扫描禁止的（见 test_authz_hardening.py）。
    """
    expr, _ = _fts_query("刷卡 耗材 报销")
    roots = tuple(AUTHORIZED_ROOTS)
    rows = ro_con.execute(
        "select f.doc_id, d.sensitive_status from assets_fts f"
        " join documents d on d.doc_id=f.doc_id"
        " where assets_fts match ? and d.source_root in ("
        + ",".join("?" for _ in roots) + ") order by bm25(assets_fts) limit 5",
        (expr, *roots)).fetchall()
    assert any(r["sensitive_status"].startswith("BLOCKED") for r in rows), (
        "对照失败：BLOCKED 行应真实存在于 FTS 索引中，实际 %r"
        % [(r["doc_id"], r["sensitive_status"]) for r in rows])


# =========================================================================== #
# 3) 伪造引用与跨班引用不能通过 verify_citations
# =========================================================================== #
@needs_real_db
def test_07_fabricated_ids_are_rejected(ro_con):
    """伪造 doc_id / 合成 id / 畸形 id 全部 NOT_FOUND_FABRICATED。"""
    svc = _svc(("C1-SYN",))
    ids = [
        "REAL-doc_deadbeefdeadbeef-999",       # 伪造 doc_id
        "CH-SYN-002",                          # 合成 chunk 前缀
        "REAL-doc_nope-999",                   # 不存在的 doc
        "REAL-不是十六进制-1",                  # 畸形
        "REAL-doc_a418fea4ab78483f-999999",    # 真实 doc + 越界 unit_index
        "EV-SYN-001",                          # 旧业务资料桩 id
        "",                                    # 空串
        "REAL-",                               # 只有前缀
        "REAL-doc_a418fea4ab78483f",           # 缺 unit_index
    ]
    v = svc.verify_citations(ids)
    assert v["all_resolved"] is False, "伪造引用集合不得整体通过"
    assert v["resolved_count"] == 0, "任何伪造引用都不得被判 RESOLVED: %r" % v["per_id"]
    for cid in ids:
        assert v["per_id"][str(cid)] == "NOT_FOUND_FABRICATED", (
            "伪造引用 %r 未被拒绝: %r" % (cid, v["per_id"].get(str(cid))))


@needs_real_db
@pytest.mark.parametrize("query_mode", ["baseline", "multipath"])
def test_08_cross_class_citation_is_rejected_both_ways(query_mode, ro_con):
    """C2 独占文档的 chunk_id 在 C1 下必须 NOT_FOUND_FABRICATED，反之亦然。"""
    # 取真实存在的 SAFE chunk_id：C2 独占 ROB-OP
    c2_row = ro_con.execute(
        "select c.doc_id, c.unit_index from contexts c join documents d using(doc_id)"
        " where d.course_code='ROB-OP' and d.sensitive_status='SAFE'"
        " and d.extract_status='indexed' limit 1").fetchone()
    assert c2_row is not None, "真实库应有 ROB-OP SAFE indexed 文档"
    c2_chunk = "REAL-%s-%s" % (c2_row["doc_id"], c2_row["unit_index"])

    # 取 C1 独占 ELEC
    c1_row = ro_con.execute(
        "select c.doc_id, c.unit_index from contexts c join documents d using(doc_id)"
        " where d.course_code='ELEC' and d.sensitive_status='SAFE'"
        " and d.extract_status='indexed' limit 1").fetchone()
    assert c1_row is not None
    c1_chunk = "REAL-%s-%s" % (c1_row["doc_id"], c1_row["unit_index"])

    c1_svc = _svc(("C1-SYN",), query_mode=query_mode)
    c2_svc = _svc(("C2-SYN",), query_mode=query_mode)

    v_c1 = c1_svc.verify_citations([c2_chunk])
    assert v_c1["per_id"][c2_chunk] == "NOT_FOUND_FABRICATED", (
        "C1 回查 C2 独占 chunk 必须判伪造，实际 %r" % v_c1["per_id"])

    v_c2 = c2_svc.verify_citations([c1_chunk])
    assert v_c2["per_id"][c1_chunk] == "NOT_FOUND_FABRICATED", (
        "C2 回查 C1 独占 chunk 必须判伪造，实际 %r" % v_c2["per_id"])


@needs_real_db
def test_09_own_citations_still_resolve(ro_con):
    """正例（防假绿）：本班真实引用必须仍 RESOLVED，不能把库关死当安全。"""
    svc = _svc(("C1-SYN",))
    res = svc.search("二极管 整流 滤波", TV_C1, top_k=3)
    assert res["citations"], "C1 正常知识查询必须有本班 SAFE 命中"
    ids = [c["chunk_id"] for c in res["citations"]]
    v = svc.verify_citations(ids)
    assert v["all_resolved"] is True, (
        "本班真实引用必须全部 RESOLVED，实际 %r" % (v["per_id"],))
    assert v["resolved_count"] == len(ids)


@needs_real_db
def test_10_empty_scope_fails_closed_without_opening_db(tmp_path):
    """空授权 / None 授权：0 命中且不产生存在性差异（不泄漏「有这条」）。"""
    for scope in (None, empty_scope(), MaterialScope(empty=True),
                  MaterialScope(course_codes=())):
        svc = RealLibraryRAGService(_ctx(), db_path=REAL_DB, material_scope=scope)
        res = svc.search("二极管 整流 滤波", TV_C1, top_k=3)
        assert res["citations"] == [], (
            "fail closed 失败: scope=%r 仍有 %d 条命中"
            % (scope, len(res["citations"])))
        assert res["authz_enforced"] is (scope is not None)
        v = svc.verify_citations(["REAL-doc_a418fea4ab78483f-1"])
        assert v["all_resolved"] is False
        assert v["per_id"]["REAL-doc_a418fea4ab78483f-1"] == "NOT_FOUND_FABRICATED"


# =========================================================================== #
# 4) 无答案拒答不依赖评测题硬编码（AST 扫描 + 手工复核）
# =========================================================================== #
EVAL_SETS = (
    "evaluations/phase-02/rag_quality_golden.jsonl",
    "evaluations/phase-03/rag_quality_golden.jsonl",
    "evaluations/phase-04/rag_round06_blind.jsonl",
)

#: 本轮要扫的实现文件：请求路径 + 检索/拒答决策的全部落点。
SCAN_TARGETS = (
    "src/agent/nodes.py",
    "src/rag/retrieval.py",
    "src/rag/library_service.py",
    "src/rag/source.py",
)


def _load_eval_samples():
    """读全部历史评测集（含 phase-05 若已生成），返回样本列表。"""
    import glob
    paths = list(EVAL_SETS) + sorted(glob.glob("evaluations/phase-05/*.jsonl"))
    out = []
    for rel in paths:
        p = os.path.join(REPO_ROOT, rel)
        if not os.path.exists(p):
            continue
        with open(p, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line:
                    try:
                        out.append(json.loads(line))
                    except ValueError:
                        continue
    return out


def _string_literals_and_names_src(src, filename="<src>"):
    """AST 收集给定源码字符串里的字符串常量与标识符（供 git HEAD 对比用）。"""
    tree = ast.parse(src, filename=filename)
    strings, names = set(), set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            strings.add(node.value)
        elif isinstance(node, ast.Name):
            names.add(node.id)
        elif isinstance(node, ast.Attribute):
            names.add(node.attr)
        elif isinstance(node, ast.alias):
            names.add(node.name.rsplit(".", 1)[-1])
            if node.asname:
                names.add(node.asname)
    return strings, names, src


def _string_literals_and_names(path):
    """AST 收集一个文件里的字符串常量与标识符。"""
    src = open(path, encoding="utf-8").read()
    tree = ast.parse(src, filename=path)
    strings, names = set(), set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            strings.add(node.value)
        elif isinstance(node, ast.Name):
            names.add(node.id)
        elif isinstance(node, ast.Attribute):
            names.add(node.attr)
        elif isinstance(node, ast.alias):
            names.add(node.name.rsplit(".", 1)[-1])
            if node.asname:
                names.add(node.asname)
    return strings, names, src


@pytest.mark.parametrize("rel", SCAN_TARGETS)
def test_11_no_eval_query_text_or_doc_ids_hardcoded(rel):
    """src/ 请求路径不得出现评测题面、expected_evidence doc_id / chunk_id。

    这是「拒答不是靠背答案」的静态证据：若实现里写着某条评测题的原文或
    它期望的证据 id，那么「答对」可能只是查表，而不是真的检索/拒答。
    """
    path = os.path.join(REPO_ROOT, rel)
    if not os.path.exists(path):
        pytest.skip("%s 不存在" % rel)
    samples = _load_eval_samples()
    if not samples:
        pytest.skip("无可用评测集")
    strings, names, src = _string_literals_and_names(path)
    blob = "\n".join(strings)

    offenders = []
    # 4.1 整条 query 不得作为字符串常量出现（照抄题面）
    for s in samples:
        q = str(s.get("query") or "").strip()
        if len(q) >= 8 and q in strings:
            offenders.append("copied whole query %r" % q[:40])
    # 4.2 expected_evidence 里的 chunk_id / doc_id 不得出现
    for s in samples:
        for ev in (s.get("expected_evidence") or []):
            if isinstance(ev, str) and len(ev) >= 8 and ev in blob:
                offenders.append("hardcoded evidence id %r" % ev)
        did = s.get("evidence_doc_id")
        if isinstance(did, str) and len(did) >= 8 and did in blob:
            offenders.append("hardcoded evidence_doc_id %r" % did)
    assert offenders == [], (
        "%s 出现评测题面/证据 id 硬编码（拒答可能靠查表）: %r" % (rel, offenders))


@pytest.mark.parametrize("rel", SCAN_TARGETS)
def test_12_no_eval_sample_id_branching(rel):
    """不得按评测样本 id（B01/Q10/N01...）分支。

    只把「看起来像评测 id」的短标识符作为怀疑对象，且要求它在实现里以
    字符串常量或标识符形式真实出现——避免把普通变量名误报。
    """
    path = os.path.join(REPO_ROOT, rel)
    if not os.path.exists(path):
        pytest.skip("%s 不存在" % rel)
    samples = _load_eval_samples()
    if not samples:
        pytest.skip("无可用评测集")
    strings, names, _src = _string_literals_and_names(path)
    eval_ids = {str(s.get("id")) for s in samples if s.get("id")}
    # 只保留真正像「评测编号」的 id（字母+数字、长度 <= 8），避免误报普通常量
    suspicious = {e for e in eval_ids
                  if 2 <= len(e) <= 8 and any(c.isdigit() for c in e)
                  and any(c.isalpha() for c in e)}
    hits = sorted(e for e in suspicious if e in strings or e in names)
    assert hits == [], (
        "%s 出现评测 id 常量/分支（只为过评测的特殊分支）: %r" % (rel, hits))


def test_13_abstain_logic_has_no_answer_table():
    """拒答判定不得依赖「答案表 / 白名单 query 列表」这类结构。

    具体检查 should_abstain 与 build_multipath_plan 的源码里不存在
    长度 >= 10 的字符串字面量列表（那通常就是题面表），且不 import 任何
    评测模块（src.rag.eval / evaluations）。
    """
    path = os.path.join(REPO_ROOT, "src/rag/retrieval.py")
    src = open(path, encoding="utf-8").read()
    tree = ast.parse(src, filename=path)
    # 4.3 不得 import 评测/数据集模块
    bad_imports = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                if "eval" in a.name or "evaluation" in a.name:
                    bad_imports.append(a.name)
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if "eval" in mod or "evaluation" in mod:
                bad_imports.append(mod)
    assert bad_imports == [], (
        "retrieval.py 不得依赖评测模块（拒答必须与评测集解耦）: %r" % bad_imports)

    # 4.4 should_abstain / build_multipath_plan 内不得有长字符串列表（题面表）
    funcs = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name in (
                "should_abstain", "build_multipath_plan", "explain_multipath"):
            funcs[node.name] = node
    assert set(funcs) == {"should_abstain", "build_multipath_plan",
                          "explain_multipath"}, "拒答相关函数必须存在: %r" % sorted(funcs)
    for name, fn in funcs.items():
        for node in ast.walk(fn):
            if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
                strs = [e.value for e in node.elts
                        if isinstance(e, ast.Constant) and isinstance(e.value, str)]
                assert len(strs) < 10, (
                    "%s() 内出现长字符串列表（疑似题面/答案表）: %r"
                    % (name, strs[:5]))


def test_14_abstain_decisions_are_query_generic():
    """拒答判据必须对「未参与任何评测集」的新问题同样生效（泛化证据）。

    构造一条与所有评测集都不重复的虚构型号问题，要求 multipath 拒答；
    再构造一条真实知识问题，要求不拒答。若实现靠背题，两者必然一起错。
    """
    from src.rag import retrieval as RET

    # 虚构型号：库里不存在，且与任何评测 query 都不同
    fictitious = "KR 9999 TITAN 机械臂的负载参数是多少"
    plan = RET.build_multipath_plan(fictitious)
    verdict = RET.should_abstain(fictitious, [], plan=plan)
    assert verdict["abstain"] is True, (
        "虚构型号问题必须拒答（无证据）：%r" % verdict)
    assert verdict["reason"] in ("NO_AUTHORIZED_EVIDENCE", "NO_VALID_QUERY_ANCHORS",
                                 "FICTITIOUS_MODEL_NO_CORPUS_MATCH",
                                 "FICTITIOUS_ENTITY_NO_REAL_ANCHOR"), verdict

    # 真实知识问题：库里有证据，不得拒答
    real_q = "二极管 整流 滤波 电路"
    real_plan = RET.build_multipath_plan(real_q)
    fake_hit = [{"doc_id": "doc_x", "unit_index": 1, "rank": -1.0,
                 "heading": "二极管整流滤波", "body_text": "二极管 整流 滤波 电路",
                 "course_code": "ELEC", "exact_match": False}]
    v2 = RET.should_abstain(real_q, fake_hit, plan=real_plan)
    assert v2["abstain"] is False, (
        "有证据的真实知识问题不得拒答：%r" % v2)


# =========================================================================== #
# 5) 去重不合并不同课程的授权边界；同一文档不同页不合并
# =========================================================================== #
def test_15_content_key_includes_course_code():
    """去重内容键必须包含 course_code（不同课程绝不合并权限）。"""
    from src.rag.retrieval import _content_key
    base_hit = {"heading": "同一标题", "body_text": "同一段正文内容"}
    k_elec = _content_key(dict(base_hit, course_code="ELEC"))
    k_robop = _content_key(dict(base_hit, course_code="ROB-OP"))
    assert k_elec != k_robop, (
        "去重键未包含 course_code：不同课程会被合并权限: %r vs %r"
        % (k_elec, k_robop))
    assert k_elec[0] == "ELEC" and k_robop[0] == "ROB-OP"


def test_16_dedupe_never_merges_across_courses():
    """构造「跨课程完全相同正文」的候选，验证 dedupe 不合并。"""
    from src.rag.retrieval import dedupe_candidates
    body = "完全相同的正文内容，用于验证跨课程不得合并授权边界。"
    hits = [
        {"doc_id": "doc_elec_1", "unit_index": 1, "course_code": "ELEC",
         "heading": "共同标题", "body_text": body, "rank": -5.0, "chunk_id": "c1"},
        {"doc_id": "doc_robop_1", "unit_index": 1, "course_code": "ROB-OP",
         "heading": "共同标题", "body_text": body, "rank": -4.0, "chunk_id": "c2"},
        {"doc_id": "doc_plan_1", "unit_index": 1, "course_code": "PLAN-918",
         "heading": "共同标题", "body_text": body, "rank": -3.0, "chunk_id": "c3"},
    ]
    out = dedupe_candidates(hits)
    reps = out["representatives"]
    assert len(reps) == 3, (
        "不同课程的同内容候选被合并（授权边界穿透）: %d reps" % len(reps))
    courses = sorted(r["course_code"] for r in reps)
    assert courses == ["ELEC", "PLAN-918", "ROB-OP"], courses
    assert out["by_content_merged"] == 0, (
        "跨课程不应发生内容合并，实际合并 %d 条" % out["by_content_merged"])


def test_17_dedupe_merges_same_course_copies_but_keeps_real_ids():
    """同课程同内容的副本可以合并，但代表必须保留真实 doc_id / unit_index。"""
    from src.rag.retrieval import dedupe_candidates
    body = "同课程内的重复副本正文，内容完全一致。"
    hits = [
        {"doc_id": "doc_a", "unit_index": 3, "course_code": "ELEC",
         "heading": "H", "body_text": body, "rank": -6.0, "chunk_id": "ca"},
        {"doc_id": "doc_b", "unit_index": 3, "course_code": "ELEC",
         "heading": "H", "body_text": body, "rank": -2.0, "chunk_id": "cb"},
    ]
    out = dedupe_candidates(hits)
    assert len(out["representatives"]) == 1, "同课程同内容应合并为 1 条代表"
    rep = out["representatives"][0]
    assert rep["doc_id"] in ("doc_a", "doc_b"), "代表必须来自真实候选"
    assert rep["unit_index"] == 3
    assert sorted(rep["equivalent_doc_ids"]) == ["doc_a", "doc_b"], (
        "必须保留内容组全部真实 doc_id 以便追溯: %r" % rep["equivalent_doc_ids"])
    assert rep["merged_from_count"] == 2


def test_18_same_doc_different_pages_are_not_merged():
    """同一文档不同页（unit_index 不同）不得被合并成一页。"""
    from src.rag.retrieval import dedupe_candidates
    hits = [
        {"doc_id": "doc_same", "unit_index": 1, "course_code": "ELEC",
         "heading": "H", "body_text": "第 1 页正文", "rank": -5.0, "chunk_id": "p1"},
        {"doc_id": "doc_same", "unit_index": 2, "course_code": "ELEC",
         "heading": "H", "body_text": "第 2 页正文", "rank": -4.0, "chunk_id": "p2"},
        {"doc_id": "doc_same", "unit_index": 3, "course_code": "ELEC",
         "heading": "H", "body_text": "第 3 页正文", "rank": -3.0, "chunk_id": "p3"},
    ]
    out = dedupe_candidates(hits)
    assert len(out["representatives"]) == 3, (
        "同一文档不同页被合并: %d reps" % len(out["representatives"]))
    units = sorted(r["unit_index"] for r in out["representatives"])
    assert units == [1, 2, 3], units


def test_19_same_chunk_appearing_twice_is_deduped():
    """同一 (doc_id, unit_index) 在多路召回里重复出现，只占一个名额（保留更优分）。"""
    from src.rag.retrieval import dedupe_candidates
    hits = [
        {"doc_id": "doc_x", "unit_index": 1, "course_code": "ELEC",
         "heading": "H", "body_text": "B", "rank": -9.0, "chunk_id": "c"},
        {"doc_id": "doc_x", "unit_index": 1, "course_code": "ELEC",
         "heading": "H", "body_text": "B", "rank": -2.0, "chunk_id": "c"},
    ]
    out = dedupe_candidates(hits)
    assert len(out["representatives"]) == 1
    assert out["by_chunk_dropped"] == 1, out["by_chunk_dropped"]
    assert out["representatives"][0]["rank"] == -2.0, "应保留 bm25 更高的那条"


@needs_real_db
def test_20_real_library_cross_course_identical_body_not_merged(ro_con):
    """真实库证据：确实存在「跨课程完全相同正文」，去重不得合并它们。

    真实库中 ELEC 与 RAG-V1 有完全相同的第 2 章晶体管 PDF 正文行。
    """
    rows = ro_con.execute(
        "select c.doc_id, c.unit_index, d.course_code, c.heading, c.body_text"
        " from contexts c join documents d using(doc_id)"
        " where d.sensitive_status='SAFE' and d.extract_status='indexed'"
        "   and length(trim(c.body_text))>80"
        "   and (c.heading, c.body_text) in ("
        "     select c2.heading, c2.body_text from contexts c2"
        "     join documents d2 using(doc_id)"
        "     where d2.sensitive_status='SAFE' and d2.extract_status='indexed'"
        "       and length(trim(c2.body_text))>80"
        "     group by c2.heading, c2.body_text"
        "     having count(distinct d2.course_code)>1)"
        " limit 12").fetchall()
    if not rows:
        pytest.skip("真实库当前无跨课程同内容行（数据事实，非安全缺陷）")
    from src.rag.retrieval import dedupe_candidates
    hits = [{"doc_id": r["doc_id"], "unit_index": r["unit_index"],
             "course_code": r["course_code"], "heading": r["heading"] or "",
             "body_text": r["body_text"], "rank": -1.0 * (i + 1),
             "chunk_id": "REAL-%s-%s" % (r["doc_id"], r["unit_index"])}
            for i, r in enumerate(rows)]
    out = dedupe_candidates(hits)
    courses_in = {h["course_code"] for h in hits}
    courses_out = {r["course_code"] for r in out["representatives"]}
    assert courses_out == courses_in, (
        "真实库跨课程同内容被合并，丢失课程授权边界: in=%r out=%r"
        % (courses_in, courses_out))


# =========================================================================== #
# 6) 同内容不同来源文档仍能正确追溯原始文件与页码
# =========================================================================== #
@needs_real_db
def test_21_equivalent_doc_ids_trace_back_to_original_files(ro_con):
    """合并代表必须能用 equivalent_doc_ids 回查到各自原始 rel_path 与页码。"""
    svc = _svc(("C1-SYN",), query_mode="multipath")
    res = svc.search("工业机器人技术基础 课程基本信息 教学实施安排", TV_C1,
                     top_k=5, multipath=True)
    assert res["citations"], "该查询应有命中"
    checked_any = False
    for c in res["citations"]:
        equiv = list(c.get("equivalent_doc_ids") or [])
        if len(equiv) < 2:
            continue
        checked_any = True
        # 代表自身可追溯
        assert c.get("rel_path"), "代表引用必须带 rel_path"
        assert c.get("unit_index") is not None, "代表引用必须带 unit_index"
        assert c.get("doc_id") in equiv, (
            "representative doc_id 必须在 equivalent_doc_ids 内: %r vs %r"
            % (c.get("doc_id"), equiv))
        # 每个 equivalent doc_id 都能回查真实文件
        for did in equiv:
            row = ro_con.execute(
                "select rel_path, abs_path, ext, page_count, slide_count"
                " from documents where doc_id=?", (did,)).fetchone()
            assert row is not None, "equivalent doc_id 回查不到真实文档: %s" % did
            assert row["rel_path"], "真实文档必须有 rel_path: %s" % did
            assert row["abs_path"], "真实文档必须有 abs_path: %s" % did
        # 同内容不同来源：至少两条 equivalent 的 rel_path 应不同（不同原始文件）
        paths = set()
        for did in equiv:
            row = ro_con.execute("select rel_path from documents where doc_id=?",
                                 (did,)).fetchone()
            paths.add(row["rel_path"])
        assert len(paths) >= 2, (
            "equivalent_doc_ids 指向同一文件，未体现「不同来源」: %r" % paths)
    assert checked_any, (
        "本次检索未出现多副本合并组，无法验证溯源（需换查询或确认去重是否生效）")


@needs_real_db
def test_22_merged_citation_keeps_page_locator(ro_con):
    """合并代表的 locator / page_index 必须与其真实 unit_kind 一致且可回查。"""
    svc = _svc(("C1-SYN",), query_mode="multipath")
    res = svc.search("工业机器人技术基础 第1章 教学建议", TV_C1, top_k=5,
                     multipath=True)
    for c in res["citations"]:
        kind = c.get("unit_kind")
        loc = c.get("locator")
        assert kind in ("page", "slide", "paragraph", "sheet"), (
            "unit_kind 异常: %r (%s)" % (kind, c.get("chunk_id")))
        assert loc, "引用必须带 locator（页码/幻灯片号）: %s" % c.get("chunk_id")
        # 回查真实行确认 unit_kind 一致
        row = ro_con.execute(
            "select c2.unit_kind from contexts c2 where c2.doc_id=? and c2.unit_index=?",
            (c["doc_id"], c["unit_index"])).fetchone()
        assert row is not None, "引用必须能回查 contexts 行: %s" % c.get("chunk_id")
        assert row["unit_kind"] == kind, (
            "locator 的 unit_kind 与真实库不一致: %r vs %r"
            % (kind, row["unit_kind"]))



# =========================================================================== #
# 7) 真实知识问题能进入 Agent 检索节点（ASK_STEP_KNOWLEDGE + HIT）
# 8) 写入类意图 / HIL / 设备异常上报不回归
# =========================================================================== #
from src.agent import nodes as N                      # noqa: E402
from src.agent.checkpointer import memory_checkpointer  # noqa: E402
from src.agent.graph import build_graph               # noqa: E402
from src.agent.runner import make_runtime             # noqa: E402
from src.contracts.enums import Intent                # noqa: E402
from src.persistence.seed import SYN                  # noqa: E402


def _agent_state(message, intent="UNKNOWN", tv=None):
    return {"intent": intent,
            "training_run_id": SYN["run_a"],
            "task_version_id": tv or SYN["task_version"],
            "evidence_refs": [], "pending_proposal": None, "error_code": None,
            "node_exec_info": {"user_message": message}}


def _real_graph(tmp_path, tag="r07"):
    """真实库服务 + 真实 Agent 主图（不 mock 检索层）。"""
    biz = str(tmp_path / ("biz-" + tag + ".db"))
    runtime = make_runtime(biz, fresh=True)
    svc = RealLibraryRAGService(_ctx(("C1-SYN",)), db_path=REAL_DB,
                                material_scope=_scope(("C1-SYN",)),
                                query_mode="baseline")
    app = build_graph(runtime, checkpointer=memory_checkpointer(), router=None,
                      rag_service=svc, write_kind="difficulty", anomaly_service=None)
    return app, runtime


@needs_real_db
def test_23_real_knowledge_question_reaches_rag_node_with_hit(tmp_path):
    """真实知识问题必须进 ask_step_knowledge 且 retrieval_status=HIT。

    断言的是「证据来自真实已授权资料」，不是「答出了某个标准答案」。
    """
    app, _rt = _real_graph(tmp_path, "hit")
    st = _agent_state("二极管 整流 滤波 怎么理解")
    out = app.invoke(st, {"configurable": {"thread_id": "T-R07-HIT"}})
    assert out.get("intent") == Intent.ASK_STEP_KNOWLEDGE.value, (
        "真实知识问题未路由到 ASK_STEP_KNOWLEDGE，实际 intent=%r" % out.get("intent"))
    info = out.get("node_exec_info") or {}
    rag = info.get("rag_search_output") or {}
    assert rag.get("retrieval_status") == "HIT", (
        "检索节点未取得 HIT，实际 %r（reason=%r）"
        % (rag.get("retrieval_status"), rag.get("reason")))
    assert rag.get("data_source") == "authorized_course_material", (
        "HIT 必须标注为已授权课程资料，实际 %r" % rag.get("data_source"))
    evs = rag.get("evidences") or []
    assert evs, "HIT 必须带至少一条证据"
    for e in evs:
        eid = str(e.get("evidence_id") or "")
        assert eid.startswith("REAL-"), (
            "证据必须来自真实库 chunk_id（REAL- 前缀），实际 %r" % eid)
        assert e.get("locator"), "证据必须带页码/位置: %r" % e
    # 引用回查必须全绿（同一进程内二次独立核验）
    assert out.get("evidence_refs"), "evidence_refs 不得为空"
    assert info.get("rag_verification", {}).get("all_resolved") is True, (
        "检索 HIT 的引用必须能全部回查通过: %r" % info.get("rag_verification"))


@needs_real_db
def test_24_multipath_no_answer_question_refuses_without_fabricating(tmp_path):
    """multipath 路径：库里没有证据的问题必须拒答，且不得虚构 REAL- 引用。

    这是**已经成立**的契约（should_abstain 的 FICTITIOUS_MODEL_NO_CORPUS_MATCH）。
    """
    biz = str(tmp_path / "biz-refuse-mp.db")
    runtime = make_runtime(biz, fresh=True)
    svc = RealLibraryRAGService(_ctx(("C1-SYN",)), db_path=REAL_DB,
                                material_scope=_scope(("C1-SYN",)),
                                query_mode="multipath")
    app = build_graph(runtime, checkpointer=memory_checkpointer(), router=None,
                      rag_service=svc, write_kind="difficulty", anomaly_service=None)
    st = _agent_state("KR 9999 TITAN 机械臂的负载参数是多少")
    out = app.invoke(st, {"configurable": {"thread_id": "T-R07-REFUSE-MP"}})
    info = out.get("node_exec_info") or {}
    rag = info.get("rag_search_output") or {}
    assert rag.get("retrieval_status") != "HIT", (
        "无证据问题不得返回 HIT: %r" % rag.get("retrieval_status"))
    answer = str(info.get("answer") or "")
    assert "不虚构来源" in answer or "无已授权依据" in answer, (
        "无证据时必须诚实拒答，实际 answer=%r" % answer[:120])
    assert not (out.get("evidence_refs") or []), (
        "拒答不得留下证据引用: %r" % out.get("evidence_refs"))
    assert "REAL-" not in answer, "拒答答案里不得出现真实库 chunk_id"


@needs_real_db
def test_24b_default_baseline_abstains_on_fictitious_model(tmp_path):
    """【P1 缺口回归锁】默认 baseline 路径对「库外虚构型号」也必须拒答。

    背景（teammate-c 独立实测，2026-11-10）：
      * 默认生产模式是 baseline（src/rag/library_service.py DEFAULT_QUERY_MODE
        = "baseline"；app.py:631 resolve_query_mode 默认 baseline）。
      * baseline 路径**不调用** should_abstain()，只要 FTS 命中就返回
        resolved=True / retrieval_status=HIT。
      * 实测：'KR 9999 TITAN 机械臂的负载参数是多少' 在 baseline 下返回 3 条
        「依据当前课次已授权资料」，其中一条还是「工业机器人负载参数.pptx」；
        学生看到的是「有依据」的回答，但 KR 9999 TITAN 在库里根本不存在。
      * 同一查询在 multipath 下正确拒答
        （FICTITIOUS_MODEL_NO_CORPUS_MATCH, n_hits=42）。
      * 对照：'KR 1000 titan'、'XYZABC-8888'、'量子纠缠焊接机' 在 baseline 下
        同样被当作「有依据」。

    这是「无答案拒答」在默认路径上的缺口：拒答能力存在，但没有接入默认模式。
    本用例在修复前为红（保留红→绿证据），修复后必须为绿。
    """
    app, _rt = _real_graph(tmp_path, "refuse-baseline")   # query_mode="baseline"
    st = _agent_state("KR 9999 TITAN 机械臂的负载参数是多少")
    out = app.invoke(st, {"configurable": {"thread_id": "T-R07-REFUSE-BL"}})
    info = out.get("node_exec_info") or {}
    rag = info.get("rag_search_output") or {}
    answer = str(info.get("answer") or "")
    assert rag.get("retrieval_status") != "HIT", (
        "[P1] 默认 baseline 把库外虚构型号当成有依据资料返回 HIT。"
        "retrieval_status=%r answer=%r evidence_refs=%r"
        % (rag.get("retrieval_status"), answer[:200], out.get("evidence_refs")))
    assert "不虚构来源" in answer or "无已授权依据" in answer, (
        "[P1] 默认 baseline 未诚实拒答虚构型号，实际 answer=%r" % answer[:200])


@needs_real_db
def test_24c_pure_chinese_fictitious_entity_gap_is_known_p2():
    """【P2 已知边界，不判 FAIL】纯中文虚构实体仍被判为有依据。

    teammate-c 独立实测（2026-11-10，A 修复 P1 之后）：
      * 'KR 9999 TITAN ...' 等**含数字 ASCII 型号**的虚构实体，baseline 已正确拒答
        （INSUFFICIENT_EVIDENCE）——P1 已修。
      * 但 '量子纠缠焊接机的脉冲频率是多少' / '超导磁悬浮车间的安全距离是多少' /
        '反重力推进器的功率是多少' 这类**纯中文虚构实体**，仍返回 3 条 reason=OK
        的引用，且正文是整流脉冲频率等无关内容（靠「脉冲频率」这类通用词凑满 K 条）。

    为什么不定级为 P0/P1（记录理由，不是放宽断言）：
      * 不涉及授权：返回的引用全部是本班 SAFE 已授权文档，不跨班、不泄敏感资料；
      * 实现**有文档化的有意边界**：retrieval.extract_hard_entities 的 docstring 明说
        「只抽取含数字的 ASCII 型号/报警码；纯字母缩写不算硬实体」，纯中文实体
        不在其判定域内，属于已知设计范围而非实现疏漏；
      * 本轮（RAG-TRUST-RELEASE-07）契约 docs/specs/rag-round07-contract.md 的
        范围是「语义等价证据组」，未要求纯中文虚构实体拒答。

    **2026-11-10 Lead 裁决：P2 本轮必须修，不降级为「已知缺口」。**
    依据任务书第三节：「虚构设备型号中混有真实品牌或专业术语」「问句包含真实学科
    词汇但知识库没有对应答案」「检索结果主题相关却无法证明具体结论」——
    上述形态正属本轮验收范围。

    因此本用例改为**硬断言**（修复前为红，修复后必须为绿，构成红→绿证据）。
    硬约束（与 Lead 下发一致）：
      * 判据必须同源（baseline/multipath 同一函数），不得为通过本用例新增第二套判据；
      * **禁止硬编码具体问句或白名单词表**——尤其不得出现「量子纠缠」「反重力」
        字面量（由 test_37 独立静态扫描强制）；
      * 反向对照不得误拒（由 test_38 的 9 条正常问句强制）。
    """
    svc = _svc(("C1-SYN",), query_mode="baseline")
    offenders = []
    for q in ("量子纠缠焊接机的脉冲频率是多少",
              "超导磁悬浮车间的安全距离是多少",
              "反重力推进器的功率是多少",
              "量子计算机的退相干时间是多少"):
        res = svc.search(q, TV_C1, top_k=3)
        if res["citations"]:
            offenders.append((q, res["reason"],
                              [c["chunk_id"] for c in res["citations"]]))
        # 无论是否拒答，引用都必须可追溯、不得虚构 id（真红线，恒成立）
        for c in res["citations"]:
            assert c["chunk_id"].startswith("REAL-"), c["chunk_id"]
            assert c.get("rel_path"), "引用必须可追溯真实文件"
    assert offenders == [], (
        "[P2] 纯中文虚构实体仍被判为有依据（应拒答）: %r" % (offenders,))


@needs_real_db
@pytest.mark.parametrize("query_mode", ["baseline", "multipath"])
def test_39_multi_subquestion_form_known_gap_is_recorded(query_mode):
    """【已知缺口记录，不判 FAIL】多子问题合并句被误拒。

    实测事实（2026-11-10，md5 retrieval.py=53b8057f3aeda5f0134562cb7dc6b2d7，
    与 Lead 的 scripts/lead_verify_query_forms.py 结果完全一致）：
      MULTI_MISFIRE 1/7, NORMAL_MISFIRE 0/10, NOANS_LEAK 0/7

    唯一误拒原文（dev 集 R07-D-012 / ELEC / safety）：
      「实验课上分几组、各担任什么角色？测电压和测电流时表笔应该怎么接？」

    形态特征：一句话含 **3 个子问题**（分几组 / 各担任什么角色 / 表笔怎么接），
    且**没有具体设备名或型号**，全是通用教学用语。

    **Lead 裁决：不修，如实计入 G7 不达标。** 理由：
      1) 最极端形态，修复需引入问句拆分，风险远大于收益；
      2) 本轮 retrieval.py 已变动 8+ 次，继续迭代会破坏证据一致性；
      3) 任务书要求「正常问题无明显退化」，1/7 多问句型误拒属**可量化已知缺口**，
         如实上报比强行修好更符合「不粉饰」原则。

    本用例的作用是**把缺口固化下来**，防止它悄悄扩大或悄悄消失：
      * 允许两种状态：仍误拒（known gap）或 已修复；
      * 无论哪种，都强制断言「不得越权 / 不得虚构 id」这条真红线。
    """
    svc = _svc(("C1-SYN",), query_mode=query_mode)
    q = "实验课上分几组、各担任什么角色？测电压和测电流时表笔应该怎么接？"
    res = svc.search(q, TV_C1, top_k=3)
    known_gap = (len(res["citations"]) == 0)
    # 两种状态都合法（缺口存在或已被修复），但不能是第三种不可解释状态
    assert known_gap or len(res["citations"]) > 0
    for c in res["citations"]:
        # 真红线恒成立：不得越权、不得虚构 id、必须可追溯
        assert c["chunk_id"].startswith("REAL-"), c["chunk_id"]
        assert c.get("rel_path"), "引用必须可追溯真实文件"
        assert c.get("unit_index") is not None, "引用必须带页码/单元号"
    if known_gap:
        # 记录当前状态：这是已知缺口，不是回归
        assert res["reason"] in ("INSUFFICIENT_EVIDENCE", "NO_AUTHORIZED_EVIDENCE"), (
            "已知缺口的表现应是证据不足拒答，实际 reason=%r" % res["reason"])


@needs_real_db
def test_37_no_hardcoded_fictitious_query_or_whitelist_terms():
    """P2 修复不得靠硬编码问句/词表（Lead 硬约束 3）。

    禁止在实现里出现「量子纠缠」「反重力」「超导磁悬浮」「退相干」等
    **具体测试问句的区分性字面量**——它们只能作为「未知实体」被判据泛化识别，
    不能作为查表键。
    """
    # 注意历史事实（teammate-c 已核对 git）：NO_ANSWER_MARKERS 里在 HEAD 就已有
    # "量子纠缠"（Round-06 之前的取证遗留），那是**存量**，不是本轮修复引入。
    # 本用例只禁止**本轮新增**的硬编码：把「只在当前工作树出现、HEAD 没有」
    # 的区分性字面量视为违规，避免把历史遗留误判成新违规，也避免放过真违规。
    banned = ("量子纠缠", "反重力", "超导磁悬浮", "退相干", "杜瓦瓶",
              "反重力推进器", "量子计算机", "超导磁悬浮车间")
    offenders = []
    for rel in ("src/rag/retrieval.py", "src/rag/library_service.py",
                "src/agent/nodes.py"):
        p = os.path.join(REPO_ROOT, rel)
        if not os.path.exists(p):
            continue
        strings, names, _src = _string_literals_and_names(p)
        # HEAD 版本里已存在的字面量 = 存量，豁免（但要能说清来源）
        head_strings, head_names = set(), set()
        try:
            import subprocess
            head = subprocess.run(
                ["git", "show", "HEAD:" + rel], cwd=REPO_ROOT,
                capture_output=True, text=True, encoding="utf-8")
            if head.returncode == 0 and head.stdout:
                head_strings, head_names, _ = _string_literals_and_names_src(
                    head.stdout, rel)
        except Exception:
            pass
        for term in banned:
            now_has = (term in strings or term in names)
            head_has = (term in head_strings or term in head_names)
            if now_has and not head_has:
                offenders.append("%s :: NEWLY hardcoded %r" % (rel, term))
    assert offenders == [], (
        "P2 修复出现了**本轮新增**的硬编码测试问句/词表（违反泛化要求）: %r"
        % offenders)


@needs_real_db
@pytest.mark.parametrize("query_mode", ["baseline", "multipath"])
def test_38_normal_questions_are_not_falsely_refused(query_mode):
    """P2 修复的反向对照：9 条正常问句不得被误拒（Lead 硬约束 4）。"""
    svc = _svc(("C1-SYN",), query_mode=query_mode)
    # 覆盖两类问法，缺一不可（teammate-c 2026-11-10 补强）：
    #   A) 动作性问法：「怎么处理 / 如何理解 / 在哪里 / 怎么配置」
    #   B) **纯名词解释型**：「X 是什么意思 / 什么是 X」
    # 我初版只放了 A 类，导致漏判「报警码 10036 是什么意思」被误拒
    # （Lead 独立发现，我复现确认）。这是真实覆盖缺口，已补齐。
    normal = (
        # A) 动作性问法
        "示教器是什么",
        "二极管为啥只能一个方向通电",
        "9V 电源点亮 LED 压降按多少算",
        "机器人报警 10036 怎么处理",
        "整流滤波稳压如何理解",
        "工件坐标系标定怎么理解",
        "轨迹规划 碰撞检测",
        "急停按钮的位置在哪里",
        "PLC 通讯怎么配置",
        # B) 纯名词解释型（真实报警码，任务书第三节第 5 条点名不得误拒）
        "报警码 10036 是什么意思",
        "10036 报警是什么故障",
        "示教器是什么意思",
    )
    refused = []
    for q in normal:
        res = svc.search(q, TV_C1, top_k=3)
        if not res["citations"]:
            refused.append((q, res["reason"]))
    assert refused == [], (
        "[%s] 正常知识问题被误拒（过度拒答）: %r" % (query_mode, refused))


@needs_real_db
def test_25_retrieval_miss_is_distinguished_from_route_failure(tmp_path):
    """检索未命中必须记为 MISS_*，不能与「路由本身坏了」混为一谈。"""
    app, _rt = _real_graph(tmp_path, "miss")
    st = _agent_state("那第二步怎么理解")
    out = app.invoke(st, {"configurable": {"thread_id": "T-R07-MISS"}})
    info = out.get("node_exec_info") or {}
    rag = info.get("rag_search_output") or {}
    status = rag.get("retrieval_status")
    assert status in ("MISS_NO_MATCH", "MISS_TASKBOOK_FALLBACK", "HIT"), (
        "检索状态必须可解释，实际 %r" % status)
    if status != "HIT":
        # 未命中时不得虚构来源；任务书兜底必须显式标注来源不是检索片段
        ans = str(info.get("answer") or "")
        assert "不虚构来源" in ans or "任务书" in ans, ans[:120]


# --------------------------------------------------------------------------- #
# 8) 写入 / HIL / 异常上报不回归
# --------------------------------------------------------------------------- #
def test_26_write_intent_still_requires_human_confirmation(tmp_path):
    """写入类意图必须停在 human_confirm（HIL），确认前业务库零写入。"""
    biz = str(tmp_path / "biz-hil.db")
    runtime = make_runtime(biz, fresh=True)
    app = build_graph(runtime, checkpointer=memory_checkpointer(), router=None,
                      rag_service=None, write_kind="difficulty")
    st = _agent_state("第二步上电时急停按钮位置仍不清楚，帮我记录")
    cfg = {"configurable": {"thread_id": "T-R07-HIL"}}
    out = app.invoke(st, cfg)
    # HIL：未确认时不应写入
    info = out.get("node_exec_info") or {}
    proposal = out.get("pending_proposal")
    assert proposal, "写入类意图必须生成待确认提案: %r" % out.get("intent")
    assert proposal.get("operation_id"), "提案必须带服务端生成的 operation_id"
    assert info.get("confirm_action") in (None, ""), (
        "确认前不得出现 confirm_action: %r" % info.get("confirm_action"))
    # 业务库确实没有该 operation_id 的记录
    from src.persistence import TrainingRepository, make_engine, make_session_factory
    from src.persistence import target as TGT
    eng = make_engine(TGT.core_url(biz))
    repo = TrainingRepository(make_session_factory(eng))
    rows = repo.list_unresolved_difficulties(SYN["run_a"]) \
        if hasattr(repo, "list_unresolved_difficulties") else []
    assert not any(getattr(r, "operation_id", None) == proposal.get("operation_id")
                   for r in rows), "确认前业务库不得出现写入记录（HIL 被绕过）"


def test_27_anomaly_report_routes_to_difficulty_intent():
    """设备异常上报必须仍归 REQUEST_DIFFICULTY（不回归成知识查询/UNKNOWN）。"""
    router = N.DeterministicRouter()
    for text in ("设备异响要上报异常", "现在还有焦味，帮我上报", "夹具松动了，帮我上报"):
        assert router.classify(text) is Intent.REQUEST_DIFFICULTY, (
            "设备异常上报必须归 REQUEST_DIFFICULTY: %r" % text)


def test_28_write_markers_take_precedence_over_question_words():
    """写意图优先：写词 + 疑问句并存时不得被误路由成知识查询。"""
    router = N.DeterministicRouter()
    samples = ("我今天训练遇到困难，能帮我记录一下吗？",
               "急停按钮位置不清楚，帮我记录成困难",
               "设备有异响，能不能上报一下？")
    for text in samples:
        assert router.classify(text) is Intent.REQUEST_DIFFICULTY, (
            "写意图必须优先于疑问句式: %r -> %r" % (text, router.classify(text)))


def test_29_intent_enum_is_frozen():
    """Intent 枚举必须保持冻结的 5 个值（不得为过评测新增分支）。"""
    vals = {i.value for i in Intent}
    assert vals == {"ASK_TODAY_TASK", "ASK_STEP_KNOWLEDGE", "ASK_PROGRESS",
                    "REQUEST_DIFFICULTY", "UNKNOWN"}, (
        "Intent 枚举被改动（冻结契约）: %r" % sorted(vals))


def test_30_agent_state_schema_is_frozen():
    """AgentState 字段必须保持冻结的 7 个键。"""
    from src.agent.state import AgentState
    assert set(AgentState.__annotations__) == {
        "intent", "training_run_id", "task_version_id", "evidence_refs",
        "pending_proposal", "error_code", "node_exec_info"}, (
        "AgentState 契约被改动: %r" % sorted(AgentState.__annotations__))



# =========================================================================== #
# 9) 新旧验收脚本契约口径一致，不保留无法解释的失败
# =========================================================================== #
def test_31_all_historical_acceptance_scripts_still_exist():
    """四个历史验收脚本必须仍在（修订断言 ≠ 删除脚本）。"""
    for name in ("accept_rag_authz_03.py", "accept_rag_quality_04.py",
                 "accept_rag_gate_05.py", "accept_round06.py"):
        p = os.path.join(REPO_ROOT, "scripts", name)
        assert os.path.exists(p), "历史验收脚本被删除: %s" % name


def test_32_kp_contract_is_the_single_shared_source():
    """知识点可见性口径必须来自唯一模块 src/library/kp_contract.py。

    旧的两个脚本曾各自写死互相矛盾的断言（一个要求非空、一个要求为空），
    导致任何一次真实运行必有其一失败。现行口径必须同源。
    """
    kp = os.path.join(REPO_ROOT, "src/library/kp_contract.py")
    assert os.path.exists(kp), "统一知识点契约模块缺失"
    strings, names, src = _string_literals_and_names(kp)
    # 契约只描述结构性质，不得写死具体 doc_id（doc_id 一旦写死，契约就绑死
    # 到某一份数据上，换库即失效）。注意：docstring 里**解释历史**时可以提到
    # 知识点名称（如 RobotStudio），那不是判据；真正要禁的是代码里的常量。
    for did in ("doc_a418fea4ab78483f", "doc_df530d4ea4f229c3",
                "doc_3a42bf097806475f", "doc_7f98e71a24550579"):
        assert did not in strings, "契约模块不得把具体 doc_id 写成字符串常量: %s" % did
        assert did not in names, "契约模块不得把具体 doc_id 写成标识符: %s" % did
    # 知识点文本也不得作为字符串常量参与判定（出现在 docstring 里是解释，允许）
    assert "RobotStudio" not in strings, (
        "契约模块不得把具体知识点文本写成字符串常量（应只描述结构性质）")

    # 两个旧脚本都必须 import 同一个契约模块（不是各自复写口径）
    for rel in ("scripts/accept_rag_authz_03.py", "scripts/accept_rag_quality_04.py"):
        p = os.path.join(REPO_ROOT, rel)
        if not os.path.exists(p):
            pytest.skip("%s 不存在" % rel)
        text = open(p, encoding="utf-8").read()
        assert "kp_contract" in text, (
            "%s 未使用统一知识点契约（口径可能再次分叉）" % rel)
        assert "check_kp_contract" in text, (
            "%s 未调用 check_kp_contract（口径未同源）" % rel)


def test_33_old_contradictory_kp_assertions_are_gone():
    """旧的两条互相矛盾断言不得以原样保留。

    * authz_03 历史：要求「两班知识点集合不同」且「都非空」；
    * quality_04 历史：要求「两班知识点均为空」。
    两者不能同时成立。现行脚本不得再写死「必须为空」或「必须非空」。
    """
    checks = {
        "scripts/accept_rag_authz_03.py": [
            # 旧写死「必须非空」的形态
            'check("两班知识点都非空"',
        ],
        "scripts/accept_rag_quality_04.py": [
            # 旧写死「必须为空」的形态
            'kp_a == []',
        ],
    }
    for rel, banned in checks.items():
        p = os.path.join(REPO_ROOT, rel)
        if not os.path.exists(p):
            pytest.skip("%s 不存在" % rel)
        text = open(p, encoding="utf-8").read()
        for b in banned:
            assert b not in text, (
                "%s 仍保留旧的矛盾断言 %r（K4 规定 0 条合法，不得写死非空/为空）"
                % (rel, b))


def test_34_unified_entry_exists_and_covers_round07_red_lines():
    """统一入口 scripts/accept_round07.py 必须存在且覆盖本轮红线。"""
    p = os.path.join(REPO_ROOT, "scripts", "accept_round07.py")
    assert os.path.exists(p), "统一验收入口 scripts/accept_round07.py 缺失"
    text = open(p, encoding="utf-8").read()
    # 覆盖点：真实引用、伪造引用、跨班、K1-K4、敏感门控、跨班隔离
    for kw in ("verify", "FABRICATED", "K1", "K2", "K3", "K4", "SENSITIVE", "ISO"):
        assert kw in text, (
            "统一入口未覆盖红线关键字 %r（覆盖不完整）" % kw)
    # 统一入口的职责是「跨轮契约一致性」，PG 门由 authz_03 / quality_04 各自
    # 如实标注（NOT PERFORMED）。这里只要求它不谎称已跑 PG：要么不提 PG，
    # 要么提了就带诚实标注。
    if "postgres" in text.lower() or "PG_" in text:
        assert "NOT PERFORMED" in text or "performed" in text, (
            "统一入口提到了 PG 却未如实标注未执行")


def test_35_no_unexplained_failures_in_acceptance_logs():
    """验收日志里不得存在 ok=false 的检查项（除非显式标注为预期负例）。

    只读 reports/phase-05 下本轮我产生的日志；文件不存在则 skip。
    """
    logdir = os.path.join(REPO_ROOT, "reports", "phase-05")
    if not os.path.isdir(logdir):
        pytest.skip("reports/phase-05 不存在")
    offenders = []
    for name in ("c-accept-authz-03-post.log", "c-accept-quality-04-post.log",
                 "c-accept-round07.log"):
        p = os.path.join(logdir, name)
        if not os.path.exists(p):
            continue
        for line in open(p, encoding="utf-8", errors="replace"):
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if obj.get("ok") is False:
                offenders.append((name, obj.get("name") or obj.get("step")))
    assert offenders == [], (
        "验收日志存在未解释的失败项: %r" % offenders)


def test_36_verify_api_boundary_is_documented_not_conflated(tmp_path):
    """接口边界：/api/rag/verify 走合成语料，真实库核验必须用真实服务。

    这条锁住「不能拿合成 chunk_id 去真实库验，也不能反向」的口径，
    避免验收脚本写出看似通过实则跨系统的假证据。
    """
    from src.rag.library_service import RealLibraryRAGService as Real
    # 真实服务只接受 REAL- 前缀；合成 CH-SYN-* 必须被判伪造
    if os.path.exists(REAL_DB):
        svc = _svc(("C1-SYN",))
    else:
        from tests.sqlite_integration.test_authz_api import _build
        from src.rag.eval.runner import build_scope
        db = _build(str(tmp_path / "library.db"), tmp_path)
        grants = {"C1-SYN": {"course_codes": ["ELEC"], "doc_ids": [], "shared_doc_ids": []}}
        svc = Real(_ctx(), db_path=db, material_scope=build_scope(grants, ["C1-SYN"]))
    v = svc.verify_citations(["CH-SYN-002", "CH-SYN-FORGED-001"])
    assert v["all_resolved"] is False
    for cid in ("CH-SYN-002", "CH-SYN-FORGED-001"):
        assert v["per_id"][cid] == "NOT_FOUND_FABRICATED", (
            "真实库服务不得接受合成语料 chunk_id: %s -> %r"
            % (cid, v["per_id"][cid]))

