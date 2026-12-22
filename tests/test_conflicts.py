"""conflicts.merge_tree and conflicts.steps_clean on throwaway repositories."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

from test_tracking import git

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))
from epicycle import conflicts  # noqa: E402
from epicycle.workspace import Failure  # noqa: E402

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
        git("-c", "core.hooksPath=/dev/null", "commit", "-qm", message, cwd=self.repo)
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
        tree, paths = conflicts.merge_tree(self.repo, ours, theirs)
        self.assertEqual(sorted(paths), ["a.txt", "b.txt"])

    def test_merge_tree_names_nothing_for_two_branches_changing_different_lines_of_one_file(
        self,
    ) -> None:
        ours = self.change({"a.txt": "one\n" + "".join(TAIL)}, "one")
        theirs = self.change({"a.txt": "".join(HEAD) + "two\n"}, "two")
        tree, paths = conflicts.merge_tree(self.repo, ours, theirs)
        self.assertEqual(paths, [])
        self.assertEqual(
            git("show", f"{tree}:a.txt", cwd=self.repo), "one\n" + "".join(TAIL[:-1]) + "two"
        )

    def test_merge_tree_leaves_every_branch_the_index_and_each_worktree_as_they_were(self) -> None:
        ours = self.change({"a.txt": "one\n" + "".join(TAIL)}, "one")
        theirs = self.change({"a.txt": "two\n" + "".join(TAIL)}, "two")
        git("checkout", "-q", "one", cwd=self.repo)
        before = self.snapshot()
        conflicts.merge_tree(self.repo, ours, theirs)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual((self.repo / "a.txt").read_text(), "one\n" + "".join(TAIL))

    def test_merge_tree_refuses_an_unknown_commit_in_one_line_naming_gits_error(self) -> None:
        head = git("rev-parse", "HEAD", cwd=self.repo)
        with self.assertRaises(Failure) as caught:
            conflicts.merge_tree(self.repo, head, "f" * 40)
        message = str(caught.exception)
        self.assertNotIn("\n", message)
        self.assertRegex(message, r"^git merge-tree --write-tree .*: [^\n]+$")
        self.assertIn("f" * 40, message)

    def test_steps_clean_tests_each_step_on_the_result_of_the_steps_before_it(self) -> None:
        head = self.change({"a.txt": "head\n" + "".join(TAIL)}, "head")
        one = self.change({"b.txt": "one\n" + "".join(TAIL)}, "one")
        two = self.change({"b.txt": "".join(HEAD) + "two\n"}, "two", one)
        self.assertEqual(conflicts.steps_clean(self.repo, head, [(one, None), (two, None)]), [])

    def test_steps_clean_names_the_conflict_of_a_second_step_that_conflicts_only_on_the_first_steps_result(
        self,
    ) -> None:
        head = self.change({"a.txt": "head\n" + "".join(TAIL)}, "head")
        one = self.change({"a.txt": "".join(HEAD) + "one\n"}, "one")
        two = self.change({"a.txt": "".join(HEAD) + "two\n"}, "two")
        self.assertEqual(conflicts.steps_clean(self.repo, head, [(two, None)]), [])
        self.assertEqual(
            conflicts.steps_clean(self.repo, head, [(one, None), (two, None)]), ["a.txt"]
        )

    def test_steps_clean_keeps_an_s_ours_steps_first_parents_tree(self) -> None:
        head = self.change({"b.txt": "head\n" + "".join(TAIL)}, "head")
        first = self.change({"a.txt": "first\n" + "".join(TAIL)}, "first")
        second = self.change({"a.txt": "second\n" + "".join(TAIL)}, "second")
        self.assertEqual(
            conflicts.steps_clean(self.repo, head, [(first, None), (second, None)]), ["a.txt"]
        )
        self.assertEqual(
            conflicts.steps_clean(self.repo, head, [(first, conflicts.OURS), (second, None)]), []
        )

    def test_steps_clean_writes_no_commit_after_its_last_step(self) -> None:
        ours = self.change({"a.txt": "".join(HEAD)}, "ours")
        theirs = self.change({"b.txt": "".join(TAIL)}, "theirs")
        self.assertEqual(conflicts.steps_clean(self.repo, ours, [(theirs, None)]), [])
        lost = git("fsck", "--unreachable", "--no-reflogs", cwd=self.repo)
        self.assertNotIn("unreachable commit", lost)
