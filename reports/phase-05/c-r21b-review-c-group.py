import sys, json; sys.path.insert(0,".")
sys.path.insert(0, "experiments/round21b")
from src.rag import retrieval as RET
import variants as V
print("="*88)
print("审查点 1：C 组的 _assess_with_novel_override 是否只影响 novel-term 分支")
print("="*88)
# 检查 override 是否会把「本来因别的原因拒答」的也放行
import inspect
src = inspect.getsource(V._assess_with_novel_override)
print("源码：")
for line in src.splitlines():
    print("   ", line)
print()
print("="*88)
print("审查点 2：NOVEL_SPAN_MAX_CHARS=6 是否会让「真新词」漏判")
print("="*88)
print("  NOVEL_SPAN_MAX_CHARS =", V.NOVEL_SPAN_MAX_CHARS)
print("  RET.NOVEL_SPAN_MIN_CHARS =", RET.NOVEL_SPAN_MIN_CHARS)
print("  -> 保留长度区间 [%d, %d]" % (RET.NOVEL_SPAN_MIN_CHARS, V.NOVEL_SPAN_MAX_CHARS))
print()
print("  风险：长度 > 6 的**真库外专名**会被放过（例如长型号/长机构名）")
for t in ("谐波减速器","液氮杜瓦瓶","超导磁悬浮车间","反重力推进器","量子纠缠焊接机"):
    print("    %-14s len=%d  %s" % (t, len(t), "会保留(仍能判新词)" if len(t) <= 6 else "会被放过(漏判风险)"))