#!/usr/bin/env python3
"""Validate MaGIC kernel manifests (magic_kernels.json) against magic_kernels.schema.json.

Usage:
    python3 validate_kernels.py [--schema PATH] FILE [FILE ...]

Exit status: 0 every file valid, 1 at least one file invalid, 2 usage error, unreadable schema,
or a schema keyword this validator does not implement.

Output: one line per problem, "<file>: <rule code>: <JSON pointer>: <message>". The JSON
pointer follows RFC 6901; the empty pointer "" is the document root.

As a module: load_schema(), load_kernels(path), validate_document(document, schema) and
validate_file(path, schema) return or raise as documented on each function.

Standard library only; runs on Python 3.10 to 3.14.

The schema file is the single source of truth for K_SCHEMA. It is interpreted through this
subset of JSON Schema draft 2020-12; any other keyword is an exit-2 error:
    annotations : $schema, $id, $comment, title, description, $defs
    applicators : $ref (local "#/..." pointers only), allOf, anyOf, if, then, else,
                  properties, additionalProperties, propertyNames, items
    assertions  : type, enum, const, required, minItems, maxItems, minLength, maxLength,
                  pattern, minimum, maximum, exclusiveMinimum, exclusiveMaximum
Patterns are evaluated with Python's re module (ASCII mode) after rewriting each unescaped "$"
outside a character class to "\\Z", so that "$" means end of string as in ECMA-262 (Python's
"$" would also match before a final newline).

Rule codes:
    K_JSON      the file exists, is UTF-8 and strict JSON (no NaN/Infinity, no duplicate keys)
    K_SCHEMA    conforms to the schema file
    K_UNIQUE    every tiers[].kernel_name is unique
    K_NOTEBOOK  every notebooks value is the kernel_name of a tier
    K_ASSEMBLY  the assembly image is not also the image of a tier
    K_VERSION   kernel names carry no version; the image version lives only in the tier's
                "version" field:
                - a kernel_name neither contains its tier's version with "." written as "-"
                  (magic-x-1-0-0) nor ends in a dashed version such as "-1-0" or "-v2-1";
                - a display_name neither contains its tier's version nor any three-part dotted
                  number ("1.0.0", the "4.2.2" of "4.2.2-1"). Other numbers are allowed, so a
                  product name such as "Python 3" or "R 4.5" may appear. A notebook stores the
                  display name of the kernel it last ran on, so a version in it would change
                  every notebook at each image release.
"""

import argparse
import json
import math
import os
import re
import sys

DEFAULT_SCHEMA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "magic_kernels.schema.json")
REGISTRY = "ghcr.io/magic-analytics"
VERSION_SUFFIX = re.compile(r"-v?[0-9]+(-[0-9]+)+\Z", re.ASCII)
DOTTED_VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+", re.ASCII)
KERNEL_NAME = re.compile(r"[a-z][a-z0-9-]{0,63}\Z", re.ASCII)

ANNOTATION_KEYWORDS = {"$schema", "$id", "$comment", "title", "description"}
SUPPORTED_KEYWORDS = ANNOTATION_KEYWORDS | {
    "$defs", "$ref", "allOf", "anyOf", "if", "then", "else",
    "properties", "additionalProperties", "propertyNames", "items",
    "type", "enum", "const", "required", "minItems", "maxItems", "minLength", "maxLength",
    "pattern", "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum",
}
JSON_TYPES = {"object", "array", "string", "number", "integer", "boolean", "null"}


class SchemaError(Exception):
    """The schema file is unreadable or uses something this validator does not implement."""


class KernelsJSONError(Exception):
    """The kernels file is missing, not UTF-8, or not strict JSON."""


# --------------------------------------------------------------------------------------------
# JSON helpers
# --------------------------------------------------------------------------------------------

def pointer(parts):
    """RFC 6901 JSON pointer from a sequence of keys and indices."""
    return "".join("/" + str(p).replace("~", "~0").replace("/", "~1") for p in parts)


def _reject_constant(token):
    raise ValueError("non-standard JSON constant %s" % token)


def _no_duplicates(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError("duplicate object key %r" % key)
        obj[key] = value
    return obj


def strict_json_loads(text):
    """Parse JSON rejecting NaN/Infinity/-Infinity and duplicate keys."""
    return json.loads(text, parse_constant=_reject_constant, object_pairs_hook=_no_duplicates)


def is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def is_integer(value):
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return True
    return isinstance(value, float) and math.isfinite(value) and value.is_integer()


def json_type_matches(value, type_name):
    if type_name == "object":
        return isinstance(value, dict)
    if type_name == "array":
        return isinstance(value, list)
    if type_name == "string":
        return isinstance(value, str)
    if type_name == "number":
        return is_number(value)
    if type_name == "integer":
        return is_integer(value)
    if type_name == "boolean":
        return isinstance(value, bool)
    if type_name == "null":
        return value is None
    return False


def json_equal(a, b):
    """Equality in the JSON data model: true is not 1, 1 equals 1.0."""
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool) and a == b
    if is_number(a) and is_number(b):
        return a == b
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(json_equal(x, y) for x, y in zip(a, b))
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(json_equal(a[k], b[k]) for k in a)
    if a is None or b is None:
        return a is None and b is None
    return type(a) is type(b) and a == b


def ecma_pattern(pattern):
    """Rewrite unescaped "$" outside character classes to "\\Z"."""
    out = []
    i = 0
    in_class = False
    while i < len(pattern):
        ch = pattern[i]
        if ch == "\\" and i + 1 < len(pattern):
            out.append(pattern[i:i + 2])
            i += 2
            continue
        if in_class:
            if ch == "]":
                in_class = False
        elif ch == "[":
            in_class = True
        elif ch == "$":
            out.append(r"\Z")
            i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def describe(value):
    text = json.dumps(value, ensure_ascii=True)
    return text if len(text) <= 80 else text[:77] + "..."


# --------------------------------------------------------------------------------------------
# Schema interpreter
# --------------------------------------------------------------------------------------------

class Schema:
    def __init__(self, path):
        try:
            with open(path, "rb") as handle:
                self.root = strict_json_loads(handle.read().decode("utf-8"))
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            raise SchemaError("cannot read schema %s: %s" % (path, exc))
        self.path = path
        self._patterns = {}
        self._check(self.root, "#")

    def _check(self, node, where):
        if isinstance(node, bool):
            return
        if not isinstance(node, dict):
            raise SchemaError("schema node at %s is not an object or boolean" % where)
        unknown = sorted(set(node) - SUPPORTED_KEYWORDS)
        if unknown:
            raise SchemaError("unsupported schema keyword(s) %s at %s" % (", ".join(unknown), where))
        for key in ("properties", "$defs"):
            if key in node:
                if not isinstance(node[key], dict):
                    raise SchemaError("%s at %s must be an object" % (key, where))
                for name, sub in node[key].items():
                    self._check(sub, "%s/%s/%s" % (where, key, name))
        for key in ("additionalProperties", "propertyNames", "items", "if", "then", "else"):
            if key in node:
                self._check(node[key], "%s/%s" % (where, key))
        for key in ("allOf", "anyOf"):
            if key in node:
                if not isinstance(node[key], list) or not node[key]:
                    raise SchemaError("%s at %s must be a non-empty array" % (key, where))
                for index, sub in enumerate(node[key]):
                    self._check(sub, "%s/%s/%d" % (where, key, index))
        if "type" in node:
            types = node["type"] if isinstance(node["type"], list) else [node["type"]]
            for type_name in types:
                if type_name not in JSON_TYPES:
                    raise SchemaError("unknown type %r at %s" % (type_name, where))
        if "pattern" in node:
            try:
                self._compile(node["pattern"])
            except (re.error, TypeError) as exc:
                raise SchemaError("invalid pattern at %s: %s" % (where, exc))
        if "$ref" in node:
            self._resolve(node["$ref"], where)

    def _compile(self, pattern):
        if pattern not in self._patterns:
            self._patterns[pattern] = re.compile(ecma_pattern(pattern), re.ASCII)
        return self._patterns[pattern]

    def _resolve(self, ref, where="#"):
        if not isinstance(ref, str) or not ref.startswith("#"):
            raise SchemaError("only local $ref values are supported (%r at %s)" % (ref, where))
        node = self.root
        for raw in ref[1:].split("/")[1:]:
            key = raw.replace("~1", "/").replace("~0", "~")
            if not isinstance(node, dict) or key not in node:
                raise SchemaError("unresolvable $ref %r at %s" % (ref, where))
            node = node[key]
        return node

    def validate(self, instance):
        errors = []
        self._validate(self.root, instance, [], errors)
        return errors

    def is_valid(self, node, instance):
        errors = []
        self._validate(node, instance, [], errors)
        return not errors

    def _validate(self, node, value, path, errors):
        if node is True:
            return
        if node is False:
            errors.append((path, "no value is allowed here"))
            return
        if "$ref" in node:
            self._validate(self._resolve(node["$ref"]), value, path, errors)
        if "type" in node:
            types = node["type"] if isinstance(node["type"], list) else [node["type"]]
            if not any(json_type_matches(value, t) for t in types):
                errors.append((path, "expected type %s, got %s" % (" or ".join(types), describe(value))))
                return
        if "const" in node and not json_equal(value, node["const"]):
            errors.append((path, "must equal %s, got %s" % (json.dumps(node["const"]), describe(value))))
        if "enum" in node and not any(json_equal(value, option) for option in node["enum"]):
            allowed = ", ".join(json.dumps(option) for option in node["enum"])
            errors.append((path, "must be one of [%s], got %s" % (allowed, describe(value))))
        if isinstance(value, str):
            if "minLength" in node and len(value) < node["minLength"]:
                errors.append((path, "string shorter than %d characters" % node["minLength"]))
            if "maxLength" in node and len(value) > node["maxLength"]:
                errors.append((path, "string longer than %d characters" % node["maxLength"]))
            if "pattern" in node and not self._compile(node["pattern"]).search(value):
                errors.append((path, "%s does not match pattern %s" % (describe(value), node["pattern"])))
        if is_number(value):
            if "minimum" in node and value < node["minimum"]:
                errors.append((path, "%r is below the minimum %r" % (value, node["minimum"])))
            if "maximum" in node and value > node["maximum"]:
                errors.append((path, "%r is above the maximum %r" % (value, node["maximum"])))
            if "exclusiveMinimum" in node and value <= node["exclusiveMinimum"]:
                errors.append((path, "%r must be greater than %r" % (value, node["exclusiveMinimum"])))
            if "exclusiveMaximum" in node and value >= node["exclusiveMaximum"]:
                errors.append((path, "%r must be less than %r" % (value, node["exclusiveMaximum"])))
        if isinstance(value, list):
            if "minItems" in node and len(value) < node["minItems"]:
                errors.append((path, "array has fewer than %d items" % node["minItems"]))
            if "maxItems" in node and len(value) > node["maxItems"]:
                errors.append((path, "array has %d items, more than the maximum %d" % (len(value), node["maxItems"])))
            if "items" in node:
                for index, item in enumerate(value):
                    self._validate(node["items"], item, path + [index], errors)
        if isinstance(value, dict):
            for key in node.get("required", []):
                if key not in value:
                    errors.append((path + [key], "required property %r is missing" % key))
            properties = node.get("properties", {})
            for key, item in value.items():
                if "propertyNames" in node and not self.is_valid(node["propertyNames"], key):
                    errors.append((path + [key], "property name %s is not allowed (%s)"
                                   % (describe(key), _short(node["propertyNames"]))))
                if key in properties:
                    self._validate(properties[key], item, path + [key], errors)
                elif "additionalProperties" in node:
                    extra = node["additionalProperties"]
                    if extra is False:
                        errors.append((path + [key], "property %r is not allowed" % key))
                    else:
                        self._validate(extra, item, path + [key], errors)
        for sub in node.get("allOf", []):
            self._validate(sub, value, path, errors)
        if "anyOf" in node and not any(self.is_valid(sub, value) for sub in node["anyOf"]):
            errors.append((path, "%s matches none of the allowed alternatives" % describe(value)))
        if "if" in node:
            branch = "then" if self.is_valid(node["if"], value) else "else"
            if branch in node:
                self._validate(node[branch], value, path, errors)


def _short(node):
    if isinstance(node, dict) and "pattern" in node:
        return "pattern %s" % node["pattern"]
    return describe(node)


# --------------------------------------------------------------------------------------------
# Document rules
# --------------------------------------------------------------------------------------------

def load_schema(path=DEFAULT_SCHEMA):
    """Return a Schema; raise SchemaError when it is unreadable or unsupported."""
    return Schema(path)


def load_kernels(path):
    """Return the parsed kernels file; raise KernelsJSONError when it is not strict JSON."""
    try:
        with open(path, "rb") as handle:
            text = handle.read().decode("utf-8")
    except UnicodeDecodeError as exc:
        raise KernelsJSONError("not UTF-8: %s" % exc)
    except OSError as exc:
        raise KernelsJSONError("cannot read: %s" % (exc.strerror or exc))
    try:
        return strict_json_loads(text)
    except ValueError as exc:
        raise KernelsJSONError("not strict JSON: %s" % exc)


def _tiers(document):
    tiers = document.get("tiers") if isinstance(document, dict) else None
    if not isinstance(tiers, list):
        return []
    return [(i, t) for i, t in enumerate(tiers) if isinstance(t, dict)]


def check_unique(document, add):
    seen = {}
    for index, tier in _tiers(document):
        name = tier.get("kernel_name")
        if not isinstance(name, str):
            continue
        if name in seen:
            add("K_UNIQUE", ["tiers", index, "kernel_name"],
                "kernel_name %r repeats tiers/%d" % (name, seen[name]))
        else:
            seen[name] = index


def check_notebooks(document, add):
    # Applied only where the schema holds (a tiers list whose entries all carry a kernel_name,
    # a well-formed value), so that one mistake is not reported twice.
    tiers = document.get("tiers") if isinstance(document, dict) else None
    if not isinstance(tiers, list) or not tiers or not all(isinstance(t, dict) and isinstance(t.get("kernel_name"), str)
                                              for t in tiers):
        return
    names = {t["kernel_name"] for t in tiers}
    notebooks = document.get("notebooks")
    if not isinstance(notebooks, dict):
        return
    for notebook, kernel in notebooks.items():
        if isinstance(kernel, str) and KERNEL_NAME.match(kernel) and kernel not in names:
            add("K_NOTEBOOK", ["notebooks", notebook],
                "%r is not the kernel_name of any tier (tiers: %s)"
                % (kernel, ", ".join(sorted(names)) or "none"))


def check_assembly(document, add):
    assembly = document.get("assembly") if isinstance(document, dict) else None
    image = assembly.get("image") if isinstance(assembly, dict) else None
    if not isinstance(image, str):
        return
    for index, tier in _tiers(document):
        if tier.get("image") == image:
            add("K_ASSEMBLY", ["assembly", "image"],
                "assembly image %r is also the image of tiers/%d" % (image, index))


def check_kernel_versions(document, add):
    for index, tier in _tiers(document):
        name, version = tier.get("kernel_name"), tier.get("version")
        if not isinstance(name, str):
            continue
        where = ["tiers", index, "kernel_name"]
        if isinstance(version, str) and version and version.replace(".", "-") in name:
            add("K_VERSION", where, "kernel_name %r carries the tier version %s" % (name, version))
        elif VERSION_SUFFIX.search(name):
            add("K_VERSION", where, "kernel_name %r ends in a version" % name)


def check_display_versions(document, add):
    for index, tier in _tiers(document):
        display, version = tier.get("display_name"), tier.get("version")
        if not isinstance(display, str):
            continue
        where = ["tiers", index, "display_name"]
        if isinstance(version, str) and version and version in display:
            add("K_VERSION", where, "display_name %r carries the tier version %s" % (display, version))
        elif DOTTED_VERSION.search(display):
            add("K_VERSION", where, "display_name %r contains a version number %s"
                % (display, DOTTED_VERSION.search(display).group(0)))


def validate_document(document, schema):
    """Return a list of (rule code, pointer parts, message) for a parsed document."""
    problems = []

    def add(code, parts, message):
        problems.append((code, parts, message))

    for parts, message in schema.validate(document):
        add("K_SCHEMA", parts, message)
    check_unique(document, add)
    check_notebooks(document, add)
    check_assembly(document, add)
    check_kernel_versions(document, add)
    check_display_versions(document, add)
    return problems


def validate_file(path, schema):
    """Return a list of (rule code, pointer parts, message) for a kernels file."""
    try:
        document = load_kernels(path)
    except KernelsJSONError as exc:
        return [("K_JSON", [], str(exc))]
    return validate_document(document, schema)


def image_reference(image, version):
    """The container reference of an image of the manifest."""
    return "%s/%s:%s" % (REGISTRY, image, version)


def format_problem(path, problem):
    code, parts, message = problem
    return "%s: %s: %s: %s" % (path, code, pointer(parts), message)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Validate MaGIC kernel manifests (magic_kernels.json) against the schema.")
    parser.add_argument("--schema", default=DEFAULT_SCHEMA, help="schema file (default: %(default)s)")
    parser.add_argument("files", nargs="+", metavar="FILE")
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return 2 if exc.code else 0
    try:
        schema = load_schema(args.schema)
    except SchemaError as exc:
        print("validate_kernels: %s" % exc, file=sys.stderr)
        return 2
    valid = True
    for path in args.files:
        for problem in validate_file(path, schema):
            valid = False
            print(format_problem(path, problem))
    return 0 if valid else 1


if __name__ == "__main__":
    sys.exit(main())
