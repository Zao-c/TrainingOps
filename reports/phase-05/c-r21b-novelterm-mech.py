import sys, json, sqlite3; sys.path.insert(0,".")
from src.library.search import _fts_query
DB="assets/real/library.db"
con = sqlite3.connect("file:"+DB+"?mode=ro", uri=True); con.row_factory = sqlite3.Row
def df(t):
    try:
        return con.execute("select count(*) from assets_fts where assets_fts match ?", ('"%s"'%t,)).fetchone()[0]
    except Exception as e:
        return -1
print("="*88)
print("3 条反例被误杀的完整机制：长中文串被判为「库外新词」")
print("="*88)
cases = [
  ("R20-D-028/S1", "雷雨天巡视室外高压设备要穿什么？", "雷雨天巡视室外高压设备要穿什"),
  ("R20-D-003/S2", "雷雨天巡视室外高压设备要穿什么、要离哪些设备远一点？", None),
  ("R20-D-023/S2", "开学第一课要恢复哪三项操作肌肉记忆、每项怎么验证？", None),
]
for label, q, detail in cases:
    print()
    print("  %s" % label)
    print("    Q: %s" % q)
    # 模拟：把问句按不同粒度切，看 DF
    import re
    cjk = "".join(re.findall(r"[\u4e00-\u9fff]", q))
    print("    纯中文串长度 = %d" % len(cjk))
    # 前 N 字作为「长串」测试
    for n in (6, 8, 10, 12, 14):
        frag = cjk[:n]
        print("      %2d 字片段 %r DF=%d" % (n, frag, df(frag)))
    if detail:
        print("    assess 判定的 detail = %r (DF=%d)" % (detail, df(detail)))