# -*- coding: utf-8 -*-
"""Round 21-G: 50+ 条**全新**自然语言表达变体（防过拟合泛化测试）。

设计原则（避免重蹈"只对既有句式调规则"的覆辙）：
  * 表达不得抄自 golden_intents / _v2 / _v3；
  * 覆盖 5 类意图，刻意使用口语、省略、倒装、代词、语气词；
  * 每类至少 10 条；
  * 含少数多意图/歧义样本，按"主意图"标注并在 note 说明。
"""
from __future__ import annotations
import json, os, sys
sys.stdout.reconfigure(encoding="utf-8")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# (id, category, text, expected_intent, note)
V = [
    # ---- 知识问答 ASK_STEP_KNOWLEDGE (11) ----
    ("V26-K-01", "知识问答", "那个，时序电路里头状态表到底怎么画来着？", "ASK_STEP_KNOWLEDGE", "口语+语气词"),
    ("V26-K-02", "知识问答", "PLC 的扫描周期一般有多久", "ASK_STEP_KNOWLEDGE", "无问号"),
    ("V26-K-03", "知识问答", "想问下三相异步电机为啥要降压启动", "ASK_STEP_KNOWLEDGE", "疑问句口语"),
    ("V26-K-04", "知识问答", "二极管反向击穿会怎样", "ASK_STEP_KNOWLEDGE", "省略主语"),
    ("V26-K-05", "知识问答", "这个卡诺图化简的步骤能再说一遍吗", "ASK_STEP_KNOWLEDGE", "指示代词"),
    ("V26-K-06", "知识问答", "机器人示教器的坐标系有哪几个", "ASK_STEP_KNOWLEDGE", "枚举问"),
    ("V26-K-07", "知识问答", "为什么工业相机要做标定啊", "ASK_STEP_KNOWLEDGE", "为什么+语气词"),
    ("V26-K-08", "知识问答", "简单说说什么是PID闭环调节", "ASK_STEP_KNOWLEDGE", "祈使式求知"),
    ("V26-K-09", "知识问答", "变频器输出频率和转速啥关系", "ASK_STEP_KNOWLEDGE", "口语啥关系"),
    ("V26-K-10", "知识问答", "光电编码器的A/B相是干什么用的", "ASK_STEP_KNOWLEDGE", "术语问"),
    ("V26-K-11", "知识问答", "那个……寄存器寻址和直接寻址区别在哪", "ASK_STEP_KNOWLEDGE", "迟疑语"),
    # ---- 今日训练任务 ASK_TODAY_TASK (10) ----
    ("V26-T-01", "今日训练任务", "今天上课要干啥", "ASK_TODAY_TASK", "极口语"),
    ("V26-T-02", "今日训练任务", "咱这次课的任务清单给我看看", "ASK_TODAY_TASK", "口语"),
    ("V26-T-03", "今日训练任务", "现在这节课的要求是什么", "ASK_TODAY_TASK", "指示"),
    ("V26-T-04", "今日训练任务", "老师布置的今天做哪几步", "ASK_TODAY_TASK", "主语老师"),
    ("V26-T-05", "今日训练任务", "本次实训项目内容是啥", "ASK_TODAY_TASK", "术语"),
    ("V26-T-06", "今日训练任务", "我该从哪一步开始做", "ASK_TODAY_TASK", "口语"),
    ("V26-T-07", "今日训练任务", "今天的练习题目发我一下", "ASK_TODAY_TASK", "祈使"),
    ("V26-T-08", "今日训练任务", "这堂课安排了几项任务", "ASK_TODAY_TASK", "数量问"),
    ("V26-T-09", "今日训练任务", "看一下今天要完成什么", "ASK_TODAY_TASK", "祈使"),
    ("V26-T-10", "今日训练任务", "当前课次任务书在哪", "ASK_TODAY_TASK", "位置问"),
    # ---- 困难记录 REQUEST_DIFFICULTY (10) ----
    ("V26-D-01", "困难记录", "我卡在接线这步了，帮我记一下", "REQUEST_DIFFICULTY", "口语"),
    ("V26-D-02", "困难记录", "记一条：参数怎么调都不对", "REQUEST_DIFFICULTY", "祈使+冒号"),
    ("V26-D-03", "困难记录", "这个报警我搞不定，登记一下困难", "REQUEST_DIFFICULTY", "口语"),
    ("V26-D-04", "困难记录", "麻烦帮我记录一个难点，伺服回零失败", "REQUEST_DIFFICULTY", "礼貌"),
    ("V26-D-05", "困难记录", "我有个问题过不去，存一下", "REQUEST_DIFFICULTY", "省略"),
    ("V26-D-06", "困难记录", "提交困难：气动夹爪不动作", "REQUEST_DIFFICULTY", "结构化"),
    ("V26-D-07", "困难记录", "能不能把我这处卡壳记下来", "REQUEST_DIFFICULTY", "口语"),
    ("V26-D-08", "困难记录", "新建一条困难记录，内容是轨迹偏移", "REQUEST_DIFFICULTY", "明确新建"),
    ("V26-D-09", "困难记录", "我这步反复失败，帮我报一下", "REQUEST_DIFFICULTY", "口语"),
    ("V26-D-10", "困难记录", "登记难点：示教点保存后丢失", "REQUEST_DIFFICULTY", "结构化"),
    # ---- 进度查询 ASK_PROGRESS (10) ----
    ("V26-P-01", "进度查询", "我做到第几步了", "ASK_PROGRESS", "口语"),
    ("V26-P-02", "进度查询", "现在进度怎么样", "ASK_PROGRESS", "简略"),
    ("V26-P-03", "进度查询", "查查我还有几项没做", "ASK_PROGRESS", "祈使"),
    ("V26-P-04", "进度查询", "今天的训练完成多少了", "ASK_PROGRESS", "口语"),
    ("V26-P-05", "进度查询", "我到哪一环节了", "ASK_PROGRESS", "口语"),
    ("V26-P-06", "进度查询", "帮我看看当前完成情况", "ASK_PROGRESS", "礼貌"),
    ("V26-P-07", "进度查询", "我的任务还剩哪些", "ASK_PROGRESS", "简略"),
    ("V26-P-08", "进度查询", "进度百分比多少", "ASK_PROGRESS", "术语"),
    ("V26-P-09", "进度查询", "这一步做完了没有", "ASK_PROGRESS", "是非问"),
    ("V26-P-10", "进度查询", "统计下我已经完成几步", "ASK_PROGRESS", "祈使"),
    # ---- 普通闲聊/无关 UNKNOWN (12) ----
    ("V26-U-01", "普通闲聊/无关", "今天食堂吃啥好呢", "UNKNOWN", "与课程无关"),
    ("V26-U-02", "普通闲聊/无关", "哈哈哈这机器也太搞笑了", "UNKNOWN", "纯情绪"),
    ("V26-U-03", "普通闲聊/无关", "你是机器人吗", "UNKNOWN", "元问题"),
    ("V26-U-04", "普通闲聊/无关", "外面下雨了没带伞", "UNKNOWN", "无关"),
    ("V26-U-05", "普通闲聊/无关", "讲个笑话呗", "UNKNOWN", "娱乐"),
    ("V26-U-06", "普通闲聊/无关", "算了没事", "UNKNOWN", "无意图"),
    ("V26-U-07", "普通闲聊/无关", "谢谢老师", "UNKNOWN", "寒暄"),
    ("V26-U-08", "普通闲聊/无关", "这个周末有什么推荐", "UNKNOWN", "无关"),
    ("V26-U-09", "普通闲聊/无关", "嗯嗯好的收到", "UNKNOWN", "应答"),
    ("V26-U-10", "普通闲聊/无关", "困死了想睡觉", "UNKNOWN", "情绪"),
    ("V26-U-11", "普通闲聊/无关", "你能帮我点外卖吗", "UNKNOWN", "越界请求"),
    ("V26-U-12", "普通闲聊/无关", "666", "UNKNOWN", "网络用语"),
    # ---- 多意图/歧义（按主意图标注）(6) ----
    ("V26-M-01", "多意图", "今天任务有几步，我做到哪了", "ASK_PROGRESS", "任务+进度，进度为查询动作"),
    ("V26-M-02", "多意图", "这个知识点没懂，帮我记一下困难", "REQUEST_DIFFICULTY", "知识+写入，写入优先"),
    ("V26-M-03", "多意图", "今天做啥？顺便说下我进度", "ASK_TODAY_TASK", "任务+进度，任务在前"),
    ("V26-M-04", "多意图", "卡住了，这步的原理是啥", "REQUEST_DIFFICULTY", "困难+知识，写入优先"),
    ("V26-M-05", "多意图", "我进度落后的原因是不是这个知识点没掌握", "ASK_PROGRESS", "进度为主"),
    ("V26-M-06", "多意图", "记一下：今天任务是啥我忘了", "REQUEST_DIFFICULTY", "写入优先"),
]


def load_existing_texts():
    base = os.path.join(ROOT, "evaluations", "phase-01")
    seen = set()
    for name in ("golden_intents.jsonl", "golden_intents_v2.jsonl", "golden_intents_v3.jsonl"):
        p = os.path.join(base, name)
        if not os.path.isfile(p):
            continue
        with open(p, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line:
                    seen.add(json.loads(line).get("text", ""))
    return seen


def main():
    existing = load_existing_texts()
    rows = []
    dup = 0
    for vid, cat, text, intent, note in V:
        if text in existing:
            dup += 1
        rows.append({"id": vid, "category": cat, "text": text,
                     "expected_intent": intent, "note": note,
                     "duplicates_existing": text in existing})

    out_path = os.path.join(ROOT, "evaluations", "phase-01", "round21g-intent-variants.jsonl")
    with open(out_path, "w", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(r, ensure_ascii=False) + "\n")

    print("变体条数:", len(rows))
    print("与既有数据集重复:", dup)
    from collections import Counter
    print("分类分布:", dict(Counter(r["category"] for r in rows)))
    print("saved:", out_path)


if __name__ == "__main__":
    main()
