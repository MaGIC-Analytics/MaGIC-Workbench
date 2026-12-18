# Verification workflow

A small Nextflow DSL2 workflow that runs the whole notebook chain of a MaGIC pipeline on
synthetic data, in the released images:

1. `MOCK_PY_GPU` (Python GPU tier, `magic-py-gpu-base`) writes a synthetic AnnData checkpoint
   and records which CUDA devices the task saw. `STAGE_PY` renders `notebooks/01_mock_py.qmd`
   in the same image (Quarto's Jupyter engine) into Quarto's freeze folder.
2. `MOCK_R_ANNDATA` (R tier, `magic-r-sc-base`) reads that checkpoint natively with `anndataR`
   (no Python) and writes a per-cluster table. `STAGE_R` renders `notebooks/02_mock_r.qmd` in
   the same image (knitr).
3. `QUARTO_ASSEMBLE` builds the report from the frozen results in `magic-quarto-assemble`, an
   image with no R and no Python, so nothing is computed again.
   `assets/magic_kernels.json` goes unchanged to `pipeline_info/`.

Both notebooks also read `assets/magic_verification.yml`, a file shared by the stages: each
stage render copies it beside its notebook and records its md5 in its freeze entry, and the
assembly checks both records against the file it publishes.

It is the self-test of a deployment (images, kernels, the GPU path of a cluster) and the
reference a pipeline copies its notebook stages from.

## Layout of the checkouts

`QUARTO_STAGE` and `QUARTO_ASSEMBLE` (and the report theme) are included from a checkout of
[MaGIC-Modules](https://github.com/MaGIC-Analytics/MaGIC-Modules) **beside this repository**,
by relative path:

```
<any folder>/
  magic-workbench/        this repository
    verification/main.nf  include ... from '../../magic-modules/modules/magic/quarto/stage'
  magic-modules/          MaGIC-Analytics/MaGIC-Modules
```

Without that checkout the run stops before any task with
`ERROR: MaGIC-Modules was not found ...`, followed by Nextflow's own error about the include it
cannot resolve. The CI of this repository pins the MaGIC-Modules commit it tests against.

## Running it

The three images are named in `assets/magic_kernels.json` (`ghcr.io/magic-analytics/<image>:<version>`).

```bash
cd magic-workbench/verification

# Docker, no GPU: the Python stage runs on the CPU and records the warning gpu_not_visible
nextflow run main.nf -profile docker --outdir results

# Docker with a GPU (NVIDIA container runtime): the stage fails if it sees no CUDA device
nextflow run main.nf -profile docker,gpu --expect_gpu true --outdir results

# Small data set (as in the tests)
nextflow run main.nf -profile docker,test --outdir results
```

On a cluster, run it from the workbench clone with Apptainer and the site's configuration
(executor, queues, `apptainer.libraryDir` where `magic-deploy-kernels` keeps the image files,
and `--nv` plus the scheduler's GPU request inside `process { withLabel: process_gpu { ... } }`):

```bash
nextflow run main.nf -profile apptainer -c <site config> --expect_gpu true --outdir <run folder>
```

The workflow defines only the profiles `docker`, `apptainer`, `gpu` and `test`; a site's
settings come with `-c` (or its own profile names), never from here. `apptainer.ociAutoPull` is
`false`: an image file missing from `apptainer.libraryDir` and `apptainer.cacheDir` is pulled as
a normal Apptainer image.

### Parameters

Types are declared in `main.nf` (a value on the command line is converted to that type or the
run stops at start-up); defaults are in `nextflow.config`.

| Parameter | Type | Default | Meaning |
|---|---|---|---|
| `outdir` | String | (required) | output folder |
| `analysis_id` | String | `PRJ042` | analysis ID, `^[A-Za-z0-9_.-]{1,64}$` |
| `n_cells` | Integer | `500` | cells of the synthetic data set (3 to 1000000) |
| `n_genes` | Integer | `50` | genes of the synthetic data set (3 to 100000) |
| `seed` | Integer | `42` | random seed of the synthetic data |
| `expect_gpu` | Boolean | `false` | `true`: the Python GPU stage fails when it sees no CUDA device |
| `publish_dir_mode` | String | `copy` | Nextflow publish mode |

Start-up checks stop the run before any task: the parameters above, the report theme of the
MaGIC-Modules checkout, and `assets/magic_kernels.json` (its `pipeline` and
`pipeline_version` must equal `manifest.name` and `manifest.version`, and it must list exactly
the two shipped notebooks).

### Output

```
<outdir>/
  secondary/PRJ042.mock_py_gpu/     manifest.json, data/PRJ042.h5ad,
                                    tables/PRJ042.cluster_sizes.tsv, tables/PRJ042.gpu_diagnostics.tsv
  secondary/PRJ042.mock_r_anndata/  manifest.json, tables/PRJ042.cluster_summary.tsv,
                                    tables/PRJ042.r_session.tsv
  secondary/notebooks/              01_mock_py.qmd, 01_mock_py.params.yml, 02_mock_r.qmd,
                                    02_mock_r.params.yml, _freeze/<stage>/ (with
                                    magic_shared.md5), magic_verification.yml, _quarto.yml,
                                    index.qmd, jupytext.toml,
                                    _magic_theme/ (theme, rebuild_report.sh, vendor/)
  secondary/report/                 index.html, 01_mock_py.html, 02_mock_r.html
  pipeline_info/                    magic_kernels.json, software_versions.yml,
                                    execution_report.html, execution_timeline.html,
                                    execution_trace.txt
```

The bundles follow manifest schema 1.1 (modules `mock_py_gpu` and `mock_r_anndata`, section
`single_cell`). Every task directory of a stage render has this layout too, so the relative
paths in a params file (`"mock_py_gpu": "../PRJ042.mock_py_gpu"`) are valid in the work
directory and in `<outdir>`. `secondary/notebooks/` is the folder to open with `magic-lab`;
after an edit, `magic-render <stage>.qmd --assemble` refreshes the stage's results and the
report.

`tables/PRJ042.gpu_diagnostics.tsv` holds `CUDA_VISIBLE_DEVICES`, `SLURM_CPUS_PER_TASK`, the
devices CuPy and PyTorch see (and their names), whether a CuPy kernel compiled and ran and a
PyTorch CUDA operation ran, and the thread variables. Without a device the manifest carries
the warning `gpu_not_visible` and the status stays `ok`.

## How the pieces fit (for a pipeline that copies this)

- **One `QUARTO_STAGE` alias per tier** (`STAGE_PY`, `STAGE_R`), each with its own `withName`
  container line in `conf/modules.config`, even where it equals the module's default.
  `nextflow inspect` cannot see an alias's override, so the parity checker reads it from
  `nextflow config -flat` and requires one per stage process.
- **Inputs of a stage render**: `[meta, notebook]`, the bundles the notebook reads, primary
  inputs (none here), shared files (`assets/magic_verification.yml`, also given to the
  assembly, which publishes it once). The R stage's bundles are joined on the whole `meta` map; the stage
  tuples are grouped by `meta` with their lists sorted by file name before the assembly, so the
  assembly's inputs do not depend on which stage finished first.
- **Publishing**: off by default; bundles under `secondary/` by their emitted names; stage and
  assembly outputs by their relative paths; no per-task `versions.yml`.
- **Notebooks** are live readers in the Jupytext-stable form: the front matter with the
  `jupytext: text_representation:` block and the full `kernelspec` block (display name equal
  to the tier's `display_name`), options only as `#|` lines, one blank line between blocks.
  Each loads its params file, finds its bundles through their manifests, loads the data and
  draws every figure itself, and ends with a section for interactive extension.
- **HTML cell outputs** (a pandas DataFrame as the value of a cell, as in `01_mock_py.qmd`):
  for these Quarto's Jupyter engine records two script tags in the stage's freeze entry,
  `require.min.js` and `jquery.min.js` from `cdn.jsdelivr.net`. A stage render fetches
  nothing, so it works without a network, and its published freeze entry keeps those tags.
  The report assembly runs `_magic_theme/rebuild_report.sh` (shipped with the theme of
  `quarto/assemble`, and also run by `magic-render --assemble`): in its own copy of the freeze
  entries it points the two tags at the copies in `_magic_theme/vendor/`, renders, and fails
  naming the page if any page still refers to something outside itself. Every report page
  therefore embeds both libraries and is self-contained.
- **`assets/magic_kernels.json`** names the tiers, the assembly image and the tier of each
  notebook; it is written unchanged to `pipeline_info/` and is what `magic-deploy-kernels`,
  `magic-lab` and `magic-render` read.
- **`MOCK_PY_GPU`** sets `CUPY_CACHE_DIR="$PWD/.cupy"` before Python starts (anndata imports
  CuPy, which needs a writable cache folder at import) and runs its template from a hidden copy
  in the task directory.

## Tests

From this folder, with Nextflow 26.10.5, nf-test 0.9.5, Docker and the three images:

```bash
nf-test test --profile +docker                  # tests/*.nf.test (profile test plus docker)
nextflow lint .                                 # no error
bash tests/check_parity.sh --work DIR           # container parity, and two mutations caught
bash tests/check_stub_timeout.sh --work DIR     # stub run under a time limit
bash tests/check_resume.sh --work DIR           # -resume after a notebook edit
```

| Test | What it checks |
|---|---|
| `tests/main.nf.test` | one run on the CPU: both bundles valid (`tests/schemas/validate_manifest.py` of MaGIC-Modules, the two module names allowed), module names equal the directory keys, `gpu_not_visible`, the `.h5ad`, the R table equal to the Python stage's counts; the R stage initialised no Python; the notebook project (the notebooks as shipped, freeze `hash` = md5, params paths resolve from `secondary/notebooks/`, display names equal the kernels file's); the shared file (published as shipped, recorded with its md5 by both stages, read by both notebooks); the report (exactly the three pages, self-contained with CSS data URIs decoded, two figures and folded code per stage page, the overview listing the stages by title, the site map on every page with the page's own entry marked; the Python page's HTML tables with require.js and jQuery embedded and no page naming the CDN; `_magic_theme/` with `rebuild_report.sh` and `vendor/`; the published Python freeze entry as the stage rendered it); no visible `tmp` in any task directory; `pipeline_info/magic_kernels.json` byte-identical to the asset and valid |
| `tests/shared_check.nf.test` | the assembly's container sees a changed copy of the shared file (`tests/changed_shared.config`, Docker): the run stops at the assembly, naming both stages (the Jupyter-engine one and the knitr one) and the file |
| `tests/cli_text_params.nf.test` | values given as command-line text: `--expect_gpu false` is false, `--n_cells 80` the integer 80; `--expect_gpu true` without a GPU stops the Python stage with its message; values of the wrong type stop the run at start-up |
| `tests/stub.nf.test` | stub run: every process, the published layout, `pipeline_info/` |
| `tests/check_parity.sh` | `schemas/validate_kernels.py` on the asset; `schemas/check_parity.py` on the asset, the container directives of `modules/` and of the two included modules, `config -flat`, `inspect` and the stage-to-process map; then, in copies of the workflow, a stage alias pointed at the other tier (`P_STAGE`) and a module container at another version (`P_DRIFT`) must fail |
| `tests/check_stub_timeout.sh` | the stub run ends within a time limit (a run waiting on the versions topic would hang) |
| `tests/check_resume.sh` | in a copy, a second run with `-resume` after one plot line of `02_mock_r.qmd` changed re-runs only `STAGE_R` and `QUARTO_ASSEMBLE` (from the trace); the published notebook, its freeze hash and the report page show the edit |

The tests run every task without a network (`tests/nextflow.config`). `nf-test.config` takes
its work folder from `NFT_WORKDIR` when set. The end-to-end check with a JupyterLab session and
the release kernels is `../tests/end_to_end/run_local.sh` (a workstation with Apptainer; not
run in CI).
