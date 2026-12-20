"""Recognize complete, literal declarations. Never import code from a snapshot."""
import ast
import configparser
from hashlib import sha256
import json
import re
import tomllib

from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet

from .snapshot_store import Entry, Snapshot, SnapshotError

VERSION = "v3.1"


def fingerprint(value):
    return sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def receipt(claim, proof, plan, method):
    return dict(version=VERSION, method=method,
                assertion=fingerprint([claim[k] for k in ("rubric", "statement", "scope")]),
                evidence=fingerprint(sorted((i["path"], i["sha256"], i["blob_oid"]) for i in proof)),
                policy=fingerprint([plan.get("goal"), plan.get("hard_constraints"), plan.get("semantic_review_rubrics"),
                                    next(((t["objective"], t["completion_criteria"], t["depends_on"])
                                          for t in plan.get("tasks", []) if t["task_id"] == claim.get("task_id")), None)]),
                dependencies=sorted({i["path"] for i in proof}))


def declarations(path, source):
    if path == "setup.py":
        for node in ast.parse(source).body:
            if not isinstance(node, ast.Expr) or not isinstance(node.value, ast.Call):
                continue
            call = node.value
            if ast.unparse(call.func) not in ("setup", "setuptools.setup"):
                continue
            for kw in call.keywords:
                if kw.arg in {"python_requires", "install_requires"}:
                    yield kw.arg, ast.literal_eval(kw.value), kw.lineno, kw.end_lineno
        return
    fields = {}
    if path == "pyproject.toml":
        doc = tomllib.loads(source)
        for section, key, name in [("build-system", "build-backend", "backend"),
                                   ("project", "requires-python", "python_requires"),
                                   ("project", "dependencies", "install_requires")]:
            table = doc.get(section, {})
            if isinstance(table, dict) and key in table:
                fields[section, key] = (name, table[key])
    elif path == "setup.cfg":
        config = configparser.ConfigParser(interpolation=None)
        config.read_string(source)
        for key in ("python_requires", "install_requires"):
            if config.has_option("options", key):
                value = config.get("options", key)
                fields["options", key] = (key, value.splitlines() if key == "install_requires" else value)
    section = ""
    for line, raw in enumerate(source.splitlines(), 1):
        if raw.lstrip().startswith("["):
            section = raw.split("#")[0].strip().strip("[]").strip()
        key = raw.partition("=")[0].strip()
        if (section, key) in fields:
            name, value = fields[section, key]
            if name == "install_requires" and isinstance(value, list):
                for item in value:
                    if not isinstance(item, str) or not item.strip():
                        continue
                    indexes = [i for i, text in enumerate(source.splitlines(), 1) if item in text]
                    if len(indexes) == 1:
                        yield name, [item], indexes[0], indexes[0]
            elif isinstance(value, str) and value in raw:
                yield name, value, line, line


def compare(path, source, start, end, statement):
    text = statement.strip().removesuffix(".").replace(chr(96), "")
    patterns = {
        "backend": r"(?:the )?(?:build[-_ ]backend|build-system\.build-backend)\s*(?:is |[:=]\s*)?([\w.:-]+)",
        "python_requires": r"(?:requires[-_ ]python|python_requires|python)\s*(?:is |:\s*)?([<>=~!,.*\d ]+)",
        "install_requires": r"(?:direct dependency|depends on)[: ]+(.+)",
    }
    matches = []
    try:
        for field, value, first, last in declarations(path, source):
            match = re.fullmatch(patterns[field], text, re.I)
            if not match or first < start or last > end:
                continue
            expected = match[1]
            if field == "backend":
                matches.append(expected == value)
            elif field == "python_requires":
                matches.append(SpecifierSet(expected) == SpecifierSet(value))
            elif isinstance(value, (tuple, list)):
                requested = Requirement(expected)
                for item in value:
                    dep = Requirement(item)
                    if dep.name.lower() == requested.name.lower() and dep.marker == requested.marker:
                        matches.append(dep == requested)
    except (SyntaxError, ValueError, TypeError, configparser.Error, RecursionError):
        return None
    return matches[0] if len(matches) == 1 else None


def check(snapshots, item, statement):
    if item["path"] not in {"setup.py", "pyproject.toml", "setup.cfg"}:
        return None
    snapshot = Snapshot(item["snapshot_id"], item["repo_identity"], item["commit_sha"])
    try:
        lines = snapshots.lines(snapshot, Entry(item["path"], item["blob_oid"], ""))
        return compare(item["path"], b"".join(lines).decode(), item["start_line"], item["end_line"], statement)
    except (SnapshotError, UnicodeError):
        return None
