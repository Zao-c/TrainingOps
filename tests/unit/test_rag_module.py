"""课程 RAG / Course RAG —— 真实 pytest 单元测试（本地替代 / local substitute）。

所有断言都针对真实执行的代码：纯内存 BM25 词法索引 + 合成语料 + 注入的
TrustedContext。无 mock 冒充集成结果、无磁盘 I/O、无网络、无真实模型/向量库。

★ LOCAL SUBSTITUTE ★ SQLite/向量库/embedding/生产 E2E 均不在此验证。
"""
import pytest

from src.contracts import ContractError, FailCode, Role, TrustedContext

from src.rag import (
    CourseChunk,
    DocumentSpec,
    LexicalIndex,
    CitationVerificationInput,
    RAGSearchInput,
    SearchResult,
    CourseRAGService,
    SYN_CORPUS,
    SYN_PRIMARY_TASK_VERSION,
    SYN_PRIMARY_CLASS_ID,
    SYN_OTHER_TASK_VERSION,
    SYN_OTHER_CLASS_ID,
    PRIMARY_ALLOWED_TASK_VERSIONS,
    build_syn_index,
    build_chunks_from_documents,
    chunker_reassemble,
    make_chunk_id,
    split_document,
    strict_validate,
    tokenize,
)
from src.rag.index import _K1, _B
from src.rag.service import _NO_EVIDENCE_REASON


# --------------------------------------------------------------------------- #
# fixtures / helpers（全部为代码内合成数据）
# --------------------------------------------------------------------------- #
def _ctx(classes):
    """合成 TrustedContext：服务端注入，永不来自调用方输入。"""
    return TrustedContext.from_session(
        "u-syn-student", Role.STUDENT, "T-SYN",
        list(classes), "tr-syn-rag", "rq-syn-rag",
    )


def _svc(classes=(SYN_PRIMARY_CLASS_ID,), index=None, **kwargs):
    """组装服务；默认显式传入注册关系，使权限事实与语料内容解耦。"""
    idx = index if index is not None else build_syn_index()
    return CourseRAGService(
        idx,
        _ctx(classes),
        task_version_scope_map={
            SYN_PRIMARY_TASK_VERSION: [SYN_PRIMARY_CLASS_ID],
            SYN_OTHER_TASK_VERSION: [SYN_OTHER_CLASS_ID],
        },
        **kwargs,
    )


# =========================================================================== #
# T01: 严格 Pydantic 契约 + 本地替代声明
# =========================================================================== #
def test_T01_strict_models_and_corpus_shape():
    """extra=forbid 生效；语料含未授权/跨班/空文本片段；FailCode 来自冻结契约。"""
    with pytest.raises(Exception):
        CourseChunk(
            chunk_id="X", task_version_id="TV", class_id="C", course_code="K",
            file_version="v1", locator="loc", title="t", text="x",
            authorized=True, tags=[], unexpected_extra="boom",
        )
    assert FailCode.FAIL_AUTHZ.value == "FAIL_AUTHZ"

    unauthorized = [c for c in SYN_CORPUS if not c.authorized]
    other = [c for c in SYN_CORPUS if c.class_id == SYN_OTHER_CLASS_ID]
    empty = [c for c in SYN_CORPUS if c.text == ""]
    assert len(unauthorized) >= 2, "至少 2 个未授权草稿"
    assert len(other) >= 2, "至少 2 个跨班级诱饵"
    assert len(empty) >= 1, "至少 1 个空文本片段"
    assert len(SYN_CORPUS) >= 10
    assert SYN_PRIMARY_TASK_VERSION in PRIMARY_ALLOWED_TASK_VERSIONS

    # 严格输入校验失败规范化为 ContractError(FAIL_SCHEMA)
    with pytest.raises(ContractError) as ei:
        strict_validate(RAGSearchInput, {"query": "q", "task_version_id": "TV", "top_k": 0})
    assert ei.value.fail_code is FailCode.FAIL_SCHEMA


# =========================================================================== #
# T02: 自定义分词（中文 bigram + ASCII 词，纯 stdlib）
# =========================================================================== #
def test_T02_tokenize_bigrams_ascii_deterministic():
    assert tokenize("轨迹规划") == ["轨迹", "迹规", "规划"]
    assert tokenize("ABC abc 123") == ["abc", "abc", "123"]
    assert tokenize("中") == ["中"]
    assert tokenize("离线编程ABC") == ["离线", "线编", "编程", "abc"]
    assert tokenize("！!。，") == []
    assert tokenize("轨迹规划") == tokenize("轨迹规划")  # 确定性
    assert _K1 == 1.5 and _B == 0.75  # 固定 BM25 常量


# =========================================================================== #
# T03: 切分不丢字 + 重叠窗口 + 空文本
# =========================================================================== #
def test_T03_split_document_preserves_all_characters_and_overlap():
    text = "".join("第%d段工业机器人离线编程轨迹规划工件坐标系仿真软件安全规范。" % i
                   for i in range(12))
    chunks = split_document(text, max_chars=80, overlap=20)
    assert len(chunks) >= 2
    # 每个字符至少出现一次；按重叠区去重拼接可无损还原原文
    assert chunker_reassemble(chunks, 20) == text
    # 相邻窗口确有重叠
    for a, b in zip(chunks, chunks[1:]):
        assert a[-20:] == b[:20] or len(b) < 20
    assert split_document("") == []  # 空串不静默造空片段
    assert split_document("短文本", max_chars=180, overlap=40) == ["短文本"]
    with pytest.raises(ValueError):
        split_document("x", max_chars=10, overlap=10)  # overlap 必须 < max_chars


# =========================================================================== #
# T04: chunk_id 稳定 + build_chunks_from_documents 不丢字
# =========================================================================== #
def test_T04_make_chunk_id_stable_and_build_chunks_preserve_text():
    assert make_chunk_id("ROB-OLP-SYN", 1) == make_chunk_id("ROB-OLP-SYN", 1)
    assert make_chunk_id("ROB-OLP-SYN", 1) != make_chunk_id("ROB-OLP-SYN", 2)
    assert make_chunk_id("ROB-OLP-SYN", 7).startswith("CH-ROB-OLP-SYN-007-")

    doc = DocumentSpec(
        doc_id="D-SYN-1", course_code="ROB-OLP-SYN",
        task_version_id=SYN_PRIMARY_TASK_VERSION, class_id=SYN_PRIMARY_CLASS_ID,
        file_version="v1", locator_prefix="synthetic/lesson_x.md",
        title="合成讲义", text="工业机器人离线编程" * 30,
        authorized=True, tags=["离线编程"], max_chars=60, overlap=15,
    )
    built1 = build_chunks_from_documents([doc])
    built2 = build_chunks_from_documents([doc])
    assert [c.chunk_id for c in built1] == [c.chunk_id for c in built2]  # 稳定
    assert all(isinstance(c, CourseChunk) for c in built1)
    assert all(c.locator.startswith("synthetic/lesson_x.md#sec") for c in built1)
    assert chunker_reassemble([c.text for c in built1], 15) == doc.text
    # 每篇同 course_code 的文档用 doc_id 命名空间，避免 chunk_id 冲突
    doc2 = doc.model_copy(update={"doc_id": "D-SYN-2", "text": "另一份合成讲义"})
    assert set(c.chunk_id for c in built1).isdisjoint(
        set(c.chunk_id for c in build_chunks_from_documents([doc2])))


# =========================================================================== #
# T05: 跨班级 / 错版本片段绝不泄漏（即使关键词完全重叠）
# =========================================================================== #
def test_T05_other_class_and_wrong_version_never_leak():
    svc = _svc()
    r = svc.search("离线编程 轨迹规划 工件坐标系 仿真软件 安全规范",
                   SYN_PRIMARY_TASK_VERSION, top_k=10)
    assert r.resolved is True
    ids = [c.chunk_id for c in r.citations]
    assert all(not cid.startswith("CH-SYN-OTH-") for cid in ids)
    # 直接打索引：把另一班级+另一版本放进 allowlist 也只返回该范围、不含主班片段
    idx = build_syn_index()
    cross = idx.search(
        "离线编程 轨迹规划 工件坐标系",
        allowed_task_version_ids=[SYN_OTHER_TASK_VERSION],
        allowed_class_ids=[SYN_OTHER_CLASS_ID],
        authorized_only=True, top_k=10,
    )
    assert cross, "别班范围内应有命中"
    assert all(c.task_version_id == SYN_OTHER_TASK_VERSION for c, _, _ in cross)
    assert all(not cid.startswith("CH-SYN-") or cid.startswith("CH-SYN-OTH-")
               for c, _, _ in cross for cid in [c.chunk_id])
    # 主班请求里，把别班片段当作「最佳关键词匹配」也绝不出现
    assert all(c.class_id == SYN_PRIMARY_CLASS_ID for c, _, _ in idx.search(
        "离线编程 轨迹规划 工件坐标系 仿真软件 安全规范",
        allowed_task_version_ids=[SYN_PRIMARY_TASK_VERSION],
        allowed_class_ids=[SYN_PRIMARY_CLASS_ID], top_k=10))


# =========================================================================== #
# T06: authorized=False 绝不返回（服务层 + 索引层双保险）
# =========================================================================== #
def test_T06_unauthorized_drafts_never_returned():
    svc = _svc()
    r = svc.search("离线编程 后置 工件坐标系 三点法 草稿",
                   SYN_PRIMARY_TASK_VERSION, top_k=10)
    for c in r.citations:
        chunk = build_syn_index().get(c.chunk_id)
        assert chunk is not None and chunk.authorized is True
    idx = build_syn_index()
    hits = idx.search("后置 草稿 三点法 复核清单",
                      allowed_task_version_ids=[SYN_PRIMARY_TASK_VERSION],
                      allowed_class_ids=[SYN_PRIMARY_CLASS_ID],
                      authorized_only=True, top_k=20)
    assert all(c.authorized for c, _, _ in hits)
    assert "CH-SYN-007" not in [c.chunk_id for c, _, _ in hits]
    assert "CH-SYN-008" not in [c.chunk_id for c, _, _ in hits]
    # authorized_only=False 时仍能取到草稿，证明过滤是主动而非数据缺失
    permissive = idx.search("草稿", allowed_task_version_ids=[SYN_PRIMARY_TASK_VERSION],
                            allowed_class_ids=[SYN_PRIMARY_CLASS_ID],
                            authorized_only=False, top_k=20)
    assert any(not c.authorized for c, _, _ in permissive)


# =========================================================================== #
# T07: 引用 id 全部可回查（无虚构）；伪造/草稿/越权被识别
# =========================================================================== #
def test_T07_verify_citations_resolvable_and_detects_fabrication():
    svc = _svc()
    r = svc.search("轨迹规划 工件坐标系", SYN_PRIMARY_TASK_VERSION, top_k=3)
    ids = [c.chunk_id for c in r.citations]
    v = svc.verify_citations(ids)
    assert v["all_resolved"] is True
    assert all(s == "RESOLVED" for s in v["per_id"].values())
    # 伪造 / 未授权草稿 / 跨班级 全部被识别
    mixed = svc.verify_citations(
        ids + ["CH-SYN-FABRICATED-999", "CH-SYN-007", "CH-SYN-OTH-001"])
    assert mixed["all_resolved"] is False
    assert mixed["per_id"]["CH-SYN-FABRICATED-999"] == "NOT_FOUND_FABRICATED"
    assert mixed["per_id"]["CH-SYN-007"] == "UNAUTHORIZED_DRAFT"
    assert mixed["per_id"]["CH-SYN-OTH-001"] == "OUT_OF_SCOPE"
    # 空列表不视为「通过」
    assert svc.verify_citations([])["all_resolved"] is False


# =========================================================================== #
# T08: 空语料 / 无命中 -> NO_AUTHORIZED_EVIDENCE，不虚构来源
# =========================================================================== #
def test_T08_no_match_and_empty_corpus_no_fabricated_source():
    svc = _svc()
    r = svc.search("量子纠缠超导拓扑绝缘体不相关词ZZZQQQ", SYN_PRIMARY_TASK_VERSION)
    assert r.resolved is False
    assert r.reason == _NO_EVIDENCE_REASON
    assert r.citations == []
    ans = svc.answer_with_evidence("量子纠缠ZZZQQQ", SYN_PRIMARY_TASK_VERSION)
    assert "无已授权依据，不虚构来源" in ans
    assert "CH-" not in ans  # 不输出任何 chunk_id

    # 空语料：授权闸门仍通过（注册关系与语料解耦），结果明确为无依据
    empty_svc = CourseRAGService(
        LexicalIndex(), _ctx([SYN_PRIMARY_CLASS_ID]),
        task_version_scope_map={SYN_PRIMARY_TASK_VERSION: [SYN_PRIMARY_CLASS_ID]},
    )
    er = empty_svc.search("轨迹规划", SYN_PRIMARY_TASK_VERSION)
    assert er.resolved is False and er.reason == _NO_EVIDENCE_REASON
    assert er.citations == []
    assert "CH-" not in empty_svc.answer_with_evidence("轨迹规划", SYN_PRIMARY_TASK_VERSION)


# =========================================================================== #
# T09: top_k 上限 + 排序确定性（-score, chunk_id）
# =========================================================================== #
def test_T09_top_k_cap_and_deterministic_ranking():
    idx = build_syn_index()
    kw = dict(
        allowed_task_version_ids=[SYN_PRIMARY_TASK_VERSION],
        allowed_class_ids=[SYN_PRIMARY_CLASS_ID],
        authorized_only=True,
    )
    full = idx.search("轨迹规划 工件坐标系 仿真软件 安全规范", top_k=20, **kw)
    assert len(full) >= 3
    capped = idx.search("轨迹规划 工件坐标系 仿真软件 安全规范", top_k=2, **kw)
    assert len(capped) == 2
    assert [c.chunk_id for c, _, _ in capped] == [c.chunk_id for c, _, _ in full[:2]]
    scores = [s for _, s, _ in full]
    assert all(scores[i] >= scores[i + 1] for i in range(len(scores) - 1))
    # 两次相同调用完全一致（分数 + id + reason）
    a = idx.search("轨迹规划 工件坐标系", top_k=3, **kw)
    b = idx.search("轨迹规划 工件坐标系", top_k=3, **kw)
    assert [(c.chunk_id, s, why) for c, s, why in a] == [
        (c.chunk_id, s, why) for c, s, why in b]
    # 服务层两次调用也完全一致
    svc = _svc()
    r1 = svc.search("轨迹规划 工件坐标系", SYN_PRIMARY_TASK_VERSION, top_k=3)
    r2 = svc.search("轨迹规划 工件坐标系", SYN_PRIMARY_TASK_VERSION, top_k=3)
    assert r1.model_dump() == r2.model_dump()
    assert all("BM25本地替代" in c.reason for c in r1.citations)


# =========================================================================== #
# T10: class_scope_ids=[] -> 显式 FAIL_AUTHZ，不是静默 404
# =========================================================================== #
def test_T10_empty_class_scope_is_explicit_authz_gate():
    svc = _svc(classes=[])
    assert svc.derive_allowed_task_versions() == frozenset()
    with pytest.raises(ContractError) as ei:
        svc.search("轨迹规划", SYN_PRIMARY_TASK_VERSION)
    assert ei.value.fail_code is FailCode.FAIL_AUTHZ
    assert "class_scope_ids" in ei.value.detail
    assert ei.value.detail["derived_allowed"] == []
    # answer 路径也明确拒答且不带伪造来源
    ans = svc.answer_with_evidence("轨迹规划", SYN_PRIMARY_TASK_VERSION)
    assert "无已授权依据，不虚构来源" in ans and "FAIL_AUTHZ" in ans
    assert "CH-" not in ans


# =========================================================================== #
# T11: 错版本请求 -> FAIL_AUTHZ（非静默过滤 / 非 404）
# =========================================================================== #
def test_T11_wrong_version_request_gets_fail_authz():
    svc = _svc()
    # 派生白名单只含本班注册版本
    assert svc.derive_allowed_task_versions() == frozenset([SYN_PRIMARY_TASK_VERSION])
    with pytest.raises(ContractError) as ei:
        svc.search("轨迹规划", SYN_OTHER_TASK_VERSION)
    assert ei.value.fail_code is FailCode.FAIL_AUTHZ
    assert ei.value.detail["task_version_id"] == SYN_OTHER_TASK_VERSION
    # 正常版本调用确实能成功（授权闸门并非一律拒绝 / 非静默 404）
    ok = svc.search("轨迹规划", SYN_PRIMARY_TASK_VERSION)
    assert ok.resolved is True
    # 身份字段由服务端注入；调用方查询入参里出现会被 assert_no_identity_fields 拦截
    from src.contracts import assert_no_identity_fields
    with pytest.raises(ContractError):
        assert_no_identity_fields({"query": "轨迹规划",
                                  "task_version_id": SYN_PRIMARY_TASK_VERSION,
                                  "user_id": "attacker"})
    strict_input = CitationVerificationInput.model_validate({"citation_ids": ["CH-SYN-001"]})
    assert strict_input.citation_ids == ["CH-SYN-001"]


# =========================================================================== #
# T12: answer_with_evidence 只引用本次 resolved 的 chunk_id
# =========================================================================== #
def test_T12_answer_quotes_only_resolved_chunk_ids():
    svc = _svc()
    # answer_with_evidence 内部用默认 top_k 调用 search；此处用相同参数取期望集合
    r = svc.search("轨迹规划 工件坐标系", SYN_PRIMARY_TASK_VERSION)
    assert r.resolved is True
    expected = [c.chunk_id for c in r.citations]
    ans = svc.answer_with_evidence("轨迹规划 工件坐标系", SYN_PRIMARY_TASK_VERSION)
    for cid in expected:
        assert cid in ans
    # 答案里出现的每个 CH- 前缀 id 都必须是本次 resolved 的
    import re
    quoted = re.findall(r"CH-[A-Z0-9-]+", ans)
    assert quoted, "答案应引用 chunk_id"
    assert set(quoted) == set(expected)
    assert "不虚构来源" in ans
    assert "CH-SYN-OTH-" not in ans
    assert "CH-SYN-007" not in ans and "CH-SYN-008" not in ans


# =========================================================================== #
# T13: .get 精确回查 + 幂等 add + 冲突检测 + 身份字段防护
# =========================================================================== #
def test_T13_get_add_idempotent_and_identity_guard():
    idx = build_syn_index()
    c = idx.get("CH-SYN-001")
    assert isinstance(c, CourseChunk) and c.authorized is True
    assert idx.get("NO-SUCH-CHUNK") is None
    before = len(idx)
    assert idx.add(c).chunk_id == c.chunk_id  # 相同内容幂等
    assert len(idx) == before
    bad = c.model_copy(update={"title": "冲突标题"})
    with pytest.raises(ValueError):
        idx.add(bad)  # 同 id 不同内容 -> 拒绝
    # P01-F11：调用方输入里不允许出现身份字段
    from src.contracts import assert_no_identity_fields
    with pytest.raises(ContractError) as ei:
        assert_no_identity_fields({"query": "q", "user_id": "attacker"})
    assert ei.value.fail_code is FailCode.FAIL_SCHEMA
    with pytest.raises(ContractError):
        strict_validate(RAGSearchInput, {"query": "q", "task_version_id": "TV", "role": "admin"})


# =========================================================================== #
# T14: 服务纯函数：无索引/语料副作用；reason 含过滤范围
# =========================================================================== #
def test_T14_service_is_pure_and_reason_documents_filter():
    idx = build_syn_index()
    svc = _svc(index=idx)
    snapshot_before = [(c.chunk_id, c.text, c.authorized) for c in idx.all_chunks()]
    r = svc.search("安全规范 上电 急停", SYN_PRIMARY_TASK_VERSION, top_k=3)
    assert isinstance(r, SearchResult)
    snapshot_after = [(c.chunk_id, c.text, c.authorized) for c in idx.all_chunks()]
    assert snapshot_before == snapshot_after, "检索不得修改索引/语料（纯函数）"
    # 每条 reason 都记录了过滤后的版本/班级/授权范围，便于审计
    for cit in r.citations:
        assert SYN_PRIMARY_TASK_VERSION in cit.reason
        assert SYN_PRIMARY_CLASS_ID in cit.reason
        assert "authorized_only=True" in cit.reason
        got = idx.get(cit.chunk_id)
        assert got is not None
        assert cit.file_version == got.file_version
        assert cit.locator == got.locator
        assert cit.title == got.title
        assert cit.score > 0
