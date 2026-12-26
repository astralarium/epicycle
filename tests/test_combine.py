"""epc repo combine: another clone's work joining a repo of the workspace."""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

import test_repo_add
from test_epicycle import EPC
from test_epicycle import git
from test_epicycle import run
from test_epicycle import tree

setUpModule = test_repo_add.setUpModule
tearDownModule = test_repo_add.tearDownModule

# A git command a line prints.
PRINTED = re.compile(r"`((?:git|mv) [^`]+)`")


def commit(folder: Path, name: str) -> str:
    (folder / name).write_text(f"{name}\n")
    git("add", "--", name, cwd=folder)
    git("commit", "-qm", f"chore: {name}", cwd=folder)
    return git("rev-parse", "HEAD", cwd=folder)


def branched(folder: Path, branch: str, name: str, start: str = "main") -> str:
    """The commit of the new branch at branch; the checkout ends on main."""
    git("switch", "-q", "--no-track", "-c", branch, start, cwd=folder)
    made = commit(folder, name)
    git("switch", "-q", "main", cwd=folder)
    return made


def refs(folder: Path, *patterns: str) -> list[str]:
    return git("for-each-ref", "--format=%(refname)", *patterns, cwd=folder).splitlines()


def printed(pattern: str, text: str) -> str:
    """The first group of pattern in text, the whole match without one."""
    found = re.search(pattern, text)
    assert found is not None, f"{pattern} not in {text}"
    return found[1] if found.re.groups else found[0]


class CombineCase(test_repo_add.RepoAddCase):
    def setUp(self) -> None:
        super().setUp()
        self.workspace("app")
        self.primary = self.ws / "main" / "app"
        self.origin = self.dir / "app.git"

    def clone(self, folder: str = "app-2", url: Path | None = None) -> Path:
        target = self.dir / folder
        run("git", "clone", "-q", url or self.origin, target, cwd=self.dir)
        return target

    def combine(self, path: object, *args: str) -> str:
        return self.epc("repo", "combine", path, *args, cwd=self.ws).stdout

    def refused_combine(self, path: object, *args: str) -> str:
        result = self.epc("repo", "combine", path, *args, cwd=self.ws, check=False)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)
        return result.stderr

    def follow(self, command: str, *values: str) -> subprocess.CompletedProcess[str]:
        """Runs a printed command, each `<…>` filled from values in turn."""
        for value in values:
            command = re.sub(r"<[^>]*>", value, command, count=1)
        args = shlex.split(command)
        if args[0] == "epc":
            return self.epc(*args[1:], cwd=self.ws)
        return run(*args, cwd=self.ws, env=self.env)

    def held(self, commit_id: str) -> bool:
        return bool(refs(self.primary, f"--contains={commit_id}"))


class CombineTest(CombineCase):
    def test_combine_brings_unpushed_branches_and_writes_nothing_in_the_clone(self) -> None:
        clone = self.clone()
        git("push", "-q", "origin", "main:feat/old", cwd=clone)
        new = branched(clone, "feat/new", "new")
        ahead = branched(clone, "feat/old", "ahead", "origin/feat/old")
        git("branch", "feat/merged", "main", cwd=clone)
        os.utime(clone / "README.md", (1, 1))  # a status that writes would refresh the index
        before = tree(clone)

        out = self.combine(clone)

        self.assertEqual(tree(clone), before)
        self.assertEqual(
            refs(self.primary, "refs/heads"),
            ["refs/heads/feat/new", "refs/heads/feat/old", "refs/heads/main"],
        )
        self.assertEqual(
            git("rev-parse", "feat/new", "feat/old", cwd=self.primary).split(), [new, ahead]
        )
        upstreams = git(
            "for-each-ref", "--format=%(refname:short)=%(upstream:short)", "refs/heads",
            cwd=self.primary,
        ).split()  # fmt: skip
        self.assertEqual(upstreams[:2], ["feat/new=", "feat/old=origin/feat/old"])
        self.assertIn("remote remove clone-app-2`", out)
        self.follow(printed(r"`(epc worktree add feat/new)`", out))
        self.assertTrue((self.ws / "feat" / "new" / "app" / "new").is_file())

    def test_a_combine_killed_as_it_records_a_start_commit_takes_the_branch_on_its_rerun(
        self,
    ) -> None:
        clone = self.clone()
        branched(clone, "feat/new", "new")
        real = shutil.which("git", path=self.env["PATH"])
        assert real is not None
        shim = self.dir / "killing" / "git"
        shim.parent.mkdir()
        shim.write_text(
            f'#!/bin/sh\ncase "$*" in "config branch.feat/new.epicycleStart "*) kill -9 $PPID; exit 1;; esac\n'
            f'exec {shlex.quote(real)} "$@"\n'
        )
        shim.chmod(0o755)
        plain = self.env
        self.env = dict(plain, PATH=f"{shim.parent}{os.pathsep}{plain['PATH']}")
        self.epc("repo", "combine", clone, cwd=self.ws, check=False)
        self.env = plain
        out = self.combine(clone)
        self.follow(printed(r"`(epc worktree add feat/new)`", out))
        self.assertTrue((self.ws / "feat" / "new" / "app" / "new").is_file())

    def test_each_printed_fix_runs_and_the_clone_ends_only_once_nothing_is_left_there(
        self,
    ) -> None:
        sub_source = self.remote("sub", pinned=False)
        seed = self.clone("seed")
        git(
            "-c",
            "protocol.file.allow=always",
            "submodule",
            "add",
            "-q",
            sub_source,
            "sub",
            cwd=seed,
        )
        git("commit", "-qm", "chore: sub", cwd=seed)
        git("push", "-q", "origin", "main", cwd=seed)
        git("pull", "-q", cwd=self.primary)
        clone = self.clone()
        git("-c", "protocol.file.allow=always", "submodule", "update", "-q", "--init", cwd=clone)

        # What the repo holds already.
        repo_tagged = commit(self.primary, "repo-only")
        git("reset", "-q", "--hard", "HEAD~1", cwd=self.primary)
        git("tag", "v1", repo_tagged, cwd=self.primary)
        git("branch", "wip", "main", cwd=self.primary)
        git("branch", "feat/both", "main", cwd=self.primary)
        git("switch", "-q", "feat/both", cwd=self.primary)
        commit(self.primary, "both-repo")
        git("switch", "-q", "main", cwd=self.primary)

        work = {
            "both": branched(clone, "feat/both", "both-clone"),
            "wip": branched(clone, "wip/a", "wip"),
        }
        git("switch", "-q", "--detach", cwd=clone)
        work["tag"] = commit(clone, "tagged")
        git("tag", "-a", "-m", "v2", "v2", cwd=clone)
        work["other"] = commit(clone, "other")
        git("tag", "v1", cwd=clone)
        git("switch", "-q", "main", cwd=clone)
        linked = self.dir / "linked"
        git("worktree", "add", "-q", "--detach", linked, cwd=clone)
        work["detached"] = commit(linked, "detached")
        (clone / "README.md").write_text("stashed\n")
        git("stash", "push", "-qm", "kept for later", cwd=clone)
        (clone / "README.md").write_text("stashed again\n")
        git("stash", "push", "-qm", "kept too", cwd=clone)
        (clone / "ignored.log").write_text("ignored\n")
        git("remote", "add", "colleague", "https://github.com/bob/app.git", cwd=clone)
        inner = commit(clone / "sub", "inner")
        (clone / "sub" / "inner").write_text("stashed in sub\n")
        git("stash", "push", "-qm", "in sub", cwd=clone / "sub")
        git("add", "sub", cwd=clone)
        git("commit", "-qm", "chore: move sub", cwd=clone)
        # git holds main/x only where no branch is named main.
        git("branch", "-m", "trunk", cwd=clone)
        git("switch", "-q", "-c", "main/x", cwd=clone)
        work["layout"] = commit(clone, "layout")
        git("switch", "-q", "trunk", cwd=clone)
        (clone / "staged").write_text("staged\n")
        git("add", "staged", cwd=clone)
        (clone / "untracked").write_text("untracked\n")

        out = self.combine(clone)

        with self.subTest("each piece of work is named with its folder"):
            for said in (
                f"{clone} holds uncommitted files (staged, untracked)",
                f"{clone} holds ignored files, which go with it: ignored.log",
                f"{clone} holds stash@{{0}} (On main: kept too)",
                f"{clone} has the remote colleague https://github.com/bob/app.git",
                f"{clone / 'sub'} holds commits that no remote of it holds (HEAD, stash@{{0}})",
                f"{linked} holds a commit on no branch",
                "the branch feat/both of clone-app-2",
                "the branch wip/a of clone-app-2",
                "the branch main/x of clone-app-2",
                "holds no tag at the v1 of clone-app-2",
            ):
                self.assertIn(said, out)
            self.assertNotIn("remote remove", out)
        with self.subTest("the repo takes the free tag and keeps its own refs"):
            self.assertEqual(git("rev-parse", "v1", cwd=self.primary), repo_tagged)
            self.assertEqual(git("rev-parse", "v2^{commit}", cwd=self.primary), work["tag"])

        names = iter(f"kept-{number}" for number in range(20))
        kept = {}
        for line in out.splitlines():
            if "no remote of it holds" in line:
                for tip in ("HEAD", "stash@{0}"):
                    self.follow(printed(PRINTED.pattern, line), "origin", tip, next(names))
            elif "stash@{" in line:
                kept[printed(r"stash@\{(\d)\}", line)] = name = next(names)
                self.follow(printed(PRINTED.pattern, line), name)
            elif "holds uncommitted files" in line:
                git("add", "-A", cwd=clone)
                git("commit", "-qm", "chore: work", cwd=clone)
            elif "on no branch" in line:
                self.follow(printed(PRINTED.pattern, line), next(names))
            elif "holds nowhere else" in line or "holds no tag" in line:
                self.follow(printed(PRINTED.pattern, line), next(names))
        # The commits the fixes made on branches the repo now holds differently.
        for _ in range(2):
            out = self.combine(clone)
            if "remote remove" in out:
                break
            self.assertNotIn("delete ", out)
            for line in out.splitlines():
                if "holds nowhere else" in line:
                    self.follow(PRINTED.findall(line)[-1], next(names))

        self.assertIn(f"delete {clone} and {linked}", out)
        # The stash applies in the repo from the branch that brought it.
        git("stash", "apply", "-q", kept["0"], cwd=self.primary)
        self.assertEqual((self.primary / "README.md").read_text(), "stashed again\n")
        work["clone"] = git("rev-parse", "trunk", cwd=clone)
        self.follow(PRINTED.findall(out.splitlines()[-1])[-1])
        self.assertEqual([ref for ref in refs(self.primary) if "clone-" in ref], [])
        for case, made in work.items():
            with self.subTest("held by the repo", case=case):
                self.assertTrue(self.held(made))
        self.assertIn(inner, git("log", "--all", "--format=%H", cwd=sub_source))

    def test_combine_under_fetch_pruning_keeps_a_tag_only_the_repo_holds(self) -> None:
        clone = self.clone()
        git("tag", "only-here", cwd=self.primary)
        git("tag", "only-on-origin", "main", cwd=self.origin)
        for key in ("fetch.prune", "fetch.pruneTags"):
            git("config", key, "true", cwd=self.primary)
        self.combine(clone)
        self.combine(clone)
        self.assertEqual(refs(self.primary, "refs/tags"), ["refs/tags/only-here"])
        git("fetch", "-q", "clone-app-2", cwd=self.primary)
        self.assertEqual(refs(self.primary, "refs/tags"), ["refs/tags/only-here"])

    def test_a_folder_that_is_no_worktree_of_the_clone_holds_the_ending_command_back(
        self,
    ) -> None:
        clone = self.clone()
        replaced, gone, locked = self.dir / "replaced", self.dir / "gone", self.dir / "locked"
        for folder in (replaced, gone, locked):
            git("worktree", "add", "-q", "--detach", folder, cwd=clone)
        git("worktree", "lock", locked, cwd=clone)
        for folder in (replaced, gone, locked):
            shutil.rmtree(folder)
        self.clone("replaced")
        other = branched(replaced, "feat/other", "other")

        out = self.combine(clone)

        self.assertNotIn("remote remove", out)
        self.assertNotIn(f"delete {clone}", out)
        for folder in (replaced, gone, locked):
            line = printed(rf".*records a worktree at {folder}, which.*", out)
            if folder == replaced:
                folder.rename(self.dir / "moved")
            for command in re.findall(r"`([^`]+)`", line)[1:]:
                self.follow(command)
        out = self.combine(clone)
        self.assertIn(f"delete {clone}, then", out)
        self.assertEqual(git("rev-parse", "feat/other", cwd=self.dir / "moved"), other)

    def test_a_moved_clones_worktree_is_repaired_and_its_files_named(self) -> None:
        clone = self.clone()
        linked = self.dir / "linked"
        git("worktree", "add", "-q", "--detach", linked, cwd=clone)
        (linked / "dirt").write_text("dirt\n")
        moved = self.dir / "app-3"
        clone.rename(moved)

        out = self.combine(moved)

        self.assertNotIn("remote remove", out)
        repair = printed(r"`(git -C [^`]* worktree repair <[^`]*)`", out)
        self.follow(repair, str(linked))
        self.assertIn(f"{linked} holds uncommitted files (dirt)", self.combine(moved))

    def test_worktrees_inside_the_clone_tags_of_submodules_and_served_refs_are_no_work(
        self,
    ) -> None:
        source = self.remote("sub", pinned=False)
        git("branch", "release", "main", cwd=source)
        releaser = self.clone("releaser", source)
        git("switch", "-q", "release", cwd=releaser)
        commit(releaser, "released")
        git("tag", "v1", cwd=releaser)
        git("push", "-q", "origin", "v1", ":release", cwd=releaser)
        seed = self.clone("seed")
        git("-c", "protocol.file.allow=always", "submodule", "add", "-q", source, "sub", cwd=seed)
        git("switch", "-q", "--detach", "v1", cwd=seed / "sub")
        git("commit", "-qam", "chore: sub", cwd=seed)
        git("push", "-q", "origin", "main", cwd=seed)
        git("update-ref", "refs/pull/1/head", git("rev-parse", "v1", cwd=releaser), cwd=source)
        clone = self.clone()
        git("-c", "protocol.file.allow=always", "submodule", "update", "-q", "--init", cwd=clone)
        inside = clone / ".wt" / "work"
        git("worktree", "add", "-q", "-b", "feat/inside", inside, cwd=clone)
        git("update-ref", "refs/pull/1/head", commit(seed, "proposed"), cwd=seed)
        git("push", "-q", "origin", "refs/pull/1/head", cwd=seed)
        mirror = self.dir / "mirror.git"
        run("git", "clone", "-q", "--mirror", self.origin, mirror, cwd=self.dir)
        for case, path, folders in (
            ("a worktree inside and a submodule at a tag", clone, f"{clone} and {inside}"),
            ("a mirror of a repo with pull request refs", mirror, str(mirror)),
        ):
            with self.subTest(case):
                out = self.combine(path)
                self.assertIn(f"delete {folders}, then", out)

    def test_git_lfs_files_the_repo_lacks_are_fetched_before_the_clone_is_deleted(self) -> None:
        clone = self.clone()
        stored = Path("lfs") / "objects" / "ab" / "cd" / ("abcd" * 16)
        for folder in (clone / ".git" / stored.parent,):
            folder.mkdir(parents=True)
        (clone / ".git" / stored).write_text("content\n")
        fetch = f"`git -C {self.primary} lfs fetch --all clone-app-2`"
        out = self.combine(clone)
        self.assertIn(f"first run {fetch}", out)
        self.assertIn(f"`epc repo combine {clone}`", out)
        (self.primary / ".git" / stored.parent).mkdir(parents=True)
        (self.primary / ".git" / stored).write_text("content\n")
        self.assertNotIn(fetch, self.combine(clone))

    def test_in_a_workspace_of_two_repos_the_clones_origin_picks_the_repo_each_command_names(
        self,
    ) -> None:
        other = self.remote("lib")
        self.epc("repo", "add", other, cwd=self.ws)
        clone = self.clone("lib-2", other)
        branched(clone, "feat/lib", "lib")
        out = self.combine(clone)
        lib = self.ws / "main" / "lib"
        self.assertEqual(refs(lib, "refs/heads/feat"), ["refs/heads/feat/lib"])
        self.follow(printed(r"`(epc worktree add feat/lib --repo lib)`", out))
        (clone / "untracked").write_text("untracked\n")
        self.assertIn(f"`epc repo combine {clone} --repo lib`", self.combine(clone))

        # A URL two repos list, run from a third that shares the clone's history.
        shared = self.remote("shared")
        docs = self.dir / "docs.git"
        run("git", "clone", "-q", "--bare", shared, docs, cwd=self.dir)
        self.epc("repo", "add", docs, cwd=self.ws)
        config = json.loads((self.ws / "epicycle.json").read_text())
        for repo in ("app", "lib"):
            config["repos"][repo]["remotes"]["upstream"] = str(shared)
        (self.ws / "epicycle.json").write_text(json.dumps(config))
        clone = self.clone("shared-2", shared)
        before = tree(self.ws)
        result = self.epc("repo", "combine", clone, cwd=self.ws / "main" / "docs", check=False)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("the repos app and lib list", result.stderr)
        self.assertIn(f"`epc repo combine {clone} --repo <name>`", result.stderr)
        self.assertEqual(tree(self.ws), before)

    def test_a_bare_repo_with_a_linked_worktree_combines_by_either_path(self) -> None:
        seed = self.clone("seed")
        git("push", "-q", "origin", "main:feat/pushed", cwd=seed)
        bare = self.dir / "bare" / "app.git"
        run("git", "clone", "-q", "--bare", self.origin, bare, cwd=self.dir)
        linked = self.dir / "bare" / "work"
        git("worktree", "add", "-q", "-b", "feat/local", linked, "main", cwd=bare)
        local = commit(linked, "local")
        before = tree(bare)
        for case, path in (("the bare repo", bare), ("its worktree", linked)):
            with self.subTest(case):
                out = self.combine(path)
                self.assertIn(f"delete {bare} and {linked}, then", out)
                self.assertIn("remote remove clone-app-git`", out)
        self.assertEqual(tree(bare), before)
        self.assertEqual(
            refs(self.primary, "refs/heads"), ["refs/heads/feat/local", "refs/heads/main"]
        )
        self.assertEqual(git("rev-parse", "feat/local", cwd=self.primary), local)

    def test_a_clone_and_a_file_inside_a_bare_repos_folder_hold_the_ending_command_back(
        self,
    ) -> None:
        project = self.dir / "project"
        run("git", "clone", "-q", "--bare", self.origin, project, cwd=self.dir)
        linked = project / "feat" / "x"
        git("worktree", "add", "-q", "-b", "feat/x", linked, "main", cwd=project)
        inner = self.clone("project/lib")
        (project / "feat" / "config").write_text("notes\n")

        out = self.combine(project)

        self.assertIn("(feat/config, lib)", out)
        self.assertNotIn("remote remove", out)
        inner.rename(self.dir / "lib")
        (project / "feat" / "config").unlink()
        self.assertIn(f"delete {project} and {linked}, then", self.combine(project))

    def test_the_printed_steps_leave_a_repo_borrowing_objects_whole_without_the_clone(
        self,
    ) -> None:
        clone = self.clone()
        made = branched(clone, "feat/x", "x")
        # The repo borrows from the clone through a repo between them.
        mid = self.dir / "mid.git"
        run("git", "clone", "-q", "--bare", "--shared", clone, mid, cwd=self.dir)
        shutil.rmtree(self.primary)
        run("git", "clone", "-q", "--reference", mid, self.origin, self.primary, cwd=self.dir)

        out = self.combine(clone)

        self.assertNotIn("remote remove", out)
        for command in re.findall(r"`((?:git|rm) [^`]+)`", out):
            self.follow(command)
        out = self.combine(clone)
        self.assertIn(f"delete {clone}, then", out)
        shutil.rmtree(clone)
        git("fsck", cwd=self.primary)
        self.assertEqual(git("rev-parse", "feat/x", cwd=self.primary), made)

    def test_a_detached_commit_is_work_only_while_no_ref_of_the_repo_holds_it(self) -> None:
        seed = self.clone("seed")
        branched(seed, "feat/pushed", "pushed")
        git("push", "-q", "origin", "feat/pushed", cwd=seed)
        clone = self.clone()
        git("switch", "-q", "--detach", "origin/feat/pushed", cwd=clone)
        self.assertIn("remote remove", self.combine(clone))

        git("switch", "-q", "main", cwd=self.primary)
        git("branch", "feat/both", cwd=self.primary)
        made = branched(clone, "feat/both", "both")
        self.combine(clone)
        git("switch", "-q", "--detach", "feat/both", cwd=clone)
        git("branch", "-q", "-D", "feat/both", cwd=clone)
        out = self.combine(clone)
        self.assertIn(f"branch <new name> {made}`", out)
        self.assertNotIn("remote remove", out)

    def test_a_branch_differing_only_in_case_from_a_packed_one_stays_under_the_clones_name(
        self,
    ) -> None:
        git("branch", "feat/x", cwd=self.primary)
        git("pack-refs", "--all", cwd=self.primary)
        held = git("rev-parse", "feat/x", cwd=self.primary)
        clone = self.clone()
        branched(clone, "Feat/X", "other")
        out = self.combine(clone)
        self.assertIn("the branch Feat/X of clone-app-2", out)
        self.assertEqual(git("rev-parse", "feat/x", cwd=self.primary), held)

    def test_a_listed_remote_that_does_not_answer_is_passed_over_with_a_line(self) -> None:
        gone = self.dir / "gone.git"
        git("remote", "add", "al", gone, cwd=self.primary)
        config = json.loads((self.ws / "epicycle.json").read_text())
        config["repos"]["app"]["remotes"]["al"] = str(gone)
        (self.ws / "epicycle.json").write_text(json.dumps(config))
        clone = self.clone()
        git("switch", "-q", "--detach", cwd=clone)
        made = commit(clone, "detached")
        # The repo holds the commit only by what it fetched from al before.
        git("fetch", "-q", clone, "HEAD:refs/remotes/al/feat/q", cwd=self.primary)

        out = self.combine(clone)

        self.assertIn("passed over the remote al of app", out)
        self.assertIn(f"branch <new name> {made}`", out)
        self.origin.rename(self.dir / "away.git")
        failed = self.epc("repo", "combine", clone, cwd=self.ws, check=False)
        self.assertEqual(failed.returncode, 1, failed.stdout)

    def test_a_branch_origin_holds_is_counted_and_gets_no_local_branch(self) -> None:
        bare = self.dir / "mirrored.git"
        seed = self.clone("seed")
        for branch in ("feat/one", "feat/two"):
            branched(seed, branch, branch[-3:])
            git("push", "-q", "origin", branch, cwd=seed)
        run("git", "clone", "-q", "--bare", self.origin, bare, cwd=self.dir)
        out = self.combine(bare)
        self.assertIn("left out 2 branches that origin of app holds", out)
        self.assertIn("epc worktree add <branch> --take", out)
        self.assertEqual(refs(self.primary, "refs/heads"), ["refs/heads/main"])

    def test_clones_in_folders_of_one_name_get_two_remotes(self) -> None:
        self.combine(self.clone("my App"))
        self.combine(self.clone("other/my-app"))
        self.combine(self.dir / "my App")
        self.assertEqual(
            git("remote", cwd=self.primary).splitlines(),
            ["clone-my-app", "clone-my-app-2", "origin"],
        )

    def test_a_clone_without_a_reachable_origin_and_a_submodule_combine(self) -> None:
        for case, edit in (
            ("no origin", ["remote", "remove", "origin"]),
            ("a moved origin", ["remote", "set-url", "origin", str(self.dir / "gone")]),
        ):
            with self.subTest(case):
                clone = self.clone(case.replace(" ", "-"))
                branch = f"feat/{case.replace(' ', '-')}"
                made = branched(clone, branch, "made")
                git(*edit, cwd=clone)
                out = self.combine(clone)
                self.assertIn(f"added the branch {branch}", out)
                self.assertNotIn("has the origin", out)
                self.assertEqual(git("rev-parse", branch, cwd=self.primary), made)
        with self.subTest("a submodule"):
            outer = self.remote("outer", pinned=False)
            holder = self.clone("holder", outer)
            git(
                "-c", "protocol.file.allow=always", "submodule", "add", "-q", self.origin, "app",
                cwd=holder,
            )  # fmt: skip
            made = branched(holder / "app", "feat/inside", "inside")
            out = self.combine(holder / "app")
            gitdir = holder / ".git" / "modules" / "app"
            self.assertIn(f"delete {holder / 'app'} and {gitdir}, then", out)
            self.assertEqual(git("rev-parse", "feat/inside", cwd=self.primary), made)

    def test_each_refusal_names_its_fix_and_changes_nothing(self) -> None:
        shallow = self.dir / "shallow"
        run("git", "clone", "-q", "--depth=1", f"file://{self.origin}", shallow, cwd=self.dir)
        stranger = self.clone("stranger", self.remote("stranger", pinned=False))
        (self.dir / "plain").mkdir()
        clone = self.clone()
        before = tree(self.ws)
        for case, path, fix in (
            ("the repo's own origin", self.origin, "`epc repo combine <another clone>`"),
            ("no clone", self.dir / "plain", "`epc repo combine <folder of a clone>`"),
            ("no folder", self.dir / "absent", "`epc repo combine <folder of a clone>`"),
            ("a shallow clone", shallow, f"`git -C {shallow} fetch --unshallow`"),
            ("the repo itself", self.primary, "`epc repo combine <another clone>`"),
            ("another project", stranger, f"`epc repo add {self.dir / 'stranger.git'}`"),
        ):
            with self.subTest(case):
                self.assertIn(fix, self.refused_combine(path))
                self.assertEqual(tree(self.ws), before)
        with self.subTest("inside a clone outside a workspace"):
            options = ("--repo", "app", "--remote", "alice")
            result = self.epc("repo", "combine", ".", *options, cwd=clone, check=False)
            self.assertEqual(result.returncode, 1, result.stdout)
            self.assertIn(f"`epc repo combine {clone} {' '.join(options)}`", result.stderr)
        with self.subTest("a missing primary checkout"):
            shutil.rmtree(self.primary)
            self.assertIn("run `epc sync`", self.refused_combine(clone))
            self.assertFalse(self.primary.exists())

    def test_the_steps_for_a_listed_repo_leave_one_repo_that_doctor_passes(self) -> None:
        fork = self.dir / "fork.git"
        run("git", "clone", "-q", "--bare", self.origin, fork, cwd=self.dir)
        self.epc("repo", "add", fork, cwd=self.ws)
        self.epc("worktree", "add", "feat/open", "--repo", "fork", cwd=self.ws)
        opened = commit(self.ws / "feat" / "open" / "fork", "open")
        before = tree(self.ws)

        said = self.refused_combine(self.ws / "main" / "fork")

        self.assertEqual(tree(self.ws), before)
        aside = str(self.dir / "aside")
        move, repair, combine, sync = re.findall(r"`([^`]+)`", said)
        self.follow(move, aside)
        self.follow(repair, aside)
        self.assertIn("delete repos.fork from", said)
        config = json.loads((self.ws / "epicycle.json").read_text())
        del config["repos"]["fork"]
        (self.ws / "epicycle.json").write_text(json.dumps(config))
        out = self.follow(combine, aside).stdout
        self.assertIn(f"{self.ws / 'feat' / 'open' / 'fork'}", out)
        self.follow(sync)
        self.assertEqual(git("rev-parse", "feat/open", cwd=self.primary), opened)
        run(sys.executable, "-B", EPC, "doctor", cwd=self.ws, env=self.env)


class ListedUrlTest(CombineCase):
    def test_combine_prints_a_remotes_url_without_its_user_part(self) -> None:
        clone = self.clone()
        for name, user in (("origin", "alice:s3cret"), ("mirror", "s3cret")):
            url = f"https://{user}@example.invalid/{name}.git"
            git("config", f"remote.{name}.url", url, cwd=clone)
        out = self.combine(clone)
        for name in ("origin", "mirror"):
            self.assertIn(f" {name} https://example.invalid/{name}.git, which app does not", out)
        self.assertNotIn("s3cret", out)


class RemoteTest(CombineCase):
    def setUp(self) -> None:
        super().setUp()
        self.fork = self.dir / "alice" / "app.git"
        run("git", "clone", "-q", "--bare", self.origin, self.fork, cwd=self.dir)

    def push(self, remote: Path, branch: str, name: str) -> str:
        """A commit of its own, pushed to the branch of remote."""
        clone = self.clone(f"pusher-{name}", remote)
        git("switch", "-q", "-C", branch, "origin/main", cwd=clone)
        made = commit(clone, name)
        git("push", "-q", "origin", branch, cwd=clone)
        return made

    def listed(self, ws: Path) -> dict[str, str]:
        primary = ws / "main" / "app"
        held = {
            name: git("remote", "get-url", name, cwd=primary)
            for name in git("remote", cwd=primary).splitlines()
            if not name.startswith("clone-")
        }
        config = json.loads((ws / "epicycle.json").read_text())
        self.assertEqual(config["repos"]["app"]["remotes"], held)
        return held

    def unchanged(self) -> tuple[object, str]:
        return tree(self.ws), git("remote", "-v", cwd=self.primary)

    def test_a_forks_clone_and_an_upstreams_clone_end_in_the_same_two_remotes(self) -> None:
        ahead = self.push(self.origin, "main", "upstream-main")
        self.push(self.origin, "feat/up-only", "up-only")
        self.push(self.fork, "feat/fork-only", "fork-only")
        git("pull", "-q", cwd=self.primary)
        forked = self.clone("forked", self.fork)
        branched(forked, "feat/up-only", "mine")
        of_fork = self.outside / "of-fork"
        self.epc("clone", self.fork, "--dir", of_fork, cwd=self.outside)

        looked = self.clone("looked", self.fork)
        self.assertIn(f"`epc repo combine {looked} --remote <name>`", self.combine(looked))
        out = self.combine(forked, "--remote", "origin")
        self.epc("repo", "combine", self.clone("upstreamed"), "--remote", "upstream", cwd=of_fork)

        want = {"origin": str(self.fork), "upstream": str(self.origin)}
        self.assertEqual(self.listed(self.ws), want)
        self.assertEqual(self.listed(of_fork), want)
        self.assertIn("open issues and PRs stay on the upstream", out)
        self.assertEqual(
            refs(self.primary, "refs/remotes/origin"),
            [f"refs/remotes/origin/{name}" for name in ("HEAD", "feat/fork-only", "main")],
        )
        self.assertEqual(
            git(
                "for-each-ref", "--format=%(upstream)", "refs/heads/feat/up-only", cwd=self.primary
            ),
            "",
        )
        for ws in (self.ws, of_fork):
            with self.subTest("a new feature starts from the upstream", ws=ws.name):
                self.epc("worktree", "add", "feat/new", cwd=ws)
                self.assertEqual(git("rev-parse", "HEAD", cwd=ws / "feat" / "new" / "app"), ahead)

    def test_a_diverged_fork_is_named_and_sync_and_doctor_pass_once_merged(self) -> None:
        self.push(self.origin, "main", "upstream-main")
        self.push(self.fork, "main", "fork-main")
        forked = self.clone("forked", self.fork)
        said = "merge upstream's into main on origin, then run `epc sync`"
        self.assertIn(said, self.combine(forked, "--remote", "origin"))
        self.assertNotIn(said, self.combine(forked))
        merger = self.clone("merger", self.fork)
        git("pull", "-q", "--no-rebase", "--no-edit", self.origin, "main", cwd=merger)
        git("push", "-q", "origin", "main", cwd=merger)
        self.epc("sync", cwd=self.ws)
        self.epc("doctor", cwd=self.ws)
        self.assertNotIn(said, self.combine(forked, "--remote", "origin"))

    def test_a_new_origin_takes_the_pushes_of_the_old_origins_pushurl(self) -> None:
        git("config", "remote.origin.pushurl", self.origin, cwd=self.primary)
        out = self.combine(self.clone("forked", self.fork), "--remote", "origin")
        self.assertIn(f"{self.fork}, where pushes go too", out)
        self.assertEqual(
            git("remote", "get-url", "--push", "origin", cwd=self.primary), str(self.fork)
        )

    def test_a_rerun_repairs_a_fetch_of_the_new_origin_that_failed(self) -> None:
        pusher = self.clone("pusher", self.fork)
        git("switch", "-q", "-c", "dev", cwd=pusher)
        made = commit(pusher, "dev")
        git("push", "-q", "origin", "dev", cwd=pusher)
        git("symbolic-ref", "HEAD", "refs/heads/dev", cwd=self.fork)
        git("push", "-q", "origin", ":main", cwd=pusher)
        clone = self.clone("forked", self.fork)
        stored = self.fork / "objects" / made[:2] / made[2:]
        kept = stored.read_bytes()
        stored.chmod(0o644)
        stored.unlink()

        failed = self.epc("repo", "combine", clone, "--remote", "origin", cwd=self.ws, check=False)

        self.assertEqual(failed.returncode, 1, failed.stdout)
        stored.write_bytes(kept)
        self.combine(clone, "--remote", "origin")
        self.assertEqual(
            git("symbolic-ref", "refs/remotes/origin/HEAD", cwd=self.primary),
            "refs/remotes/origin/dev",
        )
        with self.subTest("a fork without a default branch"):
            git("symbolic-ref", "HEAD", "refs/heads/none", cwd=self.fork)
            git("remote", "set-head", "origin", "--delete", cwd=self.primary)
            said = self.refused_combine(clone)
            self.assertIn(f"push one to it, then run `epc repo combine {clone}` again", said)

    def test_a_clone_listed_as_another_name_is_in_git_and_the_config(self) -> None:
        self.combine(self.clone("colleague", self.fork), "--remote", "alice")
        self.assertEqual(
            self.listed(self.ws), {"origin": str(self.origin), "alice": str(self.fork)}
        )
        self.epc("sync", cwd=self.ws)
        self.epc("doctor", cwd=self.ws)

    def test_an_ssh_clone_of_a_repo_listed_by_https_combines_into_it(self) -> None:
        url = "https://github.com/up/app.git"
        git("config", f"url.{self.origin}.insteadOf", url, cwd=self.primary)
        git("remote", "set-url", "origin", url, cwd=self.primary)
        config = json.loads((self.ws / "epicycle.json").read_text())
        config["repos"]["app"]["remotes"]["origin"] = url
        (self.ws / "epicycle.json").write_text(json.dumps(config))
        clone = self.clone("over-ssh")
        git("remote", "set-url", "origin", "git@github.com:up/app.git", cwd=clone)
        before = (self.ws / "epicycle.json").read_text()
        self.assertNotIn("--remote", self.combine(clone))
        self.combine(clone, "--remote", "origin")
        self.assertEqual((self.ws / "epicycle.json").read_text(), before)
        said = self.refused_combine(clone, "--remote", "other")
        self.assertIn(f"`epc repo combine {clone}`", said)

    def test_a_clone_of_the_upstream_goes_to_the_repo_whose_origin_it_is(self) -> None:
        self.epc("repo", "add", f"fork={self.fork}", cwd=self.ws)
        config = json.loads((self.ws / "epicycle.json").read_text())
        config["repos"]["fork"]["remotes"]["upstream"] = str(self.origin)
        (self.ws / "epicycle.json").write_text(json.dumps(config))
        clone = self.clone()
        branched(clone, "feat/mine", "mine")
        self.assertIn("added the branch feat/mine to app", self.combine(clone))

    def test_the_repos_own_checkout_is_no_remote_of_it(self) -> None:
        copy = self.clone("copy", self.primary)
        self.assertNotIn("--remote", self.combine(copy))
        before = self.unchanged()
        said = self.refused_combine(copy, "--remote", "origin")
        self.assertIn(f"`epc repo combine {copy}`", said)
        self.assertEqual(self.unchanged(), before)

    def test_each_remote_refusal_names_its_fix_and_changes_nothing(self) -> None:
        clone = self.clone("forked", self.fork)
        lone = self.clone("lone")
        git("remote", "remove", "origin", cwd=lone)
        lost = self.clone("lost")
        git("remote", "set-url", "origin", self.dir / "gone", cwd=lost)
        git("remote", "add", "bob", self.dir / "bob.git", cwd=self.primary)
        again = f"`epc repo combine {clone}"
        for case, args, fix in (
            ("no origin", (lone, "--remote", "alice"), f"`epc repo combine {lone}`"),
            (
                "a URL git cannot read",
                (lost, "--remote", "alice"),
                f"`git ls-remote {self.dir / 'gone'}` to pass, "
                f"then run `epc repo combine {lost} --remote alice` again",
            ),
            (
                "a name that differs in case",
                (clone, "--remote", "Origin"),
                f"holds origin as {self.origin}",
            ),
            (
                "listed under another name",
                (self.clone(), "--remote", "alice"),
                f"lists {self.origin} as origin",
            ),
            ("a name another URL holds", (clone, "--remote", "bob"), f"{again} --remote <"),
        ):
            with self.subTest(case):
                before = self.unchanged()
                self.assertIn(fix, self.refused_combine(*args))
                self.assertEqual(self.unchanged(), before)
        with self.subTest("an upstream in the way of a new origin"):
            git("remote", "add", "upstream", self.dir / "other.git", cwd=self.primary)
            before = self.unchanged()
            self.assertIn(
                f"holds upstream as {self.dir / 'other.git'}",
                self.refused_combine(clone, "--remote", "origin"),
            )
            self.assertEqual(self.unchanged(), before)
            git("remote", "remove", "upstream", cwd=self.primary)
        with self.subTest("the origin of another repo, whose printed steps end it"):
            self.epc("repo", "add", f"fork={self.fork}", cwd=self.ws)
            before = self.unchanged()
            said = self.refused_combine(clone, "--repo", "app", "--remote", "origin")
            self.assertEqual(self.unchanged(), before)
            move, repair, combine, sync, rerun = re.findall(r"`([^`]+)`", said)
            aside = str(self.dir / "aside")
            self.follow(move, aside)
            self.follow(repair, aside)
            config = json.loads((self.ws / "epicycle.json").read_text())
            del config["repos"]["fork"]
            (self.ws / "epicycle.json").write_text(json.dumps(config))
            self.follow(combine, aside)
            self.follow(sync)
            self.follow(rerun)
            self.assertEqual(git("remote", "get-url", "origin", cwd=self.primary), str(self.fork))


if __name__ == "__main__":
    unittest.main()
