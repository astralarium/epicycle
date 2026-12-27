"""Marked blocks where they change or merge: epc sync, epc pr ready and epc doctor."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Mapping
from pathlib import Path

import test_epicycle
from hoststub import HOOKLESS
from hoststub import HostStub
from test_epicycle import ENV
from test_epicycle import EPC
from test_epicycle import KitTest
from test_epicycle import commit
from test_epicycle import git
from test_epicycle import release_epc
from test_epicycle import run

REPO = "owner/consumer"
T1 = "2026-01-01T00:00:00Z"


def setUpModule() -> None:
    test_epicycle.setUpModule()


def tearDownModule() -> None:
    test_epicycle.tearDownModule()


def line_of(path: str | Path, name: str) -> int:
    lines = Path(path).read_text(encoding="utf-8").splitlines()
    return lines.index(f"<!-- epicycle:{name} -->") + 1


def edited(path: Path, old: str, new: str) -> None:
    text = path.read_text(encoding="utf-8")
    assert old in text, (path, old)
    path.write_text(text.replace(old, new, 1), encoding="utf-8")


class HostedCase(unittest.TestCase):
    def command(self) -> Path:
        return EPC

    def host_setUp(self, scratch: Path, repo: str) -> None:
        self.host = HostStub().__enter__()
        self.addCleanup(self.host.__exit__)
        self.host.repo(repo)
        self.host.permission(repo, "alice", "write")
        stubs = Path(tempfile.mkdtemp(dir=scratch))
        self.path = self.host.cli(stubs)

    def pull(self, repo: str, primary: Path, head: str, sha: str) -> None:
        self.host.issue(repo, 12, "alice", title=f"`{head}`: a feature")
        self.host.pull(repo, 8, "alice", head=head, sha=sha, draft=True, title="chore: a change")
        git("config", f"branch.{head}.epc-checked", sha, cwd=primary)
        self.host.review_record(repo, 12, sha)

    def ready(
        self, repo: str, cwd: Path, env: Mapping[str, str], ok: bool
    ) -> subprocess.CompletedProcess[str]:
        result = run(
            sys.executable,
            "-B",
            self.command(),
            "pr",
            "ready",
            f"{repo}#8",
            cwd=cwd,
            env={**env, **self.host.env(), "PATH": self.path},
            check=False,
        )
        self.assertEqual(result.returncode, 0 if ok else 1, result.stdout + result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(self.host.pulls[repo][8]["draft"], not ok)
        return result


class BlockCase(KitTest, HostedCase):
    hosted = True

    def setUp(self) -> None:
        super().setUp()
        self.host_setUp(self.dir, REPO)
        self.main = self.consumer().resolve()
        self.ws = self.main.parent.parent
        self.origin = self.dir / "consumer.git"
        git("clone", "-q", "--bare", self.main, self.origin, cwd=self.dir)
        git("remote", "add", "origin", self.origin, cwd=self.main)
        git("fetch", "-q", "origin", cwd=self.main)
        git("branch", "-q", "--set-upstream-to", "origin/main", cwd=self.main)
        config = json.loads((self.ws / "epicycle.json").read_text())
        url = f"https://github.com/{REPO}.git" if self.hosted else str(self.origin)
        config["repos"] = {"consumer": {"remotes": {"origin": url}}}
        (self.ws / "epicycle.json").write_text(json.dumps(config, indent=2) + "\n")
        self.agents = self.main / "AGENTS.md"
        self.line = line_of(self.agents, "block-one")

    def command(self) -> Path:
        return release_epc(test_epicycle.KIT, self.release)

    def epc_at(self, cwd: Path, *args: object, ok: bool = True) -> subprocess.CompletedProcess[str]:
        result = run(
            sys.executable,
            "-B",
            self.command(),
            *args,
            cwd=cwd,
            env={**self.env, **self.host.env()},
            check=False,
        )
        self.assertEqual(result.returncode == 0, ok, result.stdout + result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        return result

    def kit_at(self) -> str:
        return f"the kit's blocks/ at {self.command().parent.parent.resolve()}"

    def needs_newer(self, checkout: Path) -> None:
        """Commits a minimum newer than the epc, an unknown field and an edited block."""
        self.edit_config(checkout, minimum_version="v0.10.0", gates="true")
        edited(checkout / "AGENTS.md", "first bullet", "first changed bullet")
        commit(checkout, "chore: use a newer epc")

    def assert_newer_alone(self, result: subprocess.CompletedProcess[str]) -> None:
        self.assertEqual(result.stderr.count("v0.10.0"), 1, result.stderr)
        self.assertIn("`pipx upgrade epicycle`", result.stderr)
        for word in ("gates", "block-one"):
            self.assertNotIn(word, result.stderr)

    def feature(self) -> Path:
        path = self.ws / "feat/x" / "consumer"
        git(
            "worktree",
            "add",
            "-q",
            "-b",
            "feat/x",
            path,
            cwd=self.main,
        )
        return path

    def head(self, checkout: Path) -> str:
        return git("rev-parse", "HEAD", cwd=checkout)


class SyncTest(BlockCase):
    hosted = False

    def sync(self, ok: bool = True) -> subprocess.CompletedProcess[str]:
        return self.epc_at(self.ws, "sync", ok=ok)

    def test_epc_sync_reports_a_primary_checkouts_marked_block_that_differs_from_the_kits_naming_the_fix_and_exits_1(
        self,
    ) -> None:
        edited(self.agents, "first bullet", "first changed bullet")
        commit(self.main, "docs: edit the block")
        result = self.sync(ok=False)
        self.assertIn(
            f"{self.main}/AGENTS.md:{self.line}: block block-one differs from {self.kit_at()} at "
            "word ",
            result.stderr,
        )
        self.assertIn(
            '"changed" here; run `epc install` in a task worktree of consumer', result.stderr
        )
        self.assertTrue(result.stderr.startswith("epc sync: "), result.stderr)

    def push(self, checkout: Path, *refs: str) -> None:
        git(*HOOKLESS, "push", "-q", "-u", "origin", *refs, cwd=checkout)

    def merged(self) -> Path:
        """The worktree of consumer's merged feature feat/y, whose config needs a newer epc."""
        self.epc_at(self.ws, "feature", "start", "feat/y", "--repo", "consumer")
        feature = self.ws / "feat/y" / "consumer"
        self.edit_config(feature, minimum_version="v0.10.0")
        commit(feature, "feat: use a newer epc")
        self.push(feature, "feat/y")
        git(*HOOKLESS, "push", "-q", "origin", "feat/y:main", cwd=feature)
        return feature

    def add_lib(self) -> Path:
        """The primary checkout of a second repo."""
        origin, primary = self.dir / "lib.git", self.ws / "main" / "lib"
        git("init", "-q", "--bare", "-b", "main", origin, cwd=self.dir)
        git("clone", "-q", origin, primary, cwd=self.dir)
        (primary / "README.md").write_text("# lib\n")
        commit(primary, "chore: start")
        self.push(primary, "main")
        path = self.ws / "epicycle.json"
        config = json.loads(path.read_text())
        config["repos"]["lib"] = {"remotes": {"origin": str(origin)}}
        path.write_text(json.dumps(config, indent=2) + "\n")
        return primary

    def test_epc_sync_and_epc_doctor_name_a_repo_that_needs_a_newer_epc_once_and_do_their_other_steps(
        self,
    ) -> None:
        merged = self.merged()
        lib, folder = self.add_lib(), self.ws / "feat/x"
        git("worktree", "add", "-q", "-b", "feat/x", folder / "lib", cwd=lib)
        peer = folder / "consumer"
        git("pull", "-q", "--ff-only", cwd=self.main)
        self.edit_config(self.main, checkout={"setup": "touch ready", "teardown": "true"})
        self.needs_newer(self.main)
        self.push(self.main, "main")
        skill = self.ws / ".claude" / "skills" / "skill-two"
        skill.unlink()
        examined = self.epc_at(self.ws, "doctor", ok=False)
        self.assert_newer_alone(examined)
        self.assertIn(".claude/skills/skill-two is missing", examined.stderr)
        for _ in range(2):
            synced = self.sync(ok=False)
            self.assert_newer_alone(synced)
            self.assertNotIn("feat/y", synced.stdout + synced.stderr)
            self.assertTrue(merged.is_dir())
            self.assertFalse(peer.exists())
        self.assertTrue(skill.exists())

        config = json.loads((self.main / "epicycle.json").read_text())
        del config["gates"]
        (self.main / "epicycle.json").write_text(json.dumps(config))
        commit(self.main, "chore: drop the field")
        self.push(self.main, "main")
        self.epc_at(self.ws, "install", "v0.10.0")
        self.release = "v0.10.0"
        # The blocks of consumer are still those of v0.9.0.
        failure = self.sync(ok=False).stderr.splitlines()[-1]
        self.assertIn("block-one differs", failure)
        self.assertNotIn("feat/", failure)
        self.assertFalse(merged.parent.exists())
        self.assertTrue((peer / "ready").is_file())

    def test_epc_sync_removes_a_merged_feature_that_holds_a_peer_of_a_repo_that_needs_a_newer_epc(
        self,
    ) -> None:
        torn = self.dir / "torn"
        self.edit_config(self.main, checkout={"teardown": f"touch '{torn}'"})
        commit(self.main, "chore: tear down")
        self.push(self.main, "main")
        self.add_lib()
        self.epc_at(self.ws, "feature", "start", "feat/x", "--repo", "lib")
        folder = self.ws / "feat/x"
        (folder / "lib" / "notes.txt").write_text("notes\n")
        commit(folder / "lib", "feat: add notes")
        self.push(folder / "lib", "feat/x")
        git(*HOOKLESS, "push", "-q", "origin", "feat/x:main", cwd=folder / "lib")
        peer = folder / "consumer"
        older = self.head(peer)
        self.needs_newer(self.main)
        self.push(self.main, "main")
        with self.subTest("a peer whose own config needs the newer epc stays with its folder"):
            git("switch", "-q", "--detach", "origin/main", cwd=peer)
            kept = self.sync(ok=False)
            self.assert_newer_alone(kept)
            self.assertIn(f"epc: kept {folder}: its peer {peer} ", kept.stdout)
            self.assertTrue((folder / "lib").is_dir())
            git("switch", "-q", "--detach", older, cwd=peer)
        self.assert_newer_alone(self.sync(ok=False))
        self.assertFalse(folder.exists())
        self.assertTrue(torn.is_file())

    def test_epc_sync_keeps_a_merged_feature_that_alone_needs_a_newer_epc_in_one_line(self) -> None:
        merged = self.merged()
        git("pull", "-q", "--ff-only", cwd=self.main)
        self.edit_config(self.main, minimum_version="v0.9.0")
        commit(self.main, "chore: work with the older epc again")
        self.push(self.main, "main")
        result = self.sync(ok=False)
        self.assert_newer_alone(result)
        self.assertIn(str(merged), result.stderr)
        self.assertNotIn("teardown", result.stderr)
        self.assertTrue(merged.is_dir())

    def test_epc_sync_reports_nothing_for_a_primary_checkout_whose_blocks_match(self) -> None:
        result = self.sync()
        self.assertNotIn("block", result.stdout + result.stderr)

    def test_epc_sync_leaves_the_markers_of_a_primary_checkout_without_epicycle_json_unread(
        self,
    ) -> None:
        edited(self.agents, "first bullet", "first changed bullet")
        git("rm", "-q", "epicycle.json", cwd=self.main)
        commit(self.main, "chore: drop the file")
        self.sync()


class DoctorTest(BlockCase):
    hosted = False

    def test_epc_doctor_names_a_differing_block(self) -> None:
        edited(self.agents, "first bullet", "first changed bullet")
        result = self.epc_at(self.ws, "doctor", ok=False)
        self.assertIn(
            f"epc doctor: failed: main/consumer: AGENTS.md:{self.line}: block block-one differs from kit v0.9.0 "
            "at word ",
            result.stderr,
        )


class ReadyTest(BlockCase):
    def ready_on(
        self, sha: str, ok: bool, head: str = "feat/x"
    ) -> subprocess.CompletedProcess[str]:
        self.pull(REPO, self.main, head, sha)
        return self.ready(REPO, self.ws, self.env, ok)

    def gate_line(
        self, sha: str, fix: str = "run `epc install` in a task worktree of feat/x"
    ) -> tuple[str, str]:
        return (
            f"the head {sha[:12]} holds AGENTS.md:{self.line}: block block-one differs from {self.kit_at()} "
            f"at word ",
            fix,
        )

    def assert_gate(self, result: subprocess.CompletedProcess[str], sha: str) -> None:
        opening, fix = self.gate_line(sha)
        self.assertIn(opening, result.stderr)
        self.assertIn(f"here; {fix}", result.stderr)

    def test_epc_pr_ready_leaves_the_markers_of_a_head_without_epicycle_json_unread(self) -> None:
        feature = self.feature()
        edited(feature / "AGENTS.md", "first bullet", "first changed bullet")
        git("rm", "-q", "epicycle.json", cwd=feature)
        commit(feature, "chore: drop the file")
        self.ready_on(self.head(feature), ok=True)

    def test_epc_pr_ready_reads_the_head_commit_an_uncommitted_edit_of_a_block_in_a_worktree_changes_nothing(
        self,
    ) -> None:
        feature = self.feature()
        edited(feature / "AGENTS.md", "first bullet", "first changed bullet")
        commit(feature, "docs: edit the block")
        edited(feature / "AGENTS.md", "first changed bullet", "first bullet")
        sha = self.head(feature)
        self.assert_gate(self.ready_on(sha, ok=False), sha)

    def test_epc_pr_ready_fetches_a_head_no_checkout_of_the_workspace_holds_into_the_primary_checkout_and_reads_its_blocks_there(
        self,
    ) -> None:
        other = self.dir / "other"
        git("clone", "-q", self.origin, other, cwd=self.dir)
        git("switch", "-q", "-c", "feat/x", cwd=other)
        edited(other / "AGENTS.md", "first bullet", "first changed bullet")
        commit(other, "docs: edit the block")
        sha = self.head(other)
        git("push", "-q", "origin", "feat/x", cwd=other)
        missing = subprocess.run(
            ["git", "cat-file", "-e", f"{sha}^{{commit}}"],
            cwd=self.main,
            env=ENV,
            capture_output=True,
        )
        self.assertNotEqual(missing.returncode, 0)
        result = self.ready_on(sha, ok=False)
        self.assert_gate(result, sha)
        self.assertNotIn("holds no head", result.stderr)
        git("cat-file", "-e", f"{sha}^{{commit}}", cwd=self.main)

    def test_epc_pr_ready_names_a_head_that_needs_a_newer_epc_and_compares_none_of_its_blocks(
        self,
    ) -> None:
        feature = self.feature()
        self.needs_newer(feature)
        self.assert_newer_alone(self.ready_on(self.head(feature), ok=False))

    def test_epc_pr_ready_passes_the_gate_for_a_head_whose_blocks_match(self) -> None:
        feature = self.feature()
        (feature / "notes.txt").write_text("notes\n")
        commit(feature, "docs: add notes")
        result = self.ready_on(self.head(feature), ok=True)
        self.assertIn("owner/consumer#8 ready", result.stdout)


class PlainRepoTest(HostedCase):
    def setUp(self) -> None:
        self.ws = Path(tempfile.mkdtemp(prefix="epicycle-")).resolve()
        self.addCleanup(shutil.rmtree, self.ws, True)
        self.host_setUp(self.ws, "owner/kit")

    def checkout(self, files: Mapping[str, str | bytes]) -> Path:
        (self.ws / "epicycle.json").write_text(
            json.dumps(
                {"repos": {"kit": {"remotes": {"origin": "https://github.com/owner/kit.git"}}}}
            )
        )
        main = self.ws / "main" / "kit"
        git("init", "-q", "-b", "main", main, cwd=self.ws)
        git("init", "-q", "--bare", self.ws / "origin.git", cwd=self.ws)
        git("remote", "add", "origin", self.ws / "origin.git", cwd=main)
        self.write(main, files)
        return main

    def write(self, checkout: Path, files: Mapping[str, str | bytes]) -> str:
        for rel, text in files.items():
            (checkout / rel).parent.mkdir(parents=True, exist_ok=True)
            (checkout / rel).write_bytes(text if isinstance(text, bytes) else text.encode())
        commit(checkout, "feat: work")
        return git("rev-parse", "HEAD", cwd=checkout)

    def test_epc_pr_ready_compares_a_pr_of_the_kits_own_repo_with_the_blocks_of_its_head_commit(
        self,
    ) -> None:
        main = self.checkout(
            {
                "bin/epc": "#!/bin/sh\n",
                "epicycle.json": '{"check": "true"}\n',
                "blocks/rule.md": "Rule text.\n",
                "AGENTS.md": "# Kit\n\n<!-- epicycle:rule -->\nRule text.\n<!-- epicycle:rule -->\n",
            }
        )
        git("switch", "-q", "-c", "feat/x", cwd=main)
        sha = self.write(
            main,
            {
                "blocks/rule.md": "Rule text, changed.\n",
                "AGENTS.md": "# Kit\n\n<!-- epicycle:rule -->\nRule text, changed.\n<!-- epicycle:rule -->\n",
            },
        )
        git("switch", "-q", "main", cwd=main)
        self.pull("owner/kit", main, "feat/x", sha)
        self.ready("owner/kit", self.ws, ENV, ok=True)
        git("switch", "-q", "-c", "feat/y", cwd=main)
        sha = self.write(main, {"blocks/rule.md": "Rule text, changed again.\n"})
        self.host.issue("owner/kit", 13, "alice", title="`feat/y`: a feature")
        self.host.pull(
            "owner/kit", 9, "alice", head="feat/y", sha=sha, draft=True, title="chore: a change"
        )
        git("config", "branch.feat/y.epc-checked", sha, cwd=main)
        result = run(
            sys.executable,
            "-B",
            EPC,
            "pr",
            "ready",
            "owner/kit#9",
            cwd=self.ws,
            env={**ENV, **self.host.env(), "PATH": self.path},
            check=False,
        )
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(
            f"the head {sha[:12]} holds AGENTS.md:3: block rule differs from the blocks/ of commit "
            f'{sha[:12]} at word 2: "text," in the kit, "text." here; copy the block\'s text from '
            "the kit's blocks/",
            result.stderr,
        )

    def test_epc_pr_ready_refuses_in_one_line_a_kit_head_whose_block_file_is_not_utf_8(
        self,
    ) -> None:
        main = self.checkout(
            {
                "bin/epc": "#!/bin/sh\n",
                "epicycle.json": '{"check": "true"}\n',
                "blocks/rule.md": "Rule text.\n",
                "AGENTS.md": "# Kit\n\n<!-- epicycle:rule -->\nRule text.\n<!-- epicycle:rule -->\n",
            }
        )
        git("switch", "-q", "-c", "feat/x", cwd=main)
        sha = self.write(main, {"blocks/rule.md": b"Rule \xff text.\n"})
        self.pull("owner/kit", main, "feat/x", sha)
        result = self.ready("owner/kit", self.ws, ENV, ok=False)
        self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)
        self.assertIn(
            f"the marked blocks of the head {sha[:12]} went unread: blocks/rule.md: is not valid UTF-8 "
            "(invalid start byte at byte 5)",
            result.stderr,
        )

    def test_epc_pr_ready_passes_the_gate_for_a_repo_holding_no_marked_block(self) -> None:
        main = self.checkout({"README.md": "# Plain\n"})
        sha = git("rev-parse", "HEAD", cwd=main)
        git("branch", "feat/x", cwd=main)
        self.pull("owner/kit", main, "feat/x", sha)
        self.ready("owner/kit", self.ws, ENV, ok=True)


if __name__ == "__main__":
    unittest.main()
