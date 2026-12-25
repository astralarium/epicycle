"""epc epic refresh, and epc sync's refresh and check of epics."""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Mapping
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from unittest import mock

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
GITCONFIG = ROOT / "tests" / "fixtures" / "gitconfig"
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / "lib"))
from hoststub import NAME  # noqa: E402
from hoststub import HostStub  # noqa: E402
from hoststub import orchestrator  # noqa: E402
from test_tracking import ENV  # noqa: E402
from test_tracking import HostCase  # noqa: E402
from test_tracking import epc_env  # noqa: E402
from test_tracking import overtaken  # noqa: E402

from epicycle import agent  # noqa: E402
from epicycle import cli  # noqa: E402
from epicycle import config  # noqa: E402
from epicycle import epic  # noqa: E402
from epicycle import items  # noqa: E402
from epicycle import layout  # noqa: E402
from epicycle import plan  # noqa: E402
from epicycle import provider  # noqa: E402
from epicycle import tracking  # noqa: E402

REPO, LIB = "owner/repo", "owner/lib"
MARK = "<!-- epc-lists -->"
EPIC = f"/repos/{REPO}/issues/33"


def finished(*lines: str) -> list[str]:
    """The collapsed block of the finished entries."""
    count = sum(line[:1].isdigit() for line in lines)
    return [f"<details><summary>Finished: {count}</summary>", "", *lines, "", "</details>"]


def git(*args: str, cwd: str | Path) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, env=ENV)


def in_process(
    args: Sequence[str], env: Mapping[str, str], cwd: str | Path
) -> subprocess.CompletedProcess[str]:
    """`epc <args>` of an epic or plan command, run in this process
    with env and cwd, its output and refusal as bin/epc prints them."""
    given = cli.parser().parse_args(list(args))
    out, err = io.StringIO(), io.StringIO()
    status, held = 0, os.getcwd()
    os.chdir(cwd)
    try:
        with (
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch.object(agent, "REFUSED", []),
            mock.patch.object(provider, "OVERWRITTEN", []),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            try:
                if given.command == "epic":
                    status = epic.main(given.item, given.repo, given.take, out=out)
                elif given.action == "move":
                    status = plan.move(given.item, given.epic, given.before, given.backlog, out=out)
                elif given.action == "cancel":
                    status = plan.cancel(given.item, given.reason, out=out)
                else:
                    status = plan.main(
                        given.epic, given.before, given.files, given.backlog, given.pr, out=out
                    )
            except (items.Failure, config.ConfigError, layout.LayoutError) as error:
                for line in filter(None, str(error).splitlines()):
                    print(f"epc {given.command} {given.action}: {line}", file=err)
                status = 1
            # bin/epc exits 1 after a refused write or an overwritten one.
            assert status or not agent.REFUSED, agent.REFUSED
            assert status or not provider.OVERWRITTEN, provider.OVERWRITTEN
    finally:
        os.chdir(held)
    return subprocess.CompletedProcess(args, status, out.getvalue(), err.getvalue())


class EpicTest(unittest.TestCase):
    # True in the test of bin/epc's exit status and error line.
    spawned = False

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
        if args[:1] == ("epic",) and not self.spawned:
            run = in_process(args, epc_env(env), cwd or self.scratch)
        else:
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
            origin = self.scratch / "lib.git"
            git("init", "-q", "--bare", str(origin), cwd=self.scratch)
            git("remote", "add", "origin", str(origin), cwd=primary)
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

    def open_prs(self) -> list[str]:
        found = self.all_lists()
        return found[found.index("## Open PRs") + 2 : found.index("## Features") - 1]

    def test_epc_epic_refresh_lists_the_sub_issues_in_order_each_with_the_prs_whose_closes_line_names_it(
        self,
    ) -> None:
        subs = self.feature(13, "feat/b"), self.feature(12, "feat/a", state="closed")
        self.epic(subs=subs)
        self.host.pull(REPO, 40, "alice", head="feat/a", body="- Closes #12", merged=True)
        self.host.pull(REPO, 41, "alice", head="feat/a", state="closed", body="- Closes #99")
        self.host.pull(REPO, 42, "alice", head="feat/b", body="- Closes #13")
        self.host.pull(REPO, 43, "alice", head="feat/b", head_repo="alice/repo")
        self.refresh()
        self.assertEqual(
            self.lists(),
            [
                "## Features",
                "",
                "1. #13",
                "   - #42",
                "",
                *finished("1. #12", "   - #40"),
                "",
                "## Open items",
                "",
                "Nothing open.",
            ],
        )

    def test_epc_epic_refresh_writes_the_open_prs_list_first_between_the_markers_a_line_for_each_open_pr_of_its_features_in_sub_issue_order(
        self,
    ) -> None:
        self.epic(subs=[self.feature(13, "feat/b"), self.feature(12, "feat/a")])
        self.host.pull(REPO, 40, "alice", head="feat/a", body="- Closes #12")
        self.host.pull(REPO, 41, "alice", head="feat/b", draft=True, body="- Closes #13")
        self.refresh()
        self.assertEqual(self.all_lists()[:2], ["## Open PRs", ""])
        self.assertEqual(self.open_prs(), ["- #41", "- #40"])

    def test_the_open_prs_list_holds_a_patch_after_the_patch_and_the_feature_it_is_based_on(
        self,
    ) -> None:
        closed = self.feature(14, "feat/c", state="closed")
        self.epic(subs=[self.feature(12, "feat/a"), self.feature(13, "feat/b"), closed])
        for number, head, base in (
            (54, "fix/c", "feat/c"),
            (52, "fix/b", "feat/b"),
            (51, "fix/a", "feat/a"),
            (47, "fix/l1", "fix/l2"),
            (48, "fix/l2", "fix/l1"),
            (46, "fix/z", "fix/y"),
            (44, "fix/w", "fix/a"),
            (43, "fix/v", "fix/w"),
        ):
            self.host.pull(REPO, number, "alice", head=head, base=base, body=f"- Epic: {REPO}#33")
        self.host.pull(REPO, 50, "alice", head="fix/y", body=f"- Epic: {REPO}#33")
        self.host.pull(REPO, 45, "alice", head="fix/x", body=f"- Epic: {REPO}#33")
        self.host.pull(REPO, 40, "alice", head="feat/a", body="- Closes #12")
        self.refresh()
        self.assertEqual(
            self.open_prs(),
            [f"- #{n}" for n in (45, 48, 47, 50, 46, 54, 40, 51, 44, 43, 52)],
        )

    def test_the_open_prs_list_leaves_out_a_merged_and_a_closed_pr(self) -> None:
        self.epic(subs=[self.feature(12, "feat/a")])
        self.host.pull(REPO, 40, "alice", head="feat/a", body="- Closes #12", merged=True)
        self.host.pull(REPO, 41, "alice", head="feat/a", body="- Closes #12", state="closed")
        self.host.pull(REPO, 42, "alice", head="feat/a", body="- Closes #12")
        self.host.pull(REPO, 43, "alice", head="fix/x", body=f"- Epic: {REPO}#33", merged=True)
        self.refresh()
        self.assertEqual(self.open_prs(), ["- #42"])

    def test_the_open_prs_list_of_an_epic_without_an_open_pr_reads_none_open(self) -> None:
        self.epic(subs=[self.feature(12, "feat/a")])
        self.host.pull(REPO, 40, "alice", head="feat/a", body="- Closes #12", merged=True)
        self.refresh()
        self.assertEqual(self.open_prs(), ["None open."])

    def test_epc_epic_refresh_leaves_the_epics_sub_issue_order_as_it_is(self) -> None:
        self.epic(subs=[self.feature(13, "feat/b"), self.feature(12, "feat/a")])
        self.host.pull(REPO, 40, "alice", head="feat/a", body="- Closes #12")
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

    def test_a_closed_pr_whose_body_holds_closes_12_belongs_to_issue_12(self) -> None:
        self.epic(subs=[self.feature(12, "feat/a", state="closed")])
        self.host.pull(
            REPO, 40, "alice", head="feat/a", state="closed", body="- Closes #12\n- Epic: #33"
        )
        self.host.pull(REPO, 41, "alice", head="feat/a", state="closed", body="- Closes #99")
        self.refresh()
        self.assertEqual(
            self.lists()[:10],
            ["## Features", "", "Nothing open.", "", *finished("1. #12", "   - #40")],
        )
        self.assertNotIn("   - #41", self.lists())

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
                body=f"- Closes #{issue}\n- Epic: #33\n\n## Needs attention\n\n- Nothing: agents are working",
            )
        out = self.refresh()
        self.assertEqual(
            self.lists(),
            [
                "## Features",
                "",
                "1. #12",
                "   - #40",
                "",
                *finished("1. #13"),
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

    def test_an_entry_naming_a_branch_in_place_of_an_issue_keeps_its_place_and_its_prs(
        self,
    ) -> None:
        listed = f"{MARK}\n## Features\n\n1. #12\n2. `refactor/config`\n   - #9\n{MARK}"
        self.epic(body=listed, subs=[self.feature(12, "feat/a"), self.feature(13, "feat/b")])
        self.host.pull(REPO, 9, "alice", head="refactor/config")
        self.refresh()
        self.assertEqual(
            self.lists()[:6],
            ["## Features", "", "1. #12", "2. `refactor/config`", "   - #9", "3. #13"],
        )

    def test_epc_epic_refresh_splits_a_one_list_body_into_open_and_finished_entries_and_a_rerun_changes_nothing(
        self,
    ) -> None:
        listed = (
            f"{MARK}\n## Features\n\n1. #12\n2. #40\n3. #13\n4. `fix/c`\n   - #41\n"
            f"5. `fix/d`\n   - #42\n6. #14\n{MARK}"
        )
        subs = [
            self.feature(12, "feat/a", state="closed"),
            self.feature(13, "feat/b"),
            self.feature(14, "feat/c", state="closed"),
        ]
        self.epic(body=listed, subs=subs)
        self.host.pull(REPO, 7, "alice", head="feat/a", body="- Closes #12", merged=True)
        self.host.pull(REPO, 40, "alice", head="fix/b", body="- Epic: #33", merged=True)
        self.host.pull(REPO, 41, "alice", head="fix/c", body="- Epic: #33")
        self.host.pull(REPO, 42, "alice", head="fix/d", body="- Epic: #33", state="closed")
        self.refresh()
        self.assertEqual(
            self.lists(),
            [
                "## Features",
                "",
                "1. #13",
                "2. `fix/c`",
                "   - #41",
                "",
                *finished(
                    "1. #12",
                    "   - #7",
                    "2. `fix/b`",
                    "   - #40",
                    "3. `fix/d`",
                    "   - #42",
                    "4. #14",
                ),
                "",
                "## Open items",
                "",
                "Nothing open.",
            ],
        )
        self.assertIn("already current", self.refresh())

    def test_a_newly_finished_entry_goes_to_the_end_of_the_finished_ones_and_an_open_patch_keeps_its_place(
        self,
    ) -> None:
        block = "\n".join(finished("1. #14"))
        listed = f"{MARK}\n## Features\n\n1. #12\n2. `fix/b`\n   - #40\n3. #13\n\n{block}\n{MARK}"
        subs = [
            self.feature(12, "feat/a", state="closed"),
            self.feature(13, "feat/b"),
            self.feature(14, "feat/c", state="closed"),
        ]
        self.epic(body=listed, subs=subs)
        self.host.pull(REPO, 40, "alice", head="fix/b", body="- Epic: #33")
        self.refresh()
        self.assertEqual(
            self.lists()[:14],
            [
                "## Features",
                "",
                "1. `fix/b`",
                "   - #40",
                "2. #13",
                "",
                *finished("1. #14", "2. #12"),
                "",
                "## Open items",
            ],
        )

    def test_epc_epic_refresh_lists_an_open_patchs_pr_naming_the_epic(self) -> None:
        self.epic(subs=[self.feature(12, "feat/a")])
        self.host.pull(REPO, 40, "alice", head="fix/b", body="- Epic: #33\n\n## Needs attention")
        self.host.pull(LIB, 41, "alice", head="fix/c", body=f"- Epic: {REPO}#33")
        self.host.pull(REPO, 42, "alice", head="fix/d", body="- Epic: #34")
        self.host.pull(REPO, 43, "bob", head="fix/e", body="- Epic: #33")
        self.host.pull(REPO, 44, "alice", head="fix/f", head_repo="alice/repo", body="- Epic: #33")
        self.host.pull(REPO, 45, "alice", head="fix/g", body="## Delivers\n\n- Epic: #33")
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
            body="- Closes #13\n- Epic: #33\n\n## Needs attention",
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

    def test_a_patch_listed_in_the_branch_form_stays_one_entry_in_its_place(
        self,
    ) -> None:
        listed = f"{MARK}\n## Features\n\n1. #12\n5. `fix/b`\n   - #40\n{MARK}"
        self.epic(body=listed, subs=[self.feature(12, "feat/a")])
        self.host.pull(REPO, 39, "alice", head="fix/a", body="- Epic: #33")
        self.host.pull(REPO, 40, "alice", head="fix/b", body="- Epic: #33")
        self.refresh()
        self.assertEqual(
            self.lists()[:8],
            [
                "## Features",
                "",
                "1. #12",
                "2. `fix/b`",
                "   - #40",
                "3. `fix/a`",
                "   - #39",
                "",
            ],
        )

    def test_a_patch_in_the_bare_form_converts_to_the_branch_form_keeping_its_place(self) -> None:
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
            body="- Closes #13\n- Epic: #33\n\n## Needs attention",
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
                f"owner/lib#{number} left out of owner/repo#33: an issue or PR of a private repo in a public issue",
                out,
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
            "owner/lib#7 left out of owner/repo#33: an issue or PR of a private repo in a public issue",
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
            f"Intro.\r\n\r\n{MARK}\r\n## Open PRs\r\n\r\nNone open.\r\n\r\n## Features\r\n\r\n1. #12\r\n\r\n## Open items\r\n\r\nNothing open.\r\n"
            f"{MARK}\r\n\r\n## Aim\r\n\r\nThe aim.",
        )

    def test_a_body_without_markers_gains_the_marked_lists_after_its_first_section(self) -> None:
        self.epic(
            body="## Aim\n\nThe aim.\n\n## Delivers\n\nThe kit.", subs=[self.feature(12, "feat/a")]
        )
        self.refresh()
        self.assertEqual(
            self.body(),
            f"## Aim\n\nThe aim.\n\n{MARK}\n## Open PRs\n\nNone open.\n\n## Features\n\n1. #12\n\n## Open items\n\nNothing open.\n"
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
            f"## Aim\n\nA new aim.\n\n{MARK}\n## Open PRs\n\nNone open.\n\n## Features\n\n1. #12\n\n## Open items\n\nNothing open.\n{MARK}",
        )

    def test_two_entries_naming_branches_at_one_ordinal_both_stay(self) -> None:
        listed = f"{MARK}\n## Features\n\n1. `a`\n   - #9\n1. `b`\n   - #10\n{MARK}"
        self.epic(body=listed, subs=[self.feature(12, "feat/a")])
        for number in (9, 10):
            self.host.pull(REPO, number, "alice", head=f"x{number}")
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

    def test_a_finished_entry_whose_pr_the_host_has_gone_stays_finished(self) -> None:
        block = "\n".join(finished("1. `fix/z`", "   - gone/repo#4"))
        self.epic(
            body=f"{MARK}\n## Features\n\n1. #12\n\n{block}\n{MARK}",
            subs=[self.feature(12, "feat/a")],
        )
        self.refresh()
        self.assertEqual(
            self.lists()[2:10], ["1. #12", "", *finished("1. `fix/z`", "   - gone/repo#4")]
        )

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
        self.spawned = True
        self.host.pull(REPO, 40, "alice")
        run = self.epc("epic", "refresh", f"{REPO}#40", ok=False)
        self.assertEqual(run.returncode, 1)
        self.assertEqual(
            run.stderr,
            "epc epic refresh: owner/repo#40 is a PR; an epic is an issue; "
            "name an issue as the epic\n",
        )

    def test_epc_epic_refresh_refuses_an_issue_no_milestone_names_as_its_epic(self) -> None:
        self.host.issue(REPO, 20, "alice", title="A question", body="Why?", milestone="01 Kit")
        self.host.sub_issues(REPO, 20)
        run = self.epc("epic", "refresh", f"{REPO}#20", ok=False)
        self.assertEqual(run.returncode, 1)
        self.assertIn(f"{REPO}#20", run.stderr)
        self.assertIn(f"{REPO}, {LIB}", run.stderr)
        self.assertIn("`epc repo add <url>`", run.stderr)
        self.assertEqual(self.host.writes, [])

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

    def test_epc_sync_names_an_epic_whose_open_prs_list_alone_differs(self) -> None:
        listed = f"{MARK}\n## Open PRs\n\nNone open.\n\n## Features\n\n1. #12\n   - #40\n\n## Open items\n\nNothing open.\n{MARK}"
        self.epic(body=listed, subs=[self.feature(12, "feat/a")])
        self.host.pull(REPO, 40, "alice", head="feat/a", body="- Closes #12")
        self.primaries()
        run = self.epc("sync")
        self.assertIn(
            "owner/repo#33: its lists differ from the host's issues and PRs; run "
            "`epc epic refresh owner/repo#33`\n",
            run.stdout,
        )
        self.assertEqual([path for path, _ in self.host.writes], [])
        self.refresh()
        self.assertEqual(self.open_prs(), ["- #40"])
        self.assertNotIn("its lists differ", self.epc("sync").stdout)

    def test_epc_sync_reports_an_epic_current_whose_lists_differ_from_its_body_in_trailing_whitespace_alone(
        self,
    ) -> None:
        self.epic(
            body=f"## Aim\n\nThe aim.\n\n{MARK}\n## Open PRs\n\nNone open.\n\n## Features\n\n1. #12  \n\n## Open items\n\nNothing open.\n"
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
            self.lists()[:9], ["## Features", "", "Nothing open.", "", *finished("1. #12")]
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
                "1. `fix/b`",
                "   - #41",
                "",
                *finished("1. #12"),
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

    def test_a_refresh_that_waited_lists_a_feature_added_meanwhile_and_leaves_its_epic_open(
        self,
    ) -> None:
        self.statused((12, "Done"))

        def added() -> None:
            self.host.sub_issues(REPO, 33, (REPO, 12), self.feature(14, "feat/14"))
            self.host.set_status(REPO, 14, "Todo")

        env = {**ENV, **self.host.env()}
        run = overtaken(
            ("epic", "refresh", f"{REPO}#33"), env, self.scratch, "item", f"{REPO}#33", added
        )
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn("#14", self.body())
        self.assertEqual(self.host.answers[EPIC]["state"], "open")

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
        self.host.pull(REPO, 40, "alice", head="fix/y", body="- Epic: #33\n\n## Needs attention")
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
        self.host.pull(REPO, 40, "alice", head="fix/y", body="- Epic: #33\n\n## Needs attention")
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


class LeadTest(HostCase):
    """Two workspaces of one agents' app: the first lists owner/repo, the second owner/lib,
    whose milestone names the epic too."""

    TAKE = ("epic", "refresh", f"{REPO}#33", "--take")

    def setUp(self) -> None:
        super().setUp()
        self.second = self.ws / "second"
        self.second.mkdir()
        self.first, self.ws = self.ws, self.second
        self.workspace("lib")
        self.ws = self.first
        self.workspace("repo")
        orchestrator(self.second, "22222222")
        self.host.app(installed=True)
        self.host.milestone(REPO, 1, "01 Kit", f"Epic: {REPO}#33")
        self.host.milestone(LIB, 1, "01 Kit", f"Epic: {REPO}#33")
        self.host.issue(REPO, 33, "alice", title="The epic", body="## Aim\n\nThe aim.")
        self.host.issue(REPO, 12, "alice", title="`feat/a`: a feature")
        self.host.issue(REPO, 20, "alice", title="A question", milestone="01 Kit")
        self.host.issue(LIB, 21, "alice", title="Another", milestone="01 Kit")
        self.host.sub_issues(REPO, 33, (REPO, 12))
        self.host.set_status(REPO, 33, "Backlog")
        self.host.set_status(REPO, 12, "Todo")

    def run_in(self, ws: Path, *args: str, ok: bool = True) -> subprocess.CompletedProcess[str]:
        env = {**ENV, **self.host.env(), **self.host.app_env()}
        if args[0] == "epic":
            run = in_process(args, epc_env(env), ws)
        else:
            self.ws = ws
            run = self.epc(*args, ok=None, env=self.host.app_env())
        self.assertEqual(run.returncode, 0 if ok else 1, run.stdout + run.stderr)
        return run

    def written(self) -> list[str]:
        """The path of each write but those that mint the app's tokens."""
        return [path for path, _ in self.host.writes if not path.startswith("/app/")]

    def lead(self) -> str:
        return f"agents[bot]/{(self.first / '.epicycle/orchestrator').read_text().strip()}"

    def test_a_take_writes_the_leads_line_above_the_lists_and_another_workspaces_refresh_writes_nothing(
        self,
    ) -> None:
        self.run_in(self.first, *self.TAKE)
        text = self.body(EPIC)
        owner = f"- Owner: `{self.lead()}`\n"
        self.assertEqual(text.count(owner), 1)
        self.assertLess(text.index(owner), text.index(MARK))
        self.assertIn("## Features\n\n1. #12\n\n## Open items\n\n- #20\n", text)
        # The feature merged: the lead's refresh closes the epic.
        self.host.edit(REPO, 12, state="closed")
        self.host.set_status(REPO, 12, "Done")
        del self.host.writes[:]
        run = self.run_in(self.second, "epic", "refresh", f"{REPO}#33", ok=False)
        self.assertIn(self.lead(), run.stderr)
        self.assertIn(f"`epc epic refresh '{REPO}#33' --take`", run.stderr)
        self.assertEqual((self.body(EPIC), self.written()), (text, []))
        self.assertEqual(self.host.answers[EPIC]["state"], "open")
        self.run_in(self.first, "epic", "refresh", "33")
        self.assertEqual(self.host.answers[EPIC]["state"], "closed")
        self.assertEqual(self.body(EPIC).count(owner), 1)

    def test_an_epic_without_a_lead_is_refreshed_by_nobody_and_epc_sync_names_the_take(
        self,
    ) -> None:
        for held in ("", "- Owner: `agents[bot]`\n\n"):
            with self.subTest(held=held):
                self.host.edit(REPO, 33, body=f"{held}## Aim\n\nThe aim.")
                del self.host.writes[:]
                run = self.run_in(self.first, "epic", "refresh", "33", ok=False)
                self.assertIn("`epc epic refresh 33 --take`", run.stderr)
                lines = self.run_in(self.first, "sync").stdout.splitlines()
                named = [line for line in lines if line.startswith(f"{REPO}#33: ")]
                self.assertEqual(len(named), 1, lines)
                self.assertIn("`epc epic refresh 33 --take`", named[0])
                self.assertEqual(self.written(), [])
        self.assertFalse((self.first / ".epicycle/orchestrator").exists())

    def test_a_take_whose_line_reads_back_with_another_name_fails_naming_it(self) -> None:
        self.run_in(self.first, *self.TAKE)
        # The lists are current, so only the line's read can refuse.
        text = self.body(EPIC)
        taken = text.replace(self.lead(), NAME)
        self.host.edit(REPO, 33, body=text.replace(self.lead(), "agents[bot]/33333333"))

        def followed(data: dict[str, Any]) -> tuple[int, object]:
            self.host.patch(EPIC, data)
            del self.host.server.patches[EPIC]
            self.host.edit(REPO, 33, body=taken)
            return 200, self.host.answers[EPIC]

        self.host.server.patches[EPIC] = followed
        run = self.run_in(self.first, *self.TAKE, ok=False)
        self.assertIn(NAME, run.stderr)
        self.assertEqual(self.body(EPIC), taken)

    def test_a_refresh_under_way_while_another_orchestrator_takes_the_epic_refuses_at_its_write(
        self,
    ) -> None:
        self.run_in(self.first, *self.TAKE)
        led = self.body(EPIC)
        taken = led.replace(self.lead(), NAME)

        def refused() -> None:
            self.host.edit(REPO, 33, body=led)
            self.host.after_read(EPIC, lambda: self.host.edit(REPO, 33, body=taken))
            del self.host.writes[:]
            run = self.run_in(self.first, "epic", "refresh", "33", ok=False)
            self.assertIn(f"led by {NAME},", run.stderr)
            self.assertEqual((self.body(EPIC), self.written()), (taken, []))

        with self.subTest("the lists are current and the epic's features merged"):
            self.host.edit(REPO, 12, state="closed")
            self.host.set_status(REPO, 12, "Done")
            self.run_in(self.first, "epic", "refresh", "33")
            led = self.body(EPIC)
            taken = led.replace(self.lead(), NAME)
            self.host.edit(REPO, 33, state="open")
            self.host.set_status(REPO, 33, "In progress")
            refused()
            self.assertEqual(self.host.answers[EPIC]["state"], "open")
        with self.subTest("the lists differ"):
            self.host.issue(REPO, 22, "alice", title="A later question", milestone="01 Kit")
            refused()

    def test_a_take_outside_a_workspace_refuses_writing_nothing(self) -> None:
        with tempfile.TemporaryDirectory(prefix="epicycle-") as outside:
            run = self.run_in(Path(outside), *self.TAKE, ok=False)
        self.assertIn("workspace", run.stderr)
        self.assertEqual(self.written(), [])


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
