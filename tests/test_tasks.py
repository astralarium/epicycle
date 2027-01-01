"""epc task add, edit, block, unblock, start, finish, cancel and view, and worktree remove."""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import TYPE_CHECKING
from unittest import mock

from cases import BODY
from cases import LINES
from cases import TaskCase
from cases import TaskStartCase
from hoststub import ID
from hoststub import NAME
from hoststub import orchestrator
from kit import COMMIT
from kit import DOWN
from kit import ENV
from kit import FINDINGS
from kit import ISSUE
from kit import REPO
from kit import epc_env
from kit import git
from kit import main_here
from kit import overtaken

from epicycle import body
from epicycle import fields
from epicycle import layout
from epicycle import lock
from epicycle import provider
from epicycle import tasks
from epicycle import workspace
from epicycle import worktree

if TYPE_CHECKING:
    from collections.abc import Callable


def block(name: str, *text: str) -> str:
    """The collapsed section name holding the lines text, as epc writes it."""
    return "\n".join(fields.collapsed(name, list(text))) + "\n"


class TaskAddTest(TaskCase):
    def test_epc_task_finish_refuses_a_task_whose_line_holds_its_name_outside_code_writing_nothing(
        self,
    ) -> None:
        self.feature()
        self.host.edit(REPO, 12, body=BODY.replace("- [ ] `#12.2`", "- [ ] #12.2"))
        self.host.writes.clear()
        run = self.epc("task", "finish", "repo#12.2", "-m", "feat: b", ok=False)
        self.assertIn('"- [ ] #12.2 Second: Planned"', run.stderr)
        self.assertEqual(self.host.writes, [])

    def test_epc_task_add_writes_the_planned_line_and_places_an_after_task_with_its_file(
        self,
    ) -> None:
        self.feature()
        run = self.epc("task", "add", "repo#12", "--title", "Fix x")
        self.assertEqual(run.stdout, "repo#12.3\n")
        added = BODY.replace(LINES, LINES + "\n- [ ] `#12.3` Fix x: Planned")
        self.assertEqual(self.body(ISSUE), added)
        path = self.section("fix.md", "Fix the y.\n")
        run = self.epc(
            "task", "add", "12", "--after", "repo#12.1", "--title", "Fix y", "--file", path
        )
        self.assertEqual(run.stdout, "repo#12.4\n")
        self.assertEqual(
            self.body(ISSUE),
            added.replace(f"{COMMIT}\n", f"{COMMIT}\n- [ ] `#12.4` Fix y: Planned\n").replace(
                "The first.\n", "The first.\n\n" + block("`#12.4` Fix y", "Fix the y.")
            ),
        )

    def test_epc_task_add_gives_out_no_id_that_stands_in_a_fence(self) -> None:
        self.feature("```\n- [ ] `#12.1` One: Planned\n## #12.2 Two\n```")
        run = self.epc("task", "add", "12", "--title", "Three")
        self.assertEqual(run.stdout, "repo#12.3\n")

    def test_epc_task_add_waits_for_the_issues_writer_and_numbers_its_task_from_the_body_left(
        self,
    ) -> None:
        self.feature()
        theirs = LINES + "\n- [ ] `#12.3` Theirs: Planned"
        run = overtaken(
            ("task", "add", "12", "--title", "Ours"),
            {**ENV, **self.host.env()},
            self.ws,
            "item",
            f"{REPO}#12",
            lambda: self.host.edit(REPO, 12, body=BODY.replace(LINES, theirs)),
        )
        self.assertEqual(run.stdout, "repo#12.4\n", run.stderr)
        self.assertEqual(
            self.body(ISSUE), BODY.replace(LINES, theirs + "\n- [ ] `#12.4` Ours: Planned")
        )

    def test_the_fixes_of_epc_task_add_for_another_item_keep_the_options_given(self) -> None:
        self.feature()
        self.host.pull(REPO, 40, "alice", head="feat/x", body="- Closes #12")
        self.host.pull(REPO, 41, "alice", head="feat/gone", merged=True)
        self.section("fix.md", "Fix the y.\n")
        options = ("--title", "Fix y", "--file", "fix.md", "--after", "repo#12.1")
        given = "--title 'Fix y' --file fix.md --after 'repo#12.1'"
        for item, values in (
            (
                "99",
                (f"{REPO}", "issue 99", f"`epc task add <owner>/<repo>#99 {given}`"),
            ),
            ("40", (f"{REPO}#40", f"`epc task add 12 {given}`")),
            ("41", (f"{REPO}#41", f"`epc task add <issue> {given}`")),
        ):
            with self.subTest(item=item):
                line = self.refused("task", "add", item, *options)
                for value in values:
                    self.assertIn(value, line)
        self.unwritten()

    def test_epc_task_add_outside_a_checkout_names_a_command_with_the_files_absolute_path(
        self,
    ) -> None:
        self.workspace("repo", "lib")
        self.section("fix.md", "Fix the y.\n")
        path = self.ws.resolve() / "fix.md"
        line = self.refused("task", "add", "12", "--title", "Fix y", "--file", "fix.md")
        self.assertIn(f"`epc task add 12 --title 'Fix y' --file {shlex.quote(str(path))}`", line)
        self.assertIn("repo, lib", line)

    def test_a_rerun_of_epc_task_add_refuses_naming_the_task_it_added(self) -> None:
        self.feature()
        self.epc("task", "add", "12", "--title", "Fix x")
        line = self.refused("task", "add", "12", "--title", "Fix x")
        self.assertIn("owner/repo#12", line)
        self.assertIn("repo#12.3 Fix x", line)
        self.assertIn("`epc task edit repo#12.3 --file <section>`", line)
        self.assertEqual(
            self.body(ISSUE), BODY.replace(LINES, LINES + "\n- [ ] `#12.3` Fix x: Planned")
        )

    def test_the_task_commands_refuse_an_origin_on_a_host_epc_has_no_provider_for(self) -> None:
        self.feature()
        data = json.loads((self.ws / "epicycle.json").read_text())
        data["repos"]["repo"]["remotes"]["origin"] = "https://git.example.invalid/owner/repo.git"
        (self.ws / "epicycle.json").write_text(json.dumps(data))
        for args in (
            ("add", "12", "--title", "Fix x"),
            ("add", "feat/x", "--title", "Fix x"),
            ("block", "repo#12.2", "30"),
        ):
            with self.subTest(args=args):
                line = self.refused("task", *args)
                self.assertRegex(line, r"(?<!/)\brepo\b(?![#/])")
                self.assertIn("GitHub", line)

    def test_epc_task_add_refuses_a_file_holding_a_or_heading_an_empty_title_and_a_title_of_two_lines(
        self,
    ) -> None:
        self.feature()
        for text in ("# Fix\n\nThe x.\n", "The x.\n\n## More\n"):
            with self.subTest(text=text):
                path = self.section("fix.md", text)
                heading = text.splitlines()[0] if text.startswith("#") else "## More"
                run = self.epc("task", "add", "12", "--title", "Fix x", "--file", path, ok=False)
                self.assertEqual(run.returncode, 1, run.stdout)
                self.assertIn(f"--file {path}", run.stderr)
                self.assertIn(repr(heading), run.stderr)
                self.assertIn("###", run.stderr)
        for title in ("", " ", "Fix\nx"):
            with self.subTest(title=title):
                line = self.refused("task", "add", "12", "--title", title)
                self.assertIn("--title", line)
                self.assertIn(repr(title), line)
        self.unwritten()

    def test_epc_task_add_and_edit_refuse_a_file_whose_waits_for_names_no_task_id(self) -> None:
        self.feature()
        for value, entry in (("none", "none"), ("repo#12.1", "repo#12.1"), ("", "")):
            path = self.section("fix.md", f"The x.\n\n- **Waits for**: {value}\n")
            values = (f"--file {path}", repr(entry), "#<n>.<k>", "issue #<n>", "<owner>/<repo>")
            for args in (("add", "12", "--title", "Fix x"), ("edit", "repo#12.2")):
                with self.subTest(value=value, command=args[0]):
                    line = self.refused("task", *args, "--file", path)
                    for value in values:
                        self.assertIn(value, line)
        self.unwritten()
        self.assertEqual(self.body(ISSUE), BODY)

    def test_a_feature_command_given_an_epic_names_it_as_one_and_no_retitle(self) -> None:
        self.feature()
        self.host.issue(REPO, 33, "alice", title="The epic")
        self.host.sub_issues(REPO, 33, (REPO, 12))
        for args in (("task", "add", "33", "--title", "Fix x"), ("plan", "cancel", "33")):
            with self.subTest(args=args[:2]):
                line = self.refused(*args, *(("--reason", "x") if args[0] == "plan" else ()))
                self.assertIn(f"{REPO}#33 is an epic; name one of its features", line)
                self.assertNotIn("title=", line)
        self.assertEqual(self.host.writes, [])

    def test_a_section_file_opening_with_the_tasks_own_heading_is_taken_without_it(self) -> None:
        self.feature()
        for heading in ("## #12.2 Second", "## `#12.2`"):
            with self.subTest(heading=heading):
                path = self.section("own.md", f"{heading}\n\nNew.\n")
                self.epc("task", "edit", "repo#12.2", "--file", path)
                self.assertIn(block("`#12.2` Second", "New."), self.body(ISSUE))
        for number, heading in (("3", "## owner/repo#N.1 Any"), ("4", "## Fix y")):
            with self.subTest(heading=heading):
                title = "Fix y" if number == "4" else "Fix x"
                path = self.section("own.md", f"{heading}\n\nAdded.\n")
                self.epc("task", "add", "12", "--title", title, "--file", path)
                self.assertIn(block(f"`#12.{number}` {title}", "Added."), self.body(ISSUE))
        self.host.writes.clear()
        for text, args in (
            ("## #12.2 Other\n\nNew.\n", ("edit", "repo#12.1")),
            ("## owner/lib#12.2 Second\n\nNew.\n", ("edit", "repo#12.2")),
            ("## #12.2 Second\n", ("edit", "repo#12.2")),
            ("## #12.2 Second\n\nNew.\n", ("add", "12", "--title", "Fix z")),
        ):
            with self.subTest(text=text, command=args[0]):
                line = self.refused("task", *args, "--file", self.section("own.md", text))
                self.assertIn(repr(text.splitlines()[0]), line)
        self.unwritten()

    def test_epc_task_add_refuses_a_pr_a_closed_issue_and_an_issue_whose_title_names_no_branch(
        self,
    ) -> None:
        self.feature()
        self.host.pull(REPO, 13, "alice", head="feat/x", body="- Closes #12")
        self.host.issue(REPO, 14, "alice", title="`feat/y`: a feature", state="closed")
        self.host.issue(REPO, 15, "alice", title="A plain issue")
        self.host.pull(REPO, 16, "alice", head="feat/z")
        unnamed = "`epc feature take feat/z --title <title>`"
        for item, said in (
            ("13", "`epc task add 12 --title 'Fix x'`"),
            ("16", unnamed),
            ("owner/repo#16", unnamed),
            ("14", "`gh api -X PATCH repos/owner/repo/issues/14 -f state=open`"),
            ("15", "owner/repo#15 is not a feature issue"),
            (
                "15",
                "`gh api -X PATCH repos/owner/repo/issues/15 -f title='`<type>/<slug>`: <summary>'`",
            ),
        ):
            with self.subTest(item=item):
                run = self.epc("task", "add", item, "--title", "Fix x", ok=False)
                self.assertEqual(run.returncode, 1, run.stdout)
                self.assertIn(said, run.stderr)
        self.assertEqual(self.host.writes, [])


class TaskEditTest(TaskCase):
    def test_epc_task_edit_repo_12_3_title_fix_y_rewrites_its_line_and_heading_and_file_its_sections_text(
        self,
    ) -> None:
        self.feature(
            BODY.replace(LINES, LINES + "\n- [ ] `#12.3` Fix x: Planned")
            + "\n## `#12.3` Fix x\n\nOld.\n"
        )
        run = self.epc("task", "edit", "repo#12.3", "--title", "Fix y")
        self.assertEqual(run.stdout, "owner/repo#12 task repo#12.3: edited\n")
        self.assertEqual(
            self.body(ISSUE),
            BODY.replace(LINES, LINES + "\n- [ ] `#12.3` Fix y: Planned")
            + "\n"
            + block("`#12.3` Fix y", "Old."),
        )
        self.epc("task", "edit", "repo#12.3", "--file", self.section("new.md", "New.\n\nMore.\n"))
        self.assertEqual(
            self.body(ISSUE),
            BODY.replace(LINES, LINES + "\n- [ ] `#12.3` Fix y: Planned")
            + "\n"
            + block("`#12.3` Fix y", "New.", "", "More."),
        )

    def test_epc_task_edit_in_a_workspace_of_several_repos_names_the_issue_by_its_owner_and_repo(
        self,
    ) -> None:
        self.workspace("repo", "lib")
        self.feature_issue(body=BODY, number=12)
        line = self.refused("task", "edit", "repo#12.1", "--title", "Other")
        self.assertIn("repo#12.1", line)
        self.assertIn(COMMIT, line)
        self.assertIn("`epc task add owner/repo#12 --title <title>`", line)
        path = self.section("own.md", "## owner/repo#12.2 Second\n\nNew.\n")
        self.epc("task", "edit", "repo#12.2", "--file", path)
        self.assertIn(block("`#12.2` Second", "New."), self.body(ISSUE))


class TaskBlockTest(TaskCase):
    def test_epc_task_block_repo_12_2_30_sets_its_status_blocked_by_30_and_epc_sync_leaves_it(
        self,
    ) -> None:
        self.feature()
        self.epc("feature", "start", "feat/x")
        self.epc("task", "start", "repo#12.2")
        run = self.epc("task", "block", "repo#12.2", "30")
        self.assertEqual(run.stdout, "owner/repo#12 task repo#12.2: Blocked by #30\n")
        blocked = BODY.replace("`#12.2` Second: Planned", "`#12.2` Second: Blocked by #30")
        self.assertEqual(self.body(ISSUE), blocked)
        self.epc("sync")
        self.assertEqual(self.body(ISSUE), blocked)

    def test_epc_task_block_refuses_a_checked_task_naming_its_commit_and_a_cancelled_task(
        self,
    ) -> None:
        self.feature(BODY.replace(LINES, LINES + "\n- ~~`#12.3` Third~~: Cancelled: covered"))
        line = self.refused("task", "block", "repo#12.1", "30")
        self.assertIn("repo#12.1", line)
        self.assertIn(COMMIT, line)
        self.assertIn("`epc task add 12 --title <title>`", line)
        line = self.refused("task", "block", "repo#12.3", "30")
        self.assertIn("repo#12.3", line)
        self.assertIn("Cancelled: covered", line)
        self.assertIn("`epc task add 12 --title <title>`", line)
        self.unwritten()

    def test_epc_task_block_refuses_the_tasks_own_feature_issue(self) -> None:
        self.feature()
        for item in ("12", "owner/repo#12"):
            with self.subTest(item=item):
                line = self.refused("task", "block", "repo#12.2", item)
                for value in ("owner/repo#12", "feature issue", "repo#12.2"):
                    self.assertIn(value, line)
        self.unwritten()


class TaskUnblockTest(TaskCase):
    def test_epc_task_unblock_sets_in_progress_where_the_workspace_holds_the_task_branch_else_planned(
        self,
    ) -> None:
        self.feature(BODY.replace("Second: Planned", "Second: Blocked by #30"))
        self.assertEqual(
            self.epc("task", "unblock", "repo#12.2").stdout,
            "owner/repo#12 task repo#12.2: Planned\n",
        )
        self.assertEqual(self.body(ISSUE), BODY)
        self.epc("task", "block", "repo#12.2", "30")
        git("branch", "task/feat/x/repo-12.2", cwd=self.ws / "main" / "repo")
        self.epc("task", "unblock", "repo#12.2")
        self.assertEqual(
            self.body(ISSUE),
            BODY.replace("Second: Planned", "Second: In progress"),
        )

    def test_epc_task_unblock_refuses_a_task_that_is_not_blocked(self) -> None:
        self.feature()
        line = self.refused("task", "unblock", "repo#12.2")
        self.assertIn("repo#12.2", line)
        self.assertIn("Planned", line)
        self.unwritten()


STARTED = BODY.replace("Second: Planned", "Second: In progress")


class TaskTextTest(unittest.TestCase):
    def added(
        self,
        text: str,
        title: str = "Fix x",
        section: list[str] | None = None,
        after: str | None = None,
    ) -> tuple[str, str]:
        ahead = None if after is None else layout.Task(after)
        return tasks.added(text, "owner/repo#12", "repo", 12, title, section, ahead)

    def edited(
        self, text: str, task: str, title: str | None = None, section: list[str] | None = None
    ) -> str:
        return tasks.edited(text, "owner/repo#12", layout.Task(task), "12", title, section)

    def refused(self, call: Callable[[], object]) -> str:
        """The message of the ValueError that call raises."""
        with self.assertRaises(ValueError) as raised:
            call()
        return str(raised.exception)

    def test_added_after_a_task_places_the_line_and_section_after_its_own_numbered_past_the_last(
        self,
    ) -> None:
        noted = BODY.replace(f"{COMMIT}\n", f"{COMMIT}\n  - a note on the first\n")
        self.assertEqual(
            self.added(noted, section=["Fix the x."], after="repo#12.1"),
            (
                noted.replace("first\n", "first\n- [ ] `#12.3` Fix x: Planned\n").replace(
                    "The first.\n", "The first.\n\n" + block("`#12.3` Fix x", "Fix the x.")
                ),
                "repo#12.3",
            ),
        )

    def test_added_writes_a_files_text_as_the_section_past_the_other_sections(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "fix.md"
            path.write_text("\nFix the x:\n\n- in a.\n\n```\n# a comment\n```\n\n")
            section = tasks.section_text(path, tasks.NEW_TASK)
        text, _ = self.added(BODY + "\n## Notes\n\nA note.\n", section=section)
        self.assertEqual(
            text,
            BODY.replace(LINES, LINES + "\n- [ ] `#12.3` Fix x: Planned")
            + "\n"
            + block("`#12.3` Fix x", "Fix the x:", "", "- in a.", "", "```", "# a comment", "```")
            + "\n## Notes\n\nA note.\n",
        )

    def test_added_to_a_body_without_tasks_keeps_its_final_line_end(self) -> None:
        self.assertEqual(
            self.added("- Epic: #33\n"),
            ("- Epic: #33\n\n## Tasks\n\n- [ ] `#12.1` Fix x: Planned\n", "repo#12.1"),
        )

    def test_added_numbers_past_a_section_without_its_line_and_keeps_its_text(self) -> None:
        orphan = BODY + "\n## `#12.3` Third\n\nThe third.\n"
        text, task = self.added(orphan, section=["Fix the x."])
        self.assertEqual(task, "repo#12.4")
        self.assertIn("## `#12.3` Third\n\nThe third.\n", text)

    def test_added_refuses_an_after_task_the_body_lacks(self) -> None:
        line = self.refused(lambda: self.added(BODY, after="repo#12.9"))
        self.assertIn("owner/repo#12", line)
        self.assertIn("repo#12.9", line)
        self.assertIn("repo#12.1, repo#12.2", line)

    def test_added_after_a_renamed_heading_gives_out_no_id_twice(self) -> None:
        held = BODY.replace("## Tasks", "## Tasks (this week)")
        text, task = self.added(held)
        self.assertEqual(task, "repo#12.3")
        self.assertEqual(self.added(text, title="Fourth")[1], "repo#12.4")

    def test_added_numbers_past_a_line_holding_its_name_outside_code(self) -> None:
        for line in (
            "- [ ] #12.3 Third: Planned",
            "* [ ] `#12.3` Third: Planned",
            "  - [ ] `#12.3` Third: Planned",
        ):
            with self.subTest(line=line):
                held = BODY.replace(LINES, f"{LINES}\n{line}")
                self.assertEqual(self.added(held)[1], "repo#12.4")

    def test_added_numbers_past_a_cancelled_task(self) -> None:
        lines = LINES + "\n- ~~`#12.3` Third~~: Cancelled: the second covers it"
        self.assertEqual(
            self.added(BODY.replace(LINES, lines)),
            (BODY.replace(LINES, lines + "\n- [ ] `#12.4` Fix x: Planned"), "repo#12.4"),
        )

    def test_edited_rewrites_an_in_progress_tasks_section_and_keeps_its_status_line(self) -> None:
        self.assertEqual(
            self.edited(STARTED, "repo#12.2", section=["The second, rescoped."]),
            STARTED.replace(
                "## `#12.2` Second\n\nThe second.\n",
                block("`#12.2` Second", "The second, rescoped."),
            ),
        )

    def test_edited_refuses_a_checked_task_and_a_cancelled_one(self) -> None:
        text = BODY.replace(LINES, LINES + "\n- ~~`#12.3` Third~~: Cancelled: covered")
        line = self.refused(lambda: self.edited(text, "repo#12.1", "Other"))
        self.assertIn("repo#12.1", line)
        self.assertIn(COMMIT, line)
        self.assertIn("`epc task add 12 --title <title>`", line)
        line = self.refused(lambda: self.edited(text, "repo#12.3", "Other"))
        self.assertIn("repo#12.3", line)
        self.assertIn("Cancelled: covered", line)
        self.assertIn("`epc task add 12 --title <title>`", line)

    def test_edited_names_the_section_by_its_lines_title_and_a_title_renders_the_line_planned(
        self,
    ) -> None:
        lines = LINES + "\n- [ ] `#12.3` Fix x: Planned"
        text = self.edited(
            BODY.replace(LINES, lines) + "\n## `#12.3` Fix the x\n\nOld.\n",
            "repo#12.3",
            section=["New."],
        )
        self.assertEqual(text, BODY.replace(LINES, lines) + "\n" + block("`#12.3` Fix x", "New."))
        self.assertEqual(
            self.edited(text, "repo#12.3", "Fix y"),
            BODY.replace(LINES, LINES + "\n- [ ] `#12.3` Fix y: Planned")
            + "\n"
            + block("`#12.3` Fix y", "New."),
        )

    def test_an_edit_leaves_every_other_section_and_closes_a_block_left_open(self) -> None:
        group = "<details><summary><b>Kit</b></summary>\n\n- **a.** A\n\n</details>"
        fenced = (
            "```\n## not a section\n<details><summary><b><code>#12.2</code> No</b></summary>\n```"
        )
        decisions = block("Decisions", *group.split("\n"))
        first = block("`#12.1` First", *fenced.split("\n"), "<details>", "more", "</details>")
        open_second = block("`#12.2` Second", "Old.").replace("\n\n</details>", "")
        later = "## Later\n\nA note.\n"
        head = f"- Epic: #33\n\n## Tasks\n\n{LINES}\n\n{decisions}\n{first}\n"
        closed = block("`#12.2` Second", "New.")
        for second in (open_second, closed.replace("New.", "Old.")):
            with self.subTest(second=second):
                text = f"{head}{second}\n{later}"
                self.assertEqual(
                    self.edited(text, "repo#12.2", section=["New."]), f"{head}{closed}\n{later}"
                )
                added, task = self.added(text, section=["Third."])
                lines = LINES + f"\n- [ ] `{layout.Task(task).name}` Fix x: Planned"
                self.assertEqual(
                    added,
                    f"{head}{second}\n{block(f'`{layout.Task(task).name}` Fix x', 'Third.')}\n{later}".replace(
                        LINES, lines
                    ),
                )

    def test_an_edit_and_a_cancel_take_a_block_by_its_tags_at_the_left_margin(self) -> None:
        nested = ["- a", "", "  </details>", "", "  <details>", "", "<details>", "b", "</details>"]
        later = "\nTyped under the block.\n\n## Later\n\nA note.\n"
        text, task = self.added(BODY, section=nested)
        plain = self.added(BODY, section=["New."])[0] + later
        self.assertEqual(self.edited(text + later, task, section=["New."]), plain)
        lines = plain.split("\n")
        self.assertEqual(
            body.content(lines, tasks.task_sections(lines)[layout.Task(task).name]),
            ["New.", "", "Typed under the block."],
        )
        cancelled = {
            tasks.struck(held, "owner/repo#12", layout.Task(task), "12", "Cancelled: covered")
            for held in (text + later, plain)
        }
        self.assertEqual(len(cancelled), 1, cancelled)
        cancelled_body = cancelled.pop()
        self.assertNotIn(f"<b><code>{layout.Task(task).name}</code> ", cancelled_body)
        self.assertIn(later, cancelled_body)

    def test_added_refuses_a_section_it_cannot_close_naming_what_is_open(self) -> None:
        for held, named in (
            (["</details>"], "</details>"),
            (["<details>", "more"], "</details>"),
            (["```", "code"], "fence"),
        ):
            with self.subTest(held=held), self.assertRaises(ValueError) as raised:
                self.added(BODY, section=held)
            self.assertIn("repo#12.3", str(raised.exception))
            self.assertIn(named, str(raised.exception))

    def test_with_status_of_a_blocked_task_replaces_its_blocker(self) -> None:
        self.assertEqual(
            tasks.with_status(
                BODY.replace("Second: Planned", "Second: Blocked by #30"),
                "owner/repo#12",
                layout.Task("repo#12.2"),
                "12",
                "Blocked by #31",
            ),
            BODY.replace("Second: Planned", "Second: Blocked by #31"),
        )

    def test_blocker_names_an_item_of_another_repo_by_its_owner_and_repo(self) -> None:
        issue = provider.Details(
            "owner/repo", 12, "issue", "open", "alice", "", BODY, (), "", "", False
        )
        self.assertEqual(tasks.blocker("owner/lib#4", "repo#12.2", issue), "owner/lib#4")


class TaskStartTest(TaskStartCase):
    def test_epc_task_start_repo_12_2_adds_the_worktree_of_task_feat_x_repo_12_2_and_moves_its_line_in_progress(
        self,
    ) -> None:
        feature = self.started()
        self.epc("task", "start", "repo#12.2")
        self.assertEqual(
            git("branch", "--show-current", cwd=self.checkout()), "task/feat/x/repo-12.2"
        )
        self.assertEqual(
            git("rev-parse", "HEAD", cwd=self.checkout()), git("rev-parse", "HEAD", cwd=feature)
        )
        self.assertEqual(self.body(ISSUE), STARTED)

    def test_epc_task_start_repo_12_2_feat_x_starts_a_task_while_its_feature_issue_goes_unread_warning(
        self,
    ) -> None:
        self.started()
        run = self.epc("task", "start", "repo#12.2", "feat/x", env=DOWN)
        self.assertIn("epc: cannot read owner/repo#12: ", run.stdout)
        self.assertIn(
            "; repo#12.2 goes on feat/x unchecked, its Waits for included; run `epc task start repo#12.2 feat/x` again\n",
            run.stdout,
        )
        self.assertIn("epc: cannot read the PR of feat/x: ", run.stdout)
        self.assertEqual(
            git("branch", "--show-current", cwd=self.checkout()), "task/feat/x/repo-12.2"
        )
        self.assertEqual(self.body(ISSUE), BODY)

    def test_epc_task_start_starts_a_task_while_the_prs_alone_go_unread_warning(self) -> None:
        self.started()
        self.host.deny(f"/repos/{REPO}/pulls", 503, "unavailable")
        run = self.epc("task", "start", "repo#12.2", "feat/x")
        self.assertRegex(run.stdout, r"(?m)^epc: cannot read the PR of feat/x: 503 .*unchecked")
        self.assertEqual(
            git("branch", "--show-current", cwd=self.checkout()), "task/feat/x/repo-12.2"
        )

    def test_the_epc_task_commands_refuse_a_fence_left_open_above_the_list(self) -> None:
        self.started()
        hidden = BODY.replace("## Tasks", "```make\n\n## Tasks")
        self.host.edit(REPO, 12, body=hidden)
        self.host.writes.clear()
        for args in (
            ("add", "12", "--title", "Third"),
            ("start", "repo#12.2"),
            ("finish", "repo#12.2", "-m", "feat: x"),
            ("edit", "repo#12.2", "--title", "Other"),
            ("block", "repo#12.2", "30"),
            ("unblock", "repo#12.2"),
            ("cancel", "repo#12.2", "--reason", "x"),
        ):
            with self.subTest(args[0]):
                run = self.epc("task", *args, ok=False)
                self.assertEqual(run.returncode, 1, run.stdout)
                self.assertIn('"```make"', run.stderr)
                self.assertEqual(self.body(ISSUE), hidden)
        self.no_task()
        self.unwritten()

    def test_epc_task_start_refuses_naming_the_fix_and_adds_no_worktree(self) -> None:
        self.started()

        def holding(body: str, state: str = "open") -> None:
            self.host.issue(REPO, 12, "alice", title="`feat/x`: a feature", body=body, state=state)

        def refused(body: str, *args: str, values: tuple[str, ...]) -> None:
            line = self.refused("task", "start", *args)
            for value in values:
                self.assertIn(value, line)
            self.no_task()
            self.assertEqual(self.body(ISSUE), body)

        with self.subTest("an unread feature issue"):
            run = self.epc("task", "start", "repo#12.2", ok=False, env=DOWN)
            line = self.line_of(run)
            for value in (
                "owner/repo#12",
                "`epc task start repo#12.2`",
                "`epc task start repo#12.2 <feature branch>`",
            ):
                self.assertIn(value, line)
            self.no_task()
            self.assertEqual(self.body(ISSUE), BODY)
        with self.subTest("a line off form"):
            line = "- [ ] `#12.2` Second: Planned, later"
            off = BODY.replace("- [ ] `#12.2` Second: Planned", line)
            self.host.edit(REPO, 12, body=off)
            run = self.epc("task", "start", "repo#12.2", ok=False)
            self.assertEqual(run.returncode, 1, run.stdout)
            self.assertIn(f'"{line}"', run.stderr)
            self.assertEqual(self.body(ISSUE), off)
            self.no_task()
            self.host.edit(REPO, 12, body=BODY)
        with self.subTest("a branch other than the title's"):
            refused(
                BODY,
                "repo#12.2",
                "feat/y",
                values=("owner/repo#12", "repo#12.2", "feat/x"),
            )
        with self.subTest("a task without a line"):
            refused(
                BODY,
                "repo#12.3",
                values=(
                    "owner/repo#12",
                    "repo#12.3",
                    "repo#12.1, repo#12.2",
                    "`epc task add 12 --title <title>`",
                ),
            )
        lines = BODY.replace(
            LINES,
            LINES + "\n- ~~`#12.3` Third~~: Cancelled: covered\n"
            "- [ ] `#12.4` Fourth: Blocked by #30",
        )
        holding(lines)
        with self.subTest("a checked task"):
            refused(
                lines,
                "repo#12.1",
                values=("repo#12.1", COMMIT, "`epc task add 12 --title <title>`"),
            )
        with self.subTest("a cancelled task"):
            refused(
                lines,
                "repo#12.3",
                values=("repo#12.3", "Cancelled: covered", "`epc task add 12 --title <title>`"),
            )
        with self.subTest("a blocked task"):
            refused(
                lines,
                "repo#12.4",
                values=("Blocked by #30", "`epc task unblock repo#12.4`"),
            )
        holding(BODY, state="closed")
        with self.subTest("a closed feature issue"):
            run = self.epc("task", "start", "repo#12.2", ok=False)
            self.assertEqual(run.returncode, 1, run.stdout)
            self.assertIn("`gh api -X PATCH repos/owner/repo/issues/12 -f state=open`", run.stderr)
            self.no_task()
        self.unwritten()

    def test_epc_task_start_refuses_a_missing_feature_worktree_naming_epc_feature_start_12(
        self,
    ) -> None:
        self.feature()
        line = self.refused("task", "start", "repo#12.2")
        self.assertIn(str(self.ws / "feat/x" / "repo"), line)
        self.assertIn("`epc feature start 12`", line)
        git("switch", "-q", "-c", "feat/x", cwd=self.ws / "main" / "repo")
        line = self.refused("task", "start", "repo#12.2")
        self.assertIn(str(self.ws / "feat/x" / "repo"), line)
        self.assertIn("`epc feature start 12`", line)
        self.no_task()
        self.unwritten()

    def test_epc_task_start_refuses_a_detached_feature_worktree_and_one_off_its_branch(
        self,
    ) -> None:
        feature = self.started()
        git("switch", "-q", "--detach", cwd=feature)
        line = self.refused("task", "start", "repo#12.2")
        self.assertIn("detached", line)
        self.assertIn(f"`git -C {feature} switch feat/x`", line)
        git("switch", "-q", "-c", "feat/other", cwd=feature)
        line = self.refused("task", "start", "repo#12.2")
        self.assertIn("feat/other", line)
        self.assertIn(f"`git -C {feature} switch feat/x`", line)
        self.no_task()
        self.unwritten()

    def test_epc_task_start_cuts_the_task_from_the_branch_head_where_the_feature_worktree_holds_uncommitted_changes(
        self,
    ) -> None:
        feature = self.started()
        (feature / "loose.txt").write_text("loose\n")
        self.epc("task", "start", "repo#12.2")
        self.assertEqual(
            git("rev-parse", "HEAD", cwd=self.checkout()), git("rev-parse", "feat/x", cwd=feature)
        )
        self.assertFalse((self.checkout() / "loose.txt").exists())
        self.assertTrue((feature / "loose.txt").exists())

    def test_epc_task_start_of_a_started_task_writes_its_line_and_adds_no_second_worktree(
        self,
    ) -> None:
        self.started()
        self.epc("task", "start", "repo#12.2")
        self.host.issue(REPO, 12, "alice", title="`feat/x`: a feature", body=BODY)
        run = self.epc("task", "start", "repo#12.2")
        self.assertIn(f"epc: {self.checkout()} is already on task/feat/x/repo-12.2\n", run.stdout)
        self.assertEqual(self.body(ISSUE), STARTED)
        listed = git("worktree", "list", "--porcelain", cwd=self.ws / "main" / "repo")
        self.assertEqual(listed.count("branch refs/heads/task/feat/x/repo-12.2"), 1)

    def test_epc_task_start_of_a_task_branch_without_a_folder_adds_its_folder_back(
        self,
    ) -> None:
        self.started()
        self.epc("task", "start", "repo#12.2")
        self.commit(self.checkout(), "wip")
        head = git("rev-parse", "HEAD", cwd=self.checkout())
        git("worktree", "remove", str(self.checkout()), cwd=self.ws / "main" / "repo")
        self.epc("task", "start", "repo#12.2")
        self.assertEqual(git("rev-parse", "HEAD", cwd=self.checkout()), head)
        self.assertEqual(
            git("branch", "--show-current", cwd=self.checkout()), "task/feat/x/repo-12.2"
        )

    def test_epc_task_start_refuses_a_task_worktree_whose_folder_is_gone_keeping_its_record(
        self,
    ) -> None:
        self.started()
        self.epc("task", "start", "repo#12.2")
        primary, checkout = self.ws / "main" / "repo", self.checkout()
        moved = self.ws / "elsewhere"
        checkout.rename(moved)
        records = git("worktree", "list", "--porcelain", cwd=primary)
        commands = (
            f"git -C {primary} worktree repair",
            f"git -C {primary} worktree remove {checkout}",
        )
        view = self.epc("task", "view", "repo#12.2").stdout
        for said in (
            self.epc("task", "start", "repo#12.2", ok=False).stderr,
            self.epc("task", "finish", "repo#12.2", "-m", "feat: x", ok=False).stderr,
            next(line for line in view.splitlines() if line.startswith("worktree: none; ")),
        ):
            for command in commands:
                self.assertIn(command, said)
        self.assertEqual(git("worktree", "list", "--porcelain", cwd=primary), records)
        git("worktree", "repair", moved, cwd=primary)
        self.assertEqual(git("branch", "--show-current", cwd=moved), "task/feat/x/repo-12.2")

    def test_epc_task_start_adds_back_a_deleted_task_folder_of_two_repos_its_peer_included(
        self,
    ) -> None:
        self.workspace("repo", "lib")
        self.feature_issue(body=BODY, number=12)
        self.epc("feature", "start", "feat/x", "--repo", "repo")
        self.epc("task", "start", "repo#12.2")
        peer = self.checkout().parent / "lib"
        self.assertTrue((peer / ".git").exists())
        shutil.rmtree(self.ws / ".tasks")
        git("worktree", "remove", str(self.checkout()), cwd=self.ws / "main" / "repo")
        self.epc("task", "start", "repo#12.2")
        self.assertEqual(
            git("branch", "--show-current", cwd=self.checkout()), "task/feat/x/repo-12.2"
        )
        self.assertEqual(
            git("rev-parse", "HEAD", cwd=peer),
            git("rev-parse", "HEAD", cwd=self.ws / "feat/x" / "lib"),
        )
        listed = git("worktree", "list", "--porcelain", cwd=self.ws / "main" / "lib")
        self.assertEqual(listed.count(f"worktree {peer.resolve()}"), 1)


OWNED = BODY.replace("- Epic: #33\n", "- Epic: #33\n- Owner: `other[bot]`\n")
MINE = OWNED.replace("other[bot]", NAME)


def owned_elsewhere(case: TaskCase, line: str) -> None:
    for value in ("other[bot]", "`epc feature take feat/x`"):
        case.assertIn(value, line)


class TaskTakeTest(TaskStartCase):
    def setUp(self) -> None:
        super().setUp()
        self.host.app(installed=True)
        orchestrator(self.ws)

    def start(
        self, *args: str, ok: bool = True, app: bool = True
    ) -> subprocess.CompletedProcess[str]:
        return self.epc("task", "start", *args, ok=ok, env=self.host.app_env() if app else None)

    def held(self, body: str) -> Path:
        feature = self.started()
        self.host.issue(REPO, 12, "alice", title="`feat/x`: a feature", body=body)
        return feature

    def test_a_workspace_naming_the_repo_otherwise_shares_its_tasks_and_refuses_a_started_one(
        self,
    ) -> None:
        self.held(MINE)
        self.start("repo#12.2")
        self.second_workspace()
        orchestrator(self.ws)
        self.assertIn(
            "- [ ] `#12.2` Second: In progress", self.epc("task", "view", "kit#12.2").stdout
        )
        self.assertEqual(self.epc("task", "add", "12", "--title", "Third").stdout, "kit#12.3\n")
        run = self.start("kit#12.2", ok=False)
        self.assertEqual(run.returncode, 1)
        self.assertIn("`epc task start kit#12.2 --take`", run.stderr)

    def test_epc_task_start_refuses_a_feature_whose_owner_line_names_another_bot_naming_epc_feature_start_branch_take_adding_no_worktree(
        self,
    ) -> None:
        self.held(OWNED)
        run = self.start("repo#12.2", ok=False)
        owned_elsewhere(self, self.line_of(run))
        self.no_task()
        self.assertEqual(self.body(ISSUE), OWNED)

    def test_epc_task_start_of_a_feature_another_bot_takes_mid_write_prints_the_owner_refusal_alone(
        self,
    ) -> None:
        self.held(MINE)
        self.host.between(ISSUE, lambda: self.host.edit(REPO, 12, editor="other[bot]", body=OWNED))
        run = self.start("repo#12.2", ok=False)
        owned_elsewhere(self, self.line_of(run))
        self.assertEqual(self.body(ISSUE), OWNED)

    def test_epc_task_start_stopped_by_another_bots_take_prints_its_failed_setup_before_the_refusal(
        self,
    ) -> None:
        self.held(MINE)
        config = json.loads((self.ws / "epicycle.json").read_text())
        config["repos"]["repo"]["checkout"] = {"setup": "exit 3"}
        (self.ws / "epicycle.json").write_text(json.dumps(config))
        self.host.between(ISSUE, lambda: self.host.edit(REPO, 12, editor="other[bot]", body=OWNED))
        run = self.start("repo#12.2", ok=False)
        self.assertEqual(run.returncode, 1, run.stderr)
        owned_elsewhere(self, run.stderr.splitlines()[-1])
        self.assertIn(f"epc: checkout.setup exited 3 in {self.checkout()}: exit 3; ", run.stdout)

    def test_epc_task_add_on_a_feature_another_bot_owns_prints_the_owner_refusal_alone(
        self,
    ) -> None:
        self.held(OWNED)
        run = self.epc("task", "add", "12", "--title", "Fix x", ok=False, env=self.host.app_env())
        owned_elsewhere(self, self.line_of(run))
        self.unwritten()

    def test_epc_task_start_take_refuses_a_feature_whose_owner_line_names_another_bot(self) -> None:
        self.held(OWNED.replace("Second: Planned", "Second: In progress"))
        run = self.start("repo#12.2", "--take", ok=False)
        owned_elsewhere(self, self.line_of(run))
        self.no_task()

    def test_epc_task_start_starts_a_task_of_a_feature_whose_owner_line_names_the_workspace(
        self,
    ) -> None:
        owned = OWNED.replace("other[bot]", f"Agents[bot]/{ID.upper()}")
        self.held(owned)
        self.start("repo#12.2")
        self.assertEqual(
            git("branch", "--show-current", cwd=self.checkout()), "task/feat/x/repo-12.2"
        )
        self.assertEqual(
            self.body(ISSUE),
            owned.replace("Second: Planned", "Second: In progress"),
        )

    def test_epc_task_start_without_an_app_starts_a_task_whose_features_owner_line_names_a_bot(
        self,
    ) -> None:
        self.held(OWNED)
        self.start("repo#12.2", app=False)
        self.assertEqual(
            git("branch", "--show-current", cwd=self.checkout()), "task/feat/x/repo-12.2"
        )
        self.assertEqual(
            self.body(ISSUE),
            OWNED.replace("Second: Planned", "Second: In progress"),
        )

    def test_epc_task_start_take_refuses_a_task_whose_line_is_checked(self) -> None:
        self.held(MINE)
        run = self.start("repo#12.1", "--take", ok=False)
        line = self.line_of(run)
        for value in ("repo#12.1", COMMIT, "`epc task add 12 --title <title>`"):
            self.assertIn(value, line)
        self.no_task()

    def test_epc_task_start_refuses_a_task_in_progress_whose_task_branch_the_workspace_lacks_naming_take(
        self,
    ) -> None:
        self.held(MINE.replace("Second: Planned", "Second: In progress"))
        run = self.start("repo#12.2", ok=False)
        line = self.line_of(run)
        for value in ("In progress", "feat/x", "`epc task start repo#12.2 --take`"):
            self.assertIn(value, line)
        self.no_task()
        self.unwritten()

    def test_epc_task_start_without_an_app_starts_a_task_in_progress_whose_task_branch_the_workspace_lacks(
        self,
    ) -> None:
        self.held(STARTED)
        self.start("repo#12.2", app=False)
        self.assertEqual(
            git("branch", "--show-current", cwd=self.checkout()), "task/feat/x/repo-12.2"
        )
        self.assertEqual(self.body(ISSUE), STARTED)

    def test_epc_task_start_warns_where_the_agents_bot_goes_unread_and_starts_the_task(
        self,
    ) -> None:
        self.held(OWNED)
        del self.host.answers["/app"]
        run = self.start("repo#12.2")
        self.assertRegex(
            run.stdout,
            r"(?m)^epc: cannot read the agents' login: .*; repo#12\.2 goes on feat/x, its "
            r"Owner line unchecked$",
        )
        self.assertEqual(
            git("branch", "--show-current", cwd=self.checkout()), "task/feat/x/repo-12.2"
        )

    def test_epc_task_start_take_starts_a_task_in_progress_elsewhere_from_the_feature_branchs_head_keeping_its_line(
        self,
    ) -> None:
        body = MINE.replace("Second: Planned", "Second: In progress")
        feature = self.held(body)
        head = self.commit(feature, "feat: earlier work")
        self.start("repo#12.2", "--take")
        self.assertEqual(
            git("branch", "--show-current", cwd=self.checkout()), "task/feat/x/repo-12.2"
        )
        self.assertEqual(git("rev-parse", "HEAD", cwd=self.checkout()), head)
        self.assertEqual(self.body(ISSUE), body)
        self.unwritten()

    def test_epc_task_start_resumes_a_task_in_progress_whose_task_branch_the_workspace_holds(
        self,
    ) -> None:
        self.held(MINE)
        self.start("repo#12.2")
        head = self.commit(self.checkout(), "wip")
        git("worktree", "remove", str(self.checkout()), cwd=self.ws / "main" / "repo")
        self.start("repo#12.2")
        self.assertEqual(git("rev-parse", "HEAD", cwd=self.checkout()), head)
        self.assertIn("Second: In progress", self.body(ISSUE))

    def taken(self, off_branch: bool) -> tuple[str, str]:
        """Returns (its task branch's start, its head)."""
        feature = self.held(MINE.replace("Second: Planned", "Second: In progress"))
        start = git("rev-parse", "feat/x", cwd=feature)
        reviewed = (
            git("commit-tree", "-p", start, "-m", "off", f"{start}^{{tree}}", cwd=feature)
            if off_branch
            else "ab" * 20
        )
        rounds = [
            {
                "ranges": [{"repo": REPO, "from": start, "to": reviewed}],
                "findings": [{"kind": "defect", "size": "md", "own": 1, "at": "lib/x.py:3"}],
            }
        ]
        self.host.comment(
            REPO,
            12,
            "alice",
            f"<!-- epc-review {json.dumps({'review': '#12.2', 'rounds': rounds})}"
            " -->\n### Task review of #12.2\n\nRound 1, "
            f"`{start[:12]}..{reviewed[:12]}`:\n\n1. **defect** lib/x.py:3 (md's "
            "finding 1)\n\n   ```\n   Claim: x breaks.\n   ```\n",
            "2026-01-01T00:00:00Z",
        )
        self.start("repo#12.2", "--take")
        return start, self.commit(self.checkout(), "wip")

    def test_epc_task_view_of_a_task_taken_after_a_recorded_round_gives_a_range_starting_at_the_task_branchs_start(
        self,
    ) -> None:
        start, head = self.taken(off_branch=False)
        run = self.epc("task", "view", "repo#12.2", env=self.host.app_env())
        self.assertIn(f"range: {start[:12]}..{head[:12]}", run.stdout.splitlines())

    def test_epc_task_view_of_a_task_whose_recorded_head_lies_off_its_branch_gives_a_range_starting_at_the_task_branchs_start(
        self,
    ) -> None:
        start, head = self.taken(off_branch=True)
        run = self.epc("task", "view", "repo#12.2", env=self.host.app_env())
        self.assertIn(f"range: {start[:12]}..{head[:12]}", run.stdout.splitlines())


class TaskFinishTest(TaskStartCase):
    def test_epc_task_finish_adds_one_commit_with_its_task_trailer_checks_its_line_and_removes_its_folder(
        self,
    ) -> None:
        feature = self.started()
        self.epc("task", "start", "repo#12.2")
        self.commit(self.checkout(), "wip")
        self.epc("task", "finish", "repo#12.2", "-m", "feat: x")
        self.assertEqual(git("log", "-1", "--format=%B", cwd=feature), "feat: x\n\nTask: #12.2")
        commit = git("rev-parse", "HEAD", cwd=feature)[:12]
        self.assertEqual(
            self.body(ISSUE),
            BODY.replace("- [ ] `#12.2` Second: Planned", f"- [x] `#12.2` Second: {commit}"),
        )
        self.assertFalse((self.ws / ".tasks").exists())

    def test_epc_task_finish_of_a_task_ticked_by_hand_writes_its_commit(self) -> None:
        feature = self.committed_task()
        self.host.edit(REPO, 12, body=self.body(ISSUE).replace("- [ ]", "- [x]"))
        self.epc("task", "finish", "repo#12.2", "-m", "feat: x")
        commit = git("rev-parse", "HEAD", cwd=feature)[:12]
        self.assertIn(f"- [x] `#12.2` Second: {commit}", self.body(ISSUE))

    def test_a_task_committed_in_one_workspace_counts_as_finished_in_one_naming_the_folder_otherwise(
        self,
    ) -> None:
        feature = self.committed_task()
        self.epc("task", "finish", "repo#12.2", "-m", "feat: x")
        commit = git("rev-parse", "HEAD", cwd=feature)[:12]
        self.host.edit(REPO, 12, body=BODY)
        self.second_workspace()
        self.epc("feature", "take", "feat/x")
        self.epc("task", "finish", "kit#12.2", "-m", "feat: x")
        self.assertIn(f"- [x] `#12.2` Second: {commit}", self.body(ISSUE))

    def committed_task(self) -> Path:
        feature = self.started()
        self.epc("task", "start", "repo#12.2")
        self.commit(self.checkout(), "wip")
        return feature

    def test_epc_task_finish_refuses_a_fence_left_open_while_it_runs(self) -> None:
        feature = self.committed_task()
        head = git("rev-parse", "HEAD", cwd=feature)
        hidden = STARTED.replace("## Tasks", "```make\n\n## Tasks")
        self.host.after_read(
            f"/repos/{REPO}/issues/12", lambda: self.host.edit(REPO, 12, body=hidden)
        )
        self.host.writes.clear()
        run = self.epc("task", "finish", "repo#12.2", "-m", "feat: x", ok=False)
        self.assertEqual(run.returncode, 1, run.stdout)
        self.assertIn('"```make"', run.stderr)
        self.assertEqual(git("rev-parse", "HEAD", cwd=feature), head)
        self.assertEqual(self.body(ISSUE), hidden)
        self.unwritten()

    def test_epc_task_finish_refuses_naming_the_fix_and_commits_nothing(self) -> None:
        feature = self.committed_task()
        head, remote, writes = (
            git("rev-parse", "HEAD", cwd=feature),
            git("ls-remote", "origin", cwd=feature),
            len(self.host.writes),
        )

        def holding(title: str = "`feat/x`: a feature", state: str = "open") -> None:
            self.host.issue(REPO, 12, "alice", title=title, body=STARTED, state=state)

        def unfinished() -> None:
            self.assertEqual(git("rev-parse", "HEAD", cwd=feature), head)
            self.assertEqual(git("ls-remote", "origin", cwd=feature), remote)
            self.assertTrue((self.checkout() / ".git").exists())
            self.assertEqual(self.host.writes[writes:], [])
            self.assertIn("[ ] `#12.2`", self.body(ISSUE))

        with self.subTest("a message holding the Task trailer"):
            line = self.refused("task", "finish", "repo#12.2", "-m", "feat: x\n\nTask: #12.2")
            self.assertIn("`Task: #12.2`", line)
            self.assertIn("`epc task finish repo#12.2 -m 'feat: x'`", line)
            line = self.refused(
                "task",
                "finish",
                "repo#12.2",
                "feat/x",
                "-m",
                "feat: x\n\nWhy.\n\nTask: #12.2\nRefs: #9",
            )
            self.assertIn("`Task: #12.2`", line)
            self.assertIn("`epc task finish repo#12.2 feat/x -m <the message without it>`", line)
            unfinished()
        holding(title="`feat/y`: a feature")
        with self.subTest("a branch other than the title's"):
            line = self.refused("task", "finish", "repo#12.2", "feat/x", "-m", "feat: x")
            self.assertIn("owner/repo#12", line)
            self.assertIn("repo#12.2", line)
            self.assertIn("feat/y", line)
            line = self.refused("task", "finish", "repo#12.2", "-m", "feat: x")
            self.assertIn("feat/y", line)
            self.assertIn("`epc task start repo#12.2`", line)
            unfinished()
        holding(state="closed")
        with self.subTest("a closed feature issue"):
            run = self.epc("task", "finish", "repo#12.2", "-m", "feat: x", ok=False)
            self.assertEqual(run.returncode, 1, run.stdout)
            self.assertIn("`gh api -X PATCH repos/owner/repo/issues/12 -f state=open`", run.stderr)
            unfinished()
        holding()
        self.host.pull(REPO, 40, "alice", head="feat/x")
        with self.subTest("a ready PR"):
            line = self.refused("task", "finish", "repo#12.2", "-m", "feat: x")
            self.assertIn("owner/repo#40", line)
            self.assertIn("`epc pr draft 40`", line)
            self.assertIn("`epc task finish repo#12.2 feat/x -m <message>`", line)
            unfinished()

    def test_epc_task_finish_of_a_finished_task_redoes_its_steps_on_a_feature_whose_pr_is_ready(
        self,
    ) -> None:
        feature = self.committed_task()
        self.host.refuse(ISSUE)
        self.epc("task", "finish", "repo#12.2", "-m", "feat: x", ok=False)
        self.host.refuse(ISSUE, None)
        self.host.pull(REPO, 40, "alice", head="feat/x")
        self.assertIn(
            "epc: task repo#12.2 is on feat/x as ", self.epc("task", "finish", "repo#12.2").stdout
        )
        self.assertEqual(git("log", "-1", "--format=%B", cwd=feature), "feat: x\n\nTask: #12.2")

    def test_epc_task_finish_pushes_nothing_while_the_host_leaves_the_feature_unread(
        self,
    ) -> None:
        feature = self.committed_task()
        self.host.app(installed=True)
        orchestrator(self.ws)
        pulls = f"/repos/{REPO}/pulls"
        listed = f"{pulls}?state=open&head=owner%3Afeat%2Fx&per_page=100"
        comments = f"{ISSUE}/comments"
        limited = {"Retry-After": "3600"}
        answers = {
            "PRs 429": lambda: self.host.deny(pulls, 429, "limited", headers=limited),
            "PRs 503": lambda: self.host.deny(pulls, 503, "unavailable"),
            "all 503": self.host.down,
        }

        def issue(body: str) -> None:
            self.host.issue(REPO, 12, "alice", title="`feat/x`: a feature", body=body)

        def held(status: str) -> str:
            return STARTED.replace("Second: In progress", f"Second: {status}")

        def passing() -> None:
            issue(STARTED)
            self.host.pull(REPO, 40, "alice", head="feat/x", state="closed")

        # (the state the host is in, which epc cannot read; the run's environment)
        states: dict[str, tuple[Callable[[], object], dict[str, str]]] = {
            "a blocked task": (lambda: issue(held("Blocked by #900")), {}),
            "a cancelled task": (lambda: issue(held("Cancelled: dropped")), {}),
            "another orchestrator's": (
                lambda: issue(f"- Owner: `other[bot]`\n{STARTED}"),
                self.host.app_env(),
            ),
            "a ready PR": (
                lambda: (issue(STARTED), self.host.pull(REPO, 40, "alice", head="feat/x")),
                {},
            ),
            "a merged PR": (
                lambda: self.host.pull(REPO, 40, "alice", head="feat/x", merged=True),
                {},
            ),
        }
        rows = [(state, answer, answers[answer]) for state in states for answer in answers]
        # Reads that come after the feature's own, in a state the finish passes.
        rows += [
            ("the open PRs", "503", lambda: self.host.deny(listed, 503, "unavailable")),
            ("the review's record", "503", lambda: self.host.deny(comments, 503, "unavailable")),
            (
                "the review's issue",
                "503",
                lambda: self.host.deny(ISSUE, 503, "unavailable", after=1),
            ),
            ("the line at the turn", "503", lambda: self.host.deny(ISSUE, 503, "x", after=2)),
        ]
        origin = git("ls-remote", "origin", cwd=feature)
        head, work = (git("rev-parse", "HEAD", cwd=at) for at in (feature, self.checkout()))
        for state, answer, unread in rows:
            with self.subTest(state=state, answer=answer):
                setup, env = states.get(state, (passing, {}))
                setup()
                body, writes = self.body(ISSUE), len(self.host.writes)
                unread()
                run = self.epc("task", "finish", "repo#12.2", "-m", "feat: x", ok=False, env=env)
                for path in (pulls, listed, comments, ISSUE):
                    self.host.deny(path, None)
                self.host.down(False)
                self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
                # Each read but the line's at the turn refuses ahead of any git change.
                if state != "the line at the turn":
                    self.assertNotIn("git -C", run.stdout)
                self.assertRegex(
                    run.stderr, r"`epc task finish repo#12\.2 (feat/x )?-m <message>` again"
                )
                self.assertEqual(git("ls-remote", "origin", cwd=feature), origin)
                self.assertEqual(git("rev-parse", "HEAD", cwd=feature), head)
                self.assertEqual(git("rev-parse", "HEAD", cwd=self.checkout()), work)
                self.assertEqual(
                    git("branch", "--show-current", cwd=self.checkout()), "task/feat/x/repo-12.2"
                )
                # A token's mint is the only write.
                written = [
                    path for path, _ in self.host.writes[writes:] if not path.startswith("/app/")
                ]
                self.assertEqual((self.body(ISSUE), written), (body, []))

    def test_a_finish_whose_prs_go_unread_once_it_has_the_check_turn_pushes_nothing(
        self,
    ) -> None:
        feature = self.committed_task()
        data = json.loads((self.ws / "epicycle.json").read_text())
        data["repos"]["repo"]["check"] = "true"
        (self.ws / "epicycle.json").write_text(json.dumps(data))
        origin = git("ls-remote", "origin", cwd=feature)
        work = git("rev-parse", "HEAD", cwd=self.checkout())
        # Three reads of the PRs come before the turn.
        self.host.deny(f"/repos/{REPO}/pulls", 503, "unavailable", after=3)
        run = self.epc("task", "finish", "repo#12.2", "-m", "feat: x", ok=False)
        self.assertEqual(run.returncode, 1, run.stdout)
        self.assertIn("cannot read the PR of feat/x: ", run.stderr)
        self.assertIn("`epc task finish repo#12.2 feat/x -m <message>` again", run.stderr)
        self.assertEqual(git("ls-remote", "origin", cwd=feature), origin)
        self.assertEqual(git("rev-parse", "HEAD", cwd=self.checkout()), work)

    def test_epc_task_finish_refuses_a_blocked_task_naming_epc_task_unblock_and_a_cancelled_task(
        self,
    ) -> None:
        self.started(
            BODY.replace(
                LINES,
                LINES + "\n- ~~`#12.3` Third~~: Cancelled: covered\n"
                "- [ ] `#12.4` Fourth: Blocked by #30",
            )
        )
        line = self.refused("task", "finish", "repo#12.4", "feat/x", "-m", "feat: x")
        self.assertIn("Blocked by #30", line)
        self.assertIn("`epc task unblock repo#12.4`", line)
        line = self.refused("task", "finish", "repo#12.3", "feat/x", "-m", "feat: x")
        self.assertIn("repo#12.3", line)
        self.assertIn("Cancelled: covered", line)
        self.assertIn("`epc task add 12 --title <title>`", line)
        self.unwritten()

    def test_epc_task_finish_of_a_numbered_task_without_its_folder_names_epc_task_start(
        self,
    ) -> None:
        self.started()
        line = self.refused("task", "finish", "repo#12.2", "-m", "feat: x")
        self.assertIn("no worktree", line)
        self.assertIn("feat/x", line)
        self.assertIn("`epc task start repo#12.2`", line)
        run = self.epc("task", "finish", "repo#12.2", "-m", "feat: x", ok=False, env=DOWN)
        line = self.line_of(run)
        for value in (
            "cannot read owner/repo#12",
            "`epc task finish repo#12.2 -m <message>` again",
        ):
            self.assertIn(value, line)


CANCELLED = BODY.replace(
    "- [ ] `#12.2` Second: Planned", "- ~~`#12.2` Second~~: Cancelled: covered by repo#12.3"
).replace("\n## `#12.2` Second\n\nThe second.\n", "")


class TaskCancelTest(TaskStartCase):
    def cancelled(self) -> Path:
        self.started()
        self.epc("task", "start", "repo#12.2")
        self.commit(self.checkout(), "wip")
        return self.checkout()

    def cancel(
        self, *args: str, ok: bool = True, env: dict[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        return self.epc("task", "cancel", *args, ok=ok, env=env)

    def kept(self) -> None:
        self.assertTrue((self.checkout() / ".git").exists())
        self.assertIn(
            "task/feat/x/repo-12.2",
            git("branch", "--list", "task/*", cwd=self.ws / "main" / "repo"),
        )

    def test_epc_task_cancel_repo_12_2_reason_covered_by_repo_12_3_removes_its_worktree_and_branch_and_writes_its_struck_line(
        self,
    ) -> None:
        self.cancelled()
        run = self.cancel("repo#12.2", "--reason", "covered by repo#12.3")
        self.no_task()
        self.assertEqual(self.body(ISSUE), CANCELLED)
        self.assertIn("- ~~`#12.2` Second~~: Cancelled: covered by repo#12.3\n", self.body(ISSUE))
        self.assertTrue(
            run.stdout.endswith("owner/repo#12 task repo#12.2: Cancelled: covered by repo#12.3\n"),
            run.stdout,
        )

    def test_epc_task_cancel_of_a_features_only_task_leaves_its_branch_and_issue(self) -> None:
        self.feature(BODY.replace(f"- [x] `#12.1` First: {COMMIT}\n", ""))
        self.epc("feature", "start", "feat/x")
        self.epc("task", "start", "repo#12.2")
        self.cancel("repo#12.2", "--reason", "x")
        self.no_task()
        self.assertTrue((self.ws / "feat/x" / "repo" / ".git").exists())
        self.assertEqual(self.host.issues[REPO][12]["state"], "open")

    def test_epc_task_cancel_of_a_planned_task_writes_its_line_alone(self) -> None:
        self.started()
        run = self.cancel("repo#12.2", "--reason", "covered by repo#12.3")
        self.assertEqual(self.body(ISSUE), CANCELLED)
        self.assertEqual(
            run.stdout, "owner/repo#12 task repo#12.2: Cancelled: covered by repo#12.3\n"
        )
        self.assertEqual(sorted({path for path, _ in self.host.writes}), [ISSUE])
        self.assertTrue((self.ws / "feat/x" / "repo" / ".git").exists())

    def test_epc_task_cancel_strikes_a_planned_task_of_an_open_issue_whose_pr_merged(self) -> None:
        self.started()
        sha = git("rev-parse", "feat/x", cwd=self.ws / "main" / "repo")
        self.host.pull(REPO, 13, "alice", head="feat/x", merged=True, sha=sha)
        self.cancel("repo#12.2", "--reason", "covered by repo#12.3")
        self.assertEqual(self.body(ISSUE), CANCELLED)

    def test_epc_task_cancel_after_the_merge_keeps_another_orchestrators_task(self) -> None:
        checkout = self.cancelled()
        sha = git("rev-parse", "feat/x", cwd=self.ws / "main" / "repo")
        self.host.pull(REPO, 13, "alice", head="feat/x", merged=True, sha=sha)
        owned = self.body(ISSUE).replace("- Epic: #33\n", "- Epic: #33\n- Owner: `other[bot]`\n")
        self.host.edit(REPO, 12, body=owned)
        self.host.app(installed=True)
        run = self.cancel("repo#12.2", "--reason", "x", ok=False, env=self.host.app_env())
        self.assertIn("other[bot]", self.line_of(run))
        self.assertTrue((checkout / ".git").exists())

    def test_epc_task_cancel_drops_the_tasks_uncommitted_and_committed_work_printing_its_head(
        self,
    ) -> None:
        checkout = self.cancelled()
        head = git("rev-parse", "HEAD", cwd=checkout)
        (checkout / "draft.txt").write_text("draft\n")
        run = self.cancel("repo#12.2", "--reason", "covered by repo#12.3")
        self.assertIn(f"epc: dropping task/feat/x/repo-12.2 of repo at {head}\n", run.stdout)
        self.no_task()
        self.assertEqual(git("cat-file", "-t", head, cwd=self.ws / "main" / "repo"), "commit")

    def test_epc_task_cancel_keeps_the_record_of_another_worktree_moved_with_mv(self) -> None:
        self.cancelled()
        primary, moved = self.ws / "main" / "repo", self.ws / "elsewhere"
        self.start_unissued("feat/y")
        (self.ws / "feat/y" / "repo").rename(moved)
        self.cancel("repo#12.2", "--reason", "x")
        self.no_task()
        git("worktree", "repair", str(moved), cwd=primary)
        self.assertEqual(git("branch", "--show-current", cwd=moved), "feat/y")

    def test_epc_task_cancel_refuses_a_task_folder_whose_peer_holds_changes_removing_nothing(
        self,
    ) -> None:
        self.workspace("repo", "lib")
        self.feature_issue(body=BODY, number=12)
        self.epc("feature", "start", "feat/x", "--repo", "repo")
        self.epc("task", "start", "repo#12.2")
        peer = self.checkout().parent / "lib"
        (peer / "draft.txt").write_text("draft\n")
        line = self.refused("task", "cancel", "repo#12.2", "--reason", "x")
        self.assertIn(str(peer), line)
        self.assertIn("draft.txt", line)
        self.kept()
        self.assertTrue((peer / "draft.txt").exists())
        self.assertEqual(self.body(ISSUE), STARTED)

    def cancellable(self) -> list[tuple[tuple[str, ...], Path]]:
        """(each cancel command, the task worktree it drops first), in repo and lib,
        with task 12.2 started and a merge into feat/x stopped on a conflict."""
        self.workspace("repo", "lib")
        self.feature_issue(body=BODY, number=12)
        self.epc("feature", "start", "feat/x", "--repo", "repo")
        self.epc("task", "start", "repo#12.2")
        self.commit(self.ws / "feat/x" / "repo", "feat: x")
        source = self.ws / ".remotes" / "repo-source"
        self.commit(source, "fix: main")
        git("push", "-q", str(self.ws / ".remotes" / "repo.git"), "main", cwd=source)
        self.epc("feature", "merge", "feat/x", "--repo", "repo", ok=False)
        task, merge = self.checkout(), self.ws / ".tasks" / "feat/x" / "merge" / "repo"
        self.assertTrue(merge.is_dir())
        self.host.writes.clear()
        return [
            (("task", "cancel", "repo#12.2", "--reason", "x"), task),
            (("plan", "cancel", "repo#12", "--reason", "x"), task),
            (("feature", "merge", "--abort", "feat/x"), merge),
        ]

    def state(self) -> object:
        """What a refused cancel leaves as it was."""
        return (
            sorted(str(path) for path in self.ws.glob(".tasks/feat/x/*/*")),
            sorted(str(path) for path in self.ws.glob("feat/x/*")),
            [
                git("for-each-ref", "refs/heads", cwd=self.ws / "main" / repo)
                for repo in ("repo", "lib")
            ],
            self.body(ISSUE),
            self.host.issues[REPO][12]["state"],
            list(self.host.writes),
        )

    def refused_cancel(self, command: tuple[str, ...], *said: str) -> None:
        before = self.state()
        run = self.epc(*command, ok=False)
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        for part in said:
            self.assertIn(part, run.stderr)
        self.assertEqual(self.state(), before)

    def test_each_cancel_keeps_a_peer_that_holds_a_commit_or_has_a_branch_checked_out(
        self,
    ) -> None:
        commands = self.cancellable()
        heads = {}
        for checkout in dict.fromkeys(checkout for _, checkout in commands):
            peer = checkout.parent / "lib"
            heads[peer] = self.commit(peer, "wip")
        for command, checkout in commands:
            peer = checkout.parent / "lib"
            with self.subTest(command[:2]):
                self.refused_cancel(command, str(peer), f"git -C {peer} branch <name>")
                self.assertEqual(git("rev-parse", "HEAD", cwd=peer), heads[peer])
        for peer in heads:
            git("switch", "-q", "-c", f"wip-{peer.parent.name}", cwd=peer)
        for command, checkout in commands:
            peer = checkout.parent / "lib"
            with self.subTest("on a branch", command=command[:2]):
                self.refused_cancel(command, f"git -C {peer} switch --detach")
        branches = {
            commands[0][1].parent / "lib": "task/feat/x/repo-12.2",
            commands[2][1].parent / "lib": "task/feat/x/merge",
            self.ws / "feat/x" / "lib": "feat/x",
        }
        for peer, branch in branches.items():
            git("switch", "-q", "-c", branch, cwd=peer)
        for command, checkout in commands:
            peer = checkout.parent / "lib"
            with self.subTest("on the folder's branch", command=command[:2]):
                self.refused_cancel(command, f"git -C {peer} switch --detach")
        with self.subTest("the peer in the feature folder"):
            feature_peer = self.ws / "feat/x" / "lib"
            self.refused_cancel(commands[1][0], f"git -C {feature_peer} switch --detach")
        task_peer = commands[0][1].parent / "lib"
        git("worktree", "unlock", str(task_peer), cwd=self.ws / "main" / "lib")
        (task_peer / "draft.txt").write_text("draft\n")
        for command, _ in commands[:2]:
            with self.subTest("unlocked, with an uncommitted file", command=command[:2]):
                self.refused_cancel(command, f"git -C {task_peer} switch --detach")
                self.assertTrue((task_peer / "draft.txt").exists())

    def test_each_cancel_refuses_a_locked_task_worktree_before_a_teardown_runs(self) -> None:
        commands = self.cancellable()
        log = self.ws / "teardown.log"
        data = json.loads((self.ws / "epicycle.json").read_text())
        for repo in ("repo", "lib"):
            data["repos"][repo]["checkout"] = {"teardown": f"echo ran >>{log}"}
        (self.ws / "epicycle.json").write_text(json.dumps(data))
        for checkout in dict.fromkeys(checkout for _, checkout in commands):
            git("worktree", "lock", "--reason", "usb", str(checkout), cwd=self.ws / "main" / "repo")
        for command, checkout in commands:
            with self.subTest(command[:2]):
                self.refused_cancel(command, str(checkout), "usb")
                self.assertFalse(log.exists())

    def cancel_here(self, command: tuple[str, ...]) -> subprocess.CompletedProcess[str]:
        """The cancel run in this process, where a patch reaches it."""
        return main_here(command, epc_env({**ENV, **self.host.env()}), self.ws)

    def test_each_cancel_keeps_an_unlocked_peers_changes(self) -> None:
        commands = self.cancellable()
        for peer in dict.fromkeys(checkout.parent / "lib" for _, checkout in commands):
            git("worktree", "unlock", str(peer), cwd=self.ws / "main" / "lib")
        for command, checkout in commands:
            peer = checkout.parent / "lib"
            (peer / "draft.txt").write_text("draft\n")
            with self.subTest(command[:2]):
                self.refused_cancel(command, f"the peer {peer} ", "draft.txt")
                self.assertTrue((peer / "draft.txt").exists())
            (peer / "draft.txt").unlink()

    def test_each_cancel_keeps_a_file_written_to_a_peer_or_the_feature_worktree_after_its_judgement(
        self,
    ) -> None:
        check_submodules = worktree.check_submodules
        # (the command, the worktree written, the judgement of it that the removal follows)
        rows = (
            (0, ".tasks/feat/x/repo-12.2/lib", 1),
            (1, ".tasks/feat/x/repo-12.2/lib", 2),
            (1, "feat/x/repo", 2),
            (1, "feat/x/lib", 2),
            (2, ".tasks/feat/x/merge/lib", 1),
        )
        for row, path, last in rows:
            self.ws = Path(tempfile.mkdtemp(prefix="epicycle-")).resolve()
            self.addCleanup(shutil.rmtree, self.ws, ignore_errors=True)
            command = self.cancellable()[row][0]
            for repo in ("repo", "lib"):
                git("config", "status.showUntrackedFiles", "no", cwd=self.ws / "main" / repo)
            target, judged = self.ws / path, []
            draft = target / "draft.txt"

            def judging(ws: layout.Workspace, repo: str, at: Path) -> None:
                check_submodules(ws, repo, at)
                if at == target:
                    judged.append(at)
                    if len(judged) == last:
                        draft.write_text("draft\n")

            with self.subTest(command=command[:2], target=path):
                with mock.patch.object(worktree, "check_submodules", judging):
                    run = self.cancel_here(command)
                self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
                self.assertIn(str(target), run.stderr)
                self.assertIn(f"run `epc {' '.join(command[:2])}", run.stderr)
                self.assertNotIn("--force", run.stderr)
                self.assertTrue(draft.exists())
                self.assertEqual(worktree.is_peer(target), target.name == "lib")
                again = self.cancel_here(command)
                self.assertEqual(again.returncode, 1, again.stdout + again.stderr)
                self.assertTrue(draft.exists())

    def test_epc_feature_merge_abort_drops_the_merge_worktrees_of_two_repos(self) -> None:
        self.workspace("repo", "lib")
        self.feature_issue(body=BODY, number=12)
        for repo, extra in (("repo", ("--peers", "none")), ("lib", ("--title", "x of lib"))):
            self.epc("feature", "start", "feat/x", "--repo", repo, *extra)
            self.commit(self.ws / "feat/x" / repo, "feat: x")
            source = self.ws / ".remotes" / f"{repo}-source"
            self.commit(source, "fix: main")
            git("push", "-q", str(self.ws / ".remotes" / f"{repo}.git"), "main", cwd=source)
            self.epc("feature", "merge", "feat/x", "--repo", repo, ok=False)
        merge = self.ws / ".tasks" / "feat/x" / "merge"
        self.assertEqual(sorted(path.name for path in merge.iterdir()), ["lib", "repo"])
        self.epc("feature", "merge", "--abort", "feat/x")
        self.assertFalse(merge.exists())

    def test_epc_task_cancel_drops_its_own_changes_and_a_locked_clean_peer(self) -> None:
        (command, checkout), *_ = self.cancellable()
        (checkout / "draft.txt").write_text("draft\n")
        self.epc(*command)
        self.assertFalse(checkout.parent.exists())

    def test_epc_plan_cancel_keeps_a_peer_that_another_run_takes_during_the_teardown(self) -> None:
        self.workspace("repo", "lib")
        self.feature_issue(body=BODY, number=12)
        self.epc("feature", "start", "feat/x", "--repo", "repo")
        peer = self.ws / "feat/x" / "lib"
        teardown = workspace.teardown

        def during(act: Callable[[], object]) -> subprocess.CompletedProcess[str]:
            def patched(ws: layout.Workspace, repo: str, root: Path) -> None:
                teardown(ws, repo, root)
                if root == peer:
                    act()

            with mock.patch.object(workspace, "teardown", patched):
                return self.cancel_here(("plan", "cancel", "repo#12", "--reason", "x"))

        with self.subTest("a live run still adds it"):
            pid = os.getppid()
            adding = layout.unfinished_reason(True, pid, lock.started(pid))
            run = during(lambda: worktree.relock(peer, adding))
            self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
            self.assertIn(str(os.getppid()), run.stderr)
            self.assertTrue((peer / ".git").exists())
        worktree.relock(peer, layout.PEER_LOCK)
        with self.subTest("epc feature start puts it on a branch"):
            start = ("feature", "start", "feat/x", "--repo", "lib", "--title", "The x of lib")
            run = during(lambda: self.epc(*start))
            self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
            self.assertIn(f"{peer} changed", run.stderr)
            self.assertEqual(git("branch", "--show-current", cwd=peer), "feat/x")

    def test_epc_plan_cancel_beside_another_repos_feature_worktree_leaves_what_stays(
        self,
    ) -> None:
        self.workspace("repo", "lib", "app", "web")
        self.feature_issue(body=BODY, number=12)
        self.epc("feature", "start", "feat/x", "--repo", "repo")
        self.epc("feature", "start", "feat/x", "--repo", "lib", "--title", "The x of lib")
        folder = self.ws / "feat/x"
        dirty, ahead, other = folder / "app", folder / "web", folder / "lib"
        (dirty / "draft.txt").write_text("draft\n")
        head = self.commit(ahead, "wip")
        git("worktree", "lock", "--reason", "usb", str(other), cwd=self.ws / "main" / "lib")
        self.epc("plan", "cancel", "repo#12", "--reason", "x")
        self.assertFalse((folder / "repo").exists())
        self.assertEqual((dirty / "draft.txt").read_text(), "draft\n")
        self.assertEqual(git("rev-parse", "HEAD", cwd=ahead), head)
        listed = git("worktree", "list", "--porcelain", cwd=self.ws / "main" / "lib")
        self.assertIn("locked usb", listed)
        self.assertTrue((other / ".git").exists())

    def test_epc_task_cancel_refuses_naming_the_fix_and_removes_nothing(self) -> None:
        self.cancelled()
        self.host.writes.clear()
        again = "run `epc task cancel repo#12.2 --reason x` again"

        def unchanged(body: str) -> None:
            self.kept()
            self.assertEqual(self.body(ISSUE), body)
            self.unwritten()

        def holding(body: str) -> str:
            owned = body.replace("- Epic: #33\n", "- Epic: #33\n- Owner: `other[bot]`\n")
            self.host.issue(REPO, 12, "alice", title="`feat/x`: a feature", body=owned)
            return owned

        def stopped(*values: str) -> None:
            run = self.cancel("repo#12.2", "--reason", "x", ok=False, env=self.host.app_env())
            line = self.line_of(run)
            for value in values:
                self.assertIn(value, line)
            self.assertNotIn("dropping", run.stdout)

        with self.subTest("a checked task"):
            line = self.refused("task", "cancel", "repo#12.1", "--reason", "x")
            self.assertIn("repo#12.1", line)
            self.assertIn("finished", line)
            self.assertIn(f"`git revert {COMMIT}`", line)
            unchanged(STARTED)
        with self.subTest("a reason that is empty or two lines"):
            for reason in ("", " ", "two\nlines"):
                with self.subTest(reason=reason):
                    line = self.refused("task", "cancel", "repo#12.2", "--reason", reason)
                    self.assertIn("--reason", line)
                    self.assertIn(repr(reason), line)
            unchanged(STARTED)
        with self.subTest("an unread feature issue"):
            run = self.cancel("repo#12.2", "--reason", "x", ok=False, env=DOWN)
            line = self.line_of(run)
            for value in ("cannot read owner/repo#12", again):
                self.assertIn(value, line)
            unchanged(STARTED)
        self.host.app(installed=True)
        app = self.host.answers["/app"]
        owned = holding(STARTED)
        with self.subTest("a feature another bot owns"):
            run = self.cancel("repo#12.2", "--reason", "x", ok=False, env=self.host.app_env())
            owned_elsewhere(self, self.line_of(run))
            self.assertNotIn("dropping", run.stdout)
            unchanged(owned)
        del self.host.answers["/app"]
        with self.subTest("an agents' app the host lacks"):
            stopped("app 1", again)
            unchanged(owned)
        self.host.answers["/app"] = app
        self.host.deny("/app", 502, "bad gateway")
        with self.subTest("a failed read of the agents' login"):
            stopped("login", "502", again)
            unchanged(owned)
        self.host.deny("/app", None)
        del self.host.answers["/app"]
        struck = holding(CANCELLED)
        with self.subTest("a struck line while the agents' login goes unread"):
            stopped("app 1", again)
            unchanged(struck)

    def test_epc_task_cancel_of_a_struck_line_exits_0_and_writes_nothing(self) -> None:
        self.started(CANCELLED)
        run = self.cancel("repo#12.2", "--reason", "another")
        self.assertEqual(
            run.stdout, "owner/repo#12 task repo#12.2: Cancelled: covered by repo#12.3, already\n"
        )
        self.unwritten()

    def test_epc_task_cancel_of_a_struck_line_removes_its_task_folder_and_branch_writing_nothing(
        self,
    ) -> None:
        self.cancelled()
        self.host.issue(REPO, 12, "alice", title="`feat/x`: a feature", body=CANCELLED)
        writes = len(self.host.writes)
        run = self.cancel("repo#12.2", "--reason", "another")
        self.no_task()
        self.assertIn(
            "owner/repo#12 task repo#12.2: Cancelled: covered by repo#12.3, already\n", run.stdout
        )
        self.assertEqual(self.host.writes[writes:], [])

    def test_epc_task_cancel_prints_the_head_of_a_detached_task_worktree_off_its_branch(
        self,
    ) -> None:
        checkout = self.cancelled()
        git("switch", "-q", "--detach", cwd=checkout)
        head = self.commit(checkout, "detached", name="detached.txt")
        run = self.cancel("repo#12.2", "--reason", "x")
        self.assertIn(f"epc: dropping the HEAD of {checkout} at {head}\n", run.stdout)
        self.no_task()

    def test_epc_task_cancel_keeps_a_branch_that_moved_while_its_worktree_went_naming_it(
        self,
    ) -> None:
        self.cancelled()
        primary, branch = self.ws / "main" / "repo", "task/feat/x/repo-12.2"
        judged, moved = (git("rev-parse", ref, cwd=primary) for ref in (branch, "main"))
        data = json.loads((self.ws / "epicycle.json").read_text())
        data["repos"]["repo"]["checkout"] = {"teardown": f"git update-ref refs/heads/{branch} main"}
        (self.ws / "epicycle.json").write_text(json.dumps(data))
        cancel = ("repo#12.2", "--reason", "x")
        run = self.cancel(*cancel, ok=False)
        self.assertIn(f"epc: dropping {branch} of repo at {judged}\n", run.stdout)
        self.assertRegex(
            run.stderr, f"(?s){branch}.*{moved[:12]}.*`epc task cancel {' '.join(cancel)}`"
        )
        self.assertTrue(self.checkout().is_dir())
        self.assertEqual(git("rev-parse", branch, cwd=primary), moved)
        run = self.cancel(*cancel)
        self.assertIn(f"epc: dropping {branch} of repo at {moved}\n", run.stdout)
        self.no_task()

    def test_epc_task_cancel_keeps_a_file_its_teardown_adds_to_an_untracked_folder(self) -> None:
        checkout = self.cancelled()
        (checkout / "new").mkdir()
        (checkout / "new" / "a.txt").write_text("a\n")
        data = json.loads((self.ws / "epicycle.json").read_text())
        data["repos"]["repo"]["checkout"] = {"teardown": "echo late >new/late.txt"}
        (self.ws / "epicycle.json").write_text(json.dumps(data))
        run = self.cancel("repo#12.2", "--reason", "x", ok=False)
        self.assertEqual(run.returncode, 1, run.stdout)
        self.assertIn("new/late.txt", run.stderr)
        self.assertNotIn("new/a.txt", run.stderr)
        self.assertTrue((checkout / "new" / "late.txt").exists())
        self.kept()
        self.cancel("repo#12.2", "--reason", "x")
        self.no_task()

    def test_epc_task_cancel_fetches_no_submodule_whatever_the_users_git_config_says(self) -> None:
        self.cancelled()
        primary, library = self.ws / "main" / "repo", self.ws / "library"
        library.mkdir()
        git("init", "-q", "-b", "main", cwd=library)
        self.commit(library, "lib")
        allow = ("-c", "protocol.file.allow=always")
        git(*allow, "submodule", "--quiet", "add", str(library), "sub", cwd=primary)
        shutil.rmtree(library)
        git("config", "submodule.recurse", "true", cwd=primary)
        # A fetch from a folder fails: the cancel fetches origin, so the repo has none.
        git("config", "protocol.file.allow", "never", cwd=primary)
        git("remote", "remove", "origin", cwd=primary)
        self.cancel("repo#12.2", "--reason", "x")
        self.no_task()

    def test_epc_task_cancel_refuses_a_branch_another_worktree_uses_before_it_drops_or_posts(
        self,
    ) -> None:
        checkout = self.cancelled()
        primary, other = self.ws / "main" / "repo", self.ws / "other"
        branch = "task/feat/x/repo-12.2"
        git("switch", "-q", "--detach", cwd=checkout)
        git("worktree", "add", "-q", str(other), branch, cwd=primary)
        cancel = ("repo#12.2", "--reason", "x")
        self.host.writes.clear()

        def refused(said: str) -> str:
            run = self.cancel(*cancel, ok=False)
            self.assertEqual(run.returncode, 1, run.stdout)
            self.assertRegex(run.stderr, said)
            self.assertNotIn("dropping", run.stdout)
            self.assertTrue(checkout.is_dir())
            self.assertEqual(self.host.writes, [])
            return run.stderr

        used = f"{branch} .*{other}.*`epc task cancel {' '.join(cancel)}`"
        with self.subTest("checked out"):
            refused(used)
        with self.subTest("in a rebase"):
            git("-c", "sequence.editor=echo break >", "rebase", "-q", "-i", "HEAD~1", cwd=other)
            self.assertEqual(git("branch", "--show-current", cwd=other), "")
            refused(used)
            git("rebase", "--abort", cwd=other)
        with self.subTest("a worktree whose folder is gone"):
            shutil.rmtree(other)
            commands = re.findall("`([^`]+)`", refused(used))
            git(*shlex.split(commands[-2])[1:], cwd=primary)
            self.cancel(*cancel)
            self.no_task()


EPIC = "## Decisions\n\n- **Epic rule.** The epic decides.\n"


class TaskViewTest(TaskStartCase):
    def view(self, *args: str) -> list[str]:
        return self.epc("task", "view", *args).stdout.splitlines()

    def file(self, name: str, text: str) -> str:
        path = self.ws / name
        path.write_text(text)
        return str(path)

    def head(self, ref: str) -> str:
        return git("rev-parse", ref, cwd=self.ws / "main" / "repo")[:12]

    def epic(self, author: str = "alice") -> None:
        self.host.issue(REPO, 33, author, title="An epic", body=EPIC)
        self.host.sub_issues(REPO, 33, (REPO, 12))

    def test_epc_task_view_repo_12_2_prints_its_line_its_section_its_worktree_its_branch_and_its_review_range(
        self,
    ) -> None:
        self.started()
        self.epc("task", "start", "repo#12.2")
        self.commit(self.checkout(), "wip")
        writes = len(self.host.writes)
        lines = self.view("repo#12.2")
        self.assertEqual(
            lines[:8],
            [
                "- [ ] `#12.2` Second: In progress",
                "feature: owner/repo#12, feat/x",
                "base: main",
                f"worktree: {self.checkout()}",
                "branch: task/feat/x/repo-12.2",
                f"range: {self.head('feat/x')}..{self.head('task/feat/x/repo-12.2')}",
                "",
                "## `#12.2` Second",
            ],
        )
        self.assertEqual(lines[9:12], ["The second.", "", "task review: 0 rounds recorded"])
        self.assertEqual(len(self.host.writes), writes)

    def test_epc_task_view_prints_a_collapsed_section_and_decisions_without_their_tags(
        self,
    ) -> None:
        self.workspace("repo")
        self.feature_issue(
            body=f"## Tasks\n\n{LINES}\n\n{block('Decisions', '- **one.** A Decision.')}\n"
            f"{block('`#12.2` `second` <n>', 'The second.')}",
            number=12,
        )
        self.epc("feature", "start", "feat/x")
        self.epc("task", "start", "repo#12.2")
        lines = self.view("repo#12.2")
        section = lines.index("## `#12.2` `second` <n>")
        self.assertEqual(lines[section + 1 : section + 4], ["", "The second.", ""])
        self.assertEqual(lines[-2:], ["Decisions of owner/repo#12:", "- **one.** A Decision."])

    def test_epc_task_view_prints_the_features_and_the_epics_decisions(self) -> None:
        self.workspace("repo")
        self.epic()
        self.host.issue(REPO, 12, "alice", title="`feat/x`: a feature", body=BODY)
        lines = self.view("repo#12.2")
        self.assertEqual(
            lines[-6:],
            [
                "",
                "Decisions of owner/repo#12:",
                "- **one.** A Decision.",
                "",
                "Decisions of owner/repo#33:",
                "- **Epic rule.** The epic decides.",
            ],
        )

    def test_epc_task_view_prints_the_base_features_issue_where_the_base_line_names_a_feature(
        self,
    ) -> None:
        self.feature("- Base: #17\n\n" + BODY)
        self.feature_issue(
            body="## Tasks\n\n- [ ] `#17.1` First: Planned", number=17, branch="feat/w"
        )
        self.assertEqual(self.view("repo#12.2")[2], "base: feat/w, owner/repo#17")

    def test_epc_task_view_prints_the_rulings_of_the_tasks_recorded_rounds(self) -> None:
        self.started()
        self.epc("task", "start", "repo#12.2")
        self.commit(self.checkout(), "wip")
        read = self.head("task/feat/x/repo-12.2")
        self.epc(
            "review", "record", "repo#12.2", "--commit", read, "--md", self.file("f", FINDINGS)
        )
        self.epc(
            "review",
            "record",
            "repo#12.2",
            "--round",
            "1",
            "--file",
            self.file("r", "1. fixed\n2. refuted: no\n"),
        )
        reviewed = self.head("task/feat/x/repo-12.2")
        self.commit(self.checkout(), "fix: x", name="fix.txt")
        lines = self.view("repo#12.2")
        self.assertIn(f"range: {reviewed}..{self.head('task/feat/x/repo-12.2')}", lines)
        at = lines.index("task review: 1 round recorded")
        self.assertEqual(
            lines[at + 1 : at + 8],
            [
                f"round 1 (`{self.head('feat/x')}..{reviewed}`), its findings `#12.2 R1F<n>`:",
                "  1. defect lib/x.py:3: fixed",
                "     Claim: x breaks.",
                "     Evidence: a test.",
                "  2. suggestion lib/y.py:1: refuted: no",
                "     Claim: a name.",
                "     Evidence: the line.",
            ],
        )

    def test_epc_task_view_leaves_out_the_text_of_an_author_outside_the_core_trust_level(
        self,
    ) -> None:
        self.workspace("repo")
        self.epic(author="mallory")
        self.host.issue(REPO, 12, "alice", title="`feat/x`: a feature", body=BODY)
        forged = {
            "review": "#12.2",
            "rounds": [{"ranges": [], "findings": [{"kind": "defect", "at": "forged"}]}],
        }
        self.host.comment(
            REPO,
            12,
            "mallory",
            f"<!-- epc-review {json.dumps(forged)} -->\n",
            "2026-01-01T00:00:00Z",
        )
        run = self.epc("task", "view", "repo#12.2")
        self.assertIn("task review: 0 rounds recorded", run.stdout.splitlines())
        self.assertIn(
            "Decisions of owner/repo#33: left out, by an author outside the core trust level",
            run.stdout.splitlines(),
        )
        self.assertNotIn("Epic rule", run.stdout)
        self.assertNotIn("forged", run.stdout)

    def test_epc_task_view_of_a_checked_task_prints_its_commit(self) -> None:
        self.feature()
        lines = self.view("repo#12.1")
        self.assertEqual(
            lines[:4],
            [
                f"- [x] `#12.1` First: {COMMIT}",
                "feature: owner/repo#12, feat/x",
                "base: main",
                f"commit: {COMMIT}",
            ],
        )
        self.assertFalse(any(line.startswith("worktree: ") for line in lines))

    def test_epc_task_view_of_an_unchecked_task_without_a_worktree_names_epc_task_start(
        self,
    ) -> None:
        self.feature()
        lines = self.view("repo#12.2")
        self.assertEqual(lines[3:5], ["worktree: none; run `epc task start repo#12.2`", ""])

    def test_epc_task_view_of_a_bare_name_prints_the_task_naming_its_repo_in_each_command(
        self,
    ) -> None:
        self.feature()
        lines = self.view("12.2")
        self.assertEqual(lines[0], "- [ ] `#12.2` Second: Planned")
        self.assertEqual(lines[3], "worktree: none; run `epc task start repo#12.2`")

    def test_epc_task_view_of_a_blocked_task_without_a_worktree_names_epc_task_unblock(
        self,
    ) -> None:
        self.feature(BODY.replace("`#12.2` Second: Planned", "`#12.2` Second: Blocked by #30"))
        self.assertEqual(
            self.view("repo#12.2")[3],
            "worktree: none; once #30 clears, run `epc task unblock repo#12.2`",
        )

    def test_epc_task_view_reads_a_closed_feature_issue(self) -> None:
        self.workspace("repo")
        self.host.issue(REPO, 12, "alice", title="`feat/x`: a feature", body=BODY, state="closed")
        self.assertEqual(
            self.view("repo#12.1")[:4],
            [
                f"- [x] `#12.1` First: {COMMIT}",
                "feature: owner/repo#12, feat/x",
                "base: main",
                f"commit: {COMMIT}",
            ],
        )

    def test_epc_task_view_refuses_a_task_its_feature_issue_lists_not_naming_epc_task_add_by_a_bare_number(
        self,
    ) -> None:
        self.feature()
        line = self.refused("task", "view", "repo#12.5")
        self.assertIn("owner/repo#12", line)
        self.assertIn("repo#12.5", line)
        self.assertIn("repo#12.1, repo#12.2", line)
        self.assertIn("`epc task add 12 --title <title>`", line)
