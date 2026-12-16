"""MOCK_PY_GPU: a synthetic single-cell checkpoint and a record of the GPU the task could see.

Writes one bundle directory <prefix>.mock_py_gpu/ (manifest schema 1.1):
  data/<prefix>.h5ad                    AnnData checkpoint: sparse (CSR) Poisson counts in X,
                                        obs "cluster" (categorical) and "n_counts" (integer),
                                        var "gene_symbol", obsm "X_umap" (two-dimensional)
  tables/<prefix>.cluster_sizes.tsv     cells and total counts per cluster
  tables/<prefix>.gpu_diagnostics.tsv   what the task saw: CUDA_VISIBLE_DEVICES,
                                        SLURM_CPUS_PER_TASK, devices seen by CuPy and by
                                        PyTorch (no nvidia-smi), device names, whether a CuPy
                                        kernel compiled and ran, the thread variables
  manifest.json

Every value is synthetic and fixed by --seed. Cell i belongs to cluster c<1 + i mod 3>, and
each cluster expresses its own block of genes more strongly.

Without a visible CUDA device the stage still ends with status "ok", adds the warning code
gpu_not_visible and runs on the CPU. With --expect_gpu true it stops instead (exit 1).

Options: --analysis_id ID --prefix PREFIX (from the process), --n_cells N --n_genes N --seed N
--expect_gpu true|false (from ext.args). The caller sets CUPY_CACHE_DIR before Python starts:
anndata imports CuPy, which creates its kernel cache folder at import time.

Like a Nextflow template, the file holds no dollar sign and no backslash of its own (tab and
newline come from chr()).
"""

import argparse
import json
import os
import re
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import scipy.sparse as sp

MODULE = "mock_py_gpu"
ID_RE = re.compile(r"[A-Za-z0-9_.-]{1,64}")
CLUSTERS = ["c1", "c2", "c3"]
TAB, NL = chr(9), chr(10)


def fail(message):
    print("MOCK_PY_GPU error: " + message, file=sys.stderr)
    sys.exit(1)


def parse_args(argv):
    parser = argparse.ArgumentParser(prog="mock_py_gpu", allow_abbrev=False)
    parser.add_argument("--analysis_id", required=True)
    parser.add_argument("--prefix", required=True)
    parser.add_argument("--n_cells", type=int, default=500)
    parser.add_argument("--n_genes", type=int, default=50)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--expect_gpu", choices=["true", "false"], default="false")
    args = parser.parse_args(argv)
    for name in ("analysis_id", "prefix"):
        if not ID_RE.fullmatch(getattr(args, name)):
            fail("--%s must be 1 to 64 letters, digits, _ . -" % name)
    if not 3 <= args.n_cells <= 1000000:
        fail("--n_cells must be between 3 and 1000000")
    if not 3 <= args.n_genes <= 100000:
        fail("--n_genes must be between 3 and 100000")
    if args.seed < 0:
        fail("--seed must not be negative")
    return args


def env_value(name):
    value = os.environ.get(name)
    return "(unset)" if value is None else value


def probe_gpu():
    """Devices as CuPy and PyTorch see them, and one small computation on each."""
    found = {}
    try:
        import cupy

        try:
            count = cupy.cuda.runtime.getDeviceCount()
        except Exception:  # no driver or no device: CuPy raises instead of returning 0
            count = 0
        names = []
        for i in range(count):
            name = cupy.cuda.runtime.getDeviceProperties(i)["name"]
            names.append(name.decode() if isinstance(name, bytes) else str(name))
        found["cupy_device_count"] = count
        found["cupy_device_names"] = ";".join(names)
        if count:
            try:
                square = cupy.ElementwiseKernel("float32 x", "float32 y", "y = x * x", "magic_square")
                values = cupy.arange(1024, dtype=cupy.float32)
                expected = np.arange(1024, dtype=np.float32) ** 2
                ok = bool(np.array_equal(cupy.asnumpy(square(values)), expected))
                found["cupy_kernel"] = "compiled and ran" if ok else "ran with a wrong result"
            except Exception as err:
                found["cupy_kernel"] = "failed: %s" % type(err).__name__
        else:
            found["cupy_kernel"] = "not run (no device)"
    except Exception as err:
        found.update(cupy_device_count=0, cupy_device_names="", cupy_kernel="CuPy unusable: %s" % type(err).__name__)
    try:
        import torch

        count = torch.cuda.device_count() if torch.cuda.is_available() else 0
        found["torch_device_count"] = count
        found["torch_device_names"] = ";".join(torch.cuda.get_device_name(i) for i in range(count))
        if count:
            try:
                total = (torch.ones(256, device="cuda") * 2).sum().item()
                found["torch_cuda_op"] = "ran" if total == 512 else "ran with a wrong result"
            except Exception as err:
                found["torch_cuda_op"] = "failed: %s" % type(err).__name__
        else:
            found["torch_cuda_op"] = "not run (no device)"
        found["torch_num_threads"] = torch.get_num_threads()
    except Exception as err:
        found.update(torch_device_count=0, torch_device_names="", torch_cuda_op="PyTorch unusable: %s" % type(err).__name__,
                     torch_num_threads=0)
    return found


def synthetic_anndata(analysis_id, n_cells, n_genes, seed):
    import anndata

    rng = np.random.default_rng(seed)
    cluster = np.array(CLUSTERS)[np.arange(n_cells) % len(CLUSTERS)]
    block = max(1, n_genes // len(CLUSTERS))
    rate = np.ones((n_cells, n_genes))
    for k, name in enumerate(CLUSTERS):
        rate[np.ix_(cluster == name, range(k * block, min(n_genes, (k + 1) * block)))] = 4.0
    counts = rng.poisson(rate).astype(np.float32)
    centres = {"c1": (-2.0, 0.0), "c2": (2.0, 0.0), "c3": (0.0, 2.5)}
    umap = np.array([centres[c] for c in cluster]) + rng.normal(scale=0.5, size=(n_cells, 2))
    obs = pd.DataFrame(
        {
            "cluster": pd.Categorical(cluster, categories=CLUSTERS),
            "n_counts": counts.sum(axis=1).astype(np.int64),
        },
        index=pd.Index(["%s_C%06d" % (analysis_id, i) for i in range(1, n_cells + 1)]),
    )
    var = pd.DataFrame(
        {"gene_symbol": ["Sym%d" % j for j in range(1, n_genes + 1)]},
        index=pd.Index(["GENE%05d" % j for j in range(1, n_genes + 1)]),
    )
    return anndata.AnnData(X=sp.csr_matrix(counts), obs=obs, var=var, obsm={"X_umap": umap})


def write_tsv(path, header, rows):
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(TAB.join(header) + NL)
        for row in rows:
            handle.write(TAB.join(str(v) for v in row) + NL)


def artifact(kind, atype, fmt, path, title, caption):
    return {"id": "%s.%s" % (MODULE, kind), "type": atype, "format": fmt, "path": path,
            "section": "single_cell", "kind": kind, "contrast_id": None, "title": title, "caption": caption}


def main(argv):
    args = parse_args(argv)
    gpu = probe_gpu()
    devices = max(gpu["cupy_device_count"], gpu["torch_device_count"])
    kernel_ok = gpu["cupy_kernel"] == "compiled and ran" and gpu["torch_cuda_op"] == "ran"
    if args.expect_gpu == "true" and devices == 0:
        fail("--expect_gpu true, but no CUDA device is visible to this task (CUDA_VISIBLE_DEVICES=%s, "
             "CuPy devices %d, PyTorch devices %d). Run with a GPU profile (-profile docker,gpu) "
             "or on a GPU node." % (env_value("CUDA_VISIBLE_DEVICES"), gpu["cupy_device_count"], gpu["torch_device_count"]))
    if args.expect_gpu == "true" and not kernel_ok:
        fail("--expect_gpu true, but the GPU computations did not succeed (CuPy kernel: %s; PyTorch: %s)"
             % (gpu["cupy_kernel"], gpu["torch_cuda_op"]))

    out = Path("%s.%s" % (args.prefix, MODULE))
    (out / "data").mkdir(parents=True, exist_ok=True)
    (out / "tables").mkdir(parents=True, exist_ok=True)

    adata = synthetic_anndata(args.analysis_id, args.n_cells, args.n_genes, args.seed)
    h5ad = "data/%s.h5ad" % args.prefix
    adata.write_h5ad(out / h5ad)

    totals = adata.obs.groupby("cluster", observed=False)["n_counts"].agg(["size", "sum"])
    sizes = "tables/%s.cluster_sizes.tsv" % args.prefix
    write_tsv(out / sizes, ["cluster", "n_cells", "total_counts"],
              [[name, int(row["size"]), int(row["sum"])] for name, row in totals.iterrows()])

    diagnostics = [
        ("cuda_visible_devices", env_value("CUDA_VISIBLE_DEVICES")),
        ("slurm_cpus_per_task", env_value("SLURM_CPUS_PER_TASK")),
        ("cupy_device_count", gpu["cupy_device_count"]),
        ("cupy_device_names", gpu["cupy_device_names"] or "(none)"),
        ("cupy_kernel", gpu["cupy_kernel"]),
        ("torch_device_count", gpu["torch_device_count"]),
        ("torch_device_names", gpu["torch_device_names"] or "(none)"),
        ("torch_cuda_op", gpu["torch_cuda_op"]),
        ("omp_num_threads", env_value("OMP_NUM_THREADS")),
        ("openblas_num_threads", env_value("OPENBLAS_NUM_THREADS")),
        ("mkl_num_threads", env_value("MKL_NUM_THREADS")),
        ("torch_num_threads", gpu["torch_num_threads"]),
        ("gpu_visible", "true" if devices else "false"),
    ]
    table = "tables/%s.gpu_diagnostics.tsv" % args.prefix
    write_tsv(out / table, ["item", "value"], diagnostics)

    warnings = []
    if devices == 0:
        warnings.append("gpu_not_visible:no CUDA device was visible to CuPy or PyTorch; the stage ran on the CPU")
        print("MOCK_PY_GPU warning: no CUDA device visible; continuing on the CPU (gpu_not_visible)", file=sys.stderr)
    elif not kernel_ok:
        warnings.append("gpu_check_failed:a CUDA device was visible but a GPU computation did not succeed")
        print("MOCK_PY_GPU warning: a CUDA device is visible but a GPU computation failed (gpu_check_failed)",
              file=sys.stderr)

    manifest = {
        "schema_version": "1.1",
        "module": MODULE,
        "analysis_id": args.analysis_id,
        "status": "ok",
        "status_reason": None,
        "params": {"n_cells": args.n_cells, "n_genes": args.n_genes, "seed": args.seed,
                   "expect_gpu": args.expect_gpu == "true"},
        "artifacts": [
            artifact("checkpoint", "data", "h5ad", h5ad, "AnnData checkpoint",
                     "Synthetic counts, clusters and a two-dimensional embedding."),
            artifact("cluster_sizes", "table", "tsv", sizes, "Cells per cluster",
                     "Number of cells and total counts in each cluster."),
            artifact("gpu_diagnostics", "table", "tsv", table, "GPU diagnostics",
                     "CUDA devices and thread settings as the task saw them."),
        ],
        "metrics": {"n_cells": int(adata.n_obs), "n_genes": int(adata.n_vars), "gpu_devices": int(devices)},
        "warnings": warnings,
    }
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2) + NL, encoding="utf-8")
    print("MOCK_PY_GPU: %d cells x %d genes, CUDA devices visible: %d" % (adata.n_obs, adata.n_vars, devices))


if __name__ == "__main__":
    main(sys.argv[1:])
