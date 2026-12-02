"""scripts/release against a local bare remote and a stub gh on PATH.

The kit here is a throwaway checkout of the remote whose ./check fails once a file named `red`
exists, so a commit pushed to the remote's main turns ./check red there alone. The stub ./check
and the stub gh are in tests/fixtures/release.
"""

import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

from test_agent_kit import ENV, FIXTURES, ROOT, git, run
from test_commit_message import FOOTER_CASES, bang_message

RELEASE = ROOT / "scripts" / "release"
STUBS = FIXTURES / "release"


def setUpModule():
    global TMP
    TMP = Path(tempfile.mkdtemp(prefix="agent-kit-release-test."))


def tearDownModule():
    shutil.rmtree(TMP)


class ReleaseTest(unittest.TestCase):
    def setUp(self):
        self.start()

    def start(self):
        """A fresh remote, the kit's checkout of it, another clone pushing to it and the stub gh."""
        self.dir = Path(tempfile.mkdtemp(dir=TMP))
        self.remote = self.dir / "remote.git"
        seed = self.dir / "seed"
        run("git", "init", "-q", "-b", "main", seed, cwd=self.dir)
        shutil.copy2(STUBS / "check", seed / "check")
        git("add", "-A", cwd=seed)
        git("commit", "-qm", "feat: start", cwd=seed)
        run("git", "clone", "-q", "--bare", seed, self.remote, cwd=self.dir)
        self.kit = self.dir / "kit"
        self.other = self.dir / "other"
        for clone in (self.kit, self.other):
            run("git", "clone", "-q", self.remote, clone, cwd=self.dir)
        self.stubs = self.dir / "bin"
        self.stubs.mkdir()
        shutil.copy2(STUBS / "gh", self.stubs / "gh")
        self.gh_log = self.dir / "gh.log"
        self.env = dict(ENV, PATH=f"{self.stubs}{os.pathsep}{ENV['PATH']}", GH_LOG=str(self.gh_log))

    def push(self, message, *files):
        """A commit on the remote's main, made from another clone."""
        for name in files:
            (self.other / name).write_text(name + "\n")
        git("add", "-A", cwd=self.other)
        git("commit", "-q", "--allow-empty", "-m", message, cwd=self.other)
        git("push", "-q", "origin", "main", cwd=self.other)
        return git("rev-parse", "HEAD", cwd=self.other)

    def release(self, **env):
        return run(RELEASE, cwd=self.kit, env=dict(self.env, **env), check=False)

    def released(self, **env):
        result = self.release(**env)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result

    def gh_calls(self, *command):
        if not self.gh_log.exists():
            return []
        calls = [json.loads(line) for line in self.gh_log.read_text().splitlines()]
        return [c for c in calls if c[:len(command)] == list(command)]

    def remote_tags(self):
        return git("for-each-ref", "--format=%(refname:short)", "refs/tags", cwd=self.remote).split()

    def tag_notes(self, tag):
        return git("tag", "--list", "--format=%(contents)", tag, cwd=self.kit)

    def assert_released(self, tag, commit, notes):
        self.assertEqual(git("cat-file", "-t", tag, cwd=self.kit), "tag")
        self.assertEqual(git("rev-parse", f"{tag}^{{commit}}", cwd=self.kit), commit)
        self.assertEqual(self.tag_notes(tag), notes)
        self.assertEqual(git("rev-parse", f"{tag}^{{commit}}", cwd=self.remote), commit)
        self.assertEqual(self.gh_calls("release", "create")[-1],
                         ["release", "create", tag, "--verify-tag", "--title", tag, "--notes", notes])

    def assert_refused(self, result, reason, tags):
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(reason, result.stderr)
        self.assertEqual(self.remote_tags(), tags)
        self.assertEqual(git("tag", "--list", cwd=self.kit).split(), tags)
        self.assertEqual(len(self.gh_calls("release", "create")), len(tags))

    def test_release_tags_origin_main_as_v1_with_first_release_pushes_it_and_creates_its_release(self):
        self.push("feat!: an early change\n\nBREAKING CHANGE: an early change")
        head = self.push("feat: more")
        self.released()
        self.assert_released("v1", head, "First release")
        self.assertEqual(self.remote_tags(), ["v1"])

    def test_release_tags_the_next_version_with_the_breaking_change_footers_since_the_previous_tag(self):
        self.push("feat!: an early change\n\nBREAKING CHANGE: rename an early field")
        self.released()
        self.push("feat(blocks)!: rename a block\n\nBody.\n\nBREAKING CHANGE: rename the block marker\n"
                  "  `<!-- agent-kit:old -->` to `new` in AGENTS.md\n\nRefs: #1\n")
        self.push("fix: a plain fix\n\nBody without a footer.\n")
        head = self.push("feat!: drop a key\n\nBREAKING CHANGE: remove the Spec key from ## Workflow\n")
        self.released()
        self.assert_released("v2", head, "- rename the block marker `<!-- agent-kit:old -->` to `new` in AGENTS.md\n"
                                         "- remove the Spec key from ## Workflow")
        self.assertNotEqual(git("rev-parse", "HEAD", cwd=self.kit), head)
        self.assertEqual(self.remote_tags(), ["v1", "v2"])

    def test_release_notes_read_each_footer_as_commit_msg_does(self):
        self.released()
        number = 1
        for case, paragraph, footers, refusal in FOOTER_CASES:
            if refusal:
                continue
            with self.subTest(case=case):
                number += 1
                head = self.push(bang_message(paragraph))
                self.released()
                self.assert_released(f"v{number}", head, "\n".join(f"- {f}" for f in footers))

    def test_release_refuses_a_bang_commit_whose_footer_commit_msg_refuses(self):
        for case, paragraph, _, refusal in FOOTER_CASES:
            if not refusal:
                continue
            with self.subTest(case=case):
                self.start()
                self.released()
                self.push(bang_message(paragraph))
                self.assert_refused(self.release(), refusal, ["v1"])

    def test_release_notes_keep_a_footer_line_opening_with_a_hash(self):
        self.released()
        head = self.push("feat!: drop a key\n\nBREAKING CHANGE: remove the Spec key from\n## Workflow in AGENTS.md\n")
        self.released()
        self.assert_released("v2", head, "- remove the Spec key from ## Workflow in AGENTS.md")

    def test_release_notes_leave_out_merge_commits(self):
        self.released()
        git("switch", "-q", "-c", "feat/change", cwd=self.other)
        git("commit", "-q", "--allow-empty", "-m", "feat!: change\n\nBREAKING CHANGE: the change", cwd=self.other)
        git("switch", "-q", "main", cwd=self.other)
        git("merge", "-q", "--no-ff", "-m", "Merge branch feat/change\n\nBREAKING CHANGE: the pull request body",
            "feat/change", cwd=self.other)
        git("push", "-q", "origin", "main", cwd=self.other)
        self.released()
        self.assertEqual(self.tag_notes("v2"), "- the change")

    def test_release_notes_say_no_breaking_changes_when_no_commit_has_a_footer(self):
        self.released()
        head = self.push("fix: a plain fix")
        self.released()
        self.assert_released("v2", head, "No breaking changes.")

    def test_release_takes_v10_over_v9_as_the_previous_tag(self):
        for number in (2, 9, 10):
            self.push(f"feat: change {number}")
            git("tag", "-a", f"v{number}", "-m", f"Release {number}", cwd=self.other)
        git("push", "-q", "origin", "--tags", cwd=self.other)
        head = self.push("feat: next")
        self.released()
        self.assert_released("v11", head, "No breaking changes.")

    def test_release_takes_the_previous_tag_from_the_remote_over_a_stale_local_one(self):
        self.released()
        self.push("feat: more")
        git("tag", "-a", "v5", "-m", "Made by hand", cwd=self.kit)
        head = self.push("feat: next")
        self.released()
        self.assert_released("v2", head, "No breaking changes.")
        self.assertEqual(self.remote_tags(), ["v1", "v2"])

    def test_release_refuses_a_local_tag_holding_the_next_name(self):
        git("tag", "-a", "v1", "-m", "Deleted on the remote", cwd=self.kit)
        result = self.release()
        self.assertEqual(result.returncode, 1)
        self.assertIn("a local tag v1 exists, which origin lacks", result.stderr)
        self.assertEqual(self.remote_tags(), [])
        self.assertEqual(self.gh_calls("release", "create"), [])

    def test_release_refuses_a_dirty_tree(self):
        self.push("feat: more")
        (self.kit / "scratch.txt").write_text("work in progress\n")
        self.assert_refused(self.release(), "the working tree has changes", [])

    def test_release_refuses_when_the_fetch_leaves_origin_main_at_the_previous_tag(self):
        self.released()
        self.assert_refused(self.release(), "origin/main is still v1", ["v1"])

    def test_release_refuses_a_red_check_on_origin_main(self):
        self.push("feat: turn the gate red", "red")
        self.assertFalse((self.kit / "red").exists())
        self.assert_refused(self.release(), "./check failed on origin/main", [])
        self.assertEqual(git("worktree", "list", "--porcelain", cwd=self.kit).count("worktree "), 1)

    def test_release_refuses_a_missing_gh_before_tagging(self):
        tools = self.dir / "tools"
        tools.mkdir()
        os.symlink(shutil.which("git", path=ENV["PATH"]), tools / "git")
        os.symlink(sys.executable, tools / "python3")
        result = run(RELEASE, cwd=self.kit, env=dict(self.env, PATH=f"{tools}{os.pathsep}/bin"), check=False)
        self.assert_refused(result, "gh is missing", [])

    def test_release_refuses_a_signed_out_gh_before_tagging(self):
        self.assert_refused(self.release(GH_AUTH_STATUS="1"), "gh is signed out", [])

    def test_release_reports_a_failed_github_release_after_pushing_the_tag(self):
        result = self.release(GH_RELEASE_STATUS="1")
        self.assertEqual(result.returncode, 1)
        self.assertIn("v1 is pushed, but gh could not create its release", result.stderr)
        self.assertEqual(self.remote_tags(), ["v1"])

    def test_release_deletes_the_local_tag_when_its_push_fails_so_a_rerun_releases(self):
        hook = self.remote / "hooks" / "pre-receive"
        hook.write_text("#!/bin/sh\necho 'remote refuses' >&2\nexit 1\n")
        os.chmod(hook, 0o755)
        self.assert_refused(self.release(), "the push of v1 failed, so the local tag is deleted", [])
        hook.unlink()
        self.released()
        self.assertEqual(self.remote_tags(), ["v1"])


if __name__ == "__main__":
    unittest.main()
