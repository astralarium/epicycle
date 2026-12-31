"""bin/epc doctor on a repo's config, and the workspaces that other tests build on."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from kit import ENV
from kit import KIT_BIN
from kit import commit
from kit import git
from kit import release_epc
from kit import restricted_path
from kit import run
from kit import tmp
from kit import workspace
from kit import write_harness

from epicycle import config as kit_config
from epicycle import launcher

TEMPLATE: Path | None = None


def template() -> Path:
    """The folder holding ws/ and cache/ that a test copies,
    built at the first call under tmp(), and again once that is gone.
    Its workspace root holds no harness: a harness names the lock folder of its cache.
    """
    global TEMPLATE
    if TEMPLATE is None or not TEMPLATE.is_dir():
        builder = KitTest()
        builder.dir = tmp() / "template"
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


class KitTest(unittest.TestCase):
    # The release whose epc runs the tests' commands.
    release = "v0.9.0"

    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(dir=tmp()))
        self.env = dict(ENV, EPICYCLE_CACHE=str(self.dir / "cache"))

    def epc(
        self, cwd: str | Path, *args: object, ok: bool | None = True
    ) -> subprocess.CompletedProcess[str]:
        command = release_epc(tmp(), self.release)
        result = run(command, *args, cwd=cwd, env=self.env, check=False)
        if ok is not None:
            self.assertEqual(result.returncode == 0, ok, result.stdout + result.stderr)
        return result

    def consumer(self) -> Path:
        """The primary checkout of a workspace of one repo, with its harness."""
        path = workspace(self.dir / "ws", "consumer")
        config = {"check": {"commit": "true", "task": "true"}}
        (path / "epicycle.json").write_text(json.dumps(config, indent=2) + "\n")
        commit(path, "chore: start")
        self.harness(path)
        return path

    def harness(self, path: Path) -> str:
        """Writes the harness of the workspace of the primary checkout path from the release's kit;
        returns the output."""
        return write_harness(path.parent.parent, release_epc(tmp(), self.release), self.env)

    def edit_config(self, path: Path, **fields: object) -> None:
        config = json.loads((path / "epicycle.json").read_text())
        config.update(fields)
        (path / "epicycle.json").write_text(json.dumps(config, indent=2) + "\n")


class EpicycleTest(KitTest):
    def test_a_fixture_commit_runs_its_hooks_with_no_epc_on_the_callers_path(self) -> None:
        path = self.consumer()
        self.edit_config(path, check={"commit": "test -f passes"})
        path_only = restricted_path(self.dir / "path")
        env = dict(ENV, PATH=f"{KIT_BIN}{os.pathsep}{path_only}")
        (path / "work.txt").write_text("work\n")
        git("add", "work.txt", cwd=path)
        refused = run("git", "commit", "-qm", "feat: add work", cwd=path, env=env, check=False)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("pre-commit: the check `test -f passes` failed", refused.stderr)
        (path / "passes").touch()
        run("git", "commit", "-qm", "feat: add work", cwd=path, env=env)

    def test_doctor_names_the_locks_refusal_with_a_cache_that_cannot_be_written(
        self,
    ) -> None:
        blocked = self.dir / "cache-file"
        blocked.write_text("a file where the cache directory would go\n")
        self.env["EPICYCLE_CACHE"] = str(blocked)
        path = self.consumer()
        lock = Path(os.path.realpath(blocked)) / "lock"
        result = self.epc(path, "doctor", ok=False)
        self.assertIn(
            f"epc doctor: failed: the check lock failed: epc: cannot write {lock}: ", result.stderr
        )
        self.assertIn(f"; allow writes to {lock}\n", result.stderr)
        self.assertEqual(result.stderr.count("epc doctor: failed: "), 1)

    def test_doctor_names_a_config_it_cannot_read_or_check_without_a_traceback(self) -> None:
        path = self.consumer()
        for text, named in (
            ("{", "epicycle.json is not valid JSON"),
            ("[]", "epicycle.json must be a JSON object"),
            ('{"minimum_version": 1}', "epicycle.json: minimum_version 1 is not a release version"),
            ('{"checkout": {"setup": ""}}', "epicycle.json: checkout.setup must be a non-empty"),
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


class ConfigProblemsTest(unittest.TestCase):
    def test_an_invalid_config_field_is_named(self) -> None:
        cases: tuple[tuple[dict[str, object], str], ...] = (
            (
                {"check": []},
                "check must be a command or an object with [commit], [task] and [feature]",
            ),
            (
                {"check": ""},
                "check must be a command or an object with [commit], [task] and [feature]",
            ),
            (
                {"check": {"skip": "true"}},
                "unknown field 'check.skip'; check has commit, task, feature",
            ),
            ({"checkout": {"setup": ""}}, "checkout.setup must be a non-empty string"),
            (
                {"check": "true", "skils": []},
                "unknown field 'skils'; epicycle.json has minimum_version, check, checkout",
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
