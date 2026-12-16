"""The kit's model sizes: its skills, agents, blocks and docs name sizes, never a model."""

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MODEL = re.compile(r"\b(opus|sonnet|haiku|fable|gemini|llama|mistral|codestral|deepseek|qwen)\b"
                   r"|\b(claude|gpt|o[134]|codex)-[\w.]", re.IGNORECASE)
OLD_WORDS = re.compile(r"\b(worker|senior|blocking|advisory|declined|upheld|overruled)\b|`the user's`", re.IGNORECASE)
FRONT_MATTER = re.compile(r"\A---\n(.*?)\n---\n", re.DOTALL)
DELIVER = ROOT / "skills" / "deliver" / "SKILL.md"
ROLES = ("Look up, keep the books, edit mechanically", "Plan an epic",
         "Plan a feature or a change, re-judge a `Depends on`", "Review a new epic's plan",
         "Review a new feature's plan", "Review a plan's edits: its rest re-planned, a changed Decision",
         "Implement a task", "Review a task, a feature-review fix task's included", "Feature review",
         "Epic review, before a release", "Fix review", "Resolution review", "Rule a dispute")
EFFORTS = ("low", "medium", "high")
SIZE = re.compile(r"\b(sm|md|lg|xl)\b")


def kit_texts():
    """Each kit skill, agent, block and doc file."""
    files = [ROOT / "README.md", ROOT / "DEVELOPMENT.md", ROOT / "AGENTS.md"]
    for folder in ("skills", "agents", "blocks", "docs"):
        files += sorted(p for p in (ROOT / folder).rglob("*") if p.is_file())
    return files


def role_table(text):
    """The rows of the table whose header is Role | Agent | Size | Effort, as lists of cells."""
    lines = text.splitlines()
    for i, line in enumerate(lines):
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if cells == ["Role", "Agent", "Size", "Effort"]:
            rows = []
            for row in lines[i + 2:]:
                if not row.startswith("|"):
                    break
                rows.append([c.strip() for c in row.strip().strip("|").split("|")])
            return rows
    return []


class ModelSizesTest(unittest.TestCase):
    def test_no_kit_skill_agent_block_or_doc_names_a_model(self):
        files = kit_texts()
        self.assertIn(ROOT / "agents" / "implementer.md", files)
        self.assertIn(ROOT / "skills" / "plan" / "SKILL.md", files)
        for path in files:
            with self.subTest(path=str(path.relative_to(ROOT))):
                self.assertIsNone(MODEL.search(path.read_text(encoding="utf-8")))

    def test_no_kit_block_agent_doc_or_skill_besides_deliver_names_a_worker_or_senior_model_a_blocking_or_advisory_finding_or_the_rulings_declined_upheld_overruled_or_the_users(self):
        files = [path for path in kit_texts() if path != DELIVER]
        self.assertIn(ROOT / "blocks" / "conventions.md", files)
        self.assertIn(ROOT / "agents" / "reviewer.md", files)
        for path in files:
            with self.subTest(path=str(path.relative_to(ROOT))):
                self.assertIsNone(OLD_WORDS.search(path.read_text(encoding="utf-8")))

    def test_no_kit_agent_names_a_model(self):
        agents = sorted((ROOT / "agents").glob("*.md"))
        self.assertIn(ROOT / "agents" / "planner.md", agents)
        for path in agents:
            text = path.read_text(encoding="utf-8")
            with self.subTest(agent=path.name):
                front = FRONT_MATTER.match(text)
                self.assertIsNotNone(front)
                self.assertNotRegex(front.group(1), r"(?m)^model\s*:")

    def deliver(self):
        return DELIVER.read_text(encoding="utf-8")

    def row(self, role):
        return {r[0]: r[1:] for r in role_table(self.deliver())}[role]

    def test_the_deliver_skill_names_no_worker_or_senior_model_no_model_tier_no_blocking_or_advisory_finding_and_none_of_the_rulings_declined_upheld_overruled_or_the_users(self):
        text = self.deliver()
        self.assertIsNone(OLD_WORDS.search(text))
        self.assertIsNone(re.search(r"(?i)\btiers?\b", text))

    def test_the_deliver_skills_role_table_gives_each_role_a_size_among_sm_md_lg_and_xl_and_an_effort(self):
        rows = role_table(self.deliver())
        self.assertEqual([r[0] for r in rows], list(ROLES))
        for role, _agent, size, effort in rows:
            with self.subTest(role=role):
                if role == "Fix review":
                    self.assertEqual(size, "its review's strongest size alone")
                else:
                    self.assertTrue(SIZE.search(size))
                self.assertIn(effort, EFFORTS)

    def test_no_kit_file_in_bin_lib_blocks_skills_agents_or_docs_nor_agents_readme_or_development_names_a_tier_beside_the_tier_key_review_reads_in_a_record_written_earlier(self):
        files = [ROOT / "AGENTS.md", ROOT / "README.md", ROOT / "DEVELOPMENT.md"]
        for folder in ("bin", "lib", "blocks", "skills", "agents", "docs"):
            files += sorted(p for p in (ROOT / folder).rglob("*") if p.is_file() and "__pycache__" not in p.parts)
        for path in files:
            try:
                text = path.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                continue
            if path == ROOT / "lib" / "epicycle" / "review.py":
                text = text.replace("its tiers as sizes", "").replace('"tier"', "")
            with self.subTest(file=str(path.relative_to(ROOT))):
                self.assertIsNone(re.search(r"(?i)\btiers?\b", text))

    def test_no_test_name_in_tests_says_tier_beside_the_modules_checking_for_the_word(self):
        for path in sorted((ROOT / "tests").glob("test_*.py")):
            if path.name in ("test_model_sizes.py", "test_conventions.py"):
                continue
            names = re.findall(r"def (test\w*)", path.read_text(encoding="utf-8"))
            with self.subTest(module=path.name):
                self.assertEqual([n for n in names if re.search(r"tier", n)], [])

    def test_no_test_module_is_named_test_model_tiers(self):
        self.assertFalse((ROOT / "tests" / "test_model_tiers.py").exists())

    def test_the_role_table_gives_lookups_bookkeeping_and_mechanical_edits_to_sm_at_low_effort_or_inline(self):
        self.assertEqual(self.row(ROLES[0]), ["any, or inline", "sm", "low"])

    def test_the_role_table_gives_an_epics_research_and_planning_to_an_xl_size_planner_at_high_effort(self):
        self.assertEqual(self.row("Plan an epic"), ["`planner`", "xl", "high"])

    def test_the_role_table_gives_planning_a_feature_or_a_change_and_re_judgement_to_an_lg_size_planner_at_high_effort(self):
        self.assertEqual(self.row(ROLES[2]), ["`planner`", "lg", "high"])

    def test_the_role_table_gives_a_new_epics_plan_review_one_xl_size_and_one_lg_size_reviewer_a_new_features_one_lg_size_and_one_md_size_reviewer_both_at_high_effort_and_a_plans_edits_one_lg_size_reviewer_at_medium_effort(self):
        agent, size, effort = self.row("Review a new epic's plan")
        self.assertEqual((agent, effort), ("two `reviewer`s", "high"))
        self.assertTrue(size.startswith("xl and lg"))
        agent, size, effort = self.row("Review a new feature's plan")
        self.assertEqual((agent, effort), ("two `reviewer`s", "high"))
        self.assertTrue(size.startswith("lg and md"))
        self.assertEqual(self.row(ROLES[5]), ["`reviewer`", "lg", "medium"])

    def test_the_role_table_gives_implementation_to_md_at_medium_effort_and_to_lg_after_two_failed_attempts(self):
        self.assertEqual(self.row("Implement a task"), ["`implementer`", "md; lg after two failed attempts", "medium"])

    def test_the_role_table_gives_a_task_review_to_md_at_medium_effort(self):
        self.assertEqual(self.row(ROLES[7]), ["`reviewer`", "md", "medium"])

    def test_the_role_table_gives_the_feature_review_one_lg_size_and_one_md_size_reviewer_at_high_effort_and_one_xl_size_and_one_lg_size_reviewer_for_a_feature_whose_plan_marks_a_bang_change_or_that_touches_the_guard_the_hooks_tokens_or_keys(self):
        self.assertEqual(self.row("Feature review"), [
            "two `reviewer`s",
            "lg and md; xl and lg for a feature whose plan marks a `!` change or that touches the guard, the "
            "hooks, tokens or keys", "high"])

    def test_the_role_table_gives_the_epic_review_before_a_release_one_xl_size_and_one_lg_size_reviewer_at_high_effort(self):
        self.assertEqual(self.row(ROLES[9]), ["two `reviewer`s", "xl and lg", "high"])

    def test_the_role_table_gives_a_fix_review_its_reviews_strongest_size_alone_at_medium_effort(self):
        self.assertEqual(self.row("Fix review"), ["`reviewer`", "its review's strongest size alone", "medium"])

    def test_the_role_table_gives_the_resolution_review_lg_at_medium_effort_and_a_dispute_ruling_xl_at_high_effort(self):
        self.assertEqual(self.row("Resolution review"), ["`reviewer`", "lg", "medium"])
        self.assertEqual(self.row("Rule a dispute"), ["`reviewer`", "xl", "high"])

    def test_the_role_table_names_the_sizes_sm_md_lg_and_xl_alone(self):
        for role, _agent, size, _effort in role_table(self.deliver()):
            with self.subTest(role=role):
                head = re.split(r"[;,]|\bfor a\b", size)[0]
                for word in re.findall(r"\b[a-z]{2}\b", head):
                    self.assertIn(word, ("sm", "md", "lg", "xl", "or", "an"))


if __name__ == "__main__":
    unittest.main()
