process MOCK_PY {
    tag "$meta.id"
    label 'process_low'
    container "ghcr.io/magic-analytics/magic-py-gpu-base:1.0.0"

    input:
    tuple val(meta), val(x)

    output:
    tuple val(meta), path("*.py.txt"), emit: out

    script:
    """
    echo py > ${meta.id}.py.txt
    """
}
