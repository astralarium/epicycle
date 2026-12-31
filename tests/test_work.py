"""What epc sync has to do, as work reads it."""

from __future__ import annotations

from unittest import mock

import test_worktree
from kit import git
from test_worktree import WorktreeTestCase

from epicycle import config
from epicycle import git as kit_git
from epicycle import work


def setUpModule() -> None:
    test_worktree.setUpModule()


def tearDownModule() -> None:
    test_worktree.tearDownModule()


class WorkTest(WorktreeTestCase):
    def test_reading_the_work_without_a_fetch_asks_origin_nothing(self) -> None:
        ws = self.workspace("app")
        git("remote", "set-head", "origin", "-d", cwd=ws / "main" / "app")
        with (
            mock.patch.object(kit_git, "ls_remote", side_effect=AssertionError),
            mock.patch.object(work, "ls_remote", side_effect=AssertionError),
        ):
            work.work(config.load_workspace(ws), fetching=False)
