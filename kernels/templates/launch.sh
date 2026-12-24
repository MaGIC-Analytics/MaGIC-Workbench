#!/usr/bin/env bash
# Jupyter kernel "@DISPLAY_NAME@".
#
# Starts the kernel with Apptainer inside the container image
#   @IMAGE_REFERENCE@
# so that notebook code runs in the same image as the pipeline step it belongs to.
# Written by magic-deploy-kernels for the pipeline release
#   @PIPELINE@ @PIPELINE_VERSION@
# Run that tool again instead of editing this file.
#
# Jupyter calls it as: @USAGE@
#
# MAGIC_KERNEL_HOME=DIR   the kernel's home directory is DIR/@KERNEL_NAME@ instead of the
#                         caller's (magic-lab sets it to a folder of the session)
# MAGIC_BLAS_THREADS=N    threads of OpenMP, OpenBLAS and MKL inside the kernel (default 1)
# MAGIC_KERNEL_DRY_RUN=1  print what would run and exit: first every APPTAINERENV_ variable
#                         as NAME=value, then the apptainer command, one argument per line
set -euo pipefail

# ---------------------------------------------------------------------------------------------
# Values fixed when the release was deployed
# ---------------------------------------------------------------------------------------------
KERNEL_NAME=@KERNEL_NAME@
IMAGE_FILE=@IMAGE_FILE@
TIER_GPU=@TIER_GPU@
BIND_ROOTS=@BIND_ROOTS@
MODEL_CACHE=@MODEL_CACHE@
CONNECTION_FILE=@CONNECTION_FILE@

# ---------------------------------------------------------------------------------------------
# The image file must exist
# ---------------------------------------------------------------------------------------------
if [ ! -f "$IMAGE_FILE" ]; then
    echo "launch.sh: image file not found: $IMAGE_FILE (run magic-deploy-kernels)" >&2
    exit 1
fi

# ---------------------------------------------------------------------------------------------
# Environment inside the container
#
# apptainer exec --cleanenv starts the kernel with the image's own environment only, and a
# variable the image sets wins over the host's. A value reaches the kernel only as
# APPTAINERENV_<NAME>, which overrides both. Each variable below is passed that way.
# ---------------------------------------------------------------------------------------------

# CUDA_VISIBLE_DEVICES: SLURM confines a job to its allocated GPUs through this variable;
# without it the kernel would see every GPU of the node. Passed only when set (an empty value
# is passed too: it hides every GPU).
if [ -n "${CUDA_VISIBLE_DEVICES+set}" ]; then
    export APPTAINERENV_CUDA_VISIBLE_DEVICES="$CUDA_VISIBLE_DEVICES"
fi

# SLURM_CPUS_PER_TASK: the number of cores the job reserved, for code that starts worker
# processes explicitly. Passed only when set.
if [ -n "${SLURM_CPUS_PER_TASK+set}" ]; then
    export APPTAINERENV_SLURM_CPUS_PER_TASK="$SLURM_CPUS_PER_TASK"
fi

# OMP_NUM_THREADS, OPENBLAS_NUM_THREADS, MKL_NUM_THREADS: one thread unless the user asks for
# more with MAGIC_BLAS_THREADS. Passed explicitly because the cleaned environment would drop a
# host value and the image's own value would win over it.
blas_threads="${MAGIC_BLAS_THREADS:-1}"
case "$blas_threads" in
    ''|*[!0-9]*|0*)
        echo "launch.sh: MAGIC_BLAS_THREADS must be a positive integer, not '$blas_threads'" >&2
        exit 1
        ;;
esac
export APPTAINERENV_OMP_NUM_THREADS="$blas_threads"
export APPTAINERENV_OPENBLAS_NUM_THREADS="$blas_threads"
export APPTAINERENV_MKL_NUM_THREADS="$blas_threads"

# R_LIBS_USER: a library folder that does not exist, so R never loads packages from a
# library in the home directory.
export APPTAINERENV_R_LIBS_USER=/.Rlibs

# PYTHONNOUSERSITE: the same for Python's per-user site-packages in the home directory.
export APPTAINERENV_PYTHONNOUSERSITE=1

# Home directory. With MAGIC_KERNEL_HOME set, the kernel's home is a folder of its own,
# $MAGIC_KERNEL_HOME/<kernel name>, and the caller's home is not mounted. Whatever a tool
# writes below ~ (compiled CuPy kernels, Numba, Matplotlib and fontconfig caches, IPython
# history, model folders) then stays in that folder, and IPython start-up files of the
# caller's home are not run. The XDG folders are named too, so that a value set in the image
# cannot point anywhere else. Kernels of different images never share the folder.
# Without MAGIC_KERNEL_HOME Apptainer mounts the caller's home, as it does by default.
kernel_home=""
home_option=()
if [ -n "${MAGIC_KERNEL_HOME:-}" ]; then
    case "$MAGIC_KERNEL_HOME" in
        /*) ;;
        *)
            echo "launch.sh: MAGIC_KERNEL_HOME must be an absolute path, not '$MAGIC_KERNEL_HOME'" >&2
            exit 1
            ;;
    esac
    kernel_home="${MAGIC_KERNEL_HOME%/}/$KERNEL_NAME"
    home_option=(--home "$kernel_home")
    export APPTAINERENV_XDG_CACHE_HOME="$kernel_home/.cache"
    export APPTAINERENV_XDG_CONFIG_HOME="$kernel_home/.config"
    export APPTAINERENV_XDG_DATA_HOME="$kernel_home/.local/share"
fi

# TMPDIR: the caller's temporary folder (a session folder of magic-lab, or the job's local
# scratch). Apptainer maps the container's /tmp to the node's /tmp, so without this the
# kernel's temporary files (R's tempdir(), Python's tempfile) land on the node-local /tmp.
# Passed only when set; the folder is bound below so that it exists inside.
if [ -n "${TMPDIR:-}" ]; then
    export APPTAINERENV_TMPDIR="$TMPDIR"
fi

# MAGIC_MODEL_CACHE: where notebooks find pretrained models. Passed only when the site has a
# model cache.
if [ -n "$MODEL_CACHE" ]; then
    export APPTAINERENV_MAGIC_MODEL_CACHE="$MODEL_CACHE"
fi

# ---------------------------------------------------------------------------------------------
# GPU: --nv only when all three hold
#   1. the tier uses a GPU;
#   2. CUDA_VISIBLE_DEVICES is not NoDevFiles (what SLURM sets in a job without a GPU);
#   3. nvidia-smi -L succeeds (a driver and at least one device are present).
# ---------------------------------------------------------------------------------------------
nv=()
if [ "$TIER_GPU" = 1 ] \
    && [ "${CUDA_VISIBLE_DEVICES:-}" != NoDevFiles ] \
    && nvidia-smi -L >/dev/null 2>&1; then
    nv=(--nv)
fi

# ---------------------------------------------------------------------------------------------
# Binds, each at the same path inside: the folder of the connection file, TMPDIR (when set),
# the site's data and scratch roots, the current working directory (the notebook's folder),
# the model cache read-only. A folder that does not exist on this machine is skipped.
# ---------------------------------------------------------------------------------------------
binds=()
bound=":"
add_bind() {
    local path="$1" mode="${2:-}"
    case "$bound" in *":$path:"*) return 0 ;; esac
    if [ ! -d "$path" ]; then
        echo "launch.sh: not bound, no such folder: $path" >&2
        return 0
    fi
    bound="${bound}${path}:"
    if [ -n "$mode" ]; then
        binds+=(--bind "$path:$path:$mode")
    else
        binds+=(--bind "$path")
    fi
}
add_bind "$(dirname "$CONNECTION_FILE")"
if [ -n "${TMPDIR:-}" ]; then
    add_bind "$TMPDIR"
fi
IFS=: read -r -a roots <<< "$BIND_ROOTS"
for root in ${roots[@]+"${roots[@]}"}; do
    if [ -n "$root" ] && [ "$root" != "$MODEL_CACHE" ]; then
        add_bind "$root"
    fi
done
add_bind "$PWD"
if [ -n "$MODEL_CACHE" ]; then
    add_bind "$MODEL_CACHE" ro
fi

# ---------------------------------------------------------------------------------------------
# The kernel
# ---------------------------------------------------------------------------------------------
command=(apptainer exec --cleanenv ${nv[@]+"${nv[@]}"} ${home_option[@]+"${home_option[@]}"}
         ${binds[@]+"${binds[@]}"} "$IMAGE_FILE"
         @KERNEL_COMMAND@)

if [ "${MAGIC_KERNEL_DRY_RUN:-0}" = 1 ]; then
    while IFS= read -r name; do
        printf '%s=%s\n' "$name" "${!name}"
    done < <(compgen -e | grep '^APPTAINERENV_' | LC_ALL=C sort)
    printf '%s\n' "${command[@]}"
    exit 0
fi
if [ -n "$kernel_home" ]; then
    (umask 077 && mkdir -p "$kernel_home")
fi
exec "${command[@]}"
