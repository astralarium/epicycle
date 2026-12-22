"""epc review record and epc review view: a review's rounds in one marked comment on an item."""

from __future__ import annotations

import json
import re
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from test_tracking import ENV
from test_tracking import LIB
from test_tracking import REPO
from test_tracking import ROOT
from test_tracking import HostCase
from test_tracking import git

sys.path.insert(0, str(ROOT / "lib"))
from epicycle import review  # noqa: E402

TASKS = "## Tasks\n\n- [ ] repo#12.2 Second: Planned"
FEATURE = f"{TASKS}\n\n## Decisions\n\n- **Feature rule.** The feature decides.\n"
EPIC = "## Aim\n\nAn aim.\n\n## Decisions\n\n- **Epic rule.** The epic decides.\n"
FINDINGS = (
    "A preamble.\n\nF1 defect  lib/x.py:3\nClaim: x breaks.\nEvidence: a test.\n\n"
    "F2 suggestion  lib/y.py:1\nClaim: a name.\nEvidence: the line.\n\nDefects: 1, suggestions: 1\n"
)
RECORD = re.compile(r"<!-- epc-review (\{.*\}) -->")
TWO = "## Tasks\n\n- [ ] repo#12.1 First: Planned\n- [ ] repo#12.2 Second: Planned\n"


class ReviewCase(HostCase):
    repos = ("repo",)

    def setUp(self) -> None:
        super().setUp()
        self.workspace(*self.repos)
        self.primary = self.ws / "main" / "repo"

    def file(self, name: str, text: str) -> str:
        path = self.ws / name
        path.write_text(text)
        return str(path)

    def comments(self, number: int) -> list[dict[str, Any]]:
        return self.host.answers[f"/repos/{REPO}/issues/{number}/comments"]

    def record(self, number: int, key: str) -> tuple[dict[str, Any], dict[str, Any]]:
        """Returns (its comment, its data)."""
        found = [
            (comment, json.loads(match.group(1)))
            for comment in self.comments(number)
            if (match := RECORD.match(comment["body"]))
        ]
        found = [
            (comment, data["tasks"][key] if "tasks" in data else data)
            for comment, data in found
            if key in data.get("tasks", {}) or data.get("review") == key
        ]
        self.assertEqual(len(found), 1, self.comments(number))
        return found[0]

    def head(self, ref: str, primary: Path | None = None) -> str:
        return git("rev-parse", ref, cwd=primary or self.primary)

    def spans(self, data: dict[str, Any]) -> list[tuple[tuple[str, str], ...]]:
        return [
            tuple((span["from"], span["to"]) for span in held["ranges"]) for held in data["rounds"]
        ]

    def refused(self, *args: str, said: str) -> None:
        run = self.epc("review", *args, ok=False)
        self.assertEqual(
            (run.returncode, run.stderr), (1, f"epc review {args[0]}: {said}\n"), run.stdout
        )

    def task_review(self) -> Path:
        self.feature_issue(body=FEATURE, number=12)
        return self.task("2", number=12)

    def feature_pull(self, milestone: str | None = None) -> str:
        self.host.issue(
            REPO, 12, "alice", title="`feat/x`: a feature", body=FEATURE, milestone=milestone
        )
        self.host.pull(
            REPO, 13, "alice", head="feat/x", base="main", draft=True, body="- Closes #12"
        )
        start = self.head("main")
        self.epc("worktree", "add", "feat/x")
        self.commit(self.ws / "feat-x" / "repo", "feat: work", name="feature.txt")
        self.commit(self.primary, "chore: main moves", name="main.txt")
        return start

    def merged(
        self, repo: str, number: int, pull: int, branch: str, name: str = "repo"
    ) -> tuple[str, str]:
        """Returns (main's commit before the merge, the merge)."""
        primary = self.ws / "main" / name
        self.host.issue(
            repo,
            number,
            "alice",
            title=f"`{branch}`: a feature",
            body=FEATURE,
            state="closed",
            milestone="01 Kit",
        )
        git("checkout", "-q", "-b", branch, cwd=primary)
        sha = self.commit(primary, "feat: work", name="feature.txt")
        git("checkout", "-q", "main", cwd=primary)
        before = self.commit(primary, "chore: main moves", name="main.txt")
        git("merge", "-q", "--no-ff", "-m", f"Merge {branch}", branch, cwd=primary)
        git("push", "-q", "origin", "main", cwd=primary)
        self.host.pull(
            repo,
            pull,
            "alice",
            head=branch,
            base="main",
            merged=True,
            body=f"- Closes #{number}",
            sha=sha,
        )
        return before, self.head("main", primary)

    def epic(self, state: str = "open") -> tuple[str, str]:
        """Returns (main's commit before the merge, the merge)."""
        self.host.milestone(REPO, 1, "01 Kit", f"Epic: {REPO}#33")
        self.host.issue(REPO, 33, "alice", title="An epic", body=EPIC, state=state)
        self.host.sub_issues(REPO, 33, (REPO, 12))
        return self.merged(REPO, 12, 13, "feat/x")


class ReviewRecordTest(ReviewCase):
    def test_epc_review_record_repo_12_2_writes_round_1_in_one_marked_comment_on_the_feature_issue_and_sets_the_tasks_line_review_1(
        self,
    ) -> None:
        checkout = self.task_review()
        run = self.epc("review", "record", "repo#12.2", "--md", self.file("f", FINDINGS))
        start, head = self.head("feat/x"), self.head("task/feat/x/repo-12.2")
        self.assertEqual(
            run.stdout,
            "owner/repo#12 task repo#12.2: Review 1 (`task/feat/x/repo-12.2`)\n"
            f"owner/repo#12 task review of repo#12.2, round 1 ({start[:12]}..{head[:12]}): "
            "1 defect, 1 suggestion\n",
        )
        self.assertEqual(len(self.comments(12)), 1)
        comment, data = self.record(12, "repo#12.2")
        self.assertEqual(self.spans(data), [((start, head),)])
        self.assertEqual(
            data["rounds"][0]["findings"],
            [
                {"kind": "defect", "size": "md", "own": 1, "at": "lib/x.py:3"},
                {"kind": "suggestion", "size": "md", "own": 2, "at": "lib/y.py:1"},
            ],
        )
        self.assertIn("### Task review of repo#12.2", comment["body"])
        self.assertIn(
            "**F1 defect** lib/x.py:3 (md's F1)\n\n```\nClaim: x breaks.\nEvidence: a test.\n```",
            comment["body"],
        )
        self.assertIn(
            "- [ ] repo#12.2 Second: Review 1 (`task/feat/x/repo-12.2`)",
            self.body(f"/repos/{REPO}/issues/12"),
        )
        self.assertEqual(git("rev-parse", "HEAD", cwd=checkout), head)

    def test_a_second_record_rewrites_that_comment_with_round_2_its_range_opening_at_round_1s_head(
        self,
    ) -> None:
        checkout = self.task_review()
        self.epc("review", "record", "repo#12.2", "--md", self.file("f", FINDINGS))
        first = self.head("task/feat/x/repo-12.2")
        self.commit(checkout, "fix: x", name="fix.txt")
        run = self.epc(
            "review", "record", "repo#12.2", "--md", self.file("g", "Defects: 0, suggestions: 0\n")
        )
        self.assertTrue(run.stdout.endswith("0 defect, 0 suggestion\n"), run.stdout)
        self.assertEqual(len(self.comments(12)), 1)
        _, data = self.record(12, "repo#12.2")
        self.assertEqual(
            self.spans(data),
            [((self.head("feat/x"), first),), ((first, self.head("task/feat/x/repo-12.2")),)],
        )
        self.assertIn(
            "- [ ] repo#12.2 Second: Review 2 (`task/feat/x/repo-12.2`)",
            self.body(f"/repos/{REPO}/issues/12"),
        )
        self.assertTrue(
            any(
                path == f"/repos/{REPO}/issues/comments/{self.comments(12)[0]['id']}"
                for path, _ in self.host.writes
            )
        )

    def test_epc_review_record_round_rules_on_a_task_review_after_epc_task_finish(self) -> None:
        self.task_review()
        self.epc("review", "record", "repo#12.2", "--md", self.file("f", FINDINGS))
        self.epc("task", "finish", "repo#12.2", "-m", "feat: add the second")
        self.assertIn("- [x] repo#12.2 Second: ", self.body(f"/repos/{REPO}/issues/12"))
        run = self.epc(
            "review", "record", "repo#12.2", "--round", "1", "--file", self.file("r", "F1 fixed\n")
        )
        self.assertEqual(run.stdout, "owner/repo#12 task review of repo#12.2, round 1: F1 fixed\n")
        _, data = self.record(12, "repo#12.2")
        self.assertEqual(data["rounds"][0]["findings"][0]["ruling"], "fixed")
        self.assertIn("- [x] repo#12.2 Second: ", self.body(f"/repos/{REPO}/issues/12"))

    def test_epc_review_record_12_records_a_feature_review_round_in_one_marked_comment_on_the_pr_its_range_opening_at_the_merge_base_of_the_feature_and_its_base(
        self,
    ) -> None:
        start = self.feature_pull()
        run = self.epc("review", "record", "12", "--lg", self.file("f", FINDINGS))
        head = self.head("feat/x")
        self.assertEqual(
            run.stdout,
            f"owner/repo#13 feature review, round 1 ({start[:12]}..{head[:12]}): "
            "1 defect, 1 suggestion\n",
        )
        comment, data = self.record(13, "feature")
        self.assertEqual(self.spans(data), [((start, head),)])
        self.assertIn("### Feature review", comment["body"])
        self.assertEqual(self.comments(12), [])
        self.epc("review", "record", "13", "--lg", self.file("f", FINDINGS))
        self.assertEqual(len(self.comments(13)), 1)

    def test_epc_review_record_12_lg_a_md_b_records_one_round_numbering_bs_findings_after_as_each_keeping_its_reviewers_size(
        self,
    ) -> None:
        self.feature_pull()
        second = "F1 defect  lib/z.py:9\nClaim: z breaks.\n\nDefects: 1, suggestions: 0\n"
        self.epc(
            "review",
            "record",
            "12",
            "--lg",
            self.file("a", FINDINGS),
            "--md",
            self.file("b", second),
        )
        comment, data = self.record(13, "feature")
        self.assertEqual(len(data["rounds"]), 1)
        self.assertEqual(
            [
                (found["kind"], found["size"], found["own"])
                for found in data["rounds"][0]["findings"]
            ],
            [("defect", "lg", 1), ("suggestion", "lg", 2), ("defect", "md", 1)],
        )
        self.assertIn("**F2 suggestion** lib/y.py:1 (lg's F2)", comment["body"])
        self.assertIn(
            "**F3 defect** lib/z.py:9 (md's F1)\n\n```\nClaim: z breaks.\n```", comment["body"]
        )

    def test_epc_review_record_takes_reviewer_outputs_in_argument_order_and_refuses_file_without_round(
        self,
    ) -> None:
        self.feature_pull()
        second = "F1 defect  lib/z.py:9\nClaim: z breaks.\n\nDefects: 1, suggestions: 0\n"
        self.epc(
            "review",
            "record",
            "12",
            "--md",
            self.file("b", second),
            "--lg",
            self.file("a", FINDINGS),
        )
        _, data = self.record(13, "feature")
        self.assertEqual(
            [found["size"] for found in data["rounds"][0]["findings"]], ["md", "lg", "lg"]
        )
        self.refused(
            "record",
            "12",
            "--file",
            self.file("a", FINDINGS),
            said="a round takes each reviewer's output: run `epc review record 12 --lg <file>`; "
            "--file takes rulings with --round <n>",
        )
        self.refused(
            "record",
            "12",
            "--round",
            "1",
            "--md",
            self.file("a", FINDINGS),
            said="--round takes the rulings alone: run `epc review record 12 --round 1 --file <rulings>`",
        )

    def test_epc_review_record_33_records_an_epic_review_round_on_the_epic_issue_its_range_opening_at_the_commit_before_the_epics_first_merge(
        self,
    ) -> None:
        before, head = self.epic()
        run = self.epc("review", "record", "33", "--md", self.file("f", FINDINGS))
        self.assertEqual(
            run.stdout,
            f"owner/repo#33 epic review, round 1 ({before[:12]}..{head[:12]}): "
            "1 defect, 1 suggestion\n",
        )
        comment, data = self.record(33, "epic")
        self.assertEqual(self.spans(data), [((before, head),)])
        self.assertIn("### Epic review", comment["body"])

    def test_epc_review_record_of_an_epic_records_the_whole_range_of_a_stacked_child_merged_through_its_parents_merge(
        self,
    ) -> None:
        self.host.milestone(REPO, 1, "01 Kit", f"Epic: {REPO}#33")
        self.host.issue(REPO, 33, "alice", title="An epic", body=EPIC)
        git("checkout", "-q", "-b", "feat/x", cwd=self.primary)
        self.commit(self.primary, "feat: parent", name="parent.txt")
        git("checkout", "-q", "-b", "feat/y", cwd=self.primary)
        child = self.commit(self.primary, "feat: child", name="child.txt")
        git("checkout", "-q", "feat/x", cwd=self.primary)
        git("merge", "-q", "--no-ff", "-m", "Merge feat/y", "feat/y", cwd=self.primary)
        parent = self.head("feat/x")
        git("checkout", "-q", "main", cwd=self.primary)
        before = self.commit(self.primary, "chore: main moves", name="main.txt")
        git("merge", "-q", "--no-ff", "-m", "Merge feat/x", "feat/x", cwd=self.primary)
        git("push", "-q", "origin", "main", cwd=self.primary)
        for number, pull, branch, base, sha in (
            (12, 13, "feat/x", "main", parent),
            (14, 15, "feat/y", "feat/x", child),
        ):
            self.host.issue(
                REPO,
                number,
                "alice",
                title=f"`{branch}`: a feature",
                body=FEATURE,
                state="closed",
                milestone="01 Kit",
            )
            self.host.pull(
                REPO,
                pull,
                "alice",
                head=branch,
                base=base,
                merged=True,
                body=f"- Closes #{number}",
                sha=sha,
            )
        self.host.sub_issues(REPO, 33, (REPO, 12), (REPO, 14))
        self.epc("review", "record", "33", "--md", self.file("f", FINDINGS))
        _, data = self.record(33, "epic")
        self.assertEqual(self.spans(data), [((before, self.head("main")),)])

    def test_epc_review_record_33_records_on_a_closed_epic_issue(self) -> None:
        before, head = self.epic(state="closed")
        self.epc("review", "record", "33", "--md", self.file("f", FINDINGS))
        _, data = self.record(33, "epic")
        self.assertEqual(self.spans(data), [((before, head),)])

    def test_epc_review_record_refuses_an_epic_without_a_merged_pr_naming_epc_sync(self) -> None:
        self.host.milestone(REPO, 1, "01 Kit", f"Epic: {REPO}#33")
        self.host.issue(REPO, 33, "alice", title="An epic", body=EPIC)
        self.host.sub_issues(REPO, 33)
        self.refused(
            "record",
            "33",
            "--md",
            self.file("f", FINDINGS),
            said="owner/repo#33 has no PR merged into a default branch the workspace holds; once its "
            "features merge, run `epc sync`",
        )

    def test_epc_review_record_refuses_an_issue_that_is_neither_a_feature_issue_nor_an_epic_an_open_milestone_names(
        self,
    ) -> None:
        self.host.milestone(REPO, 1, "01 Kit", f"Epic: {REPO}#33", state="closed")
        self.host.issue(REPO, 20, "alice", title="A question")
        self.host.issue(REPO, 33, "alice", title="An epic", body=EPIC)
        for number in ("20", "33"):
            with self.subTest(number=number):
                self.refused(
                    "record",
                    number,
                    "--md",
                    self.file("f", FINDINGS),
                    said=f'owner/repo#{number} is neither a feature issue, titled "`<branch>`: <summary>", '
                    "nor an epic an open milestone's Epic line names; run `epc review record <n>`, naming a "
                    "feature issue, its PR or an epic",
                )
        self.assertEqual(self.host.writes, [])

    def test_epc_review_record_refuses_a_pr_an_author_outside_the_core_trust_level_opened_and_a_forks_pr_naming_a_fix(
        self,
    ) -> None:
        self.host.pull(REPO, 14, "mallory", head="feat/z", body="- Closes #12")
        self.host.pull(REPO, 15, "alice", head="feat/w", head_repo="other/repo")
        self.refused(
            "record",
            "14",
            "--md",
            self.file("f", FINDINGS),
            said="owner/repo#14 pr open mallory: opened by an author outside the core trust level; epc reads "
            "no review there: run `epc review record <n>`, naming a feature issue, PR or epic you or a writer "
            "opened",
        )
        self.refused(
            "record",
            "15",
            "--md",
            self.file("f", FINDINGS),
            said="owner/repo#15 is a fork's PR; a feature review sits on a PR of a branch of owner/repo: run "
            "`epc review record <n>`, naming its feature issue",
        )
        self.assertEqual(self.host.writes, [])

    def test_epc_review_record_round_1_with_lines_f_n_ruling_reason_rewrites_round_1s_findings_with_them(
        self,
    ) -> None:
        self.feature_pull()
        self.epc("review", "record", "12", "--md", self.file("f", FINDINGS))
        run = self.epc(
            "review",
            "record",
            "12",
            "--round",
            "1",
            "--file",
            self.file("r", "F1 answered: the user decides\n\nF2 disputed: out of scope\n"),
        )
        self.assertEqual(
            run.stdout, "owner/repo#13 feature review, round 1: F1 answered, F2 disputed\n"
        )
        comment, data = self.record(13, "feature")
        self.assertEqual(
            [(found["ruling"], found["reason"]) for found in data["rounds"][0]["findings"]],
            [("answered", "the user decides"), ("disputed", "out of scope")],
        )
        self.assertIn(
            "**F2 suggestion** lib/y.py:1 (md's F2): disputed: out of scope\n\n```\nClaim: a name.\n"
            "Evidence: the line.\n```",
            comment["body"],
        )
        self.assertEqual(len(self.comments(13)), 1)

    def test_epc_review_record_refuses_findings_skipping_or_repeating_a_number_or_of_a_kind_other_than_defect_or_suggestion_naming_the_finding(
        self,
    ) -> None:
        self.feature_pull()
        for text, said in (
            (
                "F1 defect\nx\nF3 suggestion\ny\nDefects: 1, suggestions: 1\n",
                ": F3 skips F2; number its findings F1, F2, … in order",
            ),
            (
                "F1 defect\nx\nF1 suggestion\ny\nDefects: 1, suggestions: 1\n",
                ": F1 repeats; number its findings F1, F2, … in order",
            ),
            (
                "F1 major\nx\nDefects: 1, suggestions: 0\n",
                " counts 1 defect and 0 suggestion, and holds 0 and 0; `F1 major` opens no finding; open each finding "
                "F<n> defect or F<n> suggestion",
            ),
        ):
            with self.subTest(said=said):
                path = self.file("f", text)
                self.refused("record", "12", "--md", path, said=f"--md {path}{said}")
        path = self.file("f", "**F1 defect**\nx\nDefects: 1, suggestions: 0\n")
        self.refused(
            "record",
            "12",
            "--lg",
            path,
            said=f"--lg {path} counts 1 defect and 0 suggestion, and holds 0 and 0; open each finding "
            "F<n> defect or F<n> suggestion",
        )
        path = self.file("f", "F1 defect\nx\n")
        self.refused(
            "record",
            "12",
            "--md",
            path,
            said=f"--md {path} holds no closing line `Defects: n, suggestions: m`; pass the reviewer's "
            "whole output",
        )
        self.assertEqual(self.host.writes, [])

    def test_a_line_opening_f_n_with_another_word_is_part_of_a_findings_text(self) -> None:
        self.feature_pull()
        text = "F1 defect  lib/x.py:3\nClaim: x breaks.\nF1 recurs in lib/y.py.\n\nDefects: 1, suggestions: 0\n"
        self.epc("review", "record", "12", "--md", self.file("f", text))
        comment, data = self.record(13, "feature")
        self.assertEqual(len(data["rounds"][0]["findings"]), 1)
        self.assertIn("```\nClaim: x breaks.\nF1 recurs in lib/y.py.\n```", comment["body"])

    def test_epc_review_record_refuses_a_line_in_a_findings_text_opening_the_next_finding_with_another_word_naming_the_line(
        self,
    ) -> None:
        self.feature_pull()
        path = self.file("f", "F1 defect\nx\nF2 major b\nDefects: 1, suggestions: 0\n")
        self.refused(
            "record",
            "12",
            "--md",
            path,
            said=f"--md {path}: `F2 major b` misspells F2's kind; open it F2 defect or F2 suggestion",
        )
        self.assertEqual(self.host.writes, [])

    def test_a_finding_whose_text_quotes_a_later_findings_opener_keeps_each_text_through_a_rerun_and_a_ruling(
        self,
    ) -> None:
        self.feature_pull()
        quoted = FINDINGS.replace(
            "Evidence: a test.\n", "Evidence: a test.\n**F2 suggestion** lib/y.py:1\n", 1
        )
        self.epc("review", "record", "12", "--md", self.file("f", quoted))
        run = self.epc("review", "record", "12", "--md", self.file("f", quoted))
        self.assertEqual(run.stdout, "owner/repo#13 feature review, round 1: already recorded\n")
        self.epc(
            "review",
            "record",
            "12",
            "--round",
            "1",
            "--file",
            self.file("r", "F1 fixed\nF2 disputed: no\n"),
        )
        comment, _ = self.record(13, "feature")
        self.assertIn(
            "```\nClaim: x breaks.\nEvidence: a test.\n**F2 suggestion** lib/y.py:1\n```",
            comment["body"],
        )
        self.assertIn("```\nClaim: a name.\nEvidence: the line.\n```", comment["body"])

    def test_epc_review_record_refuses_a_ruling_outside_its_words_and_round_naming_no_recorded_round(
        self,
    ) -> None:
        self.feature_pull()
        path = self.file("r", "F1 wontfix: later\n")
        self.refused(
            "record",
            "12",
            "--round",
            "1",
            "--file",
            path,
            said=f"--file {path}: F1 reads 'wontfix'; a ruling is fixed, disputed, stands, refuted, documented, "
            "answered or confirmed",
        )
        rulings = self.file("ok", "F1 fixed\n")
        self.refused(
            "record",
            "12",
            "--round",
            "1",
            "--file",
            rulings,
            said="--round 1 names no round of the feature review, which records none; run "
            "`epc review record 13 --lg <file> --md <file>`",
        )
        self.epc("review", "record", "12", "--md", self.file("f", FINDINGS))
        self.refused(
            "record",
            "12",
            "--round",
            "2",
            "--file",
            rulings,
            said="--round 2 names no round of the feature review, which records round 1; run "
            "`epc review record 13 --round 1 --file <rulings>`",
        )
        self.refused(
            "record",
            "12",
            "--round",
            "1",
            "--file",
            self.file("r", "F3 fixed\n"),
            said="round 1 of the feature review holds F1, F2, no F3; run "
            "`epc review record 13 --round 1 --file <rulings>`",
        )

    def test_epc_review_record_keeps_the_last_round_in_full_and_earlier_rounds_findings_by_id_and_ruling(
        self,
    ) -> None:
        self.feature_pull()
        self.epc("review", "record", "12", "--md", self.file("f", FINDINGS))
        self.epc(
            "review",
            "record",
            "12",
            "--round",
            "1",
            "--file",
            self.file("r", "F1 fixed\nF2 disputed: no\n"),
        )
        self.commit(self.ws / "feat-x" / "repo", "fix: x", name="fix.txt")
        self.epc("review", "record", "12", "--md", self.file("g", FINDINGS))
        comment, data = self.record(13, "feature")
        self.assertEqual(
            data["rounds"][0]["findings"],
            [
                {"kind": "defect", "at": "lib/x.py:3", "ruling": "fixed", "reason": ""},
                {"kind": "suggestion", "at": "lib/y.py:1", "ruling": "disputed", "reason": "no"},
            ],
        )
        self.assertIn(
            "- F1 defect lib/x.py:3: fixed\n- F2 suggestion lib/y.py:1: disputed: no\n",
            comment["body"],
        )
        self.assertEqual(comment["body"].count("Claim: x breaks."), 1)
        self.assertNotIn("Claim", comment["body"].splitlines()[0])

    def test_epc_review_record_refuses_a_record_past_the_hosts_comment_limit_naming_the_file_and_writes_nothing(
        self,
    ) -> None:
        self.feature_pull()
        path = self.file(
            "f", "F1 defect  lib/x.py:3\n" + "x\n" * 33000 + "\nDefects: 1, suggestions: 0\n"
        )
        run = self.epc("review", "record", "12", "--md", path, ok=False)
        self.assertEqual(run.returncode, 1)
        self.assertRegex(
            run.stderr,
            r"^epc review record: the record of the feature review would run to [0-9]+ "
            r"characters, past the host's 65536; shorten %s, then run `epc review record 12 --md %s` again\n$"
            % (path, path),
        )
        self.assertEqual(self.host.writes, [])

    def test_a_rerun_of_a_recorded_round_prints_it_as_recorded_and_other_findings_on_its_head_refuse(
        self,
    ) -> None:
        self.feature_pull()
        self.epc("review", "record", "12", "--md", self.file("f", FINDINGS))
        run = self.epc("review", "record", "12", "--md", self.file("f", FINDINGS))
        self.assertEqual(run.stdout, "owner/repo#13 feature review, round 1: already recorded\n")
        self.refused(
            "record",
            "12",
            "--md",
            self.file("g", "Defects: 0, suggestions: 0\n"),
            said=f"round 1 of the feature review already reviews {self.head('feat/x')[:12]}; commit the fixes "
            "first, or run `epc review record 13 --round 1 --file <rulings>`",
        )

    def test_a_round_on_the_head_of_a_round_whose_defects_are_all_ruled_fixed_is_recorded(
        self,
    ) -> None:
        self.feature_pull()
        self.epc("review", "record", "12", "--md", self.file("f", FINDINGS))
        self.epc("review", "record", "12", "--round", "1", "--file", self.file("r", "F1 fixed\n"))
        run = self.epc(
            "review", "record", "12", "--md", self.file("g", "Defects: 0, suggestions: 0\n")
        )
        self.assertIn("round 2", run.stdout)
        self.assertEqual(len(self.record(13, "feature")[1]["rounds"]), 2)

    def test_a_round_on_the_head_of_a_round_with_an_unruled_defect_refuses(self) -> None:
        self.feature_pull()
        self.epc("review", "record", "12", "--md", self.file("f", FINDINGS))
        self.refused(
            "record",
            "12",
            "--md",
            self.file("g", "Defects: 0, suggestions: 0\n"),
            said=f"round 1 of the feature review already reviews {self.head('feat/x')[:12]}; commit the fixes "
            "first, or run `epc review record 13 --round 1 --file <rulings>`",
        )

    def test_a_round_on_the_head_of_a_round_with_a_defect_ruled_disputed_refuses(self) -> None:
        self.feature_pull()
        self.epc("review", "record", "12", "--md", self.file("f", FINDINGS))
        self.epc(
            "review", "record", "12", "--round", "1", "--file", self.file("r", "F1 disputed: no\n")
        )
        self.refused(
            "record",
            "12",
            "--md",
            self.file("g", "Defects: 0, suggestions: 0\n"),
            said=f"round 1 of the feature review already reviews {self.head('feat/x')[:12]}; commit the fixes "
            "first, or run `epc review record 13 --round 1 --file <rulings>`",
        )

    def test_epc_review_record_repo_0_1_fix_y_refuses_naming_the_feature_review_on_its_pr_after_epc_task_finish(
        self,
    ) -> None:
        self.refused(
            "record",
            "repo#0.1",
            "fix/y",
            "--md",
            self.file("f", FINDINGS),
            said="repo#0.1 is a patch's task, whose review needs no record; once `epc task finish repo#0.1 "
            "fix/y -m <message> --file <sections>` opens its PR, run `epc review record <n>` for that PR",
        )
        self.assertEqual(self.host.writes, [])

    def test_a_recorded_round_keeps_each_earlier_findings_location(self) -> None:
        self.feature_pull()
        self.epc("review", "record", "12", "--md", self.file("f", FINDINGS))
        self.commit(self.ws / "feat-x" / "repo", "fix: x", name="fix.txt")
        self.epc("review", "record", "12", "--md", self.file("g", "Defects: 0, suggestions: 0\n"))
        self.commit(self.ws / "feat-x" / "repo", "fix: y", name="fix2.txt")
        self.epc("review", "record", "12", "--md", self.file("h", "Defects: 0, suggestions: 0\n"))
        comment, data = self.record(13, "feature")
        self.assertEqual(
            [found["at"] for found in data["rounds"][0]["findings"]], ["lib/x.py:3", "lib/y.py:1"]
        )
        self.assertIn("- F1 defect lib/x.py:3\n- F2 suggestion lib/y.py:1\n", comment["body"])
        self.assertIn(
            "  F1 defect lib/x.py:3\n  F2 suggestion lib/y.py:1\n",
            self.epc("review", "view", "12").stdout,
        )

    def test_epc_review_record_refuses_a_reviewers_output_inside_a_fence_naming_the_fence(
        self,
    ) -> None:
        self.feature_pull()
        whole = self.file("f", "```\n" + FINDINGS + "```\n")
        self.refused(
            "record",
            "12",
            "--md",
            whole,
            said=f"--md {whole} holds `Defects: 1, suggestions: 1` inside the fence ``` on line 1; pass the "
            "reviewer's output unfenced",
        )
        found = self.file(
            "g",
            "A preamble.\n\n~~~~\nF1 defect  lib/x.py:3\nClaim: x breaks.\n~~~~\n\n"
            "Defects: 1, suggestions: 0\n",
        )
        self.refused(
            "record",
            "12",
            "--lg",
            found,
            said=f"--lg {found} holds `F1 defect  lib/x.py:3` inside the fence ~~~~ on line 3; pass the "
            "reviewer's output unfenced",
        )
        nested = self.file(
            "h",
            "````\nF1 defect  lib/x.py:3\n```\nquoted\n```\nF2 suggestion  lib/y.py:1\n````\n\n"
            "Defects: 1, suggestions: 1\n",
        )
        self.refused(
            "record",
            "12",
            "--md",
            nested,
            said=f"--md {nested} holds `F1 defect  lib/x.py:3` inside the fence ```` on line 1; pass "
            "the reviewer's output unfenced",
        )
        miscount = self.file(
            "k",
            "F1 defect  lib/x.py:3\nClaim: x.\n```\nF2 suggestion  lib/y.py:1\n```\n\n"
            "Defects: 2, suggestions: 0\n",
        )
        self.refused(
            "record",
            "12",
            "--md",
            miscount,
            said=f"--md {miscount} counts 2 defect and 0 suggestion, and holds 1 and 0; open each finding "
            "F<n> defect or F<n> suggestion",
        )
        self.assertEqual(self.host.writes, [])

    def test_epc_review_record_of_a_feature_whose_primarys_base_lags_origins_opens_round_1_at_the_merge_base_with_origins_base(
        self,
    ) -> None:
        self.host.issue(REPO, 12, "alice", title="`feat/x`: a feature", body=FEATURE)
        self.host.pull(
            REPO, 13, "alice", head="feat/x", base="main", draft=True, body="- Closes #12"
        )
        self.epc("worktree", "add", "feat/x")
        self.commit(self.ws / "feat-x" / "repo", "feat: work", name="feature.txt")
        clone = self.ws / ".remotes" / "repo-clone"
        git("clone", "-q", str(self.ws / ".remotes" / "repo.git"), str(clone), cwd=self.ws)
        self.commit(clone, "chore: main moves", name="main.txt")
        git("push", "-q", "origin", "main", cwd=clone)
        self.epc("worktree", "merge", "feat/x")
        start, head = self.head("origin/main"), self.head("feat/x")
        self.assertNotEqual(self.head("main"), start)
        self.assertEqual(
            self.epc("review", "view", "12").stdout.splitlines()[1],
            f"range: {start[:12]}..{head[:12]}",
        )
        self.epc("review", "record", "12", "--md", self.file("f", FINDINGS))
        _, data = self.record(13, "feature")
        self.assertEqual(self.spans(data), [((start, head),)])

    def test_epc_review_record_of_a_merged_pr_names_the_epic_review(self) -> None:
        self.epic()
        said = (
            "owner/repo#13 is merged, its feature review closed; review it in the epic review: "
            "run `epc review record 33 --xl <file> --lg <file>`"
        )
        for number in ("13", "12"):
            with self.subTest(number=number):
                self.refused("record", number, "--md", self.file("f", FINDINGS), said=said)
        self.assertEqual(self.host.writes, [])

    def test_epc_review_record_of_a_merged_pr_names_the_epic_reviews_strongest_size_once_it_holds_a_round(
        self,
    ) -> None:
        self.epic()
        self.epc("review", "record", "33", "--xl", self.file("f", FINDINGS))
        said = (
            "owner/repo#13 is merged, its feature review closed; review it in the epic review: "
            "run `epc review record 33 --xl <file>`"
        )
        self.refused("record", "13", "--md", self.file("g", FINDINGS), said=said)

    def test_epc_review_record_of_a_task_with_no_output_names_epc_review_record_the_task_md_file(
        self,
    ) -> None:
        self.task_review()
        self.refused(
            "record",
            "repo#12.2",
            said="a round takes each reviewer's output: run `epc review record repo#12.2 --md <file>`",
        )

    def test_epc_review_record_round_of_a_task_holding_no_round_names_epc_review_record_the_task_md_file(
        self,
    ) -> None:
        self.task_review()
        self.refused(
            "record",
            "repo#12.2",
            "--round",
            "1",
            "--file",
            self.file("r", "F1 fixed\n"),
            said="--round 1 names no round of the task review of repo#12.2, which records none; "
            "run `epc review record repo#12.2 --md <file>`",
        )

    def test_epc_review_record_of_a_landed_task_after_a_feature_round_of_xl_and_lg_names_the_strongest_size_alone(
        self,
    ) -> None:
        self.task_review()
        self.epc("task", "finish", "repo#12.2", "-m", "feat: add the second")
        pull = next(
            number
            for number, held in self.host.pulls[REPO].items()
            if held["head"]["ref"] == "feat/x"
        )
        self.epc(
            "review",
            "record",
            str(pull),
            "--xl",
            self.file("a", FINDINGS),
            "--lg",
            self.file("b", FINDINGS),
        )
        self.refused(
            "record",
            "repo#12.2",
            "--md",
            self.file("f", FINDINGS),
            said="repo#12.2 landed without a task review round; its feature review covers the task: "
            f"run `epc review record {pull} --xl <file>`",
        )

    def test_epc_review_record_of_a_landed_task_names_round_n_file_rulings(self) -> None:
        self.task_review()
        self.epc("review", "record", "repo#12.2", "--md", self.file("f", FINDINGS))
        self.epc("task", "finish", "repo#12.2", "-m", "feat: add the second")
        self.refused(
            "record",
            "repo#12.2",
            "--md",
            self.file("f", FINDINGS),
            said="repo#12.2 landed; its task review takes rulings alone: run `epc review record repo#12.2 "
            "--round 1 --file <rulings>`",
        )
        run = self.epc(
            "review", "record", "repo#12.2", "--round", "1", "--file", self.file("r", "F1 fixed\n")
        )
        self.assertEqual(run.stdout, "owner/repo#12 task review of repo#12.2, round 1: F1 fixed\n")

    def test_epc_review_record_of_a_landed_task_without_a_round_names_the_feature_review_on_its_pr(
        self,
    ) -> None:
        self.task_review()
        self.epc("task", "finish", "repo#12.2", "-m", "feat: add the second")
        pull = next(
            number
            for number, held in self.host.pulls[REPO].items()
            if held["head"]["ref"] == "feat/x"
        )
        self.refused(
            "record",
            "repo#12.2",
            "--md",
            self.file("f", FINDINGS),
            said="repo#12.2 landed without a task review round; its feature review covers the task: "
            f"run `epc review record {pull} --lg <file> --md <file>`",
        )
        run = self.epc("review", "record", str(pull), "--md", self.file("f", FINDINGS))
        self.assertTrue(
            run.stdout.startswith(f"owner/repo#{pull} feature review, round 1 ("), run.stdout
        )

    def test_epc_review_record_round_of_a_landed_task_without_a_round_names_the_feature_review(
        self,
    ) -> None:
        self.task_review()
        self.epc("task", "finish", "repo#12.2", "-m", "feat: add the second")
        pull = next(
            number
            for number, held in self.host.pulls[REPO].items()
            if held["head"]["ref"] == "feat/x"
        )
        self.refused(
            "record",
            "repo#12.2",
            "--round",
            "1",
            "--file",
            self.file("r", "F1 fixed\n"),
            said="repo#12.2 landed without a task review round; its feature review covers the task: "
            f"run `epc review record {pull} --lg <file> --md <file>`",
        )

    def test_epc_review_record_of_a_merged_feature_without_an_epic_names_a_patch(self) -> None:
        self.merged(REPO, 12, 13, "feat/x")
        said = (
            "owner/repo#13 is merged, its feature review closed; further work on it is a patch: "
            "run `epc worktree add <type>/<slug>`, then `epc task start repo#0.1 <type>/<slug>`"
        )
        for number in ("13", "12"):
            with self.subTest(number=number):
                self.refused("record", number, "--md", self.file("f", FINDINGS), said=said)
        self.assertEqual(self.host.writes, [])

    def test_epc_review_record_of_an_epic_names_the_route_of_a_merged_prs_base_into_the_default_branch(
        self,
    ) -> None:
        self.epic()
        git("checkout", "-q", "-b", "feat/y", cwd=self.primary)
        parent = self.commit(self.primary, "feat: parent", name="parent.txt")
        git("checkout", "-q", "-b", "feat/z", cwd=self.primary)
        child = self.commit(self.primary, "feat: child", name="child.txt")
        git("checkout", "-q", "main", cwd=self.primary)
        for number, pull, branch, base, sha, merged in (
            (14, 15, "feat/y", "main", parent, False),
            (16, 17, "feat/z", "feat/y", child, True),
        ):
            self.host.issue(
                REPO,
                number,
                "alice",
                title=f"`{branch}`: a feature",
                body=FEATURE,
                state="closed",
                milestone="01 Kit",
            )
            self.host.pull(
                REPO,
                pull,
                "alice",
                head=branch,
                base=base,
                merged=merged,
                state="closed",
                body=f"- Closes #{number}",
                sha=sha,
            )
        self.host.sub_issues(REPO, 33, (REPO, 12), (REPO, 14), (REPO, 16))
        said = (
            f"{self.primary} holds no merge of owner/repo#17, its head {child[:12]}, into origin/main: it merged "
            "into feat/y; bring feat/y into main through its PR, reopened where closed, or a new one: run `gh pr "
            "create --draft -R owner/repo -B main -H feat/y -t <title> -b <body>`; once feat/y is in origin/main, "
            "run `epc sync`"
        )
        self.refused("record", "33", "--md", self.file("f", FINDINGS), said=said)
        # The parent's PR merges; the child merges into the parent's kept branch after it.
        git("merge", "-q", "--no-ff", "-m", "Merge feat/y", "feat/y", cwd=self.primary)
        git("push", "-q", "origin", "main", cwd=self.primary)
        git("checkout", "-q", "feat/y", cwd=self.primary)
        git("merge", "-q", "--no-ff", "-m", "Merge feat/z", "feat/z", cwd=self.primary)
        git("checkout", "-q", "main", cwd=self.primary)
        self.host.pull(
            REPO,
            15,
            "alice",
            head="feat/y",
            base="main",
            merged=True,
            body="- Closes #14",
            sha=parent,
        )
        self.refused("record", "33", "--md", self.file("f", FINDINGS), said=said)
        self.assertEqual(self.host.writes, [])

    def test_epc_review_record_round_of_a_landed_task_of_a_merged_feature_names_the_merged_prs_refusal(
        self,
    ) -> None:
        self.task_review()
        self.epc("task", "finish", "repo#12.2", "-m", "feat: add the second")
        pull = next(
            number
            for number, held in self.host.pulls[REPO].items()
            if held["head"]["ref"] == "feat/x"
        )
        self.host.pull(
            REPO, pull, "alice", head="feat/x", base="main", merged=True, body="- Closes #12"
        )
        self.refused(
            "record",
            "repo#12.2",
            "--round",
            "1",
            "--file",
            self.file("r", "F1 fixed\n"),
            said=f"owner/repo#{pull} is merged, its feature review closed; further work on it is a patch: "
            "run `epc worktree add <type>/<slug>`, then `epc task start repo#0.1 <type>/<slug>`",
        )

    def test_epc_review_record_refuses_a_feature_issue_without_an_open_pr_naming_its_first_landing(
        self,
    ) -> None:
        self.host.issue(REPO, 12, "alice", title="`feat/x`: a feature", body=FEATURE)
        self.refused(
            "record",
            "12",
            "--md",
            self.file("f", FINDINGS),
            said="owner/repo#12 has no open PR, which holds its feature review; its draft PR opens at its "
            "first landing: run `epc task finish <task> -m <message>`",
        )

    def test_epc_review_record_on_a_feature_another_bot_owns_prints_the_owner_refusal_alone(
        self,
    ) -> None:
        self.task_review()
        self.host.app(installed=True)
        owned = "- Owner: `other[bot]`\n\n" + FEATURE.replace(
            "Planned", "In progress (`task/feat/x/repo-12.2`)"
        )
        self.feature_issue(body=owned, number=12)
        run = self.epc(
            "review",
            "record",
            "repo#12.2",
            "--md",
            self.file("f", FINDINGS),
            ok=False,
            env=self.host.app_env(),
        )
        self.assertEqual(
            (run.returncode, run.stderr),
            (
                1,
                "epc review record: feat/x is owned by other[bot], its feature issue's Owner line says; "
                "leave the branch, or at the user's word run `epc worktree add feat/x --take`\n",
            ),
        )
        self.assertEqual(self.body(f"/repos/{REPO}/issues/12"), owned)
        self.assertEqual(self.comments(12), [])


class TaskRecordTest(ReviewCase):
    def setUp(self) -> None:
        super().setUp()
        self.feature_issue(body=TWO, number=12)
        self.checkouts = {k: self.task(k, number=12) for k in ("1", "2")}

    def round(
        self, k: str, output: str = FINDINGS, name: str | None = None
    ) -> subprocess.CompletedProcess[str]:
        return self.epc(
            "review", "record", f"repo#12.{k}", "--md", self.file(name or f"task-{k}", output)
        )

    def tasks(self, comment: dict[str, Any]) -> list[str]:
        match = RECORD.match(comment["body"])
        assert match
        return list(json.loads(match.group(1))["tasks"])

    def own_comment(self, task: str, author: str = "alice") -> dict[str, Any]:
        start, head = self.head("feat/x"), self.head(f"task/feat/x/{task.replace('#', '-')}")
        data = {
            "review": task,
            "rounds": [
                {
                    "ranges": [{"repo": REPO, "from": start, "to": head}],
                    "findings": [{"kind": "defect", "size": "md", "own": 1, "at": "lib/x.py:3"}],
                }
            ],
        }
        self.host.comment(
            REPO,
            12,
            author,
            f"<!-- epc-review {json.dumps(data)} -->\n### Task review of {task}\n\n"
            f"Round 1, `{start[:12]}..{head[:12]}`:\n\n**F1 defect** lib/x.py:3 "
            "(md's F1)\n\n```\nClaim: own.\n```\n",
            "2026-01-01T00:00:00Z",
        )
        return dict(self.comments(12)[-1])

    def comment_posts(self) -> list[str]:
        return [path for path, _ in self.host.writes if path == f"/repos/{REPO}/issues/12/comments"]

    def test_epc_review_record_of_a_task_whose_feature_issue_goes_unread_names_the_whole_record_command_to_run_again(
        self,
    ) -> None:
        path = self.file("task-2", FINDINGS)
        run = self.epc(
            "review",
            "record",
            "repo#12.2",
            "--md",
            path,
            ok=False,
            env={"EPICYCLE_GITHUB_API": "http://127.0.0.1:1"},
        )
        self.assertEqual(run.returncode, 1)
        self.assertIn(
            f"run `epc review record 'repo#12.2' --md {shlex.quote(path)}` again once the host answers",
            run.stderr,
        )

    def test_epc_review_record_writes_the_rounds_of_two_tasks_of_one_feature_into_one_comment_on_the_feature_issue(
        self,
    ) -> None:
        self.round("2")
        self.round("1", FINDINGS.replace("x breaks", "w breaks"))
        self.assertEqual(len(self.comments(12)), 1)
        comment = self.comments(12)[0]
        self.assertEqual(self.tasks(comment), ["repo#12.1", "repo#12.2"])
        lines = comment["body"].splitlines()
        self.assertEqual(lines[1], "### Task reviews")
        first, second = (
            lines.index("#### Task review of repo#12.1"),
            lines.index("#### Task review of repo#12.2"),
        )
        self.assertLess(first, second)
        self.assertLess(lines.index("Claim: w breaks."), second)
        self.assertLess(second, lines.index("Claim: x breaks."))
        for k in ("1", "2"):
            _, data = self.record(12, f"repo#12.{k}")
            self.assertEqual(
                self.spans(data), [((self.head("feat/x"), self.head(f"task/feat/x/repo-12.{k}")),)]
            )

    def test_epc_review_record_edits_the_features_record_comment_for_a_tasks_next_round_and_ruling_adding_no_comment(
        self,
    ) -> None:
        self.round("1", FINDINGS.replace("x breaks", "w breaks"))
        self.round("2")
        first = self.head("task/feat/x/repo-12.2")
        self.commit(self.checkouts["2"], "fix: x", name="fix.txt")
        self.round("2", name="again")
        self.epc(
            "review", "record", "repo#12.2", "--round", "2", "--file", self.file("r", "F1 fixed\n")
        )
        self.epc(
            "review",
            "record",
            "repo#12.1",
            "--round",
            "1",
            "--file",
            self.file("s", "F1 disputed: moot\n"),
        )
        self.assertEqual((len(self.comments(12)), len(self.comment_posts())), (1, 1))
        _, data = self.record(12, "repo#12.2")
        self.assertEqual(self.spans(data)[1], ((first, self.head("task/feat/x/repo-12.2")),))
        self.assertEqual(data["rounds"][1]["findings"][0]["ruling"], "fixed")
        comment, data = self.record(12, "repo#12.1")
        self.assertEqual(
            (len(data["rounds"]), data["rounds"][0]["findings"][0]["ruling"]), (1, "disputed")
        )
        first_part, second_part = comment["body"].split("#### Task review of repo#12.2")
        self.assertIn("```\nClaim: w breaks.\nEvidence: a test.\n```", first_part)
        self.assertNotIn("x breaks", first_part)
        self.assertIn("```\nClaim: x breaks.\nEvidence: a test.\n```", second_part)

    def moved(self) -> subprocess.CompletedProcess[str]:
        self.round(
            "1", "F1 defect  lib/x.py:3\n" + "x\n" * 20000 + "\nDefects: 1, suggestions: 0\n"
        )
        self.round("2")
        self.commit(self.checkouts["2"], "fix: x", name="fix.txt")
        self.host.refuse(f"/repos/{REPO}/issues/comments/{self.comments(12)[0]['id']}", 422)
        path = self.file(
            "again", "F1 defect  lib/y.py:3\n" + "y\n" * 15000 + "\nDefects: 1, suggestions: 0\n"
        )
        return self.epc("review", "record", "repo#12.2", "--md", path, ok=False)

    def test_a_move_whose_drop_from_the_comment_it_left_fails_leaves_the_newest_record_comment_holding_the_tasks_new_round(
        self,
    ) -> None:
        run = self.moved()
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        left, moved = self.comments(12)
        self.assertEqual(
            (self.tasks(left), self.tasks(moved)), (["repo#12.1", "repo#12.2"], ["repo#12.2"])
        )
        view = self.epc("task", "view", "repo#12.2").stdout.splitlines()
        self.assertIn("task review: 2 rounds recorded", view)
        self.assertIn("  F1 defect lib/y.py:3", view)

    def test_a_tasks_record_overflowing_its_comment_moves_to_a_new_comment_past_an_older_one_with_room_and_reads_newest_where_its_drop_fails(
        self,
    ) -> None:
        self.host.comment(
            REPO,
            12,
            "alice",
            '<!-- epc-review {"tasks": {}} -->\n### Task reviews\n',
            "2026-01-01T00:00:00Z",
        )
        empty = dict(self.comments(12)[0])
        start = self.head("feat/x")
        rounds = {
            k: [
                {
                    "ranges": [
                        {"repo": REPO, "from": start, "to": self.head(f"task/feat/x/repo-12.{k}")}
                    ],
                    "findings": [{"kind": "defect", "size": "md", "own": 1, "at": f"lib/{k}.py:1"}],
                }
            ]
            for k in ("1", "2")
        }
        data = {"tasks": {f"repo#12.{k}": {"rounds": held} for k, held in rounds.items()}}
        parts = [
            f"#### Task review of repo#12.{k}\n\nRound 1, `a..b`:\n\n**F1 defect** lib/{k}.py:1 (md's F1)\n\n"
            f"```\n{text}```"
            for k, text in (("1", "w\n" * 20000), ("2", "Claim: v.\n"))
        ]
        self.host.comment(
            REPO,
            12,
            "alice",
            f"<!-- epc-review {json.dumps(data)} -->\n### Task reviews\n\n"
            + "\n\n".join(parts)
            + "\n",
            "2026-01-01T00:00:00Z",
        )
        shared = self.comments(12)[1]["id"]
        self.commit(self.checkouts["2"], "fix: x", name="fix.txt")
        self.host.refuse(f"/repos/{REPO}/issues/comments/{shared}", 422)
        path = self.file(
            "again", "F1 defect  lib/y.py:3\n" + "y\n" * 15000 + "\nDefects: 1, suggestions: 0\n"
        )
        self.assertEqual(
            self.epc("review", "record", "repo#12.2", "--md", path, ok=False).returncode, 1
        )
        older, left, moved = self.comments(12)
        self.assertEqual(older, empty)
        self.assertEqual(
            (self.tasks(left), self.tasks(moved)), (["repo#12.1", "repo#12.2"], ["repo#12.2"])
        )
        view = self.epc("task", "view", "repo#12.2").stdout.splitlines()
        self.assertIn("task review: 2 rounds recorded", view)
        self.assertIn("  F1 defect lib/y.py:3", view)

    def test_the_next_write_of_a_task_drops_its_stale_copy_from_another_record_comment(
        self,
    ) -> None:
        self.moved()
        self.host.refuse(f"/repos/{REPO}/issues/comments/{self.comments(12)[0]['id']}", None)
        self.epc(
            "review", "record", "repo#12.2", "--round", "2", "--file", self.file("r", "F1 fixed\n")
        )
        left, moved = self.comments(12)
        self.assertEqual((self.tasks(left), self.tasks(moved)), (["repo#12.1"], ["repo#12.2"]))
        self.assertNotIn("#### Task review of repo#12.2", left["body"])
        match = RECORD.match(moved["body"])
        assert match
        self.assertEqual(
            json.loads(match.group(1))["tasks"]["repo#12.2"]["rounds"][1]["findings"][0]["ruling"],
            "fixed",
        )

    def test_epc_review_record_writes_the_next_round_of_a_task_whose_record_sits_in_a_comment_of_its_own_into_the_features_record_comment_leaving_that_comment_unedited(
        self,
    ) -> None:
        own = self.own_comment("repo#12.2")
        first = self.head("task/feat/x/repo-12.2")
        self.commit(self.checkouts["2"], "fix: x", name="fix.txt")
        self.round("2", "Defects: 0, suggestions: 0\n")
        self.epc(
            "review", "record", "repo#12.2", "--round", "1", "--file", self.file("r", "F1 fixed\n")
        )
        self.assertEqual(self.comments(12)[0], own)
        self.assertNotIn(
            f"/repos/{REPO}/issues/comments/{own['id']}", [path for path, _ in self.host.writes]
        )
        comment = self.comments(12)[1]
        self.assertEqual(self.tasks(comment), ["repo#12.2"])
        match = RECORD.match(comment["body"])
        assert match
        data = json.loads(match.group(1))["tasks"]["repo#12.2"]
        self.assertEqual(
            self.spans(data),
            [((self.head("feat/x"), first),), ((first, self.head("task/feat/x/repo-12.2")),)],
        )
        self.assertEqual(
            data["rounds"][0]["findings"],
            [{"kind": "defect", "at": "lib/x.py:3", "ruling": "fixed", "reason": ""}],
        )

    def test_epc_review_record_moves_a_tasks_record_that_would_pass_the_hosts_limit_to_a_new_comment_dropping_it_from_the_comment_it_left(
        self,
    ) -> None:
        self.round(
            "1", "F1 defect  lib/x.py:3\n" + "x\n" * 20000 + "\nDefects: 1, suggestions: 0\n"
        )
        self.round("2")
        self.assertEqual(self.tasks(self.comments(12)[0]), ["repo#12.1", "repo#12.2"])
        self.commit(self.checkouts["2"], "fix: x", name="fix.txt")
        self.round(
            "2",
            "F1 defect  lib/y.py:3\n" + "y\n" * 15000 + "\nDefects: 1, suggestions: 0\n",
            name="again",
        )
        left, moved = self.comments(12)
        self.assertEqual((self.tasks(left), self.tasks(moved)), (["repo#12.1"], ["repo#12.2"]))
        self.assertNotIn("#### Task review of repo#12.2", left["body"])
        self.assertEqual(left["body"].count("x\n"), 20000)
        self.assertEqual(len(self.record(12, "repo#12.2")[1]["rounds"]), 2)
        self.assertTrue(all(len(comment["body"]) <= 65536 for comment in self.comments(12)))

    def test_epc_review_record_refuses_a_tasks_record_past_the_hosts_limit_on_its_own_naming_the_reviewer_outputs(
        self,
    ) -> None:
        writes = len(self.host.writes)
        path = self.file(
            "f", "F1 defect  lib/x.py:3\n" + "x\n" * 33000 + "\nDefects: 1, suggestions: 0\n"
        )
        other = self.file("g", "Defects: 0, suggestions: 0\n")
        run = self.epc("review", "record", "repo#12.2", "--md", path, "--lg", other, ok=False)
        self.assertEqual(run.returncode, 1)
        self.assertRegex(
            run.stderr,
            r"^epc review record: the record of the task review of repo#12.2 would run to "
            r"[0-9]+ characters, past the host's 65536; shorten %s, %s, then run `epc review record 'repo#12\.2' --md %s --lg %s` again\n$"
            % (path, other, path, other),
        )
        self.assertEqual(len(self.host.writes), writes)

    def test_a_record_comment_by_an_author_outside_the_core_trust_level_counts_for_no_task(
        self,
    ) -> None:
        start = self.head("feat/x")
        forged = {
            "tasks": {
                "repo#12.2": {
                    "rounds": [
                        {"ranges": [{"repo": REPO, "from": start, "to": start}], "findings": []}
                    ]
                }
            }
        }
        self.host.comment(
            REPO,
            12,
            "mallory",
            f"<!-- epc-review {json.dumps(forged)} -->\n### Task reviews\n",
            "2026-01-01T00:00:00Z",
        )
        forged_body = self.comments(12)[0]["body"]
        run = self.round("2")
        self.assertIn("task review of repo#12.2, round 1 (", run.stdout)
        self.assertEqual(
            [comment["user"]["login"] for comment in self.comments(12)], ["mallory", "alice"]
        )
        self.assertEqual(self.comments(12)[0]["body"], forged_body)
        match = RECORD.match(self.comments(12)[1]["body"])
        assert match
        data = json.loads(match.group(1))["tasks"]["repo#12.2"]
        self.assertEqual(self.spans(data), [((start, self.head("task/feat/x/repo-12.2")),)])

    def test_two_epc_review_record_runs_at_once_on_tasks_of_one_feature_keep_both_records(
        self,
    ) -> None:
        self.host.meet(f"/repos/{REPO}/issues/12/comments")
        runs = [
            subprocess.Popen(
                [
                    sys.executable,
                    "-B",
                    str(ROOT / "bin" / "epc"),
                    "review",
                    "record",
                    f"repo#12.{k}",
                    "--md",
                    self.file(f"task-{k}", FINDINGS),
                ],
                cwd=self.ws,
                env={**ENV, **self.host.env()},
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            for k in ("1", "2")
        ]
        for run in runs:
            out, err = run.communicate(timeout=120)
            self.assertEqual(run.returncode, 0, out + err)
        self.assertEqual(len(self.comments(12)), 1)
        self.assertEqual(self.tasks(self.comments(12)[0]), ["repo#12.1", "repo#12.2"])


class TaskTakeRecordTest(ReviewCase):
    def taken(self, off_branch: bool) -> str:
        """Returns the task branch's start."""
        self.host.app(installed=True)
        self.feature_issue(
            body=TASKS.replace("Planned", "Review 1 (`task/feat/x/repo-12.2`)"), number=12
        )
        self.epc("worktree", "add", "feat/x")
        start = self.head("feat/x")
        reviewed = (
            git("commit-tree", "-p", start, "-m", "off", f"{start}^{{tree}}", cwd=self.primary)
            if off_branch
            else "ab" * 20
        )
        rounds = [
            {
                "ranges": [{"repo": REPO, "from": start, "to": reviewed}],
                "findings": [{"kind": "defect", "size": "md", "own": 1, "at": "lib/x.py:3"}],
            }
        ]
        self.host.comment(
            REPO,
            12,
            "alice",
            f"<!-- epc-review {json.dumps({'tasks': {'repo#12.2': {'rounds': rounds}}})}"
            " -->\n### Task reviews\n\n#### Task review of repo#12.2\n\nRound 1, "
            f"`{start[:12]}..{reviewed[:12]}`:\n\n**F1 defect** lib/x.py:3 (md's "
            "F1)\n\n```\nClaim: x breaks.\n```\n",
            "2026-01-01T00:00:00Z",
        )
        self.epc("task", "start", "repo#12.2", "--take", env=self.host.app_env())
        return start

    def recorded_range(
        self, off_branch: bool
    ) -> tuple[tuple[tuple[str, str], ...], tuple[tuple[str, str], ...]]:
        """Returns the recorded range of round 2 and the range it should hold."""
        start = self.taken(off_branch)
        head = self.commit(self.ws / ".tasks" / "feat-x" / "repo-12.2" / "repo", "wip")
        self.epc(
            "review",
            "record",
            "repo#12.2",
            "--md",
            self.file("f", FINDINGS),
            env=self.host.app_env(),
        )
        _, data = self.record(12, "repo#12.2")
        return self.spans(data)[1], ((start, head),)

    def test_epc_review_record_of_a_task_taken_after_a_recorded_round_records_a_range_starting_at_the_task_branchs_start(
        self,
    ) -> None:
        self.assertEqual(*self.recorded_range(off_branch=False))

    def test_epc_review_record_of_a_task_whose_recorded_head_lies_off_its_branch_records_a_range_starting_at_the_task_branchs_start(
        self,
    ) -> None:
        self.assertEqual(*self.recorded_range(off_branch=True))

    def test_epc_review_record_of_a_taken_task_holding_no_commit_past_its_start_refuses_naming_the_commit_to_make(
        self,
    ) -> None:
        start = self.taken(off_branch=False)
        run = self.epc(
            "review",
            "record",
            "repo#12.2",
            "--md",
            self.file("f", FINDINGS),
            ok=False,
            env=self.host.app_env(),
        )
        self.assertEqual(
            (run.returncode, run.stderr),
            (
                1,
                f"epc review record: the task review of repo#12.2 holds no commit past its start, "
                f"{start[:12]}, and round 1 reviewed commits off its branch; commit the work first\n",
            ),
        )


class EpicReposTest(ReviewCase):
    repos = ("repo", "lib")

    def test_epc_review_record_of_an_epic_records_a_range_per_repo_where_its_prs_merged_and_view_prints_each(
        self,
    ) -> None:
        self.host.milestone(REPO, 1, "01 Kit", f"Epic: {REPO}#33")
        self.host.milestone(LIB, 1, "01 Kit", f"Epic: {REPO}#33")
        self.host.issue(REPO, 33, "alice", title="An epic", body=EPIC)
        self.host.sub_issues(REPO, 33, (REPO, 12), (LIB, 5))
        repo = self.merged(REPO, 12, 13, "feat/x")
        lib = self.merged(LIB, 5, 6, "feat/y", name="lib")
        run = self.epc("review", "record", "owner/repo#33", "--md", self.file("f", FINDINGS))
        self.assertEqual(
            run.stdout,
            f"owner/repo#33 epic review, round 1 (owner/repo {repo[0][:12]}..{repo[1][:12]}, "
            f"owner/lib {lib[0][:12]}..{lib[1][:12]}): 1 defect, 1 suggestion\n",
        )
        comment, data = self.record(33, "epic")
        self.assertEqual(
            data["rounds"][0]["ranges"],
            [
                {"repo": REPO, "from": repo[0], "to": repo[1]},
                {"repo": LIB, "from": lib[0], "to": lib[1]},
            ],
        )
        self.assertIn(
            f"Round 1, owner/repo `{repo[0][:12]}..{repo[1][:12]}`, owner/lib "
            f"`{lib[0][:12]}..{lib[1][:12]}`:",
            comment["body"],
        )
        lines = self.epc("review", "view", "owner/repo#33").stdout.splitlines()
        self.assertEqual(
            lines[:3],
            [
                "owner/repo#33 epic review: 1 round recorded",
                f"range of owner/repo: {repo[1][:12]}..{repo[1][:12]}",
                f"range of owner/lib: {lib[1][:12]}..{lib[1][:12]}",
            ],
        )

    def test_epc_review_record_of_an_epic_its_repos_milestone_names_records_while_another_repos_milestones_go_unread(
        self,
    ) -> None:
        before, head = self.epic()
        self.host.deny(f"/repos/{LIB}/milestones", 500)
        run = self.epc("review", "record", "owner/repo#33", "--md", self.file("f", FINDINGS))
        self.assertEqual(
            run.stdout,
            f"owner/repo#33 epic review, round 1 ({before[:12]}..{head[:12]}): "
            "1 defect, 1 suggestion\n",
        )

    def test_epc_review_record_of_an_epic_leaves_out_a_repo_where_no_pr_of_it_merged(self) -> None:
        self.host.milestone(REPO, 1, "01 Kit", f"Epic: {REPO}#33")
        self.host.milestone(LIB, 1, "01 Kit", f"Epic: {REPO}#33")
        self.host.issue(REPO, 33, "alice", title="An epic", body=EPIC)
        self.host.issue(
            LIB, 5, "alice", title="`feat/y`: a feature", body=FEATURE, milestone="01 Kit"
        )
        self.host.pull(LIB, 6, "alice", head="feat/y", base="main", draft=True, body="- Closes #5")
        self.host.sub_issues(REPO, 33, (REPO, 12), (LIB, 5))
        before, head = self.merged(REPO, 12, 13, "feat/x")
        self.epc("review", "record", "owner/repo#33", "--md", self.file("f", FINDINGS))
        _, data = self.record(33, "epic")
        self.assertEqual(data["rounds"][0]["ranges"], [{"repo": REPO, "from": before, "to": head}])

    def test_epc_review_record_of_an_epic_refuses_a_merged_pr_whose_head_the_checkout_lacks_naming_epc_sync(
        self,
    ) -> None:
        self.host.milestone(REPO, 1, "01 Kit", f"Epic: {REPO}#33")
        self.host.issue(REPO, 33, "alice", title="An epic", body=EPIC)
        self.merged(REPO, 12, 13, "feat/x")
        self.host.issue(
            LIB,
            5,
            "alice",
            title="`feat/y`: a feature",
            body=FEATURE,
            state="closed",
            milestone="01 Kit",
        )
        self.host.pull(
            LIB,
            6,
            "alice",
            head="feat/y",
            base="main",
            merged=True,
            body="- Closes #5",
            sha="ab" * 20,
        )
        self.host.sub_issues(REPO, 33, (REPO, 12), (LIB, 5))
        self.refused(
            "record",
            "owner/repo#33",
            "--md",
            self.file("f", FINDINGS),
            said=f"{self.ws / 'main' / 'lib'} holds no merge of owner/lib#6, its head {'ab' * 6}, into "
            "origin/main; run `epc sync`",
        )
        self.assertEqual(self.host.writes, [])

    def test_epc_review_record_of_an_epic_refuses_a_merged_pr_whose_merge_the_checkout_lacks_naming_epc_sync(
        self,
    ) -> None:
        self.host.milestone(REPO, 1, "01 Kit", f"Epic: {REPO}#33")
        self.host.issue(REPO, 33, "alice", title="An epic", body=EPIC)
        self.merged(REPO, 12, 13, "feat/x")
        lib = self.ws / "main" / "lib"
        git("checkout", "-q", "-b", "feat/y", cwd=lib)
        sha = self.commit(lib, "feat: work", name="feature.txt")
        git("push", "-q", "origin", "feat/y", cwd=lib)
        git("checkout", "-q", "main", cwd=lib)
        clone = self.ws / ".remotes" / "lib-clone"
        git("clone", "-q", str(self.ws / ".remotes" / "lib.git"), str(clone), cwd=self.ws)
        git("merge", "-q", "--no-ff", "-m", "Merge feat/y", "origin/feat/y", cwd=clone)
        git("push", "-q", "origin", "main", cwd=clone)
        self.host.issue(
            LIB,
            5,
            "alice",
            title="`feat/y`: a feature",
            body=FEATURE,
            state="closed",
            milestone="01 Kit",
        )
        self.host.pull(
            LIB, 6, "alice", head="feat/y", base="main", merged=True, body="- Closes #5", sha=sha
        )
        self.host.sub_issues(REPO, 33, (REPO, 12), (LIB, 5))
        self.refused(
            "record",
            "owner/repo#33",
            "--md",
            self.file("f", FINDINGS),
            said=f"{lib} holds no merge of owner/lib#6, its head {sha[:12]}, into origin/main; run "
            "`epc sync`",
        )
        self.assertEqual(self.host.writes, [])


class ReviewViewTest(ReviewCase):
    def test_epc_review_view_12_prints_the_range_since_the_last_reviewed_commit_the_earlier_rounds_findings_and_rulings_and_the_features_and_the_epics_decisions(
        self,
    ) -> None:
        self.host.milestone(REPO, 1, "01 Kit", f"Epic: {REPO}#33")
        self.host.issue(REPO, 33, "alice", title="An epic", body=EPIC)
        start = self.feature_pull(milestone="01 Kit")
        self.epc("review", "record", "12", "--md", self.file("f", FINDINGS))
        self.epc(
            "review",
            "record",
            "12",
            "--round",
            "1",
            "--file",
            self.file("r", "F1 fixed\nF2 disputed: no\n"),
        )
        reviewed = self.head("feat/x")
        self.commit(self.ws / "feat-x" / "repo", "fix: x", name="fix.txt")
        run = self.epc("review", "view", "12")
        self.assertEqual(
            run.stdout,
            "\n".join(
                [
                    "owner/repo#13 feature review: 1 round recorded",
                    f"range: {reviewed[:12]}..{self.head('feat/x')[:12]}",
                    f"round 1 ({start[:12]}..{reviewed[:12]}):",
                    "  F1 defect lib/x.py:3: fixed",
                    "    Claim: x breaks.",
                    "    Evidence: a test.",
                    "  F2 suggestion lib/y.py:1: disputed: no",
                    "    Claim: a name.",
                    "    Evidence: the line.",
                    "",
                    "Decisions of owner/repo#12:",
                    "- **Feature rule.** The feature decides.",
                    "",
                    "Decisions of owner/repo#33:",
                    "- **Epic rule.** The epic decides.",
                    "",
                ]
            ),
        )

    def test_epc_review_view_of_a_feature_issue_reads_its_merged_pr_after_the_merge(self) -> None:
        self.feature_pull()
        self.epc("review", "record", "12", "--md", self.file("f", FINDINGS))
        self.host.edit(REPO, 13, merged=True)
        self.host.edit(REPO, 12, state="closed")
        self.assertEqual(
            self.epc("review", "view", "12").stdout.splitlines()[0],
            "owner/repo#13 feature review: 1 round recorded",
        )

    def test_epc_review_view_counts_no_record_by_an_author_outside_the_core_trust_level(
        self,
    ) -> None:
        start = self.feature_pull()
        forged = {
            "review": "feature",
            "rounds": [
                {
                    "ranges": [{"repo": REPO, "from": start, "to": self.head("feat/x")}],
                    "findings": [],
                }
            ],
        }
        self.host.comment(
            REPO,
            13,
            "mallory",
            f"<!-- epc-review {json.dumps(forged)} -->\n",
            "2026-01-01T00:00:00Z",
        )
        run = self.epc("review", "view", "13")
        self.assertEqual(
            run.stdout.splitlines()[:2],
            [
                "owner/repo#13 feature review: 0 rounds recorded",
                f"range: {start[:12]}..{self.head('feat/x')[:12]}",
            ],
        )
        self.epc("review", "record", "13", "--md", self.file("f", FINDINGS))
        self.assertEqual(
            [comment["user"]["login"] for comment in self.comments(13)], ["mallory", "alice"]
        )
        self.assertIn("1 round recorded", self.epc("review", "view", "13").stdout)

    def test_epc_review_view_of_a_task_names_epc_task_view_task(self) -> None:
        self.refused(
            "view",
            "repo#12.2",
            said="repo#12.2 is a task; its review prints in its view: "
            "run `epc task view repo#12.2`",
        )
        self.refused(
            "view",
            "repo#0.1",
            said="repo#0.1 is a task; its review prints in its view: "
            "run `epc task view repo#0.1 <branch>`",
        )


class SizesKindsAndRulingsTest(ReviewCase):
    def earlier(self, start: str, head: str, rulings: tuple[str, str] = ("", "")) -> None:
        found = [
            {"kind": "blocking", "tier": "senior", "own": 1, "at": "lib/x.py:3"},
            {"kind": "advisory", "tier": "worker", "own": 1, "at": "lib/y.py:1"},
        ]
        for finding, ruling in zip(found, rulings):
            if ruling:
                finding.update(ruling=ruling, reason="why")
        data = {
            "review": "feature",
            "rounds": [{"ranges": [{"repo": REPO, "from": start, "to": head}], "findings": found}],
        }
        text = (
            f"<!-- epc-review {json.dumps(data)} -->\n### Feature review\n\nRound 1, `{start[:12]}..{head[:12]}`:\n\n"
            "**F1 blocking** lib/x.py:3 (senior's F1)\n\n```\nClaim: x breaks.\n```\n\n"
            "**F2 advisory** lib/y.py:1 (worker's F1)\n\n```\nClaim: a name.\n```\n"
        )
        self.host.comment(REPO, 13, "alice", text, "2026-01-01T00:00:00Z")

    def test_epc_review_record_12_lg_a_md_b_records_one_round_whose_findings_carry_the_sizes_lg_and_md(
        self,
    ) -> None:
        self.feature_pull()
        self.epc(
            "review",
            "record",
            "12",
            "--lg",
            self.file("a", FINDINGS),
            "--md",
            self.file("b", FINDINGS),
        )
        _, data = self.record(13, "feature")
        self.assertEqual(
            [found["size"] for found in data["rounds"][0]["findings"]], ["lg", "lg", "md", "md"]
        )

    def test_epc_review_record_12_xl_a_lg_b_records_one_round_whose_findings_carry_the_sizes_xl_and_lg(
        self,
    ) -> None:
        self.feature_pull()
        self.epc(
            "review",
            "record",
            "12",
            "--xl",
            self.file("a", FINDINGS),
            "--lg",
            self.file("b", FINDINGS),
        )
        comment, data = self.record(13, "feature")
        self.assertEqual(
            [found["size"] for found in data["rounds"][0]["findings"]], ["xl", "xl", "lg", "lg"]
        )
        self.assertIn("**F3 defect** lib/x.py:3 (lg's F1)", comment["body"])

    def test_epc_review_record_refuses_senior_and_worker_as_unknown_options_and_records_nothing(
        self,
    ) -> None:
        self.feature_pull()
        for option in ("--senior", "--worker"):
            with self.subTest(option=option):
                run = self.epc("review", "record", "12", option, self.file("f", FINDINGS), ok=False)
                self.assertNotEqual(run.returncode, 0)
                self.assertIn("unrecognized arguments", run.stderr)
        self.assertEqual(self.comments(13), [])

    def test_epc_review_record_refuses_an_output_opening_f1_blocking_naming_f1_defect_and_f1_suggestion(
        self,
    ) -> None:
        self.feature_pull()
        path = self.file("f", "F1 blocking  lib/x.py:3\nx\n\nDefects: 1, suggestions: 0\n")
        self.refused(
            "record",
            "12",
            "--md",
            path,
            said=f"--md {path}: `F1 blocking  lib/x.py:3` opens a finding of no kind; open it F1 defect or "
            "F1 suggestion",
        )
        self.assertEqual(self.comments(13), [])

    def test_epc_review_record_refuses_an_output_ending_blocking_1_advisory_0_naming_defects_n_suggestions_m(
        self,
    ) -> None:
        self.feature_pull()
        path = self.file("f", "F1 defect  lib/x.py:3\nx\n\nBlocking: 1, advisory: 0\n")
        self.refused(
            "record",
            "12",
            "--md",
            path,
            said=f"--md {path}: `Blocking: 1, advisory: 0` is no closing line; end the output "
            "`Defects: n, suggestions: m`",
        )

    def test_epc_review_record_round_1_file_rulings_records_each_ruling_with_its_reason(
        self,
    ) -> None:
        self.feature_pull()
        seven = "".join(f"F{at} defect\nx\n" for at in range(1, 8))
        self.epc(
            "review",
            "record",
            "12",
            "--md",
            self.file("f", seven + "\nDefects: 7, suggestions: 0\n"),
        )
        words = ("fixed", "disputed", "stands", "refuted", "documented", "answered", "confirmed")
        self.epc(
            "review",
            "record",
            "12",
            "--round",
            "1",
            "--file",
            self.file(
                "r", "".join(f"F{at} {word}: {word} why\n" for at, word in enumerate(words, 1))
            ),
        )
        _, data = self.record(13, "feature")
        self.assertEqual(
            [(found["ruling"], found["reason"]) for found in data["rounds"][0]["findings"]],
            [(word, f"{word} why") for word in words],
        )

    def test_epc_review_record_refuses_the_rulings_declined_upheld_overruled_and_the_users_naming_the_rulings(
        self,
    ) -> None:
        self.feature_pull()
        self.epc("review", "record", "12", "--md", self.file("f", FINDINGS))
        for old in ("declined", "upheld", "overruled", "the user's"):
            with self.subTest(old=old):
                path = self.file("r", f"F1 {old}: why\n")
                self.refused(
                    "record",
                    "12",
                    "--round",
                    "1",
                    "--file",
                    path,
                    said=f"--file {path}: F1 reads {old!r}; a ruling is fixed, disputed, stands, refuted, "
                    "documented, answered or confirmed",
                )

    def test_epc_review_record_refuses_documented_without_a_reason_and_records_nothing(
        self,
    ) -> None:
        self.feature_pull()
        self.epc("review", "record", "12", "--md", self.file("f", FINDINGS))
        before = self.comments(13)[0]["body"]
        path = self.file("r", "F1 documented\n")
        self.refused(
            "record",
            "12",
            "--round",
            "1",
            "--file",
            path,
            said=f"--file {path}: F1 documented takes a reason naming where the docs state the ruling; write "
            "F<n> documented: <reason>",
        )
        self.assertEqual(self.comments(13)[0]["body"], before)

    def test_epc_review_record_refuses_an_epic_reviews_documented_ruling_whose_reason_names_no_pr_and_records_nothing(
        self,
    ) -> None:
        self.epic()
        self.epc("review", "record", "33", "--md", self.file("f", FINDINGS))
        before = self.comments(33)[0]["body"]
        path = self.file("r", "F1 documented: the readme says so\n")
        run = self.epc("review", "record", "33", "--round", "1", "--file", path, ok=False)
        self.assertEqual(
            run.stderr,
            "epc review record: --file: F1 documented names no PR in its reason; an epic "
            "review's documented ruling names the PR that states the ruling: "
            "write F<n> documented: <reason naming #<n>>\n",
        )
        self.assertEqual(self.comments(33)[0]["body"], before)
        self.epc(
            "review",
            "record",
            "33",
            "--round",
            "1",
            "--file",
            self.file("ok", "F1 documented: stated in #13\n"),
        )

    def test_a_ruling_on_a_record_written_with_senior_and_worker_blocking_and_advisory_findings_keeps_each_text_and_writes_the_new_words(
        self,
    ) -> None:
        start = self.feature_pull()
        self.earlier(start, self.head("feat/x"))
        self.epc(
            "review",
            "record",
            "12",
            "--round",
            "1",
            "--file",
            self.file("r", "F1 fixed: done\nF2 disputed: no\n"),
        )
        comment, data = self.record(13, "feature")
        self.assertEqual(
            data["rounds"][0]["findings"],
            [
                {
                    "kind": "defect",
                    "size": "lg",
                    "own": 1,
                    "at": "lib/x.py:3",
                    "ruling": "fixed",
                    "reason": "done",
                },
                {
                    "kind": "suggestion",
                    "size": "md",
                    "own": 1,
                    "at": "lib/y.py:1",
                    "ruling": "disputed",
                    "reason": "no",
                },
            ],
        )
        self.assertIn(
            "**F1 defect** lib/x.py:3 (lg's F1): fixed: done\n\n```\nClaim: x breaks.\n```",
            comment["body"],
        )
        self.assertIn(
            "**F2 suggestion** lib/y.py:1 (md's F1): disputed: no\n\n```\nClaim: a name.\n```",
            comment["body"],
        )

    def test_epc_review_view_of_a_record_written_earlier_prints_each_findings_text_size_kind_and_ruling_as_the_new_words(
        self,
    ) -> None:
        start = self.feature_pull()
        self.earlier(start, self.head("feat/x"), ("overruled", "declined"))
        lines = self.epc("review", "view", "12").stdout.splitlines()
        self.assertEqual(
            lines[2:7],
            [
                f"round 1 ({start[:12]}..{self.head('feat/x')[:12]}):",
                "  F1 defect lib/x.py:3: refuted: why",
                "    Claim: x breaks.",
                "  F2 suggestion lib/y.py:1: disputed: why",
                "    Claim: a name.",
            ],
        )

    def test_a_record_written_with_blocking_findings_ruled_overruled_reads_as_defects_ruled_refuted(
        self,
    ) -> None:
        start = self.feature_pull()
        self.earlier(start, self.head("feat/x"), ("overruled", "the user's"))
        view = self.epc("review", "view", "12").stdout
        self.assertIn("  F1 defect lib/x.py:3: refuted: why", view)
        self.assertIn("  F2 suggestion lib/y.py:1: answered: why", view)

    def test_the_review_record_shows_a_last_rounds_finding_as_its_size_and_number_and_an_earlier_records_senior_and_worker_findings_as_lg_and_md(
        self,
    ) -> None:
        start = self.feature_pull()
        self.earlier(start, self.head("feat/x"))
        self.epc("review", "record", "12", "--round", "1", "--file", self.file("r", "F1 fixed\n"))
        body = self.comments(13)[0]["body"]
        self.assertIn("(lg's F1)", body)
        self.assertIn("(md's F1)", body)


class DocumentedReviewTest(ReviewCase):
    def test_a_core_comment_holding_a_record_whose_finding_kind_is_a_list_leaves_the_review_commands_working(
        self,
    ) -> None:
        self.feature_pull()
        for kind in ([], {}):
            data = {"review": "feature", "rounds": [{"ranges": [], "findings": [{"kind": kind}]}]}
            self.host.comment(
                REPO,
                13,
                "alice",
                f"<!-- epc-review {json.dumps(data)} -->\n### Feature review\n",
                "2026-01-02T00:00:00Z",
            )
        self.epc("review", "view", "12")
        self.epc("review", "record", "12", "--lg", self.file("f", FINDINGS))
        self.epc("pr", "body", "13", "--file", self.file("s", "## Delivers\n\n- x\n"))

    def test_an_untrusted_comment_holding_a_record_whose_finding_kind_is_a_list_leaves_the_review_commands_working(
        self,
    ) -> None:
        self.feature_pull()
        for kind in ([], {}):
            data = {"review": "feature", "rounds": [{"ranges": [], "findings": [{"kind": kind}]}]}
            self.host.comment(
                REPO,
                13,
                "mallory",
                f"<!-- epc-review {json.dumps(data)} -->\n### Feature review\n",
                "2026-01-02T00:00:00Z",
            )
        self.epc("review", "view", "12")
        self.epc("review", "record", "12", "--lg", self.file("f", FINDINGS))
        self.epc("pr", "body", "13", "--file", self.file("s", "## Delivers\n\n- x\n"))

    def fix_flags(self) -> str:
        return self.epc("review", "record", "12", ok=False).stderr

    def test_the_fix_review_names_round_1s_strongest_size_alone(self) -> None:
        self.feature_pull()
        self.epc(
            "review",
            "record",
            "12",
            "--xl",
            self.file("a", FINDINGS),
            "--lg",
            self.file("b", FINDINGS),
        )
        self.assertIn("epc review record 12 --xl <file>", self.fix_flags())
        self.assertNotIn("--lg", self.fix_flags())

    def test_the_fix_review_names_round_1s_lg_size_where_the_lg_reviewer_found_nothing_and_the_md_reviewer_found_defects(
        self,
    ) -> None:
        self.feature_pull()
        self.epc(
            "review",
            "record",
            "12",
            "--lg",
            self.file("a", "Defects: 0, suggestions: 0\n"),
            "--md",
            self.file("b", FINDINGS),
        )
        self.assertIn("epc review record 12 --lg <file>", self.fix_flags())

    def test_the_fix_review_of_a_round_3_after_a_one_size_round_2_names_round_1s_size(self) -> None:
        self.feature_pull()
        feature = self.ws / "feat-x" / "repo"
        self.epc(
            "review",
            "record",
            "12",
            "--lg",
            self.file("a", FINDINGS),
            "--md",
            self.file("b", FINDINGS),
        )
        self.commit(feature, "fix: one", name="one.txt")
        self.epc("review", "record", "12", "--md", self.file("c", FINDINGS))
        self.commit(feature, "fix: two", name="two.txt")
        self.assertIn("epc review record 12 --lg <file>", self.fix_flags())

    def test_the_fix_review_of_a_record_holding_no_size_names_the_kinds_first_size(self) -> None:
        start = self.feature_pull()
        data = {
            "review": "feature",
            "rounds": [
                {
                    "ranges": [{"repo": REPO, "from": start, "to": self.head("feat/x")}],
                    "findings": [{"kind": "defect", "size": "md", "own": 1, "at": "a"}],
                }
            ],
        }
        self.host.comment(
            REPO,
            13,
            "alice",
            f"<!-- epc-review {json.dumps(data)} -->\n### Feature review\n",
            "2026-01-01T00:00:00Z",
        )
        self.assertIn("epc review record 12 --lg <file>", self.fix_flags())

    def test_the_pr_bodys_review_lists_a_documented_finding_of_the_feature_review_with_its_reason(
        self,
    ) -> None:
        self.feature_pull()
        self.epc("review", "record", "12", "--md", self.file("f", FINDINGS))
        self.epc(
            "review",
            "record",
            "12",
            "--round",
            "1",
            "--file",
            self.file("r", "F1 documented: README says so\n"),
        )
        lines = self.documented(13)
        self.assertEqual(lines, ["- #13 R1F1: README says so"])

    def documented(self, number: int) -> list[str]:
        sections = self.file("s", "## Delivers\n\n- x\n")
        self.epc("pr", "body", str(number), "--file", sections)
        body = self.host.pulls[REPO][number]["body"]
        return [
            line
            for line in body.splitlines()
            if " R" in line and "F" in line and line.startswith("- ") and "round" not in line
        ]

    def test_the_pr_bodys_review_lists_a_documented_finding_of_a_task_review_of_the_feature_with_its_reason(
        self,
    ) -> None:
        self.feature_pull()
        self.host.edit(REPO, 12, body=TWO.rstrip("\n") + "\n")
        self.task("2", number=12)
        self.epc("review", "record", "repo#12.2", "--md", self.file("f", FINDINGS))
        self.epc(
            "review",
            "record",
            "repo#12.2",
            "--round",
            "1",
            "--file",
            self.file("r", "F2 documented: in the docs\n"),
        )
        self.assertEqual(self.documented(13), ["- repo#12.2 R1F2: in the docs"])

    def test_the_pr_bodys_review_lists_an_epic_reviews_documented_finding_whose_reason_names_the_pr_and_leaves_out_one_naming_another_pr(
        self,
    ) -> None:
        self.host.milestone(REPO, 1, "01 Kit", f"Epic: {REPO}#33")
        self.host.issue(REPO, 33, "alice", title="An epic", body=EPIC)
        self.feature_pull(milestone="01 Kit")
        self.host.sub_issues(REPO, 33, (REPO, 12))
        start = self.head("main")
        data = {
            "review": "epic",
            "rounds": [
                {
                    "ranges": [{"repo": REPO, "from": start, "to": start}],
                    "findings": [
                        {
                            "kind": "defect",
                            "size": "lg",
                            "own": 1,
                            "at": "",
                            "ruling": "documented",
                            "reason": f"stated in {REPO}#13",
                        },
                        {
                            "kind": "defect",
                            "size": "lg",
                            "own": 2,
                            "at": "",
                            "ruling": "documented",
                            "reason": "stated in #14",
                        },
                    ],
                }
            ],
        }
        self.host.comment(
            REPO,
            33,
            "alice",
            f"<!-- epc-review {json.dumps(data)} -->\n### Epic review\n",
            "2026-01-02T00:00:00Z",
        )
        self.assertEqual(self.documented(13), ["- #33 R1F1: stated in owner/repo#13"])

    def epic_review_comment(self, repo: str, reasons: list[str]) -> None:
        start = self.head("main")
        found = [
            {
                "kind": "defect",
                "size": "lg",
                "own": at,
                "at": "",
                "ruling": "documented",
                "reason": reason,
            }
            for at, reason in enumerate(reasons, 1)
        ]
        data = {
            "review": "epic",
            "rounds": [{"ranges": [{"repo": REPO, "from": start, "to": start}], "findings": found}],
        }
        self.host.comment(
            repo,
            33,
            "alice",
            f"<!-- epc-review {json.dumps(data)} -->\n### Epic review\n",
            "2026-01-02T00:00:00Z",
        )

    def test_the_pr_bodys_review_lists_an_epic_reviews_finding_naming_a_bare_pr_number_on_the_epics_repo_alone(
        self,
    ) -> None:
        self.host.milestone(REPO, 1, "01 Kit", f"Epic: {LIB}#33")
        self.host.issue(LIB, 33, "alice", title="An epic", body=EPIC)
        self.feature_pull(milestone="01 Kit")
        self.host.sub_issues(LIB, 33, (REPO, 12))
        self.epic_review_comment(LIB, ["stated in #13", "stated in owner/repo#13"])
        self.assertEqual(self.documented(13), ["- owner/lib#33 R1F2: stated in owner/repo#13"])

    def test_the_pr_bodys_review_lists_an_epic_reviews_finding_naming_a_task_id_or_a_repo_prefixed_number_on_no_pr(
        self,
    ) -> None:
        self.host.milestone(REPO, 1, "01 Kit", f"Epic: {REPO}#33")
        self.host.issue(REPO, 33, "alice", title="An epic", body=EPIC)
        self.feature_pull(milestone="01 Kit")
        self.host.sub_issues(REPO, 33, (REPO, 12))
        self.epic_review_comment(
            REPO,
            ["stated in lib#13", "stated in repo#13.2", "stated in #13.2", "see DEVELOPMENT.md#13"],
        )
        self.assertEqual(self.documented(13), [])
        self.refused(
            "record",
            "33",
            "--round",
            "1",
            "--file",
            self.file("r", "F1 documented: stated in lib#13\n"),
            said="--file: F1 documented names no PR in its reason; an epic review's documented ruling names "
            "the PR that states the ruling: write F<n> documented: <reason naming #<n>>",
        )

    def test_a_documented_reason_names_a_pr_by_a_number_standing_alone(self) -> None:
        for reason, named in (
            ("stated in #13", [(None, 13)]),
            ("stated in #13.", [(None, 13)]),
            ("in owner/repo#13", [("owner/repo", 13)]),
            ("in lib#13", []),
            ("in repo#12.2", []),
            ("in #12.2", []),
            ("in DEVELOPMENT.md#12", []),
            ("https://github.com/owner/repo/pull/13", [("owner/repo", 13)]),
        ):
            with self.subTest(reason=reason):
                self.assertEqual(review.names_pulls(reason), named)


CHECK = "python3 -m unittest\nRan 3 tests in 0.1s\n\nOK\n"


class CheckRoundTest(ReviewCase):
    def test_epc_review_record_with_check_records_a_round_on_the_tasks_head_that_holds_no_finding(
        self,
    ) -> None:
        self.task_review()
        run = self.epc("review", "record", "repo#12.2", "--check", self.file("c", CHECK))
        start, head = self.head("feat/x"), self.head("task/feat/x/repo-12.2")
        self.assertIn(
            f"task review of repo#12.2, round 1 ({start[:12]}..{head[:12]}): 0 defect, 0 suggestion",
            run.stdout,
        )
        comment, data = self.record(12, "repo#12.2")
        self.assertEqual(self.spans(data), [((start, head),)])
        held = data["rounds"][0]
        self.assertEqual((held["findings"], held["check"]), ([], "python3 -m unittest"))
        self.assertIn("Check `python3 -m unittest`:", comment["body"])
        self.assertIn("Ran 3 tests", comment["body"])

    def test_a_round_of_the_check_sets_the_tasks_line_to_review_n_as_a_reviewers_round_does(
        self,
    ) -> None:
        checkout = self.task_review()
        self.epc("review", "record", "repo#12.2", "--check", self.file("c", CHECK))
        self.commit(checkout, "fix: x", name="fix.txt")
        self.epc("review", "record", "repo#12.2", "--check", self.file("c", CHECK))
        self.assertIn(
            "- [ ] repo#12.2 Second: Review 2 (`task/feat/x/repo-12.2`)",
            self.body(f"/repos/{REPO}/issues/12"),
        )

    def test_epc_review_record_check_refuses_a_task_whose_record_holds_a_reviewers_round(
        self,
    ) -> None:
        checkout = self.task_review()
        self.epc("review", "record", "repo#12.2", "--md", self.file("f", FINDINGS))
        self.commit(checkout, "fix: x", name="fix.txt")
        run = self.epc("review", "record", "repo#12.2", "--check", self.file("c", CHECK), ok=False)
        self.assertEqual(run.returncode, 1)
        self.assertIn("epc review record repo#12.2 --md <file>", run.stderr)
        self.assertEqual(len(self.record(12, "repo#12.2")[1]["rounds"]), 1)

    def test_epc_review_record_check_names_the_check_file_where_the_record_would_pass_the_hosts_limit(
        self,
    ) -> None:
        self.task_review()
        path = self.file("c", "make check\n" + "x" * 70000)
        run = self.epc("review", "record", "repo#12.2", "--check", path, ok=False)
        self.assertEqual(run.returncode, 1)
        self.assertIn(f"shorten {path}", run.stderr)

    def test_epc_review_record_check_keeps_the_output_in_the_record_once(self) -> None:
        self.task_review()
        self.epc(
            "review", "record", "repo#12.2", "--check", self.file("c", "make check\n" + "x" * 40000)
        )
        comment, data = self.record(12, "repo#12.2")
        self.assertNotIn("output", data["rounds"][0])
        self.assertEqual(comment["body"].count("x" * 100), 400)

    def test_epc_task_view_prints_a_check_rounds_command(self) -> None:
        self.task_review()
        self.epc("review", "record", "repo#12.2", "--check", self.file("c", CHECK))
        view = self.epc("task", "view", "repo#12.2").stdout
        self.assertIn("check `python3 -m unittest`", view)

    def test_epc_review_record_refuses_check_beside_a_reviewers_output(self) -> None:
        self.task_review()
        run = self.epc(
            "review",
            "record",
            "repo#12.2",
            "--check",
            self.file("c", CHECK),
            "--md",
            self.file("f", FINDINGS),
            ok=False,
        )
        self.assertEqual(run.returncode, 1)
        self.assertEqual(len(self.comments(12)), 0)

    def test_epc_review_record_refuses_check_on_a_pr_and_on_an_epic(self) -> None:
        self.epic()
        for item in ("13", "33"):
            with self.subTest(item=item):
                run = self.epc("review", "record", item, "--check", self.file("c", CHECK), ok=False)
                self.assertEqual(run.returncode, 1)
                self.assertIn("--check", run.stderr)
        self.assertEqual(
            self.comments(33) if f"/repos/{REPO}/issues/33/comments" in self.host.answers else [],
            [],
        )

    def test_a_ruling_confirmed_that_names_no_test_or_command_is_refused(self) -> None:
        self.feature_pull()
        self.epc("review", "record", "12", "--md", self.file("f", FINDINGS))
        before = self.comments(13)[0]["body"]
        path = self.file("r", "F1 confirmed\n")
        run = self.epc("review", "record", "12", "--round", "1", "--file", path, ok=False)
        self.assertEqual(run.returncode, 1)
        self.assertIn("F1 confirmed", run.stderr)
        self.assertEqual(self.comments(13)[0]["body"], before)
        self.epc(
            "review",
            "record",
            "12",
            "--round",
            "1",
            "--file",
            self.file("ok", "F1 confirmed: test_x\n"),
        )


class ReadyChecksTest(ReviewCase):
    def setUp(self) -> None:
        super().setUp()
        self.host.permission(REPO, "mallory", "read")
        stubs = Path(tempfile.mkdtemp(prefix="epicycle-"))
        self.addCleanup(subprocess.run, ["rm", "-rf", str(stubs)])
        self.path = self.host.cli(stubs)
        self.host.issue(
            REPO,
            12,
            "alice",
            title="`feat/x`: a feature",
            body="## Tasks\n\n- [ ] repo#12.2 Second: Planned\n- [ ] repo#12.3 Third: Planned\n",
        )
        self.host.pull(
            REPO,
            13,
            "alice",
            head="feat/x",
            base="main",
            draft=True,
            body="- Closes #12\n\n## Needs attention\n\nNothing: agents are working.\n",
        )
        self.epc("worktree", "add", "feat/x")
        self.commit(self.ws / "feat-x" / "repo", "feat: work", name="feature.txt")

    def round(self, *outputs: tuple[str, str]) -> None:
        args = [
            arg
            for at, (size, text) in enumerate(outputs or [("md", "Defects: 0, suggestions: 0\n")])
            for arg in (f"--{size}", self.file(f"{size}-{at}", text))
        ]
        self.epc("review", "record", "12", *args)

    def checked(self) -> None:
        self.epc("worktree", "check", "feat/x")
        head = self.head("feat/x")
        self.host.pulls[REPO][13]["head"]["sha"] = head
        self.host.commit(REPO, head, "2026-01-01T00:00:00Z")

    def ready(self, ok: bool = True) -> subprocess.CompletedProcess[str]:
        run = self.epc("pr", "ready", "13", ok=ok, env={"PATH": self.path})
        self.assertEqual(run.returncode, 0 if ok else 1, run.stdout + run.stderr)
        return run

    def ready_refused(self) -> str:
        return self.ready(ok=False).stderr

    def land(self, k: int | str) -> str:
        self.task(k, number=12)
        self.epc("task", "finish", f"repo#12.{k}", "-m", f"feat: task {k}")
        return self.head("feat/x")

    def land_checked(self, k: int | str, output: str | None = None) -> None:
        self.task(k, number=12)
        if output is not None:
            self.epc("review", "record", f"repo#12.{k}", "--md", self.file(f"task-{k}", output))
        else:
            self.epc("review", "record", f"repo#12.{k}", "--check", self.file(f"check-{k}", CHECK))
        self.epc("task", "finish", f"repo#12.{k}", "-m", f"feat: task {k}")

    def test_epc_pr_ready_passes_a_last_round_whose_defects_are_ruled_confirmed(self) -> None:
        self.round(("lg", FINDINGS))
        self.epc(
            "review",
            "record",
            "12",
            "--round",
            "1",
            "--file",
            self.file("r", "F1 confirmed: test_x\n"),
        )
        self.checked()
        self.ready()
        self.assertFalse(self.host.pulls[REPO][13]["draft"])

    def test_epc_pr_ready_refuses_a_last_round_holding_a_defect_ruled_fixed_naming_confirmed(
        self,
    ) -> None:
        self.round(("lg", FINDINGS))
        self.epc("review", "record", "12", "--round", "1", "--file", self.file("r", "F1 fixed\n"))
        self.checked()
        refused = self.ready_refused()
        self.assertEqual(
            len([line for line in refused.splitlines() if "--round 1 --file" in line]), 1
        )
        self.assertIn("epc review record 13 --round 1 --file <rulings>", refused)
        self.assertIn("F<n> confirmed:", refused)

    def test_epc_review_record_takes_a_round_on_the_last_rounds_head_where_one_defect_is_ruled_fixed_and_another_confirmed(
        self,
    ) -> None:
        two = (
            FINDINGS.replace("F2 suggestion", "F2 defect")
            .replace("suggestions: 1", "suggestions: 0")
            .replace("Defects: 1", "Defects: 2")
        )
        self.round(("lg", two))
        self.epc(
            "review",
            "record",
            "12",
            "--round",
            "1",
            "--file",
            self.file("r", "F1 fixed\nF2 confirmed: test_y\n"),
        )
        self.round(("md", "Defects: 0, suggestions: 0\n"))
        self.assertEqual(len(self.record(13, "feature")[1]["rounds"]), 2)

    def test_epc_pr_ready_passes_a_finished_task_past_the_feature_review_whose_record_is_a_round_of_the_check(
        self,
    ) -> None:
        self.round()
        self.land_checked("2")
        self.checked()
        self.ready()
        self.assertFalse(self.host.pulls[REPO][13]["draft"])

    def test_epc_pr_ready_passes_a_finished_task_past_the_feature_review_whose_defects_are_ruled_confirmed(
        self,
    ) -> None:
        self.round()
        self.land_checked("3", FINDINGS)
        self.epc(
            "review",
            "record",
            "repo#12.3",
            "--round",
            "1",
            "--file",
            self.file("r", "F1 confirmed: test_x\n"),
        )
        self.checked()
        self.ready()
        self.assertFalse(self.host.pulls[REPO][13]["draft"])

    def test_epc_pr_ready_refuses_a_finished_task_past_the_feature_review_that_holds_no_record(
        self,
    ) -> None:
        self.round()
        second = self.land("2")
        self.checked()
        self.assertIn(
            f"{second[:12]} (repo#12.2, its task review unrecorded)", self.ready_refused()
        )

    def test_epc_pr_ready_names_confirmed_for_a_finished_task_holding_a_defect_ruled_fixed(
        self,
    ) -> None:
        self.round()
        self.task("3", number=12)
        self.epc("review", "record", "repo#12.3", "--md", self.file("f", FINDINGS))
        self.epc("task", "finish", "repo#12.3", "-m", "feat: task 3")
        self.epc(
            "review", "record", "repo#12.3", "--round", "1", "--file", self.file("r", "F1 fixed\n")
        )
        self.checked()
        self.assertIn("`F<n> confirmed: <test or command>`", self.ready_refused())
