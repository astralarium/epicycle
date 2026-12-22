"""The PR status board: the provider seam."""

from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
from hoststub import HostStub  # noqa: E402

sys.path.insert(0, str(ROOT / "lib"))
from epicycle import provider  # noqa: E402


class StatusBoardTest(unittest.TestCase):
    def test_the_provider_seam_names_github_as_its_one_provider(self) -> None:
        self.assertEqual([p.name for p in provider.PROVIDERS], ["GitHub"])
        self.assertNotRegex((ROOT / "bin" / "epc").read_text(encoding="utf-8"), r"[\"']gh[\"']")

    def test_the_provider_names_the_owner_and_repo_of_github_origins_alone(self) -> None:
        github = provider.GitHub()
        for url in (
            "https://github.com/owner/repo.git",
            "https://github.com/owner/repo",
            "git@github.com:owner/repo.git",
            "ssh://git@github.com/owner/repo.git",
            "https://user@github.com/owner/repo.git",
            "ssh://github.com/owner/repo.git",
            "github.com:owner/repo.git",
        ):
            self.assertEqual(github.repo(url), "owner/repo", url)
        for url in (
            "https://gitlab.com/owner/repo.git",
            "https://github.com.example.invalid/owner/repo.git",
            "/srv/repo.git",
            "https://github.com/owner",
            "",
        ):
            self.assertIsNone(github.repo(url), url)
        self.assertEqual(provider.provider("https://gitlab.com/owner/repo.git"), (None, None))

    def test_a_host_answer_cut_off_mid_read_raises_hosterror_naming_its_url(self) -> None:
        with HostStub() as host:
            host.cut()
            url = f"{host.url}/user"
            with self.assertRaisesRegex(
                provider.HostError, rf"^{re.escape(url)}: IncompleteRead\("
            ):
                provider.Session(provider.GitHub(), "token").get(url)

    def test_a_refused_host_answer_cut_off_mid_read_raises_hosterror_keeping_its_status_with_an_empty_detail(
        self,
    ) -> None:
        with HostStub() as host:
            host.deny("/user", 403, "a refusal long enough to cut")
            host.cut()
            with self.assertRaises(provider.HostError) as raised:
                provider.Session(provider.GitHub(), "token").get(f"{host.url}/user")
        self.assertEqual((raised.exception.status, raised.exception.detail), (403, ""))


if __name__ == "__main__":
    unittest.main()
