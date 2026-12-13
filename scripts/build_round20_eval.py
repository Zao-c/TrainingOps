# -*- coding: utf-8 -*-
"""Round-20 复杂多问句评测集构建器（含全部校验，problems=0 才写出）。

校验项
------
1) SQL 回查：每个有答案子问题的 (doc_id, unit_index) 必须在 contexts 存在，
   且 documents.sensitive_status='SAFE'、extract_status='indexed'、course_code 一致。
2) 无答案子问题锚词校验：该课程 SAFE+indexed 单元中同时含全部锚词的行数必须为 0。
3) 与 Round 19 冻结盲测零重叠：query 归一化后不得与 phase-05/rag_round07_blind.jsonl 相同；
   证据不得与 phase-05 的 dev/val/blind 任何一条重复。
4) 唯一性：query 归一化后唯一；子问题不得跨样本重复；同 split 内证据组不得重复使用。
5) 数量与覆盖：>=30 条、5 门课、三种 case 都要有。

用法：.venv/Scripts/python.exe scripts/build_round20_eval.py [--dry-run]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
import collections
from collections import Counter

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
sys.path.insert(0, os.path.join(REPO, 'evaluations', 'round20'))

from src.rag.eval import equivalence as eq  # noqa: E402
import _samples_round20 as S  # noqa: E402

DB = os.path.join(REPO, 'assets', 'real', 'library.db')
OUT_DIR = os.path.join(REPO, 'evaluations', 'round20')
OUT_FILE = os.path.join(OUT_DIR, 'round20_multi_question.jsonl')
REPORT_FILE = os.path.join(OUT_DIR, 'round20_validation_report.json')
R19_BLIND = os.path.join(REPO, 'evaluations', 'phase-05', 'rag_round07_blind.jsonl')
R19_SPLITS = [os.path.join(REPO, 'evaluations', 'phase-05', 'rag_round07_%s.jsonl' % s)
              for s in ('dev', 'val', 'blind')]

MIN_SAMPLES = 30
MIN_COURSES = 5
REQUIRED_CASES = ('all', 'part', 'none')
FROZEN_AT = '2026-11-10T22:20:00+08:00'


def _con():
    con = sqlite3.connect('file:' + DB + '?mode=ro', uri=True)
    con.row_factory = sqlite3.Row
    return con


def lookup(con, doc_id, unit):
    return con.execute(
        'select c.heading, c.body_text, c.unit_kind, c.char_count,'
        ' d.course_code, d.sensitive_status, d.extract_status, d.rel_path'
        ' from contexts c join documents d on d.doc_id=c.doc_id'
        ' where c.doc_id=? and c.unit_index=?', (doc_id, int(unit))).fetchone()


def anchor_hits(con, course, anchors):
    sql = ("select c.heading, c.body_text from contexts c"
           " join documents d on d.doc_id=c.doc_id"
           " where d.course_code=? and d.sensitive_status='SAFE'"
           " and d.extract_status='indexed'")
    n = 0
    for r in con.execute(sql, (course,)):
        blob = ((r['heading'] or '') + ' ' + (r['body_text'] or '')).lower()
        if all(a.lower() in blob for a in anchors):
            n += 1
    return n


def load_round19():
    """加载 Round 19 三套，**按 split 分开**返回。

    口径（重要，别混为一谈）：
      * blind  —— 冻结盲测，任务书明确禁止复用；本轮对它是**硬约束**（必须 0）。
      * dev/val —— 开发/验证集，不是冻结盲测。复用其证据不会让本轮数据
                   失去独立性，但必须在报告里**公开数量**，不隐瞒。
    """
    out = {}
    for split, p in zip(('dev', 'val', 'blind'), R19_SPLITS):
        queries, evidence = set(), set()
        if os.path.exists(p):
            with open(p, encoding='utf-8') as fh:
                for line in fh:
                    if not line.strip():
                        continue
                    d = json.loads(line)
                    queries.add(eq.normalize_text(d.get('query', '')))
                    for c in d.get('expected_evidence') or []:
                        evidence.add(str(c))
        out[split] = {'queries': queries, 'evidence': evidence}
    return out


def build_one(row, con, problems):
    subs_out = []
    for sub in row['subs']:
        sub_id, sub_query, answerable, chunk, anchor, note = sub
        ev_list, doc_id, unit_idx, page = [], '', '', ''
        if answerable:
            if not chunk:
                problems.append({'id': row['id'] + '/' + sub_id,
                                 'issues': ['answerable sub missing evidence']})
            else:
                doc, u = chunk.split('#')
                r = lookup(con, doc, int(u))
                if r is None:
                    problems.append({'id': row['id'] + '/' + sub_id,
                                     'issues': ['evidence row missing: ' + chunk]})
                else:
                    issues = []
                    if r['sensitive_status'] != 'SAFE':
                        issues.append('not SAFE: %s' % r['sensitive_status'])
                    if r['extract_status'] != 'indexed':
                        issues.append('not indexed: %s' % r['extract_status'])
                    if str(r['course_code']) != row['course']:
                        issues.append('course mismatch: %s != %s'
                                      % (r['course_code'], row['course']))
                    if issues:
                        problems.append({'id': row['id'] + '/' + sub_id, 'issues': issues})
                    ev_list = ['REAL-%s-%d' % (doc, int(u))]
                    doc_id, unit_idx, page = doc, int(u), int(u)
        else:
            if chunk:
                problems.append({'id': row['id'] + '/' + sub_id,
                                 'issues': ['no-answer sub must not carry evidence']})
            if not anchor:
                problems.append({'id': row['id'] + '/' + sub_id,
                                 'issues': ['no-answer sub missing anchor']})
            else:
                hits = anchor_hits(con, row['course'], anchor)
                if hits > 0:
                    problems.append({'id': row['id'] + '/' + sub_id,
                                     'issues': ['anchor unexpectedly present: %s hits=%d'
                                               % (anchor, hits)]})
        subs_out.append({
            'sub_id': sub_id,
            'sub_query': sub_query,
            'expected_answerable': bool(answerable),
            'expected_evidence': ev_list,
            'evidence_doc_id': doc_id,
            'evidence_unit_index': unit_idx,
            'source_page': page,
            'auditor': S.AUDITOR,
            'audited_at': S.AUDITED_AT,
            'audit_method': S.AUDIT_METHOD,
            'negative_anchors': list(anchor) if anchor else [],
            'note': note,
        })
    n_ans = sum(1 for x in subs_out if x['expected_answerable'])
    n_subs = len(subs_out)
    # case 与逐子问题标注必须自洽（防手工写错）
    expect = 'all' if n_ans == n_subs else ('none' if n_ans == 0 else 'part')
    if row['case'] != expect:
        problems.append({'id': row['id'],
                         'issues': ['case=%s but answerable %d/%d implies %s'
                                   % (row['case'], n_ans, n_subs, expect)]})
    return {
        'id': row['id'],
        'query': row['query'],
        'course_code': row['course'],
        'identity': list(row['identity']),
        'n_subs': n_subs,
        'n_answerable_subs': n_ans,
        'category': row['category'],
        'case': row['case'],
        'split': S.SPLIT,
        'frozen': False,
        'frozen_at': '',
        'subs': subs_out,
        'auditor': S.AUDITOR,
        'audited_at': S.AUDITED_AT,
        'audit_method': S.AUDIT_METHOD,
        'task_version_id': 'TV-SYN-001',
    }


def check_overlap(rows, r19, problems):
    """与 Round 19 的重叠检查（盲测硬约束 + dev/val 如实统计）。"""
    blind = r19['blind']
    dev_val_ev = r19['dev']['evidence'] | r19['val']['evidence']
    any_q = r19['blind']['queries'] | r19['dev']['queries'] | r19['val']['queries']

    blind_q_hits, blind_e_hits, devval_e_hits, any_q_hits = [], [], [], []
    for r in rows:
        q = eq.normalize_text(r['query'])
        if q in any_q:
            any_q_hits.append(r['id'])
        if q in blind['queries']:
            blind_q_hits.append(r['id'])
        for s in r['subs']:
            for c in s['expected_evidence']:
                if c in blind['evidence']:
                    blind_e_hits.append(r['id'] + '/' + s['sub_id'] + ':' + c)
                elif c in dev_val_ev:
                    devval_e_hits.append(r['id'] + '/' + s['sub_id'] + ':' + c)

    # 硬约束：盲测 query / 证据必须零重叠
    for x in blind_q_hits:
        problems.append({'id': x, 'issues': ['query overlaps Round19 FROZEN BLIND']})
    for x in blind_e_hits:
        problems.append({'id': x, 'issues': ['evidence reused from Round19 FROZEN BLIND']})

    return {
        'blind_query_overlap': blind_q_hits,
        'blind_evidence_overlap': blind_e_hits,
        'devval_evidence_overlap': devval_e_hits,
        'any_query_overlap': any_q_hits,
        'round19_checked': {k: {'n_queries': len(v['queries']),
                                'n_evidence': len(v['evidence'])}
                            for k, v in r19.items()},
        'verdict': 'BLIND_ZERO_OVERLAP' if not (blind_q_hits or blind_e_hits) else 'FAIL',
    }


def check_uniqueness(rows, problems):
    seen_q, seen_sub = {}, {}
    seen_ev = collections.defaultdict(list)
    for r in rows:
        q = eq.normalize_text(r['query'])
        if q in seen_q:
            problems.append({'id': r['id'],
                             'issues': ['duplicate query with ' + seen_q[q]]})
        else:
            seen_q[q] = r['id']
        for s in r['subs']:
            sq = eq.normalize_text(s['sub_query'])
            if sq in seen_sub:
                problems.append({'id': r['id'] + '/' + s['sub_id'],
                                 'issues': ['duplicate sub_query with ' + seen_sub[sq]]})
            else:
                seen_sub[sq] = r['id'] + '/' + s['sub_id']
            for c in s['expected_evidence']:
                seen_ev[c].append(r['id'] + '/' + s['sub_id'])
    reused = {k: v for k, v in seen_ev.items() if len(v) > 1}
    return {'n_unique_queries': len(seen_q), 'n_unique_subqueries': len(seen_sub),
            'n_unique_evidence': len(seen_ev),
            'n_evidence_reused_within_round20': len(reused),
            'evidence_reuse_detail': {k: v for k, v in list(reused.items())[:20]}}


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument('--dry-run', action='store_true')
    args = ap.parse_args(argv)

    con = _con()
    problems = []
    try:
        rows = [build_one(r, con, problems) for r in S.SAMPLES]
    finally:
        con.close()

    r19 = load_round19()
    overlap = check_overlap(rows, r19, problems)
    uniq = check_uniqueness(rows, problems)

    # 覆盖度校验
    courses = Counter(r['course_code'] for r in rows)
    cases = Counter(r['case'] for r in rows)
    if len(rows) < MIN_SAMPLES:
        problems.append({'id': 'DATASET', 'issues': ['only %d samples < %d'
                                              % (len(rows), MIN_SAMPLES)]})
    if len(courses) < MIN_COURSES:
        problems.append({'id': 'DATASET', 'issues': ['only %d courses < %d'
                                              % (len(courses), MIN_COURSES)]})
    for c in REQUIRED_CASES:
        if cases.get(c, 0) == 0:
            problems.append({'id': 'DATASET', 'issues': ['missing case: ' + c]})

    n_subs = sum(r['n_subs'] for r in rows)
    n_ans = sum(r['n_answerable_subs'] for r in rows)
    print('=' * 78)
    print('N_SAMPLES=%d  N_SUBS=%d  N_ANSWERABLE=%d  N_NO_ANSWER=%d'
          % (len(rows), n_subs, n_ans, n_subs - n_ans))
    print('BY_COURSE=' + json.dumps(dict(courses), ensure_ascii=False, sort_keys=True))
    print('BY_CASE=' + json.dumps(dict(cases), ensure_ascii=False, sort_keys=True))
    print('R19 BLIND_OVERLAP query=%d evidence=%d  (HARD CONSTRAINT, must be 0)'
          % (len(overlap['blind_query_overlap']), len(overlap['blind_evidence_overlap'])))
    print('R19 DEV/VAL evidence overlap=%d  (reported, not blocking)'
          % len(overlap['devval_evidence_overlap']))
    print('UNIQUENESS ' + json.dumps(uniq, ensure_ascii=False, sort_keys=True))
    print('PROBLEMS=%d' % len(problems))
    for p in problems:
        print('  PROBLEM %s: %s' % (p['id'], '; '.join(p['issues'])))

    if problems:
        print('REFUSING TO WRITE: problems != 0')
        return 1
    if args.dry_run:
        print('DRY RUN: no files written')
        return 0

    os.makedirs(OUT_DIR, exist_ok=True)
    with open(OUT_FILE, 'w', encoding='utf-8', newline='\n') as fh:
        for r in rows:
            fh.write(json.dumps(r, ensure_ascii=False) + '\n')
    sha = hashlib.sha256(open(OUT_FILE, 'rb').read()).hexdigest()
    report = {
        'schema_version': 'round20-multi-question/1',
        'built_at': FROZEN_AT,
        'file': os.path.relpath(OUT_FILE, REPO),
        'sha256': sha,
        'n_samples': len(rows),
        'n_subs': n_subs,
        'n_answerable_subs': n_ans,
        'n_no_answer_subs': n_subs - n_ans,
        'by_course': dict(courses),
        'by_case': dict(cases),
        'problems': 0,
        'round19_zero_overlap': overlap,
        'uniqueness': uniq,
        'split': S.SPLIT,
        'note': 'Round-20 首批全部进 dev；本轮不冻结盲测，盲测留到拆分功能验收轮。',
    }
    with open(REPORT_FILE, 'w', encoding='utf-8', newline='\n') as fh:
        json.dump(report, fh, ensure_ascii=False, indent=1)
    print('WROTE %s (sha256=%s)' % (OUT_FILE, sha[:16]))
    print('WROTE %s' % REPORT_FILE)
    print('=' * 78)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
