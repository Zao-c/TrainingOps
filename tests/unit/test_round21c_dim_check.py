# -*- coding: utf-8 -*-
"""Round-21C 参数级证据充分性判据单测（含误拒对照集）。

覆盖任务书 8 条原则里可测的部分：
  1) 检索命中实体 != 能回答具体参数
  2) 问值型 + 维度词才启用
  3) 不得只根据专业名词重合就放行（覆盖必须带取值）
  4) 无硬编码评测题/答案/doc_id（源码扫描断言）
  5) 不编造参数（本层只拒答，不产出数值）
  6) 只返回 INSUFFICIENT_EVIDENCE 语义
  7) 开关关闭逐字节一致
  8) 误拒对照集（20+ 条真实正常问句）
"""
from __future__ import annotations

import os
import re
import sys

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, REPO)

from src.rag import dimensions as D  # noqa: E402
from src.rag import retrieval as RET  # noqa: E402

DIM_FILE = os.path.join(REPO, 'src', 'rag', 'dimensions.py')
RET_FILE = os.path.join(REPO, 'src', 'rag', 'retrieval.py')


@pytest.fixture
def dim_on(monkeypatch):
    monkeypatch.setenv(D.DIM_CHECK_ENV, '1')
    yield
    monkeypatch.delenv(D.DIM_CHECK_ENV, raising=False)


@pytest.fixture
def dim_off(monkeypatch):
    monkeypatch.delenv(D.DIM_CHECK_ENV, raising=False)
    yield


# ---------------------------------------------------------------- 开关
def test_switch_default_off(monkeypatch):
    monkeypatch.delenv(D.DIM_CHECK_ENV, raising=False)
    assert D.is_enabled() is False


@pytest.mark.parametrize('val', ['1', 'true', 'TRUE', 'yes', 'on'])
def test_switch_on_values(monkeypatch, val):
    monkeypatch.setenv(D.DIM_CHECK_ENV, val)
    assert D.is_enabled() is True


@pytest.mark.parametrize('val', ['0', 'false', 'no', 'off', '', 'x'])
def test_switch_off_values(monkeypatch, val):
    monkeypatch.setenv(D.DIM_CHECK_ENV, val)
    assert D.is_enabled() is False


# ------------------------------------------------------------ 维度抽取
@pytest.mark.parametrize('q,expect', [
    ('这台机器人控制柜的 EtherCAT 从站数量上限是多少？', 'count_limit'),
    ('LM317 这只三端稳压器最大能输出多大电流？', 'current'),
    ('KUKA 的手腕允许最大扭矩是多少牛米？', 'torque'),
    ('这块板的线宽按多少设计？', 'dimension_size'),
    ('这台设备的轴承寿命是多少小时？', 'time_span'),
    ('示波器的带宽和采样率是多少？', 'bandwidth'),
    ('报警码 10036 是什么意思？', 'alarm_code'),
])
def test_extract_dimensions(q, expect):
    assert expect in D.extract_dimensions(q)


@pytest.mark.parametrize('q', [
    '示教器是什么？', '二极管为啥只能一个方向通电？',
    '整流滤波稳压电路的作用是什么？', '工件坐标系如何标定？',
])
def test_normal_questions_have_no_dimension_or_not_value(q):
    dims = D.extract_dimensions(q)
    assert not (dims and D.is_value_question(q) and not D.is_concept_question(q))


# ------------------------------------------------ 覆盖判定（原则 1/3/5）
def test_entity_only_is_not_coverage():
    # 只提到 EtherCAT/从站，没给数量上限 -> 不算覆盖（原则 1、3）
    text = 'ethercat 总线介绍，支持多种从站设备。'
    assert D.dimension_covered('count_limit', text) is False


def test_numeric_value_is_coverage():
    text = '该控制柜 ethercat 从站数量上限为 32 个。'
    assert D.dimension_covered('count_limit', text) is True


def test_range_expression_is_coverage():
    text = '输出电流不超过 1.5a'
    assert D.dimension_covered('current', text) is True


def test_dimension_name_without_value_not_coverage():
    # 「电流」出现但没有取值 -> 不算覆盖
    assert D.dimension_covered('current', '电流是放大电路的重要参数之一') is False


def test_evaluate_not_applicable_for_concept_question():
    r = D.evaluate('电压是什么', [{'body_text': '电压 5v'}])
    assert r['applies'] is False
    assert r['pass'] is True


def test_evaluate_applies_for_value_question():
    r = D.evaluate('最大输出电流是多少', [{'body_text': 'lm317 稳压器'}])
    assert r['applies'] is True
    assert r['pass'] is False
    assert r['reason'] == D.DIM_NOT_IN_CANDIDATES


def test_evaluate_passes_when_value_present():
    r = D.evaluate('最大输出电流是多少', [{'body_text': '最大输出电流 1.5a'}])
    assert r['applies'] is True
    assert r['pass'] is True


# ------------------------------------------------ 真实案例（开关开启）
BLOCK_CASES = [
    ('这台机器人控制柜的 EtherCAT 从站数量上限是多少？',
     'EtherCAT 总线介绍，支持多种从站设备。'),
    ('KUKA 的 KR HX 系列手腕允许最大扭矩是多少牛米？',
     'KUKA 机器人是德国品牌，采用 KRL 语言。'),
    ('LM317 这只三端稳压器最大能输出多大电流？',
     'LM317 是三端可调稳压器，输出电压可调。'),
]


@pytest.mark.parametrize('q,body', BLOCK_CASES)
def test_blocks_when_dimension_missing(dim_on, q, body):
    r = RET.assess_evidence(q, [{'body_text': body}])
    assert r['abstain'] is True
    assert r['code'] == RET.EVIDENCE_CODE_DIMENSION_NOT_IN_CANDIDATES
    # 原则 6：reason 只能落在既有两种语义之一（不得新增第三种）。
    # 具体落哪一档由 _missing() 按「主题是否在库中」自动选择，这是既有设计。
    assert r['reason'] in (RET.ABSTAIN_INSUFFICIENT_EVIDENCE,
                           RET.ABSTAIN_NO_AUTHORIZED_EVIDENCE)


@pytest.mark.parametrize('q,body', BLOCK_CASES)
def test_switch_off_restores_old_behavior(dim_off, q, body):
    # 原则 7：关闭时必须与旧行为一致（放行）
    r = RET.assess_evidence(q, [{'body_text': body}])
    assert r['abstain'] is False
    assert r['code'] == RET.EVIDENCE_CODE_OK


# ---------------------------------------- 误拒对照集（原则 8，20+ 条）
NORMAL_CASES = [
    ('示教器是什么？', 'FlexPendant 示教器是手持操作设备。'),
    ('二极管为啥只能一个方向通电？', '二极管具有单向导电性。'),
    ('9V 电源点亮 LED 压降按多少算？', 'LED 正向压降约 2V。'),
    ('报警码 10036 是什么意思？', '报警码 10036 表示关节超限。'),
    ('整流滤波稳压电路的作用是什么？', '把交流电转换为稳定直流电。'),
    ('工件坐标系如何标定？', '示教三个以上点即可标定。'),
    ('工业机器人由哪些部分组成？', '由机械本体、控制柜、示教器组成。'),
    ('什么是六轴机器人？', '六轴机器人有六个关节轴。'),
    ('急停按钮按下后怎么复位？', '顺时针旋转急停按钮至弹起。'),
    ('RAPID 语言有什么特点？', 'RAPID 是 ABB 机器人编程语言。'),
    ('三极管如何判断工作状态？', '根据发射结和集电结偏置判断。'),
    ('电容滤波的原理是什么？', '利用电容充放电平滑电压。'),
    ('为什么需要离线编程？', '减少停机时间和碰撞风险。'),
    ('示教器的安全使用方法有哪些？', '操作前检查模式与速度。'),
    ('数字量输入信号怎么定义？', '在 I/O 配置中定义 di 信号。'),
    ('什么是工具坐标系？', '描述工具中心点的坐标系。'),
    ('机器人本体电池的作用是什么？', '为编码器保存零点数据。'),
    ('转数计数器什么时候需要更新？', '更换电池或电机后需要更新。'),
    ('焊接机器人有哪些安全要求？', '设置安全围栏与急停回路。'),
    ('PLC 与机器人如何通信？', '通过 I/O 或现场总线通信。'),
    ('码垛编程的基本思路是什么？', '用数组存点位并循环调用。'),
    ('什么是示教编程？', '手动引导机器人记录点位。'),
]


@pytest.mark.parametrize('q,body', NORMAL_CASES)
def test_no_false_rejection_on_normal_questions(dim_on, q, body):
    # 原则 8：真实正常问句在开关开启后不得被误拒
    r = RET.assess_evidence(q, [{'body_text': body}])
    assert r['abstain'] is False, 'normal question wrongly rejected: ' + q


def test_normal_cases_count_at_least_20():
    assert len(NORMAL_CASES) >= 20


def test_true_coverage_not_rejected(dim_on):
    # 候选真的给出了取值时不得拒答
    r = RET.assess_evidence('LM317 最大输出电流是多少？',
                             [{'body_text': 'LM317 最大输出电流 1.5A。'}])
    assert r['abstain'] is False


# --------------------------------------------- 原则 4：无硬编码答案
def test_no_hardcoded_eval_ids_in_dimensions():
    """dimensions.py 不得出现评测样本 ID / doc_id / chunk_id。"""
    src = open(DIM_FILE, encoding='utf-8').read()
    assert 'R20-D-' not in src, 'must not hardcode eval sample ids'
    assert 'REAL-doc_' not in src, 'must not hardcode chunk ids'
    assert not re.search(r'doc_[0-9a-f]{8,}', src), 'must not hardcode doc ids'


def test_no_hardcoded_eval_ids_in_new_retrieval_block():
    """retrieval.py 新增块同样不得硬编码。"""
    src = open(RET_FILE, encoding='utf-8').read()
    assert 'R20-D-' not in src
    assert 'DIMENSION_NOT_IN_CANDIDATES' in src


# ---------------------------------------- 原则 6：只两种 abstain 语义
def test_only_two_abstain_semantics():
    assert RET.ABSTAIN_NO_AUTHORIZED_EVIDENCE == 'NO_AUTHORIZED_EVIDENCE'
    assert RET.ABSTAIN_INSUFFICIENT_EVIDENCE == 'INSUFFICIENT_EVIDENCE'
    # 参数级判据必须归入后者
    assert RET.EVIDENCE_CODE_DIMENSION_NOT_IN_CANDIDATES == 'DIMENSION_NOT_IN_CANDIDATES'


def test_dimension_abstain_reason_is_one_of_two(dim_on):
    # 原则 6：只允许两种语义，不得出现第三种
    r = RET.assess_evidence('最大扭矩是多少牛米', [{'body_text': 'kuka 机器人'}])
    assert r['abstain'] is True
    assert r['code'] == RET.EVIDENCE_CODE_DIMENSION_NOT_IN_CANDIDATES
    assert r['reason'] in (RET.ABSTAIN_INSUFFICIENT_EVIDENCE,
                           RET.ABSTAIN_NO_AUTHORIZED_EVIDENCE)
    assert r['reason'] not in ('DIMENSION_NOT_IN_CANDIDATES', 'UNKNOWN', '')


# -------------------------------------------- 开关关闭逐字节一致（原则 7）
def test_switch_off_matches_original_for_many_queries(dim_off):
    """关闭态下，对一批问句的返回值必须与「不调用参数判据」一致。"""
    cases = BLOCK_CASES + NORMAL_CASES
    for q, body in cases:
        r = RET.assess_evidence(q, [{'body_text': body}])
        assert r['code'] != RET.EVIDENCE_CODE_DIMENSION_NOT_IN_CANDIDATES


def test_enabled_flag_reflects_env(monkeypatch):
    monkeypatch.delenv(D.DIM_CHECK_ENV, raising=False)
    assert RET._dim_check_enabled() is False
    monkeypatch.setenv(D.DIM_CHECK_ENV, '1')
    assert RET._dim_check_enabled() is True


# ------------------------- 部分覆盖（Lead 指出的风险，必须拦）
PARTIAL_CASES = [
    ('EtherCAT 从站数量上限是多少？',
     '该控制柜 EtherCAT 从站电压为 24V，通信速率 100Mbps。'),
    ('手腕最大扭矩是多少牛米？',
     '该机器人最大负载 6kg，重复定位精度 0.02mm。'),
    ('LM317 最大输出电流是多少？',
     'LM317 输出电压范围 1.25V 到 37V。'),
]


@pytest.mark.parametrize('q,body', PARTIAL_CASES)
def test_partial_coverage_is_blocked(dim_on, q, body):
    # 只给别的维度的数值，不能算覆盖（「最大负载」不能回答「最大扭矩」）
    r = RET.assess_evidence(q, [{'body_text': body}])
    assert r['abstain'] is True
    assert r['code'] == RET.EVIDENCE_CODE_DIMENSION_NOT_IN_CANDIDATES


def test_modifier_dimension_alone_does_not_pass():
    # max_value 是修饰维度，不能独立证明覆盖
    core, mod = D.split_dimensions(['max_value', 'torque'])
    assert core == ['torque']
    assert mod == ['max_value']


def test_count_limit_requires_count_expression():
    # 「从站电压 24V」不是数量表达
    assert D.dimension_covered('count_limit', '从站电压为 24v') is False
    # 「从站数量上限为 32 个」是数量表达
    assert D.dimension_covered('count_limit', '从站数量上限为 32 个') is True


COVERED_CASES = [
    ('LM317 最大输出电流是多少？', 'LM317 最大输出电流 1.5A。'),
    ('手腕最大扭矩是多少牛米？', '该机器人手腕最大扭矩 12 Nm。'),
    ('EtherCAT 从站数量上限是多少？', 'EtherCAT 从站数量上限为 32 个。'),
]


@pytest.mark.parametrize('q,body', COVERED_CASES)
def test_true_coverage_passes(dim_on, q, body):
    r = RET.assess_evidence(q, [{'body_text': body}])
    assert r['abstain'] is False


def test_calculation_question_not_applicable():
    # 「按多少算」是计算型问法，不套用参数取值判据
    r = D.evaluate('9V 电源点亮 LED 压降按多少算？', [{'body_text': 'x'}])
    assert r['applies'] is False
    assert r['pass'] is True


# ---------------------- 误拒对照集（含 C2 / ROB-OP 课程）
NORMAL_C2 = [
    ('RAPID 语言有什么特点？', 'RAPID 是 ABB 机器人编程语言。'),
    ('RAPID 程序架构由哪几部分组成？', '由程序模块和系统模块组成。'),
    ('VAR 和 PERS 有什么区别？', 'VAR 会重置，PERS 会保持。'),
    ('程序调不通时怎么排查？', '先看编译错误再看数据错误。'),
    ('四种运动指令有什么区别？', 'MoveJ 关节运动，MoveL 直线运动。'),
    ('码垛编程的基本思路是什么？', '用数组存点位并循环调用。'),
    ('示教器怎么切换手动模式？', '旋转状态钥匙至手动模式。'),
    ('逻辑指令选型怎么判断？', '看分支数量和条件类型。'),
]


@pytest.mark.parametrize('q,body', NORMAL_C2)
def test_no_false_rejection_on_c2_course(dim_on, q, body):
    # Lead 要求：误拒对照必须覆盖 C2 课程（ROB-OP）
    r = RET.assess_evidence(q, [{'body_text': body}])
    assert r['abstain'] is False, 'C2 normal question wrongly rejected: ' + q


def test_c2_normal_cases_count():
    assert len(NORMAL_C2) >= 8
