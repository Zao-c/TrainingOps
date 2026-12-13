# -*- coding: utf-8 -*-
import sqlite3, os, sys
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
DB = os.path.join(ROOT, "assets", "real", "library.db")
con = sqlite3.connect("file:" + DB + "?mode=ro", uri=True)
con.row_factory = sqlite3.Row
TERMS = ["绝缘靴", "避雷器", "避雷针", "雷雨", "EtherCAT", "LM317", "从站", "工件坐标系", "三点法"]
for t in TERMS:
    rows = con.execute(
        "select d.course_code, d.rel_path, c.unit_index, substr(c.body_text,1,80) as b "
        "from contexts c join documents d on d.doc_id=c.doc_id "
        "where c.body_text like ? and d.sensitive_status='SAFE' limit 4",
        ("%" + t + "%",)).fetchall()
    print("="*60)
    print("TERM", t, "hits:", len(rows))
    for r in rows:
        print("   ", r["course_code"], "|", r["rel_path"][:60], "| unit", r["unit_index"], "|", (r["b"] or "").replace("\n"," ")[:70])
con.close()
