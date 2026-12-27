"""The branch a feature issue's title names."""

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
from unittest import mock

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / "lib"))

from epicycle import agent  # noqa: E402
from epicycle import cli  # noqa: E402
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


class TitleTest(unittest.TestCase):
    def test_a_title_names_a_branch_where_its_code_span_holds_a_slash(self) -> None:
        for title, branch in (
            ("`feat/a`: a feature", "feat/a"),
            ("`epc sync`: it stops", None),
            ("`main`: `feat/a`: it stops", None),
            ("feat/a: a feature", None),
        ):
            with self.subTest(title=title):
                self.assertEqual(tracking.title_branch(title), branch)


if __name__ == "__main__":
    unittest.main()
