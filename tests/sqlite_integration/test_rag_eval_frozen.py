# -*- coding: utf-8 -*-
"""冻结协议 / 指标口径 / 逐样本 delta 结构的单元测试（Teammate B）。

测什么（全部为可离线复现的纯逻辑，不依赖网络与 PG）：
1) 冻结协议：test 在开发期不可访问、一次性封印、元数据与内容一致性；
2) 数据集内容：60 条、dev/test 划分、原 phase-02 24 条逐字保留、字段完整；
3) 指标口径不变：metrics 的 Recall/Precision/MRR/无关引用/跨课程 口径断言；
4) 逐样本 delta 结构：improved/unchanged/regressed/unresolved 分类、强制同口径；
5) 门槛判定：退化必须导致 passed=False；
6) 真实库审计：expected_evidence 真实可回查（SAFE/indexed/课程一致）。

真实库路径只读（mode=ro）；库不存在时相关用例 skip 并写明原因，绝不假装通过。
"""
from __future__ import annotations

import copy
import json
import os
import shutil
import tempfile

import pytest

from src.rag.eval import frozen, metrics

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
GOLDEN = os.path.join(REPO_ROOT, "evaluations", "phase-03", "rag_quality_golden.jsonl")
LEGACY = os.path.join(REPO_ROOT, "evaluations", "phase-02", "rag_quality_golden.jsonl")
META = os.path.join(REPO_ROOT, "evaluations", "phase-03", "rag_quality_frozen.json")
REAL_DB = os.path.join(REPO_ROOT, "assets", "real", "library.db")


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------
@pytest.fixture(scope="module")
def samples():
    if not os.path.exists(GOLDEN):
        pytest.skip("phase-03 golden dataset not built: " + GOLDEN)
    return frozen.load_frozen_dataset(GOLDEN)


@pytest.fixture()
def tmp_state(tmp_path):
    """把冻结状态写到临时目录，避免污染仓库里的真实 .frozen_state.json。"""
    return {"state": {"schema_version": frozen.FROZEN_SCHEMA, "evaluations": {}},
            "dir": str(tmp_path)}


# ---------------------------------------------------------------------------
# 1) 冻结协议
# ---------------------------------------------------------------------------
def test_dev_split_never_contains_test_samples(samples):
    dev = frozen.select_split(samples, frozen.DEV)
    test = frozen.select_split(samples, frozen.TEST, purpose=frozen.FINAL_PURPOSE)
    assert dev, "dev split must not be empty"
    assert test, "test split must not be empty"
    assert not ({s["id"] for s in dev} & {s["id"] for s in test}), \
        "dev and test must be disjoint"
    assert all(s["split"] == frozen.DEV for s in dev)
    assert all(s["split"] == frozen.TEST for s in test)


def test_test_split_requires_final_evaluation_purpose(samples):
    with pytest.raises(frozen.FrozenTestSetError) as exc:
        frozen.select_split(samples, frozen.TEST)
    assert "frozen" in str(exc.value).lower()

    # 开发期最常见的误用：带着别的 purpose 去拿 test
    for bad in ("dev", "tuning", "debug", ""):
        with pytest.raises(frozen.FrozenTestSetError):
            frozen.select_split(samples, frozen.TEST, purpose=bad)


def test_split_all_also_requires_final_purpose(samples):
    with pytest.raises(frozen.FrozenTestSetError):
        frozen.select_split(samples, "all")
    allrows = frozen.select_split(samples, "all", purpose=frozen.FINAL_PURPOSE)
    assert len(allrows) == len(samples)


def test_unknown_split_rejected(samples):
    with pytest.raises(ValueError):
        frozen.select_split(samples, "holdout")


def test_every_sample_is_frozen_with_first_eval_time(samples):
    for s in samples:
        assert s.get("frozen") is True, "%s missing frozen:true" % s["id"]
        assert s.get("frozen_at"), "%s missing frozen_at" % s["id"]


def test_meta_matches_dataset_content(samples):
    assert os.path.exists(META), "frozen meta file missing: " + META
    meta = json.load(open(META, encoding="utf-8"))
    frozen.verify_frozen_meta(samples, meta, GOLDEN)   # 必须不抛
    assert meta["frozen"] is True
    assert meta["frozen_at"]
    assert meta["n_samples"] == len(samples)
    assert meta["n_dev"] == sum(1 for s in samples if s["split"] == frozen.DEV)
    assert meta["n_test"] == sum(1 for s in samples if s["split"] == frozen.TEST)
    assert meta["golden_sha256"] == frozen.dataset_sha256(GOLDEN)


def test_meta_detects_dataset_mutation(samples, tmp_path):
    """冻结后改数据集 -> 必须被 sha256 校验抓住。"""
    meta = json.load(open(META, encoding="utf-8"))
    mutated = tmp_path / "golden.jsonl"
    shutil.copyfile(GOLDEN, mutated)
    with open(mutated, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"id": "QXX"}, ensure_ascii=False) + "\n")
    with pytest.raises(frozen.FrozenTestSetError) as exc:
        frozen.verify_frozen_meta(samples, meta, str(mutated))
    assert "sha256" in str(exc.value).lower()


def test_verify_rejects_unfrozen_meta(samples):
    with pytest.raises(frozen.FrozenTestSetError):
        frozen.verify_frozen_meta(samples, {"frozen": False, "frozen_at": "x"}, GOLDEN)
    with pytest.raises(frozen.FrozenTestSetError):
        frozen.verify_frozen_meta(samples, {"frozen": True}, GOLDEN)


def test_guard_test_once_seals_after_first_run(tmp_state):
    fake = os.path.join(tmp_state["dir"], "golden.jsonl")
    open(fake, "w").close()
    state = tmp_state["state"]

    frozen.guard_test_once(fake, sha256="abc123", at="t0", mode="baseline",
                           record=True, state=state)
    state = frozen.load_frozen_state(fake)

    # 同 mode 复跑 -> 拒绝
    with pytest.raises(frozen.FrozenTestSetError) as exc:
        frozen.guard_test_once(fake, sha256="abc123", at="t1", mode="baseline",
                               record=True, state=state)
    assert "already evaluated" in str(exc.value)

    # 另一侧（candidate）允许一次
    frozen.guard_test_once(fake, sha256="abc123", at="t2", mode="improved",
                           record=True, state=state)
    # candidate 复跑 -> 拒绝
    with pytest.raises(frozen.FrozenTestSetError):
        frozen.guard_test_once(fake, sha256="abc123", at="t3", mode="improved",
                               record=True, state=state)


def test_guard_dry_run_does_not_record(tmp_state):
    fake = os.path.join(tmp_state["dir"], "golden.jsonl")
    open(fake, "w").close()
    frozen.guard_test_once(fake, sha256="s", at="t", mode="baseline",
                           record=False, state=tmp_state["state"])
    frozen.guard_test_once(fake, sha256="s", at="t", mode="baseline",
                           record=False, state=tmp_state["state"])
    assert frozen.load_frozen_state(fake)["evaluations"] == {}


def test_guard_is_per_dataset_fingerprint(tmp_state):
    fake = os.path.join(tmp_state["dir"], "golden.jsonl")
    open(fake, "w").close()
    frozen.guard_test_once(fake, sha256="sha-A", at="t", mode="baseline",
                           record=True, state=tmp_state["state"])
    # 换了数据集指纹（例如加了样本）-> 视为新一轮，不误报
    frozen.guard_test_once(fake, sha256="sha-B", at="t", mode="baseline",
                           record=True, state=tmp_state["state"])


# ---------------------------------------------------------------------------
# 2) 数据集内容
# ---------------------------------------------------------------------------
def test_dataset_size_and_split_balance(samples):
    assert 40 <= len(samples) <= 60, "expected 40-60 samples, got %d" % len(samples)
    counts = frozen.split_counts(samples)
    assert counts[frozen.DEV] > 0 and counts[frozen.TEST] > 0


def test_covers_all_five_courses(samples):
    courses = {s["course_code"] for s in samples}
    assert {"ELEC", "ROB-OP", "ROB-OFL", "PLAN-918", "RAG-V1"} <= courses, courses


def test_covers_required_categories(samples):
    cats = {s["category"] for s in samples}
    for need in ("device_model", "alarm_code", "elec_term", "rag_concept",
                 "robot_term", "colloquial", "unanswerable"):
        assert need in cats, "missing category %s (have %s)" % (need, sorted(cats))


def test_has_no_answer_and_negative_samples(samples):
    rel = [s["relevance"] for s in samples]
    assert rel.count(metrics.UNANSWERABLE) >= 3
    assert rel.count(metrics.NEGATIVE) >= 3


def test_required_fields_present(samples):
    for s in samples:
        for key in ("id", "query", "category", "course_code", "identity",
                    "expected_evidence", "relevance", "split", "provenance_note"):
            assert key in s, "%s missing %s" % (s.get("id"), key)
        assert s["identity"], "%s has empty identity" % s["id"]
        assert s["provenance_note"].strip(), "%s empty provenance" % s["id"]
        assert s["split"] in frozen.VALID_SPLITS


def test_phase02_original_24_preserved_verbatim(samples):
    """原 24 条必须逐字保留：每个原有键值完全相等（只允许多出 frozen 字段）。"""
    assert os.path.exists(LEGACY), "phase-02 baseline missing"
    legacy = []
    with open(LEGACY, encoding="utf-8") as fh:
        for line in fh:
            if line.strip():
                legacy.append(json.loads(line))
    assert len(legacy) == 24
    by_id = {s["id"]: s for s in samples}
    for orig in legacy:
        sid = orig["id"]
        assert sid in by_id, "phase-02 sample %s was dropped" % sid
        for key, value in orig.items():
            assert by_id[sid][key] == value, \
                "phase-02 sample %s field %s changed: %r != %r" % (
                    sid, key, by_id[sid][key], value)


def test_phase02_ids_unchanged(samples):
    with open(LEGACY, encoding="utf-8") as fh:
        legacy_ids = [json.loads(l)["id"] for l in fh if l.strip()]
    ids = [s["id"] for s in samples]
    assert ids[:len(legacy_ids)] == legacy_ids, "phase-02 samples must stay first & in order"


def test_no_duplicate_ids_and_chunk_id_format(samples):
    ids = [s["id"] for s in samples]
    assert len(ids) == len(set(ids))
    for s in samples:
        for cid in s["expected_evidence"]:
            assert frozen.CHUNK_ID_RE.match(cid), "%s bad chunk id %s" % (s["id"], cid)


def test_no_answer_samples_have_empty_evidence(samples):
    for s in samples:
        if s["relevance"] in metrics.NO_ANSWER_LABELS:
            assert s["expected_evidence"] == [], \
                "%s is %s but has evidence" % (s["id"], s["relevance"])
        else:
            assert s["expected_evidence"], "%s is positive but has no evidence" % s["id"]


def test_loader_rejects_missing_fields(tmp_path):
    bad = tmp_path / "bad.jsonl"
    bad.write_text(json.dumps({"id": "X", "query": "q"}, ensure_ascii=False),
                   encoding="utf-8")
    with pytest.raises(ValueError):
        frozen.load_frozen_dataset(str(bad))


def test_loader_rejects_unfrozen_rows(tmp_path):
    bad = tmp_path / "bad.jsonl"
    row = {"id": "X", "query": "q", "category": "c", "course_code": "ELEC",
           "identity": ["C1-SYN"], "expected_evidence": [], "relevance": "unanswerable",
           "split": "dev", "provenance_note": "n"}
    bad.write_text(json.dumps(row, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(ValueError) as exc:
        frozen.load_frozen_dataset(str(bad))
    assert "frozen" in str(exc.value)


def test_loader_rejects_positive_without_evidence(tmp_path):
    bad = tmp_path / "bad.jsonl"
    row = {"id": "X", "query": "q", "category": "c", "course_code": "ELEC",
           "identity": ["C1-SYN"], "expected_evidence": [], "relevance": "positive",
           "split": "dev", "provenance_note": "n", "frozen": True, "frozen_at": "t"}
    bad.write_text(json.dumps(row, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(ValueError):
        frozen.load_frozen_dataset(str(bad))


# ---------------------------------------------------------------------------
# 3) 指标口径不变（口径守卫）
# ---------------------------------------------------------------------------
def _cites(*pairs):
    return [{"chunk_id": cid, "course_code": cc} for cid, cc in pairs]


def test_metric_definitions_unchanged():
    cites = _cites(("A", "ELEC"), ("B", "ELEC"), ("X", "ROB-V1"))
    assert metrics.recall_at_k(["A", "B"], cites, 5) == 2 / 2
    assert metrics.precision_at_k(["A", "B"], cites, 5) == 2 / 5
    assert metrics.reciprocal_rank(["B"], cites, 5) == 0.5
    # 无关引用：positive 只数不在 expected 里的
    assert metrics.irrelevant_count("positive", ["A"], cites, 5) == 2
    # 无答案：返回的全部算无关
    assert metrics.irrelevant_count("unanswerable", [], cites, 5) == 3
    # 跨课程：不在 allowed 里 = 硬错误
    cc = metrics.cross_course_counts("ELEC", ["ELEC"], cites, 5)
    assert cc["cross_course_error_citations"] == 1
    assert cc["course_mismatch_citations"] == 1
    assert metrics.VALID_RELEVANCE == ("positive", "negative", "unanswerable")


def test_recall_only_defined_on_positive():
    pos = {"id": "P", "query": "q", "relevance": "positive",
           "course_code": "ELEC", "identitY": [],
           "expected_evidence": ["A"]}
    row = metrics.evaluate_sample(pos, _cites(("A", "ELEC")), 5, ["ELEC"])
    assert row["recall_at_k"] == 1.0
    neg = {"id": "N", "query": "q", "relevance": "unanswerable",
           "course_code": "ELEC", "expected_evidence": []}
    row = metrics.evaluate_sample(neg, _cites(("A", "ELEC")), 5, ["ELEC"])
    assert row["recall_at_k"] is None, "no-answer sample must not get a recall value"
    assert row["false_citation"] is True


# ---------------------------------------------------------------------------
# 4) 逐样本 delta 结构
# ---------------------------------------------------------------------------
def _sample_row(sid, relevance="positive", expected=("A",), retrieved=("A",),
                cross=0, identity=("C1-SYN",)):
    retrieved = list(retrieved)
    exp = list(expected)
    if relevance == "positive":
        hits = [x for x in retrieved if x in exp]
        rec = len(hits) / float(len(exp)) if exp else 0.0
        rr = 0.0
        for rank, x in enumerate(retrieved, 1):
            if x in exp:
                rr = 1.0 / rank
                break
        prec = len(hits) / 5.0
        abstain = None
        false_cite = None
    else:
        rec = prec = rr = None
        abstain = (len(retrieved) == 0)
        false_cite = (not abstain)
    irr = (len(retrieved) if relevance != "positive"
           else len([x for x in retrieved if x not in exp]))
    return {
        "id": sid, "query": "q-" + sid, "category": "c", "split": "dev",
        "course_code": "ELEC", "identity": list(identity), "relevance": relevance,
        "expected_evidence": exp, "retrieved_ids": retrieved,
        "n_retrieved": len(retrieved), "recall_at_k": rec,
        "precision_at_k": prec, "reciprocal_rank": rr,
        "relevant_hits": (len([x for x in retrieved if x in exp])
                          if relevance == "positive" else 0),
        "irrelevant_citations": irr,
        "irrelevant_rate": (irr / len(retrieved)) if retrieved else 0.0,
        "abstain_correct": abstain, "false_citation": false_cite,
        "cross_course_error_citations": cross,
        "course_mismatch_citations": 0, "latency_ms": 1.0,
        "is_failure": False, "failure_reasons": [],
    }


def _result(mode, rows, k=5, db="x.db"):
    agg = metrics.aggregate(rows, k)
    return {"mode": mode, "k": k, "db_path": db, "metrics": agg,
            "per_sample": rows, "failures": [], "query_fn": mode}


def test_delta_classes_cover_all_four_outcomes():
    base = [
        _sample_row("S1", retrieved=()),                       # 0 命中
        _sample_row("S2", retrieved=("A",)),                   # 已经正确
        _sample_row("S3", retrieved=("A",)),                   # 会退化
        _sample_row("N1", relevance="unanswerable", expected=(),
                    retrieved=("X", "Y")),                     # 会修好
    ]
    cand = [
        _sample_row("S1", retrieved=("A",)),                   # improved
        _sample_row("S2", retrieved=("A",)),                   # unchanged
        _sample_row("S3", retrieved=("Z",)),                   # regressed
        _sample_row("N1", relevance="unanswerable", expected=(),
                    retrieved=("X",)),                         # unresolved (仍有引用)
    ]
    diff = frozen.diff_results(_result("baseline", base),
                               _result("improved", cand))
    classes = {r["id"]: r["delta_class"] for r in diff["per_sample"]}
    assert classes == {
        "S1": frozen.IMPROVED,
        "S2": frozen.UNCHANGED,
        "S3": frozen.REGRESSED,
        "N1": frozen.UNRESOLVED,
    }, classes
    assert [r["id"] for r in diff["regressions"]] == ["S3"]
    assert [r["id"] for r in diff["improvements"]] == ["S1"]
    assert [r["id"] for r in diff["unresolved"]] == ["N1"]
    assert sum(diff["delta_counts"].values()) == 4


def test_abstain_fixed_is_improved():
    base = [_sample_row("N", relevance="unanswerable", expected=(),
                        retrieved=("X",))]
    cand = [_sample_row("N", relevance="unanswerable", expected=(),
                        retrieved=())]
    diff = frozen.diff_results(_result("baseline", base),
                               _result("improved", cand))
    assert diff["per_sample"][0]["delta_class"] == frozen.IMPROVED
    assert "abstain fixed" in diff["per_sample"][0]["attribution"]


def test_abstain_lost_is_regressed():
    base = [_sample_row("N", relevance="unanswerable", expected=(),
                        retrieved=())]
    cand = [_sample_row("N", relevance="unanswerable", expected=(),
                        retrieved=("X",))]
    diff = frozen.diff_results(_result("baseline", base),
                               _result("improved", cand))
    assert diff["per_sample"][0]["delta_class"] == frozen.REGRESSED


def test_cross_course_regression_is_regressed():
    base = [_sample_row("S", retrieved=("A",), cross=0)]
    cand = [_sample_row("S", retrieved=("A",), cross=2)]
    diff = frozen.diff_results(_result("baseline", base),
                               _result("improved", cand))
    assert diff["per_sample"][0]["delta_class"] == frozen.REGRESSED
    assert "cross-course" in diff["per_sample"][0]["attribution"]


def test_diff_requires_same_k():
    with pytest.raises(frozen.ABContractError) as exc:
        frozen.diff_results(_result("baseline", [], k=5),
                            _result("improved", [], k=3))
    assert "k mismatch" in str(exc.value)


def test_diff_requires_same_db():
    with pytest.raises(frozen.ABContractError):
        frozen.diff_results(_result("baseline", [], db="a.db"),
                            _result("improved", [], db="b.db"))


def test_diff_rejects_same_mode():
    with pytest.raises(frozen.ABContractError):
        frozen.diff_results(_result("baseline", []), _result("baseline", []))


def test_diff_rejects_sample_set_mismatch():
    with pytest.raises(frozen.ABContractError) as exc:
        frozen.diff_results(_result("baseline", [_sample_row("A")]),
                            _result("improved", [_sample_row("B")]))
    assert "sample set mismatch" in str(exc.value)


def test_per_sample_entry_structure_is_complete():
    base = [_sample_row("S", retrieved=())]
    cand = [_sample_row("S", retrieved=("A",))]
    diff = frozen.diff_results(_result("baseline", base),
                               _result("improved", cand))
    row = diff["per_sample"][0]
    for side in ("baseline", "candidate"):
        for key in ("retrieved_ids", "n_retrieved", "recall_at_k",
                    "reciprocal_rank", "precision_at_k", "irrelevant_citations",
                    "abstained", "cross_course_error_citations", "quality"):
            assert key in row[side], "%s missing %s" % (side, key)
    for key in ("id", "query", "category", "split", "course_code", "relevance",
                "expected_evidence", "delta_class", "attribution", "delta_recall"):
        assert key in row, "delta row missing " + key
    assert row["delta_recall"] == pytest.approx(1.0)


# ---------------------------------------------------------------------------
# 5) 门槛判定
# ---------------------------------------------------------------------------
def test_gate_fails_when_relevance_regresses():
    base = [_sample_row("S1", retrieved=("A",)), _sample_row("S2", retrieved=("A",))]
    cand = [_sample_row("S1", retrieved=()), _sample_row("S2", retrieved=("A",))]
    diff = frozen.diff_results(_result("baseline", base),
                               _result("improved", cand))
    verdict = frozen.gate_verdict(diff)
    assert verdict["passed"] is False
    assert any("relevance regressed" in r for r in verdict["reasons"])


def test_gate_fails_when_false_citation_rises():
    base = [_sample_row("N", relevance="unanswerable", expected=(), retrieved=())]
    cand = [_sample_row("N", relevance="unanswerable", expected=(),
                        retrieved=("X",))]
    diff = frozen.diff_results(_result("baseline", base),
                               _result("improved", cand))
    verdict = frozen.gate_verdict(diff)
    assert verdict["passed"] is False


def test_gate_passes_when_everything_improves():
    base = [_sample_row("S", retrieved=()),
            _sample_row("N", relevance="unanswerable", expected=(),
                        retrieved=("X",))]
    cand = [_sample_row("S", retrieved=("A",)),
            _sample_row("N", relevance="unanswerable", expected=(), retrieved=())]
    diff = frozen.diff_results(_result("baseline", base),
                               _result("improved", cand))
    verdict = frozen.gate_verdict(diff)
    assert verdict["passed"] is True, verdict["reasons"]


# ---------------------------------------------------------------------------
# 6) 真实库审计（只读；库缺失则 skip 并说明原因）
# ---------------------------------------------------------------------------
def test_real_library_evidence_all_verified(samples):
    if not os.path.exists(REAL_DB):
        pytest.skip("real library db absent (not in git, 156MB): " + REAL_DB)
    audit = frozen.audit_dataset(samples, REAL_DB)
    assert audit["n_samples"] == len(samples)
    assert audit["problems"] == [], audit["problems"]
    for row in audit["rows"]:
        assert row["evidence_verified"] is True, (row["id"], row["issues"])
        for ev in row["evidence"]:
            assert ev["sensitive_status"] == "SAFE", (row["id"], ev)
            assert ev["extract_status"] == "indexed", (row["id"], ev)
            assert ev["course_code"] == row["course_code"], (row["id"], ev)


def test_real_library_audit_detects_bogus_evidence():
    if not os.path.exists(REAL_DB):
        pytest.skip("real library db absent: " + REAL_DB)
    bogus = [{
        "id": "BOGUS", "query": "随便问问", "category": "x", "course_code": "ELEC",
        "identity": ["C1-SYN"], "relevance": "positive",
        "expected_evidence": ["REAL-doc_deadbeefdeadbeef-0"],
        "split": "dev", "provenance_note": "伪造证据用于验证审计能抓到",
        "frozen": True, "frozen_at": "t",
    }]
    audit = frozen.audit_dataset(bogus, REAL_DB)
    assert audit["n_problem_samples"] == 1
    assert any("missing in contexts" in i for i in audit["problems"][0]["issues"])


def test_leak_ratio_flags_copied_text():
    ev = [{"body": "KUKA 的机器人编程语言简称 KRL，是一种类似 C 语言的文本型语言"}]
    high = frozen.leak_ratio("KUKA 的机器人编程语言简称 KRL", ev)["ratio"]
    low = frozen.leak_ratio("德国那家机器人厂的编程语言三个字母缩写是啥", ev)["ratio"]
    assert high > 0.6, high
    assert low < 0.3, low
