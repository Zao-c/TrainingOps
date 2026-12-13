import sys, json, sqlite3; sys.path.insert(0,".")
sys.path.insert(0, "experiments/round21b")
import variants as V
from src.rag import retrieval as RET
DB="assets/real/library.db"
con = sqlite3.connect("file:"+DB+"?mode=ro", uri=True)
cache = {}
def df(token):
    t = str(token)
    if t in cache: return cache[t]
    try:
        row = con.execute("select count(*) from assets_fts where assets_fts match ?", ('"%s"'%t,)).fetchone()
        v = int(row[0]) if row else 0
    except Exception:
        v = 0
    cache[t] = v
    return v
print("="*88)
print("验证条件 1（带 corpus_df 探针，模拟真实调用）")
print("="*88)
cases = [
  ("雷雨天巡视室外高压设备要穿什么", "长描述句 GT有答案 应放行"),
  ("谐波减速器设计寿命是多少小时", "长查询 库外参数 应拒答"),
  ("开学第一课要恢复哪三项操作肌肉记忆", "长描述句 GT有答案 应放行"),
  ("液氮杜瓦瓶真空度低于多少必须重新抽真空", "长查询 库外参数 应拒答"),
]
for q, kind in cases:
    spans = RET.find_novel_term_spans(q, corpus_df=df)
    dropped = [s for s in spans if len(s) > V.NOVEL_SPAN_MAX_CHARS]
    kept = [s for s in spans if len(s) <= V.NOVEL_SPAN_MAX_CHARS]
    print()
    print("  %s" % q)
    print("    %s" % kind)
    print("    spans=%r" % (spans,))
    print("    >6字丢弃=%r  <=6字保留=%r" % (dropped, kept))
    if dropped and not kept:
        print("    -> 修复会放行（正确）" if "应放行" in kind else "    -> **修复会放行（错误！应该拒答）**")
    elif kept:
        print("    -> 仍会拒答（正确）" if "应拒答" in kind else "    -> **仍会拒答（错误！应该放行）**")