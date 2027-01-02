"""lib/epicycle/privacy.py: the matcher of private terms and the scan of commits."""

from __future__ import annotations

import os
import subprocess
import tempfile
import tracemalloc
import unittest
from collections.abc import Callable
from collections.abc import Iterable
from collections.abc import Iterator
from collections.abc import Mapping
from pathlib import Path
from unittest import mock

from kit import ENV

from epicycle import layout
from epicycle import privacy

# (term of the list, texts it is found in, texts it is not)
TERMS = [
    (
        "eternal-moon",
        [
            "Eternal-Moon",
            "ETERNAL-MOON!",
            "my-eternal-moon-fork",
            "eternal-moon/app",
            "eternal-moon_2",
        ],
        [
            "eternal-moons",
            "preeternal-moon",
            "eternal-moon2",
            "eternal-moon\u00e9",
            "eternal_moon",
            "eternal moon",
            "EternalMoon",
            "eternal--moon",
        ],
    ),
    ("@acme", ["to user@acme."], ["@acmes", "acme"]),
    (
        "acme co",
        ["Acme \t co", "acme\nco", "acme \r\n  co", "// acme\n// co", "> acme\n> co", "acme\n* co"],
        ["acme\n\nco", "acme\n>\n> co", "acme, co", "acme x\nco", "acmeco"],
    ),
    ("c#", ["in C#.", "c#x"], ["abc#"]),
    ("/home/dev", ["HOME=/home/dev/x"], ["/home/devon"]),
    ("Stra\u00dfe", ["STRA\u1e9eE"], ["STRASSE"]),
    ("al\u0130", ["AL\u0130", "ali"], ["AL\u0130CE"]),
    ("xi", ["X\u0130"], ["X\u0130Z"]),
    ("j", ["J"], ["\u01f0"]),
    ("Caf\u00e9", ["CAFE\u0301"], ["cafe"]),
]


class MatcherTest(unittest.TestCase):
    def test_a_term_is_found_as_written_as_a_whole_word_in_any_case(self) -> None:
        for text, matched, left in TERMS:
            held = [privacy.term(text)]
            for line in matched + left:
                with self.subTest(term=text, line=line):
                    self.assertEqual(bool(privacy.found(held, line)), line in matched)

    def test_the_list_holds_a_term_a_line_with_comments_left_out(self) -> None:
        cases: list[tuple[str, str, list[str]]] = [
            ("a comment line", "# globex\n  # more\n\n", []),
            ("a comment after a term", "acme  # the client\ninitech\t#2\r\n", ["acme", "initech"]),
            ("a term holding #", "c#\nf# # the language\n", ["c#", "f#"]),
            ("a path", "/home/dev\n", ["/home/dev"]),
            ("a byte order mark", "\ufeffacme\n", ["acme"]),
        ]
        with tempfile.TemporaryDirectory() as folder:
            self.assertEqual((privacy.listed(None), privacy.listed(Path(folder))), ([], []))
            (Path(folder) / ".epicycle").mkdir()
            for name, text, terms in cases:
                with self.subTest(name):
                    (Path(folder) / privacy.LIST).write_bytes(text.encode())
                    held = privacy.listed(Path(folder))
                    self.assertEqual([term.text for term in held], terms)


# A commit's signature, which only the stub of gpg reads.
SIGNATURE = "gpgsig -----BEGIN PGP SIGNATURE-----\n \n stub\n -----END PGP SIGNATURE-----\n"


class ScanTest(unittest.TestCase):
    def setUp(self) -> None:
        patch = mock.patch.dict(os.environ, ENV, clear=True)
        patch.start()
        self.addCleanup(patch.stop)
        folder = tempfile.TemporaryDirectory(prefix="epicycle-privacy.")
        self.addCleanup(folder.cleanup)
        ws = Path(folder.name).resolve() / "ws"
        self.repo = ws / "main" / "app"
        self.repo.mkdir(parents=True)
        (ws / ".epicycle").mkdir()
        (ws / "epicycle.json").write_text('{"repos": {"app": {}}}')
        self.list = ws / privacy.LIST
        self.list.write_text("acme\n")
        self.git("init", "-q", "-b", "main")
        self.commit("chore: start", {"old.txt": "acme\nkeep\n", "both.txt": "one\n"})
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")

    def git(self, *args: str) -> str:
        run = subprocess.run(
            ["git", *args], cwd=self.repo, check=True, capture_output=True, text=True
        )
        return run.stdout.strip()

    def commit(self, message: str, files: dict[str, str]) -> str:
        for name, text in files.items():
            (self.repo / name).write_text(text)
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", message)
        return self.git("rev-parse", "--short=12", "HEAD")

    def scan(self) -> list[str]:
        return privacy.scan(self.repo, ["HEAD"])

    def test_a_scan_reads_messages_added_lines_and_added_paths(self) -> None:
        cases: list[tuple[str, str, dict[str, str], str | None]] = [
            ("a message", "feat: x\n\nfor Acme", {}, "the message of {}"),
            ("an added line", "feat: x", {"new file.txt": "ok\n++ acme\n"}, "new file.txt:2 in {}"),
            ("a path in braces", "feat: x", {"{id}.txt": "acme\n"}, "{{id}}.txt:1 in {}"),
            ("a removed line", "feat: x", {"old.txt": "keep\n"}, None),
            ("an added path", "feat: x", {"acme.txt": ""}, "the file name 'acme.txt' in {}"),
            (
                "an added path past a read",
                "feat: x",
                {**{f"{n:0200}": "" for n in range(400)}, "z-acme": ""},
                "the file name 'z-acme' in {}",
            ),
            ("a binary file", "feat: x", {"blob": "\0\nacme\n"}, None),
            ("a late NUL", "feat: x", {"blob": "acme\n" + "x" * 70000 + "\0\n"}, None),
            (
                "a line longer than a read",
                "feat: x",
                {"long.txt": "x " * 70000 + "acme\n"},
                "long.txt:1 in {}",
            ),
            (
                "a text file marked binary",
                "feat: x",
                {".gitattributes": "*.lock -diff\n", "a.lock": "acme\n"},
                "a.lock:1 in {}",
            ),
        ]
        for name, message, files, place in cases:
            with self.subTest(name):
                commit = self.commit(message, files)
                found = self.scan()
                if place is None:
                    self.assertEqual(found, [])
                else:
                    self.assertEqual(len(found), 1, found)
                    self.assertTrue(found[0].startswith(place.format(commit)), found)
                    self.assertIn("'acme'", found[0])
                self.git("reset", "-q", "--hard", "origin/main")

    def first(self) -> str:
        return self.commit("feat: x", {"new.txt": "acme\n"})

    def added(self, name: str = "new.txt") -> str:
        (self.repo / name).parent.mkdir(exist_ok=True)
        return self.commit("feat: x", {name: "acme\n"})

    def message(self) -> str:
        return self.commit("feat: for acme", {})

    def signed(self) -> str:
        stub = self.repo / ".git" / "stub-gpg"
        stub.write_text("#!/bin/sh\necho 'gpg: stub' >&2\n")
        stub.chmod(0o755)
        self.git("config", "gpg.program", str(stub))
        tree, parent = self.git("rev-parse", "HEAD^{tree}", "HEAD").split()
        who = "test <test@example.invalid> 1 +0000"
        (self.repo / ".git" / "made").write_text(
            f"tree {tree}\nparent {parent}\nauthor {who}\ncommitter {who}\n{SIGNATURE}\nfor acme\n"
        )
        made = self.git("hash-object", "-t", "commit", "-w", ".git/made")
        self.git("reset", "-q", "--hard", made)
        return made[:12]

    def converted(self) -> str:
        (self.repo / ".git" / "info" / "attributes").write_text("*.txt diff=none\n")
        return self.added()

    def renamed(self) -> str:
        self.git("mv", "old.txt", "new.txt")
        return self.commit("refactor: x", {})

    def moved_submodule(self) -> str:
        kept = self.repo
        self.repo = kept / "sub"
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main")
        self.commit("chore: start", {"file.txt": "one\n"})
        self.repo = kept
        self.commit("chore: add the submodule", {})
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        self.repo = kept / "sub"
        self.commit("feat: x", {"file.txt": "acme\n"})
        self.repo = kept
        return self.commit("chore: move the submodule", {})

    def replaced(self) -> str:
        commit = self.message()
        tree = self.git("rev-parse", "HEAD^{tree}")
        clean = self.git("commit-tree", tree, "-p", "HEAD~", "-m", "feat: x")
        self.git("replace", commit, clean)
        return commit

    def gitlink(self) -> str:
        head = self.git("rev-parse", "HEAD")
        self.git("update-index", "--add", "--cacheinfo", f"160000,{head},acme")
        self.git("commit", "-q", "-m", "feat: x")
        return self.git("rev-parse", "--short=12", "HEAD")

    def seen_from_a_subfolder(self) -> str:
        commit = self.added()
        self.repo = self.repo / "sub"
        self.repo.mkdir()
        return commit

    def grafted(self) -> str:
        commit = self.message()
        self.commit("feat: y", {})
        head, base = self.git("rev-parse", "HEAD", "HEAD~2").split()
        (self.repo / ".git" / "info" / "grafts").write_text(f"{head} {base}\n")
        return commit

    def after_a_blank_line(self) -> str:
        self.commit("chore: blank", {"new.txt": "\n"})
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        return self.commit("feat: x", {"new.txt": "\nacme\n"})

    def merged(self, sides: int = 1) -> str:
        """A merge that adds a line to a file, of sides whose own lines origin has."""
        names = [f"side{side}" for side in range(sides)]
        for name in names:
            self.git("switch", "-q", "-c", name, "main")
            # A NUL in a parent's line, which the merge does not add.
            self.commit("feat: side", {f"{name}.txt": "acme \0\n" if name == "side0" else "acme\n"})
            self.git("update-ref", f"refs/remotes/origin/{name}", "HEAD")
            self.git("switch", "-q", "main")
        self.commit("feat: main", {"main.txt": "main\n"})
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        self.git("merge", "-q", "--no-ff", "--no-commit", *names)
        with (self.repo / "side0.txt").open("a") as file:
            file.write("acme\n")
        return self.commit("merge", {})

    def merged_as_binary(self, sides: int = 1) -> str:
        (self.repo / ".git" / "info" / "attributes").write_text("*.txt -diff\n")
        return self.merged(sides)

    def test_a_scan_reads_a_commit_whole_under_each_git_setting(self) -> None:
        # The term of two words makes the scan read the lines beside a change.
        self.list.write_text("acme\nacme co\n")
        line, message = "new.txt:1 in {}", "the message of {}"
        # (setting, its value or None where unset, the commit, the places found in it)
        rows: list[tuple[str, str | None, Callable[[], str], list[str]]] = [
            ("color.ui", "always", self.added, [line]),
            ("diff.suppressBlankEmpty", "true", self.after_a_blank_line, ["new.txt:2 in {}"]),
            ("log.showRoot", "false", self.first, [line]),
            ("log.showSignature", "true", self.signed, [message]),
            ("diff.none.textconv", "true", self.converted, [line]),
            ("diff.noprefix", "true", lambda: self.added("b/new.txt"), ["b/" + line]),
            ("i18n.logOutputEncoding", "UTF-16", self.message, [message]),
            ("diff.renames", "false", self.renamed, []),
            ("diff.submodule", "diff", self.moved_submodule, []),
            (
                "core.quotePath",
                None,
                lambda: self.added("caf\u00e9.txt"),
                ["caf\u00e9.txt:1 in {}"],
            ),
            ("a replace ref", None, self.replaced, [message]),
            ("diff.ignoreSubmodules", "all", self.gitlink, ["the file name 'acme' in {}"]),
            ("diff.relative", "true", self.seen_from_a_subfolder, [line]),
            ("a graft", None, self.grafted, [message]),
            ("i18n.commitEncoding", "UTF-16", lambda: self.commit("feat: acme!", {}), [message]),
            ("merge attribute", None, self.merged_as_binary, ["side0.txt:2 in {}"]),
            ("three parents", None, lambda: self.merged_as_binary(2), ["side0.txt:2 in {}"]),
        ]
        for number, (setting, value, make, places) in enumerate(rows):
            with self.subTest(setting):
                self.repo = self.list.parent.parent / "main" / f"row{number}"
                self.repo.mkdir()
                self.git("init", "-q", "-b", "main")
                if make != self.first:
                    self.commit("chore: start", {"old.txt": "acme\n"})
                    self.git("update-ref", "refs/remotes/origin/main", "HEAD")
                if value is not None:
                    self.git("config", setting, value)
                commit = make()
                found = [found.partition(" has the private term ")[0] for found in self.scan()]
                self.assertEqual(found, [place.format(commit) for place in places])

    def test_a_scan_reads_a_merge_in_a_shallow_and_in_a_partial_clone(self) -> None:
        commit = self.merged()
        self.git("config", "uploadpack.allowFilter", "true")
        ws = self.list.parents[1]
        for option in ("--depth=2", "--filter=blob:none"):
            with self.subTest(option):
                clone = ws / option.strip("-").partition("=")[0]
                self.git("clone", "-q", option, f"file://{self.repo}", str(clone))
                found = privacy.scan(clone, ["HEAD"], workspace=ws, remotes=[])
                own = [line for line in found if commit in line]
                self.assertEqual([line.split()[0] for line in own], ["side0.txt:2"])

    def test_a_scan_reads_the_new_path_of_a_renamed_file(self) -> None:
        self.git("mv", "old.txt", "acme.txt")
        commit = self.commit("refactor: x", {})
        (found,) = self.scan()
        self.assertTrue(found.startswith(f"the file name 'acme.txt' in {commit}"), found)

    def test_a_scan_reads_the_names_and_emails_of_author_and_committer(self) -> None:
        for role in ("author", "committer"):
            for field, value in (("NAME", "Acme Bot"), ("EMAIL", "jo@acme.example")):
                with self.subTest(role=role, field=field):
                    with mock.patch.dict(os.environ, {f"GIT_{role.upper()}_{field}": value}):
                        commit = self.commit("feat: x", {})
                    (found,) = self.scan()
                    self.assertTrue(found.startswith(f"the {role} of {commit}"), found)
                    self.assertIn("`git config user.name` and `user.email`", found)
                    self.git("reset", "-q", "--hard", "origin/main")

    def test_a_scan_reads_the_lines_and_paths_a_merge_adds_itself(self) -> None:
        self.git("switch", "-q", "-c", "side")
        self.commit("feat: side", {"both.txt": "side\n", "acme.txt": "acme\n"})
        self.git("update-ref", "refs/remotes/origin/side", "HEAD")
        self.git("switch", "-q", "main")
        self.commit("feat: main", {"both.txt": "main\n"})
        subprocess.run(["git", "merge", "-q", "side"], cwd=self.repo, capture_output=True)
        self.commit("merge", {"both.txt": "main\nside\n"})
        self.assertEqual(self.scan(), [])
        self.git("reset", "-q", "--hard", "HEAD~")
        subprocess.run(["git", "merge", "-q", "side"], cwd=self.repo, capture_output=True)
        files = {"both.txt": "main\nacme\n", "own-acme": "", 'say "hi".txt': "acme\n"}
        commit = self.commit("merge", files)
        found = self.scan()
        self.assertEqual(len(found), 3, found)
        # git quotes this name in the patch's header.
        self.assertIn(f'"say \\"hi\\".txt":1 in {commit}', "\n".join(found))
        self.assertTrue(found[0].startswith(f"the file name 'own-acme' in {commit}"), found)
        self.assertTrue(found[1].startswith(f"both.txt:2 in {commit}"), found)

    def test_a_scan_reads_a_term_over_the_lines_beside_a_change(self) -> None:
        self.list.write_text("acme co\nacme co and sons\nbob bob\n")
        self.enterContext(mock.patch.dict(os.environ, {"GIT_DIFF_OPTS": "-u0"}))
        # (name, the file before the commit, after it, the line the term is found at or None)
        cases: list[tuple[str, str, str, int | None]] = [
            ("an added line below", "for acme\nx\n", "for acme\nco\n", 1),
            ("an added line above", "x\nco\n", "for acme\nco\n", 1),
            ("three lines above", "acme\nco\nand\nx\n", "acme\nco\nand\nsons\n", 1),
            ("a blank line between", "x\n\nco\n", "acme\n\nco\n", None),
            ("a blank line removed", "acme\n\nco\n", "acme\nco\n", 1),
            ("inside a comment", "# for acme\n# x\n", "# for acme\n# co\n", 1),
            ("over itself", "bob\nbob\nx\n", "bob\nbob\nbob\n", 2),
            ("a removal between", "a\nfor acme\n(see)\nco\n", "a\nfor acme\nco\n", 2),
            ("unchanged lines alone", "acme\nco\nx\ny\n", "acme\nco\nx\nz\n", None),
            ("below a removed line", "x\nacme\nco\n", "acme\nco\n", None),
            ("beside a removed line", "acme\nco\nx\n", "acme\nco\n", None),
            (
                "a later one after an unchanged one",
                "acme\nco\nacme\nx\n",
                "acme\nco\nacme\nco\n",
                3,
            ),
            (
                "a second hunk",
                "a\nb\nc\nd\ne\nf\ng\nh\nacme\nx\n",
                "z\nb\nc\nd\ne\nf\ng\nh\nacme\nco\n",
                9,
            ),
            ("no newline at the end", "acme\nx", "acme\nco", 1),
            ("a newline added at the end", "acme\nco", "acme\nco\nx\n", 1),
        ]
        for name, before, after, line in cases:
            with self.subTest(name):
                self.commit("chore: before", {"new.txt": before})
                self.git("update-ref", "refs/remotes/origin/main", "HEAD")
                commit = self.commit("feat: x", {"new.txt": after})
                found = [found.partition(" has ")[0] for found in self.scan()]
                self.assertEqual(found, [] if line is None else [f"new.txt:{line} in {commit}"])

    def test_a_scan_reads_a_term_that_only_a_merge_puts_together(self) -> None:
        self.list.write_text("acme co\n")
        # (name, the file before, on each side, in the merge, the line found or None)
        cases: list[tuple[str, str, str, str, str, int | None]] = [
            ("a word from each side", "a\nb\n", "acme\nb\n", "a\nco\n", "acme\nco\n", 1),
            (
                "a removal of its own",
                "acme\nx\nco\n",
                "acme\nx\nco\n1\n",
                "0\nacme\nx\nco\n",
                "0\nacme\nco\n1\n",
                2,
            ),
            (
                "a removal of one side",
                "acme\nx\nco\n1\n2\n3\n",
                "acme\nco\n1\n2\n3\n",
                "acme\nx\nco\n1\n2\n4\n",
                "acme\nco\n1\n2\n4\n",
                None,
            ),
        ]
        for number, (name, base, side, main, merge, line) in enumerate(cases):
            with self.subTest(name):
                file = f"{number}.txt"
                self.commit("chore: base", {file: base})
                self.git("switch", "-q", "-c", f"side{number}")
                self.commit("feat: side", {file: side})
                self.git("update-ref", f"refs/remotes/origin/side{number}", "HEAD")
                self.git("switch", "-q", "main")
                self.commit("feat: main", {file: main})
                self.git("update-ref", "refs/remotes/origin/main", "HEAD")
                run = ["git", "merge", "-q", "--no-ff", "--no-commit", f"side{number}"]
                subprocess.run(run, cwd=self.repo, capture_output=True)
                commit = self.commit("merge", {file: merge})
                found = [found.partition(" has ")[0] for found in self.scan()]
                self.assertEqual(found, [] if line is None else [f"{file}:{line} in {commit}"])

    def test_a_scan_reads_as_latin_1_too_what_is_not_utf_8(self) -> None:
        self.list.write_text("z\u00f6rblatt\nqu\u00fcx\n", encoding="utf-8")
        latin = "Z\u00f6rblatt\n".encode("latin-1")
        (self.repo / "doc.txt").write_bytes(latin)
        (self.repo / "mixed.txt").write_bytes("Qu\u00fcx\n".encode() + latin)
        (self.repo / ".git" / "made").write_bytes(b"feat: x\n\n" + latin)
        self.git("add", "-A")
        self.git("commit", "-q", "-F", ".git/made")
        commit = self.git("rev-parse", "--short=12", "HEAD")
        found = sorted(line.replace(" has the private term ", " ") for line in self.scan())
        wanted = [
            f"doc.txt:1 in {commit} 'z\u00f6rblatt'",
            f"mixed.txt:1 in {commit} 'qu\u00fcx'",
            f"mixed.txt:2 in {commit} 'z\u00f6rblatt'",
            f"the message of {commit} 'z\u00f6rblatt'",
        ]
        self.assertEqual(found, wanted)

    def test_a_commit_of_one_parent_yields_each_file_at_the_end_of_its_diff(self) -> None:
        patch = [b"\x00a b", b"diff 1", b"+++ b/one", b"@@ -0,0 +1 @@", b"+x", b"diff 2", b"more"]
        lines = iter(patch)
        self.assertEqual(next(privacy.changed_files(lines, {})), ("a", "one", ({1: b"x"}, [{2}])))
        self.assertEqual(list(lines), [b"more"])

    def test_a_merge_yields_only_the_paths_that_differ_from_each_parent(self) -> None:
        diff = [b"diff 1", b"+++ b/one", b"@@ -0,0 +1 @@", b"+x"]
        diff += [b"diff 2", b'+++ "b/t\\tw"', b"@@ -0,0 +1 @@", b"+y"]
        patch = [b"\x00a b c", *diff, b"\x00a b c", *diff]
        changed = [*privacy.changed_files(patch, {"a": {b"t\tw"}})]
        self.assertEqual([lines for _, _, (lines, _) in changed], [{1: b"y"}])

    def test_a_scan_reads_no_line_that_a_merge_only_brings(self) -> None:
        self.git("switch", "-q", "-c", "side")
        self.commit("feat: side", {"both.txt": "side\n"})
        self.git("update-ref", "refs/remotes/origin/side", "HEAD")
        self.git("switch", "-q", "main")
        self.commit("feat: main", {"new.txt": "main\n", "old.txt": "acme\nkeep\nmore\n"})
        self.git("merge", "-q", "--no-edit", "side")
        seen: list[bytes] = []
        real = privacy.changed_files

        def changed(
            lines: Iterable[bytes], merged: Mapping[str, set[bytes]]
        ) -> Iterator[tuple[str, str, privacy.Hunks]]:
            seen.extend(lines)
            return real(seen, merged)

        with mock.patch.object(privacy, "changed_files", changed):
            self.assertEqual(self.scan(), [])
        self.assertIn(b"+main", seen)
        self.assertNotIn(b"+side", seen)
        # A list of single words needs no unchanged line.
        self.assertEqual([line for line in seen if line.startswith(b" ")], [])

    def test_a_binary_file_is_not_held(self) -> None:
        def patch() -> Iterator[bytes]:
            yield from (b"\0a b", b"diff 1", b"+++ b/one", b"@@ -0,0 +1,40 @@", b"+\0")
            yield from (b"+" + bytes([at]) * 2**20 for at in range(1, 40))
            yield from (b"diff 2", b"+++ b/two", b"@@ -0,0 +1 @@", b"+x")

        tracemalloc.start()
        self.addCleanup(tracemalloc.stop)
        self.assertEqual([path for _, path, *_ in privacy.changed_files(patch(), {})], ["two"])
        self.assertLess(tracemalloc.get_traced_memory()[1], 8 * 2**20)

    def test_a_scan_leaves_out_the_commits_a_branch_of_upstream_holds(self) -> None:
        self.commit("feat: for Acme", {})
        self.git("update-ref", "refs/remotes/upstream/main", "HEAD")
        self.assertEqual(self.scan(), [])

    def test_an_identity_is_named_once_for_each_role(self) -> None:
        with mock.patch.dict(os.environ, {"GIT_AUTHOR_NAME": "Acme", "GIT_COMMITTER_NAME": "Acme"}):
            self.commit("feat: x", {})
            self.commit("feat: y", {})
        found = [line.partition(" of ")[0] for line in self.scan()]
        self.assertEqual(found, ["the author", "the committer"])

    def test_a_scan_reads_the_signed_tag_that_a_merge_holds(self) -> None:
        tree, parent = self.git("rev-parse", "HEAD^{tree}", "HEAD").split()
        side = self.commit("feat: side", {})
        self.git("update-ref", "refs/remotes/origin/side", side)
        who = "test <test@example.invalid> 1 +0000"
        for name, tag, tagger, message in (
            ("the name", "acme-1", who, "one"),
            ("the tagger", "v1", "Jo <jo@acme.example> 1 +0000", "one"),
            ("the message", "v1", who, "one\n \n for Acme"),
        ):
            with self.subTest(name):
                commit = (
                    f"tree {tree}\nparent {parent}\nparent {self.git('rev-parse', side)}\n"
                    f"author {who}\ncommitter {who}\nmergetag object {parent}\n type commit\n"
                    f" tag {tag}\n tagger {tagger}\n \n {message}\n\nmerge\n"
                )
                (self.repo / ".git" / "made").write_text(commit)
                made = self.git("hash-object", "-t", "commit", "-w", ".git/made")
                (found,) = privacy.scan(self.repo, [made])
                self.assertIn(f"the tag merged in {made[:12]}", found)
                self.assertIn("'acme'", found)

    def test_a_scan_reads_each_file_whose_name_is_not_utf_8(self) -> None:
        blobs = []
        for text in ("for Acme\n", "plain\n"):
            (self.repo / ".git" / "made").write_text(text)
            blobs.append(self.git("hash-object", "-w", ".git/made").encode())
        entries = b"".join(
            b"100644 blob %s\tcaf%s.txt\0" % (blob, end)
            for blob, end in zip(blobs, (b"\xe8", b"\xe9"), strict=True)
        )
        run = subprocess.run(
            ["git", "mktree", "-z"], cwd=self.repo, check=True, capture_output=True, input=entries
        )
        made = self.git("commit-tree", "-p", "HEAD", "-m", "feat: x", run.stdout.decode().strip())
        (found,) = privacy.scan(self.repo, [made])
        self.assertIn(f"caf\ufffd.txt:1 in {made[:12]}", found)

    def test_a_scan_reads_a_commit_in_the_encoding_it_names_and_names_each_place_once(self) -> None:
        self.list.write_text("caf\u00e9\nacme\n", encoding="utf-8")
        tree, parent = self.git("rev-parse", "HEAD^{tree}", "HEAD").split()
        side = self.git("rev-parse", self.commit("feat: side", {}))
        self.git("update-ref", "refs/remotes/origin/side", side)
        who = "Caf\u00e9 Acme <test@example.invalid> 1 +0000"
        commit = (
            f"tree {tree}\nparent {parent}\nparent {side}\nauthor {who}\ncommitter {who}\n"
            f"encoding ISO-8859-1\nmergetag object {parent}\n type commit\n tag v1\n"
            f" tagger test <test@example.invalid> 1 +0000\n \n for Caf\u00e9\n\nfor Caf\u00e9\n"
        )
        for encoding in ("latin-1", "utf-8"):
            with self.subTest(encoding):
                (self.repo / ".git" / "made").write_bytes(commit.encode(encoding))
                made = self.git("hash-object", "-t", "commit", "-w", ".git/made")
                places = [
                    "the author of",
                    "the committer of",
                    "the message of",
                    "the tag merged in",
                ]
                wanted = [(place, "'caf\u00e9'") for place in places]
                wanted += [(place, "'acme'") for place in places[:2]]
                found = [
                    (line.partition(f" {made[:12]}")[0], line.rpartition(" ")[2])
                    for line in privacy.scan(self.repo, [made])
                ]
                self.assertEqual(sorted(found), sorted(wanted))

    def test_a_scan_for_a_third_remote_leaves_out_what_that_remote_holds_alone(self) -> None:
        commit = self.commit("feat: for Acme", {})
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        self.git("update-ref", "refs/remotes/public/main", "HEAD~")
        (found,) = privacy.scan(self.repo, ["HEAD"], remotes=["public"])
        self.assertIn(commit, found)

    def test_a_list_or_commits_that_fail_to_read_refuse(self) -> None:
        line = privacy.refusals(self.repo, ["0" * 39 + "1"], "fix")[0]
        self.assertIn("cannot scan", line)
        # git's advice is no part of the reason.
        self.assertNotIn("hint:", line)
        self.list.write_bytes(b"\xff\n")
        self.assertIn(privacy.LIST, privacy.refusals(self.repo, ["HEAD"], "fix")[0])
        ws = self.list.parents[1]
        for link in (self.list, self.list.parent):
            with self.subTest("a link to nothing", link=link.name):
                link.rename(ws / f"moved-{link.name}")
                link.symlink_to(ws / "missing")
                (line,) = privacy.refusals(self.repo, ["HEAD"], "fix")
                self.assertIn(f"cannot read {self.list}", line)
                link.unlink()
                (ws / f"moved-{link.name}").rename(link)
        if os.geteuid() != 0:  # root searches any folder
            self.list.parent.chmod(0)
            self.addCleanup(self.list.parent.chmod, 0o755)
            with self.assertRaisesRegex(layout.LayoutError, privacy.LIST):
                privacy.listed(ws)

    def test_a_folder_of_a_worktree_outside_the_workspace_is_held_by_the_workspace(self) -> None:
        outside = self.list.parents[2] / "outside"
        self.git("worktree", "add", "-q", str(outside))
        (outside / "docs").mkdir()
        self.assertEqual(privacy.holding(outside / "docs"), self.list.parents[1])
