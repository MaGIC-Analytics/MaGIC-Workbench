# Host environment for JupyterLab

The environment JupyterLab itself runs in on the cluster: a micromamba prefix with JupyterLab 4,
Jupytext and the standalone Quarto release, on shared storage, read-only. It holds no analytical
package (no NumPy, pandas, R or similar) and offers no kernel of its own: every notebook kernel
is a container kernel deployed for a pipeline release. Jupytext opens Quarto (`.qmd`) notebooks
in JupyterLab and calls Quarto to convert them.

| File | Content |
|---|---|
| `environment.yml` | the direct dependencies, each pinned, conda-forge only |
| `environment.lock.txt` | the solved environment: every package by URL and md5 (`@EXPLICIT`) |
| `VERSION` | the version of this environment (SemVer, no `v`) |
| `install.sh` | creates a prefix from the lock, adds Quarto, removes the host kernel |

Version 1.0.0 pins Python 3.13.18, JupyterLab 4.7.0 and Jupytext 1.19.8 (135 packages in the
lock; `ipykernel` comes in as a dependency of JupyterLab) and Quarto 1.11.9.

## Installing on shared storage

On a node with network access, with a micromamba binary:

```bash
bash host_env/install.sh \
    --prefix "<shared_root>/host/jupyterlab-$(cat host_env/VERSION)" \
    --micromamba /path/to/micromamba \
    --read-only
```

- `--prefix` must not exist; its parent must. One prefix per `VERSION`: an installed prefix is
  never changed, a new version goes beside it.
- `--quarto-tarball FILE` installs from a local copy of
  `quarto-1.11.9-linux-amd64.tar.gz` instead of downloading it. Either way the sha256 is checked
  against the value pinned in `install.sh`.
- `--read-only` ends with `chmod -R a+rX,a-w` on the prefix.
- Packages come from the lock with no solver; micromamba downloads them from conda-forge.

What the installer does:

1. `micromamba create --prefix <prefix> --file environment.lock.txt` (no solver).
2. Unpacks Quarto to `<prefix>/quarto` and links `<prefix>/bin/quarto` to it.
3. Removes `<prefix>/share/jupyter/kernels/python3` and writes
   `<prefix>/etc/jupyter/jupyter_config.json` with `KernelSpecManager.ensure_native_kernel =
   false`, so the host Python is never offered as a kernel (`jupyter kernelspec list` is empty).
4. Writes `<prefix>/etc/jupyter/jupyter_server_config.json` with
   `ContentsManager.notebook_metadata_filter =
   "-all,kernelspec,jupytext.text_representation.extension,jupytext.text_representation.format_name"`
   (Jupytext reads this setting only from that file, not from `jupyter_server_config.d/`; a
   `jupytext.toml` beside a notebook wins over it), and
   `<prefix>/share/jupyter/lab/settings/overrides.json` with
   `{"@jupyterlab/docmanager-extension:plugin": {"defaultViewers": {"quarto": "Jupytext Notebook"}}}`,
   so a `.qmd` file opens as a notebook by double-click (a user's own setting still wins). With
   the filter, a stage notebook in the published front-matter form (a `jupytext:
   text_representation:` block with `extension` and `format_name`, then the `kernelspec`
   block) is saved unchanged when it is opened and saved without an edit.
5. Writes `<prefix>/MAGIC_HOST_ENV` last: `version`, `lock_sha256` (of the lock it installed),
   `quarto_version`, `quarto_sha256`. A prefix without this file is not a finished installation.

It writes only to the prefix and to a temporary directory beside it
(`.<name>.install.XXXXXX`, removed on exit), which holds the micromamba root prefix, the package
cache, `HOME` and the Quarto download. A conda prefix cannot be moved after installation (entry
points and other files carry its absolute path), so the prefix is built at its final path; a run
that fails removes it again. Exit status: 0 installed, 1 installation failed (prefix removed),
2 usage or precondition error (nothing written).

To use it: `export PATH="<prefix>/bin:$PATH"`, then `jupyter lab`, `jupytext`, `quarto`.
`magic-lab` does this itself and adds the kernels of one pipeline release;
`magic-deploy-kernels` prints the installer command when the prefix of this checkout's
`VERSION` is missing under `<shared_root>/host/`.

## Test

```bash
bash tests/host_env/test_install.sh [--quarto-tarball FILE]
```

Runs the installer in a throwaway `mambaorg/micromamba:2.10.0-debian13-slim` container (as its
non-root user, with its own `micromamba`, the repository mounted read-only, the prefix on a
tmpfs) and checks: nothing written outside the prefix, the JupyterLab, Jupytext and Quarto
versions, no `python3` kernelspec and no kernel offered by a running server, the metadata
filter in `jupyter server --show-config` and the default-viewer file, and in a running server
that a `.qmd` in the published front-matter form is saved unchanged with no `jupytext.toml`
near it and that the Jupytext viewer is the default for `.qmd`, no analytical package
importable, a Jupytext round trip of a `.qmd` with a full `jupyter: kernelspec:` block,
the installed package set equal to the lock, the marker file, a read-only prefix, refusal of an
existing prefix and of a wrong Quarto tarball, and the cleanup of a failed installation.

## Regenerating the lock

The lock is solved from `environment.yml` in a throwaway container, never on the host:

```bash
docker run --rm --network host -u 0 \
    -v "$PWD/host_env/environment.yml:/mnt/env/environment.yml:ro" \
    --entrypoint /bin/bash mambaorg/micromamba:2.10.0-debian13-slim -c '
        micromamba create -y -p /opt/host --override-channels -c conda-forge -f /mnt/env/environment.yml >/dev/null &&
        micromamba env export -p /opt/host --explicit --md5' \
    > host_env/environment.lock.txt.new
mv host_env/environment.lock.txt.new host_env/environment.lock.txt
```

Check the result before committing: `grep -c '^https://' host_env/environment.lock.txt` for the
package count, and that no analytical package came in.

## Changing the environment

1. Change the pins in `environment.yml` (one exact version per direct dependency).
2. Regenerate the lock as above.
3. Bump `VERSION`: major for a JupyterLab major version, minor for any other package change,
   patch for an installer-only change. A new Quarto release is a change of
   `QUARTO_VERSION` and `QUARTO_SHA256` in `install.sh` (minor bump).
4. Run `tests/host_env/test_install.sh`.
5. Install the new version beside the old one; sessions move to it when the site configuration
   points at the new prefix.
