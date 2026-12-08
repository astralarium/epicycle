"""The PR status board: the provider seam and the README's board."""

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))
from epicycle import provider  # noqa: E402


def flat(path):
    """The file's text with each whitespace run as one space."""
    return " ".join(path.read_text(encoding="utf-8").split())


def section(text, heading):
    """The text of the `## ` section whose heading starts with heading."""
    start = text.index(f"## {heading}")
    end = text.find(" ## ", start + 3)
    return text[start:end if end != -1 else len(text)]


class StatusBoardTest(unittest.TestCase):
    def test_the_provider_seam_names_github_as_its_one_provider(self):
        self.assertEqual([p.name for p in provider.PROVIDERS], ["GitHub"])
        self.assertNotRegex((ROOT / "bin" / "epc").read_text(encoding="utf-8"), r"[\"']gh[\"']")

    def test_the_provider_names_the_owner_and_repo_of_github_origins_alone(self):
        github = provider.GitHub()
        for url in ("https://github.com/owner/repo.git", "https://github.com/owner/repo", "git@github.com:owner/repo.git",
                    "ssh://git@github.com/owner/repo.git", "https://user@github.com/owner/repo.git",
                    "ssh://github.com/owner/repo.git", "github.com:owner/repo.git"):
            self.assertEqual(github.repo(url), "owner/repo", url)
        for url in ("https://gitlab.com/owner/repo.git", "https://github.com.example.invalid/owner/repo.git",
                    "/srv/repo.git", "https://github.com/owner", ""):
            self.assertIsNone(github.repo(url), url)
        self.assertEqual(provider.provider("https://gitlab.com/owner/repo.git"), (None, None))

    def test_a_gh_running_past_the_timeout_fails_naming_the_timeout(self):
        with tempfile.TemporaryDirectory(prefix="epicycle-") as scratch:
            gh = Path(scratch) / "gh"
            gh.write_text("#!/bin/sh\nexec sleep 5\n")
            gh.chmod(0o755)
            session = provider.Session(provider.GitHub(), "token")
            with mock.patch.object(provider, "TIMEOUT", 0.2), \
                    self.assertRaisesRegex(provider.HostError, r"ran past 0\.2s"):
                session.cli([str(gh), "pr", "ready", "1", "--repo", "owner/repo"])

    def test_the_readme_names_the_two_saved_searches_to_watch(self):
        readme = flat(ROOT / "README.md")
        for search in ("`is:pr is:open draft:false`", "`is:open assignee:@me`"):
            self.assertIn(search, readme)

    def test_the_readme_notes_the_draft_title_prefix_of_hosts_without_draft_prs(self):
        self.assertIn("On a host without draft PRs, a ready PR whose title opens with `Draft: ` is a draft.",
                      flat(ROOT / "README.md"))

    def test_the_readmes_status_board_gives_each_board_state_by_draft_and_assignment(self):
        board = section(flat(ROOT / "README.md"), "Status board")
        for state in ("a draft PR assigned to no one has agents working;",
                      "a draft PR with an assignee has an item of yours pending",
                      "a ready PR, assigned to no one, means merge now;",
                      "an issue assigned to you holds an item due after a merge."):
            self.assertIn(state, board)
        self.assertIn("An epic's plan is its epic issue and the feature issues under it, in the epic's milestone.",
                      board)

    def test_no_file_of_bin_lib_or_readme_names_action_needed(self):
        tracked = subprocess.run(["git", "ls-files", "-z", "bin", "lib", "README.md"], cwd=ROOT, capture_output=True,
                                 text=True, check=True).stdout.split("\0")
        for name in filter(None, tracked):
            self.assertNotIn("action-needed", (ROOT / name).read_text(encoding="utf-8", errors="replace"), name)


if __name__ == "__main__":
    unittest.main()
