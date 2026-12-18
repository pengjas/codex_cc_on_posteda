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

The `posteda-record` launcher starts an interactive Codex or Claude Code session
and saves a readable activity log and the original transcript when you exit.
You need Python 3.8 or newer and either `codex` or `claude` on your `PATH`.
Sign in to the CLI first. The examples run the launcher from the checkout
without changing your global agent settings.

### 1. Choose an agent and a run

Start Bash in the repository root. Run the following commands in the same
shell. For Claude Code, change `AGENT=codex` to `AGENT=claude` and set
`MODEL_LABEL` to a label for your Claude model. The label only names the
results directory. Choose the actual model and effort in the CLI.

```bash
REPO="$(pwd -P)"
AGENT=codex
MODEL_LABEL=astra_6_3_xhigh
RESULTS_DIR="$(dirname "$REPO")/codex_cc_results/$AGENT/$MODEL_LABEL"
RUN="$RESULTS_DIR/run1"
```

Use a fresh run number for each independent attempt, starting with `run1`
and continuing with `run2`, `run3` and so on. The launcher creates the task's
output directory automatically. To prepare all 70 DRC and 75 PPA directories
in advance, run the optional command below. Use `--only drc` or `--only ppa`
to prepare just one set. Repeating it preserves existing results.

```bash
python3 "$REPO/create_output_dirs.py" "$RUN"
```

### 2. Select one task

Choose **one** block. The input path includes the task type. The output
path starts with the task group directly under the run directory, as
required by the scorers.

**DRC example** (requires KLayout)

```bash
TASK="$REPO/tasks/drc/drc_essential/L1/q1"
OUT="$RUN/drc_essential/L1/q1"
```

**PPA example** (requires Docker access and the ORFS image described above)

```bash
TASK="$REPO/tasks/ppa/ppa_mono/perf/L1/q1"
OUT="$RUN/ppa_mono/perf/L1/q1"
```

### 3. Start the agent and give it the task

Run this command and copy the instruction it prints. It includes the
absolute paths for the selected task and its output directory.

```bash
printf 'Read %s and solve the task. Write all outputs to %s.\n' "$TASK/prompt.txt" "$OUT"
```

Start the agent in the task directory and paste the instruction into the
interactive session.

```bash
(cd "$TASK" && "$REPO/posteda-record" "$AGENT" "$OUT")
```

The launcher passes `--add-dir` automatically to grant directory access.
The instruction tells the agent where to save its work. Put any additional
CLI options after `"$OUT"`. For PPA, the agent also needs access to Docker.

**Review the recorder's `SessionEnd` hook before starting the task.** If
Codex requests review, open `/hooks` and trust the entry that runs
`posteda-record --save`. Approve access to the selected output directory
if Claude Code prompts you.

To use the short command from any task directory, optionally install the
launcher once. Make sure `"$HOME/.local/bin"` is on your `PATH`.

```bash
install -Dm700 "$REPO/posteda-record" "$HOME/.local/bin/posteda-record"
```

Then run `posteda-record codex "$OUT"` or `posteda-record claude "$OUT"`
from inside the task directory.

### 4. Exit and inspect the log

Type `/exit` in the agent once the task finishes. The recorder writes both
files into `"$OUT"` automatically. No manual conversion is needed.

| Filename pattern | Contents |
|---|---|
| `"$OUT"/trajectory-*.log` | Plain text with timestamps, prompts, replies, tool calls, recorded edits, command output and errors |
| `"$OUT"/trajectory-*.jsonl` | Original transcript from the CLI, including metadata omitted from the readable log |

Open the log in a text editor or read it in the terminal after the CLI exits.

```bash
less "$OUT"/trajectory-*.log
```

Each new session gets a distinct pair of files. Resuming the same session
in the same output directory refreshes its pair. Both files are readable
only by the owner and can contain sensitive tool output. A transcript
can omit or truncate details. If no logs appear, check that you used the
launcher, the hook was enabled and trusted, and the CLI saved a transcript.
A forced shutdown can prevent the exit hook from running.

### Run directly without recording

To skip recording, use the same variables and task instruction, then start
the CLI directly. Make sure the output directory exists first.

```bash
mkdir -p "$OUT"
(cd "$TASK" && "$AGENT" --add-dir "$OUT")
```

For PPA, check that the agent can reach the Docker socket in its execution
environment. Granting access to the output directory alone does not grant
access to Docker.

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
