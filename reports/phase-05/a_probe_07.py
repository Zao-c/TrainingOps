# -*- coding: utf-8 -*-
"""探针（teammate-a / ABSTAIN-07）：现状复现 + 候选证据可视化。

只用真实库，不读任何评测冻结集；问句由本文件自行编写（措辞与盲测题面不同）。
运行：PYTHONIOENCODING=utf-8 D:/anaconda/python.exe reports/phase-05/a_probe_07.py
"""
from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from src.authz import MaterialScope
from src.contracts import TrustedContext
from src.rag import retrieval as RET
from src.rag.library_service import RealLibraryRAGService

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
REAL_DB = os.path.join(REPO, "assets", "real", "library.db")

# 负例（库里应当没有可支撑答案的资料；措辞自拟）
NEG = [
    "液氮杜瓦瓶的真空度多久返厂做一次检漏",
    "这台设备 PLC 型号 S7-1500 固件升级步骤",
    "HX-8800 焊接机器人的电流标定流程",
    "ISO 13849 PLd 认证要走哪些流程",
    "报警码 7A3F 伺服怎么复位",
]
# 正例（库内有真实资料，绝不能被误拒）
POS = [
    "报警码 10036 是什么意思怎么处理",
    "9V 电源点亮 LED，串的电阻压降按多少算",
    "二极管为什么只能单向导电",
    "示教器是什么",
]


def ctx():
    return TrustedContext.from_session("u-probe-a", "student", "TENANT-SYN",
                                       ["C1-SYN"], "TRC-A", "REQ-A")


def scope():
    return MaterialScope(course_codes=("ELEC", "RAG-V1", "ROB-OP", "PLAN-918", "ROB-OFL"))


def svc(mode="multipath"):
    return RealLibraryRAGService(ctx(), db_path=REAL_DB, material_scope=scope(),
                                 query_mode=mode)


def probe(query, mode="multipath"):
    s = svc(mode)
    res = s.search(query, "TV-SYN-001", 3, multipath=True)
    plan = RET.build_multipath_plan(query)
    return {
        "query": query,
        "mode": mode,
        "resolved": res["resolved"],
        "reason": res["reason"],
        "n_citations": len(res["citations"]),
        "abstain": res.get("rag_multipath_abstain"),
        "plan_anchors": plan["anchors"],
        "plan_ascii": plan["ascii_tokens"],
        "routes": [{"name": r["name"], "abstain": r["abstain"],
                    "n_tokens": len(r["tokens"])} for r in plan["routes"]],
        "citations": [
            {"chunk_id": c["chunk_id"], "title": c["title"][:60],
             "locator": c["locator"], "score": c["score"]}
            for c in res["citations"]
        ],
    }


def main():
    print("=" * 78)
    print("A) 负例现状（期望 abstain=True, n_citations=0）")
    print("=" * 78)
    for q in NEG:
        out = probe(q)
        print(json.dumps(out, ensure_ascii=False, indent=2))
    print("=" * 78)
    print("B) 正例现状（期望 abstain=False, n_citations>0）")
    print("=" * 78)
    for q in POS:
        out = probe(q)
        print(json.dumps(out, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
