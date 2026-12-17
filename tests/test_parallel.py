"""Parallel work as the deliver skill follows it, and the kit's checks run through `epc check`."""

import re
import unittest
from pathlib import Path

from test_deliver import DELIVER
from test_deliver import ROOT
from test_deliver import flat
from test_deliver import section

VERIFY = ROOT / "docs" / "skills" / "verify" / "SKILL.md"
AGENTS = ROOT / "AGENTS.md"


class DeliverParallelTest(unittest.TestCase):
    def setUp(self):
        self.raw = DELIVER.read_text(encoding="utf-8")
        self.stacking = section(self.raw, "Stacking")

    def test_the_deliver_skills_stacking_holds_no_sentence_letting_a_feature_waiting_on_review_or_merge_block_nothing(self):
        self.assertNotIn("blocks nothing", self.stacking)
        self.assertNotIn("waiting on review or merge", self.stacking)

    def test_the_deliver_skills_stacking_holds_no_rule_running_features_at_once_as_far_as_their_records_allow(self):
        self.assertNotIn("Features run at once", self.stacking)
        self.assertNotIn("as far as their records allow", self.stacking)

    def test_the_deliver_skill_starts_a_feature_review_once_the_points_its_features_depends_on_sets_are_met_read_from_the_host(self):
        self.assertIn("A feature issue's Decision `Depends on` holds the planner's judgement: each open feature that "
                      "bears on it, what in that feature, and the point its tasks and its feature review wait for "
                      "there: nothing, named tasks landed, the PR ready or the merge.", self.stacking)
        self.assertIn("Start a feature review once its points are met, read from the host: a task line checked, a PR "
                      "ready, a PR merged;", self.stacking)

    def test_the_deliver_skill_has_epc_task_start_hold_each_task_to_its_waits_for_and_its_blocked_by(self):
        self.assertIn("`epc task start` holds each task to its Waits for and its `Blocked by`,", self.stacking)

    def test_the_deliver_skill_unblocks_a_task_through_epc_task_unblock_once_the_pr_it_is_blocked_by_meets_its_point(self):
        self.assertIn("a task's PR point: once that PR meets the point, `epc task unblock <task>`.", self.stacking)

    def test_the_deliver_skill_has_file_lists_and_review_stages_decide_nothing(self):
        self.assertIn("File lists and review stages decide nothing about what bears on what.", self.stacking)

    def test_the_deliver_skill_has_an_lg_size_planner_at_high_effort_re_judge_a_features_depends_on_before_its_next_task_or_feature_review_in_four_cases(self):
        self.assertIn("Before a feature's next task or its feature review starts, an lg-size `planner` at high effort re-judges "
                      "its `Depends on` (the plan skill's Open features) where its issue holds none, where a feature "
                      "it names holds a task past the entry's `Judged through`, where a feature planned since bears "
                      "on it, or where you re-planned a task or changed a Decision of a feature it names.",
                      self.stacking)

    def test_the_deliver_skill_lets_tasks_in_flight_run_on_through_a_re_judgement(self):
        self.assertRegex(self.stacking, r"re-judges .*\. Tasks in flight run on\.")

    def test_the_deliver_skills_wait_sentence_holds_within_starting_work(self):
        starting = flat(self.stacking).split("**Starting work.**")[1].split("**Deferred checks.**")[0]
        self.assertIn("Wait only when the work the records leave is the user's.", starting)
        self.assertEqual(flat(self.stacking).count("Wait only when"), 1)

    def test_the_deliver_skills_stacking_holds_no_sentence_waiting_only_when_all_planned_work_is_the_users(self):
        self.assertNotIn("all planned work", flat(self.raw))

    def test_the_deliver_skill_holds_no_rule_staging_an_implementers_steps(self):
        self.assertEqual(re.findall(r"\bstag\w*", flat(self.raw).replace("review stages", ""), re.IGNORECASE), [])


class ChecksAloneTest(unittest.TestCase):
    def test_the_verify_skill_runs_the_kits_two_checks_alone_through_epc_check_and_epc_check_merge(self):
        checks = section(VERIFY.read_text(encoding="utf-8"), "Checks")
        self.assertIn("Run it alone through `epc check`;", checks)
        self.assertIn("run it alone through `PATH=\"<build venv>/bin:$PATH\" epc check --merge`", checks)

    def test_the_kits_verify_skill_names_one_or_two_test_modules_through_tests_run_tests_as_its_quick_runs(self):
        quick = section(VERIFY.read_text(encoding="utf-8"), "Quick runs")
        self.assertIn("One or two test modules through `tests/run-tests <module>`, at `KIT_TEST_JOBS=4`.", quick)

    def test_the_kits_agents_md_pre_authorizes_epc_check_and_epc_check_merge(self):
        text = flat(AGENTS.read_text(encoding="utf-8"))
        self.assertIn("Pre-authorized, no confirmation needed: running `./check`, `epc check`, `epc check --merge` "
                      "and `bin/epc doctor`;", text)


if __name__ == "__main__":
    unittest.main()
