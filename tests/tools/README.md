# Tests of the workbench tools

Run from the repository root. Set `TMPDIR` to choose where temporary folders go.

The notebook checks need the `magic-modules` checkout beside this repository (or
`--modules-dir`): the report theme with its rebuild script,
`modules/magic/quarto/assemble/assets/theme/`, is copied into the test run as
`secondary/notebooks/_magic_theme/`, as a pipeline run publishes it. Without it
`check_notebook_loop.py` stops with a message naming the missing folder.

| Script | Needs | What it checks |
|---|---|---|
| `test_tools.py` | Python 3.8+, Bash | unit tests: image file names, site files, generated kernelspecs, `launch.sh` in its dry-run mode (the three `--nv` conditions with stand-in `nvidia-smi` commands, environment, binds), `magic-deploy-kernels` with a stand-in `apptainer`, `magic-lab` checks and `sbatch` options, `magic-render` checks, freeze guard and dry run, and `magic-render --assemble` run with stand-ins (`apptainer` runs the command here, `quarto` writes the freeze entry, the rebuild script is a stub): the script runs, its messages and exit status reach the user, and the message says what state the report is in |
| `check_kernels.py` | host Apptainer, a deployed release, the host environment's Python; a GPU for the GPU checks | the release kernels started by name through `jupyter_client`: interpreter, thread variables, `PYTHONNOUSERSITE`, `CONDA_PREFIX`, `SLURM_CPUS_PER_TASK`, `anndata`, a CuPy kernel compiled at run time, `R.version.string`, `.libPaths()`, `R_LIBS_USER`, `anndataR`, interrupts; `--nv` conditions through the dry run and real kernels; packages planted in a fake home are not loadable; `MAGIC_BLAS_THREADS` changes the three thread variables only; `tempdir()` and `tempfile` in the kernels lie in the caller's `TMPDIR`; with `MAGIC_KERNEL_HOME` each kernel's home, XDG folders, IPython folder, Matplotlib and CuPy caches lie in its own folder below it, an IPython start-up file of the caller's home is not run, and the caller's home is not written to |
| `check_session.py` | a deployed release and the host environment; any Python 3 | `magic-lab --local` offers exactly the release's kernels although the caller's home, `JUPYTER_PATH` and `JUPYTER_CONFIG_PATH` offer others; per-session Jupyter folders and `MAGIC_KERNEL_HOME`; no news address and no update check (command line, page configuration, empty answers of the two server routes); the SLURM path with the stand-ins in `standins/slurm/` (one job, requested resources, resources from the site file unless an option gives them, GPU request only with `--gpu`, partition and account only from the site file, ssh command, `scancel`) |
| `check_notebook_loop.py` | host Apptainer, a deployed release whose manifest lists the notebooks of `fixtures/published_run/`, the host environment's Python, the `magic-modules` checkout | the notebook loop on the published layout: `magic-render`, open and run each `.qmd` through a session, save without an edit (byte-identical), edit a plot line, re-render, `--assemble` through the run's rebuild script (the Python page's HTML table and the two vendored libraries embedded, no CDN reference in any page, HTML pages only); a kernel of the session keeps its temporary files in the session's `TMPDIR` and has its home in the session's `home/<kernel name>`; the report shows the edit and every freeze hash matches; an unrendered edit blocks `--assemble`; a remote image in a notebook's text makes `--assemble` fail naming the page and the reference, with the message that the report must not be shared, and the next `--assemble` after the fix succeeds |
| `check_nextflow_lookup.sh` | `nextflow` (26.10.5) on `PATH`; no Apptainer | Nextflow runs a process from the image file in `apptainer.libraryDir` named as `magic-deploy-kernels` names it, and pulls when the file is missing (a recording stand-in `apptainer` replaces the runtime) |
| `mutation_checks.sh` | as `test_tools.py`; for the session mutations as `check_session.py` | breaks the file-name rule, each `--nv` condition (launcher and `magic-render`), the passing and binding of `TMPDIR`, `magic-render --assemble` running the rebuild script and honouring its exit status and each part of the session isolation in a copy of the repository, and confirms the matching test fails |
| `run_workstation.sh` | host Apptainer, Docker with the three images (or registry access), network access for the host environment, optionally a GPU | builds a simulated site in a work folder (host environment, deployment twice and as a dry run) and runs all of the above except the Nextflow check |

The workstation scripts take `--work DIR`, which they empty first; for the kernel, session
and notebook checks it must lie below one of the site's bind roots so the kernels can see it.
They point Apptainer's container home at a fake home with `APPTAINER_HOME` (Apptainer takes the
home directory from the user database, not from `HOME`) and set `TMPDIR` to a folder in the
work folder, which `launch.sh` passes into the kernels.

```bash
python3 -m unittest discover -s tests/tools -p 'test_*.py' -v

bash tests/tools/run_workstation.sh --work /path/to/work --micromamba /path/to/micromamba \
    [--quarto-tarball quarto-1.11.9-linux-amd64.tar.gz] [--source docker-daemon|registry]

# Nextflow image lookup, wherever nextflow runs (for example inside a development container)
bash tests/tools/check_nextflow_lookup.sh --work /path/to/work
```

`standins/` holds the commands the tests put first on `PATH`: `nvidia-smi` that succeeds or
fails, `sbatch`, `squeue` and `scancel` that run the job script on this machine, an `apptainer`
that writes a small file instead of building an image, and an `apptainer` that records its
calls and runs a Nextflow task's command without a container.

`fixtures/published_run/` is a run in the published layout with two stage notebooks (Python
GPU tier, whose last cell returns a table as HTML, and R tier) in the byte-stable front-matter
form, their parameter files, a toy bundle each (the `.h5ad` checkpoint is written at test time
by the Python tier image), `_quarto.yml` and `index.qmd` as the pipeline's report step writes
them, `jupytext.toml` and `pipeline_info/magic_kernels.json`. The theme folder is not kept here;
it comes from the `magic-modules` checkout at test time. The bundle manifests hold only what
the notebooks read. `standins/quarto-freeze/` holds a `quarto` that only writes a freeze
entry.
