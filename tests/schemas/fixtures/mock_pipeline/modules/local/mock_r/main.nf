process MOCK_R {
    tag "$meta.id"
    label 'process_low'
    container "${ workflow.containerEngine in ['singularity', 'apptainer'] && !task.ext.singularity_pull_docker_container
        ? 'oras://ghcr.io/magic-analytics/magic-r-sc-base:1.0.0'
        : 'ghcr.io/magic-analytics/magic-r-sc-base:1.0.0' }"

    input:
    tuple val(meta), path(txt)

    output:
    tuple val(meta), path("*.r.txt"), emit: out

    script:
    """
    cat ${txt} > ${meta.id}.r.txt
    """
}
