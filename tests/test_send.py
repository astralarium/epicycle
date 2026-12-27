"""A feature of a repo with an upstream: its base, its end without a PR and epc feature ready."""

from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "lib"))
from hoststub import orchestrator  # noqa: E402
from test_tracking import ENV  # noqa: E402
from test_tracking import REPO  # noqa: E402
from test_tracking import HostCase  # noqa: E402
from test_tracking import epc_env  # noqa: E402
from test_tracking import git  # noqa: E402

from epicycle import body  # noqa: E402
from epicycle import config  # noqa: E402
from epicycle import provider  # noqa: E402
from epicycle import review  # noqa: E402
from epicycle import send  # noqa: E402
from epicycle import worktree  # noqa: E402
from epicycle.git import Failure  # noqa: E402


def add_upstream(case: HostCase) -> Path:
    """Lists up/repo as the upstream of the workspace's repo; returns its bare repository."""
    upstream = case.ws / ".remotes" / "up.git"
    git("clone", "-q", "--bare", str(case.ws / ".remotes" / "repo.git"), str(upstream), cwd=case.ws)
    data = json.loads((case.ws / "epicycle.json").read_text())
    data["repos"]["repo"]["remotes"]["upstream"] = "https://github.com/up/repo.git"
    (case.ws / "epicycle.json").write_text(json.dumps(data))
    git("remote", "add", "upstream", str(upstream), cwd=case.ws / "main" / "repo")
    case.host.repo(REPO, parent="up/repo")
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

    def advance(self, remote: Path, name: str) -> str:
        """Pushes a commit of the file name to the default branch of remote; returns it."""
        scratch = Path(tempfile.mkdtemp(dir=self.ws)) / "scratch"
        git("clone", "-q", str(remote), str(scratch), cwd=self.ws)
        sha = self.commit(scratch, f"feat: add {name}", name=name)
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
        self.assertIn("holds upstream/main already", run.stderr)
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
                    self.assertEqual(worktree.listed_base(ws, "repo", *found)[0], listed)
            for url in ("https://git.example.invalid/up/repo.git", None):
                with self.subTest(url):
                    self.list_upstream(url)
                    ws = config.load_workspace(self.ws)
                    found = worktree.base_of(self.primary, "repo", "main")
                    self.assertEqual(worktree.listed_base(ws, "repo", *found), found)

    def test_an_open_pr_in_the_fork_is_judged_against_its_own_base(self) -> None:
        sha = self.work()
        self.host.pull(
            REPO, 13, "alice", head="feat/x", draft=True, sha=sha, mergeable=None, body="Closes #12"
        )
        self.advance(self.origin, "work.txt")
        run = self.epc("pr", "ready", "13", ok=False)
        self.assertIn("conflicts with main in work.txt", run.stderr)


class ReadyTest(UpstreamCase):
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
        # The mint of the app's token is no write on the issue.
        writes = [path for path, _ in self.host.writes if not path.endswith("/access_tokens")]
        self.assertEqual(writes, [])

    def test_epc_feature_ready_asks_the_user_to_send_the_change_past_upstream_once(self) -> None:
        self.advance(self.origin, "fork.txt")
        start = self.head("upstream/main")
        self.ready()
        item = self.asked()
        assert item is not None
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

    def test_a_gate_that_fails_later_takes_the_item_and_the_assignment_away(self) -> None:
        self.ready()
        self.write("Feature.")
        (self.feature / "epicycle.json").write_text('{"check": "true"}')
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

    def test_a_feature_of_one_task_is_asked_for_on_its_task_review_and_stays_once_git_pruned_the_commit_read(
        self,
    ) -> None:
        self.advance(self.upstream, "up.txt")
        git("fetch", "-q", "upstream", cwd=self.primary)
        git("reset", "-q", "--hard", "upstream/main", cwd=self.feature)
        sha = self.commit(self.feature, "feat: work\n\nTask: #12.1")
        git("push", "-q", "-f", "origin", "feat/x", cwd=self.feature)
        self.pass_gates(sha)
        text = self.text().replace(f"\n- [x] `#12.2` Second: {'0' * 12}", "")
        self.host.edit(REPO, 12, body=text.replace("0" * 12, sha[:12]))
        self.host.review_record(REPO, 12, sha, review="#12.1")
        self.ready()
        item = self.asked()
        self.assertIsNotNone(item)
        self.host.review_record(REPO, 12, "ab" * 20, review="#12.1")
        self.host.writes.clear()
        self.ready()
        self.assertEqual((self.asked(), self.host.writes), (item, []))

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
        self.assert_refused(f"run `gh pr close 13 -R {REPO}`")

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

    def test_an_unfinished_task_refuses(self) -> None:
        self.host.edit(REPO, 12, body=self.text().replace(f"Second: {'0' * 12}", "Second: Planned"))
        self.host.edit(REPO, 12, body=self.text().replace("- [x] `#12.2`", "- [ ] `#12.2`"))
        self.assert_refused("repo#12.2 Planned")

    def test_an_unchecked_item_refuses(self) -> None:
        self.host.edit(REPO, 12, body=body.put_need(self.text(), "Question", "Which?"))
        self.assert_refused("**Question.** Which?")

    def test_a_task_worktree_of_the_feature_refuses(self) -> None:
        self.host.edit(REPO, 12, body=self.text() + "\n- [ ] `#12.3` Third: Planned")
        self.epc("task", "start", "repo#12.3")
        self.host.end_tasks(REPO, 12)
        self.assert_refused("task repo#12.3 of feat/x stands")

    def test_a_head_the_check_never_passed_on_refuses(self) -> None:
        git("config", "--unset", "branch.feat/x.epc-checked", cwd=self.primary)
        self.assert_refused("run `epc feature check feat/x`")

    def test_a_checked_head_origin_lacks_refuses_naming_origins_commit(self) -> None:
        pushed = self.head()
        self.commit(self.feature, "feat: more", name="more.txt")
        self.pass_gates(self.head())
        self.assert_refused(f"not origin's {pushed[:12]}", "push origin feat/x")

    def test_a_feature_without_a_review_and_a_commit_past_it_refuse(self) -> None:
        later = self.work("later.txt")
        git("config", "branch.feat/x.epc-checked", later, cwd=self.primary)
        self.assert_refused(later[:12], "run `epc review record 12 ")
        self.host.answers[f"/repos/{REPO}/issues/12/comments"].clear()
        self.assert_refused("no feature review round")

    def test_an_unruled_defect_refuses(self) -> None:
        comment = self.host.answers[f"/repos/{REPO}/issues/12/comments"][0]
        comment["body"] = comment["body"].replace(
            '"findings": []', '"findings": [{"kind": "defect"}]'
        )
        self.assert_refused("finding 1 unruled")

    def test_a_head_whose_marked_blocks_the_kit_lacks_refuses(self) -> None:
        (self.feature / "epicycle.json").write_text('{"check": "true", "version": "v9.9.9"}')
        (self.feature / "AGENTS.md").write_text(
            "<!-- epicycle:core -->\n\nEdited.\n\n<!-- epicycle:core -->\n"
        )
        self.pass_gates(self.work())
        self.assert_refused("v9.9.9")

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

    def test_a_head_that_lacks_the_squash_of_commits_it_holds_refuses(self) -> None:
        squash = self.squashed(self.head(), "feat/parent")
        self.assert_refused(f"lacks {squash[:12]}")

    def test_a_branch_whose_own_pr_was_squash_merged_refuses(self) -> None:
        self.squashed(self.head(), "feat/x")
        self.assert_refused(f"the commits of {REPO}#11")

    def test_a_branch_origin_lacks_refuses(self) -> None:
        git("push", "-q", "origin", ":feat/x", cwd=self.feature)
        self.assert_refused("origin holds no branch feat/x")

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

    def test_a_message_without_the_mark_of_a_breaking_commit_refuses(self) -> None:
        (self.feature / "epicycle.json").write_text('{"check": "true"}')
        gone = "BREAKING CHANGE: the field goes."
        sha = self.work(message=f"feat!: drop the field\n\n{gone}\n\nTask: #12.1")
        self.pass_gates(sha)
        self.assert_refused("lacks `!`", sha[:12])
        self.write(f"feat!: drop the field\n\n{gone}\nTask: #12.1")
        self.assert_refused("the trailer `Task: #12.1`", "run `epc issue edit 12 ")
        self.write(f"feat!: drop the field\n\n{gone}")
        self.ready()
        self.assertIsNotNone(self.asked())

    def test_a_breaking_message_of_a_one_task_feature_takes_two_reviewers(self) -> None:
        text = self.text().replace(f"\n- [x] `#12.2` Second: {'0' * 12}", "")
        self.assertNotEqual(text, self.text())
        self.host.edit(REPO, 12, body=text)
        self.host.review_record(REPO, 12, self.head(), review="#12.1")
        self.write("feat!: a feature\n\nBREAKING CHANGE: the field goes.")
        self.assert_refused("one reviewer read the breaking", "run `epc review record 12 ")

    def test_a_repo_without_an_upstream_refuses_naming_epc_pr_ready(self) -> None:
        self.list_upstream(None)
        self.assert_refused("run `epc pr ready <pr>`")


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
