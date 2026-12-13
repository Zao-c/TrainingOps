import sys; sys.path.insert(0,".")
from src.contracts import Role, TrustedContext
from src.rag.library_service import RealLibraryRAGService
from src.rag.eval.runner import build_scope, read_grants
DB="assets/real/library.db"
ctx = TrustedContext.from_session("U-X", Role.STUDENT, "T-SYN", ["C1-SYN"], "TRC","REQ")
scope = build_scope(read_grants(DB), ["C1-SYN"])
# 脚本里的 10 条正常问句（含动作型 + 名词解释型）
normal = ["示教器是什么","二极管为啥只能一个方向通电","9V 电源点亮 LED 压降按多少算",
          "报警码 10036 是什么意思","整流滤波稳压电路的作用","工件坐标系如何标定",
          "轨迹规划 碰撞检测","急停按钮的作用","PLC 与机器人的通讯方式"]
for mode in ("baseline","multipath"):
    svc = RealLibraryRAGService(ctx, db_path=DB, material_scope=scope, query_mode=mode)
    print("="*70)
    print("MODE:", mode)
    bad = 0
    for q in normal:
        r = svc.search(q, "TV-SYN-001", top_k=3)
        ok = len(r["citations"]) > 0
        if not ok: bad += 1
        print("  %-30s n=%d %-22s %s" % (q[:28], len(r["citations"]), r["reason"], "OK" if ok else "<<< 误拒"))
    print("  误拒 %d/%d" % (bad, len(normal)))