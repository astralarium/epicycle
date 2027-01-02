"""One feature from its plan to its merge, through the commands an orchestrator runs."""

from __future__ import annotations

import json
import shlex
import subprocess
import tempfile
from collections.abc import Mapping
from pathlib import Path

from cases import HostCase
from hoststub import FOOTER
from kit import REPO
from kit import git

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

    def epc(
        self, *args: str, ok: bool | None = True, env: Mapping[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        run = super().epc(*args, ok=ok, env={**self.identity, **(env or {})})
        self.output += run.stdout + run.stderr
        return run

    def setUp(self) -> None:
        super().setUp()
        # The variables of the login that epc writes as.
        self.identity: dict[str, str] = {}
        self.output = ""
        self.workspace("repo")
        stubs = Path(tempfile.mkdtemp(prefix="epicycle-"))
        self.addCleanup(subprocess.run, ["rm", "-rf", str(stubs)])
        self.path = self.host.cli(stubs)

    def reviewed(self, check: str | None = None) -> tuple[int, int]:
        """Takes a feature from its plan to its reviewed draft PR; returns their numbers.
        check: both checks of the epicycle.json that its task adds."""
        self.host.issue(REPO, 33, "alice", title="An epic")
        feature = self.ws / "feat/x" / "repo"

        self.epc("plan", "add", "--epic", "33", self.write("x.md", PLAN))
        issue = max(self.host.issues[REPO])
        task = f"repo#{issue}.1"
        self.epc("feature", "start", str(issue))
        self.epc("task", "start", task)
        checkout = self.ws / ".tasks/feat/x" / task.replace("#", "-") / "repo"
        if check:
            data = {"check": {"task": check, "feature": check}}
            (checkout / "epicycle.json").write_text(json.dumps(data))
            git("add", "epicycle.json", cwd=checkout)
        self.commit(checkout, "wip")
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
        self.assertEqual(described.removesuffix(FOOTER).strip(), f"It parses.\n\n{closes}")
        clean = self.write("review.txt", "Defects: 0, suggestions: 0\n")
        self.epc("review", "record", str(issue), "--commit", head, "--md", clean)
        return issue, pull

    def ready(self) -> tuple[int, int]:
        """Takes a feature from its plan to its ready PR; returns their numbers."""
        issue, pull = self.reviewed()
        self.epc("feature", "check", "feat/x")
        self.epc("pr", "ready", str(pull), env={"PATH": self.path})
        self.assertFalse(self.host.pulls[REPO][pull]["draft"])
        return issue, pull

    def test_only_epc_feature_check_records_the_pass_that_epc_pr_ready_takes(self) -> None:
        green = self.ws / "green"
        check = f'test "$EPICYCLE_CHECK_KIND" != feature || test -e {shlex.quote(str(green))}'
        issue, pull = self.reviewed(check)
        feature, held = self.ws / "feat/x" / "repo", self.host.pulls[REPO][pull]
        again = "run `epc feature check feat/x`"

        def ready(ok: bool) -> str:
            return self.epc("pr", "ready", str(pull), ok=ok, env={"PATH": self.path}).stderr

        self.assertIn(again, ready(False))
        failed = self.epc("feature", "check", "feat/x", ok=False)
        self.assertEqual(failed.returncode, 1, failed.stdout + failed.stderr)
        self.assertIn("stays unchecked", failed.stderr)
        green.touch()
        self.epc("feature", "check", "feat/x")

        self.commit(feature, "more")
        git("push", "-q", "origin", "feat/x", cwd=feature)
        head = git("rev-parse", "HEAD", cwd=feature)
        held["head"]["sha"] = head
        self.host.commit(REPO, head, "2026-01-01T00:00:00Z")
        clean = self.write("review.txt", "Defects: 0, suggestions: 0\n")
        self.epc("review", "record", str(issue), "--commit", head, "--md", clean)
        self.assertIn(again, ready(False))
        self.epc("feature", "check", "feat/x")
        ready(True)
        self.assertFalse(held["draft"])

    def test_a_planned_feature_reaches_its_merge_and_sync_removes_its_worktree(self) -> None:
        primary, feature = self.ws / "main" / "repo", self.ws / "feat/x" / "repo"
        issue, pull = self.ready()
        self.squash_merge(pull)
        synced = self.epc("sync")
        self.assertIn(
            f"epc issue edit {REPO}#{issue} --close",
            synced.stdout + synced.stderr,
        )
        self.assertFalse(feature.exists())
        self.assertEqual(git("branch", "--list", "feat/x", cwd=primary), "")
        self.assertTrue((primary / "work.txt").exists())

    def act_as(self, identity: Mapping[str, str]) -> None:
        self.host.permission(REPO, "octo-agent", "write")
        self.host.git_remote(REPO, self.ws / ".remotes" / "repo.git")
        self.identity = {
            "PATH": self.path,
            "EPICYCLE_GITHUB_GIT": self.host.git_url,
            "NO_PROXY": "127.0.0.1",
            "no_proxy": "127.0.0.1",
            **identity,
        }

    def test_in_a_cloud_session_a_feature_goes_from_its_plan_to_a_ready_pr(self) -> None:
        session = "cse_01CloudSessionOfTheTest"
        self.act_as(self.host.cloud_env(session))
        issue, pull = self.ready()

        text = self.body(f"/repos/{REPO}/issues/{issue}")
        self.assertRegex(text, r"(?m)^- Owner: `octo-agent/[0-9a-f]{8}`$")
        self.assertEqual(text.count(FOOTER), 1)
        self.epc("issue", "view", f"{REPO}#{issue}")
        self.epc("pr", "view", f"{REPO}#{pull}")
        for command in ("sync", "next"):
            self.assertNotIn("403", self.epc(command).stdout)
        self.epc("pr", "draft", str(pull))
        self.assertTrue(self.host.pulls[REPO][pull]["draft"])
        written = json.dumps(self.host.writes)
        for shown in (self.output, written):
            self.assertNotIn("Generated by", shown)
            self.assertNotIn(session, shown)
        self.assertNotIn(session, text)

    def test_in_a_cloud_session_without_the_account_a_read_names_the_sessions_setup(self) -> None:
        self.act_as(self.host.cloud_env("cse_first"))
        self.feature_issue()
        for changed in ({"XDG_CONFIG_HOME": str(self.ws / "none")}, {"GH_TOKEN": "gho_other"}):
            with self.subTest(changed=list(changed)):
                run = self.epc("issue", "view", f"{REPO}#18", ok=False, env=changed)
                self.assertEqual(run.returncode, 1)
                self.assertIn("#cloud-sessions", run.stderr)
                self.assertNotRegex(run.stderr, "gh auth|agent setup")

    def test_as_the_account_a_feature_goes_from_its_plan_to_a_ready_pr(self) -> None:
        path = self.ws / "epicycle.json"
        config = {**json.loads(path.read_text()), "agent": {"account": "octo-agent"}}
        path.write_text(json.dumps(config))
        self.host.account()
        self.host.stored = "gho_stored"
        self.act_as({"EPICYCLE_AGENT": "1"})
        issue, pull = self.ready()

        self.assertRegex(
            self.body(f"/repos/{REPO}/issues/{issue}"), r"(?m)^- Owner: `octo-agent/[0-9a-f]{8}`$"
        )
        for held in (self.host.issues[REPO][issue], self.host.pulls[REPO][pull]):
            self.assertEqual(held["user"]["login"], "octo-agent")
        self.assertEqual(
            git("log", "-1", "--format=%an <%ae>", "feat/x", cwd=self.ws / ".remotes" / "repo.git"),
            "octo-agent <4200+octo-agent@users.noreply.github.com>",
        )
        written = {
            auth
            for method, path, auth in self.host.authorizations
            if method != "GET" and path != "/stub/gh"
        }
        self.assertEqual(written, {"Bearer gho_account"})
