"""bin/epc install, update and doctor against the fixture kit and fixture consumers.

The fixture kit is a git repository tagged v0.9.0 and v0.10.0 (tests/fixtures/kit, then the
kit-update overlay; as strings, v0.10.0 sorts first), served by a local bare remote holding the
tags and by file:// archives. The tags are annotated with release notes as scripts/release writes
them.
"""

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EPC = ROOT / "bin" / "epc"
FIXTURES = ROOT / "tests" / "fixtures"

ENV = {k: v for k, v in os.environ.items()
       if not k.startswith(("GIT_", "EPICYCLE_")) and k not in ("PYTHONDONTWRITEBYTECODE", "CLAUDE_PROJECT_DIR")}
ENV.update(GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1",
           GIT_AUTHOR_NAME="test", GIT_AUTHOR_EMAIL="test@example.invalid",
           GIT_COMMITTER_NAME="test", GIT_COMMITTER_EMAIL="test@example.invalid")

# block-one as a Markdown formatter rewrites it: emphasis, bullets, wrapping, table padding
# and escapes change; the words stay.
FORMATTED_BLOCK_ONE = """
## Block one

Fixture block text with _emphasis_, **strong** words and a
`code_span`.

- first bullet
- second bullet, long enough to wrap when a formatter rewraps prose at a
  narrow width

| Name        | Value |
| ----------- | ----: |
| alpha       |     1 |
| beta\\_gamma |     2 |

"""


def run(*args, cwd, env=None, check=True):
    result = subprocess.run([str(a) for a in args], cwd=cwd, env=env or ENV, capture_output=True, text=True)
    if check and result.returncode != 0:
        raise AssertionError(f"{' '.join(map(str, args))} exited {result.returncode}:\n{result.stdout}{result.stderr}")
    return result


def git(*args, cwd):
    return run("git", *args, cwd=cwd).stdout.strip()


def tree(path):
    """{relative path: (is link, executable, bytes)} for every file under path, bytecode aside."""
    out = {}
    for item in sorted(Path(path).rglob("*")):
        if "__pycache__" in item.parts or (item.is_dir() and not item.is_symlink()):
            continue
        rel = item.relative_to(path).as_posix()
        if item.is_symlink():
            out[rel] = (True, False, os.readlink(item).encode())
        else:
            out[rel] = (False, bool(item.stat().st_mode & 0o100), item.read_bytes())
    return out


def kit_tree(kit, rev, *paths):
    """The same shape for the kit's files under paths at rev."""
    out = {}
    listing = git("ls-tree", "-r", "-z", rev, "--", *paths, cwd=kit)
    for line in filter(None, listing.split("\0")):
        meta, path = line.split("\t", 1)
        mode, _, sha = meta.split()
        data = subprocess.run(["git", "cat-file", "blob", sha], cwd=kit, env=ENV, capture_output=True).stdout
        out[path] = (mode == "120000", mode == "100755", data)
    return out


def block(text, name):
    """The text between a block's markers."""
    marker = f"<!-- epicycle:{name} -->\n"
    start = text.index(marker) + len(marker)
    return text[start:text.index(marker, start)]


def with_block(text, name, content):
    marker = f"<!-- epicycle:{name} -->\n"
    start = text.index(marker) + len(marker)
    return text[:start] + content + text[text.index(marker, start):]


def without_blocks(text):
    return re.sub(r"(<!-- epicycle:([a-z0-9-]+) -->\n).*?\1", r"\1\1", text, flags=re.S)


SECOND_NOTES = "- block-one names a third bullet\n- skill-one adds reference.md"


def setUpModule():
    global TMP, KIT, KIT_FIRST, KIT_SECOND, REMOTE, ARCHIVES
    TMP = Path(tempfile.mkdtemp(prefix="epicycle-test."))
    KIT = TMP / "kit"
    run("git", "init", "-q", "-b", "main", KIT, cwd=TMP)
    shutil.copytree(FIXTURES / "kit", KIT, dirs_exist_ok=True, symlinks=True)
    git("add", "-A", cwd=KIT)
    git("commit", "-qm", "feat: fixture kit", cwd=KIT)
    git("tag", "-a", "v0.9.0", "-m", "First release", cwd=KIT)
    shutil.copytree(FIXTURES / "kit-update", KIT, dirs_exist_ok=True, symlinks=True)
    for path in (FIXTURES / "kit-update.remove").read_text().split():
        git("rm", "-q", path, cwd=KIT)
    git("add", "-A", cwd=KIT)
    git("commit", "-qm", "feat: fixture kit update", cwd=KIT)
    git("tag", "-a", "v0.10.0", "-m", SECOND_NOTES, cwd=KIT)
    KIT_FIRST = git("rev-parse", "v0.9.0^{commit}", cwd=KIT)
    KIT_SECOND = git("rev-parse", "v0.10.0^{commit}", cwd=KIT)
    REMOTE = TMP / "remote.git"
    run("git", "clone", "-q", "--bare", KIT, REMOTE, cwd=TMP)
    ARCHIVES = TMP / "archives"
    ARCHIVES.mkdir()
    for commit in (KIT_FIRST, KIT_SECOND):
        git("archive", "--format=tar.gz", f"--prefix=epicycle-{commit}/", "-o", ARCHIVES / f"{commit}.tar.gz", commit, cwd=KIT)


def tearDownModule():
    shutil.rmtree(TMP)


class KitTest(unittest.TestCase):
    """A temporary directory per test, served the fixture kit's releases."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(dir=TMP))
        self.env = dict(ENV, EPICYCLE_CACHE=str(self.dir / "cache"), EPICYCLE_REMOTE=str(REMOTE),
                        EPICYCLE_ARCHIVE=f"file://{ARCHIVES}/{{commit}}.tar.gz")

    def epc(self, cwd, *args, ok=True):
        result = run(EPC, *args, cwd=cwd, env=self.env, check=False)
        if ok is not None:
            self.assertEqual(result.returncode == 0, ok, result.stdout + result.stderr)
        return result

    def consumer(self, name="consumer", pin=None, install=True, at=None):
        """A committed fixture consumer in at (default: its name); install takes v0.9.0 from the kit checkout."""
        path = self.dir / (at or name)
        run("git", "init", "-q", "-b", "main", path, cwd=self.dir)
        shutil.copytree(FIXTURES / "consumers" / name, path, dirs_exist_ok=True, symlinks=True)
        if pin:
            self.edit_config(path, version=pin[0], commit=pin[1])
        git("add", "-A", cwd=path)
        git("commit", "-qm", "chore: start", cwd=path)
        if install:
            self.epc(path, "install", "--from", KIT, "v0.9.0")
            git("config", "core.hooksPath", ".epicycle/hooks", cwd=path)
            git("add", "-A", cwd=path)
            git("commit", "-qm", "chore: take epicycle", cwd=path)
        return path

    def edit_config(self, path, **fields):
        config = json.loads((path / "epicycle.json").read_text())
        config.update(fields)
        (path / "epicycle.json").write_text(json.dumps(config, indent=2) + "\n")

    def assert_installed(self, path, rev):
        paths = ["hooks", "bin", "lib", "blocks", "skills", "agents"]
        self.assertEqual(tree(path / ".epicycle"), kit_tree(KIT, rev, *paths))


class EpicycleTest(KitTest):
    def test_epc_install_takes_every_skill_and_agent_of_the_kit_from_a_config_holding_check_alone(self):
        path = self.consumer("consumer-two", install=False)
        (path / "epicycle.json").write_text(json.dumps({"check": "true"}))
        self.epc(path, "install", "--from", KIT, "v0.9.0")

        self.assert_installed(path, "v0.9.0")
        skills, agents = ["skill-one", "skill-three", "skill-two"], ["agent-one.md", "agent-two.md"]
        self.assertEqual(sorted(os.listdir(path / ".epicycle" / "skills")), skills)
        self.assertEqual(sorted(os.listdir(path / ".epicycle" / "agents")), agents)
        for directory, folder, names in ((".claude/skills", "skills", skills), (".agents/skills", "skills", skills),
                                         (".claude/agents", "agents", agents)):
            self.assertEqual(sorted(os.listdir(path / directory)), names)
            for name in names:
                self.assertEqual(os.readlink(path / directory / name), f"../../.epicycle/{folder}/{name}")
                self.assertTrue((path / directory / name).exists())
        self.assertEqual(set(json.loads((path / "epicycle.json").read_text())), {"version", "commit", "check"})
        git("config", "core.hooksPath", ".epicycle/hooks", cwd=path)
        self.epc(path, "doctor", "--from", KIT)

    def test_install_writes_the_kit_paths_of_the_pinned_version_their_links_and_the_blocks(self):
        path = self.consumer("consumer-two", pin=("v0.9.0", KIT_FIRST), install=False)
        before = (path / "AGENTS.md").read_text()
        result = self.epc(path, "install", "--from", KIT)
        self.assertIn(f"installed v0.9.0 ({KIT_FIRST[:12]})", result.stdout)

        self.assert_installed(path, "v0.9.0")
        for link, target in ((".claude/skills/skill-one", "../../.epicycle/skills/skill-one"),
                             (".agents/skills/skill-one", "../../.epicycle/skills/skill-one"),
                             (".claude/agents/agent-two.md", "../../.epicycle/agents/agent-two.md")):
            self.assertEqual(os.readlink(path / link), target)
            self.assertTrue((path / link).exists())

        agents = (path / "AGENTS.md").read_text()
        self.assertEqual(block(agents, "block-one"), (FIXTURES / "kit/blocks/block-one.md").read_text())
        self.assertEqual(without_blocks(agents), before)
        config = json.loads((path / "epicycle.json").read_text())
        self.assertEqual((config["version"], config["commit"]), ("v0.9.0", KIT_FIRST))
        staged = git("diff", "--cached", "--name-only", cwd=path).split("\n")
        self.assertIn(".epicycle/hooks/pre-commit", staged)
        self.assertIn(".agents/skills/skill-one", staged)

    def test_install_into_a_config_with_an_inline_object_and_no_pin_keys_changes_only_the_pin_keys(self):
        path = self.consumer(install=False)
        fixture = (path / "epicycle.json").read_text()
        unpinned = fixture.replace('  "version": "",\n  "commit": "",\n', "")
        self.assertIn('"check": { "commit": "true", "merge": "true" }\n', unpinned)
        (path / "epicycle.json").write_text(unpinned)
        self.epc(path, "install", "--from", KIT, "v0.9.0")
        pinned = fixture.replace('"version": ""', '"version": "v0.9.0"').replace('"commit": ""', f'"commit": "{KIT_FIRST}"')
        self.assertEqual((path / "epicycle.json").read_text(), pinned)

    def test_install_from_a_release_takes_the_tagged_commit_archive_and_pins_both(self):
        path = self.consumer("consumer-two", install=False)
        local = self.consumer("consumer-two", install=False, at="local")
        self.epc(path, "install", "v0.9.0")
        self.epc(local, "install", "--from", KIT, "v0.9.0")
        self.assertEqual(tree(path / ".epicycle"), tree(local / ".epicycle"))
        self.assert_installed(path, "v0.9.0")
        config = json.loads((path / "epicycle.json").read_text())
        self.assertEqual((config["version"], config["commit"]), ("v0.9.0", KIT_FIRST))
        self.assertTrue((self.dir / "cache" / f"{KIT_FIRST}.tar.gz").is_file())

    def test_doctor_runs_from_the_cached_release_archive_and_tag_without_a_download(self):
        path = self.consumer(install=False)
        remote = self.dir / "remote.git"
        shutil.copytree(REMOTE, remote)
        self.env["EPICYCLE_REMOTE"] = str(remote)
        self.epc(path, "install", "v0.9.0")
        git("config", "core.hooksPath", ".epicycle/hooks", cwd=path)
        self.env["EPICYCLE_ARCHIVE"] = f"file://{self.dir}/absent/{{commit}}.tar.gz"
        shutil.rmtree(remote)
        self.epc(path, "doctor")
        shutil.rmtree(self.dir / "cache")
        result = self.epc(path, "doctor", ok=False)
        self.assertIn(f"cannot download file://{self.dir}/absent/{KIT_FIRST}.tar.gz", result.stderr)

    def test_install_and_doctor_pass_with_a_cache_that_cannot_be_written(self):
        path = self.consumer(install=False)
        blocked = self.dir / "cache-file"
        blocked.write_text("a file where the cache directory would go\n")
        self.env["EPICYCLE_CACHE"] = str(blocked)
        self.epc(path, "install", "v0.9.0")
        git("config", "core.hooksPath", ".epicycle/hooks", cwd=path)
        self.epc(path, "doctor")

    def test_doctor_names_a_missing_or_non_string_version_without_failing_itself(self):
        path = self.consumer()
        for fields, named in ((None, "epicycle.json: version is required"), (1, "epicycle.json: version must be a string")):
            for args in (("--from", KIT), ()):
                with self.subTest(version=fields, source=args or "release"):
                    config = json.loads((path / "epicycle.json").read_text())
                    config.pop("version", None)
                    if fields is not None:
                        config["version"] = fields
                    (path / "epicycle.json").write_text(json.dumps(config))
                    result = self.epc(path, "doctor", *args, ok=False)
                    self.assertIn(named, result.stderr)
                    self.assertNotIn("Traceback", result.stderr)

    def test_doctor_falls_back_to_the_remote_for_an_unreadable_tag_cache_entry(self):
        path = self.consumer(install=False)
        self.epc(path, "install", "v0.9.0")
        git("config", "core.hooksPath", ".epicycle/hooks", cwd=path)
        [entry] = (self.dir / "cache").glob("*-v0.9.0.commit")
        for corrupt in (lambda: entry.write_bytes(b"\xff\xfe"), lambda: (entry.unlink(), entry.mkdir())):
            with self.subTest():
                corrupt()
                result = self.epc(path, "doctor")
                self.assertNotIn("Traceback", result.stderr)

    def test_doctor_names_a_version_whose_tag_points_at_another_commit(self):
        path = self.consumer()
        self.edit_config(path, version="v0.10.0")
        for args in (("--from", KIT), ()):
            with self.subTest(source=args or "release"):
                result = self.epc(path, "doctor", *args, ok=False)
                self.assertIn(f"epicycle.json: v0.10.0 points at {KIT_SECOND[:12]}, but epicycle.json pins {KIT_FIRST[:12]}",
                              result.stderr)

    def test_install_refuses_a_pin_whose_tag_points_at_another_commit(self):
        path = self.consumer(pin=("v0.9.0", KIT_SECOND), install=False)
        result = self.epc(path, "install", ok=False)
        self.assertIn(f"v0.9.0 points at {KIT_FIRST[:12]}, but epicycle.json pins {KIT_SECOND[:12]}", result.stderr)
        self.assertFalse((path / ".epicycle").exists())

    def test_install_refuses_an_archive_holding_another_commit(self):
        path = self.consumer(install=False)
        swapped = self.dir / "swapped"
        swapped.mkdir()
        shutil.copy(ARCHIVES / f"{KIT_SECOND}.tar.gz", swapped / f"{KIT_FIRST}.tar.gz")
        self.env["EPICYCLE_ARCHIVE"] = f"file://{swapped}/{{commit}}.tar.gz"
        result = self.epc(path, "install", "v0.9.0", ok=False)
        self.assertIn(f"archive for {KIT_FIRST[:12]} holds commit {KIT_SECOND[:12]}", result.stderr)
        self.assertFalse((path / ".epicycle").exists())

    def test_install_refuses_a_marker_naming_no_kit_block_and_writes_nothing(self):
        path = self.consumer(install=False)
        with open(path / "CLAUDE.md", "a") as f:
            f.write("<!-- epicycle:block-nine -->\n<!-- epicycle:block-nine -->\n")
        result = self.epc(path, "install", "--from", KIT, "v0.9.0", ok=False)
        self.assertIn("CLAUDE.md: kit v0.9.0 has no block block-nine", result.stderr)
        self.assertFalse((path / ".epicycle").exists())
        self.assertEqual(git("status", "--porcelain", cwd=path), "M CLAUDE.md")

    def test_doctor_passes_on_an_installed_consumer(self):
        path = self.consumer()
        result = self.epc(path, "doctor", "--from", KIT)
        self.assertIn(f"epc doctor: v0.9.0 ({KIT_FIRST[:12]}) ok", result.stdout)

    def test_a_consumer_whose_epicycle_links_to_another_directory_is_checked_and_installed_as_a_consumer(self):
        path = self.consumer()
        elsewhere = self.dir / "elsewhere"
        os.rename(path / ".epicycle", elsewhere)
        os.symlink(elsewhere, path / ".epicycle")

        result = self.epc(path, "doctor", "--from", KIT, ok=False)
        self.assertIn("untracked file .epicycle/ is not in kit commit", result.stderr)
        self.assertNotIn("the kit's working tree", result.stdout + result.stderr)
        self.assertIn(f"v0.9.0 ({KIT_FIRST[:12]})", self.epc(path, "install", "--from", KIT).stdout)
        self.assertFalse((path / ".epicycle").is_symlink())
        self.assert_installed(path, "v0.9.0")
        self.epc(path, "doctor", "--from", KIT)

    def test_epc_doctor_names_each_missing_or_stale_piece_of_a_consumer(self):
        path = self.consumer()
        with open(path / ".epicycle/hooks/pre-commit", "a") as f:
            f.write("echo edited\n")
        (path / ".epicycle/hooks/pre-rebase").write_text("#!/bin/sh\n")
        os.symlink("../../.epicycle/skills/skill-gone", path / ".agents/skills/skill-gone")
        agents = (path / "AGENTS.md").read_text()
        agents = agents.replace("second bullet", "third bullet")
        (path / "AGENTS.md").write_text(agents)
        self.edit_config(path, checkout={"setup": ""})
        git("config", "--unset", "core.hooksPath", cwd=path)
        settings = json.loads((path / ".claude/settings.json").read_text())
        settings["permissions"]["deny"].remove("Bash(git commit --no-verify:*)")
        (path / ".claude/settings.json").write_text(json.dumps(settings))

        result = self.epc(path, "doctor", "--from", KIT, ok=False)
        at = f"kit commit {KIT_FIRST[:12]}"
        for named in (f".epicycle/hooks/pre-commit differs from {at}",
                      f"untracked file .epicycle/hooks/pre-rebase is not in {at}",
                      "link .agents/skills/skill-gone is broken",
                      "block block-one differs from",
                      "epicycle.json: checkout.setup must be a non-empty string",
                      "core.hooksPath is unset",
                      ".claude/settings.json: missing the deny entry Bash(git commit --no-verify:*)"):
            self.assertIn(named, result.stderr)
        self.assertIn("epc doctor: 7 failed", result.stderr)

    def test_epc_check_exits_non_zero_naming_epc_doctor(self):
        path = self.consumer()
        result = self.epc(path, "check", "--from", KIT, ok=False)
        self.assertEqual((result.returncode, result.stdout), (1, ""))
        self.assertEqual(result.stderr, "epc check: renamed; run epc doctor\n")

    def test_doctor_names_each_missing_entry_of_the_agent_settings(self):
        path = self.consumer()
        settings = json.loads((path / ".claude/settings.json").read_text())
        settings["hooks"]["PreToolUse"][0]["hooks"] = []
        settings["permissions"]["deny"].remove("Bash(git commit -n:*)")
        settings["permissions"]["ask"].remove("Write(/.epicycle/**)")
        (path / ".claude/settings.json").write_text(json.dumps(settings))
        (path / ".codex/hooks.json").write_text(json.dumps({"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": []}]}}))
        result = self.epc(path, "doctor", "--from", KIT, ok=False)
        for named in ('.claude/settings.json: missing the PreToolUse Bash guard hook "$CLAUDE_PROJECT_DIR"/.epicycle/bin/guard-git-command',
                      ".claude/settings.json: missing the deny entry Bash(git commit -n:*)",
                      ".claude/settings.json: missing the ask entry Write(/.epicycle/**)",
                      '.codex/hooks.json: missing the PreToolUse Bash guard hook "$(git rev-parse --show-toplevel)/.epicycle/bin/guard-git-command"'):
            self.assertIn(named, result.stderr)
        self.assertIn("epc doctor: 4 failed", result.stderr)

    def test_doctor_takes_a_guard_hook_only_on_a_matcher_naming_bash(self):
        path = self.consumer()
        for matcher, ok in (("Bash", True), ("Edit|Bash", False), ("*", False), ("", False), (None, False),
                            ("Edit", False)):
            with self.subTest(matcher=matcher):
                for rel in (".claude/settings.json", ".codex/hooks.json"):
                    settings = json.loads((path / rel).read_text())
                    entry = settings["hooks"]["PreToolUse"][0]
                    entry.pop("matcher", None)
                    if matcher is not None:
                        entry["matcher"] = matcher
                    (path / rel).write_text(json.dumps(settings))
                result = self.epc(path, "doctor", "--from", KIT, ok=ok)
                if not ok:
                    for rel in (".claude/settings.json", ".codex/hooks.json"):
                        self.assertIn(f"{rel}: missing the PreToolUse Bash guard hook", result.stderr)

    def test_doctor_names_each_invalid_config(self):
        path = self.consumer()
        cases = {
            "{": "epicycle.json is not valid JSON",
            '{"version": "v0.9.0"}': "epicycle.json: check.commit is required",
            json.dumps({"check": "true", "skils": []}):
                "epicycle.json: unknown field 'skils'; epicycle.json holds version, commit, check, checkout",
        }
        for text, named in cases.items():
            with self.subTest(text=text):
                (path / "epicycle.json").write_text(text)
                self.assertIn(named, self.epc(path, "doctor", "--from", KIT, ok=False).stderr)
        git("checkout", "epicycle.json", cwd=path)
        for fields, named in (({"commit": "abc"}, "commit must be a full 40-character commit id"),
                              ({"check": {"merge": "true"}}, "check.commit is required"),
                              ({"check": ""}, "check must be a command or an object holding commit and [merge]"),
                              ({"checkout": {"setup": ""}}, "checkout.setup must be a non-empty string")):
            with self.subTest(fields=fields):
                git("checkout", "epicycle.json", cwd=path)
                self.edit_config(path, **fields)
                self.assertIn(named, self.epc(path, "doctor", "--from", KIT, ok=False).stderr)

    def test_epc_doctor_names_a_leftover_gate_field_and_check_commit_as_its_home(self):
        path = self.consumer()
        self.edit_config(path, gate={"command": "true", "directory": "app", "skip": ["*.md"]})
        stderr = self.epc(path, "doctor", "--from", KIT, ok=False).stderr
        self.assertIn("epicycle.json: gate is removed; check.commit holds its command", stderr)
        self.assertIn("a gate.directory becomes `cd <directory> && <command>`; gate.skip goes", stderr)
        self.assertNotIn("unknown field 'gate'", stderr)

    def test_epc_doctor_names_leftover_skills_agents_and_scopes_fields_with_where_each_went(self):
        path = self.consumer()
        self.edit_config(path, skills=["skill-one"], agents=["agent-two"], scopes={"list": ["app"], "command": "x"})
        stderr = self.epc(path, "doctor", "--from", KIT, ok=False).stderr
        for named in ("epicycle.json: skills is removed; install takes every skill of the kit",
                      "epicycle.json: agents is removed; install takes every agent of the kit",
                      "epicycle.json: scopes is removed; a commit scope is free-form; the project's AGENTS.md "
                      "describes its scopes; delete the field and any scopes command script"):
            self.assertIn(named, stderr)
        self.assertNotIn("unknown field", stderr)

    def test_epc_doctor_names_leftover_lfs_and_protected_fields_with_where_each_went(self):
        path = self.consumer()
        self.edit_config(path, lfs=True, protected=["main"])
        stderr = self.epc(path, "doctor", "--from", KIT, ok=False).stderr
        for named in ("epicycle.json: lfs is removed; Git LFS is on where a tracked .gitattributes sets filter=lfs; "
                      "delete the field",
                      "epicycle.json: protected is removed; pre-push refuses every update of the remote's default "
                      "branch; delete the field"):
            self.assertIn(named, stderr)
        self.assertNotIn("unknown field", stderr)

    def test_doctor_passes_and_status_stays_clean_after_a_consumer_script_imports_a_lib_module_with_bytecode_on(self):
        path = self.consumer()
        git("cat-file", "-e", "v0.9.0:lib/.gitignore", cwd=KIT)
        # In-place bytecode, whatever cache prefix the interpreter defaults to.
        out = run("python3", "-X", "pycache_prefix=", path / "scripts/kit-rules", "git", "status", cwd=path).stdout
        self.assertEqual(out.split("\n")[0], str((path / ".epicycle/lib/kit_rules.py").resolve()))
        self.assertTrue(any((path / ".epicycle/lib/__pycache__").iterdir()))
        self.assertEqual(git("status", "--porcelain", cwd=path), "")
        self.epc(path, "doctor", "--from", KIT)

    def test_doctor_passes_after_a_formatter_rewrites_a_block(self):
        path = self.consumer()
        agents = (path / "AGENTS.md").read_text()
        (path / "AGENTS.md").write_text(with_block(agents, "block-one", FORMATTED_BLOCK_ONE))
        self.epc(path, "doctor", "--from", KIT)

    def test_doctor_fails_naming_the_block_when_a_word_in_it_changes(self):
        path = self.consumer()
        agents = (path / "AGENTS.md").read_text()
        reworded = FORMATTED_BLOCK_ONE.replace("second bullet", "third bullet")
        (path / "AGENTS.md").write_text(with_block(agents, "block-one", reworded))
        line = agents.split("\n").index("<!-- epicycle:block-one -->") + 1
        result = self.epc(path, "doctor", "--from", KIT, ok=False)
        self.assertIn(f'AGENTS.md:{line}: block block-one differs from kit commit {KIT_FIRST[:12]} at word 16: '
                      '"second" in the kit, "third" here', result.stderr)

    def test_doctor_fails_naming_the_block_when_an_identifier_in_a_code_span_or_a_word_changes(self):
        path = self.consumer()
        agents = (path / "AGENTS.md").read_text()
        for old, new, kit, here in (("`code_span`", "`codespan`", "`code_span`.", "`codespan`."),
                                    ("beta\\_gamma", "betagamma", "beta_gamma", "betagamma")):
            with self.subTest(new=new):
                self.assertIn(old, FORMATTED_BLOCK_ONE)
                (path / "AGENTS.md").write_text(with_block(agents, "block-one", FORMATTED_BLOCK_ONE.replace(old, new)))
                result = self.epc(path, "doctor", "--from", KIT, ok=False)
                self.assertIn("block block-one differs", result.stderr)
                self.assertIn(f'"{kit.rstrip(".")}', result.stderr)
                self.assertIn(f'"{here.rstrip(".")}', result.stderr)

    def test_install_and_update_keep_a_reformatted_block_byte_for_byte_and_rewrite_a_reworded_one(self):
        path = self.consumer()
        two = ("Fixture block two: one paragraph the kit owns, whose default is `git worktree add`, and\n"
               "whose other command is `git worktree remove`.\n\n")
        agents = with_block((path / "AGENTS.md").read_text(), "block-one", FORMATTED_BLOCK_ONE)
        claude = with_block((path / "CLAUDE.md").read_text(), "block-two", two)
        (path / "AGENTS.md").write_text(agents)
        (path / "CLAUDE.md").write_text(claude)
        git("commit", "-qam", "docs: format the blocks", cwd=path)

        self.epc(path, "install", "--from", KIT)
        self.assertEqual((path / "AGENTS.md").read_bytes(), agents.encode())
        self.assertEqual((path / "CLAUDE.md").read_bytes(), claude.encode())
        self.epc(path, "update", "--from", KIT, "v0.10.0")
        self.assertEqual((path / "CLAUDE.md").read_bytes(), claude.encode())
        self.assertEqual(block((path / "AGENTS.md").read_text(), "block-one"),
                         (FIXTURES / "kit-update/blocks/block-one.md").read_text())

        (path / "CLAUDE.md").write_text(claude.replace("other command", "second command"))
        self.epc(path, "install", "--from", KIT)
        self.assertEqual(block((path / "CLAUDE.md").read_text(), "block-two"),
                         (FIXTURES / "kit/blocks/block-two.md").read_text())
        self.epc(path, "doctor", "--from", KIT)

    def test_install_and_doctor_name_a_file_holding_a_marker_that_is_not_utf_8(self):
        path = self.consumer()
        (path / "notes.md").write_bytes(b"caf\xe9\n<!-- epicycle:block-two -->\n<!-- epicycle:block-two -->\n")
        named = "notes.md: holds a block marker but is not valid UTF-8 (invalid continuation byte at byte 3)"
        for command in ("doctor", "install"):
            with self.subTest(command=command):
                result = self.epc(path, command, "--from", KIT, ok=False)
                self.assertIn(named, result.stderr)
                self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(git("status", "--porcelain", cwd=path), "?? notes.md")

    def test_doctor_names_agent_settings_whose_hooks_are_not_the_expected_types(self):
        path = self.consumer()
        for rel, settings in ((".codex/hooks.json", {"hooks": ["x"]}),
                              (".codex/hooks.json", {"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": 5}]}}),
                              (".claude/settings.json", {"hooks": "x", "permissions": []})):
            with self.subTest(rel=rel, settings=settings):
                git("checkout", ".", cwd=path)
                (path / rel).write_text(json.dumps(settings))
                result = self.epc(path, "doctor", "--from", KIT, ok=False)
                self.assertIn(f"{rel}: missing the PreToolUse Bash guard hook", result.stderr)
                self.assertNotIn("Traceback", result.stderr)

    def test_install_and_doctor_leave_markers_in_code_blocks_alone(self):
        path = self.consumer(install=False)
        examples = ("```markdown\n<!-- epicycle:block-one -->\n```\n\n"
                    "~~~~\n<!-- epicycle:block-two -->\n```\n<!-- epicycle:block-two -->\n~~~~\n\n"
                    "    <!-- epicycle:block-one -->\n    <!-- epicycle:block-one -->\n")
        with open(path / "CLAUDE.md", "a") as f:
            f.write("\n" + examples)
        git("commit", "-qam", "docs: marker examples", cwd=path)
        self.epc(path, "install", "--from", KIT, "v0.9.0")
        git("config", "core.hooksPath", ".epicycle/hooks", cwd=path)
        self.assertTrue((path / "CLAUDE.md").read_text().endswith("\n" + examples))
        self.epc(path, "doctor", "--from", KIT)

    def test_install_refuses_a_link_folder_that_is_a_symlink_and_writes_nothing(self):
        path = self.consumer(install=False)
        (path / "elsewhere").mkdir()
        (path / ".claude/skills").symlink_to("../elsewhere")
        result = self.epc(path, "install", "--from", KIT, "v0.9.0", ok=False)
        self.assertIn(".claude/skills must be a directory, not a link or file", result.stderr)
        self.assertFalse((path / ".epicycle").exists())
        self.assertEqual(git("status", "--porcelain", "--", "AGENTS.md", "CLAUDE.md", "epicycle.json", cwd=path), "")

    def test_epc_doctor_names_a_leftover_workflow_section_and_where_each_of_its_keys_lives(self):
        path = self.consumer()
        agents = (path / "AGENTS.md").read_text()
        section = ("## Workflow\n\nValues for the workflow skills.\n\n"
                   "- **Spec**: `docs/spec.md`.\n- **Gates**: `true`.\n- **Models**: worker and senior.\n"
                   "- **Notes**: a key the kit never had.\n\n")
        (path / "AGENTS.md").write_text(agents.replace("<!-- epicycle:block-one -->\n", section + "<!-- epicycle:block-one -->\n", 1))
        line = len(agents[:agents.index("<!-- epicycle:block-one -->")].splitlines()) + 1
        result = self.epc(path, "doctor", "--from", KIT, ok=False)
        self.assertEqual(result.stderr.splitlines(), [
            f"epc doctor: AGENTS.md:{line}: the ## Workflow section is removed; move each value to its home, "
            "then delete the section",
            f"epc doctor: AGENTS.md:{line + 4}: Workflow key Spec: a section of the project's own in AGENTS.md "
            "states it",
            f"epc doctor: AGENTS.md:{line + 5}: Workflow key Gates: the verify skill holds the check per change "
            "kind, else check.commit of epicycle.json; check.merge of epicycle.json runs at each milestone and "
            "before a PR is marked ready",
            f"epc doctor: AGENTS.md:{line + 6}: Workflow key Models: deliver and the conventions block state the "
            "model tier per role; delete it",
            "epc doctor: 4 failed"])

    def test_epc_doctor_passes_on_an_agents_md_without_a_workflow_section(self):
        path = self.consumer()
        self.assertNotIn("## Workflow", (path / "AGENTS.md").read_text())
        result = self.epc(path, "doctor", "--from", KIT)
        self.assertEqual(result.stderr, "")

    def test_install_from_a_checkout_pins_a_tag_by_name_and_another_revision_by_commit(self):
        kit = self.dir / "kit"
        run("git", "clone", "-q", KIT, kit, cwd=self.dir)
        path = self.consumer(install=False)
        self.epc(path, "install", "--from", kit, "v0.9.0")
        self.assertEqual(json.loads((path / "epicycle.json").read_text())["version"], "v0.9.0")
        self.epc(path, "install", "--from", kit, "main")
        config = json.loads((path / "epicycle.json").read_text())
        self.assertEqual((config["version"], config["commit"]), (KIT_SECOND, KIT_SECOND))
        git("commit", "-q", "--allow-empty", "-m", "feat: kit moves on", cwd=kit)
        self.epc(path, "install", "--from", kit)
        git("config", "core.hooksPath", ".epicycle/hooks", cwd=path)
        self.epc(path, "doctor", "--from", kit)

    def test_doctor_compares_code_spans_across_line_breaks_in_either_text(self):
        path = self.consumer()
        claude = (path / "CLAUDE.md").read_text()
        rewrapped = ("Fixture block two: one paragraph the kit owns, whose default is `git worktree add`, and whose other\n"
                     "command is `git worktree\nremove`.\n")
        (path / "CLAUDE.md").write_text(with_block(claude, "block-two", rewrapped))
        self.epc(path, "doctor", "--from", KIT)
        (path / "CLAUDE.md").write_text(with_block(claude, "block-two", rewrapped.replace("worktree add", "worktree move")))
        result = self.epc(path, "doctor", "--from", KIT, ok=False)
        self.assertIn('block block-two differs from kit commit', result.stderr)
        self.assertIn('"`git worktree add`" in the kit, "`git worktree move`" here', result.stderr)

    def test_doctor_reads_markers_after_a_line_opening_with_an_inline_triple_backtick_span(self):
        path = self.consumer(install=False)
        agents = (path / "AGENTS.md").read_text()
        (path / "AGENTS.md").write_text("```inline``` shows triple backticks.\n\n" + agents)
        git("commit", "-qam", "docs: inline span", cwd=path)
        self.epc(path, "install", "--from", KIT, "v0.9.0")
        git("config", "core.hooksPath", ".epicycle/hooks", cwd=path)
        self.epc(path, "doctor", "--from", KIT)
        agents = (path / "AGENTS.md").read_text()
        (path / "AGENTS.md").write_text(agents.replace("second bullet", "third bullet"))
        self.assertIn("block block-one differs", self.epc(path, "doctor", "--from", KIT, ok=False).stderr)

    def test_update_moves_the_consumer_between_two_kit_commits_and_keeps_project_text_outside_the_markers(self):
        path = self.consumer()
        agents = (path / "AGENTS.md").read_text().replace("Project text before", "Project text, edited, before")
        (path / "AGENTS.md").write_text(agents + "\nProject text added at the end.\n")
        git("commit", "-qam", "docs: project edits", cwd=path)
        outside = {name: without_blocks((path / name).read_text()) for name in ("AGENTS.md", "CLAUDE.md")}

        result = self.epc(path, "update", "--from", KIT, "v0.10.0")
        self.assertIn(f"updated v0.9.0 ({KIT_FIRST[:12]}) to v0.10.0 ({KIT_SECOND[:12]})", result.stdout)
        self.assert_installed(path, "v0.10.0")
        config = json.loads((path / "epicycle.json").read_text())
        self.assertEqual((config["version"], config["commit"]), ("v0.10.0", KIT_SECOND))
        self.assertEqual(block((path / "AGENTS.md").read_text(), "block-one"),
                         (FIXTURES / "kit-update/blocks/block-one.md").read_text())
        for name, text in outside.items():
            self.assertEqual(without_blocks((path / name).read_text()), text)
        self.epc(path, "doctor", "--from", KIT)

    def test_install_removes_the_links_of_skills_and_agents_the_kit_lacks(self):
        path = self.consumer()
        gone = (".claude/skills/skill-gone", ".agents/skills/skill-gone", ".claude/agents/agent-gone.md")
        for link in gone:
            folder = "agents" if link.endswith(".md") else "skills"
            os.symlink(f"../../.epicycle/{folder}/{Path(link).name}", path / link)
        git("add", "-A", cwd=path)
        git("commit", "-qm", "chore: link a skill and an agent the kit lacks", cwd=path)
        self.epc(path, "install", "--from", KIT)
        for link in gone:
            self.assertFalse(os.path.lexists(path / link), link)
        self.assertIn("D  .claude/skills/skill-gone", git("status", "--porcelain", cwd=path).split("\n"))
        self.epc(path, "doctor", "--from", KIT)

    def test_doctor_leaves_blocks_of_a_nested_consumer_to_that_consumer(self):
        path = self.consumer()
        nested = path / "fixtures" / "inner"
        nested.mkdir(parents=True)
        (nested / "epicycle.json").write_text("{}\n")
        (nested / "AGENTS.md").write_text("<!-- epicycle:block-nine -->\nits own text\n<!-- epicycle:block-nine -->\n")
        self.epc(path, "doctor", "--from", KIT)


def agent_parts(text):
    """The name, description and body of a fixture agent file."""
    _, front, body = text.split("---\n", 2)
    fields = dict(line.split(": ", 1) for line in front.splitlines())
    return fields["name"], fields["description"], body.strip("\n") + "\n"


def codex_text(name, *lines):
    return "\n".join([f"# Written by epc from .epicycle/agents/{name}.md; epc install and update rewrite it.",
                      f'name = "{name}"', *lines]) + "\n"


# The Codex agent of each fixture kit agent, by its description.
CODEX_TEXTS = {
    f"Fixture agent {name}.": codex_text(name, f'description = "Fixture agent {name}."',
                                         "developer_instructions = '''", "Fixture instructions.", "'''")
    for name in ("agent-one", "agent-two")}
CODEX_TEXTS['Fixture agent agent-one, "revised".'] = codex_text(
    "agent-one", r'description = "Fixture agent agent-one, \"revised\"."', 'developer_instructions = """',
    "Revised fixture instructions.", "", r"They quote ''' and \"\"\", a path C:\\kit\\n and a tab:" + "\tend.",
    '"""')


class CodexAgentTest(KitTest):
    def assert_codex_agents(self, path, kit_agents):
        """Each kit agent in kit_agents has its Codex agent, parsed back where tomllib exists."""
        for agent in sorted(kit_agents.glob("*.md")):
            toml = path / ".codex/agents" / f"{agent.stem}.toml"
            text = toml.read_text()
            self.assertTrue(text.startswith(f"# Written by epc from .epicycle/agents/{agent.name};"), text)
            name, description, body = agent_parts(agent.read_text())
            try:
                import tomllib
            except ImportError:
                self.assertEqual(text, CODEX_TEXTS[description])
                continue
            self.assertEqual(tomllib.loads(text),
                             {"name": name, "description": description, "developer_instructions": body})

    def test_epc_install_writes_a_codex_agent_for_each_kit_agent(self):
        path = self.consumer()
        self.assertEqual(sorted(os.listdir(path / ".codex/agents")), ["agent-one.toml", "agent-two.toml"])
        self.assert_codex_agents(path, path / ".epicycle/agents")
        self.assertIn("'''\nFixture instructions.\n'''", (path / ".codex/agents/agent-one.toml").read_text())
        self.assertEqual(git("status", "--porcelain", cwd=path), "")
        self.assertIn(".codex/agents/agent-one.toml", git("ls-files", cwd=path).split("\n"))

    def test_epc_doctor_names_a_missing_or_edited_codex_agent(self):
        path = self.consumer()
        (path / ".codex/agents/agent-one.toml").unlink()
        with open(path / ".codex/agents/agent-two.toml", "a") as f:
            f.write('model = "edited"\n')
        (path / ".codex/agents/agent-gone.toml").write_text(
            "# Written by epc from .epicycle/agents/agent-gone.md; epc install and update rewrite it.\n")
        (path / ".codex/agents/own.toml").write_text('name = "own"\n')

        result = self.epc(path, "doctor", "--from", KIT, ok=False)
        at = f"kit commit {KIT_FIRST[:12]}"
        for named in ("Codex agent .codex/agents/agent-one.toml is missing; epc install writes it from agents/agent-one.md",
                      f"Codex agent .codex/agents/agent-two.toml differs from agents/agent-two.md of {at}",
                      f"Codex agent .codex/agents/agent-gone.toml is the kit's, for an agent {at} lacks"):
            self.assertIn(named, result.stderr)
        self.assertNotIn("own.toml", result.stderr)
        self.assertIn("epc doctor: 3 failed", result.stderr)

        self.epc(path, "install", "--from", KIT)
        self.epc(path, "doctor", "--from", KIT)

    def test_epc_update_rewrites_the_codex_agents_and_keeps_a_projects_own(self):
        path = self.consumer()
        own = 'name = "own"\ndescription = "The project\'s own agent."\ndeveloper_instructions = "Own."\n'
        (path / ".codex/agents/own.toml").write_text(own)
        (path / ".codex/agents/agent-gone.toml").write_text(
            "# Written by epc from .epicycle/agents/agent-gone.md; epc install and update rewrite it.\n")
        git("add", "-A", cwd=path)
        git("commit", "-qm", "chore: add codex agents", cwd=path)

        self.epc(path, "update", "--from", KIT, "v0.10.0")
        self.assert_codex_agents(path, path / ".epicycle/agents")
        self.assertIn("Revised fixture instructions.", (path / ".codex/agents/agent-one.toml").read_text())
        self.assertEqual((path / ".codex/agents/own.toml").read_text(), own)
        self.assertFalse((path / ".codex/agents/agent-gone.toml").exists())
        status = git("status", "--porcelain", cwd=path).split("\n")
        self.assertIn("M  .codex/agents/agent-one.toml", status)
        self.assertIn("D  .codex/agents/agent-gone.toml", status)
        self.epc(path, "doctor", "--from", KIT)

    def test_install_refuses_a_kit_agent_whose_name_or_description_is_quoted_or_a_block_scalar(self):
        kit = self.dir / "kit"
        run("git", "clone", "-q", KIT, kit, cwd=self.dir)
        agent = kit / "agents/agent-two.md"
        plain = agent.read_text()
        path = self.consumer(install=False)
        for edited, named in ((plain.replace("name: agent-two", "name: 'agent-two'"), "name"),
                              (plain.replace("description: Fixture", 'description: "Fixture'), "description"),
                              (plain.replace("description: Fixture agent agent-two.", "description: >\n  Folded."),
                               "description"),
                              (plain.replace("description: Fixture agent agent-two.", "description: |"), "description")):
            agent.write_text(edited)
            git("commit", "-qam", "test: style a front matter value", cwd=kit)
            result = self.epc(path, "install", "--from", kit, "HEAD", ok=False)
            self.assertIn(f"agents/agent-two.md: its front matter's {named} must be a plain value", result.stderr)
            self.assertFalse((path / ".epicycle").exists())

    def test_install_refuses_a_projects_own_codex_agent_holding_a_kit_agents_name_and_writes_nothing(self):
        path = self.consumer(install=False)
        (path / ".codex/agents").mkdir()
        (path / ".codex/agents/agent-one.toml").write_text('name = "agent-one"\n')
        result = self.epc(path, "install", "--from", KIT, "v0.9.0", ok=False)
        self.assertIn(".codex/agents/agent-one.toml exists and is the project's own", result.stderr)
        self.assertFalse((path / ".epicycle").exists())
        self.assertEqual((path / ".codex/agents/agent-one.toml").read_text(), 'name = "agent-one"\n')


class DefaultVersionTest(KitTest):
    """install and update without a version, from the release remote and from a kit checkout."""

    def sources(self):
        return (("release", ()), ("checkout", ("--from", KIT)))

    def pin(self, path):
        config = json.loads((path / "epicycle.json").read_text())
        return config["version"], config["commit"]

    def test_a_first_install_without_a_version_pins_the_newest_release(self):
        for name, source in self.sources():
            with self.subTest(source=name):
                path = self.consumer("consumer-two", install=False, at=name)
                result = self.epc(path, "install", *source)
                self.assertIn(f"installed v0.10.0 ({KIT_SECOND[:12]})", result.stdout)
                self.assertEqual(self.pin(path), ("v0.10.0", KIT_SECOND))
                self.assert_installed(path, "v0.10.0")

    def test_install_without_a_version_reinstalls_the_pin(self):
        for name, source in self.sources():
            with self.subTest(source=name):
                path = self.consumer(at=name)
                shutil.rmtree(path / ".epicycle")
                result = self.epc(path, "install", *source)
                self.assertIn(f"installed v0.9.0 ({KIT_FIRST[:12]})", result.stdout)
                self.assertEqual(self.pin(path), ("v0.9.0", KIT_FIRST))
                self.assert_installed(path, "v0.9.0")
                self.assertEqual(git("status", "--porcelain", cwd=path), "")

    def test_epc_update_without_a_version_moves_to_the_newest_tag_by_semantic_version_and_prints_the_tag_messages_since_the_pin(self):
        for name, source in self.sources():
            with self.subTest(source=name):
                path = self.consumer(at=name)
                result = self.epc(path, "update", *source)
                self.assertIn(f"updated v0.9.0 ({KIT_FIRST[:12]}) to v0.10.0 ({KIT_SECOND[:12]})", result.stdout)
                self.assertTrue(result.stdout.endswith(
                    "epc: release notes since v0.9.0; make the edits they name:\nv0.10.0:\n"
                    "  - block-one names a third bullet\n  - skill-one adds reference.md\n"), result.stdout)
                self.assertNotIn("First release", result.stdout)
                self.assertEqual(self.pin(path), ("v0.10.0", KIT_SECOND))
                self.assert_installed(path, "v0.10.0")
                self.epc(path, "doctor", *source)

    def test_update_without_a_version_on_the_newest_release_says_so_and_leaves_the_copy_unchanged(self):
        for name, source in self.sources():
            with self.subTest(source=name):
                path = self.consumer(at=name)
                self.epc(path, "update", *source, "v0.10.0")
                git("add", "-A", cwd=path)
                git("commit", "-qm", "chore: update epicycle", cwd=path)
                result = self.epc(path, "update", *source)
                self.assertEqual(result.stdout, f"epc: already on the newest release v0.10.0 ({KIT_SECOND[:12]})\n")
                self.assertEqual(git("status", "--porcelain", cwd=path), "")

    def test_update_without_a_version_from_a_pinned_commit_pins_the_newest_release_by_name(self):
        for name, source in self.sources():
            with self.subTest(source=name):
                path = self.consumer(at=name)
                self.epc(path, "update", "--from", KIT, KIT_SECOND)
                self.assertEqual(self.pin(path), (KIT_SECOND, KIT_SECOND))
                result = self.epc(path, "update", *source)
                self.assertIn(f"updated {KIT_SECOND} ({KIT_SECOND[:12]}) to v0.10.0 ({KIT_SECOND[:12]})", result.stdout)
                self.assertEqual(self.pin(path), ("v0.10.0", KIT_SECOND))
                self.assert_installed(path, "v0.10.0")

    def test_update_without_a_version_from_a_pinned_commit_prints_the_notes_of_the_releases_it_lacks(self):
        second_notes = "v0.10.0:\n  - block-one names a third bullet\n  - skill-one adds reference.md\n"
        for name, source in self.sources():
            with self.subTest(source=name, pin="v0.10.0's commit"):
                path = self.consumer(at=f"{name}-v0.10.0")
                self.epc(path, "update", "--from", KIT, KIT_SECOND)
                self.assertNotIn("release notes", self.epc(path, "update", *source).stdout)
            with self.subTest(source=name, pin="v0.9.0's commit"):
                path = self.consumer(at=f"{name}-v0.9.0")
                self.epc(path, "update", "--from", KIT, KIT_FIRST)
                result = self.epc(path, "update", *source)
                self.assertTrue(result.stdout.endswith(
                    f"epc: release notes since {KIT_FIRST[:12]}; make the edits they name:\n{second_notes}"),
                    result.stdout)

        untagged = "0" * 40
        path = self.consumer(at="release-untagged")
        self.edit_config(path, version=untagged, commit=untagged)
        result = self.epc(path, "update")
        self.assertTrue(result.stdout.endswith(
            f"epc: release notes of every release to v0.10.0, as the pin {untagged[:12]} is a commit; "
            f"make the edits they name:\nv0.9.0:\n  First release\n{second_notes}"), result.stdout)

    def test_update_without_a_version_refuses_a_consumer_with_no_valid_pin_or_a_pin_past_the_newest_release(self):
        for name, source in self.sources():
            with self.subTest(source=name, pin="none"):
                path = self.consumer(install=False, at=f"{name}-unpinned")
                result = self.epc(path, "update", *source, ok=False)
                self.assertEqual(result.stderr, "epc update: epicycle.json: version is required; epc install pins it\n"
                                                "epicycle.json: commit is required; epc install pins it\n")
                self.assertFalse((path / ".epicycle").exists())
            with self.subTest(source=name, pin="a number"):
                path = self.consumer(at=f"{name}-number")
                self.edit_config(path, version=5)
                result = self.epc(path, "update", *source, ok=False)
                self.assertEqual(result.stderr, "epc update: epicycle.json: version must be a string\n")
                self.assert_installed(path, "v0.9.0")
            with self.subTest(source=name, pin="v0.11.0"):
                path = self.consumer(at=f"{name}-past")
                self.edit_config(path, version="v0.11.0")
                result = self.epc(path, "update", *source, ok=False)
                where = KIT.resolve() if source else REMOTE
                self.assertIn(f"epicycle.json pins v0.11.0, past v0.10.0, the newest release of {where}", result.stderr)
                self.assert_installed(path, "v0.9.0")

    def test_an_explicit_version_still_pins_it(self):
        for name, source in self.sources():
            with self.subTest(source=name):
                path = self.consumer(at=name)
                self.epc(path, "update", *source, "v0.10.0")
                result = self.epc(path, "update", *source, "v0.9.0")
                self.assertIn(f"updated v0.10.0 ({KIT_SECOND[:12]}) to v0.9.0 ({KIT_FIRST[:12]})", result.stdout)
                self.assertNotIn("release notes", result.stdout)
                self.assertEqual(self.pin(path), ("v0.9.0", KIT_FIRST))
                self.assert_installed(path, "v0.9.0")
                self.epc(path, "install", *source, "v0.10.0")
                self.assertEqual(self.pin(path), ("v0.10.0", KIT_SECOND))
        path = self.consumer(at="commit")
        self.epc(path, "update", "--from", KIT, KIT_SECOND)
        self.assertEqual(self.pin(path), (KIT_SECOND, KIT_SECOND))
        self.assert_installed(path, KIT_SECOND)

    def test_a_version_without_its_v_pins_the_tag(self):
        for name, source in self.sources():
            with self.subTest(source=name):
                path = self.consumer(at=name)
                result = self.epc(path, "update", *source, "0.10.0")
                self.assertIn(f"updated v0.9.0 ({KIT_FIRST[:12]}) to v0.10.0 ({KIT_SECOND[:12]})", result.stdout)
                self.assertEqual(self.pin(path), ("v0.10.0", KIT_SECOND))

    def test_a_default_version_is_refused_by_a_source_without_a_release(self):
        kit = self.dir / "kit"
        run("git", "clone", "-q", "--no-tags", KIT, kit, cwd=self.dir)
        remote = self.dir / "remote.git"
        run("git", "clone", "-q", "--bare", "--no-tags", KIT, remote, cwd=self.dir)
        self.env["EPICYCLE_REMOTE"] = str(remote)
        for name, source, where in (("release", (), remote), ("checkout", ("--from", kit), kit.resolve())):
            with self.subTest(source=name):
                unpinned = self.consumer(install=False, at=f"{name}-unpinned")
                result = self.epc(unpinned, "install", *source, ok=False)
                self.assertIn(f"{where} has no release (vMAJOR.MINOR.PATCH tag); pass a version", result.stderr)
                self.assertFalse((unpinned / ".epicycle").exists())
                pinned = self.consumer(at=f"{name}-pinned")
                result = self.epc(pinned, "update", *source, ok=False)
                self.assertIn(f"{where} has no release (vMAJOR.MINOR.PATCH tag); pass a version", result.stderr)
                self.assertEqual(git("status", "--porcelain", cwd=pinned), "")


LABEL_COMMAND = ["gh", "label", "create", "action-needed", "--force", "--repo", "example/project",
                 "--color", "d93f0b", "--description", "An item of the user's is pending"]


class LabelTest(KitTest):
    """The action-needed label epc install creates, against a stub gh on PATH."""

    def setUp(self):
        super().setUp()
        # git and python3 alone on PATH; a test adds its gh.
        self.bin = self.dir / "bin"
        self.bin.mkdir()
        for name, target in (("git", shutil.which("git", path=ENV.get("PATH"))),
                             ("python3", os.path.realpath(sys.executable))):
            os.symlink(target, self.bin / name)
        self.env["PATH"] = str(self.bin)
        self.log = self.dir / "gh.log"

    def stub_gh(self, status, output=""):
        gh = self.bin / "gh"
        gh.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" >> "{self.log}"\necho "{output}" >&2\nexit {status}\n')
        gh.chmod(0o755)

    def assert_printed_command(self, stdout):
        """The fallback command install prints parses as the label command."""
        line = next(line for line in stdout.splitlines() if "; run " in line)
        self.assertEqual(shlex.split(line.split("; run ", 1)[1]), LABEL_COMMAND)

    def github_consumer(self):
        path = self.consumer("consumer-two", install=False)
        git("remote", "add", "origin", "https://github.com/example/project.git", cwd=path)
        return path

    def test_epc_install_creates_the_action_needed_label_through_a_stub_gh_and_names_it_without_gh(self):
        path = self.github_consumer()
        self.stub_gh(0)
        result = self.epc(path, "install", "--from", KIT, "v0.9.0")
        self.assertIn("epc: created the label action-needed on GitHub (example/project)\n", result.stdout)
        self.assertEqual(self.log.read_text().splitlines(), LABEL_COMMAND[1:])

        (self.bin / "gh").unlink()
        result = self.epc(path, "install", "--from", KIT, "v0.9.0")
        self.assertIn("epc: create the label action-needed on GitHub: gh cannot run", result.stdout)
        self.assert_printed_command(result.stdout)

    def test_epc_install_names_the_label_when_gh_fails_or_the_origin_is_on_no_known_provider(self):
        path = self.github_consumer()
        self.stub_gh(1, "HTTP 403: Resource not accessible")
        result = self.epc(path, "install", "--from", KIT, "v0.9.0")
        self.assertIn("create the label action-needed on GitHub: HTTP 403: Resource not accessible; run gh label",
                      result.stdout)
        self.assert_printed_command(result.stdout)

        git("remote", "set-url", "origin", "https://example.invalid/project.git", cwd=path)
        self.log.unlink()
        result = self.epc(path, "install", "--from", KIT, "v0.9.0")
        self.assertIn("epc: create the label action-needed on the repo's code host: its origin, "
                      "https://example.invalid/project.git, is on a host epc has no provider for", result.stdout)
        self.assertFalse(self.log.exists())

    def test_epc_install_names_the_label_for_a_checkout_without_an_origin(self):
        path = self.consumer("consumer-two", install=False)
        self.stub_gh(0)
        result = self.epc(path, "install", "--from", KIT, "v0.9.0")
        self.assertIn("epc: create the label action-needed on the repo's code host once it has an origin\n",
                      result.stdout)
        self.assertFalse(self.log.exists())

    def test_epc_update_leaves_the_label_to_install(self):
        path = self.github_consumer()
        self.epc(path, "install", "--from", KIT, "v0.9.0")
        self.stub_gh(0)
        self.epc(path, "update", "--from", KIT, "v0.10.0")
        self.assertFalse(self.log.exists())


if __name__ == "__main__":
    unittest.main()
