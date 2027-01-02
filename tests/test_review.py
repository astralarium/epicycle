"""epc review record and epc review view: a review's rounds in one marked comment on an item."""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import shlex
import subprocess
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from typing import cast
from unittest import mock

from cases import EPIC
from cases import FEATURE
from cases import RECORD
from cases import TASKS
from cases import HostCase
from cases import ReviewCase
from hoststub import HOOKLESS
from hoststub import METHODS
from hoststub import NAME
from hoststub import land
from hoststub import orchestrator
from kit import ENV
from kit import FINDINGS
from kit import LIB
from kit import REPO
from kit import git
from kit import overtaken

from epicycle import config
from epicycle import launcher
from epicycle import privacy
from epicycle import provider
from epicycle import review
from epicycle.git import has_commit
from epicycle.git import merge_tree

FORM = "`<n>. defect <place> <text>` or `<n>. suggestion <place> <text>`"
TWO = "## Tasks\n\n- [ ] `#12.1` First: Planned\n- [ ] `#12.2` Second: Planned\n"


class FindingsTest(unittest.TestCase):
    def path(self, text: str) -> str:
        scratch = tempfile.TemporaryDirectory(prefix="epicycle-")
        self.addCleanup(scratch.cleanup)
        path = Path(scratch.name) / "output"
        path.write_text(text)
        return str(path)

    def test_findings_refuses_an_output_whose_counts_or_numbers_do_not_hold(self) -> None:
        for name, text, parts in (
            ("an indented opener", "  1. defect a.py:1\nDefects: 1, suggestions: 0\n", ("1", "0")),
            (
                "an opener in a fence",
                "1. defect a.py:1\n```\n2. defect b.py:1\n```\nDefects: 2, suggestions: 0\n",
                ("2", "1"),
            ),
            (
                "an opener in another form",
                "1. defect a.py:1\n**F2 defect** b.py:1\nDefects: 2, suggestions: 0\n",
                ("2", "1"),
            ),
            (
                "a wrong number",
                "1. defect a.py:1\nx\n3. suggestion b.py:1\nDefects: 1, suggestions: 1\n",
                ("line 3 `3. suggestion b.py:1`", "2"),
            ),
            (
                "wrong counts",
                "1. defect a.py:1\nDefects: 1, suggestions: 2\n",
                ("1 defect and 2 suggestion", "1 and 0"),
            ),
            (
                "a finding below the counts",
                "1. defect a.py:1\nDefects: 2, suggestions: 0\n2. defect b.py:1\n",
                ("2 defect", "above that line"),
            ),
            ("no counts", "1. defect a.py:1\nx\n", ("`Defects: n, suggestions: m`",)),
            (
                "counts in a fence",
                "```\n" + FINDINGS + "```\n",
                ("`Defects: n, suggestions: m`", "outside a fence"),
            ),
        ):
            with self.subTest(name):
                path = self.path(text)
                with self.assertRaises(review.Failure) as raised:
                    review.findings("md", path)
                for part in (f"--md {path}", FORM, *parts):
                    self.assertIn(part, str(raised.exception))

    def test_findings_text_keeps_its_lists_and_code_blocks_without_the_items_indentation(
        self,
    ) -> None:
        text = (
            "1. defect lib/x.py:3 Claim: x breaks.\n\n"
            "   Two cases:\n   1. first\n      a. nested\n"
            "1. at the margin\n\n```\n2. defect quoted\n```\n"
            "2. suggestion lib/y.py:1\n```\n    indented\n```\n\n"
            "Defects: 1, suggestions: 1\n"
        )
        self.assertEqual(
            [f["text"] for f in review.findings("md", self.path(text))],
            [
                "Two cases:\n1. first\n   a. nested\n"
                "1. at the margin\n\n```\n2. defect quoted\n```",
                "```\n indented\n```",
            ],
        )

    def test_a_numbered_line_or_verdict_is_text_not_a_finding(self) -> None:
        for text, held in (
            (
                "1. defect lib/x.py:3\nClaim: x breaks.\n1. Then it recurs in y.\n\n"
                "Defects: 1, suggestions: 0\n",
                ["Claim: x breaks.\n1. Then it recurs in y."],
            ),
            (
                "1. Verified lib/x.py:3.\n2. Ran lib/x.py:3 by hand.\n3. Task #12\n"
                "4. Defect 1 is fixed.\n1. defect\nx\nDefects: 1, suggestions: 0\n",
                ["x"],
            ),
            ("1. fixed: lib/x.py:3 now refuses.\nDefects: 0, suggestions: 0\n", []),
            ("1. fixed\n2. fixed\nDefects: 0, suggestions: 0\n", []),
        ):
            with self.subTest(text=text):
                found = review.findings("md", self.path(text))
                self.assertEqual([finding["text"] for finding in found], held)

    def test_rulings_refuses_a_line_in_another_form_or_without_its_reason(self) -> None:
        for text, parts in (
            ("F1 fixed\n", ("line 1 `F1 fixed`", "`<n>. <ruling>[: <reason>]`")),
            ("1. fixed\nF2 refuted: no\n", ("line 2 `F2 refuted: no`",)),
            ("1. refuted\n", ("line 1", "`1. refuted: <reason>`")),
            ("1. answered\n", ("line 1", "`1. answered: <user's answer>`")),
            ("1. confirmed\n", ("line 1", "`1. confirmed: <test or command>`")),
            ("1. fixed\n1. refuted: no\n", ("line 2", "finding 1")),
        ):
            with self.subTest(text=text):
                path = self.path(text)
                with self.assertRaises(review.Failure) as raised:
                    review.rulings([path])
                for part in (f"--file {path}", *parts):
                    self.assertIn(part, str(raised.exception))

    def test_the_fix_review_names_round_1s_size_alone(self) -> None:
        for rounds, named in (
            ([{"size": "xl"}], "--commit <sha> --xl <file>"),
            ([{"size": "lg"}, {"size": "md"}], "--commit <sha> --lg <file>"),
        ):
            with self.subTest(rounds=rounds):
                self.assertEqual(review.flags("feature", rounds), named)
        with self.subTest("an xl fix review and a whole feature review"):
            named = "--commit <sha> --xl <file> --lg <file>"
            self.assertEqual(review.flags("feature", needed={"xl", "lg", "md"}), named)


class ClosingWordsTest(unittest.TestCase):
    def test_closing_words_are_those_github_reads_ahead_of_an_issue(self) -> None:
        words = "close closes closed fix fixes fixed resolve resolves resolved".split()
        url = "https://github.com/owner/repo/issues/4"
        cases = [(f"It {word} #2.", [f"{word} #2"]) for word in words] + [
            ("Fixes: #2.1", ["Fixes: #2.1"]),
            ("RESOLVES owner/repo#2, closes " + url, ["RESOLVES owner/repo#2", f"closes {url}"]),
            ("It fixes GH-2.", ["fixes GH-2"]),
            ("closes\n#2", ["closes #2"]),
            ("After #2.1, fixing #3; a prefix #4.", []),
            ("fixes `x` #2", []),
            # Code counts too.
            ("`fixes #2` and ``closes #3``", ["fixes #2", "closes #3"]),
            ("```\nfixes #2\n```", ["fixes #2"]),
        ]
        for text, found in cases:
            with self.subTest(text=text):
                self.assertEqual(review.closing_words(text), found)


class TaskGapTest(unittest.TestCase):
    def test_a_task_passes_with_no_open_finding_and_the_change_its_last_round_holds(self) -> None:
        ruling = "epc review record repo#1.2 --round 1 --file <rulings>"
        again = "epc review record repo#1.2 --commit <sha> --md <file>"

        def held(change: str | None, *found: tuple[str, str | None]) -> dict[str, Any]:
            findings = [{"kind": kind, "ruling": ruled} for kind, ruled in found]
            return {"findings": findings, **({} if change is None else {"change": change})}

        unruled, fixed = ("defect", None), ("defect", "fixed")
        passed, suggested = ("defect", "refuted"), ("suggestion", "fixed")
        for name, rounds, commands in (
            ("clean, unchanged", [held("a")], None),
            ("ruled, unchanged", [held("a", passed, suggested)], None),
            ("clean, changed", [held("b")], (again,)),
            ("ruled, changed", [held("b", passed)], (again, ruling)),
            ("a suggestion, changed", [held("b", suggested)], (again, ruling)),
            ("no change stored", [held(None, passed)], (again, ruling)),
            ("unruled", [held("a", unruled)], (ruling,)),
            ("a suggestion unruled", [held("a", ("suggestion", None))], (ruling,)),
            ("one of two unruled", [held("a", fixed, unruled)], (ruling,)),
            ("ruled fixed", [held("a", fixed)], (again, ruling)),
            ("an earlier round's defect", [held("b", unruled), held("a")], None),
            ("an earlier round's change", [held("a"), held("b")], (again,)),
            ("an earlier round's finding", [held("b", passed), held("b")], (again, ruling)),
        ):
            with self.subTest(name):
                gap = review.task_gap("repo#1.2", rounds, "a", again)
                self.assertEqual(gap is None, commands is None)
                named = re.findall("run `(.*?)`", gap.fix) if gap else []
                self.assertEqual(tuple(named), commands or ())
                if name in ("unruled", "ruled fixed"):
                    assert gap
                    self.assertIn(review.RULING_FORM, gap.fix)
                    for ruling_word in review.RULINGS[name == "ruled fixed" :]:
                        self.assertIn(ruling_word, gap.fix)
        # A finished task takes no fix review.
        finished = review.task_gap("repo#1.2", [held("a", unruled)], "a")
        assert finished
        self.assertNotIn("`fixed`", finished.fix)
        self.assertIn(ruling, finished.fix)
        # A suggestion ruled fixed needs none.
        finished = review.task_gap("repo#1.2", [held("a", ("suggestion", None))], "a")
        self.assertIn("`fixed`", finished.fix if finished else "")
        finished = review.task_gap("repo#1.2", [held("b")], "a")
        self.assertEqual(finished and finished.fix, "")


class PrCheckTest(unittest.TestCase):
    def test_the_hosts_checks_let_a_pr_be_ready_unless_none_started_or_none_succeeded(self) -> None:
        host = provider.GitHub()

        def check(word: str) -> provider.Check:
            status = word if word == "in_progress" else "completed"
            return host.check_run({"status": status, "conclusion": word})

        def workflow(suite: int, status: str, conclusion: str | None = None) -> dict[str, Any]:
            return {
                "name": "tests",
                "check_suite_id": suite,
                "status": status,
                "conclusion": conclusion,
                "updated_at": "2026-01-01T00:00:00Z",
                "workflow_id": 7,
                "event": "pull_request",
                "head_branch": "feat/x",
                "run_number": suite,
            }

        def head(results: list[str], *workflows: dict[str, Any]) -> provider.Checks:
            """The counted checks of a head with a check of each result, all in suite 1."""
            runs = tuple(
                replace(check(r), name=f"check {n}", suite=1) for n, r in enumerate(results)
            )
            listed = tuple(map(host.workflow_check, workflows))
            runs += provider.unreported(runs, listed, host.workflow_runs(list(workflows)))
            found = (
                provider.ran("1" * 40, runs)
                if runs
                else provider.Checks("1" * 40, (), "passed", ("ci.yml",), "")
            )
            return replace(found, counted=True)

        def bare(verdict: str) -> provider.Checks:
            return provider.Checks("1" * 40, (), verdict, ("ci.yml",), "", counted=True)

        passed = head(["success"])
        done = workflow(1, "completed", "success")
        failed = workflow(2, "completed", "startup_failure")
        cases: dict[str, tuple[bool, provider.Checks | None, bool]] = {
            "a local pass": (True, head(["in_progress"]), True),
            "a local pass alone": (True, None, True),
            "a feature without a PR": (False, None, False),
            "checks that do not count": (False, replace(passed, counted=False), False),
            "workflow runs that the host refuses": (False, replace(passed, unread="no"), False),
            "a running check": (False, head(["success", "in_progress"]), True),
            "no check so far": (False, bare("pending"), True),
            "no check": (False, bare("passed"), False),
            "skipped and neutral checks": (False, head(["skipped", "neutral"]), False),
            "a skipped and a passed check": (False, head(["skipped", "success"]), True),
            "a passed check of a finished workflow": (False, head(["success"], done), True),
            "a workflow in progress": (
                False,
                head(["success"], done, workflow(2, "queued")),
                True,
            ),
            "a failed check": (False, head(["success", "failure"]), True),
            "a conflict": (False, bare("conflicting"), True),
        }
        for name, (local, checks, result) in cases.items():
            with self.subTest(name):
                self.assertIs(review.full_check(local, checks), result)
        # items.gates refuses a failed verdict, naming each failed run.
        for name, workflows, verdict in (
            ("a failed workflow without a check", (done, failed), "failed"),
            (
                "one that a later run replaced",
                (failed, workflow(3, "completed", "success")),
                "passed",
            ),
        ):
            with self.subTest(name):
                found = head(["success"], *workflows)
                self.assertEqual(found.verdict, verdict)
                self.assertEqual("tests startup_failure" in found.described(), verdict == "failed")


class ChangeTest(HostCase):
    def setUp(self) -> None:
        super().setUp()
        self.workspace("repo")
        self.primary = self.ws / "main" / "repo"
        self.lines = [f"line {at}" for at in range(20)]
        self.start = self.made(self.lines, "main")

    def made(self, lines: list[str], on: str) -> str:
        """A commit on the commit on, its files holding lines."""
        git("checkout", "-q", "--detach", on, cwd=self.primary)
        for name in ("f-é.txt", "g.md"):
            (self.primary / name).write_text("\n".join(lines) + "\n")
        git("add", ".", cwd=self.primary)
        git("commit", "-qm", "chore: f", cwd=self.primary)
        return git("rev-parse", "HEAD", cwd=self.primary)

    def made_id(self, lines: list[str], on: str) -> str:
        return review.commit_change(self.primary, self.made(lines, on))

    def test_a_changes_id_counts_each_lines_content_whitespace_and_place(self) -> None:
        def added(text: str, at: int) -> str:
            return self.made_id([*self.lines[:at], text, *self.lines[at:]], self.start)

        ids = [added("new", 10), added("  new", 10), added("other", 10), added("new", 3)]
        self.assertEqual(len(set(ids)), 4)

    def test_a_changes_id_holds_on_a_base_that_moved_away_from_its_lines(self) -> None:
        moved = ["first", *self.lines]
        base = self.made(moved, self.start)
        self.assertEqual(
            self.made_id([*self.lines[:10], "new", *self.lines[10:]], self.start),
            self.made_id([*moved[:11], "new", *moved[11:]], base),
        )

    def test_a_changes_id_is_the_same_under_each_git_config(self) -> None:
        block = ["@d", "def c():", "    x"]
        (self.primary / ".git" / "info" / "attributes").write_text("*.md diff=text\n")
        base = self.made([*"ABCABBA", *self.lines, "", *block], self.start)
        commit = self.made(
            [*"CBABAC", *self.lines, "", "@d", "def b():", "    x", "", *block], base
        )
        plain = review.commit_change(self.primary, commit)
        attributes = self.ws / "attributes"
        attributes.write_text("*.txt -diff\n")
        for name, value in (
            ("core.quotePath", "false"),
            ("core.attributesFile", str(attributes)),
            ("diff.suppressBlankEmpty", "true"),
            ("diff.indentHeuristic", "false"),
            ("diff.text.algorithm", "histogram"),
        ):
            with self.subTest(name):
                git("config", name, value, cwd=self.primary)
                found = review.commit_change(self.primary, commit)
                git("config", "--unset", name, cwd=self.primary)
                self.assertEqual(found, plain)

    def test_a_changes_id_leaves_out_the_primarys_attributes_and_diff_environment(self) -> None:
        commit = self.made([*self.lines[:10], "new", *self.lines[10:]], self.start)
        plain = review.commit_change(self.primary, commit)
        (self.primary / ".gitattributes").write_text("*.txt -diff\n")
        with mock.patch.dict(os.environ, {"GIT_DIFF_OPTS": "-u0"}):
            self.assertEqual(review.commit_change(self.primary, commit), plain)


class RecordLimitTest(unittest.TestCase):
    def test_a_record_past_the_limit_cuts_its_oldest_round_to_places_and_rulings(self) -> None:
        held = review.Review(cast("Any", None), cast("Any", None), "feature", "13")
        said = "Claim: " + "x" * 700
        rounds: list[dict[str, Any]] = []
        for number in range(1, 6):
            findings = [
                {
                    "kind": "defect",
                    "size": "md",
                    "own": at,
                    "at": f"lib/r{number}.py:{at} {said}",
                    "text": f"Evidence: {at}.",
                }
                for at in range(1, 11)
            ]
            for past in rounds:
                for finding in past["findings"]:
                    for name in ("size", "own", "text"):
                        finding.pop(name, None)
                    finding.update(ruling="fixed", reason="")
            span = {"repo": "owner/repo", "from": "a" * 40, "to": "b" * 40}
            rounds.append({"ranges": [span], "findings": findings})
            text = review.rendered(held, rounds)
            found = review.RECORD.match(text)
            assert found
            rounds = json.loads(found[1])["rounds"]
        self.assertLessEqual(len(text), review.LIMIT)
        for number, past in enumerate(rounds, 1):
            for at, finding in enumerate(past["findings"], 1):
                whole = f"lib/r{number}.py:{at}" + ("" if number == 1 else f" {said}")
                self.assertEqual(finding["at"], whole)
                self.assertIn(f"{at}. **defect** {whole}", text)
                self.assertEqual(finding.get("text"), f"Evidence: {at}." if number == 5 else None)
                self.assertEqual(finding.get("ruling"), "fixed" if number < 5 else None)


class ReviewRecordTest(ReviewCase):
    def test_a_ruling_waits_for_a_round_being_recorded_and_both_stand(self) -> None:
        self.feature_pull()
        path = self.file("f", FINDINGS)
        self.epc("review", "record", "12", "--md", path)
        self.rule("12", "1. fixed\n")
        comment = self.comments(12)[0]
        first = comment["body"]
        self.commit(self.ws / "feat/x" / "repo", "fix: x", name="fix.txt")
        self.epc("review", "record", "12", "--md", path)
        second, comment["body"] = comment["body"], first
        run = overtaken(
            (
                "review",
                "record",
                "12",
                "--round",
                "1",
                "--file",
                self.file("r", "1. confirmed: test_x\n"),
            ),
            {**ENV, **self.host.env()},
            self.ws,
            "item",
            f"{REPO}#12",
            lambda: comment.update(body=second),
        )
        self.assertEqual(run.returncode, 0, run.stderr)
        rounds = self.record(12, "feature")[1]["rounds"]
        self.assertEqual(
            [held["findings"][0].get("ruling") for held in rounds], ["confirmed", None], rounds
        )

    def test_a_ruling_that_waited_for_a_finish_reads_the_finished_commit(self) -> None:
        checkout = self.task_review()
        self.epc("review", "record", "repo#12.2", "--md", self.file("f", FINDINGS))
        self.commit(checkout, "fix: x", name="fix.txt")
        issue = f"/repos/{REPO}/issues/12"
        started = self.body(issue)
        self.rule("repo#12.2", "1. confirmed: test_x\n")
        early = git("rev-parse", "HEAD^", cwd=checkout)
        self.epc("task", "finish", "repo#12.2", "-m", "feat: add the second")
        # Only the line that the ruling reads under the lock leads to the finished commit.
        git("branch", "task/feat/x/repo-12.2", early, cwd=self.primary)
        finished = self.body(issue)
        self.host.edit(REPO, 12, body=started)
        ruled = self.file("r", "1. confirmed: test_y\n")
        run = overtaken(
            ("review", "record", "repo#12.2", "--round", "1", "--file", ruled),
            {**ENV, **self.host.env()},
            self.ws,
            "item",
            f"{REPO}#12",
            lambda: self.host.edit(REPO, 12, body=finished),
        )
        self.assertEqual(run.returncode, 0, run.stderr)
        held = self.record(12, "#12.2")[1]["rounds"][-1]
        commit = git("rev-parse", "feat/x", cwd=self.primary)
        self.assertEqual(held["change"], review.commit_change(self.primary, commit))

    def test_a_round_is_recorded_where_the_repos_owner_and_name_are_private_terms(self) -> None:
        self.task_review()
        (self.ws / privacy.LIST).parent.mkdir(exist_ok=True)
        (self.ws / privacy.LIST).write_text("owner\nrepo\n")
        self.epc("review", "record", "repo#12.2", "--md", self.file("f", FINDINGS))
        self.assertEqual(len(self.record(12, "#12.2")[1]["rounds"]), 1)

    def test_a_workspace_naming_the_repo_otherwise_adds_a_round_to_the_task_record(
        self,
    ) -> None:
        self.task_review()
        self.epc("review", "record", "repo#12.2", "--md", self.file("f", FINDINGS))
        self.rule("repo#12.2", "1. fixed\n")
        self.second_workspace()
        self.epc("feature", "start", "feat/x")
        self.epc("task", "start", "kit#12.2")
        checkout = self.ws / ".tasks" / "feat/x" / "kit-12.2" / "kit"
        head = self.commit(checkout, "fix: x")
        clean = self.file("g", "Defects: 0, suggestions: 0\n")
        run = self.epc("review", "record", "kit#12.2", "--md", clean, "--commit", head)
        self.assertIn("task review of kit#12.2, round 2 (", run.stdout)
        _, data = self.record(12, "#12.2")
        self.assertEqual((len(data["rounds"]), len(self.comments(12))), (2, 1))

    def test_epc_review_record_of_a_task_writes_round_1_in_one_marked_comment_and_nothing_else(
        self,
    ) -> None:
        checkout = self.task_review()
        self.host.writes.clear()
        run = self.epc("review", "record", "repo#12.2", "--md", self.file("f", FINDINGS))
        self.assertEqual(
            [path for path, _ in self.host.writes], [f"/repos/{REPO}/issues/12/comments"]
        )
        start, head = self.head("feat/x"), self.head("task/feat/x/repo-12.2")
        self.assertEqual(
            run.stdout,
            f"owner/repo#12 task review of repo#12.2, round 1 ({start[:12]}..{head[:12]}): "
            "1 defect, 1 suggestion, its findings `#12.2 R1F<n>`\n" + self.settle("repo#12.2"),
        )
        self.assertEqual(len(self.comments(12)), 1)
        comment, data = self.record(12, "#12.2")
        self.assertEqual(self.spans(data), [((start, head),)])
        self.assertEqual(
            data["rounds"][0]["findings"],
            [
                {
                    "kind": "defect",
                    "size": "md",
                    "own": 1,
                    "at": "lib/x.py:3",
                    "text": "Claim: x breaks.\nEvidence: a test.",
                },
                {
                    "kind": "suggestion",
                    "size": "md",
                    "own": 2,
                    "at": "lib/y.py:1",
                    "text": "Claim: a name.\nEvidence: the line.",
                },
            ],
        )
        self.assertIn("### Task review of #12.2", comment["body"])
        self.assertIn(
            "1. **defect** lib/x.py:3 (md's finding 1)\n\n   ```\n   Claim: x breaks.\n"
            "   Evidence: a test.\n   ```",
            comment["body"],
        )
        self.assertEqual(git("rev-parse", "HEAD", cwd=checkout), head)

    def test_a_second_record_rewrites_that_comment_with_round_2_its_range_opening_at_round_1s_head(
        self,
    ) -> None:
        checkout = self.task_review()
        self.epc("review", "record", "repo#12.2", "--md", self.file("f", FINDINGS))
        self.rule("repo#12.2", "1. fixed\n")
        first = self.head("task/feat/x/repo-12.2")
        self.commit(checkout, "fix: x", name="fix.txt")
        run = self.epc(
            "review", "record", "repo#12.2", "--md", self.file("g", "Defects: 0, suggestions: 0\n")
        )
        self.assertTrue(run.stdout.endswith("0 defect, 0 suggestion\n"), run.stdout)
        self.assertEqual(len(self.comments(12)), 1)
        _, data = self.record(12, "#12.2")
        self.assertEqual(
            self.spans(data),
            [((self.head("feat/x"), first),), ((first, self.head("task/feat/x/repo-12.2")),)],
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
        self.rule("repo#12.2", "1. confirmed: test_x\n")
        self.epc("task", "finish", "repo#12.2", "-m", "feat: add the second")
        self.assertIn("- [x] `#12.2` Second: ", self.body(f"/repos/{REPO}/issues/12"))
        run = self.epc(
            "review", "record", "repo#12.2", "--round", "1", "--file", self.file("r", "1. fixed\n")
        )
        self.assertEqual(
            run.stdout, "owner/repo#12 task review of repo#12.2, round 1: finding 1 fixed\n"
        )
        _, data = self.record(12, "#12.2")
        self.assertEqual(data["rounds"][0]["findings"][0]["ruling"], "fixed")
        self.assertIn("- [x] `#12.2` Second: ", self.body(f"/repos/{REPO}/issues/12"))

    def test_a_finish_ends_on_epc_next_and_a_round_without_findings_on_no_next_step(self) -> None:
        checkout = self.task_review()
        self.epc("review", "record", "repo#12.2", "--md", self.file("f", FINDINGS))
        self.rule("repo#12.2", "1. fixed\n")
        self.commit(checkout, "fix: x", name="fix.txt")
        clean = self.file("g", "Defects: 0, suggestions: 0\n")
        run = self.epc("review", "record", "repo#12.2", "--md", clean)
        self.assertIn("round 2", run.stdout)
        self.assertNotIn("next: ", run.stdout)
        run = self.epc("task", "finish", "repo#12.2", "-m", "feat: add the second")
        self.assertEqual(run.stdout.splitlines()[-1], "next: run `epc next`")

    def test_a_finish_whose_line_push_or_pr_waits_ends_on_its_rerun_alone(self) -> None:
        self.task_review()
        finish = ("task", "finish", "repo#12.2", "-m", "feat: add the second")
        rerun = "run `epc task finish repo#12.2 feat/x` again"
        with self.subTest("the push waits"):
            run = self.epc(*finish, ok=False, env={"EPICYCLE_AGENT": "1"})
            self.assertEqual(run.returncode, 1, run.stdout)
            self.assertIn(rerun, run.stderr)
            self.assertNotIn("next: ", run.stdout)
        for name, path in (
            ("the PR waits", f"/repos/{REPO}/pulls"),
            ("the line waits", f"/repos/{REPO}/issues/12"),
        ):
            with self.subTest(name):
                self.host.edit(REPO, 12, body=FEATURE.replace("Planned", "In progress"))
                self.host.refuse(path)
                run = self.epc(*finish, ok=False)
                self.host.refuse(path, None)
                self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
                self.assertIn(rerun, run.stderr)
                self.assertNotIn("next: ", run.stdout)
        with self.subTest("the issue goes unread"):
            self.host.deny(f"/repos/{REPO}/issues/12", 500, after=0)
            run = self.epc(*finish, "feat/x", ok=False)
            self.host.deny(f"/repos/{REPO}/issues/12", None)
            self.assertIn("run `epc task finish repo#12.2 feat/x -m <message>` again", run.stderr)
            self.assertNotIn("next: ", run.stdout)
        with self.subTest("nothing waits"):
            self.assertIn("next: run `epc next`", self.epc(*finish).stdout.splitlines()[-1])

    def test_epc_review_record_12_records_a_feature_review_round_in_one_marked_comment_on_the_issue_its_range_opening_at_the_merge_base_of_the_feature_and_its_base(
        self,
    ) -> None:
        start = self.feature_pull()
        run = self.epc("review", "record", "12", "--lg", self.file("f", FINDINGS))
        head = self.head("feat/x")
        self.assertEqual(
            run.stdout,
            f"owner/repo#12 feature review, round 1 ({start[:12]}..{head[:12]}): "
            "1 defect, 1 suggestion, its findings `#12 R1F<n>`\n" + self.settle("12"),
        )
        comment, data = self.record(12, "feature")
        self.assertEqual(self.spans(data), [((start, head),)])
        self.assertIn("### Feature review", comment["body"])
        self.assertEqual(self.comments(13), [])
        self.epc("review", "record", "12", "--lg", self.file("f", FINDINGS))
        self.assertEqual(len(self.comments(12)), 1)

    def test_a_merged_round_numbers_bs_findings_after_as_and_a_ruling_in_item_2_lands_on_the_second(
        self,
    ) -> None:
        self.feature_pull()
        second = "1. defect  lib/z.py:9\nClaim: z breaks.\n\nDefects: 1, suggestions: 0\n"
        self.epc(
            "review",
            "record",
            "12",
            "--lg",
            self.file("a", FINDINGS),
            "--md",
            self.file("b", second),
        )
        comment, data = self.record(12, "feature")
        self.assertEqual(len(data["rounds"]), 1)
        self.assertEqual(
            [
                (found["kind"], found["size"], found["own"])
                for found in data["rounds"][0]["findings"]
            ],
            [("defect", "lg", 1), ("suggestion", "lg", 2), ("defect", "md", 1)],
        )
        self.assertIn("2. **suggestion** lib/y.py:1 (lg's finding 2)", comment["body"])
        self.assertIn(
            "3. **defect** lib/z.py:9 (md's finding 1)\n\n   ```\n   Claim: z breaks.\n   ```",
            comment["body"],
        )
        run = self.epc(
            "review", "record", "12", "--round", "1", "--file", self.file("r", "2. refuted: no\n")
        )
        self.assertTrue(run.stdout.endswith("round 1: finding 2 refuted\n"), run.stdout)
        comment, data = self.record(12, "feature")
        self.assertEqual(
            [found.get("ruling") for found in data["rounds"][0]["findings"]],
            [None, "refuted", None],
        )
        self.assertIn(
            "2. **suggestion** lib/y.py:1 (lg's finding 2): refuted: no\n", comment["body"]
        )
        printed = self.epc("review", "view", "12").stdout
        self.assertIn("  2. suggestion lib/y.py:1 (lg's finding 2): refuted: no\n", printed)
        self.assertIn("  3. defect lib/z.py:9 (md's finding 1)\n", printed)

    def test_epc_review_record_takes_reviewer_outputs_in_argument_order_and_refuses_file_without_round(
        self,
    ) -> None:
        self.feature_pull()
        second = "1. defect  lib/z.py:9\nClaim: z breaks.\n\nDefects: 1, suggestions: 0\n"
        self.epc(
            "review",
            "record",
            "12",
            "--md",
            self.file("b", second),
            "--lg",
            self.file("a", FINDINGS),
        )
        _, data = self.record(12, "feature")
        self.assertEqual(
            [found["size"] for found in data["rounds"][0]["findings"]], ["md", "lg", "lg"]
        )
        line = self.refused("review", "record", "12", "--file", self.file("a", FINDINGS))
        self.assertIn("`epc review record 12 --commit <sha> --<size> <file>...`", line)
        self.assertIn("--file", line)
        self.assertIn("--round <n>", line)
        twice = self.file("a", FINDINGS)
        run = self.epc("review", "record", "12", "--lg", twice, "--md", twice, ok=False)
        self.assertEqual(run.returncode, 1)
        self.assertIn(twice, run.stderr)
        line = self.refused(
            "review", "record", "12", "--round", "1", "--md", self.file("a", FINDINGS)
        )
        self.assertIn("--round takes", line)
        self.assertIn("`epc review record 12 --round 1 --file <rulings>`", line)

    def test_epc_review_record_33_records_an_epic_review_round_on_the_epic_issue_its_range_opening_at_the_commit_before_the_epics_first_merge(
        self,
    ) -> None:
        before, head = self.epic()
        run = self.epc("review", "record", "33", "--md", self.file("f", FINDINGS))
        self.assertEqual(
            run.stdout,
            f"owner/repo#33 epic review, round 1 ({before[:12]}..{head[:12]}): "
            "1 defect, 1 suggestion, its findings `#33 R1F<n>`\n" + self.settle("33"),
        )
        comment, data = self.record(33, "epic")
        self.assertEqual(self.spans(data), [((before, head),)])
        self.assertIn("### Epic review", comment["body"])

    def squashed(self, number: int, pull: int) -> tuple[str, str]:
        """A feature squash-merged into main, its head on origin only.
        Returns (main's commit before the squash, the squash)."""
        self.host.issue(
            REPO,
            number,
            "alice",
            title=f"`feat/s{number}`: a feature",
            body=FEATURE,
            state="closed",
        )
        before = self.head("main")
        clone = Path(tempfile.mkdtemp(dir=self.ws)) / "clone"
        git("clone", "-q", str(self.ws / ".remotes" / "repo.git"), str(clone), cwd=self.ws)
        head = self.commit(clone, "feat: work", name=f"{number}.txt")
        git("push", "-q", "origin", f"HEAD:refs/pull/{pull}/head", cwd=clone)
        squash = self.commit(self.primary, f"feat: squash (#{pull})", name=f"{number}.txt")
        git("push", "-q", "origin", "main", cwd=self.primary)
        self.host.pull(
            REPO,
            pull,
            "alice",
            head=f"feat/s{number}",
            merged=True,
            body=f"- Closes #{number}",
            sha=head,
            merge_commit=squash,
        )
        return before, squash

    def test_epc_review_record_of_an_epic_merged_both_ways_starts_before_the_earliest_merge(
        self,
    ) -> None:
        before, _ = self.squashed(14, 15)
        self.epic()
        self.squashed(16, 17)
        self.host.sub_issues(REPO, 33, (REPO, 14), (REPO, 12), (REPO, 16))
        self.epc("review", "record", "33", "--md", self.file("f", FINDINGS))
        _, data = self.record(33, "epic")
        self.assertEqual(self.spans(data), [((before, self.head("main")),)])

    def test_an_epic_review_refuses_a_closed_feature_whose_title_does_not_name_a_branch(
        self,
    ) -> None:
        before, _ = self.squashed(14, 15)
        self.epic()
        self.host.sub_issues(REPO, 33, (REPO, 14), (REPO, 12))
        self.host.edit(REPO, 14, title="A parser")
        record = ("record", "33", "--md", self.file("f", FINDINGS))
        for args in (("view", "33"), record):
            with self.subTest(args[0]):
                line = self.refused("review", *args)
                self.assertIn(f"`epc issue edit {REPO}#14 --title <old>", line)
        self.host.edit(REPO, 14, title="`feat/s14`: a feature")
        self.epc("review", *record)
        _, data = self.record(33, "epic")
        self.assertEqual(self.spans(data), [((before, self.head("main")),)])

    def test_an_epic_review_leaves_out_a_feature_moved_to_another_epic_by_hand(self) -> None:
        self.squashed(14, 15)
        self.host.edit(REPO, 15, body="- Closes #14\n- Epic: #33")
        before, head = self.epic()
        self.host.sub_issues(REPO, 34, (REPO, 14))
        self.epc("review", "record", "33", "--md", self.file("f", FINDINGS))
        _, data = self.record(33, "epic")
        self.assertEqual(self.spans(data), [((before, head),)])

    def test_an_epic_review_stops_where_the_head_of_a_merged_pr_goes_unread(self) -> None:
        self.squashed(14, 15)
        git("push", "-q", "origin", ":refs/pull/15/head", cwd=self.primary)
        self.host.issue(REPO, 33, "alice", title="An epic", body=EPIC)
        self.host.sub_issues(REPO, 33, (REPO, 14))
        path = self.file("f", FINDINGS)
        run = self.epc("review", "record", "33", "--md", path, ok=False)
        self.assertEqual(run.returncode, 1)
        self.assertIn("owner/repo#15", run.stderr)
        self.assertRegex(run.stderr, "run `epc review record 33 [^`]*` again")
        self.assertEqual(self.host.writes, [])

    def stacked_on_a_squash(self, held_by_child: bool, child_squashed: bool = False) -> str:
        """feat/p's PR 15, squash-merged into main, and feat/c's PR 17, which holds feat/p's commit:
        merged into feat/p before the squash where held_by_child is False,
        else into main by a merge commit after it.
        child_squashed squash-merges PR 17 into feat/p in place of the merge commit.
        Returns main's commit before the squash."""
        self.host.issue(REPO, 33, "alice", title="An epic", body=EPIC)
        for number, branch in ((14, "feat/p"), (16, "feat/c")):
            self.host.issue(
                REPO, number, "alice", title=f"`{branch}`: a feature", body=FEATURE, state="closed"
            )
        self.host.sub_issues(REPO, 33, (REPO, 14), (REPO, 16))
        git("checkout", "-q", "-b", "feat/p", cwd=self.primary)
        self.commit(self.primary, "feat: parent", name="parent.txt")
        git("checkout", "-q", "-b", "feat/c", cwd=self.primary)
        child = self.commit(self.primary, "feat: child", name="child.txt")
        git("checkout", "-q", "feat/p", cwd=self.primary)
        merge_commit = None
        if child_squashed:
            merge_commit = land(git, self.primary, "feat/c", "squash", "feat: child (#17)")
            git("push", "-q", "origin", "feat/c:refs/pull/17/head", cwd=self.primary)
        elif not held_by_child:
            merge_commit = land(git, self.primary, "feat/c", "merge", "Merge feat/c")
        parent = self.head("feat/p")
        git("push", "-q", "origin", "feat/p:refs/pull/15/head", cwd=self.primary)
        git("checkout", "-q", "main", cwd=self.primary)
        before = self.head("main")
        squash = land(git, self.primary, "feat/p", "squash", "feat: parent (#15)")
        base = "feat/p"
        if held_by_child:
            base = "main"
            merge_commit = land(git, self.primary, "feat/c", "merge", "Merge feat/c")
        git("push", "-q", "origin", "main", cwd=self.primary)
        for number, issue, branch, into, sha, commit in (
            (15, 14, "feat/p", "main", parent, squash),
            (17, 16, "feat/c", base, child, merge_commit),
        ):
            self.host.pull(
                REPO,
                number,
                "alice",
                head=branch,
                base=into,
                merged=True,
                body=f"- Closes #{issue}",
                sha=sha,
                merge_commit=commit,
            )
            self.host.stamp(REPO, number, "2999-01-01T00:00:00Z")
        return before

    def test_epc_review_record_of_an_epic_starts_before_a_squashed_parent_whose_child_merged_by_a_merge_commit(
        self,
    ) -> None:
        before = self.stacked_on_a_squash(held_by_child=True)
        self.epc("review", "record", "33", "--md", self.file("f", FINDINGS))
        _, data = self.record(33, "epic")
        self.assertEqual(self.spans(data), [((before, self.head("main")),)])

    def test_epc_review_record_of_an_epic_covers_a_pr_merged_into_a_squash_merged_feature(
        self,
    ) -> None:
        before = self.stacked_on_a_squash(held_by_child=False)
        self.host.git_remote(REPO, self.ws / ".remotes" / "repo.git")
        self.epc("review", "record", "33", "--md", self.file("f", FINDINGS))
        _, data = self.record(33, "epic")
        self.assertEqual(self.spans(data), [((before, self.head("main")),)])

    def test_epc_review_record_of_an_epic_covers_a_squash_merged_pr_of_a_squash_merged_feature_the_primary_lacks(
        self,
    ) -> None:
        before = self.stacked_on_a_squash(held_by_child=False, child_squashed=True)
        self.host.git_remote(REPO, self.ws / ".remotes" / "repo.git")
        git("branch", "-q", "-D", "feat/p", "feat/c", cwd=self.primary)
        git("reflog", "expire", "--expire=now", "--all", cwd=self.primary)
        git("gc", "-q", "--prune=now", cwd=self.primary)
        inner = self.host.pulls[REPO][17]["merge_commit_sha"]
        self.assertFalse(has_commit(self.primary, inner))
        self.epc("review", "record", "33", "--md", self.file("f", FINDINGS))
        _, data = self.record(33, "epic")
        self.assertEqual(self.spans(data), [((before, self.head("main")),)])

    def test_epc_review_record_of_an_epic_covers_a_pr_two_squash_merges_from_main(self) -> None:
        self.host.git_remote(REPO, self.ws / ".remotes" / "repo.git")
        self.host.issue(REPO, 33, "alice", title="An epic", body=EPIC)
        before = self.head("main")
        bases = {"feat/q": "main", "feat/p": "feat/q", "feat/c": "feat/p"}
        for branch, base in bases.items():
            git("checkout", "-q", "-b", branch, base, cwd=self.primary)
            self.commit(self.primary, f"feat: {branch}", name=f"{branch[5:]}.txt")
        for number, (branch, base) in zip((19, 17, 15), reversed(bases.items())):
            sha = self.head(branch)
            git("push", "-q", "origin", f"{branch}:refs/pull/{number}/head", cwd=self.primary)
            git("checkout", "-q", base, cwd=self.primary)
            landed = land(git, self.primary, branch, "squash", f"feat: {branch} (#{number})")
            title = f"`{branch}`: a feature"
            self.host.issue(REPO, number - 1, "alice", title=title, body=FEATURE, state="closed")
            self.host.pull(
                REPO,
                number,
                "alice",
                head=branch,
                base=base,
                merged=True,
                body=f"- Closes #{number - 1}",
                sha=sha,
                merge_commit=landed,
            )
            self.host.stamp(REPO, number, "2999-01-01T00:00:00Z")
        git("push", "-q", "origin", "main", cwd=self.primary)
        self.host.sub_issues(REPO, 33, (REPO, 18), (REPO, 16), (REPO, 14))
        self.epc("review", "record", "33", "--md", self.file("f", FINDINGS))
        _, data = self.record(33, "epic")
        self.assertEqual(self.spans(data), [((before, self.head("main")),)])

    def test_epc_review_record_of_an_epic_records_the_whole_range_of_a_stacked_child_merged_through_its_parents_merge(
        self,
    ) -> None:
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
        self.host.epic(REPO, 33, (REPO, 12))
        self.feature_issue(body=FEATURE, number=12)
        line = self.refused("review", "record", "33", "--md", self.file("f", FINDINGS))
        self.assertIn("owner/repo#33", line)
        self.assertIn("`epc sync`", line)

    def test_epc_review_record_refuses_an_issue_that_is_neither_a_feature_issue_nor_an_epic(
        self,
    ) -> None:
        self.host.issue(REPO, 20, "alice", title="A question")
        run = self.epc("review", "record", "20", "--md", self.file("f", FINDINGS), ok=False)
        self.assertEqual(run.returncode, 1, run.stdout)
        self.assertIn("owner/repo#20 is neither a feature issue", run.stderr)
        self.assertIn("`epc review record (<issue> | <epic>)`", run.stderr)
        self.assertEqual(self.host.writes, [])

    def test_epc_review_record_refuses_a_pr_an_author_outside_the_core_trust_level_opened_and_a_forks_pr_naming_a_fix(
        self,
    ) -> None:
        self.host.pull(REPO, 14, "mallory", head="feat/z", body="- Closes #12")
        self.host.pull(REPO, 15, "alice", head="feat/w", head_repo="other/repo")
        line = self.refused("review", "record", "14", "--md", self.file("f", FINDINGS))
        self.assertIn("owner/repo#14 pr open mallory", line)
        self.assertIn("`epc review record (<issue> | <epic>)`", line)
        line = self.refused("review", "record", "15", "--md", self.file("f", FINDINGS))
        self.assertIn("owner/repo#15", line)
        self.assertRegex(line, r"owner/repo(?![#\w])")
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
            self.file("r", "1. answered: the user decides\n\n2. refuted: out of scope\n"),
        )
        self.assertEqual(
            run.stdout,
            "owner/repo#12 feature review, round 1: finding 1 answered, finding 2 refuted\n",
        )
        comment, data = self.record(12, "feature")
        self.assertEqual(
            [(found["ruling"], found["reason"]) for found in data["rounds"][0]["findings"]],
            [("answered", "the user decides"), ("refuted", "out of scope")],
        )
        self.assertIn(
            "2. **suggestion** lib/y.py:1 (md's finding 2): refuted: out of scope\n\n"
            "   ```\n   Claim: a name.\n   Evidence: the line.\n   ```",
            comment["body"],
        )
        self.assertEqual(len(self.comments(12)), 1)

    def test_epc_review_record_refuses_a_malformed_output_writing_nothing(self) -> None:
        self.feature_pull()
        path = self.file("f", "1. defect\nx\nF2 suggestion\ny\nDefects: 1, suggestions: 1\n")
        run = self.epc("review", "record", "12", "--md", path, ok=False)
        self.assertEqual(run.returncode, 1)
        self.assertIn(f"epc review record: --md {path} counts 1 defect and 1 ", run.stderr)
        self.assertEqual(self.host.writes, [])

    def test_a_finding_whose_text_quotes_a_later_findings_opener_keeps_each_text_through_a_rerun_and_a_ruling(
        self,
    ) -> None:
        self.feature_pull()
        quoted = FINDINGS.replace(
            "Evidence: a test.\n",
            "Evidence: a test.\n  2. **suggestion** lib/y.py:1\n```\nfenced\n```\n",
            1,
        )
        self.epc("review", "record", "12", "--md", self.file("f", quoted))
        run = self.epc("review", "record", "12", "--md", self.file("f", quoted))
        self.assertEqual(run.stdout, "owner/repo#12 feature review, round 1: already recorded\n")
        self.epc(
            "review",
            "record",
            "12",
            "--round",
            "1",
            "--file",
            self.file("r", "1. fixed\n2. refuted: no\n"),
        )
        comment, _ = self.record(12, "feature")
        self.assertIn(
            "   ````\n   Claim: x breaks.\n   Evidence: a test.\n   2. **suggestion** lib/y.py:1\n"
            "   ```\n   fenced\n   ```\n   ````",
            comment["body"],
        )
        self.assertIn("   ```\n   Claim: a name.\n   Evidence: the line.\n   ```", comment["body"])

    def test_a_recorded_round_reads_back_each_findings_kind_place_text_and_ruling(self) -> None:
        self.feature_pull()
        held = "1. first\n2. second\n\n```\n10. **defect** quoted\n    indented\n```"
        findings = "".join(f"{n}. suggestion lib/y.py:{n} Claim: c{n}.\n" for n in range(1, 10))
        item = "".join(f"    {line}\n" for line in held.split("\n"))
        findings += (
            f"10. defect lib/x.py:3 Claim: x breaks.\n\n{item}\nDefects: 1, suggestions: 9\n"
        )
        path = self.file("f", findings)
        self.epc("review", "record", "12", "--md", path)
        run = self.epc("review", "record", "12", "--md", path)
        self.assertEqual(run.stdout, "owner/repo#12 feature review, round 1: already recorded\n")
        comment, _ = self.record(12, "feature")
        self.assertIn(
            "10. **defect** lib/x.py:3 Claim: x breaks. (md's finding 10)\n\n    ````\n    1. first\n",
            comment["body"],
        )
        self.epc("review", "record", "12", "--round", "1", "--file", self.file("r", "10. fixed\n"))
        printed = self.epc("review", "view", "12").stdout
        self.assertIn("  9. suggestion lib/y.py:9 Claim: c9.\n", printed)
        indented = "".join(f"      {line}".rstrip() + "\n" for line in held.split("\n"))
        self.assertIn("  10. defect lib/x.py:3 Claim: x breaks.: fixed\n" + indented, printed)

    def test_epc_review_record_refuses_a_ruling_outside_its_words_and_round_naming_no_recorded_round(
        self,
    ) -> None:
        self.feature_pull()
        path = self.file("r", "1. wontfix: later\n")
        line = self.refused("review", "record", "12", "--round", "1", "--file", path)
        self.assertIn(f"--file {path}", line)
        self.assertIn("line 1", line)
        self.assertIn("finding 1", line)
        self.assertIn("'wontfix'", line)
        for ruling in review.RULINGS:
            self.assertIn(ruling, line)
        rulings = self.file("ok", "1. fixed\n")
        line = self.refused("review", "record", "12", "--round", "1", "--file", rulings)
        self.assertIn("--round 1", line)
        self.assertIn("`epc review record 12 --commit <sha> --lg <file> --md <file>`", line)
        self.epc("review", "record", "12", "--md", self.file("f", FINDINGS))
        line = self.refused("review", "record", "12", "--round", "2", "--file", rulings)
        self.assertIn("--round 2", line)
        self.assertRegex(line, r"(?<!--)round 1\b")
        self.assertIn("`epc review record 12 --round 1 --file <rulings>`", line)
        line = self.refused(
            "review", "record", "12", "--round", "1", "--file", self.file("r", "3. fixed\n")
        )
        self.assertIn("findings 1, 2", line)
        self.assertIn("finding 3", line)
        self.assertIn("`epc review record 12 --round 1 --file <rulings>`", line)

    def test_a_finding_refuted_in_round_1_keeps_its_claim_and_evidence_after_round_2(
        self,
    ) -> None:
        self.feature_pull()
        said = "lib/x.py:3 Claim: the cache is stale. Evidence: input a gives b."
        findings = f"1. defect {said}\nDefects: 1, suggestions: 0\n"
        self.epc("review", "record", "12", "--md", self.file("f", findings))
        rulings = self.file("r", "1. refuted: spec 3 allows it\n")
        self.epc("review", "record", "12", "--round", "1", "--file", rulings)
        self.commit(self.ws / "feat/x" / "repo", "fix: x", name="fix.txt")
        clean = self.file("g", "Defects: 0, suggestions: 0\n")
        self.epc("review", "record", "12", "--md", clean)
        comment, _ = self.record(12, "feature")
        line = f"{said}: refuted: spec 3 allows it\n"
        self.assertIn(f"1. **defect** {line}", comment["body"])
        self.assertIn(f"1. defect {line}", self.epc("review", "view", "12").stdout)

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
            self.file("r", "1. fixed\n2. refuted: no\n"),
        )
        self.commit(self.ws / "feat/x" / "repo", "fix: x", name="fix.txt")
        self.epc("review", "record", "12", "--md", self.file("g", FINDINGS))
        comment, data = self.record(12, "feature")
        self.assertEqual(
            data["rounds"][0]["findings"],
            [
                {"kind": "defect", "at": "lib/x.py:3", "ruling": "fixed", "reason": ""},
                {"kind": "suggestion", "at": "lib/y.py:1", "ruling": "refuted", "reason": "no"},
            ],
        )
        self.assertIn(
            "1. **defect** lib/x.py:3: fixed\n2. **suggestion** lib/y.py:1: refuted: no\n",
            comment["body"],
        )
        shown = comment["body"].partition("\n")[2]
        self.assertEqual(shown.count("Claim: x breaks."), 1)

    def test_a_ruling_on_a_record_whose_markdown_was_edited_renders_it_again(self) -> None:
        self.feature_pull()
        self.epc("review", "record", "12", "--md", self.file("f", FINDINGS))
        self.rule("12", "1. fixed\n")
        comment, _ = self.record(12, "feature")
        written = comment["body"]
        comment["body"] = written.partition("\n")[0] + "\n### Edited\n\nRound 1: see below.\n"
        printed = self.epc("review", "view", "12").stdout
        self.assertIn("  1. defect lib/x.py:3: fixed\n     Claim: x breaks.\n", printed)
        self.rule("12", "1. fixed\n")
        self.assertEqual(self.record(12, "feature")[0]["body"], written)

    def test_a_round_too_long_to_show_in_the_comment_takes_rulings_and_views_whole(self) -> None:
        self.feature_pull()
        claim, evidence = "Claim: " + "x" * 2000, "Evidence: " + "é" * 2000
        long = "".join(f"{n}. defect x.py:{n} {claim}\n   {evidence}\n" for n in range(1, 11))
        path = self.file("f", f"{long}\nDefects: 10, suggestions: 0\n")
        self.epc("review", "record", "12", "--md", path)
        self.rule("12", "".join(f"{n}. confirmed: {'r' * 150}\n" for n in range(1, 11)))
        shown = self.record(12, "feature")[0]["body"].partition("\n")[2]
        self.assertIn("`epc review view 12`", shown)
        self.assertIn("10. **defect** x.py:10 (md's finding 10): confirmed: rrr", shown)
        self.assertNotIn("xxx", shown)
        printed = self.epc("review", "view", "12").stdout
        self.assertEqual((printed.count(claim), printed.count(evidence)), (10, 10))

    def test_a_round_past_the_hosts_comment_limit_is_refused_and_writes_nothing(self) -> None:
        self.feature_pull()
        self.epc("review", "record", "12", "--md", self.file("f", CLEAN))
        self.commit(self.ws / "feat/x" / "repo", "fix: x", name="fix.txt")
        self.host.writes.clear()
        written = self.record(12, "feature")[0]["body"]
        long = "1. defect  lib/x.py:3\n" + "x\n" * 33000 + "\nDefects: 1, suggestions: 0\n"
        run = self.epc("review", "record", "12", "--md", self.file("g", long), ok=False)
        self.assertEqual(run.returncode, 1)
        self.assertRegex(run.stderr, r"the feature review would have [0-9]+ characters, .*65536")
        self.assertEqual(self.host.writes, [])
        self.assertEqual(self.record(12, "feature")[0]["body"], written)

    def test_a_rerun_of_a_recorded_round_prints_it_as_recorded_and_other_findings_on_its_head_refuse(
        self,
    ) -> None:
        self.feature_pull()
        self.epc("review", "record", "12", "--md", self.file("f", FINDINGS))
        run = self.epc("review", "record", "12", "--md", self.file("f", FINDINGS))
        self.assertEqual(run.stdout, "owner/repo#12 feature review, round 1: already recorded\n")
        line = self.refused(
            "review", "record", "12", "--md", self.file("g", "Defects: 0, suggestions: 0\n")
        )
        self.assertIn("already", line)
        self.assertIn(self.head("feat/x")[:12], line)
        self.assertIn("`epc review record 12 --round 1 --file <rulings>`", line)

    def test_a_round_on_the_last_rounds_commit_is_refused_once_the_item_holds_a_later_one(
        self,
    ) -> None:
        self.feature_pull()
        read = self.head("feat/x")
        round_of = ("record", "12", "--commit", read, "--md")
        self.epc("review", *round_of, self.file("f", FINDINGS))
        self.commit(self.ws / "feat/x" / "repo", "fix: x", name="fix.txt")
        run = self.epc("review", *round_of, self.file("f", FINDINGS))
        self.assertEqual(run.stdout, "owner/repo#12 feature review, round 1: already recorded\n")
        writes = len(self.host.writes)
        line = self.refused("review", *round_of, self.file("g", "Defects: 0, suggestions: 0\n"))
        self.assertIn(f"read up to {read[:12]}", line)
        self.assertEqual(len(self.host.writes), writes)

    def test_a_round_on_the_head_of_a_round_whose_defects_are_all_refuted_refuses(self) -> None:
        self.feature_pull()
        self.epc("review", "record", "12", "--md", self.file("f", FINDINGS))
        self.epc(
            "review", "record", "12", "--round", "1", "--file", self.file("r", "1. refuted: no\n")
        )
        line = self.refused(
            "review", "record", "12", "--md", self.file("g", "Defects: 0, suggestions: 0\n")
        )
        self.assertIn("already", line)
        self.assertIn(self.head("feat/x")[:12], line)
        self.assertIn("`epc review record 12 --round 1 --file <rulings>`", line)

    def test_a_recorded_round_keeps_each_earlier_findings_location(self) -> None:
        self.feature_pull()
        self.epc("review", "record", "12", "--md", self.file("f", FINDINGS))
        self.rule("12", "1. fixed\n")
        self.commit(self.ws / "feat/x" / "repo", "fix: x", name="fix.txt")
        self.epc("review", "record", "12", "--md", self.file("g", "Defects: 0, suggestions: 0\n"))
        self.commit(self.ws / "feat/x" / "repo", "fix: y", name="fix2.txt")
        self.epc("review", "record", "12", "--md", self.file("h", "Defects: 0, suggestions: 0\n"))
        comment, data = self.record(12, "feature")
        self.assertEqual(
            [found["at"] for found in data["rounds"][0]["findings"]], ["lib/x.py:3", "lib/y.py:1"]
        )
        self.assertIn(
            "1. **defect** lib/x.py:3: fixed\n2. **suggestion** lib/y.py:1: refuted: not taken\n",
            comment["body"],
        )
        self.assertIn(
            "  1. defect lib/x.py:3: fixed\n  2. suggestion lib/y.py:1: refuted: not taken\n",
            self.epc("review", "view", "12").stdout,
        )

    def test_epc_review_record_of_a_feature_whose_primarys_base_lags_origins_opens_round_1_at_the_merge_base_with_origins_base(
        self,
    ) -> None:
        self.host.issue(REPO, 12, "alice", title="`feat/x`: a feature", body=FEATURE)
        self.host.pull(
            REPO, 13, "alice", head="feat/x", base="main", draft=True, body="- Closes #12"
        )
        self.epc("feature", "start", "feat/x")
        self.commit(self.ws / "feat/x" / "repo", "feat: work", name="feature.txt")
        clone = self.ws / ".remotes" / "repo-clone"
        git("clone", "-q", str(self.ws / ".remotes" / "repo.git"), str(clone), cwd=self.ws)
        self.commit(clone, "chore: main moves", name="main.txt")
        git("push", "-q", "origin", "main", cwd=clone)
        self.epc("feature", "merge", "feat/x")
        start, head = self.head("origin/main"), self.head("feat/x")
        self.assertNotEqual(self.head("main"), start)
        self.assertEqual(
            self.shown("Code", "12").splitlines()[1],
            f"range: {start[:12]}..{head[:12]}",
        )
        self.epc("review", "record", "12", "--md", self.file("f", FINDINGS))
        _, data = self.record(12, "feature")
        self.assertEqual(self.spans(data), [((start, head),)])

    def test_epc_review_record_of_a_merged_feature_names_the_epic_review(self) -> None:
        self.epic()
        values = (
            "owner/repo#13",
            "`epc review record 33 --commit <sha> [--commit <sha>...] --xl <file> --lg <file>`",
        )
        line = self.refused("review", "record", "12", "--md", self.file("f", FINDINGS))
        for value in values:
            self.assertIn(value, line)
        self.assertEqual(self.host.writes, [])

    def test_epc_review_record_of_a_merged_feature_under_an_outsiders_issue_names_a_patch(
        self,
    ) -> None:
        self.epic()
        self.host.issue(REPO, 33, "mallory", title="A request", body="")
        self.host.sub_issues(REPO, 33, (REPO, 12))
        values = (
            "owner/repo#13",
            "`epc feature start <type>/<slug> --title <title>`",
            "`epc task start repo#<n>.1`",
        )
        line = self.refused("review", "record", "12", "--md", self.file("f", FINDINGS))
        for value in values:
            self.assertIn(value, line)

    def test_epc_review_record_of_a_merged_feature_names_the_epic_reviews_strongest_size_once_it_holds_a_round(
        self,
    ) -> None:
        self.epic()
        self.epc("review", "record", "33", "--xl", self.file("f", FINDINGS))
        values = (
            "owner/repo#13",
            "`epc review record 33 --commit <sha> [--commit <sha>...] --xl <file>`",
        )
        line = self.refused("review", "record", "12", "--md", self.file("g", FINDINGS))
        for value in values:
            self.assertIn(value, line)

    def test_epc_review_record_of_a_task_with_no_output_names_epc_review_record_the_task_md_file(
        self,
    ) -> None:
        self.task_review()
        line = self.refused("review", "record", "repo#12.2")
        self.assertIn("a round takes", line)
        self.assertIn("`epc review record repo#12.2 --commit <sha> --<size> <file>...`", line)

    def test_a_usage_error_of_epc_review_record_on_an_issue_reads_nothing_from_the_host(
        self,
    ) -> None:
        self.task_review()
        self.host.requests.clear()
        line = self.refused("review", "record", "12")
        self.assertIn("`epc review record 12 --commit <sha> --<size> <file>...`", line)
        self.assertEqual(self.host.requests, [])

    def test_epc_review_record_round_of_a_task_holding_no_round_names_epc_review_record_the_task_md_file(
        self,
    ) -> None:
        self.task_review()
        line = self.refused(
            "review", "record", "repo#12.2", "--round", "1", "--file", self.file("r", "1. fixed\n")
        )
        self.assertIn("--round 1", line)
        self.assertIn("`epc review record repo#12.2 --commit <sha> --md <file>`", line)

    def test_epc_review_record_of_a_finished_task_after_an_xl_and_lg_feature_round_names_xl_alone(
        self,
    ) -> None:
        self.task_review()
        self.epc("task", "finish", "repo#12.2", "-m", "feat: add the second")
        self.epc(
            "review",
            "record",
            "12",
            "--xl",
            self.file("a", FINDINGS),
            "--lg",
            self.file("b", FINDINGS),
        )
        line = self.refused("review", "record", "repo#12.2", "--md", self.file("f", FINDINGS))
        self.assertIn("repo#12.2", line)
        self.assertIn("`epc review record 12 --commit <sha> --xl <file>`", line)

    def test_epc_review_record_of_a_finished_task_names_round_n_file_rulings(self) -> None:
        self.task_review()
        self.epc("review", "record", "repo#12.2", "--md", self.file("f", FINDINGS))
        self.rule("repo#12.2", "1. confirmed: test_x\n")
        self.epc("task", "finish", "repo#12.2", "-m", "feat: add the second")
        line = self.refused("review", "record", "repo#12.2", "--md", self.file("f", FINDINGS))
        self.assertIn("finished", line)
        self.assertIn("`epc review record repo#12.2 --round 1 --file <rulings>`", line)
        run = self.epc(
            "review", "record", "repo#12.2", "--round", "1", "--file", self.file("r", "1. fixed\n")
        )
        self.assertEqual(
            run.stdout, "owner/repo#12 task review of repo#12.2, round 1: finding 1 fixed\n"
        )

    def test_epc_review_record_of_a_finished_task_without_a_round_names_its_issues_feature_review(
        self,
    ) -> None:
        self.task_review()
        self.epc("task", "finish", "repo#12.2", "-m", "feat: add the second")
        line = self.refused("review", "record", "repo#12.2", "--md", self.file("f", FINDINGS))
        self.assertIn("repo#12.2", line)
        self.assertIn("`epc review record 12 --commit <sha> --lg <file> --md <file>`", line)

    def test_epc_review_record_round_of_a_finished_task_without_a_round_names_the_feature_review(
        self,
    ) -> None:
        self.task_review()
        self.epc("task", "finish", "repo#12.2", "-m", "feat: add the second")
        line = self.refused(
            "review", "record", "repo#12.2", "--round", "1", "--file", self.file("r", "1. fixed\n")
        )
        self.assertIn("repo#12.2", line)
        self.assertIn("`epc review record 12 --commit <sha> --lg <file> --md <file>`", line)

    def test_epc_review_record_of_a_merged_feature_names_a_patch_and_of_its_pr_the_issue(
        self,
    ) -> None:
        self.merged(REPO, 12, 13, "feat/x")
        path, head = self.file("f", FINDINGS), self.head("main")
        for number, values in (
            (
                "13",
                ("owner/repo#13", f"`epc review record <issue> --commit {head} --md {path}`"),
            ),
            (
                "12",
                (
                    "owner/repo#13",
                    "`epc feature start <type>/<slug> --title <title>`",
                    "`epc task start repo#<n>.1`",
                ),
            ),
        ):
            with self.subTest(number=number):
                line = self.refused("review", "record", number, "--commit", head, "--md", path)
                for value in values:
                    self.assertIn(value, line)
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
        values = (
            str(self.primary),
            "owner/repo#17",
            child[:12],
            "through its PR",
            "`epc sync`",
        )
        line = self.refused("review", "record", "33", "--md", self.file("f", FINDINGS))
        for value in values:
            self.assertIn(value, line)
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
        line = self.refused("review", "record", "33", "--md", self.file("f", FINDINGS))
        for value in values:
            self.assertIn(value, line)
        self.assertEqual(self.host.writes, [])

    def test_epc_review_record_round_of_a_finished_task_of_a_merged_feature_names_the_merged_pr(
        self,
    ) -> None:
        self.task_review()
        self.epc("task", "finish", "repo#12.2", "-m", "feat: add the second")
        pull = next(
            number
            for number, held in self.host.pulls[REPO].items()
            if held["head"]["ref"] == "feat/x"
        )
        sha = self.head("feat/x")
        self.host.pull(REPO, pull, "alice", head="feat/x", base="main", merged=True, sha=sha)
        args = "record", "repo#12.2", "--round", "1", "--file", self.file("r", "1. fixed\n")
        said = self.epc("review", *args, ok=False).stderr
        self.assertIn(f"owner/repo#{pull}", said)
        self.assertEqual(
            re.findall("`(.*?)`", said), ["epc feature start <branch> --title <title>"]
        )

    def test_epc_review_record_of_a_feature_whose_branch_the_checkout_lacks_names_its_start_or_where_a_pr_holds_it_the_fetch(
        self,
    ) -> None:
        self.host.issue(REPO, 12, "alice", title="`feat/x`: a feature", body=FEATURE)
        line = self.refused("review", "record", "12", "--md", self.file("f", FINDINGS))
        self.assertIn(str(self.primary), line)
        self.assertIn("feat/x", line)
        self.assertIn("`epc feature start 12`", line)
        self.host.pull(REPO, 13, "alice", head="feat/x", draft=True)
        line = self.refused("review", "record", "12", "--md", self.file("f", FINDINGS))
        self.assertIn("feat/x", line)
        self.assertIn(f"`git -C {self.primary} fetch origin`", line)

    def test_epc_review_record_on_a_feature_another_bot_owns_prints_the_owner_refusal_alone(
        self,
    ) -> None:
        self.task_review()
        self.host.app(installed=True)
        owned = "- Owner: `other[bot]`\n\n" + FEATURE.replace("Planned", "In progress")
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
        line = self.line_of(run)
        for value in ("other[bot]", "`epc feature take feat/x`"):
            self.assertIn(value, line)
        self.assertEqual(self.body(f"/repos/{REPO}/issues/12"), owned)
        self.assertEqual(self.comments(12), [])

    def test_epc_review_record_refuses_where_another_orchestrator_took_the_feature_after_its_first_read(
        self,
    ) -> None:
        self.task_review()
        self.host.app(installed=True)
        orchestrator(self.ws)
        text = FEATURE.replace("Planned", "In progress")
        own, other = (f"- Owner: `{name}`\n\n{text}" for name in (NAME, "agents[bot]/22222222"))
        self.feature_issue(body=own, number=12)
        self.host.after_read(
            f"/repos/{REPO}/issues/12", lambda: self.host.edit(REPO, 12, body=other)
        )
        path, env = self.file("f", FINDINGS), self.host.app_env()
        run = self.epc("review", "record", "repo#12.2", "--md", path, ok=False, env=env)
        self.assertEqual(run.returncode, 1)
        self.assertIn("owned by agents[bot]/22222222;", run.stderr)
        self.assertEqual(self.comments(12), [])

    def test_a_round_on_a_task_finished_or_cancelled_after_its_first_read_is_refused(self) -> None:
        self.task_review()
        args = ("review", "record", "repo#12.2", "--md", self.file("f", FINDINGS))
        args = (*args, "--commit", self.read("repo#12.2")[0])
        env = {**ENV, **self.host.env()}
        for line, named in (
            (
                "- [x] `#12.2` Second: 0123456789ab",
                "`epc review record 12 --commit <sha> --lg <file> --md <file>`",
            ),
            ("- ~~`#12.2` Second~~: Cancelled: dropped", "Cancelled: dropped"),
        ):
            with self.subTest(line):
                self.host.edit(REPO, 12, body=FEATURE)
                closed = FEATURE.replace("- [ ] `#12.2` Second: Planned", line)
                run = overtaken(
                    args,
                    env,
                    self.ws,
                    "item",
                    f"{REPO}#12",
                    lambda: self.host.edit(REPO, 12, body=closed),
                )
                self.assertEqual(run.returncode, 1, run.stdout)
                self.assertEqual(self.comments(12), [])
                for value in ("repo#12.2", named):
                    self.assertIn(value, run.stderr.splitlines()[-1])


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
            f"run `epc review record 'repo#12.2' --commit {self.head('task/feat/x/repo-12.2')} "
            f"--md {shlex.quote(path)}` again",
            run.stderr,
        )

    def test_epc_review_record_whose_items_lock_cannot_be_written_fails_naming_it_and_writes_nothing(
        self,
    ) -> None:
        cache = self.ws / "cache"
        (cache / "lock").mkdir(parents=True)
        (cache / "lock" / "item").touch()  # a file, which no user can open files in
        path = self.file("task-1", FINDINGS)
        run = self.epc(
            "review",
            "record",
            "repo#12.1",
            "--md",
            path,
            ok=False,
            env={"EPICYCLE_CACHE": str(cache)},
        )
        self.assertEqual(run.returncode, 1)
        self.assertIn(f"epc review record: cannot write {cache / 'lock' / 'item'}", run.stderr)
        self.assertNotIn("Traceback", run.stderr)
        self.assertEqual(self.comments(12), [])

    def test_each_tasks_rounds_sit_in_its_own_comment_which_its_next_round_rewrites_alone(
        self,
    ) -> None:
        self.round("1", FINDINGS.replace("x breaks", "w breaks"))
        self.round("2")
        first, second = (dict(comment) for comment in self.comments(12))
        self.assertIn("### Task review of #12.1", first["body"])
        self.assertIn("Claim: w breaks.", first["body"])
        self.assertIn("### Task review of #12.2", second["body"])
        self.assertIn("Claim: x breaks.", second["body"])
        self.rule("repo#12.2", "1. fixed\n")
        head = self.head("task/feat/x/repo-12.2")
        self.commit(self.checkouts["2"], "fix: x", name="fix.txt")
        self.round("2", name="again")
        self.epc(
            "review", "record", "repo#12.2", "--round", "2", "--file", self.file("r", "1. fixed\n")
        )
        self.assertEqual(len(self.comments(12)), 2)
        self.assertEqual(self.comments(12)[0], first)
        comment, data = self.record(12, "#12.2")
        self.assertEqual(comment["id"], second["id"])
        self.assertEqual(self.spans(data)[1], ((head, self.head("task/feat/x/repo-12.2")),))
        self.assertEqual(data["rounds"][1]["findings"][0]["ruling"], "fixed")

    def test_a_record_comment_by_an_author_outside_the_core_trust_level_counts_for_no_task(
        self,
    ) -> None:
        start = self.head("feat/x")
        rounds = [{"ranges": [{"repo": REPO, "from": start, "to": start}], "findings": []}]
        forged = json.dumps({"review": "#12.2", "rounds": rounds})
        self.host.comment(
            REPO, 12, "mallory", f"<!-- epc-review {forged} -->\n", "2026-01-01T00:00:00Z"
        )
        forged_comment = dict(self.comments(12)[0])
        run = self.round("2")
        self.assertIn("task review of repo#12.2, round 1 (", run.stdout)
        untouched, comment = self.comments(12)
        self.assertEqual(untouched, forged_comment)
        self.assertEqual(comment["user"]["login"], "alice")


class TaskTakeRecordTest(ReviewCase):
    def taken(self, off_branch: bool) -> str:
        """Returns the task branch's start."""
        self.host.app(installed=True)
        self.feature_issue(body=TASKS.replace("Planned", "In progress"), number=12)
        self.epc("feature", "start", "feat/x", env=self.host.app_env())
        start = self.head("feat/x")
        reviewed = (
            git("commit-tree", "-p", start, "-m", "off", f"{start}^{{tree}}", cwd=self.primary)
            if off_branch
            else "ab" * 20
        )
        rounds = [
            {
                "size": "md",
                "ranges": [{"repo": REPO, "from": start, "to": reviewed}],
                "findings": [{"kind": "defect", "size": "md", "own": 1, "at": "lib/x.py:3"}],
            }
        ]
        self.host.comment(
            REPO,
            12,
            "alice",
            f"<!-- epc-review {json.dumps({'review': '#12.2', 'rounds': rounds})}"
            " -->\n### Task review of #12.2\n\nRound 1, "
            f"`{start[:12]}..{reviewed[:12]}`:\n\n1. **defect** lib/x.py:3 (md's "
            "finding 1)\n\n   ```\n   Claim: x breaks.\n   ```\n",
            "2026-01-01T00:00:00Z",
        )
        self.epc("task", "start", "repo#12.2", "--take", env=self.host.app_env())
        return start

    def recorded_range(
        self, off_branch: bool
    ) -> tuple[tuple[tuple[str, str], ...], tuple[tuple[str, str], ...]]:
        """Returns the recorded range of round 2 and the range it should hold."""
        start = self.taken(off_branch)
        self.rule("repo#12.2", "1. fixed\n", env=self.host.app_env())
        head = self.commit(self.ws / ".tasks" / "feat/x" / "repo-12.2" / "repo", "wip")
        self.epc(
            "review",
            "record",
            "repo#12.2",
            "--md",
            self.file("f", FINDINGS),
            env=self.host.app_env(),
        )
        _, data = self.record(12, "#12.2")
        return self.spans(data)[1], ((start, head),)

    def test_epc_review_record_of_a_task_taken_after_a_recorded_round_records_a_range_starting_at_the_task_branchs_start(
        self,
    ) -> None:
        self.assertEqual(*self.recorded_range(off_branch=False))

    def test_epc_review_record_of_a_task_whose_recorded_head_lies_off_its_branch_records_a_range_starting_at_the_task_branchs_start(
        self,
    ) -> None:
        self.assertEqual(*self.recorded_range(off_branch=True))

    def test_epc_review_record_of_an_output_without_commit_refuses_writing_nothing(self) -> None:
        self.task_review()
        writes = len(self.host.writes)
        # HostCase.epc adds no --commit.
        run = HostCase.epc(
            self, "review", "record", "repo#12.2", "--md", self.file("f", FINDINGS), ok=False
        )
        self.assertEqual(run.returncode, 1)
        self.assertIn("--commit <sha>", run.stderr)
        self.assertEqual(len(self.host.writes), writes)

    def test_epc_review_record_refuses_a_commit_outside_the_tasks_range_leaving_the_record(
        self,
    ) -> None:
        checkout = self.task_review()
        start = self.head("feat/x")
        self.epc("review", "record", "repo#12.2", "--md", self.file("f", FINDINGS))
        head = self.head("task/feat/x/repo-12.2")
        before = self.comments(12)[0]["body"]
        off = self.commit(self.primary, "chore: main moves", name="main.txt")
        for read in (start, off):
            with self.subTest(read=read):
                run = self.epc(
                    "review",
                    "record",
                    "repo#12.2",
                    "--commit",
                    read,
                    "--md",
                    self.file("g", FINDINGS),
                    ok=False,
                )
                self.assertEqual(run.returncode, 1)
                for value in (f"{start[:12]}..{head[:12]}", read):
                    self.assertIn(value, run.stderr)
        self.assertEqual(self.comments(12)[0]["body"], before)
        self.assertEqual(git("rev-parse", "HEAD", cwd=checkout), head)

    def test_epc_review_record_refuses_a_branch_name_as_commit_writing_nothing(self) -> None:
        self.task_review()
        writes = len(self.host.writes)
        branch = "task/feat/x/repo-12.2"
        run = self.epc(
            "review",
            "record",
            "repo#12.2",
            "--commit",
            branch,
            "--md",
            self.file("f", FINDINGS),
            ok=False,
        )
        self.assertEqual(run.returncode, 1)
        self.assertIn(branch, run.stderr)
        self.assertEqual(len(self.host.writes), writes)

    def test_epc_review_record_takes_a_commit_read_before_the_task_branch_merged_its_base(
        self,
    ) -> None:
        checkout = self.task_review()
        start, read = self.head("feat/x"), self.head("task/feat/x/repo-12.2")
        self.commit(self.ws / "feat/x" / "repo", "feat: other", name="other.txt")
        git("merge", "-q", "--no-ff", "-m", "Merge feat/x", "feat/x", cwd=checkout)
        self.epc(
            "review", "record", "repo#12.2", "--commit", read, "--md", self.file("f", FINDINGS)
        )
        self.assertEqual(self.spans(self.record(12, "#12.2")[1]), [((start, read),)])


class LandingsTest(ReviewCase):
    def test_the_landing_of_a_pr_is_the_first_commit_its_merge_put_on_main(self) -> None:
        for method in METHODS:
            with self.subTest(method):
                self.setUp()
                clone = self.ws / "clone"
                git("clone", "-q", str(self.ws / ".remotes" / "repo.git"), str(clone), cwd=self.ws)
                git("checkout", "-q", "-b", "feat/x", cwd=clone)
                for name in ("a", "b", "c"):
                    head = self.commit(clone, f"feat: {name}", name=name)
                git("push", "-q", "origin", "HEAD:refs/pull/13/head", cwd=clone)
                git("checkout", "-q", "main", cwd=clone)
                before = self.commit(clone, "feat: earlier", name="earlier")
                landed = land(git, clone, head, method, "feat: x (#13)")
                self.commit(clone, "feat: later", name="later")
                git("push", "-q", "origin", "main", cwd=clone)
                git("fetch", "-q", "origin", "main", cwd=self.primary)
                self.host.pull(
                    REPO, 13, "alice", head="feat/x", merged=True, sha=head, merge_commit=landed
                )
                with mock.patch.dict(os.environ, {**ENV, **self.host.env()}, clear=True):
                    ws = config.load_workspace(self.ws)
                    session = provider.session_of(provider.PROVIDERS[0], self.ws)
                    pull = session.pull(REPO, 13)
                    found = review.landings(ws, session, pull, "main", "origin/main")
                starts = {git("rev-parse", f"{commit}^1", cwd=clone) for commit in found}
                self.assertEqual(starts, {before})


class EpicReposTest(ReviewCase):
    repos = ("repo", "lib")

    def test_epc_review_record_of_an_epic_records_a_range_per_repo_where_its_prs_merged_and_view_prints_each(
        self,
    ) -> None:
        self.host.issue(REPO, 33, "alice", title="An epic", body=EPIC)
        self.host.sub_issues(REPO, 33, (REPO, 12), (LIB, 5))
        repo = self.merged(REPO, 12, 13, "feat/x")
        lib = self.merged(LIB, 5, 6, "feat/y", name="lib")
        round_of = ("review", "record", "owner/repo#33", "--md", self.file("f", FINDINGS))
        refused = self.epc(*round_of, "--commit", repo[1], ok=False)
        self.assertEqual(refused.returncode, 1)
        self.assertIn(f"owner/lib {lib[0][:12]}..{lib[1][:12]}", refused.stderr)
        surplus = ("--commit", repo[1], "--commit", lib[1], "--commit", "ab" * 20)
        self.assertIn("ab" * 20, self.epc(*round_of, *surplus, ok=False).stderr)
        self.assertEqual(self.host.writes, [])
        run = self.epc(*round_of, "--commit", repo[1], "--commit", lib[1])
        self.assertEqual(
            run.stdout,
            f"owner/repo#33 epic review, round 1 (owner/repo {repo[0][:12]}..{repo[1][:12]}, "
            f"owner/lib {lib[0][:12]}..{lib[1][:12]}): 1 defect, 1 suggestion, "
            "its findings `#33 R1F<n>`\n" + self.settle("owner/repo#33"),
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
        lines = self.shown("Code", "owner/repo#33").splitlines()
        self.assertEqual(
            lines[:3],
            [
                "owner/repo#33 epic review: 1 round recorded",
                f"range of owner/repo: {repo[1][:12]}..{repo[1][:12]}",
                f"range of owner/lib: {lib[1][:12]}..{lib[1][:12]}",
            ],
        )
        self.rule("owner/repo#33", "1. fixed\n")
        primary = self.ws / "main" / "lib"
        fix = self.commit(primary, "fix: x", name="fix.txt")
        git("push", "-q", "origin", "main", cwd=primary)
        self.epc(*round_of, "--commit", repo[1], "--commit", fix)
        self.assertEqual(self.spans(self.record(33, "epic")[1])[1], ((lib[1], fix),))

    def test_epc_review_record_of_an_epic_leaves_out_a_repo_where_no_pr_of_it_merged(self) -> None:
        self.host.issue(REPO, 33, "alice", title="An epic", body=EPIC)
        self.host.issue(LIB, 5, "alice", title="`feat/y`: a feature", body=FEATURE)
        self.host.pull(LIB, 6, "alice", head="feat/y", base="main", draft=True, body="- Closes #5")
        self.host.sub_issues(REPO, 33, (REPO, 12), (LIB, 5))
        before, head = self.merged(REPO, 12, 13, "feat/x")
        self.epc("review", "record", "owner/repo#33", "--md", self.file("f", FINDINGS))
        _, data = self.record(33, "epic")
        self.assertEqual(data["rounds"][0]["ranges"], [{"repo": REPO, "from": before, "to": head}])

    def test_epc_review_record_of_an_epic_refuses_a_merged_pr_whose_head_the_checkout_lacks_naming_epc_sync(
        self,
    ) -> None:
        self.host.issue(REPO, 33, "alice", title="An epic", body=EPIC)
        self.merged(REPO, 12, 13, "feat/x")
        self.host.issue(
            LIB,
            5,
            "alice",
            title="`feat/y`: a feature",
            body=FEATURE,
            state="closed",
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
        line = self.refused("review", "record", "owner/repo#33", "--md", self.file("f", FINDINGS))
        self.assertIn(str(self.ws / "main" / "lib"), line)
        self.assertIn("owner/lib#6", line)
        self.assertIn("ab" * 6, line)
        self.assertIn("origin/main", line)
        self.assertIn("`epc sync`", line)
        self.assertNotIn("through its PR", line)
        self.assertEqual(self.host.writes, [])

    def test_epc_review_record_of_an_epic_refuses_a_merged_pr_whose_merge_the_checkout_lacks_naming_epc_sync(
        self,
    ) -> None:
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
        )
        self.host.pull(
            LIB, 6, "alice", head="feat/y", base="main", merged=True, body="- Closes #5", sha=sha
        )
        self.host.sub_issues(REPO, 33, (REPO, 12), (LIB, 5))
        line = self.refused("review", "record", "owner/repo#33", "--md", self.file("f", FINDINGS))
        self.assertIn(str(lib), line)
        self.assertIn("owner/lib#6", line)
        self.assertIn(sha[:12], line)
        self.assertIn("origin/main", line)
        self.assertIn("`epc sync`", line)
        self.assertNotIn("through its PR", line)
        self.assertEqual(self.host.writes, [])

    def one_task(self, squashed: bool) -> tuple[str, str, str]:
        """An epic with a feature merged in repo and a one-task feature alone merged into lib.
        Returns (repo's main after the feature's merge,
        lib's main before the second merge, lib's main after it)."""
        self.host.issue(REPO, 33, "alice", title="An epic", body=EPIC)
        self.host.issue(LIB, 5, "alice", title="`fix/b`: a fix")
        self.host.sub_issues(REPO, 33, (REPO, 12), (LIB, 5))
        _, merged = self.merged(REPO, 12, 13, "feat/x")
        primary = self.ws / "main" / "lib"
        before = self.head("main", primary)
        git("checkout", "-q", "-b", "fix/b", cwd=primary)
        sha = self.commit(primary, "fix: b", name="fix.txt")
        git("checkout", "-q", "main", cwd=primary)
        after = land(git, primary, "fix/b", "squash" if squashed else "merge", "fix: b (#6)")
        git("push", "-q", "origin", "main", cwd=primary)
        self.host.pull(
            LIB,
            6,
            "alice",
            head="fix/b",
            merged=True,
            body="- Closes #5",
            sha=sha,
            merge_commit=after,
        )
        return merged, before, after

    def lib_spans(self, *commits: str) -> list[tuple[str, str]]:
        """lib's ranges of a round recorded on commits."""
        read = [arg for commit in commits for arg in ("--commit", commit)]
        self.epc("review", "record", "owner/repo#33", "--md", self.file("f", FINDINGS), *read)
        ranges = self.record(33, "epic")[1]["rounds"][0]["ranges"]
        return [(span["from"], span["to"]) for span in ranges if span["repo"] == LIB]

    def test_an_epic_review_covers_a_repo_whose_one_task_feature_alone_merged_by_a_merge_commit(
        self,
    ) -> None:
        merged, before, after = self.one_task(squashed=False)
        self.assertEqual(self.lib_spans(merged, after), [(before, after)])

    def test_an_epic_review_covers_a_repo_whose_one_task_feature_alone_merged_by_squash(
        self,
    ) -> None:
        merged, before, after = self.one_task(squashed=True)
        self.assertEqual(self.lib_spans(merged, after), [(before, after)])

    def test_an_epic_review_refuses_merged_prs_that_go_unread_naming_its_rerun(self) -> None:
        self.one_task(squashed=False)
        self.host.deny(f"/repos/{LIB}/pulls", 500)
        run = self.epc(
            "review", "record", "owner/repo#33", "--md", self.file("f", FINDINGS), ok=False
        )
        self.assertEqual(run.returncode, 1)
        self.assertIn("run `epc review record 'owner/repo#33'", run.stderr)
        self.assertEqual(self.host.writes, [])


class ReviewViewTest(ReviewCase):
    def test_epc_review_view_12_prints_the_range_since_the_last_reviewed_commit_the_earlier_rounds_findings_and_rulings_and_the_features_and_the_epics_decisions(
        self,
    ) -> None:
        self.host.issue(REPO, 33, "alice", title="An epic", body=EPIC)
        self.host.sub_issues(REPO, 33, (REPO, 12))
        start = self.feature_pull()
        self.epc("review", "record", "12", "--md", self.file("f", FINDINGS))
        self.epc(
            "review",
            "record",
            "12",
            "--round",
            "1",
            "--file",
            self.file("r", "1. fixed\n2. refuted: no\n"),
        )
        reviewed = self.head("feat/x")
        self.commit(self.ws / "feat/x" / "repo", "fix: x", name="fix.txt")
        self.assertEqual(
            self.shown("Code", "12"),
            "\n".join(
                [
                    "owner/repo#12 feature review: 1 round recorded",
                    f"range: {reviewed[:12]}..{self.head('feat/x')[:12]}",
                    f"round 1 (`{start[:12]}..{reviewed[:12]}`), its findings `#12 R1F<n>`:",
                    "  1. defect lib/x.py:3: fixed",
                    "     Claim: x breaks.",
                    "     Evidence: a test.",
                    "  2. suggestion lib/y.py:1: refuted: no",
                    "     Claim: a name.",
                    "     Evidence: the line.",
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
            self.shown("Code", "12").splitlines()[0],
            "owner/repo#12 feature review: 1 round recorded",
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
            12,
            "mallory",
            f"<!-- epc-review {json.dumps(forged)} -->\n",
            "2026-01-01T00:00:00Z",
        )
        self.assertEqual(
            self.shown("Code", "12").splitlines()[:2],
            [
                "owner/repo#12 feature review: 0 rounds recorded",
                f"range: {start[:12]}..{self.head('feat/x')[:12]}",
            ],
        )
        self.epc("review", "record", "12", "--md", self.file("f", FINDINGS))
        self.assertEqual(
            [comment["user"]["login"] for comment in self.comments(12)], ["mallory", "alice"]
        )
        self.assertIn("1 round recorded", self.epc("review", "view", "12").stdout)

    def test_epc_review_view_of_a_task_prints_the_rules_then_its_view(self) -> None:
        self.task_review()
        view = self.epc("task", "view", "repo#12.2").stdout
        self.assertIn(f"range: {self.head('feat/x')[:12]}..", view)
        for name in ("repo#12.2", "#12.2", "12.2"):
            self.assertEqual(self.shown("Code", name), view)
        self.epc("review", "record", "repo#12.2", "--md", self.file("f", FINDINGS))
        self.rule("repo#12.2", "1. fixed\n")
        self.assertIn("its findings `#12.2 R1F<n>`:\n", self.shown("Code", "repo#12.2"))

    def plan(self, author: str = "alice") -> None:
        """Epic 33 and its features 12 and 14, 14 by author."""
        self.host.issue(REPO, 33, "alice", title="An epic", body=EPIC)
        self.host.sub_issues(REPO, 33, (REPO, 12), (REPO, 14))
        self.feature_issue(body=FEATURE, number=12)
        self.feature_issue(body="The second body.\n", number=14, branch="feat/y", author=author)
        self.host.comment(REPO, 12, "alice", "A comment.", "2026-01-01T00:00:00Z")

    def test_epc_review_view_plan_prints_each_issues_title_and_body_and_their_epics_decisions_once(
        self,
    ) -> None:
        self.plan()
        first = f"owner/repo#12 `feat/x`: a feature\n\n{FEATURE}\n"
        second = "owner/repo#14 `feat/y`: a feature\n\nThe second body.\n"
        rule = "- **Epic rule.** The epic decides.\n"
        self.assertEqual(
            self.shown("Plan", "--plan", "12", "14"),
            f"{first}{second}\nDecisions of owner/repo#33:\n{rule}",
        )
        self.assertEqual(
            self.shown("Plan", "--plan", "33", "12"),
            f"owner/repo#33 An epic\n\n{EPIC}\nOpen sub-issues of owner/repo#33, in order:\n"
            "- owner/repo#12 `feat/x`: a feature\n- owner/repo#14 `feat/y`: a feature\n\n"
            f"{first}".rstrip("\n")
            + "\n",
        )

    def test_the_plan_view_of_an_epic_lists_its_open_sub_issues_in_their_order(self) -> None:
        self.host.permission(REPO, "mallory", "read")
        self.plan()
        self.feature_issue(number=15, branch="feat/z", author="mallory")
        self.feature_issue(number=16, branch="feat/done")
        self.host.edit(REPO, 16, state="closed")
        self.host.sub_issues(REPO, 33, (REPO, 16), (REPO, 14), (REPO, 15), (REPO, 12))
        listed = [
            line
            for line in self.shown("Plan", "--plan", "33").splitlines()
            if line.startswith("- owner/repo#")
        ]
        self.assertEqual(
            [line.split()[1] for line in listed], [f"{REPO}#14", f"{REPO}#15", f"{REPO}#12"]
        )
        self.assertIn("`feat/y`: a feature", listed[0])
        self.assertIn("mallory", listed[1])
        self.assertNotIn("feat/z", listed[1])

    def test_epc_review_view_plan_prints_nothing_where_an_outsider_opened_an_issue_or_one_goes_unread(
        self,
    ) -> None:
        self.host.permission(REPO, "mallory", "read")
        self.plan(author="mallory")
        run = self.epc("review", "view", "--plan", "12", "14", ok=False)
        self.assertEqual((run.returncode, run.stdout), (1, ""))
        self.assertIn("owner/repo#14 issue open mallory", run.stderr)
        self.assertNotIn("The second body", run.stderr)
        self.host.deny(f"/repos/{REPO}/issues/14", 500)
        run = self.epc("review", "view", "--plan", "12", "14", ok=False)
        self.assertEqual((run.returncode, run.stdout), (1, ""))
        self.assertIn("run `epc review view --plan 12 14` again", run.stderr)

    def test_epc_review_view_code_prints_the_rules_with_the_host_down(self) -> None:
        self.host.down()
        self.assertEqual(
            self.epc("review", "view", "--code").stdout, "\n".join([*review.rules("Code"), ""])
        )

    def test_epc_review_view_refuses_two_items_without_plan_none_and_an_item_with_code(
        self,
    ) -> None:
        for args, named in (
            (("12", "14"), "`epc review view --plan <issue>...`"),
            ((), "`epc review view (<task> | <issue> | <epic>)`"),
            (("--plan",), "`epc review view --plan <issue>...`"),
            (("--code", "12"), "`epc review view --code`"),
        ):
            with self.subTest(args):
                run = self.epc("review", "view", *args, ok=False)
                self.assertEqual((run.returncode, run.stdout), (1, ""))
                self.assertIn(named, run.stderr)


class SizesKindsAndRulingsTest(ReviewCase):
    def test_epc_review_record_round_1_file_rulings_records_each_ruling_with_its_reason(
        self,
    ) -> None:
        self.feature_pull()
        words = review.RULINGS
        defects = "".join(f"{at}. defect\nx\n" for at, _ in enumerate(words, 1))
        self.epc(
            "review",
            "record",
            "12",
            "--md",
            self.file("f", f"{defects}\nDefects: {len(words)}, suggestions: 0\n"),
        )
        self.epc(
            "review",
            "record",
            "12",
            "--round",
            "1",
            "--file",
            self.file(
                "r", "".join(f"{at}. {word}: {word}’s why\n" for at, word in enumerate(words, 1))
            ),
        )
        _, data = self.record(12, "feature")
        self.assertEqual(
            [(found["ruling"], found["reason"]) for found in data["rounds"][0]["findings"]],
            [(word, f"{word}’s why") for word in words],
        )

    def test_epc_review_record_refuses_an_unknown_ruling_naming_the_rulings(self) -> None:
        self.feature_pull()
        self.epc("review", "record", "12", "--md", self.file("f", FINDINGS))
        path = self.file("r", "1. rejected: why\n")
        line = self.refused("review", "record", "12", "--round", "1", "--file", path)
        self.assertIn(f"--file {path}", line)
        self.assertIn("line 1", line)
        self.assertIn("finding 1", line)
        self.assertIn("'rejected'", line)
        for ruling in review.RULINGS:
            self.assertIn(ruling, line)

    def test_a_ruling_confirmed_with_an_empty_reason_is_refused(self) -> None:
        self.feature_pull()
        self.epc("review", "record", "12", "--md", self.file("f", FINDINGS))
        before = self.comments(12)[0]["body"]
        path = self.file("r", "1. confirmed\n")
        run = self.epc("review", "record", "12", "--round", "1", "--file", path, ok=False)
        self.assertEqual(run.returncode, 1)
        self.assertIn("finding 1 confirmed", run.stderr)
        self.assertEqual(self.comments(12)[0]["body"], before)
        self.epc(
            "review",
            "record",
            "12",
            "--round",
            "1",
            "--file",
            self.file("ok", "1. confirmed: test_x\n"),
        )


class FixFlagsTest(ReviewCase):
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

    def test_round_1_records_the_lg_size_where_the_lg_reviewer_found_nothing_and_the_md_reviewer_found_defects(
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
        self.assertEqual(self.record(12, "feature")[1]["rounds"][0]["size"], "lg")


CLEAN = "Defects: 0, suggestions: 0\n"


class ReadyCase(ReviewCase):
    """The draft PR 13 of issue 12, which plans two tasks, and the worktree of its branch."""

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
            body="## Tasks\n\n- [ ] `#12.2` Second: Planned\n- [ ] `#12.3` Third: Planned\n",
        )
        self.host.pull(
            REPO,
            13,
            "alice",
            head="feat/x",
            base="main",
            draft=True,
            body="- Closes #12\n",
        )
        self.epc("feature", "start", "feat/x")

    def round(self, *outputs: tuple[str, str]) -> None:
        args = [
            arg
            for at, (size, text) in enumerate(outputs or [("md", "Defects: 0, suggestions: 0\n")])
            for arg in (f"--{size}", self.file(f"{size}-{at}", text))
        ]
        self.epc("review", "record", "12", *args)

    def checked(self) -> None:
        self.epc("feature", "check", "feat/x")
        head = self.head("feat/x")
        self.host.pulls[REPO][13]["head"]["sha"] = head
        self.host.commit(REPO, head, "2026-01-01T00:00:00Z")

    def ready(self, ok: bool = True) -> subprocess.CompletedProcess[str]:
        self.host.end_tasks(REPO, 12)
        run = self.epc("pr", "ready", "13", ok=ok, env={"PATH": self.path})
        self.assertEqual(run.returncode, 0 if ok else 1, run.stdout + run.stderr)
        return run

    def ready_refused(self) -> str:
        return self.ready(ok=False).stderr

    def finish_task(self, k: int | str) -> str:
        self.task(k, number=12)
        self.epc("task", "finish", f"repo#12.{k}", "-m", f"feat: task {k}")
        return self.head("feat/x")

    def finish_unread(self, k: int | str) -> None:
        """Finishes a task whose record goes unchecked: an agent without an identity commits it
        while the host refuses the comments, its commit is pushed outside epc,
        and a second finish writes its line."""
        path = f"/repos/{REPO}/issues/12/comments"
        finish = ("task", "finish", f"repo#12.{k}", "-m", f"feat: task {k}")
        self.host.deny(path, 500)
        self.epc(*finish, ok=False, env={"EPICYCLE_AGENT": "1"})
        self.host.deny(path, None)
        git("push", "-q", "origin", "feat/x", cwd=self.ws / "feat/x" / "repo")
        self.epc(*finish)

    def prune(self) -> None:
        """Leaves the primary the commits its branches hold, as in another clone."""
        found = [RECORD.match(held["body"]) for held in self.comments(12)]
        records = [json.loads(match[1])["rounds"] for match in found if match]
        read = [rounds[-1]["ranges"][0]["to"] for rounds in records]
        git("reflog", "expire", "--expire=now", "--all", cwd=self.primary)
        git("gc", "-q", "--prune=now", cwd=self.primary)
        self.assertFalse(all(has_commit(self.primary, sha) for sha in read))

    def finish_reviewed_task(self, k: int | str) -> None:
        self.task(k, number=12)
        self.epc("review", "record", f"repo#12.{k}", "--md", self.file(f"task-{k}", CLEAN))
        self.epc("task", "finish", f"repo#12.{k}", "-m", f"feat: task {k}")


class OtherReleaseTest(ReadyCase):
    def test_a_record_of_another_release_stops_view_record_and_ready_which_write_nothing(
        self,
    ) -> None:
        self.commit(self.ws / "feat/x" / "repo", "feat: work", name="feature.txt")
        self.checked()
        rounds = [{"size": "md", "ranges": [], "findings": [{"kind": "question"}]}]
        unsized = [{"ranges": [], "findings": []}]
        record = ("record", "12", "--md", self.file("f", FINDINGS))
        for case, text in (
            (
                "an unknown kind of finding",
                review.marker({"review": "feature", "rounds": rounds}),
            ),
            (
                "a first round without a size",
                review.marker({"review": "feature", "rounds": unsized}),
            ),
            ("an unknown key", review.marker({"review": "repo#12.1", "rounds": []})),
            ("another form of the data", "<!-- epc-review\n{}\n-->"),
        ):
            with self.subTest(case):
                self.comments(12).clear()
                self.host.comment(REPO, 12, "alice", text, "2026-01-01T00:00:00Z")
                named = f"comment {self.comments(12)[0]['id']} of owner/repo#12 is"
                self.host.writes.clear()
                for args in (("view", "12"), record):
                    self.assertIn(named, self.epc("review", *args, ok=False).stderr)
                self.assertIn(named, self.ready_refused())
                self.assertEqual((self.host.writes, len(self.comments(12))), ([], 1))
        with self.subTest("by an author outside core"):
            self.comments(12).clear()
            self.host.comment(REPO, 12, "mallory", text, "2026-01-01T00:00:00Z")
            self.epc("review", "view", "12")


class ReadyRoundTest(ReadyCase):
    def test_a_feature_round_with_a_finding_on_a_ready_pr_is_refused_until_the_draft(self) -> None:
        self.commit(self.ws / "feat/x" / "repo", "feat: work", name="feature.txt")
        self.host.pulls[REPO][13]["draft"] = self.host.issues[REPO][13]["draft"] = False
        self.host.writes.clear()
        one = "1. suggestion lib/y.py:1 a name.\n\nDefects: 0, suggestions: 1\n"
        args = ("review", "record", "12", "--md", self.file("f", one))
        run = self.epc(*args, ok=False)
        self.assertEqual(run.returncode, 1, run.stdout)
        self.assertIn("`epc pr draft 13`", run.stderr)
        self.assertEqual(self.host.writes, [])
        self.epc("pr", "draft", "13", env={"PATH": self.path})
        self.epc(*args)
        self.assertEqual(len(self.record(12, "feature")[1]["rounds"]), 1)

    def test_a_ruling_that_holds_the_gate_of_a_ready_pr_is_refused(self) -> None:
        self.commit(self.ws / "feat/x" / "repo", "feat: work", name="feature.txt")
        self.round(("md", FINDINGS))
        self.rule("12", "1. refuted: the README\n")
        self.checked()
        self.host.pulls[REPO][13]["draft"] = self.host.issues[REPO][13]["draft"] = False
        self.host.writes.clear()
        ruling = ("review", "record", "12", "--round", "1", "--file")
        run = self.epc(*ruling, self.file("r", "1. fixed\n"), ok=False)
        self.assertIn("`epc pr draft 13`", run.stderr)
        self.assertEqual(self.host.writes, [])
        head = self.host.pulls[REPO][13]["head"]
        held, head["sha"] = head["sha"], "f" * 40
        run = self.epc(*ruling, self.file("r", "1. fixed\n"), ok=False)
        self.assertIn("f" * 12, run.stderr)
        self.assertIn("fetch", run.stderr)
        self.assertEqual(self.host.writes, [])
        head["sha"] = held
        self.epc(*ruling, self.file("r", "1. refuted: the code\n"))

    def test_a_ruling_that_ends_one_of_two_gaps_of_a_ready_pr_is_written(self) -> None:
        self.commit(self.ws / "feat/x" / "repo", "feat: work", name="feature.txt")
        two = "1. defect a.py:1 one\n2. defect a.py:2 two\n\nDefects: 2, suggestions: 0\n"
        self.round(("md", two))
        self.checked()
        self.host.pulls[REPO][13]["draft"] = self.host.issues[REPO][13]["draft"] = False
        self.rule("12", "1. refuted: the code\n")

    def test_a_ruling_on_a_task_that_a_feature_round_read_holds_no_gate(self) -> None:
        for k in (2, 3):
            self.task(k, number=12)
            self.epc("review", "record", f"repo#12.{k}", "--md", self.file("f", FINDINGS))
            self.rule(f"repo#12.{k}", "1. refuted: README, Limits\n")
            self.epc("task", "finish", f"repo#12.{k}", "-m", f"feat: task {k}")
        self.round()
        self.checked()
        self.ready()
        self.rule("repo#12.2", "1. fixed\n")


class OneTaskTest(ReadyCase):
    def setUp(self) -> None:
        super().setUp()
        text = self.host.issues[REPO][12]["body"]
        self.host.edit(REPO, 12, body=text.replace("- [ ] `#12.3` Third: Planned\n", ""))

    def listed(self) -> str:
        """The line of epc next for feat/x."""
        out = self.epc("next", env={"PATH": self.path}).stdout
        (line,) = [line for line in out.splitlines() if line.startswith("feat/x (")]
        return line

    def test_a_suggestion_without_a_ruling_holds_the_finish_and_the_ready(self) -> None:
        self.task("2", number=12)
        self.epc("review", "record", "repo#12.2", "--md", self.file("f", FINDINGS))
        ruled = ("review", "record", "repo#12.2", "--round", "1", "--file")
        self.epc(*ruled, self.file("r", "1. refuted: no\n"))
        held = self.comments(12)[0]["body"]
        self.assertIn(
            "answered: <user's answer>",
            self.epc(*ruled, self.file("r", "2. answered\n"), ok=False).stderr,
        )
        self.assertEqual(self.comments(12)[0]["body"], held)
        head = self.head("feat/x")
        run = self.epc("task", "finish", "repo#12.2", "-m", "feat: task 2", ok=False)
        self.assertEqual(run.returncode, 1, run.stdout)
        for part in ("finding 2", "epc review record repo#12.2 --round 1 --file <rulings>"):
            self.assertIn(part, run.stderr)
        self.assertEqual(self.head("feat/x"), head)
        self.epc(*ruled, self.file("r", "2. fixed\n"))
        self.epc("task", "finish", "repo#12.2", "-m", "feat: task 2")
        self.round(("md", "1. suggestion lib/y.py:1 a name.\n\nDefects: 0, suggestions: 1\n"))
        self.checked()
        line = self.ready_refused()
        for part in ("finding 1", "epc review record 12 --round 1 --file <rulings>"):
            self.assertIn(part, line)
        self.epc("review", "record", "12", "--round", "1", "--file", self.file("r", "1. fixed\n"))
        self.ready()

    def test_a_one_task_feature_is_ready_after_its_task_review_and_a_second_task_asks_for_a_feature_review(
        self,
    ) -> None:
        self.finish_reviewed_task("2")
        self.checked()
        one = self.host.issues[REPO][12]["body"]
        self.host.edit(REPO, 12, body=one.rstrip() + "\n- [ ] `#12.3` Third: Planned\n")
        self.assertIn("run `epc review record 12 ", self.ready_refused())
        self.host.edit(REPO, 12, body=one)
        self.ready()
        self.assertFalse(self.host.pulls[REPO][13]["draft"])

    def test_an_answered_defect_passes_both_gates_and_a_fixed_ruling_waits_for_the_draft(
        self,
    ) -> None:
        self.task("2", number=12)
        self.epc("review", "record", "repo#12.2", "--md", self.file("f", FINDINGS))
        self.rule("repo#12.2", "1. answered: keep it\n")
        self.epc("task", "finish", "repo#12.2", "-m", "feat: task 2")
        self.checked()
        self.ready()
        view = self.epc("review", "view", "12").stdout
        for part in (
            "task review of repo#12.2: 1 round",
            "answered: keep it",
        ):
            self.assertIn(part, view)
        self.host.writes.clear()
        fixed = self.file("r", "1. fixed\n")
        run = self.epc("review", "record", "repo#12.2", "--round", "1", "--file", fixed, ok=False)
        self.assertEqual(run.returncode, 1, run.stdout)
        self.assertIn("`epc pr draft 13`", run.stderr)
        self.assertEqual(self.host.writes, [])

    def test_a_fix_a_ruling_accepted_on_a_one_task_feature_is_refused_until_a_round_reads_it(
        self,
    ) -> None:
        checkout = self.task("2", number=12)
        self.epc("review", "record", "repo#12.2", "--md", self.file("f", FINDINGS))
        self.commit(checkout, "fix: x", name="fix.txt")
        self.rule("repo#12.2", "1. confirmed: test_x\n")
        self.epc("task", "finish", "repo#12.2", "-m", "feat: task 2")
        self.checked()
        self.assertIn("run `epc review record 12 --commit <sha> --md <file>`", self.ready_refused())
        feature = self.ws / "feat/x" / "repo"
        self.commit(self.primary, "chore: main moves", name="repo#12.2.txt")
        git("push", "-q", "origin", "main", cwd=self.primary)
        git("merge", "-q", "--no-edit", "-X", "ours", "origin/main", cwd=feature)
        self.checked()
        (line,) = [line for line in self.ready_refused().splitlines() if "epc review" in line]
        both = "--commit <sha> --lg <file> --md <file>"
        listed = self.listed()
        for part in ("repo#12.2, changed", self.head("feat/x")[:12], both):
            self.assertIn(part, line)
            self.assertIn(part, listed)
        self.round()
        self.ready()

    def test_epc_next_names_the_gap_of_a_one_task_feature_that_epc_pr_ready_names(self) -> None:
        def both(*parts: str) -> None:
            self.checked()
            ready = self.ready_refused()
            line = self.listed()
            for part in parts:
                self.assertIn(part, ready)
                self.assertIn(part, line)

        checkout = self.task("2", number=12)
        self.epc("review", "record", "repo#12.2", "--md", self.file("f", CLEAN))
        self.commit(checkout, "fix: x", name="fix.txt")
        self.finish_unread("2")
        every = "--commit <sha> --lg <file> --md <file>`"
        both("repo#12.2, changed since round 1", every)
        later = self.commit(self.ws / "feat/x" / "repo", "feat: later", name="later.txt")
        both("repo#12.2, changed since round 1", later[:12], every)
        self.host.pulls[REPO][13]["head"]["sha"] = "f" * 40
        self.assertIn("f" * 12, self.listed())
        (held,) = self.comments(12)
        self.host.comment(REPO, 12, "alice", held["body"], "2026-01-01T00:00:00Z")
        both("2 records of the task review of repo#12.2, comments ")

    def test_epc_next_names_no_round_for_the_work_of_a_squash_merged_pr(self) -> None:
        tree = self.ws / "feat/x" / "repo"
        parent = self.commit(tree, "feat: parent", name="parent.txt")
        git("push", "-q", "origin", f"{parent}:refs/pull/15/head", "HEAD:feat/p", cwd=tree)
        self.task("2", number=12)
        self.epc("review", "record", "repo#12.2", "--md", self.file("f", CLEAN))
        self.epc("task", "finish", "repo#12.2", "-m", "feat: task 2")
        clone = self.ws / "clone"
        git("clone", "-q", str(self.ws / ".remotes" / "repo.git"), str(clone), cwd=self.ws)
        git("branch", "feat/p", "origin/feat/p", cwd=clone)
        squash = land(git, clone, "feat/p", "squash", "feat: parent (#15)")
        git("push", "-q", "origin", "main", cwd=clone)
        self.host.pull(
            REPO,
            15,
            "alice",
            head="feat/p",
            base="main",
            merged=True,
            body="- Closes #99",
            sha=parent,
            merge_commit=squash,
        )
        self.host.stamp(REPO, 15, "2999-01-01T00:00:00Z")
        git("fetch", "-q", "origin", cwd=self.primary)
        self.epc("feature", "merge", "feat/x")
        self.checked()
        self.assertNotIn("epc review record", self.listed())
        self.ready()

    def test_a_record_without_read_asks_a_one_task_feature_for_no_round(self) -> None:
        checkout = self.task("2", number=12)
        self.epc("review", "record", "repo#12.2", "--md", self.file("f", FINDINGS))
        self.commit(checkout, "fix: x", name="fix.txt")
        self.rule("repo#12.2", "1. confirmed: test_x\n")
        self.epc("task", "finish", "repo#12.2", "-m", "feat: task 2")
        (held,) = self.comments(12)
        held["body"] = re.sub(r',"read":"[^"]*"', "", held["body"])
        self.assertNotIn('"read"', held["body"])
        self.checked()
        self.ready()

    def test_a_finish_that_rebuilt_the_commit_asks_for_a_round_only_after_a_fix(self) -> None:
        lines = [f"line {at}\n" for at in range(20)]

        def put(at: Path, held: list[str]) -> None:
            (at / "lines.txt").write_text("".join(held))
            git("add", "lines.txt", cwd=at)
            git("commit", "-qm", "feat: lines", cwd=at)

        for name, fixed in (("a clean round", False), ("a fix a ruling accepted", True)):
            with self.subTest(name):
                if fixed:
                    self.setUp()
                put(self.primary, lines)
                git("push", "-q", "origin", "main", cwd=self.primary)
                feature = self.ws / "feat/x" / "repo"
                git("merge", "-q", "--ff-only", "main", cwd=feature)
                task = self.task("2", number=12)
                put(task, [*lines[:10], "new\n", *lines[10:]])
                found = FINDINGS if fixed else CLEAN
                self.epc("review", "record", "repo#12.2", "--md", self.file("f", found))
                if fixed:
                    self.commit(task, "fix: x", name="fix.txt")
                    self.rule("repo#12.2", "1. confirmed: test_x\n")
                put(self.primary, [*lines[:12], "other\n", *lines[13:]])
                git("push", "-q", "origin", "main", cwd=self.primary)
                git("merge", "-q", "--no-edit", "main", cwd=feature)
                before = self.record(12, "#12.2")[1]["rounds"][-1]["change"]
                self.epc("task", "finish", "repo#12.2", "-m", "feat: task 2")
                self.assertNotEqual(self.record(12, "#12.2")[1]["rounds"][-1]["change"], before)
                self.checked()
                if fixed:
                    self.assertIn("run `epc review record 12 ", self.ready_refused())
                else:
                    self.ready()

    def test_a_one_task_feature_whose_task_has_no_review_is_refused(self) -> None:
        self.finish_task("2")
        self.checked()
        self.assertIn(self.head("feat/x")[:12], self.ready_refused())

    def test_a_commit_past_the_finish_of_a_one_task_feature_is_refused_until_a_feature_round(
        self,
    ) -> None:
        self.finish_reviewed_task("2")
        checkout = self.ws / "feat/x" / "repo"
        later = [
            self.commit(checkout, "feat: later", name="later.txt"),
            self.commit(checkout, "feat: more\n\nTask: #12.2", name="more.txt"),
        ]
        self.checked()
        refused = self.ready_refused()
        for commit in later:
            self.assertIn(commit[:12], refused)
        self.assertIn("run `epc review record 12 ", refused)
        self.round()
        self.ready()

    def test_a_conflicted_merge_of_the_base_into_a_one_task_feature_is_refused_until_a_feature_round(
        self,
    ) -> None:
        self.finish_reviewed_task("2")
        checkout = self.ws / "feat/x" / "repo"
        self.commit(self.primary, "chore: main moves", name="repo#12.2.txt")
        git("push", "-q", "origin", "main", cwd=self.primary)
        git("merge", "-q", "--no-edit", "-X", "ours", "origin/main", cwd=checkout)
        self.checked()
        self.assertIn(self.head("feat/x")[:12], self.ready_refused())
        self.round()
        self.ready()

    def test_a_one_task_feature_is_ready_in_a_clone_without_the_commit_its_task_review_read(
        self,
    ) -> None:
        self.finish_reviewed_task("2")
        self.prune()
        self.checked()
        self.ready()

    def test_a_commit_origins_base_lacks_is_refused_where_the_local_base_holds_it(self) -> None:
        checkout = self.ws / "feat/x" / "repo"
        unread = self.commit(checkout, "feat: unread", name="unread.txt")
        git("merge", "-q", "--ff-only", "feat/x", cwd=self.primary)
        self.finish_reviewed_task("2")
        self.checked()
        self.assertIn(unread[:12], self.ready_refused())

    def test_a_merge_of_the_base_committed_with_its_conflict_marks_is_refused(self) -> None:
        self.finish_reviewed_task("2")
        checkout = self.ws / "feat/x" / "repo"
        self.commit(self.primary, "chore: main moves", name="repo#12.2.txt")
        git("push", "-q", "origin", "main", cwd=self.primary)
        parents = (self.head("feat/x"), self.head("origin/main"))
        tree, conflicts = merge_tree(self.primary, *parents)
        self.assertTrue(conflicts)
        merge = [arg for parent in parents for arg in ("-p", parent)]
        head = git("commit-tree", *merge, "-m", "Merge main", tree, cwd=checkout)
        git("reset", "-q", "--hard", head, cwd=checkout)
        self.checked()
        self.assertIn(head[:12], self.ready_refused())

    def test_a_commit_naming_a_finished_task_past_a_feature_round_is_refused(self) -> None:
        self.task("2", number=12)
        self.epc("review", "record", "repo#12.2", "--md", self.file("f", FINDINGS))
        self.rule("repo#12.2", "1. confirmed: test_x\n")
        self.epc("task", "finish", "repo#12.2", "-m", "feat: task 2")
        self.round()
        checkout = self.ws / "feat/x" / "repo"
        later = self.commit(checkout, "feat: more\n\nTask: #12.2", name="more.txt")
        self.checked()
        self.assertIn(later[:12], self.ready_refused())

    def test_a_commit_naming_a_cancelled_task_is_refused(self) -> None:
        self.finish_reviewed_task("2")
        text = self.host.issues[REPO][12]["body"]
        self.host.edit(REPO, 12, body=text.rstrip() + "\n- [ ] `#12.3` Third: Planned\n")
        self.task("3", number=12)
        self.epc("review", "record", "repo#12.3", "--md", self.file("f", FINDINGS))
        self.rule("repo#12.3", "1. confirmed: test_x\n")
        self.epc("task", "cancel", "repo#12.3", "--reason", "dropped")
        checkout = self.ws / "feat/x" / "repo"
        later = self.commit(checkout, "feat: more\n\nTask: #12.3", name="more.txt")
        self.checked()
        self.assertIn(later[:12], self.ready_refused())


class ReadyChecksTest(ReadyCase):
    def setUp(self) -> None:
        super().setUp()
        self.commit(self.ws / "feat/x" / "repo", "feat: work", name="feature.txt")

    def test_two_records_of_one_review_are_refused_naming_both_and_shown_both_by_the_views(
        self,
    ) -> None:
        self.round()
        self.task("2", number=12)
        self.epc("review", "record", "repo#12.2", "--md", self.file("t", CLEAN))
        named = {}
        for key, held in (("feature", self.comments(12)[0]), ("task", self.comments(12)[1])):
            self.host.comment(REPO, 12, "alice", held["body"], "2026-01-01T00:00:00Z")
            named[key] = [str(held["id"]), str(self.comments(12)[-1]["id"])]
        self.checked()
        ruling = ("--round", "1", "--file", self.file("r", "1. fixed\n"))
        refused = {
            "a feature's record": (
                "feature",
                self.epc("review", "record", "12", *ruling, ok=False),
            ),
            "a task's record": (
                "task",
                self.epc("review", "record", "repo#12.2", *ruling, ok=False),
            ),
            "epc pr ready": ("feature", self.ready(ok=False)),
        }
        for name, (key, run) in refused.items():
            with self.subTest(name):
                self.assertEqual(run.returncode, 1, run.stdout)
                for comment in named[key]:
                    self.assertRegex(run.stderr, rf"comments [0-9, ]*\b{comment}\b")
        for key, args in (
            ("feature", ("review", "view", "12")),
            ("task", ("task", "view", "repo#12.2")),
        ):
            with self.subTest(args):
                out = self.epc(*args).stdout
                for comment in named[key]:
                    self.assertIn(f"1 round recorded in comment {comment}\n", out)
                self.assertEqual(out.count("round 1 ("), 2, out)

    def head_config(self, text: str, encoding: str = "utf-8") -> str:
        """The commit of an epicycle.json holding text, made without its checks."""
        checkout = self.ws / "feat/x" / "repo"
        (checkout / "epicycle.json").write_text(text, encoding=encoding)
        git("add", "epicycle.json", cwd=checkout)
        git(*HOOKLESS, "commit", "-q", "-m", "chore: change the config", cwd=checkout)
        return self.head("feat/x")

    def test_the_epicycle_json_of_a_head_is_judged_by_the_release_that_reads_it(self) -> None:
        self.assertEqual(self.gate(self.head("feat/x")), [])
        for text, named in (
            ('{"check": "true"}', None),
            ('{"minimum_version": "v0.9.0"}', None),
            ('{"minimum_version": "v0.10.0", "gates": "true"}', "v0.10.0"),
            ('{"gates": "true"}', "'gates'"),
            ("{", "not valid JSON"),
            ("[]", "JSON object"),
        ):
            with self.subTest(text):
                sha = self.head_config(text)
                found = self.gate(sha)
                self.assertEqual(len(found), 1 if named else 0, found)
                for line in found:
                    for word in (sha[:12], "epicycle.json", str(named)):
                        self.assertIn(word, line)

    def test_the_epicycle_json_of_a_head_is_read_through_a_link_and_refused_in_another_encoding(
        self,
    ) -> None:
        with self.subTest("not UTF-8"):
            found = self.gate(self.head_config('{"check": "é"}', encoding="latin-1"))
            self.assertEqual(len(found), 1)
            self.assertIn("not valid JSON", found[0])
        with self.subTest("a link"):
            checkout = self.ws / "feat/x" / "repo"
            (checkout / "real.json").write_text('{"gates": "true"}')
            (checkout / "epicycle.json").unlink()
            (checkout / "epicycle.json").symlink_to("real.json")
            git("add", "epicycle.json", "real.json", cwd=checkout)
            git(*HOOKLESS, "commit", "-q", "-m", "chore: link the config", cwd=checkout)
            found = self.gate(self.head("feat/x"))
            self.assertEqual(len(found), 1)
            self.assertIn("'gates'", found[0])

    def gate(self, sha: str) -> list[str]:
        """The problems that the epc v0.9.0 finds in the epicycle.json of the head sha."""
        pull = cast(provider.Details, SimpleNamespace(sha=sha))
        with mock.patch.object(launcher, "own_release", return_value="v0.9.0"):
            return review.config_gate(self.primary, pull)

    def test_epc_pr_ready_reads_the_epicycle_json_of_the_head_not_that_of_the_worktree(
        self,
    ) -> None:
        sha = self.head_config('{"gates": "true"}')
        self.host.pulls[REPO][13]["head"]["sha"] = sha
        self.host.commit(REPO, sha, "2026-01-01T00:00:00Z")
        (self.ws / "feat/x" / "repo" / "epicycle.json").write_text('{"check": "true"}')
        self.assertRegex(self.ready_refused(), rf"{sha[:12]}: epicycle\.json: .*'gates'")

    def test_epc_pr_ready_refuses_a_commit_made_between_the_feature_review_and_its_record(
        self,
    ) -> None:
        read = self.head("feat/x")
        later = self.commit(self.ws / "feat/x" / "repo", "feat: later", name="later.txt")
        self.epc("review", "record", "12", "--commit", read, "--md", self.file("f", CLEAN))
        self.checked()
        self.assertIn(later[:12], self.ready_refused())

    def test_a_round_on_a_commit_older_than_the_last_rounds_is_refused_and_ready_still_names_its_defect(
        self,
    ) -> None:
        older = self.head("feat/x")
        self.commit(self.ws / "feat/x" / "repo", "feat: later", name="later.txt")
        self.round(("lg", FINDINGS))
        path = self.file("f", CLEAN)
        run = self.epc("review", "record", "12", "--commit", older, "--md", path, ok=False)
        self.assertEqual(run.returncode, 1)
        self.assertIn(self.head("feat/x")[:12], run.stderr)
        self.checked()
        self.assertIn("findings 1, 2 have no ruling", self.ready_refused())

    def test_epc_review_record_takes_a_round_on_the_last_rounds_head_where_one_defect_is_ruled_fixed_and_another_confirmed(
        self,
    ) -> None:
        two = (
            FINDINGS.replace("2. suggestion", "2. defect")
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
            self.file("r", "1. fixed\n2. confirmed: test_y\n"),
        )
        self.round(("md", "Defects: 0, suggestions: 0\n"))
        self.assertEqual(len(self.record(12, "feature")[1]["rounds"]), 2)

    def test_a_commit_after_a_tasks_last_ruling_is_refused_until_a_new_ruling(self) -> None:
        self.round()
        checkout = self.task("2", number=12)
        self.epc("review", "record", "repo#12.2", "--md", self.file("f", FINDINGS))
        self.commit(checkout, "fix: x", name="fix.txt")
        self.rule("repo#12.2", "1. confirmed: test_x\n")
        self.commit(checkout, "feat: later", name="later.txt")
        ruling = "`epc review record repo#12.2 --round 1 --file <rulings>`"
        finish = ("task", "finish", "repo#12.2", "-m", "feat: task 2")
        before = self.head("feat/x")
        run = self.epc(*finish, ok=False)
        self.assertEqual((run.returncode, self.head("feat/x")), (1, before), run.stdout)
        self.assertIn(ruling, run.stderr)
        self.finish_unread("2")
        self.checked()
        refused = self.ready_refused()
        self.assertIn(self.head("feat/x")[:12], refused)
        self.assertIn(ruling, refused)
        self.assertNotIn("epc review record 12 ", refused)
        again = self.file("rulings", "1. confirmed: test_x\n")
        run = self.epc("review", "record", "repo#12.2", "--round", "1", "--file", again)
        head = self.head("feat/x")
        self.assertIn(f"the ruling covers {before[:12]}..{head[:12]}: read it\n", run.stdout)
        self.ready()

    def test_a_ruling_on_an_earlier_round_covers_the_commits_since_and_names_their_range(
        self,
    ) -> None:
        checkout = self.task("2", number=12)
        self.epc("review", "record", "repo#12.2", "--md", self.file("f", FINDINGS))
        self.rule("repo#12.2", "1. confirmed: test_x\n")
        read = self.commit(checkout, "fix: x", name="fix.txt")
        self.epc("review", "record", "repo#12.2", "--md", self.file("g", CLEAN))
        ruling = ("--round", "1", "--file", self.file("r", "2. fixed\n"))
        run = self.epc("review", "record", "repo#12.2", *ruling)
        self.assertNotIn("the ruling covers", run.stdout)
        for name in ("y.txt", "z.txt"):
            later = self.commit(checkout, "fix: y", name=name)
            run = self.epc("review", "record", "repo#12.2", *ruling)
            self.assertIn(f"the ruling covers {read[:12]}..{later[:12]}: read it\n", run.stdout)
        self.epc("task", "finish", "repo#12.2", "-m", "feat: task 2")

    def finish_beside_another(self, refused: bool = False) -> subprocess.CompletedProcess[str]:
        """Finishes a reviewed task whose feature changed a line next to the task's
        after the review.
        refused: the host refuses to edit the record."""
        checkout, lines = self.ws / "feat/x" / "repo", [f"line {at}\n" for at in range(20)]

        def put(at: Path, held: list[str]) -> None:
            (at / "lines.txt").write_text("".join(held))
            git("add", "lines.txt", cwd=at)
            git("commit", "-qm", "feat: lines", cwd=at)

        put(checkout, lines)
        self.round()
        task = self.task("2", number=12)
        put(task, [*lines[:10], "new\n", *lines[10:]])
        self.epc("review", "record", "repo#12.2", "--md", self.file("f", CLEAN))
        put(checkout, [*lines[:12], "other\n", *lines[13:]])
        self.round()
        comment = self.record(12, "#12.2")[0]
        self.before = comment["body"]
        if refused:
            self.host.refuse(f"/repos/{REPO}/issues/comments/{comment['id']}")
        return self.epc("task", "finish", "repo#12.2", "-m", "feat: task 2")

    def test_a_reviewed_task_passes_beside_a_line_its_feature_changed(self) -> None:
        self.finish_beside_another()
        comment, data = self.record(12, "#12.2")
        change = review.commit_change(self.primary, self.head("feat/x"))
        self.assertEqual(data["rounds"][-1]["change"], change)
        self.assertEqual(comment["body"].split("\n")[1:], self.before.split("\n")[1:])
        self.checked()
        self.ready()

    def test_a_finish_whose_record_the_host_refuses_says_so_and_ready_asks(self) -> None:
        run = self.finish_beside_another(refused=True)
        self.assertIn("cannot update the task review of repo#12.2", run.stdout)
        self.checked()
        self.assertIn("repo#12.2, changed since round 1", self.ready_refused())

    def test_a_record_that_misses_the_finished_change_names_the_ready_command_of_its_repo(
        self,
    ) -> None:
        holder = SimpleNamespace(repo=REPO, reference=f"{REPO}#12")
        held = review.Review(cast("Any", None), cast("Any", holder), "feature", "12")
        for upstream, command in ((False, "`epc pr ready`"), (True, "`epc feature ready`")):
            with (
                self.subTest(command),
                mock.patch.object(review, "commit_change", side_effect=review.Failure("no")),
                mock.patch.object(review.tracking, "goes_upstream", return_value=upstream),
                contextlib.redirect_stdout(io.StringIO()) as out,
            ):
                review.keep_change((held, "a"), self.primary, "b")
                self.assertIn(command, out.getvalue())

    def test_a_reviewed_task_is_read_from_origins_feature_where_that_is_ahead(self) -> None:
        checkout = self.task("2", number=12)
        clean = self.file("f", CLEAN)
        self.epc("review", "record", "repo#12.2", "--md", clean)
        feature = self.ws / "feat/x" / "repo"
        git("push", "-q", "origin", "feat/x", cwd=feature)
        theirs = self.ws / "theirs"
        origin = git("remote", "get-url", "origin", cwd=feature)
        git("clone", "-q", "-b", "feat/x", origin, str(theirs), cwd=self.ws)
        finish = ("task", "finish", "repo#12.2", "-m", "feat: task 2")

        def pushed(name: str) -> None:
            (theirs / name).write_text("theirs\n")
            git("add", name, cwd=theirs)
            git("commit", "-qm", f"feat: {name}", cwd=theirs)
            git("push", "-q", "origin", "feat/x", cwd=theirs)
            git("fetch", "-q", "origin", cwd=checkout)
            git("merge", "-q", "-X", "ours", "--no-edit", "origin/feat/x", cwd=checkout)

        pushed("other.txt")
        # The task's own change is as reviewed; one that origin's commit alters needs a round.
        pushed("repo#12.2.txt")
        self.assertIn("changed since round 1", self.epc(*finish, ok=False).stderr)
        self.epc("review", "record", "repo#12.2", "--md", clean)
        self.epc(*finish)

    def test_a_commit_made_while_the_reviewers_read_is_refused_at_the_finish(self) -> None:
        checkout = self.task("2", number=12)
        read = self.head("task/feat/x/repo-12.2")
        self.commit(checkout, "feat: later", name="later.txt")
        self.epc("review", "record", "repo#12.2", "--commit", read, "--md", self.file("f", CLEAN))
        run = self.epc("task", "finish", "repo#12.2", "-m", "feat: task 2", ok=False)
        self.assertEqual(run.returncode, 1)
        self.assertIn("run `epc review record repo#12.2 --commit <sha> --md <file>`", run.stderr)

    def test_a_clean_round_that_holds_no_change_is_recorded_again_on_the_same_commit(self) -> None:
        self.task("2", number=12)
        head = self.head("task/feat/x/repo-12.2")
        self.host.review_record(REPO, 12, head, review="#12.2")
        clean = ("review", "record", "repo#12.2", "--md", self.file("f", CLEAN))
        self.assertIn("round 2", self.epc(*clean).stdout)
        self.assertIn("round 2: already recorded", self.epc(*clean).stdout)
        self.epc("task", "finish", "repo#12.2", "-m", "feat: task 2")

    def test_a_commit_after_a_tasks_clean_round_is_refused_in_a_clone_without_the_commit_read(
        self,
    ) -> None:
        self.round()
        checkout = self.task("2", number=12)
        self.epc("review", "record", "repo#12.2", "--md", self.file("f", CLEAN))
        self.commit(checkout, "feat: later", name="later.txt")
        self.finish_unread("2")
        self.prune()
        self.checked()
        refused = self.ready_refused()
        self.assertIn(f"{self.head('feat/x')[:12]} (repo#12.2, ", refused)
        self.assertIn("`epc review record 12 --commit <sha> --md <file>`", refused)

    def test_a_reviewed_task_passes_after_its_feature_moved_and_in_a_clone_without_the_commit_read(
        self,
    ) -> None:
        self.round()
        self.task("2", number=12)
        self.epc("review", "record", "repo#12.2", "--md", self.file("f", CLEAN))
        self.finish_reviewed_task("3")
        self.epc("task", "finish", "repo#12.2", "-m", "feat: task 2")
        self.prune()
        self.checked()
        self.ready()

    def test_the_finish_after_a_round_with_a_defect_names_each_ruling_and_the_command(
        self,
    ) -> None:
        self.task("2", number=12)
        outputs = ("--xl", self.file("f", FINDINGS), "--lg", self.file("g", CLEAN))
        self.epc("review", "record", "repo#12.2", *outputs)
        before = self.head("feat/x")
        ruling = "`epc review record repo#12.2 --round 1 --file <rulings>`"
        again = "`epc review record repo#12.2 --commit <sha> --xl <file>`"
        for name, rulings, named in (
            ("unruled", "", ("findings 1, 2", ruling, *review.RULINGS)),
            ("ruled fixed", "1. fixed\n", ("finding 1", ruling, again, *review.RULINGS[1:])),
        ):
            with self.subTest(name):
                if rulings:
                    self.rule("repo#12.2", rulings)
                run = self.epc("task", "finish", "repo#12.2", "-m", "feat: task 2", ok=False)
                self.assertEqual((run.returncode, self.head("feat/x")), (1, before))
                for part in named:
                    self.assertIn(part, run.stderr)

    def test_a_clean_round_is_offered_no_rulings_command(self) -> None:
        self.task("2", number=12)
        self.epc("review", "record", "repo#12.2", "--md", self.file("f", CLEAN))
        again = ("review", "record", "repo#12.2", "--md", self.file("g", FINDINGS))
        for name in ("on the head it read", "once the task is finished"):
            with self.subTest(name):
                self.assertNotIn("--round", self.refused(*again))
            if name == "on the head it read":
                self.epc("task", "finish", "repo#12.2", "-m", "feat: task 2")

    def test_a_finish_run_again_judges_a_commit_that_waits_for_its_push(self) -> None:
        checkout = self.task("2", number=12)
        self.epc("review", "record", "repo#12.2", "--md", self.file("f", FINDINGS))
        self.rule("repo#12.2", "1. confirmed: test_x\n")
        self.commit(checkout, "feat: later", name="later.txt")
        comments, agent = f"/repos/{REPO}/issues/12/comments", {"EPICYCLE_AGENT": "1"}
        finish = ("task", "finish", "repo#12.2", "-m", "feat: task 2")
        self.host.deny(comments, 500)
        self.epc(*finish, ok=False, env=agent)
        self.host.deny(comments, None)
        commit = self.head("feat/x")

        def published() -> str:
            return git("ls-remote", "origin", "refs/heads/feat/x", cwd=self.primary)

        before, body = published(), self.host.issues[REPO][12]["body"]

        def refused(said: str) -> None:
            run = self.epc("task", "finish", "repo#12.2", ok=False)
            self.assertEqual((run.returncode, published()), (1, before), run.stdout)
            self.assertIn(said, run.stderr)

        with self.subTest("a task blocked since"):
            blocked = re.sub("(`#12.2` Second: ).*", r"\1Blocked by #900", body)
            self.host.edit(REPO, 12, body=blocked)
            refused("#900")
            self.host.edit(REPO, 12, body=body)
        with self.subTest("a change that no round read, then the ruling it names"):
            refused("`epc review record repo#12.2 --round 1 --file <rulings>`")
            # The finish removed the task branch; `start` adds one without the change.
            shown = rf"range: \w+\.\.{commit[:12]}\n"
            self.assertRegex(self.epc("review", "view", "repo#12.2").stdout, shown)
            self.epc("task", "start", "repo#12.2")
            self.assertRegex(self.epc("review", "view", "repo#12.2").stdout, shown)
            self.rule("repo#12.2", "1. confirmed: test_x\n")
            held = self.record(12, "#12.2")[1]["rounds"]
            self.assertEqual(held[-1]["change"], review.commit_change(self.primary, commit))
        with self.subTest("a defect without a ruling, then a round on the commit"):
            found = self.file("g", FINDINGS)
            self.epc("review", "record", "repo#12.2", "--commit", commit, "--md", found)
            refused("findings 1, 2 have no ruling")
            path = self.file("r", "1. confirmed: test_x\n2. refuted: not taken\n")
            self.epc("review", "record", "repo#12.2", "--round", "2", "--file", path)
        self.epc("task", "finish", "repo#12.2")
        self.assertIn(commit, published())
        with self.subTest("the task started again, its commit on origin"):
            body = self.host.issues[REPO][12]["body"]
            reopened = re.sub("(`#12.2` Second: ).*", r"\1In progress", body)
            self.host.edit(REPO, 12, body=reopened)
            self.epc("task", "start", "repo#12.2")
            head = self.commit(checkout, "feat: more", name="more.txt")
            self.assertRegex(
                self.epc("review", "view", "repo#12.2").stdout, rf"range: \w+\.\.{head[:12]}\n"
            )

    def test_a_round_is_refused_until_the_last_rounds_defect_is_ruled(self) -> None:
        self.round(("lg", FINDINGS))
        self.commit(self.ws / "feat/x" / "repo", "feat: unrelated", name="unrelated.txt")
        writes = len(self.host.writes)
        again = ("review", "record", "12", "--md", self.file("c", CLEAN))
        run = self.epc(*again, ok=False)
        self.assertEqual(run.returncode, 1)
        self.assertIn("finding 1 unruled", run.stderr)
        self.assertIn("epc review record 12 --round 1 --file <rulings>", run.stderr)
        self.assertEqual(len(self.host.writes), writes)
        self.rule("12", "1. fixed\n")
        self.epc(*again)
        self.assertEqual(len(self.record(12, "feature")[1]["rounds"]), 2)

    def test_epc_pr_ready_refuses_a_finished_task_of_another_feature(self) -> None:
        self.round()
        self.finish_reviewed_task("2")
        self.checked()
        self.host.edit(REPO, 12, title="`feat/z`: another feature")
        self.host.issue(REPO, 14, "alice", title="`feat/x`: a feature", body=TASKS)
        self.host.edit(REPO, 13, body="- Closes #14\n")
        self.assertIn("a task of feat/z", self.ready_refused())

    def test_epc_pr_ready_refuses_a_head_that_lacks_the_last_rounds_commit(self) -> None:
        checkout = self.ws / "feat/x" / "repo"
        start = self.head("feat/x")
        self.commit(checkout, "feat: read", name="read.txt")
        self.round()
        git("reset", "-q", "--hard", start, cwd=checkout)
        self.checked()
        self.assertIn(f"the head {start[:12]} has none of round 1", self.ready_refused())

    def test_epc_pr_ready_names_the_hosts_error_where_the_issue_of_another_features_task_goes_unread(
        self,
    ) -> None:
        self.round()
        self.commit(self.ws / "feat/x/repo", "feat: more\n\nTask: #14.1", name="more.txt")
        self.checked()
        self.host.deny(f"/repos/{REPO}/issues/14", 403)
        refused = self.ready_refused()
        self.assertIn("repo#14.1", refused)
        self.assertIn("403 Forbidden", refused)
