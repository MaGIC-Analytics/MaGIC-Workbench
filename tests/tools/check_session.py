"""Workstation check of magic-lab: kernel isolation of a session and the SLURM submission.

Needs a deployed release (magic-deploy-kernels) and the host environment on the site's shared
root; standard-library Python 3 only. No SLURM: the cluster path runs with the stand-ins in
standins/slurm/ first on PATH, which record the submission and run the job script on this
machine.

    python3 tests/tools/check_session.py --site-env FILE --manifest magic_kernels.json \\
        --work DIR [--bin DIR]

WORK is emptied first and must lie below one of the site's bind roots. --bin selects the
folder of the tools (default: this checkout's bin/), so that a changed copy can be tested.

Checks (one PASS/FAIL line each; exit status 0 when all pass):
  isolation   magic-lab --local, started with a fake HOME holding a kernelspec in
              ~/.local/share/jupyter/kernels/, a ~/.jupyter configuration that allows every
              kernel and asks for the native one, and JUPYTER_PATH and JUPYTER_CONFIG_PATH set
              to folders with another kernelspec and configuration: GET /api/kernelspecs lists
              exactly the manifest's kernels and the default is one of them; the server process
              has JUPYTER_PATH set to the release, JUPYTER_DATA_DIR, JUPYTER_RUNTIME_DIR,
              JUPYTER_CONFIG_DIR, TMPDIR and MAGIC_KERNEL_HOME (an existing private folder,
              where the kernels' home directories go) inside its session folder, and the options
              allowed_kernelspecs and ensure_native_kernel=False on its command line; the
              server has no news address and never checks for updates (its command line,
              the page configuration of /lab, and empty answers of /lab/api/news and
              /lab/api/update); the session folder is hidden in the run folder and private;
              stopping magic-lab stops the server.
  cluster     magic-lab without --local: exactly one sbatch call, with the requested cores,
              memory and time, no GPU request without --gpu, the site's GPU request with
              --gpu, a partition or account only when the site file gives one, cores, memory
              and time from the site file unless an option gives them; the printed
              ssh command names the site's login host; the server answers; scancel stops it.
  refusal     a run whose release is not deployed is refused with the deploy command.
"""

import argparse
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
STANDINS = os.path.join(HERE, "standins")
sys.dont_write_bytecode = True
sys.path.insert(0, os.path.join(REPO, "kernels"))

import magic_workbench as mw  # noqa: E402

failures = []


def report(name, ok, detail=""):
    print("%s %s%s" % ("PASS" if ok else "FAIL", name, (": " + detail) if detail else ""), flush=True)
    if not ok:
        failures.append(name)


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as handle:
        handle.write(text)


def kernelspec(name):
    return json.dumps({"argv": ["/bin/false", "{connection_file}"], "display_name": name, "language": "python"})


def get(port, token, path, attempts=30):
    request = urllib.request.Request("http://127.0.0.1:%d%s" % (port, path),
                                     headers={"Authorization": "token " + token})
    for attempt in range(attempts):
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return json.load(response)
        except OSError:
            if attempt == attempts - 1:
                raise
            time.sleep(1)


def page_config(port, token):
    """The configuration JupyterLab embeds in its page, as the browser reads it."""
    request = urllib.request.Request("http://127.0.0.1:%d/lab" % port, headers={"Authorization": "token " + token})
    with urllib.request.urlopen(request, timeout=30) as response:
        html = response.read().decode()
    match = re.search(r'<script id="jupyter-config-data" type="application/json">(.*?)</script>', html, re.S)
    return json.loads(match.group(1)) if match else {}


def parse_session_output(text):
    port = int(re.search(r"^  port: +(\d+)$", text, re.M).group(1))
    token = re.search(r"token=([0-9a-f]+)", text).group(1)
    session = re.search(r"^  session: +(\S+)$", text, re.M).group(1)
    return port, token, session


def proc_environ(pid):
    with open("/proc/%d/environ" % pid, "rb") as handle:
        items = handle.read().split(b"\0")
    return dict(item.decode().split("=", 1) for item in items if b"=" in item)


def proc_cmdline(pid):
    with open("/proc/%d/cmdline" % pid, "rb") as handle:
        return [a.decode() for a in handle.read().split(b"\0") if a]


def server_pid(session):
    for name in os.listdir(os.path.join(session, "runtime")):
        match = re.match(r"jpserver-(\d+)\.json$", name)
        if match:
            return int(match.group(1))
    return None


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def wait_gone(pid, seconds=40):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if pid is None or not alive(pid):
            return True
        time.sleep(0.5)
    return False


class Context:
    def __init__(self, args):
        self.bin = os.path.abspath(args.bin)
        self.site_file = os.path.abspath(args.site_env)
        self.site = mw.load_site(self.site_file)
        self.document = mw.load_manifest(args.manifest)
        self.kernels = sorted(t["kernel_name"] for t in self.document["tiers"])
        self.release = self.site.release_dir(self.document["pipeline"], self.document["pipeline_version"])
        self.work = os.path.abspath(args.work)
        if os.path.isdir(self.work):
            shutil.rmtree(self.work)
        self.run_dir = os.path.join(self.work, "run")
        os.makedirs(os.path.join(self.run_dir, "pipeline_info"))
        shutil.copy(args.manifest, os.path.join(self.run_dir, "pipeline_info", "magic_kernels.json"))
        self.home = os.path.join(self.work, "home")
        write(os.path.join(self.home, ".local", "share", "jupyter", "kernels", "home-kernel", "kernel.json"),
              kernelspec("home-kernel"))
        write(os.path.join(self.home, ".jupyter", "jupyter_server_config.json"), json.dumps(
            {"KernelSpecManager": {"ensure_native_kernel": True, "allowed_kernelspecs": []}}))
        self.extra_path = os.path.join(self.work, "extra-jupyter-path")
        write(os.path.join(self.extra_path, "kernels", "path-kernel", "kernel.json"), kernelspec("path-kernel"))
        self.extra_config = os.path.join(self.work, "extra-jupyter-config")
        write(os.path.join(self.extra_config, "jupyter_server_config.json"), json.dumps(
            {"KernelSpecManager": {"ensure_native_kernel": True}}))
        self.tmp = os.path.join(self.work, "tmp")
        os.makedirs(self.tmp)

    def env(self, **extra):
        env = dict(os.environ)
        env.update(HOME=self.home, APPTAINER_HOME=self.home, TMPDIR=self.tmp,
                   JUPYTER_PATH=self.extra_path, JUPYTER_CONFIG_PATH=self.extra_config,
                   XDG_DATA_HOME=os.path.join(self.home, ".local", "share"))
        env.pop("MAGIC_SITE_ENV", None)
        env.update(extra)
        return env

    def lab(self, *args):
        return [os.path.join(self.bin, "magic-lab"), self.run_dir, "--site-env", self.site_file] + list(args)


def stop(process):
    """SIGTERM: magic-lab then stops its JupyterLab server (SIGKILL would leave it running)."""
    if process.poll() is None:
        process.send_signal(signal.SIGTERM)
        try:
            process.wait(timeout=60)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def check_isolation(ctx):
    log_path = os.path.join(ctx.work, "lab-local.log")
    with open(log_path, "w") as log:
        process = subprocess.Popen(ctx.lab("--local"), env=ctx.env(), stdout=log, stderr=subprocess.STDOUT)
    text, deadline = "", time.monotonic() + 120
    while time.monotonic() < deadline and "Stop:" not in text and process.poll() is None:
        time.sleep(1)
        with open(log_path) as handle:
            text = handle.read()
    print("\n".join("  | " + line for line in text.splitlines()))
    if "Stop:" not in text:
        report("local_session_started", False, text[-1000:])
        stop(process)
        return
    report("local_session_started", True)
    port, token, session = parse_session_output(text)
    specs = get(port, token, "/api/kernelspecs")
    names = sorted(specs["kernelspecs"])
    report("kernelspecs_exactly_manifest", names == ctx.kernels, "listed: %s" % names)
    report("default_kernel_offered", specs["default"] in ctx.kernels, "default: %s" % specs["default"])
    for name in names:
        spec = specs["kernelspecs"][name]
        argv0 = spec["spec"]["argv"][0]
        report("kernel_%s_from_release" % name, argv0.startswith(ctx.release + "/"), argv0)
    pid = server_pid(session)
    env = proc_environ(pid)
    report("server_JUPYTER_PATH_is_release", env.get("JUPYTER_PATH") == os.path.join(ctx.release, "jupyter_data"),
           env.get("JUPYTER_PATH", "unset"))
    for name in ("JUPYTER_DATA_DIR", "JUPYTER_RUNTIME_DIR", "JUPYTER_CONFIG_DIR", "TMPDIR"):
        value = env.get(name, "")
        report("server_%s_in_session" % name, value.startswith(session + "/"), value or "unset")
    report("server_JUPYTER_CONFIG_PATH_unset", "JUPYTER_CONFIG_PATH" not in env)
    kernel_home = env.get("MAGIC_KERNEL_HOME", "")
    report("server_MAGIC_KERNEL_HOME_in_session",
           kernel_home == os.path.join(session, "home") and os.path.isdir(kernel_home)
           and os.stat(kernel_home).st_mode & 0o777 == 0o700, kernel_home or "unset")
    cmdline = proc_cmdline(pid)
    allowed = sorted(a.split("=", 1)[1] for a in cmdline if a.startswith("--KernelSpecManager.allowed_kernelspecs="))
    report("server_allowed_kernelspecs_option", allowed == ctx.kernels, str(allowed))
    report("server_no_native_kernel_option", "--KernelSpecManager.ensure_native_kernel=False" in cmdline)
    report("server_root_is_run_dir", "--ServerApp.root_dir=%s" % ctx.run_dir in cmdline)
    report("server_no_news_address_option", "--LabApp.news_url=None" in cmdline)
    report("server_no_update_check_option",
           "--LabApp.check_for_updates_class=jupyterlab.NeverCheckForUpdate" in cmdline)
    news = page_config(port, token).get("news")
    report("page_news_disabled", news == {"disabled": True}, "news: %s" % news)
    # Asked only when the options are in place: without them these two requests leave the site.
    if "--LabApp.news_url=None" in cmdline:
        answer = get(port, token, "/lab/api/news")
        report("news_answer_empty", answer == {"news": []}, str(answer)[:200])
    if "--LabApp.check_for_updates_class=jupyterlab.NeverCheckForUpdate" in cmdline:
        answer = get(port, token, "/lab/api/update")
        report("update_answer_empty", answer == {"notification": None}, str(answer)[:200])
    base = os.path.join(ctx.run_dir, ".magic-lab")
    mode = os.stat(session).st_mode & 0o777
    report("session_folder_hidden_and_private", os.path.dirname(session) == base and mode == 0o700,
           "%s mode %o" % (session, mode))
    process.send_signal(signal.SIGTERM)
    process.wait(timeout=60)
    report("local_session_stops", wait_gone(pid), "server pid %s" % pid)


def run_cluster(ctx, name, args, site_file=None):
    state = os.path.join(ctx.work, "slurm-" + name)
    env = ctx.env(PATH=os.path.join(STANDINS, "slurm") + ":" + os.environ["PATH"], MAGIC_STANDIN_SLURM=state)
    command = ctx.lab(*args)
    if site_file:
        command[command.index("--site-env") + 1] = site_file
    result = subprocess.run(command, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            universal_newlines=True, timeout=300)
    print("\n".join("  | " + line for line in result.stdout.splitlines()))
    jobs = sorted(n for n in os.listdir(state) if n.endswith(".args")) if os.path.isdir(state) else []
    submitted = []
    if jobs:
        with open(os.path.join(state, jobs[0])) as handle:
            submitted = handle.read().splitlines()
    return result, jobs, submitted, state


def stop_cluster_job(ctx, state, text):
    job = re.search(r"^Stop: scancel (\S+)$", text, re.M)
    if not job:
        return False
    port, token, session = parse_session_output(text)
    pid = server_pid(session)
    env = ctx.env(PATH=os.path.join(STANDINS, "slurm") + ":" + os.environ["PATH"], MAGIC_STANDIN_SLURM=state)
    subprocess.run(["scancel", job.group(1)], env=env)
    return wait_gone(pid)


def check_cluster(ctx):
    result, jobs, args, state = run_cluster(ctx, "cpu", ["--cpus", "2", "--mem", "4G", "--time", "00:30:00"])
    report("cluster_cpu_started", result.returncode == 0, "exit %d" % result.returncode)
    report("cluster_cpu_one_job", len(jobs) == 1, str(jobs))
    report("cluster_cpu_resources", {"--cpus-per-task=2", "--mem=4G", "--time=00:30:00"} <= set(args), str(args))
    report("cluster_cpu_no_gpu_request", not [a for a in args if a.startswith(("--gres", "--gpus"))], str(args))
    report("cluster_cpu_no_partition_or_account", not [a for a in args if a.startswith(("--partition", "--account"))])
    login = ctx.site.lab_login_host
    ssh = re.search(r"^  ssh -N -L (\d+):(\S+):(\d+) (\S+)$", result.stdout, re.M)
    report("cluster_ssh_command", bool(ssh) and ssh.group(4) == login and ssh.group(1) == ssh.group(3),
           ssh.group(0).strip() if ssh else "missing")
    if result.returncode == 0:
        port, token, _ = parse_session_output(result.stdout)
        names = sorted(get(port, token, "/api/kernelspecs")["kernelspecs"])
        report("cluster_server_answers", names == ctx.kernels, str(names))
        report("cluster_scancel_stops", stop_cluster_job(ctx, state, result.stdout))

    result, jobs, args, state = run_cluster(ctx, "gpu", ["--gpu"])
    report("cluster_gpu_one_job", result.returncode == 0 and len(jobs) == 1, str(jobs))
    report("cluster_gpu_request", set(ctx.site.gpu_request_list) <= set(args) and bool(ctx.site.gpu_request_list),
           str(args))
    expected = {"--cpus-per-task=%s" % (ctx.site.lab_cpus or mw.LAB_DEFAULTS["cpus"]),
                "--mem=%s" % (ctx.site.lab_mem or mw.LAB_DEFAULTS["mem"]),
                "--time=%s" % (ctx.site.lab_time or mw.LAB_DEFAULTS["time"])}
    report("cluster_gpu_default_resources", expected <= set(args), str(sorted(expected)))
    if result.returncode == 0:
        report("cluster_gpu_scancel_stops", stop_cluster_job(ctx, state, result.stdout))

    site_file = os.path.join(ctx.work, "site-with-partitions.env")
    with open(ctx.site_file) as source, open(site_file, "w") as target:
        for line in source:
            if not line.startswith(("MAGIC_LAB_PARTITION_", "MAGIC_LAB_ACCOUNT", "MAGIC_LAB_CPUS",
                                    "MAGIC_LAB_MEM", "MAGIC_LAB_TIME")):
                target.write(line)
        target.write("MAGIC_LAB_PARTITION_CPU=cpu-part\nMAGIC_LAB_PARTITION_GPU=gpu-part\nMAGIC_LAB_ACCOUNT=acct\n"
                     "MAGIC_LAB_CPUS=3\nMAGIC_LAB_MEM=6G\nMAGIC_LAB_TIME=01:00:00\n")
    result, jobs, args, state = run_cluster(ctx, "partition", ["--gpu", "--time", "00:20:00"], site_file=site_file)
    report("cluster_site_partition_and_account", result.returncode == 0
           and {"--partition=gpu-part", "--account=acct"} <= set(args), str(args))
    report("cluster_site_resources_and_option_precedence",
           {"--cpus-per-task=3", "--mem=6G", "--time=00:20:00"} <= set(args) and "--time=01:00:00" not in args,
           str([a for a in args if a.startswith(("--cpus", "--mem", "--time"))]))
    if result.returncode == 0:
        report("cluster_partition_scancel_stops", stop_cluster_job(ctx, state, result.stdout))


def check_refusal(ctx):
    run_dir = os.path.join(ctx.work, "undeployed")
    document = dict(ctx.document, pipeline_version="9.9.9")
    write(os.path.join(run_dir, "pipeline_info", "magic_kernels.json"), json.dumps(document))
    result = subprocess.run([os.path.join(ctx.bin, "magic-lab"), run_dir, "--local", "--site-env", ctx.site_file],
                            env=ctx.env(), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
    report("undeployed_release_refused", result.returncode == 2 and "magic-deploy-kernels" in result.stdout,
           result.stdout.strip().splitlines()[0] if result.stdout.strip() else "")


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--site-env", required=True)
    parser.add_argument("--manifest", required=True)
    parser.add_argument("--work", required=True)
    parser.add_argument("--bin", default=os.path.join(REPO, "bin"))
    parser.add_argument("--only", choices=("isolation", "cluster", "refusal"))
    args = parser.parse_args()
    ctx = Context(args)
    if args.only in (None, "isolation"):
        check_isolation(ctx)
    if args.only in (None, "cluster"):
        check_cluster(ctx)
    if args.only in (None, "refusal"):
        check_refusal(ctx)
    if failures:
        print("%d check(s) failed: %s" % (len(failures), ", ".join(failures)))
        return 1
    print("all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
