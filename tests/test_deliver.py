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
from test_model_tiers import MODEL, role_table  # noqa: E402

SECTIONS = ["Sizing", "Plan", "Stacking", "Task loop", "Stop rules", "Feature review", "The user's items", "The host",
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

    def test_the_skill_stacks_the_next_feature_on_one_waiting_for_its_merge(self):
        self.assertIn("A feature waiting on review or merge blocks nothing: the next feature stacks on its branch "
                      "(`epc worktree add <n>`, its Base line naming the parent).", section(self.raw, "Stacking"))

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
        self.assertIn("the reviewer confirms once, and the landing reruns.", loop)

    def test_the_skill_states_the_feature_review_a_senior_and_a_worker_reviewer_each_round_and_the_fix_range_after_the_first(self):
        review = section(self.raw, "Feature review")
        for rule in ("At each feature's end, after `epc worktree check <branch>`, before the PR is marked ready.",
                     "Each round runs a senior-tier and a worker-tier `reviewer` in parallel at high effort.",
                     "Merge their blocking findings by root cause into fix tasks",
                     "Round 1 reviews `<base>..<branch>`, later rounds the last round's fixes and what they touch."):
            with self.subTest(rule=rule):
                self.assertIn(rule, review)

    def test_the_deliver_skills_feature_review_counts_rounds_from_1_and_ends_at_a_round_without_blocking_findings_a_fifth_round_its_cap(self):
        self.assertIn("Rounds count from 1, findings from `F1`.", section(self.raw, "Task loop"))
        review = section(self.raw, "Feature review")
        self.assertIn("Round 1 reviews `<base>..<branch>`,", review)
        self.assertIn("It ends at a round without blocking findings. Once their count stops falling, a finding "
                      "reopens, a fix undoes an earlier one, or a fifth round ends with one, those left go to the user "
                      "as a PR item.", review)

    def test_the_deliver_skill_names_a_finding_outside_its_round_as_item_r_n_f_n(self):
        self.assertIn("A finding outside its round is `<item> R<n>F<n>`, `<item>` the task or the feature's or epic's "
                      "`#<n>`: `<repo>#12.3 R1F2` is task 12.3's round 1, finding 2.", section(self.raw, "Task loop"))

    def test_the_deliver_skill_runs_the_epic_review_once_every_feature_of_the_epic_merged_before_its_release_its_fixes_a_patch_or_a_feature(self):
        close = section(self.raw, "Close")
        step = close[close.index("6. **Epic review**"):]
        self.assertTrue(step.startswith("6. **Epic review**, from `epc sync`'s first `<epic> closed: its features "
                                        "merged`, before the release,"))
        self.assertIn("each a patch or a feature", step)
        self.assertLess(close.index("5. The user merges in base order;"), close.index(step))
        self.assertIn(["Epic review", "`reviewer`, one of each tier", "senior and worker"], role_table(self.raw))

    def test_the_deliver_skills_epic_review_runs_as_the_feature_review_over_the_epics_merged_range_then_its_merged_fixes_until_a_round_without_blocking_findings_a_fifth_round_its_cap(self):
        close = section(self.raw, "Close")
        self.assertIn("as the feature review: round 1 over the epic's merged range, later rounds over its merged fixes, "
                      "each a patch or a feature, until a round without blocking findings, a fifth round its cap;",
                      close[close.index("6. **Epic review**"):])

    def test_the_deliver_skill_runs_the_epic_review_before_it_deletes_the_standing_note(self):
        close = section(self.raw, "Close")
        review = close.index("**Epic review**")
        self.assertLess(review, close.index("Once its last round ends, check the standing note is empty and delete it;"))
        self.assertNotIn("standing note", close[:review])

    def test_the_deliver_skill_puts_the_epic_reviews_findings_left_on_the_epic_through_epc_issue_needs(self):
        close = section(self.raw, "Close")
        self.assertIn("a fifth round its cap; those left go on the epic through `epc issue needs`.",
                      close[close.index("**Epic review**"):])

    def test_the_deliver_skill_arms_the_watch_on_ask_escalates_a_feature_review_on_convergence_and_reviews_feature_review_fixes_at_the_senior_tier(self):
        items = section(self.raw, "The user's items")
        self.assertIn("While a PR or issue is the user's, `epc watch` runs in the background, whatever else runs: "
                      "armed right after `epc pr needs`, `epc issue needs` or `epc pr ready` with the command each "
                      "prints last.", items)
        self.assertIn("re-arm from the watch's last line, `since <time>`, until the item is done.", items)
        review = section(self.raw, "Feature review")
        self.assertIn("Each fix task runs the task loop with a senior-tier `reviewer` given the finding and the "
                      "feature's Decisions.", review)
        self.assertIn("| Review a feature-review fix | `reviewer` | senior |", self.text)

    def test_the_skill_runs_epc_pr_ready_after_check_merge_and_the_feature_review_watches_a_pending_check_and_arms_the_watch_it_prints_once_it_marks_the_pr_ready(self):
        close = section(self.raw, "Close")
        steps = ("2. `epc worktree check <branch>`, then the feature review; after its last fix task, check again.",
                 "4. `epc pr ready <n>`; where it refuses, run the fix each gate names; on a pending check, "
                 "`epc watch --pr <n>`, then `epc pr ready <n>` again. Once ready, arm the command it prints last.")
        self.assertLess(close.index(steps[0]), close.index(steps[1]))
        self.assertEqual(self.text.count("epc watch --pr"), 1)

    def test_the_deliver_skills_status_board_states_the_merge_order_and_the_retarget(self):
        self.assertIn("5. The user merges in base order; the host then retargets a stacked PR to the default branch.",
                      section(self.raw, "Close"))

    def test_the_deliver_skills_feature_review_lands_the_advisory_pass_as_fix_tasks_each_with_its_task_review(self):
        self.assertIn("Advisory findings get one pass, landed as fix tasks, each with its task review.",
                      section(self.raw, "Feature review"))

    def test_the_skill_makes_the_final_pr_body_with_epc_pr_body_which_keeps_epcs_lines_and_boxes_and_writes_review(self):
        self.assertIn("3. Make the PR body final: `epc pr body <n> --file <sections>`, its sections as `templates/pr.md` "
                      "orders them; `epc` keeps its lines and boxes and writes Review, each ruling with its reason.",
                      section(self.raw, "Close"))
        self.assertNotIn("gh pr edit", self.text)

    def test_the_deliver_skill_holds_no_rule_on_the_agents_own_writes_in_the_watch(self):
        items = section(self.raw, "The user's items")
        self.assertIn("re-arm from the watch's last line, `since <time>`, until the item is done.", items)
        self.assertNotRegex(flat(self.text), r"(?i)\byour own writes\b|\bown writes it reports\b")

    def test_the_skill_keeps_the_reads_of_resuming_for_a_harness_without_a_working_watch(self):
        self.assertIn("A harness without a working watch keeps the reads of Resuming",
                      section(self.raw, "The user's items"))
        resuming = section(self.raw, "Resuming")
        for read in ("the PRs and issues assigned to the user", "the feature issues' task lists",
                     "`epc worktree list`", "`git log --grep 'Task: '`", "the standing note"):
            with self.subTest(read=read):
                self.assertIn(read, resuming)

    def test_the_skill_reads_issues_and_prs_through_epc_issue_view_and_epc_pr_view(self):
        self.assertIn("Read issues and PRs through `epc issue view` and `epc pr view`; everything else is plain `gh`.",
                      section(self.raw, "The host"))
        self.assertNotRegex(self.text, r"gh (issue|pr) view")

    def test_the_skill_puts_an_item_to_the_user_with_epc_pr_needs_or_epc_issue_needs(self):
        items = section(self.raw, "The user's items")
        self.assertIn("`epc pr needs <n> --ask <name> <text>` puts an item due before the merge to the user; "
                      "`epc issue needs` puts one due after it", items)
        self.assertIn("`epc issue needs` on the feature issue puts the open finding to the user.",
                      section(self.raw, "Stop rules"))

    def test_the_deliver_skill_names_epc_pr_needs_ask_name_and_done_name(self):
        items = section(self.raw, "The user's items")
        self.assertIn("Once answered, `epc pr needs <n> --done <name> [<answer>]` or `epc issue needs` checks "
                      "it, the answer recorded as the Decision `<name>`;", items)
        self.assertIn("`epc issue decide <n> <name> --file <file>` records each one an item leaves out.", items)

    def test_the_task_loop_starts_every_task_disjoint_from_the_work_in_flight_and_a_sharing_one_once_that_work_lands(self):
        loop = " ".join(section(self.raw, "Task loop").split())
        self.assertIn("Start every task whose files are disjoint from the work in flight, across features too; a "
                      "task sharing a file with work in flight, or waiting on another task, starts once that work "
                      "lands.", loop)

    def test_the_task_loop_puts_the_work_closest_to_a_merge_first(self):
        self.assertIn("Work closest to a merge goes first: a PR's checks, reviews and fixes come before a new task.",
                      " ".join(section(self.raw, "Task loop").split()))

    def test_the_task_loop_has_agents_run_alone_only_the_tests_their_change_touches_where_each_commit_runs_the_check(self):
        self.assertIn("runs the check. Where the hook runs `check.commit`, the commit runs that check in the machine's "
                      "check turn, and agents run alone only the tests their change touches.",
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
        self.assertLess(note, resuming.index("then read the PRs and issues assigned to the user"))
        self.assertLess(resuming.index("the standing note"),
                        resuming.index("while an item is the user's, arm `epc watch --since <time>`."))

    def test_the_pr_template_opens_with_epcs_closes_and_epic_lines(self):
        first, second = (TEMPLATES / "pr.md").read_text(encoding="utf-8").splitlines()[:2]
        self.assertEqual("- Closes <epc's line: #<n>, the feature issue>", first)
        self.assertEqual("- Epic: <epc's line: the feature's epic, or a patch's --epic>", second)

    def test_the_deliver_skill_puts_an_item_due_after_the_merge_on_the_epic_or_a_question_issue(self):
        self.assertIn("`epc issue needs` puts one due after it (publishing, a release, a repository setting) on the epic "
                      "or a question issue, and one for a task held after its route on the feature issue.",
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
                                    "with its ruling and reason>\n"))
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
        self.assertIn("Once its last round ends, check the standing note is empty and delete it; an epic reopened "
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

    def test_the_deliver_skill_sends_a_design_question_at_a_second_review_round_back_to_the_planner(self):
        self.assertIn("A task whose review reaches a second round on a design question goes back to the planner, as "
                      "the plan skill's Sizing says.", section(self.raw, "Plan"))

    def test_the_deliver_skill_moves_each_lasting_decision_into_the_repos_docs_or_the_epics_decisions_at_close(self):
        close = section(self.raw, "Close")
        step = ("1. Each of the feature's Decisions that outlives it moves into the repo's docs, through a task, or "
                "into the epic's Decisions, so briefs point at open issues and docs.")
        self.assertIn(step, close)
        self.assertLess(close.index(step), close.index("2. `epc worktree check <branch>`"))

    def test_the_role_table_gives_the_plan_review_to_senior_tier_reviewers(self):
        self.assertIn(["Review a plan", "`reviewer`", "senior"], role_table(self.raw))

    def test_the_deliver_skill_has_a_tasks_check_run_by_the_commits_pre_commit_hook_where_it_runs_check_commit(self):
        loop = section(self.raw, "Task loop")
        self.assertIn("1. **Implement.** A worker-tier `implementer` commits each step on the task branch; where the "
                      "pre-commit hook runs `check.commit`, each commit, the landing's included, runs the check.",
                      loop)
        self.assertIn("2. **Check.** Rerun any other check on the task's head; the implementer gets a failure "
                      "verbatim.", loop)
        self.assertNotIn("Rerun the task's check on its head", loop)

    def test_the_deliver_skill_records_each_task_and_feature_review_round_with_epc_review_record(self):
        self.assertIn("Record each round: `epc review record <task> --worker|--senior <output>`, the reviewer's tier.",
                      section(self.raw, "Task loop"))
        self.assertIn("Record each round: `epc review record <n> --senior <output> --worker <output>`.",
                      section(self.raw, "Feature review"))

    def test_the_deliver_skill_records_each_ruling_with_epc_review_record_round(self):
        self.assertIn("Record rulings, `epc review record <item> --round <n> --file <rulings>`: fixed or declined by "
                      "the implementer, upheld or overruled by a dispute, the user's by an answered item.",
                      section(self.raw, "Task loop"))
        self.assertIn("record the ruling `the user's` on a finding it answers.", section(self.raw, "The user's items"))

    def test_the_deliver_skill_records_both_reviewers_outputs_as_one_round(self):
        review = section(self.raw, "Feature review")
        self.assertIn("Each round runs a senior-tier and a worker-tier `reviewer` in parallel at high effort. Record each "
                      "round: `epc review record <n> --senior <output> --worker <output>`.", review)


if __name__ == "__main__":
    unittest.main()
