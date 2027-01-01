"""git.merge_tree on throwaway repositories."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from kit import git
from kit import run

from epicycle.git import Failure
from epicycle.git import merge_tree

LINES = "".join(f"line {n}\n" for n in range(1, 21))
TAIL = LINES.splitlines(keepends=True)[1:]
HEAD = LINES.splitlines(keepends=True)[:-1]


class ConflictsTest(unittest.TestCase):
    def setUp(self) -> None:
        scratch = tempfile.TemporaryDirectory(prefix="epicycle-")
        self.addCleanup(scratch.cleanup)
        self.repo = Path(scratch.name)
        git("init", "-q", "-b", "main", cwd=self.repo)
        self.write("a.txt", LINES)
        self.write("b.txt", LINES)
        self.commit("chore: start")

    def write(self, name: str, text: str) -> None:
        (self.repo / name).write_text(text)

    def commit(self, message: str) -> str:
        git("add", "-A", cwd=self.repo)
        git("commit", "-qm", message, cwd=self.repo)
        return git("rev-parse", "HEAD", cwd=self.repo)

    def branch(self, name: str, start: str = "main") -> None:
        git("checkout", "-q", "-B", name, start, cwd=self.repo)

    def change(self, files: dict[str, str], branch: str, start: str = "main") -> str:
        self.branch(branch, start)
        for name, text in files.items():
            self.write(name, text)
        return self.commit(f"feat: change {', '.join(files)} on {branch}")

    def snapshot(self) -> tuple[str, str, str, str]:
        return (
            git("for-each-ref", cwd=self.repo),
            git("status", "--porcelain", cwd=self.repo),
            git("ls-files", "-s", cwd=self.repo),
            git("rev-parse", "HEAD", cwd=self.repo),
        )

    def test_merge_tree_names_each_path_two_branches_change_in_the_same_lines(self) -> None:
        ours = self.change(
            {"a.txt": "one\n" + "".join(TAIL), "b.txt": "one\n" + "".join(TAIL)}, "one"
        )
        theirs = self.change(
            {"a.txt": "two\n" + "".join(TAIL), "b.txt": "two\n" + "".join(TAIL)}, "two"
        )
        tree, paths = merge_tree(self.repo, ours, theirs)
        self.assertEqual(sorted(paths), ["a.txt", "b.txt"])

    def test_merge_tree_names_nothing_for_two_branches_changing_different_lines_of_one_file(
        self,
    ) -> None:
        ours = self.change({"a.txt": "one\n" + "".join(TAIL)}, "one")
        theirs = self.change({"a.txt": "".join(HEAD) + "two\n"}, "two")
        tree, paths = merge_tree(self.repo, ours, theirs)
        self.assertEqual(paths, [])
        self.assertEqual(
            git("show", f"{tree}:a.txt", cwd=self.repo), "one\n" + "".join(TAIL[:-1]) + "two"
        )

    def test_merge_tree_reads_the_attributes_of_ours_and_none_of_the_checkout(self) -> None:
        ours = self.change({"a.txt": "one\n" + "".join(TAIL)}, "one")
        theirs = self.change(
            {".gitattributes": "a.txt merge=union\n", "a.txt": "two\n" + "".join(TAIL)}, "main"
        )
        self.assertEqual(merge_tree(self.repo, ours, theirs)[1], ["a.txt"])
        git("checkout", "-q", "one", cwd=self.repo)
        run("git", "merge", "-q", "--no-edit", theirs, cwd=self.repo, check=False)
        self.assertEqual(git("diff", "--name-only", "--diff-filter=U", cwd=self.repo), "a.txt")

    def test_merge_tree_leaves_every_branch_the_index_and_each_worktree_as_they_were(self) -> None:
        ours = self.change({"a.txt": "one\n" + "".join(TAIL)}, "one")
        theirs = self.change({"a.txt": "two\n" + "".join(TAIL)}, "two")
        git("checkout", "-q", "one", cwd=self.repo)
        before = self.snapshot()
        merge_tree(self.repo, ours, theirs)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual((self.repo / "a.txt").read_text(), "one\n" + "".join(TAIL))

    def test_merge_tree_refuses_an_unknown_commit_in_one_line_naming_gits_error(self) -> None:
        head = git("rev-parse", "HEAD", cwd=self.repo)
        with self.assertRaises(Failure) as caught:
            merge_tree(self.repo, head, "f" * 40)
        message = str(caught.exception)
        self.assertNotIn("\n", message)
        self.assertRegex(message, r"^git merge-tree --write-tree .*: [^\n]+$")
        self.assertIn("f" * 40, message)
