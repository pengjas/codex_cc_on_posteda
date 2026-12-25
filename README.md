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

## Run a queue of tasks

Choose a self-hosted run below or sign in to your CLI for a hosted run.
All four runners require Linux, Bubblewrap (`bwrap`) and working unprivileged
user namespaces. They skip nonempty task outputs and refuse to launch an
agent if isolation fails.

Each DRC or PPA session gets a fresh copy of the task from Git `HEAD`.
Commit intended task changes before running. Local edits and untracked
files stay out of the copy. A standalone export without Git uses its
provided input files. The agent can create scratch files alongside the
read-only inputs. Only the assigned output directory persists. The
original checkout, other tasks, host Docker socket and other results are
outside the mounted filesystem. This also applies to parallel sessions and
`--ppa-full-access`. The runners refuse output paths inside the original
task trees. Use the runners for isolation even for a single task.
The client retains network access for
model calls. Keep benchmark files private from network services too.

PPA sessions use a private Docker command that accepts the pinned ORFS
image and the assigned output mount in the task instructions. Containers
have no network access. Container names and listing, logs, wait, stop
and cleanup operations are scoped to the session. Exiting the session
stops its remaining containers.

**Each OpenROAD run has a five-hour limit**, including detached runs and
scoring reruns. On timeout the container exits with code 124. The agent
can continue working. The message appears in the command output and in
`$OUT/openroad-timeouts.log` for agent runs. Check this file for detached
runs. Scoring records timeouts in `orfs_rerun.log`.

**Unattended runs** continue after failures, timeouts and missing outputs.
Append `--timeout 3600` to limit each whole task to one hour. Omit it for
unlimited session time. A timed-out task keeps its partial trajectory and gets status
`timed_out`. The batch exits with code 1 after the queue finishes if any
task failed, timed out or was incomplete. Press **Ctrl+C** to stop the queue.

### Self-hosted Codex or Claude Code

Set `--model` to the exact ID served by vLLM. You can omit it when
the server offers only one model. No cloud login or recorder installation
is needed. From the repository root, choose one command.

```bash
AGENT=codex  # or claude
MODEL=google/gemma-4-31B-it
RESULTS="$(dirname "$PWD")/codex_cc_results/$AGENT"

# Interactive. Type /exit to save the session and advance.
python3 "$PWD/run_local_interactive.py" "$AGENT" "$RESULTS/local_interactive/run1" --model "$MODEL"

# Unattended. On an isolated runner, add --allow-bash for Claude Code.
python3 "$PWD/run_local_batch.py" "$AGENT" "$RESULTS/gemma4" \
  --base-url http://127.0.0.1:9888 --model "$MODEL" --parallel 3 --runs 3
```

- `--runs 3` repeats the task selection in `run1`, `run2` and `run3` under
  the model directory. Rerun the command to skip nonempty task folders.
  Omit `--runs` to write a single run directly into the supplied directory.
- `--parallel 3` keeps up to three tasks running across all runs, with separate client
  state, outputs and logs. The default is one.
- `--limit` caps new sessions per run. Use `--only drc` or `--only ppa` for one suite.
- `--base-url` defaults to `http://127.0.0.1:9888`. Set `VLLM_API_KEY` in
  the environment if required. Use a separate run directory for each model.
- **Claude Code batch** needs `--allow-bash` to run KLayout and Docker.
  This permits shell commands without confirmation. Use an isolated runner.
- **Codex** should use `--ppa-full-access` for PPA on this host. The
  default inner sandbox blocks the private Docker socket. The outer
  filesystem restrictions still apply. DRC permissions stay unchanged.

Both modes save raw JSONL and readable trajectory logs in each task's
output folder. Each session has private client settings, so interactive
setup or trust prompts may repeat. Exit normally to export the
transcript. Batch runs stream events and also save stderr and status.
The runners check the model list before starting and never retry with a
cloud provider. Codex needs the Responses API and Claude Code needs the
Messages API. The model must support tool calls.

### Optional PPA predictor for self-hosted sessions

`predict_ppa` estimates power, effective period and die area for configuration
and SDC edits. It starts from the original task. After changing RTL, use a
completed run as the reference, for example `"reference": "orfs2"` for a
`WORK_HOME` named `orfs2`. Keep that run’s inputs unchanged.

Add these flags to either self-hosted command above for Codex or Claude Code.

```bash
--predictor q1fix10 \
  --predictor-prompt "$PWD/other_special_mcps/predictor/prompt.txt"
```

- **Tool only** — use just `--predictor q1fix10`.
- **Tool with guidance** — use both flags. The launcher adds the guidance
  once to each PPA task’s opening message. The agent decides when to call the tool.
- **No predictor** — omit both flags. DRC tasks are always unaffected.

Q1-fix10 requires local weights and reference data. New RTL uses Docker for
feature extraction. Only a missing original netlist needs baseline synthesis.
Set `POSTEDA_RESPONSE_MODEL` if it lives outside the default layout.
Use a fresh results directory for each comparison to avoid skipping tasks.

### Interactive Codex or Claude Code

```bash
AGENT=codex  # or claude
RUN="$(dirname "$PWD")/codex_cc_results/$AGENT/interactive/run1"
python3 "$PWD/run_interactive.py" "$AGENT" "$RUN"
```

Work in the terminal as usual. Type `/exit` to save the trajectory and
open the next task. Press **Ctrl+C** during the two-second pause to stop.
Repeat the command to continue. A client error stops the queue.

The runner uses the installed recorder or the bundled copy if needed.
Approve the output directory and trust the recording hook if prompted.
In Codex, use `/hooks` to review `posteda-record --save`.

### Unattended Codex

```bash
RUN="$(dirname "$PWD")/codex_cc_results/codex/astra_6_3_xhigh/run1"
python3 "$PWD/run_codex.py" "$RUN" --model gpt-6.3-astra --effort xhigh --parallel 3
```

`--parallel 3` runs up to three Codex sessions at once. Each task has its
own workspace, output folder and trajectory. Omit `--parallel` to run one at a time.

This runs `codex exec` with automatic approval review and records JSONL
events, a readable log, stderr and session status without a hook. Missing
outputs mark a task incomplete.

### Options for either runner

- Append `--dry-run` to preview or `--limit 1` for one session.
- Select a suite, group, level or task with `--only drc`, `--only ppa` or
  `--only ppa_multi/L2/q8`.
- Omit `--model` and `--effort` to use your interactive CLI defaults.
  For Codex, append `--model gpt-6.3-astra --effort xhigh` to select them explicitly.
- For Codex PPA, append `--ppa-full-access` to allow the private Docker
  command inside the isolated workspace.

Use a new run directory to retry a nonempty task. Run scoring separately.

## Running a session with automatic recording

**One-time setup.** Sign in to Codex or Claude Code. From the repository
root, install the launcher. It registers the `SessionEnd` hook for each
launch automatically. No global hook configuration is needed.

```bash
install -Dm700 "$PWD/posteda-record" "$HOME/.local/bin/posteda-record"
```

**Run a task.** Use the interactive runner from the repository root.
It loads the installed recorder or its bundled copy, passes `--add-dir`
and launches the agent inside an isolated copy. Starting a CLI or
standalone recorder directly in a source directory provides no isolation.

```bash
REPO="$PWD"
AGENT=codex                  # or claude
RUN="$(dirname "$REPO")/codex_cc_results/$AGENT/astra_6_3_xhigh/run1"
TASK=drc_essential/L1/q1     # or ppa_mono/perf/L1/q1
OUT="$RUN/$TASK"
python3 "$REPO/run_interactive.py" "$AGENT" "$RUN" --only "$TASK"
```

For Codex PPA, append `--ppa-full-access`. Approve the output and trust
the SessionEnd hook if prompted. Type `/exit` to save the transcript and
readable log under `"$OUT"`. Choose a fresh run directory to retry.

## Evaluate one task

After exiting the agent, run this in the same shell.

```bash
python3 "$REPO/check_task.py" "$OUT"
```

Each invocation ignores submitted reports and previous scores. It refreshes
only this task's score, verified reports and logs. Read the verdict in the
terminal or `"$OUT/single_check.log"`. No run summary is generated.

- **DRC** reruns KLayout on `"$OUT/modified.gds"` with the benchmark deck.
  Passing requires accepted connectivity and zero remaining errors. For the
  20 circuit-free Essential L1 tasks, `NA` means the geometry check passed.
  These layouts still need zero DRC errors.
- **PPA** simulates `"$OUT/src"` against the original RTL. If it matches,
  Docker reruns ORFS from that same RTL and `"$OUT/config"` in a clean workspace.
  Passing requires meeting every original target. `FAIL_BUILD_MOD` means the
  submitted RTL failed to compile. A reference or checker failure is `FAIL_INFRA`.

Both DRC scorers use the connectivity checker from `POSTEDA_BENCH`.
Update that checkout before rescoring Reasoning L2 Q4 and L3 Q5. Older
versions can reject equivalent layouts with symmetric outputs or isolated
dummy poly.

For a custom output folder, append `--task "$TASK"`. For a quick connectivity
or RTL check without rescoring, append `--equiv-only`. That mode updates only
`"$OUT/single_check.log"`. Exit codes are `0` for a pass (including an accepted
geometry-only check), `1` for a failed design and `2` for an error or inconclusive
check.

## Output and scoring

The agents still submit their own reports for inspection. Scoring runs the tools
again in clean workspaces and uses only the new reports. Each invocation repeats
the verification, even for an attempt that already has a score.

- **DRC** requires a submitted `modified.gds`. KLayout checks a snapshot with the
  original task deck or the benchmark default. The benchmark scores that same
  snapshot and its fresh report through the connectivity gate and DRC counter.
  The output folder keeps `verified.lyrdb` and `drc_rerun.log`.
- **PPA** requires the final `config/` and `src/` directories. The scorer checks
  the RTL and runs `make finish` in the local `posteda-bench/orfs:e19b7a517`
  Docker image. It keeps `verified_6_finish.rpt`, `verified_6_report.json` and
  `orfs_rerun.log` in the output folder. The benchmark metric and scoring scripts
  use the original targets. PPA scoring requires Docker access.

For the 16 `float_multi` tasks, full scoring also compares the freshly synthesized
ASAP7 netlist with the reference RTL. Check `netlist_status.txt` and `netlist.log`
for that verdict. A missing or mismatched netlist scores zero. The `--equiv-only`
option runs just the RTL simulation. Use the updated benchmark checkout when scoring
these tasks because the reference multiplier and its baseline measurements changed.

Keep the benchmark checkout and scoring scripts outside the agent's write
access. A fresh run prevents reusing fabricated reports. It still executes
the submitted configuration, and RTL simulation covers only the test inputs.

PPA scoring runs submitted RTL in Bubblewrap with network access disabled.
The checker sees the reference and candidate sources as read-only inputs.
Install the benchmark's RTL testbenches and host simulators in the system locations.
Use Verilator 5 with timing support, Make and a C++ compiler with coroutine
support for Ibex and RISC-V. Other designs use Icarus Verilog. A mismatch,
a skipped check or a build failure scores zero and prevents the ORFS rerun.
The single-task verdict includes the checker's event count or mismatch reason.
See `"$OUT/equiv_status.txt"` and `"$OUT/equiv.log"` for the full check result.

Update `POSTEDA_BENCH` before rescoring older RTL mismatches. Both scorers
use its corrected testbenches, which drive inputs on falling clock edges
and require all 500 GCD responses, 1,000 pipelined sums or 200 multiplier
responses to match.

Missing designs, failed reruns and incomplete final reports score zero. Budget
time and temporary disk space for the extra runs.

Pass `"$RESULTS_DIR"`, the parent of the numbered runs, to either scorer.
These examples run up to five scoring jobs at once.

```bash
"$REPO/score_drc.sh" "$RESULTS_DIR" --parallel 5
python3 "$REPO/score_ppa.py" "$RESULTS_DIR" --parallel 5
```

Each command has its own limit. `--parallel N` overrides the `PARALLEL`
environment variable. With neither set, DRC uses five workers and PPA
uses one. Each PPA worker can launch a separate ORFS container.

Both take `run1/`, `run2/`, ... and report SR (and ERR or VRR) as mean +/- std
across runs. A task with no output folder counts as a failure. To score a
subset, append the group or level names after the results directory.
The PPA summary includes a combined `ppa_mono` row. Each selected task
has equal weight. A full run includes 10 area, 10 power and 15 performance
tasks. The `overall` row counts all 75 tasks once.
Scoring writes per-task metrics and status files into each output folder.
The DRC and PPA summaries are saved in `"$RESULTS_DIR/final_summary_report.log"`
and `"$RESULTS_DIR/ppa_summary.txt"` respectively.

From the repository root, run
`python3 -B -m unittest -v test_recording test_run_codex test_run_interactive test_self_hosted test_predictor test_task_workspace`
to check recording and session handoff with local stand-ins for both CLIs.
Run `python3 -B -m unittest -v test_scoring` to check how scoring
handles stale reports and failed reruns. The scoring tests use KLayout,
the benchmark and its RTL checker. They simulate the ORFS run, so Docker is
optional for these tests.

To replay the two connectivity regressions, point `POSTEDA_DRC_REGRESSION_RUN`
at a run containing known-equivalent layouts for both tasks. The test works on
temporary copies and leaves the saved scores unchanged.

```bash
POSTEDA_DRC_REGRESSION_RUN="$RESULTS_DIR/run1" python3 -B -m unittest -v test_scoring.FinalDesignTests.test_drc_connectivity_regressions
```

## Notes

- Use a PostEDA-Bench checkout with named clock support. PPA-Mono performance
  L1 q4 and q5 score `wb_clk_i` against 300 ps, regardless of report order.
  The task metadata selects this clock for the prompt and the benchmark verifier.
  A missing `wb_clk_i` fails timing. Other tasks use the first reported period.

- The flow command in the PPA prompt gives the same results as the benchmark's
  `run_openroad_flow` tool (gcd, `ppa_mono/perf/L1/q1`: 262.88 ps both ways). The
  task's own "current" value (269.18 ps) came from an older flow.
