// One process with a container from the magic-analytics organisation. Used by
// check_nextflow_lookup.sh to see which image file Nextflow hands to Apptainer.

process LOOKUP {
    container 'ghcr.io/magic-analytics/magic-r-sc-base:1.0.0'

    output:
    path 'done.txt'

    script:
    """
    echo done > done.txt
    """
}

workflow {
    LOOKUP()
}
