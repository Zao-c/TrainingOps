#!/usr/bin/env python
"""rr06-a probe: reproduce baseline DeterministicRouter.classify on Lead's samples.

READ-ONLY: imports the real module, prints classifications, changes nothing.
"""
import sys
sys.path.insert(0, ".")
from src.agent.nodes import DeterministicRouter

SAMPLES = [
    ("示教器是什么", "ASK_STEP_KNOWLEDGE"),
    ("9V 电源点亮 LED 压降按多少算", "ASK_STEP_KNOWLEDGE"),
    ("二极管为啥只能一个方向通电", "ASK_STEP_KNOWLEDGE"),
    ("设备异响要上报异常", "REQUEST_DIFFICULTY"),
    ("整流滤波稳压如何理解", "ASK_STEP_KNOWLEDGE"),
    ("机器人报警 10036 怎么处理", "ASK_STEP_KNOWLEDGE"),
    ("我今天训练遇到困难帮我记录", "REQUEST_DIFFICULTY"),
    ("今天要做什么", "ASK_TODAY_TASK"),
    ("我的进度如何", "ASK_PROGRESS"),
]

r = DeterministicRouter()
bad = 0
for text, want in SAMPLES:
    got = r.classify(text).value
    ok = "OK  " if got == want else "FAIL"
    if got != want:
        bad += 1
    print(f"{ok} want={want:22s} got={got:22s} | {text}")
print(f"--- {bad} mismatched of {len(SAMPLES)}")
