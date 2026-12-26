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
from test_tracking import HostCase

ROOT = Path(__file__).resolve().parent.parent
EPC = ROOT / "bin" / "epc"
FIXTURES = ROOT / "tests" / "fixtures"
GITCONFIG = FIXTURES / "gitconfig"
sys.path.insert(0, str(ROOT / "lib"))
from epicycle import check  # noqa: E402
from epicycle import config as kit_config  # noqa: E402
from epicycle import hooks  # noqa: E402
from epicycle import install as kit_install  # noqa: E402
from epicycle import launcher  # noqa: E402
from epicycle import notes  # noqa: E402
from epicycle import workspace as kit_workspace  # noqa: E402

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


# What an agent's harness sets, by which a command the user alone runs refuses.
AGENT_SESSION = ("CLAUDECODE", "CODEX_SESSION_ID", "CODEX_THREAD_ID")


def isolated_env(environ: Mapping[str, str]) -> dict[str, str]:
    env = {
        k: v
        for k, v in environ.items()
        if not k.startswith(("GIT_", "EPICYCLE_"))
        and k not in ("PYTHONDONTWRITEBYTECODE", "CLAUDE_PROJECT_DIR", *AGENT_SESSION)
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


def epc_branch(primary: str | Path, branch: str, at: str = "HEAD") -> None:
    """A local branch at the commit at that holds a start commit, as add leaves one."""
    git("branch", "-q", branch, at, cwd=primary)
    start = git("rev-parse", f"refs/heads/{branch}", cwd=primary)
    git("config", f"branch.{branch}.epicycleStart", start, cwd=primary)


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


def update_worktree(path: Path) -> Path:
    """A worktree of the primary checkout path, on the branch chore/update."""
    worktree = path.parent.parent / "chore/update" / path.name
    add = ("worktree", "add", "-q", "-b", "chore/update", worktree)
    git("-c", "core.hooksPath=/dev/null", *add, cwd=path)
    return worktree


def merge_update(path: Path) -> None:
    """Commits what update_worktree's checkout of path holds and fast-forwards path to it."""
    commit(path.parent.parent / "chore/update" / path.name, "chore: update epicycle")
    git("merge", "-q", "--ff-only", "chore/update", cwd=path)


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


TEMPLATE: Path | None = None


def template() -> Path:
    """The folder holding ws/ and cache/ that a test copies,
    built at the first call under TMP, and again once that is gone.
    Its workspace root holds no harness: a harness names the lock folder of its cache.
    """
    global TEMPLATE
    if TEMPLATE is None or not TEMPLATE.is_dir():
        builder = KitTest()
        builder.dir = TMP.resolve() / "template"
        builder.dir.mkdir()
        builder.env = served(REMOTE, ARCHIVES, builder.dir / "cache")
        ws = builder.consumer().parent.parent
        for item in ws.iterdir():
            if item.name in ("epicycle.json", "main", ".epicycle"):
                continue
            if item.is_dir() and not item.is_symlink():
                shutil.rmtree(item)
            else:
                item.unlink()
        TEMPLATE = builder.dir
    return TEMPLATE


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
        ws, worktree = off_layout_worktrees(self.dir)["inside the primary"]
        data = json.loads((ws / "epicycle.json").read_text())
        (ws / "epicycle.json").write_text(
            json.dumps(dict(data, version="v0.9.0", commit=KIT_FIRST))
        )
        primary = ws / "main" / "app"
        before = (ws / "epicycle.json").read_bytes(), (primary / "epicycle.json").read_bytes()
        result = self.epc(worktree / "src", "install", "v0.10.0")
        self.assertIn(f"installed v0.10.0 ({KIT_SECOND[:12]})", result.stdout)
        self.assertEqual(self.pin(worktree), ("v0.10.0", KIT_SECOND))
        self.assertEqual(
            ((ws / "epicycle.json").read_bytes(), (primary / "epicycle.json").read_bytes()), before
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

    def test_epc_update_without_a_version_moves_the_pin_and_blocks_to_the_newest_release(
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
        folders = path.parent.parent / ".epicycle"
        old = tree(folders / "v0.9.0")
        updated = update_worktree(path)

        result = self.epc(updated, "update")

        with self.subTest("names the move"):
            self.assertIn(
                f"updated v0.9.0 ({KIT_FIRST[:12]}) to v0.10.0 ({KIT_SECOND[:12]})", result.stdout
            )
        with self.subTest("ends on the release notes since the pin"):
            self.assertTrue(
                result.stdout.endswith(
                    "epc: release notes since v0.9.0; make the edits they name:\nv0.10.0:\n"
                    "  - block-one names a third bullet\n  - skill-one adds reference.md\n"
                ),
                result.stdout,
            )
            self.assertNotIn("First release", result.stdout)
        with self.subTest("moves the pin"):
            self.assertEqual(self.pin(updated), ("v0.10.0", KIT_SECOND))
        with self.subTest("refills the block from the new release"):
            self.assertEqual(
                block((updated / "AGENTS.md").read_text(), "block-one"),
                "\n" + (FIXTURES / "kit-update/blocks/block-one.md").read_text() + "\n",
            )
        with self.subTest("keeps the project text outside the markers"):
            for name, text in outside.items():
                self.assertEqual(without_blocks((updated / name).read_text()), text)
        with self.subTest("fetches the new version folder beside the old one"):
            self.assertEqual(self.versions(path), ["v0.10.0", "v0.9.0"])
            self.assertEqual(tree(folders / "v0.9.0"), old)
            self.assertEqual(
                (folders / "v0.10.0" / "blocks" / "block-one.md").read_text(),
                (FIXTURES / "kit-update/blocks/block-one.md").read_text(),
            )
        with self.subTest("changes the blocks and the pin alone"):
            self.assertEqual(
                git("status", "--porcelain", cwd=updated), "M AGENTS.md\n M epicycle.json"
            )
        with self.subTest("leaves a checkout doctor passes"):
            merge_update(path)
            self.epc(path, "doctor")

    def test_epc_install_outside_a_workspace_refuses_naming_epc_setup(self) -> None:
        path = self.dir / "plain"
        run("git", "init", "-q", "-b", "main", path, cwd=self.dir)
        shutil.copytree(FIXTURES / "consumers" / "consumer", path, dirs_exist_ok=True)
        commit(path, "chore: start")
        for command in ("install", "update", "doctor"):
            with self.subTest(command=command):
                result = self.epc(path, command, ok=False)
                word = "failed: " if command == "doctor" else ""
                self.assertEqual(
                    result.stderr,
                    f"epc {command}: {word}runs inside a workspace; run `epc setup`\n",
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
        result = self.epc(path, "doctor")
        with self.subTest("passes with only the folder"):
            self.assertIn(f"epc doctor: ok: v0.9.0 ({KIT_FIRST[:12]})", result.stdout)
        shutil.rmtree(path.parent.parent / ".epicycle")
        folder = (path.parent.parent / ".epicycle" / "v0.9.0").resolve()
        result = self.epc(path, "doctor", ok=False)
        with self.subTest("names the missing folder"):
            named = [line for line in result.stderr.splitlines() if str(folder) in line]
            self.assertEqual(len(named), 2, result.stderr)
            self.assertIn("main/consumer: ", named[1])
            for line in named:
                self.assertIn("`epc sync`", line)

    def test_install_passes_and_doctor_names_the_locks_refusal_with_a_cache_that_cannot_be_written(
        self,
    ) -> None:
        path = self.consumer(pin=("v0.9.0", KIT_FIRST), install=False)
        blocked = self.dir / "cache-file"
        blocked.write_text("a file where the cache directory would go\n")
        self.env["EPICYCLE_CACHE"] = str(blocked)
        self.epc(path, "install", "v0.9.0")
        self.harness(path)
        lock = Path(os.path.realpath(blocked)) / "lock"
        result = self.epc(path, "doctor", ok=False)
        self.assertIn(
            f"epc doctor: failed: the check lock refuses: epc: cannot write {lock}: ", result.stderr
        )
        self.assertIn(f"; allow writes to {lock}\n", result.stderr)
        self.assertEqual(result.stderr.count("epc doctor: failed: "), 1)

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

    def test_epc_doctor_names_a_stale_block_and_an_invalid_config(self) -> None:
        path = self.consumer()
        agents = (path / "AGENTS.md").read_text()
        (path / "AGENTS.md").write_text(agents.replace("second bullet", "third bullet"))
        self.edit_config(path, checkout={"setup": ""})
        result = self.epc(path, "doctor", ok=False)
        for named in (
            "AGENTS.md:",
            "block block-one differs from",
            "task worktree of consumer",
            "epicycle.json: checkout.setup must be a non-empty string",
        ):
            self.assertIn(named, result.stderr)
        self.assertEqual(result.stderr.count("epc doctor: failed: "), 2)

    def test_doctor_names_a_config_it_cannot_read_or_check_without_a_traceback(self) -> None:
        path = self.consumer()
        for text, named in (
            ("{", "epicycle.json is not valid JSON"),
            ('{"version": 1}', "epicycle.json: version must be a string"),
            (
                '{"check": "true"}',
                "epicycle.json: version is required; run `epc install` in a task worktree of consumer",
            ),
        ):
            with self.subTest(text=text):
                (path / "epicycle.json").write_text(text)
                result = self.epc(path, "doctor", ok=False)
                self.assertIn(named, result.stderr)
                self.assertNotIn("Traceback", result.stderr)

    def test_epc_doctor_names_a_field_outside_the_schema_as_unknown(self) -> None:
        path = self.consumer()
        self.edit_config(path, extra=True)
        stderr = self.epc(path, "doctor", ok=False).stderr
        self.assertIn(
            "epc doctor: failed: main/consumer: epicycle.json: unknown field 'extra'; epicycle.json holds "
            f"{', '.join(kit_config.field_names(kit_config.CHECKOUT_FIELDS))}\n",
            stderr,
        )
        self.assertEqual(stderr.count("epc doctor: failed: "), 1)

    def test_doctor_fails_naming_the_block_when_a_word_in_it_changes(self) -> None:
        path = self.consumer()
        agents = (path / "AGENTS.md").read_text()
        reworded = FORMATTED_BLOCK_ONE.replace("second bullet", "third bullet")
        (path / "AGENTS.md").write_text(with_block(agents, "block-one", reworded))
        line = agents.split("\n").index("<!-- epicycle:block-one -->") + 1
        result = self.epc(path, "doctor", ok=False)
        self.assertIn(
            f"AGENTS.md:{line}: block block-one differs from kit commit {KIT_FIRST[:12]} at word 16: "
            '"second" in the kit, "third" here; run `epc install` in a task worktree of consumer',
            result.stderr,
        )

    def test_install_and_update_keep_a_reformatted_block_byte_for_byte_and_rewrite_a_reworded_one(
        self,
    ) -> None:
        primary = self.consumer()
        path = update_worktree(primary)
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
        merge_update(primary)
        self.epc(primary, "doctor")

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

    def test_epc_update_with_a_version_moves_a_pin_whose_version_is_no_release_version(
        self,
    ) -> None:
        path = update_worktree(self.consumer())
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
        feature = path.parent.parent / "feat/kit" / path.name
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
        self.epc(feature, "doctor")


class WorkFolderTest(HostCase):
    def folder(self, name: str) -> Path:
        path = self.ws / ".notes" / name
        path.mkdir(parents=True)
        (path / "report.md").write_text("report\n")
        return path

    def test_epc_sync_deletes_the_folders_of_closed_issues_and_merged_prs_alone(self) -> None:
        self.host.repo("owner/repo-2")
        self.workspace("repo", "repo-2")
        for number in (1, 2, 8, 9):
            self.host.issue("owner/repo", number, "alice", state="closed")
        self.host.issue("owner/repo-2", 1, "alice", state="closed")
        self.host.pull("owner/repo", 3, "alice", merged=True)
        self.host.issue("owner/repo", 4, "alice")
        self.host.deny("/repos/owner/repo/issues/6", 500)
        outside = self.ws / "outside"
        outside.mkdir()
        (outside / "kept.md").write_text("kept\n")
        gone = [self.folder("repo-1"), self.folder("repo-3"), self.folder("repo-2-1")]
        (gone[0] / "link").symlink_to(outside)
        stays = [
            self.folder(name)
            for name in (
                "repo-4",
                "repo-5",
                "repo-6",
                "repo-02",
                "repo-2x",
                "other-2",
                "repo",
                "repo-2",
            )
        ]
        notes = self.ws / ".notes"
        (notes / "repo-8").write_text("a file\n")
        (notes / "repo-9").symlink_to(outside)
        stays += [notes / "repo-8", notes / "repo-9", outside / "kept.md"]

        run = self.epc("sync", ok=False)
        self.assertEqual([path for path in gone if path.exists()], [], run.stdout + run.stderr)
        self.assertEqual([path for path in stays if not path.exists()], [])
        for path, value in zip(gone, ("owner/repo#1", "owner/repo#3", "owner/repo-2#1")):
            line = next(line for line in run.stdout.splitlines() if str(path) in line)
            self.assertIn(value, line)
        self.assertIn("owner/repo#6", run.stderr)
        self.assertNotIn("Traceback", run.stderr)

    def test_epc_sync_keeps_the_working_files_behind_a_notes_folder_that_is_a_link(self) -> None:
        self.workspace("repo")
        self.host.issue("owner/repo", 1, "alice", state="closed")
        elsewhere = self.ws / "elsewhere"
        (elsewhere / "repo-1").mkdir(parents=True)
        (self.ws / ".notes").symlink_to(elsewhere)
        self.epc("sync")
        self.assertTrue((elsewhere / "repo-1").is_dir())

    @unittest.skipIf(os.geteuid() == 0, "root reads a folder of mode 0")
    def test_epc_sync_names_a_notes_folder_it_cannot_read_and_goes_on(self) -> None:
        self.workspace("repo")
        self.host.issue("owner/repo", 1, "alice", state="closed")
        notes, locked = self.ws / ".notes", self.ws / "locked"
        (locked / "inside").mkdir(parents=True)
        notes.mkdir()
        (notes / "repo-1").symlink_to(locked / "inside")
        locked.chmod(0)
        self.addCleanup(locked.chmod, 0o700)
        with self.subTest("a link into a folder that takes no search stays"):
            run = self.epc("sync")
            self.assertTrue((notes / "repo-1").is_symlink(), run.stdout + run.stderr)
        for mode in (0, 0o600):
            with self.subTest(mode=oct(mode)):
                notes.chmod(mode)
                self.addCleanup(notes.chmod, 0o700)
                run = self.epc("sync", ok=False)
                self.assertNotIn("Traceback", run.stderr)
                self.assertIn(f"{notes}:", run.stderr)
                self.assertIn("run `epc sync` again", run.stderr)

    @unittest.skipIf(os.geteuid() == 0, "root deletes from a read-only folder")
    def test_epc_sync_names_a_folder_it_cannot_delete_and_deletes_the_rest(self) -> None:
        self.workspace("repo")
        for number in (1, 2):
            self.host.issue("owner/repo", number, "alice", state="closed")
        stuck, gone = self.folder("repo-1"), self.folder("repo-2")
        stuck.chmod(0o500)
        self.addCleanup(stuck.chmod, 0o700)
        run = self.epc("sync", ok=False)
        self.assertIn(str(stuck), run.stderr)
        self.assertIn("run `epc sync` again", run.stderr)
        self.assertFalse(gone.exists())


class BlockComparisonTest(unittest.TestCase):
    """The comparison of a marked block with the kit's."""

    def kit(self, name: str) -> list[str]:
        return check.words((FIXTURES / "kit" / "blocks" / f"{name}.md").read_text())

    def test_a_blocks_words_leave_out_what_a_formatter_rewrites(self) -> None:
        self.assertEqual(check.words(FORMATTED_BLOCK_ONE), self.kit("block-one"))

    def test_a_changed_identifier_is_named_as_the_first_differing_word(self) -> None:
        for old, new, difference in (
            (
                "`code_span`",
                "`codespan`",
                'at word 12: "`code_span`" in the kit, "`codespan`" here',
            ),
            (
                "beta\\_gamma",
                "betagamma",
                'at word 35: "beta_gamma" in the kit, "betagamma" here',
            ),
        ):
            with self.subTest(new=new):
                self.assertIn(old, FORMATTED_BLOCK_ONE)
                here = check.words(FORMATTED_BLOCK_ONE.replace(old, new))
                self.assertEqual(check.first_difference(self.kit("block-one"), here), difference)

    def test_a_code_span_compares_across_line_breaks(self) -> None:
        rewrapped = (
            "Fixture block two: one paragraph the kit owns, whose default is `git worktree add`, "
            "and whose other\ncommand is `git worktree\nremove`.\n"
        )
        with self.subTest("the same words"):
            self.assertEqual(check.words(rewrapped), self.kit("block-two"))
        with self.subTest("a changed span"):
            here = check.words(rewrapped.replace("worktree add", "worktree move"))
            self.assertEqual(
                check.first_difference(self.kit("block-two"), here),
                'at word 12: "`git worktree add`" in the kit, "`git worktree move`" here',
            )

    def found(self, text: str) -> list[tuple[str, int, int]]:
        blocks = check.find_blocks("AGENTS.md", text.splitlines(keepends=True))
        return [(b.name, b.start, b.end) for b in blocks]

    def test_a_line_opening_with_a_triple_backtick_span_opens_no_code_block(self) -> None:
        text = (
            "```inline``` shows triple backticks.\n\n"
            "<!-- epicycle:block-one -->\ntext\n<!-- epicycle:block-one -->\n"
        )
        self.assertEqual(self.found(text), [("block-one", 2, 4)])

    def test_markers_in_code_blocks_mark_no_block(self) -> None:
        self.assertEqual(
            self.found(
                "```markdown\n<!-- epicycle:block-one -->\n```\n\n"
                "~~~~\n<!-- epicycle:block-two -->\n```\n<!-- epicycle:block-two -->\n~~~~\n\n"
                "    <!-- epicycle:block-one -->\n    <!-- epicycle:block-one -->\n"
            ),
            [],
        )


class ConfigProblemsTest(unittest.TestCase):
    def test_an_invalid_config_field_is_named(self) -> None:
        cases: tuple[tuple[dict[str, object], str], ...] = (
            (
                {"check": []},
                "check must be a command or an object holding [commit], [feature] and [pr]",
            ),
            (
                {"check": ""},
                "check must be a command or an object holding [commit], [feature] and [pr]",
            ),
            (
                {"check": {"skip": "true"}},
                "unknown field 'check.skip'; check holds commit, feature, pr",
            ),
            ({"checkout": {"setup": ""}}, "checkout.setup must be a non-empty string"),
            (
                {"check": "true", "skils": []},
                "unknown field 'skils'; epicycle.json holds "
                f"{', '.join(kit_config.field_names(kit_config.CHECKOUT_FIELDS))}",
            ),
        )
        for data, problem in cases:
            with self.subTest(data=data):
                self.assertEqual(kit_config.problems(data), [problem])

    def test_an_invalid_pin_field_is_named(self) -> None:
        held = "a" * 40
        cases: tuple[tuple[dict[str, object], str], ...] = (
            ({"commit": held}, "version is required; run `epc install`"),
            ({"version": 1, "commit": held}, "version must be a string"),
            (
                {"version": "v0.9.0", "commit": "abc"},
                "commit must be a full 40-character commit id; delete commit, then run `epc install`",
            ),
        )
        for data, problem in cases:
            with self.subTest(data=data):
                self.assertEqual(kit_install.pin_field_problems(data, pinned=True), [problem])


class DefaultVersionTest(KitTest):
    def test_update_without_a_version_on_the_newest_release_says_so_and_leaves_the_checkout_unchanged(
        self,
    ) -> None:
        path = update_worktree(self.consumer())
        self.epc(path, "update", "v0.10.0")
        commit(path, "chore: update epicycle")
        result = self.epc(path, "update")
        self.assertEqual(
            result.stdout,
            f"epc: already on the newest release v0.10.0 ({KIT_SECOND[:12]})\n"
            f"epc: installed v0.10.0 ({KIT_SECOND[:12]})\n",
        )
        self.assertEqual(git("status", "--porcelain", cwd=path), "")

    def test_doctor_names_epc_update_for_a_version_that_is_no_release_without_a_commit_and_it_pins(
        self,
    ) -> None:
        path = self.consumer()
        config = json.loads((path / "epicycle.json").read_text())
        del config["commit"]
        config["version"] = "1.0"
        (path / "epicycle.json").write_text(json.dumps(config, indent=2) + "\n")
        stderr = self.epc(path, "doctor", ok=False).stderr
        self.assertIn(
            "epicycle.json: 1.0 is not a release version (vMAJOR.MINOR.PATCH); run `epc update <version>` "
            "in a task worktree of consumer\n",
            stderr,
        )
        self.assertEqual(stderr.count("epc doctor: failed: "), 1)
        commit(path, "chore: pin no release")
        updated = update_worktree(path)
        self.epc(updated, "update", "v0.9.0")
        self.assertEqual(self.pin(updated), ("v0.9.0", KIT_FIRST))

    def test_doctor_names_a_command_for_a_wrong_and_a_malformed_commit(self) -> None:
        path = self.consumer()
        for held, named in (
            ("0" * 40, "run `epc update v0.9.0` in a task worktree of consumer"),
            ("abc", "in a task worktree of consumer, delete commit, then run `epc install`"),
        ):
            with self.subTest(commit=held):
                self.edit_config(path, commit=held)
                self.assertIn(named, self.epc(path, "doctor", ok=False).stderr)

    def test_doctor_names_an_unpaired_marker_once_with_a_fix(self) -> None:
        path = self.consumer()
        with open(path / "AGENTS.md", "a") as f:
            f.write("\n<!-- epicycle:style -->\n")
        stderr = self.epc(path, "doctor", ok=False).stderr
        self.assertEqual(stderr.count("block style has no closing marker; add it"), 1, stderr)

    def test_a_pin_whose_version_is_no_release_is_named_with_epc_update_version(self) -> None:
        path = self.consumer()
        self.edit_config(path, version=KIT_FIRST, commit=KIT_FIRST)
        commit(path, "chore: pin a commit")
        before = tree(path.parent.parent)
        fix = "run `epc update <version>` in a task worktree of consumer\n"
        with self.subTest("doctor names it"):
            result = self.epc(path, "doctor", ok=False)
            self.assertIn(
                f"epc doctor: failed: main/consumer: epicycle.json: {KIT_FIRST} is not a release version "
                f"(vMAJOR.MINOR.PATCH); {fix}",
                result.stderr,
            )
            self.assertEqual(tree(path.parent.parent), before)
        for command in ("update", "install"):
            with self.subTest(f"{command} without a version refuses it"):
                result = self.epc(path, command, ok=False)
                self.assertEqual(result.stdout, "")
                self.assertIn(f"epicycle.json pins {KIT_FIRST}, ", result.stderr)
                self.assertTrue(result.stderr.endswith(fix), result.stderr)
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
            primary = self.consumer(ws="past")
            for path in (update_worktree(primary), primary):
                self.edit_config(path, version="v0.11.0")
                result = self.epc(path, "update", ok=False)
                self.assertIn(
                    f"epicycle.json pins v0.11.0, past v0.10.0, the newest release of {REMOTE}",
                    result.stderr,
                )
            self.assertEqual(self.versions(primary), ["v0.9.0"])

    def test_epc_update_to_a_version_pins_it_and_prints_notes_for_a_move_forward_alone(
        self,
    ) -> None:
        path = update_worktree(self.consumer())
        result = self.epc(path, "update", "v0.10.0")
        shown = "".join(f"  {line}\n" for line in SECOND_NOTES.splitlines())
        self.assertTrue(result.stdout.endswith(f"v0.10.0:\n{shown}"), result.stdout)
        self.assertEqual(result.stdout.count("v0.10.0:\n"), 1)
        result = self.epc(path, "update", "v0.9.0")
        self.assertIn(
            f"updated v0.10.0 ({KIT_SECOND[:12]}) to v0.9.0 ({KIT_FIRST[:12]})", result.stdout
        )
        self.assertNotIn("release notes", result.stdout)
        self.assertEqual(self.pin(path), ("v0.9.0", KIT_FIRST))
        self.epc(path, "install", "v0.10.0")
        self.assertEqual(self.pin(path), ("v0.10.0", KIT_SECOND))

    def test_the_notes_of_a_move_are_those_of_each_release_after_the_pin_up_to_the_version(
        self,
    ) -> None:
        remote = self.dir / "remote.git"
        shutil.copytree(REMOTE, remote)
        for tag in ("v0.11.0", "v0.12.0"):
            git("tag", tag, "v0.10.0^{commit}", cwd=remote)
        releases = launcher.Releases(remote=str(remote))
        second, third = ("v0.10.0", SECOND_NOTES), ("v0.11.0", None)
        for before, version, named in (
            ("v0.9.0", "v0.11.0", [second, third]),
            ("v0.10.0", "v0.11.0", [third]),
            ("v0.10.0", "v0.10.0", []),
            ("v0.10.0", "v0.9.0", []),
            ("main", "v0.10.0", []),
            (None, "v0.10.0", []),
        ):
            with self.subTest(before=before, version=version):
                self.assertEqual(notes.since(releases, before, version), named)

    def test_a_primary_checkout_refuses_a_change_of_its_pin_and_changes_no_file(self) -> None:
        path = self.consumer()
        ws = path.parent.parent
        for pin, *args in (
            (("v0.9.0", KIT_FIRST), "update"),
            (("v0.9.0", KIT_FIRST), "update", "v0.10.0"),
            (("v0.9.0", KIT_FIRST), "install", "v0.10.0"),
            (("next", KIT_FIRST), "update", "v0.10.0"),
            (("v0.9.0", KIT_SECOND), "install", "v0.9.0"),
        ):
            self.edit_config(path, version=pin[0], commit=pin[1])
            before = tree(ws)
            with self.subTest(pin=pin, args=args):
                result = self.epc(path, *args, ok=False)
                for named in (path.resolve(), f"`epc {' '.join(args)}`", "worktree of consumer"):
                    self.assertIn(str(named), result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertEqual(tree(ws), before)

    def test_epc_update_to_a_cached_version_moves_the_pin_and_says_that_its_notes_were_not_read(
        self,
    ) -> None:
        remote = self.dir / "remote.git"
        shutil.copytree(REMOTE, remote)
        self.env["EPICYCLE_REMOTE"] = str(remote)
        self.epc(self.consumer(ws="cached").parent.parent, "install", "v0.10.0")
        path = self.consumer()
        updated = update_worktree(path)
        shutil.rmtree(remote)
        for where in (path.parent.parent, updated):
            with self.subTest(where=where.name):
                result = self.epc(where, "update", "v0.10.0")
                self.assertEqual(self.pin(where), ("v0.10.0", KIT_SECOND))
                (line,) = [line for line in result.stdout.splitlines() if "note: " in line]
                self.assertIn("v0.10.0", line)

    def test_place_versions_places_the_other_releases_after_one_it_cannot_fetch(self) -> None:
        path = self.consumer()
        ws = path.parent.parent
        shutil.rmtree(ws / ".epicycle")
        self.edit_config(ws, version="v7.7.7", commit=KIT_SECOND)
        archive = self.env["EPICYCLE_ARCHIVE"]
        releases = launcher.Releases(str(REMOTE), archive, self.dir / "cache")
        (failed,) = kit_workspace.place_versions(kit_config.load_workspace(ws), releases)
        self.assertIn("v7.7.7", failed)
        self.assertEqual(self.versions(path), ["v0.9.0"])

    def test_a_repo_added_whose_pin_is_behind_the_workspaces_leaves_doctor_passing(
        self,
    ) -> None:
        origin = self.dir / "consumer.git"
        git("clone", "-q", "--bare", self.consumer(), origin, cwd=self.dir)
        ws = self.dir / "newer"
        ws.mkdir()
        pin = {"repos": {}, "version": "v0.10.0", "commit": KIT_SECOND}
        (ws / "epicycle.json").write_text(json.dumps(pin) + "\n")
        self.epc(ws, "repo", "add", origin)
        self.assertEqual(self.versions(ws / "main" / "consumer"), ["v0.10.0", "v0.9.0"])
        self.epc(ws, "doctor")

    def test_a_version_without_its_v_pins_the_tag(self) -> None:
        path = update_worktree(self.consumer())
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


if __name__ == "__main__":
    unittest.main()
