
# -*- coding: utf-8 -*-
"""核验 LEAD 与 B 的实验数据是否按正确身份处理 C2 样本。

方法：看 C2 样本在各自 rows 里的 identity / n_cand / n_cit 表现。
若实验用错身份（全用 C1），C2 的 ROB-OP 样本会被 C1 scope 处理，
表现为「检索到一堆 ROB-OFL 资料」而不是「权限隔离拒答」。
"""
import json
L=json.load(open("reports/phase-01/round21b-lead-ablation.json",encoding="utf-8"))
B=json.load(open("reports/phase-01/round21b-b-ablation-raw.json",encoding="utf-8"))
C2={"R20-D-019","R20-D-020","R20-D-021","R20-D-022","R20-D-023",
    "R20-D-035","R20-D-036","R20-D-037","R20-D-046","R20-D-047"}
for name,D in (("LEAD",L),("B",B)):
    print("="*72); print(name)
    v=D["variants"]["BASE"]
    rows=v["rows"] if "rows" in v else v.get("rows",[])
    print("  BASE rows:",len(rows))
    print("  row keys:",list(rows[0].keys())[:16])
    c2rows=[r for r in rows if r["sample_id"] in C2]
    print("  C2 子问题数:",len(c2rows))
    for r in c2rows[:6]:
        print("    %s/%s answerable=%-5s n_cit=%s abstain=%s code=%s" % (
            r["sample_id"],r["sub_id"],r.get("answerable"),
            r.get("n_cit"),r.get("abstain"),r.get("code")))
    # 统计 C2 有答案子问题的命中
    a=[r for r in c2rows if r.get("answerable")]
    hit=sum(1 for r in a if r.get("evidence_hit"))
    print("  C2 有答案 %d 条, evidence_hit=%d" % (len(a),hit))
    print()
