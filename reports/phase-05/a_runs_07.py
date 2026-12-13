
# -*- coding: utf-8 -*-
"""ABSTAIN-07 未知连续片段分布测量（teammate-a）。

定义：把查询的内容 bigram（quality_score>0）按其在「授权范围内」的 DF 标注；
DF=0 视为「库里从未出现」。把原文中连续的 DF=0 字符合并成 run，记录最长 run
的字符长度。用于确定 NO_AUTHORIZED_EVIDENCE 的通用阈值。
"""
from __future__ import annotations
import json, os, re, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from src.authz import MaterialScope
from src.contracts import TrustedContext
from src.library.authz import AUTHORIZED_ROOTS
from src.library.search import scope_conditions, bigrams as _bg
from src.rag import retrieval as RET
from src.rag.library_service import RealLibraryRAGService, _scoped_sql

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
REAL_DB = os.path.join(REPO, "assets", "real", "library.db")

def ctx():
    return TrustedContext.from_session("u-m","student","TENANT-SYN",["C1-SYN"],"TRC-A","REQ-A")
def scope():
    return MaterialScope(course_codes=("ELEC","RAG-V1","ROB-OP","PLAN-918","ROB-OFL"))

class DF:
    def __init__(self, s):
        self.con = s._connect()
        self.frag, self.params = scope_conditions(s.material_scope, "d")
        self.cache = {}
    def __call__(self, tok):
        if tok in self.cache: return self.cache[tok]
        sql = ("select count(*) from assets_fts f join documents d on d.doc_id=f.doc_id "
               "join contexts c on c.doc_id=d.doc_id and c.unit_index=f.unit_index "
               "where assets_fts match ? and d.sensitive_status='SAFE' "
               "and d.extract_status='indexed' and d.source_root in ("
               + ",".join("?" for _ in AUTHORIZED_ROOTS) + ") " + self.frag)
        n = self.con.execute(sql, ('"%s"' % tok.replace('"','""'), *AUTHORIZED_ROOTS, *self.params)).fetchone()[0]
        self.cache[tok] = n
        return n
    def close(self): self.con.close()

def runs_of(query, df):
    """返回所有「DF=0 的内容 bigram 连续覆盖」的字符片段（可解释、可打印）。"""
    raw = str(query or "")
    # 记录每个字符是否属于某个 DF=0 内容 bigram
    bad = [False]*len(raw)
    for i in range(len(raw)-1):
        bg = raw[i:i+2]
        if not RET.CJK.fullmatch(bg):
            continue
        if RET.quality_score(bg) <= 0:
            continue
        if df(bg) == 0:
            bad[i] = True; bad[i+1] = True
    out=[]; i=0
    while i < len(raw):
        if bad[i]:
            j=i
            while j < len(raw) and bad[j]: j+=1
            seg = raw[i:j]
            if RET.CJK.fullmatch(seg) and len(seg) >= 2: out.append(seg)
            i=j
        else: i+=1
    return out

def main():
    s = RealLibraryRAGService(ctx(), db_path=REAL_DB, material_scope=scope(), query_mode="multipath")
    d = DF(s)
    rows=[]
    for p in ["evaluations/phase-02/rag_quality_golden.jsonl","evaluations/phase-03/rag_quality_golden.jsonl"]:
        for line in open(p, encoding="utf-8"):
            line=line.strip()
            if line: rows.append(json.loads(line))
    seen=set(); recs=[]
    for r in rows:
        if r["id"] in seen and r["relevance"]=="positive": continue
        seen.add(r["id"])
        rs = runs_of(r["query"], d)
        recs.append({"id":r["id"],"rel":r["relevance"],"q":r["query"][:44],
                     "runs":rs,"max_run":max([len(x) for x in rs] or [0])})
    d.close()
    print("== POSITIVE：最长未知连续片段 ==")
    for x in recs:
        if x["rel"]=="positive": print(json.dumps(x, ensure_ascii=False))
    print("== NEG/UNANS ==")
    for x in recs:
        if x["rel"]!="positive": print(json.dumps(x, ensure_ascii=False))
    pos=[x["max_run"] for x in recs if x["rel"]=="positive"]
    neg=[x["max_run"] for x in recs if x["rel"]!="positive"]
    print("POS max_run 分布:", sorted(pos))
    print("NEG max_run 分布:", sorted(neg))
    for tag,q in [("N01","液氮杜瓦瓶的真空度多久返厂做一次检漏"),
                  ("N02","这台设备 PLC 型号 S7-1500 固件升级步骤"),
                  ("N03","HX-8800 焊接机器人的电流标定流程"),
                  ("N04","ISO 13849 PLd 认证要走哪些流程"),
                  ("N05","报警码 7A3F 伺服怎么复位"),
                  ("P10036","报警码 10036 是什么意思怎么处理"),
                  ("PLED","9V 电源点亮 LED，串的电阻压降按多少算"),
                  ("PDIODE","二极管为什么只能单向导电"),
                  ("PTEACH","示教器是什么")]:
        d2=DF(s); rs=runs_of(q,d2); d2.close()
        print(tag, "runs=", rs, "max=", max([len(x) for x in rs] or [0]))
main()
