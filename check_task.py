#!/usr/bin/env python3
"""Re-evaluate one DRC or PPA submission from scratch without aggregation."""
import argparse
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

from score_ppa import (BENCH, BUILD_FAILURE, FUNCTIONAL_FAILURE, NETLIST_FAILURE,
                       TARGET_FAILURE, check_rtl, score_output, snapshot_inputs)


TASK = re.compile(r"(?:^|/)((?:drc_essential|drc_reasoning|ppa_multi|ppa_mono/(?:area|power|perf))"
                  r"/L[0-9]+/q[0-9]+)$")


def snapshot_layout(task, out, tmp):
    golden = task / "top_cell.gds"
    if not golden.is_file():
        raise ValueError(f"Missing reference layout: {golden}")
    submitted = out / "modified.gds"
    if submitted.is_symlink() or not submitted.is_file() or not submitted.stat().st_size:
        raise ValueError(f"Missing, empty or symlinked layout: {submitted}")
    shutil.copyfile(submitted, tmp / "modified.gds")


def check_drc(task, rel, tmp):
    # Match the benchmark's score_attempt policy for circuit-free reference layouts.
    allow_na = re.fullmatch(r"drc_essential/L1/q(?:[1-9]|1[0-9]|20)", rel)
    report = tmp / "lvl.json"
    command = [sys.executable, "-I", str(BENCH / "eval/connectivity_gate.py"),
               "--golden", str(task / "top_cell.gds"), "--modified", str(tmp / "modified.gds"),
               "--task-dir", str(task), "--out-json", str(report),
               "--status-file", str(tmp / "lvl_status.txt"), "--quiet"]
    if allow_na:
        command.append("--allow-na")
    run = subprocess.run(command, cwd=tmp, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    (tmp / "connectivity_gate.log").write_text(run.stdout)
    if not report.is_file():
        return "ERROR", run.stdout or "No connectivity verdict produced."
    result = json.loads(report.read_text())
    status = result["lvl_status"]
    expected = {"PASS": 0, "FAIL": 1, "ERROR": 2, "INDETERMINATE": 2}
    if allow_na:
        expected["NA"] = 4
    if expected.get(status) != run.returncode or result["exit_code"] != run.returncode:
        return "ERROR", "Connectivity verdict and exit code disagree."
    return status, result["reason"]


def check_ppa(task, out, tmp):
    work = tmp / "work"
    error = snapshot_inputs(out, work, ("src",))
    if error:
        raise ValueError(error)
    status = check_rtl(task, work, tmp)
    return status, (tmp / "equiv.log").read_text(errors="replace")


def evaluate_drc(task, rel, out, tmp):
    snapshot_layout(task, out, tmp)
    rerun = Path(__file__).resolve().with_name("rerun_drc.sh")
    if subprocess.run(["bash", rerun, BENCH, task, tmp], cwd=tmp).returncode:
        (tmp / "report.lyrdb").unlink(missing_ok=True)
        return "ERROR", "KLayout rerun failed. See drc_rerun.log.", 0.0

    # The gate and error counter must see the very same snapshot.
    status, reason = check_drc(task, rel, tmp)
    gate = f"Connectivity {status}  {reason}"
    if status not in ("PASS", "NA"):
        return status, gate, 0.0

    initial = json.loads((task / "info.json").read_text())["init_errors_num"]
    # Start without a final count. A missing count must never mean a clean layout.
    (tmp / "info.json").write_text(json.dumps({"init_errors_num": initial}))
    verifier = BENCH / "eval/drc_error_collection_eval.py"
    with (tmp / "verifier.log").open("w") as log:
        run = subprocess.run(["klayout", "-b", "-r", verifier], cwd=tmp,
                             stdout=log, stderr=subprocess.STDOUT)
    if run.returncode or re.search(r"^ERROR:", (tmp / "verifier.log").read_text(errors="replace"), re.M):
        return "ERROR", gate + "\nDRC error counting failed. See verifier.log.", 0.0
    final = json.loads((tmp / "info.json").read_text()).get("final_errors_num")
    if type(final) is not int or final < 0:
        raise ValueError("Invalid DRC error count")
    # Match eval_drc_sr.sh's four-decimal truncation.
    err = float(final == 0)
    if initial > 0:
        err = max(0, (initial - final) * 10000 // initial) / 10000
    return ("PASS" if final == 0 else "FAIL"), f"{gate}\nDRC errors {initial} -> {final}", err


def evaluate_ppa(task, out):
    success, vrr, reason = score_output(task, out)
    detail = []
    if (out / "equiv_status.txt").is_file():
        rtl = "RTL " + (out / "equiv_status.txt").read_text().strip()
        # Include the checker's event count or mismatch in the one-task verdict.
        with (out / "equiv.log").open(errors="replace") as log:
            summary = log.readline().strip()
        if summary.startswith(("PASS: ", "FAIL: ")):
            rtl += "  " + summary.split(": ", 1)[1]
        detail.append(rtl)
    if (out / "netlist_status.txt").is_file():
        verdict = (out / "netlist_status.txt").read_text().strip()
        detail.append(f"Synthesized netlist {verdict}" + ("" if verdict == "PASS" else "  See netlist.log."))
    if (out / "score_info.json").is_file():
        info = json.loads((out / "score_info.json").read_text())
        for key, label in (("effective_period", "Period (ps)"), ("power", "Power (W)"),
                           ("area", "Die area (um^2)")):
            target = info.get("target_" + key)
            if target is not None:
                actual = info.get("final_" + key)
                detail.append(f"{label}  {actual}  target <= {target}")
    if success:
        status = "PASS"
    elif reason in (FUNCTIONAL_FAILURE, BUILD_FAILURE, NETLIST_FAILURE, TARGET_FAILURE):
        status = "FAIL"
        if reason == BUILD_FAILURE:
            detail.append("Submitted RTL failed to compile. See equiv.log.")
    else:
        status = "ERROR"
        detail.append(reason)
    return status, "\n".join(detail), vrr


def evaluate(task, rel, kind, out, tmp):
    drc = kind == "drc"
    metric = "err" if drc else "vrr"
    # Clear stale verdicts before launching a possibly long or interrupted flow.
    for name in ("success.txt", "status.txt", metric + ".txt"):
        (out / name).unlink(missing_ok=True)
    artifacts = ("lvl.json", "lvl_status.txt", "connectivity_gate.log", "drc_rerun.log",
                 "verifier.log", "verified.lyrdb", "info.json") if drc else ()
    for name in artifacts:
        (out / name).unlink(missing_ok=True)
    try:
        if drc:
            status, detail, rate = evaluate_drc(task, rel, out, tmp)
        else:
            status, detail, rate = evaluate_ppa(task, out)
    except (OSError, ValueError, KeyError) as exc:
        status, detail, rate = "ERROR", str(exc), 0.0
    for name in artifacts:
        src = tmp / ("report.lyrdb" if name == "verified.lyrdb" else name)
        if src.is_file():
            shutil.copyfile(src, out / name)
    (out / "status.txt").write_text(f"{rel}  {status}\n")
    (out / (metric + ".txt")).write_text(f"{rate}\n")
    (out / "success.txt").write_text(f"{int(status == 'PASS')}\n")
    return status, f"{detail}\n{metric.upper()} {rate:.4f}"


def main():
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog="Uses POSTEDA_BENCH for the reference checkout. Exit 0 for PASS or geometry-only "
               "NA, 1 for a rejected design and 2 for errors or an inconclusive check.",
    )
    parser.add_argument("output", type=Path, help="One task's output directory")
    parser.add_argument("--task", type=Path, help="Original task path if the output has a custom name")
    parser.add_argument("--equiv-only", action="store_true",
                        help="Only check layout connectivity or RTL behavior, skipping scoring")
    args = parser.parse_args()
    out = args.output.expanduser().resolve()
    inferred = TASK.search(out.as_posix())
    match = TASK.search(args.task.as_posix()) if args.task else inferred
    if not match:
        parser.error("Cannot identify the task. Supply --task with the original task directory.")
    rel = match.group(1)
    if inferred and inferred.group(1) != rel:
        parser.error("The output directory and --task identify different tasks.")
    kind = rel.split("_", 1)[0]
    task = BENCH / "benchmark" / (kind + "_bench") / rel
    if not (task / "info.json").is_file():
        parser.error(f"Missing benchmark task: {task} (check POSTEDA_BENCH)")
    if not out.is_dir():
        parser.error(f"Missing output directory: {out}")
    if out in (task.resolve(), (Path(__file__).resolve().parent / "tasks" / kind / rel).resolve()):
        parser.error("Expected a submitted output directory, got the original task.")

    (out / "single_check.log").unlink(missing_ok=True)
    with tempfile.TemporaryDirectory(prefix="check_task_") as work:
        tmp = Path(work).resolve()
        if args.equiv_only:
            label = "DRC connectivity" if kind == "drc" else "PPA RTL"
            try:
                if kind == "drc":
                    snapshot_layout(task, out, tmp)
                    status, detail = check_drc(task, rel, tmp)
                else:
                    status, detail = check_ppa(task, out, tmp)
            except (OSError, ValueError, KeyError) as exc:
                status, detail = "ERROR", str(exc)
        else:
            label = kind.upper()
            status, detail = evaluate(task, rel, kind, out, tmp)

    message = f"{label}  {rel}  {status}\n{detail.strip()}\n"
    print(message, end="")
    with tempfile.TemporaryDirectory(dir=out) as stage:
        log = Path(stage) / "single_check.log"
        log.write_text(message)
        log.replace(out / log.name)
    if status in ("PASS", "NA"):
        return 0
    return 1 if status in ("FAIL", "FAIL_FUNCTIONAL", "FAIL_BUILD_MOD") else 2


if __name__ == "__main__":
    try:
        sys.exit(main())
    except OSError as exc:
        print(f"Could not run or save the check: {exc}", file=sys.stderr)
        sys.exit(2)
