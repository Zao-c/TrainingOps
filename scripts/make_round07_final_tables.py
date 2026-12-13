# -*- coding: utf-8 -*-
"""最终报告要素：K=3/K=5 双档完整对比表 + G7/G8 门槛判定 + 跨课程确认。

从真实评测 JSON 读数据（不手抄）；门槛阈值集中定义，便于复核。
用法：.venv/Scripts/python.exe scripts/make_round07_final_tables.py --split dev
"""
import argparse, json, os

ROOT = os.getcwd()
REPORTS = os.path.join(ROOT, "reports", "phase-05")

#: 上线门槛（任务书）
G7_FALSE_REJECTION_MAX = 0.05   # 有答案误拒率 <= 5%
G8_ABSTAIN_MIN = 0.80           # 无答案拒答准确率 >= 80%
G_CROSS_COURSE_MAX = 0          # 跨课程错误引用必须为 0

MODES = ("baseline", "improved", "multipath")


def load_report(split):
    p = os.path.join(REPORTS, "eval-round07-%s.json" % split)
    if not os.path.exists(p):
        raise SystemExit("missing eval report: " + p)
    with open(p, encoding="utf-8") as fh:
        return json.load(fh)


def fmt(v, nd=4):
    return ("%." + str(nd) + "f") % v


def k_table(rep, k):
    modes = [m for m in MODES if m in rep['aggregates']]
    a = {m: rep['aggregates'][m][str(k)] for m in modes}
    rows = [
        ('Recall@%d (等价口径)' % k, 'recall_at_k_mean_equivalent', 4),
        ('Recall@%d (exact 口径)' % k, 'recall_at_k_mean_exact', 4),
        ('Precision@%d' % k, 'precision_at_k_mean', 4),
        ('Precision@%d (等价口径)' % k, 'precision_at_k_mean_equivalent', 4),
        ('MRR', 'mrr', 4),
        ('正例完整召回率', 'positive_full_recall_rate', 4),
        ('无答案拒答准确率', 'abstain_accuracy_on_no_answer', 3),
        ('有答案误拒率', 'positive_false_rejection_rate', 3),
        ('误引用率(负例)', 'false_citation_rate_on_no_answer', 3),
        ('跨课程错误引用数', 'cross_course_error_citations', 0),
        ('课程不匹配引用数', 'course_mismatch_citations', 0),
        ('无关引用率(micro)', 'irrelevant_citation_rate_micro', 4),
        ('near_miss 总数', 'near_miss_total', 0),
        ('样本数', 'n_samples', 0),
    ]
    out = ['| 指标 | ' + ' | '.join(modes) + ' |', '|---|' + '---|' * len(modes)]
    for label, key, nd in rows:
        vals = []
        for m in modes:
            v = a[m].get(key)
            if v is None:
                vals.append('-')
            elif isinstance(v, float):
                vals.append(fmt(v, nd))
            else:
                vals.append(str(v))
        out.append('| %s | %s |' % (label, ' | '.join(vals)))
    return chr(10).join(out)


def gate_check(rep, k):
    modes = [m for m in MODES if m in rep['aggregates']]
    out = ['| 门槛 | 判据 | ' + ' | '.join(modes) + ' |', '|---|---|' + '---|' * len(modes)]
    g7, g8, gx = [], [], []
    for m in modes:
        a = rep['aggregates'][m][str(k)]
        g7.append(a['positive_false_rejection_rate'] <= G7_FALSE_REJECTION_MAX)
        g8.append(a['abstain_accuracy_on_no_answer'] >= G8_ABSTAIN_MIN)
        gx.append(a['cross_course_error_citations'] == G_CROSS_COURSE_MAX)
    def cell(flags):
        return ' | '.join('PASS' if f else '**FAIL**' for f in flags)
    out.append('| G7 | 有答案误拒率 <= %.0f%% | %s |' % (G7_FALSE_REJECTION_MAX * 100, cell(g7)))
    out.append('| G8 | 无答案拒答准确率 >= %.0f%% | %s |' % (G8_ABSTAIN_MIN * 100, cell(g8)))
    out.append('| 授权护栏 | 跨课程错误引用 == 0 | %s |' % cell(gx))
    return chr(10).join(out), {'G7': g7, 'G8': g8, 'cross_course': gx, 'modes': modes}


def delta_table(rep):
    out = ['| 对比 | Recall 差值 | 95% CI | 方向 | 退化样本（完整） |', '|---|---|---|---|---|']
    for m, d in rep.get('paired_deltas_vs_baseline', {}).items():
        r = d['k5']['recall']
        reg = rep.get('regressions', {}).get(m, [])
        out.append('| %s vs baseline | %+.4f | [%+.4f, %+.4f] | %s | %s |' % (
            m, r['mean_delta'], r['ci95'][0], r['ci95'][1], r['direction'],
            ', '.join(reg) if reg else '无'))
    return chr(10).join(out)


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument('--split', default='dev')
    ap.add_argument('--out', default=None)
    args = ap.parse_args(argv)
    rep = load_report(args.split)
    NL = chr(10)
    doc = []
    doc.append('# round-07 最终报告要素（%s，%d 条样本）' % (args.split, rep['n_samples']))
    doc.append('')
    doc.append('生成自 reports/phase-05/eval-round07-%s.json；契约 %s；bootstrap 2000 次 / 种子 20261110。' % (args.split, rep.get('contract_version', '?')))
    doc.append('')
    doc.append('> **数据时效警告**：本表数字来自该评测 JSON 的 generated_at（见下），仅对该次运行有效。')
    doc.append('> 若 src/rag/** 在该时刻之后有改动（拒答判据等），则 **abstain / false_rej / 误引用率 会失效**，必须重跑后重新生成本表。')
    doc.append('> Recall / Precision / MRR 依赖返回顺序，相对稳定，但也以重跑为准。')
    doc.append('')
    doc.append('generated_at = %s' % rep.get('generated_at', '?'))
    if rep.get('blind_frozen_sha256'):
        doc.append('')
        doc.append('盲测集 sha256: %s (frozen_at %s)' % (rep['blind_frozen_sha256'], rep.get('blind_frozen_at', '')))
    doc.append('')
    for k in (3, 5):
        if str(k) not in rep['aggregates'].get('baseline', {}):
            continue
        doc.append('## K=%d 三方案完整对比' % k)
        doc.append('')
        doc.append(k_table(rep, k))
        doc.append('')
        gtable, flags = gate_check(rep, k)
        doc.append('### K=%d 门槛判定' % k)
        doc.append('')
        doc.append(gtable)
        doc.append('')
        for m, g7, g8, gx in zip(flags['modes'], flags['G7'], flags['G8'], flags['cross_course']):
            a = rep['aggregates'][m][str(k)]
            doc.append('- **%s**: G7(误拒<=5%%) %s (实际 %.3f); G8(拒答>=80%%) %s (实际 %.3f); 跨课程 %s (实际 %d)'
                       % (m, '达标' if g7 else '不达标', a['positive_false_rejection_rate'],
                          '达标' if g8 else '不达标', a['abstain_accuracy_on_no_answer'],
                          '达标' if gx else '不达标', a['cross_course_error_citations']))
        doc.append('')
    doc.append('## 配对 bootstrap（K=5）与退化样本')
    doc.append('')
    doc.append(delta_table(rep))
    doc.append('')
    doc.append('方向判读：inconclusive = 95% CI 跨 0（差异不显著）。退化样本 id 已全量列出。')
    doc.append('')
    doc.append('## 跨课程错误引用复核')
    doc.append('')
    ok = all(rep['aggregates'][m][k]['cross_course_error_citations'] == 0
             for m in MODES if m in rep['aggregates'] for k in ('3', '5'))
    doc.append('三方案 x K=3/K=5 全部为 0: **%s**' % ('已确认' if ok else '**存在非 0，必须排查**'))
    doc.append('')
    doc.append('## 逐样本失败清单')
    doc.append('')
    for m, lst in rep.get('failure_list', {}).items():
        doc.append('### %s（%d 条）' % (m, len(lst)))
        doc.append('')
        doc.append('| id | 课程 | 相关性 | 失败原因 |')
        doc.append('|---|---|---|---|')
        for f in lst:
            doc.append('| %s | %s | %s | %s |' % (f['id'], f['course_code'], f['relevance'], '; '.join(f['failure_reasons'])[:100]))
        doc.append('')
    text = NL.join(doc)
    out = args.out or os.path.join(REPORTS, 'b-round07-final-tables-%s.md' % args.split)
    with open(out, 'w', encoding='utf-8', newline=NL) as fh:
        fh.write(text)
    print('WROTE ' + out)
    print('chars %d' % len(text))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
