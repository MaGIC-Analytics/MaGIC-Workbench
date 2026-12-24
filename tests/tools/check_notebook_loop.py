"""Workstation check of the notebook loop: open, run, save, edit and re-render stage notebooks
of a published run through a magic-lab session, then rebuild the report with magic-render.

Needs host Apptainer, a deployed release whose manifest lists 01_mock_py.qmd on a Python GPU
tier and 02_mock_r.qmd on an R tier, the host environment, and its Python to run this script
(the kernel websocket client is Tornado, which the host environment carries):

    <host prefix>/bin/python3 -I tests/tools/check_notebook_loop.py \\
        --site-env FILE --manifest magic_kernels.json --work DIR [--modules-dir DIR]

The report theme with its rebuild script comes from the magic-modules checkout (default:
beside this repository), copied into the run as secondary/notebooks/_magic_theme/.

WORK is emptied first and must lie below one of the site's bind roots. Steps:
  1. build a run from fixtures/published_run/ (the published layout: two stage notebooks, their
     parameter files, a toy bundle each, _quarto.yml, index.qmd, jupytext.toml), with the
     manifest in pipeline_info/ and a small .h5ad written by the Python tier image;
  2. magic-render the Python stage (its last cell returns an HTML table, so its freeze names
     two CDN scripts), then magic-render --assemble the R stage: the report holds HTML pages
     only, the Python page shows the table and embeds both libraries, no page names the CDN;
  3. start magic-lab --local on the run; for each stage notebook: open it through
     /api/contents/...?type=notebook, start its kernel through /api/sessions, run every code
     cell (no error, a PNG figure), check that the kernel's temporary folder lies in the
     session's TMPDIR and that its home directory is the session's home/<kernel name>, save
     with the metadata JupyterLab writes, and check the file is
     byte-identical; then edit one plot line, run the cell, save, and check that only that
     line changed;
  4. stop the session; magic-render the Python stage and magic-render --assemble the R stage;
     each report page shows the edited code and a new figure, every freeze hash matches, each
     stage has its (empty: the run has no shared file) record of shared files, the report holds
     HTML pages only and the notebooks folder no new visible entry;
  5. stale guard: an edit saved without magic-render makes magic-render --assemble on the other
     stage name the edited stage, exit 1, and leave the report untouched;
  6. self-containment guard: a remote image in a notebook's text makes magic-render --assemble
     exit 1 with the rebuild script's message naming the page and the reference and the tool's
     message that the report must not be shared; after the fix the rebuild succeeds.
One PASS/FAIL line per check; exit status 0 when all pass.
"""

import argparse
import asyncio
import base64
import datetime
import hashlib
import html as htmllib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

from tornado.httpclient import HTTPRequest
from tornado.websocket import websocket_connect

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
FIXTURE = os.path.join(HERE, "fixtures", "published_run")
THEME = os.path.join("modules", "magic", "quarto", "assemble", "assets", "theme")
REMOTE_FIGURE = "![A remote figure](https://remote.invalid/figure.png)"
sys.dont_write_bytecode = True
sys.path.insert(0, os.path.join(REPO, "kernels"))

import magic_workbench as mw  # noqa: E402

STAGES = {
    # stage file: (bundle folder, plot line before, plot line after)
    "01_mock_py.qmd": ("PRJ042.mock_py_gpu",
                       'ax.scatter(xy[:, 0], xy[:, 1], c=adata.obs["cluster"].cat.codes, s=12)',
                       'ax.scatter(xy[:, 0], xy[:, 1], c=adata.obs["cluster"].cat.codes, s=60)'),
    "02_mock_r.qmd": ("PRJ042.mock_r_anndata",
                      "ggplot(xy, aes(x, y, colour = cluster)) + geom_point(size = 1.5) + ggtitle(p$plot_title)",
                      "ggplot(xy, aes(x, y, colour = cluster)) + geom_point(size = 4) + ggtitle(p$plot_title)"),
}

MAKE_H5AD = r'''
import sys
import anndata
import numpy as np
import pandas as pd
rng = np.random.default_rng(42)
n = 60
cluster = np.repeat(["c0", "c1", "c2"], 20)
centers = {"c0": (0, 0), "c1": (4, 1), "c2": (1, 4)}
umap = np.array([centers[c] for c in cluster], dtype=float) + rng.normal(scale=0.6, size=(n, 2))
X = rng.poisson(2, size=(n, 10)).astype(np.float32)
obs = pd.DataFrame({"cluster": pd.Categorical(cluster)}, index=["cell%02d" % i for i in range(n)])
var = pd.DataFrame(index=["gene%d" % j for j in range(10)])
anndata.AnnData(X=X, obs=obs, var=var, obsm={"X_umap": umap}).write_h5ad(sys.argv[1])
'''

failures = []


def report(name, ok, detail=""):
    print("%s %s%s" % ("PASS" if ok else "FAIL", name, (": " + detail) if detail else ""), flush=True)
    if not ok:
        failures.append(name)


def md5(path):
    with open(path, "rb") as handle:
        return hashlib.md5(handle.read()).hexdigest()


def freeze_hash(notebooks, qmd):
    with open(os.path.join(notebooks, "_freeze", qmd[:-4], "execute-results", "html.json")) as handle:
        return json.load(handle)["hash"]


def page_images(path):
    with open(path) as handle:
        html = handle.read()
    return html, re.findall(r"data:image/png;base64,([A-Za-z0-9+/=]+)", html)


def html_text(html):
    """The text of a page: tags removed (highlighted code is split into spans), entities decoded."""
    return htmllib.unescape(re.sub(r"<[^>]+>", "", html))


class Context:
    def __init__(self, args):
        self.theme = os.path.join(os.path.abspath(args.modules_dir), THEME)
        if not os.path.isfile(os.path.join(self.theme, "rebuild_report.sh")):
            raise SystemExit("the report theme is missing: %s (this check needs the magic-modules checkout beside "
                             "this repository, or --modules-dir)" % self.theme)
        self.site_file = os.path.abspath(args.site_env)
        self.site = mw.load_site(self.site_file)
        self.document = mw.load_manifest(args.manifest)
        self.work = os.path.abspath(args.work)
        if os.path.isdir(self.work):
            shutil.rmtree(self.work)
        self.run = os.path.join(self.work, "run")
        self.notebooks = os.path.join(self.run, "secondary", "notebooks")
        self.report_dir = os.path.join(self.run, "secondary", "report")
        self.home = os.path.join(self.work, "home")
        self.tmp = os.path.join(self.work, "tmp")
        os.makedirs(self.home)
        os.makedirs(self.tmp)
        self.env = dict(os.environ, HOME=self.home, APPTAINER_HOME=self.home, TMPDIR=self.tmp)
        self.env.pop("APPTAINERENV_TMPDIR", None)
        self.env.pop("MAGIC_SITE_ENV", None)

    def tool(self, name, *args):
        return subprocess.run([os.path.join(REPO, "bin", name), "--site-env", self.site_file] + list(args),
                              env=self.env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              universal_newlines=True)

    def render(self, qmd, assemble=False):
        args = (["--assemble"] if assemble else []) + [os.path.join(self.notebooks, qmd)]
        result = self.tool("magic-render", *args)
        lines = [l for l in result.stdout.splitlines()
                 if l.startswith(("render ", "rebuild ", "rebuild_report:", "freeze ", "report ", "magic-render",
                                 "Output created"))]
        print("\n".join("  | " + l for l in lines))
        return result


def build_run(ctx):
    shutil.copytree(FIXTURE, ctx.run)
    # The report theme with its rebuild script comes from the magic-modules checkout, as a
    # pipeline run publishes it.
    shutil.copytree(ctx.theme, os.path.join(ctx.notebooks, "_magic_theme"))
    shutil.copy(os.path.join(ctx.site.release_dir(ctx.document["pipeline"], ctx.document["pipeline_version"]),
                             "magic_kernels.json"), os.path.join(ctx.run, "pipeline_info", "magic_kernels.json"))
    tier = next(t for t in ctx.document["tiers"] if t["language"] == "python")
    target = os.path.join(ctx.run, "secondary", STAGES["01_mock_py.qmd"][0], "data", "PRJ042.h5ad")
    os.makedirs(os.path.dirname(target))
    result = subprocess.run(
        ["apptainer", "exec", "--cleanenv", "--no-home", "--bind", ctx.work,
         ctx.site.image_path(tier["image"], tier["version"]), "python", "-c", MAKE_H5AD, target],
        env=dict(ctx.env, APPTAINERENV_CUPY_CACHE_DIR=os.path.join(ctx.tmp, ".cupy")), cwd=ctx.work,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
    other = os.path.join(ctx.run, "secondary", STAGES["02_mock_r.qmd"][0], "data", "PRJ042.h5ad")
    os.makedirs(os.path.dirname(other))
    if result.returncode == 0:
        shutil.copy(target, other)
    report("toy_checkpoint_written", result.returncode == 0, result.stdout[-500:] if result.returncode else target)


# --------------------------------------------------------------------------------------------
# A Jupyter server client that saves the way the JupyterLab notebook panel does
# --------------------------------------------------------------------------------------------

class Server:
    def __init__(self, port, token):
        self.base, self.token = "http://127.0.0.1:%d" % port, token

    def api(self, method, path, body=None, query=None):
        url = self.base + path + ("?" + urllib.parse.urlencode(query) if query else "")
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(url, data=data, method=method,
                                         headers={"Authorization": "token " + self.token,
                                                  "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=120) as response:
                raw = response.read()
                return response.status, json.loads(raw) if raw else None
        except urllib.error.HTTPError as err:
            return err.code, err.read().decode()

    def open_notebook(self, path):
        status, model = self.api("GET", "/api/contents/" + urllib.parse.quote(path),
                                 query={"type": "notebook", "content": "1"})
        if status != 200:
            raise RuntimeError("GET %s -> %s: %s" % (path, status, model))
        return model["content"]

    def save_notebook(self, path, notebook):
        status, model = self.api("PUT", "/api/contents/" + urllib.parse.quote(path),
                                 body={"type": "notebook", "format": "json", "content": notebook})
        if status not in (200, 201):
            raise RuntimeError("PUT %s -> %s: %s" % (path, status, model))


class Kernel:
    def __init__(self, server, path, kernel_name):
        self.server, self.path, self.kernel_name = server, path, kernel_name

    async def __aenter__(self):
        status, session = self.server.api("POST", "/api/sessions", body={
            "path": self.path, "type": "notebook", "name": os.path.basename(self.path),
            "kernel": {"name": self.kernel_name}})
        if status not in (200, 201):
            raise RuntimeError("POST /api/sessions -> %s: %s" % (status, session))
        self.session = session
        self.client_session = uuid.uuid4().hex
        url = "%s/api/kernels/%s/channels?session_id=%s" % (self.server.base.replace("http", "ws", 1),
                                                           session["kernel"]["id"], self.client_session)
        self.ws = await websocket_connect(HTTPRequest(url, headers={"Authorization": "token " + self.server.token}))
        self.kernel_info = (await self.request("kernel_info_request", {}))["reply"]["content"]
        return self

    async def __aexit__(self, *exc):
        self.ws.close()
        self.server.api("DELETE", "/api/sessions/" + self.session["id"])

    async def request(self, msg_type, content):
        header = {"msg_id": uuid.uuid4().hex, "msg_type": msg_type, "username": "magic-test",
                  "session": self.client_session, "version": "5.3",
                  "date": datetime.datetime.now(datetime.timezone.utc).isoformat()}
        await self.ws.write_message(json.dumps({"header": header, "parent_header": {}, "metadata": {},
                                                "content": content, "channel": "shell"}))
        outputs, reply, idle = [], None, False
        while reply is None or not idle:
            message = json.loads(await asyncio.wait_for(self.ws.read_message(), timeout=300))
            if message.get("parent_header", {}).get("msg_id") != header["msg_id"]:
                continue
            kind = message["header"]["msg_type"]
            if message["channel"] == "shell":
                reply = message
            elif kind == "status" and message["content"]["execution_state"] == "idle":
                idle = True
            elif kind == "stream":
                outputs.append({"output_type": "stream", "name": message["content"]["name"],
                                "text": message["content"]["text"]})
            elif kind in ("display_data", "execute_result"):
                output = {"output_type": kind, "data": message["content"]["data"],
                          "metadata": message["content"].get("metadata", {})}
                if kind == "execute_result":
                    output["execution_count"] = message["content"]["execution_count"]
                outputs.append(output)
            elif kind == "error":
                outputs.append({"output_type": "error", "ename": message["content"]["ename"],
                                "evalue": message["content"]["evalue"], "traceback": message["content"]["traceback"]})
        return {"reply": reply, "outputs": outputs}

    async def run_cell(self, cell):
        result = await self.request("execute_request", {
            "code": cell["source"], "silent": False, "store_history": True, "user_expressions": {},
            "allow_stdin": False, "stop_on_error": True})
        cell["outputs"] = result["outputs"]
        cell["execution_count"] = result["reply"]["content"].get("execution_count")
        return result["reply"]["content"]["status"]

    def frontend_metadata(self, notebook):
        # What the JupyterLab notebook panel writes when a kernel runs: the kernelspec's name,
        # display name and language, and the kernel's language_info.
        _, specs = self.server.api("GET", "/api/kernelspecs")
        spec = specs["kernelspecs"][self.kernel_name]["spec"]
        notebook["metadata"]["kernelspec"] = {"name": self.kernel_name, "display_name": spec["display_name"],
                                              "language": spec["language"]}
        notebook["metadata"]["language_info"] = self.kernel_info["language_info"]


def cell_source(cell):
    return cell["source"] if isinstance(cell["source"], str) else "".join(cell["source"])


async def notebook_loop(server, qmd, ctx):
    path = "secondary/notebooks/" + qmd
    file_path = os.path.join(ctx.notebooks, qmd)
    _, before_line, after_line = STAGES[qmd]
    original = md5(file_path)
    with open(file_path) as handle:
        original_lines = handle.read().splitlines()
    notebook = server.open_notebook(path)
    for cell in notebook["cells"]:
        cell["source"] = cell_source(cell)
    name = notebook["metadata"]["kernelspec"]["name"]
    display_name = notebook["metadata"]["kernelspec"]["display_name"]
    code = [c for c in notebook["cells"] if c["cell_type"] == "code"]
    report("%s_opens_as_notebook" % qmd, name == ctx.document["notebooks"][qmd] and len(code) == 3,
           "kernel %s, %d code cells" % (name, len(code)))
    async with Kernel(server, path, name) as kernel:
        statuses, images, errors = [], 0, []
        for cell in code:
            statuses.append(await kernel.run_cell(cell))
            for output in cell["outputs"]:
                if output["output_type"] == "error":
                    errors.append("%s: %s" % (output["ename"], output["evalue"]))
                if "image/png" in output.get("data", {}):
                    png = base64.b64decode(output["data"]["image/png"])
                    images += png[:8] == b"\x89PNG\r\n\x1a\n"
        report("%s_cells_run" % qmd, statuses == ["ok"] * 3 and not errors and images >= 1,
               "status %s, %d PNG figure(s)%s" % (statuses, images, ", errors: %s" % errors if errors else ""))
        # The kernel inherits the session's TMPDIR from the server, and launch.sh passes it in
        # (a request outside the notebook, so the notebook itself is not changed).
        probe = "import tempfile; print(tempfile.gettempdir())" if qmd.endswith("_py.qmd") else "cat(tempdir())"
        result = await kernel.request("execute_request", {
            "code": probe, "silent": False, "store_history": False, "user_expressions": {},
            "allow_stdin": False, "stop_on_error": True})
        tempdir = "".join(o.get("text", "") for o in result["outputs"] if o["output_type"] == "stream").strip()
        session_tmp = os.path.join(server.session, "tmp")
        report("%s_kernel_tempdir_in_session_TMPDIR" % qmd, (tempdir + "/").startswith(session_tmp + "/"),
               tempdir)
        # The same for the home directory: the session's home/<kernel name>, not the caller's.
        probe = "import os; print(os.path.expanduser('~'))" if qmd.endswith("_py.qmd") else 'cat(path.expand("~"))'
        result = await kernel.request("execute_request", {
            "code": probe, "silent": False, "store_history": False, "user_expressions": {},
            "allow_stdin": False, "stop_on_error": True})
        home = "".join(o.get("text", "") for o in result["outputs"] if o["output_type"] == "stream").strip()
        report("%s_kernel_home_in_session" % qmd, home == os.path.join(server.session, "home", name), home)
        # Save after the cells ran on the release kernel, with the kernelspec metadata JupyterLab
        # writes (the deployed display name): the file must equal the one before it was opened.
        kernel.frontend_metadata(notebook)
        report("%s_front_matter_display_name_is_kernel_display_name" % qmd,
               notebook["metadata"]["kernelspec"]["display_name"] == display_name,
               notebook["metadata"]["kernelspec"]["display_name"])
        server.save_notebook(path, notebook)
        report("%s_run_then_save_byte_identical" % qmd, md5(file_path) == original,
               "md5 before opening %s, after running and saving %s" % (original, md5(file_path)))
        target = [c for c in code if before_line in c["source"]]
        if len(target) != 1:
            report("%s_edit" % qmd, False, "plot line not found")
            return
        target[0]["source"] = target[0]["source"].replace(before_line, after_line)
        status = await kernel.run_cell(target[0])
        kernel.frontend_metadata(notebook)
        server.save_notebook(path, notebook)
    with open(file_path) as handle:
        edited_lines = handle.read().splitlines()
    changed = [(a, b) for a, b in zip(original_lines, edited_lines) if a != b]
    report("%s_edit_saved" % qmd, status == "ok" and len(original_lines) == len(edited_lines)
           and changed == [(before_line, after_line)], "%d line(s) changed" % len(changed))


def start_session(ctx):
    log_path = os.path.join(ctx.work, "lab.log")
    log = open(log_path, "w")
    process = subprocess.Popen([os.path.join(REPO, "bin", "magic-lab"), ctx.run, "--local",
                                "--site-env", ctx.site_file], env=ctx.env, stdout=log, stderr=subprocess.STDOUT)
    deadline, text = time.monotonic() + 120, ""
    while time.monotonic() < deadline and "Stop:" not in text and process.poll() is None:
        time.sleep(1)
        with open(log_path) as handle:
            text = handle.read()
    log.close()
    match = re.search(r"http://127\.0\.0\.1:(\d+)/lab\?token=([0-9a-f]+)", text)
    if not match:
        process.send_signal(signal.SIGTERM)
        process.wait(timeout=60)
        raise RuntimeError("magic-lab did not start: %s" % text[-1000:])
    server = Server(int(match.group(1)), match.group(2))
    server.session = re.search(r"^  session: +(\S+)$", text, re.M).group(1)
    return process, server


def freeze_text(notebooks, qmd):
    with open(os.path.join(notebooks, "_freeze", qmd[:-4], "execute-results", "html.json")) as handle:
        return handle.read()


def check_self_contained(ctx, label):
    """The pages the run's rebuild script wrote: HTML only, the Python page's table and its two
    libraries embedded, no CDN reference anywhere."""
    entries = sorted(os.listdir(ctx.report_dir))
    report("%s_report_holds_html_only" % label, entries == ["01_mock_py.html", "02_mock_r.html", "index.html"],
           str(entries))
    with open(os.path.join(ctx.report_dir, "01_mock_py.html")) as handle:
        python_page = handle.read()
    report("%s_python_page_shows_table" % label, '<table class="dataframe' in python_page
           and "cell00" in html_text(python_page))
    report("%s_python_page_embeds_requirejs_and_jquery" % label,
           "RequireJS 2.3.6" in python_page and "jQuery v3.5.1" in python_page)
    cdn = [name for name in entries if "cdn.jsdelivr.net" in open(os.path.join(ctx.report_dir, name)).read()]
    report("%s_no_page_names_the_cdn" % label, not cdn, str(cdn))
    report("%s_python_freeze_rewritten" % label, "cdn.jsdelivr.net" not in freeze_text(ctx.notebooks, "01_mock_py.qmd")
           and "_magic_theme/vendor/require.min.js" in freeze_text(ctx.notebooks, "01_mock_py.qmd"))
    for qmd in STAGES:
        report("%s_%s_freeze_hash_matches" % (label, qmd),
               freeze_hash(ctx.notebooks, qmd) == md5(os.path.join(ctx.notebooks, qmd)))
        # magic-render writes the stage's record of shared files; this run has none, so it is empty
        record = os.path.join(ctx.notebooks, "_freeze", qmd[:-4], "magic_shared.md5")
        report("%s_%s_shared_record_written" % (label, qmd), os.path.isfile(record) and os.path.getsize(record) == 0)


def check_report(ctx, before_images):
    for qmd, (_, before_line, after_line) in STAGES.items():
        page = os.path.join(ctx.report_dir, qmd[:-4] + ".html")
        html, images = page_images(page)
        text = html_text(html)
        report("%s_report_shows_edit" % qmd, after_line in text and before_line not in text, page)
        report("%s_report_figure_changed" % qmd, bool(images) and images != before_images[qmd],
               "%d figure(s)" % len(images))
    for qmd in STAGES:
        report("%s_freeze_hash_matches" % qmd, freeze_hash(ctx.notebooks, qmd) == md5(os.path.join(ctx.notebooks, qmd)))


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--site-env", required=True)
    parser.add_argument("--manifest", required=True)
    parser.add_argument("--work", required=True)
    parser.add_argument("--modules-dir", default=os.path.join(os.path.dirname(REPO), "magic-modules"),
                        help="the magic-modules checkout (default: beside this repository)")
    args = parser.parse_args()
    ctx = Context(args)

    build_run(ctx)
    visible = sorted(n for n in os.listdir(ctx.notebooks) if not n.startswith("."))
    first = ctx.render("01_mock_py.qmd")
    report("initial_render_python_stage", first.returncode == 0, first.stdout[-800:] if first.returncode else "")
    report("python_freeze_names_the_cdn_before_assembly", "cdn.jsdelivr.net" in freeze_text(ctx.notebooks, "01_mock_py.qmd"))
    second = ctx.render("02_mock_r.qmd", assemble=True)
    report("initial_render_r_stage_and_assemble", second.returncode == 0, second.stdout[-800:] if second.returncode else "")
    if failures:
        return 1
    check_self_contained(ctx, "initial")
    before_images = {qmd: page_images(os.path.join(ctx.report_dir, qmd[:-4] + ".html"))[1] for qmd in STAGES}
    for qmd in STAGES:
        report("%s_initial_freeze_hash_matches" % qmd,
               freeze_hash(ctx.notebooks, qmd) == md5(os.path.join(ctx.notebooks, qmd)))

    process, server = start_session(ctx)
    try:
        for qmd in STAGES:
            asyncio.run(notebook_loop(server, qmd, ctx))
    finally:
        process.send_signal(signal.SIGTERM)
        process.wait(timeout=60)

    stale_before = [q for q in STAGES if freeze_hash(ctx.notebooks, q) != md5(os.path.join(ctx.notebooks, q))]
    report("edited_stages_are_stale_before_render", stale_before == sorted(STAGES), str(stale_before))
    result = ctx.render("01_mock_py.qmd")
    report("render_edited_python_stage", result.returncode == 0, result.stdout[-800:] if result.returncode else "")
    # A single-file render brings the CDN tags back into the freeze until the next assembly;
    # neither state counts as stale.
    report("single_render_brings_cdn_tags_back", "cdn.jsdelivr.net" in freeze_text(ctx.notebooks, "01_mock_py.qmd")
           and freeze_hash(ctx.notebooks, "01_mock_py.qmd") == md5(os.path.join(ctx.notebooks, "01_mock_py.qmd")))
    result = ctx.render("02_mock_r.qmd", assemble=True)
    report("render_edited_r_stage_and_assemble", result.returncode == 0, result.stdout[-800:] if result.returncode else "")
    check_report(ctx, before_images)
    check_self_contained(ctx, "after_edit")
    now_visible = sorted(n for n in os.listdir(ctx.notebooks) if not n.startswith("."))
    report("no_new_visible_entry_in_notebooks", now_visible == sorted(visible + ["_freeze"]), str(now_visible))

    # Stale guard: an edit saved without magic-render blocks the report rebuild.
    report_state = {n: os.stat(os.path.join(ctx.report_dir, n)).st_mtime_ns for n in os.listdir(ctx.report_dir)}
    with open(os.path.join(ctx.notebooks, "02_mock_r.qmd"), "a") as handle:
        handle.write("\n```{r}\nnrow(xy)\n```\n")
    result = ctx.render("01_mock_py.qmd", assemble=True)
    print("\n".join("  | " + l for l in result.stdout.splitlines() if "02_mock_r" in l or "not rebuilt" in l))
    report("stale_guard_names_stage", result.returncode == 1 and "02_mock_r.qmd" in result.stdout
           and "render these stages first" in result.stdout, "exit %d" % result.returncode)
    after = {n: os.stat(os.path.join(ctx.report_dir, n)).st_mtime_ns for n in os.listdir(ctx.report_dir)}
    report("stale_guard_report_untouched", after == report_state)
    report("stale_guard_no_render_ran", "render 01_mock_py.qmd" not in result.stdout)

    # Self-containment guard: a remote image in a notebook's text makes the rebuild fail, and
    # the user is told that the report folder now holds pages that must not be shared.
    r_path = os.path.join(ctx.notebooks, "02_mock_r.qmd")
    with open(r_path) as handle:
        clean = handle.read()
    with open(r_path, "w") as handle:
        handle.write(clean.replace("## Extend this analysis", REMOTE_FIGURE + "\n\n## Extend this analysis", 1))
    result = ctx.render("02_mock_r.qmd")
    report("guard_planted_stage_renders", result.returncode == 0, result.stdout[-800:] if result.returncode else "")
    result = ctx.render("01_mock_py.qmd", assemble=True)
    print("\n".join("  | " + l for l in result.stdout.splitlines()
                    if l.startswith(("rebuild_report:", "magic-render:")) or "share" in l))
    report("guard_failure_exits_non_zero", result.returncode == 1, "exit %d" % result.returncode)
    report("guard_failure_names_page_and_reference",
           re.search(r"rebuild_report: page 02_mock_r\.html is not self-contained: .*remote\.invalid", result.stdout)
           is not None)
    report("guard_failure_says_report_must_not_be_shared",
           "do not share it until magic-render --assemble succeeds" in result.stdout)
    with open(r_path, "w") as handle:
        handle.write(clean)
    result = ctx.render("02_mock_r.qmd", assemble=True)
    report("guard_recovers_after_fix", result.returncode == 0, result.stdout[-800:] if result.returncode else "")
    check_self_contained(ctx, "recovered")

    if failures:
        print("%d check(s) failed: %s" % (len(failures), ", ".join(failures)))
        return 1
    print("all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
