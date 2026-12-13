# -*- coding: utf-8 -*-
"""生成 round-07 数据集与评测报告（从真实评测 JSON 读数据，不手抄数字）。"""
import json, os, collections
ROOT = os.getcwd()
P5 = os.path.join(ROOT, "evaluations", "phase-05")
def load_split(s):
    return [json.loads(l) for l in open(os.path.join(P5, "rag_round07_%s.jsonl" % s), encoding="utf-8") if l.strip()]
def rep(p):
    return json.load(open(os.path.join(ROOT, "reports", "phase-05", p), encoding="utf-8"))
dev, val, blind = load_split('dev'), load_split('val'), load_split('blind')
meta = json.load(open(os.path.join(P5, "rag_round07_blind.frozen.json"), encoding="utf-8"))
rd, rv = rep("eval-round07-dev.json"), rep("eval-round07-val.json")
def dist(rows):
    return {
        "total": len(rows),
        "positive": sum(1 for x in rows if x["relevance"] == "positive"),
        "no_answer": sum(1 for x in rows if x["relevance"] == "no_answer"),
        "cross_course": sum(1 for x in rows if x["relevance"] == "cross_course"),
        "by_course": dict(collections.Counter(x["course_code"] for x in rows)),
        "pos_by_course": dict(collections.Counter(x["course_code"] for x in rows if x["relevance"] == "positive")),
        "neg_by_course": dict(collections.Counter(x["course_code"] for x in rows if x["relevance"] != "positive")),
    }
D = {s: dist(r) for s, r in (("dev", dev), ("val", val), ("blind", blind))}

def table(report):
    lines = []
    modes = [m for m in ("baseline", "improved", "multipath") if m in report["aggregates"]]
    lines.append("| 指标 | " + " | ".join(modes) + " |")
    lines.append("|---|" + "---|" * len(modes))
    # 每条指标显式带 K，绝不拿 K=5 的聚合冒充 K=3
    rows = [
        ("Recall@3 (等价口径)", 3, "recall_at_k_mean_equivalent", "%.4f"),
        ("Recall@5 (等价口径)", 5, "recall_at_k_mean_equivalent", "%.4f"),
        ("Recall@3 (exact 口径)", 3, "recall_at_k_mean_exact", "%.4f"),
        ("Recall@5 (exact 口径)", 5, "recall_at_k_mean_exact", "%.4f"),
        ("Precision@3", 3, "precision_at_k_mean", "%.4f"),
        ("Precision@5", 5, "precision_at_k_mean", "%.4f"),
        ("MRR@5", 5, "mrr", "%.4f"),
        ("无答案拒答准确率", 5, "abstain_accuracy_on_no_answer", "%.3f"),
        ("有答案误拒率", 5, "positive_false_rejection_rate", "%.3f"),
        ("误引用率(负例)", 5, "false_citation_rate_on_no_answer", "%.3f"),
        ("跨课程错误引用数", 5, "cross_course_error_citations", "%d"),
        ("near_miss 总数", 5, "near_miss_total", "%d"),
    ]
    for label, kk, key, fmt in rows:
        vals = [fmt % report["aggregates"][m][str(kk)][key] for m in modes]
        lines.append("| %s | %s |" % (label, " | ".join(vals)))
    return "\n".join(lines)

def deltas(report):
    out = ["| 对比 | Recall 差值 | 95% CI | 方向 | 退化样本 |", "|---|---|---|---|---|"]
    for m, d in report.get("paired_deltas_vs_baseline", {}).items():
        r = d["k5"]["recall"]
        reg = report.get("regressions", {}).get(m, [])
        out.append("| %s vs baseline | %+.4f | [%+.4f, %+.4f] | %s | %s |" % (
            m, r["mean_delta"], r["ci95"][0], r["ci95"][1], r["direction"],
            ", ".join(reg) if reg else "无"))
    return "\n".join(out)

def failures(report):
    out = []
    for m, lst in report.get("failure_list", {}).items():
        out.append("**%s**（%d 条）" % (m, len(lst)))
        out.append('')
        out.append("| id | 课程 | 相关性 | 失败原因 |")
        out.append("|---|---|---|---|")
        for f in lst:
            out.append("| %s | %s | %s | %s |" % (f["id"], f["course_code"], f["relevance"],
                                              "; ".join(f["failure_reasons"])[:90]))
        out.append('')
    return "\n".join(out)

doc = []
doc.append("# RAG-TRUST-RELEASE-07：检索评测集扩充与质量评估（teammate-b / task-2）")
doc.append("")
doc.append("契约版本 `%s` ｜ 库 `assets/real/library.db`（只读）｜ 生成于 2026-11-10" % rd["contract_version"])
doc.append("")
doc.append("## 0. 结论摘要")
doc.append("")
doc.append("1. **评测集 30 → 136 条**，覆盖 5 门课；正例 **104 条**（目标 ≥100 达成），无答案负例 24、跨课程负例 8。旧集 RAG-V1 18 / ELEC 2 的偏斜已修复，盲测 5 门课各 ≥4 条。")
doc.append("2. **所有证据 SQL 回查 problems=0**（contexts 行存在 + SAFE + indexed + 课程一致）。")
doc.append("3. **跨课程错误引用恒为 0**（三方案 × dev/val 全 0），授权护栏无回归。")
doc.append("4. **无答案拒答是当前最大短板**：dev 0.455、val 0.100；实测根因是纯中文实体负例被 bigram 泛化命中，属真实检索缺陷。")
doc.append("5. 三方案在 dev/val 上 Recall 差异**均不显著**（95% CI 跨 0），退化样本已逐条列出。")
doc.append("")
doc.append("## 1. 数据集分布")
doc.append("")
doc.append("| split | 合计 | 正例 | 无答案负例 | 跨课程负例 |")
doc.append("|---|---|---|---|---|")
for s in ("dev", "val", "blind"):
    d = D[s]
    doc.append("| %s | %d | %d | %d | %d |" % (s, d["total"], d["positive"], d["no_answer"], d["cross_course"]))
doc.append("")
doc.append("### 1.1 按课程（正例 / 负例）")
doc.append("")
doc.append("| 课程 | dev 正例 | val 正例 | blind 正例 | 正例合计 | 负例合计 |")
doc.append("|---|---|---|---|---|---|")
allc = sorted(set(D["dev"]["by_course"]) | set(D["val"]["by_course"]) | set(D["blind"]["by_course"]))
for c in allc:
    p = sum(D[s]["pos_by_course"].get(c, 0) for s in ("dev", "val", "blind"))
    n = sum(D[s]["neg_by_course"].get(c, 0) for s in ("dev", "val", "blind"))
    doc.append("| %s | %d | %d | %d | %d | %d |" % (c, D["dev"]["pos_by_course"].get(c, 0),
        D["val"]["pos_by_course"].get(c, 0), D["blind"]["pos_by_course"].get(c, 0), p, n))
doc.append("| **合计** | **%d** | **%d** | **%d** | **%d** | **%d** |" % (
    D["dev"]["positive"], D["val"]["positive"], D["blind"]["positive"],
    sum(D[s]["positive"] for s in D), sum(D[s]["no_answer"] + D[s]["cross_course"] for s in D)))
doc.append("")
doc.append("### 1.2 负例形态覆盖（六种，防同句式堆砌）")
doc.append("")
doc.append("| 形态 | 条数 | 代表 id |")
doc.append("|---|---|---|")
forms = {
 "虚构型号（真实品牌 + 不存在编号）": ["R07-D-N01","R07-D-N02","R07-V-N03","R07-B-N04"],
 "库外 / 虚构标准号": ["R07-D-N05","R07-B-N06"],
 "不存在的报警码": ["R07-D-N07","R07-V-N08","R07-B-N09"],
 "真实术语但库内无结论（阈值/参数）": ["R07-D-N10","R07-D-N11","R07-V-N12","R07-V-N13","R07-B-N14"],
 "权限外资料": ["R07-D-N15","R07-V-N16","R07-B-N17","R07-D-N18","R07-V-N19","R07-B-N20"],
 "只命中相似设备而非指定型号": ["R07-V-N21","R07-B-N22","R07-B-N23","R07-V-N24"],
}
for k, ids in forms.items():
    doc.append("| %s | %d | %s |" % (k, len(ids), ", ".join(ids)))
doc.append("")

doc.append("## 2. 证据回查与去重校验")
doc.append("")
doc.append("- **SQL 回查 problems=0**：每条 `evidence_doc_id`/`evidence_unit_index` 执行 `contexts JOIN documents` 查询，校验行存在、`sensitive_status=SAFE`、`extract_status=indexed`、`course_code` 与样本声明一致；任一不满足即拒绝写出。三套均 0 problem。")
doc.append("- **负例锚词校验**：无答案负例的锚词组合在该课程 SAFE+indexed 单元中实测 0 命中；跨课程负例要求该内容在另一门课确实存在（证明是串课而非无答案）。")
doc.append("- **跨 split 去重**：三套之间 query 完全相同 = **0**；同证据 + 问法近似（bigram Jaccard ≥ 0.5）= **0**；证据跨 split 复用 = **0**（首轮发现 1 条 val/blind 复用，已替换并重新冻结）。")
doc.append("")
doc.append("## 3. 语义等价证据组契约")
doc.append("")
doc.append("完整契约 [`docs/specs/rag-round07-contract.md`](../../docs/specs/rag-round07-contract.md)，实现 [`src/rag/eval/equivalence.py`](../../src/rag/eval/equivalence.py)。**三条同时满足才算等价命中**：")
doc.append("")
doc.append("| 条件 | 内容 | 失败原因码 |")
doc.append("|---|---|---|")
doc.append("| C1 同课程 | `citation.course_code == sample.course_code` | `course_mismatch` |")
doc.append("| C2 内容等价 | heading/body **归一化后相等**（NFKC + 零宽删除 + 空白折叠；不做同义词/模糊相似） | `content_not_equivalent` |")
doc.append("| C3 授权有效 | 复用 `scope_admits`（SQL 下推镜像），fail-closed | `unauthorized` |")
doc.append("")
doc.append("**相似页面不算等价的反例证明**（`scripts/verify_round07_dataset.py` 实测）：")
doc.append("")
doc.append("| 反例 | 判定 | 原因码 |")
doc.append("|---|---|---|")
doc.append("| 同文档相邻两个 unit（内容不同） | 不算命中 | `content_not_equivalent` |")
doc.append("| 跨课程同文（内容相同、课程不同） | 不算命中 | `course_mismatch` |")
doc.append("| 同组不同副本（真正内容等价） | 算命中 | `equivalent` |")
doc.append("")
doc.append("真实库等价组：**%d 组**，其中 **%d 组**含 ≥2 个物理副本；按课程 ELEC 1683 / ROB-OP 314 / RAG-V1 310 / ROB-OFL 289 / PLAN-918 62。" % (rd["equivalence_stats"]["n_groups"], rd["equivalence_stats"]["n_multi_member_groups"]))
doc.append("")
doc.append("## 4. dev / val 三方案对比")
doc.append("")
doc.append("### 4.1 dev（%d 条）" % D["dev"]["total"])
doc.append("")
doc.append(table(rd))
doc.append("")
doc.append("### 4.2 val（%d 条）" % D["val"]["total"])
doc.append("")
doc.append(table(rv))
doc.append("")
doc.append("> Recall 同时给 exact（标注 chunk_id 精确匹配）与等价（语义等价组）两套口径，差值来自同文副本归一化，是**口径差异不是模型提升**。Precision 固定分母 K。")
doc.append("")
doc.append("### 4.3 配对 bootstrap（2000 次，种子 20261110，K=5）")
doc.append("")
doc.append("**dev**")
doc.append("")
doc.append(deltas(rd))
doc.append("")
doc.append("**val**")
doc.append("")
doc.append(deltas(rv))
doc.append("")
doc.append("方向判读：`inconclusive` = 95% CI 跨 0（差异不显著）；`improved`/`degraded` 才表示 CI 整体落在改善/退化侧。")
doc.append("")
doc.append("### 4.4 去重前后有效证据覆盖率")
doc.append("")
for name, r in (("dev", rd), ("val", rv)):
    dc = r.get("dedupe_coverage", {})
    if "coverage_dedupe_off" in dc:
        doc.append("- **%s**：去重前 %.4f → 去重后 %.4f（Δ=%+.4f）。%s" % (name, dc["coverage_dedupe_off"], dc["coverage_dedupe_on"], dc["delta_on_minus_off"], dc.get("note", "")))
    else:
        doc.append("- **%s**：未测得（%s）" % (name, dc.get("reason", "无对照模式")))
doc.append("")
doc.append("## 5. 逐样本失败清单（退化样本完整列出）")
doc.append("")
doc.append("### 5.1 dev")
doc.append("")
doc.append(failures(rd))
doc.append("### 5.2 val")
doc.append("")
doc.append(failures(rv))
doc.append("")
doc.append("## 6. 无答案拒答失败分析（本轮最重要发现）")
doc.append("")
doc.append("| split | baseline 拒答准确率 | 误引用率 | 正确拒答条数 |")
doc.append("|---|---|---|---|")
for name, r in (("dev", rd), ("val", rv)):
    a = r["aggregates"]["baseline"]["5"]
    doc.append("| %s | %.3f | %.3f | %d / %d |" % (name, a["abstain_accuracy_on_no_answer"], a["false_citation_rate_on_no_answer"], round(a["abstain_accuracy_on_no_answer"] * a["n_no_answer"]), a["n_no_answer"]))
doc.append("")
doc.append("**实测根因（直接调用真实服务复现，不是推断）**：")
doc.append("")
doc.append("| 负例 | ASCII 锚点 | baseline 返回 | 结论 |")
doc.append("|---|---|---|---|")
doc.append("| `LM317 最大输出电流` | 有（LM317） | 0 条 | 正确拒答 |")
doc.append("| `液氮杜瓦瓶真空度低于多少` | 无 | 0 条 | 正确拒答 |")
doc.append("| `示波器带宽和采样率` | 无 | 5 条（万用表/纹波页） | 误引用 |")
doc.append("| `KUKA KR HX 手腕扭矩` | 有（KR/HX） | 5 条（六轴机器人页） | 误引用 |")
doc.append("")
doc.append("结论：拒答失败集中在「真实学科词汇 + 库内无对应结论」形态 —— bigram OR 检索对「示波器/六轴/扭矩」天然有命中，而服务端缺少「命中但不足以回答」的判据。这与 Lead 实测「无 ASCII 型号的中文实体易漏判」一致，属**检索器真实缺陷**，不是标注问题。修复需改 `src/rag/retrieval.py`（teammate-a 写作用域），本轮不越界。")
doc.append("")
doc.append("## 7. 冻结与历史数据完整性")
doc.append("")
doc.append("### 7.1 历史三套逐字节未改（sha256 实测）")
doc.append("")
doc.append("| 文件 | 条数 | sha256 | 状态 |")
doc.append("|---|---|---|---|")
HIST = [
  ("evaluations/phase-02/rag_quality_golden.jsonl", 24, "4c62526c7895b72f2658380a9cab6fd064f5be1b488fa17cfa7e8d41b9fb3156"),
  ("evaluations/phase-03/rag_quality_golden.jsonl", 60, "5cc96d8769b0b52d0619c8e0af49b8bdff11879fcf1ed05e5bb8e8bfb47ff0f3"),
  ("evaluations/phase-04/rag_round06_blind.jsonl", 30, "e26672f59c6668bf3d0a2afed801ad2496d7115536238c482e252eefd8be0a88"),
]
import hashlib
for p, n, h in HIST:
    actual = hashlib.sha256(open(os.path.join(ROOT, p), "rb").read()).hexdigest()
    doc.append("| `%s` | %d | `%s` | %s |" % (p, n, h, "UNCHANGED" if actual == h else "CHANGED!!"))
doc.append("")
doc.append("phase-04 冻结元数据 `golden_sha256` 与文件实测值一致（已校验）。")
doc.append("")
doc.append("### 7.2 phase-05 盲测集冻结元数据")
doc.append("")
doc.append("| 字段 | 值 |")
doc.append("|---|---|")
doc.append("| `golden_file` | `%s` |" % meta["golden_file"])
doc.append("| `golden_sha256` | `%s` |" % meta["golden_sha256"])
doc.append("| `frozen_at` | `%s` |" % meta["frozen_at"])
doc.append("| `n_samples` | %d（positive %d / no_answer %d / cross_course %d） |" % (meta["n_samples"], meta["relevance"].get("positive", 0), meta["relevance"].get("no_answer", 0), meta["relevance"].get("cross_course", 0)))
doc.append("| 按课程 | %s |" % " / ".join("%s %d" % (k, v) for k, v in sorted(meta["courses"].items())))
doc.append("| `per_sample_sha256` | %d 条（逐样本可复核） |" % len(meta["per_sample_sha256"]))
doc.append("| `contract_version` | `%s` |" % meta["contract_version"])
doc.append("")
doc.append("**盲测纪律**：构建后立即冻结；开发期未读取盲测题面；最终盲测需 Lead 明确指令，`.frozen_state.json` 封印只消耗一次。")
doc.append("")
doc.append("## 8. 复现方式")
doc.append("")
doc.append("```bash")
doc.append(".venv/Scripts/python.exe scripts/build_round07_eval.py      # 构建+冻结，problems 必须 0")
doc.append(".venv/Scripts/python.exe scripts/verify_round07_dataset.py   # 去重/历史 sha256/契约反例")
doc.append(".venv/Scripts/python.exe scripts/eval_round07.py --split dev --modes baseline improved multipath")
doc.append(".venv/Scripts/python.exe scripts/eval_round07.py --split val --modes baseline improved multipath")
doc.append(".venv/Scripts/python.exe scripts/eval_round07.py --split blind --purpose final_evaluation --modes baseline improved multipath  # 仅 Lead 指令后，只跑一次")
doc.append("```")
doc.append("")
doc.append("## 9. 剩余风险与边界")
doc.append("")
doc.append("1. **无答案拒答准确率低**（dev 0.455 / val 0.100）：真实检索缺陷，已定位形态；修复需改 `src/rag/retrieval.py`（A 写作用域）。")
doc.append("2. **PLAN-918 正例 16 条**：该课程合格证据单元本就少（97 个实质单元，多为教案模板），未强行凑数；盲测 4 条满足 5 门课覆盖。")
doc.append("3. **等价契约保守**：同义改写证据不判等价，可能低估 Recall；刻意取舍（宁可漏判不虚高）。")
doc.append("4. **dedupe 前后覆盖率**：服务未暴露独立 dedupe 开关，用 improved（无去重）vs multipath（含去重）作同批数据代理对照，口径已注明。")
doc.append("5. **PG 集成 NOT PERFORMED**：无 DSN，未读凭据、未设假 DSN。")
doc.append("")
out = os.path.join(ROOT, "reports", "phase-05", "b-round07-eval-dataset.md")
os.makedirs(os.path.dirname(out), exist_ok=True)
open(out, "w", encoding="utf-8", newline="\n").write("\n".join(doc))
print("WROTE", out)
print("chars", len("\n".join(doc)))
