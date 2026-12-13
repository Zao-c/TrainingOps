
import subprocess, sys, pathlib, os
os.environ["PYTHONIOENCODING"] = "utf-8"
repo = pathlib.Path(r"<ASSET_BASE>\training-ai-platform-v2")
target = repo / "src/persistence/repository.py"
logdir = repo / "reports/phase-05/delivery01-a-evidence"
logdir.mkdir(parents=True, exist_ok=True)

head = subprocess.run(["git","show","HEAD:src/persistence/repository.py"], cwd=repo, capture_output=True)
old_text = head.stdout.decode("utf-8")
backup = target.read_text(encoding="utf-8")

def run_tests(tag):
    p = subprocess.run([str(repo/".venv/Scripts/python.exe"),"-m","pytest",
                        "tests/unit/test_delivery01_d5_lesson_task.py","-q","--no-header"],
                       cwd=repo, capture_output=True)
    out = (p.stdout + p.stderr).decode("utf-8","replace")
    (logdir / ("redgreen-%s.log" % tag)).write_text(out, encoding="utf-8")
    return p.returncode, out

# 红：旧实现
target.write_text(old_text, encoding="utf-8")
try:
    red_code, red_out = run_tests("before-fix")
finally:
    target.write_text(backup, encoding="utf-8")
restored = target.read_text(encoding="utf-8") == backup

# 绿：修复后
green_code, green_out = run_tests("after-fix")

summary = []
summary.append("RED_EXIT=%d" % red_code)
summary.append("RED_FAILED=%d" % red_out.count("\nFAILED "))
summary.append("GREEN_EXIT=%d" % green_code)
summary.append("GREEN_PASSED_LINE=" + (green_out.strip().splitlines()[-1] if green_out.strip() else ""))
summary.append("RESTORED_OK=%s" % restored)
text = "\n".join(summary)
(logdir / "redgreen-summary.txt").write_text(text, encoding="utf-8")
sys.stdout.buffer.write((text + "\n").encode("utf-8"))
