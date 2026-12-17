"""The notebook loop on a run of the verification workflow, through a magic-lab session and
magic-render, with the release kernels deployed by magic-deploy-kernels.

Called by run_local.sh; runs with the host environment's Python (the kernel websocket client
is Tornado, which the host environment carries):

    <host prefix>/bin/python3 -I tests/end_to_end/notebook_session.py \\
        --site-env FILE --run RUN_DIR --work DIR [--expect-gpu]

RUN_DIR is the workflow's output folder (with pipeline_info/magic_kernels.json and
secondary/notebooks/); it and DIR must lie below one of the site's bind roots. DIR is emptied
first and holds the session's home, temporary files and log. Steps:
  1. start magic-lab --local on the run;
  2. for each stage notebook: open it through /api/contents/...?type=notebook, check its kernel
     and display name against the run's kernels file, start that kernel through /api/sessions
     and run every code cell (no error, at least one PNG figure), save with the metadata
     JupyterLab writes and check the file is byte-identical; with --expect-gpu, the Python
     kernel sees a CUDA device and compiles a CuPy kernel;
  3. in the Python notebook, change one plot line, run the cell, save: exactly that line changed;
  4. stop the session; magic-render --assemble the Python notebook: its report page shows the
     edited line and a new figure, every freeze hash equals the md5 of its notebook, the report
     holds HTML pages only, and the notebooks folder holds no new visible entry; the Python page
     shows its HTML tables with require.js and jQuery embedded, no page names the CDN, and the
     Python freeze entry (which named the CDN as the workflow published it) now names the
     scripts in _magic_theme/vendor/, its hash still the md5 of the notebook.
One PASS/FAIL line per check; exit status 0 when all pass.

The session client (Server, Kernel, start_session) and the file helpers (md5, freeze_hash,
freeze_text, page_images, html_text) are those of tests/tools/check_notebook_loop.py.
"""

import argparse
import asyncio
import base64
import os
import shutil
import signal
import subprocess
import sys
import types

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
sys.dont_write_bytecode = True
sys.path.insert(0, os.path.join(REPO, "tests", "tools"))

import check_notebook_loop as loop  # noqa: E402
import magic_workbench as mw  # noqa: E402  (on sys.path through check_notebook_loop)

EDIT = {
    "01_mock_py.qmd": ("    ax.scatter(xy[:, 0], xy[:, 1], s=8, label=name)",
                       "    ax.scatter(xy[:, 0], xy[:, 1], s=40, label=name)"),
}
GPU_PROBE = ("import cupy\n"
             "n = cupy.cuda.runtime.getDeviceCount()\n"
             "k = cupy.ElementwiseKernel('float32 x', 'float32 y', 'y = x + 1', 'magic_probe')\n"
             "print('MAGIC-GPU', n, float(k(cupy.zeros(4, dtype=cupy.float32)).sum()))\n")

failures = []


def report(name, ok, detail=""):
    print("%s %s%s" % ("PASS" if ok else "FAIL", name, (": " + detail) if detail else ""), flush=True)
    if not ok:
        failures.append(name)


async def notebook(server, ctx, qmd, expect_gpu):
    path = "secondary/notebooks/" + qmd
    file_path = os.path.join(ctx.notebooks, qmd)
    original = loop.md5(file_path)
    with open(file_path) as handle:
        original_lines = handle.read().splitlines()
    nb = server.open_notebook(path)
    for cell in nb["cells"]:
        cell["source"] = loop.cell_source(cell)
    tier = mw.tier_by_kernel_name(ctx.document, ctx.document["notebooks"][qmd])
    spec = nb["metadata"]["kernelspec"]
    report("%s_opens_on_its_tier_kernel" % qmd, spec["name"] == tier["kernel_name"] and spec["display_name"] == tier["display_name"],
           "%s (%s)" % (spec["name"], spec["display_name"]))
    code = [c for c in nb["cells"] if c["cell_type"] == "code"]
    async with loop.Kernel(server, path, spec["name"]) as kernel:
        statuses, images, errors = [], 0, []
        for cell in code:
            statuses.append(await kernel.run_cell(cell))
            for output in cell["outputs"]:
                if output["output_type"] == "error":
                    errors.append("%s: %s" % (output["ename"], output["evalue"]))
                if "image/png" in output.get("data", {}):
                    images += base64.b64decode(output["data"]["image/png"])[:8] == b"\x89PNG\r\n\x1a\n"
        report("%s_cells_run_on_release_kernel" % qmd, set(statuses) == {"ok"} and not errors and images >= 1,
               "%d code cells, status %s, %d PNG figure(s)%s" % (len(code), sorted(set(statuses)), images,
                                                                 ", errors: %s" % errors if errors else ""))
        if expect_gpu and tier["gpu"]:
            probe = await kernel.request("execute_request", {"code": GPU_PROBE, "silent": False, "store_history": False,
                                                             "user_expressions": {}, "allow_stdin": False,
                                                             "stop_on_error": True})
            text = "".join(o.get("text", "") for o in probe["outputs"] if o["output_type"] == "stream")
            words = text.split()
            ok = len(words) == 3 and words[0] == "MAGIC-GPU" and int(words[1]) >= 1 and words[2] == "4.0"
            report("%s_kernel_sees_gpu" % qmd, ok, text.strip() or str(probe["outputs"])[:300])
        kernel.frontend_metadata(nb)
        server.save_notebook(path, nb)
        report("%s_run_then_save_byte_identical" % qmd, loop.md5(file_path) == original,
               "md5 before %s, after running and saving %s" % (original, loop.md5(file_path)))
        if qmd not in EDIT:
            return
        before, after = EDIT[qmd]
        target = [c for c in code if before in c["source"].splitlines()]
        if len(target) != 1:
            report("%s_edit" % qmd, False, "plot line not found")
            return
        target[0]["source"] = target[0]["source"].replace(before, after)
        status = await kernel.run_cell(target[0])
        kernel.frontend_metadata(nb)
        server.save_notebook(path, nb)
    with open(file_path) as handle:
        edited_lines = handle.read().splitlines()
    changed = [(a, b) for a, b in zip(original_lines, edited_lines) if a != b]
    report("%s_edit_saved" % qmd, status == "ok" and len(original_lines) == len(edited_lines) and changed == [(before, after)],
           "%d line(s) changed" % len(changed))


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--site-env", required=True)
    parser.add_argument("--run", required=True)
    parser.add_argument("--work", required=True)
    parser.add_argument("--expect-gpu", action="store_true")
    args = parser.parse_args()

    work = os.path.abspath(args.work)
    if os.path.isdir(work):
        shutil.rmtree(work)
    home, tmp = os.path.join(work, "home"), os.path.join(work, "tmp")
    os.makedirs(home)
    os.makedirs(tmp)
    run = os.path.abspath(args.run)
    ctx = types.SimpleNamespace(
        work=work, run=run, site_file=os.path.abspath(args.site_env),
        notebooks=os.path.join(run, "secondary", "notebooks"), report_dir=os.path.join(run, "secondary", "report"),
        document=mw.load_manifest(os.path.join(run, "pipeline_info", "magic_kernels.json")),
        env=dict(os.environ, HOME=home, APPTAINER_HOME=home, TMPDIR=tmp, APPTAINERENV_TMPDIR=tmp))
    ctx.env.pop("MAGIC_SITE_ENV", None)
    stages = sorted(ctx.document["notebooks"])
    visible = sorted(n for n in os.listdir(ctx.notebooks) if not n.startswith("."))
    before_pages = {q: loop.page_images(os.path.join(ctx.report_dir, q[:-4] + ".html"))[1] for q in stages}
    # As the workflow published it, the Python freeze entry is the stage render's output: it
    # still names the CDN scripts Quarto records for HTML outputs (only the assembly's own copy
    # was rewritten).
    report("published_python_freeze_names_the_cdn", "cdn.jsdelivr.net" in loop.freeze_text(ctx.notebooks, "01_mock_py.qmd"))

    process, server = loop.start_session(ctx)
    print("session: http://127.0.0.1:%s (log %s)" % (server.base.rsplit(":", 1)[1], os.path.join(work, "lab.log")), flush=True)
    try:
        for qmd in stages:
            asyncio.run(notebook(server, ctx, qmd, args.expect_gpu))
    finally:
        process.send_signal(signal.SIGTERM)
        process.wait(timeout=60)

    qmd = sorted(EDIT)[0]
    before, after = EDIT[qmd]
    stale = [q for q in stages if loop.freeze_hash(ctx.notebooks, q) != loop.md5(os.path.join(ctx.notebooks, q))]
    report("edited_notebook_is_stale_before_render", stale == [qmd], str(stale))
    result = subprocess.run([os.path.join(REPO, "bin", "magic-render"), "--assemble", "--site-env", ctx.site_file,
                                  os.path.join(ctx.notebooks, qmd)], env=ctx.env, stdout=subprocess.PIPE,
                                 stderr=subprocess.STDOUT, universal_newlines=True)
    print("\n".join("  | " + line for line in result.stdout.splitlines()
                    if line.startswith(("render ", "assemble ", "freeze ", "report ", "magic-render", "Output created"))))
    report("magic_render_assemble", result.returncode == 0, result.stdout[-1500:] if result.returncode else "")

    html, images = loop.page_images(os.path.join(ctx.report_dir, qmd[:-4] + ".html"))
    text = loop.html_text(html)
    report("%s_report_page_shows_edit" % qmd, after.strip() in text and before.strip() not in text)
    report("%s_report_figure_changed" % qmd, bool(images) and images != before_pages[qmd], "%d figure(s)" % len(images))
    report("%s_report_page_shows_html_table" % qmd, '<table class="dataframe' in html and "cupy_kernel" in text)
    report("%s_report_page_embeds_requirejs_and_jquery" % qmd, "RequireJS 2.3.6" in html and "jQuery v3.5.1" in html)
    cdn = [n for n in sorted(os.listdir(ctx.report_dir)) if "cdn.jsdelivr.net" in open(os.path.join(ctx.report_dir, n)).read()]
    report("no_report_page_names_the_cdn", not cdn, str(cdn))
    freeze = loop.freeze_text(ctx.notebooks, qmd)
    report("%s_published_freeze_points_at_vendored_scripts" % qmd,
           "cdn.jsdelivr.net" not in freeze and "_magic_theme/vendor/require.min.js" in freeze
           and "_magic_theme/vendor/jquery.min.js" in freeze)
    for q in stages:
        report("%s_freeze_hash_matches" % q, loop.freeze_hash(ctx.notebooks, q) == loop.md5(os.path.join(ctx.notebooks, q)))
    entries = sorted(os.listdir(ctx.report_dir))
    report("report_holds_html_only", entries == sorted(["index.html"] + [q[:-4] + ".html" for q in stages]), str(entries))
    now_visible = sorted(n for n in os.listdir(ctx.notebooks) if not n.startswith("."))
    report("no_new_visible_entry_in_notebooks", now_visible == visible, str(now_visible))

    if failures:
        print("%d check(s) failed: %s" % (len(failures), ", ".join(failures)))
        return 1
    print("all notebook checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
