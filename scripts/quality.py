"""Repository quality gate for StockVault.

Counts honest source lines, checks visible copy rules, compiles Python,
parses JavaScript syntax through Node when available, and reports the
largest modules so growth stays reviewable instead of padded.
"""

import ast
import os
import re
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SOURCE_SUFFIXES = {
    ".py", ".js", ".html", ".css", ".md", ".yml", ".yaml", ".json",
    ".toml", ".txt",
}
SKIP_DIRS = {".git", "__pycache__", "node_modules", ".venv", "venv"}
VISIBLE_SUFFIXES = {".md", ".html"}
DASH_PATTERN = re.compile(r"[–—]")


def iter_files():
    for folder, dirs, files in os.walk(ROOT):
        dirs[:] = [name for name in dirs if name not in SKIP_DIRS]
        for name in sorted(files):
            path = os.path.join(folder, name)
            suffix = os.path.splitext(name)[1].lower()
            if suffix in SOURCE_SUFFIXES or name in ("Dockerfile", "LICENSE"):
                yield path


def count_lines(path):
    with open(path, "r", encoding="utf-8", errors="replace") as handle:
        return sum(1 for _ in handle)


def python_problems(path):
    with open(path, "r", encoding="utf-8") as handle:
        source = handle.read()
    try:
        tree = ast.parse(source, filename=path)
    except SyntaxError as error:
        return ["%s syntax error %s" % (path, error)]
    problems = []
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef):
            length = (node.end_lineno or node.lineno) - node.lineno + 1
            limit = 320 if node.name == "handle" else 220
            if length > limit:
                problems.append(
                    "%s function %s is %d lines" % (path, node.name, length)
                )
    return problems


def visible_copy_problems(path):
    if os.path.splitext(path)[1].lower() not in VISIBLE_SUFFIXES:
        return []
    problems = []
    with open(path, "r", encoding="utf-8", errors="replace") as handle:
        for number, line in enumerate(handle, start=1):
            if DASH_PATTERN.search(line):
                problems.append(
                    "%s:%d contains a long dash in visible copy" % (path, number)
                )
    return problems


def javascript_problems(paths):
    node = None
    for candidate in ("node", "nodejs"):
        try:
            result = subprocess.run(
                [candidate, "--version"],
                capture_output=True,
                text=True,
                timeout=5,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if result.returncode == 0:
            node = candidate
            break
    if not node:
        return []
    problems = []
    for path in paths:
        if not path.endswith(".js"):
            continue
        result = subprocess.run(
            [node, "--check", path],
            capture_output=True,
            text=True,
            timeout=20,
        )
        if result.returncode != 0:
            problems.append(path + " javascript syntax failed")
    return problems


def main():
    files = list(iter_files())
    counts = [(count_lines(path), os.path.relpath(path, ROOT)) for path in files]
    total = sum(count for count, _ in counts)
    code_total = sum(
        count for count, name in counts
        if name.endswith((".py", ".js", ".html", ".css"))
    )
    test_total = sum(
        count for count, name in counts if name.startswith("tests/")
    )
    docs_total = sum(
        count for count, name in counts
        if name.endswith(".md") or name.startswith("docs/")
    )
    problems = []
    for path in files:
        if path.endswith(".py"):
            problems.extend(python_problems(path))
        problems.extend(visible_copy_problems(path))
    problems.extend(javascript_problems(files))

    print("StockVault quality report")
    print("total source lines", total)
    print("code lines", code_total)
    print("test lines", test_total)
    print("docs lines", docs_total)
    print("files", len(files))
    print("largest files")
    for count, name in sorted(counts, reverse=True)[:20]:
        print("%6d %s" % (count, name))
    if problems:
        print("problems")
        for problem in problems:
            print("-", problem)
        return 1
    print("quality gate passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
