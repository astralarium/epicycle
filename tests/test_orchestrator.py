"""An orchestrator's name, and two workspaces of one agents' app that share a feature."""

from __future__ import annotations

import copy
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from cases import HostCase
from hoststub import ID
from hoststub import NAME
from hoststub import orchestrator as claimed
from kit import ENV
from kit import EPC
from kit import REPO
from kit import ROOT
from kit import epc_env
from kit import git
from kit import overtaken
from kit import run

from epicycle import items
from epicycle import orchestrator

BOT = "agents[bot]"
# Claims in the workspace argv[2]; says so and waits for a line before it links its ID.
CLAIM = """
import os, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from epicycle import orchestrator
link = os.link
def held(*args):
    print("linking", flush=True)
    sys.stdin.readline()
    link(*args)
os.link = held
print(orchestrator.claim("agents[bot]", Path(sys.argv[2])))
"""


def id_file(ws: Path) -> Path:
    return ws / ".epicycle" / "orchestrator"


class NameTest(unittest.TestCase):
    def setUp(self) -> None:
        self.ws = Path(tempfile.mkdtemp(prefix="epicycle-"))
        self.addCleanup(shutil.rmtree, self.ws)

    def test_a_workspace_has_no_name_until_a_claim_and_later_claims_keep_it(self) -> None:
        self.assertIsNone(orchestrator.name(BOT, self.ws))
        self.assertEqual(list(self.ws.iterdir()), [])
        name = orchestrator.claim(BOT, self.ws)
        self.assertRegex(name, r"^agents\[bot\]/[0-9a-f]{8}$")
        self.assertEqual(orchestrator.claim(BOT, self.ws), name)
        self.assertEqual(orchestrator.name(BOT, self.ws), name)
        self.assertEqual(list((self.ws / ".epicycle").iterdir()), [id_file(self.ws)])

    def test_a_cloud_sessions_name_holds_8_digits_of_its_ids_hash_and_makes_no_file(self) -> None:
        # The digits are those `printf cse_01AbCd | shasum -a 256` begins with.
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_REMOTE_SESSION_ID": "cse_01AbCd"}):
            self.assertEqual(orchestrator.name(BOT, self.ws), f"{BOT}/8e99a4f5")
            self.assertEqual(orchestrator.claim(BOT, self.ws), f"{BOT}/8e99a4f5")
            claimed(self.ws)
            self.assertEqual(orchestrator.read_id(self.ws), "8e99a4f5")
            id_file(self.ws).unlink()
            self.assertEqual(list((self.ws / ".epicycle").iterdir()), [])

    def test_two_processes_that_make_the_id_at_once_read_one_and_no_reader_finds_a_part(
        self,
    ) -> None:
        processes = [
            subprocess.Popen(
                [sys.executable, "-B", "-c", CLAIM, str(ROOT / "lib"), str(self.ws)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                text=True,
            )
            for _ in range(2)
        ]
        for process in processes:
            assert process.stdout is not None
            self.assertEqual(process.stdout.readline(), "linking\n")
        self.assertIsNone(orchestrator.name(BOT, self.ws))
        names = [process.communicate("\n", timeout=60)[0].strip() for process in processes]
        self.assertEqual(names, [orchestrator.name(BOT, self.ws)] * 2)

    def test_a_damaged_id_refuses_naming_the_file_and_the_take(self) -> None:
        claimed(self.ws, "7f3a")
        with self.assertRaises(items.Failure) as raised:
            orchestrator.claim(BOT, self.ws)
        self.assertIn(str(id_file(self.ws)), str(raised.exception))
        self.assertIn("`epc feature take <branch>`", str(raised.exception))

    def test_a_link_to_nowhere_in_the_ids_place_refuses_naming_the_file(self) -> None:
        id_file(self.ws).parent.mkdir()
        id_file(self.ws).symlink_to(self.ws / "gone")
        with self.assertRaises(items.Failure) as raised:
            orchestrator.claim(BOT, self.ws)
        self.assertIn(str(id_file(self.ws)), str(raised.exception))

    def test_a_name_is_the_whole_name_in_any_case(self) -> None:
        for held, same in (
            (NAME, True),
            (NAME.upper(), True),
            (BOT, False),
            (f"{BOT}/00000000", False),
            (f"other[bot]/{ID}", False),
            (None, False),
        ):
            with self.subTest(held=held):
                self.assertEqual(orchestrator.same(held, NAME), same)
        self.assertFalse(orchestrator.same(BOT, None))


class TwoWorkspacesTest(HostCase):
    def setUp(self) -> None:
        super().setUp()
        self.workspace("repo")
        self.host.app(installed=True)
        self.feature_issue()
        self.first = self.ws
        self.second = Path(tempfile.mkdtemp(prefix="epicycle-")).resolve()
        self.addCleanup(shutil.rmtree, self.second)
        shutil.copy(self.first / "epicycle.json", self.second)
        remote = self.first / ".remotes" / "repo.git"
        git("clone", "-q", str(remote), str(self.second / "main" / "repo"), cwd=self.second)

    def run_in(
        self, ws: Path, *args: str, ok: bool | None = True
    ) -> subprocess.CompletedProcess[str]:
        self.ws = ws
        return self.epc(*args, ok=ok, env=self.host.app_env())

    def test_the_first_workspace_to_add_a_feature_owns_it_and_the_second_is_refused_making_nothing(
        self,
    ) -> None:
        self.run_in(self.first, "feature", "start", "18")
        name = f"{BOT}/{id_file(self.first).read_text().strip()}"
        self.assertIn(f"- Owner: `{name}`\n", self.body())
        body = self.body()
        run = self.run_in(self.second, "feature", "start", "18", ok=False)
        self.assertEqual(run.returncode, 1)
        self.assertIn(f"owned by {name}", run.stderr)
        self.assertIn("`epc feature take feat/x`", run.stderr)
        self.assertFalse((self.second / "feat/x").exists())
        self.assertEqual(git("branch", "--list", "feat/x", cwd=self.second / "main/repo"), "")
        self.assertFalse(id_file(self.second).exists())
        self.assertEqual(self.body(), body)

    def test_a_closed_feature_of_another_reopens_and_the_take_makes_it_this_ones(self) -> None:
        self.run_in(self.first, "feature", "start", "18")
        self.host.edit(REPO, 18, state="closed")
        self.host.pull(REPO, 19, BOT, head="feat/x", body="- Closes #18", state="closed")
        self.run_in(self.second, "issue", "edit", "18", "--reopen")
        self.assertEqual(self.host.issues[REPO][18]["state"], "open")
        reopen = ("pr", "edit", "19", "--reopen")
        run = self.run_in(self.second, *reopen, ok=False)
        self.assertEqual(run.returncode, 1, run.stdout)
        self.assertIn("epc feature take feat/x", run.stderr)
        self.run_in(self.second, "feature", "take", "feat/x")
        name = f"{BOT}/{id_file(self.second).read_text().strip()}"
        self.assertIn(f"- Owner: `{name}`\n", self.body())
        self.run_in(self.second, *reopen)
        pull = self.host.pulls[REPO][19]
        self.assertEqual((pull["state"], pull["draft"]), ("open", True))

    def test_a_second_workspace_of_an_account_is_refused_the_first_ones_feature(self) -> None:
        self.host.account()
        self.host.stored = "gho_stored"
        folder = Path(tempfile.mkdtemp(prefix="epicycle-"))
        self.addCleanup(shutil.rmtree, folder)
        env = {**self.host.account_env(), "PATH": self.host.cli(folder), "EPICYCLE_AGENT": "1"}
        self.epc("feature", "start", "18", env=env)
        name = f"octo-agent/{id_file(self.first).read_text().strip()}"
        self.assertIn(f"- Owner: `{name}`\n", self.body())
        body, self.ws = self.body(), self.second
        run = self.epc("feature", "start", "18", ok=False, env=env)
        self.assertEqual(run.returncode, 1)
        self.assertIn(f"owned by {name}", run.stderr)
        self.assertFalse((self.second / "feat/x").exists())
        self.assertEqual(self.body(), body)

    def test_a_second_cloud_session_is_refused_the_first_ones_feature(self) -> None:
        self.epc("feature", "start", "18", env=self.host.cloud_env("cse_first"))
        body, self.ws = self.body(), self.second
        found = re.search(r"(?m)^- Owner: `(octo-agent/[0-9a-f]{8})`$", body)
        assert found is not None
        run = self.epc("feature", "start", "18", ok=False, env=self.host.cloud_env("cse_second"))
        self.assertEqual(run.returncode, 1)
        self.assertIn(f"owned by {found[1]}", run.stderr)
        self.assertFalse((self.second / "feat/x").exists())
        self.assertEqual(self.body(), body)

    def test_a_cloud_session_on_a_new_machine_takes_back_its_feature_and_its_open_task(
        self,
    ) -> None:
        self.feature_issue("## Tasks\n\n- [ ] `#18.1` First: Planned\n- [ ] `#18.2` Next: Planned")
        env = self.host.cloud_env("cse_first")
        self.host.git_remote(REPO, self.first / ".remotes" / "repo.git")
        env.update(EPICYCLE_GITHUB_GIT=self.host.git_url, NO_PROXY="127.0.0.1")
        env.update(no_proxy="127.0.0.1")
        self.epc("feature", "start", "18", env=env)
        self.epc("task", "start", "repo#18.1", env=env)
        self.commit(self.first / ".tasks/feat/x/repo-18.1/repo", "wip")
        self.epc("task", "finish", "repo#18.1", "-m", "feat: add the first", env=env)
        self.epc("task", "start", "repo#18.2", env=env)
        head = git("rev-parse", "feat/x", cwd=self.first / "main/repo")

        body, self.ws = self.body(), self.second
        named = "run `epc feature start 18`"
        other = self.epc("next", env=self.host.cloud_env("cse_second")).stdout
        self.assertNotIn(named, other)
        self.assertIn(named, self.epc("next", env=env).stdout)
        self.epc("feature", "start", "18", env=env)
        self.assertNotIn(named, self.epc("next", env=env).stdout)
        self.assertEqual(git("rev-parse", "HEAD", cwd=self.second / "feat/x/repo"), head)
        run = self.epc("task", "start", "repo#18.2", ok=False, env=env)
        self.assertIn("`epc task start repo#18.2 --take`", run.stderr)
        self.epc("task", "start", "repo#18.2", "--take", env=env)
        checkout = self.second / ".tasks/feat/x/repo-18.2/repo"
        self.assertEqual(git("merge-base", "HEAD", head, cwd=checkout), head)
        self.assertEqual(self.body(), body)
        self.assertFalse(id_file(self.first).exists() or id_file(self.second).exists())

    def test_a_workspace_whose_feature_another_of_its_login_took_is_refused_each_write(
        self,
    ) -> None:
        self.feature_issue("## Tasks\n\n- [ ] `#18.1` First: Planned\n- [ ] `#18.2` Next: Planned")
        self.run_in(self.second, "feature", "start", "feat/x")
        self.run_in(self.second, "task", "start", "repo#18.1")
        checkout = self.second / ".tasks/feat/x/repo-18.1/repo"
        self.commit(checkout, "wip")
        self.host.pull(REPO, 40, "alice", head="feat/x", draft=True, body="- Closes #18")
        self.run_in(self.first, "feature", "take", "feat/x")
        name = f"{BOT}/{id_file(self.first).read_text().strip()}"
        self.assertIn(f"- Owner: `{name}`\n", self.body())
        section = self.second / "section.md"
        section.write_text("- **Goal**: more.\n")
        primary = self.second / "main/repo"
        refs = git("for-each-ref", cwd=primary)
        del self.host.writes[:]
        for args in (
            ("task", "start", "repo#18.2"),
            ("task", "cancel", "repo#18.1", "--reason", "covered"),
            ("task", "add", "18", "--title", "More", "--file", str(section)),
            ("pr", "ready", f"{REPO}#40"),
            ("task", "finish", "repo#18.1", "-m", "feat: add the first"),
        ):
            with self.subTest(" ".join(args[:2])):
                run = self.run_in(self.second, *args, ok=False)
                self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
                self.assertIn(f"owned by {name}", run.stderr)
                self.assertEqual(self.host.writes, [])
                self.assertEqual(git("for-each-ref", cwd=primary), refs)
                self.assertTrue(checkout.is_dir())
                remote = self.first / ".remotes" / "repo.git"
                self.assertEqual(git("branch", "--list", "feat/x", cwd=remote), "")

    def started(self) -> tuple[Path, str]:
        """The task worktree of repo#18.1 in the second workspace, which owns the feature, holding
        one commit; and that workspace's name."""
        self.run_in(self.second, "feature", "start", "feat/x")
        self.run_in(self.second, "task", "start", "repo#18.1")
        checkout = self.second / ".tasks/feat/x/repo-18.1/repo"
        self.commit(checkout, "wip")
        return checkout, self.name(self.second)

    def name(self, ws: Path) -> str:
        return f"{BOT}/{id_file(ws).read_text().strip()}"

    def take(self) -> str:
        self.run_in(self.first, "feature", "take", "feat/x")
        return self.name(self.first)

    def check(self, command: str) -> None:
        """Sets the check of the second workspace's repo."""
        path = self.second / "epicycle.json"
        data = json.loads(path.read_text())
        data["repos"]["repo"]["check"] = command
        path.write_text(json.dumps(data))

    def finish(self, ok: bool = True) -> subprocess.CompletedProcess[str]:
        return self.run_in(
            self.second, "task", "finish", "repo#18.1", "-m", "feat: add the first", ok=ok
        )

    def test_a_take_the_former_owners_late_write_covers_names_its_rerun_which_leaves_one_owner(
        self,
    ) -> None:
        self.run_in(self.second, "feature", "start", "feat/x")
        git("push", "-q", "origin", "feat/x", cwd=self.second / "feat/x/repo")
        former, path = self.body(), f"/repos/{REPO}/issues/18"
        taken = []

        def followed(data: dict[str, Any]) -> tuple[int, object]:
            self.host.patch(path, data)
            del self.host.server.patches[path]
            taken.append(self.body())
            self.host.edit(REPO, 18, body=former)
            # The former owner finds the take in the history and restores it.
            self.host.after_read(path, lambda: self.host.edit(REPO, 18, body=taken[0]))
            return 200, self.host.answers[path]

        self.host.server.patches[path] = followed
        take = ("feature", "take", "feat/x")
        run = self.run_in(self.first, *take, ok=False)
        self.assertIn("run `epc feature take feat/x` again", run.stderr)
        self.assertFalse((self.first / "feat/x").exists())
        self.run_in(self.first, *take)
        self.assertEqual(self.body(), taken[0])
        self.assertIn(f"- Owner: `{self.name(self.first)}`\n", self.body())

    def test_epc_task_start_refuses_an_issue_no_orchestrator_owns_naming_the_add(self) -> None:
        self.run_in(self.first, "feature", "start", "18")
        unowned = self.body().replace(f"- Owner: `{self.name(self.first)}`\n", "")
        self.host.edit(REPO, 18, body=unowned)
        run = self.run_in(self.first, "task", "start", "repo#18.1", ok=False)
        self.assertEqual(run.returncode, 1)
        self.assertIn("run `epc feature start 18`", run.stderr)
        self.assertEqual(self.body(), unowned)
        self.run_in(self.first, "feature", "start", "18")
        self.run_in(self.first, "task", "start", "repo#18.1")

    def test_a_finish_of_a_feature_taken_before_it_began_refuses_ahead_of_its_check(self) -> None:
        checkout, _ = self.started()
        taker = self.take()
        ran = self.second / "ran"
        self.check(f"touch {shlex.quote(str(ran))}")
        run = self.finish(ok=False)
        self.assertEqual(run.returncode, 1)
        self.assertIn(f"owned by {taker}", run.stderr)
        self.assertFalse(ran.exists())
        self.assertTrue(checkout.is_dir())

    def test_a_take_during_the_check_that_the_issues_list_lacks_refuses_the_push(self) -> None:
        checkout, _ = self.started()
        head = git("rev-parse", "HEAD", cwd=checkout)
        primary, remote = self.second / "main/repo", self.first / ".remotes/repo.git"
        issues = f"/repos/{REPO}/issues"
        self.host.answers[issues] = copy.deepcopy(self.host.listed_issues(REPO, {}))
        feature = git("rev-parse", "feat/x", cwd=primary)
        refs = git("for-each-ref", cwd=remote)
        epc = [sys.executable, "-B", str(ROOT / "bin" / "epc")]
        self.check(
            f"cd {shlex.quote(str(self.first))} && "
            + shlex.join([*epc, "feature", "take", "feat/x"])
        )
        run = self.finish(ok=False)
        self.assertEqual(run.returncode, 1)
        self.assertIn(f"owned by {self.name(self.first)}", run.stderr)
        self.assertIn(f"- Owner: `{self.name(self.first)}`\n", self.body())
        self.assertEqual(git("for-each-ref", cwd=remote), refs)
        self.assertEqual(git("rev-parse", "feat/x", cwd=primary), feature)
        self.assertEqual(git("branch", "--show-current", cwd=checkout), "task/feat/x/repo-18.1")
        self.assertEqual(git("rev-parse", "HEAD", cwd=checkout), head)
        self.assertEqual(git("status", "--porcelain", cwd=checkout), "")

    def test_a_round_and_a_ruling_on_another_orchestrators_feature_refuse_and_keep_the_comments(
        self,
    ) -> None:
        checkout, _ = self.started()
        head = git("rev-parse", "HEAD", cwd=checkout)
        output, rulings = self.second / "output.md", self.second / "rulings.md"
        output.write_text("1. defect work.txt:1 breaks.\nDefects: 1, suggestions: 0\n")
        rulings.write_text("1. fixed\n")
        task = ("review", "record", "repo#18.1")
        self.run_in(self.second, *task, "--commit", head, "--md", str(output))
        taker = self.take()
        self.commit(checkout, "fix")
        now = git("rev-parse", "HEAD", cwd=checkout)
        del self.host.writes[:]
        for args in (
            (*task, "--commit", now, "--md", str(output)),
            (*task, "--round", "1", "--file", str(rulings)),
            ("review", "record", "18", "--round", "1", "--file", str(rulings)),
        ):
            with self.subTest(args):
                run = self.run_in(self.second, *args, ok=False)
                self.assertEqual(run.returncode, 1)
                self.assertIn(f"owned by {taker}", run.stderr)
                self.assertEqual(self.host.writes, [])

    def test_a_ruling_that_waited_out_a_take_refuses(self) -> None:
        checkout, owner = self.started()
        head = git("rev-parse", "HEAD", cwd=checkout)
        output, rulings = self.second / "output.md", self.second / "rulings.md"
        output.write_text("1. defect work.txt:1 breaks.\nDefects: 1, suggestions: 0\n")
        rulings.write_text("1. fixed\n")
        record = ("review", "record", "repo#18.1")
        self.run_in(self.second, *record, "--commit", head, "--md", str(output))
        comments = f"/repos/{REPO}/issues/18/comments"
        held = copy.deepcopy(self.host.answers[comments])
        taken = self.body().replace(owner, NAME)
        run = overtaken(
            (*record, "--round", "1", "--file", str(rulings)),
            {**ENV, **self.host.env(), **self.host.app_env()},
            self.second,
            "item",
            f"{REPO}#18",
            lambda: self.host.edit(REPO, 18, body=taken),
        )
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertIn(f"owned by {NAME}", run.stderr)
        self.assertEqual(self.host.answers[comments], held)

    def test_epc_sync_names_a_commit_pushed_after_a_takes_fetch_and_its_commands_write_the_line(
        self,
    ) -> None:
        self.started()
        issues = f"/repos/{REPO}/issues"
        listed = self.host.answers[issues]
        stale = copy.deepcopy(self.host.listed_issues(REPO, {}))
        self.take()
        feature = self.second / "feat/x/repo"
        commit = self.commit(feature, "feat: add the first\n\nTask: #18.1")
        git("push", "-q", "origin", "feat/x", cwd=feature)
        named = self.run_in(self.first, "sync").stdout
        line = next(line for line in named.splitlines() if commit[:12] in line)
        self.host.answers[issues] = stale
        lagging = self.run_in(self.first, "sync").stdout
        self.host.answers[issues] = listed
        self.assertIn(line, lagging.splitlines())
        self.assertNotIn("owned by", lagging)
        commands = re.findall(r"`(epc [^`]*)`", line)
        self.assertEqual(commands, ["epc feature take feat/x", "epc task finish repo#18.1 feat/x"])
        for command in commands:
            self.run_in(self.first, *shlex.split(command)[1:])
        self.assertIn(f"- [x] `#18.1` First: {commit[:12]}", self.body())
        for place, ref in (("feat/x/repo", "HEAD"), (".remotes/repo.git", "feat/x")):
            self.assertEqual(git("rev-parse", ref, cwd=self.first / place), commit)
        self.assertNotIn(commit[:12], self.run_in(self.first, "sync").stdout)

    def test_epc_sync_names_a_folders_new_owner_once_and_its_task_and_leaves_the_folder(
        self,
    ) -> None:
        checkout, _ = self.started()
        taker = self.take()
        # The line reads Planned and the PR's base merged; both fixes are the owner's to run.
        self.host.edit(REPO, 18, body=self.body().replace("In progress", "Planned"))
        self.feature_issue(number=17, branch="feat/w")
        self.host.pull(REPO, 41, "alice", head="feat/w", body="- Closes #17", merged=True)
        self.host.pull(REPO, 40, "alice", base="feat/w", head="feat/x", body="- Closes #18")
        self.commit(self.second / "feat/x/repo", "feat: local work")
        out = self.run_in(self.second, "sync").stdout
        owned = [line for line in out.splitlines() if taker in line]
        self.assertEqual(len(owned), 1, out)
        self.assertIn(str(self.second / "feat/x/repo"), owned[0])
        self.assertIn("1 commit of feat/x", owned[0])
        self.assertRegex(out, r"(?m)^repo#18\.1 in progress: 1 commit ahead of feat/x\b")
        for command in ("start", "finish", "cancel"):
            self.assertNotIn(f"epc task {command}", out)
        self.assertIn(f"kept {self.second / 'feat/x'}: ", out)
        self.assertNotIn("owner/repo#40", out)
        self.assertEqual(self.host.pulls[REPO][40]["base"]["ref"], "feat/w")
        self.run_in(self.first, "sync")
        self.assertEqual(self.host.pulls[REPO][40]["base"]["ref"], "main")
        self.assertTrue(checkout.is_dir())
        self.assertTrue((self.second / "feat/x/repo/.git").exists())

    def test_epc_sync_keeps_the_finish_of_its_own_repos_task_where_another_took_the_branch_in_one(
        self,
    ) -> None:
        both = Path(tempfile.mkdtemp(prefix="epicycle-")).resolve()
        self.addCleanup(shutil.rmtree, both)
        self.ws = both
        self.workspace("repo", "lib")
        tasks = "## Tasks\n\n- [ ] `#19.1` First: Planned"
        self.feature_issue(tasks, number=19, repo="owner/lib")
        self.run_in(both, "feature", "start", "feat/x", "--repo", "repo", "--repo", "lib")
        for task, repo in (("repo#18.1", "repo"), ("lib#19.1", "lib")):
            self.run_in(both, "task", "start", task, "feat/x")
            self.commit(both / ".tasks/feat/x" / task.replace("#", "-") / repo, "wip")
        self.host.edit(REPO, 18, body=self.body().replace(self.name(both), NAME))
        out = self.run_in(both, "sync").stdout
        kept = [line for line in out.splitlines() if f"kept {both / 'feat/x'}: " in line]
        self.assertEqual(len(kept), 1, out)
        for command in ("finish", "cancel"):
            self.assertIn(f"epc task {command} lib#19.1", kept[0])
            self.assertNotIn(f"epc task {command} repo#18.1", kept[0])

    def test_epc_worktree_list_ends_with_another_orchestrators_issues_or_says_they_went_unread(
        self,
    ) -> None:
        _, owner = self.started()
        self.host.edit(REPO, 18, "2026-02-03T04:05:06Z")
        body = f"- Owner: `{owner}`"
        self.host.issue(REPO, 19, "mallory", title="`feat/m`: mine", body=body)
        self.host.issue(REPO, 20, "alice", title="An epic", body=body)
        self.host.issue(REPO, 17, "alice", title="`feat/w`: a base", body=f"- Owner: `{BOT}`")
        out = self.run_in(self.first, "worktree", "list").stdout
        group, _, rows = out.partition("other orchestrators\n")
        self.assertRegex(
            rows,
            rf"\A  {REPO}#18 +{re.escape(owner)}, last change 2026-02-03T04:05:06Z\n"
            rf"  {REPO}#17 +no orchestrator \({re.escape(BOT)}\), last change \S+\n\Z",
        )
        self.assertNotIn(f"{REPO}#18", self.run_in(self.second, "worktree", "list").stdout)
        self.host.down()
        out = self.run_in(self.second, "worktree", "list").stdout
        self.assertIn("  feat/x/repo ", out)
        self.assertIn("  .tasks/feat/x/repo-18.1/repo ", out)
        self.assertRegex(
            out.partition("other orchestrators\n")[2], rf"^  {REPO} .*cannot read its open issues"
        )

    def test_a_take_in_the_workspace_holding_the_folder_rewrites_the_line_and_keeps_the_work(
        self,
    ) -> None:
        self.run_in(self.first, "feature", "start", "feat/x")
        self.run_in(self.first, "task", "start", "repo#18.1")
        checkout = self.first / ".tasks/feat/x/repo-18.1/repo"
        self.commit(checkout, "wip")
        name = f"{BOT}/{id_file(self.first).read_text().strip()}"
        owned = self.body()
        self.host.edit(REPO, 18, body=owned.replace(name, BOT))
        refs = git("for-each-ref", "refs/heads", cwd=self.first / "main/repo")
        self.run_in(self.first, "feature", "take", "feat/x")
        self.assertEqual(self.body(), owned)
        self.assertTrue((self.first / "feat/x/repo/.git").exists())
        self.assertTrue(checkout.is_dir())
        self.assertEqual(git("for-each-ref", "refs/heads", cwd=self.first / "main/repo"), refs)

    def test_a_refusal_outside_a_workspace_names_the_owners_workspace_and_no_take(self) -> None:
        self.run_in(self.first, "feature", "start", "feat/x")
        self.host.pull(REPO, 40, "alice", head="feat/x", body="- Closes #18")
        del self.host.writes[:]
        outside = Path(tempfile.mkdtemp(prefix="epicycle-"))
        self.addCleanup(shutil.rmtree, outside)
        run = self.run_in(outside, "pr", "draft", f"{REPO}#40", ok=False)
        self.assertEqual(run.returncode, 1)
        self.assertIn(f"lists {REPO}", run.stderr)
        self.assertNotIn("--take", run.stderr)
        self.assertEqual(self.host.writes, [])

    def test_epc_worktree_list_opens_with_the_name_or_says_that_the_workspace_has_none(
        self,
    ) -> None:
        def opening() -> str:
            return self.run_in(self.first, "worktree", "list").stdout.splitlines()[0]

        self.assertEqual(self.epc("worktree", "list").stdout.splitlines()[0], "main")
        self.assertRegex(opening(), r"^orchestrator: none\b")
        self.assertFalse(id_file(self.first).exists())
        claimed(self.first)
        self.assertEqual(opening(), f"orchestrator: {NAME}")
        claimed(self.first, "7f3a")
        self.assertIn(str(id_file(self.first)), opening())
        claimed(self.first)
        self.host.deny("/app", 503, "unavailable")
        self.assertRegex(opening(), rf"^orchestrator: {ID}\b.*cannot read its login")


class OwnedTextTest(HostCase):
    def test_anothers_feature_whose_title_lost_its_branch_takes_no_change_as_an_epic_does(
        self,
    ) -> None:
        self.workspace("repo")
        self.host.app(installed=True)
        claimed(self.ws)
        env = self.host.app_env()
        body = (
            "- Owner: `other[bot]`\n\n## Needs attention\n\n- [ ] **check.** Try it.\n\n"
            "## Decisions\n\n- **kept.** Text.\n\n## Tasks\n\n- [ ] `#7.1` A part: Planned"
        )
        self.host.issue(REPO, 7, "alice", title="A parser", body=body)
        self.host.feature(REPO, 9, "feat/y", pull=10, owner="other[bot]")
        for name, text in (
            ("old", "Try it."),
            ("new", "Read it."),
            ("no", "Gone."),
            ("kept", "Text."),
        ):
            (self.ws / name).write_text(text)
        rows = (
            ("issue", "needs", "7", "--ask", "look", "At it."),
            ("issue", "needs", "7", "--done", "check"),
            ("issue", "decide", "7", "more", "--file", "new"),
            ("issue", "decide", "7", "kept", "--file", "kept"),
            ("issue", "decide", "10", "more", "--file", "new"),
            ("issue", "edit", "7", "--old", "old", "--new", "new"),
            ("issue", "edit", "7", "--old", "no", "--new", "new"),
        )
        for args in rows:
            with self.subTest(" ".join(args)):
                del self.host.writes[:]
                run = self.epc(*args, ok=False, env=env)
                self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
                self.assertIn("owned by other[bot]", run.stderr)
                self.assertEqual([p for p, _ in self.host.writes if p.startswith("/repos/")], [])
        self.host.epic(REPO, 33, (REPO, 7))
        self.host.edit(REPO, 33, body="- Owner: `other[bot]`\n\nTry it.")
        self.epc("issue", "decide", "33", "more", "--file", "new", env=env)
        self.epc("issue", "edit", "33", "--old", "old", "--new", "new", env=env)
        held = self.host.issues[REPO][33]["body"]
        self.assertIn("**more.** Read it.", held)
        self.assertIn("\n\nRead it.", held)


class SetupTest(HostCase):
    def test_epc_convert_and_epc_sync_make_no_id_and_a_claim_does(self) -> None:
        self.host.app(installed=True)
        env = {**self.host.app_env(), "EPICYCLE_CACHE": str(self.ws / "cache")}
        source, scratch = self.ws / "source", self.ws
        git("init", "-q", "-b", "main", str(source), cwd=scratch)
        (source / "epicycle.json").write_text(json.dumps({"check": "true"}))
        self.commit(source, "chore: start")
        git("clone", "-q", "--bare", str(source), str(scratch / "repo.git"), cwd=scratch)
        self.ws = scratch / "project"
        git("clone", "-q", str(scratch / "repo.git"), str(self.ws), cwd=scratch)
        git("remote", "set-url", "origin", f"https://github.com/{REPO}.git", cwd=self.ws)
        self.feature_issue()
        for command in ("convert", "sync"):
            if command == "convert":
                run(EPC, command, cwd=self.ws, env=epc_env({**ENV, **self.host.env(), **env}))
            else:
                self.epc(command, env=env)
            env.update(
                GIT_CONFIG_COUNT="1",
                GIT_CONFIG_KEY_0=f"url.{scratch / 'repo.git'}.insteadOf",
                GIT_CONFIG_VALUE_0=f"https://github.com/{REPO}.git",
            )
            self.assertFalse(id_file(self.ws).exists(), command)
        self.assertTrue((self.ws / ".epicycle").is_dir())
        self.epc("feature", "start", "feat/x", env=env)
        self.assertTrue(re.fullmatch(r"[0-9a-f]{8}\n", id_file(self.ws).read_text()))
