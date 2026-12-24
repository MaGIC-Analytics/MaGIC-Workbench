#!/usr/bin/env bash
# Mutation checks: break one rule at a time in a copy of this repository and confirm that the
# test written for that rule fails.
#
# Usage:
#   bash tests/tools/mutation_checks.sh --work DIR [--site-env FILE --manifest FILE]
#
# WORK receives one copy of the repository per mutation (emptied first). Without --site-env
# only the mutations covered by the unit tests run (image file name, the three --nv conditions
# of launch.sh and of magic-render, TMPDIR passed and bound by launch.sh, magic-render --assemble
# running the run's rebuild script and honouring its exit status). With --site-env and
# --manifest (a deployed release and the host environment, as check_session.py needs) the
# session isolation mutations of magic-lab run too, against check_session.py --only
# isolation; WORK must then lie below a bind root.
#
# Prints CAUGHT (the test failed, as it must) or MISSED per mutation; exit status 0 when every
# mutation is caught.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
repo="$(cd "$here/../.." && pwd)"
work=""
site_env=""
manifest=""
while [ "$#" -gt 0 ]; do
    case "$1" in
        --work) work="$2"; shift 2 ;;
        --site-env) site_env="$2"; shift 2 ;;
        --manifest) manifest="$2"; shift 2 ;;
        *) echo "mutation_checks.sh: unknown argument: $1" >&2; exit 2 ;;
    esac
done
[ -n "$work" ] || { echo "mutation_checks.sh: --work DIR is required" >&2; exit 2; }
mkdir -p "$work"
work="$(cd "$work" && pwd)"
rm -rf "${work:?}/"*
missed=0
count=0

# mutate NAME FILE PYTHON_OLD PYTHON_NEW: copy the repository, replace one exact text in FILE.
mutate() {
    local name="$1" file="$2" old="$3" new="$4"
    local copy="$work/$name"
    mkdir -p "$copy"
    (cd "$repo" && tar --exclude=__pycache__ -cf - bin kernels schemas host_env tests) | (cd "$copy" && tar -xf -)
    python3 - "$copy/$file" "$old" "$new" <<'PY'
import sys
path, old, new = sys.argv[1:]
text = open(path).read()
if text.count(old) != 1:
    sys.exit("mutation text found %d times in %s" % (text.count(old), path))
open(path, "w").write(text.replace(old, new))
PY
    echo "$copy"
}

# expect_failure NAME DESCRIPTION COMMAND...: run the test command; it must fail.
expect_failure() {
    local name="$1" description="$2"
    shift 2
    count=$((count + 1))
    if "$@" > "$work/$name.log" 2>&1; then
        printf 'MISSED %s: %s (the test still passes; log %s)\n' "$name" "$description" "$work/$name.log"
        missed=$((missed + 1))
    else
        printf 'CAUGHT %s: %s; %s\n' "$name" "$description" \
            "$(grep -m 1 -E '^(FAIL|ERROR|AssertionError)' "$work/$name.log" | cut -c1-150)"
    fi
}

# Unit tests read the test module from the copy's tests/tools folder.
unit_tests() {
    local copy="$1"
    shift
    (cd "$copy/tests/tools" && PYTHONDONTWRITEBYTECODE=1 python3 -m unittest "$@")
}

# ---- image file name rule -----------------------------------------------------------------------
c="$(mutate name_keeps_scheme kernels/magic_workbench.py \
    'marker = reference.find("://")' 'marker = -1')"
expect_failure name_keeps_scheme "the scheme is not removed" unit_tests "$c" test_tools.ImageNameTest

c="$(mutate name_keeps_slash kernels/magic_workbench.py \
    'name.replace(":", "-").replace("/", "-")' 'name.replace(":", "-")')"
expect_failure name_keeps_slash "'/' is not replaced" unit_tests "$c" test_tools.ImageNameTest

c="$(mutate name_sif_extension kernels/magic_workbench.py \
    'return name.replace(":", "-").replace("/", "-") + ".img"' 'return name.replace(":", "-").replace("/", "-") + ".sif"')"
expect_failure name_sif_extension "'.sif' instead of '.img'" unit_tests "$c" test_tools.ImageNameTest

# ---- the three --nv conditions of launch.sh -------------------------------------------------
c="$(mutate nv_ignores_tier kernels/templates/launch.sh \
    'if [ "$TIER_GPU" = 1 ] \' 'if true \')"
expect_failure nv_ignores_tier "launch.sh ignores the tier's gpu flag" unit_tests "$c" test_tools.LaunchTest

c="$(mutate nv_ignores_nodevfiles kernels/templates/launch.sh \
    '&& [ "${CUDA_VISIBLE_DEVICES:-}" != NoDevFiles ] \' '&& true \')"
expect_failure nv_ignores_nodevfiles "launch.sh ignores CUDA_VISIBLE_DEVICES=NoDevFiles" unit_tests "$c" test_tools.LaunchTest

c="$(mutate nv_ignores_nvidia_smi kernels/templates/launch.sh \
    '&& nvidia-smi -L >/dev/null 2>&1; then' '&& true; then')"
expect_failure nv_ignores_nvidia_smi "launch.sh does not run nvidia-smi -L" unit_tests "$c" test_tools.LaunchTest

# ---- TMPDIR passed into the kernel and bound ---------------------------------------------------
c="$(mutate tmpdir_not_passed kernels/templates/launch.sh \
    '    export APPTAINERENV_TMPDIR="$TMPDIR"' '    :')"
expect_failure tmpdir_not_passed "launch.sh does not pass TMPDIR" unit_tests "$c" test_tools.LaunchTest

c="$(mutate tmpdir_not_bound kernels/templates/launch.sh \
    '    add_bind "$TMPDIR"' '    :')"
expect_failure tmpdir_not_bound "launch.sh does not bind TMPDIR" unit_tests "$c" test_tools.LaunchTest

# ---- the kernel's home directory -----------------------------------------------------------------
c="$(mutate home_not_given kernels/templates/launch.sh \
    '    home_option=(--home "$kernel_home")' '    :')"
expect_failure home_not_given "launch.sh does not give the kernel its own home" unit_tests "$c" test_tools.LaunchTest

c="$(mutate home_shared_by_kernels kernels/templates/launch.sh \
    'kernel_home="${MAGIC_KERNEL_HOME%/}/$KERNEL_NAME"' 'kernel_home="${MAGIC_KERNEL_HOME%/}"')"
expect_failure home_shared_by_kernels "kernels of different images share one home" unit_tests "$c" test_tools.LaunchTest

c="$(mutate home_xdg_not_named kernels/templates/launch.sh \
    '    export APPTAINERENV_XDG_CACHE_HOME="$kernel_home/.cache"' '    :')"
expect_failure home_xdg_not_named "launch.sh does not name XDG_CACHE_HOME" unit_tests "$c" test_tools.LaunchTest

c="$(mutate home_not_created kernels/templates/launch.sh \
    '    (umask 077 && mkdir -p "$kernel_home")' '    :')"
expect_failure home_not_created "launch.sh does not create the kernel's home" unit_tests "$c" test_tools.LaunchTest

c="$(mutate home_not_private kernels/templates/launch.sh \
    '    (umask 077 && mkdir -p "$kernel_home")' '    (umask 022 && mkdir -p "$kernel_home")')"
expect_failure home_not_private "the kernel's home is readable by others" unit_tests "$c" test_tools.LaunchTest

# ---- the same three conditions in magic-render ----------------------------------------------
c="$(mutate render_nv_ignores_tier kernels/magic_workbench.py \
    '    if not tier_gpu:
        return False' '    pass')"
expect_failure render_nv_ignores_tier "magic-render ignores the tier's gpu flag" unit_tests "$c" test_tools.RenderTest

c="$(mutate render_nv_ignores_nodevfiles kernels/magic_workbench.py \
    'if environ.get("CUDA_VISIBLE_DEVICES") == "NoDevFiles":' 'if False:')"
expect_failure render_nv_ignores_nodevfiles "magic-render ignores NoDevFiles" unit_tests "$c" test_tools.RenderTest

c="$(mutate render_nv_ignores_nvidia_smi kernels/magic_workbench.py \
    'return result.returncode == 0' 'return True')"
expect_failure render_nv_ignores_nvidia_smi "magic-render ignores a failing nvidia-smi" unit_tests "$c" test_tools.RenderTest

# ---- magic-render --assemble runs the run's rebuild script and honours its exit status -------
c="$(mutate render_skips_rebuild_script bin/magic-render \
    '["bash", REBUILD_SCRIPT]' '["true"]')"
expect_failure render_skips_rebuild_script "magic-render does not run the rebuild script" unit_tests "$c" test_tools.RenderTest test_tools.RenderRunTest

c="$(mutate render_ignores_rebuild_status bin/magic-render \
    '            if status != 0:
                if report_state(run.report) != before_report:' '            if False:
                if report_state(run.report) != before_report:')"
expect_failure render_ignores_rebuild_status "magic-render ignores the rebuild script's exit status" unit_tests "$c" test_tools.RenderTest test_tools.RenderRunTest

# ---- session isolation of magic-lab (workstation) -------------------------------------------
if [ -n "$site_env" ] && [ -n "$manifest" ]; then
    session() {
        local copy="$1"
        python3 "$copy/tests/tools/check_session.py" --site-env "$site_env" --manifest "$manifest" \
            --work "$copy/session-check" --bin "$copy/bin" --only isolation
    }
    c="$(mutate lab_no_isolation bin/magic-lab \
        'export JUPYTER_DATA_DIR="$SESSION/data"' ': no data folder of its own')"
    python3 - "$c/bin/magic-lab" <<'PY'
import sys
path = sys.argv[1]
text = open(path).read()
assert text.count("for name in kernel_names)") == 1
open(path, "w").write(text.replace("for name in kernel_names)", "for name in [])"))
PY
    expect_failure lab_no_isolation "no per-session data folder and no allowed_kernelspecs" session "$c"

    c="$(mutate lab_shared_data_dir bin/magic-lab \
        'export JUPYTER_DATA_DIR="$SESSION/data"' ': no data folder of its own')"
    expect_failure lab_shared_data_dir "JUPYTER_DATA_DIR not per session" session "$c"

    c="$(mutate lab_shared_runtime_dir bin/magic-lab \
        'export JUPYTER_RUNTIME_DIR="$SESSION/runtime"' ': no runtime folder of its own')"
    expect_failure lab_shared_runtime_dir "JUPYTER_RUNTIME_DIR not per session" session "$c"

    c="$(mutate lab_user_config_dir bin/magic-lab \
        'export JUPYTER_CONFIG_DIR="$SESSION/config"' ': no configuration folder of its own')"
    expect_failure lab_user_config_dir "JUPYTER_CONFIG_DIR not per session" session "$c"

    c="$(mutate lab_shared_tmpdir bin/magic-lab \
        'export TMPDIR="$SESSION/tmp"' ': no temporary folder of its own')"
    expect_failure lab_shared_tmpdir "TMPDIR not per session" session "$c"

    c="$(mutate lab_extends_jupyter_path bin/magic-lab \
        'export JUPYTER_PATH="$RELEASE_JUPYTER_DATA"' 'export JUPYTER_PATH="$RELEASE_JUPYTER_DATA:${{JUPYTER_PATH:-}}"')"
    expect_failure lab_extends_jupyter_path "JUPYTER_PATH extends the caller's instead of replacing it" session "$c"

    c="$(mutate lab_native_kernel bin/magic-lab \
        '--KernelSpecManager.ensure_native_kernel=False' '--KernelSpecManager.ensure_native_kernel=True')"
    expect_failure lab_native_kernel "ensure_native_kernel=True" session "$c"

    c="$(mutate lab_no_allowed_list bin/magic-lab \
        'for name in kernel_names)' 'for name in [])')"
    expect_failure lab_no_allowed_list "no allowed_kernelspecs" session "$c"

    c="$(mutate lab_no_kernel_home bin/magic-lab \
        'export MAGIC_KERNEL_HOME="$SESSION/home"' ':')"
    expect_failure lab_no_kernel_home "MAGIC_KERNEL_HOME not set for the kernels" session "$c"

    c="$(mutate lab_news_address bin/magic-lab \
        '--LabApp.news_url=None' '--LabApp.news_url=https://news.invalid/feed.xml')"
    expect_failure lab_news_address "JupyterLab has a news address" session "$c"

    c="$(mutate lab_update_check bin/magic-lab \
        '--LabApp.check_for_updates_class=jupyterlab.NeverCheckForUpdate' \
        '--LabApp.check_for_updates_class=jupyterlab.handlers.announcements.CheckForUpdate')"
    expect_failure lab_update_check "JupyterLab's update check left on" session "$c"
else
    echo "(session isolation mutations skipped: pass --site-env and --manifest)"
fi

echo "$((count - missed)) of $count mutations caught"
[ "$missed" -eq 0 ]
