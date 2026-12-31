"""What epc sync has to do, as work reads it."""

from __future__ import annotations

from unittest import mock

from cases import WorktreeTestCase
from kit import git

from epicycle import config
from epicycle import git as kit_git
from epicycle import work


class WorkTest(WorktreeTestCase):
    def test_reading_the_work_without_a_fetch_asks_origin_nothing(self) -> None:
        ws = self.workspace("app")
        git("remote", "set-head", "origin", "-d", cwd=ws / "main" / "app")
        with (
            mock.patch.object(kit_git, "ls_remote", side_effect=AssertionError),
            mock.patch.object(work, "ls_remote", side_effect=AssertionError),
        ):
            work.work(config.load_workspace(ws), fetching=False)
