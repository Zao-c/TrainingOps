
# -*- coding: utf-8 -*-
"""Round 21-F Lead: 白名单开启前后「同口径」答案正确率对比。

问题：19/69 是自动分级口径，38/69 是人工复核 v2 口径，两者不可直接比较。
做法：把 v2 人工复核规则原样套用到白名单开启（V2_RAG_STUDENT_QA_ONLY=1）的答案上，
     得到与 38/69 完全同口径的对比数字。
"""
import json, os, re, sys
from collections import Counter
sys.stdout.reconfigure(encoding="utf-8")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(ROOT)

SHEET = "reports/phase-05/round21e-lead-human-review-sheet.json"
WL_ON = "reports/phase-05/round21e-lead-answers-answer.json"     # whitelist ON
WL_OFF = "reports/phase-05/round21e-lead-answers-v2-grounded.json"  # whitelist OFF (v2)

def norm(s): return re.sub(r"[\s\u3000]+", "", str(s or ""))
def ov3(a, b):
    na, nb = norm(a), norm(b)
    if not na or not nb: return 0.0
    gs = [na[i:i+3] for i in range(len(na)-2)]
    return (sum(1 for g in gs if g in nb) / len(gs)) if gs else 0.0

def has_conclusion(body):
    b = str(body or "")
    if re.search(r"(①|②|③|⑴|⑵|1、|2、|3、|1\.|2\.|第一|第二|其次|一是|二是)", b): return True
    if len(re.findall(r"[。；;！!？?]", b)) >= 2: return True
    if re.search(r"(应|必须|需要|为|是|包括|分别|即|可|不能|不得|称为|表示|等于|约为)[^。；]{8,}", b): return True
    return False

def classify(ans, body, gt):
    gap = bool(re.search(r"(资料缺口|不作答以免编造|找不到与本问题相关|无法据此回答|没有出现)", str(ans or "")))
    o = ov3(body, gt)
    if not str(body or "").strip(): return "CITATION_ONLY", o, "只有出处清单，无答案正文"
    if gap and len(body) < 60:      return "GAP_ABSTAIN", o, "明确说明资料缺口且不编造"
    if len(body) < 25:              return "PARTIAL", o, "答案正文不足25字"
    if o < 0.20:                    return "PARTIAL", o, "与GT重合<0.20"
    if not has_conclusion(body):    return "PARTIAL", o, "缺结论性内容"
    return "CORRECT", o, "正文>=25字+GT重合>=0.20+含结论"

def gt_map():
    d = json.load(open(SHEET, encoding="utf-8"))
    m = {}
    for r in d["records"]:
        m[(r["sample_id"], r["sub_id"])] = r.get("gt_text") or ""
    return m

def score(path, gm, label):
    d = json.load(open(path, encoding="utf-8"))
    rows = [r for r in d["rows"] if r.get("answerable")]
    out = []
    for r in rows:
        k = (r["sample_id"], r["sub_id"])
        gt = gm.get(k, "")
        lab, o, note = classify(r.get("answer"), r.get("body") or "", gt)
        out.append(dict(sample_id=r["sample_id"], sub_id=r["sub_id"], q=r.get("q"),
                        answer=r.get("answer"), body=r.get("body") or "",
                        gt_text=gt, human_label=lab, gt_3gram_overlap=round(o,4),
                        review_note=note, n_cit=r.get("n_cit"), auto_cls=r.get("cls")))
    c = Counter(x["human_label"] for x in out); n = len(out)
    print("== %s  n=%d" % (label, n))
    print("   distribution:", dict(c))
    print("   answer_correctness = %d/%d = %.4f" % (c["CORRECT"], n, c["CORRECT"]/n))
    print("   grounded_rate      = %d/%d = %.4f" % (c["CORRECT"]+c["PARTIAL"], n, (c["CORRECT"]+c["PARTIAL"])/n))
    return dict(label=label, n=n, distribution=dict(c),
                answer_correctness=dict(numerator=c["CORRECT"], denominator=n,
                                        value=round(c["CORRECT"]/n,4)),
                records=out)

gm = gt_map()
print("GT map size:", len(gm))
off = score(WL_OFF, gm, "whitelist OFF (v2-grounded)")
on  = score(WL_ON,  gm, "whitelist ON  (answers-answer)")

# 交集对比：同口径下白名单开/关各题判定差异
offm = {(x["sample_id"], x["sub_id"]): x for x in off["records"]}
onm  = {(x["sample_id"], x["sub_id"]): x for x in on["records"]}
common = set(offm) & set(onm)
flip = []
for k in sorted(common):
    a, b = offm[k]["human_label"], onm[k]["human_label"]
    if a != b:
        flip.append(dict(sample_id=k[0], sub_id=k[1], off=a, on=b,
                         off_body=offm[k]["body"][:60], on_body=onm[k]["body"][:60]))
print("\n交集 %d 条；判定翻转 %d 条" % (len(common), len(flip)))
for f in flip[:12]: print("   ", f["sample_id"], f["sub_id"], f["off"], "->", f["on"])

out = dict(generated_for="Round 21-F / RAG-ANSWER-QUALITY-06 (Lead)",
           purpose="以同一 v2 人工复核口径对比白名单开启前后的答案正确率",
           rules_source="scripts/eval_round21e_human_review_v2.py (逐字复用判定逻辑)",
           reviewer="lead-ai-assisted (非真人审核)",
           whitelist_off=dict(n=off["n"], distribution=off["distribution"],
                              answer_correctness=off["answer_correctness"]),
           whitelist_on=dict(n=on["n"], distribution=on["distribution"],
                             answer_correctness=on["answer_correctness"]),
           flip_count=len(flip), flips=flip,
           records_off=off["records"], records_on=on["records"])
json.dump(out, open("reports/phase-05/round21f-lead-whitelist-ab.json","w",encoding="utf-8"),
          ensure_ascii=False, indent=1)
print("\nsaved reports/phase-05/round21f-lead-whitelist-ab.json")
