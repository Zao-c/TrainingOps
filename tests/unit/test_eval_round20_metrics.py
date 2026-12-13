# -*- coding: utf-8 -*-
"""Round-20 7 项指标口径单测（用构造数据验证分子/分母，含历史 bug 回归）。

为什么需要这些测试：
  首版实现里有两个「代码不报错、数字看起来正常但其实是假的」bug：
    * 整体完成率恒为 1.0（误拒分支忘了置 all_ok=False）
    * 引用准确率恒为 1.0（answered 与 evidence_hit 用了同一个量）
  这两条在这里都写成回归用例。
"""
from __future__ import annotations

import importlib.util
import os
import sys

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, REPO)


def _load_module():
    path = os.path.join(REPO, 'scripts', 'eval_round20.py')
    spec = importlib.util.spec_from_file_location('eval_round20', path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


M = _load_module()


def _ps(id_, case, subs):
    """构造一条 per_sample 记录。subs: [(sub_id, answerable, answered, hit)]"""
    return {
        'id': id_, 'query': 'q', 'course_code': 'ELEC', 'case': case,
        'n_subs': len(subs), 'n_detected': 1,
        'matched_pairs': [], 'unmatched_annotated': [],
        'sub_results': [
            {'sub_id': sid, 'expected_answerable': ans,
             'answered': answered, 'evidence_hit': hit, 'n_citations': 1}
            for sid, ans, answered, hit in subs],
        'n_citations': 1, 'latency_ms': 1.0,
    }


def test_all_correct_sample_completes():
    ps = [_ps('A', 'all', [('S1', True, True, True), ('S2', True, True, True)])]
    m = M.compute_metrics(ps)
    assert m['overall_completion_rate'] == 1.0
    assert m['answerable_correct_rate'] == 1.0
    assert m['citation_accuracy'] == 1.0


def test_false_reject_breaks_completion():
    """回归 Bug 1：误拒的样本不能被算作整体完成。"""
    ps = [_ps('B', 'all', [('S1', True, True, True), ('S2', True, False, False)])]
    m = M.compute_metrics(ps)
    assert m['answerable_false_reject_num'] == 1
    assert m['overall_completion_rate'] == 0.0, 'false reject must break completion'


def test_citation_accuracy_not_trivially_one():
    """回归 Bug 2：answered 与 evidence_hit 必须独立，引用准确率不得恒为 1。"""
    ps = [_ps('C', 'all', [('S1', True, True, True), ('S2', True, True, False)])]
    m = M.compute_metrics(ps)
    assert m['citation_accuracy_num'] == 1
    assert m['citation_accuracy_den'] == 2
    assert abs(m['citation_accuracy'] - 0.5) < 1e-9, 'citation accuracy must not be 1.0'


def test_noanswer_false_answer_counted():
    ps = [_ps('D', 'none', [('S1', False, True, False), ('S2', False, False, False)])]
    m = M.compute_metrics(ps)
    assert m['noanswer_false_answer_num'] == 1
    assert m['noanswer_false_answer_den'] == 2
    assert abs(m['noanswer_false_answer_rate'] - 0.5) < 1e-9
    assert m['overall_completion_rate'] == 0.0


def test_partial_case_mixed():
    """part 类：一个答对一个该拒拒答 -> 整体完成。"""
    ps = [_ps('E', 'part', [('S1', True, True, True), ('S2', False, False, False)])]
    m = M.compute_metrics(ps)
    assert m['overall_completion_rate'] == 1.0
    assert m['answerable_correct_rate'] == 1.0
    assert m['noanswer_false_answer_rate'] == 0.0


def test_denominators_differ_between_metrics():
    """指标 3 与指标 6 的分母不同，必须分别正确。"""
    ps = [_ps('F', 'part', [
        ('S1', True, True, True),    # 应答且答对
        ('S2', True, False, False),  # 应答却拒答
        ('S3', False, True, False),  # 该拒答却作答
    ])]
    m = M.compute_metrics(ps)
    # 指标 3 分母 = 应答的子问题总数 = 2（S1、S2）
    assert m['answerable_correct_den'] == 2
    # 指标 6 分母 = **已作答的有答案子问题数** = 1（只有 S1）。
    # 说明：无答案子问题没有"正确证据"可指，误答已由指标 4 单独惩罚，
    # 因此不进入引用准确率的分母。这与指标 3 的分母（应答数 2）不同。
    assert m['citation_accuracy_den'] == 1
    assert m['answerable_false_reject_num'] == 1
    assert m['noanswer_false_answer_num'] == 1


def test_metrics_by_case_splits_correctly():
    ps = [
        _ps('G1', 'all', [('S1', True, True, True)]),
        _ps('G2', 'none', [('S1', False, True, False)]),
    ]
    by = M.metrics_by_case(ps)
    assert by['all']['overall_completion_rate'] == 1.0
    assert by['none']['overall_completion_rate'] == 0.0


def test_jaccard_and_match_detected():
    assert M.jaccard('时序电路分析', '时序电路分析') == 1.0
    assert M.jaccard('', 'x') == 0.0
    annotated = [{'sub_id': 'S1', 'sub_query': '时序电路分析要写哪几种方程'},
                 {'sub_id': 'S2', 'sub_query': '同步级联有哪两种接法'}]
    detected = ['时序电路分析要写哪几种方程']
    pairs, un_a = M.match_detected(detected, annotated)
    assert len(pairs) == 1
    assert pairs[0]['sub_id'] == 'S1'
    assert un_a == [1]


def test_get_splitter_available():
    # v2 用真实拆分器；不可用时应返回 None 而不是伪造
    sp = M.get_splitter()
    assert sp is None or callable(sp)
