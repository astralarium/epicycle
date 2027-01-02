"""The release script and the release workflow, in throwaway repositories."""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from kit import ENV
from kit import ROOT
from kit import git
from kit import run

WORKFLOWS = ROOT / ".github" / "workflows"


# setUpModule's folder.
TMP: Path


def setUpModule() -> None:
    global TMP
    TMP = Path(tempfile.mkdtemp(prefix="epicycle-release-test."))


def tearDownModule() -> None:
    shutil.rmtree(TMP)


class ReleaseTest(unittest.TestCase):
    def setUp(self) -> None:
        self.repo = Path(tempfile.mkdtemp(dir=TMP))
        git("init", "-q", "-b", "main", cwd=self.repo)
        self.commit("feat: start")

    def commit(self, message: str) -> None:
        git("commit", "-q", "--allow-empty", "-m", message, cwd=self.repo)

    def merge(self, message: str) -> None:
        """Merges a branch of one commit, message, into main."""
        git("switch", "-q", "-c", "side", cwd=self.repo)
        self.commit(message)
        git("switch", "-q", "main", cwd=self.repo)
        git("merge", "-q", "--no-ff", "-m", "Merge branch side", "side", cwd=self.repo)
        git("branch", "-q", "-D", "side", cwd=self.repo)

    def tag(self, name: str) -> None:
        git("tag", "-a", name, "-m", name, cwd=self.repo)

    def release(self, *args: str) -> subprocess.CompletedProcess[str]:
        return run(
            *(sys.executable, "-B", ROOT / ".github" / "release.py", *args),
            cwd=self.repo,
            env=dict(ENV, PYTHONPATH=str(ROOT / "lib")),
            check=False,
        )

    def assert_next(self, tag: str, last: str, *args: str) -> None:
        result = self.release(*args)
        self.assertEqual(result.stdout, f"tag={tag}\nlast={last}\n", result.stderr)

    def assert_refused(self, *parts: str) -> None:
        result = self.release()
        self.assertEqual((result.returncode, result.stdout), (1, ""), result.stderr)
        for part in parts:
            self.assertIn(part, result.stderr)

    def test_the_titles_since_the_last_tag_a_merged_branchs_included_give_the_next_version(
        self,
    ) -> None:
        for last, title, following in (
            ("v0.1.2", "fix: a fix", "v0.1.3"),
            ("v0.2.2", "feat(app): a feature", "v0.3.0"),
            ("v0.3.2", "fix!: a break", "v0.4.0"),
            ("v1.1.2", "Change a thing", "v1.1.3"),
            ("v1.2.0", "feat(bad scope): a", "v1.3.0"),
            ("v1.2.2", "feat: a feature", "v1.3.0"),
            ("v1.2.3", "feat(f()): a", "v1.3.0"),
            ("v1.2.4", "fix(a): see (x)!: y", "v1.2.5"),
            ("v1.2.5", "feat: a! b", "v1.3.0"),
            ("v1.2.6", 'Revert "feat!: a"', "v1.2.7"),
            ("v1.3.2", "feat(app)!: a break", "v2.0.0"),
            ("v1.4.2", "feat(my scope)!: a break", "v2.0.0"),
            ("v1.4.3", "feat(f())!: a break", "v2.0.0"),
            ("v2.0.2", "docs: one title\u2028feat!: of one line", "v2.0.3"),
        ):
            with self.subTest(last=last, title=title):
                self.tag(last)
                self.commit("docs: a note\n\nfeat!: a line of the text")
                self.merge(title)
                self.commit("chore: tidy")
                self.assert_next(following, last)

    def test_major_gives_the_next_major_whatever_the_commits(self) -> None:
        self.tag("v0.1.0")
        self.commit("fix: a fix")
        self.assert_next("v1.0.0", "v0.1.0", "--major")

    def test_the_highest_tag_plain_or_annotated_is_the_last_release(self) -> None:
        self.tag("v0.9.0")
        for last, options, following in (
            ("v0.10.0", (), "v0.10.1"),
            ("v0.11.0", ("-a", "-m", "text"), "v0.11.1"),
        ):
            with self.subTest(last):
                self.commit("feat: a feature")
                git("tag", *options, last, cwd=self.repo)
                self.assert_refused(f"HEAD is still {last}", "re-run the failed jobs")
                self.commit("fix: a fix")
                self.assert_next(following, last)

    def test_a_head_that_lacks_the_last_release_is_refused(self) -> None:
        git("switch", "-q", "-c", "side", cwd=self.repo)
        self.commit("feat: on a side branch")
        self.tag("v0.1.0")
        git("switch", "-q", "main", cwd=self.repo)
        self.commit("feat: more on main")
        self.assert_refused("lacks v0.1.0")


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

    def script(self, job: str) -> str:
        """The one multi-line script of job."""
        (found,) = re.findall(
            r"^        run: \|\n((?:          .*\n|[ \t]*\n)+)", self.jobs[job], re.M
        )
        return "".join(line[10:] + "\n" for line in found.splitlines())

    def test_the_jobs_run_in_order_and_each_publishes_what_the_checked_commit_built(self) -> None:
        on = section(self.text, "on")
        assert on is not None
        self.assertEqual(keys(on, 2), ["workflow_dispatch"])
        self.assertRegex(self.jobs["check"], r"(?m)^    uses: \./\.github/workflows/check\.yml$")
        order = ["main", "check", "build", "tag", "publish", "notes"]
        for at, job in enumerate(order):
            self.assertEqual(self.needs(job), set(order[:at]))
        artifacts = re.compile(r"^          name: (\S+)\n          path: (\S+)$", re.M)
        self.assertEqual(
            artifacts.findall(self.jobs["build"]), [("dist", "dist/"), ("trial", "trial/")]
        )
        self.assertEqual(artifacts.findall(self.jobs["publish"]), [("dist", "dist/")])
        for job, text in self.jobs.items():
            with self.subTest(job):
                refs = re.findall(r"^          ref: (.+?)(?: #.*)?$", text, re.M)
                self.assertEqual(refs, ["${{ github.sha }}"] * text.count("actions/checkout@"))

    def test_only_the_notes_job_may_write_contents_or_gets_a_token_and_it_checks_out_no_code(
        self,
    ) -> None:
        self.assertRegex(self.text, r"(?m)^permissions: \{\}$")
        for found in ("contents: write", "github.token"):
            with self.subTest(found):
                self.assertEqual([job for job in self.jobs if found in self.jobs[job]], ["notes"])
        self.assertNotIn("uses:", self.jobs["notes"])

    def test_the_tag_and_the_notes_take_the_versions_that_the_build_names(self) -> None:
        for job, line in (
            ("build", "tag: ${{ steps.build.outputs.tag }}"),
            ("build", "last: ${{ steps.build.outputs.last }}"),
            ("tag", "BUILT: ${{ needs.build.outputs.tag }}"),
            ("tag", "LAST: ${{ needs.build.outputs.last }}"),
            ("notes", "BUILT: ${{ needs.build.outputs.tag }}"),
            ("notes", "LAST: ${{ needs.build.outputs.last }}"),
        ):
            with self.subTest(job=job, line=line):
                self.assertIn(f" {line}\n", self.jobs[job])

    def test_no_script_holds_an_expression(self) -> None:
        for script in re.findall(r"^ +(?:- )?run: (?!\|)(.+)$", self.text, re.M):
            self.assertNotIn("${{", script)
        for script in re.findall(r"^        run: \|\n((?:          .*\n|\n)+)", self.text, re.M):
            self.assertNotIn("${{", script)

    def test_only_the_tag_job_reads_the_key_and_it_runs_none_of_the_repos_code(self) -> None:
        for found, job in (("secrets.", "tag"), ("id-token:", "publish")):
            with self.subTest(found):
                self.assertEqual([name for name in self.jobs if found in self.jobs[name]], [job])
        self.assertEqual(self.jobs["tag"].count("run:"), 1)
        self.assertNotRegex(self.jobs["tag"], r"python|\./|lib|release\.py")

    def test_the_tag_job_pushes_its_tag_passes_again_and_refuses_once_another_run_released(
        self,
    ) -> None:
        folder = Path(tempfile.mkdtemp(dir=TMP))
        remote, repo = folder / "owner" / "kit.git", folder / "repo"
        git("init", "-q", "--bare", remote, cwd=folder)
        git("init", "-q", "-b", "main", repo, cwd=folder)
        git("config", f"url.{folder}/.insteadOf", "git@github.com:", cwd=repo)
        commits = []
        for title in ("feat: start", "fix: a fix", "fix: another"):
            git("commit", "-q", "--allow-empty", "-m", title, cwd=repo)
            commits.append(git("rev-parse", "HEAD", cwd=repo))
        last, first, second = commits
        git("push", "-q", remote, f"{last}:refs/tags/v0.9.0", cwd=repo)

        def tag(built: str, commit: str) -> subprocess.CompletedProcess[str]:
            # The job's checkout holds the remote's tags and no other.
            git("fetch", "-q", "--prune", remote, "+refs/tags/*:refs/tags/*", cwd=repo)
            env = dict(
                ENV,
                BUILT=built,
                LAST="v0.9.0",
                GITHUB_REPOSITORY="owner/kit",
                GITHUB_SHA=commit,
                RELEASE_KEY="key",
            )
            return run("bash", "-ec", self.script("tag"), cwd=repo, env=env, check=False)

        for name, commit, ok in (
            ("first", first, True),
            ("again", first, True),
            ("the tag on another commit", second, False),
        ):
            with self.subTest(name):
                result = tag("v0.10.0", commit)
                self.assertEqual(result.returncode == 0, ok, result.stderr)
                self.assertEqual(git("rev-parse", "v0.10.0^{commit}", cwd=remote), first)
        # v0.10.0 stands on first.
        for name, built, commit in (
            ("a higher release on this commit", "v0.9.1", first),
            ("a lower release on this commit", "v1.0.0", first),
            ("a higher release on an earlier commit", "v0.9.1", second),
            ("a higher release on a later commit", "v0.9.1", last),
        ):
            with self.subTest(name):
                result = tag(built, commit)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("v0.10.0", result.stderr)
                self.assertEqual(git("tag", "--list", built, cwd=remote), "")

    def test_the_notes_job_makes_one_release_since_the_release_below_it_else_the_last_tag(
        self,
    ) -> None:
        for released, since in (
            ("", "v0.9.0"),
            ("v0.11.0", "v0.9.0"),
            ("v0.11.0 v0.8.0 v0.7.0", "v0.8.0"),
            (None, None),
        ):
            with self.subTest(released=released):
                folder = Path(tempfile.mkdtemp(dir=TMP))
                made = folder / "made"
                gh = folder / "gh"
                listed = (
                    "exit 1"
                    if released is None
                    else f'printf "%s\\n" {released}; [ ! -e "{made}" ] || echo v0.10.0'
                )
                gh.write_text(
                    "#!/bin/sh\n"
                    'case "$2" in\n'
                    f"list) {listed} ;;\n"
                    f'create) echo "$GH_REPO $*" >>"{made}" ;;\n'
                    "esac\n"
                )
                gh.chmod(0o755)
                env = dict(ENV, BUILT="v0.10.0", LAST="v0.9.0", GITHUB_REPOSITORY="owner/kit")
                env["PATH"] = f"{folder}:{env['PATH']}"
                for _ in range(2):
                    result = run(
                        *("bash", "-ec", self.script("notes")), cwd=folder, env=env, check=False
                    )
                    self.assertEqual(result.returncode == 0, since is not None, result.stderr)
                if since is None:
                    self.assertFalse(made.exists())
                    continue
                self.assertEqual(
                    made.read_text(),
                    "owner/kit release create v0.10.0 --verify-tag "
                    f"--generate-notes --notes-start-tag {since}\n",
                )

    def test_the_release_workflow_fails_a_run_off_main(self) -> None:
        self.assertRegex(self.jobs["main"], r"(?m)^          REF: \$\{\{ github\.ref \}\}$")
        for ref, status, said in (
            ("refs/heads/main", 0, ""),
            ("refs/heads/feat/x", 1, "release: run on main"),
        ):
            with self.subTest(ref=ref):
                result = run(
                    *("bash", "-ec", self.script("main")),
                    cwd=ROOT,
                    env=dict(ENV, REF=ref),
                    check=False,
                )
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
        build = self.jobs["build"]
        self.assertRegex(build, r"(?m)^          MAJOR: \$\{\{ inputs\.major \}\}$")
        self.assertRegex(build, r"args\+=\(--major\)")
