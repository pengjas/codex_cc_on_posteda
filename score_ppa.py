#!/usr/bin/env python3
"""Rerun ORFS on submitted designs and score the fresh reports with PostEDA-Bench.

    python3 score_ppa.py RESULTS_DIR [--parallel N] [TASK_GROUP ...]

RESULTS_DIR holds run1/, run2/, ... and each run holds one output folder per task,
at the task's path under tasks/ppa, e.g. RESULTS_DIR/run1/ppa_mono/perf/L1/q1/ with
config/ and src/. Submitted reports and logs are ignored. The default groups are
ppa_multi, ppa_mono/area, ppa_mono/power and ppa_mono/perf. A task without an
output folder counts as a failure.

For each output:
  1. RTL check: eval/equiv/check_equiv.sh compares the output's src/ with the task's.
     Only a completed, passing RTL check permits the flow to run.
  2. Run ORFS finish in a fresh Docker workspace. Check the synthesized
     float_multi netlist for multiplier tasks. Collect metrics from its
     reports/6_finish.rpt and logs/6_report.json
     (eval/ppa_metric_collection.py), against the targets in the task's info.json.
  3. Success and VRR (eval/ppa_score.py).

Writes orfs_rerun.log, verified_6_finish.rpt, verified_6_report.json,
status.txt, success.txt, vrr.txt, equiv_status.txt, equiv.log, verifier.log
and score_info.json into each output folder, and RESULTS_DIR/ppa_summary.txt with
SR and VRR (mean +/- population std across runs) per level, task group and overall.
The ppa_mono row pools all selected area, power and performance tasks equally.
Set POSTEDA_BENCH to the benchmark checkout (default: posteda-bench two folders up).
"""
import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

from build_tasks import mk_var
from create_output_dirs import validate_output
from orfs import IMAGE, orfs_command
from task_workspace import filesystem

HERE = Path(__file__).resolve().parent
BENCH = Path(os.environ.get("POSTEDA_BENCH", HERE.parents[1] / "posteda-bench")).resolve()
FUNCTIONAL_FAILURE = "fail (functional equivalence)"
NETLIST_FAILURE = "fail (synthesized multiplier mismatch)"
BUILD_FAILURE = "fail (submitted RTL failed to compile)"
TARGET_FAILURE = "fail (targets not met)"
DEFAULT_GROUPS = ["ppa_multi", "ppa_mono/area", "ppa_mono/power", "ppa_mono/perf"]


def natural(p):
    return [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", str(p))]


def run_flow(work, mk, design, log):
    """Mirror the prompt. Only the empty flow output directory is writable."""
    for parent, target in (("asap7", "config"), ("src", "src")):
        folder = work / "designs" / parent
        folder.mkdir(parents=True)
        (folder / design).symlink_to("../../" + target)
    (work / "orfs").mkdir()
    flow = [
        "bash", "-c",
        'source /OpenROAD-flow-scripts/env.sh >/dev/null && '
        'cd /OpenROAD-flow-scripts/flow && '
        'make DESIGN_CONFIG="/work/config/$1" DESIGN_HOME=/work/designs WORK_HOME=/work/orfs finish',
        "score_ppa", mk.name,
    ]
    return subprocess.run([
        "docker", "run", "--rm", "--pull=never", "--network=none",
        "-u", f"{os.getuid()}:{os.getgid()}",
        "-v", f"{work}:/work:ro", "-v", f"{work}/orfs:/work/orfs",
        *orfs_command(flow),
    ], stdout=log, stderr=subprocess.STDOUT).returncode


def score_output(task, out):
    """Score one snapshot of config/ and src/. Never reuse an earlier flow."""
    validate_output(out, task)
    for name in ("verified_6_finish.rpt", "verified_6_report.json", "score_info.json",
                 "netlist.log", "netlist_status.txt", "verifier.log", "equiv.log", "orfs_rerun.log", "equiv_status.txt"):
        (out / name).unlink(missing_ok=True)
    with tempfile.TemporaryDirectory(prefix="score_ppa_") as tmp:
        try:
            return score_snapshot(task, out, Path(tmp).resolve())
        except (OSError, ValueError) as exc:
            return 0, 0.0, f"fail (verification error: {exc})"


def snapshot_inputs(out, work, names):
    """Copy the requested submission directories, returning a validation error if any."""
    for name in names:
        src = out / name
        if not src.is_dir() or not any(src.iterdir()):
            return f"missing or empty {name}"
        if src.is_symlink() or any(p.is_symlink() for p in src.rglob("*")):
            return f"symlink in {name}"
        shutil.copytree(src, work / name)
    return None


def check_rtl(task, work, out):
    """Check the RTL snapshot without starting ORFS or computing PPA metrics."""
    # Select the benchmark's testbench, even if the submitted config changed.
    original = next((task / "config").glob("*.mk"), None)
    name = mk_var(original.read_text(), "DESIGN_NAME") if original else None
    check = BENCH / "eval" / "equiv" / "check_equiv.sh"
    equiv = "FAIL_INFRA"
    with open(out / "equiv.log", "w+") as log:
        if name and check.is_file():
            # HDL simulation executes submitted code. Keep all checkout paths
            # outside its filesystem and allow writes only to disposable storage.
            cmd = [*filesystem(), "--unshare-net", "--clearenv",
                   "--setenv", "PATH", "/usr/local/bin:/usr/bin:/bin",
                   "--setenv", "HOME", "/tmp", "--chdir", "/tmp",
                   "--ro-bind", check.parent, "/checker",
                   "--ro-bind", task / "src", "/reference",
                   "--ro-bind", work / "src", "/candidate",
                   "--", "bash", "/checker/check_equiv.sh", "/reference", "/candidate", name]
            rc = subprocess.run(cmd, cwd=work.parent, stdout=log, stderr=subprocess.STDOUT).returncode
            # Older benchmark versions also returned zero when skipping a design.
            log.seek(0)
            if rc == 0 and any(line.startswith("PASS:") for line in log):
                equiv = "PASS"
            elif rc == 1:
                equiv = "FAIL_FUNCTIONAL"
            elif rc == 2 and log.readline().strip() == "FAIL_BUILD_MOD":
                # The checker also returns 2 for failures building the reference.
                equiv = "FAIL_BUILD_MOD"
        else:
            print("Missing DESIGN_NAME or RTL checker", file=log)
    (out / "equiv_status.txt").write_text(equiv + "\n")
    return equiv


def check_netlist(task, netlist, out):
    """Check the fresh synthesis result before using any PPA measurements."""
    status = "FAIL_INFRA"
    check = BENCH / "eval/equiv/check_float_netlist.sh"
    with open(out / "netlist.log", "w+") as log:
        if netlist.resolve() != netlist or not netlist.is_file() or not netlist.stat().st_size:
            print("Missing or invalid synthesized multiplier netlist", file=log)
        elif not check.is_file():
            print("Missing benchmark netlist checker", file=log)
        else:
            rc = subprocess.run(["bash", check, task / "src", netlist, IMAGE],
                                cwd=netlist.parent, stdout=log, stderr=subprocess.STDOUT).returncode
            log.seek(0)
            if rc == 0 and any(line.startswith("PASS:") for line in log):
                status = "PASS"
            elif rc == 1:
                status = "FAIL_FUNCTIONAL"
    (out / "netlist_status.txt").write_text(status + "\n")
    return status


def score_snapshot(task, out, tmp):
    work = tmp / "work"
    error = snapshot_inputs(out, work, ("config", "src"))
    if error:
        return 0, 0.0, f"fail ({error})"

    # Prefer the original entry point if the agent added include files.
    original = next((task / "config").glob("*.mk"))
    mk = work / "config" / original.name
    if not mk.is_file():
        candidates = list((work / "config").glob("*.mk"))
        if len(candidates) != 1:
            return 0, 0.0, "fail (missing or ambiguous configuration)"
        mk = candidates[0]
    text = mk.read_text()
    design = mk_var(text, "DESIGN_NICKNAME") or mk_var(text, "DESIGN_NAME")
    variant = mk_var(text, "FLOW_VARIANT") or "base"
    if not all(v and re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", v) for v in (design, variant)):
        return 0, 0.0, "fail (invalid design or variant)"

    equiv = check_rtl(task, work, out)
    if equiv == "FAIL_FUNCTIONAL":
        return 0, 0.0, FUNCTIONAL_FAILURE
    if equiv == "FAIL_BUILD_MOD":
        return 0, 0.0, BUILD_FAILURE
    if equiv != "PASS":
        return 0, 0.0, "fail (RTL verification unavailable)"

    with open(out / "orfs_rerun.log", "w") as log:
        rc = run_flow(work, mk, design, log)
        if rc == 124:
            return 0, 0.0, "fail (ORFS rerun timed out after 5 hours)"
        if rc != 0:
            return 0, 0.0, "fail (ORFS rerun failed)"
    # The original design selects the check even if the submission renamed it.
    if mk_var(original.read_text(), "DESIGN_NAME") == "float_multi":
        netlist = work / "orfs/results/asap7" / design / variant / "1_2_yosys.v"
        status = check_netlist(task, netlist, out)
        if status == "FAIL_FUNCTIONAL":
            return 0, 0.0, NETLIST_FAILURE
        if status != "PASS":
            return 0, 0.0, "fail (netlist verification unavailable)"
    for kind, file in (("reports", "6_finish.rpt"), ("logs", "6_report.json")):
        fresh = work / "orfs" / kind / "asap7" / design / variant / file
        if not fresh.is_file() or not fresh.stat().st_size or fresh.resolve() != fresh:
            return 0, 0.0, f"fail (missing or invalid rerun {file})"
        (tmp / kind).mkdir()
        shutil.copyfile(fresh, tmp / kind / file)
        shutil.copyfile(fresh, out / ("verified_" + file))

    # Keep only scoring inputs. Never carry old measurements or solution hints
    # from the benchmark metadata into the verified result.
    original_info = json.loads((task / "info.json").read_text())
    inputs = {k: v for k, v in original_info.items()
              if k.startswith(("initial_", "init_", "target_")) or k == "effective_period_clock"}
    (tmp / "info.json").write_text(json.dumps(inputs))
    with open(out / "verifier.log", "w") as log:
        collect = subprocess.run([sys.executable, str(BENCH / "eval" / "ppa_metric_collection.py")],
                                 cwd=tmp, stdout=log, stderr=subprocess.STDOUT)
        if collect.returncode:
            return 0, 0.0, "fail (metric collection failed)"
        shutil.copyfile(tmp / "info.json", out / "score_info.json")
        measured = json.loads((tmp / "info.json").read_text())
        for key in ("effective_period", "power", "area"):
            if inputs.get("target_" + key) is not None:
                value = measured.get("final_" + key)
                if not isinstance(value, (int, float)) or not math.isfinite(value):
                    return 0, 0.0, f"fail (missing or invalid {key} measurement)"
        res = subprocess.run([sys.executable, str(BENCH / "eval" / "ppa_score.py"), str(tmp / "info.json")],
                             cwd=tmp, stdout=subprocess.PIPE, stderr=log, text=True)
    if res.returncode:
        return 0, 0.0, "fail (metric scoring failed)"
    success, vrr = res.stdout.split()
    return int(success), float(vrr), "success" if success == "1" else TARGET_FAILURE


def mean_std(values):
    if not values:
        return 0.0, 0.0
    m = sum(values) / len(values)
    return m, math.sqrt(sum((v - m) ** 2 for v in values) / len(values))


def stats(results, tasks, num_runs):
    """Weight each task equally within a run, then summarize across runs."""
    sr, vrr = [], []
    for i in range(1, num_runs + 1):
        vals = [results[i, rel] for rel in tasks]
        sr.append(sum(s for s, _ in vals) / len(vals))
        vrr.append(sum(v for _, v in vals) / len(vals))
    (srm, srs), (vm, vs) = mean_std(sr), mean_std(vrr)
    return f"SR {srm:.4f} +/- {srs:.4f}   VRR {vm:.4f} +/- {vs:.4f}   ({len(tasks)} tasks)"


def score_attempt(bench_root, run, i, rel):
    out = run / rel
    if not out.is_dir():
        return 0, 0.0, "fail (no output folder)"
    print(f"Verifying run{i}  {rel}", flush=True)
    success, vrr, status = score_output(bench_root / rel, out)
    # Replace prior scores without writing through links in an agent's output.
    for name, value in (("success.txt", success), ("vrr.txt", vrr),
                        ("status.txt", f"{rel}/run{i}: {status}")):
        path = out / name
        path.unlink(missing_ok=True)
        with path.open("x") as stream:
            stream.write(f"{value}\n")
    return success, vrr, status


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("results_dir", type=Path)
    parser.add_argument("groups", nargs="*", metavar="TASK_GROUP")
    parser.add_argument("--parallel", metavar="N", default=os.environ.get("PARALLEL") or "1",
                        help="Maximum concurrent scoring jobs across all runs (overrides PARALLEL, default 1)")
    args = parser.parse_intermixed_args()
    if not re.fullmatch(r"[1-9][0-9]*", args.parallel):
        parser.error("--parallel or PARALLEL must be a positive integer")
    res = args.results_dir.resolve()
    try:
        validate_output(res)
    except ValueError as exc:
        parser.error(str(exc))
    groups = args.groups or DEFAULT_GROUPS
    bench_root = BENCH / "benchmark" / "ppa_bench"
    if not bench_root.is_dir():
        sys.exit(f"No PostEDA-Bench checkout at {BENCH} (set POSTEDA_BENCH)")
    runs = []
    while (res / f"run{len(runs) + 1}").is_dir():
        runs.append(res / f"run{len(runs) + 1}")
    if not runs:
        sys.exit(f"No run1/ folder in {res}")

    by_group = {}
    for g in groups:
        by_group[g] = sorted((p.relative_to(bench_root) for p in (bench_root / g).rglob("q*")
                              if (p / "info.json").is_file()), key=natural)
        if not by_group[g]:
            sys.exit(f"No tasks in group {g}")
    # Overlapping group filters must not rerun a design or double-count its score.
    tasks = list(dict.fromkeys(rel for group in by_group.values() for rel in group))
    mono = [rel for rel in tasks if rel.parts[0] == "ppa_mono"]
    if mono:
        by_group["ppa_mono"] = mono

    results = {}   # (run index, rel) -> (success, vrr)
    lines = {}
    # Each attempt owns its output directory and a separate verification workspace.
    # Report progress as jobs finish, but save attempts in submission order.
    with ThreadPoolExecutor(max_workers=int(args.parallel)) as pool:
        jobs = {pool.submit(score_attempt, bench_root, run, i, rel): (i, rel)
                for i, run in enumerate(runs, 1) for rel in tasks}
        try:
            for job in as_completed(jobs):
                i, rel = jobs[job]
                success, vrr, status = job.result()
                results[i, rel] = success, vrr
                lines[i, rel] = f"run{i}  {rel}: {status} (vrr {vrr:.4f})"
                print(lines[i, rel], flush=True)
        finally:
            for job in jobs:
                job.cancel()

    summary = [f"PPA results in {res}: {len(runs)} run(s), {len(tasks)} tasks per run", ""]
    summary.append("Per level:")
    for level in sorted({rel.parent for rel in tasks}, key=natural):
        selected = [rel for rel in tasks if rel.parent == level]
        summary.append(f"  {str(level):22s} {stats(results, selected, len(runs))}")
    summary.append("Per task group:")
    for g, selected in by_group.items():
        summary.append(f"  {g:22s} {stats(results, selected, len(runs))}")
    summary.append(f"  {'overall':22s} {stats(results, tasks, len(runs))}")
    summary += ["", "Attempts:"] + ["  " + lines[key] for key in jobs.values()]
    report = res / "ppa_summary.txt"
    report.unlink(missing_ok=True)
    with report.open("x") as stream:
        stream.write("\n".join(summary) + "\n")
    print("\n" + "\n".join(summary[:summary.index("Attempts:") - 1]))
    print(f"\nSummary: {res / 'ppa_summary.txt'}")


if __name__ == "__main__":
    main()
