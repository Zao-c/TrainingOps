# -*- coding: utf-8 -*-
"""Round-6 (m02839 item 3) REAL-MODEL multi-turn Agent demo.

One conversation, ONE checkpoint thread, ONE business DB, FIVE separate OS
processes (so a restart between turns is exercised, not simulated):

  T1 start  "今天要做什么"                  -> read-only, tool = get_lesson_task
  T2 turn   "第二步回零的顺序我还是没搞懂"   -> read-only, tool = materials
  T3 turn   "帮我记一下这个难点"             -> REQUEST_DIFFICULTY, interrupt
  T4 resume CONFIRM                          -> exactly one difficulty record
  T5 turn   "现在还有焦味，帮我上报"         -> anomaly path, interrupt
  T6 resume CANCEL                           -> zero anomaly rows (no-write proof)

Every turn is a NEW process: context therefore comes from the SqliteSaver
checkpoint, not from Python memory. This is what "multi-turn" must mean here.

Authorization: m01154 (local api key / deepseek flash / synthetic first) and
m02839 ("增加真实多轮 Agent 测试 ... 区分模型自选工具与程序预先指定流程").
100% SYNTHETIC text. Key read at runtime, only sha256[:8] fingerprint printed.
NOT production/PG acceptance: SQLite + SqliteSaver remain LOCAL SUBSTITUTE.

Usage: .venv/Scripts/python.exe scripts/demo_multi_turn.py <credential-file>
"""
import json
import os
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PY = sys.executable
AGENT = os.path.join(ROOT, "scripts", "agent_turn.py")
CRED = sys.argv[1] if len(sys.argv) > 1 else ""
ENV = dict(os.environ)
ENV["PYTHONIOENCODING"] = "utf-8"


def turn(args):
    p = subprocess.run([PY, AGENT] + args, cwd=ROOT, env=ENV,
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    out = p.stdout.decode("utf-8", "replace").strip()
    err = p.stderr.decode("utf-8", "replace").strip()
    lines = [l for l in out.splitlines() if l.strip()]
    try:
        data = json.loads(lines[-1])
    except Exception as e:
        data = {"_parse_error": str(e),
                "_raw_tail": lines[-1][:800] if lines else ""}
    return {"exit": p.returncode, "result": data, "stderr_tail": err[-300:]}


tmp = tempfile.mkdtemp(prefix="v2mt-")
biz = os.path.join(tmp, "biz.db")
ck = os.path.join(tmp, "ck.db")
tr = os.path.join(tmp, "trace.jsonl")
base = ["--biz-db", biz, "--ckpt-db", ck, "--thread-id", "MT-REAL-1",
        "--trace-path", tr, "--credential-file", CRED,
        "--write-kind", "auto", "--use-rag"]
R = {}


def step(key, args, note):
    r = turn(args)
    d = r["result"] or {}
    rm = d.get("route_meta") or {}
    R[key] = {"note": note, "exit": r["exit"], "result": d,
              "stderr_tail": r["stderr_tail"],
              "summary": {"intent": d.get("intent"),
                          "model_tool": rm.get("model_tool_call"),
                          "http": rm.get("http_status"),
                          "degraded": rm.get("degraded"),
                          "model_write": rm.get("model_write"),
                          "write_kind": d.get("write_kind"),
                          "next": d.get("next"),
                          "safety_level": d.get("safety_level"),
                          "created": d.get("created"),
                          "difficulty_count": d.get("difficulty_count"),
                          "anomaly_report_count": d.get("anomaly_report_count"),
                          "anomaly_audit_count": d.get("anomaly_audit_count")}}
    return R[key]


step("T1_today_task", ["--mode", "start"] + base + ["--message", "今天要做什么"],
     "turn 1 (new process): read the published task")
step("T2_step_question", ["--mode", "turn"] + base +
     ["--message", "第二步回零的顺序我还是没搞懂，怎么理解"],
     "turn 2 (new process): the thread still knows the task version")
step("T3_record_difficulty", ["--mode", "turn"] + base +
     ["--message", "帮我记一下这个难点"],
     "turn 3: should interrupt with a CONFIRM/MODIFY/CANCEL proposal")
step("T4_confirm", ["--mode", "resume"] + base + ["--confirm-action", "CONFIRM"],
     "turn 4 (new process): resume from checkpoint -> exactly one record")
step("T5_anomaly_nl", ["--mode", "turn"] + base +
     ["--message", "现在还有焦味，帮我上报这个设备异常"],
     "turn 5: natural language device anomaly, still needs confirmation")
step("T6_cancel", ["--mode", "resume"] + base + ["--confirm-action", "CANCEL"],
     "turn 6: CANCEL -> zero anomaly rows (no-write proof)")

try:
    with open(tr, "r", encoding="utf-8") as f:
        ttext = f.read()
except Exception as e:
    ttext = "TRACE_READ_ERROR:" + str(e)
R["_trace_privacy"] = {"contains_plain_user_id": "U-SYN-A" in ttext,
                       "contains_user_hash": "user_hash" in ttext,
                       "contains_key_fragment": "sk-" in ttext,
                       "lines": len([l for l in ttext.splitlines() if l.strip()]),
                       "bytes": len(ttext.encode("utf-8"))}

path = os.path.join(tmp, "result.json")
with open(path, "w", encoding="utf-8") as f:
    json.dump({"tmp": tmp, "credential_file": CRED,
               "demo_kind": "REAL_MODEL_MULTI_TURN (6 processes, 1 thread)",
               "results": R}, f, ensure_ascii=False, indent=2)
print("RESULT_FILE=" + path)
for k, v in R.items():
    if k.startswith("_"):
        print(k, json.dumps(v, ensure_ascii=False))
        continue
    print(k, json.dumps(v["summary"], ensure_ascii=False),
          "| note:", v["note"])