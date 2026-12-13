# -*- coding: utf-8 -*-
"""检查 excluded/unrelated 里那些章节课件，是否在 active/ 等合法目录也有对应。"""
import sqlite3, sys
sys.stdout.reconfigure(encoding="utf-8")
con = sqlite3.connect("assets/real/library.db")
cur = con.cursor()

print("=== 各 source_root / 目录前缀的文档数（按 extract+sensitive 状态）===")
cur.execute("""SELECT source_root,
                      SUM(CASE WHEN extract_status='indexed' AND sensitive_status='SAFE' THEN 1 ELSE 0 END) AS usable,
                      COUNT(*) AS total
               FROM documents GROUP BY source_root""")
for r in cur.fetchall():
    print("  root=%-28s usable=%4d total=%4d" % (r[0], r[1], r[2]))

print()
print("=== 路径里含 excluded 的可用文档（indexed+SAFE）汇总 ===")
cur.execute("""SELECT rel_path FROM documents
               WHERE rel_path LIKE '%/excluded/%'
                 AND extract_status='indexed' AND sensitive_status='SAFE'
               ORDER BY rel_path""")
rows = [r[0] for r in cur.fetchall()]
print("count:", len(rows))
from collections import Counter
sub = Counter()
for p in rows:
    parts = p.replace("\\", "/").split("/excluded/")
    if len(parts) > 1:
        sub[parts[1].split("/")[0]] += 1
print("by subdir:", dict(sub))
print()
print("=== 合法可用的电子技术类章节文档（非 excluded）===")
cur.execute("""SELECT rel_path FROM documents
               WHERE extract_status='indexed' AND sensitive_status='SAFE'
                 AND rel_path NOT LIKE '%/excluded/%'
                 AND (rel_path LIKE '%章%' OR rel_path LIKE '%电子%' OR rel_path LIKE '%电路%')
               LIMIT 25""")
for r in cur.fetchall():
    print("  ", r[0])
