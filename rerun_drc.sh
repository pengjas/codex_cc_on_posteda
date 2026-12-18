#!/bin/bash
# Run the trusted deck in a fresh scoring directory containing only modified.gds.
# Both single-task and batch scoring call this on a private snapshot.
set -euo pipefail
bench="$1"
deck="$2/drc.lydrc"
[[ -f "$deck" ]] || deck="$bench/agents/drc/tools/klayout/asap7.lydrc"
cd "$3"
[[ -s modified.gds && ! -e report.lyrdb && ! -e drc_rerun.log ]] || exit 1
# KLayout can exit zero even when the deck reports an error.
klayout -b -rd "in_gds=$PWD/modified.gds" -rd "report_file=$PWD/report.lyrdb" \
    -r "$deck" > drc_rerun.log 2>&1
[[ -s report.lyrdb ]] && ! grep -q '^ERROR:' drc_rerun.log
