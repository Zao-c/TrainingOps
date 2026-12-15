# -*- coding: utf-8 -*-
"""RAG-ANSWER-TRUST-05（Round 21-E）：抽取式答案生成 + 答案组装。

三层：

  1) 纯函数层：answer.py 的判据本身（切句/枚举/数值/支持性/缺口）。
  2) 节点层：make_verify_citations 的两种模式分派，用假服务精确控制证据，
     锁住「citation_only 与改造前逐字节等价」与「grounded 有正文」。
  3) 真实库层：真实 assets/real/library.db 上的 7 类重点对照。

纪律（与既有测试一致）：不含评测题面常量、不含 doc_id/chunk_id 硬编码，
真实库里按**检索到的内容**断言，不按某条固定 id 断言。
"""
from __future__ import annotations

import os

import pytest

from src.rag import answer as A

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
REAL_DB = os.path.join(REPO_ROOT, "assets", "real", "library.db")


def _skip_if_no_db():
    if not os.path.exists(REAL_DB):
        pytest.skip("real library db not available in this checkout")


def _cite(cid, body, title="课件", locator="第1页", heading=""):
    return {"chunk_id": cid, "title": title, "locator": locator,
            "heading": heading, "reason": "FTS5 BM25", "context_text": body}


# ===================================================================== #
# 1) 开关：未知值 fail closed（E-G18 的配置面）
# ===================================================================== #
def test_default_mode_is_citation_only():
    assert A.resolve_answer_mode(env={}) == A.MODE_CITATION_ONLY
    assert A.DEFAULT_ANSWER_MODE == "citation_only"


@pytest.mark.parametrize("value", ["grounded", "citation_only", "GROUNDED",
                                   "Citation_Only"])
def test_valid_modes_accepted(value):
    assert A.resolve_answer_mode(value, env={}) in A.VALID_ANSWER_MODES


@pytest.mark.parametrize("value", ["groudned", "", " grounded", "grounded ",
                                   "llm", "1", "true"])
def test_unknown_mode_fails_closed(value):
    """未知取值必须 ContractError(FAIL_SCHEMA)，绝不静默回落默认值。"""
    from src.contracts import ContractError
    with pytest.raises(ContractError) as ei:
        A.resolve_answer_mode(value, env={})
    assert "FAIL_SCHEMA" in str(ei.value)


def test_env_var_used_when_no_explicit_value():
    assert A.resolve_answer_mode(env={"V2_RAG_ANSWER_MODE": "grounded"}) == "grounded"
    assert A.resolve_answer_mode(
        env={"V2_RAG_ANSWER_MODE": "citation_only"}) == "citation_only"


def test_unknown_env_var_also_fails_closed():
    from src.contracts import ContractError
    with pytest.raises(ContractError):
        A.resolve_answer_mode(env={"V2_RAG_ANSWER_MODE": "bogus"})


# ===================================================================== #
# 2) 切句与枚举结构还原
# ===================================================================== #
def test_split_sentences_keeps_enum_markers():
    """句级切分不得把 ①②③ 与「1、」序号切断（否则枚举结构就丢了）。"""
    sents = A.split_sentences("① 时钟方程：列出各触发器时钟信号；② 输出方程：列输出信号。")
    joined = "".join(sents)
    assert "①" in joined and "②" in joined


def test_extract_enum_items_recovers_clock_output_drive():
    """枚举结构还原：从真实课件句里抽出三个方程（不生成新词）。"""
    text = ("仔细观察给定时序电路然后再逐一写出："
            " ① 时钟方程：列出各个触发器时钟信号的逻辑表达式；"
            " ② 输出方程：列出时序电路各个输出信号的逻辑表达式；"
            " ③ 驱动方程：列出各个触发器同步输入端信号的逻辑表达式。")
    items = A.extract_enum_items(text)
    assert "时钟方程" in items
    assert "输出方程" in items
    assert "驱动方程" in items


def test_extract_enum_items_requires_two_markers():
    assert A.extract_enum_items("只有一个 ① 时钟方程") == []


# ===================================================================== #
# 3) 数值校验（E-G10）
# ===================================================================== #
def test_numeric_check_accepts_values_present_in_source():
    assert A.numeric_check("取720Ω，约5V", "图中RP调到720Ω，约5V")


def test_numeric_check_rejects_fabricated_value():
    """原文没有的数值必须判失败——这是「不得编造数值」的机器保证。"""
    assert not A.numeric_check("最大输出电流是1.5A", "LM317：UO约1.25(1+R2/R1)")


def test_numeric_check_ignores_sentences_without_numbers():
    assert A.numeric_check("这是一个纯文字结论", "正文")


def test_numeric_check_tolerates_whitespace():
    assert A.numeric_check("输出 5 V", "输出5V")


# ===================================================================== #
# 4) 支持性校验（E-G6：每条结论可回查 chunk）
# ===================================================================== #
def test_support_check_passes_when_text_from_chunk():
    ctx = {"REAL-d-1": "时序电路的分析方法：先写时钟方程，再写输出方程。"}
    assert A.support_check("先写时钟方程，再写输出方程", ["REAL-d-1"], ctx)


def test_support_check_fails_for_other_chunk():
    ctx = {"REAL-d-1": "半导体多子少子", "REAL-d-2": "完全不同的内容"}
    assert not A.support_check("时序电路的时钟方程写法", ["REAL-d-2"], ctx)


def test_support_check_fails_without_chunk_ids():
    assert not A.support_check("任意结论", [], {"REAL-d-1": "任意结论"})


# ===================================================================== #
# 5) 缺口判定（L3）：P0 缺陷的直接回归护栏
# ===================================================================== #
def test_gap_when_hard_entity_absent_from_evidence():
    """P0 回归：问 EtherCAT，证据里全是电流换算 -> 必须判缺口，不得抽句。

    这是 Lead 实测到的缺陷：旧实现把「0.35A是多少mA」当成
    EtherCAT 从站数量上限的答案并标成 L2_GROUNDED_CORRECT。
    """
    cites = [_cite("REAL-d-1", "【口算】0.35A是多少mA？350mA。20mA是多少A？0.02A。"),
             _cite("REAL-d-2", "杂质半导体中多数载流子的数量取决于掺杂浓度。")]
    res = A.generate_grounded_answer("EtherCAT 从站数量上限是多少", cites)
    assert res["level"] == A.LEVEL_GAP_ABSTAIN
    assert "EtherCAT" in res["gap"]
    assert res["answer"] == ""


def test_gap_when_attribute_dimension_has_no_matching_value():
    """问「数量」而证据里只有电流值 -> 维度不符 -> L3，不得拿电流值充数。"""
    cites = [_cite("REAL-d-1", "从站设备需要 0.35A 的供电电流。"),
             _cite("REAL-d-2", "该模块输出电流为 20mA。")]
    res = A.generate_grounded_answer("从站数量上限是多少", cites)
    assert res["level"] == A.LEVEL_GAP_ABSTAIN


def test_gap_when_attribute_word_absent_keeps_lm317_behaviour():
    """LM317：资料讲了该器件但没讲「最大输出电流」-> L3（保留正确行为）。"""
    cites = [_cite("REAL-d-1",
                   "可调稳压：改变反馈比例，改变目标输出 LM317：UO约1.25(1+R2/R1)。")]
    res = A.generate_grounded_answer("LM317 最大输出电流是多少", cites)
    assert res["level"] == A.LEVEL_GAP_ABSTAIN
    # 缺口说明必须点名缺的属性（学生要知道缺什么），不能只说「A、mA 量值」
    assert "最大输出电流" in res["gap"] or "电流" in res["gap"]


def test_no_gap_when_entity_and_value_present():
    """反例：实体与所需维度数值都在 -> 不得误判缺口（防止过度收紧）。"""
    cites = [_cite("REAL-d-1", "LM317 的最大输出电流为 1.5A，需加散热片。")]
    res = A.generate_grounded_answer("LM317 最大输出电流是多少", cites)
    assert res["level"] != A.LEVEL_GAP_ABSTAIN


# ===================================================================== #
# 6) 相关性门槛：疑问词重叠不得算相关
# ===================================================================== #
def test_irrelevant_sentence_not_extracted():
    """「是多少」这种疑问词重叠不得让完全无关的句子进答案。"""
    cites = [_cite("REAL-d-1", "0.35A是多少mA？350mA。"),
             _cite("REAL-d-2", "示教器用于手动操纵工业机器人。")]
    res = A.generate_grounded_answer("示教器的作用是什么", cites)
    texts = "".join(c["text"] for c in res.get("claims") or [])
    assert "0.35A" not in texts


def test_grounded_answer_for_matching_evidence():
    cites = [_cite("REAL-d-1", "示教器用于手动操纵工业机器人，可进行轴运动与程序编辑。")]
    res = A.generate_grounded_answer("示教器的作用是什么", cites)
    assert res["level"] == A.LEVEL_GROUNDED
    assert "示教器" in res["answer"]
    assert res["claims"]
    for c in res["claims"]:
        assert c["chunk_id"], "每条结论必须能回查到具体 chunk_id"
        assert c["numeric_ok"] is True


# ===================================================================== #
# 7) citation_only 文本与改造前逐字节等价（E-G18）
# ===================================================================== #
def test_format_citation_only_is_byte_identical_to_legacy():
    """改造前是 '依据当前课次已授权资料：' + '；'.join(summary)。"""
    evidences = [
        {"evidence_id": "REAL-d-1", "title": "课件A", "locator": "第1页",
         "reason": "r", "summary": "课件A（第1页）"},
        {"evidence_id": "REAL-d-2", "title": "课件B", "locator": "第2页",
         "reason": "r", "summary": "课件B（第2页）"},
    ]
    expected = "依据当前课次已授权资料：课件A（第1页）；课件B（第2页）"
    assert A.format_citation_only(evidences) == expected


def test_format_grounded_falls_back_to_citation_only_when_unusable():
    evidences = [{"evidence_id": "REAL-d-1", "title": "课件A",
                  "locator": "第1页", "summary": "课件A（第1页）"}]
    res = A.format_grounded("完全不同的问题", [], evidences)
    assert res["fallback"] is True
    assert res["answer"] == A.format_citation_only(evidences)


# ===================================================================== #
# 8) 异常安全：生成器绝不打断主链路
# ===================================================================== #
@pytest.mark.parametrize("citations", [
    None, [], [{}], [{"chunk_id": "", "context_text": "x"}],
    [{"chunk_id": "c", "context_text": ""}], ["not-a-dict"],
])
def test_generate_never_raises(citations):
    res = A.generate_grounded_answer("随便问问", citations)
    assert res["level"] in (A.LEVEL_CITATION_ONLY, A.LEVEL_GROUNDED,
                            A.LEVEL_GAP_ABSTAIN)


def test_generate_handles_non_string_query():
    res = A.generate_grounded_answer(None, [_cite("c1", "正文内容")])
    assert isinstance(res["level"], str)


# ===================================================================== #
# 9) 节点层：make_verify_citations 的模式分派（E-G18 端到端护栏）
# ===================================================================== #
class _FakeRAG:
    """最小假服务：精确控制检索与回查结果，不碰数据库。"""

    def __init__(self, mapping):
        self.mapping = mapping
        self.candidate_k = 3

    def search(self, query, task_version_id, top_k=3):
        entry = self.mapping.get(query)
        if entry is None:
            return {"task_version_id": task_version_id, "query": query,
                    "citations": [], "resolved": False,
                    "reason": "NO_AUTHORIZED_EVIDENCE", "data_source": "none"}
        return dict(entry)

    def verify_citations(self, ids):
        known = {e["chunk_id"] for v in self.mapping.values()
                 for e in (v.get("citations") or [])}
        per = {str(i): ("RESOLVED" if i in known else "NOT_FOUND_FABRICATED")
               for i in ids}
        all_ok = bool(ids) and all(v == "RESOLVED" for v in per.values())
        return {"all_resolved": all_ok, "per_id": per, "checked": len(ids)}


def _hit(query, cites, tv="TV-1"):
    return {"task_version_id": tv, "query": query, "citations": cites,
            "resolved": bool(cites), "reason": "OK",
            "data_source": "real_teaching_library"}


BODY = ("时序电路的基本分析方法 仔细观察、分析给定时序电路，然后再逐一写出： "
        "① 时钟方程：列出各个触发器时钟信号的逻辑表达式； "
        "② 输出方程：列出时序电路各个输出信号的逻辑表达式； "
        "③ 驱动方程：列出各个触发器同步输入端信号的逻辑表达式。")


def _single_question_state(question, cites):
    """构造单问句路径的 state（检索已完成、待核验）。"""
    from src.agent import knowledge_nodes as N
    ev = [N._evidence_from_citation(c) for c in cites]
    return {"task_version_id": "TV-1",
            "node_exec_info": {"user_message": question,
                               "rag_search_output": {
                                   "task_version_id": "TV-1",
                                   "query": question,
                                   "user_query": question,
                                   "resolved": True,
                                   "reason": "OK",
                                   "evidences": ev,
                                   "citations": cites}}}


def test_evidence_keeps_context_text_and_heading():
    """P4 修复点：evidences 必须带正文，否则答案只能拼出处清单。"""
    from src.agent import knowledge_nodes as N
    ev = N._evidence_from_citation(_cite("REAL-d-1", BODY, heading="时序电路"))
    assert ev["context_text"] == BODY
    assert ev["heading"] == "时序电路"
    assert ev["summary"] == "课件（第1页）"
    for k in ("evidence_id", "title", "locator", "reason", "summary"):
        assert k in ev


def test_citation_only_mode_matches_legacy_answer_exactly(monkeypatch):
    """E-G18：默认 citation_only 与改造前完全一致（逐字节）。"""
    from src.agent import knowledge_nodes as N
    cites = [_cite("REAL-d-1", BODY, title="课件A", locator="第1页"),
             _cite("REAL-d-2", "另一段正文", title="课件B", locator="第2页")]
    monkeypatch.setenv("V2_RAG_ANSWER_MODE", "citation_only")
    q = "时序电路分析要写出哪几种方程"
    state = _single_question_state(q, cites)
    patch = N.make_verify_citations(None, rag_service=_FakeRAG(
        {q: _hit(q, cites)}))(state)
    legacy = "依据当前课次已授权资料：课件A（第1页）；课件B（第2页）"
    # with_info 把所有产出合进 node_exec_info（AgentState 契约不变）
    assert patch["node_exec_info"]["answer"] == legacy
    assert patch["node_exec_info"]["answer_level"] == A.LEVEL_CITATION_ONLY


def test_grounded_mode_outputs_real_answer_body(monkeypatch):
    """grounded：答案必须含真实正文，而不是只有出处。"""
    from src.agent import knowledge_nodes as N
    cites = [_cite("REAL-d-1", BODY)]
    monkeypatch.setenv("V2_RAG_ANSWER_MODE", "grounded")
    q = "时序电路分析要写出哪几种方程"
    state = _single_question_state(q, cites)
    patch = N.make_verify_citations(None, rag_service=_FakeRAG(
        {q: _hit(q, cites)}))(state)
    ans = patch["node_exec_info"]["answer"]
    assert "时钟方程" in ans and "输出方程" in ans and "驱动方程" in ans
    assert patch["node_exec_info"]["answer_level"] == A.LEVEL_GROUNDED
    claims = patch["node_exec_info"]["answer_claims"]
    assert claims and all(c["chunk_id"] for c in claims)


def test_grounded_mode_degrades_to_gap_when_evidence_irrelevant(monkeypatch):
    """grounded + 无关证据 -> L3 缺口说明，绝不给出像模像样的无关答案。"""
    from src.agent import knowledge_nodes as N
    cites = [_cite("REAL-d-1", "【口算】0.35A是多少mA？350mA。"),
             _cite("REAL-d-2", "杂质半导体中多数载流子的数量取决于掺杂浓度。")]
    monkeypatch.setenv("V2_RAG_ANSWER_MODE", "grounded")
    q = "EtherCAT 从站数量上限是多少"
    state = _single_question_state(q, cites)
    patch = N.make_verify_citations(None, rag_service=_FakeRAG(
        {q: _hit(q, cites)}))(state)
    assert patch["node_exec_info"]["answer_level"] == A.LEVEL_GAP_ABSTAIN
    assert "0.35A" not in patch["node_exec_info"]["answer"]
    assert patch["node_exec_info"].get("answer_gap")


def test_unknown_mode_raises_and_does_not_silently_fallback(monkeypatch):
    """未知开关值必须暴露错误（fail closed）。"""
    from src.agent import knowledge_nodes as N
    from src.contracts import ContractError
    monkeypatch.setenv("V2_RAG_ANSWER_MODE", "groudned")
    with pytest.raises(ContractError):
        N._answer_mode()


def test_answer_mode_propagates_unexpected_resolver_failure(monkeypatch):
    from src.agent import knowledge_nodes as N

    def fail():
        raise RuntimeError("synthetic config resolver failure")

    monkeypatch.setattr(A, "resolve_answer_mode", fail)
    with pytest.raises(RuntimeError, match="synthetic config resolver failure"):
        N._answer_mode()


# ===================================================================== #
# 10) 真实库层：7 类重点对照（有库才跑）
# ===================================================================== #
def _real_service(classes):
    from src.rag.eval import runner
    from src.rag.library_service import RealLibraryRAGService
    from src.contracts import Role, TrustedContext
    from src.rag import CourseRAGService, build_syn_index

    grants = runner.read_grants(REAL_DB)
    ctx = TrustedContext.from_session("t", Role.STUDENT, "T-SYN", classes,
                                      "trace", "req")
    tv = sorted(CourseRAGService(build_syn_index(), ctx)
                .derive_allowed_task_versions())[0]
    svc = RealLibraryRAGService(ctx, db_path=REAL_DB,
                                material_scope=runner.build_scope(grants, classes),
                                query_mode="baseline",
                                candidate_k=10, answer_citation_k=5)
    return svc, tv


def test_real_enum_question_gets_three_equations():
    """重点对照 1：时序电路 -> 三个方程都在答案里。"""
    _skip_if_no_db()
    svc, tv = _real_service(["C1-SYN"])
    q = "时序电路分析要写出哪几种方程"
    cites = (svc.search(q, tv).get("citations") or [])
    if not cites:
        pytest.skip("real library returned no citation for this query")
    res = A.generate_grounded_answer(q, cites)
    assert res["level"] == A.LEVEL_GROUNDED
    for want in ("时钟方程", "输出方程", "驱动方程"):
        assert want in res["answer"], "答案缺少 %s" % want


def test_real_ethercat_question_abstains_with_gap():
    """重点对照 3：EtherCAT 从站数量上限 -> 库内无此数值，必须明说缺口。"""
    _skip_if_no_db()
    svc, tv = _real_service(["C1-SYN"])
    q = "EtherCAT 从站数量上限是多少"
    cites = (svc.search(q, tv).get("citations") or [])
    if not cites:
        pytest.skip("no citations")
    res = A.generate_grounded_answer(q, cites)
    assert res["level"] == A.LEVEL_GAP_ABSTAIN, "库外参数不得被当成可回答"
    assert res["gap"]


def test_real_lm317_question_abstains_with_gap():
    """重点对照 4：LM317 最大输出电流 -> 明确说缺口，不得编造数值。"""
    _skip_if_no_db()
    svc, tv = _real_service(["C1-SYN"])
    q = "LM317 最大输出电流是多少"
    cites = (svc.search(q, tv).get("citations") or [])
    if not cites:
        pytest.skip("no citations")
    res = A.generate_grounded_answer(q, cites)
    assert res["level"] == A.LEVEL_GAP_ABSTAIN
    assert res["gap"]


def test_real_answer_never_contains_numbers_absent_from_evidence():
    """E-G10：答案里每个数值都必须能在其来源 chunk 正文里找到。"""
    _skip_if_no_db()
    svc, tv = _real_service(["C1-SYN"])
    q = "时序电路分析要写出哪几种方程"
    cites = (svc.search(q, tv).get("citations") or [])
    if not cites:
        pytest.skip("no citations")
    ctx = {c["chunk_id"]: str(c.get("context_text") or "") for c in cites}
    res = A.generate_grounded_answer(q, cites)
    for claim in res.get("claims") or []:
        assert A.numeric_check(claim["text"], ctx[claim["chunk_id"]])
