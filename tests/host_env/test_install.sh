#!/usr/bin/env bash
# Test host_env/install.sh in a throwaway micromamba container.
#
# Usage (from anywhere; needs Docker and network access):
#   bash tests/host_env/test_install.sh [--quarto-tarball FILE] [--image IMAGE]
#
# The repository is mounted read-only, the prefix is built on a tmpfs inside the container as
# the image's non-root user with the image's own micromamba, and nothing is written on the host.
# Without --quarto-tarball the installer downloads the pinned Quarto release itself (the image
# has neither curl nor wget, so this exercises the installer's standard-library download).
#
# Prints one PASS/FAIL line per check; exit status 0 when every check passes, 1 otherwise,
# 2 on a usage error.

set -euo pipefail

IMAGE_DEFAULT="mambaorg/micromamba:2.10.0-debian13-slim"

if [ "${1:-}" != "--inside" ]; then
    image="$IMAGE_DEFAULT"
    tarball=""
    while [ "$#" -gt 0 ]; do
        case "$1" in
            --quarto-tarball) [ "$#" -ge 2 ] || { echo "test_install.sh: --quarto-tarball needs a value" >&2; exit 2; }
                              tarball="$2"; shift 2 ;;
            --image)          [ "$#" -ge 2 ] || { echo "test_install.sh: --image needs a value" >&2; exit 2; }
                              image="$2"; shift 2 ;;
            *)                echo "test_install.sh: unknown argument: $1" >&2; exit 2 ;;
        esac
    done
    repo="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
    mounts=(-v "${repo}:/repo:ro")
    inner=(bash /repo/tests/host_env/test_install.sh --inside)
    if [ -n "$tarball" ]; then
        [ -f "$tarball" ] || { echo "test_install.sh: not a file: ${tarball}" >&2; exit 2; }
        mounts+=(-v "$(cd "$(dirname "$tarball")" && pwd)/$(basename "$tarball"):/mnt/quarto/quarto.tar.gz:ro")
        inner+=(/mnt/quarto/quarto.tar.gz)
    fi
    exec docker run --rm --network host \
        --tmpfs /work:rw,exec,mode=1777,size=4g \
        "${mounts[@]}" \
        --entrypoint /bin/bash \
        "$image" -c '"$@"' _ "${inner[@]}"
fi

# --------------------------------------------------------------------------------------------
# Inside the container
# --------------------------------------------------------------------------------------------
shift
tarball_arg=()
if [ "$#" -ge 1 ]; then
    tarball_arg=(--quarto-tarball "$1")
fi

INSTALL=/repo/host_env/install.sh
LOCK=/repo/host_env/environment.lock.txt
VERSION="$(tr -d '[:space:]' < /repo/host_env/VERSION)"
PREFIX="/work/host/jupyterlab-${VERSION}"
MICROMAMBA="$(command -v micromamba)"
failures=0

pass() { printf 'PASS %s\n' "$1"; }
fail() { printf 'FAIL %s: %s\n' "$1" "$2"; failures=$((failures + 1)); }

mkdir -p /work/host /work/check
touch /work/check/stamp
sleep 1

# install --------------------------------------------------------------------------------------
if bash "$INSTALL" --prefix "$PREFIX" --micromamba "$MICROMAMBA" "${tarball_arg[@]}" --read-only \
        > /work/check/install.log 2>&1; then
    pass "install"
else
    fail "install" "exit $?; last lines:"
    tail -n 20 /work/check/install.log
    echo "1 or more checks failed"
    exit 1
fi

# nothing written outside the prefix (the work area beside it is gone) -------------------------
# (/repo is the read-only repository mount; its own timestamps follow the host.)
outside="$(find / -xdev \( -path /proc -o -path /sys -o -path /dev -o -path /repo \) -prune -o -newer /work/check/stamp -print 2>/dev/null || true)"
leftover="$(find /work/host -mindepth 1 -maxdepth 1 ! -name "jupyterlab-${VERSION}")"
if [ -z "$outside" ] && [ -z "$leftover" ]; then
    pass "writes_only_prefix"
else
    fail "writes_only_prefix" "changed outside the prefix: ${outside} ${leftover}"
fi

export PATH="${PREFIX}/bin:${PATH}"
cd /work/check

# versions -------------------------------------------------------------------------------------
lab="$(jupyter lab --version 2>&1 || true)"
case "$lab" in 4.*) pass "jupyterlab_version ${lab}" ;; *) fail "jupyterlab_version" "got '${lab}'" ;; esac
jt="$(jupytext --version 2>&1 || true)"
if [ -n "$jt" ] && jupytext --version >/dev/null 2>&1; then pass "jupytext_version ${jt}"; else fail "jupytext_version" "got '${jt}'"; fi
qv="$(quarto --version 2>&1 || true)"
if [ "$qv" = "1.11.9" ]; then pass "quarto_version ${qv}"; else fail "quarto_version" "got '${qv}'"; fi
if [ "$(readlink "${PREFIX}/bin/quarto")" = "../quarto/bin/quarto" ]; then
    pass "quarto_link"
else
    fail "quarto_link" "bin/quarto is not a link to ../quarto/bin/quarto"
fi

# no host kernel -------------------------------------------------------------------------------
specs="$(jupyter kernelspec list 2>&1 || true)"
if grep -qw python3 <<< "$specs" || [ -e "${PREFIX}/share/jupyter/kernels/python3" ]; then
    fail "no_python3_kernelspec" "$specs"
else
    pass "no_python3_kernelspec"
fi

# Quarto notebooks: the Jupytext metadata filter is a server setting, and .qmd files open as
# notebooks by default
filter="-all,kernelspec,jupytext.text_representation.extension,jupytext.text_representation.format_name"
show_config="$(jupyter server --show-config 2>/dev/null || true)"
if grep -qxF "  .notebook_metadata_filter = '${filter}'" <<< "$show_config" \
    && grep -qxF "  ${PREFIX}/etc/jupyter/jupyter_server_config.json" <<< "$show_config"; then
    pass "server_config_metadata_filter"
else
    fail "server_config_metadata_filter" "$(grep -A1 ContentsManager <<< "$show_config")"
fi
if python3 -I - "${PREFIX}/share/jupyter/lab/settings/overrides.json" <<'PY'
import json, sys
settings = json.load(open(sys.argv[1]))
assert settings == {"@jupyterlab/docmanager-extension:plugin": {"defaultViewers": {"quarto": "Jupytext Notebook"}}}, settings
PY
then
    pass "lab_settings_qmd_default_viewer"
else
    fail "lab_settings_qmd_default_viewer" "$(cat "${PREFIX}/share/jupyter/lab/settings/overrides.json" 2>&1)"
fi

# A running JupyterLab server: offers no kernel (no kernelspec, no native ipykernel); saves a
# .qmd in the published front-matter form unchanged with no jupytext.toml near it (the server
# setting applies); reports the Jupytext viewer as the default for .qmd files.
# (the container shares the host network: take a free port and let the server use only it)
mkdir -p /work/check/lab
cat > /work/check/lab/stage.qmd <<'QMD'
---
title: Python stage
jupyter:
  jupytext:
    text_representation:
      extension: .qmd
      format_name: quarto
  kernelspec:
    display_name: MaGIC Python GPU (magic-py-gpu-base)
    language: python
    name: magic-py-gpu-base
---

Some text.

```{python}
x = 1 + 1
print(x)
```
QMD
port="$(python3 -I -c 'import socket; s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])')"
token="magic-host-env-test"
jupyter lab --no-browser --ip 127.0.0.1 --port "$port" --ServerApp.port_retries=0 --IdentityProvider.token="$token" \
    --ServerApp.root_dir=/work/check/lab > /work/check/lab.log 2>&1 &
lab_pid=$!
server_checks="$(python3 -I - "$port" "$token" /work/check/lab/stage.qmd <<'PY'
import hashlib, json, sys, time, urllib.request
base, token, path = "http://127.0.0.1:%s" % sys.argv[1], sys.argv[2], sys.argv[3]

def call(method, url, body=None):
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(base + url, data=data, method=method,
                                     headers={"Authorization": "token " + token, "Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=60) as response:
        return json.load(response)

for _ in range(60):
    try:
        specs = call("GET", "/api/kernelspecs")
        break
    except Exception:
        time.sleep(1)
else:
    print("kernels=unreachable")
    sys.exit(0)
print("kernels=" + (" ".join(sorted(specs["kernelspecs"])) or "none"))
before = hashlib.md5(open(path, "rb").read()).hexdigest()
model = call("GET", "/api/contents/stage.qmd?type=notebook&content=1")
call("PUT", "/api/contents/stage.qmd", {"type": "notebook", "format": "json", "content": model["content"]})
after = hashlib.md5(open(path, "rb").read()).hexdigest()
print("qmd_save=" + ("unchanged" if before == after else "changed"))
settings = call("GET", "/lab/api/settings/@jupyterlab/docmanager-extension:plugin")
# Overrides of <prefix>/share/jupyter/lab/settings/ become the defaults of the setting schema.
default = settings.get("schema", {}).get("properties", {}).get("defaultViewers", {}).get("default", {})
print("qmd_viewer=" + str(default.get("quarto")))
PY
)"
kill "$lab_pid" 2>/dev/null || true
wait "$lab_pid" 2>/dev/null || true
if grep -qx "kernels=none" <<< "$server_checks"; then
    pass "server_offers_no_kernel"
else
    fail "server_offers_no_kernel" "${server_checks}; $(tail -n 5 /work/check/lab.log)"
fi
if grep -qx "qmd_save=unchanged" <<< "$server_checks"; then
    pass "server_saves_qmd_unchanged"
else
    fail "server_saves_qmd_unchanged" "${server_checks}; $(diff <(echo) /work/check/lab/stage.qmd | head -n 20)"
fi
if grep -qx "qmd_viewer=Jupytext Notebook" <<< "$server_checks"; then
    pass "server_qmd_default_viewer"
else
    fail "server_qmd_default_viewer" "${server_checks}"
fi

# nothing analytical ---------------------------------------------------------------------------
importable=""
for module in numpy pandas scipy anndata torch; do
    if python3 -I -c "import ${module}" >/dev/null 2>&1; then
        importable="${importable} ${module}"
    fi
done
if [ -z "$importable" ]; then
    pass "no_analytical_packages"
else
    fail "no_analytical_packages" "importable:${importable}"
fi

# jupytext round trip on a .qmd with a full kernelspec block -----------------------------------
mkdir -p /work/check/roundtrip
cd /work/check/roundtrip
cat > stage.qmd <<'QMD'
---
title: Round trip
jupyter:
  kernelspec:
    display_name: MaGIC Python GPU (magic-py-gpu-base)
    language: python
    name: magic-py-gpu-base
---

Some text.

```{python}
x = 1 + 1
print(x)
```
QMD
if jupytext --to ipynb stage.qmd > rt.log 2>&1 \
    && python3 -I - stage.ipynb <<'PY'
import json, sys
nb = json.load(open(sys.argv[1]))
spec = nb["metadata"]["kernelspec"]
assert spec["name"] == "magic-py-gpu-base", spec
assert spec["language"] == "python", spec
code = [c for c in nb["cells"] if c["cell_type"] == "code"]
assert len(code) == 1 and "x = 1 + 1" in "".join(code[0]["source"]), code
PY
then
    pass "jupytext_qmd_to_ipynb"
else
    fail "jupytext_qmd_to_ipynb" "$(tail -n 5 rt.log)"
fi
if jupytext --to qmd --output back.qmd stage.ipynb >> rt.log 2>&1 \
    && grep -q '^x = 1 + 1$' back.qmd && grep -q 'name: magic-py-gpu-base' back.qmd; then
    pass "jupytext_ipynb_to_qmd"
else
    fail "jupytext_ipynb_to_qmd" "$(tail -n 5 rt.log)"
fi
cd /work/check

# installed package set equals the lock --------------------------------------------------------
"$MICROMAMBA" env export -p "$PREFIX" --explicit --md5 2>/dev/null | grep -v '^[#@]' | sort > installed.txt || true
grep -v '^[#@]' "$LOCK" | sort > locked.txt
if [ -s installed.txt ] && cmp -s installed.txt locked.txt; then
    pass "packages_equal_lock ($(wc -l < locked.txt) packages)"
else
    fail "packages_equal_lock" "$(diff locked.txt installed.txt | head -n 10)"
fi

# marker ---------------------------------------------------------------------------------------
lock_sha="$(sha256sum "$LOCK" | cut -d' ' -f1)"
if grep -qx "version=${VERSION}" "${PREFIX}/MAGIC_HOST_ENV" \
    && grep -qx "lock_sha256=${lock_sha}" "${PREFIX}/MAGIC_HOST_ENV"; then
    pass "marker"
else
    fail "marker" "$(cat "${PREFIX}/MAGIC_HOST_ENV" 2>&1)"
fi

# read-only ------------------------------------------------------------------------------------
if touch "${PREFIX}/probe" 2>/dev/null || touch "${PREFIX}/bin/probe" 2>/dev/null; then
    fail "read_only" "the prefix is writable"
else
    pass "read_only"
fi

# a second run on the existing prefix refuses --------------------------------------------------
before="$(cat "${PREFIX}/MAGIC_HOST_ENV")"
set +e
bash "$INSTALL" --prefix "$PREFIX" --micromamba "$MICROMAMBA" > second.log 2>&1
status=$?
set -e
if [ "$status" -eq 2 ] && grep -q 'already exists' second.log && [ "$(cat "${PREFIX}/MAGIC_HOST_ENV")" = "$before" ]; then
    pass "existing_prefix_refused"
else
    fail "existing_prefix_refused" "exit ${status}: $(cat second.log)"
fi

# a wrong Quarto tarball is refused before anything is written ---------------------------------
printf 'not a tarball\n' > /work/check/bad.tar.gz
set +e
bash "$INSTALL" --prefix /work/host/bad-tarball --micromamba "$MICROMAMBA" --quarto-tarball /work/check/bad.tar.gz > bad.log 2>&1
status=$?
set -e
if [ "$status" -eq 2 ] && grep -q 'sha256 mismatch' bad.log && [ -z "$(find /work/host -mindepth 1 -maxdepth 1 -name '*bad-tarball*')" ]; then
    pass "wrong_tarball_refused"
else
    fail "wrong_tarball_refused" "exit ${status}: $(cat bad.log)"
fi

# a failed installation leaves nothing behind --------------------------------------------------
cat > /work/check/failing-micromamba <<'SH'
#!/bin/sh
# Creates part of the prefix, then fails.
while [ "$#" -gt 0 ]; do
    if [ "$1" = "--prefix" ]; then mkdir -p "$2/bin" "$2/conda-meta"; echo partial > "$2/bin/partial"; fi
    shift
done
exit 1
SH
chmod +x /work/check/failing-micromamba
set +e
bash "$INSTALL" --prefix /work/host/failing --micromamba /work/check/failing-micromamba > failing.log 2>&1
status=$?
set -e
if [ "$status" -eq 1 ] && [ -z "$(find /work/host -mindepth 1 -maxdepth 1 ! -name "jupyterlab-${VERSION}")" ]; then
    pass "failed_install_cleaned_up"
else
    fail "failed_install_cleaned_up" "exit ${status}; left: $(ls -A /work/host)"
fi

if [ "$failures" -eq 0 ]; then
    echo "all checks passed"
    exit 0
fi
echo "${failures} check(s) failed"
exit 1
