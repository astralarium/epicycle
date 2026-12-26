"""The modules each command loads, read from python3's -X importtime report."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Iterable
from collections.abc import Mapping
from collections.abc import Sequence
from pathlib import Path

from test_bootstrap import INSTALLED
from test_bootstrap import STUB
from test_bootstrap import checkout
from test_bootstrap import workspace
from test_epicycle import ENV
from test_epicycle import EPC
from test_epicycle import ROOT
from test_epicycle import git

NETWORK = ("urllib.request", "urllib.error", "http.client", "socket", "ssl")
WORKSPACE_COMMANDS = tuple(
    f"epicycle.{name}"
    for name in (
        "workspace",
        "convert",
        "worktree",
        "sync",
        "listing",
        "harness",
        "check",
        "watch",
        "provider",
    )
)
LAUNCHER = "epicycle.launcher"
CLI = "epicycle.cli"
LOCK = "epicycle.lock"
# The kit modules the installed epc loads to serve a guard or a hook.
SERVING = ("epicycle", LAUNCHER, "epicycle.environment", "epicycle.layout")


def import_report(
    args: Sequence[object], cwd: Path, stdin: str | None, env: Mapping[str, str]
) -> tuple[subprocess.CompletedProcess[str], set[str]]:
    """Returns (the run, the modules the report names)."""
    result = subprocess.run(
        [sys.executable, "-B", "-X", "importtime", *map(str, args)],
        cwd=cwd,
        env=env,
        input=stdin,
        capture_output=True,
        text=True,
    )
    return result, {
        line.rsplit("|", 1)[1].strip()
        for line in result.stderr.splitlines()
        if line.startswith("import time:") and "|" in line
    }


def imported(
    *args: object, cwd: Path, stdin: str | None = None, env: Mapping[str, str] | None = None
) -> tuple[subprocess.CompletedProcess[str], set[str]]:
    """Returns (the run, its imports beyond `python3 -c pass`: site, sitecustomize and .pth
    imports)."""
    env = env or ENV
    result, modules = import_report(args, cwd, stdin, env)
    return result, modules - import_report(("-c", "pass"), cwd, None, env)[1]


class StartupTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="epicycle-startup-test.")).resolve()
        self.addCleanup(shutil.rmtree, self.dir)
        self.ws = workspace(self.dir / "ws", "v0.9.0")
        self.primary = self.ws / "main" / "app"

    def assertNoneImported(self, modules: set[str], names: Iterable[str]) -> None:
        self.assertEqual(sorted(modules & set(names)), [])

    def test_epc_guard_imports_neither_the_workspace_commands_the_launcher_nor_a_network_module(
        self,
    ) -> None:
        payload = json.dumps(
            {"tool_name": "Bash", "tool_input": {"command": "git status"}, "cwd": str(self.primary)}
        )
        result, modules = imported(EPC, "guard", cwd=self.primary, stdin=payload)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("epicycle.guard", modules)
        self.assertNoneImported(modules, (*WORKSPACE_COMMANDS, CLI, LAUNCHER, *NETWORK))

    def test_epc_hook_imports_neither_the_workspace_commands_nor_a_network_module(self) -> None:
        for where in (self.primary, self.dir / "outside"):
            with self.subTest(where=where.name):
                where.mkdir(exist_ok=True)
                result, modules = imported(EPC, "hook", "pre-commit", cwd=where)
                self.assertEqual(
                    result.returncode, 0 if where == self.primary else 1, result.stderr
                )
                self.assertIn("epicycle.hooks", modules)
                self.assertNoneImported(modules, (*WORKSPACE_COMMANDS, CLI, *NETWORK))

    def test_the_launcher_imports_no_network_module_before_it_downloads_a_release(self) -> None:
        kit = checkout(self.dir / "kit", kit="v0.9.0")
        env = dict(
            ENV,
            PYTHONPATH=str(ROOT / "lib"),
            EPICYCLE_CACHE=str(self.dir / "cache"),
            EPICYCLE_REMOTE=str(self.dir / "no-remote.git"),
            EPICYCLE_ARCHIVE=f"file://{self.dir}/no-archives/{{commit}}.tar.gz",
        )
        payload = json.dumps(
            {"tool_name": "Bash", "tool_input": {"command": "ls"}, "cwd": str(self.dir)}
        )
        for label, cwd, args, stdin in (
            ("guard with no release cached", self.dir, ("guard",), payload),
            ("a checkout of the kit", kit, ("doctor",), None),
            ("hook outside a workspace", self.dir, ("hook", "pre-commit"), None),
        ):
            with self.subTest(label):
                result, modules = imported(*INSTALLED, *args, cwd=cwd, stdin=stdin, env=env)
                self.assertIn(result.returncode, (0, 1), result.stderr)
                self.assertIn(LAUNCHER, modules)
                self.assertNoneImported(modules, (*NETWORK, "tarfile"))
        with self.subTest("a release filled from its cached archive"):
            git("tag", "-a", "v0.9.0", "-m", "Release v0.9.0", cwd=kit)
            commit = git("rev-parse", "HEAD", cwd=kit)
            (self.dir / "cache").mkdir(exist_ok=True)
            git(
                "archive",
                "--format=tar.gz",
                f"--prefix=epicycle-{commit}/",
                "-o",
                str(self.dir / "cache" / f"{commit}.tar.gz"),
                commit,
                cwd=kit,
            )
            result, modules = imported(
                *INSTALLED,
                "--kit",
                "v0.9.0",
                "doctor",
                cwd=self.dir,
                env=dict(env, EPICYCLE_REMOTE=str(kit)),
            )
            self.assertEqual(
                (result.returncode, result.stdout), (0, "v0.9.0 doctor\n"), result.stderr
            )
            self.assertIn("tarfile", modules)
            self.assertNoneImported(modules, NETWORK)

    def test_the_launcher_loads_the_lock_module_for_epc_lock_alone_and_few_modules_for_a_guard_or_hook(
        self,
    ) -> None:
        folder = self.ws / ".epicycle" / "v0.9.0"
        (folder / "bin").mkdir(parents=True)
        (folder / "lib").mkdir()
        shutil.copy2(STUB, folder / "bin" / "epc")
        (folder / "lib" / "release").write_text("v0.9.0\n")
        (self.primary / "epicycle.json").write_text(json.dumps({"check": {"commit": "true"}}))
        env = dict(ENV, PYTHONPATH=str(ROOT / "lib"), EPICYCLE_CACHE=str(self.dir / "cache"))
        payload = json.dumps(
            {"tool_name": "Bash", "tool_input": {"command": "ls"}, "cwd": str(self.primary)}
        )
        for label, cwd, args, stdin, loads in (
            ("epc lock", self.dir, ("lock", "--", "true"), None, True),
            ("epc lock -h", self.dir, ("lock", "-h"), None, True),
            (
                "pre-commit in a checkout holding check.commit",
                self.primary,
                ("hook", "pre-commit"),
                None,
                False,
            ),
            ("commit-msg", self.primary, ("hook", "commit-msg", "message"), None, False),
            ("doctor", self.primary, ("doctor",), None, False),
            ("guard", self.primary, ("guard",), payload, False),
        ):
            with self.subTest(label):
                result, modules = imported(*INSTALLED, *args, cwd=cwd, stdin=stdin, env=env)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(LAUNCHER, modules)
                self.assertEqual(LOCK in modules, loads)
                if args[0] in ("guard", "hook"):
                    kit = {name for name in modules if name.split(".")[0] == "epicycle"}
                    self.assertEqual(sorted(kit - set(SERVING)), [])

    def test_epc_worktree_list_imports_no_network_module(self) -> None:
        result, modules = imported(EPC, "worktree", "list", cwd=self.ws)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("epicycle.listing", modules)
        self.assertNoneImported(modules, NETWORK)


if __name__ == "__main__":
    unittest.main()
