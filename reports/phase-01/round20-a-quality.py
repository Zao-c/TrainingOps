
# -*- coding: utf-8 -*-
"""逐条核对 48 条的拆分质量：段数 vs 标注 n_subs。"""
import json, sys
sys.path.insert(0,'.')
from src.agent.multi_question import split_questions
rows=[json.loads(l) for l in open('evaluations/round20/round20_multi_question.jsonl',encoding='utf-8')]
exact=0; more=0; less=0; same=0
miss=[]
for s in rows:
    parts=split_questions(s["query"])
    exp=s["n_subs"]; got=len(parts)
    if got==exp: exact+=1
    elif got>exp: more+=1
    elif got<exp:
        less+=1; miss.append((s["id"],exp,got,s["query"][:80],parts))
    else: same+=1
print("与标注完全一致: %d / %d" % (exact,len(rows)))
print("拆多: %d  拆少: %d" % (more,less))
print()
print("=== 拆少的样本 ===")
for mid,exp,got,q,parts in miss:
    print("%s 期望%d 实得%d | %s" % (mid,exp,got,q))
    for i,p in enumerate(parts,1): print("     [%d] %s" % (i,p[:60]))
print()
print("=== 抽查 3 条拆好的 ===")
for s in rows[:3]:
    parts=split_questions(s["query"])
    print("%s 期望%d 实得%d" % (s["id"],s["n_subs"],len(parts)))
    for i,p in enumerate(parts,1): print("     [%d] %s" % (i,p[:70]))
