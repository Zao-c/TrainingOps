# -*- coding: utf-8 -*-
"""RAG-ROOT-CAUSE-03 / task-18：top_k 候选扩容的开关灰度测试。

核心保证：
  1) **默认行为逐字节一致**：未配置 candidate_k 时，citations 序列与显式
     top_k=3 完全相同（改造前 search() 的默认值就是 3）。
  2) **候选数 ≠ 引用数**：candidate_k=10 时 n_candidates=10，
     但 n_citations 仍由判据 + ANSWER_CITATION_K 决定，不得把 10 条全当答案。
  3) **未知配置 fail closed**：空串 / 非数字 / 不在白名单 / 带空格 一律
     ContractError(FAIL_SCHEMA)，不静默回落默认值。
  4) **授权/SAFE/追溯不变**：扩容不绕过任何过滤，引用仍可逐条回查。
  5) **一键回退**：candidate_k=3 时行为与默认一致。
"""
from __future__ import annotations

import os
import sqlite3

import pytest

from src.authz import MaterialScope
from src.contracts import TrustedContext
from src.contracts.errors import ContractError
from src.rag.library_service import (
    ANSWER_CITATION_K, DEFAULT_ANSWER_CITATION_K, DEFAULT_CANDIDATE_K,
    ENV_ANSWER_CITATION_K, ENV_CANDIDATE_K, VALID_ANSWER_CITATION_KS,
    VALID_CANDIDATE_KS, RealLibraryRAGService, resolve_answer_citation_k,
    resolve_candidate_k,
)

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
REAL_DB = os.path.join(REPO_ROOT, "assets", "real", "library.db")


def _skip_if_no_db():
    if not os.path.exists(REAL_DB):
        pytest.skip("real library db not available in this checkout")


def _ctx():
    return TrustedContext.from_session("u-r21c", "student", "TENANT-SYN",
                                       ["C1-SYN"], "TRC-R21C", "REQ-R21C")


def _scope():
    return MaterialScope(course_codes=("ELEC", "ROB-OFL", "RAG-V1", "PLAN-918"))


def _svc(**kw):
    return RealLibraryRAGService(_ctx(), db_path=REAL_DB,
                                 material_scope=_scope(), **kw)


NORMAL_QUERIES = [
    "示教器是什么",
    "二极管为啥只能一个方向通电",
    "9V 电源点亮 LED 压降按多少算",
    "报警码 10036 是什么意思",
    "整流滤波稳压电路的作用",
    "工件坐标系如何标定",
    "轨迹规划 碰撞检测",
    "急停按钮的作用",
    "PLC 与机器人的通讯方式",
]


# ===================================================================== #
# 1) 配置解析：优先级 + fail closed
# ===================================================================== #
def test_default_candidate_k_is_three():
    """未配置时默认 3（与改造前 search() 的 top_k 默认值一致）。"""
    assert DEFAULT_CANDIDATE_K == 3
    assert resolve_candidate_k(None, env={}) == 3


def test_constructor_overrides_env():
    """优先级：构造参数 > 环境变量 > 默认。"""
    assert resolve_candidate_k(10, env={ENV_CANDIDATE_K: "5"}) == 10
    assert resolve_candidate_k(None, env={ENV_CANDIDATE_K: "5"}) == 5
    assert resolve_candidate_k(None, env={}) == 3


@pytest.mark.parametrize("bad", ["", "abc", "7", "0", "-1", "10 ", " 10",
                                 "3.0", "ten"])
def test_invalid_candidate_k_fails_closed(bad):
    """未知/畸形取值必须 ContractError，不得静默回落默认。"""
    with pytest.raises(ContractError):
        resolve_candidate_k(None, env={ENV_CANDIDATE_K: bad})


def test_valid_candidate_ks_are_whitelisted():
    for k in VALID_CANDIDATE_KS:
        assert resolve_candidate_k(k) == k


# ===================================================================== #
# 2) 默认行为逐字节一致（硬要求）
# ===================================================================== #
@pytest.mark.parametrize("query", NORMAL_QUERIES)
def test_default_equals_explicit_top_k_three(query):
    """默认调用与显式 top_k=3 的 citations 序列必须完全一致。"""
    _skip_if_no_db()
    default_ids = [c["chunk_id"] for c in _svc().search(query, "TV-SYN-001")["citations"]]
    explicit_ids = [c["chunk_id"] for c in
                    _svc().search(query, "TV-SYN-001", top_k=3)["citations"]]
    assert default_ids == explicit_ids, (
        "默认行为与显式 top_k=3 不一致: %r vs %r" % (default_ids, explicit_ids))


@pytest.mark.parametrize("query", NORMAL_QUERIES)
def test_candidate_k_three_equals_default(query):
    """一键回退：candidate_k=3 与默认完全一致。"""
    _skip_if_no_db()
    a = [c["chunk_id"] for c in _svc().search(query, "TV-SYN-001")["citations"]]
    b = [c["chunk_id"] for c in
         _svc(candidate_k=3).search(query, "TV-SYN-001")["citations"]]
    assert a == b


# ===================================================================== #
# 3) 候选数 ≠ 引用数（任务书硬要求）
# ===================================================================== #
@pytest.mark.parametrize("query", NORMAL_QUERIES)
def test_candidate_k_ten_does_not_inflate_citations(query):
    """候选 10 条时，答案引用数仍受 ANSWER_CITATION_K 约束，不得变成 10。"""
    _skip_if_no_db()
    r = _svc(candidate_k=10).search(query, "TV-SYN-001")
    assert r["candidate_k"] == 10
    assert r["n_candidates"] >= 3, "候选数应随配置变大"
    assert r["n_citations"] <= ANSWER_CITATION_K, (
        "答案引用数不得随候选数放大: n_candidates=%r n_citations=%r"
        % (r["n_candidates"], r["n_citations"]))
    assert len(r["citations"]) == r["n_citations"]


def test_three_numbers_are_exposed_and_distinct():
    """观测面必须同时暴露 candidate_k / n_candidates / n_citations。"""
    _skip_if_no_db()
    r = _svc(candidate_k=10).search("示教器是什么", "TV-SYN-001")
    for key in ("candidate_k", "n_candidates", "n_citations"):
        assert key in r, "缺少观测字段 %r" % key
    assert r["candidate_k"] == 10
    assert r["n_candidates"] >= 3
    assert r["n_citations"] >= 1
    # 候选数通常大于引用数（扩容不放大引用）
    assert r["n_candidates"] >= r["n_citations"]


def test_candidate_expansion_does_not_change_citations_content():
    """扩容只增加送进判据的候选，不改变最终答案引用的内容与顺序。"""
    _skip_if_no_db()
    q = "示教器是什么"
    base = [c["chunk_id"] for c in _svc(candidate_k=3).search(q, "TV-SYN-001")["citations"]]
    wide = [c["chunk_id"] for c in _svc(candidate_k=10).search(q, "TV-SYN-001")["citations"]]
    assert base == wide, (
        "扩容改变了答案引用内容: %r vs %r" % (base, wide))


# ===================================================================== #
# 4) 无答案问题：候选再多也必须拒答
# ===================================================================== #
@pytest.mark.parametrize("query", [
    "反重力推进器的功率是多少",
    "液氮杜瓦瓶的真空度低于多少要返厂检漏",
    "报警码 7A3F 对应的伺服驱动器故障怎么复位",
])
def test_out_of_corpus_still_refused_with_more_candidates(query):
    """扩容不得让库外问题变成有依据（判据决定放行，不是候选数决定）。"""
    _skip_if_no_db()
    r = _svc(candidate_k=10).search(query, "TV-SYN-001")
    assert r["citations"] == [], "扩容后库外问题被误答: %r" % (
        [c["chunk_id"] for c in r["citations"]],)
    assert r["resolved"] is False
    assert r["n_citations"] == 0


# ===================================================================== #
# 5) 授权 / SAFE / 追溯不变
# ===================================================================== #
@pytest.mark.parametrize("k", [3, 10])
def test_expansion_keeps_authorization_and_provenance(k):
    """扩容不绕过授权：每条引用仍在 scope 内、SAFE、且可逐条回查。"""
    _skip_if_no_db()
    svc = _svc(candidate_k=k)
    r = svc.search("示教器是什么", "TV-SYN-001")
    assert r["citations"], "该查询应有命中"
    con = sqlite3.connect(REAL_DB)
    con.row_factory = sqlite3.Row
    try:
        for c in r["citations"]:
            row = con.execute(
                "select d.sensitive_status, d.extract_status, d.course_code"
                " from documents d where d.doc_id=?", (c["doc_id"],)).fetchone()
            assert row is not None, "引用回查不到文档: %s" % c["chunk_id"]
            assert row["sensitive_status"] == "SAFE"
            assert row["extract_status"] == "indexed"
            assert row["course_code"] in _scope().course_codes
            assert c["chunk_id"].startswith("REAL-")
            assert c.get("rel_path"), "引用必须带来源路径（可追溯）"
    finally:
        con.close()
    # 独立回查必须全部 RESOLVED
    ids = [c["chunk_id"] for c in r["citations"]]
    ver = svc.verify_citations(ids)
    assert ver["all_resolved"] is True


def test_forged_citation_still_rejected():
    """扩容后伪造引用依然无法通过核验。"""
    _skip_if_no_db()
    svc = _svc(candidate_k=10)
    ver = svc.verify_citations(["REAL-doc_fabricated_r21c-1"])
    assert ver["all_resolved"] is False
    assert ver["per_id"]["REAL-doc_fabricated_r21c-1"] == "NOT_FOUND_FABRICATED"


# ===================================================================== #
# 5b) 引用数可配置（Round 21-C 裁决：让扩容收益落到 citations）
# ===================================================================== #
def test_default_answer_citation_k_is_three():
    """默认引用数 3（与改造前一致）。"""
    assert DEFAULT_ANSWER_CITATION_K == 3
    assert resolve_answer_citation_k(None, env={}) == 3


def test_answer_citation_k_priority_and_whitelist():
    """优先级：构造参数 > 环境变量 > 默认；白名单 (3,5,10)。"""
    assert resolve_answer_citation_k(10, env={ENV_ANSWER_CITATION_K: "5"}) == 10
    assert resolve_answer_citation_k(None, env={ENV_ANSWER_CITATION_K: "5"}) == 5
    for k in VALID_ANSWER_CITATION_KS:
        assert resolve_answer_citation_k(k) == k


@pytest.mark.parametrize("bad", ["", "abc", "7", "10 ", "0", "-1", "3.0"])
def test_invalid_answer_citation_k_fails_closed(bad):
    with pytest.raises(ContractError):
        resolve_answer_citation_k(None, env={ENV_ANSWER_CITATION_K: bad})


@pytest.mark.parametrize("query", NORMAL_QUERIES[:5])
def test_expanded_answer_citation_k_actually_returns_more(query):
    """关键：candidate_k=10 且 answer_citation_k=10 时，引用数真的变多。

    这是 Round 21-C 的裁决要求——若引用数硬编码为 3，
    候选扩容的召回收益完全落不到 citations，A 组实验无效。
    """
    _skip_if_no_db()
    narrow = _svc(candidate_k=3, answer_citation_k=3).search(query, "TV-SYN-001")
    wide = _svc(candidate_k=10, answer_citation_k=10).search(query, "TV-SYN-001")
    assert wide["answer_citation_k"] == 10
    assert wide["n_citations"] > narrow["n_citations"], (
        "扩容后引用数没有增加: %r -> %r"
        % (narrow["n_citations"], wide["n_citations"]))
    assert len(wide["citations"]) == wide["n_citations"]


@pytest.mark.parametrize("query", [
    "反重力推进器的功率是多少",
    "液氮杜瓦瓶的真空度低于多少要返厂检漏",
])
def test_expanded_citations_still_refuse_out_of_corpus(query):
    """引用数放大到 10，库外问题仍必须拒答（判据决定放行，不是数量）。"""
    _skip_if_no_db()
    r = _svc(candidate_k=10, answer_citation_k=10).search(query, "TV-SYN-001")
    assert r["citations"] == []
    assert r["n_citations"] == 0


def test_expanded_citations_all_pass_authorization_and_verify():
    """引用数放大后，每一条仍必须 SAFE / 授权内 / 可回查。"""
    _skip_if_no_db()
    svc = _svc(candidate_k=10, answer_citation_k=10)
    r = svc.search("示教器是什么", "TV-SYN-001")
    assert r["n_citations"] >= 4, "该查询在扩容后应有更多引用"
    con = sqlite3.connect(REAL_DB)
    con.row_factory = sqlite3.Row
    try:
        for c in r["citations"]:
            row = con.execute(
                "select d.sensitive_status, d.extract_status, d.course_code"
                " from documents d where d.doc_id=?", (c["doc_id"],)).fetchone()
            assert row is not None
            assert row["sensitive_status"] == "SAFE"
            assert row["extract_status"] == "indexed"
            assert row["course_code"] in _scope().course_codes
    finally:
        con.close()
    ids = [c["chunk_id"] for c in r["citations"]]
    assert svc.verify_citations(ids)["all_resolved"] is True


# ===================================================================== #
# 6) multipath 分支同样遵守候选/引用分离
# ===================================================================== #
@pytest.mark.parametrize("k", [3, 10])
def test_multipath_also_separates_candidates_from_citations(k):
    """multipath 分支的引用数同样受 ANSWER_CITATION_K 约束。"""
    _skip_if_no_db()
    svc = _svc(candidate_k=k, query_mode="multipath")
    r = svc.search("示教器是什么", "TV-SYN-001", multipath=True)
    assert r["candidate_k"] == k
    assert r["n_citations"] <= ANSWER_CITATION_K
    assert len(r["citations"]) == r["n_citations"]
