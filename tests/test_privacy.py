"""lib/epicycle/privacy.py: the matcher of private terms and the scan of commits."""

from __future__ import annotations

import atexit
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
GITCONFIG = ROOT / "tests" / "fixtures" / "gitconfig"

sys.path.insert(0, str(ROOT / "lib"))
from epicycle import privacy  # noqa: E402

# The cache folder ENV names, empty at first: git takes its turns there.
CACHE = tempfile.mkdtemp(prefix="epicycle-cache.")
atexit.register(shutil.rmtree, CACHE, True)
ENV = {
    k: v
    for k, v in os.environ.items()
    if k == "EPICYCLE_INDEX" or not k.startswith(("GIT_", "EPICYCLE_", "KIT_"))
}
ENV.update(
    GIT_CONFIG_GLOBAL=str(GITCONFIG),
    GIT_CONFIG_NOSYSTEM="1",
    XDG_CONFIG_HOME=os.devnull,
    GIT_AUTHOR_NAME="test",
    GIT_AUTHOR_EMAIL="test@example.invalid",
    GIT_COMMITTER_NAME="test",
    GIT_COMMITTER_EMAIL="test@example.invalid",
    XDG_CACHE_HOME=CACHE,
)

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
        commit = self.commit("merge", {"both.txt": "main\nacme\n", "own-acme": ""})
        found = self.scan()
        self.assertEqual(len(found), 2, found)
        self.assertTrue(found[0].startswith(f"the file name 'own-acme' in {commit}"), found)
        self.assertTrue(found[1].startswith(f"both.txt:2 in {commit}"), found)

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

    def test_a_scan_for_a_third_remote_leaves_out_what_that_remote_holds_alone(self) -> None:
        commit = self.commit("feat: for Acme", {})
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        self.git("update-ref", "refs/remotes/public/main", "HEAD~")
        (found,) = privacy.scan(self.repo, ["HEAD"], remotes=["public"])
        self.assertIn(commit, found)

    def test_a_list_or_commits_that_fail_to_read_refuse(self) -> None:
        self.assertIn("cannot scan", privacy.refusals(self.repo, ["0" * 39 + "1"], "fix")[0])
        self.list.write_bytes(b"\xff\n")
        self.assertIn(privacy.LIST, privacy.refusals(self.repo, ["HEAD"], "fix")[0])

    def test_a_folder_of_a_worktree_outside_the_workspace_is_held_by_the_workspace(self) -> None:
        outside = self.list.parents[2] / "outside"
        self.git("worktree", "add", "-q", str(outside))
        (outside / "docs").mkdir()
        self.assertEqual(privacy.holding(outside / "docs"), self.list.parents[1])


if __name__ == "__main__":
    unittest.main()
