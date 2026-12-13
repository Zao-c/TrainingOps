# -*- coding: utf-8 -*-
"""Round 21-D / Agent A：A0-A4 五方案对照（双链路）。

五方案（reports/phase-01/round21d-LEAD-gates.md §4，预先固定）：
| 方案 | candidate_k | 精选 | answer_citation_k |
| A0   | 3           | 无   | 3                 |
| A1   | 10          | 无   | 10                |
| A2   | 10          | 无   | 3                 |
| A3   | 10          | 有   | 3                 |
| A4   | 10          | 有   | 5                 |

**两条链路都要报**（Lead 要求，也是本轮核心修正）：
  chain = "service" —— service.search() 直调，可与 Round 21-C 历史数对比；
                       但 21-C 的 0.8116 正是这条链路，**从未到达用户侧**。
  chain = "agent"   —— 真实 Agent 图（build_graph + make_ask_step_knowledge），
                       即节点实际走的路：拆分 -> 每子问题 search -> 判据 -> 引用。
                       这才是用户实际感受到的口径。

指标（分子/分母全部显式）：
  raw_candidate_recall       GT 在「送进判据的候选」里  / 69（有答案子问题）
  selected_evidence_recall   GT 在「最终 citations」里   / 69
  gt_dropped_by_select       精选把 GT 从候选里删掉的条数 / 69（**本轮专门统计**）
  answerable_false_reject    citations 为空的有答案子问题 / 69
  noanswer_false_answer      有引用的无答案子问题 / 35
  avg_cit_over_answerable    引用总数 / 69
  avg_cit_over_all           引用总数 / 104
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections import Counter

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.contracts import Role, TrustedContext                     # noqa: E402
from src.rag import CourseRAGService, build_syn_index               # noqa: E402
from src.rag.eval import runner                                     # noqa: E402
from src.rag.library_service import RealLibraryRAGService           # noqa: E402

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB = os.path.join(REPO, "assets", "real", "library.db")
DATA = os.path.join(REPO, "evaluations", "round20", "round20_multi_question.jsonl")

#: 五方案定义（与 gates §4 逐字对应）。
COMBOS = {
    "A0": {"candidate_k": 3,  "answer_citation_k": 3,  "select": False},
    "A1": {"candidate_k": 10, "answer_citation_k": 10, "select": False},
    "A2": {"candidate_k": 10, "answer_citation_k": 3,  "select": False},
    "A3": {"candidate_k": 10, "answer_citation_k": 3,  "select": True},
    "A4": {"candidate_k": 10, "answer_citation_k": 5,  "select": True},
}


def load_subs():
    subs = []
    for line in open(DATA, encoding="utf-8"):
        if not line.strip():
            continue
        r = json.loads(line)
        for s in r["subs"]:
            subs.append({
                "sample_id": r["id"], "case": r["case"],
                "course": r["course_code"],
                "identity": tuple(r["identity"]),
                "sub_id": s["sub_id"], "sub_query": s["sub_query"],
                "answerable": bool(s["expected_answerable"]),
                "expected": list(s.get("expected_evidence") or []),
            })
    return subs


_GRANTS = None
_TV_CACHE = {}


def grants():
    global _GRANTS
    if _GRANTS is None:
        _GRANTS = runner.read_grants(DB)
    return _GRANTS


def task_version(identity):
    if identity not in _TV_CACHE:
        ctx = TrustedContext.from_session("r21d-combo", Role.STUDENT, "T-SYN",
                                          list(identity), "t", "r")
        _TV_CACHE[identity] = sorted(
            CourseRAGService(build_syn_index(), ctx).derive_allowed_task_versions())[0]
    return _TV_CACHE[identity]


def build_service(identity, cfg):
    """按 identity 建服务；配置在**构造时**读取，所以必须每个组合重建。

    （Round 21-C 踩过两次的坑：先建服务再设环境变量，配置不生效。）
    """
    ctx = TrustedContext.from_session("r21d-combo", Role.STUDENT, "T-SYN",
                                      list(identity), "t", "r")
    return RealLibraryRAGService(
        ctx, db_path=DB,
        material_scope=runner.build_scope(grants(), list(identity)),
        query_mode="baseline",
        candidate_k=cfg["candidate_k"],
        answer_citation_k=cfg["answer_citation_k"],
        evidence_select=cfg["select"],
    )


# ---------------------------------------------------------------------------
# 链路 A：服务层直调
# ---------------------------------------------------------------------------
def run_service_chain(subs, cfg):
    services = {}
    rows = []
    for s in subs:
        ident = s["identity"]
        if ident not in services:
            services[ident] = build_service(ident, cfg)
        svc = services[ident]
        tv = task_version(ident)
        t0 = time.perf_counter()
        try:
            res = svc.search(s["sub_query"], tv)      # 与节点同一写法（不硬编码 k）
        except Exception as exc:                       # noqa: BLE001
            rows.append(dict(s, error=type(exc).__name__, n_cit=0,
                             candidate_ids=[], citation_ids=[], reason="ERROR"))
            continue
        dt = (time.perf_counter() - t0) * 1000.0
        cits = list(res.get("citations") or [])
        cand_ids = list(res.get("candidate_ids") or [])
        cit_ids = [c.get("chunk_id") for c in cits]
        exp = set(s["expected"])
        sel = getattr(svc, "last_select", None)
        rows.append(dict(
            s,
            n_candidates=res.get("n_candidates"),
            n_citations=res.get("n_citations"),
            candidate_ids=cand_ids,
            citation_ids=[c for c in cit_ids if c],
            raw_gt_in_candidates=bool(exp & set(cand_ids)) if exp else False,
            gt_in_citations=bool(exp & set(cit_ids)) if exp else False,
            select_applied=bool((sel or {}).get("applied")),
            select_fallback=(sel or {}).get("fallback") or "",
            select_gated_out=(sel or {}).get("gated_out"),
            reason=res.get("reason"),
            latency_ms=round(dt, 2),
        ))
    return rows


# ---------------------------------------------------------------------------
# 链路 B：真实 Agent 图（单问题节点，即节点实际调用路径）
# ---------------------------------------------------------------------------
def run_agent_chain(subs, cfg):
    """通过 make_ask_step_knowledge 的**真实节点函数**跑，而不是绕过它。

    这样能验证：节点不再硬编码 top_k=3 之后，服务端配置真的到达了节点输出。
    节点输出只给 evidence_refs / rag_search_output，因此：
      selected（最终引用）= rag_search_output.evidences 的 evidence_id
      raw 候选          = 服务的 candidate_ids（从 service.last_search 读）
    """
    from src.agent.nodes import make_ask_step_knowledge

    services = {}
    rows = []
    for s in subs:
        ident = s["identity"]
        if ident not in services:
            services[ident] = build_service(ident, cfg)
        svc = services[ident]
        tv = task_version(ident)
        node = make_ask_step_knowledge(None, svc)
        # 注意（本轮踩过的坑）：nodes.py 用 state.info(...) 读的是
        # **node_exec_info 里的** user_message，不是顶层键。
        # 上一版把 user_message 放在顶层，节点读到空串 -> query 为空 ->
        # 全部没证据 -> Agent 链路恒为 0（这是我脚本的 bug，不是产品行为）。
        state = {"task_version_id": tv,
                 "node_exec_info": {"user_message": s["sub_query"]}}
        t0 = time.perf_counter()
        try:
            patch = node(state)
        except Exception as exc:                       # noqa: BLE001
            rows.append(dict(s, error=type(exc).__name__, n_cit=0,
                             citation_ids=[], candidate_ids=[], reason="ERROR"))
            continue
        dt = (time.perf_counter() - t0) * 1000.0
        info = patch.get("node_exec_info") or {}
        rag_out = info.get("rag_search_output") or {}
        evid = [e.get("evidence_id") for e in (rag_out.get("evidences") or [])]
        last = getattr(svc, "last_search", None) or {}
        cand_ids = list(last.get("candidate_ids") or [])
        exp = set(s["expected"])
        rows.append(dict(
            s,
            n_candidates=last.get("n_candidates"),
            n_citations=len(evid),
            candidate_ids=cand_ids,
            citation_ids=[e for e in evid if e],
            evidence_refs=list(patch.get("evidence_refs") or []),
            retrieval_status=rag_out.get("retrieval_status"),
            raw_gt_in_candidates=bool(exp & set(cand_ids)) if exp else False,
            gt_in_citations=bool(exp & set(evid)) if exp else False,
            reason=rag_out.get("reason"),
            latency_ms=round(dt, 2),
        ))
    return rows


# ---------------------------------------------------------------------------
# 指标
# ---------------------------------------------------------------------------
def metrics(rows):
    ans = [r for r in rows if r["answerable"]]
    noa = [r for r in rows if not r["answerable"]]
    raw_hit = [r for r in ans if r["raw_gt_in_candidates"]]
    cit_hit = [r for r in ans if r["gt_in_citations"]]
    # 精选误删 GT：GT 在候选里，但最终 citations 里没有
    dropped = [r for r in ans
               if r["raw_gt_in_candidates"] and not r["gt_in_citations"]]
    rejected = [r for r in ans if not (r.get("citation_ids") or [])]
    false_ans = [r for r in noa if (r.get("citation_ids") or [])]
    cit_ans = sum(len(r.get("citation_ids") or []) for r in ans)
    cit_all = sum(len(r.get("citation_ids") or []) for r in rows)

    def rate(n, d):
        return round(n / float(d), 4) if d else 0.0

    return {
        # 分母声明（每个指标都必须能追溯分子/分母）
        "denominators": {
            "answerable_subs": len(ans),
            "noanswer_subs": len(noa),
            "all_subs": len(rows),
        },
        "raw_candidate_recall": rate(len(raw_hit), len(ans)),
        "raw_candidate_hit": len(raw_hit),
        "selected_evidence_recall": rate(len(cit_hit), len(ans)),
        "selected_evidence_hit": len(cit_hit),
        "gt_dropped_by_selection": len(dropped),
        "gt_dropped_by_selection_rate": rate(len(dropped), len(ans)),
        "answerable_false_reject": len(rejected),
        "answerable_false_reject_rate": rate(len(rejected), len(ans)),
        "noanswer_false_answer": len(false_ans),
        "noanswer_false_answer_rate": rate(len(false_ans), len(noa)),
        "citation_total_over_answerable": cit_ans,
        "avg_cit_over_answerable": round(cit_ans / float(len(ans)), 4) if ans else 0.0,
        "avg_cit_over_all": round(cit_all / float(len(rows)), 4) if rows else 0.0,
        "citation_proxy_correctness": rate(
            len([r for r in ans if (r.get("citation_ids") or [])
                 and r["gt_in_citations"]]), len(ans)),
        "end_to_end_answer_correctness": None,
        "end_to_end_answer_correctness_status":
            "NOT_IMPLEMENTED（需人工/LLM 审核答案文本；本脚本只报引用命中口径）",
    }


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--combos", default="A0,A1,A2,A3,A4")
    ap.add_argument("--chains", default="service,agent")
    ap.add_argument("--out", default=os.path.join(
        REPO, "reports", "phase-05", "round21d-a-combos.json"))
    args = ap.parse_args(argv)

    subs = load_subs()
    names = [x.strip() for x in args.combos.split(",") if x.strip()]
    chains = [x.strip() for x in args.chains.split(",") if x.strip()]
    result = {"meta": {"data": DATA, "db": DB, "n_subs": len(subs),
                       "combos_def": COMBOS,
                       "note": "服务层直调 vs 真实 Agent 节点两条链路"},
              "combos": {}}

    print("子问题总数 %d（有答案 %d / 无答案 %d）"
          % (len(subs), sum(1 for s in subs if s["answerable"]),
             sum(1 for s in subs if not s["answerable"])))
    print()

    for combo in names:
        cfg = COMBOS[combo]
        entry = {"config": cfg, "chains": {}}
        for chain in chains:
            runner_fn = run_service_chain if chain == "service" else run_agent_chain
            rows = runner_fn(subs, cfg)
            m = metrics(rows)
            entry["chains"][chain] = {"metrics": m, "rows": rows}
            print("%-3s %-7s  raw=%.4f(%d/69) sel=%.4f(%d/69) 误删GT=%d"
                  " 误拒=%d 误答=%d/35 avg=%.2f/%.2f"
                  % (combo, chain,
                     m["raw_candidate_recall"], m["raw_candidate_hit"],
                     m["selected_evidence_recall"], m["selected_evidence_hit"],
                     m["gt_dropped_by_selection"],
                     m["answerable_false_reject"], m["noanswer_false_answer"],
                     m["avg_cit_over_answerable"], m["avg_cit_over_all"]),
                  flush=True)
        result["combos"][combo] = entry

    print()
    print("=" * 96)
    print("方案对照（selected_evidence_recall，分母 69 有答案子问题）")
    print("=" * 96)
    header = "%-5s %-10s %-10s %-8s %-8s %-8s" % (
        "方案", "服务层直调", "Agent链路", "误删GT", "误拒", "平均引用(69)")
    print(header)
    for combo in names:
        e = result["combos"][combo]
        svc = e["chains"].get("service", {}).get("metrics") or {}
        agt = e["chains"].get("agent", {}).get("metrics") or {}
        print("%-5s %-10s %-10s %-8s %-8s %-8s" % (
            combo,
            "%.4f" % svc.get("selected_evidence_recall", 0),
            "%.4f" % agt.get("selected_evidence_recall", 0),
            agt.get("gt_dropped_by_selection", svc.get("gt_dropped_by_selection")),
            agt.get("answerable_false_reject", "-"),
            "%.2f" % agt.get("avg_cit_over_answerable", 0)))

    os.makedirs(os.path.dirname(args.out), exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as fh:
        json.dump(result, fh, ensure_ascii=False, indent=1)
    print()
    print("结果已写入 %s" % args.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
