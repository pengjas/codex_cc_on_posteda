# Claude Code and Codex on PostEDA-Bench

Runs general coding agents (Claude Code, Codex) on the PostEDA-Bench DRC and PPA
tasks the way an engineer would work on them: with the task's files, a written
brief (`prompt.txt`) and the EDA tools in a terminal (KLayout for DRC; OpenROAD,
Yosys and ORFS in Docker for PPA). The agents do not get the benchmark's own agent
tools.

## Tasks

This checkout includes the task inputs. You can rebuild them from PostEDA-Bench
with the following commands.

    python3 build_tasks.py                 # uses $POSTEDA_BENCH, else ../../posteda-bench
    python3 build_tasks.py --only drc      # or only the DRC (or PPA) tasks

It holds 70 DRC tasks (`tasks/drc/<group>/<level>/<q>`) and 75 PPA tasks
(`tasks/ppa/<group>/.../<q>`), at the same paths as in the benchmark. Rebuilding
replaces every task folder, so it also undoes any change a session made to one.

Each task folder holds the inputs the benchmark's own agents get, plus `prompt.txt`:

| | DRC task | PPA task |
|---|---|---|
| Inputs | `top_cell.gds`, `drc.lydrc` (rule deck), `6_drc_count.rpt` (its starting report), `asap7.lyp` and `asap7.lyt` (KLayout layer properties and technology file, for rendering layout images) | `config/`, `src/`, `reports/`, `logs/`, `FlowVariables.md` |
| Left out | `info.json`, `create_errors.py`, the prompt-building scripts, results left in the benchmark | `info.json` (it names the knob that solves many `ppa_mono` tasks) |

`prompt.txt` is built from `templates/`. It holds the task (every error of the DRC
report, or the benchmark's PPA task text with its targets), how to run the tools,
the rules, and the output the scoring needs. The rules tell the agent to work only
in the task folder and the output folder on this machine and not to change the
task's files. The internet is allowed, as for an engineer.

The benchmark's own DRC prompts list at most 10 errors per rule; these list them
all (10 tasks have more than 10 errors, at most 29).

Four PPA configurations have run labels that suggest a solution. The builder
sets those labels to `base` in the copied configurations and the generated
instructions. The benchmark checkout and the starting metrics stay unchanged.

## ORFS image

PPA tasks run ORFS in `posteda-bench/orfs:e19b7a517`, the ORFS version PostEDA-Bench
designates (`INSTALL.md`): the `flow/` folder of ORFS commit `e19b7a517` (without
other PDKs' platforms) on the image `openroad/orfs:v3.0-4590-gf1015bb3b` (OpenROAD
26Q1-205-gbdb8e7c239, Yosys 0.61). The benchmark eval mounts the same `flow/` folder
into that image; this image holds it, so a session needs no host path. Build it once
from any ORFS checkout that has the commit:

    ORFS_DIR=<OpenROAD-flow-scripts checkout> ./build_orfs_image.sh

## Running a session with automatic recording

Sign in to your CLI, then paste this block into Bash from the repository root.
It starts the agent in the task folder and sends the prompt automatically.

```bash
REPO="$PWD"
AGENT=codex                 # or claude
LABEL=astra_6_3_xhigh       # results label only, choose the model in the CLI
TASK="$REPO/tasks/drc/drc_essential/L1/q1"

RESULTS_DIR="$(dirname "$REPO")/codex_cc_results/$AGENT/$LABEL"
OUT="$RESULTS_DIR/run1/${TASK#*/tasks/*/}"
(cd "$TASK" && "$REPO/posteda-record" "$AGENT" "$OUT" -- -- \
  "Read $TASK/prompt.txt and solve the task. Save all outputs in $OUT")
```

For **PPA**, set `TASK="$REPO/tasks/ppa/ppa_mono/perf/L1/q1"` and ensure the
agent can run Docker. For a new attempt, change `run1` to `run2`, then `run3`.

The launcher creates `"$OUT"` and passes `--add-dir`. If prompted, approve
directory access and trust the recorder’s `SessionEnd` hook.

Type **`/exit`** when finished. Open `"$OUT"/trajectory-*.log` to review the
session. The matching `.jsonl` file contains the original transcript.

## Output and scoring

The agents still submit their own reports for inspection. Scoring runs the tools
again in clean workspaces and uses only the new reports. Each invocation repeats
the verification, even for an attempt that already has a score.

- **DRC** requires a submitted `modified.gds`. KLayout checks a snapshot with the
  original task deck or the benchmark default. The benchmark scores that same
  snapshot and its fresh report through the connectivity gate and DRC counter.
  The output folder keeps `verified.lyrdb` and `drc_rerun.log`. Set `PARALLEL`
  to limit concurrent DRC jobs (default 5).
- **PPA** requires the final `config/` and `src/` directories. The scorer checks
  the RTL and runs `make finish` in the local `posteda-bench/orfs:e19b7a517`
  Docker image. It keeps `verified_6_finish.rpt`, `verified_6_report.json` and
  `orfs_rerun.log` in the output folder. The benchmark metric and scoring scripts
  use the original targets. PPA runs are sequential and require Docker access.

PPA scoring requires the benchmark's RTL testbenches and host simulators.
Use Verilator 5 with timing support, Make and a C++ compiler with coroutine
support for Ibex and RISC-V. Other designs use Icarus Verilog. A mismatch,
a skipped check or a build failure scores zero and prevents the ORFS rerun.
See `equiv_status.txt` and `equiv.log` for the outcome.

Missing designs, failed reruns and incomplete final reports score zero. Budget
time and temporary disk space for the extra runs.

Pass `"$RESULTS_DIR"`, the parent of the numbered runs, to each scorer.
Use the DRC command for DRC results and the PPA command for PPA results.

```bash
"$REPO/score_drc.sh" "$RESULTS_DIR"
python3 "$REPO/score_ppa.py" "$RESULTS_DIR"
```

Both take `run1/`, `run2/`, ... and report SR (and ERR or VRR) as mean +/- std
across runs. A task with no output folder counts as a failure. To score a
subset, append the group or level names after the results directory.
Scoring writes per-task metrics and status files into each output folder.
The DRC and PPA summaries are saved in `"$RESULTS_DIR/final_summary_report.log"`
and `"$RESULTS_DIR/ppa_summary.txt"` respectively.

From the repository root, run `python3 -B -m unittest -v test_recording` to
check log generation using local sample transcripts. It does not contact
either model. Run `python3 -B -m unittest -v test_scoring` to check how scoring
handles stale reports and failed reruns. The scoring tests use KLayout,
the benchmark and its RTL checker. They simulate the ORFS run, so Docker is
optional for these tests.

## Notes

- Use a PostEDA-Bench checkout with named clock support. PPA-Mono performance
  L1 q4 and q5 score `wb_clk_i` against 300 ps, regardless of report order.
  The task metadata selects this clock for the prompt and the benchmark verifier.
  A missing `wb_clk_i` fails timing. Other tasks use the first reported period.

- The flow command in the PPA prompt gives the same results as the benchmark's
  `run_openroad_flow` tool (gcd, `ppa_mono/perf/L1/q1`: 262.88 ps both ways). The
  task's own "current" value (269.18 ps) came from an older flow.
