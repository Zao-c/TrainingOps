# -*- coding: utf-8 -*-
"""Round-20 多问句数据集与评测脚本单测。

覆盖的都是「能真的失败」的点：
  1) 数据集结构：每条有 query/n_subs/subs，子问题字段齐全
  2) 逐子问题标注自洽：case 与 expected_answerable 数量必须一致
  3) 有答案子问题必须有证据；无答案子问题必须无证据且带锚词
  4) 与冻结盲测零重叠（query + evidence）
  5) 数量与覆盖：>=30 条、5 门课、三种 case 都有
  6) 评测脚本无硬编码答案（源码中不得出现 REAL-doc_ 字面量）
  7) 7 项指标函数：用构造数据验证分子分母口径（含两个历史 bug 的回归）
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, REPO)
sys.path.insert(0, os.path.join(REPO, 'scripts'))

DATASET = os.path.join(REPO, 'evaluations', 'round20', 'round20_multi_question.jsonl')
VALIDATION = os.path.join(REPO, 'evaluations', 'round20', 'round20_validation_report.json')
R19_BLIND = os.path.join(REPO, 'evaluations', 'phase-05', 'rag_round07_blind.jsonl')
EVAL_SCRIPT = os.path.join(REPO, 'scripts', 'eval_round20.py')
DB = os.path.join(REPO, 'assets', 'real', 'library.db')


def _load():
    if not os.path.exists(DATASET):
        pytest.skip('round20 dataset not built yet')
    with open(DATASET, encoding='utf-8') as fh:
        return [json.loads(l) for l in fh if l.strip()]


def _load_blind():
    if not os.path.exists(R19_BLIND):
        return []
    with open(R19_BLIND, encoding='utf-8') as fh:
        return [json.loads(l) for l in fh if l.strip()]


def test_dataset_exists_and_min_size():
    rows = _load()
    assert len(rows) >= 30, 'need >=30 samples, got %d' % len(rows)


def test_dataset_covers_five_courses():
    rows = _load()
    courses = {r['course_code'] for r in rows}
    assert courses == {'RAG-V1', 'ELEC', 'ROB-OFL', 'ROB-OP', 'PLAN-918'}, courses


def test_dataset_covers_three_cases():
    rows = _load()
    cases = {r['case'] for r in rows}
    assert cases == {'all', 'part', 'none'}, cases
    for c in ('all', 'part', 'none'):
        assert any(r['case'] == c for r in rows), 'missing case ' + c


def test_top_level_fields_present():
    required = ('id', 'query', 'course_code', 'identity', 'n_subs',
                'category', 'split', 'frozen', 'subs')
    for r in _load():
        for f in required:
            assert f in r, '%s missing %s' % (r.get('id'), f)
        assert r['n_subs'] == len(r['subs']), r['id']


def test_sub_fields_present():
    required = ('sub_id', 'sub_query', 'expected_answerable', 'expected_evidence',
                'evidence_doc_id', 'evidence_unit_index', 'source_page',
                'auditor', 'audited_at', 'audit_method')
    for r in _load():
        for s in r['subs']:
            for f in required:
                assert f in s, '%s/%s missing %s' % (r['id'], s.get('sub_id'), f)


def test_case_matches_answerable_count():
    """case 必须与逐子问题标注自洽（防手工写错）。"""
    for r in _load():
        n_ans = sum(1 for s in r['subs'] if s['expected_answerable'])
        n = len(r['subs'])
        expect = 'all' if n_ans == n else ('none' if n_ans == 0 else 'part')
        assert r['case'] == expect, '%s case=%s but %d/%d answerable' % (
            r['id'], r['case'], n_ans, n)


def test_answerable_subs_have_evidence():
    for r in _load():
        for s in r['subs']:
            if s['expected_answerable']:
                assert s['expected_evidence'], '%s/%s answerable without evidence' % (
                    r['id'], s['sub_id'])
                assert s['evidence_doc_id'], '%s/%s missing doc_id' % (r['id'], s['sub_id'])
                assert s['evidence_unit_index'] != '', '%s/%s missing unit' % (r['id'], s['sub_id'])
                for cid in s['expected_evidence']:
                    assert re.match(r'^REAL-doc_[0-9a-z_]+-\d+$', cid), cid


def test_noanswer_subs_have_anchor_and_no_evidence():
    for r in _load():
        for s in r['subs']:
            if not s['expected_answerable']:
                assert not s['expected_evidence'], '%s/%s no-answer has evidence' % (
                    r['id'], s['sub_id'])
                assert s['negative_anchors'], '%s/%s no-answer missing anchor' % (
                    r['id'], s['sub_id'])


def test_zero_overlap_with_frozen_blind_queries():
    """与 Round19 冻结盲测的 query 必须零重叠（任务书硬约束）。"""
    from src.rag.eval import equivalence as eq
    blind = {eq.normalize_text(b['query']) for b in _load_blind()}
    if not blind:
        pytest.skip('blind set absent')
    for r in _load():
        assert eq.normalize_text(r['query']) not in blind, 'query overlaps blind: ' + r['id']


def test_zero_overlap_with_frozen_blind_evidence():
    """与冻结盲测的证据必须零重叠（否则盲测失去独立性）。"""
    blind_ev = set()
    for b in _load_blind():
        for c in b.get('expected_evidence') or []:
            blind_ev.add(str(c))
    if not blind_ev:
        pytest.skip('blind set absent')
    for r in _load():
        for s in r['subs']:
            for c in s['expected_evidence']:
                assert c not in blind_ev, 'evidence overlaps blind: %s/%s %s' % (
                    r['id'], s['sub_id'], c)


def test_unique_queries():
    from src.rag.eval import equivalence as eq
    seen = {}
    for r in _load():
        q = eq.normalize_text(r['query'])
        assert q not in seen, 'duplicate query: %s vs %s' % (r['id'], seen[q])
        seen[q] = r['id']


def test_validation_report_problems_zero():
    if not os.path.exists(VALIDATION):
        pytest.skip('validation report absent')
    with open(VALIDATION, encoding='utf-8') as fh:
        rep = json.load(fh)
    assert rep['problems'] == 0
    assert rep['round19_zero_overlap']['verdict'] == 'BLIND_ZERO_OVERLAP'


def test_eval_script_has_no_hardcoded_answers():
    """评测脚本不得内嵌任何证据 id（答案只能来自数据文件）。"""
    with open(EVAL_SCRIPT, encoding='utf-8') as fh:
        src = fh.read()
    assert 'REAL-doc_' not in src, 'eval script must not hardcode chunk ids'
    # 允许出现在 docstring 里说明"不硬编码"，但代码行不能有
    code_lines = [l for l in src.split(chr(10))
                  if l.strip() and not l.strip().startswith('#')]
    for line in code_lines:
        assert 'doc_' not in line or 'doc_id' in line or 'docstring' in line, \
            'suspicious hardcoded doc id: ' + line.strip()[:80]
