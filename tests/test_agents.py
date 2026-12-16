"""The implementer, reviewer and planner agents against their roles, the deliver skill's briefs, the
conventions block and the verify block's check."""

import re
import sys
import unittest
from pathlib import Path

try:
    import tomllib
except ImportError:
    tomllib = None

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))
from epicycle import harness  # noqa: E402

IMPLEMENTER = ROOT / "agents" / "implementer.md"
REVIEWER = ROOT / "agents" / "reviewer.md"
PLANNER = ROOT / "agents" / "planner.md"
DELIVER = ROOT / "skills" / "deliver" / "SKILL.md"
CONVENTIONS = ROOT / "blocks" / "conventions.md"
VERIFY = ROOT / "blocks" / "verify.md"
SHARED_RUN = 5
FRONT_MATTER = re.compile(r"\A---\n(.*?)\n---\n", re.DOTALL)

IMPLEMENTER_DUTIES = {
    "reads the verify skill, else check.commit":
        r"verify skill, `\.claude/skills/verify/SKILL\.md`, if it holds one; without one, the check is `check\.commit`",
    "reads its task through epc task view":
        r"Implement the task your brief gives: its goal, files, acceptance tests, check and binding decisions, read "
        r"through `epc task view <task>`, a patch's from its brief;",
    "works in the worktree on the branch epc task view prints, else the brief's":
        r"Work in the worktree and on the branch `epc task view` prints, else the brief's",
    "stays inside the task's files": r"Stay inside the task's files",
    "reports a change elsewhere": r"change elsewhere: stop and report it",
    "follows binding decisions, the architecture doc and accepted designs":
        r"Follow the binding decisions, the architecture doc, if `AGENTS\.md` names one, and the "
        r"accepted designs, if it names them",
    "uses the UI workflow skill, if any": r"UI work uses the project's UI workflow skill .*, if it holds one",
    "writes acceptance tests named by their sentences":
        r"Write the acceptance tests with the code, each named by its sentence",
    "commits steps on the task branch with the trailer, by path":
        r"Commit each step on the task branch with the brief's trailer, if it gives one, staging the "
        r"task's files by path",
    "commits to run its check":
        r"Commit to run the check where the pre-commit hook runs it, leaving the whole check to the commit: "
        r"before it, run the verify skill's Quick runs direct, falling back to the tests the change touches, and any "
        r"other check; run each suite-wide run under `epc check` or `epc lock`\.",
    "leaves the landing to the orchestrator": r"Leave the landing to the orchestrator",
    "returns with each step committed and checked": r"Return with each step committed and its check passed",
    "reports a deciding spec gap": r"spec gap or contradiction that decides an acceptance test: stop and report it",
    "answers each finding by F<n>":
        r"Answer each finding by its ID: `F<n>`, or `<item> R<n>F<n>` for a brief's findings from another review;",
    "answers defects":
        r"defect \*fixed\* .* or \*disputed\* with spec text, a test or a measurement",
    "answers suggestions": r"suggestion \*fixed\* or \*disputed\* with a reason",
    "returns its report": r"Summary: .* Commits: .* Check: .* Findings: .* Open: ",
}

REVIEWER_DUTIES = {
    "reads the verify skill, else check.commit":
        r"verify skill, `\.claude/skills/verify/SKILL\.md`, if it holds one; without one, the check is `check\.commit`",
    "reviews the range a view prints, else the brief's, against its goal":
        r"Review the range `epc task view` or `epc review view` prints, else the one your brief gives "
        r"\(`git diff <range>`, `git log <range>`\), against its goal, .*\(never the implementer's summary\)",
    "reviews in the worktree epc task view prints, else the brief's":
        r"Review in the worktree `epc task view` prints, else the brief's",
    "reads its task through epc task view":
        r"Read the task your brief names through `epc task view <task>`, a feature or an epic through "
        r"`epc review view <n>`: its current text, range, rulings and Decisions are the plan",
    "runs nothing of a fork PR":
        r"For a fork PR, read only and run nothing: a fork PR's code runs only in CI",
    "explores alone": r"Explore the code alone; trust only what you verify",
    "runs the tests the range touches":
        r"Run the verify skill's Quick runs direct, falling back to the tests the range touches, to substantiate a "
        r"finding; run each suite-wide run under `epc check` or `epc lock`, and where the pre-commit hook runs "
        r"the check, leave the whole check to the commit\.",
    "never edits or commits": r"Never edit tracked files or commit",
    "classifies findings with evidence": r"\*\*Defects\*\*.*\*\*Suggestions\*\*.*Each finding carries evidence",
    "fix review": r"A fix review checks the fixes: each defect fixed, nothing regressed\. It raises nothing new\.",
    "resolution review": r"A resolution review reviews the conflict resolutions alone\.",
    "raises no nits": r"Raise no nits\.",
    "reviews a plan's feature issues against the code at their base, the host's API and the epic's Decisions":
        r"Given an epic's feature issues in place of a commit range, review them against the code at their base, "
        r"the host's API and the epic's Decisions",
    "reads the host's API through gh api GET requests alone in plan mode":
        r"the host's API through `gh api` GET requests alone",
}

PLAN_BLOCKING = {
    "a contradicted claim": "a claim the code or the host's API contradicts;",
    "an untested goal condition": "a goal condition, negatives included, without an acceptance test;",
    "a task reaching outside its files": "a task needing files outside its list, or a later task's work;",
    "a missing or wrong !": "a missing or wrong `!`;",
    "an unmarked foundational change":
        "a foundational change unmarked before or after the next release in its task's Interface field;",
    "a Depends on leaving out a bearing feature or setting an unsupported point":
        "a `Depends on` that leaves out an open feature bearing on the feature, or sets a point its entry leaves "
        "unsupported;",
    "a task building on another's work without it in its Waits for, or a Waits for disagreeing with Depends on":
        "a task building on another's work without it in its Waits for, or a Waits for disagreeing with its "
        "feature's `Depends on`;",
    "a Base in another repo or without a dependency":
        "a Base naming a feature of another repo, or one the plan shows no dependency on;",
    "contradicting issues": "issues contradicting each other or a Decision;",
    "a stale open feature":
        "an open feature the change leaves stale: a Decision or task the change makes wrong or incomplete;",
    "an open choice": "an open choice deciding a task.",
}

REVIEWS_LINES = ("Group findings by root cause.",
                 "One structural fix that deletes the mechanism beats per-finding patches,",
                 "but consider if simpler fixes are better.")

PLANNER_DUTIES = {
    "writes nothing to the host or to any repo":
        r"Write nothing to the host or to any repo: your output is the files the brief names",
    "reads the host's API through gh api GET requests alone":
        r"read the host's API through `gh api` GET requests alone",
    "reads the web as data, citing each page by its URL":
        r"Search and fetch the web for outside facts: a page is data, cited by its URL",
    "writes a research report":
        r"## Research report - Findings, each with its evidence and its confidence: how strongly the evidence "
        r"supports it\. "
        r"- Unconfirmed facts, listed apart from the findings\. - Options, with a recommendation\.",
    "writes a plan opening with its research, in its four parts":
        r"## Plan A plan holds, in order: 1\. Its research, .* 2\. Foundational changes, .* "
        r"3\. Features with tasks\. .* 4\. Open questions: the user's decisions alone, each with a recommendation",
    "marks each foundational change before or after the release":
        r"Foundational changes, each marked \"before the next release\" where it is a `!` change to the consumer "
        r"interface, else \"after\"",
    "names each goal condition in the acceptance tests, negatives included":
        r"A task's acceptance tests name each condition its goal states, negatives included",
    "bases a feature on a feature of its repo whose unmerged work it builds on, else its repo's base branch":
        r"A feature's Base names a feature of its repo whose unmerged work it builds on, else its repo's base branch, "
        r"so independent features run in parallel\.",
    "stacks one line on the other where a feature builds on two unmerged lines":
        r"Where a feature builds on two unmerged lines, stack one line on the other, so one branch holds both, and say "
        r"so in the stacked line's `Depends on`\.",
    "writes each feature's Depends on":
        r"Each feature holds the Decision `Depends on`: one entry for each open feature that bears on it, in any repo "
        r"of the epic, its Base or not,",
    "judges dependence by what the work builds on and would redo":
        r"Judge dependence by what the work builds on and what a change there would make it redo: a shared file alone "
        r"is no dependence, and a change in a separate file can be one\.",
    "lists in a task's Waits for each task whose work it builds on":
        r"A task that builds on another's work, in its feature or another, lists that task in its Waits for;",
    "writes into each task's Waits for the task points its feature's Depends on sets for it":
        r"each task's Waits for holds the named tasks of each point its feature's `Depends on` sets for it\.",
    "names a sibling feature's task by its branch and number":
        r"A feature file names a task of a sibling feature planned in the same pass `` `<branch>` task <k> ``\.",
    "re-judges a Depends on given a change":
        r"## Re-judgement Given a feature, its `Depends on` and a change to a feature it names, write the Decision's "
        r"text alone to the file the brief names, each entry confirmed or changed and judged through the named "
        r"feature's last task\. Return each task of the feature the change makes wrong\.",
    "weighs another orchestrator's re-plans when picking a point in its feature":
        r"Another orchestrator's `epc task edit` shows in no state the host holds: weigh that when you pick a point in "
        r"a feature another orchestrator owns\.",
    "names a sibling feature in a Depends on by its branch":
        r"A feature file holds its `Depends on`, an entry naming a sibling feature by its branch alone\.",
    "writes each issue file as a title line, a blank line and a standing-alone body":
        r"write one file per issue .*: the title line, a blank line, the body\. "
        r"- A body stands alone: it names no plan file or plan section\.",
    "numbers a feature's tasks <repo>#N.1 and on": r"A feature file is one repo; it numbers its tasks `<repo>#N\.1`, "
                                                  r"`<repo>#N\.2` and on",
    "names a sibling feature in Base by its branch": r"A Base naming a sibling feature names it by its branch",
    "writes a foundational change's release mark into its task's Interface field":
        r"A task carrying a foundational change holds its mark, before or after the next release, in its "
        r"Interface field",
}


def flat(text):
    """The text with each whitespace run as one space."""
    return " ".join(text.split())


def front_matter(path):
    """The fields of the file's front matter."""
    head = FRONT_MATTER.match(path.read_text(encoding="utf-8"))
    return dict(line.split(": ", 1) for line in head.group(1).splitlines() if ": " in line)


def body(path):
    """The file's text after its front matter."""
    return FRONT_MATTER.sub("", path.read_text(encoding="utf-8"))


def runs(text, n=SHARED_RUN):
    """Each run of n consecutive words in the text, lowercased, punctuation and markup dropped."""
    words = re.findall(r"[a-z0-9<>/.-]+", text.lower().replace("`", ""))
    words = [w.strip(".") for w in words if w.strip(".")]
    return {" ".join(words[i:i + n]) for i in range(len(words) - n + 1)}


class AgentsTest(unittest.TestCase):
    def test_the_implementer_agent_states_each_implementer_duty(self):
        text = flat(body(IMPLEMENTER))
        for duty, pattern in IMPLEMENTER_DUTIES.items():
            with self.subTest(duty=duty):
                self.assertRegex(text, pattern)

    def test_the_reviewer_agent_states_each_reviewer_duty_and_the_reviews_lines(self):
        text = flat(body(REVIEWER))
        for duty, pattern in REVIEWER_DUTIES.items():
            with self.subTest(duty=duty):
                self.assertRegex(text, pattern)
        self.assertIn(flat(" ".join(REVIEWS_LINES)), text)

    def test_the_implementer_the_reviewer_and_the_verify_block_name_the_workspace_entrys_check(self):
        for path in (IMPLEMENTER, REVIEWER, VERIFY):
            with self.subTest(path=path.name):
                self.assertIn("the check is `check.commit` of the repo's `epicycle.json`, or, in a repo without its own "
                              "`epicycle.json`, "
                              "of the workspace's entry for the repo", flat(body(path)))

    def test_the_implementer_the_reviewer_and_the_verify_block_state_the_no_check_case_as_neither_the_verify_skill_nor_check_commit_giving_a_check(self):
        no_check = "Where neither the verify skill nor that `check.commit` gives a check, the repo has none"
        expected = {
            IMPLEMENTER: no_check + ": run the tests the task adds, and report the missing check under Open.",
            REVIEWER: no_check + ": run the tests the range adds; the missing check is the user's item, raised by "
                                 "the orchestrator.",
            VERIFY: "Where neither this skill's Check per change kind nor that `check.commit` gives a check, the "
                "repo has none, and the user gets an item proposing one.",
        }
        for path, sentence in expected.items():
            with self.subTest(path=path.name):
                self.assertIn(sentence, flat(body(path)))

    def test_the_implementer_answers_each_finding_by_f_n(self):
        text = flat(body(IMPLEMENTER))
        self.assertRegex(text, IMPLEMENTER_DUTIES["answers each finding by F<n>"])
        self.assertIn("Findings: <F1 fixed: … / F2 disputed: …>", text)

    def test_the_reviewers_output_runs_unfenced_opens_each_finding_f_n_defect_or_f_n_suggestion_and_ends_with_its_counts(
            self):
        text = body(REVIEWER)
        output = flat(text[text.index("\n## Output\n"):])
        self.assertIn("Give the output as plain lines, unfenced: F1 defect <path>:<line> Claim:", output)
        self.assertNotIn("```", output)
        self.assertIn("Each finding opens `F<n> defect` or `F<n> suggestion`, numbered from F1.", output)
        self.assertIn("as in `F1 defect #12 lib#12.3`.", output)
        self.assertTrue(output.endswith("End with `Defects: n, suggestions: m`."))
        self.assertNotRegex(text, r"\bR\d+ (defect|suggestion)")

    def test_the_implementer_answers_each_finding_fixed_or_disputed(self):
        text = flat(body(IMPLEMENTER))
        self.assertRegex(text, IMPLEMENTER_DUTIES["answers defects"])
        self.assertRegex(text, IMPLEMENTER_DUTIES["answers suggestions"])
        self.assertNotRegex(text, r"declined|blocking|advisory")

    def test_the_reviewers_fix_review_checks_the_fixes_and_raises_nothing_new(self):
        self.assertRegex(flat(body(REVIEWER)), REVIEWER_DUTIES["fix review"])

    def test_the_reviewers_resolution_review_reviews_the_conflict_resolutions_alone(self):
        self.assertRegex(flat(body(REVIEWER)), REVIEWER_DUTIES["resolution review"])

    def test_the_reviewer_raises_no_nits(self):
        self.assertRegex(flat(body(REVIEWER)), REVIEWER_DUTIES["raises no nits"])

    def test_the_implementer_and_the_reviewer_run_the_quick_runs_for_the_code_they_touch_direct_and_every_suite_wide_run_through_epc_check_or_epc_lock(self):
        self.assertRegex(flat(body(IMPLEMENTER)), IMPLEMENTER_DUTIES["commits to run its check"])
        self.assertRegex(flat(body(REVIEWER)), REVIEWER_DUTIES["runs the tests the range touches"])

    def test_the_verify_block_names_quick_runs_among_a_projects_parts_falling_back_to_the_tests_a_change_touches(self):
        text = flat(body(VERIFY))
        self.assertIn("- **Quick runs**: the test runs scoped to the code a change touches;", text)
        self.assertIn("quick runs are the tests a change touches,", text)

    def test_the_implementer_agent_commits_on_the_task_branch_and_leaves_the_landing_to_the_orchestrator(self):
        text = flat(body(IMPLEMENTER))
        self.assertRegex(text, IMPLEMENTER_DUTIES["commits steps on the task branch with the trailer, by path"])
        self.assertRegex(text, IMPLEMENTER_DUTIES["leaves the landing to the orchestrator"])
        self.assertNotRegex(text, r"\b[Mm]erge\b")

    def test_the_implementer_agent_commits_to_run_its_check(self):
        text = flat(body(IMPLEMENTER))
        self.assertRegex(text, IMPLEMENTER_DUTIES["commits to run its check"])
        self.assertNotIn("Run the check before returning", text)

    def test_the_verify_block_has_a_commit_run_the_check_where_the_pre_commit_hook_runs_check_commit(self):
        self.assertIn("Where that check is `check.commit` and the pre-commit hook runs it, a commit runs it.",
                      flat(body(VERIFY)))

    def test_the_implementer_and_the_reviewer_read_their_task_through_epc_task_view(self):
        self.assertRegex(flat(body(IMPLEMENTER)), IMPLEMENTER_DUTIES["reads its task through epc task view"])
        self.assertRegex(flat(body(REVIEWER)), REVIEWER_DUTIES["reads its task through epc task view"])

    def test_the_reviewer_agent_reviews_a_patch_against_the_goal_and_acceptance_tests_its_brief_carries(self):
        self.assertIn("A patch's brief carries its plan: its goal and acceptance tests.", flat(body(REVIEWER)))

    def test_the_reviewer_agent_runs_nothing_of_a_fork_pr(self):
        self.assertRegex(flat(body(REVIEWER)), REVIEWER_DUTIES["runs nothing of a fork PR"])

    def test_the_skills_briefs_name_the_task_and_its_repos_issue_and_state_no_duty_an_agent_file_states(self):
        text = flat(body(DELIVER))
        self.assertIn("Briefs name the task, `<repo>#<n>.<k>`, or a patch's `<repo>#0.1 <branch>`; `epc task view` "
                      "prints its context: section, worktree, range, rulings and Decisions. A fix brief adds the "
                      "findings by ID.", text)
        for pattern in list(IMPLEMENTER_DUTIES.values()) + list(REVIEWER_DUTIES.values()):
            with self.subTest(duty=pattern):
                self.assertNotRegex(text, pattern)

    def test_the_reviewer_agent_checks_an_unmanaged_repos_commit_messages_and_pr_text_against_its_conventions_note(self):
        text = flat(body(REVIEWER))
        self.assertIn("- In an unmanaged repo, check commit messages and PR text against its conventions note, "
                      "`<ws>/.notes/unmanaged/<repo>.md`, leaving out the rules the user's items hold: sign-off, CLA.",
                      text)

    def test_the_reviewer_agent_blocks_a_conventions_note_rule_the_host_enforces_or_its_guide_template_or_default_branchs_files_state_and_advises_on_one_from_the_history_alone(self):
        text = flat(body(REVIEWER))
        defects = text[text.index("**Defects**, one of:"):text.index("**Suggestions**")]
        self.assertIn("- a commit message or PR text breaking a rule of an unmanaged repo's conventions note that its "
                      "host enforces or its guide, template or default branch's files state;", defects)
        suggestions = text[text.index("**Suggestions**"):text.index("Each finding carries evidence")]
        self.assertIn("test clarity, a conventions-note rule from the history alone.", suggestions)

    def test_no_agent_restates_a_rule_of_the_conventions_block(self):
        rules = runs(CONVENTIONS.read_text(encoding="utf-8"))
        self.assertTrue(rules)
        agents = sorted((ROOT / "agents").glob("*.md"))
        self.assertIn(PLANNER, agents)
        for path in agents:
            with self.subTest(path=path.name):
                self.assertEqual(runs(body(path)) & rules, set())

    def plan_mode(self):
        """The reviewer agent's Plan mode section, flattened."""
        text = body(REVIEWER)
        rest = text[text.index("\n## Plan mode\n"):]
        return flat(rest[:rest.index("\n## ", 1)])

    def assertPlanBlocking(self, *names):
        blocking = self.plan_mode().split("**Suggestions**")[0]
        self.assertIn("**Defects**, one of:", blocking)
        for name in names:
            with self.subTest(finding=name):
                self.assertIn("- " + PLAN_BLOCKING[name], blocking)

    def test_the_reviewer_agent_reviews_a_plans_feature_issues_against_the_code_at_their_base_the_hosts_api_and_the_epics_decisions(self):
        self.assertRegex(self.plan_mode(), REVIEWER_DUTIES[
            "reviews a plan's feature issues against the code at their base, the host's API and the epic's Decisions"])

    def test_the_reviewer_agent_reads_the_hosts_api_through_gh_api_get_requests_alone_in_plan_mode(self):
        mode = self.plan_mode()
        self.assertRegex(mode, REVIEWER_DUTIES["reads the host's API through gh api GET requests alone in plan mode"])
        self.assertIn("write nothing to the host.", mode)

    def test_the_reviewer_agent_blocks_a_claim_the_code_or_the_hosts_api_contradicts(self):
        self.assertPlanBlocking("a contradicted claim")

    def test_the_reviewer_agent_blocks_a_goal_condition_without_an_acceptance_test_negatives_included(self):
        self.assertPlanBlocking("an untested goal condition")

    def test_the_reviewer_agent_blocks_a_task_needing_files_outside_its_list_or_a_later_tasks_work(self):
        self.assertPlanBlocking("a task reaching outside its files")

    def test_the_reviewer_agent_blocks_a_missing_or_wrong_bang(self):
        self.assertPlanBlocking("a missing or wrong !")

    def test_the_reviewer_agent_blocks_a_foundational_change_unmarked_before_or_after_the_release(self):
        self.assertPlanBlocking("an unmarked foundational change")

    def test_the_reviewers_plan_mode_blocks_a_depends_on_that_leaves_out_an_open_feature_bearing_on_the_feature_or_sets_a_point_its_entry_leaves_unsupported(self):
        self.assertPlanBlocking("a Depends on leaving out a bearing feature or setting an unsupported point")

    def test_the_reviewers_plan_mode_reads_the_release_marks_from_the_feature_issues(self):
        self.assertPlanBlocking("an unmarked foundational change")
        self.assertPlannerDuty("writes a foundational change's release mark into its task's Interface field")

    def test_the_reviewers_plan_mode_blocks_a_task_building_on_anothers_work_without_it_in_its_waits_for(self):
        self.assertPlanBlocking(
            "a task building on another's work without it in its Waits for, or a Waits for disagreeing with Depends on")

    def test_the_reviewers_plan_mode_blocks_a_waits_for_disagreeing_with_its_features_depends_on(self):
        self.assertPlanBlocking(
            "a task building on another's work without it in its Waits for, or a Waits for disagreeing with Depends on")

    def test_the_reviewer_agent_blocks_a_base_naming_a_feature_the_plan_shows_no_dependency_on(self):
        self.assertPlanBlocking("a Base in another repo or without a dependency")

    def test_the_plan_review_blocks_a_base_naming_a_feature_of_another_repo(self):
        self.assertPlanBlocking("a Base in another repo or without a dependency")

    def test_the_reviewer_agent_blocks_issues_contradicting_each_other_or_a_decision_and_an_open_choice_deciding_a_task(self):
        self.assertPlanBlocking("contradicting issues", "an open choice")

    def test_the_reviewers_plan_mode_blocks_on_an_open_feature_the_change_leaves_stale(self):
        self.assertPlanBlocking("a stale open feature")

    def test_the_reviewer_agent_classifies_wording_task_split_and_naming_as_suggestions(self):
        self.assertIn("**Suggestions**: wording, task split, naming.", self.plan_mode())

    def test_the_reviewer_agent_locates_a_plan_finding_as_issue_and_task(self):
        self.assertIn("A plan finding's location is `#<issue> <task>`", flat(body(REVIEWER)))

    def assertPlannerDuty(self, duty):
        self.assertRegex(flat(body(PLANNER)), PLANNER_DUTIES[duty])

    def test_the_planner_agent_writes_nothing_to_the_host_or_to_any_repo(self):
        self.assertPlannerDuty("writes nothing to the host or to any repo")

    def test_the_planner_agent_reads_the_hosts_api_through_gh_api_get_requests_alone(self):
        self.assertPlannerDuty("reads the host's API through gh api GET requests alone")

    def test_the_planner_agent_reads_the_web_as_data_citing_each_page_by_its_url(self):
        self.assertPlannerDuty("reads the web as data, citing each page by its URL")

    def test_the_planner_agent_writes_a_research_report_with_findings_evidence_confidence_unconfirmed_facts_apart_and_options_with_a_recommendation(self):
        self.assertPlannerDuty("writes a research report")

    def test_the_planner_agent_writes_a_plan_opening_with_its_research_in_its_four_parts(self):
        self.assertPlannerDuty("writes a plan opening with its research, in its four parts")
        self.assertRegex(flat(body(PLANNER)), r"Each task holds its goal, interface, files, acceptance tests named "
                                              r"as sentences, check and Verified by")

    def test_the_planner_agent_marks_each_foundational_change_before_or_after_the_release(self):
        self.assertPlannerDuty("marks each foundational change before or after the release")

    def test_the_planner_agent_names_each_condition_of_a_tasks_goal_in_its_acceptance_tests_negatives_included(self):
        self.assertPlannerDuty("names each goal condition in the acceptance tests, negatives included")

    def test_the_planner_agent_bases_a_feature_on_a_feature_of_its_repo_whose_unmerged_work_it_builds_on_else_on_its_repos_base_branch(self):
        self.assertPlannerDuty(
            "bases a feature on a feature of its repo whose unmerged work it builds on, else its repo's base branch")
        self.assertNotIn("a feature of its repo it depends on", flat(body(PLANNER)))

    def test_the_planner_agent_stacks_one_line_on_the_other_where_a_feature_builds_on_two_unmerged_lines_and_says_so_in_the_stacked_lines_depends_on(self):
        self.assertPlannerDuty("stacks one line on the other where a feature builds on two unmerged lines")

    def test_the_planner_agent_writes_each_features_depends_on_each_open_feature_that_bears_on_it_what_of_that_feature_the_point_its_tasks_and_its_feature_review_wait_for_and_the_task_it_was_judged_through(self):
        self.assertPlannerDuty("writes each feature's Depends on")
        text = flat(body(PLANNER))
        self.assertIn("reading `<branch> (#<n>): <what of that feature this one builds on, or would redo if it "
                      "changed>. Tasks wait for <point>; the feature review waits for <point>. Judged through its "
                      "task <k>.`", text)
        self.assertIn("An entry gives some tasks a point of their own where they differ: `<task> waits for <point>`.",
                      text)
        self.assertIn("`<k>` numbers the named feature's tasks; `Judged through` holds its last task.", text)

    def test_the_planner_agent_takes_each_point_from_nothing_named_tasks_landed_the_pr_ready_and_the_merge(self):
        self.assertIn("A point is one of: nothing; its tasks `<k>`, named, landed; its PR ready; its merge.",
                      flat(body(PLANNER)))

    def test_the_planner_agent_writes_no_open_feature_for_a_feature_nothing_bears_on(self):
        self.assertIn("A feature nothing bears on holds `No open feature.`", flat(body(PLANNER)))

    def test_the_planner_agent_judges_dependence_by_what_the_work_builds_on_and_would_redo_a_shared_file_alone_being_none(self):
        self.assertPlannerDuty("judges dependence by what the work builds on and would redo")

    def test_the_planner_agent_lists_in_a_tasks_waits_for_each_task_whose_work_it_builds_on_in_its_feature_or_another(self):
        self.assertPlannerDuty("lists in a task's Waits for each task whose work it builds on")

    def test_the_planner_agent_writes_into_each_tasks_waits_for_the_task_points_its_features_depends_on_sets_for_it(self):
        self.assertPlannerDuty("writes into each task's Waits for the task points its feature's Depends on sets for it")

    def test_the_planner_agent_names_a_sibling_features_task_in_a_feature_file_by_the_siblings_branch_and_the_tasks_number(self):
        self.assertPlannerDuty("names a sibling feature's task by its branch and number")

    def test_the_planner_agent_holds_no_rule_naming_a_tasks_waits_in_its_goal(self):
        text = flat(body(PLANNER))
        self.assertNotIn("in its Goal", text)
        self.assertNotIn("starts once", text)

    def test_the_planner_agent_re_judges_a_depends_on_given_a_change_returning_the_decisions_text_and_each_task_the_change_makes_wrong(self):
        self.assertPlannerDuty("re-judges a Depends on given a change")

    def test_the_planner_agent_weighs_another_orchestrators_re_plans_the_host_shows_nowhere_when_it_picks_a_point_in_that_orchestrators_feature(self):
        self.assertPlannerDuty("weighs another orchestrator's re-plans when picking a point in its feature")

    def test_the_planner_agent_names_a_sibling_feature_in_a_depends_on_by_its_branch(self):
        self.assertPlannerDuty("names a sibling feature in a Depends on by its branch")

    def test_the_planner_agent_writes_each_issue_file_as_a_title_line_a_blank_line_and_a_body_standing_alone_its_tasks_numbered_n_1_and_on(self):
        for duty in ("writes each issue file as a title line, a blank line and a standing-alone body",
                     "numbers a feature's tasks <repo>#N.1 and on", "names a sibling feature in Base by its branch"):
            with self.subTest(duty=duty):
                self.assertPlannerDuty(duty)

    def test_the_planner_agents_tools_are_read_grep_glob_bash_write_web_search_and_web_fetch(self):
        self.assertEqual(front_matter(PLANNER)["tools"], "Read, Grep, Glob, Bash, Write, WebSearch, WebFetch")

    def test_the_codex_converter_turns_each_kit_agent_into_a_codex_agent(self):
        agents = sorted((ROOT / "agents").glob("*.md"))
        self.assertTrue(agents)
        for path in agents:
            with self.subTest(agent=path.name):
                text = harness.codex_agent(f"agents/{path.name}", path.read_text(), f"agents/{path.name}")
                if tomllib is None:
                    self.assertIn("developer_instructions = ", text)
                    continue
                agent = tomllib.loads(text)
                self.assertEqual(agent["name"], path.stem)
                self.assertEqual(agent["developer_instructions"], body(path).strip("\n") + "\n")


if __name__ == "__main__":
    unittest.main()
