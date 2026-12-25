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
from hoststub import HostStub
from test_epicycle import ENV
from test_epicycle import EPC
from test_epicycle import KitTest
from test_epicycle import commit
from test_epicycle import git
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
    def host_setUp(self, scratch: Path, repo: str) -> None:
        self.host = HostStub().__enter__()
        self.addCleanup(self.host.__exit__)
        self.host.repo(repo)
        self.host.permission(repo, "alice", "write")
        stubs = Path(tempfile.mkdtemp(dir=scratch))
        self.path = self.host.cli(stubs)

    def pull(self, repo: str, primary: Path, head: str, sha: str) -> None:
        self.host.pull(repo, 8, "alice", head=head, sha=sha, draft=True, title="chore: a change")
        git("config", f"branch.{head}.epc-checked", sha, cwd=primary)
        data = {
            "review": "feature",
            "rounds": [{"ranges": [{"repo": repo, "from": sha, "to": sha}], "findings": []}],
        }
        self.host.comment(
            repo, 8, "alice", f"<!-- epc-review {json.dumps(data)} -->\n### Feature review\n", T1
        )

    def ready(
        self, repo: str, cwd: Path, env: Mapping[str, str], ok: bool
    ) -> subprocess.CompletedProcess[str]:
        result = run(
            sys.executable,
            "-B",
            EPC,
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
        config["repos"] = {"consumer": {"remotes": {"origin": url}, "managed": True}}
        (self.ws / "epicycle.json").write_text(json.dumps(config, indent=2) + "\n")
        self.agents = self.main / "AGENTS.md"
        self.line = line_of(self.agents, "block-one")

    def epc_at(self, cwd: Path, *args: object, ok: bool = True) -> subprocess.CompletedProcess[str]:
        result = run(
            sys.executable,
            "-B",
            EPC,
            *args,
            cwd=cwd,
            env={**self.env, **self.host.env()},
            check=False,
        )
        self.assertEqual(result.returncode == 0, ok, result.stdout + result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        return result

    def unmanage(self) -> None:
        config = json.loads((self.ws / "epicycle.json").read_text())
        config["repos"]["consumer"]["managed"] = False
        (self.ws / "epicycle.json").write_text(json.dumps(config, indent=2) + "\n")

    def kit_at(self, version: str) -> str:
        return f"the kit's blocks/ at {self.ws / '.epicycle' / version}"

    def feature(self) -> Path:
        path = self.ws / "feat/x" / "consumer"
        git(
            "-c",
            "core.hooksPath=/dev/null",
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

    def test_epc_sync_reports_a_primary_checkouts_marked_block_that_differs_from_the_kit_its_checkout_pins_naming_the_fix_and_exits_1(
        self,
    ) -> None:
        edited(self.agents, "first bullet", "first changed bullet")
        commit(self.main, "docs: edit the block")
        result = self.sync(ok=False)
        self.assertIn(
            f"{self.main}/AGENTS.md:{self.line}: block block-one differs from {self.kit_at('v0.9.0')} at "
            "word ",
            result.stderr,
        )
        self.assertIn(
            '"changed" here: run `epc install` in a task worktree of consumer', result.stderr
        )
        self.assertTrue(result.stderr.startswith("epc sync: "), result.stderr)

    def merged_update(self) -> Path:
        """A teammate's update, merged into origin's main;
        returns the version folder that this workspace lacks."""
        feature = self.feature()
        self.epc_at(feature, "update", "v0.10.0")
        commit(feature, "chore: update epicycle")
        push = ("push", "-q", self.origin, "HEAD:main")
        git("-c", "core.hooksPath=/dev/null", *push, cwd=feature)
        git("worktree", "remove", "--force", feature, cwd=self.main)
        git("branch", "-q", "-D", "feat/x", cwd=self.main)
        folder = self.ws / ".epicycle" / "v0.10.0"
        shutil.rmtree(folder)
        return folder

    def test_epc_sync_fetches_the_release_a_merged_update_pins_and_names_the_workspaces_update(
        self,
    ) -> None:
        folder = self.merged_update()
        result = self.sync()
        self.assertTrue((folder / "bin" / "epc").is_file())
        (line,) = [line for line in result.stdout.splitlines() if "epc update" in line]
        self.assertTrue(line.endswith(f"`epc update` in {self.ws}"), line)
        self.epc_at(self.ws, "doctor")

    def test_epc_sync_names_a_pinned_release_it_cannot_fetch_once_and_does_its_other_steps(
        self,
    ) -> None:
        folder = self.merged_update()
        (self.dir / "cache" / f"{test_epicycle.KIT_SECOND}.tar.gz").unlink()
        self.env["EPICYCLE_ARCHIVE"] = f"file://{self.dir}/absent/{{commit}}.tar.gz"
        skill = self.ws / ".claude" / "skills" / "skill-two"
        skill.unlink()
        result = self.sync(ok=False)
        self.assertEqual(result.stderr.count("v0.10.0"), 1, result.stderr)
        self.assertIn(f"{self.dir}/absent/{test_epicycle.KIT_SECOND}", result.stderr)
        self.assertFalse(folder.exists())
        self.assertEqual(self.head(self.main), git("rev-parse", "main", cwd=self.origin))
        self.assertTrue(skill.exists())

    def test_epc_sync_passes_over_the_pin_of_an_unmanaged_repo(self) -> None:
        self.edit_config(self.main, version="v7.7.7")
        commit(self.main, "chore: pin a release that is missing")
        self.unmanage()
        self.assertNotIn("v7.7.7", self.sync().stderr)

    def test_epc_sync_compares_no_block_of_an_unmanaged_repo(self) -> None:
        edited(self.agents, "first bullet", "first changed bullet")
        commit(self.main, "docs: edit the block")
        self.unmanage()
        self.assertNotIn("block-one", self.sync().stderr)

    def test_epc_sync_reports_nothing_for_a_primary_checkout_whose_blocks_match(self) -> None:
        result = self.sync()
        self.assertNotIn("block", result.stdout + result.stderr)

    def test_epc_sync_compares_a_checkout_holding_no_pin_with_the_kit_the_workspace_pins(
        self,
    ) -> None:
        self.epc_at(self.ws, "install", "v0.10.0")
        self.edit_config(self.main, version="", commit="")
        commit(self.main, "chore: drop the pin")
        result = self.sync(ok=False)
        self.assertIn(
            f"{self.main}/AGENTS.md:{self.line}: block block-one differs from {self.kit_at('v0.10.0')} at "
            "word ",
            result.stderr,
        )


class DoctorTest(BlockCase):
    hosted = False

    def test_epc_doctor_names_a_differing_block_and_a_differing_shim(self) -> None:
        edited(self.agents, "first bullet", "first changed bullet")
        shim = self.main / ".git" / "hooks" / "commit-msg"
        shim.write_text(shim.read_text() + "# edited\n")
        result = self.epc_at(self.ws, "doctor", ok=False)
        self.assertIn(
            f"epc doctor: failed: main/consumer: AGENTS.md:{self.line}: block block-one differs from kit commit "
            f"{test_epicycle.KIT_FIRST[:12]} at word ",
            result.stderr,
        )
        self.assertIn(
            f"epc doctor: failed: main/consumer: the shim {shim} differs from this kit version's; run "
            "`epc sync`",
            result.stderr,
        )


class ReadyTest(BlockCase):
    def ready_on(
        self, sha: str, ok: bool, head: str = "feat/x"
    ) -> subprocess.CompletedProcess[str]:
        self.pull(REPO, self.main, head, sha)
        return self.ready(REPO, self.ws, self.env, ok)

    def gate_line(
        self, sha: str, version: str, fix: str = "run `epc install` in a task worktree of feat/x"
    ) -> tuple[str, str]:
        return (
            f"the head {sha[:12]} holds AGENTS.md:{self.line}: block block-one differs from {self.kit_at(version)} "
            f"at word ",
            fix,
        )

    def assert_gate(self, result: subprocess.CompletedProcess[str], sha: str, version: str) -> None:
        opening, fix = self.gate_line(sha, version)
        self.assertIn(opening, result.stderr)
        self.assertIn(f"here: {fix}", result.stderr)

    def test_epc_pr_ready_passes_a_pr_whose_head_moves_the_pin_and_its_blocks_together(
        self,
    ) -> None:
        feature = self.feature()
        self.epc_at(feature, "update", "v0.10.0")
        commit(feature, "chore: update epicycle")
        self.assertIn("first bullet, revised", (feature / "AGENTS.md").read_text())
        self.ready_on(self.head(feature), ok=True)

    def test_epc_pr_ready_refuses_a_pr_whose_head_moves_the_pin_and_leaves_its_blocks(self) -> None:
        feature = self.feature()
        self.epc_at(feature, "update", "v0.10.0")
        git("checkout", "main", "--", "AGENTS.md", cwd=feature)
        commit(feature, "chore: move the pin")
        sha = self.head(feature)
        self.assert_gate(self.ready_on(sha, ok=False), sha, "v0.10.0")

    def test_epc_pr_ready_compares_no_block_of_an_unmanaged_repo(self) -> None:
        feature = self.feature()
        edited(feature / "AGENTS.md", "first bullet", "first changed bullet")
        commit(feature, "docs: edit the block")
        self.unmanage()
        self.ready_on(self.head(feature), ok=True)

    def test_epc_pr_ready_compares_a_head_holding_no_pin_with_the_kit_the_workspace_pins(
        self,
    ) -> None:
        self.epc_at(self.ws, "install", "v0.10.0")
        feature = self.feature()
        self.edit_config(feature, version="", commit="")
        commit(feature, "chore: drop the pin")
        sha = self.head(feature)
        self.assert_gate(self.ready_on(sha, ok=False), sha, "v0.10.0")

    def test_epc_pr_ready_reads_the_head_commit_an_uncommitted_edit_of_a_block_in_a_worktree_changes_nothing(
        self,
    ) -> None:
        feature = self.feature()
        edited(feature / "AGENTS.md", "first bullet", "first changed bullet")
        commit(feature, "docs: edit the block")
        edited(feature / "AGENTS.md", "first changed bullet", "first bullet")
        sha = self.head(feature)
        self.assert_gate(self.ready_on(sha, ok=False), sha, "v0.9.0")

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
        self.assert_gate(result, sha, "v0.9.0")
        self.assertNotIn("holds no head", result.stderr)
        git("cat-file", "-e", f"{sha}^{{commit}}", cwd=self.main)

    def test_epc_pr_ready_refuses_naming_the_fix_where_the_workspace_lacks_the_version_folder_the_head_pins(
        self,
    ) -> None:
        feature = self.feature()
        self.edit_config(feature, version="v0.10.0", commit=test_epicycle.KIT_SECOND)
        commit(feature, "chore: move the pin")
        sha = self.head(feature)
        result = self.ready_on(sha, ok=False)
        self.assertIn(
            f"the marked blocks of the head {sha[:12]} went unread: the version folder "
            f"{self.ws / '.epicycle' / 'v0.10.0'} is missing; run `epc install` in the checkout",
            result.stderr,
        )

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
                {
                    "repos": {
                        "kit": {
                            "remotes": {"origin": "https://github.com/owner/kit.git"},
                            "managed": True,
                        }
                    }
                }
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
            f'{sha[:12]} at word 2: "text," in the kit, "text." here: copy the block\'s text from '
            "blocks/ between its markers",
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
