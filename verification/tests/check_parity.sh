#!/usr/bin/env bash
# Container parity of the verification workflow, then two mutations that must be caught.
#
# Usage: bash tests/check_parity.sh --work DIR
#
# Needs nextflow (26.10.5) and python3 on PATH, and the MaGIC-Modules checkout beside this
# repository. Pulls no image and runs no task. Everything is written below DIR (emptied first).
#
#   1. assets/magic_kernels.json passes schemas/validate_kernels.py;
#   2. schemas/check_parity.py is clean on: the kernels file, the container directives of
#      verification/modules and of the two included modules, `nextflow config -flat` and
#      `nextflow inspect` (profiles docker,test), and the stage-to-process map
#      01_mock_py.qmd=STAGE_PY, 02_mock_r.qmd=STAGE_R;
#   3. in a copy of the workflow, conf/modules.config with STAGE_PY pointed at the R tier image
#      makes the checker fail (P_STAGE);
#   4. in a copy, conf/modules.config giving MOCK_R_ANNDATA the R tier image at another version
#      makes the checker fail (P_DRIFT).
# Exit status 0 when all four hold.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
workflow="$(cd "$here/.." && pwd)"
repo="$(cd "$workflow/.." && pwd)"
work=""
while [ "$#" -gt 0 ]; do
    case "$1" in
        --work) work="$2"; shift 2 ;;
        *) echo "check_parity.sh: unknown argument: $1" >&2; exit 2 ;;
    esac
done
[ -n "$work" ] || { echo "usage: check_parity.sh --work DIR" >&2; exit 2; }
modules="$repo/../magic-modules"
[ -f "$modules/modules/magic/quarto/stage/main.nf" ] && [ -f "$modules/modules/magic/quarto/assemble/main.nf" ] || {
    echo "check_parity.sh: MaGIC-Modules was not found beside this repository (expected $modules)" >&2
    exit 2
}
modules="$(cd "$modules" && pwd)"
rm -rf "$work"
mkdir -p "$work"
work="$(cd "$work" && pwd)"

kernels="$workflow/assets/magic_kernels.json"
stages=(--stage-process 01_mock_py.qmd=STAGE_PY --stage-process 02_mock_r.qmd=STAGE_R)
status=0

# The checker's sources for one copy of the workflow (DIR holds main.nf).
parity() {
    local dir="$1" name="$2"
    # (run from the work folder, so that Nextflow's own files land there)
    (cd "$work" && nextflow -log "$work/$name.config.log" config -flat -profile docker,test "$dir") \
        > "$work/$name.config_flat.txt"
    (cd "$work" && nextflow -log "$work/$name.inspect.log" inspect -format json -profile docker,test "$dir/main.nf" \
        --outdir "$work/$name.inspect_outdir") > "$work/$name.inspect.json"
    python3 "$repo/schemas/check_parity.py" "$kernels" \
        --modules-dir "$dir/modules" \
        --modules-dir "$modules/modules/magic/quarto/stage" \
        --modules-dir "$modules/modules/magic/quarto/assemble" \
        --config-flat "$work/$name.config_flat.txt" \
        --inspect "$work/$name.inspect.json" \
        "${stages[@]}"
}

# A copy of the workflow with the two repositories side by side, as the workflow expects.
mutant() {
    local name="$1"
    mkdir -p "$work/$name/magic-workbench"
    mkdir -p "$work/$name/magic-workbench/verification"
    tar -C "$workflow" --exclude=./.nf-test --exclude=./work --exclude=./.nextflow --exclude='./.nextflow.log*' -cf - . \
        | tar -C "$work/$name/magic-workbench/verification" -xf -
    ln -s "$modules" "$work/$name/magic-modules"
    echo "$work/$name/magic-workbench/verification"
}

expect_finding() {
    local label="$1" code="$2" dir="$3" result=0 output
    output="$(parity "$dir" "$label" 2>&1)" || result=$?
    printf '%s\n' "$output" | sed 's/^/    /'
    if [ "$result" -eq 1 ] && grep -q "^$code: " <<< "$output"; then
        echo "PASS $label: the checker fails with $code"
    else
        echo "FAIL $label: expected exit 1 with $code, got exit $result"
        status=1
    fi
}

echo "== kernels file"
if python3 "$repo/schemas/validate_kernels.py" "$kernels"; then
    echo "PASS kernels_file_valid"
else
    echo "FAIL kernels_file_valid"
    status=1
fi

echo "== parity of the workflow"
if parity "$workflow" clean; then
    echo "PASS parity_clean"
else
    echo "FAIL parity_clean"
    status=1
fi

echo "== mutation: STAGE_PY in the R tier image"
dir="$(mutant stage_alias_other_tier)"
sed -i "/withName: 'STAGE_PY'/,/}/ s#magic-py-gpu-base:1.0.0#magic-r-sc-base:1.0.0#" "$dir/conf/modules.config"
grep -A1 "withName: 'STAGE_PY'" "$dir/conf/modules.config" | sed 's/^/    /'
expect_finding stage_alias_other_tier P_STAGE "$dir"

echo "== mutation: MOCK_R_ANNDATA in the R tier image at another version"
dir="$(mutant module_other_version)"
sed -i "/withName: 'MOCK_R_ANNDATA' {/a\\        container  = 'ghcr.io/magic-analytics/magic-r-sc-base:1.0.1'" "$dir/conf/modules.config"
grep -A1 "withName: 'MOCK_R_ANNDATA'" "$dir/conf/modules.config" | sed 's/^/    /'
expect_finding module_other_version P_DRIFT "$dir"

if [ "$status" -eq 0 ]; then echo "all parity checks passed"; else echo "at least one parity check failed"; fi
exit "$status"
