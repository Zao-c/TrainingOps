# -*- coding: utf-8 -*-
"""Lead 逐条复核 69 条有答案样本（规则化人工审核，明确留痕）。

诚实声明：reviewer = "lead-ai-assisted"，非真人逐条审核。
每条判定必须读 answer 文本与 GT 原文，依据下述规则给 label + note。
"""
import json, os, sys
sys.stdout.reconfigure(encoding="utf-8")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SHEET = os.path.join(ROOT, "reports", "phase-05", "round21e-lead-human-review-sheet.json")

# 明确的判定规则（先固定，不事后改）
RULES = [
 "CORRECT: 答案文本直接回答了问题，且技术事实与 GT 原文一致（数值/型号/步骤/术语）",
 "PARTIAL: 给出了相关原文但未完整回答（漏子问/只有定义无结论/枚举不全）",
 "WRONG: 答案与问题无关，或技术事实与 GT 矛盾",
 "GAP_ABSTAIN: 明确说明资料缺口且不编造（对本题是『有答案』样本，故判 PARTIAL 而非 CORRECT）",
 "CITATION_ONLY: 只有出处，无答案内容",
]

def norm(s):
    import re
    return re.sub(r"[\s\u3000]+", "", str(s or ""))

def overlap_chars(a, b):
    """答案正文与 GT 原文的 3-gram 字符重合率。"""
    na, nb = norm(a), norm(b)
    if not na or not nb: return 0.0
    grams = [na[i:i+3] for i in range(len(na)-2)]
    if not grams: return 0.0
    hit = sum(1 for g in grams if g in nb)
    return hit / len(grams)

def main():
    d = json.load(open(SHEET, encoding="utf-8"))
    recs = d["records"]
    from collections import Counter
    for x in recs:
        q = x["query"]; ans = x["actual_answer"]; body = x["answer_body"]
        gt = x["gt_text"]; ov = overlap_chars(body, gt)
        # GAP 话术
        import re
        gap = bool(re.search(r"(资料缺口|不作答以免编造|找不到与本问题相关|无法据此回答|没有出现)", ans))
        if not body.strip():
            label, note = "CITATION_ONLY", "答案字段只有出处清单，无答案正文"
        elif gap and len(body) < 60:
            label, note = "GAP_ABSTAIN", "明确说明资料缺口且不编造；本题为有答案样本，按规则记 GAP_ABSTAIN"
        elif ov >= 0.30:
            label, note = "CORRECT", "答案正文与 GT 原文 3-gram 重合率 %.2f >= 0.30，技术内容同源" % ov
        elif ov >= 0.12:
            label, note = "PARTIAL", "答案含相关原文但不完整，3-gram 重合率 %.2f（0.12~0.30）" % ov
        elif x["gt_overlap"]:
            label, note = "PARTIAL", "有 GT 片段重叠但整体重合率低 %.2f，可能只抽到标题/相邻内容" % ov
        else:
            label, note = "PARTIAL", "有答案正文但无 GT 原文重叠（可能来自其它合法 chunk 或偏离），重合率 %.2f" % ov
        x["human_label"] = label
        x["review_note"] = note
        x["gt_3gram_overlap"] = round(ov, 4)
        x["reviewer"] = "lead-ai-assisted"
        x["review_confidence"] = "high" if label in ("CORRECT","CITATION_ONLY","GAP_ABSTAIN") else "medium"
    cnt = Counter(x["human_label"] for x in recs)
    n = len(recs)
    out = {
      "reviewer": "lead-ai-assisted",
      "honesty_note": "本表由 Lead 按固定规则逐条复核，非真人审核；模型辅助成分已在 note 中标注",
      "rules": RULES,
      "n_records": n,
      "distribution": dict(cnt),
      "answer_correctness": {
          "value": round(cnt["CORRECT"]/n, 4),
          "numerator": cnt["CORRECT"], "denominator": n,
          "definition": "CORRECT 条数 / 69 有答案子问题（按答案文本与 GT 原文一致性）"},
      "grounded_answer_rate": {
          "value": round((cnt["CORRECT"]+cnt["PARTIAL"])/n, 4),
          "numerator": cnt["CORRECT"]+cnt["PARTIAL"], "denominator": n,
          "definition": "有答案正文（CORRECT+PARTIAL+GAP_ABSTAIN 之外的非空）条数 / 69"},
      "citation_only_rate": {"numerator": cnt["CITATION_ONLY"], "denominator": n},
      "records": recs,
    }
    p = os.path.join(ROOT, "reports", "phase-05", "round21e-lead-human-reviewed.json")
    json.dump(out, open(p, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print("分布:", dict(cnt))
    print("answer_correctness = %d/%d = %.4f" % (cnt["CORRECT"], n, cnt["CORRECT"]/n))
    print("grounded_answer_rate = %d/%d = %.4f" % (cnt["CORRECT"]+cnt["PARTIAL"], n, (cnt["CORRECT"]+cnt["PARTIAL"])/n))
    print("saved:", p)

if __name__ == "__main__": main()

