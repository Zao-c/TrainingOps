#!/usr/bin/env python
"""Synthetic-data-only probe of locally configured DeepSeek runtime model.

SECURITY: reads key from --credential-file at RUNTIME; never prints/logs/writes key;
evidence contains only a masked sha256 fingerprint; sends ONLY synthetic text;
no student data, no repo content, no key persisted into the repository.
"""
import argparse, hashlib, json, re, time, urllib.request, urllib.error

REDACT = re.compile(r"sk-[A-Za-z0-9_\-]{10,}")
def redact(s):
    return REDACT.sub("sk-***", s if isinstance(s, str) else str(s))

def load_cred(path):
    with open(path, "r", encoding="utf-8") as f:
        txt = f.read()
    m = re.search(r'experimental_bearer_token\s*=\s*"([^"]+)"', txt)
    b = re.search(r'base_url\s*=\s*"([^"]+)"', txt)
    if not m:
        raise SystemExit("no bearer token found in credential file")
    return m.group(1).strip(), (b.group(1).strip() if b else "https://api.deepseek.com/")

def http(method, url, key, payload=None, timeout=30):
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Authorization", "Bearer " + key)
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")
    except Exception as e:
        return -1, redact(repr(e))

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--credential-file", required=True)
    ap.add_argument("--base-url", default=None)
    ap.add_argument("--model", default="deepseek-chat")
    ap.add_argument("--models-only", action="store_true")
    args = ap.parse_args()
    key, cfg_base = load_cred(args.credential_file)
    base = (args.base_url or cfg_base).rstrip("/") + "/"
    fp = hashlib.sha256(key.encode()).hexdigest()[:8]
    print(json.dumps({"event":"cred_loaded","key_fingerprint":fp,"key_len":len(key),"base_url":base}, ensure_ascii=False))
    st, body = http("GET", base + "models", key)
    print(json.dumps({"event":"models","http_status":st,"body":redact(body)[:1500]}, ensure_ascii=False))
    if args.models_only:
        return
    tool = {"type":"function","function":{"name":"get_lesson_task",
        "description":"Return today's published lesson task for the current student.",
        "parameters":{"type":"object","properties":{"published_task_id":{"type":"string"}},"required":[]}}}
    payload = {"model":args.model,"messages":[
        {"role":"system","content":"You are a teaching assistant. Use tools when asked about the lesson task. Synthetic test, no real student data."},
        {"role":"user","content":"今天要做什么？请查询我的课次任务。"}],
        "tools":[tool],"tool_choice":"auto","max_tokens":200,"temperature":0}
    t0 = time.time()
    st, body = http("POST", base + "chat/completions", key, payload, timeout=60)
    dt = round(time.time()-t0,3)
    print(json.dumps({"event":"chat_completions","http_status":st,"model":args.model,"latency_s":dt,"body":redact(body)[:2500]}, ensure_ascii=False))

if __name__ == "__main__":
    main()
