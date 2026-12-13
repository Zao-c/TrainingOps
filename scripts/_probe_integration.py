# -*- coding: utf-8 -*-
"""LOCAL integration probe: RAG knowledge path + anomaly write/confirm (no paid API)."""
import json, os, sys, subprocess, tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PY = sys.executable
AGENT = os.path.join(ROOT, "scripts", "agent_turn.py")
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
        data = {"_parse_error": str(e), "_raw_tail": lines[-1][:800] if lines else ""}
    return {"exit": p.returncode, "result": data, "stderr_tail": err[-400:]}


tmp = tempfile.mkdtemp(prefix="v2probe-")
def db(n):
    return os.path.join(tmp, n)

results = {}

# --- A: real CourseRAGService double verification, deterministic router ---
biz, ckpt, tr = db("rag_biz.db"), db("rag_ckpt.db"), db("rag_trace.jsonl")
results["A_rag_knowledge"] = turn([
    "--mode", "start", "--biz-db", biz, "--ckpt-db", ckpt, "--thread-id", "T-RAG-1",
    "--message", "安全规范里上电和急停怎么理解", "--use-rag", "--trace-path", tr])

# --- A2: wrong task version -> no fabricated basis (negative) ---
results["A2_rag_wrong_version"] = turn([
    "--mode", "start", "--biz-db", biz, "--ckpt-db", ckpt, "--thread-id", "T-RAG-2",
    "--message", "安全规范里上电和急停怎么理解", "--use-rag",
    "--task-version-id", "TV-SYN-OTHER-CLASS", "--trace-path", db("rag2_trace.jsonl")])

# --- B: anomaly write path, two processes, human confirm ---
biz2, ckpt2, tr2 = db("an_biz.db"), db("an_ckpt.db"), db("an_trace.jsonl")
base2 = ["--biz-db", biz2, "--ckpt-db", ckpt2, "--thread-id", "T-ANOM-1",
         "--write-kind", "anomaly"]
results["B1_anomaly_start"] = turn(["--mode", "start"] + base2 + [
    "--message", "第二步还不会，帮我记录", "--trace-path", tr2])
results["B2_anomaly_confirm"] = turn(["--mode", "resume"] + base2 + [
    "--confirm-action", "CONFIRM"])
results["B3_anomaly_duplicate_resume"] = turn(["--mode", "resume"] + base2 + [
    "--confirm-action", "CONFIRM"])

# --- C: cancel path writes nothing ---
biz3, ckpt3 = db("an_c_biz.db"), db("an_c_ckpt.db")
base3 = ["--biz-db", biz3, "--ckpt-db", ckpt3, "--thread-id", "T-ANOM-2",
         "--write-kind", "anomaly"]
results["C1_cancel_start"] = turn(["--mode", "start"] + base3 + [
    "--message", "第二步还不会，帮我记录"])
results["C2_cancel_resume"] = turn(["--mode", "resume"] + base3 + [
    "--confirm-action", "CANCEL"])

# --- trace privacy check on B ---
tp = ""
try:
    with open(tr2, "r", encoding="utf-8") as f:
        tp = f.read()
except Exception as e:
    tp = "TRACE_READ_ERROR: " + str(e)
results["_trace_privacy"] = {
    "contains_plain_user_id": ("U-SYN-A" in tp),
    "contains_user_hash": ("user_hash" in tp),
    "bytes": len(tp.encode("utf-8")),
}

path = os.path.join(tmp, "result.json")
with open(path, "w", encoding="utf-8") as f:
    json.dump({"tmp": tmp, "results": results}, f, ensure_ascii=False, indent=2)
print("RESULT_FILE=" + path)
for k, v in results.items():
    r = v.get("result", {})
    print(k, "exit=", v.get("exit"), "intent=", r.get("intent"),
          "next=", r.get("next"), "err=", r.get("error_code"),
          "op=", r.get("operation_id"), "created=", r.get("created"),
          "readback=", r.get("readback_found"),
          "reports=", r.get("anomaly_report_count"),
          "audits=", r.get("anomaly_audit_count"))
