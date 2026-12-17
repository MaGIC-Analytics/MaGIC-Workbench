# Adopting the notebook foundation in a pipeline

For the author of a MaGIC pipeline whose analysis steps should be readable, and reopenable, as
notebooks. Each analysis step writes a checkpoint; a *stage notebook* reads that checkpoint and
draws its figures, rendered by the pipeline in the same image as the step (the step's *tier*);
an image without R or Python assembles the rendered stages into a report. After the run an
analyst opens the same notebooks in JupyterLab on kernels of the same images, edits them,
re-renders them and rebuilds the report.

The worked example is the verification workflow of this repository, [`verification/`](../verification/README.md):
two tiers (`magic-py-gpu-base`, `magic-r-sc-base`), one analysis step and one stage notebook
each, and the report. Paths below are relative to the repository root.

## 1. What the pipeline adds

| Piece | In the verification workflow |
|---|---|
| A kernels file, `assets/magic_kernels.json`: the tiers with their image versions, kernel names and display names, the assembly image, and the tier of every stage notebook ([schema and rules](../schemas/README.md)) | [`verification/assets/magic_kernels.json`](../verification/assets/magic_kernels.json) |
| The stage notebooks, in a folder of the pipeline, one `<stage>.qmd` per stage | [`verification/notebooks/01_mock_py.qmd`](../verification/notebooks/01_mock_py.qmd), [`verification/notebooks/02_mock_r.qmd`](../verification/notebooks/02_mock_r.qmd) |
| `QUARTO_STAGE` from MaGIC-Modules, included once per stage notebook under an alias, and `QUARTO_ASSEMBLE` once, with the report theme of its module (`modules/magic/quarto/assemble/assets/theme`) | the includes and the wiring in [`verification/main.nf`](../verification/main.nf) |
| One `withName` `container` line per stage alias, naming the image of its notebook's tier, even where it equals the module's default | `STAGE_PY` and `STAGE_R` in [`verification/conf/modules.config`](../verification/conf/modules.config) |
| The publish layout below | the `publishDir` settings in the same file |
| The kernels file copied unchanged to `<outdir>/pipeline_info/magic_kernels.json` in every run | `kernels_file.copyTo(...)` in `verification/main.nf` |

The wiring, from `verification/main.nf`:

```groovy
include { QUARTO_STAGE as STAGE_PY    } from '../../magic-modules/modules/magic/quarto/stage'
include { QUARTO_STAGE as STAGE_R     } from '../../magic-modules/modules/magic/quarto/stage'
include { QUARTO_ASSEMBLE             } from '../../magic-modules/modules/magic/quarto/assemble'
...
    def stages = STAGE_PY.out.stage
        .mix(STAGE_R.out.stage)
        .groupTuple(sort: { a, b -> a.name <=> b.name })
    QUARTO_ASSEMBLE(stages, theme)
```

A stage alias takes `[meta, <stage>.qmd]`, the bundle folders the notebook reads, and primary
inputs (an empty list when there are none). It emits `[meta, <stage>.qmd, <stage>.params.yml,
_freeze/<stage>]`; `QUARTO_ASSEMBLE` takes those tuples grouped by `meta`, with each list sorted
by file name so that its inputs do not depend on which stage finished first. The R stage of the
example joins two bundles on the whole `meta` map.

**Publish layout.** A stage's task directory and the published output have the same layout, so
the relative paths in a params file are valid in both:

```
<outdir>/
  secondary/<id>.<module_key>/   the bundles, published under the folder name they are emitted with
  secondary/notebooks/           <stage>.qmd, <stage>.params.yml, _freeze/<stage>/,
                                 _quarto.yml, index.qmd, jupytext.toml, _magic_theme/
  secondary/report/              index.html and one <stage>.html per stage
  pipeline_info/magic_kernels.json
```

Bundles are published to `<outdir>/secondary` under their emitted names; the stage and assembly
outputs to `<outdir>` with their relative paths; no task's `versions.yml` is published. A bundle
renamed on publishing breaks its notebook's paths after the run.

## 2. The stage notebook contract

**Front matter**, exactly in this form. Python:

```yaml
---
title: Python GPU stage
jupyter:
  jupytext:
    text_representation:
      extension: .qmd
      format_name: quarto
  kernelspec:
    display_name: MaGIC Python GPU (magic-py-gpu-base)
    language: python
    name: magic-py-gpu-base
---
```

R (`engine: knitr`, so the render needs no Python):

```yaml
---
title: R stage
engine: knitr
jupyter:
  jupytext:
    text_representation:
      extension: .qmd
      format_name: quarto
  kernelspec:
    display_name: MaGIC R single-cell (magic-r-sc-base)
    language: R
    name: magic-r-sc-base
---
```

`name` is the tier's `kernel_name` and `display_name` the tier's `display_name` from the kernels
file, character for character. The full `kernelspec` block is what lets the assembly image, which
has no Python, render a frozen Python page; the short form `jupyter: <name>` fails there.

**Jupytext filter.** `QUARTO_ASSEMBLE` publishes `secondary/notebooks/jupytext.toml` with

```toml
notebook_metadata_filter = "-all,kernelspec,jupytext.text_representation.extension,jupytext.text_representation.format_name"
```

and the host environment carries the same filter as a server setting. With it, opening a
notebook in JupyterLab and saving it without an edit leaves the file byte-identical.

**Normal form**, so that a save writes back what was shipped: no quotes on YAML or `#|` values
unless YAML needs them; chunk options only as `#|` lines (a save drops options written in the
chunk header), known Quarto keys first and other keys in alphabetical order; no YAML comments, no
`>` or `|` block scalars, no flow lists; no empty chunk and no blank line at the end of a chunk;
one blank line between blocks; one final newline. A notebook needs at least one code chunk (a
stage that writes no freeze entry fails). The stage name is the file's base name,
`^[A-Za-z0-9][A-Za-z0-9_-]{0,59}$`, and may not be `index`.

**Params file.** `QUARTO_STAGE` writes `secondary/notebooks/<stage>.params.yml`, a flat mapping
in which every key and string value is double-quoted (R's `yaml` reads bare `n`, `y`, `yes`,
`no`, `on`, `off` as Booleans): `"stage"`, `"analysis_id"` (`meta.id`), `"bundles"` (module key to
`../<bundle folder>`; the key is the text after the last dot of the folder name), `"primary"`
(`../../primary/<name>` paths), then one key per `--key value` pair of the alias's `ext.args`.
The notebook loads it itself (`yaml.safe_load`, `yaml::read_yaml`).

**Live reading.** The notebook finds its bundle through the params file, reads the bundle's
`manifest.json` to locate the checkpoint, loads the checkpoint (`.h5ad`, tables) into memory and
draws every figure with its own code. It never embeds a picture from a bundle's `plots/`, so an
edit to a figure cell changes the figure.

**Interactive section.** The notebook ends with a section for extending the analysis (in the
example: "Extend this analysis") holding at least one editable example cell.

**HTML tables in cell outputs are fine.** When a Python cell's value is a pandas DataFrame,
Quarto's Jupyter engine records two CDN script tags (RequireJS and jQuery) in the stage's freeze
entry. The stage render fetches nothing and needs no network. The report assembly runs
`_magic_theme/rebuild_report.sh`, which points those tags at vendored copies in the theme
folder, embeds them, and fails naming the page if any page still refers to something outside
itself; every report page is self-contained. The example's Python stage returns two such tables.
knitr pages are not affected.

**Python GPU tier.** CuPy needs a writable cache folder when it is imported, and `anndata`
imports CuPy. `QUARTO_STAGE` sets `HOME` to the task directory; an analysis step that runs
Python in this tier sets `CUPY_CACHE_DIR="$PWD/.cupy"` before Python starts (see
[`verification/modules/local/mock_py_gpu/main.nf`](../verification/modules/local/mock_py_gpu/main.nf)).

## 3. The rules that bite

- **Neither Quarto module may consume a MultiQC output.** Both emit `versions.yml` on the
  `versions` topic, and MultiQC waits for that topic to close; a stage or assembly placed
  downstream of MultiQC deadlocks the run.
- **The md5 guard.** Quarto renders an edited notebook with its old frozen results without any
  warning. So `QUARTO_ASSEMBLE` compares the md5 of every `<stage>.qmd` with the `hash` in
  `_freeze/<stage>/execute-results/html.json` before rendering. A stale freeze (a notebook
  changed after its render) fails the task with
  `stage <stage>: <stage>.qmd (md5 ...) is not the source its frozen results were rendered from (hash ...); render the stage again`.
  After a run, `magic-render --assemble` refuses in the same case and lists the
  `magic-render <stage>.qmd` commands to run first.
- **One analysis per run, for now.** `secondary/notebooks/` and `secondary/report/` hold one
  analysis; a run with two `meta` maps would write two reports to one place.
- **Parity.** The image versions must agree everywhere (section 4). Run the checker in the
  pipeline's CI, from the pipeline root with the profile and test parameters CI uses and a
  checkout of MaGIC-Workbench beside the pipeline:

  ```bash
  python3 ../magic-workbench/schemas/validate_kernels.py assets/magic_kernels.json
  nextflow config -flat -profile docker,test . > "$RUNNER_TEMP/config_flat.txt"
  nextflow inspect -format json -profile docker,test . > "$RUNNER_TEMP/inspect.json"
  python3 ../magic-workbench/schemas/check_parity.py assets/magic_kernels.json \
      --modules-dir . \
      --config-flat "$RUNNER_TEMP/config_flat.txt" \
      --inspect "$RUNNER_TEMP/inspect.json" \
      --stage-process 01_qc.qmd=MAGIC_PIPELINE:STAGE_QC
  ```

  One `--stage-process NOTEBOOK=PROCESS` per stage, with the process name Nextflow gives the
  task (qualified inside a named workflow), and one more `--modules-dir` per folder modules are
  included from outside the pipeline. `nextflow inspect` lists every process definition but
  cannot see a `withName` override on an alias; the checker reads those from `config -flat`
  and reports a stage alias without its own `container` line as unresolved. The example runs it
  as [`verification/tests/check_parity.sh`](../verification/tests/check_parity.sh), together
  with two mutations it must catch (a stage alias in the other tier's image, a module at another
  image version).
- **No version in `kernel_name` or `display_name`.** `validate_kernels.py` refuses one
  (`K_VERSION`). JupyterLab writes the running kernel's display name into the notebook on every
  save, so a version there would change every shipped notebook at each image release. Exact
  versions live in the kernels file and in what `magic-lab` prints when a session starts.

## 4. Release and deployment

**Image versions are pinned in three places:** the `container` directives of the modules, the
`withName` `container` lines of the stage aliases, and `assets/magic_kernels.json`. The parity
checker keeps them equal: an image seen at two versions (`P_DRIFT`), a tier or the assembly
image at a version the kernels file does not give it (`P_VERSION`), a tier or the assembly
image seen nowhere at its version (`P_UNUSED`), a stage alias in another tier's image
(`P_STAGE`). A new image version therefore
changes all three in one pipeline release.

**Per pipeline release, once on the cluster**, with the release's kernels file:

```bash
magic-deploy-kernels --site-env <site file> <pipeline checkout>/assets/magic_kernels.json
```

It converts every tier image and the assembly image that is not yet in `<shared root>/images/`
(the folder the site's Nextflow configuration names as `apptainer.libraryDir`, see
[site configuration](site_configuration.md)), writes the release's kernels under
`<shared root>/releases/<pipeline>/<pipeline_version>/` and makes the release read-only. From
then on the pipeline's tasks and the release's kernels run from the same image files, and runs
pull nothing.

**What the analyst then has.** For a finished run folder:

- `magic-lab <run folder> [--gpu|--cpu]` starts JupyterLab in one SLURM job, offering only the
  kernels of the run's release, and prints the tunnel command and the URL. Each
  `secondary/notebooks/<stage>.qmd` opens as a notebook on its tier's kernel, with the bundles
  and parameters of the run; the analyst runs the cells, extends the last section and saves.
- `magic-render <stage>.qmd` re-renders one stage in its tier image and refreshes its freeze;
  `magic-render --assemble <stage>.qmd` also rebuilds `secondary/report/`, with the same rebuild
  script the pipeline ran.

The tools and their options are described in the [README](../README.md); bringing them up on a
cluster in the [cluster runbook](cluster_runbook.md).

## 5. Bringing an existing pipeline over: magic-rnaseq

**This is a plan. Nothing of it is built.** In magic-rnaseq 1.0.0 the differential expression
steps run in `magic-r-de` 1.0.1 (`TXIMPORT`, `DESEQ2`, `DE_PLOTS`) and `magic-r-enrich` 1.0.1
(`PATHWAY`, `GSVA`, `WGCNA`, `STRING_PPI`). The report is one self-contained page:
`QUARTO_REPORT`, in `magic-r-report`, renders the template `magic_de_report.qmd` (or the one
given with `--report_template`) over all bundles of the analysis and publishes it as
`secondary/magic_rnaseq_report.html`.

Adopting the foundation would need:

1. **Tier images with a kernel**: `magic-r-de` and `magic-r-enrich` 1.0.2 with IRkernel, knitr,
   rmarkdown, yaml and Quarto, published before the pipeline release. What each image lacks,
   and the release order, are in the README of MaGIC-Containers ("Interactive notebooks for the
   RNA-seq images").
2. **Stage notebooks in place of the report template**: R notebooks in the form of section 2,
   each a live reader of the bundles of the steps it follows (for example one for the
   differential expression bundles in the `magic-r-de` tier and one for the enrichment bundles
   in the `magic-r-enrich` tier), a `QUARTO_STAGE` alias per notebook with its `container` line,
   and `QUARTO_ASSEMBLE` for the report.
3. **The kernels file**: tiers `magic-r-de` and `magic-r-enrich` at 1.0.2, unversioned kernel and
   display names, the assembly image `magic-quarto-assemble`, the notebook map, copied to
   `pipeline_info/` in every run, and the parity check in the pipeline's CI. Its `pipeline`
   field must match `^[a-z][a-z0-9-]{0,63}$` (for example `magic-rnaseq`; the manifest name
   `magic/rnaseq` does not).

To settle before that work starts, from the pipeline as it is:

- magic-rnaseq publishes its bundles under short names (`secondary/de`, `secondary/plots`, ...),
  not under the folder names they are emitted with; the params paths of a stage notebook would
  not resolve in the published tree.
- With `--publish_manifests false` the bundles are published without `manifest.json`, through
  which a stage notebook finds its checkpoint.
- Whether `QUARTO_REPORT` and its single-page report stay beside the new report or are
  replaced by it.

magic-rnaseq passes one analysis per run to its differential expression steps, which fits the
one-analysis rule of section 3, and none of these steps reads a MultiQC output.
