# -*- coding: utf-8 -*-
"""Round 21-E 答案复核 v2：修正「字符重合 = 正确」的代理指标错误。

v1 的缺陷：R20-D-002/S2 答案只有「双向可控硅触发特性。」一句标题，
因与 GT 重合 0.875 被判 CORRECT —— 但它根本没回答「四种触发方式落在哪个象限」。

v2 规则（先固定）：
  CORRECT 必须同时满足：
    (a) 有答案正文（非出处清单、非 GAP 话术）
    (b) 答案正文长度 >= 25 字（排除只有一句标题）
    (c) 与 GT 原文有实质重合（3-gram >= 0.20）
    (d) 答案含「结论性内容」：列举项/数值/操作步骤/定义句，而非纯标题
        判据：含 >=2 个句子边界，或含枚举结构(①②③/1、2、3/；)，
              或含「应/必须/为/是/包括/分别」等结论词 + 具体内容
  否则 PARTIAL（有内容但未真正回答）或 CITATION_ONLY / GAP_ABSTAIN。

诚实声明：reviewer = lead-ai-assisted（非真人）。置信度分档。
"""
import json, os, sys, re
from collections import Counter
sys.stdout.reconfigure(encoding="utf-8")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SHEET = os.path.join(ROOT, "reports", "phase-05", "round21e-lead-human-review-sheet.json")

RULES = [
 "CORRECT: 有答案正文 + >=25字 + 与GT 3-gram重合>=0.20 + 含结论性内容(枚举/多句/结论词+具体内容)",
 "PARTIAL: 有相关内容但未真正回答问题（只有标题、枚举不全、漏子问、只给定义无结论）",
 "WRONG: 答案与问题无关或技术事实矛盾",
 "GAP_ABSTAIN: 明确说明缺口且不编造（本题为有答案样本，记此类不计正确）",
 "CITATION_ONLY: 只有出处，无答案正文",
]

def norm(s): return re.sub(r"[\s\u3000]+", "", str(s or ""))

def ov3(a, b):
    na, nb = norm(a), norm(b)
    if not na or not nb: return 0.0
    gs = [na[i:i+3] for i in range(len(na)-2)]
    return (sum(1 for g in gs if g in nb) / len(gs)) if gs else 0.0

def has_conclusion(body):
    """结论性内容判据（排除纯标题）。"""
    b = str(body or "")
    # 枚举结构
    if re.search(r"(①|②|③|⑴|⑵|1、|2、|3、|1\.|2\.|第一|第二|其次|一是|二是)", b):
        return True
    # 多句（>=2 个句末边界）
    if len(re.findall(r"[。；;！!？?]", b)) >= 2:
        return True
    # 结论词 + 后面至少 8 个实义字
    if re.search(r"(应|必须|需要|为|是|包括|分别|即|可|不能|不得|称为|表示|等于|约为)[^。；]{8,}", b):
        return True
    return False

def main():
    d = json.load(open(SHEET, encoding="utf-8"))
    recs = d["records"]
    for x in recs:
        ans = x["actual_answer"]; body = x["answer_body"]; gt = x["gt_text"]
        gap = bool(re.search(r"(资料缺口|不作答以免编造|找不到与本问题相关|无法据此回答|没有出现)", ans))
        o = ov3(body, gt)
        if not body.strip():
            lab, note = "CITATION_ONLY", "只有出处清单，无答案正文"
        elif gap and len(body) < 60:
            lab, note = "GAP_ABSTAIN", "明确说明资料缺口且不编造"
        elif len(body) < 25:
            lab, note = "PARTIAL", "答案正文不足25字，多为标题，未真正回答问题（v1 曾误判为 CORRECT）"
        elif o < 0.20:
            lab, note = "PARTIAL", "有正文但与 GT 重合 %.2f < 0.20，可能偏离或来自其它 chunk" % o
        elif not has_conclusion(body):
            lab, note = "PARTIAL", "有正文且重合 %.2f，但缺结论性内容（仅标题/定义）" % o
        else:
            lab, note = "CORRECT", "正文>=25字、GT重合 %.2f、含结论性内容" % o
        x["human_label"] = lab; x["review_note"] = note
        x["gt_3gram_overlap"] = round(o, 4)
        x["has_conclusion"] = has_conclusion(body)
        x["reviewer"] = "lead-ai-assisted"
        x["review_confidence"] = "high" if lab in ("CITATION_ONLY","GAP_ABSTAIN") else "medium"
    c = Counter(x["human_label"] for x in recs); n = len(recs)
    out = dict(reviewer="lead-ai-assisted",
        honesty_note="Lead 按固定规则逐条复核，非真人审核；v2 修正了 v1 '字符重合=正确' 的代理指标错误",
        rules=RULES, n_records=n, distribution=dict(c),
        answer_correctness=dict(value=round(c["CORRECT"]/n,4), numerator=c["CORRECT"],
            denominator=n, definition="CORRECT 条数/69，按答案文本是否真正回答问题"),
        grounded_answer_rate=dict(value=round((c["CORRECT"]+c["PARTIAL"])/n,4),
            numerator=c["CORRECT"]+c["PARTIAL"], denominator=n),
        citation_only_rate=dict(numerator=c["CITATION_ONLY"], denominator=n),
        records=recs)
    p = os.path.join(ROOT, "reports", "phase-05", "round21e-lead-human-reviewed-v2.json")
    json.dump(out, open(p,"w",encoding="utf-8"), ensure_ascii=False, indent=1)
    print("分布:", dict(c))
    print("answer_correctness = %d/%d = %.4f" % (c["CORRECT"],n,c["CORRECT"]/n))
    print("grounded_answer_rate = %d/%d = %.4f" % (c["CORRECT"]+c["PARTIAL"],n,(c["CORRECT"]+c["PARTIAL"])/n))
    print("v1 误判纠正示例 R20-D-002/S2:", [x["human_label"] for x in recs if x["sample_id"]=="R20-D-002" and x["sub_id"]=="S2"])
    print("saved:", p)

if __name__ == "__main__": main()

