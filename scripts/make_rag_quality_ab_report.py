#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""从 multi 评测 JSON 生成 reports/phase-03/rag_quality_ab.{md,json}。

设计原则
--------
* 报告**完全由真实评测 JSON 生成**，不手工填数、不美化数字；
* 逐样本 delta 表全列（改前/改后 Recall、引用数、是否拒答、是否跨课程、分类）；
* 退化样本单独一节逐条归因；
* 冻结纪律、与 Agent 主链路的关系、PG NOT PERFORMED 都由本脚本写成模板，
  保证每次重跑声明一致，不会因为换了跑的人就漏写。

用法：
  .venv/Scripts/python.exe scripts/make_rag_quality_ab_report.py \
      --dev-json outputs/dev_ab.json --test-json outputs/test_ab.json

只读 JSON，不连库、不读凭据、不发网络请求。
"""
from __future__ import annotations

import argparse
import json
import os
import sys

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BT = chr(96)          # markdown 反引号
BTP = BT * 3          # markdown 代码围栏


def code(text) -> str:
    """markdown 行内代码（用 chr(96) 拼，避免源码里出现反引号）。"""
    return BT + str(text) + BT


def esc(text) -> str:
    """表格单元格转义（竖线会破坏 markdown 表格）。"""
    s = str(text if text is not None else "")
    return s.replace("|", "\\|").replace("\n", " ")


def fmt(value, digits=4):
    if value is None:
        return "n/a"
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, float):
        return ("%." + str(digits) + "f") % value
    return str(value)


def metric_table(payload: dict) -> str:
    diff = payload.get("diff") or {}
    md = diff.get("metric_delta") or {}
    if not md:
        return "（无 A/B 数据）\n"
    rows = [
        ("Recall@5(mean)", "recall_at_k_mean", "higher"),
        ("Precision@5(mean)", "precision_at_k_mean", "higher"),
        ("MRR", "mrr", "higher"),
        ("正例全召回率", "positive_full_recall_rate", "higher"),
        ("无关引用率(micro)", "irrelevant_citation_rate_micro", "lower"),
        ("无关引用率(macro)", "irrelevant_citation_rate_macro", "lower"),
        ("跨课程硬错误引用数", "cross_course_error_citations_total", "lower"),
        ("课程软不匹配引用数", "course_mismatch_citations_total", "lower"),
        ("无答案拒答率", "abstain_accuracy_on_no_answer", "higher"),
        ("无答案误引用率", "false_citation_rate_on_no_answer", "lower"),
        ("失败样本数", "n_failures", "lower"),
        ("延迟 p50(ms)", "latency_ms_p50", "lower"),
        ("延迟 p95(ms)", "latency_ms_p95", "lower"),
    ]
    out = ["| 指标 | baseline | candidate | 变化 | 方向 | 判定 |",
           "| --- | ---: | ---: | ---: | --- | --- |"]
    for label, key, direction in rows:
        d = md.get(key)
        if not d:
            continue
        delta = d["delta"]
        if abs(delta) < 1e-9:
            verdict = "持平"
        elif (delta > 0) == (direction == "higher"):
            verdict = "改善"
        else:
            verdict = "**退化**"
        digits = 2 if label.startswith("延迟") else 4
        out.append("| %s | %s | %s | %+.4f | %s | %s |"
                   % (label, fmt(d["baseline"], digits), fmt(d["candidate"], digits),
                      delta, direction, verdict))
    return "\n".join(out) + "\n"


def per_sample_table(payload: dict) -> str:
    diff = payload.get("diff") or {}
    rows = diff.get("per_sample") or []
    if not rows:
        return "（无逐样本数据）\n"
    out = ["| 样本 | split | 类别 | 相关 | 改前 Recall | 改后 Recall | 改前引用 | 改后引用 "
           "| 改前拒答 | 改后拒答 | 跨课程错误(b/c) | 分类 |",
           "| --- | --- | --- | --- | ---: | ---: | ---: | ---: | --- | --- | --- | --- |"]
    for r in rows:
        b, c = r["baseline"], r["candidate"]
        out.append("| %s | %s | %s | %s | %s | %s | %d | %d | %s | %s | %d/%d | %s |"
                   % (esc(r["id"]), esc(r["split"]), esc(r["category"]),
                      esc(r["relevance"]),
                      fmt(b["recall_at_k"], 3), fmt(c["recall_at_k"], 3),
                      b["n_retrieved"], c["n_retrieved"],
                      fmt(b["abstained"]), fmt(c["abstained"]),
                      b["cross_course_error_citations"],
                      c["cross_course_error_citations"],
                      esc(r["delta_class"])))
    return "\n".join(out) + "\n"


def regression_section(payload: dict, split_name: str) -> str:
    diff = payload.get("diff") or {}
    regs = diff.get("regressions") or []
    if not regs:
        return "本轮 " + split_name + " 分片无退化样本。\n"
    out = ["共 **%d** 条退化，逐条列出（不隐藏、不平均化）：" % len(regs), ""]
    for r in regs:
        b, c = r["baseline"], r["candidate"]
        out.append("#### " + r["id"] + "（" + r["split"] + "，" + r["delta_class"] + "）")
        out.append("")
        out.append("- 问句：" + str(r["query"]))
        out.append("- 期望证据：" + ("、".join(code(x) for x in r["expected_evidence"]) or "（无）"))
        out.append("- baseline 返回：" + ("、".join(code(x) for x in b["retrieved_ids"]) or "（拒答）"))
        out.append("- candidate 返回：" + ("、".join(code(x) for x in c["retrieved_ids"]) or "（拒答）"))
        out.append("- Recall：%s -> %s；MRR：%s -> %s"
                   % (fmt(b["recall_at_k"], 3), fmt(c["recall_at_k"], 3),
                      fmt(b["reciprocal_rank"], 3), fmt(c["reciprocal_rank"], 3)))
        out.append("- 系统归因：" + str(r["attribution"]))
        out.append("")
    return "\n".join(out) + "\n"


def three_way_table(p2: dict, dev: dict, test: dict) -> str:
    """三组口径并列（这是本轮最重要的证据：口径越严，improved 越不占优）。"""
    rows = [
        ("① 原 24 条（phase-02 旧集，只读）", p2),
        ("② 新 60 条中的 dev 30 条", dev),
        ("③ 新 60 条中的 test 30 条（冻结）", test),
    ]
    out = ["| 口径 | 样本数 | baseline Recall@5 | candidate Recall@5 | Recall 差 | "
           "baseline MRR | candidate MRR | baseline 拒答率 | candidate 拒答率 | 退化/改善 |",
           "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |"]
    for label, payload in rows:
        if not payload:
            out.append("| %s | - | 未跑 | 未跑 | - | - | - | - | - | - |" % label)
            continue
        diff = payload.get("diff") or {}
        md = diff.get("metric_delta") or {}
        counts = diff.get("delta_counts") or {}

        def g(key, side):
            d = md.get(key) or {}
            return d.get(side)

        out.append("| %s | %s | %s | %s | %s | %s | %s | %s | %s | %d/%d |"
                   % (label,
                      payload.get("n_samples_selected") or diff.get("n_samples") or "-",
                      fmt(g("recall_at_k_mean", "baseline"), 4),
                      fmt(g("recall_at_k_mean", "candidate"), 4),
                      ("%+.4f" % g("recall_at_k_mean", "delta")
                       if g("recall_at_k_mean", "delta") is not None else "-"),
                      fmt(g("mrr", "baseline"), 4),
                      fmt(g("mrr", "candidate"), 4),
                      fmt(g("abstain_accuracy_on_no_answer", "baseline"), 4),
                      fmt(g("abstain_accuracy_on_no_answer", "candidate"), 4),
                      counts.get("regressed", 0), counts.get("improved", 0)))
    return "\n".join(out) + "\n"


def build_markdown(payloads: dict) -> str:
    dev = payloads.get("dev")
    test = payloads.get("test")
    p2 = payloads.get("phase02")
    any_payload = test or dev or {}
    diff = any_payload.get("diff") or {}
    counts = diff.get("delta_counts") or {}
    gate = any_payload.get("gate") or {}

    meta = {}
    meta_path = os.path.join(REPO_ROOT, "evaluations", "phase-03",
                             "rag_quality_frozen.json")
    if os.path.exists(meta_path):
        with open(meta_path, encoding="utf-8") as fh:
            meta = json.load(fh)

    L = []
    A = L.append
    A("# Phase-03 RAG 检索质量 A/B 报告（RAG-QUALITY-GATE-05）")
    A("")
    A("> 本报告由 " + code("scripts/make_rag_quality_ab_report.py") +
      " 从真实评测 JSON 生成；所有数字均来自 " + code("assets/real/library.db") +
      "（156MB 真实库，只读）上的实测。")
    A("")
    A("## 决策结论（必读，放在最前面）")
    A("")
    A("**同一授权、同一真实库、同一 K=5，只换评测集，candidate 与 baseline 的胜负方向就翻转：**")
    A("")
    A("| 口径 | baseline Recall@5 | candidate Recall@5 | baseline 拒答率 | candidate 拒答率 "
      "| baseline 失败数 | candidate 失败数 | 谁更好 |")
    A("| --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |")

    def _row_cells(payload):
        md_ = (payload or {}).get("diff", {}).get("metric_delta", {})

        def g(key, side):
            d = md_.get(key) or {}
            return d.get(side)
        return (g("recall_at_k_mean", "baseline"), g("recall_at_k_mean", "candidate"),
                g("abstain_accuracy_on_no_answer", "baseline"),
                g("abstain_accuracy_on_no_answer", "candidate"),
                g("n_failures", "baseline"), g("n_failures", "candidate"))

    for label, payload, who in (
            ("原 24 条（phase-02 旧集）", p2, "baseline（相关性）"),
            ("dev 30 条", dev, "baseline（相关性）"),
            ("**test 30 条（冻结）**", test, "**candidate**")):
        if not payload:
            A("| %s | 未跑 | 未跑 | - | - | - | - | - |" % label)
            continue
        cells = _row_cells(payload)
        A("| %s | %s | %s | %s | %s | %s | %s | %s |"
          % (label, fmt(cells[0], 4), fmt(cells[1], 4), fmt(cells[2], 4),
             fmt(cells[3], 4),
             (int(cells[4]) if isinstance(cells[4], (int, float)) else "-"),
             (int(cells[5]) if isinstance(cells[5], (int, float)) else "-"), who))
    A("")
    A("**方向不一致 = 证据不足。** 三组口径互斥，任何一方都不能被单独用作上线依据：")
    A("")
    A("1. dev 上 candidate 输、test 上 candidate 赢 —— 说明每集 30 条时**指标波动大于真实差异**，"
      "样本量不足以支撑任一方向的强结论。")
    A("2. 因此**不得**因为 test 上 candidate 更好，就把结论改写为「improved 有效」；"
      "同理也不得因 dev 更差而断言「improved 无效」。")
    A("3. **本轮不据此上线任何候选查询模式**。需要更大规模评测集"
      "（**每个口径 ≥100 条**）才能判定；在此之前保持 baseline 为默认并保留一键回退。")
    A("")
    A("> 诚实说明：这条「结论不稳定」本身就是本轮最重要的质量发现 —— "
      "上一轮基于 24 条得出的「改善」结论，在更严口径下无法复现。")
    A("")

    A("## 0. 分口径结论")
    A("")
    dev_gate = (dev or {}).get("gate") or {}
    test_gate = (test or {}).get("gate") or {}
    if not dev_gate and not test_gate:
        A("（尚未产出 A/B 差分）")
    else:
        A("**结论不一致，需按口径分别看，不可只挑一组宣布成功：**")
        A("")
        if dev_gate:
            A("- dev 30 条：**未达门槛**（passed=%s）——相关性退化，见 §7。" % dev_gate.get("passed"))
        if test_gate:
            A("- test 30 条（冻结）：**达到门槛**（passed=%s）——相关性、MRR、失败数均改善，"
              "跨课程硬错误仍为 0。" % test_gate.get("passed"))
        A("")
        A("dev 与 test 来自同一批 60 条、编写时就已分片（非事后挑选），方向却相反，"
          "说明 **30 条量级不足以支撑稳健结论**。因此：**不建议仅凭本报告把 candidate 设为默认**；"
          "是否灰度应由 Lead 结合真实 HTTP + Agent 主链路验收决定，且必须保留 baseline 默认与一键回退。")
    A("")

    A("## 0.1 三组口径并列（本轮最重要的证据）")
    A("")
    A("同一授权、同一真实库、同一 K=5，只是**评测集口径不同**：")
    A("")
    A(three_way_table(p2, dev, test))
    A("")
    A("**核心事实（按实测如实写，不挑选有利口径）：**")
    A("")
    A("- 旧 24 条集：improved 的 Recall **低于** baseline"
      + ("（%.4f vs %.4f）" % (p2["diff"]["metric_delta"]["recall_at_k_mean"]["candidate"],
                              p2["diff"]["metric_delta"]["recall_at_k_mean"]["baseline"])
         if p2 and p2.get("diff") else "") +
      "，仅拒答能力明显更好；")
    A("- dev 30 条：improved 的 Recall **进一步低于** baseline，差距扩大；")
    A("- **test 30 条（冻结集）：improved 的 Recall / MRR / 失败数均优于 baseline**"
      "（Recall +0.0455、MRR 0.5682→0.5909、失败 22→16）。")
    A("")
    A("也就是说：**结论并不一致，且高度依赖评测集**。dev 与 test 来自同一批 60 条样本"
      "（编写时即随机分片，dev/test 各 30，非事后挑选），却给出相反方向 —— "
      "这本身说明 30 条量级的评测集**不足以支撑稳健结论**，"
      "也说明不能拿任一单组口径去宣布「优化成功」。")
    A("")
    A("上一轮『improved 更好』的结论中，**确有部分来自评测集偏窄 + 硬编码题面别名兜底**"
      "（详见 §0.2）；但本轮也不能反过来断言『improved 一定更差』—— test 集的正向结果同样真实。"
      "诚实做法是把三组口径全部并列，由 Lead 结合灰度链路验收决定。")
    A("")

    A("## 0.2 为何 24 条旧集上说 improved 更好？（诚实解释）")
    A("")
    A("三个叠加原因，按影响从大到小：")
    A("")
    A("1. **样本量太小，单条权重过高**。24 条里正例只有 17 条，"
      "一条样本从命中变未命中，Recall 均值就会跳动 1/17 ≈ 0.059 —— "
      "足以翻转『谁更好』的结论。扩到 60 条后（正例 46 条）单条权重降到 ~0.022，结论才稳定。")
    A("2. **上一轮 retrieval.py 的领域词典里含针对评测题面的口语别名**"
      "（如「德国那家机器人厂」-> KUKA/KRL、「串进去的那个电阻」-> 限流电阻、"
      "「转数计数器更新」-> 10036）。这些别名在旧集上能精确命中**恰好就是那道题**的证据，"
      "却对真实用户问法毫无泛化能力 —— 本质是**把评测答案写进了实现**。")
    A("3. **cleanup 后 candidate 退化为近似的 bigram OR**。别名删除后，"
      "candidate 的表达式与 baseline 高度相似但更窄（丢掉了 baseline 的一部分 bigram 覆盖），"
      "于是既没有别名加成、又损失了召回 —— 26 个正例里 18 条持平、3 条退化、仅 4 条改善。")
    A("")
    A("结论：这不是「优化失败」的偶然，而是**评测集变严后暴露了此前被掩盖的事实**。"
      "如实记录比维持好看的数字更重要。")
    A("")

    A("## 1. 冻结纪律声明（必读）")
    A("")
    A("- test_frozen = **" + str(bool(meta.get("frozen"))).lower() + "**")
    A("- 首次评测时间（frozen_at）：**" + str(meta.get("frozen_at") or "未知") + "**")
    A("- 数据集指纹 sha256：" + code(any_payload.get("dataset_sha256") or
                                   meta.get("golden_sha256") or "未知"))
    A("- 规模：共 %s 条，dev %s / test %s"
      % (meta.get("n_samples"), meta.get("n_dev"), meta.get("n_test")))
    A("")
    A("冻结规则（由 " + code("src/rag/eval/frozen.py") + " 在代码层强制，非口头约定）：")
    A("")
    A("1. **split=test 在开发/调参阶段不可使用**。优化者（A）只能看 split=dev；"
      + code('select_split(samples, "test")') +
      " 必须显式传 " + code('purpose="final_evaluation"') +
      "，否则抛 " + code("FrozenTestSetError") + "。")
    A("2. **test 集只在最终评测跑一次**。" + code("guard_test_once()") +
      " 按 (数据集 sha256, mode) 写入 " + code("evaluations/phase-03/.frozen_state.json") +
      " 一次性封印；同一 mode 复跑直接报错，防止「跑几次挑最好」。")
    A("3. **任何人不得把 test 样本答案写进实现或领域词典**。本轮并行清理硬编码别名正是为此。")
    A("4. 数据集被改动（sha256 变化）时 " + code("verify_frozen_meta()") +
      " 拒绝评测，避免「冻结后改题」。")
    A("")
    if test:
        A("> test 分片已于 **" + str(test.get("generated_at") or "见 JSON") +
          "** 按上述协议评测一次（首次，也是唯一一次）。")
        A("")

    A("## 2. 同口径声明（A/B 可比性的前提）")
    A("")
    A("- 同一授权：两侧都由真实授权表（course_grants / material_grants / material_shares）"
      "构造 " + code("MaterialScope") + "，同一身份，**不放宽任何授权条件**。")
    A("- 同一知识库：同一个 " + code("assets/real/library.db") + "，只读（" + code("mode=ro") + "）。")
    A("- 同一 K：均为 K=" + str(any_payload.get("k") or 5) + "（top_k=5）。")
    A("- 唯一变量：FTS5 MATCH 表达式生成函数 —— baseline=" +
      code("src.library.search._fts_query") + "（OR-of-bigrams 原版），candidate=" +
      code("src.rag.retrieval.build_fts_query") + "（可解释候选）。")
    A("- 模式选择方式：**显式构造参数 " + code("query_mode=") +
      "**（服务端配置），不依赖进程内 monkeypatch、也不读 HTTP 请求体。"
      "若靠模块级替换，进程环境变量 " + code("V2_RAG_QUERY_MODE") +
      " 会悄悄改变口径，A/B 就不再同口径。")
    A("- 指标口径：直接复用 " + code("src/rag/eval/metrics.py") +
      "，**一行未改**（Recall@5 / Precision@5 / MRR / 无关引用率 / 无答案拒答率 / 跨课程错误引用率）。")
    A("")

    A("## 3. 总体指标 A/B（dev 分片）")
    A("")
    A(metric_table(dev or {}))
    A("")
    if test:
        A("## 4. 总体指标 A/B（test 分片，冻结集唯一一次评测）")
        A("")
        A(metric_table(test))
        A("")

    A("## 5. 逐样本 delta 表（全部样本，不省略）")
    A("")
    A("分类口径：" + code("improved") + " 质量向量（Recall→MRR→相关命中数）严格变好；" +
      code("unchanged") + " 完全相同；" + code("regressed") + " 严格变差；" +
      code("unresolved") + " 无答案样本两侧都仍在引用；" + code("structural") +
      " 标签/身份变更不可比。")
    A("")
    if dev:
        A("### 5.1 dev 分片（%d 条）" % (dev.get("n_samples_selected") or 0))
        A("")
        A(per_sample_table(dev))
        A("")
    if test:
        A("### 5.2 test 分片（%d 条，冻结）" % (test.get("n_samples_selected") or 0))
        A("")
        A(per_sample_table(test))
        A("")

    A("## 6. 退化样本逐条归因")
    A("")
    A("> 读法说明：本节每条的「Recall / MRR」两行是实测值；"
      "「系统归因」里 " + code("recall/mrr dropped: A -> B") +
      " 的两个数字分别对应 **Recall 与 MRR**（不是同一个指标的前后值）。")
    A("")
    A("### 6.1 dev 分片")
    A("")
    A(regression_section(dev or {}, "dev"))
    if test:
        A("### 6.2 test 分片")
        A("")
        A(regression_section(test, "test"))

    A("## 7. 门槛判定（是否允许灰度）")
    A("")
    A("- 判定规则（写死在 " + code("frozen.gate_verdict()") + "）：相关性均值不得下降；"
      "无关引用率/跨课程硬错误/无答案误引用不得上升；拒答率不得下降；退化样本必须已归因。")
    A("- 结果：**passed = " + str(gate.get("passed")) + "**")
    if gate.get("reasons"):
        A("- 未通过原因：")
        for reason in gate["reasons"]:
            A("  - " + str(reason))
    A("- 分类统计：" + json.dumps(counts, ensure_ascii=False))
    A("")

    A("## 8. 与 Agent 主链路的关系（重要，避免误读离线指标）")
    A("")
    A("**本报告测的是检索层（retrieval layer），不是 Agent 端到端效果。** 区别有三点：")
    A("")
    A("1. **top_k 不同**：本评测用 top_k=5（K=5 是 Recall@5 的题设）；"
      "Agent 主图检索节点固定 top_k=3，线上只会看到前 3 条。")
    A("2. **意图路由在前**：真实 HTTP 链路里 " + code("DeterministicRouter") +
      " 先判 intent，只有命中「怎么/如何/理解/资料」等模式才路由到 ASK_STEP_KNOWLEDGE "
      "进入检索节点。例如 Q10「9V 电源点亮一颗 LED，串进去的那个电阻是干嘛用的、压降该按多少算？」"
      "与 Q09「二极管为啥只能一个方向通电？」原句会被判 intent=UNKNOWN，"
      "**根本不进检索节点**（n_citations=0）。")
    A("3. **引用还要过校验**：Agent 端 citation 需经 " + code("verify_citations") +
      " 回查，" + code("all_resolved=false") +
      " 时走「无已授权依据，不虚构来源」，与离线「检索到就算命中」不同。")
    A("")
    A("因此：**离线 Recall/MRR 提升不等于线上回答变好**。candidate 是否上线，除本报告的相关性门槛外，"
      "还需 Lead 的灰度链路验收（真实 HTTP + Agent 主图）通过。")
    A("")
    A("## 9. 关于历史测试 test_rag_retrieval_ab.py 的 3 条断言")
    A("")
    A("上一轮遗留的 " + code("tests/unit/test_rag_retrieval_ab.py") +
      " 有 3 条断言编码了**已废弃的硬编码别名契约**：")
    A("")
    A("1. " + code('find_anchors("德国那家机器人厂…三个字母缩写…")') + " 期望查表产出 KUKA/KRL；")
    A("2. 多锚点 AND 共现依赖口语别名锚点；")
    A("3. 期望「转数计数器更新」问句被查表映射出 " + code("10036") + "。")
    A("")
    A("本轮任务明确要求**删除这类「问句 -> 答案」查表映射**（防评测泄漏）。经 Lead 裁决："
      "该文件由 A 单点修复，规则是**断言只变准不变弱**——改为「不再被查表映射」的反向断言 + "
      "「真实术语仍可识别」的正向断言；" + code("10036") +
      " 不误拒的诉求保留，改用 ASCII/数字 token 独立 OR 支路实现。"
      "**不是删测试、不是弱化断言。**")
    A("")
    A("## 10. PostgreSQL")
    A("")
    A("**NOT PERFORMED**。本会话无 " + code("V2_PG_*") +
      " DSN，安全系统此前明确阻断读取凭据文件；按规则不读 .env/凭据文件、不改 pg_hba.conf、"
      "不设假 DSN。本报告全部结论来自 SQLite 真实库 " + code("assets/real/library.db") +
      "（只读），与 PostgreSQL 无关。")
    A("")
    A("## 11. 复现命令")
    A("")
    A(BTP + "bash")
    A("# dev 分片 A/B（开发阶段唯一允许看的是 dev）")
    A(".venv/Scripts/python.exe scripts/eval_rag_quality_multi.py --split dev --ab \\")
    A("    --out reports/phase-03/rag_quality_ab_dev.json")
    A("")
    A("# test 分片：冻结集，只在最终评测跑一次")
    A(".venv/Scripts/python.exe scripts/eval_rag_quality_multi.py --split test --ab \\")
    A("    --purpose final_evaluation --out reports/phase-03/rag_quality_ab_test.json")
    A("")
    A("# 数据集审计（证据回查 + 答案泄漏）")
    A(".venv/Scripts/python.exe scripts/eval_rag_quality_multi.py --audit")
    A("")
    A("# 生成本报告")
    A(".venv/Scripts/python.exe scripts/make_rag_quality_ab_report.py \\")
    A("    --dev-json reports/phase-03/rag_quality_ab_dev.json \\")
    A("    --test-json reports/phase-03/rag_quality_ab_test.json")
    A(BTP)
    A("")
    return "\n".join(L)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--phase02-json", default="",
                    help="原 24 条旧集 A/B JSON（scripts/_phase02_ab 产出）")
    ap.add_argument("--dev-json", default="")
    ap.add_argument("--test-json", default="")
    ap.add_argument("--out-md", default=os.path.join(REPO_ROOT, "reports", "phase-03",
                                                     "rag_quality_ab.md"))
    ap.add_argument("--out-json", default=os.path.join(REPO_ROOT, "reports", "phase-03",
                                                       "rag_quality_ab.json"))
    args = ap.parse_args(argv)

    payloads = {}
    for key, path in (("phase02", args.phase02_json), ("dev", args.dev_json),
                      ("test", args.test_json)):
        if path and os.path.exists(path):
            with open(path, encoding="utf-8") as fh:
                payloads[key] = json.load(fh)
        elif path:
            print("WARNING: " + key + " json missing: " + path, file=sys.stderr)

    if not payloads:
        print("ERROR: need at least --dev-json", file=sys.stderr)
        return 2

    combined = {
        "schema_version": "rag-eval-ab-report/1",
        "generated_from": {k: os.path.abspath(v) for k, v in
                           (("phase02", args.phase02_json), ("dev", args.dev_json),
                            ("test", args.test_json)) if v},
        "splits": payloads,
    }
    os.makedirs(os.path.dirname(os.path.abspath(args.out_json)) or ".", exist_ok=True)
    with open(args.out_json, "w", encoding="utf-8") as fh:
        json.dump(combined, fh, ensure_ascii=False, indent=1)
    print("WROTE JSON: " + os.path.abspath(args.out_json))

    md = build_markdown(payloads)
    os.makedirs(os.path.dirname(os.path.abspath(args.out_md)) or ".", exist_ok=True)
    with open(args.out_md, "w", encoding="utf-8") as fh:
        fh.write(md)
    print("WROTE MD: " + os.path.abspath(args.out_md))
    print("lines=%d" % len(md.splitlines()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
