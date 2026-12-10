"""The implementer and reviewer agents against their roles, the deliver skill's briefs, the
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
DELIVER = ROOT / "skills" / "deliver" / "SKILL.md"
CONVENTIONS = ROOT / "blocks" / "conventions.md"
VERIFY = ROOT / "blocks" / "verify.md"
SHARED_RUN = 5

IMPLEMENTER_DUTIES = {
    "reads the verify skill, else check.commit":
        r"verify skill, `\.claude/skills/verify/SKILL\.md`, if it holds one; without one, the check is `check\.commit`",
    "works in the brief's worktree on its branch": r"Work in the brief's worktree, on its branch",
    "stays inside the task's files": r"Stay inside the task's files",
    "reports a change elsewhere": r"change elsewhere: stop and report it",
    "follows binding decisions, the architecture doc and accepted designs":
        r"Follow the binding decisions, the architecture doc, if `AGENTS\.md` names one, and the "
        r"accepted designs, if it names them",
    "uses the UI workflow skill, if any": r"UI work uses the project's UI workflow skill .*, if it holds one",
    "writes acceptance tests named by their sentences":
        r"Write the acceptance tests with the code, each named by its sentence",
    "commits checked steps on the task branch with the trailer, by path":
        r"Commit each checked step on the task branch with the brief's trailer, if it gives one, staging the "
        r"task's files by path",
    "leaves the landing to the orchestrator": r"Leave the landing to the orchestrator",
    "runs the check before returning": r"Run the check before returning",
    "reports a deciding spec gap": r"spec gap or contradiction that decides an acceptance test: stop and report it",
    "answers blocking findings":
        r"blocking one \*fixed\* .* or \*disputed\* with spec text, a test or a measurement",
    "answers advisory findings": r"advisory one \*fixed\* or \*declined\* with a reason",
    "returns its report": r"Summary: .* Commits: .* Check: .* Findings: .* Open: ",
}

REVIEWER_DUTIES = {
    "reads the verify skill, else check.commit":
        r"verify skill, `\.claude/skills/verify/SKILL\.md`, if it holds one; without one, the check is `check\.commit`",
    "reviews the range against its goal": r"Review the commit range your brief gives .* against its goal, .*\(never the implementer's summary\)",
    "reviews in the brief's worktree": r"Review in the brief's worktree",
    "reads the current feature issue through epc issue view":
        r"Read the feature issue your brief names through `epc issue view`: its current text is the plan",
    "runs nothing of a fork PR":
        r"For a fork PR, read only and run nothing: a fork PR's code runs only in CI",
    "explores alone": r"Explore the code alone; trust only what you verify",
    "never edits or commits": r"Never edit tracked files or commit",
    "classifies findings with evidence": r"\*\*Blocking\*\*.*\*\*Advisory\*\*.*Each finding carries evidence",
    "later rounds": r"In later rounds, raise only unresolved blocking findings and regressions from the fixes",
    "confirms a fix range once": r"Confirm a fix range once",
}

REVIEWS_LINES = ("Group findings by root cause.",
                 "One structural fix that deletes the mechanism beats per-finding patches,",
                 "but consider if simpler fixes are better.")

def flat(text):
    """The text with each whitespace run as one space."""
    return " ".join(text.split())


def body(path):
    """The file's text after its front matter."""
    return re.sub(r"\A---\n.*?\n---\n", "", path.read_text(encoding="utf-8"), flags=re.DOTALL)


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

    def test_the_implementer_agent_commits_on_the_task_branch_and_leaves_the_landing_to_the_orchestrator(self):
        text = flat(body(IMPLEMENTER))
        self.assertRegex(text, IMPLEMENTER_DUTIES["commits checked steps on the task branch with the trailer, by path"])
        self.assertRegex(text, IMPLEMENTER_DUTIES["leaves the landing to the orchestrator"])
        self.assertNotRegex(text, r"\b[Mm]erge\b")

    def test_the_reviewer_agent_reads_the_current_feature_issue_through_epc_issue_view(self):
        self.assertRegex(flat(body(REVIEWER)), REVIEWER_DUTIES["reads the current feature issue through epc issue view"])

    def test_the_reviewer_agent_runs_nothing_of_a_fork_pr(self):
        self.assertRegex(flat(body(REVIEWER)), REVIEWER_DUTIES["runs nothing of a fork PR"])

    def test_the_skills_briefs_name_the_task_and_its_repos_issue_and_state_no_duty_an_agent_file_states(self):
        text = flat(body(DELIVER))
        self.assertIn("Briefs name the task, `<repo>#<n>.<k>`, and its repo's issue, and point at files; a fix brief "
                      "adds the findings by ID.", text)
        for pattern in list(IMPLEMENTER_DUTIES.values()) + list(REVIEWER_DUTIES.values()):
            with self.subTest(duty=pattern):
                self.assertNotRegex(text, pattern)

    def test_neither_agent_restates_a_rule_of_the_conventions_block(self):
        rules = runs(CONVENTIONS.read_text(encoding="utf-8"))
        self.assertTrue(rules)
        for path in (IMPLEMENTER, REVIEWER):
            with self.subTest(path=path.name):
                self.assertEqual(runs(body(path)) & rules, set())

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
