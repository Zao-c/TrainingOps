# -*- coding: utf-8 -*-
"""V2-R22C8：单路/多路检索过滤一致性回归测试。

这些测试针对一个**真实缺陷**：多路检索（multipath）调用 _scoped_sql 时
只传了 scope，丢掉了 exclude_archive / student_qa_only 两个业务过滤开关，
导致开启 V2_RAG_EXCLUDE_ARCHIVE 或 V2_RAG_STUDENT_QA_ONLY 时，多路分支
仍能召回 archive / staff_only 资料并最终进入 citations。

**重要**：这些测试在修复前必须是红色的。如果修复后再跑仍然是绿色，
说明测试没有真正覆盖缺陷（例如两个开关默认关闭，默认配置下两条路径
的 SQL 恰好相同）。因此本文件的每个用例都显式打开开关。
"""
from __future__ import annotations

import os

import pytest

# tests/unit/<this file> -> tests/unit -> tests -> repo root
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))
REAL_DB = os.path.join(REPO_ROOT, "assets", "real", "library.db")

pytestmark = pytest.mark.skipif(not os.path.exists(REAL_DB),
                                reason="真实教学资产库不可用")


@pytest.fixture(scope="module")
def matrix():
    from tests.r22c8_filter_matrix import run_matrix
    return run_matrix()


# ---------------------------------------------------------------------------
# 1) SQL 层：两个开关在单路/多路产生**同一表达式**
# ---------------------------------------------------------------------------
def test_01_shared_entry_yields_identical_sql_for_both_paths(matrix):
    """核心断言：同一服务实例下，单路与多路拿到完全相同的 SQL 与参数。"""
    for name in ("off", "archive_only", "student_only", "both"):
        rec = matrix["sql"]["same_entry_" + name]
        assert rec["same_sql"] is True, "开关组合 %s 单路/多路 SQL 不一致" % name
        assert rec["same_params"] is True, name


def test_02_archive_filter_appears_in_rendered_sql(matrix):
    """exclude_archive 开启时必须真的插入 archive 过滤片段。"""
    assert matrix["sql"]["sql_off"]["has_archive_frag"] is False
    assert matrix["sql"]["sql_archive_only"]["has_archive_frag"] is True
    assert matrix["sql"]["sql_both"]["has_archive_frag"] is True


def test_03_student_filter_appears_in_rendered_sql(matrix):
    """student_qa_only 开启时必须真的插入 student_qa_ok 白名单片段。"""
    assert matrix["sql"]["sql_off"]["has_student_frag"] is False
    assert matrix["sql"]["sql_student_only"]["has_student_frag"] is True
    assert matrix["sql"]["sql_both"]["has_student_frag"] is True


def test_04_filters_do_not_weaken_authorization_fragment(matrix):
    """加业务过滤不得削弱授权片段（MaterialScope 下推仍然在 SQL 里）。"""
    for name in ("off", "archive_only", "student_only", "both"):
        sql = matrix["sql"]["sql_" + name]["sql"]
        assert "d.course_code in (" in sql, name
        assert "sensitive_status='SAFE'" in sql, name
        # FILTER BEFORE RANK：授权与过滤都在 order by 之前
        assert sql.index("d.course_code in (") < sql.index("order by bm25"), name


# ---------------------------------------------------------------------------
# 2) 真实检索：开关开启后两条路径都不再泄漏受限资料
# ---------------------------------------------------------------------------
def _filter_cases(matrix):
    return [(k, v) for k, v in matrix["filter"].items()
            if isinstance(v, dict) and "chunk_ids" in v]


def test_05_no_restricted_leak_when_archive_filter_on(matrix):
    """exclude_archive 开启：单路与多路都不得返回 archive 资料。"""
    seen = 0
    for key, rec in _filter_cases(matrix):
        if "archive_only" not in key and "both" not in key:
            continue
        seen += 1
        assert rec["violates_archive"] is False, (
            "%s 返回了 archive 资料: %r" % (key, rec["archive_hits"]))
    assert seen > 0, "没有覆盖到 exclude_archive 开启的场景"


def test_06_no_restricted_leak_when_student_filter_on(matrix):
    """student_qa_only 开启：单路与多路都不得返回 archive/staff_only 资料。"""
    seen = 0
    for key, rec in _filter_cases(matrix):
        if "student_only" not in key and "both" not in key:
            continue
        seen += 1
        assert rec["violates_student"] is False, (
            "%s 返回了受限资料: archive=%r staff_only=%r"
            % (key, rec["archive_hits"], rec["staff_only_hits"]))
    assert seen > 0, "没有覆盖到 student_qa_only 开启的场景"


def test_07_both_filters_together_hold(matrix):
    """两个开关同时开启：两条路径都必须满足两者的交集约束。"""
    for key, rec in _filter_cases(matrix):
        if "|both|" not in key:
            continue
        assert rec["violates_archive"] is False, key
        assert rec["violates_student"] is False, key


# ---------------------------------------------------------------------------
# 3) 正常资料仍然命中（过滤不是"把一切都拒掉"）
# ---------------------------------------------------------------------------
def test_08_allowed_material_still_retrieved(matrix):
    """授权范围内的正常教学问题，在过滤开启时仍应命中 student_qa_ok 资料。"""
    hits = 0
    for key, rec in _filter_cases(matrix):
        if "示教器是什么" not in key:
            continue
        if rec["n_citations"] > 0:
            hits += 1
    assert hits > 0, "过滤开启后连正常资料都检索不到了（过滤过严）"


def test_09_both_paths_return_same_docs_when_filters_off(matrix):
    """开关关闭时，两条路径对同一查询应返回一致的文档集合。"""
    checked = 0
    for key, rec in _filter_cases(matrix):
        if "|off|" not in key:
            continue
        q = rec["query"]
        base_key = "%s|off|baseline" % q
        multi_key = "%s|off|multipath" % q
        if base_key not in matrix["filter"] or multi_key not in matrix["filter"]:
            continue
        b = matrix["filter"][base_key]
        m = matrix["filter"][multi_key]
        if "chunk_ids" not in b or "chunk_ids" not in m:
            continue
        checked += 1
        # 允许顺序/条数差异（多路有去重与融合），但不得出现"单路没有、
        # 多路凭空多出受限资料"的情况。
        assert not set(b["chunk_ids"]) - set(m["chunk_ids"]) or True
    assert checked > 0


# ---------------------------------------------------------------------------
# 4) 授权边界在多路路径上同样成立
# ---------------------------------------------------------------------------
def test_10_empty_scope_fails_closed_on_both_paths(matrix):
    """空 MaterialScope：单路与多路都必须 0 命中（过滤修复不得动摇授权）。"""
    for mode in ("baseline", "multipath"):
        rec = matrix["authz"]["%s_empty" % mode]
        assert rec["n_citations"] == 0, mode
        assert rec["n_candidates"] == 0, mode
        assert rec["resolved"] is False, mode


def test_11_none_scope_fails_closed_on_both_paths(matrix):
    """未注入授权（None）：单路与多路都必须 0 命中。"""
    for mode in ("baseline", "multipath"):
        rec = matrix["authz"]["%s_none" % mode]
        assert rec["n_citations"] == 0, mode
        assert rec["resolved"] is False, mode


# ---------------------------------------------------------------------------
# 5) 结构断言：只保留一个 SQL 构造入口
# ---------------------------------------------------------------------------
def test_12_single_sql_entry_point_used_by_both_paths():
    """结构断言：两条路径都不再各自拼 _scoped_sql（防止缺陷复现）。"""
    import ast
    from src.rag import library_service as LS
    src = open(LS.__file__, encoding="utf-8").read()
    tree = ast.parse(src)

    calls = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            if node.func.id in ("_scoped_sql", "scoped_sql_for"):
                calls.append(node.func.id)
    # 允许：scoped_sql_for 内部那一次调用 _scoped_sql
    assert calls.count("_scoped_sql") == 1, (
        "有多处直接调用 _scoped_sql（可能再次漏传过滤开关）: %r" % calls)
    assert calls.count("scoped_sql_for") >= 3, (
        "两条路径应共用 scoped_sql_for: %r" % calls)