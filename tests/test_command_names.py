"""Each `epc` command and option the kit's texts and messages name is one epc accepts."""

from __future__ import annotations

import ast
import re
import sys
import unittest
from collections.abc import Iterator
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))
from epicycle import cli  # noqa: E402

# `--kit <version>` before the command is the launcher's.
SPAN = re.compile(r"`epc (?:--kit \S+ )?([^`]+)`")
# A string of code that is a command as a whole, to be quoted later: prose holds a `:` or a `;`.
BARE = re.compile(r"epc (?:--kit \S+ )?([^`:;]+)\Z")


def spans() -> Iterator[tuple[Path, str]]:
    """(file, the text after `epc`) of each command named in the Markdown files and templates a
    reader sees, and in the strings of lib/ and bin/epc."""
    folders = ("skills", "agents", "blocks", "docs", "lib")
    prose = [p for f in folders for p in (ROOT / f).rglob("*") if p.suffix in (".md", ".tmpl")]
    for path in sorted([*ROOT.glob("*.md"), *prose]):
        for span in SPAN.findall(path.read_text(encoding="utf-8")):
            yield path, span
    for path in [ROOT / "bin" / "epc", *sorted((ROOT / "lib").rglob("*.py"))]:
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.JoinedStr):
                parts = (v.value if isinstance(v, ast.Constant) else "<x>" for v in node.values)
                text = "".join(map(str, parts))
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                text = node.value
            else:
                continue
            bare = BARE.match(text)
            for span in SPAN.findall(text) + ([bare[1]] if bare else []):
                yield path, span


def unknown(span: str, parser: cli.Parser) -> list[str]:
    """The words of span, the text after `epc`, that name no command, group or option of parser.
    A `<…>` stands for any."""
    words = [w.strip("[]()") for w in span.split()]
    while words and parser.children and words[0] in parser.children:
        parser = parser.children[words.pop(0)]
    if parser.children and words and "<" not in words[0] and not words[0].startswith("-"):
        return words[:1]
    options = {option for action in parser._actions for option in action.option_strings}
    given = words[: words.index("--")] if "--" in words else words
    named = [o.partition("=")[0] for w in given for o in w.split("|") if o.startswith("-")]
    return [option for option in named if "<" not in option and option not in options]


class CommandNamesTest(unittest.TestCase):
    def test_each_epc_command_and_option_the_kit_names_is_one_epc_accepts(self) -> None:
        named = {(path.relative_to(ROOT), span) for path, span in spans()}
        self.assertGreater(len(named), 200)
        parser = cli.parser()
        for path, span in sorted(named):
            with self.subTest(file=str(path), span=span):
                self.assertEqual(unknown(span, parser), [])


if __name__ == "__main__":
    unittest.main()
