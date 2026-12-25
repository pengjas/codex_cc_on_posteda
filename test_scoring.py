"""Regression tests for final-design scoring, using the local benchmark and KLayout."""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading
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

    def check_single(self, out, status, rc, *extra):
        command = [sys.executable, "-B", str(Path(__file__).with_name("check_task.py")), out, *extra]
        run = subprocess.run(command, cwd=self.root, capture_output=True, text=True)
        self.assertEqual(run.returncode, rc, run.stdout + run.stderr)
        self.assertEqual(run.stdout.splitlines()[0].split()[-1], status)
        self.assertEqual((out / "single_check.log").read_text(), run.stdout)
        self.assertFalse((self.root / "ppa_summary.txt").exists())
        self.assertFalse((self.root / "final_summary_report.log").exists())

    def check_equiv(self, out, status, rc, *extra):
        self.check_single(out, status, rc, "--equiv-only", *extra)

    def test_parallel_ppa_scoring(self):
        results = self.root / "results"
        group = "ppa_multi/L1"
        for q in ("q1", "q2", "q10"):
            task = self.root / "benchmark/ppa_bench" / group / q
            task.mkdir(parents=True)
            (task / "info.json").write_text("{}")
            for run in ("run1", "run2"):
                (results / run / group / q).mkdir(parents=True)

        def report(workers, *options):
            # Each run has only three tasks, so five workers must span both runs.
            barrier = threading.Barrier(workers, timeout=10)
            lock = threading.Lock()
            seen = set()
            active = peak = 0

            def score(task, out):
                nonlocal active, peak
                with lock:
                    self.assertNotIn(out, seen)
                    seen.add(out)
                    active += 1
                    peak = max(peak, active)
                    first_wave = len(seen) <= workers
                if first_wave:
                    barrier.wait()
                with lock:
                    active -= 1
                return (0, 0.0, "fail") if task.name == "q2" else (1, 1.0, "success")

            with patch.object(score_ppa, "BENCH", self.root), \
                    patch.object(score_ppa, "score_output", side_effect=score), \
                    patch.object(sys, "argv", ["score_ppa.py", str(results), group, *options]), \
                    patch("builtins.print"):
                score_ppa.main()
            self.assertEqual(len(seen), 6)
            self.assertEqual(peak, workers)
            return (results / "ppa_summary.txt").read_text()

        with patch.dict(os.environ, PARALLEL="2"):
            serial = report(1, "--parallel", "1")
            self.assertEqual(report(2), serial)
            self.assertEqual(report(5, "--parallel", "5"), serial)
        self.assertEqual((results / "run2" / group / "q2/success.txt").read_text(), "0\n")

    def test_invalid_parallelism(self):
        for name, executable in (("score_drc.sh", "bash"), ("score_ppa.py", sys.executable)):
            for value in ("0", "-1", "1.5"):
                with self.subTest(name=name, value=value):
                    run = subprocess.run([executable, Path(__file__).with_name(name), self.root,
                                          "--parallel", value], text=True, capture_output=True)
                    self.assertEqual(run.returncode, 2)
                    self.assertIn("positive integer", run.stderr)

    def test_score_writes_do_not_follow_links(self):
        original = self.root / "original"
        original.write_text("unchanged")
        rel = Path("ppa_multi/L1/q1")
        run = self.root / "run1"
        out = run / rel
        out.mkdir(parents=True)
        for name in ("success.txt", "vrr.txt", "status.txt"):
            (out / name).symlink_to(original)
        with patch.object(score_ppa, "score_output", return_value=(1, 1, "success")):
            score_ppa.score_attempt(self.bench / "ppa_bench", run, 1, rel)
        self.assertEqual(original.read_text(), "unchanged")
        self.assertEqual((out / "success.txt").read_text(), "1\n")

    def test_ppa_mono_aggregate(self):
        results = self.root / "results"
        bench = self.root / "benchmark/ppa_bench"
        tasks = ("ppa_mono/area/L1/q1", "ppa_mono/power/L1/q1",
                 "ppa_mono/perf/L1/q1", "ppa_mono/perf/L2/q1", "ppa_multi/L1/q1")
        for rel in tasks:
            (bench / rel).mkdir(parents=True)
            (bench / rel / "info.json").write_text("{}")
            (results / "run1" / rel).mkdir(parents=True)
        (results / "run2").mkdir()  # Every missing output scores zero.

        def score(task, out):
            return (1, 1.0, "success") if "perf" in task.parts else (0, 0.5, "fail")

        def report(*groups):
            with patch.object(score_ppa, "BENCH", self.root), \
                    patch.object(score_ppa, "score_output", side_effect=score) as verify, \
                    patch.object(sys, "argv", ["score_ppa.py", str(results), *groups]), \
                    patch("builtins.print"):
                score_ppa.main()
            return (results / "ppa_summary.txt").read_text(), verify.call_count

        text, calls = report()
        self.assertEqual(calls, 5)
        self.assertRegex(text, r"ppa_mono +SR 0\.2500 \+/- 0\.2500 +VRR 0\.3750 \+/- 0\.3750 +\(4 tasks\)")
        self.assertRegex(text, r"overall +SR 0\.2000 .*\(5 tasks\)")
        self.assertRegex(text, r"ppa_mono/perf +SR 0\.5000")
        text, calls = report("ppa_mono", "ppa_mono/area")
        self.assertEqual(calls, 4)
        self.assertEqual(len(re.findall(r"ppa_mono +SR", text)), 1)
        self.assertRegex(text, r"ppa_mono +SR 0\.2500 .*\(4 tasks\)")
        self.assertNotIn("ppa_mono", report("ppa_multi")[0])

    def test_single_drc_scores_the_new_report(self):
        rel = "drc_essential/L1/q1"
        task = self.bench / "drc_bench" / rel
        out = self.root / "run3" / rel
        out.mkdir(parents=True)
        report = (task / "6_drc_count.rpt").read_text()
        clean = re.sub(r"<item>.*?</item>", "", report, flags=re.S)
        for name in ("report.lyrdb", "verified.lyrdb"):
            (out / name).write_text(clean)
        (out / "success.txt").write_text("1\n")
        (out / "info.json").write_text('{"final_errors_num": 0}')
        shutil.copyfile(task / "top_cell.gds", out / "modified.gds")
        self.check_single(out, "FAIL", 1)
        self.assertIn("Connectivity NA", (out / "single_check.log").read_text())
        self.assertIn("<item>", (out / "verified.lyrdb").read_text())
        self.assertEqual((out / "report.lyrdb").read_text(), clean)
        self.assertEqual(json.loads((out / "info.json").read_text())["final_errors_num"], 1)
        self.assertEqual((out / "success.txt").read_text(), "0\n")
        self.assertEqual(float((out / "err.txt").read_text()), 0.0)

        (out / "modified.gds").unlink()
        self.check_single(out, "ERROR", 2)
        self.assertFalse((out / "verified.lyrdb").exists())
        self.assertEqual((out / "success.txt").read_text(), "0\n")

    def test_float_netlist_must_match_before_scoring(self):
        rel = "ppa_multi/L2/q16"
        task = self.bench / "ppa_bench" / rel
        out = self.root / "run1" / rel
        for name in ("config", "src"):
            shutil.copytree(task / name, out / name)
        # Simulate the ORFS file layout and supply an empty cell library
        # for the behavioral stand-in. Both Icarus checks are real.
        docker = self.root / "docker"
        docker.write_text("""#!/bin/bash
set -eu
for arg in "$@"; do
    case "$arg" in *:/work:ro) work="${arg%:/work:ro}" ;; esac
done
if [ -z "${work:-}" ]; then
    echo '// no cells required'
    exit 0
fi
base=asap7/float_multi/base
mkdir -p "$work/orfs"/{reports,logs,results}/"$base"
printf 'core_clock period_min = 1.0\\nTotal 0 0 0 0.001 100.0%%\\n' > "$work/orfs/reports/$base/6_finish.rpt"
echo '{"finish__design__die__area": 1}' > "$work/orfs/logs/$base/6_report.json"
net="$work/orfs/results/$base/1_2_yosys.v"
case "$TEST_NET" in
    pass) cp "$work/src/float_multi.v" "$net" ;;
    wrong) echo 'module float_multi(input clk,rst, input [31:0] a,b, output [31:0] z); assign z=0; endmodule' > "$net" ;;
    missing) ;;
esac
""")
        docker.chmod(0o700)
        with patch.dict(os.environ, PATH=str(self.root) + os.pathsep + os.environ["PATH"]):
            for mode, status, rc, verdict in (("pass", "PASS", 0, "PASS"),
                                              ("wrong", "FAIL", 1, "FAIL_FUNCTIONAL"),
                                              ("missing", "ERROR", 2, "FAIL_INFRA")):
                with self.subTest(mode=mode):
                    os.environ["TEST_NET"] = mode
                    self.check_single(out, status, rc)
                    self.assertEqual((out / "equiv_status.txt").read_text().strip(), "PASS")
                    self.assertEqual((out / "netlist_status.txt").read_text().strip(), verdict)
                    self.assertEqual((out / "score_info.json").exists(), rc == 0)
                    self.assertEqual(float((out / "vrr.txt").read_text()), float(rc == 0))

    def test_single_ppa_reruns_even_after_a_pass(self):
        rel = "ppa_mono/perf/L1/q1"
        task = self.bench / "ppa_bench" / rel
        out = self.root / "run2" / rel
        for name in ("config", "src", "reports", "logs"):
            shutil.copytree(task / name, out / name)
        submitted = out / "reports/6_finish.rpt"
        submitted.write_text("core_clock period_min = 1.0")
        (out / "info.json").write_text('{"target_effective_period": 9999}')
        # Stand in only for Docker. Run the real simulator, extractor and scorer.
        docker = self.root / "docker"
        docker.write_text("""#!/bin/bash
set -eu
for arg in "$@"; do
    case "$arg" in *:/work:ro) work="${arg%:/work:ro}" ;; esac
done
test ! -e "$work/reports" && test ! -e "$work/logs" || exit 1
test -z "$(ls -A "$work/orfs")"
mkdir -p "$work/orfs"/{reports,logs}/asap7/gcd/gcd
echo "core_clock period_min = $TEST_PERIOD" > "$work/orfs/reports/asap7/gcd/gcd/6_finish.rpt"
echo '{"finish__design__die__area": 262.44}' > "$work/orfs/logs/asap7/gcd/gcd/6_report.json"
""")
        docker.chmod(0o700)
        with patch.dict(os.environ, PATH=str(self.root) + os.pathsep + os.environ["PATH"]):
            for period, status, rc in (("200", "PASS", 0), ("250", "FAIL", 1)):
                os.environ["TEST_PERIOD"] = period
                self.check_single(out, status, rc)
                self.assertIn("RTL PASS  500 events matched", (out / "single_check.log").read_text())
                info = json.loads((out / "score_info.json").read_text())
                self.assertNotIn("knob", info)
                self.assertNotIn("value", info)
                self.assertEqual(info["target_effective_period"], 225)
                self.assertEqual(info["final_effective_period"], float(period))
                self.assertEqual((out / "success.txt").read_text(), f"{1 - rc}\n")
            self.assertEqual(submitted.read_text(), "core_clock period_min = 1.0")
            os.environ["TEST_PERIOD"] = "unavailable"
            self.check_single(out, "ERROR", 2)
            self.assertEqual((out / "success.txt").read_text(), "0\n")
            docker.write_text("#!/bin/bash\nexit 1\n")
            self.check_single(out, "ERROR", 2)
            docker.write_text("#!/bin/bash\nexit 124\n")
            self.check_single(out, "ERROR", 2)
            self.assertIn("ORFS rerun timed out after 5 hours", (out / "single_check.log").read_text())
            self.assertFalse((out / "verified_6_finish.rpt").exists())
            self.assertFalse((out / "score_info.json").exists())
            self.assertEqual((out / "success.txt").read_text(), "0\n")

    def test_single_drc_check(self):
        rel = "drc_reasoning/L1/q1"
        task = self.bench / "drc_bench" / rel
        out = self.root / "run2" / rel
        out.mkdir(parents=True)
        (out / "success.txt").write_text("old score")
        self.check_equiv(out, "ERROR", 2)
        shutil.copyfile(task / "top_cell.gds", out / "modified.gds")
        self.check_equiv(out, "PASS", 0)
        shutil.copyfile(task.parent / "q6/top_cell.gds", out / "modified.gds")
        self.check_equiv(out, "FAIL", 1)
        self.assertEqual((out / "success.txt").read_text(), "old score")
        self.assertFalse((out / "verified.lyrdb").exists())

    @unittest.skipUnless(os.environ.get("POSTEDA_DRC_REGRESSION_RUN"),
                         "requires a run with the two known-equivalent layouts")
    def test_drc_connectivity_regressions(self):
        run = Path(os.environ["POSTEDA_DRC_REGRESSION_RUN"])
        for rel in ("drc_reasoning/L2/q4", "drc_reasoning/L3/q5"):
            with self.subTest(task=rel):
                out = self.root / "run1" / rel
                out.mkdir(parents=True)
                shutil.copyfile(run / rel / "modified.gds", out / "modified.gds")
                self.check_equiv(out, "PASS", 0)

    def test_single_geometry_only_check_with_custom_output(self):
        task = self.bench / "drc_bench/drc_essential/L1/q1"
        out = self.root / "custom result"
        out.mkdir()
        shutil.copyfile(task / "top_cell.gds", out / "modified.gds")
        self.check_equiv(out, "NA", 0, "--task", task)
        self.assertIn("geometry", (out / "single_check.log").read_text())

    def test_single_gcd_request_timing_and_mismatch(self):
        rel = "ppa_multi/L2/q8"
        task = self.bench / "ppa_bench" / rel
        out = self.root / "run1" / rel
        for name in ("config", "src"):
            shutil.copytree(task / name, out / name)
        # Observe the stimulus at the DUT pins through the actual benchmark
        # checker. A rising-edge driver can drop requests in rewritten RTL.
        rtl = out / "src/gcd.v"
        source = rtl.read_text().replace("endmodule", """
  always @(req_msg or req_val)
    if (!reset && clk) $fatal(1, "Request changed while clk was high");
endmodule""", 1)
        rtl.write_text(source)
        self.check_equiv(out, "PASS", 0)
        self.assertIn("500 events matched", (out / "single_check.log").read_text())

        # A real data mismatch must still stop the flow and explain the failure.
        original = "assign resp_msg        = dpath$resp_msg;"
        self.assertIn(original, source)
        rtl.write_text(source.replace(original, "assign resp_msg = 16'b0;"))
        self.check_single(out, "FAIL", 1)
        self.assertIn("RTL FAIL_FUNCTIONAL  event-stream mismatch", (out / "single_check.log").read_text())
        self.assertFalse((out / "orfs_rerun.log").exists())

    def test_single_ppa_check_needs_only_rtl(self):
        rel = "ppa_mono/perf/L2/q2"
        task = self.bench / "ppa_bench" / rel
        out = self.root / "run1" / rel
        shutil.copytree(task / "src", out / "src")
        (out / "equiv.log").write_text("previous batch check")
        self.check_equiv(out, "PASS", 0)
        tx = out / "src/uart_tx.v"
        tx.write_text(tx.read_text().replace("assign txd = txd_reg;", "assign txd = 1;"))
        self.check_equiv(out, "FAIL_FUNCTIONAL", 1)
        tx.write_text("invalid Verilog")
        self.check_equiv(out, "FAIL_BUILD_MOD", 1)
        self.assertEqual((out / "equiv.log").read_text(), "previous batch check")
        shutil.copytree(task / "config", out / "config")
        self.check_single(out, "FAIL", 1)
        self.assertIn("Submitted RTL failed to compile", (out / "single_check.log").read_text())
        self.assertFalse((out / "orfs_rerun.log").exists())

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
        run = subprocess.run(["bash", Path(__file__).with_name("score_drc.sh"), self.root,
                              "--parallel", "2", level], check=True,
                             env=dict(os.environ, TERM="xterm", PARALLEL="1"),
                             stdout=subprocess.PIPE, text=True)
        self.assertIn("Max parallel agents: 2", run.stdout)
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

    def test_rtl_check_uses_private_filesystem(self):
        task = self.bench / "ppa_bench/ppa_multi/L2/q8"
        work = self.root / "work"
        shutil.copytree(task / "src", work / "src")
        # A disposable marker outside the simulator's inputs must be invisible.
        marker = self.root / "host-marker"
        marker.touch()
        check = self.root / "eval/equiv/check_equiv.sh"
        check.parent.mkdir(parents=True)
        check.write_text(f"""set -e
test ! -e '{marker}'
test -f "$1/gcd.v"
test -f "$2/gcd.v"
test ! -w "$1/gcd.v"
test ! -w "$2/gcd.v"
touch scratch
echo 'PASS: isolated'
""")
        with patch.object(score_ppa, "BENCH", self.root):
            self.assertEqual(score_ppa.check_rtl(task, work, self.root), "PASS")
        self.assertFalse((self.root / "scratch").exists())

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
            for status in ("FAIL_FUNCTIONAL", "FAIL_BUILD_MOD"):
                with self.subTest(status=status):
                    if status == "FAIL_BUILD_MOD":
                        tx.write_text("invalid Verilog")
                    verdict = score_ppa.score_output(task, out)
                    self.assertEqual(verdict[:2], (0, 0.0))
                    if status == "FAIL_BUILD_MOD":
                        self.assertEqual(verdict[2], score_ppa.BUILD_FAILURE)
                    self.assertEqual((out / "equiv_status.txt").read_text().strip(), status)
            # Older checkers signalled a skip with a successful exit code.
            fake = self.root / "eval/equiv/check_equiv.sh"
            fake.parent.mkdir(parents=True)
            fake.write_text("echo 'SKIP: no TB'\n")
            with patch.object(score_ppa, "BENCH", self.root):
                self.assertEqual(score_ppa.score_output(task, out)[:2], (0, 0.0))
                self.assertEqual((out / "equiv_status.txt").read_text().strip(), "FAIL_INFRA")
                fake.write_text("echo FAIL_BUILD_ORIG\nexit 2\n")
                self.assertEqual(score_ppa.score_output(task, out)[2], "fail (RTL verification unavailable)")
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
