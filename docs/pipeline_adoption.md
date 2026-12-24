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
| Shared files, which every stage reads from beside its notebook (plotting code, a conventions file), given to every stage alias and to `QUARTO_ASSEMBLE` | [`verification/assets/magic_verification.yml`](../verification/assets/magic_verification.yml) |
| `QUARTO_STAGE` from MaGIC-Modules, included under one alias per stage notebook (or per tier, when several notebooks share an image: section 6), and `QUARTO_ASSEMBLE` once, with the report theme of its module (`modules/magic/quarto/assemble/assets/theme`) | the includes and the wiring in [`verification/main.nf`](../verification/main.nf) |
| One `withName` `container` line per stage alias, naming the image of its notebook's tier, even where it equals the module's default | `STAGE_PY` and `STAGE_R` in [`verification/conf/modules.config`](../verification/conf/modules.config) |
| The publish layout below | the `publishDir` settings in the same file |
| The kernels file copied unchanged to `<outdir>/pipeline_info/magic_kernels.json` in every run | `kernels_file.copyTo(...)` in `verification/main.nf` |

The wiring, from `verification/main.nf`:

```groovy
include { QUARTO_STAGE as STAGE_PY    } from '../../magic-modules/modules/magic/quarto/stage'
include { QUARTO_STAGE as STAGE_R     } from '../../magic-modules/modules/magic/quarto/stage'
include { QUARTO_ASSEMBLE             } from '../../magic-modules/modules/magic/quarto/assemble'
...
    def shared_files = [file("${projectDir}/assets/magic_verification.yml", checkIfExists: true)]
    STAGE_PY(stage_py_input.notebook, stage_py_input.bundles, stage_py_input.primary, shared_files, [[], []])
    ...
    def stages = STAGE_PY.out.stage
        .mix(STAGE_R.out.stage)
        .groupTuple(sort: { a, b -> a.name <=> b.name })
    QUARTO_ASSEMBLE(stages, theme, shared_files)
```

A stage alias takes `[meta, <stage>.qmd]`, the bundle folders the notebook reads, primary
inputs and shared files (each an empty list when there are none), and last the bundle groups as
`[group_names, group_bundles]` (`[[], []]` when the stage reads none, as in the example; the
argument cannot be left out). It emits `[meta, <stage>.qmd,
<stage>.params.yml, _freeze/<stage>]`; `QUARTO_ASSEMBLE` takes those tuples grouped by `meta`,
with each list sorted by file name so that its inputs do not depend on which stage finished
first, the theme and the shared files, and emits the report, the project files and (when there
are any) the shared files. The R stage of the example joins two bundles on the whole `meta` map.

**Publish layout.** A stage's task directory and the published output have the same layout, so
the relative paths in a params file are valid in both:

```
<outdir>/
  secondary/<id>.<module_key>/   the bundles, published under the folder name they are emitted with
  secondary/<group>/<id>.<module_key>/   the bundles of a bundle group, one level down
  secondary/notebooks/           <stage>.qmd, <stage>.params.yml, _freeze/<stage>/, the shared files,
                                 _quarto.yml, index.qmd, jupytext.toml, _magic_theme/
  secondary/report/              index.html and one <stage>.html per stage (HTML pages only)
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

**Bundle groups.** Bundles that exist once per cell type, subset or similar unit are published
one level down, as `secondary/<group>/<prefix>.<module_key>/`, and reach a stage through its
last input: one group name per bundle folder, in the same order
(`[['pseudobulk', 'pseudobulk'], [bundle_a, bundle_b]]`). The params file then has a
`"bundle_groups"` key after `"primary"`, mapping each group to its module keys and each module
key to the list of `../<group>/<bundle folder>` paths. A stage without a group has no such key.
A group name is lower-case letters, digits and underscores, and neither `notebooks` nor
`report`; a folder name is unique within its group.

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

**Shared files.** A file several stages read (plotting functions, a conventions file) is given
to every stage alias and to `QUARTO_ASSEMBLE` as a shared file. The stage task copies it beside
the notebook (`secondary/notebooks/<name>`), so the notebook opens it by its bare name in the
task as in the published tree, and records its md5 in `_freeze/<stage>/magic_shared.md5`. The
assembly publishes each shared file once in `secondary/notebooks/` (never in the report) and
refuses a stage whose record names a file it does not have or a file with another md5. A shared
file's name must start with a letter or digit, hold only letters, digits, `_`, `.` and `-`, and
may not be a page (`.qmd`, `.ipynb`, `.md`, `.html`), a params file (`*.params.yml`) or
`jupytext.toml`.

**Interactive output.** htmlwidgets of a knitr notebook (plotly, DT) are frozen with their
libraries in `_freeze/<stage>/libs/` and embedded in the page by the assembly. Both Quarto
modules set `execute: plotly-connected: false`, so a Python plotly figure is recorded with
plotly.js inline; the rebuild script drops the MathJax script tag plotly adds (LaTeX in plotly
labels then shows as text). A page grows by about 3.8 MB with plotly.js and 0.4 MB with
DataTables, once per page.

**Python GPU tier.** CuPy needs a writable cache folder when it is imported, and `anndata`
imports CuPy. `QUARTO_STAGE` sets `HOME` to the task directory; an analysis step that runs
Python in this tier sets `CUPY_CACHE_DIR="$PWD/.cupy"` before Python starts (see
[`verification/modules/local/mock_py_gpu/main.nf`](../verification/modules/local/mock_py_gpu/main.nf)).

**Files a tool keeps in the home directory.** In a `magic-lab` session a kernel's home is a
writable folder of the session (`<session folder>/home/<kernel_name>`), and `magic-render` gives
a render a home of its own too. A tier image therefore needs no cache variable for interactive
use: CuPy, Numba, Matplotlib, fontconfig and packages that keep a folder in `~` find a writable
one, and nothing reaches the user's real home. The folder starts empty in every session, so a
notebook must not expect a file there: pretrained models and other reference files are read
from `MAGIC_MODEL_CACHE` or from the run folder by explicit path, never from a per-user
download folder.

**A GPU step that also runs on the CPU.** A site configuration can leave out the GPU request
and `--nv` for a `process_gpu` task whose `ext.use_gpu` is false. A pipeline with such steps
sets `withLabel: process_gpu { ext.use_gpu = params.use_gpu }` in its own configuration
(the plain form, not a closure); a pipeline that sets nothing always gets the GPU. See
[Running a GPU step without a GPU](site_configuration.md#running-a-gpu-step-without-a-gpu).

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
- **The shared-file guard.** A shared file changed after the stages were rendered fails the
  assembly, naming each stage and file: `stage <stage>: the shared file <name> (md5 ...) is not
  the file the stage was rendered with (md5 ...); render the stage again`. A stage frozen before
  records were written passes only when the report has no shared files. `magic-render`
  rewrites a stage's record after rendering it, and `--assemble` names every stage whose record
  no longer matches the files beside the notebooks.
- **One analysis per run, for now.** `secondary/notebooks/` and `secondary/report/` hold one
  analysis; a run with two `meta` maps would write two reports to one place.
- **Parity.** The image versions must agree everywhere (section 5). Run the checker in the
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

## 4. The report

`QUARTO_ASSEMBLE` writes a website project whose pages are the stages in name order, with the
MaGIC theme in light and dark, a table of contents on every page (level 2), code folded under
each output and one page-level control (Quarto's code tools) that shows the page's whole source
and opens or closes all code.

- **First page.** Without options `index.html` is an overview: the title, the analysis ID, an
  editable introduction and a link to every stage by the `title:` of its notebook. With
  `ext.args` `--landing <stage>` (a stage of the report) `index.html` is a copy of that stage's
  page, made by the rebuild script after the render, so the report opens on it with no redirect;
  there is no overview page and no overview entry in the navbar, and `<stage>.html` exists too.
  `_quarto.yml` then names it (`magic-landing: <stage>`) for later rebuilds.
- **Site map.** The footer of every page holds, beside the lock-up, a `<details>` element
  (`data-magic-sitemap`) listing every page by title; the rebuild script marks each page's own
  entry with `aria-current="page"`.
- **Page elements.** The theme's `magic-pages.css` and `magic-pages.html` act on class names and
  `data-magic-*` hooks that a notebook writes, in either language:
  `.magic-tabs[data-magic-nav=<kind>]` holding `ul.nav.magic-nav` (links with `data-magic-key`)
  and Bootstrap tab panes is a pill navigation; above `data-magic-dropdown-above` entries
  (default 6) it becomes a dropdown labelled with the element's `data-magic-nav-label`;
  `.magic-tabs.magic-subtabs` is a second, smaller navigation for choices inside a pane. Every
  navigation with `data-magic-nav="contrast"` shows the same contrast, and the contrast chosen
  is carried to the report's other pages in their links (`?contrast=<key>`; a page opened with
  it selects that entry when it has one). Figures and tables in a pane that starts hidden get
  their size when it is shown, plotly figures follow the colour scheme, and a static figure in
  the dark theme sits in a light panel. `.magic-figure-card`, `.magic-status-<status>`,
  `.magic-modules-table` with `tr.magic-module-row`, and `.magic-details` are styled for both
  themes.

## 5. Release and deployment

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

## 6. Bringing an existing pipeline over: magic-rnaseq

magic-rnaseq adopted the foundation in its release 1.1.0. Up to 1.0.0 its report was one
self-contained page: a single process, `QUARTO_REPORT`, rendered one template in a report image
over all bundles of the analysis and published `secondary/magic_rnaseq_report.html`. In 1.1.0
that process and its page are replaced, not kept beside the new report. The move consisted of:

1. **Tier images with a kernel.** The differential expression steps already ran in two images,
   `magic-r-de` (`TXIMPORT`, `DESEQ2`, `DE_PLOTS`) and `magic-r-enrich` (`PATHWAY`, `GSVA`,
   `WGCNA`, `STRING_PPI`). Their versions 1.0.2 add IRkernel, knitr, rmarkdown, yaml, the
   htmlwidgets of an interactive page and Quarto to the analysis packages of 1.0.1, and were
   published before the pipeline release; see the README of MaGIC-Containers ("The RNA-seq
   images as tier images (1.0.2)"). The analysis steps moved to 1.0.2 together with the
   stages, so that each tier image appears at one version in the pipeline.
2. **Stage notebooks in place of the report template.** Seven R notebooks in
   `assets/notebooks/`, each a live reader of the bundles of the steps it follows:

   | Notebook | Tier | Bundles it reads |
   |---|---|---|
   | `00_summary.qmd` | `magic-r-de` | every bundle of the run |
   | `10_exploratory.qmd`, `20_differential_expression.qmd` | `magic-r-de` | `deseq2`, `de_plots` |
   | `30_pathway.qmd` | `magic-r-enrich` | `deseq2`, `pathway` |
   | `40_gsva.qmd` | `magic-r-enrich` | `deseq2`, `gsva` |
   | `50_wgcna.qmd` | `magic-r-enrich` | `deseq2`, `wgcna` |
   | `60_string_ppi.qmd` | `magic-r-enrich` | `deseq2`, `string_ppi` |

   The shared files are `magic_conventions.yml` and `magic_notebook.R` from the same folder and
   the figure code of the analysis modules that ran (`magic_de_plots.R`,
   `magic_pathway_plots.R`, ...), which the differential analysis subworkflow emits; a stage
   gets the two notebook files and the figure code its notebook sources.
3. **One `QUARTO_STAGE` alias per tier.** `STAGE_DE` and `STAGE_ENRICH`, each with its
   `container` line, render several notebooks, one task per notebook. A page is rendered when
   every bundle it reads exists, the run summary when any bundle does, so a run without an
   optional module has no page for it. `QUARTO_ASSEMBLE` runs with `--landing 00_summary`: the
   report opens on the run summary.
4. **The kernels file and its checks.** `assets/magic_kernels.json` names the two tiers at
   1.0.2 with unversioned kernel and display names, the assembly image `magic-quarto-assemble`
   1.0.0 and the tier of each of the seven notebooks, and is copied to `pipeline_info/` in
   every run. Its `pipeline` field is `magic-rnaseq`: the field must match
   `^[a-z][a-z0-9-]{0,63}$`, which the manifest name `magic/rnaseq` does not. The CI job
   "kernels file and container parity" of the pipeline runs `validate_kernels.py` and
   `check_parity.py` from a pinned commit of this repository, with one `--stage-process` per
   notebook (three name `STAGE_DE`, four `STAGE_ENRICH`).

Three properties of the pipeline as it was had to change with it, and are what a user of 1.0.0
meets when moving to 1.1.0:

- **Bundle folder names.** 1.0.0 published its bundles under short names (`secondary/de`,
  `secondary/plots`, ...), where the params paths of a stage notebook would not resolve. 1.1.0
  publishes them under the folder names they are emitted with,
  `secondary/<analysis_id>.<module_key>/` (for example `<analysis_id>.deseq2/`,
  `<analysis_id>.de_plots/`).
- **Manifests always published.** `--publish_manifests` is removed, because a stage notebook
  finds its checkpoint through `manifest.json`; `--report_template` is removed with the
  template. A run that still passes either stops at start-up.
- **The report is a folder.** `secondary/report/` holds `index.html` and one page per notebook
  that was rendered, `secondary/notebooks/` the notebooks with their parameters and frozen
  results; `secondary/magic_rnaseq_report.html` is no longer written.

The release was run on a full human dataset (12 samples, every optional module) with Docker on
a workstation and under Apptainer with the SLURM executor, and the cluster output was reopened
with the tools of this repository: a release folder written by `magic-deploy-kernels`, a
`magic-lab` session in which one notebook on each kernel ran without an error, and
`magic-render --assemble`, which rebuilt the report from a re-rendered notebook. The README of
the pipeline states this under "Requirements and tested environments".

magic-rnaseq passes one analysis per run to its differential expression steps, which fits the
one-analysis rule of section 3, and none of these steps reads a MultiQC output.
