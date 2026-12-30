"""What epc sync has to do, as work reads it."""

from __future__ import annotations

import sys
import unittest
from unittest import mock

import test_epicycle
import test_worktree
from test_epicycle import ROOT
from test_epicycle import git
from test_worktree import WorktreeTestCase

sys.path.insert(0, str(ROOT / "lib"))

from epicycle import config  # noqa: E402
from epicycle import git as kit_git  # noqa: E402
from epicycle import work  # noqa: E402
from epicycle import workspace  # noqa: E402


def setUpModule() -> None:
    test_worktree.setUpModule()
    test_epicycle.setUpModule()


def tearDownModule() -> None:
    test_worktree.tearDownModule()
    test_epicycle.tearDownModule()


class WorkTest(WorktreeTestCase):
    def test_reading_the_work_without_a_fetch_asks_origin_nothing(self) -> None:
        ws = self.workspace("app")
        git("remote", "set-head", "origin", "-d", cwd=ws / "main" / "app")
        with (
            mock.patch.object(kit_git, "ls_remote", side_effect=AssertionError),
            mock.patch.object(work, "ls_remote", side_effect=AssertionError),
            mock.patch.object(workspace, "ls_remote", side_effect=AssertionError),
        ):
            work.work(config.load_workspace(ws), fetching=False)


if __name__ == "__main__":
    unittest.main()
