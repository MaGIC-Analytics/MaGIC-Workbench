#!/usr/bin/env bash
# Stub run of the whole workflow under a wall-clock limit: a run that waits forever (for
# example on a versions topic that never closes) is a failure, not a stuck job.
#
# Usage: bash tests/check_stub_timeout.sh --work DIR [--seconds N] [--profile PROFILES]
#
# Needs nextflow (26.10.5) on PATH, Docker with the three images (each stub runs in its
# container) and the MaGIC-Modules checkout beside this repository. Everything is written below
# DIR (emptied first). N defaults to 600, PROFILES to docker,test.
# Exit status 0 when the run ends in time with every process run and the report index written.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
workflow="$(cd "$here/.." && pwd)"
work=""
seconds=600
profiles="docker,test"
while [ "$#" -gt 0 ]; do
    case "$1" in
        --work) work="$2"; shift 2 ;;
        --seconds) seconds="$2"; shift 2 ;;
        --profile) profiles="$2"; shift 2 ;;
        *) echo "check_stub_timeout.sh: unknown argument: $1" >&2; exit 2 ;;
    esac
done
[ -n "$work" ] || { echo "usage: check_stub_timeout.sh --work DIR [--seconds N] [--profile PROFILES]" >&2; exit 2; }
rm -rf "$work"
mkdir -p "$work"
work="$(cd "$work" && pwd)"

result=0
(cd "$work" && timeout "$seconds" nextflow run "$workflow/main.nf" -stub -profile "$profiles" \
    --outdir "$work/results" -work-dir "$work/work") || result=$?
if [ "$result" -eq 124 ]; then
    echo "FAIL stub run: still running after $seconds s (stopped)"
    exit 1
elif [ "$result" -ne 0 ]; then
    echo "FAIL stub run: exit status $result"
    exit 1
fi
ran="$(awk -F '\t' 'NR > 1 { split($4, n, " "); print n[1] }' "$work/results/pipeline_info/execution_trace.txt" | sort | tr '\n' ' ')"
if [ "$ran" != "MOCK_PY_GPU MOCK_R_ANNDATA QUARTO_ASSEMBLE STAGE_PY STAGE_R " ]; then
    echo "FAIL stub run: processes in the trace: $ran"
    exit 1
fi
[ -f "$work/results/secondary/report/index.html" ] || { echo "FAIL stub run: no secondary/report/index.html"; exit 1; }
echo "PASS stub run ended in time; processes: $ran"
