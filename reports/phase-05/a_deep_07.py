
# -*- coding: utf-8 -*-
"""ABSTAIN-07 深挖（teammate-a）：候选去重规模 + 命中 bigram 的真实 DF。

目的：找出能区分「库外设备问句(N01)」与「口语改写正例(Q07)」的通用信号。
全部在授权范围内统计，不读冻结评测集。
"""
from __future__ import annotations
import json, os, re, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from src.authz import MaterialScope
from src.contracts import TrustedContext
from src.rag import retrieval as RET
from src.rag.library_service import RealLibraryRAGService, _scoped_sql
from src.library.authz import AUTHORIZED_ROOTS

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
REAL_DB = os.path.join(REPO, "assets", "real", "library.db")

def ctx():
    return TrustedContext.from_session("u-m","student","TENANT-SYN",["C1-SYN"],"TRC-A","REQ-A")
def scope():
    return MaterialScope(course_codes=("ELEC","RAG-V1","ROB-OP","PLAN-918","ROB-OFL"))
def svc():
    return RealLibraryRAGService(ctx(), db_path=REAL_DB, material_scope=scope(), query_mode="multipath")

def dfs(s, tokens):
    """授权范围内的文档片段计数（DF），口径与检索 SQL 一致。"""
    frag, params = _scoped_sql(s.material_scope)
    con = s._connect()
    out = {}
    try:
        for t in tokens:
            sql = ("select count(*) from assets_fts f join documents d on d.doc_id=f.doc_id "
                   "where assets_fts match ? and d.sensitive_status='SAFE' "
                   "and d.extract_status='indexed' and d.source_root in (" +
                   ",".join("?" for _ in AUTHORIZED_ROOTS) + ") " + (frag.replace("d.", "d.") if frag else ""))
            try:
                out[t] = con.execute(sql, ('"%s"' % t.replace('"','""'), *AUTHORIZED_ROOTS, *params)).fetchone()[0]
            except Exception as e:
                out[t] = "ERR:"+str(e)[:60]
    finally:
        con.close()
    return out

def bigrams(q):
    keep=[]
    for t in RET._bigrams(q):
        if RET.quality_score(t)>0 and t not in keep: keep.append(t)
    return keep

def analyze(q):
    s = svc()
    plan = RET.build_multipath_plan(q)
    con = s._connect()
    try:
        _, scope_params = _scoped_sql(s.material_scope)
        route_hits = {}
        for route in plan["routes"]:
            route_hits[route["name"]] = s._route_rows(con, route["expr"], list(scope_params), 30) if route["expr"] else []
    finally:
        con.close()
    fused = RET.fuse_candidates(route_hits, fusion="rrf", exact_terms=plan["exact_match_terms"])
    dedup = RET.dedupe_candidates(fused["hits"])
    reps = dedup["representatives"]
    # 候选正文
    con = s._connect()
    texts=[]
    try:
        for h in reps:
            row = con.execute("select heading, body_text from contexts where doc_id=? and unit_index=?",
                              (h["doc_id"], h["unit_index"])).fetchone()
            if row: texts.append(((row[0] or "")+" "+(row[1] or "")).lower())
    finally:
        con.close()
    cand = " ".join(texts)
    bs = bigrams(q)
    d = dfs(s, bs)
    hit = {b: (b in cand) for b in bs}
    # 命中/未命中的 DF 结构
    return {
      "q": q[:50], "n_candidates": len(reps),
      "content_groups": len(dedup["content_groups"]),
      "n_route_rows": {k: len(v) for k,v in route_hits.items()},
      "top_bm25": [round(float(h.get("best_bm25") or 0),2) for h in reps[:5]],
      "n_bigrams": len(bs),
      "hit": [b for b in bs if hit[b]],
      "miss": [b for b in bs if not hit[b]],
      "df_hit": {b: d[b] for b in bs if hit[b]},
      "df_miss": {b: d[b] for b in bs if not hit[b]},
      "hit_df_min": min([d[b] for b in bs if hit[b] and isinstance(d[b],int)] or [None]) if any(hit.values()) else None,
    }

CASES = [
 ("N01", "液氮杜瓦瓶的真空度多久返厂做一次检漏"),
 ("N02", "这台设备 PLC 型号 S7-1500 固件升级步骤"),
 ("N03", "HX-8800 焊接机器人的电流标定流程"),
 ("N04", "ISO 13849 PLd 认证要走哪些流程"),
 ("N05", "报警码 7A3F 伺服怎么复位"),
 ("P-10036", "报警码 10036 是什么意思怎么处理"),
 ("P-LED", "9V 电源点亮 LED，串的电阻压降按多少算"),
 ("P-DIODE", "二极管为什么只能单向导电"),
 ("P-TEACH", "示教器是什么"),
 ("Q07", "节点上流入流出那档子事，老师管它叫啥定理、式子怎么来的？"),
 ("Q43", "仿真里那条送工件的传送带，尽头放的那个感应元件起什么作用？"),
 ("Q55", "前面说的那个『混合检索』我没跟上，它比单独一种检索强在哪儿？"),
 ("Q40", "那个让静态模型动起来的组件，把工具拖进去以后要设成什么角色才继承工具属性？"),
]
for tag,q in CASES:
    print("="*70); print(tag)
    print(json.dumps(analyze(q), ensure_ascii=False, indent=1))
