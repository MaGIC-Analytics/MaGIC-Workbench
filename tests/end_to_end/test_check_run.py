"""Unit tests of check_run.py: a run folder in the published layout of the verification
workflow, built in a temporary folder, passes every check; each mutation makes exactly its own
check fail. The self-containment mirror is compared with the jq program of the report's
rebuild script on the same pages when jq is installed.

Needs the MaGIC-Modules checkout beside this repository (its manifest validator and the report
theme's rebuild_report.sh); the tests are skipped, with that reason, without it.

    python3 -m unittest discover -s tests/end_to_end -p 'test_*.py' -v
"""

import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
import urllib.parse

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
CHECK = os.path.join(HERE, "check_run.py")
MODULES_DIR = os.path.join(os.path.dirname(REPO), "magic-modules")
REBUILD_SCRIPT = os.path.join(MODULES_DIR, "modules", "magic", "quarto", "assemble", "assets", "theme",
                              "rebuild_report.sh")
sys.dont_write_bytecode = True
sys.path.insert(0, HERE)

import check_run  # noqa: E402

HAVE_MODULES = os.path.isfile(os.path.join(MODULES_DIR, "tests", "schemas", "validate_manifest.py"))
STAGES = ("01_mock_py", "02_mock_r")

GPU_TABLE = [
    ("cuda_visible_devices", "2"), ("slurm_cpus_per_task", "8"), ("cupy_device_count", "1"),
    ("cupy_device_names", "NVIDIA Test GPU"), ("cupy_kernel", "compiled and ran"),
    ("torch_device_count", "1"), ("torch_device_names", "NVIDIA Test GPU"), ("torch_cuda_op", "ran"),
    ("omp_num_threads", "1"), ("openblas_num_threads", "1"), ("mkl_num_threads", "1"), ("torch_num_threads", "1"),
    ("gpu_visible", "true"),
]
CPU_TABLE = [
    ("cuda_visible_devices", "(unset)"), ("slurm_cpus_per_task", "(unset)"), ("cupy_device_count", "0"),
    ("cupy_device_names", "(none)"), ("cupy_kernel", "not run (no device)"), ("torch_device_count", "0"),
    ("torch_device_names", "(none)"), ("torch_cuda_op", "not run (no device)"), ("omp_num_threads", "1"),
    ("openblas_num_threads", "1"), ("mkl_num_threads", "1"), ("torch_num_threads", "1"), ("gpu_visible", "false"),
]
R_SESSION = [
    ("r_version", "4.5.3"), ("anndatar_version", "1.2.3"), ("rhdf5_version", "2.56.1"), ("n_obs", "500"),
    ("n_vars", "50"), ("cluster_key", "cluster"), ("obs_n_counts_equal_row_sums", "true"),
    ("python_initialised", "false"), ("python_on_path", "false"),
]
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
CSS = "body { font-family: MaGIC; } .logo { background: url(data:image/png;base64,AAAA); }"


def artifact(module, kind, fmt, path):
    return {"id": "%s.%s" % (module, kind), "type": "data" if fmt == "h5ad" else "table", "format": fmt,
            "path": path, "section": "single_cell", "kind": kind, "contrast_id": None,
            "title": kind, "caption": "Fixture."}


def page(title, body=""):
    """A report page with what a real one holds: a data: stylesheet, a <style> element, an
    embedded figure and script, and navigation links between the pages."""
    return ("<!DOCTYPE html>\n<html><head><title>%s</title>\n"
            "<link href=\"data:text/css;base64,%s\" rel=\"stylesheet\">\n"
            "<style>%s</style>\n<script src=\"data:application/javascript;base64,dmFyIGEgPSAxOw==\"></script>\n"
            "</head><body><nav><a href=\"./index.html\">Overview</a> <a href=\"./01_mock_py.html\">Python</a>"
            " <a href=\"./02_mock_r.html\">R</a> <a href=\"https://example.org/about\">about</a></nav>\n"
            "<img src=\"data:image/png;base64,iVBORw0KGgo=\" class=\"img-fluid figure-img\">\n%s\n</body></html>\n"
            % (title, base64.b64encode(CSS.encode()).decode(), CSS, body))


def write(path, content):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb" if isinstance(content, bytes) else "w") as handle:
        handle.write(content)


def write_table(path, rows, header=("item", "value")):
    write(path, "".join("\t".join(row) + "\n" for row in [header] + list(rows)))


def md5(path):
    with open(path, "rb") as handle:
        return hashlib.md5(handle.read()).hexdigest()


def build_run(root, gpu=True):
    """A run folder as the verification workflow publishes it (analysis PRJ042)."""
    secondary = os.path.join(root, "secondary")
    notebooks = os.path.join(secondary, "notebooks")
    os.makedirs(os.path.join(root, "pipeline_info"))
    shutil.copyfile(os.path.join(REPO, "verification", "assets", "magic_kernels.json"),
                    os.path.join(root, "pipeline_info", "magic_kernels.json"))
    write(os.path.join(root, "pipeline_info", "software_versions.yml"), '"MOCK_PY_GPU":\n    python: 3.13.18\n')

    py = os.path.join(secondary, "PRJ042.mock_py_gpu")
    write(os.path.join(py, "data", "PRJ042.h5ad"), b"\x89HDF\r\n\x1a\n" + b"\x00" * 8)
    write_table(os.path.join(py, "tables", "PRJ042.cluster_sizes.tsv"),
                [("c1", "167", "1234"), ("c2", "167", "1200"), ("c3", "166", "1190")],
                header=("cluster", "n_cells", "total_counts"))
    write_table(os.path.join(py, "tables", "PRJ042.gpu_diagnostics.tsv"), GPU_TABLE if gpu else CPU_TABLE)
    write(os.path.join(py, "manifest.json"), json.dumps({
        "schema_version": "1.1", "module": "mock_py_gpu", "analysis_id": "PRJ042", "status": "ok",
        "status_reason": None,
        "params": {"n_cells": 500, "n_genes": 50, "seed": 42, "expect_gpu": gpu},
        "artifacts": [artifact("mock_py_gpu", "checkpoint", "h5ad", "data/PRJ042.h5ad"),
                      artifact("mock_py_gpu", "cluster_sizes", "tsv", "tables/PRJ042.cluster_sizes.tsv"),
                      artifact("mock_py_gpu", "gpu_diagnostics", "tsv", "tables/PRJ042.gpu_diagnostics.tsv")],
        "metrics": {"n_cells": 500, "n_genes": 50, "gpu_devices": 1 if gpu else 0},
        "warnings": [] if gpu else ["gpu_not_visible:no CUDA device was visible to CuPy or PyTorch; the stage ran on the CPU"],
    }, indent=2) + "\n")

    r = os.path.join(secondary, "PRJ042.mock_r_anndata")
    write_table(os.path.join(r, "tables", "PRJ042.cluster_summary.tsv"),
                [("c1", "167", "1234", "7.3892")], header=("cluster", "n_cells", "total_counts", "mean_counts"))
    write_table(os.path.join(r, "tables", "PRJ042.r_session.tsv"), R_SESSION)
    write(os.path.join(r, "manifest.json"), json.dumps({
        "schema_version": "1.1", "module": "mock_r_anndata", "analysis_id": "PRJ042", "status": "ok",
        "status_reason": None, "params": {"source_module": "mock_py_gpu", "cluster_key": "cluster"},
        "artifacts": [artifact("mock_r_anndata", "cluster_summary", "tsv", "tables/PRJ042.cluster_summary.tsv"),
                      artifact("mock_r_anndata", "r_session", "tsv", "tables/PRJ042.r_session.tsv")],
        "metrics": {"n_cells": 500, "n_genes": 50}, "warnings": [],
    }, indent=2) + "\n")

    write(os.path.join(notebooks, "_quarto.yml"), "project:\n  type: website\n  output-dir: ../report\n")
    write(os.path.join(notebooks, "index.qmd"), "---\ntitle: Overview\n---\n")
    write(os.path.join(notebooks, "jupytext.toml"), 'notebook_metadata_filter = "-all,kernelspec"\n')
    write(os.path.join(notebooks, "_magic_theme", "rebuild_report.sh"), "#!/usr/bin/env bash\n")
    shutil.copyfile(os.path.join(REPO, "verification", "assets", "magic_verification.yml"),
                    os.path.join(notebooks, "magic_verification.yml"))
    params = {
        "01_mock_py": '"stage": "01_mock_py"\n"analysis_id": "PRJ042"\n"bundles":\n  "mock_py_gpu": "../PRJ042.mock_py_gpu"\n'
                      '"primary": []\n"min_counts": 20\n',
        "02_mock_r": '"stage": "02_mock_r"\n"analysis_id": "PRJ042"\n"bundles":\n  "mock_py_gpu": "../PRJ042.mock_py_gpu"\n'
                     '  "mock_r_anndata": "../PRJ042.mock_r_anndata"\n"primary": []\n"min_cells": 10\n',
    }
    for stage in STAGES:
        qmd = os.path.join(notebooks, stage + ".qmd")
        shutil.copyfile(os.path.join(REPO, "verification", "notebooks", stage + ".qmd"), qmd)
        write(os.path.join(notebooks, stage + ".params.yml"), params[stage])
        write(os.path.join(notebooks, "_freeze", stage, "execute-results", "html.json"),
              json.dumps({"hash": md5(qmd), "result": {"engine": "jupyter", "markdown": "", "supporting": [],
                                                       "filters": [], "includes": {}}}))
        write(os.path.join(notebooks, "_freeze", stage, "figure-html", "fig-1.png"), PNG)
        write(os.path.join(notebooks, "_freeze", stage, "magic_shared.md5"),
              "%s  magic_verification.yml\n" % md5(os.path.join(notebooks, "magic_verification.yml")))
    # what a later magic-render leaves in the project: hidden folders and _freeze/site_libs
    write(os.path.join(notebooks, "_freeze", "site_libs", "clipboard", "clipboard.min.js"), "/* */\n")
    write(os.path.join(notebooks, ".quarto", "idx", "index.qmd.json"), "{}")
    report = os.path.join(secondary, "report")
    for name in ("index",) + STAGES:
        write(os.path.join(report, name + ".html"), page(name))
    write(os.path.join(root, ".magic-lab", "20261216-101500-abcdef", "job.log"), "session log\n")


def snapshot(root):
    state = {}
    for folder, dirs, files in os.walk(root):
        for name in dirs + files:
            path = os.path.join(folder, name)
            info = os.lstat(path)
            state[path] = (info.st_mode, info.st_size, info.st_mtime_ns)
    return state


@unittest.skipUnless(HAVE_MODULES, "needs the MaGIC-Modules checkout beside this repository: %s" % MODULES_DIR)
class CheckRunTest(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="check_run.")
        self.run_dir = os.path.join(self.tmp, "run")

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def check(self, *extra):
        result = subprocess.run([sys.executable, "-B", CHECK, self.run_dir, "--json"] + list(extra),
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
        self.assertIn(result.returncode, (0, 1), result.stderr)
        report = json.loads(result.stdout)
        failed = [c["code"] for c in report["checks"] if not c["ok"]]
        self.assertEqual(result.returncode, 1 if failed else 0)
        return failed, {c["code"]: c["detail"] for c in report["checks"]}

    def path(self, *parts):
        return os.path.join(self.run_dir, *parts)

    def assert_only(self, code, expect_gpu=True):
        failed, details = self.check(*(["--expect-gpu"] if expect_gpu else []))
        self.assertEqual(failed, [code], details)
        return details[code]

    # ---- the unmutated runs ----------------------------------------------------------------

    def test_gpu_run_passes(self):
        build_run(self.run_dir, gpu=True)
        failed, details = self.check("--expect-gpu")
        self.assertEqual(failed, [], details)
        self.assertEqual(len(details), 19)

    def test_cpu_run_passes_without_expect_gpu(self):
        build_run(self.run_dir, gpu=False)
        failed, details = self.check()
        self.assertEqual(failed, [], details)
        self.assertIn("gpu_not_visible", details["gpu_warning_code"])

    def test_cpu_run_fails_with_expect_gpu(self):
        build_run(self.run_dir, gpu=False)
        failed, _ = self.check("--expect-gpu")
        self.assertEqual(failed, ["gpu_expected_by_run", "gpu_cupy_one_device", "gpu_torch_one_device",
                                  "gpu_cupy_kernel", "gpu_torch_cuda_op", "gpu_cuda_visible_devices_set"])

    def test_text_output_and_read_only(self):
        build_run(self.run_dir)
        before = snapshot(self.run_dir)
        result = subprocess.run([sys.executable, "-B", CHECK, self.run_dir, "--expect-gpu"],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        lines = result.stdout.splitlines()
        self.assertEqual(sum(1 for line in lines if re.match(r"PASS [a-z_]+: ", line)), 19)
        self.assertEqual(lines[-1], "all 19 checks passed")
        self.assertEqual(snapshot(self.run_dir), before)

    def test_usage_errors(self):
        result = subprocess.run([sys.executable, "-B", CHECK, os.path.join(self.tmp, "missing")],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
        self.assertEqual(result.returncode, 2)
        self.assertIn("not a folder", result.stderr)
        build_run(self.run_dir)
        result = subprocess.run([sys.executable, "-B", CHECK, self.run_dir, "--modules-dir", self.tmp],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
        self.assertEqual(result.returncode, 2)
        self.assertIn("validator not found", result.stderr)

    # ---- one mutation per check ------------------------------------------------------------

    def test_kernels_file(self):
        build_run(self.run_dir)
        path = self.path("pipeline_info", "magic_kernels.json")
        os.remove(path)
        self.assertEqual(self.check("--expect-gpu")[0][:2], ["kernels_file", "kernels_match_asset"])

    def test_kernels_file_invalid(self):
        build_run(self.run_dir)
        path = self.path("pipeline_info", "magic_kernels.json")
        with open(path) as handle:
            text = handle.read()
        write(path, text.replace('"schema_version": "1.0"', '"schema_version": "2.0"'))
        failed, details = self.check("--expect-gpu")
        self.assertEqual(failed, ["kernels_file", "kernels_match_asset"], details)
        self.assertIn("schema_version", details["kernels_file"])

    def test_kernels_match_asset(self):
        build_run(self.run_dir)
        with open(self.path("pipeline_info", "magic_kernels.json"), "a") as handle:
            handle.write("\n")
        self.assert_only("kernels_match_asset")

    def test_layout_secondary(self):
        build_run(self.run_dir)
        os.mkdir(self.path("secondary", "stray"))
        self.assertIn("stray", self.assert_only("layout_secondary"))

    def test_layout_notebooks(self):
        build_run(self.run_dir)
        os.remove(self.path("secondary", "notebooks", "jupytext.toml"))
        self.assertIn("jupytext.toml", self.assert_only("layout_notebooks"))

    def test_layout_notebooks_theme_script(self):
        build_run(self.run_dir)
        os.remove(self.path("secondary", "notebooks", "_magic_theme", "rebuild_report.sh"))
        self.assertIn("rebuild_report.sh", self.assert_only("layout_notebooks"))

    def test_layout_freeze(self):
        build_run(self.run_dir)
        os.remove(self.path("secondary", "notebooks", "_freeze", "02_mock_r", "figure-html", "fig-1.png"))
        self.assertIn("02_mock_r", self.assert_only("layout_freeze"))

    def test_layout_report(self):
        build_run(self.run_dir)
        os.mkdir(self.path("secondary", "report", "site_libs"))
        self.assertIn("site_libs", self.assert_only("layout_report"))

    def test_manifests_valid(self):
        build_run(self.run_dir)
        os.remove(self.path("secondary", "PRJ042.mock_py_gpu", "tables", "PRJ042.cluster_sizes.tsv"))
        self.assertIn("E_PATH", self.assert_only("manifests_valid"))

    def test_manifests_status_ok(self):
        build_run(self.run_dir)
        path = self.path("secondary", "PRJ042.mock_r_anndata", "manifest.json")
        with open(path) as handle:
            manifest = json.load(handle)
        manifest.update(status="skipped", status_reason="too_few_genes")
        write(path, json.dumps(manifest, indent=2))
        self.assertIn("mock_r_anndata: skipped", self.assert_only("manifests_status_ok"))

    def mutate_gpu(self, item, value):
        path = self.path("secondary", "PRJ042.mock_py_gpu", "tables", "PRJ042.gpu_diagnostics.tsv")
        write_table(path, [(k, value if k == item else v) for k, v in GPU_TABLE])

    def test_gpu_expected_by_run(self):
        build_run(self.run_dir)
        path = self.path("secondary", "PRJ042.mock_py_gpu", "manifest.json")
        with open(path) as handle:
            manifest = json.load(handle)
        manifest["params"]["expect_gpu"] = False
        write(path, json.dumps(manifest, indent=2))
        self.assert_only("gpu_expected_by_run")

    def test_gpu_cupy_one_device(self):
        build_run(self.run_dir)
        self.mutate_gpu("cupy_device_count", "4")
        self.assertIn("'4'", self.assert_only("gpu_cupy_one_device"))

    def test_gpu_torch_one_device(self):
        build_run(self.run_dir)
        self.mutate_gpu("torch_device_count", "4")
        self.assert_only("gpu_torch_one_device")

    def test_gpu_cupy_kernel(self):
        build_run(self.run_dir)
        self.mutate_gpu("cupy_kernel", "failed: CUDARuntimeError")
        self.assert_only("gpu_cupy_kernel")

    def test_gpu_torch_cuda_op(self):
        build_run(self.run_dir)
        self.mutate_gpu("torch_cuda_op", "failed: RuntimeError")
        self.assert_only("gpu_torch_cuda_op")

    def test_gpu_cuda_visible_devices_set(self):
        build_run(self.run_dir)
        self.mutate_gpu("cuda_visible_devices", "(unset)")
        self.assertIn("not set", self.assert_only("gpu_cuda_visible_devices_set"))

    def test_gpu_warning_code(self):
        build_run(self.run_dir, gpu=False)
        path = self.path("secondary", "PRJ042.mock_py_gpu", "manifest.json")
        with open(path) as handle:
            manifest = json.load(handle)
        manifest["warnings"] = []
        write(path, json.dumps(manifest, indent=2))
        self.assert_only("gpu_warning_code", expect_gpu=False)

    def test_r_stage_no_python(self):
        build_run(self.run_dir)
        write_table(self.path("secondary", "PRJ042.mock_r_anndata", "tables", "PRJ042.r_session.tsv"),
                    [(k, "true" if k == "python_initialised" else v) for k, v in R_SESSION])
        self.assertIn("python_initialised=true", self.assert_only("r_stage_no_python"))

    def test_freeze_hashes(self):
        build_run(self.run_dir)
        with open(self.path("secondary", "notebooks", "02_mock_r.qmd"), "a") as handle:
            handle.write("\n```{r}\n1 + 1\n```\n")
        self.assertIn("02_mock_r", self.assert_only("freeze_hashes"))

    def test_layout_notebooks_shared_file(self):
        build_run(self.run_dir)
        os.remove(self.path("secondary", "notebooks", "magic_verification.yml"))
        failed, details = self.check("--expect-gpu")
        self.assertEqual(failed, ["layout_notebooks", "shared_records"], details)
        self.assertIn("magic_verification.yml", details["layout_notebooks"])

    def test_shared_records(self):
        build_run(self.run_dir)
        write(self.path("secondary", "notebooks", "_freeze", "01_mock_py", "magic_shared.md5"),
              "%s  magic_verification.yml\n" % ("0" * 32))
        self.assertIn("_freeze/01_mock_py/magic_shared.md5", self.assert_only("shared_records"))

    def test_shared_records_missing(self):
        build_run(self.run_dir)
        os.remove(self.path("secondary", "notebooks", "_freeze", "02_mock_r", "magic_shared.md5"))
        self.assertIn("no _freeze/02_mock_r/magic_shared.md5", self.assert_only("shared_records"))

    def test_params_paths(self):
        build_run(self.run_dir)
        path = self.path("secondary", "notebooks", "02_mock_r.params.yml")
        with open(path) as handle:
            text = handle.read()
        write(path, text.replace('"../PRJ042.mock_r_anndata"', '"../PRJ042.missing"'))
        self.assertIn("PRJ042.missing", self.assert_only("params_paths"))

    def test_params_paths_outside_the_run(self):
        build_run(self.run_dir)
        path = self.path("secondary", "notebooks", "01_mock_py.params.yml")
        with open(path) as handle:
            text = handle.read()
        write(path, text.replace('"primary": []', '"primary":\n  - "../../../elsewhere.txt"'))
        write(os.path.join(self.tmp, "elsewhere.txt"), "x\n")
        self.assertIn("elsewhere.txt", self.assert_only("params_paths"))

    def test_report_self_contained(self):
        build_run(self.run_dir)
        write(self.path("secondary", "report", "01_mock_py.html"),
              page("01_mock_py", '<script src="https://cdn.jsdelivr.net/npm/requirejs@2.3.6/require.min.js"></script>'))
        detail = self.assert_only("report_self_contained")
        self.assertIn("page 01_mock_py.html is not self-contained: resource not embedded: https://cdn.jsdelivr.net", detail)


# --------------------------------------------------------------------------------------------
# The Python mirror against the rebuild script's own jq program
# --------------------------------------------------------------------------------------------

def guard_program():
    with open(REBUILD_SCRIPT) as handle:
        text = handle.read()
    match = re.search(r"read -r -d '' GUARD <<'JQ' \|\| true\n(.*?)\nJQ\n", text, re.S)
    return match.group(1) if match else None


def css_data_uri(css, encoding):
    if encoding == "base64":
        return "data:text/css;base64," + base64.b64encode(css.encode()).decode()
    return "data:text/css," + urllib.parse.quote(css)


PLOTLY = "<script>/** * plotly.js v2.35.2 * Copyright 2012-2024, Plotly, Inc. */ var u = 'https://cdn.plot.ly/x';</script>"
PLOTLY_4 = ('<script type="text/javascript">/**\n* plotly.js v4.1.1\n* Copyright 2012-2026, Plotly, Inc.\n*/ '
            'var u = "https://cdn.plot.ly/x"; var f = "file:///none"; import("https://cdn.plot.ly/y.js");</script>')
PAGES = {
    "clean": page("clean"),
    "remote_script": page("x", '<script src="https://cdn.jsdelivr.net/npm/jquery@3.5.1/dist/jquery.min.js"></script>'),
    "remote_image": page("x", '<img alt="a" src="https://example.org/a.png">'),
    "local_link": page("x", '<link rel="stylesheet" href="site_libs/bootstrap.min.css">'),
    "video_track": page("x", '<video src="movie.mp4"><track src="data:text/vtt,x"></video>'),
    "fragment": page("x", '<img src="#logo">'),
    "css_import_base64": page("x", '<link href="%s" rel="stylesheet">' % css_data_uri("@import url(x.css);", "base64")),
    "css_url_percent": page("x", '<link href="%s" rel="stylesheet">'
                            % css_data_uri("@font-face { src: url(fonts/a.woff2); }", "percent")),
    "css_url_quoted_http": page("x", "<style>.a { background: url('http://example.org/b.png'); }</style>"),
    "style_data_only": page("x", "<style>.a { background: url(data:image/svg+xml;utf8,<svg/>); }</style>"),
    "plotly_banner": page("x", PLOTLY),
    "plotly_4_with_attributes": page("x", PLOTLY_4),
    "module_import": page("x", '<script type="module">import "https://example.org/m.js";</script>'),
    "module_import_from": page("x", "<script type=\"module\">import { a } from '//example.org/m.js';</script>"),
    "dynamic_import": page("x", '<script>import ( "http://example.org/m.js" ).then(function (m) { return m; });</script>'),
    "data_script_import": page("x", '<script src="data:text/javascript;base64,%s"></script>'
                               % base64.b64encode(b'import("//example.org/m.mjs");').decode()),
    "local_import": page("x", '<script type="module">import "./local.js"; const t = "from https://example.org";</script>'),
    "plotly_without_banner": page("x", "<script>var u = 'https://cdn.plot.ly/x';</script>"),
    "file_url": page("x", "<a href=\"file:///home/x\">x</a>"),
    "theme_path": page("x", "<p>see _magic_theme/vendor/require.min.js</p>"),
    "search_json": page("x", "<script>fetch('search.json')</script>"),
    "google_fonts": page("x", "<p>fonts.googleapis.com</p>"),
    "single_quotes": page("x", "<script src='https://unpkg.com/x.js'></script>"),
    "uppercase_tag": page("x", '<SCRIPT SRC="https://example.org/x.js"></SCRIPT>'),
    "data_uri_with_cdn_text": page("x", '<img src="data:image/svg+xml;utf8,cdn.example">'),
}


@unittest.skipUnless(HAVE_MODULES and os.path.isfile(REBUILD_SCRIPT),
                     "needs the MaGIC-Modules checkout beside this repository: %s" % MODULES_DIR)
class MirrorTest(unittest.TestCase):

    def test_program_found(self):
        self.assertIsNotNone(guard_program(), "the GUARD program of %s was not found" % REBUILD_SCRIPT)

    def test_findings_of_the_mirror(self):
        self.assertEqual(check_run.page_problems(PAGES["clean"]), [])
        self.assertEqual(check_run.page_problems(PAGES["plotly_banner"]), [])
        self.assertEqual(check_run.page_problems(PAGES["plotly_4_with_attributes"]), [])
        self.assertEqual(check_run.page_problems(PAGES["local_import"]), [])
        self.assertEqual(check_run.page_problems(PAGES["module_import"]),
                         ["remote module imported in a <script> element: https://example.org/m.js"])
        self.assertEqual(check_run.page_problems(PAGES["data_script_import"]),
                         ["remote module imported in a data: script: //example.org/m.mjs"])
        self.assertIn("remote module imported in a <script> element: //example.org/m.js",
                      check_run.page_problems(PAGES["module_import_from"]))
        self.assertIn("remote module imported in a <script> element: http://example.org/m.js",
                      check_run.page_problems(PAGES["dynamic_import"]))
        self.assertEqual(check_run.page_problems(PAGES["fragment"]), [])
        self.assertIn("page contains cdn.", check_run.page_problems(PAGES["plotly_without_banner"]))
        self.assertIn("@import in a data: stylesheet", check_run.page_problems(PAGES["css_import_base64"]))
        self.assertIn("url(fonts/a.woff2) in a data: stylesheet", check_run.page_problems(PAGES["css_url_percent"]))

    @unittest.skipUnless(shutil.which("jq"), "jq is not installed")
    def test_same_findings_as_the_rebuild_script(self):
        program = guard_program()
        self.assertIsNotNone(program)
        for name, html in sorted(PAGES.items()):
            with self.subTest(page=name):
                result = subprocess.run(["jq", "-Rrs", program], input=html, stdout=subprocess.PIPE,
                                        stderr=subprocess.PIPE, universal_newlines=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                expected = sorted(set(line for line in result.stdout.splitlines() if line))
                self.assertEqual(check_run.page_problems(html), expected)


if __name__ == "__main__":
    unittest.main()
