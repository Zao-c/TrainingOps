"""教学图片资产模块（本地替代/100% 合成）真实断言测试。

所有数据均由 src.assets.seed 在内存中生成，绝不读取 assets/ 或真实素材目录；
测试直接执行真实代码，无任何 mock 冒充集成结果。
"""
from __future__ import annotations
import hashlib
import os
import re
import pytest
from pydantic import ValidationError
from src.contracts import ContractError, FailCode, Role, TrustedContext
from src.assets.models import AssetMeta, Annotation, AssetCatalogEntry
from src.assets.extract import (
    extract_svg_metadata,
    extract_bytes_metadata,
    generate_synthetic_svg,
)
from src.assets.annotate import auto_annotate, RULE_NAMES
from src.assets.seed import (
    seed_catalog,
    SYN_SVGS,
    AUTHORIZED_ASSET_ID,
    PENDING_ASSET_ID,
)

KNOWN_SVG = '''<svg xmlns="http://www.w3.org/2000/svg" width="320px" height="200" viewBox="0 0 320 200">
  <rect x="0" y="0" width="50" height="40" fill="red" stroke="blue"/>
  <circle cx="10" cy="10" r="5" fill="green" stroke="yellow"/>
  <line x1="0" y1="0" x2="10" y2="10" stroke="orange"/>
  <path d="M0 0 L10 10" fill="purple"/>
</svg>'''


def _meta(**kw) -> AssetMeta:
    base = dict(
        asset_id="T-001",
        filename="syn_test.svg",
        media_type="image/svg+xml",
        width=600,
        height=300,
        shape_count=9,
        palette=["red", "blue"],
        sha256="0" * 64,
        source_note="本地替代/合成",
        authorization_status="待人工确认",
        sensitive_check_status="未检查",
        tags=["synthetic"],
        course_code="SYN-COURSE-001",
    )
    base.update(kw)
    return AssetMeta(**base)


def test_extract_svg_metadata_and_sha256():
    m1 = extract_svg_metadata(KNOWN_SVG)
    m2 = extract_svg_metadata(KNOWN_SVG)
    assert set(m1) == {"width", "height", "shape_count", "palette", "sha256", "filename_hint"}
    assert m1["width"] == 320
    assert m1["height"] == 200
    assert m1["shape_count"] == 4
    assert m1["palette"] == ["blue", "green", "orange", "purple", "red", "yellow"]
    assert m1["sha256"] == hashlib.sha256(KNOWN_SVG.encode("utf-8")).hexdigest()
    assert m1 == m2
    assert m1["filename_hint"].startswith("synthetic_") and m1["filename_hint"].endswith(".svg")
    assert "\\" not in m1["filename_hint"] and "/" not in m1["filename_hint"]


def test_malformed_svg_raises_value_error():
    for bad in ["<svg><rect></svg>", "not xml <<<", "", "<svg>"]:
        with pytest.raises(ValueError, match="malformed"):
            extract_svg_metadata(bad)


def test_generate_synthetic_svg_is_deterministic_and_reextractable():
    a = generate_synthetic_svg(640, 360, 6, ["red", "blue"])
    b = generate_synthetic_svg(640, 360, 6, ["red", "blue"])
    assert a == b
    for tag in ("<rect", "<circle", "<ellipse", "<line", "<polygon", "<path"):
        assert tag in a
    m = extract_svg_metadata(a)
    assert m["width"] == 640 and m["height"] == 360
    assert m["shape_count"] == 6
    assert m["palette"] == sorted(set(["red", "blue"]))
    assert m["sha256"] == hashlib.sha256(a.encode("utf-8")).hexdigest()


def test_extract_bytes_metadata_sha256_over_bytes():
    data = KNOWN_SVG.encode("utf-8")
    m = extract_bytes_metadata(data, "syn_bytes.svg")
    assert set(m) == {"width", "height", "shape_count", "palette", "sha256", "filename_hint"}
    assert m["sha256"] == hashlib.sha256(data).hexdigest()
    tm = extract_svg_metadata(KNOWN_SVG)
    assert m["width"] == tm["width"] and m["shape_count"] == tm["shape_count"]
    assert m["filename_hint"].startswith("synthetic_")
    assert "syn_bytes.svg" not in str(m)


def test_models_extra_forbid_and_literals():
    good = dict(
        asset_id="X", filename="x.svg", width=10, height=10, shape_count=1,
        palette=["red"], sha256="a" * 64, source_note="s",
        authorization_status="待人工确认", sensitive_check_status="未检查",
        tags=[], course_code="C",
    )
    m = AssetMeta(**good)
    assert m.media_type == "image/svg+xml"
    with pytest.raises(ValidationError):
        AssetMeta(**good, unexpected="boom")
    bad = dict(good)
    bad["authorization_status"] = "SHOULD_FAIL"
    with pytest.raises(ValidationError):
        AssetMeta(**bad)
    ann = Annotation(asset_id="X", auto_tags=["needs_human_review"], confidence=0.5, rule_hits=["needs_human_review: x"])
    with pytest.raises(ValidationError):
        Annotation(asset_id="X", auto_tags=[], confidence=1.5, rule_hits=[])
    assert AssetCatalogEntry.from_parts(m, ann).asset_id == "X"


def test_auto_annotate_deterministic_and_explainable():
    meta = _meta()
    a1 = auto_annotate(meta)
    a2 = auto_annotate(meta)
    assert a1.model_dump() == a2.model_dump()
    assert a1.auto_tags == ["wide_landscape", "many_shapes", "warm_palette", "diagram_like", "needs_human_review"]
    assert "needs_human_review" in a1.auto_tags
    assert set(a1.auto_tags) <= set(RULE_NAMES)
    for t in a1.auto_tags:
        assert any(r.split(":", 1)[0] == t for r in a1.rule_hits)
    assert 0.0 <= a1.confidence <= 1.0
    assert a1.confidence == round(len(a1.auto_tags) / len(RULE_NAMES), 4)
    assert meta.authorization_status == "待人工确认"


def test_auto_annotate_portrait_monochrome_rules():
    meta = _meta(width=200, height=600, shape_count=2, palette=["black"])
    a = auto_annotate(meta)
    assert a.auto_tags == ["portrait", "monochrome", "needs_human_review"]
    assert "warm_palette" not in a.auto_tags
    assert "diagram_like" not in a.auto_tags
    for t in a.auto_tags:
        assert any(r.startswith(t + ":") for r in a.rule_hits)


def test_reuse_pending_asset_raises_fail_authz_and_no_record():
    cat = seed_catalog()
    assert cat.get(PENDING_ASSET_ID) is not None
    with pytest.raises(ContractError) as ei:
        cat.reuse(PENDING_ASSET_ID, "SYN-LESSON-PENDING")
    assert ei.value.fail_code == FailCode.FAIL_AUTHZ
    assert "compliance gate" in str(ei.value)
    assert cat.list_reuses() == []
    assert cat.audit_log() == []


def test_reuse_authorized_asset_provenance_and_idempotency():
    cat = seed_catalog()
    entry = cat.get(AUTHORIZED_ASSET_ID)
    assert entry is not None
    r1 = cat.reuse(AUTHORIZED_ASSET_ID, "SYN-LESSON-01")
    assert r1.asset_id == AUTHORIZED_ASSET_ID
    assert r1.target == "SYN-LESSON-01"
    assert r1.sha256_of_asset == entry.sha256
    assert r1.authorized_at_reuse is True
    assert re.match(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+00:00$", r1.created_at)
    r2 = cat.reuse(AUTHORIZED_ASSET_ID, "SYN-LESSON-01")
    assert r2.reuse_id == r1.reuse_id
    assert r2.model_dump() == r1.model_dump()
    assert len(cat.list_reuses()) == 1
    r3 = cat.reuse(AUTHORIZED_ASSET_ID, "SYN-LESSON-02")
    assert r3.reuse_id != r1.reuse_id
    assert len(cat.list_reuses()) == 2
    log = cat.audit_log()
    assert len(log) == 2
    assert {a["operation_id"] for a in log} == {r1.reuse_id, r3.reuse_id}
    assert all(a["action"] == "asset_reuse" for a in log)


def test_reuse_fault_injection_before_and_after_commit():
    cat = seed_catalog()
    with pytest.raises(ContractError) as e1:
        cat.reuse(AUTHORIZED_ASSET_ID, "F-BEFORE", fault="before_commit")
    assert e1.value.fail_code == FailCode.FAIL_DB
    assert cat.list_reuses() == []
    assert cat.audit_log() == []
    with pytest.raises(ContractError) as e2:
        cat.reuse(AUTHORIZED_ASSET_ID, "F-AFTER", fault="after_commit")
    assert e2.value.fail_code == FailCode.FAIL_DB
    assert len(cat.list_reuses()) == 1
    assert len(cat.audit_log()) == 1
    recovered = cat.reuse(AUTHORIZED_ASSET_ID, "F-AFTER")
    assert recovered.reuse_id == cat.list_reuses()[0].reuse_id
    assert len(cat.list_reuses()) == 1


def test_reuse_explicit_identity_authz_with_trusted_context():
    cat = seed_catalog()
    student = TrustedContext.from_session("u-stu", Role.STUDENT, "t-1", ["c-1"], "tr-1", "rq-1")
    teacher = TrustedContext.from_session("u-tea", Role.TEACHER, "t-1", ["c-1"], "tr-2", "rq-2")
    with pytest.raises(ContractError) as es:
        cat.reuse(AUTHORIZED_ASSET_ID, "CTX-STUDENT", ctx=student)
    assert es.value.fail_code == FailCode.FAIL_AUTHZ
    assert cat.list_reuses() == []
    r = cat.reuse(AUTHORIZED_ASSET_ID, "CTX-TEACHER", ctx=teacher)
    assert r.asset_id == AUTHORIZED_ASSET_ID
    assert len(cat.list_reuses()) == 1


def test_search_filtering_tag_query_and_ordering():
    cat = seed_catalog()
    all_entries = cat.search(authorized_only=False)
    assert len(all_entries) == len(SYN_SVGS) == 6
    assert [e.asset_id for e in all_entries] == sorted(e.asset_id for e in all_entries)
    auth = cat.search(authorized_only=True)
    assert len(auth) == 1
    assert auth[0].asset_id == AUTHORIZED_ASSET_ID
    assert all(e.authorization_status == "已授权" for e in auth)
    charts = cat.search(tags=["chart"], authorized_only=False)
    assert {e.asset_id for e in charts} == {"AST-002", "AST-006"}
    by_query = cat.search(query="synthetic_diagram_01", authorized_only=False)
    assert [e.asset_id for e in by_query] == ["AST-001"]
    by_auto = cat.search(query="wide_landscape", authorized_only=False)
    assert len(by_auto) >= 1
    assert all("wide_landscape" in e.auto_tags for e in by_auto)


def test_export_manifest_no_sensitive_fields_no_real_paths():
    cat = seed_catalog()
    manifest = cat.export_manifest()
    assert len(manifest) == 6
    forbidden_keys = {"authorization_status", "sensitive_check_status", "source_note"}
    forbidden_tokens = ["\\", ":\\", "待人工确认", "未检查", "assets/", "/Users/", "/home/"]
    for row in manifest:
        assert isinstance(row, dict)
        assert not (set(row) & forbidden_keys)
        for k, v in row.items():
            s = str(v)
            assert not os.path.isabs(s)
            for tok in forbidden_tokens:
                assert tok not in s, (k, s, tok)
        assert re.match(r"^synthetic_.*\.svg$", row["filename"])


def test_stats_consistent_with_seed():
    cat = seed_catalog()
    s = cat.stats()
    assert set(s) == {"待人工确认", "已授权", "已拒绝"}
    assert s["待人工确认"] == 5
    assert s["已授权"] == 1
    assert s["已拒绝"] == 0
    assert sum(s.values()) == len(SYN_SVGS) == 6
    assert cat.get(AUTHORIZED_ASSET_ID).authorization_status == "已授权"
    assert cat.get(PENDING_ASSET_ID).authorization_status == "待人工确认"
