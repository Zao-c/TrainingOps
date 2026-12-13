
# -*- coding: utf-8 -*-
"""审计第一项：身份口径逐样本核对。"""
import json
from collections import Counter
rows=[json.loads(l) for l in open("evaluations/round20/round20_multi_question.jsonl",encoding="utf-8")]
print("="*72)
print("48 条样本的 identity 分布")
print("="*72)
print(Counter(tuple(r.get("identity") or []) for r in rows))
print()
c2=[r for r in rows if (r.get("identity") or [""])[0]=="C2-SYN"]
print("C2-SYN 样本 %d 条：" % len(c2))
n_ans=n_noa=0
for r in c2:
    a=sum(1 for s in r["subs"] if s["expected_answerable"])
    n=len(r["subs"])-a
    n_ans+=a; n_noa+=n
    print("  %s course=%-8s subs=%d (有答案%d/无答案%d) task_version=%s" % (
        r["id"],r["course_code"],r["n_subs"],a,n,r.get("task_version_id")))
print("  C2 子问题合计: 有答案 %d / 无答案 %d / 总 %d" % (n_ans,n_noa,n_ans+n_noa))
print()
print("="*72)
print("task_version_id 标注分布（关键：是否统一写 TV-SYN-001）")
print("="*72)
print(Counter((tuple(r.get("identity") or []), r.get("task_version_id")) for r in rows))
