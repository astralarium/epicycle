"""epc task add, edit, block and unblock (bin/epc, lib/epicycle/tasks.py): a task's line and section
on its feature issue, against a stub GitHub API on 127.0.0.1."""

import json
import unittest

from test_tracking import REPO, HostCase, git

ISSUE = f"/repos/{REPO}/issues/12"
COMMIT = "0123456789ab"
LINES = f"- [x] repo#12.1 First: {COMMIT}\n- [ ] repo#12.2 Second: Planned"
SECTIONS = "## repo#12.1 First\n\nThe first.\n\n## repo#12.2 Second\n\nThe second.\n"
BODY = f"- Epic: #33\n\n## Tasks\n\n{LINES}\n\n## Decisions\n\n- **one.** A Decision.\n\n{SECTIONS}"
PATCH_FIX = "give the patch a feature issue: epc plan add <epic> --pr <pr>"


class TaskCase(HostCase):
    def feature(self, body=BODY):
        """A workspace of repo whose feature issue 12, of feat/x, holds body."""
        self.workspace("repo")
        self.feature_issue(body=body, number=12)

    def refused(self, *args, said):
        run = self.epc("task", *args, ok=False)
        self.assertEqual((run.returncode, run.stderr), (1, f"epc task {args[0]}: {said}\n"), run.stdout)
        self.assertNotIn("Traceback", run.stderr)

    def section(self, name, text):
        path = self.ws / name
        path.write_text(text)
        return str(path)

    def unwritten(self):
        self.assertEqual([path for path, _ in self.host.writes if path == ISSUE], [])


class TaskAddTest(TaskCase):
    def test_epc_task_add_12_title_fix_x_writes_the_planned_line_after_the_last_task_line_and_prints_repo_12_3(self):
        self.feature()
        run = self.epc("task", "add", "12", "--title", "Fix x")
        self.assertEqual(run.stdout, "repo#12.3\n")
        self.assertEqual(self.body(ISSUE), BODY.replace(LINES, LINES + "\n- [ ] repo#12.3 Fix x: Planned"))

    def test_epc_task_add_after_repo_12_1_places_the_line_and_the_section_after_repo_12_1s_numbered_after_the_last_task(
            self):
        noted = BODY.replace(f"{COMMIT}\n", f"{COMMIT}\n  - a note on the first\n")
        self.feature(noted)
        path = self.section("fix.md", "Fix the x.\n")
        run = self.epc("task", "add", "12", "--after", "repo#12.1", "--title", "Fix x", "--file", path)
        self.assertEqual(run.stdout, "repo#12.3\n")
        self.assertEqual(self.body(ISSUE), noted.replace(
            "first\n", "first\n- [ ] repo#12.3 Fix x: Planned\n").replace(
            "The first.\n", "The first.\n\n## repo#12.3 Fix x\n\nFix the x.\n"))

    def test_epc_task_add_file_writes_the_section_repo_12_3_fix_x_holding_the_files_text(self):
        self.feature(BODY + "\n## Notes\n\nA note.\n")
        path = self.section("fix.md", "\nFix the x:\n\n- in a.\n\n```\n# a comment\n```\n\n")
        self.epc("task", "add", "feat/x", "--title", "Fix x", "--file", path)
        self.assertEqual(self.body(ISSUE), BODY.replace(LINES, LINES + "\n- [ ] repo#12.3 Fix x: Planned")
                         + "\n## repo#12.3 Fix x\n\nFix the x:\n\n- in a.\n\n```\n# a comment\n```\n"
                         + "\n## Notes\n\nA note.\n")

    def test_epc_task_add_to_a_body_without_tasks_keeps_its_final_line_end(self):
        self.feature("- Epic: #33\n")
        self.epc("task", "add", "12", "--title", "Fix x")
        self.assertEqual(self.body(ISSUE), "- Epic: #33\n\n## Tasks\n\n- [ ] repo#12.1 Fix x: Planned\n")

    def test_a_rerun_of_epc_task_add_refuses_naming_the_task_it_added(self):
        self.feature()
        self.epc("task", "add", "12", "--title", "Fix x")
        self.refused("add", "12", "--title", "Fix x",
                     said="owner/repo#12 lists the open task repo#12.3 Fix x; re-plan it: "
                          "epc task edit repo#12.3 --file <section>, or pass another title")
        self.assertEqual(self.body(ISSUE), BODY.replace(LINES, LINES + "\n- [ ] repo#12.3 Fix x: Planned"))

    def test_epc_task_add_takes_a_title_an_open_task_of_another_repo_holds(self):
        lines = LINES + "\n- [ ] lib#12.1 Fix x: Planned"
        self.feature(BODY.replace(LINES, lines))
        self.assertEqual(self.epc("task", "add", "12", "--title", "Fix x").stdout, "repo#12.3\n")
        self.assertEqual(self.body(ISSUE), BODY.replace(LINES, lines + "\n- [ ] repo#12.3 Fix x: Planned"))

    def test_the_task_commands_refuse_an_origin_on_a_host_epc_has_no_provider_for(self):
        self.feature()
        data = json.loads((self.ws / "epicycle.json").read_text())
        data["repos"]["repo"]["remotes"]["origin"] = "https://git.example.invalid/owner/repo.git"
        (self.ws / "epicycle.json").write_text(json.dumps(data))
        said = ("the origin of repo is on a host epc has no provider for; epc task takes a repo whose origin is on a "
                "host epc supports: GitHub")
        for args in (("add", "12", "--title", "Fix x"), ("add", "feat/x", "--title", "Fix x"),
                     ("block", "repo#12.2", "30")):
            with self.subTest(args=args):
                self.refused(*args, said=said)

    def test_epc_task_add_refuses_an_after_task_the_issue_lacks_naming_its_tasks(self):
        self.feature()
        self.refused("add", "12", "--after", "repo#12.9", "--title", "Fix x",
                     said="owner/repo#12 lists no task repo#12.9; its tasks: repo#12.1, repo#12.2; pass one of them")
        self.unwritten()

    def test_epc_task_add_refuses_a_file_holding_a_or_heading_an_empty_title_and_a_title_of_two_lines(self):
        self.feature()
        for text in ("# Fix\n\nThe x.\n", "The x.\n\n## More\n"):
            with self.subTest(text=text):
                path = self.section("fix.md", text)
                heading = text.splitlines()[0] if text.startswith("#") else "## More"
                self.refused("add", "12", "--title", "Fix x", "--file", path,
                             said=f"--file {path} holds the heading {heading!r}; the task's heading is epc's: "
                                  "make it ### or lower")
        for title in ("", " ", "Fix\nx"):
            with self.subTest(title=title):
                self.refused("add", "12", "--title", title, said=f"--title takes the task's title, one line: {title!r}")
        self.unwritten()

    def test_epc_task_add_refuses_a_pr_a_closed_issue_and_an_issue_whose_title_names_no_branch(self):
        self.feature()
        self.host.pull(REPO, 13, "alice", head="feat/x", body="- Closes #12")
        self.host.issue(REPO, 14, "alice", title="`feat/y`: a feature", state="closed")
        self.host.issue(REPO, 15, "alice", title="A plain issue")
        self.host.pull(REPO, 16, "alice", head="feat/z")
        for item, said in (("13", "owner/repo#13 is a PR; name its feature issue: epc task add 12"),
                           ("16", "owner/repo#16 is a PR; name its feature issue, or its branch: epc task add feat/z"),
                           ("owner/repo#16", "owner/repo#16 is a PR; name its feature issue"),
                           ("14", "owner/repo#14 is closed; a task takes an open feature issue: reopen it"),
                           ("15", 'the title of owner/repo#15 names no branch; title it "`<type>/<slug>`: <summary>"')):
            with self.subTest(item=item):
                self.refused("add", item, "--title", "Fix x", said=said)
        self.assertEqual(self.host.writes, [])

    def test_epc_task_add_fix_y_refuses_a_patchs_branch_naming_epc_plan_add_epic_pr_pr(self):
        self.feature()
        self.refused("add", "fix/y", "--title", "Fix y",
                     said=f"fix/y has no feature issue in owner/repo: a patch's one task is repo#0.1; {PATCH_FIX}")
        self.assertEqual(self.host.writes, [])

    def test_epc_task_add_numbers_a_new_task_after_a_cancelled_one(self):
        lines = LINES + "\n- ~~repo#12.3 Third~~: Cancelled: the second covers it"
        self.feature(BODY.replace(LINES, lines))
        self.assertEqual(self.epc("task", "add", "12", "--title", "Fix x").stdout, "repo#12.4\n")
        self.assertEqual(self.body(ISSUE), BODY.replace(LINES, lines + "\n- [ ] repo#12.4 Fix x: Planned"))


class TaskEditTest(TaskCase):
    def test_epc_task_edit_repo_12_3_title_fix_y_rewrites_its_line_and_heading_and_file_its_sections_text(self):
        self.feature(BODY.replace(LINES, LINES + "\n- [ ] repo#12.3 Fix x: Planned") + "\n## repo#12.3 Fix x\n\nOld.\n")
        run = self.epc("task", "edit", "repo#12.3", "--title", "Fix y")
        self.assertEqual(run.stdout, "owner/repo#12 task repo#12.3: edited\n")
        self.assertEqual(self.body(ISSUE),
                         BODY.replace(LINES, LINES + "\n- [ ] repo#12.3 Fix y: Planned")
                         + "\n## repo#12.3 Fix y\n\nOld.\n")
        self.epc("task", "edit", "repo#12.3", "--file", self.section("new.md", "New.\n\nMore.\n"))
        self.assertEqual(self.body(ISSUE), BODY.replace(LINES, LINES + "\n- [ ] repo#12.3 Fix y: Planned")
                         + "\n## repo#12.3 Fix y\n\nNew.\n\nMore.\n")

    def test_epc_task_edit_rewrites_an_in_progress_tasks_section_and_keeps_its_status_line(self):
        started = "- [ ] repo#12.2 Second: In progress (`task/feat/x/repo-12.2`)"
        self.feature(BODY.replace("- [ ] repo#12.2 Second: Planned", started))
        self.epc("task", "edit", "repo#12.2", "--file", self.section("new.md", "The second, rescoped.\n"))
        self.assertEqual(self.body(ISSUE), BODY.replace("- [ ] repo#12.2 Second: Planned", started)
                         .replace("The second.", "The second, rescoped."))

    def test_epc_task_edit_refuses_a_checked_task_and_a_cancelled_one(self):
        self.feature(BODY.replace(LINES, LINES + "\n- ~~repo#12.3 Third~~: Cancelled: covered"))
        self.refused("edit", "repo#12.1", "--title", "Other",
                     said=f"repo#12.1 is checked, landed as {COMMIT}; a landed task stays: for more work, "
                          "epc task add 12 --title <title>")
        self.refused("edit", "repo#12.3", "--title", "Other",
                     said="repo#12.3 is Cancelled: covered; nothing to edit: for its work, "
                          "epc task add 12 --title <title>")
        self.unwritten()

    def test_epc_task_edit_reads_a_checked_or_struck_line_without_a_status_by_its_rank(self):
        self.feature(BODY.replace(LINES, LINES + "\n- [x] repo#12.3 Third\n- ~~repo#12.4 Fourth~~:"))
        self.refused("edit", "repo#12.3", "--title", "Other",
                     said="repo#12.3 is checked; a landed task stays: for more work, epc task add 12 --title <title>")
        self.refused("edit", "repo#12.4", "--title", "Other",
                     said="repo#12.4 is cancelled; nothing to edit: for its work, epc task add 12 --title <title>")
        self.unwritten()

    def test_epc_task_edit_in_a_workspace_of_several_repos_names_the_issue_by_its_owner_and_repo(self):
        self.workspace("repo", "lib")
        self.feature_issue(body=BODY, number=12)
        self.refused("edit", "repo#12.1", "--title", "Other",
                     said=f"repo#12.1 is checked, landed as {COMMIT}; a landed task stays: for more work, "
                          "epc task add owner/repo#12 --title <title>")

    def test_epc_task_edit_file_keeps_the_heading_and_title_renders_a_line_without_a_status_planned(self):
        lines = LINES + "\n- [ ] repo#12.3 Fix x"
        self.feature(BODY.replace(LINES, lines) + "\n## repo#12.3 Fix the x\n\nOld.\n")
        self.epc("task", "edit", "repo#12.3", "--file", self.section("new.md", "New.\n"))
        self.assertEqual(self.body(ISSUE), BODY.replace(LINES, lines) + "\n## repo#12.3 Fix the x\n\nNew.\n")
        self.epc("task", "edit", "repo#12.3", "--title", "Fix y")
        self.assertEqual(self.body(ISSUE), BODY.replace(LINES, LINES + "\n- [ ] repo#12.3 Fix y: Planned")
                         + "\n## repo#12.3 Fix y\n\nNew.\n")


class TaskBlockTest(TaskCase):
    def test_epc_task_block_repo_12_2_30_sets_its_status_blocked_by_30_and_epc_sync_leaves_it(self):
        self.feature()
        self.epc("worktree", "add", "feat/x")
        self.epc("worktree", "add", "--task", "repo#12.2", "feat/x")
        run = self.epc("task", "block", "repo#12.2", "30")
        self.assertEqual(run.stdout, "owner/repo#12 task repo#12.2: Blocked by #30\n")
        blocked = BODY.replace("repo#12.2 Second: Planned", "repo#12.2 Second: Blocked by #30")
        self.assertEqual(self.body(ISSUE), blocked)
        self.epc("sync")
        self.assertEqual(self.body(ISSUE), blocked)

    def test_epc_task_block_repo_12_2_31_of_a_task_blocked_by_30_sets_blocked_by_31(self):
        self.feature(BODY.replace("Second: Planned", "Second: Blocked by #30"))
        self.epc("task", "block", "repo#12.2", "31")
        self.assertEqual(self.body(ISSUE), BODY.replace("Second: Planned", "Second: Blocked by #31"))

    def test_epc_task_block_refuses_a_checked_task_naming_its_commit_a_cancelled_task_and_a_patchs_task_naming_epc_plan_add(
            self):
        self.feature(BODY.replace(LINES, LINES + "\n- ~~repo#12.3 Third~~: Cancelled: covered"))
        self.refused("block", "repo#12.1", "30",
                     said=f"repo#12.1 is checked, landed as {COMMIT}; a landed task stays: for more work, "
                          "epc task add 12 --title <title>")
        self.refused("block", "repo#12.3", "30",
                     said="repo#12.3 is Cancelled: covered; nothing to block: for its work, "
                          "epc task add 12 --title <title>")
        self.refused("block", "repo#0.1", "30", said=f"repo#0.1 is a patch's task, which has no line; {PATCH_FIX}")
        self.unwritten()

    def test_epc_task_block_refuses_the_tasks_own_feature_issue(self):
        self.feature()
        for item in ("12", "owner/repo#12"):
            with self.subTest(item=item):
                self.refused("block", "repo#12.2", item,
                             said=f"{item} is owner/repo#12, the feature issue of repo#12.2; "
                                  "name the issue that blocks it")
        self.unwritten()

    def test_epc_task_block_names_an_item_of_another_repo_by_its_owner_and_repo(self):
        self.feature()
        self.epc("task", "block", "repo#12.2", "owner/lib#4")
        self.assertEqual(self.body(ISSUE), BODY.replace("Second: Planned", "Second: Blocked by owner/lib#4"))


class TaskUnblockTest(TaskCase):
    def test_epc_task_unblock_sets_in_progress_where_the_workspace_holds_the_task_branch_else_planned(self):
        self.feature(BODY.replace("Second: Planned", "Second: Blocked by #30"))
        self.assertEqual(self.epc("task", "unblock", "repo#12.2").stdout, "owner/repo#12 task repo#12.2: Planned\n")
        self.assertEqual(self.body(ISSUE), BODY)
        self.epc("task", "block", "repo#12.2", "30")
        git("branch", "task/feat/x/repo-12.2", cwd=self.ws / "main" / "repo")
        self.epc("task", "unblock", "repo#12.2")
        self.assertEqual(self.body(ISSUE),
                         BODY.replace("Second: Planned", "Second: In progress (`task/feat/x/repo-12.2`)"))

    def test_epc_task_unblock_refuses_a_task_that_is_not_blocked(self):
        self.feature()
        self.refused("unblock", "repo#12.2", said="repo#12.2 reads Planned, no Blocked by; nothing to unblock")
        self.unwritten()


if __name__ == "__main__":
    unittest.main()
