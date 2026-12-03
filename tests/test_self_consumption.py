"""The kit consuming its own working tree: a throwaway repository holding the kit's files, its
`.epicycle` the committed link to `.`, with `core.hooksPath` set as DEVELOPMENT.md says. Its check
is `true`, so a commit there runs the hooks without the kit's whole suite. A fixture consumer
installs from it as from any kit checkout."""

import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

from test_epicycle import ENV, FIXTURES, ROOT, git, run

HOOKS_PATH = ".epicycle/hooks"


def kit_files():
    """The kit's paths as git sees them: tracked and untracked, ignored files (the root .gitignore:
    `.claude/settings.local.json`) aside."""
    listed = git("ls-files", "-z", "--cached", "--others", "--exclude-standard", cwd=ROOT)
    return sorted({p for p in listed.split("\0") if p and ((ROOT / p).exists() or (ROOT / p).is_symlink())})


def setUpModule():
    global TMP
    TMP = Path(tempfile.mkdtemp(prefix="epicycle-self."))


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
        config = json.loads((self.kit / "epicycle.json").read_text())
        config["check"] = "true"
        (self.kit / "epicycle.json").write_text(json.dumps(config, indent=2) + "\n")
        git("add", "-A", cwd=self.kit)
        git("commit", "-qm", "feat: kit", cwd=self.kit)
        git("config", "core.hooksPath", HOOKS_PATH, cwd=self.kit)

    def epc(self, *args):
        return run(self.kit / "bin" / "epc", *args, cwd=self.kit, check=False)

    def commit(self, message):
        return run("git", "commit", "--allow-empty", "-m", message, cwd=self.kit, check=False)

    def test_epc_doctor_passes_on_the_kit_consuming_its_own_working_tree(self):
        self.assertTrue((self.kit / ".epicycle").is_symlink())
        result = self.epc("doctor")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("the kit's working tree ok", result.stdout)

    def test_epc_doctor_compares_the_kits_blocks_with_its_working_tree(self):
        conventions = self.kit / "blocks" / "conventions.md"
        conventions.write_text(conventions.read_text().replace("fewest words", "fewest possible words"))
        result = self.epc("doctor")
        self.assertEqual(result.returncode, 1)
        self.assertIn("AGENTS.md", result.stderr)
        self.assertIn("block conventions differs from the kit's working tree", result.stderr)

    def test_the_kits_check_verifies_the_kits_working_tree_as_pre_commit_does(self):
        conventions = self.kit / "blocks" / "conventions.md"
        conventions.write_text(conventions.read_text().replace("fewest words", "fewest possible words"))
        git("switch", "-q", "-c", "feat/change", cwd=self.kit)
        check = run(self.kit / "check", cwd=self.kit, check=False)
        self.assertEqual(check.returncode, 1, check.stdout + check.stderr)
        self.assertNotIn("tests/test_*.py", check.stdout)
        commit = self.commit("feat(blocks): reword the conventions")
        self.assertEqual(commit.returncode, 1, commit.stderr)
        problems = [line.split(": ", 1)[1] for line in check.stderr.splitlines() if line.startswith("verification: ")]
        self.assertTrue(problems and all("block conventions differs from the kit's blocks/ at word" in p
                                         for p in problems), check.stderr)
        self.assertEqual(problems, [line.split(": ", 1)[1] for line in commit.stderr.splitlines()
                                    if line.startswith("pre-commit: ")])

    def test_the_kits_check_with_full_runs_the_package_tests_and_fails_naming_the_build_tools_in_a_python_without_them(self):
        bare = self.kit.parent / "bare-python"
        run(sys.executable, "-m", "venv", "--without-pip", bare, cwd=self.kit.parent)
        env = dict(ENV, PATH=f"{bare / 'bin'}{os.pathsep}{ENV.get('PATH', '')}")
        result = run(self.kit / "check", "--full", cwd=self.kit, env=env, check=False)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("==> package tests (tests/test_bootstrap.py, PackageTest)", result.stdout)
        output = result.stdout + result.stderr
        self.assertIn("needs the build tools in this Python", output)
        self.assertIn("build, setuptools>=77, setuptools-scm>=8", output)
        self.assertNotIn("tests/test_*.py", result.stdout)

    def test_epc_doctor_refuses_a_pinned_version_or_commit_in_the_kits_config(self):
        config = json.loads((self.kit / "epicycle.json").read_text())
        config.update(version="v0.1.0", commit="0" * 40)
        (self.kit / "epicycle.json").write_text(json.dumps(config))
        result = self.epc("doctor")
        self.assertEqual(result.returncode, 1)
        for key in ("version", "commit"):
            self.assertIn(f"{key} stays unset in the kit", result.stderr)

    def test_epc_install_and_update_refuse_in_the_kit_and_keep_its_link(self):
        for args in (("install", "--from", self.kit, "HEAD"), ("update", "--from", self.kit, "HEAD")):
            with self.subTest(command=args[0]):
                result = self.epc(*args)
                self.assertEqual(result.returncode, 1)
                self.assertIn("this checkout is the kit", result.stderr)
                self.assertEqual(os.readlink(self.kit / ".epicycle"), ".")
        self.assertEqual(git("status", "--porcelain", cwd=self.kit), "")

    def test_epc_doctor_refuses_from_in_the_kit(self):
        result = self.epc("doctor", "--from", self.kit)
        self.assertEqual(result.returncode, 1)
        self.assertIn("this checkout is the kit", result.stderr)
        self.assertIn("drop --from", result.stderr)

    def test_epc_doctor_reports_a_broken_skill_link_in_the_kit(self):
        shutil.rmtree(self.kit / "skills" / "deliver")
        result = self.epc("doctor")
        self.assertEqual(result.returncode, 1)
        self.assertIn("link .claude/skills/deliver is broken", result.stderr)
        self.assertIn("link .agents/skills/deliver is broken", result.stderr)

    def consumer(self, verify=True):
        """A committed fixture consumer with an unpinned config; verify adds a project verify skill
        with an empty verify block, linked from .claude/skills."""
        consumer = self.kit.parent / "consumer"
        run("git", "init", "-q", "-b", "main", consumer, cwd=TMP)
        shutil.copytree(FIXTURES / "conventions" / "titled", consumer, dirs_exist_ok=True)
        for settings in (".claude", ".codex"):
            shutil.copytree(FIXTURES / "consumers" / "consumer-two" / settings, consumer / settings)
        if verify:
            skill = consumer / "docs" / "skills" / "verify" / "SKILL.md"
            skill.parent.mkdir(parents=True)
            skill.write_text("# Verify\n\n<!-- epicycle:verify -->\n<!-- epicycle:verify -->\n\n## Ladder\n")
            (consumer / ".claude" / "skills").mkdir(parents=True)
            os.symlink("../../docs/skills/verify", consumer / ".claude" / "skills" / "verify")
        config = {"version": "", "commit": "", "check": "true"}
        (consumer / "epicycle.json").write_text(json.dumps(config, indent=2) + "\n")
        git("add", "-A", cwd=consumer)
        git("commit", "-qm", "chore: start", cwd=consumer)
        return consumer

    def consumer_epc(self, consumer, *args, command=None):
        """The consumer's own `.epicycle/bin/epc`, or `command`."""
        return run(command or consumer / ".epicycle" / "bin" / "epc", *args, cwd=consumer, check=False)

    def assert_ok(self, result):
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_a_consumer_installs_from_the_kit_checkout_and_passes_doctor(self):
        consumer = self.consumer()
        self.assert_ok(self.consumer_epc(consumer, "install", "--from", self.kit, "HEAD",
                                               command=self.kit / "bin" / "epc"))
        git("config", "core.hooksPath", HOOKS_PATH, cwd=consumer)
        self.assert_ok(self.consumer_epc(consumer, "doctor", "--from", self.kit))

        copy = consumer / ".epicycle"
        self.assertFalse(copy.is_symlink())
        self.assertEqual(sorted(p.name for p in copy.iterdir()), ["agents", "bin", "blocks", "hooks", "lib", "skills"])
        self.assertTrue((consumer / ".claude" / "skills" / "deliver" / "SKILL.md").is_file())
        self.assertTrue((consumer / ".claude" / "agents" / "reviewer.md").is_file())
        self.assertEqual(sorted(p.name for p in (consumer / ".claude" / "skills").iterdir()), ["deliver", "verify"])
        self.assertIn("## Contract", (consumer / "docs" / "skills" / "verify" / "SKILL.md").read_text())

    def test_epc_doctor_passes_in_a_consumer_without_a_verify_skill(self):
        consumer = self.consumer(verify=False)
        self.assert_ok(self.consumer_epc(consumer, "install", "--from", self.kit, "HEAD",
                                               command=self.kit / "bin" / "epc"))
        git("config", "core.hooksPath", HOOKS_PATH, cwd=consumer)
        self.assertFalse((consumer / ".claude" / "skills" / "verify").exists())
        self.assert_ok(self.consumer_epc(consumer, "doctor", "--from", self.kit))

    def test_epc_doctor_names_a_verify_skill_link_pointing_at_nothing(self):
        consumer = self.consumer()
        self.assert_ok(self.consumer_epc(consumer, "install", "--from", self.kit, "HEAD",
                                               command=self.kit / "bin" / "epc"))
        git("config", "core.hooksPath", HOOKS_PATH, cwd=consumer)
        os.rename(consumer / "docs" / "skills" / "verify", consumer / "docs" / "skills" / "checks")
        folder = self.consumer_epc(consumer, "doctor", "--from", self.kit)
        self.assertEqual(folder.returncode, 1)
        self.assertIn("link .claude/skills/verify is broken; it points at ../../docs/skills/verify", folder.stderr)

        link = consumer / ".claude" / "skills" / "verify"
        link.unlink()
        link.mkdir()
        os.symlink("../../../docs/skills/verify/SKILL.md", link / "SKILL.md")
        file = self.consumer_epc(consumer, "doctor", "--from", self.kit)
        self.assertEqual(file.returncode, 1)
        self.assertIn("link .claude/skills/verify/SKILL.md is broken", file.stderr)

    def test_epc_doctor_names_a_verify_skill_whose_block_differs_from_the_kits(self):
        consumer = self.consumer()
        self.assert_ok(self.consumer_epc(consumer, "install", "--from", self.kit, "HEAD",
                                               command=self.kit / "bin" / "epc"))
        git("config", "core.hooksPath", HOOKS_PATH, cwd=consumer)
        skill = consumer / "docs" / "skills" / "verify" / "SKILL.md"
        skill.write_text(skill.read_text().replace("## Contract", "## Contracts", 1))
        stale = self.consumer_epc(consumer, "doctor", "--from", self.kit)
        self.assertEqual(stale.returncode, 1)
        self.assertIn("block verify differs from kit commit", stale.stderr)

        skill.write_text("# Verify\n\n## Ladder\n")
        unmarked = self.consumer_epc(consumer, "doctor", "--from", self.kit)
        self.assertEqual(unmarked.returncode, 1)
        self.assertIn(".claude/skills/verify/SKILL.md holds no verify block", unmarked.stderr)

    def test_update_lays_out_the_copy_with_the_new_versions_installer(self):
        consumer = self.consumer()
        first = git("rev-parse", "HEAD", cwd=self.kit)
        self.assert_ok(self.consumer_epc(consumer, "install", "--from", self.kit, first,
                                               command=self.kit / "bin" / "epc"))
        git("config", "core.hooksPath", HOOKS_PATH, cwd=consumer)

        git("switch", "-q", "-c", "feat/extra", cwd=self.kit)
        installer = self.kit / "bin" / "epc"
        text = installer.read_text()
        self.assertIn('ALWAYS_TAKEN = ("hooks", "bin", "lib", "blocks", "skills", "agents")', text)
        installer.write_text(text.replace('ALWAYS_TAKEN = ("hooks", "bin", "lib", "blocks", "skills", "agents")',
                                          'ALWAYS_TAKEN = ("hooks", "bin", "lib", "blocks", "skills", "agents", "extra")'))
        (self.kit / "extra").mkdir()
        (self.kit / "extra" / "note.md").write_text("A path the new version takes.\n")
        git("add", "-A", cwd=self.kit)
        git("commit", "-qm", "feat(epicycle): take an extra path", cwd=self.kit)

        self.assert_ok(self.consumer_epc(consumer, "update", "--from", self.kit, "feat/extra"))
        self.assertEqual((consumer / ".epicycle" / "extra" / "note.md").read_text(), "A path the new version takes.\n")
        self.assert_ok(self.consumer_epc(consumer, "doctor", "--from", self.kit))

    def test_update_without_a_version_hands_off_to_the_newest_releases_installer_and_prints_its_notes(self):
        consumer = self.consumer()
        git("tag", "-a", "v0.1.0", "-m", "First release", cwd=self.kit)
        self.assert_ok(self.consumer_epc(consumer, "install", "--from", self.kit,
                                               command=self.kit / "bin" / "epc"))
        self.assertEqual(json.loads((consumer / "epicycle.json").read_text())["version"], "v0.1.0")
        git("config", "core.hooksPath", HOOKS_PATH, cwd=consumer)

        git("switch", "-q", "-c", "feat/extra", cwd=self.kit)
        installer = self.kit / "bin" / "epc"
        installer.write_text(installer.read_text().replace('ALWAYS_TAKEN = ("hooks", "bin", "lib", "blocks", "skills", "agents")',
                                                           'ALWAYS_TAKEN = ("hooks", "bin", "lib", "blocks", "skills", "agents", "extra")'))
        (self.kit / "extra").mkdir()
        (self.kit / "extra" / "note.md").write_text("A path the new version takes.\n")
        git("add", "-A", cwd=self.kit)
        git("commit", "-qm", "feat(epicycle): take an extra path", cwd=self.kit)
        git("tag", "-a", "v0.2.0", "-m", "- take extra/", cwd=self.kit)

        result = self.consumer_epc(consumer, "update", "--from", self.kit)
        self.assert_ok(result)
        self.assertIn("to v0.2.0", result.stdout)
        self.assertTrue(result.stdout.endswith("release notes since v0.1.0; make the edits they name:\nv0.2.0:\n  - take extra/\n"),
                        result.stdout)
        self.assertEqual((consumer / ".epicycle" / "extra" / "note.md").read_text(), "A path the new version takes.\n")
        self.assertEqual(json.loads((consumer / "epicycle.json").read_text())["version"], "v0.2.0")
        self.assert_ok(self.consumer_epc(consumer, "doctor", "--from", self.kit))

    def test_update_to_a_version_adding_a_required_field_succeeds_once_the_consumer_adds_it(self):
        consumer = self.consumer()
        self.assert_ok(self.consumer_epc(consumer, "install", "--from", self.kit, "HEAD",
                                               command=self.kit / "bin" / "epc"))
        git("config", "core.hooksPath", HOOKS_PATH, cwd=consumer)

        git("switch", "-q", "-c", "feat/extra-field", cwd=self.kit)
        installer = self.kit / "bin" / "epc"
        text = installer.read_text()
        for old, new in (("    return problems + kit_config.problems(config)\n",
                          '    problems += [] if "extra" in config else ["extra is required"]\n'
                          '    return problems + kit_config.problems({k: v for k, v in config.items() if k != "extra"})\n'),):
            self.assertEqual(text.count(old), 1, old)
            text = text.replace(old, new)
        installer.write_text(text)
        git("add", "-A", cwd=self.kit)
        git("commit", "-qm", "feat(epicycle)!: require an extra field\n\nBREAKING CHANGE: add \"extra\": true",
            cwd=self.kit)

        refused = self.consumer_epc(consumer, "update", "--from", self.kit, "feat/extra-field")
        self.assertEqual(refused.returncode, 1)
        self.assertIn("epicycle.json: extra is required", refused.stderr)
        config = json.loads((consumer / "epicycle.json").read_text())
        (consumer / "epicycle.json").write_text(json.dumps(dict(config, extra=True), indent=2) + "\n")
        self.assert_ok(self.consumer_epc(consumer, "update", "--from", self.kit, "feat/extra-field"))
        self.assert_ok(self.consumer_epc(consumer, "doctor", "--from", self.kit))

    def test_doctor_compares_a_git_ignored_verify_skill_with_the_kits_verify_block(self):
        consumer = self.consumer(verify=False)
        self.assert_ok(self.consumer_epc(consumer, "install", "--from", self.kit, "HEAD",
                                               command=self.kit / "bin" / "epc"))
        git("config", "core.hooksPath", HOOKS_PATH, cwd=consumer)
        (consumer / ".gitignore").write_text(".claude/skills/verify/\n")
        skill = consumer / ".claude" / "skills" / "verify" / "SKILL.md"
        skill.parent.mkdir()
        verify = (self.kit / "blocks" / "verify.md").read_text()
        skill.write_text(f"# Verify\n\n<!-- epicycle:verify -->\n{verify}<!-- epicycle:verify -->\n")
        self.assert_ok(self.consumer_epc(consumer, "doctor", "--from", self.kit))

        skill.write_text(f"# Verify\n\n<!-- epicycle:verify -->\n{verify}A stale line.\n<!-- epicycle:verify -->\n")
        stale = self.consumer_epc(consumer, "doctor", "--from", self.kit)
        self.assertEqual(stale.returncode, 1)
        self.assertIn(".claude/skills/verify/SKILL.md:3: block verify differs from kit commit", stale.stderr)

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

    def test_the_kits_guard_blocks_skipping_the_hooks(self):
        guard = self.kit / ".epicycle" / "bin" / "guard-git-command"
        result = run(guard, "--cwd", self.kit, "--", "git push --no-verify origin feat/change", cwd=self.kit,
                     env=ENV, check=False)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("Blocked by ", result.stderr)


if __name__ == "__main__":
    unittest.main()
