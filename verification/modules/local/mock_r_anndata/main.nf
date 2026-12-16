// A stand-in for an R analysis step on a Python checkpoint: reads the .h5ad of a mock_py_gpu
// bundle with anndataR (no Python involved) and writes a per-cluster table. The analysis code
// is templates/mock_r_anndata.R; the option comes from ext.args (--cluster_key).
process MOCK_R_ANNDATA {
    tag "${meta.id}"
    label 'process_low'

    container 'ghcr.io/magic-analytics/magic-r-sc-base:1.0.0'

    input:
    tuple val(meta), path(bundle)

    output:
    tuple val(meta), path("${prefix}.mock_r_anndata"), emit: bundle
    path "versions.yml", emit: versions, topic: versions

    when:
    task.ext.when == null || task.ext.when

    script:
    prefix = task.ext.prefix ?: "${meta.id}"
    template 'mock_r_anndata.R'

    stub:
    prefix = task.ext.prefix ?: "${meta.id}"
    """
    mkdir -p "${prefix}.mock_r_anndata/tables"
    touch "${prefix}.mock_r_anndata/manifest.json"
    touch "${prefix}.mock_r_anndata/tables/${prefix}.cluster_summary.tsv"
    touch "${prefix}.mock_r_anndata/tables/${prefix}.r_session.tsv"

    {
        echo '"${task.process}":'
        echo "    r-base: \$(Rscript -e 'cat(paste(R.version[[\"major\"]], R.version[[\"minor\"]], sep = \".\"))')"
        echo "    bioconductor-anndatar: \$(Rscript -e 'cat(as.character(packageVersion(\"anndataR\")))')"
        echo "    bioconductor-rhdf5: \$(Rscript -e 'cat(as.character(packageVersion(\"rhdf5\")))')"
        echo "    r-jsonlite: \$(Rscript -e 'cat(as.character(packageVersion(\"jsonlite\")))')"
    } > versions.yml
    """
}
