#!/usr/bin/env bash
# Build a simulated site in a work folder and run every workstation check of the tools.
#
# Usage:
#   bash tests/tools/run_workstation.sh --work DIR --micromamba PATH [--quarto-tarball FILE]
#                                       [--source docker-daemon|registry]
#
# Needs host Apptainer, the three images of fixtures/published_run/pipeline_info/
# magic_kernels.json (in the local Docker daemon with --source docker-daemon, the default, or
# reachable in the registry), network access for the host environment's packages, the
# magic-modules checkout beside this repository (the report theme and its rebuild script), and
# optionally an NVIDIA GPU. Everything is written below WORK, temporary files too (TMPDIR and
# APPTAINER_TMPDIR; without APPTAINER_CACHEDIR the image conversions use no Apptainer cache):
#   WORK/site/site.env                 the site file
#   WORK/site/shared/                  MAGIC_SHARED_ROOT: images/, releases/, host/
#   WORK/site/data, WORK/site/scratch  MAGIC_BIND_ROOTS
#   WORK/site/models                   MAGIC_MODEL_CACHE
# An existing host environment and existing image files under WORK are reused.
#
# Steps: host environment (host_env/install.sh), deployment (a first run, a second run that
# must change nothing, a dry run), unit tests, check_kernels.py, check_session.py,
# check_notebook_loop.py, mutation_checks.sh. The Nextflow lookup check needs nextflow on
# PATH and runs on its own (check_nextflow_lookup.sh).
# Exit status 0 when every step passes.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
repo="$(cd "$here/../.." && pwd)"
work=""
micromamba=""
tarball=()
source_kind="docker-daemon"
while [ "$#" -gt 0 ]; do
    case "$1" in
        --work) work="$2"; shift 2 ;;
        --micromamba) micromamba="$2"; shift 2 ;;
        --quarto-tarball) tarball=(--quarto-tarball "$2"); shift 2 ;;
        --source) source_kind="$2"; shift 2 ;;
        *) echo "run_workstation.sh: unknown argument: $1" >&2; exit 2 ;;
    esac
done
[ -n "$work" ] && [ -n "$micromamba" ] || { echo "usage: run_workstation.sh --work DIR --micromamba PATH [--quarto-tarball FILE] [--source docker-daemon|registry]" >&2; exit 2; }
mkdir -p "$work"
work="$(cd "$work" && pwd)"
site="$work/site"
manifest="$here/fixtures/published_run/pipeline_info/magic_kernels.json"
version="$(tr -d '[:space:]' < "$repo/host_env/VERSION")"
prefix="$site/shared/host/jupyterlab-$version"

mkdir -p "$site/shared/images" "$site/shared/releases" "$site/shared/host" "$site/data" "$site/scratch" \
    "$site/models" "$work/tmp" "$work/apptainer-tmp" "$work/logs"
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

status=0
step() {
    local name="$1"
    shift
    printf '\n=== %s\n' "$name"
    local started=$SECONDS
    if "$@" 2>&1 | tee "$work/logs/$name.log"; then
        printf '=== %s: passed (%d s)\n' "$name" "$((SECONDS - started))"
    else
        printf '=== %s: FAILED (%d s; log %s)\n' "$name" "$((SECONDS - started))" "$work/logs/$name.log"
        status=1
    fi
}

install_host() {
    if [ -f "$prefix/MAGIC_HOST_ENV" ]; then
        echo "host environment present: $prefix"
        return 0
    fi
    bash "$repo/host_env/install.sh" --prefix "$prefix" --micromamba "$micromamba" "${tarball[@]}" --read-only
}

deploy() {
    "$repo/bin/magic-deploy-kernels" --site-env "$site/site.env" --source "$source_kind" "$@" "$manifest"
}

# (Called as a step, so errexit is off here: every failure returns explicitly.)
tree() {
    find "$site/shared/images" "$site/shared/releases" -printf '%M %s %T@ %i %P\n' | sort
}
deploy_twice() {
    deploy || return 1
    local before after
    before="$(tree)"
    deploy > "$work/logs/deploy-second.out" || return 1
    cat "$work/logs/deploy-second.out"
    after="$(tree)"
    [ "$before" = "$after" ] || { echo "the second deployment changed the tree"; diff <(echo "$before") <(echo "$after"); return 1; }
    grep -q "nothing to change" "$work/logs/deploy-second.out" || return 1
    echo "second deployment: nothing changed"
    deploy --dry-run || return 1
    after="$(tree)"
    [ "$before" = "$after" ] || { echo "the dry run changed the tree"; return 1; }
    echo "dry run: nothing changed"
    (cd "$site/shared" && find images releases -print | sort)
}

unit_tests() {
    (cd "$repo" && PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests/tools -p 'test_*.py')
}

step host_environment install_host
step deploy deploy_twice
step unit_tests unit_tests
step check_kernels "$prefix/bin/python3" -I "$here/check_kernels.py" --site-env "$site/site.env" \
    --manifest "$manifest" --work "$site/scratch/check_kernels"
step check_session python3 "$here/check_session.py" --site-env "$site/site.env" --manifest "$manifest" \
    --work "$site/scratch/check_session"
step check_notebook_loop "$prefix/bin/python3" -I "$here/check_notebook_loop.py" --site-env "$site/site.env" \
    --manifest "$manifest" --work "$site/data/check_notebook_loop"
step mutation_checks bash "$here/mutation_checks.sh" --work "$site/scratch/mutations" \
    --site-env "$site/site.env" --manifest "$manifest"

if [ "$status" -eq 0 ]; then
    printf '\nall steps passed\n'
else
    printf '\nat least one step failed\n'
fi
exit "$status"
