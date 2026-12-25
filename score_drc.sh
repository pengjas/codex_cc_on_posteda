#!/bin/bash
# Score DRC outputs with PostEDA-Bench's own scoring: eval/eval_drc_sr.sh --rescore,
# the connectivity gate plus fresh KLayout results from each submitted layout.
#
#   ./score_drc.sh RESULTS_DIR [--parallel N] [TASK_GROUP ...]
#
# RESULTS_DIR holds run1/, run2/, ... and each run holds one output folder per task,
# at the task's path under tasks/drc, e.g. RESULTS_DIR/run1/drc_essential/L1/q1/
# with modified.gds. Agent reports are ignored. Default groups are drc_essential and
# drc_reasoning. A task without an output folder counts as a failure.
#
# Writes success.txt, err.txt, status.txt and the gate's files into each output
# folder, and RESULTS_DIR/final_summary_report.log. Set POSTEDA_BENCH to the
# benchmark checkout (default: posteda-bench two folders up). --parallel N limits
# concurrent jobs and overrides PARALLEL (default 5). Needs klayout, python3, jq and bc.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BENCH="$(realpath "${POSTEDA_BENCH:-$HERE/../../posteda-bench}")"
usage() { sed -n '2,15p' "$0" | sed 's/^# \{0,1\}//'; }
parallel=${PARALLEL:-5}
args=()
while (( $# )); do
    case "$1" in
        --parallel)
            (( $# >= 2 )) || { echo "Missing value for --parallel" >&2; exit 2; }
            parallel="$2"; shift ;;
        --parallel=*) parallel="${1#*=}" ;;
        -h|--help) usage; exit 0 ;;
        --) shift; args+=("$@"); break ;;
        -*) echo "Unknown option: $1" >&2; exit 2 ;;
        *) args+=("$1") ;;
    esac
    shift
done
[[ "$parallel" =~ ^[1-9][0-9]*$ ]] || { echo "--parallel or PARALLEL must be a positive integer" >&2; exit 2; }
(( ${#args[@]} )) || { usage >&2; exit 1; }
RES="$(realpath "${args[0]}")"
case "$RES/" in
    "$HERE/tasks/"*|"$BENCH/benchmark/"*|*/benchmark/drc_bench/*|*/benchmark/ppa_bench/*)
        echo "Choose a results folder outside task inputs" >&2; exit 2 ;;
esac
TASK_GROUP_LIST=("${args[@]:1}")
[ ${#TASK_GROUP_LIST[@]} -gt 0 ] || TASK_GROUP_LIST=(drc_essential drc_reasoning)

[ -x "$BENCH/eval/eval_drc_sr.sh" ] || { echo "No PostEDA-Bench checkout at $BENCH (set POSTEDA_BENCH)" >&2; exit 1; }
[ -d "$RES" ] || { echo "No results folder: $RES" >&2; exit 1; }

# Runs must be run1..runN.
num_runs=0
while [ -d "$RES/run$((num_runs + 1))" ]; do num_runs=$((num_runs + 1)); done
[ "$num_runs" -gt 0 ] || { echo "No run1/ folder in $RES" >&2; exit 1; }

# Give --rescore only fresh reports and the exact GDS snapshots that produced them.
# It will otherwise fall back to the original layout if modified.gds is missing.
stage="$(mktemp -d "${TMPDIR:-/tmp}/score_drc_XXXXXXXX")"
trap 'rm -rf -- "$stage"' EXIT
root="$BENCH/benchmark/drc_bench"

rerun_drc() {
    local attempt="$1" run="${1%%/*}" rel="${1#*/}"
    local out="$RES/$attempt" dest="$stage/$attempt"
    mkdir -p "$dest"
    if [[ ! -s "$out/modified.gds" || ! -f "$out/modified.gds" || -L "$out/modified.gds" ]]; then
        echo "$rel/$run: fail (no output: missing or invalid modified.gds)" > "$dest/status.txt"
        return
    fi
    cp "$out/modified.gds" "$dest/"
    cd "$dest"
    echo "Running KLayout on $attempt"
    if ! bash "$HERE/rerun_drc.sh" "$BENCH" "$root/$rel" "$dest"; then
        echo "$rel/$run: fail (KLayout rerun failed)" > status.txt
        rm -f report.lyrdb
        return
    fi
    # The benchmark only rescores attempts with a success.txt marker.
    echo 0 > success.txt
    echo "$rel/$run: fail (verification incomplete)" > status.txt
}
export -f rerun_drc
export stage root RES BENCH HERE
for g in "${TASK_GROUP_LIST[@]}"; do
    [[ -d "$root/$g" ]] || { echo "Unknown task group: $g" >&2; exit 1; }
    while IFS= read -r -d '' task; do
        for ((r = 1; r <= num_runs; r++)); do
            attempt="run$r/${task#"$root"/}"
            if [[ -d "$RES/$attempt" ]]; then
                [[ "$(realpath "$RES/$attempt")" == "$RES/$attempt" ]] || {
                    echo "Refusing linked output directory: $attempt" >&2; exit 2;
                }
                printf '%s\0' "$attempt"
            fi
        done
    done < <(find "$root/$g" -type d -name 'q[0-9]*' -print0)
done | sort -zu > "$stage/attempts"
xargs -0 -r -P "$parallel" -n 1 bash -euc 'rerun_drc "$1"' _ < "$stage/attempts"

cfg="$stage/config.sh"
{
    printf 'source %q\n' "$BENCH/eval/eval_drc_config.sh"
    printf 'REPO_ROOT=%q\nRESULT_DIR=%q\nNUM_RUNS=%d\n' "$BENCH" "$stage" "$num_runs"
    printf 'TASK_GROUPS=('; printf '%q ' "${TASK_GROUP_LIST[@]}"; echo ')'
    printf 'MAX_PARALLEL_AGENTS=%d\n' "$parallel"
} > "$cfg"

cd "$BENCH/eval"
TERM="${TERM:-xterm}" ./eval_drc_sr.sh "$cfg" --rescore
while IFS= read -r -d '' attempt; do
    dest="$stage/$attempt"
    out="$RES/$attempt"
    # Missing layouts and failed runs had no rescore marker. They score zero.
    [[ -f "$dest/success.txt" ]] || echo 0 > "$dest/success.txt"
    [[ -f "$dest/err.txt" ]] || echo 0 > "$dest/err.txt"
    if [[ -f "$dest/report.lyrdb" ]]; then mv "$dest/report.lyrdb" "$dest/verified.lyrdb"; fi
    for file in success.txt err.txt status.txt info.json lvl.json lvl_status.txt connectivity_gate.log \
                verifier.log drc_rerun.log verified.lyrdb; do
        if [[ -f "$dest/$file" ]]; then
            mv -fT "$dest/$file" "$out/$file"
        else
            rm -f -- "$out/$file"
        fi
    done
done < "$stage/attempts"
awk -v dir="$RES" '/^Result directory: / {$0 = "Result directory: " dir} {print}' \
    "$stage/final_summary_report.log" > "$stage/summary"
mv -fT "$stage/summary" "$RES/final_summary_report.log"
echo
echo "Summary: $RES/final_summary_report.log"
