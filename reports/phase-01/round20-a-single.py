
# -*- coding: utf-8 -*-
"""单问题零回归验证：连接词切分不得误拆单问题。"""
import sys
sys.path.insert(0,'.')
from src.agent.multi_question import split_questions as s

SINGLE=[
 "示教器是什么",
 "二极管为啥只能一个方向通电",
 "9V 电源点亮 LED 压降按多少算",
 "报警码 10036 是什么意思",
 "机器人报警 10036 怎么处理",
 "整流滤波稳压电路的作用",
 "工件坐标系如何标定",
 "轨迹规划 碰撞检测",
 "急停按钮的作用",
 "PLC 与机器人的通讯方式",
 # 含连接词但是单个问题（关键回归）
 "同时具备两种功能的元器件叫什么",
 "还有哪些注意事项",
 "另外两种接法有什么区别",
 "这个电路同时具备放大和开关功能吗",
 # 含枚举的完整问题
 "四种基本运动指令分别走什么路径、各适合什么用途？",
 "VAR、PERS、CONST 三种存储类型分别有什么区别？",
]
bad=[]
for q in SINGLE:
    parts=s(q)
    if len(parts)!=1 or parts[0]!=q:
        bad.append((q,parts))
print("单问题条数:",len(SINGLE),"  被拆/被改:",len(bad))
for q,p in bad: print("  BAD:",q,"->",p)
