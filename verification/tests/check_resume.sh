#!/usr/bin/env bash
# -resume after a notebook edit: only that stage's render and the assembly run again.
#
# Usage: bash tests/check_resume.sh --work DIR [--profile PROFILES]
#
# Needs nextflow (26.10.5) on PATH, Docker with the three images, and the MaGIC-Modules
# checkout beside this repository. Everything is written below DIR (emptied first), where the
# workflow is copied beside a copy of the two included modules (the notebook edit happens in
# that copy, never in this checkout). PROFILES defaults to docker,test.
#
#   1. a complete run;
#   2. one plot line of notebooks/02_mock_r.qmd changed;
#   3. the same command with -resume: in its trace MOCK_PY_GPU, MOCK_R_ANNDATA and STAGE_PY are
#      CACHED, STAGE_R and QUARTO_ASSEMBLE COMPLETED; the published notebook is the edited one,
#      its freeze hash is its md5, and the report page of the stage shows the edit (in the
#      folded code and in the page's source) and not the old line.
# Exit status 0 when all of that holds.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
workflow="$(cd "$here/.." && pwd)"
repo="$(cd "$workflow/.." && pwd)"
work=""
profiles="docker,test"
while [ "$#" -gt 0 ]; do
    case "$1" in
        --work) work="$2"; shift 2 ;;
        --profile) profiles="$2"; shift 2 ;;
        *) echo "check_resume.sh: unknown argument: $1" >&2; exit 2 ;;
    esac
done
[ -n "$work" ] || { echo "usage: check_resume.sh --work DIR [--profile PROFILES]" >&2; exit 2; }
modules="$repo/../magic-modules/modules/magic/quarto"
[ -f "$modules/stage/main.nf" ] && [ -f "$modules/assemble/main.nf" ] || {
    echo "check_resume.sh: MaGIC-Modules was not found beside this repository (expected $repo/../magic-modules)" >&2
    exit 2
}
rm -rf "$work"
mkdir -p "$work/magic-workbench/verification" "$work/magic-modules/modules/magic/quarto"
work="$(cd "$work" && pwd)"
copy="$work/magic-workbench/verification"
tar -C "$workflow" --exclude=./.nf-test --exclude=./work --exclude=./.nextflow --exclude='./.nextflow.log*' -cf - . | tar -C "$copy" -xf -
cp -RL "$modules/stage" "$modules/assemble" "$work/magic-modules/modules/magic/quarto/"

before='ggplot(xy, aes(x, y, colour = cluster)) + geom_point(size = 1)'
after='ggplot(xy, aes(x, y, colour = cluster)) + geom_point(size = 2)'
out="$work/results"
run() {
    (cd "$copy" && nextflow run main.nf -profile "$profiles" --outdir "$out" -work-dir "$work/work" "$@")
}

status=0
check() {
    if [ "$2" = "$3" ]; then echo "PASS $1"; else echo "FAIL $1: expected '$3', got '$2'"; status=1; fi
}

echo "== first run"
run
grep -qxF "$before" "$copy/notebooks/02_mock_r.qmd" || { echo "FAIL: the plot line to edit is not in 02_mock_r.qmd"; exit 1; }
sed -i "s/geom_point(size = 1)\$/geom_point(size = 2)/" "$copy/notebooks/02_mock_r.qmd"
check notebook_edited "$(grep -cxF "$after" "$copy/notebooks/02_mock_r.qmd")" 1

echo "== second run with -resume"
run -resume
trace="$out/pipeline_info/execution_trace.txt"
status_of() {
    awk -F '\t' -v p="$1" 'NR == 1 { for (i = 1; i <= NF; i++) col[$i] = i; next }
        { split($col["name"], n, " ") } n[1] == p { print $col["status"] }' "$trace"
}
for p in MOCK_PY_GPU MOCK_R_ANNDATA STAGE_PY; do check "${p}_cached" "$(status_of "$p")" CACHED; done
for p in STAGE_R QUARTO_ASSEMBLE; do check "${p}_ran_again" "$(status_of "$p")" COMPLETED; done

nb="$out/secondary/notebooks"
check published_notebook_is_edited "$(grep -cxF "$after" "$nb/02_mock_r.qmd")" 1
hash="$(grep -o '"hash": *"[0-9a-f]*"' "$nb/_freeze/02_mock_r/execute-results/html.json" | grep -o '[0-9a-f]\{32\}')"
check freeze_hash_is_md5 "$hash" "$(md5sum "$nb/02_mock_r.qmd" | cut -d' ' -f1)"
# (the page's code is highlighted with one element per token: compare its text). The edited
# line is in the page twice: in the folded code of its cell and in the page's whole source
# (the code tools); the old line in neither.
page_text() { sed -e 's/<[^>]*>//g' "$out/secondary/report/02_mock_r.html"; }
check report_shows_edit "$(page_text | grep -cF "$after")" 2
check report_without_old_line "$(page_text | grep -cF "$before")" 0

if [ "$status" -eq 0 ]; then echo "resume check passed"; else echo "resume check failed"; fi
exit "$status"
