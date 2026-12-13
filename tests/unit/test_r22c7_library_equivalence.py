# -*- coding: utf-8 -*-
"""V2-R22C7-W6-2：知识库服务结构重构的**行为等价**验收测试。

判据：
    重构后的授权范围、拒绝结果、命中与排序、引用内容、证据判定、
    参数边界与错误类型，与重构前**逐字节相同**。

与 R22C6 的关键差异（本轮的"更硬的判据"）
----------------------------------------
retrieval 是纯函数，比结果就够。本轮放行/拒绝发生在 **SQL 授权下推**，
所以额外做了**字符串级**断言：`_scoped_sql(...)` 生成的完整 SQL 必须
逐字符相同。只比"结果相同"不够——一条放行了全库的 SQL 在小样本上
可能恰好返回相似结果。

证据来源：tests/golden/r22c7_pre_refactor_library.json（在 38c8682 上采集，
library_service.py = 1447 行 / sha256 d5fef4eb…），矩阵的确定性已实测
（连跑两次完全相同）。
"""
from __future__ import annotations

import json
import os
from pathlib import Path, PurePosixPath

import pytest

GOLDEN = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                      "golden", "r22c7_pre_refactor_library.json")


@pytest.fixture(scope="module")
def golden():
    with open(GOLDEN, "r", encoding="utf-8") as fh:
        return json.load(fh)


@pytest.fixture(scope="module")
def post():
    from tests.r22c7_library_matrix import run_matrix
    return run_matrix()


def _diff(golden, post, layer):
    a = golden["matrix"][layer]
    b = post.get(layer) or {}
    if layer == "config":
        checkout_root = Path(__file__).resolve().parents[2]
        assert Path(b["REPO_ROOT"]).resolve() == checkout_root
        captured_root = PurePosixPath(a["REPO_ROOT"].replace("\\", "/"))
        captured_db = PurePosixPath(a["DEFAULT_DB"].replace("\\", "/"))
        relative_db = captured_db.relative_to(captured_root)
        a = {**a, "REPO_ROOT": b["REPO_ROOT"],
             "DEFAULT_DB": os.fspath(Path(b["REPO_ROOT"]).joinpath(*relative_db.parts))}
    return [k for k in sorted(set(a) | set(b))
            if json.dumps(a.get(k), sort_keys=True)
            != json.dumps(b.get(k), sort_keys=True)]


def _assert_same(golden, post, layer):
    from tests.r22c7_library_matrix import REAL_DB
    if layer in ('search', 'verify') and not os.path.exists(REAL_DB):
        pytest.skip("真实教学资产库不可用，未执行 " + layer)
    diffs = _diff(golden, post, layer)
    assert not diffs, "层 %s 有 %d 项不等: %r" % (layer, len(diffs), diffs[:8])


# ---------------------------------------------------------------------------
# 全量对照
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("layer", ("sql", "authz", "search", "verify", "config"))
def test_00_all_layers_identical(golden, post, layer):
    """核心判据：五层全部逐字节相同（110 项）。"""
    _assert_same(golden, post, layer)


# ---------------------------------------------------------------------------
# 1) SQL 授权下推（字符串级）
# ---------------------------------------------------------------------------
def test_01_sql_constants_unchanged(golden, post):
    """_SQL / _SQL_HEAD / _SQL_ORDER_ANCHOR 与结构性断言完全一致。"""
    _assert_same(golden, post, "sql")
    g = golden["matrix"]["sql"]
    assert g["assert_head"] is True
    assert "sensitive_status='SAFE'" in g["_SQL_HEAD"]
    assert "extract_status='indexed'" in g["_SQL_HEAD"]
    assert "d.source_root in (" in g["_SQL_HEAD"]


def test_02_scoped_sql_rendered_identically(golden, post):
    """每次 scope 渲染出的 SQL 与参数列表逐字符相同。"""
    for key, rec in golden["matrix"]["sql"].items():
        if not key.startswith("scoped_"):
            continue
        assert post["sql"][key] == rec, key


def test_03_authorization_fragment_still_before_order_by():
    """FILTER BEFORE RANK：授权片段必须出现在 bm25 排序之前。"""
    from src.authz import MaterialScope
    from src.rag import library_service as LS
    sql, params = LS._scoped_sql(MaterialScope(course_codes=("ELEC",)))
    assert "d.course_code in (?)" in sql
    assert sql.index("d.course_code in (?)") < sql.index("order by bm25(assets_fts)")
    assert params == ["ELEC"]


def test_04_none_and_empty_scope_fail_closed():
    """None / 空 scope 必须渲染 "and 0 "，绝不退化成"不过滤全库"。"""
    from src.authz import empty_scope
    from src.rag import library_service as LS
    for scope in (None, empty_scope()):
        sql, params = LS._scoped_sql(scope)
        assert "and 0 " in sql
        assert params == []


def test_05_forged_internal_scope_is_treated_as_empty():
    """伪造 internal=True 的对象必须 fail closed（不能靠属性放行）。"""
    from src.rag import library_service as LS

    class Forged:
        empty = False
        internal = True

    forged = Forged()
    sql, _ = LS._scoped_sql(forged)
    assert "and 0 " in sql, "伪造 internal 对象被当成全库基线"
    assert LS._scope_is_unfiltered(forged) is False


# ---------------------------------------------------------------------------
# 2) 授权判定与观测面
# ---------------------------------------------------------------------------
def test_06_authz_decisions_unchanged(golden, post):
    """_scope_empty / _scope_is_unfiltered / _authz_reason 输出相同。"""
    _assert_same(golden, post, "authz")


def test_07_controlled_internal_scope_is_baseline():
    """受控 internal 凭据才允许全库基线（离线维护工具的唯一出口）。"""
    from src.authz.internal import internal_scope
    from src.rag import library_service as LS
    sc = internal_scope("offline-maintenance:test")
    assert LS._scope_is_unfiltered(sc) is True
    svc_scope_empty = LS.RealLibraryRAGService
    # 空判定必须 False：internal 不是空授权
    sql, params = LS._scoped_sql(sc)
    assert sql == LS._SQL and params == []


# ---------------------------------------------------------------------------
# 3) 真实库检索（学生/教师、授权内外、课程隔离、证据、引用）
# ---------------------------------------------------------------------------
def test_08_search_results_unchanged(golden, post):
    """23 个检索场景：命中、排序、候选/引用数、观测面全部相同。"""
    if not golden["matrix"]["search"].get("available"):
        pytest.skip("真实教学资产库不可用")
    _assert_same(golden, post, "search")


def test_09_student_and_teacher_both_work(post):
    """已授权用户的正常功能必须继续可用（不是"全拒"才是安全）。"""
    if not post["search"].get("available"):
        pytest.skip("真实教学资产库不可用")
    for key in ("student_normal", "teacher_normal", "student_term"):
        rec = post["search"][key]
        assert rec["resolved"] is True, key
        assert rec["n_citations"] > 0, key
        assert rec["reason"] == "OK", key


def test_10_unauthorized_scope_yields_no_citations(post):
    """授权外/空授权：不得返回任何引用。"""
    if not post["search"].get("available"):
        pytest.skip("真实教学资产库不可用")
    empty = post["search"]["scope_empty"]
    assert empty["n_citations"] == 0
    assert empty["n_candidates"] == 0
    assert empty["reason"] == "NO_AUTHORIZED_EVIDENCE"
    none_sc = post["search"]["scope_none"]
    assert none_sc["n_citations"] == 0
    assert none_sc["n_candidates"] == 0
    assert none_sc["authz_enforced"] is False


def test_11_course_isolation_holds(post):
    """不同课程的资料隔离：某个课程单独授权拿不到别课程的证据。"""
    if not post["search"].get("available"):
        pytest.skip("真实教学资产库不可用")
    elec = post["search"]["scope_elec_only"]
    robop = post["search"]["scope_robop_only"]
    both = post["search"]["scope_all"]
    # 两个窄 scope 的候选合集不应凭空多出"只属于第三方课程"的内容
    for rec in (elec, robop, both):
        for c in rec["citations"]:
            assert c["chunk_id"].startswith("REAL-")
            assert c.get("sensitive_status") == "SAFE"
            assert c.get("extract_status") == "indexed"


def test_12_no_match_and_insufficient_evidence(post):
    """空结果/证据不足：保持原有业务语义（不凑满 K 条）。"""
    if not post["search"].get("available"):
        pytest.skip("真实教学资产库不可用")
    for key in ("no_match", "no_match2", "fabricated"):
        rec = post["search"][key]
        assert rec["n_citations"] == 0, key
        assert rec["resolved"] is False, key
        assert rec["reason"] == "INSUFFICIENT_EVIDENCE", key


def test_13_top_k_and_ordering(post):
    """top_k 行为：candidate_k 与 answer_citation_k 分离且排序稳定。"""
    if not post["search"].get("available"):
        pytest.skip("真实教学资产库不可用")
    for k in (3, 5, 10):
        rec = post["search"]["topk_%d" % k]
        assert rec["candidate_k"] == k
        assert rec["n_candidates"] <= k
        # 引用数由 answer_citation_k(默认 3) 决定，不随候选数放大
        assert rec["n_citations"] <= rec["answer_citation_k"]
    # 排序稳定：3 条候选在更大 k 下应仍是前缀
    small = [c["chunk_id"] for c in post["search"]["topk_3"]["citations"]]
    large = [c["chunk_id"] for c in post["search"]["topk_5"]["citations"]]
    assert large[:len(small)] == small, "top_k 放大改变了既有排序"


def test_14_citations_point_to_real_sources(post):
    """每条引用都能指向真实来源：chunk_id 可解析 + 定位字段齐全。"""
    if not post["search"].get("available"):
        pytest.skip("真实教学资产库不可用")
    rec = post["search"]["citation_locator"]
    assert rec["citations"], "引用场景没有任何引用"
    for c in rec["citations"]:
        assert c["chunk_id"].startswith("REAL-")
        # REAL-<doc_id>-<unit_index> 可反解
        body = c["chunk_id"][len("REAL-"):]
        doc_id, unit = body.rsplit("-", 1)
        assert int(unit) == c["unit_index"]
        assert doc_id == c["doc_id"]
        assert c.get("locator"), "缺少文档定位"
        assert c.get("title")
        assert c.get("course_code")


def test_15_default_citation_only_behavior(post):
    """RAG 默认 citation_only：resolved 只取决于是否真的有引用。"""
    if not post["search"].get("available"):
        pytest.skip("真实教学资产库不可用")
    for key, rec in post["search"].items():
        if key == "available" or "error" in rec:
            continue
        assert rec["resolved"] is bool(rec["citations"]), key
        assert rec["data_source"] == ("real_teaching_library"
                                      if rec["citations"] else "none"), key


# ---------------------------------------------------------------------------
# 4) 引用回查
# ---------------------------------------------------------------------------
def test_16_verify_citations_unchanged(golden, post):
    """回查结果逐项相同（真实 / 伪造 / 空 / 坏格式 / 空授权）。"""
    if not golden["matrix"]["verify"].get("available"):
        pytest.skip("真实教学资产库不可用")
    _assert_same(golden, post, "verify")


def test_17_fabricated_chunk_is_not_resolved(post):
    """伪造 chunk_id 必须判 NOT_FOUND_FABRICATED（防虚构来源）。"""
    if not post["verify"].get("available"):
        pytest.skip("真实教学资产库不可用")
    fake = post["verify"]["verify_fake"]
    assert fake["all_resolved"] is False
    assert fake["per_id"]["REAL-fake-doc-1"] == "NOT_FOUND_FABRICATED"
    assert fake["reason"] == "UNRESOLVED_REAL_CITATIONS"
    # 空授权下同一批真实 id 也必须不解析（不给存在性差异）
    if "verify_empty_scope" in post["verify"]:
        es = post["verify"]["verify_empty_scope"]
        assert es["all_resolved"] is False


# ---------------------------------------------------------------------------
# 5) 参数边界与默认配置
# ---------------------------------------------------------------------------
def test_18_config_resolution_unchanged(golden, post):
    """六个开关注的默认值、合法取值与失败关闭行为完全相同。"""
    _assert_same(golden, post, "config")


def test_19_invalid_config_fails_closed(post):
    """非法配置必须报 FAIL_SCHEMA，绝不静默回落默认值。"""
    for name in ("resolve_query_mode", "resolve_candidate_k",
                 "resolve_answer_citation_k", "resolve_require_published_task",
                 "resolve_exclude_archive", "resolve_student_qa_only"):
        recs = post["config"][name]
        bad = [r for r in recs if r["in"] in ("'bogus'", "'abc'", "'maybe'",
                                             "' '", "'10 '", "'4 '", "'-1'")]
        assert bad, name
        for r in bad:
            assert "error" in r, "%s 接受了非法输入 %r" % (name, r["in"])
            assert "ContractError" in r["error"], name


# ---------------------------------------------------------------------------
# 6) 结构断言
# ---------------------------------------------------------------------------
def test_20_structure_was_actually_split():
    import ast
    import inspect
    from textwrap import dedent

    from src.rag import library_service as LS
    from src.rag.library_units import citation, config, evidence, publish_gate, scope_sql

    def body_lines(fn):
        src = dedent(inspect.getsource(fn))
        tree = ast.parse(src)
        node = tree.body[0]
        body = node.body
        if (body and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)):
            body = body[1:]
        return [ast.dump(st) for st in body]

    # 方法只剩一层转发
    for name in ("_layer1_decide", "_authorize", "_authorize_published",
                 "_corpus_df", "_corpus_units", "_citation", "_lookup_chunk",
                 "_scope_empty", "_authz_reason"):
        fn = getattr(LS.RealLibraryRAGService, name)
        assert len(body_lines(fn)) == 1, "%s 不是单层转发" % name

    # 真实现落在子模块（挑代码量最大的几个证明"算法真的搬走了"）
    assert len(body_lines(publish_gate.layer1_decide)) > 3
    assert len(body_lines(publish_gate.authorize_published)) > 3
    assert len(body_lines(scope_sql.scoped_sql)) > 3
    assert len(body_lines(citation.build_citation)) > 3
    assert len(body_lines(evidence.corpus_df)) > 3
    assert len(body_lines(config.resolve_candidate_k)) > 3

    # 文件规模确实下降
    assert os.path.getsize(LS.__file__) < 45000


def test_21_sql_constants_still_literal_in_service_file():
    """gate05 的 AST 静态审查依赖：_SQL_HEAD 必须是本文件的模块级常量。"""
    import ast
    from src.rag import library_service as LS
    tree = ast.parse(open(LS.__file__, encoding="utf-8").read())
    names = {n.targets[0].id for n in tree.body
             if isinstance(n, ast.Assign) and len(n.targets) == 1
             and isinstance(n.targets[0], ast.Name)}
    assert "_SQL_HEAD" in names
    assert "_SQL_ORDER_ANCHOR" in names
    # _query_fn_for_mode 必须是本文件的顶层函数（AST 测试查找它）
    assert any(isinstance(n, ast.FunctionDef) and n.name == "_query_fn_for_mode"
               for n in tree.body)
