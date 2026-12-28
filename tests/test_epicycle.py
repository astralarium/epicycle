"""bin/epc install and doctor in the checkouts of a workspace."""

from __future__ import annotations

import atexit
import compileall
import contextlib
import io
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
from unittest import mock

from hoststub import HOOKLESS
from test_hooks import restricted_path
from test_layout import off_layout_worktrees

ROOT = Path(__file__).resolve().parent.parent
EPC = ROOT / "bin" / "epc"
FIXTURES = ROOT / "tests" / "fixtures"
GITCONFIG = FIXTURES / "gitconfig"
sys.path.insert(0, str(ROOT / "lib"))
from epicycle import check  # noqa: E402
from epicycle import config as kit_config  # noqa: E402
from epicycle import harness  # noqa: E402
from epicycle import hooks  # noqa: E402
from epicycle import install as kit_install  # noqa: E402
from epicycle import launcher  # noqa: E402

# setUpModule's folder.
TMP: Path

# The epc the fixture repos' git hooks reach: this checkout's.
KIT_BIN = ROOT / "tests" / "bin"


# The folders XDG_CONFIG_HOME and XDG_CACHE_HOME name in isolated_env, empty at first:
# the tests read no app config and no token cache of the developer.
XDG = Path(tempfile.mkdtemp(prefix="epicycle-xdg."))
atexit.register(shutil.rmtree, XDG, True)
for folder in ("config", "cache"):
    (XDG / folder).mkdir()


# What an agent's harness sets, by which a command the user alone runs refuses.
AGENT_SESSION = ("CLAUDECODE",)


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


def git_reporting(folder: Path, env: Mapping[str, str], version: str = "2.53.0") -> dict[str, str]:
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
    """Commits everything in path, the kit's hooks aside."""
    git("add", "-A", cwd=path)
    git(*HOOKLESS, "commit", "-qm", message, cwd=path)


def update_worktree(path: Path) -> Path:
    """A worktree of the primary checkout path, on the branch chore/update."""
    worktree = path.parent.parent / "chore/update" / path.name
    add = ("worktree", "add", "-q", "-b", "chore/update", worktree)
    git(*add, cwd=path)
    return worktree


def merge_update(path: Path) -> None:
    """Commits what update_worktree's checkout of path holds and fast-forwards path to it."""
    commit(path.parent.parent / "chore/update" / path.name, "chore: update epicycle")
    git("merge", "-q", "--ff-only", "chore/update", cwd=path)


def write_package(folder: Path, version: str) -> None:
    """The metadata pip leaves in folder beside a package epicycle of version."""
    beside = folder / f"epicycle-{version}.dist-info"
    beside.mkdir()
    (beside / "METADATA").write_text(f"Metadata-Version: 2.1\nName: epicycle\nVersion: {version}\n")


def release_epc(folder: Path, version: str = "v0.10.0", kit: Path = FIXTURES / "kit") -> Path:
    """The bin/epc of this checkout's code as the release version,
    with the blocks, skills and agents of kit: in folder, made at the first call.
    Its lib/ is compiled: each start of a test's epc then reads the bytecode."""
    release = folder / version / "epicycle_kit"
    if not release.is_dir():
        for name in ("blocks", "skills", "agents"):
            copy_tree(kit / name, release / name)
        for name in ("bin", "lib"):
            copy_tree(ROOT / name, release / name)
        for name in ("workspace.md", "core.md"):
            shutil.copy2(ROOT / "blocks" / name, release / "blocks")
        write_package(release.parent, version.removeprefix("v"))
        compileall.compile_dir(str(release / "lib"), quiet=2)
    return release / "bin" / "epc"


def release_block(version: str, name: str) -> Path:
    return release_epc(TMP, version).parent.parent / "blocks" / f"{name}.md"


def write_harness(ws: Path, epc: Path, env: Mapping[str, str]) -> str:
    """Writes the harness of the workspace ws in this process, as epc under env does;
    returns the output."""
    with (
        mock.patch.dict(os.environ, env, clear=True),
        mock.patch.object(harness, "KIT", epc.resolve().parent.parent),
        contextlib.redirect_stdout(io.StringIO()) as printed,
    ):
        harness.write(ws)
    return printed.getvalue()


def workspace(folder: Path, name: str) -> Path:
    config = {"repos": {name: {"remotes": {"origin": f"https://example.invalid/{name}.git"}}}}
    folder.mkdir(parents=True)
    (folder / "epicycle.json").write_text(json.dumps(config, indent=2) + "\n")
    main = folder / "main" / name
    run("git", "init", "-q", "-b", "main", main, cwd=folder)
    hooks.write_entries(main)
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
        builder.env = dict(ENV, EPICYCLE_CACHE=str(builder.dir / "cache"))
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
    global TMP
    TMP = Path(tempfile.mkdtemp(prefix="epicycle-test."))
    changed = release_block("v0.10.0", "block-one")
    changed.write_text(changed.read_text().replace("first bullet", "first bullet, revised"))


def tearDownModule() -> None:
    shutil.rmtree(TMP)


class KitTest(unittest.TestCase):
    # The release whose epc runs the tests' commands.
    release = "v0.9.0"

    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(dir=TMP))
        self.env = dict(ENV, EPICYCLE_CACHE=str(self.dir / "cache"))

    def epc(
        self, cwd: str | Path, *args: object, ok: bool | None = True
    ) -> subprocess.CompletedProcess[str]:
        command = release_epc(TMP, self.release)
        result = run(command, *args, cwd=cwd, env=self.env, check=False)
        if ok is not None:
            self.assertEqual(result.returncode == 0, ok, result.stdout + result.stderr)
        return result

    def consumer(
        self,
        name: str = "consumer",
        install: bool = True,
        ws: str = "ws",
    ) -> Path:
        """install takes the blocks of v0.9.0 and writes the harness."""
        path = workspace(self.dir / ws, name)
        shutil.copytree(FIXTURES / "consumers" / name, path, dirs_exist_ok=True, symlinks=True)
        commit(path, "chore: start")
        if install:
            text, config = kit_config.read(path)
            texts = check.kit_blocks(release_epc(TMP, "v0.9.0").parent.parent)
            with contextlib.redirect_stdout(None):
                kit_install.lay_out(path, text, config, "v0.9.0", texts)
            commit(path, "chore: take epicycle")
            self.harness(path)
        return path

    def harness(self, path: Path) -> str:
        """Writes the harness of the workspace of the primary checkout path from the release's kit;
        returns the output."""
        return write_harness(path.parent.parent, release_epc(TMP, self.release), self.env)

    def edit_config(self, path: Path, **fields: object) -> None:
        config = json.loads((path / "epicycle.json").read_text())
        config.update(fields)
        (path / "epicycle.json").write_text(json.dumps(config, indent=2) + "\n")

    def minimum(self, path: Path) -> str | None:
        return json.loads((path / "epicycle.json").read_text()).get("minimum_version")


class EpicycleTest(KitTest):
    def test_epc_install_in_a_feature_worktree_fills_its_blocks_and_sets_its_minimum_version(
        self,
    ) -> None:
        primary = self.consumer("consumer-two", install=False)
        path = update_worktree(primary)
        before = (path / "AGENTS.md").read_text()
        result = self.epc(path, "install")
        self.assertIn("installed v0.9.0\n", result.stdout)

        agents = (path / "AGENTS.md").read_text()
        self.assertEqual(
            block(agents, "block-one"),
            "\n" + (FIXTURES / "kit/blocks/block-one.md").read_text() + "\n",
        )
        core = "<!-- epicycle:core -->\n"
        self.assertEqual(without_blocks(agents).replace(f"{core}{core}\n", ""), before)
        self.assertEqual((self.minimum(path), self.minimum(primary)), ("v0.9.0", None))
        self.assertEqual((path / "CLAUDE.md").read_text(), "@AGENTS.md\n")
        self.assertEqual(
            git("status", "--porcelain", cwd=path), "M AGENTS.md\n M epicycle.json\n?? CLAUDE.md"
        )

    def test_a_fixture_commit_runs_its_hooks_with_no_epc_on_the_callers_path(self) -> None:
        path = self.consumer()
        self.edit_config(path, check={"commit": "test -f passes"})
        env = isolated_env(dict(os.environ, PATH=restricted_path(self.dir / "path")))
        (path / "work.txt").write_text("work\n")
        git("add", "work.txt", cwd=path)
        refused = run("git", "commit", "-qm", "feat: add work", cwd=path, env=env, check=False)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("pre-commit: the check `test -f passes` failed", refused.stderr)
        (path / "passes").touch()
        run("git", "commit", "-qm", "feat: add work", cwd=path, env=env)

    def test_epc_install_changes_agents_md_claude_md_and_epicycle_json_alone(self) -> None:
        primary = self.consumer(install=False)
        path = update_worktree(primary)
        before = (primary / ".git" / "config").read_text()
        self.epc(path, "install")
        self.assertEqual(
            run(
                "git", "status", "--porcelain", "--untracked-files=all", cwd=path
            ).stdout.splitlines(),
            [" M AGENTS.md", " M CLAUDE.md", " M epicycle.json"],
        )
        self.assertEqual((primary / ".git" / "config").read_text(), before)

    def test_epc_install_in_a_repo_without_a_check_warns_and_installs(self) -> None:
        path = update_worktree(self.consumer(install=False))
        (path / "epicycle.json").write_text("{}\n")
        result = self.epc(path, "install")
        self.assertIn("installed v0.9.0\n", result.stdout)
        self.assertRegex(
            result.stderr,
            rf"\Aepc: warning: {path.name} has no check; .* in its epicycle\.json\n\Z",
        )
        self.assertEqual(self.minimum(path), "v0.9.0")

    def test_epc_install_in_a_linked_worktree_off_the_layouts_places_changes_that_worktree_alone(
        self,
    ) -> None:
        ws, worktree = off_layout_worktrees(self.dir)["inside the primary"]
        primary = ws / "main" / "app"
        before = (ws / "epicycle.json").read_bytes(), (primary / "epicycle.json").read_bytes()
        result = self.epc(worktree / "src", "install")
        self.assertIn("installed v0.9.0\n", result.stdout)
        self.assertEqual(self.minimum(worktree), "v0.9.0")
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
                result = self.epc(clone, "install", ok=False)
                self.assertEqual(
                    result.stderr,
                    f"epc install: {clone.resolve()} is no checkout of the workspace's repos: neither a primary "
                    "checkout nor a linked worktree of one; run `epc install` in a task worktree\n",
                )
                self.assertEqual(
                    ((ws / "epicycle.json").read_bytes(), (clone / "epicycle.json").read_bytes()),
                    before,
                )

    def test_a_newer_epc_install_that_changes_no_block_leaves_every_file_as_it_is(self) -> None:
        path = update_worktree(self.consumer())
        self.release = "v0.10.0"
        self.epc(path, "install")
        self.edit_config(path, minimum_version="v0.9.0")
        before = tree(path)
        self.epc(path, "install")
        self.assertEqual(tree(path), before)

    def test_a_newer_epc_install_that_changes_a_block_raises_the_minimum_version(self) -> None:
        primary = self.consumer()
        agents = (
            (primary / "AGENTS.md")
            .read_text()
            .replace("Project text before", "Project text, edited, before")
        )
        (primary / "AGENTS.md").write_text(agents + "\nProject text added at the end.\n")
        commit(primary, "docs: project edits")
        path = update_worktree(primary)
        outside = {
            name: without_blocks((path / name).read_text()) for name in ("AGENTS.md", "CLAUDE.md")
        }
        self.release = "v0.10.0"
        self.epc(path, "install")

        self.assertEqual(self.minimum(path), "v0.10.0")
        self.assertEqual(
            block((path / "AGENTS.md").read_text(), "block-one"),
            "\n" + release_block("v0.10.0", "block-one").read_text() + "\n",
        )
        for name, text in outside.items():
            self.assertEqual(without_blocks((path / name).read_text()), text)
        self.assertEqual(git("status", "--porcelain", cwd=path), "M AGENTS.md\n M epicycle.json")

    def test_epc_install_at_the_root_in_a_primary_checkout_or_by_an_epc_that_is_no_release_changes_no_file(
        self,
    ) -> None:
        primary = self.consumer(install=False)
        path = update_worktree(primary)
        before = tree(primary.parent.parent)
        refused = self.epc(primary.parent.parent, "install", ok=False)
        self.assertIn("run `epc install` in a task worktree", refused.stderr)
        refused = self.epc(primary, "install", ok=False)
        for named in (str(primary.resolve()), "`epc install`", "task worktree of consumer"):
            self.assertIn(named, refused.stderr)
        refused = run(EPC, "install", cwd=path, env=self.env, check=False)
        self.assertEqual(refused.returncode, 1)
        self.assertIn("run `epc install` with a release", refused.stderr)
        self.assertEqual(tree(primary.parent.parent), before)

    def test_epc_install_outside_a_workspace_refuses_naming_epc_setup(self) -> None:
        path = self.dir / "plain"
        run("git", "init", "-q", "-b", "main", path, cwd=self.dir)
        shutil.copytree(FIXTURES / "consumers" / "consumer", path, dirs_exist_ok=True)
        commit(path, "chore: start")
        for command in ("install", "doctor"):
            with self.subTest(command=command):
                result = self.epc(path, command, ok=False)
                word = "failed: " if command == "doctor" else ""
                self.assertEqual(
                    result.stderr,
                    f"epc {command}: {word}runs inside a workspace; run `epc setup`\n",
                )
        self.assertEqual(git("status", "--porcelain", cwd=path), "")

    def test_install_into_a_config_with_an_inline_object_adds_only_the_minimum_version(
        self,
    ) -> None:
        path = update_worktree(self.consumer(install=False))
        fixture = (path / "epicycle.json").read_text()
        self.assertIn('"check": { "commit": "true", "feature": "true" }\n', fixture)
        self.epc(path, "install")
        self.assertEqual(
            (path / "epicycle.json").read_text(),
            fixture.replace("{\n", '{\n  "minimum_version": "v0.9.0",\n', 1),
        )

    def test_install_passes_and_doctor_names_the_locks_refusal_with_a_cache_that_cannot_be_written(
        self,
    ) -> None:
        blocked = self.dir / "cache-file"
        blocked.write_text("a file where the cache directory would go\n")
        self.env["EPICYCLE_CACHE"] = str(blocked)
        path = self.consumer()
        lock = Path(os.path.realpath(blocked)) / "lock"
        result = self.epc(path, "doctor", ok=False)
        self.assertIn(
            f"epc doctor: failed: the check lock refuses: epc: cannot write {lock}: ", result.stderr
        )
        self.assertIn(f"; allow writes to {lock}\n", result.stderr)
        self.assertEqual(result.stderr.count("epc doctor: failed: "), 1)

    def test_install_refuses_a_marker_naming_no_kit_block_and_writes_nothing(self) -> None:
        path = update_worktree(self.consumer(install=False))
        with open(path / "CLAUDE.md", "a") as f:
            f.write("<!-- epicycle:block-nine -->\n<!-- epicycle:block-nine -->\n")
        result = self.epc(path, "install", ok=False)
        self.assertIn("CLAUDE.md: kit v0.9.0 has no block block-nine", result.stderr)
        self.assertEqual(git("status", "--porcelain", cwd=path), "M CLAUDE.md")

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
            ("[]", "epicycle.json must be a JSON object"),
            ('{"minimum_version": 1}', "epicycle.json: minimum_version 1 is not a release version"),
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
            "epc doctor: failed: main/consumer: epicycle.json: unknown field 'extra'", stderr
        )
        self.assertEqual(stderr.count("epc doctor: failed: "), 1)

    def test_doctor_names_an_unpaired_marker_once_with_a_fix(self) -> None:
        path = self.consumer()
        with open(path / "AGENTS.md", "a") as f:
            f.write("\n<!-- epicycle:verify -->\n")
        stderr = self.epc(path, "doctor", ok=False).stderr
        self.assertEqual(stderr.count("block verify has no closing marker; add it"), 1, stderr)

    def test_doctor_fails_naming_the_block_when_a_word_in_it_changes(self) -> None:
        path = self.consumer()
        agents = (path / "AGENTS.md").read_text()
        reworded = FORMATTED_BLOCK_ONE.replace("second bullet", "third bullet")
        (path / "AGENTS.md").write_text(with_block(agents, "block-one", reworded))
        line = agents.split("\n").index("<!-- epicycle:block-one -->") + 1
        result = self.epc(path, "doctor", ok=False)
        self.assertIn(
            f"AGENTS.md:{line}: block block-one differs from kit v0.9.0 at word 16: "
            '"second" in the kit, "third" here; run `epc install` in a task worktree of consumer',
            result.stderr,
        )

    def test_install_keeps_a_reformatted_block_byte_for_byte_and_rewrite_a_reworded_one(
        self,
    ) -> None:
        path = update_worktree(self.consumer())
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
        self.release = "v0.10.0"
        self.epc(path, "install")
        self.assertEqual((path / "CLAUDE.md").read_bytes(), claude.encode())
        self.assertEqual(
            block((path / "AGENTS.md").read_text(), "block-one"),
            "\n" + release_block("v0.10.0", "block-one").read_text() + "\n",
        )

        (path / "CLAUDE.md").write_text(claude.replace("other command", "second command"))
        self.epc(path, "install")
        self.assertEqual(
            block((path / "CLAUDE.md").read_text(), "block-two"),
            "\n" + (FIXTURES / "kit/blocks/block-two.md").read_text() + "\n",
        )

    def test_install_and_doctor_name_a_file_holding_a_marker_that_is_not_utf_8(self) -> None:
        primary = self.consumer()
        path = update_worktree(primary)
        named = "notes.md: holds a block marker but is not valid UTF-8 (invalid continuation byte at byte 3)"
        for command, checkout in (("doctor", primary), ("install", path)):
            with self.subTest(command=command):
                (checkout / "notes.md").write_bytes(
                    b"caf\xe9\n<!-- epicycle:block-two -->\n<!-- epicycle:block-two -->\n"
                )
                result = self.epc(checkout, command, ok=False)
                self.assertIn(named, result.stderr)
                self.assertNotIn("Traceback", result.stderr)
                self.assertEqual(git("status", "--porcelain", cwd=checkout), "?? notes.md")

    def test_doctor_leaves_blocks_of_a_nested_consumer_to_that_consumer(self) -> None:
        path = self.consumer()
        nested = path / "fixtures" / "inner"
        nested.mkdir(parents=True)
        (nested / "epicycle.json").write_text("{}\n")
        (nested / "AGENTS.md").write_text(
            "<!-- epicycle:block-nine -->\nits own text\n<!-- epicycle:block-nine -->\n"
        )
        self.epc(path, "doctor")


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
                "unknown field 'skils'; epicycle.json holds minimum_version, check, checkout",
            ),
            (
                {"minimum_version": "0.3.0"},
                "minimum_version '0.3.0' is not a release version (vMAJOR.MINOR.PATCH)",
            ),
        )
        for data, problem in cases:
            with self.subTest(data=data):
                (found,) = kit_config.problems(data)
                self.assertIn(problem, found)

    def test_minimum_text_writes_only_the_minimum_version_and_keeps_the_rest_as_it_is(self) -> None:
        for held, wanted in (
            (
                '{ "minimum_version": "v1.0.0",\n\n "check": "true" }',
                '{ "minimum_version": "v2.0.0",\n\n "check": "true" }',
            ),
            ('{\n  "check": "true"\n}', '{\n  "minimum_version": "v2.0.0",\n  "check": "true"\n}'),
            (
                '{"repos": {"minimum_version": {}}, "minimum_version":"v1.0.0"}',
                '{"repos": {"minimum_version": {}}, "minimum_version":"v2.0.0"}',
            ),
        ):
            with self.subTest(held=held):
                written = kit_config.minimum_text(held, json.loads(held), "v2.0.0")
                self.assertEqual(written, wanted)

    def test_a_minimum_version_newer_than_the_running_release_is_refused_with_the_upgrade(
        self,
    ) -> None:
        for minimum, own, refused in (
            ("v0.2.9", "v0.3.0", False),
            ("v0.3.0", "v0.3.0", False),
            ("v0.10.0", "v0.9.0", True),
            ("v0.3.0", "v0.3.0rc7", True),
            ("v0.3.0rc7", "v0.3.0", False),
            (None, "v0.3.0", False),
            ("v9.0.0", None, False),
        ):
            data = {"minimum_version": minimum} if minimum else {}
            with (
                self.subTest(minimum=minimum, own=own),
                mock.patch.object(launcher, "own_release", return_value=own),
            ):
                found = kit_config.too_new({**data, "future": 1})
                self.assertEqual(found is not None, refused)
                if found:
                    for named in (
                        str(minimum),
                        str(own),
                        "`pipx install --force epicycle`",
                        "`uv tool install --force epicycle`",
                    ):
                        self.assertIn(named, found)
                    self.assertEqual(kit_config.problems({**data, "future": 1}), [found])


if __name__ == "__main__":
    unittest.main()
