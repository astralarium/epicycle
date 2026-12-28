"""One feature from its plan to its merge, through the commands an orchestrator runs."""

from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))
from test_tracking import REPO  # noqa: E402
from test_tracking import HostCase  # noqa: E402
from test_tracking import git  # noqa: E402

PLAN = """`feat/x`: a feature

- Base: `main`

## #N.1 The first

- **Goal**: The first part.
"""


class LifecycleTest(HostCase):
    def write(self, name: str, text: str) -> str:
        path = self.ws / name
        path.write_text(text)
        return str(path)

    def squash_merge(self, pull: int) -> None:
        """Merges the PR of feat/x into origin's main as the host's squash does."""
        source, remote = (self.ws / ".remotes" / name for name in ("repo-source", "repo.git"))
        git("fetch", "-q", str(remote), "feat/x", cwd=source)
        git("merge", "-q", "--squash", "FETCH_HEAD", cwd=source)
        git("commit", "-q", "-m", f"feat: x (#{pull})", cwd=source)
        git("push", "-q", str(remote), "main", cwd=source)
        self.host.pulls[REPO][pull]["merge_commit_sha"] = git("rev-parse", "HEAD", cwd=source)
        self.host.edit(REPO, pull, time="2099-01-01T00:00:00Z", merged=True)

    def test_a_planned_feature_reaches_its_merge_and_sync_removes_its_worktree(self) -> None:
        self.workspace("repo")
        self.host.milestone(REPO, 1, "01 Kit", f"Epic: {REPO}#33")
        self.host.issue(REPO, 33, "alice", title="An epic", milestone="01 Kit")
        self.host.sub_issues(REPO, 33)
        stubs = Path(tempfile.mkdtemp(prefix="epicycle-"))
        self.addCleanup(subprocess.run, ["rm", "-rf", str(stubs)])
        primary, feature = self.ws / "main" / "repo", self.ws / "feat/x" / "repo"

        self.epc("plan", "add", "33", self.write("x.md", PLAN))
        issue = max(self.host.issues[REPO])
        task = f"repo#{issue}.1"
        self.epc("feature", "start", str(issue))
        self.epc("task", "start", task)
        self.commit(self.ws / ".tasks/feat/x" / task.replace("#", "-") / "repo", "wip")
        self.epc("task", "finish", task, "-m", "feat: x")

        head = git("rev-parse", "HEAD", cwd=feature)
        self.assertIn(
            f"- [x] `#{issue}.1` The first: {head[:12]}", self.body(f"/repos/{REPO}/issues/{issue}")
        )
        pull = max(self.host.pulls[REPO])
        held = self.host.pulls[REPO][pull]
        self.assertTrue(held["draft"])
        held["head"]["sha"] = head
        self.host.commit(REPO, head, "2026-01-01T00:00:00Z")

        closes = f"- Closes #{issue}"
        old, new = self.write("old.md", closes), self.write("new.md", f"It parses.\n\n{closes}")
        self.epc("pr", "edit", str(pull), "--old", old, "--new", new)
        described = self.body(f"/repos/{REPO}/pulls/{pull}")
        self.assertEqual(described.strip(), f"It parses.\n\n{closes}\n- Epic: #33")
        clean = self.write("review.txt", "Defects: 0, suggestions: 0\n")
        self.epc("review", "record", str(issue), "--commit", head, "--md", clean)
        self.epc("feature", "check", "feat/x")
        self.epc("epic", "refresh", "33")
        self.assertIn(f"## Open PRs\n\n- #{pull}\n", self.body(f"/repos/{REPO}/issues/33"))
        self.epc("pr", "ready", str(pull), env={"PATH": self.host.cli(stubs)})
        self.assertFalse(held["draft"])

        self.squash_merge(pull)
        synced = self.epc("sync")
        self.assertIn(f"gh issue close {issue} -R {REPO}", synced.stdout + synced.stderr)
        self.assertFalse(feature.exists())
        self.assertEqual(git("branch", "--list", "feat/x", cwd=primary), "")
        self.assertTrue((primary / "work.txt").exists())


if __name__ == "__main__":
    unittest.main()
