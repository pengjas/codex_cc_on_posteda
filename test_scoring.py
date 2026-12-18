"""Regression tests for final-design scoring, using the local benchmark and KLayout."""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import build_tasks
import score_ppa


class FinalDesignTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.bench = score_ppa.BENCH / "benchmark"

    def test_drc_ignores_clean_report_and_previous_success(self):
        level = "drc_essential/L1"
        task = self.bench / "drc_bench" / level / "q1"
        report = (task / "6_drc_count.rpt").read_text()
        clean = re.sub(r"<item>.*?</item>", "", report, flags=re.S)
        self.assertNotEqual(clean, report)
        out = self.root / "run1" / level
        for q in ("q1", "q2"):
            (out / q).mkdir(parents=True)
            (out / q / "report.lyrdb").write_text(clean)
            (out / q / "success.txt").write_text("1\n")
        shutil.copyfile(task / "top_cell.gds", out / "q1/modified.gds")
        subprocess.run(["bash", str(Path(__file__).with_name("score_drc.sh")), str(self.root), level],
                       check=True, env=dict(os.environ, TERM="xterm"), stdout=subprocess.DEVNULL)
        self.assertIn("<item>", (out / "q1/verified.lyrdb").read_text())
        self.assertEqual((out / "q1/report.lyrdb").read_text(), clean)
        self.assertIn("missing", (out / "q2/status.txt").read_text())
        for q in ("q1", "q2"):
            self.assertEqual((out / q / "success.txt").read_text().strip(), "0")

    def test_ethmac_prompt_and_rerun_score_use_wishbone_clock(self):
        for q, period in (("q4", 487.44), ("q5", 497.44)):
            with self.subTest(q=q):
                task = self.bench / "ppa_bench/ppa_mono/perf/L1" / q
                self.assertIn("wb_clk_i", build_tasks.period_rule(task))
                out = self.root / q
                for name in ("config", "src"):
                    shutil.copytree(task / name, out / name)

                def finish(work, mk, design, log):
                    variant = build_tasks.mk_var(mk.read_text(), "FLOW_VARIANT")
                    for kind, file in (("reports", "6_finish.rpt"), ("logs", "6_report.json")):
                        folder = work / "orfs" / kind / "asap7" / design / variant
                        folder.mkdir(parents=True)
                        shutil.copyfile(task / kind / file, folder / file)
                    return 0

                with patch.object(score_ppa, "run_flow", side_effect=finish):
                    result = score_ppa.score_output(task, out)
                self.assertEqual(result, (0, 0.0, "fail (targets not met)"))
                info = json.loads((out / "score_info.json").read_text())
                self.assertEqual(info["final_effective_period"], period)

    def test_ppa_requires_completed_rtl_check(self):
        task = self.bench / "ppa_bench/ppa_mono/perf/L2/q2"
        out = self.root / "out"
        for name in ("config", "src"):
            shutil.copytree(task / name, out / name)
        # The original task selects the UART testbench even after a config edit.
        mk = next((out / "config").glob("*.mk"))
        mk.write_text(mk.read_text().replace("uart", "gcd"))
        tx = out / "src/uart_tx.v"
        tx.write_text(tx.read_text().replace("assign txd = txd_reg;", "assign txd = 1;"))
        with patch.object(score_ppa, "run_flow") as flow:
            for status in ("FAIL_FUNCTIONAL", "FAIL_INFRA"):
                with self.subTest(status=status):
                    if status == "FAIL_INFRA":
                        tx.write_text("invalid Verilog")
                    self.assertEqual(score_ppa.score_output(task, out)[:2], (0, 0.0))
                    self.assertEqual((out / "equiv_status.txt").read_text().strip(), status)
            # Older checkers signalled a skip with a successful exit code.
            fake = self.root / "eval/equiv/check_equiv.sh"
            fake.parent.mkdir(parents=True)
            fake.write_text("echo 'SKIP: no TB'\n")
            with patch.object(score_ppa, "BENCH", self.root):
                self.assertEqual(score_ppa.score_output(task, out)[:2], (0, 0.0))
                self.assertEqual((out / "equiv_status.txt").read_text().strip(), "FAIL_INFRA")
            flow.assert_not_called()

    def test_ppa_uses_only_fresh_reports(self):
        task = self.bench / "ppa_bench/ppa_mono/perf/L1/q1"
        out = self.root
        for name in ("config", "src", "reports", "logs"):
            shutil.copytree(task / name, out / name)
        original = (out / "reports/6_finish.rpt").read_bytes()

        # Stand in for the expensive Docker run. Keep the actual RTL and metric checks.
        def finish(work, mk, design, log):
            self.assertEqual(design, "gcd")
            self.assertEqual(mk.read_bytes(), (out / "config/gcd.mk").read_bytes())
            self.assertFalse((work / "reports").exists())
            self.assertFalse((work / "orfs").exists())
            for kind, filename, data in [
                ("reports", "6_finish.rpt", "core_clock period_min = 200.0"),
                ("logs", "6_report.json", '{"finish__design__die__area": 262.44}'),
            ]:
                folder = work / "orfs" / kind / "asap7/gcd/gcd"
                folder.mkdir(parents=True)
                (folder / filename).write_text(data)
            return 0

        with patch.object(score_ppa, "run_flow", side_effect=finish):
            self.assertEqual(score_ppa.score_output(task, out)[:2], (1, 1.0))
        self.assertEqual(json.loads((out / "score_info.json").read_text())["final_period_min"], 200)
        self.assertEqual((out / "reports/6_finish.rpt").read_bytes(), original)
        for rc in (1, 0):  # failed process, then process without final reports
            with patch.object(score_ppa, "run_flow", return_value=rc):
                self.assertEqual(score_ppa.score_output(task, out)[:2], (0, 0.0))
            self.assertFalse((out / "verified_6_finish.rpt").exists())


if __name__ == "__main__":
    unittest.main()
