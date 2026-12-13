"""Round-8 建立 / Round-10 收口（A3）：一个权威班级编号表 + 一个解析器。

第七轮的 403 看起来像权限 bug，实际是两个班级编号命名空间（C1-SYN vs
CLASS-SYN-BUS-1）。这里钉住替代规则：别名只解析「同一个班」的身份；授权仍然
只能来自 TrustedContext.class_scope_ids，别名绝不允许扩大权限。

Round-10 起：
  - CLASS_GROUPS 在第 0 位给出**唯一内部班级编号**（canonical），写库只用它；
  - 旧行的业务域编号仍然保留在组内，读侧 expand() 必须两种写法都能命中；
  - seed 模块的班级常量已从权威表派生，因此下面的别名常量直接取自 CLASS_GROUPS。
"""
import os
import sys
import warnings

warnings.filterwarnings("ignore", category=PendingDeprecationWarning)
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from src.api import classes as CLS
from src.business.seed import SYN_BUS
from src.contracts.class_ids import CANONICAL_IDS, CANONICAL_VERSION
from src.contracts.identity import TrustedContext
from src.persistence.seed import SYN

C1, C2 = CANONICAL_IDS[0], CANONICAL_IDS[1]
#: 历史别名（旧行里真实存在的业务域写法），直接从权威表取，不另写字面量。
B1, B2 = CLS.CLASS_GROUPS[0][1], CLS.CLASS_GROUPS[1][1]


def test_C1_groups_are_the_only_authority():
    assert CLS.CLASS_GROUPS == ((C1, B1), (C2, B2))
    assert CLS.describe()["version"] == CANONICAL_VERSION == "class-aliases-v2"
    # 核心域与业务域 seed 都必须从权威表派生：不允许第二份班级字面量。
    assert (SYN["class_1"], SYN["class_2"]) == (C1, C2)
    assert (SYN_BUS["class_1"], SYN_BUS["class_2"]) == (C1, C2)


def test_C2_expand_self_first_and_unknown_passthrough():
    assert CLS.expand(C1) == [C1, B1]
    assert CLS.expand(B1) == [B1, C1]
    assert CLS.expand("C-UNKNOWN") == ["C-UNKNOWN"]
    assert CLS.expand("") == []
    assert CLS.group_of("nope") == ()


def test_C2b_canonical_is_the_only_write_form():
    """写库只允许组内第 0 个；两种写法都必须收敛到同一个值。"""
    assert CLS.canonical(C1) == C1
    assert CLS.canonical(B1) == C1
    assert CLS.canonical(B2) == C2
    assert CLS.canonical("C-UNKNOWN") == "C-UNKNOWN"   # 未知编号不猜、不改写
    assert CLS.canonical("") == ""
    assert CLS.to_core(B1) == CLS.canonical(B1)


def test_C3_to_business_and_to_core_roundtrip():
    assert CLS.to_business(C1) == B1
    assert CLS.to_core(B1) == C1
    assert CLS.to_business("C-UNKNOWN") == "C-UNKNOWN"
    assert CLS.to_core("C-UNKNOWN") == "C-UNKNOWN"


def test_C4_expand_scope_does_not_widen_authorization():
    ctx = TrustedContext.from_session(SYN["student_a"], "student", SYN["tenant"],
                                      [SYN["class_1"]], "TRC-C", "REQ-C")
    widened = CLS.expand_scope(ctx.class_scope_ids)
    assert C1 in widened and B1 in widened
    # the other class must NOT appear just because aliases were expanded
    assert C2 not in widened
    assert B2 not in widened


def test_C4b_has_class_is_alias_aware_but_never_cross_class():
    """Round-10：授权判定与「库里存的是哪种写法」无关，但绝不跨班。"""
    ctx = TrustedContext.from_session(SYN["student_a"], "student", SYN["tenant"],
                                      [C1], "TRC-C", "REQ-C")
    assert ctx.has_class(C1) is True
    assert ctx.has_class(B1) is True          # 同一个班的历史写法
    assert ctx.has_class(C2) is False
    assert ctx.has_class(B2) is False
    assert ctx.has_class("C-UNKNOWN") is False
    assert ctx.has_class("") is False


def test_C5_alias_never_creates_access(tmp_path):
    """An aliased id outside the scope is still rejected by the service."""
    from src.business import make_engine, make_session_factory, init_db
    from src.business.seed import seed_business
    from src.business.service import require_class
    from src.contracts.errors import ContractError
    from src.contracts.enums import FailCode

    eng = make_engine("sqlite:///" + str(tmp_path / "bus.db").replace(chr(92), "/"))
    init_db(eng, seed_business)
    ctx = TrustedContext.from_session(SYN["student_a"], "student", SYN["tenant"],
                                      [SYN["class_1"]], "TRC-C", "REQ-C")
    # aliasing C2 -> CLASS-SYN-BUS-2 must still fail: it is not in this student's scope
    with pytest.raises(ContractError) as ei:
        require_class(ctx, CLS.to_business(C2))
    assert ei.value.fail_code == FailCode.FAIL_AUTHZ
    eng.dispose()


def test_C6_expand_scope_dedupes_and_keeps_order():
    out = CLS.expand_scope([C1, B1, C2])
    assert out == [C1, B1, C2, B2]

def test_C7_writes_store_canonical_and_reads_accept_both_spellings(tmp_path):
    """A3 验收核心：写库只有一种编号；读库两种写法都能命中；越权班仍然拒绝。

    真实 SQLite + 真实服务层（不是 mock）：
      1. 用历史别名 B1 触发写入 -> 落库值必须是 canonical C1；
      2. 用 C1 / B1 两种写法读 -> 必须看到同一条记录；
      3. 用 C2 / B2 读 -> 服务层抛 FAIL_AUTHZ（别名绝不扩权）。
    """
    from sqlalchemy import select

    from src.business import (
        init_db, make_engine, make_session_factory, seed_business,
        AnomalyService, VerificationService,
    )
    from src.business.models import AnomalyReportRow, VerificationRecordRow
    from src.contracts.errors import ContractError
    from src.contracts.enums import FailCode
    from src.persistence.seed import SYN as CORE_SYN

    eng = make_engine("sqlite:///" + str(tmp_path / "bus.db").replace(chr(92), "/"))
    sf = make_session_factory(eng)
    init_db(eng, seed_business)

    teacher = TrustedContext.from_session(CORE_SYN["teacher"], "teacher",
                                          CORE_SYN["tenant"], [C1], "TRC-T", "REQ-T")
    student = TrustedContext.from_session(CORE_SYN["student_a"], "student",
                                          CORE_SYN["tenant"], [C1], "TRC-S", "REQ-S")

    # ---- 1) 异常报告：用别名 B1 提交，落库必须是 C1
    anom = AnomalyService(sf)
    # class_id 是服务端注入参数（不在 payload 里：AnomalyInput 严格禁身份/班级字段）
    prop = anom.build_anomaly_proposal(student, {
        "reporter_run_id": CORE_SYN["run_a"], "category": "SAFETY", "severity": 3,
        "description": "三号机冒烟（合成，A3 用例）",
    }, class_id=B1)
    out = anom.commit_anomaly(student, prop, "CONFIRM")
    assert out.created is True and out.status == "student_reported"
    with sf() as s:
        row = s.execute(select(AnomalyReportRow)).scalars().one()
        assert row.class_id == C1, "写库必须收敛到唯一内部编号，实得 " + row.class_id

    # 读路径：两种写法命中同一条记录（list_safety_queue 直接返回行列表）
    q_c1 = anom.list_safety_queue(teacher, [C1])
    q_b1 = anom.list_safety_queue(teacher, [B1])
    assert len(q_c1) == 1 and len(q_b1) == 1
    assert q_c1[0]["record_id"] == q_b1[0]["record_id"]
    assert q_c1[0]["class_id"] == C1  # 库里只有一种写法

    # ---- 2) 教师核验：同样收敛；两种写法都能读到同一条核验
    ver = VerificationService(sf)
    v = ver.verify_difficulty(teacher, {
        "operation_id": "OP-A3-VERIFY-1", "record_id": "REC-A3-1",
        "training_run_id": CORE_SYN["run_a"], "class_id": B1,
        "verdict": "teacher_verified", "comment": "合成核验",
    })
    assert v.created is True
    with sf() as s:
        vrow = s.execute(select(VerificationRecordRow)).scalars().one()
        assert vrow.class_id == C1, "核验写库也必须收敛，实得 " + vrow.class_id
    seen = {}
    for spelling in (C1, B1):
        st = ver.difficulty_status_for_teacher(teacher, spelling, "REC-A3-1")
        assert st["verified"] is True, spelling + " 应能读到同一条核验"
        assert st["claim_status"] == "student_reported"  # F09：声明状态永不翻转
        seen[spelling] = st["verification_id"]
    assert seen[C1] == seen[B1], "两种写法必须指向同一条核验记录"

    # ---- 3) 跨班写法：拒绝，而不是返回「未核验」
    for spelling in (C2, B2):
        with pytest.raises(ContractError) as ei:
            ver.difficulty_status_for_teacher(teacher, spelling, "REC-A3-1")
        assert ei.value.fail_code == FailCode.FAIL_AUTHZ
    eng.dispose()
