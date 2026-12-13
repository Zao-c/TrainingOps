import sys, sqlite3; sys.path.insert(0,".")
con = sqlite3.connect("file:assets/real/library.db?mode=ro", uri=True); con.row_factory = sqlite3.Row
SQL = "select d.rel_path, d.course_code, d.sensitive_status, d.extract_status, c.heading, c.body_text from documents d join contexts c on c.doc_id=d.doc_id where d.doc_id=? and c.unit_index=?"
print("="*88)
print("验证 3 条反例的 GT 证据是否真的在库里")
print("="*88)
cases = [
  ("R20-D-028/S1", "REAL-doc_418d45c42eab58c6-48", "雷雨天巡视室外高压设备要穿什么？"),
  ("R20-D-003/S2", "REAL-doc_418d45c42eab58c6-48", "雷雨天巡视室外高压设备要穿什么、要离哪些设备远一点？"),
  ("R20-D-023/S2", "REAL-doc_d53efe9e977434e0-12", "开学第一课要恢复哪三项操作肌肉记忆、每项怎么验证？"),
]
for label, cid, q in cases:
    print()
    print("  %s" % label)
    print("    query: %s" % q)
    body = cid[5:] if cid.startswith("REAL-") else cid
    doc_id, unit = body.rsplit("-", 1)
    row = con.execute(SQL, (doc_id, int(unit))).fetchone()
    if row is None:
        print("    GT 证据行不存在！doc=%s unit=%s" % (doc_id, unit)); continue
    print("    文档: %s" % (row["rel_path"] or "")[-52:])
    print("    课程=%s 状态=%s/%s" % (row["course_code"], row["sensitive_status"], row["extract_status"]))
    print("    heading: %s" % (row["heading"] or "")[:70])
    txt = " ".join(str(row["body_text"] or "").split())
    print("    body   : %s" % txt[:280])