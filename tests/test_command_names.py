"""Each `epc` command and option the kit's texts and messages name is one epc accepts."""

from __future__ import annotations

import ast
import re
import unittest
from collections.abc import Iterator
from pathlib import Path

from kit import ROOT

from epicycle import cli

SPAN = re.compile(r"`epc ([^`]+)`")
# A fenced block of Markdown, and in it a line that opens with `epc `, up to a comment.
FENCE = re.compile(r"^ *(```+|~~~+).*?\n(.*?)^ *\1", re.M | re.S)
LINE = re.compile(r"^ *epc (.*?)(?:\s#.*)?$", re.M)
# A string of code that is a command as a whole, to be quoted later: prose holds a `:` or a `;`.
BARE = re.compile(r"epc ([^`:;]+)\Z")


def markdown_spans(text: str) -> list[str]:
    """The text after `epc` of each command the Markdown names, in a code span or a fenced block."""
    fenced = [line for block in FENCE.finditer(text) for line in LINE.findall(block[2])]
    return SPAN.findall(text) + fenced


def spans() -> Iterator[tuple[Path, str]]:
    """(file, the text after `epc`) of each command named in the Markdown files and templates a
    reader sees, and in the strings of lib/ and bin/epc."""
    folders = ("skills", "agents", "lib")
    prose = [p for f in folders for p in (ROOT / f).rglob("*") if p.suffix in (".md", ".tmpl")]
    for path in sorted([*ROOT.glob("*.md"), *prose]):
        for span in markdown_spans(path.read_text(encoding="utf-8")):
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
    if words == ["--version"]:
        return []
    while words and parser.children and words[0] in parser.children:
        parser = parser.children[words.pop(0)]
    if parser.children and words and not words[0].startswith("-"):
        if "<" not in words[0]:
            return words[:1]
        rest = " ".join(words[1:])
        return min((unknown(rest, child) for child in parser.children.values()), key=len)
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

    def test_a_command_in_a_fenced_block_that_epc_does_not_know_is_found(self) -> None:
        text = "Run:\n\n  ```sh\n  epc task finish   # epc nope\n  epc task nope\n  ```\n"
        parser = cli.parser()
        found = [word for span in markdown_spans(text) for word in unknown(span, parser)]
        self.assertEqual(found, ["nope"])
        self.assertEqual(len(markdown_spans(text)), 2)

    def test_a_placeholder_for_a_command_stands_for_one_that_has_the_options(self) -> None:
        parser = cli.parser()
        self.assertEqual(unknown("<x> view <n> [--body | --json]", parser), [])
        self.assertEqual(unknown("<x> view <n> --nope", parser), ["--nope"])
