"""Test routing and recording without a live model, credentials, or a GPU."""
import io
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

import run_codex
import run_interactive
import self_hosted
from task_queue import parse_queue, pending_tasks


CLIENT = r'''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
agent = Path(sys.argv[0]).name
args = sys.argv[1:]
out = Path(args[args.index("--add-dir") + 1])
assert Path.cwd() == Path(os.environ["PWD"])
assert args[-2:] == ["--", f"Read {Path.cwd() / 'prompt.txt'} and solve the task. Save all outputs in {out}"]
assert args[args.index("--model")+1] == "test/model"
assert "--approve-for-me" not in args
assert all("cloud-secret" not in value for value in os.environ.values())
if agent == "codex":
    assert 'model_provider="posteda"' in args
    assert any('base_url="http://localhost:9888/proxy/v1"' in a for a in args)
    assert os.environ["VLLM_API_KEY"] == "local-secret"
    src = Path(os.environ["CODEX_HOME"]) / "sessions/2026/01/02/rollout-1.jsonl"
    event = dict(type="response_item",payload=dict(type="message",role="user",content=args[-1]))
else:
    assert os.environ["ANTHROPIC_BASE_URL"] == "http://localhost:9888/proxy"
    assert os.environ["ANTHROPIC_AUTH_TOKEN"] == "local-secret"
    assert os.environ["ANTHROPIC_DEFAULT_HAIKU_MODEL"] == "test/model"
    assert "VLLM_API_KEY" not in os.environ
    src = Path(os.environ["CLAUDE_CONFIG_DIR"]) / "projects/project/abc.jsonl"
    event = dict(type="user",message=dict(content=args[-1]))
if "exec" not in args and "--print" not in args:
    src.parent.mkdir(parents=True,exist_ok=True)
    src.write_text(json.dumps(event)+"\n")
    (src.parent / ("other-" + src.name)).write_text('{"type":"other"}\n')
    sys.exit(0)
if os.getenv("REPEAT_TEST"):
    key = "CODEX_HOME" if agent == "codex" else "CLAUDE_CONFIG_DIR"
    (out / "client").write_text(os.environ[key])
if os.getenv("PARALLEL_TEST"):
    import time
    key = "CODEX_HOME" if agent == "codex" else "CLAUDE_CONFIG_DIR"
    home = Path(os.environ[key])
    (home / "state").touch(exist_ok=False)  # Fail on accidentally shared client state.
    (out / "client").write_text(str(home))
    (out / "start").write_text(str(time.monotonic_ns()))
    deadline = time.monotonic() + 8
    def wait_for(condition):
        while not condition():
            assert time.monotonic() < deadline, "parallel task did not start"
            time.sleep(.01)
    wait_for(lambda: len(list(out.parent.glob("*/start"))) >= 3)
    if os.environ["PARALLEL_TEST"] == "interrupt":
        time.sleep(10)
    elif os.environ["PARALLEL_TEST"] == "timeout":
        if out.name == "q1":
            time.sleep(10)
    elif os.environ["PARALLEL_TEST"] == "fail":
        if out.name == "q1":
            sys.exit(1)
        wait_for(lambda: (out.parent / "q1/codex-status.json").exists())
    elif out.name in ("q2", "q3"):
        # A new task must start before the whole first group is finished.
        wait_for(lambda: (out.parent / "q4/start").exists())
    print(json.dumps(dict(type="task_marker", name=out.name)))
    (out / "end").write_text(str(time.monotonic_ns()))
if agent=="codex":
    assert 'approval_policy="never"' in args
    print(json.dumps(dict(type="turn.completed")))
else:
    assert "--verbose" in args and "stream-json" in args and "dontAsk" in args
    print(json.dumps(dict(type="assistant",message=dict(content=[
        dict(type="tool_use",id="a",name="Bash",input=dict(command="echo hello"))]))))
    print(json.dumps(dict(type="user",message=dict(content=[
        dict(type="tool_result",tool_use_id="a",content="hello from tool")]))))
    if os.getenv("TEST_RESULT") == "truncated":sys.exit(0)
    print(json.dumps(dict(type="result",session_id="test-id",subtype="success",
                          is_error=bool(os.getenv("TEST_RESULT")))))
for name in ["modified.gds", "report.lyrdb"]:
    (out / name).write_text("test")
'''


class LocalTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.task = self.home / "test task"
        self.out = self.home / "external run"
        self.task.mkdir()
        (self.task / "prompt.txt").write_text("test")
        self.plan = [("drc", self.task, self.out)]
        for agent in ("codex", "claude"):
            tool = self.home / agent
            tool.write_text(CLIENT)
            tool.chmod(0o700)
        env = patch.dict(os.environ, HOME=str(self.home), VLLM_API_KEY="local-secret",
                         PATH=str(self.home) + os.pathsep + os.environ["PATH"],
                         OPENAI_API_KEY="cloud-secret", ANTHROPIC_API_KEY="cloud-secret",
                         CLAUDE_CODE_OAUTH_TOKEN="cloud-secret", CODEX_API_KEY="cloud-secret")
        env.start()
        self.addCleanup(env.stop)

    def args(self, agent, *extra, interactive=False):
        with patch("sys.argv", ["runner", agent, str(self.out),
                                "--base-url", "http://localhost:9888/proxy/v1/", *extra]), \
                patch("task_queue.pending_tasks", return_value=(self.plan, 0)):
            return parse_queue("local", interactive=interactive, local=True)[0]

    def run_local(self, args, runner):
        names = ["other", "test/model"] if args.model else ["test/model"]
        body = io.BytesIO(json.dumps({"data": [{"id": name} for name in names]}).encode())
        with patch("self_hosted.urlopen", return_value=body) as query:
            code = self_hosted.local_session(args, self.plan, runner)
        request = query.call_args.args[0]
        self.assertEqual(request.full_url, "http://localhost:9888/proxy/v1/models")
        self.assertEqual(request.get_header("Authorization"), "Bearer local-secret")
        return code

    def test_batch(self):
        for agent in ("codex", "claude"):
            with self.subTest(agent=agent):
                self.out = self.home / ("run " + agent)
                self.plan = [("drc", self.task, self.out)]
                args = self.args(agent, *(["--allow-bash"] if agent == "claude" else []))
                self.assertEqual(self.run_local(args, run_codex.run_queue), 0)
                status = json.loads((self.out / f"{agent}-status.json").read_text())
                self.assertEqual(status["state"], "completed")
                self.assertEqual(status["model"], "test/model")
                self.assertNotIn("secret", json.dumps(status))
                self.assertTrue((self.out / f"trajectory-{agent}.jsonl").read_bytes())
                if agent == "claude":
                    self.assertIn("Bash", status["command"][status["command"].index("--allowedTools")+1])
                    log = (self.out / "trajectory-claude.log").read_text()
                    self.assertIn("echo hello", log)
                    self.assertIn("hello from tool", log)

    def parallel_jobs(self, agent, *extra):
        self.out = self.home / ("parallel " + agent)
        self.plan = []
        for i in range(1, 7):
            task = self.task / f"q{i}"
            task.mkdir(exist_ok=True)
            (task / "prompt.txt").write_text("test")
            self.plan.append(("drc", task, self.out / task.name))
        return self.args(agent, "--parallel", "3", "--model", "test/model", *extra)

    def test_parallel_limit_refill_and_model(self):
        for agent in ("codex", "claude"):
            with self.subTest(agent=agent), patch.dict(os.environ, PARALLEL_TEST="refill"):
                args = self.parallel_jobs(agent)
                self.assertEqual(self.run_local(args, run_codex.run_queue), 0)
                homes = set()
                events = []
                for _, task, out in self.plan:
                    status = json.loads((out / f"{agent}-status.json").read_text())
                    self.assertEqual(status["state"], "completed")
                    self.assertEqual(status["model"], "test/model")
                    self.assertEqual(status["task"], str(task))
                    raw = (out / f"trajectory-{agent}.jsonl").read_text()
                    self.assertEqual(json.loads(raw.splitlines()[0])["name"], task.name)
                    self.assertIn(str(task), (out / f"trajectory-{agent}.log").read_text())
                    homes.add((out / "client").read_text())
                    events.extend((int((out / name).read_text()), change)
                                  for name, change in (("start", 1), ("end", -1)))
                self.assertEqual(len(homes), len(self.plan))
                running = peak = 0
                for _, change in sorted(events):
                    running += change
                    peak = max(peak, running)
                self.assertEqual(peak, 3)

    def test_parallel_queue_continues_after_failures_and_timeouts(self):
        for agent, case, state in (("codex", "fail", "failed"), ("claude", "timeout", "timed_out")):
            with self.subTest(agent=agent), patch.dict(os.environ, PARALLEL_TEST=case):
                args = self.parallel_jobs(agent, "--timeout", "2")
                self.assertEqual(self.run_local(args, run_codex.run_queue), 1)
                statuses = {p.parent.name: json.loads(p.read_text())["state"]
                            for p in self.out.glob(f"*/{agent}-status.json")}
                self.assertEqual(statuses, {f"q{i}": state if i == 1 else "completed"
                                            for i in range(1, 7)})

    def test_parallel_interrupt(self):
        args = self.parallel_jobs("codex")

        def cancel(*args, **kwargs):
            deadline = time.monotonic() + 8
            while len(list(self.out.glob("*/start"))) < 3:
                self.assertLess(time.monotonic(), deadline)
                time.sleep(.01)
            raise KeyboardInterrupt

        with patch.dict(os.environ, PARALLEL_TEST="interrupt"), patch("run_codex.wait", cancel):
            with self.assertRaises(KeyboardInterrupt):
                self.run_local(args, run_codex.run_queue)
        statuses = [json.loads(p.read_text())["state"] for p in self.out.glob("*/codex-status.json")]
        self.assertEqual(statuses, ["interrupted"] * 3)
        self.assertFalse((self.out / "q4").exists())

    def test_numbered_runs_and_resume(self):
        rel = Path("drc_essential/L1/q1")
        (self.task / "drc" / rel).mkdir(parents=True)
        for agent, workers in (("codex", "3"), ("claude", "1")):
            root = self.out / agent / "gemma4"
            argv = ["runner", agent, str(root), "--runs", "3", "--parallel", workers,
                    "--base-url", "http://localhost:9888/proxy", "--model", "test/model"]
            with self.subTest(agent=agent), patch("sys.argv", argv), \
                    patch("task_queue.TASKS", self.task), patch.dict(os.environ, REPEAT_TEST="1"), \
                    patch("task_queue.discover_tasks", return_value=[("drc", rel)]):
                args, self.plan = parse_queue("test", local=True)
                self.assertEqual(self.run_local(args, run_codex.run_queue), 0)
                self.assertEqual(sorted(x.name for x in root.iterdir()), ["run1", "run2", "run3"])
                homes = set()
                for i in range(1, 4):
                    out = root / f"run{i}" / rel
                    homes.add((out / "client").read_text())
                    self.assertTrue((out / f"trajectory-{agent}.jsonl").is_file())
                    self.assertIn(str(out), (out / f"trajectory-{agent}.log").read_text())
                    status = json.loads((out / f"{agent}-status.json").read_text())
                    self.assertEqual(status["state"], "completed")
                self.assertEqual(len(homes), 3)
                self.assertEqual(parse_queue("test", local=True)[1], [])
                argv[argv.index("--runs") + 1] = "4"
                self.assertEqual([o for _, _, o in parse_queue("test", local=True)[1]],
                                 [root / "run4" / rel])

    def test_run_selection_and_limit(self):
        first = Path("drc_essential/L1/q1")
        second = Path("drc_essential/L1/q2")
        tasks = [("drc", first), ("drc", second), ("ppa", Path("ppa_multi/L2/q8"))]
        with patch("task_queue.discover_tasks", return_value=tasks):
            legacy, _ = pending_tasks(self.out, None, 1)
            self.assertEqual(legacy[0][2], self.out / first)
            numbered, _ = pending_tasks(self.out, None, 1, runs=1)
            self.assertEqual(numbered[0][2], self.out / "run1" / first)
            self.assertFalse(self.out.exists())
            existing = self.out / "run2" / first
            existing.mkdir(parents=True)
            (existing / "keep").touch()
            jobs, skipped = pending_tasks(self.out, "drc_essential", 1, runs=3)
            self.assertEqual(skipped, 1)
            self.assertEqual([out for _, _, out in jobs], [
                self.out / "run1" / first, self.out / "run2" / second, self.out / "run3" / first])
            (self.out / "run3").symlink_to(self.task, target_is_directory=True)
            with self.assertRaisesRegex(ValueError, "symlinked"):
                pending_tasks(self.out, None, None, runs=3)

    def test_parallel_count(self):
        self.assertEqual(self.args("codex").parallel, 1)
        for option in ("--parallel", "--runs", "--timeout"):
            for value in ("0", "-2", "1.5"):
                with self.assertRaises(SystemExit), patch("sys.stderr", io.StringIO()):
                    self.args("codex", option, value)

    def test_interactive_without_hook(self):
        for agent in ("codex", "claude"):
            with self.subTest(agent=agent):
                self.out = self.home / ("run " + agent)
                self.plan = [("drc", self.task, self.out)]
                args = self.args(agent, interactive=True)
                self.assertEqual(self.run_local(args, run_interactive.run_queue), 0)
                raw, = self.out.glob("trajectory-*.jsonl")
                self.assertIn(str(self.out), raw.with_suffix(".log").read_text())
                self.assertEqual(raw.stat().st_mode & 0o777, 0o600)

    def test_interrupted_or_error_response(self):
        for case in ("error", "truncated"):
            self.out = self.home / case
            self.plan = [("drc", self.task, self.out)]
            with patch.dict(os.environ, TEST_RESULT=case):
                self.assertEqual(self.run_local(self.args("claude"), run_codex.run_queue), 1)
            status = json.loads((self.out / "claude-status.json").read_text())
            self.assertEqual(status["state"], "failed")

    def test_bad_endpoint_and_model(self):
        for url in ("", "http://secret@localhost", "https://api.openai.com/v1", "foo"):
            with self.assertRaises(ValueError):
                self_hosted.server_root(url)
        for options in ([], ["--model", "missing"]):
            with patch("self_hosted.urlopen", return_value=io.BytesIO(
                    b'{"data":[{"id":"a"},{"id":"b"}]}')), self.assertRaises(ValueError):
                self_hosted.local_session(self.args("codex", *options), self.plan, run_codex.run_queue)
        with patch("self_hosted.urlopen", side_effect=OSError("offline")), self.assertRaises(ValueError):
            self_hosted.local_session(self.args("codex"), self.plan, run_codex.run_queue)
        self.assertFalse(self.out.exists())

    def test_access_scope(self):
        args = self.args("codex", "--ppa-full-access", "--model", "test/model")
        for kind in ("drc", "ppa"):
            cmd = self_hosted.local_command(args, kind, self.task, self.out, interactive=False)
            self.assertEqual(cmd.count("--sandbox"), 1)
            self.assertEqual("danger-full-access" in cmd, kind == "ppa")
        args = self.args("claude", "--model", "test/model")
        cmd = self_hosted.local_command(args, "drc", self.task, self.out, interactive=False)
        self.assertNotIn("Bash", cmd[cmd.index("--allowedTools")+1])


if __name__ == "__main__":
    unittest.main()
