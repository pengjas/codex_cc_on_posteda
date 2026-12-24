"""Exercise session handoff and the real recording hook on a local pseudo-terminal."""
import json
import os
from pathlib import Path
import pty
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest


CLIENT = r'''#!/usr/bin/env python3
import json, os, shlex, subprocess, sys
from pathlib import Path
agent = Path(sys.argv[0]).name
args = sys.argv[1:]
assert all(s.isatty() for s in (sys.stdin, sys.stdout, sys.stderr))
assert "exec" not in args and "--print" not in args
task = Path.cwd()
assert (task / "prompt.txt").is_file() and task == Path(os.environ["PWD"])
out = Path(args[args.index("--add-dir") + 1])
assert out == Path(os.environ["POSTEDA_RECORD_DIR"]) and out.is_dir()
assert args[-2:] == ["--", f"Read {task / 'prompt.txt'} and solve the task. Save all outputs in {out}"]
if agent == "codex":
    assert args[0:2] == ["--no-daemon", "-c"]
    command, _ = json.JSONDecoder().raw_decode(args[2].split("command=", 1)[1])
    event = {"type": "response_item", "payload": {"type": "message", "role": "assistant", "content": "done"}}
else:
    settings = json.loads(args[args.index("--settings") + 1])
    command = settings["hooks"]["SessionEnd"][0]["hooks"][0]["command"]
    event = {"type": "assistant", "message": {"content": "done"}}
print("READY " + task.name, flush=True)
if input() != "/exit":
    sys.exit(7)
src = Path(os.environ["HOME"]) / "session.jsonl"
src.write_text(json.dumps(event) + "\n")
subprocess.run(shlex.split(command), input=json.dumps({"transcript_path":str(src)}), text=True, check=True)
(out / "args.json").write_text(json.dumps(args))
'''


class InteractiveTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.repo = self.root / "test checkout"
        self.repo.mkdir()
        self.run = self.root / "external run"
        for name in ("run_interactive.py", "posteda-record", "task_queue.py", "task_workspace.py",
                     "session_tools.py", "orfs.py", "create_output_dirs.py"):
            shutil.copy(Path(__file__).with_name(name), self.repo)
        for agent in ("codex", "claude"):
            client = self.root / agent
            client.write_text(CLIENT)
            client.chmod(0o700)
        for rel in ("drc/drc_essential/L1/q1", "ppa/ppa_multi/L2/q8"):
            task = self.repo / "tasks" / rel
            task.mkdir(parents=True)
            (task / "prompt.txt").write_text("test")
        self.first = self.run / "drc_essential/L1/q1"
        self.second = self.run / "ppa_multi/L2/q8"

    def start(self, agent, *options):
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        self.terminal = master
        env = dict(os.environ, HOME=str(self.root), PATH=str(self.root) + os.pathsep + os.environ["PATH"])
        self.process = subprocess.Popen(
            [sys.executable, "-B", self.repo / "run_interactive.py", agent, self.run, *options],
            cwd=self.root, env=env, stdin=slave, stdout=slave, stderr=slave, start_new_session=True)
        self.addCleanup(self.stop)

    def stop(self):
        if self.process.poll() is None:
            os.killpg(self.process.pid, signal.SIGKILL)
            self.process.wait()

    def expect(self, text):
        data = b""
        deadline = time.monotonic() + 15
        while text.encode() not in data:
            if not select.select([self.terminal], [], [], 0.2)[0]:
                if time.monotonic() >= deadline or self.process.poll() is not None:
                    self.fail(f"Expected {text!r} in {data!r}")
                continue
            data += os.read(self.terminal, 4096)

    def test_codex_waits_for_exit_and_records_both_sessions(self):
        installed = self.root / ".local/bin/posteda-record"
        installed.parent.mkdir(parents=True)
        shutil.copy(self.repo / "posteda-record", installed)
        self.start("codex", "--model", "sample", "--effort", "xhigh", "--ppa-full-access")
        self.expect("READY q1")
        self.assertFalse(self.second.exists())
        os.write(self.terminal, b"/exit\n")
        self.expect("READY q8")
        self.assertIn("done", (self.first / "trajectory-session.log").read_text())
        os.write(self.terminal, b"/exit\n")
        self.assertEqual(self.process.wait(timeout=12), 0)
        for out in (self.first, self.second):
            args = json.loads((out / "args.json").read_text())
            self.assertIn(str(installed), args[2])
            self.assertIn("sample", args)
            self.assertIn('model_reasoning_effort="xhigh"', args)
            self.assertEqual("danger-full-access" in args, out == self.second)
            self.assertIn("done", (out / "trajectory-session.log").read_text())
            self.assertTrue((out / "trajectory-session.jsonl").is_file())

    def test_claude_uses_bundled_recorder_and_skips_previous_output(self):
        self.first.mkdir(parents=True)
        (self.first / "keep").touch()
        self.start("claude", "--effort", "high")
        self.expect("READY q8")
        os.write(self.terminal, b"/exit\n")
        self.assertEqual(self.process.wait(timeout=12), 0)
        args = json.loads((self.second / "args.json").read_text())
        self.assertIn("--effort", args)
        self.assertIn("done", (self.second / "trajectory-session.log").read_text())
        self.assertEqual(list(self.first.iterdir()), [self.first / "keep"])

    def test_client_error_stops_queue(self):
        self.start("claude")
        self.expect("READY q1")
        os.write(self.terminal, b"error\n")
        self.assertEqual(self.process.wait(timeout=12), 7)
        self.assertFalse(self.second.exists())

    def test_interrupt_between_sessions(self):
        self.start("codex")
        self.expect("READY q1")
        os.write(self.terminal, b"/exit\n")
        self.expect("Press Ctrl+C")
        self.process.send_signal(signal.SIGINT)
        self.assertEqual(self.process.wait(timeout=12), 130)
        self.assertFalse(self.second.exists())


if __name__ == "__main__":
    unittest.main()
