"""Shared code of the MaGIC workbench tools (magic-deploy-kernels, magic-lab, magic-render).

Standard-library Python 3 (3.8 or later). Sections:

- site file: parse and check a site.env file (KEY=value lines, never sourced);
- image names: the image reference of a manifest entry and the file name Nextflow looks for;
- manifest: load and validate magic_kernels.json with schemas/validate_kernels.py;
- shared storage layout: image files, release trees, host environment prefix;
- kernelspecs: fill the kernel.json and launch.sh templates of kernels/templates/;
- GPU: the three conditions under which a container gets --nv.
"""

import hashlib
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys

KERNELS_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_DIR = os.path.dirname(KERNELS_DIR)
SCHEMAS_DIR = os.path.join(REPO_DIR, "schemas")
TEMPLATES_DIR = os.path.join(KERNELS_DIR, "templates")
HOST_ENV_DIR = os.path.join(REPO_DIR, "host_env")

if SCHEMAS_DIR not in sys.path:
    sys.path.insert(0, SCHEMAS_DIR)

import validate_kernels  # noqa: E402  (schemas/validate_kernels.py)

SITE_ENV_VARIABLE = "MAGIC_SITE_ENV"
HOST_ENV_MARKER = "MAGIC_HOST_ENV"


class WorkbenchError(Exception):
    """A problem the user has to fix; the message says what to do. exit_code is the tool's status."""

    def __init__(self, message, exit_code=1):
        super().__init__(message)
        self.exit_code = exit_code


# --------------------------------------------------------------------------------------------
# Site file
# --------------------------------------------------------------------------------------------

_PATH_CHARS = r"[A-Za-z0-9_.+@%=,-]"
_ABS_PATH = re.compile(r"/(?:%s+/?)*\Z" % _PATH_CHARS)
_NAME_LIST = re.compile(r"[A-Za-z0-9_.-]+(?:,[A-Za-z0-9_.-]+)*\Z")
_HOST = re.compile(r"(?:[A-Za-z0-9_.-]+@)?[A-Za-z0-9.-]+\Z")
_SBATCH_OPTION = re.compile(r"--[a-z][a-z0-9-]*(?:=[A-Za-z0-9_.:,/+=-]+)?\Z")

# Resources of a session job, as the site file and magic-lab's options give them.
LAB_CPUS = re.compile(r"[1-9][0-9]*\Z")
LAB_MEM = re.compile(r"[1-9][0-9]*[KMGT]?\Z")
LAB_TIME = re.compile(r"([0-9]+-)?[0-9]{1,2}:[0-5][0-9]:[0-5][0-9]\Z")
LAB_DEFAULTS = {"cpus": "4", "mem": "16G", "time": "08:00:00"}
LAB_RULES = {
    "cpus": (LAB_CPUS, "a whole number of cores, at least 1"),
    "mem": (LAB_MEM, "a number with an optional unit K, M, G or T, e.g. 16G"),
    "time": (LAB_TIME, "[D-]HH:MM:SS"),
}

# key: (kind, required, description); the description is the comment of site.env.example
SITE_KEYS = {
    "MAGIC_SHARED_ROOT": ("path", True, "shared storage root: images/, releases/, host/"),
    "MAGIC_BIND_ROOTS": ("path_list", False, "data and scratch roots bound into every kernel"),
    "MAGIC_MODEL_CACHE": ("path", False, "model cache, bound read-only"),
    "MAGIC_LAB_PARTITION_CPU": ("name_list", False, "partition of a CPU session"),
    "MAGIC_LAB_PARTITION_GPU": ("name_list", False, "partition of a GPU session"),
    "MAGIC_LAB_ACCOUNT": ("name_list", False, "account of a session job"),
    "MAGIC_LAB_GPU_REQUEST": ("sbatch_options", False, "sbatch options of a GPU session"),
    "MAGIC_LAB_LOGIN_HOST": ("host", False, "login host for the ssh tunnel"),
    "MAGIC_LAB_CPUS": ("lab_cpus", False, "cores of a session job"),
    "MAGIC_LAB_MEM": ("lab_mem", False, "memory of a session job"),
    "MAGIC_LAB_TIME": ("lab_time", False, "time limit of a session job"),
    "MAGIC_MICROMAMBA": ("path", False, "micromamba binary for the host environment installer"),
}


def _check_path(value):
    if not _ABS_PATH.match(value):
        return "must be an absolute path of the characters A-Z a-z 0-9 / _ . + @ % = , -"
    if any(part in (".", "..") for part in value.split("/")):
        return "must not contain '.' or '..' components"
    return None


def check_site_value(key, value):
    """Return None when value is acceptable for key, else a message."""
    kind = SITE_KEYS[key][0]
    if value == "":
        return "is required" if SITE_KEYS[key][1] else None
    if kind == "path":
        return _check_path(value)
    if kind == "path_list":
        for part in value.split(":"):
            problem = _check_path(part) if part else "has an empty entry"
            if problem:
                return "entry %r %s" % (part, problem)
        return None
    if kind == "name_list":
        return None if _NAME_LIST.match(value) else "must be names of A-Z a-z 0-9 _ . - separated by commas"
    if kind == "host":
        return None if _HOST.match(value) else "must be a host name, optionally user@host"
    if kind.startswith("lab_"):
        pattern, description = LAB_RULES[kind[len("lab_"):]]
        return None if pattern.match(value) else "must be %s" % description
    if kind == "sbatch_options":
        for token in value.split():
            if not _SBATCH_OPTION.match(token):
                return ("token %r is not a long sbatch option of the form --name or --name=value "
                        "(value of A-Z a-z 0-9 _ . : , / + = -)" % token)
        return None
    raise AssertionError(kind)


class Site:
    """The values of a site file. Every key of SITE_KEYS is an attribute (lower case, without
    the MAGIC_ prefix); absent optional keys are empty strings."""

    def __init__(self, values, path):
        self.path = path
        self.values = dict(values)
        for key in SITE_KEYS:
            setattr(self, key[len("MAGIC_"):].lower(), self.values.get(key, ""))

    @property
    def bind_root_list(self):
        return [p for p in self.bind_roots.split(":") if p]

    @property
    def gpu_request_list(self):
        return self.lab_gpu_request.split()

    @property
    def images_dir(self):
        return os.path.join(self.shared_root, "images")

    def image_path(self, image, version):
        return os.path.join(self.images_dir, image_file_name(image_reference(image, version)))

    def release_dir(self, pipeline, pipeline_version):
        return os.path.join(self.shared_root, "releases", pipeline, pipeline_version)

    def host_prefix(self, version=None):
        return os.path.join(self.shared_root, "host", "jupyterlab-%s" % (version or host_env_version()))


def parse_site_text(text, path="<site file>"):
    """Parse the text of a site file; return a Site or raise WorkbenchError listing every problem."""
    values, problems = {}, []
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        match = re.match(r"([A-Za-z_][A-Za-z0-9_]*)=(.*)\Z", line)
        if not match:
            problems.append("line %d: not a KEY=value line: %r" % (number, raw))
            continue
        key, value = match.group(1), match.group(2).strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if key not in SITE_KEYS:
            problems.append("line %d: unknown key %s (known: %s)" % (number, key, ", ".join(SITE_KEYS)))
            continue
        if key in values:
            problems.append("line %d: %s is set twice" % (number, key))
            continue
        if any(c in value for c in "\"'`$\\;&|<>(){}*?[]!#~\t\n"):
            problems.append("line %d: %s holds a character that is not allowed: %r" % (number, key, value))
            continue
        problem = check_site_value(key, value)
        if problem:
            problems.append("line %d: %s %s" % (number, key, problem))
            continue
        values[key] = value
    for key, (_, required, _) in SITE_KEYS.items():
        if required and not values.get(key):
            problems.append("%s is required" % key)
    if problems:
        raise WorkbenchError("site file %s:\n  %s" % (path, "\n  ".join(problems)), 2)
    return Site(values, path)


def load_site(path=None):
    """Read the site file given on the command line, or named by MAGIC_SITE_ENV."""
    path = path or os.environ.get(SITE_ENV_VARIABLE, "")
    if not path:
        raise WorkbenchError("no site file: pass --site-env FILE or set %s" % SITE_ENV_VARIABLE, 2)
    try:
        info = os.stat(path)
        with open(path, "rb") as handle:
            text = handle.read().decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise WorkbenchError("cannot read site file %s: %s" % (path, exc), 2)
    if info.st_mode & stat.S_IWOTH:
        raise WorkbenchError("site file %s is writable by every user; remove that permission "
                             "(chmod o-w)" % path, 2)
    return parse_site_text(text, path)


# --------------------------------------------------------------------------------------------
# Image names
# --------------------------------------------------------------------------------------------

def image_reference(image, version):
    """The registry reference of a manifest image: ghcr.io/magic-analytics/<image>:<version>."""
    return validate_kernels.image_reference(image, version)


def image_file_name(reference):
    """The file name Nextflow looks for in apptainer.libraryDir for a container reference.

    Any scheme ("docker://", "oras://", ...) is removed, then every ':' and '/' becomes '-',
    then '.img' is appended: ghcr.io/magic-analytics/magic-r-sc-base:1.0.0 gives
    ghcr.io-magic-analytics-magic-r-sc-base-1.0.0.img.
    """
    marker = reference.find("://")
    name = reference[marker + 3:] if marker != -1 else reference
    return name.replace(":", "-").replace("/", "-") + ".img"


# --------------------------------------------------------------------------------------------
# Manifest
# --------------------------------------------------------------------------------------------

def load_manifest(path):
    """Validate a magic_kernels.json file; return the parsed document or raise WorkbenchError
    (exit status 2) with the validator's lines."""
    try:
        schema = validate_kernels.load_schema()
    except validate_kernels.SchemaError as exc:
        raise WorkbenchError("kernel manifest schema: %s" % exc, 2)
    problems = validate_kernels.validate_file(path, schema)
    if problems:
        lines = [validate_kernels.format_problem(path, p) for p in problems]
        raise WorkbenchError("invalid kernel manifest:\n" + "\n".join(lines), 2)
    return validate_kernels.load_kernels(path)


def manifest_images(document):
    """(image, version) of every tier and of the assembly image, each once, in manifest order."""
    seen = []
    for entry in list(document["tiers"]) + [document["assembly"]]:
        key = (entry["image"], entry["version"])
        if key not in seen:
            seen.append(key)
    return seen


def tier_by_kernel_name(document, kernel_name):
    for tier in document["tiers"]:
        if tier["kernel_name"] == kernel_name:
            return tier
    return None


# --------------------------------------------------------------------------------------------
# Host environment
# --------------------------------------------------------------------------------------------

def host_env_version():
    with open(os.path.join(HOST_ENV_DIR, "VERSION")) as handle:
        return handle.read().strip()


def host_prefix_problem(prefix, version=None):
    """None when the prefix is a finished installation of the version, else a message."""
    version = version or host_env_version()
    marker = os.path.join(prefix, HOST_ENV_MARKER)
    try:
        with open(marker) as handle:
            lines = handle.read().splitlines()
    except OSError:
        return "host environment %s is missing or unfinished (no %s)" % (prefix, HOST_ENV_MARKER)
    if "version=%s" % version not in lines:
        return "host environment %s is not version %s (%s)" % (prefix, version, marker)
    return None


def installer_command(site):
    """The command that installs the host environment of this checkout on the site."""
    micromamba = site.micromamba or "/path/to/micromamba"
    return " ".join(shlex.quote(part) for part in [
        "bash", os.path.join(HOST_ENV_DIR, "install.sh"),
        "--prefix", site.host_prefix(), "--micromamba", micromamba, "--read-only"])


# --------------------------------------------------------------------------------------------
# Kernelspecs
# --------------------------------------------------------------------------------------------

KERNEL_COMMANDS = {
    # Jupyter's argv after launch.sh, the connection file position in it, the command in the image
    "python": (["-f", "{connection_file}"], '"$2"', 'python -m ipykernel "$@"'),
    "R": (["{connection_file}"], '"$1"', 'R --slave -e "IRkernel::main()" --args "$CONNECTION_FILE"'),
}


def _fill_json(node, values):
    if isinstance(node, str):
        return values[node[1:-1]] if node.startswith("@") and node.endswith("@") else node
    if isinstance(node, list):
        return [_fill_json(item, values) for item in node]
    if isinstance(node, dict):
        return {key: _fill_json(item, values) for key, item in node.items()}
    return node


def _fill_text(text, values):
    def replace(match):
        return values[match.group(1)]
    filled = re.sub(r"@([A-Z_]+)@", replace, text)
    return filled


def kernelspec_files(document, tier, site, kernel_dir):
    """The files of one wrapper kernel: {"kernel.json": text, "launch.sh": text}."""
    language = tier["language"]
    argv_tail, connection_arg, command = KERNEL_COMMANDS[language]
    launch = os.path.join(kernel_dir, "launch.sh")
    reference = image_reference(tier["image"], tier["version"])
    image_file = site.image_path(tier["image"], tier["version"])
    with open(os.path.join(TEMPLATES_DIR, "kernel.%s.json" % language)) as handle:
        template = json.load(handle)
    spec = _fill_json(template, {
        "LAUNCH_SH": launch,
        "DISPLAY_NAME": tier["display_name"],
        "LANGUAGE": language,
        "IMAGE": tier["image"],
        "VERSION": tier["version"],
        "IMAGE_REFERENCE": reference,
        "IMAGE_FILE": image_file,
        "GPU": bool(tier["gpu"]),
        "PIPELINE": document["pipeline"],
        "PIPELINE_VERSION": document["pipeline_version"],
    })
    with open(os.path.join(TEMPLATES_DIR, "launch.sh")) as handle:
        script = _fill_text(handle.read(), {
            "DISPLAY_NAME": tier["display_name"],
            "IMAGE_REFERENCE": reference,
            "PIPELINE": document["pipeline"],
            "PIPELINE_VERSION": document["pipeline_version"],
            "USAGE": " ".join(["launch.sh"] + argv_tail),
            "KERNEL_NAME": shlex.quote(tier["kernel_name"]),
            "IMAGE_FILE": shlex.quote(image_file),
            "TIER_GPU": "1" if tier["gpu"] else "0",
            "BIND_ROOTS": shlex.quote(site.bind_roots),
            "MODEL_CACHE": shlex.quote(site.model_cache),
            "CONNECTION_FILE": connection_arg,
            "KERNEL_COMMAND": command,
        })
    return {"kernel.json": json.dumps(spec, indent=2) + "\n", "launch.sh": script}


# --------------------------------------------------------------------------------------------
# GPU and container environment (the same rules as launch.sh, for magic-render)
# --------------------------------------------------------------------------------------------

def gpu_visible(tier_gpu, environ=None):
    """--nv is given only when the tier uses a GPU, CUDA_VISIBLE_DEVICES is not NoDevFiles (what
    SLURM sets in a job without a GPU) and `nvidia-smi -L` succeeds."""
    environ = os.environ if environ is None else environ
    if not tier_gpu:
        return False
    if environ.get("CUDA_VISIBLE_DEVICES") == "NoDevFiles":
        return False
    nvidia_smi = shutil.which("nvidia-smi", path=environ.get("PATH", os.defpath))
    if not nvidia_smi:
        return False
    try:
        result = subprocess.run([nvidia_smi, "-L"], stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, timeout=60, env=dict(environ))
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


def container_environment(site, environ=None):
    """APPTAINERENV_* variables a container of a tier gets, as launch.sh sets them."""
    environ = os.environ if environ is None else environ
    threads = environ.get("MAGIC_BLAS_THREADS", "") or "1"
    if not threads.isdigit() or int(threads) < 1:
        raise WorkbenchError("MAGIC_BLAS_THREADS must be a positive integer, not %r" % threads, 2)
    env = {}
    for name in ("CUDA_VISIBLE_DEVICES", "SLURM_CPUS_PER_TASK"):
        if name in environ:
            env["APPTAINERENV_" + name] = environ[name]
    for name in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS"):
        env["APPTAINERENV_" + name] = threads
    env["APPTAINERENV_R_LIBS_USER"] = "/.Rlibs"
    env["APPTAINERENV_PYTHONNOUSERSITE"] = "1"
    if site.model_cache:
        env["APPTAINERENV_MAGIC_MODEL_CACHE"] = site.model_cache
    return env


def bind_arguments(paths, read_only=()):
    """--bind arguments for existing directories, each once, at the same path inside."""
    args, seen = [], set()
    for path in paths:
        path = os.path.abspath(path)
        if path in seen or not os.path.isdir(path):
            continue
        seen.add(path)
        args += ["--bind", path]
    for path in read_only:
        if os.path.isdir(path):
            args += ["--bind", "%s:%s:ro" % (path, path)]
    return args


# --------------------------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------------------------

def md5_file(path):
    digest = hashlib.md5()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def human_size(size):
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1000 or unit == "TB":
            return "%.1f %s" % (size, unit) if unit != "B" else "%d B" % size
        size /= 1000.0
    return "%d B" % size


def check_python():
    if sys.version_info < (3, 8):
        sys.stderr.write("this tool needs Python 3.8 or later (found %s)\n" % sys.version.split()[0])
        sys.exit(2)
