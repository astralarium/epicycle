"""bin/epc install, update and doctor in the checkouts of a workspace, against the fixture kit and
fixture consumers.

The fixture kit is a git repository tagged v0.9.0 and v0.10.0 (tests/fixtures/kit with this
kit's bin/epc, lib/epicycle and workspace block, so each release's installer is the one under
test, then the kit-update overlay; as strings, v0.10.0 sorts first), served by a local bare
remote holding the tags and by file:// archives. The tags are annotated with release notes as
the release workflow writes them. Each consumer is the primary checkout of a one-repo workspace.
"""

import atexit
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

from test_hooks import restricted_path
from test_layout import off_layout_worktrees

ROOT = Path(__file__).resolve().parent.parent
EPC = ROOT / "bin" / "epc"
FIXTURES = ROOT / "tests" / "fixtures"
GITCONFIG = FIXTURES / "gitconfig"
sys.path.insert(0, str(ROOT / "lib"))
from epicycle import hooks  # noqa: E402

# The epc the fixture repos' hook shims reach: this checkout's.
KIT_BIN = ROOT / "tests" / "bin"


# The folders of XDG_CONFIG_HOME and XDG_CACHE_HOME isolated_env names, empty at first: the tests read
# no app of the developer's config and no token of its cache.
XDG = Path(tempfile.mkdtemp(prefix="epicycle-xdg."))
atexit.register(shutil.rmtree, XDG, True)
for folder in ("config", "cache"):
    (XDG / folder).mkdir()


def isolated_env(environ):
    """environ for the tests: git's and epc's variables replaced, the XDG config and cache folders
    XDG's, KIT_BIN first on PATH."""
    env = {k: v for k, v in environ.items()
           if not k.startswith(("GIT_", "EPICYCLE_")) and k not in ("PYTHONDONTWRITEBYTECODE", "CLAUDE_PROJECT_DIR")}
    env.update(GIT_CONFIG_GLOBAL=str(GITCONFIG), GIT_CONFIG_NOSYSTEM="1",
               XDG_CONFIG_HOME=str(XDG / "config"), XDG_CACHE_HOME=str(XDG / "cache"),
               GIT_AUTHOR_NAME="test", GIT_AUTHOR_EMAIL="test@example.invalid",
               GIT_COMMITTER_NAME="test", GIT_COMMITTER_EMAIL="test@example.invalid",
               PATH=os.pathsep.join((str(KIT_BIN), environ.get("PATH", os.defpath))))
    return env


ENV = isolated_env(os.environ)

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


def git_reporting(folder, env, version="2.38.1"):
    """env with a git first on PATH, in folder, that reports version and hands every other
    command to the git env finds."""
    real = shutil.which("git", path=env["PATH"])
    folder.mkdir(parents=True, exist_ok=True)
    fake = folder / "git"
    fake.write_text(f'#!/bin/sh\nif [ "$*" = --version ]; then echo "git version {version}"; exit 0; fi\n'
                    f'exec {shlex.quote(real)} "$@"\n')
    fake.chmod(0o755)
    return dict(env, PATH=f"{folder}{os.pathsep}{env['PATH']}")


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


def commit(path, message):
    """Commits everything in path, the repo's hooks aside."""
    git("add", "-A", cwd=path)
    git("-c", "core.hooksPath=/dev/null", "commit", "-qm", message, cwd=path)


def serve(kit, folder):
    """(bare remote, archives folder) serving the release tags of the kit checkout kit, in folder."""
    remote = folder / f"{kit.name}.git"
    run("git", "clone", "-q", "--bare", kit, remote, cwd=folder)
    archives = folder / f"{kit.name}-archives"
    archives.mkdir()
    for tag in git("tag", "-l", "v*", cwd=kit).split():
        sha = git("rev-parse", f"{tag}^{{commit}}", cwd=kit)
        git("archive", "--format=tar.gz", f"--prefix=epicycle-{sha}/", "-o", archives / f"{sha}.tar.gz", sha, cwd=kit)
    return remote, archives


def served(remote, archives, cache):
    """The environment running epc against the releases of remote and archives."""
    return dict(ENV, EPICYCLE_CACHE=str(cache), EPICYCLE_REMOTE=str(remote),
                EPICYCLE_ARCHIVE=f"file://{archives}/{{commit}}.tar.gz")


def workspace(folder, name, pin=None):
    """The primary checkout, a fresh repo, of a one-repo workspace of name at folder; pin, the
    workspace's (version, commit)."""
    config = {"repos": {name: {"remotes": {"origin": f"https://example.invalid/{name}.git"}}}}
    config.update(zip(("version", "commit"), filter(None, pin or ())))
    folder.mkdir(parents=True)
    (folder / "epicycle.json").write_text(json.dumps(config, indent=2) + "\n")
    main = folder / "main" / name
    run("git", "init", "-q", "-b", "main", main, cwd=folder)
    return main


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
    (KIT / "bin").mkdir()
    shutil.copy2(EPC, KIT / "bin" / "epc")
    shutil.copytree(ROOT / "lib" / "epicycle", KIT / "lib" / "epicycle", ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copy2(ROOT / "blocks" / "workspace.md", KIT / "blocks")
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
    REMOTE, ARCHIVES = serve(KIT, TMP)


def tearDownModule():
    shutil.rmtree(TMP)


class KitTest(unittest.TestCase):
    """A temporary directory per test, served the fixture kit's releases."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(dir=TMP))
        self.env = served(REMOTE, ARCHIVES, self.dir / "cache")

    def epc(self, cwd, *args, ok=True):
        result = run(EPC, *args, cwd=cwd, env=self.env, check=False)
        if ok is not None:
            self.assertEqual(result.returncode == 0, ok, result.stdout + result.stderr)
        return result

    def consumer(self, name="consumer", pin=None, install=True, ws="ws", workspace_pin=("v0.9.0", None)):
        """A committed fixture consumer, the primary checkout of the workspace ws pinning
        workspace_pin (a commit of None: the version's); install takes v0.9.0 and writes the
        harness of a pinned workspace."""
        if workspace_pin and workspace_pin[0] and not workspace_pin[1]:
            workspace_pin = (workspace_pin[0], {"v0.9.0": KIT_FIRST, "v0.10.0": KIT_SECOND}[workspace_pin[0]])
        path = workspace(self.dir / ws, name, workspace_pin)
        shutil.copytree(FIXTURES / "consumers" / name, path, dirs_exist_ok=True, symlinks=True)
        if pin:
            self.edit_config(path, version=pin[0], commit=pin[1])
        commit(path, "chore: start")
        if install:
            self.epc(path, "install", "v0.9.0")
            commit(path, "chore: take epicycle")
            if workspace_pin:
                self.harness(path)
        return path

    def harness(self, path):
        """Writes the harness of the one-repo workspace holding the primary checkout path."""
        self.epc(path.parent.parent, "install")

    def edit_config(self, path, **fields):
        config = json.loads((path / "epicycle.json").read_text())
        config.update(fields)
        (path / "epicycle.json").write_text(json.dumps(config, indent=2) + "\n")

    def pin(self, path):
        config = json.loads((path / "epicycle.json").read_text())
        return config["version"], config["commit"]

    def versions(self, path):
        """The version folders of the workspace holding the checkout path."""
        folder = path.parent.parent / ".epicycle"
        return sorted(p.name for p in folder.iterdir()) if folder.is_dir() else []


class EpicycleTest(KitTest):
    def test_epc_install_writes_the_pin_fills_the_blocks_from_the_versions_folder_and_writes_the_shims(self):
        path = self.consumer("consumer-two", pin=("v0.9.0", KIT_FIRST), install=False)
        before = (path / "AGENTS.md").read_text()
        result = self.epc(path, "install")
        self.assertIn(f"installed v0.9.0 ({KIT_FIRST[:12]})", result.stdout)

        agents = (path / "AGENTS.md").read_text()
        self.assertEqual(block(agents, "block-one"), (FIXTURES / "kit/blocks/block-one.md").read_text())
        self.assertEqual(without_blocks(agents), before)
        self.assertEqual(self.pin(path), ("v0.9.0", KIT_FIRST))
        self.assertEqual(self.versions(path), ["v0.9.0"])
        for name in hooks.NAMES:
            self.assertEqual((path / ".git" / "hooks" / name).read_text(), hooks.shim(name))
        self.assertEqual((path / "CLAUDE.md").read_text(), "@AGENTS.md\n")
        self.assertEqual(git("status", "--porcelain", cwd=path), "M AGENTS.md\n?? CLAUDE.md")

    def test_a_fixture_commit_runs_its_hooks_with_no_epc_on_the_callers_path(self):
        path = self.consumer()
        # The hooks run this checkout's epc, whose blocks/ lacks the fixture kit's blocks.
        (path / "AGENTS.md").write_text("# Consumer\n")
        commit(path, "chore: drop the blocks")
        env = isolated_env(dict(os.environ, PATH=restricted_path(self.dir / "path")))
        (path / "work.txt").write_text("work\n")
        git("add", "work.txt", cwd=path)
        refused = run("git", "commit", "-qm", "an unconventional message", cwd=path, env=env, check=False)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("commit message: header must be `type(scope): summary`", refused.stderr)
        run("git", "commit", "-qm", "feat: add work", cwd=path, env=env)
        self.assertEqual(git("log", "-1", "--format=%s", cwd=path), "feat: add work")

    def test_epc_install_leaves_no_epicycle_folder_kit_link_agent_setting_or_core_hooks_path_in_the_checkout(self):
        path = self.consumer(install=False)
        git("config", "core.hooksPath", ".githooks", cwd=path)
        result = self.epc(path, "install", "v0.9.0")
        self.assertIn("unset core.hooksPath, which held .githooks", result.stdout)
        self.assertEqual(run("git", "status", "--porcelain", "--untracked-files=all", cwd=path).stdout.splitlines(),
                         [" M AGENTS.md", " M CLAUDE.md", " M epicycle.json"])
        for held in (".epicycle", ".claude", ".agents", ".codex"):
            self.assertFalse(os.path.lexists(path / held), held)
        self.assertEqual(run("git", "config", "core.hooksPath", cwd=path, check=False).stdout, "")

    def test_epc_install_in_a_repo_without_a_check_warns_and_installs(self):
        path = self.consumer(install=False)
        config = json.loads((path / "epicycle.json").read_text())
        del config["check"]
        (path / "epicycle.json").write_text(json.dumps(config, indent=2) + "\n")
        result = self.epc(path, "install", "v0.9.0")
        self.assertIn(f"installed v0.9.0 ({KIT_FIRST[:12]})", result.stdout)
        self.assertEqual(result.stderr, f"epc: warning: {path.name} holds no check; declare check.commit in its "
                                        "epicycle.json\n")
        self.assertEqual(self.pin(path), ("v0.9.0", KIT_FIRST))

    def test_epc_install_without_a_version_pins_the_workspaces_version_in_a_checkout_holding_no_pin(self):
        path = self.consumer(install=False, workspace_pin=("v0.10.0", None))
        result = self.epc(path, "install")
        self.assertIn(f"installed v0.10.0 ({KIT_SECOND[:12]})", result.stdout)
        self.assertEqual(self.pin(path), ("v0.10.0", KIT_SECOND))
        self.assertEqual(block((path / "AGENTS.md").read_text(), "block-one"),
                         (FIXTURES / "kit-update/blocks/block-one.md").read_text())

    def test_epc_install_in_a_linked_worktree_off_the_layouts_places_pins_that_worktree_alone(self):
        for shape, (ws, worktree) in off_layout_worktrees(self.dir).items():
            with self.subTest(shape):
                data = json.loads((ws / "epicycle.json").read_text())
                (ws / "epicycle.json").write_text(json.dumps(dict(data, version="v0.9.0", commit=KIT_FIRST)))
                primary = ws / "main" / "app"
                before = (ws / "epicycle.json").read_bytes(), (primary / "epicycle.json").read_bytes()
                result = self.epc(worktree / "src", "install", "v0.10.0")
                self.assertIn(f"installed v0.10.0 ({KIT_SECOND[:12]})", result.stdout)
                self.assertEqual(self.pin(worktree), ("v0.10.0", KIT_SECOND))
                self.assertEqual(((ws / "epicycle.json").read_bytes(), (primary / "epicycle.json").read_bytes()),
                                 before)

    def test_epc_install_in_a_clone_inside_a_workspace_refuses_and_leaves_the_workspace_as_it_is(self):
        path = self.consumer()
        ws = path.parent.parent
        for folder in (ws / "tmp", ws / ".scratch"):
            with self.subTest(folder=folder.name):
                clone = folder / "foo"
                run("git", "clone", "-q", path, clone, cwd=self.dir)
                before = (ws / "epicycle.json").read_bytes(), (clone / "epicycle.json").read_bytes()
                result = self.epc(clone, "install", "v0.10.0", ok=False)
                self.assertEqual(result.stderr,
                                 f"epc install: {clone.resolve()} is no checkout of the workspace's repos: neither a primary "
                                 "checkout nor a linked worktree of one; run epc in one, or at the workspace root "
                                 "outside any checkout\n")
                self.assertEqual(((ws / "epicycle.json").read_bytes(), (clone / "epicycle.json").read_bytes()),
                                 before)

    def test_epc_install_without_a_version_in_a_workspace_pinning_no_release_pins_the_newest_release(self):
        path = self.consumer("consumer-two", install=False, workspace_pin=None)
        result = self.epc(path, "install")
        self.assertIn(f"installed v0.10.0 ({KIT_SECOND[:12]})", result.stdout)
        self.assertEqual(self.pin(path), ("v0.10.0", KIT_SECOND))

    def test_epc_install_without_a_version_reinstalls_the_pin(self):
        path = self.consumer(workspace_pin=("v0.10.0", None))
        result = self.epc(path, "install")
        self.assertIn(f"installed v0.9.0 ({KIT_FIRST[:12]})", result.stdout)
        self.assertEqual(self.pin(path), ("v0.9.0", KIT_FIRST))
        self.assertEqual(git("status", "--porcelain", cwd=path), "")

    def test_epc_update_moves_a_checkouts_pin_refills_its_blocks_from_the_new_versions_folder_and_prints_the_release_notes_since_the_old_pin(self):
        path = self.consumer()
        result = self.epc(path, "update")
        self.assertIn(f"updated v0.9.0 ({KIT_FIRST[:12]}) to v0.10.0 ({KIT_SECOND[:12]})", result.stdout)
        self.assertTrue(result.stdout.endswith(
            "epc: release notes since v0.9.0; make the edits they name:\nv0.10.0:\n"
            "  - block-one names a third bullet\n  - skill-one adds reference.md\n"), result.stdout)
        self.assertNotIn("First release", result.stdout)
        self.assertEqual(self.pin(path), ("v0.10.0", KIT_SECOND))
        self.assertEqual(block((path / "AGENTS.md").read_text(), "block-one"),
                         (FIXTURES / "kit-update/blocks/block-one.md").read_text())
        self.epc(path, "doctor")

    def test_epc_update_fetches_the_new_versions_folder_and_leaves_the_old_one_in_place(self):
        path = self.consumer()
        folders = path.parent.parent / ".epicycle"
        old = tree(folders / "v0.9.0")
        self.epc(path, "update", "v0.10.0")
        self.assertEqual(self.versions(path), ["v0.10.0", "v0.9.0"])
        self.assertEqual(tree(folders / "v0.9.0"), old)
        self.assertEqual((folders / "v0.10.0" / "blocks" / "block-one.md").read_text(),
                         (FIXTURES / "kit-update/blocks/block-one.md").read_text())

    def test_epc_install_outside_a_workspace_refuses_naming_epc_convert(self):
        path = self.dir / "plain"
        run("git", "init", "-q", "-b", "main", path, cwd=self.dir)
        shutil.copytree(FIXTURES / "consumers" / "consumer", path, dirs_exist_ok=True)
        commit(path, "chore: start")
        for command in ("install", "update", "doctor"):
            with self.subTest(command=command):
                result = self.epc(path, command, ok=False)
                self.assertEqual(result.stderr,
                                 f"epc {command}: runs inside a workspace; make one of this checkout: epc convert\n")
        self.assertEqual(git("status", "--porcelain", cwd=path), "")
        self.assertEqual(sorted(p.name for p in (path / ".git" / "hooks").iterdir() if not p.name.endswith(".sample")), [])

    def test_epc_install_refuses_a_repo_hook_of_its_own_and_writes_nothing(self):
        path = self.consumer(install=False)
        (path / ".git" / "hooks" / "pre-commit").write_text("#!/bin/sh\nexit 0\n")
        result = self.epc(path, "install", "v0.9.0", ok=False)
        self.assertIn("pre-commit is a hook of the repo's own; move it aside", result.stderr)
        self.assertEqual(git("status", "--porcelain", cwd=path), "")

    def test_epc_install_refuses_a_version_that_is_no_release(self):
        path = self.consumer(install=False)
        result = self.epc(path, "install", "main", ok=False)
        self.assertEqual(result.stderr, "epc install: main is not a release version (vMAJOR.MINOR.PATCH)\n")
        self.assertEqual(git("status", "--porcelain", cwd=path), "")

    def test_install_into_a_config_with_an_inline_object_and_no_pin_keys_changes_only_the_pin_keys(self):
        path = self.consumer(install=False)
        fixture = (path / "epicycle.json").read_text()
        unpinned = fixture.replace('  "version": "",\n  "commit": "",\n', "")
        self.assertIn('"check": { "commit": "true", "merge": "true" }\n', unpinned)
        (path / "epicycle.json").write_text(unpinned)
        self.epc(path, "install", "v0.9.0")
        pinned = fixture.replace('"version": ""', '"version": "v0.9.0"').replace('"commit": ""', f'"commit": "{KIT_FIRST}"')
        self.assertEqual((path / "epicycle.json").read_text(), pinned)

    def test_epc_install_places_the_version_folder_from_the_tagged_commits_archive_and_caches_it(self):
        path = self.consumer(install=False)
        self.epc(path, "install", "v0.9.0")
        folder = path.parent.parent / ".epicycle" / "v0.9.0"
        for rel in ("blocks/block-one.md", "skills/skill-two/notes.md", "hooks/pre-commit"):
            self.assertEqual((folder / rel).read_bytes(), (FIXTURES / "kit" / rel).read_bytes())
        self.assertTrue((self.dir / "cache" / f"{KIT_FIRST}.tar.gz").is_file())

    def test_doctor_reads_the_version_folder_in_place_and_names_a_missing_one(self):
        path = self.consumer(install=False)
        remote = self.dir / "remote.git"
        shutil.copytree(REMOTE, remote)
        self.env["EPICYCLE_REMOTE"] = str(remote)
        self.epc(path, "install", "v0.9.0")
        self.harness(path)
        self.env["EPICYCLE_ARCHIVE"] = f"file://{self.dir}/absent/{{commit}}.tar.gz"
        shutil.rmtree(remote)
        self.epc(path, "doctor")
        shutil.rmtree(path.parent.parent / ".epicycle")
        folder = (path.parent.parent / ".epicycle" / "v0.9.0").resolve()
        result = self.epc(path, "doctor", ok=False)
        for named in (f"the version folder {folder} is missing; epc install at the workspace root fetches it",
                      f"main/consumer: the version folder {folder} is missing; epc install in the checkout fetches it"):
            self.assertIn(f"epc doctor: {named}", result.stderr)

    def test_install_passes_and_doctor_names_the_locks_refusal_with_a_cache_that_cannot_be_written(self):
        path = self.consumer(install=False)
        blocked = self.dir / "cache-file"
        blocked.write_text("a file where the cache directory would go\n")
        self.env["EPICYCLE_CACHE"] = str(blocked)
        self.epc(path, "install", "v0.9.0")
        self.harness(path)
        lock = Path(os.path.realpath(blocked)) / "lock"
        result = self.epc(path, "doctor", ok=False)
        self.assertIn(f"epc doctor: the check lock refuses: epc: cannot write {lock}: ", result.stderr)
        self.assertIn(f"; allow writes to {lock}\n", result.stderr)
        self.assertIn("epc doctor: 1 failed\n", result.stderr)

    def test_doctor_names_a_missing_or_non_string_version_without_failing_itself(self):
        path = self.consumer()
        for fields, named in ((None, "epicycle.json: version is required"), (1, "epicycle.json: version must be a string")):
            with self.subTest(version=fields):
                config = json.loads((path / "epicycle.json").read_text())
                config.pop("version", None)
                if fields is not None:
                    config["version"] = fields
                (path / "epicycle.json").write_text(json.dumps(config))
                result = self.epc(path, "doctor", ok=False)
                self.assertIn(named, result.stderr)
                self.assertNotIn("Traceback", result.stderr)

    def test_doctor_falls_back_to_the_remote_for_an_unreadable_tag_cache_entry(self):
        path = self.consumer()
        [entry] = (self.dir / "cache").glob("*-v0.9.0.commit")
        for corrupt in (lambda: entry.write_bytes(b"\xff\xfe"), lambda: (entry.unlink(), entry.mkdir())):
            with self.subTest():
                corrupt()
                result = self.epc(path, "doctor")
                self.assertNotIn("Traceback", result.stderr)

    def test_doctor_names_a_version_whose_tag_points_at_another_commit(self):
        path = self.consumer()
        self.edit_config(path, version="v0.10.0")
        result = self.epc(path, "doctor", ok=False)
        self.assertIn(f"epicycle.json: v0.10.0 points at {KIT_SECOND[:12]}, but epicycle.json pins {KIT_FIRST[:12]}",
                      result.stderr)

    def test_install_refuses_a_pin_whose_tag_points_at_another_commit(self):
        path = self.consumer(pin=("v0.9.0", KIT_SECOND), install=False)
        result = self.epc(path, "install", ok=False)
        self.assertIn(f"v0.9.0 points at {KIT_FIRST[:12]}, but epicycle.json pins {KIT_SECOND[:12]}", result.stderr)
        self.assertEqual(self.versions(path), [])

    def test_install_refuses_an_archive_holding_another_commit(self):
        path = self.consumer(install=False)
        swapped = self.dir / "swapped"
        swapped.mkdir()
        shutil.copy(ARCHIVES / f"{KIT_SECOND}.tar.gz", swapped / f"{KIT_FIRST}.tar.gz")
        self.env["EPICYCLE_ARCHIVE"] = f"file://{swapped}/{{commit}}.tar.gz"
        result = self.epc(path, "install", "v0.9.0", ok=False)
        self.assertIn(f"archive for {KIT_FIRST[:12]} holds commit {KIT_SECOND[:12]}", result.stderr)
        self.assertEqual(self.versions(path), [])
        self.assertEqual(git("status", "--porcelain", cwd=path), "")

    def test_install_refuses_a_marker_naming_no_kit_block_and_writes_nothing(self):
        path = self.consumer(install=False)
        with open(path / "CLAUDE.md", "a") as f:
            f.write("<!-- epicycle:block-nine -->\n<!-- epicycle:block-nine -->\n")
        result = self.epc(path, "install", "v0.9.0", ok=False)
        self.assertIn("CLAUDE.md: kit v0.9.0 has no block block-nine", result.stderr)
        self.assertEqual(git("status", "--porcelain", cwd=path), "M CLAUDE.md")
        self.assertFalse((path / ".git" / "hooks" / "pre-commit").exists())

    def test_doctor_passes_on_an_installed_consumer(self):
        path = self.consumer()
        result = self.epc(path, "doctor")
        self.assertIn(f"epc doctor: v0.9.0 ({KIT_FIRST[:12]}) ok", result.stdout)

    def test_epc_doctor_names_a_stale_block_and_an_invalid_config(self):
        path = self.consumer()
        agents = (path / "AGENTS.md").read_text()
        (path / "AGENTS.md").write_text(agents.replace("second bullet", "third bullet"))
        self.edit_config(path, checkout={"setup": ""})
        result = self.epc(path, "doctor", ok=False)
        for named in ("block block-one differs from", "epicycle.json: checkout.setup must be a non-empty string"):
            self.assertIn(named, result.stderr)
        self.assertIn("epc doctor: 2 failed", result.stderr)

    def test_epc_check_exits_non_zero_naming_epc_doctor(self):
        path = self.consumer()
        result = self.epc(path, "check", ok=False)
        self.assertEqual((result.returncode, result.stdout), (1, ""))
        self.assertEqual(result.stderr, "epc check: renamed; run epc doctor\n")

    def test_doctor_names_each_invalid_config(self):
        path = self.consumer()
        cases = {
            "{": "epicycle.json is not valid JSON",
            '{"version": "v0.9.0", "check": []}':
                "epicycle.json: check must be a command or an object holding commit and [merge]",
            json.dumps({"check": "true", "skils": []}):
                "epicycle.json: unknown field 'skils'; epicycle.json holds version, commit, check, checkout",
        }
        for text, named in cases.items():
            with self.subTest(text=text):
                (path / "epicycle.json").write_text(text)
                self.assertIn(named, self.epc(path, "doctor", ok=False).stderr)
        git("-c", "core.hooksPath=/dev/null", "checkout", "epicycle.json", cwd=path)
        for fields, named in (({"commit": "abc"}, "commit must be a full 40-character commit id"),
                              ({"check": {"merge": "true"}}, "check.commit is required"),
                              ({"check": ""}, "check must be a command or an object holding commit and [merge]"),
                              ({"checkout": {"setup": ""}}, "checkout.setup must be a non-empty string")):
            with self.subTest(fields=fields):
                git("-c", "core.hooksPath=/dev/null", "checkout", "epicycle.json", cwd=path)
                self.edit_config(path, **fields)
                self.assertIn(named, self.epc(path, "doctor", ok=False).stderr)

    def test_epc_doctor_names_a_leftover_gate_field_and_check_commit_as_its_home(self):
        path = self.consumer()
        self.edit_config(path, gate={"command": "true", "directory": "app", "skip": ["*.md"]})
        stderr = self.epc(path, "doctor", ok=False).stderr
        self.assertIn("epicycle.json: gate is removed; check.commit holds its command", stderr)
        self.assertIn("a gate.directory becomes `cd <directory> && <command>`; gate.skip goes", stderr)
        self.assertNotIn("unknown field 'gate'", stderr)

    def test_epc_doctor_names_leftover_skills_agents_and_scopes_fields_with_where_each_went(self):
        path = self.consumer()
        self.edit_config(path, skills=["skill-one"], agents=["agent-two"], scopes={"list": ["app"], "command": "x"})
        stderr = self.epc(path, "doctor", ok=False).stderr
        for named in ("epicycle.json: skills is removed; install takes every skill of the kit",
                      "epicycle.json: agents is removed; install takes every agent of the kit",
                      "epicycle.json: scopes is removed; a commit scope is free-form; the project's AGENTS.md "
                      "describes its scopes; delete the field and any scopes command script"):
            self.assertIn(named, stderr)
        self.assertNotIn("unknown field", stderr)

    def test_epc_doctor_names_leftover_lfs_and_protected_fields_with_where_each_went(self):
        path = self.consumer()
        self.edit_config(path, lfs=True, protected=["main"])
        stderr = self.epc(path, "doctor", ok=False).stderr
        for named in ("epicycle.json: lfs is removed; Git LFS is on where a tracked .gitattributes sets filter=lfs; "
                      "delete the field",
                      "epicycle.json: protected is removed; pre-push refuses every update of the remote's default "
                      "branch; delete the field"):
            self.assertIn(named, stderr)
        self.assertNotIn("unknown field", stderr)

    def test_doctor_passes_after_a_formatter_rewrites_a_block(self):
        path = self.consumer()
        agents = (path / "AGENTS.md").read_text()
        (path / "AGENTS.md").write_text(with_block(agents, "block-one", FORMATTED_BLOCK_ONE))
        self.epc(path, "doctor")

    def test_doctor_fails_naming_the_block_when_a_word_in_it_changes(self):
        path = self.consumer()
        agents = (path / "AGENTS.md").read_text()
        reworded = FORMATTED_BLOCK_ONE.replace("second bullet", "third bullet")
        (path / "AGENTS.md").write_text(with_block(agents, "block-one", reworded))
        line = agents.split("\n").index("<!-- epicycle:block-one -->") + 1
        result = self.epc(path, "doctor", ok=False)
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
                result = self.epc(path, "doctor", ok=False)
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
        commit(path, "docs: format the blocks")

        self.epc(path, "install")
        self.assertEqual((path / "AGENTS.md").read_bytes(), agents.encode())
        self.assertEqual((path / "CLAUDE.md").read_bytes(), claude.encode())
        self.epc(path, "update", "v0.10.0")
        self.assertEqual((path / "CLAUDE.md").read_bytes(), claude.encode())
        self.assertEqual(block((path / "AGENTS.md").read_text(), "block-one"),
                         (FIXTURES / "kit-update/blocks/block-one.md").read_text())

        (path / "CLAUDE.md").write_text(claude.replace("other command", "second command"))
        self.epc(path, "install")
        self.assertEqual(block((path / "CLAUDE.md").read_text(), "block-two"),
                         (FIXTURES / "kit/blocks/block-two.md").read_text())
        self.epc(path, "doctor")

    def test_install_and_doctor_name_a_file_holding_a_marker_that_is_not_utf_8(self):
        path = self.consumer()
        (path / "notes.md").write_bytes(b"caf\xe9\n<!-- epicycle:block-two -->\n<!-- epicycle:block-two -->\n")
        named = "notes.md: holds a block marker but is not valid UTF-8 (invalid continuation byte at byte 3)"
        for command in ("doctor", "install"):
            with self.subTest(command=command):
                result = self.epc(path, command, ok=False)
                self.assertIn(named, result.stderr)
                self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(git("status", "--porcelain", cwd=path), "?? notes.md")

    def test_install_and_doctor_leave_markers_in_code_blocks_alone(self):
        path = self.consumer(install=False)
        examples = ("```markdown\n<!-- epicycle:block-one -->\n```\n\n"
                    "~~~~\n<!-- epicycle:block-two -->\n```\n<!-- epicycle:block-two -->\n~~~~\n\n"
                    "    <!-- epicycle:block-one -->\n    <!-- epicycle:block-one -->\n")
        with open(path / "CLAUDE.md", "a") as f:
            f.write("\n" + examples)
        commit(path, "docs: marker examples")
        self.epc(path, "install", "v0.9.0")
        self.assertTrue((path / "CLAUDE.md").read_text().endswith("\n" + examples))
        self.harness(path)
        self.epc(path, "doctor")

    def test_epc_doctor_names_a_leftover_workflow_section_and_where_each_of_its_keys_lives(self):
        path = self.consumer()
        agents = (path / "AGENTS.md").read_text()
        section = ("## Workflow\n\nValues for the workflow skills.\n\n"
                   "- **Spec**: `docs/spec.md`.\n- **Gates**: `true`.\n- **Models**: worker and senior.\n"
                   "- **Notes**: a key the kit never had.\n\n")
        (path / "AGENTS.md").write_text(agents.replace("<!-- epicycle:block-one -->\n", section + "<!-- epicycle:block-one -->\n", 1))
        line = len(agents[:agents.index("<!-- epicycle:block-one -->")].splitlines()) + 1
        result = self.epc(path, "doctor", ok=False)
        self.assertEqual(result.stderr.splitlines(), [
            f"epc doctor: main/consumer: AGENTS.md:{line}: the ## Workflow section is removed; move each value to its home, "
            "then delete the section",
            f"epc doctor: main/consumer: AGENTS.md:{line + 4}: Workflow key Spec: a section of the project's own in AGENTS.md "
            "states it",
            f"epc doctor: main/consumer: AGENTS.md:{line + 5}: Workflow key Gates: the verify skill holds the check per change "
            "kind, else check.commit of the repo's epicycle.json, or, in a repo without its own epicycle.json, of the workspace's entry "
            "for the repo; check.merge runs at each feature's end, "
            "before its PR is marked ready",
            f"epc doctor: main/consumer: AGENTS.md:{line + 6}: Workflow key Models: deliver and the conventions block state the "
            "model tier per role; delete it",
            "epc doctor: 4 failed"])

    def test_epc_doctors_gates_home_names_the_features_end(self):
        path = self.consumer()
        agents = (path / "AGENTS.md").read_text()
        (path / "AGENTS.md").write_text(f"{agents}\n## Workflow\n\n- **Gates**: `true`.\n")
        result = self.epc(path, "doctor", ok=False)
        self.assertIn("Workflow key Gates: ", result.stderr)
        self.assertIn("check.merge runs at each feature's end, before its PR is marked ready",
                      result.stderr)

    def test_epc_doctor_names_the_plan_skill_as_the_home_of_a_workflow_key_plan(self):
        path = self.consumer()
        agents = (path / "AGENTS.md").read_text()
        (path / "AGENTS.md").write_text(f"{agents}\n## Workflow\n\n- **Plan**: `plans/`.\n")
        result = self.epc(path, "doctor", ok=False)
        self.assertIn("Workflow key Plan: the plan skill states it: the epic issue and its feature issues; delete it",
                      result.stderr)

    def test_development_md_names_the_plan_skill_among_those_following_the_projects_sections(self):
        row = next(line for line in (ROOT / "DEVELOPMENT.md").read_text().splitlines()
                   if line.startswith("| Spec, increments,"))
        self.assertIn("the project's own sections naming them; deliver, plan and the agents follow what it names", row)

    def test_epc_doctor_passes_on_an_agents_md_without_a_workflow_section(self):
        path = self.consumer()
        self.assertNotIn("## Workflow", (path / "AGENTS.md").read_text())
        result = self.epc(path, "doctor")
        self.assertEqual(result.stderr, "")

    def test_doctor_compares_code_spans_across_line_breaks_in_either_text(self):
        path = self.consumer()
        claude = (path / "CLAUDE.md").read_text()
        rewrapped = ("Fixture block two: one paragraph the kit owns, whose default is `git worktree add`, and whose other\n"
                     "command is `git worktree\nremove`.\n")
        (path / "CLAUDE.md").write_text(with_block(claude, "block-two", rewrapped))
        self.epc(path, "doctor")
        (path / "CLAUDE.md").write_text(with_block(claude, "block-two", rewrapped.replace("worktree add", "worktree move")))
        result = self.epc(path, "doctor", ok=False)
        self.assertIn('block block-two differs from kit commit', result.stderr)
        self.assertIn('"`git worktree add`" in the kit, "`git worktree move`" here', result.stderr)

    def test_doctor_reads_markers_after_a_line_opening_with_an_inline_triple_backtick_span(self):
        path = self.consumer(install=False)
        agents = (path / "AGENTS.md").read_text()
        (path / "AGENTS.md").write_text("```inline``` shows triple backticks.\n\n" + agents)
        commit(path, "docs: inline span")
        self.epc(path, "install", "v0.9.0")
        self.harness(path)
        self.epc(path, "doctor")
        agents = (path / "AGENTS.md").read_text()
        (path / "AGENTS.md").write_text(agents.replace("second bullet", "third bullet"))
        self.assertIn("block block-one differs", self.epc(path, "doctor", ok=False).stderr)

    def test_update_moves_the_consumer_between_two_kit_releases_and_keeps_project_text_outside_the_markers(self):
        path = self.consumer()
        agents = (path / "AGENTS.md").read_text().replace("Project text before", "Project text, edited, before")
        (path / "AGENTS.md").write_text(agents + "\nProject text added at the end.\n")
        commit(path, "docs: project edits")
        outside = {name: without_blocks((path / name).read_text()) for name in ("AGENTS.md", "CLAUDE.md")}

        result = self.epc(path, "update", "v0.10.0")
        self.assertIn(f"updated v0.9.0 ({KIT_FIRST[:12]}) to v0.10.0 ({KIT_SECOND[:12]})", result.stdout)
        self.assertEqual(self.pin(path), ("v0.10.0", KIT_SECOND))
        self.assertEqual(block((path / "AGENTS.md").read_text(), "block-one"),
                         (FIXTURES / "kit-update/blocks/block-one.md").read_text())
        for name, text in outside.items():
            self.assertEqual(without_blocks((path / name).read_text()), text)
        self.epc(path, "doctor")

    def test_doctor_leaves_blocks_of_a_nested_consumer_to_that_consumer(self):
        path = self.consumer()
        nested = path / "fixtures" / "inner"
        nested.mkdir(parents=True)
        (nested / "epicycle.json").write_text("{}\n")
        (nested / "AGENTS.md").write_text("<!-- epicycle:block-nine -->\nits own text\n<!-- epicycle:block-nine -->\n")
        self.epc(path, "doctor")

    def test_epc_install_in_a_feature_worktree_pins_that_checkout_alone(self):
        path = self.consumer()
        feature = path.parent.parent / "feat-kit" / path.name
        git("-c", "core.hooksPath=/dev/null", "worktree", "add", "-q", "-b", "feat/kit", feature, cwd=path)
        self.epc(feature, "update", "v0.10.0")
        self.assertEqual(self.pin(feature), ("v0.10.0", KIT_SECOND))
        self.assertEqual(self.pin(path), ("v0.9.0", KIT_FIRST))


class DefaultVersionTest(KitTest):
    """install and update without a version, from the release remote."""

    def test_update_without_a_version_on_the_newest_release_says_so_and_leaves_the_checkout_unchanged(self):
        path = self.consumer()
        self.epc(path, "update", "v0.10.0")
        commit(path, "chore: update epicycle")
        result = self.epc(path, "update")
        self.assertEqual(result.stdout, f"epc: already on the newest release v0.10.0 ({KIT_SECOND[:12]})\n")
        self.assertEqual(git("status", "--porcelain", cwd=path), "")

    def test_update_without_a_version_from_a_pinned_commit_pins_the_newest_release_by_name(self):
        path = self.consumer()
        self.edit_config(path, version=KIT_SECOND, commit=KIT_SECOND)
        result = self.epc(path, "update")
        self.assertIn(f"updated {KIT_SECOND} ({KIT_SECOND[:12]}) to v0.10.0 ({KIT_SECOND[:12]})", result.stdout)
        self.assertEqual(self.pin(path), ("v0.10.0", KIT_SECOND))

    def test_update_without_a_version_from_a_pinned_commit_prints_the_notes_of_the_releases_it_lacks(self):
        second_notes = "v0.10.0:\n  - block-one names a third bullet\n  - skill-one adds reference.md\n"
        with self.subTest(pin="v0.10.0's commit"):
            path = self.consumer(ws="second")
            self.edit_config(path, version=KIT_SECOND, commit=KIT_SECOND)
            self.assertNotIn("release notes", self.epc(path, "update").stdout)
        with self.subTest(pin="v0.9.0's commit"):
            path = self.consumer(ws="first")
            self.edit_config(path, version=KIT_FIRST, commit=KIT_FIRST)
            result = self.epc(path, "update")
            self.assertTrue(result.stdout.endswith(
                f"epc: release notes since {KIT_FIRST[:12]}; make the edits they name:\n{second_notes}"),
                result.stdout)

        untagged = "0" * 40
        path = self.consumer(ws="untagged")
        self.edit_config(path, version=untagged, commit=untagged)
        result = self.epc(path, "update")
        self.assertTrue(result.stdout.endswith(
            f"epc: release notes of every release to v0.10.0, as the pin {untagged[:12]} is a commit; "
            f"make the edits they name:\nv0.9.0:\n  First release\n{second_notes}"), result.stdout)

    def test_update_without_a_version_refuses_a_consumer_with_no_valid_pin_or_a_pin_past_the_newest_release(self):
        with self.subTest(pin="none"):
            path = self.consumer(install=False, ws="unpinned")
            result = self.epc(path, "update", ok=False)
            self.assertEqual(result.stderr, "epc update: epicycle.json: version is required; epc install pins it\n"
                                            "epc update: epicycle.json: commit is required; epc install pins it\n")
            self.assertEqual(self.versions(path), [])
        with self.subTest(pin="a number"):
            path = self.consumer(ws="number")
            self.edit_config(path, version=5)
            result = self.epc(path, "update", ok=False)
            self.assertEqual(result.stderr, "epc update: epicycle.json: version must be a string\n")
        with self.subTest(pin="v0.11.0"):
            path = self.consumer(ws="past")
            self.edit_config(path, version="v0.11.0")
            result = self.epc(path, "update", ok=False)
            self.assertIn(f"epicycle.json pins v0.11.0, past v0.10.0, the newest release of {REMOTE}", result.stderr)
            self.assertEqual(self.versions(path), ["v0.9.0"])

    def test_an_explicit_version_still_pins_it(self):
        path = self.consumer()
        self.epc(path, "update", "v0.10.0")
        result = self.epc(path, "update", "v0.9.0")
        self.assertIn(f"updated v0.10.0 ({KIT_SECOND[:12]}) to v0.9.0 ({KIT_FIRST[:12]})", result.stdout)
        self.assertNotIn("release notes", result.stdout)
        self.assertEqual(self.pin(path), ("v0.9.0", KIT_FIRST))
        self.epc(path, "install", "v0.10.0")
        self.assertEqual(self.pin(path), ("v0.10.0", KIT_SECOND))

    def test_a_version_without_its_v_pins_the_tag(self):
        path = self.consumer()
        result = self.epc(path, "update", "0.10.0")
        self.assertIn(f"updated v0.9.0 ({KIT_FIRST[:12]}) to v0.10.0 ({KIT_SECOND[:12]})", result.stdout)
        self.assertEqual(self.pin(path), ("v0.10.0", KIT_SECOND))

    def test_a_default_version_is_refused_by_a_remote_without_a_release(self):
        pinned = self.consumer(ws="pinned")
        unpinned = self.consumer(install=False, ws="unpinned", workspace_pin=None)
        remote = self.dir / "remote.git"
        run("git", "clone", "-q", "--bare", "--no-tags", KIT, remote, cwd=self.dir)
        self.env["EPICYCLE_REMOTE"] = str(remote)
        result = self.epc(unpinned, "install", ok=False)
        self.assertIn(f"{remote} has no release (vMAJOR.MINOR.PATCH tag); pass a version", result.stderr)
        self.assertEqual(self.versions(unpinned), [])
        result = self.epc(pinned, "update", ok=False)
        self.assertIn(f"{remote} has no release (vMAJOR.MINOR.PATCH tag); pass a version", result.stderr)
        self.assertEqual(git("status", "--porcelain", cwd=pinned), "")


class HostTest(KitTest):
    """What epc install asks of the code host, against a stub gh on PATH."""

    def setUp(self):
        super().setUp()
        # git, python3 and a gh logging each call alone on PATH.
        self.bin = self.dir / "bin"
        self.bin.mkdir()
        for name, target in (("git", shutil.which("git", path=ENV.get("PATH"))),
                             ("python3", os.path.realpath(sys.executable))):
            os.symlink(target, self.bin / name)
        self.env["PATH"] = str(self.bin)
        self.log = self.dir / "gh.log"
        gh = self.bin / "gh"
        gh.write_text(f'#!/bin/sh\nprintf "%s\\n" "$*" >> "{self.log}"\n')
        gh.chmod(0o755)

    def test_epc_install_runs_no_gh_label_command(self):
        path = self.consumer("consumer-two", install=False)
        git("remote", "add", "origin", "https://github.com/example/project.git", cwd=path)
        result = self.epc(path, "install", "v0.9.0")
        self.assertNotIn("label", result.stdout)
        self.assertFalse(self.log.exists())


if __name__ == "__main__":
    unittest.main()
