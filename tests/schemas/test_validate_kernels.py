#!/usr/bin/env python3
"""Unit tests for schemas/validate_kernels.py (standard library unittest).

Run from the repository root:
    python3 -m unittest discover -s tests/schemas -p 'test_*.py' -v
"""

import contextlib
import copy
import io
import json
import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCHEMAS = os.path.join(os.path.dirname(os.path.dirname(HERE)), "schemas")
sys.path.insert(0, SCHEMAS)

import validate_kernels as vk  # noqa: E402

FIXTURES = os.path.join(HERE, "fixtures")


def base_document():
    """A valid manifest: two tiers, the assembly image, two notebooks."""
    return {
        "schema_version": "1.0",
        "pipeline": "magic-workbench-verification",
        "pipeline_version": "1.0.0",
        "model_cache_version": None,
        "tiers": [
            {"image": "magic-py-gpu-base", "version": "1.0.0", "language": "python", "gpu": True,
             "kernel_name": "magic-py-gpu-base", "display_name": "MaGIC Python GPU (magic-py-gpu-base)"},
            {"image": "magic-r-sc-base", "version": "1.0.0", "language": "R", "gpu": False,
             "kernel_name": "magic-r-sc-base", "display_name": "MaGIC R single-cell (magic-r-sc-base)"},
        ],
        "assembly": {"image": "magic-quarto-assemble", "version": "1.0.0"},
        "notebooks": {"01_mock_py.qmd": "magic-py-gpu-base", "02_mock_r.qmd": "magic-r-sc-base"},
    }


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.schema = vk.load_schema()

    def problems(self, document):
        return vk.validate_document(document, self.schema)

    def codes(self, document):
        return sorted({code for code, _, _ in self.problems(document)})

    def assertValid(self, document):
        self.assertEqual(self.problems(document), [])

    def assertOnly(self, document, code, where=None):
        problems = self.problems(document)
        self.assertTrue(problems, "expected %s, document is valid" % code)
        self.assertEqual({p[0] for p in problems}, {code}, problems)
        if where is not None:
            self.assertIn(where, [vk.pointer(p[1]) for p in problems], problems)

    def mutated(self, change):
        document = base_document()
        change(document)
        return document


class ValidDocuments(Base):
    def test_base_document(self):
        self.assertValid(base_document())

    def test_fixture_manifest(self):
        with open(os.path.join(FIXTURES, "magic_kernels.json")) as handle:
            self.assertValid(json.load(handle))

    def test_accepted_variants(self):
        variants = [
            lambda d: d.update(schema_version="1.12"),
            lambda d: d.update(pipeline="a"),
            lambda d: d.update(pipeline="a" * 64),
            lambda d: d.update(pipeline_version="2.10.3dev"),
            lambda d: d.update(pipeline_version="1.0.0-rc.1"),
            lambda d: d.update(model_cache_version="2026.1"),
            lambda d: d.update(notebooks={}),
            lambda d: (d["tiers"].pop(), d["notebooks"].pop("02_mock_r.qmd")),
            lambda d: d["tiers"][0].update(version="1.0.0-1"),
            lambda d: d["tiers"][0].update(display_name="A" * 80),
            lambda d: (d["tiers"][0].update(kernel_name="k"), d["notebooks"].update({"01_mock_py.qmd": "k"})),
            lambda d: d["tiers"][0].update(image="magic-" + "a" * 56),
            lambda d: d["notebooks"].update({("n" * 64) + ".qmd": "magic-r-sc-base"}),
            lambda d: d["notebooks"].update({"A-b_c.1.qmd": "magic-r-sc-base"}),
        ]
        for index, change in enumerate(variants):
            with self.subTest(index=index):
                self.assertValid(self.mutated(change))


class SchemaRules(Base):
    """One invalid document per schema constraint; each is a K_SCHEMA problem only."""

    def check(self, change, where):
        self.assertOnly(self.mutated(change), "K_SCHEMA", where)

    def test_root_is_object(self):
        self.assertOnly([], "K_SCHEMA", "")

    def test_required_root_properties(self):
        for key in base_document():
            with self.subTest(key=key):
                self.check(lambda d: d.pop(key), "/" + key)

    def test_root_is_closed(self):
        self.check(lambda d: d.update(extra=1), "/extra")

    def test_schema_version(self):
        for value in ("2.0", "1", "1.0.0", "1.01", 1.0, None):
            with self.subTest(value=value):
                self.check(lambda d: d.update(schema_version=value), "/schema_version")

    def test_pipeline(self):
        for value in ("Magic", "1magic", "magic_pipe", "a" * 65, "", "magic\n", 3):
            with self.subTest(value=value):
                self.check(lambda d: d.update(pipeline=value), "/pipeline")

    def test_pipeline_version(self):
        for value in ("v1.0.0", "1.0", "1.0.0+build.1", "01.0.0", "1.0.0-", "1.0.0 dev", "1.0.0-01", 1):
            with self.subTest(value=value):
                self.check(lambda d: d.update(pipeline_version=value), "/pipeline_version")

    def test_model_cache_version(self):
        for value in (1, "", [], True):
            with self.subTest(value=value):
                self.check(lambda d: d.update(model_cache_version=value), "/model_cache_version")

    def test_tiers_container(self):
        self.check(lambda d: d.update(tiers=[]), "/tiers")
        self.check(lambda d: d.update(tiers={}), "/tiers")
        self.check(lambda d: d["tiers"].append("magic-x"), "/tiers/2")

    def test_tier_required(self):
        for key in base_document()["tiers"][0]:
            with self.subTest(key=key):
                self.check(lambda d: d["tiers"][0].pop(key), "/tiers/0/" + key)

    def test_tier_closed(self):
        self.check(lambda d: d["tiers"][0].update(cpus=4), "/tiers/0/cpus")

    def test_tier_image(self):
        for value in ("py-gpu-base", "magic-", "Magic-x", "magic-X", "magic-a_b", "magic-" + "a" * 57,
                      "ghcr.io/magic-analytics/magic-x", 5):
            with self.subTest(value=value):
                self.check(lambda d: d["tiers"][0].update(image=value), "/tiers/0/image")

    def test_tier_version(self):
        for value in ("1.0", "v1.0.0", "latest", "1.0.0dev", "1.0.0+1", "1.0.0.0", 1):
            with self.subTest(value=value):
                self.check(lambda d: d["tiers"][0].update(version=value), "/tiers/0/version")

    def test_tier_language(self):
        for value in ("py", "r", "Python", None):
            with self.subTest(value=value):
                self.check(lambda d: d["tiers"][0].update(language=value), "/tiers/0/language")

    def test_tier_gpu(self):
        for value in ("true", 1, None):
            with self.subTest(value=value):
                self.check(lambda d: d["tiers"][0].update(gpu=value), "/tiers/0/gpu")

    def test_tier_kernel_name(self):
        def rename(value):
            def change(d):
                d["tiers"][0]["kernel_name"] = value
                d["notebooks"]["01_mock_py.qmd"] = "magic-r-sc-base"
            return change
        for value in ("Magic-py", "1magic", "magic_py", "magic.py", "a" * 65, ""):
            with self.subTest(value=value):
                self.check(rename(value), "/tiers/0/kernel_name")

    def test_tier_display_name(self):
        for value in ("A" * 81, "", "MaGIC: Python", "MaGIC Python!", "Tab\tname", "Ünïcode", 7):
            with self.subTest(value=value):
                self.check(lambda d: d["tiers"][0].update(display_name=value), "/tiers/0/display_name")

    def test_assembly(self):
        self.check(lambda d: d.update(assembly="magic-quarto-assemble"), "/assembly")
        self.check(lambda d: d["assembly"].pop("image"), "/assembly/image")
        self.check(lambda d: d["assembly"].pop("version"), "/assembly/version")
        self.check(lambda d: d["assembly"].update(gpu=False), "/assembly/gpu")
        self.check(lambda d: d["assembly"].update(image="quarto-assemble"), "/assembly/image")
        self.check(lambda d: d["assembly"].update(version="1.0"), "/assembly/version")

    def test_notebooks_container(self):
        self.check(lambda d: d.update(notebooks=["01_mock_py.qmd"]), "/notebooks")

    def test_notebook_names(self):
        for name in ("01_mock_py.ipynb", "01_mock_py.QMD", "sub/01.qmd", ".qmd", ("n" * 65) + ".qmd",
                     "a b.qmd", "01_mock_py.qmd.bak"):
            with self.subTest(name=name):
                self.check(lambda d: d["notebooks"].update({name: "magic-r-sc-base"}), "/notebooks/" + name.replace("/", "~1"))

    def test_notebook_values(self):
        for value in ("Magic-r", "magic_r", "", 1, None):
            with self.subTest(value=value):
                self.check(lambda d: d["notebooks"].update({"03.qmd": value}), "/notebooks/03.qmd")


class CrossFieldRules(Base):
    def test_unique_kernel_name(self):
        def change(d):
            d["tiers"][1]["kernel_name"] = "magic-py-gpu-base"
            d["notebooks"]["02_mock_r.qmd"] = "magic-py-gpu-base"
        self.assertOnly(self.mutated(change), "K_UNIQUE", "/tiers/1/kernel_name")

    def test_notebook_names_a_tier(self):
        document = self.mutated(lambda d: d["notebooks"].update({"03_other.qmd": "magic-other"}))
        self.assertOnly(document, "K_NOTEBOOK", "/notebooks/03_other.qmd")

    def test_notebook_may_not_name_the_assembly(self):
        document = self.mutated(lambda d: d["notebooks"].update({"03.qmd": "magic-quarto-assemble"}))
        self.assertOnly(document, "K_NOTEBOOK", "/notebooks/03.qmd")

    def test_assembly_is_not_a_tier(self):
        document = self.mutated(lambda d: d["assembly"].update(image="magic-r-sc-base"))
        self.assertOnly(document, "K_ASSEMBLY", "/assembly/image")

    def test_kernel_name_without_version(self):
        for name in ("magic-py-gpu-base-1-0-0", "magic-1-0-0-py", "magic-py-1-0", "magic-py-v2-1"):
            with self.subTest(name=name):
                def change(d):
                    d["tiers"][0]["kernel_name"] = name
                    d["notebooks"]["01_mock_py.qmd"] = name
                self.assertOnly(self.mutated(change), "K_VERSION", "/tiers/0/kernel_name")

    def test_display_name_without_version(self):
        cases = [
            ("MaGIC Python GPU (magic-py-gpu-base 1.0.0)", "carries the tier version 1.0.0"),
            ("MaGIC Python GPU 1.0.0", "carries the tier version 1.0.0"),
            ("MaGIC Python GPU (2.3.4)", "contains a version number 2.3.4"),
            ("MaGIC Python GPU 4.2.2-1", "contains a version number 4.2.2"),
            ("MaGIC Python 3.13.18", "contains a version number 3.13.18"),
        ]
        for display, message in cases:
            with self.subTest(display=display):
                problems = self.problems(self.mutated(lambda d: d["tiers"][0].update(display_name=display)))
                self.assertEqual([(p[0], vk.pointer(p[1])) for p in problems], [("K_VERSION", "/tiers/0/display_name")])
                self.assertIn(message, problems[0][2])

    def test_display_name_carries_its_own_prerelease_version(self):
        def change(d):
            d["tiers"][0]["version"] = "2.0.0-rc.1"
            d["tiers"][0]["display_name"] = "MaGIC Python GPU 2.0.0-rc.1"
        problems = self.problems(self.mutated(change))
        self.assertEqual([p[0] for p in problems], ["K_VERSION"])
        self.assertIn("carries the tier version 2.0.0-rc.1", problems[0][2])

    def test_display_name_with_product_numbers_is_fine(self):
        for display in ("MaGIC Python 3 GPU", "MaGIC R 4.5 single-cell", "MaGIC CUDA 12.9", "MaGIC 2 (x86_64)"):
            with self.subTest(display=display):
                self.assertValid(self.mutated(lambda d: d["tiers"][0].update(display_name=display)))

    def test_kernel_name_with_digits_is_fine(self):
        def change(d):
            d["tiers"][1]["kernel_name"] = "magic-r45-sc"
            d["notebooks"]["02_mock_r.qmd"] = "magic-r45-sc"
        self.assertValid(self.mutated(change))

    def test_rules_tolerate_schema_errors(self):
        document = {"tiers": [1, {"kernel_name": 3}], "notebooks": [], "assembly": None}
        self.assertEqual(self.codes(document), ["K_SCHEMA"])


class Files(Base):
    def write(self, folder, name, data):
        path = os.path.join(folder, name)
        with open(path, "wb") as handle:
            handle.write(data)
        return path

    def test_strict_json(self):
        with tempfile.TemporaryDirectory() as folder:
            cases = {
                "missing.json": None,
                "latin1.json": b'{"pipeline": "caf\xe9"}',
                "nan.json": b'{"model_cache_version": NaN}',
                "dupe.json": b'{"pipeline": "a", "pipeline": "b"}',
                "broken.json": b'{"pipeline": ',
            }
            for name, data in cases.items():
                with self.subTest(name=name):
                    path = os.path.join(folder, name) if data is None else self.write(folder, name, data)
                    problems = vk.validate_file(path, self.schema)
                    self.assertEqual([p[0] for p in problems], ["K_JSON"], problems)

    def test_cli(self):
        with tempfile.TemporaryDirectory() as folder:
            good = self.write(folder, "good.json", json.dumps(base_document()).encode())
            bad_doc = base_document()
            bad_doc["tiers"][0]["gpu"] = "yes"
            bad = self.write(folder, "bad.json", json.dumps(bad_doc).encode())
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(vk.main([good]), 0)
            self.assertEqual(out.getvalue(), "")
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(vk.main([good, bad]), 1)
            self.assertEqual(out.getvalue().splitlines(),
                             ["%s: K_SCHEMA: /tiers/0/gpu: expected type boolean, got \"yes\"" % bad])
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(vk.main([]), 2)
                self.assertEqual(vk.main(["--bogus", good]), 2)

    def test_unsupported_schema_keyword(self):
        with tempfile.TemporaryDirectory() as folder:
            schema = self.write(folder, "schema.json", b'{"type": "object", "patternProperties": {}}')
            good = self.write(folder, "good.json", json.dumps(base_document()).encode())
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                self.assertEqual(vk.main(["--schema", schema, good]), 2)
            self.assertIn("unsupported schema keyword", err.getvalue())


if __name__ == "__main__":
    unittest.main()
