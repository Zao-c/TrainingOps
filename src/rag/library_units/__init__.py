# -*- coding: utf-8 -*-
"""V2-R22C7 / W6-2：知识库服务的职责模块。

    config.py        六个服务端开关的解析与默认值
    scope_sql.py     MaterialScope -> SQL 授权下推、空授权判定、授权观测
    publish_gate.py  两层授权闸门（班级白名单 + 发布资格）
    evidence.py      授权范围内的语料统计探针
    citation.py      引用生成与 chunk 回查

**本包不提供对外 API**：所有公开入口仍在 `src.rag.library_service`。
这样做是为了让"谁是对外契约"保持单一答案——调用方不需要判断该 import
哪个模块，历史路径永远可用。
"""
