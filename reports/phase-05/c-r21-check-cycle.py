import sys, sqlite3; sys.path.insert(0,".")
con = sqlite3.connect("file:assets/real/library.db?mode=ro", uri=True); con.row_factory = sqlite3.Row
print("="*80)
print("轨迹 AND 节拍 命中 38 行，看是否真能回答「这条轨迹的节拍是多少秒」")
print("="*80)
rows = con.execute(
  "select d.rel_path, c.body_text from assets_fts f"
  " join documents d on d.doc_id=f.doc_id"
  " join contexts c on c.doc_id=f.doc_id and c.unit_index=f.unit_index"
  " where assets_fts match ? limit 6", ('"轨迹" AND "节拍"',)).fetchall()
for i, r in enumerate(rows, 1):
    txt = " ".join(str(r["body_text"] or "").split())
    print("  [%d] %s" % (i, (r["rel_path"] or "")[-46:]))
    print("      %s" % txt[:150])