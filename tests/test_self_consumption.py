"""The kit consuming its own working tree: a throwaway repository holding the kit's files, its
`.agent-kit` the committed link to `.`, with `core.hooksPath` set as DEVELOPMENT.md says. Its gate
is `true`, so a commit there runs the hooks without the kit's whole suite. A fixture consumer
installs from it as from any kit checkout."""

import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path

from test_agent_kit import ENV, FIXTURES, ROOT, git, run

HOOKS_PATH = ".agent-kit/hooks"


def kit_files():
    """The kit's paths as git sees them: tracked and untracked, ignored files (the root .gitignore:
    `.claude/settings.local.json`) aside."""
    listed = git("ls-files", "-z", "--cached", "--others", "--exclude-standard", cwd=ROOT)
    return sorted({p for p in listed.split("\0") if p and ((ROOT / p).exists() or (ROOT / p).is_symlink())})


def setUpModule():
    global TMP
    TMP = Path(tempfile.mkdtemp(prefix="agent-kit-self."))


def tearDownModule():
    shutil.rmtree(TMP)


class SelfConsumptionTest(unittest.TestCase):
    def setUp(self):
        self.kit = Path(tempfile.mkdtemp(dir=TMP)) / "kit"
        run("git", "init", "-q", "-b", "main", self.kit, cwd=TMP)
        for rel in kit_files():
            source, target = ROOT / rel, self.kit / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            if source.is_symlink():
                os.symlink(os.readlink(source), target)
            else:
                shutil.copy2(source, target)
        config = json.loads((self.kit / "agent-kit.json").read_text())
        config["gate"] = {"command": "true"}
        (self.kit / "agent-kit.json").write_text(json.dumps(config, indent=2) + "\n")
        git("add", "-A", cwd=self.kit)
        git("commit", "-qm", "feat: kit", cwd=self.kit)
        git("config", "core.hooksPath", HOOKS_PATH, cwd=self.kit)

    def agent_kit(self, *args):
        return run(self.kit / "bin" / "agent-kit", *args, cwd=self.kit, check=False)

    def commit(self, message):
        return run("git", "commit", "--allow-empty", "-m", message, cwd=self.kit, check=False)

    def test_agent_kit_check_passes_on_the_kit_consuming_its_own_working_tree(self):
        self.assertTrue((self.kit / ".agent-kit").is_symlink())
        result = self.agent_kit("check")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("the kit's working tree ok", result.stdout)

    def test_agent_kit_check_compares_the_kits_blocks_with_its_working_tree(self):
        prose = self.kit / "blocks" / "prose.md"
        prose.write_text(prose.read_text().replace("fewest words", "fewest possible words"))
        result = self.agent_kit("check")
        self.assertEqual(result.returncode, 1)
        self.assertIn("AGENTS.md", result.stderr)
        self.assertIn("block prose differs from the kit's working tree", result.stderr)

    def test_agent_kit_check_refuses_a_pinned_version_or_commit_in_the_kits_config(self):
        config = json.loads((self.kit / "agent-kit.json").read_text())
        config.update(version="v1", commit="0" * 40)
        (self.kit / "agent-kit.json").write_text(json.dumps(config))
        result = self.agent_kit("check")
        self.assertEqual(result.returncode, 1)
        for key in ("version", "commit"):
            self.assertIn(f"{key} stays unset in the kit", result.stderr)

    def test_agent_kit_install_and_update_refuse_in_the_kit_and_keep_its_link(self):
        for args in (("install", "--from", self.kit, "HEAD"), ("update", "--from", self.kit, "HEAD")):
            with self.subTest(command=args[0]):
                result = self.agent_kit(*args)
                self.assertEqual(result.returncode, 1)
                self.assertIn("this checkout is the kit", result.stderr)
                self.assertEqual(os.readlink(self.kit / ".agent-kit"), ".")
        self.assertEqual(git("status", "--porcelain", cwd=self.kit), "")

    def test_agent_kit_check_refuses_from_in_the_kit(self):
        result = self.agent_kit("check", "--from", self.kit)
        self.assertEqual(result.returncode, 1)
        self.assertIn("this checkout is the kit", result.stderr)
        self.assertIn("drop --from", result.stderr)

    def test_agent_kit_check_reports_a_broken_skill_link_in_the_kit(self):
        shutil.rmtree(self.kit / "skills" / "deliver")
        result = self.agent_kit("check")
        self.assertEqual(result.returncode, 1)
        self.assertIn("link .claude/skills/deliver is broken", result.stderr)
        self.assertIn("link .agents/skills/deliver is broken", result.stderr)

    def test_a_consumer_installs_from_the_kit_checkout_and_passes_check(self):
        consumer = self.kit.parent / "consumer"
        run("git", "init", "-q", "-b", "main", consumer, cwd=TMP)
        shutil.copytree(FIXTURES / "conventions" / "titled", consumer, dirs_exist_ok=True)
        for settings in (".claude", ".codex"):
            shutil.copytree(FIXTURES / "consumers" / "consumer-subset" / settings, consumer / settings)
        config = {"version": "", "commit": "", "skills": ["deliver"], "agents": ["implementer", "reviewer"],
                  "gate": {"command": "true"}, "scopes": {"list": ["docs"]}, "lfs": False}
        (consumer / "agent-kit.json").write_text(json.dumps(config, indent=2) + "\n")
        git("add", "-A", cwd=consumer)
        git("commit", "-qm", "chore: start", cwd=consumer)

        kit_agent_kit = self.kit / "bin" / "agent-kit"
        installed = run(kit_agent_kit, "install", "--from", self.kit, "HEAD", cwd=consumer, check=False)
        self.assertEqual(installed.returncode, 0, installed.stdout + installed.stderr)
        git("config", "core.hooksPath", HOOKS_PATH, cwd=consumer)
        checked = run(consumer / ".agent-kit" / "bin" / "agent-kit", "check", "--from", self.kit, cwd=consumer,
                      check=False)
        self.assertEqual(checked.returncode, 0, checked.stdout + checked.stderr)

        copy = consumer / ".agent-kit"
        self.assertFalse(copy.is_symlink())
        self.assertEqual(sorted(p.name for p in copy.iterdir()), ["agents", "bin", "hooks", "lib", "skills"])
        self.assertTrue((consumer / ".claude" / "skills" / "deliver" / "SKILL.md").is_file())
        self.assertTrue((consumer / ".claude" / "agents" / "reviewer.md").is_file())
        self.assertEqual(sorted(p.name for p in (consumer / ".claude" / "skills").iterdir()), ["deliver"])

    def test_a_commit_on_main_in_the_kit_is_refused(self):
        head = git("rev-parse", "HEAD", cwd=self.kit)
        result = self.commit("feat: change main")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("refusing to move refs/heads/main", result.stderr)
        self.assertEqual(git("rev-parse", "HEAD", cwd=self.kit), head)

    def test_a_non_conventional_message_is_refused_in_the_kit_and_a_conventional_one_passes(self):
        git("switch", "-q", "-c", "feat/change", cwd=self.kit)
        refused = self.commit("Update some things")
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("header must be `type(scope): summary`", refused.stderr)
        passed = self.commit("feat(hooks): change a hook")
        self.assertEqual(passed.returncode, 0, passed.stderr)

    def test_a_commit_in_the_kit_runs_the_hooks_of_its_working_tree(self):
        git("switch", "-q", "-c", "feat/change", cwd=self.kit)
        hook = self.kit / "hooks" / "pre-commit"
        hook.write_text("#!/bin/sh\necho 'working tree pre-commit' >&2\nexit 1\n")
        result = self.commit("feat(hooks): change a hook")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("working tree pre-commit", result.stderr)

    def test_the_kits_guard_blocks_a_force_push(self):
        guard = self.kit / ".agent-kit" / "bin" / "guard-git-command"
        result = run(guard, "--cwd", self.kit, "--", "git push --force origin feat/change", cwd=self.kit,
                     env=ENV, check=False)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("Blocked by ", result.stderr)

    def test_agent_kit_check_names_a_skill_the_kits_working_tree_lacks(self):
        config = json.loads((self.kit / "agent-kit.json").read_text())
        config["skills"].append("absent")
        (self.kit / "agent-kit.json").write_text(json.dumps(config))
        result = self.agent_kit("check")
        self.assertEqual(result.returncode, 1)
        self.assertIn("agent-kit.json: the kit's working tree has no skill absent", result.stderr)


if __name__ == "__main__":
    unittest.main()
