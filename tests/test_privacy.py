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
ENV = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "EPICYCLE_", "KIT_"))}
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

# (term of the list, texts it matches, texts it leaves)
TERMS = [
    (
        "acme",
        ["Acme", "ACME!", "acme_client", "my-acme.io", "useAcmeKey", "v2Acme", "ACMEPortal"],
        [],
    ),
    ("acme", [], ["acmes", "pacme", "acme2", "2acme", "Acmeo"]),
    (
        "acme-portal",
        ["acme-portal", "AcmePortal", "acme_portal", "Acme Portal", "acme.portal", "acmeportal"],
        ["acme-portals", "acme--portal", "acme/portal", "portal acme"],
    ),
    ("AcmePortal", ["acme-portal", "ACME_PORTAL"], ["acme"]),
    ("@acme", ["to user@acme."], ["@acmes"]),
]
# (local path, texts that hold it, texts that leave it)
PATHS = [
    (
        "/home/dev",
        [
            "/home/dev",
            "at /home/dev.",
            "HOME=/home/dev/x",
            "file:///home/dev",
            "cc -L/home/dev/lib",
        ],
        ["/home/devon", "/home/dev-2", "/home/dev.old", "tests/home/dev", "example.com/home/dev"],
    ),
]


class MatcherTest(unittest.TestCase):
    def test_a_term_matches_whole_words_in_any_case_and_joining(self) -> None:
        for text, matched, left in TERMS:
            held = privacy.term(text)
            assert held is not None
            for line in matched + left:
                with self.subTest(term=text, line=line):
                    self.assertEqual(privacy.holds(held, line), line in matched)

    def test_a_local_path_matches_as_a_path_prefix(self) -> None:
        for path, matched, left in PATHS:
            for line in matched + left:
                with self.subTest(line=line):
                    self.assertEqual(privacy.holds(privacy.path_term(path), line), line in matched)

    def test_a_path_fewer_than_two_folders_deep_is_no_term(self) -> None:
        held = privacy.local_paths(Path("/"), Path("/nowhere"), Path("/nowhere/dev"))
        self.assertIn("/nowhere/dev", [term.text for term in held])
        self.assertNotIn("/nowhere", [term.text for term in held])

    def test_the_list_holds_a_term_a_line_with_comments_left_out(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            self.assertIsNone(privacy.listed(folder))
            (Path(folder) / ".epicycle").mkdir()
            (Path(folder) / privacy.LIST).write_bytes(
                b"\xef\xbb\xbfacme  # the client\n# globex\n\n--\ninitech\r\n"
            )
            held = privacy.listed(folder)
            assert held is not None
            self.assertEqual([term.text for term in held], ["acme", "initech"])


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

    def test_a_list_or_commits_that_fail_to_read_refuse(self) -> None:
        self.assertIn("cannot scan", privacy.refusals(self.repo, ["0" * 39 + "1"])[0])
        self.list.write_bytes(b"\xff\n")
        self.assertIn("cannot scan", privacy.refusals(self.repo, ["HEAD"])[0])


if __name__ == "__main__":
    unittest.main()
