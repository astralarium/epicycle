"""scripts/release against a local bare remote, run with only git and python3 on PATH.

The kit here is a throwaway checkout of the remote whose ./check fails once a file named `red`
exists, so a commit pushed to the remote's main turns ./check red there alone; it fails a run
without --full too. The stub ./check is in tests/fixtures/release.
"""

import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

from test_epicycle import ENV, FIXTURES, ROOT, git, run
from test_commit_message import FOOTER_CASES, bang_message

RELEASE = ROOT / "scripts" / "release"
STUBS = FIXTURES / "release"


def setUpModule():
    global TMP
    TMP = Path(tempfile.mkdtemp(prefix="epicycle-release-test."))


def tearDownModule():
    shutil.rmtree(TMP)


class ReleaseTest(unittest.TestCase):
    def setUp(self):
        self.start()

    def start(self):
        """A fresh remote, the kit's checkout of it, another clone pushing to it and a PATH of git and
        python3 alone."""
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
        tools = self.dir / "bin"
        tools.mkdir()
        os.symlink(shutil.which("git", path=ENV["PATH"]), tools / "git")
        os.symlink(sys.executable, tools / "python3")
        self.env = dict(ENV, PATH=str(tools))

    def push(self, message, *files):
        """A commit on the remote's main, made from another clone."""
        for name in files:
            (self.other / name).write_text(name + "\n")
        git("add", "-A", cwd=self.other)
        git("commit", "-q", "--allow-empty", "-m", message, cwd=self.other)
        git("push", "-q", "origin", "main", cwd=self.other)
        return git("rev-parse", "HEAD", cwd=self.other)

    def release(self, *args):
        return run(RELEASE, *args, cwd=self.kit, env=self.env, check=False)

    def released(self, *args):
        result = self.release(*args)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result

    def tag(self, name):
        """An annotated tag on the remote's main, made from another clone."""
        git("tag", "-a", name, "-m", f"Release {name}", cwd=self.other)
        git("push", "-q", "origin", f"refs/tags/{name}", cwd=self.other)

    def remote_tags(self):
        return git("for-each-ref", "--sort=version:refname", "--format=%(refname:short)", "refs/tags",
                   cwd=self.remote).split()

    def tag_notes(self, tag):
        return git("tag", "--list", "--format=%(contents)", tag, cwd=self.kit)

    def assert_released(self, tag, commit, notes):
        self.assertEqual(git("cat-file", "-t", tag, cwd=self.kit), "tag")
        self.assertEqual(git("rev-parse", f"{tag}^{{commit}}", cwd=self.kit), commit)
        self.assertEqual(self.tag_notes(tag), notes)
        self.assertEqual(git("rev-parse", f"{tag}^{{commit}}", cwd=self.remote), commit)
        self.assertEqual(git("cat-file", "-p", tag, cwd=self.remote).partition("\n\n")[2].strip(), notes)

    def assert_refused(self, result, reason, tags):
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(reason, result.stderr)
        self.assertEqual(self.remote_tags(), tags)
        self.assertEqual(git("tag", "--list", "--sort=version:refname", cwd=self.kit).split(), tags)

    def test_scripts_release_cuts_v0_1_0_as_the_first_release_and_v1_0_0_with_major(self):
        self.push("feat!: an early change\n\nBREAKING CHANGE: an early change")
        first = self.push("feat: more")
        self.released()
        self.assert_released("v0.1.0", first, "First release")
        head = self.push("fix: settle")
        self.released("--major")
        self.assert_released("v1.0.0", head, "No breaking changes.")
        self.assertEqual(self.remote_tags(), ["v0.1.0", "v1.0.0"])

    def test_scripts_release_tags_origin_main_as_the_next_semantic_version_with_the_breaking_change_footers_as_its_message_and_creates_no_github_release(self):
        self.assertIsNone(shutil.which("gh", path=self.env["PATH"]))
        self.push("feat!: an early change\n\nBREAKING CHANGE: rename an early field")
        self.released()
        self.push("feat(blocks)!: rename a block\n\nBody.\n\nBREAKING CHANGE: rename the block marker\n"
                  "  `<!-- epicycle:old -->` to `new` in AGENTS.md\n\nRefs: #1\n")
        self.push("fix: a plain fix\n\nBody without a footer.\n")
        head = self.push("feat!: drop a key\n\nBREAKING CHANGE: remove the Spec key from ## Workflow\n")
        self.released()
        self.assert_released("v0.2.0", head, "- rename the block marker `<!-- epicycle:old -->` to `new` in AGENTS.md\n"
                                             "- remove the Spec key from ## Workflow")
        self.assertNotEqual(git("rev-parse", "HEAD", cwd=self.kit), head)
        self.assertEqual(git("for-each-ref", "--format=%(refname)", cwd=self.remote).split(),
                         ["refs/heads/main", "refs/tags/v0.1.0", "refs/tags/v0.2.0"])

    def test_scripts_release_bumps_the_major_for_a_breaking_change_the_minor_for_a_feat_and_the_patch_otherwise_and_the_minor_for_a_breaking_change_below_1_0(self):
        self.released()
        steps = [
            ("v0.1.1", ["docs: a note", "fix: a fix"]),
            ("v0.2.0", ["fix: a fix", "feat: a feature", "chore: tidy"]),
            ("v0.3.0", ["feat: a feature", "feat!: a break\n\nBREAKING CHANGE: a break", "fix: a fix"]),
            ("v1.0.1", ["fix: a fix"]),
            ("v1.1.0", ["feat(blocks): a feature", "fix: a fix"]),
            ("v2.0.0", ["refactor!: a break\n\nBREAKING CHANGE: a break", "feat: a feature"]),
            ("v3.0.0", ["fix: a fix\n\nBREAKING CHANGE: a footer alone"]),
        ]
        for tag, messages in steps:
            with self.subTest(tag=tag):
                if tag == "v1.0.1":
                    self.push("chore: settle")
                    self.tag("v1.0.0")
                head = [self.push(message) for message in messages][-1]
                self.released()
                self.assertEqual(git("rev-parse", f"{tag}^{{commit}}", cwd=self.remote), head)
        self.assertEqual(self.remote_tags(), ["v0.1.0", "v0.1.1", "v0.2.0", "v0.3.0", "v1.0.0", "v1.0.1",
                                              "v1.1.0", "v2.0.0", "v3.0.0"])

    def test_release_notes_read_each_footer_as_commit_msg_does(self):
        self.released()
        minor = 1
        for case, paragraph, footers, refusal in FOOTER_CASES:
            if refusal:
                continue
            with self.subTest(case=case):
                minor += 1
                head = self.push(bang_message(paragraph))
                self.released()
                self.assert_released(f"v0.{minor}.0", head, "\n".join(f"- {f}" for f in footers))

    def test_release_refuses_a_bang_commit_whose_footer_commit_msg_refuses(self):
        for case, paragraph, _, refusal in FOOTER_CASES:
            if not refusal:
                continue
            with self.subTest(case=case):
                self.start()
                self.released()
                self.push(bang_message(paragraph))
                self.assert_refused(self.release(), refusal, ["v0.1.0"])

    def test_release_notes_keep_a_footer_line_opening_with_a_hash(self):
        self.released()
        head = self.push("feat!: drop a key\n\nBREAKING CHANGE: remove the Spec key from\n## Workflow in AGENTS.md\n")
        self.released()
        self.assert_released("v0.2.0", head, "- remove the Spec key from ## Workflow in AGENTS.md")

    def test_release_notes_and_bump_leave_out_merge_commits(self):
        self.released()
        git("switch", "-q", "-c", "fix/change", cwd=self.other)
        git("commit", "-q", "--allow-empty", "-m", "fix: change", cwd=self.other)
        git("switch", "-q", "main", cwd=self.other)
        git("merge", "-q", "--no-ff", "-m", "Merge branch fix/change\n\nBREAKING CHANGE: the pull request body",
            "fix/change", cwd=self.other)
        git("push", "-q", "origin", "main", cwd=self.other)
        self.released()
        self.assertEqual(self.tag_notes("v0.1.1"), "No breaking changes.")

    def test_release_notes_say_no_breaking_changes_when_no_commit_has_a_footer(self):
        self.released()
        head = self.push("fix: a plain fix")
        self.released()
        self.assert_released("v0.1.1", head, "No breaking changes.")

    def test_release_takes_v0_10_0_over_v0_9_0_as_the_previous_tag(self):
        for tag in ("v0.2.0", "v0.9.0", "v0.10.0"):
            self.push(f"feat: change {tag}")
            self.tag(tag)
        head = self.push("feat: next")
        self.released()
        self.assert_released("v0.11.0", head, "No breaking changes.")

    def test_release_takes_the_previous_tag_from_the_remote_over_a_stale_local_one(self):
        self.released()
        self.push("feat: more")
        git("tag", "-a", "v0.5.0", "-m", "Made by hand", cwd=self.kit)
        head = self.push("feat: next")
        self.released()
        self.assert_released("v0.2.0", head, "No breaking changes.")
        self.assertEqual(self.remote_tags(), ["v0.1.0", "v0.2.0"])

    def test_release_refuses_a_local_tag_holding_the_next_name(self):
        git("tag", "-a", "v0.1.0", "-m", "Deleted on the remote", cwd=self.kit)
        result = self.release()
        self.assertEqual(result.returncode, 1)
        self.assertIn("a local tag v0.1.0 exists, which origin lacks", result.stderr)
        self.assertEqual(self.remote_tags(), [])

    def test_release_refuses_a_local_tag_differing_from_the_remote_tag_of_its_name_and_names_it(self):
        self.released()
        git("tag", "--delete", "v0.1.0", cwd=self.kit)
        git("tag", "-a", "v0.1.0", "-m", "Made by hand", cwd=self.kit)
        self.push("feat: more")
        result = self.release()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("local tags differ from origin's of the same name: v0.1.0; "
                      "delete them (git tag --delete v0.1.0)", result.stderr)
        self.assertEqual(self.remote_tags(), ["v0.1.0"])

    def test_release_refuses_an_origin_main_that_lacks_the_previous_tag(self):
        self.push("feat: on main")
        git("switch", "-q", "-c", "side", cwd=self.other)
        git("commit", "-q", "--allow-empty", "-m", "feat: on a side branch", cwd=self.other)
        self.tag("v0.1.0")
        git("switch", "-q", "main", cwd=self.other)
        self.push("feat: more on main")
        result = self.release()
        self.assert_refused(result, "lacks v0.1.0", ["v0.1.0"])
        self.assertIn("release a main that holds the previous release", result.stderr)

    def test_release_refuses_a_dirty_tree(self):
        self.push("feat: more")
        (self.kit / "scratch.txt").write_text("work in progress\n")
        self.assert_refused(self.release(), "the working tree has changes", [])

    def test_release_refuses_when_the_fetch_leaves_origin_main_at_the_previous_tag(self):
        self.released()
        self.assert_refused(self.release(), "origin/main is still v0.1.0", ["v0.1.0"])

    def test_release_refuses_a_red_check_on_origin_main(self):
        self.push("feat: turn the check red", "red")
        self.assertFalse((self.kit / "red").exists())
        self.assert_refused(self.release(), "./check --full failed on origin/main", [])
        self.assertEqual(git("worktree", "list", "--porcelain", cwd=self.kit).count("worktree "), 1)

    def test_release_deletes_the_local_tag_when_its_push_fails_so_a_rerun_releases(self):
        hook = self.remote / "hooks" / "pre-receive"
        hook.write_text("#!/bin/sh\necho 'remote refuses' >&2\nexit 1\n")
        os.chmod(hook, 0o755)
        self.assert_refused(self.release(), "the push of v0.1.0 failed, so the local tag is deleted", [])
        hook.unlink()
        self.released()
        self.assertEqual(self.remote_tags(), ["v0.1.0"])


if __name__ == "__main__":
    unittest.main()
