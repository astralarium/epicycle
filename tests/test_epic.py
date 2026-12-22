"""epc epic refresh, and epc sync's refresh and check of epics."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Sequence
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
GITCONFIG = ROOT / "tests" / "fixtures" / "gitconfig"
sys.path.insert(0, str(HERE))
from hoststub import HostStub  # noqa: E402
from test_tracking import ENV  # noqa: E402
from test_tracking import epc_env  # noqa: E402

REPO, LIB = "owner/repo", "owner/lib"
MARK = "<!-- epc-lists -->"
EPIC = f"/repos/{REPO}/issues/33"


def git(*args: str, cwd: str | Path) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, env=ENV)


class EpicTest(unittest.TestCase):
    def setUp(self) -> None:
        self.host = HostStub().__enter__()
        self.addCleanup(self.host.__exit__)
        self.scratch = Path(tempfile.mkdtemp(prefix="epicycle-"))
        self.addCleanup(subprocess.run, ["rm", "-rf", str(self.scratch)])
        for repo in (REPO, LIB):
            self.host.repo(repo)
            self.host.permission(repo, "alice", "write")
        (self.scratch / "epicycle.json").write_text(
            json.dumps(
                {
                    "repos": {
                        name: {"remotes": {"origin": f"https://github.com/owner/{name}.git"}}
                        for name in ("repo", "lib")
                    }
                }
            )
        )
        self.host.milestone(REPO, 1, "01 Kit", f"The kit.\r\nEpic: {REPO}#33")

    def epc(
        self,
        *args: str,
        cwd: str | Path | None = None,
        ok: bool = True,
        token: bool = True,
        gh: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        """gh: the stub's gh first on PATH."""
        env = {
            k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "EPICYCLE_", "GH_"))
        }
        env.update(GIT_CONFIG_GLOBAL=str(GITCONFIG), GIT_CONFIG_NOSYSTEM="1", **self.host.env())
        if gh:
            (self.scratch / "bin").mkdir(exist_ok=True)
            env["PATH"] = self.host.cli(self.scratch / "bin")
        if not token:
            del env["GH_TOKEN"]
            stubs = self.scratch / "bin"
            stubs.mkdir(exist_ok=True)
            (stubs / "gh").write_text("#!/bin/sh\nexit 1\n")
            (stubs / "gh").chmod(0o755)
            env["PATH"] = f"{stubs}:{env['PATH']}"
        run = subprocess.run(
            [sys.executable, "-B", str(ROOT / "bin" / "epc"), *args],
            cwd=cwd or self.scratch,
            env=epc_env(env),
            capture_output=True,
            text=True,
            timeout=60,
        )
        if ok:
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        return run

    def refresh(self) -> str:
        return self.epc("epic", "refresh", f"{REPO}#33").stdout

    def recorded(self, number: int) -> None:
        primary = self.scratch / "main" / "lib"
        if not primary.exists():
            git("init", "-q", "-b", "main", str(primary), cwd=self.scratch)
            git("remote", "add", "origin", f"https://github.com/{LIB}.git", cwd=primary)
            git(
                "-c",
                "user.name=t",
                "-c",
                "user.email=t@example.invalid",
                "commit",
                "-q",
                "--allow-empty",
                "-m",
                "chore: start",
                cwd=primary,
            )
        sha = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=primary, capture_output=True, text=True, check=True
        ).stdout.strip()
        pull = self.host.pulls[LIB][number]
        pull["head"]["sha"] = sha
        self.host.commit(LIB, sha, "2026-01-01T00:00:00Z")
        git("config", f"branch.{pull['head']['ref']}.epc-checked", sha, cwd=primary)
        data = {
            "review": "feature",
            "rounds": [{"ranges": [{"repo": LIB, "from": sha, "to": sha}], "findings": []}],
        }
        self.host.comment(
            LIB,
            number,
            "alice",
            f"<!-- epc-review {json.dumps(data)} -->\n### Feature review\n",
            "2026-01-01T00:00:00Z",
        )

    def epic(self, body: str = "## Aim\n\nThe aim.", subs: Sequence[tuple[str, int]] = ()) -> None:
        self.host.issue(REPO, 33, "alice", title="The epic", body=body, milestone="01 Kit")
        self.host.sub_issues(REPO, 33, *subs)

    def feature(self, number: int, branch: str, repo: str = REPO, **fields: Any) -> tuple[str, int]:
        self.host.issue(repo, number, "alice", title=f"`{branch}`: a feature", **fields)
        return repo, number

    def body(self) -> str:
        return self.host.answers[EPIC]["body"]

    def all_lists(self) -> list[str]:
        text = self.body()
        return text[text.index(MARK) + len(MARK) + 1 : text.rindex(MARK) - 1].split("\n")

    def lists(self) -> list[str]:
        """The Features and Open items lists."""
        found = self.all_lists()
        return found[found.index("## Features") :]

    def merge_next(self) -> list[str]:
        found = self.all_lists()
        return found[found.index("## Merge next") + 2 : found.index("## Features") - 1]

    def test_epc_epic_refresh_lists_the_sub_issues_in_order_each_with_the_prs_whose_feature_line_names_it(
        self,
    ) -> None:
        subs = self.feature(13, "feat/b"), self.feature(12, "feat/a", state="closed")
        self.epic(subs=subs)
        self.host.pull(REPO, 40, "alice", head="feat/a", body="- Feature: #12", merged=True)
        self.host.pull(REPO, 41, "alice", head="feat/a", state="closed", body="- Feature: #99")
        self.host.pull(REPO, 42, "alice", head="feat/b", body="- Feature: #13")
        self.host.pull(REPO, 43, "alice", head="feat/b", head_repo="alice/repo")
        self.refresh()
        self.assertEqual(
            self.lists(),
            [
                "## Features",
                "",
                "1. #13",
                "   - #42",
                "2. #12",
                "   - #40",
                "",
                "## Open items",
                "",
                "Nothing open.",
            ],
        )

    def test_epc_epic_refresh_writes_the_merge_next_list_first_between_the_markers_a_line_for_each_open_pr_of_its_features_in_sub_issue_order(
        self,
    ) -> None:
        self.epic(subs=[self.feature(13, "feat/b"), self.feature(12, "feat/a")])
        self.host.pull(REPO, 40, "alice", head="feat/a", body="- Feature: #12")
        self.host.pull(REPO, 41, "alice", head="feat/b", draft=True, body="- Feature: #13")
        self.refresh()
        self.assertEqual(self.all_lists()[:2], ["## Merge next", ""])
        self.assertEqual(self.merge_next(), ["- #41", "- #40"])

    def test_the_merge_next_list_holds_an_open_patchs_pr_after_the_features_by_pr_number(
        self,
    ) -> None:
        self.epic(subs=[self.feature(12, "feat/a")])
        self.host.pull(REPO, 50, "alice", head="fix/y", body=f"- Epic: {REPO}#33")
        self.host.pull(REPO, 45, "alice", head="fix/x", body=f"- Epic: {REPO}#33")
        self.host.pull(REPO, 60, "alice", head="feat/a", body="- Feature: #12")
        self.refresh()
        self.assertEqual(self.merge_next(), ["- #60", "- #45", "- #50"])

    def test_the_merge_next_list_leaves_out_a_merged_and_a_closed_pr(self) -> None:
        self.epic(subs=[self.feature(12, "feat/a")])
        self.host.pull(REPO, 40, "alice", head="feat/a", body="- Feature: #12", merged=True)
        self.host.pull(REPO, 41, "alice", head="feat/a", body="- Feature: #12", state="closed")
        self.host.pull(REPO, 42, "alice", head="feat/a", body="- Feature: #12")
        self.host.pull(REPO, 43, "alice", head="fix/x", body=f"- Epic: {REPO}#33", merged=True)
        self.refresh()
        self.assertEqual(self.merge_next(), ["- #42"])

    def test_the_merge_next_list_of_an_epic_without_an_open_pr_reads_nothing_to_merge(self) -> None:
        self.epic(subs=[self.feature(12, "feat/a")])
        self.host.pull(REPO, 40, "alice", head="feat/a", body="- Feature: #12", merged=True)
        self.refresh()
        self.assertEqual(self.merge_next(), ["Nothing to merge."])

    def test_a_merge_next_line_holds_no_ready_or_draft_word(self) -> None:
        self.stacked()
        self.refresh()
        self.assertEqual(self.merge_next(), ["- #40", "- #41"])
        self.host.edit(REPO, 41, draft=True)
        self.refresh()
        self.assertEqual(self.merge_next(), ["- #40", "- #41"])

    def test_epc_epic_refresh_leaves_the_epics_sub_issue_order_as_it_is(self) -> None:
        self.epic(subs=[self.feature(13, "feat/b"), self.feature(12, "feat/a")])
        self.host.pull(REPO, 40, "alice", head="feat/a", body="- Feature: #12")
        self.refresh()
        self.assertEqual(self.host.subs[(REPO, 33)], [(REPO, 13), (REPO, 12)])

    def test_epc_epic_refresh_rewrites_the_lists_of_an_epic_made_from_the_epic_template_and_keeps_its_other_sections(
        self,
    ) -> None:
        template = (ROOT / "skills" / "plan" / "templates" / "epic.md.tmpl").read_text(
            encoding="utf-8"
        )
        self.epic(body=template, subs=[self.feature(12, "feat/a")])
        self.host.pull(REPO, 40, "alice", head="feat/a", body="- Closes #12")
        self.refresh()
        self.assertEqual(
            self.lists(),
            ["## Features", "", "1. #12", "   - #40", "", "## Open items", "", "Nothing open."],
        )
        self.assertEqual(self.body().split(MARK)[-1], template.split(MARK)[-1])

    def stacked(self) -> None:
        self.epic(subs=[self.feature(12, "feat/a"), self.feature(13, "feat/b")])
        self.host.pull(REPO, 40, "alice", head="feat/a", draft=True, body="- Closes #12")
        self.host.pull(
            REPO,
            41,
            "alice",
            head="feat/b",
            base="feat/a",
            body="- Closes #13\n\n## Needs attention\n\nNothing: ready to merge after #40.",
        )

    def test_epc_epic_refresh_lists_a_ready_stacked_pr_as_41_ready_after_40_and_a_draft_as_41(
        self,
    ) -> None:
        self.stacked()
        self.refresh()
        self.assertEqual(
            self.lists()[2:6], ["1. #12", "   - #40", "2. #13", "   - #41 ready after #40"]
        )
        self.host.edit(REPO, 41, draft=True)
        self.refresh()
        self.assertEqual(self.lists()[2:6], ["1. #12", "   - #40", "2. #13", "   - #41"])

    def test_the_epics_features_list_names_a_ready_pr_without_a_base_pr_as_the_pr_alone_and_a_ready_pr_whose_base_pr_is_open_as_ready_after_the_base(
        self,
    ) -> None:
        listed = f"{MARK}\n## Features\n\n1. #12\n   - #40 ready\n2. #13\n   - #41\n{MARK}"
        self.epic(body=listed, subs=[self.feature(12, "feat/a"), self.feature(13, "feat/b")])
        self.host.pull(REPO, 40, "alice", head="feat/a", body="- Closes #12")
        self.host.pull(REPO, 41, "alice", head="feat/b", base="feat/a", body="- Closes #13")
        self.refresh()
        self.assertEqual(
            self.lists()[2:6], ["1. #12", "   - #40", "2. #13", "   - #41 ready after #40"]
        )

    def test_epc_epic_refresh_after_40_merged_lists_the_ready_41_as_41_alone(self) -> None:
        self.stacked()
        self.refresh()
        self.host.edit(REPO, 40, merged=True)
        self.refresh()
        self.assertEqual(self.lists()[2:6], ["1. #12", "   - #40", "2. #13", "   - #41"])
        self.host.pulls[REPO][41]["base"]["ref"] = "main"
        self.refresh()
        self.assertEqual(self.lists()[2:6], ["1. #12", "   - #40", "2. #13", "   - #41"])
        self.assertEqual(
            self.host.answers[f"/repos/{REPO}/issues/41"]["body"],
            "- Closes #13\n\n## Needs attention\n\nNothing: ready to merge after #40.",
        )

    def test_a_closed_pr_whose_body_holds_closes_12_belongs_to_issue_12(self) -> None:
        self.epic(subs=[self.feature(12, "feat/a", state="closed")])
        self.host.pull(
            REPO, 40, "alice", head="feat/a", state="closed", body="- Closes #12\n- Epic: #33"
        )
        self.host.pull(REPO, 41, "alice", head="feat/a", state="closed", body="- Closes #99")
        self.refresh()
        self.assertEqual(self.lists()[:4], ["## Features", "", "1. #12", "   - #40"])
        self.assertNotIn("   - #41", self.lists())

    def test_a_closed_pr_whose_body_holds_the_line_feature_12_belongs_to_issue_12(self) -> None:
        self.epic(subs=[self.feature(12, "feat/a", state="closed")])
        self.host.pull(REPO, 40, "alice", head="feat/a", state="closed", body="- Feature: #12")
        self.refresh()
        self.assertEqual(self.lists()[:4], ["## Features", "", "1. #12", "   - #40"])

    def test_epc_epic_refresh_lists_a_features_pr_under_its_sub_issue_alone_its_epic_line_counting_no_patch(
        self,
    ) -> None:
        self.epic(subs=[self.feature(12, "feat/a"), self.feature(13, "feat/b", state="closed")])
        self.host.set_status(REPO, 33)
        self.host.set_status(REPO, 12, "Todo")
        self.host.set_status(REPO, 13, "Not planned")
        for number, issue, head in ((40, 12, "feat/a"), (41, 13, "feat/b")):
            self.host.pull(
                REPO,
                number,
                "alice",
                head=head,
                draft=True,
                body=f"- Closes #{issue}\n- Epic: #33\n\n## Needs attention\n\nNothing: agents are working.",
            )
        out = self.refresh()
        self.assertEqual(
            self.lists(),
            [
                "## Features",
                "",
                "1. #12",
                "   - #40",
                "2. #13",
                "",
                "## Open items",
                "",
                "Nothing open.",
            ],
        )
        self.assertNotIn("left out", out)
        self.assertEqual(self.host.status_name(REPO, 33), "Backlog")

    def test_a_pr_already_listed_under_a_feature_stays_listed(self) -> None:
        self.epic(
            body=f"{MARK}\n## Features\n\n1. #12\n   - #7\n{MARK}",
            subs=[self.feature(12, "feat/a")],
        )
        self.host.pull(REPO, 7, "alice", head="other", state="closed")
        self.host.pull(REPO, 40, "alice", head="feat/a")
        self.refresh()
        self.assertEqual(self.lists()[:4], ["## Features", "", "1. #12", "   - #7"])
        self.assertEqual(self.lists()[4], "   - #40")

    def test_a_repo_is_of_the_epic_where_a_milestones_description_names_the_epic_whatever_the_milestones_title(
        self,
    ) -> None:
        self.host.milestone(LIB, 4, "Anything", f"Epic: {REPO}#33")
        self.host.milestone(REPO, 2, "Epic 33", "Epic: other/x#33")
        self.epic()
        self.host.issue(LIB, 5, "alice", milestone="Anything")
        self.host.issue(REPO, 6, "alice", milestone="Epic 33")
        self.refresh()
        self.assertEqual(self.lists()[-1], "- owner/lib#5")
        self.assertNotIn("- #6", self.lists())

    def test_epc_epic_refresh_lists_the_milestones_other_open_issues_under_open_items(self) -> None:
        self.epic(subs=[self.feature(12, "feat/a", milestone="01 Kit")])
        self.host.issue(REPO, 21, "alice", milestone="01 Kit")
        self.host.issue(REPO, 20, "alice", milestone="01 Kit")
        self.host.issue(REPO, 22, "alice", milestone="01 Kit", state="closed")
        self.host.pull(REPO, 23, "alice", milestone="01 Kit")
        self.host.issue(REPO, 24, "alice")
        self.refresh()
        self.assertEqual(self.lists()[-4:], ["## Open items", "", "- #20", "- #21"])

    def test_epc_epic_refresh_writes_nothing_yet_under_features_while_the_epic_has_no_feature(
        self,
    ) -> None:
        self.epic(
            body=f"{MARK}\n## Features\n\nNothing yet.\n\n## Open items\n\nNothing open.\n{MARK}"
        )
        self.host.issue(REPO, 20, "alice", milestone="01 Kit")
        self.refresh()
        self.assertEqual(
            self.lists(), ["## Features", "", "Nothing yet.", "", "## Open items", "", "- #20"]
        )

    def test_epc_epic_refresh_writes_nothing_open_under_open_items_once_its_list_empties(
        self,
    ) -> None:
        self.epic(
            body=f"{MARK}\n## Features\n\n1. #12\n\n## Open items\n\n- #20\n{MARK}",
            subs=[self.feature(12, "feat/a")],
        )
        self.host.issue(REPO, 20, "alice", milestone="01 Kit", state="closed")
        self.refresh()
        self.assertEqual(
            self.lists(), ["## Features", "", "1. #12", "", "## Open items", "", "Nothing open."]
        )

    def test_the_epics_lists_name_each_item_with_no_needs_you_marker(self) -> None:
        self.epic(subs=[self.feature(12, "feat/a", assignees=["bob"])])
        self.host.pull(REPO, 40, "alice", head="feat/a", draft=True, assignees=["bob"])
        self.host.issue(REPO, 20, "alice", milestone="01 Kit", assignees=["bob"])
        self.host.issue(REPO, 21, "alice", milestone="01 Kit")
        self.refresh()
        self.assertEqual(
            self.lists(),
            ["## Features", "", "1. #12", "   - #40", "", "## Open items", "", "- #20", "- #21"],
        )

    def test_an_entry_naming_a_branch_in_place_of_an_issue_keeps_its_ordinal_and_its_prs(
        self,
    ) -> None:
        listed = f"{MARK}\n## Features\n\n1. #12\n2. `refactor/config`\n   - #9\n{MARK}"
        self.epic(body=listed, subs=[self.feature(12, "feat/a"), self.feature(13, "feat/b")])
        self.host.pull(REPO, 9, "alice", head="refactor/config", merged=True)
        self.refresh()
        self.assertEqual(
            self.lists()[:6],
            ["## Features", "", "1. #12", "2. `refactor/config`", "   - #9", "3. #13"],
        )

    def test_epc_epic_refresh_lists_an_open_patchs_pr_naming_the_epic(self) -> None:
        self.epic(subs=[self.feature(12, "feat/a")])
        self.host.pull(REPO, 40, "alice", head="fix/b", body="- Epic: #33\n\n## Needs attention")
        self.host.pull(LIB, 41, "alice", head="fix/c", body=f"Epic: {REPO}#33")
        self.host.pull(REPO, 42, "alice", head="fix/d", body="- Epic: #34")
        self.host.pull(REPO, 43, "bob", head="fix/e", body="- Epic: #33")
        self.host.pull(REPO, 44, "alice", head="fix/f", head_repo="alice/repo", body="- Epic: #33")
        self.refresh()
        self.assertEqual(
            self.lists(),
            [
                "## Features",
                "",
                "1. #12",
                "2. `fix/b`",
                "   - #40",
                "3. `fix/c`",
                "   - owner/lib#41",
                "",
                "## Open items",
                "",
                "Nothing open.",
            ],
        )

    def test_a_patch_in_another_repo_whose_epic_line_names_owner_repo_n_is_in_the_epics_lists(
        self,
    ) -> None:
        self.epic(subs=[self.feature(12, "feat/a")])
        self.host.set_status(REPO, 33)
        self.host.pull(
            LIB,
            40,
            "alice",
            head="fix/b",
            draft=True,
            body=f"- Epic: {REPO}#33\n\n## Needs attention\n\nNothing.",
        )
        self.recorded(40)
        self.epc("pr", "ready", f"{LIB}#40", gh=True)
        self.assertEqual(self.body(), "## Aim\n\nThe aim.")
        self.refresh()
        self.assertEqual(
            self.lists(),
            [
                "## Features",
                "",
                "1. #12",
                "2. `fix/b`",
                "   - owner/lib#40",
                "",
                "## Open items",
                "",
                "Nothing open.",
            ],
        )
        self.assertEqual(self.host.status_name(REPO, 33), "In progress")

    def test_a_pr_whose_epic_line_names_a_missing_repo_leaves_the_epics_refresh_working(
        self,
    ) -> None:
        self.epic(subs=[self.feature(12, "feat/a")])
        self.host.pull(LIB, 41, "alice", head="fix/b", body="- Epic: owner/gone#5")
        self.host.pull(LIB, 42, "alice", head="fix/c", body=f"- Epic: {REPO}#33")
        self.refresh()
        self.assertEqual(
            self.lists(),
            [
                "## Features",
                "",
                "1. #12",
                "2. `fix/c`",
                "   - owner/lib#42",
                "",
                "## Open items",
                "",
                "Nothing open.",
            ],
        )

    def missing_repo_patch(self) -> None:
        self.host.pull(
            LIB,
            40,
            "alice",
            head="fix/b",
            draft=True,
            body="- Epic: owner/gone#5\n\n## Needs attention\n\nNothing.",
        )
        self.recorded(40)

    def test_epc_pr_ready_on_a_pr_whose_epic_line_names_a_missing_repo_marks_it_ready_and_exits_0(
        self,
    ) -> None:
        self.missing_repo_patch()
        self.epc("pr", "ready", f"{LIB}#40", gh=True)
        self.assertFalse(self.host.answers[f"/repos/{LIB}/pulls/40"]["draft"])

    def test_epc_pr_needs_on_a_pr_whose_epic_line_names_a_missing_repo_exits_0(self) -> None:
        self.missing_repo_patch()
        self.epc("pr", "needs", f"{LIB}#40", "--ask", "question", "A question", gh=True)

    def test_a_prs_epic_line_naming_an_issue_that_is_no_epic_changes_that_issue_in_no_way(
        self,
    ) -> None:
        self.epic(subs=[self.feature(12, "feat/a")])
        self.host.issue(LIB, 33, "alice", title="A bug", body="The bug.")
        self.host.set_status(LIB, 33)
        self.host.pull(
            LIB,
            40,
            "alice",
            head="fix/b",
            draft=True,
            body="- Epic: #33\n\n## Needs attention\n\nNothing.",
        )
        self.recorded(40)
        self.epc("pr", "ready", f"{LIB}#40", gh=True)
        self.assertEqual(
            [path for path, data in self.host.writes if path.startswith(f"/repos/{LIB}/issues/33")],
            [],
        )
        self.assertEqual(self.host.answers[f"/repos/{LIB}/issues/33"]["body"], "The bug.")
        self.assertEqual(self.host.status_name(LIB, 33), "Backlog")

    def test_epc_epic_refresh_lists_a_patchs_pr_once_under_its_feature_issue_once_the_issue_opens(
        self,
    ) -> None:
        listed = f"{MARK}\n## Features\n\n1. #12\n2. #40\n   - a note\n{MARK}"
        self.epic(body=listed, subs=[self.feature(12, "feat/a"), self.feature(13, "fix/b")])
        self.host.pull(
            REPO,
            40,
            "alice",
            head="fix/b",
            body="- Epic: #33\n- Feature: #13\n\n## Needs attention",
        )
        out = self.refresh()
        self.assertEqual(
            self.lists(),
            [
                "## Features",
                "",
                "1. #12",
                "2. #13",
                "   - #40",
                "",
                "## Open items",
                "",
                "Nothing open.",
            ],
        )
        self.assertIn(
            "owner/repo#40 left out of owner/repo#33: listed under its feature issue", out
        )

    def patch_pulls(self) -> None:
        self.host.pull(REPO, 40, "alice", head="fix/b", body="- Epic: #33")

    def test_a_patch_listed_in_the_branch_form_stays_one_entry_with_its_ordinal_and_a_refreshed_status(
        self,
    ) -> None:
        listed = f"{MARK}\n## Features\n\n1. #12\n5. `fix/b`\n   - #40\n{MARK}"
        self.epic(body=listed, subs=[self.feature(12, "feat/a")])
        self.host.pull(REPO, 39, "alice", head="fix/a", body="- Epic: #33")
        self.host.pull(REPO, 40, "alice", head="fix/b", base="fix/a", body="- Epic: #33")
        self.refresh()
        self.assertEqual(
            self.lists()[:8],
            [
                "## Features",
                "",
                "1. #12",
                "2. `fix/a`",
                "   - #39",
                "3. `fix/b`",
                "   - #40 ready after #39",
                "",
            ],
        )

    def test_a_patch_in_the_bare_form_converts_to_the_branch_form_keeping_its_ordinal(self) -> None:
        listed = f"{MARK}\n## Features\n\n1. #12\n7. #40\n{MARK}"
        self.epic(body=listed, subs=[self.feature(12, "feat/a")])
        self.patch_pulls()
        self.refresh()
        self.assertEqual(
            self.lists()[:6], ["## Features", "", "1. #12", "2. `fix/b`", "   - #40", ""]
        )

    def test_a_branch_entry_whose_nested_pr_now_belongs_to_a_feature_issue_is_dropped_with_a_note(
        self,
    ) -> None:
        listed = f"{MARK}\n## Features\n\n1. #12\n2. `fix/b`\n   - #40\n{MARK}"
        self.epic(body=listed, subs=[self.feature(12, "feat/a"), self.feature(13, "fix/b")])
        self.host.pull(
            REPO,
            40,
            "alice",
            head="fix/b",
            body="- Epic: #33\n- Feature: #13\n\n## Needs attention",
        )
        out = self.refresh()
        self.assertEqual(
            self.lists(),
            [
                "## Features",
                "",
                "1. #12",
                "2. #13",
                "   - #40",
                "",
                "## Open items",
                "",
                "Nothing open.",
            ],
        )
        self.assertIn(
            "owner/repo#40 left out of owner/repo#33: listed under its feature issue", out
        )

    def test_a_branch_entry_whose_nested_pr_merged_stays(self) -> None:
        listed = f"{MARK}\n## Features\n\n1. `fix/b`\n   - #40\n2. #12\n{MARK}"
        self.epic(body=listed, subs=[self.feature(12, "feat/a")])
        self.host.pull(REPO, 40, "alice", head="fix/b", body="- Epic: #33", merged=True)
        self.refresh()
        self.assertEqual(
            self.lists(),
            [
                "## Features",
                "",
                "1. `fix/b`",
                "   - #40",
                "2. #12",
                "",
                "## Open items",
                "",
                "Nothing open.",
            ],
        )

    def test_a_public_epic_leaves_a_private_repos_patch_out_of_the_branch_form(self) -> None:
        self.host.repo(LIB, private=True)
        self.epic(subs=[self.feature(12, "feat/a")])
        self.host.pull(LIB, 41, "alice", head="fix/c", body=f"- Epic: {REPO}#33")
        self.refresh()
        self.assertEqual(
            self.lists(), ["## Features", "", "1. #12", "", "## Open items", "", "Nothing open."]
        )

    def test_a_public_epic_drops_a_hand_listed_private_repo_patch_in_each_entry_form_with_a_note(
        self,
    ) -> None:
        self.host.repo(LIB, private=True)
        listed = (
            f"{MARK}\n## Features\n\n1. #12\n2. owner/lib#41\n3. `fix/d`\n   - owner/lib#42\n{MARK}"
        )
        self.epic(body=listed, subs=[self.feature(12, "feat/a")])
        self.host.pull(LIB, 41, "alice", head="fix/c", body=f"- Epic: {REPO}#33")
        self.host.pull(LIB, 42, "alice", head="fix/d", body=f"- Epic: {REPO}#33")
        out = self.refresh()
        self.assertEqual(
            self.lists(), ["## Features", "", "1. #12", "", "## Open items", "", "Nothing open."]
        )
        self.assertNotIn("fix/", self.body())
        for number in (41, 42):
            self.assertIn(
                f"owner/lib#{number} left out of owner/repo#33: an item of a private repo in a public issue",
                out,
            )

    def test_a_listed_patch_keeps_its_ordinal_once_merged(self) -> None:
        listed = f"{MARK}\n## Features\n\n1. #40\n2. #12\n{MARK}"
        self.epic(body=listed, subs=[self.feature(12, "feat/a")])
        self.host.pull(REPO, 40, "alice", head="fix/b", body="- Epic: #33", merged=True)
        self.refresh()
        self.assertEqual(
            self.lists(),
            [
                "## Features",
                "",
                "1. `fix/b`",
                "   - #40",
                "2. #12",
                "",
                "## Open items",
                "",
                "Nothing open.",
            ],
        )

    def test_a_listed_pr_whose_body_names_no_epic_line_of_it_is_dropped_with_a_note(self) -> None:
        listed = f"{MARK}\n## Features\n\n1. #12\n2. #40\n{MARK}"
        self.epic(body=listed, subs=[self.feature(12, "feat/a")])
        self.host.pull(REPO, 40, "alice", head="fix/b", body="A change.")
        out = self.refresh()
        self.assertEqual(
            self.lists(), ["## Features", "", "1. #12", "", "## Open items", "", "Nothing open."]
        )
        self.assertIn(
            "owner/repo#40 left out of owner/repo#33: a PR with no Epic line naming the epic", out
        )

    def test_a_listed_pr_of_a_fork_or_an_author_outside_the_core_trust_level_is_dropped_with_a_note_naming_why(
        self,
    ) -> None:
        listed = f"{MARK}\n## Features\n\n1. #12\n2. #40\n3. #41\n{MARK}"
        self.epic(body=listed, subs=[self.feature(12, "feat/a")])
        self.host.pull(REPO, 40, "alice", head="fix/b", head_repo="alice/repo", body="- Epic: #33")
        self.host.pull(REPO, 41, "bob", head="fix/c", body="- Epic: #33")
        out = self.refresh()
        self.assertEqual(
            self.lists(), ["## Features", "", "1. #12", "", "## Open items", "", "Nothing open."]
        )
        self.assertIn("owner/repo#40 left out of owner/repo#33: a fork's PR", out)
        self.assertIn(
            "owner/repo#41 left out of owner/repo#33: a PR by an author outside the core trust level",
            out,
        )

    def test_epc_epic_refresh_lists_each_features_issue_with_its_own_repos_pr(self) -> None:
        self.epic(subs=[self.feature(12, "feat/a"), self.feature(4, "feat/a", repo=LIB)])
        self.host.pull(REPO, 40, "alice", head="feat/a")
        self.host.pull(LIB, 3, "alice", head="feat/a")
        self.refresh()
        self.assertEqual(
            self.lists()[2:6], ["1. #12", "   - #40", "2. owner/lib#4", "   - owner/lib#3"]
        )

    def test_a_public_epic_issue_omits_the_items_of_a_private_repo(self) -> None:
        self.host.repo(LIB, private=True)
        self.host.milestone(LIB, 4, "Kit", f"Epic: {REPO}#33")
        self.epic(subs=[self.feature(12, "feat/a"), self.feature(7, "feat/b", repo=LIB)])
        self.host.pull(LIB, 3, "alice", head="feat/b")
        self.host.issue(LIB, 5, "alice", milestone="Kit")
        out = self.refresh()
        self.assertEqual(
            self.lists(), ["## Features", "", "1. #12", "", "## Open items", "", "Nothing open."]
        )
        self.assertNotIn("owner/lib", self.body())
        self.assertIn(
            "owner/lib#7 left out of owner/repo#33: an item of a private repo in a public issue",
            out,
        )

    def test_epc_epic_refresh_keeps_the_body_outside_its_markers(self) -> None:
        self.epic(
            body=f"Intro.\r\n\r\n{MARK}\r\nstale\r\n{MARK}\r\n\r\n## Aim\r\n\r\nThe aim.",
            subs=[self.feature(12, "feat/a")],
        )
        self.refresh()
        self.assertEqual(
            self.body(),
            f"Intro.\r\n\r\n{MARK}\r\n## Merge next\r\n\r\nNothing to merge.\r\n\r\n## Features\r\n\r\n1. #12\r\n\r\n## Open items\r\n\r\nNothing open.\r\n"
            f"{MARK}\r\n\r\n## Aim\r\n\r\nThe aim.",
        )

    def test_a_body_without_markers_gains_the_marked_lists_after_its_first_section(self) -> None:
        self.epic(
            body="## Aim\n\nThe aim.\n\n## Delivers\n\nThe kit.", subs=[self.feature(12, "feat/a")]
        )
        self.refresh()
        self.assertEqual(
            self.body(),
            f"## Aim\n\nThe aim.\n\n{MARK}\n## Merge next\n\nNothing to merge.\n\n## Features\n\n1. #12\n\n## Open items\n\nNothing open.\n"
            f"{MARK}\n\n## Delivers\n\nThe kit.",
        )

    def test_a_second_epc_epic_refresh_writes_nothing(self) -> None:
        self.epic(subs=[self.feature(12, "feat/a")])
        self.host.pull(REPO, 40, "alice", head="feat/a")
        self.assertIn("owner/repo#33 refreshed", self.refresh())
        self.assertIn("owner/repo#33 already current", self.refresh())
        self.assertEqual(len(self.host.writes), 1)

    def test_a_body_changed_on_the_host_between_the_read_and_the_write_keeps_that_change(
        self,
    ) -> None:
        self.epic(subs=[self.feature(12, "feat/a")])
        self.host.after_read(
            EPIC, lambda: self.host.answers[EPIC].update(body="## Aim\n\nA new aim.")
        )
        self.refresh()
        self.assertEqual(
            self.body(),
            f"## Aim\n\nA new aim.\n\n{MARK}\n## Merge next\n\nNothing to merge.\n\n## Features\n\n1. #12\n\n## Open items\n\nNothing open.\n{MARK}",
        )

    def test_two_entries_naming_branches_at_one_ordinal_both_stay(self) -> None:
        listed = f"{MARK}\n## Features\n\n1. `a`\n   - #9\n1. `b`\n   - #10\n{MARK}"
        self.epic(body=listed, subs=[self.feature(12, "feat/a")])
        for number in (9, 10):
            self.host.pull(REPO, number, "alice", head=f"x{number}", merged=True)
        self.refresh()
        self.assertEqual(self.lists()[2:7], ["1. `a`", "   - #9", "2. `b`", "   - #10", "3. #12"])

    def test_an_entry_naming_a_sub_issue_then_text_is_read_as_that_sub_issue_keeping_the_text(
        self,
    ) -> None:
        for head in ("#12: the config", "#12 the config"):
            with self.subTest(head=head):
                self.epic(
                    body=f"{MARK}\n## Features\n\n1. {head}\n   - #7\n{MARK}",
                    subs=[self.feature(12, "feat/a", assignees=["bob"])],
                )
                self.host.pull(REPO, 7, "alice", head="other", merged=True)
                self.refresh()
                self.assertEqual(self.lists()[2:5], [f"1. {head}", "   - #7", ""])

    def test_an_entry_opening_with_an_items_url_and_a_fragment_stays_as_written(self) -> None:
        head = "https://github.com/owner/repo/issues/13#issuecomment-1 see"
        self.epic(
            body=f"{MARK}\n## Features\n\n1. {head}\n{MARK}", subs=[self.feature(12, "feat/a")]
        )
        self.refresh()
        self.assertEqual(self.lists()[2:4], [f"1. {head}", "2. #12"])

    def test_a_nested_bare_number_stays_text(self) -> None:
        self.epic(
            body=f"{MARK}\n## Features\n\n1. #12\n   - 7\n{MARK}", subs=[self.feature(12, "feat/a")]
        )
        self.host.pull(REPO, 7, "alice", head="other", merged=True, assignees=["bob"])
        self.refresh()
        self.assertEqual(self.lists()[2:5], ["1. #12", "   - 7", ""])

    def test_an_entry_opening_with_a_bare_number_stays_as_written_with_its_nested_lines(
        self,
    ) -> None:
        self.epic(
            body=f"{MARK}\n## Features\n\n1. 2026 roadmap\n   - notes\n{MARK}",
            subs=[self.feature(12, "feat/a")],
        )
        out = self.refresh()
        self.assertEqual(self.lists()[2:5], ["1. 2026 roadmap", "   - notes", "2. #12"])
        self.assertNotIn("left out", out)

    def test_a_listed_item_the_host_has_gone_keeps_its_line(self) -> None:
        self.epic(
            body=f"{MARK}\n## Features\n\n1. #12\n   - #8\n   - gone/repo#4\n{MARK}",
            subs=[self.feature(12, "feat/a")],
        )
        self.refresh()
        self.assertEqual(self.lists()[2:5], ["1. #12", "   - #8", "   - gone/repo#4"])

    def test_an_entry_whose_issue_left_the_sub_issues_is_dropped_with_a_note(self) -> None:
        self.epic(
            body=f"{MARK}\n## Features\n\n1. #11\n   - #7\n2. #12\n{MARK}",
            subs=[self.feature(12, "feat/a")],
        )
        self.host.issue(REPO, 11, "alice")
        self.host.pull(REPO, 7, "alice", head="other", merged=True)
        out = self.refresh()
        self.assertEqual(self.lists()[2:3], ["1. #12"])
        self.assertIn("owner/repo#11 left out of owner/repo#33: no longer a sub-issue", out)

    def test_an_open_pr_of_a_features_branch_that_an_author_outside_the_core_trust_level_opened_is_left_unlisted(
        self,
    ) -> None:
        self.epic(subs=[self.feature(12, "feat/a")])
        self.host.pull(REPO, 7, "bob", head="feat/a")
        self.refresh()
        self.assertEqual(self.lists()[2:3], ["1. #12"])
        self.assertNotIn("#7", self.body())

    def test_epc_epic_refresh_refuses_an_epic_an_author_outside_the_core_trust_level_opened_naming_an_issue_the_user_or_a_writer_opened(
        self,
    ) -> None:
        self.host.issue(REPO, 33, "bob", title="The epic", body="## Aim", milestone="01 Kit")
        self.host.sub_issues(REPO, 33)
        run = self.epc("epic", "refresh", f"{REPO}#33", ok=False)
        self.assertEqual(run.returncode, 1)
        self.assertIn(
            "owner/repo#33 issue open bob: opened by an author outside the core trust level; "
            "name an issue you or a writer opened as the epic",
            run.stderr,
        )
        self.assertEqual(self.body(), "## Aim")

    def test_epc_epic_refresh_refuses_a_pr(self) -> None:
        self.host.pull(REPO, 40, "alice")
        run = self.epc("epic", "refresh", f"{REPO}#40", ok=False)
        self.assertEqual(run.returncode, 1)
        self.assertIn("owner/repo#40 is a PR; an epic is an issue", run.stderr)

    def primaries(self) -> None:
        for name in ("repo", "lib"):
            remote = self.scratch / f"{name}.git"
            git("init", "-q", "--bare", "-b", "main", str(remote), cwd=self.scratch)
            source = self.scratch / f"{name}-source"
            git("init", "-q", "-b", "main", str(source), cwd=self.scratch)
            git(
                "-c",
                "user.name=t",
                "-c",
                "user.email=t@t",
                "commit",
                "-q",
                "--allow-empty",
                "-m",
                "start",
                cwd=source,
            )
            git("push", "-q", str(remote), "main", cwd=source)
            git("clone", "-q", str(remote), str(self.scratch / "main" / name), cwd=self.scratch)

    def merged_folder(self, branch: str) -> None:
        self.epc("worktree", "add", branch, "--repo", "repo")
        checkout = self.scratch / branch.replace("/", "-") / "repo"
        (checkout / "work.txt").write_text("work\n")
        git("add", "work.txt", cwd=checkout)
        git(
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@t",
            "commit",
            "-q",
            "-m",
            "feat: work",
            cwd=checkout,
        )
        git("push", "-q", "-u", "origin", branch, cwd=checkout)
        git("push", "-q", "origin", f"{branch}:main", cwd=checkout)

    def test_epc_sync_after_a_merge_leaves_the_epics_body_as_it_was_and_names_the_epic_with_epc_epic_refresh(
        self,
    ) -> None:
        self.epic(subs=[self.feature(12, "feat/a", state="closed")])
        self.host.issue(LIB, 7, "alice", assignees=["alice"], body="## Needs attention\n\n- [x] C")
        self.host.pull(
            REPO, 40, "alice", head="feat/a", body="- Closes #12", merged=True, milestone="01 Kit"
        )
        self.primaries()
        self.merged_folder("feat/a")
        run = self.epc("sync")
        self.assertFalse((self.scratch / "feat-a").exists(), run.stdout)
        self.assertEqual(self.body(), "## Aim\n\nThe aim.")
        self.assertEqual([path for path, _ in self.host.writes], [])
        self.assertIn(
            "owner/repo#33: its lists differ from the host's items; run "
            "`epc epic refresh owner/repo#33`\n",
            run.stdout,
        )

    def test_epc_sync_names_an_epic_whose_merge_next_list_alone_differs(self) -> None:
        listed = f"{MARK}\n## Merge next\n\nNothing to merge.\n\n## Features\n\n1. #12\n   - #40\n\n## Open items\n\nNothing open.\n{MARK}"
        self.epic(body=listed, subs=[self.feature(12, "feat/a")])
        self.host.pull(REPO, 40, "alice", head="feat/a", body="- Closes #12")
        self.primaries()
        run = self.epc("sync")
        self.assertIn(
            "owner/repo#33: its lists differ from the host's items; run "
            "`epc epic refresh owner/repo#33`\n",
            run.stdout,
        )
        self.assertEqual([path for path, _ in self.host.writes], [])
        self.refresh()
        self.assertEqual(self.merge_next(), ["- #40"])
        self.assertNotIn("its lists differ", self.epc("sync").stdout)

    def test_epc_sync_without_a_merge_writes_no_epic(self) -> None:
        self.epic(subs=[self.feature(12, "feat/a")])
        self.primaries()
        run = self.epc("sync")
        self.assertEqual(self.body(), "## Aim\n\nThe aim.")
        self.assertIn(
            "owner/repo#33: its lists differ from the host's items; run "
            "`epc epic refresh owner/repo#33`\n",
            run.stdout,
        )
        self.assertEqual([path for path, _ in self.host.writes], [])

    def test_epc_sync_reports_an_epic_current_whose_lists_differ_from_its_body_in_trailing_whitespace_alone(
        self,
    ) -> None:
        self.epic(
            body=f"## Aim\n\nThe aim.\n\n{MARK}\n## Merge next\n\nNothing to merge.\n\n## Features\n\n1. #12  \n\n## Open items\n\nNothing open.\n"
            f"{MARK}\n",
            subs=[self.feature(12, "feat/a")],
        )
        self.primaries()
        run = self.epc("sync")
        self.assertNotIn("its lists differ", run.stdout)
        self.assertIn("owner/repo#33 already current", self.refresh())
        self.assertEqual([path for path, _ in self.host.writes], [])

    def test_epc_sync_names_the_fix_of_an_epic_an_author_outside_the_core_trust_level_opened_and_no_rerun(
        self,
    ) -> None:
        self.host.issue(REPO, 33, "bob", title="The epic", body="## Aim", milestone="01 Kit")
        self.host.sub_issues(REPO, 33)
        self.primaries()
        run = self.epc("sync", ok=False)
        self.assertIn(
            "owner/repo#33 issue open bob: opened by an author outside the core trust level; "
            "name an issue you or a writer opened as the epic\n",
            run.stderr,
        )
        self.assertNotIn("rerun epc epic refresh", run.stderr)
        self.assertEqual(self.body(), "## Aim")

    def test_epc_sync_without_a_token_warns_and_skips_the_epics_lists(self) -> None:
        self.epic(body="Kept.", subs=[self.feature(12, "feat/a")])
        self.primaries()
        run = self.epc("sync", token=False)
        self.assertIn(
            "epc: skipped the host steps of GitHub: no GitHub token; set GH_TOKEN or run `gh auth login`",
            run.stdout,
        )
        self.assertEqual(self.body(), "Kept.")
        self.assertEqual(self.host.requests, [])

    def statused(self, *numbers_statuses: tuple[int, str]) -> None:
        subs = [
            self.feature(number, f"feat/{number}", state="closed" if held == "Done" else "open")
            for number, held in numbers_statuses
        ]
        self.epic(subs=subs)
        self.host.set_status(REPO, 33)
        for number, held in numbers_statuses:
            self.host.set_status(REPO, number, held)

    def statuses(self, *numbers: int) -> list[str]:
        return [self.host.status_name(REPO, number) for number in numbers]

    def test_epc_epic_refresh_counts_no_patch_for_a_features_pr_whose_issue_is_closed_its_epic_line_naming_the_epic(
        self,
    ) -> None:
        self.statused((12, "Done"))
        self.host.pull(
            REPO,
            40,
            "alice",
            head="feat/12",
            body="- Closes #12\n- Epic: #33\n\n## Needs attention",
        )
        out = self.refresh()
        self.assertEqual(
            self.lists(), ["## Features", "", "1. #12", "", "## Open items", "", "Nothing open."]
        )
        self.assertIn("owner/repo#33 closed: its features merged\n", out)

    def test_a_patch_pr_whose_body_holds_closes_40_stays_a_patch_listed_and_keeping_its_epic_open(
        self,
    ) -> None:
        self.statused((12, "Done"))
        self.host.pull(
            REPO, 41, "alice", head="fix/b", body="Closes #40\n- Epic: #33\n\n## Needs attention"
        )
        out = self.refresh()
        self.assertEqual(
            self.lists(),
            [
                "## Features",
                "",
                "1. #12",
                "2. `fix/b`",
                "   - #41",
                "",
                "## Open items",
                "",
                "Nothing open.",
            ],
        )
        self.assertNotIn("closed: its features merged", out)
        self.assertEqual(self.host.answers[EPIC]["state"], "open")

    def test_an_epic_whose_features_all_merged_is_closed_as_completed(self) -> None:
        self.statused((12, "Done"), (13, "Done"))
        self.assertIn("owner/repo#33 closed: its features merged\n", self.refresh())
        self.assertIn((EPIC, {"state": "closed", "state_reason": "completed"}), self.host.writes)
        self.assertNotIn((EPIC, {"status": "Done"}), self.host.writes)
        self.assertEqual(self.host.answers[EPIC]["state"], "closed")
        self.assertEqual(self.statuses(33, 12, 13), ["Done", "Done", "Done"])

    def test_a_refused_close_of_an_epic_prints_nothing_and_retries_at_the_next_refresh(
        self,
    ) -> None:
        self.statused((12, "In review"))
        self.refresh()
        self.host.set_status(REPO, 12, "Done")
        self.host.refuse(EPIC, 422)
        run = self.epc("epic", "refresh", f"{REPO}#33")
        self.assertEqual(run.stdout, "owner/repo#33 already current\n")
        self.assertEqual(self.host.answers[EPIC]["state"], "open")
        self.host.refuse(EPIC, None)
        self.assertIn("owner/repo#33 closed: its features merged\n", self.refresh())
        self.assertEqual(self.host.answers[EPIC]["state"], "closed")

    def test_a_closed_epic_whose_features_all_merged_takes_no_write(self) -> None:
        self.statused((12, "Done"))
        self.host.edit(REPO, 33, state="closed")
        self.assertNotIn("closed: its features merged", self.refresh())
        self.assertNotIn(EPIC, [path for path, data in self.host.writes if "state" in data])

    def closed_then_added(self, *numbers_statuses: tuple[int, str]) -> None:
        self.statused((12, "Done"))
        self.refresh()
        added = [self.feature(number, f"feat/{number}") for number, _ in numbers_statuses]
        self.host.sub_issues(REPO, 33, self.feature(12, "feat/12", state="closed"), *added)
        self.host.set_status(REPO, 12, "Done")
        for number, held in numbers_statuses:
            self.host.set_status(REPO, number, held)

    def test_a_feature_added_to_a_closed_epic_reopens_it_in_progress(self) -> None:
        self.closed_then_added((14, "In progress"))
        self.assertIn("owner/repo#33 reopened: a feature of it is open\n", self.refresh())
        self.assertEqual(self.host.answers[EPIC]["state"], "open")
        self.assertEqual(self.statuses(33, 12, 14), ["In progress", "Done", "In progress"])

    def test_the_new_feature_of_a_reopened_epic_turns_todo(self) -> None:
        self.closed_then_added((14, "Backlog"))
        self.assertIn("owner/repo#33 reopened: a feature of it is open\n", self.refresh())
        self.assertEqual(self.statuses(33, 14), ["In progress", "Todo"])

    def test_a_closed_epic_holding_an_open_patch_reopens_in_progress(self) -> None:
        self.closed_then_added()
        self.host.pull(REPO, 40, "alice", head="fix/y", body="Epic: #33\n\n## Needs attention")
        self.assertIn("owner/repo#33 reopened: a feature of it is open\n", self.refresh())
        self.assertEqual(self.host.answers[EPIC]["state"], "open")
        self.assertEqual(self.statuses(33), ["In progress"])

    def test_an_epic_closed_as_not_planned_stays_closed_with_a_feature_open(self) -> None:
        self.closed_then_added((14, "In progress"))
        self.host.set_status(REPO, 33, "Not planned")
        self.assertNotIn("reopened", self.refresh())
        self.assertEqual(self.host.answers[EPIC]["state"], "closed")
        self.assertEqual(self.statuses(33), ["Not planned"])

    def test_a_refused_status_write_still_reopens_a_closed_epic_and_retries_the_status_at_the_next_refresh(
        self,
    ) -> None:
        self.closed_then_added((14, "In progress"))
        self.host.set_status(REPO, 33, "Done", refused=True)
        self.assertIn("owner/repo#33 reopened: a feature of it is open\n", self.refresh())
        self.assertEqual((self.host.answers[EPIC]["state"], self.statuses(33)), ("open", ["Done"]))
        self.host.set_status(REPO, 33, "Done")
        self.assertNotIn("reopened", self.refresh())
        self.assertEqual(
            (self.host.answers[EPIC]["state"], self.statuses(33)), ("open", ["In progress"])
        )

    def test_an_epic_stops_short_of_done_while_a_feature_is_unmerged(self) -> None:
        self.statused((12, "Done"), (13, "In review"))
        self.refresh()
        self.assertEqual(self.statuses(33, 13), ["In progress", "In review"])

    def test_an_epic_stops_short_of_done_while_a_patch_of_it_is_open(self) -> None:
        self.statused((12, "Done"))
        self.host.pull(REPO, 40, "alice", head="fix/y", body="Epic: #33\n\n## Needs attention")
        self.refresh()
        self.assertEqual(self.statuses(33), ["In progress"])

    def test_epc_epic_refresh_turns_an_epic_in_progress_once_a_feature_started_and_its_backlog_features_todo(
        self,
    ) -> None:
        self.statused((12, "In progress"), (13, "Backlog"))
        self.refresh()
        self.assertEqual(self.statuses(33, 12, 13), ["In progress", "In progress", "Todo"])

    def test_an_epic_stays_in_backlog_while_no_feature_started(self) -> None:
        self.statused((12, "Backlog"), (13, "Backlog"))
        self.refresh()
        self.assertEqual(self.statuses(33, 12, 13), ["Backlog", "Backlog", "Backlog"])

    def test_a_refused_status_write_leaves_the_output_and_result_of_epc_epic_refresh_unchanged(
        self,
    ) -> None:
        self.statused((12, "In progress"))
        before = self.epc("epic", "refresh", f"{REPO}#33")
        self.host.edit(REPO, 33, body="## Aim\n\nThe aim.")
        self.host.set_status(REPO, 33, refused=True)
        after = self.epc("epic", "refresh", f"{REPO}#33")
        self.assertEqual(
            (after.returncode, after.stdout, after.stderr),
            (before.returncode, before.stdout, before.stderr),
        )
        self.assertIn((EPIC, {"status": "In progress"}), self.host.writes)
        self.assertEqual(self.statuses(33), ["Backlog"])


if __name__ == "__main__":
    unittest.main()
