process QC {
    tag "$meta.id"
    label 'process_single'
    container 'quay.io/biocontainers/fastqc:0.12.1--hdfd78af_0'

    input:
    tuple val(meta), val(x)

    output:
    tuple val(meta), path("*.qc.txt"), emit: out

    script:
    """
    echo qc > ${meta.id}.qc.txt
    """
}
