import sys, json, sqlite3; sys.path.insert(0, ".")
from collections import Counter
from src.library.authz import AUTHORIZED_ROOTS
from src.library.search import _fts_query, scope_conditions
from src.rag.eval import runner
DB = "assets/real/library.db"
grants = runner.read_grants(DB)
sc = runner.build_scope(grants, ["C1-SYN"])
con = sqlite3.connect("file:" + DB + "?mode=ro", uri=True)
con.row_factory = sqlite3.Row
rows = [json.loads(l) for l in open("evaluations/round20/round20_multi_question.jsonl", encoding="utf-8") if l.strip()]
subs = []
for r in rows:
    if tuple(r["identity"]) != ("C1-SYN",):
        continue
    for s in r["subs"]:
        if s["expected_answerable"]:
            subs.append({"q": s["sub_query"], "expected": s["expected_evidence"] or []})
print("=" * 76)
print("GT 在候选中的排名分布（解释为何 top_k=10 无效）")
print("=" * 76)
roots = tuple(AUTHORIZED_ROOTS)
ph = ",".join("?" for _ in roots)
frag, sp = scope_conditions(sc, "d")
sql = ("select f.doc_id, f.unit_index from assets_fts f"
       " join documents d on d.doc_id=f.doc_id"
       " where assets_fts match ?"
       " and d.sensitive_status='SAFE'"
       " and d.extract_status='indexed'"
       " and d.source_root in (" + ph + ")"
       " " + frag +
       " order by bm25(assets_fts) limit 10")
ranks = []
for s in subs:
    expr, _ = _fts_query(s["q"])
    if not expr:
        continue
    rs = con.execute(sql, (expr, *roots, *sp)).fetchall()
    ids = ["REAL-%s-%d" % (r["doc_id"], r["unit_index"]) for r in rs]
    exp = set(s["expected"])
    rank = next((i + 1 for i, cid in enumerate(ids) if cid in exp), None)
    ranks.append(rank)
print()
print("C1 有答案子问题共 %d 条" % len(ranks))
c = Counter(r if r else "MISS" for r in ranks)
for k in sorted(c, key=lambda x: (x == "MISS", x)):
    print("  排名 %-5s : %d 条" % (k, c[k]))
in3 = sum(1 for r in ranks if r and r <= 3)
in10 = sum(1 for r in ranks if r and r <= 10)
print()
print("排名 <=3  (ANSWER_CITATION_K=3 内): %d" % in3)
print("排名 <=10 (候选扩容后可见):        %d" % in10)
print("差集 = %d 条：扩容后召回到了，但引用被截断丢弃" % (in10 - in3))