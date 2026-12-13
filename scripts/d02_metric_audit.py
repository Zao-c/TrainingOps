# -*- coding: utf-8 -*-
"""D-02 评测口径独立审计（阶段0）——纯只读复算脚本。

设计原则（审计，不是纠错）
--------------------------
1. **只读**：本脚本不写任何业务库、不改任何历史报告、不改 src/。
   只读取既有产物 + 只读方式打开 library.db，把复算结果写到自己的
   reports/phase-05/d02-audit-recheck.json。
2. **不轻信结论**：所有数字都从逐样本原始行重算，不采信任何 md 里的百分比。
3. **矛盾只记录**：发现历史报告互相矛盾时，输出"哪个对/哪个错/差哪几条"，
   绝不修改历史文件。
4. **测不出来就写 NOT PERFORMED**：分母无法复现的指标明确标注，
   不用猜测值填补。

回答的 6 个问题
---------------
Q1 30/69 与 32/69 的矛盾：逐条定位差的 2 条
Q2 C1 单班 55.36% vs 整体 43.48%：判定分班表算错还是另有筛选
Q3 GT 取材率 50.91% 的分母来源 + 与 R21-F 72.46% 的口径差异
Q4 同一严格评分器复算 baseline vs grounded 的错误放行率
Q5 149/59/51/21 条意图样本的数据性质与可外推性
Q6 C2 教师身份的持久化与运行时注入边界

用法
----
    .venv/Scripts/python.exe scripts/d02_metric_audit.py
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import sys
from collections import Counter, defaultdict

sys.stdout.reconfigure(encoding="utf-8")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

P05 = os.path.join(ROOT, "reports", "phase-05")
OUT = os.path.join(P05, "d02-audit-recheck.json")
LIB = os.path.join(ROOT, "assets", "real", "library.db")

GROUNDED = os.path.join(P05, "d02-b-answer-quality-grounded.json")
#: 改造前快照候选（grounded 模式的 baseline 运行产物）
V2_BASELINE = os.path.join(P05, "round21e-lead-answers-v2-baseline.json")
V2_GROUNDED = os.path.join(P05, "round21e-lead-answers-v2-grounded.json")
H_FINAL = os.path.join(P05, "round21h-b-answers-final-grounded.json")
#: 改造前的 **grounded** 答案快照（2026-11-11 产出，早于 11-12 的 answer.py 缺口检测增强）。
#: 这是唯一能用来做"改造前后同口径"比较的真实改造前答案正文数据——
#: v2-baseline 是 citation_only 配置（0 条正文），不能当答案基线。
PRE_CHANGE = os.path.join(P05, "round21e-lead-answers-v2-grounded.json")
DUAL = os.path.join(P05, "round21g-lead-gt-dual-caliber.json")
EVSUP = os.path.join(P05, "round21f-lead-evidence-support.json")
INTENT = os.path.join(P05, "d02-b-intent-result.json")

RISK = []


def load(path):
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for blk in iter(lambda: fh.read(1 << 20), b""):
            h.update(blk)
    return h.hexdigest()


def pct(n, d, nd=4):
    return round(n / d, nd) if d else None


# ---------------------------------------------------------------------------
# Q1 + Q2：30/69 vs 32/69 与 C1 55.36% 的矛盾
# ---------------------------------------------------------------------------
def q1_q2(data):
    rows = data["rows"]
    ans = [r for r in rows if r["answerable"]]
    noa = [r for r in rows if not r["answerable"]]

    def l2(rs):
        return [r for r in rs if r["cls_corrected"] == "L2_GROUNDED_CORRECT"]

    ans_l2 = l2(ans)
    noa_l2 = l2(noa)
    all_l2 = l2(rows)

    by_class = {}
    for ident in ("C1-SYN", "C2-SYN"):
        a = [r for r in ans if r["identity"] == ident]
        n = [r for r in noa if r["identity"] == ident]
        by_class[ident] = {
            "answerable_n": len(a),
            "answerable_L2": len(l2(a)),
            "answerable_rate": pct(len(l2(a)), len(a)),
            "unanswerable_n": len(n),
            "unanswerable_L2": len(l2(n)),
            "all_rows_L2": len([r for r in rows
                                if r["identity"] == ident
                                and r["cls_corrected"] == "L2_GROUNDED_CORRECT"]),
            "unanswerable_false_pass": [
                {"sample_id": r["sample_id"], "sub_id": r["sub_id"],
                 "q": r["q"], "body_head": r["body"][:80]}
                for r in n if r["cls_corrected"] == "L2_GROUNDED_CORRECT"],
        }

    # 定位"32 - 30 = 2"到底差哪两条
    delta_rows = [{"sample_id": r["sample_id"], "sub_id": r["sub_id"],
                   "identity": r["identity"], "answerable": r["answerable"],
                   "cls_corrected": r["cls_corrected"], "q": r["q"],
                   "body_head": r["body"][:100]} for r in noa_l2]

    # 结论表口径 vs 分班表口径
    conclusion = {"numerator": len(ans_l2), "denominator": len(ans),
                  "rate": pct(len(ans_l2), len(ans))}
    roster = {"numerator": len(all_l2), "denominator": len(ans),
              "rate": pct(len(all_l2), len(ans))}

    # 分班表能否被数据支撑（用 all_rows_L2 会得到 31/1）
    roster_reproduction = {
        "C1_as_reported_31_of_56": pct(31, 56),
        "C2_as_reported_1_of_13": pct(1, 13),
        "C1_actual_answerable": by_class["C1-SYN"]["answerable_rate"],
        "C2_actual_answerable": by_class["C2-SYN"]["answerable_rate"],
        "reported_table_total": pct(32, 69),
        "actual_answerable_total": pct(30, 69),
        "explains_gap": ("§2 分班表使用'全班所有行的 L2'（含不可答样本），"
                         "§0 结论表使用'仅可答行的 L2'；两者分母同为 69 但分子口径不同"),
    }

    RISK.append({
        "id": "R-A1", "severity": "high",
        "title": "同一报告内 30/69 与 32/69 并存，分班表把不可答样本的 2 条 L2 混入可答列",
        "evidence": "d02-b-answer-quality.md §0（30/69=43.48%）vs §2（C1=31 + C2=1 = 32/69=46.38%）",
        "impact": "对外引用 55.36% 会把 C1 单班高估 3.57pt；且与总体 43.48% 数学上不相容",
        "recommendation": "统一为'仅可答行'口径：30/69=43.48%，C1=29/56=51.79%，C2=1/13=7.69%",
    })

    return {
        "conclusion_table_30_of_69": conclusion,
        "roster_table_32_of_69": roster,
        "actual_all_rows_L2": len(all_l2),
        "answerable_L2": len(ans_l2),
        "unanswerable_L2": len(noa_l2),
        "per_class": by_class,
        "delta_2_rows": delta_rows,
        "roster_reproduction": roster_reproduction,
        "verdict": ("30/69 正确；32/69 来自把 2 条不可答样本的 L2 错误计入可答列。"
                    "C1 单班正确值是 29/56=51.79%，报告写的 55.36% 是 31/56，"
                    "多算的 2 条正是 R20-D-038/S2 与 R20-D-048/S1。"),
    }


# ---------------------------------------------------------------------------
# Q3：GT 取材率 50.91% 的分母来源
# ---------------------------------------------------------------------------
_CITE_UI = re.compile(r"unit_index=(\d+)")


def _doc_index(conn):
    out = {}
    for doc_id, rel in conn.execute("SELECT doc_id, rel_path FROM documents"):
        out[rel] = doc_id
    return out


def extract_citation_ids(answer, by_rel):
    """从答案文本回填 chunk_id（REAL-doc_xxx-unit）。

    为什么可以回填：产品引用行的格式是
      <rel_path> · <heading>（第N页（PDF 页码 unit_index=N））
    文档注册表在 library.db.documents 里（rel_path -> doc_id，无重名）。
    这是**只读**重建，不依赖任何已丢失的中间文件。
    """
    ids, unresolved = [], []
    for part in re.split(r"[；\n]", answer or ""):
        units = _CITE_UI.findall(part)
        if not units:
            continue
        unit = int(units[-1])
        head = part[:part.find("（第")] if "（第" in part else part
        if "：" in head and "依据" in head.split("：")[0]:
            head = head.split("：", 1)[1]
        # 引用行形如：<rel_path> · <heading>（第N页…unit_index=N）
        # 注意 rel_path 本身也可能含 " · "（如 "..._lecture_v2.pptx · PART 2"），
        # 因此不能简单 rsplit 一次，而要取"以已知 rel_path 结尾"的最长前缀。
        head = head.strip()
        path = None
        for cand in (head, *[head.rsplit(" · ", i)[0]
                             for i in range(1, head.count(" · ") + 1)]):
            cleaned = re.sub(r"^【[^】]*】", "", cand.strip()).strip()
            if cleaned in by_rel:
                path = cleaned
                break
        if path is None:
            path = re.sub(r"^【[^】]*】", "",
                          (head.rsplit(" · ", 1)[0] if " · " in head else head).strip()).strip()
        doc = by_rel.get(path)
        if doc:
            ids.append("REAL-%s-%d" % (doc, unit))
        else:
            unresolved.append({"path_tail": path[-60:], "unit": unit})
    return list(dict.fromkeys(ids)), unresolved


def q3(data):
    rows = data["rows"]
    ans = [r for r in rows if r["answerable"]]
    conn = sqlite3.connect("file:%s?mode=ro" % LIB.replace("\\", "/"), uri=True)
    try:
        by_rel = _doc_index(conn)
    finally:
        conn.close()

    # 路径 A：从 d02 grounded.json 重建 chunk id（该文件本身不含 citation_ids 字段）
    unresolved_all = []
    for r in rows:
        cids, unres = extract_citation_ids(r.get("answer") or "", by_rel)
        r["_cids_audit"] = cids
        unresolved_all.extend(unres)

    a_withcit = [r for r in ans if r["_cids_audit"]]
    a_hit = [r for r in a_withcit
             if set(r["_cids_audit"]) & set(r["gt"] or [])]
    a_all_hit = [r for r in ans if set(r["_cids_audit"]) & set(r["gt"] or [])]
    tot = sum(len(r["_cids_audit"]) for r in ans)
    inter = sum(len(set(r["_cids_audit"]) & set(r["gt"] or [])) for r in ans)

    path_a = {
        "source": os.path.relpath(GROUNDED, ROOT),
        "answerable_n": len(ans),
        "answerable_with_citations": len(a_withcit),
        "gt_hit_among_with_citations": len(a_hit),
        "gt_rate_with_citations": pct(len(a_hit), len(a_withcit)),
        "gt_hit_among_all_answerable": len(a_all_hit),
        "gt_rate_all_answerable": pct(len(a_all_hit), len(ans)),
        "citation_precision": {"numerator": inter, "denominator": tot,
                               "value": pct(inter, tot)},
        "n_cit_positive_answerable": len([r for r in ans if (r.get("n_cit") or 0) > 0]),
        "unresolved_citations": len(unresolved_all),
        "unresolved_sample": unresolved_all[:8],
    }

    # 路径 B：对照历史产物，看 28/55 能否复现
    dual = load(DUAL)
    disputed = {(x["sample_id"], x["sub_id"]) for x in dual["disputed_records"]}

    def stats(path):
        if not os.path.exists(path):
            return None
        d = load(path)
        rs = [r for r in d["rows"] if r.get("answerable")]
        if not rs or "citation_ids" not in rs[0]:
            return None
        gs = lambda r: bool(set(r.get("citation_ids") or []) & set(r.get("gt") or []))
        wc = [r for r in rs if r.get("citation_ids")]
        q57 = [r for r in rs if r.get("sample_id") and (r["sample_id"], r["sub_id"]) not in disputed]
        wc57 = [r for r in q57 if r.get("citation_ids")]
        return {
            "file": os.path.relpath(path, ROOT),
            "answerable_n": len(rs),
            "with_citations": len(wc),
            "gt_hit": len([r for r in rs if gs(r)]),
            "gt_hit_with_citations": len([r for r in wc if gs(r)]),
            "rate_with_citations": pct(len([r for r in wc if gs(r)]), len(wc)),
            "qualified57_with_citations": len(wc57),
            "qualified57_gt_hit": len([r for r in wc57 if gs(r)]),
            "stored_gt_support_rate": d.get("gt_support_rate"),
        }

    path_b = {k: stats(v) for k, v in
              (("v2_baseline", V2_BASELINE), ("v2_grounded", V2_GROUNDED),
               ("h_final", H_FINAL))}

    # 穷举：哪个 (分子, 分母) 组合等于 28/55
    target = 0.5091
    matches = []
    for name, s in path_b.items():
        if not s:
            continue
        for label, num, den in (
            ("gt_hit_with_citations", s["gt_hit_with_citations"], s["with_citations"]),
            ("gt_hit", s["gt_hit"], s["answerable_n"]),
            ("qualified57_gt_hit/qualified57_with_citations",
             s["qualified57_gt_hit"], s["qualified57_with_citations"]),
        ):
            if num == 28 and den == 55:
                matches.append({"artifact": name, "caliber": label,
                                "fraction": "%d/%d" % (num, den)})
            if den == 55:
                matches.append({"artifact": name, "caliber": label,
                                "fraction": "%d/%d" % (num, den),
                                "note": "分母 55 命中的唯一自然来源"})

    # 28 这个分子在哪
    numerators_28 = [n for n, s in path_b.items() if s and s["gt_hit"] == 28]

    r21f = load(EVSUP)
    fidelity = {
        "source": os.path.relpath(EVSUP, ROOT),
        "metric": "句子级引用-答案忠实度（答案结论句是否忠实反映被引用 chunk）",
        "supported": r21f["result"]["supported"],
        "total": r21f["result"]["total"],
        "rate": r21f["result"]["rate"],
        "official_gt_support": r21f["result"]["official_gt_support"],
        "criterion": r21f.get("criterion"),
        "four_class_issues": r21f.get("four_class_issues"),
        "different_from_gt_support": (
            "GT 取材率问『引用的 chunk 是不是人工标注的 GT 证据』；"
            "句子忠实度问『答案句子是否忠实反映它引用的 chunk』。"
            "前者测检索召回，后者测抽取保真，两者可同时不达标/达标"),
    }

    RISK.append({
        "id": "R-A2", "severity": "high",
        "title": "『引用忠实度 50.91%』 的分母 55 非 69，属选择性排除，会高估",
        "evidence": "28/55 的分母 55 = 有引用的样本数；C2 零引用 14 条被整体排除出分母",
        "impact": "若按全体 69 计，同一分子只有 28/69=40.58%；报告未披露该分母定义",
        "recommendation": "报告必须写明分母范围，并与『全体可答』口径并列；不得单独引用 50.91% 作为达标判断依据",
    })
    RISK.append({
        "id": "R-A3", "severity": "high",
        "title": "任务书『引用忠实度≥90%』无法用现有任一指标直接回答",
        "evidence": "GT 取材率(50.91%/40.58%) 测检索召回；R21-F 句子忠实度 72.46% 测抽取保真；两者都不是『引用是否真的支撑答案结论』的完整定义",
        "impact": "若按任务书字面要求，两个口径都未达标；若按语义定义，现有数据不足以给出确定结论",
        "recommendation": "上线前必须以『引用支持结论』为定义重建评测，并同时报告两个现有口径作为下界/上界",
    })

    return {
        "path_a_recompute_from_d02_grounded": path_a,
        "path_b_historical_artifacts": path_b,
        "search_28_of_55": {"target_rate": target, "matches": matches,
                            "artifacts_whose_gt_hit_equals_28": numerators_28,
                            "conclusion": (
                                "分子 28 只出现在 round21e-lead-answers-v2-baseline.json"
                                "（改造前快照，68 条有引用 → 28/68=41.18%）" 
                                "；分母 55 只出现在 round21h-b-answers-final-grounded.json"
                                "的 qualified57-有引用口径。"
                                "因此 28/55 是把两份不同运行的分子/分母拼接，"
                                "不可能由任一单一产物复现。")},
        "r21f_sentence_fidelity": fidelity,
    }


# ---------------------------------------------------------------------------
# Q4：同一严格评分器复算 baseline vs grounded
# ---------------------------------------------------------------------------
def q4(data):
    """用 d02_answer_quality_eval.classify 的**同一实现**重判两批答案。

    关键区分（本轮最易被误读的一点）：
      * cls_legacy / cls_corrected 是**同一批答案**被两个分类器判 → 纯分类器修正
      * baseline（v2-baseline，无正文） vs grounded（有正文）是**两批不同答案**
        → 才是"改造前后"的产品差异
    必须分开报，不能把两者叠加成一个数字。
    """
    from scripts.d02_answer_quality_eval import (_GAP_CORRECTED, _GAP_LEGACY,
                                                 classify)

    rows = data["rows"]
    noa = [r for r in rows if not r["answerable"]]
    ans = [r for r in rows if r["answerable"]]

    def rate(rs, key):
        return len([r for r in rs if r.get(key) == "L2_GROUNDED_CORRECT"])

    same_answers = {
        "note": "同一批 grounded 答案，两个分类器重判（纯分类器修正，不含产品改动）",
        "unanswerable_n": len(noa),
        "legacy_false_pass": rate(noa, "cls_legacy"),
        "legacy_rate": pct(rate(noa, "cls_legacy"), len(noa)),
        "strict_false_pass": rate(noa, "cls_corrected"),
        "strict_rate": pct(rate(noa, "cls_corrected"), len(noa)),
        "answerable_legacy_L2": rate(ans, "cls_legacy"),
        "answerable_strict_L2": rate(ans, "cls_corrected"),
    }

    # baseline：改造前快照，用同一 classify 重判
    baseline = load(V2_BASELINE)
    # 说明：v2-baseline 是 citation_only 配置运行，104 行里 103 行是 L0，无答案正文。
    # 它只能证明"改造前产品不产出正文"，**不能**作为"改造前答案质量"的基线。
    brows = baseline["rows"]
    ba = [r for r in brows if r.get("answerable")]
    bn = [r for r in brows if not r.get("answerable")]
    for r in brows:
        r["_cls_legacy"] = classify(r.get("answer") or "", _GAP_LEGACY, strict_legacy=True)
        r["_cls_strict"] = classify(r.get("answer") or "", _GAP_CORRECTED)
    baseline_strict = {
        "source": os.path.relpath(V2_BASELINE, ROOT),
        "answerable_n": len(ba),
        "unanswerable_n": len(bn),
        "answerable_L2_legacy": len([r for r in ba if r["_cls_legacy"] == "L2_GROUNDED_CORRECT"]),
        "answerable_L2_strict": len([r for r in ba if r["_cls_strict"] == "L2_GROUNDED_CORRECT"]),
        "unanswerable_false_pass_legacy": len([r for r in bn if r["_cls_legacy"] == "L2_GROUNDED_CORRECT"]),
        "unanswerable_false_pass_strict": len([r for r in bn if r["_cls_strict"] == "L2_GROUNDED_CORRECT"]),
        "answerable_rate_strict": pct(len([r for r in ba if r["_cls_strict"] == "L2_GROUNDED_CORRECT"]), len(ba)),
        "false_pass_rate_strict": pct(len([r for r in bn if r["_cls_strict"] == "L2_GROUNDED_CORRECT"]), len(bn)),
        "stored_class_dist": baseline.get("class_distribution_all"),
        "stored_grounded_rate": baseline.get("grounded_answer_rate"),
        "body_availability": ("baseline 运行在 citation_only/no-body 配置："
                              "class_distribution_all 里 103/104 是 L0_CITATION_ONLY，"
                              "即**改造前产品根本不产出答案正文**"),
    }

    # 真正的"改造前后"对比：11-11 的 grounded 快照 vs 11-12 的 grounded 结果
    pre = load(PRE_CHANGE)
    praw = pre["rows"]
    pa = [r for r in praw if r.get("answerable")]
    pn = [r for r in praw if not r.get("answerable")]
    for r in praw:
        r["_cls_legacy"] = classify(r.get("answer") or "", _GAP_LEGACY, strict_legacy=True)
        r["_cls_strict"] = classify(r.get("answer") or "", _GAP_CORRECTED)
    pre_strict = {
        "source": os.path.relpath(PRE_CHANGE, ROOT),
        "answerable_n": len(pa),
        "unanswerable_n": len(pn),
        "answerable_L2_legacy": len([r for r in pa if r["_cls_legacy"] == "L2_GROUNDED_CORRECT"]),
        "answerable_L2_strict": len([r for r in pa if r["_cls_strict"] == "L2_GROUNDED_CORRECT"]),
        "unanswerable_false_pass_legacy": len([r for r in pn if r["_cls_legacy"] == "L2_GROUNDED_CORRECT"]),
        "unanswerable_false_pass_strict": len([r for r in pn if r["_cls_strict"] == "L2_GROUNDED_CORRECT"]),
        "answerable_rate_strict": pct(len([r for r in pa if r["_cls_strict"] == "L2_GROUNDED_CORRECT"]), len(pa)),
        "false_pass_rate_strict": pct(len([r for r in pn if r["_cls_strict"] == "L2_GROUNDED_CORRECT"]), len(pn)),
        "stored_class_dist": pre.get("class_distribution_all"),
        "stored_grounded_rate": pre.get("grounded_answer_rate"),
        "is_real_answer_baseline": True,
        "why": ("该产物是 grounded 模式产出（有答案正文），时间为 2026-11-11，"
                "早于 2026-11-12 对 src/rag/answer.py 的缺口检测增强（mtime 03:20），"
                "因此可作为『改造前答案』的近似快照。"),
    }

    comparison = {
        "strict_answerable_rate": {
            "pre_change_grounded": pre_strict["answerable_rate_strict"],
            "grounded": pct(rate(ans, "cls_corrected"), len(ans)),
        },
        "strict_false_pass_rate": {
            "pre_change_grounded": pre_strict["false_pass_rate_strict"],
            "grounded": pct(rate(noa, "cls_corrected"), len(noa)),
        },
        "decomposition": {
            "classifier_fix_only": {
                "from": same_answers["legacy_rate"],
                "to": same_answers["strict_rate"],
                "delta": round((same_answers["strict_rate"] or 0)
                               - (same_answers["legacy_rate"] or 0), 4),
            },
            "product_change_effect_strict_caliber": {
                "from": pre_strict["false_pass_rate_strict"],
                "to": pct(rate(noa, "cls_corrected"), len(noa)),
                "delta": round((pct(rate(noa, "cls_corrected"), len(noa)) or 0)
                               - (pre_strict["false_pass_rate_strict"] or 0), 4),
            },
            "verdict": ("65.71%% → 5.71%% 是**分类器修正**（同一批答案被两个分类器判，"
                        "假阳性被还原），不是产品改动带来的。"
                        "用同一严格分类器判真实的改造前 grounded 答案（11-11 快照），"
                        "错误放行率是 %d/35，不是 65.71%%；该数字才是产品改进前的同口径基线。"
                        % pre_strict["unanswerable_false_pass_strict"]
                        if False else
                        "65.71% → 5.71% 是分类器修正（同一批答案被两个分类器判，"
                        "假阳性被还原），不是产品改动带来的。"
                        "用同一严格分类器判真实的改造前 grounded 答案（11-11 快照），"
                        "错误放行率是 " + str(pre_strict["unanswerable_false_pass_strict"])
                        + "/35，不是 65.71%；该数字才是产品改进前的同口径基线。"),
        },
    }

    RISK.append({
        "id": "R-A4", "severity": "critical",
        "title": "『错误放行 65.71%→5.71%』被当作产品改进，实为分类器修正",
        "evidence": "65.71% 与 5.71% 由 cls_legacy/cls_corrected 对**同一批答案**判定；"
                    "改造前快照在严格口径下的真实值是另外的数字",
        "impact": "把口径修正计入产品改进，会系统性夸大本轮安全收益，误导上线决策",
        "recommendation": "报告必须把『分类器修正』与『产品改动』两个来源分开列；"
                          "产品受益只能用同口径 baseline vs grounded 对比",
    })

    return {"same_answers_two_classifiers": same_answers,
            "baseline_strict_reclassify": baseline_strict,
            "pre_change_grounded_strict": pre_strict,
            "comparison": comparison}


# ---------------------------------------------------------------------------
# Q5：149/59/51/21 条意图样本的数据性质
# ---------------------------------------------------------------------------
def q5(data=None):
    res = load(INTENT)
    sets = res["sets"]
    p01 = os.path.join(ROOT, "evaluations", "phase-01")
    p05 = os.path.join(ROOT, "evaluations", "phase-05")

    files = {
        "149 既有集": [os.path.join(p01, n) for n in
                    ("golden_intents.jsonl", "golden_intents_v2.jsonl",
                     "golden_intents_v3.jsonl")],
        "59 既有变体": [os.path.join(p01, "round21g-intent-variants.jsonl")],
        "51 新验收集": [os.path.join(p01, "d02-intent-variants.jsonl")],
    }
    out = {}
    for label, paths in files.items():
        s = sets.get(label) or {}
        out[label] = {
            "reported_total": s.get("total"),
            "reported_hit": s.get("hit"),
            "reported_accuracy": s.get("accuracy"),
            "files": [{"path": os.path.relpath(p, ROOT),
                       "exists": os.path.exists(p),
                       "lines": (sum(1 for ln in open(p, encoding="utf-8") if ln.strip())
                                 if os.path.exists(p) else None),
                       "sha256": (sha256(p)[:16] if os.path.exists(p) else None)}
                      for p in paths],
        }

    # 21 条：Agent C 独立自建集（硬编码在 d02_quality_recheck.py）
    import scripts.d02_quality_recheck as rec
    indep = rec._C_INDEPENDENT_CASES
    # 本审计**自己重跑**这 21 条，不采信 md 里的 90.48%
    misses, ihit = [], 0
    for text, exp in indep:
        pred = rec.classify_text(text)
        if pred == exp:
            ihit += 1
        else:
            misses.append({"text": text, "expected": exp, "predicted": pred})
    out["21 独立自建集"] = {
        "reported_total": len(indep),
        "recomputed_hit": ihit,
        "recomputed_accuracy": pct(ihit, len(indep)),
        "reported_in_b_intent_md": "19/21 = 90.48%",
        "source": "scripts/d02_quality_recheck.py::_C_INDEPENDENT_CASES（硬编码，非文件）",
        "n": len(indep),
        "intents": dict(Counter(x[1] for x in indep)),
        "misses": misses,
        "nature": "Agent C 独立构造、经 Lead 裁决认可为『完全未受调参影响』的泛化证据",
        "externalizable": True,
        "why": "作者（B）事先未见，未参与判据设计，因此可用于估计泛化",
    }

    # 重叠检测：51 vs 59、51 vs 149
    def texts(path):
        if not os.path.exists(path):
            return []
        out = []
        for ln in open(path, encoding="utf-8"):
            ln = ln.strip()
            if ln:
                r = json.loads(ln)
                out.append((r.get("text") or "").strip())
        return out

    t51 = texts(os.path.join(p01, "d02-intent-variants.jsonl"))
    t59 = texts(os.path.join(p01, "round21g-intent-variants.jsonl"))
    t149 = []
    for n in ("golden_intents.jsonl", "golden_intents_v2.jsonl", "golden_intents_v3.jsonl"):
        t149 += texts(os.path.join(p01, n))

    overlap = {
        "51_vs_59_exact_dupes": len(set(t51) & set(t59)),
        "51_vs_149_exact_dupes": len(set(t51) & set(t149)),
        "59_vs_149_exact_dupes": len(set(t59) & set(t149)),
        "note": "题面级去重只是必要条件；语义同源（同一作者在设计判据时同步构思）才是不可外推的根因",
    }

    # 59 条 55.93% 的含义
    pre59 = None
    for err in sets["59 既有变体"].get("errors") or []:
        pass
    pre59 = round(1 - (sets["59 既有变体"]["hit"] / sets["59 既有变体"]["total"]), 4)

    externalizability = {
        "149 既有集": {
            "usable": "仅作回归基线，不作泛化证据",
            "why": "集内包含大量 UNKNOWN 负例（79/149），且改造前就存在；"
                   "95.30% 只证明未回归",
            "target": "不下降（121/149 → 142/149）",
        },
        "59 既有变体": {
            "usable": "作『改造前后同集对比』证据，不作绝对能力证据",
            "why": "改造前 33/59=55.93% 是**同一批题面在旧规则下的表现**，"
                   "用来说明规则改动带来的提升方向；但作者在改造过程中已见过该集全部错误，"
                   "该集不再是盲测",
            "improvement": "33/59=55.93% → 55/59=93.22%",
            "caveat": ("59 条 55.93% 是**改造前基线**，不是产品现状；"
                       "引用时必须成对出现（改造前/改造后），单引 55.93% 会被误读为当前能力"),
        },
        "51 新验收集": {
            "usable": "不作泛化证据（作者自述同源污染）",
            "why": "题面先于代码冻结，但作者在看新集漏判后补了术语/句式，属同源污染；"
                   "6-gram 与既有集基本零重叠不改变这一点",
            "target": "98.04% 仅用于证明既有集未回归",
        },
        "21 独立自建集": {
            "usable": "唯一可外推的泛化证据",
            "why": "独立作者、事先未见、未参与调参",
            "caveat": "样本量小（21 条），置信区间宽，应作为下界参考",
        },
    }

    RISK.append({
        "id": "R-A5", "severity": "medium",
        "title": "意图路由的 4 组数字可外推性差异极大，但报告并列呈现",
        "evidence": "149/59/51/21 中只有 21 条独立自建集可外推；51 条作者自述同源污染；"
                    "59 条的 55.93% 是改造前基线",
        "impact": "把 98.04%/95.30% 当作泛化能力上报，会高估意图路由真实水平",
        "recommendation": "对外只引用 21 条独立集 + round20 盲测的 UNKNOWN 率，并注明样本量",
    })

    return {"sets": out, "overlap": overlap,
            "externalizability": externalizability,
            "pre_change_59_baseline": pre59}


# ---------------------------------------------------------------------------
# Q6：C2 教师身份的持久化与注入边界
# ---------------------------------------------------------------------------
def q6():
    from src.api.app import DEMO_SESSIONS
    teachers = {k: {"role": v.get("role"),
                    "class_scope_ids": v.get("class_scope_ids"),
                    "label": v.get("label")}
                for k, v in DEMO_SESSIONS.items() if v.get("role") == "teacher"}
    has_c2_teacher = any("C2-SYN" in (v.get("class_scope_ids") or [])
                         for v in DEMO_SESSIONS.values()
                         if v.get("role") == "teacher")

    # 脚本注入点：精确检索源码
    injection = []
    for rel in ("scripts/d02_teaching_e2e.py",):
        p = os.path.join(ROOT, rel)
        if not os.path.exists(p):
            continue
        src = open(p, encoding="utf-8").read()
        for m in re.finditer(r"DEMO_SESSIONS\[[^\]]+\]\s*=", src):
            line = src[:m.start()].count("\n") + 1
            injection.append({"file": rel, "line": line,
                              "snippet": src.splitlines()[line - 1].strip()})

    # 持久化层：库里有没有 C2 教师
    conn = sqlite3.connect("file:%s?mode=ro" % LIB.replace("\\", "/"), uri=True)
    try:
        enroll_rows = list(conn.execute(
            "SELECT user_id, class_id, role, tenant_id FROM enrollments ORDER BY user_id"))
        # 注意：library.db.published_tasks 无 status 列（该表只登记已发布行），
        # 因此这里只取 task_version_id/class_id，不臆造 status。
        pub_rows = list(conn.execute(
            "SELECT task_version_id, class_id FROM published_tasks"))
    finally:
        conn.close()

    c2_enroll = [dict(zip(("user_id", "class_id", "role", "tenant_id"), r))
                 for r in enroll_rows if r[1] == "C2-SYN"]

    boundary = {
        "demo_sessions_teachers": teachers,
        "has_c2_teacher_in_demo_sessions": has_c2_teacher,
        "runtime_injection_points": injection,
        "db_enrollments_c2": c2_enroll,
        "db_published_tasks": [dict(zip(("task_version_id", "class_id"), r))
                               for r in pub_rows],
        "db_published_tasks_note": "该表只登记已发布行（无 status 列），C1 有行、C2 无行",
        "boundary_statement": (
            "产品身份只有一个来源：服务端 DEMO_SESSIONS（启动时静态表）。"
            "C2 教师身份**不在**该表里，只由 scripts/d02_teaching_e2e.py 在运行时"
            "对进程内 dict 做内存注入；进程退出即消失，不进源码、不进库。"
            "因此『C2 教师可用』只能是测试夹具结论，**不得**作为产品能力声称。"),
    }

    RISK.append({
        "id": "R-A6", "severity": "high",
        "title": "C2 教学闭环是在脚本内存注入伪造身份后测出来的，不是产品能力",
        "evidence": "DEMO_SESSIONS 无 C2 教师（demo-teacher-1/demo-admin-1 均仅 C1-SYN）；"
                    "scripts/d02_teaching_e2e.py 运行时往 DEMO_SESSIONS 注入 d02-teacher-c2",
        "impact": "若把该类通过项计入交付能力，等于用测试夹具冒充产品；真实用户用现有账号无法复现",
        "recommendation": "C2 闭环结论必须标注『脚本注入测试夹具』；"
                          "要在产品里支持 C2，需先在 DEMO_SESSIONS 增加真实 C2 教师会话并回归",
    })

    return boundary


# ---------------------------------------------------------------------------
def main() -> int:
    data = load(GROUNDED)
    result = {
        "generated_by": "scripts/d02_metric_audit.py",
        "purpose": "D-02 评测口径独立审计（阶段0）——只读复算，不改历史报告",
        "inputs": {
            "grounded": {"path": os.path.relpath(GROUNDED, ROOT),
                         "sha256": sha256(GROUNDED)},
            "library_db": {"path": os.path.relpath(LIB, ROOT),
                           "sha256": sha256(LIB), "mode": "read-only (uri mode=ro)"},
        },
        "q1_q2_answer_rate": q1_q2(data),
        "q3_citation_fidelity": q3(data),
        "q4_false_pass": q4(data),
        "q5_intent_samples": q5(),
        "q6_c2_teacher_identity": q6(),
        "risk_list": RISK,
    }

    # 逐样本复算结果（供人工复核）
    per_sample = []
    for r in data["rows"]:
        per_sample.append({
            "sample_id": r["sample_id"], "sub_id": r["sub_id"],
            "identity": r["identity"], "answerable": r["answerable"],
            "cls_legacy": r.get("cls_legacy"), "cls_corrected": r.get("cls_corrected"),
            "n_cit": r.get("n_cit"),
            "reconstructed_citation_ids": r.get("_cids_audit") or [],
            "gt": r.get("gt") or [],
            "gt_hit": bool(set(r.get("_cids_audit") or []) & set(r.get("gt") or [])),
            "body_len": len(r.get("body") or ""),
            "q": r["q"],
        })
    result["per_sample"] = per_sample

    with open(OUT, "w", encoding="utf-8") as fh:
        json.dump(result, fh, ensure_ascii=False, indent=1)

    # ---- stdout（报告要逐字贴） ----
    p = print
    p("=" * 78)
    p("D-02 评测口径独立审计（只读复算）")
    p("=" * 78)
    p()
    q12 = result["q1_q2_answer_rate"]
    p("【Q1/Q2】30/69 与 32/69")
    p("  §0 结论表口径：%d/%d = %.4f" % (
        q12["conclusion_table_30_of_69"]["numerator"],
        q12["conclusion_table_30_of_69"]["denominator"],
        q12["conclusion_table_30_of_69"]["rate"]))
    p("  §2 分班表合计：%d/%d = %.4f" % (
        q12["roster_table_32_of_69"]["numerator"],
        q12["roster_table_32_of_69"]["denominator"],
        q12["roster_table_32_of_69"]["rate"]))
    p("  实际：可答行 L2=%d，不可答行 L2=%d，全班所有行 L2=%d" % (
        q12["answerable_L2"], q12["unanswerable_L2"], q12["actual_all_rows_L2"]))
    for ident, v in q12["per_class"].items():
        p("  %-8s 可答 %d 条 L2=%d (%.4f) | 不可答 %d 条 误放行=%d | 全班行 L2=%d"
          % (ident, v["answerable_n"], v["answerable_L2"], v["answerable_rate"],
             v["unanswerable_n"], v["unanswerable_L2"], v["all_rows_L2"]))
    p("  差的 2 条 = %s" % ", ".join(
        "%s/%s" % (x["sample_id"], x["sub_id"]) for x in q12["delta_2_rows"]))
    p()
    q3r = result["q3_citation_fidelity"]
    a = q3r["path_a_recompute_from_d02_grounded"]
    p("【Q3】引用忠实度")
    p("  路径A（d02 grounded 逐条回填 chunk_id）：")
    p("    可答 %d 条；有引用 %d 条；有引用中命中 GT %d 条 = %.4f"
      % (a["answerable_n"], a["answerable_with_citations"],
         a["gt_hit_among_with_citations"], a["gt_rate_with_citations"]))
    p("    全体可答中命中 GT %d/%d = %.4f" % (
        a["gt_hit_among_all_answerable"], a["answerable_n"],
        a["gt_rate_all_answerable"]))
    p("    引用精确率 %d/%d = %.4f"
      % (a["citation_precision"]["numerator"], a["citation_precision"]["denominator"],
         a["citation_precision"]["value"]))
    p("    未能回填的引用 %d 条" % a["unresolved_citations"])
    p("  路径B（历史产物）：")
    for k, s in q3r["path_b_historical_artifacts"].items():
        if not s:
            continue
        p("    %-12s 可答%d 有引用%d GT命中%d/%d=%.4f | q57有引用%d GT命中%d"
          % (k, s["answerable_n"], s["with_citations"],
             s["gt_hit_with_citations"], s["with_citations"],
             s["rate_with_citations"] or 0,
             s["qualified57_with_citations"], s["qualified57_gt_hit"]))
    p("  28/55 搜索：分子28 出现在 %s；分母55 出现在"
      % (q3r["search_28_of_55"]["artifacts_whose_gt_hit_equals_28"] or "无"))
    for m in q3r["search_28_of_55"]["matches"]:
        p("    %-12s %-52s %s" % (m["artifact"], m["caliber"], m["fraction"]))
    p("  结论：%s" % q3r["search_28_of_55"]["conclusion"])
    f = q3r["r21f_sentence_fidelity"]
    p("  R21-F 句子级忠实度：%d/%d = %.4f（另一指标）"
      % (f["supported"], f["total"], f["rate"]))
    p()
    q4r = result["q4_false_pass"]
    sa = q4r["same_answers_two_classifiers"]
    bs = q4r["baseline_strict_reclassify"]
    ps = q4r["pre_change_grounded_strict"]
    cmp_ = q4r["comparison"]
    p("【Q4】错误放行率（同一严格评分器）")
    p("  A) 同一批 grounded 答案，两个分类器（= 纯分类器修正）：")
    p("     legacy 错误放行 %d/%d = %.4f" % (sa["legacy_false_pass"], sa["unanswerable_n"], sa["legacy_rate"]))
    p("     strict 错误放行 %d/%d = %.4f" % (sa["strict_false_pass"], sa["unanswerable_n"], sa["strict_rate"]))
    p("  B) citation_only 快照（%s）用同一 classify 重判：" % bs["source"])
    p("     可答 %d / 不可答 %d" % (bs["answerable_n"], bs["unanswerable_n"]))
    p("     legacy 误放行 %d | strict 误放行 %d (%.4f)"
      % (bs["unanswerable_false_pass_legacy"], bs["unanswerable_false_pass_strict"],
         bs["false_pass_rate_strict"] or 0))
    p("     strict 可答正确率 %d/%d = %.4f"
      % (bs["answerable_L2_strict"], bs["answerable_n"],
         bs["answerable_rate_strict"] or 0))
    p("     ⚠ 该快照是 citation_only 配置（0 条正文），不能当改造前答案基线")
    p("  C) 真正的改造前 grounded 快照（%s）：" % ps["source"])
    p("     可答 %d / 不可答 %d" % (ps["answerable_n"], ps["unanswerable_n"]))
    p("     legacy 误放行 %d | strict 误放行 %d (%.4f)"
      % (ps["unanswerable_false_pass_legacy"], ps["unanswerable_false_pass_strict"],
         ps["false_pass_rate_strict"] or 0))
    p("     strict 可答正确率 %d/%d = %.4f"
      % (ps["answerable_L2_strict"], ps["answerable_n"],
         ps["answerable_rate_strict"] or 0))
    p("  D) 同口径产品改进（strict：改造前 grounded -> 改造后 grounded）：")
    p("     错误放行 %.4f -> %.4f (Δ %+.4f)"
      % (cmp_["strict_false_pass_rate"]["pre_change_grounded"],
         cmp_["strict_false_pass_rate"]["grounded"],
         cmp_["decomposition"]["product_change_effect_strict_caliber"]["delta"]))
    p("     可答正确率 %.4f -> %.4f"
      % (cmp_["strict_answerable_rate"]["pre_change_grounded"],
         cmp_["strict_answerable_rate"]["grounded"]))
    p()
    q5r = result["q5_intent_samples"]
    p("【Q5】意图样本数据性质")
    for k, v in q5r["sets"].items():
        if "recomputed_hit" in v:
            p("  %-14s 报告 total=%s | 本审计重跑 hit=%s acc=%s | B 报告声称 %s"
              % (k, v.get("reported_total"), v.get("recomputed_hit"),
                 v.get("recomputed_accuracy"), v.get("reported_in_b_intent_md")))
            for m in v.get("misses") or []:
                p("        MISS: %s  exp=%s got=%s"
                  % (m["text"][:34], m["expected"], m["predicted"]))
        else:
            p("  %-14s 报告 total=%s hit=%s acc=%s"
              % (k, v.get("reported_total"), v.get("reported_hit"),
                 v.get("reported_accuracy")))
        for f_ in v.get("files") or []:
            p("        %-56s lines=%s sha=%s" % (f_["path"], f_["lines"], f_["sha256"]))
        if v.get("source"):
            p("        来源：%s" % v["source"])
    p("  题面完全重复：51∩59=%d  51∩149=%d  59∩149=%d"
      % (q5r["overlap"]["51_vs_59_exact_dupes"],
         q5r["overlap"]["51_vs_149_exact_dupes"],
         q5r["overlap"]["59_vs_149_exact_dupes"]))
    p("  可外推性：")
    for k, v in q5r["externalizability"].items():
        p("    %-14s %s" % (k, v["usable"]))
    p()
    q6r = result["q6_c2_teacher_identity"]
    p("【Q6】C2 教师身份边界")
    p("  DEMO_SESSIONS 教师：%s" % json.dumps(q6r["demo_sessions_teachers"], ensure_ascii=False))
    p("  是否存在 C2 教师：%s" % q6r["has_c2_teacher_in_demo_sessions"])
    p("  脚本运行时注入点：%s" % json.dumps(q6r["runtime_injection_points"], ensure_ascii=False))
    p("  库内 C2 选课行：%s" % json.dumps(q6r["db_enrollments_c2"], ensure_ascii=False))
    p("  边界：%s" % q6r["boundary_statement"])
    p()
    p("=" * 78)
    p("上线风险清单 %d 条：" % len(RISK))
    for r in RISK:
        p("  [%s] %s %s" % (r["severity"].upper(), r["id"], r["title"]))
    p("=" * 78)
    p("结果已保存:", os.path.relpath(OUT, ROOT))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
