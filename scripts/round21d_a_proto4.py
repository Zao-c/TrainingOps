# -*- coding: utf-8 -*-
"""原型 v4：问式类型匹配（枚举/步骤/属性/专名）叠加。"""
import json, os, re, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from src.rag import dimensions as DIMS

D = os.path.join("reports", "phase-01", "round21d-a-candidates.json")
subs = json.load(open(D, encoding="utf-8"))["subs"]
CJK = re.compile(r"[\u4e00-\u9fff]")
ASCIIW = re.compile(r"[A-Za-z][A-Za-z0-9_]{1,}")
STOP = set("的了和与及是在有对为把被从到对于把将如何什么怎么哪些哪个一般可以需要应该")
TALK = ("我们","你们","大家","课堂","学生","教师","同学","教学","建议")

def norm(s):
    s = re.sub(r"\s+", "", (s or "").lower())
    return re.sub(r"\d+", "#", s)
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

# 问式类型
def q_enumerate(q): return any(w in q for w in ("哪几种","哪几个","哪些","几类","几个","分别","几种","几个数"))
def q_steps(q): return any(w in q for w in ("步骤","顺序","先后","流程","怎么做","怎么接","如何接","怎么排查","顺序是"))
def q_gap(q): return any(w in q for w in ("区别","不同","为什么","原因","作用","特点","原理"))
ENUM_MARK = re.compile(r"[①②③④⑤⑥⑦⑧]|(?:\d+[\.、])|分[两三四五六]|有[两三四五六]种")
STEP_MARK = re.compile(r"先|再|然后|最后|接着|第一步|第二步|顺序|→|->")
GAP_MARK = re.compile(r"区别|不同|而|但|相比|作用|原因|特点")

def score(q, c, w_talk=2.0, w_enum=0.0, w_step=0.0, w_gap=0.0):
    t = body_of(c); ft = fulltext(c)
    s = cov(q, t) - w_talk * talk_pen(c)
    if q_enumerate(q) and w_enum: s += w_enum if ENUM_MARK.search(t) else -w_enum*0.5
    if q_steps(q) and w_step: s += w_step if STEP_MARK.search(t) else -w_step*0.5
    if q_gap(q) and w_gap: s += w_gap if GAP_MARK.search(t) else 0.0
    # 专名精确：问句中的 ASCII 专名必须出现
    names = set(ASCIIW.findall(q or ""))
    if names:
        low = ft.lower()
        hit = sum(1 for n in names if n.lower() in low)
        s += 0.15 * (hit/float(len(names)))
    return s

def evaluate(scorefn, k, name):
    ans=[r for r in subs if r["answerable"]]
    hit=resc=lost=dgt=0
    for r in ans:
        cands=r["candidates"]; exp=set(r["expected"])
        old=any(p<k for p in r["gt_positions"])
        order=sorted(range(len(cands)), key=lambda i:(-scorefn(r["sub_query"],cands[i]),i))[:k]
        got=any(cands[i]["chunk_id"] in exp for i in order)
        hit+=got
        if got and not old: resc+=1
        if old and not got: lost+=1
        if (exp & {c["chunk_id"] for c in cands}) and not got: dgt+=1
    print("%-40s k=%d = %d/69 = %.4f 救回%d 丢失%d 误删GT=%d"
          % (name,k,hit,hit/69.0,resc,lost,dgt))
    return hit

evaluate(lambda q,c: score(q,c,2.0), 3, "D 套话惩罚(基线)")
evaluate(lambda q,c: score(q,c,2.0,w_enum=0.10), 3, "+枚举问匹配")
evaluate(lambda q,c: score(q,c,2.0,w_step=0.10), 3, "+步骤问匹配")
evaluate(lambda q,c: score(q,c,2.0,w_gap=0.10), 3, "+对比/原理问匹配")
evaluate(lambda q,c: score(q,c,2.0,0.10,0.10,0.10), 3, "+全部问式匹配")
for wt in (1.0,1.5,2.5,3.0,4.0):
    evaluate(lambda q,c: score(q,c,wt,0.10,0.10,0.10), 3, "套话权重 %.1f" % wt)
