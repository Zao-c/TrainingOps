# -*- coding: utf-8 -*-
"""那 12 条指向 excluded 的 GT，其答案内容是否在非 excluded 文档里也有。"""
import json, sqlite3, sys
sys.stdout.reconfigure(encoding="utf-8")

con = sqlite3.connect("assets/real/library.db")
cur = con.cursor()
cur.execute("SELECT doc_id, rel_path, title FROM documents")
docs = {r[0]: (r[1], r[2]) for r in cur.fetchall()}

def is_excluded(p):
    return "/excluded/" in (p or "").replace("\\", "/")

targets = []
with open("evaluations/round20/round20_multi_question.jsonl", encoding="utf-8") as f:
    for line in f:
        line = line.strip()
        if not line:
            continue
        d = json.loads(line)
        for s in d.get("subs") or []:
            if not s.get("expected_answerable"):
                continue
            for ev in (s.get("expected_evidence") or []):
                body = ev[5:] if ev.startswith("REAL-") else ev
                doc_id = body.rsplit("-", 1)[0] if "-" in body else body
                p = docs.get(doc_id, ("", ""))[0]
                if is_excluded(p):
                    targets.append((d["id"], s.get("sub_id"), s.get("sub_query"), doc_id, p))

print("指向 excluded 的 GT:", len(targets))
print()
for sid, sub, q, doc_id, p in targets:
    # 原文件名（去掉 excluded/unrelated 前缀）
    fname = p.split("/")[-1]
    # 在非 excluded 文档里找同名/同章节
    cur.execute("""SELECT doc_id, rel_path FROM documents
                   WHERE rel_path LIKE ? AND rel_path NOT LIKE '%/excluded/%'""",
                ("%" + fname,))
    alts = cur.fetchall()
    print("%s/%s  %s" % (sid, sub, fname))
    print("   queries:", (q or "")[:60])
    if alts:
        print("   非 excluded 同名替代:", len(alts))
        for a in alts[:3]:
            print("      ", a[1])
    else:
        # 找同章节关键词
        key = fname.split("第")[1].split("章")[0] if "第" in fname and "章" in fname else None
        if key:
            cur.execute("""SELECT COUNT(*) FROM documents
                           WHERE rel_path LIKE ? AND rel_path NOT LIKE '%/excluded/%'""",
                        ("%第" + key + "章%",))
            n = cur.fetchone()[0]
            print("   无同名替代；非 excluded 中含'第%s章'的文档数: %d" % (key, n))
        else:
            print("   无同名替代")
