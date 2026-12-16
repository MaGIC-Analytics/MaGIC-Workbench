#!/usr/bin/env bash
# Check that Nextflow takes a container image from apptainer.libraryDir under the file name
# magic-deploy-kernels gives it, and never pulls it.
#
# Usage (needs nextflow on PATH, no Apptainer):
#   bash tests/tools/check_nextflow_lookup.sh --work DIR
#
# Runs nextflow_lookup/main.nf (one process, container
# ghcr.io/magic-analytics/magic-r-sc-base:1.0.0) with apptainer.enabled = true and
# apptainer.libraryDir pointing at a folder that holds an (empty) file named as the deployment
# tool names it. A stand-in `apptainer` (standins/apptainer-recorder/) first on PATH is the
# whole container runtime here: it records every call and runs the task's command on this
# machine, so the check shows which file Nextflow chooses and whether it pulls; it runs no
# image. The pass condition: no `pull` call, and an `exec` call on <libraryDir>/<file name>.
# The run is then repeated with the file renamed, as a control that the check can fail: the
# stand-in must then record a pull.
#
# WORK is emptied first. One PASS/FAIL line per check; exit status 0 when all pass.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
repo="$(cd "$here/../.." && pwd)"
work=""
while [ "$#" -gt 0 ]; do
    case "$1" in
        --work) work="$2"; shift 2 ;;
        *) echo "check_nextflow_lookup.sh: unknown argument: $1" >&2; exit 2 ;;
    esac
done
[ -n "$work" ] || { echo "check_nextflow_lookup.sh: --work DIR is required" >&2; exit 2; }
command -v nextflow >/dev/null || { echo "check_nextflow_lookup.sh: nextflow is not on PATH" >&2; exit 2; }

mkdir -p "$work"
work="$(cd "$work" && pwd)"
rm -rf "${work:?}/"*
reference="ghcr.io/magic-analytics/magic-r-sc-base:1.0.0"
name="$(python3 -B -c 'import sys; sys.path.insert(0, sys.argv[1]); import magic_workbench as mw; print(mw.image_file_name(sys.argv[2]))' "$repo/kernels" "$reference")"
failures=0
pass() { printf 'PASS %s\n' "$1"; }
fail() { printf 'FAIL %s: %s\n' "$1" "$2"; failures=$((failures + 1)); }

echo "nextflow $(nextflow -version 2>/dev/null | grep -o 'version [0-9.]*' | head -n 1); image file name: $name"

# One run; prints the recorded calls.
run() {
    local label="$1"
    local dir="$work/$label"
    mkdir -p "$dir/library" "$dir/cache"
    cat > "$dir/nextflow.config" <<CONFIG
apptainer {
    enabled = true
    autoMounts = false
    ociAutoPull = false
    libraryDir = '$dir/library'
    cacheDir = '$dir/cache'
}
CONFIG
    # Nextflow starts the container command under `env -` (only PATH survives), so the record
    # file is written into a wrapper rather than passed in the environment.
    mkdir -p "$dir/bin"
    printf '#!/usr/bin/env bash\nMAGIC_STANDIN_LOG=%q exec %q "$@"\n' \
        "$dir/apptainer.calls" "$here/standins/apptainer-recorder/apptainer" > "$dir/bin/apptainer"
    chmod +x "$dir/bin/apptainer"
    : > "$dir/apptainer.calls"
    (cd "$dir" && PATH="$dir/bin:$PATH" nextflow -q run "$here/nextflow_lookup/main.nf" -c "$dir/nextflow.config" -w "$dir/work" \
        > "$dir/nextflow.out" 2>&1) || true
    sed 's/^/  | /' "$dir/apptainer.calls" | cut -c1-240
}

# 1. The file is in the library folder under the expected name.
mkdir -p "$work/library_hit/library"
: > "$work/library_hit/library/$name"
run library_hit
calls="$work/library_hit/apptainer.calls"
if grep -q "^pull" "$calls"; then
    fail "no_pull" "$(grep '^pull' "$calls" | head -n 1)"
else
    pass "no_pull"
fi
if awk -F'\t' -v img="$work/library_hit/library/$name" '$1 == "exec" { for (i = 2; i <= NF; i++) if ($i == img) found = 1 } END { exit !found }' "$calls"; then
    pass "exec_on_library_file"
else
    fail "exec_on_library_file" "no exec call on $work/library_hit/library/$name; nextflow said: $(tail -n 5 "$work/library_hit/nextflow.out")"
fi
if [ -f "$(find "$work/library_hit/work" -name done.txt -print -quit 2>/dev/null)" ]; then
    pass "task_ran"
else
    fail "task_ran" "$(tail -n 5 "$work/library_hit/nextflow.out")"
fi

# 2. Control: the file is there under another name, so Nextflow does not find it and pulls.
mkdir -p "$work/library_miss/library"
: > "$work/library_miss/library/$name.renamed"
run library_miss
calls="$work/library_miss/apptainer.calls"
if grep -q "^pull" "$calls"; then
    pass "control_renamed_file_is_pulled"
else
    fail "control_renamed_file_is_pulled" "no pull recorded; the check could not fail"
fi

if [ "$failures" -eq 0 ]; then
    echo "all checks passed"
    exit 0
fi
echo "$failures check(s) failed"
exit 1
