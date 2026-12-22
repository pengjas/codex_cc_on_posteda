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
outside the mounted filesystem. The client retains network access for
model calls. Keep benchmark files private from network services too.

PPA sessions use a private Docker command that accepts the pinned ORFS
image and the assigned output mount in the task instructions. Containers
have no network access. Container names and listing, logs, wait, stop
and cleanup operations are scoped to the session. Exiting the session
stops its remaining containers. OpenROAD has no separate runner timeout.

**Unattended runs** continue after failures, timeouts and missing outputs.
Append `--timeout 3600` to limit each task to one hour. Omit it for no time
limit. A timed-out task keeps its partial trajectory and gets status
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

Codex and Claude Code can use the same session-local `predict_ppa` tool in batch
or interactive mode. Both flags are optional. DRC sessions are unchanged.

| Experiment | Launcher arguments |
|---|---|
| Original agent | Omit both flags |
| Tool available | `--predictor q1fix10` |
| Tool available with guidance | `--predictor q1fix10 --predictor-prompt FILE` |

The launcher reads the extra text once and appends it to the initial user
message. The original task files stay unchanged. The extra prompt requires a
predictor and encourages use without forcing a call. The launcher starts a
private stdio MCP process for each enabled PPA session. A private Unix
socket connects it to the client. The launcher fixes the initial reference
to the isolated copy and later references to that task's output. The
model installation stays outside the agent workspace. Codex sets a
900-second timeout per prediction. No global registration is needed. Claude Code receives permission
for this one MCP tool. Shell and Docker access are still controlled separately.

**Requirements.** The Q1-fix10 adapter uses an existing local research
installation. The weights, reference bank, frozen feature caches and Python
environment are external to this repository. The inference environment needs
the original Q1-fix10 dependencies, including Yosys and a C++ compiler. The
adapter loads the CPU model on the first call and reuses it in that session.
The default layout places the `dac27` and `posteda_bench_extension` checkouts
side by side. For a different layout set `POSTEDA_RESPONSE_MODEL` to the
response model root. Set `POSTEDA_PREDICTOR_PYTHON` to override its virtual
environment interpreter.

**Example.** Adjust the absolute paths to your installation. Use a distinct
output root for each agent, predictor version and prompt condition. The queue
skips nonempty task outputs.

```bash
AGENT=codex  # or claude
export POSTEDA_RESPONSE_MODEL=/opt/research/dac27/ppa_agent/response_model
python3 -B /opt/research/posteda_bench_extension/codex_cc_on_posteda/run_local_batch.py \
  "$AGENT" "/opt/results/$AGENT/gemma4-q1fix10-guided" \
  --model google/gemma-4-31B-it --only ppa --runs 1 --limit 1 \
  --predictor q1fix10 \
  --predictor-prompt /opt/research/posteda_bench_extension/codex_cc_on_posteda/other_special_mcps/predictor/prompt.txt \
  --dry-run
```

Replace `--dry-run` with `--ppa-full-access` for Codex or `--allow-bash`
for Claude Code. Remove `--limit 1` for the whole suite. For an
interactive session use
`/opt/research/posteda_bench_extension/codex_cc_on_posteda/run_local_interactive.py`
without `--runs`. The same two predictor flags work there.

**Tool input.** An empty `candidates` array returns the measured reference,
editable fields and supported domains. Otherwise provide one to ten independent
edits. Each applies to the same reference. Include the complete intended delta
in each candidate. For example, the GCD task at
`/opt/research/posteda_bench_extension/codex_cc_on_posteda/tasks/ppa/ppa_multi/L2/q1`
starts at 20% core utilization.

```json
{
  "reference": "initial",
  "candidates": [
    {"config": {"CORE_UTILIZATION": 35}},
    {"config": {"CORE_UTILIZATION": 35}, "sdc": {"period": 230}}
  ]
}
```

- **Initial reference.** The default `initial` uses the original task RTL,
  configuration and measured reports. A matching archived starting netlist
  supplies the missing graph. Matching accounts for the task builder's
  redacted flow labels. Target limits come only from the public task brief.
- **Later reference.** After a fresh successful ORFS finish, set `reference` to
  the direct output subdirectory name used for `WORK_HOME`, such as `orfs` or
  `orfs2`. Keep the corresponding output configuration and sources unchanged
  while querying it. The adapter uses that run's mapped netlist and stage reports.
  Missing files, symlinks, inconsistent timestamps and unsupported changes cause
  errors. Timestamps cannot prove provenance. Use a fresh directory per flow.
- **Scope.** Q1-fix10 supports fixed RTL and modeled configuration and SDC edits.
  UART uses a separate, precomputed 8-bit reference installed under
  `/opt/research/dac27/ppa_agent/response_model/q1fix10_uart` in the example layout.
  The initial inputs and reports must match that reference. Later UART finishes
  use their own netlists and reports. Ethernet MAC remains unsupported.
  If a reference is unavailable, use measured flows. The tool does not run EDA,
  apply edits or affect scoring.
- **Results.** Candidate indices start at zero. Power is in watts, delay is
  effective period in ps, and area is die area in µm². The estimated closure
  probability already includes flow failure risk. Treat both probabilities as
  approximate. The task's output folder holds a `predictor.jsonl` audit log of
  requests, results, errors and latency if the tool was called. For example,
  a numbered Codex run could write
  `/opt/results/codex/gemma4-q1fix10-guided/run1/ppa_multi/L2/q1/predictor.jsonl`.
  The scorer still checks RTL and reruns the submitted design independently.

**Adding a backend.** Provide a trusted adapter such as
`/opt/research/posteda_bench_extension/codex_cc_on_posteda/other_special_mcps/predictor/backends/q1fix11.py`.
The module name is the registry key. Implement `Predictor(root)` and
`predict(reference, candidates, targets)` with the same result fields as
`q1fix10`. The reference contains the assigned task, output directory and
reference name. Targets contain `power`, `delay` and `area`, with missing
limits set to `None`. Raise `InputError` for safe, actionable input errors.
Once the adapter and its local weights are available, change only
`--predictor q1fix10` to `--predictor q1fix11` and choose a fresh results
directory. The launcher, MCP interface and prompt stay the same.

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
python3 "$PWD/run_codex.py" "$RUN" --model gpt-6.3-astra --effort xhigh
```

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
  Passing requires meeting every original target.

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

Keep the benchmark checkout and scoring scripts outside the agent's write
access. A fresh run prevents reusing fabricated reports. It still executes
the submitted configuration, and RTL simulation covers only the test inputs.

PPA scoring requires the benchmark's RTL testbenches and host simulators.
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
