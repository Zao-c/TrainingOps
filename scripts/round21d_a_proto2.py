# -*- coding: utf-8 -*-
"""原型 v2：覆盖度 + 内容去重(MMR) + 维度门控，多方案对照。"""
import json, os, re, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from src.rag import dimensions as DIMS
from src.rag import retrieval as RET

D = os.path.join("reports", "phase-01", "round21d-a-candidates.json")
subs = json.load(open(D, encoding="utf-8"))["subs"]
CJK = re.compile(r"[\u4e00-\u9fff]")
STOP = set("的了和与及是在有对为把被从到对于把将如何什么怎么哪些哪个一般可以需要应该")

def bigrams(s):
    return [s[i:i+2] for i in range(len(s)-1) if CJK.fullmatch(s[i]) and CJK.fullmatch(s[i+1])]

def clean(q): return re.sub(r"[^\u4e00-\u9fffA-Za-z0-9]", "", q or "")

def text_of(c):
    return ((c.get("heading") or "") + " " + (c.get("context_text") or "") + " "
            + (c.get("body_text") or "") + " " + (c.get("notes_text") or "")).lower()

def qterms(q):
    return [b for b in bigrams(clean(q)) if not (set(b) & STOP)]

def coverage(q, c):
    t = text_of(c); terms = qterms(q)
    if not terms: return 0.0
    return sum(1 for b in terms if b in t) / float(len(terms))

def sim(a, b):
    """两候选正文相似度：bigram Jaccard（用于去重）。"""
    A = set(bigrams(text_of(a))); B = set(bigrams(text_of(b)))
    if not A or not B: return 0.0
    return len(A & B) / float(len(A | B))

def select(q, cands, k, use_dedupe=True, dedupe_th=0.55, use_dim=True):
    if not cands: return []
    t_all = [text_of(c) for c in cands]
    base = [coverage(q, c) for c in cands]
    dims = DIMS.extract_dimensions(q)
    value_q = DIMS.is_value_question(q) and not DIMS.is_concept_question(q) and not DIMS.is_calculation_question(q)
    bonus = [0.0]*len(cands)
    if use_dim and dims and value_q:
        core, mod = DIMS.split_dimensions(dims)
        check = core if core else mod
        for i, t in enumerate(t_all):
            cov = [d for d in check if DIMS.dimension_covered(d, t)]
            # 问值型：完全没覆盖所问属性 -> 不能算支持
            if check and not cov:
                bonus[i] -= 0.35
            else:
                bonus[i] += 0.10 * (len(cov)/float(len(check)))
    scores = [b+x for b,x in zip(base,bonus)]
    chosen = []; remain = list(range(len(cands)))
    while remain and len(chosen) < k:
        best, bestv = None, None
        for i in remain:
            v = scores[i]
            if use_dedupe and chosen:
                mx = max(sim(cands[i], cands[j]) for j in chosen)
                if mx >= dedupe_th:
                    v -= 0.60   # 近重复：直接压到最低
            if bestv is None or v > bestv:
                best, bestv = i, v
        chosen.append(best); remain.remove(best)
    return sorted(chosen)  # 保持原排名顺序输出

def evaluate(k, **kw):
    ans = [r for r in subs if r["answerable"]]
    hit = 0; resc = 0; lost = 0; dropped_gt = 0
    detail = []
    for r in ans:
        cands = r["candidates"]
        exp = set(r["expected"])
        old = any(p < k for p in r["gt_positions"])
        sel = select(r["sub_query"], cands, k, **kw)
        got = any(cands[i]["chunk_id"] in exp for i in sel)
        if got: hit += 1
        if got and not old: resc += 1
        if old and not got: lost += 1
        # 精选是否误删 GT：GT 在候选里但没被选中
        if exp & {c["chunk_id"] for c in cands} and not got:
            dropped_gt += 1
        detail.append((r["sample_id"], r["sub_id"], old, got))
    return hit, len(ans), resc, lost, dropped_gt, detail

print("=" * 90)
print("方案对照（分母 69 有答案子问题；k=3 对应 A3，k=5 对应 A4）")
print("=" * 90)
base3 = sum(1 for r in subs if r["answerable"] and any(p < 3 for p in r["gt_positions"]))
print("A2 纯截断 top3        = %d/69 = %.4f" % (base3, base3/69.0))
for name, kw in [
    ("V1 覆盖度排序", dict(use_dedupe=False, use_dim=False)),
    ("V2 覆盖+去重", dict(use_dedupe=True, use_dim=False)),
    ("V3 覆盖+去重+维度", dict(use_dedupe=True, use_dim=True)),
]:
    for k in (3, 5):
        hit, n, resc, lost, dgt, _ = evaluate(k, **kw)
        print("%-22s k=%d = %d/%d = %.4f  救回%d 丢失%d 误删GT=%d"
              % (name, k, hit, n, hit/float(n), resc, lost, dgt))
print()
print("纯截断 k=5            = %d/69 = %.4f"
      % (sum(1 for r in subs if r["answerable"] and any(p < 5 for p in r["gt_positions"])),))
