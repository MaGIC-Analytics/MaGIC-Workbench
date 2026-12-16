process STAGE {
    tag "$meta.id"
    label 'process_low'
    container "ghcr.io/magic-analytics/magic-r-sc-base:1.0.0"

    input:
    tuple val(meta), path(txt)

    output:
    tuple val(meta), path("*.stage.txt"), emit: out

    script:
    """
    cat ${txt} > ${meta.id}.stage.txt
    """
}
