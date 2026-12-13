import sys; sys.path.insert(0,".")
from src.contracts import Role, TrustedContext
from src.rag.library_service import RealLibraryRAGService
from src.rag.eval.runner import build_scope, read_grants
DB="assets/real/library.db"
ctx = TrustedContext.from_session("U-X", Role.STUDENT, "T-SYN", ["C1-SYN"], "TRC","REQ")
scope = build_scope(read_grants(DB), ["C1-SYN"])
svc = RealLibraryRAGService(ctx, db_path=DB, material_scope=scope, query_mode="baseline")
print("="*72)
print("P2 绿：纯中文虚构实体必须拒答")
print("="*72)
for q in ["量子纠缠焊接机的脉冲频率是多少","超导磁悬浮车间的安全距离是多少",
          "反重力推进器的功率是多少","量子计算机的退相干时间是多少","液氮杜瓦瓶的真空度低于多少要返厂检漏"]:
    r = svc.search(q, "TV-SYN-001", top_k=3)
    print("  %-30s citations=%d reason=%s" % (q[:28], len(r["citations"]), r["reason"]))
print()
print("="*72)
print("反向：9 条正常问句不得误拒")
print("="*72)
normal = ["示教器是什么","二极管为啥只能一个方向通电","9V 电源点亮 LED 压降按多少算",
          "机器人报警 10036 怎么处理","整流滤波稳压如何理解","工件坐标系标定怎么理解",
          "轨迹规划 碰撞检测","急停按钮的位置在哪里","PLC 通讯怎么配置"]
bad=0
for q in normal:
    r = svc.search(q, "TV-SYN-001", top_k=3)
    ok = len(r["citations"])>0
    bad += 0 if ok else 1
    print("  %-28s citations=%d reason=%-22s %s" % (q[:26], len(r["citations"]), r["reason"], "OK" if ok else "REFUSED!"))
print()
print("误拒数 =", bad, "/", len(normal))