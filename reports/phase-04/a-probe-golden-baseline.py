#!/usr/bin/env python
"""rr06-a probe: baseline accuracy of DeterministicRouter.classify on the 3
historical golden intent sets. READ-ONLY: imports the real module, writes nothing
except stdout. Used to prove zero regression after the routing fix.
"""
import json, sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from src.agent.nodes import DeterministicRouter

r = DeterministicRouter()
FILES = ["evaluations/phase-01/golden_intents.jsonl",
         "evaluations/phase-01/golden_intents_v2.jsonl",
         "evaluations/phase-01/golden_intents_v3.jsonl"]
tot = ok_n = 0
for f in FILES:
    rows = [json.loads(l) for l in open(f, encoding="utf-8") if l.strip()]
    n = ok = 0
    fails = []
    for c in rows:
        got = r.classify(c["text"]).value
        n += 1
        if got == c["expected_intent"]:
            ok += 1
        else:
            fails.append((c["id"], c["expected_intent"], got, c["text"][:40]))
    print(f"== {f}: {ok}/{n} = {ok/n:.4f}")
    for f_ in fails:
        print("   FAIL", f_[0], "want", f_[1], "got", f_[2], "|", f_[3])
    tot += n; ok_n += ok
print(f"TOTAL {ok_n}/{tot} = {ok_n/tot:.4f}")
