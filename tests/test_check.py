"""The environment a check runs in (check_env of lib/epicycle/check.py)."""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from test_hooks import ENV
from test_hooks import git

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))
from epicycle.check import check_env  # noqa: E402


class CheckBaseTest(unittest.TestCase):
    """A workspace of one repo: origin/main and origin/HEAD at main's first commit,
    main one commit ahead, and feat/x one commit ahead of main."""

    def setUp(self) -> None:
        patched = mock.patch.dict(os.environ, ENV, clear=True)
        patched.start()
        self.addCleanup(patched.stop)
        os.environ["EPICYCLE_CHECK_BASE"] = "inherited"
        self.ws = Path(tempfile.mkdtemp(prefix="epicycle-check.")).resolve()
        self.addCleanup(shutil.rmtree, self.ws)
        (self.ws / "epicycle.json").write_text(json.dumps({"repos": {"app": {"managed": True}}}))
        self.primary = self.ws / "main" / "app"
        self.primary.mkdir(parents=True)
        git("init", "-q", "-b", "main", cwd=self.primary)
        self.start = self.commit(self.primary)
        git("update-ref", "refs/remotes/origin/main", self.start, cwd=self.primary)
        git(
            "symbolic-ref",
            "refs/remotes/origin/HEAD",
            "refs/remotes/origin/main",
            cwd=self.primary,
        )
        self.ahead = self.commit(self.primary)
        self.feature = self.worktree(self.ws / "feat/x" / "app", "-b", "feat/x", "main")
        git("config", "branch.feat/x.epicycleBase", "main", cwd=self.primary)
        self.head = self.commit(self.feature)

    def commit(self, checkout: Path) -> str:
        git("commit", "-q", "--allow-empty", "-m", "chore: x", cwd=checkout)
        return git("rev-parse", "HEAD", cwd=checkout).stdout.strip()

    def worktree(self, at: Path, *args: str) -> Path:
        git("worktree", "add", "-q", at, *args, cwd=self.primary)
        return at

    def base(self, checkout: Path) -> str | None:
        return check_env("commit", checkout).get("EPICYCLE_CHECK_BASE")

    def test_a_check_other_than_a_commits_is_handed_no_index(self) -> None:
        os.environ["EPICYCLE_CHECK_INDEX"] = "inherited"
        self.assertIsNone(check_env("commit", self.primary).get("EPICYCLE_CHECK_INDEX"))
        os.environ["GIT_INDEX_FILE"] = ".git/index"
        for kind in ("feature", "pr"):
            self.assertIsNone(check_env(kind, self.primary).get("EPICYCLE_CHECK_INDEX"))

    def test_a_task_worktree_measures_from_its_feature_on_a_branch_or_detached(self) -> None:
        task = self.worktree(
            self.ws / ".tasks" / "feat/x" / "app-1.1" / "app", "-b", "task/feat/x/app-1.1", "feat/x"
        )
        self.commit(task)
        self.assertEqual(self.base(task), self.head)
        git("switch", "-q", "--detach", "feat/x", cwd=task)
        self.assertEqual(self.base(task), self.head)

    def test_a_feature_worktree_measures_from_its_base_on_origin_else_the_local_one(self) -> None:
        stacked = self.worktree(self.ws / "feat/y" / "app", "-b", "feat/y", "feat/x")
        git("config", "branch.feat/y.epicycleBase", "feat/x", cwd=self.primary)
        self.commit(stacked)
        self.assertEqual(self.base(stacked), self.head)
        git("update-ref", "refs/remotes/origin/feat/x", self.ahead, cwd=self.primary)
        self.assertEqual(self.base(stacked), self.ahead)

    def test_a_feature_without_its_base_branch_and_a_primary_measure_from_origins_default(
        self,
    ) -> None:
        git("branch", "develop", self.ahead, cwd=self.primary)
        git("config", "branch.feat/x.epicycleBase", "develop", cwd=self.primary)
        self.assertEqual(self.base(self.feature), self.ahead)
        git("branch", "-q", "-D", "develop", cwd=self.primary)
        self.assertEqual(self.base(self.feature), self.start)
        self.assertEqual(self.base(self.primary), self.start)

    def test_a_base_git_cannot_name_is_left_unset(self) -> None:
        git("symbolic-ref", "--delete", "refs/remotes/origin/HEAD", cwd=self.primary)
        self.assertIsNone(self.base(self.primary))
        git("update-ref", "-d", "refs/remotes/origin/main", cwd=self.primary)
        git("config", "--unset", "branch.feat/x.epicycleBase", cwd=self.primary)
        self.assertIsNone(self.base(self.feature))


if __name__ == "__main__":
    unittest.main()
