"""Which issue is an epic, and the branch a feature issue's title names."""

from __future__ import annotations

import contextlib
import io
import os
import subprocess
import sys
import unittest
from collections.abc import Mapping
from collections.abc import Sequence
from pathlib import Path
from typing import cast
from unittest import mock

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / "lib"))

from epicycle import agent  # noqa: E402
from epicycle import cli  # noqa: E402
from epicycle import epic  # noqa: E402
from epicycle import provider  # noqa: E402
from epicycle import tracking  # noqa: E402


def main_here(
    args: Sequence[str], env: Mapping[str, str], cwd: str | Path
) -> subprocess.CompletedProcess[str]:
    """`epc <args>` run by cli.main in this process with env and cwd."""
    out, err = io.StringIO(), io.StringIO()
    held = os.getcwd()
    os.chdir(cwd)
    try:
        with (
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch.object(agent, "REFUSED", []),
            mock.patch.object(provider, "UNSETTLED", []),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            status = cli.main(list(args))
    finally:
        os.chdir(held)
    return subprocess.CompletedProcess(args, status, out.getvalue(), err.getvalue())


def issue(number: int, title: str, subs: int = 0, author: str = "alice") -> provider.Details:
    return provider.Details(
        *("owner/repo", number, "issue", "open", author, title, ""),
        *((), "", "", False),
        subs=subs,
    )


class Session:
    """The host's answers where issue 33 has the sub-issues subs.
    asked counts the reads of a list of sub-issues."""

    def __init__(self, *subs: provider.Details) -> None:
        self.subs, self.asked = list(subs), 0

    def sub_issues(self, repo: str, number: int) -> list[provider.Details]:
        self.asked += 1
        return self.subs

    def trusted(self, repo: str, author: str) -> bool:
        return author == "alice"


class EpicTest(unittest.TestCase):
    def test_an_epic_is_a_core_authors_issue_with_a_feature_among_its_sub_issues(self) -> None:
        feature, question = issue(12, "`feat/x`: a feature"), issue(13, "A question")
        for name, held, subs, found in (
            ("a feature among them", issue(33, "An epic", 2), (question, feature), True),
            ("other issues alone", issue(33, "A list", 1), (question,), False),
            ("a feature", issue(33, "`feat/y`: a feature", 1), (feature,), False),
            ("an outsider's issue", issue(33, "An epic", 1, "mallory"), (feature,), False),
        ):
            with self.subTest(name):
                session = cast(provider.Session, Session(*subs))
                self.assertEqual(epic.subs_of(session, held), list(subs) if found else [])

    def test_an_issue_without_sub_issues_as_a_pr_is_takes_no_request(self) -> None:
        session = Session()
        self.assertEqual(epic.subs_of(cast(provider.Session, session), issue(33, "One")), [])
        self.assertEqual(session.asked, 0)


class TitleTest(unittest.TestCase):
    def test_a_title_names_a_branch_where_its_code_span_is_one_with_a_folder(self) -> None:
        for title, branch in (
            ("`feat/a`: a feature", "feat/a"),
            ("`epc sync`: it stops", None),
            ("`main`: `feat/a`: it stops", None),
            ("feat/a: a feature", None),
            ("`feat/a.b/..c`: a feature", "feat/a.b/..c"),
            ("`mainly/a`: a feature", "mainly/a"),
            *(
                (f"`{name}`: a text", None)
                for name in ("docs/", "/a", "a//b", "a/..", "./a/b", "Main/a")
            ),
        ):
            with self.subTest(title=title):
                self.assertEqual(tracking.title_branch(title), branch)


if __name__ == "__main__":
    unittest.main()
