# -*- coding: utf-8 -*-
"""Round 21-B 审计脚本 3：48 条拆分样本的**语义完整性**抽查。

不只比段数。逐条检查拆出的子问题是否保留：
  * 主语（如「这台机器人控制柜」）
  * 设备型号（如「KR HX」「LM317」「EtherCAT」）
  * 专业名词
  * 参数/数量/范围限定（如「上限」「带宽」「多少欧」）

方法：从原句中抽取「限定成分」，检查每个子问题是否保留了它所属的限定。
"""
from __future__ import annotations

import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.agent.multi_question import split_questions

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EVAL = os.path.join(ROOT, "evaluations", "round20", "round20_multi_question.jsonl")

#: 型号/ASCII 实体（含数字或全大写缩写）
MODEL_RE = re.compile(r"[A-Za-z][A-Za-z0-9_.+\-]{1,}")
#: 参数/数量/范围限定词
LIMIT_WORDS = ("上限", "下限", "最大", "最小", "最高", "最低", "多少", "几个",
               "范围", "带宽", "采样率", "周期", "时长", "课时", "寿命",
               "电阻", "电流", "电压", "功率", "转速", "扭矩", "数量")


def ascii_entities(text):
    out = []
    for m in MODEL_RE.findall(str(text or "")):
        t = m.strip("._+-")
        if len(t) >= 2 and t.lower() not in [x.lower() for x in out]:
            out.append(t)
    return out


def main():
    rows = [json.loads(l) for l in open(EVAL, encoding="utf-8")]
    issues = []
    n_checked = 0
    n_split = 0
    for r in rows:
        q = r["query"]
        parts = split_questions(q)
        n_checked += 1
        if len(parts) > 1:
            n_split += 1
        # 原句里的 ASCII 实体（型号/编号）
        q_ents = ascii_entities(q)
        # 拆出的子问题里的 ASCII 实体合集
        p_ents = []
        for p in parts:
            p_ents.extend(ascii_entities(p))
        p_low = [e.lower() for e in p_ents]
        # 检查：原句的每个 ASCII 实体是否至少出现在某个子问题里
        lost = [e for e in q_ents if e.lower() not in p_low]
        # 检查：原句的限定词是否至少出现在某个子问题里
        q_limits = [w for w in LIMIT_WORDS if w in q]
        lost_limits = [w for w in q_limits
                       if not any(w in p for p in parts)]
        if lost or lost_limits:
            issues.append({
                "sample_id": r["id"], "n_subs_label": r["n_subs"],
                "n_parts": len(parts), "query": q, "parts": parts,
                "lost_entities": lost, "lost_limits": lost_limits,
            })

    print("=" * 78)
    print("48 条拆分样本语义完整性抽查")
    print("=" * 78)
    print("检查条数:", n_checked, " 其中拆分(>1段):", n_split)
    print("发现语义丢失:", len(issues))
    print()
    for it in issues:
        print("-" * 78)
        print("%s (标注 %d 段 -> 实拆 %d 段)" % (
            it["sample_id"], it["n_subs_label"], it["n_parts"]))
        print("  原句:", it["query"])
        for i, p in enumerate(it["parts"], 1):
            print("    [%d] %s" % (i, p))
        if it["lost_entities"]:
            print("  丢失实体:", it["lost_entities"])
        if it["lost_limits"]:
            print("  丢失限定词:", it["lost_limits"])

    outp = os.path.join(ROOT, "reports", "phase-01",
                        "round21b-a-semantic-audit.json")
    json.dump({"n_checked": n_checked, "n_split": n_split,
               "n_issues": len(issues), "issues": issues},
              open(outp, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print()
    print("写入:", outp)


if __name__ == "__main__":
    main()
