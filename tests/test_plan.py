"""The plan skill and its templates."""

import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PLAN = ROOT / "skills" / "plan" / "SKILL.md"
TEMPLATES = ROOT / "skills" / "plan" / "templates"
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT / "lib"))
from epicycle import body as issue_body  # noqa: E402
from test_agents import PLANNER_DUTIES  # noqa: E402
from test_agents import REVIEWER_DUTIES  # noqa: E402
from test_deliver import SPAN  # noqa: E402
from test_deliver import epc_help  # noqa: E402
from test_deliver import flat  # noqa: E402
from test_deliver import section  # noqa: E402
from test_model_sizes import MODEL  # noqa: E402

SECTIONS = ["Sizing", "Research", "Brief", "The user's decisions", "Issues", "Posting", "Plan review", "Task ids",
            "Open features"]
TEMPLATE_SECTIONS = {
    "epic.md": ["Features", "Open items", "Aim", "Delivers", "Leaves out", "Releases", "Decisions"],
    "feature.md": ["Needs attention", "Tasks", "Decisions", "<repo>#N.1 <title>"],
    "question.md": ["Options", "Decides"],
}
DEPENDS_ON = ("- **Depends on.** <`No open feature.`, else an entry for each open feature that bears on this one:>\n"
              "  - <branch> (#<n>): <what of that feature this one builds on, or would redo if it changed>. Tasks wait "
              "for <point>; the feature review waits for <point>. Judged through its task <k>.\n")
WAITS_FOR = "- **Waits for**: <the tasks that land before it starts; omit the line where the task waits for nothing>\n"
FEATURE_TEMPLATE = """- Epic: #<n>, or <owner>/<repo>#<n> for an epic in another repo
- Base: #<n> or <branch>

## Needs attention

Nothing: agents are working.

## Tasks

- [ ] <repo>#N.1 <title>: Planned

## Decisions

- **<decision>.** <outcome>

## <repo>#N.1 <title>

- **Goal**: <what the task achieves>
- **Interface**: <what consumers see change>; <a foundational change: before or after the next release>
- **Files**: <paths>
- **Spec**: <spec sections and acceptance entries>
- **Acceptance tests**:
  - <a sentence naming one behaviour>
- **Check**: `<command>`. **Verified by**: <agent or user>.
"""


class PlanTest(unittest.TestCase):
    def setUp(self):
        self.raw = PLAN.read_text(encoding="utf-8")
        self.text = flat(self.raw)

    def test_the_plan_skill_holds_its_sections_in_order(self):
        self.assertEqual(re.findall(r"(?m)^## (.+)$", self.raw), SECTIONS)

    def test_the_plan_skill_sizes_each_piece_of_scope_as_a_decision_a_task_in_an_open_feature_a_new_feature_or_an_epic(self):
        self.assertIn("Each piece of scope is one of: - a Decision only; - a task in an open feature; - a new feature; "
                      "- an epic.", section(self.raw, "Sizing"))

    def test_the_plan_skill_gives_a_task_introducing_a_rule_with_conditions_to_the_planner_and_a_settled_task_to_the_orchestrator(self):
        sizing = section(self.raw, "Sizing")
        self.assertIn("You write a Decision, a task in an open feature and a patch where the task's rule is settled.", sizing)
        self.assertIn("A task introducing a rule with conditions goes to the planner, however small, as do a new "
                      "feature and an epic.", sizing)

    def test_the_plan_skill_sends_a_task_whose_fix_review_leaves_a_defect_on_a_design_question_back_to_the_planner_and_holds_no_rule_keyed_on_a_second_round(self):
        self.assertIn("A task whose fix review leaves a defect on a design question, a code slip aside, goes back "
                      "to the planner.", section(self.raw, "Sizing"))
        self.assertNotIn("second round", self.text)

    def test_the_plan_skill_plans_an_epic_with_an_xl_size_planner_at_high_effort_and_a_feature_or_a_change_with_an_lg_size_one_at_high_effort(self):
        self.assertIn("a `planner` researches and writes the plan and its issue files: an xl-size one at high effort "
                      "for an epic, an lg-size one at high effort for a feature or a change.", self.text)

    def test_the_plan_skill_runs_research_as_its_first_step_and_on_its_own(self):
        self.assertIn("Research is planning's first step, and it also runs on its own.", section(self.raw, "Research"))
        self.assertLess(SECTIONS.index("Research"), SECTIONS.index("Brief"))

    def test_the_plan_skill_keeps_research_findings_in_local_notes_and_records_only_the_users_decisions_as_decisions(self):
        research = section(self.raw, "Research")
        self.assertIn("a research report file in local notes.", research)
        self.assertIn("Its findings stay in local notes; only what the user decides becomes a Decision.", research)

    def test_the_plan_skill_briefs_the_planner_with_the_scope_and_a_plan_file_in_the_session_scratchpad(self):
        brief = section(self.raw, "Brief")
        for part in ("the scope and the epic, its Decisions and each repo's base branch;",
                     "the spec sections, increments and accepted designs `AGENTS.md` names;",
                     "the research report, where one exists;", "the plan file, in the session scratchpad."):
            with self.subTest(part=part):
                self.assertIn(part, brief)

    def test_the_plan_skill_puts_the_foundational_changes_and_the_open_questions_to_the_user_before_any_issue_opens(self):
        decisions = section(self.raw, "The user's decisions")
        self.assertIn("Before any issue opens, bring the user the plan's foundational changes and open questions, each "
                      "decision in the form deliver's The user's items gives.", decisions)
        self.assertLess(SECTIONS.index("The user's decisions"), SECTIONS.index("Posting"))

    def test_the_plan_skill_briefs_the_planner_writing_the_issue_files_with_the_templates_path_and_the_issue_rules(self):
        self.assertIn("to write the issue files to a folder in the session scratchpad. That brief gives the path of "
                      "this skill's `templates/` folder and the rules of Issues: each title's form and a feature's "
                      "fields.", section(self.raw, "The user's decisions"))

    def test_the_plan_skill_has_the_orchestrator_adopt_a_low_stakes_recommendation_and_say_so(self):
        self.assertIn("Adopt a low-stakes recommendation yourself and say so.", section(self.raw, "The user's decisions"))

    def test_the_plan_skill_posts_feature_files_with_epc_plan_add_after_making_a_new_epics_issue_and_milestones_with_gh(
            self):
        posting = section(self.raw, "Posting")
        make = ("1. Make a new epic's issue from the planner's epic file, and its milestone in each repo the epic "
                "changes, with `gh`.")
        post = ("2. `epc plan add <epic> <file>...` posts the feature files in merge order, each in the repo its "
                "task ids name, in that repo's milestone of the epic, as its sub-issues;")
        self.assertIn(make, posting)
        self.assertLess(posting.index(make), posting.index(post))
        self.assertIn("`epc plan add --backlog <file>...` posts features outside an epic.", " ".join(posting.split()))

    def test_the_plan_skill_moves_and_cancels_features_with_epc_plan_move_and_epc_plan_cancel(self):
        posting = section(self.raw, "Posting")
        self.assertIn("3. `epc plan move <n> (--epic <epic> [--before <item>] | --backlog)` re-places a posted "
                      "feature; `epc plan cancel <n> --reason <text>` ends one, closed as not planned.", posting)
        self.assertIn("The epic's prose naming the feature stays yours to edit.", posting)

    def test_the_plan_skill_posts_each_question_file_in_its_repos_milestone_of_the_epic(self):
        self.assertIn("Post each question file in its repo's milestone of the epic with `gh issue create`.",
                      section(self.raw, "Posting"))

    def test_the_plan_skill_briefs_each_plan_reviewer_with_a_checkout_of_each_repo_the_epic_changes_at_its_base_branch(self):
        self.assertIn("and a checkout of each repo the epic changes, at its base branch.",
                      section(self.raw, "Plan review"))

    def test_the_plan_skill_briefs_each_plan_reviewer_with_the_changed_decisions_and_the_open_features_relying_on_them(self):
        self.assertIn("Each brief names the epic, its feature issues, any changed Decisions and the open features "
                      "relying on them,", section(self.raw, "Plan review"))

    def test_the_plan_skill_holds_no_rule_on_public_and_private_repos(self):
        for word in ("public", "private"):
            with self.subTest(word=word):
                self.assertNotIn(word, self.raw.lower())

    def test_the_plan_skill_reviews_a_new_epics_plan_with_one_xl_size_and_one_lg_size_reviewer_at_high_effort_the_lg_size_one_on_another_model_family_where_the_harness_offers_one(self):
        self.assertIn("a new epic's plan: one xl-size and one lg-size reviewer in parallel at high effort, the "
                      "lg-size one on another model family where the harness offers one;",
                      flat(section(self.raw, "Plan review")))

    def test_the_plan_skill_reviews_an_added_features_plan_with_one_lg_size_and_one_md_size_reviewer_at_high_effort_the_md_size_one_on_another_model_family_where_the_harness_offers_one(self):
        self.assertIn("a feature added to an epic: one lg-size and one md-size reviewer in parallel at high effort, "
                      "the md-size one on another model family where the harness offers one;",
                      flat(section(self.raw, "Plan review")))

    def test_the_plan_skill_reviews_a_re_planned_rest_or_a_changed_decision_with_one_lg_size_reviewer_at_medium_effort(self):
        self.assertIn("an epic's rest re-planned, or a changed Decision of an open feature that another open feature "
                      "relies on: one lg-size reviewer at medium effort;", flat(section(self.raw, "Plan review")))

    def test_the_plan_skill_runs_one_plan_review_for_the_changes_made_together(self):
        self.assertIn("one review covers the changes made together.", section(self.raw, "Plan review"))

    def test_the_plan_skill_runs_no_plan_review_for_a_patch_or_a_task_added_to_an_open_feature(self):
        self.assertIn("A patch and a task added to an open feature take no plan review.",
                      section(self.raw, "Plan review"))

    def test_the_plan_skill_merges_the_plan_reviews_findings_by_root_cause_into_the_issues_records_its_rulings_as_decisions_and_puts_a_finding_turning_on_the_users_choice_to_the_user(self):
        review = section(self.raw, "Plan review")
        self.assertIn("One pass: merge the findings by root cause, write the fixes into the issues and record your "
                      "rulings as Decisions.", review)
        self.assertIn("A finding that turns on the user's choice goes to the user as a decision.", review)

    def test_the_plan_skill_numbers_a_features_tasks_by_its_issue(self):
        self.assertIn("Issue `<n>` of `<repo>` holds tasks `<repo>#<n>.1`, `<repo>#<n>.2` and on;",
                      section(self.raw, "Task ids"))

    def test_the_plan_skill_has_a_line_of_features_merge_in_the_epics_sub_issue_order(self):
        ids = section(self.raw, "Task ids")
        self.assertIn("A line of features merges in the epic's sub-issue order, so inserting a feature renumbers "
                      "nothing.", ids)
        self.assertNotIn("Merge order is", ids)

    def test_the_plan_skill_adds_a_task_to_an_open_feature_as_a_numbered_task_section_and_a_planned_task_line(self):
        self.assertIn("A task added to an open feature is a new numbered task section and a Planned task line in its "
                      "issue", section(self.raw, "Open features"))

    def test_the_plan_skill_ends_a_covered_planned_task_with_epc_task_cancel(self):
        self.assertIn("a Planned task a later one covers ends with `epc task cancel <task> --reason <text>`.",
                      section(self.raw, "Open features"))
        self.assertNotIn("its line and section with it", self.raw)

    def test_the_plan_skill_adds_and_re_plans_a_task_of_an_open_feature_with_epc_task_add_and_epc_task_edit(self):
        open_features = flat(section(self.raw, "Open features"))
        self.assertIn("`epc task add <n> --title <title> --file <section>` writes both and prints the task.", open_features)
        self.assertIn("`epc task edit <task> [--title <title>] [--file <section>]` re-plans a task.", open_features)

    def test_the_plan_skill_states_the_issue_rules(self):
        issues = section(self.raw, "Issues")
        for rule in ("The epic issue, from `templates/epic.md`, sits in one repo.",
                     "Each repo the epic changes holds its milestone, whose description holds "
                     "`Epic: <owner>/<repo>#<n>`.",
                     "and the spec sections and acceptance entries, where `AGENTS.md` names them.",
                     "Issue types Epic and Feature where the host offers them; else the epic's title opens with "
                     "`Epic <nn>:`.",
                     "An open question is an issue in the milestone, from `templates/question.md`.",
                     "A decision lives in the narrowest issue it governs."):
            with self.subTest(rule=rule):
                self.assertIn(rule, issues)

    def test_the_plan_skill_gives_a_feature_an_issue_titled_for_its_branch_as_its_plan_before_work_starts(self):
        self.assertIn("A feature issue, from `templates/feature.md`, is its plan, written before work starts. It is "
                      "titled \"`<branch>`: summary\"", section(self.raw, "Issues"))

    def test_the_plan_skill_states_no_duty_the_planner_or_reviewer_agent_states(self):
        for pattern in list(PLANNER_DUTIES.values()) + list(REVIEWER_DUTIES.values()):
            with self.subTest(duty=pattern):
                self.assertNotRegex(self.text, pattern)

    def test_the_plan_skill_names_no_model(self):
        self.assertIsNone(MODEL.search(self.raw))

    def test_each_epc_command_and_option_the_plan_skill_names_is_one_epc_accepts(self):
        spans = [s for s in SPAN.findall(self.raw) if s.startswith("epc ")]
        self.assertTrue(spans)
        for span in spans:
            words = span.split()[1:]
            command = [w for w in words[:2] if re.fullmatch(r"[a-z]+", w)]
            with self.subTest(span=span):
                status, usage = epc_help(*command)
                self.assertEqual(status, 0)
                self.assertRegex(usage, r"(?m)^%s( |$)" % re.escape(" ".join(("epc", *command))))
        for option in ("--before <item>", "--backlog"):
            with self.subTest(option=option):
                self.assertIn(option, self.raw)
                self.assertIn(option, epc_help("plan", "add")[1])

    def test_the_feature_template_holds_needs_attention_ahead_of_tasks_and_numbers_its_tasks_repo_n_1_and_on(self):
        text = (TEMPLATES / "feature.md").read_text(encoding="utf-8")
        self.assertLess(text.index("\n## Needs attention\n"), text.index("\n## Tasks\n"))
        self.assertEqual(text.count("\n## Needs attention\n\n%s\n" % issue_body.EMPTY_NEEDS), 1)
        self.assertIsNone(issue_body.pending(text))
        self.assertIn("\n- [ ] <repo>#N.1 <title>: Planned\n", text)
        self.assertIn("\n## <repo>#N.1 <title>\n", text)
        self.assertIn("- **Spec**: <spec sections and acceptance entries>", text)

    def test_the_feature_templates_interface_field_holds_a_foundational_changes_mark_before_or_after_the_release(self):
        text = (TEMPLATES / "feature.md").read_text(encoding="utf-8")
        self.assertIn("- **Interface**: <what consumers see change>; <a foundational change: before or after the next "
                      "release>\n", text)

    def test_the_plan_skill_makes_a_feature_one_repo_and_work_across_repos_an_epic_of_single_repo_features(self):
        issues = section(self.raw, "Issues")
        self.assertIn("gives its Base: a feature of its repo, else its repo's base branch; each task its goal, "
                      "interface, files,", " ".join(issues.split()))
        self.assertIn("A feature is one repo: one branch, one issue, one PR. Work across repos is an epic of "
                      "single-repo features; a branch name may serve in several repos, each its own feature.", issues)
        self.assertNotRegex(self.raw, r"lead repo|feature across repos|merge order;")

    def test_the_plan_skill_numbers_a_patchs_task_repo_0_1_and_repo_n_1_once_its_issue_opens(self):
        self.assertIn("a patch's task is `<repo>#0.1`, `<repo>#<n>.1` once its issue opens.",
                      section(self.raw, "Task ids"))

    def test_the_feature_template_names_each_task_by_its_repo_and_holds_no_repo_field(self):
        template = (TEMPLATES / "feature.md").read_text(encoding="utf-8")
        self.assertIn("- [ ] <repo>#N.1 <title>: Planned", template)
        self.assertNotIn("**Repo**", template)

    def test_the_feature_template_holds_no_repos_line(self):
        self.assertNotRegex((TEMPLATES / "feature.md").read_text(encoding="utf-8"), r"(?m)^- Repos:")

    def test_the_feature_templates_other_sections_show_their_format(self):
        feature = (TEMPLATES / "feature.md").read_text(encoding="utf-8")
        self.assertIn("\n## Tasks\n\n- [ ] <repo>#N.1 <title>: Planned\n", feature)
        self.assertIn("\n## Decisions\n\n- **<decision>.** <outcome>\n", feature)
        self.assertNotIn("Nothing yet.", feature)

    def test_the_feature_templates_decisions_hold_a_depends_on_line_and_its_other_sections_stay_as_they_are(self):
        feature = (TEMPLATES / "feature.md").read_text(encoding="utf-8")
        self.assertIn("\n## Decisions\n\n- **<decision>.** <outcome>\n" + DEPENDS_ON + "\n## ", feature)
        self.assertEqual(feature.replace(DEPENDS_ON, "", 1).replace(WAITS_FOR, "", 1), FEATURE_TEMPLATE)

    def test_the_feature_templates_task_section_holds_a_waits_for_line_after_its_goal_and_its_other_sections_stay_as_they_are(self):
        feature = (TEMPLATES / "feature.md").read_text(encoding="utf-8")
        self.assertIn("\n- **Goal**: <what the task achieves>\n" + WAITS_FOR + "- **Interface**: ", feature)
        self.assertEqual(feature.count(WAITS_FOR), 1)
        self.assertEqual(feature.replace(WAITS_FOR, "", 1).replace(DEPENDS_ON, "", 1), FEATURE_TEMPLATE)

    def test_the_plan_skill_gives_a_task_its_waits_for_where_it_waits(self):
        self.assertIn("A task's fields hold its Waits for where it waits; a task waiting for nothing omits the line.",
                      section(self.raw, "Issues"))

    def test_the_planner_omits_the_waits_for_line_of_a_task_waiting_for_nothing(self):
        text = " ".join((ROOT / "agents" / "planner.md").read_text(encoding="utf-8").split())
        self.assertIn("A task waiting for nothing omits its Waits for line.", text)

    def test_the_plan_skill_writes_each_siblings_task_id_into_a_posted_waits_for_through_epc_task_edit(self):
        self.assertIn("Once `epc plan add` posts the features, write each sibling's task id in place of "
                      "`` `<branch>` task <k> `` with `epc task edit <task> --file <section>`.",
                      section(self.raw, "Posting"))

    def test_the_plan_skill_blocks_a_task_whose_point_is_a_pr_ready_or_a_merge_through_epc_task_block_on_that_pr(self):
        self.assertIn("A task whose point in `Depends on` is a PR ready or a merge takes `epc task block <task> <n>`, "
                      "`<n>` the named feature's PR, else its feature issue while it has no PR.",
                      section(self.raw, "Posting"))

    def test_the_plan_skills_brief_names_the_epics_open_features(self):
        self.assertIn("- the epic's open features;", section(self.raw, "Brief"))

    def test_the_plan_skill_gives_the_form_of_a_features_depends_on_and_its_four_points(self):
        issues = section(self.raw, "Issues")
        self.assertIn("A feature issue's Decision `Depends on` holds one entry for each open feature that bears on it: "
                      "`<branch> (#<n>): <what of that feature this one builds on, or would redo if it changed>. "
                      "Tasks wait for <point>; the feature review waits for <point>. Judged through its task <k>.`",
                      issues)
        self.assertIn("A point is one of: nothing; its tasks `<k>`, named, landed; its PR ready; its merge.", issues)
        self.assertIn("A feature nothing bears on holds `No open feature.`", issues)
        self.assertLess(issues.index("A feature issue, from"), issues.index("A feature issue's Decision `Depends on`"))

    def test_the_plan_skills_re_judgement_runs_an_lg_size_planner_at_high_effort_and_writes_its_answer_with_epc_issue_decide(self):
        self.assertIn("A re-judgement, when the deliver skill's Stacking asks for one, is an lg-size `planner` at "
                      "high effort, briefed with the feature, its record, the change and an answer file in the session "
                      "scratchpad; "
                      "`epc issue decide <n> \"Depends on\" --file <file>` writes the Decision's text from that file, "
                      "and `epc task edit` re-plans each task its return names wrong.",
                      section(self.raw, "Open features"))

    def test_the_epic_templates_features_read_nothing_yet_and_its_open_items_nothing_open(self):
        self.assertIn("## Features\n\nNothing yet.\n\n## Open items\n\nNothing open.\n",
                      (TEMPLATES / "epic.md").read_text(encoding="utf-8"))

    def test_each_templates_headings_are_exactly_its_sections_and_the_skill_holding_it_names_it(self):
        self.assertEqual(sorted(p.name for p in TEMPLATES.iterdir()), sorted(TEMPLATE_SECTIONS))
        for name, sections in TEMPLATE_SECTIONS.items():
            with self.subTest(template=name):
                text = (TEMPLATES / name).read_text(encoding="utf-8")
                self.assertEqual(re.findall(r"(?m)^#+ (.+)$", text), sections)
                self.assertIn(f"`templates/{name}`", self.raw)


if __name__ == "__main__":
    unittest.main()
