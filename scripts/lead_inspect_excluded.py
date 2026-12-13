# -*- coding: utf-8 -*-
import sqlite3, sys
sys.stdout.reconfigure(encoding="utf-8")
con = sqlite3.connect("assets/real/library.db")
cur = con.cursor()
cur.execute("""SELECT d.doc_id, d.rel_path, d.extract_status, d.sensitive_status, d.course_code
               FROM documents d WHERE d.rel_path LIKE ?""", ("%excluded%",))
rows = cur.fetchall()
print("total excluded docs:", len(rows))
from collections import Counter
print("extract_status:", Counter(r[2] for r in rows))
print("sensitive_status:", Counter(r[3] for r in rows))
print("course_code:", Counter(r[4] for r in rows))
print()
print("sample:")
for r in rows[:5]:
    print("  doc_id=%s extract=%s sensitive=%s course=%s" % (r[0], r[2], r[3], r[4]))
    print("     ", r[1])
