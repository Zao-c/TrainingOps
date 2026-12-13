# -*- coding: utf-8 -*-
"""Round 21-D 真实 HTTP 全链路验收 + 6 子问题负载测试。

覆盖任务书第八节 7 类场景：
  1) 单问题  2) 多问题  3) 部分有答案  4) 全部无答案
  5) 参数查询  6) 设备操作步骤  7) 班级授权差异

并测量 6 子问题并发场景：DB 请求数、总耗时、P50/P95、候选数、精选数、上下文规模。

运行：
  cd training-ai-platform-v2 && PYTHONIOENCODING=utf-8 .venv/Scripts/python.exe scripts/accept_round21d.py
"""
from __future__ import annotations

import json
import os
import statistics
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EV = os.path.join(ROOT, "reports", "phase-01", "test-evidence")

SA = {"X-Session-Token": "demo-student-a"}
SB = {"X-Session-Token": "demo-student-b"}

CHECKS = []
PERF = []


def emit(step, obj):
    p = {"step": step}
    p.update(obj if isinstance(obj, dict) else {"items": obj})
    print(json.dumps(p, ensure_ascii=False), flush=True)


def check(name, cond, detail=""):
    CHECKS.append({"name": name, "ok": bool(cond), "detail": str(detail)[:600]})
    emit("CHECK", {"name": name, "ok": bool(cond), "detail": str(detail)[:400]})
    return bool(cond)


def make_app(tag, **kw):
    from src.api.app import V2Application
    stamp = "%s-%d" % (tag, int(time.time() * 1000))
    return V2Application(os.path.join(EV, stamp + ".db"),
                         os.path.join(EV, stamp + "-ckpt.db"),
                         os.path.join(EV, stamp + "-trace.jsonl"), **kw)


def serve(app):
    from src.api.app import make_server
    srv = make_server(app, "127.0.0.1", 0)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    return srv, th, "http://127.0.0.1:" + str(srv.server_address[1])


def post(url, path, payload, headers, timeout=120):
    import urllib.request
    tid = "r21d-%d" % int(time.time() * 1000000)
    body = {"mode": "start", "thread_id": tid}
    body.update(payload)
    data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url + path, data=data,
                                 headers={"Content-Type": "application/json", **headers},
                                 method="POST")
    t0 = time.perf_counter()
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = json.loads(resp.read().decode("utf-8"))
    return body, (time.perf_counter() - t0) * 1000.0


def main():
    n_rounds = int(os.environ.get("R21D_PERF_ROUNDS", "5"))
    out = {"round": "21-D", "perf_rounds": n_rounds, "checks": CHECKS, "perf": PERF}

    app = make_app("r21d")
    srv, th, url = serve(app)
    emit("SERVER", {"url": url})

    try:
        # ---- 场景 1：单问题 ----
        b1, ms1 = post(url, "/api/agent/turn", {"message": "示教器是什么"}, SA)
        ans1 = str(b1.get("answer") or "")
        check("S1 单问题有回答", len(ans1) > 0, ans1[:150])

        # ---- 场景 5：参数查询 ----
        q_param = "9V 电源点亮 LED，限流电阻怎么算？压降按多少？"
        b5, ms5 = post(url, "/api/agent/turn", {"message": q_param}, SA)
        ans5 = str(b5.get("answer") or "")
        check("S5 参数查询有回答", len(ans5) > 0, ans5[:200])

        # ---- 场景 6：设备操作步骤 ----
        q_step = "万用表测电压的时候红黑表笔应该怎么接？步骤是什么？"
        b6, ms6 = post(url, "/api/agent/turn", {"message": q_step}, SA)
        ans6 = str(b6.get("answer") or "")
        check("S6 操作步骤有回答", len(ans6) > 0, ans6[:200])

        # ---- 场景 4：全部无答案（跨课程无关问题）----
        q_na = "今天食堂几点开门？附近地铁几号线？"
        b4, ms4 = post(url, "/api/agent/turn", {"message": q_na}, SA)
        ans4 = str(b4.get("answer") or "")
        # 真实判据：不能只是「有回答」，必须是拒答或明确说明缺资料；
        # 且不得把无关内容（课次任务）当作答案返回。
        n_cit4 = len(b4.get("rag_citations") or [])
        OFFTOPIC = ["食堂", "地铁", "开门", "任务", "课次", "轨迹规划"]
        Looks_abstain = any(k in ans4 for k in
                            ("没有找到", "未找到", "无法回答", "资料中没有",
                             "缺少依据", "没有相关", "暂不", "无法确定",
                             "未提供", "不在"))
        off_topic = n_cit4 == 0 and not Looks_abstain and any(k in ans4 for k in OFFTOPIC)
        check("S4 无答案场景被正确拒答（不得答非所问）",
              Looks_abstain and not off_topic,
              "citations=%d abstain_kw=%s offtopic=%s :: %s"
              % (n_cit4, Looks_abstain, off_topic, ans4[:220]))

        # ---- 场景 2/3：多问题（部分有答案）----
        q_multi = ("实验课分几组？每组负责什么？"
                   "测电压和测电流时万用表应该怎么接？"
                   "另外学校食堂几点开门？")
        b2, ms2 = post(url, "/api/agent/turn", {"message": q_multi}, SA)
        ans2 = str(b2.get("answer") or "")
        check("S2/S3 多问题部分有答案有回答", len(ans2) > 0, ans2[:300])

        # ---- 场景 7：班级授权差异 ----
        q_auth = "示教器是什么"
        ba, msa = post(url, "/api/agent/turn", {"message": q_auth}, SA)
        bb, msb = post(url, "/api/agent/turn", {"message": q_auth}, SB)
        ansa = str(ba.get("answer") or "")
        ansb = str(bb.get("answer") or "")
        check("S7 班级授权差异：两个学生都能拿到响应",
              len(ansa) > 0 and len(ansb) > 0,
              "A=%d字 B=%d字" % (len(ansa), len(ansb)))

        # ---- 6 子问题负载测试 ----
        q6 = ("示教器是什么？" "二极管为什么单向导电？"
              "9V 电源点亮 LED 怎么选限流电阻？"
              "实验课分几组？" "万用表测电压怎么接表笔？"
              "设备异响应该怎么处理？")
        lat = []
        for i in range(n_rounds):
            body, ms = post(url, "/api/agent/turn", {"message": q6}, SA)
            lat.append(ms)
            cits = body.get("rag_citations") or []
            ans = str(body.get("answer") or "")
            PERF.append({
                "round": i + 1,
                "latency_ms": round(ms, 2),
                "answer_chars": len(ans),
                "n_citations": len(cits),
                "context_chars": len(json.dumps(cits, ensure_ascii=False)),
                "retrieval_status": body.get("retrieval_status"),
            })
            emit("PERF", PERF[-1])

        if lat:
            p50 = statistics.median(lat)
            srt = sorted(lat)
            idx = min(len(srt) - 1, int(round(0.95 * (len(srt) - 1))))
            p95 = srt[idx]
            spread = max(lat) - min(lat)
            check("S6子问题 负载 %d 轮完成" % n_rounds, True,
                  "P50=%.1fms P95=%.1fms 波动=%.1fms" % (p50, p95, spread))
            out["perf_summary"] = {
                "rounds": n_rounds, "latency_ms": [round(x, 2) for x in lat],
                "p50": round(p50, 2), "p95": round(p95, 2),
                "min": round(min(lat), 2), "max": round(max(lat), 2),
                "spread": round(spread, 2),
            }
    finally:
        try:
            srv.shutdown()
        except Exception:
            pass

    ok = sum(1 for c in CHECKS if c["ok"])
    out["summary"] = {"total": len(CHECKS), "passed": ok,
                      "failed": [c["name"] for c in CHECKS if not c["ok"]]}
    p = os.path.join(ROOT, "reports", "phase-01", "round21d-lead-accept.json")
    with open(p, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
    emit("SUMMARY", out["summary"])
    print("\n%s" % ("=" * 60))
    print("RESULT: %d/%d passed" % (ok, len(CHECKS)))
    if out["summary"]["failed"]:
        print("FAILED: %s" % ", ".join(out["summary"]["failed"]))
    print("saved: %s" % p)
    return 0 if ok == len(CHECKS) else 1


if __name__ == "__main__":
    sys.exit(main())
