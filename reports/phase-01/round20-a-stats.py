
# -*- coding: utf-8 -*-
"""统计 48 条评测集的连接词/标点形态（只统计，不含题面硬编码）。"""
import json, re, sys, collections
sys.path.insert(0,'.')
rows=[json.loads(l) for l in open('evaluations/round20/round20_multi_question.jsonl',encoding='utf-8')]
print("n=",len(rows))
qm=collections.Counter(); conn=collections.Counter(); enum=0
CONN=["另外","还有","同时","以及","然后","接着","其次","最后","此外","顺便","再问"]
for s in rows:
    q=s["query"]
    qm[q.count("？")+q.count("?")]+=1
    for c in CONN:
        if c in q: conn[c]+=1
    if "分别" in q or "各自" in q: enum+=1
print("问号个数分布:", dict(qm))
print("连接词出现次数:", dict(conn))
print("含 分别/各自 的条数:", enum)
print("n_subs 分布:", dict(collections.Counter(s["n_subs"] for s in rows)))
print()
print("=== 全部 48 条 query（前 60 字）===")
for s in rows:
    print("%-8s n_subs=%d | %s" % (s["id"], s["n_subs"], s["query"][:70]))
