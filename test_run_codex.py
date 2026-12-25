"""Test the batch runner with a local stand-in for Codex, without model calls."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest


class BatchTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.repo = root / "test checkout"
        self.repo.mkdir()
        self.run = root / "external results" / "run1"
        for file in ("run_codex.py", "create_output_dirs.py", "task_queue.py", "task_workspace.py",
                     "session_tools.py", "orfs.py"):
            shutil.copy(Path(__file__).with_name(file), self.repo)
        self.tasks = ("drc/drc_essential/L1/q1", "drc/drc_essential/L1/q10",
                      "drc/drc_essential/L1/q2", "ppa/ppa_multi/L2/q8",
                      "ppa/ppa_mono/perf/L1/q1")
        for name in self.tasks:
            task = self.repo / "tasks" / name
            task.mkdir(parents=True)
            (task / "prompt.txt").write_text("task")
        codex = root / "codex"
        codex.write_text('''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
assert args[:2] == ["exec", "--json"]
out = Path(args[args.index("--add-dir") + 1])
assert args[-1] == f"Read {Path.cwd() / 'prompt.txt'} and solve the task. Save all outputs in {out}"
assert Path("prompt.txt").is_file() and out.is_dir()
assert sys.stdin.read() == ""
print(json.dumps({"type":"thread.started", "thread_id": str(os.getpid())}))
print(json.dumps({"type":"item.completed", "item":{"type":"command_execution",
    "command":"echo testing", "aggregated_output":"test output", "exit_code":0}}))
if os.getenv("HOSTED_PARALLEL_TEST"):
    import time
    (Path(os.environ["CODEX_HOME"]) / "session-marker").touch(exist_ok=False)
    (out / "start").write_text(str(time.monotonic_ns()))
    time.sleep(1)
    (out / "end").write_text(str(time.monotonic_ns()))
if os.getenv("HANG") == out.name:
    import signal, subprocess, time
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    subprocess.Popen(["sleep", "20"])  # Holds stdout open after the client dies.
    print('{"type":', end="", flush=True)
    time.sleep(20)
if os.getenv("CASE") == "failure":
    print("request failed", file=sys.stderr)
    print(json.dumps({"type":"turn.failed"}))
    sys.exit(1)
if os.getenv("CASE") == "truncated":
    sys.exit(0)
if not os.getenv("CASE"):
    for name in (["modified.gds", "report.lyrdb"] if "drc" in Path.cwd().parts else
                 ["config/test.mk", "src/test.v", "reports/6_finish.rpt", "logs/6_report.json"]):
        path = out / name
        path.parent.mkdir(exist_ok=True)
        path.write_text("example")
print(json.dumps({"type":"item.completed", "item":{"type":"agent_message","text":"done"}}))
print(json.dumps({"type":"turn.completed"}))
''')
        codex.chmod(0o700)
        self.env = dict(os.environ, PATH=str(root) + os.pathsep + os.environ["PATH"], CASE="")

    def batch(self, *args, code=0):
        run = subprocess.run([sys.executable, "-B", self.repo / "run_codex.py", self.run, *args],
                             cwd=self.repo.parent, env=self.env, input="unrelated input",
                             text=True, capture_output=True, timeout=45)
        self.assertEqual(run.returncode, code, run.stdout + run.stderr)
        return run.stdout

    def test_plan_and_limit(self):
        plan = self.batch("--dry-run")
        self.assertIn("5 to run", plan)
        self.assertLess(plan.index("/q2 "), plan.index("/q10 "))
        self.assertIn("2 to run", self.batch("--only", "ppa", "--dry-run"))
        self.assertIn("1 to run", self.batch("--only", "ppa_multi/L2/q8", "--dry-run"))
        self.batch("--only", "missing", code=2)
        self.batch("--timeout", "0", code=2)
        self.assertFalse(self.run.exists())
        self.batch("--limit", "1")
        self.assertIn("4 to run", self.batch("--dry-run"))

    def test_hosted_parallel_sessions(self):
        self.assertIn("Parallel sessions: up to 1", self.batch("--dry-run"))
        self.batch("--parallel", "0", code=2)
        args = ("--parallel", "3", "--model", "test-model", "--effort", "xhigh")
        self.assertIn("Parallel sessions: up to 3", self.batch(*args, "--dry-run"))
        self.assertFalse(self.run.exists())
        self.env["HOSTED_PARALLEL_TEST"] = "1"
        self.assertIn("5 completed", self.batch(*args))
        events = []
        for name in self.tasks:
            out = self.run / name.split("/", 1)[1]
            status = json.loads((out / "codex-status.json").read_text())
            self.assertNotIn("base_url", status)
            self.assertIn("test-model", status["command"])
            self.assertIn('model_reasoning_effort="xhigh"', status["command"])
            raw = (out / "trajectory-codex.jsonl").read_text()
            self.assertEqual(json.loads(raw.splitlines()[0])["thread_id"], status["thread_id"])
            self.assertIn(str(out), (out / "trajectory-codex.log").read_text())
            events.extend((int((out / key).read_text()), delta)
                          for key, delta in (("start", 1), ("end", -1)))
        running = peak = 0
        for _, delta in sorted(events):
            running += delta
            peak = max(peak, running)
        self.assertEqual(peak, 3)

    def test_batch_resume_and_recording(self):
        subprocess.run([sys.executable, "-B", self.repo / "create_output_dirs.py", self.run],
                       check=True, capture_output=True)
        saved = self.run / "ppa_multi/L2/q8/trajectory-manual.log"
        saved.write_text("keep")
        result = self.batch("--model", "test-model", "--effort", "xhigh", "--ppa-full-access")
        self.assertIn("4 to run, 1 nonempty", result)
        self.assertEqual(list(saved.parent.iterdir()), [saved])
        self.assertEqual(saved.read_text(), "keep")
        for name in self.tasks:
            kind, rel = name.split("/", 1)
            out = self.run / rel
            if out == saved.parent:
                continue
            status = json.loads((out / "codex-status.json").read_text())
            self.assertEqual(status["state"], "completed")
            self.assertEqual(status["task"], str(self.repo / "tasks" / name))
            cmd = status["command"]
            self.assertIn("test-model", cmd)
            self.assertIn('model_reasoning_effort="xhigh"', cmd)
            self.assertEqual("danger-full-access" in cmd, kind == "ppa")
            self.assertEqual("--approve-for-me" in cmd, kind == "drc")
            self.assertIn("turn.completed", (out / "trajectory-codex.jsonl").read_text())
            log = (out / "trajectory-codex.log").read_text()
            for message in ("echo testing", "test output", "done"):
                self.assertIn(message, log)
        self.assertIn("0 to run", self.batch())

    def test_failed_incomplete_and_truncated(self):
        for case, state in (("failure", "failed"), ("truncated", "failed"), ("missing", "incomplete")):
            with self.subTest(case=case):
                self.env["CASE"] = case
                self.run = self.run.parent / case
                self.batch("--only", "drc", code=1)
                jobs = list(self.run.rglob("codex-status.json"))
                self.assertEqual(len(jobs), 3)
                self.assertEqual({json.loads(p.read_text())["state"] for p in jobs}, {state})

    def test_timeout_preserves_partial_logs_and_continues(self):
        self.env["HANG"] = "q1"
        started = time.monotonic()
        result = self.batch("--only", "drc", "--timeout", "1", code=1)
        self.assertLess(time.monotonic() - started, 15)  # No 20-second wait on the child.
        self.assertIn("1 timed out", result)
        level = self.run / "drc_essential/L1"
        status = json.loads((level / "q1/codex-status.json").read_text())
        self.assertEqual(status["state"], "timed_out")
        self.assertEqual(status["timeout_seconds"], 1)
        self.assertLess(status["exit_code"], 0)
        self.assertTrue((level / "q1/trajectory-codex.jsonl").read_bytes().endswith(b'{"type":'))
        self.assertIn("TIMEOUT", (level / "q1/trajectory-codex.log").read_text())
        for task in ("q2", "q10"):
            self.assertEqual(json.loads((level / task / "codex-status.json").read_text())["state"],
                             "completed")
        self.assertIn("0 to run", self.batch("--only", "drc", "--dry-run"))


if __name__ == "__main__":
    unittest.main()
