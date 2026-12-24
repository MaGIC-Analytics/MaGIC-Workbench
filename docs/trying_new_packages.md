# Trying a package that is not in the tier image

A notebook kernel runs inside its tier image, which is read-only and holds exactly the packages
of the pipeline release. That is what makes a notebook reproduce the pipeline's results. It also
means `pip install` or `install.packages()` into the image fails, and a package in your home
folder is ignored on purpose: in a session the kernel's home is a folder of the session, not
yours, and `PYTHONNOUSERSITE=1` and an `R_LIBS_USER` that names a folder that does not exist
rule out a per-user library in any home.

A new tool, a fresh GitHub release or a candidate step can still be tried in a session: install
it into a **sandbox folder inside the run folder** and add that folder to the search path in the
notebook that uses it. Nothing in the image, the release or another person's session changes.

Two rules keep this from leaking into results:

- **Use it in an exploratory notebook, not in a stage notebook.** A stage notebook feeds the
  report; a page that needs a sandbox package cannot be rebuilt from the release alone, and the
  pipeline's own tasks never see the sandbox.
- **A package that earns its place goes into the image** (last section). The sandbox is for
  finding out whether it does.

## Where the sandbox goes

One folder per kernel, outside `secondary/notebooks/` (Quarto walks every visible folder of the
notebook project), for example:

```
<run folder>/sandbox/magic-py-gpu-base/
<run folder>/sandbox/magic-r-sc-base/
```

The run folder lies below a bind root of the site, so kernels and `magic-render` see it at the
same path. It stays on disk between sessions. Packages built for one tier image are not used
with another.

## Python kernel

The image has `pip` and `setuptools`, no compiler and no `git`: pure-Python packages and
packages with a wheel for Linux x86-64 and the image's Python work; a package that must be
compiled from source does not. Install from a GitHub repository by archive address at a commit,
not with `git+https`.

In a notebook cell:

```python
sandbox = "<run folder>/sandbox/magic-py-gpu-base"

# a release from PyPI
%pip install --no-cache-dir --no-deps --target {sandbox} somepackage==1.2.3

# a GitHub repository at one commit
%pip install --no-cache-dir --no-deps --target {sandbox} https://github.com/<org>/<repo>/archive/<commit sha>.zip
```

Then, at the top of the notebook that uses it:

```python
import sys
sys.path.append("<run folder>/sandbox/magic-py-gpu-base")   # append: the image's packages win
import somepackage
```

- `--no-deps` first. Most dependencies are already in the image at pinned versions; add a
  missing one by name, again with `--no-deps`. Without it pip also downloads its own copies of
  NumPy, PyTorch and others into the sandbox.
- `sys.path.append`, not `insert(0, ...)`: when a package exists in both places, the image's
  copy is the one imported, so the sandbox cannot silently replace a pinned library.
- A package that needs a newer version of something the image pins cannot be tried this way;
  that is a question for a new image version.
- Record what was installed: `%pip list --path {sandbox}`.

## R kernel

The image has the C, C++ and Fortran compilers R was built with and `make`, so source packages
install. It has no `remotes`, `devtools` or `BiocManager`, and no `git`.

In a notebook cell:

```r
sandbox <- "<run folder>/sandbox/magic-r-sc-base"
dir.create(sandbox, recursive = TRUE, showWarnings = FALSE)
.libPaths(c(sandbox, .libPaths()))

# a CRAN release (dependencies that are missing are installed into the sandbox too)
install.packages("somepackage", lib = sandbox, repos = "https://cloud.r-project.org")

# a GitHub repository at one commit (its dependencies are not resolved: install them first)
install.packages("https://github.com/<org>/<repo>/archive/<commit sha>.tar.gz",
                 repos = NULL, type = "source", lib = sandbox)
```

Then, at the top of the notebook that uses it:

```r
.libPaths(c("<run folder>/sandbox/magic-r-sc-base", .libPaths()))
library(somepackage)
```

- R searches the sandbox before the image's library. After an install, look at what arrived
  (`list.files(sandbox)`): if a package the image already has was installed again, a newer
  copy now shadows the pinned one in notebooks that add the sandbox. Remove that folder unless
  the newer version is what you are testing.
- Record what was installed: `installed.packages(lib.loc = sandbox)[, c("Package", "Version")]`.

## What to expect

- Installing needs outbound network on the node where the session runs; the kernel uses the
  node's network.
- The first cell of an exploratory notebook says which sandbox it uses and what is in it, so
  that the result can be traced to a commit or version.
- GPU packages must match the image's CUDA runtime and PyTorch or CuPy version.
- `magic-render` renders a notebook that uses the sandbox, because the run folder is bound;
  the report then depends on files outside the release. Keep such notebooks out of
  `magic_kernels.json` and out of the report.

## From sandbox to release

When the package is worth keeping, it becomes part of a pipeline step:

1. **Image.** A new version of the tier image with the package pinned in its lock: conda-forge
   or bioconda first; a package that exists only on PyPI by the hash-lock rule of the image
   repository; a GitHub-only package at a fixed commit with a recorded checksum. The image's
   smoke test imports it.
2. **Module.** The step that uses it, with tests, pinned to the new image version.
3. **Release.** The pipeline pins the new version in its modules and in `magic_kernels.json`
   (the parity check keeps the two equal); `magic-deploy-kernels` puts the new image file and
   kernels on shared storage.

From then on the batch run and the notebook kernel use the package from the same image file,
and the sandbox copy is no longer needed.
