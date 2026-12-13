# -*- coding: utf-8 -*-
"""原型 v3：归一化 + 多特征打分，找能压住"同页重复副本/套话页"的信号。"""
import json, os, re, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from src.rag import dimensions as DIMS

D = os.path.join("reports", "phase-01", "round21d-a-candidates.json")
subs = json.load(open(D, encoding="utf-8"))["subs"]
CJK = re.compile(r"[\u4e00-\u9fff]")
STOP = set("的了和与及是在有对为把被从到对于把将如何什么怎么哪些哪个一般可以需要应该")

def norm(s):
    s = re.sub(r"\s+", "", (s or "").lower())
    s = re.sub(r"\d+", "#", s)          # 页码/幻灯片编号差异不该影响
    return s

def bigrams(s):
    return [s[i:i+2] for i in range(len(s)-1) if CJK.fullmatch(s[i]) and CJK.fullmatch(s[i+1])]

def clean(q): return re.sub(r"[^\u4e00-\u9fffA-Za-z0-9]", "", q or "")

def body_of(c):
    """只取正文（不含 heading/title），避免标题里的「项目三」「PART 2」干扰。"""
    return (c.get("context_text") or "") + " " + (c.get("body_text") or "")

def fulltext(c):
    return (c.get("heading") or "") + " " + body_of(c) + " " + (c.get("notes_text") or "")

def qterms(q):
    t = norm(clean(q))
    return [b for b in bigrams(t) if not (set(b) & STOP)]

def cov(q, t):
    terms = qterms(q)
    if not terms: return 0.0
    tn = norm(t)
    return sum(1 for b in terms if b in tn) / float(len(terms))

def evaluate(scorefn, k, name):
    ans = [r for r in subs if r["answerable"]]
    hit = resc = lost = 0
    for r in ans:
        cands = r["candidates"]; exp = set(r["expected"])
        old = any(p < k for p in r["gt_positions"])
        order = sorted(range(len(cands)), key=lambda i: (-scorefn(r["sub_query"], cands[i]), i))[:k]
        got = any(cands[i]["chunk_id"] in exp for i in order)
        hit += got
        if got and not old: resc += 1
        if old and not got: lost += 1
    print("%-36s k=%d = %d/69 = %.4f  救回%d 丢失%d"
          % (name, k, hit, hit/69.0, resc, lost))
    return hit

# 变体 A：全文本覆盖（当前 V1）
evaluate(lambda q,c: cov(q, fulltext(c)), 3, "A 全文本覆盖")
# 变体 B：只正文覆盖
evaluate(lambda q,c: cov(q, body_of(c)), 3, "B 只正文覆盖")
# 变体 C：正文 + 标题（不含 notes 套话）
evaluate(lambda q,c: cov(q, (c.get("heading") or "")+" "+body_of(c)), 3, "C 标题+正文")
# 变体 D：正文覆盖 - 0.5*"我们/你们/课堂/学生"套话密度
def talk_penalty(c):
    t = norm(fulltext(c))
    n = len(t) or 1
    hits = sum(t.count(w) for w in ("我们","你们","大家","课堂","学生","教师","同学","教学","建议"))
    return hits / float(n)
evaluate(lambda q,c: cov(q, body_of(c)) - 2.0*talk_penalty(c), 3, "D 正文覆盖-套话惩罚")
# 变体 E：正文覆盖 + 子句密度（正文里问句词的最大连续命中）
def longest_run(q, t):
    terms = qterms(q); tn = norm(t)
    best = cur = 0
    for b in terms:
        if b in tn: cur += 1; best = max(best, cur)
        else: cur = 0
    return best / float(max(1, len(terms)))
evaluate(lambda q,c: 0.5*cov(q, body_of(c)) + 0.5*longest_run(q, body_of(c)), 3, "E 覆盖+最长连续命中")
