# -*- coding: utf-8 -*-
import sqlite3, sys
from collections import Counter
sys.stdout.reconfigure(encoding="utf-8")
con = sqlite3.connect("assets/real/library.db")
cur = con.cursor()
cur.execute("""SELECT extract_status, sensitive_status, COUNT(*) FROM documents
               WHERE rel_path LIKE '%/excluded/%' GROUP BY 1,2 ORDER BY 3 DESC""")
rows = cur.fetchall()
print("=== excluded/ 文档按 (extract,sensitive) 分组 ===")
tot = 0
for r in rows:
    print("  (%s, %s): %d" % (r[0], r[1], r[2]))
    tot += r[2]
print("  total:", tot)
print()
cur.execute("""SELECT COUNT(*) FROM documents WHERE rel_path LIKE '%/excluded/%'
               AND extract_status='indexed' AND sensitive_status='SAFE'""")
print("SAFE+indexed 的 excluded 文档:", cur.fetchone()[0])
cur.execute("""SELECT COUNT(*) FROM documents WHERE rel_path LIKE '%/excluded/%'
               AND extract_status='indexed'""")
print("indexed 的 excluded 文档:", cur.fetchone()[0])
