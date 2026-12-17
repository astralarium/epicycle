#!/usr/bin/env python3
"""Checks the form of source files a script judges reliably, as the conventions block's prose rule
and the kit's AGENTS.md set it, and prints one line per failure: `<path>:<line>: <what>`.

Checks, for Markdown: each line fits 100 columns, aside from front matter, a table row, a fenced
block's line, a usage line opening with `epc `, a line holding one word and the lines of
`skills/*/templates/`; front matter holds no indented line.
Checks, for Python: each import statement imports one name, Python held in a string aside; each
docstring line fits 100 columns; a docstring of a module under `lib/` is one line, a command
module's (`check.py`, `release.py`, `launcher.py`) then its Usage and Environment paragraphs alone.
Paths under `tests/fixtures/` are data and pass unread.

Usage: tests/source_form.py <path>...   (exit 0 when every path passes, 1 when any fails)

Environment: python3's standard library alone, Python 3.9 and later.
"""

import ast
import sys
from pathlib import Path

WIDTH = 100
COMMAND_MODULES = {"check.py", "release.py", "launcher.py"}


def is_data(path):
    parts = path.parts
    return any(a == "tests" and b == "fixtures" for a, b in zip(parts, parts[1:]))


def is_template(path):
    parts = path.parts
    return any(a == "skills" and c == "templates" for a, c in zip(parts, parts[2:]))


def exempt_line(line):
    """A line the width rule skips: a usage line opening with `epc ` or a line holding one word."""
    text = line.strip()
    return text.startswith("epc ") or len(text.split()) <= 1


def check_markdown(path, text):
    found = []
    lines = text.split("\n")
    front = 0
    if lines and lines[0].rstrip() == "---":
        front = next((n for n, line in enumerate(lines[1:], 2) if line.rstrip() == "---"), 0)
    for n, line in enumerate(lines[1:front - 1], 2) if front else ():
        if line[:1] in (" ", "\t"):
            found.append((n, "front matter field continued on an indented line"))
    fence = ""
    for n, line in enumerate(lines, 1):
        if front and n <= front or is_template(path):
            continue
        text = line.strip()
        if fence:
            if text.startswith(fence):
                fence = ""
            continue
        if text.startswith("```") or text.startswith("~~~"):
            fence = text[:3]
            continue
        if text.startswith("|") or exempt_line(line):
            continue
        if len(line) > WIDTH:
            found.append((n, f"line past {WIDTH} columns ({len(line)})"))
    return found


def docstring_of(node):
    """The docstring's expression statement of a module, class or function, else None."""
    body = getattr(node, "body", None)
    if body and isinstance(body[0], ast.Expr):
        value = body[0].value
        if isinstance(value, ast.Constant) and isinstance(value.value, str):
            return body[0]
    return None


def lib_module_problem(path, doc):
    """What a docstring of a `lib/` module breaks, else None."""
    paragraphs = [p for p in ast.get_docstring(doc, clean=True).split("\n\n")]
    first, rest = paragraphs[0], paragraphs[1:]
    if "\n" in first:
        return "module docstring runs past one line"
    if path.name not in COMMAND_MODULES:
        return "module docstring runs past one line" if rest else None
    if any(not p.startswith(("Usage:", "Environment:")) for p in rest if p.strip()):
        return "command module docstring holds more than its Usage and Environment"
    return None


def check_python(path, text):
    found = []
    try:
        tree = ast.parse(text, str(path))
    except SyntaxError as error:
        return [(error.lineno or 1, f"syntax error: {error.msg}")]
    lines = text.split("\n")
    in_lib = "lib" in path.parts[:-1]
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)) and len(node.names) > 1:
            found.append((node.lineno, "import statement imports more than one name"))
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            doc = docstring_of(node)
            if doc is None:
                continue
            for n in range(doc.lineno, doc.end_lineno + 1):
                line = lines[n - 1]
                if len(line) > WIDTH and not exempt_line(line):
                    found.append((n, f"docstring line past {WIDTH} columns ({len(line)})"))
            if isinstance(node, ast.Module) and in_lib:
                problem = lib_module_problem(path, node)
                if problem:
                    found.append((doc.lineno, problem))
    return found


def is_python(path, text):
    return path.suffix == ".py" or (not path.suffix and text.startswith("#!") and "python" in text.split("\n", 1)[0])


def check(path):
    if is_data(path):
        return []
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as error:
        return [(1, f"unreadable: {error}")]
    if path.suffix == ".md":
        return check_markdown(path, text)
    if is_python(path, text):
        return check_python(path, text)
    return []


def main(argv):
    if not argv:
        print("usage: tests/source_form.py <path>...", file=sys.stderr)
        return 2
    failed = False
    for name in argv:
        path = Path(name)
        for n, what in sorted(check(path)):
            print(f"{name}:{n}: {what}")
            failed = True
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
