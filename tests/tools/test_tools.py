"""Unit tests of the workbench tools that need neither Apptainer nor images nor SLURM.

Run from the repository root:
    python3 -m unittest discover -s tests/tools -p 'test_*.py' -v

Temporary folders are created under $TMPDIR (Python's tempfile). The kernel launcher is run
in its dry-run mode with stand-in nvidia-smi commands; deployment runs with a stand-in
apptainer that writes small text files instead of images.
"""

import contextlib
import hashlib
import importlib.machinery
import importlib.util
import io
import json
import os
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
BIN = os.path.join(REPO, "bin")
STANDINS = os.path.join(HERE, "standins")
sys.dont_write_bytecode = True
sys.path.insert(0, os.path.join(REPO, "kernels"))

import magic_workbench as mw  # noqa: E402

SYSTEM_PATH = "/usr/bin:/bin"
MANIFEST = {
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


# A stand-in for the run's report rebuild script, steered by STUB_REBUILD: ok writes three
# pages; fail writes one page and reports it as not self-contained; fail-early stops first.
STUB_REBUILD = """#!/usr/bin/env bash
set -euo pipefail
[ -f _quarto.yml ] || [ -d _freeze ] || { echo "rebuild_report: not in the project folder" >&2; exit 1; }
case "${STUB_REBUILD:-ok}" in
    fail-early) echo "rebuild_report: stage 01_mock_py: a remote reference" >&2; exit 1 ;;
esac
mkdir -p ../report
for page in index 01_mock_py 02_mock_r; do echo "<html>$page</html>" > "../report/$page.html"; done
if [ "${STUB_REBUILD:-ok}" = fail ]; then
    echo "rebuild_report: page 02_mock_r.html is not self-contained: resource not embedded: https://remote.invalid/x.png" >&2
    exit 1
fi
echo "rebuild_report: 3 page(s) written to ../report, each self-contained" >&2
"""


def load_tool(name):
    loader = importlib.machinery.SourceFileLoader(name.replace("-", "_"), os.path.join(BIN, name))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def write(path, text, mode=None):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as handle:
        handle.write(text)
    if mode is not None:
        os.chmod(path, mode)


def tree_state(top):
    """{relative path: (mode, size, mtime_ns)} of everything below top."""
    state = {}
    for root, dirs, files in os.walk(top):
        for name in dirs + files:
            path = os.path.join(root, name)
            info = os.lstat(path)
            state[os.path.relpath(path, top)] = (info.st_mode, info.st_size, info.st_mtime_ns)
    return state


def make_writable(top):
    for root, dirs, files in os.walk(top):
        os.chmod(root, 0o755)
        for name in files:
            path = os.path.join(root, name)
            if not os.path.islink(path):
                os.chmod(path, 0o644)


class SiteTestCase(unittest.TestCase):
    """A temporary site: shared root, data and scratch roots, model cache, site file."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="magic-workbench-test.")
        self.addCleanup(self._cleanup)
        self.shared = os.path.join(self.tmp, "shared")
        self.data = os.path.join(self.tmp, "data")
        self.scratch = os.path.join(self.tmp, "scratch")
        self.models = os.path.join(self.tmp, "models")
        for path in (self.shared, self.data, self.scratch, self.models):
            os.makedirs(path)
        self.site_file = os.path.join(self.tmp, "site.env")
        self.write_site()
        self.manifest = os.path.join(self.tmp, "magic_kernels.json")
        self.write_manifest(MANIFEST)

    def _cleanup(self):
        make_writable(self.tmp)
        shutil.rmtree(self.tmp)

    def write_site(self, **extra):
        values = {
            "MAGIC_SHARED_ROOT": self.shared,
            "MAGIC_BIND_ROOTS": "%s:%s" % (self.data, self.scratch),
            "MAGIC_MODEL_CACHE": self.models,
            "MAGIC_LAB_GPU_REQUEST": "--gres=gpu:1",
            "MAGIC_LAB_LOGIN_HOST": "login.example.org",
        }
        values.update(extra)
        write(self.site_file, "".join("%s=%s\n" % item for item in values.items()), 0o644)
        self.site = mw.load_site(self.site_file)

    def write_manifest(self, document, path=None):
        write(path or self.manifest, json.dumps(document, indent=2) + "\n")


# --------------------------------------------------------------------------------------------
# Image file names
# --------------------------------------------------------------------------------------------

class ImageNameTest(unittest.TestCase):
    def test_reference(self):
        self.assertEqual(mw.image_reference("magic-r-sc-base", "1.0.0"),
                         "ghcr.io/magic-analytics/magic-r-sc-base:1.0.0")

    def test_plain_reference(self):
        self.assertEqual(mw.image_file_name("ghcr.io/magic-analytics/magic-r-sc-base:1.0.0"),
                         "ghcr.io-magic-analytics-magic-r-sc-base-1.0.0.img")

    def test_docker_scheme_is_removed(self):
        self.assertEqual(mw.image_file_name("docker://ghcr.io/magic-analytics/magic-py-gpu-base:1.0.0"),
                         "ghcr.io-magic-analytics-magic-py-gpu-base-1.0.0.img")

    def test_other_scheme_is_removed(self):
        self.assertEqual(mw.image_file_name("oras://ghcr.io/magic-analytics/x:2.1.0-rc.1"),
                         "ghcr.io-magic-analytics-x-2.1.0-rc.1.img")

    def test_registry_port_and_nested_path(self):
        self.assertEqual(mw.image_file_name("registry.example.org:5000/a/b/c:1.2"),
                         "registry.example.org-5000-a-b-c-1.2.img")

    def test_short_name(self):
        self.assertEqual(mw.image_file_name("ubuntu:24.04"), "ubuntu-24.04.img")

    def test_site_image_path(self):
        site = mw.parse_site_text("MAGIC_SHARED_ROOT=/shared/magic\n")
        self.assertEqual(site.image_path("magic-quarto-assemble", "1.0.0"),
                         "/shared/magic/images/ghcr.io-magic-analytics-magic-quarto-assemble-1.0.0.img")


# --------------------------------------------------------------------------------------------
# Site file
# --------------------------------------------------------------------------------------------

class SiteFileTest(unittest.TestCase):
    def parse(self, text):
        return mw.parse_site_text(text, "site.env")

    def assertRejected(self, text, fragment):
        with self.assertRaises(mw.WorkbenchError) as caught:
            self.parse(text)
        self.assertEqual(caught.exception.exit_code, 2)
        self.assertIn(fragment, str(caught.exception))

    def test_example_file_parses(self):
        site = mw.load_site(os.path.join(REPO, "kernels", "site.env.example"))
        self.assertEqual(site.shared_root, "/shared/magic")
        self.assertEqual(site.lab_account, "")

    def test_example_file_lists_every_key(self):
        with open(os.path.join(REPO, "kernels", "site.env.example")) as handle:
            keys = {line.split("=")[0] for line in handle if line[:1].isalpha()}
        self.assertEqual(keys, set(mw.SITE_KEYS))

    def test_values(self):
        site = self.parse("# comment\n\nMAGIC_SHARED_ROOT=/shared/magic\n"
                          "MAGIC_BIND_ROOTS=/data:/scratch/x\n"
                          'MAGIC_LAB_GPU_REQUEST="--gres=gpu:1 --constraint=a100"\n'
                          "MAGIC_LAB_LOGIN_HOST=user@login.example.org\n"
                          "MAGIC_LAB_PARTITION_GPU=gpu-a,gpu-b\n")
        self.assertEqual(site.shared_root, "/shared/magic")
        self.assertEqual(site.bind_root_list, ["/data", "/scratch/x"])
        self.assertEqual(site.gpu_request_list, ["--gres=gpu:1", "--constraint=a100"])
        self.assertEqual(site.lab_account, "")
        self.assertEqual(site.model_cache, "")
        self.assertEqual(site.host_prefix("1.0.0"), "/shared/magic/host/jupyterlab-1.0.0")

    def test_unknown_key(self):
        self.assertRejected("MAGIC_SHARED_ROOT=/s\nMAGIC_SHARED_RUT=/s\n", "unknown key MAGIC_SHARED_RUT")

    def test_shared_root_required(self):
        self.assertRejected("MAGIC_BIND_ROOTS=/data\n", "MAGIC_SHARED_ROOT is required")

    def test_duplicate_key(self):
        self.assertRejected("MAGIC_SHARED_ROOT=/a\nMAGIC_SHARED_ROOT=/b\n", "set twice")

    def test_command_substitution(self):
        self.assertRejected("MAGIC_SHARED_ROOT=/a$(touch x)\n", "not allowed")

    def test_variable(self):
        self.assertRejected("MAGIC_SHARED_ROOT=$HOME/magic\n", "not allowed")

    def test_semicolon(self):
        self.assertRejected("MAGIC_SHARED_ROOT=/a;rm\n", "not allowed")

    def test_relative_path(self):
        self.assertRejected("MAGIC_SHARED_ROOT=shared\n", "absolute path")

    def test_parent_component(self):
        self.assertRejected("MAGIC_SHARED_ROOT=/a/../b\n", "'..'")

    def test_space_in_path(self):
        self.assertRejected("MAGIC_SHARED_ROOT=/a b\n", "absolute path")

    def test_empty_bind_root(self):
        self.assertRejected("MAGIC_SHARED_ROOT=/a\nMAGIC_BIND_ROOTS=/data::/x\n", "empty entry")

    def test_session_resources(self):
        site = self.parse("MAGIC_SHARED_ROOT=/a\nMAGIC_LAB_CPUS=8\nMAGIC_LAB_MEM=64G\nMAGIC_LAB_TIME=1-00:00:00\n")
        self.assertEqual((site.lab_cpus, site.lab_mem, site.lab_time), ("8", "64G", "1-00:00:00"))

    def test_session_resources_checked(self):
        self.assertRejected("MAGIC_SHARED_ROOT=/a\nMAGIC_LAB_CPUS=0\n", "MAGIC_LAB_CPUS must be")
        self.assertRejected("MAGIC_SHARED_ROOT=/a\nMAGIC_LAB_MEM=16GB\n", "MAGIC_LAB_MEM must be")
        self.assertRejected("MAGIC_SHARED_ROOT=/a\nMAGIC_LAB_TIME=8h\n", "MAGIC_LAB_TIME must be")

    def test_gpu_request_short_option(self):
        self.assertRejected("MAGIC_SHARED_ROOT=/a\nMAGIC_LAB_GPU_REQUEST=-G 1\n", "long sbatch option")

    def test_partition_with_space(self):
        self.assertRejected('MAGIC_SHARED_ROOT=/a\nMAGIC_LAB_PARTITION_CPU="a b"\n', "names of")

    def test_not_key_value(self):
        self.assertRejected("MAGIC_SHARED_ROOT=/a\nexport MAGIC_BIND_ROOTS=/b\n", "not a KEY=value line")

    def test_world_writable_file_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "site.env")
            write(path, "MAGIC_SHARED_ROOT=/a\n", 0o666)
            os.chmod(path, 0o666)
            with self.assertRaises(mw.WorkbenchError) as caught:
                mw.load_site(path)
            self.assertIn("writable by every user", str(caught.exception))

    def test_path_from_environment(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "site.env")
            write(path, "MAGIC_SHARED_ROOT=/from/env\n", 0o644)
            old = os.environ.get(mw.SITE_ENV_VARIABLE)
            os.environ[mw.SITE_ENV_VARIABLE] = path
            try:
                self.assertEqual(mw.load_site().shared_root, "/from/env")
            finally:
                if old is None:
                    del os.environ[mw.SITE_ENV_VARIABLE]
                else:
                    os.environ[mw.SITE_ENV_VARIABLE] = old

    def test_no_site_file(self):
        old = os.environ.pop(mw.SITE_ENV_VARIABLE, None)
        try:
            with self.assertRaises(mw.WorkbenchError) as caught:
                mw.load_site(None)
            self.assertIn("--site-env", str(caught.exception))
        finally:
            if old is not None:
                os.environ[mw.SITE_ENV_VARIABLE] = old


# --------------------------------------------------------------------------------------------
# Generated kernelspecs
# --------------------------------------------------------------------------------------------

class KernelspecTest(SiteTestCase):
    def files(self, index):
        kernel_dir = os.path.join(self.shared, "releases", "p", "1.0.0", "jupyter_data", "kernels",
                                  MANIFEST["tiers"][index]["kernel_name"])
        return kernel_dir, mw.kernelspec_files(MANIFEST, MANIFEST["tiers"][index], self.site, kernel_dir)

    def test_python_kernel_json(self):
        kernel_dir, files = self.files(0)
        spec = json.loads(files["kernel.json"])
        self.assertEqual(spec["argv"], [os.path.join(kernel_dir, "launch.sh"), "-f", "{connection_file}"])
        self.assertEqual(spec["display_name"], "MaGIC Python GPU (magic-py-gpu-base)")
        self.assertEqual(spec["language"], "python")
        self.assertEqual(spec["metadata"]["image"], "magic-py-gpu-base")
        self.assertEqual(spec["metadata"]["version"], "1.0.0")
        self.assertIs(spec["metadata"]["gpu"], True)
        self.assertEqual(spec["metadata"]["image_reference"], "ghcr.io/magic-analytics/magic-py-gpu-base:1.0.0")
        self.assertNotIn("1.0.0", spec["display_name"])
        self.assertEqual(spec["metadata"]["image_file"],
                         os.path.join(self.shared, "images", "ghcr.io-magic-analytics-magic-py-gpu-base-1.0.0.img"))

    def test_r_kernel_json(self):
        kernel_dir, files = self.files(1)
        spec = json.loads(files["kernel.json"])
        self.assertEqual(spec["argv"], [os.path.join(kernel_dir, "launch.sh"), "{connection_file}"])
        self.assertEqual(spec["language"], "R")
        self.assertEqual(spec["display_name"], "MaGIC R single-cell (magic-r-sc-base)")
        self.assertIs(spec["metadata"]["gpu"], False)

    def test_launch_values(self):
        _, files = self.files(1)
        script = files["launch.sh"]
        self.assertNotIn("@", script.replace('"$@"', "").replace("[@]", ""))
        self.assertIn("TIER_GPU=0\n", script)
        self.assertIn("R --slave -e \"IRkernel::main()\" --args \"$CONNECTION_FILE\"", script)
        _, files = self.files(0)
        self.assertIn("TIER_GPU=1\n", files["launch.sh"])
        self.assertIn('python -m ipykernel "$@"', files["launch.sh"])
        self.assertIn('CONNECTION_FILE="$2"', files["launch.sh"])


# --------------------------------------------------------------------------------------------
# launch.sh, dry run
# --------------------------------------------------------------------------------------------

class LaunchTest(SiteTestCase):
    def setUp(self):
        super().setUp()
        self.kernels = os.path.join(self.tmp, "kernels")
        for tier in MANIFEST["tiers"]:
            folder = os.path.join(self.kernels, tier["kernel_name"])
            files = mw.kernelspec_files(MANIFEST, tier, self.site, folder)
            write(os.path.join(folder, "kernel.json"), files["kernel.json"])
            write(os.path.join(folder, "launch.sh"), files["launch.sh"], 0o755)
            write(self.site.image_path(tier["image"], tier["version"]), "image\n")
        self.runtime = os.path.join(self.scratch, "runtime")
        os.makedirs(self.runtime)
        self.connection = os.path.join(self.runtime, "kernel-1.json")
        write(self.connection, "{}")
        self.cwd = os.path.join(self.tmp, "notebooks")
        os.makedirs(self.cwd)
        self.tools = os.path.join(self.tmp, "tools")
        os.makedirs(self.tools)
        for tool in ("bash", "env", "dirname", "grep", "sort"):
            os.symlink(shutil.which(tool), os.path.join(self.tools, tool))

    def launch(self, kernel="magic-py-gpu-base", nvidia="ok", env=None, check=True):
        # PATH holds only the tools launch.sh uses, so a real nvidia-smi is never found.
        environ = {"PATH": self.tools, "MAGIC_KERNEL_DRY_RUN": "1", "HOME": self.tmp}
        if nvidia:
            environ["PATH"] = os.path.join(STANDINS, "nvidia-smi-" + nvidia) + ":" + self.tools
        environ.update(env or {})
        script = os.path.join(self.kernels, kernel, "launch.sh")
        argv = [script, "-f", self.connection] if kernel == "magic-py-gpu-base" else [script, self.connection]
        result = subprocess.run(argv, env=environ, cwd=self.cwd, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, universal_newlines=True)
        if check:
            self.assertEqual(result.returncode, 0, result.stderr)
        return result

    def parse(self, output):
        lines = output.splitlines()
        start = lines.index("apptainer")
        env = dict(line.split("=", 1) for line in lines[:start])
        return env, lines[start:]

    # --nv: the three conditions
    def test_nv_gpu_tier_with_device(self):
        _, argv = self.parse(self.launch().stdout)
        self.assertIn("--nv", argv)

    def test_nv_absent_with_nodevfiles(self):
        env, argv = self.parse(self.launch(env={"CUDA_VISIBLE_DEVICES": "NoDevFiles"}).stdout)
        self.assertNotIn("--nv", argv)
        self.assertEqual(env["APPTAINERENV_CUDA_VISIBLE_DEVICES"], "NoDevFiles")

    def test_nv_absent_when_nvidia_smi_fails(self):
        _, argv = self.parse(self.launch(nvidia="fail").stdout)
        self.assertNotIn("--nv", argv)

    def test_nv_absent_without_nvidia_smi(self):
        _, argv = self.parse(self.launch(nvidia=None).stdout)
        self.assertNotIn("--nv", argv)

    def test_nv_absent_for_cpu_tier(self):
        _, argv = self.parse(self.launch(kernel="magic-r-sc-base").stdout)
        self.assertNotIn("--nv", argv)

    # environment
    def test_default_environment(self):
        env, _ = self.parse(self.launch().stdout)
        self.assertEqual(env, {
            "APPTAINERENV_OMP_NUM_THREADS": "1",
            "APPTAINERENV_OPENBLAS_NUM_THREADS": "1",
            "APPTAINERENV_MKL_NUM_THREADS": "1",
            "APPTAINERENV_R_LIBS_USER": "/.Rlibs",
            "APPTAINERENV_PYTHONNOUSERSITE": "1",
            "APPTAINERENV_MAGIC_MODEL_CACHE": self.models,
        })

    def test_cuda_visible_devices_passed(self):
        env, argv = self.parse(self.launch(env={"CUDA_VISIBLE_DEVICES": "0"}).stdout)
        self.assertEqual(env["APPTAINERENV_CUDA_VISIBLE_DEVICES"], "0")
        self.assertIn("--nv", argv)

    def test_empty_cuda_visible_devices_passed(self):
        env, _ = self.parse(self.launch(env={"CUDA_VISIBLE_DEVICES": ""}).stdout)
        self.assertEqual(env["APPTAINERENV_CUDA_VISIBLE_DEVICES"], "")

    def test_tmpdir_passed_and_bound(self):
        tmpdir = os.path.join(self.scratch, "session-tmp")
        os.makedirs(tmpdir)
        env, argv = self.parse(self.launch(env={"TMPDIR": tmpdir}).stdout)
        self.assertEqual(env["APPTAINERENV_TMPDIR"], tmpdir)
        binds = [argv[i + 1] for i, a in enumerate(argv) if a == "--bind"]
        self.assertEqual(binds[:2], [self.runtime, tmpdir])

    def test_tmpdir_unset_not_passed(self):
        env, argv = self.parse(self.launch(env={"TMPDIR": ""}).stdout)
        self.assertNotIn("APPTAINERENV_TMPDIR", env)
        env, _ = self.parse(self.launch().stdout)
        self.assertNotIn("APPTAINERENV_TMPDIR", env)

    def test_slurm_cpus_passed(self):
        env, _ = self.parse(self.launch(env={"SLURM_CPUS_PER_TASK": "6"}).stdout)
        self.assertEqual(env["APPTAINERENV_SLURM_CPUS_PER_TASK"], "6")

    def test_blas_threads_change_three_variables_only(self):
        base = self.launch().stdout.splitlines()
        more = self.launch(env={"MAGIC_BLAS_THREADS": "4"}).stdout.splitlines()
        changed = sorted(set(more) - set(base))
        self.assertEqual(changed, ["APPTAINERENV_MKL_NUM_THREADS=4", "APPTAINERENV_OMP_NUM_THREADS=4",
                                   "APPTAINERENV_OPENBLAS_NUM_THREADS=4"])
        self.assertEqual(len(base), len(more))

    def test_blas_threads_must_be_positive(self):
        for value in ("0", "-1", "two", "4 "):
            result = self.launch(env={"MAGIC_BLAS_THREADS": value}, check=False)
            self.assertEqual(result.returncode, 1, value)
            self.assertIn("MAGIC_BLAS_THREADS", result.stderr)

    def test_host_variables_not_passed(self):
        env, _ = self.parse(self.launch(env={"PYTHONPATH": "/x", "R_LIBS": "/y", "OMP_NUM_THREADS": "8"}).stdout)
        self.assertNotIn("APPTAINERENV_PYTHONPATH", env)
        self.assertEqual(env["APPTAINERENV_OMP_NUM_THREADS"], "1")

    # home directory
    def test_kernel_home(self):
        base = os.path.join(self.scratch, "session-home")
        os.makedirs(base)
        for kernel in ("magic-py-gpu-base", "magic-r-sc-base"):
            home = os.path.join(base, kernel)
            env, argv = self.parse(self.launch(kernel=kernel, env={"MAGIC_KERNEL_HOME": base}).stdout)
            self.assertEqual(argv[argv.index("--home") + 1], home)
            self.assertLess(argv.index("--home"), argv.index(self.site.image_path(kernel, "1.0.0")))
            self.assertEqual(env["APPTAINERENV_XDG_CACHE_HOME"], home + "/.cache")
            self.assertEqual(env["APPTAINERENV_XDG_CONFIG_HOME"], home + "/.config")
            self.assertEqual(env["APPTAINERENV_XDG_DATA_HOME"], home + "/.local/share")
            # A dry run changes nothing.
            self.assertFalse(os.path.exists(home))
        _, argv = self.parse(self.launch(env={"MAGIC_KERNEL_HOME": base + "/"}).stdout)
        self.assertEqual(argv[argv.index("--home") + 1], os.path.join(base, "magic-py-gpu-base"))

    def test_kernel_home_unset_keeps_callers_home(self):
        for env in (None, {"MAGIC_KERNEL_HOME": ""}):
            env, argv = self.parse(self.launch(env=env).stdout)
            self.assertNotIn("--home", argv)
            self.assertFalse([name for name in env if name.startswith("APPTAINERENV_XDG_")])

    def test_kernel_home_must_be_absolute(self):
        result = self.launch(env={"MAGIC_KERNEL_HOME": "session/home"}, check=False)
        self.assertEqual(result.returncode, 1)
        self.assertIn("MAGIC_KERNEL_HOME", result.stderr)

    def test_kernel_home_created_private(self):
        # A real start (no dry run) with a stand-in apptainer that records its arguments.
        record = os.path.join(self.tmp, "apptainer.args")
        write(os.path.join(self.tools, "apptainer"),
              "#!%s\nprintf '%%s\\n' \"$@\" > %s\n" % (shutil.which("bash"), shlex.quote(record)), 0o755)
        os.symlink(shutil.which("mkdir"), os.path.join(self.tools, "mkdir"))
        base = os.path.join(self.scratch, "session-home")
        os.makedirs(base)
        home = os.path.join(base, "magic-py-gpu-base")
        for _ in range(2):      # a second kernel of the session finds the folder there
            self.launch(env={"MAGIC_KERNEL_HOME": base, "MAGIC_KERNEL_DRY_RUN": "0"})
            self.assertEqual(os.stat(home).st_mode & 0o777, 0o700)
            with open(record) as handle:
                argv = handle.read().splitlines()
            self.assertEqual(argv[argv.index("--home") + 1], home)

    # binds and command
    def test_binds_and_command(self):
        _, argv = self.parse(self.launch().stdout)
        binds = [argv[i + 1] for i, a in enumerate(argv) if a == "--bind"]
        self.assertEqual(binds, [self.runtime, self.data, self.scratch, self.cwd,
                                 "%s:%s:ro" % (self.models, self.models)])
        image = self.site.image_path("magic-py-gpu-base", "1.0.0")
        self.assertEqual(argv[:3], ["apptainer", "exec", "--cleanenv"])
        self.assertEqual(argv[argv.index(image) + 1:], ["python", "-m", "ipykernel", "-f", self.connection])

    def test_r_command(self):
        _, argv = self.parse(self.launch(kernel="magic-r-sc-base").stdout)
        image = self.site.image_path("magic-r-sc-base", "1.0.0")
        self.assertEqual(argv[argv.index(image) + 1:],
                         ["R", "--slave", "-e", "IRkernel::main()", "--args", self.connection])

    def test_missing_bind_root_skipped(self):
        os.rmdir(self.data)
        result = self.launch()
        _, argv = self.parse(result.stdout)
        self.assertNotIn(self.data, argv)
        self.assertIn("not bound", result.stderr)

    def test_missing_image(self):
        os.unlink(self.site.image_path("magic-py-gpu-base", "1.0.0"))
        result = self.launch(check=False)
        self.assertEqual(result.returncode, 1)
        self.assertIn("magic-deploy-kernels", result.stderr)


# --------------------------------------------------------------------------------------------
# magic-deploy-kernels with a stand-in apptainer
# --------------------------------------------------------------------------------------------

class DeployTest(SiteTestCase):
    def setUp(self):
        super().setUp()
        self.log = os.path.join(self.tmp, "apptainer.log")
        self.release = os.path.join(self.shared, "releases", "magic-workbench-verification", "1.0.0")

    def deploy(self, *args, env=None):
        environ = dict(os.environ)
        environ["PATH"] = os.path.join(STANDINS, "apptainer-build") + ":" + environ.get("PATH", SYSTEM_PATH)
        environ["MAGIC_STANDIN_LOG"] = self.log
        for name in ("APPTAINER_CACHEDIR", "APPTAINER_TMPDIR", mw.SITE_ENV_VARIABLE):
            environ.pop(name, None)
        environ.update(env or {})
        return subprocess.run([os.path.join(BIN, "magic-deploy-kernels"), "--site-env", self.site_file,
                               "--source", "docker-daemon"] + list(args) + [self.manifest],
                              env=environ, stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)

    def test_dry_run_changes_nothing(self):
        before = tree_state(self.tmp)
        result = self.deploy("--dry-run")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(tree_state(self.tmp), before)
        self.assertFalse(os.path.exists(self.log))
        self.assertIn("convert  docker-daemon:ghcr.io/magic-analytics/magic-py-gpu-base:1.0.0", result.stdout)
        self.assertIn("new       jupyter_data/kernels/magic-r-sc-base/launch.sh", result.stdout)

    def test_deploy_tree_and_rerun(self):
        result = self.deploy()
        self.assertEqual(result.returncode, 0, result.stderr)
        images = sorted(os.listdir(os.path.join(self.shared, "images")))
        self.assertEqual(images, ["ghcr.io-magic-analytics-magic-py-gpu-base-1.0.0.img",
                                  "ghcr.io-magic-analytics-magic-quarto-assemble-1.0.0.img",
                                  "ghcr.io-magic-analytics-magic-r-sc-base-1.0.0.img"])
        with open(self.log) as handle:
            calls = handle.read().splitlines()
        self.assertEqual(len(calls), 3)
        self.assertTrue(all(c.startswith("build --disable-cache ") for c in calls), calls)
        self.assertIn("docker-daemon:ghcr.io/magic-analytics/magic-quarto-assemble:1.0.0", calls[2])
        expected = {"magic_kernels.json",
                    "jupyter_data/kernels/magic-py-gpu-base/kernel.json",
                    "jupyter_data/kernels/magic-py-gpu-base/launch.sh",
                    "jupyter_data/kernels/magic-r-sc-base/kernel.json",
                    "jupyter_data/kernels/magic-r-sc-base/launch.sh"}
        files = {os.path.relpath(os.path.join(r, f), self.release)
                 for r, _, fs in os.walk(self.release) for f in fs}
        self.assertEqual(files, expected)
        for root, dirs, fs in os.walk(self.release):
            for path in [root] + [os.path.join(root, f) for f in fs]:
                self.assertFalse(os.stat(path).st_mode & (stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH), path)
        self.assertTrue(os.access(os.path.join(self.release, "jupyter_data/kernels/magic-r-sc-base/launch.sh"),
                                  os.X_OK))
        self.assertIn("apptainer.libraryDir = '%s'" % os.path.join(self.shared, "images"), result.stdout)
        self.assertIn("install.sh", result.stdout)          # no host environment here
        self.assertEqual([n for n in os.listdir(os.path.join(self.shared, "images")) if n.startswith(".")], [])

        images_before = tree_state(os.path.join(self.shared, "images"))
        release_before = tree_state(self.release)
        again = self.deploy()
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertEqual(again.stdout.count("  keep     "), 3)
        self.assertEqual(again.stdout.count("  unchanged "), 5)
        self.assertNotIn("  changed ", again.stdout)
        self.assertEqual(tree_state(os.path.join(self.shared, "images")), images_before)
        self.assertEqual(tree_state(self.release), release_before)
        self.assertIn("nothing to change", again.stdout)
        with open(self.log) as handle:
            self.assertEqual(len(handle.read().splitlines()), 3)

    def test_rerun_reports_changes_and_keeps_images(self):
        self.assertEqual(self.deploy().returncode, 0)
        image = os.path.join(self.shared, "images", "ghcr.io-magic-analytics-magic-r-sc-base-1.0.0.img")
        before = os.stat(image)
        document = json.loads(json.dumps(MANIFEST))
        document["tiers"][1]["display_name"] = "MaGIC R single-cell (renamed)"
        document["tiers"] = document["tiers"][1:]
        document["notebooks"] = {"02_mock_r.qmd": "magic-r-sc-base"}
        self.write_manifest(document)
        result = self.deploy()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("  changed   jupyter_data/kernels/magic-r-sc-base/kernel.json", result.stdout)
        self.assertIn("  changed   jupyter_data/kernels/magic-r-sc-base/launch.sh", result.stdout)
        self.assertIn("  changed   magic_kernels.json", result.stdout)
        self.assertIn("  removed   jupyter_data/kernels/magic-py-gpu-base", result.stdout)
        self.assertIn("differs from the one deployed before", result.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.release, "jupyter_data/kernels/magic-py-gpu-base")))
        self.assertEqual(os.stat(image).st_ino, before.st_ino)
        self.assertTrue(os.path.exists(os.path.join(self.shared, "images",
                                                    "ghcr.io-magic-analytics-magic-py-gpu-base-1.0.0.img")))

    def test_existing_image_never_replaced(self):
        image = os.path.join(self.shared, "images", "ghcr.io-magic-analytics-magic-py-gpu-base-1.0.0.img")
        write(image, "an image placed by someone else\n")
        self.assertEqual(self.deploy().returncode, 0)
        with open(image) as handle:
            self.assertEqual(handle.read(), "an image placed by someone else\n")
        with open(self.log) as handle:
            self.assertNotIn("magic-py-gpu-base", handle.read())

    def test_failed_conversion(self):
        result = self.deploy(env={"MAGIC_STANDIN_FAIL": "1"})
        self.assertEqual(result.returncode, 1)
        self.assertIn("conversion of docker-daemon:", result.stderr)
        self.assertEqual(os.listdir(os.path.join(self.shared, "images")), [])
        self.assertFalse(os.path.exists(self.release))

    def test_invalid_manifest(self):
        document = json.loads(json.dumps(MANIFEST))
        document["tiers"][0]["kernel_name"] = "magic-py-gpu-base-1-0-0"
        self.write_manifest(document)
        result = self.deploy()
        self.assertEqual(result.returncode, 2)
        self.assertIn("K_VERSION", result.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.shared, "images")) and
                         os.listdir(os.path.join(self.shared, "images")))

    def test_invalid_site_file(self):
        write(self.site_file, "MAGIC_SHARED_ROOT=%s\nMAGIC_NOT_A_KEY=1\n" % self.shared)
        result = self.deploy()
        self.assertEqual(result.returncode, 2)
        self.assertIn("unknown key MAGIC_NOT_A_KEY", result.stderr)

    def test_registry_source(self):
        environ = dict(os.environ, PATH=os.path.join(STANDINS, "apptainer-build") + ":" + os.environ["PATH"],
                       MAGIC_STANDIN_LOG=self.log, APPTAINER_CACHEDIR=os.path.join(self.tmp, "cache"))
        result = subprocess.run([os.path.join(BIN, "magic-deploy-kernels"), "--site-env", self.site_file,
                                 self.manifest], env=environ, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                universal_newlines=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        with open(self.log) as handle:
            first = handle.readline().split()
        self.assertEqual(first[0], "pull")
        self.assertNotIn("--disable-cache", first)
        self.assertEqual(first[-1], "docker://ghcr.io/magic-analytics/magic-py-gpu-base:1.0.0")

    def test_host_environment_found(self):
        prefix = self.site.host_prefix()
        write(os.path.join(prefix, "MAGIC_HOST_ENV"), "version=%s\n" % mw.host_env_version())
        result = self.deploy("--dry-run")
        self.assertIn("host environment: %s" % prefix, result.stdout)
        self.assertNotIn("install.sh", result.stdout)

    def test_place_atomically_keeps_first(self):
        deploy = load_tool("magic-deploy-kernels")
        target = os.path.join(self.tmp, "target.img")
        first, second = os.path.join(self.tmp, ".a.partial"), os.path.join(self.tmp, ".b.partial")
        write(first, "first\n")
        write(second, "second\n")
        self.assertTrue(deploy.place_atomically(first, target))
        self.assertFalse(deploy.place_atomically(second, target))
        with open(target) as handle:
            self.assertEqual(handle.read(), "first\n")
        self.assertFalse(os.path.exists(first) or os.path.exists(second))


# --------------------------------------------------------------------------------------------
# magic-lab: checks before a session and the sbatch command
# --------------------------------------------------------------------------------------------

class LabTest(SiteTestCase):
    def setUp(self):
        super().setUp()
        self.lab = load_tool("magic-lab")
        self.run_dir = os.path.join(self.data, "run")
        self.write_manifest(MANIFEST, os.path.join(self.run_dir, "pipeline_info", "magic_kernels.json"))

    def run_lab(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            status = self.lab.main([self.run_dir, "--site-env", self.site_file] + list(args))
        return status, out.getvalue(), err.getvalue()

    def args(self, *argv):
        return self.lab.parse_args([self.run_dir] + list(argv))

    def test_release_missing(self):
        status, _, err = self.run_lab("--local")
        self.assertEqual(status, 2)
        self.assertIn("is not deployed", err)
        self.assertIn("magic-deploy-kernels --site-env", err)
        self.assertFalse(os.path.exists(os.path.join(self.run_dir, ".magic-lab")))

    def test_manifest_missing(self):
        os.unlink(os.path.join(self.run_dir, "pipeline_info", "magic_kernels.json"))
        status, _, err = self.run_lab()
        self.assertEqual(status, 2)
        self.assertIn("no kernel manifest", err)

    def test_sbatch_cpu(self):
        command = self.lab.sbatch_command(self.args(), self.site, "/s", "/s/job.sh")
        self.assertEqual(command, ["sbatch", "--parsable", "--job-name=magic-lab", "--output=/s/job.log",
                                   "--cpus-per-task=4", "--mem=16G", "--time=08:00:00", "/s/job.sh"])

    def test_sbatch_gpu(self):
        command = self.lab.sbatch_command(self.args("--gpu", "--cpus", "8", "--mem", "64G", "--time", "1-00:00:00"),
                                          self.site, "/s", "/s/job.sh")
        self.assertIn("--gres=gpu:1", command)
        self.assertIn("--cpus-per-task=8", command)
        self.assertIn("--time=1-00:00:00", command)
        self.assertFalse([c for c in command if c.startswith(("--partition", "--account"))])

    def test_sbatch_resources_from_site(self):
        self.write_site(MAGIC_LAB_CPUS="6", MAGIC_LAB_MEM="24G", MAGIC_LAB_TIME="02:00:00")
        command = self.lab.sbatch_command(self.args(), self.site, "/s", "/s/job.sh")
        self.assertIn("--cpus-per-task=6", command)
        self.assertIn("--mem=24G", command)
        self.assertIn("--time=02:00:00", command)

    def test_sbatch_options_win_over_site(self):
        self.write_site(MAGIC_LAB_CPUS="6", MAGIC_LAB_MEM="24G", MAGIC_LAB_TIME="02:00:00")
        command = self.lab.sbatch_command(self.args("--cpus", "2", "--time", "00:10:00"), self.site, "/s", "/s/job.sh")
        self.assertIn("--cpus-per-task=2", command)
        self.assertIn("--mem=24G", command)
        self.assertIn("--time=00:10:00", command)

    def test_sbatch_partition_and_account(self):
        self.write_site(MAGIC_LAB_PARTITION_CPU="cpu-part", MAGIC_LAB_PARTITION_GPU="gpu-part",
                        MAGIC_LAB_ACCOUNT="acct")
        cpu = self.lab.sbatch_command(self.args("--cpu"), self.site, "/s", "/s/job.sh")
        gpu = self.lab.sbatch_command(self.args("--gpu"), self.site, "/s", "/s/job.sh")
        self.assertIn("--partition=cpu-part", cpu)
        self.assertNotIn("--gres=gpu:1", cpu)
        self.assertIn("--partition=gpu-part", gpu)
        self.assertIn("--account=acct", cpu)
        self.assertIn("--account=acct", gpu)

    def test_option_checks(self):
        for argv in (["--mem", "16 G"], ["--time", "8h"], ["--cpus", "0"], ["--gpu", "--cpu"]):
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                self.args(*argv)

    def test_session_folders(self):
        session = self.lab.create_session(self.run_dir)
        self.assertEqual(os.path.dirname(session), os.path.join(self.run_dir, ".magic-lab"))
        self.assertEqual(sorted(os.listdir(session)), ["config", "data", "home", "runtime", "tmp"])
        for name in [""] + os.listdir(session):
            self.assertEqual(os.stat(os.path.join(session, name)).st_mode & 0o777, 0o700, name)

    def test_job_script(self):
        session = os.path.join(self.tmp, "session")
        os.makedirs(session)
        path = self.lab.write_job_script(session, "/prefix", "/release", self.run_dir, ["a", "b"], local=False)
        with open(path) as handle:
            script = handle.read()
        self.assertIn("export JUPYTER_PATH=\"$RELEASE_JUPYTER_DATA\"", script)
        self.assertIn("RELEASE_JUPYTER_DATA=/release/jupyter_data", script)
        for name in ("JUPYTER_DATA_DIR", "JUPYTER_RUNTIME_DIR", "JUPYTER_CONFIG_DIR", "TMPDIR"):
            self.assertRegex(script, r'export %s="\$SESSION/' % name)
        self.assertIn('export MAGIC_KERNEL_HOME="$SESSION/home"\n', script)
        self.assertIn("--KernelSpecManager.ensure_native_kernel=False", script)
        self.assertIn("--LabApp.news_url=None \\\n", script)
        self.assertIn("--LabApp.check_for_updates_class=jupyterlab.NeverCheckForUpdate \\\n", script)
        self.assertIn("--KernelSpecManager.allowed_kernelspecs=a \\\n", script)
        self.assertIn("--KernelSpecManager.allowed_kernelspecs=b\n", script)
        self.assertIn('--ServerApp.root_dir="$RUN_DIR"', script)
        result = subprocess.run(["bash", "-n", path])
        self.assertEqual(result.returncode, 0)


# --------------------------------------------------------------------------------------------
# magic-render: checks, freeze guard, dry run
# --------------------------------------------------------------------------------------------

SHARED_NAME = "magic_settings.yml"


class RenderSetup(SiteTestCase):
    """A run with two stage notebooks, a shared file, their freeze entries with the record of
    the shared file, the images and a rebuild script."""

    def setUp(self):
        super().setUp()
        self.render_tool = os.path.join(BIN, "magic-render")
        self.run_dir = os.path.join(self.data, "run")
        self.notebooks = os.path.join(self.run_dir, "secondary", "notebooks")
        self.write_manifest(MANIFEST, os.path.join(self.run_dir, "pipeline_info", "magic_kernels.json"))
        write(os.path.join(self.notebooks, SHARED_NAME), '"label": "shared settings"\n')
        for qmd in MANIFEST["notebooks"]:
            write(os.path.join(self.notebooks, qmd), "---\ntitle: %s\n---\n" % qmd)
            self.freeze(qmd)
            self.record(qmd, [SHARED_NAME])
        write(os.path.join(self.notebooks, "unlisted.qmd"), "---\ntitle: x\n---\n")
        for image, version in mw.manifest_images(MANIFEST):
            write(self.site.image_path(image, version), "image\n")
        self.report = os.path.join(self.run_dir, "secondary", "report")
        write(os.path.join(self.notebooks, "_magic_theme", "rebuild_report.sh"), STUB_REBUILD, 0o755)

    def freeze(self, qmd):
        with open(os.path.join(self.notebooks, qmd), "rb") as handle:
            digest = hashlib.md5(handle.read()).hexdigest()
        write(os.path.join(self.notebooks, "_freeze", qmd[:-4], "execute-results", "html.json"),
              json.dumps({"hash": digest}))

    def record_file(self, qmd):
        return os.path.join(self.notebooks, "_freeze", qmd[:-4], "magic_shared.md5")

    def record(self, qmd, names):
        """The record a stage render writes: md5sum lines of the shared files, sorted by name."""
        lines = []
        for name in sorted(names):
            with open(os.path.join(self.notebooks, name), "rb") as handle:
                lines.append("%s  %s\n" % (hashlib.md5(handle.read()).hexdigest(), name))
        write(self.record_file(qmd), "".join(lines))

    def read_record_file(self, qmd):
        with open(self.record_file(qmd)) as handle:
            return handle.read()

    def change_shared(self, text='"label": "other settings"\n'):
        write(os.path.join(self.notebooks, SHARED_NAME), text)

    def render(self, *args, nvidia="ok", env=None):
        environ = {"PATH": os.path.join(STANDINS, "nvidia-smi-" + nvidia) + ":" + SYSTEM_PATH,
                   "MAGIC_RENDER_DRY_RUN": "1", "HOME": self.tmp}
        environ.update(env or {})
        return subprocess.run([sys.executable, self.render_tool, "--site-env", self.site_file] + list(args),
                              env=environ, stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)


class RenderTest(RenderSetup):
    def test_unlisted_notebook_refused(self):
        result = self.render(os.path.join(self.notebooks, "unlisted.qmd"))
        self.assertEqual(result.returncode, 2)
        self.assertIn("is not a stage notebook of this run", result.stderr)

    def test_wrong_folder_refused(self):
        path = os.path.join(self.tmp, "elsewhere", "01_mock_py.qmd")
        write(path, "x\n")
        result = self.render(path)
        self.assertEqual(result.returncode, 2)
        self.assertIn("secondary/notebooks", result.stderr)

    def test_python_stage_dry_run(self):
        result = self.render(os.path.join(self.notebooks, "01_mock_py.qmd"))
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = result.stdout.splitlines()
        self.assertIn("--nv", lines)
        self.assertIn("--cleanenv", lines)
        self.assertIn(self.site.image_path("magic-py-gpu-base", "1.0.0"), lines)
        self.assertEqual(lines[lines.index("quarto"):lines.index("quarto") + 3], ["quarto", "render", "01_mock_py.qmd"])
        self.assertIn("APPTAINERENV_OMP_NUM_THREADS=1", lines)
        home = lines[lines.index("--home") + 1]
        self.assertTrue(home.startswith(os.path.join(self.notebooks, ".magic-render-")), home)
        self.assertIn("APPTAINERENV_TMPDIR=%s/.tmp" % home, lines)
        self.assertEqual(sorted(n for n in os.listdir(self.notebooks)),
                         ["01_mock_py.qmd", "02_mock_r.qmd", "_freeze", "_magic_theme", SHARED_NAME, "unlisted.qmd"])

    def test_nv_conditions(self):
        stage = os.path.join(self.notebooks, "01_mock_py.qmd")
        self.assertNotIn("--nv", self.render(stage, env={"CUDA_VISIBLE_DEVICES": "NoDevFiles"}).stdout.splitlines())
        self.assertNotIn("--nv", self.render(stage, nvidia="fail").stdout.splitlines())
        r_stage = os.path.join(self.notebooks, "02_mock_r.qmd")
        self.assertNotIn("--nv", self.render(r_stage).stdout.splitlines())

    def test_assemble_dry_run(self):
        result = self.render("--assemble", os.path.join(self.notebooks, "02_mock_r.qmd"))
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = result.stdout.splitlines()
        assembly = self.site.image_path("magic-quarto-assemble", "1.0.0")
        self.assertIn(assembly, lines)
        command = lines[lines.index(assembly) + 1:]
        self.assertEqual(command, ["bash", "_magic_theme/rebuild_report.sh"])
        rebuild = lines[lines.index("# rebuild the report in ghcr.io/magic-analytics/magic-quarto-assemble:1.0.0"
                                    " without network"):]
        self.assertEqual(rebuild[rebuild.index("--net"):rebuild.index("--net") + 3], ["--net", "--network", "none"])
        self.assertEqual(rebuild[rebuild.index("--pwd") + 1], self.notebooks)
        for name in ("TMPDIR", "XDG_CACHE_HOME", "XDG_DATA_HOME", "XDG_RUNTIME_DIR"):
            value = [l.split("=", 1)[1] for l in rebuild if l.startswith("APPTAINERENV_%s=" % name)][0]
            self.assertTrue(value.startswith(os.path.join(self.notebooks, ".magic-render-")), value)

    def test_assemble_network_host(self):
        result = self.render("--assemble", "--network", "host", os.path.join(self.notebooks, "02_mock_r.qmd"))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("--net", result.stdout.splitlines())

    def test_assemble_without_rebuild_script(self):
        os.unlink(os.path.join(self.notebooks, "_magic_theme", "rebuild_report.sh"))
        result = self.render("--assemble", os.path.join(self.notebooks, "02_mock_r.qmd"))
        self.assertEqual(result.returncode, 2)
        self.assertIn("_magic_theme/rebuild_report.sh is missing", result.stderr)
        self.assertNotIn("quarto", result.stdout)

    def test_assemble_refuses_stale_stage(self):
        with open(os.path.join(self.notebooks, "01_mock_py.qmd"), "a") as handle:
            handle.write("\nedited\n")
        result = self.render("--assemble", os.path.join(self.notebooks, "02_mock_r.qmd"))
        self.assertEqual(result.returncode, 1)
        self.assertIn("render these stages first", result.stderr)
        self.assertIn("01_mock_py.qmd", result.stderr)
        self.assertNotIn("quarto", result.stdout)

    def test_assemble_refuses_changed_shared_file(self):
        self.change_shared()
        result = self.render("--assemble", os.path.join(self.notebooks, "02_mock_r.qmd"))
        self.assertEqual(result.returncode, 1)
        self.assertIn("render these stages first", result.stderr)
        # the stage being rendered gets a new record; the other one is named with the file
        stale = [l for l in result.stderr.splitlines() if l.strip().startswith("magic-render ")]
        self.assertEqual(len(stale), 1, result.stderr)
        self.assertIn("01_mock_py.qmd", stale[0])
        self.assertIn("the shared file %s changed since its last render" % SHARED_NAME, stale[0])
        self.assertNotIn("quarto", result.stdout)

    def test_stale_stages_names_each_stage_and_reason(self):
        self.change_shared()
        with open(os.path.join(self.notebooks, "01_mock_py.qmd"), "a") as handle:
            handle.write("\nedited\n")
        os.unlink(self.record_file("02_mock_r.qmd"))
        tool = load_tool("magic-render")
        run = tool.Run(os.path.join(self.notebooks, "02_mock_r.qmd"))
        stale = tool.stale_stages(run, mw.load_manifest(run.manifest))
        self.assertEqual([(q, why.split(" (")[0]) for q, why in stale],
                         [("01_mock_py.qmd", "edited since its last render"),
                          ("01_mock_py.qmd", "the shared file %s changed since its last render" % SHARED_NAME),
                          ("02_mock_r.qmd", "no record of the shared files it was rendered with")])

    def test_stage_without_record_passes_without_shared_files(self):
        os.unlink(os.path.join(self.notebooks, SHARED_NAME))
        for qmd in MANIFEST["notebooks"]:
            os.unlink(self.record_file(qmd))
        result = self.render("--assemble", os.path.join(self.notebooks, "02_mock_r.qmd"))
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_missing_shared_file_refused_before_the_render(self):
        os.unlink(os.path.join(self.notebooks, SHARED_NAME))
        result = self.render(os.path.join(self.notebooks, "02_mock_r.qmd"))
        self.assertEqual(result.returncode, 2)
        self.assertIn("rendered with the shared file(s) %s, missing from" % SHARED_NAME, result.stderr)
        self.assertNotIn("quarto", result.stdout)

    def test_invalid_record_refused(self):
        write(self.record_file("01_mock_py.qmd"), "not a record\n")
        result = self.render("--assemble", os.path.join(self.notebooks, "02_mock_r.qmd"))
        self.assertEqual(result.returncode, 1)
        self.assertIn("is not a record of shared files", result.stderr)

    def test_missing_image(self):
        os.unlink(self.site.image_path("magic-r-sc-base", "1.0.0"))
        result = self.render(os.path.join(self.notebooks, "02_mock_r.qmd"))
        self.assertEqual(result.returncode, 2)
        self.assertIn("magic-deploy-kernels", result.stderr)


class RenderRunTest(RenderSetup):
    """magic-render run for real with stand-ins: apptainer runs the command on this machine,
    quarto writes the freeze entry, and the run's rebuild script is a stub."""

    def run_render(self, *args, stub="ok"):
        self.log = os.path.join(self.tmp, "apptainer.calls")
        environ = {"PATH": ":".join([os.path.join(STANDINS, "apptainer-recorder"),
                                     os.path.join(STANDINS, "quarto-freeze"),
                                     os.path.join(STANDINS, "nvidia-smi-fail"), SYSTEM_PATH]),
                   "HOME": self.tmp, "MAGIC_STANDIN_LOG": self.log, "STUB_REBUILD": stub}
        return subprocess.run([sys.executable, self.render_tool, "--site-env", self.site_file] + list(args),
                              env=environ, stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)

    def calls(self):
        with open(self.log) as handle:
            return [line.rstrip("\n").split("\t") for line in handle]

    def test_assemble_runs_rebuild_script(self):
        result = self.run_render("--assemble", os.path.join(self.notebooks, "02_mock_r.qmd"))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("rebuild_report: 3 page(s) written", result.stderr)
        self.assertIn("report rebuilt", result.stdout)
        execs = [c for c in self.calls() if c[0] == "exec" and c[-2:] == ["bash", "_magic_theme/rebuild_report.sh"]]
        self.assertEqual(len(execs), 1)
        self.assertIn(self.site.image_path("magic-quarto-assemble", "1.0.0"), execs[0])
        self.assertIn("none", execs[0])
        self.assertEqual(sorted(os.listdir(self.report)), ["01_mock_py.html", "02_mock_r.html", "index.html"])
        self.assertFalse([n for n in os.listdir(self.notebooks) if n.startswith(".magic-render-")])

    def test_rebuild_failure_reaches_user(self):
        write(os.path.join(self.report, "02_mock_r.html"), "previous page\n")
        result = self.run_render("--assemble", os.path.join(self.notebooks, "02_mock_r.qmd"), stub="fail")
        self.assertEqual(result.returncode, 1)
        self.assertIn("rebuild_report: page 02_mock_r.html is not self-contained", result.stderr)
        self.assertIn("the report rebuild failed (exit 1)", result.stderr)
        self.assertIn("do not share it until magic-render --assemble succeeds", result.stderr)
        self.assertNotIn("report rebuilt", result.stdout)

    def test_rebuild_failure_before_writing(self):
        write(os.path.join(self.report, "02_mock_r.html"), "previous page\n")
        result = self.run_render("--assemble", os.path.join(self.notebooks, "02_mock_r.qmd"), stub="fail-early")
        self.assertEqual(result.returncode, 1)
        self.assertIn("rebuild_report: stage 01_mock_py:", result.stderr)
        self.assertIn("%s was not changed" % self.report, result.stderr)
        with open(os.path.join(self.report, "02_mock_r.html")) as handle:
            self.assertEqual(handle.read(), "previous page\n")

    def test_render_rewrites_the_record(self):
        self.change_shared()
        before = self.read_record_file("01_mock_py.qmd")
        result = self.run_render(os.path.join(self.notebooks, "02_mock_r.qmd"))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("record of 1 shared file(s)", result.stdout)
        with open(os.path.join(self.notebooks, SHARED_NAME), "rb") as handle:
            self.assertEqual(self.read_record_file("02_mock_r.qmd"),
                             "%s  %s\n" % (hashlib.md5(handle.read()).hexdigest(), SHARED_NAME))
        self.assertEqual(self.read_record_file("01_mock_py.qmd"), before)

    def test_render_of_a_stage_without_record(self):
        # a freeze made before records: the new record names the shared files of the run
        os.unlink(self.record_file("02_mock_r.qmd"))
        result = self.run_render(os.path.join(self.notebooks, "02_mock_r.qmd"))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.read_record_file("02_mock_r.qmd"), self.read_record_file("01_mock_py.qmd"))

    def test_render_without_shared_files_writes_an_empty_record(self):
        os.unlink(os.path.join(self.notebooks, SHARED_NAME))
        for qmd in MANIFEST["notebooks"]:
            os.unlink(self.record_file(qmd))
        result = self.run_render(os.path.join(self.notebooks, "02_mock_r.qmd"))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.read_record_file("02_mock_r.qmd"), "")

    def test_changed_shared_file_then_every_stage_rendered(self):
        self.change_shared()
        result = self.run_render("--assemble", os.path.join(self.notebooks, "02_mock_r.qmd"))
        self.assertEqual(result.returncode, 1)
        self.assertIn("01_mock_py.qmd", result.stderr)
        self.assertIn("the shared file %s changed" % SHARED_NAME, result.stderr)
        self.assertFalse(os.path.exists(self.report))
        self.assertEqual(self.run_render(os.path.join(self.notebooks, "01_mock_py.qmd")).returncode, 0)
        result = self.run_render("--assemble", os.path.join(self.notebooks, "02_mock_r.qmd"))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("report rebuilt", result.stdout)

    def test_single_render_does_not_run_rebuild(self):
        result = self.run_render(os.path.join(self.notebooks, "02_mock_r.qmd"))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse([c for c in self.calls() if "_magic_theme/rebuild_report.sh" in c])
        self.assertFalse(os.path.exists(self.report))


if __name__ == "__main__":
    unittest.main()
