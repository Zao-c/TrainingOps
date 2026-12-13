# -*- coding: utf-8 -*-
"""证据充分性分析（teammate-a / ABSTAIN-07）。

对每条问句计算：
  * 核心 ASCII 实体（型号/报警码/标准号）在 (a) top 候选正文 (b) 授权全库 中的出现；
  * 中文内容 bigram（quality_score>0）在候选正文中的覆盖率；
输出真实数字，用于设计规则 + 误引用根因报告。不读任何冻结评测集。
"""
from __future__ import annotations

import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from src.authz import MaterialScope
from src.contracts import TrustedContext
from src.rag import retrieval as RET
from src.rag.library_service import RealLibraryRAGService

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
REAL_DB = os.path.join(REPO, "assets", "real", "library.db")

NEG = [
    "液氮杜瓦瓶的真空度多久返厂做一次检漏",
    "这台设备 PLC 型号 S7-1500 固件升级步骤",
    "HX-8800 焊接机器人的电流标定流程",
    "ISO 13849 PLd 认证要走哪些流程",
    "报警码 7A3F 伺服怎么复位",
]
POS = [
    "报警码 10036 是什么意思怎么处理",
    "9V 电源点亮 LED，串的电阻压降按多少算",
    "二极管为什么只能单向导电",
    "示教器是什么",
    "整流滤波稳压如何理解",
    "工件坐标系怎么理解",
]

ASCII_ENTITY = re.compile(r"[a-z0-9][a-z0-9_.+\-]*", re.I)


def ctx():
    return TrustedContext.from_session("u-an", "student", "TENANT-SYN",
                                       ["C1-SYN"], "TRC-A", "REQ-A")


def scope():
    return MaterialScope(course_codes=("ELEC", "RAG-V1", "ROB-OP", "PLAN-918", "ROB-OFL"))


def ascii_entities(q):
    out = []
    for t in ASCII_ENTITY.findall(str(q).lower()):
        t = t.strip("._+-")
        if len(t) >= 2 and t not in out:
            out.append(t)
    return out


def content_bigrams(q):
    keep = []
    for i, t in enumerate(RET._bigrams(q)):
        if RET.quality_score(t) > 0 and t not in keep:
            keep.append(t)
    return keep


def corpus_counts(tokens):
    """授权全库正文里每个 token 的真实出现次数（LIKE，下界证据）。"""
    con = RealLibraryRAGService(ctx(), db_path=REAL_DB,
                                material_scope=scope())._connect()
    try:
        out = {}
        for t in tokens:
            n = con.execute(
                "select count(*) from contexts where lower(body_text) like ? "
                "or lower(heading) like ?", ("%" + t.lower() + "%", "%" + t.lower() + "%")
            ).fetchone()[0]
            out[t] = n
        return out
    finally:
        con.close()


def analyze(q):
    s = RealLibraryRAGService(ctx(), db_path=REAL_DB, material_scope=scope(),
                              query_mode="multipath")
    res = s.search(q, "TV-SYN-001", 5, multipath=True)
    plan = RET.build_multipath_plan(q)
    ents = ascii_entities(q)
    bigs = content_bigrams(q)
    # 候选正文（含全部候选，不只是 citations）
    reps = [c for c in res["citations"]]
    corpus_text = " ".join(
        (str(c.get("title") or "") + " " + str(c.get("summary") or "")).lower()
        for c in reps)
    # 用真实库正文做命中统计（citations 的 body 需要回查）
    con = s._connect()
    try:
        bodies = []
        for c in reps:
            row = con.execute(
                "select heading, body_text from contexts where doc_id=? and unit_index=?",
                (c["doc_id"], c["unit_index"])).fetchone()
            if row:
                bodies.append(((row[0] or "") + " " + (row[1] or "")).lower())
    finally:
        con.close()
    cand_text = " ".join(bodies)
    return {
        "query": q,
        "resolved": res["resolved"],
        "n_citations": len(res["citations"]),
        "abstain": res.get("rag_multipath_abstain"),
        "anchors": plan["anchors"],
        "ascii_entities": ents,
        "entity_in_candidates": {e: (e in cand_text) for e in ents},
        "entity_in_corpus": corpus_counts(ents) if ents else {},
        "content_bigrams": bigs,
        "bigram_hit_candidates": {b: (b in cand_text) for b in bigs},
        "bigram_hit_corpus": corpus_counts(bigs) if bigs else {},
        "candidate_titles": [c["title"][:70] for c in res["citations"]],
    }


def main():
    for tag, qs in (("NEG", NEG), ("POS", POS)):
        for q in qs:
            print("=" * 78)
            print(tag, q)
            print(json.dumps(analyze(q), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
