#!/usr/bin/env python3
"""Unit tests for schemas/check_parity.py (standard library unittest).

Run from the repository root:
    python3 -m unittest discover -s tests/schemas -p 'test_*.py' -v

Fixtures (tests/schemas/fixtures/):
    magic_kernels.json       the manifest of the mock pipeline
    mock_pipeline/           a small Nextflow pipeline: MOCK_PY and MOCK_R in the two tier
                             images (MOCK_R in the conditional nf-core form), one STAGE module
                             aliased as STAGE_PY and STAGE_R with withName container overrides
                             ('.*:STAGE_PY' and 'STAGE_R'), ASSEMBLE in the assembly image, QC
                             in a public image, and EXTRA_GPU inside an `if (params.run_extra)`
                             branch that is off by default
    mock_pipeline_overrides/ the extra configs passed with -c for the override variants
    nextflow_output/         unedited output of Nextflow 26.10.5 for that pipeline, produced
                             from its directory with:
        nextflow config -flat -profile docker .                       > clean.config_flat.txt
        nextflow inspect -format json -profile docker .               > clean.inspect.json
        nextflow inspect -format json -profile apptainer .            > clean_apptainer.inspect.json
        nextflow -c override_drift.config config -flat -profile docker .   > override_drift.config_flat.txt
        nextflow -c override_drift.config inspect -format json -profile docker . > override_drift.inspect.json
        nextflow -c wrong_tier.config config -flat -profile docker .       > wrong_tier.config_flat.txt
        nextflow -c wrong_tier.config inspect -format json -profile docker .     > wrong_tier.inspect.json
      and, with EXTRA_GPU's container changed to magic-py-gpu-base:0.9.0 (the inactive-drift
      variant that InactiveBranch builds in a temporary copy):
        nextflow inspect -format json -profile docker .               > inactive_drift.inspect.json
    What they show: inspect lists every process definition once under its definition name
    (STAGE, not STAGE_PY or STAGE_R), including EXTRA_GPU whose branch is off, and does not
    apply the alias overrides; the flat config carries those overrides.
"""

import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCHEMAS = os.path.join(os.path.dirname(os.path.dirname(HERE)), "schemas")
sys.path.insert(0, SCHEMAS)

import check_parity as cp  # noqa: E402

FIXTURES = os.path.join(HERE, "fixtures")
KERNELS = os.path.join(FIXTURES, "magic_kernels.json")
PIPELINE = os.path.join(FIXTURES, "mock_pipeline")
OUTPUT = os.path.join(FIXTURES, "nextflow_output")
STAGES = ["--stage-process", "01_mock_py.qmd=MOCK_PIPELINE:STAGE_PY",
          "--stage-process", "02_mock_r.qmd=MOCK_PIPELINE:STAGE_R"]


def output(name):
    return os.path.join(OUTPUT, name)


def run(argv):
    """Return (exit status, stdout lines, stderr text)."""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        status = cp.main(argv)
    return status, out.getvalue().splitlines(), err.getvalue()


def codes(lines):
    return sorted(line.split(":", 1)[0] for line in lines if not line.startswith("check_parity:"))


class Temp(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = self._tmp.name

    def tearDown(self):
        self._tmp.cleanup()

    def pipeline_copy(self, edits=()):
        """Copy the mock pipeline; edits are (relative file, old text, new text)."""
        target = os.path.join(self.tmp, "pipeline")
        shutil.copytree(PIPELINE, target)
        for rel, old, new in edits:
            path = os.path.join(target, rel)
            with open(path) as handle:
                text = handle.read()
            self.assertIn(old, text, "fixture edit does not apply to %s" % rel)
            with open(path, "w") as handle:
                handle.write(text.replace(old, new))
        return target

    def kernels_copy(self, change):
        with open(KERNELS) as handle:
            document = json.load(handle)
        change(document)
        path = os.path.join(self.tmp, "magic_kernels.json")
        with open(path, "w") as handle:
            json.dump(document, handle)
        return path

    def write(self, name, text):
        path = os.path.join(self.tmp, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as handle:
            handle.write(text)
        return path

    def module(self, name, body):
        """A one-process main.nf under <tmp>/modules/<name>/; returns the modules directory."""
        self.write(os.path.join("modules", name, "main.nf"), body)
        return os.path.join(self.tmp, "modules")


class CleanPipeline(Temp):
    def test_all_sources_clean(self):
        status, lines, _ = run([KERNELS, "--modules-dir", PIPELINE,
                                "--config-flat", output("clean.config_flat.txt"),
                                "--inspect", output("clean.inspect.json")] + STAGES)
        self.assertEqual(status, 0, lines)
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0].startswith("check_parity: no findings (6 directive(s) in 7 main.nf file(s), "
                                            "2 flat config container line(s), 6 inspect process(es))"), lines)

    def test_apptainer_inspect_clean(self):
        # The conditional directive yields oras://ghcr.io/... under apptainer; same image.
        status, lines, _ = run([KERNELS, "--inspect", output("clean_apptainer.inspect.json"),
                                "--config-flat", output("clean.config_flat.txt")] + STAGES)
        self.assertEqual(status, 0, lines)

    def test_each_source_alone_is_clean(self):
        for source in (["--modules-dir", PIPELINE], ["--inspect", output("clean.inspect.json")]):
            with self.subTest(source=source[0]):
                status, lines, _ = run([KERNELS] + source)
                self.assertEqual(status, 0, lines)


class ModuleDrift(Temp):
    def test_one_module_ahead_of_the_manifest(self):
        # Only the second branch of MOCK_R's conditional directive changes.
        pipeline = self.pipeline_copy([("modules/local/mock_r/main.nf",
                                        ": 'ghcr.io/magic-analytics/magic-r-sc-base:1.0.0'",
                                        ": 'ghcr.io/magic-analytics/magic-r-sc-base:1.1.0'")])
        status, lines, _ = run([KERNELS, "--modules-dir", pipeline])
        self.assertEqual(status, 1)
        self.assertEqual(codes(lines), ["P_DRIFT", "P_VERSION"], lines)
        self.assertTrue(any("magic-r-sc-base:1.1.0" in line and "mock_r/main.nf:4 (MOCK_R)" in line
                            for line in lines), lines)

    def test_every_module_moved_but_not_the_manifest(self):
        edits = [(rel, "magic-r-sc-base:1.0.0", "magic-r-sc-base:1.1.0")
                 for rel in ("modules/local/mock_r/main.nf", "modules/local/stage/main.nf")]
        pipeline = self.pipeline_copy(edits)
        status, lines, _ = run([KERNELS, "--modules-dir", pipeline])
        self.assertEqual(status, 1)
        self.assertEqual(codes(lines), ["P_UNUSED", "P_VERSION"], lines)
        self.assertIn("P_UNUSED: tiers/1 ghcr.io/magic-analytics/magic-r-sc-base:1.0.0 is not used by any source",
                      lines)

    def test_assembly_version(self):
        pipeline = self.pipeline_copy([("modules/local/assemble/main.nf",
                                        "magic-quarto-assemble:1.0.0", "magic-quarto-assemble:1.0.1")])
        status, lines, _ = run([KERNELS, "--modules-dir", pipeline])
        self.assertEqual(status, 1)
        self.assertEqual(codes(lines), ["P_UNUSED", "P_VERSION"], lines)
        self.assertTrue(all("magic-quarto-assemble" in line for line in lines[:-1]), lines)

    def test_drift_of_an_image_outside_the_manifest(self):
        modules = self.module("a", 'process A {\n    container "ghcr.io/magic-analytics/magic-r-report:1.0.0"\n}\n')
        self.module("b", "process B {\n    container 'ghcr.io/magic-analytics/magic-r-report:1.0.1'\n}\n")
        status, lines, _ = run([KERNELS, "--modules-dir", PIPELINE, "--modules-dir", modules])
        self.assertEqual(status, 1)
        self.assertEqual(codes(lines), ["P_DRIFT"], lines)

    def test_image_outside_the_manifest_at_one_version_is_fine(self):
        modules = self.module("a", 'process A {\n    container "ghcr.io/magic-analytics/magic-r-report:1.0.0"\n}\n')
        status, lines, _ = run([KERNELS, "--modules-dir", PIPELINE, "--modules-dir", modules])
        self.assertEqual(status, 0, lines)


class OverrideDrift(Temp):
    def test_drift_only_in_a_withname_override(self):
        status, lines, _ = run([KERNELS, "--modules-dir", PIPELINE,
                                "--config-flat", output("override_drift.config_flat.txt"),
                                "--inspect", output("override_drift.inspect.json")] + STAGES)
        self.assertEqual(status, 1)
        self.assertEqual(codes(lines), ["P_DRIFT", "P_STAGE", "P_VERSION"], lines)
        self.assertTrue(any(line.startswith("P_DRIFT: ghcr.io/magic-analytics/magic-py-gpu-base")
                            and "(withName:.*:STAGE_PY)" in line for line in lines), lines)

    def test_inspect_does_not_see_alias_overrides(self):
        # The same pipeline without the flat config: inspect shows no drift.
        status, lines, _ = run([KERNELS, "--modules-dir", PIPELINE,
                                "--inspect", output("override_drift.inspect.json")])
        self.assertEqual(status, 0, lines)


class UnusedTier(Temp):
    def test_tier_used_nowhere(self):
        def add_tier(document):
            document["tiers"].append({"image": "magic-extra-base", "version": "1.0.0", "language": "python",
                                      "gpu": False, "kernel_name": "magic-extra-base",
                                      "display_name": "MaGIC extra (magic-extra-base)"})
        kernels = self.kernels_copy(add_tier)
        status, lines, _ = run([kernels, "--modules-dir", PIPELINE,
                                "--config-flat", output("clean.config_flat.txt"),
                                "--inspect", output("clean.inspect.json")] + STAGES)
        self.assertEqual(status, 1)
        self.assertEqual(lines[:-1],
                         ["P_UNUSED: tiers/2 ghcr.io/magic-analytics/magic-extra-base:1.0.0 is not used by any source"])

    def test_assembly_used_nowhere(self):
        pipeline = self.pipeline_copy([("modules/local/assemble/main.nf",
                                        "ghcr.io/magic-analytics/magic-quarto-assemble:1.0.0",
                                        "quay.io/biocontainers/quarto:1.0.0")])
        status, lines, _ = run([KERNELS, "--modules-dir", pipeline])
        self.assertEqual(status, 1)
        self.assertEqual(codes(lines), ["P_UNUSED"], lines)
        self.assertIn("assembly ghcr.io/magic-analytics/magic-quarto-assemble:1.0.0", lines[0])


class StageTier(Temp):
    def test_stage_rendered_in_the_wrong_tier(self):
        status, lines, _ = run([KERNELS, "--modules-dir", PIPELINE,
                                "--config-flat", output("wrong_tier.config_flat.txt"),
                                "--inspect", output("wrong_tier.inspect.json")] + STAGES)
        self.assertEqual(status, 1)
        self.assertEqual(codes(lines), ["P_STAGE"], lines)
        self.assertIn("MOCK_PIPELINE:STAGE_PY renders 01_mock_py.qmd in ghcr.io/magic-analytics/magic-r-sc-base:1.0.0",
                      lines[0])

    def test_stage_mapped_to_the_other_notebook(self):
        status, lines, _ = run([KERNELS, "--config-flat", output("clean.config_flat.txt"),
                                "--stage-process", "02_mock_r.qmd=MOCK_PIPELINE:STAGE_PY"])
        self.assertEqual(status, 1)
        self.assertIn("P_STAGE", codes(lines))

    def test_unknown_notebook(self):
        status, lines, _ = run([KERNELS, "--config-flat", output("clean.config_flat.txt"),
                                "--inspect", output("clean.inspect.json"),
                                "--stage-process", "03_missing.qmd=MOCK_PIPELINE:STAGE_PY"])
        self.assertEqual(status, 1)
        self.assertEqual(codes(lines), ["P_NOTEBOOK"], lines)

    def test_alias_without_override_is_unresolved(self):
        # Without the flat config nothing names STAGE_PY: inspect and the scan know only STAGE.
        status, lines, _ = run([KERNELS, "--modules-dir", PIPELINE,
                                "--inspect", output("clean.inspect.json")] + STAGES)
        self.assertEqual(status, 1)
        self.assertEqual(codes(lines), ["P_UNRESOLVED", "P_UNRESOLVED"], lines)

    def test_plain_name_is_not_matched_by_a_qualified_pattern(self):
        # '.*:STAGE_PY' cannot match a process called from the entry workflow as STAGE_PY.
        status, lines, _ = run([KERNELS, "--modules-dir", PIPELINE, "--config-flat", output("clean.config_flat.txt"),
                                "--stage-process", "01_mock_py.qmd=STAGE_PY"])
        self.assertEqual(status, 1)
        self.assertEqual(codes(lines), ["P_UNRESOLVED"], lines)

    def test_withlabel_selector_makes_it_unresolved(self):
        flat = self.write("flat.txt", "process.'withLabel:process_low'.container = "
                                      "'ghcr.io/magic-analytics/magic-py-gpu-base:1.0.0'\n")
        status, lines, _ = run([KERNELS, "--modules-dir", PIPELINE, "--config-flat", flat,
                                "--stage-process", "01_mock_py.qmd=MOCK_PIPELINE:MOCK_PY"])
        self.assertEqual(status, 1)
        self.assertEqual(codes(lines), ["P_UNRESOLVED"], lines)
        self.assertIn("withLabel", lines[0])

    def test_resolved_through_the_definition(self):
        # MOCK_PY has no withName line: inspect and the directive scan give its container.
        for source in (["--inspect", output("clean.inspect.json")], ["--modules-dir", PIPELINE]):
            with self.subTest(source=source[0]):
                status, lines, _ = run([KERNELS, "--config-flat", output("clean.config_flat.txt")] + source +
                                       ["--stage-process", "01_mock_py.qmd=MOCK_PIPELINE:MOCK_PY",
                                        "--stage-process", "02_mock_r.qmd=MOCK_PIPELINE:MOCK_PY"])
                self.assertEqual(status, 1)
                self.assertEqual(codes(lines), ["P_STAGE"], lines)
                self.assertIn("MOCK_PIPELINE:MOCK_PY renders 02_mock_r.qmd", lines[0])

    def test_resolved_through_process_container(self):
        flat = self.write("flat.txt", "process.container = 'ghcr.io/magic-analytics/magic-r-sc-base:1.0.0'\n")
        status, lines, _ = run([KERNELS, "--config-flat", flat,
                                "--stage-process", "02_mock_r.qmd=WF:ANYTHING",
                                "--stage-process", "01_mock_py.qmd=WF:ANYTHING"])
        self.assertEqual(status, 1)
        self.assertEqual(codes(lines), ["P_STAGE", "P_UNUSED", "P_UNUSED"], lines)

    def test_every_matching_selector_must_be_the_tier(self):
        # Nextflow would apply the qualified selector, but a matching line in another image is
        # still reported, whatever its position.
        flat = self.write("flat.txt", "\n".join([
            "process.'withName:STAGE_PY'.container = 'ghcr.io/magic-analytics/magic-r-sc-base:1.0.0'",
            "process.'withName:MOCK_PIPELINE:STAGE_PY'.container = 'ghcr.io/magic-analytics/magic-py-gpu-base:1.0.0'",
            "process.'withName:STAGE_R'.container = 'ghcr.io/magic-analytics/magic-r-sc-base:1.0.0'",
        ]) + "\n")
        status, lines, _ = run([KERNELS, "--modules-dir", PIPELINE, "--config-flat", flat] + STAGES)
        self.assertEqual(status, 1)
        self.assertEqual(codes(lines), ["P_STAGE"], lines)
        self.assertIn("flat.txt:1", lines[0])

    def test_non_organisation_image_for_a_stage(self):
        flat = self.write("flat.txt", "process.'withName:.*:STAGE_PY'.container = 'quay.io/x/y:1'\n")
        status, lines, _ = run([KERNELS, "--modules-dir", PIPELINE, "--config-flat", flat,
                                "--stage-process", "01_mock_py.qmd=MOCK_PIPELINE:STAGE_PY"])
        self.assertEqual(status, 1)
        self.assertEqual(codes(lines), ["P_STAGE"], lines)
        self.assertIn("'quay.io/x/y:1'", lines[0])


class InactiveBranch(Temp):
    def inactive_drift_copy(self):
        return self.pipeline_copy([("modules/local/extra_gpu/main.nf",
                                    "magic-py-gpu-base:1.0.0", "magic-py-gpu-base:0.9.0")])

    def test_inactive_process_found_by_the_directive_scan(self):
        pipeline = self.inactive_drift_copy()
        status, lines, _ = run([KERNELS, "--modules-dir", pipeline,
                                "--config-flat", output("clean.config_flat.txt")] + STAGES)
        self.assertEqual(status, 1)
        self.assertEqual(codes(lines), ["P_DRIFT", "P_VERSION"], lines)
        self.assertTrue(all("extra_gpu/main.nf:4 (EXTRA_GPU)" in line for line in lines[:-1]), lines)

    def test_inactive_process_listed_by_inspect(self):
        status, lines, _ = run([KERNELS, "--inspect", output("inactive_drift.inspect.json")])
        self.assertEqual(status, 1)
        self.assertEqual(codes(lines), ["P_DRIFT", "P_VERSION"], lines)
        self.assertTrue(any("(EXTRA_GPU)" in line for line in lines), lines)


class DirectiveScan(Temp):
    def scan(self, body):
        modules = self.module("m", body)
        sightings, files, directives = cp.scan_directives(modules)
        return sorted((s.image, s.version, s.process) for s in sightings if s.image), directives

    def test_plain_forms(self):
        found, count = self.scan(
            "process A {\n    container \"ghcr.io/magic-analytics/magic-a:1.0.0\"\n}\n"
            "process B {\n    container 'ghcr.io/magic-analytics/magic-b:2.0.0'\n}\n"
            "process C {\n    container('docker://ghcr.io/magic-analytics/magic-c:3.0.0')\n}\n")
        self.assertEqual(found, [("magic-a", "1.0.0", "A"), ("magic-b", "2.0.0", "B"), ("magic-c", "3.0.0", "C")])
        self.assertEqual(count, 3)

    def test_conditional_form(self):
        found, _ = self.scan(
            "process A {\n"
            "    container \"${ workflow.containerEngine == 'singularity' && !task.ext.singularity_pull_docker_container ?\n"
            "        'oras://ghcr.io/magic-analytics/magic-a:1.0.0' :\n"
            "        'ghcr.io/magic-analytics/magic-a:1.0.1' }\"\n"
            "    input:\n    val x\n}\n")
        self.assertEqual(found, [("magic-a", "1.0.0", "A"), ("magic-a", "1.0.1", "A")])

    def test_other_registries_and_organisations_ignored(self):
        found, count = self.scan(
            "process A {\n    container 'ghcr.io/other-org/magic-a:9.9.9'\n}\n"
            "process B {\n    container 'docker.io/magic-analytics/magic-a:9.9.9'\n}\n"
            "process C {\n    container 'quay.io/biocontainers/fastqc:0.12.1--hdfd78af_0'\n}\n"
            "process D {\n    container 'notghcr.io/magic-analytics/magic-a:9.9.9'\n}\n")
        self.assertEqual(found, [])
        self.assertEqual(count, 4)

    def test_comments_and_strings_ignored(self):
        found, _ = self.scan(
            "process A {\n"
            "    // container 'ghcr.io/magic-analytics/magic-a:9.9.9'\n"
            "    /* container 'ghcr.io/magic-analytics/magic-a:9.9.8'\n"
            "    container 'ghcr.io/magic-analytics/magic-a:9.9.7' */\n"
            "    container 'ghcr.io/magic-analytics/magic-a:1.0.0' // container 'ghcr.io/magic-analytics/magic-a:9.9.6'\n"
            "    script:\n"
            "    \"\"\"\n"
            "    container 'ghcr.io/magic-analytics/magic-a:9.9.5'\n"
            "    \"\"\"\n"
            "}\n")
        self.assertEqual(found, [("magic-a", "1.0.0", "A")])

    def test_digest_and_untagged_references(self):
        digest = "sha256:" + "a" * 64
        found, _ = self.scan(
            "process A {\n    container 'ghcr.io/magic-analytics/magic-a@%s'\n}\n"
            "process B {\n    container 'ghcr.io/magic-analytics/magic-b'\n}\n"
            "process C {\n    container 'ghcr.io/magic-analytics/magic-c:1.0.0@%s'\n}\n" % (digest, digest))
        self.assertEqual(found, [("magic-a", "@" + digest, "A"), ("magic-b", "latest", "B"), ("magic-c", "1.0.0", "C")])

    def test_only_main_nf_is_scanned(self):
        self.write(os.path.join("modules", "x", "other.nf"),
                   "process X {\n    container 'ghcr.io/magic-analytics/magic-a:9.9.9'\n}\n")
        sightings, files, directives = cp.scan_directives(os.path.join(self.tmp, "modules"))
        self.assertEqual((sightings, files, directives), ([], 0, 0))


class Selectors(unittest.TestCase):
    def test_selector_matching(self):
        cases = [
            ("STAGE_PY", "PIPE:STAGE_PY", True),
            ("STAGE_PY", "STAGE_PY", True),
            (".*:STAGE_PY", "PIPE:STAGE_PY", True),
            (".*:STAGE_PY", "A:B:STAGE_PY", True),
            (".*:STAGE_PY", "STAGE_PY", False),
            ("PIPE:STAGE_PY", "PIPE:STAGE_PY", True),
            ("OTHER:STAGE_PY", "PIPE:STAGE_PY", False),
            ("STAGE", "PIPE:STAGE_PY", False),
            ("STAGE_.*", "PIPE:STAGE_PY", True),
            ("STAGE_PY|STAGE_R", "PIPE:STAGE_R", True),
            ("!STAGE_R", "PIPE:STAGE_PY", True),
            ("!STAGE_PY", "STAGE_PY", False),
        ]
        for pattern, process, expected in cases:
            with self.subTest(pattern=pattern, process=process):
                self.assertEqual(cp.selector_matches(pattern, process), expected)

    def test_flat_parsing(self):
        lines = cp.parse_config_flat(output("clean.config_flat.txt"))
        self.assertEqual([(line.selectors, line.refs) for line in lines], [
            ([("withName", ".*:STAGE_PY")], [("magic-py-gpu-base", "1.0.0")]),
            ([("withName", "STAGE_R")], [("magic-r-sc-base", "1.0.0")]),
        ])


class Inputs(Temp):
    def test_invalid_kernels_file(self):
        kernels = self.kernels_copy(lambda d: d["tiers"][0].update(gpu="yes"))
        status, lines, _ = run([kernels, "--modules-dir", PIPELINE])
        self.assertEqual(status, 1)
        self.assertEqual(codes(lines), ["P_KERNELS"], lines)
        self.assertIn("K_SCHEMA: /tiers/0/gpu", lines[0])

    def test_usage_and_unreadable_inputs(self):
        broken = self.write("broken.json", "{")
        no_list = self.write("no_list.json", "{}")
        cases = [
            [KERNELS],
            [KERNELS, "--stage-process", "01_mock_py.qmd", "--modules-dir", PIPELINE],
            [KERNELS, "--modules-dir", os.path.join(self.tmp, "absent")],
            [KERNELS, "--inspect", os.path.join(self.tmp, "absent.json")],
            [KERNELS, "--inspect", broken],
            [KERNELS, "--inspect", no_list],
            [KERNELS, "--config-flat", os.path.join(self.tmp, "absent.txt")],
            [broken, "--modules-dir", PIPELINE],
            [os.path.join(self.tmp, "absent.json"), "--modules-dir", PIPELINE],
            [],
        ]
        for argv in cases:
            with self.subTest(argv=argv):
                status, lines, err = run(argv)
                self.assertEqual(status, 2, (lines, err))
                self.assertEqual(lines, [])


if __name__ == "__main__":
    unittest.main()
