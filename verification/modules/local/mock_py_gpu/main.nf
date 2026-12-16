// A stand-in for a GPU analysis step: writes a small synthetic AnnData checkpoint and records
// which CUDA devices the task could see. The analysis code is templates/mock_py_gpu.py; the
// options come from ext.args (--n_cells, --n_genes, --seed, --expect_gpu).
process MOCK_PY_GPU {
    tag "${meta.id}"
    label 'process_gpu'

    container 'ghcr.io/magic-analytics/magic-py-gpu-base:1.0.0'

    input:
    val(meta)

    output:
    tuple val(meta), path("${prefix}.mock_py_gpu"), emit: bundle
    path "versions.yml", emit: versions, topic: versions

    when:
    task.ext.when == null || task.ext.when

    script:
    prefix = task.ext.prefix ?: "${meta.id}"
    args = task.ext.args ?: ''
    // The template is copied into the task as it is (no Nextflow interpolation) and run by the
    // shell below, which sets CuPy's cache folder before Python starts.
    code = file("${moduleDir}/templates/mock_py_gpu.py").text
    """
    # anndata imports CuPy, and CuPy creates its kernel cache folder when it is imported; the
    # container's HOME may not be writable, so the folder is a hidden one in the task directory.
    export CUPY_CACHE_DIR="\$PWD/.cupy"

    cat > .mock_py_gpu.py <<'MAGIC_TEMPLATE_END'
${code}
MAGIC_TEMPLATE_END
    python3 -I .mock_py_gpu.py --analysis_id '${meta.id}' --prefix '${prefix}' ${args}

    {
        echo '"${task.process}":'
        echo "    python: \$(python3 -I -c 'import platform; print(platform.python_version())')"
        for p in anndata cupy torch; do
            echo "    \$p: \$(python3 -I -c 'import sys; from importlib.metadata import version; print(version(sys.argv[1]))' "\$p")"
        done
    } > versions.yml
    """

    stub:
    prefix = task.ext.prefix ?: "${meta.id}"
    """
    mkdir -p "${prefix}.mock_py_gpu/data" "${prefix}.mock_py_gpu/tables"
    touch "${prefix}.mock_py_gpu/manifest.json"
    touch "${prefix}.mock_py_gpu/data/${prefix}.h5ad"
    touch "${prefix}.mock_py_gpu/tables/${prefix}.cluster_sizes.tsv"
    touch "${prefix}.mock_py_gpu/tables/${prefix}.gpu_diagnostics.tsv"

    {
        echo '"${task.process}":'
        echo "    python: \$(python3 -I -c 'import platform; print(platform.python_version())')"
        for p in anndata cupy torch; do
            echo "    \$p: \$(python3 -I -c 'import sys; from importlib.metadata import version; print(version(sys.argv[1]))' "\$p")"
        done
    } > versions.yml
    """
}
