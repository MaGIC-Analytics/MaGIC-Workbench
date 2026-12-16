#!/usr/bin/env bash
# Create the MaGIC host environment: a micromamba prefix with JupyterLab 4 and Jupytext,
# installed from the explicit lock beside this script (no solver), plus the standalone Quarto
# release (sha256-checked). No analytical package is installed: notebooks run in container
# kernels, never in this prefix. The prefix's Jupyter configuration offers no host kernel,
# keeps Quarto notebooks unchanged on save (Jupytext metadata filter) and opens .qmd files as
# notebooks by default.
#
# Usage:
#   install.sh --prefix DIR [--micromamba PATH] [--quarto-tarball FILE] [--read-only]
#
#   --prefix DIR           the prefix to create; it must not exist, its parent must
#   --micromamba PATH      the micromamba binary to use (default: micromamba on PATH)
#   --quarto-tarball FILE  a local copy of the pinned Quarto tarball (default: download it)
#   --read-only            finish with chmod -R a+rX,a-w on the prefix
#
# Exit status: 0 installed; 1 the installation failed (the prefix is removed again);
# 2 usage or precondition error (nothing was written).
#
# Writes only to DIR and to a temporary directory beside it (".<name>.install.XXXXXX"), which
# holds the micromamba root prefix, the package cache, HOME and the Quarto download and is
# removed on exit. A conda prefix cannot be moved after installation (entry points and other
# text files carry its absolute path), so the prefix is installed at its final path; a failed
# run removes it, and <prefix>/MAGIC_HOST_ENV, written last, marks a finished installation.

set -euo pipefail

QUARTO_VERSION="1.11.9"
QUARTO_SHA256="9d037baa3b38ffac7217edca1d2e53760b0fab4d5749220740a32056e03a1530"
QUARTO_URL="https://github.com/quarto-dev/quarto-cli/releases/download/v${QUARTO_VERSION}/quarto-${QUARTO_VERSION}-linux-amd64.tar.gz"
JUPYTEXT_METADATA_FILTER="-all,kernelspec,jupytext.text_representation.extension,jupytext.text_representation.format_name"

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LOCK="${HERE}/environment.lock.txt"
VERSION_FILE="${HERE}/VERSION"

say() { printf 'install.sh: %s\n' "$*" >&2; }
usage_error() { say "$*"; say "usage: install.sh --prefix DIR [--micromamba PATH] [--quarto-tarball FILE] [--read-only]"; exit 2; }

prefix=""
micromamba=""
tarball=""
read_only=0
while [ "$#" -gt 0 ]; do
    case "$1" in
        --prefix)         [ "$#" -ge 2 ] || usage_error "--prefix needs a value"; prefix="$2"; shift 2 ;;
        --micromamba)     [ "$#" -ge 2 ] || usage_error "--micromamba needs a value"; micromamba="$2"; shift 2 ;;
        --quarto-tarball) [ "$#" -ge 2 ] || usage_error "--quarto-tarball needs a value"; tarball="$2"; shift 2 ;;
        --read-only)      read_only=1; shift ;;
        -h|--help)        sed -n '2,25p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *)                usage_error "unknown argument: $1" ;;
    esac
done

# ------------------------------------------------------------------------------------------
# Preconditions (nothing is written before all of them hold)
# ------------------------------------------------------------------------------------------
[ -n "$prefix" ] || usage_error "--prefix is required"
case "$prefix" in
    /*) ;;
    *)  prefix="$(pwd)/${prefix}" ;;
esac
prefix="${prefix%/}"
[ -n "$prefix" ] || usage_error "--prefix must not be /"
if [ -e "$prefix" ] || [ -L "$prefix" ]; then
    say "prefix already exists: ${prefix}"
    say "an installation is never changed in place; choose a new prefix (one per VERSION)"
    exit 2
fi
parent="$(dirname "$prefix")"
[ -d "$parent" ] || usage_error "parent directory does not exist: ${parent}"
[ -w "$parent" ] || usage_error "parent directory is not writable: ${parent}"
parent="$(cd "$parent" && pwd -P)"
prefix="${parent}/$(basename "$prefix")"

if [ -z "$micromamba" ]; then
    micromamba="$(command -v micromamba || true)"
    [ -n "$micromamba" ] || usage_error "no micromamba on PATH; pass --micromamba PATH"
fi
[ -x "$micromamba" ] || usage_error "micromamba is not an executable file: ${micromamba}"

for tool in sha256sum tar; do
    command -v "$tool" >/dev/null 2>&1 || usage_error "required tool not found: ${tool}"
done
if [ -n "$tarball" ]; then
    [ -f "$tarball" ] && [ -r "$tarball" ] || usage_error "Quarto tarball is not a readable file: ${tarball}"
    actual="$(sha256sum "$tarball" | cut -d' ' -f1)"
    if [ "$actual" != "$QUARTO_SHA256" ]; then
        say "Quarto tarball sha256 mismatch: expected ${QUARTO_SHA256}, got ${actual}"
        exit 2
    fi
fi
[ -f "$LOCK" ] || usage_error "lock file missing: ${LOCK}"
[ -f "$VERSION_FILE" ] || usage_error "VERSION file missing: ${VERSION_FILE}"
version="$(tr -d '[:space:]' < "$VERSION_FILE")"
[ -n "$version" ] || usage_error "VERSION file is empty: ${VERSION_FILE}"
grep -qx '@EXPLICIT' "$LOCK" || usage_error "lock file is not an explicit lock: ${LOCK}"
lock_sha256="$(sha256sum "$LOCK" | cut -d' ' -f1)"

# ------------------------------------------------------------------------------------------
# Work area beside the prefix; cleanup on every exit, prefix removed unless finished
# ------------------------------------------------------------------------------------------
work="$(mktemp -d "${parent}/.$(basename "$prefix").install.XXXXXX")"
finished=0
cleanup() {
    local status=$?
    if [ "$finished" -ne 1 ] && [ -e "$prefix" ]; then
        say "installation failed; removing ${prefix}"
        chmod -R u+w "$prefix" 2>/dev/null || true
        rm -rf "$prefix"
    fi
    chmod -R u+w "$work" 2>/dev/null || true
    rm -rf "$work"
    if [ "$finished" -ne 1 ] && [ "$status" -eq 0 ]; then
        status=1
    fi
    exit "$status"
}
trap cleanup EXIT
trap 'exit 1' INT TERM HUP

mkdir -p "${work}/root" "${work}/pkgs" "${work}/home" "${work}/download"
# Keep micromamba (and anything it starts) away from the caller's home, rc files and caches.
export HOME="${work}/home"
export XDG_CACHE_HOME="${work}/home/.cache"
export XDG_CONFIG_HOME="${work}/home/.config"
export XDG_DATA_HOME="${work}/home/.local/share"
export MAMBA_ROOT_PREFIX="${work}/root"
export CONDA_PKGS_DIRS="${work}/pkgs"
export TMPDIR="${work}"
unset CONDARC MAMBARC CONDA_PREFIX CONDA_DEFAULT_ENV CONDA_ENVS_PATH PYTHONPATH PYTHONHOME || true
export PYTHONNOUSERSITE=1

# ------------------------------------------------------------------------------------------
# 1. Packages from the explicit lock (no solver)
# ------------------------------------------------------------------------------------------
say "installing $(grep -c '^https://' "$LOCK") packages from $(basename "$LOCK") into ${prefix}"
"$micromamba" create --yes --no-rc --prefix "$prefix" --file "$LOCK" >"${work}/micromamba.log" 2>&1 || {
    tail -n 30 "${work}/micromamba.log" >&2
    say "micromamba failed"
    exit 1
}

# ------------------------------------------------------------------------------------------
# 2. Standalone Quarto, sha256-checked
# ------------------------------------------------------------------------------------------
if [ -z "$tarball" ]; then
    tarball="${work}/download/quarto-${QUARTO_VERSION}-linux-amd64.tar.gz"
    say "downloading Quarto ${QUARTO_VERSION}"
    if command -v curl >/dev/null 2>&1; then
        curl -fsSL --retry 3 -o "$tarball" "$QUARTO_URL"
    elif command -v wget >/dev/null 2>&1; then
        wget -q -O "$tarball" "$QUARTO_URL"
    else
        # Neither curl nor wget: the prefix's own Python (standard library) fetches it.
        "${prefix}/bin/python3" -I -c '
import shutil, sys, urllib.request
with urllib.request.urlopen(sys.argv[1], timeout=120) as response, open(sys.argv[2], "wb") as out:
    shutil.copyfileobj(response, out)
' "$QUARTO_URL" "$tarball"
    fi
fi
actual="$(sha256sum "$tarball" | cut -d' ' -f1)"
if [ "$actual" != "$QUARTO_SHA256" ]; then
    say "Quarto tarball sha256 mismatch: expected ${QUARTO_SHA256}, got ${actual}"
    exit 1
fi
mkdir "${prefix}/quarto"
tar -xzf "$tarball" -C "${prefix}/quarto" --strip-components=1 --no-same-owner
[ -x "${prefix}/quarto/bin/quarto" ] || { say "Quarto tarball has no bin/quarto"; exit 1; }
ln -s ../quarto/bin/quarto "${prefix}/bin/quarto"

# ------------------------------------------------------------------------------------------
# 3. No host kernel: the prefix's own python3 kernelspec is removed, and the prefix-wide
#    Jupyter configuration stops ipykernel's built-in ("native") kernel from being offered
# ------------------------------------------------------------------------------------------
rm -rf "${prefix}/share/jupyter/kernels/python3"
mkdir -p "${prefix}/etc/jupyter"
if [ -e "${prefix}/etc/jupyter/jupyter_config.json" ]; then
    say "unexpected file from a package: ${prefix}/etc/jupyter/jupyter_config.json"
    exit 1
fi
printf '{\n  "KernelSpecManager": {\n    "ensure_native_kernel": false\n  }\n}\n' \
    > "${prefix}/etc/jupyter/jupyter_config.json"

# ------------------------------------------------------------------------------------------
# 4. Quarto notebooks: the Jupytext metadata filter as a server default, and .qmd files open
#    as notebooks by default
# ------------------------------------------------------------------------------------------
# A jupytext.toml beside the notebooks wins over this setting; it applies to a .qmd opened
# anywhere else. The filter keeps only the kernelspec and the two text_representation keys,
# so that opening and saving a notebook written in that form leaves the file unchanged. Only
# jupyter_server_config.json is read for this setting (not the .d folder).
for file in etc/jupyter/jupyter_server_config.json share/jupyter/lab/settings/overrides.json; do
    if [ -e "${prefix}/${file}" ]; then
        say "unexpected file from a package: ${prefix}/${file}"
        exit 1
    fi
done
printf '%s\n' \
    '{' \
    '  "ContentsManager": {' \
    "    \"notebook_metadata_filter\": \"${JUPYTEXT_METADATA_FILTER}\"" \
    '  }' \
    '}' > "${prefix}/etc/jupyter/jupyter_server_config.json"
# JupyterLab reads default values of user settings from <prefix>/share/jupyter/lab/settings/;
# a user's own setting still wins.
mkdir -p "${prefix}/share/jupyter/lab/settings"
printf '%s\n' \
    '{' \
    '  "@jupyterlab/docmanager-extension:plugin": {' \
    '    "defaultViewers": {' \
    '      "quarto": "Jupytext Notebook"' \
    '    }' \
    '  }' \
    '}' > "${prefix}/share/jupyter/lab/settings/overrides.json"

# ------------------------------------------------------------------------------------------
# 5. Marker (written last) and permissions
# ------------------------------------------------------------------------------------------
{
    printf 'version=%s\n' "$version"
    printf 'lock_sha256=%s\n' "$lock_sha256"
    printf 'quarto_version=%s\n' "$QUARTO_VERSION"
    printf 'quarto_sha256=%s\n' "$QUARTO_SHA256"
} > "${prefix}/MAGIC_HOST_ENV"

if [ "$read_only" -eq 1 ]; then
    chmod -R a+rX,a-w "$prefix"
fi

finished=1
say "installed MaGIC host environment ${version} at ${prefix}"
