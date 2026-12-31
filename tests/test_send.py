"""A feature of a repo with an upstream: its base, epc feature ready and epc feature send."""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import urllib.parse
from collections.abc import Generator
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "lib"))
from hoststub import METHODS  # noqa: E402
from hoststub import land  # noqa: E402
from hoststub import orchestrator  # noqa: E402
from test_tracking import ENV  # noqa: E402
from test_tracking import GITCONFIG  # noqa: E402
from test_tracking import REPO  # noqa: E402
from test_tracking import HostCase  # noqa: E402
from test_tracking import epc_env  # noqa: E402
from test_tracking import git  # noqa: E402

from epicycle import body  # noqa: E402
from epicycle import config  # noqa: E402
from epicycle import history  # noqa: E402
from epicycle import items  # noqa: E402
from epicycle import plan  # noqa: E402
from epicycle import provider  # noqa: E402
from epicycle import review  # noqa: E402
from epicycle import send  # noqa: E402
from epicycle import tracking  # noqa: E402
from epicycle import worktree  # noqa: E402
from epicycle.git import Failure  # noqa: E402


def add_upstream(case: HostCase) -> Path:
    """Lists up/repo as the upstream of the workspace's repo; returns its bare repository."""
    upstream = case.ws / ".remotes" / "up.git"
    git("clone", "-q", "--bare", str(case.ws / ".remotes" / "repo.git"), str(upstream), cwd=case.ws)
    data = json.loads((case.ws / "epicycle.json").read_text())
    data["repos"]["repo"]["remotes"]["upstream"] = "https://github.com/up/repo.git"
    (case.ws / "epicycle.json").write_text(json.dumps(data))
    primary = case.ws / "main" / "repo"
    git("remote", "add", "upstream", str(upstream), cwd=primary)
    sent = "+refs/epicycle/sent/*:refs/epicycle/sent/*"
    git("config", "--add", "remote.origin.fetch", sent, cwd=primary)
    case.host.repo(REPO, parent="up/repo")
    case.host.repo("up/repo")
    case.host.fork_remotes(REPO, case.ws / ".remotes" / "repo.git", upstream)
    return upstream


class UpstreamCase(HostCase):
    """The feature feat/x of issue 12, started in a repo whose entry lists the upstream up/repo."""

    def setUp(self) -> None:
        super().setUp()
        self.workspace("repo")
        self.primary = self.ws / "main" / "repo"
        self.origin = self.ws / ".remotes" / "repo.git"
        self.upstream = add_upstream(self)
        self.host.feature(REPO, 12, "feat/x")
        self.epc("feature", "start", "feat/x")
        self.feature = self.ws / "feat/x" / "repo"

    def list_upstream(self, url: str | None) -> None:
        """Lists url as the repo's upstream; None drops the upstream from its entry."""
        data = json.loads((self.ws / "epicycle.json").read_text())
        data["repos"]["repo"]["remotes"].pop("upstream")
        if url:
            data["repos"]["repo"]["remotes"]["upstream"] = url
        (self.ws / "epicycle.json").write_text(json.dumps(data))

    def head(self, ref: str = "feat/x") -> str:
        return git("rev-parse", ref, cwd=self.primary)

    def advance(self, remote: Path, name: str, message: str = "") -> str:
        """Pushes a commit of the file name to the default branch of remote; returns it."""
        scratch = Path(tempfile.mkdtemp(dir=self.ws)) / "scratch"
        git("clone", "-q", str(remote), str(scratch), cwd=self.ws)
        sha = self.commit(scratch, message or f"feat: add {name}", name=name)
        git("push", "-q", "origin", "main", cwd=scratch)
        return sha

    def work(self, name: str = "work.txt", message: str = "feat: work") -> str:
        """Pushes a commit of the file name to the feature; returns it."""
        sha = self.commit(self.feature, message, name=name)
        git("push", "-q", "-u", "origin", "feat/x", cwd=self.feature)
        return sha


class BaseTest(UpstreamCase):
    def test_epc_feature_merge_takes_upstreams_default_branch_and_no_commit_of_the_forks(
        self,
    ) -> None:
        self.work()
        fork, taken = self.advance(self.origin, "fork.txt"), self.advance(self.upstream, "up.txt")
        self.epc("feature", "merge", "feat/x")
        held = git("rev-list", "feat/x", cwd=self.primary).split()
        self.assertIn(taken, held)
        self.assertNotIn(fork, held)
        run = self.epc("feature", "merge", "feat/x", "main", ok=False)
        self.assertIn("already has upstream/main", run.stderr)
        shown = self.epc("review", "view", "12").stdout
        self.assertIn(f"range: {taken[:12]}..{self.head()[:12]}\n", shown)

    def test_the_base_listed_for_work_is_upstreams_in_place_of_origins_default_branch_only(
        self,
    ) -> None:
        self.work()
        ws = config.load_workspace(self.ws)
        with mock.patch.dict(os.environ, epc_env(ENV), clear=True):
            for named, listed in (
                ("main", "upstream/main"),
                ("origin/main", "upstream/main"),
                ("upstream/main", "upstream/main"),
                ("feat/x", "feat/x"),
            ):
                with self.subTest(named):
                    found = worktree.base_of(self.primary, "repo", named)
                    self.assertEqual(history.listed_base(ws, "repo", *found)[0], listed)
            for url in ("https://git.example.invalid/up/repo.git", None):
                with self.subTest(url):
                    self.list_upstream(url)
                    ws = config.load_workspace(self.ws)
                    found = worktree.base_of(self.primary, "repo", "main")
                    self.assertEqual(history.listed_base(ws, "repo", *found), found)

    def test_an_open_pr_in_the_fork_is_judged_against_its_own_base(self) -> None:
        sha = self.work()
        self.host.pull(
            REPO, 13, "alice", head="feat/x", draft=True, sha=sha, mergeable=None, body="Closes #12"
        )
        self.advance(self.origin, "work.txt")
        run = self.epc("pr", "ready", "13", ok=False)
        self.assertIn("conflicts with main in work.txt", run.stderr)


class ReadyCase(UpstreamCase):
    """feat/x with one reviewed and checked commit on origin, its tasks done and its message set."""

    def setUp(self) -> None:
        super().setUp()
        self.host.set_status(REPO, 12, "In progress")
        self.host.end_tasks(REPO, 12)
        self.write("feat: a feature\n\nIt works, closes #7.")
        self.pass_gates(self.work())

    def pass_gates(self, sha: str) -> None:
        git("config", "branch.feat/x.epc-checked", sha, cwd=self.primary)
        self.host.review_record(REPO, 12, sha)

    def text(self) -> str:
        return self.host.issues[REPO][12]["body"]

    def write(self, message: str) -> None:
        """Puts message under Upstream, in place of the one there."""
        tasks = self.text()[self.text().index("## Tasks") :]
        ahead = self.text().partition("## Upstream")[0].partition("## Tasks")[0]
        section = f"## Upstream\n\n```\n{message}\n```\n\n"
        self.host.edit(REPO, 12, body=f"{ahead}{section}{tasks}")

    def assigned(self) -> list[str]:
        return [held["login"] for held in self.host.issues[REPO][12]["assignees"]]

    def ready(self, **env: str) -> str:
        """What epc feature ready prints, or its refusal, run in this process."""
        out, held = io.StringIO(), os.getcwd()
        os.chdir(self.ws)
        try:
            with mock.patch.dict(
                os.environ, epc_env({**ENV, **self.host.env(), **env}), clear=True
            ):
                provider.MERGED.clear()
                tracking.SENT.clear()
                send.ready("feat/x", cwd=self.ws, out=out)
        except Failure as error:
            return f"refused: {error}"
        finally:
            os.chdir(held)
        return out.getvalue()

    def asked(self) -> str | None:
        (item,) = [text for text in body.boxes(self.text())[0] if "**Send.**" in text] or [None]
        return item

    def assert_refused(self, *parts: str, **env: str) -> None:
        """The gate named by parts refuses, and the issue stays as it was."""
        self.host.writes.clear()
        said = self.ready(**env)
        self.assertTrue(said.startswith("refused: "), said)
        for part in parts:
            self.assertIn(part, said)
        # The mint of the app's token and a read of gh's login are no write on the issue.
        reads = ("/access_tokens", "/stub/gh")
        writes = [path for path, _ in self.host.writes if not path.endswith(reads)]
        self.assertEqual(writes, [])

    def sent_pull(self, sha: str, number: int = 5, author: str = "alice", **fields: Any) -> None:
        """A PR in up/repo from send/feat/x of the fork, at sha; the user's PR 5 by default."""
        closed = fields.pop("closed_at", None)
        fields |= {"head": "send/feat/x", "head_repo": REPO, "sha": sha}
        self.host.pull("up/repo", number, author, **fields)
        if closed:
            self.host.pulls["up/repo"][number]["closed_at"] = closed


class ReadyTest(ReadyCase):
    def test_epc_feature_ready_asks_the_user_to_send_the_change_past_upstream_once(self) -> None:
        self.advance(self.origin, "fork.txt")
        start = self.head("upstream/main")
        said = self.ready()
        item = self.asked()
        assert item is not None, said
        page = f"https://github.com/{REPO}/compare/{start}...{self.head()}"
        self.assertIn(f"]({page})", item)
        self.assertIn("`epc feature send feat/x`", item)
        self.assertEqual(self.assigned(), ["alice"])
        self.assertEqual(self.host.status_name(REPO, 12), "In review")
        self.host.writes.clear()
        self.ready()
        self.assertEqual(self.host.writes, [])
        with self.subTest("an edit of the message leaves the item"):
            self.write("feat: the user's words")
            self.host.writes.clear()
            self.ready()
            self.assertEqual((self.asked(), self.host.writes), (item, []))

    def test_epc_feature_ready_refuses_before_a_write_where_the_workspace_names_no_user(
        self,
    ) -> None:
        path = self.ws / "epicycle.json"
        data = json.loads(path.read_text())
        del data["user"]
        path.write_text(json.dumps(data))
        self.assert_refused('"user": ')

    def test_a_gate_that_fails_later_takes_the_item_and_the_assignment_away(self) -> None:
        self.ready()
        self.write("feat: a feature\n\nTask: #12.1")
        self.pass_gates(self.work("more.txt"))
        said = self.ready()
        self.assertIn("epc issue edit 12 ", said)
        self.assertEqual((self.asked(), self.assigned()), (None, []))
        self.assertEqual(self.host.status_name(REPO, 12), "In progress")
        self.assertTrue(self.ready().startswith("refused: "))
        self.write("feat: a feature")
        self.ready()
        self.assertIn(self.head(), self.asked() or "")

    def test_another_open_item_keeps_the_assignment_as_the_item_send_goes(self) -> None:
        self.ready()
        self.host.edit(REPO, 12, body=body.put_need(self.text(), "Question", "Which?"))
        self.assertIn("Which?", self.ready())
        self.assertEqual((self.asked(), self.assigned()), (None, ["alice"]))

    def test_an_upstream_left_unread_keeps_the_item(self) -> None:
        self.ready()
        item = self.asked()
        git("remote", "set-url", "upstream", str(self.ws / "gone.git"), cwd=self.primary)
        self.assert_refused("gone.git")
        self.assertEqual((self.asked(), self.assigned()), (item, ["alice"]))

    def test_an_upstream_left_unread_keeps_no_item_for_an_earlier_commit(self) -> None:
        self.ready()
        self.work("more.txt")
        git("remote", "set-url", "upstream", str(self.ws / "gone.git"), cwd=self.primary)
        self.assertIn("no longer asks", self.ready())
        self.assertEqual((self.asked(), self.assigned()), (None, []))
        self.pass_gates(self.head())
        self.assert_refused("gone.git")

    def bases_at_fault(self) -> tuple[str, ...]:
        """Base lines that name no branch, another repo's issue, no issue
        and a branch that two issues name."""
        for number in (15, 16):
            self.host.feature(REPO, number, "feat/dup")
        return "`feat/gone`", "owner/other#3", "#999", "`feat/dup`"

    def test_a_base_at_fault_takes_the_item_away_and_refuses_without_it(self) -> None:
        text = self.text()
        for base in self.bases_at_fault():
            with self.subTest(base):
                self.host.edit(REPO, 12, body=text)
                self.ready()
                self.assertIsNotNone(self.asked())
                self.host.edit(REPO, 12, body=f"- Base: {base}\n\n{self.text()}")
                self.assertIn(base.strip("`"), self.ready())
                self.assertEqual((self.asked(), self.assigned()), (None, []))
                self.assert_refused(base.strip("`"), "run `epc issue edit 12 ")

    def test_another_features_base_at_fault_holds_nothing_back(self) -> None:
        text = self.text()
        self.host.feature(REPO, 14, "feat/y")
        other = self.host.issues[REPO][14]["body"]
        for base in self.bases_at_fault():
            with self.subTest(base):
                self.host.edit(REPO, 12, body=text)
                self.host.edit(REPO, 14, body=f"- Base: {base}\n\n{other}")
                self.ready()
                self.assertIsNotNone(self.asked())

    def test_a_feature_asked_for_keeps_its_item_when_another_feature_takes_its_commits(
        self,
    ) -> None:
        shared = self.head()
        self.pass_gates(self.work("more.txt"))
        self.ready()
        item = self.asked()
        self.assertIsNotNone(item)
        self.host.feature(REPO, 14, "feat/y")
        git("push", "-q", "origin", f"{shared}:refs/heads/feat/y", cwd=self.primary)
        self.ready()
        self.assertEqual(self.asked(), item)

    def test_a_feature_of_one_task_is_asked_for_on_its_task_review(self) -> None:
        self.advance(self.upstream, "up.txt")
        git("fetch", "-q", "upstream", cwd=self.primary)
        git("reset", "-q", "--hard", "upstream/main", cwd=self.feature)
        sha = self.commit(self.feature, "feat: work\n\nTask: #12.1")
        git("push", "-q", "-f", "origin", "feat/x", cwd=self.feature)
        self.pass_gates(sha)
        text = self.text().replace(f"\n- [x] `#12.2` Second: {'0' * 12}", "")
        self.host.edit(REPO, 12, body=text.replace("0" * 12, sha[:12]))
        change = review.commit_change(self.primary, sha)
        self.host.review_record(REPO, 12, sha, review="#12.1", change=change)
        self.ready()
        self.assertIsNotNone(self.asked())

    def test_an_item_added_since_the_gates_keeps_the_item_send_out(self) -> None:
        text = body.put_need(self.text(), "Question", "Which?")
        with self.assertRaisesRegex(ValueError, "Which.*run `again` again"):
            send.put(text, "Read it", "again")

    def test_another_orchestrators_feature_refuses_its_item_and_assignment_kept(self) -> None:
        self.ready()
        self.work("more.txt")
        self.host.app(installed=True)
        orchestrator(self.ws)
        self.host.edit(REPO, 12, body=f"- Owner: `agents[bot]/00000000`\n\n{self.text()}")
        self.assert_refused("agents[bot]/00000000", **self.host.app_env())

    def test_an_open_pr_of_the_branch_refuses(self) -> None:
        self.host.pull(REPO, 13, "alice", head="feat/x", draft=True, sha=self.head())
        self.assert_refused(f"`gh api -X PATCH repos/{REPO}/pulls/13 -f state=closed`")

    def test_commits_of_another_feature_refuse_until_upstream_holds_them(self) -> None:
        self.host.feature(REPO, 14, "feat/y")
        self.epc("feature", "start", "feat/y")
        other = self.ws / "feat/y" / "repo"
        self.commit(other, "feat: other", name="other.txt")
        git("push", "-q", "-u", "origin", "feat/y", cwd=other)
        self.epc("feature", "merge", "feat/x", "feat/y")
        self.pass_gates(self.head())
        self.assert_refused(f"commits of {REPO}#14, feat/y")
        with self.subTest("the other feature's base is at fault"):
            text = self.host.issues[REPO][14]["body"]
            self.host.edit(REPO, 14, body=f"- Base: owner/other#3\n\n{text}")
            self.assert_refused(f"commits of {REPO}#14, feat/y")
        git("push", "-q", str(self.upstream), "feat/y:main", cwd=other)
        self.ready()
        self.assertIsNotNone(self.asked())

    def test_an_unfinished_task_refuses_and_leaves_the_issue_as_it_was(self) -> None:
        self.host.edit(REPO, 12, body=self.text().replace(f"Second: {'0' * 12}", "Second: Planned"))
        self.host.edit(REPO, 12, body=self.text().replace("- [x] `#12.2`", "- [ ] `#12.2`"))
        self.assert_refused("repo#12.2 Planned")

    def test_epc_feature_ready_names_the_feature_that_waits_for_it_in_return(self) -> None:
        self.host.feature("owner/lib", 3, "feat/y")
        text = self.host.issues["owner/lib"][3]["body"]
        section = "\n\n## `#3.2` Second\n\n- **Waits for**: owner/repo#12.1"
        self.host.edit("owner/lib", 3, body=text + section)
        section = "\n\n## `#12.2` Second\n\n- **Waits for**: owner/lib#3.1"
        self.host.edit(REPO, 12, body=self.text() + section)
        self.assertIn("owner/lib#3", self.ready())
        self.assertIsNotNone(self.asked())

    def test_an_open_feature_of_another_repo_that_a_task_waits_for_refuses_until_it_closes(
        self,
    ) -> None:
        self.host.feature("owner/lib", 3, "feat/y")
        section = "\n\n## `#12.2` Second\n\n- **Waits for**: owner/lib#3.1"
        self.host.edit(REPO, 12, body=self.text() + section)
        self.assert_refused("owner/lib#3 is open")
        self.host.edit("owner/lib", 3, state="closed")
        self.ready()
        self.assertIsNotNone(self.asked())

    def test_a_conflict_with_upstream_refuses_where_the_fork_lags(self) -> None:
        self.advance(self.upstream, "work.txt")
        self.assert_refused(
            "conflicts with upstream/main in work.txt", "run `epc feature merge feat/x`"
        )

    def squashed(self, parent: str, head: str, sha: str | None = None) -> str:
        """Squash-merges the commit parent, as PR 11 of head, into main of origin and upstream.
        sha: the commit parent names, where it is a ref."""
        scratch = Path(tempfile.mkdtemp(dir=self.ws)) / "scratch"
        git("clone", "-q", str(self.origin), str(scratch), cwd=self.ws)
        git("merge", "-q", "--squash", parent, cwd=scratch)
        squash = self.commit(scratch, "feat: parent (#11)", name="squash.txt")
        git("push", "-q", "origin", "main", cwd=scratch)
        git("push", "-q", str(self.upstream), "main", cwd=scratch)
        self.host.pull(
            REPO, 11, "alice", head=head, merged=True, sha=sha or parent, merge_commit=squash
        )
        self.host.stamp(REPO, 11, "2999-01-01T00:00:00Z")
        return squash

    def test_a_branch_origin_lacks_refuses(self) -> None:
        git("push", "-q", "origin", ":feat/x", cwd=self.feature)
        self.assert_refused("origin has no branch feat/x")

    def test_a_base_other_than_the_default_branch_refuses(self) -> None:
        git("push", "-q", "origin", "main:feat/base", cwd=self.primary)
        self.host.edit(REPO, 12, body=f"- Base: `feat/base`\n\n{self.text()}")
        self.assert_refused("feat/base, not upstream/main")

    def test_a_base_past_its_squash_merged_pr_gives_way_to_upstreams_default_branch(self) -> None:
        scratch = Path(tempfile.mkdtemp(dir=self.ws)) / "base"
        git("clone", "-q", str(self.origin), str(scratch), cwd=self.ws)
        git("checkout", "-q", "-b", "feat/base", cwd=scratch)
        merged = self.commit(scratch, "feat: base", name="base.txt")
        git("push", "-q", "origin", "feat/base", cwd=scratch)
        self.squashed("origin/feat/base", "feat/base", merged)
        self.branch_at("feat/base", self.commit(scratch, "feat: later", name="later.txt"))
        git("push", "-q", "origin", "feat/base", cwd=scratch)
        self.host.edit(REPO, 12, body=f"- Base: `feat/base`\n\n{self.text()}")
        self.ready()
        self.assertIsNotNone(self.asked())
        with self.subTest("epc next goes on where the primary holds no copy of upstream"):
            self.host.edit(REPO, 12, body=body.drop_need(self.text(), "Send"))
            self.host.pull(*(REPO, 13, "alice", "feat/base", "feat/x"), draft=True, sha=self.head())
            git("remote", "remove", "upstream", cwd=self.primary)
            self.assertIn("run `epc sync`", self.epc("next").stdout)

    def test_an_issue_without_a_message_refuses(self) -> None:
        for text in (
            self.text().replace("```\n", ""),
            self.text().replace("## Upstream", "## Message"),
        ):
            with self.subTest(text):
                self.host.edit(REPO, 12, body=text)
                self.assert_refused("under `## Upstream`", "run `epc issue edit 12 ")

    def test_a_task_trailer_in_the_message_refuses(self) -> None:
        self.write("Rework the parser.\n\nTask: #12.1")
        self.assert_refused("`Task:`", "run `epc issue edit 12 ")

    def test_an_upstream_pr_with_the_features_files_takes_the_item_away_until_a_new_commit(
        self,
    ) -> None:
        self.ready()
        self.sent_pull(self.head("feat/x~1"))
        self.assertIn("already asks", self.ready())
        for state, kept in (("closed", True), ("open", False)):
            with self.subTest(state):
                closed = "2999-01-01T00:00:00Z" if state == "closed" else None
                self.sent_pull(self.head(), state=state, closed_at=closed)
                self.ready()
                self.assertEqual(self.asked() is not None, kept)
                self.assertEqual(self.assigned(), ["alice"] if kept else [])
                self.assertEqual(self.host.status_name(REPO, 12), "In review")
        self.assert_refused("up/repo#5")
        self.pass_gates(self.work("more.txt"))
        self.ready()
        self.assertIn(self.head(), self.asked() or "")

    def test_the_pr_that_counts_is_an_open_one_then_the_newest_merged_then_the_newest_closed(
        self,
    ) -> None:
        head = self.head()
        later, earlier = "2999-01-01T00:00:00Z", "2000-01-01T00:00:00Z"
        opened: dict[str, Any] = {}
        drafted: dict[str, Any] = {"draft": True}
        before: dict[str, Any] = {"merged": True, "closed_at": earlier}
        merged: dict[str, Any] = {"merged": True, "closed_at": later}
        closed: dict[str, Any] = {"state": "closed", "closed_at": later}
        for name, first, second, author, counts in (
            ("by another account", closed, opened, "mallory", 5),
            ("before the issue opened", closed, before, "alice", 5),
            ("open, closed", opened, closed, "alice", 5),
            ("open, merged", drafted, merged, "alice", 5),
            ("merged, open", merged, opened, "alice", 6),
            ("merged, closed", merged, closed, "alice", 5),
            ("merged, merged", merged, merged, "alice", 6),
            ("closed, closed", closed, closed, "alice", 6),
        ):
            with self.subTest(name):
                self.host.pulls["up/repo"] = {}
                self.sent_pull(head, **first)
                self.sent_pull(head, number=6, author=author, **second)
                self.assertEqual(self.found_pull(), counts)

    def found_pull(self) -> int | None:
        ws = config.load_workspace(self.ws)
        with mock.patch.dict(os.environ, epc_env({**ENV, **self.host.env()}), clear=True):
            host, own = tracking.served(ws, "repo")
            assert host is not None
            session = provider.user_session(host)
            issue = tracking.read_feature(tracking.Issues(session, [own]), "feat/x", own)
            assert issue is not None
            pull = tracking.sent_pull(session, ws, "repo", issue)
        return pull.number if pull else None

    def test_upstreams_prs_left_unread_refuse_only_where_a_rerun_can_read_them(self) -> None:
        self.host.deny("/repos/up/repo/pulls", 502)
        self.assert_refused("502")
        text = self.text()
        self.host.app(installed=[REPO])
        orchestrator(self.ws)
        app = {**self.host.app_env(), "GH_TOKEN": ""}
        for name, status, env in (("refused", 404, {}), ("no user token", None, app)):
            with self.subTest(name):
                self.host.edit(REPO, 12, body=text)
                self.host.deny("/repos/up/repo/pulls", status)
                self.ready(**env)
                self.assertIn(self.head(), self.asked() or "")

    def test_a_repo_without_an_upstream_refuses_naming_epc_pr_ready(self) -> None:
        self.list_upstream(None)
        self.assert_refused("run `epc pr ready <pr>`")


class CloudTest(ReadyCase):
    """ReadyCase, each command run in one cloud session of the account."""

    def setUp(self) -> None:
        self.cloud: dict[str, str] = {}
        super().setUp()

    def epc(
        self, *args: str, ok: bool | None = True, env: Mapping[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        if not self.cloud:
            stubs = self.ws / ".stubs"
            stubs.mkdir()
            self.host.permission(REPO, "octo-agent", "write")
            self.cloud = {"PATH": self.host.cli(stubs), **self.host.cloud_env("cse_first")}
        return super().epc(*args, ok=ok, env={**self.cloud, **(env or {})})

    def test_a_task_starts_and_files_that_an_open_upstream_pr_has_take_no_second_send(
        self,
    ) -> None:
        self.sent_pull(self.head())
        self.assert_refused("up/repo#5", **self.cloud)
        self.host.edit(REPO, 12, body=f"{self.text()}\n- [ ] `#12.3` Third: Planned")
        run = self.epc("task", "start", "repo#12.3")
        self.assertNotIn("cannot read", run.stdout + run.stderr)
        reads = {auth for _, path, auth in self.host.authorizations if "/up/repo/" in path}
        self.assertEqual(reads, {"Bearer gho_account"})


class SendCase(ReadyCase):
    """feat/x with its item Send; the user's git and gh in a terminal."""

    def setUp(self) -> None:
        super().setUp()
        self.ready()
        self.host.writes.clear()
        self.opened: list[str] = []

    def send(
        self,
        branch: str = "feat/x",
        env: Mapping[str, str | None] | None = None,
        answer: str = "y",
        terminal: bool = True,
    ) -> str:
        """What epc feature send prints, or its refusal, run in this process.
        env: variables to set, or to drop where None. answer: what the user types.
        opened gets each page it opens, status its exit status."""
        given = {**ENV, **self.host.env(), "CLAUDECODE": None, **(env or {})}
        kept = {name: value for name, value in given.items() if value is not None}
        out = io.StringIO()
        with (
            mock.patch.dict(os.environ, epc_env(kept), clear=True),
            mock.patch("webbrowser.open", self.opened.append),
            mock.patch("sys.stdin", mock.Mock(isatty=lambda: terminal)),
            mock.patch("builtins.input", lambda: answer),
            contextlib.redirect_stdout(out),
        ):
            tracking.SENT.clear()
            try:
                self.status = send.send(branch, cwd=self.ws, out=out)
            except Failure as error:
                return f"refused: {error}"
        return out.getvalue()

    def pushed(self, branch: str = "feat/x") -> str:
        """Origin's commit of the send branch; empty for none."""
        found = git(
            "for-each-ref", "--format=%(objectname)", f"refs/heads/send/{branch}", cwd=self.origin
        )
        return found

    def assert_unsent(self, *parts: str, env: Mapping[str, str | None] | None = None) -> None:
        said = self.send(env=env)
        self.assertTrue(said.startswith("refused: "), said)
        for part in parts:
            self.assertIn(part, said)
        self.assertEqual((self.pushed(), self.opened), ("", []))

    def form(self) -> tuple[str, dict[str, str]]:
        """(the address of the one page opened, its query)."""
        (page,) = self.opened
        address, _, query = page.partition("?")
        return address, dict(urllib.parse.parse_qsl(query))

    def configured(self, *entries: tuple[str, str]) -> dict[str, str]:
        found = {"GIT_CONFIG_COUNT": str(len(entries))}
        for at, (key, value) in enumerate(entries):
            found |= {f"GIT_CONFIG_KEY_{at}": key, f"GIT_CONFIG_VALUE_{at}": value}
        return found


class SendTest(SendCase):
    def test_a_send_pushes_one_commit_of_the_user_on_upstreams_and_opens_the_form(self) -> None:
        self.advance(self.origin, "fork.txt")
        start = self.head("upstream/main")
        self.advance(self.upstream, "up.txt")
        item = self.asked()
        user = {
            f"GIT_{role}_{part}": value
            for role in ("AUTHOR", "COMMITTER")
            for part, value in (("NAME", "Alice Doe"), ("EMAIL", "alice@example.invalid"))
        }
        said = self.send(env=user)
        made = self.pushed()
        self.assertEqual(git("rev-parse", f"{made}^@", cwd=self.origin), start)
        self.assertEqual(
            git("rev-parse", f"{made}^{{tree}}", cwd=self.origin), self.head("feat/x^{tree}")
        )
        name = "Alice Doe <alice@example.invalid>"
        self.assertEqual(
            git("log", "-1", "--format=%an <%ae>%n%cn <%ce>", made, cwd=self.origin),
            f"{name}\n{name}",
        )
        message = git("log", "-1", "--format=%B", made, cwd=self.origin)
        self.assertEqual(
            message, f"feat: a feature\n\nIt works, closes #7.\n\nSigned-off-by: {name}"
        )
        for part in (name, message, "work.txt"):
            self.assertIn(part, said.partition("[y/N]")[0])
        page = "https://github.com/up/repo/compare/main...owner:send/feat/x"
        self.assertEqual(self.form(), (page, {"quick_pull": "1"}))
        with self.subTest("a second run pushes nothing and opens the form again"):
            self.opened.clear()
            self.write("feat: another title")
            again = self.send(answer="n")
            self.assertNotIn("another title", again)
            for part in (name, message):
                self.assertIn(part, again.partition("https://")[0])
            self.write("feat: a feature\n\nIt works, closes #7.")
            self.assertEqual(self.pushed(), made)
            self.assertEqual(self.form()[0], page)
        with self.subTest("the issue stays as it was"):
            self.assertEqual(self.host.writes, [])
            self.ready()
            self.assertEqual((self.asked(), self.assigned()), (item, ["alice"]))

    def test_epc_next_names_no_step_after_a_send_before_its_pr(self) -> None:
        self.send()
        self.assertNotIn("feat/x", self.epc("next").stdout)

    def test_a_send_without_a_yes_or_a_terminal_pushes_nothing(self) -> None:
        for answer in ("", "n", "yep"):
            with self.subTest(answer):
                self.send(answer=answer)
                self.assertEqual((self.status, self.pushed(), self.opened), (1, "", []))
        said = self.send(terminal=False)
        self.assertRegex(said, "^refused: .*`epc feature send feat/x`")
        self.assertEqual(self.pushed(), "")

    def test_upstreams_prs_the_user_cannot_read_refuse_naming_their_page(self) -> None:
        self.host.deny("/repos/up/repo/pulls", 404)
        self.assert_unsent("https://github.com/up/repo/pulls")

    def test_characters_that_hide_text_show_as_escapes(self) -> None:
        self.write("feat: a feature\n\nsafe \u202e text")
        shown = self.send(answer="n")
        self.assertIn("safe \\u202e text", shown)
        self.assertNotIn("\u202e", shown)

    def test_the_sign_off_is_the_last_line_and_joins_the_messages_trailers(self) -> None:
        signoff = f"Signed-off-by: {ENV['GIT_COMMITTER_NAME']} <{ENV['GIT_COMMITTER_EMAIL']}>"
        other = "Co-authored-by: Bob <bob@example.invalid>"
        with mock.patch.dict(os.environ, epc_env(ENV), clear=True):
            for end, gap in (
                ("#7 is fixed here.", "\n\n"),
                ("Closes:\n#7", "\n\n"),
                ("; and more", "\n\n"),
                ("Conflicts:\n\twork.txt", "\n\n"),
                (other, "\n"),
                (f"{signoff}\n{other}", "\n"),
            ):
                with self.subTest(end):
                    message = f"feat: a feature\n\nIt works.\n\n{end}"
                    made = send.commit(self.primary, "feat/x", ["feat/x"], message)
                    said = git("log", "-1", "--format=%B", made, cwd=self.primary)
                    self.assertEqual(said, f"{message}{gap}{signoff}")

    def test_a_second_block_is_the_forms_description_unless_the_address_grows_too_long(
        self,
    ) -> None:
        template = "## What & why\n\n- [x] Tested: 100%"
        self.write(f"feat: a feature\n```\n\n```markdown\n{template}")
        self.send()
        self.assertEqual(self.form()[1]["body"], template)
        message = git("log", "-1", "--format=%B", self.pushed(), cwd=self.origin)
        self.assertEqual(message.splitlines()[0], "feat: a feature")
        self.assertNotIn("Tested", message)
        self.opened.clear()
        self.write("feat: a feature\n```\n\n```\n" + "x" * 8000)
        self.assertIn("second block", self.send())
        self.assertEqual(self.form()[1], {"quick_pull": "1"})

    def test_an_open_upstream_pr_prints_its_page_and_opens_no_form(self) -> None:
        self.send()
        self.opened.clear()
        self.sent_pull(self.pushed(), draft=True)
        self.assertIn("https://github.com/up/repo/pull/5\n", self.send())
        self.assertEqual(self.opened, [])
        with self.subTest("once the PR is closed, the form opens again"):
            self.sent_pull(self.pushed(), state="closed", closed_at="2999-01-01T00:00:00Z")
            self.send()
            self.assertIn("/compare/", self.form()[0])

    def test_a_moved_branch_and_an_issue_without_the_item_refuse_naming_epc_feature_ready(
        self,
    ) -> None:
        moved = self.work("more.txt")
        self.assert_unsent(moved[:12], "`epc feature ready feat/x`")
        self.host.edit(REPO, 12, body=body.drop_need(self.text(), "Send"))
        self.assert_unsent("`epc feature ready feat/x`")

    def test_a_message_the_user_emptied_refuses(self) -> None:
        self.write("")
        self.assert_unsent("under `## Upstream`")

    def test_a_send_branch_without_a_commit_of_the_feature_refuses_and_stays(self) -> None:
        other = self.advance(self.origin, "other.txt")
        git("update-ref", "refs/heads/send/feat/x", other, cwd=self.origin)
        page = f"https://github.com/{REPO}/branches/"
        self.assertRegex(self.send(), f"^refused: .*{page}")
        self.assertEqual((self.pushed(), self.opened), (other, []))

    def test_commit_gpgsign_signs_the_commit_and_a_failed_signature_pushes_nothing(self) -> None:
        gpg = self.ws / "gpg"
        signs = (("commit.gpgSign", "true"), ("gpg.program", str(gpg)))
        gpg.write_text("#!/bin/sh\necho no secret key >&2\nexit 1\n")
        gpg.chmod(0o755)
        self.assert_unsent("no secret key", env=self.configured(*signs))
        gpg.write_text(
            "#!/bin/sh\ncat >/dev/null\n"
            "printf '\\n[GNUPG:] SIG_CREATED D 1 8 00 0 0\\n' >&2\n"
            "printf -- '-----BEGIN PGP SIGNATURE-----\\n\\nstub\\n-----END PGP SIGNATURE-----\\n'\n"
        )
        self.send(env=self.configured(*signs))
        made = git("cat-file", "commit", self.pushed(), cwd=self.origin)
        self.assertIn("\ngpgsig -----BEGIN PGP SIGNATURE-----", made)

    def test_a_user_without_an_email_gets_gits_error(self) -> None:
        settings = GITCONFIG.read_text().replace("useConfigOnly = true", "")
        held = self.ws / "gitconfig"
        held.write_text(settings)
        self.assertNotIn("useConfigOnly", settings)
        # Without user.email git falls back on EMAIL, then on the login and the host's name.
        env = {
            "GIT_CONFIG_GLOBAL": str(held),
            "EMAIL": "guess@example.invalid",
            "GIT_AUTHOR_EMAIL": None,
            "GIT_COMMITTER_EMAIL": None,
        }
        self.assert_unsent("user.email", env=env)

    def test_a_primary_without_the_remote_upstream_refuses_naming_epc_sync(self) -> None:
        git("remote", "remove", "upstream", cwd=self.primary)
        self.assert_unsent("run `epc sync`")

    def test_an_agents_session_refuses_with_the_users_command(self) -> None:
        for name in ("EPICYCLE_AGENT", "CLAUDECODE"):
            with self.subTest(name):
                run = self.epc("feature", "send", "feat/x", ok=False, env={name: "1"})
                self.assertEqual(run.returncode, 1)
                self.assertIn("ask the user to run `epc feature send feat/x`", run.stderr)
                self.assertEqual(self.pushed(), "")

    def test_a_private_term_in_the_message_the_second_block_or_a_file_pushes_nothing(self) -> None:
        (self.ws / ".epicycle").mkdir(exist_ok=True)
        terms = self.ws / ".epicycle" / "private-terms"
        terms.write_text("Secretname\n")
        for name, message in (
            ("message", "feat: a feature\n\nFor secretname."),
            ("second block", "feat: a feature\n```\n\n```\nFor secretname."),
        ):
            with self.subTest(name):
                self.write(message)
                self.assert_unsent("'Secretname'", name)
        self.write("feat: a feature")
        terms.write_text("feat: work\n")
        self.assert_unsent("work.txt", "'feat: work'")
        with self.subTest("the second block of a feature already pushed"):
            terms.write_text("Secretname\n")
            self.send()
            self.opened.clear()
            self.write("feat: a feature\n```\n\n```\nFor secretname.")
            self.assertIn("'Secretname'", self.send())
            self.assertEqual(self.opened, [])

    def test_a_push_that_git_refuses_leaves_no_send_branch(self) -> None:
        hook = self.origin / "hooks" / "pre-receive"
        hook.parent.mkdir(exist_ok=True)
        hook.write_text("#!/bin/sh\necho not today >&2\nexit 1\n")
        hook.chmod(0o755)
        self.assert_unsent("not today")
        self.assertEqual(git("for-each-ref", "refs/remotes/origin/send", cwd=self.primary), "")

    def test_a_commit_that_reaches_the_send_branch_before_the_push_stays(self) -> None:
        other = self.advance(self.origin, "other.txt")

        def overtaken(primary: Path, made: str) -> str:
            git("update-ref", "refs/heads/send/feat/x", other, cwd=self.origin)
            return made

        with mock.patch.object(send, "shown", overtaken):
            self.assertIn("refused: ", self.send())
        self.assertEqual((self.pushed(), self.opened), (other, []))

    def test_two_features_send_side_by_side_each_to_its_own_branch(self) -> None:
        self.host.feature(REPO, 14, "feat/y")
        self.epc("feature", "start", "feat/y")
        other = self.ws / "feat/y" / "repo"
        sha = self.commit(other, "feat: other", name="other.txt")
        git("push", "-q", "-u", "origin", "feat/y", cwd=other)
        page = f"https://github.com/{REPO}/compare/{self.head('main')}...{sha}"
        text = "## Upstream\n\n```\nfeat: other\n```\n"
        self.host.edit(REPO, 14, body=body.put_need(text, "Send", f"Read [it]({page})"))
        self.send()
        first = self.pushed()
        self.send("feat/y")
        self.assertEqual(self.pushed(), first)
        for branch, names in (("feat/x", "work.txt"), ("feat/y", "other.txt")):
            commit = self.pushed(branch)
            shown = git("diff", "--name-only", f"{commit}^", commit, cwd=self.origin)
            self.assertEqual(shown, names)

    def test_a_second_workspace_sends_a_feature_another_orchestrator_owns(self) -> None:
        self.host.app(installed=True)
        self.host.edit(REPO, 12, body=f"- Owner: `agents[bot]/00000000`\n\n{self.text()}")
        self.second_workspace()
        data = json.loads((self.ws / "epicycle.json").read_text())
        data["repos"]["kit"]["remotes"]["upstream"] = "https://github.com/up/repo.git"
        (self.ws / "epicycle.json").write_text(json.dumps(data))
        git("remote", "add", "upstream", str(self.upstream), cwd=self.ws / "main" / "kit")
        orchestrator(self.ws)
        self.send(env=self.host.app_env())
        self.assertTrue(self.pushed())
        self.assertEqual((len(self.opened), self.host.writes), (1, []))

    def test_nothing_epc_writes_to_the_fork_names_upstreams_repo(self) -> None:
        self.host.edit(REPO, 12, body=body.drop_need(self.text(), "Send"))
        self.host.writes.clear()
        self.ready()
        self.send()
        self.sent_pull(self.pushed())
        self.ready()
        self.assertIsNone(self.asked())
        self.assertNotIn("up/repo", json.dumps(self.host.writes))
        self.assertNotIn("up/repo", git("log", "--all", "--format=%B", cwd=self.origin))


class ReworkCase(SendCase):
    """feat/x sent once, its upstream PR 5 open and its item Send gone."""

    def setUp(self) -> None:
        super().setUp()
        self.send()
        self.first = self.pushed()
        self.sent_pull(self.first)
        self.ready()
        self.opened.clear()

    def again(self, name: str = "more.txt", message: str = "feat: rework") -> str:
        """Commits rework to the feature, and has its item Send put; returns the commit."""
        sha = self.work(name)
        self.hand(message)
        return sha

    def hand(self, message: str) -> None:
        """Has the item Send put for the feature's head, under message."""
        self.pass_gates(self.head())
        self.write(message)
        self.ready()
        self.assertIn(self.head(), self.asked() or "")

    def maintain(self, *command: str, force: bool = False) -> str:
        """Pushes what git makes of command on the send branch, by a maintainer; returns it.
        Without a command, a commit of theirs.txt."""
        scratch = Path(tempfile.mkdtemp(dir=self.ws)) / "send"
        git("clone", "-q", "-b", "send/feat/x", str(self.origin), str(scratch), cwd=self.ws)
        git("config", "user.name", "Kim", cwd=scratch)
        git("config", "user.email", "kim@example.invalid", cwd=scratch)
        git("remote", "add", "upstream", str(self.upstream), cwd=scratch)
        git("fetch", "-q", "upstream", cwd=scratch)
        if command:
            git(*command, cwd=scratch)
        else:
            self.commit(scratch, "fix: a maintainer's", name="theirs.txt")
        git("push", "-q", *["-f"] * force, "origin", "send/feat/x", cwd=scratch)
        made = git("rev-parse", "HEAD", cwd=scratch)
        self.sent_pull(made)
        return made

    def land(self, method: str, base: str = "main", author: str = "alice") -> str:
        """Merges the upstream PR of author into base by method;
        returns the commit the host names as the merge's."""
        scratch = Path(tempfile.mkdtemp(dir=self.ws)) / "land"
        git("clone", "-q", str(self.upstream), str(scratch), cwd=self.ws)
        git("fetch", "-q", str(self.origin), "send/feat/x", cwd=scratch)
        git("checkout", "-q", base, cwd=scratch)
        head = self.pushed()
        merge = land(git, scratch, head, method, "feat: a feature (#5)")
        git("push", "-q", "origin", base, f"{head}:refs/pull/5/head", cwd=scratch)
        closed = "2999-01-01T00:00:00Z"
        self.sent_pull(
            head, author=author, merged=True, merge_commit=merge, closed_at=closed, base=base
        )
        return merge

    def rewrite(self, *command: str) -> str:
        """Pushes with force what git makes of command on the send branch; returns it."""
        return self.maintain(*command, force=True)

    def files(self, commit: str) -> list[str]:
        return git("ls-tree", "--name-only", commit, cwd=self.origin).split()


class ReworkTest(ReworkCase):
    def test_a_later_send_adds_one_commit_of_the_rework_under_the_new_message(self) -> None:
        self.pass_gates(self.work("more.txt"))
        self.assert_refused("`feat: a feature`", "run `epc issue edit 12 ")
        sent = self.head("feat/x~1")
        self.hand("feat: rework")
        self.assertIn(f"/compare/{sent}...{self.head()})", self.asked() or "")
        self.assertIn("https://github.com/up/repo/pull/5\n", self.send())
        made = self.pushed()
        self.assertEqual(git("rev-parse", f"{made}^@", cwd=self.origin), self.first)
        shown = git("diff", "--name-only", self.first, made, cwd=self.origin)
        self.assertEqual(shown, "more.txt")
        title = git("log", "-1", "--format=%s", made, cwd=self.origin)
        self.assertEqual(title, "feat: rework")
        with self.subTest("under another email, the feature takes its rework back"):
            self.sent_pull(made)
            git("rm", "-q", "more.txt", cwd=self.feature)
            git("commit", "-qm", "revert: rework", cwd=self.feature)
            git("push", "-q", cwd=self.feature)
            self.hand("revert: rework")
            email = "new@example.invalid"
            self.send(env={"GIT_AUTHOR_EMAIL": email, "GIT_COMMITTER_EMAIL": email})
            self.assertEqual(git("rev-parse", f"{self.pushed()}^", cwd=self.origin), made)
            self.assertEqual(self.files(self.pushed()), self.files(self.first))
            self.sent_pull(self.pushed())
            self.again("last.txt", "feat: last")

    def test_a_send_after_newer_upstream_commits_is_also_the_merge_of_them(self) -> None:
        self.advance(self.upstream, "earlier.txt")
        taken = self.advance(self.upstream, "up.txt")
        self.epc("feature", "merge", "feat/x")
        self.again()
        stat = self.send().partition("pushed ")[0]
        self.assertIn(" more.txt ", stat)
        self.assertNotIn("up.txt", stat)
        made = self.pushed()
        self.assertEqual(
            git("rev-parse", f"{made}^@", cwd=self.origin).split(), [self.first, taken]
        )
        shown = git("diff", "--name-only", f"{taken}...{made}", cwd=self.origin)
        self.assertEqual(shown.split(), ["more.txt", "work.txt"])

    def test_a_maintainers_commit_refuses_until_one_merge_takes_it_with_later_work(self) -> None:
        merge = "`epc feature merge feat/x send/feat/x`"
        self.again()
        theirs = self.maintain()
        self.assertIn(f"ask the agents to run {merge}", self.send())
        self.assertEqual(self.pushed(), theirs)
        self.assertIn(merge, self.ready())
        self.assertIsNone(self.asked())
        head = self.head()
        self.epc("feature", "merge", "feat/x", "send/feat/x")
        self.assertEqual(git("rev-parse", "feat/x^@", cwd=self.primary).split(), [head, theirs])
        self.assertEqual(self.files("feat/x"), ["more.txt", "theirs.txt", "work.txt"])
        self.hand("feat: rework")
        self.send()
        self.assertEqual(git("rev-parse", f"{self.pushed()}^@", cwd=self.origin), theirs)

    def test_the_feature_keeps_what_it_took_back_of_an_earlier_send_past_a_maintainers_commit(
        self,
    ) -> None:
        self.maintain()
        (self.feature / "work.txt").write_text("another way\n")
        git("commit", "-qam", "refactor: another way", cwd=self.feature)
        git("push", "-q", cwd=self.feature)
        self.epc("feature", "merge", "feat/x", "send/feat/x")
        self.assertEqual((self.feature / "work.txt").read_text(), "another way\n")
        self.assertTrue((self.feature / "theirs.txt").exists())

    def test_a_maintainers_merge_of_upstream_into_the_send_branch_is_theirs_to_take(self) -> None:
        self.advance(self.upstream, "up.txt")
        theirs = self.maintain("merge", "-q", "--no-edit", "upstream/main")
        self.pass_gates(self.work("more.txt"))
        self.assert_refused(theirs[:12], "`epc feature merge feat/x send/feat/x`")
        self.epc("feature", "merge", "feat/x", "send/feat/x")
        self.assertEqual(self.files("feat/x"), ["more.txt", "up.txt", "work.txt"])

    def test_a_maintainers_revert_under_the_senders_name_reaches_the_feature(self) -> None:
        self.work("more.txt")
        # The feature had the files the revert brings back twice before.
        for _ in range(2):
            git("revert", "--no-edit", "HEAD", cwd=self.feature)
        git("push", "-q", cwd=self.feature)
        self.hand("feat: rework")
        self.send()
        second = self.pushed()
        theirs = self.maintain("revert", "--no-edit", "-s", "HEAD")
        self.assertIn("`epc feature merge feat/x send/feat/x`", self.ready())
        sides = (self.primary, self.head(), theirs, "upstream/main")
        pairs = [(self.first, self.head("feat/x~3")), (second, self.head())]
        self.assertEqual(history.sends(*sides), pairs)
        self.assertEqual(history.unmerged_sends(*sides), [theirs])
        self.epc("feature", "merge", "feat/x", "send/feat/x")
        self.assertEqual(self.files("feat/x"), ["work.txt"])

    def test_a_maintainers_commit_before_work_dated_long_ago_is_taken_once(self) -> None:
        theirs = self.maintain()
        self.epc("feature", "merge", "feat/x", "send/feat/x")
        command = "!GIT_COMMITTER_DATE=1980-01-01T00:00:00Z git commit -q --allow-empty -m x"
        for _ in range(9):
            git("-c", f"alias.old={command}", "old", cwd=self.feature)
        held = history.unmerged_sends(self.primary, self.head(), theirs, "upstream/main")
        self.assertEqual(held, [])

    def test_a_rewritten_send_branch_goes_on_after_one_merge(self) -> None:
        for name, command in (
            ("rebased", ("rebase", "-q", "upstream/main")),
            ("amended", ("commit", "-q", "--amend", "-m", "feat: their title")),
        ):
            with self.subTest(name):
                if name != "rebased":
                    self.setUp()
                self.advance(self.upstream, "up.txt")
                self.pass_gates(self.work("more.txt"))
                theirs = self.rewrite(*command)
                self.assert_refused(theirs[:12], "`epc feature merge feat/x send/feat/x`")
                self.epc("feature", "merge", "feat/x", "send/feat/x")
                self.hand("feat: rework")
                self.send()
                self.assertEqual(git("rev-parse", f"{self.pushed()}^", cwd=self.origin), theirs)

    def test_a_send_whose_record_origin_refuses_leaves_the_send_branch(self) -> None:
        self.again()
        hook = self.origin / "hooks" / "update"
        hook.parent.mkdir(exist_ok=True)
        hook.write_text('#!/bin/sh\ncase "$1" in refs/epicycle/*) exit 1 ;; esac\n')
        hook.chmod(0o755)
        said = self.send()
        self.assertTrue(said.startswith("refused: "), said)
        self.assertEqual(self.pushed(), self.first)

    def test_a_send_after_the_upstream_merge_pushes_nothing(self) -> None:
        self.again()
        self.land("squash")
        for left in (self.first, ""):
            with self.subTest(left=left):
                if not left:
                    git("update-ref", "-d", "refs/heads/send/feat/x", cwd=self.origin)
                said = self.send()
                self.assertTrue(said.startswith("refused: "), said)
                self.assertIn("up/repo#5", said)
                self.assertEqual((self.pushed(), self.opened), (left, []))
        with self.subTest("beside a newer PR closed unmerged"):
            closed = "2999-01-01T00:00:00Z"
            self.sent_pull(self.first, number=6, state="closed", closed_at=closed)
            self.assertRegex(self.send(), "^refused: .*up/repo#5")
            self.assertEqual((self.pushed(), self.opened), ("", []))

    def test_rework_goes_out_from_a_primary_without_the_fetch_line_of_the_records(self) -> None:
        def forget() -> None:
            git("config", "--unset-all", "remote.origin.fetch", "epicycle/sent", cwd=self.primary)
            for ref in git(
                "for-each-ref", "--format=%(refname)", "refs/epicycle/sent", cwd=self.primary
            ).split():
                git("update-ref", "-d", ref, cwd=self.primary)

        forget()
        self.again()
        forget()
        self.send()
        self.assertEqual(git("rev-parse", f"{self.pushed()}^@", cwd=self.origin), self.first)

    def test_a_new_feature_on_a_send_branch_upstream_merged_goes_as_one_commit_on_its_base(
        self,
    ) -> None:
        self.land("merge")
        self.epc("sync")
        git("update-ref", "-d", "refs/heads/feat/x", cwd=self.origin)
        # The issue is a new one, opened after the merge.
        self.host.pulls["up/repo"][5]["closed_at"] = "2026-01-02T00:00:00Z"
        self.host.edit(REPO, 12, created_at="2026-01-03T00:00:00Z")
        self.epc("feature", "start", "feat/x")
        with self.subTest("a base without the merge refuses"):
            base = self.head("upstream/main")
            git("reset", "-q", "--hard", f"{base}^1", cwd=self.feature)
            self.pass_gates(self.work("new.txt"))
            self.write("feat: new")
            self.assert_refused(self.first[:12], f"https://github.com/{REPO}/branches/")
            git("rebase", "-q", base, cwd=self.feature)
            git("push", "-q", "-f", "origin", "feat/x", cwd=self.feature)
        self.hand("feat: new")
        self.send()
        self.assertNotEqual(self.pushed(), self.first)
        self.assertEqual(git("rev-parse", f"{self.pushed()}^@", cwd=self.origin), base)


class LandedTest(ReworkCase):
    def test_epc_sync_removes_a_feature_upstream_merged_and_names_the_close(self) -> None:
        for method in METHODS:
            for theirs in (False, True):
                with self.subTest(method, theirs=theirs):
                    if method != METHODS[0] or theirs:
                        self.setUp()
                    self.again()
                    self.send()
                    if theirs:
                        self.maintain()
                    self.land(method)
                    said = self.epc("sync").stdout
                    self.assertFalse(self.feature.exists(), said)
                    self.assertIn(f"`gh api -X PATCH repos/{REPO}/issues/12 -f state=closed`", said)

    def test_a_pr_merged_into_another_branch_of_upstream_ends_the_feature(self) -> None:
        for method in METHODS:
            with self.subTest(method):
                if method != METHODS[0]:
                    self.setUp()
                self.again()
                self.send()
                git("branch", "release", "main", cwd=self.upstream)
                self.land(method, "release")
                self.assertRegex(self.send(), "^refused: .*up/repo#5")
                said = self.epc("sync").stdout
                self.assertFalse(self.feature.exists(), said)
                self.assertIn(f"`gh api -X PATCH repos/{REPO}/issues/12 -f state=closed`", said)

    def test_an_open_pr_beside_a_merged_one_keeps_the_feature_going(self) -> None:
        git("branch", "release", "main", cwd=self.upstream)
        self.land("squash", "release")
        self.sent_pull(self.first, number=6)
        self.assertNotIn("run `epc sync`", self.epc("next").stdout)
        said = self.epc("sync").stdout
        self.assertTrue(self.feature.exists(), said)
        self.assertNotIn("state=closed", said)
        self.again()
        self.assertIn("https://github.com/up/repo/pull/6\n", self.send())

    def test_a_merged_pr_by_an_author_outside_the_core_ends_the_feature_for_no_command(
        self,
    ) -> None:
        self.again()
        self.send()
        self.land("squash", author="mallory")
        said = self.epc("sync").stdout
        self.assertTrue(self.feature.exists())
        self.assertNotIn("state=closed", said)
        self.assertIn("create the PR of feat/x", self.send())
        self.assertIn(
            "closed as not planned", self.epc("plan", "cancel", "12", "--reason", "x").stdout
        )

    def test_a_send_branch_rebased_before_the_upstream_merge_leaves_no_work_behind(self) -> None:
        self.advance(self.upstream, "up.txt")
        self.rewrite("rebase", "-q", "upstream/main")
        self.land("squash")
        pull = self.host.pulls["up/repo"][5]
        with self.subTest("a PR merged before the feature's commits is of an earlier branch"):
            closed, pull["closed_at"] = pull["closed_at"], "2001-01-01T00:00:00Z"
            self.epc("sync")
            self.assertTrue(self.feature.exists())
        pull["closed_at"] = closed
        said = self.epc("sync").stdout
        self.assertFalse(self.feature.exists(), said)
        self.assertIn(f"`gh api -X PATCH repos/{REPO}/issues/12 -f state=closed`", said)

    def test_epc_plan_cancel_refuses_a_feature_whose_upstream_pr_is_open_or_merged(self) -> None:
        cancel = ("plan", "cancel", "12", "--reason", "x")
        page = "https://github.com/up/repo/pull/5"
        self.assertIn(page, self.epc(*cancel, ok=False).stderr)
        self.land("squash")
        for status in (403, 404):
            with self.subTest(status):
                self.host.deny("/repos/up/repo/pulls", status)
                said = self.epc(*cancel, ok=False).stderr
                self.assertIn("https://github.com/up/repo/pulls", said)
                self.assertTrue(self.feature.exists())
        self.host.deny("/repos/up/repo/pulls", None)
        said = self.epc(*cancel, ok=False).stderr
        self.assertIn("up/repo#5", said)
        self.assertIn(f"`gh api -X PATCH repos/{REPO}/issues/12 -f state=closed`", said)
        self.assertTrue(self.feature.exists())
        self.assertEqual(self.host.issues[REPO][12]["state"], "open")

    def test_epc_plan_cancel_refuses_an_upstream_pr_opened_while_it_waits_for_the_merge(
        self,
    ) -> None:
        self.host.pulls["up/repo"][5]["state"] = "closed"

        @contextlib.contextmanager
        def waited(*args: Any, **kwargs: Any) -> Generator[None]:
            self.sent_pull(self.first, number=6)
            yield

        with mock.patch.dict(os.environ, epc_env({**ENV, **self.host.env()}), clear=True):
            provider.MERGED.clear()
            tracking.SENT.clear()
            with mock.patch.object(plan, "finishing_merge", waited):
                with self.assertRaisesRegex(Failure, "up/repo#6"):
                    plan.cancel("12", "x", cwd=self.ws, out=io.StringIO())
        self.assertTrue(self.feature.exists())
        self.assertEqual(self.host.issues[REPO][12]["state"], "open")

    def test_a_feature_with_work_past_the_last_send_stays_and_its_last_commit_is_named(
        self,
    ) -> None:
        for method in METHODS:
            with self.subTest(method):
                if method != METHODS[0]:
                    self.setUp()
                later = self.work("later.txt")
                self.land(method)
                said = self.epc("sync").stdout
                self.assertTrue(self.feature.exists())
                left, _, way_out = said.partition("take what you need of that into a new feature")
                self.assertIn(f"up/repo#5, the PR of feat/x, merged without {later[:12]};", left)
                sent = self.head("feat/x~1")[:12]
                self.assertIn(f"reset --keep {sent}`", way_out)
                start, close = (
                    "`epc feature start <branch> ",
                    f"`gh api -X PATCH repos/{REPO}/issues/12 -f state=closed`",
                )
                self.assertIn(start, said.partition(close)[0])

    def test_epc_sync_names_work_past_the_last_send_that_only_origin_holds(self) -> None:
        later = self.work("later.txt")
        git("reset", "-q", "--hard", "HEAD~1", cwd=self.feature)
        self.land("squash")
        for _ in range(2):
            said = self.epc("sync").stdout
            self.assertFalse(self.feature.exists(), said)
            self.assertIn(f"merged without {later[:12]};", said)

    def test_a_feature_folder_behind_the_last_send_goes(self) -> None:
        self.again()
        self.send()
        git("reset", "-q", "--hard", "HEAD~1", cwd=self.feature)
        git("branch", "release", "main", cwd=self.upstream)
        self.land("squash", "release")
        said = self.epc("sync").stdout
        self.assertFalse(self.feature.exists(), said)

    def test_a_task_starts_and_is_cancelled_only_once_the_upstream_pr_is_read(self) -> None:
        self.host.edit(REPO, 12, body=f"{self.text()}\n- [ ] `#12.3` Third: Planned")
        self.task("3", number=12)
        self.land("squash")
        before = self.text()
        self.host.deny("/repos/up/repo/pulls", 502)
        for command in (("start", "repo#12.3"), ("cancel", "repo#12.3", "--reason", "x")):
            with self.subTest(command[0]):
                run = self.epc("task", *command, ok=False)
                self.assertIn(f"run `epc task {command[0]} repo#12.3", run.stderr)
                self.assertEqual(self.text(), before)

    def test_a_merge_of_the_send_branch_past_the_last_send_stays(self) -> None:
        self.work("later.txt")
        theirs = self.maintain()
        self.epc("feature", "merge", "feat/x", "send/feat/x")
        self.land("squash")
        said = self.epc("sync").stdout
        self.assertIn(f"merged without {self.head()[:12]};", said)
        self.assertNotIn(theirs[:12], said)

    def test_a_new_branch_with_the_name_of_a_merged_one_goes_on_beside_its_records(self) -> None:
        for base in ("main", "release"):
            with self.subTest(base):
                if base == "release":
                    # A branch of upstream that lacks the commit the feature is based on.
                    self.setUp()
                    git("branch", "release", "main", cwd=self.upstream)
                    self.advance(self.upstream, "up.txt")
                    self.epc("feature", "merge", "feat/x")
                    self.again()
                    self.send()
                self.land("squash", base)
                self.epc("sync")
                self.assertFalse(self.feature.exists())
                for branch in ("feat/x", "send/feat/x"):
                    git("update-ref", "-d", f"refs/heads/{branch}", cwd=self.origin)
                # The issue is a new one, opened after the merge.
                self.host.pulls["up/repo"][5]["closed_at"] = "2026-01-02T00:00:00Z"
                self.host.edit(REPO, 12, created_at="2026-01-03T00:00:00Z")
                self.epc("feature", "start", "feat/x")
                self.work("new.txt")
                run = self.epc("sync")
                self.assertNotIn("up/repo#5", run.stdout)
                self.assertNotIn("feat/x", run.stderr)
                self.assertTrue(self.feature.exists())
                self.assertTrue(git("for-each-ref", "refs/epicycle/sent", cwd=self.primary))
                self.hand("feat: new")
                self.send()
                parents = git("rev-parse", f"{self.pushed()}^@", cwd=self.origin)
                self.assertEqual(parents, self.head("upstream/main"))

    def test_a_maintainers_commit_the_feature_took_is_no_work_past_the_last_send(self) -> None:
        self.maintain()
        self.epc("feature", "merge", "feat/x", "send/feat/x")
        self.land("squash")
        self.assertIn(f"repos/{REPO}/issues/12 -f state=closed", self.epc("sync").stdout)
        self.assertFalse(self.feature.exists())

    def test_the_last_commit_sent_follows_the_merges_of_the_send_branch(self) -> None:
        def last(tip: str) -> str | None:
            return history.last_sent(self.primary, self.head(), tip, "upstream/main")

        theirs = self.maintain()
        self.epc("feature", "merge", "feat/x", "send/feat/x")
        taken = self.head()
        self.assertEqual(last(theirs), taken)
        self.work("more.txt")
        theirs = self.maintain("commit", "-q", "--allow-empty", "-m", "ci: run again")
        self.epc("feature", "merge", "feat/x", "send/feat/x")
        self.assertEqual(last(theirs), taken)
        self.hand("feat: rework")
        self.send()
        self.assertEqual(last(self.pushed()), self.head())

    def test_a_feature_whose_upstream_pr_closed_unmerged_stays(self) -> None:
        self.sent_pull(self.first, state="closed", closed_at="2999-01-01T00:00:00Z")
        said = self.epc("sync").stdout
        self.assertTrue(self.feature.exists())
        self.assertNotIn("state=closed", said)

    def test_a_feature_upstream_merged_takes_no_task_and_no_start(self) -> None:
        self.host.edit(REPO, 12, body=f"{self.text()}\n- [ ] `#12.3` Third: Planned")
        self.task("3", number=12)
        self.land("squash")
        run = self.epc("task", "finish", "repo#12.3", "-m", "feat: late", ok=False)
        self.assertIn("up/repo#5", run.stderr)
        self.assertIn("`epc task cancel repo#12.3 --reason <text>`", run.stderr)
        self.assert_refused("up/repo#5", "`epc feature start <branch> --title <title>`")
        with self.subTest("epc feature start on the branch origin still holds"):
            self.epc("task", "cancel", "repo#12.3", "--reason", "late")
            self.epc("sync")
            self.assertFalse(self.feature.exists())
            self.host.edit(REPO, 12, state="closed")
            run = self.epc("feature", "start", "feat/x", "--title", "again", ok=False)
            self.assertIn("up/repo#5", run.stderr)

    def test_an_upstream_left_unread_keeps_the_feature_and_stops_nothing(self) -> None:
        self.land("squash")
        for status, headers in ((502, {}), (403, {"Retry-After": "3000"})):
            with self.subTest(status):
                self.host.deny("/repos/up/repo/pulls", status, headers=headers)
                self.host.requests.clear()
                run = self.epc("sync")
                self.assertIn(str(status), run.stderr)
                self.assertEqual(
                    run.stderr.count("cannot read the upstream PR of feat/x"), 1, run.stderr
                )
                if status == 403:
                    reads = [path for path in self.host.requests if "/up/repo/pulls?" in path]
                    self.assertEqual(len(reads), 1, reads)
                self.assertTrue(self.feature.exists())
                self.assertNotIn("state=closed", run.stdout)

    def stacked(self) -> Path:
        """feat/y of issue 14 on feat/x, which it changed a file of; returns its worktree."""
        self.host.feature(REPO, 14, "feat/y")
        text = self.host.issues[REPO][14]["body"]
        upstream = "## Upstream\n\n```\nfeat: child\n```\n\n"
        self.host.edit(REPO, 14, body=f"- Base: #12\n\n{upstream}{text}")
        self.epc("feature", "start", "feat/y", "--base", "feat/x")
        child = self.ws / "feat/y" / "repo"
        self.commit(child, "feat: child", name="work.txt")
        git("push", "-q", "-u", "origin", "feat/y", cwd=child)
        return child

    def ready_child(self) -> str:
        head = self.head("feat/y")
        git("config", "branch.feat/y.epc-checked", head, cwd=self.primary)
        self.host.review_record(REPO, 14, head)
        run = self.epc("feature", "ready", "feat/y", ok=None)
        return run.stdout + run.stderr

    def test_a_feature_on_another_is_ready_once_upstream_merged_that_one(self) -> None:
        for method in METHODS:
            with self.subTest(method):
                if method != METHODS[0]:
                    self.setUp()
                child = self.stacked()
                said = self.ready_child()
                for base in ("feat/x", "upstream/main"):
                    self.assertIn(base, said)
                self.land(method)
                self.branch_at("feat/x", self.head())
                self.assertIn("run `epc feature merge feat/y`", self.ready_child())
                self.epc("feature", "merge", "feat/y")
                self.assertEqual((child / "work.txt").read_text(), "feat: child\n")
                self.ready_child()
                self.assertEqual(len(items.sends(self.host.issues[REPO][14]["body"])), 1)

    def lacked(self, name: str = "feat/y") -> list[str]:
        """The commits of upstream that `epc feature ready` finds the feature name to lack."""
        env = epc_env({**ENV, **self.host.env()})
        with mock.patch.dict(os.environ, env, clear=True):
            provider.MERGED.clear()
            tracking.SENT.clear()
            git("fetch", "-q", "upstream", cwd=self.primary)
            change = mock.Mock(sha=self.head(name), base="upstream/main")
            return history.lacked_grafts(config.load_workspace(self.ws), "repo", change)

    def test_a_child_lacks_the_upstream_merge_of_a_branch_that_maintainers_changed(self) -> None:
        for name, method, command in (
            ("rebased", "push", ("rebase", "-q", "upstream/main")),
            ("amended", "merge", ("commit", "-q", "--amend", "-m", "feat: their title")),
            ("a commit the feature took", "push", ()),
        ):
            with self.subTest(name):
                if name != "rebased":
                    self.setUp()
                child = self.stacked()
                if command:
                    self.advance(self.upstream, "up.txt")
                    self.rewrite(*command)
                else:
                    self.maintain()
                    self.epc("feature", "merge", "feat/x", "send/feat/x")
                self.assertEqual(self.lacked(), [])
                merge = self.land(method)
                self.assertEqual(self.lacked(), [merge])
                self.epc("feature", "merge", "feat/y", "main")
                self.assertEqual((child / "work.txt").read_text(), "feat: child\n")
                self.assertEqual(self.lacked(), [])

    def child_of_two_sends(self) -> Path:
        """Sends more.txt as rework of feat/x; returns the worktree of feat/y,
        stacked on it with a file of its own."""
        self.again()
        self.send()
        self.sent_pull(self.pushed())
        child = self.stacked()
        self.commit(child, "feat: own", name="own.txt")
        return child

    def remove_upstream(self, name: str) -> None:
        """Pushes the removal of the file name to upstream's default branch."""
        scratch = Path(tempfile.mkdtemp(dir=self.ws)) / "removal"
        git("clone", "-q", str(self.upstream), str(scratch), cwd=self.ws)
        git("rm", "-q", name, cwd=scratch)
        git("commit", "-qm", f"fix: remove {name}", cwd=scratch)
        git("push", "-q", "origin", "main", cwd=scratch)

    def test_a_child_keeps_the_work_of_a_send_that_a_maintainer_dropped(self) -> None:
        for method in (*METHODS, "push"):
            with self.subTest(method):
                if method != METHODS[0]:
                    self.setUp()
                child = self.child_of_two_sends()
                self.advance(self.upstream, "up.txt")
                self.rewrite("reset", "-q", "--hard", "HEAD~1")
                self.rewrite("rebase", "-q", "upstream/main")
                self.land(method)
                self.epc("feature", "merge", "feat/y", "main")
                self.assertTrue((child / "more.txt").exists())
                self.assertEqual((child / "work.txt").read_text(), "feat: child\n")

    def test_a_child_keeps_a_removal_whose_send_a_maintainer_dropped(self) -> None:
        self.again()
        self.send()
        self.sent_pull(self.pushed())
        git("rm", "-q", "more.txt", cwd=self.feature)
        git("commit", "-qm", "fix: less", cwd=self.feature)
        git("push", "-q", cwd=self.feature)
        self.hand("fix: less")
        self.send()
        child = self.stacked()
        self.advance(self.upstream, "up.txt")
        self.rewrite("reset", "-q", "--hard", "HEAD~1")
        self.rewrite("rebase", "-q", "upstream/main")
        self.land("squash")
        self.epc("feature", "merge", "feat/y", "main")
        self.assertFalse((child / "more.txt").exists())

    def test_a_child_loses_a_file_of_a_reworded_send_that_upstream_removed(self) -> None:
        for method in (*METHODS, "push"):
            with self.subTest(method):
                if method != METHODS[0]:
                    self.setUp()
                child = self.child_of_two_sends()
                self.rewrite("commit", "-q", "--amend", "-m", "feat: their title")
                self.land(method)
                self.remove_upstream("more.txt")
                self.epc("feature", "merge", "feat/y", "main")
                self.assertFalse((child / "more.txt").exists())
                self.assertTrue((child / "own.txt").exists())

    def test_a_reworded_send_counts_where_the_feature_took_a_maintainers_commit_and_main(
        self,
    ) -> None:
        self.advance(self.upstream, "up.txt")
        self.maintain()
        self.epc("feature", "merge", "feat/x", "send/feat/x")
        self.epc("feature", "merge", "feat/x", "main")
        child = self.child_of_two_sends()
        self.advance(self.upstream, "up.txt", "fix: newer")
        self.rewrite("commit", "-q", "--amend", "-m", "feat: their title")
        self.rewrite("merge", "-q", "-m", "chore: take main", "upstream/main")
        self.land("squash")
        self.remove_upstream("more.txt")
        self.epc("feature", "merge", "feat/y", "main")
        self.assertFalse((child / "more.txt").exists())

    def test_a_merged_pr_counts_beside_one_whose_head_went_unread(self) -> None:
        for held in (True, False):
            with self.subTest(primary_holds_the_merge_of_the_other=held):
                if not held:
                    self.setUp()
                child = self.child_of_two_sends()
                merge = self.head("upstream/main") if held else "5" * 40
                closed = "2999-01-01T00:00:00Z"
                self.sent_pull(
                    "4" * 40, number=4, merged=True, merge_commit=merge, closed_at=closed
                )
                self.land("squash")
                run = self.epc("feature", "merge", "feat/y", "main")
                self.assertEqual("pull/4/head" in run.stderr, held, run.stderr)
                self.assertEqual((child / "work.txt").read_text(), "feat: child\n")

    def test_a_merged_pr_counts_beside_an_open_one_of_its_send_branch(self) -> None:
        for method in METHODS:
            with self.subTest(method):
                if method != METHODS[0]:
                    self.setUp()
                child = self.child_of_two_sends()
                merge = self.land(method)
                self.sent_pull(self.pushed(), number=6)
                self.assertEqual(self.lacked(), [merge])
                self.remove_upstream("more.txt")
                self.epc("feature", "merge", "feat/y", "main")
                self.assertFalse((child / "more.txt").exists())
                self.assertEqual((child / "work.txt").read_text(), "feat: child\n")

    def test_a_feature_whose_send_a_maintainer_changed_stays_and_its_commits_are_named(
        self,
    ) -> None:
        change = "!echo theirs > work.txt && git commit -qa --amend -m theirs"
        self.rewrite("-c", f"alias.change={change}", "change")
        self.land("squash")
        said = self.epc("sync").stdout
        self.assertTrue(self.feature.exists())
        self.assertIn(self.head()[:12], said)
        merge = self.epc("feature", "merge", "feat/x", ok=False)
        for run, way in ((self.epc("next"), "reset --keep"), (merge, "`epc feature start ")):
            said = run.stdout + run.stderr
            self.assertIn("up/repo#5", said)
            self.assertIn(way, said)
            self.assertNotIn("run `epc feature merge", said)

    def test_a_feature_that_merged_with_other_changes_goes_by_the_step_that_epc_names(self) -> None:
        change = "!echo theirs > work.txt && git commit -qa --amend -m theirs"
        for issue in ({}, {"state": "closed"}, {"created_at": "2999-01-01T00:00:00Z"}):
            with self.subTest(issue):
                if issue:
                    self.setUp()
                self.rewrite("-c", f"alias.change={change}", "change")
                self.land("squash")
                self.host.edit(REPO, 12, **issue)
                git("checkout", "-q", "--detach", cwd=self.feature)
                kept = self.epc("worktree", "remove", "feat/x", ok=False).stderr
                self.assertIn("is detached", kept)
                self.assertNotIn("reset --keep", kept)
                git("switch", "-q", "feat/x", cwd=self.feature)
                kept = self.epc("worktree", "remove", "feat/x", ok=False).stderr
                self.assertIn(self.head()[:12], kept)
                _, _, step = kept.partition("reset --keep ")
                git("reset", "-q", "--keep", step.split("`")[0], cwd=self.feature)
                self.epc("worktree", "remove", "feat/x")
                self.assertFalse(self.feature.exists())

    def squash_into(self, feature: Path, head: str) -> None:
        """Squash-merges head of the branch feat/c, as PR 7 of the fork, into feature's branch."""
        git("merge", "-q", "--squash", head, cwd=feature)
        git("commit", "-qm", "feat: squashed (#7)", cwd=feature)
        git("push", "-q", "-u", "origin", "HEAD", f"{head}:refs/pull/7/head", cwd=feature)
        base = git("branch", "--show-current", cwd=feature)
        commit = git("rev-parse", "HEAD", cwd=feature)
        self.host.pull(
            REPO, 7, "alice", base=base, head="feat/c", merged=True, sha=head, merge_commit=commit
        )
        self.host.stamp(REPO, 7, "2999-01-01T00:00:00Z")

    def test_a_child_of_a_pr_squashed_into_a_feature_takes_main_past_its_upstream_merge(
        self,
    ) -> None:
        for method in (*METHODS, "push"):
            with self.subTest(method):
                if method != METHODS[0]:
                    self.setUp()
                child = self.stacked()
                self.commit(child, "feat: c", name="c.txt")
                self.squash_into(self.feature, self.commit(child, "feat: gone", name="gone.txt"))
                self.commit(child, "feat: own", name="own.txt")
                self.hand("feat: rework")
                self.send()
                merge = self.land(method)
                self.assertEqual(self.lacked(), [merge])
                scratch = Path(tempfile.mkdtemp(dir=self.ws)) / "later"
                git("clone", "-q", str(self.upstream), str(scratch), cwd=self.ws)
                git("rm", "-q", "gone.txt", cwd=scratch)
                self.commit(scratch, "fix: later", name="c.txt")
                git("push", "-q", "origin", "main", cwd=scratch)
                self.epc("feature", "merge", "feat/y", "main")
                self.assertEqual((child / "c.txt").read_text(), "fix: later\n")
                changed = git("diff", "--name-only", "upstream/main", "feat/y", cwd=self.primary)
                self.assertEqual(changed, "own.txt")

    def test_a_feature_whose_squashed_pr_held_an_upstream_merge_takes_a_child_of_that_feature(
        self,
    ) -> None:
        for method in METHODS:
            with self.subTest(method):
                if method != METHODS[0]:
                    self.setUp()
                self.stacked()
                self.host.feature(REPO, 15, "feat/epic")
                self.epc("feature", "start", "feat/epic")
                epic = self.ws / "feat/epic" / "repo"
                self.land(method)
                scratch = Path(tempfile.mkdtemp(dir=self.ws)) / "c"
                git("clone", "-q", str(self.upstream), str(scratch), cwd=self.ws)
                head = self.commit(scratch, "feat: c", name="c.txt")
                git("fetch", "-q", "upstream", cwd=epic)
                git("fetch", "-q", str(scratch), head, cwd=epic)
                self.squash_into(epic, head)
                self.epc("feature", "merge", "feat/epic", "feat/y")
                self.assertEqual((epic / "work.txt").read_text(), "feat: child\n")

    def test_a_task_that_waits_for_one_upstream_merged_starts_past_that_merge(self) -> None:
        self.host.feature(REPO, 14, "feat/y")
        task = "## `#14.1` First\n\n- **Waits for**: #12.1\n"
        self.host.edit(REPO, 14, body=self.host.issues[REPO][14]["body"] + f"\n\n{task}")
        self.epc("feature", "start", "feat/y")
        merge = self.land("squash")
        run = self.epc("task", "start", "repo#14.1", ok=False)
        self.assertIn("run `epc feature merge feat/y main`", run.stderr)
        self.epc("feature", "merge", "feat/y", "main")
        self.assertIn(merge, git("rev-list", "feat/y", cwd=self.primary).split())
        self.epc("task", "start", "repo#14.1")


class FinishTest(UpstreamCase):
    def record(self, item: str, *args: str) -> None:
        held = self.ws / "held.md"
        held.write_text(args[-1])
        self.epc("review", "record", item, *args[:-1], str(held))

    def test_epc_review_view_of_the_feature_prints_the_fix_rules_after_a_reviewed_fix_task(
        self,
    ) -> None:
        sha = self.work()
        self.record(
            "12",
            "--commit",
            sha,
            "--md",
            "1. defect  work.txt:1\nClaim: x.\n\nDefects: 1, suggestions: 0\n",
        )
        self.record("12", "--round", "1", "--file", "1. fixed\n")
        self.task("2", number=12)
        self.record(
            "repo#12.2",
            "--commit",
            self.head("task/feat/x/repo-12.2"),
            "--md",
            "Defects: 0, suggestions: 0\n",
        )
        self.epc("task", "finish", "repo#12.2", "-m", "fix: work")
        rules = "\n".join(review.rules("Fix"))
        self.assertTrue(self.epc("review", "view", "12").stdout.startswith(rules))
        self.work("more.txt")
        self.assertFalse(self.epc("review", "view", "12").stdout.startswith(rules))

    def test_the_first_epc_task_finish_opens_no_pr_and_epc_sync_names_none_missing(self) -> None:
        self.task("1", number=12)
        run = self.epc("task", "finish", "repo#12.1", "-m", "feat: work")
        self.assertIn("`epc feature ready feat/x`", run.stdout)
        self.assertEqual(self.host.pulls.get(REPO, {}), {})
        self.assertNotIn("no PR", self.epc("sync").stdout)


if __name__ == "__main__":
    unittest.main()
