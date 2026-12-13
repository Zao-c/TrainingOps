# -*- coding: utf-8 -*-
"""原型：证据精选打分与 A2/A3 对照（离线，纯函数）。"""
import json, os, re, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from src.rag import dimensions as DIMS

D = os.path.join("reports", "phase-01", "round21d-a-candidates.json")
subs = json.load(open(D, encoding="utf-8"))["subs"]

CJK = re.compile(r"[\u4e00-\u9fff]")
STOP = set("的了和与及是在有对为把被从到对于把将如何什么怎么哪些哪个一般可以需要应该")

def bigrams(s):
    return [s[i:i+2] for i in range(len(s)-1) if CJK.fullmatch(s[i]) and CJK.fullmatch(s[i+1])]

def clean(q):
    return re.sub(r"[^\u4e00-\u9fffA-Za-z0-9]", "", q or "")

def text_of(c):
    return ((c.get("heading") or "") + " " + (c.get("context_text") or "") + " "
            + (c.get("body_text") or "") + " " + (c.get("notes_text") or "")).lower()

def query_terms(q):
    """查询实义 bigram（去掉停用字组合）。"""
    cb = bigrams(clean(q))
    return [b for b in cb if not (set(b) & STOP)]

def score_candidate(q, c, df=None):
    t = text_of(c)
    terms = query_terms(q)
    if not terms: return 0.0
    cov = sum(1 for b in terms if b in t) / float(len(terms))
    return cov

def gt_hit(c, exp): return c["chunk_id"] in set(exp)

ans = [r for r in subs if r["answerable"]]
for k in (3,):
    for thresh in ("all",):
        pass

# A2: 纯截断
a2 = sum(1 for r in ans if any(p < 3 for p in r["gt_positions"]))
# 原型 A3：按 bigram 覆盖分排序取前 3
rescued = 0; lost = 0; rows = []
for r in ans:
    cands = r["candidates"]
    if not cands: continue
    scored = sorted(cands, key=lambda c: (-score_candidate(r["sub_query"], c), c["position"]))
    top3 = scored[:3]
    hit = any(gt_hit(c, r["expected"]) for c in top3)
    old = any(p < 3 for p in r["gt_positions"])
    if hit and not old: rescued += 1
    if old and not hit: lost += 1
    rows.append((r["sample_id"], r["sub_id"], old, hit, r["sub_query"]))
a3 = a2 + rescued - lost
print("有答案 %d" % len(ans))
print("A2 纯截断top3 = %d/%d = %.4f" % (a2, len(ans), a2/float(len(ans))))
print("原型A3 bigram覆盖排序top3 = %d/%d = %.4f" % (a3, len(ans), a3/float(len(ans))))
print("救回 %d, 丢失 %d" % (rescued, lost))
print("\n丢失案例:")
for sid, sub, old, hit, q in rows:
    if old and not hit: print("  %s/%s %s" % (sid, sub, q))
print("\n救回案例:")
n=0
for sid, sub, old, hit, q in rows:
    if hit and not old:
        n+=1
        if n<=8: print("  %s/%s %s" % (sid, sub, q))
