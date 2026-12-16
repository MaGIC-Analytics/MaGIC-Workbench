include { MOCK_PY           } from './modules/local/mock_py/main'
include { MOCK_R            } from './modules/local/mock_r/main'
include { STAGE as STAGE_PY } from './modules/local/stage/main'
include { STAGE as STAGE_R  } from './modules/local/stage/main'
include { ASSEMBLE          } from './modules/local/assemble/main'
include { QC                } from './modules/local/qc/main'
include { EXTRA_GPU         } from './modules/local/extra_gpu/main'

workflow MOCK_PIPELINE {
    take:
    ch_input

    main:
    QC(ch_input)
    MOCK_PY(ch_input)
    STAGE_PY(MOCK_PY.out.out)
    MOCK_R(MOCK_PY.out.out)
    STAGE_R(MOCK_R.out.out)
    ASSEMBLE(STAGE_PY.out.out.mix(STAGE_R.out.out).groupTuple())
    if (params.run_extra) {
        EXTRA_GPU(ch_input)
    }
}

workflow {
    MOCK_PIPELINE(channel.of([[id: 'PRJ042_S01'], 1]))
}
