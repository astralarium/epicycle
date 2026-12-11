"""epc plan post against a stub GitHub API on 127.0.0.1."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
GITCONFIG = ROOT / "tests" / "fixtures" / "gitconfig"
sys.path.insert(0, str(HERE))
from hoststub import HostStub  # noqa: E402

REPO = "owner/repo"
OTHER = "owner/other"
EPIC = f"{REPO}#33"
MARK = "<!-- epc-lists -->"
SUMMARY = "Post a plan's feature issues"


class PlanPostTest(unittest.TestCase):
    def setUp(self):
        self.host = HostStub().__enter__()
        self.addCleanup(self.host.__exit__)
        self.scratch = Path(tempfile.mkdtemp(prefix="epicycle-"))
        self.addCleanup(subprocess.run, ["rm", "-rf", str(self.scratch)])
        self.host.repo(REPO)
        self.host.permission(REPO, "alice", "write")
        (self.scratch / "epicycle.json").write_text(json.dumps({"repos": {
            "repo": {"remotes": {"origin": f"https://github.com/{REPO}.git"}}}}))
        self.host.milestone(REPO, 1, "01 Kit", f"The kit.\r\nEpic: {EPIC}")
        self.host.milestone(REPO, 2, "02 Other", f"Epic: {REPO}#40")
        self.host.issue(REPO, 33, "alice", title="The epic", body="## Aim\n\nThe aim.", milestone="01 Kit")
        self.host.issue(REPO, 12, "alice", title="`feat/old`: an old feature", milestone="01 Kit")
        self.host.issue(REPO, 13, "alice", title="`feat/next`: a later feature", milestone="01 Kit")
        self.host.sub_issues(REPO, 33, (REPO, 12), (REPO, 13))

    def epc(self, *args, ok=True):
        env = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "EPICYCLE_", "GH_"))}
        env.update(GIT_CONFIG_GLOBAL=str(GITCONFIG), GIT_CONFIG_NOSYSTEM="1", **self.host.env())
        run = subprocess.run([sys.executable, "-B", str(ROOT / "bin" / "epc"), *args], cwd=self.scratch,
                             env=env, capture_output=True, text=True, timeout=60)
        if ok:
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        return run

    def file(self, name, title, base="- Base: `main`", rest="## Tasks\n\n- [ ] N.1 The first: Planned\n"):
        text = f"{title}\n\n" + (f"{base}\n\n" if base else "") + rest
        (self.scratch / name).write_text(text)
        return name

    def post(self, *args, ok=True):
        return self.epc("plan", "post", EPIC, *args, ok=ok)

    def entry(self, number):
        return self.host.issues[REPO][number]

    def subs(self):
        return [number for _, number in self.host.subs[(REPO, 33)]]

    def issue_posts(self):
        return [data for path, data in self.host.writes if path == f"/repos/{REPO}/issues"]

    def test_epc_plan_post_posts_each_file_as_an_issue_titled_by_its_first_line_in_the_order_given(self):
        files = self.file("b.md", "`feat/b`: the second"), self.file("a.md", "`feat/a`: the first")
        out = self.post(*files).stdout
        self.assertEqual(self.entry(34)["title"], "`feat/b`: the second")
        self.assertEqual(self.entry(35)["title"], "`feat/a`: the first")
        self.assertEqual(self.entry(34)["body"],
                         "- Epic: #33\n- Base: `main`\n\n## Tasks\n\n- [ ] 34.1 The first: Planned\n")
        self.assertIn(f"{REPO}#34 posted: `feat/b`: the second", out)

    def test_epc_plan_post_puts_each_issue_in_the_milestone_naming_the_epic_as_the_epics_last_sub_issue(self):
        self.post(self.file("a.md", "`feat/a`: one"), self.file("b.md", "`feat/b`: two"))
        self.assertEqual([self.entry(n)["milestone"]["title"] for n in (34, 35)], ["01 Kit", "01 Kit"])
        self.assertEqual(self.subs(), [12, 13, 34, 35])

    def test_epc_plan_post_places_the_issues_ahead_of_the_sub_issue_before_names(self):
        self.post("--before", "13", self.file("a.md", "`feat/a`: one"), self.file("b.md", "`feat/b`: two"))
        self.assertEqual(self.subs(), [12, 34, 35, 13])

    def test_epc_plan_post_sets_the_feature_issue_type_where_the_host_offers_it_and_posts_without_one_where_it_offers_none(
            self):
        self.post(self.file("a.md", "`feat/a`: one"))
        self.assertNotIn("type", self.issue_posts()[-1])
        self.host.issue_types(REPO, "Bug", "Feature")
        self.post(self.file("b.md", "`feat/b`: two"))
        self.assertEqual(self.issue_posts()[-1]["type"], "Feature")
        self.assertEqual(self.entry(35)["type"], {"name": "Feature"})

    def test_epc_plan_post_reads_the_issue_types_from_the_repos_own_list(self):
        self.host.issue_types(REPO, "Feature")
        self.post(self.file("a.md", "`feat/a`: one"))
        self.assertIn(f"/repos/{REPO}/issue-types", self.host.requests)
        self.assertEqual([path for path in self.host.requests if path.startswith("/orgs/")], [])

    def assert_refused(self, run, *said):
        self.assertEqual(run.returncode, 1)
        self.assertEqual(len(run.stderr.splitlines()), 1, run.stderr)
        for text in said:
            self.assertIn(text, run.stderr)
        self.assertEqual(self.issue_posts(), [])
        self.assertEqual(self.subs(), [12, 13])

    def test_epc_plan_post_refuses_posting_nothing_a_file_whose_body_holds_no_base_line(self):
        run = self.post(self.file("a.md", "`feat/a`: one"), self.file("b.md", "`feat/b`: two", base=None), ok=False)
        self.assert_refused(run, "b.md", "Base line")

    def test_epc_plan_post_keeps_a_base_line_naming_an_issue_or_a_branch_it_has_not_posted(self):
        self.post(self.file("a.md", "`feat/a`: one", base="- Base: #12"),
                  self.file("b.md", "`feat/b`: two", base="- Base: `feat/elsewhere`"))
        self.assertTrue(self.entry(34)["body"].startswith("- Epic: #33\n- Base: #12\n"))
        self.assertTrue(self.entry(35)["body"].startswith("- Epic: #33\n- Base: `feat/elsewhere`\n"))

    def test_epc_plan_post_refuses_a_file_whose_title_holds_no_branch_posting_nothing(self):
        run = self.post(self.file("a.md", "`feat/a`: one"), self.file("b.md", "A feature"), ok=False)
        self.assert_refused(run, "b.md", "names no branch")

    def test_epc_plan_post_refuses_a_file_whose_branch_has_an_open_feature_issue_posting_nothing(self):
        run = self.post(self.file("a.md", "`feat/a`: one"), self.file("b.md", "`feat/old`: again"), ok=False)
        self.assert_refused(run, "b.md", f"{REPO}#12", "--close")

    def test_epc_plan_post_posts_a_file_whose_branchs_open_feature_issue_is_a_close_item(self):
        self.post("--close", "12", self.file("a.md", "`feat/old`: again"))
        self.assertEqual(self.entry(34)["title"], "`feat/old`: again")

    def test_epc_plan_post_writes_each_issues_number_into_its_bodys_task_ids_in_place_of_n(self):
        rest = "## Tasks\n\n- [ ] N.1 One: Planned\n- [ ] N.2 Two: Planned\n\n## N.1 One\n\nSee N.2; keep FN.1 and N.x.\n"
        self.post(self.file("a.md", "`feat/a`: one", rest=rest))
        self.assertEqual(self.entry(34)["body"],
                         "- Epic: #33\n- Base: `main`\n\n## Tasks\n\n- [ ] 34.1 One: Planned\n- [ ] 34.2 Two: Planned\n\n"
                         "## 34.1 One\n\nSee 34.2; keep FN.1 and N.x.\n")

    def test_epc_plan_post_leaves_an_n_k_inside_a_code_span_or_a_fenced_block_as_written(self):
        rest = ("## N.1 One\n\nRun `N.1` and ``a ` N.2``, then N.3 and `N.4\n\n"
                "```\nN.5\n```\n\n~~~~\nN.6\n```\nN.7\n~~~~\nN.8\n")
        self.post(self.file("a.md", "`feat/a`: one", rest=rest))
        self.assertEqual(self.entry(34)["body"],
                         "- Epic: #33\n- Base: `main`\n\n## 34.1 One\n\nRun `N.1` and ``a ` N.2``, then 34.3 and `34.4\n\n"
                         "```\nN.5\n```\n\n~~~~\nN.6\n```\nN.7\n~~~~\n34.8\n")

    def test_epc_plan_post_writes_each_features_epic_line(self):
        self.post(self.file("a.md", "`feat/a`: one", base="- Epic: #<n>\n- Base: `main`"),
                  self.file("b.md", "`feat/b`: two"),
                  self.file("c.md", "`feat/c`: three", base="Epic: #<n>\n- Base: `main`"))
        for number in (34, 35, 36):
            with self.subTest(number=number):
                self.assertEqual(self.entry(number)["body"].splitlines()[:2], ["- Epic: #33", "- Base: `main`"])

    def test_epc_plan_post_turns_a_later_files_base_line_naming_a_posted_branch_into_that_issues_number(self):
        self.post(self.file("a.md", "`feat/a`: one"), self.file("b.md", "`feat/b`: two", base="- Base: `feat/a`"),
                  self.file("c.md", "`feat/c`: three", base="- Base: feat/b (merge order)"))
        self.assertTrue(self.entry(35)["body"].startswith("- Epic: #33\n- Base: #34\n"))
        self.assertTrue(self.entry(36)["body"].startswith("- Epic: #33\n- Base: #35 (merge order)\n"))

    def test_epc_plan_post_closes_each_close_item_as_not_planned_with_a_comment_naming_the_posted_issues(self):
        self.post("--close", "12", "--close", f"{REPO}#13", self.file("a.md", "`feat/a`: one"),
                  self.file("b.md", "`feat/b`: two"))
        for number in (12, 13):
            with self.subTest(number=number):
                self.assertEqual((self.entry(number)["state"], self.entry(number)["state_reason"]),
                                 ("closed", "not_planned"))
                comments = self.host.answers[f"/repos/{REPO}/issues/{number}/comments"]
                self.assertEqual([comment["body"] for comment in comments], ["Superseded by #34, #35."])

    def test_epc_plan_post_closes_an_item_named_twice_by_close_once(self):
        self.post("--close", "12", "--close", f"{REPO}#12", self.file("a.md", "`feat/a`: one"))
        comments = self.host.answers[f"/repos/{REPO}/issues/12/comments"]
        self.assertEqual([comment["body"] for comment in comments], ["Superseded by #34."])
        self.assertEqual(len([path for path, _ in self.host.writes if path == f"/repos/{REPO}/issues/12"]), 1)
        self.assertEqual(self.subs(), [13, 34])

    def test_epc_plan_post_removes_each_close_item_from_the_epics_sub_issues(self):
        self.post("--close", "12", self.file("a.md", "`feat/a`: one"))
        self.assertEqual(self.subs(), [13, 34])

    def test_epc_plan_post_refreshes_the_epics_lists(self):
        out = self.post(self.file("a.md", "`feat/a`: one")).stdout
        body = self.entry(33)["body"]
        lists = body[body.index(MARK):]
        self.assertIn("1. #12\n2. #13\n3. #34", lists)
        self.assertIn(f"{EPIC} refreshed", out)

    def test_epc_plan_post_stops_at_a_failed_host_step_naming_the_issues_posted_and_the_files_left(self):
        create = self.host.server.posts[f"/repos/{REPO}/issues"]
        calls = []

        def failing(data):
            calls.append(data)
            return (500, {"message": "boom"}) if len(calls) == 2 else create(data)
        self.host.server.posts[f"/repos/{REPO}/issues"] = failing
        run = self.post(self.file("a.md", "`feat/a`: one"), self.file("b.md", "`feat/b`: two"),
                        self.file("c.md", "`feat/c`: three"), ok=False)
        self.assertEqual(run.returncode, 1)
        self.assertEqual(len(run.stderr.splitlines()), 1, run.stderr)
        self.assertIn("posting b.md failed: ", run.stderr)
        self.assertIn(f"; posted {REPO}#34; still to do: files left b.md, c.md; "
                      f"rerun epc plan post {EPIC} a.md b.md c.md\n", run.stderr)
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.subs(), [12, 13, 34])
        self.assertNotIn(MARK, self.entry(33)["body"])

    def test_a_rerun_after_a_failed_post_links_the_base_of_a_feature_posted_earlier_and_closes_the_close_items_naming_every_issue_of_the_plan(
            self):
        create = self.host.server.posts[f"/repos/{REPO}/issues"]
        calls = []

        def failing(data):
            calls.append(data)
            return (500, {"message": "boom"}) if len(calls) == 2 else create(data)
        self.host.server.posts[f"/repos/{REPO}/issues"] = failing
        args = ("--close", "12", self.file("a.md", "`feat/a`: one"),
                self.file("b.md", "`feat/b`: two", base="- Base: `feat/a`"),
                self.file("c.md", "`feat/c`: three", base="- Base: `feat/b`"))
        self.post(*args, ok=False)
        self.assertEqual(self.entry(12)["state"], "open")
        self.host.server.posts[f"/repos/{REPO}/issues"] = create
        out = self.post(*args).stdout
        self.assertIn(f"{REPO}#34 posted: `feat/a`: one", out)
        self.assertEqual([data["title"] for data in self.issue_posts()],
                         ["`feat/a`: one", "`feat/b`: two", "`feat/b`: two", "`feat/c`: three"])
        self.assertTrue(self.entry(35)["body"].startswith("- Epic: #33\n- Base: #34\n"))
        self.assertTrue(self.entry(36)["body"].startswith("- Epic: #33\n- Base: #35\n"))
        self.assertEqual(self.subs(), [13, 34, 35, 36])
        self.assertEqual((self.entry(12)["state"], self.entry(12)["state_reason"]), ("closed", "not_planned"))
        comments = self.host.answers[f"/repos/{REPO}/issues/12/comments"]
        self.assertEqual([comment["body"] for comment in comments], ["Superseded by #34, #35, #36."])

    def test_a_rerun_after_a_failed_close_closes_each_item_once(self):
        self.host.refuse(f"/repos/{REPO}/issues/13/comments")
        args = ("--close", "12", "--close", "13", self.file("a.md", "`feat/a`: one"))
        self.post(*args, ok=False)
        self.host.refuse(f"/repos/{REPO}/issues/13/comments", None)
        self.post(*args)
        self.assertEqual(len(self.issue_posts()), 1)
        for number in (12, 13):
            with self.subTest(number=number):
                self.assertEqual(self.entry(number)["state"], "closed")
                comments = self.host.answers[f"/repos/{REPO}/issues/{number}/comments"]
                self.assertEqual([comment["body"] for comment in comments], ["Superseded by #34."])
        self.assertEqual(self.subs(), [34])

    def test_a_rerun_after_a_failed_post_whose_before_item_is_a_close_item_finishes_the_post(self):
        self.host.issue(REPO, 14, "alice", title="`feat/last`: the last feature", milestone="01 Kit")
        self.host.sub_issues(REPO, 33, (REPO, 12), (REPO, 13), (REPO, 14))
        self.host.refuse(f"/repos/{REPO}/issues/14/comments")
        args = ("--before", "13", "--close", "13", "--close", "14",
                self.file("a.md", "`feat/a`: one"), self.file("b.md", "`feat/b`: two"))
        self.post(*args, ok=False)
        self.assertEqual(self.subs(), [12, 34, 35, 14])
        self.host.refuse(f"/repos/{REPO}/issues/14/comments", None)
        self.post(*args)
        self.assertEqual(len(self.issue_posts()), 2)
        self.assertEqual(self.subs(), [12, 34, 35])
        for number in (13, 14):
            with self.subTest(number=number):
                self.assertEqual((self.entry(number)["state"], self.entry(number)["state_reason"]),
                                 ("closed", "not_planned"))
        self.assertIn(MARK, self.entry(33)["body"])

    def test_a_rerun_after_a_post_that_failed_at_an_items_close_comments_on_it_once(self):
        self.host.refuse(f"/repos/{REPO}/issues/12")
        args = ("--close", "12", self.file("a.md", "`feat/a`: one"))
        self.post(*args, ok=False)
        self.assertEqual(self.entry(12)["state"], "open")
        self.host.refuse(f"/repos/{REPO}/issues/12", None)
        self.post(*args)
        self.assertEqual(self.entry(12)["state"], "closed")
        comments = self.host.answers[f"/repos/{REPO}/issues/12/comments"]
        self.assertEqual([comment["body"] for comment in comments], ["Superseded by #34."])

    def test_epc_plan_post_refuses_a_before_item_outside_the_sub_issues_while_a_file_is_left_to_place(self):
        self.host.sub_issues(REPO, 33, (REPO, 12))
        run = self.post("--before", "13", "--close", "13", self.file("a.md", "`feat/a`: one"), ok=False)
        self.assertEqual(run.returncode, 1)
        self.assertIn(f"--before {REPO}#13 names no sub-issue of {EPIC}", run.stderr)
        self.assertEqual(self.issue_posts(), [])

    def test_a_rerun_after_a_failed_sub_issue_step_places_the_issue_posted_earlier(self):
        self.host.refuse(f"/repos/{REPO}/issues/33/sub_issues")
        args = (self.file("a.md", "`feat/a`: one"), self.file("b.md", "`feat/b`: two"))
        self.post(*args, ok=False)
        self.host.refuse(f"/repos/{REPO}/issues/33/sub_issues", None)
        self.post(*args)
        self.assertEqual(len(self.issue_posts()), 2)
        self.assertEqual(self.subs(), [12, 13, 34, 35])

    def test_epc_plan_post_refuses_a_file_whose_branch_has_an_open_feature_issue_of_its_title_holding_another_body(
            self):
        run = self.post(self.file("a.md", "`feat/old`: an old feature"), ok=False)
        self.assert_refused(run, "a.md", f"{REPO}#12", "--close")

    def test_epc_plan_post_refuses_a_file_whose_branch_has_an_open_issue_titled_as_it_outside_the_epics_milestone(
            self):
        self.host.issue(REPO, 20, "alice", title="`feat/a`: one", milestone="02 Other")
        run = self.post(self.file("a.md", "`feat/a`: one"), ok=False)
        self.assert_refused(run, "a.md", f"{REPO}#20")

    def test_a_failed_sub_issue_step_names_the_posted_issue_lacking_its_place_and_the_rerun_of_the_files_left(self):
        self.host.refuse(f"/repos/{REPO}/issues/33/sub_issues")
        run = self.post(self.file("a.md", "`feat/a`: one"), self.file("b.md", "`feat/b`: two"), ok=False)
        self.assertEqual(run.returncode, 1)
        self.assertEqual(len(run.stderr.splitlines()), 1, run.stderr)
        self.assertIn(f"{REPO}#34: its place among {EPIC}'s sub-issues failed: ", run.stderr)
        self.assertIn(f"; posted {REPO}#34; still to do: {REPO}#34 lacks its place among {EPIC}'s sub-issues; "
                      f"files left b.md; rerun epc plan post {EPIC} a.md b.md\n", run.stderr)
        self.assertEqual(self.entry(34)["body"].splitlines()[-1], "- [ ] 34.1 The first: Planned")
        self.assertEqual(len(self.issue_posts()), 1)

    def test_a_failed_comment_step_names_each_close_step_left_and_the_epic_refresh(self):
        self.host.refuse(f"/repos/{REPO}/issues/12/comments")
        run = self.post("--close", "12", "--close", "13", self.file("a.md", "`feat/a`: one"), ok=False)
        self.assertEqual(run.returncode, 1)
        self.assertEqual(len(run.stderr.splitlines()), 1, run.stderr)
        self.assertIn(f"{REPO}#12: the comment naming the posted issues failed: ", run.stderr)
        removal = f"its removal from {EPIC}'s sub-issues"
        self.assertIn(f"; posted {REPO}#34; still to do: "
                      f"{REPO}#12 lacks the comment naming the posted issues, its close as not planned, {removal}; "
                      f"{REPO}#13 lacks the comment naming the posted issues, its close as not planned, {removal}; "
                      f"{EPIC} lacks its lists: epc epic refresh {EPIC}; "
                      f"rerun epc plan post {EPIC} --close {REPO}#12 --close {REPO}#13 a.md\n", run.stderr)
        self.assertEqual(self.entry(12)["state"], "open")
        self.assertEqual(self.subs(), [12, 13, 34])

    def test_epc_plan_post_refuses_posting_nothing_an_epic_opened_by_an_author_without_write_access_or_a_pr(self):
        self.host.issue(REPO, 33, "bob", title="The epic", milestone="01 Kit")
        self.host.permission(REPO, "bob", "read")
        run = self.post(self.file("a.md", "`feat/a`: one"), ok=False)
        self.assert_refused(run, "without write access")
        self.host.pull(REPO, 33, "alice", head="feat/epic", milestone="01 Kit")
        run = self.post(self.file("a.md", "`feat/a`: one"), ok=False)
        self.assert_refused(run, "is a PR")

    def test_epc_plan_post_refuses_two_files_naming_one_branch_posting_nothing(self):
        run = self.post(self.file("a.md", "`feat/a`: one"), self.file("b.md", "`feat/a`: again"), ok=False)
        self.assert_refused(run, "a.md and b.md each name feat/a")

    def test_epc_plan_post_refuses_an_epic_named_by_a_closed_milestone_alone_posting_nothing(self):
        self.host.milestones[REPO][0]["state"] = "closed"
        run = self.post(self.file("a.md", "`feat/a`: one"), ok=False)
        self.assert_refused(run, f"a.md: {REPO} has no open milestone naming {EPIC}")

    def test_epc_plan_post_counts_an_open_feature_issue_only_from_an_author_with_write_access(self):
        self.host.issue(REPO, 20, "bob", title="`feat/a`: a claim")
        self.host.permission(REPO, "bob", "read")
        self.post(self.file("a.md", "`feat/a`: one"))
        self.assertEqual(self.entry(34)["title"], "`feat/a`: one")

    def test_epc_plan_post_refuses_a_before_naming_no_sub_issue_posting_nothing(self):
        run = self.post("--before", "20", self.file("a.md", "`feat/a`: one"), ok=False)
        self.assert_refused(run, "--before owner/repo#20 names no sub-issue")

    def test_epc_plan_post_refuses_a_close_pr_posting_nothing(self):
        self.host.pull(REPO, 20, "alice", head="feat/x")
        run = self.post("--close", "20", self.file("a.md", "`feat/a`: one"), ok=False)
        self.assert_refused(run, f"--close {REPO}#20 is a PR")

    def other_repo(self, milestone=True):
        """The workspace repo other, owner/other, holding the epic's milestone where milestone."""
        self.host.repo(OTHER)
        self.host.permission(OTHER, "alice", "write")
        (self.scratch / "epicycle.json").write_text(json.dumps({"repos": {
            "repo": {"remotes": {"origin": f"https://github.com/{REPO}.git"}},
            "other": {"remotes": {"origin": f"https://github.com/{OTHER}.git"}}}}))
        if milestone:
            self.host.milestone(OTHER, 5, "Other 01", f"Epic: {EPIC}")

    def test_epc_plan_post_posts_a_feature_file_whose_ids_name_another_repo_in_that_repos_milestone_as_a_sub_issue_of_the_epic_with_the_epics_repo_qualified_epic_line(
            self):
        self.other_repo()
        out = self.post(self.file("a.md", "`feat/a`: one", rest="## Tasks\n\n- [ ] other#N.1 The first: Planned\n")).stdout
        entry = self.host.issues[OTHER][1]
        self.assertEqual(entry["body"], f"- Epic: {EPIC}\n- Base: `main`\n\n## Tasks\n\n- [ ] other#1.1 The first: Planned\n")
        self.assertEqual(entry["milestone"], {"title": "Other 01", "number": 5})
        self.assertEqual(self.host.subs[(REPO, 33)], [(REPO, 12), (REPO, 13), (OTHER, 1)])
        self.assertEqual(self.issue_posts(), [])
        self.assertIn(f"{OTHER}#1 posted: `feat/a`: one", out)

    def test_epc_plan_post_turns_a_base_line_naming_a_branch_it_posted_in_the_same_repo_into_n(self):
        self.other_repo()
        rest = "## Tasks\n\n- [ ] other#N.1 The first: Planned\n"
        self.post(self.file("a.md", "`feat/a`: one", rest=rest),
                  self.file("b.md", "`feat/b`: two", base="- Base: `feat/a`", rest=rest))
        self.assertTrue(self.host.issues[OTHER][2]["body"].startswith(f"- Epic: {EPIC}\n- Base: #1\n"))

    def test_epc_plan_post_refuses_a_file_whose_base_names_a_feature_the_plan_places_only_in_another_repo_posting_nothing(
            self):
        self.other_repo()
        run = self.post(self.file("a.md", "`feat/a`: one", rest="- [ ] other#N.1 The first: Planned\n"),
                        self.file("c.md", "`feat/c`: three", base="- Base: `feat/a`"), ok=False)
        self.assert_refused(run, f"c.md: its Base feat/a is a feature of {OTHER}; name a feature of {REPO} or its "
                                 f"base branch; a feature of {REPO} named feat/a goes by its issue, #<n>")
        self.assertNotIn(OTHER, self.host.issues)

    def test_epc_plan_post_outside_a_workspace_posts_a_file_naming_the_epic_repos_own_name_in_the_epics_repo(self):
        (self.scratch / "epicycle.json").unlink()
        self.post(self.file("a.md", "`feat/a`: one", rest="- [ ] repo#N.1 The first: Planned\n"))
        self.assertEqual(self.entry(34)["body"], "- Epic: #33\n- Base: `main`\n\n- [ ] repo#34.1 The first: Planned\n")

    def test_epc_plan_post_outside_a_workspace_refuses_a_file_naming_another_repo_posting_nothing(self):
        (self.scratch / "epicycle.json").unlink()
        run = self.post(self.file("a.md", "`feat/a`: one", rest="- [ ] other#N.1 The first: Planned\n"), ok=False)
        self.assert_refused(run, "a.md", "run it inside the workspace holding other")

    def test_epc_plan_post_refuses_a_feature_file_whose_repo_has_no_milestone_of_the_epic_posting_nothing(self):
        self.other_repo(milestone=False)
        run = self.post(self.file("a.md", "`feat/a`: one"),
                        self.file("b.md", "`feat/b`: two", rest="- [ ] other#N.1 The first: Planned\n"), ok=False)
        self.assert_refused(run, f"b.md: {OTHER} has no open milestone naming {EPIC}; open one whose description "
                                 f"holds Epic: {EPIC}, or move the file's tasks to a repo of the epic")
        self.assertNotIn(OTHER, self.host.issues)

    def test_epc_plan_post_refuses_a_file_whose_repo_has_no_milestone_of_the_epic_naming_the_file(self):
        self.other_repo(milestone=False)
        run = self.post(self.file("b.md", "`feat/b`: two", rest="- [ ] other#N.1 The first: Planned\n"), ok=False)
        self.assert_refused(run, f"b.md: {OTHER} has no open milestone naming {EPIC}")
        self.assertEqual(self.issue_posts(), [])

    def test_epc_plan_post_refuses_a_file_whose_repos_origin_is_off_the_epics_host_naming_it(self):
        (self.scratch / "epicycle.json").write_text(json.dumps({"repos": {
            "repo": {"remotes": {"origin": f"https://github.com/{REPO}.git"}},
            "other": {"remotes": {"origin": "https://example.com/owner/other.git"}}}}))
        run = self.post(self.file("a.md", "`feat/a`: one"),
                        self.file("b.md", "`feat/b`: two", rest="- [ ] other#N.1 The first: Planned\n"), ok=False)
        self.assert_refused(run, "b.md: its task ids name other, whose origin is off GitHub; drop the file and post it "
                                 "on its host by hand")
        self.assertEqual(self.issue_posts(), [])

    def test_epc_plan_post_refuses_a_feature_file_whose_repo_the_workspace_lacks_posting_nothing(self):
        run = self.post(self.file("a.md", "`feat/a`: one"),
                        self.file("b.md", "`feat/b`: two", rest="- [ ] missing#N.1 The first: Planned\n"), ok=False)
        self.assert_refused(run, "b.md", "missing", "the workspace lacks")

    def test_epc_plan_post_refuses_a_feature_file_whose_task_ids_name_two_repos_posting_nothing(self):
        self.other_repo()
        run = self.post(self.file("a.md", "`feat/a`: one", rest="- [ ] repo#N.1 One\n- [ ] other#N.2 Two\n"),
                        ok=False)
        self.assert_refused(run, "a.md", "other, repo", "a feature is one repo")
        self.assertNotIn(OTHER, self.host.issues)

    def help(self):
        return self.epc("plan", "post", "-h").stdout

    def test_epc_plan_post_h_prints_its_paragraph_of_the_header(self):
        self.assertIn("\n\nepc plan post <epic> [--before <item>] [--close <item>]... <file>...\n  Post each file",
                      self.help())

    def test_the_readmes_commands_table_holds_the_epc_plan_post_row_and_bare_epc_prints_its_summary(self):
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertRegex(readme, r"\| `epc plan post` +\| %s +\|" % SUMMARY)
        self.assertRegex(self.epc().stdout, r"(?m)^epc plan post +%s$" % SUMMARY)

    def test_epc_plan_post_h_prints_its_summary_first(self):
        self.assertEqual(self.help().splitlines()[0], SUMMARY)


if __name__ == "__main__":
    unittest.main()
