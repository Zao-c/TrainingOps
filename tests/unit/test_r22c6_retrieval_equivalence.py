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
        if k not in a or k not in b or json.dumps(a[k], sort_keys=True) != json.dumps(b[k], sort_keys=True):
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
# 独立行为断言
# ---------------------------------------------------------------------------
def test_03_multipath_and_fusion_unchanged(post):
    """融合默认值、错误输入和结果排序。"""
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


def test_04_dedupe_unchanged(post):
    """同页去重与同文合并的独立语义检查。"""
    # 融合输出已按 chunk 去重，因此"同页重复/同文合并"要用专用场景验证。
    d = post["fusion"]["dedupe_dedicated"]
    assert d["by_chunk_dropped"] >= 1, "同页重复必须被去掉"
    assert d["by_content_merged"] >= 1, "同文副本必须被合并"
    reps = d["representatives"]
    assert len(reps) == 4, "去重后应剩 4 个代表（跨课程/空内容不合并）"
    assert sorted(r["doc_id"] for r in reps) == ["x2", "x3", "x4", "x5"]


def test_08_real_library_returned_actual_hits(post):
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


def test_09_authorization_filtering_unchanged(post):
    """权限过滤：窄 scope 的结果必须是宽 scope 的子集。"""
    if not post["real"].get("available"):
        pytest.skip("真实教学资产库不可用")
    sf = post["real"]["scope_filter"]
    assert "error" not in sf
    assert sf["narrow_subset_of_wide"] is True


def test_10_top_k_behavior_unchanged(post):
    """top_k：加大 k 不改变已命中项的相对顺序（前缀稳定）。"""
    if not post["real"].get("available"):
        pytest.skip("真实教学资产库不可用")
    tk = post["real"]["top_k"]
    assert "error" not in tk
    assert tk["prefix_stable"] is True
