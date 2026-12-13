# -*- coding: utf-8 -*-
"""D-G15 等价性验证：默认配置下节点改动前后服务层输出必须完全一致。

① svc.search(q, tv)   （改动后节点写法）与
   svc.search(q, tv, top_k=3)（改动前节点写法）
   在 candidate_k=3 时必须逐字段一致（chunk_id / title / locator / reason / score）。
② 开启 candidate_k=10 后，svc.search(q, tv) 必须真的取到 10 条候选
   （证明配置不再被节点层的硬编码 3 覆盖）。
服务**按 identity 建一次复用**，避免 104×N 次重复构造（上一版因此超时）。
"""
import json, os, sys
from collections import Counter
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from src.contracts import Role, TrustedContext
from src.rag import CourseRAGService, build_syn_index
from src.rag.eval import runner
from src.rag.library_service import RealLibraryRAGService

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB = os.path.join(REPO, "assets", "real", "library.db")
DATA = os.path.join(REPO, "evaluations", "round20", "round20_multi_question.jsonl")

def load_subs():
    subs = []
    for line in open(DATA, encoding="utf-8"):
        if not line.strip(): continue
        r = json.loads(line)
        for s in r["subs"]:
            subs.append({"identity": tuple(r["identity"]), "q": s["sub_query"]})
    return subs

grants = runner.read_grants(DB)

def build(identity, **kw):
    sc = runner.build_scope(grants, list(identity))
    ctx = TrustedContext.from_session("r21d-eq", Role.STUDENT, "T-SYN",
                                      list(identity), "t", "r")
    tv = sorted(CourseRAGService(build_syn_index(), ctx)
                .derive_allowed_task_versions())[0]
    return RealLibraryRAGService(ctx, db_path=DB, material_scope=sc,
                                 query_mode="baseline", **kw), tv

subs = load_subs()
idents = sorted({s["identity"] for s in subs}, key=str)

# 每个 identity 两套服务：默认配置（等价性）与扩容配置（生效性）
default_svc = {i: build(i) for i in idents}
big_svc = {i: build(i, candidate_k=10, answer_citation_k=10) for i in idents}

print("==" * 40)
print("① 默认配置（candidate_k=3）：top_k=None vs top_k=3 逐字段一致")
bad = 0
for s in subs:
    svc, tv = default_svc[s["identity"]]
    ra = svc.search(s["q"], tv)                 # 改动后节点写法
    rb = svc.search(s["q"], tv, top_k=3)        # 改动前节点写法
    ca = [(c["chunk_id"], c["title"], c["locator"], c["reason"], c["score"])
          for c in ra["citations"]]
    cb = [(c["chunk_id"], c["title"], c["locator"], c["reason"], c["score"])
          for c in rb["citations"]]
    if ca != cb or ra["reason"] != rb["reason"]:
        bad += 1
        print("  差异 %s: %r vs %r" % (s["q"][:24], ca, cb))
print("  不一致子问题数 = %d / %d" % (bad, len(subs)))

print("==" * 40)
print("② 扩容配置：svc.search(q,tv) 是否真的取到 ≥4 条候选")
d = Counter(); e = Counter()
for s in subs:
    svc, tv = default_svc[s["identity"]]
    d[svc.search(s["q"], tv)["n_candidates"]] += 1
    big, tvb = big_svc[s["identity"]]
    rb = big.search(s["q"], tvb)
    e[rb["n_candidates"]] += 1
print("  默认 n_candidates 分布: %r" % dict(sorted(d.items())))
print("  扩容 n_candidates 分布: %r" % dict(sorted(e.items())))
print("  扩容后候选>3 的子问题数 = %d / %d"
      % (sum(v for k, v in e.items() if k > 3), len(subs)))
print()
print("结论：默认行为一致 = %s；配置在节点等价写法下真实生效 = %s"
      % (bad == 0, sum(v for k, v in e.items() if k > 3) > 0))
sys.exit(0 if bad == 0 else 1)
