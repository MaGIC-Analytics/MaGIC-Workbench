#!/usr/bin/env nextflow
/*
 * MaGIC workbench verification workflow
 *
 * A three-step analysis on synthetic data that exercises the notebook chain of a MaGIC
 * pipeline end to end:
 *
 *   1. MOCK_PY_GPU     (Python GPU tier) writes an AnnData checkpoint and records the GPU it saw;
 *                      STAGE_PY renders notebooks/01_mock_py.qmd in the same image.
 *   2. MOCK_R_ANNDATA  (R tier) reads that checkpoint natively with anndataR;
 *                      STAGE_R renders notebooks/02_mock_r.qmd in the same image.
 *   3. QUARTO_ASSEMBLE builds the report from the frozen stage results in an image with no
 *                      R and no Python; assets/magic_kernels.json goes to pipeline_info/.
 *
 * Both stage notebooks read assets/magic_verification.yml, a file shared by the stages: each
 * stage render gets it beside its notebook and records its md5, and QUARTO_ASSEMBLE publishes
 * it once in secondary/notebooks/ after checking every stage's record against it.
 *
 * QUARTO_STAGE and QUARTO_ASSEMBLE come from a checkout of MaGIC-Modules beside this
 * repository (../magic-modules, relative to the magic-workbench checkout); see README.md.
 * A pipeline that renders stage notebooks follows the same wiring.
 */

include { MOCK_PY_GPU                 } from './modules/local/mock_py_gpu'
include { MOCK_R_ANNDATA              } from './modules/local/mock_r_anndata'
// One alias of the stage module per tier: each alias has its own container line in
// conf/modules.config, checked against assets/magic_kernels.json.
include { QUARTO_STAGE as STAGE_PY    } from '../../magic-modules/modules/magic/quarto/stage'
include { QUARTO_STAGE as STAGE_R     } from '../../magic-modules/modules/magic/quarto/stage'
include { QUARTO_ASSEMBLE             } from '../../magic-modules/modules/magic/quarto/assemble'

/*
 * Parameter types. The defaults are in nextflow.config. A value given on the command line
 * arrives as text; Nextflow converts it to the type declared here (`--expect_gpu false` is
 * false, `--n_cells 80` is the integer 80) and stops at start-up when it cannot.
 */
params {
    outdir: String
    analysis_id: String
    n_cells: Integer
    n_genes: Integer
    seed: Integer
    expect_gpu: Boolean
    publish_dir_mode: String
}

workflow {
    main:
    // ---------------------------------------------------------------------------------------
    // Start-up checks: nothing runs when one fails.
    // ---------------------------------------------------------------------------------------
    def modules_root = "${projectDir}/../../magic-modules/modules/magic/quarto"
    def theme = file("${modules_root}/assemble/assets/theme")
    if( !theme.isDirectory() ) {
        error "The report theme ${theme} was not found: check out MaGIC-Modules as magic-modules beside the magic-workbench checkout (see verification/README.md)."
    }
    def problems = []
    if( !params.outdir ) {
        problems << '--outdir is required'
    }
    if( !(params.analysis_id ==~ /[A-Za-z0-9_.-]{1,64}/) ) {
        problems << "--analysis_id must match ^[A-Za-z0-9_.-]{1,64}\$ (got '${params.analysis_id}')"
    }
    if( params.n_cells < 3 || params.n_cells > 1000000 ) {
        problems << '--n_cells must be between 3 and 1000000'
    }
    if( params.n_genes < 3 || params.n_genes > 100000 ) {
        problems << '--n_genes must be between 3 and 100000'
    }
    if( params.seed < 0 ) {
        problems << '--seed must not be negative'
    }
    if( !(params.publish_dir_mode in ['copy', 'copyNoFollow', 'link', 'rellink', 'symlink', 'move']) ) {
        problems << '--publish_dir_mode must be one of copy, copyNoFollow, link, rellink, symlink, move'
    }
    // The kernels file names this release: it must agree with the manifest, and every
    // notebook it lists must be shipped.
    def kernels_file = file("${projectDir}/assets/magic_kernels.json")
    def kernels = new groovy.json.JsonSlurper().parse(kernels_file.toFile())
    if( kernels.pipeline != workflow.manifest.name || kernels.pipeline_version != workflow.manifest.version ) {
        problems << "assets/magic_kernels.json names ${kernels.pipeline} ${kernels.pipeline_version}, but this is ${workflow.manifest.name} ${workflow.manifest.version}"
    }
    def notebooks = ['01_mock_py.qmd', '02_mock_r.qmd']
    if( (kernels.notebooks.keySet() as List).sort() != notebooks ) {
        problems << "assets/magic_kernels.json must list exactly the notebooks ${notebooks.join(', ')}"
    }
    if( problems ) {
        error "The run cannot start:\n  - ${problems.join('\n  - ')}"
    }

    log.info "Analysis ${params.analysis_id}: ${params.n_cells} cells x ${params.n_genes} genes, seed ${params.seed}; " +
        (params.expect_gpu ? 'the Python GPU stage fails without a CUDA device' : 'the Python GPU stage runs on the CPU when it sees no CUDA device')

    // The kernels file goes unchanged to pipeline_info/ in every run.
    kernels_file.copyTo("${params.outdir}/pipeline_info/magic_kernels.json")

    def meta = [id: params.analysis_id]
    def notebook_py = file("${projectDir}/notebooks/01_mock_py.qmd", checkIfExists: true)
    def notebook_r = file("${projectDir}/notebooks/02_mock_r.qmd", checkIfExists: true)
    // Files every stage reads from beside its notebook; given to each stage render and to the
    // assembly, which publishes them
    def shared_files = [file("${projectDir}/assets/magic_verification.yml", checkIfExists: true)]

    // ---------------------------------------------------------------------------------------
    // 1. Python GPU tier: checkpoint, then the stage notebook rendered in the same image
    // ---------------------------------------------------------------------------------------
    MOCK_PY_GPU(channel.of(meta))

    def stage_py_input = MOCK_PY_GPU.out.bundle
        .multiMap { m, bundle ->
            notebook: [m, notebook_py]
            bundles: [bundle]
            primary: []
        }
    STAGE_PY(stage_py_input.notebook, stage_py_input.bundles, stage_py_input.primary, shared_files, [[], []])

    // ---------------------------------------------------------------------------------------
    // 2. R tier: the checkpoint read with anndataR, then the stage notebook in the same image.
    //    The notebook reads both bundles, joined on the whole meta map.
    // ---------------------------------------------------------------------------------------
    MOCK_R_ANNDATA(MOCK_PY_GPU.out.bundle)

    def stage_r_input = MOCK_PY_GPU.out.bundle
        .join(MOCK_R_ANNDATA.out.bundle, failOnMismatch: true, failOnDuplicate: true)
        .multiMap { m, py_bundle, r_bundle ->
            notebook: [m, notebook_r]
            bundles: [py_bundle, r_bundle]
            primary: []
        }
    STAGE_R(stage_r_input.notebook, stage_r_input.bundles, stage_r_input.primary, shared_files, [[], []])

    // ---------------------------------------------------------------------------------------
    // 3. The report, from the frozen results of every stage of the analysis. The lists are
    //    sorted by file name, so the task's inputs do not depend on which stage ended first.
    // ---------------------------------------------------------------------------------------
    def stages = STAGE_PY.out.stage
        .mix(STAGE_R.out.stage)
        .groupTuple(sort: { a, b -> a.name <=> b.name })
    QUARTO_ASSEMBLE(stages, theme, shared_files)

    // ---------------------------------------------------------------------------------------
    // Software versions of every task, collated into pipeline_info/software_versions.yml
    // ---------------------------------------------------------------------------------------
    channel.topic('versions')
        .map { versions_file -> versions_file.text.trim() }
        .unique()
        .collectFile(
            name: 'software_versions.yml',
            storeDir: "${params.outdir}/pipeline_info",
            sort: true,
            newLine: true
        )
}
