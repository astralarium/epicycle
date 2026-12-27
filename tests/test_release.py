"""lib/epicycle/release.py in a throwaway repository, and the shape of the release workflow."""

from __future__ import annotations

import contextlib
import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from hoststub import HostStub
from test_commit_message import FOOTER_CASES
from test_commit_message import bang_message
from test_epicycle import ENV
from test_epicycle import ROOT
from test_epicycle import git
from test_epicycle import run

sys.path.insert(0, str(ROOT / "lib"))
from epicycle import commit_message  # noqa: E402
from epicycle import environment  # noqa: E402
from epicycle import provider  # noqa: E402
from epicycle import release  # noqa: E402

TOKEN = environment.Secret("token", "the test")

WORKFLOWS = ROOT / ".github" / "workflows"
REPO = "owner/kit"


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


def digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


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
        git("remote", "add", "origin", f"https://github.com/{REPO}.git", cwd=self.repo)
        self.host = HostStub().__enter__()
        self.addCleanup(self.host.__exit__)
        self.host.repo(REPO)
        self.env = dict(ENV, **self.host.env(), PATH=str(tools), PYTHONPATH=str(ROOT / "lib"))

    def commit(self, message: str) -> str:
        git("commit", "-q", "--allow-empty", "-m", message, cwd=self.repo)
        return git("rev-parse", "HEAD", cwd=self.repo)

    def release(self, *args: str) -> subprocess.CompletedProcess[str]:
        for commit in git("rev-list", "HEAD", cwd=self.repo).split():
            self.host.commit_pulls(REPO, commit)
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
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            result.stdout, f"tag={tag}\nmessage={digest(self.message(tag))}\n", result.stderr
        )
        return result

    def message(self, tag: str) -> str:
        return git("tag", "--list", "--format=%(contents)", tag, cwd=self.repo)

    def merged(self, number: int, title: str, body: str, commit: str, **fields: Any) -> None:
        """PR number of REPO, merged as commit."""
        fields = {"repo": REPO, "merged": True, **fields}
        self.host.pull(
            number=number, author="alice", title=title, body=body, merge_commit=commit, **fields
        )

    def tag(self, name: str) -> None:
        git("tag", "-a", name, "-m", f"Release {name}", cwd=self.repo)

    def tags(self) -> list[str]:
        return git("tag", "--list", "--sort=version:refname", cwd=self.repo).split()

    def assert_released(self, tag: str, commit: str, notes: str) -> None:
        self.assertEqual(git("cat-file", "-t", tag, cwd=self.repo), "tag")
        self.assertEqual(git("rev-parse", f"{tag}^{{commit}}", cwd=self.repo), commit)
        self.assertEqual(self.message(tag), notes)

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
        self.assertEqual(self.message("v0.1.1"), "No breaking changes.")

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

    def test_notes_holds_each_release_newest_first_with_its_tags_message(self) -> None:
        self.tag("v0.9.0")
        self.commit("feat!: a break\n\nBREAKING CHANGE: rename a field")
        self.released("v0.10.0")
        with contextlib.chdir(self.repo):
            self.assertEqual(
                release.notes(),
                [
                    {"version": "v0.10.0", "notes": "- rename a field"},
                    {"version": "v0.9.0", "notes": "Release v0.9.0"},
                ],
            )

    def test_the_summary_shows_the_tags_message_as_it_stands_and_both_versions(self) -> None:
        for text in ("- plain", "- rename `a`", "- a\n```\n@user <b> ::error::\n````\n# b"):
            with self.subTest(text=text):
                page = release.summary("v0.2.0", "v0.2.0rc7", text, "owner/kit", "123")
                self.assertIn("v0.2.0rc7", page)
                self.assertIn("gh run download 123 --repo owner/kit --name trial\n", page)
                fence, shown = page.rstrip("\n").rpartition("\n")[2], f"text\n{text}\n"
                self.assertTrue(page.endswith(f"\n{fence}{shown}{fence}\n"), page)
                self.assertEqual(set(fence), {"`"})
                self.assertNotIn(fence, text)

    def test_the_release_refuses_a_head_already_released(self) -> None:
        self.released("v0.1.0")
        self.assert_refused("HEAD is still v0.1.0", ["v0.1.0"])

    def test_a_tag_or_message_other_than_the_builds_is_refused_and_not_made(self) -> None:
        held = digest("First release")
        for built in (("v0.2.0", held), ("", held), ("v0.1.0", digest("other")), ("v0.1.0", "")):
            with self.subTest(built=built):
                result = self.release("--built", *built)
                self.assertEqual((result.returncode, result.stdout), (1, ""), result.stderr)
                self.assertIn("v0.1.0", result.stderr)
                self.assertEqual(self.tags(), [])
        self.released("v0.1.0", "--built", "v0.1.0", held)
        with self.subTest("a re-run after the push goes on"):
            self.released("v0.1.0", "--built", "v0.1.0", held)
        with self.subTest("a re-run whose build showed another message"):
            result = self.release("--built", "v0.1.0", digest("other"))
            self.assertEqual((result.returncode, result.stdout), (1, ""), result.stderr)

    def test_a_re_run_goes_on_where_the_releases_file_opens_with_a_blank_line(self) -> None:
        self.commit_notes("v0.1.0", "\nNotes.\n", "docs: notes")
        for run_of_the_job in ("first", "again"):
            with self.subTest(run_of_the_job):
                self.released("v0.1.0", "--built", "v0.1.0", digest("Notes."))

    def test_a_description_edited_after_the_build_stops_the_tag(self) -> None:
        self.released("v0.1.0")
        head = self.commit("feat!: a break (#7)")
        self.merged(7, "feat!: a break", "BREAKING CHANGE: rename a field", head)
        built = digest("- rename a field")
        self.host.edit(REPO, 7, body="BREAKING CHANGE: rename a key")
        result = self.release("--built", "v0.2.0", built)
        self.assertEqual((result.returncode, self.tags()), (1, ["v0.1.0"]), result.stderr)
        self.host.edit(REPO, 7, body="BREAKING CHANGE: rename a field")
        self.released("v0.2.0", "--built", "v0.2.0", built)

    def test_a_merged_prs_title_and_description_give_the_kind_and_the_notes(self) -> None:
        self.released("v0.1.0")
        for number, message, body, base in (
            (7, "feat!: a title alone (#7)", "Text.\r\n\r\nBREAKING CHANGE: edit a\r\n", "main"),
            (
                8,
                "feat!: a message (#8)\n\nBREAKING CHANGE: stale",
                "BREAKING CHANGE: edit b",
                "main",
            ),
            (9, "fix: a title of its own", "BREAKING CHANGE: edit c\nUsers: edit d", "main"),
            (10, "feat!: into a feature (#10)", "BREAKING CHANGE: edit e", "feat/x"),
            (11, "feat!: no text (#11)", "Text.", "main"),
            (
                12,
                "feat!: an example (#12)",
                "BREAKING CHANGE: edit f\n```\nBREAKING CHANGE: an example\n```\n",
                "main",
            ),
        ):
            head = self.commit(message)
            self.merged(number, "feat!: a break", body, head, base=base)
        git("switch", "-q", "-c", "feat/x", cwd=self.repo)
        self.commit("fix: a step")
        git("switch", "-q", "main", cwd=self.repo)
        git("merge", "-q", "--no-ff", "-m", "Merge feat/x", "feat/x", cwd=self.repo)
        head = git("rev-parse", "HEAD", cwd=self.repo)
        self.merged(13, "feat!: a merge commit", "BREAKING CHANGE: edit g", head)
        self.released("v0.2.0")
        self.assert_released(
            "v0.2.0",
            head,
            "- edit a\n- edit b\n- edit c Users: edit d\n- edit e\n- feat!: a break (#11)\n"
            "- edit f\n- edit g",
        )
        head = self.commit("fix: a small thing (#14)")
        self.merged(14, "feat: a small thing", "```\nBREAKING CHANGE: an example\n```", head)
        self.released("v0.3.0")
        self.assert_released("v0.3.0", head, "No breaking changes.")

    def test_a_prs_message_holds_only_printable_text(self) -> None:
        self.host.pull(
            REPO,
            7,
            "alice",
            title="feat: a\x1b[1m \u202eb",
            body="\u2066c\x00\td\u2069\r\n\x7fé\u2028\u200f!",
        )
        host = provider.GitHub()
        with mock.patch.dict(os.environ, self.host.env()):
            pull = provider.Session(host, TOKEN).pull(REPO, 7)
        self.assertEqual(pull.message, ["feat: a[1m b (#7)", "", "c\td", "é\u200f!"])

    def test_a_commit_that_no_pr_of_the_repo_merged_as_gives_its_own_footer(self) -> None:
        self.released("v0.1.0")
        other = self.commit("docs: a note")
        head = self.commit("feat!: a break (#7)\n\nBREAKING CHANGE: the commit's own")
        self.host.repo("other/kit")
        self.merged(7, "feat!: theirs", "BREAKING CHANGE: theirs", head, repo="other/kit")
        cases: tuple[tuple[str, dict[str, Any], str], ...] = (
            ("no PR of the repo", {}, ""),
            ("a PR merged as another commit", {"commit": other, "sha": head}, "- other\n"),
            # The host gives an open PR the commit of its test merge.
            ("an unmerged PR", {"commit": head, "merged": False}, ""),
        )
        for name, fields, notes in cases:
            with self.subTest(name):
                if fields:
                    self.merged(7, "docs: other", "BREAKING CHANGE: other", **fields)
                self.released("v0.2.0")
                self.assert_released("v0.2.0", head, f"{notes}- the commit's own")
                git("tag", "-d", "v0.2.0", cwd=self.repo)

    def test_a_pr_that_goes_unread_stops_the_release_before_the_tag_naming_the_fix(self) -> None:
        self.released("v0.1.0")
        head = self.commit("feat: a feature (#7)")
        path = f"/repos/{REPO}/commits/{head}/pulls"
        cases: tuple[tuple[int, dict[str, str], str], ...] = (
            (401, {}, "GH_TOKEN"),
            (403, {}, "read access"),
            (404, {}, "read access"),
            (422, {}, "push the commit"),
            (429, {"Retry-After": "60"}, "re-run"),
        )
        for status, headers, fix in cases:
            with self.subTest(status):
                self.host.deny(path, status, headers=headers)
                refused = self.assert_refused(f"{head[:12]} went unread: {status}", ["v0.1.0"])
                self.assertIn(fix, refused.stderr)
        self.host.deny(path, None)
        with self.subTest("no token"):
            held = self.env.pop("GH_TOKEN")
            self.assert_refused("GH_TOKEN", ["v0.1.0"])
            self.env["GH_TOKEN"] = held
        git("remote", "remove", "origin", cwd=self.repo)
        self.assert_refused("git remote set-url origin", ["v0.1.0"])

    def test_with_a_releases_file_a_pr_the_version_does_not_need_may_go_unread(self) -> None:
        self.released("v0.1.0")
        broken = self.commit("feat!: a break\n\nBREAKING CHANGE: a break")
        self.commit_notes("v0.2.0", "Notes.\n", "docs: notes")
        _, later = self.commit_notes("v1.0.0", "Notes.\n", "docs: more notes")
        self.host.deny(f"/repos/{REPO}/commits/{later}/pulls", 403)
        self.released("v0.2.0")
        git("tag", "-d", "v0.2.0", cwd=self.repo)
        self.host.deny(f"/repos/{REPO}/commits/{broken}/pulls", 403)
        self.released("v1.0.0", "--major")

    def test_the_tag_message_has_no_length_limit(self) -> None:
        self.commit_notes("v0.1.0", "A line of notes.\n" * 2**17, "docs: notes")
        self.released("v0.1.0")

    def commit_notes(self, tag: str, text: str, message: str) -> tuple[Path, str]:
        """(releases/<tag>.md, the commit that holds it with text)."""
        path = self.repo / "releases" / f"{tag}.md"
        path.parent.mkdir(exist_ok=True)
        path.write_text(text)
        git("add", "releases", cwd=self.repo)
        return path, self.commit(message)

    def test_the_commits_releases_file_is_the_tags_message_and_the_commits_pick_the_version(
        self,
    ) -> None:
        self.released("v0.1.0")
        text = "# Short notes\n\nRun `epc setup`."
        message = "feat!: a break\n\nBREAKING CHANGE: rename a field"
        path, head = self.commit_notes("v0.2.0", f"{text}\n", message)
        path.write_text("an edit that no commit holds\n")
        build = self.dir / "build"
        shutil.copytree(self.repo, build, symlinks=True)
        self.released("v0.2.0")
        self.assert_released("v0.2.0", head, text)
        with contextlib.chdir(self.repo):
            self.assertEqual(release.notes()[0], {"version": "v0.2.0", "notes": text})
        tagged = self.message("v0.2.0")
        self.repo = build
        with self.subTest("the tag job makes the same message"):
            self.released("v0.2.0", "--built", "v0.2.0", digest(text))
            self.assert_released("v0.2.0", head, tagged)

    def test_an_empty_releases_file_is_refused(self) -> None:
        self.commit_notes("v0.1.0", "\n", "docs: notes")
        result = self.assert_refused("releases/v0.1.0.md is empty", [])
        self.assertEqual(result.stderr.count("\n"), 1, result.stderr)

    def test_a_lightweight_release_tag_is_refused(self) -> None:
        git("tag", "v0.1.0", cwd=self.repo)
        self.assert_refused("v0.1.0", ["v0.1.0"])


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

    def test_the_release_workflow_checks_builds_tags_then_publishes_only_the_releases_wheel(
        self,
    ) -> None:
        on = section(self.text, "on")
        assert on is not None
        self.assertEqual(keys(on, 2), ["workflow_dispatch"])
        self.assertRegex(self.jobs["check"], r"(?m)^    uses: \./\.github/workflows/check\.yml$")
        self.assertEqual(self.needs("check"), {"main"})
        self.assertEqual(self.needs("build"), {"main", "check"})
        self.assertEqual(self.needs("tag"), {"main", "check", "build"})
        self.assertEqual(self.needs("publish"), {"main", "check", "build", "tag"})
        for job in ("build", "tag"):
            steps = section(self.jobs[job], "steps", 4)
            assert steps is not None
            checkout = re.match(r"      - uses: actions/checkout@.*\n((?:        .*\n)*)", steps)
            assert checkout is not None
            self.assertRegex(
                checkout.group(1),
                r"(?m)^        with:\n          ref: \$\{\{ github\.sha \}\}(?: #.*)?$",
            )
        artifacts = re.compile(r"^          name: (\S+)\n          path: (\S+)$", re.M)
        self.assertEqual(
            artifacts.findall(self.jobs["build"]), [("dist", "dist/"), ("trial", "trial/")]
        )
        self.assertEqual(artifacts.findall(self.jobs["publish"]), [("dist", "dist/")])

    def test_only_the_steps_that_make_the_tag_read_prs_and_no_script_holds_an_expression(
        self,
    ) -> None:
        for name, job in self.jobs.items():
            with self.subTest(name):
                reads = name in ("build", "tag")
                self.assertEqual(job.count("${{ github.token }}"), int(reads))
                self.assertEqual("pull-requests" in job, reads)
                if reads:
                    granted = re.findall(
                        r"^      ([\w-]+): (\w+)", section(job, "permissions", 4) or "", re.M
                    )
                    self.assertEqual(granted, [("contents", "read"), ("pull-requests", "read")])
                for script in re.findall(r"^        run: \|\n((?:          .*\n|\n)+)", job, re.M):
                    self.assertNotIn("${{", script)

    def test_only_the_tag_job_reads_the_key_and_only_the_publish_job_takes_an_identity_token(
        self,
    ) -> None:
        for found, job in (("secrets.", "tag"), ("id-token:", "publish")):
            with self.subTest(found):
                self.assertEqual([name for name in self.jobs if found in self.jobs[name]], [job])
        for job in ("tag", "publish"):
            self.assertNotRegex(self.jobs[job], r"pip install|--build|--try")

    def test_the_tag_job_ends_before_its_push_where_its_tag_or_message_differs_from_the_builds(
        self,
    ) -> None:
        for name, output in (("BUILT", "tag"), ("MESSAGE", "message")):
            self.assertIn(
                f"          {name}: ${{{{ needs.build.outputs.{output} }}}}\n", self.jobs["tag"]
            )
        step = re.search(
            r"^      - id: tag\n.*?^        run: \|\n((?:          [^\n]*\n)+)",
            self.jobs["tag"],
            re.M | re.S,
        )
        assert step is not None
        self.assertIn("git push", self.jobs["tag"][step.end() :])
        repo = Path(tempfile.mkdtemp(dir=TMP))
        run("git", "init", "-q", "-b", "main", repo, cwd=TMP)
        git("commit", "-q", "--allow-empty", "-m", "feat: start", cwd=repo)
        (repo / "lib").symlink_to(ROOT / "lib")
        output = repo / "output"
        held = digest("First release")
        for built, message, status, said in (
            ("v0.2.0", held, 1, ""),
            ("", "", 1, ""),
            ("v0.1.0", digest("other"), 1, ""),
            ("v0.1.0", held, 0, f"tag=v0.1.0\nmessage={held}\n"),
        ):
            with self.subTest(built=built, message=message):
                output.write_text("")
                env = dict(
                    ENV,
                    BUILT=built,
                    MESSAGE=message,
                    MAJOR="false",
                    GITHUB_OUTPUT=str(output),
                )
                script = "".join(line[10:] + "\n" for line in step.group(1).splitlines())
                result = run("bash", "-ec", script, cwd=repo, env=env, check=False)
                self.assertEqual((result.returncode, output.read_text()), (status, said))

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
        for job in ("build", "tag"):
            self.assertRegex(self.jobs[job], r"(?m)^          MAJOR: \$\{\{ inputs\.major \}\}$")
            self.assertRegex(self.jobs[job], r"args\+=\(--major\)")


if __name__ == "__main__":
    unittest.main()
