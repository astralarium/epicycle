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
from test_model_tiers import MODEL  # noqa: E402

SECTIONS = ["Sizing", "Plan", "Stacking", "Task loop", "Stop rules", "Final review", "The user's items", "The host",
            "Close", "Resuming", "Notes"]
TEMPLATE_SECTIONS = {
    "epic.md": ["Features", "Open items", "Aim", "Delivers", "Leaves out", "Releases", "Decisions"],
    "feature.md": ["Needs attention", "Tasks", "Decisions", "<repo>#N.1 <title>"],
    "question.md": ["Options", "Decides"],
    "pr.md": ["Needs attention", "Delivers", "Verification", "Review"],
}
# The skill's length as it stands; a change that grows the skill fails here.
LENGTH = 148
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
                      "(`epc worktree add <branch> --base <parent>`).", section(self.raw, "Stacking"))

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
        self.assertIsNone(re.search(r"#[0-9]", self.raw))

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
                for option in (w for w in words if w.startswith("-")):
                    self.assertRegex(usage, r"(?<![\w-])%s(?![\w-])" % re.escape(option))

    def test_the_skill_gives_every_feature_an_issue_titled_for_its_branch_before_work_starts(self):
        self.assertIn("Every feature's issue, titled \"`<branch>`: summary\", is its plan, written before work "
                      "starts.", section(self.raw, "Sizing"))
        self.assertIn("A change is a feature of one task.", section(self.raw, "Sizing"))

    def test_the_skills_tasks_carry_their_spec_sections_and_acceptance_entries(self):
        self.assertIn("and the spec sections and acceptance entries, where `AGENTS.md` names them.",
                      section(self.raw, "Plan"))
        self.assertIn("- **Spec**: <spec sections and acceptance entries>",
                      (TEMPLATES / "feature.md").read_text(encoding="utf-8"))

    def test_the_skill_runs_the_base_check_the_epic_preconditions_and_the_design_gate_before_a_features_first_task(self):
        self.assertIn("Before a feature's first task, the base check passes in its worktree and the epic preconditions "
                      "`AGENTS.md` names hold. Each screen the feature needs is accepted, where `AGENTS.md` names "
                      "accepted designs; else the design skill proposes it and its acceptance goes to the user as an "
                      "item.", section(self.raw, "Task loop"))

    def test_the_deliver_skill_holds_no_adoption_flow_and_keeps_its_no_check_item_within_its_line_limit(self):
        self.assertNotIn("adopt", self.raw.lower())
        self.assertIn("- A change is a feature of one task. - Every feature's issue", section(self.raw, "Sizing"))
        self.assertIn("`epc` warns at each checkout it adds where a repo holds no `check.commit`; on it, raise one "
                      "`epc pr needs` item per repo once the first squash opens the draft PR, proposing a "
                      "`check.commit`: the verify skill's check, where it gives one. Where neither gives a check, "
                      "skip the base check; each task's check and `check.merge` are the tasks' tests.",
                      section(self.raw, "Task loop"))
        self.assertLessEqual(len(self.raw.splitlines()), LENGTH)

    def test_the_skill_adds_a_task_worktree_by_its_id_and_briefs_name_the_task_and_its_repos_issue(self):
        loop = section(self.raw, "Task loop")
        self.assertIn("`epc worktree add --task <repo>#<n>.<k> <branch> [--title <title>]`", loop)
        self.assertIn("Briefs name the task, `<repo>#<n>.<k>`, and its repo's issue", loop)

    def test_the_feature_template_names_each_task_by_its_repo_and_holds_no_repo_field(self):
        template = (TEMPLATES / "feature.md").read_text(encoding="utf-8")
        self.assertIn("- [ ] <repo>#N.1 <title>: Planned", template)
        self.assertNotIn("**Repo**", template)

    def test_the_skill_lands_a_task_with_epc_worktree_squash(self):
        loop = section(self.raw, "Task loop")
        self.assertIn("**Land.** `epc worktree squash <task> <branch> -m <message>`. A failed squash leaves the "
                      "feature branch unchanged", loop)
        self.assertIn("the reviewer confirms once, and the squash reruns.", loop)

    def test_the_skill_states_the_final_review_a_senior_and_a_worker_reviewer_each_iteration_and_the_fix_range_after_the_first(self):
        review = section(self.raw, "Final review")
        for rule in ("At each feature's end, after `check.merge`, before the PR is marked ready.",
                     "Each iteration runs a senior-tier and a worker-tier `reviewer` in parallel at high effort.",
                     "Merge their blocking findings by root cause into fix tasks",
                     "The first iteration reviews `<base>..<branch>`; each later one the previous iteration's fix "
                     "range and what it touches.",
                     "The review ends at an iteration with no blocking findings."):
            with self.subTest(rule=rule):
                self.assertIn(rule, review)

    def test_the_deliver_skill_arms_the_watch_on_ask_escalates_a_final_review_on_convergence_with_a_fifth_iteration_cap_and_reviews_final_review_fixes_at_the_senior_tier_within_its_line_limit(self):
        items = section(self.raw, "The user's items")
        self.assertIn("While a PR or issue is the user's, `epc watch` runs in the background, whatever else runs: "
                      "armed right after `epc pr needs`, `epc issue needs` or `epc pr ready` with the command each "
                      "prints last.", items)
        self.assertIn("re-arm from the watch's last line, `since <time>`, until the item is done.", items)
        review = section(self.raw, "Final review")
        self.assertIn("The review ends at an iteration with no blocking findings. Once their count stops falling, a "
                      "finding reopens, a fix undoes an earlier one, or a fifth iteration ends with one, those left go "
                      "to the user as an item in the PR.", review)
        self.assertIn("Each fix task, the advisory pass's included, runs the task loop with a senior-tier `reviewer` "
                      "given the finding and the feature's Decisions.", review)
        self.assertIn("| Review a final-review fix | `reviewer` | senior |", self.text)
        self.assertLessEqual(len(self.raw.splitlines()), LENGTH)

    def test_the_skill_runs_epc_pr_ready_after_check_merge_and_the_final_review_watches_a_pending_check_and_arms_the_watch_it_prints_once_it_marks_the_pr_ready(self):
        close = section(self.raw, "Close")
        steps = ("1. `check.merge`, then the final review; after its last fix task, `check.merge` on the head.", "3. `epc pr ready <n>`; where it refuses on a pending check, `epc watch --pr <n>`, then "
                 "`epc pr ready <n>` again. Once it marks the PR ready, arm the command it prints last.")
        self.assertLess(close.index(steps[0]), close.index(steps[1]))
        self.assertEqual(self.text.count("--pr"), 1)

    def test_the_skill_writes_the_final_pr_body_from_a_fresh_read_keeping_the_feature_line_and_the_checked_boxes(self):
        self.assertIn("read it (`epc pr view <n>`) right before the write (`gh pr edit <n> --body-file -`), keeping "
                      "its Feature line and its checked boxes.", section(self.raw, "Close"))

    def test_the_skill_keeps_the_reads_of_resuming_for_a_harness_without_background_commands(self):
        self.assertIn("A harness without background commands, or a watch exiting 1, keeps the reads of Resuming.",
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
        self.assertIn("`epc pr needs <n> <item>` puts an item due before the merge to the user; `epc issue needs` one "
                      "due after it", items)
        self.assertIn("`epc pr needs <n> --done` and `epc issue needs <n> --done` check an item once answered.", items)
        self.assertIn("`epc issue needs` on the feature issue puts the open finding to the user.",
                      section(self.raw, "Stop rules"))

    def test_the_skill_notes_the_time_before_resumings_reads_and_then_arms_epc_watch_since_it(self):
        resuming = section(self.raw, "Resuming")
        note = resuming.index("note the time (`date -u +%Y-%m-%dT%H:%M:%SZ`)")
        self.assertLess(note, resuming.index("then read the PRs and issues assigned to the user"))
        self.assertLess(resuming.index("the standing note"),
                        resuming.index("while an item is the user's, arm `epc watch --since <time>`."))

    def test_the_pr_template_writes_the_feature_line_epc_writes_naming_the_repos_own_issue(self):
        first = (TEMPLATES / "pr.md").read_text().splitlines()[0]
        self.assertEqual("- Feature: <epc's line: #<n>>", first)

    def test_the_skill_makes_a_feature_one_repo_and_work_across_repos_an_epic_of_single_repo_features(self):
        plan = section(self.raw, "Plan")
        self.assertIn("A feature gives its branch and base; each task its goal, interface, files,", plan)
        self.assertIn("A feature is one repo: one branch, one issue, one PR. Work across repos is an epic of "
                      "single-repo features; a branch name may serve in several repos, each its own feature.", plan)
        self.assertNotRegex(plan, r"merge order|feature across repos")

    def test_the_feature_template_holds_no_repos_line(self):
        self.assertNotRegex((TEMPLATES / "feature.md").read_text(encoding="utf-8"), r"(?m)^- Repos:")

    def test_the_feature_and_pr_templates_needs_attention_reads_nothing_agents_are_working(self):
        for name in ("feature.md", "pr.md"):
            with self.subTest(template=name):
                self.assertIn("\n## Needs attention\n\nNothing: agents are working.\n\n",
                              (TEMPLATES / name).read_text(encoding="utf-8"))

    def test_the_feature_and_pr_templates_other_sections_show_their_format(self):
        feature = (TEMPLATES / "feature.md").read_text(encoding="utf-8")
        self.assertIn("\n## Tasks\n\n- [ ] <repo>#N.1 <title>: Planned\n", feature)
        self.assertIn("\n## Decisions\n\n- **<decision>.** <outcome>\n", feature)
        pr = (TEMPLATES / "pr.md").read_text(encoding="utf-8")
        self.assertIn("\n## Delivers\n\n- <what the feature delivers>\n", pr)
        self.assertIn("\n## Verification\n\n- `<command>`: <result>\n", pr)
        self.assertIn("\n## Review\n\n- <the final review's", pr)
        self.assertNotIn("Nothing yet.", feature + pr)

    def test_the_epic_templates_features_read_nothing_yet_and_its_open_items_nothing_open(self):
        self.assertIn("## Features\n\nNothing yet.\n\n## Open items\n\nNothing open.\n",
                      (TEMPLATES / "epic.md").read_text(encoding="utf-8"))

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
        self.assertIn("The epic's close checks its standing note is empty, then deletes it.", section(self.raw, "Close"))

    def test_the_skill_names_issue_types_with_a_title_convention_where_the_host_has_none(self):
        self.assertIn("Issue types Epic and Feature where the host offers them; else the epic's title opens with "
                      "`Epic <nn>:`.", section(self.raw, "Plan"))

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

    def test_the_skills_length_stays_at_or_below_the_length_the_test_records(self):
        self.assertLessEqual(len(self.raw.splitlines()), LENGTH)


if __name__ == "__main__":
    unittest.main()
