"""epc plan add against a stub GitHub API on 127.0.0.1."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
GITCONFIG = ROOT / "tests" / "fixtures" / "gitconfig"
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / "lib"))
from hoststub import NAME  # noqa: E402
from hoststub import HostStub  # noqa: E402
from hoststub import orchestrator  # noqa: E402
from test_epic import main_here  # noqa: E402
from test_tracking import ENV  # noqa: E402
from test_tracking import HostCase  # noqa: E402
from test_tracking import epc_env  # noqa: E402
from test_tracking import git  # noqa: E402
from test_tracking import overtaken  # noqa: E402
from test_tracking import overwritten  # noqa: E402

from epicycle import body  # noqa: E402
from epicycle import fields  # noqa: E402
from epicycle import privacy  # noqa: E402
from epicycle import tracking  # noqa: E402

REPO = "owner/repo"
OTHER = "owner/other"
EPIC = f"{REPO}#33"
MARK = "<!-- epc-lists -->"
BASE = "- Base: `main`"


def section(task: str = "#N.1", title: str = "The first") -> str:
    return f"## {task} {title}\n"


def written(*lines: str) -> str:
    """The sections epc writes into a body, given its task lines."""
    held = "".join(f"{line}\n" for line in lines)
    return f"## Needs attention\n\n- Nothing: agents are working\n\n## Tasks\n\n{held}\n"


def block(name: str, *text: str) -> str:
    """The collapsed section name holding the lines text, as epc writes it."""
    return "\n".join(fields.collapsed(name, list(text))) + "\n"


def one_task(number: int = 34, head: str = f"- Epic: #33\n{BASE}", *text: str) -> str:
    """The body posted for a file holding section()."""
    line = f"- [ ] `#{number}.1` The first: Planned"
    return f"{head}\n\n{written(line)}{block(f'`#{number}.1` The first', *text)}"


class PlanAddTest(unittest.TestCase):
    # True in the test of bin/epc's exit status and error line.
    spawned = False

    def setUp(self) -> None:
        self.host = HostStub().__enter__()
        self.addCleanup(self.host.__exit__)
        self.scratch = Path(tempfile.mkdtemp(prefix="epicycle-"))
        self.addCleanup(subprocess.run, ["rm", "-rf", str(self.scratch)])
        self.host.repo(REPO)
        self.host.permission(REPO, "alice", "write")
        (self.scratch / "epicycle.json").write_text(
            json.dumps(
                {"repos": {"repo": {"remotes": {"origin": f"https://github.com/{REPO}.git"}}}}
            )
        )
        self.host.milestone(REPO, 1, "01 Kit", f"The kit.\r\nEpic: {EPIC}")
        self.host.milestone(REPO, 2, "02 Other", f"Epic: {REPO}#40")
        self.host.issue(
            REPO, 33, "alice", title="The epic", body="## Aim\n\nThe aim.", milestone="01 Kit"
        )
        self.host.issue(REPO, 12, "alice", title="`feat/old`: an old feature", milestone="01 Kit")
        self.host.issue(REPO, 13, "alice", title="`feat/next`: a later feature", milestone="01 Kit")
        self.host.sub_issues(REPO, 33, (REPO, 12), (REPO, 13))

    def epc(
        self, *args: str, ok: bool = True, env: dict[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        given = env or {}
        env = {
            k: v
            for k, v in os.environ.items()
            if k == "EPICYCLE_INDEX" or not k.startswith(("GIT_", "EPICYCLE_", "GH_"))
        }
        env.update(
            GIT_CONFIG_GLOBAL=str(GITCONFIG), GIT_CONFIG_NOSYSTEM="1", **self.host.env(), **given
        )
        if args and not self.spawned:
            run = main_here(args, epc_env(env), self.scratch)
        else:
            run = subprocess.run(
                [sys.executable, "-B", str(ROOT / "bin" / "epc"), *args],
                cwd=self.scratch,
                env=epc_env(env),
                capture_output=True,
                text=True,
                timeout=60,
            )
        if ok:
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        return run

    def file(
        self,
        name: str,
        title: str,
        base: str | None = BASE,
        rest: str = section(),
    ) -> str:
        text = f"{title}\n\n" + (f"{base}\n\n" if base else "") + rest
        (self.scratch / name).write_text(text)
        return name

    def post(self, *args: str, ok: bool = True) -> subprocess.CompletedProcess[str]:
        return self.epc("plan", "add", EPIC, *args, ok=ok)

    def entry(self, number: int) -> dict[str, Any]:
        return self.host.issues[REPO][number]

    def subs(self) -> list[int]:
        return [number for _, number in self.host.subs[(REPO, 33)]]

    def issue_posts(self) -> list[dict[str, Any]]:
        return [data for path, data in self.host.writes if path == f"/repos/{REPO}/issues"]

    def test_epc_plan_add_posts_each_file_as_an_issue_titled_by_its_first_line_in_the_order_given(
        self,
    ) -> None:
        files = self.file("b.md", "`feat/b`: the second"), self.file("a.md", "`feat/a`: the first")
        out = self.post(*files).stdout
        self.assertEqual(self.entry(34)["title"], "`feat/b`: the second")
        self.assertEqual(self.entry(35)["title"], "`feat/a`: the first")
        self.assertEqual(self.entry(34)["body"], one_task())
        self.assertIn(f"{REPO}#34 posted: `feat/b`: the second", out)

    def test_a_second_epc_plan_add_of_one_file_waits_finds_the_first_ones_issue_and_opens_none(
        self,
    ) -> None:
        def first() -> None:
            self.host.issue(
                REPO, 34, "alice", title="`feat/a`: one", body=one_task(), milestone="01 Kit"
            )
            self.host.sub_issues(REPO, 33, (REPO, 12), (REPO, 13), (REPO, 34))

        run = overtaken(
            ("plan", "add", EPIC, self.file("a.md", "`feat/a`: one")),
            {**ENV, **self.host.env()},
            self.scratch,
            "repo",
            REPO,
            first,
        )
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn(f"{REPO}#34", run.stdout)
        self.assertEqual(self.issue_posts(), [])
        self.assertEqual(self.subs(), [12, 13, 34])

    def test_epc_plan_add_whose_first_issues_edit_overwrote_a_change_posts_and_places_each_file_and_fails(
        self,
    ) -> None:
        self.spawned = True
        overwritten(self.host, REPO, 34)
        files = self.file("a.md", "`feat/a`: one"), self.file("b.md", "`feat/b`: two")
        run = self.post(*files, ok=False)
        self.assertEqual(run.returncode, 1, run.stdout)
        self.assertIn(f"{REPO}#34", run.stderr)
        self.assertEqual(self.subs(), [12, 13, 34, 35])
        epic = self.entry(33)["body"]
        self.assertIn(MARK, epic)

    def test_epc_plan_add_posts_a_feature_whose_decisions_hold_reason_evidence_and_alternatives_sub_lines_whole(
        self,
    ) -> None:
        decisions = (
            "## Decisions\n\n- **one.** An outcome.\n  - Reason: why.\n  - Evidence: [a source](https://example.com/a)\n"
            "  - Alternatives: other, since it costs more.\n"
            "- **Depends on.** `feat/later` task 1 builds on this one.\n"
        )
        later = "## Later\n\nA note.\n"
        rest = f"{decisions}\n{section()}\nThe first.\n\n{later}"
        self.post(self.file("a.md", "`feat/a`: one", rest=rest))
        held = decisions.removeprefix("## Decisions\n\n").rstrip("\n").split("\n")
        self.assertEqual(
            self.entry(34)["body"],
            f"- Epic: #33\n{BASE}\n\n{written('- [ ] `#34.1` The first: Planned')}"
            f"{block('Decisions', *held)}\n{block('`#34.1` The first', 'The first.')}\n{later}",
        )

    def test_epc_plan_add_puts_each_issue_in_the_milestone_naming_the_epic_as_the_epics_last_sub_issue(
        self,
    ) -> None:
        self.post(self.file("a.md", "`feat/a`: one"), self.file("b.md", "`feat/b`: two"))
        self.assertEqual(
            [self.entry(n)["milestone"]["title"] for n in (34, 35)], ["01 Kit", "01 Kit"]
        )
        self.assertEqual(self.subs(), [12, 13, 34, 35])

    def test_epc_plan_add_places_the_issues_ahead_of_the_sub_issue_before_names(self) -> None:
        self.post(
            "--before", "13", self.file("a.md", "`feat/a`: one"), self.file("b.md", "`feat/b`: two")
        )
        self.assertEqual(self.subs(), [12, 34, 35, 13])

    def test_a_rerun_after_a_failed_priority_write_places_the_issue_before_the_named_one(
        self,
    ) -> None:
        path = f"/repos/{REPO}/issues/33/sub_issues/priority"
        args = ("--before", "13", self.file("a.md", "`feat/a`: one"))
        self.host.refuse(path)
        self.post(*args, ok=False)
        self.host.refuse(path, None)
        self.post(*args)
        self.assertEqual(self.subs(), [12, 34, 13])

    def test_epc_plan_add_sets_the_feature_issue_type_where_the_host_offers_it_and_posts_without_one_where_it_offers_none(
        self,
    ) -> None:
        self.post(self.file("a.md", "`feat/a`: one"))
        self.assertNotIn("type", self.issue_posts()[-1])
        self.host.issue_types(REPO, "Bug", "Feature")
        self.post(self.file("b.md", "`feat/b`: two"))
        self.assertEqual(self.issue_posts()[-1]["type"], "Feature")
        self.assertEqual(self.entry(35)["type"], {"name": "Feature"})

    def test_epc_plan_add_reads_the_issue_types_from_the_repos_own_list(self) -> None:
        self.host.issue_types(REPO, "Feature")
        self.post(self.file("a.md", "`feat/a`: one"))
        self.assertIn(f"/repos/{REPO}/issue-types", self.host.requests)
        self.assertEqual([path for path in self.host.requests if path.startswith("/orgs/")], [])

    def assert_refused(self, run: subprocess.CompletedProcess[str], *said: str) -> None:
        self.assertEqual(run.returncode, 1)
        self.assertEqual(len(run.stderr.splitlines()), 1, run.stderr)
        for text in said:
            self.assertIn(text, run.stderr)
        self.assertEqual(self.issue_posts(), [])
        self.assertEqual(self.subs(), [12, 13])

    def test_epc_plan_add_refuses_posting_nothing_a_file_whose_body_holds_no_base_line(
        self,
    ) -> None:
        run = self.post(
            self.file("a.md", "`feat/a`: one"),
            self.file("b.md", "`feat/b`: two", base=None),
            ok=False,
        )
        self.assert_refused(run, "b.md", "Base line")

    def test_epc_plan_add_with_a_private_term_in_its_second_file_posts_none(self) -> None:
        (self.scratch / ".epicycle").mkdir()
        (self.scratch / privacy.LIST).write_text("eternal-moon\n")
        run = self.post(
            self.file("a.md", "`feat/a`: one"),
            self.file("b.md", "`feat/b`: two", rest=f"{section()}\nFor Eternal-Moon.\n"),
            ok=False,
        )
        self.assert_refused(run, "b.md", "'eternal-moon'")

    def test_epc_plan_add_keeps_a_base_line_naming_an_issue_or_a_branch_it_has_not_posted(
        self,
    ) -> None:
        self.post(
            self.file("a.md", "`feat/a`: one", base="- Base: #12"),
            self.file("b.md", "`feat/b`: two", base="- Base: `feat/elsewhere`"),
        )
        self.assertTrue(self.entry(34)["body"].startswith("- Epic: #33\n- Base: #12\n"))
        self.assertTrue(
            self.entry(35)["body"].startswith("- Epic: #33\n- Base: `feat/elsewhere`\n")
        )

    def test_epc_plan_add_refuses_a_file_whose_title_branch_is_outside_type_slug_naming_it_and_posting_none(
        self,
    ) -> None:
        for branch in ("wip/x", "feat/", "feat/a b"):
            with self.subTest(branch=branch):
                run = self.post(
                    self.file("a.md", "`feat/a`: one"),
                    self.file("b.md", f"`{branch}`: two"),
                    ok=False,
                )
                self.assert_refused(
                    run,
                    f"b.md: its branch {branch} is outside <type>/<slug>; name it <type>/<slug>, "
                    "the type one of feat, fix, ",
                )

    def test_epc_plan_add_refuses_before_with_backlog_a_file_with_pr_and_neither_naming_its_usage(
        self,
    ) -> None:
        self.file("a.md", "`feat/a`: one", rest=section())
        for args, said in (
            (
                ("--backlog", "--before", "13", "a.md"),
                "--before places features among an epic's sub-issues",
            ),
            ((EPIC, "a.md", "--pr", "40"), "--pr takes no file"),
            ((EPIC,), "name the feature files, or --pr <pr>"),
            (
                ("--backlog", "33", "a.md"),
                "--backlog posts outside an epic; drop the epic 33: epc plan add ",
            ),
            (
                ("a.md",),
                "epc plan add: name the epic, or pass --backlog: epc plan add (<epic> "
                "[--before <issue>] | --backlog) (<file>... | --pr <pr>)\n",
            ),
        ):
            with self.subTest(args=args):
                run = self.epc("plan", "add", *args, ok=False)
                self.assertEqual(run.returncode, 1)
                self.assertEqual(len(run.stderr.splitlines()), 1, run.stderr)
                self.assertIn(said, run.stderr)
        self.assertEqual(self.issue_posts(), [])

    def backlog(self, *args: str, ok: bool = True) -> subprocess.CompletedProcess[str]:
        return self.epc("plan", "add", "--backlog", *args, ok=ok)

    def test_epc_plan_add_refuses_an_empty_before_in_one_line_posting_nothing(self) -> None:
        self.spawned = True
        self.file("a.md", "`feat/a`: one", rest=section())
        run = self.epc("plan", "add", EPIC, "--before", "", "a.md", ok=False)
        self.assertEqual((run.returncode, len(run.stderr.splitlines())), (1, 1), run.stderr)
        self.assertIn("--before is empty", run.stderr)
        self.assertEqual(self.host.writes, [])

    def test_epc_plan_add_backlog_posts_with_no_epic_line_milestone_or_sub_issue_status_backlog(
        self,
    ) -> None:
        out = self.backlog(
            self.file("a.md", "`feat/a`: one", base="- Epic: #<n>\n- Base: `main`")
        ).stdout
        self.assertEqual(self.entry(34)["body"], one_task(head=BASE))
        self.assertIsNone(self.entry(34)["milestone"])
        self.assertEqual(self.host.status_name(REPO, 34), "Backlog")
        self.assertEqual(self.subs(), [12, 13])
        self.assertNotIn(MARK, self.entry(33)["body"])
        self.assertEqual(out, f"{REPO}#34 posted: `feat/a`: one\n")

    def test_epc_plan_add_backlog_names_a_status_left_unwritten_and_its_rerun_exiting_0(
        self,
    ) -> None:
        self.host.server.status_refused.add(f"/repos/{REPO}/issues/34")
        out = self.backlog(self.file("a.md", "`feat/a`: one", rest=section())).stdout
        self.assertIn(f"{REPO}#34: its status Backlog went unwritten: 422 ", out)
        self.assertIn("; run `epc plan add --backlog a.md` again\n", out)

    def test_epc_plan_add_backlog_rerun_completes_a_file_posted_before_its_open_issue_holding_no_milestone(
        self,
    ) -> None:
        self.host.refuse(f"/repos/{REPO}/issues/34")
        args = (self.file("a.md", "`feat/a`: one", rest=section()),)
        run = self.backlog(*args, ok=False)
        self.assertIn(f"{REPO}#34: its task ids failed: ", run.stderr)
        self.assertIn("; run `epc plan add --backlog a.md` again\n", run.stderr)
        self.host.refuse(f"/repos/{REPO}/issues/34", None)
        self.backlog(*args)
        self.assertEqual(len(self.issue_posts()), 1)
        self.assertEqual(self.entry(34)["body"], one_task(head=BASE))
        self.assertEqual(self.host.status_name(REPO, 34), "Backlog")

    def test_epc_plan_add_refuses_a_file_whose_title_holds_no_branch_posting_nothing(self) -> None:
        run = self.post(
            self.file("a.md", "`feat/a`: one"), self.file("b.md", "A feature"), ok=False
        )
        self.assert_refused(run, "b.md", "names no branch")

    def test_epc_plan_add_refuses_a_file_whose_branch_has_an_open_feature_issue_posting_nothing(
        self,
    ) -> None:
        run = self.post(
            self.file("a.md", "`feat/a`: one"), self.file("b.md", "`feat/old`: again"), ok=False
        )
        self.assert_refused(run, "b.md", f"{REPO}#12", "drop the file")

    def test_epc_plan_add_writes_each_issues_number_into_its_bodys_task_ids_in_place_of_n(
        self,
    ) -> None:
        rest = (
            "## #N.1 One\n\nSee #N.2; keep FN.1 and N.x.\n\n"
            "### After #N.2 lands\n\n## #N.2 Two\n\n- **Waits for**: #N.1\n"
        )
        self.post(self.file("a.md", "`feat/a`: one", rest=rest))
        self.assertEqual(
            self.entry(34)["body"],
            "- Epic: #33\n- Base: `main`\n\n"
            + written("- [ ] `#34.1` One: Planned", "- [ ] `#34.2` Two: Planned")
            + block(
                "`#34.1` One",
                "See #34.2; keep FN.1 and N.x.",
                "",
                "### After #34.2 lands",
            )
            + "\n"
            + block("`#34.2` Two", "- **Waits for**: #34.1"),
        )

    def test_epc_plan_add_leaves_an_n_k_inside_a_code_span_or_a_fenced_block_as_written(
        self,
    ) -> None:
        rest = (
            "## #N.1 One `N.1`\n\nRun `N.1` and ``a ` N.2``, then N.3 and `N.4\n\n"
            "```\nN.5\n```\n\n~~~~\nN.6\n```\nN.7\n~~~~\nN.8\n\n"
            "- [ ] `#N.9` kept\n"
            "See `` - [ ] `#N.9` `` and `<details><summary><b><code>#N.9</code>`.\n"
        )
        self.post(self.file("a.md", "`feat/a`: one", rest=rest))
        self.assertTrue(
            self.entry(34)["body"].endswith(
                "<b><code>#34.1</code> One <code>N.1</code></b></summary>\n\n"
                "Run `N.1` and ``a ` N.2``, then 34.3 and `34.4\n\n"
                "```\nN.5\n```\n\n~~~~\nN.6\n```\nN.7\n~~~~\n34.8\n\n"
                "- [ ] `#N.9` kept\n"
                "See `` - [ ] `#N.9` `` and `<details><summary><b><code>#N.9</code>`.\n\n</details>\n"
            ),
            self.entry(34)["body"],
        )

    def test_epc_plan_add_writes_each_features_epic_line(self) -> None:
        self.post(
            self.file("a.md", "`feat/a`: one", base="- Epic: #<n>\n- Base: `main`"),
            self.file("b.md", "`feat/b`: two"),
        )
        for number in (34, 35):
            with self.subTest(number=number):
                self.assertEqual(
                    self.entry(number)["body"].splitlines()[:2], ["- Epic: #33", "- Base: `main`"]
                )

    def test_epc_plan_add_turns_a_later_files_base_line_naming_a_posted_branch_into_that_issues_number(
        self,
    ) -> None:
        self.post(
            self.file("a.md", "`feat/a`: one"),
            self.file("b.md", "`feat/b`: two", base="- Base: `feat/a`"),
            self.file("c.md", "`feat/c`: three", base="- Base: feat/b"),
        )
        self.assertTrue(self.entry(35)["body"].startswith("- Epic: #33\n- Base: #34\n"))
        self.assertTrue(self.entry(36)["body"].startswith("- Epic: #33\n- Base: #35\n"))

    def test_epc_plan_add_refreshes_the_epics_lists(self) -> None:
        out = self.post(self.file("a.md", "`feat/a`: one")).stdout
        self.assertIn(MARK, self.entry(33)["body"])
        self.assertIn(f"{EPIC} refreshed", out)

    def test_epc_plan_add_leaves_the_lists_of_an_epic_it_does_not_lead_naming_the_lead_or_the_take(
        self,
    ) -> None:
        self.host.app(installed=True)
        orchestrator(self.scratch, "22222222")
        for number, line, said in (
            (34, f"- Owner: `{NAME}`\n\n", NAME),
            (35, "", "`epc epic refresh 33 --take`"),
        ):
            with self.subTest(line=line):
                held = f"{line}## Aim\n\nThe aim."
                self.host.edit(REPO, 33, body=held)
                file = self.file("a.md", f"`feat/{number}`: one")
                out = self.epc("plan", "add", EPIC, file, env=self.host.app_env()).stdout
                self.assertIn(f"{REPO}#{number} posted", out)
                self.assertIn(number, self.subs())
                self.assertEqual(self.entry(33)["body"], held)
                self.assertIn(said, out)

    def test_epc_plan_add_by_another_than_the_lead_passes_where_the_reads_of_its_lists_fail(
        self,
    ) -> None:
        self.host.app(installed=True)
        orchestrator(self.scratch, "22222222")
        self.host.edit(REPO, 33, body=f"- Owner: `{NAME}`\n\n## Aim\n\nThe aim.")
        self.host.deny(f"/repos/{REPO}/pulls?state=open&per_page=100", 502)
        self.host.deny(f"/repos/{REPO}/milestones?state=all&per_page=100", 502)
        file = self.file("a.md", "`feat/a`: one")
        run = self.epc("plan", "add", EPIC, file, env=self.host.app_env())
        self.assertIn(34, self.subs())
        self.assertIn(NAME, run.stdout)

    def test_epc_plan_add_stops_at_a_failed_host_step_naming_the_issues_posted_and_the_files_left(
        self,
    ) -> None:
        create = self.host.server.posts[f"/repos/{REPO}/issues"]
        calls = []

        def failing(data: dict[str, Any]) -> tuple[int, object]:
            calls.append(data)
            return (500, {"message": "boom"}) if len(calls) == 2 else create(data)

        self.host.server.posts[f"/repos/{REPO}/issues"] = failing
        run = self.post(
            self.file("a.md", "`feat/a`: one"),
            self.file("b.md", "`feat/b`: two"),
            self.file("c.md", "`feat/c`: three"),
            ok=False,
        )
        self.assertEqual(run.returncode, 1)
        self.assertEqual(len(run.stderr.splitlines()), 1, run.stderr)
        self.assertIn("posting b.md failed: ", run.stderr)
        self.assertIn(
            f"; posted {REPO}#34; still to do: files left b.md, c.md; "
            f"run `epc plan add 33 a.md b.md c.md` again\n",
            run.stderr,
        )
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.subs(), [12, 13, 34])
        self.assertNotIn(MARK, self.entry(33)["body"])

    def test_a_rerun_after_a_failed_post_links_the_base_of_a_feature_posted_earlier(self) -> None:
        create = self.host.server.posts[f"/repos/{REPO}/issues"]
        calls = []

        def failing(data: dict[str, Any]) -> tuple[int, object]:
            calls.append(data)
            return (500, {"message": "boom"}) if len(calls) == 2 else create(data)

        self.host.server.posts[f"/repos/{REPO}/issues"] = failing
        args = (
            self.file("a.md", "`feat/a`: one"),
            self.file("b.md", "`feat/b`: two", base="- Base: `feat/a`"),
            self.file("c.md", "`feat/c`: three", base="- Base: `feat/b`"),
        )
        self.post(*args, ok=False)
        self.host.server.posts[f"/repos/{REPO}/issues"] = create
        out = self.post(*args).stdout
        self.assertIn(f"{REPO}#34 posted: `feat/a`: one", out)
        self.assertEqual(
            [data["title"] for data in self.issue_posts()],
            ["`feat/a`: one", "`feat/b`: two", "`feat/b`: two", "`feat/c`: three"],
        )
        self.assertTrue(self.entry(35)["body"].startswith("- Epic: #33\n- Base: #34\n"))
        self.assertTrue(self.entry(36)["body"].startswith("- Epic: #33\n- Base: #35\n"))
        self.assertEqual(self.subs(), [12, 13, 34, 35, 36])

    def test_epc_plan_add_of_a_feature_another_bot_takes_mid_post_prints_the_owner_refusal_alone(
        self,
    ) -> None:
        self.host.app(installed=True)
        taken = "- Owner: `other[bot]`\n\n## Tasks\n\n- [ ] N.1 The first: Planned\n"
        self.host.between(
            f"/repos/{REPO}/issues/34",
            lambda: self.host.edit(REPO, 34, editor="other[bot]", body=taken),
        )
        run = self.epc(
            "plan",
            "add",
            EPIC,
            self.file("a.md", "`feat/a`: one"),
            ok=False,
            env=self.host.app_env(),
        )
        self.assertEqual(
            (run.returncode, run.stderr),
            (
                1,
                "epc plan add: feat/a is owned by other[bot], its feature issue's Owner line says; leave "
                "the branch, or at the user's word run `epc feature take feat/a`\n",
            ),
        )
        self.assertEqual(self.entry(34)["body"], taken)

    def test_a_rerun_after_a_failed_sub_issue_step_places_the_issue_posted_earlier(self) -> None:
        self.host.refuse(f"/repos/{REPO}/issues/33/sub_issues")
        args = (self.file("a.md", "`feat/a`: one"), self.file("b.md", "`feat/b`: two"))
        self.post(*args, ok=False)
        self.host.refuse(f"/repos/{REPO}/issues/33/sub_issues", None)
        self.post(*args)
        self.assertEqual(len(self.issue_posts()), 2)
        self.assertEqual(self.subs(), [12, 13, 34, 35])

    def test_epc_plan_add_refuses_a_file_whose_branch_has_an_open_feature_issue_of_its_title_holding_another_body(
        self,
    ) -> None:
        run = self.post(self.file("a.md", "`feat/old`: an old feature"), ok=False)
        self.assert_refused(run, "a.md", f"{REPO}#12", "drop the file")

    def test_epc_plan_add_refuses_a_file_whose_branch_has_an_open_issue_titled_as_it_outside_the_epics_milestone(
        self,
    ) -> None:
        self.host.issue(REPO, 20, "alice", title="`feat/a`: one", milestone="02 Other")
        run = self.post(self.file("a.md", "`feat/a`: one"), ok=False)
        self.assert_refused(run, "a.md", f"{REPO}#20")

    def test_a_failed_sub_issue_step_names_the_posted_issue_lacking_its_place_and_the_rerun_of_the_files_left(
        self,
    ) -> None:
        self.host.refuse(f"/repos/{REPO}/issues/33/sub_issues")
        run = self.post(
            self.file("a.md", "`feat/a`: one"), self.file("b.md", "`feat/b`: two"), ok=False
        )
        self.assertEqual(run.returncode, 1)
        self.assertEqual(len(run.stderr.splitlines()), 1, run.stderr)
        self.assertIn(f"{REPO}#34: its place among {EPIC}'s sub-issues failed: ", run.stderr)
        self.assertIn(
            f"; posted {REPO}#34; still to do: {REPO}#34 lacks its place among {EPIC}'s sub-issues; "
            f"files left b.md; run `epc plan add 33 a.md b.md` again\n",
            run.stderr,
        )
        self.assertEqual(self.entry(34)["body"], one_task())
        self.assertEqual(len(self.issue_posts()), 1)

    def test_epc_plan_add_refuses_posting_nothing_an_epic_opened_by_an_author_outside_the_core_trust_level_or_a_pr(
        self,
    ) -> None:
        self.host.issue(REPO, 33, "bob", title="The epic", milestone="01 Kit")
        self.host.permission(REPO, "bob", "read")
        run = self.post(self.file("a.md", "`feat/a`: one"), ok=False)
        self.assert_refused(run, "outside the core trust level")
        self.host.pull(REPO, 33, "alice", head="feat/epic", milestone="01 Kit")
        run = self.post(self.file("a.md", "`feat/a`: one"), ok=False)
        self.assert_refused(run, "is a PR")

    def test_epc_plan_add_refuses_two_files_naming_one_branch_posting_nothing(self) -> None:
        run = self.post(
            self.file("a.md", "`feat/a`: one"), self.file("b.md", "`feat/a`: again"), ok=False
        )
        self.assert_refused(run, "a.md and b.md each name feat/a")

    def test_epc_plan_add_refuses_an_epic_named_by_a_closed_milestone_alone_posting_nothing(
        self,
    ) -> None:
        self.host.milestones[REPO][0]["state"] = "closed"
        run = self.post(self.file("a.md", "`feat/a`: one"), ok=False)
        self.assert_refused(run, f"a.md: {REPO} has no open milestone naming {EPIC}")

    def test_epc_plan_add_counts_an_open_feature_issue_only_from_a_core_author(self) -> None:
        self.host.issue(REPO, 20, "bob", title="`feat/a`: a claim")
        self.host.permission(REPO, "bob", "read")
        self.post(self.file("a.md", "`feat/a`: one"))
        self.assertEqual(self.entry(34)["title"], "`feat/a`: one")

    def test_epc_plan_add_refuses_a_before_naming_no_sub_issue_posting_nothing(self) -> None:
        run = self.post("--before", "20", self.file("a.md", "`feat/a`: one"), ok=False)
        self.assert_refused(run, "--before owner/repo#20 names no sub-issue")

    def other_repo(self, milestone: bool = True) -> None:
        self.host.repo(OTHER)
        self.host.permission(OTHER, "alice", "write")
        (self.scratch / "epicycle.json").write_text(
            json.dumps(
                {
                    "repos": {
                        "repo": {"remotes": {"origin": f"https://github.com/{REPO}.git"}},
                        "other": {"remotes": {"origin": f"https://github.com/{OTHER}.git"}},
                    }
                }
            )
        )
        if milestone:
            self.host.milestone(OTHER, 5, "Other 01", f"Epic: {EPIC}")

    def test_epc_plan_add_posts_a_feature_file_whose_ids_name_another_repo_in_that_repos_milestone_as_a_sub_issue_of_the_epic_with_the_epics_repo_qualified_epic_line(
        self,
    ) -> None:
        self.other_repo()
        out = self.post(self.file("a.md", "`feat/a`: one", rest=section("owner/other#N.1"))).stdout
        entry = self.host.issues[OTHER][1]
        self.assertEqual(entry["body"], one_task(1, f"- Epic: {EPIC}\n{BASE}"))
        self.assertEqual(entry["milestone"], {"title": "Other 01", "number": 5})
        self.assertEqual(self.host.subs[(REPO, 33)], [(REPO, 12), (REPO, 13), (OTHER, 1)])
        self.assertEqual(self.issue_posts(), [])
        self.assertIn(f"{OTHER}#1 posted: `feat/a`: one", out)

    def test_epc_plan_add_posts_the_ids_of_a_file_naming_its_repo_as_that_repos_own(self) -> None:
        self.other_repo()
        rest = (
            section("owner/other#N.1")
            + "\nAfter owner/other#N.2.\n\n- **Waits for**: owner/other#N.2\n\n## #N.2 Two\n"
        )
        self.post(self.file("a.md", "`feat/a`: one", rest=rest))
        self.assertEqual(
            self.host.issues[OTHER][1]["body"],
            f"- Epic: {EPIC}\n{BASE}\n\n"
            + written("- [ ] `#1.1` The first: Planned", "- [ ] `#1.2` Two: Planned")
            + block("`#1.1` The first", "After #1.2.", "", "- **Waits for**: #1.2")
            + "\n"
            + block("`#1.2` Two"),
        )

    def test_epc_plan_add_refuses_a_bare_id_where_the_directory_names_no_repo_posting_nothing(
        self,
    ) -> None:
        self.other_repo()
        run = self.post(self.file("a.md", "`feat/a`: one"), ok=False)
        self.assert_refused(run, "a.md: ", "## <owner>/<repo>#N.<k>")

    def test_epc_plan_add_turns_a_base_line_naming_a_branch_it_posted_in_the_same_repo_into_n(
        self,
    ) -> None:
        self.other_repo()
        rest = section("owner/other#N.1")
        self.post(
            self.file("a.md", "`feat/a`: one", rest=rest),
            self.file("b.md", "`feat/b`: two", base="- Base: `feat/a`", rest=rest),
        )
        self.assertTrue(
            self.host.issues[OTHER][2]["body"].startswith(f"- Epic: {EPIC}\n- Base: #1\n")
        )

    def test_epc_plan_add_refuses_a_file_whose_base_names_a_feature_the_plan_places_only_in_another_repo_posting_nothing(
        self,
    ) -> None:
        self.other_repo()
        run = self.post(
            self.file("a.md", "`feat/a`: one", rest=section("owner/other#N.1")),
            self.file(
                "c.md", "`feat/c`: three", base="- Base: `feat/a`", rest=section("owner/repo#N.1")
            ),
            ok=False,
        )
        self.assert_refused(
            run,
            f"c.md: its Base feat/a is a feature of {OTHER}; name a feature of {REPO} by its "
            f"issue, #<n>, or {REPO}'s base branch",
        )
        self.assertNotIn(OTHER, self.host.issues)

    def test_epc_plan_add_outside_a_workspace_posts_a_file_in_the_repo_its_heading_names(
        self,
    ) -> None:
        (self.scratch / "epicycle.json").unlink()
        self.post(self.file("a.md", "`feat/a`: one", rest=section("owner/repo#N.1")))
        self.assertEqual(self.entry(34)["body"], one_task())

    def test_epc_plan_add_refuses_a_file_whose_repo_has_no_milestone_of_the_epic_naming_the_file(
        self,
    ) -> None:
        self.other_repo(milestone=False)
        run = self.post(
            self.file("a.md", "`feat/a`: one", rest=section("owner/repo#N.1")),
            self.file("b.md", "`feat/b`: two", rest=section("owner/other#N.1")),
            ok=False,
        )
        self.assert_refused(
            run,
            f"b.md: {OTHER} has no open milestone naming {EPIC}; open one whose description "
            f"holds Epic: {EPIC}, or move the file's tasks to a repo of the epic",
        )
        self.assertEqual(self.issue_posts(), [])
        self.assertNotIn(OTHER, self.host.issues)

    def test_epc_plan_add_refuses_a_feature_file_whose_task_ids_name_two_repos_posting_nothing(
        self,
    ) -> None:
        self.other_repo()
        run = self.post(
            self.file(
                "a.md", "`feat/a`: one", rest=section("owner/repo#N.1") + section("owner/other#N.2")
            ),
            ok=False,
        )
        self.assert_refused(run, "a.md", "owner/other, owner/repo", "a feature is one repo")
        self.assertNotIn(OTHER, self.host.issues)

    def test_a_feature_file_filled_from_the_feature_template_posts_with_needs_attention_and_a_planned_line_for_each_task_section(
        self,
    ) -> None:
        template = (ROOT / "skills" / "plan" / "templates" / "feature.md.tmpl").read_text(
            encoding="utf-8"
        )
        head, task = template.split("## #N.1 <title>")
        task = "## #N.1 <title>" + task
        filled = "".join(
            task.replace("N.1", f"N.{number}")
            .replace("<title>", title)
            .replace("#<n>.<k>, #N.<k>, `<branch>` task <k>", waits)
            for number, title, waits in ((2, "`epc` second", "#N.1"), (1, "First", "#1.1"))
        )
        text = (head + filled).replace("#<n> or <branch>", "`main`")
        (self.scratch / "a.md").write_text("`feat/a`: one\n\n" + text)
        self.post("a.md")
        posted = self.entry(34)["body"]
        self.assertTrue(
            posted.startswith(
                "- Epic: #33\n- Base: `main`\n\n"
                + head.split("\n\n")[1]
                + "\n\n"
                + written("- [ ] `#34.2` `epc` second: Planned", "- [ ] `#34.1` First: Planned")
                + "<details><summary><b>Decisions</b></summary>\n"
            ),
            posted,
        )
        self.assertIn("- **Waits for**: #34.1\n", posted)
        self.assertEqual(list(tracking.named_lines(posted.split("\n"))), ["#34.2", "#34.1"])
        self.assertFalse(body.pending(posted))

    def test_epc_plan_add_refuses_a_file_outside_the_form_naming_its_line_posting_neither_file(
        self,
    ) -> None:
        good = section()
        waits = f"{good}\n- **Waits for**: "
        # Body after the Base line, which is the file's line 3; the line refused; a value named.
        for rest, line, said in (
            ("## Decisions\n", None, "no task section"),
            (f"## Tasks\n\n{good}", 5, "Tasks section"),
            (f"## Needs attention\n\n{good}", 5, "Needs attention section"),
            (f"{good}## `#12.2` Two\n", 6, "## `#12.2` Two"),
            (f"{good}## N.2 Two\n", 6, "## N.2 Two"),
            (f"{good}### #N.2 Two\n", 6, "### #N.2 Two"),
            (f"{good}## #N.2: Two\n", 6, "## #N.2: Two"),
            (f"{good}## #N.2\n", 6, "## #N.2"),
            (f"{good}   ## #N.2 Two\n", 6, "## #N.2 Two"),
            (f"{good}## `#N.2` Two\n", 6, "## `#N.2` Two"),
            (f"{good}## repo#N.2 Two\n", 6, "## repo#N.2 Two"),
            (f"{good}{good}", 6, "#N.1"),
            (f"{good}## #N.2 Two: Blocked by x\n", 6, "'Two: Blocked by x'"),
            (f"{waits}none\n", 7, "'none'"),
            (f"{waits}N.1\n", 7, "'N.1'"),
            (f"{waits}repo#N.1 repo#N.2\n", 7, "'repo#N.1 repo#N.2'"),
            (f"{waits}#12.1,\n  lib\n", 7, "'lib'"),
            (f"{waits}repo#N.1\n", 7, "'repo#N.1'"),
            (f"{waits}lib#1.1\n", 7, "'lib#1.1'"),
            (f"{waits}owner/lib#N.1\n", 7, "'owner/lib#N.1'"),
        ):
            with self.subTest(said=said):
                run = self.post(
                    self.file("a.md", "`feat/a`: one"),
                    self.file("b.md", "`feat/b`: two", rest=rest),
                    ok=False,
                )
                self.assert_refused(run, f"b.md:{line}: " if line else "b.md: ", said)

    def test_epc_plan_add_refuses_a_section_it_cannot_close_and_a_collapsed_one_posting_neither_file(
        self,
    ) -> None:
        good = section()
        # Body after the Base line, which is the file's line 3; the line refused; a value named.
        for rest, line, said in (
            (f"{good}\ntext\n</details>\nmore\n", 5, "</details>"),
            (f"{good}\n<details>\n\n## #N.2 Two\n", 5, "</details>"),
            (f"## Later\n\n<details>\n\n{good}", 5, "</details>"),
            (f"{good}\n```\ncode\n\n## #N.2 Two\n", 5, "fence"),
            (f"{good}{block('`#N.2` Two')}", 6, "## #N.<k> <title>"),
            (f"{good}{block('`#12.2` Two')}", 6, "## #N.<k> <title>"),
            (f"{block('Decisions', '- **a.** A')}\n{good}", 5, "## Decisions"),
        ):
            with self.subTest(rest=rest):
                run = self.post(
                    self.file("a.md", "`feat/a`: one"),
                    self.file("b.md", "`feat/b`: two", rest=rest),
                    ok=False,
                )
                self.assert_refused(run, f"b.md:{line}: ", said)

    def test_epc_plan_add_fills_a_title_naming_an_earlier_files_task_in_its_line_and_block(
        self,
    ) -> None:
        rest = "## #N.1 Use what `feat/a` task 1 adds\n"
        self.post(self.file("a.md", "`feat/a`: one"), self.file("b.md", "`feat/b`: two", rest=rest))
        title = "`#35.1` Use what #34.1 adds"
        self.assertTrue(
            self.entry(35)["body"].endswith(f"- [ ] {title}: Planned\n\n{block(title)}"),
            self.entry(35)["body"],
        )

    def test_epc_plan_add_refuses_a_base_line_outside_its_form_posting_neither_file(
        self,
    ) -> None:
        for base in (
            "- Base: main, after #12",
            "- Base: #<n> or <branch>",
            "- Base:",
            "- Base: #12.",
            "- Base: **main**",
        ):
            with self.subTest(base=base):
                run = self.post(
                    self.file("a.md", "`feat/a`: one"),
                    self.file("b.md", "`feat/b`: two", base=base),
                    ok=False,
                )
                self.assert_refused(run, "b.md:3: ", repr(base), "- Base: <branch>")

    def test_epc_plan_add_writes_the_id_of_a_task_of_an_earlier_file_in_its_own_repo_else_another(
        self,
    ) -> None:
        self.other_repo()
        rest = (
            section("owner/other#N.1")
            + "\n- **Waits for**: `feat/a` task 2, `feat/b`\n  task 1\n\n"
            + "`feat/later` task 1\n\n```\n`feat/a` task 1\n```\n"
        )
        self.post(
            self.file("a.md", "`feat/a`: one", rest=section("owner/repo#N.1")),
            self.file("b.md", "`feat/b`: two", rest=section("owner/other#N.1")),
            self.file("c.md", "`feat/a`: there", rest=section("owner/other#N.1")),
            self.file("d.md", "`feat/d`: four", rest=rest),
        )
        self.assertTrue(
            self.host.issues[OTHER][3]["body"].endswith(
                "- **Waits for**: #2.2, #1.1\n\n"
                "`feat/later` task 1\n\n```\n`feat/a` task 1\n```\n\n</details>\n"
            ),
            self.host.issues[OTHER][3]["body"],
        )
        self.post(
            self.file("e.md", "`feat/e`: five", rest=section("owner/repo#N.1")),
            self.file(
                "f.md",
                "`feat/f`: six",
                rest=section("owner/other#N.1") + "\n- **Waits for**: `feat/e` task 1\n",
            ),
        )
        self.assertIn("- **Waits for**: owner/repo#35.1\n", self.host.issues[OTHER][4]["body"])

    def test_epc_plan_add_refuses_a_waits_for_naming_a_branch_no_earlier_file_is_titled_for(
        self,
    ) -> None:
        rest = section() + "\n- **Waits for**: `feat/b` task 1\n"
        run = self.post(
            self.file("a.md", "`feat/a`: one", rest=rest),
            self.file("b.md", "`feat/b`: two"),
            ok=False,
        )
        self.assert_refused(run, "a.md:7: ", "`feat/b` task 1")
        with self.subTest("two other repos hold the branch"):
            self.other_repo()
            config = self.scratch / "epicycle.json"
            data = json.loads(config.read_text())
            data["repos"]["third"] = {"remotes": {"origin": "https://github.com/owner/third.git"}}
            config.write_text(json.dumps(data))
            self.host.repo("owner/third")
            self.host.permission("owner/third", "alice", "write")
            self.host.milestone("owner/third", 6, "Third 01", f"Epic: {EPIC}")
            waits = section("owner/third#N.1") + "\n- **Waits for**: `feat/a` task 1\n"
            run = self.post(
                self.file("c.md", "`feat/a`: here", rest=section("owner/repo#N.1")),
                self.file("d.md", "`feat/a`: there", rest=section("owner/other#N.1")),
                self.file("e.md", "`feat/e`: third", rest=waits),
                ok=False,
            )
            self.assert_refused(run, "e.md:7: ", "`feat/a` task 1")

    def test_a_rerun_after_a_failed_post_posts_no_issue_twice_and_writes_the_ids_left(
        self,
    ) -> None:
        self.host.refuse(f"/repos/{REPO}/issues/35")
        rest = section() + "\n- **Waits for**: `feat/a` task 1\n"
        args = (
            self.file("a.md", "`feat/a`: one"),
            self.file("b.md", "`feat/b`: two", rest=rest),
            self.file("c.md", "`feat/c`: three", rest=rest),
        )
        self.post(*args, ok=False)
        self.host.refuse(f"/repos/{REPO}/issues/35", None)
        self.post(*args)
        self.assertEqual(len(self.issue_posts()), 3)
        for number in (35, 36):
            with self.subTest(number=number):
                self.assertEqual(
                    self.entry(number)["body"],
                    one_task(number, f"- Epic: #33\n{BASE}", "- **Waits for**: #34.1"),
                )


PULL = f"/repos/{REPO}/issues/40"
PULL_HEAD = "- Epic: #33\n\n## Needs attention\n\n- Nothing: agents are working\n\n"
PULL_TAIL = "## Notes\n\n- none\n"
PULL_BODY = PULL_HEAD + "## Decisions\n\n- **one.** A Decision.\n  Its second line.\n\n" + PULL_TAIL


class PlanAddPullTest(HostCase):
    def setUp(self) -> None:
        super().setUp()
        self.workspace("repo")
        self.host.milestone(REPO, 1, "01 Kit", f"Epic: {EPIC}")
        self.host.issue(REPO, 33, "alice", title="The epic", milestone="01 Kit")
        self.host.sub_issues(REPO, 33)
        self.epc("feature", "start", "fix/y")
        self.feature = self.ws / "fix/y" / "repo"

    def finished_patch(self, **fields: Any) -> str:
        """Returns the task commit."""
        commit = self.commit(self.feature, "fix: y\n\nTask: #0.1")
        git("push", "-q", "-u", "origin", "fix/y", cwd=self.feature)
        self.pull(commit, **fields)
        return commit[:12]

    def pull(self, sha: str, author: str = "alice", **fields: Any) -> None:
        defaults: dict[str, Any] = {"title": "fix(epicycle): y", "body": PULL_BODY, "draft": True}
        self.host.pull(REPO, 40, author, head="fix/y", sha=sha, **{**defaults, **fields})

    def add(self, *args: str, ok: bool = True) -> subprocess.CompletedProcess[str]:
        return self.epc("plan", "add", "33", "--pr", "40", *args, ok=ok)

    def issue_posts(self) -> list[dict[str, Any]]:
        return [data for path, data in self.host.writes if path == f"/repos/{REPO}/issues"]

    def refused(self, said: str) -> None:
        run = self.add(ok=False)
        self.assertEqual((run.returncode, run.stderr), (1, f"epc plan add: {said}\n"), run.stdout)
        self.assertEqual(self.issue_posts(), [])
        self.assertEqual(self.body(PULL), self.pulled)

    def test_epc_plan_add_of_a_file_whose_branch_holds_an_open_patch_task_names_epc_task_finish_then_epc_plan_add_pr(
        self,
    ) -> None:
        self.epc("task", "start", "repo#0.1", "fix/y")
        path = self.ws / "y.md"
        path.write_text(f"`fix/y`: y\n\n{BASE}\n\n{section()}")
        run = self.epc("plan", "add", "33", str(path), ok=False)
        self.assertEqual(
            (run.returncode, run.stderr),
            (
                1,
                f"epc plan add: {path}: fix/y holds the open patch task repo#0.1; run "
                "`epc task finish repo#0.1 fix/y -m <message> --file <sections>`, then "
                "`epc plan add 33 --pr <pr>`\n",
            ),
        )
        self.assertEqual(self.host.writes, [])

    def test_epc_plan_add_of_a_branch_holding_a_finished_patch_task_names_epc_plan_add_pr_and_posts_nothing(
        self,
    ) -> None:
        self.epc("task", "start", "repo#0.1", "fix/y")
        self.commit(self.ws / ".tasks" / "fix/y" / "repo-0.1" / "repo", "wip")
        sections = self.ws / "sections.md"
        sections.write_text("## Delivers\n\n- y\n")
        self.epc("task", "finish", "repo#0.1", "fix/y", "-m", "fix: y", "--file", str(sections))
        pull = max(self.host.pulls[REPO])
        path = self.ws / "y.md"
        path.write_text(f"`fix/y`: y\n\n{BASE}\n\n{section()}")
        for args in (("33",), ("--backlog",)):
            with self.subTest(args=args):
                run = self.epc("plan", "add", *args, str(path), ok=False)
                self.assertEqual(
                    (run.returncode, run.stderr),
                    (
                        1,
                        f"epc plan add: {path}: fix/y holds the patch task repo#0.1; run "
                        f"`epc plan add {args[0]} --pr {pull}`\n",
                    ),
                )
                self.assertEqual(self.issue_posts(), [])
        self.host.pulls[REPO][pull]["head"]["sha"] = git(
            "rev-parse", "fix/y", cwd=self.ws / "main" / "repo"
        )
        self.epc("plan", "add", "33", "--pr", str(pull))
        issue = max(self.host.issues[REPO])
        commit = git("rev-parse", "fix/y", cwd=self.ws / "main" / "repo")[:12]
        self.assertIn(f"- [x] `#{issue}.1` y: {commit}", self.host.issues[REPO][issue]["body"])

    def test_epc_plan_add_33_pr_40_opens_the_prs_feature_issue_its_line_checked_at_the_task_commit(
        self,
    ) -> None:
        commit = self.finished_patch()
        out = self.add().stdout
        issue = self.host.issues[REPO][41]
        self.assertEqual(issue["title"], "`fix/y`: y")
        self.assertEqual(
            issue["body"],
            f"- Epic: #33\n- Base: `main`\n\n## Tasks\n\n- [x] `#41.1` y: {commit}\n\n"
            + block("Decisions", "- **one.** A Decision.", "  Its second line."),
        )
        self.assertEqual(issue["milestone"]["title"], "01 Kit")
        self.assertEqual(self.host.subs[(REPO, 33)], [(REPO, 41)])
        self.assertEqual(self.body(PULL), "- Closes #41\n" + PULL_HEAD + PULL_TAIL)
        self.assertIn(f"{REPO}#41 posted: `fix/y`: y\n", out)
        self.assertIn(f"{REPO}#40 Closes #41\n", out)

    def test_epc_plan_add_pr_keeps_the_prs_further_closes_lines_under_its_new_first_line(
        self,
    ) -> None:
        epic = "- Epic: #33\n"
        self.finished_patch(body=PULL_BODY.replace(epic, epic + "- Closes #9\n"))
        self.add()
        self.assertTrue(
            self.body(PULL).startswith("- Closes #41\n- Closes #9\n- Epic: #33\n"),
            self.body(PULL),
        )

    def test_epc_plan_add_pr_with_an_app_writes_the_owner_line_on_the_feature_issue_it_opens(
        self,
    ) -> None:
        commit = self.finished_patch()
        self.host.app(installed=True)
        self.epc("plan", "add", "33", "--pr", "40", env=self.host.app_env())
        held = (self.ws / ".epicycle" / "orchestrator").read_text().strip()
        self.assertEqual(
            self.host.issues[REPO][41]["body"],
            f"- Epic: #33\n- Base: `main`\n- Owner: `agents[bot]/{held}`\n\n## Tasks\n\n- [x] `#41.1` y: "
            f"{commit}\n\n" + block("Decisions", "- **one.** A Decision.", "  Its second line."),
        )
        self.assertTrue(self.body(PULL).startswith("- Closes #41\n- Epic: #33\n"))
        primary = self.ws / "main" / "repo"
        self.commit(primary, "chore: move the base", name="moved.txt")
        git("push", "-q", "origin", "main", cwd=primary)
        run = self.epc("next", env=self.host.app_env())
        self.assertIn("`epc feature merge --clean-only fix/y`", run.stdout)

    def test_epc_plan_add_pr_with_an_app_writes_no_owner_line_where_the_workspace_lacks_the_prs_branch(
        self,
    ) -> None:
        self.finished_patch()
        primary = self.ws / "main" / "repo"
        git("worktree", "remove", str(self.feature), cwd=primary)
        git("branch", "-D", "fix/y", cwd=primary)
        self.host.app(installed=True)
        self.epc("plan", "add", "33", "--pr", "40", env=self.host.app_env())
        self.assertTrue(
            self.host.issues[REPO][41]["body"].startswith(
                "- Epic: #33\n- Base: `main`\n\n## Tasks\n"
            )
        )

    def test_epc_plan_add_pr_whose_agents_bot_goes_unread_warns_naming_epc_feature_start_and_opens_the_issue(
        self,
    ) -> None:
        self.finished_patch()
        self.host.app(installed=True)
        app = self.host.answers["/app"]

        def malformed_once(params: dict[str, str]) -> dict[str, object]:
            self.host.answers["/app"] = app
            return {}

        self.host.answers["/app"] = malformed_once
        out = self.epc("plan", "add", "33", "--pr", "40", env=self.host.app_env()).stdout
        self.assertIn(f"{REPO}#40: the agents' bot went unread: ", out)
        self.assertIn(
            "; its feature issue opens without an Owner line; run `epc feature start fix/y` to write the line\n",
            out,
        )
        self.assertTrue(
            self.host.issues[REPO][41]["body"].startswith(
                "- Epic: #33\n- Base: `main`\n\n## Tasks\n"
            )
        )

    def test_epc_plan_add_pr_rerun_after_a_failed_pr_edit_adds_closes_n(self) -> None:
        self.finished_patch()
        self.host.refuse(PULL)
        run = self.add(ok=False)
        self.assertEqual(run.returncode, 1)
        self.assertEqual(len(run.stderr.splitlines()), 1, run.stderr)
        self.assertIn(f"epc plan add: {REPO}#40: its Closes line failed: ", run.stderr)
        self.assertIn(f"; posted {REPO}#41; run `epc plan add 33 --pr 40` again\n", run.stderr)
        self.assertEqual(self.body(PULL), PULL_BODY)
        self.host.refuse(PULL, None)
        self.add()
        self.assertEqual(len(self.issue_posts()), 1)
        self.assertEqual(self.body(PULL), "- Closes #41\n" + PULL_HEAD + PULL_TAIL)
        self.assertIn(f"{REPO}#40 Closes #41, already\n", self.add().stdout)

    def test_epc_plan_add_pr_rerun_after_a_failed_task_id_step_finishes_the_issue_and_the_pr(
        self,
    ) -> None:
        commit = self.finished_patch()
        self.host.refuse(f"/repos/{REPO}/issues/41")
        self.add(ok=False)
        self.host.refuse(f"/repos/{REPO}/issues/41", None)
        self.add()
        self.assertEqual(len(self.issue_posts()), 1)
        self.assertIn(f"- [x] `#41.1` y: {commit}\n", self.host.issues[REPO][41]["body"])
        self.assertTrue(self.body(PULL).startswith("- Closes #41\n"))

    def test_epc_plan_add_pr_refuses_a_pr_it_cannot_open_a_feature_issue_from(self) -> None:
        commit = self.finished_patch()
        self.pulled = PULL_BODY
        self.host.issue(
            REPO,
            20,
            "alice",
            title="`fix/y`: another feature",
            body="## Tasks\n\n- [ ] `#20.1` x: Planned",
        )
        with self.subTest("its branch has an open feature issue"):
            self.refused(
                f"fix/y has the feature issue {REPO}#20; run `epc task finish repo#0.1 fix/y`, which "
                f"writes {REPO}#40's Closes line"
            )
            self.epc("task", "finish", "repo#0.1", "fix/y")
            self.assertTrue(self.body(PULL).startswith("- Closes #20\n"), self.body(PULL))
        with self.subTest("its Closes line names another issue than its branch's"):
            self.pull(commit, body="- Closes #15\n" + PULL_BODY)
            run = self.add(ok=False)
            self.assertIn("#15 in its Closes line; drop its Closes line", run.stderr)
        with self.subTest("the workspace lacks its branch"):
            self.pull(commit)
            primary = self.ws / "main" / "repo"
            git("worktree", "remove", "--force", self.feature, cwd=primary)
            git("branch", "-q", "-D", "fix/y", cwd=primary)
            run = self.add(ok=False)
            self.assertIn("run `epc feature take fix/y`, then `epc task finish", run.stderr)
            self.epc("feature", "take", "fix/y")
            self.epc("task", "finish", "repo#0.1", "fix/y")
            self.assertTrue(self.body(PULL).startswith("- Closes #20\n"), self.body(PULL))
        self.host.edit(REPO, 20, state="closed")
        with self.subTest("its Closes line names a closed feature issue"):
            self.pull(commit, body="- Closes #20\n" + PULL_BODY)
            self.pulled = "- Closes #20\n" + PULL_BODY
            self.refused(
                f"{REPO}#40 names the feature issue #20 in its Closes line; drop its Closes line, "
                "or reopen #20"
            )
        self.pulled = PULL_BODY
        with self.subTest("it is closed"):
            self.pull(commit, state="closed")
            self.refused(f"{REPO}#40 is closed; --pr takes a patch's open PR")
        with self.subTest("it is a fork's"):
            self.host.pull(
                REPO,
                40,
                "alice",
                head="fix/y",
                head_repo="someone/repo",
                sha=commit,
                body=PULL_BODY,
            )
            self.refused(f"{REPO}#40 is a fork's PR; --pr takes a PR of a branch of {REPO}")
        with self.subTest("its branch is outside <type>/<slug>"):
            self.host.pull(REPO, 40, "alice", head="patch-y", body=PULL_BODY, draft=True)
            self.refused(
                f"{REPO}#40: its branch patch-y is outside <type>/<slug>; open the patch's PR from a "
                "<type>/<slug> branch, the type one of feat, fix, perf, refactor, test, docs, build, "
                "ci, chore, style, revert"
            )
        with self.subTest("its Decisions hold an open tag"):
            self.pulled = PULL_BODY.replace("  Its second line.", "  Its second line.\n\n<details>")
            self.pull(commit, body=self.pulled)
            run = self.add(ok=False)
            self.assertIn(f"{REPO}#40: ", run.stderr)
            self.assertIn("</details>", run.stderr)
            self.assertNotIn(41, self.host.issues[REPO])
        with self.subTest("its Decisions do not parse"):
            self.pulled = PULL_BODY.replace(
                "- **one.** A Decision.\n  Its second line.", "1. A numbered line."
            )
            self.pull(commit, body=self.pulled)
            self.refused(
                f"{REPO}#40: the Decisions hold the numbered line '1. A numbered line.'; make it a "
                "- bullet"
            )
            self.assertNotIn(41, self.host.issues[REPO])
        self.pulled = PULL_BODY
        with self.subTest("a task folder holds its patch task"):
            self.pull(commit)
            git(
                "worktree",
                "add",
                "-q",
                "-b",
                "task/fix/y/repo-0.1",
                str(self.ws / ".tasks" / "fix/y" / "repo-0.1" / "repo"),
                "fix/y",
                cwd=self.ws / "main" / "repo",
            )
            self.refused(
                "a task folder holds repo#0.1 of fix/y; run "
                "`epc task finish repo#0.1 fix/y -m <message>` first"
            )

    def test_epc_plan_add_pr_refuses_a_pr_an_author_outside_the_core_trust_level_opened(
        self,
    ) -> None:
        commit = self.finished_patch()
        self.host.permission(REPO, "bob", "read")
        self.pull(commit, author="bob")
        self.pulled = PULL_BODY
        self.refused(
            f"{REPO}#40 pr draft bob: opened by an author outside the core trust level; epc takes no branch from that PR"
        )

    def test_epc_plan_add_pr_rerun_moves_a_decision_the_pr_gained_since_the_failed_run(
        self,
    ) -> None:
        self.finished_patch()
        self.host.refuse(PULL)
        self.add(ok=False)
        self.host.refuse(PULL, None)
        gained = PULL_BODY.replace("\n\n## Notes", "\n- **two.** Another.\n\n## Notes")
        self.host.edit(REPO, 40, body=gained)
        self.add()
        self.assertTrue(
            self.host.issues[REPO][41]["body"].endswith(
                block(
                    "Decisions",
                    "- **one.** A Decision.",
                    "  Its second line.",
                    "- **two.** Another.",
                )
            )
        )
        self.assertEqual(self.body(PULL), "- Closes #41\n" + PULL_HEAD + PULL_TAIL)

    def test_epc_plan_add_pr_rerun_refuses_a_decision_it_cannot_move(self) -> None:
        self.finished_patch()
        self.host.refuse(PULL)
        self.add(ok=False)
        self.host.refuse(PULL, None)
        with self.subTest("the PR and the issue hold it with other text"):
            self.pulled = PULL_BODY.replace("A Decision.", "Another answer.")
            self.host.edit(REPO, 40, body=self.pulled)
            run = self.add(ok=False)
            self.assertEqual(
                (run.returncode, run.stderr),
                (
                    1,
                    f"epc plan add: {REPO}#40 and {REPO}#41 each hold the Decision one, with other "
                    "text; to keep the PR's, run `epc issue decide 41 one --file <file>`, then "
                    "`epc plan add 33 --pr 40`\n",
                ),
            )
            self.assertEqual(self.body(PULL), self.pulled)
        with self.subTest("the issue's Decisions hold a numbered line"):
            held = self.host.issues[REPO][41]["body"]
            self.host.edit(REPO, 41, body=held.replace("- **one.**", "1. **one.**"))
            run = self.add(ok=False)
            self.assertEqual(run.returncode, 1)
            self.assertIn(f"epc plan add: {REPO}#41: ", run.stderr)
            self.assertIn("'1. **one.** A Decision.'", run.stderr)
            self.assertIn("then run `epc plan add 33 --pr 40` again\n", run.stderr)
            self.host.edit(REPO, 41, body=held)
        with self.subTest("the PR gained an unnamed one"):
            self.pulled = PULL_BODY.replace("\n\n## Notes", "\n- An unnamed note.\n\n## Notes")
            self.host.edit(REPO, 40, body=self.pulled)
            run = self.add(ok=False)
            self.assertEqual(
                (run.returncode, run.stderr),
                (
                    1,
                    f"epc plan add: {REPO}#40 holds the unnamed Decision '- An unnamed note.', which "
                    f"{REPO}#41 lacks; run `epc issue decide 41 <name> --file <file>`, drop it from "
                    "the PR, then run `epc plan add 33 --pr 40` again\n",
                ),
            )
            self.assertEqual(self.body(PULL), self.pulled)
            self.assertNotIn("unnamed", self.host.issues[REPO][41]["body"])

    def test_epc_plan_add_pr_keeps_a_task_id_of_a_prs_decision_as_written_and_a_rerun_passes(
        self,
    ) -> None:
        commit = self.finished_patch(
            body=PULL_BODY.replace("Its second line.", "Its second line.\n- **two.** After N.2.")
        )
        self.add()
        self.assertEqual(
            self.host.issues[REPO][41]["body"],
            f"- Epic: #33\n- Base: `main`\n\n## Tasks\n\n- [x] `#41.1` y: {commit}\n\n"
            + block(
                "Decisions", "- **one.** A Decision.", "  Its second line.", "- **two.** After N.2."
            ),
        )
        self.assertIn(f"{REPO}#40 Closes #41, already\n", self.add().stdout)
        self.assertEqual(len(self.issue_posts()), 1)

    def test_epc_plan_add_pr_rerun_after_a_failed_sub_issue_step_places_the_issue(self) -> None:
        self.finished_patch()
        self.host.refuse(f"/repos/{REPO}/issues/33/sub_issues")
        self.add(ok=False)
        self.host.refuse(f"/repos/{REPO}/issues/33/sub_issues", None)
        self.add()
        self.assertEqual(self.host.subs[(REPO, 33)], [(REPO, 41)])
        self.assertEqual(len(self.issue_posts()), 1)

    def test_epc_plan_add_pr_rerun_refuses_an_issue_without_a_parent_in_another_milestone_naming_the_fix(
        self,
    ) -> None:
        self.finished_patch()
        self.add()
        self.host.sub_issues(REPO, 33)
        writes = len(self.host.writes)
        run = self.epc("plan", "add", "--backlog", "--pr", "40", ok=False)
        self.assertEqual(run.returncode, 1, run.stderr)
        for value in (f"{REPO}#41", "01 Kit", "epc plan add <epic> --pr 40"):
            self.assertIn(value, run.stderr)
        self.host.sub_issues(REPO, 33, (REPO, 41))
        self.host.edit(REPO, 41, milestone=None)
        run = self.add(ok=False)
        self.assertEqual(run.returncode, 1, run.stderr)
        for value in (f"{REPO}#41", "01 Kit", "epc plan add 33 --pr 40"):
            self.assertIn(value, run.stderr)
        self.assertEqual(len(self.host.writes), writes)

    def test_epc_plan_add_pr_rerun_under_another_epic_of_the_milestone_writes_the_issues_epic_line(
        self,
    ) -> None:
        self.finished_patch()
        self.host.refuse(f"/repos/{REPO}/issues/33/sub_issues")
        self.add(ok=False)
        self.host.milestone(REPO, 1, "01 Kit", f"Epic: {REPO}#33\nEpic: {REPO}#34")
        self.host.issue(REPO, 34, "alice", title="The next epic", milestone="01 Kit")
        self.host.sub_issues(REPO, 34)
        self.epc("plan", "add", "34", "--pr", "40")
        self.assertEqual(self.host.subs[(REPO, 34)], [(REPO, 41)])
        self.assertTrue(self.host.issues[REPO][41]["body"].startswith("- Epic: #34\n"))

    def test_epc_plan_add_pr_rerun_of_an_issue_under_a_parent_that_is_no_epic_asks_to_remove_the_link(
        self,
    ) -> None:
        self.finished_patch()
        self.add()
        self.host.issue(REPO, 99, "alice", title="A tracking issue")
        self.host.sub_issues(REPO, 33)
        self.host.sub_issues(REPO, 99, (REPO, 41))
        run = self.add(ok=False)
        self.assertEqual(run.returncode, 1, run.stderr)
        for value in (f"{REPO}#41", f"{REPO}#99", "epc plan add 33 --pr 40"):
            self.assertIn(value, run.stderr)
        self.host.sub_issues(REPO, 99)
        self.add()
        self.assertEqual(self.host.subs[(REPO, 33)], [(REPO, 41)])

    def test_epc_plan_add_pr_rerun_into_another_place_refuses_naming_the_rerun_of_its_own_place(
        self,
    ) -> None:
        self.finished_patch()
        self.add()
        self.host.milestone(REPO, 2, "02 Next", f"Epic: {REPO}#34")
        self.host.issue(REPO, 34, "alice", title="The next epic", milestone="02 Next")
        self.host.sub_issues(REPO, 34)
        writes = len(self.host.writes)
        for args in (("--backlog", "--pr", "40"), ("34", "--pr", "40")):
            with self.subTest(args=args):
                run = self.epc("plan", "add", *args, ok=False)
                self.assertEqual(run.returncode, 1, run.stderr)
                for value in (f"{REPO}#41", f"{REPO}#33", "epc plan add 33 --pr 40"):
                    self.assertIn(value, run.stderr)
        self.assertEqual(len(self.host.writes), writes)

    def test_epc_plan_add_backlog_pr_opens_the_feature_issue_outside_an_epic_dropping_the_prs_epic_line(
        self,
    ) -> None:
        commit = self.finished_patch()
        self.epc("plan", "add", "--backlog", "--pr", "40")
        issue = self.host.issues[REPO][41]
        self.assertEqual(
            issue["body"],
            f"- Base: `main`\n\n## Tasks\n\n- [x] `#41.1` y: {commit}\n\n"
            + block("Decisions", "- **one.** A Decision.", "  Its second line."),
        )
        self.assertIsNone(issue["milestone"])
        self.assertEqual(self.host.status_name(REPO, 41), "Backlog")
        self.assertEqual(self.host.subs[(REPO, 33)], [])
        self.assertEqual(
            self.body(PULL), "- Closes #41\n\n" + PULL_HEAD[len("- Epic: #33\n\n") :] + PULL_TAIL
        )
        run = self.epc("plan", "add", "33", "--pr", "40", ok=False)
        self.assertIn("run `epc plan add --backlog --pr 40`\n", run.stderr)

    def test_epc_plan_add_pr_into_another_epic_sets_the_prs_epic_line_to_the_issues_epic(
        self,
    ) -> None:
        self.finished_patch(body=PULL_BODY.replace("- Epic: #33", "- Epic: #30"))
        self.add()
        self.assertTrue(
            self.body(PULL).startswith("- Closes #41\n- Epic: #33\n\n## Needs attention")
        )

    def test_epc_plan_add_pr_checks_the_task_at_the_newest_of_two_commits(self) -> None:
        self.commit(self.feature, "fix: y\n\nTask: #0.1")
        newest = self.commit(self.feature, "fix: y again\n\nTask: #0.1", name="again.txt")
        git("push", "-q", "-u", "origin", "fix/y", cwd=self.feature)
        self.pull(newest)
        self.add()
        self.assertIn(f"- [x] `#41.1` y: {newest[:12]}\n", self.host.issues[REPO][41]["body"])

    def test_epc_plan_add_pr_refuses_a_title_that_opens_a_status_after_a_colon(self) -> None:
        self.finished_patch(title="fix(epicycle): report: Blocked by items")
        self.pulled = PULL_BODY
        self.refused(
            f"{REPO}#40: the title 'report: Blocked by items' holds a task's status after its "
            "colon; reword the title"
        )

    def test_epc_plan_add_pr_refuses_a_patch_whose_task_is_unfinished_naming_epc_task_finish(
        self,
    ) -> None:
        self.pull(self.commit(self.feature, "fix: y"))
        self.pulled = PULL_BODY
        git("push", "-q", "-u", "origin", "fix/y", cwd=self.feature)
        self.refused(
            f"{REPO}#40 holds no commit of repo#0.1 past main; run "
            "`epc task finish repo#0.1 fix/y -m <message>`"
        )


if __name__ == "__main__":
    unittest.main()
