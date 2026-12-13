
# -*- coding: utf-8 -*-
import os, sys, json
sys.path.insert(0, os.getcwd())
from src.rag import retrieval as RET
import sqlite3
con = sqlite3.connect('assets/real/library.db')
con.row_factory = sqlite3.Row

def fts_count(term):
    try:
        r = con.execute("select count(*) from assets_fts where assets_fts match ?", ('"%s"' % term.replace('"','""'),)).fetchone()
        return r[0]
    except Exception as e:
        return 'ERR:' + str(e)

def fts_rows(term, n=3):
    try:
        rows = con.execute("select doc_id, unit_index, heading, substr(body,1,120) b from assets_fts where assets_fts match ? limit ?", ('"%s"' % term.replace('"','""'), n)).fetchall()
        return [dict(r) for r in rows]
    except Exception as e:
        return 'ERR:' + str(e)

for t in ["10036","9v","led","plc","s7-1500","hx-8800","7a3f","13849","pld","iso","示教器","液氮","杜瓦","真空度","固件升级","报警码","转数计数器"]:
    print(t, "->", fts_count(t))
print("---- 10036 rows ----")
print(json.dumps(fts_rows("10036"), ensure_ascii=False, indent=1))
print("---- 真空度 rows ----")
print(json.dumps(fts_rows("真空度"), ensure_ascii=False, indent=1))
print("---- 固件 rows ----")
print(json.dumps(fts_rows("固件"), ensure_ascii=False, indent=1))
