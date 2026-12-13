# -*- coding: utf-8 -*-
"""Round 21-G / Lead：B4 二十条跨文档样本精准归因。

方法与评测脚本 eval_round20.py 完全一致（真实授权链路，不手工放权）：
  grants = runner.read_grants(DB)
  scope  = runner.build_scope(grants, identity)
  tv     = sorted(CourseRAGService(build_syn_index(), ctx).derive_allowed_task_versions())[0]
  svc    = RealLibraryRAGService(ctx, db_path=DB, material_scope=scope, query_mode='baseline')

对每条 B4 样本用其子问题原文检索 top_k=10，记录 GT 排名，
再结合 grounded 评测产物里的实际引用与答案正文判定根因。
"""
from __future__ import annotations
import json, os, sqlite3, sys, warnings
from collections import Counter
warnings.filterwarnings("ignore")
sys.stdout.reconfigure(encoding="utf-8")

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)

from src.contracts import Role, TrustedContext
from src.rag import CourseRAGService, build_syn_index
from src.rag.eval import runner
from src.rag.library_service import RealLibraryRAGService

DB = os.path.join(REPO, "assets", "real", "library.db")
DATASET = os.path.join(REPO, "evaluations", "round20", "round20_multi_question.jsonl")
DECOMP = os.path.join(REPO, "reports", "phase-05", "round21f-lead-eg6-decomposition.json")
ANS = os.path.join(REPO, "reports", "phase-05", "round21e-lead-answers-v2-grounded.json")
OUT = os.path.join(REPO, "reports", "phase-01", "round21g-a-b4-attribution.json")

TOPK = 10
CITE_K = 3


def load_samples():
    out = {}
    with open(DATASET, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                s = json.loads(line)
                out[s["id"]] = s
    return out


def build_services(samples):
    grants = runner.read_grants(DB)
    services, tvs = {}, {}
    for s in samples:
        key = tuple(s["identity"])
        if key in services:
            continue
        sc = runner.build_scope(grants, list(key))
        ctx = TrustedContext.from_session("eval-r21g", Role.STUDENT, "T-SYN",
                                          list(key), "t", "r")
        tv = sorted(CourseRAGService(build_syn_index(), ctx)
                    .derive_allowed_task_versions())[0]
        services[key] = RealLibraryRAGService(ctx, db_path=DB,
                                              material_scope=sc,
                                              query_mode="baseline")
        tvs[key] = tv
    return services, tvs


def main():
    samples = load_samples()
    decomp = json.load(open(DECOMP, encoding="utf-8"))
    b4 = decomp["detail"]["B4_different_doc"]
    ans = json.load(open(ANS, encoding="utf-8"))
    ans_map = {(r["sample_id"], r["sub_id"]): r for r in ans["rows"]}

    # 只构建 B4 相关样本所需的 identity（省时间）
    need_ids = sorted({it["sample_id"] for it in b4})
    need_samples = [samples[sid] for sid in need_ids if sid in samples]
    services, tvs = build_services(need_samples)

    con = sqlite3.connect(DB)
    def chunk_meta(cid):
        b = str(cid or "")
        b = b[5:] if b.startswith("REAL-") else b
        if "-" not in b:
            return None
        doc, u = b.rsplit("-", 1)
        try:
            u = int(u)
        except ValueError:
            return None
        row = con.execute(
            "select d.sensitive_status, d.usage_scope, d.metric_eligible, d.extract_status, "
            "d.course_code, c.heading from contexts c join documents d "
            "on d.doc_id=c.doc_id where c.doc_id=? and c.unit_index=?", (doc, u)).fetchone()
        if not row:
            return None
        return {"doc_id": doc, "unit": u, "sensitive": row[0], "usage_scope": row[1],
                "metric_eligible": row[2], "extract": row[3], "course": row[4], "heading": row[5]}

    results = []
    for item in b4:
        sid, sub = item["sample_id"], item["sub_id"]
        s = samples.get(sid)
        sub_rec = None
        if s:
            sub_rec = next((x for x in s["subs"] if x.get("sub_id") == sub), None)
        if not s or not sub_rec:
            results.append({"sample_id": sid, "sub_id": sub, "root_cause": "R6_GT_OR_QUALITY",
                            "note": "样本或子问题缺失"})
            continue
        q = sub_rec.get("sub_query") or ""
        gt = [g for g in (sub_rec.get("expected_evidence") or []) if g]
        key = tuple(s["identity"])
        svc, tv = services[key], tvs[key]

        res = svc.search(q, tv, top_k=TOPK)
        cits = res.get("citations") or []
        cand, gt_rank = [], None
        for i, c in enumerate(cits, 1):
            cid = c.get("chunk_id") if isinstance(c, dict) else getattr(c, "chunk_id", None)
            cand.append(str(cid))
            if gt_rank is None and str(cid) in gt:
                gt_rank = i

        a = ans_map.get((sid, sub)) or {}
        actual_cits = [str(x) for x in (a.get("citation_ids") or [])]
        body = str(a.get("body") or "")
        gt_in_cits = any(g in actual_cits for g in gt)

        if gt_rank is None:
            cause = "R1_NOT_RECALLED"
        elif gt_rank > CITE_K:
            cause = "R2_RANKED_TOO_LOW"
        elif gt_in_cits:
            # GT 被引用：看答案是否取材于它（用 GT chunk 的 15 字片段近似）
            m = chunk_meta(gt[0]) if gt else None
            picked = False
            if m:
                b2 = b2s = None
                try:
                    row = con.execute(
                        "select body_text from contexts c join documents d on d.doc_id=c.doc_id "
                        "where c.doc_id=? and c.unit_index=?", (m["doc_id"], m["unit"])).fetchone()
                    txt = (row[0] or "") if row else ""
                except Exception:
                    txt = ""
                norm = lambda x: "".join(str(x or "").split())
                nb, nt = norm(body), norm(txt)
                for i in range(max(0, len(nb) - 15 + 1)):
                    if nb[i:i + 15] in nt:
                        picked = True
                        break
            cause = "R5_EQUIVALENT_OR_GT_NARROW" if picked else "R4_ANSWER_PICKED_OTHER"
        else:
            cause = "R6_GT_OR_QUALITY"

        results.append({
            "sample_id": sid, "sub_id": sub, "query": q,
            "identity": list(key), "course_code": s.get("course_code"),
            "gt": gt, "gt_rank_in_top10": gt_rank,
            "candidates_top10": cand,
            "actual_citations": actual_cits,
            "gt_in_actual_citations": gt_in_cits,
            "answer_body": body[:220],
            "root_cause": cause,
            "gt_meta": [chunk_meta(g) for g in gt[:2] if chunk_meta(g)],
        })
    con.close()

    cnt = Counter(r["root_cause"] for r in results)
    out = {
        "generated_for": "Round 21-G / RAG-RELEASE-CLOSURE-07 (Lead)",
        "scope": "B4 的 20 条（E-G6 拆解中的跨文档桶）",
        "method": {
            "retrieval": "真实授权链路：runner.read_grants + build_scope + RealLibraryRAGService(query_mode=baseline)",
            "top_k": TOPK, "citation_k": CITE_K,
            "note": "未手工放权；gt_rank 为该子问题原文检索结果中的 1-based 位置",
        },
        "root_cause_counts": dict(cnt),
        "root_cause_definitions": {
            "R1_NOT_RECALLED": "GT 不在 top10 —— 原始候选漏召回",
            "R2_RANKED_TOO_LOW": "GT 在 top10 但排名 > 3，未进默认引用位",
            "R4_ANSWER_PICKED_OTHER": "GT 已被引用，但答案正文不含 GT 片段 —— 抽取选错",
            "R5_EQUIVALENT_OR_GT_NARROW": "GT 已被引用且答案取材于它 —— 标注/等价性判定问题",
            "R6_GT_OR_QUALITY": "GT chunk 本身不合格（sensitive/usage_scope/metric_eligible/授权）",
        },
        "records": results,
    }
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    json.dump(out, open(OUT, "w", encoding="utf-8"), ensure_ascii=False, indent=1)

    print("=== B4 二十条归因 ===")
    for k, v in cnt.most_common():
        print("  %-28s %d" % (k, v))
    print()
    for r in results:
        print("  %s/%s rank=%-5s %-26s %s" % (
            r["sample_id"], r["sub_id"], r.get("gt_rank_in_top10"),
            r["root_cause"], (r.get("query") or "")[:28]))
    print("saved:", OUT)


if __name__ == "__main__":
    main()
