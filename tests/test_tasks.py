"""epc task add, edit, block, unblock, start, finish, cancel and view, and worktree remove."""

from __future__ import annotations

import json
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import TYPE_CHECKING

from hoststub import ID
from hoststub import orchestrator
from test_review import FINDINGS
from test_tracking import ENV
from test_tracking import REPO
from test_tracking import ROOT
from test_tracking import HostCase
from test_tracking import git
from test_tracking import overtaken

sys.path.insert(0, str(ROOT / "lib"))
from epicycle import body  # noqa: E402
from epicycle import fields  # noqa: E402
from epicycle import layout  # noqa: E402
from epicycle import provider  # noqa: E402
from epicycle import tasks  # noqa: E402

if TYPE_CHECKING:
    from collections.abc import Callable

ISSUE = f"/repos/{REPO}/issues/12"
COMMIT = "0123456789ab"
LINES = f"- [x] `#12.1` First: {COMMIT}\n- [ ] `#12.2` Second: Planned"
SECTIONS = "## `#12.1` First\n\nThe first.\n\n## `#12.2` Second\n\nThe second.\n"
BODY = f"- Epic: #33\n\n## Tasks\n\n{LINES}\n\n## Decisions\n\n- **one.** A Decision.\n\n{SECTIONS}"
PATCH_SECTIONS = "## Delivers\n\n- The fix.\n"
PATCH_FIX = (
    "where a feature holds repo#0.1, run `epc plan add <epic> --pr <pr>`; else run "
    "`epc task start repo#0.1 <branch>`, or `epc plan add <epic> <file>`"
)


def block(name: str, *text: str) -> str:
    """The collapsed section name holding the lines text, as epc writes it."""
    return "\n".join(fields.collapsed(name, list(text))) + "\n"


class TaskCase(HostCase):
    def feature(self, body: str = BODY) -> None:
        self.workspace("repo")
        self.feature_issue(body=body, number=12)

    def refused(self, *args: str, said: str) -> None:
        run = self.epc("task", *args, ok=False)
        self.assertEqual(
            (run.returncode, run.stderr), (1, f"epc task {args[0]}: {said}\n"), run.stdout
        )
        self.assertNotIn("Traceback", run.stderr)

    def section(self, name: str, text: str) -> str:
        path = self.ws / name
        path.write_text(text)
        return str(path)

    def unwritten(self) -> None:
        self.assertEqual([path for path, _ in self.host.writes if path == ISSUE], [])

    def finish_patch(
        self, branch: str, message: str, *args: str, ok: bool = True
    ) -> subprocess.CompletedProcess[str]:
        return self.epc(
            "task",
            "finish",
            "repo#0.1",
            branch,
            "-m",
            message,
            "--file",
            self.section("sections.md", PATCH_SECTIONS),
            *args,
            ok=ok,
        )


class TaskAddTest(TaskCase):
    def test_epc_task_finish_refuses_a_task_whose_line_holds_its_name_outside_code_writing_nothing(
        self,
    ) -> None:
        self.feature()
        self.host.edit(REPO, 12, body=BODY.replace("- [ ] `#12.2`", "- [ ] #12.2"))
        self.host.writes.clear()
        run = self.epc("task", "finish", "repo#12.2", "-m", "feat: b", ok=False)
        self.assertIn('"- [ ] `#12.2`', run.stderr)
        self.assertEqual(self.host.writes, [])

    def test_epc_task_add_writes_the_planned_line_and_places_an_after_task_with_its_file(
        self,
    ) -> None:
        self.feature()
        run = self.epc("task", "add", "12", "--title", "Fix x")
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

    def test_a_rerun_of_epc_task_add_refuses_naming_the_task_it_added(self) -> None:
        self.feature()
        self.epc("task", "add", "12", "--title", "Fix x")
        self.refused(
            "add",
            "12",
            "--title",
            "Fix x",
            said="owner/repo#12 lists the open task repo#12.3 Fix x; run "
            "`epc task edit repo#12.3 --file <section>`, or pass another title",
        )
        self.assertEqual(
            self.body(ISSUE), BODY.replace(LINES, LINES + "\n- [ ] `#12.3` Fix x: Planned")
        )

    def test_the_task_commands_refuse_an_origin_on_a_host_epc_has_no_provider_for(self) -> None:
        self.feature()
        data = json.loads((self.ws / "epicycle.json").read_text())
        data["repos"]["repo"]["remotes"]["origin"] = "https://git.example.invalid/owner/repo.git"
        (self.ws / "epicycle.json").write_text(json.dumps(data))
        said = (
            "the origin of repo is on a host epc has no provider for; epc task takes a repo whose origin is on a "
            "host epc supports: GitHub"
        )
        for args in (
            ("add", "12", "--title", "Fix x"),
            ("add", "feat/x", "--title", "Fix x"),
            ("block", "repo#12.2", "30"),
        ):
            with self.subTest(args=args):
                self.refused(*args, said=said)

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
                self.refused(
                    "add",
                    "12",
                    "--title",
                    title,
                    said=f"--title takes the task's title, one line: {title!r}",
                )
        title = "Report: Blocked by items"
        self.refused(
            "add",
            "12",
            "--title",
            title,
            said=f"--title {title!r} holds a task's status after its colon; reword the title",
        )
        self.unwritten()

    def test_epc_task_add_and_edit_refuse_a_file_whose_waits_for_names_no_task_id(self) -> None:
        self.feature()
        for value, entry in (("none", "none"), ("repo#12.1", "repo#12.1"), ("", "")):
            path = self.section("fix.md", f"The x.\n\n- **Waits for**: {value}\n")
            said = (
                f"--file {path} has the Waits for entry {entry!r}; name each task #<n>.<k>, "
                "or <owner>/<repo>#<n>.<k> in another repo, and drop the line for a task that waits for none"
            )
            for args in (("add", "12", "--title", "Fix x"), ("edit", "repo#12.2")):
                with self.subTest(value=value, command=args[0]):
                    self.refused(*args, "--file", path, said=said)
        self.unwritten()
        self.assertEqual(self.body(ISSUE), BODY)

    def test_epc_task_add_refuses_a_pr_a_closed_issue_and_an_issue_whose_title_names_no_branch(
        self,
    ) -> None:
        self.feature()
        self.host.pull(REPO, 13, "alice", head="feat/x", body="- Closes #12")
        self.host.issue(REPO, 14, "alice", title="`feat/y`: a feature", state="closed")
        self.host.issue(REPO, 15, "alice", title="A plain issue")
        self.host.pull(REPO, 16, "alice", head="feat/z")
        for item, said in (
            ("13", "owner/repo#13 is a PR; run `epc task add 12`"),
            ("16", "owner/repo#16 is a PR; name its feature issue, or run `epc task add feat/z`"),
            ("owner/repo#16", "owner/repo#16 is a PR; name its feature issue"),
            (
                "14",
                "owner/repo#14 is closed; a task takes an open feature issue: reopen owner/repo#14",
            ),
            (
                "15",
                'the title of owner/repo#15 names no branch; title it "`<type>/<slug>`: <summary>"',
            ),
        ):
            with self.subTest(item=item):
                self.refused("add", item, "--title", "Fix x", said=said)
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
        self.refused(
            "edit",
            "repo#12.1",
            "--title",
            "Other",
            said=f"repo#12.1 is finished as {COMMIT} and stays: for more work, run "
            "`epc task add owner/repo#12 --title <title>`",
        )


class TaskBlockTest(TaskCase):
    def test_epc_task_block_repo_12_2_30_sets_its_status_blocked_by_30_and_epc_sync_leaves_it(
        self,
    ) -> None:
        self.feature()
        self.epc("worktree", "add", "feat/x")
        self.epc("task", "start", "repo#12.2")
        run = self.epc("task", "block", "repo#12.2", "30")
        self.assertEqual(run.stdout, "owner/repo#12 task repo#12.2: Blocked by #30\n")
        blocked = BODY.replace("`#12.2` Second: Planned", "`#12.2` Second: Blocked by #30")
        self.assertEqual(self.body(ISSUE), blocked)
        self.epc("sync")
        self.assertEqual(self.body(ISSUE), blocked)

    def test_epc_task_block_refuses_a_checked_task_naming_its_commit_a_cancelled_task_and_a_patchs_task_naming_epc_plan_add(
        self,
    ) -> None:
        self.feature(BODY.replace(LINES, LINES + "\n- ~~`#12.3` Third~~: Cancelled: covered"))
        self.refused(
            "block",
            "repo#12.1",
            "30",
            said=f"repo#12.1 is finished as {COMMIT} and stays: for more work, run "
            "`epc task add 12 --title <title>`",
        )
        self.refused(
            "block",
            "repo#12.3",
            "30",
            said="repo#12.3 is Cancelled: covered; nothing to block: for its work, run "
            "`epc task add 12 --title <title>`",
        )
        self.refused(
            "block",
            "repo#0.1",
            "30",
            said=f"repo#0.1 is a patch's task, which has no line; {PATCH_FIX}",
        )
        self.unwritten()

    def test_epc_task_block_refuses_the_tasks_own_feature_issue(self) -> None:
        self.feature()
        for item in ("12", "owner/repo#12"):
            with self.subTest(item=item):
                self.refused(
                    "block",
                    "repo#12.2",
                    item,
                    said=f"{item} is owner/repo#12, the feature issue of repo#12.2; "
                    "name the issue that blocks repo#12.2",
                )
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
        self.refused(
            "unblock",
            "repo#12.2",
            said="repo#12.2 reads Planned, no Blocked by; nothing to unblock",
        )
        self.unwritten()


STARTED = BODY.replace("Second: Planned", "Second: In progress")
DOWN = {"EPICYCLE_GITHUB_API": "http://127.0.0.1:1"}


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

    def refused(self, call: Callable[[], object], said: str) -> None:
        with self.assertRaises(ValueError) as raised:
            call()
        self.assertEqual(str(raised.exception), said)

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
            section = tasks.section_text(path)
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
        self.refused(
            lambda: self.added(BODY, after="repo#12.9"),
            "owner/repo#12 lists no task repo#12.9; its tasks: repo#12.1, repo#12.2; "
            "pass one of its tasks",
        )

    def test_added_numbers_past_a_line_holding_its_name_outside_code(self) -> None:
        for line in ("- [ ] #12.3 Third: Planned", "- ~~#12.3 Third~~: Cancelled", "- #12.3"):
            with self.subTest(line=line):
                held = BODY.replace(LINES, f"{LINES}\n{line}")
                self.assertEqual(self.added(held)[1], "repo#12.4")

    def test_the_line_entry_names_in_place_of_one_holding_the_name_outside_code_reads(
        self,
    ) -> None:
        task = layout.Task("repo#12.3")
        for line, form in (
            ("- [ ] #12.3 Third: Planned", "- [ ] `#12.3` Third: Planned"),
            ("- [x] #12.3 Third", "- [x] `#12.3` Third"),
            ("- #12.3 Third: Planned", "- [ ] `#12.3` Third: Planned"),
            ("- #12.3", "- [ ] `#12.3`"),
            ("- ~~#12.3 Third~~: Cancelled", "- ~~`#12.3` Third~~: Cancelled"),
            ("- [ ] ~~#12.3 Third~~", "- ~~`#12.3` Third~~: Cancelled"),
        ):
            with self.subTest(line=line):
                held = BODY.replace(LINES, f"{LINES}\n{line}")
                with self.assertRaises(ValueError) as caught:
                    tasks.entry(held, "owner/repo#12", task, "12")
                self.assertIn(f'"{line}"', str(caught.exception))
                self.assertIn(f'"{form}"', str(caught.exception))
                fixed = held.replace(line, form)
                tasks.entry(fixed, "owner/repo#12", task, "12")
                self.assertEqual(self.added(fixed)[1], "repo#12.4")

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
        self.refused(
            lambda: self.edited(text, "repo#12.1", "Other"),
            f"repo#12.1 is finished as {COMMIT} and stays: for more work, run "
            "`epc task add 12 --title <title>`",
        )
        self.refused(
            lambda: self.edited(text, "repo#12.3", "Other"),
            "repo#12.3 is Cancelled: covered; nothing to edit: for its work, run "
            "`epc task add 12 --title <title>`",
        )

    def test_edited_names_the_section_by_its_lines_title_and_a_title_renders_the_line_planned(
        self,
    ) -> None:
        lines = LINES + "\n- [ ] `#12.3` Fix x"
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
        topic = "<details><summary><b>Kit</b></summary>\n\n- **a.** A\n\n</details>"
        fenced = (
            "```\n## not a section\n<details><summary><b><code>#12.2</code> No</b></summary>\n```"
        )
        decisions = block("Decisions", *topic.split("\n"))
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
                "block",
            ),
            BODY.replace("Second: Planned", "Second: Blocked by #31"),
        )

    def test_blocker_names_an_item_of_another_repo_by_its_owner_and_repo(self) -> None:
        issue = provider.Details(
            "owner/repo", 12, "issue", "open", "alice", "", BODY, (), "", "", "", False
        )
        self.assertEqual(tasks.blocker("owner/lib#4", "repo#12.2", issue), "owner/lib#4")


class TaskStartCase(TaskCase):
    def started(self, body: str = BODY) -> Path:
        self.feature(body)
        self.epc("worktree", "add", "feat/x")
        return self.ws / "feat/x" / "repo"

    def checkout(self, task: str = "repo#12.2", branch: str = "feat/x") -> Path:
        return self.ws / ".tasks" / branch / task.replace("#", "-") / "repo"

    def no_task(self) -> None:
        self.assertFalse((self.ws / ".tasks").exists())
        self.assertNotIn("task/", git("branch", "--list", "task/*", cwd=self.ws / "main" / "repo"))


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
        self.assertIn("epc: owner/repo#12 went unread: ", run.stdout)
        self.assertIn(
            "; repo#12.2 goes on feat/x unchecked: run `epc task start repo#12.2 feat/x` again once the host answers\n",
            run.stdout,
        )
        self.assertEqual(
            git("branch", "--show-current", cwd=self.checkout()), "task/feat/x/repo-12.2"
        )
        self.assertEqual(self.body(ISSUE), BODY)

    def test_epc_task_start_refuses_naming_the_fix_and_adds_no_worktree(self) -> None:
        self.started()

        def holding(body: str, state: str = "open") -> None:
            self.host.issue(REPO, 12, "alice", title="`feat/x`: a feature", body=body, state=state)

        def refused(body: str, *args: str, said: str) -> None:
            self.refused("start", *args, said=said)
            self.no_task()
            self.assertEqual(self.body(ISSUE), body)

        with self.subTest("an unread feature issue"):
            run = self.epc("task", "start", "repo#12.2", ok=False, env=DOWN)
            self.assertEqual(run.returncode, 1)
            self.assertRegex(
                run.stderr,
                r"^epc task start: owner/repo#12 went unread: .*; run `epc task start repo#12\.2` again once the host answers, "
                r"or run `epc task start repo#12\.2 <feature branch>`\n$",
            )
            self.no_task()
            self.assertEqual(self.body(ISSUE), BODY)
        with self.subTest("a branch other than the title's"):
            refused(
                BODY,
                "repo#12.2",
                "feat/y",
                said="owner/repo#12, the issue of repo#12.2, names the branch feat/x in its title; pass feat/x or "
                "no branch",
            )
        with self.subTest("a task without a line"):
            refused(
                BODY,
                "repo#12.3",
                said="owner/repo#12 lists no task repo#12.3; its tasks: repo#12.1, repo#12.2; run "
                "`epc task add 12 --title <title>`",
            )
        lines = BODY.replace(
            LINES,
            LINES + "\n- ~~`#12.3` Third~~: Cancelled: covered\n"
            "- [ ] `#12.4` Fourth: Blocked by #30\n"
            "- [ ] `#12.5` Fifth: Blocked by the user",
        )
        holding(lines)
        with self.subTest("a checked task"):
            refused(
                lines,
                "repo#12.1",
                said=f"repo#12.1 is finished as {COMMIT} and stays: for more work, run "
                "`epc task add 12 --title <title>`",
            )
        with self.subTest("a cancelled task"):
            refused(
                lines,
                "repo#12.3",
                said="repo#12.3 is Cancelled: covered; nothing to start: for its work, run "
                "`epc task add 12 --title <title>`",
            )
        with self.subTest("a blocked task"):
            refused(
                lines,
                "repo#12.4",
                said="repo#12.4 is Blocked by #30; once it clears, run `epc task unblock repo#12.4`",
            )
        with self.subTest("a blocked task naming no item"):
            refused(
                lines,
                "repo#12.5",
                said="repo#12.5 is Blocked by the user; once it clears, run `epc task unblock repo#12.5`",
            )
        patch = BODY.replace(LINES, LINES + "\n- [ ] `#12.3` Third: Blocked by #30")
        holding(patch)
        with self.subTest("a patch's task on a branch with a feature issue"):
            refused(
                patch,
                "repo#0.1",
                "feat/x",
                said="feat/x has the feature issue owner/repo#12; start one of its open tasks, repo#12.2, or add "
                "one: run `epc task add 12 --title <title>`",
            )
        holding(BODY, state="closed")
        with self.subTest("a closed feature issue"):
            refused(
                BODY,
                "repo#12.2",
                said="owner/repo#12 is closed; a task takes an open feature issue: reopen owner/repo#12",
            )
        self.unwritten()

    def test_epc_task_start_refuses_a_missing_feature_worktree_naming_epc_worktree_add_12(
        self,
    ) -> None:
        self.feature()
        self.refused(
            "start",
            "repo#12.2",
            said=f"feat/x of repo has no feature worktree at {self.ws / 'feat/x' / 'repo'}; run "
            "`epc worktree add 12`",
        )
        git("switch", "-q", "-c", "feat/x", cwd=self.ws / "main" / "repo")
        self.refused(
            "start",
            "repo#12.2",
            said=f"feat/x of repo has no feature worktree at {self.ws / 'feat/x' / 'repo'}; run "
            "`epc worktree add 12`",
        )
        self.no_task()
        self.unwritten()

    def test_epc_task_start_refuses_a_detached_feature_worktree_and_one_off_its_branch(
        self,
    ) -> None:
        feature = self.started()
        git("switch", "-q", "--detach", cwd=feature)
        self.refused(
            "start",
            "repo#12.2",
            said=f"the feature worktree {feature} is detached; the user runs "
            f"`git -C {feature} switch feat/x`",
        )
        git("switch", "-q", "-c", "feat/other", cwd=feature)
        self.refused(
            "start",
            "repo#12.2",
            said=f"{feature} has feat/other checked out in place of feat/x; the user runs "
            f"`git -C {feature} switch feat/x`",
        )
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
        self.assertIn(f"epc: {self.checkout()} is on task/feat/x/repo-12.2 already\n", run.stdout)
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
        self.epc("worktree", "add", "feat/x", "--repo", "repo")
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

    def test_epc_task_start_repo_0_1_refuses_where_no_task_folder_of_repo_0_1_exists_naming_epc_task_start_repo_0_1_branch(
        self,
    ) -> None:
        self.workspace("repo")
        self.epc("worktree", "add", "fix/y")
        self.refused(
            "start",
            "repo#0.1",
            said="no task folder holds repo#0.1; run `epc task start repo#0.1 <branch>`",
        )
        self.no_task()


OWNED = BODY.replace("- Epic: #33\n", "- Epic: #33\n- Owner: `other[bot]`\n")
ELSEWHERE = (
    "repo#12.2 is In progress and this workspace lacks its task branch; leave the task, "
    "or at the user's word run `epc task start repo#12.2 --take` from the head of feat/x"
)
OWNED_ELSEWHERE = (
    "feat/x is owned by other[bot], its feature issue's Owner line says; leave the branch, or at "
    "the user's word run `epc worktree add feat/x --take`"
)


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
        self.held(BODY)
        self.start("repo#12.2")
        self.second_workspace()
        self.assertIn(
            "- [ ] `#12.2` Second: In progress", self.epc("task", "view", "kit#12.2").stdout
        )
        self.assertEqual(self.epc("task", "add", "12", "--title", "Third").stdout, "kit#12.3\n")
        run = self.start("kit#12.2", ok=False)
        self.assertEqual(run.returncode, 1)
        self.assertIn("`epc task start kit#12.2 --take`", run.stderr)

    def test_epc_task_start_refuses_a_feature_whose_owner_line_names_another_bot_naming_epc_worktree_add_branch_take_adding_no_worktree(
        self,
    ) -> None:
        self.held(OWNED)
        run = self.start("repo#12.2", ok=False)
        self.assertEqual((run.returncode, run.stderr), (1, f"epc task start: {OWNED_ELSEWHERE}\n"))
        self.no_task()
        self.assertEqual(self.body(ISSUE), OWNED)

    def test_epc_task_start_of_a_feature_another_bot_takes_mid_write_prints_the_owner_refusal_alone(
        self,
    ) -> None:
        self.started()
        self.host.between(ISSUE, lambda: self.host.edit(REPO, 12, editor="other[bot]", body=OWNED))
        run = self.start("repo#12.2", ok=False)
        self.assertEqual((run.returncode, run.stderr), (1, f"epc task start: {OWNED_ELSEWHERE}\n"))
        self.assertEqual(self.body(ISSUE), OWNED)

    def test_epc_task_start_stopped_by_another_bots_take_prints_its_failed_setup_before_the_refusal(
        self,
    ) -> None:
        self.started()
        config = json.loads((self.ws / "epicycle.json").read_text())
        config["repos"]["repo"]["checkout"] = {"setup": "exit 3"}
        (self.ws / "epicycle.json").write_text(json.dumps(config))
        self.host.between(ISSUE, lambda: self.host.edit(REPO, 12, editor="other[bot]", body=OWNED))
        run = self.start("repo#12.2", ok=False)
        self.assertEqual((run.returncode, run.stderr), (1, f"epc task start: {OWNED_ELSEWHERE}\n"))
        self.assertIn(f"epc: checkout.setup exited 3 in {self.checkout()}: exit 3; ", run.stdout)

    def test_epc_task_add_on_a_feature_another_bot_owns_prints_the_owner_refusal_alone(
        self,
    ) -> None:
        self.held(OWNED)
        run = self.epc("task", "add", "12", "--title", "Fix x", ok=False, env=self.host.app_env())
        self.assertEqual((run.returncode, run.stderr), (1, f"epc task add: {OWNED_ELSEWHERE}\n"))
        self.unwritten()

    def test_epc_task_start_take_refuses_a_feature_whose_owner_line_names_another_bot(self) -> None:
        self.held(OWNED.replace("Second: Planned", "Second: In progress"))
        run = self.start("repo#12.2", "--take", ok=False)
        self.assertEqual((run.returncode, run.stderr), (1, f"epc task start: {OWNED_ELSEWHERE}\n"))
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
        self.held(BODY)
        run = self.start("repo#12.1", "--take", ok=False)
        self.assertEqual(
            (run.returncode, run.stderr),
            (
                1,
                f"epc task start: repo#12.1 is finished as {COMMIT} and stays: for more "
                "work, run `epc task add 12 --title <title>`\n",
            ),
        )
        self.no_task()

    def test_epc_task_start_refuses_a_task_in_progress_whose_task_branch_the_workspace_lacks_naming_take(
        self,
    ) -> None:
        self.held(STARTED)
        run = self.start("repo#12.2", ok=False)
        self.assertEqual((run.returncode, run.stderr), (1, f"epc task start: {ELSEWHERE}\n"))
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
            r"(?m)^epc: the agents' bot went unread: .*; repo#12\.2 goes on feat/x, its "
            r"Owner line unchecked$",
        )
        self.assertEqual(
            git("branch", "--show-current", cwd=self.checkout()), "task/feat/x/repo-12.2"
        )

    def test_epc_task_start_take_starts_a_task_in_progress_elsewhere_from_the_feature_branchs_head_keeping_its_line(
        self,
    ) -> None:
        body = BODY.replace("Second: Planned", "Second: Review 1")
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
        self.held(BODY)
        self.start("repo#12.2")
        head = self.commit(self.checkout(), "wip")
        git("worktree", "remove", str(self.checkout()), cwd=self.ws / "main" / "repo")
        self.start("repo#12.2")
        self.assertEqual(git("rev-parse", "HEAD", cwd=self.checkout()), head)
        self.assertEqual(self.body(ISSUE), STARTED)

    def taken(self, off_branch: bool) -> tuple[str, str]:
        """Returns (its task branch's start, its head)."""
        feature = self.held(BODY.replace("Second: Planned", "Second: Review 1"))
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
        self.epc("worktree", "add", "feat/x", "--take")
        self.epc("task", "finish", "kit#12.2", "-m", "feat: x")
        self.assertIn(f"- [x] `#12.2` Second: {commit}", self.body(ISSUE))

    def committed_task(self) -> Path:
        feature = self.started()
        self.epc("task", "start", "repo#12.2")
        self.commit(self.checkout(), "wip")
        return feature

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
            self.refused(
                "finish",
                "repo#12.2",
                "-m",
                "feat: x\n\nTask: #12.2",
                said="the message holds the trailer `Task: #12.2`, which epc adds; run "
                "`epc task finish repo#12.2 -m 'feat: x'`",
            )
            self.refused(
                "finish",
                "repo#12.2",
                "feat/x",
                "-m",
                "feat: x\n\nWhy.\n\nTask: #12.2\nRefs: #9",
                said="the message holds the trailer `Task: #12.2`, which epc adds; run "
                "`epc task finish repo#12.2 feat/x -m <the message without it>`",
            )
            unfinished()
        holding(title="`feat/y`: a feature")
        with self.subTest("a branch other than the title's"):
            self.refused(
                "finish",
                "repo#12.2",
                "feat/x",
                "-m",
                "feat: x",
                said="owner/repo#12, the issue of repo#12.2, names the branch feat/y in its title; pass feat/y "
                "or no branch",
            )
            self.refused(
                "finish",
                "repo#12.2",
                "-m",
                "feat: x",
                said="no task folder holds repo#12.2 on feat/y; run `epc task start repo#12.2`",
            )
            unfinished()
        holding(state="closed")
        with self.subTest("a closed feature issue"):
            self.refused(
                "finish",
                "repo#12.2",
                "-m",
                "feat: x",
                said="owner/repo#12 is closed; a task takes an open feature issue: reopen owner/repo#12",
            )
            unfinished()
        holding()
        self.host.pull(REPO, 40, "alice", head="feat/x")
        with self.subTest("a ready PR"):
            self.refused(
                "finish",
                "repo#12.2",
                "-m",
                "feat: x",
                said="owner/repo#40 is ready; run `epc pr draft 40`, then "
                "`epc task finish repo#12.2 feat/x -m <message>` again",
            )
            unfinished()

    def test_epc_task_finish_of_a_finished_task_redoes_its_steps_on_a_feature_whose_pr_is_ready(
        self,
    ) -> None:
        feature = self.committed_task()
        self.host.deny(f"/repos/{REPO}/issues", 503, "unavailable")
        self.epc("task", "finish", "repo#12.2", "-m", "feat: x")
        self.host.pull(REPO, 40, "alice", head="feat/x")
        self.assertIn(
            "epc: task repo#12.2 is on feat/x as ", self.epc("task", "finish", "repo#12.2").stdout
        )
        self.assertEqual(git("log", "-1", "--format=%B", cwd=feature), "feat: x\n\nTask: #12.2")

    def test_epc_task_finish_finishes_where_the_host_leaves_the_pr_unread_naming_the_failed_read(
        self,
    ) -> None:
        feature = self.committed_task()
        self.host.deny(f"/repos/{REPO}/pulls", 503, "unavailable")
        run = self.epc("task", "finish", "repo#12.2", "-m", "feat: x")
        self.assertRegex(run.stdout, r"(?m)^epc: the PR of feat/x went unread: .*503")
        self.assertEqual(git("log", "-1", "--format=%B", cwd=feature), "feat: x\n\nTask: #12.2")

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
        self.refused(
            "finish",
            "repo#12.4",
            "feat/x",
            "-m",
            "feat: x",
            said="repo#12.4 is Blocked by #30; once it clears, run `epc task unblock repo#12.4`",
        )
        self.refused(
            "finish",
            "repo#12.3",
            "feat/x",
            "-m",
            "feat: x",
            said="repo#12.3 is Cancelled: covered; nothing to finish: for its work, run "
            "`epc task add 12 --title <title>`",
        )
        self.unwritten()

    def test_epc_task_finish_of_a_numbered_task_without_its_folder_names_epc_task_start(
        self,
    ) -> None:
        self.started()
        self.refused(
            "finish",
            "repo#12.2",
            "-m",
            "feat: x",
            said="no task folder holds repo#12.2 on feat/x; run `epc task start repo#12.2`",
        )
        run = self.epc("task", "finish", "repo#12.2", "-m", "feat: x", ok=False, env=DOWN)
        self.assertEqual(
            (run.returncode, run.stderr),
            (
                1,
                "epc task finish: no task folder holds repo#12.2; run `epc task start repo#12.2`\n",
            ),
        )

    def test_epc_task_finish_repo_0_1_fix_y_without_its_folder_names_epc_task_start_repo_0_1_fix_y(
        self,
    ) -> None:
        self.workspace("repo")
        self.epc("worktree", "add", "fix/y")
        self.refused(
            "finish",
            "repo#0.1",
            "fix/y",
            "-m",
            "fix: x",
            said="no task folder holds repo#0.1 on fix/y; run `epc task start 'repo#0.1' fix/y`",
        )

    def test_epc_task_finish_repo_0_1_refuses_where_two_task_folders_hold_repo_0_1_naming_their_branches(
        self,
    ) -> None:
        self.workspace("repo")
        for branch in ("fix/y", "fix/z"):
            self.epc("worktree", "add", branch)
            self.epc("task", "start", "repo#0.1", branch)
        self.refused(
            "finish",
            "repo#0.1",
            "-m",
            "fix: x",
            said="task folders of repo#0.1 sit on the branches fix/y, fix/z; run "
            "`epc task finish repo#0.1 <branch> -m <message> --file <sections>`",
        )


class PatchFeatureTest(TaskStartCase):
    def setUp(self) -> None:
        super().setUp()
        self.feature()
        self.host.milestone(REPO, 1, "01 Kit", f"Epic: {REPO}#33")
        self.host.issue(REPO, 33, "alice", title="The epic", milestone="01 Kit")
        self.host.sub_issues(REPO, 33)
        self.epc("worktree", "add", "fix/y")
        self.epc("task", "start", "repo#0.1", "fix/y")
        self.commit(self.checkout("repo#0.1", "fix/y"), "wip")

    def test_epc_task_finish_of_a_patchs_task_with_file_and_epic_opens_its_pr_holding_the_epic_line_and_delivers(
        self,
    ) -> None:
        path = self.section(
            "sections.md", PATCH_SECTIONS + "\n## Decisions\n\n- **Scope.** The parser alone.\n"
        )
        self.epc(
            "task", "finish", "repo#0.1", "fix/y", "-m", "fix: y", "--file", path, "--epic", "33"
        )
        pull = self.host.pulls[REPO][max(self.host.pulls[REPO])]
        self.assertEqual((pull["title"], pull["head"]["ref"]), ("fix: y", "fix/y"))
        self.assertEqual(pull["milestone"]["title"], "01 Kit")
        self.assertNotIn(f"#{pull['number']}", self.body(f"/repos/{REPO}/issues/33"))
        self.assertEqual(
            pull["body"],
            "- Epic: #33\n\n## Needs attention\n\n- Nothing: agents are working\n\n"
            "## Delivers\n\n- The fix.\n\n"
            "## Decisions\n\n- **Scope.** The parser alone.",
        )

    def test_epc_task_finish_of_a_patch_refuses_naming_the_fix_and_commits_nothing(self) -> None:
        head = git("rev-parse", "fix/y", cwd=self.ws / "main" / "repo")
        path = self.section("sections.md", PATCH_SECTIONS)
        finish = ("finish", "repo#0.1", "fix/y", "-m", "fix: y")

        def unfinished(pulls: tuple[int, ...] = ()) -> None:
            self.assertEqual(git("rev-parse", "fix/y", cwd=self.ws / "main" / "repo"), head)
            self.assertTrue((self.checkout("repo#0.1", "fix/y") / ".git").exists())
            self.assertEqual(tuple(self.host.pulls.get(REPO, {})), pulls)

        with self.subTest("a message holding the Task trailer"):
            lead = "the message holds the trailer `Task: #0.1`, which epc adds; run "
            trailed = ("finish", "repo#0.1", "fix/y", "-m", "fix: y\n\nTask: #0.1")
            self.refused(
                *trailed,
                "--file",
                path,
                "--epic",
                "33",
                said=lead + f"`epc task finish repo#0.1 fix/y -m 'fix: y' --file {path} --epic 33`",
            )
            self.refused(
                *trailed,
                said=lead + "`epc task finish repo#0.1 fix/y -m 'fix: y' --file <sections>`",
            )
            unfinished()
        with self.subTest("a first finish without --file"):
            self.refused(
                *finish,
                said="the finish of repo#0.1 opens the PR of fix/y; run `epc task finish repo#0.1 "
                "fix/y -m <message> --file <sections> [--epic <epic>]`",
            )
            unfinished()
        with self.subTest("further Closes lines without an epic"):
            closing = self.section("closing.md", f"- Closes #9\n\n{PATCH_SECTIONS}")
            run = self.epc("task", *finish, "--file", closing, ok=False)
            self.assertEqual(run.returncode, 1, run.stdout)
            self.assertIn("'- Closes #9'", run.stderr)
            unfinished()
        with self.subTest("an epic no open milestone names"):
            self.refused(
                *finish,
                "--file",
                path,
                "--epic",
                "34",
                said="--epic 34 names no epic: no open milestone of owner/repo holds the line Epic: owner/repo#34; "
                "pass the epic an open milestone names, or drop --epic",
            )
            unfinished()
        with self.subTest("a private repo's epic in a public repo"):
            self.host.repo("owner/lib", private=True)
            self.host.milestone(REPO, 2, "02 Lib", "Epic: owner/lib#40")
            self.host.issue("owner/lib", 40, "alice", title="A private epic")
            self.refused(
                *finish,
                "--file",
                path,
                "--epic",
                "owner/lib#40",
                said="--epic owner/lib#40 is a private repo's epic and owner/repo is public; drop --epic",
            )
            unfinished()
        with self.subTest("--file on a feature's task"):
            self.refused(
                "finish",
                "repo#12.2",
                "-m",
                "feat: x",
                "--file",
                path,
                said="--file and --epic write a patch's PR; repo#12.2 is a task of a feature, whose PR takes its "
                "sections; run `epc pr body <pr> --file <sections>`",
            )
            unfinished()
        self.host.deny(f"/repos/{REPO}/milestones", 500)
        with self.subTest("unread epics"):
            run = self.epc("task", *finish, "--file", path, "--epic", "33", ok=False)
            self.assertEqual(run.returncode, 1)
            self.assertRegex(
                run.stderr,
                r"^epc task finish: the epics of owner/repo went unread: .*; nothing committed: run "
                r"`epc task finish repo#0\.1 fix/y -m <message> --file <sections> --epic 33` again once "
                r"the host answers\n$",
            )
            unfinished()
        self.host.deny(f"/repos/{REPO}/milestones", None)
        self.host.pull(REPO, 40, "alice", head="fix/y", draft=True)
        with self.subTest("--epic on a patch whose PR is open"):
            self.refused(
                *finish,
                "--epic",
                "33",
                said="fix/y has the PR owner/repo#40, so the finish opens no PR; drop --file and --epic, then "
                "run `epc pr body 40 --file <sections>`",
            )
            unfinished(pulls=(40,))

    def test_epc_task_finish_quotes_a_branch_shaped_like_a_placeholder_so_the_fix_it_prints_runs(
        self,
    ) -> None:
        git("branch", "<b>", "main", cwd=self.ws / "main" / "repo")
        self.epc("worktree", "add", "<b>")
        self.epc("task", "start", "repo#0.1", "<b>")
        self.commit(self.checkout("repo#0.1", "<b>"), "wip")
        path = self.section("sections.md", PATCH_SECTIONS)
        fix = f"epc task finish repo#0.1 '<b>' -m 'fix: b' --file {shlex.quote(path)} --epic 33"
        self.refused(
            "finish",
            "repo#0.1",
            "<b>",
            "-m",
            "fix: b\n\nTask: #0.1",
            "--file",
            path,
            "--epic",
            "33",
            said="the message holds the trailer `Task: #0.1`, which epc adds; run `" + fix + "`",
        )
        run = subprocess.run(
            ["sh", "-c", f'epc() {{ "$EPC_PYTHON" -B "$EPC_BIN" "$@"; }}; {fix}'],
            cwd=self.ws,
            env={
                **ENV,
                **self.host.env(),
                "EPC_PYTHON": sys.executable,
                "EPC_BIN": str(ROOT / "bin" / "epc"),
            },
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        pull = self.host.pulls[REPO][max(self.host.pulls[REPO])]
        self.assertEqual(pull["head"]["ref"], "<b>")

    def test_epc_task_add_on_a_patch_without_a_pr_names_epc_task_finish_then_epc_plan_add_pr(
        self,
    ) -> None:
        lead = "fix/y has no feature issue in owner/repo: a patch's one task is repo#0.1; "
        self.refused(
            "add",
            "fix/y",
            "--title",
            "Fix z",
            said=lead + "run `epc task finish repo#0.1 fix/y -m <message> --file <sections>`, "
            "then `epc plan add <epic> --pr <pr>`",
        )
        self.finish_patch("fix/y", "fix: y")
        pull = max(self.host.pulls[REPO])
        self.refused(
            "add", "fix/y", "--title", "Fix z", said=lead + f"run `epc plan add <epic> --pr {pull}`"
        )
        self.host.pulls[REPO][pull]["head"]["sha"] = git(
            "rev-parse", "fix/y", cwd=self.ws / "main" / "repo"
        )
        self.epc("plan", "add", "33", "--pr", str(pull))
        issue = max(self.host.issues[REPO])
        self.assertEqual(
            self.epc("task", "add", "fix/y", "--title", "Fix z").stdout, f"repo#{issue}.2\n"
        )

    def test_the_fix_for_a_held_patch_whose_pr_is_open_names_epc_task_finish_without_file(
        self,
    ) -> None:
        self.host.pull(REPO, 40, "alice", head="fix/y", draft=True)
        self.refused(
            "add",
            "fix/y",
            "--title",
            "Fix z",
            said="fix/y has no feature issue in owner/repo: a patch's one task is repo#0.1; run "
            "`epc task finish repo#0.1 fix/y -m <message>`, then "
            "`epc plan add <epic> --pr 40`",
        )

    def test_epc_task_edit_and_block_of_repo_0_1_name_epc_task_finish_then_epc_plan_add(
        self,
    ) -> None:
        said = (
            "repo#0.1 is a patch's task, which has no line; run `epc task finish repo#0.1 fix/y "
            "-m <message> --file <sections>`, then `epc plan add <epic> --pr <pr>`"
        )
        self.refused("edit", "repo#0.1", "--title", "Fix z", said=said)
        self.refused("block", "repo#0.1", "30", said=said)
        self.assertEqual(self.host.writes, [])
        self.finish_patch("fix/y", "fix: y")
        said = (
            "repo#0.1 is a patch's task, which has no line; run "
            f"`epc plan add <epic> --pr {max(self.host.pulls[REPO])}`"
        )
        self.refused("edit", "repo#0.1", "--title", "Fix z", said=said)
        self.refused("block", "repo#0.1", "30", said=said)

    def converted(self, branch: str = "fix/y") -> tuple[int, int]:
        """Returns (the PR, the issue)."""
        self.finish_patch(branch, "fix: y")
        pull = max(self.host.pulls[REPO])
        self.host.pulls[REPO][pull]["head"]["sha"] = git(
            "rev-parse", branch, cwd=self.ws / "main" / "repo"
        )
        self.epc("plan", "add", "33", "--pr", str(pull))
        return pull, max(self.host.issues[REPO])

    def test_epc_task_edit_and_block_of_repo_0_1_after_epc_plan_add_pr_name_the_features_task_and_epc_task_add(
        self,
    ) -> None:
        issue = self.converted()[1]
        said = (
            f"repo#0.1 of fix/y is repo#{issue}.1 of owner/repo#{issue}, finished; for more work, run "
            f"`epc task add {issue} --title <title>`"
        )
        self.refused("edit", "repo#0.1", "--title", "Fix z", said=said)
        self.refused("block", "repo#0.1", "30", said=said)
        self.assertEqual(
            self.epc("task", "add", str(issue), "--title", "Fix z").stdout, f"repo#{issue}.2\n"
        )

    def test_epc_task_edit_and_block_of_repo_0_1_after_two_conversions_name_each_features_task_and_epc_task_add(
        self,
    ) -> None:
        first = self.converted()[1]
        self.epc("worktree", "add", "fix/w")
        self.epc("task", "start", "repo#0.1", "fix/w")
        self.commit(self.checkout("repo#0.1", "fix/w"), "wip w", name="w.txt")
        second = self.converted("fix/w")[1]
        said = (
            f"repo#0.1 is finished on the features fix/w as repo#{second}.1 of owner/repo#{second}, fix/y as "
            f"repo#{first}.1 of owner/repo#{first}; for more work, run `epc task add {second} --title <title>`, or "
            f"`epc task add {first} --title <title>`"
        )
        self.refused("edit", "repo#0.1", "--title", "Fix z", said=said)
        self.refused("block", "repo#0.1", "30", said=said)
        for issue in (first, second):
            self.assertEqual(
                self.epc("task", "add", str(issue), "--title", "Fix z").stdout, f"repo#{issue}.2\n"
            )

    def test_epc_task_edit_of_repo_0_1_beside_a_converted_branch_names_the_open_pr_of_the_new_patch(
        self,
    ) -> None:
        self.converted()
        self.epc("worktree", "add", "fix/w")
        self.epc("task", "start", "repo#0.1", "fix/w")
        self.commit(self.checkout("repo#0.1", "fix/w"), "wip w", name="w.txt")
        self.finish_patch("fix/w", "fix: w")
        pull = max(self.host.pulls[REPO])
        said = (
            f"repo#0.1 is a patch's task, which has no line; run `epc plan add <epic> --pr {pull}`"
        )
        self.refused("edit", "repo#0.1", "--title", "Fix z", said=said)
        self.refused("block", "repo#0.1", "30", said=said)
        self.host.pulls[REPO][pull]["head"]["sha"] = git(
            "rev-parse", "fix/w", cwd=self.ws / "main" / "repo"
        )
        self.epc("plan", "add", "33", "--pr", str(pull))

    def test_epc_task_add_on_a_patch_whose_task_never_started_names_epc_task_start_or_epc_plan_add_file(
        self,
    ) -> None:
        self.epc("worktree", "add", "fix/z")
        self.refused(
            "add",
            "fix/z",
            "--title",
            "Fix z",
            said="fix/z has no feature issue in owner/repo: a patch's one task is repo#0.1; run "
            "`epc task start repo#0.1 fix/z`, or `epc plan add <epic> <file>`",
        )
        self.epc("task", "start", "repo#0.1", "fix/z")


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

    def test_epc_task_cancel_of_a_planned_task_writes_its_line_alone(self) -> None:
        self.started()
        run = self.cancel("repo#12.2", "--reason", "covered by repo#12.3")
        self.assertEqual(self.body(ISSUE), CANCELLED)
        self.assertEqual(
            run.stdout, "owner/repo#12 task repo#12.2: Cancelled: covered by repo#12.3\n"
        )
        self.assertEqual(sorted({path for path, _ in self.host.writes}), [ISSUE])
        self.assertTrue((self.ws / "feat/x" / "repo" / ".git").exists())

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
        self.epc("worktree", "add", "feat/y")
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
        self.epc("worktree", "add", "feat/x", "--repo", "repo")
        self.epc("task", "start", "repo#12.2")
        peer = self.checkout().parent / "lib"
        (peer / "draft.txt").write_text("draft\n")
        self.refused(
            "cancel",
            "repo#12.2",
            "--reason",
            "x",
            said=f"the peer {peer} holds uncommitted changes; the user discards the changes: draft.txt",
        )
        self.kept()
        self.assertTrue((peer / "draft.txt").exists())
        self.assertEqual(self.body(ISSUE), STARTED)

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

        def stopped(said: str) -> None:
            run = self.cancel("repo#12.2", "--reason", "x", ok=False, env=self.host.app_env())
            self.assertEqual(run.returncode, 1, run.stdout)
            self.assertRegex(run.stderr, said)
            self.assertNotIn("dropping", run.stdout)

        with self.subTest("a checked task"):
            self.refused(
                "cancel",
                "repo#12.1",
                "--reason",
                "x",
                said=f"repo#12.1 is finished as {COMMIT} and stays: to undo the task, run "
                f"`git revert {COMMIT}` in a task of its own",
            )
            unchanged(STARTED)
        with self.subTest("a reason that is empty or two lines"):
            for reason in ("", " ", "two\nlines"):
                with self.subTest(reason=reason):
                    self.refused(
                        "cancel",
                        "repo#12.2",
                        "--reason",
                        reason,
                        said=f"--reason takes why the task ends, one line: {reason!r}",
                    )
            unchanged(STARTED)
        with self.subTest("an unread feature issue"):
            run = self.cancel("repo#12.2", "--reason", "x", ok=False, env=DOWN)
            self.assertEqual(run.returncode, 1)
            self.assertRegex(
                run.stderr,
                rf"^epc task cancel: owner/repo#12 went unread: .*; {re.escape(again)} once the host answers\n$",
            )
            unchanged(STARTED)
        self.host.app(installed=True)
        app = self.host.answers["/app"]
        owned = holding(STARTED)
        with self.subTest("a feature another bot owns"):
            stopped(rf"^{re.escape(f'epc task cancel: {OWNED_ELSEWHERE}')}\n$")
            unchanged(owned)
        del self.host.answers["/app"]
        with self.subTest("an agents' app the host lacks"):
            stopped(
                r"^epc task cancel: the agents' bot went unread: the host has no agents' app .*; "
                rf"then {re.escape(again)}\n$"
            )
            unchanged(owned)
        self.host.answers["/app"] = app
        self.host.deny("/app", 502, "bad gateway")
        with self.subTest("a failed read of the agents' bot"):
            stopped(
                r"^epc task cancel: the agents' bot went unread: the host gave no app: 502 .*; "
                rf"{re.escape(again)} once the host answers\n$"
            )
            unchanged(owned)
        self.host.deny("/app", None)
        del self.host.answers["/app"]
        struck = holding(CANCELLED)
        with self.subTest("a struck line while the agents' bot goes unread"):
            stopped(
                rf"^epc task cancel: the agents' bot went unread: .*; then {re.escape(again)}\n$"
            )
            unchanged(struck)

    def test_epc_task_cancel_of_a_struck_line_exits_0_and_writes_nothing(self) -> None:
        self.started(CANCELLED)
        run = self.cancel("repo#12.2", "--reason", "another")
        self.assertEqual(
            run.stdout, "owner/repo#12 task repo#12.2: Cancelled: covered by repo#12.3, already\n"
        )
        self.unwritten()

    def patch(self, state: str | None) -> None:
        self.workspace("repo")
        self.epc("worktree", "add", "fix/y")
        feature = self.ws / "fix/y" / "repo"
        self.commit(feature, "fix: y")
        self.epc("task", "start", "repo#0.1", "fix/y")
        self.commit(self.checkout("repo#0.1", "fix/y"), "wip")
        if state is not None:
            self.host.pull(
                REPO,
                40,
                "alice",
                head="fix/y",
                sha=git("rev-parse", "HEAD", cwd=feature),
                state=state,
                title="fix: y",
            )

    def test_epc_task_cancel_repo_0_1_fix_y_reason_x_removes_its_worktree_and_branch_and_comments_x_on_its_pr_closed_unmerged(
        self,
    ) -> None:
        self.patch("closed")
        run = self.cancel("repo#0.1", "fix/y", "--reason", "x")
        self.assertFalse((self.ws / "fix/y").exists())
        self.assertFalse((self.ws / ".tasks").exists())
        self.assertEqual(
            git("branch", "--format=%(refname:short)", cwd=self.ws / "main" / "repo"), "main"
        )
        self.assertEqual(
            [comment["body"] for comment in self.host.answers[f"/repos/{REPO}/issues/40/comments"]],
            ["x"],
        )
        self.assertIn("owner/repo#40: commented x\n", run.stdout)
        self.assertIn("epc: dropping fix/y of repo at ", run.stdout)

    def test_epc_task_cancel_of_a_patch_comments_its_reason_where_only_an_author_outside_the_core_trust_level_wrote_it(
        self,
    ) -> None:
        self.patch("closed")
        self.host.permission(REPO, "mallory", "read")
        self.host.comment(REPO, 40, "mallory", "x", "2026-01-01T00:00:00Z")
        run = self.cancel("repo#0.1", "fix/y", "--reason", "x")
        self.assertIn("owner/repo#40: commented x\n", run.stdout)
        self.assertEqual(
            [
                (comment["user"]["login"], comment["body"])
                for comment in self.host.answers[f"/repos/{REPO}/issues/40/comments"]
            ],
            [("mallory", "x"), ("alice", "x")],
        )

    def test_epc_task_cancel_of_a_patch_refuses_naming_the_fix_and_removes_nothing(self) -> None:
        self.patch("closed")
        sha = git("rev-parse", "HEAD", cwd=self.ws / "fix/y" / "repo")
        cancel = ("cancel", "repo#0.1", "fix/y", "--reason", "x")

        def holding(state: str, merged: bool = False) -> None:
            self.host.pull(
                REPO,
                40,
                "alice",
                head="fix/y",
                sha=sha,
                state=state,
                merged=merged,
                title="fix: y",
            )

        def unchanged() -> None:
            self.assertTrue((self.checkout("repo#0.1", "fix/y") / ".git").exists())
            self.assertTrue((self.ws / "fix/y" / "repo" / ".git").exists())
            self.assertEqual(self.host.answers[f"/repos/{REPO}/issues/40/comments"], [])
            self.assertEqual(self.host.writes, [])

        holding("open")
        with self.subTest("an open PR"):
            self.refused(
                *cancel,
                said="owner/repo#40, the PR of fix/y, is open; to re-plan the patch, run "
                "`epc plan add <epic> --pr 40`",
            )
            unchanged()
        holding("closed", merged=True)
        with self.subTest("a merged PR"):
            self.refused(
                *cancel,
                said="owner/repo#40, the PR of fix/y, merged; a finished task stays: run "
                "`epc worktree remove fix/y`",
            )
            unchanged()
        holding("closed")
        self.host.deny(f"/repos/{REPO}/issues/40/comments", 500)
        with self.subTest("unread comments"):
            run = self.epc("task", *cancel, ok=False)
            self.assertEqual(run.returncode, 1)
            self.assertRegex(
                run.stderr,
                r"^epc task cancel: the comments of owner/repo#40 went unread: 500 .*; "
                r"run `epc task cancel repo#0\.1 fix/y --reason x` again\n$",
            )
            unchanged()

    def test_epc_task_cancel_repo_0_1_fix_y_of_a_patch_without_a_pr_removes_its_task_folder_alone(
        self,
    ) -> None:
        self.patch(None)
        self.cancel("repo#0.1", "--reason", "x")
        self.assertFalse((self.ws / ".tasks").exists())
        self.assertTrue((self.ws / "fix/y" / "repo" / ".git").exists())
        self.assertEqual(
            git("branch", "--format=%(refname:short)", cwd=self.ws / "main" / "repo"), "fix/y\nmain"
        )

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

    def test_epc_task_cancel_repo_0_1_failing_partway_names_its_branch_in_the_rerun_which_comments_the_reason_once(
        self,
    ) -> None:
        self.patch("closed")
        flag = self.ws / "teardown-fails"
        flag.write_text("")
        data = json.loads((self.ws / "epicycle.json").read_text())
        data["repos"]["repo"]["checkout"] = {
            "teardown": f'case "$PWD" in */.tasks/*) ;; *) test ! -e {flag} ;; esac'
        }
        (self.ws / "epicycle.json").write_text(json.dumps(data))
        run = self.cancel("repo#0.1", "--reason", "x", ok=False)
        self.assertIn("then run `epc task cancel repo#0.1 fix/y --reason x` again", run.stderr)
        self.assertFalse((self.ws / ".tasks").exists())
        self.assertTrue((self.ws / "fix/y" / "repo" / ".git").exists())
        flag.unlink()
        run = self.cancel("repo#0.1", "fix/y", "--reason", "x")
        self.assertIn("owner/repo#40: holds the comment x\n", run.stdout)
        self.assertFalse((self.ws / "fix/y").exists())
        self.assertEqual(
            [comment["body"] for comment in self.host.answers[f"/repos/{REPO}/issues/40/comments"]],
            ["x"],
        )

    def test_epc_task_cancel_keeps_a_branch_that_moved_after_its_worktree_went_naming_it(
        self,
    ) -> None:
        self.patch("closed")
        primary, branch = self.ws / "main" / "repo", "task/fix/y/repo-0.1"
        git("worktree", "remove", str(self.checkout("repo#0.1", "fix/y")), cwd=primary)
        judged, moved = (git("rev-parse", ref, cwd=primary) for ref in (branch, "main"))
        data = json.loads((self.ws / "epicycle.json").read_text())
        data["repos"]["repo"]["checkout"] = {"teardown": f"git branch -f {branch} main"}
        (self.ws / "epicycle.json").write_text(json.dumps(data))
        cancel = ("repo#0.1", "fix/y", "--reason", "x")
        run = self.cancel(*cancel, ok=False)
        self.assertIn(f"epc: dropping {branch} of repo at {judged}\n", run.stdout)
        self.assertRegex(
            run.stderr,
            f"{branch} .*{primary}.*{judged[:12]}.*{moved[:12]}.*`epc task cancel {' '.join(cancel)}`",
        )
        self.assertFalse((self.ws / "fix/y").exists())
        self.assertEqual(git("rev-parse", branch, cwd=primary), moved)
        run = self.cancel(*cancel)
        self.assertIn(f"epc: dropping {branch} of repo at {moved}\n", run.stdout)
        self.assertEqual(git("branch", "--format=%(refname:short)", cwd=primary), "main")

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
        self.patch("closed")
        primary, library = self.ws / "main" / "repo", self.ws / "library"
        library.mkdir()
        git("init", "-q", "-b", "main", cwd=library)
        self.commit(library, "lib")
        allow = ("-c", "protocol.file.allow=always")
        git(*allow, "submodule", "--quiet", "add", str(library), "sub", cwd=primary)
        shutil.rmtree(library)
        git("config", "submodule.recurse", "true", cwd=primary)
        git("config", "protocol.file.allow", "never", cwd=primary)
        self.cancel("repo#0.1", "fix/y", "--reason", "x")
        self.assertFalse((self.ws / "fix/y").exists())
        self.assertEqual(git("branch", "--format=%(refname:short)", cwd=primary), "main")

    def test_epc_task_cancel_refuses_a_branch_another_worktree_uses_before_it_drops_or_posts(
        self,
    ) -> None:
        self.patch("closed")
        primary, other = self.ws / "main" / "repo", self.ws / "other"
        branch, checkout = "task/fix/y/repo-0.1", self.checkout("repo#0.1", "fix/y")
        git("switch", "-q", "--detach", cwd=checkout)
        git("worktree", "add", "-q", str(other), branch, cwd=primary)
        cancel = ("repo#0.1", "fix/y", "--reason", "x")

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
            self.assertEqual(git("branch", "--format=%(refname:short)", cwd=primary), "main")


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
        self.host.milestone(REPO, 1, "01 Kit", f"Epic: {REPO}#33")
        self.host.issue(REPO, 33, author, title="An epic", body=EPIC)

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
        self.epc("worktree", "add", "feat/x")
        self.epc("task", "start", "repo#12.2")
        lines = self.view("repo#12.2")
        section = lines.index("## `#12.2` `second` <n>")
        self.assertEqual(lines[section + 1 : section + 4], ["", "The second.", ""])
        self.assertEqual(lines[-2:], ["Decisions of owner/repo#12:", "- **one.** A Decision."])

    def test_epc_task_view_prints_the_features_and_the_epics_decisions(self) -> None:
        self.workspace("repo")
        self.epic()
        self.host.issue(
            REPO, 12, "alice", title="`feat/x`: a feature", body=BODY, milestone="01 Kit"
        )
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
                f"round 1 ({self.head('feat/x')}..{reviewed}):",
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
        self.host.issue(
            REPO, 12, "alice", title="`feat/x`: a feature", body=BODY, milestone="01 Kit"
        )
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
            "owner/repo#33 issue open mallory: opened by an author outside the core trust level; name an issue "
            "you or a writer opened as the epic",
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
            "worktree: none; once it clears, run `epc task unblock repo#12.2`",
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
        self.refused(
            "view",
            "repo#12.5",
            said="owner/repo#12 lists no task repo#12.5; its tasks: repo#12.1, repo#12.2; run "
            "`epc task add 12 --title <title>`",
        )

    def patch(self) -> None:
        self.workspace("repo")
        self.epc("worktree", "add", "fix/y")
        self.epc("task", "start", "repo#0.1", "fix/y")
        self.commit(self.checkout("repo#0.1", "fix/y"), "wip")

    def test_epc_task_view_repo_0_1_fix_y_prints_its_worktree_branch_and_review_range(self) -> None:
        self.patch()
        self.assertEqual(
            git("branch", "--show-current", cwd=self.checkout("repo#0.1", "fix/y")),
            "task/fix/y/repo-0.1",
        )
        self.assertEqual(
            self.view("repo#0.1", "fix/y"),
            [
                "repo#0.1 of fix/y",
                "pr: none",
                f"worktree: {self.checkout('repo#0.1', 'fix/y')}",
                "branch: task/fix/y/repo-0.1",
                f"range: {self.head('fix/y')}..{self.head('task/fix/y/repo-0.1')}",
            ],
        )
        self.assertEqual(self.view("repo#0.1")[0], "repo#0.1 of fix/y")
        self.assertEqual(self.host.writes, [])

    def test_epc_task_view_of_a_finished_patch_says_it_finished_naming_epc_plan_add_pr(
        self,
    ) -> None:
        self.patch()
        self.finish_patch("fix/y", "fix: y")
        pull = max(self.host.pulls[REPO])
        self.assertEqual(
            self.view("repo#0.1", "fix/y")[2],
            f"worktree: none; repo#0.1 is on fix/y; run `epc plan add <epic> --pr {pull}`",
        )

    def test_epc_task_view_repo_0_2_fix_y_refuses_naming_the_patchs_one_task(self) -> None:
        self.patch()
        self.refused(
            "view",
            "repo#0.2",
            "fix/y",
            said="fix/y has no feature issue in owner/repo, so its one task is repo#0.1; run "
            "`epc task finish repo#0.1 fix/y -m <message> --file <sections>`, then "
            "`epc plan add <epic> --pr <pr>`",
        )

    def test_epc_task_view_repo_0_1_fix_y_prints_the_decisions_of_the_epic_its_prs_epic_line_names(
        self,
    ) -> None:
        self.patch()
        self.epic()
        self.host.pull(
            REPO, 40, "alice", head="fix/y", draft=True, body="- Epic: #33\n\n## Needs attention\n"
        )
        lines = self.view("repo#0.1", "fix/y")
        self.assertEqual(lines[1], "pr: owner/repo#40")
        self.assertEqual(
            lines[-3:], ["", "Decisions of owner/repo#33:", "- **Epic rule.** The epic decides."]
        )


if __name__ == "__main__":
    unittest.main()
