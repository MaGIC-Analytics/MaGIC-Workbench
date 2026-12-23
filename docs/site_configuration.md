# Site configuration

What a cluster site provides so that the workbench tools work there, and so that any pipeline
whose steps run in tier images shares one image library with the notebook kernels. Written
from the first deployment on a SLURM cluster, which passed every block of the
[cluster runbook](cluster_runbook.md).

This page names keys and Nextflow settings only. A site's own values (paths, partitions,
accounts, host names) belong in its private configuration repository, in two files: the
site file of the tools and the Nextflow configuration that pipelines are run with (`-c`).

## 1. The site file (`site.env`)

Every tool (`magic-deploy-kernels`, `magic-lab`, `magic-render`) reads one site file, named with
`--site-env FILE` or in `MAGIC_SITE_ENV`. It holds plain `KEY=value` lines; blank lines and lines
starting with `#` are ignored. The tools parse the file and never run it: a value is taken
literally (no variables, no quotes, no shell characters), an unknown key is an error, and a file
that every user can write is refused. The reference, with a comment per key, is
[`kernels/site.env.example`](../kernels/site.env.example); every value there is a placeholder.

| Key | Required | Use |
|---|---|---|
| `MAGIC_SHARED_ROOT` | yes | shared storage root, the same path on login and compute nodes: `images/` (one Apptainer image file per image version), `releases/` (the kernels of each pipeline release), `host/` (the JupyterLab host environment) |
| `MAGIC_BIND_ROOTS` | no | data and scratch roots, `:`-separated, bound into every kernel and render at the same path; every run folder and every file a notebook reads must lie below one of them |
| `MAGIC_MODEL_CACHE` | no | model cache, bound read-only and passed to kernels as `MAGIC_MODEL_CACHE`; create the folder before the first session (a kernel says `not bound, no such folder` at every start while it is missing) |
| `MAGIC_LAB_PARTITION_CPU` | no | partition of a CPU session (`magic-lab --cpu`); empty: the cluster's default; see [GPU confinement](#3-gpu-confinement) |
| `MAGIC_LAB_PARTITION_GPU` | no | partition of a GPU session (`magic-lab --gpu`); empty: the cluster's default |
| `MAGIC_LAB_ACCOUNT` | no | account charged for sessions; empty: the user's default account |
| `MAGIC_LAB_GPU_REQUEST` | no | `sbatch` options that request a GPU for `magic-lab --gpu`, as `--name=value` tokens (`--gres=gpu:1` or `--gpus=1`); without it `--gpu` is refused |
| `MAGIC_LAB_CPUS`, `MAGIC_LAB_MEM`, `MAGIC_LAB_TIME` | no | cores, memory and time limit of a session job when `magic-lab` is run without `--cpus`, `--mem`, `--time`; empty: 4, 16G, 08:00:00 |
| `MAGIC_LAB_LOGIN_HOST` | no | login host (`host` or `user@host`) named in the printed `ssh` tunnel command |
| `MAGIC_MICROMAMBA` | no | micromamba binary named in the host environment installer command the tools print when the host environment is missing |

Block 3 of the runbook reads the site file with the tools' own parser and prints every key: the
quickest check that a site file is complete and valid.

## 2. The Nextflow site configuration

Three settings make Nextflow use the same image files as the kernels and keep a GPU task on the
GPU its job was given. They go into the site's Nextflow configuration, beside the executor and
queue settings, and apply to every pipeline run with it:

```groovy
apptainer {
    cacheDir     = '/shared/magic/apptainer-cache'
    // Nextflow stops every run whose libraryDir names a missing folder, so the setting is made
    // only once the folder exists.
    libraryDir   = new File('/shared/magic/images').isDirectory() ? '/shared/magic/images' : null
    // Nextflow starts each Apptainer task with an emptied environment; only these variables
    // reach the task.
    envWhitelist = 'CUDA_VISIBLE_DEVICES'
}

process {
    withLabel: process_gpu {
        // One GPU and the NVIDIA driver in the container, unless the pipeline sets ext.use_gpu
        // to false for the task. The value is compared as text: a parameter given on the
        // command line can reach the task as the text 'false'.
        clusterOptions   = { task.ext.use_gpu.toString() == 'false' ? null : '--gpus=1' }
        containerOptions = { task.ext.use_gpu.toString() == 'false' ? null : '--nv' }
    }
}
```

The paths are placeholders (`<shared root>` is `/shared/magic` here); `--gpus=1` stands for the
site's GPU request, and a `queue` line for a GPU partition goes in the same block when one is
needed. The example passes `nextflow lint`, and `nextflow config -flat` resolves it to
`apptainer.libraryDir = null` while the folder is missing and to the folder once it exists.
The two closures are shown by `nextflow config -flat` as written; they are evaluated per task.

- **`apptainer.libraryDir`** is `<shared root>/images`, the folder `magic-deploy-kernels` fills.
  For an image reference Nextflow looks for the file named after it (the reference with `:` and
  `/` replaced by `-`, plus `.img`, for example
  `ghcr.io-magic-analytics-magic-r-sc-base-1.0.0.img`) in `apptainer.libraryDir` first, then in
  `apptainer.cacheDir`, and pulls only when neither holds it. A deployed release therefore runs
  with no pull. Nextflow stops a run whose `libraryDir` names a folder that does not exist, and
  the same configuration also serves pipelines run before any release is deployed. Either keep
  the conditional form above, or create the folder first (`mkdir -p <shared root>/images`) and
  then write the plain line `libraryDir = '<shared root>/images'`. The condition is evaluated
  where the Nextflow head process starts, so the folder must be visible there.
  `apptainer.ociAutoPull` stays `false`, Nextflow's default, which the verification
  workflow's `apptainer` profile also sets explicitly: the image-library lookup was proven with
  it off.
- **`--nv` and the GPU request** sit on `process_gpu` only, inside a
  `process { withLabel: process_gpu { ... } }` block: `clusterOptions` asks the scheduler for
  the GPU, `containerOptions` gives the container the NVIDIA driver (`--nv`).
  No other label gets either. Both are closures, so that a pipeline can switch them off for a
  task ([below](#running-a-gpu-step-without-a-gpu)), and both are written once. A profile that
  sends `process_gpu` tasks to a GPU partition sets only `queue` for the label: a plain
  `clusterOptions = '--gpus=1'` line in such a profile replaces the closure, and the GPU is
  requested again whatever the pipeline says.
- **`apptainer.envWhitelist` names `CUDA_VISIBLE_DEVICES`.** Nextflow starts every Apptainer
  task under `env -` with only `PATH`, the task's temporary folders and its work directory set,
  so nothing else of the job's environment reaches the task. With the line, each task script
  passes the job's value into the container (`.command.run` holds
  `APPTAINERENV_CUDA_VISIBLE_DEVICES="$CUDA_VISIBLE_DEVICES"`); without it a `process_gpu` task
  started with `--nv` sees every GPU of its node where SLURM does not confine devices. Adding
  the line does not change task hashes, so `-resume` of earlier runs is unaffected. No
  `--cleanenv` is needed: the environment is already emptied, and a variable the image sets
  wins over the host's in any case.

The runbook's block 10 prints the resolved lines (`nextflow config -flat`) before a run, and its
block 12 shows that a run pulled nothing.

### Running a GPU step without a GPU

A pipeline whose GPU steps also run on the CPU says so with the process setting `ext.use_gpu`.
In the pipeline's own configuration:

```groovy
params {
    use_gpu = true
}

process {
    withLabel: process_gpu {
        ext.use_gpu = params.use_gpu
    }
}
```

The closures of the site configuration read the setting for each task:

| `ext.use_gpu` of the task | GPU request | `--nv` |
|---|---|---|
| not set (the pipeline does not use the setting) | yes | yes |
| `true` | yes | yes |
| `false` | no | no |

With `--use_gpu false` a `process_gpu` task is submitted without the GPU request and its
container starts without `--nv`. It keeps everything else of the label: cores, memory, time
limit and partition. A site that uses this therefore sends `process_gpu` tasks to partitions
that accept a job without a GPU.

- **Write the plain form.** `ext.use_gpu = params.use_gpu` reaches the task as a Boolean.
  Written as a closure (`ext.use_gpu = { params.use_gpu }`), a value given on the command line
  reaches the task as the text `false`, which a Boolean test takes for true. The site closures
  compare the value as text, so they handle both forms; pipeline code that needs the choice
  reads `params.use_gpu`, not `task.ext.use_gpu`.
- **`ext` settings combine per key.** A process that gets `ext.args` by name
  (`withName:`) and `ext.use_gpu` by label has both.
- **The step must work without the driver.** Without `--nv` the container holds no NVIDIA
  libraries, so the step sees no device even when its job lands on a GPU node.
- **One run without changing the pipeline:** an extra configuration file with
  `process { withLabel: process_gpu { ext.use_gpu = false } }`, given with `-c` after the site
  configuration, switches the request off for that run. Block 17 of the runbook does this with
  the verification workflow.

Measured with Nextflow 26.10.5 through its SLURM executor, the request and the container
options read from each task's job script (`.command.run`): the three rows of the table for the
plain and the closure form, with and without a partition profile, and the verification
workflow without a GPU.

## 3. GPU confinement

Where SLURM confines devices to a job, a job sees only its own GPUs. Where it does not, a job
sees every GPU of its node (in `nvidia-smi`, with or without `--nv`), and
`CUDA_VISIBLE_DEVICES`, which SLURM sets for a job with a GPU request, is the only restriction.
Kernels pass it into the container themselves: `launch.sh` re-injects it as
`APPTAINERENV_CUDA_VISIBLE_DEVICES` when it is set, and Nextflow tasks get it through
`apptainer.envWhitelist` (section 2). The runbook therefore judges isolation by the device
counts CuPy and PyTorch report inside the container, never by `nvidia-smi`.

**A known property.** A job without a GPU request that lands on a GPU node of a cluster that does
not confine devices has `CUDA_VISIBLE_DEVICES` unset. The Python GPU kernel then starts with
`--nv` (its tier uses a GPU, `nvidia-smi -L` succeeds, and the variable is not `NoDevFiles`) and
sees every GPU of the node. This happens to a CPU session (`magic-lab --cpu`) whose partition
includes GPU nodes. The site can avoid it in two ways:

- CPU-only partitions for CPU sessions (`MAGIC_LAB_PARTITION_CPU`);
- device confinement in SLURM (`ConstrainDevices=yes` in `cgroup.conf`), so that a job sees
  only the GPUs it requested.

## 4. Requirements seen to matter

| Requirement | Why | Checked in the runbook |
|---|---|---|
| Unprivileged user namespaces (`user.max_user_namespaces` above 0 on login and compute nodes) | Apptainer without setuid runs every container in a user namespace | blocks 4 and 5 |
| Apptainer temporary space: `APPTAINER_TMPDIR` (and `APPTAINER_CACHEDIR`) on project storage, not `/tmp` | converting `magic-py-gpu-base` into an image file writes about 15 GB of temporary files; without `APPTAINER_TMPDIR`, `magic-deploy-kernels` uses a temporary folder inside the image library | block 4 |
| Outbound network where the deployment runs (login node, or compute nodes when the conversion runs in a job) | images come from GHCR, the host environment from conda-forge and the Quarto release on GitHub, the checkouts from GitHub | blocks 4 and 5 |
| Shared storage without `noexec`, at the same path on login and compute nodes | the host environment, the `launch.sh` of every kernel and the micromamba binary are executed from it; the image files are read from it on every node | blocks 7 and 8 |
| The login node reaches compute-node ports | the session's JupyterLab listens in the job, and the analyst's tunnel is `ssh -N -L <port>:<node>:<port> <login host>` | block 15 |
| NVIDIA driver 575.57.08 or newer on GPU nodes | the CUDA 12.9 runtime of `magic-py-gpu-base` | block 5 |
| Nextflow 26.10.5 or newer where pipelines are launched | the workflows' `nextflowVersion` | block 4 |
