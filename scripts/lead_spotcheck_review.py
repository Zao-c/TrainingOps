# -*- coding: utf-8 -*-
import json, sys
sys.stdout.reconfigure(encoding="utf-8")
d = json.load(open("reports/phase-05/round21e-lead-human-reviewed.json", encoding="utf-8"))
recs = d["records"]
from collections import defaultdict
by = defaultdict(list)
for r in recs: by[r["human_label"]].append(r)
for lab in ("CORRECT","PARTIAL","GAP_ABSTAIN","CITATION_ONLY"):
    print("===== %s (%d) 抽样 =====" % (lab, len(by[lab])))
    for r in by[lab][:3]:
        print("  %s/%s Q: %s" % (r["sample_id"], r["sub_id"], r["query"][:46]))
        print("     A: %s" % str(r["actual_answer"])[:170].replace(chr(10)," "))
        print("     ov=%.3f note=%s" % (r["gt_3gram_overlap"], r["review_note"][:70]))
    print()

