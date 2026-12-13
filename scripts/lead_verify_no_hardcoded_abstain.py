# -*- coding: utf-8 -*-
"""Lead 独立验证：拒答是否依赖硬编码词表（NO_ANSWER_MARKERS）。

任务书第三节硬要求：「不得使用硬编码题目答案、评测 ID、doc_id 或针对冻结测试集的特殊规则」。
历史遗留的 NO_ANSWER_MARKERS 里含有评测中出现过的库外概念词（量子纠缠/贝尔不等式/
股票K线/核磁共振/5G基站/区块链），本质上是针对测试集的硬编码词表。

本脚本做**清空词表对照实验**：
  A 组：原样（保留 NO_ANSWER_MARKERS）
  B 组：把 NO_ANSWER_MARKERS 置为空元组，其余代码完全不动
只有当 B 组仍然拒答，才能证明拒答靠的是泛化判据，而不是查表。

运行：PYTHONIOENCODING=utf-8 .venv/Scripts/python.exe scripts/lead_verify_no_hardcoded_abstain.py
"""
from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REAL_DB = os.path.join(ROOT, "assets", "real", "library.db")
EV = os.path.join(ROOT, "reports", "phase-05", "test-evidence")

# 历史词表里出现过的库外概念（必须靠泛化拒答，不能靠查表）
MARKER_DEPENDENT = [
    "量子纠缠焊接机的脉冲频率是多少",
    "贝尔不等式实验在本课程哪一页讲的",
    "股票K线图怎么分析",
    "核磁共振的原理",
    "5G基站的建设成本",
    "区块链技术的应用",
]
# 其他无答案形态
OTHER_NO_ANSWER = [
    "液氮杜瓦瓶的真空度低于多少要返厂检漏",
    "报警码 7A3F 对应的伺服驱动器故障怎么复位",
    "KR 9999 TITAN 机械臂的负载参数是多少",
    "HX-8800 型焊接机器人的焊接电流标定参数是多少",
    "超导磁悬浮车间的安全距离是多少",
    "反重力推进器的功率是多少",
    "量子计算机的退相干时间是多少",
]
# 正常问句（必须 HIT，不得误拒）
NORMAL = [
    "示教器是什么",
    "二极管为啥只能一个方向通电",
    "9V 电源点亮 LED 压降按多少算",
    "报警码 10036 是什么意思",
    "整流滤波稳压电路的作用",
    "工件坐标系如何标定",
    "轨迹规划 碰撞检测",
    "急停按钮的作用",
    "PLC 与机器人的通讯方式",
]


def run_group(label, clear_markers):
    import src.rag.retrieval as R
    original = R.NO_ANSWER_MARKERS
    if clear_markers:
        R.NO_ANSWER_MARKERS = ()
    try:
        from src.rag.library_service import RealLibraryRAGService
        from src.authz import resolve_material_scope
        from src.api.app import DEMO_SESSIONS, V2Application
        from src.contracts import TrustedContext

        os.environ["V2_LIBRARY_DB"] = REAL_DB
        os.environ.pop("V2_RAG_SOURCE", None)
        app = V2Application(
            os.path.join(EV, "lead-abstain-%s.db" % label),
            os.path.join(EV, "lead-abstain-%s-ck.db" % label),
            os.path.join(EV, "lead-abstain-%s.jsonl" % label))
        sd = DEMO_SESSIONS["demo-student-a"]
        ctx = TrustedContext.from_session(sd["user_id"], sd["role"], "TENANT-SYN",
                                          sd["class_scope_ids"], "T", "R")
        with app.Session() as ss:
            scope = resolve_material_scope(ss, ctx)
        svc = RealLibraryRAGService(ctx, REAL_DB, material_scope=scope,
                                    query_mode="multipath")

        def probe(queries):
            out = []
            for q in queries:
                res = svc.search(q, "TV-SYN-001", top_k=3)
                cites = res.get("citations") or []
                verdict = res.get("rag_multipath_abstain") or {}
                out.append({"query": q, "n": len(cites),
                            "reason": verdict.get("reason"),
                            "abstain": bool(verdict.get("abstain")),
                            "chunk_ids": [c.get("chunk_id") for c in cites]})
            return out

        return {"group": label, "markers_cleared": clear_markers,
                "markers_count": len(R.NO_ANSWER_MARKERS),
                "marker_dependent": probe(MARKER_DEPENDENT),
                "other_no_answer": probe(OTHER_NO_ANSWER),
                "normal": probe(NORMAL)}
    finally:
        R.NO_ANSWER_MARKERS = original


def main() -> int:
    os.makedirs(EV, exist_ok=True)
    if not os.path.exists(REAL_DB):
        print(json.dumps({"FATAL": "real db missing"}, ensure_ascii=False))
        return 2

    a = run_group("A_with_markers", clear_markers=False)
    b = run_group("B_markers_cleared", clear_markers=True)
    print(json.dumps({"STEP": "A_WITH_MARKERS",
                      "markers_count": a["markers_count"],
                      "marker_dependent": [(x["query"][:20], x["n"], x["reason"])
                                           for x in a["marker_dependent"]]},
                     ensure_ascii=False), flush=True)
    print(json.dumps({"STEP": "B_MARKERS_CLEARED",
                      "markers_count": b["markers_count"],
                      "marker_dependent": [(x["query"][:20], x["n"], x["reason"])
                                           for x in b["marker_dependent"]]},
                     ensure_ascii=False), flush=True)

    failures = []
    # 核心判据：清空词表后，词表样本仍必须全部拒答
    for x in b["marker_dependent"]:
        if x["n"] != 0:
            failures.append("MARKER_DEPENDENT_LEAK: %s -> n=%d" % (x["query"], x["n"]))
    # 其他无答案也必须拒答
    for x in b["other_no_answer"]:
        if x["n"] != 0:
            failures.append("NO_ANSWER_LEAK: %s -> n=%d" % (x["query"], x["n"]))
    # 正常问句必须 HIT（不得误拒）
    for x in b["normal"]:
        if x["n"] == 0:
            failures.append("FALSE_REFUSAL: %s -> n=0" % x["query"])

    summary = {
        "markers_cleared_refused": sum(1 for x in b["marker_dependent"] if x["n"] == 0),
        "markers_cleared_total": len(b["marker_dependent"]),
        "no_answer_refused": sum(1 for x in b["other_no_answer"] if x["n"] == 0),
        "no_answer_total": len(b["other_no_answer"]),
        "normal_hit": sum(1 for x in b["normal"] if x["n"] > 0),
        "normal_total": len(b["normal"]),
        "failures": failures,
        "ok": not failures,
    }
    print(json.dumps({"SUMMARY": summary}, ensure_ascii=False), flush=True)
    with open(os.path.join(EV, "lead-abstain-wordlist-experiment.json"), "w",
              encoding="utf-8") as fh:
        json.dump({"A": a, "B": b, "summary": summary}, fh,
                  ensure_ascii=False, indent=1)
    return 0 if not failures else 1


if __name__ == "__main__":
    raise SystemExit(main())
