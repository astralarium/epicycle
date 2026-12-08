"""lib/epicycle/release.py in a throwaway repository, run with only git and python3 on PATH, and the
shape of the release workflow, .github/workflows/release.yml, read with the standard library."""

import os
import re
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

from test_epicycle import ENV, ROOT, git, run
from test_commit_message import FOOTER_CASES, bang_message

WORKFLOWS = ROOT / ".github" / "workflows"


def setUpModule():
    global TMP
    TMP = Path(tempfile.mkdtemp(prefix="epicycle-release-test."))


def tearDownModule():
    shutil.rmtree(TMP)


class ReleaseTest(unittest.TestCase):
    def setUp(self):
        self.start()

    def start(self):
        """A fresh repository with one commit and a PATH of git and python3 alone."""
        self.dir = Path(tempfile.mkdtemp(dir=TMP))
        self.repo = self.dir / "repo"
        run("git", "init", "-q", "-b", "main", self.repo, cwd=self.dir)
        git("commit", "-q", "--allow-empty", "-m", "feat: start", cwd=self.repo)
        tools = self.dir / "bin"
        tools.mkdir()
        os.symlink(shutil.which("git", path=ENV["PATH"]), tools / "git")
        os.symlink(sys.executable, tools / "python3")
        self.env = dict(ENV, PATH=str(tools), PYTHONPATH=str(ROOT / "lib"))

    def commit(self, message):
        git("commit", "-q", "--allow-empty", "-m", message, cwd=self.repo)
        return git("rev-parse", "HEAD", cwd=self.repo)

    def release(self, *args):
        return run("python3", "-B", "-m", "epicycle.release", *args, cwd=self.repo, env=self.env, check=False)

    def released(self, tag, *args):
        result = self.release(*args)
        self.assertEqual((result.returncode, result.stdout), (0, f"{tag}\n"), result.stderr)
        return result

    def tag(self, name):
        git("tag", "-a", name, "-m", f"Release {name}", cwd=self.repo)

    def tags(self):
        return git("tag", "--list", "--sort=version:refname", cwd=self.repo).split()

    def assert_released(self, tag, commit, notes):
        self.assertEqual(git("cat-file", "-t", tag, cwd=self.repo), "tag")
        self.assertEqual(git("rev-parse", f"{tag}^{{commit}}", cwd=self.repo), commit)
        self.assertEqual(git("tag", "--list", "--format=%(contents)", tag, cwd=self.repo), notes)

    def assert_refused(self, reason, tags):
        result = self.release()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(reason, result.stderr)
        self.assertEqual(self.tags(), tags)
        return result

    def test_the_next_version_follows_the_commits_since_the_previous_tag_a_breaking_change_bumps_the_minor_below_1_0_a_feat_the_minor_else_the_patch(self):
        self.released("v0.1.0")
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
                    self.commit("chore: settle")
                    self.tag("v1.0.0")
                head = [self.commit(message) for message in messages][-1]
                self.released(tag)
                self.assertEqual(git("rev-parse", f"{tag}^{{commit}}", cwd=self.repo), head)
        self.assertEqual(self.tags(), ["v0.1.0", "v0.1.1", "v0.2.0", "v0.3.0", "v1.0.0", "v1.0.1",
                                       "v1.1.0", "v2.0.0", "v3.0.0"])

    def test_the_tag_message_holds_the_breaking_change_footers_since_the_previous_tag(self):
        self.commit("feat!: an early change\n\nBREAKING CHANGE: rename an early field")
        self.released("v0.1.0")
        self.commit("feat(blocks)!: rename a block\n\nBody.\n\nBREAKING CHANGE: rename the block marker\n"
                    "  `<!-- epicycle:old -->` to `new` in AGENTS.md\n\nRefs: #1\n")
        self.commit("fix: a plain fix\n\nBody without a footer.\n")
        head = self.commit("feat!: drop a key\n\nBREAKING CHANGE: remove the Spec key from ## Workflow\n")
        self.released("v0.2.0")
        self.assert_released("v0.2.0", head, "- rename the block marker `<!-- epicycle:old -->` to `new` in AGENTS.md\n"
                                             "- remove the Spec key from ## Workflow")

    def test_the_first_release_is_v0_1_0_and_major_tags_the_next_major(self):
        first = self.commit("feat!: an early change\n\nBREAKING CHANGE: an early change")
        self.released("v0.1.0")
        self.assert_released("v0.1.0", first, "First release")
        head = self.commit("fix: settle")
        self.released("v1.0.0", "--major")
        self.assert_released("v1.0.0", head, "No breaking changes.")

    def test_the_tag_message_reads_each_footer_as_commit_msg_does(self):
        self.released("v0.1.0")
        minor = 1
        for case, paragraph, footers, refusal in FOOTER_CASES:
            if refusal:
                continue
            with self.subTest(case=case):
                minor += 1
                head = self.commit(bang_message(paragraph))
                self.released(f"v0.{minor}.0")
                self.assert_released(f"v0.{minor}.0", head, "\n".join(f"- {f}" for f in footers))

    def test_the_release_refuses_a_bang_commit_whose_footer_commit_msg_refuses(self):
        for case, paragraph, _, refusal in FOOTER_CASES:
            if not refusal:
                continue
            with self.subTest(case=case):
                self.start()
                self.released("v0.1.0")
                self.commit(bang_message(paragraph))
                self.assert_refused(refusal, ["v0.1.0"])

    def test_the_tag_message_keeps_a_footer_line_opening_with_a_hash(self):
        self.released("v0.1.0")
        head = self.commit("feat!: drop a key\n\nBREAKING CHANGE: remove the Spec key from\n## Workflow in AGENTS.md\n")
        self.released("v0.2.0")
        self.assert_released("v0.2.0", head, "- remove the Spec key from ## Workflow in AGENTS.md")

    def test_the_tag_message_and_bump_leave_out_merge_commits(self):
        self.released("v0.1.0")
        git("switch", "-q", "-c", "fix/change", cwd=self.repo)
        self.commit("fix: change")
        git("switch", "-q", "main", cwd=self.repo)
        git("merge", "-q", "--no-ff", "-m", "Merge branch fix/change\n\nBREAKING CHANGE: the pull request body",
            "fix/change", cwd=self.repo)
        self.released("v0.1.1")
        self.assertEqual(git("tag", "--list", "--format=%(contents)", "v0.1.1", cwd=self.repo), "No breaking changes.")

    def test_the_tag_message_says_no_breaking_changes_when_no_commit_has_a_footer(self):
        self.released("v0.1.0")
        head = self.commit("fix: a plain fix")
        self.released("v0.1.1")
        self.assert_released("v0.1.1", head, "No breaking changes.")

    def test_the_release_takes_v0_10_0_over_v0_9_0_as_the_previous_tag(self):
        for tag in ("v0.2.0", "v0.9.0", "v0.10.0"):
            self.commit(f"feat: change {tag}")
            self.tag(tag)
        head = self.commit("feat: next")
        self.released("v0.11.0")
        self.assert_released("v0.11.0", head, "No breaking changes.")

    def test_the_release_refuses_a_head_that_lacks_the_previous_tag(self):
        git("switch", "-q", "-c", "side", cwd=self.repo)
        self.commit("feat: on a side branch")
        self.tag("v0.1.0")
        git("switch", "-q", "main", cwd=self.repo)
        self.commit("feat: more on main")
        result = self.assert_refused("lacks v0.1.0", ["v0.1.0"])
        self.assertIn("release a main that holds the previous release", result.stderr)

    def test_the_release_refuses_a_head_already_released(self):
        self.released("v0.1.0")
        self.assert_refused("HEAD is still v0.1.0", ["v0.1.0"])


def parse_yaml(text):
    """The block mappings, block sequences and plain or quoted scalars of a workflow file, as dicts,
    lists and strings; a key with no value maps to None, a block scalar (`|`, `>-`) to its raw
    lines joined."""
    lines = []
    for raw in text.splitlines():
        stripped = re.sub(r"(^|\s)#.*", "", raw).rstrip()
        if stripped.strip():
            lines.append((len(stripped) - len(stripped.lstrip()), stripped.strip(), raw))

    def scalar(value):
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            return value[1:-1]
        return value

    def block(i, indent):
        """(node, next line index) of the lines from i at indent."""
        if lines[i][1].startswith("- "):
            items = []
            while i < len(lines) and lines[i][0] == indent and lines[i][1].startswith("- "):
                rest = lines[i][1][2:]
                if ":" in rest and not rest.startswith(("\"", "'")):
                    lines[i] = (indent + 2, rest, lines[i][2])
                    node, i = block(i, indent + 2)
                else:
                    node, i = scalar(rest), i + 1
                items.append(node)
            return items, i
        mapping = {}
        while i < len(lines) and lines[i][0] == indent:
            key, _, value = lines[i][1].partition(":")
            value = value.strip()
            i += 1
            if value in ("|", ">-", ">", "|-"):
                start = i
                while i < len(lines) and lines[i][0] > indent:
                    i += 1
                mapping[key] = "\n".join(raw.strip() for _, _, raw in lines[start:i])
            elif value:
                mapping[key] = scalar(value)
            elif i < len(lines) and (lines[i][0] > indent or (lines[i][0] == indent and lines[i][1].startswith("- "))):
                mapping[key], i = block(i, lines[i][0])
            else:
                mapping[key] = None
        return mapping, i

    return block(0, 0)[0]


class ReleaseWorkflowTest(unittest.TestCase):
    def setUp(self):
        self.release = parse_yaml((WORKFLOWS / "release.yml").read_text())
        self.jobs = self.release["jobs"]

    def needs(self, job):
        """The jobs job waits on, directly or through others."""
        direct = self.jobs[job].get("needs") or []
        direct = [direct] if isinstance(direct, str) else direct
        return set(direct).union(*(self.needs(name) for name in direct))

    def test_the_release_workflow_checks_main_before_it_tags(self):
        self.assertEqual(list(self.release["on"]), ["workflow_dispatch"])
        check = self.jobs["check"]
        self.assertEqual(check["uses"], "./.github/workflows/check.yml")
        self.assertEqual(self.needs("check"), {"main"})
        tagging = [name for name, job in self.jobs.items()
                   if any("epicycle.release" in step.get("run", "") for step in job.get("steps", []))]
        self.assertEqual(tagging, ["tag"])
        self.assertIn("check", self.needs("tag"))
        checkout = self.jobs["tag"]["steps"][0]
        self.assertEqual(checkout["with"]["ref"], "${{ github.sha }}")
        self.assertIn("tag", self.needs("publish"))

    def test_the_release_workflow_fails_a_run_off_main(self):
        guard = self.jobs["main"]["steps"][0]
        self.assertEqual(guard["env"], {"REF": "${{ github.ref }}"})
        for ref, status, said in (("refs/heads/main", 0, ""), ("refs/heads/feat/x", 1, "release: run on main")):
            with self.subTest(ref=ref):
                result = run("bash", "-ec", guard["run"], cwd=ROOT, env=dict(ENV, REF=ref), check=False)
                self.assertEqual(result.returncode, status, result.stderr)
                self.assertIn(said, result.stderr)

    def test_the_check_workflow_runs_as_a_reusable_workflow_and_on_pull_requests_and_pushes_to_main(self):
        check = parse_yaml((WORKFLOWS / "check.yml").read_text())
        self.assertEqual(set(check["on"]), {"pull_request", "push", "workflow_call"})
        self.assertEqual(check["on"]["push"], {"branches": ["main"]})

    def test_the_release_workflow_takes_a_major_input_for_the_major_flag(self):
        major = self.release["on"]["workflow_dispatch"]["inputs"]["major"]
        self.assertEqual((major["type"], major["default"]), ("boolean", "false"))
        self.assertIn("--major", self.jobs["tag"]["steps"][1]["run"])


if __name__ == "__main__":
    unittest.main()
