"""Exercise the real filesystem boundary with disposable inputs and local tools."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from other_special_mcps import predictor
import orfs
from session_tools import IMAGE, docker_command
from task_workspace import copy_inputs, task_workspace


class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.base = Path(scratch.name)
        self.out = self.base / "external results/q1"
        self.task = self.base / "tasks/ppa/ppa_multi/L1/q1"
        self.task.mkdir(parents=True)
        (self.task / "prompt.txt").write_text("original")
        (self.task / "src").mkdir()
        (self.task / "src/test.v").write_text("test")
        self.cli = self.base / "codex"
        self.cli.write_text("#!/bin/sh\nexit 0\n")
        self.cli.chmod(0o700)
        env = patch.dict(os.environ, PATH=str(self.base) + ":" + os.environ["PATH"],
                         HOME=str(self.base), CODEX_HOME=str(self.base / "empty"))
        env.start()
        self.addCleanup(env.stop)
        self.args = SimpleNamespace(agent="codex", predictor=None, ppa_full_access=True)

    def test_committed_task_drops_edits_and_ignored_files(self):
        for args in (["init", "-q"], ["add", "tasks"], ["-c", "user.name=test",
                     "-c", "user.email=test@example.com", "commit", "-qm", "input"]):
            subprocess.run(["git", *args], cwd=self.base, check=True)
        (self.task / "prompt.txt").write_text("previous agent")
        (self.task / "src/extra.v").write_text("previous agent")
        dest = self.base / "copy"
        copy_inputs("ppa", self.task, dest)
        self.assertEqual((dest / "prompt.txt").read_text(), "original")
        self.assertFalse((dest / "src/extra.v").exists())

    def test_no_unrestricted_fallback_or_links(self):
        with patch("task_workspace.shutil.which", return_value=None), self.assertRaises(ValueError):
            with task_workspace(self.args, "drc", self.task, self.out):
                self.fail("launched without bwrap")
        (self.task / "src/link").symlink_to(self.base)
        with self.assertRaises(ValueError):
            copy_inputs("ppa", self.task, self.base / "copy")
        self.out.parent.mkdir()
        self.out.symlink_to(self.task)
        with self.assertRaises(ValueError):
            with task_workspace(self.args, "ppa", self.task, self.out):
                self.fail("mounted an input as an output")

    def test_refuse_sibling_tasks_and_nonempty_mounts(self):
        other = self.task.parent / "q2"
        bench = self.base / "benchmark/drc_bench"
        bench.mkdir(parents=True)
        self.out.mkdir(parents=True)
        (self.out / "existing").touch()
        for path in (other, bench / "run1", self.out):
            with self.subTest(path=path), self.assertRaises(ValueError):
                with task_workspace(self.args, "ppa", self.task, path):
                    self.fail("unexpected writable mount")
        self.assertFalse(other.exists())
        self.assertFalse((bench / "run1").exists())

    def test_real_filesystem_and_scoped_docker(self):
        docker = self.base / "docker"
        docker.write_text('#!/usr/bin/python3\nimport json,sys\nprint(json.dumps(sys.argv[1:]))\n')
        docker.chmod(0o700)
        for agent in ("claude", "codex"):
            self.args.agent = agent
            self.args.ppa_full_access = agent == "codex"
            self.check_agent_filesystem(agent)

    def check_agent_filesystem(self, agent):
        tool = self.base / agent
        tool.write_text("#!/bin/sh\nexit 0\n")
        tool.chmod(0o700)
        for kind in ("drc", "ppa"):
            self.out = self.base / "external results" / agent / kind
            with self.subTest(agent=agent, kind=kind), task_workspace(
                    self.args, kind, self.task, self.out) as (copy, env, prefix):
                def run(*cmd):
                    return subprocess.run([*prefix, *cmd], env=env, cwd=copy, timeout=10,
                                          text=True, capture_output=True)
                check = run("/bin/sh", "-ec", """
                    test ! -e "$1"
                    test ! -e "$1/prompt.txt"
                    if touch "$1/new-file" 2>/dev/null; then exit 21; fi
                    test ! -e /var/run/docker.sock
                    test ! -e /proc/1/root"$1"
                    test "$(cat prompt.txt)" = original
                    if echo invalid > prompt.txt 2>/dev/null; then exit 22; fi
                    if [ -d src ]; then
                        if touch src/extra.v 2>/dev/null; then exit 23; fi
                        if rm src/test.v 2>/dev/null; then exit 24; fi
                    fi
                    touch scratch "$2/answer"
                    ln -s "$1" "$2/link"
                    test ! -e "$2/link"
                """, "probe", str(self.task), str(self.out))
                self.assertEqual(check.returncode, 0, check.stderr)
                (self.out / "link").unlink()
                self.assertTrue((self.out / "answer").exists())
                if kind == "ppa":
                    blocked = run("docker", "run", "-v", f"{self.task}:/work", IMAGE, "true")
                    self.assertNotEqual(blocked.returncode, 0)
                    result = run("docker", "run", "--rm", "--name", "trial", "-v",
                                 f"{self.out}:/work", IMAGE, "true")
                    self.assertEqual(result.returncode, 0, result.stderr)
                    args = json.loads(result.stdout)
                    self.assertIn(f"{self.out}:/work", args)
                    self.assertIn("--network=none", args)
                    self.assertEqual(args[args.index(IMAGE):], orfs.orfs_command(["true"], name="trial"))
            self.assertFalse(copy.exists())
            self.assertFalse((self.task / "new-file").exists())
            self.assertEqual((self.task / "src/test.v").read_text(), "test")
            self.assertEqual((self.task / "prompt.txt").read_text(), "original")

    def test_openroad_limit_is_per_container(self):
        self.assertEqual(orfs.OPENROAD_TIMEOUT, 18000)
        log = self.base / "timeouts.log"
        for flags in ([], ["--detach"]):
            with self.subTest(flags=flags), patch.object(orfs, "OPENROAD_TIMEOUT", 0.1), \
                    patch.object(orfs, "TIMEOUT_LOG", str(log)):
                cmd = docker_command(["run", *flags, "--name", "flow", "-v", f"{self.out}:/work",
                                      IMAGE, "sleep", "10"], self.out, "session-")
                self.assertEqual("--detach" in cmd[:cmd.index(IMAGE)], bool(flags))
                # Run the in-container supervisor with an accelerated deadline.
                result = subprocess.run(cmd[cmd.index(IMAGE)+1:], capture_output=True, text=True, timeout=3)
                self.assertEqual(result.returncode, 124)
                self.assertIn(orfs.TIMEOUT_MESSAGE, result.stderr)
        self.assertEqual(log.read_text().count(orfs.TIMEOUT_MESSAGE), 2)
        cmd = orfs.orfs_command(["sh", "-c", 'echo "$1" && exit 7', "shell", "two words"])
        result = subprocess.run(cmd[1:], capture_output=True, text=True, timeout=3)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (7, "two words\n", ""))

    def test_reject_other_docker_permissions(self):
        run = ["run", "--rm", "--name", "flow", "-v", f"{self.out}:/work"]
        for extra in (["--privileged"], ["-v", "/:/other"], ["-u", "0:0"],
                      ["--network", "host"], ["--entrypoint", "sh"]):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                docker_command(run + extra + [IMAGE], self.out, "session-")
        with self.assertRaises(ValueError):
            docker_command(run + ["other/image"], self.out, "session-")
        self.assertEqual(docker_command(["stop", "flow"], self.out, "session-"),
                         ["docker", "stop", "session-flow"])
        self.assertIn("label=posteda.session=session-",
                      docker_command(["ps", "-q"], self.out, "session-"))

    def test_mcp_session(self):
        self.args.predictor = "q1fix10"
        self.args.predictor_python = sys.executable
        self.args.response_model = self.base
        with task_workspace(self.args, "ppa", self.task, self.out) as (copy, env, prefix):
            self.args.agent = "claude"
            options = predictor.client_options(self.args, copy, self.out, isolated=True)
            srv = json.loads(options[1])["mcpServers"]["ppa"]
            requests = [dict(jsonrpc="2.0", id=i, method="tools/list") for i in range(2)]
            result = subprocess.run([*prefix, srv["command"], *srv["args"]], cwd=copy, env=env,
                                    input="".join(json.dumps(r) + "\n" for r in requests),
                                    text=True, capture_output=True, timeout=10, check=True)
            replies = list(map(json.loads, result.stdout.splitlines()))
            self.assertEqual([r["id"] for r in replies], [0, 1])
            self.assertEqual(replies[0]["result"]["tools"][0]["name"], "predict_ppa")
