
# -*- coding: utf-8 -*-
"""多问句拆分规则原型（teammate-a / Round 20）——先验证规则再落盘。

目标：只在「确实有多个独立问题」时拆分；单问题必须原样返回 1 段。
"""
import re

# 问号（中英文）作为最强分隔信号
_Q_RE = re.compile(r"[?？]")

# 连接词：出现在分句开头时才视为新问题的引导
_CONNECTORS = ("还有", "另外", "以及", "顺便", "再问", "然后", "接着", "其次", "最后")

# 「分别/各」型枚举问句：整句是一个问题，不拆
_ENUM_RE = re.compile(r"(分别|各自|各|都)")

# 句内分号/逗号后接疑问结构的切分点
_SPLIT_PUNCT = "；;"

def _strip(s):
    return s.strip(" \t\r\n，,、。;；:：")

def split_questions(text, *, max_parts=6):
    raw = str(text or "").strip()
    if not raw:
        return [raw]
    # 1) 按问号切分（保留每个子句）
    parts = []
    buf = ""
    for ch in raw:
        buf += ch
        if ch in "?？":
            parts.append(buf)
            buf = ""
    if buf.strip():
        parts.append(buf)
    parts = [_strip(p) for p in parts if _strip(p)]
    if len(parts) <= 1:
        return [raw]
    # 2) 合并过短片段（避免把「9V 电源点亮 LED 压降按多少算」切碎）
    merged = []
    for p in parts:
        if merged and len(p) < 4:
            merged[-1] = merged[-1] + "？" + p
        else:
            merged.append(p)
    return merged[:max_parts]

CASES = [
    # 期望拆 3 段
    "实验课分几组？每组负责什么？测电压和测电流时万用表应该怎么接？",
    # 期望 1 段（单问题，不能拆）
    "9V 电源点亮 LED 压降按多少算",
    "二极管为啥只能一个方向通电",
    "示教器是什么",
    # 期望 2 段
    "工件坐标系怎么标定？TCP 又是什么？",
    # 期望 1 段（分别型枚举）
    "四种基本运动指令分别走什么路径、各适合什么用途？",
]
for q in CASES:
    parts = split_questions(q)
    print("%d 段 | %s" % (len(parts), q))
    for i,p in enumerate(parts,1):
        print("    [%d] %s" % (i,p))
