# -*- coding: utf-8 -*-
"""Round-07 数据集独立校验：跨 split 去重 + 历史集 sha256 + 等价契约反例。

只读；不读 blind 的题面内容到 stdout（只输出统计与 id），避免开发期泄漏。
"""
import hashlib, json, os, sys, collections
sys.path.insert(0, os.getcwd())
from src.rag.eval import equivalence as eq

ROOT = os.getcwd()
P5 = os.path.join(ROOT, "evaluations", "phase-05")
FILES = {s: os.path.join(P5, "rag_round07_%s.jsonl" % s) for s in ("dev", "val", "blind")}

def load(split, with_text=True):
    out = []
    for line in open(FILES[split], encoding="utf-8"):
        if line.strip():
            d = json.loads(line)
            if not with_text:
                for k in ("query", "evidence_heading", "provenance_note", "notes"):
                    d.pop(k, None)
            out.append(d)
    return out

print("=" * 78)
print("### 1) 三套之间去重校验（禁止改写同一问题凑数）")
dev, val, blind = load("dev"), load("val"), load("blind")
def norm(s): return eq.normalize_text(s)
sets = {"dev": dev, "val": val, "blind": blind}
dup_q = []
for a in ("dev", "val", "blind"):
    for b in ("dev", "val", "blind"):
        if a >= b: continue
        qa = {norm(x["query"]): x["id"] for x in sets[a]}
        qb = {norm(x["query"]): x["id"] for x in sets[b]}
        common = set(qa) & set(qb)
        dup_q += [(a, b, qa[q], qb[q]) for q in common]
print("cross-split identical queries =", len(dup_q))
if dup_q: print("  ", dup_q[:5])

# 同一证据被多个问题使用（同一 split 内已由构建器拦截，这里查跨 split）
ev = collections.defaultdict(list)
for s, rows in sets.items():
    for x in rows:
        for e in x.get("expected_evidence") or []:
            ev[e].append((s, x["id"]))
cross_ev = {k: v for k, v in ev.items() if len({x[0] for x in v}) > 1}
print("evidence used across splits =", len(cross_ev))

# 语义近似：同证据 + 高 bigram 重合的 query 对（跨 split）
def bigr(t):
    t = "".join(norm(t).split()).lower()
    return set(t[i:i+2] for i in range(len(t)-1))
near = []
allrows = [(s, x) for s, rows in sets.items() for x in rows]
for i in range(len(allrows)):
    for j in range(i+1, len(allrows)):
        s1, x1 = allrows[i]; s2, x2 = allrows[j]
        if s1 == s2: continue
        if set(x1.get("expected_evidence") or []) != set(x2.get("expected_evidence") or []):
            continue
        b1, b2 = bigr(x1["query"]), bigr(x2["query"])
        if not b1 or not b2: continue
        jac = len(b1 & b2) / len(b1 | b2)
        if jac >= 0.5:
            near.append({"a": x1["id"], "b": x2["id"], "jaccard": round(jac, 3),
                         "same_evidence": True})
print("semantically near-identical query pairs (cross-split, same evidence, jaccard>=0.5) =", len(near))
for n in near[:5]: print("  ", n)

print()
print("### 2) 历史三套逐字节未改校验")
HIST = {
 "evaluations/phase-02/rag_quality_golden.jsonl": "4c62526c7895b72f2658380a9cab6fd064f5be1b488fa17cfa7e8d41b9fb3156",
 "evaluations/phase-03/rag_quality_golden.jsonl": "5cc96d8769b0b52d0619c8e0af49b8bdff11879fcf1ed05e5bb8e8bfb47ff0f3",
 "evaluations/phase-04/rag_round06_blind.jsonl": "e26672f59c6668bf3d0a2afed801ad2496d7115536238c482e252eefd8be0a88",
}
ok_hist = True
for p, expect in HIST.items():
    h = hashlib.sha256(open(os.path.join(ROOT, p), "rb").read()).hexdigest()
    same = (h == expect)
    ok_hist = ok_hist and same
    print("%-52s %s %s" % (os.path.basename(p), "UNCHANGED" if same else "CHANGED!!", h[:32]))
print("HISTORICAL_ALL_UNCHANGED =", ok_hist)
# phase-04 冻结元数据一致性
meta4 = json.load(open(os.path.join(ROOT, "evaluations/phase-04/rag_round06_blind.frozen.json"), encoding="utf-8"))
print("phase-04 meta sha == actual:", meta4["golden_sha256"] == HIST["evaluations/phase-04/rag_round06_blind.jsonl"])

print()
print("### 3) 冻结元数据（phase-05 blind）")
meta5 = json.load(open(os.path.join(P5, "rag_round07_blind.frozen.json"), encoding="utf-8"))
actual5 = hashlib.sha256(open(FILES["blind"], "rb").read()).hexdigest()
print("golden_sha256      =", meta5["golden_sha256"])
print("actual sha256      =", actual5)
print("match              =", meta5["golden_sha256"] == actual5)
print("n_samples          =", meta5["n_samples"])
print("splits             =", meta5["splits"])
print("relevance          =", meta5["relevance"])
print("courses            =", meta5["courses"])
print("per_sample_sha256  =", len(meta5["per_sample_sha256"]), "entries")

print()
print("### 4) 语义等价契约反例证明（相似页面不算等价）")
groups = eq.load_evidence_groups(os.path.join(ROOT, "assets/real/library.db"))
# 构造反例：同文档相邻 unit、标题前缀相同、内容不同 -> 必须判不等价
from src.contracts import Role, TrustedContext
from src.rag.eval import runner
db = os.path.join(ROOT, "assets/real/library.db")
grants = runner.read_grants(db)
scope = runner.build_scope(grants, ["C1-SYN"])

cases = []
# 反例 A：同文档相邻两个 unit（内容不同）
rows = list(groups.values())
# 找一对：同一 doc 的相邻 unit，且不同组
by_doc = collections.defaultdict(list)
for g in groups.values():
    for m in g.members:
        by_doc[m.doc_id].append((m.unit_index, g))
pairs = 0
for doc, lst in by_doc.items():
    lst.sort()
    for i in range(len(lst)-1):
        u1, g1 = lst[i]; u2, g2 = lst[i+1]
        if u2 == u1+1 and g1.key != g2.key:
            m1, m2 = g1.members[0], g2.members[0]
            sample = {"id": "CASE-A", "course_code": m1.course_code,
                      "expected_evidence": ["REAL-%s-%d" % (m1.doc_id, m1.unit_index)]}
            cit = {"chunk_id": "REAL-%s-%d" % (m2.doc_id, m2.unit_index),
                   "course_code": m2.course_code}
            ok, reason = eq.is_equivalent_citation(sample, cit, scope=scope, groups=groups)
            cases.append({"case": "同文档相邻 unit（内容不同）", "doc": doc,
                          "u1": u1, "u2": u2, "equivalent": ok, "reason": reason,
                          "expect": "content_not_equivalent"})
            pairs += 1
            break
    if pairs >= 2: break

# 反例 B：跨课程同文（内容相同但课程不同）
cross = []
keys = {}
for g in groups.values():
    sig = (g.heading_norm, g.body_norm)
    keys.setdefault(sig, []).append(g)
for sig, gs in keys.items():
    courses = {g.course_code for g in gs}
    if len(courses) > 1:
        g1, g2 = gs[0], gs[1]
        if g1.course_code != g2.course_code:
            m1, m2 = g1.members[0], g2.members[0]
            sample = {"id": "CASE-B", "course_code": m1.course_code,
                      "expected_evidence": ["REAL-%s-%d" % (m1.doc_id, m1.unit_index)]}
            cit = {"chunk_id": "REAL-%s-%d" % (m2.doc_id, m2.unit_index),
                   "course_code": m2.course_code}
            ok, reason = eq.is_equivalent_citation(sample, cit, scope=scope, groups=groups)
            cases.append({"case": "跨课程同文（内容相同、课程不同）",
                          "c1": g1.course_code, "c2": g2.course_code,
                          "equivalent": ok, "reason": reason,
                          "expect": "course_mismatch"})
            break
    if len(cross) >= 1 and any(c["case"].startswith("跨课程") for c in cases): break

# 反例 C：真正的等价命中（同组不同副本）应判 True
for g in groups.values():
    if g.size >= 2 and len({m.doc_id for m in g.members}) >= 2:
        m1, m2 = g.members[0], g.members[1]
        sample = {"id": "CASE-C", "course_code": m1.course_code,
                  "expected_evidence": ["REAL-%s-%d" % (m1.doc_id, m1.unit_index)]}
        cit = {"chunk_id": "REAL-%s-%d" % (m2.doc_id, m2.unit_index),
               "course_code": m2.course_code}
        ok, reason = eq.is_equivalent_citation(sample, cit, scope=scope, groups=groups)
        cases.append({"case": "同组不同副本（应算等价命中）", "course": m1.course_code,
                      "equivalent": ok, "reason": reason, "expect": "equivalent"})
        break

for c in cases:
    verdict = "PASS" if c["reason"] == c["expect"] else "FAIL"
    print("%s | %-34s reason=%-26s expect=%-24s equivalent=%s" %
          (verdict, c["case"], c["reason"], c["expect"], c["equivalent"]))
all_pass = all(c["reason"] == c["expect"] for c in cases)
print("CONTRACT_COUNTEREXAMPLES_PASS =", all_pass)
