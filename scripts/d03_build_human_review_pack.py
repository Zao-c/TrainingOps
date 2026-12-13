# -*- coding: utf-8 -*-
"""Lead: 生成 D-02 人工复核资料包（37 条冻结盲测使用规则 + 逐条复核字段）。

只读：从既有评测产物抽取，绝不重跑评测、绝不覆盖历史产物。
"""
import json, os, hashlib

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "reports", "phase-05", "d02-human-review-pack")
os.makedirs(OUT, exist_ok=True)

src = os.path.join(ROOT, "reports", "phase-05", "d02-b-answer-quality-grounded.json")
d = json.load(open(src, encoding="utf-8"))
rows = d["rows"]

items = []
for r in rows:
    items.append({
        "sample_id": r.get("sample_id"),
        "sub_id": r.get("sub_id"),
        "identity": r.get("identity"),
        "course_scope": "C1-SYN (ROB-OFL 离线编程)" if r.get("identity")=="C1-SYN" else "C2-SYN (ROB-OP 操作编程)",
        "question": r.get("q"),
        "agent_answer": r.get("answer"),
        "answer_body": r.get("body"),
        "citation_count": r.get("n_cit"),
        "gt_evidence": r.get("gt"),
        "answerable": r.get("answerable"),
        "cls_legacy": r.get("cls_legacy"),
        "cls_corrected": r.get("cls_corrected"),
        # ---- 真人复核字段（全部留空，必须由真人填写）----
        "human_review": {
            "reviewer_name": "",
            "reviewed_at": "",
            "verdict": "",            # correct / partial / wrong / correct_abstain / wrong_abstain
            "citation_supports_answer": "",   # yes / partial / no
            "citation_quoted_text": "",       # 引用原文（人工摘录）
            "expected_conclusion": "",        # 预期结论
            "notes": "",
        },
    })

pack = {
    "purpose": "D-02 答案质量人工复核资料包（D-03 交付物）",
    "generated_by": "lead (V2-D03-TEACHER-WORKBENCH)",
    "source": "reports/phase-05/d02-b-answer-quality-grounded.json",
    "source_sha256": hashlib.sha256(open(src,'rb').read()).hexdigest(),
    "item_count": len(items),
    "answerable": sum(1 for i in items if i["answerable"]),
    "unanswerable": sum(1 for i in items if not i["answerable"]),
    "scoring_rules": {
        "L2_GROUNDED_CORRECT": "答案正文直接回答问题，且有已授权引用支撑",
        "L1_PARTIAL": "只答对一部分，或缺关键要素；含“问题复述当答案”",
        "L0_CITATION_ONLY": "只给引用清单，不产出答案正文（生产默认 citation_only 形态）",
        "L3_GAP_ABSTAIN": "明确说明资料不足并拒答（无答案问题下这是正确行为）",
        "correct_abstain": "无答案问题 + 明确拒答 => 正确",
        "wrong_abstain": "有答案问题 + 拒绝回答 => 误拒",
    },
    "human_review_rules": [
        "复核人必须独立于生成方；reviewer 字段不得填 lead-ai-assisted",
        "每条必须记录 citation_quoted_text（引用原文摘录），不得只写“有支撑”",
        "expected_conclusion 必须在看答案之前填写（防后验合理化）",
        "同一人不得同时复核 C1 与 C2 的全部样本（防单人口径漂移）",
        "复核结论与自动分级不一致时必须写 notes 说明理由",
        "禁止修改本文件的历史字段；复核结果写在新文件 d02-human-review-filled.json",
    ],
    "frozen_blind_test_rules": {
        "status": "封存未运行",
        "count": 37,
        "rules": [
            "37 条冻结盲测在配置定稿前不得运行（只满足 1/4 启用条件）",
            "运行前必须固定生产默认配置，运行后不得因结果调整配置再跑第二次",
            "只能运行一次；运行记录必须含完整环境指纹（commit sha / 配置快照 / 模型 id）",
            "运行结果无论好坏都必须原样归档，不得选择性报告",
            "盲测题目对调参人员不可见（防泄漏到规则工程）",
        ],
    },
    "items": items,
}

out = os.path.join(OUT, "d02-human-review-pack.json")
json.dump(pack, open(out, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
print("pack items:", len(items), "->", out)
print("answerable:", pack["answerable"], "unanswerable:", pack["unanswerable"])
