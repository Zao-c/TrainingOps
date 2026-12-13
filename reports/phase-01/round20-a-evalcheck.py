
# -*- coding: utf-8 -*-
"""验证评测集拆出的所有子问题：answerable 是否与人工标注一致。"""
import json, os, sys
sys.path.insert(0, os.getcwd())
from src.authz import MaterialScope
from src.contracts import TrustedContext
from src.rag.library_service import RealLibraryRAGService
from src.agent.multi_question import split_questions

def svc():
    return RealLibraryRAGService(
        TrustedContext.from_session("u","student","TENANT-SYN",["C1-SYN"],"T","R"),
        db_path="assets/real/library.db",
        material_scope=MaterialScope(course_codes=("ELEC","RAG-V1","ROB-OP","PLAN-918","ROB-OFL")),
        query_mode="multipath")

rows=[json.loads(l) for l in open('evaluations/round20/round20_multi_question.jsonl',encoding='utf-8')]
lead_conn=("还有","另外","还有就是","此外","同时","以及","然后","顺便")
n_split=0; n_sub=0; n_conn=0; n_noans=0; n_noans_bad=0; bad=[]
s=svc()
for r in rows:
    parts=split_questions(r["query"])
    if len(parts)>1: n_split+=1
    n_sub+=len(parts)
    for p in parts:
        if p.startswith(lead_conn): n_conn+=1
    for sub in r["subs"]:
        exp=bool(sub["expected_answerable"])
        res=s.search(sub["sub_query"],"TV-SYN-001",3)
        got=bool(res["citations"])
        if not exp:
            n_noans+=1
            if got:
                n_noans_bad+=1
                bad.append((r["id"],sub["sub_query"][:40],res["reason"]))
print("拆分率: %d / %d" % (n_split,len(rows)))
print("拆出子问题总数: %d" % n_sub)
print("以连接词开头的子问题数: %d" % n_conn)
print("无答案子问题: %d，其中误判为有依据: %d" % (n_noans,n_noans_bad))
for b in bad[:10]: print("   BAD:",b)
