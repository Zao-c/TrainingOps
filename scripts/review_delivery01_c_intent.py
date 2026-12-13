"""E2E 步骤 7/8 根因定位：意图分类 + interrupt 全链路。"""
import json, os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from src.agent.nodes import _explain_classify, DeterministicRouter
from src.contracts import Intent

texts = [
    "第二步我还是不会，帮我记一下",
    "帮我记一下",
    "我不会",
    "记录困难",
    "记一下",
    "第二步我还是不会",
]
print("=== _explain_classify ===")
for t in texts:
    intent, reasons = _explain_classify(t)
    print("%-32r -> %-22s %s" % (t, intent.value, reasons))
print()
r = DeterministicRouter()
for t in texts:
    print("%-32r -> %s" % (t, r.classify(t).value))
