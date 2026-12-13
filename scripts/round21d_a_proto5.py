# -*- coding: utf-8 -*-
"""原型 v5：近重复副本抑制（同正文多副本只留一条代表）。"""
import json, os, re, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from src.rag import dimensions as DIMS

D = os.path.join("reports", "phase-01", "round21d-a-candidates.json")
subs = json.load(open(D, encoding="utf-8"))["subs"]
CJK = re.compile(r"[\u4e00-\u9fff]")
STOP = set("的了和与及是在有对为把被从到对于把将如何什么怎么哪些哪个一般可以需要应该")
TALK = ("我们","你们","大家","课堂","学生","教师","同学","教学","建议")

def norm(s):
    s = re.sub(r"\s+", "", (s or "").lower()); return re.sub(r"\d+", "#", s)
def bigrams(s): return [s[i:i+2] for i in range(len(s)-1) if CJK.fullmatch(s[i]) and CJK.fullmatch(s[i+1])]
def clean(q): return re.sub(r"[^\u4e00-\u9fffA-Za-z0-9]", "", q or "")
def body_of(c): return (c.get("context_text") or "") + " " + (c.get("body_text") or "")
def fulltext(c): return (c.get("heading") or "")+" "+body_of(c)+" "+(c.get("notes_text") or "")
def qterms(q): return [b for b in bigrams(norm(clean(q))) if not (set(b) & STOP)]
def cov(q,t):
    terms=qterms(q); tn=norm(t)
    return sum(1 for b in terms if b in tn)/float(len(terms)) if terms else 0.0
def talk_pen(c):
    t=norm(fulltext(c)); n=len(t) or 1
    return sum(t.count(w) for w in TALK)/float(n)
def sim(a,b):
    A=set(bigrams(norm(body_of(a)))); B=set(bigrams(norm(body_of(b))))
    if not A or not B: return 0.0
    return len(A&B)/float(len(A|B))

def score(q,c): return cov(q, body_of(c)) - 2.0*talk_pen(c)

def select(q, cands, k, dedupe_th=None):
    n=len(cands); sc=[score(q,c) for c in cands]
    order=sorted(range(n), key=lambda i:(-sc[i], i))
    if dedupe_th is None:
        return sorted(order[:k])
    chosen=[]
    for i in order:
        if any(sim(cands[i], cands[j])>=dedupe_th for j in chosen):
            continue
        chosen.append(i)
        if len(chosen)>=k: break
    return sorted(chosen)

def evaluate(k, dedupe_th, name):
    ans=[r for r in subs if r["answerable"]]
    hit=resc=lost=dgt=0; misses=[]
    for r in ans:
        cands=r["candidates"]; exp=set(r["expected"])
        old=any(p<k for p in r["gt_positions"])
        sel=select(r["sub_query"], cands, k, dedupe_th)
        got=any(cands[i]["chunk_id"] in exp for i in sel)
        hit+=got
        if got and not old: resc+=1
        if old and not got: lost+=1
        if (exp & {c["chunk_id"] for c in cands}) and not got:
            dgt+=1; misses.append((r["sample_id"],r["sub_id"],r["gt_positions"]))
    print("%-36s k=%d = %d/69 = %.4f 救回%d 丢失%d 误删GT=%d"
          % (name,k,hit,hit/69.0,resc,lost,dgt))
    return hit, misses

print("近重复规模检测:")
ans=[r for r in subs if r["answerable"]]
dup_counts=[]
for r in ans:
    c=r["candidates"]
    for i in range(len(c)):
        same=sum(1 for j in range(len(c)) if j!=i and sim(c[i],c[j])>=0.85)
        dup_counts.append(same)
print("  候选平均近重复同伴数 %.2f" % (sum(dup_counts)/float(len(dup_counts))))
print()
evaluate(3, None, "无去重")
for th in (0.80,0.85,0.90,0.95):
    evaluate(3, th, "近重复抑制 th=%.2f" % th)
print()
for th in (0.85,):
    for k in (3,5):
        evaluate(k, th, "k=%d th=%.2f" % (k,th))
