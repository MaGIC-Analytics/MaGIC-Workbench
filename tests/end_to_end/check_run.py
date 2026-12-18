#!/usr/bin/env python3
"""check_run.py: judge a finished run of the verification workflow from its output folder.

Usage:
  check_run.py <run folder> [--expect-gpu] [--json] [--modules-dir DIR]

  <run folder>      the workflow's --outdir
  --expect-gpu      the run was made with --expect_gpu true on a GPU: the Python GPU task must
                    have seen exactly one device in CuPy and in PyTorch, compiled and run a CuPy
                    kernel, run a PyTorch CUDA operation, and had CUDA_VISIBLE_DEVICES set.
                    Without it, a task that saw no device must carry the warning gpu_not_visible.
  --json            print one JSON document instead of the PASS/FAIL lines
  --modules-dir DIR the MaGIC-Modules checkout (default: magic-modules beside this repository);
                    its tests/schemas/validate_manifest.py validates the bundles

Standard library only (Python 3.8 or later); needs no container and no network. The run folder
is only read. One line per check, "PASS <code>: <detail>" or "FAIL <code>: <detail>", then a
summary. Codes:

  kernels_file           pipeline_info/magic_kernels.json is valid (schemas/validate_kernels.py)
  kernels_match_asset    it is byte-identical to verification/assets/magic_kernels.json
  layout_secondary       secondary/ holds notebooks/, report/ and the two bundles
                         <id>.mock_py_gpu and <id>.mock_r_anndata, nothing else
  layout_notebooks       secondary/notebooks/ holds _quarto.yml, index.qmd, jupytext.toml,
                         _magic_theme/ (with rebuild_report.sh), _freeze/, the shared file
                         magic_verification.yml, and <stage>.qmd and <stage>.params.yml for
                         every notebook of magic_kernels.json, nothing else
  layout_freeze          _freeze/<stage>/execute-results/html.json and a non-empty
                         _freeze/<stage>/figure-html/ for every stage
  layout_report          secondary/report/ holds index.html and <stage>.html for every stage,
                         regular files only
  manifests_valid        both bundles pass validate_manifest.py (modules mock_py_gpu and
                         mock_r_anndata, section single_cell)
  manifests_status_ok    both bundles have status "ok"
  gpu_expected_by_run    (--expect-gpu) the Python task ran with expect_gpu true
  gpu_cupy_one_device    (--expect-gpu) CuPy saw exactly one device
  gpu_torch_one_device   (--expect-gpu) PyTorch saw exactly one device
  gpu_cupy_kernel        (--expect-gpu) a CuPy kernel compiled and ran
  gpu_torch_cuda_op      (--expect-gpu) a PyTorch CUDA operation ran
  gpu_cuda_visible_devices_set
                         (--expect-gpu) CUDA_VISIBLE_DEVICES was set in the task
  gpu_warning_code       (without --expect-gpu) no device seen: the warning gpu_not_visible is
                         in the Python bundle's manifest
  r_stage_no_python      the R task's session record: no Python initialised, none on PATH
  freeze_hashes          every stage's freeze hash equals the md5 of its published .qmd
  shared_records         every stage's record of shared files (_freeze/<stage>/magic_shared.md5)
                         names exactly the published shared file, with its md5
  params_paths           every bundle and primary path of every params file resolves from
                         secondary/notebooks/ to something inside the run folder; a bundle path
                         names a bundle with a manifest.json whose module is the params key
  report_self_contained  every report page passes the self-containment rules of the report's
                         rebuild script (see below)

On a cluster that does not confine GPUs to a job, a task sees every GPU of its node in
nvidia-smi; it is restricted only by CUDA_VISIBLE_DEVICES. The device counts of CuPy and
PyTorch are therefore what the GPU checks judge.

The self-containment rules mirror the GUARD program of _magic_theme/rebuild_report.sh (the
report theme of MaGIC-Modules' quarto/assemble module, published with the run), rules a to d:
resource tags, CSS in data: stylesheets and <style> elements, forbidden text outside data: URIs
and embedded plotly.js libraries (any version), and ES module imports from a remote host in
scripts (inline, or data: URIs decoded). That script needs jq, which a login node may not
have; the unit test of this file runs the script's own jq program on the same pages and
requires the same findings.

Exit status: 0 every check passed; 1 at least one check failed; 2 usage error (no such run
folder, the MaGIC-Modules checkout or a validator not found).
"""

import argparse
import base64
import hashlib
import json
import os
import re
import sys

sys.dont_write_bytecode = True

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
ASSET = os.path.join(REPO, "verification", "assets", "magic_kernels.json")
DEFAULT_MODULES_DIR = os.path.join(os.path.dirname(REPO), "magic-modules")

MODULES = ("mock_py_gpu", "mock_r_anndata")
SECTIONS = ("single_cell",)
NOTEBOOK_FILES = ("_quarto.yml", "index.qmd", "jupytext.toml")
SHARED_FILES = ("magic_verification.yml",)
SHARED_RECORD = "magic_shared.md5"
THEME_SCRIPT = os.path.join("_magic_theme", "rebuild_report.sh")


class UsageError(Exception):
    pass


class Problem(Exception):
    """A check found something wrong; the message is the detail of its FAIL line."""


# --------------------------------------------------------------------------------------------
# Validators of the two repositories, imported, never copied
# --------------------------------------------------------------------------------------------

def import_validators(modules_dir):
    schemas = os.path.join(REPO, "schemas")
    manifest_dir = os.path.join(modules_dir, "tests", "schemas")
    for path in (os.path.join(schemas, "validate_kernels.py"), os.path.join(manifest_dir, "validate_manifest.py")):
        if not os.path.isfile(path):
            raise UsageError("validator not found: %s (is the MaGIC-Modules checkout beside this repository, "
                             "or given with --modules-dir?)" % path)
    for path in (schemas, manifest_dir):
        if path not in sys.path:
            sys.path.insert(0, path)
    import validate_kernels  # noqa: E402  (schemas/validate_kernels.py)
    import validate_manifest  # noqa: E402  (MaGIC-Modules tests/schemas/validate_manifest.py)
    return validate_kernels, validate_manifest


# --------------------------------------------------------------------------------------------
# Small readers
# --------------------------------------------------------------------------------------------

def md5_file(path):
    digest = hashlib.md5()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def read_json(path):
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def visible(folder):
    return sorted(name for name in os.listdir(folder) if not name.startswith("."))


def item_table(path):
    """A two-column item/value table (tab-separated, header 'item<TAB>value') as a dict."""
    with open(path, encoding="utf-8") as handle:
        lines = handle.read().splitlines()
    if not lines or lines[0].split("\t") != ["item", "value"]:
        raise Problem("%s is not an item/value table" % path)
    table = {}
    for line in lines[1:]:
        parts = line.split("\t")
        if len(parts) != 2:
            raise Problem("%s: not two columns: %r" % (path, line))
        table[parts[0]] = parts[1]
    return table


def artifact_path(bundle, kind):
    """The file of the bundle's artifact of this kind, found through its manifest."""
    manifest = read_json(os.path.join(bundle, "manifest.json"))
    paths = [a.get("path") for a in manifest.get("artifacts", []) if isinstance(a, dict) and a.get("kind") == kind]
    if len(paths) != 1 or not isinstance(paths[0], str):
        raise Problem("%s lists %d artifact(s) of kind %s" % (os.path.join(bundle, "manifest.json"), len(paths), kind))
    return os.path.join(bundle, paths[0])


_TOP = re.compile(r'"([^"]+)":(?: (.*))?\Z')
_NESTED = re.compile(r'  "([^"]+)": "([^"]*)"\Z')
_ITEM = re.compile(r'  - "([^"]*)"\Z')


def read_params(path):
    """The params file of a stage as QUARTO_STAGE writes it: a flat mapping with double-quoted
    keys and strings, the mapping "bundles" and the list "primary" as indented blocks."""
    values, block = {}, None
    with open(path, encoding="utf-8") as handle:
        for number, line in enumerate(handle.read().splitlines(), 1):
            if not line.strip():
                continue
            top, nested, item = _TOP.match(line), _NESTED.match(line), _ITEM.match(line)
            if top:
                key, value = top.group(1), top.group(2)
                if value is None:
                    values[key] = block = {} if key == "bundles" else []
                elif value == "[]":
                    values[key], block = [], None
                elif value == "{}":
                    values[key], block = {}, None
                else:
                    values[key], block = value, None
            elif nested and isinstance(block, dict):
                block[nested.group(1)] = nested.group(2)
            elif item and isinstance(block, list):
                block.append(item.group(1))
            else:
                raise Problem("%s line %d: not in the params form: %r" % (path, number, line))
    return values


# --------------------------------------------------------------------------------------------
# Self-containment: the rules of rebuild_report.sh (its jq GUARD program), in Python
# --------------------------------------------------------------------------------------------

_STRIP_DATA = re.compile(r"data:[^\"'\s)]*")
_RESOURCE = re.compile(r"<(?:script|link|img|iframe|source|embed|object|video|audio|track)\b[^>]*?\s(?:src|href)\s*=\s*[\"']([^\"']*)[\"']")
_CSS_DATA = re.compile(r"data:text/css(;base64)?,([^\"'\s)]*)")
_STYLE = re.compile(r"<style[^>]*>([\s\S]*?)</style>")
_CSS_URL = re.compile(r"url\(\s*[\"']?\s*([^\"')\s]*)")
_PLOTLY = re.compile(r"<script[^>]*>\s*/\*\*\s*\*\s*plotly\.js v[0-9]+\.[0-9]+\.[0-9]+\s[\s\S]*?</script>")
_SCRIPT = re.compile(r"<script[^>]*>([\s\S]*?)</script>")
_JS_DATA = re.compile(r"data:(?:application|text)/(?:x-)?javascript(;base64)?,([^\"'\s)]*)")
_MODULE_IMPORT = re.compile(r"(?:\bimport\s*\(?\s*|\bfrom\s*)[\"'`]((?:https?:)?//[^\"'`\s]*)")
_PERCENT = re.compile(r"%([0-9A-Fa-f]{2})")
FORBIDDEN = ("file:/", "url(http", "url(\"http", "url('http", "fonts.googleapis", "cdn.", "site_libs", "search.json",
             "_magic_theme/")


def _strip_data(text):
    return _STRIP_DATA.sub("data:", text)


def _urldecode(text):
    # byte by byte, as the script does: each %XX becomes the character of that code
    return _PERCENT.sub(lambda m: chr(int(m.group(1), 16)), text)


def _base64decode(text):
    data = base64.b64decode(text + "=" * (-len(text) % 4))
    return data.decode("utf-8", "replace")


def _css_problems(css, where):
    found = []
    if "@import" in css:
        found.append("@import in %s" % where)
    for match in _CSS_URL.finditer(css):
        value = match.group(1)
        if not (value.startswith("data:") or value.startswith("#")):
            found.append("url(%s) in %s" % (value[:80], where))
    return found


def page_problems(html):
    """The problems of one page, sorted and without repeats, worded as the script words them."""
    found = []
    for match in _RESOURCE.finditer(html):
        value = match.group(1)
        if not (value.startswith("data:") or value.startswith("#")):
            found.append("resource not embedded: %s" % value[:120])
    for match in _CSS_DATA.finditer(html):
        try:
            css = _base64decode(match.group(2)) if match.group(1) else _urldecode(match.group(2))
        except (ValueError, TypeError):
            found.append("a data: stylesheet that cannot be decoded")
            continue
        found.extend(_css_problems(css, "a data: stylesheet"))
    for match in _STYLE.finditer(_strip_data(html)):
        found.extend(_css_problems(match.group(1), "a <style> element"))
    text = _strip_data(_PLOTLY.sub("<script></script>", html))
    found.extend("page contains %s" % pattern for pattern in FORBIDDEN if pattern in text)
    for match in _SCRIPT.finditer(text):
        found.extend(_module_imports(match.group(1), "a <script> element"))
    for match in _JS_DATA.finditer(html):
        try:
            js = _base64decode(match.group(2)) if match.group(1) else _urldecode(match.group(2))
        except (ValueError, TypeError):
            found.append("a data: script that cannot be decoded")
            continue
        found.extend(_module_imports(_PLOTLY.sub("<script></script>", js), "a data: script"))
    return sorted(set(found))


def _module_imports(js, where):
    return ["remote module imported in %s: %s" % (where, m.group(1)[:120]) for m in _MODULE_IMPORT.finditer(js)]


# --------------------------------------------------------------------------------------------
# The checks
# --------------------------------------------------------------------------------------------

class Run:
    def __init__(self, root, validate_kernels, validate_manifest):
        self.root = root
        self.vk = validate_kernels
        self.vm = validate_manifest
        self.pipeline_info = os.path.join(root, "pipeline_info")
        self.kernels_path = os.path.join(self.pipeline_info, "magic_kernels.json")
        self.secondary = os.path.join(root, "secondary")
        self.notebooks = os.path.join(self.secondary, "notebooks")
        self.report = os.path.join(self.secondary, "report")
        self._kernels = None

    # ---- shared lookups --------------------------------------------------------------------

    def kernels(self):
        if self._kernels is None:
            if not os.path.isfile(self.kernels_path):
                raise Problem("no %s" % self.kernels_path)
            self._kernels = read_json(self.kernels_path)
        return self._kernels

    def stages(self):
        notebooks = self.kernels().get("notebooks")
        if not isinstance(notebooks, dict) or not notebooks:
            raise Problem("magic_kernels.json lists no notebooks")
        return sorted(name[:-len(".qmd")] for name in notebooks)

    def bundles(self):
        """{module key: bundle folder} of the two bundles."""
        if not os.path.isdir(self.secondary):
            raise Problem("no %s" % self.secondary)
        found = {}
        for name in visible(self.secondary):
            key = name.rsplit(".", 1)[-1]
            if "." in name and key in MODULES and os.path.isdir(os.path.join(self.secondary, name)):
                if key in found:
                    raise Problem("two bundles of module %s: %s, %s" % (key, os.path.basename(found[key]), name))
                found[key] = os.path.join(self.secondary, name)
        missing = [m for m in MODULES if m not in found]
        if missing:
            raise Problem("no bundle of module %s in %s" % (", ".join(missing), self.secondary))
        return found

    # ---- pipeline_info ---------------------------------------------------------------------

    def check_kernels_file(self):
        if not os.path.isfile(self.kernels_path):
            raise Problem("no %s" % self.kernels_path)
        problems = self.vk.validate_file(self.kernels_path, self.vk.load_schema())
        if problems:
            raise Problem("; ".join(self.vk.format_problem("magic_kernels.json", p) for p in problems))
        return "valid"

    def check_kernels_match_asset(self):
        with open(self.kernels_path, "rb") as handle:
            run_bytes = handle.read()
        with open(ASSET, "rb") as handle:
            asset_bytes = handle.read()
        if run_bytes != asset_bytes:
            raise Problem("differs from %s" % ASSET)
        return "byte-identical to verification/assets/magic_kernels.json"

    # ---- layout ----------------------------------------------------------------------------

    def check_layout_secondary(self):
        bundles = self.bundles()
        prefixes = {os.path.basename(path).rsplit(".", 1)[0] for path in bundles.values()}
        if len(prefixes) != 1:
            raise Problem("the bundles have different analysis prefixes: %s" % ", ".join(sorted(prefixes)))
        expected = sorted([os.path.basename(p) for p in bundles.values()] + ["notebooks", "report"])
        actual = visible(self.secondary)
        if actual != expected:
            raise Problem("secondary/ holds %s, expected %s" % (actual, expected))
        return "%s" % ", ".join(actual)

    def check_layout_notebooks(self):
        if not os.path.isdir(self.notebooks):
            raise Problem("no %s" % self.notebooks)
        stages = self.stages()
        expected = sorted(list(NOTEBOOK_FILES) + list(SHARED_FILES) + ["_freeze", "_magic_theme"]
                          + ["%s.qmd" % s for s in stages] + ["%s.params.yml" % s for s in stages])
        actual = visible(self.notebooks)
        problems = []
        if actual != expected:
            problems.append("holds %s, expected %s" % (actual, expected))
        for name in expected:
            path = os.path.join(self.notebooks, name)
            is_dir = name in ("_freeze", "_magic_theme")
            if os.path.exists(path) and (os.path.isdir(path) != is_dir):
                problems.append("%s is not a %s" % (name, "folder" if is_dir else "file"))
        if not os.path.isfile(os.path.join(self.notebooks, THEME_SCRIPT)):
            problems.append("no %s" % THEME_SCRIPT)
        if problems:
            raise Problem("; ".join(problems))
        return "%d stage notebook(s) with params files, the project files and the theme" % len(stages)

    def check_layout_freeze(self):
        freeze = os.path.join(self.notebooks, "_freeze")
        problems = []
        for stage in self.stages():
            if not os.path.isfile(os.path.join(freeze, stage, "execute-results", "html.json")):
                problems.append("no _freeze/%s/execute-results/html.json" % stage)
            figures = os.path.join(freeze, stage, "figure-html")
            if not os.path.isdir(figures) or not visible(figures):
                problems.append("no figure in _freeze/%s/figure-html/" % stage)
        if problems:
            raise Problem("; ".join(problems))
        return "a freeze entry with figures for %s" % ", ".join(self.stages())

    def check_layout_report(self):
        if not os.path.isdir(self.report):
            raise Problem("no %s" % self.report)
        expected = sorted(["index.html"] + ["%s.html" % s for s in self.stages()])
        actual = sorted(os.listdir(self.report))
        problems = []
        if actual != expected:
            problems.append("holds %s, expected %s" % (actual, expected))
        not_files = [n for n in actual if not os.path.isfile(os.path.join(self.report, n))
                     or os.path.islink(os.path.join(self.report, n))]
        if not_files:
            problems.append("not regular files: %s" % ", ".join(not_files))
        if problems:
            raise Problem("; ".join(problems))
        return ", ".join(actual)

    # ---- bundles ---------------------------------------------------------------------------

    def check_manifests_valid(self):
        schema = self.vm.Schema(self.vm.DEFAULT_SCHEMA)
        lines = []
        for key, bundle in sorted(self.bundles().items()):
            problems = self.vm.validate_bundle(bundle, schema, modules=MODULES, sections=SECTIONS)
            lines.extend(self.vm.format_problem(os.path.relpath(bundle, self.root), p) for p in problems)
        if lines:
            raise Problem("; ".join(lines))
        return "both bundles valid"

    def check_manifests_status_ok(self):
        states = {key: read_json(os.path.join(bundle, "manifest.json")).get("status")
                  for key, bundle in sorted(self.bundles().items())}
        bad = {key: state for key, state in states.items() if state != "ok"}
        if bad:
            raise Problem("status %s" % ", ".join("%s: %s" % kv for kv in sorted(bad.items())))
        return "status ok in %s" % ", ".join(sorted(states))

    # ---- the Python GPU task ---------------------------------------------------------------

    def gpu_record(self):
        bundle = self.bundles()["mock_py_gpu"]
        return item_table(artifact_path(bundle, "gpu_diagnostics")), read_json(os.path.join(bundle, "manifest.json"))

    def _gpu_value(self, item, expected):
        table, _ = self.gpu_record()
        value = table.get(item)
        if value != expected:
            raise Problem("%s is %r, expected %r (the task saw: CuPy %s, PyTorch %s, CUDA_VISIBLE_DEVICES %s)"
                          % (item, value, expected, table.get("cupy_device_count"), table.get("torch_device_count"),
                             table.get("cuda_visible_devices")))
        return "%s %s" % (item, value)

    def check_gpu_expected_by_run(self):
        _, manifest = self.gpu_record()
        value = manifest.get("params", {}).get("expect_gpu")
        if value is not True:
            raise Problem("the Python task ran with expect_gpu %r; start the run with --expect_gpu true" % value)
        return "expect_gpu true"

    def check_gpu_cupy_one_device(self):
        table, _ = self.gpu_record()
        return self._gpu_value("cupy_device_count", "1") + " (%s)" % table.get("cupy_device_names")

    def check_gpu_torch_one_device(self):
        table, _ = self.gpu_record()
        return self._gpu_value("torch_device_count", "1") + " (%s)" % table.get("torch_device_names")

    def check_gpu_cupy_kernel(self):
        return self._gpu_value("cupy_kernel", "compiled and ran")

    def check_gpu_torch_cuda_op(self):
        return self._gpu_value("torch_cuda_op", "ran")

    def check_gpu_cuda_visible_devices_set(self):
        table, _ = self.gpu_record()
        value = table.get("cuda_visible_devices")
        if value in (None, "", "(unset)"):
            raise Problem("CUDA_VISIBLE_DEVICES was %s in the task: nothing restricted it to its own GPU"
                          % ("empty" if value == "" else "not set"))
        return "CUDA_VISIBLE_DEVICES=%s" % value

    def check_gpu_warning_code(self):
        table, manifest = self.gpu_record()
        codes = [str(w).split(":", 1)[0] for w in manifest.get("warnings", [])]
        seen = max(int(table.get("cupy_device_count", "0") or 0), int(table.get("torch_device_count", "0") or 0))
        if seen == 0:
            if "gpu_not_visible" not in codes:
                raise Problem("no device was seen, but the warnings are %s, without gpu_not_visible" % codes)
            return "no device seen; warning gpu_not_visible present"
        return "%d device(s) seen; warnings %s" % (seen, codes or "none")

    # ---- the R task ------------------------------------------------------------------------

    def check_r_stage_no_python(self):
        table = item_table(artifact_path(self.bundles()["mock_r_anndata"], "r_session"))
        got = {key: table.get(key) for key in ("python_initialised", "python_on_path")}
        if got != {"python_initialised": "false", "python_on_path": "false"}:
            raise Problem("the R task recorded %s" % ", ".join("%s=%s" % kv for kv in sorted(got.items())))
        return "python_initialised=false, python_on_path=false"

    # ---- notebooks and report --------------------------------------------------------------

    def check_freeze_hashes(self):
        problems, details = [], []
        for stage in self.stages():
            qmd = os.path.join(self.notebooks, stage + ".qmd")
            frozen = read_json(os.path.join(self.notebooks, "_freeze", stage, "execute-results", "html.json")).get("hash")
            actual = md5_file(qmd)
            if frozen != actual:
                problems.append("%s: md5 %s, freeze hash %s" % (stage, actual, frozen))
            details.append(stage)
        if problems:
            raise Problem("; ".join(problems))
        return "freeze hash = md5 of the .qmd for %s" % ", ".join(details)

    def check_shared_records(self):
        expected = "".join("%s  %s\n" % (md5_file(os.path.join(self.notebooks, name)), name)
                           for name in sorted(SHARED_FILES) if os.path.isfile(os.path.join(self.notebooks, name)))
        problems = []
        for stage in self.stages():
            path = os.path.join(self.notebooks, "_freeze", stage, SHARED_RECORD)
            if not os.path.isfile(path):
                problems.append("no _freeze/%s/%s" % (stage, SHARED_RECORD))
                continue
            with open(path, encoding="utf-8", errors="replace") as handle:
                record = handle.read()
            if record != expected:
                problems.append("_freeze/%s/%s is %r, expected %r" % (stage, SHARED_RECORD, record[:200], expected))
        if problems:
            raise Problem("; ".join(problems))
        return "each stage recorded %s with its md5" % ", ".join(SHARED_FILES)

    def check_params_paths(self):
        root = os.path.realpath(self.root)
        problems, count = [], 0
        for stage in self.stages():
            path = os.path.join(self.notebooks, stage + ".params.yml")
            params = read_params(path)
            bundles, primary = params.get("bundles"), params.get("primary")
            if not isinstance(bundles, dict) or not isinstance(primary, list):
                problems.append("%s: no bundles mapping or primary list" % os.path.basename(path))
                continue
            for key, relative in sorted(bundles.items()):
                count += 1
                target = os.path.realpath(os.path.join(self.notebooks, relative))
                manifest = os.path.join(target, "manifest.json")
                if os.path.isabs(relative) or os.path.commonpath([root, target]) != root:
                    problems.append("%s: %s=%s leaves the run folder" % (stage, key, relative))
                elif not os.path.isfile(manifest):
                    problems.append("%s: %s=%s is not a bundle (no manifest.json)" % (stage, key, relative))
                elif read_json(manifest).get("module") != key:
                    problems.append("%s: %s=%s holds module %r" % (stage, key, relative, read_json(manifest).get("module")))
            for relative in primary:
                count += 1
                target = os.path.realpath(os.path.join(self.notebooks, relative))
                if os.path.isabs(relative) or os.path.commonpath([root, target]) != root or not os.path.exists(target):
                    problems.append("%s: primary %s does not resolve inside the run folder" % (stage, relative))
        if problems:
            raise Problem("; ".join(problems))
        return "%d path(s) resolve from secondary/notebooks/" % count

    def check_report_self_contained(self):
        problems, pages = [], 0
        for name in sorted(os.listdir(self.report)):
            if not name.endswith(".html"):
                continue
            pages += 1
            with open(os.path.join(self.report, name), encoding="utf-8", errors="replace") as handle:
                problems.extend("page %s is not self-contained: %s" % (name, p) for p in page_problems(handle.read()))
        if not pages:
            raise Problem("no page in %s" % self.report)
        if problems:
            raise Problem("; ".join(problems))
        return "%d page(s), each self-contained" % pages


def checks_for(expect_gpu):
    names = ["kernels_file", "kernels_match_asset", "layout_secondary", "layout_notebooks", "layout_freeze",
             "layout_report", "manifests_valid", "manifests_status_ok"]
    if expect_gpu:
        names += ["gpu_expected_by_run", "gpu_cupy_one_device", "gpu_torch_one_device", "gpu_cupy_kernel",
                  "gpu_torch_cuda_op", "gpu_cuda_visible_devices_set"]
    else:
        names += ["gpu_warning_code"]
    return names + ["r_stage_no_python", "freeze_hashes", "shared_records", "params_paths", "report_self_contained"]


def run_checks(run, expect_gpu):
    results = []
    for code in checks_for(expect_gpu):
        try:
            ok, detail = True, getattr(run, "check_" + code)()
        except Problem as exc:
            ok, detail = False, str(exc)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            ok, detail = False, "could not check: %s: %s" % (type(exc).__name__, exc)
        results.append({"code": code, "ok": ok, "detail": detail})
    return results


def main(argv=None):
    parser = argparse.ArgumentParser(prog="check_run.py",
                                     description="Judge a finished run of the MaGIC workbench verification workflow.")
    parser.add_argument("run_dir", metavar="RUN_FOLDER")
    parser.add_argument("--expect-gpu", action="store_true", help="the run used a GPU (--expect_gpu true)")
    parser.add_argument("--json", action="store_true", help="print a JSON report")
    parser.add_argument("--modules-dir", default=DEFAULT_MODULES_DIR,
                        help="MaGIC-Modules checkout (default: %(default)s)")
    args = parser.parse_args(argv)
    if sys.version_info < (3, 8):
        sys.stderr.write("check_run.py needs Python 3.8 or later\n")
        return 2
    try:
        if not os.path.isdir(args.run_dir):
            raise UsageError("not a folder: %s" % args.run_dir)
        validate_kernels, validate_manifest = import_validators(os.path.abspath(args.modules_dir))
    except UsageError as exc:
        sys.stderr.write("check_run.py: %s\n" % exc)
        return 2
    root = os.path.abspath(args.run_dir)
    results = run_checks(Run(root, validate_kernels, validate_manifest), args.expect_gpu)
    failed = [r["code"] for r in results if not r["ok"]]
    if args.json:
        print(json.dumps({"run": root, "expect_gpu": args.expect_gpu, "passed": not failed, "checks": results},
                         indent=2))
    else:
        print("check_run.py %s%s" % (root, " --expect-gpu" if args.expect_gpu else ""))
        for result in results:
            print("%s %s: %s" % ("PASS" if result["ok"] else "FAIL", result["code"], result["detail"]))
        if failed:
            print("%d of %d checks failed: %s" % (len(failed), len(results), ", ".join(failed)))
        else:
            print("all %d checks passed" % len(results))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
