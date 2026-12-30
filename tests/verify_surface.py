"""Inventory the development branch vs the approved base. No application imports or remote operations."""
import ast
from collections import Counter
import hashlib
import io
import json
from pathlib import Path
import re
import subprocess
import tarfile

ROOT = Path(__file__).resolve().parents[1]
BASE = "33eca36"
AREAS = ("src/", "scripts/", ".github/", "tests/", "config/")


def git(*args):
    return subprocess.check_output(["git", *args], cwd=ROOT)


def category(name):
    if name.endswith(".command") or name.startswith(AREAS[:3]):
        return "production"
    if name.startswith("tests/"):
        return "tests"
    if name.startswith("config/"):
        return "config"


def snapshot():
    data = git("archive", BASE, *AREAS, "*.command")
    with tarfile.open(fileobj=io.BytesIO(data)) as files:
        return {m.name: files.extractfile(m).read() for m in files if m.isfile() and category(m.name)}


def inspect(files):
    result = {}
    surface = set()
    sequences = Counter()
    branches = (ast.If, ast.IfExp, ast.For, ast.AsyncFor, ast.While, ast.ExceptHandler, ast.match_case)
    for name, body in sorted(files.items()):
        lines = body.splitlines()
        stripped = [line.strip() for line in lines if line.strip()]
        stats = {"category": category(name), "physical": len(lines), "nonblank": len(stripped),
                 "sha256": hashlib.sha256(body).hexdigest()}
        result[name] = stats
        if category(name) != "production":
            continue
        sequences.update(tuple(stripped[i:i+6]) for i in range(len(stripped)-5))
        if not name.endswith(".py"):
            surface.add("file " + name)
            continue
        tree = ast.parse(body, filename=name)
        stats["branch_nodes"] = sum(isinstance(node, branches) for node in ast.walk(tree))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in {"add_argument", "add_parser"}:
                for arg in node.args:
                    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                        surface.add(f"{name} {node.func.attr} {arg.value}")
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and re.fullmatch(r"/api/[-a-zA-Z0-9_/]+", node.value):
                surface.add(f"{name} {node.value}")
    totals = {}
    for area in ["production", "tests", "config"]:
        items = [v for v in result.values() if v["category"] == area]
        totals[area] = {"files":len(items), **{k:sum(v.get(k, 0) for v in items) for k in ("physical","nonblank","branch_nodes")}}
    totals["production"]["repeated_six_line_fraction"] = 1 - len(sequences)/sequences.total()
    return {"totals":totals, "files":result, "entrypoints":sorted(surface)}


def main():
    old = inspect(snapshot())
    names = git("ls-files", "--cached", "--others", "--exclude-standard", "-z").decode().split("\0")
    new = inspect({n:(ROOT/n).read_bytes() for n in names if category(n) and (ROOT/n).is_file()})
    missing = sorted(set(old["entrypoints"]) - set(new["entrypoints"]))
    removed = sorted(old["files"].keys() - new["files"].keys())
    print(json.dumps({"baseline":old, "candidate":new, "missing_literals":missing, "removed_files":removed},
                     ensure_ascii=False, indent=2))
    return int(bool(missing or removed))


if __name__ == "__main__":
    raise SystemExit(main())
