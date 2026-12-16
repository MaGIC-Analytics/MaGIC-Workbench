#!/usr/bin/env python3
"""Check that a pipeline's container references agree with its magic_kernels.json.

Usage:
    python3 check_parity.py KERNELS_JSON [--modules-dir DIR ...] [--config-flat FILE]
                            [--inspect FILE] [--stage-process NOTEBOOK=PROCESS ...]

    --modules-dir DIR     scan every main.nf below DIR for `container` directives (repeatable)
    --config-flat FILE    the output of `nextflow -c <config> config -flat [-profile ...]`
    --inspect FILE        the output of `nextflow inspect -format json [-profile ...]`
    --stage-process NOTEBOOK=PROCESS
                          a stage notebook of the manifest and the process that renders it
                          (repeatable)

At least one source (--modules-dir, --config-flat, --inspect) is required.

Exit status: 0 no findings, 1 at least one finding, 2 usage error or an unreadable input.
Output: one line per finding, "<code>: <message>", then one summary line.

Standard library only; runs on Python 3.10 to 3.14.

Images
    Only references to ghcr.io/magic-analytics/<image> are considered (an optional scheme such
    as oras:// or docker:// is ignored); images of other registries or organisations are not.
    The version of a reference is its tag; a reference with only a digest has the version
    "@sha256:<hex>", one with neither has the version "latest".

Sources
    directive scan  every `container` directive in every main.nf below each --modules-dir, in
                    the plain form (container "ghcr.io/...:tag") and in the conditional form
                    nf-core modules use (both branches are read). Comments are ignored. A
                    process in a branch that a parameter switches off is still scanned.
    flat config     `process.container` and `process.'withName:<selector>'.container` lines
                    (also withLabel and nested selectors) of `nextflow config -flat`. Overrides
                    of aliased processes are visible only here.
    inspect         the processes of `nextflow inspect -format json`. Nextflow lists every
                    process definition of every script the pipeline includes, called or not,
                    under its definition name (not its alias and not its fully qualified name),
                    with only those withName overrides applied whose selector matches that
                    definition name. The output order is not stable; it does not matter here.

Rules (codes)
    P_KERNELS     the kernels file fails validate_kernels.py (each problem is printed; no
                  other rule is applied)
    P_DRIFT       an image is seen at more than one version across all sources
    P_VERSION     a tier image or the assembly image is seen at a version the manifest does
                  not give it
    P_UNUSED      a tier or the assembly image is not seen at its manifest version in any
                  source
    P_NOTEBOOK    a --stage-process names a notebook that is not in the manifest
    P_STAGE       a stage process resolves to a container other than its notebook's tier
    P_UNRESOLVED  the container of a stage process cannot be determined from the sources

Process names and selectors
    PROCESS in --stage-process is the name Nextflow gives the task: the fully qualified name
    (WORKFLOW:SUB:NAME) for a process called inside a named workflow, the plain name for one
    called from the entry workflow. Its simple name is the part after the last ":".
    A withName selector matches PROCESS as Nextflow matches it: the selector is a regular
    expression that must match the whole fully qualified name or the whole simple name; a
    leading "!" negates it. So `STAGE_PY`, `.*:STAGE_PY` and `PIPE:STAGE_PY` all match
    `PIPE:STAGE_PY`, while `.*:STAGE_PY` does not match a plain `STAGE_PY`.
    An inspect entry or a scanned directive belongs to PROCESS when its process name equals
    the simple name of PROCESS. An alias (`include { STAGE as STAGE_PY }`) is therefore found
    only through a withName selector; a stage process should always have one.

Resolution of a stage process (the first step that yields a container decides)
    1. every withName container line whose selectors all match PROCESS; each must be the tier;
    2. when no withName line matches but a container line uses a withLabel selector, the
       process is unresolved (labels are not visible to this checker);
    3. the definition: the inspect entry and the scanned directives of the simple name; each
       must be the tier;
    4. a plain `process.container` line;
    otherwise P_UNRESOLVED.
"""

import argparse
import json
import os
import re
import sys
from collections import namedtuple

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import validate_kernels as vk  # noqa: E402

REFERENCE = re.compile(
    r"(?<![A-Za-z0-9.-])(?:[A-Za-z][A-Za-z0-9+.-]*://)?(?i:ghcr\.io/magic-analytics)/"
    r"([a-z0-9][a-z0-9._-]*)"
    r"(?::([A-Za-z0-9_][A-Za-z0-9_.-]{0,127}))?"
    r"(?:@(sha256:[0-9a-f]{64}))?"
)
DIRECTIVE = re.compile(r"^[ \t]*container\b", re.MULTILINE)
PROCESS_HEADER = re.compile(r"^[ \t]*process[ \t]+([A-Za-z_][A-Za-z0-9_]*)[ \t]*\{", re.MULTILINE)
FLAT_CONTAINER = re.compile(r"^process((?:\.(?:'[^']*'|\"[^\"]*\"|[A-Za-z_][A-Za-z0-9_]*))*)\.container[ \t]*=[ \t]*(.*?)[ \t]*$")
FLAT_SEGMENT = re.compile(r"\.('([^']*)'|\"([^\"]*)\"|[A-Za-z_][A-Za-z0-9_]*)")

# One container reference found in a source. For a directive without an organisation image,
# image is None and version holds the directive's text.
Sighting = namedtuple("Sighting", "image version source process")
# One container line of the flat config: selectors is a list of (kind, pattern) pairs.
FlatLine = namedtuple("FlatLine", "selectors value refs source")


class InputError(Exception):
    """An input file or directory is missing or cannot be parsed."""


# --------------------------------------------------------------------------------------------
# Container references
# --------------------------------------------------------------------------------------------

def references(text):
    """Return [(image, version)] for every organisation reference in text."""
    found = []
    for match in REFERENCE.finditer(text):
        image, tag, digest = match.groups()
        version = tag if tag else ("@" + digest if digest else "latest")
        found.append((image, version))
    return found


# --------------------------------------------------------------------------------------------
# Directive scan
# --------------------------------------------------------------------------------------------

def mask_groovy(text):
    """Return (code, in_string): comments blanked (newlines kept), and per character whether it
    lies inside a string literal (including code inside a GString's ${...})."""
    out = list(text)
    in_string = [False] * len(text)
    stack = []          # frames: 'sq', 'sq3', 'dq', 'dq3', or ['gcode', depth]
    i, n = 0, len(text)

    def top():
        return stack[-1] if stack else None

    while i < n:
        frame = top()
        inside = any(f in ("sq", "sq3", "dq", "dq3") for f in stack if isinstance(f, str))
        if frame is None or isinstance(frame, list):
            # code (top level or inside ${...})
            if text.startswith("//", i):
                j = text.find("\n", i)
                j = n if j < 0 else j
                for k in range(i, j):
                    out[k] = " "
                    in_string[k] = inside
                i = j
                continue
            if text.startswith("/*", i):
                j = text.find("*/", i + 2)
                j = n if j < 0 else j + 2
                for k in range(i, j):
                    if out[k] != "\n":
                        out[k] = " "
                    in_string[k] = inside
                i = j
                continue
            for quote, name in (("'''", "sq3"), ('"""', "dq3"), ("'", "sq"), ('"', "dq")):
                if text.startswith(quote, i):
                    for k in range(i, i + len(quote)):
                        in_string[k] = True
                    stack.append(name)
                    i += len(quote)
                    break
            else:
                in_string[i] = inside
                if isinstance(frame, list):
                    if text[i] == "{":
                        frame[1] += 1
                    elif text[i] == "}":
                        if frame[1] == 0:
                            stack.pop()
                        else:
                            frame[1] -= 1
                i += 1
            continue
        # inside a string literal
        in_string[i] = True
        if text[i] == "\\" and i + 1 < n:
            in_string[i + 1] = True
            i += 2
            continue
        closing = {"sq": "'", "sq3": "'''", "dq": '"', "dq3": '"""'}[frame]
        if text.startswith(closing, i):
            for k in range(i, i + len(closing)):
                in_string[k] = True
            stack.pop()
            i += len(closing)
            continue
        if frame in ("dq", "dq3") and text.startswith("${", i):
            in_string[i + 1] = True
            stack.append(["gcode", 0])
            i += 2
            continue
        i += 1
    return "".join(out), in_string


def statement_end(code, in_string, start):
    """Index just past the statement that starts at start (a newline outside any string and
    outside brackets ends it)."""
    depth = 0
    i = start
    while i < len(code):
        ch = code[i]
        if not in_string[i]:
            if ch in "([{":
                depth += 1
            elif ch in ")]}":
                depth -= 1
                if depth < 0:
                    return i
            elif ch == "\n" and depth <= 0:
                return i
        i += 1
    return i


def scan_directives(modules_dir):
    """Return ([Sighting], number of main.nf files, number of directives) for one directory."""
    if not os.path.isdir(modules_dir):
        raise InputError("--modules-dir %s is not a directory" % modules_dir)
    sightings = []
    files = directives = 0
    for root, dirs, names in os.walk(modules_dir):
        dirs.sort()
        if "main.nf" not in names:
            continue
        path = os.path.join(root, "main.nf")
        try:
            with open(path, "rb") as handle:
                text = handle.read().decode("utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise InputError("cannot read %s: %s" % (path, exc))
        files += 1
        code, in_string = mask_groovy(text)
        headers = [(m.start(), m.group(1)) for m in PROCESS_HEADER.finditer(code) if not in_string[m.start(1)]]
        for match in DIRECTIVE.finditer(code):
            keyword = match.end() - len("container")
            if in_string[keyword]:
                continue
            end = statement_end(code, in_string, match.end())
            statement = code[match.end():end]
            process = None
            for offset, name in headers:
                if offset < keyword:
                    process = name
            directives += 1
            line = text.count("\n", 0, keyword) + 1
            source = "%s:%d" % (path, line)
            refs = references(statement)
            if refs:
                for image, version in refs:
                    sightings.append(Sighting(image, version, source, process))
            else:
                sightings.append(Sighting(None, statement.strip(), source, process))
    return sightings, files, directives


# --------------------------------------------------------------------------------------------
# Flat config and inspect
# --------------------------------------------------------------------------------------------

def read_text(path, what):
    try:
        with open(path, "rb") as handle:
            return handle.read().decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise InputError("cannot read %s %s: %s" % (what, path, exc))


def parse_config_flat(path):
    """Return [FlatLine] for every process container line of a `config -flat` output."""
    lines = []
    for number, line in enumerate(read_text(path, "--config-flat").splitlines(), 1):
        match = FLAT_CONTAINER.match(line)
        if not match:
            continue
        selectors = []
        for seg in FLAT_SEGMENT.finditer(match.group(1)):
            name = seg.group(2) if seg.group(2) is not None else seg.group(3)
            if name is None:
                name = seg.group(1)
            kind, _, pattern = name.partition(":")
            if kind in ("withName", "withLabel") and pattern:
                selectors.append((kind, pattern))
            else:
                selectors.append(("other", name))
        value = match.group(2)
        lines.append(FlatLine(selectors, value, references(value), "%s:%d" % (path, number)))
    return lines


def parse_inspect(path):
    """Return {definition name: container string or None} from `inspect -format json`."""
    try:
        document = json.loads(read_text(path, "--inspect"))
    except ValueError as exc:
        raise InputError("--inspect %s is not JSON: %s" % (path, exc))
    processes = document.get("processes") if isinstance(document, dict) else None
    if not isinstance(processes, list):
        raise InputError("--inspect %s has no \"processes\" list" % path)
    entries = {}
    for entry in processes:
        if not isinstance(entry, dict) or not isinstance(entry.get("name"), str):
            raise InputError("--inspect %s has a process entry without a name" % path)
        container = entry.get("container")
        entries[entry["name"]] = container if isinstance(container, str) else None
    return entries


# --------------------------------------------------------------------------------------------
# Matching
# --------------------------------------------------------------------------------------------

def simple_name(process):
    return process.rsplit(":", 1)[-1]


def _matches_one(pattern, name):
    negate = pattern.startswith("!")
    if negate:
        pattern = pattern[1:]
    try:
        hit = re.fullmatch(pattern, name) is not None
    except re.error:
        hit = pattern == name
    return hit != negate


def selector_matches(pattern, process):
    """Nextflow withName semantics: the fully qualified name or the simple name matches."""
    return any(_matches_one(pattern, name) for name in {process, simple_name(process)})


# --------------------------------------------------------------------------------------------
# Rules
# --------------------------------------------------------------------------------------------

def _where(sightings, limit=4):
    parts = []
    for s in sightings[:limit]:
        parts.append("%s (%s)" % (s.source, s.process) if s.process else s.source)
    if len(sightings) > limit:
        parts.append("and %d more" % (len(sightings) - limit))
    return "; ".join(parts)


def _version_key(version):
    return [int(p) if p.isdigit() else p for p in re.split(r"[.-]", version)], version


def check(document, sightings, flat_lines, inspect_entries, directive_sightings, stage_map):
    """Return [(code, message)] for a valid kernels document and the collected sources."""
    by_image = {}
    for s in sightings:
        if s.image is not None:
            by_image.setdefault(s.image, {}).setdefault(s.version, []).append(s)
    findings = []
    findings += rule_drift(by_image)
    findings += rule_manifest_versions(document, by_image)
    findings += rule_stages(document, stage_map, flat_lines, inspect_entries, directive_sightings)
    return findings


def rule_drift(by_image):
    """P_DRIFT: an image seen at more than one version."""
    findings = []
    for image in sorted(by_image):
        versions = by_image[image]
        if len(versions) > 1:
            detail = " vs ".join("%s [%s]" % (v, _where(versions[v])) for v in sorted(versions, key=_version_key))
            findings.append(("P_DRIFT", "%s/%s is seen at %d versions: %s"
                             % (vk.REGISTRY, image, len(versions), detail)))
    return findings


def rule_manifest_versions(document, by_image):
    """P_VERSION and P_UNUSED: tiers and the assembly image are seen at their versions only."""
    findings = []
    expected = {}
    for index, tier in enumerate(document["tiers"]):
        expected.setdefault(tier["image"], []).append(("tiers/%d" % index, tier["version"]))
    expected.setdefault(document["assembly"]["image"], []).append(("assembly", document["assembly"]["version"]))
    for image in sorted(expected):
        listed = {version for _, version in expected[image]}
        seen = by_image.get(image, {})
        for version in sorted(seen, key=_version_key):
            if version not in listed:
                findings.append(("P_VERSION", "%s/%s:%s is not the manifest version (%s) [%s]"
                                 % (vk.REGISTRY, image, version, ", ".join(sorted(listed)), _where(seen[version]))))
        for where, version in expected[image]:
            if version not in seen:
                findings.append(("P_UNUSED", "%s %s is not used by any source"
                                 % (where, vk.image_reference(image, version))))
    return findings


def rule_stages(document, stage_map, flat_lines, inspect_entries, directive_sightings):
    """P_NOTEBOOK, P_UNRESOLVED and P_STAGE: each stage process renders in its notebook's tier."""
    findings = []
    tiers_by_kernel = {t["kernel_name"]: t for t in document["tiers"]}
    for notebook, process in stage_map:
        if notebook not in document["notebooks"]:
            findings.append(("P_NOTEBOOK", "--stage-process %s=%s: %s is not a notebook of the manifest (%s)"
                             % (notebook, process, notebook, ", ".join(sorted(document["notebooks"])) or "none")))
            continue
        tier = tiers_by_kernel[document["notebooks"][notebook]]
        want = (tier["image"], tier["version"])
        candidates, how = resolve(process, flat_lines, inspect_entries, directive_sightings)
        if not candidates:
            findings.append(("P_UNRESOLVED", "%s (%s): %s" % (process, notebook, how)))
            continue
        for image, version, source in candidates:
            if (image, version) != want:
                got = vk.image_reference(image, version) if image else (version or "no container")
                findings.append(("P_STAGE", "%s renders %s in %s (%s), not in its tier %s"
                                 % (process, notebook, got, source, vk.image_reference(*want))))
    return findings


def resolve(process, flat_lines, inspect_entries, directive_sightings):
    """Return ([(image, version, source)], how) for the container of a stage process."""
    named = [line for line in flat_lines
             if line.selectors and all(kind == "withName" for kind, _ in line.selectors)
             and all(selector_matches(pattern, process) for _, pattern in line.selectors)]
    if named:
        return _from_flat(named), "withName"
    if any(kind != "withName" for line in flat_lines for kind, _ in line.selectors):
        return [], ("no withName container selector matches it and the flat config sets containers "
                    "through other selectors (withLabel); give it a withName container")
    name = simple_name(process)
    candidates = []
    if inspect_entries is not None and name in inspect_entries:
        container = inspect_entries[name]
        refs = references(container or "")
        if refs:
            candidates += [(image, version, "inspect %s" % name) for image, version in refs]
        else:
            candidates.append((None, container, "inspect %s" % name))
    for s in directive_sightings:
        if s.process == name:
            candidates.append((s.image, s.version, s.source))
    if candidates:
        return candidates, "definition"
    plain = [line for line in flat_lines if not line.selectors]
    if plain:
        return _from_flat(plain), "process.container"
    return [], ("no withName selector, inspect entry, container directive or process.container "
                "gives its container")


def _from_flat(lines):
    out = []
    for line in lines:
        if line.refs:
            out += [(image, version, line.source) for image, version in line.refs]
        else:
            out.append((None, line.value, line.source))
    return out


# --------------------------------------------------------------------------------------------
# Command line
# --------------------------------------------------------------------------------------------

def parse_stage(value):
    notebook, sep, process = value.partition("=")
    if not sep or not notebook or not process:
        raise argparse.ArgumentTypeError("expected NOTEBOOK=PROCESS, got %r" % value)
    return notebook, process


def run(args):
    """Return (exit status, [output line])."""
    try:
        schema = vk.load_schema()
    except vk.SchemaError as exc:
        return 2, ["check_parity: %s" % exc]
    try:
        document = vk.load_kernels(args.kernels)
    except vk.KernelsJSONError as exc:
        return 2, ["check_parity: kernels file %s: %s" % (args.kernels, exc)]
    problems = vk.validate_document(document, schema)
    if problems:
        lines = ["P_KERNELS: %s" % vk.format_problem(args.kernels, p) for p in problems]
        return 1, lines + ["check_parity: %d finding(s); the kernels file is invalid, no parity rule was applied"
                           % len(lines)]
    sightings, directive_sightings = [], []
    files = directives = 0
    flat_lines, inspect_entries = [], None
    try:
        for directory in args.modules_dir:
            found, nfiles, ndirectives = scan_directives(directory)
            directive_sightings += found
            files += nfiles
            directives += ndirectives
        if args.config_flat:
            flat_lines = parse_config_flat(args.config_flat)
        if args.inspect:
            inspect_entries = parse_inspect(args.inspect)
    except InputError as exc:
        return 2, ["check_parity: %s" % exc]
    sightings += directive_sightings
    for line in flat_lines:
        label = ",".join("%s:%s" % sel for sel in line.selectors) or "process.container"
        for image, version in line.refs:
            sightings.append(Sighting(image, version, line.source, label))
    for name, container in sorted((inspect_entries or {}).items()):
        for image, version in references(container or ""):
            sightings.append(Sighting(image, version, args.inspect, name))
    findings = check(document, sightings, flat_lines, inspect_entries, directive_sightings, args.stage_process)
    lines = ["%s: %s" % finding for finding in findings]
    sources = "%d directive(s) in %d main.nf file(s), %d flat config container line(s), %s" % (
        directives, files, len(flat_lines),
        "%d inspect process(es)" % len(inspect_entries) if inspect_entries is not None else "no inspect output")
    if findings:
        lines.append("check_parity: %d finding(s) (%s)" % (len(findings), sources))
        return 1, lines
    lines.append("check_parity: no findings (%s)" % sources)
    return 0, lines


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Check a pipeline's container references against its magic_kernels.json.")
    parser.add_argument("kernels", metavar="KERNELS_JSON")
    parser.add_argument("--modules-dir", action="append", default=[], metavar="DIR")
    parser.add_argument("--config-flat", metavar="FILE")
    parser.add_argument("--inspect", metavar="FILE")
    parser.add_argument("--stage-process", action="append", default=[], type=parse_stage,
                        metavar="NOTEBOOK=PROCESS")
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return 2 if exc.code else 0
    if not (args.modules_dir or args.config_flat or args.inspect):
        print("check_parity: give at least one of --modules-dir, --config-flat, --inspect", file=sys.stderr)
        return 2
    status, lines = run(args)
    stream = sys.stderr if status == 2 else sys.stdout
    for line in lines:
        print(line, file=stream)
    return status


if __name__ == "__main__":
    sys.exit(main())
