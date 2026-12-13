# -*- coding: utf-8 -*-
import sqlite3, os, sys
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
DB = os.path.join(ROOT, "assets", "real", "library.db")
con = sqlite3.connect("file:" + DB + "?mode=ro", uri=True)
con.row_factory = sqlite3.Row
TERMS = ["输出电流", "最大输出电流", "从站数量", "从站", "坐标系设置", "示教器", "三点法", "工具坐标系"]
for t in TERMS:
    rows = con.execute(
        "select d.course_code, d.rel_path, c.unit_index, substr(c.body_text,1,100) as b "
        "from contexts c join documents d on d.doc_id=c.doc_id "
        "where c.body_text like ? and d.sensitive_status='SAFE' limit 3",
        ("%" + t + "%",)).fetchall()
    print("TERM [%s] hits=%d" % (t, len(rows)))
    for r in rows:
        print("   ", r["course_code"], "|", os.path.basename(r["rel_path"])[:40], "| u", r["unit_index"], "|", (r["b"] or "").replace(chr(10)," ")[:80])
con.close()
