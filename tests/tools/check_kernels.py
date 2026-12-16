"""Workstation check of deployed release kernels: kernel protocol, --nv conditions, host bleed.

Needs host Apptainer, a deployed release (magic-deploy-kernels) and the Python of the host
environment (it uses jupyter_client), and optionally an NVIDIA GPU. Run it with that Python:

    <host prefix>/bin/python3 -I tests/tools/check_kernels.py \\
        --site-env FILE --manifest magic_kernels.json --work DIR [--gpu auto|yes|no]

The manifest must have one Python tier with "gpu": true and one R tier. WORK must lie below
one of the site's bind roots (the kernels have to see it); it holds a fake home directory,
connection files and temporary files, and is emptied first. Kernels are started by name,
through their launch.sh, as Jupyter starts them, with:
  HOME and APPTAINER_HOME  a fake home (Apptainer takes the container's home from the user
                           database unless APPTAINER_HOME is set);
  TMPDIR                   a folder in WORK, which launch.sh passes into the kernel and binds;
  SLURM_CPUS_PER_TASK=3    as a SLURM job would set it.

Checks (one PASS/FAIL line each; exit status 0 when all pass):
  kernel protocol   Python: sys.executable, thread variables, PYTHONNOUSERSITE, CONDA_PREFIX,
                    SLURM_CPUS_PER_TASK, import anndata, with a GPU a CuPy kernel compiled at run
                    time; R: R.version.string, .libPaths(), R_LIBS_USER, library(anndataR);
                    an interrupt stops a running cell and the kernel lives on.
  --nv              GPU tier with a device: --nv, devices visible; CUDA_VISIBLE_DEVICES=NoDevFiles:
                    no --nv, no device; a failing nvidia-smi first on PATH: no --nv, no device;
                    R tier: no --nv; CUDA_VISIBLE_DEVICES=0 reaches the kernel and device index 1
                    is not visible. Each through the launcher's dry run and a real kernel.
  host bleed        a Python package in the fake home's user site and an R package in the fake
                    home's R library are not loadable in the kernels (and are, as a control,
                    when the image's blocking variable is unset); MAGIC_BLAS_THREADS=4 changes
                    exactly the three thread variables of each kernel.
  TMPDIR            R's tempdir() and Python's tempfile.gettempdir() inside the kernels lie in
                    the caller's TMPDIR, which the dry run passes and binds; with TMPDIR unset the
                    dry run passes nothing (no real kernel is started then: its temporary files
                    would go to the machine's /tmp).
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
STANDINS = os.path.join(HERE, "standins")
sys.dont_write_bytecode = True
sys.path.insert(0, os.path.join(REPO, "kernels"))

import magic_workbench as mw  # noqa: E402
from jupyter_client.manager import KernelManager  # noqa: E402

PY_PROBE = r'''
import json, os, shutil, sys
import tempfile
res = {"executable": sys.executable, "env": dict(os.environ), "nvidia_smi": shutil.which("nvidia-smi"),
       "tempdir": tempfile.gettempdir()}
try:
    import bleedpkg
    res["bleed"] = "importable"
except ImportError:
    res["bleed"] = "blocked"
import anndata
res["anndata"] = anndata.__version__
import cupy
try:
    res["devices"] = cupy.cuda.runtime.getDeviceCount()
except cupy.cuda.runtime.CUDARuntimeError as err:
    res["devices"] = 0
    res["device_error"] = str(err)
if res["devices"]:
    square = cupy.ElementwiseKernel("float32 x", "float32 y", "y = x * x + 1", "magic_square_plus_one")
    res["cupy_kernel"] = square(cupy.arange(4, dtype=cupy.float32)).get().tolist()
    try:
        cupy.cuda.Device(1).use()
        cupy.zeros(1)
        res["device_1"] = "visible"
    except Exception as err:
        res["device_1"] = "not visible (%s)" % type(err).__name__
    cupy.cuda.Device(0).use()
print("RESULT " + json.dumps(res))
'''

R_PROBE = r'''
suppressPackageStartupMessages(library(anndataR))
res <- list(
  version = R.version.string,
  libpaths = as.list(.libPaths()),
  r_libs_user = Sys.getenv("R_LIBS_USER"),
  env = as.list(Sys.getenv()),
  bleed = if (requireNamespace("bleedR", quietly = TRUE)) "importable" else "blocked",
  anndataR = as.character(packageVersion("anndataR")),
  nvidia_smi = unname(Sys.which("nvidia-smi")),
  tempdir = tempdir()
)
cat("RESULT", jsonlite::toJSON(res, auto_unbox = TRUE), "\n")
'''

R_PACKAGE = {
    "DESCRIPTION": "Package: bleedR\nVersion: 0.0.1\nTitle: Planted Package\nDescription: Must never load in a kernel.\n"
                   "License: MIT\nAuthor: Test\nMaintainer: Test <test@example.org>\n",
    "NAMESPACE": "export(bleed)\n",
    "R/bleed.R": "bleed <- function() \"host\"\n",
}

failures = []


def report(name, ok, detail=""):
    print("%s %s%s" % ("PASS" if ok else "FAIL", name, (": " + detail) if detail else ""), flush=True)
    if not ok:
        failures.append(name)


class Setup:
    def __init__(self, args):
        self.site = mw.load_site(args.site_env)
        self.document = mw.load_manifest(args.manifest)
        self.release = self.site.release_dir(self.document["pipeline"], self.document["pipeline_version"])
        self.jupyter_data = os.path.join(self.release, "jupyter_data")
        self.py = next(t for t in self.document["tiers"] if t["language"] == "python" and t["gpu"])
        self.r = next(t for t in self.document["tiers"] if t["language"] == "R")
        self.work = os.path.abspath(args.work)
        if not any(self.work == root or self.work.startswith(root + "/") for root in self.site.bind_root_list):
            raise SystemExit("--work must lie below one of the bind roots: %s" % self.site.bind_roots)
        if os.path.isdir(self.work):
            shutil.rmtree(self.work)
        self.home = os.path.join(self.work, "home")
        self.tmp = os.path.join(self.work, "tmp")
        self.runtime = os.path.join(self.work, "runtime")
        self.cwd = os.path.join(self.work, "notebooks")
        for path in (self.home, self.tmp, self.runtime, self.cwd, os.path.join(self.work, "jupyter_config"),
                     os.path.join(self.work, "jupyter_data_dir")):
            os.makedirs(path)
        # jupyter_client finds the kernelspec through this process's own environment.
        os.environ.update(JUPYTER_PATH=self.jupyter_data, TMPDIR=self.tmp, JUPYTER_RUNTIME_DIR=self.runtime,
                          JUPYTER_DATA_DIR=os.path.join(self.work, "jupyter_data_dir"),
                          JUPYTER_CONFIG_DIR=os.path.join(self.work, "jupyter_config"))
        self.gpu = args.gpu == "yes" or (args.gpu == "auto" and subprocess.run(
            ["nvidia-smi", "-L"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0
            if shutil.which("nvidia-smi") else False)

    def env(self, **extra):
        env = {
            "PATH": os.environ["PATH"],
            "HOME": self.home,
            "APPTAINER_HOME": self.home,
            "TMPDIR": self.tmp,
            "JUPYTER_PATH": self.jupyter_data,
            "JUPYTER_DATA_DIR": os.path.join(self.work, "jupyter_data_dir"),
            "JUPYTER_CONFIG_DIR": os.path.join(self.work, "jupyter_config"),
            "JUPYTER_RUNTIME_DIR": self.runtime,
            "SLURM_CPUS_PER_TASK": "3",
            "LANG": "C.UTF-8",
        }
        for name in ("APPTAINER_CACHEDIR", "APPTAINER_TMPDIR"):
            if name in os.environ:
                env[name] = os.environ[name]
        for name, value in extra.items():
            if value is None:
                env.pop(name, None)
            else:
                env[name] = value
        return env

    def image(self, tier):
        return self.site.image_path(tier["image"], tier["version"])

    def launch_sh(self, tier):
        return os.path.join(self.jupyter_data, "kernels", tier["kernel_name"], "launch.sh")


def dry_run(setup, tier, env):
    connection = os.path.join(setup.runtime, "dry-run.json")
    argv = [setup.launch_sh(tier)] + (["-f", connection] if tier["language"] == "python" else [connection])
    result = subprocess.run(argv, env=dict(env, MAGIC_KERNEL_DRY_RUN="1"), cwd=setup.cwd,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
    if result.returncode != 0:
        raise RuntimeError("dry run failed: %s" % result.stderr)
    lines = result.stdout.splitlines()
    start = lines.index("apptainer")
    return dict(line.split("=", 1) for line in lines[:start]), lines[start:]


def run_kernel(setup, tier, env, code, interrupt_code=None):
    """Start the kernel by name, run code, return (parsed RESULT line, all output text)."""
    connection = os.path.join(setup.runtime, "kernel-%s-%d.json" % (tier["kernel_name"], time.monotonic_ns()))
    km = KernelManager(kernel_name=tier["kernel_name"], connection_file=connection)
    km.start_kernel(env=env, cwd=setup.cwd)
    kc = km.client()
    kc.start_channels()
    texts = []

    def hook(msg):
        kind = msg["msg_type"]
        if kind == "stream":
            texts.append(msg["content"]["text"])
        elif kind in ("execute_result", "display_data"):
            texts.append(msg["content"]["data"].get("text/plain", ""))
        elif kind == "error":
            texts.append("ERROR %s: %s\n" % (msg["content"]["ename"], msg["content"]["evalue"]))

    try:
        kc.wait_for_ready(timeout=180)
        extra = {}
        if interrupt_code:
            timer = threading.Timer(3, km.interrupt_kernel)
            timer.start()
            started = time.monotonic()
            reply = kc.execute_interactive(interrupt_code, timeout=60, output_hook=hook)
            extra["interrupt_status"] = reply["content"]["status"]
            extra["interrupt_seconds"] = round(time.monotonic() - started, 1)
        reply = kc.execute_interactive(code, timeout=300, output_hook=hook)
        text = "".join(texts)
        result = None
        for line in text.splitlines():
            if line.startswith("RESULT "):
                result = json.loads(line[len("RESULT "):])
        if result is None:
            raise RuntimeError("no RESULT line (status %s): %s" % (reply["content"]["status"], text[-2000:]))
        result.update(extra)
        return result, text
    finally:
        kc.stop_channels()
        km.shutdown_kernel(now=False)


def container_run(setup, tier, shell, env_extra=None):
    """Run a shell command in a tier image with the fake home (for planting and controls)."""
    env = setup.env(**(env_extra or {}))
    return subprocess.run(["apptainer", "exec", "--cleanenv", "--bind", setup.work, setup.image(tier),
                           "bash", "-c", shell], env=dict(env, APPTAINERENV_TMPDIR=setup.tmp), cwd=setup.work,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)


# --------------------------------------------------------------------------------------------

def plant(setup):
    site_packages = os.path.join(setup.home, ".local", "lib", "python3.13", "site-packages", "bleedpkg")
    os.makedirs(site_packages)
    with open(os.path.join(site_packages, "__init__.py"), "w") as handle:
        handle.write("MARK = 'host'\n")
    source = os.path.join(setup.work, "bleedR")
    for name, text in R_PACKAGE.items():
        path = os.path.join(source, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as handle:
            handle.write(text)
    library = os.path.join(setup.home, "R", "x86_64-conda-linux-gnu-library", "4.5")
    os.makedirs(library)
    result = container_run(setup, setup.r, "R CMD INSTALL --no-test-load -l %s %s" % (library, source))
    report("plant_r_package", result.returncode == 0 and os.path.isdir(os.path.join(library, "bleedR")),
           result.stdout[-400:] if result.returncode else library)
    control = container_run(setup, setup.py, 'unset PYTHONNOUSERSITE; python -c "import bleedpkg; print(bleedpkg.MARK)"')
    report("control_python_package_loads_without_PYTHONNOUSERSITE", control.stdout.strip().endswith("host"),
           control.stdout.strip()[-200:])
    control = container_run(setup, setup.r, 'unset R_LIBS_USER; Rscript -e "cat(bleedR::bleed())"')
    report("control_r_package_loads_without_R_LIBS_USER", control.stdout.strip().endswith("host"),
           control.stdout.strip()[-200:])


def check_protocol(setup):
    env = setup.env()
    py, text = run_kernel(setup, setup.py, env, PY_PROBE, interrupt_code="import time; time.sleep(60)")
    e = py["env"]
    print("  python: executable=%s OMP/OPENBLAS/MKL=%s/%s/%s PYTHONNOUSERSITE=%s CONDA_PREFIX=%s "
          "SLURM_CPUS_PER_TASK=%s anndata=%s devices=%s cupy_kernel=%s"
          % (py["executable"], e.get("OMP_NUM_THREADS"), e.get("OPENBLAS_NUM_THREADS"), e.get("MKL_NUM_THREADS"),
             e.get("PYTHONNOUSERSITE"), e.get("CONDA_PREFIX"), e.get("SLURM_CPUS_PER_TASK"), py["anndata"],
             py["devices"], py.get("cupy_kernel")))
    report("python_executable", py["executable"] == "/opt/conda/bin/python", py["executable"])
    report("python_thread_variables", [e.get(n) for n in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS")]
           == ["1", "1", "1"])
    report("python_PYTHONNOUSERSITE", e.get("PYTHONNOUSERSITE") == "1")
    report("python_CONDA_PREFIX", e.get("CONDA_PREFIX") == "/opt/conda")
    report("python_SLURM_CPUS_PER_TASK", e.get("SLURM_CPUS_PER_TASK") == "3")
    report("python_import_anndata", bool(py["anndata"]), py["anndata"])
    report("python_interrupt", py["interrupt_status"] == "error" and py["interrupt_seconds"] < 30,
           "%s after %s s" % (py["interrupt_status"], py["interrupt_seconds"]))
    if setup.gpu:
        report("python_cupy_kernel_compiled", py.get("cupy_kernel") == [1.0, 2.0, 5.0, 10.0], str(py.get("cupy_kernel")))
    else:
        print("  (no GPU: the CuPy kernel compile is skipped)")
    report("python_bleed_blocked", py["bleed"] == "blocked", py["bleed"])

    r, text = run_kernel(setup, setup.r, env, R_PROBE, interrupt_code="Sys.sleep(60)")
    print("  R: %s libPaths=%s R_LIBS_USER=%s anndataR=%s" % (r["version"], r["libpaths"], r["r_libs_user"], r["anndataR"]))
    report("r_version", r["version"].startswith("R version 4.5"), r["version"])
    report("r_libpaths", r["libpaths"] == ["/opt/conda/lib/R/library"], str(r["libpaths"]))
    report("r_R_LIBS_USER", r["r_libs_user"] == "/.Rlibs")
    report("r_library_anndataR", bool(r["anndataR"]), r["anndataR"])
    report("r_interrupt", r["interrupt_status"] in ("error", "abort") and r["interrupt_seconds"] < 30,
           "%s after %s s" % (r["interrupt_status"], r["interrupt_seconds"]))
    report("r_bleed_blocked", r["bleed"] == "blocked", r["bleed"])
    return py, r


def check_tmpdir(setup, py_base, r_base):
    inside = setup.tmp + "/"
    report("python_tempdir_in_TMPDIR", (py_base["tempdir"] + "/").startswith(inside), py_base["tempdir"])
    report("r_tempdir_in_TMPDIR", r_base["tempdir"].startswith(inside), r_base["tempdir"])
    env, argv = dry_run(setup, setup.py, setup.env())
    binds = [argv[i + 1] for i, a in enumerate(argv) if a == "--bind"]
    report("dry_run_TMPDIR_passed_and_bound", env.get("APPTAINERENV_TMPDIR") == setup.tmp and setup.tmp in binds,
           "APPTAINERENV_TMPDIR=%s" % env.get("APPTAINERENV_TMPDIR"))
    env, argv = dry_run(setup, setup.py, setup.env(TMPDIR=None))
    report("dry_run_TMPDIR_unset_not_passed", "APPTAINERENV_TMPDIR" not in env and setup.tmp not in argv)


def check_blas(setup, py_base, r_base):
    env = setup.env(MAGIC_BLAS_THREADS="4")
    expected = {"OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS"}
    py, _ = run_kernel(setup, setup.py, env, PY_PROBE)
    changed = {k for k in set(py["env"]) | set(py_base["env"]) if py["env"].get(k) != py_base["env"].get(k)}
    report("python_blas_threads_only_three", changed == expected and all(py["env"][k] == "4" for k in expected),
           "changed: %s" % sorted(changed))
    r, _ = run_kernel(setup, setup.r, env, R_PROBE)
    # R_SESSION_TMPDIR is the per-process temporary folder R creates at start-up.
    changed = {k for k in set(r["env"]) | set(r_base["env"])
               if r["env"].get(k) != r_base["env"].get(k) and k != "R_SESSION_TMPDIR"}
    report("r_blas_threads_only_three", changed == expected and all(r["env"][k] == "4" for k in expected),
           "changed: %s" % sorted(changed))
    base_env, _ = dry_run(setup, setup.py, setup.env())
    more_env, _ = dry_run(setup, setup.py, env)
    changed = {k for k in set(base_env) | set(more_env) if base_env.get(k) != more_env.get(k)}
    report("dry_run_blas_threads_only_three", changed == {"APPTAINERENV_" + n for n in expected}, str(sorted(changed)))


def check_nv(setup, py_base):
    # 1. GPU tier, device present
    _, argv = dry_run(setup, setup.py, setup.env())
    if setup.gpu:
        report("nv_gpu_tier_device_dry_run", "--nv" in argv)
        report("nv_gpu_tier_device_real", py_base["devices"] >= 1 and bool(py_base["nvidia_smi"]),
               "devices=%s nvidia-smi=%s" % (py_base["devices"], py_base["nvidia_smi"]))
    else:
        report("nv_no_gpu_on_this_machine_dry_run", "--nv" not in argv)
    # 2. CUDA_VISIBLE_DEVICES=NoDevFiles
    env = setup.env(CUDA_VISIBLE_DEVICES="NoDevFiles")
    _, argv = dry_run(setup, setup.py, env)
    report("nv_nodevfiles_dry_run", "--nv" not in argv)
    res, _ = run_kernel(setup, setup.py, env, PY_PROBE)
    report("nv_nodevfiles_real", res["devices"] == 0 and not res["nvidia_smi"],
           "devices=%s nvidia-smi=%s" % (res["devices"], res["nvidia_smi"]))
    # 3. nvidia-smi failing
    env = setup.env(PATH=os.path.join(STANDINS, "nvidia-smi-fail") + ":" + os.environ["PATH"])
    _, argv = dry_run(setup, setup.py, env)
    report("nv_nvidia_smi_fails_dry_run", "--nv" not in argv)
    res, _ = run_kernel(setup, setup.py, env, PY_PROBE)
    report("nv_nvidia_smi_fails_real", res["devices"] == 0, "devices=%s" % res["devices"])
    # 4. CPU tier
    _, argv = dry_run(setup, setup.r, setup.env())
    report("nv_cpu_tier_dry_run", "--nv" not in argv)
    report("nv_cpu_tier_real", not R_BASE["nvidia_smi"], "nvidia-smi in the R kernel: %r" % R_BASE["nvidia_smi"])
    # 5. CUDA_VISIBLE_DEVICES=0 passed through; device index 1 not visible
    env = setup.env(CUDA_VISIBLE_DEVICES="0")
    penv, argv = dry_run(setup, setup.py, env)
    report("cuda_visible_devices_dry_run", penv.get("APPTAINERENV_CUDA_VISIBLE_DEVICES") == "0"
           and ("--nv" in argv) == setup.gpu)
    if setup.gpu:
        res, _ = run_kernel(setup, setup.py, env, PY_PROBE)
        report("cuda_visible_devices_real", res["env"].get("CUDA_VISIBLE_DEVICES") == "0" and res["devices"] == 1
               and res.get("device_1", "").startswith("not visible"),
               "CUDA_VISIBLE_DEVICES=%s devices=%s device 1 %s"
               % (res["env"].get("CUDA_VISIBLE_DEVICES"), res["devices"], res.get("device_1")))
        env = setup.env(CUDA_VISIBLE_DEVICES="1")
        res, _ = run_kernel(setup, setup.py, env, PY_PROBE)
        report("cuda_visible_devices_second_index_hidden", res["devices"] == 0,
               "CUDA_VISIBLE_DEVICES=1: devices=%s" % res["devices"])


R_BASE = {}


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--site-env", required=True)
    parser.add_argument("--manifest", required=True)
    parser.add_argument("--work", required=True)
    parser.add_argument("--gpu", choices=("auto", "yes", "no"), default="auto")
    args = parser.parse_args()
    setup = Setup(args)
    print("release kernels: %s (GPU checks: %s)" % (setup.jupyter_data, "yes" if setup.gpu else "no"))
    plant(setup)
    py_base, r_base = check_protocol(setup)
    R_BASE.update(r_base)
    check_tmpdir(setup, py_base, r_base)
    check_blas(setup, py_base, r_base)
    check_nv(setup, py_base)
    leftovers = sorted(os.listdir(setup.runtime))
    report("no_connection_files_left", not [n for n in leftovers if n.startswith("kernel-")], str(leftovers))
    if failures:
        print("%d check(s) failed: %s" % (len(failures), ", ".join(failures)))
        return 1
    print("all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
