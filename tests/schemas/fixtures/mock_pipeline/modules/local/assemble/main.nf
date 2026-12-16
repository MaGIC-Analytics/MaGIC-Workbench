process ASSEMBLE {
    tag "$meta.id"
    label 'process_low'
    container 'ghcr.io/magic-analytics/magic-quarto-assemble:1.0.0'

    input:
    tuple val(meta), path(txt)

    output:
    tuple val(meta), path("*.report.txt"), emit: out

    script:
    """
    cat ${txt} > ${meta.id}.report.txt
    """
}
