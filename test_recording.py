"""Exercise the recording hook with local transcripts, without contacting either agent."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


RECORDER = Path(__file__).resolve().with_name("posteda-record")


class RecordingTests(unittest.TestCase):
    def test_direct_launch_or_output_in_originals_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            checkout = root / "runner"
            checkout.mkdir()
            (checkout / "run_interactive.py").touch()
            for task in (checkout / "tasks/ppa/ppa_multi/L2/q1",
                         root / "reference/benchmark/drc_bench/drc_essential/L1/q1"):
                task.mkdir(parents=True)
                for agent in ("codex", "claude"):
                    for cwd, out in ((task, root / "result"), (root, task / "result")):
                        with self.subTest(agent=agent, task=task, cwd=cwd):
                            run = subprocess.run([sys.executable, RECORDER, agent, out], cwd=cwd,
                                                 env={"PATH": str(root)}, capture_output=True, text=True)
                            self.assertNotEqual(run.returncode, 0)
                            self.assertFalse(out.exists())

    def test_session_logs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out = root / "task output"
            out.mkdir()

            def save(name, records, tail=b""):
                src = root / (name + ".jsonl")
                raw = b"".join(json.dumps(row).encode() + b"\n" for row in records) + tail
                src.write_bytes(raw)
                subprocess.run([RECORDER, "--save"], cwd=root, check=True, text=True,
                               input=json.dumps({"transcript_path": str(src)}),
                               env=dict(os.environ, POSTEDA_RECORD_DIR=str(out)))
                copy = out / ("trajectory-" + src.name)
                self.assertEqual(copy.read_bytes(), raw)
                for path in (copy, copy.with_suffix(".log")):
                    self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                return copy.with_suffix(".log").read_text()

            codex = [
                {"type": "response_item", "payload": payload, "timestamp": "2026-12-18T10:00:00Z"}
                for payload in [
                    {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "test"}]},
                    {"type": "function_call", "name": "exec_command", "call_id": "a",
                     "arguments": json.dumps({"cmd": "echo hello"})},
                    {"type": "function_call_output", "call_id": "a", "output": "\x1b[32mhello\x1b[0m\nworld"},
                    {"type": "custom_tool_call", "name": "apply_patch", "call_id": "b", "input": "-old\n+new"},
                    {"type": "custom_tool_call_output", "call_id": "b", "output": "patched"},
                    {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "done"}]},
                ]
            ]
            log = save("rollout-1", codex)
            self.assertNotIn("\x1b", log)
            for text in ("USER\ntest", "TOOL exec_command a\ncmd: echo hello", "RESULT a\nhello\nworld",
                         "TOOL apply_patch b\n-old\n+new", "RESULT b\npatched", "ASSISTANT\ndone"):
                self.assertIn(text, log)

            claude = [
                {"type": "user", "message": {"content": "inspect"}},
                {"type": "assistant", "message": {"content": [
                    {"type": "tool_use", "name": "Read", "id": "x", "input": {"file_path": "input.txt"}}]}},
                {"type": "user", "message": {"content": [
                    {"type": "tool_result", "tool_use_id": "x", "is_error": True,
                     "content": [{"type": "text", "text": "missing file"}]}]}},
            ]
            partial = save("session-2", claude, b'{"incomplete"')
            self.assertIn("TOOL Read x\nfile_path: input.txt", partial)
            self.assertIn("ERROR x\nmissing file", partial)
            self.assertIn("line 4", partial)
            claude.append({"type": "assistant", "message": {"content": [{"type": "text", "text": "finished"}]}})
            resumed = save("session-2", claude)
            self.assertIn("ASSISTANT\nfinished", resumed)
            self.assertNotIn("line 4", resumed)
            self.assertEqual((out / "trajectory-rollout-1.log").read_text(), log)
            self.assertEqual(len(list(out.iterdir())), 4)
