"""Local predictor integration tests. No GPU, model weights, remote calls or ORFS."""
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from other_special_mcps import predictor
from other_special_mcps.predictor import server
from other_special_mcps.predictor.backends import q1fix10
from self_hosted import local_command
from task_queue import parse_queue, prompt

BRIEF = """Current effective_period: 319.69 ps
Target effective_period: <= 240.6 ps
- Keep power <= 0.00195 W (current: 0.00161 W)
- Keep area <= 304 um^2 (current: 293.163 um^2)
## Files in this directory
Target area: <= 99 um^2
"""
STUB = """
class Predictor:
    def __init__(self, root):
        self.calls = 0
    def predict(self, reference, candidates, targets):
        self.calls += 1
        return {'calls': self.calls, 'received_reference': reference.name, 'edits': candidates,
                'predictions': [{'index': i, 'delay': 210} for i in range(len(candidates))]}
"""


class Integration(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.base = Path(scratch.name).resolve()
        self.task = self.base / "task"
        self.task.mkdir()
        (self.task / "prompt.txt").write_text(BRIEF)
        self.out = self.base / "outputs with spaces"
        self.out.mkdir()
        self.guidance = self.base / "optional prompt.txt"
        self.guidance.write_text("Consider predict_ppa.\nVerify with a flow.\n")
        env = patch.dict(os.environ, POSTEDA_PREDICTOR_PYTHON=sys.executable)
        env.start()
        self.addCleanup(env.stop)

    def args(self, agent, *flags, interactive=False):
        with patch.object(sys, "argv", ["runner", agent, str(self.out), "--dry-run", *flags]), \
             patch("task_queue.pending_tasks", return_value=([], 0)), \
             contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return parse_queue("test", local=True, interactive=interactive)[0]

    def test_optional_on_both_clients(self):
        original = prompt(self.task, self.out)
        for agent in ("codex", "claude"):
            for interactive in (True, False):
                def command(kind, *flags):
                    args = self.args(agent, *flags, interactive=interactive)
                    return local_command(args, kind, self.task, self.out, interactive=interactive)
                baseline = command("ppa")
                self.assertEqual(baseline[-1], original)
                self.assertNotIn("predict_ppa", str(baseline))
                flags = ("--predictor", "q1fix10")
                enabled = command("ppa", *flags)
                self.assertEqual(enabled[-1], original)
                with_prompt = flags + ("--predictor-prompt", str(self.guidance))
                guided = command("ppa", *with_prompt)
                self.assertEqual(guided[-1], original + "\n\n" + self.guidance.read_text().strip())
                self.assertEqual(guided[:-1], enabled[:-1])
                self.assertEqual(command("drc", *with_prompt), command("drc"))
                self.assertEqual(command("ppa"), baseline)
                if agent == "codex":
                    self.assertTrue(any(v.startswith("mcp_servers.ppa=") for v in enabled))
                    self.assertIn("workspace-write", enabled)
                else:
                    mcp = json.loads(enabled[enabled.index("--mcp-config") + 1])["mcpServers"]["ppa"]
                    self.assertEqual(mcp["args"][-2:], [str(self.task), str(self.out)])
                    self.assertTrue(mcp["alwaysLoad"])
                    self.assertIn("--strict-mcp-config", enabled)
                    if not interactive:
                        rules = enabled[enabled.index("--allowedTools")+1].split(",")
                        self.assertIn("mcp__ppa__predict_ppa", rules)
                        self.assertNotIn("Bash", rules)
        self.assertEqual((self.task / "prompt.txt").read_text(), BRIEF)
        self.assertEqual(list(self.out.iterdir()), [])

    def test_invalid_options(self):
        for flags in [("--predictor", "absent"), ("--predictor", "../q1fix10"),
                      ("--predictor-prompt", str(self.guidance)),
                      ("--predictor", "q1fix10", "--predictor-prompt", str(self.base / "no"))]:
            with self.assertRaises(SystemExit):
                self.args("codex", *flags)

    def test_private_stdio_with_replaceable_backend(self):
        # Simulate a new adapter dropped into this checkout without a client change.
        d = self.base / "other_special_mcps/predictor"
        (d / "backends").mkdir(parents=True)
        for name in ("server.py", "__init__.py"):
            shutil.copy2(predictor.HERE / name, d / name)
        (d / "backends/sample.py").write_text(STUB)
        with patch.object(predictor, "HERE", d), patch.object(predictor, "BACKENDS", d / "backends"):
            args = self.args("claude", "--predictor", "sample")
            config = json.loads(predictor.client_options(args, self.task, self.out)[1])["mcpServers"]["ppa"]
        calls = [
            ("initialize", {"protocolVersion": "2025-06-18"}),
            ("notifications/initialized", {}), ("tools/list", {}), ("ping", {}),
            ("tools/call", {"name": "predict_ppa", "arguments": {"candidates": [{"sdc": {"period": "800"}}]}}),
            ("tools/call", {"name": "predict_ppa", "arguments": {"candidates": [], "reference": "orfs2"}}),
            ("tools/call", {"name": "predict_ppa", "arguments": {"candidates": [], "reference": "../x"}}),
            ("tools/call", {"name": "predict_ppa", "arguments": {"candidates": [], "targets": {}}}),
            ("tools/call", {"name": "predict_ppa", "arguments": {"candidates": []}}),
        ]
        messages = [dict(jsonrpc="2.0", method=k, params=p, **({} if i == 1 else {"id": i}))
                    for i, (k, p) in enumerate(calls)]
        run = subprocess.run([config["command"], *config["args"]], cwd=self.task, capture_output=True,
                             text=True, input="".join(json.dumps(m)+"\n" for m in messages), timeout=20)
        self.assertEqual(run.returncode, 0, run.stderr)
        replies = {x["id"]: x["result"] for x in map(json.loads, run.stdout.splitlines())}
        self.assertNotIn(1, replies)
        self.assertEqual(replies[2]["tools"][0]["name"], "predict_ppa")
        schema = replies[2]["tools"][0]["inputSchema"]["properties"]["candidates"]["items"]["properties"]
        self.assertEqual(schema["sdc"]["properties"]["period"]["type"], "number")
        for field in ("CORE_UTILIZATION", "PLACE_DENSITY"):
            self.assertIn("number", schema["config"]["properties"][field]["type"])
        description = replies[2]["tools"][0]["description"]
        self.assertIn("model estimates", description)
        self.assertIn("does not run EDA", description)
        self.assertIn("WORK_HOME", description)
        self.assertNotIn("Verify with a real flow", description)
        self.assertEqual(replies[3], {})
        one = json.loads(replies[4]["content"][0]["text"])
        self.assertEqual(one["backend"], "sample")
        self.assertEqual(one["edits"], [{"sdc": {"period": 800}}])
        self.assertEqual(one["targets"], {"power": .00195, "delay": 240.6, "area": 304})
        for i, expected in [(4, "initial"), (5, "orfs2"), (8, "initial")]:
            result = json.loads(replies[i]["content"][0]["text"])
            self.assertEqual(result["reference"], expected)
            self.assertEqual(result["received_reference"], expected)
        self.assertEqual(json.loads(replies[5]["content"][0]["text"])["calls"], 2)
        self.assertTrue(replies[6]["isError"] and replies[7]["isError"])
        log = [json.loads(l) for l in (self.out / "predictor.jsonl").read_text().splitlines()]
        self.assertEqual([v["error"] for v in log], [False, False, True, True, False])
        self.assertEqual(log[0]["arguments"]["candidates"][0]["sdc"]["period"], "800")

    def test_typed_edits_preserve_strings_and_nulls(self):
        edit = {"config": {"CORE_UTILIZATION": "35", "PLACE_DENSITY": "0.4", "ASAP7_USE_VT": "LVT",
                           "DIE_AREA": None, "CORE_MARGIN": ["0.1", 1, "2", ".5"],
                           "ABC_AREA": "0", "SWAP_ARITH_OPERATORS": ""},
                "sdc": {"period": "2.3e2", "output_delay": None, "input_delay": {
                    "value": "0.1", "mode": "ratio", "scope": "all", "edge": "both", "minmax": "both"}}}
        _, (parsed,) = server.validate({"candidates": [edit]})
        self.assertEqual(parsed["config"], {"CORE_UTILIZATION": 35, "PLACE_DENSITY": 0.4,
                         "ASAP7_USE_VT": "LVT", "DIE_AREA": None, "CORE_MARGIN": [0.1, 1, 2, 0.5],
                         "ABC_AREA": 0, "SWAP_ARITH_OPERATORS": ""})
        self.assertEqual(parsed["sdc"]["period"], 230)
        self.assertEqual(parsed["sdc"]["input_delay"]["value"], 0.1)
        self.assertIsNone(parsed["sdc"]["output_delay"])
        for bad in (True, None, "NaN", "1e999", "230 ps", "500+100", float("inf")):
            with self.subTest(bad=bad), self.assertRaises(predictor.InputError):
                server.validate({"candidates": [{"sdc": {"period": bad}}]})

    def test_reference_is_a_single_task_local_name(self):
        for name in (str(self.out), "nested/orfs2", "..", "", None):
            with self.subTest(name=name), self.assertRaises(predictor.InputError):
                server.validate({"reference": name, "candidates": []})

    def test_malformed_edits(self):
        for v in [[{}], [{"config": "x"}], [{"rtl": 1}], [{"sdc": {"period": 200}}] * 11]:
            with self.assertRaises(predictor.InputError):
                server.validate({"candidates": v})

    def test_redacted_label_matches_only_the_corresponding_configuration(self):
        mk = self.task / "config.mk"
        text = b"export DESIGN_NAME = gcd\nexport FLOW_VARIANT = base\n"
        mk.write_bytes(text)
        alias = next(iter(q1fix10.HINT_VARIANTS))
        h = hashlib.sha256(text.replace(b"base", alias.encode())).hexdigest()
        expected = {"src/design.v": "fixed", "config/config.mk": h}
        bank = {json.dumps(expected): {"top": "gcd"}}
        given = dict(expected)
        given["config/config.mk"] = hashlib.sha256(text).hexdigest()
        self.assertEqual(q1fix10.match_start(bank, given, mk, json.dumps), {"top": "gcd"})
        self.assertEqual(mk.read_bytes(), text)
        given["src/design.v"] = "changed"
        with self.assertRaises(predictor.InputError):
            q1fix10.match_start(bank, given, mk, json.dumps)

    def test_tool_rejects_incomplete_target_parsing(self):
        (self.task / "prompt.txt").write_text("Target area: <= 89 um^2\n- Keep power <= 5 mW")
        with self.assertRaises(predictor.InputError):
            server.targets(self.task)

    def test_uart_requires_matching_inputs_and_initial_reports(self):
        manifest = {"key": "known", "reports": {}}
        for name in q1fix10.REPORTS:
            path = self.task / name
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(name.encode())
            manifest["reports"][name] = hashlib.sha256(name.encode()).hexdigest()

        class Supplement:
            def register_uart(self):
                return manifest

        model = Supplement()
        q1fix10.register_uart(model, "known", self.task)
        with self.assertRaises(predictor.InputError):
            q1fix10.register_uart(object(), "known", self.task)
        with self.assertRaises(predictor.InputError):
            q1fix10.register_uart(model, "changed", self.task)
        (self.task / q1fix10.REPORTS[0]).write_text("changed")
        with self.assertRaises(predictor.InputError):
            q1fix10.register_uart(model, "known", self.task)
        # Later finishes supply their own reports, keeping the original input key.
        q1fix10.register_uart(model, "known", None)
        with self.assertRaises(predictor.InputError):
            q1fix10.register_uart(model, "changed", None)

    def test_later_reference_requires_matching_artifacts(self):
        for folder in ["config", "src"]:
            (self.out / folder).mkdir()
        mk = self.out / "config/design.mk"
        mk.write_text("export DESIGN_NAME = top\n")
        (self.out / "src/design.v").write_text("module top; endmodule")
        ref = server.Reference(self.task, self.out, "orfs2")
        dest = self.base / "tmp"
        with self.assertRaises(predictor.InputError):
            q1fix10.snapshot(ref, dest)
        for rel in [q1fix10.NETLIST, *q1fix10.REPORTS]:
            kind, name = rel.split("/")
            path = self.out / "orfs2" / kind / "asap7/top/base" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("data")
        q1fix10.snapshot(ref, dest)
        self.assertEqual((dest / q1fix10.NETLIST).read_text(), "data")
        os.utime(mk, (path.stat().st_mtime + 5,) * 2)
        with self.assertRaises(predictor.InputError):
            q1fix10.snapshot(ref, dest)
        (self.out / "src/linked").symlink_to(self.guidance)
        with self.assertRaises(predictor.InputError):
            q1fix10.files(self.out)


if __name__ == "__main__":
    unittest.main()
