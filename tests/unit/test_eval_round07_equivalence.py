# -*- coding: utf-8 -*-
"""RAG-TRUST-RELEASE-07：语义等价证据组契约 + 评测集完整性单测。

覆盖（每条都对应一个可复核的失败模式，不做形式化断言）：
  1. 归一化边界：只做 NFKC/零宽/空白，不做同义词与模糊相似
  2. 相似页面不算等价（同文档相邻 unit / 标题前缀相同）
  3. 跨课程同文不算等价（C1 硬性）
  4. 越权引用不算等价（C3 fail-closed）
  5. Recall 不得 > 1（按证据组覆盖计数，不按 citation 条数）
  6. 数据集字段完整 + 正例必须有证据 + 负例必须无证据
  7. 历史三套逐字节未改（sha256 固定值）
  8. 盲测集 frozen 元数据与文件 sha256 一致
"""
from __future__ import annotations

import hashlib
import json
import os
import sys

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, REPO)

from src.rag.eval import equivalence as eq  # noqa: E402

P5 = os.path.join(REPO, 'evaluations', 'phase-05')
DB = os.path.join(REPO, 'assets', 'real', 'library.db')


def _db_available():
    return os.path.exists(DB)


def _load(split):
    path = os.path.join(P5, 'rag_round07_%s.jsonl' % split)
    with open(path, encoding='utf-8') as fh:
        return [json.loads(l) for l in fh if l.strip()]


# ---------------------------------------------------------------- 归一化
def test_normalize_collapses_whitespace_and_zerowidth():
    assert eq.normalize_text('  a\u3000b  ') == 'a b'
    assert eq.normalize_text('a\u200bb') == 'ab'
    assert eq.normalize_text(None) == ''


def test_normalize_does_not_do_synonyms_or_punct():
    # 刻意保守：同义词不归一、标点不删除 -> 两者必须不相等
    assert eq.normalize_text('限流电阻') != eq.normalize_text('保护电阻')
    assert eq.normalize_text('电压,电流') != eq.normalize_text('电压电流')


def test_normalize_nfkc_folds_fullwidth():
    assert eq.normalize_text('ＩＲＢ２６００') == 'IRB2600'


def test_group_key_same_content_same_key():
    k1 = eq.evidence_group_key('ELEC', 'H', 'B')
    k2 = eq.evidence_group_key('ELEC', ' H ', 'B  ')
    assert k1 == k2


def test_group_key_differs_by_course():
    # 同文不同课程必须不同组（C1 的硬性要求）
    assert eq.evidence_group_key('ELEC', 'H', 'B') != eq.evidence_group_key('RAG-V1', 'H', 'B')


def test_group_key_differs_by_one_char():
    assert eq.evidence_group_key('ELEC', 'H', '约0.5~0.8V') != eq.evidence_group_key('ELEC', 'H', '约0.6~0.9V')


# ------------------------------------------------- 相似页面不算等价（真库）
@pytest.mark.skipif(not _db_available(), reason='real library db not present')
def test_similar_page_is_not_equivalent():
    """同文档相邻两个 unit（内容不同）必须判 content_not_equivalent。"""
    from src.contracts import Role, TrustedContext
    from src.rag.eval import runner

    groups = eq.load_evidence_groups(DB)
    grants = runner.read_grants(DB)
    scope = runner.build_scope(grants, ['C1-SYN'])

    by_doc = {}
    for g in groups.values():
        for m in g.members:
            by_doc.setdefault(m.doc_id, []).append((m.unit_index, g))
    checked = 0
    for doc, lst in by_doc.items():
        lst.sort()
        for i in range(len(lst) - 1):
            u1, g1 = lst[i]
            u2, g2 = lst[i + 1]
            if u2 != u1 + 1 or g1.key == g2.key:
                continue
            m1, m2 = g1.members[0], g2.members[0]
            sample = {'course_code': m1.course_code,
                      'expected_evidence': ['REAL-%s-%d' % (m1.doc_id, m1.unit_index)]}
            cit = {'chunk_id': 'REAL-%s-%d' % (m2.doc_id, m2.unit_index),
                   'course_code': m2.course_code}
            ok, reason = eq.is_equivalent_citation(sample, cit, scope=scope, groups=groups)
            assert not ok, 'adjacent different unit must not be equivalent'
            assert reason == 'content_not_equivalent'
            checked += 1
            if checked >= 5:
                return
    assert checked > 0, 'no adjacent-unit pair found to check'


@pytest.mark.skipif(not _db_available(), reason='real library db not present')
def test_cross_course_same_content_is_not_equivalent():
    """同文不同课程必须判 course_mismatch（内容再像也不算）。"""
    from src.rag.eval import runner

    groups = eq.load_evidence_groups(DB)
    grants = runner.read_grants(DB)
    scope = runner.build_scope(grants, ['C1-SYN'])
    sig = {}
    for g in groups.values():
        sig.setdefault((g.heading_norm, g.body_norm), []).append(g)
    for _, gs in sig.items():
        courses = {g.course_code for g in gs}
        if len(courses) < 2:
            continue
        g1 = gs[0]
        g2 = next(g for g in gs if g.course_code != g1.course_code)
        m1, m2 = g1.members[0], g2.members[0]
        sample = {'course_code': m1.course_code,
                  'expected_evidence': ['REAL-%s-%d' % (m1.doc_id, m1.unit_index)]}
        cit = {'chunk_id': 'REAL-%s-%d' % (m2.doc_id, m2.unit_index),
               'course_code': m2.course_code}
        ok, reason = eq.is_equivalent_citation(sample, cit, scope=scope, groups=groups)
        assert not ok
        assert reason == 'course_mismatch'
        return
    pytest.skip('no cross-course duplicate content found')


@pytest.mark.skipif(not _db_available(), reason='real library db not present')
def test_unauthorized_citation_is_not_equivalent():
    """越权引用必须判 unauthorized（授权护栏优先于内容相似）。"""
    groups = eq.load_evidence_groups(DB)
    empty_scope = None  # None == 无法判定 == fail closed
    sample = {'course_code': 'ELEC', 'expected_evidence': []}
    cit = {'chunk_id': 'REAL-doc_deadbeef-0', 'course_code': 'ELEC'}
    ok, reason = eq.is_equivalent_citation(sample, cit, scope=empty_scope, groups=groups)
    assert not ok
    assert reason == 'unauthorized'


@pytest.mark.skipif(not _db_available(), reason='real library db not present')
def test_true_equivalent_copy_is_hit():
    """同一等价组的另一份副本必须判 equivalent（否则契约等于没生效）。"""
    from src.rag.eval import runner

    groups = eq.load_evidence_groups(DB)
    grants = runner.read_grants(DB)
    scope = runner.build_scope(grants, ['C1-SYN'])
    for g in groups.values():
        if g.size < 2 or len({m.doc_id for m in g.members}) < 2:
            continue
        m1, m2 = g.members[0], g.members[1]
        sample = {'course_code': m1.course_code,
                  'expected_evidence': ['REAL-%s-%d' % (m1.doc_id, m1.unit_index)]}
        cit = {'chunk_id': 'REAL-%s-%d' % (m2.doc_id, m2.unit_index),
               'course_code': m2.course_code}
        ok, reason = eq.is_equivalent_citation(sample, cit, scope=scope, groups=groups)
        assert ok, 'true content-equivalent copy must be a hit'
        assert reason == 'equivalent'
        return
    pytest.skip('no multi-copy group found')


# ------------------------------------------------------------ Recall 上限
@pytest.mark.skipif(not _db_available(), reason='real library db not present')
def test_equivalent_recall_never_exceeds_one():
    """多条同文副本同时命中时 Recall 必须 <= 1.0（按组覆盖计数）。"""
    from src.rag.eval import runner

    groups = eq.load_evidence_groups(DB)
    grants = runner.read_grants(DB)
    scope = runner.build_scope(grants, ['C1-SYN'])
    # 找一个多成员组，把组内全部副本都当 citation 返回
    for g in groups.values():
        if g.size < 2:
            continue
        sample = {'course_code': g.course_code,
                  'expected_evidence': [g.chunk_ids[0]]}
        citations = [{'chunk_id': cid, 'course_code': g.course_code}
                     for cid in g.chunk_ids]
        m = eq.match_citations(sample, citations, 5, scope=scope, groups=groups)
        assert m['equivalent_recall'] <= 1.0, 'recall must not exceed 1.0'
        assert m['equivalent_recall'] == 1.0
        assert m['exact_recall'] <= 1.0
        return
    pytest.skip('no multi-member group found')


# --------------------------------------------------------- 数据集完整性
REQUIRED_FIELDS = ('id', 'query', 'course_code', 'identity', 'expected_evidence',
                   'evidence_doc_id', 'evidence_unit_index', 'source_page',
                   'relevance', 'auditor', 'audited_at', 'audit_method',
                   'frozen', 'split')


@pytest.mark.parametrize('split', ['dev', 'val', 'blind'])
def test_dataset_has_required_fields(split):
    rows = _load(split)
    assert rows, 'dataset must not be empty'
    for s in rows:
        for f in REQUIRED_FIELDS:
            assert f in s, '%s missing %s' % (s.get('id'), f)
        assert s['split'] == split


@pytest.mark.parametrize('split', ['dev', 'val', 'blind'])
def test_positive_samples_have_evidence_and_negatives_do_not(split):
    for s in _load(split):
        if s['relevance'] == 'positive':
            assert s['expected_evidence'], '%s positive without evidence' % s['id']
            assert s['evidence_doc_id'], '%s missing evidence_doc_id' % s['id']
            assert s['evidence_unit_index'] != '', '%s missing unit index' % s['id']
            for cid in s['expected_evidence']:
                assert cid.startswith('REAL-doc_')
        else:
            assert not s['expected_evidence'], '%s negative has evidence' % s['id']


def test_positive_count_target_met():
    """任务书要求正例 >= 100 条（覆盖 5 门课）。"""
    total = 0
    courses = set()
    for split in ('dev', 'val', 'blind'):
        for s in _load(split):
            if s['relevance'] == 'positive':
                total += 1
                courses.add(s['course_code'])
    assert total >= 100, 'positive samples %d < 100' % total
    assert len(courses) == 5, 'courses covered: %s' % sorted(courses)


def test_no_duplicate_queries_across_splits():
    """禁止改写同一问题凑数：三套之间 query 归一化后不得重复。"""
    seen = {}
    for split in ('dev', 'val', 'blind'):
        for s in _load(split):
            q = eq.normalize_text(s['query'])
            assert q not in seen, 'duplicate query: %s (%s) vs %s' % (
                s['id'], split, seen[q])
            seen[q] = split + ':' + s['id']


def test_no_evidence_reused_across_splits():
    """同一证据不得跨 split 复用（会让盲测失真）。"""
    ev = {}
    for split in ('dev', 'val', 'blind'):
        for s in _load(split):
            for cid in s.get('expected_evidence') or []:
                assert cid not in ev, 'evidence %s reused: %s vs %s' % (
                    cid, split, ev[cid])
                ev[cid] = split


# ------------------------------------------------- 历史数据 / 冻结完整性
HISTORICAL_SHA256 = {
    'evaluations/phase-02/rag_quality_golden.jsonl':
        '4c62526c7895b72f2658380a9cab6fd064f5be1b488fa17cfa7e8d41b9fb3156',
    'evaluations/phase-03/rag_quality_golden.jsonl':
        '5cc96d8769b0b52d0619c8e0af49b8bdff11879fcf1ed05e5bb8e8bfb47ff0f3',
    'evaluations/phase-04/rag_round06_blind.jsonl':
        'e26672f59c6668bf3d0a2afed801ad2496d7115536238c482e252eefd8be0a88',
}


@pytest.mark.parametrize('rel,expect', sorted(HISTORICAL_SHA256.items()))
def test_historical_datasets_unchanged(rel, expect):
    """历史三套必须逐字节未改（sha256 固定值比对）。"""
    path = os.path.join(REPO, rel)
    if not os.path.exists(path):
        pytest.skip('historical dataset absent: ' + rel)
    h = hashlib.sha256(open(path, 'rb').read()).hexdigest()
    assert h == expect, 'historical dataset modified: ' + rel


def test_blind_frozen_meta_matches_file():
    """盲测集冻结元数据的 sha256 必须与文件实测一致。"""
    meta_path = os.path.join(P5, 'rag_round07_blind.frozen.json')
    if not os.path.exists(meta_path):
        pytest.skip('blind frozen meta absent')
    meta = json.load(open(meta_path, encoding='utf-8'))
    blind_path = os.path.join(P5, 'rag_round07_blind.jsonl')
    actual = hashlib.sha256(open(blind_path, 'rb').read()).hexdigest()
    assert meta['golden_sha256'] == actual
    assert meta['frozen'] is True
    assert meta['frozen_at']
    assert len(meta['per_sample_sha256']) == meta['n_samples']


def test_blind_samples_are_marked_frozen():
    for s in _load('blind'):
        assert s['frozen'] is True, '%s not frozen' % s['id']
        assert s['frozen_at'], '%s missing frozen_at' % s['id']


def test_dev_val_samples_are_not_frozen():
    for split in ('dev', 'val'):
        for s in _load(split):
            assert s['frozen'] is False, '%s should not be frozen' % s['id']


def test_eval_script_exposes_required_modes():
    """评测脚本必须覆盖三方案与配对 bootstrap 口径常量。"""
    sys.path.insert(0, os.path.join(REPO, 'scripts'))
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        'eval_round07', os.path.join(REPO, 'scripts', 'eval_round07.py'))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert set(mod.MODES) == {'baseline', 'improved', 'multipath'}
    assert mod.BOOT_N == 2000
    assert mod.BOOT_SEED == 20261110
    assert set(mod.K_VALUES) == {3, 5}
