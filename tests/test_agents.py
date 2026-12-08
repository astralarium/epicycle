"""The implementer and reviewer agents against their roles, the deliver skill's briefs and the
conventions block."""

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

SPEC = "spec sections and acceptance entries, if `AGENTS.md` names them"
BRIEF_CONTENTS = {
    "Implementer": ("Task number and goal", "the branch and its worktree",
                    "the trailer, for an epic task", "files in scope",
                    "acceptance tests", "check", "binding decisions", SPEC, "for fixes, the findings by ID"),
    "Reviewer": ("Goal", "the branch and its worktree", "acceptance tests", "binding decisions",
                 SPEC + ", with where their references were at `<review-base>`", "commit range", "round"),
}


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


def section(text, heading):
    """The text from the heading to the next heading of its level or higher."""
    level = heading.split(" ")[0]
    start = text.index(heading + "\n")
    rest = text[start + len(heading) + 1:]
    ends = [m.start() for m in re.finditer(r"(?m)^#{1,%d} " % len(level), rest)]
    return rest[:ends[0]] if ends else rest


def briefs():
    """The deliver skill's Briefs table, as {brief: contents}."""
    rows = {}
    for line in section(DELIVER.read_text(encoding="utf-8"), "## Briefs").splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) == 2 and cells[0] in BRIEF_CONTENTS:
            rows[cells[0]] = cells[1]
    return rows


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

    def test_the_implementer_agent_commits_on_the_task_branch_and_leaves_the_landing_to_the_orchestrator(self):
        text = flat(body(IMPLEMENTER))
        self.assertRegex(text, IMPLEMENTER_DUTIES["commits checked steps on the task branch with the trailer, by path"])
        self.assertRegex(text, IMPLEMENTER_DUTIES["leaves the landing to the orchestrator"])
        self.assertNotRegex(text, r"\b[Mm]erge\b")

    def test_the_reviewer_agent_reads_the_current_feature_issue_through_epc_issue_view(self):
        self.assertRegex(flat(body(REVIEWER)), REVIEWER_DUTIES["reads the current feature issue through epc issue view"])

    def test_the_reviewer_agent_runs_nothing_of_a_fork_pr(self):
        self.assertRegex(flat(body(REVIEWER)), REVIEWER_DUTIES["runs nothing of a fork PR"])

    def test_the_skills_briefs_carry_the_task_alone_no_duty_an_agent_file_states(self):
        rows = briefs()
        self.assertEqual(sorted(rows), sorted(BRIEF_CONTENTS))
        duties = list(IMPLEMENTER_DUTIES.values()) + list(REVIEWER_DUTIES.values())
        for brief, contents in rows.items():
            with self.subTest(brief=brief):
                self.assertEqual(contents.split("; "), list(BRIEF_CONTENTS[brief]))
                for pattern in duties:
                    self.assertNotRegex(contents, pattern)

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
