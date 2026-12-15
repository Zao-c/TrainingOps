# -*- coding: utf-8 -*-
"""RAG-MULTI-QUESTION-20：复杂问句识别与拆分（teammate-a）。

三层测试：
  1) 纯函数层：split_questions —— 拆分规则本身，不碰数据库。
  2) 节点层：make_ask_step_knowledge / make_verify_citations 的多问句分支，
     用假 rag_service 精确控制每个子问题的检索结果，锁住「引用隔离」。
  3) 真实库层：真实 assets/real/library.db，锁住端到端行为（部分有答案不被整句拒）。

硬约束（本文件同时是回归护栏）：
  * 单问题必须拆成 1 段，行为与原路径完全一致（零回归）。
  * 子问题缺证据只影响它自己，**不得整句拒答**。
  * 每个子问题的引用只来自它自己那一次检索，**不得借用**别的子问题引用。
  * 每个子问题独立走授权过滤（各自调 search）。

纪律：不含任何评测题面/子问题答案/doc_id 常量。
"""
from __future__ import annotations

import os

import pytest

from src.agent.multi_question import (
    MAX_PARTS, MIN_PART_CHARS, is_multi_question, split_questions,
)

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
REAL_DB = os.path.join(REPO_ROOT, "assets", "real", "library.db")


def _skip_if_no_db():
    if not os.path.exists(REAL_DB):
        pytest.skip("real library db not available in this checkout")


# ===================================================================== #
# 1) 纯函数层：单问题零回归（最重要）
# ===================================================================== #
@pytest.mark.parametrize("query", [
    "示教器是什么",
    "二极管为啥只能一个方向通电",
    "9V 电源点亮 LED 压降按多少算",
    "报警码 10036 是什么意思",
    "整流滤波稳压电路的作用",
    "工件坐标系如何标定",
    "轨迹规划 碰撞检测",
    "急停按钮的作用",
    "PLC 与机器人的通讯方式",
    "机器人报警 10036 怎么处理",
])
def test_single_question_returns_exactly_one_part(query):
    """单问题必须原样返回 1 段（调用方据此走原路径，保证零回归）。"""
    parts = split_questions(query)
    assert len(parts) == 1, "单问题被拆碎了: %r -> %r" % (query, parts)
    assert parts[0] == query, "单问题内容被改动了: %r -> %r" % (query, parts[0])


@pytest.mark.parametrize("query", [
    "9V 电源点亮 LED 压降按多少算",
    "四种基本运动指令分别走什么路径、各适合什么用途？",
    "只判断一次、多分支、条件重复、次数已知、按值分多路，分别该选哪条逻辑指令？",
])
def test_complete_question_with_inner_punctuation_is_not_split(query):
    """含顿号/逗号/枚举标记的完整问题不得被拆成碎片。"""
    assert len(split_questions(query)) == 1


def test_enum_marker_question_is_not_split():
    """「分别/各自」型枚举问句是一个整体问题，拆开会丢语义。"""
    q = "四种基本运动指令分别走什么路径、各适合什么用途？"
    assert split_questions(q) == [q]
    assert is_multi_question(q) is False


# ===================================================================== #
# 2) 纯函数层：多问句拆分
# ===================================================================== #
def test_two_questions_split_into_two_parts():
    parts = split_questions("整流滤波稳压电路的作用是什么？工件坐标系如何标定？")
    assert len(parts) == 2
    assert parts[0] == "整流滤波稳压电路的作用是什么"
    assert parts[1] == "工件坐标系如何标定"


def test_three_questions_split_into_three_parts():
    parts = split_questions(
        "实验课分几组？每组负责什么？测电压和测电流时万用表应该怎么接？")
    assert len(parts) == 3
    assert all(parts)


# ===================================================================== #
# 2b) 「逗号 + 连接词」形态（真实学生自然问法的**主要**形态）
# ===================================================================== #
@pytest.mark.parametrize("query,expected", [
    ("时序电路分析要先写出哪几种方程，另外用集成计数器做任意进制计数器时有哪两种接法？", 2),
    ("电力安全工作规程里哪些工作应该填用第二种工作票，还有雷雨天巡视高压设备要穿什么？", 2),
    ("逻辑代数里的变量能取哪些值，同时二极管的单向导电性在正偏时是什么表现？", 2),
    ("时序电路分析要先写出哪几种方程，顺便问一下谐波减速器设计寿命是多少小时？", 2),
    ("A 是什么，另外 B 是什么，还有就是 C 是什么？", 3),
])
def test_comma_plus_connector_splits_without_question_marks(query, expected):
    """整句只有末尾一个问号、中间用「，+连接词」分隔时也必须能拆。

    这是中文学生真实提问形态（评测集 48/48 条都是这种）。
    只按问号切会得到 0/48 —— 本用例锁住这个回归。
    """
    parts = split_questions(query)
    assert len(parts) == expected, "未按连接词拆分: %r -> %r" % (query, parts)


def test_connector_without_preceding_punct_is_not_a_boundary():
    """连接词前面没有分句标点时，不得当作子问题边界（避免误拆单问题）。"""
    for q in ("同时具备两种功能的元器件叫什么",
              "另外两种接法有什么区别",
              "这个电路同时具备放大和开关功能吗"):
        assert len(split_questions(q)) == 1, "误拆了单问题: %r -> %r" % (
            q, split_questions(q))


def test_enum_marker_in_second_segment_does_not_block_split():
    """第二段含「分别」不应阻止拆分（它属于第二段自己的枚举）。"""
    q = ("用万用表怎么区分双向晶闸管的门极和主端子，"
         "另外双向可控硅的四种触发方式分别落在哪个象限？")
    parts = split_questions(q)
    assert len(parts) == 2, "第二段含「分别」被误并: %r" % (parts,)
    assert "分别" in parts[1]


def test_english_question_mark_also_splits():
    parts = split_questions("示教器是什么?急停按钮在哪?")
    assert len(parts) == 2


def test_short_fragment_is_merged_back():
    """被标点切出的过短片段要回并，不能成为独立检索项。"""
    q = "整流滤波稳压电路的作用是什么？呢？"
    parts = split_questions(q)
    # 「呢」只有 1 字 < MIN_PART_CHARS，应回并到上一段
    assert len(parts) == 1
    assert MIN_PART_CHARS >= 2


def test_split_respects_max_parts():
    """段数超过上限时合并尾部，避免病态输入产生过多检索。"""
    q = "？".join(["问题内容第%d个" % i for i in range(1, 12)]) + "？"
    parts = split_questions(q)
    assert len(parts) <= MAX_PARTS


def test_empty_input_returns_single_empty_part():
    assert split_questions("") == [""]
    assert split_questions("   ") == [""]


def test_split_never_returns_empty_strings():
    parts = split_questions("整流滤波稳压电路的作用是什么？？？工件坐标系如何标定？")
    assert all(p.strip() for p in parts), "拆出了空片段: %r" % (parts,)


# ===================================================================== #
# 3) 节点层：引用隔离（C 会专门攻击这一点）
# ===================================================================== #
class _FakeRAG:
    """可控的假 RAG 服务：按子问题返回预设结果，记录调用次数。"""

    def __init__(self, mapping):
        self.mapping = mapping
        self.search_calls = []
        self.verify_calls = []

    def search(self, query, task_version_id, top_k=3):
        self.search_calls.append(query)
        entry = self.mapping.get(query)
        if entry is None:
            return {"task_version_id": task_version_id, "query": query,
                    "citations": [], "resolved": False,
                    "reason": "NO_AUTHORIZED_EVIDENCE", "data_source": "none"}
        return dict(entry)

    def verify_citations(self, ids):
        self.verify_calls.append(list(ids))
        # 只认已登记的 chunk_id
        known = {e["chunk_id"] for v in self.mapping.values()
                 for e in (v.get("citations") or [])}
        per = {str(i): ("RESOLVED" if i in known else "NOT_FOUND_FABRICATED")
               for i in ids}
        all_ok = bool(ids) and all(v == "RESOLVED" for v in per.values())
        return {"all_resolved": all_ok, "per_id": per, "checked": len(ids),
                "resolved_count": sum(1 for v in per.values() if v == "RESOLVED"),
                "reason": "OK" if all_ok else "UNRESOLVED_REAL_CITATIONS"}


def _cite(cid, title="课件"):
    return {"chunk_id": cid, "doc_id": cid.split("-")[1] if "-" in cid else "doc",
            "unit_index": 1, "title": title, "locator": "第1页",
            "reason": "FTS5 BM25", "score": -1.0}


def _hit(q, cids):
    return {"task_version_id": "TV", "query": q,
            "citations": [_cite(c) for c in cids], "resolved": True,
            "reason": "OK", "data_source": "authorized_course_material"}


def _miss(q):
    return {"task_version_id": "TV", "query": q, "citations": [],
            "resolved": False, "reason": "INSUFFICIENT_EVIDENCE",
            "data_source": "none"}


def _state(msg):
    return {"intent": "ASK_STEP_KNOWLEDGE", "task_version_id": "TV",
            "evidence_refs": [], "node_exec_info": {"user_message": msg}}


def _run_nodes(rag, msg):
    """跑 ask_step_knowledge + verify_citations，返回合并后的 state。"""
    from src.agent import knowledge_nodes as N
    ask = N.make_ask_step_knowledge(runtime=None, rag_service=rag)
    ver = N.make_verify_citations(runtime=None, rag_service=rag)
    st = _state(msg)
    patch1 = ask(st)
    st = {**st, **patch1}
    st["node_exec_info"] = {**(st.get("node_exec_info") or {}),
                            **(patch1.get("node_exec_info") or {})}
    patch2 = ver(st)
    st = {**st, **patch2}
    st["node_exec_info"] = {**(st.get("node_exec_info") or {}),
                            **(patch2.get("node_exec_info") or {})}
    return st


@pytest.mark.parametrize("failure_kind", ["authorization", "unpublished", "internal"])
def test_multi_question_search_failure_stops_without_retry(failure_kind):
    from src.agent import knowledge_nodes as N
    from src.contracts import ContractError, FailCode

    first = "整流滤波稳压电路的作用是什么"
    second = "工件坐标系如何标定"
    question = first + "？" + second + "？"

    if failure_kind == "authorization":
        failure = ContractError(FailCode.FAIL_AUTHZ, "task outside class scope")
    elif failure_kind == "unpublished":
        failure = ContractError(FailCode.FAIL_NOT_FOUND, "task not published")
    else:
        failure = RuntimeError("retrieval implementation failed")

    class FailingRAG(_FakeRAG):
        def search(self, query, task_version_id, top_k=3):
            if query == second:
                self.search_calls.append(query)
                raise failure
            return super().search(query, task_version_id, top_k)

    rag = FailingRAG({first: _hit(first, ["REAL-docA-1"])})
    ask = N.make_ask_step_knowledge(runtime=None, rag_service=rag)

    with pytest.raises(type(failure)) as exc:
        ask(_state(question))

    assert exc.value is failure
    assert rag.search_calls == [first, second]
    assert rag.verify_calls == []


def test_question_split_failure_does_not_trigger_retrieval(monkeypatch):
    from src.agent import knowledge_nodes as N

    def fail(_query):
        raise RuntimeError("question splitter failed")

    monkeypatch.setattr(N, "split_questions", fail)
    rag = _FakeRAG({})
    ask = N.make_ask_step_knowledge(runtime=None, rag_service=rag)

    with pytest.raises(RuntimeError, match="question splitter failed"):
        ask(_state("整流滤波稳压电路的作用是什么？工件坐标系如何标定？"))

    assert rag.search_calls == []


def test_multi_question_each_subquery_searched_independently():
    """每个子问题必须各自调用一次 search（独立授权过滤），不得合并成一次。"""
    rag = _FakeRAG({
        "整流滤波稳压电路的作用是什么": _hit("整流滤波稳压电路的作用是什么",
                                              ["REAL-docA-1"]),
        "反重力推进器的功率是多少": _miss("反重力推进器的功率是多少"),
    })
    _run_nodes(rag, "整流滤波稳压电路的作用是什么？反重力推进器的功率是多少？")
    assert len(rag.search_calls) == 2, (
        "子问题未独立检索: %r" % (rag.search_calls,))


def test_partial_evidence_does_not_reject_whole_sentence():
    """核心场景：一个子问题有证据、一个没有 -> 整句不得被拒。"""
    rag = _FakeRAG({
        "整流滤波稳压电路的作用是什么": _hit("整流滤波稳压电路的作用是什么",
                                              ["REAL-docA-1"]),
        "反重力推进器的功率是多少": _miss("反重力推进器的功率是多少"),
    })
    st = _run_nodes(rag, "整流滤波稳压电路的作用是什么？反重力推进器的功率是多少？")
    answer = st["node_exec_info"]["answer"]
    assert "依据当前课次已授权资料" in answer, "有证据的子问题必须给出依据"
    assert "资料不足" in answer, "无证据的子问题必须明确说明资料不足"
    assert st["evidence_refs"] == ["REAL-docA-1"]


def test_no_evidence_subquestion_cannot_borrow_other_citations():
    """无证据子问题的引用必须为空，且不得出现另一个子问题的 chunk_id。"""
    rag = _FakeRAG({
        "整流滤波稳压电路的作用是什么": _hit("整流滤波稳压电路的作用是什么",
                                              ["REAL-docA-1"]),
        "反重力推进器的功率是多少": _miss("反重力推进器的功率是多少"),
    })
    st = _run_nodes(rag, "整流滤波稳压电路的作用是什么？反重力推进器的功率是多少？")
    subs = st["node_exec_info"]["sub_questions"]
    by_q = {s["sub_query"]: s for s in subs}
    assert by_q["反重力推进器的功率是多少"]["chunk_ids"] == [], (
        "无证据子问题借用了引用: %r" % (by_q["反重力推进器的功率是多少"],))
    assert "REAL-docA-1" not in by_q["反重力推进器的功率是多少"]["chunk_ids"]
    # 对外字段名必须统一为 {sub_query, answerable, reason, chunk_ids, answer}
    # 外加 retrieved_chunk_ids（区分「没检索到」与「检索到但核验失败」）。
    for s in subs:
        assert set(s) == {"sub_query", "answerable", "reason", "chunk_ids",
                          "answer", "retrieved_chunk_ids"}, (
            "子问题字段名不统一: %r" % (sorted(s),))
        # 无依据子问题：两个字段都必须为空（不得借用他人引用）
        if not s["answerable"]:
            assert s["chunk_ids"] == []
            assert s["retrieved_chunk_ids"] == []


def test_verified_and_retrieved_chunk_ids_are_distinguished():
    """两个字段语义不同：核验失败时 verified 为空但 retrieved 保留真实值。

    这条锁住「没检索到」与「检索到但核验失败」不得混为一谈。
    """
    rag = _FakeRAG({
        "整流滤波稳压电路的作用是什么": _hit("整流滤波稳压电路的作用是什么",
                                              ["REAL-docA-1"]),
        "工件坐标系如何标定": _hit("工件坐标系如何标定", ["REAL-docFAKE-9"]),
    })

    def _verify(ids):
        per = {str(i): ("RESOLVED" if i == "REAL-docA-1"
                        else "NOT_FOUND_FABRICATED") for i in ids}
        all_ok = bool(ids) and all(v == "RESOLVED" for v in per.values())
        return {"all_resolved": all_ok, "per_id": per, "checked": len(ids),
                "resolved_count": sum(1 for v in per.values() if v == "RESOLVED"),
                "reason": "OK" if all_ok else "UNRESOLVED_REAL_CITATIONS"}

    rag.verify_citations = _verify
    st = _run_nodes(rag, "整流滤波稳压电路的作用是什么？工件坐标系如何标定？")
    subs = {s["sub_query"]: s for s in st["node_exec_info"]["sub_questions"]}
    fake = subs["工件坐标系如何标定"]
    assert fake["answerable"] is False
    assert fake["reason"] == "UNRESOLVED_REAL_CITATIONS"
    assert st["node_exec_info"]["retrieval_status"] == "HIT"
    assert not st.get("error_code")
    verification = st["node_exec_info"]["sub_question_verification"]
    failed = next(item for item in verification if item["sub_query"] == "工件坐标系如何标定")
    assert failed["verified_chunk_ids"] == []
    assert fake["chunk_ids"] == [], "核验失败不得保留引用"
    assert fake["retrieved_chunk_ids"] == ["REAL-docFAKE-9"], (
        "retrieved_chunk_ids 必须保留检索到的真实值，否则无法区分"
        "「没检索到」与「检索到但核验失败」")


def test_each_subquestion_verified_separately():
    """引用核验必须逐子问题独立进行（每个子问题只核验自己的 id）。"""
    rag = _FakeRAG({
        "整流滤波稳压电路的作用是什么": _hit("整流滤波稳压电路的作用是什么",
                                              ["REAL-docA-1"]),
        "工件坐标系如何标定": _hit("工件坐标系如何标定", ["REAL-docB-2"]),
    })
    _run_nodes(rag, "整流滤波稳压电路的作用是什么？工件坐标系如何标定？")
    assert len(rag.verify_calls) == 2, (
        "核验未按子问题分开: %r" % (rag.verify_calls,))
    assert ["REAL-docA-1"] in rag.verify_calls
    assert ["REAL-docB-2"] in rag.verify_calls


def test_fabricated_citation_only_affects_its_own_subquestion():
    """某个子问题的引用回查失败，只影响它自己，不影响其他子问题。"""
    rag = _FakeRAG({
        "整流滤波稳压电路的作用是什么": _hit("整流滤波稳压电路的作用是什么",
                                              ["REAL-docA-1"]),
        "工件坐标系如何标定": _hit("工件坐标系如何标定", ["REAL-docFAKE-9"]),
    })
    # 让 FAKE 那条回查失败
    orig = rag.verify_citations

    def _verify(ids):
        per = {str(i): ("RESOLVED" if i == "REAL-docA-1"
                        else "NOT_FOUND_FABRICATED") for i in ids}
        all_ok = bool(ids) and all(v == "RESOLVED" for v in per.values())
        return {"all_resolved": all_ok, "per_id": per, "checked": len(ids),
                "resolved_count": sum(1 for v in per.values() if v == "RESOLVED"),
                "reason": "OK" if all_ok else "UNRESOLVED_REAL_CITATIONS"}

    rag.verify_citations = _verify
    st = _run_nodes(rag, "整流滤波稳压电路的作用是什么？工件坐标系如何标定？")
    assert "REAL-docA-1" in st["evidence_refs"]
    assert "REAL-docFAKE-9" not in st["evidence_refs"]


def test_all_subquestions_miss_still_answers_honestly():
    """全部子问题都无证据：仍给出逐条说明，且引用为空（不整句报错）。"""
    rag = _FakeRAG({
        "反重力推进器的功率是多少": _miss("反重力推进器的功率是多少"),
        "液氮杜瓦瓶的真空度低于多少要返厂检漏": _miss("液氮杜瓦瓶的真空度低于多少要返厂检漏"),
    })
    st = _run_nodes(rag, "反重力推进器的功率是多少？液氮杜瓦瓶的真空度低于多少要返厂检漏？")
    answer = st["node_exec_info"]["answer"]
    assert answer.count("资料不足") == 2
    assert st["evidence_refs"] == []
    assert st["node_exec_info"]["failure_kind"] == "RETRIEVAL_MISS"
    assert st["node_exec_info"]["retrieval_status"] == "MISS_NO_MATCH"


def test_single_question_takes_original_path():
    """单问题必须走原路径：只调一次 search，回答格式与原来一致。"""
    rag = _FakeRAG({"示教器是什么": _hit("示教器是什么", ["REAL-docC-3"])})
    st = _run_nodes(rag, "示教器是什么")
    assert rag.search_calls == ["示教器是什么"]
    answer = st["node_exec_info"]["answer"]
    assert answer.startswith("依据当前课次已授权资料：")
    assert "按子问题分别回答" not in answer
    assert st["node_exec_info"]["rag_search_output"].get("multi_question") is None


def test_single_question_miss_keeps_original_refusal():
    """单问题无证据时，回答必须与 Round 19 原路径一致（零回归）。"""
    rag = _FakeRAG({"示教器是什么": _miss("示教器是什么")})
    st = _run_nodes(rag, "示教器是什么")
    answer = st["node_exec_info"]["answer"]
    assert "不虚构来源" in answer


# ===================================================================== #
# 4) 真实库层：端到端
# ===================================================================== #
def _svc():
    from src.authz import MaterialScope
    from src.contracts import TrustedContext
    from src.rag.library_service import RealLibraryRAGService
    return RealLibraryRAGService(
        TrustedContext.from_session("u-mq20", "student", "TENANT-SYN",
                                    ["C1-SYN"], "TRC-MQ", "REQ-MQ"),
        db_path=REAL_DB,
        material_scope=MaterialScope(course_codes=("ELEC", "RAG-V1", "ROB-OP",
                                                   "PLAN-918", "ROB-OFL")),
        query_mode="multipath")


@pytest.mark.parametrize("whole,q1,q2", [
    ("整流滤波稳压电路的作用是什么？反重力推进器的功率是多少？",
     "整流滤波稳压电路的作用是什么", "反重力推进器的功率是多少"),
    ("工件坐标系如何标定？报警码 7A3F 对应的伺服驱动器故障怎么复位？",
     "工件坐标系如何标定", "报警码 7A3F 对应的伺服驱动器故障怎么复位"),
    ("急停按钮的作用是什么？液氮杜瓦瓶的真空度低于多少要返厂检漏？",
     "急停按钮的作用是什么", "液氮杜瓦瓶的真空度低于多少要返厂检漏"),
])
def test_real_library_partial_evidence_is_not_whole_rejected(whole, q1, q2):
    """真实库：整句曾被拒，但子问题1 有证据 —— 拆分后必须答出子问题1。"""
    _skip_if_no_db()
    svc = _svc()
    whole_res = svc.search(whole, "TV-SYN-001", 3)
    assert whole_res["citations"] == [], (
        "该用例的前提是整句被拒（Round 19 行为），实际 %r"
        % (whole_res["reason"],))

    parts = split_questions(whole)
    assert len(parts) == 2, parts
    r1 = svc.search(parts[0], "TV-SYN-001", 3)
    r2 = svc.search(parts[1], "TV-SYN-001", 3)
    assert r1["citations"], "子问题1 必须有证据: %r" % (parts[0],)
    assert r2["citations"] == [], "子问题2 应无证据: %r" % (parts[1],)
    ids1 = {c["chunk_id"] for c in r1["citations"]}
    ids2 = {c["chunk_id"] for c in r2["citations"]}
    assert not (ids1 & ids2), "两个子问题的引用不得交叉"


def test_real_library_single_question_unchanged():
    """真实库：单问题的检索结果与拆分前完全一致（零回归）。"""
    _skip_if_no_db()
    svc = _svc()
    q = "示教器是什么"
    assert split_questions(q) == [q]
    direct = svc.search(q, "TV-SYN-001", 3)
    via_part = svc.search(split_questions(q)[0], "TV-SYN-001", 3)
    assert [c["chunk_id"] for c in direct["citations"]] ==            [c["chunk_id"] for c in via_part["citations"]]


def test_real_library_taskbook_example_splits_into_three():
    """任务书示例：三个子问题各拆一段，且每段都能独立检索。"""
    _skip_if_no_db()
    q = "实验课分几组？每组负责什么？测电压和测电流时万用表应该怎么接？"
    parts = split_questions(q)
    assert len(parts) == 3, parts
    svc = _svc()
    for p in parts:
        res = svc.search(p, "TV-SYN-001", 3)
        assert isinstance(res["citations"], list)


@pytest.mark.parametrize("multi", [False, True], ids=["single", "multi"])
@pytest.mark.parametrize("raises", [False, True], ids=["unresolved", "service-error"])
def test_retrieved_but_unverified_is_not_a_retrieval_miss(multi, raises):
    first = "示教器是什么"
    second = "工件坐标系如何标定"
    msg = first + "？" + second + "？" if multi else first
    rag = _FakeRAG({
        first: _hit(first, ["REAL-docA-1"]),
        second: _hit(second, ["REAL-docB-2"]),
    })

    def verify(ids):
        rag.verify_calls.append(list(ids))
        if raises:
            raise RuntimeError("verification unavailable")
        return {"all_resolved": False, "reason": "UNRESOLVED_REAL_CITATIONS"}

    rag.verify_citations = verify
    st = _run_nodes(rag, msg)
    info = st["node_exec_info"]
    assert st["error_code"] == "FAIL_LLM_ROUTE"
    assert st["evidence_refs"] == []
    assert info["retrieval_status"] == "HIT"
    assert info["data_source"] == "none"
    assert info["failure_kind"] == "CITATION_VERIFICATION_FAILED"
    assert rag.verify_calls == (
        [["REAL-docA-1"], ["REAL-docB-2"]] if multi else [["REAL-docA-1"]])
    if multi:
        assert [item["retrieved_chunk_ids"] for item in info["sub_questions"]] == [
            ["REAL-docA-1"], ["REAL-docB-2"]]
        for item in info["sub_questions"]:
            assert item["answerable"] is False
            assert item["chunk_ids"] == []
            assert item["reason"] == (
                "CITATION_VERIFICATION_ERROR" if raises else "UNRESOLVED_REAL_CITATIONS")


def test_public_subanswers_use_verified_answer_body(monkeypatch):
    from src.agent import knowledge_nodes as N

    first = "示教器是什么"
    second = "工件坐标系如何标定"
    rag = _FakeRAG({
        first: _hit(first, ["REAL-docA-1"]),
        second: _hit(second, ["REAL-docB-2"]),
    })

    def assemble(service, query, citations, evidences):
        assert service is rag
        return {"answer": "核验后的正文：" + query, "level": "quoted"}

    monkeypatch.setattr(N, "_assemble_verified_answer", assemble)
    st = _run_nodes(rag, first + "？" + second + "？")
    info = st["node_exec_info"]
    assert st["evidence_refs"] == ["REAL-docA-1", "REAL-docB-2"]
    for item, query in zip(info["sub_questions"], [first, second]):
        assert item["answer"] == "核验后的正文：" + query
        assert item["answer"] in info["answer"]


def test_multi_question_assembles_only_verified_subquestions(monkeypatch):
    from src.agent import knowledge_nodes as N

    first = "示教器是什么"
    second = "工件坐标系如何标定"
    rag = _FakeRAG({
        first: _hit(first, ["REAL-docA-1"]),
        second: _hit(second, ["REAL-docB-2"]),
    })
    events = []

    def verify(ids):
        events.append(("verify", list(ids)))
        return {"all_resolved": ids == ["REAL-docA-1"]}

    def assemble(query, citations, evidences):
        events.append(("assemble", query))
        assert [e["evidence_id"] for e in evidences] == ["REAL-docA-1"]
        return {"answer": "核验后的正文", "level": "quoted"}

    rag.verify_citations = verify
    monkeypatch.setattr(N, "_assemble_answer", assemble)
    state = _state(first + "？" + second + "？")
    search = N.make_ask_step_knowledge(runtime=None, rag_service=rag)
    patch = search(state)

    assert rag.search_calls == [first, second]
    assert events == []
    assert "sub_questions" not in patch["node_exec_info"]
    assert "multi_question_answer" not in patch["node_exec_info"]
    assert [sub["chunk_ids"] for sub in
            patch["node_exec_info"]["rag_search_output"]["sub_questions"]] == [
        ["REAL-docA-1"], ["REAL-docB-2"]]

    verify_node = N.make_verify_citations(runtime=None, rag_service=rag)
    verified = verify_node({**state, **patch})
    assert events == [
        ("verify", ["REAL-docA-1"]),
        ("assemble", first),
        ("verify", ["REAL-docB-2"]),
    ]
    assert verified["evidence_refs"] == ["REAL-docA-1"]
    subs = verified["node_exec_info"]["sub_questions"]
    assert subs[0]["answer"] == "核验后的正文"
    assert subs[0]["chunk_ids"] == ["REAL-docA-1"]
    assert subs[1]["answerable"] is False
    assert subs[1]["chunk_ids"] == []
    assert subs[1]["retrieved_chunk_ids"] == ["REAL-docB-2"]
    assert "核验后的正文" in verified["node_exec_info"]["answer"]


@pytest.mark.parametrize("multi", [False, True], ids=["single", "multi"])
def test_verification_rejects_stale_task_version(monkeypatch, multi):
    from src.agent import knowledge_nodes as N

    first = "示教器是什么"
    second = "工件坐标系如何标定"
    rag = _FakeRAG({
        first: _hit(first, ["REAL-docA-1"]),
        second: _hit(second, ["REAL-docB-2"]),
    })
    msg = first + "？" + second + "？" if multi else first
    state = _state(msg)
    patch = N.make_ask_step_knowledge(None, rag)(state)
    state.update(patch)
    # Simulate resuming a retrieval result after the active task version changes.
    state["task_version_id"] = "TV-NEW"

    def assemble(*args):
        pytest.fail("stale task evidence must not reach answer generation")

    monkeypatch.setattr(N, "_assemble_verified_answer", assemble)
    result = N.make_verify_citations(None, rag)(state)
    assert result["error_code"] == "FAIL_LLM_ROUTE"
    assert result["evidence_refs"] == []
    assert rag.verify_calls == []
    assert result["node_exec_info"]["data_source"] == "none"
    assert result["node_exec_info"]["rag_verification"]["reason"] == "TASK_VERSION_MISMATCH"


def test_multi_question_rejects_wrong_task_version_from_search():
    from src.agent import knowledge_nodes as N
    from src.contracts import ContractError, FailCode

    first = "示教器是什么"
    second = "工件坐标系如何标定"
    wrong = _hit(second, ["REAL-docB-2"])
    wrong["task_version_id"] = "TV-OTHER"
    rag = _FakeRAG({first: _hit(first, ["REAL-docA-1"]), second: wrong})
    with pytest.raises(ContractError) as exc:
        N.make_ask_step_knowledge(None, rag)(_state(first + "？" + second + "？"))
    assert exc.value.fail_code == FailCode.FAIL_LLM_ROUTE
    assert rag.search_calls == [first, second]
    assert rag.verify_calls == []
