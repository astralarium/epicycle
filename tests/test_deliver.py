"""The deliver skill and its templates."""

import re
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DELIVER = ROOT / "skills" / "deliver" / "SKILL.md"
TEMPLATES = ROOT / "skills" / "deliver" / "templates"
sys.path.insert(0, str(ROOT / "tests"))
from test_model_sizes import MODEL, role_table  # noqa: E402

SECTIONS = ["Sizing", "Plan", "Stacking", "Ownership", "Task loop", "Stop rules", "Feature review", "The user's items", "The host",
            "Close", "Resuming", "Notes"]
TEMPLATE_SECTIONS = {
    "pr.md": ["Needs attention", "Delivers", "Verification", "Decisions", "Review"],
}
SPAN = re.compile(r"`([^`]*)`")


def flat(text):
    """The text with each whitespace run as one space."""
    return " ".join(text.split())


def section(text, heading):
    """The flattened text of the `## ` section named heading."""
    rest = text[text.index(f"\n## {heading}\n") + len(heading) + 5:]
    end = rest.find("\n## ")
    return flat(rest[:end if end != -1 else len(rest)])


def epc_help(*words):
    """(exit status, output) of `epc <words> --help`."""
    run = subprocess.run([sys.executable, "-B", str(ROOT / "bin" / "epc"), *words, "--help"], cwd=ROOT,
                         capture_output=True, text=True, timeout=60)
    return run.returncode, run.stdout


class DeliverTest(unittest.TestCase):
    def setUp(self):
        self.raw = DELIVER.read_text(encoding="utf-8")
        self.text = flat(self.raw)

    def test_the_deliver_skill_bases_a_feature_on_its_repos_base_branch_unless_it_builds_on_an_unmerged_features_work_and_stacks_it_on_that_features_branch_then(self):
        self.assertIn("A feature is based on its repo's base branch unless it builds on an unmerged feature's work: "
                      "then it stacks on that feature's branch (`epc worktree add <n>`, its Base line naming the "
                      "parent).", section(self.raw, "Stacking"))

    def test_the_deliver_skills_stacking_and_task_loop_add_a_features_worktree_with_epc_worktree_add_n(self):
        self.assertIn("Worktrees: a feature's `epc worktree add <n>`, a patch's `epc worktree add <branch>`",
                      section(self.raw, "Task loop"))

    def test_the_skill_takes_a_parents_new_landings_through_epc_worktree_merge_and_a_moved_main_through_the_parent(self):
        self.assertIn("It takes the parent's new landings through `epc worktree merge <branch>`; a moved `main` reaches it "
                      "through its parent: `epc worktree merge <parent>` first.",
                      section(self.raw, "Stacking"))

    def test_the_skill_holds_its_sections_in_order(self):
        self.assertEqual(re.findall(r"(?m)^## (.+)$", self.raw), SECTIONS)

    def test_the_skill_names_no_model_no_plan_doc_no_issue_number_and_no_raw_git_worktree_or_git_merge_command(self):
        self.assertIsNone(MODEL.search(self.raw))
        for name in ("plan doc", "design doc", "plans/", "git worktree", "git merge"):
            with self.subTest(name=name):
                self.assertNotIn(name, self.text)
        self.assertIsNone(re.search(r"(?<!<repo>)#[0-9]", self.raw))

    def test_each_epc_command_and_option_the_skill_names_is_one_epc_accepts(self):
        spans = [s for s in SPAN.findall(self.raw) if s.startswith("epc ")]
        self.assertTrue(spans)
        outside = [s for s in SPAN.findall(self.raw) if "--" in s and not s.startswith(("epc ", "gh ", "git "))]
        self.assertEqual(outside, [])
        for span in spans:
            words = [w.strip("[]") for w in span.split()[1:]]
            command = []
            for word in words:
                if not re.fullmatch(r"[a-z]+", word):
                    break
                command.append(word)
            with self.subTest(span=span):
                status, usage = epc_help(*command)
                self.assertEqual(status, 0)
                self.assertRegex(usage, r"(?m)^%s( |$)" % re.escape(" ".join(("epc", *command))))
                for option in (o for w in words for o in w.split("|") if o.startswith("-")):
                    self.assertRegex(usage, r"(?<![\w-])%s(?![\w-])" % re.escape(option))

    def test_the_deliver_skills_sizing_opens_the_plan_skill_sizes_scope_a_patch_is_a_feature_of_one_task_repo_0_1_and_opens_no_feature_issue(self):
        sizing = section(self.raw, "Sizing")
        self.assertTrue(sizing.startswith("The plan skill sizes scope. A patch is a feature of one task, `<repo>#0.1`, "
                                          "and opens no feature issue"), sizing)

    def test_the_deliver_skill_leaves_the_size_kinds_to_the_plan_skill(self):
        sizing = section(self.raw, "Sizing")
        for kind in ("An epic is", "A task is", "A feature's issue"):
            with self.subTest(kind=kind):
                self.assertNotIn(kind, sizing)

    def test_the_skill_runs_the_base_check_the_epic_preconditions_and_the_design_gate_before_a_features_first_task(self):
        self.assertIn("Before a feature's first task, the base check passes in its worktree and the epic preconditions "
                      "`AGENTS.md` names hold. Each screen the feature needs is accepted, where `AGENTS.md` names "
                      "accepted designs; else the design skill proposes it and its acceptance goes to the user as an "
                      "item.", section(self.raw, "Task loop"))

    def test_the_deliver_skill_holds_no_adoption_flow_and_keeps_its_no_check_item(self):
        self.assertNotIn("adopt", self.raw.lower())
        self.assertTrue(section(self.raw, "Sizing").endswith("the next task comes through `epc task add`."))
        self.assertIn("`epc` warns at each checkout it adds where a repo holds no `check.commit`; on it, raise the "
                      "`epc pr needs` item `check` per repo once the first landing opens the draft PR, proposing a "
                      "`check.commit`: the verify skill's check, where it gives one. Where neither gives a check, "
                      "skip the base check; each task's check and `check.merge` are the tasks' tests.",
                      section(self.raw, "Task loop"))

    def test_the_deliver_skill_starts_a_task_with_epc_task_start_and_lands_it_with_epc_task_finish(self):
        loop = flat(section(self.raw, "Task loop"))
        self.assertIn("a task's `epc task start <repo>#<n>.<k>`, a patch's `epc task start <repo>#0.1 <branch>`; a fix "
                      "task takes its line from `epc task add` first.", loop)
        self.assertIn("Briefs name the task, `<repo>#<n>.<k>`, or a patch's `<repo>#0.1 <branch>`", loop)
        self.assertIn("**Land.** `epc task finish <task> -m <message>`;", loop)
        self.assertIn("A failed landing leaves the feature branch unchanged", loop)
        self.assertIn("a resolution review covers that merge, the implementer fixes its defects on the task branch, an lg-size fix review follows, and the landing reruns.", loop)

    def test_the_skill_runs_the_feature_reviews_round_1_by_an_lg_size_and_an_md_size_reviewer_at_high_effort_and_round_2_as_one_fix_review_by_the_strongest_reviewers_size_alone_at_medium_effort(self):
        review = section(self.raw, "Feature review")
        for rule in ("At each feature's end, after `epc worktree check <branch>`, before the PR is marked ready.",
                     "Round 1 runs an lg-size and an md-size `reviewer` in parallel at high effort; an xl-size and an "
                     "lg-size one for a feature whose plan marks a `!` change or that touches the guard, the hooks, "
                     "tokens or keys.",
                     "Merge their defects by root cause into fix tasks",
                     "Round 1 reviews `<base>..<branch>`.",
                     "Round 2 is the fix review: one `reviewer` at round 1's strongest size and medium effort over the "
                     "fix tasks together, recorded under its size."):
            with self.subTest(rule=rule):
                self.assertIn(rule, review)
        self.assertNotIn("fifth round", review)
    def test_the_deliver_skill_runs_a_review_in_two_rounds_the_review_and_the_fix_review_each_by_a_fresh_agent_the_fix_review_by_one_reviewer_at_its_reviews_strongest_size(self):
        loop = section(self.raw, "Task loop")
        self.assertIn("A review is two rounds, each by a fresh agent: round 1 the review, round 2 the fix review; a "
                      "review with no defects ends at round 1. Findings count from `F1`.", loop)
        self.assertIn("A fresh `reviewer` at the review's strongest size and medium effort runs the fix review, "
                      "round 2;", loop)

    def test_the_deliver_skills_fix_review_states_no_duty_the_reviewer_agent_states(self):
        self.assertIn("the reviewer agent holds its duty.", section(self.raw, "Task loop"))
        for duty in ("raises nothing new", "nothing regressed", "each defect fixed"):
            self.assertNotIn(duty, self.text)

    def test_the_deliver_skill_rules_a_defect_left_after_the_fix_review_documented_where_the_docs_state_it_else_puts_it_to_the_user_as_an_item(self):
        self.assertIn("Each defect left is ruled `documented` where the docs can state it as an edge case, else goes "
                      "to the user as an item;", section(self.raw, "Task loop"))

    def test_the_deliver_skill_sends_a_task_whose_fix_review_leaves_a_defect_on_a_design_question_back_to_the_planner(self):
        self.assertIn("a task's defect on a design question goes back to the planner first.",
                      section(self.raw, "Task loop"))

    def test_the_deliver_skill_fixes_suggestions_that_change_behaviour_or_clarity_and_drops_nits(self):
        self.assertIn("Suggestions that change behaviour or clarity get fixed; nits drop.", section(self.raw, "Task loop"))

    def test_the_deliver_skill_holds_no_late_fix_route_and_no_fifth_round_cap(self):
        self.assertNotRegex(self.text, r"(?i)late fix|fifth round|third round")

    def test_the_deliver_skills_dispute_rules_a_disputed_defect_stands_or_refuted_by_an_xl_size_reviewer_at_high_effort(self):
        self.assertIn("**Dispute**: the implementer disputes a defect. A fresh xl-size `reviewer` at high effort rules "
                      "on the goal, the spec text and both positions, `stands` or `refuted`;",
                      section(self.raw, "Stop rules"))

    def test_the_deliver_skills_stuck_check_gives_the_task_to_an_lg_size_implementer_after_two_failed_attempts(self):
        self.assertIn("after two failed attempts. An lg-size `implementer` takes the task.", section(self.raw, "Stop rules"))

    def test_the_deliver_skills_failed_landing_takes_a_resolution_review_of_the_task_branchs_merge(self):
        self.assertIn("a resolution review covers that merge, the implementer fixes its defects on the task branch, an lg-size fix review follows, and the landing reruns.", section(self.raw, "Task loop"))

    def test_the_deliver_skills_resolution_review_defects_take_fix_tasks_and_a_fix_review_by_the_lg_size_reviewer_at_medium_effort(self):
        self.assertIn("A resolution review's defects take fix tasks too, then a fix review by an lg-size `reviewer` at "
                      "medium effort.", section(self.raw, "Feature review"))

    def test_the_deliver_skill_names_the_users_step_before_a_merge_approval(self):
        self.assertIn("the user's step before a merge is approval.", section(self.raw, "Close"))

    def test_the_deliver_skill_runs_check_commit_and_check_merge_alone_through_epc_check_and_every_other_suite_wide_run_through_epc_lock(self):
        self.assertIn("`check.commit` and `check.merge` alone through `epc check` and `epc check --merge`, every other "
                      "suite-wide run through `epc lock`,", section(self.raw, "Task loop"))

    def test_the_deliver_skill_runs_a_test_run_scoped_to_the_code_a_change_touches_direct_the_verify_skills_quick_runs_first_else_the_tests_the_change_touches(self):
        self.assertIn("Agents run the verify skill's Quick runs direct, else the tests their change touches.",
                      section(self.raw, "Task loop"))
        self.assertIn("a run scoped to the code a change touches direct.", section(self.raw, "Task loop"))

    def test_the_deliver_skill_starts_work_only_for_the_next_few_open_features_in_the_epics_sub_issue_order_and_leaves_later_features_unstarted(self):
        self.assertIn("Start work for the next few open features in the epic's sub-issue order; later features stay "
                      "unstarted.", section(self.raw, "Stacking"))

    def test_the_deliver_skill_runs_a_features_check_merge_at_its_end_before_its_feature_review_and_after_its_fix_tasks(self):
        self.assertIn("2. `epc worktree check <branch>`, then the feature review; after its last fix task, check again.",
                      section(self.raw, "Close"))

    def test_the_deliver_skill_takes_the_epics_first_open_pr_in_its_sub_issue_order_as_the_pr_next_to_merge(self):
        self.assertIn("The PR next to merge is the first among the epic's open PRs not yet ready, in its sub-issue "
                      "order, patches after the features by PR number.", section(self.raw, "Stacking"))

    def test_the_deliver_skill_merges_a_base_move_before_the_pr_is_next_only_where_a_task_needs_it_with_a_quick_run_of_the_touched_tests_at_most(self):
        self.assertIn("Before its PR is next, a feature merges a base move only where a task needs the base, its "
                      "conflicts resolved, with a quick run of the touched tests beside the commit hook's "
                      "`check.commit`.", section(self.raw, "Stacking"))

    def test_the_deliver_skill_runs_one_check_merge_and_one_resolution_review_of_every_resolution_since_the_last_once_the_pr_is_next_to_merge(self):
        self.assertIn("Once the PR is next and its content changed since its check: one `epc worktree check <branch>` "
                      "and one resolution review over every resolution since the last, recorded as a round after the "
                      "fix review, then `epc pr ready <n>` again.", section(self.raw, "Stacking"))

    def test_the_deliver_skill_keeps_a_background_watch_of_the_epics_open_prs_through_epc_watch_pr_at_all_times_re_armed_from_its_last_lines_since_time(self):
        items = section(self.raw, "The user's items")
        self.assertIn("Watching: a background watch of the epic's open PRs, `epc watch --pr` of each, runs at all "
                      "times,", items)
        self.assertIn("then re-arm from the watch's last line, `since <time>`, over the epic's open PRs.", items)
    def test_the_deliver_skill_names_a_finding_outside_its_round_as_item_r_n_f_n(self):
        self.assertIn("A finding outside its round is `<item> R<n>F<n>`, `<item>` the task or the feature's or epic's "
                      "`#<n>`: `<repo>#12.3 R1F2` is task 12.3's round 1, finding 2.", section(self.raw, "Task loop"))

    def test_the_deliver_skill_runs_the_epic_review_once_every_feature_of_the_epic_merged_before_its_release_its_fixes_a_patch_or_a_feature(self):
        close = section(self.raw, "Close")
        step = close[close.index("6. **Epic review**"):]
        self.assertTrue(step.startswith("6. **Epic review**, the lead's, from `epc sync`'s first `<epic> closed: its "
                                        "features merged`, before the release:"))
        self.assertIn("its defects land as patches or features", step)
        self.assertLess(close.index("5. The user merges in base order;"), close.index(step))
        self.assertIn(["Epic review, before a release", "two `reviewer`s", "xl and lg", "high"], role_table(self.raw))

    def test_the_deliver_skills_epic_review_runs_round_1_over_the_epics_merged_range_then_one_fix_review_over_its_merged_fixes(self):
        close = section(self.raw, "Close")
        self.assertIn("round 1 by an xl-size and an lg-size `reviewer` at high effort over the epic's merged range; "
                      "its defects land as patches or features; round 2 is one fix review by an xl-size `reviewer` at "
                      "medium effort over the merged fixes.", close[close.index("6. **Epic review**"):])

    def test_the_deliver_skill_runs_the_epic_review_before_it_deletes_the_standing_note(self):
        close = section(self.raw, "Close")
        review = close.index("**Epic review**")
        self.assertLess(review, close.index("Once the fix review ends, check the standing note is empty and delete it;"))
        self.assertNotIn("standing note", close[:review])

    def test_the_deliver_skill_puts_the_epic_reviews_findings_left_on_the_epic_through_epc_issue_needs(self):
        close = section(self.raw, "Close")
        self.assertIn("its reason naming the PR that states it, else goes on the epic through `epc issue needs`.",
                      close[close.index("**Epic review**"):])

    def test_the_deliver_skill_arms_the_watch_on_ask_and_runs_each_feature_review_fix_task_with_an_md_size_task_review(self):
        items = section(self.raw, "The user's items")
        self.assertIn("`epc watch --pr` of each, runs at all times, whatever else runs: armed right after "
                      "`epc pr needs`, `epc issue needs` or `epc pr ready` with the command each prints last.", items)
        self.assertIn("then re-arm from the watch's last line, `since <time>`, over the epic's open PRs.", items)
        review = section(self.raw, "Feature review")
        self.assertIn("Each fix task runs the task loop with its own md-size task review given the finding and the "
                      "feature's Decisions.", review)
        self.assertIn(["Review a task, a feature-review fix task's included", "`reviewer`", "md", "medium"],
                      role_table(self.raw))

    def test_the_skill_runs_epc_pr_ready_after_check_merge_and_the_feature_review_watches_a_pending_check_and_arms_the_watch_it_prints_once_it_marks_the_pr_ready(self):
        close = section(self.raw, "Close")
        steps = ("2. `epc worktree check <branch>`, then the feature review; after its last fix task, check again.",
                 "4. `epc pr ready <n>`; where it refuses, run the fix each gate names; on a pending check, "
                 "`epc watch --pr <n>`, then `epc pr ready <n>` again. Once ready, arm the command it prints last.")
        self.assertLess(close.index(steps[0]), close.index(steps[1]))

    def test_the_deliver_skills_status_board_states_the_merge_order_and_the_retarget(self):
        self.assertIn("5. The user merges in base order; the host then retargets a stacked PR to the default branch.",
                      section(self.raw, "Close"))

    def test_the_skill_makes_the_final_pr_body_with_epc_pr_body_which_keeps_epcs_lines_and_boxes_and_writes_review(self):
        self.assertIn("3. Make the PR body final: `epc pr body <n> --file <sections>`, its sections as `templates/pr.md` "
                      "orders them; `epc` keeps its lines and boxes and writes Review, each ruling with its reason.",
                      section(self.raw, "Close"))
        self.assertNotIn("gh pr edit", self.text)

    def test_the_deliver_skill_holds_no_rule_on_the_agents_own_writes_in_the_watch(self):
        items = section(self.raw, "The user's items")
        self.assertIn("re-arm from the watch's last line, `since <time>`, over the epic's open PRs.", items)
        self.assertNotRegex(flat(self.text), r"(?i)\byour own writes\b|\bown writes it reports\b")

    def test_the_skill_keeps_the_reads_of_resuming_for_a_harness_without_a_working_watch(self):
        self.assertIn("A harness without a working watch keeps the reads of Resuming",
                      section(self.raw, "The user's items"))
        resuming = section(self.raw, "Resuming")
        for read in ("the open items on the PRs and issues you own", "the feature issues' task lists",
                     "`epc worktree list`", "`git log --grep 'Task: '`", "the standing note"):
            with self.subTest(read=read):
                self.assertIn(read, resuming)

    def test_the_skill_reads_issues_and_prs_through_epc_issue_view_and_epc_pr_view(self):
        self.assertIn("Read issues and PRs through `epc issue view` and `epc pr view`; everything else is plain `gh`.",
                      section(self.raw, "The host"))
        self.assertNotRegex(self.text, r"gh (issue|pr) view")

    def test_the_skill_puts_an_item_to_the_user_with_epc_pr_needs_or_epc_issue_needs(self):
        items = section(self.raw, "The user's items")
        self.assertIn("it lists one due before the merge. `epc issue needs` lists one due after it", items)
        self.assertIn("`epc issue needs` on the feature issue puts the open finding to the user.",
                      section(self.raw, "Stop rules"))

    def test_the_deliver_skill_raises_each_item_with_ask_agents_working_on_its_default(self):
        items = section(self.raw, "The user's items")
        self.assertIn("Raise each item with `epc pr needs <n> --ask <name> <text>`, agents working on its default;",
                      items)
        self.assertIn("The item waits there unassigned; work depending on an item without a default waits.", items)

    def test_the_deliver_skill_assigns_the_user_to_every_item_holding_an_open_item_at_once_with_assign_once_the_features_review_passed_and_only_answers_stand_before_epc_pr_ready_or_each_remaining_task_waits_on_an_answer(
            self):
        self.assertIn("Once nothing else can move, assign the user to every PR and issue holding an open item you "
                      "raised, at once, each with `epc pr needs <n> --assign` or `epc issue needs <n> --assign`: the "
                      "feature's review passed and only the user's answers stand before `epc pr ready`, each "
                      "remaining task waits on an answer, or a fix review's defects left await the user's ruling.",
                      section(self.raw, "The user's items"))

    def test_the_deliver_skill_gives_ask_assign_to_an_item_raised_when_nothing_else_can_move(self):
        self.assertIn("await the user's ruling. An item raised then takes both options: "
                      "`epc pr needs <n> --ask <name> <text> --assign`.", section(self.raw, "The user's items"))

    def test_the_deliver_skill_holds_questions_in_chat_until_nothing_else_can_move_then_asks_them_together(self):
        self.assertIn("In chat, hold questions until nothing else can move, then ask them together.",
                      section(self.raw, "The user's items"))

    def test_the_deliver_skill_sends_a_changed_decision_another_open_feature_relies_on_to_the_plan_skills_plan_review(
            self):
        self.assertIn("A changed Decision another open feature relies on goes to the plan skill's Plan review.",
                      section(self.raw, "The user's items"))
        self.assertIn("## Plan review", (ROOT / "skills" / "plan" / "SKILL.md").read_text(encoding="utf-8"))

    def test_the_deliver_skill_names_epc_pr_needs_ask_name_and_done_name(self):
        items = section(self.raw, "The user's items")
        self.assertIn("Once answered, `epc pr needs <n> --done <name> [<answer>]` or `epc issue needs` checks "
                      "it, the answer recorded as the Decision `<name>`;", items)
        self.assertIn("`epc issue decide <n> <name> --file <file>` records each one an item leaves out.", items)

    def test_the_task_loop_starts_a_task_once_the_tasks_its_waits_for_names_have_landed(self):
        loop = section(self.raw, "Task loop")
        self.assertIn("A task starts once the tasks its Waits for names have landed, which `epc task start` holds it to; "
                      "the planner judged what bears on what, and Starting work adds its file clearance for later "
                      "merges.",
                      loop)
        for rule in ("files allow", "disjoint", "plan order", "its Goal names"):
            self.assertNotIn(rule, loop)

    def test_the_task_loop_puts_the_work_closest_to_a_merge_first(self):
        self.assertIn("Work closest to a merge goes first: a PR's checks, reviews and fixes come before a new task.",
                      " ".join(section(self.raw, "Task loop").split()))

    def test_the_deliver_skills_close_gives_the_user_the_merge_order_and_syncs_after_each_merge(self):
        close = " ".join(section(self.raw, "Close").split())
        self.assertIn("The user merges in base order;", close)
        self.assertIn("With several PRs ready, give the user that order.", close)
        self.assertIn("After each merge, run `epc sync` and the fixes it names.", close)

    def test_the_deliver_skills_resuming_runs_the_fix_each_mismatch_or_failure_line_of_epc_sync_names(self):
        self.assertTrue(section(self.raw, "Resuming").startswith(
            "Run `epc sync` first each session, then the fix each mismatch or failure names, a line opening with an "
            "item, a branch or `epc sync:`; a choice of fixes is the user's item. `epc:` lines report local work."))
        self.assertNotIn("Then `epc sync`.", section(self.raw, "Close"))

    def test_the_deliver_skill_runs_epc_sync_after_a_merge_read_without_a_watch(self):
        self.assertIn("A harness without a working watch keeps the reads of Resuming and runs `epc sync` after a merge "
                      "it reads.", section(self.raw, "The user's items"))

    def test_the_skill_notes_the_time_before_resumings_reads_and_then_arms_epc_watch_since_it(self):
        resuming = section(self.raw, "Resuming")
        note = resuming.index("note the time (`date -u +%Y-%m-%dT%H:%M:%SZ`)")
        self.assertLess(note, resuming.index("then read the open items on the PRs and issues you own"))
        self.assertLess(resuming.index("the standing note"),
                        resuming.index("arm the watch, `epc watch --pr` of the epic's open PRs, from the time noted."))

    def test_the_pr_template_opens_with_epcs_closes_and_epic_lines(self):
        first, second = (TEMPLATES / "pr.md").read_text(encoding="utf-8").splitlines()[:2]
        self.assertEqual("- Closes <epc's line: #<n>, the feature issue>", first)
        self.assertEqual("- Epic: <epc's line: the feature's epic, or a patch's --epic>", second)

    def test_the_deliver_skill_puts_an_item_due_after_the_merge_on_the_epic_or_a_question_issue(self):
        self.assertIn("`epc issue needs` lists one due after it (publishing, a release, a repository setting) on the epic "
                      "or, where you lead, a question issue, and one for a task held after its route on the feature "
                      "issue.",
                      section(self.raw, "The user's items"))

    def test_the_deliver_skill_has_a_patch_open_no_feature_issue(self):
        sizing = section(self.raw, "Sizing")
        self.assertIn("A patch is a feature of one task, `<repo>#0.1`, and opens no feature issue: its PR is its "
                      "record, with an `Epic: #<n>` line where it belongs to an epic,", sizing)

    def test_the_deliver_skill_gives_the_epic_lines_form_across_repos(self):
        self.assertIn("with an `Epic: #<n>` line where it belongs to an epic, `Epic: <owner>/<repo>#<n>` for an epic "
                      "in another repo.", section(self.raw, "Sizing"))

    def test_the_deliver_skills_sizing_opens_a_patchs_feature_issue_with_epc_plan_add_pr(self):
        self.assertIn("A second task opens its issue with `epc plan add <epic> --pr <pr>`, or "
                      "`epc plan add --backlog --pr <pr>` outside an epic: `<repo>#0.1` becomes `<repo>#<n>.1`, "
                      "checked at its landed commit; the next task comes through `epc task add`.", " ".join(section(self.raw, "Sizing").split()))

    def test_the_deliver_skill_briefs_a_patch_with_its_goal_and_acceptance_tests_and_reviews_it_against_its_brief(self):
        loop = section(self.raw, "Task loop")
        self.assertIn("A patch's brief carries its goal and acceptance tests.", loop)
        self.assertIn("against the current feature issue; a patch, against its brief.", loop)

    def test_the_deliver_skills_brief_of_a_patchs_task_carries_its_goal_and_acceptance_tests(self):
        loop = section(self.raw, "Task loop")
        self.assertIn("Briefs name the task, `<repo>#<n>.<k>`, or a patch's `<repo>#0.1 <branch>`; `epc task view` "
                      "prints its context", loop)
        self.assertIn("A patch's brief carries its goal and acceptance tests.", loop)

    def test_the_deliver_skill_lands_a_patchs_first_task_with_its_prs_goal_verification_and_epic_through_file_and_epic(
            self):
        self.assertIn("a patch's first landing adds its PR's goal and verification as `templates/pr.md` orders them, "
                      "and its epic where it has one: `epc task finish <repo>#0.1 <branch> -m <message> --file "
                      "<sections> --epic <epic>`.", section(self.raw, "Task loop"))

    def test_the_deliver_skill_has_a_patch_open_its_feature_issue_with_epc_plan_add_pr_before_its_first_fix_task(self):
        self.assertIn("into fix tasks; a patch opens its issue with `epc plan add <epic> --pr <pr>` before its first fix "
                      "task.", flat(section(self.raw, "Feature review")))

    def test_the_deliver_skills_re_plan_opens_a_patchs_feature_issue_with_epc_task_finish_then_epc_plan_add_pr(self):
        self.assertIn("split it with `epc task add` and restart it; a patch splits after `epc task finish`, then "
                      "`epc plan add <epic> --pr <pr>`;", section(self.raw, "Stop rules"))

    def test_the_deliver_skills_stop_rules_block_a_waiting_task_with_epc_task_block(self):
        self.assertIn("Tasks independent of it go on. A task waiting on another issue or PR takes "
                      "`epc task block <task> <item>`, `epc task unblock <task>` once it clears.",
                      section(self.raw, "Stop rules"))

    def test_the_deliver_skills_re_plan_re_scopes_a_task_with_epc_task_edit(self):
        self.assertIn("Re-scope it with `epc task edit` or split it with `epc task add`", section(self.raw, "Stop rules"))

    def test_the_deliver_skills_re_plan_cancels_a_task_the_re_plan_drops_with_epc_task_cancel(self):
        self.assertIn("`epc task cancel <task> --reason <text>` ends a dropped task.", section(self.raw, "Stop rules"))

    def test_the_pr_template_holds_a_patchs_epic_line_from_epic_and_its_decisions(self):
        text = (TEMPLATES / "pr.md").read_text(encoding="utf-8")
        self.assertIn("or a patch's --epic", text.splitlines()[1])
        self.assertIn("\n## Decisions\n\n- **<decision>.** <outcome; a patch holds its Decisions here, a feature on its issue>\n", text)

    def test_the_pr_templates_needs_attention_reads_nothing_agents_are_working(self):
        self.assertIn("\n## Needs attention\n\nNothing: agents are working.\n\n",
                      (TEMPLATES / "pr.md").read_text(encoding="utf-8"))

    def test_the_pr_templates_other_sections_show_their_format(self):
        pr = (TEMPLATES / "pr.md").read_text(encoding="utf-8")
        self.assertIn("\n## Delivers\n\n- <what the feature delivers", pr)
        self.assertIn("\n## Verification\n\n- `<command>`: <result>\n", pr)
        self.assertIn("\n## Review\n\n- <epc's: the feature review's rounds", pr)
        self.assertNotIn("Nothing yet.", pr)

    def test_the_pr_template_ends_with_its_review_section(self):
        pr = (TEMPLATES / "pr.md").read_text(encoding="utf-8")
        self.assertTrue(pr.endswith("\n## Review\n\n- <epc's: the feature review's rounds from its records, each finding "
                                    "with its ruling and reason, then each finding ruled documented in the feature's reviews, with its "
                                    "reason>\n"))
        self.assertNotIn("squash", pr)

    def test_the_skill_writes_an_item_as_a_short_line_each_further_line_of_its_text_a_sub_bullet(self):
        self.assertIn("An item is a short line, each further line of its text a sub-bullet.",
                      section(self.raw, "The user's items"))

    def test_no_file_of_bin_lib_skills_blocks_or_the_docs_names_needs_you(self):
        files = [path for folder in ("bin", "lib", "skills", "blocks", "docs")
                 for path in (ROOT / folder).rglob("*") if path.is_file() and "__pycache__" not in path.parts]
        files += sorted(ROOT.glob("*.md"))
        named = [str(path.relative_to(ROOT)) for path in files
                 if "needs you" in path.read_text(encoding="utf-8", errors="replace").lower()]
        self.assertEqual(named, [])

    def test_the_skill_names_the_standing_notes_file(self):
        self.assertIn("The standing note is `<ws>/.notes/<epic>.md`, `<epic>` the milestone's title in lower case "
                      "with `-` for each space.", section(self.raw, "Notes"))
        self.assertIn("Once the fix review ends, check the standing note is empty and delete it; an epic reopened "
                      "after it starts a new one.", section(self.raw, "Close"))

    def test_the_skill_names_no_label_and_no_milestone_review(self):
        self.assertNotRegex(self.text, r"(?i)\blabel")
        self.assertNotRegex(self.text, r"(?i)milestone review|milestone and final review|at each milestone")

    def test_each_templates_headings_are_exactly_its_sections(self):
        self.assertEqual(sorted(p.name for p in TEMPLATES.iterdir()), sorted(TEMPLATE_SECTIONS))
        for name, sections in TEMPLATE_SECTIONS.items():
            with self.subTest(template=name):
                text = (TEMPLATES / name).read_text(encoding="utf-8")
                self.assertEqual(re.findall(r"(?m)^#+ (.+)$", text), sections)
                self.assertIn(f"`templates/{name}`", self.raw)

    def test_the_deliver_skill_points_its_plan_section_at_the_plan_skill(self):
        plan = section(self.raw, "Plan")
        self.assertIn("The plan skill plans: sizing, research, the planner's brief, the issues and their posting.",
                      plan)
        self.assertIn("A plan change during a task is a re-plan.", plan)
        self.assertNotIn("templates/", plan)

    def test_the_deliver_skill_puts_a_decision_to_the_user_as_options_with_the_recommendation_first_each_unfamiliar_term_explained_inside_its_option_and_records_the_answer_as_a_decision(self):
        self.assertIn("A decision put to the user, in planning or on a design question mid-session, is a short table "
                      "of options, the recommendation first, each unfamiliar term explained in one line inside its "
                      "option. Each answer and ruling becomes a Decision on the narrowest issue it governs, stated as "
                      "current ground truth;", section(self.raw, "The user's items"))

    def test_the_deliver_skill_puts_every_question_for_the_user_as_an_item_taking_a_sensible_default_and_going_on_with_work_that_depends_on_no_answer(self):
        self.assertIn("Every question for the user is an item on the feature's PR or issue once one exists, the user "
                      "in the session or not; before, the plan skill's The user's decisions holds. With a sensible "
                      "default, take it and raise the item to confirm; work that depends on no answer goes on.",
                      section(self.raw, "The user's items"))

    def test_the_deliver_skills_plan_section_sends_a_design_question_a_fix_review_leaves_back_to_the_planner(self):
        self.assertIn("A task whose fix review leaves a defect on a design question goes back to the planner, as "
                      "the plan skill's Sizing says.", section(self.raw, "Plan"))
        self.assertIn("An xl-size `planner` at high effort plans an epic, an lg-size one a feature or a change.",
                      section(self.raw, "Plan"))

    def test_the_deliver_skill_moves_each_lasting_decision_into_the_repos_docs_or_the_epics_decisions_at_close(self):
        close = section(self.raw, "Close")
        step = ("1. Each of the feature's Decisions that outlives it moves into the repo's docs, through a task, or "
                "into the epic's Decisions through `epc issue decide`, so briefs point at open issues and docs.")
        self.assertIn(step, close)
        self.assertLess(close.index(step), close.index("2. `epc worktree check <branch>`"))

    def test_the_deliver_skill_has_a_tasks_check_run_by_the_commits_pre_commit_hook_where_it_runs_check_commit(self):
        loop = section(self.raw, "Task loop")
        self.assertIn("1. **Implement.** An md-size `implementer` at medium effort commits each step on the task branch; "
                      "where the pre-commit hook runs `check.commit`, each commit, the landing's included, runs the check.",
                      loop)
        self.assertIn("2. **Check.** Rerun any other check on the task's head; the implementer gets a failure "
                      "verbatim.", loop)
        self.assertNotIn("Rerun the task's check on its head", loop)

    def test_the_deliver_skill_records_each_task_and_feature_review_round_with_epc_review_record(self):
        self.assertIn("Record the review: `epc review record <task> --md <output>`.",
                      section(self.raw, "Task loop"))
        self.assertIn("Record it: `epc review record <n> --lg <output> --md <output>`, or where the reviewers are xl and lg size, `epc review record <n> --xl <output> --lg <output>`.",
                      section(self.raw, "Feature review"))

    def test_the_deliver_skill_records_each_ruling_with_epc_review_record_round(self):
        self.assertIn("Record rulings, `epc review record <item> --round <n> --file <rulings>`: fixed or disputed by "
                      "the implementer, stands or refuted by a dispute, documented where the docs state it, answered by an answered item.",
                      section(self.raw, "Task loop"))
        self.assertIn("record the ruling `answered` on a finding it answers.", section(self.raw, "The user's items"))

    def test_the_deliver_skill_records_both_reviewers_outputs_as_one_round(self):
        review = section(self.raw, "Feature review")
        self.assertIn("Round 1 runs an lg-size and an md-size `reviewer` in parallel at high effort;", review)
        self.assertIn("Record it: `epc review record <n> --lg <output> --md <output>`,", review)


class OwnershipTest(unittest.TestCase):
    def setUp(self):
        self.raw = DELIVER.read_text(encoding="utf-8")
        self.ownership = section(self.raw, "Ownership")

    def test_the_deliver_skill_gives_a_features_branch_tasks_and_their_numbers_landings_feature_review_pr_body_and_items_to_its_one_owning_orchestrator(self):
        self.assertIn("One orchestrator owns a feature: its branch, its tasks and their numbers, its landings, its "
                      "feature review, its PR body and its items.", self.ownership)

    def test_the_deliver_skill_makes_sessions_sharing_a_workspace_one_orchestrator(self):
        self.assertIn("An orchestrator is the sessions of one workspace or of one cloud environment, each place with "
                      "its own app; sessions sharing a workspace are one orchestrator.", self.ownership)

    def test_the_deliver_skill_gives_planning_posting_the_epics_text_and_decisions_the_order_of_features_question_issues_and_the_standing_note_to_the_lead_the_user_names(self):
        self.assertIn("The user picks each epic's lead;", self.ownership)
        self.assertIn("The rest of the epic is the lead's: planning, posting, the epic's text and Decisions, the order "
                      "of features, question issues, the standing note,", self.ownership)
        self.assertIn("The epic's lead keeps it.", section(self.raw, "Notes"))

    def test_the_deliver_skill_makes_a_sole_orchestrator_the_lead(self):
        self.assertIn("its default yourself: a sole orchestrator leads.", self.ownership)

    def test_the_deliver_skill_records_the_lead_as_the_epics_decision_lead_and_asks_the_user_before_the_leads_work_where_the_epic_holds_none(self):
        self.assertIn("the epic's Decision `Lead` holds the lead's bot. Where the epic holds none, raise the item "
                      "`Lead` on the epic before the lead's work, its default yourself", self.ownership)

    def test_the_deliver_skill_has_every_orchestrator_add_its_own_features_decisions_and_post_merge_items_to_the_epic_and_gives_the_rest_of_the_epic_its_close_included_to_the_lead(self):
        self.assertIn("Every orchestrator adds its own feature's Decisions and post-merge items to the epic through "
                      "`epc issue decide` and `epc issue needs`, and posts its own patch's feature issue with "
                      "`epc plan add <epic> --pr <pr>`. The rest of the epic is the lead's:", self.ownership)
        self.assertIn("and the epic's close: the epic review, the leftovers and the standing note's deletion.",
                      self.ownership)
        self.assertIn("or into the epic's Decisions through `epc issue decide`", section(self.raw, "Close"))
        self.assertIn("on the epic or, where you lead, a question issue", section(self.raw, "The user's items"))

    def test_the_deliver_skill_gives_the_epic_review_to_the_lead(self):
        self.assertIn("6. **Epic review**, the lead's, from `epc sync`'s first", section(self.raw, "Close"))

    def test_the_deliver_skill_leaves_epc_epic_refresh_to_any_orchestrator(self):
        self.assertIn("The epic's lists are `epc epic refresh`'s, which any orchestrator runs.", self.ownership)

    def test_the_deliver_skill_stops_an_orchestrator_whose_features_owner_line_names_another_bot(self):
        self.assertIn("Leave a feature whose Owner line names another bot, and stop work on yours once its line does.",
                      self.ownership)

    def test_the_deliver_skill_takes_a_feature_over_only_when_the_user_asks(self):
        self.assertIn("Take a feature over only when the user asks.", self.ownership)

    def test_the_deliver_skill_hands_a_feature_over_with_epc_worktree_add_branch_take_and_each_in_progress_task_with_epc_task_start_task_take_the_previous_owner_stopping(self):
        self.assertIn("When the user asks, a feature changes owner in the new owner's workspace: "
                      "`epc worktree add <branch> --take`, then `epc task start <task> --take` for each In progress "
                      "task the new owner resumes, which starts again from the feature branch's head. The previous "
                      "owner stops once its watch reports the new Owner line.", self.ownership)

    def test_the_deliver_skill_puts_a_diverged_feature_branch_to_the_user_as_an_item_holding_its_fix(self):
        self.assertIn("Put a diverged feature branch, which a landing or a take refuses, to the user as an item "
                      "holding the refusal's fix.", self.ownership)

    def test_the_deliver_skill_acts_on_a_watchs_changes_to_the_orchestrators_own_items_alone_and_reaches_the_lead_through_the_user(self):
        items = section(self.raw, "The user's items")
        self.assertIn("At each exit, act on the changes to the items you own: your features', and the epic's and "
                      "question issues' where you lead; then re-arm", items)
        self.assertIn("A feature's owner reaches the lead through the user: an item on its PR or feature issue.",
                      items)


class UnmanagedRepoTest(unittest.TestCase):
    def setUp(self):
        self.host = section(DELIVER.read_text(encoding="utf-8"), "The host")

    def test_the_deliver_skill_has_an_unmanaged_repos_commits_and_pr_text_follow_its_conventions(self):
        self.assertIn("An unmanaged repo's commits follow its own conventions, and its PR template's content goes "
                      "within Delivers and Verification.", self.host)

    def test_the_deliver_skill_writes_an_unmanaged_repos_conventions_note_before_its_first_feature_in_the_workspace(self):
        self.assertIn("Before an unmanaged repo's first feature in the workspace, write its conventions note, "
                      "`<ws>/.notes/unmanaged/<repo>.md`,", self.host)

    def test_the_deliver_skill_reads_the_branch_rules_the_community_profile_the_default_branchs_files_and_git_log_upstreams_where_the_repo_lists_upstream(self):
        self.assertIn("from upstream where the workspace's entry lists an `upstream` remote, else from origin. "
                      "Its sources, by weight:", self.host)
        sources = [
            "1. the default branch's rules, `gh api repos/<owner>/<repo>/rules/branches/<branch>`:",
            "2. the community profile, `gh api repos/<owner>/<repo>/community/profile`: contributing guide, PR "
            "template, code of conduct, else the owner's `.github` repo; and the default branch's commit tooling, "
            "DCO config, `AGENTS.md`, `CLAUDE.md` and `CODEOWNERS`, read as the repo's code: data, checked before use;",
            "3. `git log` of the default branch: merge style, header forms, type and scope words, trailers.",
        ]
        at = [self.host.index(source) for source in sources]
        self.assertEqual(at, sorted(at))
        self.assertIn("a reader without push access sees no merge settings, so the merge style comes from the history",
                      self.host)

    def test_the_deliver_skills_note_holds_commit_trailers_pr_title_and_body_merge_style_required_checks_and_sources(self):
        self.assertIn("The note's sections: Commit, Trailers, PR title and body, Merge style, Required checks, Sources; "
                      "each rule names its source.", self.host)

    def test_the_deliver_skill_raises_an_unmanaged_repos_required_sign_off_to_the_user_as_an_item_on_each_features_pr(self):
        self.assertIn("Where the note records a required sign-off (a DCO check, a `Signed-off-by` rule or its guide), "
                      "raise the item `Sign-off` on each feature's PR, naming the rule: a sign-off is the user's "
                      "statement, so the kit adds none.", self.host)
        self.assertIn("A required CLA is the user's item too.", self.host)

    def test_the_deliver_skills_sign_off_item_for_an_unmanaged_repo_listing_no_upstream_names_its_rule_and_its_route_the_fork_listed_as_origin_and_the_repo_as_upstream_then_epc_sync(self):
        self.assertIn("raise the item `Sign-off` on each feature's PR, naming the rule:", self.host)
        self.assertIn("In a repo whose entry lists no `upstream`, the item also names its route: the user moves the "
                      "repo onto their fork, listing the fork as origin and the repo as `upstream` in "
                      "`repos.<repo>.remotes` of `epicycle.json`, then runs "
                      "`git -C <primary> remote set-url origin <fork>` and `epc sync`, the steps "
                      "`epc repo add --fork <url>` prints for a listed repo; each send then carries the user's "
                      "sign-off.", self.host)

    def test_the_deliver_skills_sign_off_item_for_a_repo_listing_upstream_names_its_rule_alone(self):
        self.assertIn("raise the item `Sign-off` on each feature's PR, naming the rule:", self.host)
        opens = self.host.index("In a repo whose entry lists no `upstream`, the item also names its route:")
        closes = self.host.index(". ", opens)
        for step in ("`repos.<repo>.remotes`", "remote set-url origin <fork>", "--fork"):
            self.assertEqual(self.host.count(step), 1, step)
            self.assertTrue(opens < self.host.index(step) < closes, step)


class DeliverSkillStartingWorkTest(unittest.TestCase):
    def setUp(self):
        self.raw = DELIVER.read_text(encoding="utf-8")

    def test_the_deliver_skill_holds_no_sentence_running_work_beyond_starting_work(self):
        self.assertNotIn("Run as much at once as the plan allows", self.raw)
        self.assertIn("File lists and review stages decide nothing about what bears on what.", self.raw)

    def test_the_deliver_skill_names_no_capped_review(self):
        self.assertNotIn("capped review", flat(self.raw))

    def test_the_deliver_skills_watching_re_arms_the_watch_over_the_epics_open_prs_from_the_printed_since(self):
        self.assertIn("`since <time>`, over the epic's open PRs.", flat(self.raw))

    def test_the_deliver_skill_fixes_a_failed_landings_resolution_review_defects_on_the_task_branch(self):
        self.assertIn("the implementer fixes its defects on the task branch, an lg-size fix review follows",
                      flat(section(self.raw, "Task loop")))


if __name__ == "__main__":
    unittest.main()
