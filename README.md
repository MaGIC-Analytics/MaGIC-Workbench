# magic-workbench

Interactive notebook tooling of the Molecular and Genomics Informatics Core (MaGIC).

A MaGIC pipeline release pins its analysis images (the *tiers*) in a `magic_kernels.json` file.
This repository holds the tools that build on that file:

- deploy the release-pinned container images as Jupyter kernels on a cluster's shared storage,
  so that every notebook kernel runs inside the same image as the pipeline step it follows;
- start an interactive JupyterLab session inside one SLURM job, offering only the kernels of
  one pipeline release;
- re-render a stage notebook of a finished run inside its own tier image, and re-assemble the
  run's report.

JupyterLab itself runs from a thin, shared host environment with no analytical package in it.
Everything here is Bash and standard-library Python 3; no package is installed into the user's
Python.

## Layout

| Path | Content |
|---|---|
| `schemas/` | `magic_kernels.json` schema, its validator and the container parity checker for pipelines ([README](schemas/README.md)) |
| `host_env/` | the host JupyterLab environment: pinned specs, explicit lock, installer ([README](host_env/README.md)) |
| `bin/` | the command-line tools `magic-deploy-kernels`, `magic-lab`, `magic-render` (below) |
| `kernels/` | the templates of the generated `kernel.json` and `launch.sh`, the code shared by the tools, `site.env.example` |
| `tests/` | unit tests for `schemas/`, the installer test for `host_env/`, the tests of the tools ([README](tests/tools/README.md)), the end-to-end check `end_to_end/run_local.sh` (below) |
| `verification/` | a small Nextflow workflow that exercises the tiers, the stage renders and the report on synthetic data ([README](verification/README.md)) |
| `docs/` | operator and author documentation: the [cluster runbook](docs/cluster_runbook.md), what a [site configuration](docs/site_configuration.md) provides, how a pipeline [adopts the notebook foundation](docs/pipeline_adoption.md), and how to [try a package that is not in a tier image](docs/trying_new_packages.md) |
| `.github/workflows/` | continuous integration (below) |

## Site file

Every tool reads a site file, given with `--site-env FILE` or in `MAGIC_SITE_ENV`: plain
`KEY=value` lines that the tools parse (never run). Unknown keys, shell characters and a file
that every user can write are refused. [`kernels/site.env.example`](kernels/site.env.example)
lists the keys with a comment each:

| Key | Use |
|---|---|
| `MAGIC_SHARED_ROOT` | shared storage root (required): `images/`, `releases/`, `host/` |
| `MAGIC_BIND_ROOTS` | data and scratch roots bound into kernels and renders, `:`-separated |
| `MAGIC_MODEL_CACHE` | model cache, bound read-only, passed to kernels as `MAGIC_MODEL_CACHE` |
| `MAGIC_LAB_PARTITION_CPU`, `MAGIC_LAB_PARTITION_GPU`, `MAGIC_LAB_ACCOUNT` | SLURM partition and account of a session (empty: the cluster's defaults) |
| `MAGIC_LAB_GPU_REQUEST` | `sbatch` options of `magic-lab --gpu`, e.g. `--gres=gpu:1` |
| `MAGIC_LAB_CPUS`, `MAGIC_LAB_MEM`, `MAGIC_LAB_TIME` | cores, memory and time limit of a session job when `magic-lab` is run without `--cpus`, `--mem`, `--time` (empty: 4, 16G, 08:00:00) |
| `MAGIC_LAB_LOGIN_HOST` | login host named in the printed ssh tunnel command |
| `MAGIC_MICROMAMBA` | micromamba binary named in the host environment installer command |

## Shared storage

```
<shared_root>/images/ghcr.io-magic-analytics-<image>-<version>.img     (= Nextflow's apptainer.libraryDir)
<shared_root>/releases/<pipeline>/<pipeline_version>/magic_kernels.json
<shared_root>/releases/<pipeline>/<pipeline_version>/jupyter_data/kernels/<kernel_name>/kernel.json
<shared_root>/releases/<pipeline>/<pipeline_version>/jupyter_data/kernels/<kernel_name>/launch.sh
<shared_root>/host/jupyterlab-<host_env VERSION>/                       (host environment)
```

One image file serves Nextflow tasks and interactive kernels. Its name is the image reference
with any `scheme://` removed, `:` and `/` replaced by `-`, and `.img` appended: the file Nextflow
looks for in `apptainer.libraryDir` before it would pull.

## `magic-deploy-kernels`

```
magic-deploy-kernels [--site-env FILE] [--source registry|docker-daemon] [--dry-run] <magic_kernels.json>
```

Validates the manifest (exit 2 with the validator's lines when invalid), puts every tier image
and the assembly image into `<shared_root>/images/` once, writes the release tree with a copy of
the manifest and one wrapper kernel per tier, and makes the release read-only. `--source
registry` (default) converts `docker://ghcr.io/magic-analytics/<image>:<version>`;
`docker-daemon` reads the image of that name from the local Docker daemon. `--dry-run` prints
every action and changes nothing.

- An existing image file is kept and never deleted. A missing one is built under a hidden
  temporary name in the images folder and moved into place with a hard link that never
  overwrites (a rename where the file system has no hard links): runs at the same time cannot
  leave a partial file, the first to finish wins and the other discards its copy. Without
  `APPTAINER_TMPDIR` the conversion uses a temporary folder in the images folder; without
  `APPTAINER_CACHEDIR` it runs with `--disable-cache`.
- A rerun regenerates the kernelspecs and reports each file as `new`, `changed`, `unchanged`
  or `removed` (a kernel no longer in the manifest); unchanged files are not rewritten.
- It ends with the `apptainer.libraryDir` value for the Nextflow site configuration, and checks
  that the host environment of this checkout is installed (prints the installer command if not).

Each kernel is `kernel.json` (`display_name` and `language` from the manifest; `metadata` with
the image, version, image file and release) and `launch.sh`, which runs
`apptainer exec --cleanenv` on the image file:

- passes `CUDA_VISIBLE_DEVICES`, `SLURM_CPUS_PER_TASK` and `TMPDIR` when set, the three BLAS thread
  variables (`MAGIC_BLAS_THREADS`, default 1), `R_LIBS_USER=/.Rlibs`, `PYTHONNOUSERSITE=1` and
  `MAGIC_MODEL_CACHE` as `APPTAINERENV_<NAME>`;
- adds `--nv` only when the tier has `"gpu": true`, `CUDA_VISIBLE_DEVICES` is not `NoDevFiles`
  and `nvidia-smi -L` succeeds;
- with `MAGIC_KERNEL_HOME` set (a `magic-lab` session sets it), gives the kernel the home
  directory `$MAGIC_KERNEL_HOME/<kernel_name>` (`--home`, created with mode 700) and names
  `XDG_CACHE_HOME`, `XDG_CONFIG_HOME` and `XDG_DATA_HOME` below it; the caller's home is then
  not mounted. Without the variable Apptainer mounts the caller's home, as it does by default;
- binds the connection file's folder, `TMPDIR` (when set), the bind roots, the working
  directory and the model cache (read-only), each at the same path. Apptainer maps the
  container's `/tmp` to the node's `/tmp`; passing and binding `TMPDIR` keeps the kernel's
  temporary files in the caller's temporary folder (a `magic-lab` session's own);
- starts `python -m ipykernel` or `R --slave -e "IRkernel::main()"`.

`MAGIC_KERNEL_DRY_RUN=1 launch.sh …` prints the `APPTAINERENV_` variables and then the
`apptainer` command, one argument per line, instead of running it.

## `magic-lab`

```
magic-lab <run_dir> [--gpu|--cpu] [--cpus N] [--mem SIZE] [--time HH:MM:SS] [--local] [--site-env FILE]
```

Reads `<run_dir>/pipeline_info/magic_kernels.json` and refuses, naming the
`magic-deploy-kernels` command, when the release is not deployed or differs from the run's
manifest, when an image file is missing, or when the host environment is missing. Then it
submits one SLURM job (`sbatch`: `--cpus-per-task`, `--mem` and `--time` from the options, else
`MAGIC_LAB_CPUS`, `MAGIC_LAB_MEM` and `MAGIC_LAB_TIME` of the site file, else 4, 16G and
08:00:00; the site's partition and account when set; the site's GPU request with `--gpu`
only) that starts `jupyter lab --no-browser` from the host environment with the run
folder as its root. It waits for the server and prints the node, the port, the
`ssh -N -L <port>:<node>:<port> <login host>` command, the URL with its token, the pinned
images and `scancel <job>` to stop. `--local` runs the same start on the current machine
without SLURM, listening on 127.0.0.1, until Ctrl-C.

Kernel isolation: `JUPYTER_PATH` is the release's `jupyter_data`; `JUPYTER_DATA_DIR`,
`JUPYTER_RUNTIME_DIR`, `JUPYTER_CONFIG_DIR` and the server's `TMPDIR` are folders of the session;
`KernelSpecManager.allowed_kernelspecs` is the manifest's kernel names and
`KernelSpecManager.ensure_native_kernel=False`. Kernels inherit the session's `TMPDIR`, which
their `launch.sh` passes into the container. A kernel in `~/.local/share/jupyter/kernels`, in
`JUPYTER_PATH` or in the host environment never appears, and `~/.jupyter` is not read (nor are
the user's own JupyterLab settings).

Kernel home: a kernel's home directory is `<session folder>/home/<kernel_name>`, not the user's
home. Whatever a tool writes below `~` stays in the session: compiled CuPy kernels (`~/.cupy`),
the Numba, Matplotlib and fontconfig caches (`~/.cache`, `~/.config`), IPython's history and
profile, a model folder a package keeps in the home. Kernels of different images never share a
folder, two sessions never share one, and IPython start-up files of the user's home are not run.
The costs: a cache starts empty in every session (CuPy compiles a kernel again the first time it
is used), and a file in the user's home is visible to a kernel only when it lies below one of the
site's bind roots.

JupyterLab itself makes no outside request: the server starts with `LabApp.news_url=None`, so it
fetches no Jupyter news and the browser never shows the prompt that offers it, and with
`LabApp.check_for_updates_class=jupyterlab.NeverCheckForUpdate`, so it never looks for a newer
JupyterLab.

Session folders are `<run_dir>/.magic-lab/<date-time>-<random>/` (mode 700), or
`$SCRATCH/.magic-lab/…` when the run folder is not writable. They hold the kernel connection
files, the server's runtime file with its token and the kernels' home directories, so they must
be private to the user and
visible from the login node and the compute node; the run folder is both, and it is the
user's own rather than a shared tree. The leading dot keeps them out of JupyterLab's file
browser and out of Quarto's project walk. They are kept after the session for their logs
(`job.log`) and may be removed; anything a notebook saved below `~` goes with them.

## `magic-render`

```
magic-render [--assemble] [--network auto|none|host] [--site-env FILE] <path/to/stage.qmd>
```

The notebook must be in `<run_dir>/secondary/notebooks/` and listed in the run's
`magic_kernels.json`, which gives its tier. The tool runs a single-file
`quarto render <stage>.qmd` from the notebooks folder in the tier image
(`apptainer exec --cleanenv`, the kernel environment and binds plus the run folder, `--nv` under
the kernel's three conditions). The render executes the notebook and refreshes
`_freeze/<stage>/`; its HTML goes to a hidden session folder and is discarded. `HOME`, `TMPDIR`
and the XDG folders point into that session folder (`secondary/notebooks/.magic-render-…`,
removed at the end); a writable `HOME` is also where CuPy keeps its kernel cache.

Shared files are the files beside the notebooks that the stages read (plotting code, a
conventions file). Each stage's freeze holds the record of those it was rendered with,
`_freeze/<stage>/magic_shared.md5` (one `md5sum` line per file, sorted by name), and the shared
files of a run are the files these records name. After the render the tool writes the stage's
record again from the files now beside the notebook: those its old record names or, for a
stage frozen before records were written, the shared files of the run. When a file the record
names is missing, the tool refuses before rendering (exit 2) and names the file.

`--assemble` then rebuilds the report with the run's own rebuild script,
`secondary/notebooks/_magic_theme/rebuild_report.sh`, which the pipeline's report step
publishes with the report theme (the same file the pipeline ran):

- Every stage's `.qmd` must match its freeze (`md5` equal to the freeze `hash`), and every file
  its record names must be beside the notebooks with the recorded md5 (a stage without a record
  passes only when the run has no shared files); this is checked before anything runs and again
  after the single-file render. Otherwise the stages to render first are named, once per reason
  (a changed shared file once per stage and file), and nothing is rebuilt. A run without the
  script is refused, naming the missing file.
- The script runs as `bash _magic_theme/rebuild_report.sh` from the notebooks folder in the
  assembly image, with `HOME`, `TMPDIR` and the XDG folders in the hidden session folder. It
  rewrites the CDN script tags that HTML cell outputs leave in freeze entries to the vendored
  copies in `_magic_theme/vendor/` (the freeze `hash` is untouched), renders the whole project
  with frozen results only, leaves HTML pages only in `secondary/report/` (with the site map's
  current page marked, and the landing stage's page as `index.html` when the project names
  one), and checks every page for self-containment. Its messages (`rebuild_report: …`) are shown as they come, and its
  failure is the tool's failure.
- A later single-file render of a Python stage brings the CDN tags back into that stage's
  freeze until the next `--assemble`; neither state counts as stale.
- `--network` sets the network of the assembly container: `none` (Apptainer's
  `--net --network none`, loopback only), `host`, or `auto` (default): `none` when Apptainer
  allows it for the user (checked with a short probe), else `host` with a note. The rebuild
  fetches nothing either way, and its self-containment check does not depend on the network.

When the rebuild fails, the tool says whether `secondary/report/` was changed. The script
writes the new pages before it checks them, so after a failed self-containment check the
report folder holds the rejected pages: the message says that the report is not
self-contained or incomplete and must not be shared until `magic-render --assemble` succeeds.
A failure before rendering (a stale stage, a remote reference left in a freeze entry) leaves
the report as it was, and the message says so.

`MAGIC_RENDER_DRY_RUN=1` prints the `apptainer` commands instead of running them.

## Tests

From the repository root:

```bash
# schema, validator and parity checker (standard library only, no network)
python3 -m unittest discover -s tests/schemas -p 'test_*.py' -v

# the tools: unit tests (standard library only; no Apptainer, images or SLURM needed)
python3 -m unittest discover -s tests/tools -p 'test_*.py' -v

# the tools on a workstation with Apptainer and the images (see tests/tools/README.md)
bash tests/tools/run_workstation.sh --work DIR --micromamba PATH [--quarto-tarball FILE]

# host environment installer: builds the prefix in a throwaway micromamba container
# (needs Docker and network access; downloads the packages and the Quarto release)
bash tests/host_env/test_install.sh [--quarto-tarball FILE]
```

## Verification workflow

[`verification/`](verification/README.md) is a three-step Nextflow workflow on synthetic data:
a Python GPU-tier step writes an AnnData checkpoint, an R-tier step reads it natively with
`anndataR`, each step's stage notebook is rendered in its own tier image with a shared settings
file beside it, and an image with no R and no Python assembles the report. It includes `quarto/stage` and `quarto/assemble` from a
checkout of MaGIC-Modules beside this repository (`../magic-modules`). It is the self-test of a
deployment and the reference for a pipeline's notebook stages.

```bash
cd verification
nextflow run main.nf -profile docker --outdir results                         # no GPU
nextflow run main.nf -profile docker,gpu --expect_gpu true --outdir results   # with a GPU
nextflow run main.nf -profile apptainer -c <site config> --outdir <run folder> # cluster
```

Its tests (nf-test, among them a run whose assembly sees a changed shared file, `nextflow lint`,
the container parity check with two mutations, a stub run under a time limit, `-resume` after a
notebook edit) are described in its README.

The whole loop on one workstation, with host Apptainer, Docker holding the three images, a GPU
when there is one, and network access for the host environment the first time:

```bash
bash tests/end_to_end/run_local.sh --work DIR --micromamba PATH [--quarto-tarball FILE] [--nfx PATH] [--cpu]
```

It runs the workflow with Docker into `DIR/site/data/run` (with `-profile docker,gpu
--expect_gpu true` when `nvidia-smi -L` succeeds), installs the host environment and deploys the
run's release into a simulated shared root (`magic-deploy-kernels --source docker-daemon`),
starts `magic-lab --local` on the run, opens both notebooks through the Jupyter contents API,
runs their cells on the release kernels, saves them unchanged (byte-identical), edits one plot
line, runs `magic-render --assemble`, and checks that the report page shows the edit and its
HTML tables with require.js and jQuery embedded, that no page refers to the CDN, and that every
freeze hash matches. `--nfx` runs Nextflow through the `nfx` wrapper of MaGIC-Containers
(`containers/magic-devtools/nfx`) instead of `nextflow` from `PATH`. It is not run in CI.

## On a cluster

[`docs/cluster_runbook.md`](docs/cluster_runbook.md) brings the workbench up on a SLURM cluster
and proves it there, one block of commands at a time: preflight, host environment, images and
kernels, a kernel check in GPU and CPU jobs, the verification workflow with Apptainer, its
verdict by `tests/end_to_end/check_run.py <run folder> [--expect-gpu]` (standard-library Python,
read-only on the run; its unit tests: `python3 -m unittest discover -s tests/end_to_end -p
'test_*.py'`, which need the MaGIC-Modules checkout beside this repository), and an interactive
session checked by hand.

## Continuous integration

`.github/workflows/ci.yml` runs on pull requests, on pushes to `main` and on demand:

- **tools**: the `schemas/` and tool unit tests, `bash -n` on every shell script, a compile
  of every Python file, and the host environment installer test;
- **verification**: checks out MaGIC-Modules (at the commit in the workflow variable
  `MAGIC_MODULES_SHA`, updated together with the include paths of `verification/main.nf`)
  beside this repository, frees disk space, then runs `nextflow lint`, the
  parity check, the stub run under a time limit, the nf-test suite with Docker and the
  `-resume` check.

The verification job pulls `magic-py-gpu-base`, `magic-r-sc-base` and `magic-quarto-assemble`
from GHCR, so those images must be published and public first. The runners have no GPU; the
Python GPU stage runs on the CPU there.

## License

MIT; see [LICENSE](LICENSE).
