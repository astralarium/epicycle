"""epc plan add against a stub GitHub API on 127.0.0.1."""

from __future__ import annotations

import json
import os
import re
import shlex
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
from hoststub import HostStub  # noqa: E402
from test_epic import main_here  # noqa: E402
from test_tracking import ENV  # noqa: E402
from test_tracking import epc_env  # noqa: E402
from test_tracking import overtaken  # noqa: E402
from test_tracking import overwritten  # noqa: E402

from epicycle import body  # noqa: E402
from epicycle import fields  # noqa: E402
from epicycle import items  # noqa: E402
from epicycle import plan  # noqa: E402
from epicycle import tracking  # noqa: E402

REPO = "owner/repo"
OTHER = "owner/other"
EPIC = f"{REPO}#33"
BASE = "- Base: `main`"


def section(task: str = "#N.1", title: str = "The first") -> str:
    return f"## {task} {title}\n"


def written(*lines: str) -> str:
    """The sections epc writes into a body, given its task lines."""
    held = "".join(f"{line}\n" for line in lines)
    return f"## Needs attention\n\nNothing open.\n\n## Tasks\n\n{held}\n"


def block(name: str, *text: str) -> str:
    """The collapsed section name holding the lines text, as epc writes it."""
    return "\n".join(fields.collapsed(name, list(text))) + "\n"


def one_task(number: int = 34, head: str = f"- Epic: #33\n{BASE}", *text: str) -> str:
    """The body posted for a file holding section()."""
    line = f"- [ ] `#{number}.1` The first: Planned"
    return f"{head}\n\n{written(line)}{block(f'`#{number}.1` The first', *text)}"


def template_text(name: str) -> str:
    return (ROOT / "skills" / "plan" / "templates" / name).read_text(encoding="utf-8")


def filled(template: str, values: dict[str, str]) -> str:
    """template with each placeholder <...>, which may hold others, filled: the value keyed by
    the text ahead of it on its line, back to the placeholder before it, else x."""
    out, ahead, depth = [], "", 0
    for char in template:
        if char == "<":
            depth += 1
        elif char == ">" and depth:
            depth -= 1
            if not depth:
                out.append(values.get(ahead, "x"))
                ahead = ""
        elif not depth:
            out.append(char)
            ahead = "" if char == "\n" else ahead + char
    assert not depth, "a placeholder without its closing >"
    return "".join(out)


class CheckRoomTest(unittest.TestCase):
    def test_check_room_refuses_more_new_features_than_the_room_a_listed_one_taking_none(
        self,
    ) -> None:
        listed = {("owner/repo", 12)}
        held, new = ("owner/repo", 12), ("owner/repo", 20)
        for room, joining, passes in (
            (1, [None], True),
            (1, [None, None], False),
            (1, [new, None], False),
            (0, [None], False),
            (0, [new], False),
            (0, [held], True),
            (1, [held, None], True),
        ):
            with self.subTest(room=room, joining=joining):
                if passes:
                    plan.check_room(("owner/repo", 33), room, listed, joining)
                    continue
                with self.assertRaisesRegex(items.Failure, f"owner/repo#33 has room for {room} "):
                    plan.check_room(("owner/repo", 33), room, listed, joining)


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
        self.host.issue(REPO, 33, "alice", title="The epic", body="## Aim\n\nThe aim.")
        self.host.issue(REPO, 12, "alice", title="`feat/old`: an old feature")
        self.host.issue(REPO, 13, "alice", title="`feat/next`: a later feature")
        self.host.sub_issues(REPO, 33, (REPO, 12), (REPO, 13))

    def epc(
        self, *args: str, ok: bool = True, env: dict[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        given = env or {}
        env = {
            k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "EPICYCLE_", "GH_"))
        }
        env.update(
            GIT_CONFIG_GLOBAL=str(GITCONFIG),
            GIT_CONFIG_NOSYSTEM="1",
            **{**self.host.env(), **given},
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
            self.host.issue(REPO, 34, "alice", title="`feat/a`: one", body=one_task())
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

    def test_epc_plan_add_makes_each_issue_the_epics_last_sub_issue(
        self,
    ) -> None:
        self.post(self.file("a.md", "`feat/a`: one"), self.file("b.md", "`feat/b`: two"))
        self.assertEqual(self.subs(), [12, 13, 34, 35])

    def test_epc_plan_add_to_a_full_epic_is_refused_naming_it_and_writes_nothing(self) -> None:
        done = [(REPO, number) for number in range(100, 198)]
        for _, number in done:
            self.host.issue(REPO, number, "alice", title=f"done {number}", state="closed")
        self.host.sub_issues(REPO, 33, (REPO, 12), (REPO, 13), *done)
        run = self.post(self.file("a.md", "`feat/a`: one"), ok=False)
        self.assertEqual(run.returncode, 1, run.stdout)
        self.assertIn(f"{EPIC} has room for 0 more features", run.stderr)
        self.assertEqual(self.host.writes, [])

    def test_epc_plan_add_refuses_a_wait_on_the_epic_it_posts_into(self) -> None:
        rest = section() + "\n- **Waits for**: #33\n"
        run = self.post(self.file("a.md", "`feat/a`: one", rest=rest), ok=False)
        self.assert_refused(run, "a.md:7 ", "'#33'")

    def test_epc_plan_add_to_a_closed_epic_is_refused_naming_its_reopening_and_posts_nothing(
        self,
    ) -> None:
        self.host.edit(REPO, 33, state="closed")
        run = self.post(self.file("a.md", "`feat/a`: one"), ok=False)
        self.assert_refused(run, f"`gh api -X PATCH repos/{REPO}/issues/33 -f state=open`")

    def test_a_rerun_into_an_epic_filled_meanwhile_names_the_move_of_the_issue_posted_earlier(
        self,
    ) -> None:
        self.host.refuse(f"/repos/{REPO}/issues/33/sub_issues")
        args = self.file("a.md", "`feat/a`: one")
        self.post(args, ok=False)
        self.host.refuse(f"/repos/{REPO}/issues/33/sub_issues", None)
        done = [(REPO, number) for number in range(100, 198)]
        for _, number in done:
            self.host.issue(REPO, number, "alice", title=f"done {number}", state="closed")
        self.host.sub_issues(REPO, 33, (REPO, 12), (REPO, 13), *done)
        run = self.post(args, ok=False)
        self.assertEqual(run.returncode, 1, run.stdout)
        self.assertIn(f"`epc plan move {REPO}#34 --epic <next epic>`", run.stderr)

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
        for branch in ("wip/x", "feat/a b"):
            with self.subTest(branch=branch):
                run = self.post(
                    self.file("a.md", "`feat/a`: one"),
                    self.file("b.md", f"`{branch}`: two"),
                    ok=False,
                )
                self.assert_refused(
                    run,
                    f"b.md: its branch {branch} is not <type>/<slug>; name it <type>/<slug>, "
                    "the type one of feat, fix, ",
                )

    def test_epc_plan_add_takes_a_branch_of_two_slashes_only_where_origin_has_it(self) -> None:
        files = (self.file("a.md", "`feat/ui/button`: A button"),)
        for args in (("plan", "add", EPIC), ("plan", "add", "--backlog")):
            with self.subTest(args=args):
                run = self.epc(*args, *files, ok=False)
                self.assert_refused(
                    run, "a.md: feat/ui/button has more than one `/`; name it <type>/<slug>"
                )
        self.host.answers[f"/repos/{REPO}/branches/feat%2Fui%2Fbutton"] = {
            "commit": {"sha": "0" * 40}
        }
        self.post(*files)
        self.assertEqual(self.entry(34)["title"], "`feat/ui/button`: A button")

    def test_epc_plan_add_refuses_before_with_backlog_and_no_epic_naming_its_usage(
        self,
    ) -> None:
        self.file("a.md", "`feat/a`: one", rest=section())
        for args, said in (
            (
                ("--backlog", "--before", "13", "a.md"),
                "--before places features among an epic's sub-issues",
            ),
            (
                ("--backlog", "33", "a.md"),
                "--backlog posts outside an epic; drop the epic 33: epc plan add ",
            ),
            (
                ("a.md",),
                "epc plan add: name the epic, or pass --backlog: epc plan add (<epic> "
                "[--before <issue>] | --backlog) <file>...\n",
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

    def test_epc_plan_add_backlog_posts_with_no_epic_line_or_sub_issue_status_backlog(
        self,
    ) -> None:
        out = self.backlog(
            self.file("a.md", "`feat/a`: one", base="- Epic: #<n>\n- Base: `main`")
        ).stdout
        self.assertEqual(self.entry(34)["body"], one_task(head=BASE))
        self.assertEqual(self.host.status_name(REPO, 34), "Backlog")
        self.assertEqual(self.subs(), [12, 13])
        self.assertEqual(out, f"{REPO}#34 posted: `feat/a`: one\n")

    def test_epc_plan_add_backlog_names_a_status_left_unwritten_and_its_rerun_exiting_0(
        self,
    ) -> None:
        self.host.server.status_refused.add(f"/repos/{REPO}/issues/34")
        out = self.backlog(self.file("a.md", "`feat/a`: one", rest=section())).stdout
        self.assertIn(f"{REPO}#34: cannot set its status to Backlog: 422 ", out)
        self.assertIn("; run `epc plan add --backlog a.md` again\n", out)

    def test_epc_plan_add_backlog_rerun_completes_a_file_posted_before(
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
        for title in ("A feature", "`feat/`: two"):
            with self.subTest(title=title):
                run = self.post(
                    self.file("a.md", "`feat/a`: one"), self.file("b.md", title), ok=False
                )
                self.assert_refused(run, "b.md", "does not name a branch")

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
            f"; posted {REPO}#34; still to do: the steps of b.md, c.md; "
            f"run `epc plan add 33 a.md b.md c.md` again\n",
            run.stderr,
        )
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.subs(), [12, 13, 34])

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
                "epc plan add: feat/a is owned by other[bot]; leave "
                "the branch, or if the user asks, run `epc feature take feat/a`\n",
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

    def recover(self, *args: str) -> None:
        """Changes the posted #34, then runs the two commands that the refused rerun names."""
        self.host.edit(REPO, 34, body=self.entry(34)["body"] + "\nchanged")
        run = self.post(*args, ok=False)
        self.assertEqual((run.returncode, len(run.stderr.splitlines())), (1, 1), run.stderr)
        cancel, rerun = (shlex.split(found) for found in re.findall("`(epc [^`]*)`", run.stderr))
        self.epc(*("x" if word == "<text>" else word for word in cancel[1:]))
        self.epc(*rerun[1:])

    def test_the_commands_of_a_rerun_refusing_a_changed_issue_post_each_file_a_later_one_waiting(
        self,
    ) -> None:
        create = self.host.server.posts[f"/repos/{REPO}/issues"]
        calls = []

        def failing(data: dict[str, Any]) -> tuple[int, object]:
            calls.append(data)
            return (500, {"message": "boom"}) if len(calls) == 2 else create(data)

        self.host.server.posts[f"/repos/{REPO}/issues"] = failing
        rest = section() + "\n- **Waits for**: `feat/a` task 1\n"
        args = (
            "--before",
            "13",
            self.file("a.md", "`feat/a`: one"),
            self.file("b.md", "`feat/b`: two", rest=rest),
        )
        self.post(*args, ok=False)
        self.recover(*args)
        self.assertEqual(self.subs(), [12, 34, 35, 36, 13])
        self.assertIn("- **Waits for**: #35.1\n", self.entry(36)["body"])

    def test_the_commands_of_a_rerun_refusing_a_changed_issue_replace_one_with_unfilled_ids(
        self,
    ) -> None:
        self.host.refuse(f"/repos/{REPO}/issues/34")
        args = (
            "--before",
            "13",
            self.file("a.md", "`feat/a`: one"),
            self.file("b.md", "`feat/b`: two"),
        )
        self.post(*args, ok=False)
        self.host.refuse(f"/repos/{REPO}/issues/34", None)
        self.assertIn("`#N.1`", self.entry(34)["body"])
        self.recover(*args)
        self.assertEqual(self.subs(), [12, 35, 36, 13])
        self.assertIn("- [ ] `#35.1` The first: Planned", self.entry(35)["body"])

    def test_epc_plan_add_refuses_an_unfilled_template_and_a_file_outside_utf_8_by_name(
        self,
    ) -> None:
        (self.scratch / "a.md").write_text(template_text("feature.md.tmpl"))
        (self.scratch / "b.md").write_bytes(b"`feat/b`: caf\xe9\n")
        for name, said in (("a.md", "fill in"), ("b.md", "UTF-8")):
            with self.subTest(name=name):
                self.assert_refused(self.post(name, ok=False), f"{name}: ", said)

    def test_epc_plan_add_refuses_a_file_whose_branch_has_an_open_issue_titled_as_it_in_another_epic(
        self,
    ) -> None:
        self.host.issue(REPO, 34, "alice", title="`feat/a`: one", body=one_task())
        self.host.epic(REPO, 40, (REPO, 34))
        run = self.post(self.file("a.md", "`feat/a`: one"), ok=False)
        self.assert_refused(run, "a.md", f"{REPO}#34")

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
            f"the steps of b.md; run `epc plan add 33 a.md b.md` again\n",
            run.stderr,
        )
        self.assertEqual(self.entry(34)["body"], one_task())
        self.assertEqual(len(self.issue_posts()), 1)

    def test_epc_plan_add_refuses_posting_nothing_an_epic_that_is_a_feature_an_outsiders_issue_or_a_pr(
        self,
    ) -> None:
        run = self.epc("plan", "add", "12", self.file("a.md", "`feat/a`: one"), ok=False)
        self.assert_refused(run, f"{REPO}#12 is a feature")
        self.host.issue(REPO, 33, "bob", title="The epic")
        self.host.permission(REPO, "bob", "read")
        run = self.post(self.file("a.md", "`feat/a`: one"), ok=False)
        self.assert_refused(run, "outside the core trust level")
        self.host.pull(REPO, 33, "alice", head="feat/epic")
        run = self.post(self.file("a.md", "`feat/a`: one"), ok=False)
        self.assert_refused(run, "is a PR")

    def test_epc_plan_add_refuses_two_files_naming_one_branch_posting_nothing(self) -> None:
        run = self.post(
            self.file("a.md", "`feat/a`: one"), self.file("b.md", "`feat/a`: again"), ok=False
        )
        self.assert_refused(run, "a.md and b.md both name feat/a")

    def test_epc_plan_add_to_an_issue_without_sub_issues_posts_the_first_feature_of_the_epic(
        self,
    ) -> None:
        self.host.issue(REPO, 40, "alice", title="A plan")
        self.epc("plan", "add", "40", self.file("a.md", "`feat/a`: one"))
        self.assertEqual(self.host.subs[(REPO, 40)], [(REPO, 41)])

    def test_epc_plan_add_counts_an_open_feature_issue_only_from_a_core_author(self) -> None:
        self.host.issue(REPO, 20, "bob", title="`feat/a`: a claim")
        self.host.permission(REPO, "bob", "read")
        self.post(self.file("a.md", "`feat/a`: one"))
        self.assertEqual(self.entry(34)["title"], "`feat/a`: one")

    def test_epc_plan_add_refuses_a_before_naming_no_sub_issue_posting_nothing(self) -> None:
        run = self.post("--before", "20", self.file("a.md", "`feat/a`: one"), ok=False)
        self.assert_refused(run, "--before owner/repo#20", f"name one of {REPO}#12, {REPO}#13")

    def other_repo(self) -> None:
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

    def test_epc_plan_add_posts_a_feature_file_whose_ids_name_another_repo_there_as_a_sub_issue_of_the_epic_with_the_epics_repo_qualified_epic_line(
        self,
    ) -> None:
        self.other_repo()
        out = self.post(self.file("a.md", "`feat/a`: one", rest=section("owner/other#N.1"))).stdout
        entry = self.host.issues[OTHER][1]
        self.assertEqual(entry["body"], one_task(1, f"- Epic: {EPIC}\n{BASE}"))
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
        self.assert_refused(
            run, "a.md", "owner/other, owner/repo", "split it into one file for each repo"
        )
        self.assertNotIn(OTHER, self.host.issues)

    def test_a_feature_file_filled_from_the_feature_template_posts_with_its_wait_and_a_planned_line_for_each_task(
        self,
    ) -> None:
        template = template_text("feature.md.tmpl")
        cut = template.index("## #N.1 ")
        fields_given = {"`": "feat", "/": "a", "- Base: ": "`main`"}
        head = filled(template[:cut], fields_given)
        tasks_filled = "".join(
            filled(
                template[cut:].replace("## #N.1 ", f"## #N.{number} "),
                {f"## #N.{number} ": title, "- **Waits for**: ": waits},
            )
            for number, title, waits in ((2, "`epc` second", "#N.1"), (1, "First", "#1.1"))
        )
        (self.scratch / "a.md").write_text(head + tasks_filled)
        self.post("a.md")
        posted = self.entry(34)["body"]
        lines = written("- [ ] `#34.2` `epc` second: Planned", "- [ ] `#34.1` First: Planned")
        self.assertTrue(
            posted.startswith(f"- Epic: #33\n- Base: `main`\n\nx\n\n{lines}<details>"), posted
        )
        self.assertIn("- **Waits for**: #34.1\n", posted)
        self.assertEqual(list(tracking.named_lines(posted.split("\n"))), ["#34.2", "#34.1"])
        self.assertFalse(body.pending(posted))

    def test_a_file_filled_from_the_outline_template_posts_as_a_feature_issue_of_one_planned_task(
        self,
    ) -> None:
        text = filled(
            template_text("outline.md.tmpl"),
            {
                "`": "feat",
                "/": "a",
                "- Base: ": "`main`",
                "## #N.1 ": "First",
                "- **Waits for**: ": "#12.1",
            },
        )
        (self.scratch / "a.md").write_text(text)
        self.post("a.md")
        self.assertEqual(self.entry(34)["title"], "`feat/a`: x")
        posted = self.entry(34)["body"]
        self.assertTrue(posted.startswith(f"- Epic: #33\n{BASE}\n"), posted)
        self.assertEqual(
            [line for line in posted.splitlines() if line.startswith("- [")],
            ["- [ ] `#34.1` First: Planned"],
        )
        self.assertIn("- **Waits for**: #12.1\n", posted)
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


if __name__ == "__main__":
    unittest.main()
