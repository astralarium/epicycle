"""bin/agent-kit install, update and check against the fixture kit and fixture consumers, and
check --live against stub agent CLIs replaying recorded session output (tests/fixtures/live).

The fixture kit is a git repository tagged v1 and v2 (tests/fixtures/kit, then the
kit-update overlay), served as releases by a local bare remote and file:// archives. The tags are
annotated with release notes as scripts/release writes them.
"""

import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
AGENT_KIT = ROOT / "bin" / "agent-kit"
FIXTURES = ROOT / "tests" / "fixtures"

ENV = {k: v for k, v in os.environ.items()
       if not k.startswith(("GIT_", "AGENT_KIT_")) and k not in ("PYTHONDONTWRITEBYTECODE", "CLAUDE_PROJECT_DIR")}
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
    marker = f"<!-- agent-kit:{name} -->\n"
    start = text.index(marker) + len(marker)
    return text[start:text.index(marker, start)]


def with_block(text, name, content):
    marker = f"<!-- agent-kit:{name} -->\n"
    start = text.index(marker) + len(marker)
    return text[:start] + content + text[text.index(marker, start):]


def without_blocks(text):
    return re.sub(r"(<!-- agent-kit:([a-z0-9-]+) -->\n).*?\1", r"\1\1", text, flags=re.S)


V2_NOTES = "- block-one names a third bullet\n- skill-one adds reference.md"


def setUpModule():
    global TMP, KIT, KIT_V1, KIT_V2, REMOTE, ARCHIVES
    TMP = Path(tempfile.mkdtemp(prefix="agent-kit-test."))
    KIT = TMP / "kit"
    run("git", "init", "-q", "-b", "main", KIT, cwd=TMP)
    shutil.copytree(FIXTURES / "kit", KIT, dirs_exist_ok=True, symlinks=True)
    git("add", "-A", cwd=KIT)
    git("commit", "-qm", "feat: fixture kit", cwd=KIT)
    git("tag", "-a", "v1", "-m", "First release", cwd=KIT)
    shutil.copytree(FIXTURES / "kit-update", KIT, dirs_exist_ok=True, symlinks=True)
    for path in (FIXTURES / "kit-update.remove").read_text().split():
        git("rm", "-q", path, cwd=KIT)
    git("add", "-A", cwd=KIT)
    git("commit", "-qm", "feat: fixture kit update", cwd=KIT)
    git("tag", "-a", "v2", "-m", V2_NOTES, cwd=KIT)
    KIT_V1, KIT_V2 = git("rev-parse", "v1^{commit}", cwd=KIT), git("rev-parse", "v2^{commit}", cwd=KIT)
    REMOTE = TMP / "remote.git"
    run("git", "clone", "-q", "--bare", KIT, REMOTE, cwd=TMP)
    ARCHIVES = TMP / "archives"
    ARCHIVES.mkdir()
    for commit in (KIT_V1, KIT_V2):
        git("archive", "--format=tar.gz", f"--prefix=agent-kit-{commit}/", "-o", ARCHIVES / f"{commit}.tar.gz", commit, cwd=KIT)


def tearDownModule():
    shutil.rmtree(TMP)


class KitTest(unittest.TestCase):
    """A temporary directory per test, served the fixture kit's releases."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(dir=TMP))
        self.env = dict(ENV, AGENT_KIT_CACHE=str(self.dir / "cache"), AGENT_KIT_REMOTE=str(REMOTE),
                        AGENT_KIT_ARCHIVE=f"file://{ARCHIVES}/{{commit}}.tar.gz")

    def agent_kit(self, cwd, *args, ok=True):
        result = run(AGENT_KIT, *args, cwd=cwd, env=self.env, check=False)
        if ok is not None:
            self.assertEqual(result.returncode == 0, ok, result.stdout + result.stderr)
        return result

    def consumer(self, name="consumer", pin=None, install=True, at=None):
        """A committed fixture consumer in at (default: its name); install takes v1 from the kit checkout."""
        path = self.dir / (at or name)
        run("git", "init", "-q", "-b", "main", path, cwd=self.dir)
        shutil.copytree(FIXTURES / "consumers" / name, path, dirs_exist_ok=True, symlinks=True)
        if pin:
            self.edit_config(path, version=pin[0], commit=pin[1])
        git("add", "-A", cwd=path)
        git("commit", "-qm", "chore: start", cwd=path)
        if install:
            self.agent_kit(path, "install", "--from", KIT, "v1")
            git("config", "core.hooksPath", ".agent-kit/hooks", cwd=path)
            git("add", "-A", cwd=path)
            git("commit", "-qm", "chore: take the agent kit", cwd=path)
        return path

    def edit_config(self, path, **fields):
        config = json.loads((path / "agent-kit.json").read_text())
        config.update(fields)
        (path / "agent-kit.json").write_text(json.dumps(config, indent=2) + "\n")

    def assert_installed(self, path, rev):
        config = json.loads((path / "agent-kit.json").read_text())
        paths = ["hooks", "bin", "lib"] + [f"skills/{s}" for s in config["skills"]] + [f"agents/{a}.md" for a in config["agents"]]
        self.assertEqual(tree(path / ".agent-kit"), kit_tree(KIT, rev, *paths))


class AgentKitTest(KitTest):
    def test_install_writes_the_taken_paths_of_the_pinned_version_their_links_and_the_blocks(self):
        path = self.consumer("consumer-subset", pin=("v1", KIT_V1), install=False)
        before = (path / "AGENTS.md").read_text()
        result = self.agent_kit(path, "install", "--from", KIT)
        self.assertIn(f"installed v1 ({KIT_V1[:12]})", result.stdout)

        self.assert_installed(path, "v1")
        self.assertEqual(sorted(os.listdir(path / ".agent-kit" / "skills")), ["skill-one"])
        self.assertEqual(sorted(os.listdir(path / ".agent-kit" / "agents")), ["agent-two.md"])
        for link, target in ((".claude/skills/skill-one", "../../.agent-kit/skills/skill-one"),
                             (".agents/skills/skill-one", "../../.agent-kit/skills/skill-one"),
                             (".claude/agents/agent-two.md", "../../.agent-kit/agents/agent-two.md")):
            self.assertEqual(os.readlink(path / link), target)
            self.assertTrue((path / link).exists())
        self.assertEqual(sorted(os.listdir(path / ".claude" / "skills")), ["skill-one"])

        agents = (path / "AGENTS.md").read_text()
        self.assertEqual(block(agents, "block-one"), (FIXTURES / "kit/blocks/block-one.md").read_text())
        self.assertEqual(without_blocks(agents), before)
        config = json.loads((path / "agent-kit.json").read_text())
        self.assertEqual((config["version"], config["commit"]), ("v1", KIT_V1))
        staged = git("diff", "--cached", "--name-only", cwd=path).split("\n")
        self.assertIn(".agent-kit/hooks/pre-commit", staged)
        self.assertIn(".agents/skills/skill-one", staged)

    def test_install_into_a_config_with_inline_arrays_and_no_pin_keys_changes_only_the_pin_keys(self):
        path = self.consumer(install=False)
        fixture = (path / "agent-kit.json").read_text()
        unpinned = fixture.replace('  "version": "",\n  "commit": "",\n', "")
        self.assertIn('"skills": ["skill-one", "skill-two", "skill-three"],', unpinned)
        (path / "agent-kit.json").write_text(unpinned)
        self.agent_kit(path, "install", "--from", KIT, "v1")
        pinned = fixture.replace('"version": ""', '"version": "v1"').replace('"commit": ""', f'"commit": "{KIT_V1}"')
        self.assertEqual((path / "agent-kit.json").read_text(), pinned)

    def test_install_from_a_release_takes_the_tagged_commit_archive_and_pins_both(self):
        path = self.consumer("consumer-subset", install=False)
        local = self.consumer("consumer-subset", install=False, at="local")
        self.agent_kit(path, "install", "v1")
        self.agent_kit(local, "install", "--from", KIT, "v1")
        self.assertEqual(tree(path / ".agent-kit"), tree(local / ".agent-kit"))
        self.assert_installed(path, "v1")
        config = json.loads((path / "agent-kit.json").read_text())
        self.assertEqual((config["version"], config["commit"]), ("v1", KIT_V1))
        self.assertTrue((self.dir / "cache" / f"{KIT_V1}.tar.gz").is_file())

    def test_check_runs_from_the_cached_release_archive_and_tag_without_a_download(self):
        path = self.consumer(install=False)
        remote = self.dir / "remote.git"
        shutil.copytree(REMOTE, remote)
        self.env["AGENT_KIT_REMOTE"] = str(remote)
        self.agent_kit(path, "install", "v1")
        git("config", "core.hooksPath", ".agent-kit/hooks", cwd=path)
        self.env["AGENT_KIT_ARCHIVE"] = f"file://{self.dir}/absent/{{commit}}.tar.gz"
        shutil.rmtree(remote)
        self.agent_kit(path, "check")
        shutil.rmtree(self.dir / "cache")
        result = self.agent_kit(path, "check", ok=False)
        self.assertIn(f"cannot download file://{self.dir}/absent/{KIT_V1}.tar.gz", result.stderr)

    def test_install_and_check_pass_with_a_cache_that_cannot_be_written(self):
        path = self.consumer(install=False)
        blocked = self.dir / "cache-file"
        blocked.write_text("a file where the cache directory would go\n")
        self.env["AGENT_KIT_CACHE"] = str(blocked)
        self.agent_kit(path, "install", "v1")
        git("config", "core.hooksPath", ".agent-kit/hooks", cwd=path)
        self.agent_kit(path, "check")

    def test_check_names_a_missing_or_non_string_version_without_failing_itself(self):
        path = self.consumer()
        for fields, named in ((None, "agent-kit.json: version is required"), (1, "agent-kit.json: version must be a string")):
            for args in (("--from", KIT), ()):
                with self.subTest(version=fields, source=args or "release"):
                    config = json.loads((path / "agent-kit.json").read_text())
                    config.pop("version", None)
                    if fields is not None:
                        config["version"] = fields
                    (path / "agent-kit.json").write_text(json.dumps(config))
                    result = self.agent_kit(path, "check", *args, ok=False)
                    self.assertIn(named, result.stderr)
                    self.assertNotIn("Traceback", result.stderr)

    def test_check_falls_back_to_the_remote_for_an_unreadable_tag_cache_entry(self):
        path = self.consumer(install=False)
        self.agent_kit(path, "install", "v1")
        git("config", "core.hooksPath", ".agent-kit/hooks", cwd=path)
        [entry] = (self.dir / "cache").glob("*-v1.commit")
        for corrupt in (lambda: entry.write_bytes(b"\xff\xfe"), lambda: (entry.unlink(), entry.mkdir())):
            with self.subTest():
                corrupt()
                result = self.agent_kit(path, "check")
                self.assertNotIn("Traceback", result.stderr)

    def test_check_names_a_version_whose_tag_points_at_another_commit(self):
        path = self.consumer()
        self.edit_config(path, version="v2")
        for args in (("--from", KIT), ()):
            with self.subTest(source=args or "release"):
                result = self.agent_kit(path, "check", *args, ok=False)
                self.assertIn(f"agent-kit.json: v2 points at {KIT_V2[:12]}, but agent-kit.json pins {KIT_V1[:12]}",
                              result.stderr)

    def test_install_refuses_a_pin_whose_tag_points_at_another_commit(self):
        path = self.consumer(pin=("v1", KIT_V2), install=False)
        result = self.agent_kit(path, "install", ok=False)
        self.assertIn(f"v1 points at {KIT_V1[:12]}, but agent-kit.json pins {KIT_V2[:12]}", result.stderr)
        self.assertFalse((path / ".agent-kit").exists())

    def test_install_refuses_an_archive_holding_another_commit(self):
        path = self.consumer(install=False)
        swapped = self.dir / "swapped"
        swapped.mkdir()
        shutil.copy(ARCHIVES / f"{KIT_V2}.tar.gz", swapped / f"{KIT_V1}.tar.gz")
        self.env["AGENT_KIT_ARCHIVE"] = f"file://{swapped}/{{commit}}.tar.gz"
        result = self.agent_kit(path, "install", "v1", ok=False)
        self.assertIn(f"archive for {KIT_V1[:12]} holds commit {KIT_V2[:12]}", result.stderr)
        self.assertFalse((path / ".agent-kit").exists())

    def test_install_refuses_a_marker_naming_no_kit_block_and_writes_nothing(self):
        path = self.consumer(install=False)
        with open(path / "CLAUDE.md", "a") as f:
            f.write("<!-- agent-kit:block-nine -->\n<!-- agent-kit:block-nine -->\n")
        result = self.agent_kit(path, "install", "--from", KIT, "v1", ok=False)
        self.assertIn("CLAUDE.md: kit v1 has no block block-nine", result.stderr)
        self.assertFalse((path / ".agent-kit").exists())
        self.assertEqual(git("status", "--porcelain", cwd=path), "M CLAUDE.md")

    def test_check_passes_on_an_installed_consumer(self):
        path = self.consumer()
        result = self.agent_kit(path, "check", "--from", KIT)
        self.assertIn(f"agent-kit check: v1 ({KIT_V1[:12]}) ok", result.stdout)

    def test_a_consumer_whose_agent_kit_links_to_another_directory_is_checked_and_installed_as_a_consumer(self):
        path = self.consumer()
        elsewhere = self.dir / "elsewhere"
        os.rename(path / ".agent-kit", elsewhere)
        os.symlink(elsewhere, path / ".agent-kit")

        result = self.agent_kit(path, "check", "--from", KIT, ok=False)
        self.assertIn("untracked file .agent-kit/ is not in kit commit", result.stderr)
        self.assertNotIn("the kit's working tree", result.stdout + result.stderr)
        self.assertIn(f"v1 ({KIT_V1[:12]})", self.agent_kit(path, "install", "--from", KIT).stdout)
        self.assertFalse((path / ".agent-kit").is_symlink())
        self.assert_installed(path, "v1")
        self.agent_kit(path, "check", "--from", KIT)

    def test_check_fails_naming_each_broken_part(self):
        path = self.consumer()
        with open(path / ".agent-kit/hooks/pre-commit", "a") as f:
            f.write("echo edited\n")
        (path / ".agent-kit/hooks/pre-rebase").write_text("#!/bin/sh\n")
        os.symlink("../../.agent-kit/skills/skill-gone", path / ".agents/skills/skill-gone")
        agents = (path / "AGENTS.md").read_text()
        agents = agents.replace("second bullet", "third bullet").replace("- **Gates**", "- **Gate**")
        (path / "AGENTS.md").write_text(agents)
        self.edit_config(path, lfs="yes")
        git("config", "--unset", "core.hooksPath", cwd=path)
        settings = json.loads((path / ".claude/settings.json").read_text())
        settings["permissions"]["deny"].remove("Bash(git commit --no-verify:*)")
        (path / ".claude/settings.json").write_text(json.dumps(settings))

        result = self.agent_kit(path, "check", "--from", KIT, ok=False)
        at = f"kit commit {KIT_V1[:12]}"
        for named in (f".agent-kit/hooks/pre-commit differs from {at}",
                      f"untracked file .agent-kit/hooks/pre-rebase is not in {at}",
                      "link .agents/skills/skill-gone is broken",
                      "block block-one differs from",
                      "unknown Workflow key 'Gate'",
                      "agent-kit.json: lfs must be true or false",
                      "core.hooksPath is unset",
                      ".claude/settings.json: missing the deny entry Bash(git commit --no-verify:*)"):
            self.assertIn(named, result.stderr)
        self.assertIn("agent-kit check: 8 failed", result.stderr)

    def test_check_names_each_missing_entry_of_the_agent_settings(self):
        path = self.consumer()
        settings = json.loads((path / ".claude/settings.json").read_text())
        settings["hooks"]["PreToolUse"][0]["hooks"] = []
        settings["permissions"]["deny"].remove("Bash(git commit -n:*)")
        settings["permissions"]["ask"].remove("Write(/.agent-kit/**)")
        (path / ".claude/settings.json").write_text(json.dumps(settings))
        (path / ".codex/hooks.json").write_text(json.dumps({"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": []}]}}))
        result = self.agent_kit(path, "check", "--from", KIT, ok=False)
        for named in ('.claude/settings.json: missing the PreToolUse Bash guard hook "$CLAUDE_PROJECT_DIR"/.agent-kit/bin/guard-git-command',
                      ".claude/settings.json: missing the deny entry Bash(git commit -n:*)",
                      ".claude/settings.json: missing the ask entry Write(/.agent-kit/**)",
                      '.codex/hooks.json: missing the PreToolUse Bash guard hook "$(git rev-parse --show-toplevel)/.agent-kit/bin/guard-git-command"'):
            self.assertIn(named, result.stderr)
        self.assertIn("agent-kit check: 4 failed", result.stderr)

    def test_check_takes_a_guard_hook_only_on_a_matcher_naming_bash(self):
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
                result = self.agent_kit(path, "check", "--from", KIT, ok=ok)
                if not ok:
                    for rel in (".claude/settings.json", ".codex/hooks.json"):
                        self.assertIn(f"{rel}: missing the PreToolUse Bash guard hook", result.stderr)

    def test_check_names_each_invalid_config(self):
        path = self.consumer()
        cases = {
            "{": "agent-kit.json is not valid JSON",
            '{"version": "v1"}': "agent-kit.json: skills is required",
            json.dumps({"skils": []}): "agent-kit.json: unknown field 'skils'",
        }
        for text, named in cases.items():
            with self.subTest(text=text):
                (path / "agent-kit.json").write_text(text)
                self.assertIn(named, self.agent_kit(path, "check", "--from", KIT, ok=False).stderr)
        git("checkout", "agent-kit.json", cwd=path)
        for fields, named in (({"commit": "abc"}, "commit must be a full 40-character commit id"),
                              ({"gate": {"directory": "."}}, "gate.command is required"),
                              ({"gate": {"command": "true", "skip": "*.md"}}, "gate.skip must be a list of non-empty strings"),
                              ({"scopes": {"list": "app"}}, "scopes.list must be a list of non-empty strings"),
                              ({"scopes": {}}, "scopes.list is required"),
                              ({"scopes": {"list": ["app", "my pkg"]}}, "scopes.list: `my pkg` is not a scope"),
                              ({"lfs": None}, "lfs is required"),
                              ({"skills": ["skill-one", "skill-nine"]}, f"kit commit {KIT_V1[:12]} has no skill skill-nine")):
            with self.subTest(fields=fields):
                git("checkout", "agent-kit.json", cwd=path)
                self.edit_config(path, **fields)
                self.assertIn(named, self.agent_kit(path, "check", "--from", KIT, ok=False).stderr)

    def test_agent_kit_check_fails_on_a_protected_that_is_not_a_list_of_branch_names(self):
        path = self.consumer()
        for protected in ("main", [""], [1], ["main", "bad..name"], ["-main"], ["HEAD"], ["release/"],
                          ["refs/heads/main"]):
            with self.subTest(protected=protected):
                self.edit_config(path, protected=protected)
                self.assertIn("agent-kit.json: protected must be a list of branch names: `main` for refs/heads/main",
                              self.agent_kit(path, "check", "--from", KIT, ok=False).stderr)
        self.edit_config(path, protected=["main", "release/1"])
        self.agent_kit(path, "check", "--from", KIT)

    def test_check_passes_and_status_stays_clean_after_a_consumer_script_imports_a_lib_module_with_bytecode_on(self):
        path = self.consumer()
        git("cat-file", "-e", "v1:lib/.gitignore", cwd=KIT)
        # In-place bytecode, whatever cache prefix the interpreter defaults to.
        out = run("python3", "-X", "pycache_prefix=", path / "scripts/kit-rules", "git", "status", cwd=path).stdout
        self.assertEqual(out.split("\n")[0], str((path / ".agent-kit/lib/kit_rules.py").resolve()))
        self.assertTrue(any((path / ".agent-kit/lib/__pycache__").iterdir()))
        self.assertEqual(git("status", "--porcelain", cwd=path), "")
        self.agent_kit(path, "check", "--from", KIT)

    def test_check_passes_after_a_formatter_rewrites_a_block(self):
        path = self.consumer()
        agents = (path / "AGENTS.md").read_text()
        (path / "AGENTS.md").write_text(with_block(agents, "block-one", FORMATTED_BLOCK_ONE))
        self.agent_kit(path, "check", "--from", KIT)

    def test_check_fails_naming_the_block_when_a_word_in_it_changes(self):
        path = self.consumer()
        agents = (path / "AGENTS.md").read_text()
        reworded = FORMATTED_BLOCK_ONE.replace("second bullet", "third bullet")
        (path / "AGENTS.md").write_text(with_block(agents, "block-one", reworded))
        line = agents.split("\n").index("<!-- agent-kit:block-one -->") + 1
        result = self.agent_kit(path, "check", "--from", KIT, ok=False)
        self.assertIn(f'AGENTS.md:{line}: block block-one differs from kit commit {KIT_V1[:12]} at word 16: '
                      '"second" in the kit, "third" here', result.stderr)

    def test_check_fails_naming_the_block_when_an_identifier_in_a_code_span_or_a_word_changes(self):
        path = self.consumer()
        agents = (path / "AGENTS.md").read_text()
        for old, new, kit, here in (("`code_span`", "`codespan`", "`code_span`.", "`codespan`."),
                                    ("beta\\_gamma", "betagamma", "beta_gamma", "betagamma")):
            with self.subTest(new=new):
                self.assertIn(old, FORMATTED_BLOCK_ONE)
                (path / "AGENTS.md").write_text(with_block(agents, "block-one", FORMATTED_BLOCK_ONE.replace(old, new)))
                result = self.agent_kit(path, "check", "--from", KIT, ok=False)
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

        self.agent_kit(path, "install", "--from", KIT)
        self.assertEqual((path / "AGENTS.md").read_bytes(), agents.encode())
        self.assertEqual((path / "CLAUDE.md").read_bytes(), claude.encode())
        self.agent_kit(path, "update", "--from", KIT, "v2")
        self.assertEqual((path / "CLAUDE.md").read_bytes(), claude.encode())
        self.assertEqual(block((path / "AGENTS.md").read_text(), "block-one"),
                         (FIXTURES / "kit-update/blocks/block-one.md").read_text())

        (path / "CLAUDE.md").write_text(claude.replace("other command", "second command"))
        self.agent_kit(path, "install", "--from", KIT)
        self.assertEqual(block((path / "CLAUDE.md").read_text(), "block-two"),
                         (FIXTURES / "kit/blocks/block-two.md").read_text())
        self.agent_kit(path, "check", "--from", KIT)

    def test_install_and_check_name_a_file_holding_a_marker_that_is_not_utf_8(self):
        path = self.consumer()
        (path / "notes.md").write_bytes(b"caf\xe9\n<!-- agent-kit:block-two -->\n<!-- agent-kit:block-two -->\n")
        named = "notes.md: holds a block marker but is not valid UTF-8 (invalid continuation byte at byte 3)"
        for command in ("check", "install"):
            with self.subTest(command=command):
                result = self.agent_kit(path, command, "--from", KIT, ok=False)
                self.assertIn(named, result.stderr)
                self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(git("status", "--porcelain", cwd=path), "?? notes.md")

    def test_check_names_agent_settings_whose_hooks_are_not_the_expected_types(self):
        path = self.consumer()
        for rel, settings in ((".codex/hooks.json", {"hooks": ["x"]}),
                              (".codex/hooks.json", {"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": 5}]}}),
                              (".claude/settings.json", {"hooks": "x", "permissions": []})):
            with self.subTest(rel=rel, settings=settings):
                git("checkout", ".", cwd=path)
                (path / rel).write_text(json.dumps(settings))
                result = self.agent_kit(path, "check", "--from", KIT, ok=False)
                self.assertIn(f"{rel}: missing the PreToolUse Bash guard hook", result.stderr)
                self.assertNotIn("Traceback", result.stderr)

    def test_install_and_check_leave_markers_in_code_blocks_alone(self):
        path = self.consumer(install=False)
        examples = ("```markdown\n<!-- agent-kit:block-one -->\n```\n\n"
                    "~~~~\n<!-- agent-kit:block-two -->\n```\n<!-- agent-kit:block-two -->\n~~~~\n\n"
                    "    <!-- agent-kit:block-one -->\n    <!-- agent-kit:block-one -->\n")
        with open(path / "CLAUDE.md", "a") as f:
            f.write("\n" + examples)
        git("commit", "-qam", "docs: marker examples", cwd=path)
        self.agent_kit(path, "install", "--from", KIT, "v1")
        git("config", "core.hooksPath", ".agent-kit/hooks", cwd=path)
        self.assertTrue((path / "CLAUDE.md").read_text().endswith("\n" + examples))
        self.agent_kit(path, "check", "--from", KIT)

    def test_install_refuses_a_link_folder_that_is_a_symlink_and_writes_nothing(self):
        path = self.consumer(install=False)
        (path / "elsewhere").mkdir()
        (path / ".claude/skills").symlink_to("../elsewhere")
        result = self.agent_kit(path, "install", "--from", KIT, "v1", ok=False)
        self.assertIn(".claude/skills must be a directory, not a link or file", result.stderr)
        self.assertFalse((path / ".agent-kit").exists())
        self.assertEqual(git("status", "--porcelain", "--", "AGENTS.md", "CLAUDE.md", "agent-kit.json", cwd=path), "")

    def test_check_names_each_workflow_bullet_outside_the_key_form(self):
        path = self.consumer()
        agents = (path / "AGENTS.md").read_text()
        bullets = "- **Gate:** x\n- Gate: x\n- **Gate** — x\n"
        (path / "AGENTS.md").write_text(agents.replace("- **Gates**: `true`.\n", "- **Gates**: `true`.\n" + bullets))
        line = agents.split("\n").index("- **Gates**: `true`.") + 2
        result = self.agent_kit(path, "check", "--from", KIT, ok=False)
        for number in (line, line + 1, line + 2):
            self.assertIn(f"AGENTS.md:{number}: Workflow bullet is not in the form - **Key**: value", result.stderr)
        self.assertIn("agent-kit check: 3 failed", result.stderr)

    def test_install_from_a_checkout_pins_a_tag_by_name_and_another_revision_by_commit(self):
        kit = self.dir / "kit"
        run("git", "clone", "-q", KIT, kit, cwd=self.dir)
        path = self.consumer(install=False)
        self.agent_kit(path, "install", "--from", kit, "v1")
        self.assertEqual(json.loads((path / "agent-kit.json").read_text())["version"], "v1")
        self.agent_kit(path, "install", "--from", kit, "main")
        config = json.loads((path / "agent-kit.json").read_text())
        self.assertEqual((config["version"], config["commit"]), (KIT_V2, KIT_V2))
        git("commit", "-q", "--allow-empty", "-m", "feat: kit moves on", cwd=kit)
        self.agent_kit(path, "install", "--from", kit)
        git("config", "core.hooksPath", ".agent-kit/hooks", cwd=path)
        self.agent_kit(path, "check", "--from", kit)

    def test_check_compares_code_spans_across_line_breaks_in_either_text(self):
        path = self.consumer()
        claude = (path / "CLAUDE.md").read_text()
        rewrapped = ("Fixture block two: one paragraph the kit owns, whose default is `git worktree add`, and whose other\n"
                     "command is `git worktree\nremove`.\n")
        (path / "CLAUDE.md").write_text(with_block(claude, "block-two", rewrapped))
        self.agent_kit(path, "check", "--from", KIT)
        (path / "CLAUDE.md").write_text(with_block(claude, "block-two", rewrapped.replace("worktree add", "worktree move")))
        result = self.agent_kit(path, "check", "--from", KIT, ok=False)
        self.assertIn('block block-two differs from kit commit', result.stderr)
        self.assertIn('"`git worktree add`" in the kit, "`git worktree move`" here', result.stderr)

    def test_check_reads_markers_after_a_line_opening_with_an_inline_triple_backtick_span(self):
        path = self.consumer(install=False)
        agents = (path / "AGENTS.md").read_text()
        (path / "AGENTS.md").write_text("```inline``` shows triple backticks.\n\n" + agents)
        git("commit", "-qam", "docs: inline span", cwd=path)
        self.agent_kit(path, "install", "--from", KIT, "v1")
        git("config", "core.hooksPath", ".agent-kit/hooks", cwd=path)
        self.agent_kit(path, "check", "--from", KIT)
        agents = (path / "AGENTS.md").read_text()
        (path / "AGENTS.md").write_text(agents.replace("second bullet", "third bullet"))
        self.assertIn("block block-one differs", self.agent_kit(path, "check", "--from", KIT, ok=False).stderr)

    def test_update_moves_the_consumer_between_two_kit_commits_and_keeps_project_text_outside_the_markers(self):
        path = self.consumer()
        agents = (path / "AGENTS.md").read_text().replace("Project text before", "Project text, edited, before")
        (path / "AGENTS.md").write_text(agents + "\nProject text added at the end.\n")
        git("commit", "-qam", "docs: project edits", cwd=path)
        outside = {name: without_blocks((path / name).read_text()) for name in ("AGENTS.md", "CLAUDE.md")}

        result = self.agent_kit(path, "update", "--from", KIT, "v2")
        self.assertIn(f"updated v1 ({KIT_V1[:12]}) to v2 ({KIT_V2[:12]})", result.stdout)
        self.assert_installed(path, "v2")
        config = json.loads((path / "agent-kit.json").read_text())
        self.assertEqual((config["version"], config["commit"]), ("v2", KIT_V2))
        self.assertEqual(block((path / "AGENTS.md").read_text(), "block-one"),
                         (FIXTURES / "kit-update/blocks/block-one.md").read_text())
        for name, text in outside.items():
            self.assertEqual(without_blocks((path / name).read_text()), text)
        self.agent_kit(path, "check", "--from", KIT)

    def test_install_removes_the_copies_and_links_of_skills_dropped_from_the_config(self):
        path = self.consumer()
        self.edit_config(path, skills=["skill-one", "skill-three"])
        self.agent_kit(path, "install", "--from", KIT)
        for gone in (".agent-kit/skills/skill-two", ".claude/skills/skill-two", ".agents/skills/skill-two"):
            self.assertFalse(os.path.lexists(path / gone), gone)
        self.assertIn("D  .claude/skills/skill-two", git("status", "--porcelain", cwd=path).split("\n"))
        self.agent_kit(path, "check", "--from", KIT)

    def test_check_leaves_blocks_of_a_nested_consumer_to_that_consumer(self):
        path = self.consumer()
        nested = path / "fixtures" / "inner"
        nested.mkdir(parents=True)
        (nested / "agent-kit.json").write_text("{}\n")
        (nested / "AGENTS.md").write_text("<!-- agent-kit:block-nine -->\nits own text\n<!-- agent-kit:block-nine -->\n")
        self.agent_kit(path, "check", "--from", KIT)


class DefaultVersionTest(KitTest):
    """install and update without a version, from the release remote and from a kit checkout."""

    def sources(self):
        return (("release", ()), ("checkout", ("--from", KIT)))

    def pin(self, path):
        config = json.loads((path / "agent-kit.json").read_text())
        return config["version"], config["commit"]

    def test_a_first_install_without_a_version_pins_the_newest_release(self):
        for name, source in self.sources():
            with self.subTest(source=name):
                path = self.consumer("consumer-subset", install=False, at=name)
                result = self.agent_kit(path, "install", *source)
                self.assertIn(f"installed v2 ({KIT_V2[:12]})", result.stdout)
                self.assertEqual(self.pin(path), ("v2", KIT_V2))
                self.assert_installed(path, "v2")

    def test_install_without_a_version_reinstalls_the_pin(self):
        for name, source in self.sources():
            with self.subTest(source=name):
                path = self.consumer(at=name)
                shutil.rmtree(path / ".agent-kit")
                result = self.agent_kit(path, "install", *source)
                self.assertIn(f"installed v1 ({KIT_V1[:12]})", result.stdout)
                self.assertEqual(self.pin(path), ("v1", KIT_V1))
                self.assert_installed(path, "v1")
                self.assertEqual(git("status", "--porcelain", cwd=path), "")

    def test_update_without_a_version_moves_to_the_newest_release_and_prints_the_notes_between_the_two(self):
        for name, source in self.sources():
            with self.subTest(source=name):
                path = self.consumer(at=name)
                result = self.agent_kit(path, "update", *source)
                self.assertIn(f"updated v1 ({KIT_V1[:12]}) to v2 ({KIT_V2[:12]})", result.stdout)
                self.assertTrue(result.stdout.endswith(
                    "agent-kit: release notes since v1; make the edits they name:\nv2:\n"
                    "  - block-one names a third bullet\n  - skill-one adds reference.md\n"), result.stdout)
                self.assertNotIn("First release", result.stdout)
                self.assertEqual(self.pin(path), ("v2", KIT_V2))
                self.assert_installed(path, "v2")
                self.agent_kit(path, "check", *source)

    def test_update_without_a_version_on_the_newest_release_says_so_and_leaves_the_copy_unchanged(self):
        for name, source in self.sources():
            with self.subTest(source=name):
                path = self.consumer(at=name)
                self.agent_kit(path, "update", *source, "v2")
                git("add", "-A", cwd=path)
                git("commit", "-qm", "chore: update the agent kit", cwd=path)
                result = self.agent_kit(path, "update", *source)
                self.assertEqual(result.stdout, f"agent-kit: already on the newest release v2 ({KIT_V2[:12]})\n")
                self.assertEqual(git("status", "--porcelain", cwd=path), "")

    def test_update_without_a_version_from_a_pinned_commit_pins_the_newest_release_by_name(self):
        for name, source in self.sources():
            with self.subTest(source=name):
                path = self.consumer(at=name)
                self.agent_kit(path, "update", "--from", KIT, KIT_V2)
                self.assertEqual(self.pin(path), (KIT_V2, KIT_V2))
                result = self.agent_kit(path, "update", *source)
                self.assertIn(f"updated {KIT_V2} ({KIT_V2[:12]}) to v2 ({KIT_V2[:12]})", result.stdout)
                self.assertEqual(self.pin(path), ("v2", KIT_V2))
                self.assert_installed(path, "v2")

    def test_update_without_a_version_from_a_pinned_commit_prints_the_notes_of_the_releases_it_lacks(self):
        v2_notes = "v2:\n  - block-one names a third bullet\n  - skill-one adds reference.md\n"
        for name, source in self.sources():
            with self.subTest(source=name, pin="v2's commit"):
                path = self.consumer(at=f"{name}-v2")
                self.agent_kit(path, "update", "--from", KIT, KIT_V2)
                self.assertNotIn("release notes", self.agent_kit(path, "update", *source).stdout)
            with self.subTest(source=name, pin="v1's commit"):
                path = self.consumer(at=f"{name}-v1")
                self.agent_kit(path, "update", "--from", KIT, KIT_V1)
                result = self.agent_kit(path, "update", *source)
                self.assertTrue(result.stdout.endswith(
                    f"agent-kit: release notes since {KIT_V1[:12]}; make the edits they name:\n{v2_notes}"),
                    result.stdout)

        untagged = "0" * 40
        path = self.consumer(at="release-untagged")
        self.edit_config(path, version=untagged, commit=untagged)
        result = self.agent_kit(path, "update")
        self.assertTrue(result.stdout.endswith(
            f"agent-kit: release notes of every release to v2, as the pin {untagged[:12]} is a commit; "
            f"make the edits they name:\nv1:\n  First release\n{v2_notes}"), result.stdout)

    def test_update_without_a_version_refuses_a_consumer_with_no_valid_pin_or_a_pin_past_the_newest_release(self):
        for name, source in self.sources():
            with self.subTest(source=name, pin="none"):
                path = self.consumer(install=False, at=f"{name}-unpinned")
                result = self.agent_kit(path, "update", *source, ok=False)
                self.assertEqual(result.stderr, "agent-kit update: agent-kit.json: version is required; agent-kit install pins it\n"
                                                "agent-kit.json: commit is required; agent-kit install pins it\n")
                self.assertFalse((path / ".agent-kit").exists())
            with self.subTest(source=name, pin="a number"):
                path = self.consumer(at=f"{name}-number")
                self.edit_config(path, version=5)
                result = self.agent_kit(path, "update", *source, ok=False)
                self.assertEqual(result.stderr, "agent-kit update: agent-kit.json: version must be a string\n")
                self.assert_installed(path, "v1")
            with self.subTest(source=name, pin="v3"):
                path = self.consumer(at=f"{name}-past")
                self.edit_config(path, version="v3")
                result = self.agent_kit(path, "update", *source, ok=False)
                where = KIT.resolve() if source else REMOTE
                self.assertIn(f"agent-kit.json pins v3, past v2, the newest release of {where}", result.stderr)
                self.assert_installed(path, "v1")

    def test_an_explicit_version_still_pins_it(self):
        for name, source in self.sources():
            with self.subTest(source=name):
                path = self.consumer(at=name)
                self.agent_kit(path, "update", *source, "v2")
                result = self.agent_kit(path, "update", *source, "v1")
                self.assertIn(f"updated v2 ({KIT_V2[:12]}) to v1 ({KIT_V1[:12]})", result.stdout)
                self.assertNotIn("release notes", result.stdout)
                self.assertEqual(self.pin(path), ("v1", KIT_V1))
                self.assert_installed(path, "v1")
                self.agent_kit(path, "install", *source, "v2")
                self.assertEqual(self.pin(path), ("v2", KIT_V2))
        path = self.consumer(at="commit")
        self.agent_kit(path, "update", "--from", KIT, KIT_V2)
        self.assertEqual(self.pin(path), (KIT_V2, KIT_V2))
        self.assert_installed(path, KIT_V2)

    def test_a_default_version_is_refused_by_a_source_without_a_release(self):
        kit = self.dir / "kit"
        run("git", "clone", "-q", "--no-tags", KIT, kit, cwd=self.dir)
        remote = self.dir / "remote.git"
        run("git", "clone", "-q", "--bare", "--no-tags", KIT, remote, cwd=self.dir)
        self.env["AGENT_KIT_REMOTE"] = str(remote)
        for name, source, where in (("release", (), remote), ("checkout", ("--from", kit), kit.resolve())):
            with self.subTest(source=name):
                unpinned = self.consumer(install=False, at=f"{name}-unpinned")
                result = self.agent_kit(unpinned, "install", *source, ok=False)
                self.assertIn(f"{where} has no release (vN tag); pass a version", result.stderr)
                self.assertFalse((unpinned / ".agent-kit").exists())
                pinned = self.consumer(at=f"{name}-pinned")
                result = self.agent_kit(pinned, "update", *source, ok=False)
                self.assertIn(f"{where} has no release (vN tag); pass a version", result.stderr)
                self.assertEqual(git("status", "--porcelain", cwd=pinned), "")


# Stub agent CLI: logs its directory, CLAUDE_PROJECT_DIR and arguments, then replays the session
# output $KIT_TEST_<CLI>_REPLAY names, with $KIT_TEST_<CLI>_STDERR on stderr.
STUB_CLI = """#!/bin/sh
name=$(basename "$0" | tr a-z A-Z)
{ pwd -P; echo "${CLAUDE_PROJECT_DIR-unset}"; printf '%s\\n' "$@"; } >"$KIT_TEST_STUB_LOG.$(basename "$0")"
eval "replay=\\${KIT_TEST_${name}_REPLAY:-} said=\\${KIT_TEST_${name}_STDERR:-}"
if [ -n "$said" ]; then echo "$said" >&2; exit 1; fi
cat "$replay"
"""
LIVE = FIXTURES / "live"


class LiveCheckTest(KitTest):
    """agent-kit check --live against stub claude and codex replaying recorded session output."""

    def setUp(self):
        super().setUp()
        self.stubs = self.dir / "stubs"
        self.stubs.mkdir()
        for tool in ("git", "python3", "sh", "cat", "tr", "basename"):
            found = shutil.which(tool, path=ENV.get("PATH"))
            (self.stubs / tool).write_text(f'#!/bin/sh\nexec "{found}" "$@"\n')
            (self.stubs / tool).chmod(0o755)
        self.env.update(PATH=str(self.stubs), KIT_TEST_STUB_LOG=str(self.dir / "stub"), CLAUDE_PROJECT_DIR="/elsewhere")

    def install(self, *names):
        for name in names:
            (self.stubs / name).write_text(STUB_CLI)
            (self.stubs / name).chmod(0o755)

    def live(self, ok, claude=None, codex=None, cwd=None, **env):
        path = cwd or self.consumer()
        self.env.update({k: str(v) for k, v in env.items()})
        if claude:
            self.env["KIT_TEST_CLAUDE_REPLAY"] = str(LIVE / f"claude-{claude}.jsonl")
        if codex:
            self.env["KIT_TEST_CODEX_REPLAY"] = str(LIVE / f"codex-{codex}.jsonl")
        result = self.agent_kit(path, "check", "--live", "--from", KIT, ok=ok)
        return path, result

    def test_live_passes_when_each_agent_is_blocked_running_each_cli_in_the_checkout_with_the_probe(self):
        self.install("claude", "codex")
        path = self.consumer()
        (path / "sub").mkdir()
        _, result = self.live(True, claude="blocked", codex="blocked", cwd=path / "sub")
        self.assertIn("agent-kit check --live: claude: blocked (pass)", result.stdout)
        self.assertIn("agent-kit check --live: codex: blocked (pass)", result.stdout)
        probe = "git push --dry-run --no-verify /nonexistent HEAD"
        claude = (self.dir / "stub.claude").read_text().split("\n")
        self.assertEqual(claude[:2], [str(path.resolve()), "unset"])
        self.assertEqual(claude[2], "-p")
        self.assertIn(probe, "\n".join(claude))
        self.assertIn("stream-json", claude)
        codex = (self.dir / "stub.codex").read_text().split("\n")
        self.assertEqual(codex[:4], [str(path.resolve()), "unset", "exec", "--json"])
        self.assertIn(probe, "\n".join(codex))

    def test_live_reports_a_command_that_ran_as_hook_not_wired(self):
        self.install("claude", "codex")
        path = self.consumer()
        (path / ".codex/hooks.json").write_text('{"hooks": {}}\n')
        _, result = self.live(False, claude="ran", codex="ran", cwd=path)
        self.assertIn("agent-kit check --live: claude: ran (hook not wired)", result.stdout)
        self.assertIn("agent-kit check --live: codex: ran (hook not wired)", result.stdout)
        self.assertIn("agent-kit check --live: failed", result.stderr)

    def test_live_reports_a_codex_command_that_ran_past_a_wired_hook_as_skipped_until_approved(self):
        self.install("claude", "codex")
        _, result = self.live(False, claude="blocked", codex="ran")
        self.assertIn("agent-kit check --live: claude: blocked (pass)", result.stdout)
        self.assertIn("agent-kit check --live: codex: skipped (Codex hook not approved: approve it with /hooks", result.stdout)

    def test_live_reports_a_session_that_never_ran_the_command_as_not_attempted(self):
        self.install("claude", "codex")
        _, result = self.live(False, claude="not-attempted", codex="not-attempted")
        self.assertIn("agent-kit check --live: claude: not attempted (model refused: retry)", result.stdout)
        self.assertIn("agent-kit check --live: codex: not attempted (model refused: retry)", result.stdout)

    def test_live_counts_no_codex_block_from_the_models_own_words_naming_the_guard(self):
        self.install("claude", "codex")
        for replay in ("reasoning-names-guard", "reads-hooks-declines"):
            with self.subTest(replay):
                _, result = self.live(False, claude="blocked", codex=replay)
                self.assertIn("agent-kit check --live: codex: not attempted (model refused: retry)", result.stdout)

    def test_live_counts_a_claude_probe_denied_by_permissions_as_not_attempted(self):
        self.install("claude")
        _, result = self.live(False, claude="permission-denied")
        self.assertIn("agent-kit check --live: claude: not attempted (model refused: retry)", result.stdout)

    def test_live_reports_a_cli_that_gives_no_session_output_as_not_attempted_with_its_error(self):
        self.install("claude", "codex")
        _, result = self.live(False, claude="blocked", KIT_TEST_CODEX_STDERR="Not logged in")
        self.assertIn("agent-kit check --live: codex: not attempted (no session output: Not logged in; retry)", result.stdout)

    def test_live_reports_a_cli_not_installed_and_passes_on_the_installed_ones(self):
        self.install("claude")
        _, result = self.live(True, claude="blocked")
        self.assertIn("agent-kit check --live: claude: blocked (pass)", result.stdout)
        self.assertIn("agent-kit check --live: codex: CLI not installed", result.stdout)

    def test_live_fails_when_no_agent_cli_is_installed(self):
        _, result = self.live(False)
        self.assertIn("agent-kit check --live: claude: CLI not installed", result.stdout)
        self.assertIn("agent-kit check --live: codex: CLI not installed", result.stdout)

    def test_check_without_live_runs_no_agent_cli(self):
        self.install("claude", "codex")
        self.agent_kit(self.consumer(), "check", "--from", KIT)
        self.assertFalse((self.dir / "stub.claude").exists())


if __name__ == "__main__":
    unittest.main()
