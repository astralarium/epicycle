"""bin/epc install, update and doctor in the checkouts of a workspace."""

from __future__ import annotations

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
from collections.abc import Iterator
from collections.abc import Mapping
from pathlib import Path

from test_hooks import restricted_path
from test_layout import off_layout_worktrees

ROOT = Path(__file__).resolve().parent.parent
EPC = ROOT / "bin" / "epc"
FIXTURES = ROOT / "tests" / "fixtures"
GITCONFIG = FIXTURES / "gitconfig"
sys.path.insert(0, str(ROOT / "lib"))
from epicycle import hooks  # noqa: E402

# setUpModule's folder, fixture kit and release commits, and the remote and archives serving them.
TMP: Path
KIT: Path
KIT_FIRST: str
KIT_SECOND: str
REMOTE: Path
ARCHIVES: Path

# The epc the fixture repos' hook shims reach: this checkout's.
KIT_BIN = ROOT / "tests" / "bin"


# The folders XDG_CONFIG_HOME and XDG_CACHE_HOME name in isolated_env, empty at first:
# the tests read no app config and no token cache of the developer.
XDG = Path(tempfile.mkdtemp(prefix="epicycle-xdg."))
atexit.register(shutil.rmtree, XDG, True)
for folder in ("config", "cache"):
    (XDG / folder).mkdir()


def isolated_env(environ: Mapping[str, str]) -> dict[str, str]:
    env = {
        k: v
        for k, v in environ.items()
        if not k.startswith(("GIT_", "EPICYCLE_"))
        and k not in ("PYTHONDONTWRITEBYTECODE", "CLAUDE_PROJECT_DIR")
    }
    env.update(
        GIT_CONFIG_GLOBAL=str(GITCONFIG),
        GIT_CONFIG_NOSYSTEM="1",
        XDG_CONFIG_HOME=str(XDG / "config"),
        XDG_CACHE_HOME=str(XDG / "cache"),
        GIT_AUTHOR_NAME="test",
        GIT_AUTHOR_EMAIL="test@example.invalid",
        GIT_COMMITTER_NAME="test",
        GIT_COMMITTER_EMAIL="test@example.invalid",
        PATH=os.pathsep.join((str(KIT_BIN), environ.get("PATH", os.defpath))),
    )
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


def run(
    *args: object, cwd: str | Path, env: Mapping[str, str] | None = None, check: bool = True
) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        [str(a) for a in args], cwd=cwd, env=env or ENV, capture_output=True, text=True
    )
    if check and result.returncode != 0:
        raise AssertionError(
            f"{' '.join(map(str, args))} exited {result.returncode}:\n{result.stdout}{result.stderr}"
        )
    return result


def git(*args: object, cwd: str | Path) -> str:
    return run("git", *args, cwd=cwd).stdout.strip()


def git_reporting(folder: Path, env: Mapping[str, str], version: str = "2.38.1") -> dict[str, str]:
    """env with a git first on PATH, in folder, that reports version and hands every other
    command to the git env finds.
    """
    real = shutil.which("git", path=env["PATH"])
    assert real is not None
    folder.mkdir(parents=True, exist_ok=True)
    fake = folder / "git"
    fake.write_text(
        f'#!/bin/sh\nif [ "$*" = --version ]; then echo "git version {version}"; exit 0; fi\n'
        f'exec {shlex.quote(real)} "$@"\n'
    )
    fake.chmod(0o755)
    return dict(env, PATH=f"{folder}{os.pathsep}{env['PATH']}")


def tree(path: str | Path) -> dict[str, tuple[bool, bool, bytes]]:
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


def copy_tree(source: Path, target: Path) -> None:
    """Copies the folder source into target, links as links and modes kept.
    Leaves bytecode out: it names the folder it was compiled in.
    """
    shutil.copytree(
        source,
        target,
        symlinks=True,
        ignore=shutil.ignore_patterns("__pycache__"),
        dirs_exist_ok=True,
    )


def contents(*folders: Path) -> Iterator[tuple[Path, bytes]]:
    """(path, link target or bytes) of every link and file under folders."""
    for folder in folders:
        for item in folder.rglob("*"):
            if item.is_symlink():
                yield item, os.fsencode(os.readlink(item))
            elif item.is_file():
                yield item, item.read_bytes()


def commit(path: str | Path, message: str) -> None:
    """Commits everything in path, the repo's hooks aside."""
    git("add", "-A", cwd=path)
    git("-c", "core.hooksPath=/dev/null", "commit", "-qm", message, cwd=path)


def serve(kit: Path, folder: Path) -> tuple[Path, Path]:
    """(bare remote, archives folder) serving the release tags of the kit checkout kit,
    in folder."""
    remote = folder / f"{kit.name}.git"
    run("git", "clone", "-q", "--bare", kit, remote, cwd=folder)
    archives = folder / f"{kit.name}-archives"
    archives.mkdir()
    for tag in git("tag", "-l", "v*", cwd=kit).split():
        sha = git("rev-parse", f"{tag}^{{commit}}", cwd=kit)
        git(
            "archive",
            "--format=tar.gz",
            f"--prefix=epicycle-{sha}/",
            "-o",
            archives / f"{sha}.tar.gz",
            sha,
            cwd=kit,
        )
    return remote, archives


def served(remote: str | Path, archives: str | Path, cache: str | Path) -> dict[str, str]:
    return dict(
        ENV,
        EPICYCLE_CACHE=str(cache),
        EPICYCLE_REMOTE=str(remote),
        EPICYCLE_ARCHIVE=f"file://{archives}/{{commit}}.tar.gz",
    )


def workspace(folder: Path, name: str, pin: tuple[str | None, str | None] | None = None) -> Path:
    """The workspace's pin as (version, commit)."""
    config = {"repos": {name: {"remotes": {"origin": f"https://example.invalid/{name}.git"}}}}
    config.update(zip(("version", "commit"), filter(None, pin or ())))
    folder.mkdir(parents=True)
    (folder / "epicycle.json").write_text(json.dumps(config, indent=2) + "\n")
    main = folder / "main" / name
    run("git", "init", "-q", "-b", "main", main, cwd=folder)
    return main


def block(text: str, name: str) -> str:
    marker = f"<!-- epicycle:{name} -->\n"
    start = text.index(marker) + len(marker)
    return text[start : text.index(marker, start)]


def with_block(text: str, name: str, content: str) -> str:
    marker = f"<!-- epicycle:{name} -->\n"
    start = text.index(marker) + len(marker)
    return text[:start] + content + text[text.index(marker, start) :]


def without_blocks(text: str) -> str:
    return re.sub(r"(<!-- epicycle:([a-z0-9-]+) -->\n).*?\1", r"\1\1", text, flags=re.S)


SECOND_NOTES = "- block-one names a third bullet\n- skill-one adds reference.md"


def setUpModule() -> None:
    global TMP, KIT, KIT_FIRST, KIT_SECOND, REMOTE, ARCHIVES
    TMP = Path(tempfile.mkdtemp(prefix="epicycle-test."))
    KIT = TMP / "kit"
    run("git", "init", "-q", "-b", "main", KIT, cwd=TMP)
    shutil.copytree(FIXTURES / "kit", KIT, dirs_exist_ok=True, symlinks=True)
    (KIT / "bin").mkdir()
    shutil.copy2(EPC, KIT / "bin" / "epc")
    shutil.copytree(
        ROOT / "lib" / "epicycle",
        KIT / "lib" / "epicycle",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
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


def tearDownModule() -> None:
    shutil.rmtree(TMP)


class KitTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(dir=TMP))
        self.env = served(REMOTE, ARCHIVES, self.dir / "cache")

    def epc(
        self, cwd: str | Path, *args: object, ok: bool | None = True
    ) -> subprocess.CompletedProcess[str]:
        result = run(EPC, *args, cwd=cwd, env=self.env, check=False)
        if ok is not None:
            self.assertEqual(result.returncode == 0, ok, result.stdout + result.stderr)
        return result

    def consumer(
        self,
        name: str = "consumer",
        pin: tuple[str, str] | None = None,
        install: bool = True,
        ws: str = "ws",
        workspace_pin: tuple[str, str | None] | None = ("v0.9.0", None),
    ) -> Path:
        """A commit of None in workspace_pin takes the version's;
        install takes v0.9.0 and writes the harness of a pinned workspace.
        """
        if workspace_pin and workspace_pin[0] and not workspace_pin[1]:
            workspace_pin = (
                workspace_pin[0],
                {"v0.9.0": KIT_FIRST, "v0.10.0": KIT_SECOND}[workspace_pin[0]],
            )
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

    def harness(self, path: Path) -> None:
        self.epc(path.parent.parent, "install")

    def edit_config(self, path: Path, **fields: object) -> None:
        config = json.loads((path / "epicycle.json").read_text())
        config.update(fields)
        (path / "epicycle.json").write_text(json.dumps(config, indent=2) + "\n")

    def pin(self, path: Path) -> tuple[str, str]:
        config = json.loads((path / "epicycle.json").read_text())
        return config["version"], config["commit"]

    def versions(self, path: Path) -> list[str]:
        folder = path.parent.parent / ".epicycle"
        return sorted(p.name for p in folder.iterdir()) if folder.is_dir() else []


class EpicycleTest(KitTest):
    def test_epc_install_writes_the_pin_fills_the_blocks_from_the_versions_folder_and_writes_the_shims(
        self,
    ) -> None:
        path = self.consumer("consumer-two", pin=("v0.9.0", KIT_FIRST), install=False)
        before = (path / "AGENTS.md").read_text()
        result = self.epc(path, "install")
        self.assertIn(f"installed v0.9.0 ({KIT_FIRST[:12]})", result.stdout)

        agents = (path / "AGENTS.md").read_text()
        self.assertEqual(
            block(agents, "block-one"),
            "\n" + (FIXTURES / "kit/blocks/block-one.md").read_text() + "\n",
        )
        self.assertEqual(without_blocks(agents), before)
        self.assertEqual(self.pin(path), ("v0.9.0", KIT_FIRST))
        self.assertEqual(self.versions(path), ["v0.9.0"])
        for name in hooks.NAMES:
            self.assertEqual((path / ".git" / "hooks" / name).read_text(), hooks.shim(name))
        self.assertEqual((path / "CLAUDE.md").read_text(), "@AGENTS.md\n")
        self.assertEqual(git("status", "--porcelain", cwd=path), "M AGENTS.md\n?? CLAUDE.md")

    def test_a_fixture_commit_runs_its_hooks_with_no_epc_on_the_callers_path(self) -> None:
        path = self.consumer()
        # The hooks run this checkout's epc, whose blocks/ lacks the fixture kit's blocks.
        (path / "AGENTS.md").write_text("# Consumer\n")
        commit(path, "chore: drop the blocks")
        env = isolated_env(dict(os.environ, PATH=restricted_path(self.dir / "path")))
        (path / "work.txt").write_text("work\n")
        git("add", "work.txt", cwd=path)
        refused = run(
            "git", "commit", "-qm", "an unconventional message", cwd=path, env=env, check=False
        )
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("commit message: header must be `type(scope): summary`", refused.stderr)
        run("git", "commit", "-qm", "feat: add work", cwd=path, env=env)
        self.assertEqual(git("log", "-1", "--format=%s", cwd=path), "feat: add work")

    def test_epc_install_unsets_core_hooks_path_prints_the_value_it_held_and_changes_agents_md_claude_md_and_epicycle_json_alone(
        self,
    ) -> None:
        path = self.consumer(install=False)
        git("config", "core.hooksPath", ".githooks", cwd=path)
        result = self.epc(path, "install", "v0.9.0")
        self.assertIn("unset core.hooksPath, which held .githooks", result.stdout)
        self.assertEqual(
            run(
                "git", "status", "--porcelain", "--untracked-files=all", cwd=path
            ).stdout.splitlines(),
            [" M AGENTS.md", " M CLAUDE.md", " M epicycle.json"],
        )
        self.assertEqual(run("git", "config", "core.hooksPath", cwd=path, check=False).stdout, "")

    def test_epc_install_in_a_repo_without_a_check_warns_and_installs(self) -> None:
        path = self.consumer(install=False)
        config = json.loads((path / "epicycle.json").read_text())
        del config["check"]
        (path / "epicycle.json").write_text(json.dumps(config, indent=2) + "\n")
        result = self.epc(path, "install", "v0.9.0")
        self.assertIn(f"installed v0.9.0 ({KIT_FIRST[:12]})", result.stdout)
        self.assertEqual(
            result.stderr,
            f"epc: warning: {path.name} holds no check; declare check.feature in its "
            "epicycle.json\n",
        )
        self.assertEqual(self.pin(path), ("v0.9.0", KIT_FIRST))

    def test_epc_install_without_a_version_pins_the_workspaces_version_in_a_checkout_holding_no_pin(
        self,
    ) -> None:
        path = self.consumer(install=False, workspace_pin=("v0.10.0", None))
        result = self.epc(path, "install")
        self.assertIn(f"installed v0.10.0 ({KIT_SECOND[:12]})", result.stdout)
        self.assertEqual(self.pin(path), ("v0.10.0", KIT_SECOND))
        self.assertEqual(
            block((path / "AGENTS.md").read_text(), "block-one"),
            "\n" + (FIXTURES / "kit-update/blocks/block-one.md").read_text() + "\n",
        )

    def test_epc_install_in_a_linked_worktree_off_the_layouts_places_pins_that_worktree_alone(
        self,
    ) -> None:
        for shape, (ws, worktree) in off_layout_worktrees(self.dir).items():
            with self.subTest(shape):
                data = json.loads((ws / "epicycle.json").read_text())
                (ws / "epicycle.json").write_text(
                    json.dumps(dict(data, version="v0.9.0", commit=KIT_FIRST))
                )
                primary = ws / "main" / "app"
                before = (
                    (ws / "epicycle.json").read_bytes(),
                    (primary / "epicycle.json").read_bytes(),
                )
                result = self.epc(worktree / "src", "install", "v0.10.0")
                self.assertIn(f"installed v0.10.0 ({KIT_SECOND[:12]})", result.stdout)
                self.assertEqual(self.pin(worktree), ("v0.10.0", KIT_SECOND))
                self.assertEqual(
                    ((ws / "epicycle.json").read_bytes(), (primary / "epicycle.json").read_bytes()),
                    before,
                )

    def test_epc_install_in_a_clone_inside_a_workspace_refuses_and_leaves_the_workspace_as_it_is(
        self,
    ) -> None:
        path = self.consumer()
        ws = path.parent.parent
        for folder in (ws / "tmp", ws / ".scratch"):
            with self.subTest(folder=folder.name):
                clone = folder / "foo"
                run("git", "clone", "-q", path, clone, cwd=self.dir)
                before = (ws / "epicycle.json").read_bytes(), (clone / "epicycle.json").read_bytes()
                result = self.epc(clone, "install", "v0.10.0", ok=False)
                self.assertEqual(
                    result.stderr,
                    f"epc install: {clone.resolve()} is no checkout of the workspace's repos: neither a primary "
                    "checkout nor a linked worktree of one; run `epc` in a checkout of the workspace, or at the "
                    "workspace root outside any checkout\n",
                )
                self.assertEqual(
                    ((ws / "epicycle.json").read_bytes(), (clone / "epicycle.json").read_bytes()),
                    before,
                )

    def test_epc_install_without_a_version_in_a_workspace_pinning_no_release_pins_the_newest_release(
        self,
    ) -> None:
        path = self.consumer("consumer-two", install=False, workspace_pin=None)
        result = self.epc(path, "install")
        self.assertIn(f"installed v0.10.0 ({KIT_SECOND[:12]})", result.stdout)
        self.assertEqual(self.pin(path), ("v0.10.0", KIT_SECOND))

    def test_epc_install_without_a_version_reinstalls_the_pin(self) -> None:
        path = self.consumer(workspace_pin=("v0.10.0", None))
        result = self.epc(path, "install")
        self.assertIn(f"installed v0.9.0 ({KIT_FIRST[:12]})", result.stdout)
        self.assertEqual(self.pin(path), ("v0.9.0", KIT_FIRST))
        self.assertEqual(git("status", "--porcelain", cwd=path), "")

    def test_epc_update_prints_the_release_notes_since_the_pin(self) -> None:
        path = self.consumer()
        result = self.epc(path, "update")
        self.assertTrue(
            result.stdout.endswith(
                "epc: release notes since v0.9.0; make the edits they name:\nv0.10.0:\n"
                "  - block-one names a third bullet\n  - skill-one adds reference.md\n"
            ),
            result.stdout,
        )
        self.assertNotIn("First release", result.stdout)

    def test_epc_update_moves_a_checkouts_pin_and_refills_its_blocks_from_the_new_versions_folder(
        self,
    ) -> None:
        path = self.consumer()
        result = self.epc(path, "update")
        self.assertIn(
            f"updated v0.9.0 ({KIT_FIRST[:12]}) to v0.10.0 ({KIT_SECOND[:12]})", result.stdout
        )
        self.assertEqual(self.pin(path), ("v0.10.0", KIT_SECOND))
        self.assertEqual(
            block((path / "AGENTS.md").read_text(), "block-one"),
            "\n" + (FIXTURES / "kit-update/blocks/block-one.md").read_text() + "\n",
        )
        self.epc(path, "doctor")

    def test_epc_update_fetches_the_new_versions_folder_and_leaves_the_old_one_in_place(
        self,
    ) -> None:
        path = self.consumer()
        folders = path.parent.parent / ".epicycle"
        old = tree(folders / "v0.9.0")
        self.epc(path, "update", "v0.10.0")
        self.assertEqual(self.versions(path), ["v0.10.0", "v0.9.0"])
        self.assertEqual(tree(folders / "v0.9.0"), old)
        self.assertEqual(
            (folders / "v0.10.0" / "blocks" / "block-one.md").read_text(),
            (FIXTURES / "kit-update/blocks/block-one.md").read_text(),
        )

    def test_epc_install_outside_a_workspace_refuses_naming_epc_convert(self) -> None:
        path = self.dir / "plain"
        run("git", "init", "-q", "-b", "main", path, cwd=self.dir)
        shutil.copytree(FIXTURES / "consumers" / "consumer", path, dirs_exist_ok=True)
        commit(path, "chore: start")
        for command in ("install", "update", "doctor"):
            with self.subTest(command=command):
                result = self.epc(path, command, ok=False)
                self.assertEqual(
                    result.stderr, f"epc {command}: runs inside a workspace; run `epc convert`\n"
                )
        self.assertEqual(git("status", "--porcelain", cwd=path), "")
        self.assertEqual(
            sorted(
                p.name
                for p in (path / ".git" / "hooks").iterdir()
                if not p.name.endswith(".sample")
            ),
            [],
        )

    def test_epc_install_refuses_a_repo_hook_of_its_own_and_writes_nothing(self) -> None:
        path = self.consumer(install=False)
        (path / ".git" / "hooks" / "pre-commit").write_text("#!/bin/sh\nexit 0\n")
        result = self.epc(path, "install", "v0.9.0", ok=False)
        self.assertIn("pre-commit is a hook of the repo's own; move it aside", result.stderr)
        self.assertEqual(git("status", "--porcelain", cwd=path), "")

    def test_epc_install_refuses_a_version_that_is_no_release(self) -> None:
        path = self.consumer(install=False)
        result = self.epc(path, "install", "main", ok=False)
        self.assertEqual(
            result.stderr, "epc install: main is not a release version (vMAJOR.MINOR.PATCH)\n"
        )
        self.assertEqual(git("status", "--porcelain", cwd=path), "")

    def test_install_into_a_config_with_an_inline_object_and_no_pin_keys_changes_only_the_pin_keys(
        self,
    ) -> None:
        path = self.consumer(install=False)
        fixture = (path / "epicycle.json").read_text()
        unpinned = fixture.replace('  "version": "",\n  "commit": "",\n', "")
        self.assertIn('"check": { "commit": "true", "feature": "true" }\n', unpinned)
        (path / "epicycle.json").write_text(unpinned)
        self.epc(path, "install", "v0.9.0")
        pinned = fixture.replace('"version": ""', '"version": "v0.9.0"').replace(
            '"commit": ""', f'"commit": "{KIT_FIRST}"'
        )
        self.assertEqual((path / "epicycle.json").read_text(), pinned)

    def test_epc_install_places_the_version_folder_from_the_tagged_commits_archive_and_caches_it(
        self,
    ) -> None:
        path = self.consumer(install=False)
        self.epc(path, "install", "v0.9.0")
        folder = path.parent.parent / ".epicycle" / "v0.9.0"
        for rel in ("blocks/block-one.md", "skills/skill-two/notes.md", "hooks/pre-commit"):
            self.assertEqual((folder / rel).read_bytes(), (FIXTURES / "kit" / rel).read_bytes())
        self.assertTrue((self.dir / "cache" / f"{KIT_FIRST}.tar.gz").is_file())

    def test_doctor_reads_the_version_folder_in_place_and_names_a_missing_one(self) -> None:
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
        for named in (
            f"the version folder {folder} is missing; run `epc install` at the workspace root",
            f"main/consumer: the version folder {folder} is missing; run `epc install` in the checkout",
        ):
            self.assertIn(f"epc doctor: {named}", result.stderr)

    def test_install_passes_and_doctor_names_the_locks_refusal_with_a_cache_that_cannot_be_written(
        self,
    ) -> None:
        path = self.consumer(install=False)
        blocked = self.dir / "cache-file"
        blocked.write_text("a file where the cache directory would go\n")
        self.env["EPICYCLE_CACHE"] = str(blocked)
        self.epc(path, "install", "v0.9.0")
        self.harness(path)
        lock = Path(os.path.realpath(blocked)) / "lock"
        result = self.epc(path, "doctor", ok=False)
        self.assertIn(
            f"epc doctor: the check lock refuses: epc: cannot write {lock}: ", result.stderr
        )
        self.assertIn(f"; allow writes to {lock}\n", result.stderr)
        self.assertIn("epc doctor: 1 failed\n", result.stderr)

    def test_doctor_names_a_missing_or_non_string_version_without_failing_itself(self) -> None:
        path = self.consumer()
        for fields, named in (
            (None, "epicycle.json: version is required"),
            (1, "epicycle.json: version must be a string"),
        ):
            with self.subTest(version=fields):
                config = json.loads((path / "epicycle.json").read_text())
                config.pop("version", None)
                if fields is not None:
                    config["version"] = fields
                (path / "epicycle.json").write_text(json.dumps(config))
                result = self.epc(path, "doctor", ok=False)
                self.assertIn(named, result.stderr)
                self.assertNotIn("Traceback", result.stderr)

    def test_doctor_falls_back_to_the_remote_for_an_unreadable_tag_cache_entry(self) -> None:
        path = self.consumer()
        [entry] = (self.dir / "cache").glob("*-v0.9.0.commit")
        for corrupt in (
            lambda: entry.write_bytes(b"\xff\xfe"),
            lambda: (entry.unlink(), entry.mkdir()),
        ):
            with self.subTest():
                corrupt()
                result = self.epc(path, "doctor")
                self.assertNotIn("Traceback", result.stderr)

    def test_doctor_names_a_version_whose_tag_points_at_another_commit(self) -> None:
        path = self.consumer()
        self.edit_config(path, version="v0.10.0")
        result = self.epc(path, "doctor", ok=False)
        self.assertIn(
            f"epicycle.json: v0.10.0 points at {KIT_SECOND[:12]}, but epicycle.json pins {KIT_FIRST[:12]}",
            result.stderr,
        )

    def test_install_refuses_a_pin_whose_tag_points_at_another_commit(self) -> None:
        path = self.consumer(pin=("v0.9.0", KIT_SECOND), install=False)
        result = self.epc(path, "install", ok=False)
        self.assertIn(
            f"v0.9.0 points at {KIT_FIRST[:12]}, but epicycle.json pins {KIT_SECOND[:12]}",
            result.stderr,
        )
        self.assertEqual(self.versions(path), [])

    def test_install_refuses_an_archive_holding_another_commit(self) -> None:
        path = self.consumer(install=False)
        swapped = self.dir / "swapped"
        swapped.mkdir()
        shutil.copy(ARCHIVES / f"{KIT_SECOND}.tar.gz", swapped / f"{KIT_FIRST}.tar.gz")
        self.env["EPICYCLE_ARCHIVE"] = f"file://{swapped}/{{commit}}.tar.gz"
        result = self.epc(path, "install", "v0.9.0", ok=False)
        self.assertIn(f"archive for {KIT_FIRST[:12]} holds commit {KIT_SECOND[:12]}", result.stderr)
        self.assertEqual(self.versions(path), [])
        self.assertEqual(git("status", "--porcelain", cwd=path), "")

    def test_install_refuses_a_marker_naming_no_kit_block_and_writes_nothing(self) -> None:
        path = self.consumer(install=False)
        with open(path / "CLAUDE.md", "a") as f:
            f.write("<!-- epicycle:block-nine -->\n<!-- epicycle:block-nine -->\n")
        result = self.epc(path, "install", "v0.9.0", ok=False)
        self.assertIn("CLAUDE.md: kit v0.9.0 has no block block-nine", result.stderr)
        self.assertEqual(git("status", "--porcelain", cwd=path), "M CLAUDE.md")
        self.assertFalse((path / ".git" / "hooks" / "pre-commit").exists())

    def test_doctor_passes_on_an_installed_consumer(self) -> None:
        path = self.consumer()
        result = self.epc(path, "doctor")
        self.assertIn(f"epc doctor: v0.9.0 ({KIT_FIRST[:12]}) ok", result.stdout)

    def test_epc_doctor_names_a_stale_block_and_an_invalid_config(self) -> None:
        path = self.consumer()
        agents = (path / "AGENTS.md").read_text()
        (path / "AGENTS.md").write_text(agents.replace("second bullet", "third bullet"))
        self.edit_config(path, checkout={"setup": ""})
        result = self.epc(path, "doctor", ok=False)
        for named in (
            "block block-one differs from",
            "epicycle.json: checkout.setup must be a non-empty string",
        ):
            self.assertIn(named, result.stderr)
        self.assertIn("epc doctor: 2 failed", result.stderr)

    def test_doctor_names_each_invalid_config(self) -> None:
        path = self.consumer()
        cases = {
            "{": "epicycle.json is not valid JSON",
            '{"version": "v0.9.0", "check": []}': "epicycle.json: check must be a command or an object",
            json.dumps(
                {"check": "true", "skils": []}
            ): "epicycle.json: unknown field 'skils'; epicycle.json holds version, commit, check, checkout",
        }
        for text, named in cases.items():
            with self.subTest(text=text):
                (path / "epicycle.json").write_text(text)
                self.assertIn(named, self.epc(path, "doctor", ok=False).stderr)
        git("-c", "core.hooksPath=/dev/null", "checkout", "epicycle.json", cwd=path)
        for fields, named in (
            ({"commit": "abc"}, "commit must be a full 40-character commit id"),
            ({"check": {"skip": "true"}}, "unknown field 'check.skip'"),
            ({"check": ""}, "check must be a command or an object"),
            ({"checkout": {"setup": ""}}, "checkout.setup must be a non-empty string"),
        ):
            with self.subTest(fields=fields):
                git("-c", "core.hooksPath=/dev/null", "checkout", "epicycle.json", cwd=path)
                self.edit_config(path, **fields)
                self.assertIn(named, self.epc(path, "doctor", ok=False).stderr)

    def test_epc_doctor_names_a_gate_field_as_an_unknown_field_as_it_names_any_field_outside_the_schema(
        self,
    ) -> None:
        path = self.consumer()
        self.edit_config(path, gate={"command": "true"}, extra=True)
        stderr = self.epc(path, "doctor", ok=False).stderr
        for field in ("gate", "extra"):
            self.assertIn(
                f"epc doctor: main/consumer: epicycle.json: unknown field '{field}'; epicycle.json holds "
                "version, commit, check, checkout\n",
                stderr,
            )
        self.assertIn("epc doctor: 2 failed", stderr)

    def test_doctor_passes_after_a_formatter_rewrites_a_block(self) -> None:
        path = self.consumer()
        agents = (path / "AGENTS.md").read_text()
        (path / "AGENTS.md").write_text(with_block(agents, "block-one", FORMATTED_BLOCK_ONE))
        self.epc(path, "doctor")

    def test_doctor_fails_naming_the_block_when_a_word_in_it_changes(self) -> None:
        path = self.consumer()
        agents = (path / "AGENTS.md").read_text()
        reworded = FORMATTED_BLOCK_ONE.replace("second bullet", "third bullet")
        (path / "AGENTS.md").write_text(with_block(agents, "block-one", reworded))
        line = agents.split("\n").index("<!-- epicycle:block-one -->") + 1
        result = self.epc(path, "doctor", ok=False)
        self.assertIn(
            f"AGENTS.md:{line}: block block-one differs from kit commit {KIT_FIRST[:12]} at word 16: "
            '"second" in the kit, "third" here',
            result.stderr,
        )

    def test_doctor_fails_naming_the_block_when_an_identifier_in_a_code_span_or_a_word_changes(
        self,
    ) -> None:
        path = self.consumer()
        agents = (path / "AGENTS.md").read_text()
        for old, new, kit, here in (
            ("`code_span`", "`codespan`", "`code_span`.", "`codespan`."),
            ("beta\\_gamma", "betagamma", "beta_gamma", "betagamma"),
        ):
            with self.subTest(new=new):
                self.assertIn(old, FORMATTED_BLOCK_ONE)
                (path / "AGENTS.md").write_text(
                    with_block(agents, "block-one", FORMATTED_BLOCK_ONE.replace(old, new))
                )
                result = self.epc(path, "doctor", ok=False)
                self.assertIn("block block-one differs", result.stderr)
                self.assertIn(f'"{kit.rstrip(".")}', result.stderr)
                self.assertIn(f'"{here.rstrip(".")}', result.stderr)

    def test_install_and_update_keep_a_reformatted_block_byte_for_byte_and_rewrite_a_reworded_one(
        self,
    ) -> None:
        path = self.consumer()
        two = (
            "Fixture block two: one paragraph the kit owns, whose default is `git worktree add`, and\n"
            "whose other command is `git worktree remove`.\n\n"
        )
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
        self.assertEqual(
            block((path / "AGENTS.md").read_text(), "block-one"),
            "\n" + (FIXTURES / "kit-update/blocks/block-one.md").read_text() + "\n",
        )

        (path / "CLAUDE.md").write_text(claude.replace("other command", "second command"))
        self.epc(path, "install")
        self.assertEqual(
            block((path / "CLAUDE.md").read_text(), "block-two"),
            "\n" + (FIXTURES / "kit/blocks/block-two.md").read_text() + "\n",
        )
        self.epc(path, "doctor")

    def test_the_block_epc_install_rewrites_holds_a_blank_line_after_its_opening_marker_and_before_its_closing_marker(
        self,
    ) -> None:
        path = self.consumer()
        agents = (path / "AGENTS.md").read_text()
        (path / "AGENTS.md").write_text(with_block(agents, "block-one", "Stale words.\n"))
        self.epc(path, "install")
        inner = block((path / "AGENTS.md").read_text(), "block-one")
        self.assertTrue(inner.startswith("\n## Block one"), inner)
        self.assertTrue(inner.endswith("| 2 |\n\n"), inner)

    def test_the_block_epc_update_rewrites_holds_a_blank_line_after_its_opening_marker_and_before_its_closing_marker(
        self,
    ) -> None:
        path = self.consumer()
        self.epc(path, "update", "v0.10.0")
        inner = block((path / "AGENTS.md").read_text(), "block-one")
        self.assertTrue(inner.startswith("\n"), inner)
        self.assertTrue(inner.endswith("\n\n"), inner)

    def test_install_and_doctor_name_a_file_holding_a_marker_that_is_not_utf_8(self) -> None:
        path = self.consumer()
        (path / "notes.md").write_bytes(
            b"caf\xe9\n<!-- epicycle:block-two -->\n<!-- epicycle:block-two -->\n"
        )
        named = "notes.md: holds a block marker but is not valid UTF-8 (invalid continuation byte at byte 3)"
        for command in ("doctor", "install"):
            with self.subTest(command=command):
                result = self.epc(path, command, ok=False)
                self.assertIn(named, result.stderr)
                self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(git("status", "--porcelain", cwd=path), "?? notes.md")

    def test_install_and_doctor_leave_markers_in_code_blocks_alone(self) -> None:
        path = self.consumer(install=False)
        examples = (
            "```markdown\n<!-- epicycle:block-one -->\n```\n\n"
            "~~~~\n<!-- epicycle:block-two -->\n```\n<!-- epicycle:block-two -->\n~~~~\n\n"
            "    <!-- epicycle:block-one -->\n    <!-- epicycle:block-one -->\n"
        )
        with open(path / "CLAUDE.md", "a") as f:
            f.write("\n" + examples)
        commit(path, "docs: marker examples")
        self.epc(path, "install", "v0.9.0")
        self.assertTrue((path / "CLAUDE.md").read_text().endswith("\n" + examples))
        self.harness(path)
        self.epc(path, "doctor")

    def test_epc_doctor_passes_on_an_agents_md_holding_a_workflow_section_of_the_projects_own(
        self,
    ) -> None:
        path = self.consumer()
        agents = (path / "AGENTS.md").read_text()
        (path / "AGENTS.md").write_text(
            f"{agents}\n## Workflow\n\n- **Spec**: `docs/spec.md`.\n- **Gates**: `true`.\n"
        )
        result = self.epc(path, "doctor")
        self.assertEqual(result.stderr, "")

    def test_doctor_compares_code_spans_across_line_breaks_in_either_text(self) -> None:
        path = self.consumer()
        claude = (path / "CLAUDE.md").read_text()
        rewrapped = (
            "Fixture block two: one paragraph the kit owns, whose default is `git worktree add`, and whose other\n"
            "command is `git worktree\nremove`.\n"
        )
        (path / "CLAUDE.md").write_text(with_block(claude, "block-two", rewrapped))
        self.epc(path, "doctor")
        (path / "CLAUDE.md").write_text(
            with_block(claude, "block-two", rewrapped.replace("worktree add", "worktree move"))
        )
        result = self.epc(path, "doctor", ok=False)
        self.assertIn("block block-two differs from kit commit", result.stderr)
        self.assertIn('"`git worktree add`" in the kit, "`git worktree move`" here', result.stderr)

    def test_doctor_reads_markers_after_a_line_opening_with_an_inline_triple_backtick_span(
        self,
    ) -> None:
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

    def test_update_moves_the_consumer_between_two_kit_releases_and_keeps_project_text_outside_the_markers(
        self,
    ) -> None:
        path = self.consumer()
        agents = (
            (path / "AGENTS.md")
            .read_text()
            .replace("Project text before", "Project text, edited, before")
        )
        (path / "AGENTS.md").write_text(agents + "\nProject text added at the end.\n")
        commit(path, "docs: project edits")
        outside = {
            name: without_blocks((path / name).read_text()) for name in ("AGENTS.md", "CLAUDE.md")
        }

        result = self.epc(path, "update", "v0.10.0")
        self.assertIn(
            f"updated v0.9.0 ({KIT_FIRST[:12]}) to v0.10.0 ({KIT_SECOND[:12]})", result.stdout
        )
        self.assertEqual(self.pin(path), ("v0.10.0", KIT_SECOND))
        self.assertEqual(
            block((path / "AGENTS.md").read_text(), "block-one"),
            "\n" + (FIXTURES / "kit-update/blocks/block-one.md").read_text() + "\n",
        )
        for name, text in outside.items():
            self.assertEqual(without_blocks((path / name).read_text()), text)
        self.epc(path, "doctor")

    def test_epc_doctor_names_a_stale_marked_block_in_a_file_under_a_checkouts_epicycle_folder_as_it_names_any_other(
        self,
    ) -> None:
        path = self.consumer()
        (path / ".epicycle").mkdir()
        (path / ".epicycle" / "notes.md").write_text(
            "<!-- epicycle:block-one -->\nstale text\n<!-- epicycle:block-one -->\n"
        )
        result = self.epc(path, "doctor", ok=False)
        self.assertIn(
            f"epc doctor: main/consumer: .epicycle/notes.md:1: block block-one differs from kit commit "
            f"{KIT_FIRST[:12]}",
            result.stderr,
        )

    def test_epc_doctor_names_a_pin_whose_version_is_its_commit_with_the_fix_epc_update_version(
        self,
    ) -> None:
        path = self.consumer()
        self.edit_config(path, version=KIT_FIRST, commit=KIT_FIRST)
        result = self.epc(path, "doctor", ok=False)
        self.assertIn(
            f"epc doctor: main/consumer: epicycle.json: {KIT_FIRST} is not a release version "
            "(vMAJOR.MINOR.PATCH); run `epc update <version>`\n",
            result.stderr,
        )

    def test_epc_update_with_a_version_moves_a_pin_whose_version_is_no_release_version(
        self,
    ) -> None:
        path = self.consumer()
        self.edit_config(path, version=KIT_FIRST, commit=KIT_FIRST)
        commit(path, "chore: pin a commit")
        result = self.epc(path, "update", "v0.10.0")
        self.assertIn(
            f"updated {KIT_FIRST} ({KIT_FIRST[:12]}) to v0.10.0 ({KIT_SECOND[:12]})", result.stdout
        )
        self.assertEqual(self.pin(path), ("v0.10.0", KIT_SECOND))

    def test_doctor_leaves_blocks_of_a_nested_consumer_to_that_consumer(self) -> None:
        path = self.consumer()
        nested = path / "fixtures" / "inner"
        nested.mkdir(parents=True)
        (nested / "epicycle.json").write_text("{}\n")
        (nested / "AGENTS.md").write_text(
            "<!-- epicycle:block-nine -->\nits own text\n<!-- epicycle:block-nine -->\n"
        )
        self.epc(path, "doctor")

    def test_epc_install_in_a_feature_worktree_pins_that_checkout_alone(self) -> None:
        path = self.consumer()
        feature = path.parent.parent / "feat-kit" / path.name
        git(
            "-c",
            "core.hooksPath=/dev/null",
            "worktree",
            "add",
            "-q",
            "-b",
            "feat/kit",
            feature,
            cwd=path,
        )
        self.epc(feature, "update", "v0.10.0")
        self.assertEqual(self.pin(feature), ("v0.10.0", KIT_SECOND))
        self.assertEqual(self.pin(path), ("v0.9.0", KIT_FIRST))


class DefaultVersionTest(KitTest):
    def test_update_without_a_version_on_the_newest_release_says_so_and_leaves_the_checkout_unchanged(
        self,
    ) -> None:
        path = self.consumer()
        self.epc(path, "update", "v0.10.0")
        commit(path, "chore: update epicycle")
        result = self.epc(path, "update")
        self.assertEqual(
            result.stdout, f"epc: already on the newest release v0.10.0 ({KIT_SECOND[:12]})\n"
        )
        self.assertEqual(git("status", "--porcelain", cwd=path), "")

    def test_epc_update_without_a_version_refuses_a_pin_whose_version_is_no_release_version_naming_the_pinned_value_and_epc_update_version_and_changes_no_file(
        self,
    ) -> None:
        path = self.consumer()
        self.edit_config(path, version=KIT_SECOND, commit=KIT_SECOND)
        commit(path, "chore: pin a commit")
        before = tree(path.parent.parent)
        result = self.epc(path, "update", ok=False)
        self.assertEqual(
            (result.stdout, result.stderr),
            (
                "",
                f"epc update: epicycle.json pins {KIT_SECOND}, which is no release version (vMAJOR.MINOR.PATCH); "
                "run `epc update <version>`\n",
            ),
        )
        self.assertEqual(tree(path.parent.parent), before)

    def test_epc_install_without_a_version_refuses_a_pin_whose_version_is_no_release_version_naming_epc_update_version(
        self,
    ) -> None:
        path = self.consumer()
        self.edit_config(path, version=KIT_FIRST, commit=KIT_FIRST)
        commit(path, "chore: pin a commit")
        before = tree(path.parent.parent)
        result = self.epc(path, "install", ok=False)
        self.assertEqual(
            (result.stdout, result.stderr),
            (
                "",
                f"epc install: epicycle.json pins {KIT_FIRST}, which is no release version (vMAJOR.MINOR.PATCH); "
                "run `epc update <version>`\n",
            ),
        )
        self.assertEqual(tree(path.parent.parent), before)

    def test_update_without_a_version_refuses_a_consumer_with_no_valid_pin_or_a_pin_past_the_newest_release(
        self,
    ) -> None:
        with self.subTest(pin="none"):
            path = self.consumer(install=False, ws="unpinned")
            result = self.epc(path, "update", ok=False)
            self.assertEqual(
                result.stderr,
                "epc update: epicycle.json: version is required; run `epc install`\n"
                "epc update: epicycle.json: commit is required; run `epc install`\n",
            )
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
            self.assertIn(
                f"epicycle.json pins v0.11.0, past v0.10.0, the newest release of {REMOTE}",
                result.stderr,
            )
            self.assertEqual(self.versions(path), ["v0.9.0"])

    def test_an_explicit_version_still_pins_it(self) -> None:
        path = self.consumer()
        self.epc(path, "update", "v0.10.0")
        result = self.epc(path, "update", "v0.9.0")
        self.assertIn(
            f"updated v0.10.0 ({KIT_SECOND[:12]}) to v0.9.0 ({KIT_FIRST[:12]})", result.stdout
        )
        self.assertNotIn("release notes", result.stdout)
        self.assertEqual(self.pin(path), ("v0.9.0", KIT_FIRST))
        self.epc(path, "install", "v0.10.0")
        self.assertEqual(self.pin(path), ("v0.10.0", KIT_SECOND))

    def test_a_version_without_its_v_pins_the_tag(self) -> None:
        path = self.consumer()
        result = self.epc(path, "update", "0.10.0")
        self.assertIn(
            f"updated v0.9.0 ({KIT_FIRST[:12]}) to v0.10.0 ({KIT_SECOND[:12]})", result.stdout
        )
        self.assertEqual(self.pin(path), ("v0.10.0", KIT_SECOND))

    def test_a_default_version_is_refused_by_a_remote_without_a_release(self) -> None:
        pinned = self.consumer(ws="pinned")
        unpinned = self.consumer(install=False, ws="unpinned", workspace_pin=None)
        remote = self.dir / "remote.git"
        run("git", "clone", "-q", "--bare", "--no-tags", KIT, remote, cwd=self.dir)
        self.env["EPICYCLE_REMOTE"] = str(remote)
        result = self.epc(unpinned, "install", ok=False)
        self.assertIn(
            f"{remote} has no release (vMAJOR.MINOR.PATCH tag); pass a version", result.stderr
        )
        self.assertEqual(self.versions(unpinned), [])
        result = self.epc(pinned, "update", ok=False)
        self.assertIn(
            f"{remote} has no release (vMAJOR.MINOR.PATCH tag); pass a version", result.stderr
        )
        self.assertEqual(git("status", "--porcelain", cwd=pinned), "")


class HostTest(KitTest):
    def setUp(self) -> None:
        super().setUp()
        # git, python3 and a gh that logs each call, the only tools on PATH.
        self.bin = self.dir / "bin"
        self.bin.mkdir()
        for name, target in (
            ("git", shutil.which("git", path=ENV.get("PATH"))),
            ("python3", os.path.realpath(sys.executable)),
        ):
            assert target is not None
            os.symlink(target, self.bin / name)
        self.env["PATH"] = str(self.bin)
        self.log = self.dir / "gh.log"
        gh = self.bin / "gh"
        gh.write_text(f'#!/bin/sh\nprintf "%s\\n" "$*" >> "{self.log}"\n')
        gh.chmod(0o755)

    def test_epc_install_runs_no_gh_label_command(self) -> None:
        path = self.consumer("consumer-two", install=False)
        git("remote", "add", "origin", "https://github.com/example/project.git", cwd=path)
        result = self.epc(path, "install", "v0.9.0")
        self.assertNotIn("label", result.stdout)
        self.assertFalse(self.log.exists())


if __name__ == "__main__":
    unittest.main()
