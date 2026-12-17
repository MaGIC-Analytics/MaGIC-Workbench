#!/usr/bin/env bash
# End to end on one workstation: the verification workflow, the deployment of its release as
# Jupyter kernels, an interactive session on the run, and the rebuild of the report.
#
# Usage:
#   bash tests/end_to_end/run_local.sh --work DIR --micromamba PATH [--quarto-tarball FILE]
#                                      [--nfx PATH] [--cpu]
#
#   --work DIR             everything is written below DIR (temporary files too); an existing
#                          host environment and existing image files there are reused, the rest
#                          is rebuilt. With --nfx, DIR must lie inside the folder nfx mounts.
#   --micromamba PATH      micromamba binary for the host environment installer
#   --quarto-tarball FILE  local copy of the pinned Quarto tarball for the installer
#   --nfx PATH             run Nextflow through this wrapper (the nfx script of MaGIC-Containers,
#                          containers/magic-devtools/nfx); default: nextflow on PATH
#   --cpu                  run the workflow without the gpu profile even when a GPU is present
#
# Needs: host Apptainer; Docker with ghcr.io/magic-analytics/magic-py-gpu-base,
# magic-r-sc-base and magic-quarto-assemble at the versions of
# verification/assets/magic_kernels.json in the local daemon (nothing is pulled); the
# MaGIC-Modules checkout beside this repository; network access for the host environment the
# first time; optionally an NVIDIA GPU with the NVIDIA container runtime. Not for CI.
#
# Steps (one PASS/FAIL line each, then a summary):
#   1. workflow   the verification workflow with Docker into DIR/site/data/run; with a GPU
#                 (nvidia-smi -L succeeds) under -profile docker,gpu --expect_gpu true, else
#                 under -profile docker; the Python stage's GPU record is printed
#   2. host_env   the host environment in the simulated shared root (host_env/install.sh)
#   3. deploy     magic-deploy-kernels --source docker-daemon on the run's
#                 pipeline_info/magic_kernels.json
#   4. notebooks  notebook_session.py: magic-lab --local on the run, both notebooks opened
#                 through the contents API, run on the release kernels, saved unchanged
#                 (byte-identical), one plot line edited and saved, magic-render --assemble;
#                 the report page shows the edit and its HTML tables, require.js and jQuery
#                 are embedded, no page names the CDN, the Python freeze entry names the
#                 vendored scripts and every freeze hash matches
# Layout of DIR:
#   site/site.env                 the site file
#   site/shared/                  MAGIC_SHARED_ROOT: images/, releases/, host/
#   site/data, site/scratch       MAGIC_BIND_ROOTS (site/data/run is the workflow's output)
#   site/models                   MAGIC_MODEL_CACHE
#   nextflow/                     launch folder and work folder of the workflow
#   logs/                         one log per step
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
repo="$(cd "$here/../.." && pwd)"
work=""
micromamba=""
tarball=()
nfx=""
force_cpu=0
while [ "$#" -gt 0 ]; do
    case "$1" in
        --work) work="$2"; shift 2 ;;
        --micromamba) micromamba="$2"; shift 2 ;;
        --quarto-tarball) tarball=(--quarto-tarball "$2"); shift 2 ;;
        --nfx) nfx="$2"; shift 2 ;;
        --cpu) force_cpu=1; shift ;;
        *) echo "run_local.sh: unknown argument: $1" >&2; exit 2 ;;
    esac
done
[ -n "$work" ] && [ -n "$micromamba" ] || {
    echo "usage: run_local.sh --work DIR --micromamba PATH [--quarto-tarball FILE] [--nfx PATH] [--cpu]" >&2
    exit 2
}
for tool in apptainer docker; do
    command -v "$tool" >/dev/null || { echo "run_local.sh: $tool is not on PATH" >&2; exit 2; }
done
if [ -n "$nfx" ]; then
    nextflow=("$(cd "$(dirname "$nfx")" && pwd)/$(basename "$nfx")" nextflow)
else
    command -v nextflow >/dev/null || { echo "run_local.sh: nextflow is not on PATH (or give --nfx)" >&2; exit 2; }
    nextflow=(nextflow)
fi
kernels_asset="$repo/verification/assets/magic_kernels.json"
images="$(python3 - "$kernels_asset" <<'PY'
import json, sys
d = json.load(open(sys.argv[1]))
for e in d["tiers"] + [d["assembly"]]:
    print("ghcr.io/magic-analytics/%s:%s" % (e["image"], e["version"]))
PY
)"
for image in $images; do
    docker image inspect "$image" >/dev/null 2>&1 || { echo "run_local.sh: $image is not in the local Docker daemon" >&2; exit 2; }
done

mkdir -p "$work"
work="$(cd "$work" && pwd)"
site="$work/site"
run="$site/data/run"
version="$(tr -d '[:space:]' < "$repo/host_env/VERSION")"
prefix="$site/shared/host/jupyterlab-$version"
mkdir -p "$site/shared/images" "$site/shared/releases" "$site/shared/host" "$site/data" "$site/scratch" \
    "$site/models" "$work/tmp" "$work/apptainer-tmp" "$work/logs" "$work/nextflow"
export TMPDIR="$work/tmp"
export APPTAINER_TMPDIR="$work/apptainer-tmp"
cat > "$site/site.env" <<EOF
MAGIC_SHARED_ROOT=$site/shared
MAGIC_BIND_ROOTS=$site/data:$site/scratch
MAGIC_MODEL_CACHE=$site/models
MAGIC_LAB_GPU_REQUEST=--gres=gpu:1
MAGIC_LAB_LOGIN_HOST=login.example.org
MAGIC_MICROMAMBA=$micromamba
EOF
chmod 644 "$site/site.env"

gpu=0
if [ "$force_cpu" -eq 0 ] && nvidia-smi -L >/dev/null 2>&1; then
    gpu=1
fi

status=0
step() {
    local name="$1"
    shift
    printf '\n=== %s\n' "$name"
    local started=$SECONDS
    if "$@" 2>&1 | tee "$work/logs/$name.log"; then
        printf '=== %s: PASS (%d s)\n' "$name" "$((SECONDS - started))"
    else
        printf '=== %s: FAIL (%d s; log %s)\n' "$name" "$((SECONDS - started))" "$work/logs/$name.log"
        status=1
    fi
}

# The steps, called through step(); they run with errexit off, so every failure returns
# explicitly.
# shellcheck disable=SC2329
workflow() {
    local profile=docker extra=()
    if [ "$gpu" -eq 1 ]; then
        profile=docker,gpu
        extra=(--expect_gpu true)
        nvidia-smi -L
    else
        echo "no GPU in use: the Python stage runs on the CPU and records gpu_not_visible"
    fi
    rm -rf "$run"
    (cd "$work/nextflow" && NXF_ANSI_LOG=false "${nextflow[@]}" run "$repo/verification/main.nf" \
        -profile "$profile" "${extra[@]}" --outdir "$run" -work-dir "$work/nextflow/work") || return 1
    echo "--- the Python stage's record (secondary/PRJ042.mock_py_gpu)"
    cat "$run/secondary/PRJ042.mock_py_gpu/tables/PRJ042.gpu_diagnostics.tsv" || return 1
    grep -A3 '"warnings"' "$run/secondary/PRJ042.mock_py_gpu/manifest.json" || return 1
    echo "--- published tree"
    (cd "$run" && find . -path ./secondary/notebooks/_magic_theme -prune -o -print | LC_ALL=C sort)
    cmp "$kernels_asset" "$run/pipeline_info/magic_kernels.json" || return 1
}

# shellcheck disable=SC2329
host_env() {
    if [ -f "$prefix/MAGIC_HOST_ENV" ]; then
        echo "host environment present: $prefix"
        return 0
    fi
    bash "$repo/host_env/install.sh" --prefix "$prefix" --micromamba "$micromamba" "${tarball[@]}" --read-only
}

# shellcheck disable=SC2329
deploy() {
    "$repo/bin/magic-deploy-kernels" --site-env "$site/site.env" --source docker-daemon "$run/pipeline_info/magic_kernels.json"
}

# shellcheck disable=SC2329
notebooks() {
    local extra=()
    [ "$gpu" -eq 1 ] && extra=(--expect-gpu)
    "$prefix/bin/python3" -I "$here/notebook_session.py" --site-env "$site/site.env" --run "$run" \
        --work "$site/scratch/notebook_session" "${extra[@]}"
}

step workflow workflow
[ "$status" -eq 0 ] && step host_env host_env
[ "$status" -eq 0 ] && step deploy deploy
[ "$status" -eq 0 ] && step notebooks notebooks

if [ "$status" -eq 0 ]; then
    printf '\nall steps passed; the run is %s (report: %s)\n' "$run" "$run/secondary/report/index.html"
else
    printf '\nat least one step failed\n'
fi
exit "$status"
