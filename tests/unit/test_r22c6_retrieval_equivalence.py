# -*- coding: utf-8 -*-
"""V2-R22C6-W6-1：retrieval 结构重构的**行为等价**验收测试。

判据只有一句话：
    "重构后的检索结果、排序、分数、去重、过滤、引用与错误行为，
     与重构前**逐字节相同**。"

证据来源（两段式，与 R22C5 同一套方法论）
------------------------------------------
1. tests/golden/r22c6_pre_refactor_retrieval.json
   由 scripts/r22c6_capture_retrieval.py 在**重构前的 commit** 上采集，
   记录三层观测（纯函数 / 融合去重 / 真实库检索）。
   文件里带 captured_from_git_head 与 retrieval.py 的 sha256，可追溯。
2. 本测试用**同一份** tests/r22c6_retrieval_matrix.py 现场跑重构后的实现。

矩阵的确定性前提已经实测：重构前连跑两次，输出 JSON **完全相同**
（见 R22C6-FINAL.md 的"对照可复现性"）。因此"不等"只可能来自代码。
"""
from __future__ import annotations

import json
import os

import pytest

GOLDEN = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                      "golden", "r22c6_pre_refactor_retrieval.json")


@pytest.fixture(scope="module")
def golden():
    with open(GOLDEN, "r", encoding="utf-8") as fh:
        return json.load(fh)


@pytest.fixture(scope="module")
def post():
    from tests.r22c6_retrieval_matrix import run_matrix
    return run_matrix()


def _diff_layer(golden, post, layer):
    a = golden["matrix"][layer]
    b = post.get(layer) or {}
    diffs = []
    for k in sorted(set(a) | set(b)):
        if json.dumps(a.get(k), sort_keys=True) != json.dumps(b.get(k), sort_keys=True):
            diffs.append(k)
    return diffs


def _assert_no_diff(golden, post, layer):
    from tests.r22c6_retrieval_matrix import REAL_DB
    if layer in ('real',) and not os.path.exists(REAL_DB):
        pytest.skip("真实教学资产库不可用，未执行 " + layer)
    diffs = _diff_layer(golden, post, layer)
    assert not diffs, (
        "层 %s 有 %d 项不等: %r" % (layer, len(diffs), diffs[:10]))


# ---------------------------------------------------------------------------
# 全量对照
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("layer", ("pure", "fusion", "real"))
def test_00_all_layers_are_identical(golden, post, layer):
    """核心判据：三层全部逐字节相同。"""
    _assert_no_diff(golden, post, layer)


# ---------------------------------------------------------------------------
# 分项对照（失败时能一眼看出是哪一类回归）
# ---------------------------------------------------------------------------
def test_01_pure_query_processing_unchanged(golden, post):
    """1) 查询词处理与归一化：归一化串 / 锚点 / 质量分 / 表达式 / 计划。"""
    _assert_no_diff(golden, post, "pure")


def test_02_fts_expressions_unchanged(golden, post):
    """2) FTS 检索表达式：expr 字符串与 token 顺序逐字符相同。"""
    a = golden["matrix"]["pure"]
    for key, rec in a.items():
        if not key.startswith("q"):
            continue
        assert post["pure"][key]["build_fts_query"] == rec["build_fts_query"], key
        assert (post["pure"][key]["baseline_fts_query"]
                == rec["baseline_fts_query"]), key


def test_03_multipath_and_fusion_unchanged(golden, post):
    """3) 多路检索与融合 + 4) RRF 排序：分数与顺序逐项相同。"""
    _assert_no_diff(golden, post, "fusion")
    post_f = post["fusion"]
    # 语义断言（防止两边一起坏时"等价"仍然通过）
    assert post_f["default_fusion"] == "rrf"
    assert post_f["rrf_k"] == 60
    assert post_f["bad_fusion"].startswith("ValueError")
    for fusion in ("rrf", "union_bm25"):
        hits = post_f["fuse_" + fusion]["hits"]
        assert hits, "融合结果为空"
        scores = [h["fusion_score"] for h in hits]
        assert scores == sorted(scores, reverse=True), "分数未降序"


def test_04_dedupe_unchanged(golden, post):
    """去重：代表项、合并计数、等价 doc_id 列表完全相同。"""
    for fusion in ("rrf", "union_bm25"):
        key = "dedupe_" + fusion
        assert (json.dumps(post["fusion"][key], sort_keys=True)
                == json.dumps(golden["matrix"]["fusion"][key], sort_keys=True))
    # 融合输出已按 chunk 去重，因此"同页重复/同文合并"要用专用场景验证。
    d = post["fusion"]["dedupe_dedicated"]
    assert d["by_chunk_dropped"] >= 1, "同页重复必须被去掉"
    assert d["by_content_merged"] >= 1, "同文副本必须被合并"
    reps = d["representatives"]
    assert len(reps) == 4, "去重后应剩 4 个代表（跨课程/空内容不合并）"
    assert sorted(r["doc_id"] for r in reps) == ["x2", "x3", "x4", "x5"]


def test_05_anchor_and_novel_term_judgement_unchanged(golden, post):
    """5) Anchor / 关键术语 / 新词处理：锚点与三类判据输出相同。"""
    a = golden["matrix"]["pure"]
    for key, rec in a.items():
        if not key.startswith("q"):
            continue
        for f in ("find_anchors", "extract_hard_entities",
                  "extract_model_phrases", "find_unknown_terms_fakedf",
                  "find_out_of_corpus_fakedf", "find_novel_spans_fakedf",
                  "strip_leading_filler"):
            assert post["pure"][key][f] == rec[f], "%s.%s" % (key, f)


def test_06_abstain_decisions_unchanged(golden, post):
    """拒答两档 reason 与判据代码逐项相同。"""
    a = golden["matrix"]["pure"]
    for key, rec in a.items():
        if not key.startswith("q"):
            continue
        for f in ("should_abstain_no_probe", "assess_evidence_no_probe",
                  "assess_evidence_fakedf"):
            assert post["pure"][key][f] == rec[f], "%s.%s" % (key, f)


def test_07_real_library_retrieval_unchanged(golden, post):
    """6) 结果组装与引用信息：真实库检索的 chunk_id/分数/引用逐项相同。"""
    if not golden["matrix"]["real"].get("available"):
        pytest.skip("真实教学资产库不可用，跳过真实库层对照")
    _assert_no_diff(golden, post, "real")


def test_08_real_library_returned_actual_hits(golden, post):
    """语义断言：真实库层必须真的命中（不是"两边都是空"才相等）。"""
    if not post["real"].get("available"):
        pytest.skip("真实教学资产库不可用")
    hits = 0
    for key, rec in post["real"].items():
        if not key.endswith("q00") and ":q0" not in key:
            continue
        if isinstance(rec, dict) and rec.get("citations"):
            hits += 1
    assert hits > 0, "真实库检索没有任何命中，对照失去意义"


def test_09_authorization_filtering_unchanged(golden, post):
    """权限过滤：窄 scope 的结果必须是宽 scope 的子集。"""
    if not post["real"].get("available"):
        pytest.skip("真实教学资产库不可用")
    sf = post["real"]["scope_filter"]
    assert "error" not in sf
    assert sf["narrow_subset_of_wide"] is True


def test_10_top_k_behavior_unchanged(golden, post):
    """top_k：加大 k 不改变已命中项的相对顺序（前缀稳定）。"""
    if not post["real"].get("available"):
        pytest.skip("真实教学资产库不可用")
    tk = post["real"]["top_k"]
    assert "error" not in tk
    assert tk["prefix_stable"] is True


# ---------------------------------------------------------------------------
# 结构断言：逻辑确实搬走了，而不是复制
# ---------------------------------------------------------------------------
def test_11_structure_was_actually_split():
    import ast
    import inspect
    from textwrap import dedent

    from src.rag import retrieval as RET
    from src.rag.query_units import entities as ENT
    from src.rag.query_units import fts_expr as FTS
    from src.rag.query_units import fusion as FUS
    from src.rag.query_units import query_norm as QN

    def body_lines(fn):
        src = dedent(inspect.getsource(fn))
        tree = ast.parse(src)
        node = tree.body[0]
        body = node.body
        if (body and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)):
            body = body[1:]      # 去掉 docstring
        return [ast.dump(st) for st in body]

    # 公开函数只剩一层转发（不是第二份算法实现）
    assert len(body_lines(RET.dedupe_candidates)) == 1
    assert len(body_lines(RET.fuse_candidates)) == 1
    assert len(body_lines(RET.extract_hard_entities)) == 1

    # 真实现落在子模块里
    assert len(body_lines(FUS.dedupe_candidates)) > 5
    assert len(body_lines(ENT.extract_hard_entities)) >= 3
    assert len(body_lines(QN.find_anchors)) > 3

    # 文件规模确实下降
    assert os.path.getsize(RET.__file__) < 90000


def test_12_no_duplicate_implementation_left():
    """retrieval.py 里不得再出现被判据层独占的算法片段。"""
    src = open(RET_FILE(), encoding="utf-8").read()
    for marker in ("by_chunk[", "dup_groups[", "unknown[i] = True",
                   "scored.sort(key=lambda x: (-x[0], x[1]))"):
        assert marker not in src, "算法仍在 retrieval.py: " + marker


def RET_FILE():
    from src.rag import retrieval as RET
    return RET.__file__
