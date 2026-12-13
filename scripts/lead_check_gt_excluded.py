# -*- coding: utf-8 -*-
import json, sqlite3, sys
from collections import Counter
sys.stdout.reconfigure(encoding="utf-8")

con = sqlite3.connect("assets/real/library.db")
cur = con.cursor()
cur.execute("SELECT doc_id, rel_path FROM documents")
path_of = dict(cur.fetchall())

def is_excluded(p):
    return "/excluded/" in (p or "").replace("\\", "/")

total_gt = 0
excl_gt = 0
subs_total = 0
subs_with_excl_gt = 0
cats = Counter()

with open("evaluations/round20/round20_multi_question.jsonl", encoding="utf-8") as f:
    for line in f:
        line = line.strip()
        if not line:
            continue
        d = json.loads(line)
        for s in d.get("subs") or []:
            evs = s.get("expected_evidence") or []
            if not s.get("expected_answerable"):
                continue
            subs_total += 1
            has = False
            for ev in evs:
                total_gt += 1
                body = ev[5:] if ev.startswith("REAL-") else ev
                doc_id = body.rsplit("-", 1)[0] if "-" in body else body
                p = path_of.get(doc_id) or ""
                if is_excluded(p):
                    excl_gt += 1
                    has = True
            if has:
                subs_with_excl_gt += 1
                for sub in ("admin_noise", "low_text_ppt", "temp_files", "unrelated"):
                    if "/excluded/" + sub in (path_of.get((ev[5:] if ev.startswith("REAL-") else ev).rsplit("-",1)[0]) or ""):
                        cats[sub] += 1

print("=== Round 20 评测集 GT 与 excluded/ 的关系 ===")
print("有答案子问题数:", subs_total)
print("GT evidence 总数:", total_gt)
print("GT 指向 excluded/ 的条数:", excl_gt, "(%.1f%%)" % (100.0*excl_gt/total_gt if total_gt else 0))
print("含 excluded GT 的子问题数:", subs_with_excl_gt, "(%.1f%%)" % (100.0*subs_with_excl_gt/subs_total if subs_total else 0))
print("按子目录:", dict(cats))
