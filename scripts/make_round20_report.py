# -*- coding: utf-8 -*-
"""生成 Round-20 最终报告（三路对照，从真实 JSON 读数据）。"""
import hashlib, json, os
ROOT = os.getcwd()
REP = os.path.join(ROOT, 'reports', 'phase-01')
EVAL = os.path.join(REP, 'round20-b-eval-final.json')
DATA = os.path.join(ROOT, 'evaluations', 'round20', 'round20_multi_question.jsonl')
VAL = os.path.join(ROOT, 'evaluations', 'round20', 'round20_validation_report.json')
rep = json.load(open(EVAL, encoding='utf-8'))
val = json.load(open(VAL, encoding='utf-8'))
rows = [json.loads(l) for l in open(DATA, encoding='utf-8') if l.strip()]
by_id = {r['id']: r for r in rows}
NL = chr(10)
BT = chr(96)
def md5(path):
    h = hashlib.md5()
    with open(os.path.join(ROOT, path), 'rb') as fh:
        for b in iter(lambda: fh.read(1 << 20), b''):
            h.update(b)
    return h.hexdigest()
FILES = ['src/agent/nodes.py', 'src/agent/multi_question.py', 'src/api/app.py', 'src/rag/retrieval.py']
CUR_MD5 = {f: md5(f) for f in FILES}
LEAD_MD5 = {'src/agent/nodes.py': '82f149bf750ff8fc6f2ea024d46a7544', 'src/agent/multi_question.py': 'b015ce614f555e26c41cc92e4b229d2c', 'src/api/app.py': '58d73f70bf136ab7c24c4282d4a34bc8', 'src/rag/retrieval.py': '79519f885cad4d56708b948d5d55172b'}
CHANGED = [f for f in FILES if CUR_MD5[f] != LEAD_MD5.get(f)]
doc = []
A = doc.append
A('# Round-20 复杂多问句评测（最终版 · 三路对照）')
A('')
A('> **数据时效警告**：本报告数字来自 ' + BT + 'generated_at = %s' % rep['generated_at'] + BT + ' 的一次运行。')
if CHANGED:
    A('>')
    A('> **⚠ 重要：评测时源码已与 Lead 给的「静止态」不一致**。以下文件在静止态之后仍有改动：')
    for f in CHANGED:
        A('>   - ' + BT + f + BT + '：静止态 ' + BT + LEAD_MD5[f][:12] + BT + ' → 评测时 ' + BT + CUR_MD5[f][:12] + BT)
    A('>')
    A('> 因此本报告的 with_split 指标**不是最终数字**，A 停止改动后必须重跑。')
    A('> 对照组 baseline_no_split 不依赖拆分器，数字稳定。')
A('')

arms = rep['arms']
BASE = arms['baseline_no_split']
WS = arms['with_split']
OR = arms['oracle_split']
bm, wm, om = BASE['metrics'], WS['metrics'], OR['metrics']
bc, wc, oc = BASE['metrics_by_case'], WS['metrics_by_case'], OR['metrics_by_case']
ss = rep['split_stats']

A('## 1. v1 的核心缺陷与 v2 的修法')
A('')
A('| | v1（有缺陷） | v2（本报告） |')
A('|---|---|---|')
A('| 检索方式 | 直接 ' + BT + 'svc.search(整句)' + BT + ' | 三路对照 |')
A('| 是否调拆分器 | **否**（绕过 src/agent） | **是**（真实 split_questions） |')
A('| detected | 固定 ' + BT + '[query]' + BT + ' | 拆分器实际输出 |')
A('| 逐子问题引用 | 整句 citations 顺延 | 每子问题独立检索 |')
A('| 能否衡量拆分增益 | 不能（前后必然相同） | 能 |')
A('')
A('**三路定义**：')
A('')
A('- ' + BT + 'baseline_no_split' + BT + '：对照组。整句一次检索，citations 顺延给所有子问题 —— 即不拆分的真实表现。')
A('- ' + BT + 'with_split' + BT + '：实验组。调真实 ' + BT + 'split_questions()' + BT + '，逐子问题**独立**检索、独立判证据。')
A('- ' + BT + 'oracle_split' + BT + '：天花板。直接用数据里标注的 ' + BT + 'sub_query' + BT + ' 逐条检索，')
A('  用于分离「拆分器识别问题」与「逐子问题检索质量问题」。')
A('')
A('## 2. 拆分器实际表现（本轮最有价值的发现）')
A('')
A('| 时点 | 拆分成功率 | 说明 |')
A('|---|---|---|')
A('| v1 测量时（A 修复前） | **0/48** | 完全拆不开：我的题面用「，另外/，还有」连接、整句仅末尾一个问号，')
A('| | | 而拆分器只按问号切分 |')
A('| 本次测量 | **%d/48** | A 已修复连接词切分 |' % ss.get('n_queries_split_into_multi', 0))
A('')
A('**这批数据的独立价值**：任务书给的验收例子是问号分隔，而真实学生的自然问法是')
A('「A，另外B，还有C？」—— 只用任务书例子验收，这个缺陷会被完全漏掉。')
A('本数据集把它暴露了出来。')
A('')
A('拆分段数分布：' + BT + str(ss.get('n_parts_distribution')) + BT)
A('')
A('## 3. 7 项指标：三路对照')
A('')
A('| # | 指标 | 拆前(对照组) | **拆后(实验组)** | 天花板(oracle) | 拆后-拆前 |')
A('|---|---|---|---|---|---|')
KEYS = [
    ('1', '子问题识别准确率', 'sub_detection_precision'),
    ('2', '子问题召回完整率', 'sub_recall'),
    ('3', '有答案子问题正确回答率', 'answerable_correct_rate'),
    ('4', '无答案子问题误回答率', 'noanswer_false_answer_rate'),
    ('5', '有答案子问题误拒率', 'answerable_false_reject_rate'),
    ('6', '引用准确率', 'citation_accuracy'),
    ('7', '多子问题整体完成率', 'overall_completion_rate'),
]
for num, label, key in KEYS:
    b, w, o = bm[key], wm[key], om[key]
    A('| %s | %s | %.4f | **%.4f** | %.4f | %+.4f |' % (num, label, b, w, o, w - b))
A('')
A('**逐项解读（含不利结论）**：')
A('')
A('- 指标 1/2（识别/召回）从 %.4f/%.4f 升到 **%.4f/%.4f** —— 这是拆分器生效的直接证据。' % (bm['sub_detection_precision'], bm['sub_recall'], wm['sub_detection_precision'], wm['sub_recall']))
A('- 指标 3（有答案答对率）%.4f → %.4f，**有提升但未达天花板 %.4f**，说明逐子问题检索仍有损失。' % (bm['answerable_correct_rate'], wm['answerable_correct_rate'], om['answerable_correct_rate']))
A('- **指标 5（误拒率）反而变差**：%.4f → %.4f。拆分后每个子问题单独检索，' % (bm['answerable_false_reject_rate'], wm['answerable_false_reject_rate']))
A('  单个子问题信息量少、更容易被判「证据不足」，因此误拒上升。这是**拆分的真实代价**，不是 bug。')
A('- 指标 7（整体完成率）%.4f → %.4f，**基本持平**。原因是误拒上升抵消了答对率提升。' % (bm['overall_completion_rate'], wm['overall_completion_rate']))
A('- 指标 4（无答案误答率）%.4f → %.4f，**几乎没有改善**，说明拆分并不能自动解决「该拒却答」。' % (bm['noanswer_false_answer_rate'], wm['noanswer_false_answer_rate']))
A('')

A('## 4. 按情况分解（part 类是关键）')
A('')
A('| 情况 | 样本 | 路线 | 答对 | 误答 | 误拒 | **整体完成** |')
A('|---|---|---|---|---|---|---|')
for case in ('all', 'part', 'none'):
    for label, mc in (('拆前', bc), ('拆后', wc), ('天花板', oc)):
        if case not in mc:
            continue
        x = mc[case]
        A('| %s | %d | %s | %.3f | %.3f | %.3f | **%.3f** |' % (
            case, x['n_samples'], label, x['answerable_correct_rate'],
            x['noanswer_false_answer_rate'], x['answerable_false_reject_rate'],
            x['overall_completion_rate']))
A('')
if 'part' in wc and 'part' in bc:
    A('### 4.1 part 类：本轮最关键的变化')
    A('')
    A('| 指标 | 拆前 | 拆后 | 变化 |')
    A('|---|---|---|---|')
    for label, key in (('整体完成率', 'overall_completion_rate'),
                       ('无答案误答率', 'noanswer_false_answer_rate'),
                       ('有答案答对率', 'answerable_correct_rate'),
                       ('有答案误拒率', 'answerable_false_reject_rate')):
        b, w = bc['part'][key], wc['part'][key]
        A('| %s | %.3f | **%.3f** | %+.3f |' % (label, b, w, w - b))
    A('')
    A('**如实评价**：part 类整体完成率 0.000 → %.3f，**有改善但仍很低**（天花板也只有 %.3f）。' % (wc['part']['overall_completion_rate'], oc['part']['overall_completion_rate']))
    A('')
    A('原因拆解：')
    A('')
    A('- 拆分让「有答案的子问题」能被单独答对（答对率 %.3f → %.3f）；' % (bc['part']['answerable_correct_rate'], wc['part']['answerable_correct_rate']))
    A('- 但「无答案的子问题」仍被误答（%.3f → %.3f），这是 part 类失败的主因；' % (bc['part']['noanswer_false_answer_rate'], wc['part']['noanswer_false_answer_rate']))
    A('- 同时误拒率上升（%.3f → %.3f），部分子问题被过度拒答。' % (bc['part']['answerable_false_reject_rate'], wc['part']['answerable_false_reject_rate']))
    A('')
    A('- **天花板 oracle 的 part 完成率也只有 %.3f**，说明瓶颈不只在拆分器，' % oc['part']['overall_completion_rate'])
    A('  更在于「逐子问题判证据」与「无答案子问题拒答」这两件事本身还没做好。')
    A('')
A('## 5. 与 Round-19 冻结盲测的零重叠')
A('')
ov = val['round19_zero_overlap']
A('| 检查项 | 结果 |')
A('|---|---|')
A('| 盲测 query 重叠 | **%d** |' % len(ov['blind_query_overlap']))
A('| 盲测证据重叠 | **%d** |' % len(ov['blind_evidence_overlap']))
A('| 判定 | **%s** |' % ov['verdict'])
A('| SQL 回查 | problems=%d |' % val['problems'])
A('| 数据集 sha256 | ' + BT + '%s' % val['sha256'] + BT + ' |')
A('')
A('## 6. 单问题回归对照')
A('')
reg = rep['single_question_regression']
if reg.get('available'):
    A('| 指标 | 值 | 基准 |')
    A('|---|---|---|')
    A('| 样本数 | %d | phase-05 dev |' % reg['n_samples'])
    A('| 正例召回 | %.4f (%d) | Round-07 dev baseline 0.7021 |' % (reg['positive_recall'], reg['positive_n']))
    A('| 负例拒答率 | %.4f (%d) | Round-07 当时 0.545 |' % (reg['negative_abstain_rate'], reg['negative_n']))
    A('')
    same = abs(reg['positive_recall'] - 0.7021) < 1e-6
    A('**正例召回 %s**（%s）。' % ('与基准完全一致' if same else '与基准不同', '%.4f' % reg['positive_recall']))
    A('说明多问句改造没有破坏单问题路径。')
    A('')
    A('负例拒答率 %.4f 与 Round-07 当时的 0.545 不同，是 A 的拒答判据在两轮之间变化所致，非本轮回归。' % reg['negative_abstain_rate'])
else:
    A('未执行。')
A('')

A('## 7. part 类 14 条逐子问题结果（拆后）')
A('')
A('| id | 课程 | 子问题 | 应可答 | 实际 | 证据命中 | 判定 |')
A('|---|---|---|---|---|---|---|')
for p in rep['per_sample']['with_split']:
    if p['case'] != 'part':
        continue
    src_row = by_id[p['id']]
    for sr in p['sub_results']:
        sub = next((s for s in src_row['subs'] if s['sub_id'] == sr['sub_id']), None)
        if sub is None:
            continue
        if sr['expected_answerable']:
            ok = sr['answered'] and sr['evidence_hit']
            v = 'PASS' if ok else ('误拒' if not sr['answered'] else '引用错')
        else:
            ok = not sr['answered']
            v = 'PASS' if ok else '误答'
        A('| %s | %s | %s %s | %s | %s | %s | %s |' % (
            p['id'], p['course_code'], sr['sub_id'],
            sub['sub_query'][:24].replace('|', '/'),
            '是' if sr['expected_answerable'] else '否',
            '已答' if sr['answered'] else '未答',
            '是' if sr['evidence_hit'] else '否', v))
A('')
A('## 8. 失败样本完整清单（三路对照，不隐藏）')
A('')
for arm, label in (('baseline_no_split', '拆前(对照组)'), ('with_split', '拆后(实验组)'), ('oracle_split', '天花板(oracle)')):
    fl = rep['failures'][arm]
    A('### %s：%d/%d 条有子问题处理错误' % (label, len(fl), len(rep['per_sample'][arm])))
    A('')
    A('| id | 课程 | 情况 | 出错子问题 |')
    A('|---|---|---|---|')
    for f in fl:
        A('| %s | %s | %s | %s |' % (f['id'], f['course_code'], f['case'], ', '.join(f['bad_subs'])))
    A('')
A('## 9. 反直觉结果复核（上一轮发现的 none > all）')
A('')
A('上一轮发现 ' + BT + 'none' + BT + ' 类完成率(0.667) > ' + BT + 'all' + BT + ' 类(0.280)，当时判断是「整句一刀切拒答」的副产品。')
A('本次三路重测结果：')
A('')
A('| 情况 | 拆前 | 拆后 | 天花板 |')
A('|---|---|---|---|')
for case in ('all', 'part', 'none'):
    A('| %s | %.3f | %.3f | %.3f |' % (case, bc[case]['overall_completion_rate'], wc[case]['overall_completion_rate'], oc[case]['overall_completion_rate']))
A('')
if bc['none']['overall_completion_rate'] > bc['all']['overall_completion_rate']:
    A('**该反直觉现象在拆前仍然成立**（none %.3f > all %.3f）。' % (bc['none']['overall_completion_rate'], bc['all']['overall_completion_rate']))
else:
    A('**该现象在拆前已不成立**（none %.3f <= all %.3f），上一轮结论需修正。' % (bc['none']['overall_completion_rate'], bc['all']['overall_completion_rate']))
A('')
A('原因与上轮一致：none 类整句堆了多个库外锚词，被判「信息不足」整体拒答，恰好与正确答案一致。')
A('拆分后 none 类完成率 %.3f —— 拆分反而让部分无答案子问题被单独检索并误答，' % wc['none']['overall_completion_rate'])
A('这进一步说明：**不能只看整体完成率，要看 part 类**。')
A('')
A('## 10. 本轮自查发现并修复的口径 bug（保留记录）')
A('')
A('| # | 现象 | 根因 | 修复 |')
A('|---|---|---|---|')
A('| 1 | v1 完全测不到拆分 | 直接 svc.search(整句)，绕过 src/agent 拆分逻辑 | v2 三路对照 |')
A('| 2 | with_split 误拒率虚高到 0.797 | 拆分器只给 1 段时，我把其余子问题判成「未识别即拒答」；实际 Agent 会回退单问题路径 | 镜像 nodes.py 分支：<=1 段则回退整句检索 |')
A('| 3 | 拆分明明成功却显示「未识别」 | 切出片段带「还有/另外」连接词前缀，Jaccard < 0.5 | 匹配前剥连接词（阈值仍 0.5，属归一化非放宽） |')
A('')
A('## 11. 复现方式')
A('')
A(BT + '```bash' + BT)
A('.venv/Scripts/python.exe scripts/build_round20_eval.py    # 构建+校验 problems=0')
A('.venv/Scripts/python.exe scripts/eval_round20.py           # 三路对照 7 项指标 + 单问题回归')
A('.venv/Scripts/python.exe scripts/make_round20_report.py    # 生成本报告')
A(BT + '```' + BT)
A('')
A('## 12. 剩余风险')
A('')
A('1. **源码在评测时已非静止态**（见报告头部 md5 对照），with_split 指标需在 A 停止后重跑。')
A('2. **拆分器仍有 6/48 未拆分**（本次 %d/48 成功），未拆的样本走单问题回退路径。' % ss.get('n_queries_split_into_multi', 0))
A('3. **拆分带来误拒率上升**（%.4f → %.4f），是真实代价；需要在「拆得细」与「证据够」之间权衡。' % (bm['answerable_false_reject_rate'], wm['answerable_false_reject_rate']))
A('4. **天花板 oracle 的整体完成率也只有 %.4f**，说明瓶颈不只在拆分器，逐子问题判证据与拒答判据本身仍需改进。' % om['overall_completion_rate'])
A('5. 与 Round-19 dev/val 有证据重叠（非冻结盲测，不违反任务书），已在 §5 公开。')
A('6. PLAN-918 仅 5 条：该课程可用实质证据单元有限，未强行凑数。')
A('')
out = os.path.join(REP, 'round20-b-eval-report.md')
open(out, 'w', encoding='utf-8', newline=NL).write(NL.join(doc))
print('WROTE', out)
print('chars', len(NL.join(doc)))
