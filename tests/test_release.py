"""lib/epicycle/release.py in a throwaway repository, and the shape of the release workflow."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from test_commit_message import FOOTER_CASES
from test_commit_message import bang_message
from test_epicycle import ENV
from test_epicycle import ROOT
from test_epicycle import git
from test_epicycle import run

sys.path.insert(0, str(ROOT / "lib"))
from epicycle import commit_message  # noqa: E402

WORKFLOWS = ROOT / ".github" / "workflows"


# setUpModule's folder.
TMP: Path


def setUpModule() -> None:
    global TMP
    TMP = Path(tempfile.mkdtemp(prefix="epicycle-release-test."))


def tearDownModule() -> None:
    shutil.rmtree(TMP)


def footer_case(name: str) -> tuple[str, list[str] | None, str | None]:
    """(paragraph, footers, refusal) of the case name."""
    for case, paragraph, footers, refusal in FOOTER_CASES:
        if case == name:
            return paragraph, footers, refusal
    raise LookupError(name)


class FooterTest(unittest.TestCase):
    def test_breaking_change_reads_the_text_of_each_footer_commit_msg_accepts(self) -> None:
        for case, paragraph, footers, refusal in FOOTER_CASES:
            if not refusal:
                with self.subTest(case=case):
                    lines = commit_message.message_lines(bang_message(paragraph))
                    self.assertEqual(commit_message.breaking_change(lines), (footers, []))


class ReleaseTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(dir=TMP))
        self.repo = self.dir / "repo"
        run("git", "init", "-q", "-b", "main", self.repo, cwd=self.dir)
        git("commit", "-q", "--allow-empty", "-m", "feat: start", cwd=self.repo)
        tools = self.dir / "bin"
        tools.mkdir()
        found = shutil.which("git", path=ENV["PATH"])
        assert found is not None
        os.symlink(found, tools / "git")
        os.symlink(sys.executable, tools / "python3")
        self.env = dict(ENV, PATH=str(tools), PYTHONPATH=str(ROOT / "lib"))

    def commit(self, message: str) -> str:
        git("commit", "-q", "--allow-empty", "-m", message, cwd=self.repo)
        return git("rev-parse", "HEAD", cwd=self.repo)

    def release(self, *args: str) -> subprocess.CompletedProcess[str]:
        return run(
            "python3",
            "-B",
            "-m",
            "epicycle.release",
            *args,
            cwd=self.repo,
            env=self.env,
            check=False,
        )

    def released(self, tag: str, *args: str) -> subprocess.CompletedProcess[str]:
        result = self.release(*args)
        self.assertEqual((result.returncode, result.stdout), (0, f"{tag}\n"), result.stderr)
        return result

    def tag(self, name: str) -> None:
        git("tag", "-a", name, "-m", f"Release {name}", cwd=self.repo)

    def tags(self) -> list[str]:
        return git("tag", "--list", "--sort=version:refname", cwd=self.repo).split()

    def assert_released(self, tag: str, commit: str, notes: str) -> None:
        self.assertEqual(git("cat-file", "-t", tag, cwd=self.repo), "tag")
        self.assertEqual(git("rev-parse", f"{tag}^{{commit}}", cwd=self.repo), commit)
        self.assertEqual(git("tag", "--list", "--format=%(contents)", tag, cwd=self.repo), notes)

    def assert_refused(self, reason: str, tags: list[str]) -> subprocess.CompletedProcess[str]:
        result = self.release()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(reason, result.stderr)
        self.assertEqual(self.tags(), tags)
        return result

    def test_the_next_version_follows_the_commits_since_the_previous_tag_a_breaking_change_bumps_the_minor_below_1_0_a_feat_the_minor_else_the_patch(
        self,
    ) -> None:
        self.released("v0.1.0")
        steps = [
            ("v0.1.1", ["docs: a note", "fix: a fix"]),
            ("v0.2.0", ["fix: a fix", "feat: a feature", "chore: tidy"]),
            (
                "v0.3.0",
                ["feat: a feature", "feat!: a break\n\nBREAKING CHANGE: a break", "fix: a fix"],
            ),
            ("v1.0.1", ["fix: a fix"]),
            ("v1.1.0", ["feat(blocks): a feature", "fix: a fix"]),
            ("v2.0.0", ["refactor!: a break\n\nBREAKING CHANGE: a break", "feat: a feature"]),
            ("v3.0.0", ["fix: a fix\n\nBREAKING CHANGE: a footer alone"]),
        ]
        for tag, messages in steps:
            with self.subTest(tag=tag):
                if tag == "v1.0.1":
                    self.commit("chore: settle")
                    self.tag("v1.0.0")
                head = [self.commit(message) for message in messages][-1]
                self.released(tag)
                self.assertEqual(git("rev-parse", f"{tag}^{{commit}}", cwd=self.repo), head)
        self.assertEqual(
            self.tags(),
            [
                "v0.1.0",
                "v0.1.1",
                "v0.2.0",
                "v0.3.0",
                "v1.0.0",
                "v1.0.1",
                "v1.1.0",
                "v2.0.0",
                "v3.0.0",
            ],
        )

    def test_the_tag_message_holds_the_footers_of_squash_and_older_task_commits(self) -> None:
        self.commit("feat!: an early change\n\nBREAKING CHANGE: rename an early field")
        self.released("v0.1.0")
        git("switch", "-q", "-c", "feat/blocks", cwd=self.repo)
        self.commit(
            "feat(blocks)!: rename a block\n\nBody.\n\nBREAKING CHANGE: rename the block marker\n"
            "  `<!-- epicycle:old -->` to `new` in AGENTS.md\n\nTask: #1.1\n"
        )
        git("switch", "-q", "main", cwd=self.repo)
        git(
            "merge", "-q", "--no-ff", "-m", "Merge branch feat/blocks", "feat/blocks", cwd=self.repo
        )
        head = self.commit(
            "feat!: drop a key (#2)\n\n- Closes #1\n\n## Delivers\n\n- The key is gone.\n\n"
            "BREAKING CHANGE: remove the Spec key from ## Workflow\n## Decisions\n\n- One key.\n"
        )
        self.released("v0.2.0")
        self.assert_released(
            "v0.2.0",
            head,
            "- rename the block marker `<!-- epicycle:old -->` to `new` in AGENTS.md\n"
            "- remove the Spec key from ## Workflow",
        )

    def test_a_none_footer_is_no_note_and_still_bumps_as_breaking(self) -> None:
        self.released("v0.1.0")
        self.commit("refactor!: tidy\n\nBREAKING CHANGE: none; the blocks update")
        head = self.commit("refactor!: tidy again\n\nBREAKING CHANGE: None.")
        self.released("v0.2.0")
        self.assert_released("v0.2.0", head, "No breaking changes.")

    def test_a_breaking_commit_with_a_missing_or_malformed_footer_gives_its_header(self) -> None:
        self.released("v0.1.0")
        messages = [
            f"feat!: {case}\n\n{paragraph}"
            for case, paragraph, _, refusal in FOOTER_CASES
            if refusal
        ]
        messages += ["feat!: no footer", "fix: an empty footer\n\nBREAKING CHANGE:"]
        headers = [message.split("\n")[0] for message in messages]
        for message in messages:
            head = self.commit(message)
        self.released("v0.2.0")
        self.assert_released("v0.2.0", head, "\n".join(f"- {h}" for h in headers))

    def test_the_first_release_is_v0_1_0_and_major_tags_the_next_major(self) -> None:
        first = self.commit("feat!: an early change\n\nBREAKING CHANGE: an early change")
        self.released("v0.1.0")
        self.assert_released("v0.1.0", first, "First release")
        head = self.commit("fix: settle")
        self.released("v1.0.0", "--major")
        self.assert_released("v1.0.0", head, "No breaking changes.")

    def test_the_tag_message_reads_a_footer_as_commit_msg_does(self) -> None:
        self.released("v0.1.0")
        paragraph, footers, _ = footer_case("a continuation line")
        assert footers is not None
        head = self.commit(bang_message(paragraph))
        self.released("v0.2.0")
        self.assert_released("v0.2.0", head, "\n".join(f"- {f}" for f in footers))

    def test_the_tag_message_keeps_a_footer_line_opening_with_an_issue_number(self) -> None:
        self.released("v0.1.0")
        head = self.commit(
            "feat!: drop a key\n\nBREAKING CHANGE: drop the key of\n#12 in AGENTS.md"
        )
        self.released("v0.2.0")
        self.assert_released("v0.2.0", head, "- drop the key of #12 in AGENTS.md")

    def test_the_tag_message_and_bump_leave_out_merge_commits(self) -> None:
        self.released("v0.1.0")
        git("switch", "-q", "-c", "fix/change", cwd=self.repo)
        self.commit("fix: change")
        git("switch", "-q", "main", cwd=self.repo)
        git(
            "merge",
            "-q",
            "--no-ff",
            "-m",
            "Merge branch fix/change\n\nBREAKING CHANGE: the pull request body",
            "fix/change",
            cwd=self.repo,
        )
        self.released("v0.1.1")
        self.assertEqual(
            git("tag", "--list", "--format=%(contents)", "v0.1.1", cwd=self.repo),
            "No breaking changes.",
        )

    def test_the_tag_message_says_no_breaking_changes_when_no_commit_has_a_footer(self) -> None:
        self.released("v0.1.0")
        head = self.commit("fix: a plain fix")
        self.released("v0.1.1")
        self.assert_released("v0.1.1", head, "No breaking changes.")

    def test_the_release_takes_v0_10_0_over_v0_9_0_as_the_previous_tag(self) -> None:
        for tag in ("v0.2.0", "v0.9.0", "v0.10.0"):
            self.commit(f"feat: change {tag}")
            self.tag(tag)
        head = self.commit("feat: next")
        self.released("v0.11.0")
        self.assert_released("v0.11.0", head, "No breaking changes.")

    def test_the_release_refuses_a_head_that_lacks_the_previous_tag(self) -> None:
        git("switch", "-q", "-c", "side", cwd=self.repo)
        self.commit("feat: on a side branch")
        self.tag("v0.1.0")
        git("switch", "-q", "main", cwd=self.repo)
        self.commit("feat: more on main")
        result = self.assert_refused("lacks v0.1.0", ["v0.1.0"])
        self.assertIn("release a main that holds the previous release", result.stderr)

    def test_notes_prints_each_release_up_to_heads_own_newest_first_with_its_tags_message(
        self,
    ) -> None:
        self.tag("v0.9.0")
        self.commit("feat!: a break\n\nBREAKING CHANGE: rename a field")
        self.released("v0.10.0")
        self.commit("feat!: another\n\nBREAKING CHANGE: drop a key")
        self.commit("feat!: and more\n\nBREAKING CHANGE: move a file")
        self.released("v0.11.0")
        expected = [
            {"version": "v0.11.0", "notes": "- drop a key\n- move a file"},
            {"version": "v0.10.0", "notes": "- rename a field"},
            {"version": "v0.9.0", "notes": "Release v0.9.0"},
        ]
        for checked_out, releases in (("v0.11.0", expected), ("v0.10.0", expected[1:])):
            with self.subTest(checked_out=checked_out):
                git("switch", "-q", "--detach", checked_out, cwd=self.repo)
                result = self.release("--notes")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(result.stdout), releases)

    def test_notes_refuses_a_head_without_a_release_tag(self) -> None:
        self.tag("v0.1.0")
        head = self.commit("fix: unreleased")
        result = self.release("--notes")
        self.assertEqual((result.returncode, result.stdout), (1, ""), result.stderr)
        self.assertIn(head[:12], result.stderr)

    def test_the_release_refuses_a_head_already_released(self) -> None:
        self.released("v0.1.0")
        self.assert_refused("HEAD is still v0.1.0", ["v0.1.0"])


def section(text: str, key: str, indent: int = 0) -> str | None:
    """Returns None where text lacks key."""
    pad = " " * indent
    match = re.search(rf"^{pad}{re.escape(key)}:[^\n]*\n((?:{pad}  .*\n|[ \t]*\n)*)", text, re.M)
    return match and match.group(1)


def keys(text: str, indent: int) -> list[str]:
    return re.findall(rf"^{' ' * indent}([\w-]+):", text, re.M)


class ReleaseWorkflowTest(unittest.TestCase):
    def setUp(self) -> None:
        self.text = (WORKFLOWS / "release.yml").read_text()
        jobs = section(self.text, "jobs")
        assert jobs is not None
        self.jobs = {}
        for name in keys(jobs, 2):
            job = section(jobs, name, 2)
            assert job is not None
            self.jobs[name] = job

    def needs(self, job: str) -> set[str]:
        match = re.search(r"^    needs: \[?([\w, -]+?)\]?$", self.jobs[job], re.M)
        direct = [name.strip() for name in match.group(1).split(",")] if match else []
        return set(direct).union(*(self.needs(name) for name in direct))

    def test_the_release_workflow_checks_main_before_it_tags(self) -> None:
        on = section(self.text, "on")
        assert on is not None
        self.assertEqual(keys(on, 2), ["workflow_dispatch"])
        self.assertRegex(self.jobs["check"], r"(?m)^    uses: \./\.github/workflows/check\.yml$")
        self.assertEqual(self.needs("check"), {"main"})
        self.assertEqual(
            [
                name
                for name, job in self.jobs.items()
                if re.search(r"-m epicycle\.release\b(?! --notes)", job)
            ],
            ["tag"],
        )
        self.assertIn("check", self.needs("tag"))
        steps = section(self.jobs["tag"], "steps", 4)
        assert steps is not None
        checkout = re.match(r"      - uses: actions/checkout@.*\n((?:        .*\n)*)", steps)
        assert checkout is not None
        self.assertRegex(
            checkout.group(1),
            r"(?m)^        with:\n          ref: \$\{\{ github\.sha \}\}(?: #.*)?$",
        )
        self.assertIn("tag", self.needs("publish"))

    def test_the_release_workflow_fails_a_run_off_main(self) -> None:
        guard = re.search(
            r"^      - env:\n          REF: \$\{\{ github\.ref \}\}\n        run: \|\n((?:          .*\n|[ \t]*\n)+)",
            self.jobs["main"],
            re.M,
        )
        assert guard is not None
        script = "".join(line[10:] + "\n" for line in guard.group(1).splitlines())
        for ref, status, said in (
            ("refs/heads/main", 0, ""),
            ("refs/heads/feat/x", 1, "release: run on main"),
        ):
            with self.subTest(ref=ref):
                result = run("bash", "-ec", script, cwd=ROOT, env=dict(ENV, REF=ref), check=False)
                self.assertEqual(result.returncode, status, result.stderr)
                self.assertIn(said, result.stderr)

    def test_the_check_workflow_runs_as_a_reusable_workflow_and_on_pull_requests_and_pushes_to_main(
        self,
    ) -> None:
        on = section((WORKFLOWS / "check.yml").read_text(), "on")
        assert on is not None
        self.assertEqual(set(keys(on, 2)), {"pull_request", "push", "workflow_call"})
        self.assertEqual(section(on, "push", 2), "    branches:\n      - main\n")

    def test_the_release_workflow_takes_a_major_input_for_the_major_flag(self) -> None:
        on = section(self.text, "on")
        assert on is not None
        major = section(on, "major", 6)
        assert major is not None
        self.assertRegex(major, r"(?m)^        type: boolean$")
        self.assertRegex(major, r"(?m)^        default: false$")
        self.assertRegex(self.jobs["tag"], r"(?m)^          MAJOR: \$\{\{ inputs\.major \}\}$")
        self.assertRegex(self.jobs["tag"], r"args=\(--major\)")


if __name__ == "__main__":
    unittest.main()
