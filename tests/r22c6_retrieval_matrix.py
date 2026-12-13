# -*- coding: utf-8 -*-
"""V2-R22C6-W6-1：检索行为对照矩阵（唯一定义处）。

这个模块只做一件事：**用同一套检索场景，分别对着重构前 / 重构后的
src.rag.retrieval 跑一遍，把结果逐字节记下来**。

为什么这样设计（与 R22C5 同一套方法论）
------------------------------------
* 重构前的实现只存在于 git 历史里，所以"重构前"必须是**冻结的观测数据**
  （tests/golden/r22c6_pre_refactor_retrieval.json，由
  scripts/r22c6_capture_retrieval.py 在重构前的 commit 上生成）。
* 重构后由同一个 run_matrix() 现场跑，再与冻结数据比对。
* 两边的场景表必须是**同一份代码**，否则"等价"就成了自己跟自己比。

三层覆盖
--------
1) **纯函数层**（不碰数据库，100% 确定性）：归一化 / 锚点 / 质量分 /
   FTS 表达式 / 多路计划 / 融合 / 去重 / 拒答判据。
   这些结果**逐字符**相同才算通过（含表达式字符串、token 顺序、分数）。
2) **真实库层**（assets/real/library.db，只读）：真实安全课件检索、
   授权过滤、引用信息、top_k 行为。结果按 (chunk_id, score) 逐项比对。
3) **边界层**：空查询、超长查询、纯口语、库外实体、重复文档。

归一化口径（只归一"本质不可比"的部分）
------------------------------------
* 分数浮点按 repr 原样保存（不做四舍五入）——RRF/bm25 是确定性的。
* 真实库层的 chunk_id 是稳定的（REAL-<doc_id>-<unit_index>），不归一。
* 时间/延迟**不进矩阵**（检索结果里本来就没有）。
"""
from __future__ import annotations

import os
from typing import Any, Dict, List

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REAL_DB = os.path.join(REPO_ROOT, "assets", "real", "library.db")


# ---------------------------------------------------------------------------
# 场景定义
# ---------------------------------------------------------------------------
#: 纯函数层场景：覆盖任务书要求的普通问题 / 专业术语 / 中文关键词 /
#: 多条件 / 无匹配 / 超范围。
PURE_QUERIES = [
    # 普通教学问题
    "示教器是什么？",
    "今天要做什么",
    "怎么理解二极管",
    # 专业术语
    "IRB2600 的负载是多少",
    "基尔霍夫电流定律",
    "十字滑块联轴器",
    # 中文关键词
    "限流电阻",
    "静态工作点",
    "轨迹规划",
    # 多条件检索
    "二极管 限流电阻 9V 电源",
    "报警码 10036 是什么意思",
    "LED 正向压降 多少",
    # 超范围 / 无匹配
    "量子纠缠焊接机的脉冲频率是多少",
    "液氮杜瓦瓶的真空度低于多少要返厂检漏",
    "反重力推进器的功率是多少",
    "XYZ-9999 报警 E999 怎么处理",
    # 中英混排 / 型号
    "KR 1000 titan 的负载是多少",
    "E1024 报警代码怎么处理",
    # 空与边界
    "",
    "   ",
    "的了吗呢",
    "a",
    # 长问句（口语）
    "老师我想问一下那个第三步轨迹规划的时候我总是对不准焊缝到底该怎么办才好啊",
]

#: 真实库检索场景（需要 assets/real/library.db）。
REAL_QUERIES = [
    ("示教器是什么？", 3),
    ("二极管为什么只能一个方向通电？", 3),
    ("9V 电源点亮 LED 压降按多少算？", 3),
    ("报警码 10036 是什么意思？", 3),
    ("整流转稳压电路的作用是什么？", 5),
    ("工件坐标系如何标定？", 3),
    ("RAPID 语言有什么特点？", 3),
    ("什么是六轴机器人？", 10),
    ("急停按钮按下后怎么复位？", 3),
    ("量子纠缠焊接机的脉冲频率是多少", 3),
    ("液氮杜瓦瓶的真空度低于多少要返厂检漏", 3),
]


def _ctx():
    from src.contracts import TrustedContext
    return TrustedContext.from_session("u-r22c6", "student", "TENANT-SYN",
                                       ["C1-SYN"], "TRC-R22C6", "REQ-R22C6")


def _scope(courses=("ELEC", "RAG-V1", "ROB-OP", "PLAN-918", "ROB-OFL")):
    from src.authz import MaterialScope
    return MaterialScope(course_codes=courses)


def _svc(mode="multipath", courses=("ELEC", "RAG-V1", "ROB-OP",
                                    "PLAN-918", "ROB-OFL")):
    from src.rag.library_service import RealLibraryRAGService
    return RealLibraryRAGService(_ctx(), db_path=REAL_DB,
                                 material_scope=_scope(courses), query_mode=mode)


# ---------------------------------------------------------------------------
# 1) 纯函数层
# ---------------------------------------------------------------------------
def _pure_layer(R) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for i, q in enumerate(PURE_QUERIES):
        key = "q%02d" % i
        rec: Dict[str, Any] = {
            "query": q,
            "normalize_query": R.normalize_query(q),
            "find_anchors": list(R.find_anchors(q)),
            "quality_scores": {t: R.quality_score(t)
                               for t in _bigrams_of(R, q)},
            "build_fts_query": list(R.build_fts_query(q)),
            "baseline_fts_query": list(R.baseline_fts_query(q)),
            "explain": R.explain(q),
            "multipath_plan": R.build_multipath_plan(q),
            "explain_multipath": R.explain_multipath(q),
            "should_abstain_no_probe": R.should_abstain(q, []),
            "assess_evidence_no_probe": R.assess_evidence(q, []),
            "extract_hard_entities": list(R.extract_hard_entities(q)),
            "extract_model_phrases": list(R.extract_model_phrases(q)),
            "strip_leading_filler": R.strip_leading_filler(q),
            "find_unknown_terms_none": list(R.find_unknown_terms(q)),
            "find_out_of_corpus_none": list(R.find_out_of_corpus_entities(q)),
            "find_novel_spans_none": list(R.find_novel_term_spans(q)),
        }
        # 用「内存语料探针」验证判据在固定 DF 下的行为（完全确定性）
        df = _FakeDF()
        rec["find_unknown_terms_fakedf"] = list(
            R.find_unknown_terms(q, corpus_df=df))
        rec["find_out_of_corpus_fakedf"] = list(
            R.find_out_of_corpus_entities(q, corpus_df=df))
        rec["find_novel_spans_fakedf"] = list(
            R.find_novel_term_spans(q, corpus_df=df))
        rec["assess_evidence_fakedf"] = R.assess_evidence(
            q, [], corpus_df=df, corpus_units=1000)
        out[key] = rec

    # 具体函数级对照（含已知真值的短语/边界）
    out["term_to_phrase"] = {t: R.term_to_phrase(t) for t in
                             ("二极管", "IRB2600", "TCP", "基尔霍夫电流定律")}
    out["entity_in_text"] = {
        "led_in_led灯": R.entity_in_text("led", "LED灯亮"),
        "led_in_led": R.entity_in_text("led", "the led is on"),
    }
    out["model_phrase_in_text"] = {
        "kr1000titan_hit": R.model_phrase_in_text("kr 1000 titan",
                                                  "KUKA KR 1000 titan 负载"),
        "kr1000titan_miss": R.model_phrase_in_text("kr 1000 titan",
                                                   "KR 1000 负载 1000kg"),
    }
    return out


def _bigrams_of(R, q: str) -> List[str]:
    """取查询的 bigram 列表（复用库函数，符号不同但结果同源）。"""
    from src.library.search import bigrams
    return list(bigrams(q))


class _FakeDF:
    """确定性内存语料探针：只让少数已知词"存在"，其余 DF=0。

    这不是 mock 检索结果，而是**给判据函数注入一个固定的语料统计口径**，
    让「未知术语 / 库外实体 / 新词跨度」三条判据在测试里可精确断言。
    """

    _KNOWN = frozenset((
        "二极管", "限流", "流电", "电阻", "电源", "示教", "教器", "轨迹",
        "规划", "报警", "工作", "坐标", "标定", "六轴", "机器", "器人",
        "压降", "正向", "导电", "整流转", "稳压", "电路", "急停", "按钮",
        "复位", "课程", "教学", "学习", "实训",
    ))
    _PHRASE_KNOWN = frozenset((
        "示教器", "二极管", "限流电阻", "轨迹规划", "工件坐标系",
        "报警码", "整流转稳压电路", "急停按钮",
    ))

    def __call__(self, tok: str) -> int:
        t = str(tok or "").lower()
        if t in self._PHRASE_KNOWN:
            return 7
        if t in self._KNOWN:
            return 3
        return 0


# ---------------------------------------------------------------------------
# 2) 融合 / 去重（纯内存候选，完全确定性）
# ---------------------------------------------------------------------------
def _candidate(doc_id, unit, rank, heading="", body="", course="ELEC"):
    return {"doc_id": doc_id, "unit_index": unit, "rank": rank,
            "heading": heading, "body_text": body, "course_code": course,
            "chunk_id": "REAL-%s-%d" % (doc_id, unit)}


def _fusion_layer(R) -> Dict[str, Any]:
    # 两路候选：A 宽召回、B 精确；含同页重复与同文副本、不同课程同文
    route_a = [
        _candidate("d1", 0, -9.5, "示教器", "示教器是手持操作设备", "ELEC"),
        _candidate("d1", 0, -8.0, "示教器", "示教器是手持操作设备", "ELEC"),  # 同页
        _candidate("d2", 1, -7.2, "二极管", "二极管单向导电", "ELEC"),
        _candidate("d3", 2, -6.1, "示教器", "示教器是手持操作设备", "ROB-OP"),  # 跨课程同文
        _candidate("d4", 3, -5.0, "LED", "LED 正向压降约 2V", "ELEC"),
    ]
    route_b = [
        _candidate("d2", 1, -3.0, "二极管", "二极管单向导电", "ELEC"),
        _candidate("d5", 0, -2.5, "10036", "报警码 10036 关节超限", "ELEC"),
        _candidate("d1", 0, -2.0, "示教器", "示教器是手持操作设备", "ELEC"),
    ]
    out: Dict[str, Any] = {}
    for fusion in ("rrf", "union_bm25"):
        f = R.fuse_candidates({R.ROUTE_BASELINE: route_a,
                               R.ROUTE_IMPROVED: route_b},
                              fusion=fusion,
                              exact_terms=["10036", "led"])
        out["fuse_" + fusion] = f
        d = R.dedupe_candidates(f["hits"])
        out["dedupe_" + fusion] = d
    # 去重本身也要被覆盖：融合层已按 chunk 去重，因此这里**直接喂原始候选**
    # （含同页重复 rank 与同文跨 doc 副本），专门验证 dedupe_candidates 的两级规则。
    out["dedupe_raw"] = R.dedupe_candidates(route_a + route_b)
    out["dedupe_dedicated"] = R.dedupe_candidates([
        _candidate("x1", 0, -9.0, "同页同文", "正文相同", "ELEC"),
        _candidate("x1", 0, -8.0, "同页同文", "正文相同", "ELEC"),   # 同页重复
        _candidate("x2", 5, -7.0, "同页同文", "正文相同", "ELEC"),   # 同课程同文副本
        _candidate("x3", 1, -6.0, "同页同文", "正文相同", "ROB-OP"),  # 不同课程：不合并
        _candidate("x4", 2, -5.0, "", "", "ELEC"),                   # 空内容：不合并
        _candidate("x5", 3, -4.0, "", "", "ELEC"),                   # 空内容：不合并
    ])
    out["valid_fusions"] = list(R.VALID_FUSIONS)
    out["default_fusion"] = R.DEFAULT_FUSION
    out["rrf_k"] = R.RRF_K
    out["rrf_score_1_2"] = R._rrf_score([1, 2])
    out["rrf_score_1"] = R._rrf_score([1])
    # 非法融合策略必须抛 ValueError（错误行为也要一致）
    try:
        R.fuse_candidates({}, fusion="nope")
        out["bad_fusion"] = "NO_RAISE"
    except ValueError as exc:
        out["bad_fusion"] = "ValueError:" + str(exc)
    except Exception as exc:  # noqa: BLE001
        out["bad_fusion"] = type(exc).__name__ + ":" + str(exc)
    return out


# ---------------------------------------------------------------------------
# 3) 真实库层（只读；库不存在则整层标记 skipped）
# ---------------------------------------------------------------------------
def _real_layer(R) -> Dict[str, Any]:
    out: Dict[str, Any] = {"available": os.path.exists(REAL_DB)}
    if not out["available"]:
        return out
    for mode in ("baseline", "improved", "multipath"):
        try:
            svc = _svc(mode)
        except Exception as exc:  # noqa: BLE001
            out["svc_error_" + mode] = type(exc).__name__ + ":" + str(exc)
            continue
        for i, (q, k) in enumerate(REAL_QUERIES):
            key = "%s:q%02d" % (mode, i)
            try:
                r = svc.search(q, "TV-SYN-001", k)
            except Exception as exc:  # noqa: BLE001
                out[key] = {"error": type(exc).__name__ + ":" + str(exc)}
                continue
            out[key] = {
                "query": q,
                # 服务层真实返回的判定面（字段名以实测为准，不猜）
                "resolved": r.get("resolved"),
                "reason": r.get("reason"),
                "data_source": r.get("data_source"),
                "authz_reason": r.get("authz_reason"),
                "rag_query_mode": r.get("rag_query_mode"),
                "rag_multipath": r.get("rag_multipath"),
                "rag_fusion": r.get("rag_fusion"),
                "n_candidates": r.get("n_candidates"),
                "n_citations": r.get("n_citations"),
                "candidate_k": r.get("candidate_k"),
                "answer_citation_k": r.get("answer_citation_k"),
                "candidate_ids": list(r.get("candidate_ids") or []),
                "mp_n_candidates": r.get("rag_multipath_n_candidates"),
                "mp_abstain": r.get("rag_multipath_abstain"),
                "mp_dedupe": r.get("rag_multipath_dedupe"),
                "citations": [
                    # 引用/来源信息的完整可回查面
                    {"chunk_id": c.get("chunk_id"),
                     "doc_id": c.get("doc_id"),
                     "unit_index": c.get("unit_index"),
                     "title": c.get("title"),
                     "locator": c.get("locator"),
                     "course_code": c.get("course_code"),
                     "source_type": c.get("source_type"),
                     "is_converted_copy": c.get("is_converted_copy"),
                     "score": c.get("score"),
                     "fusion_score": c.get("fusion_score"),
                     "exact_match": c.get("exact_match"),
                     "merged_from_count": c.get("merged_from_count"),
                     "equivalent_doc_ids": list(c.get("equivalent_doc_ids") or []),
                     "retrieval_routes": list(c.get("retrieval_routes") or []),
                     "sensitive_status": c.get("sensitive_status"),
                     "extract_status": c.get("extract_status"),
                     "reason": c.get("reason")}
                    for c in (r.get("citations") or [])
                ],
            }

    # 授权过滤：窄 scope 必须拿不到宽 scope 的资料
    narrow_doc = None
    try:
        wide = _svc("multipath")
        narrow = _svc("multipath", courses=("ELEC",))
        rw = wide.search("示教器是什么？", "TV-SYN-001", 10)
        rn = narrow.search("示教器是什么？", "TV-SYN-001", 10)
        wide_ids = [c.get("chunk_id") for c in (rw.get("citations") or [])]
        narrow_ids = [c.get("chunk_id") for c in (rn.get("citations") or [])]
        narrow_doc = {
            "wide_ids": wide_ids,
            "narrow_ids": narrow_ids,
            "narrow_subset_of_wide": all(x in wide_ids for x in narrow_ids),
            "narrow_status": rn.get("retrieval_status"),
            "wide_status": rw.get("retrieval_status"),
        }
    except Exception as exc:  # noqa: BLE001
        narrow_doc = {"error": type(exc).__name__ + ":" + str(exc)}
    out["scope_filter"] = narrow_doc

    # top_k 行为：加大 k 不应改变已命中项的相对顺序（前缀稳定性）
    try:
        svc = _svc("multipath")
        small = svc.search("二极管为什么只能一个方向通电？", "TV-SYN-001", 2)
        large = svc.search("二极管为什么只能一个方向通电？", "TV-SYN-001", 8)
        si = [c.get("chunk_id") for c in (small.get("citations") or [])]
        li = [c.get("chunk_id") for c in (large.get("citations") or [])]
        out["top_k"] = {
            "small": si, "large": li,
            "prefix_stable": li[:len(si)] == si,
        }
    except Exception as exc:  # noqa: BLE001
        out["top_k"] = {"error": type(exc).__name__ + ":" + str(exc)}
    return out


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------
def run_matrix(retrieval_module=None) -> Dict[str, Any]:
    """跑完整矩阵，返回 {layer: 观测}。"""
    R = retrieval_module
    if R is None:
        from src.rag import retrieval as R  # noqa: N813
    return {
        "pure": _pure_layer(R),
        "fusion": _fusion_layer(R),
        "real": _real_layer(R),
    }
