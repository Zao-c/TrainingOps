# -*- coding: utf-8 -*-
"""验证 data/excluded/ 下的文档是否真的泄漏到学生检索结果。"""
import sqlite3, sys
sys.stdout.reconfigure(encoding="utf-8")
con = sqlite3.connect("assets/real/library.db")
cur = con.cursor()

# 1) 哪些 NEEDS_REVIEW 文档被当作引用返回过？
cur.execute("""SELECT doc_id, rel_path, sensitive_status FROM documents
               WHERE sensitive_status LIKE 'NEEDS_REVIEW%'""")
nr = cur.fetchall()
print("NEEDS_REVIEW docs:", len(nr))
for r in nr:
    print("  ", r[0], r[2])
    print("     ", r[1])

# 2) 检索 SQL 的过滤条件是什么
print()
print("=== 检查 SQL 过滤条件 ===")
import re
src = open("src/rag/library_service.py", encoding="utf-8").read()
m = re.search(r"_scoped_sql", src)
# 找出 sensitive_status 相关过滤
for line in src.splitlines():
    if "sensitive_status" in line or "extract_status" in line:
        print("  ", line.strip()[:160])
