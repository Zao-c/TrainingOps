# -*- coding: utf-8 -*-
"""原型 v6：
1) 等价副本口径（内容完全相同但 chunk_id 不同）——量化测量伪影；
2) 知识区/讲解区切分——教师元话语页面不应挤占前排。
"""
import json, os, re, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
D = os.path.join("reports", "phase-01", "round21d-a-candidates.json")
subs = json.load(open(D, encoding="utf-8"))["subs"]
CJK = re.compile(r"[\u4e00-\u9fff]")
STOP = set("的了和与及是在有对为把被从到对于把将如何什么怎么哪些哪个一般可以需要应该")
TALK = ("我们","你们","大家","课堂","学生","教师","同学","教学","建议")
META = re.compile(r"【教学定位】|【教师怎么说】|【建议时间】|【本页可这样讲】|【接上页|教学过程（|教学环节|时间分配|学生活动|教师活动|课时|教学目标|审核|审核人|备注")

def norm(s):
    s = re.sub(r"\s+","",(s or "").lower()); return re.sub(r"\d+","#",s)
def bigrams(s): return [s[i:i+2] for i in range(len(s)-1) if CJK.fullmatch(s[i]) and CJK.fullmatch(s[i+1])]
def clean(q): return re.sub(r"[^\u4e00-\u9fffA-Za-z0-9]","",q or "")
def body_of(c): return (c.get("context_text") or "")+" "+(c.get("body_text") or "")
def fulltext(c): return (c.get("heading") or "")+" "+body_of(c)+" "+(c.get("notes_text") or "")
def qterms(q): return [b for b in bigrams(norm(clean(q))) if not (set(b)&STOP)]
def cov(q,t):
    terms=qterms(q); tn=norm(t)
    return sum(1 for b in terms if b in tn)/float(len(terms)) if terms else 0.0
def talk(c):
    t=norm(fulltext(c)); n=len(t) or 1
    return sum(t.count(w) for w in TALK)/float(n)

def knowledge_zone(c):
    """取页面自己的知识行（截断到第一个教学元话语标记之前）。"""
    t = (c.get("context_text") or "")
    m = META.search(t)
    zone = t[:m.start()] if m else t
    return zone

def score_D(q,c): return cov(q, body_of(c))-2.0*talk(c)
def score_F(q,c):
    kz = knowledge_zone(c)
    kcov = cov(q, kz)
    b = cov(q, body_of(c))
    # 知识行覆盖为主；正文覆盖为辅。知识行几乎为空时退回正文覆盖。
    s = (0.7*kcov + 0.3*b) if len(norm(kz)) >= 12 else b
    return s - 2.0*talk(c)

def select(q,cands,k,scorefn):
    order=sorted(range(len(cands)),key=lambda i:(-scorefn(q,cands[i]),i))
    return sorted(order[:k])

def run(name, scorefn, k=3):
    ans=[r for r in subs if r["answerable"]]
    hit=resc=lost=0
    for r in ans:
        c=r["candidates"]; exp=set(r["expected"])
        old=any(p<k for p in r["gt_positions"])
        sel=select(r["sub_query"],c,k,scorefn)
        got=any(c[i]["chunk_id"] in exp for i in sel)
        hit+=got
        if got and not old: resc+=1
        if old and not got: lost+=1
    print("%-42s k=%d = %d/69 = %.4f 救回%d 丢失%d" % (name,k,hit,hit/69.0,resc,lost))
    return hit

run("D 套话惩罚", score_D)
run("F 知识区70%+正文30%-套话", score_F)
for k in (4,5):
    run("F 知识区", score_F, k)

# 等价副本：GT 未精确命中，但被选中的候选与 GT 正文完全相同
print("\n=== 等价副本口径（内容规范化后完全相同的 chunk）===")
ans=[r for r in subs if r["answerable"]]
eq_hit = 0; detail=[]
for r in ans:
    c=r["candidates"]; exp=set(r["expected"])
    sel=select(r["sub_query"],c,3,score_F)
    exact = any(c[i]["chunk_id"] in exp for i in sel)
    if exact:
        eq_hit += 1; continue
    gt_norms = {norm(body_of(x)) for x in c if x["chunk_id"] in exp and len(norm(body_of(x)))>20}
    ok=False
    for i in sel:
        nb = norm(body_of(c[i]))
        if len(nb)>20 and nb in gt_norms:
            ok=True; break
    if ok:
        eq_hit += 1
        detail.append((r["sample_id"],r["sub_id"],"等价副本命中"))
print("等价口径 = %d/69 = %.4f" % (eq_hit, eq_hit/69.0))
for d in detail: print("  ", d)
