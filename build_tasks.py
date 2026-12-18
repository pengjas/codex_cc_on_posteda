#!/usr/bin/env python3
"""Build the task folders for Claude Code and Codex from a PostEDA-Bench checkout.

    python3 build_tasks.py [--bench PATH] [--out DIR]

Each task folder gets a prompt.txt (from templates/) and only the inputs an
engineer needs, the same inputs the benchmark's own agents get. A DRC prompt lists
every error of the task's DRC report (rendered with klayout; the benchmark's own
prompts list at most 10 per rule). Files that hold
answers or scoring data are left out: info.json (targets, initial error counts,
and for many PPA tasks the knob that solves the task), create_errors.py (how a
DRC error was made), the helper scripts that built the prompts, and results left
in the benchmark folders. Scoring reads those from the benchmark checkout.

Rebuilding replaces the task folders, so it also restores a task folder that a
session changed.
"""
import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
DEFAULT_BENCH = os.environ.get("POSTEDA_BENCH", str(HERE.parents[1] / "posteda-bench"))

DRC_FILES = ["top_cell.gds", "6_drc_count.rpt"]
PPA_DIRS = ["config", "src", "reports", "logs"]
# These labels give away the tuning strategy. They only name run directories.
HINT_VARIANTS = {"skip_gate_cloning_v5", "tns_end_percent_v3", "place_density_v4_3", "q5_pipeline_v1"}


def task_dirs(root, pattern):
    """Task folders under root matching pattern, in natural order (q2 before q10)."""
    def key(p):
        return [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", str(p.relative_to(root)))]
    return sorted((p for p in root.glob(pattern) if p.is_dir()), key=key)


def fresh_dir(path):
    if path.exists():
        shutil.rmtree(path)
    path.mkdir(parents=True)


def fill(template, values):
    for key, value in values.items():
        template = template.replace(f"<<{key}>>", value)
    left = re.findall(r"<<[A-Z_]+>>", template)
    if left:
        raise ValueError(f"unfilled placeholders: {sorted(set(left))}")
    return template


def full_drc_reports(tasks):
    """Every error in each task's 6_drc_count.rpt, as text in the benchmark prompts'
    format. The benchmark's prompts list at most 10 errors per rule; these list all."""
    with tempfile.TemporaryDirectory(prefix="drc_reports_") as tmp:
        jobs = [[str(t / "6_drc_count.rpt"), os.path.join(tmp, f"{i}.txt")] for i, t in enumerate(tasks)]
        with open(os.path.join(tmp, "jobs.json"), "w") as f:
            json.dump(jobs, f)
        run = subprocess.run(["klayout", "-b", "-r", str(HERE / "render_drc_report.py"),
                              "-rd", f"jobs={os.path.join(tmp, 'jobs.json')}"],
                             capture_output=True, text=True)
        try:
            return {t: Path(out).read_text().strip() for t, (_, out) in zip(tasks, jobs)}
        except FileNotFoundError:
            sys.exit(f"klayout could not read the DRC reports:\n{run.stdout}{run.stderr}")


def build_drc(bench, out):
    root = bench / "benchmark" / "drc_bench"
    klayout_dir = bench / "agents" / "drc" / "tools" / "klayout"
    default_deck = klayout_dir / "asap7.lydrc"
    template = (HERE / "templates" / "drc_prompt.txt").read_text()
    tasks = task_dirs(root, "*/L*/q*")
    reports = full_drc_reports(tasks)
    n = 0
    for task in tasks:
        dst = out / "drc" / task.relative_to(root)
        fresh_dir(dst)
        for name in DRC_FILES:
            shutil.copy(task / name, dst / name)
        # A task with its own deck (the ROI-filtered drc_reasoning tasks) is built
        # and scored with it; every other task uses the default deck, as the
        # benchmark's DRC tool does.
        deck = task / "drc.lydrc"
        shutil.copy(deck if deck.is_file() else default_deck, dst / "drc.lydrc")
        # The layer properties and technology file of the benchmark's DRC tools
        # (its vision tools render layout images with the layer properties).
        for name in ("asap7.lyp", "asap7.lyt"):
            shutil.copy(klayout_dir / name, dst / name)

        report = reports[task]
        top = re.search(r"^Top Cell: (\S+)", report, re.M)
        if not top:
            raise ValueError(f"{task}: no 'Top Cell:' line in its DRC report")
        (dst / "prompt.txt").write_text(fill(template, {
            "DRC_REPORT": report,
            "TOP_CELL": top.group(1),
        }))
        n += 1
    return n


def mk_var(text, name):
    m = re.search(rf"^\s*export\s+{name}\s*(?:\?|:|::|\+)?=\s*(\S+)", text, re.M)
    return m.group(1) if m else None


def period_rule(task):
    """Use the same clock selection as the benchmark metric collector."""
    clock = json.loads((task / "info.json").read_text()).get("effective_period_clock")
    if clock:
        return (f"Effective period (ps) is the `period_min` value for `{clock}` in `reports/6_finish.rpt`.\n"
                "  The timing check fails if this clock is missing.")
    return ("Effective period (ps) is the first `period_min` value in `reports/6_finish.rpt`.\n"
            "  Clock names vary. If several clocks appear, the scorer uses the first one.")


def build_ppa(bench, out):
    root = bench / "benchmark" / "ppa_bench"
    flow_vars = bench / "eval" / "FlowVariables.md"
    template = (HERE / "templates" / "ppa_prompt.txt").read_text()
    n = 0
    for task in task_dirs(root, "ppa_mono/*/L*/q*") + task_dirs(root, "ppa_multi/L*/q*"):
        dst = out / "ppa" / task.relative_to(root)
        fresh_dir(dst)
        for name in PPA_DIRS:
            if (task / name).is_dir():
                shutil.copytree(task / name, dst / name, symlinks=False)
        shutil.copy(flow_vars, dst / "FlowVariables.md")

        mks = sorted((dst / "config").glob("*.mk"))
        if len(mks) != 1:
            raise ValueError(f"{task}: expected one .mk in config/, found {len(mks)}")
        mk_text = mks[0].read_text()
        variant = mk_var(mk_text, "FLOW_VARIANT") or "base"
        if variant in HINT_VARIANTS:
            mk_text = mk_text.replace(variant, "base")
            mks[0].write_text(mk_text)
            variant = "base"
        # ORFS lays a design out under DESIGN_NICKNAME when it is set, else
        # DESIGN_NAME; results go under FLOW_VARIANT, "base" by default.
        design_dir = mk_var(mk_text, "DESIGN_NICKNAME") or mk_var(mk_text, "DESIGN_NAME")
        if not design_dir:
            raise ValueError(f"{task}: no DESIGN_NAME in {mks[0].name}")
        (dst / "prompt.txt").write_text(fill(template, {
            "TASK": (task / "prompt.txt").read_text().strip(),
            "PERIOD_RULE": period_rule(task),
            "MK": mks[0].name,
            "D": design_dir,
            "VARIANT": variant,
        }))
        n += 1
    return n


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--bench", default=DEFAULT_BENCH,
                    help="PostEDA-Bench checkout (default: $POSTEDA_BENCH or %(default)s)")
    ap.add_argument("--out", default=str(HERE / "tasks"), help="output folder (default: %(default)s)")
    ap.add_argument("--only", choices=["drc", "ppa"], help="build only the DRC or only the PPA tasks")
    args = ap.parse_args()

    bench = Path(args.bench).resolve()
    if not (bench / "benchmark" / "drc_bench").is_dir():
        sys.exit(f"not a PostEDA-Bench checkout: {bench}")
    out = Path(args.out).resolve()
    if args.only != "ppa":
        print(f"Built {build_drc(bench, out)} DRC tasks in {out / 'drc'}")
    if args.only != "drc":
        print(f"Built {build_ppa(bench, out)} PPA tasks in {out / 'ppa'}")


if __name__ == "__main__":
    main()
