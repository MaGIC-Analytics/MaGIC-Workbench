# Cluster runbook: bring up the MaGIC workbench on a SLURM cluster and prove it

This runbook installs the workbench on a cluster's shared storage and proves it there with the
verification workflow: the container images become Jupyter kernels, the workflow runs on a GPU
node with Apptainer from those same image files, a script judges the run, and an interactive
session on the run is checked by hand.

How to use it:

- Paste one numbered block at a time into a **bash** shell, as the block says (login node, inside
  a job, or your own computer), and compare what you see with **Expect**. When it differs, follow
  **If not** and stop there.
- Every block can be run again. No block deletes anything. Blocks marked **read-only** only look.
- In every new shell (a new login, a `tmux` window, after a disconnect), run blocks 1 and 3 again
  first: they set the shell variables the other blocks use.
- Nothing in this document names a cluster. Paths, partitions and hosts come from two private
  files of the site: the site file of the tools (`MAGIC_SITE_ENV`) and the variables of block 1.

Contents: 1 variables, 2 checkouts, 3 site values, 4 preflight on the login node, 5 preflight
on compute nodes, 6 micromamba, 7 host environment, 8 images and kernels, 9 kernel check,
10 batch run, 11 verdict, 12 zero re-pull, 13 second run with `-resume`, 14 copy-back,
15 interactive session, 16 what to send back, 17 optional batch run without the GPU, then
[When a block fails](#when-a-block-fails).

**GPU isolation.** On a cluster where SLURM does not confine devices to a job, a job sees every
GPU of its node in `nvidia-smi` and is restricted only by `CUDA_VISIBLE_DEVICES`. This runbook
therefore judges isolation by the device counts that CuPy and PyTorch report inside the
container (one each), never by `nvidia-smi`.

---

## 1. Variables

Login node. Sets the seven variables the blocks use, then shows each.

The site keeps them in a private file of export lines (in its configuration repository); source
that file (replace the `<...>` placeholder in the first line with its path), or set them by hand:

| Variable | Value |
|---|---|
| `MAGIC_CONFIGS` | the clone of the site's private configuration repository |
| `MAGIC_WORKBENCH` | the clone of MaGIC-Workbench |
| `MAGIC_MODULES` | the clone of MaGIC-Modules, beside the workbench clone and named `magic-modules` |
| `MAGIC_SITE_ENV` | the site file of the tools (`KEY=value` lines; see the README) |
| `NEXTFLOW` | the Nextflow executable |
| `MAGIC_SITE_PROFILES` | the site configuration's profiles for this run, comma-separated |
| `MAGIC_RUN_ROOT` | a folder for verification runs, below one of the site's bind roots |

```bash
source <the site's private variables file>      # or: export MAGIC_CONFIGS=... and so on, by hand
export MAGIC_CONFIGS MAGIC_WORKBENCH MAGIC_MODULES MAGIC_SITE_ENV NEXTFLOW MAGIC_SITE_PROFILES MAGIC_RUN_ROOT
for v in MAGIC_CONFIGS MAGIC_WORKBENCH MAGIC_MODULES MAGIC_SITE_ENV NEXTFLOW MAGIC_SITE_PROFILES MAGIC_RUN_ROOT; do
    printf '%-20s %s\n' "$v" "${!v:-NOT SET}"
done
# names of this verification run (block 10 uses them; choose a new RUN_DIR for a fresh run)
export RUN_DIR="$MAGIC_RUN_ROOT/verification-1"
export LAUNCH_DIR="$RUN_DIR.launch" WORK_DIR="$RUN_DIR.work"
export MANIFEST="$MAGIC_WORKBENCH/verification/assets/magic_kernels.json"
echo "run folder: $RUN_DIR"
```

**Expect:** seven lines with a value each (none says `NOT SET`), then the run folder.

**If not:** set the missing variable by hand (`export NAME=value`) and run the block again.

---

## 2. Checkouts

Login node, with network access to GitHub. The workflow includes two modules of MaGIC-Modules by
relative path (`../../magic-modules/...` from `verification/`), so the two clones sit side by side
and the modules clone is named `magic-modules`. MaGIC-Modules is used at the commit the
workbench's continuous integration pins (`MAGIC_MODULES_SHA` in `.github/workflows/ci.yml`).
These are git commands you run; the first part clones only what is missing, the check after it
only looks.

```bash
cd "$(dirname "$MAGIC_WORKBENCH")"
[ -d "$MAGIC_WORKBENCH/.git" ] || git clone https://github.com/MaGIC-Analytics/MaGIC-Workbench.git "$MAGIC_WORKBENCH"
[ -d "$MAGIC_MODULES/.git" ] || git clone https://github.com/MaGIC-Analytics/MaGIC-Modules.git "$MAGIC_MODULES"
PIN="$(sed -n 's/^ *MAGIC_MODULES_SHA: *\([0-9a-f]\{40\}\).*/\1/p' "$MAGIC_WORKBENCH/.github/workflows/ci.yml")"
echo "pinned MaGIC-Modules commit: ${PIN:-NOT FOUND}"
git -C "$MAGIC_MODULES" fetch --quiet origin
git -C "$MAGIC_MODULES" checkout --quiet --detach "$PIN"
```

Then the check (**read-only**):

```bash
PIN="$(sed -n 's/^ *MAGIC_MODULES_SHA: *\([0-9a-f]\{40\}\).*/\1/p' "$MAGIC_WORKBENCH/.github/workflows/ci.yml")"
echo "workbench $(git -C "$MAGIC_WORKBENCH" rev-parse HEAD)  changes: $(git -C "$MAGIC_WORKBENCH" status --porcelain | wc -l)"
echo "modules   $(git -C "$MAGIC_MODULES" rev-parse HEAD)  changes: $(git -C "$MAGIC_MODULES" status --porcelain | wc -l)"
[ "$(git -C "$MAGIC_MODULES" rev-parse HEAD)" = "$PIN" ] && echo "modules at the pinned commit" || echo "modules NOT at the pinned commit $PIN"
[ "$(cd "$MAGIC_WORKBENCH/.." && pwd -P)" = "$(cd "$MAGIC_MODULES/.." && pwd -P)" ] && [ "$(basename "$MAGIC_MODULES")" = magic-modules ] \
    && echo "side by side: ok" || echo "NOT side by side, or not named magic-modules"
ls "$MAGIC_MODULES/modules/magic/quarto/stage/main.nf" "$MAGIC_MODULES/modules/magic/quarto/assemble/assets/theme/rebuild_report.sh"
```

**Expect:** two commit lines with `changes: 0`, `modules at the pinned commit`, `side by side: ok`,
and the two module files listed.

**If not:** `NOT FOUND` or a failing `checkout`: the pinned commit is not on GitHub yet, or the
fetch failed (see the network checks of block 4). Not side by side: clone MaGIC-Modules again
beside the workbench as `magic-modules` and set `MAGIC_MODULES` to it. Local changes: do not use
that clone for the verification.

---

## 3. Site values

Login node, **read-only**. Reads the site file with the tools' own parser (the tools read the
file, they never run it) and sets the shell variables of its keys, the host environment prefix,
the release folder, and the job options of the short check jobs (the site's partition, account
and GPU request; nothing else is assumed). This is also the check that the site file parses.

```bash
site_values="$(python3 -B - "$MAGIC_WORKBENCH/kernels" "$MAGIC_SITE_ENV" "$MANIFEST" <<'PY'
import json, shlex, sys
sys.path.insert(0, sys.argv[1])
import magic_workbench as mw
try:
    site = mw.load_site(sys.argv[2])
except mw.WorkbenchError as exc:
    sys.exit(str(exc))
for key in sorted(mw.SITE_KEYS):
    print("%s=%s" % (key, shlex.quote(site.values.get(key, ""))))
with open(sys.argv[3]) as handle:
    manifest = json.load(handle)
print("HOST_PREFIX=%s" % shlex.quote(site.host_prefix()))
print("RELEASE=%s" % shlex.quote(site.release_dir(manifest["pipeline"], manifest["pipeline_version"])))
PY
)" && eval "$site_values" && export HOST_PREFIX RELEASE && printf '%s\n' "$site_values"
ACCOUNT_OPT=(); [ -n "$MAGIC_LAB_ACCOUNT" ] && ACCOUNT_OPT=(--account="$MAGIC_LAB_ACCOUNT")
read -r -a GPU_REQUEST <<< "$MAGIC_LAB_GPU_REQUEST"
CPU_JOB=(--job-name=magic-check ${MAGIC_LAB_PARTITION_CPU:+--partition="$MAGIC_LAB_PARTITION_CPU"} "${ACCOUNT_OPT[@]}")
GPU_JOB=(--job-name=magic-check ${MAGIC_LAB_PARTITION_GPU:+--partition="$MAGIC_LAB_PARTITION_GPU"} "${ACCOUNT_OPT[@]}" "${GPU_REQUEST[@]}")
echo "CPU check jobs: srun ${CPU_JOB[*]}"
echo "GPU check jobs: srun ${GPU_JOB[*]}"
```

**Expect:** the twelve `MAGIC_...=` keys of the site file (empty ones as `''`), `HOST_PREFIX=`
ending in `host/jupyterlab-<version>`, `RELEASE=` ending in
`releases/magic-workbench-verification/1.0.0`, and the two `srun` option lines.

**If not:** lines starting `site file ...` name each problem of the site file (unknown key, a
character that is not allowed, a value of the wrong form, or a file every user can write); fix the
file and run the block again. `No such file`: block 2 is not done.

---

## 4. Preflight on the login node

Login node, **read-only**. Versions, user namespaces, the Nextflow and Python minimums, outbound
network, and where Apptainer keeps its temporary and cache files.

```bash
apptainer --version
sinfo --version
echo "max_user_namespaces=$(cat /proc/sys/user/max_user_namespaces)"
unshare --user --map-root-user true && echo "user namespaces: usable" || echo "user namespaces: NOT usable"
need="$(sed -n "s/^ *nextflowVersion *= *'!>=\([0-9.]*\)'.*/\1/p" "$MAGIC_WORKBENCH/verification/nextflow.config")"
have="$("$NEXTFLOW" -version 2>/dev/null | sed -n 's/.*version \([0-9][0-9.]*\).*/\1/p' | head -n 1)"
printf '%s\n%s\n' "$need" "$have" | sort -V -C && echo "Nextflow $have >= $need: ok" || echo "Nextflow '$have' is older than $need"
python3 -c 'import sys; v = sys.version_info; print("python3 %d.%d.%d: %s" % (v[0], v[1], v[2], "ok" if v >= (3, 8) else "TOO OLD, need 3.8"))'
eval "$(grep -E '^QUARTO_(VERSION|URL)=' "$MAGIC_WORKBENCH/host_env/install.sh")"
for url in https://ghcr.io/v2/ https://registry-1.docker.io/v2/ \
           https://conda.anaconda.org/conda-forge/noarch/repodata.json "$QUARTO_URL"; do
    printf 'HTTP %s  %s\n' "$(curl -sS -o /dev/null -I -L -m 30 -w '%{http_code}' "$url" 2>&1)" "$url"
done
for v in APPTAINER_TMPDIR APPTAINER_CACHEDIR; do
    if [ -n "${!v:-}" ]; then
        printf '%s=%s  ' "$v" "${!v}"; df -h --output=avail "${!v}" | tail -n 1
    else
        echo "$v is not set"
    fi
done
```

**Expect:**

- an `apptainer version` line (the workbench is tested with 1.6.0) and a `slurm` version line;
- `max_user_namespaces` greater than 0 and `user namespaces: usable` (Apptainer without setuid
  runs containers in user namespaces);
- `Nextflow <version> >= 26.10.5: ok` and `python3 3.x.y: ok`;
- an HTTP status for each address: `401` or `405` for the two registries (they answer, but want
  a login for this request), `200` for conda-forge and for the Quarto release;
- both Apptainer variables set to folders on project storage, with free space. Converting the
  Python GPU image needs about 15 GB of temporary space; the cache holds the image layers.

**If not:** Nextflow too old or `python3` too old: report the versions; nothing below works
without them. No HTTP status (`000` or a curl error): that address is not reachable from the login
node; report which. An Apptainer variable not set: set both, to your own folders on project
storage (not `/tmp`, not your home), and add the same lines to `~/.bashrc` so jobs inherit them:

```bash
export APPTAINER_TMPDIR=<your folder on project storage>/apptainer/tmp
export APPTAINER_CACHEDIR=<your folder on project storage>/apptainer/cache
mkdir -p "$APPTAINER_TMPDIR" "$APPTAINER_CACHEDIR"
```

---

## 5. Preflight on compute nodes

Login node, submitting three short jobs (**read-only** on the nodes): a CPU node, a GPU node of
the session partitions, and a GPU node of the partition the batch run's GPU step goes to (read
from the site configuration). Each prints its node, `CUDA_VISIBLE_DEVICES`, the GPUs and driver,
user namespaces, and whether the node reaches the image registry.

```bash
probe='echo "node $(hostname)  CUDA_VISIBLE_DEVICES=${CUDA_VISIBLE_DEVICES-(unset)}"
if nvidia-smi -L >/dev/null 2>&1; then
    nvidia-smi --query-gpu=index,name,driver_version --format=csv,noheader
    driver="$(nvidia-smi --query-gpu=driver_version --format=csv,noheader | head -n 1)"
    printf "%s\n%s\n" 575.57.08 "$driver" | sort -V -C && echo "driver $driver: ok (575.57.08 or newer)" || echo "driver $driver: TOO OLD"
else
    echo "no GPU on this node (nvidia-smi -L fails)"
fi
echo "max_user_namespaces=$(cat /proc/sys/user/max_user_namespaces)"
curl -sS -o /dev/null -I -m 20 -w "ghcr.io answers HTTP %{http_code}\n" https://ghcr.io/v2/ || echo "ghcr.io NOT reachable from this node"'
GPU_QUEUE="$("$NEXTFLOW" -c "$MAGIC_CONFIGS/nextflow.config" config "$MAGIC_WORKBENCH/verification" \
    -profile "apptainer,$MAGIC_SITE_PROFILES" -flat 2>/dev/null \
    | sed -n "s/^process\.'withLabel:process_gpu'\.queue = '\(.*\)'\$/\1/p")"
echo "== CPU job";                          srun "${CPU_JOB[@]}" --time=00:05:00 --mem=1G bash -c "$probe"
echo "== GPU job, session partition";       srun "${GPU_JOB[@]}" --time=00:05:00 --mem=1G bash -c "$probe"
echo "== GPU job, batch GPU partition ${GPU_QUEUE:-(none set: skipped)}"
[ -n "$GPU_QUEUE" ] && srun --job-name=magic-check --partition="$GPU_QUEUE" "${ACCOUNT_OPT[@]}" "${GPU_REQUEST[@]}" \
    --time=00:05:00 --mem=1G bash -c "$probe"
```

**Expect:** for each job a `node` line. The CPU job: `no GPU on this node`. Each GPU job:
`CUDA_VISIBLE_DEVICES` set to one index, the node's GPUs listed (on a node that SLURM does not
confine, every GPU of the node appears; that is expected), `driver ...: ok`. All three:
`max_user_namespaces` greater than 0, and `ghcr.io answers HTTP 405` (or `401`).

**If not:** `driver ...: TOO OLD`: the CUDA 12.9 runtime of `magic-py-gpu-base` needs driver
575.57.08 or newer; report the node. `CUDA_VISIBLE_DEVICES=(unset)` in a GPU job: report it; the
kernels and the batch task would see every GPU. `ghcr.io NOT reachable`: run block 8 on the login
node. A CPU job that lands on a GPU node: see "a kernel sees every GPU" under
[When a block fails](#when-a-block-fails).

---

## 6. micromamba onto shared storage

Login node. Copies the `micromamba` binary out of the base image the MaGIC images are built from
(`mambaorg/micromamba:2.10.0-debian13-slim`, pinned by digest), through Apptainer, to the path the
site file names (`MAGIC_MICROMAMBA`). The host environment installer (block 7) uses it. Also
creates the model cache folder when the site file names one (kernels bind it read-only and say
`not bound, no such folder` at every start while it is missing).

```bash
mm_dir="$(dirname "$MAGIC_MICROMAMBA")"
mkdir -p "$mm_dir"
[ -z "$MAGIC_MODEL_CACHE" ] || mkdir -p "$MAGIC_MODEL_CACHE"
if [ ! -x "$MAGIC_MICROMAMBA" ]; then
    apptainer exec --cleanenv --no-home --bind "$mm_dir" \
        docker://mambaorg/micromamba@sha256:e1476182cd40eb1f7c0cfae4adec9bfd78f3d7f05c61368306abfdc8939c1198 \
        cp /bin/micromamba "$MAGIC_MICROMAMBA.partial" \
    && chmod 755 "$MAGIC_MICROMAMBA.partial" \
    && mv -n "$MAGIC_MICROMAMBA.partial" "$MAGIC_MICROMAMBA"
fi
ls -l "$MAGIC_MICROMAMBA"
"$MAGIC_MICROMAMBA" --version
```

**Expect:** a file of about 19 MB, `-rwxr-xr-x`, and the version `2.10.0`. A second run keeps the
file and prints the same.

**If not:** an Apptainer error about the image: check the registry line of block 4 and the
Apptainer variables. A `.partial` file left beside the target after a failure is overwritten by the
next run.

---

## 7. Host environment

Login node (it downloads about 100 MB of packages from conda-forge and the Quarto release). Installs
JupyterLab, Jupytext and Quarto from the workbench's lock file into
`<shared root>/host/jupyterlab-<version>`, read-only, unless that version is already installed.

```bash
mkdir -p "$(dirname "$HOST_PREFIX")"
if [ -f "$HOST_PREFIX/MAGIC_HOST_ENV" ]; then
    echo "host environment present: $HOST_PREFIX"
else
    bash "$MAGIC_WORKBENCH/host_env/install.sh" --prefix "$HOST_PREFIX" --micromamba "$MAGIC_MICROMAMBA" --read-only
fi
cat "$HOST_PREFIX/MAGIC_HOST_ENV"
"$HOST_PREFIX/bin/jupyter" lab --version
"$HOST_PREFIX/bin/jupytext" --version
"$HOST_PREFIX/bin/quarto" --version
```

**Expect:** `installed MaGIC host environment 1.0.0 at ...` (or `host environment present`), the
marker with `version=1.0.0`, `lock_sha256=...`, `quarto_version=1.11.9`, `quarto_sha256=...`,
then `4.7.0`, `1.19.8` and `1.11.9`. On a workstation the installation took about 15 s.

**If not:** `prefix already exists` without a marker file: an earlier installation was stopped
hard. Move that folder aside (`mv "$HOST_PREFIX" "$HOST_PREFIX.broken"`) and run the block again.
`micromamba failed` or `sha256 mismatch`: report the last lines.

---

## 8. Images and kernels

Converts the three images of the verification release into the image library
(`<shared root>/images/`, the folder the site configuration gives Nextflow as
`apptainer.libraryDir`) and writes the release's two wrapper kernels. Pulling and converting is
heavy (about 7.4 GB written, 15 GB of temporary space, a few minutes of several cores): run it in
a job when block 5 showed that compute nodes reach the registry, otherwise on the login node.
For orientation: on the first cluster deployment, converting the Python GPU image took about
11 minutes and each of the other two under 3 minutes.

First, on the login node (**read-only**):

```bash
"$MAGIC_WORKBENCH/bin/magic-deploy-kernels" --site-env "$MAGIC_SITE_ENV" --dry-run "$MANIFEST"
```

Then either in a job:

```bash
srun "${CPU_JOB[@]}" --cpus-per-task=4 --mem=16G --time=02:00:00 \
    "$MAGIC_WORKBENCH/bin/magic-deploy-kernels" --site-env "$MAGIC_SITE_ENV" "$MANIFEST"
```

or on the login node:

```bash
"$MAGIC_WORKBENCH/bin/magic-deploy-kernels" --site-env "$MAGIC_SITE_ENV" "$MANIFEST"
```

Then the listing (**read-only**):

```bash
ls -l "$MAGIC_SHARED_ROOT/images"
ls "$RELEASE/jupyter_data/kernels"
find "$RELEASE" -printf '%M %u:%g %p\n' | sort -k 3
```

**Expect:** the dry run lists three `convert` lines (`docker://ghcr.io/magic-analytics/...:1.0.0`),
five `new` files and the `apptainer.libraryDir` line. The deployment prints, per image,
`done in ... s` with sizes of about 6.5 GB (`magic-py-gpu-base`), 690 MB (`magic-r-sc-base`) and
180 MB (`magic-quarto-assemble`), then `read-only: <release>`, the `apptainer.libraryDir` value and
`host environment: <prefix>`. On a workstation from a local image store it took 95 s. Run again,
it prints `keep` for each image and `nothing to change`. The listing: three `.img` files named
`ghcr.io-magic-analytics-<image>-1.0.0.img`, the kernels `magic-py-gpu-base` and
`magic-r-sc-base`, folders `dr-xr-xr-x`, files `-r--r--r--`, the two `launch.sh` `-r-xr-xr-x`.

After an update of the MaGIC-Workbench checkout (`git pull`), run the deployment again: it keeps
every image and writes a `launch.sh` anew (`changed`) when the kernel launcher changed. Sessions
started before that keep the launcher they started with until their kernels are restarted.

**If not:** `conversion of ... failed`: read the Apptainer lines it shows; `no space left` means
the temporary folder is too small (block 4). `MAGIC_SHARED_ROOT is not a folder`: create it
(`mkdir -p`) with the permissions the core wants, then run again. `NOTE: host environment ...
is missing`: do block 7.

---

## 9. Kernel check

Login node, submitting one GPU job and one CPU job. In each, the launcher's dry run (what
`apptainer exec` would get) and a real start of each release kernel through its wrapper, as
JupyterLab starts it, running a short probe: interpreter version, `CUDA_VISIBLE_DEVICES`, and the
devices CuPy and PyTorch see. The probe files and one folder per start go to
`$MAGIC_RUN_ROOT/kernel-check/`.

```bash
export KERNEL_CHECK="$MAGIC_RUN_ROOT/kernel-check"
mkdir -p "$KERNEL_CHECK"
cat > "$KERNEL_CHECK/probe.py" <<'EOF'
import os, platform
print("Python", platform.python_version(), " CUDA_VISIBLE_DEVICES =", os.environ.get("CUDA_VISIBLE_DEVICES", "(unset)"))
try:
    import cupy
    print("CuPy devices:", cupy.cuda.runtime.getDeviceCount())
except Exception as err:
    print("CuPy devices: 0 (%s)" % type(err).__name__)
import torch
print("PyTorch devices:", torch.cuda.device_count() if torch.cuda.is_available() else 0)
EOF
cat > "$KERNEL_CHECK/probe.R" <<'EOF'
cat(R.version.string, " CUDA_VISIBLE_DEVICES =", Sys.getenv("CUDA_VISIBLE_DEVICES", "(unset)"), "\n")
cat("Python on PATH:", nzchar(Sys.which("python3")) || nzchar(Sys.which("python")), "\n")
EOF
cat > "$KERNEL_CHECK/kernels.sh" <<'EOF'
# Runs inside a job: the dry run of each launcher, then one start of each release kernel.
session="$(mktemp -d "$KERNEL_CHECK/start.XXXXXX")"
mkdir -p "$session/runtime" "$session/config" "$session/data" "$session/tmp"
export JUPYTER_PATH="$RELEASE/jupyter_data" JUPYTER_RUNTIME_DIR="$session/runtime" \
       JUPYTER_CONFIG_DIR="$session/config" JUPYTER_DATA_DIR="$session/data" TMPDIR="$session/tmp"
kernels="$RELEASE/jupyter_data/kernels"
cd "$KERNEL_CHECK"
echo "node $(hostname)  CUDA_VISIBLE_DEVICES=${CUDA_VISIBLE_DEVICES-(unset)}  (logs: $session)"
echo "--- dry run of the Python kernel"
MAGIC_KERNEL_DRY_RUN=1 "$kernels/magic-py-gpu-base/launch.sh" -f "$session/runtime/dry-run.json"
echo "--- dry run of the R kernel: --nv given?"
MAGIC_KERNEL_DRY_RUN=1 "$kernels/magic-r-sc-base/launch.sh" "$session/runtime/dry-run.json" | grep -x -- --nv || echo "no --nv"
echo "--- Python kernel"
"$HOST_PREFIX/bin/jupyter" run --kernel=magic-py-gpu-base probe.py 2>"$session/python-kernel.log"
echo "--- R kernel"
"$HOST_PREFIX/bin/jupyter" run --kernel=magic-r-sc-base probe.R 2>"$session/r-kernel.log"
EOF
echo "===== GPU job"; srun "${GPU_JOB[@]}" --cpus-per-task=2 --mem=16G --time=00:30:00 bash "$KERNEL_CHECK/kernels.sh"
echo "===== CPU job"; srun "${CPU_JOB[@]}" --cpus-per-task=2 --mem=16G --time=00:30:00 bash "$KERNEL_CHECK/kernels.sh"
```

**Expect, GPU job:**

- the dry run lists `APPTAINERENV_CUDA_VISIBLE_DEVICES=<the job's index>`, the thread
  variables `=1`, `APPTAINERENV_PYTHONNOUSERSITE=1`, `APPTAINERENV_R_LIBS_USER=/.Rlibs`,
  `APPTAINERENV_TMPDIR=...`, then `apptainer`, `exec`, `--cleanenv`, `--nv`, the `--bind` folders
  and the `magic-py-gpu-base` image file;
- the R dry run: `no --nv`;
- the Python kernel's own start-up note (`NOTE: When using the ipython kernel entry point ...`,
  `To connect another client ...`), which is harmless, then
  `Python 3.13.18  CUDA_VISIBLE_DEVICES = <the job's index>`, `CuPy devices: 1`,
  `PyTorch devices: 1`;
- `R version 4.5.3 ...  CUDA_VISIBLE_DEVICES = <the job's index>`, `Python on PATH: FALSE`.

**Expect, CPU job:** no `APPTAINERENV_CUDA_VISIBLE_DEVICES` line (or the value `NoDevFiles`), no
`--nv` in either dry run, `CuPy devices: 0 (CUDARuntimeError)`, `PyTorch devices: 0`, and the R
lines as above. The first Python start on a node can take a minute (the image is read from shared
storage); later starts take seconds.

**If not:** see [When a block fails](#when-a-block-fails): "a kernel sees every GPU" for a device
count above 1 or a device in the CPU job; "image file not found" for a missing library file. A
start that hangs or prints nothing: the log is `python-kernel.log` or `r-kernel.log` in the folder
the `node` line names.

---

## 10. Batch run

Login node. Runs the verification workflow from the workbench clone with Apptainer, the site
configuration given with `-c` and its profiles, `--expect_gpu true` (the Python step fails
without a GPU), the output in `$RUN_DIR`, the work folder beside it (`$WORK_DIR`) and Nextflow's
own files (log, resume cache) in `$LAUNCH_DIR`.

The Nextflow process must outlive your login session. Use a terminal multiplexer on the login
node: `tmux new -s magic-verify` (there, run blocks 1 and 3 again, then this block); detach with
`Ctrl-b d`; note the login node with `hostname` first, because you reattach on that same node with
`tmux attach -t magic-verify`. If the site runs Nextflow from a job instead, submit the same
command with `sbatch` in the way the site runs its pipelines.

First the resolved settings (**read-only**):

```bash
mkdir -p "$LAUNCH_DIR" && cd "$LAUNCH_DIR"
"$NEXTFLOW" -c "$MAGIC_CONFIGS/nextflow.config" config "$MAGIC_WORKBENCH/verification" \
    -profile "apptainer,$MAGIC_SITE_PROFILES" -flat \
    | grep -E "^apptainer\.|^process\.(executor|queue) |withLabel:process_gpu'\.(queue|clusterOptions|containerOptions)"
```

**Expect:** `apptainer.enabled = true`, `apptainer.ociAutoPull = false`,
`apptainer.libraryDir = '<shared root>/images'` (the folder of block 8),
`apptainer.envWhitelist` naming `CUDA_VISIBLE_DEVICES`, `process.executor = 'slurm'`, and for
`process_gpu` a queue, a GPU request in `clusterOptions` and `--nv` in `containerOptions`
(plain values, or closures that hold them and read `task.ext.use_gpu`).

**If not:** no `libraryDir` line, `libraryDir = null`, or another folder: the site configuration
does not use the image library (or the folder does not exist yet: block 8); the run would pull
every image again. No `envWhitelist` naming `CUDA_VISIBLE_DEVICES`: Nextflow starts each Apptainer
task with an empty environment (`env - PATH=...`), so the GPU task would not get its job's
`CUDA_VISIBLE_DEVICES` and, on a cluster that does not confine GPUs, would see every GPU of the
node; block 11 then fails. Report either before running.

Then the run:

```bash
cd "$LAUNCH_DIR"
if [ -e "$RUN_DIR" ]; then
    echo "$RUN_DIR exists: block 13 resumes it; for a fresh run set another RUN_DIR (block 1)"
else
    date '+%Y-%m-%d %H:%M:%S' > started
    "$NEXTFLOW" run "$MAGIC_WORKBENCH/verification/main.nf" -c "$MAGIC_CONFIGS/nextflow.config" \
        -profile "apptainer,$MAGIC_SITE_PROFILES" --expect_gpu true \
        --outdir "$RUN_DIR" -work-dir "$WORK_DIR"
fi
```

**Expect:** `Analysis PRJ042: 500 cells x 50 genes, seed 42; the Python GPU stage fails without a
CUDA device`, then five processes, each `1 of 1 ✔`: `MOCK_PY_GPU`, `STAGE_PY`, `MOCK_R_ANNDATA`,
`STAGE_R`, `QUARTO_ASSEMBLE`. The tasks themselves take about a minute; queue waits come on top
(on the first cluster deployment the five tasks took about two and a half minutes in all,
queue time included, on an idle partition).

**If not:** `MOCK_PY_GPU` fails with `--expect_gpu true, but no CUDA device is visible`: the GPU
step did not get a GPU (check the `process_gpu` lines above). Other failures: keep
`$LAUNCH_DIR/.nextflow.log` and the failing task's `.command.log` and `.command.err` (the path is in
the error message) for block 16.

Then, **read-only**, where the GPU step ran and what reached its container:

```bash
gpu_task="$(awk -F'\t' '$4 ~ /^MOCK_PY_GPU/ {print $3, $NF}' "$RUN_DIR/pipeline_info/execution_trace.txt")"
echo "MOCK_PY_GPU: SLURM job ${gpu_task% *}, task folder ${gpu_task#* }"
sacct -j "${gpu_task% *}" -X --format=JobID,Partition,NodeList,AllocTRES%60,State
grep -o 'apptainer exec [^"]*\.img' "${gpu_task#* }/.command.run"
grep -o 'APPTAINERENV_CUDA_VISIBLE_DEVICES=[^ ]*' "${gpu_task#* }/.command.run" || echo "CUDA_VISIBLE_DEVICES is NOT passed into the container"
cat "$RUN_DIR/secondary/PRJ042.mock_py_gpu/tables/PRJ042.gpu_diagnostics.tsv"
```

**Expect:** the job on the GPU partition with one GPU in `AllocTRES`, `COMPLETED`; the
`apptainer exec` line with `--nv` and an image file under `<shared root>/images/`; the match
`APPTAINERENV_CUDA_VISIBLE_DEVICES="$CUDA_VISIBLE_DEVICES"}` (Nextflow passes the job's value into
the container; without it the next line says `NOT passed`); in
the table `cuda_visible_devices` set to one index, `cupy_device_count 1`, `torch_device_count 1`,
`cupy_kernel compiled and ran`, `torch_cuda_op ran`.

---

## 11. Verdict

Login node, **read-only** on the run folder. `check_run.py` judges the run (standard-library
Python, no container): layout, both manifests, the GPU record, the R stage's record that no
Python was present, freeze hashes, each stage's record of the shared file, the params files'
paths, self-contained report pages, and the kernels file against the workflow's own. Its output is saved beside the run for block 14.

```bash
python3 "$MAGIC_WORKBENCH/tests/end_to_end/check_run.py" "$RUN_DIR" --expect-gpu | tee "$LAUNCH_DIR/check_run.txt"
```

**Expect:** 19 `PASS` lines and `all 19 checks passed`.

**If not:** each `FAIL <code>: <detail>` line says what is wrong; paste the whole output back
(block 16). A `FAIL gpu_cupy_one_device` with `4` (or the number of GPUs of the node) together
with `FAIL gpu_cuda_visible_devices_set` means the GPU task saw the whole node: see "a task sees
every GPU" under [When a block fails](#when-a-block-fails).

---

## 12. Zero re-pull

Login node, **read-only**. Shows that the run used the image library of block 8: Nextflow logged
no pull, the Apptainer cache folder of the site configuration got no new file since the run
started, and every task's `.command.run` starts its container from a library file.

```bash
cd "$LAUNCH_DIR"
grep -h 'Pulling Apptainer image' .nextflow.log* || echo "no pull line"
grep -h 'Apptainer found local library' .nextflow.log* | sed 's/.*path=//' | sort -u
cache="$("$NEXTFLOW" -c "$MAGIC_CONFIGS/nextflow.config" config "$MAGIC_WORKBENCH/verification" \
    -profile "apptainer,$MAGIC_SITE_PROFILES" -flat 2>/dev/null | sed -n "s/^apptainer\.cacheDir = '\(.*\)'\$/\1/p")"
echo "cache folder: ${cache:-(none)}; files newer than the run's start ($(cat started)):"
[ -n "$cache" ] && find "$cache" -newer started -type f -print | head
grep -ho 'apptainer exec [^"]*\.img' "$WORK_DIR"/*/*/.command.run | grep -o '[^ ]*\.img$' | sort | uniq -c
```

**Expect:** `no pull line` as the first line of the output (easy to miss when copying it); the
three library files (`<shared root>/images/...img`) that Nextflow
logged as found; no file listed under the cache folder line; three image files under `<shared root>/images/`, used by 5 tasks in all (2, 2 and 1).

**If not:** a `Pulling Apptainer image` line names the image that was not found in the library;
compare its file name with `ls "$MAGIC_SHARED_ROOT/images"`. A file in the cache folder can also
come from another pipeline run at the same time; report it with its time.

---

## 13. Second run with `-resume`

Login node (in the same `tmux` session as block 10). The same command with `-resume`; every task
comes from the cache.

```bash
cd "$LAUNCH_DIR"
"$NEXTFLOW" run "$MAGIC_WORKBENCH/verification/main.nf" -c "$MAGIC_CONFIGS/nextflow.config" \
    -profile "apptainer,$MAGIC_SITE_PROFILES" --expect_gpu true \
    --outdir "$RUN_DIR" -work-dir "$WORK_DIR" -resume
awk -F'\t' 'NR > 1 {print $5, $4}' "$RUN_DIR/pipeline_info/execution_trace.txt"
python3 "$MAGIC_WORKBENCH/tests/end_to_end/check_run.py" "$RUN_DIR" --expect-gpu | tail -n 1
```

**Expect:** five processes shown as `cached`, no job submitted, five trace lines `CACHED <process>`,
and `all 19 checks passed`.

**If not:** a task that runs again: something in its inputs, script or container changed between
the runs (a different checkout, a changed site configuration); report which task.

---

## 14. Copy-back

Login node. One small archive with what is judged off the cluster: the report pages,
`pipeline_info/`, the two bundles' manifests and tables, and the `check_run.py` output; no
`.h5ad`, no work folder. Then the line to copy it to your own computer.

```bash
cd "$MAGIC_RUN_ROOT"
tar -czf "$LAUNCH_DIR/copy-back.tar.gz" --exclude='*.h5ad' \
    "$(basename "$RUN_DIR")/secondary/report" "$(basename "$RUN_DIR")/pipeline_info" \
    "$(basename "$RUN_DIR")"/secondary/*/manifest.json "$(basename "$RUN_DIR")"/secondary/*/tables \
    "$(basename "$LAUNCH_DIR")/check_run.txt"
ls -lh "$LAUNCH_DIR/copy-back.tar.gz"
echo "on your own computer:  scp ${MAGIC_LAB_LOGIN_HOST:-<login host>}:$LAUNCH_DIR/copy-back.tar.gz ."
```

**Expect:** an archive of about 3 to 4 MB (the three report pages are about 11 MB unpacked), and
the `scp` line. On your own computer, `tar -xzf copy-back.tar.gz` and open
`<run>/secondary/report/index.html` in a browser with the network off: every page shows its
figures, fonts and tables.

---

## 15. Interactive session

### 15a. GPU session

Login node, then your own computer's terminal and browser. First record the report pages and the
notebooks as they are now (**read-only** on the run):

```bash
for p in "$RUN_DIR"/secondary/report/*.html; do
    printf '%s  %s\n' "$(grep -o 'data:image/png;base64,[^"]*' "$p" | md5sum | cut -c1-32)" "$(basename "$p")"
done | tee "$LAUNCH_DIR/figures-before.txt"
"$MAGIC_WORKBENCH/bin/magic-lab" "$RUN_DIR" --gpu --site-env "$MAGIC_SITE_ENV"
```

The first lines are one digest per report page of the figures embedded in it (pages are compared
by their figures and text, not byte for byte: a rebuild may order the embedded stylesheet
differently).

**Expect:** `job <id> submitted; waiting for JupyterLab`, the job's states, then
`MaGIC JupyterLab session: magic-workbench-verification 1.0.0`, the node, port and session folder,
the job number, the pinned images (two kernels and the report assembly, each at `1.0.0`), a
`Connect:` line `ssh -N -L <port>:<node>:<port> <login host>`, the URL with its token and
`Stop: scancel <job>`. Note the job number: `export LAB_JOB=<job>`.

On your own computer, run the printed `ssh -N -L ...` command (it prints nothing and keeps
running), then open the printed URL. Tick each item:

1. The launcher (File > New Launcher) offers exactly two kernels, "MaGIC Python GPU
   (magic-py-gpu-base)" and "MaGIC R single-cell (magic-r-sc-base)", and nothing else.
2. In the file browser, `secondary/notebooks/01_mock_py.qmd` opens as a notebook of cells (not as
   text), and the kernel name at the top right is "MaGIC Python GPU (magic-py-gpu-base)".
3. Run > Run All Cells: every cell runs without an error; two figures appear; the "GPU
   diagnostics" table shows `cupy_device_count 1` and `torch_device_count 1` (what the batch task
   saw).
4. The kernel itself: right-click in the notebook > New Console for Notebook, and run
   `import os, cupy; print(cupy.cuda.runtime.getDeviceCount(), os.environ.get("CUDA_VISIBLE_DEVICES"), os.path.expanduser("~"))`.
   It prints `1`, the session job's GPU index and the kernel's home: the session folder printed
   at the start, then `/home/magic-py-gpu-base` (not your own home).
5. Change one plot: in the embedding cell change `s=8` to `s=40`, run that cell (bigger points),
   then save (Ctrl-S).
6. `secondary/notebooks/02_mock_r.qmd` opens as cells on "MaGIC R single-cell (magic-r-sc-base)";
   Run All Cells runs without an error and shows two figures. Close it without changing anything
   (if JupyterLab asks, do not save).

Back on the login node, the edited notebook against the shipped one, and the R notebook
untouched (**read-only**):

```bash
diff "$MAGIC_WORKBENCH/verification/notebooks/01_mock_py.qmd" "$RUN_DIR/secondary/notebooks/01_mock_py.qmd"
diff <(sed -n '1,/^---$/p' "$MAGIC_WORKBENCH/verification/notebooks/01_mock_py.qmd") \
     <(sed -n '1,/^---$/p' "$RUN_DIR/secondary/notebooks/01_mock_py.qmd") && echo "front matter unchanged"
cmp "$MAGIC_WORKBENCH/verification/notebooks/02_mock_r.qmd" "$RUN_DIR/secondary/notebooks/02_mock_r.qmd" && echo "R notebook unchanged"
```

**Expect:** exactly one changed line (`s=8` became `s=40`), `front matter unchanged`,
`R notebook unchanged`.

Re-render the edited stage and rebuild the report, inside the session's job (so it runs on the
GPU node with the session's GPU):

```bash
srun --jobid="$LAB_JOB" --overlap "$MAGIC_WORKBENCH/bin/magic-render" --assemble \
    --site-env "$MAGIC_SITE_ENV" "$RUN_DIR/secondary/notebooks/01_mock_py.qmd"
for p in "$RUN_DIR"/secondary/report/*.html; do
    printf '%s  %s\n' "$(grep -o 'data:image/png;base64,[^"]*' "$p" | md5sum | cut -c1-32)" "$(basename "$p")"
done > "$LAUNCH_DIR/figures-after.txt"
diff "$LAUNCH_DIR/figures-before.txt" "$LAUNCH_DIR/figures-after.txt"
sed 's/<[^>]*>//g' "$RUN_DIR/secondary/report/01_mock_py.html" | grep -c 'xy\[:, 1\], s=40'
python3 "$MAGIC_WORKBENCH/tests/end_to_end/check_run.py" "$RUN_DIR" --expect-gpu | tail -n 1
```

**Expect:** `render 01_mock_py.qmd in ghcr.io/magic-analytics/magic-py-gpu-base:1.0.0 with --nv`
and Quarto's output, `freeze of 01_mock_py updated (record of 1 shared file(s))`, the rebuild's lines
(`rebuild_report: stage 01_mock_py: CDN script tags rewritten to _magic_theme/vendor/`,
`rebuild_report: 3 page(s) written to ../report, each self-contained`) and `report rebuilt: ...`;
the `diff` shows only the `01_mock_py.html` line changed (its figure); `grep` counts `2` (the
edited code line, folded in the page and in the page's source); `all 19 checks passed`. On a workstation this step took
about 30 s. In the browser, `secondary/report/01_mock_py.html` (open it with the
browser through the session URL, or after block 14 on your own computer) shows the bigger
points.

End the session and confirm the job is gone:

```bash
scancel "$LAB_JOB"
sleep 5; squeue -h -j "$LAB_JOB" 2>/dev/null | grep . || echo "job $LAB_JOB is gone"
sacct -j "$LAB_JOB" -X --format=JobID,State,Elapsed
```

**Expect:** `job <id> is gone`, the state `CANCELLED`. The `ssh -N -L` command on your computer
can then be stopped with Ctrl-C.

### 15b. CPU session

```bash
"$MAGIC_WORKBENCH/bin/magic-lab" "$RUN_DIR" --cpu --site-env "$MAGIC_SITE_ENV"
```

Connect as in 15a (new port and token). Open `01_mock_py.qmd`, open a console for it as in item 4
and run the same line, then end the session with `scancel` as above. Also, from the login node:

```bash
export LAB_JOB=<job of this session>
srun --jobid="$LAB_JOB" --overlap bash -c 'echo "CUDA_VISIBLE_DEVICES=${CUDA_VISIBLE_DEVICES-(unset)}";
    MAGIC_KERNEL_DRY_RUN=1 "$RELEASE/jupyter_data/kernels/magic-py-gpu-base/launch.sh" -f /dev/null | grep -x -- --nv || echo "no --nv"'
```

**Expect:** the console prints `0` (CuPy finds no device; it may print a `CUDARuntimeError`
instead, which is the same result) and the dry run prints `no --nv`. The notebook's cells still
run (on the CPU). On a cluster that does not confine GPUs, a CPU session that lands on a GPU
node has `CUDA_VISIBLE_DEVICES` unset: the dry run then shows `--nv` and the console prints the
node's number of GPUs. This is a known property of such a site, not a failure of this block; see
[GPU confinement](site_configuration.md#3-gpu-confinement) in the site configuration.

---

## 16. What to send back

Paste these, in this order, into one message:

1. Block 2: the check's output (two commits, pinned commit, side by side).
2. Block 3: the output, with the site file's values.
3. Block 4: the whole output.
4. Block 5: the whole output of the three jobs.
5. Block 6 and block 7: the last lines (version, marker, three versions).
6. Block 8: the deployment's output and the listing.
7. Block 9: the whole output of both jobs.
8. Block 10: the resolved settings, Nextflow's final lines, and the GPU step's lines.
9. Block 11: `check_run.txt`.
10. Block 12 and block 13: the whole output.
11. Block 14: the size of the archive; send the archive itself as well.
12. Block 15: the ticked checklist (say which item failed and how), the `diff` and `md5sum -c`
    output, the last line of `check_run.py`, and the CPU session's console and dry-run lines.
13. Block 17, when you ran it: the whole output.
14. For any block that did not match: the block number, its whole output and, for a Nextflow
    failure, `$LAUNCH_DIR/.nextflow.log`.

---

## 17. Optional: batch run without the GPU

For a site whose configuration lets a pipeline switch the GPU request off with `ext.use_gpu`
([Running a GPU step without a GPU](site_configuration.md#running-a-gpu-step-without-a-gpu)).
It needs blocks 1 and 3 in this shell and the release of block 8, and it leaves the run of
block 10 alone: it writes a run folder of its own. The verification workflow does not set
`ext.use_gpu`, so a small configuration file in the launch folder sets it to `false` for this
run. In a new shell, run the first of the three parts again before the others: it sets
`NOGPU_RUN` and changes nothing else.

Login node. First the file and the resolved settings:

```bash
export NOGPU_RUN="$MAGIC_RUN_ROOT/verification-no-gpu-1"
mkdir -p "$NOGPU_RUN.launch" && cd "$NOGPU_RUN.launch"
printf 'process {\n    withLabel: process_gpu {\n        ext.use_gpu = false\n    }\n}\n' > no_gpu.config
"$NEXTFLOW" -c "$MAGIC_CONFIGS/nextflow.config" -c no_gpu.config config "$MAGIC_WORKBENCH/verification" \
    -profile "apptainer,$MAGIC_SITE_PROFILES" -flat \
    | grep -E "withLabel:process_gpu'\.(queue|clusterOptions|containerOptions|ext\.use_gpu)"
```

**Expect:** `clusterOptions` and `containerOptions` as closures that read `task.ext.use_gpu`,
the `queue` line of block 10, and `process.'withLabel:process_gpu'.ext.use_gpu = false`.

**If not:** `clusterOptions` or `containerOptions` as a plain value (`= '--gpus=1'`, `= '--nv'`):
the site configuration, or one of its profiles, sets the request unconditionally and no pipeline
can switch it off; this block does not apply until that is changed.

Then the run (in `tmux`, as in block 10; without `--expect_gpu`, the Python step runs on the
CPU when it sees no device):

```bash
cd "$NOGPU_RUN.launch"
if [ -e "$NOGPU_RUN" ]; then
    echo "$NOGPU_RUN exists: for a fresh run set another NOGPU_RUN"
else
    "$NEXTFLOW" run "$MAGIC_WORKBENCH/verification/main.nf" -c "$MAGIC_CONFIGS/nextflow.config" -c no_gpu.config \
        -profile "apptainer,$MAGIC_SITE_PROFILES" \
        --outdir "$NOGPU_RUN" -work-dir "$NOGPU_RUN.work"
fi
```

**Expect:** `Analysis PRJ042: 500 cells x 50 genes, seed 42; the Python GPU stage runs on the CPU
when it sees no CUDA device`, then the five processes of block 10, each `1 of 1 ✔`.

Then, **read-only**, what the GPU step asked for and what it saw:

```bash
gpu_task="$(awk -F'\t' '$4 ~ /^MOCK_PY_GPU/ {print $3, $NF}' "$NOGPU_RUN/pipeline_info/execution_trace.txt")"
echo "MOCK_PY_GPU: SLURM job ${gpu_task% *}, task folder ${gpu_task#* }"
sacct -j "${gpu_task% *}" -X --format=JobID,Partition,NodeList,AllocTRES%60,State
grep '^#SBATCH' "${gpu_task#* }/.command.run" | grep -v -- ' -[Jo] '
grep -o 'apptainer exec [^"]*\.img' "${gpu_task#* }/.command.run"
grep -E '^(cupy_device_count|torch_device_count|gpu_visible)' "$NOGPU_RUN/secondary/PRJ042.mock_py_gpu/tables/PRJ042.gpu_diagnostics.tsv"
python3 "$MAGIC_WORKBENCH/tests/end_to_end/check_run.py" "$NOGPU_RUN" | tail -n 1
```

**Expect:** the job on a partition of the `queue` line above, `COMPLETED`, with no GPU
(`gres/gpu`) in `AllocTRES`; `#SBATCH` lines with the cores, time, memory and partition of
`process_gpu` and no GPU request (the same task of block 10 has the site's request there, for
example `#SBATCH --gpus=1`); the `apptainer exec` line without `--nv`; `cupy_device_count 0`,
`torch_device_count 0`, `gpu_visible false`; and `all 14 checks passed`.

**If not:** a GPU request among the `#SBATCH` lines, or `--nv` in the `apptainer exec` line: the
setting did not reach the task. Paste the resolved settings above, the two lines and the output
of `"$NEXTFLOW" -version`. A job that the scheduler refuses or leaves pending with a reason
that names the partition: the partition of `process_gpu` takes only jobs with a GPU; report it,
because a pipeline run with its GPU switched off would wait there too.

---

## When a block fails

**User namespaces missing** (block 4 or 5: `max_user_namespaces=0`, `user namespaces: NOT usable`,
or Apptainer: `Failed to create user namespace`). Apptainer without setuid needs them for every
container. Only the cluster administrators can enable them (`user.max_user_namespaces` above 0 on
every login and compute node). Nothing in this runbook works around it.

**No temporary space during image conversion** (block 6 or 8: `no space left on device`, or a
`mksquashfs` or `unpack` error). The conversion of `magic-py-gpu-base` writes about 15 GB of
temporary files. Point `APPTAINER_TMPDIR` at a folder on project storage with that much free space
(block 4), not at `/tmp`, and run the block again. Without `APPTAINER_TMPDIR`,
`magic-deploy-kernels` uses a temporary folder inside the image library, so the library's file
system needs the space. Partial files are hidden (`.<name>.partial`) and replaced by the next run.

**The image library folder is missing** (block 10: Nextflow stops naming `apptainer.libraryDir`,
or the resolved settings show no `libraryDir`; block 9 or 15: `launch.sh: image file not found`).
The library is created by `magic-deploy-kernels` (block 8): run it, then check
`ls "$MAGIC_SHARED_ROOT/images"`. The site configuration must name the same folder as
`apptainer.libraryDir`; `magic-deploy-kernels` prints the value it expects.

**A kernel sees every GPU of the node** (block 9 or 15: `CuPy devices` or `PyTorch devices` above
1, or a device in a CPU job). The wrapper kernel passes the job's `CUDA_VISIBLE_DEVICES` into the
container and adds `--nv` only when `nvidia-smi -L` succeeds and `CUDA_VISIBLE_DEVICES` is not
`NoDevFiles`. Check the job's own line: if `CUDA_VISIBLE_DEVICES=(unset)` in a GPU job, the GPU
request of the site file did not give the job a GPU; if a CPU job landed on a GPU node with
`CUDA_VISIBLE_DEVICES` unset, the CPU session partitions of the site file include GPU nodes and the
kernel there sees the whole node. Report the node and the two lines; the remedy is the site's
choice (CPU-only partitions for CPU sessions, or a GPU request for every session).

**A task sees every GPU of the node** (block 10 or 11: `cuda_visible_devices (unset)` and a device
count above 1 in `gpu_diagnostics.tsv`). Nextflow starts each Apptainer task with an empty
environment, so a task gets its job's `CUDA_VISIBLE_DEVICES` only when the site configuration lists
it in `apptainer.envWhitelist`. Add it there, then run block 10 with a new `RUN_DIR` (block 1).

**A closed port** (block 15: the browser cannot connect, or the `ssh -N -L` command says
`channel ... open failed: connect failed`). The tunnel goes from your computer through the login
host to the node and port that `magic-lab` printed. Check that the job is still running
(`squeue -j <job>`); that the `ssh` command is the one printed for this session (the port changes
every session); that nothing else on your computer uses that port (then use another local port:
`ssh -N -L 9999:<node>:<port> <login host>` and open the URL with `9999`). If the login node cannot
reach compute-node ports at all, report it with the output of
`curl -sS -m 5 -o /dev/null -w '%{http_code}\n' http://<node>:<port>/api/status` run on the login
node.

**`magic-lab` refuses to start** (it names a `magic-deploy-kernels` or installer command). The
release, an image file or the host environment is missing or differs from the run's
`magic_kernels.json`: run the command it prints (blocks 7 and 8).

**The session job ends before JupyterLab starts.** `magic-lab` prints the end of the session's
`job.log`; the whole log is in `$RUN_DIR/.magic-lab/<session>/job.log`.
