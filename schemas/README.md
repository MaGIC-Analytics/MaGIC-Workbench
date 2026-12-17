# `magic_kernels.json`: schema, validator, parity checker

A MaGIC pipeline that renders stage notebooks keeps one kernel manifest as
`assets/magic_kernels.json` and writes it unchanged to `<outdir>/pipeline_info/magic_kernels.json`
on every run. The manifest names the images a release uses for notebooks: the *tiers* (each one
image, one Jupyter kernel), the image that assembles the report, and the tier of every stage
notebook. The kernel tools of this repository read it to deploy and offer exactly these kernels.

| File | Purpose |
|---|---|
| `magic_kernels.schema.json` | JSON Schema (draft 2020-12): the readable specification |
| `validate_kernels.py` | validator: the schema plus the cross-field rules |
| `check_parity.py` | checks that a pipeline's `container` settings agree with its manifest |

Both scripts are standard-library Python 3 (3.8 or later syntax; tested on 3.9 and 3.12) and need
nothing installed.

## The document

```json
{
  "schema_version": "1.0",
  "pipeline": "magic-workbench-verification",
  "pipeline_version": "1.0.0",
  "model_cache_version": null,
  "tiers": [
    { "image": "magic-py-gpu-base", "version": "1.0.0", "language": "python", "gpu": true,
      "kernel_name": "magic-py-gpu-base", "display_name": "MaGIC Python GPU (magic-py-gpu-base)" },
    { "image": "magic-r-sc-base", "version": "1.0.0", "language": "R", "gpu": false,
      "kernel_name": "magic-r-sc-base", "display_name": "MaGIC R single-cell (magic-r-sc-base)" }
  ],
  "assembly": { "image": "magic-quarto-assemble", "version": "1.0.0" },
  "notebooks": { "01_mock_py.qmd": "magic-py-gpu-base", "02_mock_r.qmd": "magic-r-sc-base" }
}
```

Every object is closed (no other keys) and every key shown is required.

| Field | Rule |
|---|---|
| `schema_version` | `1.<minor>`, a string |
| `pipeline` | `^[a-z][a-z0-9-]{0,63}$` |
| `pipeline_version` | SemVer `MAJOR.MINOR.PATCH`, optional `-pre.release`, optional `dev` suffix; no `v`, no `+build` |
| `model_cache_version` | a non-empty string or `null` |
| `tiers` | at least one tier |
| `tiers[].image`, `assembly.image` | `^magic-[a-z0-9-]{1,56}$`; the reference is always `ghcr.io/magic-analytics/<image>:<version>` |
| `tiers[].version`, `assembly.version` | SemVer `MAJOR.MINOR.PATCH`, optional `-pre.release`; no `v`, no `+build` (a tag cannot hold `+`) |
| `tiers[].language` | `python` or `R` |
| `tiers[].gpu` | Boolean: the kernel asks for a GPU when one is available |
| `tiers[].kernel_name` | `^[a-z][a-z0-9-]{0,63}$`, unique, carries no version |
| `tiers[].display_name` | 1 to 80 characters from `A-Z a-z 0-9 space . _ ( ) -`, carries no version |
| `notebooks` | keys `^[A-Za-z0-9_.-]{1,64}\.qmd$`; each value is the `kernel_name` of a tier |

Neither `kernel_name` nor `display_name` carries a version; the exact image version lives only
in `version`. A notebook names its kernel in its front matter, and JupyterLab writes the display
name of the kernel a notebook last ran on into the file when it is saved. A version in either
name would therefore change every notebook at each image release, and a notebook shipped with one
release would no longer match the kernels deployed for the next. Numbers that are part of a
product name stay allowed ("Python 3", "R 4.5"); a three-part dotted number such as `1.0.0` is
not.

## `validate_kernels.py`

```bash
python3 schemas/validate_kernels.py assets/magic_kernels.json
```

Exit status 0 valid, 1 invalid, 2 usage error or unusable schema. One line per problem:
`<file>: <code>: <JSON pointer>: <message>`.

| Code | Rule |
|---|---|
| `K_JSON` | UTF-8, strict JSON (no `NaN`/`Infinity`, no duplicate keys) |
| `K_SCHEMA` | conforms to `magic_kernels.schema.json` |
| `K_UNIQUE` | `kernel_name` values are unique |
| `K_NOTEBOOK` | every `notebooks` value is the `kernel_name` of a tier |
| `K_ASSEMBLY` | the assembly image is not also a tier image |
| `K_VERSION` | a `kernel_name` neither contains its tier's version written with dashes (`magic-x-1-0-0`) nor ends in a dashed version (`-1-0`, `-v2-1`); a `display_name` neither contains its tier's version nor any three-part dotted number (`1.0.0`, the `4.2.2` of `4.2.2-1`) |

As a module: `load_schema()`, `load_kernels(path)`, `validate_document(document, schema)`,
`validate_file(path, schema)`.

## `check_parity.py`

Finds every place a pipeline sets a container for an image of `ghcr.io/magic-analytics` and
checks it against the manifest. Images of other registries and organisations are ignored.

```bash
python3 schemas/check_parity.py assets/magic_kernels.json \
    --modules-dir . \
    --config-flat config_flat.txt \
    --inspect inspect.json \
    --stage-process 01_mock_py.qmd=MAGIC_PIPELINE:STAGE_PY \
    --stage-process 02_mock_r.qmd=MAGIC_PIPELINE:STAGE_R
```

Sources (at least one is required):

- `--modules-dir DIR` (repeatable): every `container` directive in every `main.nf` below `DIR`,
  in the plain form and in the conditional form of nf-core modules (both branches). Comments
  are skipped. This sees every process, including one inside an `if` branch that is switched
  off for the run.
- `--config-flat FILE`: the output of `nextflow -c <config> config -flat`. Read for
  `process.container` and `process.'withName:<selector>'.container` lines. A container set for
  an aliased process (`include { STAGE as STAGE_PY }` plus `withName: '.*:STAGE_PY'`) is visible
  only here.
- `--inspect FILE`: the output of `nextflow inspect -format json`. Nextflow lists every process
  definition once, under its definition name, with only the `withName` overrides that match that
  definition name; aliases and their overrides do not appear. It also lists processes whose
  call is switched off.

Rules:

| Code | Rule |
|---|---|
| `P_KERNELS` | the manifest fails `validate_kernels.py` (no other rule is applied) |
| `P_DRIFT` | an image is seen at more than one version across all sources |
| `P_VERSION` | a tier or the assembly image is seen at a version the manifest does not give it |
| `P_UNUSED` | a tier or the assembly image is not seen at its manifest version anywhere |
| `P_NOTEBOOK` | `--stage-process` names a notebook the manifest does not list |
| `P_STAGE` | a stage process resolves to a container other than its notebook's tier |
| `P_UNRESOLVED` | the container of a stage process cannot be determined from the sources |

Exit status 0 no findings, 1 findings, 2 usage error or unreadable input. One line per finding,
`<code>: <message>`, then a summary line.

**Process names.** `--stage-process NOTEBOOK=PROCESS` takes the name Nextflow gives the task:
`WORKFLOW:SUB:NAME` inside a named workflow, the plain name in the entry workflow. A `withName`
selector matches it as Nextflow does: the selector, a regular expression with an optional
leading `!`, must match the whole qualified name or the whole simple name (the part after the
last `:`). `STAGE_PY`, `.*:STAGE_PY` and `PIPE:STAGE_PY` all match `PIPE:STAGE_PY`;
`.*:STAGE_PY` does not match a plain `STAGE_PY`.

**Resolving a stage process.** Every `withName` line that matches decides, and each must name the
tier (even one that Nextflow would shadow). With none, a `withLabel` container line makes the
process unresolved (labels are not visible to the checker). Otherwise the definition decides:
the `inspect` entry and the scanned directive of the simple name. Last, a plain
`process.container`. Give every stage process its own `withName` container.

### In a pipeline's CI

Run the checks from the pipeline root with the profile and test parameters that CI uses, with a
checkout of this repository beside the pipeline:

```bash
python3 ../magic-workbench/schemas/validate_kernels.py assets/magic_kernels.json
nextflow config -flat -profile docker,test . > "$RUNNER_TEMP/config_flat.txt"
nextflow inspect -format json -profile docker,test . > "$RUNNER_TEMP/inspect.json"
python3 ../magic-workbench/schemas/check_parity.py assets/magic_kernels.json \
    --modules-dir . \
    --config-flat "$RUNNER_TEMP/config_flat.txt" \
    --inspect "$RUNNER_TEMP/inspect.json" \
    --stage-process 01_qc.qmd=MAGIC_PIPELINE:STAGE_QC
```

Add one `--modules-dir` per directory a pipeline includes modules from outside its own tree.
`inspect` evaluates the pipeline script, so it needs the parameters a run needs (`-profile test`
or `-params-file`); neither command pulls an image.

## Tests

```bash
python3 -m unittest discover -s tests/schemas -p 'test_*.py' -v
```

The fixtures in `tests/schemas/fixtures/` include unedited `config -flat` and `inspect` output
of Nextflow 26.10.5 for a small mock pipeline; `test_check_parity.py` lists the commands that
produced them.
