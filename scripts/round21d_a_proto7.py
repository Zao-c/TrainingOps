# -*- coding: utf-8 -*-
"""原型 v7：候选集内 IDF 加权覆盖（不引入任何领域同义词表）。"""
import json, os, re, sys, math
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
D = os.path.join("reports", "phase-01", "round21d-a-candidates.json")
subs = json.load(open(D, encoding="utf-8"))["subs"]
CJK = re.compile(r"[\u4e00-\u9fff]")
STOP = set("的了和与及是在有对为把被从到对于把将如何什么怎么哪些哪个一般可以需要应该")
TALK = ("我们","你们","大家","课堂","学生","教师","同学","教学","建议")
def norm(s):
    s=re.sub(r"\s+","",(s or "").lower()); return re.sub(r"\d+","#",s)
def bigrams(s): return [s[i:i+2] for i in range(len(s)-1) if CJK.fullmatch(s[i]) and CJK.fullmatch(s[i+1])]
def clean(q): return re.sub(r"[^\u4e00-\u9fffA-Za-z0-9]","",q or "")
def body_of(c): return (c.get("context_text") or "")+" "+(c.get("body_text") or "")
def fulltext(c): return (c.get("heading") or "")+" "+body_of(c)+" "+(c.get("notes_text") or "")
def qterms(q): return [b for b in bigrams(norm(clean(q))) if not (set(b)&STOP)]
def talk(c):
    t=norm(fulltext(c)); n=len(t) or 1
    return sum(t.count(w) for w in TALK)/float(n)

def idf_map(cands):
    N=len(cands)
    df={}
    for c in cands:
        t=norm(body_of(c))
        for b in set(bigrams(t)):
            df[b]=df.get(b,0)+1
    return {b: math.log((N+1.0)/(v+1.0))+1.0 for b,v in df.items()}

def cov_weighted(q,c,idf):
    terms=qterms(q); tn=norm(body_of(c))
    if not terms: return 0.0
    tw=0.0; got=0.0
    for b in terms:
        w=idf.get(b,1.0); tw+=w
        if b in tn: got+=w
    return got/tw if tw else 0.0

def make(use_idf, w_talk):
    def f(q,c,cands=None,idf=None):
        base = cov_weighted(q,c,idf) if use_idf else cov(q,c)
        return base - w_talk*talk(c)
    return f

def cov(q,c):
    terms=qterms(q); tn=norm(body_of(c))
    return sum(1 for b in terms if b in tn)/float(len(terms)) if terms else 0.0

def run(name, k=3, use_idf=False, w_talk=2.0):
    ans=[r for r in subs if r["answerable"]]
    hit=resc=lost=0
    for r in ans:
        c=r["candidates"]; exp=set(r["expected"])
        idf=idf_map(c) if use_idf else None
        old=any(p<k for p in r["gt_positions"])
        def sc(x):
            return (cov_weighted(r["sub_query"],x,idf) if use_idf else cov(r["sub_query"],x)) - w_talk*talk(x)
        order=sorted(range(len(c)),key=lambda i:(-sc(c[i]),i))[:k]
        got=any(c[i]["chunk_id"] in exp for i in order)
        hit+=got
        if got and not old: resc+=1
        if old and not got: lost+=1
    print("%-44s k=%d = %d/69 = %.4f 救回%d 丢失%d" % (name,k,hit,hit/69.0,resc,lost))
    return hit

run("D 无IDF 套话2.0", 3, False, 2.0)
run("G IDF 套话2.0", 3, True, 2.0)
for wt in (0.0,1.0,1.5,2.5):
    run("G IDF 套话%.1f" % wt, 3, True, wt)
for wt in (1.0,2.0):
    run("G IDF 套话%.1f" % wt, 5, True, wt)
